"""Alpha101 因子库 — WorldQuant 101 Formulaic Alphas (Kakushadze, arXiv:1601.00991)。

在 polars 面板 (symbol × date) 上实现全部 101 个因子。与既有因子体系解耦：
本模块自带一套「节点树 + 分步物化」求值器，不依赖 registry/scoring 的虚拟因子 DSL。

架构动机 (关键):
  polars 1.44 的嵌套窗口函数 `.over("symbol")....over("date")` 会**静默产出全 null**
  (跨分区的 `.over()` 无法在同一 Expr 链中正确嵌套)。因此本模块**绝不在单个 Expr 中
  混合不同分区键的窗口操作**，而是把每个算子编译成一个「节点」，逐节点物化为独立列，
  每个节点只带单一 `.over()` 上下文 (或无分区)，读取已物化的子节点列。跨截面 (rank/scale)
  与跨时序 (ts_*/corr/sum/...) 的任意嵌套因此都能正确求值。

字段约定 (输入面板需含列):
  symbol, date, open, high, low, close, volume, amount, turnover_rate
  compute_alpha101 会先补算两列派生基础列:
    vwap    = amount / (volume * 100)          (成交均价, 元/股)
    returns = close / shift(close,1) - 1       (日收益, 前复权价)
  行业中性化因子 (19 个) 需要面板额外含 "industry" 列 (同花顺行业归属)。

算子约定 (与论文/WorldQuant 参考实现一致):
  rank(x)                截面百分位排名 (0,1], over date
  delay(x,d)             shift(round(d)), over symbol
  delta(x,d)             x - delay(x,d)
  ts_min/ts_max          rolling_min/max(round(d)), over symbol
  ts_rank                rolling_rank(round(d)), over symbol
  ts_argmax/ts_argmin    窗口内最值距最近一天的偏移 (0=今日), over symbol
  sum/mean/stddev/cov/corr  分数窗口: floor(d) 个整周期 + 最老一格乘小数部分 f=d-floor(d)
  product                rolling np.prod(round(d))
  decay_linear(x,d)      线性衰减加权, 权重 [1..d] 归一化, 最新值权重最大
  scale(x,a=1)           a*x / Σ|x|, 截面, over date
  signedpower(x,a)       sign(x)*|x|^a
  indneutralize(x)       x - 截面行业均值, over [date, industry]
  adv{d}                 d 日均成交量 (share volume, 与 volume 同单位), over symbol

分数窗口只对「线性聚合算子」(sum/mean/stddev/cov/corr) 精确处理；
位置型算子 (ts_rank/ts_min/max/argmax/argmin/delay/delta/decay_linear) 的窗口参数
按四舍五入取整。这与多数开源参考实现一致。
"""
from __future__ import annotations

import itertools
import math
from contextvars import ContextVar
from typing import Callable, Iterable

import numpy as np
import polars as pl

INDUSTRY_COL = "industry"
_FACTOR_PREFIX = "alpha101"

_counter_var: ContextVar[itertools.count] = ContextVar("alpha101_counter", default=itertools.count())


def _round_half_up(d: float) -> int:
    return int(math.floor(d + 0.5))


class _Node:
    """因子表达式树节点：一个待物化的列 (或基础列/常量)。

    materializer 非 None 时走自定义物化路径 (用于 numpy 向量化滚动算子,
    避免 pl.Expr.rolling_map 逐窗口 Python 回调的性能瓶颈), 否则走默认
    with_columns(expr.over(over))。
    """

    __slots__ = ("name", "expr", "over", "children", "is_base", "materializer")

    def __init__(self, name: str, expr: pl.Expr, over, children: tuple,
                 is_base: bool = False, materializer=None):
        self.name = name
        self.expr = expr          # 不含 .over() 的裸表达式, 引用基础列或子节点列名
        self.over = over          # None | "symbol" | "date" | list[str]
        self.children = children
        self.is_base = is_base
        self.materializer = materializer


def _fresh_name() -> str:
    return f"_a101_{next(_counter_var.get())}"


def _node(expr: pl.Expr, over, children: Iterable[_Node] = ()) -> _Node:
    return _Node(_fresh_name(), expr, over, tuple(children), False)


def _col(name: str) -> _Node:
    return _Node(name, pl.col(name), None, (), True)


def _coerce(x) -> pl.Expr:
    # 引用子节点的「物化列名」, 而非内联其完整表达式 —— 否则分步物化失效
    return pl.col(x.name) if isinstance(x, _Node) else pl.lit(x)


def _cn(*args) -> tuple[_Node, ...]:
    """收集参数中的 _Node 依赖 (作为 children)。"""
    return tuple(a for a in args if isinstance(a, _Node))


def _over(node: _Node) -> list[str] | None:
    if node.over is None:
        return None
    return [node.over] if isinstance(node.over, str) else list(node.over)


# ---------------------------------------------------------------------------
# 算子层
# ---------------------------------------------------------------------------
def _rank(x: _Node) -> _Node:
    """截面百分位排名 (0,1], over date。"""
    return _node(_coerce(x).rank(method="average") / pl.len(), "date", _cn(x))


def _delay(x: _Node, d: float) -> _Node:
    return _node(_coerce(x).shift(_round_half_up(d)), "symbol", _cn(x))


def _delta(x: _Node, d: float) -> _Node:
    return _node(_coerce(x) - _coerce(x).shift(_round_half_up(d)), "symbol", _cn(x))


def _ts_min(x: _Node, d: float) -> _Node:
    return _node(_coerce(x).rolling_min(_round_half_up(d)), "symbol", _cn(x))


def _ts_max(x: _Node, d: float) -> _Node:
    return _node(_coerce(x).rolling_max(_round_half_up(d)), "symbol", _cn(x))


def _ts_rank(x: _Node, d: float) -> _Node:
    # 归一化到 (0,1], 与截面 rank 量纲对齐 (否则 ts_rank(x,d) 返回 1..d 整数,
    # 与 rank∈(0,1] 比较会恒 True/False, 使 #68/86/95 等因子退化为常数)。
    n = _round_half_up(d)
    return _node(_coerce(x).rolling_rank(n) / n, "symbol", _cn(x))


def _ts_argmax(x: _Node, d: float) -> _Node:
    n = _round_half_up(d)
    src = x.name

    def mat(frame: pl.DataFrame, node: _Node) -> pl.DataFrame:
        def f(g: pl.DataFrame) -> pl.DataFrame:
            a = g[src].to_numpy().astype(float)
            m = len(a)
            out = np.full(m, np.nan)
            if m >= n:
                sw = np.lib.stride_tricks.sliding_window_view(a, n)
                has_nan = np.isnan(sw).any(axis=1)
                res = ((n - 1) - np.argmax(sw, axis=1)).astype(float)
                res[has_nan] = np.nan
                out[n - 1:] = res
            return g.with_columns(pl.Series(node.name, out, dtype=pl.Float64))

        return frame.group_by("symbol", maintain_order=True).map_groups(f)

    return _Node(_fresh_name(), None, "symbol", _cn(x), False, mat)


def _ts_argmin(x: _Node, d: float) -> _Node:
    n = _round_half_up(d)
    src = x.name

    def mat(frame: pl.DataFrame, node: _Node) -> pl.DataFrame:
        def f(g: pl.DataFrame) -> pl.DataFrame:
            a = g[src].to_numpy().astype(float)
            m = len(a)
            out = np.full(m, np.nan)
            if m >= n:
                sw = np.lib.stride_tricks.sliding_window_view(a, n)
                has_nan = np.isnan(sw).any(axis=1)
                res = ((n - 1) - np.argmin(sw, axis=1)).astype(float)
                res[has_nan] = np.nan
                out[n - 1:] = res
            return g.with_columns(pl.Series(node.name, out, dtype=pl.Float64))

        return frame.group_by("symbol", maintain_order=True).map_groups(f)

    return _Node(_fresh_name(), None, "symbol", _cn(x), False, mat)


def _frac_sum(e: pl.Expr, d: float) -> pl.Expr:
    """分数窗口求和: floor(d) 个整周期 + 最老一格乘 f (over symbol 由调用方施加)。"""
    n = int(math.floor(d))
    f = d - n
    if n <= 0:
        return e * d
    s = e.rolling_sum(n)
    if f > 1e-9:
        s = s + f * e.shift(n)
    return s


def _frac_mean(e: pl.Expr, d: float) -> pl.Expr:
    return _frac_sum(e, d) / d


def _frac_std(e: pl.Expr, d: float) -> pl.Expr:
    s1 = _frac_sum(e, d)
    s2 = _frac_sum(e * e, d)
    m = s1 / d
    var = s2 / d - m * m
    return pl.when(var > 0).then(var.sqrt()).otherwise(0.0)


