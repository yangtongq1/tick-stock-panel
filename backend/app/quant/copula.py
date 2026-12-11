"""Copula 尾部相关性 — 纯 numpy 手写。

Copula 把「边际分布」与「相依结构」解耦, 用于刻画资产在市场极端行情下的
共同尾部风险 (tail dependence)——这是普通线性相关 (Pearson) 捕捉不到的。

关键结论 (本模块落地):
- 高斯 copula 尾部相关系数 λ = 0 (ρ<1 时), 即高斯 copula 无法刻画极端共同
  暴跌 —— 这是 2008 危机后 Gaussian copula 被诟病的数学根源。
- t-copula 尾部相关 λ = 2·t_{ν+1}( -√((ν+1)(1-ρ)/(1+ρ)) ) > 0, 能刻画尾部依赖;
  ν 越小 (肥尾越重) 尾部相关越强。

组件:
- t_cdf          : 标准 t 分布 CDF (数值积分, 零 scipy)
- kendall_tau    : Kendall τ 秩相关
- spearman_rho   : Spearman 秩相关
- gaussian_copula_rho / t_copula_tail : copula 参数与尾部相关系数
- tail_dependence: 经验尾部依赖估计 (下尾/上尾)
- fit_copula     : 从资产收益估计 copula 参数 + 尾部相关矩阵
- *_sample       : Gaussian / t copula 采样 (蒙特卡洛尾部风险)
"""
from __future__ import annotations

import math

import numpy as np

__all__ = [
    "t_cdf",
    "kendall_tau",
    "spearman_rho",
    "gaussian_copula_rho",
    "t_copula_tail",
    "tail_dependence",
    "fit_copula",
    "gaussian_copula_sample",
    "t_copula_sample",
]

_EPS = 1e-12


def _t_pdf(x: float, df: float) -> float:
    """标准 t 分布 PDF。"""
    return (
        math.gamma((df + 1.0) / 2.0)
        / (math.sqrt(df * math.pi) * math.gamma(df / 2.0))
        * (1.0 + x * x / df) ** (-(df + 1.0) / 2.0)
    )


def t_cdf(x: float, df: float, *, n_segments: int = 4000) -> float:
    """标准 t 分布 CDF (数值积分, Simpson 规则)。

    利用对称性: cdf(x) = 0.5 ± ∫_0^{|x|} f(t) dt。df 为自由度 (>0)。
    """
    if df <= 0:
        raise ValueError("自由度 df 必须为正")
    x = float(x)
    if x == 0.0:
        return 0.5
    lo, hi = 0.0, abs(x)
    n = max(n_segments, 2)
    if n % 2 == 1:
        n += 1
    h = (hi - lo) / n
    s = _t_pdf(lo, df) + _t_pdf(hi, df)
    for i in range(1, n, 2):
        s += 4.0 * _t_pdf(lo + i * h, df)
    for i in range(2, n, 2):
        s += 2.0 * _t_pdf(lo + i * h, df)
    area = s * h / 3.0
    return 0.5 + area if x > 0 else 0.5 - area


def _rankdata(a: np.ndarray) -> np.ndarray:
    """秩 (平均秩处理 ties)。"""
    a = np.asarray(a, dtype=np.float64)
    n = a.size
    sorter = np.argsort(a, kind="mergesort")
    inv = np.empty(n, dtype=np.int64)
    inv[sorter] = np.arange(n)
    ranks = inv.astype(np.float64) + 1.0
    # tie 平均
    sorted_a = a[sorter]
    i = 0
    while i < n:
        j = i
        while j + 1 < n and sorted_a[j + 1] == sorted_a[i]:
            j += 1
        if j > i:
            mean_rank = float(np.mean(ranks[sorter[i:j + 1]]))
            ranks[sorter[i:j + 1]] = mean_rank
        i = j + 1
    return ranks


def kendall_tau(x: np.ndarray, y: np.ndarray) -> float:
    """Kendall τ 秩相关系数 (非参数, 单调相依度量)。

    τ = (concordant - discordant) / (concordant + discordant)。
    """
    x = np.asarray(x, dtype=np.float64).ravel()
    y = np.asarray(y, dtype=np.float64).ravel()
    if x.size != y.size or x.size < 2:
        raise ValueError("x/y 长度须一致且至少 2 个观测")
    dx = np.sign(x[:, None] - x[None, :])
    dy = np.sign(y[:, None] - y[None, :])
    s = (dx * dy).astype(np.int64)
    triu = np.triu(s, k=1)
    concordant = int(np.sum(triu == 1))
    discordant = int(np.sum(triu == -1))
    total = concordant + discordant
    return float((concordant - discordant) / total) if total > 0 else 0.0


def spearman_rho(x: np.ndarray, y: np.ndarray) -> float:
    """Spearman 秩相关系数 = 秩的 Pearson 相关。"""
    rx = _rankdata(x)
    ry = _rankdata(y)
    return float(np.corrcoef(rx, ry)[0, 1]) if rx.size > 1 else 0.0


def gaussian_copula_rho(tau: float) -> float:
    """从 Kendall τ 反推高斯 copula 的线性相关参数 ρ = sin(πτ/2)。"""
    return math.sin(math.pi * tau / 2.0)


