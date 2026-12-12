"""Alpha191 因子库 — 国泰君安 191 个短周期价量因子 (GTJA Alpha191, 2017)。

复用 alpha101 的「节点树 + 分步物化」求值器核心 (见 alpha101.py 的架构说明)：
  - 复用 _Node / _node / _coerce / _cn / _materialize / _round_half_up
  - 复用通用算子 rank/delay/delta/ts_*/sum/mean/stddev/corr/cov/decay_linear 等
  - 新增 GTJA 特有算子: sma / wma(≈decay_linear) / lowday / highday /
    regbeta / sequence / count / sumif / ifelse(≈where)

与 alpha101 的关键语义差异:
  * GTJA 的 MAX(x, n) / MIN(x, n) (第二个参数为整数) 是**时序** ts_max/ts_min,
    与 TSMAX/TSMIN 同义; MAX(a, b) (两个表达式) 才是逐元素 max。翻译时据此区分。
  * sma(x, n, m) = 递归 EWMA: today = (m*x + (n-m)*prev) / n, 即 ewm(alpha=m/n)。
  * sequence(n) = 每股时序行号 1..T, regbeta(y, sequence, n) = y 对时间的滚动斜率
    (协方差平移不变性使其等价于对 [1..n] 回归)。

字段约定 (输入面板需含列):
  symbol, date, open, high, low, close, volume, amount, turnover_rate
  compute_alpha191 会先补算 vwap 与 returns (与 alpha101 相同口径)。

质量标记 (quality_flag):
  0 = ok; 1 = errata (论文公式有歧义, 按论文原始公式实现); 2 = stub (需
  Fama-French 因子暴露, 面板不提供, 无法计算 — 仅 #30)。
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
import polars as pl

# 复用 alpha101 节点树核心 + 通用算子 (临时列名沿用 _a101_ 前缀, compute 时统一清理)
from app.strategy.alpha101 import (
    _Node,
    _counter_var,
    _materialize,
    _round_half_up,
    _coerce,
    _cn,
    _col,
    _node,
    _fresh_name,
    # 通用算子别名
    R, D, Delta, Corr, Cov, Scale, TsRank, TsMin, TsMax, TsArgMax, TsArgMin,
    Sum, Mean, Std, Prod, Decay, SignedPow, Log, Abs, Sign,
    Add, Sub, Mul, Div, Neg, Pow, Lt, Gt, Le, Ge, Min, Max, Where,
    Adv, Ret,
    _vwap, _open, _high, _low, _close, _volume,
)

_FACTOR_PREFIX = "alpha191"


# ---------------------------------------------------------------------------
# GTJA 特有算子
# ---------------------------------------------------------------------------
def _sma(x, n: int, m: int) -> _Node:
    """GTJA SMA(X, N, M) — 递归 EWMA: today = (M*x + (N-M)*prev) / N。"""
    alpha = float(m) / float(n)
    return _node(_coerce(x).ewm_mean(alpha=alpha, ignore_nulls=True), "symbol", _cn(x))


def _lowday(x, n: int) -> _Node:
    """距今天到过去 N 日最低价的天数 (1=今日, n=最老)。"""
    return Add(TsArgMin(x, n), 1.0)


def _highday(x, n: int) -> _Node:
    """距今天到过去 N 日最高价的天数 (1=今日, n=最老)。"""
    return Add(TsArgMax(x, n), 1.0)


def _regbeta(y, x, n: int) -> _Node:
    """滚动 OLS 斜率: regress y on x, β = cov(x,y) / var(x)。"""
    return Div(Cov(x, y, n), Cov(x, x, n))


def _sequence() -> _Node:
    """每股时序行号 0..T-1 (用于 REGBETA(y, SEQUENCE(n)) 的时间趋势回归)。"""
    return _node(pl.int_range(pl.len()).cast(pl.Float64), "symbol")


def _count(cond, n: int) -> _Node:
    """过去 N 日内条件为真的天数。"""
    return _node(_coerce(cond).cast(pl.Float64).rolling_sum(_round_half_up(n)), "symbol", _cn(cond))


def _sumif(col, n: int, cond) -> _Node:
    """过去 N 日内满足 cond 的 col 求和。"""
    masked = pl.when(_coerce(cond).cast(pl.Boolean)).then(_coerce(col)).otherwise(0.0)
    return _node(masked.rolling_sum(_round_half_up(n)), "symbol", _cn(col, cond))


def _eq(x, y) -> _Node:
    return _node((_coerce(x) == _coerce(y)).cast(pl.Boolean), None, _cn(x, y))


def _not(x) -> _Node:
    return _node(~_coerce(x).cast(pl.Boolean), None, _cn(x))


def _and(a, b) -> _Node:
    """逐元素逻辑与 (返回 Float64 0/1, null 传播)。"""
    return _node(
        (_coerce(a).cast(pl.Boolean) & _coerce(b).cast(pl.Boolean)).cast(pl.Float64),
        None, _cn(a, b),
    )


def _or(a, b) -> _Node:
    """逐元素逻辑或 (返回 Float64 0/1, null 传播)。"""
    return _node(
        (_coerce(a).cast(pl.Boolean) | _coerce(b).cast(pl.Boolean)).cast(pl.Float64),
        None, _cn(a, b),
    )


def _cs_mean(x) -> _Node:
    """截面均值 (over date) — 用于基准代理因子 (#75/#149/#181/#182)。"""
    return _node(_coerce(x).mean(), "date", _cn(x))


def _gtja143() -> _Node:
    """GTJA #143 递归 SELF — 上涨日累计乘 close/delay, 其余 carry-forward, 首行 null。

    论文公式: ``C>DELAY(C,1) ? (C-DELAY(C,1))/DELAY(C,1)*SELF : SELF``
    采用经济上有意义的解读 (b): SELF_t = (1+ret_t)*SELF_{t-1} = (close/delay)*SELF_{t-1},
    即「仅在上涨日持有」的累计收益路径。
    """
    def mat(frame: pl.DataFrame, node: _Node) -> pl.DataFrame:
        def f(g: pl.DataFrame) -> pl.DataFrame:
            c = g["close"].to_numpy().astype(float)
            m = len(c)
            out = np.full(m, np.nan)
            if m >= 2:
                prev = np.empty(m)
                prev[0] = np.nan
                prev[1:] = c[:-1]
                factor = np.where(c > prev, c / prev, 1.0)
                factor[0] = np.nan
                out[1:] = np.cumprod(factor[1:])
            return g.with_columns(pl.Series(node.name, out, dtype=pl.Float64))
        return frame.group_by("symbol", maintain_order=True).map_groups(f)
    return _Node(_fresh_name(), None, "symbol", (), False, mat)


def _tr_normalized() -> _Node:
    """GTJA #55/#137 共享的「TR 归一化价变动量」(单日, 未求和)。

    论文公式核心项: ``16*(C-D(C,1)+(C-O)/2+D(C,1)-D(O,1)) / (asymmetric TR) * MAX(|H-D(C,1)|,|L-D(C,1)|)``
    不对称 TR 归一化分母取三支 (p1/p2/p3 分别对应三种波动形态) 中最大者对应的加权和。
    """
    c, o, h, l = _close, _open, _high, _low
    pc, po, pl_ = D(c, 1), D(o, 1), D(l, 1)
    p1 = Abs(Sub(h, pc))
    p2 = Abs(Sub(l, pc))
    p3 = Abs(Sub(h, pl_))
    p4 = Abs(Sub(pc, po))
    var1 = Add(Add(p1, Div(p2, 2.0)), Div(p4, 4.0))
    var2 = Add(Add(p2, Div(p1, 2.0)), Div(p4, 4.0))
    var3 = Add(p3, Div(p4, 4.0))
    cond_a = And(Gt(p1, p2), Gt(p1, p3))
    cond_b = And(Gt(p2, p3), Gt(p2, p1))
    denom = Where(cond_a, var1, Where(cond_b, var2, var3))
    accel = Add(Sub(c, pc), Add(Div(Sub(c, o), 2.0), Sub(pc, po)))
    return Mul(Div(Mul(16.0, accel), denom), Max(p1, p2))


# GTJA 别名
Sma = _sma
LowDay, HighDay = _lowday, _highday
RegBeta, Seq = _regbeta, _sequence
Count, SumIf = _count, _sumif
Not, And, Or = _not, _and, _or
CsMean = _cs_mean
Wma = Decay  # GTJA WMA 与 DECAYLINEAR 均等价于「最新权重最高」的线性加权 (== alpha101 decay_linear)

# 补充基础列节点 (alpha101 未暴露)
_turn = _col("turnover_rate")
_amount = _col("amount")


# ---------------------------------------------------------------------------
# 191 因子定义: (id, formula_text, direction, builder)
# ---------------------------------------------------------------------------
def _alpha191_builders() -> list[tuple[int, str, str, Callable[[], _Node] | None]]:
    return [
        (1, "(-1*CORR(RANK(DELTA(LOG(VOLUME),1)),RANK((CLOSE-OPEN)/OPEN),6))", "reverse",
         lambda: Neg(Corr(R(Delta(Log(_volume), 1)), R(Div(Sub(_close, _open), _open)), 6))),
        (2, "(-1*DELTA(((CLOSE-LOW)-(HIGH-CLOSE))/(HIGH-LOW),1))", "reverse",
         lambda: Neg(Delta(Div(Sub(Sub(_close, _low), Sub(_high, _close)), Sub(_high, _low)), 1))),
        (3, "SUM((CLOSE=DELAY(CLOSE,1)?0:CLOSE-(CLOSE>DELAY(CLOSE,1)?MIN(LOW,DELAY(CLOSE,1)):MAX(HIGH,DELAY(CLOSE,1)))),6)", "normal",
         lambda: Sum(Where(_eq(_close, D(_close, 1)), 0.0,
                           Sub(_close, Where(Gt(_close, D(_close, 1)),
                                             Min(_low, D(_close, 1)), Max(_high, D(_close, 1))))), 6)),
        (4, "IF((MEAN(CLOSE,8)+STD(CLOSE,8))<MEAN(CLOSE,2))-1 ELIF(MEAN(CLOSE,2)<(MEAN(CLOSE,8)-STD(CLOSE,8)))1 ELIF(VOLUME/MEAN(VOLUME,20)>=1)1 ELSE -1", "normal",
         lambda: Where(Lt(Add(Mean(_close, 8), Std(_close, 8)), Mean(_close, 2)), -1.0,
                       Where(Lt(Mean(_close, 2), Sub(Mean(_close, 8), Std(_close, 8))), 1.0,
                             Where(Ge(Div(_volume, Mean(_volume, 20)), 1.0), 1.0, -1.0)))),
        (5, "(-1*TSMAX(CORR(TSRANK(VOLUME,5),TSRANK(HIGH,5),5),3))", "reverse",
         lambda: Neg(TsMax(Corr(TsRank(_volume, 5), TsRank(_high, 5), 5), 3))),
        (6, "(RANK(SIGN(DELTA((OPEN*0.85+HIGH*0.15),4)))*-1)", "reverse",
         lambda: Neg(R(Sign(Delta(Add(Mul(_open, 0.85), Mul(_high, 0.15)), 4))))),
        (7, "((RANK(MAX(VWAP-CLOSE,3))+RANK(MIN(VWAP-CLOSE,3)))*RANK(DELTA(VOLUME,3)))", "normal",
         lambda: Mul(Add(R(TsMax(Sub(_vwap(), _close), 3)), R(TsMin(Sub(_vwap(), _close), 3))),
                     R(Delta(_volume, 3)))),
        (8, "(RANK(DELTA(((HIGH+LOW)/2)*0.2+VWAP*0.8,4)*-1))", "reverse",
         lambda: R(Neg(Delta(Add(Mul(Div(Add(_high, _low), 2), 0.2), Mul(_vwap(), 0.8)), 4)))),
        (9, "SMA(((H+L)/2-(DELAY(H,1)+DELAY(L,1))/2)*(H-L)/VOLUME,7,2)", "normal",
         lambda: Sma(Mul(Sub(Div(Add(_high, _low), 2), Div(Add(D(_high, 1), D(_low, 1)), 2)),
                         Div(Sub(_high, _low), _volume)), 7, 2)),
        (10, "(RANK(MAX(((RET<0)?STD(RET,20):CLOSE)^2,5)))", "reverse",
         lambda: R(TsMax(Pow(Where(Lt(Ret(), 0), Std(Ret(), 20), _close), 2.0), 5))),
        (11, "SUM(((2*CLOSE-LOW-HIGH)/(HIGH-LOW))*VOLUME,6)", "normal",
         lambda: Sum(Mul(Div(Sub(Sub(Mul(2.0, _close), _low), _high), Sub(_high, _low)), _volume), 6)),
        (12, "(RANK(OPEN-SUM(VWAP,10)/10)*(-1*RANK(ABS(CLOSE-VWAP))))", "reverse",
         lambda: Mul(R(Sub(_open, Div(Sum(_vwap(), 10), 10))), Neg(R(Abs(Sub(_close, _vwap())))))),
        (13, "(((HIGH*LOW)^0.5)-VWAP)", "normal",
         lambda: Sub(Pow(Mul(_high, _low), 0.5), _vwap())),
        (14, "(CLOSE-DELAY(CLOSE,5))", "normal",
         lambda: Sub(_close, D(_close, 5))),
        (15, "(OPEN/DELAY(CLOSE,1)-1)", "normal",
         lambda: Sub(Div(_open, D(_close, 1)), 1.0)),
        (16, "(-1*TSMAX(RANK(CORR(RANK(VOLUME),RANK(VWAP),5)),5))", "reverse",
         lambda: Neg(TsMax(R(Corr(R(_volume), R(_vwap()), 5)), 5))),
        (17, "(RANK(VWAP-MAX(VWAP,15))^DELTA(CLOSE,5))", "reverse",
         lambda: Pow(R(Sub(_vwap(), TsMax(_vwap(), 15))), Delta(_close, 5))),
        (18, "(CLOSE/DELAY(CLOSE,5))", "normal",
         lambda: Div(_close, D(_close, 5))),
        (19, "IF(VWAP<DELAY(VWAP,6))(VWAP-DELAY(VWAP,6))/DELAY(VWAP,6) ELIF VWAP==DELAY(VWAP,6) 0 ELSE (VWAP-DELAY(VWAP,6))/VWAP", "normal",
         lambda: Where(Lt(_vwap(), D(_vwap(), 6)), Div(Sub(_vwap(), D(_vwap(), 6)), D(_vwap(), 6)),
                       Where(_eq(_vwap(), D(_vwap(), 6)), 0.0, Div(Sub(_vwap(), D(_vwap(), 6)), _vwap())))),
        (20, "((VWAP-DELAY(VWAP,6))/DELAY(VWAP,6)*100)", "normal",
         lambda: Mul(Div(Sub(_vwap(), D(_vwap(), 6)), D(_vwap(), 6)), 100.0)),
        (21, "REGBETA(MEAN(CLOSE,6),SEQUENCE(6))", "reverse",
         lambda: RegBeta(Mean(_close, 6), Seq(), 6)),
        (22, "SMA((CLOSE-MEAN(CLOSE,6))/MEAN(CLOSE,6)-DELAY((CLOSE-MEAN(CLOSE,6))/MEAN(CLOSE,6),3),12,1)", "reverse",
         lambda: Sma(Sub(Div(Sub(_close, Mean(_close, 6)), Mean(_close, 6)),
                         D(Div(Sub(_close, Mean(_close, 6)), Mean(_close, 6)), 3)), 12, 1)),
        (23, "SMA(C>DELAY(C,1)?STD(C,20):0,20,1)/(SMA(C>DELAY(C,1)?STD(C,20):0,20,1)+SMA(!(C>DELAY(C,1))?STD(C,20):0,20,1))*100", "normal",
         lambda: (lambda c: Mul(Div(Sma(Where(c, Std(_close, 20), 0.0), 20, 1),
                                    Add(Sma(Where(c, Std(_close, 20), 0.0), 20, 1),
                                        Sma(Where(_not(c), Std(_close, 20), 0.0), 20, 1))), 100.0))(Gt(_close, D(_close, 1)))),
        (24, "SMA(CLOSE-DELAY(CLOSE,5),5,1)", "normal",
         lambda: Sma(Sub(_close, D(_close, 5)), 5, 1)),
        (25, "(-1*RANK(DELTA(CLOSE,7)*(1-RANK(DECAYLINEAR(VOLUME/MEAN(VOLUME,20),9)))))*(1+RANK(SUM(RET,250)))", "reverse",
         lambda: Mul(Neg(R(Mul(Delta(_close, 7), Sub(1.0, R(Decay(Div(_volume, Mean(_volume, 20)), 9)))))),
                     Add(1.0, R(Sum(Ret(), 250))))),
        (26, "(MEAN(CLOSE,7)-CLOSE)+CORR(VWAP,DELAY(CLOSE,5),230)", "normal",
         lambda: Add(Sub(Mean(_close, 7), _close), Corr(_vwap(), D(_close, 5), 230))),
        (27, "WMA(((CLOSE/DELAY(CLOSE,3)-1)*100+(CLOSE/DELAY(CLOSE,6)-1)*100),12)", "normal",
         lambda: Wma(Add(Mul(Sub(Div(_close, D(_close, 3)), 1.0), 100.0),
                         Mul(Sub(Div(_close, D(_close, 6)), 1.0), 100.0)), 12)),
        (28, "3*SMA((CLOSE-TSMIN(LOW,9))/(TSMAX(HIGH,9)-TSMIN(LOW,9))*100,3,1)-2*SMA(SMA((CLOSE-TSMIN(LOW,9))/(TSMAX(HIGH,9)-TSMIN(LOW,9))*100,3,1),3,1)", "normal",
         lambda: (lambda inner: Sub(Mul(3.0, Sma(inner, 3, 1)), Mul(2.0, Sma(Sma(inner, 3, 1), 3, 1))))(
             Mul(Div(Sub(_close, TsMin(_low, 9)), Sub(TsMax(_high, 9), TsMin(_low, 9))), 100.0))),
        (29, "(CLOSE-DELAY(CLOSE,6))/DELAY(CLOSE,6)*VOLUME", "normal",
         lambda: Mul(Div(Sub(_close, D(_close, 6)), D(_close, 6)), _volume)),
        (30, "WMA((REGRESI(CLOSE/DELAY(CLOSE)-1,MKT,SMB,HML,60))^2,20)", "normal", None),  # stub: Fama-French
        (31, "(CLOSE-MEAN(CLOSE,12))/MEAN(CLOSE,12)*100", "reverse",
         lambda: Mul(Div(Sub(_close, Mean(_close, 12)), Mean(_close, 12)), 100.0)),
        (32, "-1*SUM(RANK(CORR(RANK(HIGH),RANK(VOLUME),3)),3)", "reverse",
         lambda: Neg(Sum(R(Corr(R(_high), R(_volume), 3)), 3))),
        (33, "((-1*TSMIN(LOW,5)+DELAY(TSMIN(LOW,5),5))*RANK((SUM(RET,240)-SUM(RET,20))/220))*TSRANK(VOLUME,5)", "normal",
         lambda: Mul(Mul(Add(Neg(TsMin(_low, 5)), D(TsMin(_low, 5), 5)),
                         R(Div(Sub(Sum(Ret(), 240), Sum(Ret(), 20)), 220))),
                     TsRank(_volume, 5))),
        (34, "MEAN(CLOSE,12)/CLOSE", "reverse",
         lambda: Div(Mean(_close, 12), _close)),
        (35, "MIN(RANK(DECAYLINEAR(DELTA(OPEN,1),15)),RANK(DECAYLINEAR(CORR(VOLUME,OPEN*0.65+CLOSE*0.35,17),7)))*-1", "reverse",
         lambda: Neg(Min(R(Decay(Delta(_open, 1), 15)),
                         R(Decay(Corr(_volume, Add(Mul(_open, 0.65), Mul(_close, 0.35)), 17), 7))))),
        (36, "RANK(SUM(CORR(RANK(VOLUME),RANK(VWAP),6),2))", "normal",
         lambda: R(Sum(Corr(R(_volume), R(_vwap()), 6), 2))),
        (37, "-1*RANK((SUM(OPEN,5)*SUM(RET,5))-DELAY(SUM(OPEN,5)*SUM(RET,5),10))", "reverse",
         lambda: Neg(R(Sub(Mul(Sum(_open, 5), Sum(Ret(), 5)),
                           D(Mul(Sum(_open, 5), Sum(Ret(), 5)), 10))))),
        (38, "(MEAN(HIGH,20)<HIGH)?(-1*DELTA(HIGH,2)):0", "reverse",
         lambda: Where(Gt(_high, Mean(_high, 20)), Neg(Delta(_high, 2)), 0.0)),
        (39, "(RANK(DECAYLINEAR(DELTA(CLOSE,2),8))-RANK(DECAYLINEAR(CORR(VWAP*0.3+OPEN*0.7,SUM(MEAN(VOLUME,180),37),14),12)))*-1", "reverse",
         lambda: Neg(Sub(R(Decay(Delta(_close, 2), 8)),
                         R(Decay(Corr(Add(Mul(_vwap(), 0.3), Mul(_open, 0.7)),
                                      Sum(Mean(_volume, 180), 37), 14), 12))))),
        (40, "SUM((CLOSE>DELAY(CLOSE,1)?VOLUME:0),26)/SUM((CLOSE<=DELAY(CLOSE,1)?VOLUME:0),26)*100", "normal",
         lambda: Mul(Div(Sum(Where(Gt(_close, D(_close, 1)), _volume, 0.0), 26),
                         Sum(Where(Le(_close, D(_close, 1)), _volume, 0.0), 26)), 100.0)),
        (41, "RANK(TSMAX(DELTA(VWAP,3),5))*-1", "reverse",
         lambda: Neg(R(TsMax(Delta(_vwap(), 3), 5)))),
        (42, "-1*RANK(STD(HIGH,10))*CORR(HIGH,VOLUME,10)", "reverse",
         lambda: Neg(Mul(R(Std(_high, 10)), Corr(_high, _volume, 10)))),
        (43, "SUM((C>DELAY(C,1)?V:(C<DELAY(C,1)?-V:0)),6)", "normal",
         lambda: Sum(Where(Gt(_close, D(_close, 1)), _volume,
                           Where(Lt(_close, D(_close, 1)), Neg(_volume), 0.0)), 6)),
        (44, "TSRANK(DECAYLINEAR(CORR(LOW,MEAN(VOLUME,10),7),6),4)+TSRANK(DECAYLINEAR(DELTA(VWAP,3),10),15)", "normal",
         lambda: Add(TsRank(Decay(Corr(_low, Mean(_volume, 10), 7), 6), 4),
                     TsRank(Decay(Delta(_vwap(), 3), 10), 15))),
        (45, "RANK(DELTA(C*0.6+O*0.4,1))*RANK(CORR(VWAP,MEAN(VOLUME,150),15))", "reverse",
         lambda: Mul(R(Delta(Add(Mul(_close, 0.6), Mul(_open, 0.4)), 1)),
                     R(Corr(_vwap(), Mean(_volume, 150), 15)))),
        (46, "(MEAN(C,3)+MEAN(C,6)+MEAN(C,12)+MEAN(C,24))/(4*C)", "reverse",
         lambda: Div(Add(Add(Add(Mean(_close, 3), Mean(_close, 6)), Mean(_close, 12)), Mean(_close, 24)),
                     Mul(4.0, _close))),
        (47, "SMA((TSMAX(H,6)-C)/(TSMAX(H,6)-TSMIN(L,6))*100,9,1)", "reverse",
         lambda: Sma(Mul(Div(Sub(TsMax(_high, 6), _close), Sub(TsMax(_high, 6), TsMin(_low, 6))), 100.0), 9, 1)),
        (48, "-1*RANK(SIGN(C-D(C,1))+SIGN(D(C,1)-D(C,2))+SIGN(D(C,2)-D(C,3)))*SUM(V,5)/SUM(V,20)", "reverse",
         lambda: Neg(Mul(R(Add(Add(Sign(Delta(_close, 1)), Sign(Delta(D(_close, 1), 1))),
                                Sign(Delta(D(_close, 2), 1)))),
                         Div(Sum(_volume, 5), Sum(_volume, 20))))),
        (49, "SUM((!cond?part:0),12)/(SUM((!cond?part:0),12)+SUM((cond?part:0),12)) where cond=(H+L)>=(D(H,1)+D(L,1)), part=MAX(|H-D(H,1)|,|L-D(L,1)|)", "reverse",
         lambda: (lambda cond, part: Div(SumIf(part, 12, Not(cond)),
                                          Add(SumIf(part, 12, Not(cond)), SumIf(part, 12, cond))))(
             Ge(Add(_high, _low), Add(D(_high, 1), D(_low, 1))),
             Max(Abs(Sub(_high, D(_high, 1))), Abs(Sub(_low, D(_low, 1)))))),
        (50, "SUM(!cond1?part:0,12)/(SUM(!cond1?part:0,12)+SUM(!cond2?part:0,12))-SUM(!cond2?part:0,12)/(SUM(!cond2?part:0,12)+SUM(!cond1?part:0,12))", "reverse",
         lambda: (lambda part, c1, c2: Sub(
             Div(SumIf(part, 12, Not(c1)), Add(SumIf(part, 12, Not(c1)), SumIf(part, 12, Not(c2)))),
             Div(SumIf(part, 12, Not(c2)), Add(SumIf(part, 12, Not(c2)), SumIf(part, 12, Not(c1))))))(
             Max(Abs(Sub(_high, D(_high, 1))), Abs(Sub(_low, D(_low, 1)))),
             Le(Add(_high, _low), Add(D(_high, 1), D(_low, 1))),
             Ge(Add(_high, _low), Add(D(_high, 1), D(_low, 1))))),
        (51, "SUM(!cond1?part:0,12)/(SUM(!cond1?part:0,12)+SUM(!cond2?part:0,12))", "reverse",
         lambda: (lambda part, c1, c2: Div(SumIf(part, 12, Not(c1)),
                                            Add(SumIf(part, 12, Not(c1)), SumIf(part, 12, Not(c2)))))(
             Max(Abs(Sub(_high, D(_high, 1))), Abs(Sub(_low, D(_low, 1)))),
             Le(Add(_high, _low), Add(D(_high, 1), D(_low, 1))),
             Ge(Add(_high, _low), Add(D(_high, 1), D(_low, 1))))),
        (52, "SUM(MAX(0,H-D((H+L+C)/3,1)),26)/SUM(MAX(0,D((H+L+C)/3,1)-L),26)*100", "normal",
         lambda: (lambda tp: Mul(Div(
             Sum(Max(Sub(_high, D(tp, 1)), 0.0), 26),
             Sum(Max(Sub(D(tp, 1), _low), 0.0), 26)), 100.0))(Div(Add(Add(_high, _low), _close), 3.0))),
        (53, "COUNT(CLOSE>DELAY(CLOSE,1),12)/12*100", "normal",
         lambda: Mul(Div(Count(Gt(_close, D(_close, 1)), 12), 12.0), 100.0)),
        (54, "-1*RANK(STD(|C-O|+(C-O),10)+CORR(C,O,10))", "reverse",
         lambda: Neg(R(Add(Std(Add(Abs(Sub(_close, _open)), Sub(_close, _open)), 10),
                           Corr(_close, _open, 10))))),
        (55, "SUM(16*(C-D(C,1)+(C-O)/2+D(C,1)-D(O,1))/TR*MAX(|H-D(C,1)|,|L-D(C,1)|),20)", "normal",
         lambda: Sum(_tr_normalized(), 20)),
        (56, "RANK(OPEN-TSMIN(OPEN,12))<RANK(RANK(CORR(SUM((H+L)/2,19),SUM(MEAN(V,40),19),13))^5)  (0/1)", "reverse",
         lambda: (lambda mid: Lt(R(Sub(_open, TsMin(_open, 12))),
                                 R(Pow(R(Corr(Sum(mid, 19), Sum(Mean(_volume, 40), 19), 13)), 5.0))))(
             Div(Add(_high, _low), 2.0))),
        (57, "SMA((C-TSMIN(L,9))/(TSMAX(H,9)-TSMIN(L,9))*100,3,1)", "normal",
         lambda: Sma(Mul(Div(Sub(_close, TsMin(_low, 9)), Sub(TsMax(_high, 9), TsMin(_low, 9))), 100.0), 3, 1)),
        (58, "COUNT(CLOSE>DELAY(CLOSE,1),20)/20*100", "normal",
         lambda: Mul(Div(Count(Gt(_close, D(_close, 1)), 20), 20.0), 100.0)),
        (59, "SUM((C=D(C,1)?0:C-(C>D(C,1)?MIN(L,D(C,1)):MAX(H,D(C,1)))),20)", "reverse",
         lambda: Sum(Where(_eq(_close, D(_close, 1)), 0.0,
                           Sub(_close, Where(Gt(_close, D(_close, 1)),
                                             Min(_low, D(_close, 1)), Max(_high, D(_close, 1))))), 20)),
        (60, "SUM(((C-L)-(H-C))/(H-L)*VOLUME,20)", "normal",
         lambda: Sum(Mul(Div(Sub(Sub(_close, _low), Sub(_high, _close)), Sub(_high, _low)), _volume), 20)),
        (61, "MAX(RANK(DECAYLINEAR(DELTA(VWAP,1),12)),RANK(DECAYLINEAR(RANK(CORR(LOW,MEAN(V,80),8)),17)))*-1", "reverse",
         lambda: Neg(Max(R(Decay(Delta(_vwap(), 1), 12)),
                         R(Decay(R(Corr(_low, Mean(_volume, 80), 8)), 17))))),
        (62, "-1*CORR(HIGH,RANK(TURN),5)", "reverse",
         lambda: Neg(Corr(_high, R(_turn), 5))),
        (63, "SMA(MAX(C-D(C,1),0),6,1)/SMA(|C-D(C,1)|,6,1)*100", "normal",
         lambda: Mul(Div(Sma(Max(Delta(_close, 1), 0.0), 6, 1), Sma(Abs(Delta(_close, 1)), 6, 1)), 100.0)),
        (64, "MAX(RANK(DECAYLINEAR(CORR(RANK(VWAP),RANK(VOLUME),4),4)),RANK(DECAYLINEAR(TSMAX(CORR(RANK(CLOSE),RANK(MEAN(V,60)),4),13),14)))*-1", "reverse",
         lambda: Neg(Max(R(Decay(Corr(R(_vwap()), R(_volume), 4), 4)),
                         R(Decay(TsMax(Corr(R(_close), R(Mean(_volume, 60)), 4), 13), 14))))),
        (65, "MEAN(CLOSE,6)/CLOSE", "reverse",
         lambda: Div(Mean(_close, 6), _close)),
        (66, "(CLOSE-MEAN(CLOSE,6))/MEAN(CLOSE,6)*100", "reverse",
         lambda: Mul(Div(Sub(_close, Mean(_close, 6)), Mean(_close, 6)), 100.0)),
        (67, "SMA(MAX(C-D(C,1),0),24,1)/SMA(|C-D(C,1)|,24,1)*100", "normal",
         lambda: Mul(Div(Sma(Max(Delta(_close, 1), 0.0), 24, 1), Sma(Abs(Delta(_close, 1)), 24, 1)), 100.0)),
        (68, "SMA(((H+L)/2-(D(H,1)+D(L,1))/2)*(H-L)/V,15,2)", "normal",
         lambda: Sma(Mul(Sub(Div(Add(_high, _low), 2.0), Div(Add(D(_high, 1), D(_low, 1)), 2.0)),
                         Div(Sub(_high, _low), _volume)), 15, 2)),
        (69, "DTM/DBM 20日非对称动量比", "normal",
         lambda: (lambda dtm, dbm: (lambda sdtm, sdbm: Where(
             Gt(sdtm, sdbm), Div(Sub(sdtm, sdbm), sdtm),
             Where(_eq(sdtm, sdbm), 0.0, Div(Sub(sdtm, sdbm), sdbm))))(Sum(dtm, 20), Sum(dbm, 20)))(
             Where(Le(_open, D(_open, 1)), 0.0, Max(Sub(_high, _open), Sub(_open, D(_open, 1)))),
             Where(Ge(_open, D(_open, 1)), 0.0, Max(Sub(_open, _low), Sub(_open, D(_open, 1)))))),
        (70, "STD(AMOUNT,6)", "normal",
         lambda: Std(_amount, 6)),
        (71, "(CLOSE-MEAN(CLOSE,24))/MEAN(CLOSE,24)*100", "reverse",
         lambda: Mul(Div(Sub(_close, Mean(_close, 24)), Mean(_close, 24)), 100.0)),
        (72, "SMA((TSMAX(H,6)-C)/(TSMAX(H,6)-TSMIN(L,6))*100,15,1)", "reverse",
         lambda: Sma(Mul(Div(Sub(TsMax(_high, 6), _close), Sub(TsMax(_high, 6), TsMin(_low, 6))), 100.0), 15, 1)),
        (73, "-1*TSRANK(DECAYLINEAR(DECAYLINEAR(CORR(C,V,10),16),4),5)-RANK(DECAYLINEAR(CORR(VWAP,MEAN(V,30),4),3))", "reverse",
         lambda: Sub(Neg(TsRank(Decay(Decay(Corr(_close, _volume, 10), 16), 4), 5)),
                     R(Decay(Corr(_vwap(), Mean(_volume, 30), 4), 3)))),
        (74, "RANK(CORR(SUM(L*0.35+VWAP*0.65,20),SUM(MEAN(V,40),20),7))+RANK(CORR(RANK(VWAP),RANK(VOLUME),6))", "normal",
         lambda: Add(R(Corr(Sum(Add(Mul(_low, 0.35), Mul(_vwap(), 0.65)), 20),
                            Sum(Mean(_volume, 40), 20), 7)),
                     R(Corr(R(_vwap()), R(_volume), 6)))),
        (75, "COUNT(C>O&BENCH_C<BENCH_O,50)/COUNT(BENCH_C<BENCH_O,50) (基准代理=截面均值收益)", "normal",
         lambda: (lambda b: Div(Count(And(Gt(_close, _open), Lt(b, 0.0)), 50),
                                Count(Lt(b, 0.0), 50)))(CsMean(Ret()))),
        (76, "STD(|RET|/V,20)/MEAN(|RET|/V,20)", "reverse",
         lambda: Div(Std(Div(Abs(Ret()), _volume), 20), Mean(Div(Abs(Ret()), _volume), 20))),
        (77, "MIN(RANK(DECAYLINEAR(((H+L)/2+H)-(VWAP+H),20)),RANK(DECAYLINEAR(CORR((H+L)/2,MEAN(V,40),3),6)))", "reverse",
         lambda: (lambda mid: Min(R(Decay(Sub(Add(mid, _high), Add(_vwap(), _high)), 20)),
                                  R(Decay(Corr(mid, Mean(_volume, 40), 3), 6))))(Div(Add(_high, _low), 2.0))),
        (78, "((H+L+C)/3-MA((H+L+C)/3,12))/(0.015*MEAN(|C-MEAN((H+L+C)/3,12)|,12))", "normal",
         lambda: (lambda tp: Div(Sub(tp, Mean(tp, 12)),
                                 Mul(0.015, Mean(Abs(Sub(_close, Mean(tp, 12))), 12))))(
             Div(Add(Add(_high, _low), _close), 3.0))),
        (79, "SMA(MAX(C-D(C,1),0),12,1)/SMA(|C-D(C,1)|,12,1)*100", "normal",
         lambda: Mul(Div(Sma(Max(Delta(_close, 1), 0.0), 12, 1), Sma(Abs(Delta(_close, 1)), 12, 1)), 100.0)),
        (80, "(V-DELAY(V,5))/DELAY(V,5)*100", "normal",
         lambda: Mul(Div(Sub(_volume, D(_volume, 5)), D(_volume, 5)), 100.0)),
        (81, "SMA(VOLUME,21,2)", "normal",
         lambda: Sma(_volume, 21, 2)),
        (82, "SMA((TSMAX(H,6)-C)/(TSMAX(H,6)-TSMIN(L,6))*100,20,1)", "reverse",
         lambda: Sma(Mul(Div(Sub(TsMax(_high, 6), _close), Sub(TsMax(_high, 6), TsMin(_low, 6))), 100.0), 20, 1)),
        (83, "-1*RANK(COVARIANCE(RANK(HIGH),RANK(VOLUME),5))", "reverse",
         lambda: Neg(R(Cov(R(_high), R(_volume), 5)))),
        (84, "SUM((C>D(C,1)?V:(C<D(C,1)?-V:0)),20)", "normal",
         lambda: Sum(Where(Gt(_close, D(_close, 1)), _volume,
                           Where(Lt(_close, D(_close, 1)), Neg(_volume), 0.0)), 20)),
        (85, "TSRANK(V/MEAN(V,20),20)*TSRANK(-1*DELTA(C,7),8)", "reverse",
         lambda: Mul(TsRank(Div(_volume, Mean(_volume, 20)), 20), TsRank(Neg(Delta(_close, 7)), 8))),
        (86, "(0.25<(D(C,20)-D(C,10))/10-(D(C,10)-C)/10)?-1:((D(C,20)-D(C,10))/10-(D(C,10)-C)/10<0?1:-1*(C-D(C,1)))", "reverse",
         lambda: (lambda d: Where(Gt(d, 0.25), -1.0, Where(Lt(d, 0.0), 1.0, Neg(Delta(_close, 1)))))(
             Sub(Div(Sub(D(_close, 20), D(_close, 10)), 10.0), Div(Sub(D(_close, 10), _close), 10.0)))),
        (87, "(RANK(DECAYLINEAR(DELTA(VWAP,4),7))+TSRANK(DECAYLINEAR((L-VWAP)/(O-(H+L)/2),11),7))*-1", "reverse",
         lambda: Neg(Add(R(Decay(Delta(_vwap(), 4), 7)),
                         TsRank(Decay(Div(Sub(_low, _vwap()), Sub(_open, Div(Add(_high, _low), 2.0))), 11), 7)))),
        (88, "(C-DELAY(C,20))/DELAY(C,20)*100", "normal",
         lambda: Mul(Div(Sub(_close, D(_close, 20)), D(_close, 20)), 100.0)),
        (89, "2*(SMA(C,13,2)-SMA(C,27,2)-SMA(SMA(C,13,2)-SMA(C,27,2),10,2))", "normal",
         lambda: Mul(2.0, Sub(Sub(Sma(_close, 13, 2), Sma(_close, 27, 2)),
                              Sma(Sub(Sma(_close, 13, 2), Sma(_close, 27, 2)), 10, 2)))),
        (90, "-1*RANK(CORR(RANK(VWAP),RANK(VOLUME),5))", "reverse",
         lambda: Neg(R(Corr(R(_vwap()), R(_volume), 5)))),
        (91, "-1*RANK(C-TSMAX(C,5))*RANK(CORR(MEAN(V,40),L,5))", "reverse",
         lambda: Neg(Mul(R(Sub(_close, TsMax(_close, 5))), R(Corr(Mean(_volume, 40), _low, 5))))),
        (92, "MAX(RANK(DECAYLINEAR(DELTA(C*0.35+VWAP*0.65,2),3)),TSRANK(DECAYLINEAR(|CORR(MEAN(V,180),C,13)|,5),15))*-1", "reverse",
         lambda: Neg(Max(R(Decay(Delta(Add(Mul(_close, 0.35), Mul(_vwap(), 0.65)), 2), 3)),
                         TsRank(Decay(Abs(Corr(Mean(_volume, 180), _close, 13)), 5), 15)))),
        (93, "SUM((O>=D(O,1)?0:MAX(O-L,O-D(O,1))),20)", "normal",
         lambda: Sum(Where(Ge(_open, D(_open, 1)), 0.0, Max(Sub(_open, _low), Sub(_open, D(_open, 1)))), 20)),
        (94, "SUM((C>D(C,1)?V:(C<D(C,1)?-V:0)),30)", "normal",
         lambda: Sum(Where(Gt(_close, D(_close, 1)), _volume,
                           Where(Lt(_close, D(_close, 1)), Neg(_volume), 0.0)), 30)),
        (95, "STD(AMOUNT,20)", "normal",
         lambda: Std(_amount, 20)),
        (96, "SMA(SMA((C-TSMIN(L,9))/(TSMAX(H,9)-TSMIN(L,9))*100,3,1),3,1)", "normal",
         lambda: Sma(Sma(Mul(Div(Sub(_close, TsMin(_low, 9)), Sub(TsMax(_high, 9), TsMin(_low, 9))), 100.0), 3, 1), 3, 1)),
        (97, "STD(VOLUME,10)", "normal",
         lambda: Std(_volume, 10)),
        (98, "DELTA(SUM(C,100)/100,100)/DELAY(C,100)<=0.05?-1*(C-TSMIN(C,100)):-1*DELTA(C,3)", "reverse",
         lambda: (lambda cnd: Where(Le(cnd, 0.05), Neg(Sub(_close, TsMin(_close, 100))), Neg(Delta(_close, 3))))(
             Div(Delta(Div(Sum(_close, 100), 100.0), 100), D(_close, 100)))),
        (99, "-1*RANK(COVARIANCE(RANK(CLOSE),RANK(VOLUME),5))", "reverse",
         lambda: Neg(R(Cov(R(_close), R(_volume), 5)))),
        (100, "STD(VOLUME,20)", "normal",
         lambda: Std(_volume, 20)),
        (101, "((RANK(CORR(CLOSE,SUM(MEAN(VOLUME,30),37),15))<RANK(CORR(RANK((HIGH*0.1+VWAP*0.9)),RANK(VOLUME),11)))*-1)", "reverse",
         lambda: Neg(Lt(R(Corr(_close, Sum(Mean(_volume, 30), 37), 15)),
                        R(Corr(R(Add(Mul(_high, 0.1), Mul(_vwap(), 0.9))), R(_volume), 11))))),
        (102, "SMA(MAX(V-D(V,1),0),6,1)/SMA(|V-D(V,1)|,6,1)*100", "normal",
         lambda: Mul(Div(Sma(Max(Delta(_volume, 1), 0.0), 6, 1), Sma(Abs(Delta(_volume, 1)), 6, 1)), 100.0)),
        (103, "(20-LOWDAY(LOW,20))/20*100", "normal",
         lambda: Mul(Div(Sub(20.0, LowDay(_low, 20)), 20.0), 100.0)),
        (104, "-1*(DELTA(CORR(HIGH,VOL,5),5)*RANK(STD(CLOSE,20)))", "reverse",
         lambda: Neg(Mul(Delta(Corr(_high, _volume, 5), 5), R(Std(_close, 20))))),
        (105, "-1*CORR(RANK(OPEN),RANK(VOLUME),10)", "reverse",
         lambda: Neg(Corr(R(_open), R(_volume), 10))),
        (106, "CLOSE-DELAY(CLOSE,20)", "normal",
         lambda: Sub(_close, D(_close, 20))),
        (107, "((-1*RANK(OPEN-DELAY(HIGH,1)))*RANK(OPEN-DELAY(CLOSE,1)))*RANK(OPEN-DELAY(LOW,1))", "reverse",
         lambda: Mul(Mul(Neg(R(Sub(_open, D(_high, 1)))), R(Sub(_open, D(_close, 1)))),
                     R(Sub(_open, D(_low, 1))))),
        (108, "(RANK(HIGH-MIN(HIGH,2))^RANK(CORR(VWAP,MA(V,120),6)))*-1", "reverse",
         lambda: Neg(Pow(R(Sub(_high, TsMin(_high, 2))), R(Corr(_vwap(), Mean(_volume, 120), 6))))),
        (109, "SMA(H-L,10,2)/SMA(SMA(H-L,10,2),10,2)", "normal",
         lambda: (lambda hl: Div(Sma(hl, 10, 2), Sma(Sma(hl, 10, 2), 10, 2)))(Sub(_high, _low))),
        (110, "SUM(MAX(0,H-D(C,1)),20)/SUM(MAX(0,D(C,1)-L),20)*100", "normal",
         lambda: Mul(Div(Sum(Max(Sub(_high, D(_close, 1)), 0.0), 20),
                         Sum(Max(Sub(D(_close, 1), _low), 0.0), 20)), 100.0)),
        (111, "SMA(V*((C-L)-(H-C))/(H-L),11,2)-SMA(V*((C-L)-(H-C))/(H-L),4,2)", "normal",
         lambda: (lambda w: Sub(Sma(w, 11, 2), Sma(w, 4, 2)))(
             Mul(_volume, Div(Sub(Sub(_close, _low), Sub(_high, _close)), Sub(_high, _low))))),
        (112, "(SUM(MAX(dC,0),12)-SUM(MAX(-dC,0),12))/(SUM(MAX(dC,0),12)+SUM(MAX(-dC,0),12))*100", "normal",
         lambda: (lambda up, dn: Mul(Div(Sub(up, dn), Add(up, dn)), 100.0))(
             Sum(Max(Delta(_close, 1), 0.0), 12), Sum(Max(Neg(Delta(_close, 1)), 0.0), 12))),
        (113, "-1*RANK(SUM(DELAY(CLOSE,5),20)/20)*CORR(CLOSE,VOLUME,2)*RANK(CORR(SUM(CLOSE,5),SUM(CLOSE,20),2))", "reverse",
         lambda: Neg(Mul(Mul(R(Div(Sum(D(_close, 5), 20), 20.0)), Corr(_close, _volume, 2)),
                         R(Corr(Sum(_close, 5), Sum(_close, 20), 2))))),
        (114, "RANK(DELAY((H-L)/MEAN(C,5),2))*RANK(RANK(VOLUME))/(((H-L)/MEAN(C,5))/(VWAP-CLOSE))", "normal",
         lambda: (lambda part: Div(Mul(R(D(part, 2)), R(R(_volume))), Div(part, Sub(_vwap(), _close))))(
             Div(Sub(_high, _low), Mean(_close, 5)))),
        (115, "RANK(CORR(HIGH*0.9+CLOSE*0.1,MEAN(VOLUME,30),10))^RANK(CORR(TSRANK((H+L)/2,4),TSRANK(VOLUME,10),7))", "normal",
         lambda: (lambda mid: Pow(R(Corr(Add(Mul(_high, 0.9), Mul(_close, 0.1)), Mean(_volume, 30), 10)),
                                  R(Corr(TsRank(mid, 4), TsRank(_volume, 10), 7))))(Div(Add(_high, _low), 2.0))),
        (116, "REGBETA(CLOSE,SEQUENCE(20),20)", "normal",
         lambda: RegBeta(_close, Seq(), 20)),
        (117, "TSRANK(VOLUME,32)*(1-TSRANK(C+H-L,16))*(1-TSRANK(RET,32))", "normal",
         lambda: Mul(Mul(TsRank(_volume, 32), Sub(1.0, TsRank(Add(_close, Sub(_high, _low)), 16))),
                     Sub(1.0, TsRank(Ret(), 32)))),
        (118, "SUM(H-O,20)/SUM(O-L,20)*100", "normal",
         lambda: Mul(Div(Sum(Sub(_high, _open), 20), Sum(Sub(_open, _low), 20)), 100.0)),
        (119, "RANK(DECAYLINEAR(CORR(VWAP,SUM(MEAN(VOLUME,5),26),5),7))-RANK(DECAYLINEAR(TSRANK(MIN(CORR(RANK(OPEN),RANK(MEAN(VOLUME,15)),21),9),7),8))", "normal",
         lambda: Sub(R(Decay(Corr(_vwap(), Sum(Mean(_volume, 5), 26), 5), 7)),
                     R(Decay(TsRank(TsMin(Corr(R(_open), R(Mean(_volume, 15)), 21), 9), 7), 8)))),
        (120, "RANK(VWAP-CLOSE)/RANK(VWAP+CLOSE)", "normal",
         lambda: Div(R(Sub(_vwap(), _close)), R(Add(_vwap(), _close)))),
        (121, "(RANK(VWAP-MIN(VWAP,12))^TSRANK(CORR(TSRANK(VWAP,20),TSRANK(MEAN(VOLUME,60),2),18),3))*-1 (errata)", "reverse",
         lambda: Neg(Pow(R(Sub(_vwap(), TsMin(_vwap(), 12))),
                         TsRank(Corr(TsRank(_vwap(), 20), TsRank(Mean(_volume, 60), 2), 18), 3)))),
        (122, "(SMA(SMA(SMA(LN(CLOSE),13,2),13,2),13,2)-DELAY(SMA(SMA(SMA(LN(CLOSE),13,2),13,2),13,2),1))/DELAY(SMA(SMA(SMA(LN(CLOSE),13,2),13,2),13,2),1)", "normal",
         lambda: (lambda t: Div(Sub(t, D(t, 1)), D(t, 1)))(Sma(Sma(Sma(Log(_close), 13, 2), 13, 2), 13, 2))),
        (123, "(RANK(CORR(SUM((H+L)/2,20),SUM(MEAN(V,60),20),9))<RANK(CORR(LOW,VOLUME,6)))*-1", "reverse",
         lambda: (lambda mid: Neg(Lt(R(Corr(Sum(mid, 20), Sum(Mean(_volume, 60), 20), 9)),
                                     R(Corr(_low, _volume, 6)))))(Div(Add(_high, _low), 2.0))),
        (124, "(CLOSE-VWAP)/DECAYLINEAR(RANK(TSMAX(CLOSE,30)),2)", "normal",
         lambda: Div(Sub(_close, _vwap()), Decay(R(TsMax(_close, 30)), 2))),
        (125, "RANK(DECAYLINEAR(CORR(VWAP,MEAN(VOLUME,80),17),20))/RANK(DECAYLINEAR(DELTA((CLOSE+VWAP)/2,3),16))", "normal",
         lambda: Div(R(Decay(Corr(_vwap(), Mean(_volume, 80), 17), 20)),
                     R(Decay(Delta(Div(Add(_close, _vwap()), 2.0), 3), 16)))),
        (126, "(CLOSE+HIGH+LOW)/3", "normal",
         lambda: Div(Add(Add(_close, _high), _low), 3.0)),
        (127, "(MEAN((100*(CLOSE-MAX(CLOSE,12))/MAX(CLOSE,12))^2,12))^(1/2)", "normal",
         lambda: Pow(Mean(Pow(Mul(100.0, Div(Sub(_close, TsMax(_close, 12)), TsMax(_close, 12))), 2.0), 12), 0.5)),
        (128, "100-100/(1+SUMIF(TP*V,14,TP>D(TP,1))/SUMIF(TP*V,14,TP<D(TP,1))) where TP=(H+L+C)/3", "normal",
         lambda: (lambda tp: Sub(100.0, Div(100.0, Add(1.0, Div(
             SumIf(Mul(tp, _volume), 14, Gt(tp, D(tp, 1))),
             SumIf(Mul(tp, _volume), 14, Lt(tp, D(tp, 1))))))))(Div(Add(Add(_high, _low), _close), 3.0))),
        (129, "SUM((C<D(C,1)?|C-D(C,1)|:0),12)", "reverse",
         lambda: Sum(Where(Lt(_close, D(_close, 1)), Abs(Delta(_close, 1)), 0.0), 12)),
        (130, "RANK(DECAYLINEAR(CORR((H+L)/2,MEAN(VOLUME,40),9),10))/RANK(DECAYLINEAR(CORR(RANK(VWAP),RANK(VOLUME),7),3))", "normal",
         lambda: (lambda mid: Div(R(Decay(Corr(mid, Mean(_volume, 40), 9), 10)),
                                  R(Decay(Corr(R(_vwap()), R(_volume), 7), 3))))(Div(Add(_high, _low), 2.0))),
        (131, "RANK(DELTA(VWAP,1))^TSRANK(CORR(CLOSE,MEAN(VOLUME,50),18),18) (errata)", "normal",
         lambda: Pow(R(Delta(_vwap(), 1)), TsRank(Corr(_close, Mean(_volume, 50), 18), 18))),
        (132, "MEAN(AMOUNT,20)", "normal",
         lambda: Mean(_amount, 20)),
        (133, "(20-HIGHDAY(HIGH,20))/20*100-(20-LOWDAY(LOW,20))/20*100", "normal",
         lambda: Sub(Mul(Div(Sub(20.0, HighDay(_high, 20)), 20.0), 100.0),
                     Mul(Div(Sub(20.0, LowDay(_low, 20)), 20.0), 100.0))),
        (134, "(CLOSE-DELAY(CLOSE,12))/DELAY(CLOSE,12)*VOLUME", "normal",
         lambda: Mul(Div(Sub(_close, D(_close, 12)), D(_close, 12)), _volume)),
        (135, "SMA(DELAY(CLOSE/DELAY(CLOSE,20),1),20,1)", "normal",
         lambda: Sma(D(Div(_close, D(_close, 20)), 1), 20, 1)),
        (136, "-1*RANK(DELTA(RET,3))*CORR(OPEN,VOLUME,10)", "reverse",
         lambda: Neg(Mul(R(Delta(Ret(), 3)), Corr(_open, _volume, 10)))),
        (137, "16*(C-D(C,1)+(C-O)/2+D(C,1)-D(O,1))/TR*MAX(|H-D(C,1)|,|L-D(C,1)|)", "normal",
         lambda: _tr_normalized()),
        (138, "(RANK(DECAYLINEAR(DELTA((LOW*0.7+VWAP*0.3),3),20))-TSRANK(DECAYLINEAR(TSRANK(CORR(TSRANK(LOW,8),TSRANK(MEAN(VOLUME,60),17),5),19),16),7))*-1", "reverse",
         lambda: Neg(Sub(R(Decay(Delta(Add(Mul(_low, 0.7), Mul(_vwap(), 0.3)), 3), 20)),
                         TsRank(Decay(TsRank(Corr(TsRank(_low, 8), TsRank(Mean(_volume, 60), 17), 5), 19), 16), 7)))),
        (139, "-1*CORR(OPEN,VOLUME,10)", "reverse",
         lambda: Neg(Corr(_open, _volume, 10))),
        (140, "MIN(RANK(DECAYLINEAR((RANK(OPEN)+RANK(LOW))-(RANK(HIGH)+RANK(CLOSE)),8)),TSRANK(DECAYLINEAR(CORR(TSRANK(CLOSE,8),TSRANK(MEAN(VOLUME,60),20),8),7),3))", "normal",
         lambda: Min(R(Decay(Sub(Add(R(_open), R(_low)), Add(R(_high), R(_close))), 8)),
                     TsRank(Decay(Corr(TsRank(_close, 8), TsRank(Mean(_volume, 60), 20), 8), 7), 3))),
        (141, "RANK(CORR(RANK(HIGH),RANK(MEAN(VOLUME,15)),9))*-1", "reverse",
         lambda: Neg(R(Corr(R(_high), R(Mean(_volume, 15)), 9)))),
        (142, "(-1*RANK(TSRANK(CLOSE,10))*RANK(DELTA(DELTA(CLOSE,1),1))*RANK(TSRANK(VOLUME/MEAN(VOLUME,20),5)))", "reverse",
         lambda: Neg(Mul(Mul(R(TsRank(_close, 10)), R(Delta(Delta(_close, 1), 1))),
                         R(TsRank(Div(_volume, Mean(_volume, 20)), 5))))),
        (143, "CLOSE>DELAY(CLOSE,1)?(C/D(C,1))*SELF:SELF (递归累计收益)", "normal",
         lambda: _gtja143()),
        (144, "SUM((C<D(C,1)?|C/D(C,1)-1|/AMOUNT:0),20)/COUNT(C<D(C,1),20)", "normal",
         lambda: Div(Sum(Where(Lt(_close, D(_close, 1)),
                               Div(Abs(Sub(Div(_close, D(_close, 1)), 1.0)), _amount), 0.0), 20),
                     Count(Lt(_close, D(_close, 1)), 20))),
        (145, "(MEAN(V,9)-MEAN(V,26))/MEAN(V,12)*100", "normal",
         lambda: Mul(Div(Sub(Mean(_volume, 9), Mean(_volume, 26)), Mean(_volume, 12)), 100.0)),
        (146, "MEAN(part-SMA(part,61,2),20)*(part-SMA(part,61,2))/SMA(SMA(part,61,2)^2,61,2) where part=C-D(C,1)", "normal",
         lambda: (lambda part: (lambda sp: Div(Mul(Mean(Sub(part, sp), 20), Sub(part, sp)),
                                               Sma(Mul(sp, sp), 61, 2)))(Sma(part, 61, 2)))(Delta(_close, 1))),
        (147, "REGBETA(MEAN(CLOSE,12),SEQUENCE(12))", "normal",
         lambda: RegBeta(Mean(_close, 12), Seq(), 12)),
        (148, "(RANK(CORR(OPEN,SUM(MEAN(VOLUME,60),9),6))<RANK(OPEN-TSMIN(OPEN,14)))*-1", "reverse",
         lambda: Neg(Lt(R(Corr(_open, Sum(Mean(_volume, 60), 9), 6)),
                        R(Sub(_open, TsMin(_open, 14)))))),
        (149, "REGBETA(RET,CS_MEAN(RET),252) (基准代理=截面均值收益)", "normal",
         lambda: RegBeta(Ret(), CsMean(Ret()), 252)),
        (150, "(CLOSE+HIGH+LOW)/3*LOG(VOLUME)", "normal",
         lambda: Mul(Div(Add(Add(_close, _high), _low), 3.0), Log(_volume))),
        (151, "SMA(CLOSE-DELAY(CLOSE,20),20,1) (errata)", "normal",
         lambda: Sma(Delta(_close, 20), 20, 1)),
        (152, "SMA(MEAN(DELAY(SMA(DELAY(CLOSE/DELAY(CLOSE,9),1),9,1),1),12)-MEAN(DELAY(SMA(DELAY(CLOSE/DELAY(CLOSE,9),1),9,1),1),26),9,1)", "normal",
         lambda: (lambda inner: (lambda part: Sma(Sub(Mean(part, 12), Mean(part, 26)), 9, 1))(D(inner, 1)))(
             Sma(D(Div(_close, D(_close, 9)), 1), 9, 1))),
        (153, "(MEAN(C,3)+MEAN(C,6)+MEAN(C,12)+MEAN(C,24))/4", "normal",
         lambda: Div(Add(Add(Add(Mean(_close, 3), Mean(_close, 6)), Mean(_close, 12)), Mean(_close, 24)), 4.0)),
        (154, "(VWAP-MIN(VWAP,16))<CORR(VWAP,MEAN(VOLUME,180),18)?1:-1", "normal",
         lambda: Where(Lt(Sub(_vwap(), TsMin(_vwap(), 16)), Corr(_vwap(), Mean(_volume, 180), 18)), 1.0, -1.0)),
        (155, "SMA(VOLUME,13,2)-SMA(VOLUME,27,2)-SMA(SMA(VOLUME,13,2)-SMA(VOLUME,27,2),10,2)", "normal",
         lambda: Sub(Sub(Sma(_volume, 13, 2), Sma(_volume, 27, 2)),
                     Sma(Sub(Sma(_volume, 13, 2), Sma(_volume, 27, 2)), 10, 2))),
        (156, "MAX(RANK(DECAYLINEAR(DELTA(VWAP,5),3)),RANK(DECAYLINEAR(-1*DELTA(O*0.15+L*0.85,2)/(O*0.15+L*0.85),3)))*-1", "reverse",
         lambda: Neg(Max(R(Decay(Delta(_vwap(), 5), 3)),
                         R(Decay(Neg(Div(Delta(Add(Mul(_open, 0.15), Mul(_low, 0.85)), 2),
                                         Add(Mul(_open, 0.15), Mul(_low, 0.85)))), 3))))),
        (157, "TSMIN(RANK(RANK(LOG(SUM(TSMIN(RANK(RANK(-1*RANK(DELTA(C-1,5)))),2),1)))),5)+TSRANK(DELAY(-1*RET,6),5)", "normal",
         lambda: (lambda d: Add(TsMin(R(R(Log(Sum(TsMin(R(R(Neg(R(d)))), 2), 1)))), 5),
                                TsRank(D(Neg(Ret()), 6), 5)))(Delta(_close, 5))),
        (158, "((H-SMA(C,15,2))-(L-SMA(C,15,2)))/C", "normal",
         lambda: Div(Sub(Sub(_high, Sma(_close, 15, 2)), Sub(_low, Sma(_close, 15, 2))), _close)),
        (159, "3窗口累计区间位置振荡器", "normal",
         lambda: (lambda p2, p3: (lambda p1: Mul(Add(Add(
             Mul(Div(Sub(_close, Sum(p2, 6)), Sum(p1, 6)), 288.0),
             Mul(Div(Sub(_close, Sum(p2, 12)), Sum(Sub(p3, p2), 12)), 144.0)),
             Mul(Div(Sub(_close, Sum(p2, 24)), Sum(p1, 24)), 144.0)), Div(100.0, 504.0)))(
             Sub(p3, p2)))(Min(_low, D(_close, 1)), Max(_high, D(_close, 1)))),
        (160, "SMA((C<=D(C,1)?STD(C,20):0),20,1)", "normal",
         lambda: Sma(Where(Le(_close, D(_close, 1)), Std(_close, 20), 0.0), 20, 1)),
        (161, "MEAN(MAX(MAX(H-L,ABS(H-D(C,1))),ABS(L-D(C,1))),12)", "normal",
         lambda: Mean(Max(Max(Sub(_high, _low), Abs(Sub(_high, D(_close, 1)))), Abs(Sub(_low, D(_close, 1)))), 12)),
        (162, "(RSI-TSMIN(RSI,12))/(TSMAX(RSI,12)-TSMIN(RSI,12)) where RSI=SMA(MAX(C-D(C,1),0),12,1)/SMA(|C-D(C,1)|,12,1)*100", "normal",
         lambda: (lambda rsi: Div(Sub(rsi, TsMin(rsi, 12)), Sub(TsMax(rsi, 12), TsMin(rsi, 12))))(
             Mul(Div(Sma(Max(Delta(_close, 1), 0.0), 12, 1), Sma(Abs(Delta(_close, 1)), 12, 1)), 100.0))),
        (163, "RANK((-1*RET)*MEAN(VOLUME,20)*VWAP*(HIGH-CLOSE))", "reverse",
         lambda: R(Mul(Mul(Mul(Neg(Ret()), Mean(_volume, 20)), _vwap()), Sub(_high, _close)))),
        (164, "SMA((C>D(C,1)?1/(C-D(C,1)):1)-TSMIN((C>D(C,1)?1/(C-D(C,1)):1),12)/(H-L)*100,13,2)", "normal",
         lambda: (lambda rec: Sma(Sub(rec, Mul(Div(TsMin(rec, 12), Sub(_high, _low)), 100.0)), 13, 2))(
             Where(Gt(_close, D(_close, 1)), Div(1.0, Sub(_close, D(_close, 1))), 1.0))),
        (165, "MAX(SUMAC(C-MEAN(C,48)))-MIN(SUMAC(C-MEAN(C,48)))/STD(C,48) (errata, SUMAC=SUM(diff,48))", "normal",
         lambda: (lambda s48: Sub(TsMax(s48, 48), Div(TsMin(s48, 48), Std(_close, 48))))(
             Sum(Sub(_close, Mean(_close, 48)), 48))),
        (166, "-20*19^1.5*SUM(part1-MEAN(part1,20),20)/((20-1)*(20-2)*SUM(part^2,20)^1.5) where part=C/D(C,1), part1=part-1 (errata)", "normal",
         lambda: (lambda part: (lambda part1: Div(
             Mul(Mul(-20.0, Pow(19.0, 1.5)), Sum(Sub(part1, Mean(part1, 20)), 20)),
             Mul(Mul(18.0, 19.0), Pow(Sum(Mul(part, part), 20), 1.5))))(Sub(part, 1.0)))(
             Div(_close, D(_close, 1)))),
        (167, "SUM((C>D(C,1)?C-D(C,1):0),12)", "normal",
         lambda: Sum(Where(Gt(_close, D(_close, 1)), Delta(_close, 1), 0.0), 12)),
        (168, "-1*VOLUME/MEAN(VOLUME,20)", "reverse",
         lambda: Neg(Div(_volume, Mean(_volume, 20)))),
        (169, "SMA(MEAN(DELAY(SMA(C-D(C,1),9,1),1),12)-MEAN(DELAY(SMA(C-D(C,1),9,1),1),26),10,1)", "normal",
         lambda: (lambda inner: (lambda part: Sma(Sub(Mean(part, 12), Mean(part, 26)), 10, 1))(D(inner, 1)))(
             Sma(Delta(_close, 1), 9, 1))),
        (170, "RANK(1/CLOSE)*VOLUME/MEAN(VOLUME,20)*(HIGH*RANK(HIGH-CLOSE)/(SUM(HIGH,5)/5))-RANK(VWAP-DELAY(VWAP,5))", "normal",
         lambda: Sub(Mul(Div(Mul(R(Div(1.0, _close)), _volume), Mean(_volume, 20)),
                         Div(Mul(_high, R(Sub(_high, _close))), Div(Sum(_high, 5), 5.0))),
                     R(Sub(_vwap(), D(_vwap(), 5))))),
        (171, "(-1*(LOW-CLOSE)*(OPEN^5))/((CLOSE-HIGH)*(CLOSE^5))", "reverse",
         lambda: Neg(Div(Mul(Sub(_low, _close), Pow(_open, 5.0)),
                         Mul(Sub(_close, _high), Pow(_close, 5.0))))),
        (172, "MEAN(ABS((SUM(MAX(0,D(L,1)-L),14)*100/TR)-(SUM(MAX(0,H-D(H,1)),14)*100/TR))/(...)*100,6) (DX)", "normal",
         lambda: (lambda tr, hd, ld: (lambda sum_tr, p1, p2: Mean(
             Mul(Div(Abs(Sub(p1, p2)), Add(p1, p2)), 100.0), 6))(
             Sum(tr, 14),
             Div(Mul(Sum(Where(And(Gt(ld, 0.0), Gt(ld, hd)), ld, 0.0), 14), 100.0), Sum(tr, 14)),
             Div(Mul(Sum(Where(And(Gt(hd, 0.0), Gt(hd, ld)), hd, 0.0), 14), 100.0), Sum(tr, 14))))(
             Max(Max(Sub(_high, _low), Abs(Sub(_high, D(_close, 1)))), Abs(Sub(_low, D(_close, 1)))),
             Sub(_high, D(_high, 1)), Sub(D(_low, 1), _low))),
        (173, "3*SMA(C,13,2)-2*SMA(SMA(C,13,2),13,2)+SMA(SMA(LN(C),13,2),13,2)", "normal",
         lambda: Sub(Add(Mul(3.0, Sma(_close, 13, 2)), Sma(Sma(Log(_close), 13, 2), 13, 2)),
                     Mul(2.0, Sma(Sma(_close, 13, 2), 13, 2)))),
        (174, "SMA((C>D(C,1)?STD(C,20):0),20,1)", "normal",
         lambda: Sma(Where(Gt(_close, D(_close, 1)), Std(_close, 20), 0.0), 20, 1)),
        (175, "MEAN(MAX(MAX(H-L,ABS(H-D(C,1))),ABS(L-D(C,1))),6)", "normal",
         lambda: Mean(Max(Max(Sub(_high, _low), Abs(Sub(_high, D(_close, 1)))), Abs(Sub(_low, D(_close, 1)))), 6)),
        (176, "CORR(RANK((C-TSMIN(L,12))/(TSMAX(H,12)-TSMIN(L,12))),RANK(VOLUME),6)", "normal",
         lambda: Corr(R(Div(Sub(_close, TsMin(_low, 12)), Sub(TsMax(_high, 12), TsMin(_low, 12)))),
                      R(_volume), 6)),
        (177, "(20-HIGHDAY(HIGH,20))/20*100", "normal",
         lambda: Mul(Div(Sub(20.0, HighDay(_high, 20)), 20.0), 100.0)),
        (178, "(C-D(C,1))/D(C,1)*V", "normal",
         lambda: Mul(Div(Sub(_close, D(_close, 1)), D(_close, 1)), _volume)),
        (179, "RANK(CORR(VWAP,VOLUME,4))*RANK(CORR(RANK(LOW),RANK(MEAN(VOLUME,50)),12))", "normal",
         lambda: Mul(R(Corr(_vwap(), _volume, 4)), R(Corr(R(_low), R(Mean(_volume, 50)), 12)))),
        (180, "MEAN(VOLUME,20)<VOLUME?-TSRANK(ABS(DELTA(CLOSE,7)),60)*SIGN(DELTA(CLOSE,7)):-VOLUME", "reverse",
         lambda: Where(Lt(Mean(_volume, 20), _volume),
                       Mul(Neg(TsRank(Abs(Delta(_close, 7)), 60)), Sign(Delta(_close, 7))),
                       Neg(_volume))),
        (181, "SUM(((C/D(C,1)-1)-MEAN(C/D(C,1)-1,20))-(BMK-MEAN(BMK,20))^2,20)/SUM((BMK-MEAN(BMK,20))^3,20) (errata, BMK=CS均值收益)", "normal",
         lambda: (lambda bench: (lambda bcent: Div(
             Sum(Sub(Sub(Ret(), Mean(Ret(), 20)), Pow(bcent, 2.0)), 20),
             Sum(Pow(bcent, 3.0), 20)))(Sub(bench, Mean(bench, 20))))(CsMean(Ret()))),
        (182, "COUNT((C>O&BC>BO)|(C<O&BC<BO),20)/20 (基准代理=截面均值OHLC)", "normal",
         lambda: (lambda bc, bo: Div(Count(Or(And(Gt(_close, _open), Gt(bc, bo)),
                                              And(Lt(_close, _open), Lt(bc, bo))), 20), 20.0))(
             CsMean(_close), CsMean(_open))),
        (183, "MAX(SUMAC(C-MEAN(C,24)))-MIN(SUMAC(C-MEAN(C,24)))/STD(C,24) (errata, SUMAC=SUM(diff,24))", "normal",
         lambda: (lambda s24: Sub(TsMax(s24, 24), Div(TsMin(s24, 24), Std(_close, 24))))(
             Sum(Sub(_close, Mean(_close, 24)), 24))),
        (184, "RANK(CORR(DELAY(OPEN-CLOSE,1),CLOSE,200))+RANK(OPEN-CLOSE)", "normal",
         lambda: Add(R(Corr(D(Sub(_open, _close), 1), _close, 200)), R(Sub(_open, _close)))),
        (185, "RANK(-1*(1-OPEN/CLOSE)^2)", "reverse",
         lambda: R(Neg(Pow(Sub(1.0, Div(_open, _close)), 2.0)))),
        (186, "(MEAN(DX,6)+DELAY(MEAN(DX,6),6))/2 (DX 平滑)", "normal",
         lambda: (lambda tr, hd, ld: (lambda sum_tr, p1, p2: (lambda p3: Div(
             Add(Mean(p3, 6), D(Mean(p3, 6), 6)), 2.0))(Mul(Div(Abs(Sub(p1, p2)), Add(p1, p2)), 100.0)))(
             Sum(tr, 14),
             Div(Mul(Sum(Where(And(Gt(ld, 0.0), Gt(ld, hd)), ld, 0.0), 14), 100.0), Sum(tr, 14)),
             Div(Mul(Sum(Where(And(Gt(hd, 0.0), Gt(hd, ld)), hd, 0.0), 14), 100.0), Sum(tr, 14))))(
             Max(Max(Sub(_high, _low), Abs(Sub(_high, D(_close, 1)))), Abs(Sub(_low, D(_close, 1)))),
             Sub(_high, D(_high, 1)), Sub(D(_low, 1), _low))),
        (187, "SUM((O<=D(O,1)?0:MAX(H-O,O-D(O,1))),20)", "normal",
         lambda: Sum(Where(Le(_open, D(_open, 1)), 0.0, Max(Sub(_high, _open), Sub(_open, D(_open, 1)))), 20)),
        (188, "((H-L)-SMA(H-L,11,2))/SMA(H-L,11,2)*100", "normal",
         lambda: (lambda rng: Mul(Div(Sub(rng, Sma(rng, 11, 2)), Sma(rng, 11, 2)), 100.0))(Sub(_high, _low))),
        (189, "MEAN(ABS(C-MEAN(C,6)),6)", "normal",
         lambda: Mean(Abs(Sub(_close, Mean(_close, 6))), 6)),
        (190, "LOG((COUNT(p1>p2,20)-1)*SUMIF((p1-p2)^2,20,p1<p2)/(COUNT(p1<p2,20)*SUMIF((p1-p2)^2,20,p1>p2))) where p1=C/D(C,1)-1, p2=(C/D(C,19))^(1/20)-1", "normal",
         lambda: (lambda p1, p2: (lambda sq: Log(Div(
             Mul(Sub(Count(Gt(p1, p2), 20), 1.0), SumIf(sq, 20, Lt(p1, p2))),
             Mul(Count(Lt(p1, p2), 20), SumIf(sq, 20, Gt(p1, p2))))))(Pow(Sub(p1, p2), 2.0)))(
             Sub(Div(_close, D(_close, 1)), 1.0),
             Sub(Pow(Div(_close, D(_close, 19)), Div(1.0, 20.0)), 1.0))),
        (191, "CORR(MEAN(VOLUME,20),LOW,5)+(HIGH+LOW)/2-CLOSE (errata)", "normal",
         lambda: Add(Sub(Corr(Mean(_volume, 20), _low, 5), _close), Div(Add(_high, _low), 2.0))),
    ]


# 方向映射 (normal=正向, reverse=负向; 用于 IC 校准)
# declared = 论文公式推断 (按 -1* 号); 若存在实证校准文件, 则用实证方向覆盖。
# 注意: _DIRECTION 在下方 _CALIBRATED_DIRECTION 加载后定义 (依赖校准结果)。

# 不可计算因子 (stub): 需 Fama-French 因子暴露
_STUB = {30}

# 实证方向校准文件 (由 scripts/alpha191_ic_check.py --calibrate 生成, 可选)
_CALIBRATION_PATH = Path(__file__).with_name("alpha191_direction_calibration.json")


def _load_calibrated_direction() -> dict[int, str]:
    """从校准文件加载实证方向 (raw_ic 符号), 文件不存在/损坏返回空映射。"""
    if not _CALIBRATION_PATH.exists():
        return {}
    try:
        data = json.loads(_CALIBRATION_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    factors = data.get("factors", {}) if isinstance(data, dict) else {}
    out: dict[int, str] = {}
    for fid_str, rec in factors.items():
        try:
            fid = int(fid_str)
        except (TypeError, ValueError):
            continue
        empirical = rec.get("empirical") if isinstance(rec, dict) else None
        if empirical in ("normal", "reverse"):
            out[fid] = empirical
    return out


_CALIBRATED_DIRECTION: dict[int, str] = _load_calibrated_direction()

# 生效方向 = 实证校准优先, 未校准因子回退到论文推断方向
_DIRECTION: dict[int, str] = {
    f[0]: _CALIBRATED_DIRECTION.get(f[0], f[2]) for f in _alpha191_builders()
}


def _effective_direction(fid: int, declared: str) -> str:
    """返回生效方向 (校准优先), 并对校准过的因子打标记。"""
    return _CALIBRATED_DIRECTION.get(fid, declared)


def _build_catalog() -> dict[int, dict]:
    catalog: dict[int, dict] = {}
    for fid, formula, direction, builder in _alpha191_builders():
        effective = _CALIBRATED_DIRECTION.get(fid, direction)
        catalog[fid] = {
            "id": fid,
            "name": f"{_FACTOR_PREFIX}_{fid:03d}",
            "formula": formula,
            "direction": effective,
            "declared_direction": direction,
            "calibrated": fid in _CALIBRATED_DIRECTION and effective != direction,
            "stub": fid in _STUB,
            "builder": builder,
        }
    return catalog


ALPHA191: dict[int, dict] = _build_catalog()


def alpha191_metadata() -> list[dict]:
    """因子元数据清单 (id/name/formula/direction/declared_direction/calibrated/stub)。"""
    return [
        {"id": f["id"], "name": f["name"], "formula": f["formula"],
         "direction": f["direction"], "declared_direction": f["declared_direction"],
         "calibrated": f["calibrated"], "stub": f["stub"]}
        for f in ALPHA191.values()
    ]


def compute_alpha191(
    frame: pl.DataFrame,
    factor_ids: Iterable[int] | None = None,
) -> pl.DataFrame:
    """在面板上计算 GTJA191 因子列。

    返回原 frame + 附加列 alpha191_NNN (Float64)。基础列 vwap/returns 若缺失会先补算。
    stub 因子 (如 #30) 会跳过 (不生成列)。单因子失败不阻断其余 (fail-soft)。
    """
    if frame.is_empty():
        return frame

    if "vwap" not in frame.columns:
        frame = frame.with_columns(
            (pl.col("amount") / (pl.col("volume") * 100.0)).alias("vwap")
        )
    if "returns" not in frame.columns:
        frame = frame.with_columns(
            (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("returns")
        )

    ids = sorted(ALPHA191) if factor_ids is None else sorted(set(factor_ids))

    token = _counter_var.set(itertools.count())
    try:
        for fid in ids:
            spec = ALPHA191.get(fid)
            if spec is None or spec["stub"] or spec["builder"] is None:
                continue
            try:
                root = spec["builder"]()
                frame = _materialize(frame, root)
                # 除零/溢出产生的 ±inf/NaN 统一转 null, 避免污染逐日截面 IC
                col = pl.col(root.name).cast(pl.Float64)
                frame = frame.with_columns(
                    pl.when(col.is_finite()).then(col).otherwise(None).alias(spec["name"])
                )
                temps = [c for c in frame.columns if c.startswith("_a101_")]
                frame = frame.drop(temps)
            except Exception:
                continue
    finally:
        _counter_var.reset(token)
    return frame


__all__ = [
    "ALPHA191",
    "alpha191_metadata",
    "compute_alpha191",
    "DIRECTION",
]

# 兼容 export
DIRECTION = _DIRECTION
