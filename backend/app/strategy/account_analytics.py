"""真实模拟账户分析模块 — 绩效归因输入 + 下单前风控门槛。

纯函数、零 FastAPI 依赖。输入来自 paper 公开接口（fills / positions / nav / orders）
与行情读取（read_daily_bar / 日 K parquet）。与既有纯函数协作：

- performance_attribution.py 的 brinson_attribution / factor_attribution / turnover_cost
- portfolio_risk.py 的 drawdown_circuit_breaker / position_limit_check / liquidity_check
  / stop_take_trigger / var_cvar_report

设计定位：把「量化投研排名」与「模拟盘」从「最新截面 top_k 等权的理论口径」切换到
「真实成交 / 真实持仓 / 真实费用 / 真实净值」口径。成本与换手来自台账，收益来自定版
净值序列，仓位与止损来自真实持仓与实时价格。
"""
from __future__ import annotations

import math

import numpy as np

from app.strategy import paper
from app.strategy.performance_attribution import (
    brinson_attribution,
    turnover_cost,
)
from app.strategy.portfolio_risk import (
    drawdown_circuit_breaker,
    liquidity_check,
    position_limit_check,
    stop_take_trigger,
    var_cvar_report,
)

__all__ = [
    "fills_summary",
    "nav_report",
    "holding_weights",
    "holding_returns",
    "account_attribution_inputs",
    "account_risk_gate",
    "realized_cost_attribution",
]

_TRADING_DAYS = 252


# ── 1. 真实成本与换手（台账口径）──────────────────────────────────────────
def fills_summary(data_dir, account: str = paper.DEFAULT_ACCOUNT_ID) -> dict:
    """由真实成交台账汇总：成交笔数、买卖成交额、费用拆解与单边换手率。

    费用口径：
      - commission / stamp_tax / slippage 为「理论值」— 按账户费率重算；
      - total_fee 为台账真实扣费合计 (fills[].fee 逐笔求和，含佣金最低 5 元与印花税)；
      - actual_slippage 为真实滑点成本 — 由已成交订单的 |fill_price − ref_price| × qty 推得。
    """
    fills = [f for f in paper.load_fills(data_dir, account) if f.get("kind", "fill") == "fill"]
    acc = paper.get_account(data_dir, account)
    commission_pct = float(acc.get("commission_pct", paper.DEFAULT_COMMISSION_PCT)) if acc else paper.DEFAULT_COMMISSION_PCT
    stamp_tax_pct = float(acc.get("stamp_tax_pct", paper.DEFAULT_STAMP_TAX_PCT)) if acc else paper.DEFAULT_STAMP_TAX_PCT
    slippage_bps = float(acc.get("slippage_bps", paper.DEFAULT_SLIPPAGE_BPS)) if acc else paper.DEFAULT_SLIPPAGE_BPS

    buys = [f for f in fills if f["side"] == "buy"]
    sells = [f for f in fills if f["side"] == "sell"]
    buy_notional = sum(float(f["qty"]) * float(f["price"]) for f in buys)
    sell_notional = sum(float(f["qty"]) * float(f["price"]) for f in sells)
    total_fee = sum(float(f.get("fee", 0.0)) for f in fills)

    commission = 0.0
    stamp_tax = 0.0
    for f in fills:
        notional = float(f["qty"]) * float(f["price"])
        commission += max(notional * commission_pct, paper.MIN_COMMISSION)
        if f["side"] == "sell":
            stamp_tax += notional * stamp_tax_pct
    slippage = (buy_notional + sell_notional) * slippage_bps / 1e4

    # 真实滑点：已成交订单 ref_price → fill_price 的偏差
    orders = {o["id"]: o for o in paper.load_orders(data_dir, account)}
    actual_slippage = 0.0
    for f in fills:
        o = orders.get(f.get("order_id"))
        if not o or o.get("fill_price") is None or not o.get("ref_price"):
            continue
        actual_slippage += abs(float(o["fill_price"]) - float(o["ref_price"])) * float(f["qty"])

    nav = [n["nav"] for n in paper.load_nav(data_dir, account)]
    avg_nav = float(np.mean(nav)) if nav else None
    gross_turnover = (buy_notional + sell_notional) / 2.0
    turnover = (gross_turnover / avg_nav) if avg_nav and avg_nav > 0 else None

    return {
        "n_fills": len(fills),
        "n_buys": len(buys),
        "n_sells": len(sells),
        "buy_notional": round(buy_notional, 2),
        "sell_notional": round(sell_notional, 2),
        "total_fee": round(total_fee, 2),
        "commission": round(commission, 2),
        "stamp_tax": round(stamp_tax, 2),
        "slippage_est": round(slippage, 2),
        "actual_slippage": round(actual_slippage, 2),
        "avg_nav": round(avg_nav, 2) if avg_nav is not None else None,
        "turnover": round(turnover, 6) if turnover is not None else None,
        "rates": {
            "commission_pct": commission_pct,
            "stamp_tax_pct": stamp_tax_pct,
            "slippage_bps": slippage_bps,
        },
    }


