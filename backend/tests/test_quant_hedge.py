"""对冲产品测试 — IC/IM 股指期货对冲 + BSM 期权尾部保护 + Copula 尾部相关性。"""
from __future__ import annotations

import numpy as np
import pytest

from app.strategy.hedge_products import (
    hedge_with_index,
    min_variance_hedge_ratio,
    protective_put_quote,
    tail_dependence_report,
    tail_protection_report,
)


def _ret_series(n: int = 250, mu: float = 0.0005, sigma: float = 0.02, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.normal(mu, sigma, n)


# ── 最小方差对冲比率 ──────────────────────────────────────────
def test_min_variance_hedge_ratio_perfect_linear() -> None:
    mkt = _ret_series()
    port = 1.5 * mkt  # 完全线性 beta=1.5
    h = min_variance_hedge_ratio(port, mkt)
    assert abs(h - 1.5) < 0.01


def test_min_variance_hedge_ratio_insufficient() -> None:
    h = min_variance_hedge_ratio(np.array([0.01, 0.02]), np.array([0.01, 0.02]))
    assert h == 0.0


# ── hedge_with_index ─────────────────────────────────────────
def test_hedge_with_index_reduces_volatility() -> None:
    rng = np.random.default_rng(5)
    n = 300
    mkt = rng.normal(0.0003, 0.02, n)
    # 组合 = 0.9*市场 + 独立 alpha (超额)
    alpha = rng.normal(0.0008, 0.01, n)
    port = 0.9 * mkt + alpha

    nav = [{"date": f"d{i}", "value": float(v)} for i, v in enumerate(np.cumprod(1 + port))]
    idx = [{"date": f"d{i}", "value": float(v)} for i, v in enumerate(np.cumprod(1 + mkt))]
    out = hedge_with_index(nav, idx, discount_annual=0.0)

    # 对冲后净值指标存在且 hedge_ratio 接近 0.9
    assert "metrics" in out and out["metrics"]
    assert abs(out["hedge_ratio"] - 0.9) < 0.15
    # 对冲后波动率应显著低于原始组合 (beta 被对冲掉)
    raw_vol = float(np.std(port, ddof=1) * np.sqrt(252))
    assert out["metrics"]["volatility"] < raw_vol


def test_hedge_with_index_empty() -> None:
    out = hedge_with_index([], [])
    assert out["nav"] == [] and out["hedge_ratio"] == 0.0


# ── protective_put_quote ─────────────────────────────────────
def test_protective_put_otm_cheaper_than_itm() -> None:
    # 深度 OTM put (0.90) 应比 ATM put (1.00) 便宜
    atm = protective_put_quote(1.0, sigma=0.25, moneyness=1.00)
    otm = protective_put_quote(1.0, sigma=0.25, moneyness=0.90)
    assert otm["put_price"] < atm["put_price"]
    assert otm["cost_pct"] < atm["cost_pct"]


def test_protective_put_higher_vol_higher_price() -> None:
    low = protective_put_quote(1.0, sigma=0.15, moneyness=0.95)
    high = protective_put_quote(1.0, sigma=0.40, moneyness=0.95)
    assert high["put_price"] > low["put_price"]


def test_protective_put_break_even() -> None:
    q = protective_put_quote(1.0, sigma=0.25, moneyness=0.95, horizon_days=30)
    # 盈亏平衡点 = 现价 - 期权费
    assert abs(q["break_even"] - (1.0 - q["put_price"])) < 1e-9
    # greeks 含 delta/gamma/vega/theta/rho
    for g in ("delta", "gamma", "vega", "theta", "rho"):
        assert g in q["greeks"]
    # put delta 为负 (或接近 0), 绝对值 ≤ 1
    assert -1.0 <= q["greeks"]["delta"] <= 0.0


# ── tail_protection_report ───────────────────────────────────
def test_tail_protection_report_structure() -> None:
    rets = _ret_series(n=200, sigma=0.02)
    rep = tail_protection_report(rets, spot=1.0, horizon_days=30)
    assert rep["sigma_annual"] > 0
    assert len(rep["quotes"]) == 4
    assert len(rep["protected"]) == 4
    # 保护后最大损失 < 无保护 VaR (保护起效)
    for p in rep["protected"]:
        assert p["max_loss_pct"] <= p["var_before"] + 1e-9


def test_tail_protection_report_insufficient() -> None:
    rep = tail_protection_report(np.array([0.01, 0.02]))
    assert rep["quotes"] == []


# ── tail_dependence_report ───────────────────────────────────
def test_tail_dependence_report_perfect_correlation() -> None:
    rng = np.random.default_rng(9)
    x = rng.normal(0, 0.02, 500)
    y = 2.0 * x  # 完全正相关
    rep = tail_dependence_report(x, y)
    assert rep["pearson"] > 0.99
    assert rep["kendall"] > 0.99
    # 完全相关下 t-copula 尾部相关应显著 > 0
    assert rep["tail_lower"] > 0.3


def test_tail_dependence_report_independent() -> None:
    rng = np.random.default_rng(10)
    x = rng.normal(0, 0.02, 500)
    y = rng.normal(0, 0.02, 500)  # 独立
    rep = tail_dependence_report(x, y)
    # 独立时 pearson 接近 0
    assert abs(rep["pearson"]) < 0.15
