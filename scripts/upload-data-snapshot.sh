#!/usr/bin/env bash
# 上传数据快照到 GitHub Release (tag=data-snapshot), 供其他设备 clone 后自动下载。
#
# 采用分片上传: 快照拆成 64MB 分片 part00..partNN 逐一上传, 规避大文件单次上传
# 走代理时的 S3 空闲超时; 单片失败自动重试 3 次。
#
# 依赖: 本机 git 已存 ghfast.top 的 GitHub 凭据 (token 由此提取)。
# 用法:  bash scripts/upload-data-snapshot.sh [快照路径]
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
FILE="${1:-$ROOT/data-snapshot.tar.gz}"
OWNER="yangtongq1"
REPO="tick-stock-panel"
TAG="data-snapshot"
NAME="data-snapshot.tar.gz"
PART_SIZE=64m

[ -f "$FILE" ] || { echo "快照不存在: $FILE (先跑 scripts/pack-data-snapshot.sh)"; exit 1; }

TOKEN=$(printf "protocol=https\nhost=ghfast.top\n\n" | git credential fill 2>/dev/null | grep '^password=' | cut -d= -f2-)
[ -z "$TOKEN" ] && { echo "未找到 ghfast.top 凭据, 无法上传"; exit 1; }

API="https://api.github.com/repos/$OWNER/$REPO"
AUTH="Authorization: token $TOKEN"

# 1) 删除旧 release (若存在) 以支持覆盖更新
OLD=$(curl -s -H "$AUTH" "$API/releases/tags/$TAG" | sed -n 's/.*"id": *\([0-9]*\).*/\1/p' | head -1)
if [ -n "$OLD" ]; then
  echo "删除旧 release id=$OLD"
  curl -s -X DELETE -H "$AUTH" "$API/releases/$OLD" >/dev/null
  curl -s -X DELETE -H "$AUTH" "$API/git/refs/tags/$TAG" >/dev/null || true
fi

# 2) 创建 release
echo "创建 release tag=$TAG"
BODY="行情数据快照 ($(date +%F))。分片 part00..partNN, quick-start.sh 自动下载合并解压。含 kline_minute/kline_daily/kline_index_daily/financials/ext_data/instruments/adj_factor 等核心历史。"
RESP=$(curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d "{\"tag_name\":\"$TAG\",\"name\":\"$TAG\",\"body\":\"$BODY\",\"draft\":false,\"prerelease\":false}" \
  "$API/releases")
RELEASE_ID=$(echo "$RESP" | sed -n 's/.*"id": *\([0-9]*\).*/\1/p' | head -1)
[ -z "$RELEASE_ID" ] && { echo "创建 release 失败: $(echo "$RESP" | head -c 500)"; exit 1; }
echo "release id=$RELEASE_ID"

# 3) 分片并上传
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
echo "分片 ($PART_SIZE/片) ..."
split -b "$PART_SIZE" -d -a 2 "$FILE" "$TMP/part."
PARTS=("$TMP"/part.*)
echo "共 ${#PARTS[@]} 片, 开始上传"

for p in "${PARTS[@]}"; do
  idx="${p##*.}"
  name="$NAME.part$idx"
  ok=0
  for attempt in 1 2 3; do
    code=$(curl -s -o "$TMP/resp.json" -w "%{http_code}" \
      -X POST -H "$AUTH" -H "Content-Type: application/octet-stream" \
      --data-binary @"$p" \
      "https://uploads.github.com/repos/$OWNER/$REPO/releases/$RELEASE_ID/assets?name=$name")
    if [ "$code" = "201" ]; then
      echo "[part$idx] OK (第${attempt}次)"; ok=1; break
    else
      echo "[part$idx] 第${attempt}次 FAIL code=$code: $(head -c 150 "$TMP/resp.json")"
      sleep 3
    fi
  done
  [ "$ok" = "1" ] || { echo "[part$idx] 全部失败, 中止"; exit 1; }
done

echo ""
echo "完成 → https://github.com/$OWNER/$REPO/releases/download/$TAG/$NAME.part00 (+part01..)"
