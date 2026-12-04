#!/usr/bin/env bash
#
# Bilibili-Downloader 生产部署脚本（公网 + 域名）
# 拓扑：Caddy(443 HTTPS 反代) → app(内部 8000)
# 鉴权：非回环部署时用 config.json 的 access_token 作为访问口令
#
set -euo pipefail

# 健康检查轮询参数
HEALTH_RETRIES=30
HEALTH_INTERVAL=2

echo "==> [1/6] 检查 Docker / Docker Compose 插件"
if ! command -v docker >/dev/null 2>&1; then
  echo "错误：未检测到 docker，请先安装 Docker（https://docs.docker.com/get-docker/）"
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "错误：未检测到 docker compose 插件，请安装 Docker Compose v2"
  exit 1
fi

echo "==> [2/6] 读取 .env 配置"
if [ ! -f .env ]; then
  echo "错误：未找到 .env，请先执行  cp .env.example .env  并填写"
  exit 1
fi
set -a
# shellcheck disable=SC1091
source ./.env
set +a

: "${DOMAIN:?请在 .env 中设置 DOMAIN}"
: "${ADMIN_EMAIL:?请在 .env 中设置 ADMIN_EMAIL}"

# 确保被挂载的运行时文件存在（否则 Docker 会建成目录，导致应用写入失败）。
# 若历史遗留为目录（Docker 误建），先删除再 touch，保证是普通文件。
# 注意：config.json 必须以【文件】形式存在；数据库已改为 ./data/bili_history.db
# （目录挂载，保住 WAL 的 -wal/-shm），旧版单文件 db 会在这里迁移一次。
mkdir -p data
# 迁移旧版单文件库，但【绝不覆盖已存在的 data/bili_history.db】。
# 早期版本这里无条件 mv：只要根目录出现一个同名文件（例如回滚分支 cp 出来的，
# 或人为拷入的旧副本），就会把线上真正的库整体覆盖 —— 账号、会话、下载历史全丢。
if [ -f bili_history.db ]; then
  if [ -f data/bili_history.db ]; then
    echo "   警告：根目录残留 bili_history.db，但 data/bili_history.db 已存在。"
    echo "         为避免覆盖线上数据，本次跳过迁移；确认根目录该文件无用后可手工删除。"
  else
    echo "   迁移：bili_history.db → data/bili_history.db（保留 WAL 兼容性）"
    mv -f bili_history.db data/bili_history.db 2>/dev/null || true
  fi
fi
if [ -d bili_history.db ]; then
  # 目录形态是历史事故：旧版 deploy 对不存在的挂载点执行 touch，被 Docker 建成了目录，
  # 用户早先拷进来的真库会落在 ./bili_history.db/bili_history.db 里被"吞"进去。
  # 直接 rm -rf 会把这份真库一起删掉，所以先把同名文件抢救出来再删目录。
  if [ -f bili_history.db/bili_history.db ] && [ ! -f data/bili_history.db ]; then
    echo "   抢救：从目录 ./bili_history.db/ 中取出真实数据库 → data/bili_history.db"
    mv -f bili_history.db/bili_history.db data/bili_history.db 2>/dev/null || true
  fi
  echo "   警告：bili_history.db 是目录（历史遗留），已清理"
  rm -rf bili_history.db
fi
if [ ! -f data/bili_history.db ]; then
  touch data/bili_history.db
fi
if [ -d config.json ]; then
  echo "   警告：config.json 是目录（历史遗留），已清理为文件"
  rm -rf config.json
fi
touch config.json 2>/dev/null || true

echo "==> [3/6] 预检 80 / 443 端口是否被占用"
for port in 80 443; do
  # 排除本项目自己的 caddy 容器（bilibili-caddy）：
  # 重复部署时它本就占着 80/443，属正常情况，不应判定为冲突
  conflict=$(docker ps --format '{{.Names}}\t{{.Ports}}' | grep ":${port}->" | grep -v '^bilibili-caddy' || true)
  if [ -n "$conflict" ]; then
    echo "警告：检测到已有容器占用了宿主机 ${port} 端口，可能与 Caddy 冲突。"
    echo "$conflict" | awk '{print "       冲突容器: " $1 "  端口: " $2}'
    echo "       请先停止冲突容器（docker ps 查看），否则 Caddy 启动会失败。"
    if [ "${CI:-}" = "true" ] || [ ! -t 0 ]; then
      echo "错误：当前为非交互环境（CI），无法等待确认，已终止部署。"
      echo "       请先在服务器上执行 docker ps 停掉占用端口的容器，再重新部署。"
      exit 1
    fi
    read -r -p "是否仍要继续部署？(y/N) " answer
    if [ "${answer:-N}" != "y" ] && [ "${answer:-N}" != "Y" ]; then
      echo "已取消部署。"
      exit 1
    fi
  fi
