"""组合级风控模块 — VaR/CVaR + 回撤熔断 + 仓位/流动性约束 + 止损止盈。

纯 numpy/math 手写，零 scipy/sklearn/statsmodels 依赖。
与 monitor.py (信号级监控) 互补: 本模块聚焦「组合/持仓级」量化风控。

- VaR/CVaR: 历史模拟法 + 参数法(正态) + 期望损失(CVaR/ES)
- 回撤熔断: 净值回撤序列 + 阈值触发减仓
- 仓位约束: 单票/行业仓位上限
- 流动性约束: 持仓市值相对日均成交额占比 (冲击成本代理)
- 止损止盈: 固定止损 + 跟踪止损 + 移动止盈
"""
from __future__ import annotations

import math

import numpy as np

from app.quant.gbm import normal_ppf

__all__ = [
    "historical_var",
    "parametric_var",
    "expected_shortfall",
    "var_cvar_report",
    "drawdown_series",
    "max_drawdown",
    "drawdown_circuit_breaker",
    "position_limit_check",
    "liquidity_check",
    "trailing_stop_trigger",
    "stop_take_trigger",
]

_TRADING_DAYS = 252
_EPS = 1e-9  # 浮点比较容差 (90/100-1 = -0.0999...98 会误判 -0.1)


# ── 1. VaR / CVaR ──────────────────────────────────────────────────────────

def historical_var(returns: np.ndarray, confidence: float = 0.95) -> float:
    """历史模拟法 VaR (正数表示损失)。

    returns: 日频收益序列 (正=涨)。返回 1−confidence 分位数处损失的绝对值。
    """
    r = np.asarray(returns, dtype=np.float64).ravel()
    if r.size < 2:
        return 0.0
    q = np.quantile(r, 1.0 - confidence)
    return float(-q)


def parametric_var(returns: np.ndarray, confidence: float = 0.95) -> float:
    """参数法 VaR (正态假设), 用标准正态分位数。

    VaR = −(μ + σ·z_{1−α}), 其中 z_{1−α} = Φ⁻¹(1−α) (负值)。
    """
    r = np.asarray(returns, dtype=np.float64).ravel()
    if r.size < 2:
        return 0.0
    mu = float(np.mean(r))
    sigma = float(np.std(r, ddof=1))
    z = normal_ppf(1.0 - confidence)
    return float(-(mu + sigma * z))


def expected_shortfall(returns: np.ndarray, confidence: float = 0.95) -> float:
    """CVaR (期望损失, Expected Shortfall): 超过 VaR 阈值的左尾平均损失。

    历史法: 收益低于 1−α 分位数的部分的均值取负。
    """
    r = np.asarray(returns, dtype=np.float64).ravel()
    if r.size < 2:
        return 0.0
    q = np.quantile(r, 1.0 - confidence)
    tail = r[r <= q]
    if tail.size == 0:
        return float(-q)
    return float(-np.mean(tail))


def var_cvar_report(returns: np.ndarray, confidence: float = 0.95) -> dict:
    """组合 VaR/CVaR 风险报告 (日频 → 同时给出日频与年化口径)。"""
    r = np.asarray(returns, dtype=np.float64).ravel()
    hv = historical_var(r, confidence)
    pv = parametric_var(r, confidence)
    es = expected_shortfall(r, confidence)
    return {
        "confidence": confidence,
        "n_obs": int(r.size),
        "var_historical": round(hv, 6),
        "var_parametric": round(pv, 6),
        "cvar": round(es, 6),
        # 年化 (√T 缩放, 独立同分布近似)
        "var_historical_annual": round(hv * math.sqrt(_TRADING_DAYS), 6),
        "var_parametric_annual": round(pv * math.sqrt(_TRADING_DAYS), 6),
        "cvar_annual": round(es * math.sqrt(_TRADING_DAYS), 6),
    }


# ── 2. 回撤熔断 ────────────────────────────────────────────────────────────

def drawdown_series(nav: np.ndarray) -> np.ndarray:
    """净值回撤序列 (负值表示回撤): nav / 历史峰值 − 1。"""
    n = np.asarray(nav, dtype=np.float64).ravel()
    peak = np.maximum.accumulate(n)
    return n / peak - 1.0


def max_drawdown(nav: np.ndarray) -> float:
    """最大回撤 (负值): 净值相对历史峰值的最大跌幅。"""
    if np.asarray(nav).size == 0:
        return 0.0
    return float(np.min(drawdown_series(nav)))


def drawdown_circuit_breaker(nav: np.ndarray, threshold: float = 0.10) -> dict:
    """回撤熔断: 当前回撤超阈值触发减仓/清仓信号。

    threshold: 熔断阈值 (正数, 如 0.10 = 回撤 10%)。
    返回当前回撤、最大回撤、是否触发、建议仓位系数 (线性减仓至 0)。
    """
    dd = drawdown_series(nav)
    current_dd = float(dd[-1]) if dd.size else 0.0
    mdd = float(dd.min()) if dd.size else 0.0
    triggered = current_dd <= -threshold
    # 建议仓位: 回撤在 [0, threshold] 线性 1→0, 超过则清仓
    if not triggered:
        suggested = 1.0
    else:
        # 当前回撤越深, 减仓越多; 达到 2×threshold 时清仓
        ratio = min(-current_dd / threshold, 2.0)
        suggested = max(0.0, 1.0 - ratio / 2.0)
    return {
        "current_drawdown": round(current_dd, 6),
        "max_drawdown": round(mdd, 6),
        "threshold": threshold,
        "triggered": triggered,
        "suggested_exposure": round(suggested, 4),
    }


