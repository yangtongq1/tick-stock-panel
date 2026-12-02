#!/usr/bin/env bash
# =====================================================================
# CentOS 8/9 云服务器 OOM 优化脚本（防 Docker 容器被 kernel OOM killer 杀）
#
# 背景：4GB 内存宿主跑 tick-stock-panel 单容器（FastAPI 同时跑 API +
# 盘后管道 + 财务同步 + 因子排名），峰值内存会冲高。若宿主无 swap、
# 容器无 mem_limit，kernel OOM killer 会直接杀容器导致服务中断。
#
# 用法（root 或 sudo）：
#   sudo bash scripts/cloud-oom-fix.sh          # 配 4G swap（默认）
#   sudo bash scripts/cloud-oom-fix.sh 8G       # 自定义 swap 大小
#
# 幂等：重复运行会跳过已配置项。
# =====================================================================
set -euo pipefail

SWAP_SIZE="${1:-4G}"
SYSCTL_CONF="/etc/sysctl.d/99-tsp-oom.conf"

echo "=============================================="
echo " TSP 云服务器 OOM 优化（swap=${SWAP_SIZE}）"
echo "=============================================="

# ---- 1. 配置 swap 文件 ----
echo "[1/4] 配置 swap ..."
if swapon --show 2>/dev/null | grep -qE "/swapfile|swap"; then
  echo "      swap 已启用，跳过："
  swapon --show
else
  if [ -f /swapfile ]; then
    echo "      /swapfile 已存在，直接启用"
    swapon /swapfile || true
  else
    echo "      创建 ${SWAP_SIZE} swap 文件 /swapfile ..."
    if ! fallocate -l "${SWAP_SIZE}" /swapfile 2>/dev/null; then
      # fallocate 失败（部分云盘/文件系统不支持）→ dd 兜底
      SIZE_MB=$(echo "${SWAP_SIZE}" | sed 's/[^0-9]//g')
      echo "      fallocate 不可用，用 dd 创建 ${SIZE_MB}M ..."
      dd if=/dev/zero of=/swapfile bs=1M count="${SIZE_MB}" status=none
    fi
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    # 持久化（幂等：先删旧条目再追加）
    sed -i '\|/swapfile|d' /etc/fstab
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
    echo "      swap 已配置并持久化到 /etc/fstab"
  fi
fi

# ---- 2. 调 swappiness（适中：内存紧张时主动用 swap 扛峰值，避免过早 OOM）----
echo "[2/4] 调整 swappiness ..."
sysctl -w vm.swappiness=30 >/dev/null
cat > "${SYSCTL_CONF}" <<'EOF'
# TSP 云服务器 OOM 优化
vm.swappiness=30
vm.panic_on_oom=0
EOF
sysctl -p "${SYSCTL_CONF}" >/dev/null 2>&1 || true
echo "      vm.swappiness=30 已写入 ${SYSCTL_CONF}"

# ---- 3. 启用 systemd-oomd（CentOS 8/9 自带，主动内存压力管理）----
echo "[3/4] 启用 systemd-oomd ..."
if systemctl list-unit-files 2>/dev/null | grep -q systemd-oomd; then
  systemctl enable --now systemd-oomd 2>/dev/null && echo "      systemd-oomd 已启用" || echo "      systemd-oomd 启用失败（跳过）"
else
  echo "      systemd-oomd 不可用（CentOS 7？），跳过"
fi

# ---- 4. 验证 ----
echo "[4/4] 验证 ..."
echo "----------------------------------------"
free -h
echo "----------------------------------------"
swapon --show 2>/dev/null || echo "（无 swap 条目）"
echo "----------------------------------------"

echo ""
echo "完成。要点回顾："
echo "  - swap ${SWAP_SIZE}：扛内存峰值，避免 OOM killer 直接杀容器"
echo "  - swappiness=30：内存紧张时主动用 swap"
echo "  - systemd-oomd：主动内存压力管理"
echo "  - 容器 mem_limit 在 docker-compose.yml 里（2g/4g）"
echo "  - 若宿主机内存非 4G，按「mem_limit ≈ 宿主内存/2」同步调整 compose"
