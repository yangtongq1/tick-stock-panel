"""股吧人气指标因子库单元测试。

覆盖:
  - 目录完整性 (6 因子)
  - load_guba 从两张快照表正确合成 (热度分/带方向热度/多空比公式)
  - 缺表 fail-soft (返回空 DataFrame)
  - compute_guba_cross 截面 rank 归一化 + symbols 池过滤填中性
"""
from __future__ import annotations

import polars as pl
import pytest

from app.strategy.guba_sentiment import (
    GUBA_FACTORS,
    compute_guba_cross,
    compute_guba_history_cross,
    guba_history_metadata,
    guba_metadata,
    load_guba,
    load_guba_history,
)


def _write_hot_rank(tmp_path) -> None:
    root = tmp_path / "ext_data" / "ext_hot_rank"
    root.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["S1", "S2", "S3"],
        "rank": [1, 50, 100],
        "rank_change": [5, 0, -3],
        "rank_change_hist": [10, -2, -70],
        "change_pct": [0.05, -0.03, 0.0],
        "name": ["A", "B", "C"],
        "code": ["1", "2", "3"],
    }).write_parquet(root / "part.parquet")


def _write_sentiment(tmp_path) -> None:
    root = tmp_path / "ext_data" / "ext_guba_sentiment"
    root.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["S1", "S3"],
        "name": ["A", "C"],
        "sentiment_score": [0.4, -0.6],
        "bull_count": [7, 2],
        "bear_count": [3, 8],
        "post_count": [30, 30],
        "code": ["1", "3"],
    }).write_parquet(root / "part.parquet")


# ---------------------------------------------------------------------------
# 目录完整性
# ---------------------------------------------------------------------------
def test_catalog_has_6_factors():
    assert len(GUBA_FACTORS) == 6
    expected = {
        "guba_hot_rank", "guba_hot_rank_change", "guba_hot_rank_hist",
        "guba_hot_directional", "guba_sentiment", "guba_bull_bear_ratio",
    }
    assert set(GUBA_FACTORS) == expected


def test_metadata_shape():
    meta = guba_metadata()
    assert len(meta) == 6
    first = meta[0]
    assert set(first) == {"name", "label", "formula", "direction", "description"}
    assert first["name"] == "guba_hot_rank"
    assert all(m["direction"] == "normal" for m in meta)


# ---------------------------------------------------------------------------
# 合成正确性
# ---------------------------------------------------------------------------
def test_load_guba_synthesizes(tmp_path):
    _write_hot_rank(tmp_path)
    _write_sentiment(tmp_path)
    df = load_guba(tmp_path)

    assert df["symbol"].sort().to_list() == ["S1", "S2", "S3"]

    # 热度分 (101-rank)/100
    hot = {r["symbol"]: r["guba_hot_rank"] for r in df.iter_rows(named=True)}
    assert abs(hot["S1"] - 1.0) < 1e-9      # rank=1 → 100/100
    assert abs(hot["S2"] - 0.51) < 1e-9     # rank=50 → 51/100
    assert abs(hot["S3"] - 0.01) < 1e-9     # rank=100 → 1/100

    # 带方向热度 = 热度 × sign(change_pct)
    d = {r["symbol"]: r["guba_hot_directional"] for r in df.iter_rows(named=True)}
    assert abs(d["S1"] - 1.0) < 1e-9        # 涨 → 正
    assert abs(d["S2"] - (-0.51)) < 1e-9    # 跌 → 负
    assert abs(d["S3"] - 0.0) < 1e-9        # 平 → 0

    # 多空比 (bull-bear)/(bull+bear); S2 无情绪数据 → null
    r = {row["symbol"]: row["guba_bull_bear_ratio"] for row in df.iter_rows(named=True)}
    assert abs(r["S1"] - 0.4) < 1e-9         # (7-3)/10
    assert abs(r["S3"] - (-0.6)) < 1e-9      # (2-8)/10
    assert r["S2"] is None


def test_load_guba_empty_when_missing(tmp_path):
    df = load_guba(tmp_path)
    assert df.is_empty()


def test_load_guba_partial_hot_only(tmp_path):
    _write_hot_rank(tmp_path)
    df = load_guba(tmp_path)
    assert "guba_hot_rank" in df.columns
    # 缺失表不补空列 (fail-soft 只返回存在的表)
    assert "guba_sentiment" not in df.columns
    assert df.height == 3


