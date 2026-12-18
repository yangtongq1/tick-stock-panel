"""因子策略「实盘拟合」域模块 — 纯多头 top N 组合的历史回放 + 向前模拟盘落地。

与 factor_rank 的多空绩效(/performance)互补:
  - /performance 是市场中性多空、无费用、无 T+1, 纯学术口径;
  - 本模块是「真实可执行」的纯多头口径: 佣金/印花税/滑点、T+1 开盘成交、
    涨跌停不可成交(一字板)、持有期约束, 用于判断策略在实盘口径下是否仍成立。

时间线两个正交维度:
  - rebalance_days: 调仓周期 (1=日频 / 5=周频 / 10=双周 / 21≈月频), 单位交易日;
  - holding_days:  持有期 (单只买入后至少持有的交易日数, 0=换仓制每次全换)。

成交口径: 调仓日 T 收盘确定目标组合 → T+1 开盘价成交 (与模拟盘 next_open 语义一致)。
涨跌停: T+1 开盘触及涨停(买不进)/跌停(卖不出)则跳过该标的。
"""
from __future__ import annotations

from typing import Any

import numpy as np

# 费用默认值 — 与 app/strategy/paper.py 一致
DEFAULT_COMMISSION_PCT = 0.00025   # 双边佣金 万2.5
MIN_COMMISSION = 5.0               # 佣金最低 5 元
DEFAULT_STAMP_TAX_PCT = 0.001      # 印花税, 仅卖出
DEFAULT_SLIPPAGE_BPS = 5.0         # 滑点 (bps, 万分之5)
LOT_SIZE = 100                     # 一手 100 股
BUY_RESERVE = 5                    # 买入候选补位余量 (top N 中某只一字涨停买不进时, 顺延补位)


def _limit_pct(symbol: str) -> float:
    """涨跌停幅度按板块 (ST 已在回放前剔除, 北交所已剔除)。"""
    if symbol.startswith(("300", "301", "688")):  # 创业板 / 科创板
        return 0.20
    return 0.10


def _apply_slippage(price: float, side: str, slippage_bps: float) -> float:
    """买卖滑点: 买价上浮、卖价下压 (bps)。"""
    adj = 1.0 + (slippage_bps / 10000.0 if side == "buy" else -slippage_bps / 10000.0)
    return price * adj


def _buy_cost(qty: int, price: float, commission_pct: float) -> float:
    """买入现金支出 (含佣金, 有最低佣金)。"""
    gross = qty * price
    fee = max(gross * commission_pct, MIN_COMMISSION)
    return gross + fee


def _sell_proceeds(qty: int, price: float, commission_pct: float, stamp_tax_pct: float) -> float:
    """卖出现金所得 (扣佣金 + 印花税)。"""
    gross = qty * price
    fee = max(gross * commission_pct, MIN_COMMISSION) + gross * stamp_tax_pct
    return gross - fee


