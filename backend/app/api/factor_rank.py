"""多因子量化投研排名 API。

复用 FactorBacktestService 加载全市场因子面板（动量/量价/财务三组），
对每个因子做截面 z-score 标准化，反向因子取负号，三大类等权加权，
输出综合得分排名，并支持行业分组过滤。
"""
from __future__ import annotations

from datetime import timedelta

import polars as pl
from fastapi import APIRouter, HTTPException, Query, Request

from app.market_time import cn_today

router = APIRouter(prefix="/api/factor-rank", tags=["factor-rank"])

# 8 风格因子（参考 Barra CNE5：动量/质量/成长/价值/规模/低波动/流动性/技术）
STYLE_FACTORS: list[tuple[str, list[str]]] = [
    ("动量", ["change_pct", "momentum_20d", "momentum_60d", "momentum_120d", "rsi_14"]),
    ("质量", ["roe_latest", "gross_margin_latest", "net_margin_latest", "debt_ratio_latest"]),
    ("成长", ["revenue_yoy_latest", "net_income_yoy_latest"]),
    ("价值", ["pb_latest", "ep_latest"]),
    ("规模", ["log_float_mv"]),
    ("低波动", ["annual_vol_20d", "amplitude", "atr_14", "beta_60d"]),
    ("流动性", ["turnover_rate", "vol_ratio_5d"]),
    ("技术", ["rsi_6", "rsi_24", "kdj_k", "kdj_d"]),
]

# 动态合成因子（z-score 前由基础因子算出）：盈利收益率 EP = ROE / PB
DYNAMIC_FACTORS: dict[str, str] = {"ep_latest": "roe_latest / pb_latest"}

# 滚动回归动态因子（需历史 close 序列，见 _add_beta_60d）
ROLLING_FACTORS: frozenset[str] = frozenset({"beta_60d"})

# 反向因子（数值越小越优）：z-score 后取负号
REVERSE_FACTORS = {
    "debt_ratio_latest", "pb_latest", "log_float_mv", "annual_vol_20d",
    "amplitude", "atr_14", "turnover_rate", "vol_ratio_5d", "beta_60d",
}

# 多套权重方案（风格间加权、风格内等权；权重和 = 1.0）
WEIGHT_PRESETS: dict[str, dict[str, float]] = {
    "均衡": {"动量": 0.15, "质量": 0.15, "成长": 0.15, "价值": 0.15, "规模": 0.10, "低波动": 0.10, "流动性": 0.10, "技术": 0.10},
    "动量成长": {"动量": 0.25, "成长": 0.25, "质量": 0.10, "价值": 0.10, "规模": 0.05, "低波动": 0.05, "流动性": 0.10, "技术": 0.10},
    "价值质量": {"质量": 0.25, "价值": 0.25, "成长": 0.10, "动量": 0.10, "规模": 0.10, "低波动": 0.10, "流动性": 0.05, "技术": 0.05},
    "低波防御": {"低波动": 0.25, "质量": 0.20, "流动性": 0.15, "价值": 0.10, "规模": 0.10, "动量": 0.10, "成长": 0.05, "技术": 0.05},
    "等权": {s: 0.125 for s, _ in STYLE_FACTORS},
}

DEFAULT_PRESET = "均衡"


def _all_factor_names() -> list[str]:
    """返回需要从面板加载的基础因子名（动态合成 ep_latest 与滚动 beta_60d 除外）。"""
    names = [f for _, factors in STYLE_FACTORS for f in factors]
    return [f for f in names if f not in DYNAMIC_FACTORS and f not in ROLLING_FACTORS]


