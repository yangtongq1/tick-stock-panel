"""HTTP surface for quant-system execution feedback and panel3d read-only views."""

from __future__ import annotations

import hmac
import os
import re
import threading
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, model_validator

from app.strategy import paper

from .store import QuantBridgeStore

router = APIRouter(prefix="/api/custom/quant-bridge", tags=["quant-bridge"])

_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CODE_RE = re.compile(r"^\d{6}$")
_stores: dict[Path, QuantBridgeStore] = {}
_stores_lock = threading.Lock()


def bridge_token() -> str:
    return os.environ.get("BRIDGE_TOKEN", "") or os.environ.get("QUANT_BRIDGE_TOKEN", "")


def require_token(x_bridge_token: Annotated[str | None, Header()] = None) -> None:
    expected = bridge_token()
    if not expected or not x_bridge_token or not hmac.compare_digest(expected, x_bridge_token):
        raise HTTPException(status_code=401, detail="invalid bridge token")


def get_store(request: Request) -> QuantBridgeStore:
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="数据仓库尚未就绪")
    data_dir = Path(repo.store.data_dir)
    with _stores_lock:
        store = _stores.get(data_dir)
        if store is None:
            store = QuantBridgeStore(data_dir)
            _stores[data_dir] = store
        return store


class OrderIn(BaseModel):
    code: str
    side: str
    price: float
    volume: int
    status: str = "SUBMITTED"


class PositionIn(BaseModel):
    code: str
    name: str = ""
    volume: int
    avg_cost: float


class NavPoint(BaseModel):
    date: str
    nav: float
    cash: float = 0.0
    mv: float = 0.0


class RiskEventIn(BaseModel):
    time: str
    type: str
    code: str = ""
    detail: str = ""


class ExecutionIn(BaseModel):
    run_id: str
    account: str = "fit_77af559a"
    execution_day: str
    rebalance_date: str | None = None
    target_positions: dict[str, int] = Field(default_factory=dict)
    orders: list[OrderIn] = Field(default_factory=list)
    positions: list[PositionIn] = Field(default_factory=list)
    account_snapshot: dict[str, float] = Field(default_factory=dict)
    nav: list[NavPoint] = Field(default_factory=list)
    risk_events: list[RiskEventIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_values(self):
        if not _RUN_ID_RE.fullmatch(self.run_id):
            raise ValueError("run_id 仅允许字母数字、下划线和短横线")
        if not _ACCOUNT_RE.fullmatch(self.account):
            raise ValueError("account 非法")
        for item in self.orders:
            if not _CODE_RE.fullmatch(item.code) or item.side not in ("buy", "sell"):
                raise ValueError("订单 code 或 side 非法")
        for item in self.positions:
            if not _CODE_RE.fullmatch(item.code):
                raise ValueError("持仓 code 非法")
        return self


def validate_account(account: str) -> str:
    try:
        return paper.validate_account_id(account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/executions")
def put_execution(
    body: ExecutionIn,
    store: Annotated[QuantBridgeStore, Depends(get_store)],
    token_ok: Annotated[None, Depends(require_token)],
) -> dict:
    del token_ok
    _, duplicate = store.append(body.model_dump())
    return {"ok": True, "run_id": body.run_id, "duplicate": duplicate}


@router.get("/latest")
def latest(store: Annotated[QuantBridgeStore, Depends(get_store)], account: str = Query("fit_77af559a")) -> dict:
    account = validate_account(account)
    data = store.latest(account)
    return {"exists": data is not None, "account": account, "data": data}


@router.get("/nav")
def nav(store: Annotated[QuantBridgeStore, Depends(get_store)], account: str = Query("fit_77af559a")) -> dict:
    account = validate_account(account)
    data = store.latest(account)
    return {"account": account, "nav": (data or {}).get("nav", [])}


@router.get("/runs")
def runs(
    store: Annotated[QuantBridgeStore, Depends(get_store)],
    account: str = Query("fit_77af559a"),
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    account = validate_account(account)
    return {"account": account, "runs": store.runs(account, limit)}