def replay_long(
    panel,
    *,
    top_n: int,
    rebalance_days: int,
    holding_days: int,
    initial_cash: float,
    commission_pct: float = DEFAULT_COMMISSION_PCT,
    stamp_tax_pct: float = DEFAULT_STAMP_TAX_PCT,
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
) -> dict[str, Any]:
    """历史回放拟合: 纯多头 top N 组合, 真实口径, 产出净值/基准/指标/换手。

    panel 须含列: date, symbol, open, close, composite_score (已按 date 截面标准化)。
    返回: {nav, benchmark, metrics, trades, rebalance, holding}
    """
    import polars as pl

    if panel.is_empty() or "close" not in panel.columns:
        return {"nav": [], "benchmark": [], "metrics": {}, "trades": [], "rebalance": rebalance_days, "holding": holding_days}

    # 前收盘价 (涨跌停判断用) + 个股日收益 (基准用)
    panel = panel.sort(["symbol", "date"]).with_columns(
        pl.col("close").shift(1).over("symbol").alias("prev_close")
    )
    panel = panel.with_columns(
        (pl.col("close") / pl.col("prev_close") - 1.0).alias("ret")
    )

    # 全局按日期+得分降序排序后分区, 每分区即每日截面排名 (一次排序, 分区 O(1) 取)
    panel = panel.sort(["date", "composite_score"], descending=[True, True])
    dates = sorted(panel["date"].unique().to_list())
    parts = panel.partition_by("date", maintain_order=True)

    # 每日查找表: 按日期 → (按得分降序的 symbol 序列, open/close 映射, prev_close 映射)
    daily_symbols: dict[str, list[str]] = {}
    daily_open: dict[str, dict[str, float]] = {}
    daily_close: dict[str, dict[str, float]] = {}
    daily_prev: dict[str, dict[str, float]] = {}
    daily_mkt_ret: dict[str, float] = {}
    for g in parts:
        syms = g["symbol"].to_list()
        ds = str(g["date"][0])
        daily_symbols[ds] = syms
        daily_open[ds] = dict(zip(syms, g["open"].to_list(), strict=False))
        daily_close[ds] = dict(zip(syms, g["close"].to_list(), strict=False))
        daily_prev[ds] = {
            sym: (pv if pv is not None and pv > 0 else o)
            for sym, pv, o in zip(syms, g["prev_close"].to_list(), g["open"].to_list(), strict=False)
        }
        r = g["ret"].drop_nulls()
        daily_mkt_ret[ds] = float(r.mean()) if r.len() else 0.0

    n = len(dates)
    cash = float(initial_cash)
    positions: dict[str, dict[str, Any]] = {}   # symbol -> {qty, cost, buy_idx}
    nav_series: list[dict] = []
    benchmark_series: list[dict] = []
    trades: list[dict] = []
    total_buy = total_sell = 0.0
    bench_cum = 1.0                    # 基准累积净值 (等权全市场)
    last_price: dict[str, float] = {}  # 持仓标的最近一次已知收盘 (停牌日估值沿用)

    # 待成交指令 (T 日生成, T+1 开盘执行): 卖出/买入 symbol 列表
    pending_sells: list[str] = []
    pending_buys: list[str] = []

    for i, d in enumerate(dates):
        ds = str(d)

        # ── 1) 执行上一调仓日的待成交指令 (T+1 开盘成交) ──
        if pending_sells or pending_buys:
            for sym in list(pending_sells):
                pos = positions.get(sym)
                if pos is None or pos["qty"] <= 0:
                    continue
                op = daily_open.get(ds, {}).get(sym)
                pv = daily_prev.get(ds, {}).get(sym)
                if op is None or pv is None or pv <= 0:
                    pending_sells.remove(sym)
                    continue
                limit_down = pv * (1.0 - _limit_pct(sym))
                if op <= limit_down:  # 一字跌停卖不出, 本日跳过 (次日不再重试, v1 简化)
                    continue
                price = _apply_slippage(op, "sell", slippage_bps)
                proceeds = _sell_proceeds(pos["qty"], price, commission_pct, stamp_tax_pct)
                cash += proceeds
                total_sell += proceeds
                trades.append({
                    "date": ds, "symbol": sym, "side": "sell",
                    "qty": pos["qty"], "price": round(price, 4),
                    "amount": round(pos["qty"] * price, 2),
                })
                positions.pop(sym, None)
            pending_sells = []

            slots_left = top_n - len(positions)
            for sym in list(pending_buys):
                if slots_left <= 0:
                    break
                if sym in positions:
                    continue
                op = daily_open.get(ds, {}).get(sym)
                pv = daily_prev.get(ds, {}).get(sym)
                if op is None or pv is None or pv <= 0:
                    continue
                limit_up = pv * (1.0 + _limit_pct(sym))
                if op >= limit_up:  # 一字涨停买不进
                    continue
                price = _apply_slippage(op, "buy", slippage_bps)
                # 等权: 剩余可买资金 / 剩余待买数量
                budget = cash / max(slots_left, 1)
                qty = int(budget / price / LOT_SIZE) * LOT_SIZE
                if qty < LOT_SIZE:
                    continue
                cost = _buy_cost(qty, price, commission_pct)
                if cost > cash + 1e-6:
                    continue
                cash -= cost
                total_buy += cost
                positions[sym] = {"qty": qty, "cost": cost, "buy_idx": i}
                trades.append({
                    "date": ds, "symbol": sym, "side": "buy",
                    "qty": qty, "price": round(price, 4),
                    "amount": round(qty * price, 2),
                })
                slots_left -= 1
            pending_buys = []

        # ── 2) 若今日为调仓日, 生成新的目标组合与待成交指令 ──
        if rebalance_days <= 1 or i % rebalance_days == 0:
            ranked = daily_symbols[ds]           # 按综合分降序的当日截面
            target = set(ranked[:top_n])         # 精确 top N (换仓制=收敛到当前 top N)
            to_sell = [
                sym for sym in positions
                if sym not in target
                and (holding_days <= 0 or (i - positions[sym]["buy_idx"]) >= holding_days)
            ]
            # 买入候选: 未持仓的 top N + 涨停补位余量 (rank N+1..N+BUY_RESERVE)。
            # 注意: 跌出 top N 的持仓 (to_sell) 可能落在余量区, 需排除以免刚卖又买回。
            to_sell_set = set(to_sell)
            keep = {sym for sym in positions if sym not in to_sell_set}
            to_buy = [
                sym for sym in ranked[: top_n + BUY_RESERVE]
                if sym not in keep and sym not in to_sell_set
            ]
            pending_sells = to_sell
            pending_buys = to_buy

        # ── 3) 收盘估值 (停牌日沿用上一交易日收盘, 避免误记为 0) ──
        mv = 0.0
        for sym, pos in positions.items():
            c = daily_close.get(ds, {}).get(sym)
            if c is None:
                c = last_price.get(sym, 0.0)
            else:
                last_price[sym] = c
            mv += pos["qty"] * c
        nav = cash + mv
        nav_series.append({"date": ds, "value": round(nav / initial_cash, 6)})
        # 基准: 全市场等权日收益的累积净值 (滚动乘积, 避免 O(n^2))
        bench_cum *= 1.0 + daily_mkt_ret.get(ds, 0.0)
        benchmark_series.append({"date": ds, "value": round(bench_cum, 6)})

    # ── 指标 ──
    nav_vals = np.array([x["value"] for x in nav_series], dtype=float)
    daily_ret = np.diff(nav_vals) / nav_vals[:-1] if nav_vals.size > 1 else np.array([])
    metrics: dict[str, Any] = {"days": int(n), "top_n": top_n}
    if nav_vals.size:
        metrics["total_return"] = round(float(nav_vals[-1] - 1.0), 4)
    if daily_ret.size:
        mu = float(np.mean(daily_ret))
        sd = float(np.std(daily_ret, ddof=1))
        metrics["annual_return"] = round(float((nav_vals[-1]) ** (252.0 / max(daily_ret.size, 1)) - 1.0), 4)
        metrics["sharpe"] = round(float(mu / sd * np.sqrt(252.0)), 4) if sd > 1e-12 else 0.0
        metrics["win_rate"] = round(float((daily_ret > 0).mean()), 4)
    # 最大回撤
    if nav_vals.size:
        peak = np.maximum.accumulate(nav_vals)
        dd = (nav_vals - peak) / peak
        metrics["max_drawdown"] = round(float(dd.min()), 4)
    # 年化单边换手 (买入+卖出 / 2 / 平均权益 / 年数)
    if nav_vals.size and initial_cash > 0:
        avg_nav = float(np.mean(nav_vals)) * initial_cash
        years = max(daily_ret.size, 1) / 252.0
        metrics["turnover_annual"] = round(float((total_buy + total_sell) / 2.0 / avg_nav / years), 4)
        metrics["trade_count"] = len(trades)

    return {
        "nav": nav_series,
        "benchmark": benchmark_series,
        "metrics": metrics,
        "trades": trades,
        "rebalance": rebalance_days,
        "holding": holding_days,
    }


