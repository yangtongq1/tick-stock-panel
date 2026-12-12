"""回补东财「个股人气排名历史」到 timeseries 分区。

数据源: 本地 aksource /stock_rank_history (东财 emappdata getHisList +
getHisProfileList, 每股约 120 日历日历史, 覆盖全市场 SZ/SH)。

落盘布局 (与 ext_data timeseries 约定一致):
  data/ext_data/ext_stock_rank_history/timeseries/date=YYYY-MM-DD/part.parquet
  每行 = {symbol, code, rank, new_uid_rate, old_uid_rate}
  rank=1 最热; new_uid_rate/old_uid_rate 为东财粉丝结构 (新晋/铁杆, %)。

用法 (在项目根 tick-stock-panel 下):
  backend/.venv/Scripts/python.exe backend/scripts/backfill_stock_rank.py
      [--workers 8] [--limit N] [--force] [--skip-profile]

幂等: 已存在的非最新交易日分区默认跳过; 最新交易日 (今日) 每次覆盖刷新。
--force 强制重写全部目标分区 (重跑回补)。
"""
from __future__ import annotations

import argparse
import glob
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx
import polars as pl

REPO = Path(__file__).resolve().parents[2]          # tick-stock-panel
DATA = REPO / "data"
AKSOURCE = "http://127.0.0.1:3021"
CONFIG_ID = "ext_stock_rank_history"
OUT_DIR = DATA / "ext_data" / CONFIG_ID / "timeseries"

_local = threading.local()


def _client() -> httpx.Client:
    c = getattr(_local, "c", None)
    if c is None:
        c = httpx.Client(timeout=20.0, trust_env=False)
        _local.c = c
    return c


def load_universe(limit: int | None = None) -> list[str]:
    """从最新日K分区取全市场股票池 (仅 SZ/SH, 与 alpha191 口径一致)。

    排除 .BJ (北交所): 东财 emappdata 人气榜不覆盖北交所 (getHisList 对其返回空),
    且北交所涨跌幅规则不同, 与主流因子池口径不一致。
    """
    parts = sorted(glob.glob(str(DATA / "kline_daily" / "date=*" / "part.parquet")))
    if not parts:
        sys.exit("未找到 kline_daily 分区 — 请先同步日K")
    df = pl.read_parquet(parts[-1], columns=["symbol"])
    syms = sorted(df["symbol"].unique().to_list())
    syms = [s for s in syms if not s.endswith(".BJ")]
    if limit:
        syms = syms[:limit]
    return syms


def trading_days() -> list[str]:
    """本地交易日历 (kline_daily/date=* 目录名, 升序)。"""
    days = sorted(
        Path(d).name.split("=", 1)[1]
        for d in glob.glob(str(DATA / "kline_daily" / "date=*"))
        if "=" in Path(d).name
    )
    return days


def fetch_history(symbol: str) -> tuple[str, list[dict], list[dict]]:
    """GET aksource /stock_rank_history, 返回 (symbol, rank_history, profile_history)。"""
    for attempt in range(3):
        try:
            r = _client().get(f"{AKSOURCE}/stock_rank_history", params={"symbol": symbol})
            r.raise_for_status()
            d = r.json()
            return symbol, d.get("rank_history") or [], d.get("profile_history") or []
        except Exception:  # noqa: BLE001 — 重试后仍失败则返回空, 不中断全量
            if attempt < 2:
                time.sleep(0.3)
    return symbol, [], []


def _symbol_code(symbol: str) -> str:
    return symbol.split(".", 1)[0]


def _existing_symbols() -> dict[str, set[str]]:
    """读取已落盘分区 → {day: {symbol,...}} (损坏/缺失分区返回空集)。"""
    out: dict[str, set[str]] = {}
    for d in glob.glob(str(OUT_DIR / "date=*")):
        day = Path(d).name.split("=", 1)[1]
        p = OUT_DIR / Path(d).name / "part.parquet"
        if p.exists():
            try:
                out[day] = set(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())
            except Exception:  # noqa: BLE001
                out[day] = set()
    return out


