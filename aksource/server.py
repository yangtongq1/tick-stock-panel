#!/usr/bin/env python3
"""TSP 免费数据源服务 v2 — 新浪 HTTP 行情为主源（适配当前网络环境）

网络环境变化 (2026-11-16): 本机 HTTPS 出站大面积中断, Baostock 端口(17777)不通,
仅部分 HTTP 行情接口可用。实测可用源:
  新浪日K   http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData  (scale=240)
  新浪分钟K 同上接口 scale=5/15/30/60
  新浪实时   http://hq.sinajs.cn/list=sh600519 (需 Referer)
  腾讯实时   http://qt.gtimg.cn/q=sh600519 (备用, 重试后可用)

接口契约见 tick-stock-panel/docs/custom-data-source.md
依赖: pip install fastapi uvicorn pandas requests
"""
from __future__ import annotations

import logging
import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any

# 绕开本机代理: 所有上游请求直连
for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(k, None)
os.environ.setdefault("NO_PROXY", "*")

import pandas as pd  # noqa: E402
try:  # requests 优先; 环境只有 httpx 时 (TSP backend venv) 自动降级
    import requests as _requests_mod
    _requests_exc = (_requests_mod.RequestException,)
    def _http_get_raw(url: str, headers: dict, timeout: float):
        return _requests_mod.get(url, headers=headers, timeout=timeout)
except ImportError:  # httpx 兼容层
    import httpx as _requests_mod  # type: ignore[no-redef]
    import threading as _threading
    _requests_exc = (Exception,)
    # httpx.get 顶层函数每次调用新建/销毁 Client; 全市场刷新 8 线程并发高频
    # 调用时, 在部分 Windows 环境会触发 ssl/native 层静默崩溃 (2026-11-24
    # 桌面镜像实测: refresher 第一轮即崩, 日志无 traceback 直接消失)。
    # 改为线程本地长连 Client (trust_env=False 直连 + 连接池复用):
    # - 消除每次调用的握手/TLS 开销 (~10x 提速);
    # - 单线程单实例, 无跨线程共享竞态。
    _tls_client = _threading.local()
    def _get_thread_client():
        c = getattr(_tls_client, "c", None)
        if c is None:
            c = _requests_mod.Client(timeout=10.0, trust_env=False)
            _tls_client.c = c
        return c
    def _http_get_raw(url: str, headers: dict, timeout: float):
        try:
            return _get_thread_client().get(url, headers=headers, timeout=timeout)
        except Exception:
            # client 可能因 keep-alive 断连等失效, 重建一次重试
            try:
                _tls_client.c.close()
            except Exception:
                pass
            _tls_client.c = None
            return _get_thread_client().get(url, headers=headers, timeout=timeout)
from fastapi import FastAPI  # noqa: E402
from pydantic import BaseModel  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [aksrc] %(message)s")
log = logging.getLogger("aksrc")

app = FastAPI(title="TSP Free Data Source (Sina HTTP)")

SINA_KLINE = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
HEADERS = {
    # 完整 UA: push2.eastmoney.com 会拒绝简短 UA (实测 rc:102 / 连接重置)
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn",
}


def to_sina(symbol: str) -> str:
    """600519.SH -> sh600519"""
    code, _, suffix = symbol.partition(".")
    return f"{suffix.lower()}{code}"


def http_get(url: str, retries: int = 4, timeout: float = 8.0) -> str | None:
    """带重试的 HTTP GET (腾讯接口首次请求常瞬时失败, 快退快重试)。

    retries=4/timeout=8s (2026-11-27): 新浪日K接口在连续请求下随机超时
    (实测 ~15-20%), 旧参数 (3次/6s) 全失败概率不低, 补历史日K时整批丢标的。
    """
    backoff = 0.3
    for i in range(retries):
        try:
            r = _http_get_raw(url, HEADERS, timeout)
            if r.status_code == 200:
                if not r.content.strip():
                    return "[]"
                try:
                    return r.content.decode("gbk", errors="replace")
                except UnicodeDecodeError:
                    return r.text
        except _requests_exc:
            pass
        if i < retries - 1:
            time.sleep(backoff)
            backoff = min(backoff * 2, 1.5)
    return None


class BatchReq(BaseModel):
    symbols: list[str]
    start_time: str | None = None
    end_time: str | None = None
    table: str | None = None
    latest: bool | None = None


# ---------------- 日K (腾讯 newfqkline 主源, 新浪 scale=240 降级) ----------------
# 新浪日K不返回成交额 (amount 恒 0), 全市场 kline_daily 的 amount 列长期缺失。
# 腾讯 newfqkline 返回 11 列: [date, open, close, high, low, 成交量(手), {},
# 换手%, 成交额(万元), ...] — 本机/云服务器两端实测可达, BJ 股同样支持。
QT_NEWFQKLINE = "http://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"


def _qt_daily_one(sym: str, s: str, datalen: int = 250) -> list[dict] | None:
    """拉单只腾讯日K (不复权, 含成交额)。None=请求失败(需重试), []=无数据。

    param=代码,day,,,{datalen}, 末段空 = 不复权 (raw)。
    量纲: 列5 成交量单位为手 (与库内既有量纲一致, 不做 ×100),
    列8 成交额单位为万元 → ×10000 转元。
    """
    txt = http_get(f"{QT_NEWFQKLINE}?param={s},day,,,{datalen},", retries=3, timeout=10.0)
    if not txt:
        return None
    try:
        import json as _json
        data = (_json.loads(txt).get("data") or {})
        node = data.get(s) or {}
        rows = node.get("day") or node.get("qfqday") or []
        if not isinstance(rows, list):
            return []
        out: list[dict] = []
        for it in rows:
            if not isinstance(it, (list, tuple)) or len(it) < 9:
                continue
            try:
                out.append({
                    "symbol": sym, "date": str(it[0])[:10],
                    "open": float(it[1] or 0), "close": float(it[2] or 0),
                    "high": float(it[3] or 0), "low": float(it[4] or 0),
                    "volume": float(it[5] or 0),
                    "amount": float(it[8] or 0) * 10000,
                })
            except (ValueError, TypeError):
                continue
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("daily(qt) %s parse fail: %s", s, e)
        return None


def _sina_daily_one(sym: str, s: str, datalen: int = 250) -> list[dict] | None:
    """拉单只新浪日K (降级源, 无成交额)。None=请求失败, []=无数据。

    新浪 volume 单位为股 → ÷100 转手, 与库内既有量纲 (手) 对齐。
    """
    txt = http_get(f"{SINA_KLINE}?symbol={s}&scale=240&ma=no&datalen={datalen}")
    if not txt:
        return None
    try:
        import json as _json
        arr = _json.loads(txt)
        if not isinstance(arr, list):
            return []  # null/空 → 无数据, 不重试
        out: list[dict] = []
        for it in arr:
            vol = float(it.get("volume", 0) or 0)
            out.append({
                "symbol": sym, "date": str(it.get("day", ""))[:10],
                "open": float(it.get("open", 0) or 0),
                "high": float(it.get("high", 0) or 0),
                "low": float(it.get("low", 0) or 0),
                "close": float(it.get("close", 0) or 0),
                "volume": vol / 100.0,
                "amount": 0,
            })
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("daily %s parse fail: %s", s, e)
        return None


def _fetch_daily_symbols(symbols: list[str], start: str, end: str) -> tuple[list[dict], list[str]]:
    """日K拉取 + 失败二轮补拉。返回 (rows, 仍失败的 symbols)。

    主路: 腾讯 newfqkline (含成交额 amount)。腾讯单股失败的标的降级新浪日K
    (无成交额, amount=0 保底); 新浪也失败的进入二轮补拉 (同主路再过一遍)。

    新浪接口在连续请求下随机超时 (实测 ~15-20%), 单轮 3 重试不够。
    二轮补拉: 第一轮失败标的整体过一遍, 退避后再拉一次; 仍失败的向上报。
    """
    rows: list[dict] = []
    failed: list[str] = []

    def _pull(batch: list[str]) -> list[str]:
        batch_failed: list[str] = []
        for sym in batch:
            s = to_sina(sym)
            got = _qt_daily_one(sym, s)
            if got is None:  # 腾讯请求失败 → 新浪降级
                got = _sina_daily_one(sym, s)
            if got is None:
                batch_failed.append(sym)
                continue
            for it in got:
                if start <= it["date"] <= end:
                    rows.append(it)
        return batch_failed

    failed = _pull(symbols)
    if failed:
        time.sleep(1.5)  # 整体退避, 让限流窗口过去
        retry_failed = _pull(failed)
        if retry_failed:
            log.warning("daily: %d/%d symbols failed after retry: %s",
                        len(retry_failed), len(symbols), retry_failed[:10])
        failed = retry_failed
    return rows, failed


@app.post("/daily")
def daily(req: BatchReq) -> dict:
    start = (req.start_time or "2020-01-01")[:10]
    end = (req.end_time or datetime.now().strftime("%Y-%m-%d"))[:10]
    syms = req.symbols[:100]
    rows, failed = _fetch_daily_symbols(syms, start, end)
    log.info("daily %d syms -> %d rows (failed %d)", len(syms), len(rows), len(failed))
    resp = {"data": rows}
    if failed:
        # 失败上报: TSP 侧 custom provider 契约可识别 error 字段,
        # 上层 fail-loud 而非静默丢标的
        resp["error"] = f"{len(failed)} symbols failed: {', '.join(failed[:10])}"
    return resp


# ---------------- 除权因子 (腾讯 qfq/raw 对比推导) ----------------
QT_FQKLINE = "http://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get"
QT_KLINE = "http://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/kline"


def adj_factor_rows(sym: str, days: int = 400) -> list[dict]:
    """推导除权因子: 腾讯前复权(qfq)与不复权(raw)日K收盘对比。

    ex_factor 定义 (TSP minute_adjust 契约): 当日 qfq/raw 比值 ÷ 前一日比值,
    即相邻除权事件比。TSP 侧 cum_prod 后 cum/total 做 ratio, 历史价 ×ratio
    即得前复权口径。波动 <0.2% 的比值噪声用 3 位小数圆整滤掉 (真实除权
    事件比值跳变通常 >1%)。
    """
    s = to_sina(sym)
    qfq_body = http_get(f"{QT_FQKLINE}?param={s},day,,,{days},qfq", retries=2, timeout=12.0)
    raw_body = http_get(f"{QT_KLINE}?param={s},day,,,{days}", retries=2, timeout=12.0)
    if not qfq_body or not raw_body:
        return []
    try:
        import json as _json
        node1 = _json.loads(qfq_body).get("data", {}).get(s, {})
        qfq = node1.get("qfqday") or node1.get("day") or []
        node2 = _json.loads(raw_body).get("data", {}).get(s, {})
        raw = node2.get("day") or []
        qfq_close = {str(r[0]): float(r[2]) for r in qfq if len(r) >= 3}
        raw_close = {str(r[0]): float(r[2]) for r in raw if len(r) >= 3}
        common = sorted(set(qfq_close) & set(raw_close))
        if len(common) < 2:
            return []

        rows: list[dict] = []
        prev_ratio: float | None = None
        for d in common:
            rc = raw_close[d]
            if rc <= 0:
                continue
            ratio = qfq_close[d] / rc
            if prev_ratio is not None:
                # 圆整 3 位小数滤噪声; 与前日比值差异 >0.5% 视为除权事件
                r_now, r_prev = round(ratio, 3), round(prev_ratio, 3)
                if abs(r_now - r_prev) > 0.005:
                    rows.append({
                        "symbol": sym,
                        "trade_date": d,
                        "ex_factor": r_now / r_prev,
                    })
            prev_ratio = ratio
        return rows
    except Exception as e:  # noqa: BLE001
        log.warning("adj_factor %s fail: %s", s, e)
        return []


@app.post("/adj_factor")
def adj_factor(req: BatchReq) -> dict:
    """并行推导除权因子 (每只 2 次 HTTP, 串行太慢; 12 并发压到 ~1/12 耗时)"""
    from concurrent.futures import ThreadPoolExecutor

    symbols = req.symbols[:50]
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for events in ex.map(adj_factor_rows, symbols):
            rows.extend(events)
    log.info("adj_factor %d syms -> %d events", len(symbols), len(rows))
    return {"data": rows}


# ---------------- 腾讯行情源 (qt.gtimg.cn, 实时+五档共用) ----------------
QT_QUOTE = "http://qt.gtimg.cn/q="

# 指数行情: TSP CORE_INDEX_SYMBOLS(核心四只) + BENCHMARK_INDEX_SYMBOLS(板块基准)
# 自定义 YAML 源无法实现插件协议的 get_realtime_indices(), 指数走全市场快照内嵌:
# TSP _process_full_market_records 按 symbol 集合自动分流 index 记录
INDEX_SYMBOLS = [
    "000001.SH",  # 上证指数
    "399001.SZ",  # 深证成指
    "399006.SZ",  # 创业板指
    "000680.SH",  # 科创综指
    "000002.SH",  # A股指数 (SH 基准)
    "000688.SH",  # 科创50 (STAR 基准)
    "399107.SZ",  # 深证A指 (SZ/GEM 基准)
    "399102.SZ",  # 创业板综 (GEM 基准)
    "899050.BJ",  # 北证50 (BJ 基准)
]


def parse_qt_index(sym: str, text: str) -> dict | None:
    """解析腾讯指数行情 (字段布局与个股相同, 指数无换手/量纲不同)"""
    row = parse_qt(sym, text)
    if row is None:
        return None
    # 指数成交量单位为手(百股), 金额为万元; 指数无换手率/振幅语义, 置 0
    row["turnover_rate"] = 0.0
    return row


# ---------------- 实时快照 (腾讯 qt, 单股 5s TTL + 全市场后台刷新) ----------------

# 单股查询缓存 (自选股场景, 5s TTL)
_HQ_CACHE: dict[str, dict] = {}

# 全市场快照: 后台线程 90s 一轮全量刷新, 请求命中缓存秒回
# 背景: TSP quote_service._fetch_full_market_quotes 调 get_realtime() 无参,
#      腾讯批量限速 ~3 QPS, 5892 只一轮实测 65-80s, 同步等待会顶爆 TSP 的 60s timeout
_FULL_RT_TTL = 30.0  # 服务化后连接热, 实测一轮 10-13s, 30s TTL 数据足够新鲜
_FULL_RT_WORKERS = 8
_FULL_RT_STATE: dict[str, Any] = {
    "rows": [],          # 全市场行情列表
    "by_symbol": {},     # symbol -> row
    "last_ok": 0.0,      # 上次成功刷新时间
    "refreshing": False,
    "refresh_count": 0,
    "errors": 0,
}
_FULL_RT_LOCK = threading.Lock()
_INSTRUMENTS: list[str] | None = None

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_INSTRUMENTS_PATH = os.path.join(_BASE_DIR, "..", "data", "instruments", "instruments.parquet")


def _load_instruments() -> list[str]:
    """全市场代码表 (instruments.parquet, 首次调用加载后常驻)"""
    global _INSTRUMENTS
    if _INSTRUMENTS is None:
        try:
            df = pd.read_parquet(_INSTRUMENTS_PATH, columns=["symbol"])
            syms = [str(s) for s in df["symbol"].tolist() if s]
            _INSTRUMENTS = syms
            log.info("instruments loaded: %d symbols", len(syms))
        except Exception as e:  # noqa: BLE001
            log.warning("load instruments fail: %s", e)
            _INSTRUMENTS = []
    return _INSTRUMENTS


