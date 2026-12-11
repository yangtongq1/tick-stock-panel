"""compute_rebalance_plan 单元测试 — 策略驱动调仓计划 (dry-run, 不下单)。

与 rebalance_account 同口径 diff: 卖出受 holding_days/max_switches/sell_capacity
约束, 买入按 qty_from_amount(size_value) 折算、受 max_switches 约束。
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from app.strategy import factor_live, paper


class _FakeDT:
    """固定 now(), fromisoformat 透传 — 使持有期/交易日口径可控。"""

    _now = datetime(2026, 9, 24, 15, 0, 0)

    @classmethod
    def now(cls) -> datetime:
        return cls._now

    @staticmethod
    def fromisoformat(s: str) -> datetime:
        return datetime.fromisoformat(s)


@pytest.fixture
def fixed_time(monkeypatch):
    monkeypatch.setattr(factor_live, "datetime", _FakeDT)
    monkeypatch.setattr(paper, "cn_today", lambda: date(2026, 9, 24))
    return _FakeDT


def _mk_account(tmp_path, account_id: str = "default"):
    return paper.create_account(tmp_path, 1_000_000.0, account_id=account_id)


def _pos(qty: int, buy_date: str = "2026-09-20") -> dict:
    """构造物化持仓单条 (T+1 口径: buy_date < cn_today 即可卖)。"""
    return {
        "asset_type": "stock",
        "qty": qty,
        "avg_cost": 10.0,
        "available_qty": qty,
        "lots": [{"date": buy_date, "qty": qty}],
    }


def _write_positions(tmp_path, positions: dict, account_id: str = "default") -> None:
    root = paper._root(tmp_path, account_id)
    (root / "positions.json").write_text(
        json.dumps({"updated_at": "2026-09-24T15:00:00", "positions": positions}),
        encoding="utf-8",
    )


def test_empty_positions_all_buy(tmp_path, fixed_time):
    """空持仓: 目标全部进入买入计划, 数量按 size_value 折算百股。"""
    _mk_account(tmp_path)
    target = [
        {"symbol": "600001.SH", "name": "甲", "close": 10.0},
        {"symbol": "600002.SH", "name": "乙", "close": 20.0},
        {"symbol": "600003.SH", "name": "丙", "close": 50.0},
    ]
    plan = factor_live.compute_rebalance_plan(tmp_path, "default", target)
    assert plan["summary"]["buy_count"] == 3
    assert plan["summary"]["sell_count"] == 0
    assert plan["summary"]["hold_count"] == 0
    # 默认 size_value=50000: 50000/10=5000, /20=2500, /50=1000 (均百股整数倍)
    qty_map = {b["symbol"]: b["qty"] for b in plan["buys"]}
    assert qty_map["600001.SH"] == 5000
    assert qty_map["600002.SH"] == 2500
    assert qty_map["600003.SH"] == 1000


def test_sell_out_of_target(tmp_path, fixed_time):
    """持仓跌出目标 → 进入卖出计划; 目标内持仓 → 保留 (holds)。"""
    _mk_account(tmp_path)
    _write_positions(tmp_path, {
        "600000.SH": _pos(300),
        "600519.SH": _pos(200),
    })
    target = [{"symbol": "600000.SH", "name": "甲", "close": 10.0}]
    plan = factor_live.compute_rebalance_plan(tmp_path, "default", target)

    sells = {s["symbol"]: s for s in plan["sells"]}
    assert "600519.SH" in sells
    assert sells["600519.SH"]["qty"] == 200
    assert "600000.SH" not in sells  # 目标内, 不卖
    assert any(h["symbol"] == "600000.SH" and "目标内" in h["reason"] for h in plan["holds"])
    assert plan["summary"]["sell_count"] == 1


def test_holding_days_block(tmp_path, fixed_time):
    """持有期未满 → 不卖, 进入 holds (reason 含「持有期」)。"""
    _mk_account(tmp_path)
    factor_live.save_live_config(tmp_path, "default", {"holding_days": 5})
    _write_positions(tmp_path, {"600000.SH": _pos(300, buy_date="2026-09-24")})
    target = [{"symbol": "600001.SH", "close": 10.0}]
    plan = factor_live.compute_rebalance_plan(tmp_path, "default", target)

    assert plan["summary"]["sell_count"] == 0
    assert any(
        h["symbol"] == "600000.SH" and "持有期" in h["reason"] for h in plan["holds"]
    )


def test_max_switches_limit(tmp_path, fixed_time):
    """max_switches 上限: 单次调仓只换 1 只, 其余进 holds (超上限)。"""
    _mk_account(tmp_path)
    factor_live.save_live_config(tmp_path, "default", {"max_switches": 1})
    _write_positions(tmp_path, {
        "600000.SH": _pos(300),
        "600001.SH": _pos(200),
    })
    target = [{"symbol": "600999.SH", "close": 10.0}]  # 两只都不在目标
    plan = factor_live.compute_rebalance_plan(tmp_path, "default", target)

    assert plan["summary"]["sell_count"] == 1
    assert sum(1 for h in plan["holds"] if "上限" in h["reason"]) == 1


def test_est_turnover_single_sided(tmp_path, fixed_time):
    """est_turnover 为单边口径 = (sell_value + buy_value) / 2。"""
    _mk_account(tmp_path)
    _write_positions(tmp_path, {"600000.SH": _pos(1000)})  # 卖出 1000 股 @10 = 10000
    target = [{"symbol": "600001.SH", "close": 10.0}]      # 买入 5000 股 @10 = 50000
    plan = factor_live.compute_rebalance_plan(tmp_path, "default", target)

    s = plan["summary"]
    assert s["sell_value"] == pytest.approx(10000.0)
    assert s["buy_value"] == pytest.approx(50000.0)
    assert s["est_turnover"] == pytest.approx((10000.0 + 50000.0) / 2.0)


def test_name_map_applied(tmp_path, fixed_time):
    """name_map 覆盖 target 自带名称, 买入计划 name 生效。"""
    _mk_account(tmp_path)
    target = [{"symbol": "600001.SH", "name": "甲公司", "close": 10.0}]
    plan = factor_live.compute_rebalance_plan(
        tmp_path, "default", target, name_map={"600001.SH": "自定义名"}
    )
    assert plan["buys"][0]["name"] == "自定义名"


def test_missing_price_error(tmp_path, fixed_time):
    """无参考价 → 买入计划跳过并记录 error。"""
    _mk_account(tmp_path)
    target = [{"symbol": "600001.SH", "close": 0.0}]
    plan = factor_live.compute_rebalance_plan(tmp_path, "default", target)

    assert plan["summary"]["buy_count"] == 0
    assert any("无参考价" in e for e in plan["errors"])
