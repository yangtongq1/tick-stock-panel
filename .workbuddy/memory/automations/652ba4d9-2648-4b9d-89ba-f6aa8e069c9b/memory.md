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