def _refresh_full_market() -> None:
    """全量拉一轮腾讯行情 (30 只/批 × 197 批, 8 并发, 实测 65-80s)"""
    from concurrent.futures import ThreadPoolExecutor

    symbols = _load_instruments()
    if not symbols:
        return
    t0 = time.time()
    sina_syms = [to_sina(s) for s in symbols]
    batches = [sina_syms[i:i + 30] for i in range(0, len(sina_syms), 30)]
    # 指数并进同一批刷新 (指数 9 只单独一批, 腾讯指数代码与个股同接口)
    batches.append([to_sina(s) for s in INDEX_SYMBOLS])
    raw_map: dict[str, str] = {}
    errors = 0

    def fetch(batch: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        body = http_get(f"{QT_QUOTE}{','.join(batch)}", retries=3)
        if not body:
            return out
        for line in body.splitlines():
            m = re.search(r'v_(\w+)="([^"]+)"', line)
            if m:
                out[m.group(1)] = f'"{m.group(2)}"'
        return out

    with ThreadPoolExecutor(max_workers=_FULL_RT_WORKERS) as ex:
        for out in ex.map(fetch, batches):
            if out:
                raw_map.update(out)
            else:
                errors += 1

    rows: list[dict] = []
    by_symbol: dict[str, dict] = {}
    for sym in symbols:
        body = raw_map.get(to_sina(sym))
        if not body:
            continue
        row = parse_qt(sym, body)
        if row:
            rows.append(row)
            by_symbol[sym] = row

    # 指数行情 (与个股同字段布局, TSP 按 symbol 集合自动分流为 index)
    index_rows: list[dict] = []
    for sym in INDEX_SYMBOLS:
        body = raw_map.get(to_sina(sym))
        if not body:
            continue
        row = parse_qt_index(sym, body)
        if row:
            index_rows.append(row)
            by_symbol[sym] = row

    with _FULL_RT_LOCK:
        if rows:
            _FULL_RT_STATE["rows"] = rows + index_rows
            _FULL_RT_STATE["by_symbol"] = by_symbol
            _FULL_RT_STATE["last_ok"] = time.time()
            _FULL_RT_STATE["refresh_count"] += 1
        _FULL_RT_STATE["errors"] = errors
        _FULL_RT_STATE["refreshing"] = False
    log.info(
        "full-market refresh #%d: %d/%d rows + %d indices in %.1fs (%d batch errors)",
        _FULL_RT_STATE["refresh_count"], len(rows), len(symbols),
        len(index_rows), time.time() - t0, errors,
    )


def _full_market_refresher() -> None:
    """后台守护线程: 每 90s 刷新一轮全市场快照 (启动后立即跑第一轮)"""
    while True:
        with _FULL_RT_LOCK:
            if _FULL_RT_STATE["refreshing"]:
                time.sleep(5)
                continue
            _FULL_RT_STATE["refreshing"] = True
        try:
            _refresh_full_market()
        except Exception as e:  # noqa: BLE001
            with _FULL_RT_LOCK:
                _FULL_RT_STATE["refreshing"] = False
            log.warning("full-market refresh fail: %s", e)
            time.sleep(10)
        time.sleep(_FULL_RT_TTL)


# 后台刷新线程经 FastAPI startup 事件拉起 (见文件底部 @app.on_event),
# 避免 import 时竞态 (parse_qt/qt_get 定义在模块后半部)


_RT_CACHE_TTL = 5.0  # 单股缓存秒数: 腾讯源本身 3-5s 延迟, 缓存 5s 保证端到端 10s 内且不放大请求量


@app.get("/realtime")
def realtime(symbol: str = "") -> dict:
    now = time.time()
    if symbol:
        cached = _HQ_CACHE.get(symbol)
        if cached and now - cached["t"] < _RT_CACHE_TTL:
            return {"data": [cached["row"]]}
        # 单股优先走全市场缓存 (90s 内), 过期才单独拉
        full = _FULL_RT_STATE["by_symbol"].get(symbol)
        if full and now - _FULL_RT_STATE["last_ok"] < _FULL_RT_TTL:
            return {"data": [full]}
        raw = qt_get([symbol])
        body = raw.get(to_sina(symbol))
        if body:
            row = parse_qt(symbol, body)
            if row:
                _HQ_CACHE[symbol] = {"t": now, "row": row}
                return {"data": [row]}
        return {"data": [cached["row"]] if cached else []}
    # 无参 = 全市场快照 (TSP _fetch_full_market_quotes 契约), 后台缓存直接秒回
    return {"data": _FULL_RT_STATE["rows"]}


# 腾讯 v_ 字段索引 (gbk 解码后按 ~ 切分)
# 1名称 2代码 3最新 4昨收 5今开 6成交量(手) ... 30时间 31涨跌 32涨跌% 33最高 34最低
# 36成交量 37成交额(万) 38换手% 39PE ... 41振幅% ... 43流通市值 44总市值 45PB 46涨停 47跌停
# 买五档: 9-18 (价量交替) 卖五档: 19-28


def _qt_ts_ms(ts: str) -> int | None:
    """腾讯行情时间 YYYYMMDDHHMMSS → epoch ms (北京时间口径, 对齐 TSP final_boundary_ms)。

    收盘定版依赖该字段: 快照 max(timestamp) 须达 15:00 边界才落盘, 缺失会导致
    定版永远确认不了 (quote_ts=None), 当日分区只能靠盘后管道校正。
    """
    if not ts:
        return None
    try:
        s = str(ts).strip()
        if len(s) < 14:
            return None
        dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S")
        # 北京时间 naive → UTC epoch 毫秒 (减 8h), 不依赖服务器本地时区
        return int((dt - datetime(1970, 1, 1)).total_seconds() * 1000) - 8 * 3600 * 1000
    except (ValueError, TypeError):
        return None


def parse_qt(sym: str, text: str) -> dict | None:
    try:
        m = re.search(r'"([^"]+)"', text)
        if not m:
            return None
        p = m.group(1).split("~")
        if len(p) < 48 or not p[3]:
            return None
        def f(i):
            try:
                v = float(p[i])
                return v if v != -1 else 0.0
            except (ValueError, IndexError):
                return 0.0
        last, prev = f(3), f(4)
        chg = f(31)
        return {
            "symbol": sym, "name": p[1],
            "last_price": last, "prev_close": prev,
            "open": f(5), "high": f(33), "low": f(34),
            "volume": f(36) * 100, "amount": f(37) * 10000,
            "change_pct": f(32) / 100, "change_amount": chg,
            "amplitude": f(41) / 100, "turnover_rate": f(38) / 100,
            "timestamp": _qt_ts_ms(p[30]),
        }
    except Exception:  # noqa: BLE001
        return None


def parse_qt_depth5(sym: str, text: str) -> dict | None:
    """腾讯五档: 买一价9 量10 买二价11 量12... 卖一价19 量20..."""
    try:
        m = re.search(r'"([^"]+)"', text)
        if not m:
            return None
        p = m.group(1).split("~")
        if len(p) < 48:
            return None
        def fv(i):
            try:
                return float(p[i])
            except (ValueError, IndexError):
                return 0.0
        bids = [[fv(9 + k * 2), fv(10 + k * 2)] for k in range(5)]
        asks = [[fv(19 + k * 2), fv(20 + k * 2)] for k in range(5)]
        return {"symbol": sym, "bids": bids, "asks": asks}
    except Exception:  # noqa: BLE001
        return None


def qt_get(symbols: list[str]) -> dict[str, str]:
    """批量拉腾讯行情原文, 返回 {新浪代码: "行情体"}"""
    out: dict[str, str] = {}
    syms = [to_sina(s) for s in symbols]
    for i in range(0, len(syms), 30):
        batch = syms[i:i + 30]
        qs = ",".join(batch)
        body = http_get(f"{QT_QUOTE}{qs}", retries=4)
        if not body:
            continue
        try:
            for line in body.splitlines():
                m = re.search(r'v_(\w+)="([^"]+)"', line)
                if m:
                    out[m.group(1)] = f'"{m.group(2)}"'
        except Exception as e:  # noqa: BLE001
            log.warning("qt batch fail: %s", e)
    return out


# ---------------- 分钟K (腾讯 m1 主源 + 新浪 5 分钟K 降级) ----------------
QT_MKLINE = "http://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline"


def qt_minute_rows(sym: str, count: int = 320) -> list[dict]:
    """拉腾讯 1 分钟K。m1 数组: [时间YYYYMMDDHHMM, 开, 收, 高, 低, 量(手)]
    注意: 腾讯 mkline 高峰/被限流时响应 12-15s, timeout 用 20s。"""
    s = to_sina(sym)
    body = http_get(f"{QT_MKLINE}?param={s},m1,,{count}", retries=2, timeout=20.0)
    if not body:
        return []
    try:
        import json as _json
        d = _json.loads(body)
        node = d.get("data", {}).get(s, {})
        mk = node.get("m1") or []
        rows = []
        for it in mk:
            if len(it) < 6:
                continue
            t = str(it[0])
            if len(t) == 12:
                dt = f"{t[:4]}-{t[4:6]}-{t[6:8]} {t[8:10]}:{t[10:12]}:00"
            else:
                dt = t
            try:
                rows.append({
                    "symbol": sym, "datetime": dt,
                    "open": float(it[1]), "close": float(it[2]),
                    "high": float(it[3]), "low": float(it[4]),
                    "volume": float(it[5]) * 100,
                })
            except (ValueError, TypeError):
                continue
        return rows
    except Exception as e:  # noqa: BLE001
        log.warning("qt minute %s fail: %s", s, e)
        return []


def sina_minute_rows(sym: str, count: int = 320) -> list[dict]:
    """新浪 5 分钟K (腾讯 m1 失败时的降级源)。
    scale=5 无 1 分钟粒度, 返回 5 分钟K (聚合近似)。"""
    s = to_sina(sym)
    n = max(2, min(count // 5 + 8, 1023))
    body = http_get(f"{SINA_KLINE}?symbol={s}&scale=5&ma=no&datalen={n}", retries=2, timeout=12.0)
    if not body:
        return []
    try:
        import json as _json
        arr = _json.loads(body.strip())
        rows = []
        for it in arr:
            try:
                dt = str(it.get("day", ""))[:16] + ":00"
                rows.append({
                    "symbol": sym, "datetime": dt,
                    "open": float(it.get("open", 0) or 0),
                    "high": float(it.get("high", 0) or 0),
                    "low": float(it.get("low", 0) or 0),
                    "close": float(it.get("close", 0) or 0),
                    "volume": float(it.get("volume", 0) or 0),
                })
            except (ValueError, TypeError):
                continue
        return rows
    except Exception as e:  # noqa: BLE001
        log.warning("sina minute %s fail: %s", s, e)
        return []


def minute_rows(sym: str, count: int = 320) -> list[dict]:
    """分钟K: 腾讯 m1 优先, 失败降级新浪 5 分钟K"""
    rows = qt_minute_rows(sym, count)
    if rows:
        return rows
    return sina_minute_rows(sym, count)


@app.post("/minute")
def minute(req: BatchReq) -> dict:
    rows: list[dict] = []
    for sym in req.symbols[:50]:
        rows.extend(minute_rows(sym, 320))
    log.info("minute %d syms -> %d rows", len(req.symbols), len(rows))
    return {"data": rows}


# ---------------- 全量分钟 (与 minute 同形, 当日窗口批量) ----------------
@app.post("/full_minute")
def full_minute(req: BatchReq) -> dict:
    rows: list[dict] = []
    for sym in req.symbols[:50]:
        rows.extend(minute_rows(sym, 320))
    log.info("full_minute %d syms -> %d rows", len(req.symbols), len(rows))
    return {"data": rows}


# ---------------- 五档盘口 (腾讯 qt, asks/bids 嵌套数组契约) ----------------
@app.post("/depth5")
def depth5(req: BatchReq) -> dict:
    rows: list[dict] = []
    for i in range(0, len(req.symbols[:50]), 30):
        batch = req.symbols[i:i + 30]
        raw = qt_get(batch)
        for sym in batch:
            body = raw.get(to_sina(sym))
            if not body:
                continue
            row = parse_qt_depth5(sym, body)
            if row:
                rows.append({
                    "code": sym, "sell": row["asks"], "buy": row["bids"],
                })
    return {"data": rows}


# ---------------- 财务 (新浪财务页: 指标页网页版 + 三大报表 vDOWN 下载版) ----------------
# 网络实测 (2026-11-17): HTTPS 出站已恢复, 新浪财务接口可用。
#   指标页   https://money.finance.sina.com.cn/corp/go.php/vFD_FinancialGuideLine/stockid/{code}/ctrl/{year}/displaytype/4.phtml
#            (网页版可达; vDOWN_FinancialGuideLine 恒 0B 不可用)
#   利润表   vDOWN_ProfitStatement (vFD_ProfitSheet 网页版恒 0B, 下载版正常)
#   资产负债表 vDOWN_BalanceSheet (网页版与下载版均可, 统一走下载版)
#   现金流量表 vDOWN_CashFlow
# vDOWN 一次返回全部报告期 (2020 至今), 单只 ~0.3s。
SINA_FIN_GUIDE = "https://money.finance.sina.com.cn/corp/go.php/vFD_FinancialGuideLine/stockid/{code}/ctrl/{year}/displaytype/4.phtml"
SINA_VDOWN = "https://money.finance.sina.com.cn/corp/go.php/vDOWN_{sheet}/displaytype/4/stockid/{code}/ctrl/all.phtml"

# vDOWN 报表行名 → TSP canonical 列 (对照 fuyao provider 字段映射, 单位: 元)
_INCOME_ROWS = {
    "营业收入": "revenue",
    "营业成本": "operating_cost",
    "销售费用": "selling_expense",
    "管理费用": "admin_expense",
    "研发费用": "rd_expense",
    "三、营业利润": "operating_profit",
    "财务费用": "financial_expense",
    "四、利润总额": "total_profit",
    "减：所得税费用": "income_tax",
    "五、净利润": "net_income",
    "归属于母公司所有者的净利润": "net_income_attributable",
    "基本每股收益(元/股)": "basic_eps",
}
_BALANCE_ROWS = {
    "货币资金": "cash_and_equivalents",
    "应收账款": "accounts_receivable",
    "流动资产合计": "total_current_assets",
    "非流动资产合计": "total_non_current_assets",
    "资产总计": "total_assets",
    "负债合计": "total_liabilities",
    "归属于母公司股东权益合计": "total_equity",
}
_CASHFLOW_ROWS = {
    "经营活动产生的现金流量净额": "net_operating_cash_flow",
    "投资活动产生的现金流量净额": "net_investing_cash_flow",
    "筹资活动产生的现金流量净额": "net_financing_cash_flow",
    "购建固定资产、无形资产和其他长期资产所支付的现金": "capex",
    "五、现金及现金等价物净增加额": "net_cash_change",
}


def _num(text: str | None) -> float | None:
    """'1,234.56' → 1234.56; '--'/'' → None"""
    if text is None:
        return None
    t = text.strip().replace(",", "")
    if not t or t == "--":
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _fin_years() -> list[int]:
    """指标页按年拉: 近 4 年足够覆盖 TSP 历史累积需求"""
    return [datetime.now().year - i for i in range(4)]


def _announce_deadline(period_end: str) -> str:
    """按报告期推 A 股法定最晚披露日 (公告日上界, 宁晚勿早 → 无未来函数)。

    Q1(03-31)→04-30, Q2(06-30)→08-31, Q3(09-30)→10-31, Q4(12-31)→次年04-30。
    新浪指标页无公告日字段, 用法定时限做保守近似; 实际公告日更早,
    因子可见时点最多晚 1-2 个月, 但绝不会提前看到未披露数据。
    """
    y, m = int(period_end[:4]), int(period_end[5:7])
    if m == 3:
        return f"{y}-04-30"
    if m == 6:
        return f"{y}-08-31"
    if m == 9:
        return f"{y}-10-31"
    return f"{y + 1}-04-30"


def financial_metrics_rows(sym: str) -> list[dict]:
    """指标页网页版解析: 每年一页, 行=指标, 列=报告期 → 转置成 (period_end, 指标) 行。"""
    code = sym.split(".")[0]
    # 行名 → TSP 列 (新浪百分数值原样保留, TSP 因子按 % 消费)
    guide_rows = {
        "摊薄每股收益(元)": "eps_basic",
        "加权净资产收益率(%)": "roe",
        "主营业务利润率(%)": "gross_margin",
        "销售净利率(%)": "net_margin",
        "资产负债率(%)": "debt_to_asset_ratio",
        "主营业务收入增长率(%)": "revenue_yoy",
        "净利润增长率(%)": "net_income_yoy",
        "每股净资产_调整后(元)": "bps",
    }
    out: dict[str, dict] = {}
    for year in _fin_years():
        html = http_get(SINA_FIN_GUIDE.format(code=code, year=year), retries=2, timeout=15.0)
        if not html or "FinancialGuideLine" not in html and "财务指标" not in html:
            continue
        m = re.search(r'<table[^>]*id="BalanceSheetNewTable0"[^>]*>(.*?)</table>', html, re.S)
        if not m:
            continue
        periods: list[str] = []
        data: dict[str, list[str | None]] = {}
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S):
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)
            cells = [re.sub(r"<[^>]+>|\s+", "", c).strip() for c in cells]
            if not cells:
                continue
            if cells[0] == "报告日期":
                periods = [c for c in cells[1:] if c]
                continue
            if cells[0] in guide_rows:
                vals = cells[1:]
                data[cells[0]] = [vals[i] if i < len(vals) else None for i in range(len(periods))]
        for i, p in enumerate(periods):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", p):
                continue
            row = out.setdefault(p, {
                "symbol": sym, "period_end": p,
                "announce_date": _announce_deadline(p),
            })
            for src, dst in guide_rows.items():
                if src in data:
                    row[dst] = _num(data[src][i])
    # 过滤全空指标行 (只有 symbol/period_end 无任何数值)
    return [r for r in out.values() if any(v is not None for k, v in r.items() if k not in ("symbol", "period_end"))]


def financial_sheet_rows(sym: str, sheet: str, rows_map: dict[str, str]) -> list[dict]:
    """vDOWN 下载版解析: TSV, 首行=报表日期, 后续行=科目 → 转置成 (period_end, 科目) 行。"""
    code = sym.split(".")[0]
    text = http_get(SINA_VDOWN.format(sheet=sheet, code=code), retries=2, timeout=20.0)
    if not text or "报表日期" not in text:
        return []
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 3:
        return []
    header = lines[0].split("\t")
    periods = [p for p in header[1:] if re.fullmatch(r"\d{8}", p)]
    if not periods:
        return []
    # 列对齐: header 第 1..N 列对应 periods
    out: dict[str, dict] = {}
    for ln in lines[2:]:  # 跳过报表日期行与"单位"行
        parts = ln.split("\t")
        name = parts[0].strip()
        if name not in rows_map:
            continue
        for i, p in enumerate(periods):
            val = _num(parts[i + 1]) if i + 1 < len(parts) else None
            if val is None:
                continue
            row = out.setdefault(p, {"symbol": sym, "period_end": f"{p[:4]}-{p[4:6]}-{p[6:8]}"})
            row[rows_map[name]] = val
    return [out[p] for p in sorted(out, reverse=True)]


def _fin_scope_filter(symbols: list[str]) -> list[str]:
    """财务同步范围过滤: 除北交所/ST（转债不在股票池）。

    用户约定 (2026-12-02): 沪深全量财报 (含创业板 30 / 科创板 688),
    仅剔除北交所与 ST。ST 用全市场快照名称判断 (90s 刷新, 覆盖足够新)。
    """
    out = []
    for s in symbols:
        if s.endswith(".BJ"):
            continue
        out.append(s)
    # ST 过滤: 名称含 ST (快照 by_symbol 里有 name)
    st_set = set()
    for s in out:
        row = _FULL_RT_STATE["by_symbol"].get(s)
        if row and "ST" in str(row.get("name", "")).upper():
            st_set.add(s)
    if st_set:
        log.info("financial scope: filter %d ST symbols", len(st_set))
    return [s for s in out if s not in st_set]


@app.post("/financial")
def financial(req: BatchReq) -> dict:
    """财务数据: table=metrics/income/balance_sheet/cash_flow (新浪财务页)。

    shares 表新浪无对应接口 → 返回空 (TSP 侧合并写入保留存量)。
    vDOWN 全报告期一次拿齐, latest 参数不影响返回行数 (TSP 侧自行按
    period_end 合并); metrics 指标页按年拉 4 年。
    范围过滤: 北交所/科创板/创业板/ST 之外的主板标的。
    """
    from concurrent.futures import ThreadPoolExecutor

    table = req.table or "metrics"
    if table == "shares":
        return {"data": []}

    symbols = _fin_scope_filter(req.symbols[:100])

    def fetch_one(sym: str) -> list[dict]:
        try:
            if table == "metrics":
                return financial_metrics_rows(sym)
            if table == "income":
                return financial_sheet_rows(sym, "ProfitStatement", _INCOME_ROWS)
            if table == "balance_sheet":
                return financial_sheet_rows(sym, "BalanceSheet", _BALANCE_ROWS)
            if table == "cash_flow":
                return financial_sheet_rows(sym, "CashFlow", _CASHFLOW_ROWS)
        except Exception as e:  # noqa: BLE001
            log.warning("financial %s %s fail: %s", table, sym, e)
        return []

    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for r in ex.map(fetch_one, symbols):
            rows.extend(r)
    log.info("financial %s %d syms -> %d rows", table, len(symbols), len(rows))
    return {"data": rows}


# ---------------- 板块成分 (东方财富 push2: 概念 t:3 / 行业 t:2) ----------------
# 东财板块两级形态: 目录 (m:90+t:N) + 成分股 (fs=b:BKxxxx)。全量聚合在
# aksource 侧完成 (1050 个板块 × 逐板块分页拉取, 一次约 1100+ 请求, 放
# TSP 侧拉取配方里做会顶爆单次拉取超时), 聚合后反转为「股票 → 板块清单」
# 与 TSP 扩展表行结构对齐。
#
# 性能要点: 逐次新建连接请求东财 (DNS 慢) 单次 13s+, 复用 Client 连接池后
# 0.02s/请求 —— 全量刷新专用长连 Client, 用完即关。响应体为 UTF-8 JSON
# (不走 http_get: 它按 GBK 解码, 会把板块名变乱码)。
EM_CLIST = "https://push2.eastmoney.com/api/qt/clist/get"

# 板块缓存: 10 分钟 TTL (全量成员拉取一轮 ~1100 请求, TSP 侧 1440 分钟
# 日程一次足够新鲜)
_BOARDS_TTL = 600.0
# 按 kind (concept/industry) 分别缓存: {kind: {"rows": [...], "last_ok": t}}
_BOARDS_CACHE: dict[str, dict] = {}
_BOARDS_LOCK = threading.Lock()


def _em_client() -> Any:
    """东财专用长连 Client (直连 + 连接池复用)。"""
    import httpx

    return httpx.Client(timeout=10.0, trust_env=False, headers=HEADERS)


def _em_get_json(client: Any, url: str, retries: int = 3) -> dict | None:
    """东财 clist 请求。偶发空响应 (~1/4) 与瞬时失败靠重试覆盖。"""
    for i in range(retries):
        try:
            r = client.get(url)
            if r.status_code == 200 and r.content.strip():
                return r.json()
        except Exception:  # noqa: BLE001
            pass
        if i < retries - 1:
            time.sleep(0.4)
    return None


def _em_board_catalog(client: Any, kind: str) -> list[dict]:
    """板块目录: kind=concept (m:90+t:3) / industry (m:90+t:2)。

    返回 [{"bk": "BK1036", "name": "半导体", "members": [...]}], 分页 pz=100。
    """
    t = "3" if kind == "concept" else "2"
    out: list[dict] = []
    pn = 1
    while pn <= 20:
        url = (
            f"{EM_CLIST}?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f12"
            f"&fs=m:90+t:{t}&fields=f12,f14"
        )
        d = _em_get_json(client, url)
        diff = ((d or {}).get("data") or {}).get("diff") or []
        for it in diff:
            bk, name = str(it.get("f12") or "").strip(), str(it.get("f14") or "").strip()
            if bk.startswith("BK") and name:
                out.append({"bk": bk, "name": name, "members": []})
        if len(diff) < 100:
            break
        pn += 1
    return out


def _em_board_members(client: Any, bk: str) -> list[dict]:
    """单板块成分股: [{"code": "600519", "name": "贵州茅台"}, ...], 分页 pz=100。"""
    out: list[dict] = []
    pn = 1
    while pn <= 60:
        url = (
            f"{EM_CLIST}?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f12"
            f"&fs=b:{bk}&fields=f12,f14"
        )
        d = _em_get_json(client, url)
        diff = ((d or {}).get("data") or {}).get("diff") or []
        for it in diff:
            code, name = str(it.get("f12") or "").strip(), str(it.get("f14") or "").strip()
            if code and name:
                out.append({"code": code, "name": name})
        if len(diff) < 100:
            break
        pn += 1
    return out


def _refresh_boards(kind: str) -> tuple[list[dict], int, int]:
    """全量刷新一类板块: 目录 + 逐板块成分 (8 并发)。

    返回 (rows, ok, total): rows 为反转行, ok = 拿到成分的板块数,
    total = 目录板块总数。ok/total 供端点做质量门禁判定。
    """
    from concurrent.futures import ThreadPoolExecutor

    client = _em_client()
    try:
        catalog = _em_board_catalog(client, kind)
        if not catalog:
            raise RuntimeError("板块目录拉取失败 (东方财富接口不可达)")

        def fetch(entry: dict) -> None:
            entry["members"] = _em_board_members(client, entry["bk"])

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(fetch, catalog))
    finally:
        client.close()

    # 反转: 股票 → 板块名清单 (跟随目录顺序, 拼接结果稳定)
    rows = _boards_rows(catalog)
    ok = sum(1 for e in catalog if e["members"])
    log.info(
        "boards %s refresh: %d boards (%d ok), %d stocks",
        kind, len(catalog), ok, len(rows),
    )
    return rows, ok, len(catalog)


