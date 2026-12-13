"""Alpha101 IC 端点测试 (P2)。

覆盖:
  - 空面板降级返回 {days:0, factors:[]}
  - 合成面板计算单因子/多因子 IC, 返回完整统计字段结构
  - factor_ids 兼容 name 形式 (alpha101_NNN)
"""
from __future__ import annotations

import numpy as np
import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.factor_rank import router


def _panel(n_symbols: int = 12, n_days: int = 120) -> pl.DataFrame:
    rng = np.random.default_rng(7)
    rows = []
    for s in range(n_symbols):
        sym = f"S{s:02d}"
        close = 100.0
        for d in range(n_days):
            close = max(1.0, close * (1 + rng.normal(0, 0.01)))
            opn = close * (1 + rng.normal(0, 0.004))
            high = max(opn, close) * 1.004
            low = min(opn, close) * 0.996
            vol = float(rng.integers(100_000, 2_000_000))
            amount = close * vol * 100.0
            rows.append(dict(
                symbol=sym, date=d, open=opn, high=high, low=low, close=close,
                volume=vol, amount=amount, turnover_rate=3.0,
            ))
    return pl.DataFrame(rows).sort(["symbol", "date"])


def _client(monkeypatch, panel: pl.DataFrame) -> TestClient:
    class FakeEngine:
        def load_panel(self, symbols, start, end, *, columns=None, asset_type="stock", **_kw):
            return panel

    monkeypatch.setattr("app.api.factor_rank._get_engine", lambda _req: FakeEngine())
    monkeypatch.setattr("app.backtest.engine.history_load_start", lambda *a, **_kw: 0)

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_alpha101_ic_empty_panel(monkeypatch):
    client = _client(monkeypatch, pl.DataFrame())
    resp = client.get("/api/factor-rank/alpha101/ic?factor_ids=1&days=60")
    assert resp.status_code == 200
    body = resp.json()
    assert body["days"] == 0
    assert body["factors"] == []


def test_alpha101_ic_computes_named_factors(monkeypatch):
    client = _client(monkeypatch, _panel())
    resp = client.get("/api/factor-rank/alpha101/ic?factor_ids=alpha101_001,alpha101_101&days=60")
    assert resp.status_code == 200
    body = resp.json()
    assert body["days"] > 0
    assert len(body["factors"]) == 2
    ids = {f["id"] for f in body["factors"]}
    assert ids == {1, 101}
    required = {"id", "name", "formula", "needs_industry", "ic_mean", "ic_std",
                "ic_ir", "ic_pos", "obs", "t_stat", "p_value", "p_holm", "p_bh", "significant"}
    for f in body["factors"]:
        assert required <= set(f.keys())
        assert f["name"] == f"alpha101_{f['id']:03d}"
        # 因子 101 无滚动窗口, 120 天面板应能产出有效 obs (≥20) 与统计值
        if f["id"] == 101:
            assert f["obs"] >= 20
            assert f["ic_mean"] is not None
            assert f["ic_ir"] is not None
