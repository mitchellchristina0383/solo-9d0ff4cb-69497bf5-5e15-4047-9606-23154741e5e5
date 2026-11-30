"""后台回填启停接口生命周期自测（修复回归）。

覆盖任务要求的交错场景：
1. 停止未停稳：响应与进度查询都显示 stopping，此时启动被拒（409）
2. 停止只收尾已认领批次，余下运单留待续跑
3. 停稳后可重新启动；上一轮未返回的停止请求不得把新一轮标成已停
4. 收尾（stopping）期间扫描改箱与手动回填照常提交
5. 任何时刻不会有两轮后台线程并行回填

计时参数通过 settings 钩子调整（backfill_waybill_delay_seconds 模拟
"箱号明细还没写完"的慢批次），每个用例结束都恢复默认并确保线程停稳。
"""
from __future__ import annotations

import threading
import time

import pytest

from app import backfill
from app.config import settings

ORIGINAL_TIMING = (
    settings.backfill_waybill_delay_seconds,
    settings.backfill_stop_timeout_seconds,
    settings.backfill_interval_seconds,
)


@pytest.fixture()
def timing():
    """调整回填计时参数，用例结束恢复默认。"""

    def _set(waybill_delay: float, stop_timeout: float) -> None:
        object.__setattr__(settings, "backfill_waybill_delay_seconds", waybill_delay)
        object.__setattr__(settings, "backfill_stop_timeout_seconds", stop_timeout)

    yield _set
    (
        object.__setattr__(settings, "backfill_waybill_delay_seconds", ORIGINAL_TIMING[0]),
        object.__setattr__(settings, "backfill_stop_timeout_seconds", ORIGINAL_TIMING[1]),
        object.__setattr__(settings, "backfill_interval_seconds", ORIGINAL_TIMING[2]),
    )


@pytest.fixture(autouse=True)
def _runner_stopped_after_test():
    """每个用例结束后确保后台线程停稳，不污染下一个用例。"""
    yield
    backfill.stop_runner(timeout=5.0)
    deadline = time.monotonic() + 10
    while backfill.runner_state() != "stopped" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert backfill.runner_state() == "stopped", "用例收尾后后台线程仍未停稳"


def _status(client) -> dict:
    return client.get("/api/admin/backfill/status").json()