def _boards_rows(catalog: list[dict]) -> list[dict]:
    """目录+成分反转成「股票 → 板块清单」行 (东财/新浪共用)。"""
    agg: dict[str, dict] = {}
    for e in catalog:
        for m in e["members"]:
            row = agg.get(m["code"])
            if row is None:
                row = {"股票代码": m["code"], "股票简称": m["name"], "_labels": []}
                agg[m["code"]] = row
            if e["name"] not in row["_labels"]:
                row["_labels"].append(e["name"])
    return [
        {
            "股票代码": r["股票代码"],
            "股票简称": r["股票简称"],
            "board_list": ";".join(r["_labels"]),
        }
        for r in agg.values()
    ]


# ---------------- 板块成分降级源 (新浪: 东财 clist 被风控时自动切换) ----------------
# 新浪行业/概念目录 + 成分股接口与东财同构, 数据口径略有差异但作为
# 扩展表 (概念/行业归属) 完全可用。目录页 GBK 编码 (http_get 已按 GBK 解码),
# 成分接口返回 UTF-8 JSON 数组。
SINA_HY_CATALOG = "http://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php"
SINA_GN_CATALOG = "http://vip.stock.finance.sina.com.cn/q/view/newFLJK.php?param=class"
SINA_NODE_DATA = (
    "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
    "/Market_Center.getHQNodeData"
)


def _sina_board_catalog(kind: str) -> list[dict]:
    """新浪板块目录: 行业 newSinaHy / 概念 newFLJK。

    返回 [{"bk": "new_blhy", "name": "玻璃行业", "count": 19, "members": []}]
    (count = 目录第 3 字段成分股数, 用于成分分页上界)。
    """
    url = SINA_HY_CATALOG if kind == "industry" else SINA_GN_CATALOG
    text = http_get(url, retries=2, timeout=15.0)
    if not text:
        return []
    m = re.search(r"=\s*(\{.*\})\s*$", text, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return []
    out: list[dict] = []
    for node_id, val in (data or {}).items():
        parts = str(val).split(",")
        if len(parts) < 3:
            continue
        name = parts[1].strip()
        try:
            count = int(parts[2])
        except ValueError:
            count = 0
        if node_id and name:
            out.append({"bk": node_id, "name": name, "count": count, "members": []})
    return out


def _sina_board_members(client: Any, node_id: str, count: int) -> list[dict]:
    """新浪板块成分股: [{"code": "600176", "name": "中国巨石"}, ...], 分页 100/页。"""
    pages = max(1, min((count + 99) // 100 or 1, 60))
    out: list[dict] = []
    for pn in range(1, pages + 1):
        url = f"{SINA_NODE_DATA}?node={node_id}&num=100&page={pn}&sort=symbol&asc=1"
        rows = None
        for _ in range(3):
            try:
                r = client.get(url)
                if r.status_code == 200 and r.content.strip():
                    rows = r.json()
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)
        if not rows:
            break
        for it in rows:
            code = str(it.get("code") or "").strip()
            name = str(it.get("name") or "").strip()
            if code and name:
                out.append({"code": code, "name": name})
        if len(rows) < 100:
            break
    return out


def _refresh_boards_sina(kind: str) -> tuple[list[dict], int, int]:
    """新浪降级全量刷新: 目录 + 逐板块成分 (8 并发)。

    返回 (rows, ok, total), 同 _refresh_boards —— 新浪目录天然比东财小
    (行业 49 vs 496, 概念 200 vs 562), 成功率按自身目录口径计算,
    门禁阈值两边一致适用。
    """
    from concurrent.futures import ThreadPoolExecutor

    catalog = _sina_board_catalog(kind)
    if not catalog:
        raise RuntimeError("板块目录拉取失败 (新浪接口也不可达)")

    client = _em_client()
    try:
        def fetch(entry: dict) -> None:
            entry["members"] = _sina_board_members(
                client, entry["bk"], entry.get("count", 0)
            )

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(fetch, catalog))
    finally:
        client.close()

    rows = _boards_rows(catalog)
    ok = sum(1 for e in catalog if e["members"])
    log.info(
        "boards %s refresh (sina fallback): %d boards (%d ok), %d stocks",
        kind, len(catalog), ok, len(rows),
    )
    return rows, ok, len(catalog)


BOARDS_MIN_OK_RATIO = 0.90  # 板块成分成功率门禁: 低于阈值拒绝返回 (防残缺数据污染 snapshot 表)


@app.get("/boards")
def boards(kind: str = "concept") -> dict:
    """板块成分聚合: kind=concept (概念) / industry (行业)。

    输出行: {股票代码, 股票简称, board_list} — board_list 为该股归属的
    全部板块名, ";" 分隔。TSP 侧 field_map 把 board_list 映射到目标列
    (概念表 → 所属概念 / 行业表 → 所属同花顺行业)。缓存 10 分钟。

    质量门禁: 成分拉取成功的板块占比 < 90% 时返回空 data + error,
    不写缓存 (TSP 侧 fetch_and_ingest 对空行抛错, 残缺数据不会 merge
    进 snapshot 表)。东财被风控部分拉空 / 新浪降级源目录不全均适用。
    """
    kind = (kind or "concept").strip().lower()
    if kind not in ("concept", "industry"):
        return {"data": [], "error": "kind 必须为 concept 或 industry"}

    with _BOARDS_LOCK:
        st = _BOARDS_CACHE.get(kind)
        if st and st["rows"] and time.time() - st["last_ok"] < _BOARDS_TTL:
            return {"data": st["rows"]}

    # 主路: 东财 push2 clist; 被风控/不可达时降级新浪目录+成分接口
    # 两源统一返回 (rows, ok, total), 端点按成功率门禁判定
    try:
        rows, ok, total = _refresh_boards(kind)
    except Exception as e:  # noqa: BLE001
        log.warning("boards %s 东财源失败 (%s), 切换新浪降级源", kind, e)
        try:
            rows, ok, total = _refresh_boards_sina(kind)
        except Exception as e2:  # noqa: BLE001
            log.error("boards %s 新浪降级源也失败: %s", kind, e2)
            return {"data": [], "error": f"板块拉取失败: 东财源 ({e}); 新浪降级源 ({e2})"}

    if total <= 0 or ok < total * BOARDS_MIN_OK_RATIO:
        msg = f"板块拉取不完整 ({ok}/{total} 板块有成分), 拒绝返回残缺数据"
        log.warning("boards %s 质量门禁拦截: %s", kind, msg)
        return {"data": [], "error": msg}

    with _BOARDS_LOCK:
        _BOARDS_CACHE[kind] = {"rows": rows, "last_ok": time.time()}
    return {"data": rows}


# ---------------------------------------------------------------------------
# 涨停板三池 (东方财富 push2ex): 涨停池 / 炸板池 / 跌停池
# ---------------------------------------------------------------------------

# 直连 HTTP (本机 push2ex HTTPS 不稳, HTTP 稳定实测可用)
EM_ZT_BASE = "http://push2ex.eastmoney.com"
EM_ZT_UT = "7eea3edcaed734bea9cbfc24409ed989"

# 三池缓存: {pool: {date: {"rows": [...], "last_ok": t}}}; 当日盘中 TTL 5 分钟
_ZT_POOLS = {
    "zt": "getTopicZTPool",     # 涨停池
    "zb": "getTopicZBPool",     # 炸板池 (触涨停后打开)
    "dt": "getTopicDTPool",     # 跌停池
}
_ZT_TTL_INTRADAY = 300.0       # 当日盘中 5 分钟
_ZT_TTL_HISTORY = 3600.0 * 24  # 历史日期 (不会再变) 24 小时
_ZT_CACHE: dict[tuple[str, str], dict] = {}
_ZT_LOCK = threading.Lock()


def _zt_pool_date(date_str: str | None) -> str:
    """规范化日期参数: YYYYMMDD; 缺省取今天 (北京时间)。"""
    if date_str:
        s = re.sub(r"\D", "", date_str)
        if len(s) == 8:
            return s
    return datetime.now().strftime("%Y%m%d")


def _fetch_zt_pool(pool: str, d: str) -> list[dict]:
    """拉取单池全量 (分页聚合)。返回行 list; 失败抛 RuntimeError。"""
    ep = _ZT_POOLS[pool]
    sort_map = {"zt": "fbt%3Aasc", "zb": "fbt%3Aasc", "dt": "fund%3Aasc"}
    rows: list[dict] = []
    page = 0
    while page < 30:
        url = (
            f"{EM_ZT_BASE}/{ep}?ut={EM_ZT_UT}&dpt=wz.ztzt"
            f"&Pageindex={page}&pagesize=200&sort={sort_map[pool]}&date={d}"
        )
        for attempt in range(3):
            try:
                r = _requests_mod.get(url, headers=HEADERS, timeout=8)
                if r.status_code == 200 and r.content.strip():
                    break
            except _requests_exc:  # noqa: BLE001
                pass
            if attempt < 2:
                time.sleep(0.5)
        else:
            raise RuntimeError(f"东财{pool}池接口不可达 (date={d})")
        try:
            payload = r.json()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"东财{pool}池响应解析失败: {e}") from e
        data = payload.get("data") or {}
        batch = data.get("pool") or []
        rows.extend(batch)
        total = int(data.get("tc") or 0)
        if len(rows) >= total or not batch:
            break
        page += 1
    return rows


