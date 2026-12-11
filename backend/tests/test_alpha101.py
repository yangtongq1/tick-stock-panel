"""Alpha101 因子库单元测试 (P2)。

覆盖:
  - 目录完整性 (101 因子, 行业因子清单 19 个)
  - 非行业因子计算 (合成面板)
  - 行业中性化因子计算 (含 industry 列)
  - 缺 industry 列时行业因子 fail-soft 跳过
  - 基础因子数值正确性 (与 numpy 手算对比)
  - correlation 数值正确性 (分数窗口整数情形)
"""
from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from app.strategy.alpha101 import (
    ALPHA101,
    INDUSTRY_COL,
    _NEEDS_INDUSTRY,
    alpha101_metadata,
    compute_alpha101,
)

INDUSTRIES = ["银行", "医药", "电子", "食品", "机械"]


def _synthetic_panel(n_symbols: int = 10, n_days: int = 320, seed: int = 7, with_industry: bool = True) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    symbols = [f"S{i:02d}" for i in range(n_symbols)]
    rows = []
    for s in symbols:
        close = 100.0
        ind = INDUSTRIES[symbols.index(s) % len(INDUSTRIES)]
        for d in range(n_days):
            close = max(1.0, close * (1 + rng.normal(0.0005, 0.02)))
            opn = close * (1 + rng.normal(0, 0.005))
            high = max(opn, close) * (1 + abs(rng.normal(0, 0.006)))
            low = min(opn, close) * (1 - abs(rng.normal(0, 0.006)))
            volume = float(rng.integers(100_000, 2_000_000))
            vwap = close * (1 + rng.normal(0, 0.003))
            amount = vwap * volume * 100.0
            turnover = float(rng.uniform(0.5, 8.0))
            row = dict(
                symbol=s, date=d, open=opn, high=high, low=low, close=close,
                volume=volume, amount=amount, turnover_rate=turnover,
            )
            if with_industry:
                row["industry"] = ind
            rows.append(row)
    return pl.DataFrame(rows).sort(["symbol", "date"])


def _np_rank_over_date(frame: pl.DataFrame, values: np.ndarray) -> np.ndarray:
    dates = frame["date"].to_numpy()
    out = np.empty_like(values, dtype=float)
    for d in np.unique(dates):
        m = dates == d
        x = values[m]
        order = x.argsort().argsort() + 1.0
        out[m] = order / m.sum()
    return out


# ---------------------------------------------------------------------------
# 目录完整性
# ---------------------------------------------------------------------------
def test_catalog_has_101_factors():
    assert len(ALPHA101) == 101
    assert set(ALPHA101) == set(range(1, 102))


def test_needs_industry_count():
    assert len(_NEEDS_INDUSTRY) == 19
    assert _NEEDS_INDUSTRY <= set(ALPHA101)


def test_metadata_shape():
    meta = alpha101_metadata()
    assert len(meta) == 101
    first = meta[0]
    assert set(first) == {"id", "name", "formula", "needs_industry"}
    assert first["name"] == "alpha101_001"


# ---------------------------------------------------------------------------
# 计算正确性
# ---------------------------------------------------------------------------
def test_non_industry_factors_compute():
    frame = _synthetic_panel()
    ids = [1, 2, 3, 6, 7, 17, 41, 54, 61, 84, 101]
    out = compute_alpha101(frame, factor_ids=ids)
    for i in ids:
        col = f"alpha101_{i:03d}"
        assert col in out.columns, f"{col} 缺失"
        s = out[col].drop_nulls()
        assert s.len() > 0, f"{col} 全 null"
        assert s.is_finite().all(), f"{col} 含 inf/nan"


def test_all_factors_compute_with_industry():
    frame = _synthetic_panel(with_industry=True)
    out = compute_alpha101(frame, factor_ids=None)
    computed = {c for c in out.columns if c.startswith("alpha101")}
    missing = set(ALPHA101) - {int(c.split("_")[-1]) for c in computed}
    assert len(computed) == 101, f"缺失因子: {missing}"


def test_industry_factors_skipped_without_industry():
    frame = _synthetic_panel(with_industry=False)
    out = compute_alpha101(frame, factor_ids=None)
    for i in _NEEDS_INDUSTRY:
        col = f"alpha101_{i:03d}"
        assert col not in out.columns, f"缺 industry 列时行业因子 {col} 不应计算"


def test_compute_preserves_original_columns():
    frame = _synthetic_panel()
    out = compute_alpha101(frame, factor_ids=[1, 2])
    for c in frame.columns:
        assert c in out.columns
    assert "_a101_" not in "".join(out.columns)


