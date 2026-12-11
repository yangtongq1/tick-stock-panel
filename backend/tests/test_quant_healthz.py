"""healthz 深度自检端点辅助函数单元测试 — 分区日期解析 + parquet 行数统计。"""
import numpy as np
import polars as pl
import pytest

from app.api.factor_rank import _latest_partition_date, _parquet_rows


def _mkdir(p: "Path") -> None:
    p.mkdir(parents=True, exist_ok=True)


def test_latest_partition_date_picks_max(tmp_path):
    d = tmp_path / "kline_daily"
    for ds in ("2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"):
        _mkdir(d / f"date={ds}")
    # 混入一个非法分区名，应被跳过
    _mkdir(d / "date=not-a-date")
    got = _latest_partition_date(tmp_path, "kline_daily")
    assert got.isoformat() == "2026-12-11"


def test_latest_partition_date_missing_dir(tmp_path):
    assert _latest_partition_date(tmp_path, "kline_daily") is None
    assert _latest_partition_date(None, "kline_daily") is None


def test_latest_partition_date_empty_dir(tmp_path):
    _mkdir(tmp_path / "kline_daily")
    assert _latest_partition_date(tmp_path, "kline_daily") is None


def test_parquet_rows_counts(tmp_path):
    df = pl.DataFrame({"a": np.arange(100)})
    p = tmp_path / "part.parquet"
    df.write_parquet(p)
    assert _parquet_rows(p) == 100


def test_parquet_rows_missing(tmp_path):
    assert _parquet_rows(tmp_path / "nope.parquet") is None
    assert _parquet_rows(None) is None


def test_parquet_rows_empty(tmp_path):
    df = pl.DataFrame({"a": []})
    p = tmp_path / "empty.parquet"
    df.write_parquet(p)
    assert _parquet_rows(p) == 0
