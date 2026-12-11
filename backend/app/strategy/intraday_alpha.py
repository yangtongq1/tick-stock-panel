"""中高频标的产出 — 日内微观结构选股 + Kelly 下单 + GARCH 风险过滤 + HMM 择时。

与 factor_rank 的中低频指数增强(日频/周频调仓)互补: 本模块聚焦短周期(1~5 日)
可交易标的的挖掘, 产出「具体标的 + 方向 + 建议仓位 + 入场/止损参考 + 微观结构诊断」。

数据源 (纯 parquet 读取, 零外部依赖):
  - kline_daily  : 日线 (open/high/low/close/volume/amount) → 动量/量比/流动性
  - kline_minute : 分钟线 (open/high/low/close/volume) → 日内波动率/VWAP 偏离/收盘位置

流水线:
  1. 特征工程: 从日线 + 分钟线提取 7 个中高频微观结构因子
     (动量/量比/成交额/日内波动率/VWAP 偏离/收盘位置/振幅)
  2. 评分选举: 截面 z-score 标准化 → 加权合成 → top N 入池 (多维打分)
  3. Kelly 下单: 用历史短周期信号胜率/盈亏比 → 单资产 fractional Kelly 仓位
  4. GARCH 风险过滤: 分钟级条件波动率过高 → 降仓/剔除 (风险预算)
  5. HMM 市场择时: 全市场分钟收益的隐状态识别 → 状态不利则整体降杠杆

口径: 纯多头 (A 股 T+1), 短周期动量 + 微观结构确认, 不做空。
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from app.quant.kelly import kelly_fraction_single

# ── 中高频因子权重 (多维打分) ──────────────────────────────────────────
# 短周期动量为主, 量能确认, 流动性门槛, 波动率反向 (过高剔除), VWAP/收盘位置为
# 趋势质量确认。权重和为 1。
INTRADAY_WEIGHTS: dict[str, float] = {
    "mom_1d": 0.20,       # 近 1 日动量 (主信号)
    "mom_5d": 0.15,       # 近 5 日动量 (趋势确认)
    "vol_ratio": 0.15,    # 量比 (放量确认)
    "amount_rank": 0.10,  # 成交额排名 (流动性门槛)
    "intraday_vol": -0.15,  # 日内波动率 (反向: 波动过大降分)
    "vwap_bias": 0.15,    # VWAP 偏离 (强势确认)
    "close_pos": 0.10,    # 收盘位置 (趋势质量)
}

# 默认参数
INTRADAY_DEFAULTS: dict[str, Any] = {
    "lookback_days": 20,      # 动量/量比统计窗口 (交易日)
    "top_n": 20,              # 入选标的数
    "kelly_fraction": 0.5,    # fractional Kelly 系数
    "max_position": 0.15,     # 单票最大仓位 (风控上限)
    "min_amount": 5e7,        # 最小成交额门槛 (5千万, 流动性过滤)
    "max_vol_ratio": 6.0,     # 量比上限 (排除异常放量)
    "vol_multiple": 2.0,      # GARCH 波动过滤倍数 (条件波动 > 2× 样本中位数 → 降仓)
    "n_states": 3,            # HMM 隐状态数
}


def _latest_daily_partition(data_dir: Path) -> str | None:
    daily = data_dir / "kline_daily"
    if not daily.exists():
        return None
    parts = sorted(
        d.name[5:] for d in daily.iterdir()
        if d.is_dir() and d.name.startswith("date=") and (d / "part.parquet").exists()
    )
    return parts[-1] if parts else None


def _daily_partitions(data_dir: Path, n: int) -> list[str]:
    daily = data_dir / "kline_daily"
    if not daily.exists():
        return []
    parts = sorted(
        d.name[5:] for d in daily.iterdir()
        if d.is_dir() and d.name.startswith("date=") and (d / "part.parquet").exists()
    )
    return parts[-n:] if parts else []


def load_daily_window(data_dir: Path, n: int) -> pl.DataFrame:
    """加载最近 n 个交易日的日线 (symbol/open/high/low/close/volume/amount/date)。"""
    parts = _daily_partitions(data_dir, n)
    if not parts:
        return pl.DataFrame()
    keep_cols = ("symbol", "open", "high", "low", "close", "volume", "amount", "date")
    frames = []
    for p in parts:
        raw = pl.read_parquet(data_dir / "kline_daily" / f"date={p}" / "part.parquet")
        frames.append(raw.select([c for c in keep_cols if c in raw.columns]))
    df = pl.concat(frames, how="vertical_relaxed")
    keep = [c for c in ("symbol", "open", "high", "low", "close", "volume", "amount", "date") if c in df.columns]
    df = df.select(keep)
    if "date" not in df.columns:
        # 日线 date 列可能缺失 (由分区名承载), 用分区名补
        # 上面按分区拼接时每个 frame 无 date, 这里用 quote_ts 退化为分区名已不可得;
        # 实际日线 schema 含 date 列 (见 data.py), 直接要求存在。
        return df
    return df


def load_minute_partition(data_dir: Path, date_str: str) -> pl.DataFrame:
    """加载单个交易日的分钟线 (symbol/datetime/open/high/low/close/volume)。"""
    path = data_dir / "kline_minute" / f"date={date_str}" / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    return pl.read_parquet(path)


def _daily_features(daily: pl.DataFrame) -> pl.DataFrame:
    """从日线窗口聚合每 symbol 的动量/量比/成交额特征 (最新截面)。

    返回一行一 symbol: symbol/mom_1d/mom_5d/vol_ratio/amount/close/prev_close。
    """
    if daily.is_empty():
        return pl.DataFrame()
    d = daily.sort(["symbol", "date"]).with_columns(
        pl.col("close").shift(1).over("symbol").alias("prev_close")
    )
    latest = d["date"].max()
    cross = d.filter(pl.col("date") == latest)
    hist = d.filter(pl.col("date") < latest)

    # 近 1 日动量 = 最新收盘 / 前收 - 1
    cross = cross.with_columns(
        pl.when(pl.col("prev_close") > 0)
        .then(pl.col("close") / pl.col("prev_close") - 1.0)
        .otherwise(None)
        .alias("mom_1d")
    )
    # 近 5 日动量: 5 日前收盘
    mom5 = (
        d.group_by("symbol", maintain_order=True)
        .agg(pl.col("close").sort_by("date").reverse().head(6).alias("_c6"))
    )
    cross = cross.join(
        mom5.with_columns(
            pl.when(pl.col("_c6").list.len() >= 6)
            .then(pl.col("_c6").list.last() / pl.col("_c6").list.first() - 1.0)
            .otherwise(None)
            .alias("mom_5d")
        ).select(["symbol", "mom_5d"]),
        on="symbol", how="left",
    )

    # 量比 = 最新成交量 / 前 n 日均量
    avg_vol = (
        hist.group_by("symbol")
        .agg(pl.col("volume").mean().alias("_avg_vol"))
    )
    cross = cross.join(avg_vol, on="symbol", how="left").with_columns(
        pl.when(pl.col("_avg_vol").is_not_null() & (pl.col("_avg_vol") > 0))
        .then(pl.col("volume") / pl.col("_avg_vol"))
        .otherwise(None)
        .alias("vol_ratio")
    ).drop("_avg_vol")

    return cross.select(["symbol", "mom_1d", "mom_5d", "vol_ratio", "amount", "close", "prev_close"])


def _minute_features(minute: pl.DataFrame) -> pl.DataFrame:
    """从分钟线聚合每 symbol 的日内微观结构特征 (最新交易日)。

    返回一行一 symbol: symbol/intraday_vol/vwap_bias/close_pos/amplitude/n_bars。
    """
    if minute.is_empty():
        return pl.DataFrame()
    df = minute.drop_nulls(subset=["close"]).filter(
        (pl.col("close") > 0) & pl.col("close").is_finite()
    )
    if df.is_empty():
        return pl.DataFrame()

    # 日内波动率 = 分钟对数收益标准差 (年化代理, 仅用于截面排序)
    df = df.sort(["symbol", "datetime"]).with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("_mret")
    )
    intraday_vol = df.group_by("symbol").agg(
        pl.col("_mret").std(ddof=1).alias("intraday_vol")
    )

    # VWAP 偏离 = 收盘 / VWAP - 1 (成交量加权)
    vwap = df.group_by("symbol").agg(
        (pl.col("close") * pl.col("volume")).sum().alias("_pv"),
        pl.col("volume").sum().alias("_v"),
        pl.col("close").sort_by("datetime").last().alias("_close"),
    ).with_columns(
        pl.when(pl.col("_v") > 0).then(pl.col("_pv") / pl.col("_v")).otherwise(None).alias("_vwap")
    ).with_columns(
        pl.when(pl.col("_vwap") > 0).then(pl.col("_close") / pl.col("_vwap") - 1.0).otherwise(None).alias("vwap_bias")
    )

    # 收盘位置 = (收盘 - 当日最低) / (当日最高 - 当日最低) ∈ [0,1]
    hl = df.group_by("symbol").agg(
        pl.col("high").max().alias("_high"),
        pl.col("low").min().alias("_low"),
        pl.col("close").sort_by("datetime").last().alias("_close2"),
        pl.len().alias("n_bars"),
    ).with_columns(
        pl.when(pl.col("_high") > pl.col("_low"))
        .then((pl.col("_close2") - pl.col("_low")) / (pl.col("_high") - pl.col("_low")))
        .otherwise(0.5)
        .alias("close_pos"),
        pl.when(pl.col("_low") > 0).then(pl.col("_high") / pl.col("_low") - 1.0).otherwise(None).alias("amplitude"),
    )

    out = (
        intraday_vol
        .join(vwap.select(["symbol", "vwap_bias"]), on="symbol", how="left")
        .join(hl.select(["symbol", "close_pos", "amplitude", "n_bars"]), on="symbol", how="left")
    )
    return out


def build_intraday_features(
    daily: pl.DataFrame,
    minute: pl.DataFrame,
    *,
    min_amount: float = INTRADAY_DEFAULTS["min_amount"],
) -> pl.DataFrame:
    """合成中高频特征面板 (每 symbol 一行, 7 因子 + 元信息)。

    返回列: symbol/mom_1d/mom_5d/vol_ratio/amount/intraday_vol/vwap_bias/close_pos/
           amplitude/n_bars/close/prev_close。已按流动性门槛过滤。
    """
    df = _daily_features(daily)
    if df.is_empty():
        return df
    mf = _minute_features(minute)
    if not mf.is_empty():
        df = df.join(mf, on="symbol", how="left")
    # 流动性过滤 + 基础有效性过滤
    df = df.filter(
        pl.col("amount").cast(pl.Float64).fill_null(0.0) >= min_amount
    ).filter(
        pl.col("close") > 0
    )
    return df


def _zscore(x: np.ndarray) -> np.ndarray:
    """截面 z-score (去均值 / 标准差), 防御空/常值。"""
    x = np.asarray(x, dtype=np.float64)
    if x.size == 0:
        return x
    mu = np.nanmean(x)
    sd = np.nanstd(x)
    if sd < 1e-12:
        return np.zeros_like(x)
    return (x - mu) / sd


def score_intraday(
    features: pl.DataFrame,
    *,
    weights: dict[str, float] = INTRADAY_WEIGHTS,
) -> pl.DataFrame:
    """多维打分: 各因子截面 z-score 标准化 → 加权合成 composite_score。

    正权重因子取 z-score, 负权重因子取 -z-score (波动率反向), 缺失填 0 (中性)。
    """
    if features.is_empty():
        return features
    out = features
    score_parts: dict[str, np.ndarray] = {}
    for name, w in weights.items():
        if name not in out.columns:
            continue
        col = out[name].to_numpy()
        z = _zscore(col)
        z = np.nan_to_num(z, nan=0.0, posinf=0.0, neginf=0.0)
        score_parts[name] = w * z
    if not score_parts:
        out = out.with_columns(pl.lit(0.0).alias("composite_score"))
    else:
        total = np.zeros(out.height)
        for w_z in score_parts.values():
            total += w_z
        out = out.with_columns(pl.Series("composite_score", total))
    return out


def kelly_position_from_trades(
    trades_ret: np.ndarray,
    *,
    fraction: float = 0.5,
) -> dict:
    """从历史交易收益序列算单资产 Kelly 仓位比例 f*。

    trades_ret: 该标的过去短周期交易的收益率序列 (正=盈利, 负=亏损)。
    返回 {win_prob, avg_win, avg_loss, b, f_star}。
    f* = p - (1-p)/b 可能为负 (edge 不足), 语义是「edge 强弱」而非「绝对仓位」:
    组合层用 f* 做入选标的之间的相对配权倾斜 (见 allocate_positions)。
    """
    trades_ret = np.asarray(trades_ret, dtype=np.float64).ravel()
    trades_ret = trades_ret[~np.isnan(trades_ret)]
    empty = {"win_prob": 0.0, "avg_win": 0.0, "avg_loss": 0.0, "b": 0.0, "f_star": 0.0}
    if trades_ret.size < 5:
        return empty
    wins = trades_ret[trades_ret > 0]
    losses = trades_ret[trades_ret <= 0]
    win_prob = wins.size / trades_ret.size
    avg_win = float(wins.mean()) if wins.size else 0.0
    avg_loss = float(-losses.mean()) if losses.size else 0.0
    if avg_win <= 0 or avg_loss <= 0 or win_prob <= 0:
        return {"win_prob": round(win_prob, 4), "avg_win": round(avg_win, 6),
                "avg_loss": round(avg_loss, 6), "b": 0.0, "f_star": 0.0}
    b = avg_win / avg_loss
    f_star = win_prob - (1.0 - win_prob) / b  # 全 Kelly (未 fractional), 保留符号
    return {
        "win_prob": round(win_prob, 4),
        "avg_win": round(avg_win, 6),
        "avg_loss": round(avg_loss, 6),
        "b": round(b, 4),
        "f_star": round(f_star, 6),
    }


def allocate_positions(
    f_stars: list[float],
    *,
    base_weight: float,
    max_position: float = 0.15,
    min_position: float = 0.01,
    tilt_gain: float = 3.0,
) -> np.ndarray:
    """等权基准 + Kelly edge 倾斜的仓位分配 (入选标的之间相对配权)。

    入选标的本已由综合评分选出, 故每个都有基础仓位 base_weight; Kelly f* 的符号
    与大小决定「加仓/减仓」的倾斜幅度:
      raw_i = base_weight × (1 + tanh(f*_i · gain))
    f* = 0 (无 edge) → 不偏; f* > 0 → 加仓; f* < 0 → 减仓。

    用二分水注法求解水位 λ 使 Σ min(max_position, raw_i·λ) = target, 其中
    target = min(1, n·max_position)。这样同时保证:
      - 每票 ≤ max_position (单票风控上限)
      - 总仓位 = target (n·max_position ≥ 1 时满仓, 否则留现金)
      - edge 强的票 (raw 大) 分得更多

    返回仓位向量 (Σ = target, 每个 ≤ max_position, ≥ min_position)。
    """
    f = np.asarray(f_stars, dtype=np.float64)
    n = f.size
    if n == 0:
        return np.array([])
    tilt = np.tanh(f * tilt_gain)          # ∈ (-1, 1), 零 edge 为 0
    raw = base_weight * (1.0 + tilt)
    raw = np.maximum(raw, min_position)    # 软下限 (入选标的至少给最小仓位)
    if raw.sum() <= 1e-12:
        return np.full(n, 1.0 / n)

    target = min(1.0, n * max_position)
    # 二分求水位 λ 使 Σ min(max_position, raw_i·λ) = target
    lo, hi = 0.0, 1.0
    while np.minimum(max_position, raw * hi).sum() < target:
        hi *= 2.0
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if np.minimum(max_position, raw * mid).sum() < target:
            lo = mid
        else:
            hi = mid
    lam = hi
    return np.minimum(max_position, raw * lam)


def _symbol_short_returns(daily: pl.DataFrame, symbol: str, n: int = 20) -> np.ndarray:
    """某 symbol 近 n 个交易日的日收益序列 (供 Kelly 胜率/盈亏比估计)。"""
    s = daily.filter(pl.col("symbol") == symbol).sort("date")
    if s.height < 2:
        return np.array([])
    rets = (s["close"] / s["close"].shift(1) - 1.0).drop_nulls().to_numpy()
    return rets[-n:]


def _garch_vol_filter(minute: pl.DataFrame, symbol: str) -> dict:
    """单标的分钟级条件波动率 (GARCH(1,1))。

    返回 {cond_vol_last, vol_median, ratio, scale}。cond_vol_last 为绝对条件波动
    (分钟收益 std), ratio = cond_vol / 样本绝对收益中位数 (时序自比), scale 由
    横截面缩放决定 (见 cross_section_vol_scale), 单标的此处恒为 1.0。
    """
    s = minute.filter(pl.col("symbol") == symbol).sort("datetime")
    if s.height < 30:
        return {"cond_vol_last": None, "vol_median": None, "ratio": None, "scale": 1.0}
    rets = (s["close"] / s["close"].shift(1) - 1.0).drop_nulls().to_numpy()
    if rets.size < 30:
        return {"cond_vol_last": None, "vol_median": None, "ratio": None, "scale": 1.0}
    try:
        from app.quant.garch import fit_garch
        fit = fit_garch(rets)
        last = float(fit["cond_vol"][-1])
    except Exception:  # noqa: BLE001
        last = float(np.std(rets))
    median = float(np.median(np.abs(rets)))
    ratio = last / median if median > 1e-12 else 1.0
    return {"cond_vol_last": round(last, 6), "vol_median": round(median, 6),
            "ratio": round(ratio, 4), "scale": 1.0}


def cross_section_vol_scale(
    cond_vols: list[float | None],
    *,
    vol_multiple: float = INTRADAY_DEFAULTS["vol_multiple"],
) -> list[float]:
    """横截面波动过滤: 相对全市场中位数波动率, 过高标的线性降仓到 0。

    条件波动 ≤ 中位数 → scale=1 (不惩罚, 低波动反而更好);
    条件波动 ≥ vol_multiple × 中位数 → scale=0 (波动过大, 风险预算归零);
    之间线性插值。缺失 (None) 视为中位数 (scale=1 不惩罚)。
    """
    valid = [v for v in cond_vols if v is not None]
    if not valid:
        return [1.0] * len(cond_vols)
    median = float(np.median(valid))
    if median <= 1e-12:
        return [1.0] * len(cond_vols)
    scales: list[float] = []
    for v in cond_vols:
        if v is None:
            scales.append(1.0)
            continue
        ratio = v / median
        if ratio <= 1.0:
            scales.append(1.0)
        elif ratio >= vol_multiple:
            scales.append(0.0)
        else:
            scales.append(1.0 - (ratio - 1.0) / (vol_multiple - 1.0))
    return scales


def market_regime(minute: pl.DataFrame, n_states: int = 3) -> dict:
    """全市场分钟收益的 HMM 隐状态识别 → 当前市场状态 (上涨/震荡/下跌)。

    用全市场每分钟等权收益序列拟合 HMM, 返回当前状态 + 各状态均值 + 建议杠杆系数。
    """
    if minute.is_empty():
        return {"state": "unknown", "state_idx": -1, "means": [], "leverage": 1.0, "note": "无分钟数据"}
    # 全市场每分钟等权收益
    mkt = (
        minute.drop_nulls(subset=["close"])
        .filter(pl.col("close") > 0)
        .sort(["symbol", "datetime"])
        .with_columns((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("_r"))
        .drop_nulls(subset=["_r"])
        .group_by("datetime")
        .agg(pl.col("_r").mean().alias("mkt_ret"))
        .sort("datetime")
    )
    if mkt.height < 30:
        return {"state": "unknown", "state_idx": -1, "means": [], "leverage": 1.0, "note": "分钟样本不足"}
    obs = mkt["mkt_ret"].to_numpy()
    try:
        from app.quant.hmm import fit_hmm, predict_state
        model = fit_hmm(obs, n_states=n_states, seed=42)
        state_idx = predict_state(obs, model)
        means = [round(float(m), 6) for m in model["means_"]]
    except Exception:  # noqa: BLE001
        return {"state": "unknown", "state_idx": -1, "means": [], "leverage": 1.0, "note": "HMM 拟合失败"}
    # 状态按均值升序: 0=最弱(下跌), 最高=最强(上涨)
    labels = ["下跌", "震荡", "上涨"]
    label = labels[state_idx] if state_idx < len(labels) else "震荡"
    # 建议杠杆: 上涨状态可加仓, 下跌状态降杠杆
    leverage = {0: 0.5, 1: 0.8, 2: 1.0}.get(state_idx, 1.0)
    return {
        "state": label,
        "state_idx": int(state_idx),
        "means": means,
        "leverage": leverage,
        "n_states": n_states,
    }


def produce_intraday_candidates(
    data_dir: Path,
    *,
    lookback_days: int = INTRADAY_DEFAULTS["lookback_days"],
    top_n: int = INTRADAY_DEFAULTS["top_n"],
    kelly_fraction: float = INTRADAY_DEFAULTS["kelly_fraction"],
    max_position: float = INTRADAY_DEFAULTS["max_position"],
    min_amount: float = INTRADAY_DEFAULTS["min_amount"],
    weights: dict[str, float] = INTRADAY_WEIGHTS,
) -> dict[str, Any]:
    """中高频标的产出主入口。

    返回 {
      data_date, regime (HMM), candidates (top N 标的 + 仓位 + 诊断),
      params, note
    }
    """
    data_dir = Path(data_dir)
    daily = load_daily_window(data_dir, lookback_days)
    if daily.is_empty():
        return {"data_date": None, "regime": {}, "candidates": [], "params": {}, "note": "无日线数据"}

    latest = _latest_daily_partition(data_dir)
    minute = load_minute_partition(data_dir, latest or "") if latest else pl.DataFrame()

    features = build_intraday_features(daily, minute, min_amount=min_amount)
    if features.is_empty():
        return {"data_date": latest, "regime": {}, "candidates": [], "params": {}, "note": "无满足流动性门槛的标的"}

    features = score_intraday(features, weights=weights)

    # 量比上限过滤 (排除异常放量爆炒)
    features = features.filter(
        pl.col("vol_ratio").fill_null(1.0) <= INTRADAY_DEFAULTS["max_vol_ratio"]
    )

    ranked = features.sort("composite_score", descending=True, nulls_last=True)
    top = ranked.head(top_n)

    # HMM 市场择时
    regime = market_regime(minute) if not minute.is_empty() else {"state": "unknown", "leverage": 1.0}
    regime_leverage = float(regime.get("leverage", 1.0))

    # ── 逐标的算 Kelly edge 与 GARCH 条件波动率 ──
    rows = list(top.iter_rows(named=True))
    kelly_edges: list[float] = []
    cond_vols: list[float | None] = []
    diag: list[dict] = []
    for row in rows:
        sym = row["symbol"]
        rets = _symbol_short_returns(daily, sym, n=lookback_days)
        kelly = kelly_position_from_trades(rets)
        garch = _garch_vol_filter(minute, sym) if not minute.is_empty() else {"cond_vol_last": None, "ratio": None}
        kelly_edges.append(kelly["f_star"])
        cond_vols.append(garch.get("cond_vol_last"))
        diag.append({"symbol": sym, "row": row, "kelly": kelly, "garch": garch})

    # ── 横截面波动过滤: 相对全市场中位数, 波动过高标的降仓 ──
    vol_scales = cross_section_vol_scale(cond_vols)

    # ── 等权基准 + Kelly 倾斜 → 相对仓位 ──
    base_weight = 1.0 / max(len(rows), 1)
    raw_pos = allocate_positions(
        kelly_edges, base_weight=base_weight,
        max_position=max_position, min_position=0.005,
    )
    # 总仓位预算: 市场下跌状态整体降杠杆 (不满仓)
    gross_budget = regime_leverage
    positions = raw_pos * gross_budget

    # GARCH 横截面波动缩放作用于最终仓位 (风险预算: 波动过高 → 再降)
    positions = positions * np.asarray(vol_scales, dtype=np.float64)

    candidates: list[dict] = []
    for i, d in enumerate(diag):
        row, kelly, garch = d["row"], d["kelly"], d["garch"]
        candidates.append({
            "symbol": d["symbol"],
            "score": round(float(row["composite_score"]), 4),
            "close": round(float(row["close"]), 4),
            "prev_close": round(float(row.get("prev_close") or 0.0), 4),
            "mom_1d": round(float(row["mom_1d"] or 0.0), 6),
            "mom_5d": round(float(row["mom_5d"] or 0.0), 6),
            "vol_ratio": round(float(row["vol_ratio"] or 0.0), 4),
            "intraday_vol": round(float(row["intraday_vol"] or 0.0), 6) if row.get("intraday_vol") is not None else None,
            "vwap_bias": round(float(row["vwap_bias"] or 0.0), 6) if row.get("vwap_bias") is not None else None,
            "close_pos": round(float(row["close_pos"] or 0.0), 4) if row.get("close_pos") is not None else None,
            "win_prob": kelly["win_prob"],
            "kelly_f": kelly["f_star"],
            "cond_vol": garch.get("cond_vol_last"),
            "vol_scale": round(vol_scales[i], 4),
            "position": round(float(positions[i]), 6),
        })

    return {
        "data_date": latest,
        "regime": regime,
        "gross_budget": round(float(gross_budget), 4),
        "candidates": candidates,
        "params": {
            "lookback_days": lookback_days, "top_n": top_n, "kelly_fraction": kelly_fraction,
            "max_position": max_position, "min_amount": min_amount,
        },
        "note": (
            f"中高频标的: 7 因子微观结构打分 (动量/量比/流动性/波动率/VWAP/收盘位置) "
            f"截面 z-score 加权 → top {top_n} 入池 → 等权基准 + 单资产 Kelly edge 倾斜配权 "
            f"→ GARCH 波动风险缩放 → HMM 市场择时总仓位预算。纯多头, 短周期 (1~5 日) 换仓口径。"
        ),
    }