def _fmt_time(hhmmss) -> str | None:
    """92500 → '09:25:00'"""
    if hhmmss is None:
        return None
    try:
        s = str(int(hhmmss)).zfill(6)
        return f"{s[0:2]}:{s[2:4]}:{s[4:6]}"
    except (ValueError, TypeError):
        return None


def _zt_rows(pool: str, date_str: str) -> list[dict]:
    """拉取并整形单池: 东财字段 → 中文列 (与 ext 表字段对齐)。"""
    raw = _fetch_zt_pool(pool, date_str)
    rows: list[dict] = []
    for it in raw:
        zttj = it.get("zttj") or {}
        mkt = it.get("m")
        row = {
            "股票代码": str(it.get("c") or ""),
            "股票简称": str(it.get("n") or ""),
            "交易所": ("SH" if mkt == 1 else "SZ") if mkt is not None else None,
            "最新价": (it.get("p") or 0) / 1000.0,
            "涨跌幅": it.get("zdp"),
            "成交额": it.get("amount"),
            "流通市值": it.get("ltsz"),
            "总市值": it.get("tshare"),
            "换手率": it.get("hs"),
            "所属行业": it.get("hybk"),
            "首次封板时间": _fmt_time(it.get("fbt")),
            "最后封板时间": _fmt_time(it.get("lbt")),
            "炸板次数": it.get("zbc"),
            "封板资金": it.get("fund"),
            "连板数": it.get("lbc"),
            "涨停统计": (
                f"{zttj.get('ct')}/{zttj.get('days')}"
                if zttj else None
            ),
        }
        if pool == "zb":  # 炸板池专有: 涨停价 / 振幅 / 涨速
            row["涨停价"] = (it.get("ztp") or 0) / 1000.0
            row["振幅"] = it.get("zf")
            row["涨速"] = it.get("zs")
        if pool == "dt":  # 跌停池专有
            row["封单资金"] = it.get("fund")
        rows.append(row)
    return rows


@app.get("/zt_pool")
def zt_pool(
    pool: str = "zt",
    date: str | None = None,
    refresh: bool = False,
) -> dict:
    """涨停板三池 (东方财富 push2ex)。

    pool: zt=涨停池 / zb=炸板池 / dt=跌停池
    date: YYYYMMDD, 缺省当日 (盘中为准)
    输出行: 股票代码/简称/最新价/涨跌幅/换手率/封板资金/首次封板时间/
            炸板次数/连板数/涨停统计/所属行业 等 (炸板池另有涨停价/振幅)。
    当日缓存 5 分钟, 历史日期缓存 24 小时; refresh=true 强制绕过缓存。
    """
    pool = (pool or "zt").strip().lower()
    if pool not in _ZT_POOLS:
        return {"data": [], "error": "pool 必须为 zt / zb / dt"}
    d = _zt_pool_date(date)
    today = datetime.now().strftime("%Y%m%d")
    is_today = d == today

    key = (pool, d)
    if not refresh:
        with _ZT_LOCK:
            st = _ZT_CACHE.get(key)
            ttl = _ZT_TTL_INTRADAY if is_today else _ZT_TTL_HISTORY
            if st and time.time() - st["last_ok"] < ttl:
                return {"data": st["rows"], "date": d, "pool": pool}

    try:
        rows = _zt_rows(pool, d)
    except RuntimeError as e:
        with _ZT_LOCK:
            stale = _ZT_CACHE.get(key)
        if stale:  # 上游抖动时回退旧数据 (标 stale)
            return {"data": stale["rows"], "date": d, "pool": pool, "stale": True}
        return {"data": [], "error": str(e), "date": d, "pool": pool}

    with _ZT_LOCK:
        _ZT_CACHE[key] = {"rows": rows, "last_ok": time.time()}
    log.info("zt_pool %s %s: %d rows", pool, d, len(rows))
    return {"data": rows, "date": d, "pool": pool}


# ---------------------------------------------------------------------------
# 资金流向 (新浪 vip.stock.finance): 个股排行 / 板块资金 / 个股历史
# ---------------------------------------------------------------------------

SINA_MF = "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow"

_MF_TTL = 300.0  # 盘中 5 分钟 (与东财口径一致)
_MF_CACHE: dict[str, dict] = {}
_MF_LOCK = threading.Lock()


def _mf_get(path: str, params: str) -> list | None:
    """新浪 MoneyFlow 请求 (宽松 JSON → 标准 JSON 解析)。失败返回 None。"""
    url = f"{SINA_MF}.{path}?{params}"
    for attempt in range(3):
        try:
            r = _requests_mod.get(url, headers=HEADERS, timeout=10)
            if r.status_code == 200 and r.content.strip():
                raw = r.text.strip()
                # 新浪返回宽松 JSON (键不带引号): {symbol:"sz000001",...}
                # 标准化后解析; json.loads 直接吃多数场景, 失败时引号修补重试
                import json as _json
                try:
                    data = _json.loads(raw)
                    return data if isinstance(data, list) else None
                except ValueError:
                    fixed = re.sub(r'([{,])(\w+)\s*:', r'\1"\2":', raw)
                    data = _json.loads(fixed)
                    return data if isinstance(data, list) else None
        except (ValueError, _requests_exc):  # noqa: BLE001
            pass
        if attempt < 2:
            time.sleep(0.5)
    return None


def _mf_stock_rows(num: int = 200) -> list[dict]:
    """个股资金流排行 (今日, 净流入降序)。

    输出列: 股票代码/简称/最新价/涨跌幅/成交额/流入额/流出额/净流入/
            净流入率/特大单净额/大单净额/中单净额/小单净额/换手率
    """
    rows = _mf_get(
        "ssl_bkzj_ssggzj",
        f"page=1&num={num}&sort=netamount&asc=0&bankuai=&shichang=",
    )
    out: list[dict] = []
    for it in rows or []:
        def _f(key: str) -> float | None:
            v = it.get(key)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        sym = str(it.get("symbol") or "")
        out.append({
            "股票代码": sym,
            "股票简称": str(it.get("name") or ""),
            "最新价": _f("trade"),
            "涨跌幅": round((_f("changeratio") or 0.0) * 100.0, 4),
            "成交额": _f("amount"),
            "流入额": _f("inamount"),
            "流出额": _f("outamount"),
            "净流入": _f("netamount"),
            "净流入率": _f("ratioamount"),
            "特大单净额": _f("r0_net"),
            "大单净额": _f("r1_net"),
            "中单净额": _f("r2_net"),
            "小单净额": _f("r3_net"),
            "换手率": _f("turnover"),
        })
    return out


def _mf_board_rows(kind: str = "hangye") -> tuple[list[dict], str | None]:
    """板块资金流排行: 东财 datacenter 报表主源, 新浪 fallback (48)。

    返回 (rows, data_date):
      data_date = 数据实际所属交易日 (东财报表 TRADE_DATE)。RPT_INDUSTRY_FUNDFLOW
      是盘后定稿报表, 盘中查当日返回空 → 逐日回退取最近有数据日, 此时数据
      属于历史日而非今日。显式携带 data_date 让消费端 (TSP ext_pull) 校验
      「数据日期 == 目标分区日期」, 拒绝把旧日数据写进今日分区 (2026-11-30
      实测: 11-30 全天 11 批拉的全是 11-27 定稿值, 日期错位根因)。
      新浪 fallback 是当日快照接口, data_date=None (不校验)。
    """
    # ---- 东财主源 ----
    try:
        rows, data_date = _em_board_flow_rows()
        if rows:
            return rows, data_date
    except Exception as e:  # noqa: BLE001
        log.warning("东财板块资金流失败, 回退新浪: %s", e)
    # ---- 新浪降级 (原实现) ----
    rows = _mf_get(
        "ssl_bkzj_bk",
        f"page=1&num=100&sort=netamount&asc=0&fenlei={kind}",
    )
    out: list[dict] = []
    for it in rows or []:
        def _f(key: str) -> float | None:
            v = it.get(key)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        out.append({
            "板块代码": str(it.get("category") or ""),
            "板块名称": str(it.get("name") or ""),
            "平均价": _f("avg_price"),
            "平均涨跌幅": round((_f("avg_changeratio") or 0.0) * 100.0, 4),
            "换手率": _f("turnover"),
            "成交额": _f("trade"),
            "流入额": _f("inamount"),
            "流出额": _f("outamount"),
            "净流入": _f("netamount"),
            "净流入率": _f("ratioamount"),
        })
    return out, None


def _em_board_flow_rows() -> tuple[list[dict], str]:
    """东财板块资金流 (datacenter RPT_INDUSTRY_FUNDFLOW): 一级行业板块, 主力净流入降序。

    返回 (rows, data_date): data_date = 报表实际所属交易日 (回退后可能早于今日)。

    2026-11-26 实测: push2 clist 接口对云服务器 IP 间歇性拒绝 (连发 3 页后重置),
    datacenter-web 域稳定 → 改用此报表。当日未发布时逐日回退 (最多 7 自然日)。
    2026-11-30 实测: 该报表为盘后定稿报表 — 盘中查当日返回空, 逐日回退会取到
    T-1/T-2 定稿值; data_date 让消费端能识别「这批数据不是今天的」。
    字段映射 (与新浪源 ext_fund_flow_board 列对齐):
      BOARD_CODE/BOARD_NAME/CHANGE_RATE/NET_INFLOW/NET_INFLOW_RATIO
      SUPERDEAL_NET=超大单净流入, BIGDEAL_NET=大单净流入
      流入/流出额 = 报表无对应字段 → 置 None (下游只消费净流入/率)
    """
    # 当日未发布 → 逐日回退最近有数据日
    d = _dt_today()
    raw: list[dict] = []
    from datetime import timedelta

    for back in range(8):
        try_d = (
            datetime.strptime(d, "%Y-%m-%d") - timedelta(days=back)
        ).strftime("%Y-%m-%d")
        try:
            raw = _dc_get("RPT_INDUSTRY_FUNDFLOW", try_d, page_size=200, max_pages=3,
                          sort_columns="BOARD_CODE")
        except RuntimeError:
            raw = []
        if raw:
            d = try_d
            break
    if not raw:
        raise RuntimeError("东财板块资金流报表无数据")

    out: list[dict] = []
    for it in raw:
        def _f(key: str):
            v = it.get(key)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        out.append({
            "板块代码": str(it.get("BOARD_CODE") or ""),
            "板块名称": str(it.get("BOARD_NAME") or ""),
            "平均价": None,
            "平均涨跌幅": _f("CHANGE_RATE"),
            "换手率": None,
            "成交额": None,
            "流入额": None,
            "流出额": None,
            "净流入": _f("NET_INFLOW"),
            "净流入率": _f("NET_INFLOW_RATIO"),
        })
    out.sort(key=lambda x: -(x.get("净流入") or 0))
    return out, d


@app.get("/fund_flow")
def fund_flow(
    kind: str = "stock",
    num: int = 200,
    refresh: bool = False,
) -> dict:
    """资金流向 (新浪源)。

    kind=stock     : 个股资金流排行 (今日, 净流入降序, num 上限 1000)
    kind=hangye    : 行业板块资金流排行 (data_date = 数据实际交易日)
    kind=gainian   : 概念板块资金流排行 (同 hangye)
    盘中缓存 5 分钟; refresh=true 绕过。
    板块类响应携带 data_date: 盘后定稿报表盘中回退取的是历史日数据,
    消费端须校验 data_date 与目标分区日期一致才可写入。
    """
    kind = (kind or "stock").strip().lower()
    num = max(1, min(int(num), 1000)) if kind == "stock" else 100
    with _MF_LOCK:
        st = _MF_CACHE.get(kind)
        if st and not refresh and time.time() - st["last_ok"] < _MF_TTL:
            return {"data": st["rows"], "kind": kind, "data_date": st.get("data_date")}

    data_date: str | None = None
    try:
        if kind == "stock":
            rows = _mf_stock_rows(num)
        elif kind in ("hangye", "gainian"):
            rows, data_date = _mf_board_rows("hangye" if kind == "hangye" else "gn")
        else:
            return {"data": [], "error": "kind 必须为 stock / hangye / gainian"}
    except Exception as e:  # noqa: BLE001
        with _MF_LOCK:
            stale = _MF_CACHE.get(kind)
        if stale:
            return {"data": stale["rows"], "kind": kind,
                    "data_date": stale.get("data_date"), "stale": True}
        return {"data": [], "error": f"新浪资金流接口失败: {e}", "kind": kind}

    with _MF_LOCK:
        _MF_CACHE[kind] = {"rows": rows, "last_ok": time.time(), "data_date": data_date}
    log.info("fund_flow %s: %d rows (data_date=%s)", kind, len(rows), data_date)
    return {"data": rows, "kind": kind, "data_date": data_date}


# ---------------------------------------------------------------------------
# 外围行情 (新浪 hq.sinajs.cn 多前缀聚合): 美三大指数 / A50 / 恒指 /
# 美元指数 / 离岸人民币 / 外盘商品期货 (能源/贵金属/LME 工业金属)
# 金十数据等行情看板的同类标的均为公开聚合源, 这里一次请求拉全量。
# ---------------------------------------------------------------------------

# (新浪符号, 中文名, 分组)。新浪同一 /list= 接口按前缀分流:
#   gb_   美股指数 (道指/纳指/标普) — 字段: 名称,现价,涨跌幅%,...
#   hf_   外盘连续期货 — 字段: 现价,,买一,卖一,最高,最低,时间,昨收,开盘,...
#   DINIW 美元指数 — 字段: 时间,现价,...,昨收,...,名称,日期
#   fx_s  外汇 — 字段: 时间,现价,买价,卖价,昨收... 名称,日期 (逐字段见解析)
#   rt_hk 港股指数 — 字段: 代码,名称,开,昨收,高,低,现价,涨跌,涨跌幅,...
_GLOBAL_SYMBOLS: list[tuple[str, str, str]] = [
    # 指数
    ("gb_dji", "道琼斯", "指数"),
    ("gb_ixic", "纳斯达克", "指数"),
    ("gb_inx", "标普500", "指数"),
    ("hf_CHA50CFD", "富时A50期货", "指数"),
    ("rt_hkHSI", "恒生指数", "指数"),
    ("rt_hkHSCEI", "恒生国企指数", "指数"),
    # 汇率
    ("DINIW", "美元指数", "汇率"),
    ("fx_susdcnh", "离岸人民币", "汇率"),
    # 能源
    ("hf_CL", "WTI原油", "能源"),
    ("hf_OIL", "布伦特原油", "能源"),
    ("hf_NG", "美国天然气", "能源"),
    # 贵金属
    ("hf_GC", "COMEX黄金", "贵金属"),
    ("hf_SI", "COMEX白银", "贵金属"),
    # 工业金属 (LME)
    ("hf_CAD", "伦铜", "工业金属"),
    ("hf_AHD", "伦铝", "工业金属"),
    ("hf_ZSD", "伦锌", "工业金属"),
    ("hf_NID", "伦镍", "工业金属"),
    ("hf_PBD", "伦铅", "工业金属"),
]