done

echo "==> [4/6] 拉取基础镜像（确保使用最新安全补丁）"
docker compose -f docker-compose.prod.yml pull caddy

echo "==> [5/6] 生成 Caddyfile（仅 HTTPS 反代，鉴权由应用内账号体系负责）"
sed -e "s|__DOMAIN__|${DOMAIN}|g" \
    -e "s|__ADMIN_EMAIL__|${ADMIN_EMAIL}|g" \
    Caddyfile.template > Caddyfile
echo "    Caddyfile 已生成（域名：${DOMAIN}）"

echo "==> [6/6] 构建镜像并启动服务"
# 运行期目录（含网盘同步凭据 ./bypy）先建好，避免 Docker 以 root 建目录导致写入失败
mkdir -p downloads logs bypy data
# 以非 root 用户运行容器（Dockerfile USER appuser, UID 10001），
# 宿主挂载目录必须同属该 UID，否则容器内写入失败。
chown -R 10001:10001 downloads logs bypy data config.json 2>/dev/null || true
# app 镜像由服务器本地 docker compose build 构建（不使用 GHCR）
if ! docker compose -f docker-compose.prod.yml up -d --build; then
  echo "==> docker compose up 失败，打印 app 日志便于定位："
  docker compose -f docker-compose.prod.yml logs --tail=80 app || true
  echo "==> 容器状态："
  docker inspect -f '{{.State.Status}} exit={{.State.ExitCode}} err={{.State.Error}}' bilibili-downloader 2>/dev/null || true
  exit 1
fi

# ---- 时区兜底 ----
# 只改 compose 的 environment 不一定触发容器重建（compose 判定 Running 时配置不生效）。
# 这里按运行中容器的实际 env 判断，缺失才强制重建一次：幂等，不会每次部署都重启。
if ! docker inspect -f '{{json .Config.Env}}' bilibili-downloader 2>/dev/null | grep -q 'TZ=Asia/Shanghai'; then
  echo "==> 容器缺少 TZ=Asia/Shanghai，强制重建以应用北京时间"
  docker compose -f docker-compose.prod.yml up -d --force-recreate --no-build
else
  echo "==> 容器时区配置已生效（TZ=Asia/Shanghai）"
fi
echo "==> 容器内当前时间：$(docker exec bilibili-downloader date '+%Y-%m-%d %H:%M:%S %Z%z' 2>/dev/null || echo '无法读取')"

# ---- 部署后健康检查 ----
echo ""
echo "==> 等待 app 服务就绪（最多 $((HEALTH_RETRIES * HEALTH_INTERVAL)) 秒）..."
ready=0
for ((i=1; i<=HEALTH_RETRIES; i++)); do
  status=$(docker inspect -f '{{.State.Health.Status}}' bilibili-downloader 2>/dev/null || echo "no-healthcheck")
  if [ "$status" = "healthy" ]; then
    ready=1
    break
  fi
  printf "   [%s/%s] app 状态：%s，等待中...\n" "$i" "$HEALTH_RETRIES" "$status"
  sleep "$HEALTH_INTERVAL"
done

echo ""
if [ "$ready" -eq 1 ]; then
  echo "✅ 部署完成，app 已就绪！"
  echo "   请在浏览器访问： https://${DOMAIN}"
  echo "   在 config.json 设置 access_token 后，浏览器访问首页输入该口令；再到「设置 → Cookie 设置」填入你的 B 站 SESSDATA 即可开始使用。"
else
  echo "❌ app 在规定时间内未通过健康检查，部署视为失败。"
  echo "     以下是 app 最近 50 行日志，便于直接定位："
  docker compose -f docker-compose.prod.yml logs --tail=50 app || true
  echo ""
  echo "     查看 app 完整日志： docker compose -f docker-compose.prod.yml logs -f app"
  echo "     查看 caddy 日志：   docker compose -f docker-compose.prod.yml logs -f caddy"
  # 必须以非零码退出：否则 CI 里这次部署会显示「绿色成功」，
  # 而线上其实已经挂掉——这种「静默失败」比直接报错更难排查。
  exit 1
fi
echo "   查看全部日志： docker compose -f docker-compose.prod.yml logs -f"
