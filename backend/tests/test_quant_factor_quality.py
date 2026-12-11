"""factor_quality 模块单元测试 — 因子相关性矩阵 + VIF 共线性检测。"""
import numpy as np
import pytest

from app.strategy.factor_quality import (
    factor_correlation_matrix,
    factor_quality_report,
    vif_from_exposures,
)


def _rng(seed: int = 0) -> np.random.Generator:
    return np.random.default_rng(seed)


def test_corr_identity_for_independent_factors():
    rng = _rng(1)
    X = rng.normal(size=(500, 4))  # 4 个独立因子
    corr = factor_correlation_matrix(X)
    assert corr.shape == (4, 4)
    assert np.allclose(np.diag(corr), 1.0)
    # 独立因子间相关应接近 0
    off = corr[~np.eye(4, dtype=bool)]
    assert np.all(np.abs(off) < 0.15)


def test_vif_near_one_for_independent_factors():
    rng = _rng(2)
    X = rng.normal(size=(1000, 5))
    vif = vif_from_exposures(X)
    assert vif.shape == (5,)
    assert np.all(vif > 0.9) and np.all(vif < 1.3)


def test_perfect_collinearity_infinite_vif():
    rng = _rng(3)
    a = rng.normal(size=(500, 1))
    b = 2.0 * a + 0.1
    c = rng.normal(size=(500, 1))
    X = np.hstack([a, b, c])
    vif = vif_from_exposures(X)
    # a 与 b 完全线性相关 → 两者 VIF 都趋于 +inf（完全共线）
    assert not np.isfinite(vif[0])
    assert not np.isfinite(vif[1])
    assert np.isfinite(vif[2])


def test_high_corr_pair_detected():
    rng = _rng(4)
    a = rng.normal(size=(1000, 1))
    b = 0.9 * a + 0.2 * rng.normal(size=(1000, 1))  # 高相关
    c = rng.normal(size=(1000, 1))
    X = np.hstack([a, b, c])
    rep = factor_quality_report(X, ["mom", "mom2", "quality"])
    assert rep["n_factors"] == 3
    # a 与 b 应被识别为高相关对
    pairs = {(p["factor_a"], p["factor_b"]) for p in rep["high_corr_pairs"]}
    assert ("mom", "mom2") in pairs
    # 相关值应显著大于阈值
    pair = next(p for p in rep["high_corr_pairs"] if p["factor_a"] == "mom")
    assert pair["corr"] > 0.7


def test_vif_monotonic_with_correlation():
    """相关越强，VIF 越高。"""
    rng = _rng(5)
    base = rng.normal(size=(2000, 1))
    noise = rng.normal(size=(2000, 1))
    vifs = []
    for rho in (0.0, 0.5, 0.9):
        b = rho * base + np.sqrt(max(1 - rho**2, 0.0)) * noise
        X = np.hstack([base, b, rng.normal(size=(2000, 1))])
        vifs.append(vif_from_exposures(X)[0])
    assert vifs[0] < vifs[1] < vifs[2]


def test_report_clean_for_clean_pool():
    rng = _rng(6)
    X = rng.normal(size=(800, 4))
    rep = factor_quality_report(X, ["f1", "f2", "f3", "f4"])
    assert rep["n_samples"] == 800
    assert rep["high_corr_pairs"] == []
    assert rep["redundant_factors"] == []
    assert "低相关" in rep["conclusion"]
    assert all(r["verdict"] == "正常" for r in rep["vif"])


def test_nan_rows_dropped():
    rng = _rng(7)
    X = rng.normal(size=(500, 3))
    X[:10, 1] = np.nan  # 污染部分行
    vif = vif_from_exposures(X)
    assert np.all(np.isfinite(vif))
    corr = factor_correlation_matrix(X)
    assert corr.shape == (3, 3)