def replay_short(
    panel,
    *,
    top_n: int,
    rebalance_days: int,
    holding_days: int,
    initial_cash: float,
    commission_pct: float = DEFAULT_COMMISSION_PCT,
    stamp_tax_pct: float = DEFAULT_STAMP_TAX_PCT,
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
) -> dict[str, Any]:
    """历史回放拟合: 纯空头 bottom N 组合, 融券理论口径。

    与 replay_long 互补: 做空综合分最低的 bottom N, 空头日收益 = -(bottom N 等权日收益)。
    A 股融券门槛高、券源稀缺, 故为理论口径 (对齐 /performance 的 short), 不模拟
    逐笔融券卖出/买回与涨跌停撮合, 不计佣金/印花税。
    返回: {label, nav, benchmark, metrics} (无 trades, 理论口径无成交模拟)。
    """
    import polars as pl

    if panel.is_empty() or "close" not in panel.columns:
        return {"label": f"纯空头(bottom {top_n})", "nav": [], "benchmark": [], "metrics": {}}

    # T 日收盘选股, T+1 日收益 (与 /performance short 口径一致)
    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1.0).over("symbol").alias("next_ret")
    )
    # 每日截面综合分排名 (降序), bottom N = 排名末尾的 N 只
    panel = panel.with_columns(
        pl.col("composite_score").rank(method="ordinal", descending=True).over("date").alias("_rank"),
        pl.len().over("date").alias("_cnt"),
    )
    bottom = panel.filter(pl.col("_rank") > pl.col("_cnt") - top_n)
    short_daily = bottom.group_by("date").agg(pl.col("next_ret").mean().alias("short_ret"))
    mkt_daily = panel.group_by("date").agg(pl.col("next_ret").mean().alias("mkt_ret"))
    daily = (
        short_daily.join(mkt_daily, on="date", how="inner")
        .sort("date")
        .drop_nulls(subset=["short_ret", "mkt_ret"])
    )

    if daily.height < 2:
        return {"label": f"纯空头(bottom {top_n})", "nav": [], "benchmark": [], "metrics": {}}

    short_ret = daily["short_ret"].to_numpy()   # bottom 组合实际日收益
    mkt = daily["mkt_ret"].to_numpy()
    dates = daily["date"].to_list()
    leg = -short_ret                              # 做空腿日收益 (bottom 跌则赚)
    nav = np.cumprod(1.0 + leg)
    bench = np.cumprod(1.0 + mkt)

    nav_series = [{"date": str(d), "value": round(float(v), 6)} for d, v in zip(dates, nav)]
    benchmark_series = [{"date": str(d), "value": round(float(v), 6)} for d, v in zip(dates, bench)]

    metrics: dict[str, Any] = {"days": int(daily.height), "top_n": top_n}
    metrics["total_return"] = round(float(nav[-1] - 1.0), 4)
    metrics["annual_return"] = round(float(nav[-1] ** (252.0 / max(len(leg), 1)) - 1.0), 4)
    mu = float(np.mean(leg))
    sd = float(np.std(leg, ddof=1))
    metrics["sharpe"] = round(float(mu / sd * np.sqrt(252.0)), 4) if sd > 1e-12 else 0.0
    metrics["win_rate"] = round(float((leg > 0).mean()), 4)
    peak = np.maximum.accumulate(nav)
    metrics["max_drawdown"] = round(float(((nav - peak) / peak).min()), 4)

    return {
        "label": f"纯空头(bottom {top_n})",
        "nav": nav_series,
        "benchmark": benchmark_series,
        "metrics": metrics,
    }