def realized_cost_attribution(data_dir, account: str = paper.DEFAULT_ACCOUNT_ID) -> dict:
    """真实换手成本归因：把台账真实费用折算为对净收益的拖累 (bps)。

    复用 turnover_cost 的成本模型做「区间口径」归因，同时给出台账真实扣费合计，
    供与理论模型对照。
    """
    summary = fills_summary(data_dir, account)
    nav = [n["nav"] for n in paper.load_nav(data_dir, account)]
    if not nav or summary["turnover"] is None:
        return {
            "turnover": summary["turnover"],
            "realized_total_fee": summary["total_fee"],
            "cost_drag_bps": None,
            "note": "净值序列或换手数据不足",
        }
    acc = paper.get_account(data_dir, account)
    commission_pct = float(acc.get("commission_pct", paper.DEFAULT_COMMISSION_PCT))
    stamp_tax_pct = float(acc.get("stamp_tax_pct", paper.DEFAULT_STAMP_TAX_PCT))
    slippage_bps = float(acc.get("slippage_bps", paper.DEFAULT_SLIPPAGE_BPS))
    period_return = nav[-1] / nav[0] - 1.0
    cost = turnover_cost(
        np.array([1.0]), np.array([1.0]), period_return,
        commission_rate=commission_pct, stamp_tax_rate=stamp_tax_pct,
        slippage_bps=slippage_bps,
    )
    # turnover_cost 的换手率按权重 Δ 归一，此处按真实单边换手率直接折算
    turn = summary["turnover"]
    single_cost = turn * (
        2 * commission_pct + stamp_tax_pct + 2 * slippage_bps / 1e4
    )
    return {
        "turnover": turn,
        "realized_total_fee": summary["total_fee"],
        "commission": summary["commission"],
        "stamp_tax": summary["stamp_tax"],
        "actual_slippage": summary["actual_slippage"],
        "cost_drag_bps": round(single_cost * 1e4, 2),
        "model": {k: cost[k] for k in ("commission", "stamp_tax", "slippage", "impact")},
    }


# ── 2. 真实收益（定版净值口径）──────────────────────────────────────────
def nav_report(data_dir, account: str = paper.DEFAULT_ACCOUNT_ID) -> dict:
    """由定版净值序列 (daily.jsonl) 计算真实区间收益、超额、年化与回撤。"""
    nav = paper.load_nav(data_dir, account)
    if len(nav) < 2:
        return {
            "n_points": len(nav),
            "period_return": None,
            "benchmark_return": None,
            "excess_return": None,
            "annualized_return": None,
            "annualized_vol": None,
            "max_drawdown": None,
            "note": "净值序列不足（需 ≥2 个交易日结算点）",
        }
    vals = np.array([float(n["nav"]) for n in nav], dtype=np.float64)
    rets = vals[1:] / vals[:-1] - 1.0
    period_return = float(vals[-1] / vals[0] - 1.0)
    n_days = len(vals) - 1

    bench = [float(n["benchmark_close"]) for n in nav if n.get("benchmark_close")]
    benchmark_return = None
    if len(bench) >= 2 and bench[0] > 0:
        benchmark_return = float(bench[-1] / bench[0] - 1.0)
    excess = (
        period_return - benchmark_return if benchmark_return is not None else None
    )

    annualized = (
        (1.0 + period_return) ** (_TRADING_DAYS / n_days) - 1.0
        if n_days > 0 and period_return > -1.0
        else None
    )
    vol = float(np.std(rets, ddof=1) * math.sqrt(_TRADING_DAYS)) if rets.size >= 2 else None
    peak = np.maximum.accumulate(vals)
    mdd = float(np.min(vals / peak - 1.0))

    return {
        "n_points": len(nav),
        "start_date": nav[0]["date"],
        "end_date": nav[-1]["date"],
        "period_return": round(period_return, 6),
        "benchmark_return": round(benchmark_return, 6) if benchmark_return is not None else None,
        "excess_return": round(excess, 6) if excess is not None else None,
        "annualized_return": round(annualized, 6) if annualized is not None else None,
        "annualized_vol": round(vol, 6) if vol is not None else None,
        "max_drawdown": round(mdd, 6),
        "var_cvar": var_cvar_report(rets),
    }


