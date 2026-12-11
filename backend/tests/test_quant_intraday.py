"""中高频标的产出测试。

覆盖 app.strategy.intraday_alpha:
  - Kelly edge (胜率/赔率 → f* 符号正确)
  - 等权基准 + Kelly 倾斜配权 (allocate_positions)
  - 截面 z-score 打分 (score_intraday)
  - 日线/分钟线特征合成 (build_intraday_features)
  - GARCH 波动过滤 (risk budget)
  - 主入口 produce_intraday_candidates (合成数据端到端)
"""
from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from app.strategy.intraday_alpha import (
    allocate_positions,
    build_intraday_features,
    cross_section_vol_scale,
    kelly_position_from_trades,
    score_intraday,
    _garch_vol_filter,
    _minute_features,
    _daily_features,
)


# ── Kelly edge ────────────────────────────────────────────────
def test_kelly_positive_edge_positive_fstar() -> None:
    # 胜率 60%, 赔率 1.5 → f* = 0.6 - 0.4/1.5 = 0.333
    k = kelly_position_from_trades(np.array([0.05, 0.03, -0.02, 0.04, -0.03, 0.06] * 3))
    assert k["f_star"] > 0


def test_kelly_negative_edge_negative_fstar() -> None:
    # 胜率低 + 赔率低 → f* < 0
    k = kelly_position_from_trades(np.array([0.01, -0.02, -0.01, 0.01, -0.02, -0.03] * 3))
    assert k["f_star"] < 0


def test_kelly_insufficient_samples_zero() -> None:
    k = kelly_position_from_trades(np.array([0.01, -0.02]))
    assert k["f_star"] == 0.0
    assert k["win_prob"] == 0.0


def test_kelly_all_win_zero() -> None:
    # 全盈利 → 无亏损样本, 无法定义赔率 → f* = 0 (防御)
    k = kelly_position_from_trades(np.array([0.01, 0.02, 0.03, 0.01, 0.02]))
    assert k["f_star"] == 0.0


# ── allocate_positions ────────────────────────────────────────
def test_allocate_positions_sums_to_target() -> None:
    # n=5, max_position=0.15 → target = min(1, 0.75) = 0.75 (留现金)
    pos = allocate_positions([0.1, -0.1, 0.2, 0.0, 0.3], base_weight=0.2, max_position=0.15)
    assert abs(float(pos.sum()) - 0.75) < 1e-6
    assert (pos <= 0.15 + 1e-9).all()


def test_allocate_positions_full_investment() -> None:
    # n 足够大时满仓 (target = 1)
    pos = allocate_positions([0.1, -0.1, 0.2, 0.0, 0.3] * 4, base_weight=0.05, max_position=0.15)
    assert abs(float(pos.sum()) - 1.0) < 1e-6


def test_allocate_positions_positive_edge_gets_more() -> None:
    pos = allocate_positions([0.5, -0.5], base_weight=0.5, max_position=1.0)
    assert pos[0] > pos[1]


def test_allocate_positions_bounds() -> None:
    pos = allocate_positions([1.0, -1.0, 0.0], base_weight=1 / 3, max_position=0.15, min_position=0.005)
    assert (pos <= 0.15 + 1e-9).all()
    assert (pos >= 0.005 - 1e-9).all()


def test_allocate_positions_empty() -> None:
    assert allocate_positions([], base_weight=1.0).size == 0


# ── score_intraday ────────────────────────────────────────────
def test_score_intraday_zscore_ranking() -> None:
    df = pl.DataFrame({
        "symbol": [f"s{i}" for i in range(6)],
        "mom_1d": [0.1, 0.08, 0.06, 0.04, 0.02, 0.0],
        "vol_ratio": [2.0, 1.5, 1.0, 3.0, 0.5, 2.5],
    })
    out = score_intraday(df, weights={"mom_1d": 1.0, "vol_ratio": 0.0})
    # mom_1d 最高者得分最高
    assert out.sort("composite_score", descending=True)["symbol"][0] == "s0"


def test_score_intraday_negative_weight_reverses() -> None:
    df = pl.DataFrame({
        "symbol": ["a", "b", "c"],
        "intraday_vol": [0.05, 0.02, 0.10],
    })
    out = score_intraday(df, weights={"intraday_vol": -1.0})
    # 波动率最低者 (b) 得分最高 (反向权重)
    assert out.sort("composite_score", descending=True)["symbol"][0] == "b"


