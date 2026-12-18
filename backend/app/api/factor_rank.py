"""多因子量化投研排名 API。

复用 FactorBacktestService 加载全市场因子面板（动量/量价/财务三组），
对每个因子做截面 z-score 标准化，反向因子取负号，三大类等权加权，
输出综合得分排名，并支持行业分组过滤。
"""
from __future__ import annotations

import functools
import json
import logging
import os
import threading
from datetime import datetime, timedelta

import polars as pl
from fastapi import APIRouter, HTTPException, Query, Request

from app.market_time import cn_today
from app.api.backtest import _get_engine
from app.services.ttl_cache import ttl_cache

router = APIRouter(prefix="/api/factor-rank", tags=["factor-rank"])


# 通用单飞 (single-flight) 装饰器: 按 (端点名, 请求参数) 构造 key, 同 key 并发请求串行化——
# 第一个执行重算, 其余阻塞等待复用其结果。与 /alpha101/rank 的手写单飞锁同源, 用于根治
# 「并发多个重端点 + 财务同步」触发的 polars 并发死锁 (0 CPU 永久挂起)。仅用于会触发全量
# polars 重算的重端点; 轻量读取端点 (/presets /industries /concepts 等) 不加锁。
# 注意: 必须定义在模块顶部 (各端点的 @singleflight(...) 装饰器在 import 时即求值)。
_GENERIC_SF_LOCKS: dict[tuple, threading.Lock] = {}
_GENERIC_SF_LOCKS_GUARD = threading.Lock()


def _generic_sf_lock(key: tuple) -> threading.Lock:
    with _GENERIC_SF_LOCKS_GUARD:
        lock = _GENERIC_SF_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _GENERIC_SF_LOCKS[key] = lock
        return lock


def _sf_hashable(v):
    try:
        hash(v)
        return v
    except TypeError:
        return str(v)


def singleflight(prefix: str):
    """端点单飞装饰器: 同 (prefix + 查询参数) 的并发请求串行化, 其余阻塞等待复用计算结果。"""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key_items = [(k, _sf_hashable(v)) for k, v in sorted(kwargs.items()) if k != "request"]
            key = (prefix, tuple(key_items))
            lock = _generic_sf_lock(key)
            lock.acquire()
            try:
                return fn(*args, **kwargs)
            finally:
                lock.release()
        return wrapper
    return deco


# 5 风格因子（2026-12-08 子因子级 IC 诊断后精简：删除 17 个纯噪声/负信号子因子）。
# 原 8 风格（动量/质量/成长/价值/规模/低波动/交易活跃度/技术）删去成长/规模/技术 3 个整风格：
# 技术指标(rsi/kdj)全噪声、成长(营收/净利增速)负信号(成长陷阱)、规模(log_float_mv)负且不稳。
# 保留风格内只留有信号的子因子：动量只留 change_pct(短期反转)、质量只留 debt_ratio(低负债)、
# 价值只留 pb(低PB)、低波动留 annual_vol+amplitude(低波动低振幅)、交易活跃度两因子全保留。
STYLE_FACTORS: list[tuple[str, list[str]]] = [
    ("动量", ["change_pct"]),
    ("质量", ["debt_ratio_latest"]),
    ("价值", ["pb_latest"]),
    ("低波动", ["annual_vol_20d", "amplitude"]),
    ("交易活跃度", ["turnover_rate", "vol_ratio_5d"]),
]

# 舆情风格因子：纯情绪/关注度。数据来自 ext_data 快照表（人气榜 + 股吧情绪），不在因子面板里，
# 由 _load_sentiment 单独加载并合成。仅当日截面有数据（历史回测 by_date=True 时全 0）。
# 子因子 (合成列名, 是否反向)：反向 = 数值越小越优。
# 关键: 热度要区分方向——「涨出来的热度」算正、「跌出来的热度」算负, 由 hot_directional 承载。
# 分析师评级/预测 EPS 已移入「预期」风格（语义更准）。
SENTIMENT_STYLE = "舆情"
SENTIMENT_FACTORS: list[tuple[str, bool]] = [
    ("hot_directional", False),      # 带方向热度 = 热度强度 × 涨跌方向 (涨正跌负)
    ("hot_rank_change_hist", False), # 较长周期排名变化, 正=关注度上升
    ("guba_sentiment", False),       # 股吧散户情绪 (-1~1, 正=偏多 负=偏空)
]

# 预期风格因子（分析师预期，公募指增核心 alpha）：数据来自 ext_data/ext_research_report。
# 评级值(买入3>增持2>中性0)、评级变化(上调正/下调负)、预测 EPS、预测 PE(越低越优)。
EXPECT_STYLE = "预期"
EXPECT_FACTORS: list[tuple[str, bool]] = [
    ("report_rating_value", False),   # 评级值 买入3>增持2>中性0, 越大越看好
    ("report_rating_change", False),  # 评级变化, 正=上调/关注升温
    ("report_predict_eps", False),    # 下一财年机构预测 EPS, 越大越好
    ("report_predict_pe", True),      # 预期 PE, 越低越优 (前瞻估值)
]

# 资金风格因子（资金面）：主力净流入占比 + 融资余额变化。数据来自 ext_data/ext_fund_flow
# 与 ext_data/ext_margin_detail。主力=特大单+大单；融资余额变化率反映杠杆资金情绪。
FUND_STYLE = "资金"
FUND_FACTORS: list[tuple[str, bool]] = [
    ("main_net_inflow_ratio", False),  # 主力净流入占比 = (特大单+大单净额)/成交额
    ("margin_balance_chg", False),     # 融资余额 N 日变化率, 正=杠杆资金加仓
]

# 事件风格因子（龙虎榜）：机构专用席位净买入强度。数据来自 aksource /dragon_tiger。
EVENT_STYLE = "事件"
EVENT_FACTORS: list[tuple[str, bool]] = [
    ("dragon_tiger_org_net", False),  # 机构席位净买入强度 (净额/成交额)
]

# 筹码风格因子（筹码面）：股东户数环比。数据来自东财 F10 股东研究
# (经本地 aksource /holder_num_history, 季频落盘)。户数下降=筹码集中=主力吸筹(反向)。
# 2026-12-08 IC 实证: 户数环比 ic_ir 0.120/ic_pos 59.1% 为唯一稳定正信号;
# 户均流通股(绝对量, 规模混杂) ic_ir 0.010、集中度评级 ic_ir 0.075 均弱 → 剔除, 只留环比。
CHIP_STYLE = "筹码"
CHIP_FACTORS: list[tuple[str, bool]] = [
    ("holder_num_chg", True),        # 股东户数环比 (户数增=散户化, 反向)
]

# 红利风格因子：股息率 (TTM 每股现金股利 / 收盘价)。数据来自东财 F10 分红送配
# (经本地 aksource /dividend), 由 _load_dividend 单独加载, 消费端除以 close 得股息率。
# 高股息是银行/公用事业等防御标的的核心特征。仅当日截面有数据 (by_date=True 全 0)。
DIVIDEND_STYLE = "红利"
DIVIDEND_FACTORS: list[tuple[str, bool]] = [
    ("dividend_yield", False),  # 股息率 TTM, 越高越优 (防御/价值)
]

# 全部快照风格（无历史序列，仅当日截面；by_date=True 时得分全 0）。
# 顺序即展示顺序；统一走 z-score + clip ±3 + 缺失填 0。
SNAPSHOT_STYLES: list[tuple[str, list[tuple[str, bool]]]] = [
    (SENTIMENT_STYLE, SENTIMENT_FACTORS),
    (EXPECT_STYLE, EXPECT_FACTORS),
    (FUND_STYLE, FUND_FACTORS),
    (EVENT_STYLE, EVENT_FACTORS),
    (CHIP_STYLE, CHIP_FACTORS),
    (DIVIDEND_STYLE, DIVIDEND_FACTORS),
]

# 有历史序列、可回测的快照风格：事件 (ext_dragon_tiger_org, 日频) 与筹码
# (ext_holder_num, 季频按报告期落盘) 已改 timeseries, by_date=True 时与基础风格
# 同口径按 date 分组 z-score, 可直接跑 IC/绩效。
# 其余快照风格 (舆情/预期/资金/红利) 仍无历史序列, by_date=True 全 0。
SERIES_SNAPSHOT_STYLES: frozenset[str] = frozenset({EVENT_STYLE, CHIP_STYLE})

# 筹码因子披露滞后缓冲 (天): 股东户数随定期报告披露, 报告期 (END_DATE) 与实际公告
# 存在 30~120 天滞后 (年报最长)。东财 gdrs 无公告日字段, 无法精确 point-in-time,
# 故按报告期顺延固定天数作为「生效日」再做前向填充, 保守抵消前视偏差 (季频慢变量, 近似足够)。
_CHIP_DISCLOSE_LAG_DAYS = 45

# 全部风格名（8 基础 + 6 快照），顺序即展示顺序。
ALL_STYLES: list[str] = [s for s, _ in STYLE_FACTORS] + [s for s, _ in SNAPSHOT_STYLES]

# 动态合成因子（z-score 前由基础因子算出）：ep_latest(=roe/pb)、beta_60d 已随噪声子因子删除而清空。
DYNAMIC_FACTORS: dict[str, str] = {}

# 滚动回归动态因子（需历史 close 序列）：beta_60d 已删除。
ROLLING_FACTORS: frozenset[str] = frozenset()

# 反向因子（数值越小越优）：z-score 后取负号
REVERSE_FACTORS = {
    "debt_ratio_latest", "pb_latest", "annual_vol_20d",
    "amplitude", "turnover_rate", "vol_ratio_5d",
}

# 多套权重方案（风格间加权、风格内等权；权重和 = 1.0）
# 2026-12-08 子因子级 IC 诊断后精简因子体系：删除成长/规模/技术 3 个整风格
# (技术指标全噪声、成长负信号(成长陷阱)、规模负且不稳)，风格从 8 基础 + 6 快照 = 14 减为
# 5 基础(动量/质量/价值/低波动/交易活跃度) + 6 快照 = 11。
# 删除后重跑风格级 IC (259 交易日): 交易活跃度 0.315 / 动量 0.191 / 低波动 0.071 /
# 质量 0.063 / 价值 0.041 / 事件 0.395 / 筹码 0.124。
# 事件/筹码按用户定档 10% / 5% (原 5% / 2% 上调, 反映 IC 实证); 舆情/预期/资金/红利
# 无历史序列保持观察仓 2%/2%/2%/1%。另类桶合计 0.22, 主桶(5 基础) = 0.78。
# 「去噪」方案: 5 基础按 ic_ir 归一化; 其余主题方案: 5 基础按原配比等比缩放回 0.78。
WEIGHT_PRESETS: dict[str, dict[str, float]] = {
    "去噪": {"交易活跃度": 0.360605, "动量": 0.218851, "低波动": 0.081617, "质量": 0.071725, "价值": 0.047202, "舆情": 0.02, "预期": 0.02, "资金": 0.02, "事件": 0.10, "筹码": 0.05, "红利": 0.01},
    "行业对标": {"动量": 0.209421, "质量": 0.139765, "价值": 0.116456, "低波动": 0.139765, "交易活跃度": 0.174593, "舆情": 0.02, "预期": 0.02, "资金": 0.02, "事件": 0.10, "筹码": 0.05, "红利": 0.01},
    "数据校准": {"交易活跃度": 0.260030, "动量": 0.207970, "低波动": 0.124800, "质量": 0.093600, "价值": 0.093600, "舆情": 0.02, "预期": 0.02, "资金": 0.02, "事件": 0.10, "筹码": 0.05, "红利": 0.01},
    "均衡": {"动量": 0.181849, "质量": 0.181940, "价值": 0.182029, "低波动": 0.117091, "交易活跃度": 0.117091, "舆情": 0.02, "预期": 0.02, "资金": 0.02, "事件": 0.10, "筹码": 0.05, "红利": 0.01},
    "动量成长": {"动量": 0.326240, "质量": 0.127612, "价值": 0.127610, "低波动": 0.070926, "交易活跃度": 0.127612, "舆情": 0.02, "预期": 0.02, "资金": 0.02, "事件": 0.10, "筹码": 0.05, "红利": 0.01},
    "价值质量": {"质量": 0.259758, "价值": 0.260121, "动量": 0.101763, "低波动": 0.101763, "交易活跃度": 0.056595, "舆情": 0.02, "预期": 0.02, "资金": 0.02, "事件": 0.10, "筹码": 0.05, "红利": 0.01},
    "低波防御": {"低波动": 0.245700, "质量": 0.192370, "交易活跃度": 0.149651, "价值": 0.096140, "动量": 0.096139, "舆情": 0.02, "预期": 0.02, "资金": 0.02, "事件": 0.10, "筹码": 0.05, "红利": 0.01},
    "等权": {**{s: 1.0 / 11 for s, _ in STYLE_FACTORS}, **{s: 1.0 / 11 for s, _ in SNAPSHOT_STYLES}},
}

DEFAULT_PRESET = "去噪"


def _all_factor_names() -> list[str]:
    """返回需要从面板加载的基础因子名（动态合成 ep_latest 与滚动 beta_60d 均已删除）。"""
    names = [f for _, factors in STYLE_FACTORS for f in factors]
    return [f for f in names if f not in DYNAMIC_FACTORS and f not in ROLLING_FACTORS]


def _resolve_weights(preset: str | None) -> dict[str, float]:
    """按方案名解析权重（未知方案回退默认）。"""
    return WEIGHT_PRESETS.get(preset or DEFAULT_PRESET, WEIGHT_PRESETS[DEFAULT_PRESET])


def _load_panel(engine) -> pl.DataFrame:
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig

    today = cn_today()
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=today, end=today, asset_type="stock",
    )
    return FactorBacktestService(engine)._load_factor_panel(
        config, names, warmup_bars=60,
    )


@ttl_cache(seconds=600, maxsize=8)  # 维表日级更新，缓存 10 分钟抗高频轮询
def _load_industry_map(engine) -> pl.DataFrame:
    """读同花顺行业归属，返回 symbol -> industry 两列。"""
    repo = getattr(engine, "repo", None)
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    if data_dir is None:
        return pl.DataFrame()
    path = data_dir / "ext_data" / "ext_hy_ths" / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    df = pl.read_parquet(path)
    if "symbol" not in df.columns or "所属同花顺行业" not in df.columns:
        return pl.DataFrame()
    return df.select(
        [pl.col("symbol"), pl.col("所属同花顺行业").alias("industry")]
    ).unique(subset=["symbol"], keep="last")


@ttl_cache(seconds=600, maxsize=8)  # 维表日级更新，缓存 10 分钟抗高频轮询
def _load_concept_map(engine) -> pl.DataFrame:
    """读同花顺概念归属（ext_gn_ths），返回 symbol -> concept 两列长表（一只股票多概念多行）。

    「所属概念」为分号分隔字符串，拆成多行便于按概念过滤；剔除空概念。
    """
    repo = getattr(engine, "repo", None)
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    if data_dir is None:
        return pl.DataFrame()
    path = data_dir / "ext_data" / "ext_gn_ths" / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    df = pl.read_parquet(path)
    if "symbol" not in df.columns or "所属概念" not in df.columns:
        return pl.DataFrame()
    return (
        df.select([pl.col("symbol"), pl.col("所属概念")])
        .filter(pl.col("所属概念").is_not_null())
        .with_columns(pl.col("所属概念").str.split(";").alias("_concepts"))
        .explode("_concepts")
        .with_columns(pl.col("_concepts").str.strip_chars().alias("concept"))
        .filter(pl.col("concept") != "")
        .select(["symbol", "concept"])
        .unique(subset=["symbol", "concept"])
    )


@ttl_cache(seconds=600, maxsize=8)  # 维表日级更新，缓存 10 分钟抗高频轮询
def _load_name_map(engine) -> pl.DataFrame:
    """读 instruments 股票名称与归属，返回 symbol/name/_is_bj/_is_st 列。"""
    repo = getattr(engine, "repo", None)
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    if data_dir is None:
        return pl.DataFrame()
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return pl.DataFrame()
    df = pl.read_parquet(path)
    if "symbol" not in df.columns or "name" not in df.columns:
        return pl.DataFrame()
    return df.select(
        [
            pl.col("symbol"),
            pl.col("name"),
            # 北交所：8/4/92 开头
            pl.col("symbol").str.contains(r"^(8|4|92)").alias("_is_bj"),
            # ST 股：名称含 ST（不区分大小写）
            pl.col("name").str.to_uppercase().str.contains("ST").alias("_is_st"),
            # 退市股：名称含「退」（如 退市创兴 / 乐视退），实盘不可交易
            pl.col("name").str.contains("退").alias("_is_delisted"),
        ]
    ).unique(subset=["symbol"], keep="last")


def _data_dir(engine):
    repo = getattr(engine, "repo", None)
    return getattr(getattr(repo, "store", None), "data_dir", None)


def _load_sentiment(engine) -> pl.DataFrame:
    """读人气榜 + 股吧情绪快照表, 返回 symbol -> 舆情子因子列 (无数据的股票缺失)。

    两张表均为 snapshot 模式 (ext_data/<id>/part.parquet), 覆盖率天然有限:
    人气榜只吐前 100, 股吧覆盖人气榜中抓取成功的标的。
    缺失在 _compute_scores 里填中性。hot_directional 由人气榜 rank 与当日
    涨跌幅 change_pct 合成: 热度强度 × 涨跌方向 (涨的热度正、跌的热度负)。
    分析师评级/预测已移入「预期」风格 (_load_expect)。
    """
    data_dir = _data_dir(engine)
    if data_dir is None:
        return pl.DataFrame()

    frames: list[pl.DataFrame] = []

    # 1) 人气榜 → 带方向热度 hot_directional + 关注度趋势
    hp = data_dir / "ext_data" / "ext_hot_rank" / "part.parquet"
    if hp.exists():
        try:
            hot = pl.read_parquet(hp)
            if "symbol" in hot.columns and "rank" in hot.columns:
                hot = hot.unique(subset=["symbol"], keep="last")
                exprs = [
                    pl.col("symbol"),
                    ((101.0 - pl.col("rank").cast(pl.Float64)) / 100.0).alias("_hotness"),
                ]
                if "change_pct" in hot.columns:
                    exprs.append(pl.col("change_pct").cast(pl.Float64).fill_null(0.0).alias("_hot_dir_pct"))
                else:
                    exprs.append(pl.lit(0.0).alias("_hot_dir_pct"))
                if "rank_change_hist" in hot.columns:
                    exprs.append(pl.col("rank_change_hist").cast(pl.Float64).alias("hot_rank_change_hist"))
                hot = hot.select(exprs)
                hot = hot.with_columns(
                    (pl.col("_hotness") * pl.when(pl.col("_hot_dir_pct") > 0).then(1.0)
                     .when(pl.col("_hot_dir_pct") < 0).then(-1.0).otherwise(0.0)).alias("hot_directional")
                ).drop(["_hotness", "_hot_dir_pct"])
                frames.append(hot)
        except Exception:  # noqa: BLE001
            pass

    # 2) 股吧情绪 → 散户情绪
    gp = data_dir / "ext_data" / "ext_guba_sentiment" / "part.parquet"
    if gp.exists():
        try:
            gub = pl.read_parquet(gp)
            if "symbol" in gub.columns and "sentiment_score" in gub.columns:
                gub = gub.select([pl.col("symbol"), pl.col("sentiment_score").cast(pl.Float64).alias("guba_sentiment")])
                frames.append(gub.unique(subset=["symbol"], keep="last"))
        except Exception:  # noqa: BLE001
            pass

    if not frames:
        return pl.DataFrame()
    out = frames[0]
    for f in frames[1:]:
        out = out.join(f, on="symbol", how="outer", coalesce=True)
    return out


def _load_expect(engine) -> pl.DataFrame:
    """读研报评级快照表, 返回 symbol -> 分析师预期因子列 (评级值/评级变化/预测EPS/预期PE)。

    东财研报中心 ratingChange 为评级动态(正=上调/关注升温), predictNextYearPe 为
    下一财年预期 PE(越低越优, 反向由 EXPECT_FACTORS 承载)。
    """
    data_dir = _data_dir(engine)
    if data_dir is None:
        return pl.DataFrame()
    rp = data_dir / "ext_data" / "ext_research_report" / "part.parquet"
    if not rp.exists():
        return pl.DataFrame()
    try:
        rep = pl.read_parquet(rp)
        if "symbol" not in rep.columns:
            return pl.DataFrame()
        need = {
            "rating_value": "report_rating_value",
            "rating_change": "report_rating_change",
            "predict_eps": "report_predict_eps",
            "predict_pe": "report_predict_pe",
        }
        cols = [pl.col("symbol")] + [pl.col(k).cast(pl.Float64).alias(v) for k, v in need.items() if k in rep.columns]
        return rep.select(cols).unique(subset=["symbol"], keep="last")
    except Exception:  # noqa: BLE001
        return pl.DataFrame()


def _sina_to_symbol(x: str) -> str | None:
    """新浪式代码 'sh600519'/'sz000001'/'bj830832' → '600519.SH'/'000001.SZ'/'830832.BJ'。"""
    if not x:
        return None
    s = str(x).strip().lower()
    if len(s) < 3 or s[:2] not in ("sh", "sz", "bj"):
        return None
    return f"{s[2:]}.{s[:2].upper()}"


def _margin_code_to_symbol(code: str) -> str | None:
    """两融纯数字代码 → symbol；过滤 ETF(5/15/16 开头)与北交所(8/4/92)。"""
    c = str(code).strip()
    if len(c) != 6 or not c.isdigit():
        return None
    if c.startswith(("5", "15", "16", "8", "4", "92")):
        return None
    if c.startswith("6"):
        return f"{c}.SH"
    if c.startswith(("0", "3", "2")):
        return f"{c}.SZ"
    return None


def _load_fund(engine) -> pl.DataFrame:
    """读个股资金流 + 两融明细快照表, 返回 symbol -> 资金面因子列。

    主力净流入占比 = (特大单净额 + 大单净额) / 成交额 (成交额=0 时填 0);
    融资余额变化率 = 最新融资余额 / 上一分区融资余额 - 1 (ext_margin_detail 的 timeseries)。
    注意: ext_fund_flow 的 symbol 是新浪式小写前缀(sh600519), ext_margin_detail 无 symbol
    列只有纯数字股票代码 → 均需转成 '600519.SH' 格式与因子面板对齐。
    """
    data_dir = _data_dir(engine)
    if data_dir is None:
        return pl.DataFrame()

    frames: list[pl.DataFrame] = []

    # 1) 主力净流入占比 (ext_fund_flow, timeseries 最新分区)
    ff = data_dir / "ext_data" / "ext_fund_flow" / "timeseries"
    if ff.exists():
        try:
            parts = sorted([p for p in ff.glob("date=*/part.parquet")])
            if parts:
                mf = pl.read_parquet(parts[-1])
                if "symbol" in mf.columns:
                    # 转换 symbol 后按拉取时间取最新快照 (盘中多次刷新, 取收盘前最近)
                    mf = mf.with_columns(
                        pl.col("symbol").map_elements(_sina_to_symbol, return_dtype=pl.Utf8).alias("symbol")
                    ).filter(pl.col("symbol").is_not_null())
                    if "__pull_ts__" in mf.columns:
                        mf = mf.sort("__pull_ts__").unique(subset=["symbol"], keep="last")
                    else:
                        mf = mf.unique(subset=["symbol"], keep="last")
                    # 主力净流入占比 = 净流入率 (东财主力口径, 已=主力净流入/成交额);
                    # 大单/中单净额在部分源为空, 退回 特大单净额/成交额
                    if "净流入率" in mf.columns:
                        mf = mf.with_columns(pl.col("净流入率").cast(pl.Float64).alias("main_net_inflow_ratio"))
                    elif "特大单净额" in mf.columns and "成交额" in mf.columns:
                        mf = mf.with_columns(
                            (pl.col("特大单净额").cast(pl.Float64) / pl.when(pl.col("成交额") > 0).then(pl.col("成交额").cast(pl.Float64)).otherwise(None)).alias("main_net_inflow_ratio")
                        )
                    if "main_net_inflow_ratio" in mf.columns:
                        frames.append(mf.select(["symbol", "main_net_inflow_ratio"]))
        except Exception:  # noqa: BLE001
            pass

    # 2) 融资余额变化率 (ext_margin_detail, timeseries 分区)
    md = data_dir / "ext_data" / "ext_margin_detail" / "timeseries"
    if md.exists():
        try:
            parts = sorted([p for p in md.glob("date=*/part.parquet")])
            if len(parts) >= 2:
                latest = pl.read_parquet(parts[-1])
                prev = pl.read_parquet(parts[-2])
                if "股票代码" in latest.columns and "融资余额" in latest.columns and "股票代码" in prev.columns and "融资余额" in prev.columns:
                    latest = latest.with_columns(
                        pl.col("股票代码").cast(pl.Utf8).map_elements(_margin_code_to_symbol, return_dtype=pl.Utf8).alias("symbol")
                    ).filter(pl.col("symbol").is_not_null())
                    prev = prev.with_columns(
                        pl.col("股票代码").cast(pl.Utf8).map_elements(_margin_code_to_symbol, return_dtype=pl.Utf8).alias("symbol")
                    ).filter(pl.col("symbol").is_not_null())
                    latest = latest.select([pl.col("symbol"), pl.col("融资余额").cast(pl.Float64).alias("_rz_now")]).unique(subset=["symbol"], keep="last")
                    prev = prev.select([pl.col("symbol"), pl.col("融资余额").cast(pl.Float64).alias("_rz_prev")]).unique(subset=["symbol"], keep="last")
                    rz = latest.join(prev, on="symbol", how="left")
                    rz = rz.with_columns(
                        (pl.col("_rz_now") / pl.when(pl.col("_rz_prev") > 0).then(pl.col("_rz_prev")).otherwise(None) - 1.0).alias("margin_balance_chg")
                    )
                    frames.append(rz.select(["symbol", "margin_balance_chg"]))
        except Exception:  # noqa: BLE001
            pass

    if not frames:
        return pl.DataFrame()
    out = frames[0]
    for f in frames[1:]:
        out = out.join(f, on="symbol", how="outer", coalesce=True)
    return out


