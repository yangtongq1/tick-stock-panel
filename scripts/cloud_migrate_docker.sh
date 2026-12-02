#!/bin/bash
# 云服务器迁移脚本：systemd 裸跑 → Docker 部署（CentOS Stream 9）。
# 在云服务器上以 root 执行：bash cloud_migrate_docker.sh
set -euo pipefail

echo "=== [1/5] 安装 Docker ==="
if ! command -v docker &>/dev/null; then
    dnf install -y dnf-plugins-core
    dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
    dnf install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi
systemctl enable --now docker
docker --version

echo "=== [2/5] 停掉旧的 systemd 服务（释放 3018/3021 端口）==="
systemctl stop tsp-backend tsp-aksource 2>/dev/null || true
systemctl disable tsp-backend tsp-aksource 2>/dev/null || true

echo "=== [3/5] 登录 GHCR 并拉取镜像 ==="
# 公开镜像无需登录；若私有则先 docker login ghcr.io
cd /opt/tsp/app
docker compose pull 2>&1 | tail -5

echo "=== [4/5] 启动容器（host 网络，data 卷挂载 /opt/tsp/app/data）==="
# --no-build：用 GHCR 拉下来的镜像，不在云服务器本地 build（省时间、避免 build 内存峰值）
docker compose up --no-build -d

echo "=== [5/5] 验证 ==="
sleep 12
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
echo "--- 后端健康检查 ---"
curl -s -o /dev/null -w "3018 capabilities: %{http_code}\n" http://127.0.0.1:3018/api/capabilities || echo "3018 未就绪"
curl -s -o /dev/null -w "3021 realtime: %{http_code}\n" http://127.0.0.1:3021/realtime || echo "3021 未就绪"
echo "迁移完成。旧 systemd 服务已 disable，如需回滚：systemctl enable --now tsp-backend tsp-aksource"
