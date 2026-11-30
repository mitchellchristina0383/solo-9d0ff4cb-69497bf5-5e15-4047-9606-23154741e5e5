"""关键场景自测：

1. 旧库迁移前读视图（字符串拆分、空白、空串、重复箱号）
2. 分批回填 + 同一修订两端同视图
3. 回填与在线改箱交错：先删箱再回填，已删箱号不复活
4. 过期整单换箱：409、当前箱号保留、修订号不变
5. 扫描端逐箱增删幂等
6. 重启续跑：processing 回收、进度不丢、明细为准
"""
from __future__ import annotations

import sqlite3

from app.config import settings
from app.database import init_db
from app.services import parse_legacy_boxes


# ------------------------------------------------------------ 纯函数

def test_parse_legacy_boxes():
    assert parse_legacy_boxes("BOX-A1,BOX-A2,BOX-A3") == ["BOX-A1", "BOX-A2", "BOX-A3"]
    assert parse_legacy_boxes(" B1 , B2 , , B1 ") == ["B1", "B2"]
    assert parse_legacy_boxes("") == []
    assert parse_legacy_boxes(None) == []
    assert parse_legacy_boxes("X,X,X,Y") == ["X", "Y"]


# ------------------------------------------------------------ 迁移前读视图

def test_read_before_backfill_uses_legacy_string(client):
    r = client.get("/api/legacy/waybills/WB0001")
    assert r.status_code == 200
    body = r.json()
    assert body["boxes"] == ["BOX-A1", "BOX-A2", "BOX-A3"]
    assert body["revision"] == 1
    assert body["backfilled"] is False
    assert body["source"] == "legacy_string"

    # 空白被裁剪
    assert client.get("/api/legacy/waybills/WB0002").json()["boxes"] == [
        "BOX-B1", "BOX-B2", "BOX-B3", "BOX-B4"
    ]
    # 空箱串
    assert client.get("/api/legacy/waybills/WB0003").json()["boxes"] == []
    # 重复箱号去重
    assert client.get("/api/legacy/waybills/WB0004").json()["boxes"] == [
        "BOX-D1", "BOX-D2"
    ]
    # 旧库修订号原样带出
    assert client.get("/api/legacy/waybills/WB0008").json()["revision"] == 5


def test_not_found(client):
    assert client.get("/api/legacy/waybills/NOPE").status_code == 404
    assert client.post("/api/scan/waybills/NOPE/boxes", json={"box_no": "X"}).status_code == 404


# ------------------------------------------------------------ 分批回填

def test_backfill_batches_and_detail_becomes_source(client):
    s = client.get("/api/admin/backfill/status").json()
    assert s["pending"] == 8 and s["done"] == 0

    b1 = client.post("/api/admin/backfill/run?batch_size=3").json()
    assert b1["claimed"] == 3 and b1["materialized"] == 3
    assert b1["processed_codes"] == ["WB0001", "WB0002", "WB0003"]

    view = client.get("/api/legacy/waybills/WB0001").json()
    assert view["backfilled"] is True and view["source"] == "detail"
    # 修订号沿用旧库
    assert view["revision"] == 1

    # 已回填运单以明细为准：直接核对新库明细行
    conn = sqlite3.connect(settings.boxes_db_path)
    rows = conn.execute(
        "SELECT b.box_no FROM waybill_boxes b JOIN waybills w ON w.id=b.waybill_id "
        "WHERE w.code='WB0001' ORDER BY b.position"
    ).fetchall()
    conn.close()
    assert [r[0] for r in rows] == ["BOX-A1", "BOX-A2", "BOX-A3"]


def test_same_revision_same_boxes_on_both_ends(client):
    client.post("/api/admin/backfill/run?batch_size=8")
    for code in ["WB0001", "WB0004", "WB0008"]:
        legacy_view = client.get(f"/api/legacy/waybills/{code}").json()
        scan_view = client.get(f"/api/scan/waybills/{code}").json()
        assert legacy_view == scan_view
        assert legacy_view["revision"] == scan_view["revision"]
        assert legacy_view["boxes"] == scan_view["boxes"]


def test_backfill_finished_status(client):
    r1 = client.post("/api/admin/backfill/run?batch_size=3").json()
    r2 = client.post("/api/admin/backfill/run?batch_size=10").json()
    assert r1["finished"] is False
    assert r2["finished"] is True and r2["claimed"] == 5
    status = client.get("/api/admin/backfill/status").json()
    assert status["done"] == 8 and status["pending"] == 0
    # 没有新工作时空跑
    again = client.post("/api/admin/backfill/run?batch_size=5").json()
    assert again["claimed"] == 0 and again["finished"] is True


# ------------------------------------------------------------ 回填 × 改箱交错

