# Alpha101 每日灰度体检 — 执行记录

## 执行要点（供后续运行参考）

- 后端常驻于 3018 端口（预存在的 uvicorn 后台进程 VIRdKS，已长期运行），通常**无需重启**。本任务首次运行时误起重复实例，因端口占用（winerror 10048）自动退出，无副作用。
- 首次 rank 请求 400s 超时的根因：后端并发执行「能力探测」（约 304s）+ 财务同步，占满资源。**探测完成后再请求，263s 即可返回**（HTTP 200，46KB）。
- 接口：`GET /api/factor-rank/alpha101/rank?days=250&quantile=0.2`，返回字段：days / as_of / quantile / factors[]（含 label、ic_pos、ls_win_rate、ls_cum_return、direction）。
- 结果按 ls_cum_return 降序、None 排最后，无需自行重排。有效因子 = ls_cum_return 非空。
- 快照落地：`data/alpha101_rank/<YYYY-MM-DD>.json`。

## 历史运行结果

### 2026-12-14（as_of 2026-12-14, days=264, quantile=0.2）
- 总因子 101，有效 84，累计收益为正 72。
- TOP1：α101_001（cum +289.76%，win 59.04%，ic_pos 50.19%，dir -1）。
- BOTTOM1：α101_096（cum -43.01%，win 44.44%，ic_pos 53.91%，dir 1）。

### 2026-12-15（as_of 2026-12-15, days=265, quantile=0.2）
- 总因子 101，有效 83，累计收益为正 71。
- TOP1：α101_001（cum +274.07%，win 59.04%，ic_pos 50.00%，dir -1）。
- BOTTOM1：α101_096（cum -35.34%，win 43.95%，ic_pos 52.92%，dir 1）。

### 2026-12-16（as_of 2026-12-16, days=266, quantile=0.2）
- 总因子 101，有效 83，累计收益为正 70。
- TOP1：α101_001（cum +273.28%，win 58.73%，ic_pos 50.19%，dir -1）。
- BOTTOM1：α101_096（cum -35.53%，win 43.78%，ic_pos 52.71%，dir 1）。
- 本次 17:00 触发时后端已缓存当日结果（rank 请求 0.02s 返回 200，46KB），无需等待财务同步窗口。
- 19:00 二次触发：结果与 17:00 完全一致（后端缓存命中，0.02s 返回 46KB），快照文件已覆盖为同日最新。

## 关键教训（2026-12-15 新增）
- 每日 16:21 触发的全量财务同步（income 33 万条→balance_sheet→cash_flow）会占满 DuckDB 写锁与磁盘 IO，把 load_panel 从 ~1s 拖到 ~63s，并让首次 12-15 数据的 rank 重算 >20 分钟超时。
- **并发多个 rank 请求 + 财务同步会触发 polars 并发死锁（0 CPU 永久挂起，/docs 都超时）**，即 watchdog.py 记载的事故形态。此时唯一解：`Stop-Process -Id <pid> -Force` 杀后端 + 按 start_backend_once.bat 命令重启（`./.venv/Scripts/python.exe -m uvicorn app.main:app --env-file ../.env --host 0.0.0.0 --port 3018`），重启后 rank 单发 262s 即返回。
- 结论：本任务若撞上 17:00 的财务同步窗口，应先**等同步结束（log 出现 sync_cash_flow done）再单发一次 rank**；切勿并发多次请求。
