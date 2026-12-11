"""backtest_robustness 模块单元测试 — Deflated Sharpe + PSR + bootstrap。"""
import numpy as np
import pytest

from app.strategy.backtest_robustness import (
    bootstrap_sharpe_ci,
    deflated_sharpe_ratio,
    expected_max_sharpe,
    probabilistic_sharpe_ratio,
    robustness_report,
    sharpe_ratio,
)


def _rng(seed: int = 0) -> np.random.Generator:
    return np.random.default_rng(seed)


def test_sharpe_ratio_basics():
    rng = _rng(1)
    r = 0.001 + 0.01 * rng.normal(size=(500,))  # 正期望
    sr = sharpe_ratio(r)
    assert sr > 0.5
    # 纯噪声 Sharpe ≈ 0
    noise = rng.normal(size=(5000,))
    assert abs(sharpe_ratio(noise)) < 0.5


def test_expected_max_sharpe_increases_with_trials():
    e1 = expected_max_sharpe(1)
    e10 = expected_max_sharpe(10)
    e1000 = expected_max_sharpe(1000)
    assert e1 == 0.0
    assert 0 < e10 < e1000
    # N=1000 主导项 ≈ sqrt(2 ln 1000) ≈ 3.72
    assert 2.0 < e1000 < 5.0


def test_psr_high_for_good_sharpe():
    psr = probabilistic_sharpe_ratio(sr=1.0, n_obs=500, skew=0.0, kurt=3.0, sr_bench=0.0)
    assert psr > 0.99
    psr_bad = probabilistic_sharpe_ratio(sr=0.05, n_obs=100, skew=0.0, kurt=3.0, sr_bench=0.0)
    assert 0.4 < psr_bad < 0.75


def test_dsr_penalizes_many_trials():
    """同样的 Sharpe，试的次数越多，DSR 越低（选择偏差惩罚）。"""
    # sr=2.0 高于 N=10 的 benchmark（约1.49）但低于 N=1000 的 benchmark（约2.15）
    d10 = deflated_sharpe_ratio(sr=2.0, n_obs=500, skew=0.0, kurt=3.0, n_trials=10)
    d1000 = deflated_sharpe_ratio(sr=2.0, n_obs=500, skew=0.0, kurt=3.0, n_trials=1000)
    assert d10["benchmark_sr"] < d1000["benchmark_sr"]
    assert d10["deflated_sr"] > d1000["deflated_sr"]


def test_bootstrap_ci_contains_sharpe():
    rng = _rng(2)
    r = 0.001 + 0.02 * rng.normal(size=(1000,))
    boot = bootstrap_sharpe_ci(r, n_boot=500, seed=42)
    assert boot["ci_low"] <= boot["sharpe"] <= boot["ci_high"]
    assert boot["ci_low"] < boot["ci_high"]


def test_robustness_report_structure():
    rng = _rng(3)
    r = 0.001 + 0.015 * rng.normal(size=(800,))
    rep = robustness_report(r, n_trials=100, n_boot=300)
    assert "dsr" in rep and "bootstrap" in rep and "verdict" in rep
    assert 0.0 <= rep["dsr"]["deflated_sr"] <= 1.0
