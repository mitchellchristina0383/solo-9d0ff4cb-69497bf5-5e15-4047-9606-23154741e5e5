"""分批回填。

状态机：pending -> processing -> done / failed
  * 认领与物化分开事务：每张运单独立提交，批内单张失败不影响其他运单；
  * 物化复用 services.materialize_locked，明细已存在则跳过（只补登 done），
    因此在线改箱过的运单不会被旧字符串覆盖；
  * 进度全部落盘在 backfill_state，后台线程只做"不断跑小批次"，进程重启后可继续。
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

    materialized = 0
    skipped = 0
    failed = 0
    for code in codes:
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


def get_status() -> dict[str, int]:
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
    return {
        "pending": counts.get("pending", 0),
        "processing": counts.get("processing", 0),
        "done": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "total_known": sum(counts.values()),
        "legacy_total": legacy_total,
        "background_running": int(_runner.running),
    }


class BackfillRunner:
    """后台回填线程：循环跑小批次，直到没有 pending 或收到停止信号。"""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.running = False
        self._lock = threading.Lock()

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self._stop.clear()
            self.running = True
            self._thread = threading.Thread(
                target=self._loop, name="backfill-runner", daemon=True
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        with self._lock:
            if not self.running:
                return False
            self._stop.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        with self._lock:
            self.running = False
        return True

    def _loop(self) -> None:
        try:
            seed_pending()
            while not self._stop.is_set():
                result = run_batch(settings.backfill_batch_size)
                if result["finished"]:
                    break
                # 分批之间可中断地停顿，给在线改箱让出写窗口
                if self._stop.wait(settings.backfill_interval_seconds):
                    break
        finally:
            self.running = False


_runner = BackfillRunner()


def start_runner() -> bool:
    """启动后台自动回填；已在运行时返回 False。"""
    return _runner.start()


def stop_runner() -> bool:
    """停止后台自动回填；未在运行时返回 False。已落盘批次不受影响。"""
    return _runner.stop()


def runner_is_running() -> bool:
    return _runner.running
