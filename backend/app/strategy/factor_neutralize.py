"""因子正交化 + β/市值中性化（纯 alpha 化）。

多因子模型的另外两个必要条件：
1. **低相关性**（冗余因子 → 正交化消除共线性）；
2. **不过度依赖 β 但不脱离市场**（对市场/市值中性化，剥离系统性暴露，保留
   与 β 相对向的特质 alpha）。

本模块提供纯 numpy 的数学工具（正交化 + 残差化 + 收益中性化），零新增依赖：
- symmetric_orthogonalize: Löwdin 对称正交化（协方差阵 S 开方逆变换）
- gram_schmidt_orthogonalize: 顺序施密特正交化（按优先级逐因子去冗余）
- residualize: 对控制变量（市值/β/行业哑变量）横截面回归取残差
- neutralize_returns: 因子收益序列对市场收益回归取残差（β 中性化）
- factor_beta_exposure: 每个因子对市场的时序 β 暴露

输入约定：因子暴露矩阵 X 为已截面 z-score 的 pooled 矩阵 (M, F)。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

__all__ = [
    "symmetric_orthogonalize",
    "gram_schmidt_orthogonalize",
    "residualize",
    "neutralize_returns",
    "factor_beta_exposure",
]


def _clean(X: np.ndarray) -> np.ndarray:
    X = np.asarray(X, dtype=np.float64)
    if X.size == 0:
        return X
    return X[np.isfinite(X).all(axis=1)]


def symmetric_orthogonalize(X: np.ndarray, *, floor: float = 1e-12) -> np.ndarray:
    """Löwdin 对称正交化：X' = X · S^(-1/2)，使 X' 的列协方差 ≈ 单位阵。

    S = XᵀX/(M-1) 为因子协方差矩阵；S = VΛVᵀ 特征分解，S^(-1/2) = VΛ^(-1/2)Vᵀ。
    完全共线（特征值≈0）的维度被 floor 钳制，避免除零；共线因子应先在诊断阶段剔除。
    """
    X = _clean(X)
    if X.ndim != 2 or X.shape[0] < 2:
        return X
    M = X.shape[0]
    S = (X.T @ X) / (M - 1.0)
    w, V = np.linalg.eigh(S)
    w = np.maximum(w, floor)
    inv_sqrt = (V / np.sqrt(w)) @ V.T  # V diag(1/√w) Vᵀ
    return X @ inv_sqrt


def gram_schmidt_orthogonalize(X: np.ndarray, *, order: list[int] | None = None) -> np.ndarray:
    """顺序施密特正交化：按 order 指定的因子优先级，逐因子去除与前面因子的共线部分。

    输出为单位正交列（模 1），不保留原始尺度——正交化后应重新截面 z-score。
    order 默认按列顺序；可指定优先级（把最想保留原貌的因子放前面）。
    """
    X = _clean(X)
    if X.ndim != 2 or X.shape[0] < 2:
        return X
    M, F = X.shape
    cols = list(range(F)) if order is None else list(order)
    Q = np.zeros((M, F), dtype=np.float64)
    for out_idx, k in enumerate(cols):
        q = X[:, k].copy()
        for j in range(out_idx):
            q -= (Q[:, j] @ q) * Q[:, j]
        norm = float(np.linalg.norm(q))
        if norm > 1e-12:
            Q[:, out_idx] = q / norm
        else:
            Q[:, out_idx] = 0.0
    return Q


def residualize(X: np.ndarray, Z: np.ndarray) -> np.ndarray:
    """横截面回归残差化（中性化通用）：X_resid = X - Z·(ZᵀZ)⁻¹Zᵀ·X。

    X: (M, F) 目标因子暴露；Z: (M, K) 控制变量（如 log 市值 / β，不含截距，
    截距自动加入）。残差与 Z 的每一列正交（相关性≈0）。
    使用 lstsq 伪逆处理近奇异设计矩阵。
    """
    X = np.asarray(X, dtype=np.float64)
    Z = np.asarray(Z, dtype=np.float64)
    if X.ndim != 2 or Z.ndim != 2 or X.shape[0] != Z.shape[0]:
        return X
    M = X.shape[0]
    Zc = np.column_stack([np.ones(M, dtype=np.float64), Z])
    w = np.linalg.lstsq(Zc, X, rcond=None)[0]
    return X - Zc @ w


def factor_beta_exposure(X: np.ndarray, market: np.ndarray) -> np.ndarray:
    """每个因子对市场的时序 β 暴露：β_f = Cov(r_f, r_m) / Var(r_m)。

    X: (T, F) 因子收益（或暴露时序）矩阵；market: (T,) 市场收益序列。
    返回 (F,) β 数组。样本 < 20 返回全 0。
    """
    X = np.asarray(X, dtype=np.float64)
    m = np.asarray(market, dtype=np.float64).ravel()
    if X.ndim != 2 or m.size != X.shape[0] or X.shape[0] < 20:
        F = X.shape[1] if X.ndim == 2 else 0
        return np.zeros(F, dtype=np.float64)
    var_m = float(np.var(m, ddof=1))
    if var_m < 1e-14:
        return np.zeros(X.shape[1], dtype=np.float64)
    covs = np.array([float(np.cov(X[:, j], m, ddof=1)[0, 1]) for j in range(X.shape[1])])
    return covs / var_m


def neutralize_returns(
    X: np.ndarray,
    market: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """β 中性化：因子收益对市场收益回归取残差。

    r_f_neutral = r_f - β_f·r_m，β_f 为时序回归系数。
    返回 (X_neutral, beta)，X_neutral 与市场收益正交（相关性≈0）。
    """
    X = np.asarray(X, dtype=np.float64)
    m = np.asarray(market, dtype=np.float64).ravel()
    if X.ndim != 2 or m.size != X.shape[0]:
        return X, np.zeros(X.shape[1] if X.ndim == 2 else 0)
    beta = factor_beta_exposure(X, m)
    resid = X - beta[None, :] * m[:, None]
    return resid, beta