# ── 3. 真实持仓权重 ─────────────────────────────────────────────────────
def holding_weights(
    data_dir,
    account: str = paper.DEFAULT_ACCOUNT_ID,
    price_map: dict[str, float] | None = None,
) -> dict:
    """当前持仓的真实市值权重。

    返回 {symbols, weights, market_values, avg_costs, asset_types}，权重按市值归一。
    无价格时按 avg_cost 兜底 (与 paper.overview 口径一致)。
    """
    positions = paper.load_positions(data_dir, account)
    prices = price_map or {}
    rows: list[dict] = []
    total_mv = 0.0
    for symbol, pos in positions.items():
        if pos["qty"] <= 0:
            continue
        price = prices.get(symbol) or pos["avg_cost"]
        mv = float(pos["qty"]) * float(price)
        total_mv += mv
        rows.append({
            "symbol": symbol,
            "asset_type": pos.get("asset_type", "stock"),
            "qty": pos["qty"],
            "avg_cost": pos["avg_cost"],
            "price": float(price),
            "market_value": mv,
        })
    for r in rows:
        r["weight"] = r["market_value"] / total_mv if total_mv > 0 else 0.0
    rows.sort(key=lambda r: r["weight"], reverse=True)
    return {
        "symbols": [r["symbol"] for r in rows],
        "weights": np.array([r["weight"] for r in rows], dtype=np.float64),
        "market_values": np.array([r["market_value"] for r in rows], dtype=np.float64),
        "rows": rows,
        "total_mv": round(total_mv, 2),
        "n_holdings": len(rows),
    }


def holding_returns(
    data_dir,
    account: str = paper.DEFAULT_ACCOUNT_ID,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, float]:
    """每只持仓的区间累计收益 (start_date 收盘 → end_date 收盘, raw 不复权)。

    无起始日行情时以 avg_cost 为基准 (刚建仓口径)。返回 {symbol: period_return}。
    """
    positions = paper.load_positions(data_dir, account)
    out: dict[str, float] = {}
    for symbol, pos in positions.items():
        if pos["qty"] <= 0:
            continue
        asset_type = pos.get("asset_type", "stock")
        if start_date:
            start_bar = paper.read_daily_bar(data_dir, symbol, asset_type, start_date)
            base = start_bar["close"] if start_bar else pos["avg_cost"]
        else:
            base = pos["avg_cost"]
        if end_date:
            end_bar = paper.read_daily_bar(data_dir, symbol, asset_type, end_date)
            final = end_bar["close"] if end_bar else pos["avg_cost"]
        else:
            final = pos["avg_cost"]
        if base > 0:
            out[symbol] = float(final / base - 1.0)
    return out


