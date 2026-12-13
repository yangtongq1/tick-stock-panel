"""量化投研排名跟单扩展：快照冻结、排名调仓决策、门控与 API 契约。"""

import json
from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.custom.rank_execution.service import RankExecutionService
from app.market_time import CN_TZ
from app.strategy import paper

DAY = date(2026, 10, 26)
NOW = datetime(2026, 10, 26, 16, tzinfo=CN_TZ)


def make_cross(pairs):
    """pairs: list[(symbol, composite_score)] → 排名截面。"""
    return pl.DataFrame(
        {
            "symbol": [s for s, _ in pairs],
            "composite_score": [sc for _, sc in pairs],
            "turnover_rate": [1.0] * len(pairs),
        }
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    paper.create_account(tmp_path, 100_000)

    class Screener:
        def latest_date(self):
            return DAY

        def _load_enriched_for_date(self, _day):
            return pl.DataFrame()

    screener = Screener()
    quotes = SimpleNamespace(status=lambda: {"final_sync_done": True, "final_sync_failed": None})
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    monkeypatch.setattr(paper, "cn_now", lambda: NOW)
    service = RankExecutionService(tmp_path, SimpleNamespace(), screener, quotes)
    return SimpleNamespace(root=tmp_path, service=service)


def set_cross(env, pairs):
    cross = make_cross(pairs)
    env.service._build_cross = lambda _preset: cross
    env.service._raw_close_map = lambda _day: {s: 10.0 for s, _ in pairs}


def bind(env, **config):
    source = {"preset": "去噪", "top_k": 3, **config}
    preview = env.service.preview(source)
    return env.service.bind("default", source, preview["revision"], now=NOW)


def test_snapshot_freezes_rank_params(env):
    preview = env.service.preview({"preset": "行业对标", "top_k": 8, "max_daily_trades": 4})
    snap = preview["snapshot"]
    assert snap["kind"] == "rank"
    assert snap["preset"] == "行业对标"
    assert snap["top_k"] == 8
    assert snap["max_daily_trades"] == 4
    assert set(snap["weights"]) >= {"动量", "质量", "价值"}
    assert abs(sum(snap["weights"].values()) - 1.0) < 1e-9


@pytest.mark.parametrize(
    "extra",
    [
        {"preset": "不存在的方案"},
        {"top_k": 0},
        {"top_k": 51},
        {"max_daily_trades": 0},
        {"max_exposure_pct": 0.0},
        {"max_exposure_pct": 1.5},
    ],
)
def test_invalid_params_rejected(env, extra):
    with pytest.raises(ValueError):
        env.service.preview({"preset": "去噪", "top_k": 3, **extra})


def test_empty_account_builds_full_top_k(env):
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4), ("000004.SZ", 3)])
    bind(env, top_k=3)
    env.service.tick(NOW)
    orders = paper.load_orders(env.root)
    assert len(orders) == 3
    assert all(o["side"] == "buy" and o["order_type"] == "next_open" for o in orders)
    assert {o["symbol"] for o in orders} == {"000001.SZ", "000002.SZ", "000003.SZ"}
    # 等权：每只约 100000 / 3
    for o in orders:
        assert abs(o["qty"] * o["ref_price"] - 100_000 / 3) < 2000


def test_repeat_tick_does_not_duplicate(env):
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4)])
    bind(env, top_k=3)
    env.service.tick(NOW)
    env.service.tick(NOW)
    assert len(paper.load_orders(env.root)) == 3


def test_wait_for_close_and_confirmed_bar(env):
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4)])
    bind(env, top_k=3)
    env.service.tick(NOW.replace(hour=14))
    assert paper.load_orders(env.root) == []
    env.service.quotes.status = lambda: {
        "final_sync_done": True,
        "final_sync_failed": "unconfirmed",
    }
    env.service.tick(NOW)
    assert paper.load_orders(env.root) == []


def test_disabled_binding_does_not_evaluate(env):
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4)])
    bind(env, top_k=3)
    env.service.set_enabled("default", False)
    env.service.tick(NOW)
    assert paper.load_orders(env.root) == []


def test_preview_revision_prevents_stale_binding(env, monkeypatch):
    from app.custom.rank_execution import snapshot as snap_module

    preview = env.service.preview({"preset": "去噪", "top_k": 3})
    # 预览后权重解析变化（模拟排名体系变更）
    monkeypatch.setattr(snap_module, "_resolve_weights", lambda preset: {"x": 1.0})
    with pytest.raises(ValueError, match="预览"):
        env.service.bind("default", {"preset": "去噪", "top_k": 3}, preview["revision"], now=NOW)


def test_definition_change_pauses(env, monkeypatch):
    from app.custom.rank_execution import snapshot as snap_module

    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4)])
    bind(env, top_k=3)
    monkeypatch.setattr(snap_module, "_definition_fingerprint", lambda: "changed")
    env.service.tick(NOW)
    assert paper.load_orders(env.root) == []
    assert env.service.get("default")["status"] == "blocked"


def test_newer_or_corrupt_state_is_not_executed(env):
    set_cross(env, [("000001.SZ", 6)])
    bind(env, top_k=3)
    state = env.service._load("default")
    state["version"] = 999
    env.service._save(state)
    env.service.tick(NOW)
    assert paper.load_orders(env.root) == []


def _seed_daily(env, symbols, days):
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(env.root))
    for d in days:
        repo.append_daily(
            pl.DataFrame(
                {
                    "symbol": symbols,
                    "date": [DAY.replace(day=d)] * len(symbols),
                    "open": [10.0] * len(symbols),
                    "high": [10.0] * len(symbols),
                    "low": [10.0] * len(symbols),
                    "close": [10.0] * len(symbols),
                    "volume": [10000.0] * len(symbols),
                    "amount": [100000.0] * len(symbols),
                }
            )
        )
    return repo


