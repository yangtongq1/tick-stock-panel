"""全市场竞价扫描服务 (eltdx 专有) — 异动监控「竞价异动」全市场扫描链路。

两段式 (由 eltdx provider 实现):
1. 全市场竞价终态批量快照 → 高开 (open/prev_close-1) ≥ 5% 初筛 (秒级)
2. 命中候选逐只竞价明细 → 竞价量比 (今日/昨日竞价量) ≥ 10 复筛

历史落盘 (与 auction_benchmark 同模式):
- 当日扫描落盘 data/auction_scan/date=YYYY-MM-DD.json, 此后历史日查询读缓存
- 历史数据靠「每日 9:25 后扫描落盘」积累, 不做事后全市场逐只回补 (约 41 min 慢路径)

依赖 eltdx 插件; 未安装时返回 source_unavailable 降级。
"""
from __future__ import annotations

import contextlib
import json
import logging
from datetime import date as date_cls
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.plugins.eltdx.provider import to_symbol
from app.services.auction_benchmark import _prev_trading_day

logger = logging.getLogger(__name__)


def _provider():
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider("eltdx"):
        return None
    return custom_sources.get_provider("eltdx")


def _cache_path(data_dir: Path, d: date_cls) -> Path:
    return data_dir / "auction_scan" / f"date={d.isoformat()}.json"


def _load_cache(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _store_cache(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _stock_universe(repo) -> dict[str, str]:
    """全市场 A 股 {symbol: name} (symbol "000001.SZ" 格式)。失败返回空。"""
    try:
        df = repo.get_instruments()
    except Exception:  # noqa: BLE001
        return {}
    if df is None or df.is_empty() or "symbol" not in df.columns:
        return {}
    symbols = [str(s) for s in df["symbol"].cast(pl.Utf8).to_list()]
    if "name" in df.columns:
        names = [str(n) for n in df["name"].cast(pl.Utf8).to_list()]
    else:
        names = [""] * len(symbols)
    return dict(zip(symbols, names))


def _build_rows(hits: list[dict], universe: dict[str, str]) -> list[dict]:
    """provider hits (full_code) → 前端行 (symbol + name)。"""
    rows: list[dict] = []
    for h in hits:
        symbol = to_symbol(h["full_code"])
        rows.append({
            "symbol": symbol,
            "name": universe.get(symbol, ""),
            "open": h["open"],
            "prev_close": h["prev_close"],
            "open_change_pct": h["open_change_pct"],
            "open_volume": h["open_volume"],
            "prev_open_volume": h["prev_open_volume"],
            "volume_ratio": h["volume_ratio"],
            "open_amount": h["open_amount"],
        })
    return rows


def scan_auction(repo, data_dir: Path, target: date_cls | None = None) -> dict:
    """全市场竞价扫描。当日现拉落盘, 历史日读缓存。

    state: ok | source_unavailable (eltdx 未装) | no_data (无历史/拉取失败)。
    """
    today = cn_today()
    trade_date = target or today

    # 历史日优先读缓存 (纯本地, 不触发插件注册表加载)
    if trade_date < today:
        cached = _load_cache(_cache_path(data_dir, trade_date))
        if cached is not None:
            return cached
        return {"state": "no_data",
                "trade_date": trade_date.isoformat(),
                "message": "该日无竞价扫描记录 (历史靠当日扫描落盘积累)"}

    provider = _provider()
    if provider is None:
        return {"state": "source_unavailable"}

    universe = _stock_universe(repo)  # {symbol: name} 仅用于名称映射

    prev = _prev_trading_day(data_dir, trade_date)
    if prev is None:
        # 本地交易日缺失时回退自然日前一日, 由 eltdx workdays.normalize 兜底到最近交易日
        from datetime import timedelta

        prev = trade_date - timedelta(days=1)
    prev_date = prev.isoformat()

    # 代码列表直接取自 eltdx (与快照接口同源), 本地 instruments 混入退市/停牌股
    # 会导致快照返回记录数不匹配, 触发 eltdx 批量重试预算耗尽
    full_codes = provider.all_a_shares()
    try:
        result = provider.auction_scan(full_codes, prev_date)
    except Exception as e:  # noqa: BLE001 — 插件异常不外泄
        logger.warning("eltdx 竞价扫描失败: %s", e)
        return {"state": "no_data", "trade_date": trade_date.isoformat(),
                "message": f"扫描失败: {e}"}

    payload = {
        "state": "ok",
        "trade_date": trade_date.isoformat(),
        "count": len(result["hits"]),
        "candidate_count": result.get("candidate_count", 0),
        "scanned": result.get("scanned", 0),
        "rows": _build_rows(result["hits"], universe),
    }
    # 当日也落盘: 9:25 后扫描结果即当日终态, 次日起可作历史查询
    with contextlib.suppress(OSError):
        _store_cache(_cache_path(data_dir, trade_date), payload)
    return payload
