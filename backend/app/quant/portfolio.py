"""核心闭环编排器 — 把 7 个数学模型串成一条「可验证的中低频指增」流水线。

流水线 (每个模型各司其职, 多维度打分/配权/控险/择时):
  1. 评分选举入池  : 多因子综合分 top_k 选候选池 (由调用方/因子层完成, 传入 scores)
  2. 期望收益收缩  : 样本均值 → 截面均值收缩 (防单资产均值噪声)
  3. 协方差收缩    : Ledoit-Wolf 收缩 + PCA 去噪 (防病态协方差)
  4. Markowitz 配权: 长仓约束最大夏普 (相对权重, Σw=1)
  5. Kelly 仓位    : 组合整体 fractional Kelly 杠杆 (μ_p/σ_p² 口径)
  6. GARCH 风险预算: 目标波动率缩放 (预测波动率 → 缩/放整体暴露)
  7. HMM 择时      : 市场状态识别 → 熊市降仓/牛市满仓
  8. GBM 风险      : 组合 VaR/CVaR (持有期风险敞口)

最终权重 w = w_rel · kelly_lev · garch_scale · regime_scale, 现金 = 1 - Σw。
Σw ≤ max_leverage, 全部长仓 (w≥0)。每个模型产出一段诊断, 便于前端逐维度展示。

零新增依赖: 只用 numpy (延续项目纪律)。
"""
from __future__ import annotations

import numpy as np

from app.quant.covariance import ledoit_wolf_shrinkage, nearest_psd, _EPS
from app.quant.markowitz import max_sharpe_weights, portfolio_stats
from app.quant.pca import denoise_covariance
from app.quant.kelly import gross_leverage
from app.quant.garch import fit_garch, forecast_volatility
from app.quant.hmm import fit_hmm, predict_state
from app.quant.gbm import var_cvar_analytic

__all__ = [
    "estimate_expected_returns",
    "build_covariance",
    "kelly_leverage",
    "garch_vol_scale",
    "regime_scale",
    "construct_portfolio",
]


# 市场状态 (HMM 按均值升序) → 仓位系数。默认 3 状态: 熊市 0.4 / 震荡 0.7 / 牛市 1.0。
_REGIME_LO = 0.4
_REGIME_HI = 1.0


def estimate_expected_returns(
    returns: np.ndarray,
    *,
    shrinkage: float = 0.5,
) -> np.ndarray:
    """期望收益估计: 样本均值 → 向截面均值收缩。

    μ_i = (1-λ)·mean(returns_i) + λ·μ_prior,  μ_prior = 截面均值。
    λ 越大越保守 (越不信单资产历史均值)。默认 0.5 (半收缩)。
    """
    returns = np.asarray(returns, dtype=np.float64)
    if returns.ndim != 2:
        raise ValueError(f"returns 必须二维 (T, p), 得到 {returns.shape}")
    mu_sample = returns.mean(axis=0)
    mu_prior = float(mu_sample.mean())
    return (1.0 - shrinkage) * mu_sample + shrinkage * mu_prior


def build_covariance(
    returns: np.ndarray,
    *,
    denoise: bool = True,
    keep_ratio: float = 0.9,
) -> tuple[np.ndarray, dict]:
    """协方差估计: Ledoit-Wolf 收缩 + (可选) PCA 去噪。

    返回 (cov, diag), diag 含 shrinkage 与是否去噪, 供诊断展示。
    """
    returns = np.asarray(returns, dtype=np.float64)
    if returns.ndim != 2:
        raise ValueError(f"returns 必须二维 (T, p), 得到 {returns.shape}")
    if returns.shape[0] < 3:
        raise ValueError("样本数不足 (至少 3 个观测)")
    cov_lw, shrinkage = ledoit_wolf_shrinkage(returns)
    diag: dict = {"shrinkage": float(shrinkage), "denoised": bool(denoise)}
    if denoise and returns.shape[1] >= 2:
        cov = denoise_covariance(cov_lw, keep_ratio=keep_ratio)
    else:
        cov = cov_lw
    return cov, diag


def kelly_leverage(
    weights: np.ndarray,
    mean_ret: np.ndarray,
    cov: np.ndarray,
    rf: float = 0.0,
) -> float:
    """组合整体 Kelly 杠杆 f* = (μ_p - rf) / σ_p² (对数增长最优仓位)。

    weights 为相对权重 (Σw=1)。把整个组合当作一个「超级资产」, 其对数财富增长
    最优的暴露倍数。f* ≤ 0 表示组合无正期望 (不该做多), 返回 0。
    """
    weights = np.asarray(weights, dtype=np.float64)
    mean_ret = np.asarray(mean_ret, dtype=np.float64)
    cov = np.asarray(cov, dtype=np.float64)
    mu_p = float(weights @ mean_ret)
    var_p = float(weights @ cov @ weights)
    if var_p <= _EPS:
        return 0.0
    return max((mu_p - rf) / var_p, 0.0)


