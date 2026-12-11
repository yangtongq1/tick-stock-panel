"""几何布朗运动 (GBM) — 纯 numpy 手写, 用于路径模拟与 VaR/CVaR。

GBM 随机微分方程:
  dS_t = μ S_t dt + σ S_t dW_t
闭式解 (伊藤引理):
  S_t = S_0 · exp( (μ - σ²/2) t + σ W_t )

离散模拟 (每步 Δt, Z ~ N(0,1)):
  S_{t+Δt} = S_t · exp( (μ - σ²/2) Δt + σ √Δt Z )

口径约定: 输入日频收益, μ/σ 自动年化 (252 交易日); 模拟/风险指标可按
horizon_days 给出持有期。VaR/CVaR 提供解析式 (GBM 正态) 与蒙特卡洛两种。
"""
from __future__ import annotations

import math

import numpy as np

__all__ = [
    "fit_gbm",
    "simulate_paths",
    "var_cvar_analytic",
    "var_cvar_monte_carlo",
    "normal_ppf",
]

_TRADING_DAYS = 252
_EPS = 1e-12


def normal_ppf(p: float) -> float:
    """标准正态分位数 Φ^-1(p), 用 erfinv 实现 (零依赖)。"""
    if not (0.0 < p < 1.0):
        raise ValueError("p 必须在 (0,1) 开区间")
    return math.sqrt(2.0) * _erfinv(2.0 * p - 1.0)


def _erfinv(x: float) -> float:
    """erfinv 兼容封装 (math.erfinv 需要 Python 3.2+)。"""
    try:
        return math.erfinv(x)
    except AttributeError:  # pragma: no cover — 极旧运行时兜底
        # 近似 (Winitzki), 仅兜底
        a = 0.147
        ln1mx2 = math.log(1.0 - x * x)
        term = 2.0 / (math.pi * a) + ln1mx2 / 2.0
        return math.copysign(math.sqrt(math.sqrt(term * term - ln1mx2 / a) - term), x)


def fit_gbm(prices: np.ndarray) -> dict:
    """从日频价格序列估计 GBM 参数 (年化漂移 μ 与年化波动率 σ)。

    prices: 一维价格序列 (升序)。
    返回 {mu_daily, sigma_daily, mu, sigma, n_obs}。
    """
    prices = np.asarray(prices, dtype=np.float64).ravel()
    if prices.size < 3:
        raise ValueError("价格序列过短")
    rets = np.diff(np.log(prices))
    mu_daily = float(np.mean(rets))
    sigma_daily = float(np.std(rets, ddof=1))
    return {
        "mu_daily": mu_daily,
        "sigma_daily": sigma_daily,
        "mu": mu_daily * _TRADING_DAYS,
        "sigma": sigma_daily * math.sqrt(_TRADING_DAYS),
        "n_obs": int(rets.size),
    }


def simulate_paths(
    s0: float,
    mu_daily: float,
    sigma_daily: float,
    n_days: int,
    n_paths: int,
    *,
    seed: int | None = None,
) -> np.ndarray:
    """GBM 蒙特卡洛路径模拟, 返回 (n_paths, n_days+1) 价格矩阵 (含初始 S0)。"""
    if s0 <= 0:
        raise ValueError("s0 必须为正")
    rng = np.random.default_rng(seed)
    drift = (mu_daily - 0.5 * sigma_daily * sigma_daily)
    z = rng.standard_normal((n_paths, n_days))
    log_ret = drift + sigma_daily * z
    log_path = np.concatenate(
        [np.zeros((n_paths, 1)), np.cumsum(log_ret, axis=1)], axis=1
    )
    return s0 * np.exp(log_path)


def _log_normal_risk_quantities(
    mu_daily: float,
    sigma_daily: float,
    horizon_days: int,
) -> tuple[float, float]:
    """持有期 h 天的对数收益参数 (均值 μ_h, 波动 σ_h)。"""
    h = float(horizon_days)
    mu_h = (mu_daily - 0.5 * sigma_daily * sigma_daily) * h
    sigma_h = sigma_daily * math.sqrt(h)
    return mu_h, sigma_h


def var_cvar_analytic(
    s0: float,
    mu_daily: float,
    sigma_daily: float,
    horizon_days: int,
    confidence: float,
) -> dict:
    """GBM 解析式 VaR / CVaR (持有期 horizon_days 天, 置信度 confidence)。

    返回 {var, cvar, var_pct, cvar_pct, expected_shortfall_pct}, 损失为正数口径。
    """
    mu_h, sigma_h = _log_normal_risk_quantities(mu_daily, sigma_daily, horizon_days)
    z = normal_ppf(1.0 - confidence)
    var = s0 * (1.0 - math.exp(mu_h + sigma_h * z))
    # CVaR (期望损失超过 VaR 部分), GBM 对数正态下:
    #   CVaR = S0 · (1 - exp(μ_h + σ_h²/2) · Φ(z - σ_h) / (1-confidence))
    phi_z = 0.5 * (1.0 + math.erf((z - sigma_h) / math.sqrt(2.0)))
    cvar = s0 * (1.0 - math.exp(mu_h + 0.5 * sigma_h * sigma_h) * phi_z / (1.0 - confidence))
    return {
        "var": round(max(var, 0.0), 6),
        "cvar": round(max(cvar, 0.0), 6),
        "var_pct": round(max(var / s0, 0.0), 6),
        "cvar_pct": round(max(cvar / s0, 0.0), 6),
    }


def var_cvar_monte_carlo(
    s0: float,
    mu_daily: float,
    sigma_daily: float,
    horizon_days: int,
    confidence: float,
    *,
    n_paths: int = 20_000,
    seed: int | None = None,
) -> dict:
    """蒙特卡洛 VaR / CVaR (不依赖正态假设的精确值), 损失为正数口径。"""
    paths = simulate_paths(s0, mu_daily, sigma_daily, horizon_days, n_paths, seed=seed)
    terminal = paths[:, -1]
    losses = s0 - terminal  # 损失 (正数=亏)
    alpha = 1.0 - confidence
    var = float(np.quantile(losses, confidence))
    tail = losses[losses >= var]
    cvar = float(tail.mean()) if tail.size else var
    return {
        "var": round(max(var, 0.0), 6),
        "cvar": round(max(cvar, 0.0), 6),
        "var_pct": round(max(var / s0, 0.0), 6),
        "cvar_pct": round(max(cvar / s0, 0.0), 6),
        "n_paths": n_paths,
    }