_DIVIDEND_CACHE: dict = {"rows": [], "last_ok": 0.0}
_DIVIDEND_TTL_S = 3600.0 * 6


def _load_dividend() -> pl.DataFrame:
    """读东财 F10 分红 (经本地 aksource /dividend), 返回 symbol -> 每股股利_ttm。

    股息率 = 每股股利_ttm / 收盘价, 由 _build_cross_section 在 join 后用 close 列算出。
    aksource /dividend 全市场拉取较慢 (约 5400 只, 首次 ~2-3 分钟), 带 24h 缓存;
    这里后端进程内再缓存 6 小时, 避免每次排名都穿透到 aksource。
    """
    import time as _time
    if _DIVIDEND_CACHE["rows"] and _time.time() - _DIVIDEND_CACHE["last_ok"] < _DIVIDEND_TTL_S:
        rows = _DIVIDEND_CACHE["rows"]
    else:
        try:
            import httpx
            # 30s 短超时: aksource /dividend 命中 24h 缓存时秒回; 冷启动全市场拉取
            # (5538 只/12 线程) 需数分钟, 不该阻塞 /rank 主流程 —— 超时即降级为
            # 空红利(权重仅 1%), 由 aksource 后台把缓存填上后下次自然命中。
            with httpx.Client(trust_env=False, timeout=30.0) as client:
                r = client.get("http://127.0.0.1:3021/dividend")
                r.raise_for_status()
                rows = (r.json() or {}).get("data") or []
            _DIVIDEND_CACHE["rows"] = rows
            _DIVIDEND_CACHE["last_ok"] = _time.time()
        except Exception:  # noqa: BLE001
            rows = _DIVIDEND_CACHE["rows"]
    if not rows:
        return pl.DataFrame()
    return pl.DataFrame(rows).select(
        [pl.col("symbol"), pl.col("每股股利_ttm").cast(pl.Float64)]
    ).unique(subset=["symbol"], keep="last")


_EVENT_CACHE: dict = {"df": pl.DataFrame(), "last_ok": 0.0}
_EVENT_TTL_S = 3600.0 * 6


def _load_event(engine) -> pl.DataFrame:
    """读龙虎榜机构净买入最新分区, 返回 symbol -> dragon_tiger_org_net。

    数据来自 ext_dragon_tiger_org (timeseries, 每日 18:00 落盘, 可回补历史)。
    org_net_ratio = 机构专用席位净买入 / 上榜成交额, 即机构净买入强度。
    仅当日截面消费, 取最新分区; 历史回测用 _load_event_series 读全量序列。
    """
    import time as _time
    if not _EVENT_CACHE["df"].is_empty() and _time.time() - _EVENT_CACHE["last_ok"] < _EVENT_TTL_S:
        return _EVENT_CACHE["df"]
    data_dir = _data_dir(engine)
    if data_dir is None:
        return pl.DataFrame()
    base = data_dir / "ext_data" / "ext_dragon_tiger_org" / "timeseries"
    if not base.exists():
        return pl.DataFrame()
    parts = sorted(base.glob("date=*/part.parquet"))
    if not parts:
        return pl.DataFrame()
    try:
        df = pl.read_parquet(parts[-1])
    except Exception:  # noqa: BLE001
        return _EVENT_CACHE["df"]
    if "symbol" not in df.columns or "org_net_ratio" not in df.columns:
        return pl.DataFrame()
    out = df.select(
        [
            pl.col("symbol"),
            pl.col("org_net_ratio").cast(pl.Float64).alias("dragon_tiger_org_net"),
        ]
    ).unique(subset=["symbol"], keep="last")
    if not out.is_empty():
        _EVENT_CACHE["df"] = out
        _EVENT_CACHE["last_ok"] = _time.time()
    return out


def _load_event_series(engine) -> pl.DataFrame:
    """读 ext_dragon_tiger_org 全部分区, 返回 symbol×date → dragon_tiger_org_net。

    机构净买入强度 = org_net_ratio。用于 by_date=True 历史回测 (龙虎榜按日发布,
    已回补历史)。date 由分区目录 date=YYYY-MM-DD 解析, 与因子面板 date 对齐。
    """
    import datetime as _dt

    data_dir = _data_dir(engine)
    if data_dir is None:
        return pl.DataFrame()
    base = data_dir / "ext_data" / "ext_dragon_tiger_org" / "timeseries"
    if not base.exists():
        return pl.DataFrame()
    frames: list[pl.DataFrame] = []
    for part in sorted(base.glob("date=*/part.parquet")):
        d = part.parent.name.removeprefix("date=")
        try:
            dobj = _dt.date.fromisoformat(d)
            df = pl.read_parquet(part)
        except Exception:  # noqa: BLE001
            continue
        if "symbol" not in df.columns or "org_net_ratio" not in df.columns:
            continue
        df = (
            df.select(
                [
                    pl.col("symbol"),
                    pl.col("org_net_ratio").cast(pl.Float64).alias("dragon_tiger_org_net"),
                ]
            )
            .unique(subset=["symbol"], keep="last")
            .with_columns(pl.lit(dobj).cast(pl.Date).alias("date"))
        )
        frames.append(df)
    if not frames:
        return pl.DataFrame()
    return pl.concat(frames)


def _join_event_series(engine, panel: pl.DataFrame) -> pl.DataFrame:
    """把龙虎榜机构净买入序列 (symbol×date) 左连接到历史因子面板, 供 by_date 回测。

    面板已含 symbol/date 列; 未进龙虎榜的股票为 null, 由 _compute_scores 填 0 中性。
    防御性对齐 date 类型 (面板 date 可能是 Date 或 Datetime)。
    """
    ev = _load_event_series(engine)
    if ev.is_empty() or "date" not in panel.columns:
        return panel
    pdate_dtype = panel.schema.get("date")
    if pdate_dtype is not None and ev.schema.get("date") != pdate_dtype:
        ev = ev.with_columns(pl.col("date").cast(pdate_dtype))
    return panel.join(ev, on=["symbol", "date"], how="left")


_HOLDER_CACHE: dict = {"rows": [], "last_ok": 0.0}
_HOLDER_TTL_S = 3600.0 * 24


def _load_chip(engine) -> pl.DataFrame:
    """读股东户数快照 (经本地 aksource /holder_num), 返回 symbol -> 筹码因子列。

    holder_num_chg = 户数环比 (户数增=散户化, 反向由 CHIP_FACTORS 承载);
    chip_concentration = 户均流通股 (越大越集中)。仅当日截面, by_date=True 全 0。
    """
    import time as _time
    if _HOLDER_CACHE["rows"] and _time.time() - _HOLDER_CACHE["last_ok"] < _HOLDER_TTL_S:
        rows = _HOLDER_CACHE["rows"]
    else:
        try:
            import httpx
            with httpx.Client(trust_env=False, timeout=300.0) as client:
                r = client.get("http://127.0.0.1:3021/holder_num")
                r.raise_for_status()
                rows = (r.json() or {}).get("data") or []
            _HOLDER_CACHE["rows"] = rows
            _HOLDER_CACHE["last_ok"] = _time.time()
        except Exception:  # noqa: BLE001
            rows = _HOLDER_CACHE["rows"]
    if not rows:
        return pl.DataFrame()
    df = pl.DataFrame(rows)
    keep = ["symbol"]
    if "户数环比" in df.columns:
        keep.append(pl.col("户数环比").cast(pl.Float64).alias("holder_num_chg"))
    if "户均流通股" in df.columns:
        keep.append(pl.col("户均流通股").cast(pl.Float64).alias("chip_concentration"))
    return df.select(keep).unique(subset=["symbol"], keep="last")


def _load_chip_series(engine) -> pl.DataFrame:
    """读 ext_holder_num 全部分区, 返回 symbol×date(报告期) → 筹码因子列。

    holder_num_chg = 户数环比 (反向由 CHIP_FACTORS 承载);
    chip_concentration = 户均流通股 (越大越集中)。date 由分区目录 date=YYYY-MM-DD
    解析, 为报告期 END_DATE (季频), 与面板交易日对齐时由 _join_chip_series 前向填充。
    """
    import datetime as _dt

    data_dir = _data_dir(engine)
    if data_dir is None:
        return pl.DataFrame()
    base = data_dir / "ext_data" / "ext_holder_num" / "timeseries"
    if not base.exists():
        return pl.DataFrame()
    frames: list[pl.DataFrame] = []
    for part in sorted(base.glob("date=*/part.parquet")):
        d = part.parent.name.removeprefix("date=")
        try:
            dobj = _dt.date.fromisoformat(d)
            df = pl.read_parquet(part)
        except Exception:  # noqa: BLE001
            continue
        keep: list = ["symbol"]
        if "holder_num_chg" in df.columns:
            keep.append(pl.col("holder_num_chg").cast(pl.Float64).alias("holder_num_chg"))
        if "avg_free_shares" in df.columns:
            keep.append(pl.col("avg_free_shares").cast(pl.Float64).alias("chip_concentration"))
        df = (
            df.select(keep)
            .unique(subset=["symbol"], keep="last")
            .with_columns(pl.lit(dobj).cast(pl.Date).alias("date"))
        )
        frames.append(df)
    if not frames:
        return pl.DataFrame()
    return pl.concat(frames)


def _join_chip_series(engine, panel: pl.DataFrame) -> pl.DataFrame:
    """把股东户数季频序列 (symbol×报告期) point-in-time 前向填充到历史因子面板。

    户数随定期报告披露, 报告期 END_DATE 与实际公告存在滞后 (无公告日字段, 无法精确
    point-in-time), 故把报告期顺延 _CHIP_DISCLOSE_LAG_DAYS 天作为「生效日」, 再用
    asof join (backward 策略) 取每个交易日 <= 当日的最近一期报告期。未披露的股票为
    null, 由 _compute_scores 填 0 中性。防御性对齐 date 类型 (面板 date 可能 Date/Datetime)。
    """
    chip = _load_chip_series(engine)
    if chip.is_empty() or "date" not in panel.columns:
        return panel
    # 生效日 = 报告期 + 披露滞后缓冲 (抵消前视偏差)
    chip = chip.with_columns(
        pl.col("date").dt.offset_by(f"{_CHIP_DISCLOSE_LAG_DAYS}d").alias("date")
    )
    pdate_dtype = panel.schema.get("date")
    if pdate_dtype is not None and chip.schema.get("date") != pdate_dtype:
        chip = chip.with_columns(pl.col("date").cast(pdate_dtype))
    # asof join: on=date (排序键), by=symbol (分组), backward = 取 <= 面板日的最近一期
    panel_sorted = panel.sort(["symbol", "date"])
    chip_sorted = chip.sort(["symbol", "date"])
    return panel_sorted.join_asof(chip_sorted, on="date", by="symbol", strategy="backward")


def _compute_scores(
    df: pl.DataFrame, weights: dict[str, float], *, by_date: bool = False,
) -> pl.DataFrame:
    """z-score 标准化 + 动态合成因子 + 风格加权，附加 _score_{风格} 与 composite_score 列。

    by_date=False: 全表截面（单日排名）；by_date=True: 按 date 分组截面（历史绩效回测）。
    """
    z_cols: list[str] = []
    for _, factors in STYLE_FACTORS:
        for f in factors:
            z = f"_z_{f}"
            if by_date:
                expr = ((pl.col(f) - pl.col(f).mean().over("date")) / pl.col(f).std().over("date")).fill_nan(0.0)
            else:
                expr = ((pl.col(f) - pl.col(f).mean()) / pl.col(f).std()).fill_nan(0.0)
            df = df.with_columns(expr.alias(z))
            if f in REVERSE_FACTORS:
                df = df.with_columns((-pl.col(z)).alias(z))
            z_cols.append(z)

    for style, factors in STYLE_FACTORS:
        scol = f"_score_{style}"
        df = df.with_columns(pl.mean_horizontal([pl.col(f"_z_{f}") for f in factors]).alias(scol))
        df = df.with_columns(pl.when(pl.col(scol).is_null()).then(0.0).otherwise(pl.col(scol)).alias(scol))

    # 快照风格得分 (舆情/预期/资金/事件/筹码/红利)。分两类:
    # 1) 有历史序列 (事件, 见 SERIES_SNAPSHOT_STYLES): 与基础风格同口径 z-score,
    #    by_date=True 按 date 分组截面 (可回测), by_date=False 全表截面。
    # 2) 无历史序列: 仅当日截面 z-score + clip ±3, by_date=True 历史回测 → 全 0。
    # 缺失 (未进榜/无研报/无资金流/无龙虎榜/无户数/无分红) 填 0 中性, 不扰动无数据股票。
    snap_z_cols: list[str] = []
    for style, factors in SNAPSHOT_STYLES:
        scol = f"_score_{style}"
        style_z_cols: list[str] = []
        for col, rev in factors:
            if col not in df.columns:
                continue
            z = f"_z_snap_{col}"
            if style in SERIES_SNAPSHOT_STYLES:
                # 有历史序列: z-score 后缺失 (未进榜) 填 0 中性
                if by_date:
                    expr = (
                        (pl.col(col) - pl.col(col).mean().over("date"))
                        / pl.col(col).std().over("date")
                    ).fill_nan(0.0).fill_null(0.0)
                else:
                    expr = (
                        (pl.col(col) - pl.col(col).mean()) / pl.col(col).std()
                    ).fill_nan(0.0).fill_null(0.0)
                df = df.with_columns(expr.clip(-3.0, 3.0).alias(z))
            else:
                if by_date:
                    # 无历史序列, by_date 下全 0 (不产出该风格 z 列)
                    continue
                df = df.with_columns(
                    ((pl.col(col) - pl.col(col).mean()) / pl.col(col).std()).fill_nan(0.0).clip(-3.0, 3.0).alias(z)
                )
            if rev:
                df = df.with_columns((-pl.col(z)).alias(z))
            style_z_cols.append(z)
            snap_z_cols.append(z)
        if style_z_cols:
            sscore = pl.mean_horizontal([pl.col(z) for z in style_z_cols])
            df = df.with_columns(
                pl.when(sscore.is_null()).then(0.0).otherwise(sscore).alias(scol)
            )
        else:
            df = df.with_columns(pl.lit(0.0).alias(scol))

    composite = pl.lit(0.0)
    for style, _ in STYLE_FACTORS:
        composite = composite + pl.col(f"_score_{style}") * weights.get(style, 0.0)
    for style, _ in SNAPSHOT_STYLES:
        composite = composite + pl.col(f"_score_{style}") * weights.get(style, 0.0)
    return df.with_columns(composite.alias("composite_score")).drop(z_cols + snap_z_cols)


@ttl_cache(seconds=300, maxsize=4, key_fn=lambda engine, preset=None: preset)
def _build_cross_section(engine, preset: str | None = None) -> tuple[pl.DataFrame, str]:
    """加载最新截面，附加因子 z-score、风格得分、综合得分与行业。

    结果缓存 300s（按 preset 区分）：rank/ic/portfolio/attribution 等多个端点
    共享同一份截面，高并发下只重算一次，其余命中内存（polars 不可变操作，
    缓存 DataFrame 被调用方 sort/filter 不会污染缓存）。

    截面基于最新交易日 (cn_today) 全市场因子面板, 属盘后日级数据; 子因子中的
    舆情/资金/红利/龙虎榜/筹码均有各自更长周期的独立缓存 (6h~24h 或日级),
    60s 过期只会让盘中反复切回因子页时每 60s 重算一次全市场面板 (最重的单点),
    300s 显著摊薄重算频率且不损失任何盘后正确性。
    """
    panel = _load_panel(engine)
    if panel.is_empty():
        raise HTTPException(status_code=400, detail="当前无可用因子数据")

    latest_date = panel["date"].max()
    cross = panel.filter(pl.col("date") == latest_date).unique(subset=["symbol"], keep="last")

    # 先附加快照子因子 (舆情/预期/资金/事件/筹码/红利), 无数据的股票列为 null,
    # 必须在 _compute_scores 之前 join, 否则对应风格得分因缺列恒为 0。
    sentiment = _load_sentiment(engine)
    if not sentiment.is_empty():
        cross = cross.join(sentiment, on="symbol", how="left")

    expect = _load_expect(engine)
    if not expect.is_empty():
        cross = cross.join(expect, on="symbol", how="left")

    fund = _load_fund(engine)
    if not fund.is_empty():
        cross = cross.join(fund, on="symbol", how="left")

    event = _load_event(engine)
    if not event.is_empty():
        cross = cross.join(event, on="symbol", how="left")

    chip = _load_chip(engine)
    if not chip.is_empty():
        cross = cross.join(chip, on="symbol", how="left")

    # 附加红利子因子: 股息率 = 每股股利_ttm / 收盘价 (无分红的股票为 null)
    dividend = _load_dividend()
    if not dividend.is_empty():
        cross = cross.join(dividend, on="symbol", how="left")
        cross = cross.with_columns(
            (pl.col("每股股利_ttm") / pl.col("close")).alias("dividend_yield")
        )

    weights = _resolve_weights(preset)
    cross = _compute_scores(cross, weights)

    # 财务覆盖标记（供前端提示哪些票财务缺失）
    cross = cross.with_columns(
        pl.col("debt_ratio_latest").is_not_null().alias("has_financial")
    )

    # 附加行业
    industry_map = _load_industry_map(engine)
    if not industry_map.is_empty():
        cross = cross.join(industry_map, on="symbol", how="left")

    # 附加股票名称与归属标记
    name_map = _load_name_map(engine)
    if not name_map.is_empty():
        cross = cross.join(name_map, on="symbol", how="left")

    # 剔除北交所 / ST / 退市股（用户要求：投研排名只看沪深正常可交易股）
    cross = cross.filter(
        (~pl.col("_is_bj").fill_null(False))
        & (~pl.col("_is_st").fill_null(False))
        & (~pl.col("_is_delisted").fill_null(False))
    )

    return cross, str(latest_date)


@router.get("/rank")
@singleflight("rank")
def factor_rank(
    request: Request,
    industry: str | None = Query(default=None, description="行业过滤（同花顺行业名）"),
    concept: str | None = Query(default=None, description="概念过滤（同花顺概念名）"),
    limit: int = Query(default=100, ge=1, le=6000),
    preset: str | None = Query(default=None, description="权重方案（见 /presets）"),
):
    weights = _resolve_weights(preset)
    cross, data_date = _build_cross_section(_get_engine(request), preset)

    # 综合得分排名（null 得分的排最后）
    cross = cross.sort(
        ["composite_score", "turnover_rate"],
        descending=[True, True],
        nulls_last=True,
    ).with_row_index("rank", offset=1)

    if industry:
        cross = cross.filter(pl.col("industry") == industry)
    if concept:
        concept_map = _load_concept_map(_get_engine(request))
        if not concept_map.is_empty():
            symbols = (
                concept_map.filter(pl.col("concept") == concept)
                .get_column("symbol")
                .unique()
            )
            cross = cross.filter(pl.col("symbol").is_in(symbols))

    # 过滤后总数（未截断），供前端展示真实股票池大小；rows 仍按 limit 截断
    total = cross.height

    style_names = ALL_STYLES
    cols = [
        "rank", "symbol", "name", "composite_score", "industry",
        "change_pct", "turnover_rate", "has_financial",
        *[f"_score_{s}" for s in style_names],
    ]
    rows = cross.head(limit).select(cols).to_dicts()
    return {
        "data_date": data_date, "count": total, "rows": rows,
        "weights": weights, "preset": preset or DEFAULT_PRESET,
    }


@router.get("/presets")
def list_presets():
    """返回所有权重方案（供前端下拉切换）。"""
    return {"presets": WEIGHT_PRESETS, "default": DEFAULT_PRESET, "styles": ALL_STYLES}


@router.get("/industries")
def list_industries(request: Request):
    """返回有数据的行业列表（供前端分组下拉）。"""
    industry_map = _load_industry_map(_get_engine(request))
    if industry_map.is_empty():
        return {"industries": []}
    industries = (
        industry_map.filter(pl.col("industry").is_not_null())
        .group_by("industry")
        .len()
        .sort("len", descending=True)
        .get_column("industry")
        .to_list()
    )
    return {"industries": industries}


@router.get("/concepts")
def list_concepts(request: Request):
    """返回有数据的概念列表（按股票数降序，供前端概念下拉）。"""
    concept_map = _load_concept_map(_get_engine(request))
    if concept_map.is_empty():
        return {"concepts": []}
    concepts = (
        concept_map.group_by("concept")
        .len()
        .sort("len", descending=True)
        .get_column("concept")
        .to_list()
    )
    return {"concepts": concepts}


@router.get("/performance")
def factor_performance(
    request: Request,
    days: int = Query(default=120, ge=30, le=500, description="回看交易日数"),
    long_pct: float = Query(default=0.10, ge=0.05, le=0.50, description="做多/做空比例"),
    preset: str | None = Query(default=None, description="权重方案（见 /presets）"),
):
    """组合绩效（多空分开）: 纯多头 / 纯空头 / 多空价差 三组净值 + 指标。

    每日按综合分截面排序, 做多 top long_pct%、做空 bottom long_pct%。
    返回三档口径:
      - long:   纯多头 (做多 top, A 股可直接实现)
      - short:  纯空头 (做空 bottom, 融券理论口径)
      - metrics/nav: 多空价差 (市场中性 alpha, 做多 top − 做空 bottom)
    T 日选股持有 T+1 日收益。基准 = 全市场等权日收益。
    """
    from app.api.backtest import _get_engine
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig
    import numpy as np

    weights = _resolve_weights(preset)

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)  # warmup 余量, 末尾只取 days 个交易日

    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)

    empty = {"nav": [], "benchmark": [], "metrics": {}, "weights": weights, "preset": preset or DEFAULT_PRESET}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    # 每股票下日收益 (T 日收盘选股, T+1 日持有)
    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )

    # 附事件/筹码序列 + 截面 z-score + 风格加权（按 date 分组）
    panel = _join_event_series(_get_engine(request), panel)
    panel = _join_chip_series(_get_engine(request), panel)
    panel = _compute_scores(panel, weights, by_date=True)

    # 原始因子列在 z-score 之后不再需要，只留排名/聚合所需列（纯裁剪，结果逐位不变，
    # 降 group_by 聚合阶段的中间副本内存）。
    panel = panel.select(["symbol", "date", "composite_score", "next_ret"])

    # 每日截面排名, 标记 top(做多) / bottom(做空)
    panel = panel.with_columns(
        [
            pl.col("composite_score").rank(method="ordinal", descending=True).over("date").alias("_rank"),
            pl.len().over("date").alias("_cnt"),
        ]
    ).with_columns(
        pl.when(pl.col("_rank") <= (pl.col("_cnt") * long_pct).floor())
        .then(1.0)
        .when(pl.col("_rank") > (pl.col("_cnt") * (1.0 - long_pct)).floor())
        .then(-1.0)
        .otherwise(None)
        .alias("_side")
    )

    # 多头/空头/市场 每日平均收益
    long_daily = panel.filter(pl.col("_side") == 1.0).group_by("date").agg(pl.col("next_ret").mean().alias("long_ret"))
    short_daily = panel.filter(pl.col("_side") == -1.0).group_by("date").agg(pl.col("next_ret").mean().alias("short_ret"))
    mkt_daily = panel.group_by("date").agg(pl.col("next_ret").mean().alias("mkt_ret"))

    daily = (
        long_daily.join(short_daily, on="date", how="inner")
        .join(mkt_daily, on="date", how="inner")
        .with_columns((pl.col("long_ret") - pl.col("short_ret")).alias("ls_ret"))
        .sort("date")
        .drop_nulls(subset=["ls_ret", "mkt_ret"])
    ).tail(days)

    if daily.height < 20:
        return empty

    ls = daily["ls_ret"].to_numpy()
    mkt = daily["mkt_ret"].to_numpy()
    long_arr = daily["long_ret"].to_numpy()
    short_arr = daily["short_ret"].to_numpy()  # bottom 组合的实际日收益（做空收益 = -short_arr）
    dates = daily["date"].to_list()

    # 多空价差（市场中性）：做多 top / 做空 bottom
    nav = np.cumprod(1.0 + ls)
    nav_norm = nav / nav[0]

    # 纯多头（A 股可直接实现）：做多 top long_pct%
    nav_long = np.cumprod(1.0 + long_arr)
    nav_long_norm = nav_long / nav_long[0]

    # 纯空头（理论，融券门槛高）：做空 bottom long_pct%
    nav_short = np.cumprod(1.0 - short_arr)
    nav_short_norm = nav_short / nav_short[0]

    # Alpha / Beta (CAPM: ls = alpha + beta * mkt + eps)
    mkt_var = float(np.var(mkt, ddof=1))
    beta = float(np.cov(ls, mkt, ddof=1)[0, 1] / mkt_var) if mkt_var > 1e-12 else 0.0
    alpha_annual = float((np.mean(ls) - beta * np.mean(mkt)) * 252.0)

    ls_std = float(np.std(ls, ddof=1))
    sharpe = float(np.mean(ls) / ls_std * np.sqrt(252.0)) if ls_std > 1e-12 else 0.0
    annual_return = float(np.mean(ls) * 252.0)

    peak = np.maximum.accumulate(nav)
    max_dd = float(np.min((nav - peak) / peak))

    metrics = {
        "alpha_annual": round(alpha_annual, 4),
        "beta": round(beta, 4),
        "sharpe": round(sharpe, 4),
        "annual_return": round(annual_return, 4),
        "total_return": round(float(nav[-1] - 1.0), 4),
        "max_drawdown": round(max_dd, 4),
        "days": int(daily.height),
    }

    # 单腿（多头 / 空头）绩效：相对全市场等权基准的 alpha/beta + 绝对收益指标
    def _leg_metrics(leg_nav: np.ndarray, leg_ret: np.ndarray) -> dict:
        leg_std = float(np.std(leg_ret, ddof=1))
        leg_sharpe = float(np.mean(leg_ret) / leg_std * np.sqrt(252.0)) if leg_std > 1e-12 else 0.0
        leg_beta = float(np.cov(leg_ret, mkt, ddof=1)[0, 1] / mkt_var) if mkt_var > 1e-12 else 0.0
        leg_alpha = float((np.mean(leg_ret) - leg_beta * np.mean(mkt)) * 252.0)
        leg_peak = np.maximum.accumulate(leg_nav)
        leg_mdd = float(np.min((leg_nav - leg_peak) / leg_peak))
        return {
            "annual_return": round(float(np.mean(leg_ret) * 252.0), 4),
            "total_return": round(float(leg_nav[-1] - 1.0), 4),
            "max_drawdown": round(leg_mdd, 4),
            "sharpe": round(leg_sharpe, 4),
            "alpha_annual": round(leg_alpha, 4),
            "beta": round(leg_beta, 4),
        }

    long_metrics = _leg_metrics(nav_long, long_arr)
    short_metrics = _leg_metrics(nav_short, -short_arr)

    nav_series = [{"date": str(d), "value": round(float(v), 4)} for d, v in zip(dates, nav_norm)]
    long_nav_series = [{"date": str(d), "value": round(float(v), 4)} for d, v in zip(dates, nav_long_norm)]
    short_nav_series = [{"date": str(d), "value": round(float(v), 4)} for d, v in zip(dates, nav_short_norm)]
    bench = np.cumprod(1.0 + mkt)
    bench_norm = bench / bench[0]
    benchmark = [{"date": str(d), "value": round(float(v), 4)} for d, v in zip(dates, bench_norm)]

    return {
        "nav": nav_series,
        "benchmark": benchmark,
        "metrics": metrics,
        "long": {"nav": long_nav_series, "metrics": long_metrics},
        "short": {"nav": short_nav_series, "metrics": short_metrics},
        "weights": weights,
        "preset": preset or DEFAULT_PRESET,
    }


