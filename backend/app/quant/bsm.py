"""Black-Scholes-Merton (BSM) 期权定价 — 纯 math/numpy 手写。

欧式期权无红利 BSM 定价:
  Call: C = S·Φ(d1) - K·e^(-rT)·Φ(d2)
  Put : P = K·e^(-rT)·Φ(-d2) - S·Φ(-d1)
  d1  = [ln(S/K) + (r + σ²/2)·T] / (σ·√T)
  d2  = d1 - σ·√T

希腊字母 (对标的价 S / 波动率 σ / 时间 T / 无风险利率 r 的敏感度):
  Delta = Φ(d1)  (call);  Φ(d1) - 1  (put)
  Gamma = φ(d1) / (S·σ·√T)   (call = put)
  Vega  = S·φ(d1)·√T          (call = put, 对 σ)
  Theta = -S·φ(d1)·σ/(2√T) ∓ r·K·e^(-rT)·Φ(±d2)   (call 减 / put 加)
  Rho   = ±K·T·e^(-rT)·Φ(±d2)                       (call 加 / put 减)

隐含波动率用牛顿迭代 (vega 为导数), 收敛失败回退二分法。

用途: 对冲产品的期权尾部保护 (买 put 保护多头组合) 定价 + 风险敏感度。
零新增依赖 (math.erf / math.gamma / numpy)。
"""
from __future__ import annotations

import math

import numpy as np

__all__ = [
    "normal_cdf",
    "normal_pdf",
    "bsm_price",
    "bsm_greeks",
    "implied_volatility",
    "put_call_parity",
]

_EPS = 1e-12


def normal_cdf(x: float) -> float:
    """标准正态分布 CDF Φ(x) = 0.5·(1 + erf(x/√2))。"""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def normal_pdf(x: float) -> float:
    """标准正态分布 PDF φ(x) = e^(-x²/2) / √(2π)。"""
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _d1_d2(s: float, k: float, t: float, r: float, sigma: float) -> tuple[float, float]:
    if s <= 0 or k <= 0 or t <= 0 or sigma <= 0:
        raise ValueError("S/K/T/σ 必须为正")
    sqrt_t = math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    return d1, d2


def bsm_price(
    s: float,
    k: float,
    t: float,
    r: float,
    sigma: float,
    option_type: str = "call",
) -> float:
    """BSM 欧式期权价格。

    s: 标的现价, k: 行权价, t: 到期时间(年), r: 无风险利率(连续复利),
    sigma: 年化波动率, option_type: "call" / "put"。
    """
    d1, d2 = _d1_d2(s, k, t, r, sigma)
    discount = math.exp(-r * t)
    if option_type == "call":
        return s * normal_cdf(d1) - k * discount * normal_cdf(d2)
    if option_type == "put":
        return k * discount * normal_cdf(-d2) - s * normal_cdf(-d1)
    raise ValueError("option_type 必须是 'call' 或 'put'")


def bsm_greeks(
    s: float,
    k: float,
    t: float,
    r: float,
    sigma: float,
    option_type: str = "call",
) -> dict:
    """BSM 希腊字母。返回 delta/gamma/vega/theta/rho (均为绝对值口径)。

    theta 为「每过一年」的时间损耗 (实务常除以 365 转日); 其余为标准敏感度。
    """
    d1, d2 = _d1_d2(s, k, t, r, sigma)
    sqrt_t = math.sqrt(t)
    discount = math.exp(-r * t)
    phi_d1 = normal_pdf(d1)
    sign = 1.0 if option_type == "call" else -1.0

    delta = normal_cdf(d1) if option_type == "call" else normal_cdf(d1) - 1.0
    gamma = phi_d1 / (s * sigma * sqrt_t)
    vega = s * phi_d1 * sqrt_t
    # theta: 时间损耗 (call 与 put 的 d2 项符号相反)
    theta = -s * phi_d1 * sigma / (2.0 * sqrt_t) - sign * r * k * discount * normal_cdf(sign * d2)
    rho = sign * k * t * discount * normal_cdf(sign * d2)

    return {
        "delta": float(delta),
        "gamma": float(gamma),
        "vega": float(vega),
        "theta": float(theta),
        "rho": float(rho),
        "price": bsm_price(s, k, t, r, sigma, option_type),
    }


def implied_volatility(
    price: float,
    s: float,
    k: float,
    t: float,
    r: float,
    option_type: str = "call",
    *,
    max_iter: int = 100,
    tol: float = 1e-8,
) -> float:
    """隐含波动率: 牛顿迭代 (vega 导数), 失败回退二分法。

    返回使 BSM 价格等于市场价 price 的年化波动率 σ。
    """
    if price <= 0:
        raise ValueError("期权价格必须为正")

    # 二分法确定搜索区间 (σ ∈ [1e-6, 5.0])
    lo, hi = 1e-6, 5.0
    if bsm_price(s, k, t, r, lo, option_type) > price or bsm_price(s, k, t, r, hi, option_type) < price:
        # 价格超出可定价区间 (深度实值/虚值), 用二分法夹逼
        pass

    sigma = 0.3  # 初值
    for _ in range(max_iter):
        p = bsm_price(s, k, t, r, sigma, option_type)
        vega = bsm_greeks(s, k, t, r, sigma, option_type)["vega"]
        diff = p - price
        if abs(diff) < tol:
            return sigma
        if vega < _EPS:
            break
        sigma_new = sigma - diff / vega
        if sigma_new <= 0 or sigma_new > 5.0:
            break
        sigma = sigma_new

    # 回退二分法
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        p = bsm_price(s, k, t, r, mid, option_type)
        if abs(p - price) < tol:
            return mid
        if p < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def put_call_parity(
    call_price: float,
    put_price: float,
    s: float,
    k: float,
    t: float,
    r: float,
) -> float:
    """看涨-看跌平价校验: 残差 = C - P - (S - K·e^(-rT)), 应接近 0。"""
    return call_price - put_price - (s - k * math.exp(-r * t))
