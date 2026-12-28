#!/usr/bin/env bash
# 上传数据快照到 GitHub Release (兜底源), 供海外设备 / 腾讯云服务器不可用时下载。
# 主源 = 腾讯云服务器 nginx (scripts/upload-data-snapshot.sh); 本脚本维护 GitHub Release 兜底。
#
# 依赖: git 已存 GitHub 凭据 (能 push 即可, 无需单独 token 或 gh CLI)。
# 用法: bash scripts/upload-data-snapshot-github.sh [快照路径]
#   (快照默认取根目录 data-snapshot.tar.gz, 先跑 scripts/pack-data-snapshot.sh 生成)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
FILE="${1:-$ROOT/data-snapshot.tar.gz}"
REPO="yangtongq1/tick-stock-panel"
TAG="data-snapshot"
PART_SIZE=64m
NAME="data-snapshot.tar.gz"

[ -f "$FILE" ] || { echo "快照不存在: $FILE (先跑 scripts/pack-data-snapshot.sh)"; exit 1; }

# 取 GitHub token (复用 git push 凭据)
TOKEN=$(printf "protocol=https\nhost=github.com\n" | git credential fill 2>/dev/null | grep "^password=" | cut -d= -f2-)
[ -n "$TOKEN" ] || { echo "未找到 GitHub 凭据 (先 git push 一次以存储 token)"; exit 1; }

echo "== 分片 ($PART_SIZE/片) =="
TMP=$(mktemp -d)
split -b "$PART_SIZE" -d -a 2 "$FILE" "$TMP/part."

echo "== 定位 release ($TAG) =="
REL=$(curl -s -H "Authorization: token $TOKEN" "https://api.github.com/repos/$REPO/releases/tags/$TAG")
REL_ID=$(echo "$REL" | python -c "import sys,json; print(json.load(sys.stdin).get('id',''))" 2>/dev/null || true)
if [ -z "$REL_ID" ]; then
  echo "release $TAG 不存在, 请先手动创建 (网页: github.com/$REPO/releases/new, tag=$TAG)"
  exit 1
fi

echo "== 删除旧分片 =="
echo "$REL" | python -c "import sys,json; d=json.load(sys.stdin); [print(a['id']) for a in d.get('assets',[])]" 2>/dev/null | while read -r aid; do
  code=$(curl -s -o /dev/null -w "%{http_code}" -X DELETE -H "Authorization: token $TOKEN" "https://api.github.com/repos/$REPO/releases/assets/$aid")
  echo "  asset $aid -> HTTP $code"
done

echo "== 上传新分片 =="
for p in "$TMP"/part.*; do
  idx="${p##*.}"
  n="$NAME.part$idx"
  echo "  上传 $n ($(du -h "$p" | cut -f1)) ..."
  code=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
    -H "Authorization: token $TOKEN" \
    -H "Content-Type: application/octet-stream" \
    --data-binary @"$p" \
    "https://uploads.github.com/repos/$REPO/releases/$REL_ID/assets?name=$n")
  echo "    -> HTTP $code"
  [ "$code" = "201" ] || { echo "上传失败, 中止"; exit 1; }
done

echo "== 更新 release body =="
DATE=$(date +%F)
BODY="行情数据快照 ($DATE)。核心历史行情与配置, quick-start.sh 在 data 为空时自动下载解压。"
PAYLOAD=$(python -c "import json,sys; print(json.dumps({'body': sys.argv[1]}))" "$BODY")
curl -s -X PATCH -H "Authorization: token $TOKEN" -H "Content-Type: application/json" -d "$PAYLOAD" \
  "https://api.github.com/repos/$REPO/releases/$REL_ID" >/dev/null

echo ""
echo "完成 → https://github.com/$REPO/releases/download/$TAG/$NAME.part00 (+part01..)"
