"""分批回填。

状态机：pending -> processing -> done / failed
  * 认领与物化分开事务：每张运单独立提交，批内单张失败不影响其他运单；
  * 物化复用 services.materialize_locked，明细已存在则跳过（只补登 done），
    因此在线改箱过的运单不会被旧字符串覆盖；
  * 进度全部落盘在 backfill_state，后台线程只做"不断跑小批次"，进程重启后可继续。

后台线程生命周期：stopped -> running -> stopping -> stopped
  * 每轮启动生成一个代次（generation）与专属停止事件，停止请求只作用于自己那一代，
    新一轮启动绝不会抹掉旧线程的停止信号，因此不会出现两轮线程并行回填；
  * stop 最多等 timeout 秒：停稳则落 stopped；未停稳保持 stopping（已认领批次继续收尾，
    余下 pending 留待续跑），状态查询可见、start 拒绝；线程收尾完自行落 stopped；
  * 旧一代的 stop 请求返回得再晚，也只能如实汇报当前状态，不得改动新一轮的状态。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .config import settings
from .database import get_conn, transaction, write_lock
from .services import WaybillNotFound, materialize_locked


def seed_pending() -> int:
    """把旧库中尚未登记回填状态的运单登记为 pending。返回新增条数。"""
    inserted = 0
    with write_lock, get_conn() as conn, transaction(conn):
        legacy_codes = [
            r["code"]
            for r in conn.execute("SELECT code FROM legacy.legacy_waybills").fetchall()
        ]
        for code in legacy_codes:
            cur = conn.execute(
                "INSERT OR IGNORE INTO backfill_state(waybill_code, state) VALUES (?, 'pending')",
                (code,),
            )
            inserted += cur.rowcount
    return inserted


def claim_batch(batch_size: int) -> list[str]:
    """认领一批 pending，置为 processing；返回运单号列表。"""
    with write_lock, get_conn() as conn, transaction(conn):
        rows = conn.execute(
            "SELECT waybill_code FROM backfill_state WHERE state='pending' "
            "ORDER BY waybill_code LIMIT ?",
            (batch_size,),
        ).fetchall()
        codes = [r["waybill_code"] for r in rows]
        conn.executemany(
            "UPDATE backfill_state SET state='processing', updated_at=datetime('now') "
            "WHERE waybill_code = ?",
            [(c,) for c in codes],
        )
    return codes


def _mark_failed(code: str, error: str) -> None:
    with write_lock, get_conn() as conn, transaction(conn):
        conn.execute(
            "UPDATE backfill_state SET state='failed', error=?, "
            "updated_at=datetime('now') WHERE waybill_code=?",
            (error[:500], code),
        )


def run_batch(batch_size: int) -> dict[str, Any]:
    """跑一批回填。每张运单独立事务，互不拖累。"""
    if batch_size <= 0:
        raise ValueError("batch_size 必须为正整数")
    seed_pending()
    codes = claim_batch(batch_size)

    delay = settings.backfill_waybill_delay_seconds
    materialized = 0
    skipped = 0
    failed = 0
    for code in codes:
        if delay > 0:
            # 演示/自测钩子：模拟单张物化耗时（认领之后、写明细之前，不持写锁）
            time.sleep(delay)
        try:
            with write_lock, get_conn() as conn, transaction(conn):
                created = materialize_locked(conn, code)
            if created:
                materialized += 1
            else:
                skipped += 1
        except WaybillNotFound:
            failed += 1
            _mark_failed(code, "旧库与新库均不存在该运单")
        except Exception as exc:  # 单张失败落 failed，批次继续
            failed += 1
            _mark_failed(code, f"{type(exc).__name__}: {exc}")

    status = get_status()
    return {
        "claimed": len(codes),
        "materialized": materialized,
        "skipped_already_materialized": skipped,
        "failed": failed,
        "done_total": status["done"],
        "pending_total": status["pending"],
        "processed_codes": codes,
        "finished": status["pending"] == 0 and status["processing"] == 0,
    }


def retry_failed() -> int:
    """把 failed 重新置回 pending，下一批继续尝试。"""
    with write_lock, get_conn() as conn, transaction(conn):
        cur = conn.execute(
            "UPDATE backfill_state SET state='pending', error=NULL, "
            "updated_at=datetime('now') WHERE state='failed'"
        )
        return cur.rowcount


def get_status() -> dict[str, Any]:
    with get_conn() as conn:
        counts = {
            r["state"]: r["n"]
            for r in conn.execute(
                "SELECT state, COUNT(*) AS n FROM backfill_state GROUP BY state"
            ).fetchall()
        }
        legacy_total = conn.execute(
            "SELECT COUNT(*) AS n FROM legacy.legacy_waybills"
        ).fetchone()["n"]
    runner_state = _runner.state()
    return {
        "pending": counts.get("pending", 0),
        "processing": counts.get("processing", 0),
        "done": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "total_known": sum(counts.values()),
        "legacy_total": legacy_total,
        "background_state": runner_state,
        "background_running": runner_state != "stopped",
    }


class BackfillRunner:
    """后台回填线程：循环跑小批次，直到没有 pending 或收到停止信号。

    生命周期 stopped -> running -> stopping -> stopped：
      * start：仅 stopped 状态可启动；running 幂等返回未启动；stopping 拒绝（由路由转成 409）；
      * stop：给当前代次的停止事件置位后 join 最多 timeout 秒。停稳 -> stopped；
        超时未停稳 -> 保持 stopping（已认领批次继续收尾，余下 pending 不再认领），
        线程收尾结束后在 finally 里自行落 stopped；
      * 代次隔离：每轮 start 递增 generation 并配专属停止事件。新一轮 start 不会清除
        旧线程的停止信号；旧一代的 stop 请求即使在新一轮启动后才返回，代次校验失败，
        只能如实汇报当前状态，绝不会把新一轮标成已停。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = "stopped"  # stopped / running / stopping
        self._generation = 0
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None  # 当前代次的停止事件

    def state(self) -> str:
        with self._lock:
            return self._state

    def _snapshot(self, **extra: Any) -> dict[str, Any]:
        # 调用方须已持锁
        return {
            "state": self._state,
            "background_running": self._state != "stopped",
            **extra,
        }

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._state != "stopped":
                return self._snapshot(started=False)
            self._generation += 1
            event = threading.Event()
            thread = threading.Thread(
                target=self._loop,
                args=(self._generation, event),
                name=f"backfill-runner-g{self._generation}",
                daemon=True,
            )
            self._stop_event = event
            self._thread = thread
            self._state = "running"
            thread.start()
            return self._snapshot(started=True)

    def stop(self, timeout: float = 5.0) -> dict[str, Any]:
        with self._lock:
            if self._state == "stopped":
                return self._snapshot(accepted=False, stopped=True)
            generation = self._generation
            self._state = "stopping"
            event = self._stop_event
            thread = self._thread
        if event is not None:
            event.set()
        if thread is not None:
            thread.join(timeout)
        with self._lock:
            # 只有仍是我们这一代，才允许把状态落为 stopped；若期间已开新一轮
            # （本代线程已退出、状态已被新 start 翻成 running），本次停止只能
            # 如实汇报当前状态，绝不动新轮次
            if self._generation == generation and (
                thread is None or not thread.is_alive()
            ):
                self._state = "stopped"
            return self._snapshot(
                accepted=True, stopped=self._state == "stopped"
            )

    def _loop(self, generation: int, stop_event: threading.Event) -> None:
        try:
            seed_pending()
            while not stop_event.is_set():
                try:
                    result = run_batch(settings.backfill_batch_size)
                except Exception as exc:  # 单批异常不杀死线程，隔一个间隔重试
                    print(f"[backfill] 批次异常，稍后重试: {type(exc).__name__}: {exc}")
                    if stop_event.wait(settings.backfill_interval_seconds):
                        break
                    continue
                if result["finished"]:
                    break
                # 分批之间可中断地停顿，给在线改箱让出写窗口
                if stop_event.wait(settings.backfill_interval_seconds):
                    break
        finally:
            with self._lock:
                # 只收尾自己这一代：新一代已在跑时不得把它标成已停
                if self._generation == generation:
                    self._state = "stopped"


_runner = BackfillRunner()


def start_runner() -> dict[str, Any]:
    """启动后台自动回填。返回 started/state/background_running。

    state == "stopping" 表示上一轮尚未停稳，本次启动被拒绝（路由层转成 409）。
    """
    return _runner.start()


def stop_runner(timeout: float = 5.0) -> dict[str, Any]:
    """停止后台自动回填，最多等 timeout 秒。已落盘批次不受影响。

    返回 accepted/stopped/state/background_running：
      * accepted=False：本就没在运行；
      * stopped=True：已停稳（余下 pending 留待续跑）；
      * stopped=False 且 state="stopping"：已认领批次仍在收尾，停稳前拒绝再次 start。
    """
    return _runner.stop(timeout)


def runner_state() -> str:
    """后台线程生命周期状态：running / stopping / stopped。"""
    return _runner.state()
