"""eltdx 插件 provider — 通达信 7709 协议开源 Python API。

竞价异动专用数据源 (非通用行情路由):
- 全市场竞价终态批量快照 (get_snapshots, 极快) → 高开初筛
- 单只竞价逐秒明细 (auction_data, 含历史日期) → 竞价量比复筛

许可: 非商业学习研究; 禁止生产环境与自动化交易 (见项目 LICENSE)。

数据契约 (实测 2026-12-18, eltdx 3.3.8):
- get_snapshots 批量极快 (10 只 45ms), open_price 全天 = 竞价开盘价 (A 股开盘价由竞价产生),
  故高开幅度可盘中/盘后从快照拿, 无需竞价时刻。
- auction_data(code, date) 的 open_volume = 竞价成交量 (手), open_amount = 竞价成交额 (元),
  open_change_pct = (open-pre_close)/pre_close*100 (百分数制); date=None 走当日, 传日期走历史。
- 竞价量比 = 今日 open_volume / 上一交易日 open_volume, 只能逐只 auction_data 拿,
  故第二段只对「高开候选」(通常几十只) 补算, 避开全市场逐只 (约 41 min) 的慢路径。
"""
from __future__ import annotations

import contextlib
import importlib.util
import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

_DATASETS: tuple[str, ...] = ()  # 竞价扫描为非路由数据集


def _module_available() -> bool:
    try:
        return importlib.util.find_spec("eltdx") is not None
    except Exception:  # noqa: BLE001 — find_spec 对损坏安装也会抛
        return False


def availability() -> tuple[bool, str]:
    """loader 启动自检: eltdx 可 import 即注册。不抛异常。"""
    if not _module_available():
        return False, "eltdx 未安装 (点击「安装依赖」pip install eltdx)"
    return True, "ok"


@dataclass
class _EltdxConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "eltdx"
    display_name: str = "eltdx"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


# symbol 转换: TSP "000001.SZ" <-> eltdx "sz000001"
_EXCH_TO_ELTDX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}
_EXCH_FROM_ELTDX = {"sh": "SH", "sz": "SZ", "bj": "BJ"}


def to_full_code(symbol: str) -> str:
    """TSP symbol ("000001.SZ") → eltdx full_code ("sz000001")。"""
    code, _, exch = symbol.partition(".")
    return _EXCH_TO_ELTDX.get(exch.upper(), exch.lower()) + code


def to_symbol(full_code: str) -> str:
    """eltdx full_code ("sz000001") → TSP symbol ("000001.SZ")。"""
    exch = full_code[:2].lower()
    code = full_code[2:]
    return f"{code}.{_EXCH_FROM_ELTDX.get(exch, exch.upper())}"


def _f(value) -> float | None:
    """数值兜底: None/非数值/NaN → None; 保留负数 (涨跌幅可负)。"""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if v != v else v  # NaN → None


def _price(value) -> float | None:
    """价格/金额: 仅 >0 有效 (价格不为负)。"""
    v = _f(value)
    return v if v is not None and v > 0 else None