def _wait_for(cond, timeout: float = 10.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(interval)
    raise AssertionError("等待条件超时")


def _live_runner_threads() -> list[threading.Thread]:
    return [
        t
        for t in threading.enumerate()
        if t.name.startswith("backfill-runner") and t.is_alive()
    ]


# ------------------------------------------------------------ 基本应答

def test_stop_when_idle(client):
    r = client.post("/api/admin/backfill/stop").json()
    assert r["accepted"] is False
    assert r["stopped"] is True and r["state"] == "stopped"
    assert r["background_running"] is False
    s = _status(client)
    assert s["background_state"] == "stopped" and s["background_running"] is False


def test_start_idempotent_while_running(client, timing):
    timing(waybill_delay=0.5, stop_timeout=5.0)
    r1 = client.post("/api/admin/backfill/start").json()
    assert r1["started"] is True and r1["state"] == "running"
    r2 = client.post("/api/admin/backfill/start").json()
    assert r2["started"] is False and r2["state"] == "running"
    assert len(_live_runner_threads()) == 1


# ------------------------------------------------------------ 停止未停稳

def test_stop_timeout_shows_stopping_and_rejects_start(client, timing):
    # 单批 3 张 × 1s ≈ 3s，远超 0.3s 停止等待 → 停止请求必然在未停稳时返回
    timing(waybill_delay=1.0, stop_timeout=0.3)
    r = client.post("/api/admin/backfill/start").json()
    assert r["started"] is True
    # 等第一批被认领（线程进入批次内部）
    _wait_for(lambda: _status(client)["processing"] > 0)

    r = client.post("/api/admin/backfill/stop").json()
    assert r["accepted"] is True
    assert r["stopped"] is False and r["state"] == "stopping"

    # 进度查询同样显示正在停止
    s = _status(client)
    assert s["background_state"] == "stopping"
    assert s["background_running"] is True

    # stopping 期间拒绝启动
    r = client.post("/api/admin/backfill/start")
    assert r.status_code == 409
    assert r.json()["state"] == "stopping"

    # 收尾结束后停稳，可以重新启动
    _wait_for(lambda: _status(client)["background_state"] == "stopped")
    r = client.post("/api/admin/backfill/start").json()
    assert r["started"] is True and r["state"] == "running"
    assert len(_live_runner_threads()) == 1


def test_stop_finishes_only_claimed_batch(client, timing):
    # 停止等待 5s 足够一批（3 张 × 0.5s = 1.5s）收尾 → 一次调用即停稳
    timing(waybill_delay=0.5, stop_timeout=5.0)
    client.post("/api/admin/backfill/start")
    _wait_for(lambda: _status(client)["processing"] > 0)

    r = client.post("/api/admin/backfill/stop").json()
    assert r["stopped"] is True and r["state"] == "stopped"

    # 只收尾了已认领的一批（3 张），余下 5 张留待续跑
    s = _status(client)
    assert s["done"] == 3 and s["processing"] == 0 and s["pending"] == 5
    assert s["background_state"] == "stopped"

    # 续跑（手动补批）可以把剩余跑完
    rest = client.post("/api/admin/backfill/run?batch_size=10").json()
    assert rest["finished"] is True
    assert _status(client)["done"] == 8


# ------------------------------------------------------------ 收尾期间在线操作

def test_scan_and_manual_run_work_during_stopping(client, timing):
    timing(waybill_delay=1.0, stop_timeout=0.3)
    client.post("/api/admin/backfill/start")
    _wait_for(lambda: _status(client)["processing"] > 0)
    r = client.post("/api/admin/backfill/stop").json()
    assert r["state"] == "stopping"

    # 收尾期间：扫描端改箱照常（WB0008 不在第一批 WB0001-3 内）
    r = client.post("/api/scan/waybills/WB0008/boxes", json={"box_no": "BOX-DURING-STOP"})
    assert r.status_code == 200 and r.json()["changed"] is True

    # 收尾期间：手动回填照常（认领下一张 pending，即 WB0004）
    r = client.post("/api/admin/backfill/run?batch_size=1").json()
    assert r["claimed"] == 1 and r["processed_codes"] == ["WB0004"]

    # 等停稳后核对：第一批 3 张 + 手动 1 张 + 扫描物化 1 张
    _wait_for(lambda: _status(client)["background_state"] == "stopped")
    s = _status(client)
    assert s["done"] == 5 and s["pending"] == 3
    view = client.get("/api/scan/waybills/WB0008").json()
    assert "BOX-DURING-STOP" in view["boxes"]


# ------------------------------------------------------------ 再次启动的交错

def test_stale_stop_request_does_not_mark_new_round_stopped(client, timing):
    """上一轮尚未返回的停止请求，不得把新一轮标成已停。"""
    timing(waybill_delay=0.3, stop_timeout=5.0)
    client.post("/api/admin/backfill/start")
    _wait_for(lambda: _status(client)["processing"] > 0)

    # 在另一个线程里发停止请求：它会 join 到第一轮收尾结束才返回
    holder: dict = {}

    def _stop_in_background() -> None:
        holder["response"] = client.post("/api/admin/backfill/stop").json()

    t = threading.Thread(target=_stop_in_background, name="stale-stop-request")
    t.start()

    # 等第一轮停稳，立刻启动新一轮（此刻旧停止请求可能还没返回）
    _wait_for(lambda: _status(client)["background_state"] == "stopped")
    r = client.post("/api/admin/backfill/start").json()
    assert r["started"] is True and r["state"] == "running"

    t.join(timeout=10)
    assert not t.is_alive()
    assert holder["response"]["accepted"] is True

    # 旧停止请求返回后，新一轮必须仍在运行、进度继续推进
    _wait_for(lambda: len(_live_runner_threads()) == 1)
    s = _status(client)
    assert s["background_state"] == "running"
    _wait_for(lambda: _status(client)["done"] >= 6)

    # 新一轮可以正常停止
    r = client.post("/api/admin/backfill/stop").json()
    assert r["stopped"] is True


def test_restart_after_full_stop_runs_single_round_to_completion(client, timing):
    timing(waybill_delay=0.2, stop_timeout=5.0)
    client.post("/api/admin/backfill/start")
    _wait_for(lambda: _status(client)["processing"] > 0)
    r = client.post("/api/admin/backfill/stop").json()
    assert r["stopped"] is True
    done_at_stop = _status(client)["done"]
    assert done_at_stop == 3  # 只收尾了第一批

    # 停稳后重新启动：单线程跑完剩余全部
    r = client.post("/api/admin/backfill/start").json()
    assert r["started"] is True
    _wait_for(lambda: _status(client)["done"] == 8, timeout=15)
    _wait_for(lambda: _status(client)["background_state"] == "stopped", timeout=15)

    s = _status(client)
    assert s["done"] == 8 and s["pending"] == 0 and s["processing"] == 0
    # 跑完自动落 stopped，且任何时刻只有一轮线程（此处应已全部退出）
    _wait_for(lambda: len(_live_runner_threads()) == 0)


def test_no_parallel_rounds_across_stop_start_cycles(client, timing):
    """反复启停：任何时刻存活的后台线程不超过一个，进度只增不减。"""
    timing(waybill_delay=0.2, stop_timeout=5.0)
    last_done = 0
    for _ in range(3):
        r = client.post("/api/admin/backfill/start").json()
        assert r["started"] is True
        _wait_for(lambda: _status(client)["processing"] > 0 or _status(client)["done"] == 8)
        assert len(_live_runner_threads()) <= 1
        client.post("/api/admin/backfill/stop")
        _wait_for(lambda: _status(client)["background_state"] == "stopped")
        s = _status(client)
        assert s["done"] >= last_done  # 进度不回退
        last_done = s["done"]
    # 手动补跑剩余，全部完成
    client.post("/api/admin/backfill/run?batch_size=10")
    assert _status(client)["done"] == 8
