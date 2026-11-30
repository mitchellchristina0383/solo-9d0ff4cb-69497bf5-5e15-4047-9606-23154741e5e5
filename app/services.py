"""业务逻辑层：统一读视图、物化（迁移）、整单换箱、逐箱增删。

一致性约定：
  * 所有写路径先拿 ``write_lock`` 再 ``BEGIN IMMEDIATE``；
  * 物化（materialize）是把旧字符串变成明细行的唯一入口，回填与在线接口共用；
  * 任何真实变更都让 revision + 1，无变化（幂等增删）不动修订号。
"""
from __future__ import annotations

import sqlite3

from .database import get_conn, transaction, write_lock


class WaybillNotFound(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"运单不存在: {code}")


class StaleRevision(Exception):
    """旧端携带的修订号已过期。"""

    def __init__(self, code: str, expected: int, current: int, current_boxes: list[str]):
        self.code = code
        self.expected = expected
        self.current = current
        self.current_boxes = current_boxes
        super().__init__(f"运单 {code} 修订号过期: 提交={expected}, 当前={current}")


def _validate_code(code: str) -> str:
    code = (code or "").strip()
    if not code:
        raise ValueError("运单号不能为空")
    if "," in code or len(code) > 64:
        raise ValueError("运单号非法")
    return code


def parse_legacy_boxes(csv_text: str | None) -> list[str]:
    """旧库逗号串 -> 去空白、去空项、保序去重后的箱号列表。"""
    if not csv_text:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for raw in csv_text.split(","):
        box = raw.strip()
        if box and box not in seen:
            seen.add(box)
            result.append(box)
    return result


def _legacy_row(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT code, boxes_csv, revision FROM legacy.legacy_waybills WHERE code = ?",
        (code,),
    ).fetchone()


def _legacy_all_codes(conn: sqlite3.Connection) -> list[str]:
    return [
        r["code"]
        for r in conn.execute(
            "SELECT code FROM legacy.legacy_waybills ORDER BY code"
        ).fetchall()
    ]


def _detail_row(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, code, revision FROM waybills WHERE code = ?", (code,)
    ).fetchone()


def _detail_boxes(conn: sqlite3.Connection, waybill_id: int) -> list[str]:
    return [
        r["box_no"]
        for r in conn.execute(
            "SELECT box_no FROM waybill_boxes WHERE waybill_id = ? ORDER BY position",
            (waybill_id,),
        ).fetchall()
    ]


def _upsert_state_done(conn: sqlite3.Connection, code: str) -> None:
    conn.execute(
        "INSERT INTO backfill_state(waybill_code, state, updated_at) "
        "VALUES (?, 'done', datetime('now')) "
        "ON CONFLICT(waybill_code) DO UPDATE SET state='done', error=NULL, "
        "updated_at=datetime('now')",
        (code,),
    )


def materialize_locked(conn: sqlite3.Connection, code: str) -> bool:
    """在已持锁、已开事务的连接上把运单物化为明细行。

    返回 True 表示本次新物化；False 表示明细已存在（在线改箱抢先物化、或重复回填）。
    已存在时绝不重写明细——这是"回填不能把已移除箱号写回来"的关键保证。
    """
    existing = _detail_row(conn, code)
    if existing is not None:
        # 明细为准：只补登回填状态，箱号一个都不动
        _upsert_state_done(conn, code)
        return False

    legacy = _legacy_row(conn, code)
    if legacy is None:
        raise WaybillNotFound(code)

    boxes = parse_legacy_boxes(legacy["boxes_csv"])
    cur = conn.execute(
        "INSERT INTO waybills(code, revision) VALUES (?, ?)",
        (code, int(legacy["revision"])),
    )
    waybill_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO waybill_boxes(waybill_id, box_no, position) VALUES (?, ?, ?)",
        [(waybill_id, box, idx) for idx, box in enumerate(boxes)],
    )
    _upsert_state_done(conn, code)
    return True


def _view_from_conn(conn: sqlite3.Connection, code: str) -> dict:
    detail = _detail_row(conn, code)
    if detail is not None:
        return {
            "code": code,
            "revision": int(detail["revision"]),
            "boxes": _detail_boxes(conn, detail["id"]),
            "backfilled": True,
            "source": "detail",
        }
    legacy = _legacy_row(conn, code)
    if legacy is None:
        raise WaybillNotFound(code)
    return {
        "code": code,
        "revision": int(legacy["revision"]),
        "boxes": parse_legacy_boxes(legacy["boxes_csv"]),
        "backfilled": False,
        "source": "legacy_string",
    }


