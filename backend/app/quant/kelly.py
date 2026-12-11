"""凯利准则 (Kelly Criterion) — 纯 numpy 手写, 用于仓位大小。

两种口径:
1. 单资产 (二项/离散): f* = p - (1-p)/b, 其中 p 为胜率, b = 平均盈利/平均亏损
   (赔率)。中高频信号从历史交易的胜率/盈亏比直接算下单仓位。
2. 多资产 (连续/对数增长最优): f* = Σ^-1 (μ - rf), 最大化对数财富增长率。
   用于中低频组合的杠杆方向与相对仓位。

工程口径 (关键): full Kelly 波动极大、回撤惊人, 且 μ/Σ 的估计误差会把 f* 推向
过度杠杆。实务一律用 fractional Kelly (1/4 或 1/2), 并对总杠杆设上限。本模块
只给「方向 + 相对比例」, 杠杆钳制与现金缓冲由 portfolio 编排层完成。
"""
from __future__ import annotations

import numpy as np

from app.quant.covariance import _EPS, nearest_psd

__all__ = [
    "kelly_fraction_single",
    "kelly_weights",
    "scale_fractional",
    "gross_leverage",
]


def kelly_fraction_single(
    win_prob: float,
    avg_win: float,
    avg_loss: float,
    *,
    fraction: float = 0.5,
) -> float:
    """单资产 fractional Kelly 仓位比例 f。

    win_prob: 胜率 p ∈ (0,1)
    avg_win : 平均盈利 (正数)
    avg_loss: 平均亏损 (正数, 取绝对值)
    b = avg_win / avg_loss 为赔率; f* = p - (1-p)/b。
    fraction: fractional Kelly 系数 (默认 0.5 = 半凯利)。
    返回 (0, fraction) 之间的仓位比例 (可能为 0 = 不下注)。
    """
    if not (0.0 < win_prob < 1.0):
        raise ValueError("win_prob 必须在 (0,1) 开区间")
    if avg_win <= 0 or avg_loss <= 0:
        raise ValueError("avg_win / avg_loss 必须为正")
    b = avg_win / avg_loss
    f_star = win_prob - (1.0 - win_prob) / b
    f = fraction * f_star
    return float(max(min(f, 1.0), 0.0))


def kelly_weights(mean_ret: np.ndarray, cov: np.ndarray, rf: float = 0.0) -> np.ndarray:
    """多资产 Kelly 权重 f* = Σ^-1 (μ - rf) (对数增长最优, 未约束)。"""
    mean_ret = np.asarray(mean_ret, dtype=np.float64)
    cov = np.asarray(cov, dtype=np.float64)
    p = cov.shape[0]
    if mean_ret.shape != (p,):
        raise ValueError(f"mean_ret 长度 {mean_ret.shape} 与 cov 维度 {p} 不匹配")
    return np.linalg.inv(nearest_psd(cov)) @ (mean_ret - rf)


def gross_leverage(weights: np.ndarray) -> float:
    """总杠杆 = Σ|w| (长仓组合即 Σw, 即仓位相对净资产的倍数)。"""
    weights = np.asarray(weights, dtype=np.float64)
    return float(np.abs(weights).sum())


def scale_fractional(
    weights: np.ndarray,
    *,
    fraction: float = 0.5,
    max_leverage: float = 1.0,
) -> np.ndarray:
    """把 Kelly 权重 fractional 化并钳制总杠杆, 其余留现金。

    - 先按 fraction 缩放 (fractional Kelly): 目标杠杆 = fraction · Σ|f*|
    - 再钳到 max_leverage (默认 1.0 = 不满仓上杠杆)
    返回缩放后的权重 (Σ|w| ≤ max_leverage); 现金比例 = 1 - Σw。
    """
    weights = np.asarray(weights, dtype=np.float64)
    if fraction <= 0:
        raise ValueError("fraction 必须为正")
    lev = gross_leverage(weights)
    if lev <= _EPS:
        return np.zeros_like(weights)
    target = min(fraction * lev, max_leverage)
    scale = target / lev
    return weights * scale
