"""量化数学模型测试 — 黄金参考向量 + 性质断言 + 合成数据对拍。

覆盖 app.quant 下 7 个模块: covariance / markowitz / pca / kelly /
garch / gbm / hmm。全部 numpy 手写, 无 scipy/sklearn。
"""
from __future__ import annotations

import numpy as np
import pytest

from app.quant.covariance import (
    correlation_from_cov,
    ledoit_wolf_shrinkage,
    nearest_psd,
    sample_covariance,
)
from app.quant.garch import conditional_volatility, fit_garch, forecast_volatility
from app.quant.gbm import fit_gbm, simulate_paths, var_cvar_analytic
from app.quant.hmm import fit_hmm, predict_state, viterbi
from app.quant.kelly import kelly_fraction_single, kelly_weights, scale_fractional
from app.quant.markowitz import (
    max_sharpe_weights,
    mean_variance_weights,
    min_variance_weights,
    portfolio_stats,
    project_simplex,
)
from app.quant.pca import (
    denoise_covariance,
    explained_variance_ratio,
    pca_decompose,
    risk_factor_decomposition,
)


# ── covariance ────────────────────────────────────────────────
def test_sample_covariance_reference() -> None:
    returns = np.array([[1.0, 3.0], [2.0, 2.0], [3.0, 1.0]])
    cov = sample_covariance(returns)
    # 手算: 去均值 [[-1,1],[0,0],[1,-1]], S = X^T X / 3
    expected = np.array([[2.0, -2.0], [-2.0, 2.0]]) / 3.0
    assert np.allclose(cov, expected)


def test_ledoit_wolf_properties() -> None:
    rng = np.random.default_rng(1)
    returns = rng.normal(0, 0.01, (250, 20))
    cov, shrinkage = ledoit_wolf_shrinkage(returns)
    assert 0.0 <= shrinkage <= 1.0
    # 收缩协方差正定
    assert np.all(np.linalg.eigvalsh(cov) > 0)
    # 独立同分布数据 → 收缩强度应较大 (样本噪声高)
    assert shrinkage > 0.5


def test_ledoit_wolf_more_structured_data_shrinks_less() -> None:
    # 强因子结构 (单因子 + 噪声) 的数据比纯噪声数据收缩更少
    rng = np.random.default_rng(2)
    factor = rng.normal(0, 0.02, 300)
    structured = factor[:, None] + rng.normal(0, 0.005, (300, 15))
    pure_noise = rng.normal(0, 0.01, (300, 15))
    _, s_structured = ledoit_wolf_shrinkage(structured)
    _, s_noise = ledoit_wolf_shrinkage(pure_noise)
    assert s_structured < s_noise


def test_correlation_from_cov() -> None:
    cov = np.array([[4.0, 2.0], [2.0, 1.0]])
    corr = correlation_from_cov(cov)
    assert np.allclose(np.diag(corr), 1.0)
    assert corr[0, 1] == pytest.approx(1.0)  # 完全相关


def test_nearest_psd() -> None:
    # 构造非正定矩阵, 钳正后特征值非负
    bad = np.array([[1.0, 2.0], [2.0, 1.0]])
    fixed = nearest_psd(bad)
    assert np.all(np.linalg.eigvalsh(fixed) >= 0)


# ── markowitz ────────────────────────────────────────────────
def test_project_simplex_reference() -> None:
    result = project_simplex(np.array([2.0, -1.0]))
    assert np.allclose(result, [1.0, 0.0])
    assert result.sum() == pytest.approx(1.0)


def test_min_variance_weights_short() -> None:
    cov = np.array([[4.0, 0.0], [0.0, 1.0]])
    w = min_variance_weights(cov, allow_short=True)
    # Q^-1 1 / 1^T Q^-1 1 = [0.25, 1] / 1.25
    assert np.allclose(w, [0.2, 0.8])
    assert w.sum() == pytest.approx(1.0)


def test_min_variance_long_only_nonnegative() -> None:
    rng = np.random.default_rng(3)
    cov = np.cov(rng.normal(0, 1, (200, 10)).T)
    cov = np.abs(cov)  # 正相关 → 长仓约束会逼出集中权重
    w = min_variance_weights(cov, allow_short=False)
    assert np.all(w >= -1e-9)
    assert w.sum() == pytest.approx(1.0)


def test_max_sharpe_weights_short() -> None:
    mu = np.array([0.05, 0.15])
    cov = np.array([[1.0, 0.0], [0.0, 1.0]])
    w = max_sharpe_weights(mu, cov, rf=0.0, allow_short=True)
    # 正比于 mu: [0.05, 0.15] 归一 = [0.25, 0.75]
    assert np.allclose(w, [0.25, 0.75])


def test_portfolio_stats_annualization() -> None:
    w = np.array([0.5, 0.5])
    mu = np.array([0.001, 0.001])  # 日频
    cov = np.array([[0.0001, 0.0], [0.0, 0.0001]])
    stats = portfolio_stats(w, mu, cov, annualize=True)
    assert stats["expected_return"] == pytest.approx(0.001 * 252, rel=1e-6)


# ── pca ──────────────────────────────────────────────────────
def test_pca_decompose_diagonal() -> None:
    cov = np.diag([3.0, 1.0, 2.0])
    vals, _ = pca_decompose(cov)
    assert np.allclose(vals, [3.0, 2.0, 1.0])  # 降序


def test_explained_variance_ratio_sums_to_one() -> None:
    rng = np.random.default_rng(4)
    cov = np.cov(rng.normal(0, 1, (200, 8)).T)
    ratio = explained_variance_ratio(cov)
    assert ratio.sum() == pytest.approx(1.0)


