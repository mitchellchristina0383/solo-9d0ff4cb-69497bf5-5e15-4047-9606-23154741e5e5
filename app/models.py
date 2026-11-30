"""HTTP 报文模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


def _validate_box_no(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("箱号不能为空")
    if "," in value:
        raise ValueError("单个箱号不能包含逗号，逗号分隔属于旧格式")
    if len(value) > 64:
        raise ValueError("箱号长度不能超过 64")
    return value


class WaybillView(BaseModel):
    """统一读视图：旧端、扫描端拿到的结构完全一致。"""

    code: str
    revision: int
    boxes: list[str]
    backfilled: bool = Field(description="是否已物化为明细行（明细为准）")
    source: str = Field(description="legacy_string=旧字符串实时拆分；detail=新库明细")


class LegacyReplaceRequest(BaseModel):
    """旧端整单换箱，必须携带读到的修订号。"""

    expected_revision: int = Field(ge=1)
    boxes: list[str]

    @field_validator("boxes")
    @classmethod
    def _check_boxes(cls, values: list[str]) -> list[str]:
        cleaned = [_validate_box_no(v) for v in values]
        # 整单语义：重复箱号没有意义，直接拒绝而不是悄悄去重
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("箱号列表存在重复项")
        return cleaned


class BoxOperation(BaseModel):
    """扫描端逐箱增删。"""

    box_no: str

    @field_validator("box_no")
    @classmethod
    def _check_box(cls, value: str) -> str:
        return _validate_box_no(value)


class ScanResult(BaseModel):
    waybill: WaybillView
    changed: bool = Field(description="本次操作是否真的改变了箱号集合")
    action: str


class BackfillBatchResult(BaseModel):
    claimed: int
    materialized: int
    skipped_already_materialized: int
    failed: int
    done_total: int
    pending_total: int
    processed_codes: list[str]
    finished: bool


class BackfillStatus(BaseModel):
    pending: int
    processing: int
    done: int
    failed: int
    total_known: int
    legacy_total: int
    background_state: str = Field(
        description="后台回填生命周期：running=运行中；stopping=停止收尾中（未停稳，拒绝启动）；stopped=已停稳"
    )
    background_running: bool = Field(
        description="后台线程是否仍存活（running 或 stopping）；为 false 才表示彻底停稳"
    )


class BackfillStartResult(BaseModel):
    started: bool = Field(description="本次调用是否真正启动了新一轮")
    state: str = Field(description="running / stopping / stopped")
    background_running: bool


class BackfillStopResult(BaseModel):
    accepted: bool = Field(description="本次请求是否受理了停止（本就在运行或收尾中）")
    stopped: bool = Field(description="答复时是否已停稳；False 表示仍在收尾（stopping）")
    state: str = Field(description="running / stopping / stopped")
    background_running: bool


class LegacyWaybillPayload(BaseModel):
    """旧库原始内容（调试/演示用）。"""

    code: str
    boxes_csv: str
    revision: int
