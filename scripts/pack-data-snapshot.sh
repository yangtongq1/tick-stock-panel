#!/usr/bin/env bash
# 打包核心行情数据快照 → data-snapshot.tar.gz (供 GitHub Release 分发, clone 即得)
#
# 用途: 本机数据更新后, 重新打包并上传到 GitHub Release 的 `data-snapshot` tag,
#       其他设备 git clone 后由 quick-start.sh 自动下载解压, 无需手动拉数据。
#
# 打包范围 (核心 + 不可从免费源重拉 + 关键配置):
#   kline_minute       分钟线历史 (上游 aksource 只保留最近 ~320 根, 历史不可重拉)
#   kline_daily        日K
#   kline_index_daily  指数日K
#   financials         财务
#   ext_data           扩展数据 (龙虎榜/股东户数/人气榜历史等)
#   instruments*       标的维表 (含流通股本)
#   adj_factor         复权因子
#   depth5             五档快照
#   data_sources/user_data/strategies/paper/job_store  配置与模拟盘
# 排除 (可派生/运行时/无意义):
#   logs(513MB) / kline_*_enriched / backtest_* / ai_cache / screener_results 等
#
# 用法:  bash scripts/pack-data-snapshot.sh [输出路径]
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
OUT="${1:-$ROOT/data-snapshot.tar.gz}"

INCLUDE=(
  kline_minute kline_daily kline_index_daily
  financials ext_data
  instruments instruments_etf instruments_index
  adj_factor depth5
  data_sources job_store user_data strategies paper
  financial_target_symbols.json
)

# 逐个校验存在性, 缺失则跳过 (空目录/未拉取的数据不阻断打包)
declare -a PACK=()
for p in "${INCLUDE[@]}"; do
  [ -e "data/$p" ] && PACK+=("$p")
done

echo "== 打包核心数据快照 =="
echo "包含 ${#PACK[@]} 项: ${PACK[*]}"
tar czf "$OUT" -C data "${PACK[@]}"
echo "完成: $OUT ($(du -h "$OUT" | cut -f1))"
echo ""
echo "下一步: 上传到 GitHub Release:"
echo "  (用 gh CLI 或 scripts/upload-data-snapshot.sh)"
