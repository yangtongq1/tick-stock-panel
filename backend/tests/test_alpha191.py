"""Alpha191 因子库单元测试 (GTJA 191 短周期价量因子)。

覆盖:
  - 目录完整性 (191 因子, 仅 #30 为 stub)
  - 方向映射 (normal/reverse) 覆盖全部非 stub 因子
  - 非 stub 因子在合成面板上全部可物化 (190 列)
  - 单因子计算产出有限值
  - 原始列保留
  - 基础/延迟因子数值正确性 (与 numpy 手算对比)
  - 除零/一字板场景产出 null 而非 inf/nan
"""
from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from app.strategy.alpha191 import (
    ALPHA191,
    _STUB,
    alpha191_metadata,
    compute_alpha191,
)


def _synthetic_panel(n_symbols: int = 10, n_days: int = 320, seed: int = 7) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    symbols = [f"S{i:02d}" for i in range(n_symbols)]
    rows = []
    for s in symbols:
        close = 100.0
        for d in range(n_days):
            close = max(1.0, close * (1 + rng.normal(0.0005, 0.02)))
            opn = close * (1 + rng.normal(0, 0.005))
            high = max(opn, close) * (1 + abs(rng.normal(0, 0.006)))
            low = min(opn, close) * (1 - abs(rng.normal(0, 0.006)))
            volume = float(rng.integers(100_000, 2_000_000))
            vwap = close * (1 + rng.normal(0, 0.003))
            amount = vwap * volume * 100.0
            turnover = float(rng.uniform(0.5, 8.0))
            rows.append(dict(
                symbol=s, date=d, open=opn, high=high, low=low, close=close,
                volume=volume, amount=amount, turnover_rate=turnover,
            ))
    return pl.DataFrame(rows).sort(["symbol", "date"])


# ---------------------------------------------------------------------------
# 目录完整性
# ---------------------------------------------------------------------------
def test_catalog_has_191_factors():
    assert len(ALPHA191) == 191
    assert set(ALPHA191) == set(range(1, 192))


def test_only_stub_is_30():
    assert _STUB == {30}
    # 非 stub 因子必须有 builder
    for fid, spec in ALPHA191.items():
        if fid in _STUB:
            assert spec["builder"] is None, f"stub #{fid} 不应有 builder"
        else:
            assert spec["builder"] is not None, f"非 stub #{fid} 缺 builder"


def test_direction_covers_all():
    for fid, spec in ALPHA191.items():
        assert spec["direction"] in ("normal", "reverse"), f"#{fid} 方向异常"
        assert spec["declared_direction"] in ("normal", "reverse"), f"#{fid} 声明方向异常"
        assert isinstance(spec["calibrated"], bool), f"#{fid} calibrated 应为 bool"


def test_metadata_shape():
    meta = alpha191_metadata()
    assert len(meta) == 191
    first = meta[0]
    assert set(first) == {
        "id", "name", "formula", "direction",
        "declared_direction", "calibrated", "stub",
    }
    assert first["name"] == "alpha191_001"


def test_direction_effective_and_calibration_marked():
    """生效方向与声明方向类型一致; calibrated=True 仅当方向被实证翻转。"""
    for fid, spec in ALPHA191.items():
        if fid in _STUB:
            continue
        if spec["calibrated"]:
            assert spec["direction"] != spec["declared_direction"], \
                f"#{fid} calibrated=True 但方向未翻转"


# ---------------------------------------------------------------------------
# 计算正确性
# ---------------------------------------------------------------------------
def test_non_stub_factors_compute():
    frame = _synthetic_panel()
    ids = [1, 7, 13, 55, 62, 103, 116, 143, 191]
    out = compute_alpha191(frame, factor_ids=ids)
    for i in ids:
        col = f"alpha191_{i:03d}"
        assert col in out.columns, f"{col} 缺失"
        s = out[col].drop_nulls()
        assert s.len() > 0, f"{col} 全 null"
        assert s.is_finite().all(), f"{col} 含 inf/nan"


def test_all_factors_compute():
    frame = _synthetic_panel(n_symbols=12, n_days=300)
    out = compute_alpha191(frame, factor_ids=None)
    computed = {c for c in out.columns if c.startswith("alpha191")}
    expected = {f"alpha191_{fid:03d}" for fid in ALPHA191 if fid not in _STUB}
    assert len(computed) == 190
    assert computed == expected