def _frac_cov(xe: pl.Expr, ye: pl.Expr, d: float) -> pl.Expr:
    sxy = _frac_sum(xe * ye, d)
    mx = _frac_sum(xe, d) / d
    my = _frac_sum(ye, d) / d
    return sxy / d - mx * my


def _sum(x: _Node, d: float) -> _Node:
    return _node(_frac_sum(_coerce(x), d), "symbol", _cn(x))


def _mean(x: _Node, d: float) -> _Node:
    return _node(_frac_mean(_coerce(x), d), "symbol", _cn(x))


def _stddev(x: _Node, d: float) -> _Node:
    return _node(_frac_std(_coerce(x), d), "symbol", _cn(x))


def _covariance(x: _Node, y: _Node, d: float) -> _Node:
    return _node(_frac_cov(_coerce(x), _coerce(y), d), "symbol", _cn(x, y))


def _correlation(x: _Node, y: _Node, d: float) -> _Node:
    xe, ye = _coerce(x), _coerce(y)
    cov = _frac_cov(xe, ye, d)
    sx = _frac_std(xe, d)
    sy = _frac_std(ye, d)
    return _node(pl.when((sx > 0) & (sy > 0)).then(cov / (sx * sy)).otherwise(None), "symbol", _cn(x, y))


def _product(x: _Node, d: float) -> _Node:
    n = _round_half_up(d)
    src = x.name

    def mat(frame: pl.DataFrame, node: _Node) -> pl.DataFrame:
        def f(g: pl.DataFrame) -> pl.DataFrame:
            a = g[src].to_numpy().astype(float)
            m = len(a)
            out = np.full(m, np.nan)
            if m >= n:
                sw = np.lib.stride_tricks.sliding_window_view(a, n)
                has_nan = np.isnan(sw).any(axis=1)
                res = np.prod(sw, axis=1).astype(float)
                res[has_nan] = np.nan
                out[n - 1:] = res
            return g.with_columns(pl.Series(node.name, out, dtype=pl.Float64))

        return frame.group_by("symbol", maintain_order=True).map_groups(f)

    return _Node(_fresh_name(), None, "symbol", _cn(x), False, mat)


def _decay_linear(x: _Node, d: float) -> _Node:
    n = _round_half_up(d)
    src = x.name
    w = np.arange(1, n + 1, dtype=float)[::-1]
    w = w / w.sum()

    def mat(frame: pl.DataFrame, node: _Node) -> pl.DataFrame:
        def f(g: pl.DataFrame) -> pl.DataFrame:
            a = g[src].to_numpy().astype(float)
            m = len(a)
            out = np.full(m, np.nan)
            if m >= n:
                out[n - 1:] = np.convolve(a, w, mode="valid")
            return g.with_columns(pl.Series(node.name, out, dtype=pl.Float64))

        return frame.group_by("symbol", maintain_order=True).map_groups(f)

    return _Node(_fresh_name(), None, "symbol", _cn(x), False, mat)


def _scale(x: _Node, a: float = 1.0) -> _Node:
    return _node(a * _coerce(x) / _coerce(x).abs().sum(), "date", _cn(x))


def _signedpower(x: _Node, a) -> _Node:
    return _node(_coerce(x).sign() * _coerce(x).abs().pow(_coerce(a)), None, _cn(x, a))


def _indneutralize(x: _Node) -> _Node:
    return _node(_coerce(x) - _coerce(x).mean(), [INDUSTRY_COL, "date"], _cn(x))


def _adv(d: float) -> _Node:
    """d 日均成交量 (share volume)。"""
    return _node(_coerce(_volume).rolling_mean(_round_half_up(d)), "symbol", _cn(_volume))


def _returns() -> _Node:
    return _col("returns")


def _vwap() -> _Node:
    return _col("vwap")


def _cap() -> _Node:
    """流通市值代理: close * 流通股本 = close * volume / turnover_rate。"""
    tr = pl.col("turnover_rate")
    return _node(
        pl.when((tr > 0) & (pl.col("volume") > 0))
        .then(pl.col("close") * pl.col("volume") / tr)
        .otherwise(None),
        None,
    )


# --- 逐元素算术/比较 (无分区) ---
def _add(x, y) -> _Node:
    return _node(_coerce(x) + _coerce(y), None, _cn(x, y))


def _sub(x, y) -> _Node:
    return _node(_coerce(x) - _coerce(y), None, _cn(x, y))


def _mul(x, y) -> _Node:
    return _node(_coerce(x) * _coerce(y), None, _cn(x, y))


def _div(x, y) -> _Node:
    return _node(_coerce(x) / _coerce(y), None, _cn(x, y))


def _neg(x) -> _Node:
    return _node(-_coerce(x), None, _cn(x))


def _pow(x, y) -> _Node:
    return _node(_coerce(x).pow(_coerce(y)), None, _cn(x, y))


def _lt(x, y) -> _Node:
    return _node((_coerce(x) < _coerce(y)).cast(pl.Float64), None, _cn(x, y))


def _gt(x, y) -> _Node:
    return _node((_coerce(x) > _coerce(y)).cast(pl.Float64), None, _cn(x, y))


def _le(x, y) -> _Node:
    return _node((_coerce(x) <= _coerce(y)).cast(pl.Float64), None, _cn(x, y))


def _ge(x, y) -> _Node:
    return _node((_coerce(x) >= _coerce(y)).cast(pl.Float64), None, _cn(x, y))


def _min(x, y) -> _Node:
    return _node(pl.min_horizontal(_coerce(x), _coerce(y)), None, _cn(x, y))


def _max(x, y) -> _Node:
    return _node(pl.max_horizontal(_coerce(x), _coerce(y)), None, _cn(x, y))


def _abs(x) -> _Node:
    return _node(_coerce(x).abs(), None, _cn(x))


def _sign(x) -> _Node:
    return _node(_coerce(x).sign(), None, _cn(x))


def _log(x) -> _Node:
    return _node(_coerce(x).log(), None, _cn(x))


def _where(cond: _Node, a, b) -> _Node:
    return _node(
        pl.when(_coerce(cond).cast(pl.Boolean)).then(_coerce(a)).otherwise(_coerce(b)),
        None, _cn(cond, a, b),
    )


# --- 基础列节点 (模块级缓存, is_base, 物化时跳过) ---
_open = _col("open")
_high = _col("high")
_low = _col("low")
_close = _col("close")
_volume = _col("volume")

# 短别名 (仅用于 builder 可读性; 避免遮蔽内置 sum/min/max/abs/pow/log)
R, D, Delta = _rank, _delay, _delta
Corr, Cov = _correlation, _covariance
Scale, TsRank = _scale, _ts_rank
TsMin, TsMax = _ts_min, _ts_max
TsArgMax, TsArgMin = _ts_argmax, _ts_argmin
Sum, Mean, Std = _sum, _mean, _stddev
Prod, Decay, SignedPow = _product, _decay_linear, _signedpower
Ind, Adv, Ret, Cap = _indneutralize, _adv, _returns, _cap
Log, Abs, Sign = _log, _abs, _sign
Add, Sub, Mul, Div, Neg, Pow = _add, _sub, _mul, _div, _neg, _pow
Lt, Gt, Le, Ge, Min, Max, Where = _lt, _gt, _le, _ge, _min, _max, _where

_NEEDS_INDUSTRY = {
    48, 56, 58, 59, 63, 67, 69, 70, 76, 79, 80, 82, 87, 89, 90, 91, 93, 97, 100,
}

