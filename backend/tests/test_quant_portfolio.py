"""核心闭环编排器测试 — 权重性质 + 各环节诊断 + 端到端串联。

覆盖 app.quant.portfolio 的 construct_portfolio 及子函数。全部 numpy 手写。
"""
from __future__ import annotations

import numpy as np
import pytest

from app.quant.portfolio import (
    build_covariance,
    construct_portfolio,
    estimate_expected_returns,
    garch_vol_scale,
    kelly_leverage,
    regime_scale,
)


def _synthetic_universe(
    n_assets: int = 12,
    n_obs: int = 300,
    seed: int = 7,
) -> tuple[np.ndarray, np.ndarray]:
    """合成一个带因子结构的候选池: 共同因子 + 异质收益, 返回 (returns, market_returns)。"""
    rng = np.random.default_rng(seed)
    factor = rng.normal(0.0003, 0.012, n_obs)          # 市场共同因子 (正漂移)
    market = factor + rng.normal(0, 0.004, n_obs)       # 市场收益 (含噪声)
    # 每只资产对因子的 beta 不同 + 异质 alpha
    betas = rng.uniform(0.6, 1.6, n_assets)
    alphas = rng.normal(0.0002, 0.0005, n_assets)       # 部分正 alpha
    returns = factor[:, None] * betas[None, :] + alphas[None, :] + rng.normal(0, 0.008, (n_obs, n_assets))
    return returns, market


def test_estimate_expected_returns_shrinkage() -> None:
    rng = np.random.default_rng(1)
    returns = rng.normal(0.001, 0.01, (300, 5))
    # 完全收缩 → 全等于截面均值
    mu_full = estimate_expected_returns(returns, shrinkage=1.0)
    assert np.allclose(mu_full, mu_full.mean())
    # 零收缩 → 等于样本均值
    mu_none = estimate_expected_returns(returns, shrinkage=0.0)
    assert np.allclose(mu_none, returns.mean(axis=0))


def test_build_covariance_psd() -> None:
    returns, _ = _synthetic_universe(n_assets=15, n_obs=120)
    cov, diag = build_covariance(returns, denoise=True, keep_ratio=0.9)
    assert cov.shape == (15, 15)
    assert np.all(np.linalg.eigvalsh(cov) > 0)
    assert 0.0 <= diag["shrinkage"] <= 1.0
    assert diag["denoised"] is True


def test_kelly_leverage_positive() -> None:
    w = np.array([0.5, 0.5])
    mu = np.array([0.001, 0.001])
    cov = np.array([[0.0001, 0.0], [0.0, 0.0001]])
    lev = kelly_leverage(w, mu, cov, rf=0.0)
    # μ_p=0.001, σ_p²=5e-5 → f* = 20
    assert lev == pytest.approx(0.001 / 5e-5)
    # 负期望 → 0
    assert kelly_leverage(w, -mu, cov) == pytest.approx(0.0)


def test_garch_vol_scale_bounds() -> None:
    rng = np.random.default_rng(2)
    returns = rng.normal(0, 0.01, 500)
    # 目标波动率极高 → 不缩放 (scale=1)
    scale, diag = garch_vol_scale(returns, target_vol=0.5)
    assert scale == pytest.approx(1.0)
    assert diag["forecast_vol"] is not None and diag["forecast_vol"] > 0
    # 目标波动率极低 → 缩到 target/forecast
    scale2, _ = garch_vol_scale(returns, target_vol=0.001)
    assert 0.0 < scale2 < 1.0


def test_regime_scale_range() -> None:
    rng = np.random.default_rng(3)
    # 三段不同 regime
    mkt = np.concatenate([
        rng.normal(-0.003, 0.03, 300),   # 熊
        rng.normal(0.000, 0.01, 300),    # 震荡
        rng.normal(0.004, 0.015, 300),   # 牛
    ])
    scale, diag = regime_scale(mkt, n_states=3, seed=4)
    assert 0.4 <= scale <= 1.0
    assert diag["state"] in (0, 1, 2)
    assert diag["converged"] in (True, False)
    # 末段为高收益状态 (state 2), 系数应接近上限
    assert scale > 0.8


def test_regime_scale_short_fallback() -> None:
    # 样本不足 → 中性 1.0, 不做择时
    scale, diag = regime_scale(np.array([0.001, 0.002, 0.001]), n_states=3)
    assert scale == pytest.approx(1.0)
    assert diag["state"] is None


def test_construct_portfolio_properties() -> None:
    returns, market = _synthetic_universe(n_assets=12, n_obs=300, seed=7)
    symbols = [f"{i:06d}.SH" for i in range(1, 13)]
    scores = np.linspace(1.0, 2.0, 12)  # 分数不影响配权, 只用于展示
    out = construct_portfolio(
        returns, symbols, scores, market,
        kelly_fraction=0.5, max_leverage=1.0,
        target_vol=None, var_horizon=10, var_confidence=0.95,
    )
    # 总暴露 ≤ max_leverage, 现金 = 1 - gross
    gross = sum(out["weights"].values()) - out["weights"].get("_cash", 0.0)
    assert 0.0 <= gross <= 1.0 + 1e-6
    assert out["cash"] == pytest.approx(out["weights"]["_cash"])
    assert out["gross"] == pytest.approx(gross, abs=1e-6)
    # 全部非现金权重为正
    for sym, w in out["weights"].items():
        if sym != "_cash":
            assert w >= 0
    # 诊断齐备
    for key in ("expected_returns", "covariance", "markowitz", "kelly", "garch", "hmm", "gbm"):
        assert key in out["diagnostics"]
    # 风险指标
    assert out["risk"]["var"] >= 0 and out["risk"]["cvar"] >= out["risk"]["var"]


def test_construct_portfolio_single_asset() -> None:
    rng = np.random.default_rng(5)
    returns = rng.normal(0.001, 0.01, (200, 1))
    market = rng.normal(0.0, 0.01, 200)
    out = construct_portfolio(
        returns, ["600001.SH"], np.array([1.0]), market,
        kelly_fraction=0.5, max_leverage=1.0,
    )
    assert len(out["holdings"]) <= 1
    assert 0.0 <= out["gross"] <= 1.0