# ── 3. 仓位 / 流动性约束 ───────────────────────────────────────────────────

def position_limit_check(
    weights: np.ndarray,
    symbols: list[str],
    sector_map: dict[str, str] | None = None,
    max_single: float = 0.15,
    max_sector: float = 0.30,
) -> dict:
    """仓位限额检查: 单票权重与行业权重是否超限。

    weights: 各标的权重 (等长 symbols)。sector_map: symbol → 行业。
    返回超限明细 + 是否合规。
    """
    w = np.asarray(weights, dtype=np.float64).ravel()
    single_breaches: list[dict] = []
    for i, s in enumerate(symbols):
        if w[i] > max_single + 1e-9:
            single_breaches.append({"symbol": s, "weight": round(float(w[i]), 6), "limit": max_single})

    sector_breaches: list[dict] = []
    if sector_map:
        agg: dict[str, float] = {}
        for i, s in enumerate(symbols):
            sec = sector_map.get(s, "其他")
            agg[sec] = agg.get(sec, 0.0) + float(w[i])
        for sec, sw in agg.items():
            if sw > max_sector + 1e-9:
                sector_breaches.append({"sector": sec, "weight": round(sw, 6), "limit": max_sector})

    return {
        "compliant": not single_breaches and not sector_breaches,
        "max_single": max_single,
        "max_sector": max_sector,
        "single_breaches": single_breaches,
        "sector_breaches": sector_breaches,
        "n_single_breaches": len(single_breaches),
        "n_sector_breaches": len(sector_breaches),
    }


def liquidity_check(
    weights: np.ndarray,
    market_values: np.ndarray,
    avg_daily_amounts: np.ndarray,
    max_position_ratio: float = 0.20,
) -> dict:
    """流动性约束: 持仓市值相对日均成交额占比 (冲击成本代理)。

    market_values: 各标的持仓市值。avg_daily_amounts: 各标的日均成交额。
    占比 = 市值/日均成交额, 超过 max_position_ratio 视为流动性不足 (难平仓)。
    """
    mv = np.asarray(market_values, dtype=np.float64).ravel()
    amt = np.asarray(avg_daily_amounts, dtype=np.float64).ravel()
    illiquid: list[dict] = []
    for i in range(min(mv.size, amt.size)):
        if amt[i] > 1e-9:
            ratio = float(mv[i] / amt[i])
            if ratio > max_position_ratio:
                illiquid.append({"index": i, "ratio": round(ratio, 4), "limit": max_position_ratio})
    return {
        "compliant": not illiquid,
        "max_position_ratio": max_position_ratio,
        "illiquid_count": len(illiquid),
        "illiquid": illiquid,
    }


# ── 4. 止损止盈 ────────────────────────────────────────────────────────────

def trailing_stop_trigger(high_watermark: float, current_price: float, trail_pct: float) -> bool:
    """跟踪止损: 从最高价回撤超过 trail_pct 触发 (最高价>0 时)。"""
    if high_watermark <= 0 or current_price <= 0:
        return False
    return (current_price / high_watermark - 1.0) <= -trail_pct + _EPS


def stop_take_trigger(
    entry_price: float,
    current_price: float,
    high_watermark: float | None = None,
    stop_loss_pct: float = 0.08,
    take_profit_pct: float = 0.20,
    trail_pct: float = 0.08,
) -> dict:
    """个股止损止盈触发判定 (合并固定止损 + 移动止盈/跟踪止损)。

    返回 {action: hold/stop_loss/take_profit, pnl, reason}。
    - 固定止损: 亏损超 stop_loss_pct → stop_loss
    - 移动止盈: 曾浮盈超 take_profit_pct, 从高水位回撤超 trail_pct → take_profit
    - 跟踪止损: 从高水位回撤超 trail_pct (即便未达止盈线) → stop_loss
    """
    if entry_price <= 0:
        return {"action": "hold", "pnl": 0.0, "reason": "invalid entry"}
    pnl = current_price / entry_price - 1.0
    hw = high_watermark if high_watermark is not None else max(entry_price, current_price)

    if pnl <= -stop_loss_pct + _EPS:
        return {"action": "stop_loss", "pnl": round(pnl, 6), "reason": f"固定止损 {stop_loss_pct:.0%}"}

    drawdown_from_hw = current_price / hw - 1.0 if hw > 0 else 0.0
    # 移动止盈: 曾到过止盈线, 现在回吐
    if hw / entry_price - 1.0 >= take_profit_pct - _EPS and drawdown_from_hw <= -trail_pct + _EPS:
        return {"action": "take_profit", "pnl": round(pnl, 6),
                "reason": f"移动止盈 (曾盈 {take_profit_pct:.0%} 回吐 {trail_pct:.0%})"}
    # 跟踪止损 (未达止盈线但从高水位回撤超阈值)
    if drawdown_from_hw <= -trail_pct + _EPS:
        return {"action": "stop_loss", "pnl": round(pnl, 6),
                "reason": f"跟踪止损 (回撤 {trail_pct:.0%})"}

    return {"action": "hold", "pnl": round(pnl, 6), "reason": "正常持有"}
