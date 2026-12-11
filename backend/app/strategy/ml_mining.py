"""ML 因子挖掘 — 用岭回归从现有因子合成预测因子, 零 sklearn。

流程 (walk-forward 防前视偏差):
  1. 标签: 未来 horizon 日收益 (按 symbol 前向 shift)
  2. 特征: 现有量价因子截面 (ridge_fit 内部标准化, 训练/预测共用同一 scaler)
  3. 滚动训练: 每 rebalance_days 个交易日, 用过去 train_window 天截面训练岭回归,
     预测该周期的未来收益期望 → 即 ML 合成因子
  4. IC 检验: ML 因子与未来收益的截面 Spearman 相关 (IC/IR/t), 与现有因子对比

合成因子本质是「现有因子非线性(线性组合)对收益的滚动预测」, 可捕捉单一因子
捕捉不到的多因子交互信号, 直接纳入评分/组合。

零新增依赖 (numpy + polars + 自研 app.quant.ridge)。
"""
from __future__ import annotations

import numpy as np
import polars as pl

from app.quant.ridge import ridge_fit, ridge_predict, ridge_cv

__all__ = [
    "synthesize_ml_factor",
    "cross_section_ic",
    "ML_MINER_DEFAULTS",
]

# 默认 ML 挖掘超参 (与中低频指增对齐)
ML_MINER_DEFAULTS: dict = {
    "horizon": 5,           # 预测未来 5 个交易日收益
    "train_window": 90,     # 训练窗口 (交易日)
    "rebalance_days": 21,   # 重训周期 (交易日, 月频)
    "alpha": 1.0,           # 岭回归正则化系数 (None=CV 自动选)
    "min_train_ratio": 0.8,  # 训练集至少覆盖窗口内 80% 样本
}


def synthesize_ml_factor(
    panel: pl.DataFrame,
    feature_cols: list[str],
    *,
    horizon: int = ML_MINER_DEFAULTS["horizon"],
    train_window: int = ML_MINER_DEFAULTS["train_window"],
    rebalance_days: int = ML_MINER_DEFAULTS["rebalance_days"],
    alpha: float | None = ML_MINER_DEFAULTS["alpha"],
    alphas: list[float] | None = None,
    seed: int | None = None,
) -> pl.DataFrame:
    """walk-forward 岭回归合成 ML 因子。

    panel: 须含 date, symbol, close 与 feature_cols 列。
    返回 panel 附 `_ml_factor` 列 (预测的未来收益期望) 与 `_label` 列 (真实未来收益)。
    """
    if panel.is_empty() or "close" not in panel.columns:
        return panel.with_columns(pl.lit(None, dtype=pl.Float64).alias("_ml_factor"))
    missing = [c for c in feature_cols if c not in panel.columns]
    if missing:
        raise ValueError(f"特征列缺失: {missing[:5]}...")

    panel = panel.sort(["symbol", "date"])
    # 1. 标签: 未来 horizon 日收益
    panel = panel.with_columns(
        (pl.col("close").shift(-horizon) / pl.col("close") - 1.0).over("symbol").alias("_label")
    )

    dates = sorted(panel["date"].unique().to_list())
    if len(dates) <= train_window:
        return panel.with_columns(pl.lit(None, dtype=pl.Float64).alias("_ml_factor"))

    # 2. 预提取 feature 矩阵便于训练 (一次 to_numpy, 避免每次 filter)
    # 用 dict[(date, symbol)] 存特征行? 内存太大。改为按需 filter + to_numpy。
    ml_values: dict[tuple[str, str], float] = {}

    for i in range(train_window, len(dates), rebalance_days):
        train_dates = dates[i - train_window:i]
        train = panel.filter(pl.col("date").is_in(train_dates) & pl.col("_label").is_not_null())
        if train.height < 100:
            continue
        x = train.select(feature_cols).to_numpy()
        y = train["_label"].to_numpy()

        # 剔除含 NaN 的行 (财务因子缺口)
        finite_mask = np.isfinite(x).all(axis=1) & np.isfinite(y)
        if finite_mask.sum() < 100:
            continue
        x = x[finite_mask]
        y = y[finite_mask]

        # 选 alpha
        a = alpha
        if a is None:
            try:
                cv = ridge_cv(x, y, alphas or [0.1, 1.0, 10.0, 100.0], k=5, seed=seed)
                a = cv["best_alpha"]
            except (ValueError, np.linalg.LinAlgError):
                a = 1.0
        try:
            model = ridge_fit(x, y, float(a))
        except (ValueError, np.linalg.LinAlgError):
            continue

        # 预测该周期截面
        pred_dates = dates[i:min(i + rebalance_days, len(dates))]
        for d in pred_dates:
            pred = panel.filter(pl.col("date") == d)
            xp = pred.select(feature_cols).to_numpy()
            pred_vals = np.full(xp.shape[0], np.nan)
            finite = np.isfinite(xp).all(axis=1)
            if finite.any():
                pred_vals[finite] = ridge_predict(model, xp[finite])
            for sym, v in zip(pred["symbol"].to_list(), pred_vals):
                if np.isfinite(v):
                    ml_values[(str(d), sym)] = float(v)

    # 3. 附加 ml_factor 列
    keys = list(ml_values.keys())
    if not keys:
        return panel.with_columns(pl.lit(None, dtype=pl.Float64).alias("_ml_factor"))
    ml_df = pl.DataFrame({
        "_ds": [k[0] for k in keys],
        "symbol": [k[1] for k in keys],
        "_ml_factor": [ml_values[k] for k in keys],
    })
    return panel.join(
        ml_df,
        left_on=[pl.col("date").cast(pl.Utf8), "symbol"],
        right_on=["_ds", "symbol"],
        how="left",
    ).drop("_ds")