# ---------------------------------------------------------------------------
# 截面 rank
# ---------------------------------------------------------------------------
def test_compute_cross_rank(tmp_path):
    _write_hot_rank(tmp_path)
    _write_sentiment(tmp_path)
    df = compute_guba_cross(tmp_path)

    # 热度分越高 rank 越大: S1(1.0)>S2(0.51)>S3(0.01)
    s = df.sort("symbol")["guba_hot_rank_rank"].to_list()
    assert s == pytest.approx([1.0, 2.0 / 3, 1.0 / 3], abs=1e-9)


def test_compute_cross_symbol_pool_fills_neutral(tmp_path):
    _write_hot_rank(tmp_path)
    _write_sentiment(tmp_path)
    df = compute_guba_cross(tmp_path, symbols=["S1", "S2", "S3", "SX"])
    assert df.height == 4
    row = df.filter(pl.col("symbol") == "SX")
    assert row["guba_hot_rank"][0] is None
    # 缺失股票填中性 rank 0.5
    assert abs(row["guba_hot_rank_rank"][0] - 0.5) < 1e-9


def test_compute_cross_factor_subset(tmp_path):
    _write_hot_rank(tmp_path)
    df = compute_guba_cross(tmp_path, factor_names=["guba_hot_rank"])
    assert "guba_hot_rank" in df.columns
    assert "guba_hot_rank_change" not in df.columns


# ---------------------------------------------------------------------------
# 历史序列 (timeseries) — 全市场人气排名历史
# ---------------------------------------------------------------------------
def _write_rank_history(tmp_path, days=("2026-12-09", "2026-12-10")) -> None:
    root = tmp_path / "ext_data" / "ext_stock_rank_history" / "timeseries"
    for d in days:
        part = root / f"date={d}"
        part.mkdir(parents=True)
        pl.DataFrame({
            "symbol": ["S1", "S2", "S3"],
            "code": ["1", "2", "3"],
            "rank": [1, 50, 100],
            "new_uid_rate": [50.0, 40.0, 30.0],
            "old_uid_rate": [50.0, 60.0, 70.0],
        }).write_parquet(part / "part.parquet")


def test_history_metadata_has_4_factors():
    meta = guba_history_metadata()
    assert len(meta) == 4
    assert {m["name"] for m in meta} == {
        "guba_rank", "guba_hotness", "guba_new_uid_rate", "guba_old_uid_rate",
    }
    assert all(m["series"] == "timeseries" for m in meta)
    # 方向经实证校准: 人气是见顶反转指标 (越热次日收益越低)
    dirs = {m["name"]: m["direction"] for m in meta}
    assert dirs["guba_rank"] == "normal"          # rank 越大越冷越好
    assert dirs["guba_hotness"] == "reverse"      # 越热越差
    assert dirs["guba_new_uid_rate"] == "normal"  # 新粉涌入略涨
    assert dirs["guba_old_uid_rate"] == "reverse" # 铁杆占比高略跌


def test_load_guba_history_synthesizes_hotness(tmp_path):
    _write_rank_history(tmp_path)
    df = load_guba_history(tmp_path)
    assert df.height == 6  # 2 天 × 3 股
    assert set(df.columns) >= {"symbol", "date", "guba_rank", "guba_new_uid_rate", "guba_old_uid_rate", "guba_hotness"}

    # guba_hotness = 1 - rank/N, N=3
    hot = {r["symbol"]: r["guba_hotness"] for r in df.filter(pl.col("date") == "2026-12-10").iter_rows(named=True)}
    assert abs(hot["S1"] - (1 - 1 / 3)) < 1e-9
    assert abs(hot["S3"] - (1 - 100 / 3)) < 1e-9


def test_load_guba_history_date_filter(tmp_path):
    _write_rank_history(tmp_path)
    df = load_guba_history(tmp_path, start="2026-12-10")
    assert df["date"].unique().to_list() == ["2026-12-10"]
    df2 = load_guba_history(tmp_path, end="2026-12-09")
    assert df2["date"].unique().to_list() == ["2026-12-09"]


def test_load_guba_history_empty_when_missing(tmp_path):
    assert load_guba_history(tmp_path).is_empty()


def test_compute_history_cross_rank(tmp_path):
    _write_rank_history(tmp_path)
    df = compute_guba_history_cross(tmp_path)
    # guba_rank 越小越热 → 截面 rank 应该 S1(rank=1) 最小, S3(rank=100) 最大
    day = df.filter(pl.col("date") == "2026-12-10").sort("symbol")
    assert day["guba_rank_rank"].to_list() == pytest.approx([1 / 3, 2 / 3, 1.0], abs=1e-9)
    # guba_hotness 越大越热 → S1 最大
    assert day["guba_hotness_rank"].to_list() == pytest.approx([1.0, 2 / 3, 1 / 3], abs=1e-9)
