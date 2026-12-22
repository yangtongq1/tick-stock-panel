"""Quant bridge store and HTTP contract tests."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.custom.quant_bridge.routes import router
from app.custom.quant_bridge.store import QuantBridgeStore


def make_client(tmp_path):
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def payload(run_id="RP-20261222-083001"):
    return {
        "run_id": run_id,
        "account": "fit_77af559a",
        "execution_day": "2026-12-22",
        "rebalance_date": "2026-12-19",
        "target_positions": {"600519": 200},
        "orders": [{"code": "600519", "side": "buy", "price": 12.34, "volume": 200, "status": "SUBMITTED"}],
        "positions": [{"code": "600519", "name": "贵州茅台", "volume": 200, "avg_cost": 12.1}],
        "account_snapshot": {"cash": 100000, "total_asset": 1100000},
        "nav": [{"date": "2026-12-19", "nav": 1000000, "cash": 1000000, "mv": 0}],
        "risk_events": [{"time": "2026-12-22T09:30:00+08:00", "type": "position_limit", "code": "600519", "detail": "x"}],
    }


@pytest.mark.asyncio
async def test_store_appends_once_and_keeps_latest(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret")
    async with make_client(tmp_path) as client:
        headers = {"X-Bridge-Token": "secret"}
        first = await client.post("/api/custom/quant-bridge/executions", json=payload(), headers=headers)
        assert first.status_code == 200
        assert first.json()["duplicate"] is False

        second = await client.post("/api/custom/quant-bridge/executions", json=payload(), headers=headers)
        assert second.status_code == 200
        assert second.json()["duplicate"] is True

        latest = await client.get("/api/custom/quant-bridge/latest?account=fit_77af559a")
        assert latest.status_code == 200
        assert latest.json()["exists"] is True
        assert latest.json()["data"]["orders"][0]["code"] == "600519"
        assert len(latest.json()["data"]["nav"]) == 1


@pytest.mark.asyncio
async def test_requires_token_and_rejects_invalid_order(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret")
    async with make_client(tmp_path) as client:
        denied = await client.post("/api/custom/quant-bridge/executions", json=payload())
        assert denied.status_code == 401

        bad = dict(payload())
        bad["orders"] = [{"code": "bad", "side": "buy", "price": 1, "volume": 100}]
        resp = await client.post(
            "/api/custom/quant-bridge/executions",
            json=bad,
            headers={"X-Bridge-Token": "secret"},
        )
        assert resp.status_code == 422


def test_store_survives_corrupt_history_line(tmp_path):
    store = QuantBridgeStore(tmp_path)
    store.append(payload())
    path = store._runs_path("fit_77af559a")
    path.write_text("{broken\n", encoding="utf-8")
    assert store.runs("fit_77af559a", 10) == []
    assert store.latest("fit_77af559a") is not None

