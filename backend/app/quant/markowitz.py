"""均值-方差优化 (Markowitz) — 纯 numpy 手写。

提供三类入口, 全部支持「长仓约束」(A 股个股不可做空) 与「允许卖空」两种口径:
- min_variance_weights : 最小方差组合 (纯风险最小化, 不依赖期望收益)
- max_sharpe_weights   : 最大夏普组合 (切线组合)
- mean_variance_weights: 风险厌恶参数化 (min 0.5λ·w^TΣw - (μ-rf)^T w)

长仓约束 QP (min 0.5 w^T Q w + c^T w, s.t. w>=0, sum=1) 用投影梯度下降
(单纯形投影 + Lipschitz 步长 1/λ_max), 对候选池 ≤ 200 只资产稳健且快速。
无约束 (允许卖空) 用拉格朗日解析解。

约定: 输入的 mean_ret 与 cov 为同一频率 (日频或周频); 年化由调用方按
252 / 调仓频率 处理, 本模块不做假设。
"""
from __future__ import annotations

import numpy as np

from app.quant.covariance import _EPS, nearest_psd

__all__ = [
    "min_variance_weights",
    "max_sharpe_weights",
    "mean_variance_weights",
    "portfolio_stats",
    "project_simplex",
]

_MAX_ITER = 20_000
_TOL = 1e-10


def project_simplex(v: np.ndarray) -> np.ndarray:
    """欧氏投影到单纯形 {w: w>=0, Σw=1} (O(p log p), 标准算法)。"""
    v = np.asarray(v, dtype=np.float64)
    u = np.sort(v)[::-1]
    cssv = np.cumsum(u) - 1.0
    ind = np.arange(1, v.size + 1)
    cond = u - cssv / ind > 0.0
    rho = int(np.count_nonzero(cond))
    if rho == 0:
        return np.zeros_like(v)
    theta = cssv[rho - 1] / rho
    return np.maximum(v - theta, 0.0)


def _solve_long_only_qp(q: np.ndarray, c: np.ndarray) -> np.ndarray:
    """投影梯度下降解长仓约束 QP: min 0.5 w^T Q w + c^T w, s.t. w>=0, Σw=1。"""
    p = q.shape[0]
    if p == 1:
        return np.ones(1)
    # Lipschitz 常数 = 最大特征值 (Q 对称半正定)
    l_val = float(np.linalg.eigvalsh(q).max())
    step = 1.0 / max(l_val, _EPS)
    w = np.full(p, 1.0 / p)
    for _ in range(_MAX_ITER):
        grad = q @ w + c
        w_new = project_simplex(w - step * grad)
        if float(np.max(np.abs(w_new - w))) < _TOL:
            return w_new
        w = w_new
    return w


def _inv(q: np.ndarray) -> np.ndarray:
    """对称矩阵求逆 (求逆前钳正, 防病态协方差)。"""
    return np.linalg.inv(nearest_psd(q))


def min_variance_weights(cov: np.ndarray, *, allow_short: bool = False) -> np.ndarray:
    """最小方差组合权重 (Σw=1)。

    allow_short=False: w>=0 (长仓); allow_short=True: 允许卖空 (解析解)。
    """
    cov = np.asarray(cov, dtype=np.float64)
    p = cov.shape[0]
    if cov.shape != (p, p):
        raise ValueError(f"cov 必须是方阵, 得到 {cov.shape}")
    if allow_short:
        q_inv = _inv(cov)
        ones = np.ones(p)
        w = q_inv @ ones
        w = w / float(ones @ w)
        return w
    return _solve_long_only_qp(cov, np.zeros(p))