# ── 4. 归因输入整合 ─────────────────────────────────────────────────────
def account_attribution_inputs(
    data_dir,
    account: str = paper.DEFAULT_ACCOUNT_ID,
    sector_map: dict[str, str] | None = None,
    price_map: dict[str, float] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """把真实账户状态整合为 Brinson 归因所需的组合口径输入。

    组合 = 真实持仓 (权重=市值权重, 收益=区间累计收益, 行业=sector_map)。
    返回与 brinson_attribution 参数对齐的 port_* 与基准可选的占位。
    """
    hw = holding_weights(data_dir, account, price_map)
    returns = holding_returns(data_dir, account, start_date, end_date)
    sector_map = sector_map or {}
    symbols = hw["symbols"]
    weights = hw["weights"]
    port_returns = np.array([returns.get(s, 0.0) for s in symbols], dtype=np.float64)
    port_sectors = [sector_map.get(s, "其他") for s in symbols]
    return {
        "symbols": symbols,
        "port_weights": weights,
        "port_returns": port_returns,
        "port_sectors": port_sectors,
        "n_holdings": hw["n_holdings"],
        "total_mv": hw["total_mv"],
    }


# ── 5. 下单前风控门槛 ───────────────────────────────────────────────────
def _high_watermark(
    data_dir, symbol: str, asset_type: str, end_date: str, lookback_days: int
) -> float | None:
    """近 lookback_days 个自然日的最高 raw close (≤ end_date)；无数据返回 None。"""
    import polars as pl

    from app.parquet import scan_daily_parquet
    from datetime import date as _date
    from datetime import timedelta

    sub = "kline_etf_daily" if asset_type == "etf" else "kline_daily"
    base = data_dir / sub
    if not base.exists():
        return None
    end_d = _date.fromisoformat(end_date)
    start_d = end_d - timedelta(days=lookback_days)
    try:
        df = (
            scan_daily_parquet((base / "**" / "*.parquet").as_posix())
            .filter(
                (pl.col("symbol") == symbol)
                & (pl.col("date") <= end_d)
                & (pl.col("date") >= start_d)
            )
            .select(pl.col("close").max())
            .collect()
        )
    except Exception:
        return None
    if df.is_empty() or df["close"][0] is None:
        return None
    return float(df["close"][0])


def account_risk_gate(
    data_dir,
    account: str = paper.DEFAULT_ACCOUNT_ID,
    price_map: dict[str, float] | None = None,
    sector_map: dict[str, str] | None = None,
    *,
    drawdown_threshold: float = 0.10,
    max_single: float = 0.15,
    max_sector: float = 0.30,
    stop_loss_pct: float = 0.08,
    take_profit_pct: float = 0.20,
    trail_pct: float = 0.08,
    avg_amounts: dict[str, float] | None = None,
    max_position_ratio: float = 0.20,
    end_date: str | None = None,
    lookback_days: int = 60,
) -> dict:
    """下单前组合级风控：回撤熔断 + 仓位/行业限额 + 流动性 + 止损止盈。

    命中回撤熔断时 block_all_buys=True (阻断所有新买入)；单票/行业超限或流动性不足的
    标的进入 blocked_buys；止损止盈触发的持仓进入 sell_signals (供调用方优先卖出)。

    avg_amounts: {symbol: 近 N 日均成交额}；缺省则跳过流动性检查。
    """
    prices = price_map or {}
    hw = holding_weights(data_dir, account, prices)
    nav = np.array([float(n["nav"]) for n in paper.load_nav(data_dir, account)], dtype=np.float64)

    # 1) 回撤熔断
    drawdown = drawdown_circuit_breaker(nav, drawdown_threshold) if nav.size else {
        "current_drawdown": 0.0, "max_drawdown": 0.0, "threshold": drawdown_threshold,
        "triggered": False, "suggested_exposure": 1.0,
    }
    block_all_buys = bool(drawdown.get("triggered"))

    # 2) 仓位限额 (单票 + 行业)
    sector_map = sector_map or {}
    pos_limits = position_limit_check(
        hw["weights"], hw["symbols"], sector_map, max_single, max_sector
    )

    # 3) 流动性
    liquidity = None
    if avg_amounts:
        amts = np.array([avg_amounts.get(s, 0.0) for s in hw["symbols"]], dtype=np.float64)
        liquidity = liquidity_check(hw["weights"], hw["market_values"], amts, max_position_ratio)

    # 4) 止损止盈 (逐持仓: entry=avg_cost, current=实时价, hw=区间最高 close)
    stop_take: list[dict] = []
    for r in hw["rows"]:
        symbol = r["symbol"]
        entry = float(r["avg_cost"])
        current = float(prices.get(symbol) or r["price"])
        ref_date = end_date or paper.cn_today().isoformat()
        high = _high_watermark(data_dir, symbol, r["asset_type"], ref_date, lookback_days)
        hwm = high if high is not None else max(entry, current)
        rep = stop_take_trigger(entry, current, hwm, stop_loss_pct, take_profit_pct, trail_pct)
        rep["symbol"] = symbol
        stop_take.append(rep)

    sell_signals = [s for s in stop_take if s["action"] != "hold"]

    # 阻断买入的标的：单票/行业超限 + 流动性不足 (按 symbol 映射)
    blocked_buys: dict[str, str] = {}
    for b in pos_limits.get("single_breaches", []):
        blocked_buys[b["symbol"]] = f"单票仓位超限 ({b['weight']:.1%} > {max_single:.0%})"
    if pos_limits.get("sector_breaches"):
        for r in hw["rows"]:
            if sector_map.get(r["symbol"], "其他") in {
                s["sector"] for s in pos_limits["sector_breaches"]
            }:
                blocked_buys.setdefault(r["symbol"], "行业仓位超限")
    if liquidity and not liquidity.get("compliant"):
        for ill in liquidity.get("illiquid", []):
            idx = ill.get("index")
            if idx is not None and idx < len(hw["symbols"]):
                blocked_buys[hw["symbols"][idx]] = "流动性不足 (市值/日均成交额偏高)"

    return {
        "drawdown": drawdown,
        "position_limits": pos_limits,
        "liquidity": liquidity,
        "stop_take": stop_take,
        "n_holdings": hw["n_holdings"],
        "block_all_buys": block_all_buys,
        "blocked_buys": blocked_buys,
        "sell_signals": sell_signals,
        "n_sell_signals": len(sell_signals),
    }
