# 一键部署（Windows / Linux / macOS）

> `git clone` 后**一条命令**，浏览器打开 <http://localhost:3018> 即是完整系统。
> **零前置依赖**（免 Python 安装、免 Docker、免数据库、免 API Key、无需 Node——前端构建产物随仓库分发）：
> Windows 双击 `tsp.bat`（或 `.\tsp.ps1 start`）即可，uv 与 Python 3.12 由脚本自动安装/下载。

## clone 即得完整行情 + 前端 + 扩展数据

**开箱即用三类内容**：
1. **核心历史行情快照**（约 264MB）：日K、分钟K、指数日K、财务四表、除权因子、instruments 维表、扩展数据（龙虎榜/股东户数/人气榜历史）、模拟盘——存于腾讯云服务器（`http://111.231.6.13/tsp-snapshot/`，国内直连），quick-start 脚本在 `data/` 为空时**自动下载解压**，clone 完成即拥有与作者机器一致的行情，无需手动拉取
2. **前端构建产物**（`frontend/dist`，约 7MB）：随 git 仓库分发，后端直接伺服，无需 Node/npm/pnpm 即可运行
3. **扩展数据 + 模拟盘**（在快照内）：涨停/炸板/跌停三池、个股/板块资金流、概念/行业板块、模拟盘账户持仓——首启即有数据可看，此后盘中/每日自动增量

之后各机器独立增量：盘后管道（工作日 15:35 自动，或手动触发）从免费源拉当日新
分区追加，与快照历史分区互不干扰（按日分区只追加不覆盖，多机各自增量无冲突）。

> 说明：2026-12-10 起行情核心数据**不再随 git 仓库分发**（避免仓库膨胀与云端
> sparse-checkout 冲突），改由腾讯云服务器 nginx 静态分发（国内直连快，GitHub Release 作海外兜底）；代码与前端 dist 仍随 git。
> 快照更新：作者机跑 `bash scripts/pack-data-snapshot.sh && bash scripts/upload-data-snapshot.sh`。

## 一键启动（推荐）

```bash
git clone https://github.com/yangtongq1/tick-stock-panel.git
cd tick-stock-panel
./quick-start.sh          # Windows PowerShell: .\quick-start.ps1
```

Windows 直接**双击 `tsp.bat`** 或运行 `.\tsp.ps1 start` 即可（等价于 `.\quick-start.ps1`，同样支持 `-Rebuild` 参数）。

脚本幂等，自动完成七步（已装/已建自动跳过，日常启动秒过）：

1. 安装 uv（winget 缺失时自动回退官方独立安装器），并由 uv 自动下载**托管 Python 3.12**——系统无需装过 Python
2. 创建 `.env`
3. 后端依赖 `uv sync`（按 `backend/uv.lock` 锁定版本精确复现）
4. 前端：使用仓库自带的 `frontend/dist` 构建产物（跳过，无需 Node）
5. 数据快照：`data/` 为空时自动从腾讯云服务器下载解压核心行情（~264MB，首次约 2-15 分钟，国内直连）
6. 启动两件套并等待就绪（就绪自检 + 扩展表数量检查 + 自动打开浏览器）：
   - **后端 3018**（直接伺服前端页面，页面+API 同一地址）
   - 免费数据源 aksource 3021（实时/分钟/板块/财务/涨停池）

后端启动时自动播种扩展表（涨停/炸板/跌停池、个股/板块资金流、概念、行业）并盘中定时拉取——连板梯队、概念行业在新机器上全自动同步。

**停止 / 清理（Windows）**：`tsp stop` 停止全部 TSP 服务（后端 3018 / 数据源 3021 / dev 前端 3011）；
`tsp clean` 进一步移除计划任务 `TSP-*` 并删除 `backend\.venv`（下次 `tsp start` 自动重建）。
按命令行特征匹配进程，不影响机器上其他 Python 程序；`data/` 行情数据永不触碰。
Linux/macOS：`./stop.sh`（按命令行特征 + 端口匹配，不影响机器上其他 Python 程序）。

启动顺序为**先起后端再起数据源**（两者均由脚本按序带起）：后端拉取失败会自动
30s 起指数退避重试（封顶 5min），数据源就绪后 1-2 分钟内自动补上——不会出现
「卡在数据源」的长等待。新机器首启时若无任何偏好配置，后端会自动把实时/分钟/
板块/财务等数据源路由到免费源 aksource 并启用实时行情，开箱即有数据。

**改了前端代码才需要重建**（此时才需要 Node 20+）：
`./quick-start.sh rebuild`（Windows: `.\quick-start.ps1 -Rebuild`）。
重建用的 pnpm 优先走官方独立安装器（get.pnpm.io），不依赖 npm——避免 npm 组件损坏的机器卡死。

## 手动分步（可选）

```bash
cp .env.example .env                       # 配置（免费模式无需填 Key）
cd backend && uv sync && cd ..             # 后端依赖
cd aksource && ../backend/.venv/bin/python server.py &  # 数据源 3021
cd backend && ./.venv/bin/python -m uvicorn app.main:app \
  --env-file ../.env --host 0.0.0.0 --port 3018       # 后端 (伺服自带的前端 dist)
```

## 常见问题（实测踩坑）

| 现象 | 原因与解决 |
|---|---|
| 首次打开强制 5 步向导 | 正常流程点完即可；卡住可 `curl -X POST http://127.0.0.1:3018/api/settings/onboarding/complete` 跳过 |
| 打开 3018 是 404 | `frontend/dist` 缺失（极少数情况）；带 Node 的机器跑 `.\quick-start.ps1 -Rebuild` 重建 |
| 后端 120s 未就绪 | 看 `data/logs/backend.log`（含完整启动日志；后端启动需数据预热 30-90s） |
| uv 装完找不到命令 | 装到 `~/.local/bin`，新终端或手动加 PATH |
| `npm i -g pnpm` 报 MODULE_NOT_FOUND | 该机 npm 组件损坏；用官方独立安装器：Windows `iwr https://get.pnpm.io/install.ps1 -UseBasicParsing \| iex`，Linux/macOS `curl -fsSL https://get.pnpm.io/install.sh \| sh -` |
| 实时行情/分钟K/财务/板块为空 | 确认免费数据源 aksource 在跑：`curl http://127.0.0.1:3021/boards?kind=concept`；没起就重跑 quick-start 脚本（见 `aksource/README.md`）。**无需任何 API Key** |
| 前端改动后页面不变 | 构建产物有版本缓存；`./quick-start.sh rebuild` 重建 |

## 免费数据源 aksource（板块/财务/实时/分钟，零 Key）

`data/data_sources/aksource.yaml` 已内置（随 git clone 附带），指向本机 `127.0.0.1:3021` 的免费聚合服务（新浪/腾讯/东财公开接口）。quick-start 脚本会自动带起。能力一览见 `aksource/README.md`。

## 数据落盘位置

全部在本仓库 `data/` 目录（Parquet 文件，零外部数据库）：

```
data/kline_daily/           全 A 股日K（约 29MB/年）
data/kline_daily_enriched/  68 列指标富集数据（约 51MB/年）
data/kline_index_daily/     指数日K（599 个指数）
data/instruments/           股票维表
data/data_sources/          自定义数据源配置（aksource.yaml，随仓库分发）
```

数据**由腾讯云服务器分发**（国内直连，GitHub Release 作海外兜底）：`data/` 为空时 quick-start 自动下载；日常增量由各机盘后管道自动拉取。
代码升级：`git pull` 后重跑 quick-start 脚本即可（幂等）；前端有更新时 dist 也随仓库到达，无需手动构建。
