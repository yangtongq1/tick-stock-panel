#!/usr/bin/env python3
"""财务数据缺口检测 + 补录 + 验证脚本。

用 backend venv python 运行（依赖 polars + app 包）:
    backend/.venv/Scripts/python.exe scripts/fix_financial.py check      # 只读检测缺口
    backend/.venv/Scripts/python.exe scripts/fix_financial.py sync       # 触发全表同步 (需后端 3018 在线)
    backend/.venv/Scripts/python.exe scripts/fix_financial.py fill-yoy   # 补算净利同比
    backend/.venv/Scripts/python.exe scripts/fix_financial.py run        # 检测 → 补录 → 补算 → 验证

目标标的池: 沪深股票，剔除北交所(8/4/92)、ST(名称含 ST)、转债(11/12)。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
sys.path.insert(0, str(ROOT / "backend"))

import polars as pl  # noqa: E402

FINANCIAL_TABLES = ("metrics", "income", "balance_sheet", "cash_flow", "shares")
BACKEND = "http://127.0.0.1:3018"


# ---------------------------------------------------------------------------
# 目标标的池
# ---------------------------------------------------------------------------
def load_target_universe() -> pl.DataFrame:
    """沪深股票，剔除北交所(8/4/92)、转债(11/12)、ST(名称含 ST)。"""
    path = DATA_DIR / "instruments" / "instruments.parquet"
    if not path.exists():
        print("[!] instruments 表不存在:", path)
        raise SystemExit(1)
    inst = pl.read_parquet(path)
    if "type" in inst.columns:
        inst = inst.filter(pl.col("type") == "stock")
    df = inst.filter(
        ~pl.col("symbol").str.contains(r"^(8|4|92)")
        & ~pl.col("symbol").str.contains(r"^(11|12)")
        & ~pl.col("name").fill_null("").str.to_uppercase().str.contains("ST")
    )
    return df


def covered_symbols(table: str) -> set[str]:
    path = DATA_DIR / "financials" / table / "part.parquet"
    if not path.exists():
        return set()
    try:
        df = pl.read_parquet(path, columns=["symbol"])
        return set(df["symbol"].to_list())
    except Exception:
        return set()


# ---------------------------------------------------------------------------
# 检测
# ---------------------------------------------------------------------------
def check() -> dict:
    target = load_target_universe()
    target_syms = set(target["symbol"].to_list())
    print(f"[check] 目标标的池(沪深, 除北交所/ST/转债): {len(target_syms)} 只")

    print("\n=== 各财务表覆盖缺口 ===")
    gaps: dict[str, int] = {}
    for table in FINANCIAL_TABLES:
        cov = covered_symbols(table)
        missing = target_syms - cov
        gaps[table] = len(missing)
        pct = len(cov & target_syms) / len(target_syms) * 100 if target_syms else 0
        print(f"  {table:<14} 覆盖 {len(cov & target_syms):>5} 缺失 {len(missing):>5}  (覆盖率 {pct:.1f}%)")

    # 净利同比缺失
    yoy_missing = 0
    yoy_total = 0
    mpath = DATA_DIR / "financials" / "metrics" / "part.parquet"
    if mpath.exists():
        m = pl.read_parquet(mpath)
        if "net_income_yoy" in m.columns and "period_end" in m.columns:
            latest = m.filter(pl.col("period_end") == m["period_end"].max())
            latest = latest.filter(pl.col("symbol").is_in(list(target_syms)))
            yoy_total = len(latest)
            yoy_missing = latest.filter(pl.col("net_income_yoy").is_null()).height
    print(f"\n=== 净利同比(net_income_yoy)缺失 ===")
    print(f"  最新期覆盖 {yoy_total} 只, 其中净利同比缺失 {yoy_missing} 只 ({yoy_missing / yoy_total * 100:.1f}%)" if yoy_total else "  metrics 无最新期数据")

    return {"gaps": gaps, "yoy_missing": yoy_missing}


# ---------------------------------------------------------------------------
# 补录 (HTTP API)
# ---------------------------------------------------------------------------
def sync() -> None:
    url = f"{BACKEND}/api/financials/sync/all"
    req = urllib.request.Request(url, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode())
        print(f"[sync] 触发: {data}")
    except Exception as e:
        print(f"[!] 触发同步失败 (后端 3018 是否在线?): {e}")
        raise SystemExit(1)

    # 轮询直到完成
    print("[sync] 轮询进度 (Ctrl+C 中断, 同步仍在后端继续)...")
    while True:
        try:
            with urllib.request.urlopen(f"{BACKEND}/api/financials/status", timeout=10) as resp:
                st = json.loads(resp.read().decode())
        except Exception as e:
            print(f"[!] 查询状态失败: {e}")
            time.sleep(10)
            continue
        if not st.get("syncing"):
            print("[sync] 同步完成")
            break
        tables = st.get("tables", {})
        line = "  ".join(f"{k}={v.get('symbols', 0)}" for k, v in tables.items())
        print(f"  [{time.strftime('%H:%M:%S')}] {line}")
        time.sleep(20)


# ---------------------------------------------------------------------------
# 补算净利同比
# ---------------------------------------------------------------------------
def fill_yoy() -> None:
    from app.services.financial_sync import _fill_net_income_yoy

    n = _fill_net_income_yoy(DATA_DIR)
    print(f"[fill-yoy] 补算净利同比: 填补 {n} 个缺失")
    if n == 0:
        print("          (无缺失或 income 表数据不足, 先跑 sync 补录 income)")


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="财务数据缺口检测 + 补录 + 验证")
    parser.add_argument(
        "cmd",
        nargs="?",
        default="run",
        choices=["check", "sync", "fill-yoy", "run"],
        help="check=只读检测 / sync=触发全表同步 / fill-yoy=补算净利同比 / run=一键(默认)",
    )
    args = parser.parse_args()

    if args.cmd == "check":
        check()
    elif args.cmd == "sync":
        sync()
    elif args.cmd == "fill-yoy":
        fill_yoy()
    else:  # run
        print("=" * 60)
        print("[run] ① 检测缺口")
        before = check()
        if not any(before["gaps"].values()) and before["yoy_missing"] == 0:
            print("\n[run] 无缺口, 无需补录。")
            return
        print("\n" + "=" * 60)
        print("[run] ② 补录 (全表同步)")
        sync()
        print("\n" + "=" * 60)
        print("[run] ③ 补算净利同比")
        fill_yoy()
        print("\n" + "=" * 60)
        print("[run] ④ 验证")
        after = check()
        print("\n[run] 完成。")


if __name__ == "__main__":
    main()
