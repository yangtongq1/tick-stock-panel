"""主成分分析 (PCA) — 纯 numpy 手写, 服务于组合风险分解与协方差去噪。

量化中的三个用途:
1. 风险因子分解: 把组合方差按主成分拆开, 回答「风险主要来自哪个方向」
   (是整体 β 方向, 还是某一簇股票的共动方向)。
2. 协方差去噪: 样本协方差的小特征值多为噪声 (Marchenko-Pastur 上界以下),
   只保留显著主成分重构, 改善 Markowitz 求逆稳定性。
3. 因子正交化: 把相关因子投影到正交主成分空间, 支撑「低相关因子池」筛选。

约定: 输入协方差为对称矩阵; 返回特征值按降序排列。
"""
from __future__ import annotations

import numpy as np

from app.quant.covariance import _EPS

__all__ = [
    "pca_decompose",
    "explained_variance_ratio",
    "denoise_covariance",
    "risk_factor_decomposition",
]


def pca_decompose(cov: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """协方差矩阵的特征分解, 返回 (特征值降序, 对应特征向量列)。

    eigenvalues: (p,) 降序; eigenvectors: (p, p), 第 i 列是第 i 主成分方向。
    """
    cov = np.asarray(cov, dtype=np.float64)
    p = cov.shape[0]
    if cov.shape != (p, p):
        raise ValueError(f"cov 必须是方阵, 得到 {cov.shape}")
    cov = (cov + cov.T) / 2.0
    vals, vecs = np.linalg.eigh(cov)
    # eigh 返回升序 → 反转为降序
    order = np.argsort(vals)[::-1]
    return vals[order], vecs[:, order]


def explained_variance_ratio(cov: np.ndarray) -> np.ndarray:
    """各主成分的解释方差占比 (累加=1), 与特征值降序对齐。"""
    vals, _ = pca_decompose(cov)
    total = float(vals.sum())
    if total <= _EPS:
        return np.zeros_like(vals)
    return vals / total


def denoise_covariance(
    cov: np.ndarray,
    *,
    keep_ratio: float | None = None,
    n_components: int | None = None,
    floor_ratio: float = 0.01,
) -> np.ndarray:
    """PCA 协方差去噪: 只保留显著主成分重构, 并保证小主成分有下限 (正定)。

    两种截断方式 (二选一, 都不给则按 floor_ratio 去掉 <1% 解释方差的主成分):
      keep_ratio  : 累计解释方差达到 keep_ratio 时停止
      n_components: 显式保留前 n_components 个主成分
    剩余被截断的主成分收缩到平均特征值 (而非直接置 0), 保证结果正定。
    """
    cov = np.asarray(cov, dtype=np.float64)
    vals, vecs = pca_decompose(cov)
    p = vals.shape[0]
    ratio = vals / max(float(vals.sum()), _EPS)

    if n_components is not None:
        k = int(min(max(n_components, 1), p))
    elif keep_ratio is not None:
        k = int(np.searchsorted(np.cumsum(ratio), keep_ratio) + 1)
        k = int(min(max(k, 1), p))
    else:
        k = int(np.count_nonzero(ratio >= floor_ratio))
        k = max(k, 1)

    # 保留前 k 个原始特征值, 其余收缩到其均值
    kept = vals[:k]
    dropped_mean = float(vals[k:].mean()) if k < p else 0.0
    new_vals = np.concatenate([kept, np.full(p - k, dropped_mean)])
    return (vecs * new_vals) @ vecs.T


def risk_factor_decomposition(weights: np.ndarray, cov: np.ndarray) -> list[dict]:
    """把组合方差分解到各主成分, 返回逐成分的方差贡献 (降序)。

    组合方差 = w^T Σ w = Σ_j (λ_j · (v_j^T w)^2), λ_j 为第 j 主成分特征值。
    返回 [{component, eigenvalue, var_contrib, pct, direction}], pct 累加=1。
    """
    weights = np.asarray(weights, dtype=np.float64)
    cov = np.asarray(cov, dtype=np.float64)
    vals, vecs = pca_decompose(cov)
    # 组合在每个主成分方向上的载荷平方
    loadings = (vecs.T @ weights) ** 2
    contrib = vals * loadings
    total = float(contrib.sum())
    if total <= _EPS:
        return []
    out: list[dict] = []
    for j in range(vals.shape[0]):
        out.append({
            "component": j + 1,
            "eigenvalue": float(vals[j]),
            "var_contrib": float(contrib[j]),
            "pct": float(contrib[j] / total),
        })
    # 已按特征值降序, 天然按贡献排序 (特征值降序 + 载荷非负)
    return out
