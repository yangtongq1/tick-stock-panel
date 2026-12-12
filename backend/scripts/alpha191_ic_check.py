"""Alpha191 真实数据 IC 验证 (临时脚本)。

分批计算 191 因子 (仅 #30 stub 跳过), 逐日截面 Pearson IC = corr(factor_t, next_ret),
按方向映射 (normal=正向, reverse=负向) 对齐后汇总 ic_mean / ic_std / ic_ir / ic_pos,
并校验方向一致性 (raw ic 符号是否与声明方向相符)。每批计算后立即释放因子列以控制内存。

用法:
    ./.venv/Scripts/python.exe scripts/alpha191_ic_check.py [--sample N] [--ids a,b,c]
"""
from __future__ import annotations

import argparse
import glob
import sys
import time

import numpy as np
import polars as pl

sys.path.insert(0, ".")


def load_panel(sample: int | None = None) -> pl.DataFrame:
    files = sorted(glob.glob("../data/kline_daily_enriched/date=*/part.parquet"))
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    df = pl.scan_parquet(files).select(cols).sort(["symbol", "date"]).collect()
    if sample is not None and sample > 0 and df["symbol"].n_unique() > sample:
        symbols = df["symbol"].unique().sort().head(sample).to_list()
        df = df.filter(pl.col("symbol").is_in(symbols))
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
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=None, help="股票采样数 (默认全量)")
    ap.add_argument("--ids", type=str, default=None, help="逗号分隔的因子 id 子集")
    ap.add_argument("--calibrate", type=str, default=None,
                    help="输出方向校准 JSON 到指定路径 (默认不写)")
    ap.add_argument("--min-abs-ic", type=float, default=0.003,
                    help="方向校准最小 |raw_ic| 阈值, 低于此值保持声明方向并标记 uncertain")
    args = ap.parse_args()

    from app.strategy.alpha191 import ALPHA191, _STUB, compute_alpha191

    t0 = time.time()
    frame = load_panel(args.sample)
    print(f"[load] {frame.shape} in {time.time()-t0:.1f}s", flush=True)

    frame = frame.with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )
    base_cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount",
                 "turnover_rate", "next_ret"]

    ids = sorted(fid for fid in ALPHA191 if fid not in _STUB)
    if args.ids:
        ids = [int(x) for x in args.ids.split(",") if x.strip().isdigit()]
        ids = [fid for fid in ids if fid in ALPHA191 and fid not in _STUB]

    results = []
    batch = 10
    for i in range(0, len(ids), batch):
        chunk = ids[i:i + batch]
        t1 = time.time()
        sub = frame.select(base_cols)
        out = compute_alpha191(sub, factor_ids=chunk)
        factor_cols = [c for c in out.columns if c.startswith("alpha191")]
        for c in factor_cols:
            fid = int(c.split("_")[-1])
            direction = ALPHA191[fid]["direction"]
            sign = 1.0 if direction == "normal" else -1.0
            s = ic_series(out, c)
            if s.size >= 20:
                aligned = s * sign
                mean = float(np.mean(aligned))
                std = float(np.std(aligned, ddof=1))
                ir = mean / std if std > 1e-12 else 0.0
                pos = float((aligned > 0).mean())
                raw_mean = float(np.mean(s))
                match = (raw_mean > 0) == (sign > 0)
                results.append({
                    "id": fid, "name": c, "dir": direction,
                    "raw_ic": round(raw_mean, 6),
                    "ic_mean": round(mean, 6),
                    "ic_std": round(std, 6),
                    "ic_ir": round(ir, 4),
                    "ic_pos": round(pos, 4),
                    "match": match, "obs": int(s.size),
                })
            else:
                results.append({
                    "id": fid, "name": c, "dir": direction,
                    "raw_ic": None, "ic_mean": None, "ic_std": None,
                    "ic_ir": None, "ic_pos": None, "match": None, "obs": int(s.size),
                })
        print(f"[batch {i//batch+1}] {chunk[0]}..{chunk[-1]} computed+ic in {time.time()-t1:.1f}s", flush=True)

    results.sort(key=lambda r: (r["ic_ir"] is None, -(r["ic_ir"] or 0.0)))
    print(f"\n===== Alpha191 IC 排名 (方向对齐后按 IC_IR 降序, 共 {len(results)} 因子, 总耗时 {time.time()-t0:.1f}s) =====", flush=True)
    print(f"{'id':>4} {'name':<14} {'dir':<8} {'raw_ic':>9} {'ic_mean':>9} {'ic_std':>9} {'ic_ir':>8} {'ic_pos':>8} {'match':>6} {'obs':>5}", flush=True)
    for r in results:
        def f(v):
            return v if v is not None else float("nan")
        print(f"{r['id']:>4} {r['name']:<14} {r['dir']:<8} {f(r['raw_ic']):>9.4f} {f(r['ic_mean']):>9.4f} "
              f"{f(r['ic_std']):>9.4f} {f(r['ic_ir']):>8.3f} {f(r['ic_pos']):>8.3f} "
              f"{str(r['match']):>6} {r['obs']:>5}", flush=True)

    valid = [r for r in results if r["ic_ir"] is not None]
    strong = [r for r in valid if abs(r["ic_ir"]) >= 0.2]
    matched = [r for r in valid if r["match"]]
    print(f"\n|IC_IR|>=0.2 的有效因子 {len(strong)} 个", flush=True)
    print(f"方向一致的因子 {len(matched)}/{len(valid)} ({len(matched)/len(valid)*100:.1f}%)", flush=True)

    # ── 方向校准 ──
    # empirical_direction = 按 raw_ic 符号翻转; |raw_ic| 低于阈值时保持声明方向 (uncertain)
    calibration: dict = {}
    flipped = 0
    uncertain = 0
    for r in results:
        if r["raw_ic"] is None:
            continue
        declared = r["dir"]
        raw = r["raw_ic"]
        if abs(raw) < args.min_abs_ic:
            empirical = declared
            uncertain += 1
        else:
            empirical = "normal" if raw > 0 else "reverse"
            if empirical != declared:
                flipped += 1
        calibration[str(r["id"])] = {
            "declared": declared,
            "empirical": empirical,
            "raw_ic_mean": raw,
            "ic_ir": r["ic_ir"],
            "obs": r["obs"],
            "flipped": empirical != declared,
            "uncertain": abs(raw) < args.min_abs_ic,
        }

    print(f"\n===== 方向校准 (min|raw_ic|={args.min_abs_ic}) =====", flush=True)
    print(f"翻转 {flipped} 个, 保持 uncertain {uncertain} 个 (共 {len(calibration)} 个有 IC 的因子)", flush=True)

    if args.calibrate:
        import json

        with open(args.calibrate, "w", encoding="utf-8") as fh:
            json.dump({
                "source": "alpha191_ic_check",
                "universe": f"{frame['symbol'].n_unique()} symbols x {frame['date'].n_unique()} trading days",
                "label": "next_ret (close.shift(-1)/close - 1)",
                "min_abs_ic": args.min_abs_ic,
                "factors": calibration,
            }, fh, ensure_ascii=False, indent=2)
        print(f"[calibrate] written to {args.calibrate}", flush=True)


if __name__ == "__main__":
    main()
