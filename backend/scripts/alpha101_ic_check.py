"""Alpha101 真实数据 IC 验证 (临时脚本)。

分批计算 101 因子, 逐日截面 Pearson IC = corr(factor_t, next_ret), 汇总
ic_mean / ic_std / ic_ir / ic_pos, 打印排名。每批计算后立即释放因子列以控制内存。
"""
from __future__ import annotations

import glob
import sys
import time

import numpy as np
import polars as pl

sys.path.insert(0, ".")


def load_panel() -> pl.DataFrame:
    files = sorted(glob.glob("../data/kline_daily_enriched/date=*/part.parquet"))
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    df = pl.scan_parquet(files).select(cols).sort(["symbol", "date"]).collect()
    ind = pl.read_parquet("../data/ext_data/ext_hy_ths/part.parquet")
    if "symbol" in ind.columns and "所属同花顺行业" in ind.columns:
        ind = ind.select([pl.col("symbol"), pl.col("所属同花顺行业").alias("industry")]).unique(subset=["symbol"], keep="last")
        df = df.join(ind, on="symbol", how="left")
    return df


def ic_series(frame: pl.DataFrame, factor_col: str) -> np.ndarray:
    """逐日截面 Pearson IC = corr(factor, next_ret)。"""
    if "next_ret" not in frame.columns:
        frame = frame.with_columns(
            (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
        )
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
    from app.strategy.alpha101 import ALPHA101, compute_alpha101

    t0 = time.time()
    frame = load_panel()
    print(f"[load] {frame.shape} in {time.time()-t0:.1f}s", flush=True)

    frame = frame.with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )
    # 只保留基础列 + next_ret (计算时因子会附加)
    base_cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount",
                 "turnover_rate", "industry", "next_ret"]

    ids = sorted(ALPHA101)
    results = []
    batch = 15
    for i in range(0, len(ids), batch):
        chunk = ids[i:i + batch]
        t1 = time.time()
        sub = frame.select(base_cols)
        out = compute_alpha101(sub, factor_ids=chunk)
        factor_cols = [c for c in out.columns if c.startswith("alpha101")]
        for c in factor_cols:
            s = ic_series(out, c)
            if s.size >= 20:
                mean = float(np.mean(s))
                std = float(np.std(s, ddof=1))
                ir = mean / std if std > 1e-12 else 0.0
                pos = float((s > 0).mean())
                results.append({
                    "id": int(c.split("_")[-1]),
                    "name": c,
                    "ic_mean": round(mean, 6),
                    "ic_std": round(std, 6),
                    "ic_ir": round(ir, 4),
                    "ic_pos": round(pos, 4),
                    "obs": int(s.size),
                })
            else:
                results.append({
                    "id": int(c.split("_")[-1]), "name": c,
                    "ic_mean": None, "ic_std": None, "ic_ir": None, "ic_pos": None, "obs": int(s.size),
                })
        print(f"[batch {i//batch+1}] {chunk[0]}..{chunk[-1]} computed+ic in {time.time()-t1:.1f}s", flush=True)

    results.sort(key=lambda r: (r["ic_ir"] is None, -(r["ic_ir"] or 0.0)))
    print(f"\n===== Alpha101 IC 排名 (按 IC_IR 降序, 共 {len(results)} 因子, 总耗时 {time.time()-t0:.1f}s) =====", flush=True)
    print(f"{'id':>4} {'name':<14} {'ic_mean':>9} {'ic_std':>9} {'ic_ir':>8} {'ic_pos':>8} {'obs':>5}", flush=True)
    for r in results:
        ic_mean = r["ic_mean"] if r["ic_mean"] is not None else float("nan")
        ic_std = r["ic_std"] if r["ic_std"] is not None else float("nan")
        ic_ir = r["ic_ir"] if r["ic_ir"] is not None else float("nan")
        ic_pos = r["ic_pos"] if r["ic_pos"] is not None else float("nan")
        print(f"{r['id']:>4} {r['name']:<14} {ic_mean:>9.4f} {ic_std:>9.4f} {ic_ir:>8.3f} {ic_pos:>8.3f} {r['obs']:>5}", flush=True)

    top = [r for r in results if r["ic_ir"] is not None and abs(r["ic_ir"]) >= 0.2]
    print(f"\n|IC_IR|>=0.2 的有效因子 {len(top)} 个", flush=True)


if __name__ == "__main__":
    main()
