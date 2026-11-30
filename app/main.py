"""FastAPI 入口：旧端、扫描端、回填管理端三组读写入口。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from . import backfill, services
from .config import settings
from .database import init_db
from .models import (
    BackfillBatchResult,
    BackfillStartResult,
    BackfillStatus,
    BackfillStopResult,
    BoxOperation,
    LegacyReplaceRequest,
    LegacyWaybillPayload,
    ScanResult,
    WaybillView,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    backfill.seed_pending()
    yield
    backfill.stop_runner()


app = FastAPI(
    title="运单箱号迁移服务",
    description=(
        "旧库逗号分隔箱号串 → SQLite 明细行。\n\n"
        "- 旧端：整单读 / 凭修订号整单换箱（乐观锁，过期退回并保留当前箱号）\n"
        "- 扫描端：逐箱增删\n"
        "- 管理端：分批回填，可与在线改箱交错，重启续跑"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def _not_found(code: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"运单不存在: {code}")


# ---------------------------------------------------------------- 旧端

@app.get(
    "/api/legacy/waybills/{code}",
    response_model=WaybillView,
    summary="旧端：读取运单当前箱号与修订号",
    tags=["旧端（整单）"],
)
def legacy_get_waybill(code: str) -> dict:
    try:
        return services.get_waybill(code)
    except services.WaybillNotFound:
        raise _not_found(code)


@app.get(
    "/api/legacy/waybills",
    response_model=list[WaybillView],
    summary="旧端：列出全部运单",
    tags=["旧端（整单）"],
)
def legacy_list_waybills() -> list[dict]:
    return services.list_waybills()


@app.put(
    "/api/legacy/waybills/{code}/boxes",
    response_model=WaybillView,
    summary="旧端：凭修订号整单换箱（修订号过期返回 409，当前箱号保留）",
    tags=["旧端（整单）"],
)
def legacy_replace_boxes(code: str, payload: LegacyReplaceRequest) -> dict:
    try:
        return services.replace_boxes(code, payload.expected_revision, payload.boxes)
    except services.WaybillNotFound:
        raise _not_found(code)
    except services.StaleRevision as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "修订号已过期，请重新读取最新修订号后再提交",
                "code": exc.code,
                "submitted_revision": exc.expected,
                "current_revision": exc.current,
                "current_boxes": exc.current_boxes,
            },
        )


# ---------------------------------------------------------------- 扫描端

@app.get(
    "/api/scan/waybills/{code}",
    response_model=WaybillView,
    summary="扫描端：读取运单箱号（与旧端同一读视图）",
    tags=["扫描端（逐箱）"],
)
def scan_get_waybill(code: str) -> dict:
    try:
        return services.get_waybill(code)
    except services.WaybillNotFound:
        raise _not_found(code)


@app.post(
    "/api/scan/waybills/{code}/boxes",
    response_model=ScanResult,
    summary="扫描端：逐箱加入（已存在则幂等，不推进修订号）",
    tags=["扫描端（逐箱）"],
)
def scan_add_box(code: str, op: BoxOperation) -> dict:
    try:
        return services.add_box(code, op.box_no)
    except services.WaybillNotFound:
        raise _not_found(code)


@app.delete(
    "/api/scan/waybills/{code}/boxes/{box_no}",
    response_model=ScanResult,
    summary="扫描端：逐箱移除（不存在则幂等，不推进修订号）",
    tags=["扫描端（逐箱）"],
)
def scan_remove_box(code: str, box_no: str) -> dict:
    try:
        return services.remove_box(code, box_no)
    except services.WaybillNotFound:
        raise _not_found(code)


# ---------------------------------------------------------------- 回填管理端

@app.post(
    "/api/admin/backfill/run",
    response_model=BackfillBatchResult,
    summary="同步跑一批回填（改箱不必等整批结束，随时可交错调用）",
    tags=["回填管理"],
)
def admin_run_batch(batch_size: int = Query(3, ge=1, le=500)) -> dict:
    return backfill.run_batch(batch_size)


@app.post(
    "/api/admin/backfill/start",
    response_model=BackfillStartResult,
    responses={409: {"description": "上一轮尚未停稳（stopping），拒绝启动"}},
    summary="启动后台自动回填（上一轮 stopping 收尾期间拒绝启动，返回 409）",
    tags=["回填管理"],
)
def admin_start_backfill() -> dict | JSONResponse:
    result = backfill.start_runner()
    if result["state"] == "stopping":
        return JSONResponse(
            status_code=409,
            content={
                "detail": "上一轮后台回填正在停止收尾，尚未停稳，请待停稳后再启动",
                **result,
            },
        )
    return result


@app.post(
    "/api/admin/backfill/stop",
    response_model=BackfillStopResult,
    summary=(
        "停止后台自动回填：已认领批次收尾后停稳，余下运单留待续跑；"
        f"最多等 {settings.backfill_stop_timeout_seconds:g} 秒，"
        "未停稳时答复 stopping（此时拒绝再次 start）"
    ),
    tags=["回填管理"],
)
def admin_stop_backfill() -> dict:
    return backfill.stop_runner(timeout=settings.backfill_stop_timeout_seconds)


@app.get(
    "/api/admin/backfill/status",
    response_model=BackfillStatus,
    summary="回填进度",
    tags=["回填管理"],
)
def admin_backfill_status() -> dict:
    return backfill.get_status()


@app.post(
    "/api/admin/backfill/retry-failed",
    summary="把失败运单重新置为待处理",
    tags=["回填管理"],
)
def admin_retry_failed() -> dict:
    n = backfill.retry_failed()
    return {"reset": n}


# ---------------------------------------------------------------- 演示辅助

@app.post(
    "/api/demo/waybills/{code}",
    response_model=WaybillView,
    summary="演示：新建一张以明细为准的运单（旧库中不存在）",
    tags=["演示辅助"],
)
def demo_create_waybill(code: str, boxes: list[str] = Query(default_factory=list)) -> dict:
    try:
        cleaned: list[str] = []
        for b in boxes:
            b = b.strip()
            if not b:
                raise HTTPException(status_code=422, detail="箱号不能为空")
            if "," in b:
                raise HTTPException(status_code=422, detail="单个箱号不能包含逗号")
            cleaned.append(b)
        if len(set(cleaned)) != len(cleaned):
            raise HTTPException(status_code=422, detail="箱号列表存在重复项")
        return services.create_waybill(code, cleaned)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get(
    "/api/demo/legacy/{code}",
    response_model=LegacyWaybillPayload,
    summary="演示：查看旧库原始逗号串",
    tags=["演示辅助"],
)
def demo_legacy_raw(code: str) -> dict:
    try:
        return services.get_legacy_raw(code)
    except services.WaybillNotFound:
        raise _not_found(code)


@app.get("/health", tags=["演示辅助"])
def health() -> dict:
    return {"status": "ok"}