def test_denoise_covariance_psd() -> None:
    rng = np.random.default_rng(5)
    cov = np.cov(rng.normal(0, 1, (60, 20)).T)  # 样本少 → 病态
    denoised = denoise_covariance(cov, keep_ratio=0.9)
    assert np.all(np.linalg.eigvalsh(denoised) > 0)


def test_risk_factor_decomposition_pcts() -> None:
    rng = np.random.default_rng(6)
    cov = np.cov(rng.normal(0, 1, (300, 10)).T)
    w = np.full(10, 0.1)
    decomp = risk_factor_decomposition(w, cov)
    assert len(decomp) == 10
    assert sum(d["pct"] for d in decomp) == pytest.approx(1.0)


# ── kelly ────────────────────────────────────────────────────
def test_kelly_single_reference() -> None:
    # p=0.6, b=1 → f* = 0.6 - 0.4 = 0.2
    f = kelly_fraction_single(0.6, 1.0, 1.0, fraction=1.0)
    assert f == pytest.approx(0.2)
    # 半凯利
    assert kelly_fraction_single(0.6, 1.0, 1.0, fraction=0.5) == pytest.approx(0.1)


def test_kelly_single_no_edge_no_bet() -> None:
    # p=0.5, b=1 → f* = 0 (无优势不下注)
    assert kelly_fraction_single(0.5, 1.0, 1.0, fraction=1.0) == pytest.approx(0.0)


def test_kelly_weights_reference() -> None:
    mu = np.array([0.1, 0.2])
    cov = np.eye(2)
    w = kelly_weights(mu, cov, rf=0.0)
    assert np.allclose(w, [0.1, 0.2])


def test_scale_fractional_leverage() -> None:
    w = np.array([0.6, 0.4])  # 杠杆 1.0
    scaled = scale_fractional(w, fraction=0.5, max_leverage=1.0)
    assert np.abs(scaled).sum() == pytest.approx(0.5)


# ── garch ────────────────────────────────────────────────────
def test_fit_garch_recovers_persistence() -> None:
    rng = np.random.default_rng(42)
    omega, alpha, beta = 1e-6, 0.10, 0.85
    n = 3000
    sigma2 = np.zeros(n)
    eps = np.zeros(n)
    sigma2[0] = omega / (1 - alpha - beta)
    for t in range(1, n):
        sigma2[t] = omega + alpha * eps[t - 1] ** 2 + beta * sigma2[t - 1]
        eps[t] = np.sqrt(sigma2[t]) * rng.standard_normal()
    params = fit_garch(eps)
    assert params["persistence"] == pytest.approx(alpha + beta, abs=0.08)
    assert params["alpha"] > 0 and params["beta"] > 0


def test_forecast_volatility_mean_reverts() -> None:
    rng = np.random.default_rng(43)
    returns = rng.normal(0, 0.01, 500)
    params = fit_garch(returns)
    vol = forecast_volatility(params, horizon=100)
    # 远期预测收敛到无条件波动率附近
    assert vol > 0
    assert vol == pytest.approx(params["sigma2_uncond"] ** 0.5, rel=0.5)


def test_conditional_volatility_positive() -> None:
    rng = np.random.default_rng(44)
    returns = rng.normal(0, 0.01, 200)
    params = fit_garch(returns)
    cv = conditional_volatility(returns, params)
    assert np.all(cv > 0)


# ── gbm ──────────────────────────────────────────────────────
def test_fit_gbm_constant_growth() -> None:
    # 每天涨 1%, 无波动 → sigma≈0, mu≈年化 252%
    prices = 100.0 * (1.01 ** np.arange(100))
    params = fit_gbm(prices)
    assert params["sigma"] < 1e-6
    assert params["mu"] > 0


def test_var_cvar_monotonic() -> None:
    v = var_cvar_analytic(100.0, 0.0, 0.02, horizon_days=10, confidence=0.95)
    # CVaR >= VaR
    assert v["cvar"] >= v["var"]
    assert v["var"] > 0


def test_simulate_paths_shape_and_seed() -> None:
    paths_a = simulate_paths(100.0, 0.0, 0.02, 30, 50, seed=7)
    paths_b = simulate_paths(100.0, 0.0, 0.02, 30, 50, seed=7)
    assert paths_a.shape == (50, 31)
    assert np.allclose(paths_a, paths_b)  # 同种子可复现


# ── hmm ──────────────────────────────────────────────────────
def test_fit_hmm_two_regimes() -> None:
    rng = np.random.default_rng(8)
    # 前段低波动正收益, 后段高波动负收益 → 两个可区分状态
    obs = np.concatenate([
        rng.normal(0.002, 0.01, 400),
        rng.normal(-0.003, 0.04, 400),
    ])
    params = fit_hmm(obs, n_states=2, n_iter=80, seed=9)
    # 状态已按均值升序: state0 = 负收益, state1 = 正收益
    assert params["means_"][0] < params["means_"][1]
    # 高波动状态方差更大
    assert params["vars_"][0] > params["vars_"][1]


def test_viterbi_and_predict() -> None:
    rng = np.random.default_rng(10)
    obs = np.concatenate([
        rng.normal(0.002, 0.01, 300),
        rng.normal(-0.003, 0.04, 300),
    ])
    params = fit_hmm(obs, n_states=2, seed=11)
    states, logprob = viterbi(obs, params)
    assert states.shape == (600,)
    assert np.isfinite(logprob)
    # 末段处于低均值 (负收益) 状态
    assert predict_state(obs, params) == 0
