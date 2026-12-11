"""多因子质量控制 — 因子低相关性诊断（相关矩阵 + VIF 共线性检测）。

面向「评分选举入池」前的因子池质量把关：多因子模型的必要条件之一是因子间
**低相关性**（冗余因子不会贡献增量 alpha，反而放大估计误差与过拟合风险）。

1. 因子截面暴露相关矩阵：逐截面 pooled 后的 Pearson 相关，|ρ| 过高 → 因子冗余。
2. 方差膨胀因子 VIF：因子 j 对其余因子(含截距)回归的 VIF = 1/(1-R²_j)，
   VIF 高 → 该因子几乎可被其它因子线性重构，共线性严重。

零新增依赖（math/numpy）。输入均为已按截面 z-score 的 pooled 暴露矩阵，
截面标准化由调用方（API 端点）用 polars 完成，本模块保持纯 numpy 可测。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

__all__ = [
    "factor_correlation_matrix",
    "vif_from_exposures",
    "factor_quality_report",
]

# 高相关（冗余候选）阈值
_CORR_HIGH = 0.70
# VIF 共线性判定阈值
_VIF_WARN = 5.0   # 中等共线性（关注）
_VIF_HIGH = 10.0  # 严重共线性（应正交化/剔除）


def _clean(X: np.ndarray) -> np.ndarray:
    """剔除含 NaN/Inf 的样本行，返回有限值矩阵。"""
    X = np.asarray(X, dtype=np.float64)
    if X.size == 0:
        return X
    return X[np.isfinite(X).all(axis=1)]


def factor_correlation_matrix(X: np.ndarray) -> np.ndarray:
    """因子截面暴露的 Pearson 相关矩阵。

    X: (M, F) 标准化因子暴露矩阵（每列一个因子，跨截面 pooled）。
    返回 (F, F) 相关矩阵，对角线为 1。样本 < 2 时返回单位阵/NaN 由调用方处理。
    """
    X = _clean(X)
    F = X.shape[1] if X.ndim == 2 else 0
    if X.shape[0] < 2 or F == 0:
        return np.full((F, F), np.nan)
    return np.corrcoef(X, rowvar=False)


def vif_from_exposures(X: np.ndarray) -> np.ndarray:
    """方差膨胀因子 VIF = 1/(1-R²_j)。

    对每个因子 j，用其余 F-1 个因子 + 截距做最小二乘回归，R²_j 为该回归决定系数。
    VIF 越大表示因子 j 被其余因子线性重构的程度越高（共线性越严重）。
    使用 lstsq（伪逆）处理近奇异设计矩阵，完全共线时 VIF → +inf。

    返回 (F,) VIF 数组。
    """
    X = _clean(X)
    if X.ndim != 2 or X.shape[0] < 3:
        F = X.shape[1] if X.ndim == 2 else 0
        return np.full(F, np.nan)
    M, F = X.shape
    vif = np.empty(F, dtype=np.float64)
    for j in range(F):
        y = X[:, j]
        cols = [c for c in range(F) if c != j]
        Xj = np.column_stack([np.ones(M, dtype=np.float64), X[:, cols]])
        try:
            w = np.linalg.lstsq(Xj, y, rcond=None)[0]
        except np.linalg.LinAlgError:
            vif[j] = np.inf
            continue
        yhat = Xj @ w
        ss_res = float(np.sum((y - yhat) ** 2))
        ss_tot = float(np.sum((y - y.mean()) ** 2))
        if ss_tot < 1e-14:
            # 因子近乎常数（截面方差≈0），无信息量，视为极端共线
            vif[j] = np.inf
            continue
        r2 = 1.0 - ss_res / ss_tot
        if r2 >= 1.0 - 1e-12:
            vif[j] = np.inf
        else:
            vif[j] = 1.0 / (1.0 - r2)
    return vif


def _vif_verdict(v: float) -> str:
    if not np.isfinite(v):
        return "完全共线"
    if v >= _VIF_HIGH:
        return "严重共线"
    if v >= _VIF_WARN:
        return "中等共线"
    return "正常"


def factor_quality_report(
    X: np.ndarray,
    names: list[str],
    *,
    corr_high: float = _CORR_HIGH,
) -> dict[str, Any]:
    """因子池质量诊断汇总报告。

    X: (M, F) 标准化因子暴露矩阵；names: 因子名列表（长度 F）。
    返回 {
      n_samples, n_factors,
      correlation: [[...]] F×F 相关矩阵,
      high_corr_pairs: [{factor_a, factor_b, corr}, ...] |corr|>corr_high 的冗余对,
      vif: [{factor, vif, verdict}, ...],
      redundant_factors: [因子名] 高相关或严重共线的因子（供正交化/剔除建议）,
      conclusion: 文字结论,
    }
    """
    X = np.asarray(X, dtype=np.float64)
    F = X.shape[1] if X.ndim == 2 else 0
    n = int((X.shape[0] if X.ndim == 2 else 0))

    corr = factor_correlation_matrix(X)
    vif = vif_from_exposures(X)

    corr_list = (
        [[None if not np.isfinite(v) else round(float(v), 4) for v in row] for row in corr]
        if corr.size else []
    )

    high_pairs: list[dict] = []
    for i in range(F):
        for j in range(i + 1, F):
            c = corr[i, j]
            if np.isfinite(c) and abs(c) > corr_high:
                high_pairs.append({
                    "factor_a": names[i],
                    "factor_b": names[j],
                    "corr": round(float(c), 4),
                })
    high_pairs.sort(key=lambda p: -abs(p["corr"]))

    vif_rows: list[dict] = []
    redundant: list[str] = []
    for i in range(F):
        v = float(vif[i])
        verdict = _vif_verdict(v)
        vif_rows.append({
            "factor": names[i],
            "vif": round(v, 3) if np.isfinite(v) else None,
            "verdict": verdict,
        })
        if verdict in ("严重共线", "完全共线"):
            redundant.append(names[i])
    vif_rows.sort(key=lambda r: -(r["vif"] if r["vif"] is not None else float("inf")))

    # 高相关对涉及到的因子也算冗余候选（去重，保留顺序）
    for p in high_pairs:
        for k in ("factor_a", "factor_b"):
            if p[k] not in redundant:
                redundant.append(p[k])

    n_high = len(high_pairs)
    n_redundant = len(redundant)
    if n_high == 0 and n_redundant == 0:
        conclusion = f"因子池低相关：{F} 个因子间无高相关对且无严重共线，符合低相关性要求。"
    elif n_high > 0 and n_redundant == 0:
        conclusion = f"发现 {n_high} 对高相关因子，建议正交化或合并去冗余。"
    else:
        conclusion = (
            f"发现 {n_high} 对高相关、{n_redundant} 个冗余/共线因子，"
            f"建议对冗余因子做正交化或剔除后再入池。"
        )

    return {
        "n_samples": n,
        "n_factors": F,
        "correlation": corr_list,
        "high_corr_pairs": high_pairs,
        "vif": vif_rows,
        "redundant_factors": redundant,
        "conclusion": conclusion,
    }