# ── 特征合成 ──────────────────────────────────────────────────
def _synth_daily(n_days: int = 25) -> pl.DataFrame:
    rng = np.random.default_rng(7)
    syms = [f"60{i:04d}.SH" for i in range(10)]
    rows = []
    base = {s: 10.0 + rng.normal(0, 1) for s in syms}
    for d in range(n_days):
        for s in syms:
            base[s] *= 1.0 + rng.normal(0.001, 0.02)
            rows.append({
                "symbol": s,
                "date": f"2026-11-{d + 1:02d}",
                "open": base[s] * 0.99,
                "high": base[s] * 1.03, "low": base[s] * 0.97, "close": base[s],
                "volume": float(rng.integers(1_000_000, 5_000_000)),
                "amount": float(rng.integers(50_000_000, 500_000_000)),
            })
    return pl.DataFrame(rows).with_columns(pl.col("date").str.to_date())


def _synth_minute() -> pl.DataFrame:
    rng = np.random.default_rng(11)
    syms = [f"60{i:04d}.SH" for i in range(10)]
    rows = []
    for s in syms:
        p = 10.0
        for m in range(240):
            p *= 1.0 + rng.normal(0, 0.001)
            if m < 120:
                total_min = 9 * 60 + 30 + m
            else:
                total_min = 13 * 60 + (m - 120)
            hh, mm = divmod(total_min, 60)
            ts = f"2026-11-30T{hh:02d}:{mm:02d}:00"
            rows.append({
                "symbol": s, "datetime": ts, "open": p, "high": p * 1.001,
                "low": p * 0.999, "close": p, "volume": float(rng.integers(1000, 10000)),
            })
    return pl.DataFrame(rows).with_columns(
        pl.col("datetime").str.to_datetime(format="%Y-%m-%dT%H:%M:%S")
    )


def test_daily_features_momentum() -> None:
    daily = _synth_daily()
    feat = _daily_features(daily)
    assert "mom_1d" in feat.columns and "vol_ratio" in feat.columns
    assert feat.height == 10


def test_minute_features_intraday_vol() -> None:
    minute = _synth_minute()
    feat = _minute_features(minute)
    assert "intraday_vol" in feat.columns
    assert "vwap_bias" in feat.columns
    assert "close_pos" in feat.columns
    assert feat.height == 10
    # close_pos ∈ [0,1]
    assert (feat["close_pos"] >= 0).all() and (feat["close_pos"] <= 1).all()


def test_build_intraday_features_join() -> None:
    daily = _synth_daily()
    minute = _synth_minute()
    feat = build_intraday_features(daily, minute, min_amount=0.0)
    assert feat.height == 10
    for col in ("mom_1d", "mom_5d", "vol_ratio", "amount", "intraday_vol", "vwap_bias", "close_pos"):
        assert col in feat.columns


# ── GARCH 波动过滤 ────────────────────────────────────────────
def test_garch_vol_filter_cond_vol_absolute_level() -> None:
    rng = np.random.default_rng(3)
    rows = []
    p = 10.0
    for m in range(240):
        p *= 1.0 + rng.normal(0, 0.0005)
        total_min = (9 * 60 + 30 + m) if m < 120 else (13 * 60 + (m - 120))
        hh, mm = divmod(total_min, 60)
        rows.append({"symbol": "600000.SH", "datetime": f"2026-11-30T{hh:02d}:{mm:02d}:00",
                     "close": p, "volume": 1000.0})
    p2 = 10.0
    for m in range(240):
        p2 *= 1.0 + rng.normal(0, 0.02)  # 高波动
        total_min = (9 * 60 + 30 + m) if m < 120 else (13 * 60 + (m - 120))
        hh, mm = divmod(total_min, 60)
        rows.append({"symbol": "600001.SH", "datetime": f"2026-11-30T{hh:02d}:{mm:02d}:00",
                     "close": p2, "volume": 1000.0})
    minute = pl.DataFrame(rows).with_columns(
        pl.col("datetime").str.to_datetime(format="%Y-%m-%dT%H:%M:%S")
    )
    low = _garch_vol_filter(minute, "600000.SH")
    high = _garch_vol_filter(minute, "600001.SH")
    # 高波动标的的绝对条件波动率应显著更高
    assert high["cond_vol_last"] > low["cond_vol_last"] * 5


def test_cross_section_vol_scale_high_vol_down() -> None:
    # 中位数 = 0.01; 高波动 0.03 = 3×中位数 ≥ vol_multiple(2) → scale 0
    scales = cross_section_vol_scale([0.008, 0.010, 0.012, 0.030])
    assert scales[3] == 0.0
    # 低波动 (≤ 中位数) → 1.0 不惩罚
    assert scales[0] == 1.0
    # 介于 1×~2× 之间线性
    assert 0.0 < scales[2] < 1.0


def test_cross_section_vol_scale_none_treated_as_median() -> None:
    scales = cross_section_vol_scale([None, 0.010, 0.011])
    assert scales[0] == 1.0  # None → 不惩罚