def test_scan_remove_then_backfill_does_not_resurrect_boxes(client):
    # WB0005 尚未回填：扫描端先删一个箱（触发即时物化），再增一个新箱
    r = client.delete("/api/scan/waybills/WB0005/boxes/BOX-E3")
    assert r.status_code == 200 and r.json()["changed"] is True
    r = client.post("/api/scan/waybills/WB0005/boxes", json={"box_no": "BOX-E9"})
    assert r.json()["changed"] is True
    view = client.get("/api/scan/waybills/WB0005").json()
    assert view["boxes"] == ["BOX-E1", "BOX-E2", "BOX-E4", "BOX-E5", "BOX-E9"]
    # 旧库 revision=3，物化沿用后 +2（删、增各一次真实变更）
    assert view["revision"] == 5

    # 在线物化时已顺带补登 done：回填认领的是 pending，不会再碰 WB0005
    conn = sqlite3.connect(settings.boxes_db_path)
    state = conn.execute(
        "SELECT state FROM backfill_state WHERE waybill_code='WB0005'"
    ).fetchone()[0]
    conn.close()
    assert state == "done"

    batch = client.post("/api/admin/backfill/run?batch_size=8").json()
    assert "WB0005" not in batch["processed_codes"]
    after = client.get("/api/scan/waybills/WB0005").json()
    assert after["boxes"] == ["BOX-E1", "BOX-E2", "BOX-E4", "BOX-E5", "BOX-E9"]
    assert "BOX-E3" not in after["boxes"]  # 已移除箱号没有被回填写回
    assert after["revision"] == 5


def test_legacy_replace_on_pending_waybill_then_backfill(client):
    # 对未回填运单做旧端整单换箱：物化 + 换箱在同一事务
    current = client.get("/api/legacy/waybills/WB0006").json()
    r = client.put(
        "/api/legacy/waybills/WB0006/boxes",
        json={"expected_revision": current["revision"], "boxes": ["NEW-1", "NEW-2"]},
    )
    assert r.status_code == 200
    assert r.json()["boxes"] == ["NEW-1", "NEW-2"]
    assert r.json()["revision"] == 2

    client.post("/api/admin/backfill/run?batch_size=8")
    after = client.get("/api/legacy/waybills/WB0006").json()
    assert after["boxes"] == ["NEW-1", "NEW-2"]  # 旧字符串没有覆盖在线改动


def test_backfill_skips_existing_detail_without_touching_boxes(client):
    """明细已存在但状态仍是 pending：批次只补登状态，绝不重写箱号。"""
    # 扫描端物化 WB0007 后，把状态人为拨回 pending（模拟状态与明细不一致）
    client.post("/api/scan/waybills/WB0007/boxes", json={"box_no": "BOX-G9"})
    conn = sqlite3.connect(settings.boxes_db_path)
    conn.execute(
        "UPDATE backfill_state SET state='pending' WHERE waybill_code='WB0007'"
    )
    conn.commit()
    conn.close()

    batch = client.post("/api/admin/backfill/run?batch_size=8").json()
    assert "WB0007" in batch["processed_codes"]
    assert batch["skipped_already_materialized"] >= 1
    view = client.get("/api/scan/waybills/WB0007").json()
    assert "BOX-G9" in view["boxes"]  # 在线新增的箱号保留，明细没有被旧字符串覆盖


def test_interleaved_batch_does_not_wait(client):
    """回填分批之间在线改箱立即生效，不必等整批结束。"""
    client.post("/api/admin/backfill/run?batch_size=2")  # 处理 WB0001,WB0002
    # WB0007 还在 pending，此时扫描端操作立即生效
    r = client.post("/api/scan/waybills/WB0007/boxes", json={"box_no": "BOX-G9"})
    assert r.status_code == 200 and r.json()["changed"] is True
    assert "BOX-G9" in client.get("/api/scan/waybills/WB0007").json()["boxes"]
    # 回填继续
    client.post("/api/admin/backfill/run?batch_size=8")
    view = client.get("/api/scan/waybills/WB0007").json()
    assert "BOX-G9" in view["boxes"] and len(view["boxes"]) == 7


# ------------------------------------------------------------ 过期提交

def test_stale_replace_rejected_and_boxes_preserved(client):
    client.post("/api/admin/backfill/run?batch_size=8")
    first = client.get("/api/legacy/waybills/WB0001").json()

    # 扫描端先改一次，修订号推进
    client.post("/api/scan/waybills/WB0001/boxes", json={"box_no": "BOX-LATE"})

    # 旧端拿着过期修订号整单换箱
    r = client.put(
        "/api/legacy/waybills/WB0001/boxes",
        json={"expected_revision": first["revision"], "boxes": ["STALE-1"]},
    )
    assert r.status_code == 409
    body = r.json()
    assert body["submitted_revision"] == 1
    assert body["current_revision"] == 2
    assert "BOX-LATE" in body["current_boxes"]
    assert "STALE-1" not in body["current_boxes"]

    # 当前箱号与修订号原样保留
    now = client.get("/api/legacy/waybills/WB0001").json()
    assert now["revision"] == 2
    assert now["boxes"] == ["BOX-A1", "BOX-A2", "BOX-A3", "BOX-LATE"]

    # 用最新修订号重试 -> 成功
    r2 = client.put(
        "/api/legacy/waybills/WB0001/boxes",
        json={"expected_revision": now["revision"], "boxes": ["FINAL-1", "FINAL-2"]},
    )
    assert r2.status_code == 200
    assert r2.json()["boxes"] == ["FINAL-1", "FINAL-2"]
    assert r2.json()["revision"] == 3


