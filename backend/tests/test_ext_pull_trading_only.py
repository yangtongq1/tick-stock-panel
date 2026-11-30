"""间隔制拉取的 trading_only 修复 — 周六日不再拉取。

回归 (2026-11-28/29 板块资金流): schedule_trading_only=True 此前只在
固定时刻制 (_run_daily_at) 生效, 间隔制 (_run_loop) 全天照跑 — 周末
快照接口返回上一交易日数据, 全天 11 批写进周末分区, 污染时序。
修复: _run_loop 每轮同样过 _is_scheduled_day, 周六日记 skipped 跳过。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from app.services import ext_pull

_orig_sleep = asyncio.sleep
from app.services.ext_data import ExtConfig, ExtField, PullConfig


def _config(trading_only: bool = True) -> ExtConfig:
    return ExtConfig(
        id="ext_weekend",
        label="周末跳过测试",
        mode="timeseries",
        fields=[ExtField(name="symbol", dtype="string", label="代码")],
        pull=PullConfig(
            url="http://127.0.0.1:3021/test",
            schedule_minutes=30,
            schedule_trading_only=trading_only,
            enabled=True,
        ),
    )


@pytest.mark.asyncio
async def test_run_loop_skips_weekend_when_trading_only(monkeypatch, tmp_path):
    """周六 (interval + trading_only) → 不执行拉取, 记 skipped。"""
    # 周六 2026-11-28 10:00 (北京时间)
    saturday = datetime(2026, 11, 28, 10, 0, 0,
                       tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Shanghai"))

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: N805
            return saturday if tz is not None else saturday.replace(tzinfo=None)

    pulls = {"n": 0}

    async def fake_fetch(fresh, data_dir, **kwargs):  # noqa: ARG001
        pulls["n"] += 1
        return 10, "2026-11-28"

    monkeypatch.setattr(ext_pull, "fetch_and_ingest", fake_fetch)
    monkeypatch.setattr(ext_pull, "cn_now", lambda: saturday)

    sched = ext_pull.PullScheduler()
    sched._running = True
    sched._data_dir = tmp_path
    cfg = _config(trading_only=True)
    from app.services.ext_data import ExtConfigStore
    store = ExtConfigStore(tmp_path)
    store.upsert(cfg)

    # 直接调用 _run_loop 会被周六分支睡到次日 — 假 sleep 立即返回并停循环
    async def fake_sleep(s):
        if s and s > 0:
            sched._running = False   # 跳出所有等待循环
        await _orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await sched._run_loop(cfg)

    assert pulls["n"] == 0, "周六不得执行拉取"
    fresh = store.get(cfg.id)
    assert fresh is not None and fresh.pull is not None
    assert fresh.pull.last_status == "skipped"
    assert "非计划日" in (fresh.pull.last_message or "")


@pytest.mark.asyncio
async def test_run_loop_pulls_on_weekday_when_trading_only(monkeypatch, tmp_path):
    """周一 (interval + trading_only) → 正常执行拉取。"""
    monday = datetime(2026, 11, 30, 10, 0, 0,
                      tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Shanghai"))

    pulls = {"n": 0}

    async def fake_fetch(fresh, data_dir, **kwargs):  # noqa: ARG001
        pulls["n"] += 1
        return 10, "2026-11-30"

    monkeypatch.setattr(ext_pull, "fetch_and_ingest", fake_fetch)
    monkeypatch.setattr(ext_pull, "cn_now", lambda: monday)

    sched = ext_pull.PullScheduler()
    sched._running = True
    sched._data_dir = tmp_path
    cfg = _config(trading_only=True)
    from app.services.ext_data import ExtConfigStore
    store = ExtConfigStore(tmp_path)
    store.upsert(cfg)

    async def fake_sleep(s):
        if s and s > 0:
            sched._running = False
        await _orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await sched._run_loop(cfg)

    assert pulls["n"] == 1, "周一应执行拉取"


@pytest.mark.asyncio
async def test_run_loop_pulls_weekend_when_not_trading_only(monkeypatch, tmp_path):
    """周六 + trading_only=False (如 ext_global 外围行情) → 保持原行为照常拉取。

    外围市场与 A 股交易日错位, 不做 trading_only 过滤 — 该语义不能被修复误伤。
    """
    saturday = datetime(2026, 11, 28, 10, 0, 0,
                        tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Shanghai"))

    pulls = {"n": 0}

    async def fake_fetch(fresh, data_dir, **kwargs):  # noqa: ARG001
        pulls["n"] += 1
        return 10, "2026-11-28"

    monkeypatch.setattr(ext_pull, "fetch_and_ingest", fake_fetch)
    monkeypatch.setattr(ext_pull, "cn_now", lambda: saturday)

    sched = ext_pull.PullScheduler()
    sched._running = True
    sched._data_dir = tmp_path
    cfg = _config(trading_only=False)
    from app.services.ext_data import ExtConfigStore
    store = ExtConfigStore(tmp_path)
    store.upsert(cfg)

    async def fake_sleep(s):
        if s and s > 0:
            sched._running = False
        await _orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await sched._run_loop(cfg)

    assert pulls["n"] == 1, "trading_only=False 周六照常拉取"
