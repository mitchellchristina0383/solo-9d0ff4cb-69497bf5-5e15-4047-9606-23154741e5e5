"""端到端冒烟自测（独立临时数据目录，跑完即弃）。

覆盖需求中的硬场景：
  A. 分批回填 + 两端同修订同箱号
  B. 回填与改箱交错：改箱不等整批、已删箱号不被回填写回
  C. 旧端过期提交：409、当前箱号保留、拿新修订号重试成功
  D. 重启续跑：processing 回收、进度不丢
  E. 后台回填线程与在线改箱并发不冲突
  F. 启停接口：未停稳显示 stopping 并拒绝启动、只收尾已认领批次、
     收尾期间改箱/手动回填照常、停稳后可重启且旧停止请求不影响新一轮

用法： PYTHONPATH=.pydeps python3 scripts/smoke_test.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPS = os.path.join(ROOT, ".pydeps")
for p in (DEPS, ROOT):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((PASS if cond else FAIL, name, detail))
    print(f"[{PASS if cond else FAIL}] {name}" + (f" -- {detail}" if detail else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def wait_for(cond, timeout: float = 10.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return False


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="waybill-smoke-")
    legacy_path = os.path.join(tmp, "legacy.db")
    boxes_path = os.path.join(tmp, "boxes.db")

    # ---- 播种旧库样例（含空串、空白、重复） ----
    sample = [
        ("WB0001", "BOX-A1,BOX-A2,BOX-A3", 1),
        ("WB0002", " BOX-B1 ,BOX-B2,BOX-B3", 2),
        ("WB0003", "", 1),
        ("WB0004", "BOX-D1,BOX-D1,BOX-D2", 1),
        ("WB0005", "BOX-E1,BOX-E2,BOX-E3,BOX-E4,BOX-E5", 3),
        ("WB0006", "BOX-F1,BOX-F2", 1),
    ]
    conn = sqlite3.connect(legacy_path)
    conn.execute(
        "CREATE TABLE legacy_waybills (code TEXT PRIMARY KEY, boxes_csv TEXT, revision INTEGER)"
    )
    conn.executemany("INSERT INTO legacy_waybills VALUES (?,?,?)", sample)
    conn.commit()
    conn.close()

    os.environ["LEGACY_DB_PATH"] = legacy_path
    os.environ["BOXES_DB_PATH"] = boxes_path
    os.environ["BACKFILL_BATCH_SIZE"] = "2"
    os.environ["BACKFILL_INTERVAL"] = "0.05"

    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app
    from app.database import init_db
    from app import backfill

    # 环境变量在 settings 实例化前已就绪（本进程首次导入）
    check("配置指向临时库", settings.legacy_db_path == legacy_path)

    with TestClient(app) as c:
        # ---- A. 迁移前读视图 + 分批回填 ----
        v = c.get("/api/legacy/waybills/WB0001").json()
        check("A1 迁移前读旧字符串", v["source"] == "legacy_string" and v["boxes"] == ["BOX-A1", "BOX-A2", "BOX-A3"])
        check("A2 空串与重复箱号处理",
              c.get("/api/legacy/waybills/WB0003").json()["boxes"] == []
              and c.get("/api/legacy/waybills/WB0004").json()["boxes"] == ["BOX-D1", "BOX-D2"])

        b = c.post("/api/admin/backfill/run?batch_size=2").json()
        check("A3 首批认领2张", b["claimed"] == 2 and b["materialized"] == 2, str(b["processed_codes"]))

        lv = c.get("/api/legacy/waybills/WB0001").json()
        sv = c.get("/api/scan/waybills/WB0001").json()
        check("A4 两端同修订同箱号", lv == sv and lv["revision"] == 1 and lv["source"] == "detail")

        # ---- B. 回填与改箱交错 ----
        # WB0005 仍 pending，扫描端先删后增（即时物化），不等任何批次结束
        c.delete("/api/scan/waybills/WB0005/boxes/BOX-E3")
        c.post("/api/scan/waybills/WB0005/boxes", json={"box_no": "BOX-E9"})
        w5 = c.get("/api/scan/waybills/WB0005").json()
        check("B1 改箱即时生效（不等整批）",
              w5["boxes"] == ["BOX-E1", "BOX-E2", "BOX-E4", "BOX-E5", "BOX-E9"] and w5["revision"] == 5)

        c.post("/api/admin/backfill/run?batch_size=10")
        w5b = c.get("/api/scan/waybills/WB0005").json()
        check("B2 回填后已删箱号不复活",
              "BOX-E3" not in w5b["boxes"] and "BOX-E9" in w5b["boxes"] and w5b["revision"] == 5)
        st = c.get("/api/admin/backfill/status").json()
        check("B3 全部回填完成", st["done"] == 6 and st["pending"] == 0, str(st))

        # ---- C. 过期提交 ----
        first = c.get("/api/legacy/waybills/WB0002").json()
        c.post("/api/scan/waybills/WB0002/boxes", json={"box_no": "BOX-LATE"})
        r = c.put("/api/legacy/waybills/WB0002/boxes",
                  json={"expected_revision": first["revision"], "boxes": ["STALE"]})
        check("C1 过期提交返回409", r.status_code == 409, str(r.json()))
        body = r.json()
        check("C2 409带回当前修订号与当前箱号",
              body["current_revision"] == 3 and "BOX-LATE" in body["current_boxes"]
              and "STALE" not in body["current_boxes"])
        now = c.get("/api/legacy/waybills/WB0002").json()
        check("C3 当前箱号原样保留", now["revision"] == 3 and "STALE" not in now["boxes"])
        r2 = c.put("/api/legacy/waybills/WB0002/boxes",
                   json={"expected_revision": now["revision"], "boxes": ["FINAL-1", "FINAL-2"]})
        check("C4 新修订号重试成功",
              r2.status_code == 200 and r2.json()["boxes"] == ["FINAL-1", "FINAL-2"]
              and r2.json()["revision"] == 4)

        # ---- D. 重启续跑 ----
        # 造一个全新的部分回填现场：新库只回填 3 张，并把一张置 processing 模拟崩溃
        boxes2 = os.path.join(tmp, "boxes2.db")
        os.environ["BOXES_DB_PATH"] = boxes2
        object.__setattr__(settings, "boxes_db_path", boxes2)
        init_db()
        backfill.seed_pending()
        c.post("/api/admin/backfill/run?batch_size=3")
        with sqlite3.connect(boxes2) as cc:
            cc.execute("UPDATE backfill_state SET state='processing' WHERE waybill_code='WB0004'")
            cc.commit()
        # 模拟进程重启：再跑一次 init_db
        init_db()
        with sqlite3.connect(boxes2) as cc:
            state = cc.execute(
                "SELECT state FROM backfill_state WHERE waybill_code='WB0004'"
            ).fetchone()[0]
        check("D1 残留processing回收为pending", state == "pending")
        rest = c.post("/api/admin/backfill/run?batch_size=10").json()
        check("D2 重启后续跑完成", rest["finished"] and rest["done_total"] == 6, str(rest))
        check("D3 明细与旧端视图一致",
              c.get("/api/legacy/waybills/WB0004").json()["boxes"] == ["BOX-D1", "BOX-D2"])

        # ---- E. 后台线程并发（新数据目录重新演示） ----
        boxes3 = os.path.join(tmp, "boxes3.db")
        os.environ["BOXES_DB_PATH"] = boxes3
        object.__setattr__(settings, "boxes_db_path", boxes3)
        init_db()
        backfill.seed_pending()
        started = c.post("/api/admin/backfill/start").json()
        check("E1 后台回填启动", started["started"] is True)
        # 回填进行中不断发起在线改箱
        for i in range(10):
            c.post("/api/scan/waybills/WB0006/boxes", json={"box_no": f"BOX-LIVE-{i}"})
        c.post("/api/admin/backfill/stop")
        mid_st = c.get("/api/admin/backfill/status").json()
        # stop 是可中断的：剩余 pending 不丢，手动补跑即可续完
        c.post("/api/admin/backfill/run?batch_size=10")
        final_st = c.get("/api/admin/backfill/status").json()
        w6 = c.get("/api/scan/waybills/WB0006").json()
        check("E2 并发无冲突，停止后可续跑且在线箱号全在",
              final_st["done"] == 6 and final_st["pending"] == 0
              and all(f"BOX-LIVE-{i}" in w6["boxes"] for i in range(10)),
              f"mid={mid_st}, final={final_st}, w6_rev={w6['revision']}")

        # ---- F. 启停接口生命周期（慢批次模拟"箱号明细还没写完"） ----
        boxes4 = os.path.join(tmp, "boxes4.db")
        os.environ["BOXES_DB_PATH"] = boxes4
        object.__setattr__(settings, "boxes_db_path", boxes4)
        init_db()
        backfill.seed_pending()
        # 单批 2 张 × 1s ≈ 2s，远超 0.3s 停止等待 → 停止请求必然在未停稳时返回
        object.__setattr__(settings, "backfill_waybill_delay_seconds", 1.0)
        object.__setattr__(settings, "backfill_stop_timeout_seconds", 0.3)
        try:
            r = c.post("/api/admin/backfill/start").json()
            check("F1 启动后台回填", r["started"] is True and r["state"] == "running")
            check("F2 等第一批被认领",
                  wait_for(lambda: c.get("/api/admin/backfill/status").json()["processing"] > 0))

            r = c.post("/api/admin/backfill/stop").json()
            check("F3 未停稳时答复正在停止",
                  r["accepted"] is True and r["stopped"] is False and r["state"] == "stopping",
                  str(r))
            st = c.get("/api/admin/backfill/status").json()
            check("F4 进度查询同步显示正在停止",
                  st["background_state"] == "stopping" and st["background_running"] is True)

            r = c.post("/api/admin/backfill/start")
            check("F5 stopping 期间拒绝启动(409)",
                  r.status_code == 409 and r.json()["state"] == "stopping", str(r.status_code))

            # 收尾期间：扫描改箱与手动回填照常提交
            r = c.post("/api/scan/waybills/WB0006/boxes", json={"box_no": "BOX-DRAIN"})
            check("F6 收尾期间扫描改箱照常", r.status_code == 200 and r.json()["changed"] is True)
            r = c.post("/api/admin/backfill/run?batch_size=1").json()
            check("F7 收尾期间手动回填照常", r["claimed"] == 1, str(r["processed_codes"]))

            check("F8 收尾结束后停稳",
                  wait_for(lambda: c.get("/api/admin/backfill/status").json()
                           ["background_state"] == "stopped"))
            st = c.get("/api/admin/backfill/status").json()
            check("F9 只收尾已认领批次，余下留待续跑",
                  st["processing"] == 0 and st["pending"] > 0, str(st))

            # 在另一线程发停止请求（它会等新一轮收尾才返回），验证旧请求不影响新轮次
            r = c.post("/api/admin/backfill/start").json()
            check("F10 停稳后可重新启动", r["started"] is True)
            check("F11 等新一轮认领",
                  wait_for(lambda: c.get("/api/admin/backfill/status").json()["processing"] > 0))
            holder: dict = {}
            t = threading.Thread(
                target=lambda: holder.update(c.post("/api/admin/backfill/stop").json()),
                name="smoke-stale-stop",
            )
            t.start()
            check("F12 新一轮停稳",
                  wait_for(lambda: c.get("/api/admin/backfill/status").json()
                           ["background_state"] == "stopped"))
            t.join(timeout=10)
            r = c.post("/api/admin/backfill/start").json()
            check("F13 旧停止请求返回后新一轮照常启动",
                  r["started"] is True and r["state"] == "running", str(r))
            runners = [x for x in threading.enumerate()
                       if x.name.startswith("backfill-runner") and x.is_alive()]
            check("F14 任何时刻只有一轮后台线程", len(runners) == 1, str(len(runners)))
        finally:
            # 恢复计时并彻底停稳，再补跑剩余运单
            object.__setattr__(settings, "backfill_waybill_delay_seconds", 0.0)
            object.__setattr__(settings, "backfill_stop_timeout_seconds", 5.0)
            backfill.stop_runner(timeout=5.0)
            wait_for(lambda: backfill.runner_state() == "stopped")
        c.post("/api/admin/backfill/run?batch_size=10")
        st = c.get("/api/admin/backfill/status").json()
        w6 = c.get("/api/scan/waybills/WB0006").json()
        check("F15 续跑完成且收尾期间的改箱保留",
              st["done"] == 6 and st["pending"] == 0 and "BOX-DRAIN" in w6["boxes"],
              str(st))

    n_fail = sum(1 for r in results if r[0] == FAIL)
    print(f"\n冒烟自测结束: {len(results) - n_fail}/{len(results)} 通过"
          + (f"，失败 {n_fail}" if n_fail else "，全部通过"))
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