def t_copula_tail(rho: float, df: float) -> dict:
    """t-copula 下尾/上尾相关系数 λ (对称)。

    λ = 2·t_{ν+1}( -√((ν+1)(1-ρ)/(1+ρ)) )。
    ρ 越接近 1、ν 越小 → 尾部相关越强。返回 {lower, upper} (相等)。
    """
    if df <= 0:
        raise ValueError("df 必须为正")
    if not (-1.0 < rho < 1.0):
        raise ValueError("ρ 必须在 (-1, 1) 开区间")
    arg = -math.sqrt((df + 1.0) * (1.0 - rho) / (1.0 + rho))
    lam = 2.0 * t_cdf(arg, df + 1.0)
    return {"lower": float(lam), "upper": float(lam)}


def tail_dependence(x: np.ndarray, y: np.ndarray, *, u: float = 0.05) -> dict:
    """经验尾部依赖估计 (下尾 + 上尾)。

    下尾 λ̂_L(u) = P(Y ≤ y_u | X ≤ x_u) ≈ (1/(n·u)) Σ 1{X_i≤x_u, Y_i≤y_u}
    上尾 λ̂_U(u) = P(Y > y_{1-u} | X > x_{1-u})
    u 为尾部分位数 (默认 0.05 = 5% 尾部)。
    """
    x = np.asarray(x, dtype=np.float64).ravel()
    y = np.asarray(y, dtype=np.float64).ravel()
    if x.size != y.size or x.size < 20:
        raise ValueError("x/y 长度须一致且至少 20 个观测")
    n = x.size
    x_lo = float(np.quantile(x, u))
    y_lo = float(np.quantile(y, u))
    x_hi = float(np.quantile(x, 1.0 - u))
    y_hi = float(np.quantile(y, 1.0 - u))
    lower = float(np.mean((x <= x_lo) & (y <= y_lo)) / u)
    upper = float(np.mean((x >= x_hi) & (y >= y_hi)) / u)
    return {"lower": lower, "upper": upper, "u": u}


def fit_copula(
    returns: np.ndarray,
    *,
    df: float = 5.0,
    tail_u: float = 0.05,
) -> dict:
    """从资产收益矩阵估计 copula 参数 + 尾部相关矩阵。

    returns: (T, p) 收益矩阵 (行=时间, 列=资产)。
    返回 {
      corr: (p,p) 线性相关矩阵,
      kendall: (p,p) Kendall τ 矩阵,
      tail_lower: (p,p) t-copula 下尾相关矩阵,
      tail_upper: (p,p) 上尾相关矩阵,
      df: t-copula 自由度,
    }
    """
    returns = np.asarray(returns, dtype=np.float64)
    if returns.ndim != 2 or returns.shape[0] < 20:
        raise ValueError("returns 必须二维且至少 20 个观测")
    t_, p = returns.shape
    corr = np.corrcoef(returns.T)
    kendall = np.zeros((p, p))
    tail_lower = np.zeros((p, p))
    tail_upper = np.zeros((p, p))
    for i in range(p):
        for j in range(p):
            if i == j:
                kendall[i, j] = 1.0
                tail_lower[i, j] = 1.0
                tail_upper[i, j] = 1.0
                continue
            tau = kendall_tau(returns[:, i], returns[:, j])
            rho = gaussian_copula_rho(tau)
            kendall[i, j] = tau
            lam = t_copula_tail(rho, df)
            tail_lower[i, j] = lam["lower"]
            tail_upper[i, j] = lam["upper"]
    return {
        "corr": corr,
        "kendall": kendall,
        "tail_lower": tail_lower,
        "tail_upper": tail_upper,
        "df": float(df),
    }


def gaussian_copula_sample(
    corr: np.ndarray,
    n: int,
    *,
    seed: int | None = None,
) -> np.ndarray:
    """高斯 copula 采样 → (n, p) 的 [0,1]^p 均匀样本。

    z ~ N(0, corr), u = Φ(z) (逐元)。用于蒙特卡洛相依结构模拟。
    """
    corr = np.asarray(corr, dtype=np.float64)
    p = corr.shape[0]
    rng = np.random.default_rng(seed)
    z = rng.multivariate_normal(np.zeros(p), corr, size=n)
    return 0.5 * (1.0 + np.vectorize(math.erf)(z / math.sqrt(2.0)))


def t_copula_sample(
    corr: np.ndarray,
    df: float,
    n: int,
    *,
    seed: int | None = None,
) -> np.ndarray:
    """t-copula 采样 → (n, p) 的 [0,1]^p 均匀样本。

    X = z / √(w/ν), z ~ N(0, corr), w ~ χ²_ν; u = t_ν(X) (逐元)。
    """
    corr = np.asarray(corr, dtype=np.float64)
    p = corr.shape[0]
    if df <= 0:
        raise ValueError("df 必须为正")
    rng = np.random.default_rng(seed)
    z = rng.multivariate_normal(np.zeros(p), corr, size=n)
    w = rng.chisquare(df, size=n).reshape(-1, 1)
    x = z / np.sqrt(w / df)
    # 逐元 t_ν CDF (向量化 t_cdf)
    t_cdf_vec = np.vectorize(t_cdf)
    return t_cdf_vec(x, df)
