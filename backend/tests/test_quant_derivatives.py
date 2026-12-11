"""衍生品与统计套利模块测试 — BSM / Copula / 协整。

覆盖 app.quant 下 bsm / copula / cointegration 三个模块。全部 numpy 手写。
黄金参考向量 + 数学性质断言 + 数值导数对拍。
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from app.quant.bsm import (
    bsm_greeks,
    bsm_price,
    implied_volatility,
    normal_cdf,
    put_call_parity,
)
from app.quant.copula import (
    fit_copula,
    gaussian_copula_rho,
    gaussian_copula_sample,
    kendall_tau,
    spearman_rho,
    t_cdf,
    t_copula_sample,
    t_copula_tail,
    tail_dependence,
)
from app.quant.cointegration import (
    adf_statistic,
    engle_granger,
    half_life,
    ols,
    spread_zscore,
)


# ── BSM ───────────────────────────────────────────────────────
def test_normal_cdf_symmetry() -> None:
    assert normal_cdf(0.0) == pytest.approx(0.5)
    assert normal_cdf(1.96) + normal_cdf(-1.96) == pytest.approx(1.0)


def test_bsm_price_reference() -> None:
    # 经典 BSM: S=100, K=100, T=1, r=5%, σ=20% → Call≈10.4506, Put≈5.5735
    call = bsm_price(100.0, 100.0, 1.0, 0.05, 0.2, "call")
    put = bsm_price(100.0, 100.0, 1.0, 0.05, 0.2, "put")
    assert call == pytest.approx(10.4506, rel=1e-3)
    assert put == pytest.approx(5.5735, rel=1e-3)


def test_put_call_parity_holds() -> None:
    s, k, t, r, sigma = 120.0, 100.0, 0.5, 0.03, 0.25
    call = bsm_price(s, k, t, r, sigma, "call")
    put = bsm_price(s, k, t, r, sigma, "put")
    assert put_call_parity(call, put, s, k, t, r) == pytest.approx(0.0, abs=1e-9)


def test_bsm_greeks_numerical_derivative() -> None:
    s, k, t, r, sigma = 100.0, 100.0, 0.5, 0.03, 0.25
    g = bsm_greeks(s, k, t, r, sigma, "call")
    h = 1e-4
    # delta = ∂C/∂S
    num_delta = (bsm_price(s + h, k, t, r, sigma) - bsm_price(s - h, k, t, r, sigma)) / (2 * h)
    assert g["delta"] == pytest.approx(num_delta, abs=1e-3)
    # gamma = ∂²C/∂S²
    num_gamma = (bsm_price(s + h, k, t, r, sigma) - 2 * bsm_price(s, k, t, r, sigma) + bsm_price(s - h, k, t, r, sigma)) / (h * h)
    assert g["gamma"] == pytest.approx(num_gamma, abs=1e-2)
    # vega = ∂C/∂σ
    hv = 1e-5
    num_vega = (bsm_price(s, k, t, r, sigma + hv) - bsm_price(s, k, t, r, sigma - hv)) / (2 * hv)
    assert g["vega"] == pytest.approx(num_vega, abs=1e-3)
    # call 的 delta ∈ (0,1), put 的 delta ∈ (-1,0)
    assert 0.0 < g["delta"] < 1.0
    gp = bsm_greeks(s, k, t, r, sigma, "put")
    assert -1.0 < gp["delta"] < 0.0


def test_implied_volatility_roundtrip() -> None:
    s, k, t, r, sigma = 100.0, 105.0, 0.25, 0.02, 0.30
    price = bsm_price(s, k, t, r, sigma, "call")
    iv = implied_volatility(price, s, k, t, r, "call")
    assert iv == pytest.approx(sigma, abs=1e-4)


# ── Copula ────────────────────────────────────────────────────
def test_t_cdf_cauchy_reference() -> None:
    # Cauchy (df=1) CDF: F(x) = 0.5 + arctan(x)/π → F(1) = 0.75
    assert t_cdf(1.0, 1.0) == pytest.approx(0.75, abs=1e-3)
    assert t_cdf(0.0, 5.0) == pytest.approx(0.5, abs=1e-3)
    # 对称性: F(x) + F(-x) = 1
    assert t_cdf(2.0, 5.0) + t_cdf(-2.0, 5.0) == pytest.approx(1.0, abs=1e-3)


def test_kendall_tau_monotonic() -> None:
    rng = np.random.default_rng(1)
    x = rng.normal(size=200)
    assert kendall_tau(x, x) == pytest.approx(1.0)
    assert kendall_tau(x, -x) == pytest.approx(-1.0)
    # Spearman 与 Kendall 同号
    y = 0.7 * x + rng.normal(0, 0.5, 200)
    assert kendall_tau(x, y) > 0.5
    assert spearman_rho(x, y) > 0.5


def test_gaussian_copula_rho_formula() -> None:
    # τ=0.5 → ρ = sin(π/4) = √2/2
    assert gaussian_copula_rho(0.5) == pytest.approx(math.sqrt(2.0) / 2.0)


def test_t_copula_tail_properties() -> None:
    # 高相关 + 低自由度 → 强尾部相关
    strong = t_copula_tail(0.8, 3.0)
    weak = t_copula_tail(0.2, 3.0)
    thin = t_copula_tail(0.8, 30.0)  # 接近高斯 → 尾部相关趋 0
    assert strong["lower"] > weak["lower"]
    assert strong["lower"] > thin["lower"]
    assert 0.0 <= strong["lower"] <= 1.0
    # 下尾 = 上尾 (t-copula 对称)
    assert strong["lower"] == pytest.approx(strong["upper"])


def test_tail_dependence_identical() -> None:
    # 完全相同序列 → 尾部依赖 = 1
    rng = np.random.default_rng(2)
    x = rng.normal(size=500)
    td = tail_dependence(x, x, u=0.05)
    assert td["lower"] == pytest.approx(1.0, abs=0.05)
    assert td["upper"] == pytest.approx(1.0, abs=0.05)


def test_copula_sampling_and_fit() -> None:
    rng = np.random.default_rng(3)
    corr = np.array([[1.0, 0.7], [0.7, 1.0]])
    u = gaussian_copula_sample(corr, 1000, seed=4)
    assert u.shape == (1000, 2)
    assert np.all((u >= 0.0) & (u <= 1.0))
    u2 = t_copula_sample(corr, 5.0, 1000, seed=5)
    assert u2.shape == (1000, 2)
    assert np.all((u2 >= 0.0) & (u2 <= 1.0))
    # fit_copula 输出形状
    returns = rng.normal(0, 0.01, (300, 3))
    fit = fit_copula(returns, df=5.0)
    assert fit["corr"].shape == (3, 3)
    assert fit["tail_lower"].shape == (3, 3)
    assert np.all(np.diag(fit["tail_lower"]) == pytest.approx(1.0))


# ── 协整与统计套利 ─────────────────────────────────────────────
def test_ols_reference() -> None:
    # y = 2 + 3x, 无噪声
    x = np.linspace(0.0, 1.0, 50)
    y = 2.0 + 3.0 * x
    fit = ols(y, np.column_stack([np.ones_like(x), x]))
    assert fit["beta"][0] == pytest.approx(2.0, abs=1e-8)
    assert fit["beta"][1] == pytest.approx(3.0, abs=1e-8)
    assert fit["rss"] == pytest.approx(0.0, abs=1e-8)


def test_adf_stationary_vs_random_walk() -> None:
    rng = np.random.default_rng(6)
    stationary = rng.normal(0, 1, 500)
    random_walk = np.cumsum(rng.normal(0, 1, 500))
    assert adf_statistic(stationary)["is_stationary"] is True
    assert adf_statistic(random_walk)["is_stationary"] is False


def test_engle_granger_cointegrated_pair() -> None:
    rng = np.random.default_rng(7)
    x = np.cumsum(rng.normal(0, 1, 600))          # 随机游走 (非平稳)
    y = 2.0 * x + rng.normal(0, 0.5, 600)         # y - 2x = 平稳噪声 → 协整
    res = engle_granger(x, y)
    assert res["beta"] == pytest.approx(2.0, abs=0.05)
    assert res["is_cointegrated"] is True


def test_half_life_mean_reverting() -> None:
    rng = np.random.default_rng(8)
    phi = 0.8
    n = 2000
    s = np.zeros(n)
    for t in range(1, n):
        s[t] = phi * s[t - 1] + rng.normal(0, 1)
    hl = half_life(s)
    expected = -math.log(2.0) / math.log(phi)
    assert hl == pytest.approx(expected, rel=0.1)


def test_spread_zscore_shape() -> None:
    rng = np.random.default_rng(9)
    x = np.cumsum(rng.normal(0, 1, 200))
    y = 1.5 * x + rng.normal(0, 0.5, 200)
    z = spread_zscore(x, y, beta=1.5, window=20)
    assert z.shape == (200,)
    assert np.isnan(z[:20]).all()          # 前 window 个为 nan
    assert np.all(np.isfinite(z[20:]))     # 之后全有限