# ---------------------------------------------------------------------------
# 中文简介 (面向因子库浏览: 一句话说明每个 alpha 在衡量什么)
# ---------------------------------------------------------------------------
_ALPHA101_DESC: dict[int, str] = {
    1: "5日内「下跌以20日波动率、上涨以收盘价」构造序列最大值的出现位置截面排名，捕捉短期价格极值出现时点",
    2: "成交量对数2日变化与日内涨跌幅的6日相关性取反，捕捉量价背离的短期反转",
    3: "开盘价与成交量的10日相关性取反，捕捉开盘放量/缩量的量价背离",
    4: "最低价截面排名的9日时序排名取反，低位股的逆势反转倾向",
    5: "开盘价偏离10日均VWAP × 收盘价相对VWAP排名的负值，捕捉高开收低的弱势结构",
    6: "开盘价与成交量的10日相关性取反，捕捉开盘量价背离",
    7: "放量突破20日均量时合成收盘7日变化的方向信号，捕捉放量突破方向",
    8: "5日开盘和×5日收益和的10日滞后的变化排名取反，捕捉资金流滞后反转",
    9: "依据5日收盘变化方向给收盘变化赋符号，捕捉短期趋势延续",
    10: "4日收盘变化方向的截面排名，捕捉短期动量相对强弱",
    11: "(VWAP-收盘)3日极值排名之和 × 成交量3日变化排名，捕捉均价偏离与量能共振",
    12: "成交量变化方向 × 收盘变化负值，捕捉放量下跌/缩量上涨",
    13: "收盘与成交量排名的5日协方差取反，捕捉量价正相关的反转",
    14: "收益3日变化排名取反 × 开盘成交量10日相关性，捕捉动量反转与量价结构",
    15: "高价与成交量排名3日相关性的3日求和取反，捕捉高价放量背离",
    16: "高价与成交量排名的5日协方差取反，捕捉高价量价背离",
    17: "收盘10日时序排名 × 收盘二阶差分排名 × 量比5日时序排名，捕捉动量加速与放量",
    18: "5日开收价差波动+开收价差+收盘开盘10日相关性的排名取反，捕捉开盘收盘价结构",
    19: "收盘7日变化符号反转 × (1+250日收益排名)，捕捉长期动量背景下的短期反转",
    20: "开盘相对昨日高低收偏离排名的乘积取反，捕捉跳空开盘的逆势信号",
    21: "基于8日均线±波动带与2日均线的位置及量比，输出+1/-1的均线突破信号",
    22: "高价量5日相关性的5日变化 × 收盘20日波动排名取反，捕捉量价相关变化",
    23: "突破20日均高时的高价2日变化取反，捕捉创新高后的回落",
    24: "长期均线变化率<5%时用收盘偏离100日低点，否则用收盘3日变化，捕捉盘整突破",
    25: "(-收益×20日均量×VWAP×(高-收))排名，捕捉大额流出与上影线",
    26: "量5日时序与高价5日时序排名相关性的3日最大值取反，捕捉量价同步极值反转",
    27: "量排名与VWAP排名6日相关性均值与0.5比较，捕捉量价相关方向",
    28: "(20日均量与低价5日相关性 + 均价 - 收盘)标准化，捕捉放量与低位",
    29: "价格5日变化排名多重变换的乘积最小值 + 收益6日滞后时序排名，捕捉复杂动量结构",
    30: "收盘3日符号序列排名 × 5日量占20日量比，捕捉趋势一致性与放量",
    31: "收盘10日变化衰减排名 + 收益3日变化排名 + 低价量相关性符号，捕捉动量与量价",
    32: "7日均价偏离收盘标准化 + 20×VWAP与5日滞后收盘230日相关性标准化，捕捉均值回归",
    33: "(1-开/收)排名取反，捕捉开盘相对收盘强度",
    34: "波动收缩(2日/5日收益波动) + 收盘1日变化，捕捉低波动动量",
    35: "量32日时序排名 × (1-价格区间16日排名) × (1-收益32日排名)，捕捉低波动放量",
    36: "量价相关/开收价差/收益时序/VWAP量相关/长期均价偏离的加权合成排名",
    37: "开收价差1日滞后与收盘的200日相关性 + 开收价差排名，捕捉长期开收价差结构",
    38: "收盘10日时序排名取反 × 收开比排名，捕捉高位回落与高开",
    39: "收盘7日变化×(1-量比衰减排名)取反 × (1+250日收益排名)，捕捉放量下跌的动量反转",
    40: "高价10日波动排名取反 × 高价量10日相关性，捕捉高波动放量反转",
    41: "几何均价(高×低)^0.5 相对 VWAP 的偏离，捕捉均价结构",
    42: "(VWAP-收)/(VWAP+收)排名，捕捉价格相对成交均价的相对位置",
    43: "量比20日时序排名 × 收盘7日变化取反的8日时序排名，捕捉放量下跌",
    44: "高价与成交量排名5日相关性取反，捕捉高价放量背离",
    45: "5日滞后收盘20日均值 × 收盘量2日相关性 × 5日/20日收盘相关性 的排名取反",
    46: "基于20日/10日/1日收盘加速度比较，输出趋势加速/减速信号",
    47: "放量程度 × 高价偏离5日均高 × 1/收盘 - VWAP5日变化排名，捕捉放量与价格结构",
    48: "行业中性化后1日收盘自相关 × 1日收益 / 收益平方250日和，捕捉行业调整后收益自相关",
    49: "20日/10日收盘加速度<-0.1时为1，否则收盘1日变化取反，捕捉急跌反转",
    50: "量排名与VWAP排名5日相关性排名的5日最大值取反，捕捉量价相关极值",
    51: "20日/10日加速度<-0.05时为1，否则收盘1日变化取反，捕捉下跌反转",
    52: "5日最低价抬升 × 长期收益排名 × 量5日时序排名，捕捉低位抬升放量",
    53: "K线位置(收-低)/(高-低)的9日变化取反，捕捉K线结构变化反转",
    54: "-(低-收)×开盘^5/((低-高)×收盘^5)，捕捉极端价格结构",
    55: "收盘在12日高低区间的相对位置与量排名的6日相关性取反，捕捉区间位置与量背离",
    56: "(10日收益/3日收益和)排名 × (收益×市值)排名取反，捕捉小盘动量反转",
    57: "(收-VWAP)/收盘30日最大值位置衰减排名取反，捕捉均价偏离与高点位置",
    58: "板块中性化VWAP与量的相关性衰减时序排名取反，捕捉板块调整后量价背离",
    59: "行业中性化VWAP与量的相关性衰减时序排名取反，捕捉行业内量价背离",
    60: "2×K线位置量能标准化 - 收盘30日最大位置标准化 取反，捕捉量价背离",
    61: "VWAP偏离16日低点排名 与 VWAP-180日均量17日相关性排名比较，捕捉均价支撑",
    62: "VWAP与20日均量和相关性排名 与 开盘/均价/高价排名比较取反，捕捉量价结构",
    63: "行业中性化收盘2日变化衰减排名 - 混合价与180日均量相关性衰减排名 取反",
    64: "开盘低价混合与120日均量相关性 与 均价混合3日变化排名比较取反，捕捉量价背离",
    65: "开盘VWAP混合与60日均量相关性 与 开盘偏离13日低点排名比较取反，捕捉开盘支撑",
    66: "VWAP3日变化衰减排名 + 低位与开盘均价比衰减时序排名 取反，捕捉均价动量反转",
    67: "高价偏离2日低点 ^ 板块/子行业中性化VWAP与20日均量相关性 取反，捕捉高价放量背离",
    68: "收盘与15日均量相关性时序 与 收盘低价混合1日变化排名比较取反，捕捉量价动量",
    69: "行业中性化VWAP2日变化最大值 ^ 收盘VWAP混合与20日均量相关性时序 取反",
    70: "VWAP1日变化 ^ 行业中性化收盘与50日均量相关性时序 取反",
    71: "收盘与180日均量相关性衰减时序 与 (低+开-2VWAP)^2衰减时序 的最大值",
    72: "均价与40日均量相关性衰减 / VWAP量与18日时序相关性衰减",
    73: "VWAP4日变化衰减 与 开盘低价混合负变化衰减时序 的最大值取反",
    74: "收盘与30日均量相关性 与 高价VWAP混合与量相关性 比较取反",
    75: "VWAP与量4日相关性 与 低价与50日均量12日相关性 比较",
    76: "VWAP1日变化衰减 与 板块中性化低价与81日均量相关性时序 的最大值取反",
    77: "均价高价与VWAP高价差衰减 与 均价40日均量相关性衰减 的最小值",
    78: "低价VWAP混合与40日均量相关性 ^ VWAP与量排名相关性",
    79: "板块中性化收盘开盘混合1日变化 与 行业中性化VWAP与20日均量相关性 比较",
    80: "行业中性化开盘高价混合4日变化符号 ^ 行业中性化高价与10日均量相关性时序 取反",
    81: "价格排名连乘的对数 与 VWAP量相关性 比较取反",
    82: "开盘1日变化衰减 与 板块/子行业中性化量与20日均量相关性衰减时序 的最小值取反",
    83: "高低价差5日均值2日滞后排名×量排名 / 高低价差与(VWAP-收)比",
    84: "(VWAP-15日最大VWAP)20日时序排名的带符号幂(收盘4日变化)，捕捉均价极值与动量",
    85: "高价收盘混合与30日均量相关性 ^ 均价与量10日时序相关性，捕捉量价结构",
    86: "收盘与20日均量和相关性时序 与 开盘收盘与VWAP开盘关系 比较取反",
    87: "收盘VWAP混合1日变化衰减 与 行业中性化81日均量与收盘相关性衰减时序 最大值取反",
    88: "开盘低价与高价收盘排名差衰减 与 收盘8日时序与60日均量相关性衰减时序 最小值",
    89: "低价与10日均量相关性衰减时序 - 行业中性化VWAP3日变化衰减时序",
    90: "收盘偏离4日高点 ^ 子行业中性化40日均量与低价相关性时序 取反",
    91: "行业中性化收盘与量相关性衰减时序 - VWAP与30日均量相关性衰减 取反",
    92: "均价收盘与低价开盘比较衰减 与 低价与30日均量排名相关性衰减 最小值",
    93: "行业中性化VWAP与81日均量相关性衰减 / 收盘VWAP混合2日变化衰减",
    94: "VWAP偏离11日低点 ^ VWAP19日时序与60日均量相关性时序 取反",
    95: "开盘偏离12日低点 与 均价与40日均量相关性^5时序 比较",
    96: "VWAP量相关性衰减 与 收盘60日均量相关最大位置衰减时序 最大值取反",
    97: "行业中性化低价VWAP混合3日变化衰减 - 低价与60日均量相关性时序衰减 取反",
    98: "VWAP与5日均量和相关性衰减 - 开盘与15日均量相关最小位置衰减时序",
    99: "均价与60日均量相关性 与 低价与量相关性 比较取反",
    100: "行业中性化K线位置量能 - 行业中性化收盘与20日均量相关 的差 × 量比 取反",
    101: "(收-开)/(高-低)，经典K线实体占比，衡量日内方向强度",
}