def _add_beta_60d(panel: pl.DataFrame) -> pl.DataFrame:
    """算 60 日滚动 Beta（个股日收益 vs 全市场等权日收益的回归斜率）。

    用滚动均值组合手算协方差/方差（polars 无 rolling_cov）：
      Cov = E[ri*rm] - E[ri]*E[rm], Var = E[rm^2] - E[rm]^2, Beta = Cov/Var。
    """
    w = 60
    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close") / pl.col("close").shift(1) - 1).over("symbol").alias("_ret")
    )
    mkt = panel.group_by("date").agg(pl.col("_ret").mean().alias("_mkt"))
    panel = panel.join(mkt, on="date", how="left").sort(["symbol", "date"])
    panel = panel.with_columns(
        [
            pl.col("_ret").rolling_mean(w).over("symbol").alias("_rm_i"),
            pl.col("_mkt").rolling_mean(w).over("symbol").alias("_rm_m"),
            (pl.col("_ret") * pl.col("_mkt")).rolling_mean(w).over("symbol").alias("_rm_im"),
            (pl.col("_mkt") * pl.col("_mkt")).rolling_mean(w).over("symbol").alias("_rm_m2"),
        ]
    )
    denom = pl.col("_rm_m2") - pl.col("_rm_m") * pl.col("_rm_m")
    return panel.with_columns(
        ((pl.col("_rm_im") - pl.col("_rm_i") * pl.col("_rm_m")) / denom).alias("beta_60d")
    ).drop(["_ret", "_mkt", "_rm_i", "_rm_m", "_rm_im", "_rm_m2"])


def _resolve_weights(preset: str | None) -> dict[str, float]:
    """按方案名解析权重（未知方案回退默认）。"""
    return WEIGHT_PRESETS.get(preset or DEFAULT_PRESET, WEIGHT_PRESETS[DEFAULT_PRESET])


def _load_panel(request: Request) -> pl.DataFrame:
    from app.api.backtest import _get_engine
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig

    today = cn_today()
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=today, end=today, asset_type="stock",
    )
    return FactorBacktestService(_get_engine(request))._load_factor_panel(
        config, names, warmup_bars=60,
    )


def _load_industry_map(request: Request) -> pl.DataFrame:
    """读同花顺行业归属，返回 symbol -> industry 两列。"""
    from app.api.backtest import _get_engine

    engine = _get_engine(request)
    repo = getattr(engine, "repo", None)
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    if data_dir is None:
        return pl.DataFrame()
    path = data_dir / "ext_data" / "ext_hy_ths" / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    df = pl.read_parquet(path)
    if "symbol" not in df.columns or "所属同花顺行业" not in df.columns:
        return pl.DataFrame()
    return df.select(
        [pl.col("symbol"), pl.col("所属同花顺行业").alias("industry")]
    ).unique(subset=["symbol"], keep="last")


def _load_name_map(request: Request) -> pl.DataFrame:
    """读 instruments 股票名称与归属，返回 symbol/name/_is_bj/_is_st 列。"""
    from app.api.backtest import _get_engine

    engine = _get_engine(request)
    repo = getattr(engine, "repo", None)
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    if data_dir is None:
        return pl.DataFrame()
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return pl.DataFrame()
    df = pl.read_parquet(path)
    if "symbol" not in df.columns or "name" not in df.columns:
        return pl.DataFrame()
    return df.select(
        [
            pl.col("symbol"),
            pl.col("name"),
            # 北交所：8/4/92 开头
            pl.col("symbol").str.contains(r"^(8|4|92)").alias("_is_bj"),
            # ST 股：名称含 ST（不区分大小写）
            pl.col("name").str.to_uppercase().str.contains("ST").alias("_is_st"),
        ]
    ).unique(subset=["symbol"], keep="last")


def _compute_scores(
    df: pl.DataFrame, weights: dict[str, float], *, by_date: bool = False,
) -> pl.DataFrame:
    """z-score 标准化 + 动态合成因子 + 风格加权，附加 _score_{风格} 与 composite_score 列。

    by_date=False: 全表截面（单日排名）；by_date=True: 按 date 分组截面（历史绩效回测）。
    """
    # 动态合成因子（盈利收益率 EP = ROE / PB）
    if DYNAMIC_FACTORS:
        df = df.with_columns((pl.col("roe_latest") / pl.col("pb_latest")).alias("ep_latest"))

    z_cols: list[str] = []
    for _, factors in STYLE_FACTORS:
        for f in factors:
            z = f"_z_{f}"
            if by_date:
                expr = (pl.col(f) - pl.col(f).mean().over("date")) / pl.col(f).std().over("date")
            else:
                expr = (pl.col(f) - pl.col(f).mean()) / pl.col(f).std()
            df = df.with_columns(expr.alias(z))
            if f in REVERSE_FACTORS:
                df = df.with_columns((-pl.col(z)).alias(z))
            z_cols.append(z)

    for style, factors in STYLE_FACTORS:
        scol = f"_score_{style}"
        df = df.with_columns(pl.mean_horizontal([pl.col(f"_z_{f}") for f in factors]).alias(scol))
        df = df.with_columns(pl.when(pl.col(scol).is_null()).then(0.0).otherwise(pl.col(scol)).alias(scol))

    composite = pl.lit(0.0)
    for style, _ in STYLE_FACTORS:
        composite = composite + pl.col(f"_score_{style}") * weights.get(style, 0.0)
    return df.with_columns(composite.alias("composite_score")).drop(z_cols)


