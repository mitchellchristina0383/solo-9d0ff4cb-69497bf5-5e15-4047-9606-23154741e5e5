"""生成旧库样例 data/legacy.db。

旧库表结构（模拟迁移前的遗留系统）：
  legacy_waybills(code TEXT PRIMARY KEY, boxes_csv TEXT, revision INTEGER)
箱号以逗号分隔字符串存放，revision 是遗留系统自己维护的修订号。
脚本幂等：库文件已存在时不做任何改动，保证重启不丢演示数据。
"""
from __future__ import annotations

import os
import sqlite3
import sys

# 允许直接 `python3 scripts/seed_legacy.py` 运行
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import settings  # noqa: E402

SAMPLE_ROWS = [
    # code, boxes_csv, revision
    ("WB0001", "BOX-A1,BOX-A2,BOX-A3", 1),
    ("WB0002", "BOX-B1, BOX-B2 ,BOX-B3,BOX-B4", 2),  # 含空白
    ("WB0003", "", 1),                                  # 空箱串
    ("WB0004", "BOX-D1,BOX-D1,BOX-D2", 1),             # 含重复箱号
    ("WB0005", "BOX-E1,BOX-E2,BOX-E3,BOX-E4,BOX-E5", 3),
    ("WB0006", "BOX-F1,BOX-F2", 1),
    ("WB0007", "BOX-G1,BOX-G2,BOX-G3,BOX-G4,BOX-G5,BOX-G6", 1),
    ("WB0008", "BOX-H1", 5),
    ("WB0009", "BOX-I1,BOX-I2,BOX-I3", 1),
    ("WB0010", "BOX-J1,BOX-J2,BOX-J3,BOX-J4", 1),
]


def main() -> int:
    path = settings.legacy_db_path
    if os.path.exists(path):
        print(f"[seed] 旧库已存在，跳过播种: {path}")
        return 0

    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            CREATE TABLE legacy_waybills (
                code      TEXT PRIMARY KEY,
                boxes_csv TEXT NOT NULL DEFAULT '',
                revision  INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.executemany(
            "INSERT INTO legacy_waybills(code, boxes_csv, revision) VALUES (?, ?, ?)",
            SAMPLE_ROWS,
        )
        conn.commit()
    finally:
        conn.close()
    print(f"[seed] 已播种旧库样例 {len(SAMPLE_ROWS)} 张运单: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
