"""pytest 全局夹具：每个用例使用独立临时数据目录，互不污染。"""
from __future__ import annotations

import dataclasses
import os
import sqlite3
import sys

import pytest

# 确保能导入应用（无 Docker 环境下依赖装在 .pydeps）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPS = os.path.join(ROOT, ".pydeps")
if os.path.isdir(DEPS) and DEPS not in sys.path:
    sys.path.insert(0, DEPS)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.config import settings  # noqa: E402
from app.database import init_db  # noqa: E402

LEGACY_ROWS = [
    ("WB0001", "BOX-A1,BOX-A2,BOX-A3", 1),
    ("WB0002", "BOX-B1, BOX-B2 ,BOX-B3,BOX-B4", 2),
    ("WB0003", "", 1),
    ("WB0004", "BOX-D1,BOX-D1,BOX-D2", 1),
    ("WB0005", "BOX-E1,BOX-E2,BOX-E3,BOX-E4,BOX-E5", 3),
    ("WB0006", "BOX-F1,BOX-F2", 1),
    ("WB0007", "BOX-G1,BOX-G2,BOX-G3,BOX-G4,BOX-G5,BOX-G6", 1),
    ("WB0008", "BOX-H1", 5),
]


def _seed_legacy(path: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE legacy_waybills ("
            "code TEXT PRIMARY KEY, boxes_csv TEXT NOT NULL DEFAULT '', "
            "revision INTEGER NOT NULL DEFAULT 1)"
        )
        conn.executemany(
            "INSERT INTO legacy_waybills(code, boxes_csv, revision) VALUES (?, ?, ?)",
            LEGACY_ROWS,
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def client(tmp_path):
    """全新数据目录 + TestClient。"""
    legacy_path = str(tmp_path / "legacy.db")
    boxes_path = str(tmp_path / "boxes.db")
    _seed_legacy(legacy_path)

    # settings 是 frozen dataclass，用底层方式改指向临时库
    object.__setattr__(settings, "legacy_db_path", legacy_path)
    object.__setattr__(settings, "boxes_db_path", boxes_path)

    init_db()

    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c