def test_stub_factor_skipped():
    frame = _synthetic_panel()
    out = compute_alpha191(frame, factor_ids=[30])
    assert "alpha191_030" not in out.columns


def test_compute_preserves_original_columns():
    frame = _synthetic_panel()
    out = compute_alpha191(frame, factor_ids=[13, 14])
    for c in frame.columns:
        assert c in out.columns
    assert "_a101_" not in "".join(out.columns)


# ---------------------------------------------------------------------------
# 数值正确性 (与 numpy 手算对比)
# ---------------------------------------------------------------------------
def test_elementwise_factor_13_matches_numpy():
    """#13 = (HIGH*LOW)^0.5 - VWAP, 纯逐元素。"""
    frame = _synthetic_panel(n_symbols=5, n_days=40, seed=123)
    out = compute_alpha191(frame, factor_ids=[13])
    h = frame["high"].to_numpy()
    l = frame["low"].to_numpy()
    amount = frame["amount"].to_numpy()
    volume = frame["volume"].to_numpy()
    vwap = amount / (volume * 100.0)
    exp = np.sqrt(h * l) - vwap
    assert np.allclose(out["alpha191_013"].to_numpy(), exp, atol=1e-9)


def test_delay_factor_14_matches_numpy():
    """#14 = CLOSE - DELAY(CLOSE, 5): 每股前 5 行 null。"""
    frame = _synthetic_panel(n_symbols=5, n_days=40, seed=123)
    out = compute_alpha191(frame, factor_ids=[14])
    got = out["alpha191_014"].to_numpy()
    symbols = frame["symbol"].to_numpy()
    close = frame["close"].to_numpy()
    for s in np.unique(symbols):
        m = symbols == s
        c = close[m].astype(float)
        exp = np.full(len(c), np.nan)
        exp[5:] = c[5:] - c[:-5]
        mask = ~np.isnan(exp)
        assert np.allclose(got[m][mask], exp[mask], atol=1e-9)
        assert np.isnan(got[m][~mask]).all(), "延迟窗口内应产出 null"


def test_delay_factor_106_matches_numpy():
    """#106 = CLOSE - DELAY(CLOSE, 20)。"""
    frame = _synthetic_panel(n_symbols=5, n_days=60, seed=7)
    out = compute_alpha191(frame, factor_ids=[106])
    got = out["alpha191_106"].to_numpy()
    symbols = frame["symbol"].to_numpy()
    close = frame["close"].to_numpy()
    for s in np.unique(symbols):
        m = symbols == s
        c = close[m].astype(float)
        exp = np.full(len(c), np.nan)
        exp[20:] = c[20:] - c[:-20]
        mask = ~np.isnan(exp)
        assert np.allclose(got[m][mask], exp[mask], atol=1e-9)


# ---------------------------------------------------------------------------
# 除零防护
# ---------------------------------------------------------------------------
def test_division_by_zero_yields_null():
    """一字板 (high==low) 使 (high-low) 分母为 0, 应产出 null 而非 ±inf/NaN。"""
    frame = _synthetic_panel(n_symbols=5, n_days=40, seed=123)
    # 每 10 日制造一字板
    frame = frame.with_columns(
        pl.when(pl.col("date") % 10 == 0).then(pl.col("close")).otherwise(pl.col("high")).alias("high"),
    ).with_columns(
        pl.when(pl.col("date") % 10 == 0).then(pl.col("close")).otherwise(pl.col("low")).alias("low"),
    )
    out = compute_alpha191(frame, factor_ids=[2])
    s = out["alpha191_002"]
    assert s.is_finite().all(), "除零因子含 inf/nan"
    halt_idx = np.where(frame["date"].to_numpy() % 10 == 0)[0].tolist()
    assert s[halt_idx].is_null().all(), "一字板行未转为 null"


def test_no_nonfinite_anywhere():
    """全量计算后, 所有非 stub 因子列均无 inf/nan。"""
    frame = _synthetic_panel(n_symbols=8, n_days=200, seed=42)
    out = compute_alpha191(frame, factor_ids=None)
    for c in out.columns:
        if c.startswith("alpha191"):
            s = out[c]
            assert s.is_finite().all(), f"{c} 含 inf/nan"
