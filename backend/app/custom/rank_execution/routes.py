"""通过既有路由注册与 lifespan 接入，不修改主应用或核心 API。"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.screener import ScreenerService
from app.strategy import paper_watch

from .service import RankExecutionService

logger = logging.getLogger(__name__)


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preset: str | None = Field(default=None, max_length=120)
    top_k: int | None = Field(default=None, ge=1, le=50)
    max_daily_trades: int | None = Field(default=None, ge=1, le=20)
    max_exposure_pct: float | None = Field(default=None, ge=0.1, le=1.0)
    label: str | None = Field(default=None, max_length=120)
    # 下单前风控门槛（可选，缺省用快照默认值）
    drawdown_threshold: float | None = Field(default=None, ge=0.05, le=0.30)
    max_single: float | None = Field(default=None, ge=0.05, le=0.50)
    max_sector: float | None = Field(default=None, ge=0.10, le=0.60)
    stop_loss_pct: float | None = Field(default=None, ge=0.02, le=0.30)
    take_profit_pct: float | None = Field(default=None, ge=0.05, le=0.50)
    trail_pct: float | None = Field(default=None, ge=0.02, le=0.30)
    max_position_ratio: float | None = Field(default=None, ge=0.05, le=1.0)


class BindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Source
    revision: str = Field(min_length=64, max_length=64)
    disable_legacy: bool = False


class EnabledRequest(BaseModel):
    enabled: bool


def build_router() -> APIRouter:
    service: RankExecutionService | None = None

    def sync_watch():
        return None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal service, sync_watch
        thread = None
        lease = None
        try:
            repo = getattr(app.state, "repo", None)
            if repo is None:
                raise ValueError("数据仓库未就绪")
            engine = getattr(app.state, "backtest_engine", None)
            if engine is None:
                from app.backtest.engine import BacktestEngine

                engine = BacktestEngine(repo)
                app.state.backtest_engine = engine
            data_dir = Path(repo.store.data_dir)
            root = data_dir / "user_data" / "extensions" / "rank_execution"
            root.mkdir(parents=True, exist_ok=True)
            lease = sqlite3.connect(root / "runner.sqlite", timeout=0)
            lease.execute("BEGIN EXCLUSIVE")
            service = RankExecutionService(
                data_dir, engine, ScreenerService(repo), getattr(app.state, "quote_service", None)
            )

            def refresh_watch():
                return paper_watch.sync_from_state(app.state, data_dir)

            sync_watch = refresh_watch
            active_service = service

            def run():
                while not active_service.stopping.is_set():
                    try:
                        active_service.tick()
                    except Exception:
                        logger.exception("rank execution worker failed")
                    active_service.stopping.wait(15)

            thread = threading.Thread(target=run, name="rank-execution", daemon=True)
            thread.start()
        except Exception:
            logger.exception("rank execution extension unavailable")
            service = None
        try:
            yield
        finally:
            if service:
                service.stopping.set()
            if thread:
                thread.join(timeout=3)
            if lease:
                lease.close()
            service = None

    router = APIRouter(
        prefix="/api/custom/rank-execution", tags=["custom-rank-execution"], lifespan=lifespan
    )

    def require_service() -> RankExecutionService:
        if service is None:
            raise HTTPException(503, "排名跟单扩展未就绪或已有其他执行进程，请检查后端日志")
        return service

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            message = (
                str(exc)
                if isinstance(exc, ValueError)
                else "扩展数据无法读取或保存，请检查数据目录和配置"
            )
            raise HTTPException(409, message) from exc

    @router.get("/bindings")
    def list_bindings():
        return {"bindings": call(require_service().list_bindings)}

    @router.get("/state")
    def get_state(account: str = "default"):
        return {"binding": call(require_service().get, account)}

    @router.post("/preview")
    def preview(body: Source, account: str = "default"):
        return call(require_service().preview, body.model_dump(exclude_none=True), account)

    @router.put("/binding")
    def bind(body: BindingRequest, account: str = "default"):
        binding = call(
            require_service().bind,
            account,
            body.source.model_dump(exclude_none=True),
            body.revision,
            disable_legacy=body.disable_legacy,
        )
        sync_watch()
        return {"binding": binding}

    @router.post("/enabled")
    def set_enabled(body: EnabledRequest, account: str = "default"):
        return {"binding": call(require_service().set_enabled, account, body.enabled)}

    return router
