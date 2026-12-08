"""股东户数季频历史回补脚本。

与标准逐日回补 (backfill_history) 不同: 东财 F10 gdrs 数组一次返回各股约 10 期
季度历史 (无 date 参数回查旧快照), 故本脚本一次全市场拉取 → 按报告期 END_DATE
分组 → 复用 write_ext_parquet 落盘到 date=END_DATE 分区, 立即形成 ~2.5 年季频序列。

幂等: 已有分区会被 write_ext_parquet 的 merge 逻辑合并去重 (按 symbol 收敛)。
用法 (backend venv):
    backend/.venv/Scripts/python.exe backend/scripts/backfill_holder_history.py
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = BACKEND_DIR.parent / "data"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import httpx  # noqa: E402
import polars as pl  # noqa: E402

from app.services.ext_data import write_ext_parquet  # noqa: E402
from app.services.ext_presets import get_preset  # noqa: E402

AKSOURCE = "http://127.0.0.1:3021/holder_num_history"


def main() -> None:
    config = get_preset("ext_holder_num")
    if config is None:
        raise SystemExit("ext_holder_num 预设未找到")

    print(f"[1/3] 拉取全市场股东户数历史: {AKSOURCE}")
    with httpx.Client(trust_env=False, timeout=600.0) as client:
        r = client.get(AKSOURCE)
        r.raise_for_status()
        rows = (r.json() or {}).get("data") or []
    if not rows:
        raise SystemExit("aksource 返回空, 终止")
    print(f"      共 {len(rows)} 行 (symbol × 报告期)")

    df = pl.DataFrame(rows)
    # 补 code 列 (strip exchange) 与类型标准化
    if "symbol" in df.columns and "code" not in df.columns:
        df = df.with_columns(
            pl.col("symbol").str.split(".").list.first().alias("code")
        )
    # 数值列兜底转 float (aksource 可能给 int/str/null)
    for c in ("holder_num", "holder_num_chg", "avg_free_shares", "hold_focus"):
        if c in df.columns:
            df = df.with_columns(pl.col(c).cast(pl.Float64, strict=False))

    # 按报告期 END_DATE 分组落盘
    end_dates = sorted({d for d in df["end_date"].drop_nulls().to_list() if d})
    print(f"[2/3] 按报告期落盘: {len(end_dates)} 个分区 {end_dates[0]} ... {end_dates[-1]}")

    total = 0
    for d in end_dates:
        sub = df.filter(pl.col("end_date") == d)
        n = write_ext_parquet(
            sub, config, DATA_DIR,
            snapshot_date=date.fromisoformat(str(d)[:10]),
        )
        total += n
        print(f"      {d}: {n} 行")

    print(f"[3/3] 完成, 累计写入 {total} 行 → {DATA_DIR / 'ext_data' / 'ext_holder_num' / 'timeseries'}")


if __name__ == "__main__":
    main()