def hedge_series(
    nav_series: list[dict],
    benchmark_series: list[dict],
    *,
    beta: float = 1.0,
    label: str = "市场中性(对冲后)",
    discount_annual: float = 0.0,
) -> dict[str, Any]:
    """市场中性合成净值: 对冲后日收益 = 多头日收益 − beta × 市场日收益 − 贴水日成本。

    把「纯多头绝对收益」折算成「对冲掉市场 beta 后的超额收益(alpha 代理)」。
    - 市场代理为全市场等权 (benchmark_series) 时, discount_annual 应取 0 —— 这是
      beta 代理口径, 非真实可赚收益;
    - 市场代理为真实股指期货对应指数 (中证500/IC、中证1000/IM) 时, discount_annual
      应填年化贴水率 (如 0.10=10%), 代表做空 IC/IM 承担的基差收敛成本 + 展期摩擦。
      贴水按日摊销: 日成本 = discount_annual / 252。
    返回 {label, nav, metrics}。
    """
    if not nav_series or len(nav_series) < 2:
        return {"label": label, "nav": [], "metrics": {}}
    nv = np.array([x["value"] for x in nav_series], dtype=float)
    bm = np.array([x["value"] for x in benchmark_series], dtype=float)
    n = min(len(nv), len(bm))
    nv, bm = nv[:n], bm[:n]
    dates = [x["date"] for x in nav_series[:n]]

    lr = np.diff(nv) / nv[:-1]           # 多头日收益
    mr = np.diff(bm) / bm[:-1]           # 市场日收益
    daily_cost = discount_annual / 252.0 if discount_annual else 0.0
    h = lr - beta * mr - daily_cost      # 对冲后日收益 (超额 − 贴水成本)
    hnav = np.concatenate([[1.0], np.cumprod(1.0 + h)])

    nav = [{"date": d, "value": round(float(v), 6)} for d, v in zip(dates, hnav)]
    metrics: dict[str, Any] = {"days": int(len(h)), "beta": beta, "discount_annual": round(float(discount_annual), 4)}
    metrics["total_return"] = round(float(hnav[-1] - 1.0), 4)
    metrics["annual_return"] = round(float(hnav[-1] ** (252.0 / max(len(h), 1)) - 1.0), 4)
    mu = float(np.mean(h))
    sd = float(np.std(h, ddof=1))
    metrics["sharpe"] = round(float(mu / sd * np.sqrt(252.0)), 4) if sd > 1e-12 else 0.0
    metrics["win_rate"] = round(float((h > 0).mean()), 4)
    peak = np.maximum.accumulate(hnav)
    metrics["max_drawdown"] = round(float(((hnav - peak) / peak).min()), 4)
    return {"label": label, "nav": nav, "metrics": metrics}


