"""岭回归 (Ridge Regression) — 纯 numpy 手写, 用于 ML 因子合成。

闭式解: w* = (XᵀX + λI)⁻¹ Xᵀ y
岭回归在特征相关 (因子共线) 时比 OLS 稳定, 是「用现有因子预测未来收益、产出
合成因子」的零依赖首选线性模型。

组件:
- standardize / ridge_fit / ridge_predict : 带特征标准化的岭回归 (防 λ 尺度依赖)
- ridge_cv : k-fold 交叉验证选最优正则化系数 λ

零新增依赖。
"""
from __future__ import annotations

import numpy as np

__all__ = [
    "ridge_fit",
    "ridge_predict",
    "ridge_cv",
]

_EPS = 1e-12


def ridge_fit(
    x: np.ndarray,
    y: np.ndarray,
    alpha: float,
    *,
    fit_intercept: bool = True,
) -> dict:
    """岭回归拟合。返回 {coef, intercept, mean, std, alpha}。

    x: (n, p) 特征矩阵 (会先按列标准化, 记录 mean/std 供 predict 复用)
    y: (n,) 标签
    alpha: 正则化系数 (≥0, 0 = OLS)
    """
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64).ravel()
    if x.ndim != 2:
        raise ValueError(f"x 必须二维 (n, p), 得到 {x.shape}")
    n, p = x.shape
    if y.size != n or n <= p + 1:
        raise ValueError(f"样本不足: n={n}, p={p}")
    if alpha < 0:
        raise ValueError("alpha 必须非负")

    mean = x.mean(axis=0)
    std = x.std(axis=0, ddof=1)
    std_safe = np.where(std > _EPS, std, 1.0)
    x_std = (x - mean) / std_safe

    y_mean = float(y.mean())
    y_centered = y - y_mean

    xtx = x_std.T @ x_std
    reg = xtx + alpha * np.eye(p)
    coef = np.linalg.solve(reg, x_std.T @ y_centered)

    intercept = y_mean - float(coef @ (mean / std_safe)) if fit_intercept else 0.0

    return {
        "coef": coef,
        "intercept": float(intercept),
        "mean": mean,
        "std": std_safe,
        "alpha": float(alpha),
    }


def ridge_predict(model: dict, x: np.ndarray) -> np.ndarray:
    """用拟合好的岭回归模型预测。"""
    x = np.asarray(x, dtype=np.float64)
    if x.ndim == 1:
        x = x.reshape(1, -1)
    x_std = (x - model["mean"]) / model["std"]
    return x_std @ model["coef"] + model["intercept"]


def ridge_cv(
    x: np.ndarray,
    y: np.ndarray,
    alphas: list[float],
    *,
    k: int = 5,
    seed: int | None = None,
) -> dict:
    """k-fold 交叉验证选最优 λ (最小化 MSE)。返回 {best_alpha, best_score, scores}。"""
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64).ravel()
    n = x.shape[0]
    if k > n or k < 2:
        raise ValueError(f"k 须在 [2, n] 之间, n={n}")

    rng = np.random.default_rng(seed)
    idx = rng.permutation(n)
    fold_size = n // k

    best_alpha = float(alphas[0])
    best_score = float("inf")
    scores: dict[float, float] = {}

    for alpha in alphas:
        mse_total = 0.0
        for fold in range(k):
            val_idx = idx[fold * fold_size:(fold + 1) * fold_size]
            tr_idx = np.setdiff1d(idx, val_idx, assume_unique=True)
            model = ridge_fit(x[tr_idx], y[tr_idx], alpha)
            pred = ridge_predict(model, x[val_idx])
            mse_total += float(np.mean((pred - y[val_idx]) ** 2))
        mse = mse_total / k
        scores[float(alpha)] = mse
        if mse < best_score:
            best_score = mse
            best_alpha = float(alpha)

    return {"best_alpha": best_alpha, "best_score": float(best_score), "scores": scores}
