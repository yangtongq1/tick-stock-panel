#!/usr/bin/env bash
# 上传数据快照到腾讯云服务器 (nginx 静态分发), 供其他设备 clone 后自动下载。
#
# 主源 = 服务器 http://111.231.6.13/tsp-snapshot/ (国内直连快)。
# 兜底 = GitHub Release (海外设备 / 服务器不可用时, 由 upload-data-snapshot-github.sh 维护)。
#
# 依赖: 本机 SSH 免密到 root@111.231.6.13 (wiki_deploy 密钥)。
# 用法:  bash scripts/upload-data-snapshot.sh [快照路径]
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
FILE="${1:-$ROOT/data-snapshot.tar.gz}"
HOST="${TSP_DEPLOY_HOST:-root@111.231.6.13}"
KEY="${TSP_DEPLOY_KEY:-$HOME/.ssh/wiki_deploy}"
DIR="/usr/share/nginx/html/tsp-snapshot"
NAME="data-snapshot.tar.gz"
PART_SIZE=64m

[ -f "$FILE" ] || { echo "快照不存在: $FILE (先跑 scripts/pack-data-snapshot.sh)"; exit 1; }
[ -f "$KEY" ] || { echo "SSH 密钥不存在: $KEY"; exit 1; }

TMP=$(mktemp -d)
# 清理失败不改变退出码 (沙箱 safe-delete 可能拦截 rm -rf, 属无害收尾)
trap 'rm -rf "$TMP" 2>/dev/null || true' EXIT

echo "分片 ($PART_SIZE/片) ..."
split -b "$PART_SIZE" -d -a 2 "$FILE" "$TMP/part."

echo "清理服务器旧分片 ..."
ssh -i "$KEY" "$HOST" "rm -f $DIR/$NAME.part* && mkdir -p $DIR"

for p in "$TMP"/part.*; do
  idx="${p##*.}"
  name="$NAME.part$idx"
  echo "上传 $name ($(du -h "$p" | cut -f1)) ..."
  scp -i "$KEY" "$p" "$HOST:$DIR/$name"
done

echo ""
echo "完成 → http://111.231.6.13/tsp-snapshot/$NAME.part00 (+part01..)"
echo "验证:  curl -sI http://111.231.6.13/tsp-snapshot/$NAME.part00"