def test_stale_replace_on_pending_waybill_rolls_back_materialization(client):
    """未物化运单的过期提交：物化随事务回滚，运单保持 pending + 旧字符串视图。"""
    r = client.put(
        "/api/legacy/waybills/WB0006/boxes",
        json={"expected_revision": 999, "boxes": ["X"]},
    )
    assert r.status_code == 409
    view = client.get("/api/legacy/waybills/WB0006").json()
    assert view["backfilled"] is False
    assert view["boxes"] == ["BOX-F1", "BOX-F2"]

    conn = sqlite3.connect(settings.boxes_db_path)
    n = conn.execute("SELECT COUNT(*) FROM waybills WHERE code='WB0006'").fetchone()[0]
    state = conn.execute(
        "SELECT state FROM backfill_state WHERE waybill_code='WB0006'"
    ).fetchone()[0]
    conn.close()
    assert n == 0 and state == "pending"


# ------------------------------------------------------------ 扫描端幂等

def test_scan_idempotent_ops_keep_revision(client):
    r1 = client.post("/api/scan/waybills/WB0001/boxes", json={"box_no": "BOX-A1"})
    assert r1.json()["changed"] is False
    assert r1.json()["waybill"]["revision"] == 1  # 无变化不推进修订号

    r2 = client.delete("/api/scan/waybills/WB0001/boxes/BOX-NOPE")
    assert r2.json()["changed"] is False
    assert r2.json()["waybill"]["revision"] == 1

    r3 = client.delete("/api/scan/waybills/WB0001/boxes/BOX-A2")
    assert r3.json()["changed"] is True
    assert r3.json()["waybill"]["revision"] == 2


def test_invalid_box_payloads(client):
    r = client.post("/api/scan/waybills/WB0001/boxes", json={"box_no": "  "})
    assert r.status_code == 422
    r = client.put(
        "/api/legacy/waybills/WB0001/boxes",
        json={"expected_revision": 1, "boxes": ["A", "A"]},
    )
    assert r.status_code == 422
    r = client.put(
        "/api/legacy/waybills/WB0001/boxes",
        json={"expected_revision": 1, "boxes": ["A,B"]},
    )
    assert r.status_code == 422


# ------------------------------------------------------------ 重启续跑

def test_restart_resumes_backfill(client, tmp_path):
    # 先回填一批
    client.post("/api/admin/backfill/run?batch_size=3")
    # 手工把一张 pending 置成 processing，模拟进程在批次中间崩溃
    conn = sqlite3.connect(settings.boxes_db_path)
    conn.execute(
        "UPDATE backfill_state SET state='processing' WHERE waybill_code='WB0004'"
    )
    conn.commit()
    conn.close()

    # “重启”：重新建表初始化（实际进程会重新 ATTACH、执行 init_db）
    init_db()
    conn = sqlite3.connect(settings.boxes_db_path)
    state = conn.execute(
        "SELECT state FROM backfill_state WHERE waybill_code='WB0004'"
    ).fetchone()[0]
    conn.close()
    assert state == "pending"  # 残留 processing 已回收

    # 续跑剩余全部
    rest = client.post("/api/admin/backfill/run?batch_size=10").json()
    assert rest["finished"] is True
    status = client.get("/api/admin/backfill/status").json()
    assert status["done"] == 8 and status["processing"] == 0

    # 已回填明细与旧端视图一致，重复箱号已按规则去重
    view = client.get("/api/legacy/waybills/WB0004").json()
    assert view["backfilled"] is True
    assert view["boxes"] == ["BOX-D1", "BOX-D2"]


def test_restart_keeps_online_changes(client, tmp_path):
    """重启后在线改过的明细不被后续回填覆盖。"""
    client.delete("/api/scan/waybills/WB0002/boxes/BOX-B2")
    client.post("/api/admin/backfill/run?batch_size=2")  # WB0001 + 已物化的 WB0002(跳过)

    init_db()  # 模拟重启
    client.post("/api/admin/backfill/run?batch_size=10")

    view = client.get("/api/scan/waybills/WB0002").json()
    assert "BOX-B2" not in view["boxes"]
    assert view["boxes"] == ["BOX-B1", "BOX-B3", "BOX-B4"]