def get_waybill(code: str) -> dict:
    """统一读视图：两端在同一修订下必然查到同一组箱号。"""
    code = _validate_code(code)
    with get_conn() as conn:
        return _view_from_conn(conn, code)


def list_waybills() -> list[dict]:
    with get_conn() as conn:
        codes = set(_legacy_all_codes(conn))
        codes.update(
            r["code"]
            for r in conn.execute("SELECT code FROM waybills").fetchall()
        )
        return [_view_from_conn(conn, c) for c in sorted(codes)]


def replace_boxes(code: str, expected_revision: int, boxes: list[str]) -> dict:
    """旧端整单换箱：乐观锁校验修订号，过期则整体回滚、当前箱号原样保留。"""
    code = _validate_code(code)
    with write_lock, get_conn() as conn, transaction(conn):
        materialize_locked(conn, code)
        row = _detail_row(conn, code)
        current_boxes = _detail_boxes(conn, row["id"])
        if int(row["revision"]) != expected_revision:
            # 抛异常触发 ROLLBACK：本事务内的物化（若有）也一并回滚，
            # 保证过期提交不会留下任何副作用
            raise StaleRevision(code, expected_revision, int(row["revision"]), current_boxes)
        conn.execute("DELETE FROM waybill_boxes WHERE waybill_id = ?", (row["id"],))
        conn.executemany(
            "INSERT INTO waybill_boxes(waybill_id, box_no, position) VALUES (?, ?, ?)",
            [(row["id"], box, idx) for idx, box in enumerate(boxes)],
        )
        conn.execute(
            "UPDATE waybills SET revision = revision + 1 WHERE id = ?", (row["id"],)
        )
        view = _view_from_conn(conn, code)
    return view


def _mutate_box(code: str, box_no: str, action: str) -> dict:
    """扫描端逐箱增删的共同实现；幂等，无实际变更时不推进修订号。"""
    code = _validate_code(code)
    with write_lock, get_conn() as conn, transaction(conn):
        materialize_locked(conn, code)
        row = _detail_row(conn, code)
        existing = set(_detail_boxes(conn, row["id"]))
        changed = False
        if action == "add":
            if box_no not in existing:
                # 用 MAX(position)+1 而不是列表长度：中间箱号被删后，
                # 长度会与历史 position 碰撞唯一约束
                next_pos = conn.execute(
                    "SELECT COALESCE(MAX(position) + 1, 0) FROM waybill_boxes "
                    "WHERE waybill_id = ?",
                    (row["id"],),
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO waybill_boxes(waybill_id, box_no, position) "
                    "VALUES (?, ?, ?)",
                    (row["id"], box_no, next_pos),
                )
                changed = True
        else:  # remove
            if box_no in existing:
                conn.execute(
                    "DELETE FROM waybill_boxes WHERE waybill_id = ? AND box_no = ?",
                    (row["id"], box_no),
                )
                changed = True
        if changed:
            conn.execute(
                "UPDATE waybills SET revision = revision + 1 WHERE id = ?", (row["id"],)
            )
        view = _view_from_conn(conn, code)
    return {"waybill": view, "changed": changed, "action": action}


def add_box(code: str, box_no: str) -> dict:
    return _mutate_box(code, box_no, "add")


def remove_box(code: str, box_no: str) -> dict:
    return _mutate_box(code, box_no, "remove")


def create_waybill(code: str, boxes: list[str]) -> dict:
    """演示用：直接登记一张以明细为准的运单（旧库里不存在）。"""
    code = _validate_code(code)
    with write_lock, get_conn() as conn, transaction(conn):
        if _detail_row(conn, code) is not None or _legacy_row(conn, code) is not None:
            raise ValueError(f"运单已存在: {code}")
        cur = conn.execute(
            "INSERT INTO waybills(code, revision) VALUES (?, 1)", (code,)
        )
        waybill_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO waybill_boxes(waybill_id, box_no, position) VALUES (?, ?, ?)",
            [(waybill_id, box, idx) for idx, box in enumerate(boxes)],
        )
        _upsert_state_done(conn, code)
        view = _view_from_conn(conn, code)
    return view


def get_legacy_raw(code: str) -> dict:
    code = _validate_code(code)
    with get_conn() as conn:
        row = _legacy_row(conn, code)
        if row is None:
            raise WaybillNotFound(code)
        return {"code": row["code"], "boxes_csv": row["boxes_csv"], "revision": row["revision"]}