# ── 向前实时模拟盘: 配置读写 + 定期调仓 ──────────────────────────────────
from datetime import datetime  # noqa: E402

DEFAULT_LIVE_CONFIG: dict[str, Any] = {
    "enabled": True,
    "preset": "行业对标",
    "top_n": 10,
    "rebalance_days": 5,           # 调仓周期 (交易日)
    "holding_days": 0,             # 持有期 (日历日, v1 近似; 0=换仓制)
    "size_value": 50000.0,         # 单只买入金额 (元)
    "max_switches": 0,             # 单次调仓最多换仓标的数 (0=不限, 即跌出全卖/新进全买)
    "order_type": "next_open",     # 成交时点 (次日开盘)
    "last_rebalance_date": None,   # 上次调仓交易日 (ISO)
    "created_at": None,
}


def _live_cfg_path(data_dir, account_id: str):
    from app.strategy import paper
    return paper._root(data_dir, account_id) / "factor_live.json"


def load_live_config(data_dir, account_id: str) -> dict[str, Any] | None:
    p = _live_cfg_path(data_dir, account_id)
    if not p.exists():
        return None
    try:
        import json
        cfg = DEFAULT_LIVE_CONFIG.copy()
        cfg.update(json.loads(p.read_text(encoding="utf-8")))
        return cfg
    except Exception:
        return None


