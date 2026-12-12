"""股吧人气历史因子 IC 验证 (临时脚本)。

逐日截面 Pearson IC = corr(factor_t, next_ret), next_ret = close.shift(-1)/close - 1。
因子来自 ext_stock_rank_history timeseries 分区 (全市场人气排名历史, 约 80 交易日)。

用法:
    ./.venv/Scripts/python.exe scripts/guba_rank_ic_check.py
"""
from __future__ import annotations

import glob
import sys
import time

import numpy as np
import polars as pl

sys.path.insert(0, ".")


def load_panel() -> pl.DataFrame:
    """kline_daily_enriched → symbol/date/close, 算 next_ret。"""
    files = sorted(glob.glob("../data/kline_daily_enriched/date=*/part.parquet"))
    df = pl.scan_parquet(files).select(["symbol", "date", "close"]).sort(["symbol", "date"]).collect()
    df = df.with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )
    return df


def ic_series(frame: pl.DataFrame, factor_col: str) -> np.ndarray:
    """逐日截面 Pearson IC = corr(factor, next_ret)。"""
    sub = frame.filter(pl.col("next_ret").is_not_null() & pl.col(factor_col).is_not_null())
    if sub.height == 0:
        return np.array([])
    dx = pl.col(factor_col) - pl.col(factor_col).mean()
    dy = pl.col("next_ret") - pl.col("next_ret").mean()
    cov = (dx * dy).mean()
    vx = (dx * dx).mean()
    vy = (dy * dy).mean()
    ic = sub.group_by("date").agg((cov / (vx.sqrt() * vy.sqrt())).alias("ic"))
    arr = ic["ic"].to_numpy()
    return arr[np.isfinite(arr)]


def main() -> None:
    from app.strategy.guba_sentiment import (
        guba_history_metadata,
        load_guba_history,
    )

    t0 = time.time()
    hist = load_guba_history("../data")
    print(f"[load guba history] {hist.shape} in {time.time()-t0:.1f}s", flush=True)
    if hist.is_empty():
        print("无历史分区 — 请先运行 backfill_stock_rank.py")
        return

    # date 对齐: guba date 是字符串, kline date 是 Date
    panel = load_panel()
    panel = panel.with_columns(pl.col("date").cast(pl.Utf8).alias("date_s"))
    hist = hist.with_columns(pl.col("date").cast(pl.Utf8).alias("date_s"))

    merged = panel.join(
        hist.drop("date"),
        on=["symbol", "date_s"],
        how="inner",
    )
    print(f"[join] panel x guba -> {merged.shape} rows, "
          f"{merged['symbol'].n_unique()} symbols x {merged['date_s'].n_unique()} days", flush=True)

    meta = {m["name"]: m for m in guba_history_metadata()}
    results = []
    for m in guba_history_metadata():
        col = m["name"]
        if col not in merged.columns:
            results.append({"name": col, "dir": m["direction"], "raw_ic": None,
                            "ic_mean": None, "ic_ir": None, "ic_pos": None, "obs": 0})
            continue
        direction = m["direction"]
        sign = 1.0 if direction == "normal" else -1.0
        s = ic_series(merged, col)
        if s.size >= 20:
            aligned = s * sign
            mean = float(np.mean(aligned))
            std = float(np.std(aligned, ddof=1))
            ir = mean / std if std > 1e-12 else 0.0
            pos = float((aligned > 0).mean())
            raw_mean = float(np.mean(s))
            results.append({
                "name": col, "dir": direction, "raw_ic": round(raw_mean, 6),
                "ic_mean": round(mean, 6), "ic_std": round(std, 6),
                "ic_ir": round(ir, 4), "ic_pos": round(pos, 4),
                "match": (raw_mean > 0) == (sign > 0), "obs": int(s.size),
            })
        else:
            results.append({"name": col, "dir": direction, "raw_ic": None,
                            "ic_mean": None, "ic_ir": None, "ic_pos": None, "obs": int(s.size)})

    print(f"\n===== 股吧人气历史因子 IC (方向对齐后, 总耗时 {time.time()-t0:.1f}s) =====", flush=True)
    print(f"{'name':<20} {'dir':<8} {'raw_ic':>9} {'ic_mean':>9} {'ic_std':>9} {'ic_ir':>8} {'ic_pos':>8} {'match':>6} {'obs':>5}", flush=True)
    for r in results:
        f = lambda v: v if v is not None else float("nan")
        print(f"{r['name']:<20} {r['dir']:<8} {f(r['raw_ic']):>9.4f} {f(r['ic_mean']):>9.4f} "
              f"{f(r['ic_std']):>9.4f} {f(r['ic_ir']):>8.3f} {f(r['ic_pos']):>8.3f} "
              f"{str(r['match']):>6} {r['obs']:>5}", flush=True)

    valid = [r for r in results if r["ic_ir"] is not None]
    matched = [r for r in valid if r["match"]]
    strong = [r for r in valid if abs(r["ic_ir"]) >= 0.2]
    print(f"\n|IC_IR|>=0.2 的有效因子 {len(strong)} 个", flush=True)
    if valid:
        print(f"方向一致的因子 {len(matched)}/{len(valid)} ({len(matched)/len(valid)*100:.1f}%)", flush=True)


if __name__ == "__main__":
    main()
