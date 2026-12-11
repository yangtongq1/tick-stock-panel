"""绩效归因模块 — Brinson 归因 + 风格因子归因 + 换手成本归因。

纯 numpy/math 手写，零 scipy/sklearn/statsmodels 依赖。

Brinson 归因把组合相对基准的超额收益拆成三类:
  - 配置效应 (Allocation)    Σ (w_p,i − w_b,i) · r_b,i   超配/低配某行业
  - 选择效应 (Selection)     Σ w_b,i · (r_p,i − r_b,i)    行业内选股能力
  - 交互效应 (Interaction)   Σ (w_p,i − w_b,i) · (r_p,i − r_b,i)
  恒等式: 组合超额 = Allocation + Selection + Interaction

风格因子归因把组合收益分解到各风格因子暴露 × 因子多空收益。

换手成本归因量化佣金/印花税/滑点/冲击成本对净收益的侵蚀。
"""
from __future__ import annotations

import math

import numpy as np


def _safe_div(a: float, b: float, default: float = 0.0) -> float:
    return a / b if abs(b) > 1e-12 else default


def _sector_returns(
    weights: np.ndarray,
    returns: np.ndarray,
    sectors: list[str],
) -> tuple[dict[str, float], dict[str, float]]:
    """按行业聚合组合/基准的权重与加权收益。

    返回 (sector_weight, sector_return)。权重按行业内标的权重归一。
    """
    sw: dict[str, float] = {}
    sr_num: dict[str, float] = {}
    for w, r, s in zip(weights, returns, sectors, strict=False):
        s = s or "其他"
        sw[s] = sw.get(s, 0.0) + float(w)
        sr_num[s] = sr_num.get(s, 0.0) + float(w) * float(r)
    sw = {s: w for s, w in sw.items() if w > 0}
    sr = {s: _safe_div(sr_num.get(s, 0.0), sw[s]) for s in sw}
    return sw, sr


def brinson_attribution(
    port_weights: np.ndarray,
    port_returns: np.ndarray,
    port_sectors: list[str],
    bench_weights: np.ndarray,
    bench_returns: np.ndarray,
    bench_sectors: list[str],
) -> dict:
    """Brinson 绩效归因。

    参数均为「区间口径」: weights 为区间期初(或平均)权重, returns 为区间累计收益,
    sectors 为行业归属 (与权重/收益一一对应)。基准通常为全市场等权。

    返回 allocation/selection/interaction (标量) + 行业级明细 + 组合/基准总收益。
    """
    pw = np.asarray(port_weights, dtype=np.float64)
    pr = np.asarray(port_returns, dtype=np.float64)
    bw = np.asarray(bench_weights, dtype=np.float64)
    br = np.asarray(bench_returns, dtype=np.float64)

    port_w, port_r = _sector_returns(pw, pr, list(port_sectors))
    bench_w, bench_r = _sector_returns(bw, br, list(bench_sectors))

    sectors = sorted(set(port_w) | set(bench_w))
    alloc = select = inter = 0.0
    details: list[dict] = []
    for s in sectors:
        wp = port_w.get(s, 0.0)
        wb = bench_w.get(s, 0.0)
        rp = port_r.get(s, 0.0)
        rb = bench_r.get(s, 0.0)
        a = (wp - wb) * rb
        sel = wb * (rp - rb)
        it = (wp - wb) * (rp - rb)
        alloc += a
        select += sel
        inter += it
        details.append({
            "sector": s,
            "port_weight": round(wp, 6),
            "bench_weight": round(wb, 6),
            "port_return": round(rp, 6),
            "bench_return": round(rb, 6),
            "allocation": round(a, 6),
            "selection": round(sel, 6),
            "interaction": round(it, 6),
        })
    details.sort(key=lambda d: abs(d["allocation"] + d["selection"] + d["interaction"]), reverse=True)

    port_total = float(np.sum(pw * pr))
    bench_total = float(np.sum(bw * br))
    excess = port_total - bench_total
    return {
        "allocation": round(alloc, 6),
        "selection": round(select, 6),
        "interaction": round(inter, 6),
        "excess_return": round(excess, 6),
        "portfolio_return": round(port_total, 6),
        "benchmark_return": round(bench_total, 6),
        # 数值自检: 三项之和应等于超额收益 (浮点误差内)
        "identity_check": round(alloc + select + inter - excess, 9),
        "sectors": details,
    }


