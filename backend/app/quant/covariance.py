"""协方差估计 — 样本协方差 + Ledoit-Wolf 收缩 (组合配权的数值基础)。

为什么必须收缩: 中低频指增的候选池通常 30~50 只, 用 250 个交易日估计样本
协方差时, 样本协方差矩阵病态 (特征值过散), 直接求逆会把权重集中在噪声方向,
导致 Markowitz 组合样本外崩溃。Ledoit-Wolf 收缩把样本协方差向一个低方差的
结构化目标 (标量单位阵 μI) 收缩, 显著改善求逆稳定性。

数学 (Ledoit & Wolf 2004, "A well-conditioned estimator for large-dimensional
covariance matrices", shrinkage target = 标量单位阵 μI):
  S     = X^T X / n                        (样本协方差, MLE 口径)
  μ     = tr(S) / p                        (平均方差, 即收缩目标标量)
  γ     = Σ_ij (S_ij - μ δ_ij)^2           (样本与目标的平方距离)
  π     = Σ_ij AsyVar(√n·S_ij)            (样本协方差元素渐近方差之和)
  ρ     = (1/p)·Σ_i AsyVar(√n·S_ii)       (目标 μ 与样本的渐近协方差之和)
  δ*    = min(1, max(0, (π - ρ)/(γ·n)))   (最优收缩强度, 含 1/n 因子)
  Σ_LW  = δ* · μI + (1-δ*) · S             (收缩协方差)

全部 numpy 手写, 无 scipy/sklearn。
"""
from __future__ import annotations

import numpy as np

_EPS = 1e-12


def sample_covariance(returns: np.ndarray, *, assume_centered: bool = False) -> np.ndarray:
    """样本协方差矩阵 (MLE 口径, 用 n 归一化, 与 Ledoit-Wolf 一致)。

    returns: (n_samples, n_features) 收益率矩阵 (行=时间, 列=资产)。
    返回 (n_features, n_features) 对称协方差。
    """
    returns = np.asarray(returns, dtype=np.float64)
    if returns.ndim != 2:
        raise ValueError(f"returns 必须是二维 (n_samples, n_features), 得到 {returns.shape}")
    n, _p = returns.shape
    if n < 2:
        raise ValueError("样本数不足 (至少 2 个观测)")
    x = returns if assume_centered else returns - returns.mean(axis=0, keepdims=True)
    return (x.T @ x) / n


def ledoit_wolf_shrinkage(returns: np.ndarray) -> tuple[np.ndarray, float]:
    """Ledoit-Wolf 收缩协方差 (shrinkage target = 标量单位阵 μI)。

    返回 (shrunk_cov, shrinkage):
      shrunk_cov: (p, p) 收缩协方差, 正定 (只要样本非退化)
      shrinkage : [0, 1] 收缩强度, 越大越向 μI 收缩 (样本越不可信)

    π 的估计: Var(S_ij) 的 plug-in 估计为
      π_ij = (n / (n-1)^2) Σ_k [ x_ki x_kj - S_ij ]^2
    故 π = (n / (n-1)^2) Σ_k ‖x_k x_k^T - S‖_F^2 (x 已去均值)。
    """
    returns = np.asarray(returns, dtype=np.float64)
    if returns.ndim != 2:
        raise ValueError(f"returns 必须是二维 (n_samples, n_features), 得到 {returns.shape}")
    n, p = returns.shape
    if n < 3:
        raise ValueError(f"样本数不足 (至少 3 个观测才能估计收缩强度), 当前 {n}")
    x = returns - returns.mean(axis=0, keepdims=True)

    s = (x.T @ x) / n
    mu = float(np.trace(s) / p)

    # γ = Σ_ij (S_ij - μ δ_ij)^2 = Σ S_ij^2 - p μ^2
    gamma = float(np.sum(s * s) - p * mu * mu)
    if gamma <= _EPS:
        # 样本协方差已退化为 μI (理论上不可能, 除非 p=1 或全零), 直接返回目标
        return mu * np.eye(p), 1.0

    # π - ρ (向量化)。恒等式:
    #   Σ_k Σ_ij (x_ki x_kj - S_ij)^2 = Σ_k ‖x_k‖^4 - n‖S‖_F^2
    # 故 π = (n/(n-1)^2) · [ Σ_k ‖x_k‖^4 - n‖S‖_F^2 ]
    # ρ = (1/p) Σ_i AsyVar(√n S_ii), 其对角项 π_ii 用 x 的四阶矩:
    #   π_ii = (n/(n-1)^2) · [ Σ_k x_ki^4 - n S_ii^2 ]
    fro_s = float(np.sum(s * s))
    row_norm_sq = np.sum(x * x, axis=1)  # (n,) 每行范数平方 ‖x_k‖^2
    pi_scaled = float(np.sum(row_norm_sq * row_norm_sq)) - n * fro_s

    x4 = np.sum(x ** 4, axis=0)  # (p,) Σ_k x_ki^4, 逐列
    diag_scaled = x4 - n * np.diag(s) ** 2
    rho_scaled = float(diag_scaled.sum()) / p

    factor = n / ((n - 1.0) ** 2)
    pi_minus_rho = factor * (pi_scaled - rho_scaled)

    # δ* = (π - ρ) / (γ · n), clamp 到 [0, 1]
    shrinkage = min(max(pi_minus_rho / (gamma * n), 0.0), 1.0)
    shrunk = shrinkage * mu * np.eye(p) + (1.0 - shrinkage) * s
    return shrunk, float(shrinkage)


def correlation_from_cov(cov: np.ndarray) -> np.ndarray:
    """协方差 → 相关系数矩阵 (用于因子低相关筛选 / 诊断)。"""
    cov = np.asarray(cov, dtype=np.float64)
    std = np.sqrt(np.clip(np.diag(cov), _EPS, None))
    return cov / np.outer(std, std)


def nearest_psd(cov: np.ndarray) -> np.ndarray:
    """把可能非正定的协方差钳正: 对称化 + 截断负特征值 (数值稳健兜底)。

    用于极端样本 (高度共线) 下保证 Markowitz 求逆可行; 正常路径不会走到这里。
    """
    cov = np.asarray(cov, dtype=np.float64)
    cov = (cov + cov.T) / 2.0
    vals, vecs = np.linalg.eigh(cov)
    vals = np.clip(vals, _EPS, None)
    return (vecs * vals) @ vecs.T