class EltdxProvider:
    """eltdx 竞价扫描数据源。"""

    name = "eltdx"
    builtin = True

    # eltdx get_snapshots 单次批量安全上限 (实测 1000 只触发 TCP 流关闭, 500 只稳定)
    _SNAPSHOT_BATCH = 500

    def __init__(self) -> None:
        self.config = _EltdxConfig()
        self._client = None

    def close(self) -> None:  # loader.load_all 重建注册表时会对每个 provider 调 close
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._client.close()
            self._client = None

    def _get_client(self):
        if self._client is None:
            from eltdx import TdxClient

            self._client = TdxClient(timeout=5)
        return self._client

    # ---- 竞价扫描 ----

    def all_a_shares(self) -> list[str]:
        """全市场 A 股 full_code 列表 (与快照接口同源对齐)。

        用本地 instruments 会混入退市/停牌股, 与快照返回记录数不匹配,
        触发 eltdx recover_batch 重试预算耗尽; 故代码列表直接取自 eltdx。
        """
        return self._get_client().codes.all_a_shares()

    def auction_snapshot(self, codes: list[str]) -> list[dict]:
        """全市场竞价终态批量快照 → [{full_code, open, prev_close, volume, amount}]。

        open_price 全天 = 竞价开盘价, 用于高开初筛; volume/amount 仅作展示参考
        (收盘后为全天量, 不代表竞价量), 竞价量以 auction_detail 的 open_volume 为准。
        按 _SNAPSHOT_BATCH 分批拉取, 规避单次超大请求触发 TCP 流关闭。
        """
        client = self._get_client()
        out: list[dict] = []
        for i in range(0, len(codes), self._SNAPSHOT_BATCH):
            part = codes[i : i + self._SNAPSHOT_BATCH]
            records = client.quotes.get_snapshots(part, on_missing="skip")
            for r in records:
                out.append({
                    "full_code": r.full_code,
                    "open": _price(r.open_price),
                    "prev_close": _price(r.pre_close_price),  # QuoteSnapshot 字段为 pre_close_price
                    "volume": int(r.total_hand) if r.total_hand else None,  # 手
                    "amount": _price(r.amount),
                })
        return out

    def auction_detail(self, code: str, date: str | None = None) -> dict:
        """单只竞价明细 (date=None 走当日, 传日期走历史)。返回竞价终态关键字段。

        open_volume 单位手, open_amount 单位元, open_change_pct 百分数制。
        """
        client = self._get_client()
        a = client.helpers.auction_data(code, date)
        return {
            "full_code": a.code,
            "trade_date": str(a.trading_date) if a.trading_date is not None else None,
            "open": _price(a.open_price),
            "prev_close": _price(a.pre_close_price),
            "open_volume": int(a.open_volume) if a.open_volume else None,  # 手
            "open_amount": _price(a.open_amount),  # 元
            "open_change_pct": _f(a.open_change_pct),  # 百分数制 (可为负)
        }

    def auction_scan(
        self,
        codes: list[str],
        prev_date: str,
        *,
        open_pct_threshold: float = 5.0,
        volume_ratio_threshold: float = 10.0,
    ) -> dict:
        """两段式竞价扫描 (当日实时口径)。

        第一段: 全市场快照批量 → 高开 (open/prev_close-1) ≥ open_pct_threshold% 初筛。
        第二段: 候选逐只 auction_detail(当日) + auction_detail(prev_date) → 竞价量比复筛。

        返回 {"date", "prev_date", "scanned", "candidate_count", "hits": [...]}。
        """
        snapshots = self.auction_snapshot(codes)

        candidates: list[dict] = []
        for s in snapshots:
            open_ = s["open"]
            prev = s["prev_close"]
            if not open_ or not prev:
                continue
            gap_pct = (open_ / prev - 1.0) * 100.0
            if gap_pct >= open_pct_threshold:
                candidates.append(s)

        hits: list[dict] = []
        for s in candidates:
            full_code = s["full_code"]
            try:
                today = self.auction_detail(full_code, None)  # 当日竞价量
                prev_day = self.auction_detail(full_code, prev_date)  # 昨日竞价量
            except Exception as e:  # noqa: BLE001 — 单只失败不阻断整轮
                logger.warning("eltdx 竞价明细拉取失败 %s: %s", full_code, e)
                continue
            vol = today["open_volume"]
            prev_vol = prev_day["open_volume"]
            ratio = (vol / prev_vol) if (vol and prev_vol) else None
            if ratio is None or ratio < volume_ratio_threshold:
                continue
            hits.append({
                "full_code": full_code,
                "open": today["open"],
                "prev_close": today["prev_close"],
                # 统一小数制 (与 TSP enriched change_pct 对齐)
                "open_change_pct": round(today["open_change_pct"] / 100.0, 6)
                if today["open_change_pct"] is not None else None,
                "open_volume": vol,
                "prev_open_volume": prev_vol,
                "volume_ratio": round(ratio, 2),
                "open_amount": today["open_amount"],
            })

        hits.sort(key=lambda r: r["volume_ratio"], reverse=True)
        return {
            "date": prev_date,
            "scanned": len(codes),
            "candidate_count": len(candidates),
            "hits": hits,
        }
