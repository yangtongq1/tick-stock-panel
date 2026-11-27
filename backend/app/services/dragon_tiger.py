"""龙虎榜数据服务 (fuyao 专有) — 复盘页卡片 + AI 复盘上下文。

非路由数据集: tickflow 无对应能力, 直接经 custom_sources 调 fuyao provider;
fuyao 未配置时返回 source_unavailable 状态, 前端降级提示。

数据契约 (实测 2026-08, 文档的 limit_reason/amount 实际不返回):
- 三榜一次取齐: all/org 为股票表 (org 额外带机构 4 字段), hot_money 为席位表
- 历史榜单不可变 → 按日落 JSON 缓存 (data/dragon_tiger/date=YYYY-MM-DD.json)
- 当日榜单盘中未发布 → 自动回退上一交易日并标记 state=fallback_prev

日期解析: 接口对显式非交易日报 code=1002, 本层用本地 kline_daily 分区日期
把目标日回退到「≤目标日的最近交易日」, 规避报错。
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from datetime import date as date_cls
from pathlib import Path

from app.market_time import cn_today

logger = logging.getLogger(__name__)

_BOARDS = ("all", "org", "hot_money")
_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")


def _local_trading_days(data_dir: Path) -> list[date_cls]:
    """本地日K分区日期 = 已知交易日集合 (升序)。扫描失败返回空。"""
    root = data_dir / "kline_daily"
    out: list[date_cls] = []
    try:
        for d in root.iterdir():
            m = _DATE_DIR_RE.match(d.name)
            if d.is_dir() and m:
                try:
                    out.append(date_cls.fromisoformat(m.group(1)))
                except ValueError:
                    continue
    except OSError:
        return []
    return sorted(out)


def resolve_trade_date(data_dir: Path, target: date_cls | None) -> date_cls | None:
    """目标日 → ≤目标日的最近本地交易日。None 或本地无更早分区 → None (由 fuyao 默认)。

    目标日早于全部本地分区 (极老的历史复盘) → 原样返回, 由调用方试显式日期,
    失败如实报 no_data, 不静默给错日期的数据。
    """
    if target is None:
        return None
    days = _local_trading_days(data_dir)
    if not days:
        return target
    candidates = [d for d in days if d <= target]
    return max(candidates) if candidates else target


def _prev_trading_day(data_dir: Path, d: date_cls) -> date_cls | None:
    days = _local_trading_days(data_dir)
    earlier = [x for x in days if x < d]
    return max(earlier) if earlier else None


def _provider():
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider("fuyao"):
        return None
    return custom_sources.get_provider("fuyao")


# ---------------------------------------------------------------------------
# aksource 免费源降级 (东财 datacenter): fuyao 未配置时的兜底通道。
# 复盘页龙虎榜卡片不再硬依赖商业源; 三榜数据契约与 fuyao 版完全一致。
# ---------------------------------------------------------------------------
AKSOURCE_DEFAULT = "http://127.0.0.1:3021"


def _aksource_base() -> str:
    """aksource 地址: 环境变量可覆盖, 默认本机 3021。"""
    import os

    return os.environ.get("AKSOURCE_URL", AKSOURCE_DEFAULT).rstrip("/")


class _AksourceError(RuntimeError):
    pass


def _aksource_dt(board: str, iso: str | None) -> dict:
    """调 aksource /dragon_tiger 单榜。失败抛 _AksourceError。

    返回结构对齐 _boards_of 的 fuyao 契约:
      {trade_date, stock_count, count, stock_items, hot_money_items}

    HTTP 用 stdlib urllib (backend venv 无 requests, aksource 同机 127.0.0.1)。
    """
    import json
    import urllib.parse
    import urllib.request

    url = f"{_aksource_base()}/dragon_tiger?board={board}"
    if iso:
        url += f"&date={urllib.parse.quote(iso)}"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 - urllib 异常族太杂, 统一收敛
        raise _AksourceError(f"aksource 不可达: {e}") from e
    if payload.get("error"):
        raise _AksourceError(str(payload["error"]))
    rows = payload.get("data") or []
    trade_date = str(payload.get("date") or "") or None

    if board == "hot_money":
        # 席位行 → hot_money_items 契约 (seat/rows 关联股)
        hot_money_items = []
        for s in rows:
            stocks = s.get("stocks") or {}
            sub_rows = []
            for code, st in stocks.items():
                sub_rows.append({
                    "thscode": st.get("thscode") or code,
                    "ticker": code,
                    "name": None,
                    "net_value": (st.get("buy") or 0) - (st.get("sell") or 0),
                    "buy_value": st.get("buy"),
                    "sell_value": st.get("sell"),
                    "hot_money_item_net_value": (st.get("buy") or 0) - (st.get("sell") or 0),
                })
            sub_rows.sort(key=lambda x: -(x.get("hot_money_item_net_value") or 0))
            hot_money_items.append({
                "seat_name": s.get("seat"),
                "is_org": bool(s.get("is_org")),
                "net_value": s.get("net"),
                "buy_value": s.get("buy_total"),
                "sell_value": s.get("sell_total"),
                "stock_count": s.get("stock_count"),
                "rows": sub_rows,
            })
        return {
            "trade_date": trade_date,
            "count": len(hot_money_items),
            "hot_money_items": hot_money_items,
        }

    # all / org 股票榜: org 视角 = 席位明细中机构席位的关联股聚合
    if board == "all":
        stock_items = [_ak_row_to_item(r) for r in rows]
        return {
            "trade_date": trade_date,
            "stock_count": len(stock_items),
            "count": len(stock_items),
            "stock_items": stock_items,
        }
    # org: 从席位数据推导机构视角 (aksource org board 返回机构席位行)
    org_items_map: dict[str, dict] = {}
    for s in rows:
        if not s.get("is_org"):
            continue
        stocks = s.get("stocks") or {}
        for code, st in stocks.items():
            net = (st.get("buy") or 0) - (st.get("sell") or 0)
            it = org_items_map.setdefault(code, {
                "thscode": st.get("thscode") or code,
                "ticker": code,
                "name": None,
                "org_net_value": 0.0,
                "org_buy_num": 0,
                "org_sell_num": 0,
                "buy_value": 0.0,
                "sell_value": 0.0,
                "net_value": 0.0,
            })
            it["org_net_value"] = (it["org_net_value"] or 0) + net
            it["net_value"] = (it["net_value"] or 0) + net
            if (st.get("buy") or 0) > 0:
                it["org_buy_num"] = (it["org_buy_num"] or 0) + 1
                it["buy_value"] = (it["buy_value"] or 0) + (st.get("buy") or 0)
            if (st.get("sell") or 0) > 0:
                it["org_sell_num"] = (it["org_sell_num"] or 0) + 1
                it["sell_value"] = (it["sell_value"] or 0) + (st.get("sell") or 0)
    org_items = sorted(org_items_map.values(), key=lambda x: -(x.get("org_net_value") or 0))
    return {
        "trade_date": trade_date,
        "stock_count": len(org_items),
        "count": len(org_items),
        "stock_items": org_items,
    }


def _ak_row_to_item(r: dict) -> dict:
    """aksource all 榜行 → fuyao stock_item 契约 (字段名对齐)。"""
    return {
        "thscode": r.get("thscode"),
        "ticker": r.get("ticker"),
        "name": r.get("name"),
        "change": r.get("change"),
        "net_value": r.get("net_value"),
        "net_rate": r.get("net_rate"),
        "buy_value": r.get("buy_value"),
        "sell_value": r.get("sell_value"),
        "reason_list": r.get("reason_list") or [],
    }


def _fetch_boards(provider, d: date_cls) -> dict:
    """三榜取齐。任一榜失败抛 FuyaoError (整日失败, 不留半套缓存)。"""
    return {
        bt: _boards_of(provider, bt, d.isoformat()) for bt in _BOARDS
    }


def _boards_of(provider, board_type: str, iso: str | None) -> dict:
    data = provider.dragon_tiger(board_type, iso)
    return {
        "trade_date": data.get("trade_date"),
        "stock_count": data.get("stock_count"),
        "count": data.get("count"),
        "stock_items": normalize_stock_items(data.get("stock_items") or []),
        "hot_money_items": normalize_hot_money_items(data.get("hot_money_items") or []),
    }


_TICKER_RE = re.compile(r"^(\d{6})(?:\.[A-Za-z]{2})?$")


def derive_thscode(ticker: object) -> str | None:
    """由 ticker 推导带市场后缀的 thscode (如 002731 → 002731.SZ)。

    fuyao 对退市整理期股 / B 股返回的 thscode 可能为 null (ticker 有值),
    不能把 null 透传给前端 (各消费方按 string 契约使用)。规则:
      6xxxxx / 900xxx (沪B)         → .SH
      0xxxxx / 3xxxxx / 200xxx(深B)  → .SZ
      4xxxxx / 8xxxxx (北交所)       → .BJ
    """
    if not isinstance(ticker, str):
        return None
    raw = ticker.strip()
    m = _TICKER_RE.match(raw)
    if not m:
        return None
    if "." in raw:
        return raw
    code = m.group(1)
    if code.startswith("900") or code[0] == "6":
        return f"{code}.SH"
    if code.startswith("200") or code[0] in ("0", "3"):
        return f"{code}.SZ"
    if code[0] in ("4", "8"):
        return f"{code}.BJ"
    return None


def normalize_stock_items(items: object) -> list[dict]:
    """榜单个股行规范化: thscode 缺失时由 ticker 推导, 两者都不可用则丢弃并告警。"""
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    dropped: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = item.get("thscode")
        if not isinstance(code, str) or not code.strip():
            derived = derive_thscode(item.get("ticker"))
            if derived is None:
                dropped.append(str(item.get("name") or item.get("ticker") or "?"))
                continue
            item = {**item, "thscode": derived}
        out.append(item)
    if dropped:
        logger.warning(
            "龙虎榜 %d 条标的缺少可识别代码 (thscode/ticker 均不可用), 已跳过: %s",
            len(dropped), dropped[:5])
    return out


def normalize_hot_money_items(items: object) -> list[dict]:
    """游资席位行: 席位本身无代码, 但关联股票 rows 必须带可用 thscode。"""
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for seat in items:
        if not isinstance(seat, dict):
            continue
        rows = seat.get("rows")
        if isinstance(rows, list):
            seat = {**seat, "rows": normalize_stock_items(rows)}
        out.append(seat)
    return out


def enrich_payload(payload: dict) -> dict:
    """三榜交叉增强 (在 normalize 之后调用, 新拉取与缓存读回共用)。

    1. 名称回填: all 榜带个股中文名, org 榜与游资榜 rows 的 name 为空
       (aksource 席位数据不带股名) → 用 all 榜 code→name 映射补齐,
       前端即可显示中文名而非代码。
    2. 席位反挂: 游资榜的席位明细 (净买额 Top) 反向挂到 all/org 榜每只
       股票的 seats 字段, 前端股票行直接展示上榜席位, 无需切 tab 对照。
    """
    all_b = payload.get("all") if isinstance(payload.get("all"), dict) else None
    name_map: dict[str, str] = {}
    # all 榜 code → 行情字段 (change/net_rate 等), 回填 org 榜 (aksource org 聚合不含行情)
    quote_map: dict[str, dict] = {}
    if all_b:
        for it in all_b.get("stock_items") or []:
            name = it.get("name")
            code = it.get("thscode")
            if isinstance(name, str) and name.strip() and isinstance(code, str):
                name_map[code] = name
            if isinstance(code, str):
                quote_map[code] = {
                    k: it.get(k) for k in ("change", "net_rate", "hot_rank", "range_days")
                    if it.get(k) is not None
                }
    # 席位 → 股票 反向索引 (含机构与游资席位, 每席位按席位净额排序)
    hot_b = payload.get("hot_money") if isinstance(payload.get("hot_money"), dict) else None
    seat_index: dict[str, list[dict]] = {}
    if hot_b:
        for seat in hot_b.get("hot_money_items") or []:
            sname = seat.get("seat_name")
            if not isinstance(sname, str) or not sname.strip():
                continue
            for row in seat.get("rows") or []:
                code = row.get("thscode")
                if not isinstance(code, str):
                    continue
                seat_index.setdefault(code, []).append({
                    "seat_name": sname,
                    "is_org": bool(seat.get("is_org")),
                    "net_value": row.get("hot_money_item_net_value") if row.get("hot_money_item_net_value") is not None else row.get("net_value"),
                })

    def _fill_items(board: str) -> None:
        b = payload.get(board)
        if not isinstance(b, dict):
            return
        items = b.get("stock_items")
        if not isinstance(items, list):
            return
        for it in items:
            code = it.get("thscode")
            if isinstance(code, str):
                if not (isinstance(it.get("name"), str) and it.get("name").strip()):
                    it["name"] = name_map.get(code)
                # 行情字段回填 (change/net_rate/hot_rank/range_days): aksource org 榜
                # 由席位聚合而来不含行情, 用 all 榜同股数据补齐, 前端涨跌幅不再显示 —
                q = quote_map.get(code)
                if q:
                    for k, v in q.items():
                        if it.get(k) is None:
                            it[k] = v
                seats = seat_index.get(code)
                if seats:
                    # 按该席位在此股的净额降序, 买方在前
                    it["seats"] = sorted(
                        seats, key=lambda s: -(s.get("net_value") or 0))
        # 游资榜 rows 也回填中文名 (席位关联股)
        if board == "hot_money":
            for seat in b.get("hot_money_items") or []:
                for row in seat.get("rows") or []:
                    code = row.get("thscode")
                    if isinstance(code, str) and not (
                        isinstance(row.get("name"), str) and row.get("name").strip()
                    ):
                        row["name"] = name_map.get(code)

    for board in ("all", "org"):
        _fill_items(board)
    # hot_money 的 rows 在 hot_money_items 下, 单独走
    if hot_b:
        for seat in hot_b.get("hot_money_items") or []:
            rows = seat.get("rows")
            if isinstance(rows, list):
                for row in rows:
                    code = row.get("thscode")
                    if isinstance(code, str) and not (
                        isinstance(row.get("name"), str) and row.get("name").strip()
                    ):
                        row["name"] = name_map.get(code)
    return payload


def normalize_payload(payload: dict) -> dict:
    """规范化整个龙虎榜容器 (新拉取与历史缓存读回共用)。"""
    for board in ("all", "org"):
        b = payload.get(board)
        if isinstance(b, dict):
            payload[board] = {
                **b,
                "stock_items": normalize_stock_items(b.get("stock_items") or []),
            }
    hot = payload.get("hot_money")
    if isinstance(hot, dict):
        payload["hot_money"] = {
            **hot,
            "hot_money_items": normalize_hot_money_items(hot.get("hot_money_items") or []),
        }
    return enrich_payload(payload)


def _cache_path(data_dir: Path, d: date_cls) -> Path:
    return data_dir / "dragon_tiger" / f"date={d.isoformat()}.json"


def _load_cache(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # 旧版本写入的缓存可能已含 thscode=null (fuyao 退市/B股数据), 读回时同样规范化
    return normalize_payload(data) if isinstance(data, dict) else None


def _store_cache(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def get_dragon_tiger(data_dir: Path, target: date_cls | None = None) -> dict:
    """取龙虎榜 (三榜)。返回给前端的统一容器。

    state: ok (正常) | fallback_prev (当日未发布, 已回退上一期并带上一期数据)
          | source_unavailable (未配置 fuyao) | no_data (拉取失败)
    """
    # 无目标日 → 最近本地交易日 (走缓存判定; 本地无任何分区才让 fuyao 自取默认)
    if target is None:
        days = _local_trading_days(data_dir)
        target = max(days) if days else None
    trade_date = resolve_trade_date(data_dir, target)
    today = cn_today()

    # 历史日缓存优先 (纯本地, 不触发插件注册表加载)
    if trade_date is not None and trade_date < today:
        cached = _load_cache(_cache_path(data_dir, trade_date))
        if cached is not None:
            return cached

    provider = _provider()
    if provider is None:
        # fuyao 未配置 → aksource 免费源降级 (东财 datacenter)。
        # 契约与 fuyao 版一致; 当日未发布时 aksource 内部已回退最近有数据日。
        # 注意: 当日 (target>=today) 不能显式传日期 — aksource 对显式日期
        # 如实返回空 (当日未发布), 需让它自动回退最近有数据日。
        try:
            iso_arg = trade_date.isoformat() if trade_date else None
            if trade_date is not None and trade_date >= today:
                iso_arg = None  # 当日 → 让 aksource 自行回退到最近已发布日
            all_b = _aksource_dt("all", iso_arg)
            org_b = _aksource_dt("org", all_b.get("trade_date"))
            hm_b = _aksource_dt("hot_money", all_b.get("trade_date"))
        except _AksourceError as e:
            return {"state": "no_data", "message": str(e)}
        payload = {
            "state": "ok",
            "requested_date": trade_date.isoformat() if trade_date else None,
            "trade_date": all_b.get("trade_date"),
            "all": all_b,
            "org": org_b,
            "hot_money": hm_b,
            "source": "aksource",
        }
        return normalize_payload(payload)

    from app.plugins.fuyao.client import FuyaoError

    # 日期未知 (target=None / 本地无分区) → 省略 date 让 fuyao 取最近已发布交易日
    explicit = trade_date.isoformat() if trade_date is not None else None
    try:
        raw = {bt: _boards_of(provider, bt, explicit) for bt in _BOARDS}
        try:
            actual = date_cls.fromisoformat(str(raw["all"].get("trade_date")))
        except ValueError:
            actual = None
        payload = {
            "state": "ok",
            "requested_date": explicit,
            "trade_date": raw["all"].get("trade_date"),
            **raw,
        }
        # 历史日不可变 → 落缓存; 当日不缓存 (盘中 fallback / 盘后补充都以现拉为准)
        if actual is not None and actual < today:
            with contextlib.suppress(OSError):
                _store_cache(_cache_path(data_dir, actual), payload)
        return normalize_payload(payload)
    except FuyaoError as e:
        # 显式日期失败 (当日未发布 / 边界日) → 回退上一交易日一次
        if trade_date is not None:
            prev = _prev_trading_day(data_dir, trade_date)
            if prev is not None:
                try:
                    cached_prev = _load_cache(_cache_path(data_dir, prev))
                    if cached_prev is not None:
                        base = dict(cached_prev)
                        base.pop("state", None)
                        return {**base, "state": "fallback_prev",
                                "requested_date": explicit}
                    raw_prev = _fetch_boards(provider, prev)
                    base = {
                        "requested_date": prev.isoformat(),
                        "trade_date": prev.isoformat(),
                        **raw_prev,
                    }
                    with contextlib.suppress(OSError):
                        _store_cache(_cache_path(data_dir, prev), {**base, "state": "ok"})
                    return {**base, "state": "fallback_prev",
                            "requested_date": explicit}
                except FuyaoError:
                    pass
        logger.warning("龙虎榜拉取失败: %s", e)
        return {"state": "no_data", "message": str(e)}


def build_recap_context(data_dir: Path) -> str:
    """AI 复盘的龙虎榜摘要段 (纯文本, 失败返回空串不影响复盘)。"""
    try:
        payload = get_dragon_tiger(data_dir, None)
        if payload.get("state") not in ("ok", "fallback_prev"):
            return ""
        items = payload.get("all", {}).get("stock_items") or []
        org_items = payload.get("org", {}).get("stock_items") or []
        hm_items = payload.get("hot_money", {}).get("hot_money_items") or []
        trade_date = payload.get("trade_date") or ""
        lines = [f"(数据日期: {trade_date})"]

        top_buy = sorted(
            [i for i in items if (i.get("net_value") or 0) > 0],
            key=lambda x: x.get("net_value") or 0, reverse=True,
        )[:5]
        if top_buy:
            lines.append("净买入居前: " + "; ".join(
                f"{i.get('name')}({i.get('thscode')}) 净买{float(i.get('net_value') or 0)/1e8:.2f}亿"
                f" 涨跌{(i.get('change') or 0)*100:.1f}%"
                + (" [3日榜]" if i.get("range_days") == 3 else "")
                for i in top_buy))
        top_sell = sorted(
            [i for i in items if (i.get("net_value") or 0) < 0],
            key=lambda x: x.get("net_value") or 0,
        )[:5]
        if top_sell:
            lines.append("净卖出居前: " + "; ".join(
                f"{i.get('name')} 净卖{abs(float(i.get('net_value') or 0))/1e8:.2f}亿"
                for i in top_sell))
        if org_items:
            lines.append("机构净买居前: " + "; ".join(
                f"{i.get('name')} 机构净买{float(i.get('org_net_value') or 0)/1e8:.2f}亿"
                for i in sorted(org_items, key=lambda x: x.get("org_net_value") or 0, reverse=True)[:5]))
        if hm_items:
            # 游资行契约: fuyao 用 name/buying; aksource 用 seat_name/buy_value
            lines.append("活跃游资: " + "; ".join(
                f"{h.get('name') or h.get('seat_name')} "
                f"净买{float(h.get('buying') or h.get('buy_value') or 0)/1e8:.2f}亿"
                for h in sorted(
                    hm_items,
                    key=lambda x: x.get('buying') or x.get('buy_value') or 0,
                    reverse=True)[:5]))
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — 摘要失败不影响复盘主流程
        logger.debug("龙虎榜复盘摘要构建失败: %s", e)
        return ""
