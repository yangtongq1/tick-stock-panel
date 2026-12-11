"""对冲产品 — IC/IM 股指期货对冲 + BSM 期权尾部保护 + Copula 尾部相关性。

面向已构建的多头组合 (portfolio_returns) 提供三类对冲工具:

1. 股指期货对冲 (IC/IM): 最小方差对冲比率 h* = Cov(r_p, r_m) / Var(r_m),
   做空 h* 份指数对冲组合的市场 beta, 净收益 = r_p - h*·r_m - 贴水日成本。
   - 中证500(000905.SH) → IC, 中证1000(000852.SH) → IM
   - 贴水 (基差) 按年化摊销到日成本, 代表展期摩擦。

2. 期权尾部保护 (protective put): 用 BSM 为组合定价 OTM 看跌期权,
   买 put 锁定下行, 最大损失 = S0 - K + 期权费。多档行权价 (90%/95%/100%)
   给出保护成本、盈亏平衡点、希腊字母, 并用 GBM 模拟对比保护前后的 VaR/CVaR。

3. Copula 尾部相关性: 组合 vs 指数的 Kendall τ + t-copula 尾部相关系数 λ,
   度量「市场极端暴跌时组合是否同步暴跌」——线性相关 (Pearson) 捕捉不到的部分。

零新增依赖 (math/numpy/polars)。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

__all__ = [
    "min_variance_hedge_ratio",
    "hedge_with_index",
    "protective_put_quote",
    "tail_protection_report",
    "tail_dependence_report",
]

_TRADING_DAYS = 252


def min_variance_hedge_ratio(
    portfolio_returns: np.ndarray,
    index_returns: np.ndarray,
) -> float:
    """最小方差对冲比率 h* = Cov(r_p, r_m) / Var(r_m)。

    返回做空 h* 份指数合约对 1 单位组合的 beta 对冲数量。样本不足返回 0。
    """
    rp = np.asarray(portfolio_returns, dtype=np.float64).ravel()
    rm = np.asarray(index_returns, dtype=np.float64).ravel()
    n = min(rp.size, rm.size)
    if n < 20:
        return 0.0
    rp, rm = rp[:n], rm[:n]
    var_m = float(np.var(rm, ddof=1))
    if var_m < 1e-14:
        return 0.0
    cov = float(np.cov(rp, rm, ddof=1)[0, 1])
    return cov / var_m


def hedge_with_index(
    nav_series: list[dict],
    index_nav: list[dict],
    *,
    discount_annual: float = 0.0,
    hedge_ratio: float | None = None,
) -> dict[str, Any]:
    """股指期货对冲合成净值: 对冲后日收益 = r_p - h*·r_m - 贴水日成本。

    nav_series / index_nav: [{date, value}] 归一净值序列。
    hedge_ratio: 显式指定对冲比率; None 时用最小方差对冲比率 h* 估计。
    discount_annual: 年化贴水率 (IC≈0.10, IM≈0.12), 按日摊销。
    返回 {label, nav, metrics, hedge_ratio}。
    """
    if not nav_series or len(nav_series) < 2 or not index_nav or len(index_nav) < 2:
        return {"label": "", "nav": [], "metrics": {}, "hedge_ratio": 0.0}
    nv = np.array([x["value"] for x in nav_series], dtype=float)
    iv = np.array([x["value"] for x in index_nav], dtype=float)
    n = min(len(nv), len(iv))
    nv, iv = nv[:n], iv[:n]
    dates = [x["date"] for x in nav_series[:n]]

    rp = np.diff(nv) / nv[:-1]
    rm = np.diff(iv) / iv[:-1]
    h = hedge_ratio if hedge_ratio is not None else min_variance_hedge_ratio(rp, rm)

    daily_cost = discount_annual / _TRADING_DAYS if discount_annual else 0.0
    hr = rp - h * rm - daily_cost
    hnav = np.concatenate([[1.0], np.cumprod(1.0 + hr)])

    nav = [{"date": d, "value": round(float(v), 6)} for d, v in zip(dates, hnav)]
    metrics: dict[str, Any] = {
        "days": int(len(hr)),
        "hedge_ratio": round(float(h), 4),
        "discount_annual": round(float(discount_annual), 4),
    }
    metrics["total_return"] = round(float(hnav[-1] - 1.0), 4)
    metrics["annual_return"] = round(float(hnav[-1] ** (_TRADING_DAYS / max(len(hr), 1)) - 1.0), 4)
    mu = float(np.mean(hr))
    sd = float(np.std(hr, ddof=1))
    metrics["sharpe"] = round(float(mu / sd * math.sqrt(_TRADING_DAYS)), 4) if sd > 1e-12 else 0.0
    metrics["volatility"] = round(float(sd * math.sqrt(_TRADING_DAYS)), 4)
    metrics["win_rate"] = round(float((hr > 0).mean()), 4)
    peak = np.maximum.accumulate(hnav)
    metrics["max_drawdown"] = round(float(((hnav - peak) / peak).min()), 4)
    return {"label": "", "nav": nav, "metrics": metrics, "hedge_ratio": round(float(h), 4)}


def protective_put_quote(
    spot: float,
    *,
    sigma: float,
    r: float = 0.02,
    horizon_days: int = 30,
    moneyness: float = 0.95,
) -> dict[str, Any]:
    """BSM 保护性看跌期权报价 (单档行权价)。

    spot: 组合当前净值 (或 1.0), sigma: 组合年化波动率,
    horizon_days: 保护期限 (交易日), moneyness: 行权价/现价 (OTM put, 0.95=95% 保护)。

    返回 {strike, moneyness, t, put_price, cost_pct, break_even, greeks}。
    - put_price: 每 1 单位现价的期权费 (小数)
    - cost_pct: 期权费占现价百分比
    - break_even: 到期组合盈亏平衡点 (现价 - 期权费, 即保护成本)
    """
    from app.quant.bsm import bsm_price, bsm_greeks

    t = horizon_days / _TRADING_DAYS
    strike = spot * moneyness
    put = bsm_price(spot, strike, t, r, sigma, "put")
    greeks = bsm_greeks(spot, strike, t, r, sigma, "put")
    return {
        "strike": round(float(strike), 6),
        "moneyness": round(float(moneyness), 4),
        "t": round(float(t), 4),
        "horizon_days": int(horizon_days),
        "put_price": round(float(put), 6),
        "cost_pct": round(float(put / spot), 6),
        "break_even": round(float(spot - put), 6),
        "greeks": {k: round(float(v), 6) for k, v in greeks.items()},
    }


def _gbm_var_cvar(
    s0: float,
    mu_daily: float,
    sigma_daily: float,
    horizon_days: int,
    confidence: float,
    *,
    n_paths: int = 50_000,
    seed: int | None = 42,
) -> dict:
    """GBM 蒙特卡洛 VaR/CVaR (损失为正数口径), 返回 {var_pct, cvar_pct}。"""
    from app.quant.gbm import simulate_paths

    paths = simulate_paths(s0, mu_daily, sigma_daily, horizon_days, n_paths, seed=seed)
    terminal = paths[:, -1]
    losses = s0 - terminal
    var = float(np.quantile(losses, confidence))
    tail = losses[losses >= var]
    cvar = float(tail.mean()) if tail.size else var
    return {"var_pct": round(max(var / s0, 0.0), 6), "cvar_pct": round(max(cvar / s0, 0.0), 6)}


def tail_protection_report(
    portfolio_returns: np.ndarray,
    *,
    spot: float = 1.0,
    r: float = 0.02,
    horizon_days: int = 30,
    confidence: float = 0.95,
    moneyness_levels: tuple[float, ...] = (1.00, 0.97, 0.95, 0.90),
) -> dict[str, Any]:
    """期权尾部保护报告: 多档 OTM put 报价 + 保护前后 VaR/CVaR 对比。

    portfolio_returns: 组合日收益序列 (估计 μ/σ)。
    返回 {
      spot, sigma_annual, mu_daily, sigma_daily,
      quotes: [{moneyness, put_price, cost_pct, break_even, greeks}, ...],
      var_cvar_before: {var_pct, cvar_pct},
      protected: [{moneyness, max_loss_pct, var_after, cvar_after}, ...],
    }
    """
    rp = np.asarray(portfolio_returns, dtype=np.float64).ravel()
    rp = rp[~np.isnan(rp)]
    if rp.size < 20:
        return {"spot": spot, "sigma_annual": 0.0, "quotes": [], "var_cvar_before": {}, "protected": []}
    mu_daily = float(np.mean(rp))
    sigma_daily = float(np.std(rp, ddof=1))
    sigma_annual = float(sigma_daily * math.sqrt(_TRADING_DAYS))

    before = _gbm_var_cvar(spot, mu_daily, sigma_daily, horizon_days, confidence)

    quotes: list[dict] = []
    protected: list[dict] = []
    for m in moneyness_levels:
        q = protective_put_quote(spot, sigma=sigma_annual, r=r, horizon_days=horizon_days, moneyness=m)
        quotes.append(q)
        # 保护后最大损失 = 现价 - 行权价 + 期权费 (到期标的大跌时被 put 锁死)
        max_loss = spot - q["strike"] + q["put_price"]
        max_loss_pct = max_loss / spot
        # 保护后 VaR/CVaR: 损失被截断在 max_loss (GBM 模拟再截断)
        after = _gbm_var_cvar(spot, mu_daily, sigma_daily, horizon_days, confidence)
        var_after = min(after["var_pct"], max_loss_pct)
        cvar_after = min(after["cvar_pct"], max_loss_pct)
        protected.append({
            "moneyness": round(float(m), 4),
            "put_price": q["put_price"],
            "cost_pct": q["cost_pct"],
            "max_loss_pct": round(float(max_loss_pct), 6),
            "var_before": before["var_pct"],
            "var_after": round(float(var_after), 6),
            "cvar_before": before["cvar_pct"],
            "cvar_after": round(float(cvar_after), 6),
        })

    return {
        "spot": round(float(spot), 6),
        "sigma_annual": round(sigma_annual, 4),
        "mu_daily": round(mu_daily, 6),
        "sigma_daily": round(sigma_daily, 6),
        "horizon_days": int(horizon_days),
        "confidence": confidence,
        "quotes": quotes,
        "var_cvar_before": before,
        "protected": protected,
    }


def tail_dependence_report(
    portfolio_returns: np.ndarray,
    index_returns: np.ndarray,
    *,
    df: float = 5.0,
    tail_u: float = 0.05,
) -> dict[str, Any]:
    """组合 vs 指数的尾部相关性报告 (Copula)。

    返回 {pearson, kendall, spearman, t_copula_tail_lower, tail_upper, df, tail_u}。
    t-copula 尾部相关 λ 度量「市场极端暴跌时组合同步暴跌」的程度 (λ=0 表示
    极端行情下完全独立, 高斯 copula 无法刻画, t-copula 能刻画)。
    """
    from app.quant.copula import kendall_tau, spearman_rho, gaussian_copula_rho, t_copula_tail, tail_dependence

    rp = np.asarray(portfolio_returns, dtype=np.float64).ravel()
    rm = np.asarray(index_returns, dtype=np.float64).ravel()
    n = min(rp.size, rm.size)
    if n < 20:
        return {"pearson": 0.0, "kendall": 0.0, "spearman": 0.0,
                "tail_lower": 0.0, "tail_upper": 0.0, "df": df, "tail_u": tail_u}
    rp, rm = rp[:n], rm[:n]

    pearson = float(np.corrcoef(rp, rm)[0, 1]) if n > 1 else 0.0
    tau = kendall_tau(rp, rm)
    rho_s = spearman_rho(rp, rm)
    rho = gaussian_copula_rho(tau)
    # ρ=sin(πτ/2) 在完全相关 (τ=1) 时精确等于 1, 而 t_copula_tail 要求开区间;
    # 数学上 ρ→1 时尾部相关 λ→1, 故夹到开区间内边界 (1-eps) 逼近真实值。
    rho_clip = float(np.clip(rho, -0.99999, 0.99999))
    lam = t_copula_tail(rho_clip, df)
    emp = tail_dependence(rp, rm, u=tail_u)

    return {
        "pearson": round(float(pearson), 4),
        "kendall": round(float(tau), 4),
        "spearman": round(float(rho_s), 4),
        "t_copula_rho": round(float(rho), 4),
        "tail_lower": round(float(lam["lower"]), 4),
        "tail_upper": round(float(lam["upper"]), 4),
        "empirical_tail_lower": round(float(emp["lower"]), 4),
        "empirical_tail_upper": round(float(emp["upper"]), 4),
        "df": float(df),
        "tail_u": float(tail_u),
    }
