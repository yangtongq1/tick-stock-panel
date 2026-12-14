# 每日数据结算 — 执行记录

## 2026-12-14 18:00 运行

结果：日K/enriched 均完整（264 分区，最新 2026-12-14）；git 提交+推送成功；财务同步仍在后台进行。

关键点：
- ① 服务在线：后端 3018、数据源 3021 均正常。
- ② 日K：数据本就完整。fix-data 把 19 个「缺失工作日」误判为缺口（实为元旦/春节等节假日，脚本只排除周末不排除节假日），触发了一次 14 个月全量重拉。该重拉较吃内存，导致后端在 18:30 左右重启（被 TSP-backend-keeper 5 分钟自愈拉起），修复任务中断。
- ③ enriched：被中断的修复任务把 enriched 从 264 降到 221 分区。用 `POST /api/kline/rebuild_enriched`（只基于已有日K+除权因子全量重算，不重新拉数据）恢复至 264 分区 / 145 万行。该接口比 repair_daily 轻得多，是修复 enriched 缺口的首选。
- ④ git：commit 2 文件（jobs_snapshot.json + fix-data.ps1），push OK（ghfast）。注意 data/ 行情数据按 2026-12-10 策略已 gitignore，不入库；git 同步只含代码/配置/jobs_snapshot 元数据。
- ⑤ 财务：income/balance_sheet/cash_flow 已补满（5286 只）；metrics 5194/5260（剩 66 只疑似退市/无数据）；shares 表恒为 0（TickFlow SDK 不支持，sync_shares 直接跳过）；净利同比无缺失。全表同步由 FinancialScheduler 后台持续跑，20:00 还有 TSP-fix-financial 计划任务兜底。

经验：
- 每日结算用后台任务跑时，PowerShell 后台命令默认 2 分钟超时会被杀，长任务需显式传 timeout（或用前台+显式 timeout 轮询）。
- fix-data 的节假日误判是已知行为，避免对「缺失工作日」数字过度反应。