_GLOBAL_TTL = 60.0  # 快照看板级缓存; 本机到新浪出站间歇抖动, 加大缓存命中面
_GLOBAL_CACHE: dict = {"rows": [], "last_ok": 0.0}
_GLOBAL_LOCK = threading.Lock()


def _f(seq: list, i: int) -> float | None:
    """解析 seq[i] 为 float, 失败返回 None。"""
    try:
        v = float(seq[i])
        return v
    except (TypeError, ValueError, IndexError):
        return None


def _parse_global_one(sym: str, name: str, group: str, body: str) -> dict | None:
    """单符号 hq_str 响应行 → 标准化行情行 (字段因前缀而异)。"""
    try:
        raw = body.split('="', 1)[1].rsplit('";', 1)[0]
    except IndexError:
        return None
    parts = raw.split(",")
    if sym.startswith("gb_"):
        # 名称,现价,涨跌幅,时间,涨跌额,开盘,最高,最低,52周高,52周低,...,[25]美东时间,[26]昨收,...
        # 2026-11-25 实测校准: [5]=开盘 [6]=最高 [7]=最低 (旧映射 [5]昨收/[6]开盘/
        # [7]最高/[8]最低 全错位 — [8] 实为 52 周高, 曾致"最低>最高"); 真实昨收
        # 在 [26], 可用 现价-涨跌额 交叉验证 (50018.6992-423.39=49595.3086=[26] ✓)。
        prev = _f(parts, 26)
        px = _f(parts, 1)
        if prev is None and px is not None and _f(parts, 4) is not None:
            prev = round(px - _f(parts, 4), 4)  # 兜底: 现价-涨跌额 反推昨收
        chg = _f(parts, 2)
        if chg is None and px is not None and prev:
            chg = round((px - prev) / prev * 100, 3)
        return {
            "名称": name, "分组": group,
            "现价": px, "涨跌幅": chg,
            "昨收": prev, "开盘": _f(parts, 5),
            "最高": _f(parts, 6), "最低": _f(parts, 7),
            "时间": parts[3] if len(parts) > 3 else "",
        }
    if sym.startswith("hf_"):
        # 现价,,买一,卖一,最高,最低,时间,昨收,开盘,量,?,? ,日期,名称,持仓
        prev = _f(parts, 7)
        px = _f(parts, 0)
        chg = (px - prev) / prev * 100 if px and prev else None
        return {
            "名称": name, "分组": group,
            "现价": px, "涨跌幅": round(chg, 3) if chg is not None else None,
            "昨收": prev, "开盘": _f(parts, 8),
            "最高": _f(parts, 4), "最低": _f(parts, 5),
            "时间": parts[6] if len(parts) > 6 else "",
        }
    if sym == "DINIW":
        # 时间,现价,买价,卖价,?,昨低?,最高,最低,昨收,名称,日期
        # 2026-11-25 实测校准: [6]=日内最高 [7]=日内最低 [8]=昨收
        # (旧映射 最高[5]/最低[6] 错位一档, [5] 实为前日低或买盘参考)
        prev = _f(parts, 8)
        px = _f(parts, 1)
        chg = (px - prev) / prev * 100 if px and prev else None
        return {
            "名称": name, "分组": group,
            "现价": px, "涨跌幅": round(chg, 3) if chg is not None else None,
            "昨收": prev, "开盘": None,
            "最高": _f(parts, 6), "最低": _f(parts, 7),
            "时间": parts[0] if parts else "",
        }
    if sym.startswith("fx_s"):
        # 时间,现价,买价,卖价,?,昨收,买价,卖价,现价,名称,...
        prev = _f(parts, 5)
        px = _f(parts, 1)
        chg = (px - prev) / prev * 100 if px and prev else None
        return {
            "名称": name, "分组": group,
            "现价": px, "涨跌幅": round(chg, 3) if chg is not None else None,
            "昨收": prev, "开盘": None,
            "最高": _f(parts, 6), "最低": _f(parts, 7),
            "时间": parts[0] if parts else "",
        }
    if sym.startswith("rt_hk"):
        # 代码,名称,开,昨收,高,低,现价,涨跌,涨跌幅,...
        return {
            "名称": name, "分组": group,
            "现价": _f(parts, 6), "涨跌幅": _f(parts, 8),
            "昨收": _f(parts, 3), "开盘": _f(parts, 2),
            "最高": _f(parts, 4), "最低": _f(parts, 5),
            "时间": parts[17] if len(parts) > 17 else "",
        }
    return None


@app.get("/global")
def global_market(refresh: bool = False) -> dict:
    """外围行情聚合快照 (新浪多前缀, 单请求拉全量 18 标的)。

    输出行: 名称/分组/现价/涨跌幅/昨收/开盘/最高/最低/时间。
    分组: 指数 / 汇率 / 能源 / 贵金属 / 工业金属。
    盘中缓存 60s (上游间歇抖动时优先命中缓存); refresh=true 绕过。
    """
    with _GLOBAL_LOCK:
        if not refresh and _GLOBAL_CACHE["rows"] and \
                time.time() - _GLOBAL_CACHE["last_ok"] < _GLOBAL_TTL:
            return {"data": _GLOBAL_CACHE["rows"]}

    syms = ",".join(s for s, _, _ in _GLOBAL_SYMBOLS)
    # 上游抖动常态: 快失败快重试 (2 次 × 4s), 总时长仍低于 30s 拉取超时
    txt = http_get(f"https://hq.sinajs.cn/list={syms}", retries=2, timeout=4.0)
    rows: list[dict] = []
    if txt:
        import json as _json  # noqa: F401 — 保持与其他端点一致的解析风格
        for line in txt.strip().splitlines():
            line = line.strip().rstrip(";")
            if not line.startswith("var hq_str_"):
                continue
            m = re.match(r'var hq_str_([\w$]+)=', line)
            if not m:
                continue
            key = m.group(1)
            info = {s: (n, g) for s, n, g in _GLOBAL_SYMBOLS}.get(key)
            if not info:
                continue
            row = _parse_global_one(key, info[0], info[1], line)
            if row and row.get("现价"):
                rows.append(row)

    if rows:
        with _GLOBAL_LOCK:
            _GLOBAL_CACHE["rows"] = rows
            _GLOBAL_CACHE["last_ok"] = time.time()
        log.info("global: %d rows", len(rows))
        return {"data": rows}
    # 上游抖动: 回退旧缓存 (标 stale), 无缓存时如实报错
    with _GLOBAL_LOCK:
        if _GLOBAL_CACHE["rows"]:
            return {"data": _GLOBAL_CACHE["rows"], "stale": True}
    return {"data": [], "error": "新浪外围行情接口失败"}


# ---------------------------------------------------------------------------
# 龙虎榜 (东财 datacenter 免费公开): 个股榜单 + 买卖席位明细
# 网络注: datacenter-web HTTPS 本地开发机可能不通, 云服务器直连稳定。
# ---------------------------------------------------------------------------

EM_DC_BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_DT_CACHE: dict[tuple[str, str], dict] = {}   # (kind, date) -> {"rows": ..., "last_ok": t}
_DT_LOCK = threading.Lock()
_DT_TTL_TODAY = 600.0       # 当日盘中 10 分钟 (榜单 15:30 后定稿)
_DT_TTL_HISTORY = 3600.0 * 24  # 历史日不可变


def _dt_today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _dc_get(report: str, date_iso: str, extra_filter: str = "", page_size: int = 500,
            max_pages: int = 8, sort_columns: str = "SECURITY_CODE") -> list[dict]:
    """东财 datacenter 分页拉取 (按交易日过滤)。失败抛 RuntimeError。

    sort_columns: 报表的排序列 — 不同报表主键不同 (龙虎榜=SECURITY_CODE,
    板块资金流=BOARD_CODE), 传错排序列东财返回空结果。
    filter 值含引号/括号: requests 的 params 字典会把括号也编码 (%28%29),
    东财不认; urllib 默认又不编码引号。实测东财认的形态是:
      filter=(TRADE_DATE%3D%272026-11-25%27)  — = 和 ' 编码, 括号不编码。
    所以这里手工构造 URL (quote 且 safe 含括号)。
    """
    from urllib.parse import quote

    flt = f"(TRADE_DATE='{date_iso}')"
    if extra_filter:
        flt = f"{flt}{extra_filter}"
    safe_chars = "()" + "'"
    rows: list[dict] = []
    for page in range(1, max_pages + 1):
        url = (
            f"{EM_DC_BASE}?reportName={report}&columns=ALL"
            f"&pageSize={page_size}&pageNumber={page}"
            f"&sortColumns={sort_columns}&sortTypes=1"
            f"&filter={quote(flt, safe=safe_chars)}"
        )
        r = None
        for attempt in range(3):
            try:
                r = _requests_mod.get(
                    url,
                    headers={**HEADERS, "Referer": "https://data.eastmoney.com/"},
                    timeout=10,
                )
                if r.status_code == 200:
                    break
            except _requests_exc:  # noqa: BLE001
                pass
            if attempt < 2:
                time.sleep(0.6)
        if r is None or r.status_code != 200:
            raise RuntimeError(f"东财 datacenter 不可达 (report={report})")
        try:
            payload = r.json()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"东财 datacenter 响应解析失败: {e}") from e
        if payload.get("code") == 9501 and "不存在" in str(payload.get("message") or ""):
            raise RuntimeError(f"东财报表不存在: {report}")
        result = payload.get("result") or {}
        batch = result.get("data") or []
        rows.extend(batch)
        pages = int(result.get("pages") or 0)
        if page >= pages or not batch:
            break
    return rows


def _dt_stock_rows(date_iso: str) -> list[dict]:
    """龙虎榜个股榜单 → 中文列 (与 backend dragon_tiger 契约对齐)。

    东财一次返回全部上榜类型 (含转债), 用 SECURITY_TYPE_CODE 过滤
    (2026-11-26 实测取值):
      058001001=A股个股 / 058001002=B股 / 060=可转债。
    org 榜 = OPERATEDEPT 含"机构"的席位聚合。
    """
    raw = _dc_get("RPT_DAILYBILLBOARD_DETAILSNEW", date_iso)
    # 同股多上榜类型合并 (按代码聚合, 净额取和)
    agg: dict[str, dict] = {}
    for it in raw:
        stype = str(it.get("SECURITY_TYPE_CODE") or "")
        if not stype.startswith("058001001"):  # 只保留 A 股个股
            continue
        code = str(it.get("SECURITY_CODE") or "")
        if not code or _dt_is_cb(code):
            continue
        row = {
            "thscode": str(it.get("SECUCODE") or code),
            "ticker": code,
            "name": it.get("SECURITY_NAME_ABBR"),
            "change": round((it.get("CHANGE_RATE") or 0) / 100.0, 6),
            "net_value": it.get("BILLBOARD_NET_AMT"),
            "net_rate": it.get("DEAL_NET_RATIO"),
            "buy_value": it.get("BILLBOARD_BUY_AMT"),
            "sell_value": it.get("BILLBOARD_SELL_AMT"),
            "amount": it.get("BILLBOARD_DEAL_AMT"),
            "explain": it.get("EXPLANATION"),
            "reason_list": [x for x in [str(it.get("EXPLANATION") or "")] if x],
        }
        if code in agg:
            prev = agg[code]
            prev["net_value"] = (prev["net_value"] or 0) + (row["net_value"] or 0)
            prev["buy_value"] = (prev["buy_value"] or 0) + (row["buy_value"] or 0)
            prev["sell_value"] = (prev["sell_value"] or 0) + (row["sell_value"] or 0)
            if row["explain"]:
                prev["reason_list"].append(row["explain"])
        else:
            agg[code] = row
    return list(agg.values())


def _dt_is_cb(code: str) -> bool:
    """可转债代码段: 11x/12x 开头 (110/113/118 沪, 123/127/128 深)。

    席位明细表无 SECURITY_TYPE_CODE 字段, 按代码段过滤。
    A 股代码无 11/12 开头段, 规则无歧义 (北交所 43/83/87/92 开头)。
    """
    return code.startswith(("11", "12"))


def _dt_seat_rows(date_iso: str) -> list[dict]:
    """买卖席位明细 (buy/sell 两表合并 → 席位级聚合)。

    返回席位行: 席位名/买入总额/卖出总额/净额/关联股票 rows。
    机构席位 (OPERATEDEPT_NAME 含 '机构') 单独标记, 供 org 榜复用。
    可转债在聚合前丢弃 (2026-11-30): 席位买卖额与关联股保持一致,
    不出现席位总额含转债而列表无转债的口径错位。
    """
    buy = _dc_get("RPT_BILLBOARD_DAILYDETAILSBUY", date_iso)
    sell = _dc_get("RPT_BILLBOARD_DAILYDETAILSSELL", date_iso)
    # (席位代码, 股票) → 买卖额
    seats: dict[str, dict] = {}
    for side, rows in (("buy", buy), ("sell", sell)):
        for it in rows:
            sk = str(it.get("OPERATEDEPT_CODE") or it.get("OPERATEDEPT_NAME") or "")
            if not sk:
                continue
            code = str(it.get("SECURITY_CODE") or "")
            if _dt_is_cb(code):
                continue
            s = seats.setdefault(sk, {
                "seat": it.get("OPERATEDEPT_NAME"),
                "is_org": "机构" in str(it.get("OPERATEDEPT_NAME") or ""),
                "buy_total": 0.0, "sell_total": 0.0, "net": 0.0,
                "stocks": {},
            })
            amt = float(it.get("BUY") or 0) if side == "buy" else float(it.get("SELL") or 0)
            if side == "buy":
                s["buy_total"] += amt
            else:
                s["sell_total"] += amt
            st = s["stocks"].setdefault(code, {
                "thscode": it.get("SECUCODE"), "ticker": code, "buy": 0.0, "sell": 0.0})
            st["buy" if side == "buy" else "sell"] += amt
    out = []
    for s in seats.values():
        s["net"] = s["buy_total"] - s["sell_total"]
        s["stock_count"] = len(s["stocks"])
        out.append(s)
    out.sort(key=lambda x: -(x["net"] or 0))
    return out


@app.get("/dragon_tiger")
def dragon_tiger(
    date: str | None = None,
    board: str = "all",
    refresh: bool = False,
) -> dict:
    """龙虎榜 (东财 datacenter 免费源, 替代 fuyao)。

    board: all=个股榜单 / org=机构席位视角 / hot_money=席位明细(游资榜)
    date: YYYY-MM-DD, 缺省当日 (当日 15:30 前通常未发布 → 自动回退最近有数据日)
    """
    d = (date or "").strip()
    if d:
        s = re.sub(r"\D", "", d)
        if len(s) == 8:
            d = f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
        else:
            return {"data": [], "error": "date 须为 YYYY-MM-DD"}
    else:
        d = _dt_today()
    today = _dt_today()
    explicit_date = bool(date)  # 显式指定日期不回退 (与回退日期区分)

    kind = f"dt_{board}"
    key = (kind, d)
    if not refresh:
        with _DT_LOCK:
            st = _DT_CACHE.get(key)
            ttl = _DT_TTL_TODAY if d == today else _DT_TTL_HISTORY
            if st and time.time() - st["last_ok"] < ttl:
                return {"data": st["rows"], "date": d, "board": board}

    def _fetch_board(bd: str, dd: str) -> list[dict]:
        if bd == "all":
            return _dt_stock_rows(dd)
        seats = _dt_seat_rows(dd)
        if bd == "org":
            return [s for s in seats if s["is_org"]]
        return seats

    from datetime import timedelta

    try:
        rows = _fetch_board(board, d)
        # 当日无数据 (未发布) → 逐日回退最近有数据日 (最多 7 个自然日);
        # 显式指定日期时不回退, 如实返回空 (调用方按 no_data 处理)
        if not rows and not explicit_date:
            for back in range(1, 8):
                try_d = (
                    datetime.strptime(d, "%Y-%m-%d") - timedelta(days=back)
                ).strftime("%Y-%m-%d")
                rows = _fetch_board(board, try_d)
                if rows:
                    d = try_d
                    break
    except RuntimeError as e:
        with _DT_LOCK:
            stale = _DT_CACHE.get(key)
        if stale:
            return {"data": stale["rows"], "date": d, "board": board, "stale": True}
        return {"data": [], "error": str(e), "date": d, "board": board}

    # 空结果不落缓存: 显式当日请求 (未发布) 的空结果若被缓存, 后续无日期
    # 调用会命中毒缓存绕过回退逻辑 (2026-11-26 实测踩坑)
    if rows:
        key = (kind, d)
        with _DT_LOCK:
            _DT_CACHE[key] = {"rows": rows, "last_ok": time.time()}
    log.info("dragon_tiger %s %s: %d rows", board, d, len(rows))
    return {"data": rows, "date": d, "board": board}


