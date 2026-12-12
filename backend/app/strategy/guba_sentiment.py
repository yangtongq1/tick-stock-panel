"""股吧人气指标因子库 — 东财人气榜 + 股吧散户情绪 (舆情因子)。

数据源 (ext_data 快照表, snapshot 模式):
  - ext_hot_rank: 人气榜 (rank/rank_change/rank_change_hist/change_pct)
  - ext_guba_sentiment: 股吧散户情绪 (sentiment_score/bull_count/bear_count/post_count)

关键限制: 两者均为 snapshot (仅当日截面, 无历史时间序列), 因此只能做**当日横截面**
因子, 无法做历史 IC 回测 (by_date=True 时无序列 → IC 记为 null)。缺失 (未进榜/未抓取
成功) 的股票在截面层填中性 (rank 0.5), 不影响其余股票排序。

因子清单 (GUBA_FACTORS):
  guba_hot_rank          人气热度分 (101-rank)/100, rank 越小越热 (rank=1→1.0)
  guba_hot_rank_change   日排名变化 (正=关注度较昨日上升)
  guba_hot_rank_hist     较长周期排名变化 (正=关注度趋势上升)
  guba_hot_directional   带方向热度 = 热度强度 × 涨跌方向 (涨正跌负)
  guba_sentiment         股吧散户情绪分 (-1~1, 正=偏多 负=偏空)
  guba_bull_bear_ratio   多空比 (bull-bear)/(bull+bear)

字段约定: 输入 data_dir 为项目数据根目录 (含 ext_data/ 子目录)。
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import polars as pl

_FACTOR_PREFIX = "guba"

# (id, name, formula, direction, description)
# direction: normal=正向 (值越大越优), reverse=负向 (值越小越优)
_FACTORS: list[tuple[str, str, str, str]] = [
    ("guba_hot_rank", "人气热度分", "(101-rank)/100", "normal",
     "东方财富人气榜热度分, rank 越小越热 (rank=1→1.0, rank=100→0.01)"),
    ("guba_hot_rank_change", "日排名变化", "rank_change", "normal",
     "较昨日人气排名变化 (正=关注度上升)"),
    ("guba_hot_rank_hist", "长周期排名变化", "rank_change_hist", "normal",
     "较长周期人气排名变化 (正=关注度趋势上升)"),
    ("guba_hot_directional", "带方向热度", "hotness * sign(change_pct)", "normal",
     "热度强度 × 涨跌方向 (涨出来的热度算正、跌出来的热度算负)"),
    ("guba_sentiment", "股吧情绪分", "sentiment_score", "normal",
     "股吧散户情绪分 (-1~1, 正=偏多 负=偏空)"),
    ("guba_bull_bear_ratio", "多空比", "(bull-bear)/(bull+bear)", "normal",
     "股吧看多/看空帖数比 (-1~1, 正=看多占优)"),
]

# 方向映射
_DIRECTION: dict[str, str] = {f[0]: f[2] for f in _FACTORS}


def _build_catalog() -> dict[str, dict]:
    return {
        name: {
            "name": name,
            "label": label,
            "formula": formula,
            "direction": direction,
            "description": description,
        }
        for name, label, formula, direction, description in _FACTORS
    }


GUBA_FACTORS: dict[str, dict] = _build_catalog()


def guba_metadata() -> list[dict]:
    """股吧人气指标元数据清单。"""
    return [GUBA_FACTORS[name] for name, *_ in _FACTORS]


def load_guba(data_dir: Path | str) -> pl.DataFrame:
    """读取两张快照表, 返回 symbol -> 股吧人气因子列 (无数据股票缺失)。

    Args:
        data_dir: 项目数据根目录 (含 ext_data/ 子目录)。

    Returns:
        DataFrame[symbol, guba_hot_rank, guba_hot_rank_change, guba_hot_rank_hist,
                  guba_hot_directional, guba_sentiment, guba_bull_bear_ratio]
        两张表均不存在/无有效列时返回空 DataFrame (不抛)。
    """
    root = Path(data_dir)
    frames: list[pl.DataFrame] = []

    # 1) 人气榜 → 热度分 / 排名变化 / 带方向热度
    hp = root / "ext_data" / "ext_hot_rank" / "part.parquet"
    if hp.exists():
        try:
            hot = pl.read_parquet(hp)
            if "symbol" in hot.columns and "rank" in hot.columns:
                hot = hot.unique(subset=["symbol"], keep="last")
                exprs = [pl.col("symbol")]
                exprs.append(
                    ((101.0 - pl.col("rank").cast(pl.Float64)) / 100.0).alias("guba_hot_rank")
                )
                if "rank_change" in hot.columns:
                    exprs.append(pl.col("rank_change").cast(pl.Float64).alias("guba_hot_rank_change"))
                else:
                    exprs.append(pl.lit(None).cast(pl.Float64).alias("guba_hot_rank_change"))
                if "rank_change_hist" in hot.columns:
                    exprs.append(pl.col("rank_change_hist").cast(pl.Float64).alias("guba_hot_rank_hist"))
                else:
                    exprs.append(pl.lit(None).cast(pl.Float64).alias("guba_hot_rank_hist"))
                if "change_pct" in hot.columns:
                    exprs.append(pl.col("change_pct").cast(pl.Float64).fill_null(0.0).alias("_dir_pct"))
                else:
                    exprs.append(pl.lit(0.0).alias("_dir_pct"))
                hot = hot.select(exprs)
                hot = hot.with_columns(
                    (pl.col("guba_hot_rank") * pl.when(pl.col("_dir_pct") > 0).then(1.0)
                     .when(pl.col("_dir_pct") < 0).then(-1.0).otherwise(0.0))
                    .alias("guba_hot_directional")
                ).drop("_dir_pct")
                frames.append(hot)
        except Exception:  # noqa: BLE001 — 单表损坏只跳过
            pass

    # 2) 股吧情绪 → 情绪分 / 多空比
    gp = root / "ext_data" / "ext_guba_sentiment" / "part.parquet"
    if gp.exists():
        try:
            gub = pl.read_parquet(gp)
            if "symbol" in gub.columns and "sentiment_score" in gub.columns:
                gub = gub.unique(subset=["symbol"], keep="last")
                exprs = [
                    pl.col("symbol"),
                    pl.col("sentiment_score").cast(pl.Float64).alias("guba_sentiment"),
                ]
                if "bull_count" in gub.columns and "bear_count" in gub.columns:
                    tot = pl.col("bull_count").cast(pl.Float64) + pl.col("bear_count").cast(pl.Float64)
                    exprs.append(
                        pl.when(tot > 0)
                        .then((pl.col("bull_count").cast(pl.Float64) - pl.col("bear_count").cast(pl.Float64)) / tot)
                        .otherwise(None)
                        .cast(pl.Float64)
                        .alias("guba_bull_bear_ratio")
                    )
                else:
                    exprs.append(pl.lit(None).cast(pl.Float64).alias("guba_bull_bear_ratio"))
                frames.append(gub.select(exprs))
        except Exception:  # noqa: BLE001
            pass

    if not frames:
        return pl.DataFrame()
    out = frames[0]
    for f in frames[1:]:
        out = out.join(f, on="symbol", how="full", coalesce=True)
    return out


def compute_guba_cross(
    data_dir: Path | str,
    *,
    symbols: Iterable[str] | None = None,
    factor_names: Iterable[str] | None = None,
) -> pl.DataFrame:
    """加载股吧人气指标并附加截面 rank(0,1]。

    缺失 (未进榜/未抓取) 的股票在可选 symbols 场景下保留并填 rank 0.5 (中性);
    未传 symbols 时只返回有数据的股票。返回列: symbol + 因子原始值 + {name}_rank。

    Args:
        data_dir: 项目数据根目录。
        symbols: 可选股票池 (仅保留这些股票, 缺失填中性 rank)。
        factor_names: 可选因子子集 (缺省全部 6 个)。

    Returns:
        DataFrame[symbol, <factor>, <factor>_rank, ...]。
    """
    frame = load_guba(data_dir)
    all_names = [f[0] for f in _FACTORS]
    names = (
        [n for n in all_names if n in frame.columns]
        if factor_names is None
        else [n for n in factor_names if n in frame.columns]
    )
    if frame.is_empty() or not names:
        return frame

    if symbols is not None:
        pool = pl.DataFrame({"symbol": list(symbols)})
        frame = pool.join(frame, on="symbol", how="left")

    # 截面 rank(0,1]; 缺失 (未进榜/未抓取) 填中性 0.5
    rank_exprs = [
        pl.when(pl.col(n).is_null()).then(0.5)
        .otherwise(pl.col(n).rank(method="average") / pl.col(n).count())
        .alias(f"{n}_rank")
        for n in names
    ]
    out = frame.with_columns(rank_exprs)
    if factor_names is not None:
        out = out.select(["symbol", *names, *(f"{n}_rank" for n in names)])
    return out


# ---------------------------------------------------------------------------
# 历史序列 (timeseries) — 全市场人气排名历史 (东财 emappdata getHisList +
# getHisProfileList, 落盘 backend/scripts/backfill_stock_rank.py)
# ---------------------------------------------------------------------------
# 与 snapshot 因子不同: 这里 rank 是全市场口径 (1~5578, 1=最热), 可回补约
# 120 日历日历史, 支持 by_date 的历史 IC。字段见 ext_stock_rank_history config。

# (id, name, formula, direction, description)
# direction 已经实证校准 (2026-12-11, 80 交易日 × 5220 股截面 IC):
#   核心发现: 东财「人气」是 A 股见顶反转指标 —— 人气越高 (排名越靠前) 次日收益越低
#   (raw_ic: guba_rank=+0.028 / guba_hotness=-0.028, |IC_IR|≈0.236 为 4 因子最强)。
#   故 guba_rank 取 normal (越大=越冷=越好), guba_hotness 取 reverse (越热越差)。
_HISTORY_FACTORS: list[tuple[str, str, str, str]] = [
    ("guba_rank", "全市场人气排名", "rank", "normal",
     "东财全市场人气排名 (1=最热, 越大越冷)。实证 raw_ic=+0.028: 人气越高次日收益越低 (见顶反转), 故越大越优"),
    ("guba_hotness", "人气热度分", "1 - rank/N", "reverse",
     "全市场人气热度分 (0~1, 越大越热; N=当日截面股票数)。实证 raw_ic=-0.028: 热度越高次日收益越低, 故越小越优"),
    ("guba_new_uid_rate", "新晋粉丝率", "new_uid_rate", "normal",
     "人气榜新晋粉丝占比 % (实证 raw_ic=+0.016: 新粉涌入次日略涨, 关注度上升)"),
    ("guba_old_uid_rate", "铁杆粉丝率", "old_uid_rate", "reverse",
     "人气榜铁杆粉丝占比 % (实证 raw_ic=-0.016: 铁杆占比高次日略跌)"),
]

_HISTORY_DIRECTION: dict[str, str] = {f[0]: f[2] for f in _HISTORY_FACTORS}


def guba_history_metadata() -> list[dict]:
    """历史人气因子元数据清单 (4 个, timeseries)。"""
    return [
        {
            "name": name,
            "label": label,
            "formula": formula,
            "direction": direction,
            "description": description,
            "series": "timeseries",
        }
        for name, label, formula, direction, description in _HISTORY_FACTORS
    ]


def load_guba_history(
    data_dir: Path | str,
    *,
    start: str | None = None,
    end: str | None = None,
) -> pl.DataFrame:
    """读取全市场人气排名历史 (timeseries 分区), 返回长表。

    Args:
        data_dir: 项目数据根目录。
        start/end: 可选日期过滤 (YYYY-MM-DD, 闭区间)。

    Returns:
        DataFrame[symbol, code, date, rank, new_uid_rate, old_uid_rate, guba_hotness]
        按 (date, symbol) 排序; 无分区时返回空 DataFrame。
        guba_hotness = 1 - rank/N (N=当日截面股票数), 越大越热。
    """
    root = Path(data_dir) / "ext_data" / "ext_stock_rank_history" / "timeseries"
    parts = sorted(root.glob("date=*/part.parquet"))
    if not parts:
        return pl.DataFrame()

    frames: list[pl.DataFrame] = []
    for p in parts:
        day = p.parent.name.split("=", 1)[1]
        if start and day < start:
            continue
        if end and day > end:
            continue
        try:
            df = pl.read_parquet(p)
        except Exception:  # noqa: BLE001 — 单分区损坏跳过
            continue
        if "symbol" not in df.columns or "rank" not in df.columns:
            continue
        df = df.with_columns(pl.lit(day).alias("date"))
        frames.append(df)

    if not frames:
        return pl.DataFrame()
    out = pl.concat(frames, how="vertical")
    # 全市场热度分: 1 - rank/N, N = 当日截面股票数
    out = out.with_columns(
        (1.0 - pl.col("rank").cast(pl.Float64) / pl.col("symbol").count().over("date"))
        .alias("guba_hotness")
    )
    # 原始列统一改名为因子名, 便于下游按因子名取列
    out = out.rename({
        "rank": "guba_rank",
        "new_uid_rate": "guba_new_uid_rate",
        "old_uid_rate": "guba_old_uid_rate",
    })
    cols = [c for c in ("symbol", "code", "date", "guba_rank", "guba_new_uid_rate",
                        "guba_old_uid_rate", "guba_hotness") if c in out.columns]
    return out.select(cols).sort(["date", "symbol"])


def compute_guba_history_cross(
    data_dir: Path | str,
    *,
    start: str | None = None,
    end: str | None = None,
) -> pl.DataFrame:
    """历史人气因子逐日截面 rank(0,1] (供 IC / 分位排序)。

    Returns:
        DataFrame[symbol, date, rank, guba_rank_rank, guba_hotness_rank,
                  guba_new_uid_rate_rank, guba_old_uid_rate_rank]
        rank(0,1] 为截面平均秩分位; 缺失填中性 0.5。
    """
    frame = load_guba_history(data_dir, start=start, end=end)
    if frame.is_empty():
        return frame

    names = [f[0] for f in _HISTORY_FACTORS]
    present = [n for n in names if n in frame.columns]
    if not present:
        return frame

    rank_exprs = [
        pl.when(pl.col(n).is_null()).then(0.5)
        .otherwise(pl.col(n).rank(method="average").over("date") / pl.col(n).count().over("date"))
        .alias(f"{n}_rank")
        for n in present
    ]
    return frame.with_columns(rank_exprs)


__all__ = [
    "GUBA_FACTORS",
    "guba_metadata",
    "load_guba",
    "compute_guba_cross",
    "guba_history_metadata",
    "load_guba_history",
    "compute_guba_history_cross",
    "DIRECTION",
]

DIRECTION = _DIRECTION