def _build_daily_ic(request: Request, days: int, preset: str | None) -> tuple[pl.DataFrame, list[str], dict[str, float]]:
    """构建逐日截面 IC 面板：返回 (ic, styles, weights)。

    ic 列为 date + 各风格因子当日截面 Pearson IC。可回测风格 = 8 基础风格 + 事件 + 筹码
    (事件/筹码因子已改 timeseries 落盘, 可回测)。其余快照风格 (舆情/预期/资金/红利)
    无历史序列, by_date 下恒 0 → 不在 styles 内。
    """
    from app.api.backtest import _get_engine
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)

    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)

    # 可回测风格: 8 基础 + 事件 + 筹码 (两者已改 timeseries 落盘, 可回测)
    styles = [s for s, _ in STYLE_FACTORS] + [EVENT_STYLE, CHIP_STYLE]
    if panel.is_empty() or "close" not in panel.columns:
        return pl.DataFrame(), styles, _resolve_weights(preset)

    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )
    # by_date=True 会产出各风格 _score_{style}; 事件/筹码因子历史已落盘 → 参与回测
    panel = _join_event_series(_get_engine(request), panel)
    panel = _join_chip_series(_get_engine(request), panel)
    panel = _compute_scores(panel, _resolve_weights(preset), by_date=True)

    # 保留 _score_{style} 与 next_ret，按日期算截面 Pearson IC
    keep = ["symbol", "date", "next_ret", *[f"_score_{s}" for s in styles]]
    panel = panel.select(keep).filter(pl.col("next_ret").is_not_null())

    def _ic_expr(score_col: str) -> pl.Expr:
        dx = pl.col(score_col) - pl.col(score_col).mean()
        dy = pl.col("next_ret") - pl.col("next_ret").mean()
        cov = (dx * dy).mean()
        vx = (dx * dx).mean()
        vy = (dy * dy).mean()
        return cov / (vx.sqrt() * vy.sqrt())

    ic = panel.group_by("date").agg(
        [_ic_expr(f"_score_{s}").alias(s) for s in styles]
    ).sort("date").drop_nulls(subset=styles)

    return ic, styles, _resolve_weights(preset)


@router.get("/ic")
@singleflight("ic")
def factor_ic(
    request: Request,
    days: int = Query(default=120, ge=30, le=500, description="回看交易日数"),
    preset: str | None = Query(default=None, description="权重方案（见 /presets，仅用于确定舆情基准权重）"),
):
    """因子 IC/IR 诊断：各风格因子得分与下期收益的截面相关性，用于数据驱动校准权重。

    每日截面算 Pearson IC = corr(_score_style, next_ret)，跨日汇总：
      ic_mean = IC 均值（因子收益期望方向与强度）
      ic_std  = IC 标准差
      ic_ir   = ic_mean / ic_std（信息比率，衡量因子稳定性）
      ic_pos  = IC > 0 的交易日占比
    事件因子 (龙虎榜机构净买入) 与筹码因子 (股东户数季频) 已落盘历史序列, 纳入 IC 回测;
    其余快照因子 (舆情/预期/资金/红利) 无历史序列, by_date 下恒 0 → 无法回测, IC 记为 null、权重保持预设值。
    """
    import numpy as np

    ic, styles, _ = _build_daily_ic(request, days, preset)
    empty = {"days": 0, "factors": [], "suggested_weights": {}, "preset": preset or DEFAULT_PRESET}
    if ic.is_empty() or ic.height < 20:
        return empty

    factors: list[dict] = []
    ic_ir_map: dict[str, float] = {}
    for s in styles:
        series = ic[s].to_numpy()
        series = series[np.isfinite(series)]  # 剔除 nan/inf (常数得分/零方差日会得 0/0)
        if series.size < 20:
            factors.append({"style": s, "ic_mean": None, "ic_std": None, "ic_ir": None, "ic_pos": None, "obs": int(series.size)})
            ic_ir_map[s] = 0.0
            continue
        ic_mean = float(np.mean(series))
        ic_std = float(np.std(series, ddof=1))
        ic_ir = float(ic_mean / ic_std) if ic_std > 1e-12 else 0.0
        ic_pos = float((series > 0).mean())
        factors.append({
            "style": s,
            "ic_mean": round(ic_mean, 6),
            "ic_std": round(ic_std, 6),
            "ic_ir": round(ic_ir, 6),
            "ic_pos": round(ic_pos, 4),
            "obs": int(series.size),
        })
        ic_ir_map[s] = ic_ir

    # 建议权重：可回测风格 (8 基础 + 事件 + 筹码) 按 max(ic_ir, 0) 占比分配
    # (占 1 - 其余快照风格权重合计)；其余快照风格 (舆情/预期/资金/红利,
    # 无历史序列, 不可回测) 保持预设值。
    preset_w = _resolve_weights(preset)
    snapshot_no_series = [s for s, _ in SNAPSHOT_STYLES if s not in (EVENT_STYLE, CHIP_STYLE)]
    snap_total = sum(preset_w.get(s, 0.0) for s in snapshot_no_series)
    pos = {s: max(ic_ir_map.get(s, 0.0), 0.0) for s in styles}
    total = sum(pos.values())
    if total <= 1e-12:
        # 全为负/无有效 IC → 可回测风格等权兜底
        suggested = {s: round((1.0 - snap_total) / len(styles), 6) for s in styles}
    else:
        suggested = {s: round((1.0 - snap_total) * pos[s] / total, 6) for s in styles}
    for s in snapshot_no_series:
        suggested[s] = round(preset_w.get(s, 0.0), 6)

    return {
        "days": int(ic.height),
        "factors": factors,
        "suggested_weights": suggested,
        "preset": preset or DEFAULT_PRESET,
        "note": "事件(龙虎榜机构净买入)、筹码(股东户数季频)已落盘为历史序列, 纳入 IC 回测与建议权重; 其余快照因子(舆情/预期/资金/红利)无历史序列, 权重保持预设值。",
    }


@router.get("/ic/factors")
@singleflight("ic/factors")
def factor_ic_factors(
    request: Request,
    days: int = Query(default=250, ge=30, le=500, description="回看交易日数"),
):
    """子因子级 IC 诊断：对每个子因子单独算逐日截面 Pearson IC。

    与 /ic 风格级不同：这里深入到风格内部，逐个因子算 ic_mean/ic_ir/ic_pos，
    用于甄别「风格内被噪声子因子稀释的真信号」与「纯噪声子因子」。反向因子
    (REVERSE_FACTORS / 快照 rev=True) 已取负号后再算。快照因子仅事件/筹码
    (已落盘历史序列) 可回测。
    """
    import numpy as np
    from app.api.backtest import _get_engine
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)
    if panel.is_empty() or "close" not in panel.columns:
        return {"days": 0, "factors": []}

    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )
    engine = _get_engine(request)
    panel = _join_event_series(engine, panel)
    panel = _join_chip_series(engine, panel)

    # 反向因子全集: 基础 REVERSE_FACTORS + 快照(事件/筹码)中 rev=True 的因子
    reverse_set = set(REVERSE_FACTORS)
    for style, factors in SNAPSHOT_STYLES:
        if style in SERIES_SNAPSHOT_STYLES:
            for f, rev in factors:
                if rev:
                    reverse_set.add(f)

    # 子因子清单: 8 基础风格内部因子 + 事件/筹码子因子
    items: list[tuple[str, str]] = []
    for style, factors in STYLE_FACTORS:
        for f in factors:
            items.append((style, f))
    for style, factors in SNAPSHOT_STYLES:
        if style in SERIES_SNAPSHOT_STYLES:
            for f, _ in factors:
                items.append((style, f))

    def _ic_expr(col: str) -> pl.Expr:
        dx = pl.col(col) - pl.col(col).mean()
        dy = pl.col("next_ret") - pl.col("next_ret").mean()
        cov = (dx * dy).mean()
        vx = (dx * dx).mean()
        vy = (dy * dy).mean()
        return cov / (vx.sqrt() * vy.sqrt())

    from app.strategy.stat_tests import benjamini_hochberg, holm_correction, ic_t_test

    out: list[dict] = []
    p_list: list[float | None] = []
    for style, f in items:
        if f not in panel.columns:
            continue
        z = f"_zf_{f}"
        base = (
            (pl.col(f) - pl.col(f).mean().over("date"))
            / pl.col(f).std().over("date")
        ).fill_nan(0.0)
        if f in reverse_set:
            base = -base
        tmp = panel.with_columns(base.alias(z))
        ic = (
            tmp.filter(pl.col("next_ret").is_not_null())
            .group_by("date")
            .agg(_ic_expr(z).alias("ic"))
            .sort("date")
            .drop_nulls(subset=["ic"])
        )
        series = ic["ic"].to_numpy()
        series = series[np.isfinite(series)]
        rec: dict = {"style": style, "factor": f, "obs": int(series.size)}
        if series.size < 20:
            rec.update({"ic_mean": None, "ic_std": None, "ic_ir": None, "ic_pos": None,
                        "t_stat": None, "p_value": None, "p_holm": None, "p_bh": None,
                        "significant": None})
            p_list.append(None)
        else:
            m = float(np.mean(series))
            s = float(np.std(series, ddof=1))
            ir = m / s if s > 1e-12 else 0.0
            tt = ic_t_test(series)
            rec.update({
                "ic_mean": round(m, 6),
                "ic_std": round(s, 6),
                "ic_ir": round(ir, 6),
                "ic_pos": round(float((series > 0).mean()), 4),
                "t_stat": round(tt["t_stat"], 4) if tt["t_stat"] is not None else None,
                "p_value": round(tt["p_value"], 6) if tt["p_value"] is not None else None,
            })
            p_list.append(tt["p_value"])
        out.append(rec)

    # 多重检验校正（Holm / BH），只对有 p 值的因子
    valid_idx = [i for i, p in enumerate(p_list) if p is not None]
    if valid_idx:
        p_arr = np.array([p_list[i] for i in valid_idx], dtype=np.float64)
        holm = holm_correction(p_arr)
        bh = benjamini_hochberg(p_arr)
        for k, idx in enumerate(valid_idx):
            out[idx]["p_holm"] = round(float(holm[k]), 6)
            out[idx]["p_bh"] = round(float(bh[k]), 6)
            out[idx]["significant"] = bool(holm[k] < 0.05)

    n_days = int(panel.select("date").unique().height)
    return {
        "days": n_days,
        "factors": out,
        "note": "子因子级 IC 诊断：反向因子已取负号。t=IR·√n 正态近似双边 p 值；p_holm=Holm-Bonferroni(FWER)、p_bh=Benjamini-Hochberg(FDR) 多重检验校正；significant=Holm 校正后 p<0.05（防因子挖掘过拟合）。",
    }


@router.get("/factor-quality")
@singleflight("factor-quality")
def factor_quality(
    request: Request,
    days: int = Query(default=250, ge=30, le=750, description="回看交易日数"),
):
    """因子池低相关性诊断：因子截面暴露相关矩阵 + VIF 共线性检测。

    多因子模型有效性的前提是因子间**低相关**——冗余因子不贡献增量 alpha，反而放大
    估计误差与过拟合风险。本端点对可回测因子（5 基础风格 7 因子 + 事件 + 筹码）
    做截面 z-score 后 pooled，输出：
      correlation: 因子两两相关矩阵（|corr|>0.7 判高相关）
      vif: 方差膨胀因子（>10 严重共线、>5 中等共线）
      redundant_factors: 冗余/共线因子清单（供正交化或剔除）
    反向因子已取负号后再算。
    """
    import numpy as np

    from app.backtest.factor import FactorBacktestService, FactorBatchConfig
    from app.strategy.factor_quality import factor_quality_report

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)
    empty = {"days": 0, "n_samples": 0, "factors": [], "correlation": [],
             "high_corr_pairs": [], "vif": [], "redundant_factors": [],
             "conclusion": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    engine = _get_engine(request)
    panel = _join_event_series(engine, panel)
    panel = _join_chip_series(engine, panel)

    # 可回测因子清单（5 基础风格 + 事件 + 筹码）
    factor_items: list[tuple[str, str]] = []
    for style, factors in STYLE_FACTORS:
        for f in factors:
            factor_items.append((style, f))
    for style, factors in SNAPSHOT_STYLES:
        if style in SERIES_SNAPSHOT_STYLES:
            for f, _ in factors:
                factor_items.append((style, f))

    reverse_set = set(REVERSE_FACTORS)
    for style, factors in SNAPSHOT_STYLES:
        if style in SERIES_SNAPSHOT_STYLES:
            for f, rev in factors:
                if rev:
                    reverse_set.add(f)

    # 截面 z-score（反向取负号），pooled 成 (M, F) 矩阵
    valid_items = [(style, f) for style, f in factor_items if f in panel.columns]
    z_cols: list[str] = []
    for style, f in valid_items:
        z = f"_zq_{f}"
        base = (
            (pl.col(f) - pl.col(f).mean().over("date")) / pl.col(f).std().over("date")
        ).fill_nan(0.0).fill_null(0.0)
        if f in reverse_set:
            base = -base
        panel = panel.with_columns(base.clip(-3.0, 3.0).alias(z))
        z_cols.append(z)

    if len(z_cols) < 2:
        return {**empty, "conclusion": "可回测因子不足 2 个，无法做相关性诊断"}

    mat = panel.select(z_cols).to_numpy()
    fnames = [f for _, f in valid_items]
    rep = factor_quality_report(mat, fnames)

    n_days = int(panel.select("date").unique().height)
    return {
        "days": n_days,
        "n_samples": rep["n_samples"],
        "factors": [{"style": s, "factor": f} for s, f in valid_items],
        "correlation": rep["correlation"],
        "high_corr_pairs": rep["high_corr_pairs"],
        "vif": rep["vif"],
        "redundant_factors": rep["redundant_factors"],
        "conclusion": rep["conclusion"],
        "note": "低相关性诊断：截面 z-score pooled 后算因子相关矩阵（|corr|>0.7 高相关）+ VIF（>10 严重共线/>5 中等共线）。反向因子已取负号。",
    }


@router.get("/factor-neutralize")
@singleflight("factor-neutralize")
def factor_neutralize(
    request: Request,
    days: int = Query(default=250, ge=30, le=750, description="回看交易日数"),
):
    """因子正交化 + β 中性化诊断：验证「低相关性」与「不过度依赖 β 但不脱离市场」。

    1. 正交化：对截面 z-score 后的因子暴露做 Löwdin 对称正交化，对比前后
       off-diagonal 平均 |相关|（越低越独立）。
    2. β 暴露：每个因子 IC 序列对市场收益回归的斜率 β，正=顺β(涨市更强)、
       负=逆β(跌市更强/与 β 相对向)。
    3. β 中性化：IC 序列对市场回归取残差后 β 应≈0，验证剥离系统性暴露。
    反向因子已取负号。β 由 IC 序列(因子方向性代理)对市场收益回归估计。
    """
    import numpy as np

    from app.backtest.factor import FactorBacktestService, FactorBatchConfig
    from app.strategy.factor_neutralize import (
        factor_beta_exposure,
        neutralize_returns,
        symmetric_orthogonalize,
    )
    from app.strategy.factor_quality import factor_correlation_matrix

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)
    empty = {"days": 0, "factors": [], "beta_exposure": [],
             "orthogonalization": {}, "conclusion": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    engine = _get_engine(request)
    panel = _join_event_series(engine, panel)
    panel = _join_chip_series(engine, panel)
    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )

    # 可回测因子清单 + 反向集合
    factor_items: list[tuple[str, str]] = []
    for style, factors in STYLE_FACTORS:
        for f in factors:
            factor_items.append((style, f))
    for style, factors in SNAPSHOT_STYLES:
        if style in SERIES_SNAPSHOT_STYLES:
            for f, _ in factors:
                factor_items.append((style, f))
    reverse_set = set(REVERSE_FACTORS)
    for style, factors in SNAPSHOT_STYLES:
        if style in SERIES_SNAPSHOT_STYLES:
            for f, rev in factors:
                if rev:
                    reverse_set.add(f)
    valid_items = [(s, f) for s, f in factor_items if f in panel.columns]

    # 市场收益（按 date 等权 next_ret）
    mkt = (
        panel.filter(pl.col("next_ret").is_not_null())
        .group_by("date").agg(pl.col("next_ret").mean().alias("mkt_ret"))
        .sort("date")
    )

    def _ic_col(f: str) -> str:
        return f"_zn_{f}"

    # 逐日 IC 序列（每因子一列），对齐到市场收益
    ic_frames: dict[str, pl.DataFrame] = {}
    for style, f in valid_items:
        z = _ic_col(f)
        base = (
            (pl.col(f) - pl.col(f).mean().over("date")) / pl.col(f).std().over("date")
        ).fill_nan(0.0).fill_null(0.0)
        if f in reverse_set:
            base = -base
        tmp = panel.with_columns(base.alias(z))
        dx = pl.col(z) - pl.col(z).mean()
        dy = pl.col("next_ret") - pl.col("next_ret").mean()
        ic = (
            tmp.filter(pl.col("next_ret").is_not_null())
            .group_by("date")
            .agg(((dx * dy).mean() / ((dx * dx).mean().sqrt() * (dy * dy).mean().sqrt())).alias("ic"))
            .sort("date")
            .with_columns(pl.col("ic").fill_nan(0.0))
            .drop_nulls(subset=["ic"])
            .rename({"ic": f})
        )
        ic_frames[f] = ic

    ic_df = ic_frames[valid_items[0][1]]
    for style, f in valid_items[1:]:
        ic_df = ic_df.join(ic_frames[f], on="date", how="inner")
    ic_df = ic_df.join(mkt, on="date", how="inner")

    ic_cols = [f for _, f in valid_items]
    ic_mat = ic_df.select(ic_cols).to_numpy()
    mkt_ret = ic_df["mkt_ret"].to_numpy()
    # 防御：剔除任何含 NaN/Inf 的交易日（常数因子得分导致的 0/0 IC 已填 0）
    mask = np.isfinite(ic_mat).all(axis=1) & np.isfinite(mkt_ret)
    ic_mat = ic_mat[mask]
    mkt_ret = mkt_ret[mask]

    # β 暴露 + 中性化后 β（应≈0）
    beta = factor_beta_exposure(ic_mat, mkt_ret)
    resid, _ = neutralize_returns(ic_mat, mkt_ret)
    beta_after = factor_beta_exposure(resid, mkt_ret)

    # 正交化前后相关性（因子暴露层面）
    z_cols: list[str] = []
    for style, f in valid_items:
        z = f"_zo_{f}"
        base = (
            (pl.col(f) - pl.col(f).mean().over("date")) / pl.col(f).std().over("date")
        ).fill_nan(0.0).fill_null(0.0)
        if f in reverse_set:
            base = -base
        panel = panel.with_columns(base.alias(z))
        z_cols.append(z)
    X = panel.select(z_cols).to_numpy()
    corr_before = factor_correlation_matrix(X)
    corr_after = factor_correlation_matrix(symmetric_orthogonalize(X))

    def _offdiag_mean(c: np.ndarray) -> float:
        F = c.shape[0]
        off = c[~np.eye(F, dtype=bool)]
        off = off[np.isfinite(off)]
        return float(np.mean(np.abs(off))) if off.size else 0.0

    beta_rows: list[dict] = []
    n_counter = 0
    for i, (style, f) in enumerate(valid_items):
        b = float(beta[i])
        if b < -0.05:
            verdict = "逆β"
            n_counter += 1
        elif b > 0.05:
            verdict = "顺β"
        else:
            verdict = "β中性"
        beta_rows.append({"style": style, "factor": f, "beta": round(b, 4), "verdict": verdict})

    before = _offdiag_mean(corr_before)
    after = _offdiag_mean(corr_after)
    conclusion = (
        f"正交化使因子间平均|相关|从 {before:.4f} 降至 {after:.4f}；"
        f"{n_counter} 个因子呈逆β（与β相对向），β 中性化后残差对市场 β≈0，"
        f"证明可剥离系统性暴露、保留特质 alpha。"
    )

    return {
        "days": int(ic_df.height),
        "factors": [{"style": s, "factor": f} for s, f in valid_items],
        "beta_exposure": beta_rows,
        "beta_neutralized_check": {
            "max_abs_beta_after": round(float(np.max(np.abs(beta_after))), 6),
        },
        "orthogonalization": {
            "offdiag_corr_before": round(before, 4),
            "offdiag_corr_after": round(after, 4),
        },
        "conclusion": conclusion,
        "note": "β=因子IC序列对市场收益回归斜率(正=顺β/负=逆β)。中性化=IC对市场回归取残差。正交化=Löwdin对称正交化(协方差开方逆)。反向因子已取负号。",
    }


