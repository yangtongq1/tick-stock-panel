"""异动监控 API — 竞价/盘中/偏移三类异动。

- /auction-scan: 全市场竞价扫描 (eltdx 两段式: 快照高开初筛 + 候选竞价量比复筛)
- /intraday: 盘中量价信号聚合 (enriched 当日信号列, 零新增采集)
- /overview: 偏移异动边缘总览 (交易所异动规则口径的接近度)
"""
from __future__ import annotations

from datetime import date as date_cls

from fastapi import APIRouter, Query, Request

from app.services.abnormal_moves import build_intraday, build_overview
from app.services.auction_scan import scan_auction

router = APIRouter(prefix="/api/abnormal", tags=["abnormal"])


@router.get("/auction-scan")
def abnormal_auction_scan(
    request: Request,
    date: str | None = Query(None, description="目标交易日 YYYY-MM-DD; 缺省当日现拉"),
):
    """全市场竞价扫描: 高开 ≥5% 且竞价量比 ≥10 的标的 (eltdx 数据源)。

    当日现拉落盘, 历史日读缓存 (数据从扫描启用之日起积累)。
    """
    repo = request.app.state.repo
    data_dir = repo.store.data_dir
    target = None
    if date:
        try:
            target = date_cls.fromisoformat(date)
        except ValueError:
            target = None
    return scan_auction(repo, data_dir, target)


@router.get("/intraday")
def abnormal_intraday(
    request: Request,
    limit: int = Query(500, ge=1, le=2000),
):
    """盘中异动: 涨停/炸板/跌停翘板/跌停/新高/新低/放量 信号命中行。"""
    repo = request.app.state.repo
    return build_intraday(repo, limit=limit)


@router.get("/overview")
def abnormal_overview(
    request: Request,
    min_closeness: float = Query(0.5, ge=0.0, le=1.0),
    limit: int = Query(200, ge=1, le=1000),
):
    """异动边缘总览: 规则表 + 各窗口实时偏离 + 接近度排序。

    min_closeness: 0.5=观察 / 0.7=边缘 / 1.0=已触发。
    """
    repo = request.app.state.repo
    quote_service = getattr(request.app.state, "quote_service", None)
    return build_overview(repo, quote_service, min_closeness=min_closeness, limit=limit)