def cross_section_ic(
    panel: pl.DataFrame,
    value_col: str,
    *,
    label_col: str = "_label",
) -> dict:
    """截面 Spearman IC 检验: value_col 与 label_col 的逐日秩相关汇总。

    返回 {ic_mean, ic_std, ir, t, n_days, n_obs}。
    IC 为每个交易日截面的 Spearman 相关, IR = IC_mean / IC_std, t ≈ IR·√n_days。
    """
    if panel.is_empty() or value_col not in panel.columns or label_col not in panel.columns:
        return {"ic_mean": None, "ic_std": None, "ir": None, "t": None, "n_days": 0, "n_obs": 0}

    daily = (
        panel.filter(pl.col(value_col).is_not_null() & pl.col(label_col).is_not_null())
        .group_by("date")
        .agg(
            pl.col(value_col).alias("_v"),
            pl.col(label_col).alias("_l"),
        )
        .sort("date")
    )

    ics: list[float] = []
    for row in daily.to_dicts():
        v = np.asarray(row["_v"], dtype=np.float64)
        l = np.asarray(row["_l"], dtype=np.float64)
        if v.size < 10:
            continue
        # Spearman = Pearson of ranks
        rv = _rank(v)
        rl = _rank(l)
        c = float(np.corrcoef(rv, rl)[0, 1])
        if np.isfinite(c):
            ics.append(c)

    if not ics:
        return {"ic_mean": None, "ic_std": None, "ir": None, "t": None, "n_days": 0, "n_obs": 0}

    ic_arr = np.array(ics)
    ic_mean = float(ic_arr.mean())
    ic_std = float(ic_arr.std(ddof=1)) if ic_arr.size > 1 else 0.0
    ir = ic_mean / ic_std if ic_std > 1e-12 else 0.0
    t = ir * np.sqrt(ic_arr.size)
    return {
        "ic_mean": round(ic_mean, 6),
        "ic_std": round(ic_std, 6),
        "ir": round(ir, 6),
        "t": round(float(t), 4),
        "n_days": int(ic_arr.size),
        "n_obs": int(panel.height),
    }


def _rank(a: np.ndarray) -> np.ndarray:
    """平均秩 (ties)。"""
    a = np.asarray(a, dtype=np.float64)
    sorter = np.argsort(a, kind="mergesort")
    n = a.size
    inv = np.empty(n, dtype=np.int64)
    inv[sorter] = np.arange(n)
    ranks = inv.astype(np.float64) + 1.0
    sorted_a = a[sorter]
    i = 0
    while i < n:
        j = i
        while j + 1 < n and sorted_a[j + 1] == sorted_a[i]:
            j += 1
        if j > i:
            ranks[sorter[i:j + 1]] = float(np.mean(ranks[sorter[i:j + 1]]))
        i = j + 1
    return ranks
