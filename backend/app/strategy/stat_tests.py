"""统计检验工具 — 因子 IC 显著性检验 + 多重检验校正（防因子挖掘过拟合）。

零新增依赖（math/numpy）。正态 CDF 用 math.erfc 手写（不引 scipy）。

1. ic_t_test: 因子 IC 序列的 t 检验（t = IR·√n），双边 p 值（正态近似）。
2. holm_correction: Holm-Bonferroni 逐步校正（控制族错误率 FWER）。
3. benjamini_hochberg: BH 校正（控制假发现率 FDR）。

背景：同时检验 K 个因子时，单个 p<0.05 会因多重比较膨胀假阳性——
K 个独立纯噪声因子中期望有 5%·K 个"碰巧显著"。多重检验校正用于甄别
「真信号」与「靠试出来的过拟合因子」。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

__all__ = [
    "norm_sf",
    "ic_t_test",
    "holm_correction",
    "benjamini_hochberg",
]


def norm_sf(x: float) -> float:
    """标准正态生存函数 P(Z > x) = 1 - Φ(x)。"""
    return 0.5 * math.erfc(x / math.sqrt(2.0))


def ic_t_test(ic_series: np.ndarray) -> dict[str, Any]:
    """因子 IC 序列的 t 检验。

    t = IC_mean / (IC_std / √n) = IR·√n，n 为有效样本数。
    双边 p 值用标准正态近似（样本量大时等价 t 分布）。
    返回 {t_stat, p_value, n}；样本 < 3 或零方差时返回 None 哨兵。
    """
    ic = np.asarray(ic_series, dtype=np.float64).ravel()
    ic = ic[np.isfinite(ic)]
    n = int(ic.size)
    if n < 3:
        return {"t_stat": None, "p_value": None, "n": n}
    mean = float(np.mean(ic))
    std = float(np.std(ic, ddof=1))
    if std < 1e-12:
        # 零方差：IC 恒为常数，无方向性证据
        return {"t_stat": 0.0, "p_value": 1.0, "n": n}
    t = mean / std * math.sqrt(n)
    p = 2.0 * norm_sf(abs(t))
    return {"t_stat": float(t), "p_value": float(p), "n": n}


def holm_correction(p_values: np.ndarray) -> np.ndarray:
    """Holm-Bonferroni 逐步校正（控制 FWER，比 Bonferroni 更强）。

    p 从小到大排序后，p_(k) 乘 (m - k)（k 为 0 基排序位置），再强制单调递增。
    返回与原输入顺序一致的校正后 p 值。
    """
    p = np.asarray(p_values, dtype=np.float64).ravel()
    m = p.size
    if m == 0:
        return p
    order = np.argsort(p)
    adj = np.empty(m, dtype=np.float64)
    prev = 0.0
    for r, idx in enumerate(order):
        raw = min(1.0, p[idx] * (m - r))
        val = max(prev, raw)  # 单调性：后面的校正值不小于前面
        adj[idx] = val
        prev = val
    return adj


def benjamini_hochberg(p_values: np.ndarray) -> np.ndarray:
    """Benjamini-Hochberg 校正（控制假发现率 FDR）。

    p 从大到小排序后，q_(k) = min(1, p_(k)·m/k)（k 为 1 基从大到小位置），
    再强制单调递减。返回与原输入顺序一致的 q 值。
    """
    p = np.asarray(p_values, dtype=np.float64).ravel()
    m = p.size
    if m == 0:
        return p
    order = np.argsort(p)[::-1]  # 从大到小
    adj = np.empty(m, dtype=np.float64)
    prev = 1.0
    for k, idx in enumerate(order):
        rank = m - k  # 1 基，从大到小的位置
        raw = min(1.0, p[idx] * m / rank)
        val = min(prev, raw)  # 单调性：前面的校正值不大于后面
        adj[idx] = val
        prev = val
    return adj
