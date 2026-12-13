"""冻结量化投研排名跟单的执行输入；拒绝模拟仓无法表达的配置。"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from app.api.factor_rank import (
    DEFAULT_PRESET,
    REVERSE_FACTORS,
    SNAPSHOT_STYLES,
    STYLE_FACTORS,
    WEIGHT_PRESETS,
    _resolve_weights,
)
from app.strategy.paper import MAX_POSITION_SYMBOLS

DIFFERENCES = [
    "排名信号在收盘数据确认后按当日截面评估，委托交给原模拟仓按次日开盘撮合；不回填历史信号。",
    "模拟仓佣金最低 5 元，回测无此下限；同费率不保证同成本、同收益。",
    "每日渐进调仓（默认最多换 1 只），并非一次性对齐目标组合；跳空、涨跌停、顺延会改变成交。",
    "排名仅覆盖沪深正常可交易股（已剔除北交所/ST/退市），不含 ETF。",
    "满仓换仓时先卖后买：卖出次日开盘成交回款后，下一交易日才按最新排名买入，天然滞后一天。",
]


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, default=str).encode()
    ).hexdigest()


def _number(value, name: str, low: float, high: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise ValueError(f"{name} 必须在 {low} 至 {high} 之间")
    return float(value)


def _definition_fingerprint() -> str:
    """排名体系定义指纹：因子结构、快照结构、方向、权重方案任一变更都触发重新绑定。"""
    return digest(
        {
            "style_factors": STYLE_FACTORS,
            "snapshot_styles": SNAPSHOT_STYLES,
            "reverse_factors": sorted(REVERSE_FACTORS),
            "weight_presets": WEIGHT_PRESETS,
            "default_preset": DEFAULT_PRESET,
        }
    )


def make_snapshot(data_dir: Path, engine, source: dict, account: dict | None = None) -> dict:
    raw = source.get("config") if isinstance(source.get("config"), dict) else source
    if not isinstance(raw, dict):
        raise ValueError("排名跟单配置必须是对象")

    preset = raw.get("preset") or DEFAULT_PRESET
    if not isinstance(preset, str) or preset not in WEIGHT_PRESETS:
        raise ValueError("请选择有效的权重方案")

    weights = _resolve_weights(preset)

    top_k = raw.get("top_k", 10)
    _number(top_k, "目标持仓数", 1, MAX_POSITION_SYMBOLS)
    if int(top_k) != top_k:
        raise ValueError("目标持仓数必须是整数")

    max_daily_trades = raw.get("max_daily_trades", 2)
    _number(max_daily_trades, "每日调仓上限", 1, 20)
    if int(max_daily_trades) != max_daily_trades:
        raise ValueError("每日调仓上限必须是整数")

    max_exposure_pct = raw.get("max_exposure_pct", 1.0)
    _number(max_exposure_pct, "最大仓位敞口", 0.1, 1.0)

    # 下单前风控门槛 (默认开启, 可调; 参与快照冻结)
    risk = {
        "drawdown_threshold": _number(raw.get("drawdown_threshold", 0.10), "回撤熔断阈值", 0.05, 0.30),
        "max_single": _number(raw.get("max_single", 0.15), "单票仓位上限", 0.05, 0.50),
        "max_sector": _number(raw.get("max_sector", 0.30), "行业仓位上限", 0.10, 0.60),
        "stop_loss_pct": _number(raw.get("stop_loss_pct", 0.08), "固定止损", 0.02, 0.30),
        "take_profit_pct": _number(raw.get("take_profit_pct", 0.20), "移动止盈激活线", 0.05, 0.50),
        "trail_pct": _number(raw.get("trail_pct", 0.08), "跟踪回撤", 0.02, 0.30),
        "max_position_ratio": _number(raw.get("max_position_ratio", 0.20), "流动性市值/成交额上限", 0.05, 1.0),
    }

    if account is None:
        raise ValueError("请先创建模拟账户")

    fees = {
        "commission_pct": float(account.get("commission_pct", 0.0002)),
        "stamp_tax_pct": float(account.get("stamp_tax_pct", 0.0)),
        "slippage_bps": float(account.get("slippage_bps", 5.0)),
    }

    snapshot = {
        "kind": "rank",
        "preset": preset,
        "weights": weights,
        "top_k": int(top_k),
        "max_daily_trades": int(max_daily_trades),
        "max_exposure_pct": max_exposure_pct,
        "risk": risk,
        "fees": fees,
        "initial_capital": float(account.get("initial_cash", 0)),
        "definition": _definition_fingerprint(),
        "name": f"量化投研排名·{preset}",
        "source": source.get("label") or f"权重方案 {preset}",
    }
    return {"snapshot": snapshot, "revision": digest(snapshot), "differences": DIFFERENCES}


def check_revision(data_dir: Path, engine, snapshot: dict) -> None:
    if snapshot.get("kind") != "rank":
        raise ValueError("跟单快照类型不符，请重新绑定")
    if _definition_fingerprint() != snapshot["definition"]:
        raise ValueError("量化投研排名体系已变更，请重新预览并绑定")
    if snapshot.get("preset") not in WEIGHT_PRESETS:
        raise ValueError("权重方案已移除，请重新预览并绑定")
    if _resolve_weights(snapshot["preset"]) != snapshot["weights"]:
        raise ValueError("权重方案已调整，请重新预览并绑定")
