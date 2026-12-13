#!/usr/bin/env bash
# tick-stock-panel 一键部署脚本 (Linux / macOS / Git Bash)
# 目标: git clone 后只需这一条命令 → 浏览器打开 http://localhost:3018 即是完整系统
# 零前置依赖: uv 缺失自动装, Python 3.12 由 uv 托管下载 (系统无需装过 Python);
# 前端构建产物 (frontend/dist) 随仓库分发 → 无需 Node; 行情数据经 GitHub Release 快照自动下载。
#
# 用法:  ./quick-start.sh           首次/日常启动 (幂等)
#        ./quick-start.sh rebuild   重建前端 (需要 Node 20+; 仅改前端代码时用)
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"
REBUILD="${1:-}"

echo "== 1/6 uv + Python =="
# uv sync --python 3.12 自动下载托管解释器 → 系统 Python 版本无所谓
if ! command -v uv >/dev/null; then
  echo "安装 uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  command -v uv >/dev/null || { echo "uv 安装失败, 请重开终端再跑一次"; exit 1; }
fi
echo "uv 就绪: $(uv --version)"

echo "== 2/6 配置 =="
[ -f .env ] || cp .env.example .env

echo "== 3/6 后端依赖 =="
(cd backend && uv sync --python 3.12)

PY=backend/.venv/bin/python
[ -x "$PY" ] || PY=backend/.venv/Scripts/python.exe   # Git Bash on Windows

echo "== 4/6 前端 =="
if [ "$REBUILD" = "rebuild" ] || [ ! -f frontend/dist/index.html ]; then
  command -v node >/dev/null || { echo "重建前端需要 Node 20+; 不传 rebuild 参数可直接用仓库自带构建产物"; exit 1; }
  if ! command -v pnpm >/dev/null; then
    echo "安装 pnpm (官方独立安装器, 不依赖 npm)..."
    curl -fsSL https://get.pnpm.io/install.sh | sh - \
      && export PATH="$HOME/.local/share/pnpm:$PATH" \
      && command -v pnpm >/dev/null || npm i -g pnpm
  fi
  (cd frontend && pnpm install --silent && pnpm build)
else
  echo "使用仓库自带构建产物, 跳过 (重建: ./quick-start.sh rebuild, 需 Node)"
fi

# 数据快照: data 为空时自动下载核心行情 (分片), 实现 clone 即得。
# 主源=腾讯云服务器(国内直连快), 兜底=GitHub Release(海外/服务器不可用时)。
echo "== 数据快照 =="
SNAP="data-snapshot.tar.gz"
BASE="http://111.231.6.13/tsp-snapshot"
BASE_FALLBACK="https://github.com/yangtongq1/tick-stock-panel/releases/download/data-snapshot"
# 完整性判断: 不仅看目录非空, 还校验日K分区数是否充足。
# 快照全量约 260+ 交易日; 残留旧数据(如 244 天)会被误判为"已有"而跳过下载,
# 导致长期缺十几个工作日。故低于阈值一律重新下载合并补齐。
KLINE_DAYS=$(ls -d data/kline_daily/date=* 2>/dev/null | wc -l | tr -d ' ')
MIN_KLINE_DAYS=250
if [ -d data/kline_daily ] && [ "${KLINE_DAYS:-0}" -ge "$MIN_KLINE_DAYS" ]; then
  echo "行情数据完整 (${KLINE_DAYS} 天), 跳过下载"
elif command -v curl >/dev/null; then
  echo "下载核心行情快照 (优先服务器, 失败走 GitHub Release)"
  echo "  (~250MB, 首次约 2-15 分钟, 视网络)"
  # 依次下载 part00, part01, ... 直到遇到不存在的分片(404)为止; 输出已下载片数
  fetch_parts() { # $1=base url
    local base="$1" i=0 part
    while true; do
      part=$(printf "part%02d" "$i")
      if curl -L --fail --retry 2 -o "$SNAP.$part" "$base/$SNAP.$part"; then
        i=$((i+1))
      else
        rm -f "$SNAP.$part"
        break
      fi
    done
    echo "$i"
  }
  NP=$(fetch_parts "$BASE")
  [ "$NP" -eq 0 ] && NP=$(fetch_parts "$BASE_FALLBACK")
  if [ "$NP" -gt 0 ]; then
    cat "$SNAP".part* > "$SNAP" && rm -f "$SNAP".part*
    tar xzf "$SNAP" -C data && rm -f "$SNAP"
    echo "数据快照解压完成 (${NP} 片)"
  else
    echo "警告: 数据快照下载失败, 后端将启动但行情需自行拉取 (见 QUICKSTART)"
  fi