# ---------------------------------------------------------------------------
# 101 因子定义: (id, formula_text, builder)
# ---------------------------------------------------------------------------
def _alpha_builders() -> list[tuple[int, str, Callable[[], _Node]]]:
    return [
        (1, "(rank(ts_argmax(signedpower(((returns<0)?stddev(returns,20):close),2),5))-0.5)",
         lambda: Sub(R(TsArgMax(SignedPow(Where(Lt(Ret(), 0), Std(Ret(), 20), _close), 2.0), 5)), 0.5)),
        (2, "-1*correlation(rank(delta(log(volume),2)),rank((close-open)/open),6)",
         lambda: Neg(Corr(R(Delta(Log(_volume), 2)), R(Div(Sub(_close, _open), _open)), 6))),
        (3, "-1*correlation(rank(open),rank(volume),10)",
         lambda: Neg(Corr(R(_open), R(_volume), 10))),
        (4, "-1*ts_rank(rank(low),9)",
         lambda: Neg(TsRank(R(_low), 9))),
        (5, "rank((open-(sum(vwap,10)/10)))*(-1*abs(rank((close-vwap))))",
         lambda: Mul(R(Sub(_open, Div(Sum(_vwap(), 10), 10))), Neg(Abs(R(Sub(_close, _vwap())))))),
        (6, "-1*correlation(open,volume,10)",
         lambda: Neg(Corr(_open, _volume, 10))),
        (7, "((adv20<volume)?((-1*ts_rank(abs(delta(close,7)),60))*sign(delta(close,7))):(-1*1))",
         lambda: Where(Lt(Adv(20), _volume),
                       Mul(Neg(TsRank(Abs(Delta(_close, 7)), 60)), Sign(Delta(_close, 7))),
                       -1.0)),
        (8, "-1*rank(((sum(open,5)*sum(returns,5))-delay((sum(open,5)*sum(returns,5)),10)))",
         lambda: Neg(R(Sub(Mul(Sum(_open, 5), Sum(Ret(), 5)),
                           D(Mul(Sum(_open, 5), Sum(Ret(), 5)), 10))))),
        (9, "((0<ts_min(delta(close,1),5))?delta(close,1):((ts_max(delta(close,1),5)<0)?delta(close,1):(-1*delta(close,1))))",
         lambda: Where(Gt(0, TsMin(Delta(_close, 1), 5)), Delta(_close, 1),
                       Where(Lt(TsMax(Delta(_close, 1), 5), 0), Delta(_close, 1),
                             Neg(Delta(_close, 1))))),
        (10, "rank(((0<ts_min(delta(close,1),4))?delta(close,1):((ts_max(delta(close,1),4)<0)?delta(close,1):(-1*delta(close,1)))))",
         lambda: R(Where(Gt(0, TsMin(Delta(_close, 1), 4)), Delta(_close, 1),
                         Where(Lt(TsMax(Delta(_close, 1), 4), 0), Delta(_close, 1),
                               Neg(Delta(_close, 1)))))),
        (11, "((rank(ts_max((vwap-close),3))+rank(ts_min((vwap-close),3)))*rank(delta(volume,3)))",
         lambda: Mul(Add(R(TsMax(Sub(_vwap(), _close), 3)), R(TsMin(Sub(_vwap(), _close), 3))),
                     R(Delta(_volume, 3)))),
        (12, "(sign(delta(volume,1))*(-1*delta(close,1)))",
         lambda: Mul(Sign(Delta(_volume, 1)), Neg(Delta(_close, 1)))),
        (13, "-1*rank(covariance(rank(close),rank(volume),5))",
         lambda: Neg(R(Cov(R(_close), R(_volume), 5)))),
        (14, "((-1*rank(delta(returns,3)))*correlation(open,volume,10))",
         lambda: Mul(Neg(R(Delta(Ret(), 3))), Corr(_open, _volume, 10))),
        (15, "-1*sum(rank(correlation(rank(high),rank(volume),3)),3)",
         lambda: Neg(Sum(R(Corr(R(_high), R(_volume), 3)), 3))),
        (16, "-1*rank(covariance(rank(high),rank(volume),5))",
         lambda: Neg(R(Cov(R(_high), R(_volume), 5)))),
        (17, "(((-1*rank(ts_rank(close,10)))*rank(delta(delta(close,1),1)))*rank(ts_rank((volume/adv20),5)))",
         lambda: Mul(Mul(Neg(R(TsRank(_close, 10))), R(Delta(Delta(_close, 1), 1))),
                     R(TsRank(Div(_volume, Adv(20)), 5)))),
        (18, "-1*rank(((stddev(abs((close-open)),5)+(close-open))+correlation(close,open,10)))",
         lambda: Neg(R(Add(Add(Std(Abs(Sub(_close, _open)), 5), Sub(_close, _open)),
                           Corr(_close, _open, 10))))),
        (19, "((-1*sign(((close-delay(close,7))+delta(close,7))))*(1+rank((1+sum(returns,250)))))",
         lambda: Mul(Neg(Sign(Add(Sub(_close, D(_close, 7)), Delta(_close, 7)))),
                     Add(1.0, R(Add(1.0, Sum(Ret(), 250)))))),
        (20, "(((-1*rank((open-delay(high,1))))*rank((open-delay(close,1))))*rank((open-delay(low,1))))",
         lambda: Mul(Mul(Neg(R(Sub(_open, D(_high, 1)))), R(Sub(_open, D(_close, 1)))),
                     R(Sub(_open, D(_low, 1))))),
        (21, "((((sum(close,8)/8)+stddev(close,8))<(sum(close,2)/2))?(-1*1):(((sum(close,2)/2)<((sum(close,8)/8)-stddev(close,8)))?1:(((1<(volume/adv20))||((volume/adv20)==1))?1:(-1*1))))",
         lambda: Where(Lt(Add(Div(Sum(_close, 8), 8), Std(_close, 8)), Div(Sum(_close, 2), 2)),
                       -1.0,
                       Where(Lt(Div(Sum(_close, 2), 2), Sub(Div(Sum(_close, 8), 8), Std(_close, 8))),
                             1.0,
                             Where(Ge(Div(_volume, Adv(20)), 1.0), 1.0, -1.0)))),
        (22, "-1*(delta(correlation(high,volume,5),5)*rank(stddev(close,20)))",
         lambda: Neg(Mul(Delta(Corr(_high, _volume, 5), 5), R(Std(_close, 20))))),
        (23, "(((sum(high,20)/20)<high)?(-1*delta(high,2)):0)",
         lambda: Where(Lt(Div(Sum(_high, 20), 20), _high), Neg(Delta(_high, 2)), 0.0)),
        (24, "((((delta((sum(close,100)/100),100)/delay(close,100))<0.05)||((delta((sum(close,100)/100),100)/delay(close,100))==0.05))?(-1*(close-ts_min(close,100))):(-1*delta(close,3)))",
         lambda: Where(Le(Div(Delta(Div(Sum(_close, 100), 100), 100), D(_close, 100)), 0.05),
                       Neg(Sub(_close, TsMin(_close, 100))), Neg(Delta(_close, 3)))),
        (25, "rank(((((-1*returns)*adv20)*vwap)*(high-close)))",
         lambda: R(Mul(Mul(Mul(Neg(Ret()), Adv(20)), _vwap()), Sub(_high, _close)))),
        (26, "-1*ts_max(correlation(ts_rank(volume,5),ts_rank(high,5),5),3)",
         lambda: Neg(TsMax(Corr(TsRank(_volume, 5), TsRank(_high, 5), 5), 3))),
        (27, "((0.5<rank((sum(correlation(rank(volume),rank(vwap),6),2)/2.0)))?(-1*1):1)",
         lambda: Where(Gt(0.5, R(Div(Sum(Corr(R(_volume), R(_vwap()), 6), 2), 2.0))), -1.0, 1.0)),
        (28, "scale(((correlation(adv20,low,5)+((high+low)/2))-close))",
         lambda: Scale(Sub(Add(Corr(Adv(20), _low, 5), Div(Add(_high, _low), 2)), _close))),
        (29, "(min(product(rank(rank(scale(log(sum(ts_min(rank(rank((-1*rank(delta((close-1),5))))),2),1))))),1),5)+ts_rank(delay((-1*returns),6),5))",
         lambda: Add(Min(Prod(R(R(Scale(Log(Sum(TsMin(R(R(Neg(R(Delta(Sub(_close, 1), 5))))), 2), 1))))), 1), 5),
                         TsRank(D(Neg(Ret()), 6), 5))),
        (30, "(((1.0-rank(((sign((close-delay(close,1)))+sign((delay(close,1)-delay(close,2))))+sign((delay(close,2)-delay(close,3))))))*sum(volume,5))/sum(volume,20))",
         lambda: Div(Mul(Sub(1.0, R(Add(Add(Sign(Sub(_close, D(_close, 1))), Sign(Sub(D(_close, 1), D(_close, 2)))),
                                            Sign(Sub(D(_close, 2), D(_close, 3)))))), Sum(_volume, 5)),
                     Sum(_volume, 20))),
        (31, "((rank(rank(rank(decay_linear((-1*rank(rank(delta(close,10)))),10))))+rank((-1*delta(close,3))))+sign(scale(correlation(adv20,low,12))))",
         lambda: Add(Add(R(R(R(Decay(Neg(R(R(Delta(_close, 10)))), 10)))), R(Neg(Delta(_close, 3)))),
                     Sign(Scale(Corr(Adv(20), _low, 12))))),
        (32, "(scale(((sum(close,7)/7)-close))+(20*scale(correlation(vwap,delay(close,5),230))))",
         lambda: Add(Scale(Sub(Div(Sum(_close, 7), 7), _close)),
                     Mul(20.0, Scale(Corr(_vwap(), D(_close, 5), 230))))),
        (33, "rank((-1*((1-(open/close))^1)))",
         lambda: R(Neg(Pow(Sub(1.0, Div(_open, _close)), 1)))),
        (34, "rank(((1-rank((stddev(returns,2)/stddev(returns,5))))+(1-rank(delta(close,1)))))",
         lambda: R(Add(Sub(1.0, R(Div(Std(Ret(), 2), Std(Ret(), 5)))), Sub(1.0, R(Delta(_close, 1)))))),
        (35, "((ts_rank(volume,32)*(1-ts_rank(((close+high)-low),16)))*(1-ts_rank(returns,32)))",
         lambda: Mul(Mul(TsRank(_volume, 32), Sub(1.0, TsRank(Sub(Add(_close, _high), _low), 16))),
                     Sub(1.0, TsRank(Ret(), 32)))),
        (36, "(((((2.21*rank(correlation((close-open),delay(volume,1),15)))+(0.7*rank((open-close))))+(0.73*rank(ts_rank(delay((-1*returns),6),5))))+rank(abs(correlation(vwap,adv20,6))))+(0.6*rank((((sum(close,200)/200)-open)*(close-open)))))",
         lambda: Add(Add(Add(Add(Mul(2.21, R(Corr(Sub(_close, _open), D(_volume, 1), 15))),
                                  Mul(0.7, R(Sub(_open, _close)))),
                              Mul(0.73, R(TsRank(D(Neg(Ret()), 6), 5)))),
                          R(Abs(Corr(_vwap(), Adv(20), 6)))),
                      Mul(0.6, R(Mul(Sub(Div(Sum(_close, 200), 200), _open), Sub(_close, _open)))))),
        (37, "(rank(correlation(delay((open-close),1),close,200))+rank((open-close)))",
         lambda: Add(R(Corr(D(Sub(_open, _close), 1), _close, 200)), R(Sub(_open, _close)))),
        (38, "((-1*rank(ts_rank(close,10)))*rank((close/open)))",
         lambda: Mul(Neg(R(TsRank(_close, 10))), R(Div(_close, _open)))),
        (39, "((-1*rank((delta(close,7)*(1-rank(decay_linear((volume/adv20),9))))))*(1+rank(sum(returns,250))))",
         lambda: Mul(Neg(R(Mul(Delta(_close, 7), Sub(1.0, R(Decay(Div(_volume, Adv(20)), 9)))))),
                     Add(1.0, R(Sum(Ret(), 250))))),
        (40, "((-1*rank(stddev(high,10)))*correlation(high,volume,10))",
         lambda: Mul(Neg(R(Std(_high, 10))), Corr(_high, _volume, 10))),
        (41, "(((high*low)^0.5)-vwap)",
         lambda: Sub(Pow(Mul(_high, _low), 0.5), _vwap())),
        (42, "(rank((vwap-close))/rank((vwap+close)))",
         lambda: Div(R(Sub(_vwap(), _close)), R(Add(_vwap(), _close)))),
        (43, "(ts_rank((volume/adv20),20)*ts_rank((-1*delta(close,7)),8))",
         lambda: Mul(TsRank(Div(_volume, Adv(20)), 20), TsRank(Neg(Delta(_close, 7)), 8))),
        (44, "-1*correlation(high,rank(volume),5)",
         lambda: Neg(Corr(_high, R(_volume), 5))),
        (45, "(-1*((rank((sum(delay(close,5),20)/20))*correlation(close,volume,2))*rank(correlation(sum(close,5),sum(close,20),2))))",
         lambda: Neg(Mul(Mul(R(Div(Sum(D(_close, 5), 20), 20)), Corr(_close, _volume, 2)),
                         R(Corr(Sum(_close, 5), Sum(_close, 20), 2))))),
        (46, "((0.25<(((delay(close,20)-delay(close,10))/10)-((delay(close,10)-close)/10)))?(-1*1):(((((delay(close,20)-delay(close,10))/10)-((delay(close,10)-close)/10))<0)?1:((-1*1)*(close-delay(close,1)))))",
         lambda: Where(Gt(0.25, Sub(Div(Sub(D(_close, 20), D(_close, 10)), 10), Div(Sub(D(_close, 10), _close), 10))),
                       -1.0,
                       Where(Lt(Sub(Div(Sub(D(_close, 20), D(_close, 10)), 10), Div(Sub(D(_close, 10), _close), 10)), 0),
                             1.0, Neg(Sub(_close, D(_close, 1)))))),
        (47, "((((rank((1/close))*volume)/adv20)*((high*rank((high-close)))/(sum(high,5)/5)))-rank((vwap-delay(vwap,5))))",
         lambda: Sub(Mul(Div(Mul(R(Div(1.0, _close)), _volume), Adv(20)),
                         Div(Mul(_high, R(Sub(_high, _close))), Div(Sum(_high, 5), 5))),
                    R(Sub(_vwap(), D(_vwap(), 5))))),
        (48, "(indneutralize(((correlation(delta(close,1),delta(delay(close,1),1),250)*delta(close,1))/close),IndClass.subindustry)/sum(((delta(close,1)/delay(close,1))^2),250))",
         lambda: Div(Ind(Div(Mul(Corr(Delta(_close, 1), Delta(D(_close, 1), 1), 250), Delta(_close, 1)), _close)),
                     Sum(Pow(Div(Delta(_close, 1), D(_close, 1)), 2), 250))),
        (49, "(((((delay(close,20)-delay(close,10))/10)-((delay(close,10)-close)/10))<(-1*0.1))?1:((-1*1)*(close-delay(close,1))))",
         lambda: Where(Lt(Sub(Div(Sub(D(_close, 20), D(_close, 10)), 10), Div(Sub(D(_close, 10), _close), 10)), -0.1),
                       1.0, Neg(Sub(_close, D(_close, 1))))),
        (50, "-1*ts_max(rank(correlation(rank(volume),rank(vwap),5)),5)",
         lambda: Neg(TsMax(R(Corr(R(_volume), R(_vwap()), 5)), 5))),
        (51, "(((((delay(close,20)-delay(close,10))/10)-((delay(close,10)-close)/10))<(-1*0.05))?1:((-1*1)*(close-delay(close,1))))",
         lambda: Where(Lt(Sub(Div(Sub(D(_close, 20), D(_close, 10)), 10), Div(Sub(D(_close, 10), _close), 10)), -0.05),
                       1.0, Neg(Sub(_close, D(_close, 1))))),
        (52, "((((-1*ts_min(low,5))+delay(ts_min(low,5),5))*rank(((sum(returns,240)-sum(returns,20))/220)))*ts_rank(volume,5))",
         lambda: Mul(Mul(Add(Neg(TsMin(_low, 5)), D(TsMin(_low, 5), 5)),
                         R(Div(Sub(Sum(Ret(), 240), Sum(Ret(), 20)), 220))),
                     TsRank(_volume, 5))),
        (53, "-1*delta((((close-low)-(high-close))/(close-low)),9)",
         lambda: Neg(Delta(Div(Sub(Sub(_close, _low), Sub(_high, _close)), Sub(_close, _low)), 9))),
        (54, "((-1*((low-close)*(open^5)))/((low-high)*(close^5)))",
         lambda: Div(Neg(Mul(Sub(_low, _close), Pow(_open, 5))), Mul(Sub(_low, _high), Pow(_close, 5)))),
        (55, "-1*correlation(rank(((close-ts_min(low,12))/(ts_max(high,12)-ts_min(low,12)))),rank(volume),6)",
         lambda: Neg(Corr(R(Div(Sub(_close, TsMin(_low, 12)), Sub(TsMax(_high, 12), TsMin(_low, 12)))),
                          R(_volume), 6))),
        (56, "(0-(1*(rank((sum(returns,10)/sum(sum(returns,2),3)))*rank((returns*cap)))))",
         lambda: Neg(Mul(R(Div(Sum(Ret(), 10), Sum(Sum(Ret(), 2), 3))), R(Mul(Ret(), Cap()))))),
        (57, "(0-(1*((close-vwap)/decay_linear(rank(ts_argmax(close,30)),2))))",
         lambda: Neg(Div(Sub(_close, _vwap()), Decay(R(TsArgMax(_close, 30)), 2)))),
        (58, "(-1*ts_rank(decay_linear(correlation(IndNeutralize(vwap,IndClass.sector),volume,3.92795),7.89291),5.50322))",
         lambda: Neg(TsRank(Decay(Corr(Ind(_vwap()), _volume, 3.92795), 7.89291), 5.50322))),
        (59, "(-1*ts_rank(decay_linear(correlation(IndNeutralize(((vwap*0.728317)+(vwap*(1-0.728317))),IndClass.industry),volume,4.25197),16.2289),8.19648))",
         lambda: Neg(TsRank(Decay(Corr(Ind(Add(Mul(_vwap(), 0.728317), Mul(_vwap(), 0.271683))), _volume, 4.25197), 16.2289), 8.19648))),
        (60, "(0-(1*((2*scale(rank(((((close-low)-(high-close))/(high-low))*volume))))-scale(rank(ts_argmax(close,10))))))",
         lambda: Neg(Sub(Mul(2.0, Scale(R(Mul(Div(Sub(Sub(_close, _low), Sub(_high, _close)), Sub(_high, _low)), _volume)))),
                         Scale(R(TsArgMax(_close, 10)))))),
        (61, "(rank((vwap-ts_min(vwap,16.1219)))<rank(correlation(vwap,adv180,17.9282)))",
         lambda: Lt(R(Sub(_vwap(), TsMin(_vwap(), 16.1219))), R(Corr(_vwap(), Adv(180), 17.9282)))),
        (62, "((rank(correlation(vwap,sum(adv20,22.4101),9.91009))<rank(((rank(open)+rank(open))<(rank(((high+low)/2))+rank(high)))))*-1)",
         lambda: Neg(Lt(R(Corr(_vwap(), Sum(Adv(20), 22.4101), 9.91009)),
                        R(Lt(Add(R(_open), R(_open)), Add(R(Div(Add(_high, _low), 2)), R(_high))))))),
        (63, "((rank(decay_linear(delta(IndNeutralize(close,IndClass.industry),2.25164),8.22237))-rank(decay_linear(correlation(((vwap*0.318108)+(open*(1-0.318108))),sum(adv180,37.2467),13.557),12.2883)))*-1)",
         lambda: Neg(Sub(R(Decay(Delta(Ind(_close), 2.25164), 8.22237)),
                         R(Decay(Corr(Add(Mul(_vwap(), 0.318108), Mul(_open, 0.681892)), Sum(Adv(180), 37.2467), 13.557), 12.2883))))),
        (64, "((rank(correlation(sum(((open*0.178404)+(low*(1-0.178404))),12.7054),sum(adv120,12.7054),16.6208))<rank(delta(((((high+low)/2)*0.178404)+(vwap*(1-0.178404))),3.69741)))*-1)",
         lambda: Neg(Lt(R(Corr(Sum(Add(Mul(_open, 0.178404), Mul(_low, 0.821596)), 12.7054),
                               Sum(Adv(120), 12.7054), 16.6208)),
                        R(Delta(Add(Mul(Div(Add(_high, _low), 2), 0.178404), Mul(_vwap(), 0.821596)), 3.69741))))),
        (65, "((rank(correlation(((open*0.00817205)+(vwap*(1-0.00817205))),sum(adv60,8.6911),6.40374))<rank((open-ts_min(open,13.635))))*-1)",
         lambda: Neg(Lt(R(Corr(Add(Mul(_open, 0.00817205), Mul(_vwap(), 0.99182795)), Sum(Adv(60), 8.6911), 6.40374)),
                        R(Sub(_open, TsMin(_open, 13.635)))))),
        (66, "((rank(decay_linear(delta(vwap,3.51013),7.23052))+ts_rank(decay_linear(((((low*0.96633)+(low*(1-0.96633)))-vwap)/(open-((high+low)/2))),11.4157),6.72611))*-1)",
         lambda: Neg(Add(R(Decay(Delta(_vwap(), 3.51013), 7.23052)),
                         TsRank(Decay(Div(Sub(Add(Mul(_low, 0.96633), Mul(_low, 0.03367)), _vwap()),
                                           Sub(_open, Div(Add(_high, _low), 2))), 11.4157), 6.72611)))),
        (67, "((rank((high-ts_min(high,2.14593)))^rank(correlation(IndNeutralize(vwap,IndClass.sector),IndNeutralize(adv20,IndClass.subindustry),6.02936)))*-1)",
         lambda: Neg(Pow(R(Sub(_high, TsMin(_high, 2.14593))),
                         R(Corr(Ind(_vwap()), Ind(Adv(20)), 6.02936))))),
        (68, "((ts_rank(correlation(rank(close),rank(adv15),8.91644),13.4133)<rank(delta(((close*0.518371)+(low*(1-0.518371))),1.06157)))*-1)",
         lambda: Neg(Lt(TsRank(Corr(R(_close), R(Adv(15)), 8.91644), 13.4133),
                        R(Delta(Add(Mul(_close, 0.518371), Mul(_low, 0.481629)), 1.06157))))),
        (69, "((rank(ts_max(delta(IndNeutralize(vwap,IndClass.industry),2.72412),4.79344))^ts_rank(correlation(((close*0.490655)+(vwap*(1-0.490655))),adv20,4.92416),9.0615))*-1)",
         lambda: Neg(Pow(R(TsMax(Delta(Ind(_vwap()), 2.72412), 4.79344)),
                         TsRank(Corr(Add(Mul(_close, 0.490655), Mul(_vwap(), 0.509345)), Adv(20), 4.92416), 9.0615)))),
        (70, "((rank(delta(vwap,1.29456))^ts_rank(correlation(IndNeutralize(close,IndClass.industry),adv50,17.8256),17.9171))*-1)",
         lambda: Neg(Pow(R(Delta(_vwap(), 1.29456)),
                         TsRank(Corr(Ind(_close), Adv(50), 17.8256), 17.9171)))),
        (71, "max(ts_rank(decay_linear(correlation(ts_rank(close,3.43976),ts_rank(adv180,12.0647),18.0175),4.20501),15.6948),ts_rank(decay_linear((rank(((low+open)-(vwap+vwap)))^2),16.4662),4.4388))",
         lambda: Max(TsRank(Decay(Corr(TsRank(_close, 3.43976), TsRank(Adv(180), 12.0647), 18.0175), 4.20501), 15.6948),
                     TsRank(Decay(Pow(R(Sub(Add(_low, _open), Add(_vwap(), _vwap()))), 2), 16.4662), 4.4388))),
        (72, "(rank(decay_linear(correlation(((high+low)/2),adv40,8.93345),10.1519))/rank(decay_linear(correlation(ts_rank(vwap,3.72469),ts_rank(volume,18.5188),6.86671),2.95011)))",
         lambda: Div(R(Decay(Corr(Div(Add(_high, _low), 2), Adv(40), 8.93345), 10.1519)),
                     R(Decay(Corr(TsRank(_vwap(), 3.72469), TsRank(_volume, 18.5188), 6.86671), 2.95011)))),
        (73, "(max(rank(decay_linear(delta(vwap,4.72775),2.91864)),ts_rank(decay_linear(((delta(((open*0.147155)+(low*(1-0.147155))),2.03608)/((open*0.147155)+(low*(1-0.147155))))*-1),3.33829),16.7411))*-1)",
         lambda: Neg(Max(R(Decay(Delta(_vwap(), 4.72775), 2.91864)),
                         TsRank(Decay(Neg(Div(Delta(Add(Mul(_open, 0.147155), Mul(_low, 0.852845)), 2.03608),
                                              Add(Mul(_open, 0.147155), Mul(_low, 0.852845)))), 3.33829), 16.7411)))),
        (74, "((rank(correlation(close,sum(adv30,37.4843),15.1365))<rank(correlation(rank(((high*0.0261661)+(vwap*(1-0.0261661)))),rank(volume),11.4791)))*-1)",
         lambda: Neg(Lt(R(Corr(_close, Sum(Adv(30), 37.4843), 15.1365)),
                        R(Corr(R(Add(Mul(_high, 0.0261661), Mul(_vwap(), 0.9738339))), R(_volume), 11.4791))))),
        (75, "(rank(correlation(vwap,volume,4.24304))<rank(correlation(rank(low),rank(adv50),12.4413)))",
         lambda: Lt(R(Corr(_vwap(), _volume, 4.24304)), R(Corr(R(_low), R(Adv(50)), 12.4413)))),
        (76, "(max(rank(decay_linear(delta(vwap,1.24383),11.8259)),ts_rank(decay_linear(ts_rank(correlation(IndNeutralize(low,IndClass.sector),adv81,8.14941),19.569),17.1543),19.383))*-1)",
         lambda: Neg(Max(R(Decay(Delta(_vwap(), 1.24383), 11.8259)),
                         TsRank(Decay(TsRank(Corr(Ind(_low), Adv(81), 8.14941), 19.569), 17.1543), 19.383)))),
        (77, "min(rank(decay_linear(((((high+low)/2)+high)-(vwap+high)),20.0451)),rank(decay_linear(correlation(((high+low)/2),adv40,3.1614),5.64125)))",
         lambda: Min(R(Decay(Sub(Add(Div(Add(_high, _low), 2), _high), Add(_vwap(), _high)), 20.0451)),
                     R(Decay(Corr(Div(Add(_high, _low), 2), Adv(40), 3.1614), 5.64125)))),
        (78, "(rank(correlation(sum(((low*0.352233)+(vwap*(1-0.352233))),19.7428),sum(adv40,19.7428),6.83313))^rank(correlation(rank(vwap),rank(volume),4.69792)))",
         lambda: Pow(R(Corr(Sum(Add(Mul(_low, 0.352233), Mul(_vwap(), 0.647767)), 19.7428),
                            Sum(Adv(40), 19.7428), 6.83313)),
                     R(Corr(R(_vwap()), R(_volume), 4.69792)))),
        (79, "(rank(delta(IndNeutralize(((close*0.60733)+(open*(1-0.60733))),IndClass.sector),1.23438))<rank(correlation(IndNeutralize(vwap,IndClass.industry),IndNeutralize(adv20,IndClass.industry),3.68973)))",
         lambda: Lt(R(Delta(Ind(Add(Mul(_close, 0.60733), Mul(_open, 0.39267))), 1.23438)),
                    R(Corr(Ind(_vwap()), Ind(Adv(20)), 3.68973)))),
        (80, "((rank(sign(delta(IndNeutralize(((open*0.868128)+(high*(1-0.868128))),IndClass.industry),4.04545)))^ts_rank(correlation(IndNeutralize(high,IndClass.industry),IndNeutralize(adv10,IndClass.industry),5.11456),5.53756))*-1)",
         lambda: Neg(Pow(R(Sign(Delta(Ind(Add(Mul(_open, 0.868128), Mul(_high, 0.131872))), 4.04545))),
                         TsRank(Corr(Ind(_high), Ind(Adv(10)), 5.11456), 5.53756)))),
        (81, "((rank(log(product(rank((rank(correlation(vwap,sum(adv10,49.6054),8.47743))^4)),14.9655)))<rank(correlation(rank(vwap),rank(volume),5.07914)))*-1)",
         lambda: Neg(Lt(R(Log(Prod(R(Pow(R(Corr(_vwap(), Sum(Adv(10), 49.6054), 8.47743)), 4)), 14.9655))),
                        R(Corr(R(_vwap()), R(_volume), 5.07914))))),
        (82, "(min(rank(decay_linear(delta(open,1.46063),14.8717)),ts_rank(decay_linear(correlation(IndNeutralize(volume,IndClass.sector),IndNeutralize(adv20,IndClass.subindustry),7.91047),6.5325),17.0568))*-1)",
         lambda: Neg(Min(R(Decay(Delta(_open, 1.46063), 14.8717)),
                         TsRank(Decay(Corr(Ind(_volume), Ind(Adv(20)), 7.91047), 6.5325), 17.0568)))),
        (83, "((rank(delay(((high-low)/(sum(close,5)/5)),2))*rank(rank(volume)))/(((high-low)/(sum(close,5)/5))/(vwap-close)))",
         lambda: Div(Mul(R(D(Div(Sub(_high, _low), Div(Sum(_close, 5), 5)), 2)), R(R(_volume))),
                     Div(Div(Sub(_high, _low), Div(Sum(_close, 5), 5)), Sub(_vwap(), _close)))),
        (84, "signedpower(ts_rank((vwap-ts_max(vwap,15.3217)),20.7127),delta(close,4.96796))",
         lambda: SignedPow(TsRank(Sub(_vwap(), TsMax(_vwap(), 15.3217)), 20.7127), Delta(_close, 4.96796))),
        (85, "(rank(correlation(((high*0.876703)+(close*(1-0.876703))),adv30,9.61331))^rank(correlation(ts_rank(((high+low)/2),3.70596),ts_rank(volume,10.1595),7.11408)))",
         lambda: Pow(R(Corr(Add(Mul(_high, 0.876703), Mul(_close, 0.123297)), Adv(30), 9.61331)),
                     R(Corr(TsRank(Div(Add(_high, _low), 2), 3.70596), TsRank(_volume, 10.1595), 7.11408)))),
        (86, "((ts_rank(correlation(close,sum(adv20,14.7444),6.00049),20.4195)<rank(((open+close)-(vwap+open))))*-1)",
         lambda: Neg(Lt(TsRank(Corr(_close, Sum(Adv(20), 14.7444), 6.00049), 20.4195),
                        R(Sub(Add(_open, _close), Add(_vwap(), _open)))))),
        (87, "(max(rank(decay_linear(delta(((close*0.369701)+(vwap*(1-0.369701))),1.91233),2.65461)),ts_rank(decay_linear(abs(correlation(IndNeutralize(adv81,IndClass.industry),close,13.4132)),4.89768),14.4535))*-1)",
         lambda: Neg(Max(R(Decay(Delta(Add(Mul(_close, 0.369701), Mul(_vwap(), 0.630299)), 1.91233), 2.65461)),
                         TsRank(Decay(Abs(Corr(Ind(Adv(81)), _close, 13.4132)), 4.89768), 14.4535)))),
        (88, "min(rank(decay_linear(((rank(open)+rank(low))-(rank(high)+rank(close))),8.06882)),ts_rank(decay_linear(correlation(ts_rank(close,8.44728),ts_rank(adv60,20.6966),8.01266),6.65053),2.61957))",
         lambda: Min(R(Decay(Sub(Add(R(_open), R(_low)), Add(R(_high), R(_close))), 8.06882)),
                     TsRank(Decay(Corr(TsRank(_close, 8.44728), TsRank(Adv(60), 20.6966), 8.01266), 6.65053), 2.61957))),
        (89, "(ts_rank(decay_linear(correlation(((low*0.967285)+(low*(1-0.967285))),adv10,6.94279),5.51607),3.79744)-ts_rank(decay_linear(delta(IndNeutralize(vwap,IndClass.industry),3.48158),10.1466),15.3012))",
         lambda: Sub(TsRank(Decay(Corr(Add(Mul(_low, 0.967285), Mul(_low, 0.032715)), Adv(10), 6.94279), 5.51607), 3.79744),
                     TsRank(Decay(Delta(Ind(_vwap()), 3.48158), 10.1466), 15.3012))),
        (90, "((rank((close-ts_max(close,4.66719)))^ts_rank(correlation(IndNeutralize(adv40,IndClass.subindustry),low,5.38375),3.21856))*-1)",
         lambda: Neg(Pow(R(Sub(_close, TsMax(_close, 4.66719))),
                         TsRank(Corr(Ind(Adv(40)), _low, 5.38375), 3.21856)))),
        (91, "((ts_rank(decay_linear(decay_linear(correlation(IndNeutralize(close,IndClass.industry),volume,9.74928),16.398),3.83219),4.8667)-rank(decay_linear(correlation(vwap,adv30,4.01303),2.6809)))*-1)",
         lambda: Neg(Sub(TsRank(Decay(Decay(Corr(Ind(_close), _volume, 9.74928), 16.398), 3.83219), 4.8667),
                         R(Decay(Corr(_vwap(), Adv(30), 4.01303), 2.6809))))),
        (92, "min(ts_rank(decay_linear(((((high+low)/2)+close)<(low+open)),14.7221),18.8683),ts_rank(decay_linear(correlation(rank(low),rank(adv30),7.58555),6.94024),6.80584))",
         lambda: Min(TsRank(Decay(Lt(Add(Div(Add(_high, _low), 2), _close), Add(_low, _open)), 14.7221), 18.8683),
                     TsRank(Decay(Corr(R(_low), R(Adv(30)), 7.58555), 6.94024), 6.80584))),
        (93, "(ts_rank(decay_linear(correlation(IndNeutralize(vwap,IndClass.industry),adv81,17.4193),19.848),7.54455)/rank(decay_linear(delta(((close*0.524434)+(vwap*(1-0.524434))),2.77377),16.2664)))",
         lambda: Div(TsRank(Decay(Corr(Ind(_vwap()), Adv(81), 17.4193), 19.848), 7.54455),
                     R(Decay(Delta(Add(Mul(_close, 0.524434), Mul(_vwap(), 0.475566)), 2.77377), 16.2664)))),
        (94, "((rank((vwap-ts_min(vwap,11.5783)))^ts_rank(correlation(ts_rank(vwap,19.6462),ts_rank(adv60,4.02992),18.0926),2.70756))*-1)",
         lambda: Neg(Pow(R(Sub(_vwap(), TsMin(_vwap(), 11.5783))),
                         TsRank(Corr(TsRank(_vwap(), 19.6462), TsRank(Adv(60), 4.02992), 18.0926), 2.70756)))),
        (95, "(rank((open-ts_min(open,12.4105)))<ts_rank((rank(correlation(sum(((high+low)/2),19.1351),sum(adv40,19.1351),12.8742))^5),11.7584))",
         lambda: Lt(R(Sub(_open, TsMin(_open, 12.4105))),
                    TsRank(Pow(R(Corr(Sum(Div(Add(_high, _low), 2), 19.1351), Sum(Adv(40), 19.1351), 12.8742)), 5), 11.7584))),
        (96, "(max(ts_rank(decay_linear(correlation(rank(vwap),rank(volume),3.83878),4.16783),8.38151),ts_rank(decay_linear(ts_argmax(correlation(ts_rank(close,7.45404),ts_rank(adv60,4.13242),3.65459),12.6556),14.0365),13.4143))*-1)",
         lambda: Neg(Max(TsRank(Decay(Corr(R(_vwap()), R(_volume), 3.83878), 4.16783), 8.38151),
                         TsRank(Decay(TsArgMax(Corr(TsRank(_close, 7.45404), TsRank(Adv(60), 4.13242), 3.65459), 12.6556), 14.0365), 13.4143)))),
        (97, "((rank(decay_linear(delta(IndNeutralize(((low*0.721001)+(vwap*(1-0.721001))),IndClass.industry),3.3705),20.4523))-ts_rank(decay_linear(ts_rank(correlation(ts_rank(low,7.87871),ts_rank(adv60,17.255),4.97547),18.5925),15.1602),8.88993))*-1)",
         lambda: Neg(Sub(R(Decay(Delta(Ind(Add(Mul(_low, 0.721001), Mul(_vwap(), 0.278999))), 3.3705), 20.4523)),
                         TsRank(Decay(TsRank(Corr(TsRank(_low, 7.87871), TsRank(Adv(60), 17.255), 4.97547), 18.5925), 15.1602), 8.88993)))),
        (98, "(rank(decay_linear(correlation(vwap,sum(adv5,26.4719),4.58418),7.18088))-rank(decay_linear(ts_rank(ts_argmin(correlation(rank(open),rank(adv15),20.8187),8.62571),6.95668),8.07206)))",
         lambda: Sub(R(Decay(Corr(_vwap(), Sum(Adv(5), 26.4719), 4.58418), 7.18088)),
                     R(Decay(TsRank(TsArgMin(Corr(R(_open), R(Adv(15)), 20.8187), 8.62571), 6.95668), 8.07206)))),
        (99, "((rank(correlation(sum(((high+low)/2),19.8975),sum(adv60,19.8975),8.8136))<rank(correlation(low,volume,6.28259)))*-1)",
         lambda: Neg(Lt(R(Corr(Sum(Div(Add(_high, _low), 2), 19.8975), Sum(Adv(60), 19.8975), 8.8136)),
                        R(Corr(_low, _volume, 6.28259))))),
        (100, "(0-(1*(((1.5*scale(indneutralize(indneutralize(rank(((((close-low)-(high-close))/(high-low))*volume)),IndClass.subindustry),IndClass.subindustry)))-scale(indneutralize((correlation(close,rank(adv20),5)-rank(ts_argmin(close,30))),IndClass.subindustry)))*(volume/adv20))))",
         lambda: Neg(Mul(Sub(Mul(1.5, Scale(Ind(Ind(R(Mul(Div(Sub(Sub(_close, _low), Sub(_high, _close)), Sub(_high, _low)), _volume)))))),
                              Scale(Ind(Sub(Corr(_close, R(Adv(20)), 5), R(TsArgMin(_close, 30)))))),
                          Div(_volume, Adv(20))))),
        (101, "((close-open)/((high-low)+.001))",
         lambda: Div(Sub(_close, _open), Add(Sub(_high, _low), 0.001))),
    ]