@router.get("/low-beta-pool")
@singleflight("low-beta-pool")
def factor_low_beta_pool(
    request: Request,
    days: int = Query(default=120, ge=60, le=250, description="β 回归回看交易日数"),
    top_k: int = Query(default=30, ge=10, le=100, description="低β候选池大小"),
    max_beta: float = Query(default=0.3, ge=-1.0, le=1.0, description="β 上限（选 β 低于该值的标的）"),
):
    """与β相对向的低β因子股票池：计算个股对市场的 β，选出低β/负β标的。

    多因子模型要求「不过度依赖β但不脱离市场相关性」：低β股票池是与市场相对向的
    防御腿，配合 IC/IM 股指期货对冲可构成市场中性组合（低β多头 + 指数空头）。
    个股 β = Cov(r_i, r_m)/Var(r_m)，市场收益 = 全市场等权日收益。
    """
    import numpy as np

    from app.backtest.factor import FactorBacktestService, FactorBatchConfig

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)
    empty = {"days": 0, "market": {}, "candidates": [], "beta_distribution": {},
             "conclusion": "当前无可用数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    # 过滤北交所/ST/退市
    name_map = _load_name_map(_get_engine(request))
    if not name_map.is_empty():
        panel = panel.join(name_map, on="symbol", how="left")
        panel = panel.filter(
            (~pl.col("_is_bj").fill_null(False))
            & (~pl.col("_is_st").fill_null(False))
            & (~pl.col("_is_delisted").fill_null(False))
        )

    # 只保留最后 days 个交易日
    last_dates = sorted(panel["date"].unique().to_list())[-days:]
    panel = panel.filter(pl.col("date").is_in(last_dates))

    # 个股日收益 + 市场等权日收益
    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("ret")
    )
    mkt = panel.filter(pl.col("ret").is_not_null()).group_by("date").agg(
        pl.col("ret").mean().alias("mkt_ret")
    )
    panel = panel.join(mkt, on="date", how="left")

    # 个股 β = cov(ret, mkt_ret) / var(mkt_ret)（每只股票用自己的观测窗口）
    stats = (
        panel.filter(pl.col("ret").is_not_null() & pl.col("mkt_ret").is_not_null())
        .group_by("symbol")
        .agg([
            ((pl.col("ret") - pl.col("ret").mean()) * (pl.col("mkt_ret") - pl.col("mkt_ret").mean())).sum().alias("cov_num"),
            ((pl.col("mkt_ret") - pl.col("mkt_ret").mean()) ** 2).sum().alias("var_den"),
            pl.col("ret").count().alias("obs"),
        ])
        .filter(pl.col("obs") >= 40)
        .with_columns((pl.col("cov_num") / pl.col("var_den")).alias("beta"))
        .filter(pl.col("beta").is_finite())
    )

    if stats.is_empty():
        return {**empty, "conclusion": "β 回归样本不足"}

    # 附加名称与行业
    if not name_map.is_empty():
        stats = stats.join(name_map.select(["symbol", "name"]), on="symbol", how="left")
    industry = _load_industry_map(_get_engine(request))
    if not industry.is_empty():
        stats = stats.join(industry, on="symbol", how="left")

    # β 截面分布
    betas = stats["beta"].to_numpy()
    beta_dist = {f"q{int(q * 100)}": round(float(np.quantile(betas, q)), 4)
                 for q in (0.05, 0.25, 0.5, 0.75, 0.95)}

    # 低β候选（β < max_beta），按 β 升序
    low = stats.filter(pl.col("beta") < max_beta).sort("beta")
    candidates: list[dict] = []
    for row in low.head(top_k).iter_rows(named=True):
        candidates.append({
            "symbol": row["symbol"],
            "name": row.get("name") or row["symbol"],
            "industry": row.get("industry"),
            "beta": round(float(row["beta"]), 4),
            "obs": int(row["obs"]),
        })

    n_total = int(stats.height)
    n_low = int(low.height)
    conclusion = (
        f"全市场 {n_total} 只个股完成 β 估计（中位 β={beta_dist['q50']}），"
        f"β<{max_beta} 的低β/负β标的 {n_low} 只，输出前 {len(candidates)} 只与β相对向的候选，"
        f"可配合 IC/IM 对冲构成市场中性组合。"
    )

    return {
        "days": int(panel.select("date").unique().height),
        "market": {"proxy": "全市场等权日收益", "median_beta": beta_dist["q50"]},
        "candidates": candidates,
        "beta_distribution": beta_dist,
        "conclusion": conclusion,
        "note": "个股β=Cov(r_i,r_m)/Var(r_m)，市场收益=全市场等权。低β池是与β相对向的防御腿，配合股指期货对冲形成市场中性。",
    }


@router.get("/backtest-robustness")
@singleflight("backtest-robustness")
def factor_backtest_robustness(
    request: Request,
    days: int = Query(default=250, ge=120, le=750, description="回看交易日数"),
    top_k: int = Query(default=30, ge=10, le=100, description="候选池大小"),
    preset: str | None = Query(default=None, description="权重方案"),
    n_trials: int = Query(default=50, ge=1, le=1000, description="曾尝试的策略/参数组合数(DSR选择偏差惩罚)"),
):
    """回测稳健性检验：组合回放 Sharpe + PSR + Deflated Sharpe + bootstrap + 参数敏感性。

    防过拟合三件套：
    1. PSR: 观测 Sharpe 超越 0 的概率（含偏度/峰度修正）。
    2. DSR: 考虑试了 n_trials 次的期望最大 Sharpe 后仍超越的概率（选择偏差惩罚）。
    3. 参数敏感性: 不同调仓周期(5/10/21/42日)的 Sharpe 稳定性（极差越小越稳健）。
    """
    import numpy as np

    from app.strategy import factor_live
    from app.strategy.backtest_robustness import robustness_report, sharpe_ratio

    panel = _load_live_panel(request, days, preset)
    empty = {"days": 0, "robustness": {}, "sensitivity": [], "conclusion": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    def _replay_rets(rb: int) -> np.ndarray:
        r = factor_live.replay_long(
            panel, top_n=top_k, rebalance_days=rb, holding_days=0, initial_cash=1_000_000.0,
        )
        nav = r.get("nav") or []
        if len(nav) < 2:
            return np.array([], dtype=np.float64)
        v = np.array([x["value"] for x in nav], dtype=np.float64)
        return np.diff(v) / v[:-1]

    # 默认月频换仓回放 → 稳健性报告
    rets = _replay_rets(21)
    if rets.size < 30:
        return {**empty, "conclusion": "回放样本不足"}

    rep = robustness_report(rets, n_trials=n_trials)

    # 参数敏感性：不同调仓周期
    sensitivity: list[dict] = []
    for rb in (5, 10, 21, 42):
        rr = _replay_rets(rb)
        if rr.size < 30:
            continue
        sr = sharpe_ratio(rr)
        annual = float(np.prod(1.0 + rr)) - 1.0
        sensitivity.append({
            "rebalance_days": rb,
            "sharpe": round(sr, 4),
            "annual_return": round(annual, 4),
            "n_days": int(rr.size),
        })

    sh_list = [s["sharpe"] for s in sensitivity]
    sharpe_spread = round(max(sh_list) - min(sh_list), 4) if sh_list else None
    conclusion = (
        f"月频换仓 Sharpe={rep['sharpe']}，PSR={rep['psr_vs_zero']}，"
        f"DSR={rep['dsr']['deflated_sr']}（{rep['verdict']}）；"
        f"调仓周期敏感性 Sharpe 极差={sharpe_spread}，极差越小参数越稳健。"
    )

    return {
        "days": int(rets.size),
        "robustness": rep,
        "sensitivity": sensitivity,
        "conclusion": conclusion,
        "note": "PSR=P(真实Sharpe>0)，DSR=P(真实Sharpe>E[最大Sharpe of n_trials次试验])。DSR≥0.95稳健、0.5~0.95一般、<0.5过拟合风险高。",
    }


@router.get("/ic/rolling")
@singleflight("ic/rolling")
def factor_ic_rolling(
    request: Request,
    days: int = Query(default=250, ge=60, le=750, description="回看交易日数（需足够长以覆盖多段）"),
    freq: str = Query(default="month", pattern="^(month|quarter)$", description="切片粒度：month 按自然月 / quarter 按自然季度"),
    preset: str | None = Query(default=None, description="权重方案（用于评分与舆情基准权重）"),
):
    """滚动 IC 稳定性分析：把逐日截面 IC 按自然月/季度切片，输出每个因子逐段 IC 均值与命中率。

    单窗口全期 IC/IR 易被某一段行情主导而失真；分段看每个因子是否「每段同向」，
    才能区分真信号与靠少数窗口撑起来的噪声。重点验证交易活跃度等被数据校准高配的因子。

    判定口径:
      pos_ratio = ic_mean > 0 的段占比（方向一致性）
      hit_ratio = 段内命中率 ic_pos > 0.5 的段占比
      pos_ratio>=0.75 且 hit_ratio>=0.6 → 稳定正信号；<=0.25 → 稳定负信号；其余弱信号/噪声。
    """
    import numpy as np

    ic, styles, _ = _build_daily_ic(request, days, preset)
    if ic.is_empty() or ic.height < 20:
        return {"days": 0, "freq": freq, "periods": [], "summary": [], "preset": preset or DEFAULT_PRESET}

    if freq == "quarter":
        q = (pl.col("date").dt.month().cast(pl.Int64) - 1) // 3 + 1
        period_expr = pl.col("date").dt.strftime("%Y") + pl.lit("-Q") + q.cast(pl.Utf8)
    else:
        period_expr = pl.col("date").dt.strftime("%Y-%m")

    ic = ic.with_columns(period_expr.alias("_period"))

    periods: list[dict] = []
    summary: list[dict] = []
    for s in styles:
        sub = ic.select(["date", "_period", s]).filter(
            pl.col(s).is_not_null() & pl.col(s).is_finite()
        )
        agg = sub.group_by("_period").agg(
            [
                pl.col(s).mean().alias("ic_mean"),
                (pl.col(s) > 0).mean().alias("ic_pos"),
                pl.col(s).count().alias("obs"),
            ]
        ).sort("_period")

        for row in agg.iter_rows(named=True):
            if int(row["obs"]) < 3:  # 样本过少的段不可靠，跳过
                continue
            periods.append({
                "period": row["_period"],
                "style": s,
                "ic_mean": round(float(row["ic_mean"]), 6),
                "ic_pos": round(float(row["ic_pos"]), 4),
                "obs": int(row["obs"]),
            })

        valid = agg.filter(pl.col("obs") >= 3)
        means = valid.select(pl.col("ic_mean")).to_series().to_numpy()
        hits = valid.select(pl.col("ic_pos")).to_series().to_numpy()
        if means.size == 0:
            summary.append({"style": s, "periods": 0, "pos_periods": 0, "pos_ratio": None,
                            "hit_periods": 0, "hit_ratio": None, "verdict": "无有效段"})
            continue
        n = int(means.size)
        pos_periods = int((means > 0).sum())
        hit_periods = int((hits > 0.5).sum())
        pos_ratio = pos_periods / n
        hit_ratio = hit_periods / n
        if pos_ratio >= 0.75 and hit_ratio >= 0.6:
            verdict = "稳定正信号"
        elif pos_ratio <= 0.25:
            verdict = "稳定负信号"
        elif pos_ratio >= 0.6 and hit_ratio >= 0.5:
            verdict = "弱正信号"
        elif pos_ratio <= 0.4:
            verdict = "弱负信号"
        else:
            verdict = "不稳定/噪声"
        summary.append({
            "style": s,
            "periods": n,
            "pos_periods": pos_periods,
            "pos_ratio": round(pos_ratio, 4),
            "hit_periods": hit_periods,
            "hit_ratio": round(hit_ratio, 4),
            "verdict": verdict,
        })

    return {
        "days": int(ic.height),
        "freq": freq,
        "periods": periods,
        "summary": summary,
        "preset": preset or DEFAULT_PRESET,
        "note": "pos_ratio=方向一致性(ic_mean>0段占比)、hit_ratio=命中稳定性(段内ic_pos>0.5段占比)，两者都高才视为稳定信号；事件(龙虎榜机构净买入)、筹码(股东户数季频)已落盘历史序列、纳入本表，其余快照因子(舆情/预期/资金/红利)无历史序列、不在本表内。",
    }


# ── 实盘拟合: 历史回放 (纯多头 top N, 真实口径) ────────────────────────────
from pydantic import BaseModel, Field  # noqa: E402


class LiveTimelineModel(BaseModel):
    label: str | None = None           # 时间线名称 (前端展示用)
    rebalance: int = Field(default=5, ge=1, le=60)   # 调仓周期 (交易日)
    holding: int = Field(default=0, ge=0, le=120)    # 持有期 (交易日, 0=换仓制)


class LiveReplayModel(BaseModel):
    preset: str | None = None
    top_n: int = Field(default=10, ge=3, le=50)
    days: int = Field(default=250, ge=60, le=750)
    initial_cash: float = Field(default=1_000_000.0, ge=5_000.0)
    weighting: str = "equal"           # 预留: equal 等权 (v1 仅等权)
    timelines: list[LiveTimelineModel] | None = None


def _load_live_panel(request: Request, days: int, preset: str | None) -> pl.DataFrame:
    """加载历史因子面板并算 composite_score (按 date 截面), 过滤北交所/ST。

    与 /performance 同源: 加载 → beta → z-score/加权 → 保留 open/close 供回放成交。
    """
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)  # warmup 余量, 末尾只取 days 个交易日

    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, names, warmup_bars=60)
    if panel.is_empty() or "close" not in panel.columns:
        return panel

    panel = _join_event_series(_get_engine(request), panel)
    panel = _join_chip_series(_get_engine(request), panel)
    panel = _compute_scores(panel, _resolve_weights(preset), by_date=True)

    # 过滤北交所 / ST / 退市 (当前快照口径; 北交所前缀稳定, ST/退市状态变化慢, 回放可接受)
    name_map = _load_name_map(_get_engine(request))
    if not name_map.is_empty():
        panel = panel.join(name_map, on="symbol", how="left")
        panel = panel.filter(
            (~pl.col("_is_bj").fill_null(False))
            & (~pl.col("_is_st").fill_null(False))
            & (~pl.col("_is_delisted").fill_null(False))
        )
    # 只保留最后 days 个交易日 (beta 已算, 前面 warmup 数据可丢弃)
    last_dates = sorted(panel["date"].unique().to_list())[-days:]
    panel = panel.filter(pl.col("date").is_in(last_dates))
    return panel.select(["symbol", "date", "open", "close", "composite_score"])


# 真实股指期货对冲基准: IC=中证500(000905.SH), IM=中证1000(000852.SH), IF=沪深300(000300.SH)。
# 组合为全市场截面选股、无市值约束, 去噪后偏中小盘, 故主用 IC/IM。
INDEX_HEDGE_SPECS: list[tuple[str, str, float]] = [
    ("hedged_ic", "000905.SH", 0.10),   # 中证500 / IC, 年化贴水假设 10%
    ("hedged_im", "000852.SH", 0.12),   # 中证1000 / IM, 年化贴水假设 12%
]


def _load_index_nav_aligned(request: Request, symbol: str, dates: list[str]) -> list[dict]:
    """加载指定指数日线, 严格对齐到 dates 交易日序列, 返回归一净值 [{date, value}]。

    dates 为回放面板的交易日序列 (升序, ISO)。指数日线读 kline_index_daily,
    缺失交易日向前填充 (停牌/缺分区时不产生错位)。首日有效 close 归一为 1.0。
    数据缺失 (指数未同步) 返回 []。
    """
    from datetime import date as _date

    if not dates:
        return []
    repo = request.app.state.repo
    try:
        start = _date.fromisoformat(dates[0])
        end = _date.fromisoformat(dates[-1])
        df = repo.get_index_daily(symbol, start, end, columns=["date", "close"])
    except Exception:  # noqa: BLE001
        return []
    if df.is_empty() or "close" not in df.columns:
        return []
    df = df.sort("date").with_columns(pl.col("date").cast(pl.Utf8).alias("_ds"))
    close_map: dict[str, float] = {}
    for row in df.to_dicts():
        ds = str(row["_ds"])[:10]
        c = row["close"]
        if c is not None and c > 0:
            close_map[ds] = float(c)
    # 前向填充缺失日
    filled: list[float | None] = []
    last: float | None = None
    for ds in dates:
        c = close_map.get(ds)
        if c is None:
            filled.append(last)
        else:
            last = c
            filled.append(c)
    first = next((c for c in filled if c is not None), None)
    if first is None:
        return []
    return [
        {"date": dates[i], "value": round((c if c is not None else first) / first, 6)}
        for i, c in enumerate(filled)
    ]


@router.post("/live/replay")
def factor_live_replay(request: Request, body: LiveReplayModel):
    """历史回放拟合: 纯多头 top N 组合, 真实口径 (佣金/印花税/滑点/T+1 开盘成交/涨跌停过滤)。

    一次加载因子面板, 对 body.timelines 里每组 (调仓周期 × 持有期) 各跑一遍回放,
    返回多时间线净值 + 基准 + 指标对比, 用于判断「哪个调仓/持有节奏在实盘口径下最优」。
    """
    from app.strategy import factor_live

    panel = _load_live_panel(request, body.days, body.preset)
    if panel.is_empty():
        return {"results": [], "preset": body.preset or DEFAULT_PRESET, "note": "当前无可用因子数据"}

    timelines = body.timelines or [
        LiveTimelineModel(label="周频换仓", rebalance=5, holding=0),
        LiveTimelineModel(label="月频换仓", rebalance=21, holding=0),
    ]
    # 股票名称映射 (成交记录展示用)
    name_map = _load_name_map(_get_engine(request))
    sym2name: dict[str, str] = {}
    if not name_map.is_empty():
        sym2name = dict(zip(name_map["symbol"].to_list(), name_map["name"].to_list(), strict=False))

    results = []
    for tl in timelines:
        r = factor_live.replay_long(
            panel,
            top_n=body.top_n,
            rebalance_days=tl.rebalance,
            holding_days=tl.holding,
            initial_cash=body.initial_cash,
        )
        trades = [
            {**t, "name": sym2name.get(t["symbol"], t["symbol"])}
            for t in r["trades"]
        ]
        entry: dict = {
            "label": tl.label or f"调仓{tl.rebalance}日/持有{tl.holding}日",
            "rebalance": tl.rebalance,
            "holding": tl.holding,
            "nav": r["nav"],
            "benchmark": r["benchmark"],
            "metrics": r["metrics"],
            "trade_count": len(trades),
            "trades": trades,
            "hedged": factor_live.hedge_series(r["nav"], r["benchmark"]),
            "short": factor_live.replay_short(
                panel,
                top_n=body.top_n,
                rebalance_days=tl.rebalance,
                holding_days=tl.holding,
                initial_cash=body.initial_cash,
            ),
        }
        # 真实股指期货对冲 (IC/IM): 指数日线已同步则输出, 含贴水成本
        dates = [x["date"] for x in r["nav"]]
        for key, sym, disc in INDEX_HEDGE_SPECS:
            idx_nav = _load_index_nav_aligned(request, sym, dates)
            if idx_nav:
                entry[key] = factor_live.hedge_series(
                    r["nav"], idx_nav, discount_annual=disc,
                    label=f"市场中性({sym[:6]}对冲)",
                )
        results.append(entry)

    return {
        "results": results,
        "preset": body.preset or DEFAULT_PRESET,
        "top_n": body.top_n,
        "initial_cash": body.initial_cash,
        "weights": _resolve_weights(body.preset),
        "note": "纯多头口径: 佣金万2.5/印花税千1(卖)/滑点5bps, T+1开盘成交, 一字涨跌停不可成交; 换仓制(holding=0)每次调仓全换。short=纯空头(做空综合分最低的 bottom N, 融券理论口径, 不模拟融券成交与涨跌停, 不计费用)。hedged=市场中性合成(对冲后日收益=多头−全市场等权), 为 alpha 的 beta 代理口径。hedged_ic/hedged_im=真实股指期货对冲代理(做空中证500/中证1000), 年化贴水分别按10%/12%假设摊销, 实际需查实时基差。",
    }


# ── 实盘拟合: 向前实时模拟盘 (落地虚拟账户, 定期自动调仓) ──────────────────
class LiveStartModel(BaseModel):
    account_id: str | None = None       # 缺省自动生成 fit_<随机>
    name: str | None = None
    preset: str | None = None
    top_n: int = Field(default=10, ge=3, le=50)
    rebalance_days: int = Field(default=5, ge=1, le=60)
    holding_days: int = Field(default=0, ge=0, le=120)
    size_value: float = Field(default=50_000.0, ge=500.0)
    max_switches: int = Field(default=0, ge=0, le=20)  # 单次调仓最多换仓标的数 (0=不限)
    initial_cash: float = Field(default=1_000_000.0, ge=5_000.0)
    order_type: str = "next_open"


def _live_top_cross_section(engine, preset: str | None, top_n: int) -> list[dict]:
    """当日截面综合分排序 → top N 的 [{symbol, name, close}] (供调仓目标)。"""
    cross, _ = _build_cross_section(engine, preset)
    if cross.is_empty():
        return []
    return (
        cross.sort("composite_score", descending=True, nulls_last=True)
        .head(top_n)
        .select(["symbol", "name", "close"])
        .to_dicts()
    )


@router.post("/live/start")
def factor_live_start(request: Request, body: LiveStartModel):
    """启动向前实时模拟盘: 建虚拟账户 + 写因子调仓配置 + 立即执行首次调仓。

    账户走 paper 域 (真实费用/T+1/涨跌停撮合), 此后由每日管道按 rebalance_days
    自动调仓 (见 daily_pipeline Step 2.7.6)。立即返回首次调仓目标与下单结果。
    """
    import uuid
    from app.strategy import factor_live
    from app.strategy import paper

    data_dir = request.app.state.repo.store.data_dir
    account_id = body.account_id or f"fit_{uuid.uuid4().hex[:8]}"
    try:
        account_id = paper.validate_account_id(account_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # 已存在同名账户且已绑因子策略 → 拒绝重复启动 (避免覆盖在跑账户)
    if factor_live.load_live_config(data_dir, account_id) is not None:
        raise HTTPException(status_code=400, detail=f"账户 {account_id} 已绑定因子策略, 请先 stop 或换 account_id")

    acc = paper.get_account(data_dir, account_id)
    if acc is None:
        acc = paper.create_account(
            data_dir, body.initial_cash, account_id=account_id, name=body.name or account_id,
        )
    else:
        raise HTTPException(status_code=400, detail=f"账户 {account_id} 已存在 (请用 /live/start 指定全新 account_id)")

    cfg = factor_live.save_live_config(data_dir, account_id, {
        "enabled": True,
        "preset": body.preset or DEFAULT_PRESET,
        "top_n": body.top_n,
        "rebalance_days": body.rebalance_days,
        "holding_days": body.holding_days,
        "size_value": body.size_value,
        "max_switches": body.max_switches,
        "order_type": body.order_type,
        "created_at": datetime.now().isoformat(),
    })

    # 立即首次调仓
    from app.market_time import cn_now
    target = _live_top_cross_section(_get_engine(request), cfg["preset"], body.top_n)
    result = factor_live.rebalance_account(data_dir, account_id, target, size_value=body.size_value)
    cfg = factor_live.save_live_config(data_dir, account_id, {"last_rebalance_date": cn_now().date().isoformat()})

    return {
        "account": account_id,
        "name": acc.get("name") or account_id,
        "config": cfg,
        "target": result["target"],
        "sells": result["sells"],
        "buys": result["buys"],
        "errors": result["errors"],
    }


@router.get("/live/accounts")
def factor_live_accounts(request: Request):
    """列出全部因子策略拟合账户 (含启用状态与上次调仓日)。"""
    from app.strategy import factor_live
    data_dir = request.app.state.repo.store.data_dir
    return {"accounts": factor_live.list_live_accounts(data_dir)}


@router.post("/live/stop")
def factor_live_stop(request: Request, account: str = Query(...)):
    """停止某账户的因子策略自动调仓 (禁用配置, 不清仓、不删账户)。"""
    from app.strategy import factor_live
    from app.strategy import paper
    data_dir = request.app.state.repo.store.data_dir
    try:
        account = paper.validate_account_id(account)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    cfg = factor_live.load_live_config(data_dir, account)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"账户 {account} 未绑定因子策略")
    cfg["enabled"] = False
    factor_live.save_live_config(data_dir, account, cfg)
    return {"account": account, "enabled": False}


@router.get("/live/plan")
def factor_live_plan(request: Request, account: str = Query(...)):
    """策略驱动调仓计划预览 (dry-run, 不下单)。

    对指定账户按当日截面综合分重算目标组合, 与当前持仓 diff, 输出
    sells/buys/holds + summary (换手金额/数量), 供前端确认后再决定是否执行。
    """
    from app.strategy import factor_live
    from app.strategy import paper

    data_dir = request.app.state.repo.store.data_dir
    try:
        account = paper.validate_account_id(account)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    cfg = factor_live.load_live_config(data_dir, account)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"账户 {account} 未绑定因子策略")

    # 当日目标组合 (与 daily_pipeline 调仓同一截面来源)
    preset = cfg.get("preset") or DEFAULT_PRESET
    top_n = int(cfg.get("top_n", 10))
    target = _live_top_cross_section(_get_engine(request), preset, top_n)

    # 股票名称映射 (补全 target 自带名称之外的持仓标的名称)
    name_map = _load_name_map(_get_engine(request))
    sym2name: dict[str, str] = {}
    if not name_map.is_empty():
        sym2name = dict(zip(name_map["symbol"].to_list(), name_map["name"].to_list(), strict=False))
    for t in target:
        sym2name.setdefault(str(t["symbol"]), str(t.get("name") or t["symbol"]))

    plan = factor_live.compute_rebalance_plan(data_dir, account, target, name_map=sym2name)
    plan["config"] = {
        "preset": preset,
        "top_n": top_n,
        "rebalance_days": cfg.get("rebalance_days"),
        "holding_days": cfg.get("holding_days"),
        "size_value": cfg.get("size_value"),
        "max_switches": cfg.get("max_switches"),
    }
    return plan


@router.get("/live/target")
def factor_live_target(request: Request, account: str = Query(...)):
    """当期目标组合快照 (持久化, 秒回, 供执行镜像盘前读取)。

    与 /live/plan 的差异: /live/plan 实时重算全市场截面因子 (盘中 2min+ 超时,
    盘前不可用); 本端点读 daily_pipeline 调仓时持久化的 live_target.json, 零重算。

    2026-12-17 加: quant-system 以 TSP 为策略大脑、盘前镜像执行 (严格跟随
    rebalance_days 调仓节奏)。quant 盘前 08:30 调本端点拿到「上一交易日收盘
    确定的下一期目标组合」+ is_rebalance_exec_day, 据此决定是否下 QMT 单。
    """
    from app.strategy import factor_live
    from app.strategy import paper

    data_dir = request.app.state.repo.store.data_dir
    try:
        account = paper.validate_account_id(account)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    snap = factor_live.load_live_target(data_dir, account)
    cfg = factor_live.load_live_config(data_dir, account)
    if snap is None:
        # 尚无调仓快照 (账户新建但每日管道未跑过): 返回空目标, 不报 404
        return {
            "account": account,
            "exists": False,
            "target": [],
            "rebalance_date": None,
            "is_rebalance_exec_day": False,
            "config": cfg,
        }

    # 执行日判定: rebalance_date 落在「最近交易日」(昨日收盘后调仓, 今日开盘执行)。
    from app.market_time import cn_now
    from datetime import timedelta as _td
    exec_day = False
    if snap.get("rebalance_date"):
        try:
            from datetime import datetime as _dt
            rd = _dt.fromisoformat(str(snap["rebalance_date"])[:10]).date()
            today = cn_now().date()
            d = today - _td(days=1)
            while d.weekday() >= 5:
                d -= _td(days=1)
            exec_day = (rd == d)
        except (ValueError, TypeError):
            exec_day = False

    return {
        "account": account,
        "exists": True,
        "target": snap.get("target", []),
        "rebalance_date": snap.get("rebalance_date"),
        "generated_at": snap.get("generated_at"),
        "is_rebalance_exec_day": exec_day,
        "config": {
            "preset": snap.get("preset"),
            "top_n": snap.get("top_n"),
            "size_value": snap.get("size_value"),
            "rebalance_days": snap.get("rebalance_days"),
            "order_type": snap.get("order_type"),
        },
    }