def garch_vol_scale(
    returns: np.ndarray,
    *,
    target_vol: float | None = None,
    horizon: int = 1,
) -> tuple[float, dict]:
    """GARCH 风险预算: 目标波动率缩放。

    forecast_vol = GARCH(1,1) 前向预测的下一期日波动率;
    scale = min(target_vol / forecast_vol, 1.0) (只缩不放, 不主动加杠杆)。
    target_vol 为 None 时跳过 (scale=1)。返回 (scale, diag)。
    """
    returns = np.asarray(returns, dtype=np.float64).ravel()
    diag: dict = {"forecast_vol": None, "target_vol": target_vol, "scale": 1.0}
    if target_vol is None or target_vol <= 0:
        return 1.0, diag
    if returns.size < 30:
        return 1.0, diag
    try:
        params = fit_garch(returns)
        fv = forecast_volatility(params, horizon=horizon)
    except (ValueError, RuntimeError):
        return 1.0, diag
    scale = float(min(target_vol / fv, 1.0)) if fv > _EPS else 1.0
    diag = {
        "forecast_vol": round(float(fv), 6),
        "target_vol": float(target_vol),
        "scale": round(scale, 4),
        "persistence": round(float(params.get("persistence", 0.0)), 4),
    }
    return scale, diag


def regime_scale(
    market_returns: np.ndarray,
    *,
    n_states: int = 3,
    seed: int | None = None,
) -> tuple[float, dict]:
    """HMM 择时: 识别当前市场状态, 返回仓位系数。

    状态按均值升序 (state 0 最熊), 系数线性映射 [_REGIME_LO, _REGIME_HI]。
    样本不足或拟合失败时返回中性 1.0 (不做择时, 不因模型故障误伤仓位)。
    返回 (scale, diag), diag 含当前状态与各状态均值/方差。
    """
    market_returns = np.asarray(market_returns, dtype=np.float64).ravel()
    neutral: dict = {"state": None, "scale": 1.0, "means": None, "vars": None, "converged": False}
    if market_returns.size < n_states * 5:
        return 1.0, neutral
    try:
        params = fit_hmm(market_returns, n_states=n_states, seed=seed)
        state = predict_state(market_returns, params)
    except (ValueError, RuntimeError):
        return 1.0, neutral
    if n_states <= 1:
        scale = 1.0
    else:
        scale = _REGIME_LO + (_REGIME_HI - _REGIME_LO) * state / (n_states - 1)
    diag = {
        "state": int(state),
        "scale": round(float(scale), 4),
        "means": [round(float(x), 6) for x in params["means_"]],
        "vars": [round(float(x), 6) for x in params["vars_"]],
        "converged": bool(params.get("converged", False)),
    }
    return float(scale), diag


