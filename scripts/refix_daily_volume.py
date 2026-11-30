"""一次性: 用本地 aksource (腾讯 newfqkline 源) 重刷 kline_daily 指定日期分区。

背景 (2026-11-30):
- 库内量纲基准为手 (TickFlow), 但 aksource 新浪源写的是股 (volume 不换算),
  且 amount 恒 0 → 2026-11-13 起分区量纲错乱 + amount 全零。
- aksource 已切换腾讯 newfqkline 主源 (手量纲 + amount 元), 本脚本用其重刷。

用法: python refix_daily_volume.py 2026-11-13 2026-11-30 [data_dir]
直连 http://127.0.0.1:3021/daily, 100 只/批, merge-upsert 经 repository。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.tickflow.repository import DataStore, KlineRepository  # noqa: E402

AK_DAILY = "http://127.0.0.1:3021/daily"


def fetch_batch(symbols: list[str], start: str, end: str) -> list[dict]:
    req = urllib.request.Request(
        AK_DAILY,
        data=json.dumps({"symbols": symbols, "start_time": start, "end_time": end}).encode(),
        headers={"Content-Type": "application/json"},
    )
    body = urllib.request.urlopen(req, timeout=300).read().decode()
    d = json.loads(body)
    rows = d.get("data") or []
    if d.get("error"):
        print(f"  [warn] aksource error: {d['error'][:120]}")
    return rows


def main() -> None:
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    start, end = sys.argv[1], sys.argv[2]
    data_dir = sys.argv[3] if len(sys.argv) > 3 else "data"

    import polars as pl

    store = DataStore(data_dir)
    repo = KlineRepository(store)

    inst = pl.read_parquet(f"{data_dir}/instruments/instruments.parquet")
    symbols = [s for s in inst["symbol"].to_list() if s.endswith((".SH", ".SZ", ".BJ"))]
    print(f"universe: {len(symbols)}, window: {start} ~ {end}")

    total = 0
    t0 = time.time()
    for i in range(0, len(symbols), 100):
        batch = symbols[i:i + 100]
        rows = fetch_batch(batch, start, end)
        if rows:
            df = pl.DataFrame(rows)
            df = df.with_columns(pl.col("date").str.to_date("%Y-%m-%d", strict=False))
            df = df.drop_nulls(subset=["date"])
            if not df.is_empty():
                repo.append_daily(df)
                total += df.height
        if (i // 100) % 10 == 0 or i + 100 >= len(symbols):
            print(f"  batch {i // 100 + 1}/{(len(symbols) + 99) // 100}: +{len(rows)} rows (cum {total}) [{time.time() - t0:.0f}s]", flush=True)
        time.sleep(0.3)

    print(f"done: {total} rows in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
