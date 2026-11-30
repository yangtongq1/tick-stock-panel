"""aksource /boards 端点质量门禁。

背景 (2026-11-30): 东财对云服务器 IP 风控时板块拉取部分拉空不报错
(实测 562 板块只 317 ok ≈ 38%), 残缺数据经 TSP snapshot 表 merge 语义
(concat + unique keep=last) 污染完整版本。门禁约定:

  - _refresh_boards / _refresh_boards_sina 返回 (rows, ok, total)
  - 端点判定 ok/total < 90% → 返回 {"data": [], "error": ...} 且不写缓存
    (TSP 侧 fetch_and_ingest 对空行抛 ValueError, 残缺数据不会落表)
  - 新浪降级源目录天然比东财小, 成功率按自身目录口径计算

aksource 不是包 (无 __init__.py), 用 importlib 按文件路径加载;
server.py 导入即注册全部路由 (FastAPI 装饰器), 无副作用风险。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_AKSERVER = (
    Path(__file__).resolve().parents[2] / "aksource" / "server.py"
)

_spec = importlib.util.spec_from_file_location("aksource_server_gate", _AKSERVER)
ak = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ak)


def _reset_cache() -> None:
    with ak._BOARDS_LOCK:
        ak._BOARDS_CACHE.clear()


def _fake_refresh(rows, ok, total):
    return lambda kind: (rows, ok, total)


# ------------------------------------------------------------- 门禁拦截

def test_boards_gate_blocks_incomplete_refresh(monkeypatch):
    """成功率 < 90% → 空 data + error, 且不写缓存。"""
    _reset_cache()
    rows = [{"股票代码": "600519", "股票简称": "贵州茅台", "board_list": "白酒"}]
    monkeypatch.setattr(ak, "_refresh_boards", _fake_refresh(rows, 317, 562))

    out = ak.boards(kind="concept")

    assert out["data"] == []
    assert "error" in out and "317/562" in out["error"]
    with ak._BOARDS_LOCK:
        assert "concept" not in ak._BOARDS_CACHE, "被门禁拦截的数据不应写入缓存"


def test_boards_gate_passes_at_threshold(monkeypatch):
    """成功率恰在阈值 (90%) → 正常返回并写缓存。"""
    _reset_cache()
    rows = [{"股票代码": "600519", "股票简称": "贵州茅台", "board_list": "白酒"}]
    # 90.0% 恰好达标: 9/10 = 0.9, 判定条件是 ok < total * 0.9 (不含等于)
    monkeypatch.setattr(ak, "_refresh_boards", _fake_refresh(rows, 9, 10))

    out = ak.boards(kind="concept")

    assert out["data"] == rows
    assert "error" not in out
    with ak._BOARDS_LOCK:
        assert ak._BOARDS_CACHE["concept"]["rows"] == rows


def test_boards_gate_blocks_sina_fallback_too(monkeypatch):
    """东财源抛异常 + 新浪降级源成功率也不达标 → 拦截且不写缓存。"""
    _reset_cache()

    def _em_boom(kind):
        raise RuntimeError("东财接口不可达")

    monkeypatch.setattr(ak, "_refresh_boards", _em_boom)
    rows = [{"股票代码": "600519", "股票简称": "贵州茅台", "board_list": "白酒"}]
    monkeypatch.setattr(ak, "_refresh_boards_sina", _fake_refresh(rows, 20, 49))

    out = ak.boards(kind="industry")

    assert out["data"] == []
    assert "20/49" in out["error"]
    with ak._BOARDS_LOCK:
        assert "industry" not in ak._BOARDS_CACHE


def test_boards_both_sources_fail_returns_error(monkeypatch):
    """双源全挂 → 空 data + 聚合 error 信息 (而非裸抛 500)。"""
    _reset_cache()

    def _boom(kind):
        raise RuntimeError("不可达")

    monkeypatch.setattr(ak, "_refresh_boards", _boom)
    monkeypatch.setattr(ak, "_refresh_boards_sina", _boom)

    out = ak.boards(kind="concept")

    assert out["data"] == []
    assert "error" in out and "东财源" in out["error"] and "新浪降级源" in out["error"]
    with ak._BOARDS_LOCK:
        assert "concept" not in ak._BOARDS_CACHE


def test_boards_gate_error_response_yields_empty_rows_on_tsp_side():
    """TSP 侧视角: 门禁 error 响应经 response_path=data 提取 → 空行列表
    (fetch_and_ingest 随即抛 ValueError「提取到的行数为 0」, 不写表)。"""
    from app.services.ext_pull import _extract_rows

    gate_resp = {"data": [], "error": "板块拉取不完整 (317/562 板块有成分), 拒绝返回残缺数据"}
    assert _extract_rows(gate_resp, "data") == []


def test_boards_invalid_kind_short_circuits(monkeypatch):
    """非法 kind 直接拒绝, 不触发任何上游拉取。"""
    calls: list[str] = []

    def _spied(kind):
        calls.append(kind)
        return ([], 0, 0)

    monkeypatch.setattr(ak, "_refresh_boards", _spied)
    out = ak.boards(kind="hot")
    assert out["data"] == [] and "error" in out
    assert calls == [], "非法 kind 不应触发上游拉取"