def test_full_position_swap_is_staggered(env, monkeypatch):
    symbols = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"]
    # 建仓 top_k=3：买排名前三。
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4), ("000004.SZ", 3)])
    bind(env, top_k=3)
    env.service.tick(NOW)
    assert len([o for o in paper.load_orders(env.root) if o["side"] == "buy"]) == 3

    # 次日开盘成交建仓单。
    _seed_daily(env, symbols, [27, 28, 29])
    assert paper.settle_day(env.root, "2026-10-27")["filled"] == 3

    # 排名变化：000001 跌出、000004 进入，每日只换 1 只。
    set_cross(env, [("000004.SZ", 7), ("000002.SZ", 5), ("000003.SZ", 4), ("000001.SZ", 1)])
    monkeypatch.setattr(paper, "cn_today", lambda: DAY.replace(day=28))
    monkeypatch.setattr(paper, "cn_now", lambda: NOW.replace(day=28))
    env.service.screener.latest_date = lambda: DAY.replace(day=28)
    env.service.tick(NOW.replace(day=28))
    orders = paper.load_orders(env.root)
    sells = [o for o in orders if o["side"] == "sell"]
    assert len(sells) == 1 and sells[0]["symbol"] == "000001.SZ"
    # 满仓换仓：卖出回款次日才到账，当日不预支买入。
    assert len(orders) == 4

    # 卖出次日开盘成交回款后，再按最新排名买入新进票。
    assert paper.settle_day(env.root, "2026-10-29")["filled"] == 1
    monkeypatch.setattr(paper, "cn_today", lambda: DAY.replace(day=29))
    monkeypatch.setattr(paper, "cn_now", lambda: NOW.replace(day=29))
    env.service.screener.latest_date = lambda: DAY.replace(day=29)
    env.service.tick(NOW.replace(day=29))
    buys = [o for o in paper.load_orders(env.root) if o["side"] == "buy"]
    assert {o["symbol"] for o in buys} == set(symbols)


def test_api_and_lifecycle(env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.custom.rank_execution import routes

    monkeypatch.setattr(routes, "ScreenerService", lambda _repo: SimpleNamespace())
    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=env.root))
    app.state.backtest_engine = SimpleNamespace()
    app.state.quote_service = SimpleNamespace()
    app.include_router(routes.build_router())
    with TestClient(app) as client:
        assert client.get("/api/custom/rank-execution/state").json() == {"binding": None}
        source = {"preset": "去噪", "top_k": 5}
        preview = client.post("/api/custom/rank-execution/preview", json=source).json()
        assert preview["snapshot"]["top_k"] == 5
        response = client.put(
            "/api/custom/rank-execution/binding",
            json={"source": source, "revision": preview["revision"]},
        )
        assert response.status_code == 200
        assert response.json()["binding"]["snapshot"]["preset"] == "去噪"
        assert client.get("/api/custom/rank-execution/state?account=../bad").status_code == 409
        assert (
            client.post("/api/custom/rank-execution/enabled", json={"enabled": False}).json()[
                "binding"
            ]["enabled"]
            is False
        )


def _write_nav(root, rows):
    p = root / "paper" / "accounts" / "default" / "nav" / "daily.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )


def test_drawdown_breaker_blocks_buys(env):
    """回撤熔断触发时暂停新增买入，但账户状态仍正常运行。"""
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4)])
    bind(env, top_k=3)
    _write_nav(env.root, [
        {"date": "2026-10-20", "nav": 100000.0},
        {"date": "2026-10-21", "nav": 85000.0},  # 回撤 15% > 10% 阈值
    ])
    env.service.tick(NOW)
    assert paper.load_orders(env.root) == []
    state = env.service.get("default")
    assert state["status"] == "running"
    assert any(e["reason"] == "drawdown_breaker" for e in state["events"])


def test_stop_loss_forces_sell(env, monkeypatch):
    """持仓跌破固定止损线时，即使仍在目标组合内也强制卖出（风险优先）。"""
    symbols = ["000001.SZ", "000002.SZ", "000003.SZ"]
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4)])
    bind(env, top_k=3)
    env.service.tick(NOW)
    assert len([o for o in paper.load_orders(env.root) if o["side"] == "buy"]) == 3

    # 次日开盘成交建仓。
    _seed_daily(env, symbols, [27])
    assert paper.settle_day(env.root, "2026-10-27")["filled"] == 3

    # 第三日排名不变但价格暴跌 → 触发固定止损，每日只卖 1 只（得分最低者）。
    monkeypatch.setattr(paper, "cn_today", lambda: DAY.replace(day=28))
    monkeypatch.setattr(paper, "cn_now", lambda: NOW.replace(day=28))
    env.service.screener.latest_date = lambda: DAY.replace(day=28)
    set_cross(env, [("000001.SZ", 6), ("000002.SZ", 5), ("000003.SZ", 4)])
    env.service._raw_close_map = lambda _day: {s: 5.0 for s in symbols}
    env.service.tick(NOW.replace(day=28))

    sells = [o for o in paper.load_orders(env.root) if o["side"] == "sell"]
    assert len(sells) == 1
    assert sells[0]["symbol"] == "000003.SZ"
    assert "risk_stop" in str(sells[0].get("source", ""))
    assert not any(o["side"] == "buy" and o["status"] == "pending" for o in paper.load_orders(env.root))