def mean_variance_weights(
    mean_ret: np.ndarray,
    cov: np.ndarray,
    risk_aversion: float,
    rf: float = 0.0,
    *,
    allow_short: bool = False,
) -> np.ndarray:
    """风险厌恶参数化均值-方差: min 0.5λ·w^TΣw - (μ-rf)^T w, s.t. Σw=1。

    λ 越大越保守 (λ→∞ 趋于最小方差), λ 越小越激进。
    """
    mean_ret = np.asarray(mean_ret, dtype=np.float64)
    cov = np.asarray(cov, dtype=np.float64)
    p = cov.shape[0]
    if mean_ret.shape != (p,):
        raise ValueError(f"mean_ret 长度 {mean_ret.shape} 与 cov 维度 {p} 不匹配")
    if risk_aversion <= 0:
        raise ValueError("risk_aversion 必须为正")
    excess = mean_ret - rf

    if allow_short:
        q_inv = _inv(cov)
        # w = (1/λ) Q^-1 excess + ν Q^-1 1, ν 由 Σw=1 定
        a = q_inv @ excess
        b = q_inv @ np.ones(p)
        denom = float(np.ones(p) @ b)
        w = a / risk_aversion + b * (1.0 - float(np.ones(p) @ a) / risk_aversion) / denom
        return w
    return _solve_long_only_qp(cov, -excess / risk_aversion)


def max_sharpe_weights(
    mean_ret: np.ndarray,
    cov: np.ndarray,
    rf: float = 0.0,
    *,
    allow_short: bool = False,
    n_lambdas: int = 40,
) -> np.ndarray:
    """最大夏普组合权重 (切线组合)。

    长仓约束下目标非凸 (fractional program), 通过对风险厌恶 λ 的等比网格扫描
    (λ ∈ [1e-4, 1e4]) 求近似切点; 候选池规模小时误差可忽略。
    允许卖空时用解析解 w = Q^-1(μ-rf) / 1^T Q^-1(μ-rf)。
    """
    mean_ret = np.asarray(mean_ret, dtype=np.float64)
    cov = np.asarray(cov, dtype=np.float64)
    p = cov.shape[0]
    if mean_ret.shape != (p,):
        raise ValueError(f"mean_ret 长度 {mean_ret.shape} 与 cov 维度 {p} 不匹配")
    excess = mean_ret - rf

    if allow_short:
        q_inv = _inv(cov)
        w = q_inv @ excess
        total = float(np.ones(p) @ w)
        if abs(total) < _EPS:
            return np.zeros(p)
        return w / total

    best_w: np.ndarray | None = None
    best_sharpe = -np.inf
    for lam in np.logspace(-4, 4, n_lambdas):
        w = _solve_long_only_qp(cov, -excess / lam)
        stats = portfolio_stats(w, mean_ret, cov, rf=rf, annualize=False)
        if stats["sharpe"] > best_sharpe:
            best_sharpe = stats["sharpe"]
            best_w = w
    return best_w if best_w is not None else np.full(p, 1.0 / p)


def portfolio_stats(
    weights: np.ndarray,
    mean_ret: np.ndarray,
    cov: np.ndarray,
    rf: float = 0.0,
    *,
    annualize: bool = True,
    periods_per_year: int = 252,
) -> dict:
    """组合统计: 期望收益 / 波动 / 夏普 (可选年化)。"""
    weights = np.asarray(weights, dtype=np.float64)
    mean_ret = np.asarray(mean_ret, dtype=np.float64)
    cov = np.asarray(cov, dtype=np.float64)
    mu = float(weights @ mean_ret)
    var = float(weights @ cov @ weights)
    vol = float(np.sqrt(max(var, 0.0)))
    ann = float(np.sqrt(periods_per_year)) if annualize else 1.0
    if annualize:
        mu *= periods_per_year
        vol *= ann
    sharpe = float((mu - rf) / vol) if vol > _EPS else 0.0
    return {
        "expected_return": mu,
        "volatility": vol,
        "sharpe": sharpe,
        "n_assets": int(weights.size),
        "n_nonzero": int(np.count_nonzero(weights > _EPS)),
        "max_weight": float(weights.max()) if weights.size else 0.0,
    }
