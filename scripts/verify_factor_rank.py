"""factor_rank 内存优化的一致性验证脚本。

复现 factor_rank 的 performance + rank 核心计算，输出 metrics 与净值 checksum，
供「改前 vs 改后」逐字段 diff。独立于后端进程，直接构造 engine。

用法:
    python scripts/verify_factor_rank.py performance [days]
    python scripts/verify_factor_rank.py rank [limit]
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.tickflow.repository import DataStore, KlineRepository
from app.backtest.engine import BacktestEngine
from app.backtest.factor import FactorBacktestService, FactorBatchConfig
from app.api.factor_rank import (
    _all_factor_names,
    _add_beta_60d,
    _compute_scores,
    _resolve_weights,
    DEFAULT_PRESET,
)


def _load(day_offset_days: int, warmup_bars: int) -> pl.DataFrame:
    store = DataStore(ROOT / "data")
    engine = BacktestEngine(KlineRepository(store))
    svc = FactorBacktestService(engine)
    names = _all_factor_names()
    today = date(2026, 12, 2)
    start = today - timedelta(days=day_offset_days)
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    return svc._load_factor_panel(config, names, warmup_bars=warmup_bars)


def _md5(obj) -> str:
    return hashlib.md5(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def performance(days: int = 120, long_pct: float = 0.10, preset: str | None = None) -> None:
    weights = _resolve_weights(preset)
    start_offset = int(days * 2.5) + 60
    panel = _load(start_offset, warmup_bars=60)
    if panel.is_empty() or "close" not in panel.columns:
        print(json.dumps({"error": "empty panel"}))
        return

    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )
    panel = _add_beta_60d(panel)
    panel = _compute_scores(panel, weights, by_date=True)

    panel = panel.select(["symbol", "date", "composite_score", "next_ret"])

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

    ls = daily["ls_ret"].to_numpy()
    mkt = daily["mkt_ret"].to_numpy()
    dates = daily["date"].to_list()

    nav = np.cumprod(1.0 + ls)
    nav_norm = (nav / nav[0]).tolist()
    bench = np.cumprod(1.0 + mkt)
    bench_norm = (bench / bench[0]).tolist()

    mkt_var = float(np.var(mkt, ddof=1))
    beta = float(np.cov(ls, mkt, ddof=1)[0, 1] / mkt_var) if mkt_var > 1e-12 else 0.0
    alpha_annual = float((np.mean(ls) - beta * np.mean(mkt)) * 252.0)
    ls_std = float(np.std(ls, ddof=1))
    sharpe = float(np.mean(ls) / ls_std * np.sqrt(252.0)) if ls_std > 1e-12 else 0.0
    annual_return = float(np.mean(ls) * 252.0)
    peak = np.maximum.accumulate(nav)
    max_dd = float(np.min((nav - peak) / peak))

    metrics = {
        "alpha_annual": round(alpha_annual, 6),
        "beta": round(beta, 6),
        "sharpe": round(sharpe, 6),
        "annual_return": round(annual_return, 6),
        "total_return": round(float(nav[-1] - 1.0), 6),
        "max_drawdown": round(max_dd, 6),
        "days": int(daily.height),
    }
    out = {
        "metrics": metrics,
        "nav_md5": _md5([round(float(v), 8) for v in nav_norm]),
        "bench_md5": _md5([round(float(v), 8) for v in bench_norm]),
        "ls_ret_md5": _md5([round(float(v), 8) for v in ls.tolist()]),
        "dates_md5": _md5([str(d) for d in dates]),
        "panel_rows": int(panel.height),
        "panel_cols": int(panel.width),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def rank(limit: int = 100, preset: str | None = None) -> None:
    weights = _resolve_weights(preset)
    panel = _load(0, warmup_bars=60)
    if panel.is_empty():
        print(json.dumps({"error": "empty panel"}))
        return

    panel = _add_beta_60d(panel)
    latest_date = panel["date"].max()
    cross = panel.filter(pl.col("date") == latest_date).unique(subset=["symbol"], keep="last")
    cross = _compute_scores(cross, weights)

    cross = cross.sort(
        ["composite_score", "turnover_rate"], descending=[True, True], nulls_last=True,
    ).with_row_index("rank", offset=1)

    cols = ["rank", "symbol", "composite_score", "turnover_rate", "momentum_20d",
            "roe_latest", "revenue_yoy_latest", "net_income_yoy_latest"]
    rows = cross.head(limit).select(cols).to_dicts()
    out = {
        "data_date": str(latest_date),
        "rows_md5": _md5(rows),
        "top5": rows[:5],
        "panel_rows": int(panel.height),
        "panel_cols": int(panel.width),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "performance"
    if cmd == "rank":
        rank(int(sys.argv[2]) if len(sys.argv) > 2 else 100)
    else:
        performance(int(sys.argv[2]) if len(sys.argv) > 2 else 120)