# ---------------------------------------------------------------------------
# 目录与计算入口
# ---------------------------------------------------------------------------
def _build_catalog() -> dict[int, dict]:
    catalog: dict[int, dict] = {}
    for fid, formula, builder in _alpha_builders():
        catalog[fid] = {
            "id": fid,
            "name": f"{_FACTOR_PREFIX}_{fid:03d}",
            "formula": formula,
            "builder": builder,
            "needs_industry": fid in _NEEDS_INDUSTRY,
        }
    return catalog


ALPHA101: dict[int, dict] = _build_catalog()


def alpha101_metadata() -> list[dict]:
    """因子元数据清单 (id/name/formula/needs_industry/description)。"""
    return [
        {
            "id": f["id"],
            "name": f["name"],
            "formula": f["formula"],
            "needs_industry": f["needs_industry"],
            "description": _ALPHA101_DESC.get(f["id"], ""),
        }
        for f in ALPHA101.values()
    ]


def _materialize(frame: pl.DataFrame, node: _Node) -> pl.DataFrame:
    """后序物化节点树：每个节点一个 with_columns, 单一 .over() 上下文。"""
    for child in node.children:
        frame = _materialize(frame, child)
    if node.is_base or node.name in frame.columns:
        return frame
    if node.materializer is not None:
        return node.materializer(frame, node)
    expr = node.expr
    over = _over(node)
    if over is not None:
        expr = expr.over(over)
    return frame.with_columns(expr.alias(node.name))