def save_live_config(data_dir, account_id: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """合并写入因子拟合配置 (在已有配置基础上增量更新, 避免覆盖丢失字段)。"""
    from app.services.fs_utils import atomic_write_text
    import json
    existing = load_live_config(data_dir, account_id) or DEFAULT_LIVE_CONFIG.copy()
    merged = existing.copy()
    merged.update(cfg)
    atomic_write_text(_live_cfg_path(data_dir, account_id), json.dumps(merged, ensure_ascii=False, indent=2))
    return merged


def _live_target_path(data_dir, account_id: str):
    from app.strategy import paper
    return paper._root(data_dir, account_id) / "live_target.json"


def save_live_target(data_dir, account_id: str, target: list[dict],
                     cfg: dict[str, Any]) -> dict[str, Any]:
    """持久化当期调仓目标组合 (top N), 供执行镜像/前端盘前读取 (秒回, 不重算截面)。

    target: 按综合分降序的当日截面 [{symbol, name, close}, ...], 有效目标 = 前 top_n。
    写入 data/paper/accounts/{acc}/live_target.json (原子写)。

    2026-12-17 加: quant-system 以 TSP 为策略大脑、盘前镜像执行, 需要一份稳定的
    「当期目标组合」快照——/live/plan 实时重算截面太慢 (盘中 2min+ 超时), 盘前不可用。
    """
    from app.services.fs_utils import atomic_write_text
    import json
    from datetime import datetime
    top_n = int(cfg.get("top_n", 10))
    payload = {
        "account": account_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "rebalance_date": cfg.get("last_rebalance_date"),
        "preset": cfg.get("preset"),
        "top_n": top_n,
        "size_value": float(cfg.get("size_value", 50000.0)),
        "rebalance_days": int(cfg.get("rebalance_days", 5)),
        "order_type": cfg.get("order_type", "next_open"),
        "target": [dict(t) for t in target[:top_n]],
    }
    atomic_write_text(_live_target_path(data_dir, account_id),
                      json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


def load_live_target(data_dir, account_id: str) -> dict[str, Any] | None:
    """读取持久化的当期目标组合 (无则 None)。"""
    p = _live_target_path(data_dir, account_id)
    if not p.exists():
        return None
    try:
        import json
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_live_accounts(data_dir) -> list[dict[str, Any]]:
    """扫描全部账户, 返回带 factor_live 配置的账户 (含启用状态)。"""
    from app.strategy import paper
    out: list[dict[str, Any]] = []
    for acc_id in paper.list_account_ids(data_dir):
        cfg = load_live_config(data_dir, acc_id)
        if cfg is None:
            continue
        acc = paper.get_account(data_dir, acc_id)
        out.append({
            "account": acc_id,
            "name": (acc or {}).get("name") or acc_id,
            "enabled": bool(cfg.get("enabled")),
            "preset": cfg.get("preset"),
            "top_n": cfg.get("top_n"),
            "rebalance_days": cfg.get("rebalance_days"),
            "holding_days": cfg.get("holding_days"),
            "size_value": cfg.get("size_value"),
            "last_rebalance_date": cfg.get("last_rebalance_date"),
            "created_at": cfg.get("created_at"),
        })
    return out


def _days_since(iso_date: str, today_iso: str) -> int:
    try:
        d = datetime.fromisoformat(iso_date).date()
        t = datetime.fromisoformat(today_iso).date()
        return (t - d).days
    except (TypeError, ValueError):
        return 999999


_trading_days_cache: dict[str, set[str]] = {}


def _trading_dates(data_dir) -> set[str]:
    """读 enriched 分区日期轴 (带进程内缓存), 返回交易日集合。"""
    key = str(data_dir)
    if key in _trading_days_cache:
        return _trading_days_cache[key]
    from app.tickflow.repository import enriched_dirname
    root = data_dir / enriched_dirname("stock")
    days: set[str] = set()
    for partition in root.glob("date=*"):
        days.add(partition.name.removeprefix("date="))
    _trading_days_cache[key] = days
    return days


def trading_days_between(data_dir, start_iso: str | None, end_iso: str) -> int:
    """(start, end] 之间的交易日数 (start 为 None 视为最早, 用于首调)。"""
    days = _trading_dates(data_dir)
    lo = start_iso or ""
    return sum(1 for d in days if lo < d <= end_iso)


def compute_rebalance_plan(
    data_dir,
    account_id: str,
    target: list[dict],
    *,
    order_type: str | None = None,
    size_value: float | None = None,
    name_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """dry-run 调仓计划: 与 rebalance_account 同口径 diff, 但不下单, 仅供预览确认。

    target: 按综合分降序的当日截面 [{symbol, name?, close?}, ...], 有效目标 = 前 top_n。
    返回 {account, target, sells, buys, holds, summary, errors}:
      - sells: [{symbol, name, qty, ref_price, est_proceeds, reason}]   (跌出目标 → 全平)
      - buys:  [{symbol, name, qty, amount, ref_price, reason}]         (新进目标 → 按金额折算)
      - holds: [{symbol, name, qty, reason}]                            (目标内 / 持有期未满 / 无可卖 / 超换仓上限)
      - summary: {sell_count, buy_count, hold_count, sell_value, buy_value, est_turnover}
    与真实下单口径一致: 卖出受 holding_days/max_switches/sell_capacity 约束,
    买入按 qty_from_amount(size_value) 折算、受 max_switches 约束。
    """
    from app.strategy import paper

    cfg = load_live_config(data_dir, account_id) or DEFAULT_LIVE_CONFIG.copy()
    top_n = int(cfg.get("top_n", 10))
    holding_days = int(cfg.get("holding_days", 0))
    ot = order_type or cfg.get("order_type", "next_open")
    sz = size_value if size_value is not None else float(cfg.get("size_value", 50000.0))
    max_switches = int(cfg.get("max_switches", 0) or 0)

    target_symbols = [str(t["symbol"]) for t in target[:top_n]]
    target_set = set(target_symbols)
    ref_prices = {str(t["symbol"]): float(t.get("close") or 0.0) for t in target[:top_n]}

    positions = paper.load_positions(data_dir, account_id)
    today = datetime.now().date().isoformat()
    name_map = name_map or {}

    sells: list[dict] = []
    buys: list[dict] = []
    holds: list[dict] = []
    errors: list[str] = []

    # ── 卖出计划: 不在目标组合、持有期已满 (受 max_switches 上限约束) ──
    sell_count = 0
    sell_value = 0.0
    for sym, pos in positions.items():
        qty = float(pos.get("qty", 0))
        if qty <= 0:
            continue
        if sym in target_set:
            holds.append({"symbol": sym, "name": name_map.get(sym, sym), "qty": qty, "reason": "目标内, 保留"})
            continue
        if holding_days > 0:
            lots = [l for l in pos.get("lots", []) if float(l.get("qty", 0)) > 0]
            buy_date = min((l.get("date", "") for l in lots if l.get("date")), default="")
            if buy_date and _days_since(buy_date, today) < holding_days:
                holds.append({"symbol": sym, "name": name_map.get(sym, sym), "qty": qty, "reason": f"持有期未满 ({holding_days} 天)"})
                continue
        if max_switches > 0 and sell_count >= max_switches:
            holds.append({"symbol": sym, "name": name_map.get(sym, sym), "qty": qty, "reason": "超出单次换仓上限"})
            continue
        cap = paper.sell_capacity(data_dir, sym, account_id)
        if cap is None or cap[0] <= 0:
            holds.append({"symbol": sym, "name": name_map.get(sym, sym), "qty": qty, "reason": "无可卖数量 (T+1/已挂单)"})
            continue
        ref = ref_prices.get(sym) or float(pos.get("avg_cost", 0) or 0)
        sell_qty = int(cap[0])
        est = sell_qty * ref
        sells.append({
            "symbol": sym,
            "name": name_map.get(sym, sym),
            "qty": sell_qty,
            "ref_price": round(ref, 4),
            "est_proceeds": round(est, 2),
            "reason": "跌出目标组合",
        })
        sell_value += est
        sell_count += 1

    # ── 买入计划: 目标中未持仓 (受 max_switches 上限约束) ──
    held = set(positions.keys())
    bought: set[str] = set()
    buy_count = 0
    buy_value = 0.0
    for sym in target_symbols:
        if max_switches > 0 and buy_count >= max_switches:
            break
        if sym in held or sym in bought:
            continue
        price = ref_prices.get(sym, 0.0)
        if price <= 0:
            errors.append(f"买 {sym}: 无参考价")
            continue
        qty = paper.qty_from_amount(sz, price)
        if qty <= 0:
            errors.append(f"买 {sym}: 金额不足以买一手")
            continue
        buys.append({
            "symbol": sym,
            "name": name_map.get(sym, sym),
            "qty": qty,
            "amount": round(sz, 2),
            "ref_price": round(price, 4),
            "reason": "新进目标组合",
        })
        buy_value += qty * price
        bought.add(sym)
        buy_count += 1

    return {
        "account": account_id,
        "target": target_symbols,
        "sells": sells,
        "buys": buys,
        "holds": holds,
        "summary": {
            "sell_count": len(sells),
            "buy_count": len(buys),
            "hold_count": len(holds),
            "sell_value": round(sell_value, 2),
            "buy_value": round(buy_value, 2),
            "est_turnover": round((sell_value + buy_value) / 2.0, 2),
        },
        "errors": errors,
    }


def rebalance_account(
    data_dir,
    account_id: str,
    target: list[dict],
    *,
    order_type: str | None = None,
    size_value: float | None = None,
) -> dict[str, Any]:
    """执行一次调仓: 卖出不在目标组合的持仓, 买入目标组合中的新标的 (纯多头)。

    target: 按综合分降序的当日截面 [{symbol, name?, close?}, ...], 有效目标 = 前 top_n。
    卖出: 持仓中不在目标组合且持有期已满 → 全平 (next_open, 次日开盘成交)。
    买入: 目标中未持仓 → 按 size_value 金额折算股数下单。
    复用 paper.create_order (费用/资金/T+1/涨跌停/冻结约束自动生效)。
    """
    from app.strategy import paper

    cfg = load_live_config(data_dir, account_id) or DEFAULT_LIVE_CONFIG.copy()
    top_n = int(cfg.get("top_n", 10))
    holding_days = int(cfg.get("holding_days", 0))
    ot = order_type or cfg.get("order_type", "next_open")
    sz = size_value if size_value is not None else float(cfg.get("size_value", 50000.0))
    max_switches = int(cfg.get("max_switches", 0) or 0)

    target_symbols = [str(t["symbol"]) for t in target[:top_n]]
    target_set = set(target_symbols)
    ref_prices = {str(t["symbol"]): float(t.get("close") or 0.0) for t in target[:top_n]}

    positions = paper.load_positions(data_dir, account_id)
    today = datetime.now().date().isoformat()

    sells: list[dict] = []
    buys: list[dict] = []
    errors: list[str] = []
    est_sell_proceeds = 0.0

    # ── 卖出: 不在目标组合、持有期已满 (受 max_switches 上限约束) ──
    sell_count = 0
    for sym, pos in positions.items():
        if max_switches > 0 and sell_count >= max_switches:
            break
        if float(pos.get("qty", 0)) <= 0:
            continue
        if sym in target_set:
            continue
        if holding_days > 0:
            lots = [l for l in pos.get("lots", []) if float(l.get("qty", 0)) > 0]
            buy_date = min((l.get("date", "") for l in lots if l.get("date")), default="")
            if buy_date and _days_since(buy_date, today) < holding_days:
                continue  # 未到持有期, 本轮保留
        cap = paper.sell_capacity(data_dir, sym, account_id)
        if cap is None or cap[0] <= 0:
            continue
        order, err = paper.create_order(
            data_dir, sym, "sell", account_id=account_id,
            qty=int(cap[0]), order_type=ot, ref_price=ref_prices.get(sym),
            source="factor_live",
        )
        if err:
            errors.append(f"卖 {sym}: {err}")
        else:
            sells.append(order)
            sell_count += 1
            # 卖出回款估算: 换仓时买入资金预检需计入 (卖出 next_open 与买入 next_open
            # 同日结算, 卖出先成交释放现金)。卖出单 ref_price 常为 None, 用 avg_cost 作参考。
            est_sell_proceeds += int(cap[0]) * float(pos.get("avg_cost", 0) or 0)

    # ── 买入: 目标中未持仓 (受 max_switches 上限约束) ──
    # 换仓场景: 卖出回款计入买入可用资金, 避免「卖得掉、买不进」导致整仓清仓。
    _acc = paper.get_account(data_dir, account_id)
    _buy_cash = (float(_acc.get("cash", 0.0)) if _acc else 0.0) + est_sell_proceeds
    held = set(positions.keys())
    bought = {b["symbol"] for b in buys}
    buy_count = 0
    for sym in target_symbols:
        if max_switches > 0 and buy_count >= max_switches:
            break
        if sym in held or sym in bought:
            continue
        price = ref_prices.get(sym, 0.0)
        if price <= 0:
            continue
        order, err = paper.create_order(
            data_dir, sym, "buy", account_id=account_id,
            amount=sz, order_type=ot, ref_price=price, source="factor_live",
            cash_override=_buy_cash,
        )
        if err:
            errors.append(f"买 {sym}: {err}")
        else:
            buys.append(order)
            bought.add(sym)
            buy_count += 1

    return {
        "account": account_id,
        "target": target_symbols,
        "sells": len(sells),
        "buys": len(buys),
        "errors": errors,
    }
