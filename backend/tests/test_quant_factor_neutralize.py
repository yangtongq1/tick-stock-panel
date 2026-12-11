"""factor_neutralize 模块单元测试 — 因子正交化 + β/市值中性化。"""
import numpy as np
import pytest

from app.strategy.factor_neutralize import (
    factor_beta_exposure,
    gram_schmidt_orthogonalize,
    neutralize_returns,
    residualize,
    symmetric_orthogonalize,
)


def _rng(seed: int = 0) -> np.random.Generator:
    return np.random.default_rng(seed)


def test_symmetric_orthogonalize_whitens_covariance():
    rng = _rng(1)
    # 构造高相关因子
    a = rng.normal(size=(2000, 1))
    b = 0.8 * a + 0.4 * rng.normal(size=(2000, 1))
    c = 0.6 * a + 0.5 * b + 0.5 * rng.normal(size=(2000, 1))
    X = np.hstack([a, b, c])
    Xo = symmetric_orthogonalize(X)
    # 正交化后协方差 ≈ 单位阵
    S = Xo.T @ Xo / (Xo.shape[0] - 1)
    assert np.allclose(S, np.eye(3), atol=1e-8)


def test_gram_schmidt_pairwise_orthogonal():
    rng = _rng(2)
    a = rng.normal(size=(1000, 1))
    b = 0.7 * a + rng.normal(size=(1000, 1))
    X = np.hstack([a, b])
    Q = gram_schmidt_orthogonalize(X)
    # 输出单位正交
    assert np.allclose(np.linalg.norm(Q[:, 0]), 1.0, atol=1e-6)
    assert abs(float(Q[:, 0] @ Q[:, 1])) < 1e-9


def test_gram_schmidt_preserves_first_factor_direction():
    rng = _rng(3)
    a = rng.normal(size=(500, 1))
    b = 0.5 * a + rng.normal(size=(500, 1))
    X = np.hstack([a, b])
    Q = gram_schmidt_orthogonalize(X)
    # 第一个因子方向保持（仅归一化）
    assert abs(float(Q[:, 0] @ (a[:, 0] / np.linalg.norm(a[:, 0])))) > 0.999


def test_residualize_orthogonal_to_controls():
    rng = _rng(4)
    z = rng.normal(size=(1500, 1))  # 控制变量（市值代理）
    x = 0.9 * z + rng.normal(size=(1500, 1))  # 与 z 高相关
    resid = residualize(x, z)
    # 残差与 z 相关性 ≈ 0
    corr = float(np.corrcoef(resid[:, 0], z[:, 0])[0, 1])
    assert abs(corr) < 1e-9


def test_neutralize_returns_removes_beta():
    rng = _rng(5)
    m = rng.normal(size=(500,))
    x = 0.7 * m + 0.3 * rng.normal(size=(500,))
    X = x.reshape(-1, 1)
    Xn, beta = neutralize_returns(X, m)
    assert abs(beta[0] - 0.7) < 0.1
    # 中性化后与市场正交
    corr = float(np.corrcoef(Xn[:, 0], m)[0, 1])
    assert abs(corr) < 1e-9


def test_factor_beta_exposure_multivariate():
    rng = _rng(6)
    m = rng.normal(size=(800,))
    f1 = 0.3 * m + rng.normal(size=(800,))
    f2 = -0.5 * m + rng.normal(size=(800,))
    X = np.column_stack([f1, f2])
    beta = factor_beta_exposure(X, m)
    assert abs(beta[0] - 0.3) < 0.1
    assert abs(beta[1] - (-0.5)) < 0.1
