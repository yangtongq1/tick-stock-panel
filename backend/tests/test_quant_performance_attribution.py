"""performance_attribution 模块单元测试 — Brinson + 风格归因 + 换手成本。"""
import numpy as np
import pytest

from app.strategy.performance_attribution import (
    brinson_attribution,
    factor_attribution,
    turnover_cost,
)


def test_brinson_identity_holds():
    # 两组行业, 组合超配高收益行业 A、行业内选股也更强
    port_w = np.array([0.7, 0.3])
    port_r = np.array([0.2, 0.05])
    port_s = ["A", "B"]
    bench_w = np.array([0.5, 0.5])
    bench_r = np.array([0.1, 0.05])
    bench_s = ["A", "B"]
    rep = brinson_attribution(port_w, port_r, port_s, bench_w, bench_r, bench_s)
    # 三项之和 = 超额 (identity_check 近 0)
    assert abs(rep["identity_check"]) < 1e-6
    # 组合超额 = 0.7*0.2 + 0.3*0.05 - (0.5*0.1 + 0.5*0.05) = 0.155 - 0.075 = 0.08
    assert abs(rep["excess_return"] - 0.08) < 1e-6


def test_brinson_no_overweight_no_excess():
    # 组合 == 基准 → 超额 0, 三项全 0
    w = np.array([0.4, 0.6])
    r = np.array([0.1, 0.2])
    s = ["A", "B"]
    rep = brinson_attribution(w, r, s, w, r, s)
    assert abs(rep["excess_return"]) < 1e-9
    assert abs(rep["allocation"]) < 1e-9
    assert abs(rep["selection"]) < 1e-9


def test_brinson_allocation_effect_sign():
    # 组合超配高收益行业 → allocation > 0
    port_w = np.array([0.9, 0.1])
    port_r = np.array([0.3, 0.1])
    port_s = ["A", "B"]
    bench_w = np.array([0.1, 0.9])
    bench_r = np.array([0.3, 0.1])
    bench_s = ["A", "B"]
    rep = brinson_attribution(port_w, port_r, port_s, bench_w, bench_r, bench_s)
    assert rep["allocation"] > 0


def test_factor_attribution_contribution():
    e = np.array([1.0, -0.5, 0.0])
    fr = np.array([0.04, 0.02, 0.10])
    names = ["mom", "value", "size"]
    rep = factor_attribution(e, fr, names)
    # 贡献 = 0.04 + (-0.01) + 0 = 0.03
    assert abs(rep["total_attributed"] - 0.03) < 1e-9
    assert rep["active_factor_count"] == 2
    # 按 |贡献| 降序
    assert rep["factors"][0]["factor"] == "mom"


def test_turnover_cost_components():
    w0 = np.array([0.5, 0.5])
    w1 = np.array([0.6, 0.4])  # Σ|Δw|=0.2, 单边换手 0.1
    rep = turnover_cost(w0, w1, period_return=0.10)
    assert abs(rep["turnover"] - 0.1) < 1e-9
    # 佣金 = 双边成交额(2×0.1) × 0.0003 = 6e-5
    assert abs(rep["commission"] - 2 * 0.1 * 0.0003) < 1e-9
    # 印花税 = 卖出额(0.1) × 0.0005 = 5e-5
    assert abs(rep["stamp_tax"] - 0.1 * 0.0005) < 1e-9
    # 净收益 < 毛收益 (成本为正)
    assert rep["net_return"] < rep["gross_return"]


def test_turnover_cost_zero_turnover():
    w = np.array([0.5, 0.5])
    rep = turnover_cost(w, w, period_return=0.05)
    assert abs(rep["turnover"]) < 1e-12
    assert abs(rep["total_cost"]) < 1e-12
    assert abs(rep["net_return"] - 0.05) < 1e-9