else
  echo "警告: 缺少 curl, 无法下载数据快照 (见 QUICKSTART)"
fi

echo "== 5/6 启动服务 =="
mkdir -p data/logs

# 存活探测: 任何 HTTP 响应 (含 4xx/5xx) 都算活着——不能因上游数据源抖动误判
alive() { curl -s --max-time 2 -o /dev/null -w "%{http_code}" "$1" 2>/dev/null | grep -q .; }

# 后端 3018 先起 (不依赖 3021: 拉取失败自动退避重试 30s→5min, 见 ext_pull)
if alive http://127.0.0.1:3018/api/capabilities; then
  echo "[tsp] 后端 3018 已在运行"
else
  echo "[tsp] 启动后端 3018 ..."
  (cd backend && nohup "$ROOT/$PY" -m uvicorn app.main:app --env-file ../.env \
     --host 0.0.0.0 --port 3018 >> "$ROOT/data/logs/backend.log" 2>&1 &)
fi

# 免费数据源 aksource 3021 (板块/财务/除权/实时/分钟; 复用 backend venv)
if alive http://127.0.0.1:3021/; then
  echo "[tsp] 数据源 3021 已在运行"
else
  echo "[tsp] 启动免费数据源 3021 ..."
  (cd aksource && nohup "$ROOT/$PY" server.py >> "$ROOT/data/logs/aksource.log" 2>&1 &)
fi

echo "== 6/6 等待就绪 =="
printf "[tsp] 后端首次启动需数据预热 (~30-90s)"
ready=0
for i in $(seq 1 60); do
  if alive http://127.0.0.1:3018/api/capabilities; then ready=1; break; fi
  printf .
  sleep 2
done
echo ""
if [ "$ready" != "1" ]; then
  echo "警告: 后端 120s 未就绪"
  echo " 排查: data/logs/backend.log (启动日志)"
  echo " 重试: 再跑一次本脚本 (幂等)"
  exit 1
fi

# 自检: 扩展数据表 (涨停池/连板梯队/概念/行业/资金流)
EXT_COUNT=$(curl -s --max-time 5 http://127.0.0.1:3018/api/ext-data 2>/dev/null | grep -o '"id"' | wc -l | tr -d ' ')
[ -n "$EXT_COUNT" ] && [ "$EXT_COUNT" -gt 0 ] 2>/dev/null && echo "[tsp] 扩展数据表: $EXT_COUNT 张"

# 首次指标重建: enriched 派生数据 (涨幅榜/成交额榜/筛选/监控等依赖) 已随快照分发,
# 但若本机残留旧快照导致 enriched 天数不足, 同样触发盘后管道后台补缺口 + 重建 enriched。
# 异步触发立即返回, 不阻塞启动; 完成后榜单/筛选即有数据。
ENRICHED_DAYS=$(ls -d data/kline_daily_enriched/date=* 2>/dev/null | wc -l | tr -d ' ')
if [ "${ENRICHED_DAYS:-0}" -lt "$MIN_KLINE_DAYS" ]; then
  echo "[tsp] 指标数据(enriched)不足 (${ENRICHED_DAYS} 天), 自动触发盘后管道 (后台补数据+重建指标)..."
  curl -s --max-time 10 -X POST http://127.0.0.1:3018/api/pipeline/run -o /dev/null 2>/dev/null || true
  echo "[tsp]   已触发, 约 10-30 分钟完成, 进度见「数据 → 任务」; 完成前榜单/筛选可能为空"
fi

echo ""
echo "======================================"
echo " 系统已就绪 → http://localhost:3018"
echo " (页面+API 同一地址; 局域网用本机 IP:3018)"
echo ""
echo " 已自动包含:"
echo "   行情数据 (首启自动下载全量历史快照, 每日自动增量+断档补拉)"
echo "   连板梯队/涨停池/资金流 (启动自动播种, 失败自动退避重试)"
echo "   概念/行业板块 (东财聚合, 每日自动更新)"
echo "   模拟盘持仓 (随数据快照分发, 直接可看)"
echo ""
echo " 数据源 http://localhost:3021 (免费, 无需账号)"
echo " 日志: data/logs/ (backend / aksource)"
echo " 停止: ./stop.sh 或 pkill -f 'uvicorn app.main:app'"
echo "======================================"

# 打开浏览器 (有 GUI 时)
(command -v xdg-open >/dev/null && xdg-open http://localhost:3018 >/dev/null 2>&1) ||
(command -v open >/dev/null && open http://localhost:3018 >/dev/null 2>&1) || true