def _build_cross_section(request: Request, preset: str | None = None) -> tuple[pl.DataFrame, str]:
    """加载最新截面，附加因子 z-score、风格得分、综合得分与行业。"""
    panel = _load_panel(request)
    if panel.is_empty():
        raise HTTPException(status_code=400, detail="当前无可用因子数据")

    # 算 60 日滚动 Beta（需历史 close 序列，在切当日截面之前）
    panel = _add_beta_60d(panel)

    latest_date = panel["date"].max()
    cross = panel.filter(pl.col("date") == latest_date).unique(subset=["symbol"], keep="last")

    weights = _resolve_weights(preset)
    cross = _compute_scores(cross, weights)

    # 财务覆盖标记（供前端提示哪些票财务缺失）
    cross = cross.with_columns(
        pl.col("roe_latest").is_not_null().alias("has_financial")
    )

    # 附加行业
    industry_map = _load_industry_map(request)
    if not industry_map.is_empty():
        cross = cross.join(industry_map, on="symbol", how="left")

    # 附加股票名称与归属标记
    name_map = _load_name_map(request)
    if not name_map.is_empty():
        cross = cross.join(name_map, on="symbol", how="left")

    # 剔除北交所与 ST 股（用户要求：投研排名只看沪深正常股）
    cross = cross.filter(
        (~pl.col("_is_bj").fill_null(False)) & (~pl.col("_is_st").fill_null(False))
    )

    return cross, str(latest_date)


@router.get("/rank")
def factor_rank(
    request: Request,
    industry: str | None = Query(default=None, description="行业过滤（同花顺行业名）"),
    limit: int = Query(default=100, ge=1, le=6000),
    preset: str | None = Query(default=None, description="权重方案（见 /presets）"),
):
    weights = _resolve_weights(preset)
    cross, data_date = _build_cross_section(request, preset)

    # 综合得分排名（null 得分的排最后）
    cross = cross.sort(
        ["composite_score", "turnover_rate"],
        descending=[True, True],
        nulls_last=True,
    ).with_row_index("rank", offset=1)

    if industry:
        cross = cross.filter(pl.col("industry") == industry)

    style_names = [s for s, _ in STYLE_FACTORS]
    cols = [
        "rank", "symbol", "name", "composite_score", "industry",
        "change_pct", "turnover_rate", "momentum_20d",
        "roe_latest", "revenue_yoy_latest", "net_income_yoy_latest",
        "has_financial",
        *[f"_score_{s}" for s in style_names],
    ]
    rows = cross.head(limit).select(cols).to_dicts()
    return {
        "data_date": data_date, "count": len(rows), "rows": rows,
        "weights": weights, "preset": preset or DEFAULT_PRESET,
    }


@router.get("/presets")
def list_presets():
    """返回所有权重方案（供前端下拉切换）。"""
    return {"presets": WEIGHT_PRESETS, "default": DEFAULT_PRESET, "styles": [s for s, _ in STYLE_FACTORS]}


@router.get("/industries")
def list_industries(request: Request):
    """返回有数据的行业列表（供前端分组下拉）。"""
    industry_map = _load_industry_map(request)
    if industry_map.is_empty():
        return {"industries": []}
    industries = (
        industry_map.filter(pl.col("industry").is_not_null())
        .group_by("industry")
        .len()
        .sort("len", descending=True)
        .get_column("industry")
        .to_list()
    )
    return {"industries": industries}


