"""岭回归 + ML 因子挖掘测试。

覆盖 app.quant.ridge (岭回归闭式解/CV) 与 app.strategy.ml_mining (合成因子 + IC)。
"""
from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from app.quant.ridge import ridge_cv, ridge_fit, ridge_predict
from app.strategy.ml_mining import cross_section_ic, synthesize_ml_factor


# ── ridge ─────────────────────────────────────────────────────
def test_ridge_fit_recovers_linear() -> None:
    rng = np.random.default_rng(1)
    n = 500
    x1 = rng.normal(0, 1, n)
    x2 = rng.normal(0, 1, n)
    x = np.column_stack([x1, x2])
    y = 2.0 * x1 - 3.0 * x2 + rng.normal(0, 0.1, n)
    model = ridge_fit(x, y, alpha=0.0)
    pred = ridge_predict(model, x)
    # R² 高 (系数恢复)
    ss_res = float(np.sum((pred - y) ** 2))
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    assert 1.0 - ss_res / ss_tot > 0.95
    # 系数方向正确
    assert model["coef"][0] > 1.5
    assert model["coef"][1] < -2.5


def test_ridge_alpha_regularizes() -> None:
    # 高度共线特征下, alpha>0 比 OLS 数值更稳定 (系数模更小)
    rng = np.random.default_rng(2)
    n = 300
    x = rng.normal(0, 1, (n, 5))
    x[:, 1] = x[:, 0] + rng.normal(0, 0.01, n)  # 强共线
    y = x[:, 0] + rng.normal(0, 0.5, n)
    m_ols = ridge_fit(x, y, alpha=0.0)
    m_ridge = ridge_fit(x, y, alpha=10.0)
    assert np.linalg.norm(m_ridge["coef"]) < np.linalg.norm(m_ols["coef"])


def test_ridge_cv_selects_alpha() -> None:
    rng = np.random.default_rng(3)
    n = 400
    x = rng.normal(0, 1, (n, 3))
    y = 1.5 * x[:, 0] + rng.normal(0, 0.3, n)
    cv = ridge_cv(x, y, [0.01, 0.1, 1.0, 10.0], k=5, seed=4)
    assert cv["best_alpha"] in (0.01, 0.1, 1.0, 10.0)
    assert cv["best_score"] > 0
    assert len(cv["scores"]) == 4


# ── ml_mining ─────────────────────────────────────────────────
def _synth_panel(n_symbols: int = 40, n_days: int = 150, seed: int = 5) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    for s in range(n_symbols):
        # 每个 symbol 有稳定的因子 → 收益关系
        f1 = rng.normal(0, 1)          # 截面因子 (时间不变, 代表个股属性)
        f2 = rng.normal(0, 1)
        alpha = rng.normal(0, 0.002)
        price = 10.0 + rng.uniform(0, 50)
        for t in range(n_days):
            # 每日收益 = alpha + 0.02*f1 - 0.015*f2 + 噪声 (真实信号)
            ret = alpha + 0.02 * f1 - 0.015 * f2 + rng.normal(0, 0.02)
            price *= (1.0 + ret)
            rows.append({
                "date": f"2026-{(t // 28) + 1:02d}-{(t % 28) + 1:02d}",
                "symbol": f"{s:06d}.SZ",
                "close": round(price, 4),
                "f1": f1,
                "f2": f2,
            })
    return pl.DataFrame(rows)


def test_synthesize_ml_factor_output() -> None:
    panel = _synth_panel(n_symbols=40, n_days=150)
    out = synthesize_ml_factor(
        panel, ["f1", "f2"], horizon=3, train_window=60, rebalance_days=20, alpha=1.0,
    )
    assert "_ml_factor" in out.columns
    assert "_label" in out.columns
    # ML 因子应与真实未来收益正相关 (预测有信号)
    ic = cross_section_ic(out, "_ml_factor", label_col="_label")
    assert ic["ic_mean"] is not None
    assert ic["ic_mean"] > 0.0
    assert ic["n_days"] > 0


def test_cross_section_ic_positive_signal() -> None:
    # 完全正相关的 value 与 label → IC ≈ 1
    rng = np.random.default_rng(6)
    rows = []
    for t in range(20):
        v = rng.normal(0, 1, 50)
        rows.extend({"date": f"2026-01-{(t + 1):02d}", "v": float(x), "l": float(x)} for x in v)
    panel = pl.DataFrame(rows)
    ic = cross_section_ic(panel, "v", label_col="l")
    assert ic["ic_mean"] == pytest.approx(1.0, abs=0.05)


def test_cross_section_ic_empty() -> None:
    empty = cross_section_ic(pl.DataFrame(), "v", label_col="l")
    assert empty["ic_mean"] is None and empty["n_days"] == 0
