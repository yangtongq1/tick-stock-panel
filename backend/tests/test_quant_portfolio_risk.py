"""portfolio_risk 模块单元测试 — VaR/CVaR + 回撤熔断 + 仓位/流动性 + 止损止盈。"""
import numpy as np
import pytest

from app.strategy.portfolio_risk import (
    drawdown_circuit_breaker,
    drawdown_series,
    expected_shortfall,
    historical_var,
    liquidity_check,
    max_drawdown,
    parametric_var,
    position_limit_check,
    stop_take_trigger,
    trailing_stop_trigger,
    var_cvar_report,
)


def _rng(seed: int = 0) -> np.random.Generator:
    return np.random.default_rng(seed)


def test_var_cvar_ordering():
    rng = _rng(1)
    r = rng.normal(0.0005, 0.02, size=2000)
    hv = historical_var(r, 0.95)
    es = expected_shortfall(r, 0.95)
    # CVaR (ES) ≥ VaR (左尾平均损失 ≥ 分位数损失)
    assert es >= hv - 1e-9
    # VaR 为正 (损失用正数表示)
    assert hv > 0
    assert es > 0


def test_parametric_var_close_to_historical_normal():
    rng = _rng(2)
    r = rng.normal(0.0, 0.02, size=50000)
    pv = parametric_var(r, 0.95)
    hv = historical_var(r, 0.95)
    # 正态数据下参数法与历史法接近 (相对误差 < 10%)
    assert abs(pv - hv) / hv < 0.10


def test_var_cvar_report_annual_scaling():
    rng = _rng(3)
    r = rng.normal(0.0, 0.02, size=1000)
    rep = var_cvar_report(r, 0.95)
    assert rep["confidence"] == 0.95
    assert rep["var_historical_annual"] > rep["var_historical"]  # 年化 > 日频


def test_drawdown_series_basics():
    nav = np.array([1.0, 1.1, 0.9, 1.0, 0.8])
    dd = drawdown_series(nav)
    # 峰值 1.1 后跌到 0.9 → 回撤 -0.1818; 跌到 0.8 → -0.2727
    assert abs(dd[2] - (0.9 / 1.1 - 1.0)) < 1e-9
    assert abs(max_drawdown(nav) - (0.8 / 1.1 - 1.0)) < 1e-9


def test_drawdown_circuit_breaker_triggers():
    nav = np.array([1.0, 1.0, 0.8, 0.75])  # 当前回撤 -20% (阈值 10%)
    rep = drawdown_circuit_breaker(nav, threshold=0.10)
    assert rep["triggered"] is True
    assert rep["suggested_exposure"] < 1.0
    # 回撤 5% 不触发
    nav2 = np.array([1.0, 1.0, 0.96])
    rep2 = drawdown_circuit_breaker(nav2, threshold=0.10)
    assert rep2["triggered"] is False
    assert rep2["suggested_exposure"] == 1.0


def test_position_limit_check():
    w = np.array([0.2, 0.1, 0.05])
    sym = ["A", "B", "C"]
    smap = {"A": "X", "B": "X", "C": "Y"}
    rep = position_limit_check(w, sym, smap, max_single=0.15, max_sector=0.30)
    # A 单票超限 (0.2 > 0.15); 行业 X = 0.3 刚好不超 (0.2+0.1=0.3)
    assert rep["compliant"] is False
    assert rep["n_single_breaches"] == 1
    assert rep["single_breaches"][0]["symbol"] == "A"
    # 行业 X = 0.3 未超 0.30, 但若设 0.25 则超
    rep2 = position_limit_check(w, sym, smap, max_single=0.15, max_sector=0.25)
    assert rep2["n_sector_breaches"] == 1


def test_liquidity_check():
    mv = np.array([1e8, 1e7])
    amt = np.array([2e8, 1e8])  # 第 0 个占比 0.5, 第 1 个 0.1
    rep = liquidity_check(np.array([0.5, 0.5]), mv, amt, max_position_ratio=0.20)
    assert rep["compliant"] is False
    assert rep["illiquid_count"] == 1


def test_trailing_stop_trigger():
    assert trailing_stop_trigger(100.0, 90.0, 0.10) is True   # 回撤 10%
    assert trailing_stop_trigger(100.0, 95.0, 0.10) is False  # 回撤 5%
    assert trailing_stop_trigger(0.0, 90.0, 0.10) is False    # 非法高水位


def test_stop_take_trigger_fixed_stop():
    rep = stop_take_trigger(entry_price=100.0, current_price=90.0, stop_loss_pct=0.08)
    assert rep["action"] == "stop_loss"


def test_stop_take_trigger_take_profit():
    # 曾到 130 (浮盈 30% > 20% 止盈线), 回落到 120 (回吐 7.7% < 8%), 未触发
    rep = stop_take_trigger(100.0, 120.0, high_watermark=130.0,
                            stop_loss_pct=0.08, take_profit_pct=0.20, trail_pct=0.08)
    assert rep["action"] == "hold"
    # 回落到 115 (从 130 回撤 11.5% > 8%), 触发移动止盈
    rep2 = stop_take_trigger(100.0, 115.0, high_watermark=130.0,
                             stop_loss_pct=0.08, take_profit_pct=0.20, trail_pct=0.08)
    assert rep2["action"] == "take_profit"