# ── 宏观流动性 (东财 datacenter 月频报表, 经本地 aksource /macro) ──────────
# 宏观流动性不是截面因子 (无法给单只股票打 z-score), 而是「市场 beta / 风格切换」
# 的择时参考: M2 同比加速 (放水) 通常利好权益 (风险偏好抬升、估值扩张), M2 收紧
# (枯竭) 压制权益; M1-M2 剪刀差衡量资金活化程度 (剪刀差收窄/转正 = 资金活化、经济活跃)。
# 这里把它作为独立端点暴露给前端做「宏观流动性看板」, 并在回放/绩效结论里作为
# 区间宏观背景引用, 不做进截面因子权重。
_MACRO_TTL_S = 3600.0 * 6
_MACRO_CACHE: dict = {"rows": [], "last_ok": 0.0}


def _load_macro_series() -> list[dict]:
    """从本地 aksource /macro 拉取月频宏观序列 (带进程内缓存, 6 小时)。"""
    import time as _time
    if _MACRO_CACHE["rows"] and _time.time() - _MACRO_CACHE["last_ok"] < _MACRO_TTL_S:
        return _MACRO_CACHE["rows"]
    try:
        import httpx
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            r = client.get("http://127.0.0.1:3021/macro")
            r.raise_for_status()
            rows = (r.json() or {}).get("data") or []
        if rows:
            _MACRO_CACHE["rows"] = rows
            _MACRO_CACHE["last_ok"] = _time.time()
            return rows
    except Exception:  # noqa: BLE001 — aksource 未起/不可达时回退缓存或空
        pass
    return _MACRO_CACHE["rows"]


def _macro_regime(rows: list[dict]) -> dict:
    """基于 M2 同比趋势与 M1-M2 剪刀差, 给出宏观流动性状态分类。

    口径:
      - M2 同比趋势: 最近 6 个月均值 vs 前 12 个月均值, 差 > +0.5pp = 加速放水
        (宽松), < -0.5pp = 收紧, 否则 = 中性。
      - 资金活化: M1同比 - M2同比 (剪刀差), 最近 3 个月均值 vs 前 12 个月均值,
        差 > +0.5pp = 活化改善, < -0.5pp = 活化恶化, 否则 = 平稳。
    """
    valid = [r for r in rows if r.get("M2同比") is not None and r.get("M1同比") is not None]
    if len(valid) < 18:
        return {"regime": "数据不足", "m2_trend": None, "scissors": None,
                "scissors_trend": None}

    def _avg(seq: list[float]) -> float | None:
        if not seq:
            return None
        return round(sum(seq) / len(seq), 4)

    m2 = [float(r["M2同比"]) for r in valid]
    m1 = [float(r["M1同比"]) for r in valid]
    scissors = [m1[i] - m2[i] for i in range(len(valid))]

    m2_recent = _avg(m2[-6:])
    m2_prior = _avg(m2[-18:-6])
    m2_trend = round((m2_recent or 0) - (m2_prior or 0), 4) if m2_recent is not None and m2_prior is not None else None

    sc_recent = _avg(scissors[-3:])
    sc_prior = _avg(scissors[-15:-3])
    sc_trend = round((sc_recent or 0) - (sc_prior or 0), 4) if sc_recent is not None and sc_prior is not None else None

    if m2_trend is None:
        regime = "数据不足"
    elif m2_trend > 0.5:
        regime = "宽松(放水)"
    elif m2_trend < -0.5:
        regime = "收紧(枯竭)"
    else:
        regime = "中性"

    return {
        "regime": regime,
        "m2_trend": m2_trend,
        "scissors": round(scissors[-1], 4),
        "scissors_trend": sc_trend,
    }


@router.get("/macro")
def factor_macro():
    """宏观流动性看板: M0/M1/M2 同比、CPI、GDP 同比月频序列 + 流动性状态分类。

    数据经本地 aksource /macro (东财 datacenter 月频报表) 拉取, 约 19 年月频。
    返回: series(月频序列) + latest(最新一期) + regime(流动性状态) + note(口径说明)。
    """
    rows = _load_macro_series()
    if not rows:
        return {"series": [], "latest": None, "regime": {"regime": "数据不可用"},
                "note": "宏观数据源 (本地 aksource /macro) 不可达"}
    # 取最近一期含货币数据 (M2同比 非空) 的月份
    latest = next((r for r in reversed(rows) if r.get("M2同比") is not None), rows[-1])
    regime = _macro_regime(rows)
    # 供前端绘图的精简序列 (仅保留绘图所需字段, 降体积)
    series = [
        {"日期": r["日期"], "M2同比": r.get("M2同比"), "M1同比": r.get("M1同比"),
         "M0同比": r.get("M0同比"), "CPI同比": r.get("CPI同比"), "GDP同比": r.get("GDP同比")}
        for r in rows
    ]
    return {
        "series": series,
        "latest": latest,
        "regime": regime,
        "note": (
            "宏观流动性为市场 beta / 风格切换的择时参考, 非截面因子。"
            "M2 同比加速=放水(利好权益), 收紧=枯竭(压制权益); M1-M2 剪刀差收窄=资金活化改善。"
            "社融/LPR 报表东财 datacenter 未公开, 暂以货币供应量(M0/M1/M2)+CPI+GDP 代理宏观流动性。"
        ),
    }


# ── 黄金价格 / 避险情绪 (COMEX 黄金日K, 经本地 aksource /gold) ─────────────
# 黄金是避险/实际利率代理, 与宏观流动性同属「市场 beta / 风格切换」的择时参考,
# 非截面因子。金价上行(尤其 60 日动量显著为正)通常对应风险偏好回落、资金避险,
# 纯多头组合应相应减配高 beta/题材, 增配银行/公用事业等防御。
_GOLD_TTL_S = 3600.0 * 6
_GOLD_CACHE: dict = {"rows": [], "last_ok": 0.0}


def _load_gold_series() -> list[dict]:
    """从本地 aksource /gold 拉 COMEX 黄金日K (带进程内缓存, 6 小时)。"""
    import time as _time
    if _GOLD_CACHE["rows"] and _time.time() - _GOLD_CACHE["last_ok"] < _GOLD_TTL_S:
        return _GOLD_CACHE["rows"]
    try:
        import httpx
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            r = client.get("http://127.0.0.1:3021/gold")
            r.raise_for_status()
            rows = (r.json() or {}).get("data") or []
        if rows:
            _GOLD_CACHE["rows"] = rows
            _GOLD_CACHE["last_ok"] = _time.time()
            return rows
    except Exception:  # noqa: BLE001
        pass
    return _GOLD_CACHE["rows"]


@router.get("/gold")
def factor_gold():
    """黄金/避险看板: COMEX 黄金日K 序列 + 避险情绪状态分类。

    数据经本地 aksource /gold (新浪外盘期货) 拉取, 约 10 年日线。
    避险状态按 60 日动量分档: > +5% = 避险升温, < -5% = 避险降温, 否则 = 中性。
    """
    rows = _load_gold_series()
    if not rows:
        return {"series": [], "latest": None, "regime": {"regime": "数据不可用"},
                "note": "黄金数据源 (本地 aksource /gold) 不可达"}
    latest = rows[-1]
    m60 = latest.get("60日动量")
    m20 = latest.get("20日动量")
    if m60 is None:
        regime = "数据不足"
    elif m60 > 5.0:
        regime = "避险升温"
    elif m60 < -5.0:
        regime = "避险降温"
    else:
        regime = "中性"
    # 供前端绘图: 收盘 + 20/60 日动量 (日涨跌% 可选, 降体积只留绘图所需)
    series = [
        {"日期": r["日期"], "收盘": r.get("收盘"), "20日动量": r.get("20日动量"), "60日动量": r.get("60日动量")}
        for r in rows
    ]
    return {
        "series": series,
        "latest": latest,
        "regime": {"regime": regime, "m60": m60, "m20": m20},
        "note": (
            "黄金为避险/实际利率代理, 市场 beta / 风格切换择时参考, 非截面因子。"
            "60 日动量显著为正=避险升温(减配高 beta/题材, 增配防御), 显著为负=避险降温。"
        ),
    }


# ── 量化实盘策略: 核心闭环 (多因子入池 → Markowitz/PCA 配权 → Kelly 仓位 ────
#    → GARCH 风险预算 → HMM 择时 → GBM 风险) → 中低频指增标的 + 权重 + 回放净值。
# 与 /performance、/live/replay 的「等权 top N」不同: 这里是数学模型的组合配权,
# 每个模型产出一段诊断, 供前端逐维度展示 (对应「多维度打分」需求)。

def _panel_returns(panel: pl.DataFrame) -> pl.DataFrame:
    """给历史因子面板附加个股日收益 ret 列 (T 日收盘 → T+1 前用 shift(1))。"""
    return panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("ret")
    )


def _market_returns_by_date(panel: pl.DataFrame) -> pl.DataFrame:
    """全市场等权日收益 (按 date 分组, 供 HMM 择时的市场代理)。"""
    return (
        panel.filter(pl.col("ret").is_not_null())
        .group_by("date")
        .agg(pl.col("ret").mean().alias("mkt_ret"))
        .sort("date")
    )


def _candidate_returns_matrix(
    panel: pl.DataFrame,
    candidates: list[str],
) -> tuple[np.ndarray, list[str], np.ndarray]:
    """把候选池 close 宽表 pivot 成对齐的收益矩阵。

    返回 (returns_matrix (T,p), ret_dates, market_returns (T,))。
    停牌日 close 前向填充 (收益为 0), 保证所有标的对齐同一交易日轴。
    """
    import numpy as np

    wide = (
        panel.filter(pl.col("symbol").is_in(candidates))
        .select(["date", "symbol", "close"])
        .pivot(index="date", on="symbol", values="close")
        .sort("date")
    )
    # 停牌日前向填充 (价格不变), 再算日收益 (第一行 shift 后为 null, drop)
    wide = wide.with_columns([pl.col(c).forward_fill() for c in candidates])
    ret_df = wide.select(
        ["date", *[(pl.col(c) / pl.col(c).shift(1) - 1.0).alias(c) for c in candidates]]
    ).drop_nulls(subset=candidates)

    dates = ret_df["date"].cast(pl.Utf8).to_list()
    returns_matrix = ret_df.select(candidates).to_numpy()

    # 市场收益对齐到同一交易日轴
    market = _market_returns_by_date(panel).filter(pl.col("date").is_in(ret_df["date"]))
    market_returns = market["mkt_ret"].to_numpy()

    # 防御: 长度对齐 (取交集, 极端缺数据时截断)
    n = min(returns_matrix.shape[0], market_returns.size)
    return returns_matrix[:n], dates[:n], market_returns[:n]


def _build_portfolio_inputs(
    panel: pl.DataFrame,
    top_k: int,
) -> dict:
    """从历史因子面板构建核心闭环的 numpy 输入。

    返回 {candidates, scores, returns_matrix, dates, market_returns}。
    候选池 = 最新截面按 composite_score 降序 top_k (评分选举入池)。
    """
    import numpy as np

    panel = _panel_returns(panel)
    latest = panel["date"].max()
    cross = (
        panel.filter(pl.col("date") == latest)
        .sort("composite_score", descending=True, nulls_last=True)
    )
    candidates = cross.head(top_k)["symbol"].to_list()
    scores = np.asarray(cross.head(top_k)["composite_score"].to_numpy(), dtype=np.float64)

    returns_matrix, dates, market_returns = _candidate_returns_matrix(panel, candidates)
    return {
        "candidates": candidates,
        "scores": scores,
        "returns_matrix": returns_matrix,
        "dates": dates,
        "market_returns": market_returns,
    }


