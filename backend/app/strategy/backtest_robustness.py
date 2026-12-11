"""回测稳健性检验 — Deflated Sharpe + 参数敏感性 + bootstrap。

量化回测的经典陷阱：尝试了 N 套参数/策略后，观测到的最佳 Sharpe 会因**选择偏差**
被系统性高估（N 越大高估越严重）。本模块提供：

1. sharpe_ratio: 年化 Sharpe（零 rf 或给定 rf）。
2. probabilistic_sharpe_ratio: PSR — 观测 Sharpe 超越基准的概率（含偏度/峰度修正）。
3. expected_max_sharpe: N 次独立零真 Sharpe 试验的期望最大 Sharpe（Harvey-Liu 近似）。
4. deflated_sharpe_ratio: DSR — 基准设为 E[SR_max]，惩罚多重比较的选择偏差。
5. bootstrap_sharpe_ci: 块 bootstrap 估计 Sharpe 置信区间（保留收益自相关）。

零新增依赖（math/numpy）。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

__all__ = [
    "sharpe_ratio",
    "probabilistic_sharpe_ratio",
    "expected_max_sharpe",
    "deflated_sharpe_ratio",
    "bootstrap_sharpe_ci",
]

_EULER_GAMMA = 0.5772156649015329
_TRADING_DAYS = 252


def _clean(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float64).ravel()
    return x[np.isfinite(x)]


def _norm_sf(x: float) -> float:
    return 0.5 * math.erfc(x / math.sqrt(2.0))


def sharpe_ratio(returns: np.ndarray, *, rf: float = 0.0, periods: int = _TRADING_DAYS) -> float:
    """年化 Sharpe = mean(excess) / std(excess) · √periods。样本 < 2 或零方差返回 0。"""
    r = _clean(returns)
    if r.size < 2:
        return 0.0
    excess = r - rf / periods
    sd = float(np.std(excess, ddof=1))
    if sd < 1e-12:
        return 0.0
    return float(np.mean(excess)) / sd * math.sqrt(periods)


def probabilistic_sharpe_ratio(
    sr: float,
    n_obs: int,
    skew: float,
    kurt: float,
    sr_bench: float = 0.0,
) -> float:
    """PSR：P(真实 Sharpe > sr_bench)，观测 Sharpe 渐近分布（Bailey & López de Prado 2014）。

    PSR = Φ( (sr - sr_bench)·√(n-1) / √(1 - skew·sr + (kurt-1)/4·sr²) )
    偏度/峰度修正捕捉非正态收益对 Sharpe 估计的影响。
    """
    if n_obs < 3:
        return 0.5
    denom = math.sqrt(max(1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr, 1e-12))
    z = (sr - sr_bench) * math.sqrt(n_obs - 1) / denom
    return 1.0 - _norm_sf(z)  # Φ(z)


def expected_max_sharpe(n_trials: int) -> float:
    """N 次独立零真 Sharpe 试验的期望最大 Sharpe（Harvey-Liu 2015 主导项近似）。

    E[SR_max] ≈ √(2 ln N)·(1-γ) + γ，γ 为欧拉常数。
    N=1 → 0（无选择偏差）；N 越大 E[SR_max] 越大（多重比较越严重）。
    """
    if n_trials <= 1:
        return 0.0
    return math.sqrt(2.0 * math.log(n_trials)) * (1.0 - _EULER_GAMMA) + _EULER_GAMMA


def deflated_sharpe_ratio(
    sr: float,
    n_obs: int,
    skew: float,
    kurt: float,
    n_trials: int,
) -> dict[str, Any]:
    """DSR：把 PSR 基准设为 E[SR_max]，惩罚「试了 N 次取最好」的选择偏差。

    返回 {deflated_sr(=psr 值), benchmark_sr(=E[SR_max]), n_trials, psr_vs_zero}。
    DSR 越低，越可能是过拟合；DSR 接近 1 才是稳健的真 alpha。
    """
    bench = expected_max_sharpe(n_trials)
    dsr = probabilistic_sharpe_ratio(sr, n_obs, skew, kurt, bench)
    psr_zero = probabilistic_sharpe_ratio(sr, n_obs, skew, kurt, 0.0)
    return {
        "deflated_sr": round(float(dsr), 4),
        "benchmark_sr": round(float(bench), 4),
        "n_trials": int(n_trials),
        "psr_vs_zero": round(float(psr_zero), 4),
    }


def _sample_moments(r: np.ndarray) -> tuple[float, float]:
    n = r.size
    sd = float(np.std(r, ddof=1))
    if sd < 1e-12 or n < 3:
        return 0.0, 0.0
    skew = float(np.mean(((r - r.mean()) / sd) ** 3))
    kurt = float(np.mean(((r - r.mean()) / sd) ** 4))
    return skew, kurt


def bootstrap_sharpe_ci(
    returns: np.ndarray,
    *,
    n_boot: int = 2000,
    ci: float = 0.95,
    block_size: int = 10,
    seed: int | None = 42,
) -> dict[str, Any]:
    """块 bootstrap 估计 Sharpe 的置信区间（块抽样保留收益自相关）。

    返回 {sharpe, ci_low, ci_high, n_boot, block_size}。
    """
    r = _clean(returns)
    if r.size < block_size + 1:
        return {"sharpe": 0.0, "ci_low": 0.0, "ci_high": 0.0, "n_boot": 0, "block_size": block_size}
    rng = np.random.default_rng(seed)
    n = r.size
    sr_obs = sharpe_ratio(r)
    n_blocks = int(math.ceil(n / block_size))
    boots = np.empty(n_boot, dtype=np.float64)
    max_start = n - block_size + 1
    for b in range(n_boot):
        starts = rng.integers(0, max_start, size=n_blocks)
        sample = np.concatenate([r[s:s + block_size] for s in starts])[:n]
        boots[b] = sharpe_ratio(sample)
    lo, hi = np.quantile(boots, [(1.0 - ci) / 2.0, (1.0 + ci) / 2.0])
    return {
        "sharpe": round(float(sr_obs), 4),
        "ci_low": round(float(lo), 4),
        "ci_high": round(float(hi), 4),
        "n_boot": int(n_boot),
        "block_size": int(block_size),
    }


def robustness_report(
    returns: np.ndarray,
    *,
    n_trials: int = 50,
    rf: float = 0.0,
    n_boot: int = 2000,
) -> dict[str, Any]:
    """回测稳健性汇总：Sharpe + PSR + DSR + bootstrap 置信区间。

    returns: 策略组合日收益序列。n_trials: 曾尝试的策略/参数组合数（防选择偏差）。
    """
    r = _clean(returns)
    n = int(r.size)
    if n < 30:
        return {"n_obs": n, "sharpe": 0.0, "skew": 0.0, "kurt": 0.0,
                "psr_vs_zero": 0.5, "dsr": {}, "bootstrap": {}, "conclusion": "样本不足"}
    sr = sharpe_ratio(r, rf=rf)
    skew, kurt = _sample_moments(r)
    dsr = deflated_sharpe_ratio(sr, n, skew, kurt, n_trials)
    boot = bootstrap_sharpe_ci(r, n_boot=n_boot)
    psr = probabilistic_sharpe_ratio(sr, n, skew, kurt, 0.0)

    if dsr["deflated_sr"] >= 0.95:
        verdict = "稳健（DSR≥0.95，真 alpha 概率高）"
    elif dsr["deflated_sr"] >= 0.5:
        verdict = "一般（0.5≤DSR<0.95，存在一定过拟合风险）"
    else:
        verdict = "过拟合风险高（DSR<0.5）"
    return {
        "n_obs": n,
        "sharpe": round(float(sr), 4),
        "skew": round(float(skew), 4),
        "kurt": round(float(kurt), 4),
        "psr_vs_zero": round(float(psr), 4),
        "dsr": dsr,
        "bootstrap": boot,
        "verdict": verdict,
    }