# ---------------------------------------------------------------------------
# 数值正确性 (与 numpy 手算对比)
# ---------------------------------------------------------------------------
def test_elementwise_factors_match_numpy():
    frame = _synthetic_panel(n_symbols=5, n_days=40, seed=123)
    frame = frame.with_columns((pl.col("amount") / (pl.col("volume") * 100.0)).alias("vwap"))
    frame = frame.with_columns((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("returns"))
    out = compute_alpha101(frame, factor_ids=[41, 54, 101])

    o = frame["open"].to_numpy()
    h = frame["high"].to_numpy()
    l = frame["low"].to_numpy()
    c = frame["close"].to_numpy()
    v = frame["vwap"].to_numpy()

    exp41 = np.sqrt(h * l) - v
    exp54 = (-1.0 * ((l - c) * (o ** 5))) / ((l - h) * (c ** 5))
    exp101 = (c - o) / ((h - l) + 0.001)

    assert np.allclose(out["alpha101_041"].to_numpy(), exp41, atol=1e-9)
    assert np.allclose(out["alpha101_054"].to_numpy(), exp54, atol=1e-9)
    assert np.allclose(out["alpha101_101"].to_numpy(), exp101, atol=1e-9)


def test_rank_factor_matches_numpy():
    frame = _synthetic_panel(n_symbols=5, n_days=40, seed=123)
    frame = frame.with_columns((pl.col("amount") / (pl.col("volume") * 100.0)).alias("vwap"))
    frame = frame.with_columns((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("returns"))
    out = compute_alpha101(frame, factor_ids=[33])

    o = frame["open"].to_numpy()
    c = frame["close"].to_numpy()
    inner = -1.0 * (1.0 - (o / c)) ** 1
    exp = _np_rank_over_date(frame, inner)

    assert np.allclose(out["alpha101_033"].to_numpy(), exp, atol=1e-9)


def test_correlation_factor_matches_numpy():
    frame = _synthetic_panel(n_symbols=5, n_days=40, seed=5)
    frame = frame.with_columns((pl.col("amount") / (pl.col("volume") * 100.0)).alias("vwap"))
    frame = frame.with_columns((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("returns"))
    out = compute_alpha101(frame, factor_ids=[6])

    got = out["alpha101_006"].to_numpy()

    def np_corr(x, y, w):
        r = np.full(len(x), np.nan)
        for i in range(w - 1, len(x)):
            xs, ys = x[i - w + 1:i + 1], y[i - w + 1:i + 1]
            if np.std(xs) < 1e-12 or np.std(ys) < 1e-12:
                continue
            r[i] = np.corrcoef(xs, ys)[0, 1]
        return r

    for s in np.unique(frame["symbol"].to_numpy()):
        m = frame["symbol"].to_numpy() == s
        sub = frame.filter(pl.col("symbol") == s).sort("date")
        exp = -np_corr(sub["open"].to_numpy(), sub["volume"].to_numpy(), 10)
        mask = ~np.isnan(got[m]) & ~np.isnan(exp)
        assert np.allclose(got[m][mask], exp[mask], atol=1e-9)


# ---------------------------------------------------------------------------
# 退化因子修复回归测试
# ---------------------------------------------------------------------------
def test_ts_rank_normalized_to_unit_interval():
    """ts_rank 应归一化到 (0,1] 与截面 rank 对齐, 否则 #68/86/95 因量纲不匹配退化为常数。"""
    frame = _synthetic_panel(n_symbols=6, n_days=120, seed=11)
    frame = frame.with_columns((pl.col("amount") / (pl.col("volume") * 100.0)).alias("vwap"))
    frame = frame.with_columns((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("returns"))
    out = compute_alpha101(frame, factor_ids=[68, 86, 95])
    for c in ("alpha101_068", "alpha101_086", "alpha101_095"):
        s = out[c].drop_nulls()
        assert s.len() > 0, f"{c} 全 null"
        assert s.is_finite().all(), f"{c} 含 inf/nan"
        assert s.n_unique() > 1, f"{c} 退化为常数 (ts_rank 未归一化)"
        assert s.min() >= -1.0 and s.max() <= 1.0, f"{c} 值域异常"


def test_division_by_zero_yields_null():
    """对原始价格差取商遇 high==low (一字板) 应产出 null 而非 ±inf/NaN。"""
    frame = _synthetic_panel(n_symbols=5, n_days=40, seed=123)
    frame = frame.with_columns((pl.col("amount") / (pl.col("volume") * 100.0)).alias("vwap"))
    frame = frame.with_columns((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("returns"))
    # 每 10 日制造一字板 (high == low == close)
    frame = frame.with_columns(
        pl.when(pl.col("date") % 10 == 0).then(pl.col("close")).otherwise(pl.col("high")).alias("high"),
    ).with_columns(
        pl.when(pl.col("date") % 10 == 0).then(pl.col("close")).otherwise(pl.col("low")).alias("low"),
    )
    out = compute_alpha101(frame, factor_ids=[54])
    s = out["alpha101_054"]
    # 非 null 值必须有限 (除零 → null, 而非 ±inf/NaN)
    assert s.is_finite().all(), "除零因子含 inf/nan"
    # 一字板行应已转为 null
    halt_idx = np.where(frame["date"].to_numpy() % 10 == 0)[0].tolist()
    assert s[halt_idx].is_null().all(), "一字板 (high==low) 行未转为 null"
    # 非一字板行应保留有效值
    non_halt_idx = np.where(frame["date"].to_numpy() % 10 != 0)[0].tolist()
    assert s[non_halt_idx].drop_nulls().len() > 0, "非一字板行全 null"