@router.get("/performance")
def factor_performance(
    request: Request,
    days: int = Query(default=120, ge=30, le=500, description="回看交易日数"),
    long_pct: float = Query(default=0.10, ge=0.05, le=0.50, description="做多/做空比例"),
    preset: str | None = Query(default=None, description="权重方案（见 /presets）"),
):
    """多空市场中性组合绩效: Alpha(超额)/Beta(市场敞口)/Sharpe(夏普) + 净值曲线。

    每日按综合分截面排序, 做多 top long_pct%、做空 bottom long_pct%(市场中性,
    对冲掉大盘 Beta), T 日选股持有 T+1 日收益。基准 = 全市场等权日收益。
    """
    from app.api.backtest import _get_engine
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig
    import numpy as np

    weights = _resolve_weights(preset)

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)  # warmup 余量, 末尾只取 days 个交易日

    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)

    empty = {"nav": [], "benchmark": [], "metrics": {}, "weights": weights, "preset": preset or DEFAULT_PRESET}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    # 每股票下日收益 (T 日收盘选股, T+1 日持有)
    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )

    # 60 日滚动 Beta + 截面 z-score + 风格加权（按 date 分组）
    panel = _add_beta_60d(panel)
    panel = _compute_scores(panel, weights, by_date=True)

    # 原始因子列在 z-score 之后不再需要，只留排名/聚合所需列（纯裁剪，结果逐位不变，
    # 降 group_by 聚合阶段的中间副本内存）。
    panel = panel.select(["symbol", "date", "composite_score", "next_ret"])

    # 每日截面排名, 标记 top(做多) / bottom(做空)
    panel = panel.with_columns(
        [
            pl.col("composite_score").rank(method="ordinal", descending=True).over("date").alias("_rank"),
            pl.len().over("date").alias("_cnt"),
        ]
    ).with_columns(
        pl.when(pl.col("_rank") <= (pl.col("_cnt") * long_pct).floor())
        .then(1.0)
        .when(pl.col("_rank") > (pl.col("_cnt") * (1.0 - long_pct)).floor())
        .then(-1.0)
        .otherwise(None)
        .alias("_side")
    )

    # 多头/空头/市场 每日平均收益
    long_daily = panel.filter(pl.col("_side") == 1.0).group_by("date").agg(pl.col("next_ret").mean().alias("long_ret"))
    short_daily = panel.filter(pl.col("_side") == -1.0).group_by("date").agg(pl.col("next_ret").mean().alias("short_ret"))
    mkt_daily = panel.group_by("date").agg(pl.col("next_ret").mean().alias("mkt_ret"))

    daily = (
        long_daily.join(short_daily, on="date", how="inner")
        .join(mkt_daily, on="date", how="inner")
        .with_columns((pl.col("long_ret") - pl.col("short_ret")).alias("ls_ret"))
        .sort("date")
        .drop_nulls(subset=["ls_ret", "mkt_ret"])
    ).tail(days)

    if daily.height < 20:
        return empty

    ls = daily["ls_ret"].to_numpy()
    mkt = daily["mkt_ret"].to_numpy()
    dates = daily["date"].to_list()

    nav = np.cumprod(1.0 + ls)
    nav_norm = nav / nav[0]

    # Alpha / Beta (CAPM: ls = alpha + beta * mkt + eps)
    mkt_var = float(np.var(mkt, ddof=1))
    beta = float(np.cov(ls, mkt, ddof=1)[0, 1] / mkt_var) if mkt_var > 1e-12 else 0.0
    alpha_annual = float((np.mean(ls) - beta * np.mean(mkt)) * 252.0)

    ls_std = float(np.std(ls, ddof=1))
    sharpe = float(np.mean(ls) / ls_std * np.sqrt(252.0)) if ls_std > 1e-12 else 0.0
    annual_return = float(np.mean(ls) * 252.0)

    peak = np.maximum.accumulate(nav)
    max_dd = float(np.min((nav - peak) / peak))

    metrics = {
        "alpha_annual": round(alpha_annual, 4),
        "beta": round(beta, 4),
        "sharpe": round(sharpe, 4),
        "annual_return": round(annual_return, 4),
        "total_return": round(float(nav[-1] - 1.0), 4),
        "max_drawdown": round(max_dd, 4),
        "days": int(daily.height),
    }

    nav_series = [{"date": str(d), "value": round(float(v), 4)} for d, v in zip(dates, nav_norm)]
    bench = np.cumprod(1.0 + mkt)
    bench_norm = bench / bench[0]
    benchmark = [{"date": str(d), "value": round(float(v), 4)} for d, v in zip(dates, bench_norm)]

    return {"nav": nav_series, "benchmark": benchmark, "metrics": metrics, "weights": weights, "preset": preset or DEFAULT_PRESET}
