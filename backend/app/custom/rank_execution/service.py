"""量化投研排名策略的自动调仓编排。仅写扩展绑定/检查点，通过 paper 公开函数创建普通订单。"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from datetime import datetime, time
from pathlib import Path

from app.market_time import CN_TZ, cn_now
from app.services.fs_utils import atomic_write_text
from app.strategy import paper, paper_auto
from app.strategy.account_analytics import account_risk_gate

from .snapshot import DIFFERENCES, check_revision, digest, make_snapshot

logger = logging.getLogger(__name__)
PREFIX = "rank-exec:"


class RankExecutionService:
    def __init__(self, data_dir: Path, engine, screener, quotes=None):
        self.data_dir = Path(data_dir)
        self.root = self.data_dir / "user_data" / "extensions" / "rank_execution"
        self.engine = engine  # BacktestEngine（供 _build_cross_section 复用）
        self.screener = screener
        self.quotes = quotes
        self.lock = threading.RLock()
        self.stopping = threading.Event()

    # ── 状态读写 ─────────────────────────────────────────
    def _path(self, account: str) -> Path:
        return self.root / f"{paper.validate_account_id(account)}.json"

    def _load(self, account: str) -> dict | None:
        path = self._path(account)
        if not path.exists():
            return None
        state = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(state, dict)
            or state.get("version") != 1
            or state.get("account") != account
            or not isinstance(state.get("snapshot"), dict)
        ):
            raise ValueError("排名跟单状态版本或内容不可用，已停止执行；请检查扩展数据")
        if digest(state["snapshot"]) != state.get("revision"):
            raise ValueError("排名跟单参数快照校验失败，已停止执行")
        state.setdefault("enabled", False)
        state.setdefault("status", "paused")
        state.setdefault("message", "请核对参数后恢复跟单")
        for key, default in (("events", []), ("last_bar", None)):
            state.setdefault(key, default)
        if not isinstance(state["enabled"], bool):
            raise ValueError("排名跟单启用状态不可用，已停止执行")
        return state

    def _save(self, state: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self._path(state["account"]),
            json.dumps(state, ensure_ascii=False, allow_nan=False, indent=2),
        )

    def get(self, account: str) -> dict | None:
        with self.lock:
            state = self._load(account)
            return {**state, "differences": DIFFERENCES} if state else None

    def list_bindings(self) -> list[dict]:
        with self.lock:
            result = []
            for path in sorted(self.root.glob("*.json")):
                try:
                    state = self._load(path.stem)
                    result.append(
                        {
                            "account": state["account"],
                            "name": state["snapshot"]["name"],
                            "enabled": state["enabled"],
                            "status": state["status"],
                            "message": state["message"],
                        }
                    )
                except (ValueError, OSError, KeyError, TypeError):
                    result.append(
                        {
                            "account": path.stem,
                            "name": "排名快照不可读",
                            "enabled": False,
                            "status": "blocked",
                            "message": "请检查扩展数据后重新绑定",
                        }
                    )
            return result

    # ── 预览与绑定 ───────────────────────────────────────
    def preview(self, source: dict, account: str = "default") -> dict:
        with self.lock:
            return make_snapshot(
                self.data_dir, self.engine, source, paper.get_account(self.data_dir, account)
            )

    def bind(
        self, account: str, source: dict, revision: str, *, disable_legacy=False, now=None
    ) -> dict:
        with self.lock:
            preview = self.preview(source, account)
            if revision != preview["revision"]:
                raise ValueError("排名体系或参数在预览后发生变化，请重新预览")
            now = (now or cn_now()).astimezone(CN_TZ)
            with paper.PAPER_LOCK:
                old = self._load(account)
                acc = paper.get_account(self.data_dir, account)
                if not acc or acc.get("status") != "active":
                    raise ValueError("请先创建或解冻模拟账户")
                positions = paper.load_positions(self.data_dir, account)
                orders = paper.load_orders(self.data_dir, account)
                if any(p["qty"] > 0 for p in positions.values()) or any(
                    o["status"] == "pending" for o in orders
                ):
                    raise ValueError("为避免混用策略，请使用没有持仓和待成交委托的独立账户")
                if any(not str(o.get("source", "")).startswith(PREFIX) for o in orders):
                    raise ValueError("账户存在其他来源的历史委托，请新建独立账户绑定")
                legacy = paper_auto.load_auto_rules(self.data_dir, account, enabled_only=True)
                if legacy and not disable_legacy:
                    raise ValueError("存在启用的旧跟单规则，请确认停用后再绑定")
                snapshot = preview["snapshot"]
                if orders and any(acc[k] != v for k, v in snapshot["fees"].items()):
                    raise ValueError("账户已有成交记录且费用与新快照不同，请新建账户")
                if not math.isclose(acc["initial_cash"], snapshot["initial_capital"], abs_tol=0.01):
                    raise ValueError(
                        f"账户初始资金与快照不一致（需 {snapshot['initial_capital']:g}），请使用同本金账户"
                    )
                state = {
                    "version": 1,
                    "account": account,
                    "snapshot": snapshot,
                    "revision": preview["revision"],
                    "enabled": True,
                    "status": "waiting",
                    "message": "等待当日收盘数据确认",
                    "bound_at": now.isoformat(),
                    "last_bar": old.get("last_bar") if old else None,
                    "events": old.get("events", []) if old else [],
                }
                disabled = []
                try:
                    for rule in legacy:
                        paper_auto.set_enabled(self.data_dir, rule["id"], False, account)
                        disabled.append(rule)
                    if not orders:
                        paper.update_settings(self.data_dir, account, **snapshot["fees"])
                    self._save(state)
                except Exception:
                    for rule in disabled:
                        paper_auto.set_enabled(self.data_dir, rule["id"], True, account)
                    if not orders:
                        paper.update_settings(
                            self.data_dir, account, **{k: acc[k] for k in snapshot["fees"]}
                        )
                    raise
                return self.get(account)

    def set_enabled(self, account: str, enabled: bool) -> dict:
        with self.lock:
            state = self._load(account)
            if not state:
                raise ValueError("账户尚未绑定排名快照")
            if enabled:
                check_revision(self.data_dir, self.engine, state["snapshot"])
                self._check_account(state)
            state.update(
                enabled=enabled,
                status="waiting" if enabled else "paused",
                message="等待下一次评估" if enabled else "跟单已暂停；已有委托仍由模拟仓处理",
            )
            self._save(state)
            return self.get(account)

    def _check_account(self, state: dict) -> tuple[dict, dict, list]:
        account = state["account"]
        acc = paper.get_account(self.data_dir, account)
        if not acc or acc.get("status") != "active":
            raise ValueError("模拟账户不存在或已冻结")
        if paper_auto.load_auto_rules(self.data_dir, account, enabled_only=True):
            raise ValueError("检测到启用的旧跟单规则，请停用后恢复排名跟单")
        if any(acc[k] != v for k, v in state["snapshot"]["fees"].items()):
            raise ValueError("模拟账户费用已改变，请恢复为快照费率后重新启用")
        orders = paper.load_orders(self.data_dir, account)
        if any(not str(o.get("source", "")).startswith(PREFIX) for o in orders):
            raise ValueError("检测到其他来源委托，已暂停；请使用独立排名账户")
        return acc, paper.load_positions(self.data_dir, account), orders

    # ── 主循环 ───────────────────────────────────────────
    def tick(self, now: datetime | None = None) -> None:
        now = (now or cn_now()).astimezone(CN_TZ)
        if self.stopping.is_set():
            return
        with self.lock:
            results: dict = {}
            for path in sorted(self.root.glob("*.json")):
                if self.stopping.is_set():
                    break
                try:
                    state = self._load(path.stem)
                    if state and state["enabled"]:
                        self._tick_account(state, now, results)
                except Exception:
                    logger.exception("rank execution failed for account %s", path.stem)

    def _tick_account(self, state: dict, now: datetime, results: dict) -> None:
        try:
            check_revision(self.data_dir, self.engine, state["snapshot"])
            with paper.PAPER_LOCK:
                self._check_account(state)
            day = now.date()
            if now.time() < time(15, 5) or now.weekday() >= 5:
                state.update(status="waiting", message="等待交易日收盘确认；盘中不评估排名")
            elif state.get("last_bar") == day.isoformat():
                state.update(status="running", message="当日排名调仓已处理，等待下一交易日")
            elif self.screener.latest_date() != day:
                state.update(status="waiting", message="日线数据未更新到当日，不回放历史信号")
            elif (
                not self.quotes
                or not self.quotes.status().get("final_sync_done")
                or self.quotes.status().get("final_sync_failed")
            ):
                state.update(status="waiting", message="收盘快照尚未确认，请检查行情源与数据同步")
            else:
                key = (state["revision"], day)
                if key not in results:
                    cross = self._build_cross(state["snapshot"]["preset"])
                    prices = self._raw_close_map(day)
                    results[key] = (cross, prices)
                cross, prices = results[key]
                check_revision(self.data_dir, self.engine, state["snapshot"])
                self._daily_rebalance(state, cross, prices, day.isoformat())
                state.update(
                    last_bar=day.isoformat(), status="running", message="当日排名调仓已处理"
                )
        except Exception as exc:  # noqa: BLE001 — 排名计算无法确定时停用该绑定
            logger.warning(
                "rank execution paused for %s: %s", state["account"], type(exc).__name__
            )
            state.update(
                enabled=False,
                status="blocked",
                message=str(exc)
                if isinstance(exc, ValueError)
                else "排名调仓计算或存储失败，请检查数据与后端日志后恢复",
            )
        state["checked_at"] = now.isoformat()
        self._save(state)

    # ── 数据装配 ─────────────────────────────────────────
    def _build_cross(self, preset: str):
        from app.api.factor_rank import _build_cross_section

        cross, data_date = _build_cross_section(self.engine, preset)
        if cross.is_empty():
            raise ValueError("当前无可用因子截面数据")
        if "composite_score" not in cross.columns or "symbol" not in cross.columns:
            raise ValueError("排名截面缺少综合得分或代码列，不能下单")
        return cross

    def _raw_close_map(self, day) -> dict[str, float]:
        frame = self.screener._load_enriched_for_date(day)  # noqa: SLF001 — 同仓库内部复用
        if frame.is_empty() or "raw_close" not in frame.columns:
            raise ValueError("当日不复权价格不可用，不能可靠下单")
        out: dict[str, float] = {}
        for r in frame.select("symbol", "raw_close").to_dicts():
            price = _price(r.get("raw_close"))
            if price is not None:
                out[r["symbol"]] = price
        return out

    def _sector_map(self) -> dict[str, str]:
        from app.api.factor_rank import _load_industry_map

        ind = _load_industry_map(self.engine)
        if ind.is_empty():
            return {}
        return dict(zip(ind["symbol"].to_list(), ind["industry"].to_list(), strict=False))

    def _amount_map(self, day) -> dict[str, float]:
        """当日成交额 (流动性检查代理)。enriched 无 amount 列时返回空。"""
        try:
            frame = self.screener._load_enriched_for_date(day)  # noqa: SLF001
        except Exception:
            return {}
        if frame.is_empty() or "amount" not in frame.columns:
            return {}
        out: dict[str, float] = {}
        for r in frame.select("symbol", "amount").to_dicts():
            amt = _price(r.get("amount"))
            if amt is not None:
                out[r["symbol"]] = amt
        return out

    def _risk_gate(self, state, prices, day, risk_cfg) -> dict:
        """下单前组合级风控门槛，复用 account_analytics 纯函数。"""
        return account_risk_gate(
            self.data_dir,
            state["account"],
            prices,
            self._sector_map(),
            drawdown_threshold=float(risk_cfg.get("drawdown_threshold", 0.10)),
            max_single=float(risk_cfg.get("max_single", 0.15)),
            max_sector=float(risk_cfg.get("max_sector", 0.30)),
            stop_loss_pct=float(risk_cfg.get("stop_loss_pct", 0.08)),
            take_profit_pct=float(risk_cfg.get("take_profit_pct", 0.20)),
            trail_pct=float(risk_cfg.get("trail_pct", 0.08)),
            avg_amounts=self._amount_map(day),
            max_position_ratio=float(risk_cfg.get("max_position_ratio", 0.20)),
            end_date=day,
        )

    # ── 调仓决策 ─────────────────────────────────────────
    def _daily_rebalance(self, state: dict, cross, prices: dict[str, float], day: str) -> None:
        snap = state["snapshot"]
        top_k = snap["top_k"]

        ranked = cross.sort(
            ["composite_score", "turnover_rate"], descending=[True, True], nulls_last=True
        )
        target_symbols = ranked.head(top_k)["symbol"].to_list()
        target_set = set(target_symbols)
        score_map = {
            r["symbol"]: r["composite_score"]
            for r in ranked.select("symbol", "composite_score").to_dicts()
        }

        with paper.PAPER_LOCK:
            acc, positions, orders = self._check_account(state)

        held = {s for s, p in positions.items() if p["qty"] > 0}
        pending_buy = {o["symbol"] for o in orders if o["side"] == "buy" and o["status"] == "pending"}
        pending_sell = {
            o["symbol"] for o in orders if o["side"] == "sell" and o["status"] == "pending"
        }

        # ── 下单前风控门槛：回撤熔断 / 仓位限额 / 流动性 / 止损止盈 ──
        gate = self._risk_gate(state, prices, day, snap.get("risk", {}))
        if gate.get("block_all_buys"):
            self._event(
                state, "", "risk", "drawdown_breaker",
                "组合回撤触发熔断，暂停新增买入；止损信号仍会卖出",
            )
        stop_symbols = {s["symbol"] for s in gate.get("sell_signals", [])}
        blocked = gate.get("blocked_buys", {})

        # 卖出：止损止盈信号优先（即使仍在目标内也强制卖出），其次跌出目标组合者。
        forced_sell = {s for s in stop_symbols if s in held and s not in pending_sell}
        fallout_sell = sorted(
            held - target_set - pending_sell - forced_sell,
            key=lambda s: score_map.get(s, float("-inf")),
        )
        sell_candidates = (
            sorted(forced_sell, key=lambda s: score_map.get(s, float("-inf"))) + fallout_sell
        )
        # 买入：目标组合中未持有、未委托，且未被风控阻断的标的。
        buy_candidates = [
            s for s in target_symbols
            if s not in held and s not in pending_buy and s not in blocked
        ]

        max_sells = snap["max_daily_trades"] // 2
        # 建仓（无持仓且无待成交委托）不限制买入只数，一次买满 top_k；否则每日渐进调仓。
        building = not held and not pending_buy and not pending_sell
        max_buys = top_k if building else snap["max_daily_trades"] - max_sells
        buys = buy_candidates[:max_buys]
        if gate.get("block_all_buys"):
            buys = []

        with paper.PAPER_LOCK:
            # 先卖：释放席位与现金（次日开盘成交回款）。止损信号卖出也用 next_open。
            for symbol in sell_candidates[:max_sells]:
                reason = "risk_stop" if symbol in forced_sell else "rank_exit"
                self._submit_sell(state, orders, symbol, reason, day, prices)
            # 再买：预算仅用当前现金（卖出回款次日才到账，不预支）。
            acc, positions, orders = self._check_account(state)
            held_now = {s for s, p in positions.items() if p["qty"] > 0}
            reserved = sum(
                self._reserved(o, acc)
                for o in orders
                if o["status"] == "pending" and o["side"] == "buy"
            )
            available = max(0.0, acc["cash"] - reserved)
            mv = sum(
                positions[s]["qty"] * prices[s]
                for s in held_now
                if prices.get(s) is not None
            )
            equity = acc["cash"] + mv
            capacity = max(0.0, equity * snap["max_exposure_pct"] - mv - reserved)
            target_size = equity * snap["max_exposure_pct"] / top_k
            if not buys or available <= 0 or capacity <= 0:
                if sell_candidates[:max_sells]:
                    self._event(state, "", "info", "rank_rebalance", "已提交卖出，待回款后买入")
                return
            for symbol in buys:
                price = prices.get(symbol)
                if price is None:
                    self._event(state, symbol, "buy", "rank_entry", "缺少不复权价，未下单")
                    continue
                allocation = min(target_size, available, capacity)
                qty = paper.qty_from_amount(
                    max(0.0, allocation - paper.MIN_COMMISSION)
                    / (1 + acc["commission_pct"] + acc["slippage_bps"] / 10000),
                    price,
                )
                if qty <= 0:
                    self._event(state, symbol, "buy", "rank_entry", "预算不足一手，未下单")
                    continue
                order = self._submit(
                    state, orders, symbol, "buy", "rank_entry", day, price, qty=qty
                )
                if order:
                    cost = self._reserved(order, acc)
                    available -= cost
                    capacity -= cost

    def _submit_sell(self, state, orders, symbol, reason, day, prices) -> dict | None:
        price = prices.get(symbol)
        if price is None:
            return None
        capacity = paper.sell_capacity(self.data_dir, symbol, state["account"])
        qty = (
            int(max(0, capacity[0] - capacity[1]) // paper.LOT_SIZE) * paper.LOT_SIZE
            if capacity
            else 0
        )
        if qty:
            return self._submit(
                state, orders, symbol, "sell", reason, day, price, qty=qty, order_type="next_open"
            )
        return None

    def _submit(
        self,
        state: dict,
        orders: list,
        symbol: str,
        side: str,
        reason: str,
        bar: str,
        price: float,
        *,
        qty: int,
        order_type="next_open",
    ) -> dict | None:
        token = hashlib.sha256(
            f"{state['revision']}|{bar}|{symbol}|{side}|{reason}".encode()
        ).hexdigest()[:24]
        source = f"{PREFIX}{token}:{reason}"
        if any(o.get("source") == source for o in orders):
            return None
        if any(
            o["symbol"] == symbol and o["status"] == "pending" and o["side"] == side
            for o in orders
        ):
            return None
        if self.stopping.is_set():
            return None
        order, error = paper.create_order(
            self.data_dir,
            symbol,
            side,
            account_id=state["account"],
            qty=qty,
            ref_price=price,
            asset_type="stock",
            order_type=order_type,
            source=source,
        )
        self._event(state, symbol, side, reason, error or "已提交委托", order)
        if order:
            orders.append(order)
        return order

    @staticmethod
    def _reserved(order: dict, acc: dict) -> float:
        price = _price(order.get("ref_price"))
        if price is None:
            raise ValueError("待成交买单缺少参考价，不能可靠计算资金占用")
        return order["qty"] * price * (1 + acc["slippage_bps"] / 10000) + paper.buy_fee(
            order["qty"], price, acc["commission_pct"]
        )

    def _event(self, state, symbol, side, reason, message, order=None) -> None:
        state["events"] = [
            {
                "at": cn_now().isoformat(),
                "symbol": symbol,
                "side": side,
                "reason": reason,
                "message": message,
                "order_id": order["id"] if order else None,
            },
            *state.get("events", []),
        ][:100]


def _price(value) -> float | None:
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    return None