def factor_attribution(
    exposures: np.ndarray,
    factor_returns: np.ndarray,
    factor_names: list[str],
) -> dict:
    """风格因子归因: 组合对各风格因子的暴露 × 因子多空收益。

    exposures: (F,) 组合对各因子的截面暴露 (z-score 加权平均, 反向因子已取负号)
    factor_returns: (F,) 各因子区间累计多空收益 (top−bottom)
    贡献 = exposure · factor_return, 贡献之和 + 截距(市场) ≈ 组合超额。
    """
    e = np.asarray(exposures, dtype=np.float64)
    fr = np.asarray(factor_returns, dtype=np.float64)
    contrib = e * fr
    items = [
        {
            "factor": name,
            "exposure": round(float(e[i]), 4),
            "factor_return": round(float(fr[i]), 6),
            "contribution": round(float(contrib[i]), 6),
        }
        for i, name in enumerate(factor_names)
    ]
    items.sort(key=lambda d: abs(d["contribution"]), reverse=True)
    return {
        "factors": items,
        "total_attributed": round(float(np.sum(contrib)), 6),
        "active_factor_count": int(np.count_nonzero(np.abs(e) > 1e-9)),
    }


def turnover_cost(
    weights: np.ndarray,
    new_weights: np.ndarray,
    period_return: float,
    commission_rate: float = 0.0003,
    stamp_tax_rate: float = 0.0005,
    slippage_bps: float = 5.0,
    impact_bps_per_turnover: float = 10.0,
) -> dict:
    """换手成本归因: 从期初权重调仓到期初+换手后的权重, 量化交易成本。

    weights / new_weights: 期初/期末持仓权重 (等长, 现金不在此列)。
    period_return: 该区间毛收益 (未扣费)。
    - 佣金 = 双边成交额 × commission_rate
    - 印花税 = 卖出额 × stamp_tax_rate (A 股仅卖出征收)
    - 滑点 = 成交额 × slippage_bps/1e4
    - 冲击成本 = 换手率 × impact_bps_per_turnover/1e4 (与成交额成比例, 非线性近似)
    净收益 = 毛收益 − 总成本。
    """
    w0 = np.asarray(weights, dtype=np.float64)
    w1 = np.asarray(new_weights, dtype=np.float64)
    traded = np.abs(w1 - w0)
    # 单边换手率 = Σ|Δw|/2 (买入额=卖出额, A 股「换手率=成交额/市值」单边口径)
    turnover = float(np.sum(traded)) / 2.0

    buy_notional = turnover
    sell_notional = turnover
    commission = (buy_notional + sell_notional) * commission_rate  # 双边佣金
    stamp_tax = sell_notional * stamp_tax_rate  # 仅卖出印花税
    slippage = (buy_notional + sell_notional) * slippage_bps / 1e4
    impact = turnover * (impact_bps_per_turnover / 1e4)

    total_cost = commission + stamp_tax + slippage + impact
    net_return = period_return - total_cost
    return {
        "turnover": round(turnover, 6),
        "commission": round(commission, 8),
        "stamp_tax": round(stamp_tax, 8),
        "slippage": round(slippage, 8),
        "impact": round(impact, 8),
        "total_cost": round(total_cost, 8),
        "gross_return": round(period_return, 6),
        "net_return": round(net_return, 6),
        "cost_drag_bps": round(total_cost * 1e4, 2),
    }


def attribution_report(
    port_weights: np.ndarray,
    port_returns: np.ndarray,
    port_sectors: list[str],
    bench_weights: np.ndarray,
    bench_returns: np.ndarray,
    bench_sectors: list[str],
    exposures: np.ndarray | None = None,
    factor_returns: np.ndarray | None = None,
    factor_names: list[str] | None = None,
    cost: dict | None = None,
) -> dict:
    """汇总 Brinson + 风格 + 成本三类归因。"""
    report = {"brinson": brinson_attribution(
        port_weights, port_returns, port_sectors,
        bench_weights, bench_returns, bench_sectors,
    )}
    if exposures is not None and factor_returns is not None and factor_names:
        report["factor"] = factor_attribution(exposures, factor_returns, factor_names)
    if cost is not None:
        report["cost"] = cost
    return report
