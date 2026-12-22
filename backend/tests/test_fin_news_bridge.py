"""Fin-news bridge store and HTTP contract tests."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.custom.fin_news_bridge.routes import router


def make_client(tmp_path):
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def items():
    return [
        {
            "source": "jin10",
            "source_id": "1001",
            "type": "flash",
            "title": "利好",
            "content": "内容",
            "url": "https://example.com/1",
            "category": "finance",
            "sentiment": "positive",
            "importance": 1,
            "related_stocks": ["600519"],
            "published_at": "2026-12-22T09:30:00+08:00",
        },
        {
            "source": "eastmoney",
            "source_id": "1002",
            "type": "flash",
            "title": "中性",
            "content": "内容",
            "url": "https://example.com/2",
            "category": "policy",
            "sentiment": "neutral",
            "importance": 0,
            "related_stocks": ["000001"],
            "published_at": "2026-12-22T10:00:00+08:00",
        },
    ]


@pytest.mark.asyncio
async def test_push_requires_token_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret")
    async with make_client(tmp_path) as client:
        url = "/api/custom/fin-news-bridge/news"
        assert (await client.post(url, json={"items": items()})).status_code == 401

        first = await client.post(url, json={"items": items()}, headers={"X-Bridge-Token": "secret"})
        assert first.status_code == 200
        assert first.json() == {"ok": True, "received": 2, "inserted": 2}

        second = await client.post(url, json={"items": items()}, headers={"X-Bridge-Token": "secret"})
        assert second.json()["inserted"] == 0


@pytest.mark.asyncio
async def test_query_and_symbol_sentiment(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret")
    async with make_client(tmp_path) as client:
        await client.post("/api/custom/fin-news-bridge/news", json={"items": items()}, headers={"X-Bridge-Token": "secret"})

        rows = (await client.get("/api/custom/fin-news-bridge/news?sentiment=positive")).json()
        assert rows["total"] == 1
        assert rows["rows"][0]["related_stocks"] == ["600519"]

        sent = (await client.get("/api/custom/fin-news-bridge/sentiment?symbol=600519")).json()
        assert sent["counts"]["positive"] == 1
        assert sent["counts"]["negative"] == 0
        assert len(sent["items"]) == 1


@pytest.mark.asyncio
async def test_rejects_unknown_sentiment(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret")
    async with make_client(tmp_path) as client:
        bad = [dict(items()[0], sentiment="bullish")]
        resp = await client.post(
            "/api/custom/fin-news-bridge/news",
            json={"items": bad},
            headers={"X-Bridge-Token": "secret"},
        )
        assert resp.status_code == 422

