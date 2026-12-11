"""GARCH(1,1) 波动率模型 — 纯 numpy 手写。

GARCH(1,1) 方程 (均值方程 r_t = μ + ε_t):
  σ²_t = ω + α·ε²_{t-1} + β·σ²_{t-1}
其中 σ²_t 为条件方差, ε_t 为均值方程的残差。

参数估计用 variance targeting (方差目标) 消去 ω:
  ω = σ²_uncond · (1 - α - β),  σ²_uncond = 样本无条件方差
再对 (α, β) 做二维网格 MLE (α+β<0.999 保证平稳)。网格法无梯度、可复现、
数值稳定, 避免引入 scipy.optimize。

对数似然 (高斯残差):
  L = -0.5 Σ_t [ ln(σ²_t) + ε²_t / σ²_t ]

用途: 输出条件波动率序列 (风险预算) + 前向波动率预测 (目标波动率缩仓),
支撑组合的风险预算与波动率择时。
"""
from __future__ import annotations

import numpy as np

__all__ = [
    "garch_loglik",
    "fit_garch",
    "conditional_volatility",
    "forecast_volatility",
]

_EPS = 1e-12

# 网格范围 (α ∈ [0.01, 0.35], β ∈ [0.55, 0.99]) 覆盖 A 股日频典型值
_ALPHA_GRID = np.linspace(0.01, 0.35, 70)
_BETA_GRID = np.linspace(0.55, 0.99, 90)


def garch_loglik(
    eps: np.ndarray,
    omega: float,
    alpha: float,
    beta: float,
    *,
    init_var: float | None = None,
) -> float:
    """GARCH(1,1) 对数似然 (残差 eps 已去均值)。"""
    eps = np.asarray(eps, dtype=np.float64)
    n = eps.size
    if n < 2:
        return -np.inf
    if init_var is None:
        init_var = float(np.var(eps))
    sigma2 = np.empty(n)
    sigma2[0] = max(init_var, _EPS)
    e2 = eps * eps
    for t in range(1, n):
        sigma2[t] = omega + alpha * e2[t - 1] + beta * sigma2[t - 1]
        if sigma2[t] <= _EPS:
            return -np.inf
    ll = -0.5 * float(np.sum(np.log(sigma2) + e2 / sigma2))
    return ll


def _sigma2_series(
    eps: np.ndarray,
    omega: float,
    alpha: float,
    beta: float,
    *,
    init_var: float | None = None,
) -> np.ndarray:
    eps = np.asarray(eps, dtype=np.float64)
    n = eps.size
    if init_var is None:
        init_var = float(np.var(eps))
    sigma2 = np.empty(n)
    sigma2[0] = max(init_var, _EPS)
    e2 = eps * eps
    for t in range(1, n):
        sigma2[t] = omega + alpha * e2[t - 1] + beta * sigma2[t - 1]
    return np.maximum(sigma2, _EPS)


def fit_garch(returns: np.ndarray, *, mean: float | None = None) -> dict:
    """拟合 GARCH(1,1), 返回参数与诊断。

    returns: 一维收益率序列。
    返回 {
      omega, alpha, beta, mu, persistence(α+β),
      sigma2_uncond, loglik, n_obs,
      cond_vol: 条件波动率序列 (日频, 与输入同频),
    }
    """
    returns = np.asarray(returns, dtype=np.float64).ravel()
    n = returns.size
    if n < 30:
        raise ValueError(f"样本不足 (至少 30 个观测), 当前 {n}")
    mu = float(np.mean(returns)) if mean is None else float(mean)
    eps = returns - mu
    sigma2_uncond = float(np.var(eps))

    best: tuple[float, float, float, float] | None = None  # (loglik, omega, alpha, beta)
    for alpha in _ALPHA_GRID:
        for beta in _BETA_GRID:
            if alpha + beta >= 0.999:
                continue
            omega = sigma2_uncond * (1.0 - alpha - beta)
            if omega <= _EPS:
                continue
            ll = garch_loglik(eps, omega, alpha, beta, init_var=sigma2_uncond)
            if best is None or ll > best[0]:
                best = (ll, omega, alpha, beta)

    if best is None:
        raise RuntimeError("GARCH 参数估计失败 (无可行参数组合)")

    loglik, omega, alpha, beta = best
    sigma2 = _sigma2_series(eps, omega, alpha, beta, init_var=sigma2_uncond)
    return {
        "omega": float(omega),
        "alpha": float(alpha),
        "beta": float(beta),
        "mu": mu,
        "persistence": float(alpha + beta),
        "sigma2_uncond": sigma2_uncond,
        "loglik": float(loglik),
        "n_obs": n,
        "cond_vol": np.sqrt(sigma2),
    }


def conditional_volatility(returns: np.ndarray, params: dict) -> np.ndarray:
    """给定已拟合参数, 输出条件波动率序列 (与输入同频)。"""
    returns = np.asarray(returns, dtype=np.float64).ravel()
    eps = returns - float(params.get("mu", np.mean(returns)))
    sigma2 = _sigma2_series(
        eps,
        float(params["omega"]),
        float(params["alpha"]),
        float(params["beta"]),
        init_var=float(params.get("sigma2_uncond", np.var(eps))),
    )
    return np.sqrt(sigma2)


def forecast_volatility(params: dict, horizon: int = 1, last_vol: float | None = None) -> float:
    """前向 h 步条件波动率预测 (均值回归到无条件波动率)。

    E[σ²_{T+h}] = σ²_L + (α+β)^h · (σ²_T - σ²_L)
    其中 σ²_L = ω / (1-α-β) 为长期无条件方差。
    last_vol: 当前条件波动率 (缺省用 params['cond_vol'][-1])。
    """
    omega = float(params["omega"])
    alpha = float(params["alpha"])
    beta = float(params["beta"])
    persistence = alpha + beta
    sigma2_L = omega / (1.0 - persistence) if persistence < 1.0 - _EPS else float(params.get("sigma2_uncond", 0.0))
    if last_vol is None:
        cv = params.get("cond_vol")
        last_vol = float(cv[-1]) if cv is not None and len(cv) else float(np.sqrt(sigma2_L))
    sigma2_T = float(last_vol) ** 2
    sigma2_h = sigma2_L + (persistence ** horizon) * (sigma2_T - sigma2_L)
    return float(np.sqrt(max(sigma2_h, 0.0)))
