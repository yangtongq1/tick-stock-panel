"""真实模拟账户分析模块：成本台账、净值收益、持仓权重与下单前风控门槛。"""

import json
from datetime import date

import polars as pl
import pytest

from app.market_time import CN_TZ, cn_now, cn_today
from app.strategy import paper
from app.strategy.account_analytics import (
    account_risk_gate,
    fills_summary,
    holding_returns,
    holding_weights,
    nav_report,
    realized_cost_attribution,
)

DAY = date(2026, 10, 26)


def _seed_bars(root, symbols, day_str, closes):
    """写 kline_daily 日K (open/high/low/close 全取 closes)。"""
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(root))
    repo.append_daily(
        pl.DataFrame(
            {
                "symbol": symbols,
                "date": [date.fromisoformat(day_str)] * len(symbols),
                "open": [float(closes[s]) for s in symbols],
                "high": [float(closes[s]) for s in symbols],
                "low": [float(closes[s]) for s in symbols],
                "close": [float(closes[s]) for s in symbols],
                "volume": [10000.0] * len(symbols),
                "amount": [100000.0] * len(symbols),
            }
        )
    )
    return repo


def _write_nav(root, rows):
    p = root / "paper" / "accounts" / "default" / "nav" / "daily.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    paper.create_account(tmp_path, 100_000)
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    monkeypatch.setattr(paper, "cn_now", lambda: cn_now())
    return tmp_path


def _build_position(env):
    """买入 3 只各 1000 股，成交并结算，返回 symbols。"""
    symbols = ["000001.SZ", "000002.SZ", "000003.SZ"]
    prices = {"000001.SZ": 10.0, "000002.SZ": 20.0, "000003.SZ": 30.0}
    for s in symbols:
        paper.create_order(env, s, "buy", qty=1000, ref_price=prices[s], order_type="next_open")
    _seed_bars(env, symbols, "2026-10-26", prices)
    assert paper.settle_day(env, "2026-10-26")["filled"] == 3
    return symbols, prices


def test_fills_summary_real_fees(env):
    _build_position(env)
    s = fills_summary(env)
    assert s["n_fills"] == 3
    assert s["n_buys"] == 3 and s["n_sells"] == 0
    # 每笔 notional≈10005/20010/30015，佣金 max(notional*0.00025, 5) = 5+5+7.5
    assert s["commission"] == pytest.approx(17.5, abs=0.1)
    assert s["stamp_tax"] == 0.0
    assert s["total_fee"] == pytest.approx(17.5, abs=0.1)
    assert s["buy_notional"] > 0
    assert s["turnover"] is not None and s["turnover"] > 0


def test_nav_report_period_return(env):
    symbols, prices = _build_position(env)
    # 次日股价翻倍 → 净值上涨
    doubled = {s: p * 2.0 for s, p in prices.items()}
    _seed_bars(env, symbols, "2026-10-27", doubled)
    paper.settle_day(env, "2026-10-27")
    rep = nav_report(env)
    assert rep["n_points"] >= 2
    assert rep["period_return"] > 0
    assert rep["annualized_return"] is not None
    assert rep["var_cvar"]["n_obs"] >= 1


def test_holding_weights_market_value(env):
    symbols, _ = _build_position(env)
    hw = holding_weights(env)
    assert hw["n_holdings"] == 3
    assert set(hw["symbols"]) == set(symbols)
    assert abs(float(hw["weights"].sum()) - 1.0) < 1e-9
    # 权重按市值近似 1:2:3（成交价含滑点与最低佣金，比例略有偏差）
    w = {r["symbol"]: r["weight"] for r in hw["rows"]}
    assert w["000003.SZ"] > w["000002.SZ"] > w["000001.SZ"]
    assert abs(w["000002.SZ"] / w["000001.SZ"] - 2.0) < 0.01
    assert abs(w["000003.SZ"] / w["000001.SZ"] - 3.0) < 0.01


def test_holding_returns_interval(env):
    symbols, prices = _build_position(env)
    doubled = {s: p * 2.0 for s, p in prices.items()}
    _seed_bars(env, symbols, "2026-10-27", doubled)
    rets = holding_returns(env, start_date="2026-10-26", end_date="2026-10-27")
    for s in symbols:
        assert abs(rets[s] - 1.0) < 1e-6


def test_realized_cost_attribution(env):
    _build_position(env)
    _seed_bars(env, ["000001.SZ", "000002.SZ", "000003.SZ"], "2026-10-27",
               {"000001.SZ": 10.0, "000002.SZ": 20.0, "000003.SZ": 30.0})
    paper.settle_day(env, "2026-10-27")
    c = realized_cost_attribution(env)
    assert c["realized_total_fee"] == pytest.approx(17.5, abs=0.1)
    assert c["turnover"] is not None


def test_risk_gate_drawdown_blocks_buys(env):
    paper.create_account(env, 100_000)
    _write_nav(env, [
        {"date": "2026-10-20", "nav": 100000.0},
        {"date": "2026-10-21", "nav": 90000.0},
        {"date": "2026-10-22", "nav": 80000.0},
    ])
    gate = account_risk_gate(env, drawdown_threshold=0.10)
    assert gate["drawdown"]["triggered"] is True
    assert gate["block_all_buys"] is True
    assert gate["drawdown"]["current_drawdown"] <= -0.10


def test_risk_gate_stop_loss_signal(env):
    symbols, prices = _build_position(env)
    # 次日暴跌 → 触发固定止损 (entry=avg_cost≈滑点后成本)
    crash = {"000001.SZ": 5.0, "000002.SZ": 10.0, "000003.SZ": 15.0}
    _seed_bars(env, symbols, "2026-10-27", crash)
    gate = account_risk_gate(env, price_map=crash, stop_loss_pct=0.08)
    assert gate["n_sell_signals"] == 3
    assert all(s["action"] == "stop_loss" for s in gate["sell_signals"])


def test_risk_gate_sector_limit(env):
    symbols, _ = _build_position(env)
    # 全仓单行业，max_sector=0.10 → 行业超限
    sector_map = {s: "银行" for s in symbols}
    gate = account_risk_gate(env, sector_map=sector_map, max_sector=0.10)
    assert gate["position_limits"]["n_sector_breaches"] == 1
    assert "银行" in {s["sector"] for s in gate["position_limits"]["sector_breaches"]}


# ── /attribution/account 端点（轻量分支：账户不存在 / 无持仓）──────────────
def _attribution_client(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.factor_rank import router

    fake_engine = SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=str(tmp_path)))
    )
    monkeypatch.setattr("app.api.factor_rank._get_engine", lambda request: fake_engine)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_attribution_account_missing(tmp_path, monkeypatch):
    client = _attribution_client(tmp_path, monkeypatch)
    resp = client.get("/api/factor-rank/attribution/account?account=default")
    assert resp.status_code == 200
    body = resp.json()
    assert body["account"] == "default"
    assert "模拟账户不存在" in body["note"]


def test_attribution_account_no_holdings(env, monkeypatch):
    paper.create_account(env, 100_000)
    client = _attribution_client(env, monkeypatch)
    resp = client.get("/api/factor-rank/attribution/account?account=default")
    assert resp.status_code == 200
    body = resp.json()
    assert "暂无持仓" in body["note"]
    assert body["fills"]["n_fills"] == 0
    assert body["cost"]["realized_total_fee"] == 0.0