def compute_alpha101(
    frame: pl.DataFrame,
    factor_ids: Iterable[int] | None = None,
    *,
    industry_col: str | None = INDUSTRY_COL,
) -> pl.DataFrame:
    """在面板上计算 Alpha101 因子列。

    返回原 frame + 附加列 alpha101_NNN (Float64)。基础列 vwap/returns 若缺失会先补算。
    行业中性化因子 (needs_industry=True) 仅在 frame 含行业列时计算, 否则跳过。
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

    ids = sorted(ALPHA101) if factor_ids is None else sorted(set(factor_ids))
    has_industry = industry_col is not None and industry_col in frame.columns

    token = _counter_var.set(itertools.count())
    try:
        for fid in ids:
            spec = ALPHA101.get(fid)
            if spec is None:
                continue
            if spec["needs_industry"] and not has_industry:
                continue
            try:
                root = spec["builder"]()
                frame = _materialize(frame, root)
                # 先把结果列物化 (来自 root 临时列), 再清理临时列
                # 除零等运算会产出 ±inf / NaN (如 #53/54/83 对原始价格差取商),
                # 这类非有限值会污染逐日截面 Pearson IC, 统一转为 null 表示"无效值"。
                col = pl.col(root.name).cast(pl.Float64)
                frame = frame.with_columns(
                    pl.when(col.is_finite()).then(col).otherwise(None).alias(spec["name"])
                )
                temps = [c for c in frame.columns if c.startswith("_a101_")]
                frame = frame.drop(temps)
            except Exception:
                # 单因子失败不阻断其余因子 (fail-soft); 上层 IC 诊断会以 null 覆盖缺列
                continue
    finally:
        _counter_var.reset(token)
    return frame


__all__ = [
    "ALPHA101",
    "alpha101_metadata",
    "compute_alpha101",
    "INDUSTRY_COL",
    "NEEDS_INDUSTRY",
]
