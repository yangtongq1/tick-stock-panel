"""协整性与统计套利 — 纯 numpy 手写。

协整: 两个非平稳序列的某个线性组合是平稳的, 说明两者存在长期均衡关系,
价差偏离均衡后倾向于均值回归 —— 这是配对交易 (pairs trading) 的数学基础。

组件:
- ols                : 普通最小二乘 (含截距), 零 scipy
- adf_statistic      : ADF 单位根检验统计量 (含截距, 手写滞后差分回归)
- engle_granger      : Engle-Granger 两步法协整检验
- spread_zscore      : 价差滚动 z-score (交易信号)
- half_life          : 均值回归半衰期 (AR(1) 系数)

用途: 中低频统计套利——筛选协整的股票对, 价差 z-score 超阈值开仓、回归平仓。
零新增依赖。
"""
from __future__ import annotations

import math

import numpy as np

__all__ = [
    "ols",
    "adf_statistic",
    "engle_granger",
    "spread_zscore",
    "half_life",
]

_EPS = 1e-12

# ADF 5% 临界值 (含截距, MacKinnon 响应面大样本近似)
_ADF_CRIT_5PCT = -2.8621


def ols(y: np.ndarray, x: np.ndarray) -> dict:
    """普通最小二乘 y = X·β + ε (X 已含截距列)。

    返回 {beta, residuals, rss, se(beta), t_stats}。
    """
    y = np.asarray(y, dtype=np.float64).ravel()
    x = np.asarray(x, dtype=np.float64)
    if x.ndim == 1:
        x = x.reshape(-1, 1)
    n, k = x.shape
    if y.size != n or n <= k:
        raise ValueError(f"样本不足: n={n}, 参数 k={k}")
    xtx = x.T @ x
    try:
        xtx_inv = np.linalg.inv(xtx)
    except np.linalg.LinAlgError:
        xtx_inv = np.linalg.pinv(xtx)
    beta = xtx_inv @ (x.T @ y)
    resid = y - x @ beta
    rss = float(resid @ resid)
    dof = n - k
    sigma2 = rss / dof if dof > 0 else _EPS
    se = np.sqrt(np.clip(np.diag(xtx_inv) * sigma2, _EPS, None))
    t_stats = beta / se
    return {
        "beta": beta,
        "residuals": resid,
        "rss": rss,
        "se": se,
        "t_stats": t_stats,
        "sigma2": sigma2,
    }


def adf_statistic(series: np.ndarray, *, max_lag: int = 5) -> dict:
    """ADF (Augmented Dickey-Fuller) 单位根检验统计量。

    回归: Δy_t = α + β·y_{t-1} + Σ γ_i·Δy_{t-i} + ε_t, 检验 H0: β=0 (有单位根)。
    返回 {statistic, crit_5pct, is_stationary, lag, n}。
    statistic < crit_5pct → 拒绝单位根 (平稳)。
    """
    series = np.asarray(series, dtype=np.float64).ravel()
    n = series.size
    if n < 30:
        raise ValueError(f"样本不足 (至少 30 个观测), 当前 {n}")

    # 用 BIC 选滞后阶数 (简化: 固定 max_lag)
    lag = int(max_lag)
    dy = np.diff(series)  # 长度 n-1
    # 因变量: dy[t], t = lag .. n-2 (对齐 y_{t-1} 与 lag 个滞后差分)
    y_var = dy[lag:]                     # Δy_t
    y_lag1 = series[lag:-1]              # y_{t-1}
    cols = [np.ones_like(y_var), y_lag1]
    for i in range(1, lag + 1):
        cols.append(dy[lag - i:-i])      # Δy_{t-i}
    x = np.column_stack(cols)

    fit = ols(y_var, x)
    beta_idx = 1
    beta_hat = fit["beta"][beta_idx]
    se_beta = fit["se"][beta_idx]
    statistic = float(beta_hat / se_beta) if se_beta > _EPS else 0.0
    return {
        "statistic": statistic,
        "crit_5pct": _ADF_CRIT_5PCT,
        "is_stationary": bool(statistic < _ADF_CRIT_5PCT),
        "lag": lag,
        "n": int(n),
    }


def engle_granger(
    x: np.ndarray,
    y: np.ndarray,
    *,
    max_lag: int = 5,
) -> dict:
    """Engle-Granger 两步法协整检验。

    第一步: y = α + β·x + ε (OLS)。
    第二步: 对残差 ε 做 ADF 检验, 平稳则 (x, y) 协整。
    返回 {alpha, beta, spread, adf, is_cointegrated}。
    """
    x = np.asarray(x, dtype=np.float64).ravel()
    y = np.asarray(y, dtype=np.float64).ravel()
    if x.size != y.size or x.size < 30:
        raise ValueError("x/y 长度须一致且至少 30 个观测")
    xx = np.column_stack([np.ones_like(x), x])
    fit = ols(y, xx)
    alpha, beta = float(fit["beta"][0]), float(fit["beta"][1])
    spread = fit["residuals"]
    adf = adf_statistic(spread, max_lag=max_lag)
    return {
        "alpha": alpha,
        "beta": beta,
        "spread": spread,
        "adf": adf,
        "is_cointegrated": bool(adf["is_stationary"]),
    }


def spread_zscore(
    x: np.ndarray,
    y: np.ndarray,
    beta: float,
    *,
    window: int = 20,
) -> np.ndarray:
    """价差滚动 z-score: z_t = (spread_t - μ_roll) / σ_roll。

    spread = y - β·x。z 超 ±2 触发开仓 (价差偏离), 回归 0 平仓。
    """
    x = np.asarray(x, dtype=np.float64).ravel()
    y = np.asarray(y, dtype=np.float64).ravel()
    if x.size != y.size:
        raise ValueError("x/y 长度须一致")
    spread = y - beta * x
    n = spread.size
    z = np.full(n, np.nan)
    for t in range(window, n):
        win = spread[t - window:t]
        mu = float(win.mean())
        sd = float(win.std(ddof=1))
        if sd > _EPS:
            z[t] = (spread[t] - mu) / sd
    return z


def half_life(spread: np.ndarray) -> float:
    """均值回归半衰期 (交易日): 从 AR(1) 系数 φ 估计。

    spread_t = φ·spread_{t-1} + ε_t, half-life = -ln(2)/ln(φ), 要求 0<φ<1。
    半衰期越短, 均值回归越快, 越适合统计套利。
    """
    spread = np.asarray(spread, dtype=np.float64).ravel()
    if spread.size < 30:
        raise ValueError("样本不足 (至少 30 个观测)")
    lag = spread[:-1]
    lead = spread[1:]
    denom = float(lag @ lag)
    if denom <= _EPS:
        return float("inf")
    phi = float(lag @ lead) / denom
    if phi <= 0 or phi >= 1.0:
        return float("inf") if phi >= 1.0 else 0.0
    return -math.log(2.0) / math.log(phi)