@app.get("/dragon_tiger_org_net")
def dragon_tiger_org_net(
    date: str | None = None,
    refresh: bool = False,
) -> dict:
    """龙虎榜机构净买入强度 (机构专用席位净买入 / 上榜成交额)。

    返回扁平列表 [{symbol, org_net, amount, org_net_ratio}], 供 ext_data 落盘
    timeseries (date_param=date 回补历史)。机构净买入 = Σ(机构席位对某股 buy-sell);
    强度 = 机构净买入 / 该股上榜成交额 (board=all 的 amount), 反映机构参与度。
    """
    d = (date or "").strip()
    if d:
        s = re.sub(r"\D", "", d)
        if len(s) == 8:
            d = f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
        else:
            return {"data": [], "error": "date 须为 YYYY-MM-DD"}
    else:
        d = _dt_today()

    key = ("dt_org_net", d)
    if not refresh:
        with _DT_LOCK:
            st = _DT_CACHE.get(key)
            ttl = _DT_TTL_TODAY if d == _dt_today() else _DT_TTL_HISTORY
            if st and time.time() - st["last_ok"] < ttl:
                return {"data": st["rows"], "date": d}

    try:
        all_rows = _dt_stock_rows(d)
        seat_rows = _dt_seat_rows(d)
    except RuntimeError as e:
        with _DT_LOCK:
            stale = _DT_CACHE.get(key)
        if stale:
            return {"data": stale["rows"], "date": d, "stale": True}
        return {"data": [], "error": str(e), "date": d}

    # 机构专用席位净买入聚合 (席位 → 股票 buy-sell 求和)
    org_net: dict[str, float] = {}
    for s in seat_rows:
        if not s.get("is_org"):
            continue
        for code, st in (s.get("stocks") or {}).items():
            sym = st.get("thscode") or code
            try:
                org_net[sym] = org_net.get(sym, 0.0) + (
                    float(st.get("buy") or 0) - float(st.get("sell") or 0)
                )
            except (TypeError, ValueError):
                continue

    # 上榜成交额 (board=all 的 amount) 作分母
    amount: dict[str, float] = {}
    for it in all_rows:
        sym = it.get("thscode")
        try:
            amt = float(it.get("amount") or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if sym and amt > 0:
            amount[sym] = amt

    rows = [
        {
            "symbol": sym,
            "org_net": round(net, 2),
            "amount": round(amount.get(sym, 0.0), 2),
            "org_net_ratio": round(net / amount[sym], 6) if amount.get(sym, 0.0) > 0 else 0.0,
        }
        for sym, net in org_net.items() if amount.get(sym, 0.0) > 0
    ]

    if rows:
        with _DT_LOCK:
            _DT_CACHE[key] = {"rows": rows, "last_ok": time.time()}
    log.info("dragon_tiger_org_net %s: %d rows", d, len(rows))
    return {"data": rows, "date": d}


# ---------------------------------------------------------------------------
# 两融明细 (东财 datacenter): 个股融资融券余额, T+1 日更
# ---------------------------------------------------------------------------

@app.get("/margin_detail")
def margin_detail(
    date: str | None = None,
    refresh: bool = False,
) -> dict:
    """两融明细 (RPTA_WEB_RZRQ_GGMX): 全市场个股融资余额/融资买入额。

    date: YYYY-MM-DD, 缺省当日 (T+1, 当日 20:00 前通常只有昨日数据)。
    输出列: 股票代码/简称/市场/融资余额/融资买入额/融资偿还额/融券余额/标的
    """
    d = (date or "").strip()
    if d:
        s = re.sub(r"\D", "", d)
        if len(s) == 8:
            d = f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
        else:
            return {"data": [], "error": "date 须为 YYYY-MM-DD"}
    else:
        d = _dt_today()
    today = _dt_today()
    explicit_date = bool(date)

    key = ("margin", d)
    if not refresh:
        with _DT_LOCK:
            st = _DT_CACHE.get(key)
            if st and time.time() - st["last_ok"] < _DT_TTL_HISTORY:
                return {"data": st["rows"], "date": d}

    try:
        # 2026-11-26 实测: 两融报表的日期列 DATE 可以直接 filter (与 TRADE_DATE
        # 同形态编码), 按日过滤直拉比全量翻页扫描高效得多 (每日 ~4500 行)
        from urllib.parse import quote
        from datetime import timedelta

        def _pull_margin(day_iso: str) -> list[dict]:
            flt_m = "(DATE='" + day_iso + "')"
            safe_m = "()" + "'"
            got: list[dict] = []
            for page in range(1, 11):
                url = (
                    f"{EM_DC_BASE}?reportName=RPTA_WEB_RZRQ_GGMX&columns=ALL"
                    f"&pageSize=500&pageNumber={page}&sortColumns=DATE&sortTypes=-1"
                    f"&filter={quote(flt_m, safe=safe_m)}"
                )
                r = None
                for attempt in range(3):
                    try:
                        r = _requests_mod.get(url, headers={
                            **HEADERS, "Referer": "https://data.eastmoney.com/"}, timeout=10)
                        if r.status_code == 200:
                            break
                    except _requests_exc:  # noqa: BLE001
                        pass
                    if attempt < 2:
                        time.sleep(0.6)
                if r is None or r.status_code != 200:
                    raise RuntimeError("东财两融接口不可达")
                payload = r.json()
                result = payload.get("result") or {}
                batch = result.get("data") or []
                for it in batch:
                    code = str(it.get("SCODE") or "")
                    if not code:
                        continue
                    got.append({
                        "股票代码": code,
                        "股票简称": it.get("SECNAME"),
                        "市场": (it.get("MARKET") or "").replace("融资融券_", "") or None,
                        "日期": day_iso,
                        "融资余额": it.get("RZYE"),
                        "融资买入额": it.get("RZMRE"),
                        "融资偿还额": it.get("RZCHE"),
                        "融券余额": it.get("RQYE"),
                        "标的": it.get("TARGETS") or code,
                    })
                if page >= int(result.get("pages") or 1) or not batch:
                    break
            return got

        rows = _pull_margin(d)
        # 当日无数据 (T+1 未发布) → 回退最近有数据日 (最多 7 自然日);
        # 显式指定日期不回退, 如实返回空
        if not rows and not explicit_date:
            for back in range(1, 8):
                try_d = (
                    datetime.strptime(d, "%Y-%m-%d") - timedelta(days=back)
                ).strftime("%Y-%m-%d")
                rows = _pull_margin(try_d)
                if rows:
                    d = try_d
                    break
    except RuntimeError as e:
        with _DT_LOCK:
            stale = _DT_CACHE.get(key)
        if stale:
            return {"data": stale["rows"], "date": d, "stale": True}
        return {"data": [], "error": str(e), "date": d}

    # 空结果不落缓存 (与 dragon_tiger 同理: 防当日未发布的毒缓存)
    if rows:
        with _DT_LOCK:
            _DT_CACHE[("margin", d)] = {"rows": rows, "last_ok": time.time()}
    log.info("margin_detail %s: %d rows", d, len(rows))
    return {"data": rows, "date": d}


# ---------------------------------------------------------------------------
# 舆情数据: 人气榜 (东财 emappdata) + 研报评级 (东财 reportapi)
# ---------------------------------------------------------------------------

EM_HOT_RANK = "http://emappdata.eastmoney.com/stockrank/getAllCurrentList"
EM_HOT_GLOBAL_ID = "786e4c21-70dc-435a-93bb-38"

_HOT_TTL = 600.0  # 人气榜当日相对稳定, 10 分钟缓存
_HOT_CACHE: dict = {"rows": [], "last_ok": 0.0}
_HOT_LOCK = threading.Lock()


def _em_symbol(sc: str) -> str:
    """'SZ000158' / 'SH600519' / 'BJ83xxxx' → '000158.SZ' / '600519.SH'"""
    sc = str(sc or "").strip()
    if len(sc) < 7 or sc[:2] not in ("SZ", "SH", "BJ"):
        return sc
    return f"{sc[2:]}.{sc[:2]}"


def _em_market_suffix(market: str) -> str:
    """东财 market 字段 → 交易所后缀。BEIJING→.BJ / SHANGHAI→.SH / SHENZHEN→.SZ"""
    m = str(market or "").upper()
    if m == "BEIJING":
        return ".BJ"
    if m == "SHANGHAI":
        return ".SH"
    return ".SZ"


def _fetch_hot_rank() -> list[dict]:
    """东财人气榜 (人气 Top100, 接口 pageSize 上限 100 且 pageNo 无效)。

    实测: pageSize>100 返回空, pageNo=2 返回空 —— 东财人气榜只吐前 100 名
    (guba 人气榜口径), 与 akshare stock_hot_rank_em 默认 100 条一致。
    返回 [{'symbol','rank','rank_change','rank_change_hist'}]。
    rank=人气排名(1=最热); rank_change=较昨日排名变化(正=上升);
    rank_change_hist=较长周期排名变化(正=上升)。
    """
    rows: list[dict] = []
    page = 1
    while page <= 60:
        payload = {
            "appId": "appId01",
            "globalId": EM_HOT_GLOBAL_ID,
            "marketType": "",
            "pageNo": page,
            "pageSize": 100,
        }
        d = None
        for attempt in range(3):
            try:
                r = _requests_mod.post(
                    EM_HOT_RANK, json=payload, headers=HEADERS, timeout=8
                )
                if r.status_code == 200 and r.content.strip():
                    d = r.json()
                    break
            except _requests_exc:  # noqa: BLE001
                pass
            if attempt < 2:
                time.sleep(0.4)
        if d is None or d.get("code") != 0:
            break
        batch = d.get("data") or []
        if not batch:
            break
        for it in batch:
            sym = _em_symbol(it.get("sc"))
            if not sym:
                continue
            rows.append({
                "symbol": sym,
                "rank": int(it.get("rk") or 0),
                "rank_change": int(it.get("rc") or 0),
                "rank_change_hist": int(it.get("hisRc") or 0),
                "change_pct": 0.0,  # 当日涨跌幅, 由 hot_rank 端点实时回填 (判断热度方向)
            })
        if len(batch) < 100:
            break
        page += 1
    return rows


@app.get("/hot_rank")
def hot_rank(refresh: bool = False) -> dict:
    """东财人气榜 (全市场关注度排名, 投研舆情因子关注度子项)。

    输出行: symbol / name / rank / rank_change / rank_change_hist / change_pct。
    rank 越小越热; 两个 change 正值=排名上升=关注度上升;
    change_pct 为当日涨跌幅, 用于区分「涨出来的热度」与「跌出来的热度」。盘中缓存 10 分钟。
    """
    with _HOT_LOCK:
        if not refresh and _HOT_CACHE["rows"] and \
                time.time() - _HOT_CACHE["last_ok"] < _HOT_TTL:
            return {"data": _HOT_CACHE["rows"]}
    try:
        rows = _fetch_hot_rank()
    except Exception as e:  # noqa: BLE001
        log.warning("hot_rank fetch fail: %s", e)
        rows = []
    if rows:
        # 附加名称 + 当日涨跌幅 (全市场快照 by_symbol, 90s 刷新, 覆盖足够新;
        # change_pct 用于判断热度方向: 涨出来的热度为正, 跌出来的热度为负)
        for it in rows:
            rt = _FULL_RT_STATE["by_symbol"].get(it["symbol"])
            if rt:
                it["name"] = rt.get("name")
                it["change_pct"] = rt.get("change_pct", 0.0)
        with _HOT_LOCK:
            _HOT_CACHE["rows"] = rows
            _HOT_CACHE["last_ok"] = time.time()
        log.info("hot_rank: %d rows", len(rows))
        return {"data": rows}
    with _HOT_LOCK:
        if _HOT_CACHE["rows"]:
            return {"data": _HOT_CACHE["rows"], "stale": True}
    return {"data": [], "error": "东财人气榜接口失败"}


EM_REPORT = "https://reportapi.eastmoney.com/report/list"
_REPORT_TTL = 3600.0 * 6  # 研报盘后更新, 6 小时缓存
_REPORT_CACHE: dict = {"rows": [], "last_ok": 0.0}
_REPORT_LOCK = threading.Lock()


def _num(v):
    """把东财研报的数值字段 (常为字符串, 空串表示缺失) 规整为 float 或 None。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fetch_research_report(days: int = 30) -> list[dict]:
    """东财研报列表: 最近 days 自然日研报, 按股票聚合最新评级/盈利预测。

    评级值 (emRatingValue, 实测): 买入=3 / 增持=2 / 中性=0 (越大越看好,
    减持/卖出为负)。盈利预测取最新一篇的 predictNextYearEps/Pe (机构对
    下一财年的一致预期)。目标价 indvAimPriceT 常为空, 覆盖率低。
    返回 [{'symbol','name','rating','rating_value','rating_change',
           'predict_eps','predict_pe','aim_price'}]
    """
    from datetime import timedelta

    end = datetime.now()
    start = end - timedelta(days=days)

    agg: dict[str, dict] = {}
    page = 1
    while page <= 20:
        url = (
            f"{EM_REPORT}?industryCode=*&pageSize=100&industry=*"
            f"&rating=&ratingChange=&beginTime={start.strftime('%Y-%m-%d')}"
            f"&endTime={end.strftime('%Y-%m-%d')}&pageNo={page}&fields=&qType=0"
        )
        r = None
        for attempt in range(3):
            try:
                r = _requests_mod.get(url, headers={
                    **HEADERS, "Referer": "https://data.eastmoney.com/"}, timeout=10)
                if r.status_code == 200:
                    break
            except _requests_exc:  # noqa: BLE001
                pass
            if attempt < 2:
                time.sleep(0.5)
        if r is None or r.status_code != 200:
            break
        try:
            payload = r.json()
        except Exception:  # noqa: BLE001
            break
        batch = payload.get("data") or []
        if not batch:
            break
        for it in batch:
            code = str(it.get("stockCode") or "").strip()
            if not code:
                continue
            sym = code + _em_market_suffix(it.get("market"))
            cur = agg.get(sym)
            if cur is None:
                cur = {
                    "symbol": sym,
                    "name": it.get("stockName"),
                    "rating": it.get("emRatingName"),
                    "rating_value": it.get("emRatingValue"),
                    "rating_change": it.get("ratingChange"),
                    "predict_eps": None,
                    "predict_pe": None,
                    "aim_price": None,
                }
                agg[sym] = cur
            # 列表按时间倒序, 首个即最新; 只补尚未填的字段
            if cur.get("predict_eps") in (None, "") and it.get("predictNextYearEps"):
                cur["predict_eps"] = it.get("predictNextYearEps")
                cur["predict_pe"] = it.get("predictNextYearPe")
            if cur.get("aim_price") in (None, "") and it.get("indvAimPriceT"):
                cur["aim_price"] = it.get("indvAimPriceT")
        if len(batch) < 100:
            break
        page += 1
    # 数值字段规整: 东财返回字符串且空串表示缺失, 转 float 或 None (否则 TSP 侧 str→f64 会崩)
    for cur in agg.values():
        cur["rating_value"] = _num(cur.get("rating_value"))
        cur["rating_change"] = _num(cur.get("rating_change"))
        cur["predict_eps"] = _num(cur.get("predict_eps"))
        cur["predict_pe"] = _num(cur.get("predict_pe"))
        cur["aim_price"] = _num(cur.get("aim_price"))
    return list(agg.values())


@app.get("/research_report")
def research_report(
    days: int = 30,
    refresh: bool = False,
) -> dict:
    """东财研报评级 (全市场, 投研舆情因子分析师预期子项)。

    输出行: symbol / name / rating(评级名) / rating_value(买入3>增持2>中性0)
    / rating_change / predict_eps(下一财年预测EPS) / predict_pe / aim_price。
    按最近 days 自然日研报聚合 (缺省 30 天)。缓存 6 小时。
    """
    days = max(1, min(int(days), 90))
    key = f"report_{days}"
    with _REPORT_LOCK:
        st = _REPORT_CACHE.get(key)
        if not refresh and st and time.time() - st["last_ok"] < _REPORT_TTL:
            return {"data": st["rows"]}
    try:
        rows = _fetch_research_report(days)
    except Exception as e:  # noqa: BLE001
        log.warning("research_report fetch fail: %s", e)
        rows = []
    if rows:
        with _REPORT_LOCK:
            _REPORT_CACHE[key] = {"rows": rows, "last_ok": time.time()}
        log.info("research_report %dd: %d stocks", days, len(rows))
        return {"data": rows}
    with _REPORT_LOCK:
        if _REPORT_CACHE.get(key):
            return {"data": _REPORT_CACHE[key]["rows"], "stale": True}
    return {"data": [], "error": "东财研报接口失败"}


# ---------------------------------------------------------------------------
# 舆情数据: 股吧情绪 (东财股吧帖子标题, 词典法多空分类)
# ---------------------------------------------------------------------------

GUBAT_TTL = 3600.0 * 2  # 股吧帖子情绪相对稳定, 2 小时缓存
_GUBAT_CACHE: dict = {"rows": [], "last_ok": 0.0}
_GUBAT_LOCK = threading.Lock()

# 多空关键词词典 (帖子标题命中即计方向票)
BULL_WORDS = (
    "涨停", "利好", "突破", "买入", "加仓", "看多", "翻倍", "大涨", "走强",
    "修复", "重返", "抢筹", "增持", "飙升", "新高", "强势", "翻红", "回升",
    "反弹", "爆发", "暴涨", "上攻", "多头", "起飞", "翻番", "启动", "放量",
)
BEAR_WORDS = (
    "跌停", "利空", "卖出", "减仓", "看空", "暴跌", "风险", "减持", "崩盘",
    "退市", "亏损", "跳水", "破位", "下挫", "回落", "套牢", "踩雷", "暴雷",
    "腰斩", "阴跌", "砸盘", "空头", "割肉", "大跌", "危险", "闪崩", "补跌",
)


def _guba_sentiment_of(titles: list[str]) -> tuple[float, int, int]:
    """对一批帖子标题做词典法多空分类, 返回 (sentiment_score, bull_count, bear_count)。

    每个标题按命中看多/看空关键词数量定方向 (多>空记看多一票, 反之看空一票),
    得分为 (看多-看空)/(看多+看空+1), 范围 [-1, 1], 分母 +1 平滑无情绪样本。
    """
    bull = bear = 0
    for t in titles:
        b = sum(1 for w in BULL_WORDS if w in t)
        r = sum(1 for w in BEAR_WORDS if w in t)
        if b > r:
            bull += 1
        elif r > b:
            bear += 1
    return (bull - bear) / (bull + bear + 1), bull, bear


def _fetch_guba_sentiment() -> list[dict]:
    """抓人气榜 Top100 股的东财股吧帖子标题, 词典法聚合散户情绪。

    返回 [{'symbol','name','sentiment_score','bull_count','bear_count','post_count'}]。
    只覆盖人气榜 Top100 (热度最高的股, 也是舆情因子最需要区分方向的标的)。
    """
    with _HOT_LOCK:
        hot = list(_HOT_CACHE.get("rows") or [])
    if not hot:
        hot = _fetch_hot_rank()

    rows: list[dict] = []
    for it in hot[:100]:
        sym = str(it.get("symbol") or "")
        code = sym.split(".")[0]
        if not code:
            continue
        url = f"https://guba.eastmoney.com/list,{code}.html"
        try:
            r = _requests_mod.get(
                url, headers={**HEADERS, "Referer": "https://guba.eastmoney.com/"}, timeout=6
            )
            if r.status_code != 200:
                continue
            titles = re.findall(r'"post_title":"([^"]*)"', r.text)[:30]
        except _requests_exc:  # noqa: BLE001
            continue
        if not titles:
            continue
        score, bull, bear = _guba_sentiment_of(titles)
        rows.append({
            "symbol": sym,
            "name": it.get("name"),
            "sentiment_score": round(score, 4),
            "bull_count": bull,
            "bear_count": bear,
            "post_count": len(titles),
        })
    return rows


@app.get("/guba_sentiment")
def guba_sentiment(refresh: bool = False) -> dict:
    """东财股吧散户情绪 (投研舆情因子情绪方向子项, 词典法)。

    输出行: symbol / name / sentiment_score(-1~1, 正=偏多 负=偏空)
    / bull_count(看多帖数) / bear_count(看空帖数) / post_count(采样帖数)。
    覆盖人气榜 Top100。缓存 2 小时。
    """
    with _GUBAT_LOCK:
        if not refresh and _GUBAT_CACHE["rows"] and \
                time.time() - _GUBAT_CACHE["last_ok"] < GUBAT_TTL:
            return {"data": _GUBAT_CACHE["rows"]}
    try:
        rows = _fetch_guba_sentiment()
    except Exception as e:  # noqa: BLE001
        log.warning("guba_sentiment fetch fail: %s", e)
        rows = []
    if rows:
        with _GUBAT_LOCK:
            _GUBAT_CACHE["rows"] = rows
            _GUBAT_CACHE["last_ok"] = time.time()
        log.info("guba_sentiment: %d stocks", len(rows))
        return {"data": rows}
    with _GUBAT_LOCK:
        if _GUBAT_CACHE["rows"]:
            return {"data": _GUBAT_CACHE["rows"], "stale": True}
    return {"data": [], "error": "股吧情绪接口失败"}


# ---------------------------------------------------------------------------
# 个股人气排名历史 (东财 emappdata getHisList / getHisProfileList) — 可回补
#
# getHisList 返回个股历史人气排名 (约 4 个月 / 120 交易日), getHisProfileList
# 返回粉丝结构 (新晋粉丝率 newUidRate / 铁杆粉丝率 oldUidRate)。两者都是
# "按个股"的历史序列, 覆盖全市场 (rank 可到几百上千, 不限 Top100)。这使
# 「股吧人气」因子的历史可回补, 不再只能当日 snapshot。
# ---------------------------------------------------------------------------
EM_STOCKRANK_HIS = "https://emappdata.eastmoney.com/stockrank/getHisList"
EM_STOCKRANK_PROFILE = "https://emappdata.eastmoney.com/stockrank/getHisProfileList"


def _to_em_src(symbol: str) -> str:
    """600519.SH -> SH600519 (东财 srcSecurityCode 格式)。"""
    code, _, suffix = str(symbol or "").partition(".")
    return f"{suffix.upper()}{code}"


def _stockrank_post(url: str, src: str) -> list[dict]:
    """POST 东财 stockrank 接口, 返回 data 数组 (失败/无数据返回 [])。"""
    payload = {
        "appId": "appId01",
        "globalId": EM_HOT_GLOBAL_ID,
        "marketType": "",
        "srcSecurityCode": src,
    }
    for attempt in range(3):
        try:
            r = _requests_mod.post(url, json=payload, headers=HEADERS, timeout=8)
            if r.status_code == 200 and r.content.strip():
                d = r.json()
                if d.get("code") == 0:
                    return d.get("data") or []
                return []
        except _requests_exc:  # noqa: BLE001
            pass
        if attempt < 2:
            time.sleep(0.4)
    return []


def _pct(v: Any) -> float | None:
    """'36.38%' -> 36.38, 非法/缺失 -> None。"""
    try:
        return float(str(v).replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _fetch_stock_rank_history(symbol: str) -> dict:
    """个股人气排名历史 + 粉丝特征历史 (约 4 个月)。"""
    src = _to_em_src(symbol)
    if len(src) < 7:
        return {"rank_history": [], "profile_history": []}

    rank_history: list[dict] = []
    for it in _stockrank_post(EM_STOCKRANK_HIS, src):
        day = str(it.get("calcTime") or "")[:10]
        if day:
            rank_history.append({"date": day, "rank": int(it.get("rank") or 0)})

    profile_history: list[dict] = []
    for it in _stockrank_post(EM_STOCKRANK_PROFILE, src):
        day = str(it.get("calcTime") or "")[:10]
        if not day:
            continue
        profile_history.append({
            "date": day,
            "new_uid_rate": _pct(it.get("newUidRate")),
            "old_uid_rate": _pct(it.get("oldUidRate")),
        })

    return {"rank_history": rank_history, "profile_history": profile_history}


@app.get("/stock_rank_history")
def stock_rank_history(symbol: str) -> dict:
    """个股人气排名历史 + 粉丝结构历史 (东财 emappdata, 约 4 个月/120 交易日)。

    输入 symbol 形如 600519.SH / 000001.SZ。返回 rank_history=[{date,rank}] +
    profile_history=[{date,new_uid_rate,old_uid_rate}]。用于舆情因子历史回补。
    """
    return {"symbol": symbol, **_fetch_stock_rank_history(symbol)}


# ---------------------------------------------------------------------------
# 宏观流动性 (东财 datacenter RPT_ECONOMY_* 月频报表): 货币供应量 M0/M1/M2 +
# CPI + GDP。投研「宏观流动性/避险」风格因子数据源 — 流动性枯竭/放水决定市场
# beta 与大小盘/价值成长风格切换, 是纯多头组合的宏观择时参考。
#
# 月频报表主键是 REPORT_DATE (月/季度), 不是 TRADE_DATE, 复用 _dc_get 会因
# TRADE_DATE 过滤拿到空结果, 故单独 _dc_get_macro 全量拉取 (单页 500 足够)。
#
# 字段映射 (英文字段名无文档, 按绝对量纲 M2>M1>M0 与同比口径交叉验证):
#   BASIC_CURRENCY  = 货币和准货币(M2) ~359万亿, 同比 ~7%
#   CURRENCY        = 货币(M1, 2025 新口径含个人活期) ~117万亿, 同比 ~4%
#   FREE_CASH       = 流通中现金(M0) ~15万亿, 同比 ~11%
#   佐证: BASIC_CURRENCY/GDP ≈ 2.5x, 符合中国 M2/GDP 经验值; 同比 M0>M2>M1
#   与人民银行现行口径一致。
# ---------------------------------------------------------------------------

_EM_MONEY_REPORT = "RPT_ECONOMY_CURRENCY_SUPPLY"
_EM_CPI_REPORT = "RPT_ECONOMY_CPI"
_EM_GDP_REPORT = "RPT_ECONOMY_GDP"

_MACRO_TTL = 3600.0 * 6  # 月频数据, 6 小时缓存
_MACRO_CACHE: dict = {"rows": [], "last_ok": 0.0}
_MACRO_LOCK = threading.Lock()


def _dc_get_macro(report: str) -> list[dict]:
    """东财 datacenter 月频宏观报表全量拉取 (REPORT_DATE 降序, 无 TRADE_DATE 过滤)。"""
    url = (
        f"{EM_DC_BASE}?reportName={report}&columns=ALL"
        f"&pageSize=500&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
    )
    r = None
    for attempt in range(3):
        try:
            r = _requests_mod.get(
                url, headers={**HEADERS, "Referer": "https://data.eastmoney.com/"}, timeout=10
            )
            if r.status_code == 200:
                break
        except _requests_exc:  # noqa: BLE001
            pass
        if attempt < 2:
            time.sleep(0.6)
    if r is None or r.status_code != 200:
        raise RuntimeError(f"东财 datacenter 不可达 (report={report})")
    try:
        payload = r.json()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"东财 datacenter 响应解析失败: {e}") from e
    if payload.get("code") == 9501:
        raise RuntimeError(f"东财报表不存在: {report}")
    return (payload.get("result") or {}).get("data") or []


def _fnum(v) -> float | None:
    """容错转 float, 空/异常返回 None。"""
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _fetch_macro_rows() -> list[dict]:
    """拉取 M2/CPI/GDP 三张宏观报表, 归一为月频序列 (日期升序, GDP 前向填充)。"""
    money = _dc_get_macro(_EM_MONEY_REPORT)
    cpi = _dc_get_macro(_EM_CPI_REPORT)
    gdp = _dc_get_macro(_EM_GDP_REPORT)

    def _month(d: str) -> str:
        return str(d)[:7]  # '2026-10-01 00:00:00' -> '2026-10'

    money_map = {_month(x.get("REPORT_DATE") or ""): x for x in money if x.get("REPORT_DATE")}
    cpi_map = {_month(x.get("REPORT_DATE") or ""): x for x in cpi if x.get("REPORT_DATE")}
    gdp_map = {_month(x.get("REPORT_DATE") or ""): x for x in gdp if x.get("REPORT_DATE")}

    # 合并所有出现的月份 (货币/CPI 月频 226 期, GDP 季频 83 期)
    months = sorted(set(money_map) | set(cpi_map) | set(gdp_map))

    rows: list[dict] = []
    last_gdp_yoy: float | None = None
    last_gdp_cum: float | None = None
    for m in months:
        mo = money_map.get(m, {})
        ci = cpi_map.get(m, {})
        gd = gdp_map.get(m, {})
        gdp_yoy = _fnum(gd.get("SUM_SAME"))
        gdp_cum = _fnum(gd.get("DOMESTICL_PRODUCT_BASE"))
        if gdp_yoy is not None:
            last_gdp_yoy = gdp_yoy
        if gdp_cum is not None:
            last_gdp_cum = gdp_cum
        rows.append({
            "日期": m,
            "M2": _fnum(mo.get("BASIC_CURRENCY")),
            "M2同比": _fnum(mo.get("BASIC_CURRENCY_SAME")),
            "M1": _fnum(mo.get("CURRENCY")),
            "M1同比": _fnum(mo.get("CURRENCY_SAME")),
            "M0": _fnum(mo.get("FREE_CASH")),
            "M0同比": _fnum(mo.get("FREE_CASH_SAME")),
            "CPI同比": _fnum(ci.get("NATIONAL_SAME")),
            "GDP同比": last_gdp_yoy,     # 季频前向填充到月
            "GDP累计": last_gdp_cum,
        })
    return rows


@app.get("/macro")
def macro(refresh: bool = False) -> dict:
    """宏观流动性月频序列 (货币供应量 M0/M1/M2 + CPI + GDP, 东财 datacenter)。

    输出行 (日期升序): 日期 / M0 / M0同比 / M1 / M1同比 / M2 / M2同比 /
    CPI同比 / GDP同比(季频前向填充) / GDP累计。
    缓存 6 小时; refresh=true 绕过。数据覆盖约 19 年 (226 期月频)。
    """
    with _MACRO_LOCK:
        if not refresh and _MACRO_CACHE["rows"] and \
                time.time() - _MACRO_CACHE["last_ok"] < _MACRO_TTL:
            return {"data": _MACRO_CACHE["rows"]}
    try:
        rows = _fetch_macro_rows()
    except Exception as e:  # noqa: BLE001
        log.warning("macro fetch fail: %s", e)
        rows = []
    if rows:
        with _MACRO_LOCK:
            _MACRO_CACHE["rows"] = rows
            _MACRO_CACHE["last_ok"] = time.time()
        log.info("macro: %d months (%s .. %s)", len(rows), rows[0]["日期"], rows[-1]["日期"])
        return {"data": rows}
    with _MACRO_LOCK:
        if _MACRO_CACHE["rows"]:
            return {"data": _MACRO_CACHE["rows"], "stale": True}
    return {"data": [], "error": "东财宏观报表接口失败"}


# ---------------------------------------------------------------------------
# 黄金价格 (COMEX 黄金日K, 新浪外盘期货): 避险/实际利率代理, 与 /global 的
# hf_GC 快照同源但补历史序列。投研「避险」风格择时参考 — 金价上行=避险升温。
# 新浪 GlobalFuturesService 日K 约 2589 日 (2016-12 起), 免费无鉴权。
# ---------------------------------------------------------------------------

_GOLD_URL = "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=GC"
_GOLD_TTL = 3600.0 * 6
_GOLD_CACHE: dict = {"rows": [], "last_ok": 0.0}
_GOLD_LOCK = threading.Lock()


def _fetch_gold_rows() -> list[dict]:
    """拉 COMEX 黄金日K (新浪外盘期货), 归一为 [{日期, 收盘, 日涨跌%, 20日动量, 60日动量}]。"""
    r = None
    for attempt in range(3):
        try:
            r = _requests_mod.get(
                _GOLD_URL, headers={**HEADERS, "Referer": "https://finance.sina.com.cn/"}, timeout=10
            )
            if r.status_code == 200:
                break
        except _requests_exc:  # noqa: BLE001
            pass
        if attempt < 2:
            time.sleep(0.6)
    if r is None or r.status_code != 200:
        raise RuntimeError("新浪黄金日K接口不可达")
    m = re.search(r"var\s+t=\((.*)\)\s*;?\s*$", r.text, re.S)
    if not m:
        raise RuntimeError("新浪黄金日K响应解析失败")
    arr = json.loads(m.group(1))
    if not isinstance(arr, list):
        return []
    rows: list[dict] = []
    closes: list[float] = []
    for it in arr:
        try:
            d = str(it.get("date") or "")[:10]
            c = float(it.get("close") or 0)
        except (TypeError, ValueError):
            continue
        if not d or c <= 0:
            continue
        prev = closes[-1] if closes else None
        pct = round((c - prev) / prev * 100, 4) if prev else None
        rows.append({"日期": d, "收盘": c, "日涨跌%": pct})
        closes.append(c)
    # 20/60 日动量 (相对 20/60 交易日前)
    for i, row in enumerate(rows):
        for n in (20, 60):
            base = closes[i - n] if i >= n else None
            row[f"{n}日动量"] = round((closes[i] - base) / base * 100, 4) if base else None
    return rows


@app.get("/gold")
def gold(refresh: bool = False) -> dict:
    """COMEX 黄金日K (新浪外盘期货) 历史序列。

    输出行 (日期升序): 日期 / 收盘 / 日涨跌% / 20日动量 / 60日动量。
    缓存 6 小时; refresh=true 绕过。约 10 年日线 (2589 日)。
    """
    with _GOLD_LOCK:
        if not refresh and _GOLD_CACHE["rows"] and \
                time.time() - _GOLD_CACHE["last_ok"] < _GOLD_TTL:
            return {"data": _GOLD_CACHE["rows"]}
    try:
        rows = _fetch_gold_rows()
    except Exception as e:  # noqa: BLE001
        log.warning("gold fetch fail: %s", e)
        rows = []
    if rows:
        with _GOLD_LOCK:
            _GOLD_CACHE["rows"] = rows
            _GOLD_CACHE["last_ok"] = time.time()
        log.info("gold: %d days (%s .. %s)", len(rows), rows[0]["日期"], rows[-1]["日期"])
        return {"data": rows}
    with _GOLD_LOCK:
        if _GOLD_CACHE["rows"]:
            return {"data": _GOLD_CACHE["rows"], "stale": True}
    return {"data": [], "error": "新浪黄金日K接口失败"}


# ---------------------------------------------------------------------------
# 股息率/红利因子 (东财 F10 分红送配): 全市场每股现金股利 (近 12 个月实施)。
# 用于投研「红利」风格因子 — 高股息是银行/公用事业等防御标的的核心特征。
# 每股股利 TTM = 近 365 天「实施方案」现金分红之和 (「10派X元」→ X/10 元/股);
# 股息率由消费端除以最新收盘价得到。全市场约 5400 只, 24h 缓存。
# ---------------------------------------------------------------------------

_DIV_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/BonusFinancing/PageAjax"
_DIV_TTL = 3600.0 * 24  # 分红方案日频不变, 24h 缓存
_DIV_CACHE: dict = {"rows": [], "last_ok": 0.0}
_DIV_LOCK = threading.Lock()


def _parse_dps(plan: str) -> float:
    """解析 '10派X元' / '10送X转Y派Z元' → 每股现金股利 (元/股)。不分配/无法解析返回 0。"""
    if not plan or "不分配" in plan:
        return 0.0
    m = re.search(r"派([\d.]+)元", plan)
    if not m:
        return 0.0
    try:
        return float(m.group(1)) / 10.0
    except (TypeError, ValueError):
        return 0.0


def _ttm_dps(fhyx: list[dict]) -> float:
    """近 12 个月「实施方案」现金分红之和 (元/股)。"""
    from datetime import timedelta
    cutoff = datetime.now() - timedelta(days=365)
    total = 0.0
    for it in fhyx or []:
        if str(it.get("ASSIGN_PROGRESS") or "") != "实施方案":
            continue
        ex = it.get("EX_DIVIDEND_DATE")
        if not ex:
            continue
        try:
            ex_dt = datetime.strptime(str(ex)[:10], "%Y-%m-%d")
        except (TypeError, ValueError):
            continue
        if ex_dt >= cutoff:
            total += _parse_dps(str(it.get("IMPL_PLAN_PROFILE") or ""))
    return round(total, 4)


def _fetch_one_dps(sym: str) -> dict:
    """单只股票 F10 分红 → {symbol, 每股股利_ttm}。失败返回 dps=0 (不抛, 保批量)。"""
    code = sym.split(".")[0]
    prefix = sym.split(".")[-1].lower()
    secucode = f"{prefix}{code}"
    try:
        r = _requests_mod.get(
            f"{_DIV_URL}?code={secucode}",
            headers={**HEADERS, "Referer": "https://emweb.securities.eastmoney.com/"}, timeout=8,
        )
        if r.status_code != 200:
            return {"symbol": sym, "每股股利_ttm": 0.0}
        fhyx = (r.json() or {}).get("fhyx") or []
        return {"symbol": sym, "每股股利_ttm": _ttm_dps(fhyx)}
    except Exception:  # noqa: BLE001
        return {"symbol": sym, "每股股利_ttm": 0.0}


def _fetch_dividend_rows() -> list[dict]:
    """全市场每股现金股利 TTM (沪深, 排除北交所/ST 由消费端处理)。"""
    from concurrent.futures import ThreadPoolExecutor
    syms = _load_instruments()
    # 只拉沪深 (排除北交所 8/4/92 前缀), 减少约 200 只北交所请求
    syms = [s for s in syms if not str(s).startswith(("8", "4", "92")) and s.endswith((".SH", ".SZ"))]
    log.info("dividend: fetching %d symbols (12 threads)", len(syms))
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for row in ex.map(_fetch_one_dps, syms):
            rows.append(row)
    return rows


@app.get("/dividend")
def dividend(refresh: bool = False) -> dict:
    """全市场每股现金股利 TTM (东财 F10 分红送配, 近 12 个月实施)。

    输出行: symbol / 每股股利_ttm (元/股)。股息率 = 每股股利_ttm / 最新收盘价,
    由消费端 (投研排名后端) 计算。缓存 24h; refresh=true 绕过。
    """
    with _DIV_LOCK:
        if not refresh and _DIV_CACHE["rows"] and \
                time.time() - _DIV_CACHE["last_ok"] < _DIV_TTL:
            return {"data": _DIV_CACHE["rows"]}
    try:
        rows = _fetch_dividend_rows()
    except Exception as e:  # noqa: BLE001
        log.warning("dividend fetch fail: %s", e)
        rows = []
    if rows:
        with _DIV_LOCK:
            _DIV_CACHE["rows"] = rows
            _DIV_CACHE["last_ok"] = time.time()
        n_pos = sum(1 for r in rows if r.get("每股股利_ttm", 0) > 0)
        log.info("dividend: %d symbols, %d 有分红", len(rows), n_pos)
        return {"data": rows}
    with _DIV_LOCK:
        if _DIV_CACHE["rows"]:
            return {"data": _DIV_CACHE["rows"], "stale": True}
    return {"data": [], "error": "东财 F10 分红接口失败"}


# ---------------------------------------------------------------------------
# 股东户数 / 筹码集中度 (东财 F10 股东研究): 户数环比 + 户均流通股
# ---------------------------------------------------------------------------
_HOLDER_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/ShareholderResearch/PageAjax"
_HOLDER_TTL = 3600.0 * 24  # 股东户数按季披露, 24h 缓存
_HOLDER_CACHE: dict = {"rows": [], "last_ok": 0.0}
# 历史端点独立缓存: /holder_num_history 返回多期 history schema (end_date/holder_num/...),
# 与 /holder_num 快照 schema (股东户数/户数环比/...) 不同, 必须分开, 否则先跑历史端点会污染快照缓存。
_HOLDER_HIST_CACHE: dict = {"rows": [], "last_ok": 0.0}
_HOLDER_LOCK = threading.Lock()

# HOLD_FOCUS 文本 → 数值 (东财集中度评级, 供展示/备用因子)
_HOLD_FOCUS_MAP = {
    "非常集中": 5, "较集中": 4, "一般": 3, "较分散": 2, "非常分散": 1,
}


def _fetch_one_holder(sym: str) -> dict:
    """单只股票 F10 股东户数 → {symbol, 股东户数, 户数环比, 户均流通股, 筹码集中度}。

    取 gdrs 最新一期 (接口已按报告期降序)。失败返回 None 值 (不抛, 保批量)。
    """
    code = sym.split(".")[0]
    prefix = sym.split(".")[-1].lower()
    secucode = f"{prefix}{code}"
    empty = {"symbol": sym, "股东户数": None, "户数环比": None, "户均流通股": None, "筹码集中度": None}
    try:
        r = _requests_mod.get(
            f"{_HOLDER_URL}?code={secucode}",
            headers={**HEADERS, "Referer": "https://emweb.securities.eastmoney.com/"}, timeout=6,
        )
        if r.status_code != 200:
            return empty
        gdrs = (r.json() or {}).get("gdrs") or []
        if not gdrs:
            return empty
        latest = gdrs[0]
        return {
            "symbol": sym,
            "股东户数": latest.get("HOLDER_TOTAL_NUM"),
            "户数环比": latest.get("TOTAL_NUM_RATIO"),
            "户均流通股": latest.get("AVG_FREE_SHARES"),
            "筹码集中度": _HOLD_FOCUS_MAP.get(str(latest.get("HOLD_FOCUS") or "")),
        }
    except Exception:  # noqa: BLE001
        return empty


def _fetch_holder_rows() -> list[dict]:
    """全市场股东户数 (沪深, 排除北交所 8/4/92 前缀)。"""
    from concurrent.futures import ThreadPoolExecutor
    syms = _load_instruments()
    syms = [s for s in syms if not str(s).startswith(("8", "4", "92")) and s.endswith((".SH", ".SZ"))]
    log.info("holder_num: fetching %d symbols (24 threads)", len(syms))
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=24) as ex:
        for row in ex.map(_fetch_one_holder, syms):
            rows.append(row)
    return rows


@app.get("/holder_num")
def holder_num(refresh: bool = False) -> dict:
    """全市场股东户数 (东财 F10 股东研究, 最新报告期)。

    输出行: symbol / 股东户数 / 户数环比(%) / 户均流通股 / 筹码集中度(1-5)。
    户数环比为负 = 户数下降 = 筹码集中 = 主力吸筹信号 (消费端反向)。缓存 24h; refresh=true 绕过。
    """
    with _HOLDER_LOCK:
        if not refresh and _HOLDER_CACHE["rows"] and \
                time.time() - _HOLDER_CACHE["last_ok"] < _HOLDER_TTL:
            return {"data": _HOLDER_CACHE["rows"]}
    try:
        rows = _fetch_holder_rows()
    except Exception as e:  # noqa: BLE001
        log.warning("holder_num fetch fail: %s", e)
        rows = []
    if rows:
        with _HOLDER_LOCK:
            _HOLDER_CACHE["rows"] = rows
            _HOLDER_CACHE["last_ok"] = time.time()
        n_valid = sum(1 for r in rows if r.get("股东户数") is not None)
        log.info("holder_num: %d symbols, %d 有户数", len(rows), n_valid)
        return {"data": rows}
    with _HOLDER_LOCK:
        if _HOLDER_CACHE["rows"]:
            return {"data": _HOLDER_CACHE["rows"], "stale": True}
    return {"data": [], "error": "东财 F10 股东研究接口失败"}


def _fetch_one_holder_history(sym: str) -> list[dict]:
    """单只股票 F10 股东户数全历史 → 多期行 (每期一行, 按报告期 END_DATE 展开)。

    东财 gdrs 数组约 10 期 (2.5 年季度数据), 按报告期降序。每期字段:
    END_DATE(报告期) / HOLDER_TOTAL_NUM(户数) / TOTAL_NUM_RATIO(户数环比%) /
    AVG_FREE_SHARES(户均流通股) / HOLD_FOCUS(集中度评级)。失败返回 [] (不抛, 保批量)。
    注意: 接口无「公告日」字段, point-in-time 按报告期 END_DATE 对齐 (季频因子标准简化)。
    """
    code = sym.split(".")[0]
    prefix = sym.split(".")[-1].lower()
    secucode = f"{prefix}{code}"
    try:
        r = _requests_mod.get(
            f"{_HOLDER_URL}?code={secucode}",
            headers={**HEADERS, "Referer": "https://emweb.securities.eastmoney.com/"}, timeout=6,
        )
        if r.status_code != 200:
            return []
        gdrs = (r.json() or {}).get("gdrs") or []
        out: list[dict] = []
        for g in gdrs:
            end_date = str(g.get("END_DATE") or "")[:10]
            if not end_date:
                continue
            out.append({
                "symbol": sym,
                "end_date": end_date,
                "holder_num": g.get("HOLDER_TOTAL_NUM"),
                "holder_num_chg": g.get("TOTAL_NUM_RATIO"),
                "avg_free_shares": g.get("AVG_FREE_SHARES"),
                "hold_focus": _HOLD_FOCUS_MAP.get(str(g.get("HOLD_FOCUS") or "")),
            })
        return out
    except Exception:  # noqa: BLE001
        return []


def _fetch_holder_history_rows() -> list[dict]:
    """全市场股东户数季频历史 (沪深, 排除北交所 8/4/92 前缀), 展平为 symbol×报告期。"""
    from concurrent.futures import ThreadPoolExecutor
    syms = _load_instruments()
    syms = [s for s in syms if not str(s).startswith(("8", "4", "92")) and s.endswith((".SH", ".SZ"))]
    log.info("holder_num_history: fetching %d symbols (24 threads)", len(syms))
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=24) as ex:
        for hist in ex.map(_fetch_one_holder_history, syms):
            rows.extend(hist)
    return rows


@app.get("/holder_num_history")
def holder_num_history(refresh: bool = False) -> dict:
    """全市场股东户数季频历史 (东财 F10 股东研究, 各股约 10 期季度, 按报告期展开)。

    输出行: symbol / end_date(报告期) / holder_num(户数) / holder_num_chg(环比%) /
    avg_free_shares(户均流通股) / hold_focus(集中度 1-5)。缓存 24h; refresh=true 绕过。
    供后端 ext_holder_num 季频 point-in-time 落盘 (一次拉取即成 2.5 年历史序列)。
    """
    with _HOLDER_LOCK:
        if not refresh and _HOLDER_HIST_CACHE["rows"] and \
                time.time() - _HOLDER_HIST_CACHE["last_ok"] < _HOLDER_TTL:
            return {"data": _HOLDER_HIST_CACHE["rows"]}
    try:
        rows = _fetch_holder_history_rows()
    except Exception as e:  # noqa: BLE001
        log.warning("holder_num_history fetch fail: %s", e)
        rows = []
    if rows:
        with _HOLDER_LOCK:
            _HOLDER_HIST_CACHE["rows"] = rows
            _HOLDER_HIST_CACHE["last_ok"] = time.time()
        n_valid = sum(1 for r in rows if r.get("holder_num") is not None)
        log.info("holder_num_history: %d rows, %d 有户数", len(rows), n_valid)
        return {"data": rows}
    with _HOLDER_LOCK:
        if _HOLDER_HIST_CACHE["rows"]:
            return {"data": _HOLDER_HIST_CACHE["rows"], "stale": True}
    return {"data": [], "error": "东财 F10 股东研究接口失败"}


@app.on_event("startup")
def _start_full_rt_refresher() -> None:
    """FastAPI startup: 拉起全市场行情后台刷新线程 (90s 一轮)"""
    if not any(t.name == "full-rt" for t in threading.enumerate()):
        t = threading.Thread(target=_full_market_refresher, daemon=True, name="full-rt")
        t.start()
        log.info("full-market refresher started (TTL %.0fs)", _FULL_RT_TTL)


if __name__ == "__main__":
    import os
    import uvicorn
    # 默认只监听本机 (安全); 服务器部署需要公网访问时设 AKSOURCE_HOST=0.0.0.0
    host = os.environ.get("AKSOURCE_HOST", "127.0.0.1")
    port = int(os.environ.get("AKSOURCE_PORT", "3021"))
    uvicorn.run(app, host=host, port=port, log_level="info")