def construct_portfolio(
    returns: np.ndarray,
    symbols: list[str],
    scores: np.ndarray,
    market_returns: np.ndarray,
    *,
    rf: float = 0.0,
    mean_shrinkage: float = 0.5,
    denoise: bool = True,
    keep_ratio: float = 0.9,
    kelly_fraction: float = 0.5,
    max_leverage: float = 1.0,
    target_vol: float | None = None,
    var_horizon: int = 10,
    var_confidence: float = 0.95,
    seed: int | None = None,
) -> dict:
    """单期组合构建总编排 — 核心闭环。

    Args:
        returns        : (T, p) 候选池历史日收益矩阵 (行=时间, 列=标的, 与 symbols 对齐)
        symbols        : (p,) 标的代码
        scores         : (p,) 因子综合得分 (用于排序/展示, 不参与配权)
        market_returns : (T,) 市场日收益 (用于 HMM 择时)
        rf             : 日频无风险利率 (近似 0)
        target_vol     : 目标日波动率 (None=不做风险预算缩放)
        var_horizon    : GBM VaR/CVaR 持有期 (交易日)

    Returns:
        {
          weights: dict[symbol -> 最终权重] (含现金 key "_cash"),
          holdings: [{symbol, score, weight, weight_pct}...] (按权重降序),
          gross: 总暴露 Σw, cash: 现金比例,
          diagnostics: {expected_returns, covariance, markowitz, kelly, garch, hmm, gbm},
          risk: {var, cvar, var_pct, cvar_pct, horizon, confidence},
        }
    """
    returns = np.asarray(returns, dtype=np.float64)
    scores = np.asarray(scores, dtype=np.float64)
    market_returns = np.asarray(market_returns, dtype=np.float64).ravel()
    if returns.ndim != 2:
        raise ValueError(f"returns 必须二维 (T, p), 得到 {returns.shape}")
    t, p = returns.shape
    if p < 1:
        raise ValueError("候选池为空")
    if len(symbols) != p:
        raise ValueError(f"symbols 长度 {len(symbols)} 与 returns 列数 {p} 不匹配")
    if scores.shape != (p,):
        raise ValueError(f"scores 形状 {scores.shape} 与 {p} 不匹配")
    if market_returns.size != t:
        raise ValueError(f"market_returns 长度 {market_returns.size} 与 returns 行数 {t} 不匹配")

    diagnostics: dict = {}

    # ── 2. 期望收益收缩 ──
    mu = estimate_expected_returns(returns, shrinkage=mean_shrinkage)
    diagnostics["expected_returns"] = {
        "shrinkage": mean_shrinkage,
        "mu_mean": round(float(mu.mean()), 6),
        "mu_min": round(float(mu.min()), 6),
        "mu_max": round(float(mu.max()), 6),
    }

    # ── 3. 协方差收缩 + PCA 去噪 ──
    cov, cov_diag = build_covariance(returns, denoise=denoise, keep_ratio=keep_ratio)
    diagnostics["covariance"] = cov_diag

    # ── 4. Markowitz 配权 (长仓约束最大夏普, 相对权重 Σw=1) ──
    if p == 1:
        w_rel = np.ones(1)
    else:
        w_rel = max_sharpe_weights(mu, cov, rf=rf, allow_short=False)
    w_rel = w_rel / max(float(w_rel.sum()), _EPS)  # 数值兜底归一
    stats = portfolio_stats(w_rel, mu, cov, rf=rf, annualize=False)
    diagnostics["markowitz"] = {
        "n_nonzero": int(stats["n_nonzero"]),
        "max_weight": round(float(stats["max_weight"]), 4),
    }

    # ── 5. Kelly 仓位 (组合整体 fractional Kelly 杠杆) ──
    f_star = kelly_leverage(w_rel, mu, cov, rf=rf)
    kelly_lev = min(f_star * kelly_fraction, max_leverage)
    diagnostics["kelly"] = {
        "f_star": round(f_star, 4),
        "fraction": kelly_fraction,
        "leverage": round(kelly_lev, 4),
    }

    # ── 6. GARCH 风险预算 (组合相对权重的历史收益 → 目标波动率缩放) ──
    port_ret = returns @ w_rel  # 相对权重下的组合历史日收益
    garch_scale, garch_diag = garch_vol_scale(port_ret, target_vol=target_vol)
    diagnostics["garch"] = garch_diag

    # ── 7. HMM 择时 (市场状态 → 仓位系数) ──
    regime_scale_val, hmm_diag = regime_scale(market_returns, seed=seed)
    diagnostics["hmm"] = hmm_diag

    # ── 最终总暴露 = Kelly 杠杆 × GARCH 缩放 × HMM 择时, 钳到 max_leverage ──
    gross = min(kelly_lev * garch_scale * regime_scale_val, max_leverage)
    w_final = w_rel * gross

    # ── 8. GBM 风险 (组合最终口径的 VaR/CVaR) ──
    final_ret = returns @ w_final
    mu_daily = float(final_ret.mean())
    sigma_daily = float(final_ret.std(ddof=1)) if final_ret.size > 1 else 0.0
    if sigma_daily > _EPS:
        risk = var_cvar_analytic(1.0, mu_daily, sigma_daily, var_horizon, var_confidence)
    else:
        risk = {"var": 0.0, "cvar": 0.0, "var_pct": 0.0, "cvar_pct": 0.0}
    diagnostics["gbm"] = {"mu_daily": round(mu_daily, 6), "sigma_daily": round(sigma_daily, 6)}

    # 排序输出 (按最终权重降序)
    order = np.argsort(-w_final)
    weights: dict[str, float] = {}
    holdings: list[dict] = []
    for idx in order:
        sym = symbols[idx]
        w = float(w_final[idx])
        if w <= 1e-8:  # 权重过小视为不持仓
            continue
        weights[sym] = round(w, 6)
        holdings.append({
            "symbol": sym,
            "score": round(float(scores[idx]), 4),
            "weight": round(w, 6),
            "weight_pct": round(w * 100.0, 2),
        })

    cash = round(float(max(1.0 - gross, 0.0)), 6)
    weights["_cash"] = cash

    return {
        "weights": weights,
        "holdings": holdings,
        "gross": round(float(gross), 6),
        "cash": cash,
        "diagnostics": diagnostics,
        "risk": {
            "var": risk["var"],
            "cvar": risk["cvar"],
            "var_pct": risk["var_pct"],
            "cvar_pct": risk["cvar_pct"],
            "horizon": var_horizon,
            "confidence": var_confidence,
        },
    }
