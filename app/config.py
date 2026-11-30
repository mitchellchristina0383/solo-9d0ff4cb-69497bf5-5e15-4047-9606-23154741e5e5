"""运行期配置，全部可通过环境变量覆盖。"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _data_path(filename: str) -> str:
    data_dir = os.environ.get("APP_DATA_DIR", os.path.join(os.getcwd(), "data"))
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, filename)


@dataclass(frozen=True)
class Settings:
    # 旧库：逗号分隔箱号串 + 修订号，服务全程只读
    legacy_db_path: str = os.environ.get("LEGACY_DB_PATH", _data_path("legacy.db"))
    # 新库：运单头、箱号明细行、回填状态
    boxes_db_path: str = os.environ.get("BOXES_DB_PATH", _data_path("boxes.db"))
    # 后台自动回填每批处理的运单数
    backfill_batch_size: int = int(os.environ.get("BACKFILL_BATCH_SIZE", "3"))
    # 两批之间的停顿秒，给在线改箱让出写窗口，也便于演示交错
    backfill_interval_seconds: float = float(os.environ.get("BACKFILL_INTERVAL", "0.2"))


settings = Settings()
