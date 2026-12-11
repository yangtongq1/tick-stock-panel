"""stat_tests 模块单元测试 — IC t 检验 + Holm/BH 多重检验校正。"""
import numpy as np
import pytest

from app.strategy.stat_tests import (
    benjamini_hochberg,
    holm_correction,
    ic_t_test,
    norm_sf,
)


def _rng(seed: int = 0) -> np.random.Generator:
    return np.random.default_rng(seed)


def test_norm_sf_basics():
    assert abs(norm_sf(0.0) - 0.5) < 1e-12
    # Φ(1.96) ≈ 0.975 → P(Z>1.96) ≈ 0.025
    assert abs(norm_sf(1.96) - 0.025) < 1e-3
    assert norm_sf(100.0) < 1e-10


def test_ic_t_test_significant_positive():
    rng = _rng(1)
    ic = 0.02 + 0.01 * rng.normal(size=(500,))  # 稳定正 IC
    res = ic_t_test(ic)
    assert res["t_stat"] > 5.0
    assert res["p_value"] < 1e-6


def test_ic_t_test_noise_insignificant():
    rng = _rng(2)
    ic = rng.normal(size=(500,))  # 纯噪声，均值≈0
    res = ic_t_test(ic)
    assert abs(res["t_stat"]) < 2.0
    assert res["p_value"] > 0.05


def test_ic_t_test_handles_nan():
    rng = _rng(3)
    ic = rng.normal(size=(200,))
    ic[:10] = np.nan
    res = ic_t_test(ic)
    assert res["n"] == 190
    assert np.isfinite(res["t_stat"])


def test_holm_monotonic_and_bounded():
    p = np.array([0.01, 0.02, 0.03, 0.04, 0.05])
    adj = holm_correction(p)
    assert np.all(adj <= 1.0)
    assert np.all(adj >= p)  # 校正后不小于原 p
    # 校正后最小值 = min(p) * m = 0.01 * 5 = 0.05
    assert abs(adj[np.argmin(p)] - 0.05) < 1e-12


def test_bh_monotonic_and_bounded():
    p = np.array([0.001, 0.01, 0.1, 0.5, 0.9])
    q = benjamini_hochberg(p)
    assert np.all(q <= 1.0)
    assert np.all(q >= p)
    # 最大 p 校正后 = p * m / m = p 本身
    assert abs(q[np.argmax(p)] - 0.9) < 1e-12


def test_holm_stricter_than_bh():
    """Holm（FWER）比 BH（FDR）更严格，校正后 p 更大。"""
    rng = _rng(4)
    p = rng.uniform(0.001, 0.1, size=20)
    h = holm_correction(p)
    b = benjamini_hochberg(p)
    assert np.all(h >= b - 1e-12)