def run(workers: int, limit: int | None, force: bool, skip_profile: bool) -> dict:
    universe = load_universe(limit)
    days = trading_days()
    days_set = set(days)
    existing = _existing_symbols()

    # 需要抓取的 symbol:
    #   - 无任何分区 → 全量
    #   - 有新交易日 (kline_daily 里比最新已落盘日更新的交易日) → 全量 (需当日排名)
    #   - 否则 → 只补漏 (不在最新分区中的股票)
    if force:
        to_fetch = universe
    elif not existing:
        to_fetch = universe
    else:
        latest_existing = max(existing.keys())
        landed = existing[latest_existing]
        has_new_day = any(d > latest_existing for d in days)
        if has_new_day:
            to_fetch = universe
        else:
            to_fetch = [s for s in universe if s not in landed]

    print(f"[backfill_stock_rank] universe={len(universe)} trading_days={len(days)} "
          f"existing_partitions={len(existing)} to_fetch={len(to_fetch)} force={force} workers={workers}")

    # 逐股抓取 (并发), 收集 (symbol, date, rank, new_uid_rate, old_uid_rate)
    flat: dict[str, dict[str, dict]] = {}  # date -> symbol -> values
    ok = fail = 0
    t0 = time.time()

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_history, s): s for s in to_fetch}
        for i, fut in enumerate(as_completed(futs), 1):
            sym, rh, ph = fut.result()
            if not rh:
                fail += 1
                continue
            ok += 1
            # profile 历史按日期索引
            prof = {p["date"]: p for p in ph} if not skip_profile else {}
            for it in rh:
                day = it.get("date")
                if not day or day not in days_set:
                    continue  # 只落交易日 (与日K对齐, 供 IC 用 next_ret)
                row = flat.setdefault(day, {})
                vals: dict = {"rank": int(it.get("rank") or 0)}
                if prof and day in prof:
                    vals["new_uid_rate"] = prof[day].get("new_uid_rate")
                    vals["old_uid_rate"] = prof[day].get("old_uid_rate")
                else:
                    vals["new_uid_rate"] = None
                    vals["old_uid_rate"] = None
                row[sym] = vals
            if i % 500 == 0 or i == len(to_fetch):
                print(f"  fetched {i}/{len(to_fetch)} (ok={ok} fail={fail}) "
                      f"elapsed={time.time()-t0:.0f}s", flush=True)

    # 逐日合并写: 新抓到但分区缺失的 symbol 追加进已有分区; 分区不存在则新建。
    written = merged = skipped = 0
    for day in days:
        rows = flat.get(day)
        if not rows:
            continue
        recs = [
            {
                "symbol": sym,
                "code": _symbol_code(sym),
                "rank": v["rank"],
                "new_uid_rate": v.get("new_uid_rate"),
                "old_uid_rate": v.get("old_uid_rate"),
            }
            for sym, v in rows.items()
        ]
        part_dir = OUT_DIR / f"date={day}"
        part_path = part_dir / "part.parquet"

        if not force and day in existing:
            # 只追加该分区缺失的 symbol (幂等补漏)
            missing = [r for r in recs if r["symbol"] not in existing[day]]
            if not missing:
                skipped += 1
                continue
            base = pl.read_parquet(part_path)
            add = pl.DataFrame(missing, schema=base.schema)
            out_df = pl.concat([base, add], how="vertical")
            out_df.write_parquet(part_path)
            merged += 1
        else:
            part_dir.mkdir(parents=True, exist_ok=True)
            pl.DataFrame(recs, schema={
                "symbol": pl.String, "code": pl.String, "rank": pl.Int64,
                "new_uid_rate": pl.Float64, "old_uid_rate": pl.Float64,
            }).write_parquet(part_path)
            written += 1

    return {
        "universe": len(universe),
        "to_fetch": len(to_fetch),
        "ok_symbols": ok,
        "failed_symbols": fail,
        "days_with_data": len(flat),
        "partitions_written": written,
        "partitions_merged": merged,
        "partitions_skipped": skipped,
        "elapsed_s": round(time.time() - t0, 1),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=None, help="仅回补前 N 只 (冒烟/调试)")
    ap.add_argument("--force", action="store_true", help="重写全部目标分区 (含已存在的)")
    ap.add_argument("--skip-profile", action="store_true", help="不抓粉丝结构 (getHisProfileList)")
    args = ap.parse_args()
    result = run(args.workers, args.limit, args.force, args.skip_profile)
    print("\n[backfill_stock_rank] 完成:", result)


if __name__ == "__main__":
    main()