@router.get("/portfolio")
@singleflight("portfolio")
def factor_portfolio(
    request: Request,
    top_k: int = Query(default=30, ge=10, le=100, description="候选池大小 (评分选举入池)"),
    days: int = Query(default=250, ge=120, le=750, description="回看交易日数 (协方差/择时样本)"),
    preset: str | None = Query(default=None, description="权重方案"),
    kelly_fraction: float = Query(default=0.5, ge=0.1, le=1.0, description="fractional Kelly 系数"),
    max_leverage: float = Query(default=1.0, ge=0.2, le=2.0, description="总杠杆上限"),
    target_vol: float | None = Query(default=0.18, ge=0.05, le=0.60, description="目标年化波动率 (None=不缩放)"),
):
    """中低频指数增强组合构建 — 核心闭环输出 (标的 + 权重 + 各维度诊断)。

    流水线: 多因子综合分 top_k 选举入池 → 期望收益收缩 + Ledoit-Wolf/PCA 协方差
    → Markowitz 长仓配权 → 组合 fractional Kelly 杠杆 → GARCH 目标波动率预算
    → HMM 市场状态择时 → GBM VaR/CVaR 风险敞口。

    返回: holdings(标的+权重), gross/cash, diagnostics(每模型一段), risk(VaR/CVaR)。
    """
    import numpy as np

    panel = _load_live_panel(request, days, preset)
    empty = {"data_date": None, "holdings": [], "gross": 0.0, "cash": 1.0,
             "diagnostics": {}, "risk": {}, "weights": _resolve_weights(preset),
             "preset": preset or DEFAULT_PRESET, "note": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    inputs = _build_portfolio_inputs(panel, top_k)
    returns_matrix = inputs["returns_matrix"]
    if returns_matrix.shape[0] < 30 or returns_matrix.shape[1] < 3:
        return {**empty, "note": "候选池样本不足 (需 ≥30 交易日且 ≥3 标的)"}

    # 目标波动率: 年化 → 日频
    target_vol_daily = target_vol / np.sqrt(252.0) if target_vol else None

    from app.quant.portfolio import construct_portfolio
    out = construct_portfolio(
        returns_matrix,
        inputs["candidates"],
        inputs["scores"],
        inputs["market_returns"],
        rf=0.0,
        kelly_fraction=kelly_fraction,
        max_leverage=max_leverage,
        target_vol=target_vol_daily,
        var_horizon=10,
        var_confidence=0.95,
    )

    # 附加股票名称
    name_map = _load_name_map(_get_engine(request))
    sym2name: dict[str, str] = {}
    if not name_map.is_empty():
        sym2name = dict(zip(name_map["symbol"].to_list(), name_map["name"].to_list(), strict=False))
    for h in out["holdings"]:
        h["name"] = sym2name.get(h["symbol"], h["symbol"])

    data_date = str(inputs["dates"][-1]) if inputs["dates"] else None
    return {
        "data_date": data_date,
        "holdings": out["holdings"],
        "gross": out["gross"],
        "cash": out["cash"],
        "diagnostics": out["diagnostics"],
        "risk": out["risk"],
        "weights": _resolve_weights(preset),
        "preset": preset or DEFAULT_PRESET,
        "params": {
            "top_k": top_k, "days": days, "kelly_fraction": kelly_fraction,
            "max_leverage": max_leverage, "target_vol": target_vol,
        },
        "note": (
            "核心闭环: 综合分 top_k 入池 → 期望收益收缩 + Ledoit-Wolf/PCA 协方差 → "
            "Markowitz 长仓配权 → fractional Kelly 杠杆 → GARCH 目标波动率预算 → "
            "HMM 市场状态择时 → GBM VaR/CVaR。权重为「优化配权 × 杠杆 × 波动率缩放 × "
            "状态择时」后的最终仓位, 现金 = 1 - Σw。"
        ),
    }


class PortfolioReplayModel(BaseModel):
    preset: str | None = None
    top_k: int = Field(default=30, ge=10, le=100)
    days: int = Field(default=250, ge=120, le=750)
    lookback: int = Field(default=120, ge=60, le=250, description="单期协方差/择时估计窗口 (交易日)")
    rebalance_days: int = Field(default=21, ge=5, le=60, description="调仓周期 (交易日)")
    kelly_fraction: float = Field(default=0.5, ge=0.1, le=1.0)
    max_leverage: float = Field(default=1.0, ge=0.2, le=2.0)
    target_vol: float | None = Field(default=0.18, ge=0.05, le=0.60)


@router.post("/portfolio/replay")
@singleflight("portfolio/replay")
def factor_portfolio_replay(request: Request, body: PortfolioReplayModel):
    """核心闭环 walk-forward 回放: 加权组合 (Markowitz/Kelly/GARCH/HMM) vs 等权基线。

    每 rebalance_days 个交易日, 用截至当日的最近 lookback 窗口构建组合权重,
    下一交易日按权重持有到下次调仓。产出加权组合净值 vs 等权 top_k 基线净值 + 指标,
    验证「数学配权」相对「等权 top N」是否带来超额/降波动。
    """
    import numpy as np

    panel = _load_live_panel(request, body.days, body.preset)
    empty = {"weighted": {"nav": [], "metrics": {}}, "equal": {"nav": [], "metrics": {}},
             "preset": body.preset or DEFAULT_PRESET, "note": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    panel = _panel_returns(panel)
    all_dates = sorted(panel["date"].unique().to_list())

    # 每个调仓日构建组合, 次日持有
    from app.quant.portfolio import construct_portfolio

    weighted_ret: list[float] = []
    equal_ret: list[float] = []
    ret_dates: list[str] = []

    target_vol_daily = body.target_vol / np.sqrt(252.0) if body.target_vol else None

    for i in range(body.lookback, len(all_dates), body.rebalance_days):
        d = all_dates[i]
        # 截至 d 的窗口 (前 lookback 个交易日)
        window = panel.filter(pl.col("date") <= d)
        window_dates = sorted(window["date"].unique().to_list())
        if len(window_dates) < body.lookback:
            continue
        window = window.filter(pl.col("date").is_in(window_dates[-body.lookback:]))

        # 当日截面 → 候选池
        cross = (
            window.filter(pl.col("date") == d)
            .sort("composite_score", descending=True, nulls_last=True)
        )
        candidates = cross.head(body.top_k)["symbol"].to_list()
        scores = np.asarray(cross.head(body.top_k)["composite_score"].to_numpy(), dtype=np.float64)

        returns_matrix, dates, market_returns = _candidate_returns_matrix(window, candidates)
        if returns_matrix.shape[0] < 30 or returns_matrix.shape[1] < 3:
            continue

        out = construct_portfolio(
            returns_matrix, candidates, scores, market_returns,
            rf=0.0, kelly_fraction=body.kelly_fraction, max_leverage=body.max_leverage,
            target_vol=target_vol_daily, var_horizon=10, var_confidence=0.95,
        )
        w = np.array([out["weights"].get(c, 0.0) for c in candidates], dtype=np.float64)

        # 持有期: 下一调仓日之前的所有交易日收益 (用 panel 已算好的 ret 列直接 pivot)
        next_idx = min(i + body.rebalance_days, len(all_dates))
        hold_dates = all_dates[i + 1:next_idx]
        if not hold_dates:
            continue

        hold_wide = (
            panel.filter(pl.col("symbol").is_in(candidates) & pl.col("date").is_in(hold_dates))
            .select(["date", "symbol", "ret"])
            .pivot(index="date", on="symbol", values="ret")
            .sort("date")
            .fill_null(0.0)  # 停牌日收益记为 0
        )
        eq_w = np.full(len(candidates), 1.0 / len(candidates))
        for row in hold_wide.iter_rows(named=True):
            r = np.array([float(row.get(c, 0.0) or 0.0) for c in candidates], dtype=np.float64)
            weighted_ret.append(float(w @ r))
            equal_ret.append(float(eq_w @ r))
            ret_dates.append(str(row["date"])[:10])

    if not weighted_ret:
        return empty

    def _nav_metrics(rets: list[float]) -> dict:
        r = np.array(rets, dtype=np.float64)
        nav = np.cumprod(1.0 + r)
        mu = float(r.mean())
        sd = float(r.std(ddof=1))
        peak = np.maximum.accumulate(nav)
        return {
            "nav": [{"date": d, "value": round(float(v), 6)} for d, v in zip(ret_dates, nav)],
            "metrics": {
                "days": int(r.size),
                "total_return": round(float(nav[-1] - 1.0), 4),
                "annual_return": round(float(nav[-1] ** (252.0 / max(r.size, 1)) - 1.0), 4),
                "sharpe": round(float(mu / sd * np.sqrt(252.0)), 4) if sd > 1e-12 else 0.0,
                "volatility": round(float(sd * np.sqrt(252.0)), 4),
                "max_drawdown": round(float(((nav - peak) / peak).min()), 4),
            },
        }

    return {
        "weighted": _nav_metrics(weighted_ret),
        "equal": _nav_metrics(equal_ret),
        "preset": body.preset or DEFAULT_PRESET,
        "params": body.model_dump(),
        "note": (
            "walk-forward 回放: 每 rebalance_days 个交易日用最近 lookback 窗口构建 "
            "Markowitz/Kelly/GARCH/HMM 加权组合, 与等权 top_k 基线对比。持有期收益为 "
            "候选池次日开盘口径的简化 (未计费用/涨跌停), 用于验证数学配权是否相对 "
            "等权带来超额或降波动。"
        ),
    }


# ── ML 因子挖掘: 岭回归 walk-forward 合成预测因子 ─────────────────────────

# ML 特征因子: 取注册表前 N 个量价类因子 (动量/均线/超买超卖/波动/量能),
# 避开后段的财务 pit 因子 (历史回测中常缺省)。与 mining_schedule 取前 48 对齐。
ML_FEATURE_COUNT = 40


def _ml_feature_ids() -> list[str]:
    from app.factors.registry import factor_columns_view
    return [it["id"] for it in factor_columns_view()[:ML_FEATURE_COUNT]]


def _load_ml_panel(request: Request, days: int) -> tuple[pl.DataFrame, list[str]]:
    """加载含因子列的历史面板 (供 ML 挖掘), 过滤北交所/ST, 保留最后 days 个交易日。

    返回 (panel, feature_ids)。panel 含 date/symbol/close + 各因子列。
    """
    from app.backtest.factor import FactorBacktestService, FactorBatchConfig

    feature_ids = _ml_feature_ids()
    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)
    config = FactorBatchConfig(
        factor_names=feature_ids, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(_get_engine(request))
    panel = svc._load_factor_panel(config, feature_ids, warmup_bars=60)
    if panel.is_empty() or "close" not in panel.columns:
        return panel, feature_ids

    name_map = _load_name_map(_get_engine(request))
    if not name_map.is_empty():
        panel = panel.join(name_map, on="symbol", how="left")
        panel = panel.filter(
            (~pl.col("_is_bj").fill_null(False))
            & (~pl.col("_is_st").fill_null(False))
            & (~pl.col("_is_delisted").fill_null(False))
        )
    last_dates = sorted(panel["date"].unique().to_list())[-days:]
    panel = panel.filter(pl.col("date").is_in(last_dates))
    keep = ["symbol", "date", "close", *[c for c in feature_ids if c in panel.columns]]
    return panel.select(keep), feature_ids


class MlMiningModel(BaseModel):
    days: int = Field(default=250, ge=120, le=500)
    horizon: int = Field(default=5, ge=1, le=20)
    train_window: int = Field(default=90, ge=40, le=180)
    rebalance_days: int = Field(default=21, ge=10, le=60)
    alpha: float | None = Field(default=1.0, ge=0.0, le=100.0)
    top_n: int = Field(default=20, ge=5, le=50)


@router.post("/ml-mining")
def factor_ml_mining(request: Request, body: MlMiningModel):
    """ML 因子挖掘: 岭回归 walk-forward 从现有量价因子合成预测因子。

    用前 ML_FEATURE_COUNT 个量价因子做特征, 未来 horizon 日收益做标签, 滚动训练
    岭回归 (零 sklearn), 产出 ML 合成因子; 做截面 Spearman IC 检验, 与基准因子
    (momentum_20d) 对比。返回 ML 因子 IC/IR/t + 最新截面 top 标的。
    """
    panel, feature_ids = _load_ml_panel(request, body.days)
    empty = {"data_date": None, "ml_ic": {}, "baseline_ic": {}, "top": [],
             "params": body.model_dump(), "note": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    from app.strategy.ml_mining import synthesize_ml_factor, cross_section_ic

    out = synthesize_ml_factor(
        panel, feature_ids,
        horizon=body.horizon, train_window=body.train_window,
        rebalance_days=body.rebalance_days, alpha=body.alpha,
    )
    ml_ic = cross_section_ic(out, "_ml_factor", label_col="_label")

    # 基准因子对比 (动量 20d)
    baseline_ic = {}
    if "momentum_20d" in out.columns:
        baseline_ic = cross_section_ic(out, "momentum_20d", label_col="_label")

    # 最新截面 top 标的 (按 ML 因子降序)
    latest = out["date"].max()
    cross = out.filter((pl.col("date") == latest) & pl.col("_ml_factor").is_not_null())
    top = (
        cross.sort("_ml_factor", descending=True)
        .head(body.top_n)
        .select(["symbol", "_ml_factor"])
        .to_dicts()
    )
    name_map = _load_name_map(_get_engine(request))
    sym2name: dict[str, str] = {}
    if not name_map.is_empty():
        sym2name = dict(zip(name_map["symbol"].to_list(), name_map["name"].to_list(), strict=False))
    for t in top:
        t["name"] = sym2name.get(t["symbol"], t["symbol"])
        t["ml_score"] = round(float(t.pop("_ml_factor")), 6)

    return {
        "data_date": str(latest)[:10],
        "ml_ic": ml_ic,
        "baseline_ic": baseline_ic,
        "top": top,
        "n_features": len(feature_ids),
        "params": body.model_dump(),
        "note": (
            f"岭回归 walk-forward 用 {len(feature_ids)} 个量价因子合成 ML 预测因子 "
            f"(未来 {body.horizon} 日收益期望), 零 sklearn。截面 IC/IR/t 检验其预测力, "
            "与 momentum_20d 基准对比。合成因子可纳入评分/组合。"
        ),
    }


# ── 中高频标的产出: 日内微观结构选股 + Kelly 下单 + GARCH 风险 + HMM 择时 ──

class IntradayModel(BaseModel):
    lookback_days: int = Field(default=20, ge=10, le=60, description="动量/量比统计窗口 (交易日)")
    top_n: int = Field(default=20, ge=5, le=50, description="入选标的数")
    kelly_fraction: float = Field(default=0.5, ge=0.1, le=1.0, description="fractional Kelly 系数")
    max_position: float = Field(default=0.15, ge=0.02, le=0.30, description="单票最大仓位上限")
    min_amount: float = Field(default=5e7, ge=1e7, le=5e8, description="最小成交额门槛 (流动性过滤)")


@router.get("/intraday")
def factor_intraday(
    request: Request,
    lookback_days: int = Query(default=20, ge=10, le=60),
    top_n: int = Query(default=20, ge=5, le=50),
    kelly_fraction: float = Query(default=0.5, ge=0.1, le=1.0),
    max_position: float = Query(default=0.15, ge=0.02, le=0.30),
    min_amount: float = Query(default=5e7, ge=1e7, le=5e8),
):
    """中高频标的产出 — 日内微观结构选股 + Kelly 下单 + GARCH 风险 + HMM 择时。

    流水线: 日线(动量/量比/流动性) + 分钟线(波动率/VWAP/收盘位置) 7 因子微观结构
    打分 → 截面 z-score 加权 top N 入池 → 等权基准 + 单资产 Kelly edge 倾斜配权
    → 横截面 GARCH 波动风险缩放 → HMM 市场状态总仓位预算。

    返回: regime(HMM 状态) + candidates(top N 标的 + 仓位 + 诊断)。
    """
    from app.strategy.intraday_alpha import produce_intraday_candidates

    data_dir = _data_dir(_get_engine(request))
    if data_dir is None:
        return {"data_date": None, "regime": {}, "candidates": [], "params": {}, "note": "数据目录不可用"}

    out = produce_intraday_candidates(
        data_dir,
        lookback_days=lookback_days,
        top_n=top_n,
        kelly_fraction=kelly_fraction,
        max_position=max_position,
        min_amount=min_amount,
    )

    # 附加股票名称
    name_map = _load_name_map(_get_engine(request))
    sym2name: dict[str, str] = {}
    if not name_map.is_empty():
        sym2name = dict(zip(name_map["symbol"].to_list(), name_map["name"].to_list(), strict=False))
    for c in out.get("candidates", []):
        c["name"] = sym2name.get(c["symbol"], c["symbol"])

    return out


# ── 对冲产品: IC/IM 股指期货对冲 + BSM 期权尾部保护 + Copula 尾部相关性 ──

@router.get("/hedge")
def factor_hedge(
    request: Request,
    top_k: int = Query(default=30, ge=10, le=100, description="候选池大小"),
    days: int = Query(default=250, ge=120, le=750, description="回看交易日数"),
    preset: str | None = Query(default=None, description="权重方案"),
    horizon_days: int = Query(default=30, ge=5, le=120, description="期权保护期限 (交易日)"),
    confidence: float = Query(default=0.95, ge=0.90, le=0.99, description="VaR/CVaR 置信度"),
):
    """对冲产品 — 面向核心闭环组合的三类对冲工具。

    1. IC/IM 股指期货对冲: 最小方差对冲比率做空指数, 净收益 = r_p - h*·r_m - 贴水。
    2. 期权尾部保护: BSM 多档 OTM put 报价 + 保护前后 VaR/CVaR 对比。
    3. Copula 尾部相关: 组合 vs 指数的 Kendall τ + t-copula 尾部相关 λ。

    返回: {ic_im, tail_protection, tail_dependence, params}。
    """
    import numpy as np

    from app.strategy.hedge_products import (
        hedge_with_index,
        tail_dependence_report,
        tail_protection_report,
    )

    panel = _load_live_panel(request, days, preset)
    empty = {
        "ic_im": {}, "tail_protection": {}, "tail_dependence": {},
        "params": {}, "note": "当前无可用因子数据",
    }
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    inputs = _build_portfolio_inputs(panel, top_k)
    returns_matrix = inputs["returns_matrix"]
    if returns_matrix.shape[0] < 30 or returns_matrix.shape[1] < 3:
        return {**empty, "note": "候选池样本不足"}

    # 组合日收益 (等权 top_k 口径) + 净值序列
    port_ret = np.nanmean(returns_matrix, axis=1)
    dates = inputs["dates"]
    nav = [{"date": d, "value": float(v)} for d, v in zip(dates, np.cumprod(1.0 + port_ret))]

    result: dict = {"params": {"top_k": top_k, "days": days, "horizon_days": horizon_days, "confidence": confidence}}

    # ── 1. IC/IM 股指期货对冲 ──
    ic_im: dict = {}
    for key, sym, disc in INDEX_HEDGE_SPECS:
        idx_nav = _load_index_nav_aligned(request, sym, dates)
        if idx_nav:
            h = hedge_with_index(nav, idx_nav, discount_annual=disc)
            ic_im[key] = {"symbol": sym, "discount_annual": disc, "metrics": h["metrics"]}
    result["ic_im"] = ic_im

    # ── 2. 期权尾部保护 ──
    result["tail_protection"] = tail_protection_report(
        port_ret, spot=1.0, horizon_days=horizon_days, confidence=confidence,
    )

    # ── 3. Copula 尾部相关 (组合 vs 指数, 统一「净值→diff 收益」对齐口径) ──
    port_daily = np.diff(np.cumprod(1.0 + port_ret)) / np.cumprod(1.0 + port_ret)[:-1]
    tail_dep: dict = {}
    for key, sym, _disc in INDEX_HEDGE_SPECS:
        idx_nav = _load_index_nav_aligned(request, sym, dates)
        if not idx_nav:
            continue
        idx_vals = np.array([x["value"] for x in idx_nav], dtype=np.float64)
        idx_daily = np.diff(idx_vals) / idx_vals[:-1]
        tail_dep[key] = {
            "symbol": sym,
            **tail_dependence_report(port_daily, idx_daily),
        }
    result["tail_dependence"] = tail_dep

    result["note"] = (
        "对冲产品: IC/IM 股指期货对冲 (最小方差对冲比率做空指数, 贴水按年化摊销), "
        "BSM 期权尾部保护 (多档 OTM put 锁定下行, 对比保护前后 VaR/CVaR), "
        "Copula 尾部相关 (t-copula λ 度量极端行情组合同步暴跌程度)。"
    )
    return result


# ── 量化模块高可用深度自检 (第三阶段: 统计与计算机系统高可用) ──

# 需要自检 import 的全部量化模块: 数学基础层 + 风险模型层 + 组合编排层 + 策略产出层。
_QUANT_MODULES: list[str] = [
    "app.quant",                       # 数学基础层总入口
    "app.quant.covariance",            # 协方差收缩
    "app.quant.markowitz",             # 均值方差
    "app.quant.pca",                   # 主成分去噪
    "app.quant.kelly",                 # 凯利配权
    "app.quant.bsm",                   # BSM 期权定价
    "app.quant.copula",                # Copula 尾部相关
    "app.quant.cointegration",         # 协整/统计套利
    "app.quant.garch",                 # GARCH 波动率
    "app.quant.gbm",                   # GBM 几何布朗运动
    "app.quant.hmm",                   # HMM 市场状态
    "app.strategy.factor_quality",     # 因子低相关性诊断
    "app.strategy.factor_neutralize",  # 正交化 + β 中性化
    "app.strategy.stat_tests",         # IC 显著性 + 多重检验校正
    "app.strategy.backtest_robustness",# DSR/PSR/bootstrap 稳健性
    "app.strategy.ml_mining",          # ML 因子挖掘
    "app.strategy.intraday_alpha",     # 中高频标的
    "app.strategy.hedge_products",     # 对冲产品
]

# 数据新鲜度阈值 (自然日): 覆盖周末 + 法定节假日, 超过视作陈旧。
_FRESH_OK_DAYS = 5
_FRESH_STALE_DAYS = 15


def _latest_partition_date(data_dir, name: str):
    """目录下 date=YYYY-MM-DD 分区的最新日期 (datetime.date | None)。"""
    from datetime import date as _date

    if data_dir is None:
        return None
    d = data_dir / name
    if not d.is_dir():
        return None
    latest: _date | None = None
    for child in d.iterdir():
        if child.is_dir() and child.name.startswith("date="):
            try:
                dt = _date.fromisoformat(child.name[len("date="):])
            except ValueError:
                continue
            if latest is None or dt > latest:
                latest = dt
    return latest


def _parquet_rows(path) -> int | None:
    """parquet 行数 (scan 只统计不落内存, 失败返回 None)。"""
    if path is None or not path.exists():
        return None
    try:
        df = pl.scan_parquet(path).select(pl.len()).collect()
        return int(df["len"][0]) if df.height else 0
    except Exception:  # noqa: BLE001
        return None


@router.get("/healthz")
def factor_healthz(request: Request):
    """量化实盘系统深度自检 (第三阶段: 计算机系统高可用)。

    四层体检:
      1. data_freshness — kline_daily / kline_index_daily 最新分区 vs 今日的滞后天数
      2. data_integrity — 核心数据目录 (instruments/adj_factor/kline 分区/ext_data) 是否存在且非空
      3. factor_panel   — 能否加载当日全市场基础因子面板 (截面上游可用性)
      4. quant_modules  — 全部量化数学/风险/策略模块能否 import

    status: healthy(全绿) / degraded(数据陈旧或某模块缺失, 服务仍可用) /
            unhealthy(数据目录或因子面板不可用, 需立即处置)。
    """
    import importlib

    from app.config import settings
    from app.market_time import cn_now

    engine = _get_engine(request)
    data_dir = _data_dir(engine)
    today = cn_today()

    # ── 1. 数据新鲜度 ──
    kline_latest = _latest_partition_date(data_dir, "kline_daily")
    idx_latest = _latest_partition_date(data_dir, "kline_index_daily")

    def _freshness(latest) -> dict:
        if latest is None:
            return {"latest": None, "lag_days": None, "state": "missing"}
        lag = (today - latest).days
        if lag <= _FRESH_OK_DAYS:
            state = "ok"
        elif lag <= _FRESH_STALE_DAYS:
            state = "stale"
        else:
            state = "critical"
        return {"latest": latest.isoformat(), "lag_days": lag, "state": state}

    freshness = {
        "kline_daily": _freshness(kline_latest),
        "kline_index_daily": _freshness(idx_latest),
    }

    # ── 2. 数据完整性 ──
    if data_dir is None:
        integrity: dict = {"data_dir": None, "ok": False, "detail": {}}
    else:
        instruments = data_dir / "instruments" / "instruments.parquet"
        adj_factor = data_dir / "adj_factor" / "all.parquet"
        ext_data = data_dir / "ext_data"
        kline_part = (
            data_dir / "kline_daily" / f"date={kline_latest.isoformat()}" / "part.parquet"
            if kline_latest else None
        )
        idx_part = (
            data_dir / "kline_index_daily" / f"date={idx_latest.isoformat()}" / "part.parquet"
            if idx_latest else None
        )
        detail = {
            "instruments_rows": _parquet_rows(instruments),
            "adj_factor_rows": _parquet_rows(adj_factor),
            "kline_daily_latest_rows": _parquet_rows(kline_part),
            "kline_index_daily_latest_rows": _parquet_rows(idx_part),
            "ext_data_subdirs": (
                len([c for c in ext_data.iterdir() if c.is_dir()]) if ext_data.is_dir() else 0
            ),
        }
        integrity_ok = (
            (detail["instruments_rows"] or 0) > 0
            and (detail["adj_factor_rows"] or 0) > 0
            and (detail["kline_daily_latest_rows"] or 0) > 0
            and (detail["kline_index_daily_latest_rows"] or 0) > 0
            and (detail["ext_data_subdirs"] or 0) >= 8
        )
        integrity = {"data_dir": str(data_dir), "ok": integrity_ok, "detail": detail}

    # ── 3. 因子面板可用性 ──
    panel_info: dict = {"ok": False, "n_symbols": 0, "n_factors": 0, "error": None}
    try:
        panel = _load_panel(engine)
        if panel.is_empty() or "close" not in panel.columns:
            panel_info["error"] = "empty panel"
        else:
            panel_info["ok"] = True
            panel_info["n_symbols"] = int(panel["symbol"].n_unique())
            panel_info["n_factors"] = int(panel.width)
    except Exception as exc:  # noqa: BLE001
        panel_info["error"] = f"{type(exc).__name__}: {exc}"

    # ── 4. 量化模块导入状态 ──
    modules: dict = {}
    for name in _QUANT_MODULES:
        try:
            importlib.import_module(name)
            modules[name] = True
        except Exception as exc:  # noqa: BLE001
            modules[name] = f"{type(exc).__name__}: {exc}"

    # ── 判定 status ──
    data_dir_ok = data_dir is not None and integrity.get("ok", False)
    panel_ok = panel_info["ok"]
    fresh_stale = any(
        freshness[k]["state"] in ("stale", "critical", "missing")
        for k in ("kline_daily", "kline_index_daily")
    )
    modules_ok = all(v is True for v in modules.values())

    if not data_dir_ok or not panel_ok:
        status = "unhealthy"
    elif fresh_stale or not modules_ok:
        status = "degraded"
    else:
        status = "healthy"

    wd = getattr(request.app.state, "watchdog", None)
    wd_thread = getattr(wd, "_thread", None)
    return {
        "status": status,
        "time": cn_now().isoformat(),
        "data_dir": str(data_dir) if data_dir else None,
        "data_freshness": freshness,
        "data_integrity": integrity,
        "factor_panel": panel_info,
        "quant_modules": modules,
        "watchdog": {
            "enabled": settings.watchdog_enabled,
            "running": bool(wd_thread is not None and wd_thread.is_alive()),
        },
    }


@router.get("/attribution")
@singleflight("attribution")
def factor_attribution_endpoint(
    request: Request,
    days: int = Query(default=250, ge=60, le=750, description="回看交易日数"),
    top_k: int = Query(default=30, ge=10, le=100, description="组合标的数 (评分选举入池)"),
    preset: str | None = Query(default=None, description="权重方案"),
    rebalance_days: int = Query(default=21, ge=5, le=60, description="调仓周期 (换手成本口径)"),
):
    """绩效归因: Brinson(行业配置/选择/交互) + 风格因子 + 换手成本。

    1. Brinson: 组合=最新截面 top_k 等权, 基准=全市场等权, 按同花顺行业把区间超额收益
       拆成配置效应(超配/低配) + 选择效应(行业内选股) + 交互效应。
    2. 风格因子: 组合对 5 风格因子的截面暴露 × 因子多空收益(top20%−bottom20%)。
    3. 换手成本: walk-forward 每 rebalance_days 重选 top_k, 平均单边换手率 → 年化成本。
    """
    import numpy as np

    from app.backtest.factor import FactorBacktestService, FactorBatchConfig
    from app.strategy.performance_attribution import (
        brinson_attribution,
        factor_attribution,
    )

    engine = _get_engine(request)
    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    svc = FactorBacktestService(engine)
    panel = svc._load_factor_panel(config, names, warmup_bars=60)

    empty = {"brinson": {}, "factor": {}, "cost": {}, "params": {},
             "note": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    panel = _join_event_series(engine, panel)
    panel = _join_chip_series(engine, panel)

    # 行业归属 (同花顺)
    ind_map = _load_industry_map(engine)
    if not ind_map.is_empty():
        panel = panel.join(ind_map, on="symbol", how="left")

    # 个股日收益 (T 日收盘 → T 日相对 T-1) + 次日收益 (T+1 持有, 供因子多空收益)
    panel = panel.sort(["symbol", "date"]).with_columns([
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("ret"),
        (pl.col("close").shift(-1).over("symbol") / pl.col("close") - 1.0).alias("next_ret"),
    ])

    # 基础 5 风格因子截面 z-score (反向取负号), 保留 z 列供风格归因
    z_cols: list[str] = []
    factor_labels: list[str] = []
    style_score_cols: dict[str, str] = {}
    for style, factors in STYLE_FACTORS:
        z_style: list[str] = []
        for f in factors:
            if f not in panel.columns:
                continue
            z = f"_z_{f}"
            base = (
                (pl.col(f) - pl.col(f).mean().over("date")) / pl.col(f).std().over("date")
            ).fill_nan(0.0).fill_null(0.0)
            if f in REVERSE_FACTORS:
                base = -base
            panel = panel.with_columns(base.clip(-3.0, 3.0).alias(z))
            z_cols.append(z)
            factor_labels.append(f)
            z_style.append(z)
        if z_style:
            scol = f"_score_{style}"
            panel = panel.with_columns(
                pl.mean_horizontal([pl.col(z) for z in z_style]).fill_null(0.0).alias(scol)
            )
            style_score_cols[style] = scol

    # composite_score (基础风格按 preset 加权)
    weights = _resolve_weights(preset)
    composite = pl.lit(0.0)
    for style, scol in style_score_cols.items():
        composite = composite + pl.col(scol) * weights.get(style, 0.0)
    panel = panel.with_columns(composite.alias("composite_score"))

    dates_sorted = sorted(panel["date"].unique().to_list())
    if len(dates_sorted) < 20:
        return empty
    latest = dates_sorted[-1]

    # ── 1. Brinson 归因 (区间口径) ──
    period = (
        panel.group_by("symbol")
        .agg([
            pl.col("industry").first().alias("industry"),
            ((pl.col("ret").fill_null(0.0) + 1.0).product() - 1.0).alias("period_ret"),
        ])
        .filter(pl.col("period_ret").is_not_null())
    )
    cross = (
        panel.filter(pl.col("date") == latest)
        .unique(subset=["symbol"], keep="last")
        .sort("composite_score", descending=True, nulls_last=True)
    )
    top_symbols = cross.head(top_k)["symbol"].to_list()

    port = period.filter(pl.col("symbol").is_in(top_symbols))
    if port.height < 3 or period.height < 10:
        return empty

    brinson = brinson_attribution(
        np.full(port.height, 1.0 / port.height),
        port["period_ret"].to_numpy(),
        port["industry"].fill_null("其他").to_list(),
        np.full(period.height, 1.0 / period.height),
        period["period_ret"].to_numpy(),
        period["industry"].fill_null("其他").to_list(),
    )

    # ── 2. 风格因子归因 ──
    top_cross = cross.filter(pl.col("symbol").is_in(top_symbols))
    exposures: list[float] = []
    factor_cum: list[float] = []
    for z in z_cols:
        exp = float(top_cross[z].fill_null(0.0).mean())
        exposures.append(exp)
        d = (
            panel.select(["date", "next_ret", z])
            .with_columns([
                pl.col(z).rank(method="ordinal", descending=True).over("date").alias("_r"),
                pl.len().over("date").alias("_n"),
            ])
        )
        top_ret = (
            d.filter(pl.col("_r") <= (pl.col("_n") * 0.2).floor())
            .group_by("date").agg(pl.col("next_ret").mean().alias("t"))
        )
        bot_ret = (
            d.filter(pl.col("_r") > (pl.col("_n") * 0.8).floor())
            .group_by("date").agg(pl.col("next_ret").mean().alias("b"))
        )
        j = top_ret.join(bot_ret, on="date", how="inner")
        cum = float(((j["t"] - j["b"]).fill_null(0.0) + 1.0).product() - 1.0) if j.height else 0.0
        factor_cum.append(cum)
    factor_rep = factor_attribution(
        np.asarray(exposures, dtype=np.float64),
        np.asarray(factor_cum, dtype=np.float64),
        factor_labels,
    )

    # ── 3. 换手成本 (walk-forward) ──
    rebalance_dates = dates_sorted[::rebalance_days]
    if rebalance_dates[-1] != latest:
        rebalance_dates = list(rebalance_dates) + [latest]
    turnovers: list[float] = []
    prev: set[str] = set()
    for d in rebalance_dates:
        cur = set(
            panel.filter(pl.col("date") == d)
            .unique(subset=["symbol"], keep="last")
            .sort("composite_score", descending=True, nulls_last=True)
            .head(top_k)["symbol"].to_list()
        )
        if prev and len(cur) == top_k:
            turnovers.append((top_k - len(prev & cur)) / top_k)
        prev = cur
    avg_turnover = float(np.mean(turnovers)) if turnovers else 0.0

    commission_rate, stamp_tax_rate = 0.0003, 0.0005
    slippage_bps, impact_bps = 5.0, 10.0
    rebalances_per_year = 252.0 / rebalance_days
    single_cost = avg_turnover * (
        2 * commission_rate + stamp_tax_rate + 2 * slippage_bps / 1e4 + impact_bps / 1e4
    )
    annual_cost = single_cost * rebalances_per_year

    return {
        "brinson": brinson,
        "factor": factor_rep,
        "cost": {
            "avg_turnover": round(avg_turnover, 6),
            "rebalances": len(turnovers),
            "rebalances_per_year": round(rebalances_per_year, 2),
            "single_cost_bps": round(single_cost * 1e4, 2),
            "annual_cost_bps": round(annual_cost * 1e4, 2),
            "annual_cost_pct": round(annual_cost, 6),
            "commission_rate": commission_rate,
            "stamp_tax_rate": stamp_tax_rate,
            "slippage_bps": slippage_bps,
            "impact_bps_per_turnover": impact_bps,
        },
        "params": {"days": days, "top_k": top_k, "preset": preset or DEFAULT_PRESET,
                   "rebalance_days": rebalance_days},
        "note": (
            "Brinson 归因拆配置/选择/交互三效应 (组合=top_k 等权, 基准=全市场等权); "
            "风格归因=组合因子暴露×因子多空收益; 换手成本=walk-forward 平均单边换手率折算年化成本。"
        ),
    }


@router.get("/attribution/account")
@singleflight("attribution/account")
def factor_attribution_account(
    request: Request,
    account: str = Query(default="default", description="模拟账户 id"),
    days: int = Query(default=250, ge=60, le=750, description="回看交易日数"),
    preset: str | None = Query(default=None, description="权重方案"),
):
    """真实模拟账户绩效归因 — Brinson + 风格因子 + 台账真实成本。

    与 /attribution 的区别：组合 = 真实账户持仓（市值权重），而非最新截面 top_k 等权；
    换手成本 = 台账真实费用（佣金/印花税/滑点），而非 walk-forward 估算。基准仍为全市场等权。
    """
    import numpy as np
    from pathlib import Path

    from app.backtest.factor import FactorBacktestService, FactorBatchConfig
    from app.strategy import paper
    from app.strategy.account_analytics import (
        fills_summary,
        holding_weights,
        nav_report,
        realized_cost_attribution,
    )
    from app.strategy.performance_attribution import (
        brinson_attribution,
        factor_attribution,
    )

    engine = _get_engine(request)
    store = getattr(getattr(engine, "repo", None), "store", None)
    data_dir = Path(store.data_dir) if store is not None else None

    if data_dir is None or paper.get_account(data_dir, account) is None:
        return {"account": account, "note": "模拟账户不存在，请先创建或指定正确账户"}

    holdings = holding_weights(data_dir, account)
    nav = nav_report(data_dir, account)
    cost = realized_cost_attribution(data_dir, account)
    fills = fills_summary(data_dir, account)

    if holdings["n_holdings"] == 0:
        return {
            "account": account,
            "note": "账户暂无持仓，无法做 Brinson/风格归因；成本与净值仍可查看",
            "cost": cost, "fills": fills, "nav": nav,
        }

    today = cn_today()
    start = today - timedelta(days=int(days * 2.5) + 60)
    names = _all_factor_names()
    config = FactorBatchConfig(
        factor_names=names, symbols=None, start=start, end=today, asset_type="stock",
    )
    panel = FactorBacktestService(engine)._load_factor_panel(config, names, warmup_bars=60)
    empty = {"account": account, "note": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty
    panel = _join_event_series(engine, panel)
    panel = _join_chip_series(engine, panel)
    ind_map = _load_industry_map(engine)
    if not ind_map.is_empty():
        panel = panel.join(ind_map, on="symbol", how="left")

    panel = panel.sort(["symbol", "date"]).with_columns([
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("ret"),
        (pl.col("close").shift(-1).over("symbol") / pl.col("close") - 1.0).alias("next_ret"),
    ])

    # 全市场区间收益 + 行业（基准）
    period = (
        panel.group_by("symbol")
        .agg([
            pl.col("industry").first().alias("industry"),
            ((pl.col("ret").fill_null(0.0) + 1.0).product() - 1.0).alias("period_ret"),
        ])
        .filter(pl.col("period_ret").is_not_null())
    )
    if period.height < 10:
        return empty

    # 组合 = 真实持仓（市值权重重新归一），与面板取交集
    wmap = {r["symbol"]: r["weight"] for r in holdings["rows"]}
    held_symbols = list(wmap)
    port = period.filter(pl.col("symbol").is_in(held_symbols))
    if port.height < 2:
        return {
            "account": account,
            "note": "持仓在因子面板中样本不足（<2），无法做 Brinson 归因",
            "cost": cost, "fills": fills, "nav": nav,
        }

    port_symbols = port["symbol"].to_list()
    port_weights = np.array([wmap.get(s, 0.0) for s in port_symbols], dtype=np.float64)
    port_weights = port_weights / port_weights.sum()

    brinson = brinson_attribution(
        port_weights,
        port["period_ret"].to_numpy(),
        port["industry"].fill_null("其他").to_list(),
        np.full(period.height, 1.0 / period.height),
        period["period_ret"].to_numpy(),
        period["industry"].fill_null("其他").to_list(),
    )

    # 风格因子归因：市值加权暴露 × 因子多空收益
    z_cols: list[str] = []
    factor_labels: list[str] = []
    for style, factors in STYLE_FACTORS:
        for f in factors:
            if f not in panel.columns:
                continue
            z = f"_z_{f}"
            base = (
                (pl.col(f) - pl.col(f).mean().over("date")) / pl.col(f).std().over("date")
            ).fill_nan(0.0).fill_null(0.0)
            if f in REVERSE_FACTORS:
                base = -base
            panel = panel.with_columns(base.clip(-3.0, 3.0).alias(z))
            z_cols.append(z)
            factor_labels.append(f)

    latest = panel["date"].max()
    port_cross = (
        panel.filter(pl.col("date") == latest)
        .unique(subset=["symbol"], keep="last")
        .filter(pl.col("symbol").is_in(port_symbols))
    )
    exposures: list[float] = []
    factor_cum: list[float] = []
    for z in z_cols:
        zmap = dict(zip(
            port_cross["symbol"].to_list(),
            port_cross[z].fill_null(0.0).to_list(),
            strict=False,
        ))
        exp = float(sum(wmap.get(s, 0.0) * zmap.get(s, 0.0) for s in port_symbols))
        exposures.append(exp)
        d = panel.select(["date", "next_ret", z]).with_columns([
            pl.col(z).rank(method="ordinal", descending=True).over("date").alias("_r"),
            pl.len().over("date").alias("_n"),
        ])
        top_ret = (
            d.filter(pl.col("_r") <= (pl.col("_n") * 0.2).floor())
            .group_by("date").agg(pl.col("next_ret").mean().alias("t"))
        )
        bot_ret = (
            d.filter(pl.col("_r") > (pl.col("_n") * 0.8).floor())
            .group_by("date").agg(pl.col("next_ret").mean().alias("b"))
        )
        j = top_ret.join(bot_ret, on="date", how="inner")
        cum = float(((j["t"] - j["b"]).fill_null(0.0) + 1.0).product() - 1.0) if j.height else 0.0
        factor_cum.append(cum)
    factor_rep = factor_attribution(
        np.asarray(exposures, dtype=np.float64),
        np.asarray(factor_cum, dtype=np.float64),
        factor_labels,
    ) if exposures else {}

    return {
        "account": account,
        "brinson": brinson,
        "factor": factor_rep,
        "cost": cost,
        "fills": fills,
        "nav": nav,
        "holdings": [
            {"symbol": r["symbol"], "weight": r["weight"], "market_value": r["market_value"]}
            for r in holdings["rows"]
        ],
        "params": {"account": account, "days": days, "preset": preset or DEFAULT_PRESET},
        "note": "组合=真实账户持仓(市值权重), 基准=全市场等权; 成本=台账真实费用(佣金/印花税/滑点)。",
    }


@router.get("/risk-control")
@singleflight("risk-control")
def factor_risk_control(
    request: Request,
    top_k: int = Query(default=30, ge=10, le=100, description="候选池大小"),
    days: int = Query(default=250, ge=120, le=750, description="回看交易日数"),
    preset: str | None = Query(default=None, description="权重方案"),
    confidence: float = Query(default=0.95, ge=0.90, le=0.99, description="VaR/CVaR 置信度"),
    max_single: float = Query(default=0.15, ge=0.05, le=0.50, description="单票仓位上限"),
    max_sector: float = Query(default=0.30, ge=0.10, le=0.60, description="行业仓位上限"),
    stop_loss_pct: float = Query(default=0.08, ge=0.02, le=0.30, description="固定止损比例"),
    take_profit_pct: float = Query(default=0.20, ge=0.05, le=0.50, description="移动止盈激活线"),
    trail_pct: float = Query(default=0.08, ge=0.02, le=0.30, description="跟踪回撤比例"),
    drawdown_threshold: float = Query(default=0.10, ge=0.05, le=0.30, description="回撤熔断阈值"),
):
    """组合级风控 — VaR/CVaR + 回撤熔断 + 仓位/流动性约束 + 止损止盈。

    组合 = 最新截面 top_k 等权 (评分选举入池)。返回:
      var_cvar: 历史法/参数法 VaR + CVaR (日频与年化)
      drawdown: 当前/最大回撤 + 熔断信号 + 建议敞口
      position_limits: 单票/行业仓位超限明细
      stop_take: 各持仓止损止盈触发状态
    """
    import numpy as np

    from app.strategy.portfolio_risk import (
        drawdown_circuit_breaker,
        position_limit_check,
        stop_take_trigger,
        var_cvar_report,
    )

    panel = _load_live_panel(request, days, preset)
    empty = {"var_cvar": {}, "drawdown": {}, "position_limits": {}, "stop_take": [],
             "params": {}, "note": "当前无可用因子数据"}
    if panel.is_empty() or "close" not in panel.columns:
        return empty

    inputs = _build_portfolio_inputs(panel, top_k)
    returns_matrix = inputs["returns_matrix"]
    candidates = inputs["candidates"]
    if returns_matrix.shape[0] < 30 or returns_matrix.shape[1] < 3:
        return {**empty, "note": "候选池样本不足"}

    # 等权组合日收益 + 净值
    port_ret = np.nanmean(returns_matrix, axis=1)
    nav = np.cumprod(1.0 + port_ret)

    # ── 1. VaR/CVaR ──
    var_cvar = var_cvar_report(port_ret, confidence)

    # ── 2. 回撤熔断 ──
    drawdown = drawdown_circuit_breaker(nav, drawdown_threshold)

    # ── 3. 仓位限额 (等权 + 行业) ──
    weights = np.full(len(candidates), 1.0 / len(candidates))
    ind_map = _load_industry_map(_get_engine(request))
    sector_map: dict[str, str] = {}
    if not ind_map.is_empty():
        sector_map = dict(zip(ind_map["symbol"].to_list(), ind_map["industry"].to_list(), strict=False))
    pos_limits = position_limit_check(weights, candidates, sector_map, max_single, max_sector)

    # ── 4. 止损止盈 (每只持仓: entry=区间首日 close, current=末日 close, hw=区间最高) ──
    close_wide = (
        panel.filter(pl.col("symbol").is_in(candidates))
        .select(["date", "symbol", "close"])
        .pivot(index="date", on="symbol", values="close")
        .sort("date")
    )
    name_map = _load_name_map(_get_engine(request))
    sym2name: dict[str, str] = {}
    if not name_map.is_empty():
        sym2name = dict(zip(name_map["symbol"].to_list(), name_map["name"].to_list(), strict=False))

    stop_take: list[dict] = []
    for c in candidates:
        if c not in close_wide.columns:
            continue
        closes = close_wide[c].drop_nulls().to_numpy()
        if closes.size < 2:
            continue
        entry = float(closes[0])
        current = float(closes[-1])
        hw = float(closes.max())
        rep = stop_take_trigger(entry, current, hw, stop_loss_pct, take_profit_pct, trail_pct)
        rep["symbol"] = c
        rep["name"] = sym2name.get(c, c)
        stop_take.append(rep)

    n_triggered = sum(1 for s in stop_take if s["action"] != "hold")

    return {
        "var_cvar": var_cvar,
        "drawdown": drawdown,
        "position_limits": pos_limits,
        "stop_take": stop_take,
        "n_holdings": len(candidates),
        "n_triggered": n_triggered,
        "params": {
            "top_k": top_k, "days": days, "preset": preset or DEFAULT_PRESET,
            "confidence": confidence, "max_single": max_single, "max_sector": max_sector,
            "stop_loss_pct": stop_loss_pct, "take_profit_pct": take_profit_pct,
            "trail_pct": trail_pct, "drawdown_threshold": drawdown_threshold,
        },
        "note": (
            "组合级风控: 历史/参数 VaR + CVaR、回撤熔断(建议敞口)、单票/行业仓位限额、"
            "各持仓固定止损/移动止盈/跟踪止损触发状态。组合=top_k 等权。"
        ),
    }


# ---------------------------------------------------------------------------
# Alpha101 因子库 (WorldQuant 101 Formulaic Alphas)
# ---------------------------------------------------------------------------
@router.get("/alpha101")
def alpha101_catalog():
    """Alpha101 因子元数据清单 (id/name/formula/needs_industry)。"""
    from app.strategy.alpha101 import alpha101_metadata

    return {"count": 101, "factors": alpha101_metadata()}


@router.get("/alpha101/values")
@singleflight("alpha101/values")
def alpha101_values(
    request: Request,
    factor_ids: str | None = Query(default=None, description="逗号分隔因子 id, 默认全部"),
    days: int = Query(default=300, ge=60, le=600, description="面板回看交易日数"),
    top_k: int = Query(default=0, ge=0, le=2000, description="按综合得分返回前 N (0=全部)"),
):
    """计算最新一期截面 Alpha101 因子值。

    加载基础价量面板 (open/high/low/close/volume/amount/turnover_rate) 并按需补算
    vwap/returns, 行业中性化因子 (19 个) 仅在存在行业归属时计算。每个因子给出原始值
    与截面 rank(0,1]; 综合得分 = 各因子截面 z-score 等权平均 (方向以 IC 诊断为准, 此处
    未翻转符号, 仅作因子暴露合成参考)。
    """
    from app.backtest.engine import history_load_start
    from app.strategy.alpha101 import (
        ALPHA101,
        compute_alpha101,
        alpha101_metadata,
    )

    ids: list[int] | None = None
    if factor_ids:
        ids = [int(x) for x in factor_ids.split(",") if x.strip().isdigit()]

    engine = _get_engine(request)
    today = cn_today()
    start = history_load_start(engine, today, "stock", bars=days, minimum_days=400)
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    panel = engine.load_panel(None, start, today, columns=cols, asset_type="stock")
    if panel.is_empty():
        return {"latest_date": None, "factors": [], "rows": []}

    panel = panel.sort(["symbol", "date"])

    # 行业归属 (行业中性化因子需要)
    industry_map = _load_industry_map(engine)
    if not industry_map.is_empty():
        panel = panel.join(industry_map, on="symbol", how="left")

    computed = compute_alpha101(panel, factor_ids=ids)
    factor_cols = [c for c in computed.columns if c.startswith("alpha101")]
    if not factor_cols:
        return {"latest_date": None, "factors": [], "rows": []}

    latest = computed.filter(pl.col("date") == pl.col("date").max())

    # 每个因子截面 rank(0,1] + z-score
    rank_exprs = [
        (pl.col(c).rank(method="average") / pl.len()).over("date").alias(f"{c}_rank")
        for c in factor_cols
    ]
    z_exprs = [
        ((pl.col(c) - pl.col(c).mean()) / pl.col(c).std(ddof=0)).over("date").alias(f"{c}_z")
        for c in factor_cols
    ]
    latest = latest.with_columns(rank_exprs + z_exprs)

    # 综合得分 = 各因子 z-score 等权平均
    z_cols = [f"{c}_z" for c in factor_cols]
    if z_cols:
        latest = latest.with_columns(pl.mean_horizontal(z_cols).alias("score"))

    name_map = _load_name_map(engine)
    if not name_map.is_empty():
        latest = latest.join(name_map.select(["symbol", "name"]), on="symbol", how="left")
    if "name" not in latest.columns:
        latest = latest.with_columns(pl.col("symbol").alias("name"))

    latest = latest.sort("score", descending=True, nulls_last=True)
    if top_k and top_k > 0:
        latest = latest.head(top_k)

    factor_meta = {f["name"]: f for f in alpha101_metadata() if f["name"] in factor_cols}
    rows = []
    for row in latest.iter_rows(named=True):
        vals = {c: row[c] for c in factor_cols}
        ranks = {c: row[f"{c}_rank"] for c in factor_cols}
        rows.append({
            "symbol": row["symbol"],
            "name": row["name"],
            "industry": row.get("industry"),
            "score": row.get("score"),
            "values": vals,
            "ranks": ranks,
        })

    return {
        "latest_date": str(latest["date"][0]) if latest.height else None,
        "factors": [factor_meta[c] for c in factor_cols],
        "rows": rows,
        "note": "values=因子原始值(行业因子已中性化); ranks=截面百分位(0,1]; score=各因子截面z-score等权平均(方向未定,仅作暴露合成参考)。",
    }


@router.get("/alpha101/ic")
@singleflight("alpha101/ic")
def alpha101_ic(
    request: Request,
    days: int = Query(default=250, ge=60, le=750, description="回看交易日数"),
    factor_ids: str | None = Query(default=None, description="逗号分隔因子 id 或 name (如 1,2,3 或 alpha101_001), 默认全部 101 个"),
):
    """Alpha101 因子 IC/IR 诊断：逐因子算逐日截面 Pearson IC = corr(factor_t, next_ret)。

    Alpha101 走独立节点树引擎 (不走 registry DSL), 无法复用 /ic/factors 的因子面板,
    故单独端点分批计算 (每批 15 个因子, 算完即释放因子列以控制内存)。统计口径与
    /ic/factors 完全一致: ic_mean/ic_std/ic_ir/ic_pos/obs, 附 t=IR·√n 正态近似双边
    p 值 + Holm(FWER)/BH(FDR) 多重检验校正。行业中性化因子 (19 个) 仅在面板含行业
    归属时计算, 否则 obs=0。
    """
    import numpy as np
    from app.backtest.engine import history_load_start
    from app.strategy.alpha101 import ALPHA101, compute_alpha101, alpha101_metadata
    from app.strategy.stat_tests import benjamini_hochberg, holm_correction, ic_t_test

    # factor_ids 兼容两种写法: 纯数字 id (1/2/...) 或 name (alpha101_001/...)
    ids: list[int] | None = None
    if factor_ids:
        parsed: list[int] = []
        for x in factor_ids.split(","):
            x = x.strip()
            if not x:
                continue
            if x.isdigit():
                parsed.append(int(x))
            elif x.startswith("alpha101_") and x.split("_")[-1].isdigit():
                parsed.append(int(x.split("_")[-1]))
        if parsed:
            ids = parsed

    meta = {f["id"]: f for f in alpha101_metadata()}
    target = sorted(ALPHA101) if ids is None else [i for i in sorted(ALPHA101) if i in ids]

    engine = _get_engine(request)
    today = cn_today()
    start = history_load_start(engine, today, "stock", bars=days, minimum_days=400)
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    panel = engine.load_panel(None, start, today, columns=cols, asset_type="stock")
    if panel.is_empty():
        return {"days": 0, "factors": [], "note": "面板为空, 无可用数据。"}

    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )

    industry_map = _load_industry_map(engine)
    if not industry_map.is_empty():
        panel = panel.join(industry_map, on="symbol", how="left")
    has_industry = "industry" in panel.columns

    base_cols = ["symbol", "date", "next_ret", "open", "high", "low", "close",
                 "volume", "amount", "turnover_rate"]
    if has_industry:
        base_cols.append("industry")

    def _ic_expr(col: str) -> pl.Expr:
        dx = pl.col(col) - pl.col(col).mean()
        dy = pl.col("next_ret") - pl.col("next_ret").mean()
        cov = (dx * dy).mean()
        vx = (dx * dx).mean()
        vy = (dy * dy).mean()
        return cov / (vx.sqrt() * vy.sqrt())

    recs: dict[int, dict] = {}
    batch = 15
    for i in range(0, len(target), batch):
        chunk = target[i:i + batch]
        sub = panel.select(base_cols)
        out = compute_alpha101(sub, factor_ids=chunk)
        for c in out.columns:
            if not c.startswith("alpha101"):
                continue
            fid = int(c.split("_")[-1])
            ic = (
                out.filter(pl.col("next_ret").is_not_null() & pl.col(c).is_not_null())
                .group_by("date")
                .agg(_ic_expr(c).alias("ic"))
                .sort("date")
                .drop_nulls(subset=["ic"])
            )
            series = ic["ic"].to_numpy()
            series = series[np.isfinite(series)]
            rec: dict = {"obs": int(series.size)}
            if series.size < 20:
                rec.update({"ic_mean": None, "ic_std": None, "ic_ir": None, "ic_pos": None,
                            "t_stat": None, "p_value": None})
            else:
                m = float(np.mean(series))
                s = float(np.std(series, ddof=1))
                ir = m / s if s > 1e-12 else 0.0
                tt = ic_t_test(series)
                rec.update({
                    "ic_mean": round(m, 6),
                    "ic_std": round(s, 6),
                    "ic_ir": round(ir, 6),
                    "ic_pos": round(float((series > 0).mean()), 4),
                    "t_stat": round(tt["t_stat"], 4) if tt["t_stat"] is not None else None,
                    "p_value": round(tt["p_value"], 6) if tt["p_value"] is not None else None,
                })
            recs[fid] = rec

    # 依 target 顺序产出结果 + 收集 p 值做多重检验校正
    out_list: list[dict] = []
    p_list: list[float | None] = []
    for fid in target:
        m = meta.get(fid)
        name = m["name"] if m else f"alpha101_{fid:03d}"
        formula = m["formula"] if m else ""
        needs_industry = bool(m and m["needs_industry"])
        rec = recs.get(fid)
        if rec is None:
            out_list.append({
                "id": fid, "name": name, "formula": formula, "needs_industry": needs_industry,
                "obs": 0, "ic_mean": None, "ic_std": None, "ic_ir": None, "ic_pos": None,
                "t_stat": None, "p_value": None, "p_holm": None, "p_bh": None, "significant": None,
            })
            p_list.append(None)
            continue
        out_list.append({
            "id": fid, "name": name, "formula": formula, "needs_industry": needs_industry,
            **rec, "p_holm": None, "p_bh": None, "significant": None,
        })
        p_list.append(rec.get("p_value"))

    valid_idx = [i for i, p in enumerate(p_list) if p is not None]
    if valid_idx:
        p_arr = np.array([p_list[i] for i in valid_idx], dtype=np.float64)
        holm = holm_correction(p_arr)
        bh = benjamini_hochberg(p_arr)
        for k, idx in enumerate(valid_idx):
            out_list[idx]["p_holm"] = round(float(holm[k]), 6)
            out_list[idx]["p_bh"] = round(float(bh[k]), 6)
            out_list[idx]["significant"] = bool(holm[k] < 0.05)

    # 按 |IC_IR| 降序 (None 排最后), 便于一眼看到有效因子
    out_list.sort(key=lambda r: (r["ic_ir"] is None, -(r["ic_ir"] or 0.0)))

    n_days = int(panel.select("date").unique().height)
    return {
        "days": n_days,
        "factors": out_list,
        "note": "Alpha101 逐因子 IC 诊断: t=IR·√n 正态近似双边 p 值; p_holm=Holm-Bonferroni(FWER)、p_bh=Benjamini-Hochberg(FDR) 多重检验校正; significant=Holm 校正后 p<0.05。行业中性化因子(19个)在无行业归属时 obs=0。",
    }


# α101 每日排行结果缓存：键 (days, quantile) -> {"as_of": 面板最新日期, "payload": 结果 dict}。
# 排行重算约 263s, 且同一交易日内结果稳定 (面板不变), 故按面板最新日期 (as_of) 缓存；
# 数据未更新时同日后续请求秒回, 避免 automation 反复全量重算触发超时。
_ALPHA101_RANK_CACHE: dict[tuple[int, float], dict] = {}
_ALPHA101_RANK_LOCK = threading.Lock()

# 单飞 (single-flight) 锁: 同一 (days, quantile) 同一时刻只允许一个请求在重算, 其余阻塞等待
# 复用其结果。用于根治「并发多个 rank 请求 + 财务同步」触发的 polars 并发死锁 (0 CPU 永久挂起)。
_ALPHA101_RANK_LOCKS: dict[tuple[int, float], threading.Lock] = {}
_ALPHA101_RANK_LOCKS_GUARD = threading.Lock()


def _rank_singleflight_lock(key: tuple[int, float]) -> threading.Lock:
    """惰性获取某 key 的单飞锁 (字典本身用独立 guard 锁保护, 避免竞态创建)。"""
    with _ALPHA101_RANK_LOCKS_GUARD:
        lock = _ALPHA101_RANK_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ALPHA101_RANK_LOCKS[key] = lock
        return lock


# ── rank 磁盘缓存 ──────────────────────────────────────────────────────────
# 内存缓存 (_ALPHA101_RANK_CACHE) 进程重启即清零, 而冷计算单发 200~350s (且常被
# 财务同步抢 CPU 拖到 300s+)。为让「第二次加载」(含重启后) 真正秒回, 把结果同时
# 落盘 JSON: 命中检查时内存 miss 后回退读盘, 进程重启也不再重算。
# 文件名含 (days, quantile) 请求参数; 内容含 as_of (面板最新日期) 与 payload。
_log = logging.getLogger(__name__)


def _rank_cache_dir(data_dir):
    if data_dir is None:
        return None
    return data_dir / "alpha101_rank"


def _rank_cache_path(data_dir, days: int, quantile: float):
    d = _rank_cache_dir(data_dir)
    if d is None:
        return None
    # quantile 取紧凑十进制 (0.2 -> "0.2", 0.25 -> "0.25"), 避免浮点噪声进文件名
    q = f"{quantile:g}"
    return d / f"rank_{days}_{q}.json"


def _rank_cache_load(data_dir, days: int, quantile: float):
    p = _rank_cache_path(data_dir, days, quantile)
    if p is None or not p.exists():
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def _rank_cache_save(data_dir, days: int, quantile: float, as_of: str, payload: dict) -> None:
    p = _rank_cache_path(data_dir, days, quantile)
    if p is None:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"as_of": as_of, "payload": payload}, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception as e:  # noqa: BLE001
        _log.warning("alpha101 rank 磁盘缓存写入失败: %s", e)


def _rank_cache_hit(data_dir, days: int, quantile: float, as_of) -> dict | None:
    """内存 miss 后回退读盘; 命中返回 payload (dict), 否则 None。as_of 用日期前10位比较。"""
    if data_dir is None:
        return None
    disk = _rank_cache_load(data_dir, days, quantile)
    if not disk:
        return None
    cached_as_of = str(disk.get("as_of") or "")
    if cached_as_of[:10] and cached_as_of[:10] == str(as_of or "")[:10]:
        payload = disk.get("payload")
        if isinstance(payload, dict):
            return dict(payload)
    return None



@router.get("/alpha101/rank")
def alpha101_rank(
    request: Request,
    days: int = Query(default=250, ge=60, le=750, description="回看交易日数"),
    quantile: float = Query(default=0.2, ge=0.05, le=0.5, description="多空组合每侧分位占比 (默认各 20%)"),
    refresh: bool = Query(default=False, description="忽略缓存强制重算"),
):
    """Alpha101 每日灰度排行: 逐因子算「命中率 + 影响力」并按影响力降序排序。

    命中率两个口径 (用户要求两者都要):
      - ic_pos       : 逐日截面 Pearson IC 为正的占比 (因子方向命中率)
      - ls_win_rate  : 方向对齐后多头组跑赢空头组的期数占比 (多空组合胜率)
    影响力口径 (用户要求多空累计收益):
      - ls_cum_return : 方向对齐后多空组合 (每期多头组-空头组等权次日收益差) 的几何累计收益
    附 ic_mean / ic_ir / ls_mean_spread 作参考。direction = sign(ic_mean) 对齐因子方向
    (1=看多因子值大侧 / -1=反向看多因子值小侧), 行业中性化因子(19个)在无行业归属时 obs=0。
    计算复用 /alpha101/ic 的分批物化 + 逐日 IC 逻辑, 额外在每个因子列上做逐日分位分组
    求多空收益差, 全程 polars 向量化, 不落盘。

    单飞保护: 同一 (days, quantile) 并发请求串行化 —— 第一个算, 其余阻塞等待复用缓存结果,
    从根源上杜绝「并发 rank + 财务同步」触发的 polars 并发死锁 (0 CPU 永久挂起)。
    """
    key = (days, quantile)
    lock = _rank_singleflight_lock(key)
    lock.acquire()
    try:
        return _alpha101_rank_compute(request, days, quantile, refresh)
    finally:
        lock.release()


def _alpha101_rank_compute(request: Request, days: int, quantile: float, refresh: bool):
    """rank 计算体 (在单飞锁内执行) — 从 request 取 engine 后委托给核心计算。"""
    engine = _get_engine(request)
    return _alpha101_rank_compute_engine(engine, days, quantile, refresh)


def _alpha101_rank_compute_engine(engine, days: int, quantile: float, refresh: bool):
    """rank 纯计算体 (engine 已就绪): 加载面板 → 查缓存 → 逐因子 IC + 多空收益 → 写缓存。

    不依赖 Request, 供 API 端点 (经 _alpha101_rank_compute) 与盘后管道预计算
    (precompute_alpha101_rank) 复用 —— pipeline 里直接用 BacktestEngine(repo) 调用。
    """
    import numpy as np
    from app.backtest.engine import history_load_start
    from app.strategy.alpha101 import ALPHA101, compute_alpha101, alpha101_metadata

    meta = {f["id"]: f for f in alpha101_metadata()}
    target = sorted(ALPHA101)

    today = cn_today()

    # ── 缓存命中检查提前到 load_panel 之前 ──
    # 用 kline_daily 最新分区日期作 as_of (仅遍历目录名, 毫秒级), 命中则直接返回,
    # 完全跳过「加载 145 万行面板 + 101 因子全量重算」(后者单发约 260s)。
    # 这是「第二次加载秒回」的关键: 此前缓存检查放在 load_panel 之后, 每次请求都要
    # 先加载全量面板才判断缓存, 导致缓存形同虚设、第二次依旧很慢。
    if not refresh:
        data_dir = _data_dir(engine)
        kline_latest = _latest_partition_date(data_dir, "kline_daily")
        if kline_latest is not None:
            as_of_fast = kline_latest.isoformat()
            with _ALPHA101_RANK_LOCK:
                cached = _ALPHA101_RANK_CACHE.get((days, quantile))
            if cached and cached.get("as_of") == as_of_fast:
                payload = dict(cached["payload"])
                payload["cached"] = True
                return payload
            # 内存 miss → 回退读盘: 进程重启后内存缓存清空, 但磁盘缓存仍在,
            # 命中则直接秒回, 完全跳过 145 万行面板加载 + 101 因子全量重算。
            disk = _rank_cache_hit(data_dir, days, quantile, as_of_fast)
            if disk is not None:
                disk["cached"] = True
                return disk

    start = history_load_start(engine, today, "stock", bars=days, minimum_days=400)
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    panel = engine.load_panel(None, start, today, columns=cols, asset_type="stock")
    if panel.is_empty():
        return {"days": 0, "as_of": None, "quantile": quantile, "factors": [], "note": "面板为空, 无可用数据。"}

    # 缓存命中: 同 (days, quantile) 且面板最新日期未变 → 直接返回上次结果 (含 cached 标记)
    panel_max = str(panel["date"].max()) if panel.height else None
    if not refresh:
        with _ALPHA101_RANK_LOCK:
            cached = _ALPHA101_RANK_CACHE.get((days, quantile))
        if cached and cached.get("as_of") == panel_max:
            payload = dict(cached["payload"])
            payload["cached"] = True
            return payload
        # 内存 miss → 回退读盘 (此处用面板最新日期作 as_of, 兜底早检因日期格式
        # 差异未命中、但面板已加载的场景)。
        disk = _rank_cache_hit(_data_dir(engine), days, quantile, panel_max)
        if disk is not None:
            disk["cached"] = True
            return disk


    panel = panel.sort(["symbol", "date"]).with_columns(
        (pl.col("close").shift(-1) / pl.col("close") - 1).over("symbol").alias("next_ret")
    )

    industry_map = _load_industry_map(engine)
    if not industry_map.is_empty():
        panel = panel.join(industry_map, on="symbol", how="left")
    has_industry = "industry" in panel.columns

    base_cols = ["symbol", "date", "next_ret", "open", "high", "low", "close",
                 "volume", "amount", "turnover_rate"]
    if has_industry:
        base_cols.append("industry")

    def _ic_expr(col: str) -> pl.Expr:
        dx = pl.col(col) - pl.col(col).mean()
        dy = pl.col("next_ret") - pl.col("next_ret").mean()
        cov = (dx * dy).mean()
        vx = (dx * dx).mean()
        vy = (dy * dy).mean()
        return cov / (vx.sqrt() * vy.sqrt())

    def _ls_spread(frame: pl.DataFrame, col: str, direction: int, q: float) -> np.ndarray | None:
        """逐日多空组合收益差 (方向对齐后): 多头组=因子值"高"侧 (direction=1) 或"低"侧 (direction=-1)。"""
        sub = frame.select(["date", "next_ret", col]).filter(
            pl.col(col).is_not_null() & pl.col("next_ret").is_not_null()
        )
        if sub.height == 0:
            return None
        # rank 方向按 factor 方向翻转, 使"多头侧"永远 rank 最小
        sub = sub.with_columns([
            pl.col(col).rank(method="average", descending=direction > 0).over("date").alias("_rk"),
            pl.len().over("date").alias("_n"),
        ]).with_columns([
            pl.when(pl.col("_rk") <= pl.col("_n") * q).then(pl.col("next_ret")).otherwise(None).alias("_long_ret"),
            pl.when(pl.col("_rk") > pl.col("_n") * (1.0 - q)).then(pl.col("next_ret")).otherwise(None).alias("_short_ret"),
        ])
        daily = sub.group_by("date").agg([
            pl.col("_long_ret").mean().alias("long_ret"),
            pl.col("_short_ret").mean().alias("short_ret"),
        ]).filter(pl.col("long_ret").is_not_null() & pl.col("short_ret").is_not_null())
        if daily.height == 0:
            return None
        return (daily["long_ret"] - daily["short_ret"]).to_numpy()

    out_list: list[dict] = []
    batch = 15
    for i in range(0, len(target), batch):
        chunk = target[i:i + batch]
        sub = panel.select(base_cols)
        out = compute_alpha101(sub, factor_ids=chunk)
        for c in out.columns:
            if not c.startswith("alpha101"):
                continue
            fid = int(c.split("_")[-1])
            m = meta.get(fid)
            name = m["name"] if m else f"alpha101_{fid:03d}"
            desc = m.get("description", "") if m else ""
            formula = m["formula"] if m else ""
            needs_industry = bool(m and m["needs_industry"])

            ic = (
                out.filter(pl.col("next_ret").is_not_null() & pl.col(c).is_not_null())
                .group_by("date")
                .agg(_ic_expr(c).alias("ic"))
                .sort("date")
                .drop_nulls(subset=["ic"])
            )
            series = ic["ic"].to_numpy()
            series = series[np.isfinite(series)]
            obs = int(series.size)

            rec: dict = {
                "id": fid, "name": name, "label": name.replace("alpha101", "α101", 1),
                "description": desc, "formula": formula, "needs_industry": needs_industry,
                "obs": obs, "ic_mean": None, "ic_ir": None, "ic_pos": None, "direction": None,
                "ls_win_rate": None, "ls_mean_spread": None, "ls_cum_return": None,
            }
            if obs >= 20:
                m_mean = float(np.mean(series))
                s_std = float(np.std(series, ddof=1))
                rec.update({
                    "ic_mean": round(m_mean, 6),
                    "ic_ir": round(m_mean / s_std, 6) if s_std > 1e-12 else 0.0,
                    "ic_pos": round(float((series > 0).mean()), 4),
                    "direction": 1 if m_mean >= 0 else -1,
                })
            direction = rec["direction"]
            if direction is not None:
                spread = _ls_spread(out, c, direction, quantile)
                if spread is not None:
                    spread = spread[np.isfinite(spread)]
                    if spread.size >= 20:
                        rec.update({
                            "ls_win_rate": round(float((spread > 0).mean()), 4),
                            "ls_mean_spread": round(float(np.mean(spread)), 6),
                            "ls_cum_return": round(float(np.prod(1.0 + spread) - 1.0), 6),
                        })
            out_list.append(rec)

    # 按影响力 (多空累计收益) 降序, None 排最后
    out_list.sort(key=lambda r: (r["ls_cum_return"] is None, -(r["ls_cum_return"] or 0.0)))

    as_of = str(panel["date"].max()) if panel.height else None
    result = {
        "days": int(panel.select("date").unique().height),
        "as_of": as_of,
        "quantile": quantile,
        "factors": out_list,
        "cached": False,
        "note": "命中率=IC方向占比(ic_pos)+多空胜率(ls_win_rate); 影响力=方向对齐后多空组合几何累计收益(ls_cum_return)。direction=sign(ic_mean) 对齐因子方向(1看多/-1反向)。quantile 为每侧分位占比。",
    }
    with _ALPHA101_RANK_LOCK:
        _ALPHA101_RANK_CACHE[(days, quantile)] = {"as_of": as_of, "payload": result}
    # 同步落盘: 进程重启后内存缓存清空, 但磁盘缓存仍在, 第二次加载(含重启后) 直接秒回。
    _rank_cache_save(_data_dir(engine), days, quantile, as_of, result)
    return result


def precompute_alpha101_rank(engine, days: int = 250, quantile: float = 0.2) -> dict:
    """盘后管道预热: 预计算 α101 排行并落盘, 让次日首次访问直接命中磁盘缓存秒回。

    由 daily_pipeline 在日K/enriched 同步完成后调用 (refresh=True 强制重算当日);
    计算量等同一次冷请求 (200~350s), 但发生在盘后, 不占用盘中交互等待。
    软失败由调用方兜底, 不影响主管道。
    """
    return _alpha101_rank_compute_engine(engine, days, quantile, refresh=True)


@router.get("/alpha101/screen")
def alpha101_screen(
    request: Request,
    factor_id: int = Query(..., ge=1, le=101, description="α101 因子 id (1-101)"),
    direction: int = Query(default=1, ge=-1, le=1, description="因子方向: 1=看多因子值大侧, -1=看多因子值小侧(反向)"),
    top_k: int = Query(default=50, ge=1, le=500, description="返回适配个股数"),
    days: int = Query(default=300, ge=60, le=600, description="面板回看交易日数"),
    industry: str | None = Query(default=None, description="可选: 按同花顺行业过滤"),
    board: str | None = Query(default=None, description="可选: 板块过滤 cyb=创业板 / kcb=科创板 / sha=沪A(主板) / sza=深A(主板)"),
):
    """α101 因子筛股: 计算指定因子最新截面值, 按方向返回最适配的 top_k 只个股。

    与 /alpha101/rank 的 direction 语义一致 (1=看多因子值大侧 / -1=反向看多因子值小侧),
    但只算单个因子、只取最新一期截面, 因此速度快得多 (毫秒~秒级)。返回每只个股的因子
    原始值、方向对齐后的截面百分位 rank(0,1] (1=最适配) 与 z-score。行业中性化因子
    (19 个) 在无行业归属时跳过并返回空。
    """
    from app.backtest.engine import history_load_start
    from app.strategy.alpha101 import ALPHA101, compute_alpha101, alpha101_metadata

    if direction not in (1, -1):
        raise HTTPException(status_code=400, detail="direction 必须为 1 或 -1")

    meta = {f["id"]: f for f in alpha101_metadata()}
    fm = meta.get(factor_id)
    if fm is None:
        raise HTTPException(status_code=404, detail=f"α101 因子 {factor_id} 不存在")

    engine = _get_engine(request)
    today = cn_today()
    start = history_load_start(engine, today, "stock", bars=days, minimum_days=400)
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    panel = engine.load_panel(None, start, today, columns=cols, asset_type="stock")
    if panel.is_empty():
        return {"factor": fm, "direction": direction, "latest_date": None, "total": 0, "rows": []}

    panel = panel.sort(["symbol", "date"])

    industry_map = _load_industry_map(engine)
    if not industry_map.is_empty():
        panel = panel.join(industry_map, on="symbol", how="left")

    computed = compute_alpha101(panel, factor_ids=[factor_id])
    col = f"alpha101_{factor_id:03d}"
    if col not in computed.columns:
        return {
            "factor": fm, "direction": direction, "latest_date": None, "total": 0, "rows": [],
            "note": "该因子无可用计算值 (行业中性化因子缺行业归属时会跳过)。",
        }

    latest = computed.filter(pl.col("date") == pl.col("date").max()).filter(pl.col(col).is_not_null())

    # 方向对齐后的截面百分位 rank(0,1] (1=最适配) + z-score
    latest = latest.with_columns([
        pl.col(col).rank(method="average", descending=direction > 0).over("date").alias("_rk"),
        pl.len().over("date").alias("_n"),
        ((pl.col(col) - pl.col(col).mean()) / pl.col(col).std(ddof=0)).over("date").alias("zscore"),
    ]).with_columns((pl.col("_rk") / pl.col("_n")).alias("rank"))

    if industry:
        latest = latest.filter(pl.col("industry") == industry)

    if board:
        b = board.lower()
        sym = pl.col("symbol").str.to_uppercase()
        if b == "cyb":
            # 创业板: 300/301 开头 (深交所)
            mask = sym.str.starts_with("300") | sym.str.starts_with("301")
        elif b == "kcb":
            # 科创板: 688 开头 (上交所)
            mask = sym.str.starts_with("688")
        elif b == "sha":
            # 沪A: 上交所主板 (600/601/603/605), 不含科创板 688
            mask = sym.str.ends_with(".SH") & ~sym.str.starts_with("688")
        elif b == "sza":
            # 深A: 深交所主板 (000/001/002/003), 不含创业板
            mask = sym.str.ends_with(".SZ") & ~(sym.str.starts_with("300") | sym.str.starts_with("301"))
        elif b == "all":
            mask = None
        else:
            raise HTTPException(status_code=400, detail="board 必须为 cyb(创业板)/kcb(科创板)/sha(沪A)/sza(深A)")
        if mask is not None:
            latest = latest.filter(mask)

    latest = latest.sort("_rk")

    name_map = _load_name_map(engine)
    if not name_map.is_empty():
        latest = latest.join(name_map.select(["symbol", "name"]), on="symbol", how="left")
    if "name" not in latest.columns:
        latest = latest.with_columns(pl.col("symbol").alias("name"))

    total = latest.height
    latest = latest.head(top_k)

    rows = []
    for row in latest.iter_rows(named=True):
        rows.append({
            "symbol": row["symbol"],
            "name": row["name"],
            "industry": row.get("industry"),
            "factor_value": row[col],
            "rank": round(float(row["rank"]), 6),
            "zscore": round(float(row["zscore"]), 6) if row["zscore"] is not None else None,
        })

    return {
        "factor": fm,
        "direction": direction,
        "latest_date": str(latest["date"][0]) if latest.height else None,
        "total": total,
        "rows": rows,
        "note": "rank=方向对齐后的截面百分位(0,1], 1 表示该因子下最适配; zscore=因子原始值截面 z-score。",
    }


# ---------------------------------------------------------------------------
# Alpha191 因子库 (GTJA 191 短周期价量因子)
# ---------------------------------------------------------------------------
@router.get("/alpha191")
def alpha191_catalog():
    """Alpha191 因子元数据清单 (id/name/formula/direction/stub)。"""
    from app.strategy.alpha191 import alpha191_metadata

    return {"count": 191, "factors": alpha191_metadata()}


@router.get("/alpha191/values")
@singleflight("alpha191/values")
def alpha191_values(
    request: Request,
    factor_ids: str | None = Query(default=None, description="逗号分隔因子 id, 默认全部 (stub #30 跳过)"),
    days: int = Query(default=300, ge=60, le=600, description="面板回看交易日数"),
    top_k: int = Query(default=0, ge=0, le=2000, description="按综合得分返回前 N (0=全部)"),
):
    """计算最新一期截面 Alpha191 因子值。

    加载基础价量面板并按需补算 vwap/returns, 计算全部非 stub 因子。每个因子给出原始值、
    截面 rank(0,1] 与截面 z-score; 综合得分 = 各因子**方向对齐后**的截面 z-score 等权平均
    (reverse 因子取负号), 即 score 越高组合预期越优。
    """
    from app.backtest.engine import history_load_start
    from app.strategy.alpha191 import (
        ALPHA191,
        _STUB,
        alpha191_metadata,
        compute_alpha191,
    )

    ids: list[int] | None = None
    if factor_ids:
        ids = [int(x) for x in factor_ids.split(",") if x.strip().isdigit()]
        ids = [i for i in ids if i in ALPHA191 and i not in _STUB]

    engine = _get_engine(request)
    today = cn_today()
    start = history_load_start(engine, today, "stock", bars=days, minimum_days=400)
    cols = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    panel = engine.load_panel(None, start, today, columns=cols, asset_type="stock")
    if panel.is_empty():
        return {"latest_date": None, "factors": [], "rows": []}

    panel = panel.sort(["symbol", "date"])
    computed = compute_alpha191(panel, factor_ids=ids)
    factor_cols = [c for c in computed.columns if c.startswith("alpha191")]
    if not factor_cols:
        return {"latest_date": None, "factors": [], "rows": []}

    latest = computed.filter(pl.col("date") == pl.col("date").max())

    rank_exprs = [
        (pl.col(c).rank(method="average") / pl.len()).over("date").alias(f"{c}_rank")
        for c in factor_cols
    ]
    z_exprs = [
        ((pl.col(c) - pl.col(c).mean()) / pl.col(c).std(ddof=0)).over("date").alias(f"{c}_z")
        for c in factor_cols
    ]
    latest = latest.with_columns(rank_exprs + z_exprs)

    # 方向对齐 (reverse 取负) 后等权平均
    dir_map = {f["name"]: f["direction"] for f in alpha191_metadata()}
    aligned = [
        (pl.col(f"{c}_z") * (1.0 if dir_map.get(c) == "normal" else -1.0)).alias(f"{c}_za")
        for c in factor_cols
    ]
    latest = latest.with_columns(aligned)
    za_cols = [f"{c}_za" for c in factor_cols]
    latest = latest.with_columns(pl.mean_horizontal(za_cols).alias("score"))

    name_map = _load_name_map(engine)
    if not name_map.is_empty():
        latest = latest.join(name_map.select(["symbol", "name"]), on="symbol", how="left")
    if "name" not in latest.columns:
        latest = latest.with_columns(pl.col("symbol").alias("name"))

    latest = latest.sort("score", descending=True, nulls_last=True)
    if top_k and top_k > 0:
        latest = latest.head(top_k)

    factor_meta = {f["name"]: f for f in alpha191_metadata() if f["name"] in factor_cols}
    rows = []
    for row in latest.iter_rows(named=True):
        vals = {c: row[c] for c in factor_cols}
        ranks = {c: row[f"{c}_rank"] for c in factor_cols}
        rows.append({
            "symbol": row["symbol"],
            "name": row["name"],
            "score": row.get("score"),
            "values": vals,
            "ranks": ranks,
        })

    return {
        "latest_date": str(latest["date"][0]) if latest.height else None,
        "factors": [factor_meta[c] for c in factor_cols],
        "rows": rows,
        "note": "values=因子原始值; ranks=截面百分位(0,1]; direction 已按全市场 next_ret IC 实证校准(82 因子翻转, 见 declared_direction/calibrated); score=方向对齐后(reverse 取负)截面z-score等权平均, 越高预期越优。",
    }


# ---------------------------------------------------------------------------
# 股吧人气指标因子库 (东财人气榜 + 股吧散户情绪)
# ---------------------------------------------------------------------------
@router.get("/guba")
def guba_catalog():
    """股吧人气指标因子元数据清单 (name/label/formula/direction/description)。"""
    from app.strategy.guba_sentiment import guba_metadata

    return {"count": 6, "factors": guba_metadata()}


@router.get("/guba/values")
def guba_values(
    request: Request,
    factor_names: str | None = Query(default=None, description="逗号分隔因子名, 默认全部 6 个"),
    symbols: str | None = Query(default=None, description="逗号分隔股票池 (可选, 缺失填中性 rank)"),
    top_k: int = Query(default=0, ge=0, le=2000, description="按热度分返回前 N (0=全部)"),
):
    """读取当日股吧人气指标截面 (snapshot, 无历史序列)。

    数据源: ext_hot_rank (人气榜) + ext_guba_sentiment (股吧情绪)。每因子返回原始值
    与截面 rank(0,1] (缺失填中性 0.5)。综合热度 = 各因子 rank 等权平均。
    """
    from app.strategy.guba_sentiment import compute_guba_cross, guba_metadata

    names: list[str] | None = None
    if factor_names:
        names = [x.strip() for x in factor_names.split(",") if x.strip()]

    syms: list[str] | None = None
    if symbols:
        syms = [x.strip() for x in symbols.split(",") if x.strip()]

    engine = _get_engine(request)
    data_dir = getattr(getattr(engine, "repo", None), "store", None)
    data_dir = getattr(data_dir, "data_dir", None)
    if data_dir is None:
        return {"count": 0, "factors": [], "rows": [], "note": "数据目录不可用"}

    frame = compute_guba_cross(data_dir, symbols=syms, factor_names=names)
    if frame.is_empty():
        return {"count": 0, "factors": [], "rows": []}

    all_names = [f["name"] for f in guba_metadata()]
    present = [n for n in all_names if n in frame.columns]

    # 综合热度 = 各因子 rank 等权平均
    rank_cols = [f"{n}_rank" for n in present]
    frame = frame.with_columns(pl.mean_horizontal(rank_cols).alias("score"))

    name_map = _load_name_map(engine)
    if not name_map.is_empty():
        frame = frame.join(name_map.select(["symbol", "name"]), on="symbol", how="left")
    if "name" not in frame.columns:
        frame = frame.with_columns(pl.col("symbol").alias("name"))

    frame = frame.sort("score", descending=True, nulls_last=True)
    if top_k and top_k > 0:
        frame = frame.head(top_k)

    meta = {f["name"]: f for f in guba_metadata() if f["name"] in present}
    rows = []
    for row in frame.iter_rows(named=True):
        vals = {n: row[n] for n in present}
        ranks = {n: row[f"{n}_rank"] for n in present}
        rows.append({
            "symbol": row["symbol"],
            "name": row["name"],
            "score": row.get("score"),
            "values": vals,
            "ranks": ranks,
        })

    return {
        "count": len(rows),
        "factors": [meta[n] for n in present],
        "rows": rows,
        "note": "股吧人气指标为 snapshot (当日截面, 无历史序列); values=原始值, ranks=截面百分位(0,1] 缺失填 0.5, score=各因子rank等权平均。",
    }


@router.get("/guba/history")
def guba_history_catalog():
    """股吧人气历史因子元数据清单 (全市场人气排名, timeseries, 4 因子)。"""
    from app.strategy.guba_sentiment import guba_history_metadata

    return {"count": 4, "factors": guba_history_metadata()}


@router.get("/guba/history/values")
def guba_history_values(
    request: Request,
    date: str | None = Query(default=None, description="目标交易日 YYYY-MM-DD (缺省=最新)"),
    top_k: int = Query(default=0, ge=0, le=2000, description="按热度分返回前 N (0=全部)"),
):
    """读取某交易日全市场人气排名截面 (timeseries)。

    数据源: ext_stock_rank_history (东财 emappdata getHisList/getHisProfileList 历史)。
    返回原始值 + 截面 rank(0,1]; guba_rank 越小越热, guba_hotness 越大越热。
    """
    from app.strategy.guba_sentiment import guba_history_metadata, load_guba_history

    engine = _get_engine(request)
    data_dir = getattr(getattr(engine, "repo", None), "store", None)
    data_dir = getattr(data_dir, "data_dir", None)
    if data_dir is None:
        return {"count": 0, "factors": [], "rows": [], "note": "数据目录不可用"}

    frame = load_guba_history(data_dir)
    if frame.is_empty():
        return {"count": 0, "factors": [], "rows": [], "note": "无人气排名历史数据 (先运行 backfill_stock_rank.py)"}

    target = date or frame["date"].max()
    sub = frame.filter(pl.col("date") == target)
    if sub.is_empty():
        return {"count": 0, "factors": [], "rows": [], "note": f"该日 {target} 无人气数据"}

    meta = {m["name"]: m for m in guba_history_metadata()}
    present = [m["name"] for m in guba_history_metadata() if m["name"] in sub.columns]

    # 截面 rank(0,1]
    n = sub.height
    rank_exprs = [
        pl.when(pl.col(c).is_null()).then(0.5)
        .otherwise(pl.col(c).rank(method="average") / n)
        .alias(f"{c}_rank")
        for c in present
    ]
    sub = sub.with_columns(rank_exprs)
    # 综合热度 = guba_hotness_rank (越大越热); 缺 guba_hotness 时用 -guba_rank_rank
    if "guba_hotness" in present:
        sub = sub.with_columns(pl.col("guba_hotness_rank").alias("score"))
    elif "guba_rank" in present:
        sub = sub.with_columns((1.0 - pl.col("guba_rank_rank")).alias("score"))
    else:
        sub = sub.with_columns(pl.lit(0.5).alias("score"))

    name_map = _load_name_map(engine)
    if not name_map.is_empty():
        sub = sub.join(name_map.select(["symbol", "name"]), on="symbol", how="left")
    if "name" not in sub.columns:
        sub = sub.with_columns(pl.col("symbol").alias("name"))

    sub = sub.sort("score", descending=True, nulls_last=True)
    if top_k and top_k > 0:
        sub = sub.head(top_k)

    rows = []
    for row in sub.iter_rows(named=True):
        rows.append({
            "symbol": row["symbol"],
            "name": row["name"],
            "date": target,
            "score": row.get("score"),
            "values": {c: row[c] for c in present},
            "ranks": {c: row[f"{c}_rank"] for c in present},
        })

    return {
        "count": len(rows),
        "date": target,
        "factors": [meta[c] for c in present],
        "rows": rows,
        "note": "全市场人气排名历史截面; guba_rank=全市场排名(越小越热), guba_hotness=热度分(越大越热), values=原始值, ranks=截面百分位(0,1] 缺失填0.5, score=综合热度rank。",
    }
