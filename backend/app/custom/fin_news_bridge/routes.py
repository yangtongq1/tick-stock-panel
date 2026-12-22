"""HTTP surface for fin-news-terminal pushes and panel3d news reads."""

from __future__ import annotations

import hmac
import os
import threading
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, model_validator

from .store import FinNewsBridgeStore

router = APIRouter(prefix="/api/custom/fin-news-bridge", tags=["fin-news-bridge"])

_stores: dict[Path, FinNewsBridgeStore] = {}
_stores_lock = threading.Lock()


def bridge_token() -> str:
    return os.environ.get("BRIDGE_TOKEN", "") or os.environ.get("FIN_NEWS_BRIDGE_TOKEN", "")


def require_token(x_bridge_token: Annotated[str | None, Header()] = None) -> None:
    expected = bridge_token()
    if not expected or not x_bridge_token or not hmac.compare_digest(expected, x_bridge_token):
        raise HTTPException(status_code=401, detail="invalid bridge token")


def get_store(request: Request) -> FinNewsBridgeStore:
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="数据仓库尚未就绪")
    data_dir = Path(repo.store.data_dir)
    with _stores_lock:
        store = _stores.get(data_dir)
        if store is None:
            store = FinNewsBridgeStore(data_dir)
            _stores[data_dir] = store
        return store


class NewsItemIn(BaseModel):
    source: str = Field(min_length=1, max_length=32)
    source_id: str = Field(min_length=1, max_length=128)
    type: str = "flash"
    title: str = Field(default="", max_length=512)
    content: str = Field(default="", max_length=200_000)
    url: str = Field(default="", max_length=2048)
    category: str = Field(default="finance", max_length=32)
    sentiment: str = Field(default="neutral", max_length=16)
    importance: int = Field(default=0, ge=0, le=10)
    related_stocks: list[str] = Field(default_factory=list)
    published_at: str = Field(default="", max_length=64)


class NewsBatchIn(BaseModel):
    items: list[NewsItemIn] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_items(self):
        for item in self.items:
            if item.sentiment not in ("positive", "negative", "neutral"):
                raise ValueError("sentiment 仅允许 positive/negative/neutral")
        return self


@router.post("/news")
def put_news(
    body: NewsBatchIn,
    store: Annotated[FinNewsBridgeStore, Depends(get_store)],
    token_ok: Annotated[None, Depends(require_token)],
) -> dict:
    del token_ok
    inserted = store.upsert_many([item.model_dump() for item in body.items])
    return {"ok": True, "received": len(body.items), "inserted": inserted}


@router.get("/news")
def list_news(
    store: Annotated[FinNewsBridgeStore, Depends(get_store)],
    category: str | None = None,
    source: str | None = None,
    sentiment: str | None = None,
    q: str | None = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    rows, total = store.query(category=category, source=source, sentiment=sentiment, q=q, limit=limit, offset=offset)
    return {"rows": rows, "total": total, "limit": limit, "offset": offset}


@router.get("/sentiment")
def sentiment(
    store: Annotated[FinNewsBridgeStore, Depends(get_store)],
    symbol: str = Query(..., min_length=1),
    limit: int = Query(100, ge=1, le=200),
) -> dict:
    return store.sentiment(symbol, limit)

