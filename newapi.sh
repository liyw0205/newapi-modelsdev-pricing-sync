#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/root/newapi-manual"
COMPOSE_FILE="$APP_DIR/docker-compose.yml"
MAIN_SERVICE="new-api"
DATA_DIR="$APP_DIR/data"
BACKUP_DIR="$APP_DIR/backups"
NEWAPI_DIR="/root/new-api"
GITHUB_URL="https://github.com/QuantumNous/new-api"
BRANCH="main"

INJECT_DIR="$APP_DIR/inject"
INJECT_STATE_FILE="$INJECT_DIR/enabled"
INJECT_SERVER_FILE="$INJECT_DIR/model_status_server.py"
INJECT_NGINX_FILE="$INJECT_DIR/nginx.conf"
INJECT_ABOUT_FILE="$INJECT_DIR/about.html"
INJECT_PAGE_FILE="$INJECT_DIR/model-status.html"
INJECT_NAV_FILE="$INJECT_DIR/model_status_nav.js"
INJECT_NAV_PATCHER="$INJECT_DIR/nginx_nav_patch.py"
PRICING_FILE="$INJECT_DIR/pricing_sync.py"
PRICING_CONFIG="$INJECT_DIR/pricing_config.json"
PRICING_CONFIGURATOR="$INJECT_DIR/configure_pricing_sync.py"
PRICING_STATE="$APP_DIR/pricing-state"
INJECT_MARKER="<!-- newapi-inject:model-status -->"
INJECT_PROXY_NAME="new-api-proxy"
INJECT_MS_NAME="new-api-model-status"
OFFICIAL_IMAGE="calciumion/new-api:latest"
BASE_PORT="5999"
API_BASE_URL="${NEWAPI_API_BASE_URL:-http://127.0.0.1:${BASE_PORT}}"

SELF="${BASH_SOURCE[0]}"

usage() {
  cat <<'USAGE'
用法:
  newapi start                  启动 New API 服务栈
  newapi stop                   停止 New API 服务栈
  newapi status                 查看容器状态
  newapi log                    查看日志，可传 -f 持续跟随
  newapi restart                重启 New API 应用容器
  newapi update                 备份数据、拉取最新镜像并重建应用容器
  newapi deploy                 将本脚本安装到系统命令 (默认 /usr/local/bin/newapi)
  newapi fresh                  完全替换为 QuantumNous/new-api 主仓库（保留数据）
  newapi inject enable          启用 model-status 注入（官方镜像补齐 Futu 接口）
  newapi inject disable         关闭 model-status 注入，恢复直连官方容器
  newapi inject status          查看注入开关与接口状态
  newapi inject apply           按当前开关执行一次注入检查（已注入则跳过）
  newapi pricing setup          配置每日北京时间 04:00 的 models.dev 价格同步
  newapi pricing preview        预览可更新的模型价格，不保存
  newapi pricing sync           立即同步可匹配的模型价格
  newapi pricing status         查看定时同步设置和最近结果
  newapi pricing enable         启用定时价格同步
  newapi pricing disable        停用定时价格同步，保留模型状态页面
USAGE
}

die() {
  echo "newapi: $*" >&2
  exit 1
}

compose() {
  docker compose --project-directory "$APP_DIR" -f "$COMPOSE_FILE" "$@"
}

require_stack() {
  [ -f "$COMPOSE_FILE" ] || die "compose file not found: $COMPOSE_FILE"
}

inject_enabled() {
  [ -f "$INJECT_STATE_FILE" ] && [ "$(tr -d '[:space:]' < "$INJECT_STATE_FILE" 2>/dev/null || true)" = "1" ]
}

set_inject_enabled() {
  mkdir -p "$INJECT_DIR"
  printf '%s\n' "$1" > "$INJECT_STATE_FILE"
}

backup_data() {
  local ts backup_file
  local -a paths=()
  ts="$(date '+%Y%m%d_%H%M%S')"
  mkdir -p "$BACKUP_DIR"
  backup_file="$BACKUP_DIR/newapi_backup_${ts}.tar.gz"

  [ -d "$NEWAPI_DIR/data" ] && paths+=("new-api/data")
  [ -d "$NEWAPI_DIR/logs" ] && paths+=("new-api/logs")
  [ -d "$DATA_DIR" ] && paths+=("newapi-manual/data")
  [ -d "$APP_DIR/logs" ] && paths+=("newapi-manual/logs")

  if [ "${#paths[@]}" -eq 0 ]; then
    echo "Data directory not found; skipping backup." >&2
    return 0
  fi

  echo "Creating data backup: $backup_file"
  if tar -czf "$backup_file" -C /root "${paths[@]}"; then
    echo "Backup saved: $backup_file"
  else
    echo "Backup failed; continuing." >&2
    rm -f "$backup_file"
  fi
}

deploy_newapi() {
  local install_path="${NEWAPI_INSTALL_PATH:-/usr/local/bin/newapi}"
  local source_path="${SELF}"

  if [[ ! -f "${source_path}" ]]; then
    echo "无法定位脚本自身: ${source_path}" >&2
    return 1
  fi

  install -m 755 "${source_path}" "${install_path}"
  echo "已部署到: ${install_path}"
  echo "可直接使用: newapi <command>"
}

fresh_newapi() {
  echo "正在切换到 QuantumNous/new-api 主仓库..."
  if [ -d "$NEWAPI_DIR" ]; then
    echo "备份旧目录: $NEWAPI_DIR"
    mv "$NEWAPI_DIR" "$NEWAPI_DIR.bak-$(date '+%Y%m%d_%H%M%S')"
  fi
  git clone --branch "$BRANCH" "$GITHUB_URL" "$NEWAPI_DIR"
  echo "克隆完成，目录: $NEWAPI_DIR"

  if [ -d "$DATA_DIR" ]; then
    echo "复制数据到新目录..."
    mkdir -p "$NEWAPI_DIR/data"
    cp -a "$DATA_DIR/." "$NEWAPI_DIR/data/"
    echo "数据已复制"
  fi
}

ensure_inject_assets() {
  mkdir -p "$INJECT_DIR"
  [ -f "$INJECT_SERVER_FILE" ] || die "missing inject server: $INJECT_SERVER_FILE"
  [ -f "$INJECT_NGINX_FILE" ] || die "missing inject nginx conf: $INJECT_NGINX_FILE"
  [ -f "$INJECT_ABOUT_FILE" ] || die "missing inject about html: $INJECT_ABOUT_FILE"
  [ -f "$INJECT_NAV_FILE" ] || die "missing model-status sidebar script: $INJECT_NAV_FILE"
  [ -f "$INJECT_NAV_PATCHER" ] || die "missing Nginx sidebar patcher: $INJECT_NAV_PATCHER"
  [ -f "$PRICING_FILE" ] || die "missing pricing sync module: $PRICING_FILE"
  [ -f "$PRICING_CONFIGURATOR" ] || die "missing pricing configurator: $PRICING_CONFIGURATOR"
  if [ ! -f "$PRICING_CONFIG" ]; then
    python3 "$PRICING_CONFIGURATOR" "$NEWAPI_DIR/data/one-api.db" "$PRICING_CONFIG" setup
  fi
  chmod 600 "$PRICING_CONFIG"
  mkdir -p "$PRICING_STATE"
  chmod 700 "$PRICING_STATE"
  ensure_model_status_page
}

ensure_model_status_page() {
  local builder="$INJECT_DIR/build_model_status_page.py"
  if [ -f "$INJECT_PAGE_FILE" ] && [ -f "$INJECT_ABOUT_FILE" ] && [ ! "$INJECT_ABOUT_FILE" -nt "$INJECT_PAGE_FILE" ]; then
    return 0
  fi
  [ -f "$INJECT_ABOUT_FILE" ] || die "missing inject about html: $INJECT_ABOUT_FILE"
  [ -f "$builder" ] || die "missing page builder: $builder"
  python3 "$builder" "$INJECT_ABOUT_FILE" "$INJECT_PAGE_FILE" >/dev/null
}


container_running() {
  local name="$1"
  docker ps --format '{{.Names}}' | grep -qx "$name"
}

model_status_ready() {
  local body
  body="$(curl -fsS --max-time 5 "$API_BASE_URL/api/enhancements/model-status/embed/config" 2>/dev/null || true)"
  [ -n "$body" ] || return 1
  printf '%s' "$body" | grep -q '"success"[[:space:]]*:[[:space:]]*true'
}

model_status_nav_ready() {
  local body
  body="$(curl -fsS --max-time 5 "$API_BASE_URL/api/enhancements/model-status/nav.js" 2>/dev/null || true)"
  printf '%s' "$body" | grep -q 'newapi-model-status-menu-entry'
}

model_status_nav_injected() {
  [ -f "$INJECT_NGINX_FILE" ] && grep -q 'newapi-model-status-nav managed injection' "$INJECT_NGINX_FILE"
}

about_injected() {
  local db="$NEWAPI_DIR/data/one-api.db"
  [ -f "$db" ] || return 1
  python3 - "$db" "$INJECT_MARKER" <<'PY'
import sqlite3
import sys

db, marker = sys.argv[1], sys.argv[2]
con = sqlite3.connect(db)
row = con.execute("SELECT value FROM options WHERE key = 'About'").fetchone()
sys.exit(0 if row and marker in (row[0] or "") else 1)
PY
}

ensure_public_embed_option() {
  local db="$NEWAPI_DIR/data/one-api.db"
  [ -f "$db" ] || return 0
  python3 - "$db" <<'PY'
import sqlite3
import sys

db = sys.argv[1]
con = sqlite3.connect(db)
cur = con.cursor()
cur.execute(
    "INSERT INTO options(key, value) VALUES(?, ?) "
    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
    ("enhancement_setting.public_embed_enabled", "true"),
)
defaults = {
    "enhancement_setting.model_status_time_window_mins": "1440",
    "enhancement_setting.model_status_refresh_seconds": "1800",
    "enhancement_setting.model_status_slot_minutes": "30",
    "enhancement_setting.model_status_green_threshold": "95",
    "enhancement_setting.model_status_yellow_threshold": "80",
    "enhancement_setting.model_status_request_count_hide_threshold": "2",
    "enhancement_setting.model_status_theme": "light",
    "enhancement_setting.model_status_sort_mode": "name",
    "enhancement_setting.model_status_site_title": "Model Status",
}
for key, value in defaults.items():
    row = cur.execute("SELECT 1 FROM options WHERE key = ?", (key,)).fetchone()
    if row is None:
        cur.execute("INSERT INTO options(key, value) VALUES(?, ?)", (key, value))
cur.execute("UPDATE options SET value = '1800' WHERE key = ?",
            ("enhancement_setting.model_status_refresh_seconds",))
con.commit()
con.close()
PY
}

inject_about_html() {
  local db="$NEWAPI_DIR/data/one-api.db"
  [ -f "$db" ] || die "database not found: $db"
  [ -f "$INJECT_ABOUT_FILE" ] || die "about html not found: $INJECT_ABOUT_FILE"

  if about_injected; then
    echo "About 页已包含 model-status 注入内容，跳过写入。"
    return 0
  fi

  python3 - "$db" "$INJECT_ABOUT_FILE" "$INJECT_MARKER" <<'PY'
import pathlib
import sqlite3
import sys

db, about_path, marker = sys.argv[1], sys.argv[2], sys.argv[3]
html = pathlib.Path(about_path).read_text(encoding="utf-8")
if marker not in html:
    html = marker + "\n" + html
con = sqlite3.connect(db)
con.execute(
    "INSERT INTO options(key, value) VALUES(?, ?) "
    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
    ("About", html),
)
con.commit()
con.close()
print("About 页已写入 model-status HTML")
PY
}

detect_compose_network() {
  local network
  network="$(docker inspect new-api --format '{{range $k,$v := .NetworkSettings.Networks}}{{println $k}}{{end}}' 2>/dev/null | head -n1 || true)"
  if [ -n "$network" ]; then
    printf '%s\n' "$network"
    return 0
  fi
  # fallback common compose network name
  if docker network ls --format '{{.Name}}' | grep -qx "newapi-manual_newapi-network"; then
    echo "newapi-manual_newapi-network"
    return 0
  fi
  return 1
}

publish_port_owner() {
  docker ps --format '{{.Names}}\t{{.Ports}}' | awk -v p=":${BASE_PORT}->" '
    index($0, p) { print $1; exit }
  '
}

stop_inject_containers() {
  docker rm -f "$INJECT_PROXY_NAME" "$INJECT_MS_NAME" >/dev/null 2>&1 || true
}

ensure_official_port_binding() {
  # When inject is off, 5999 must point to official new-api.
  local owner
  owner="$(publish_port_owner || true)"
  if [ "$owner" = "new-api" ]; then
    return 0
  fi
  if [ -n "$owner" ] && [ "$owner" != "new-api" ]; then
    echo "释放端口 ${BASE_PORT} (当前占用: $owner)"
    docker rm -f "$owner" >/dev/null 2>&1 || true
  fi
  # Recreate official container with host port if needed.
  if container_running new-api; then
    local has_port
    has_port="$(docker port new-api 3000/tcp 2>/dev/null || true)"
    if printf '%s' "$has_port" | grep -q "${BASE_PORT}"; then
      return 0
    fi
  fi
  echo "重建官方 new-api 端口映射 ${BASE_PORT}->3000"
  compose up -d --force-recreate "$MAIN_SERVICE"
}

start_inject_sidecar() {
  local network db_mount revision current_revision
  ensure_inject_assets
  require_stack

  network="$(detect_compose_network || true)"
  [ -n "$network" ] || die "无法定位 new-api docker network"

  db_mount="$NEWAPI_DIR/data"
  [ -f "$db_mount/one-api.db" ] || die "数据库不存在: $db_mount/one-api.db"
  revision="$(sha256sum "$INJECT_SERVER_FILE" "$PRICING_FILE" "$INJECT_NAV_FILE" | sha256sum | awk '{print $1}')"
  current_revision="$(docker inspect "$INJECT_MS_NAME" --format '{{ index .Config.Labels "newapi.inject.revision" }}' 2>/dev/null || true)"

  # Official app stays internal; proxy owns public 5999.
  if container_running new-api; then
    local published
    published="$(docker port new-api 3000/tcp 2>/dev/null || true)"
    if printf '%s' "$published" | grep -q "${BASE_PORT}"; then
      echo "将官方 new-api 改为仅内网访问，由代理对外暴露 ${BASE_PORT}"
      # Update compose to remove host ports, then recreate.
      ensure_compose_for_inject_mode "1"
      compose up -d --force-recreate "$MAIN_SERVICE"
    fi
  else
    ensure_compose_for_inject_mode "1"
    compose up -d "$MAIN_SERVICE"
  fi

  if ! container_running new-api; then
    die "new-api 未运行，无法注入"
  fi

  if container_running "$INJECT_MS_NAME" && [ "$current_revision" = "$revision" ]; then
    echo "model-status 服务已在运行"
  else
    echo "启动 model-status 注入服务..."
    docker rm -f "$INJECT_MS_NAME" >/dev/null 2>&1 || true
    docker run -d \
      --name "$INJECT_MS_NAME" \
      --label "newapi.inject.revision=$revision" \
      --network "$network" \
      --restart unless-stopped \
      -e DB_PATH=/data/one-api.db \
      -e LISTEN_PORT=8080 \
      -e TZ=Asia/Shanghai \
      -e PYTHONUNBUFFERED=1 \
      -e PYTHONDONTWRITEBYTECODE=1 \
      -e PRICING_SYNC_CONFIG=/app/pricing_config.json \
      -e PRICING_SYNC_STATE=/state \
      --log-opt max-size=10m --log-opt max-file=3 \
      -v "$INJECT_DIR:/app:ro" \
      -v "$PRICING_STATE:/state" \
      -v "$db_mount:/data:ro" \
      --entrypoint python3 \
      python:3.12-alpine \
      /app/model_status_server.py >/dev/null
    if container_running "$INJECT_PROXY_NAME"; then
      # Refresh Docker DNS after replacing only the Python sidecar.
      docker exec "$INJECT_PROXY_NAME" nginx -s reload >/dev/null
    fi
  fi

  if container_running "$INJECT_PROXY_NAME"; then
    echo "注入代理已在运行"
  else
    echo "启动注入代理..."
    docker rm -f "$INJECT_PROXY_NAME" >/dev/null 2>&1 || true
    # free host port first
    local owner
    owner="$(publish_port_owner || true)"
    if [ -n "$owner" ] && [ "$owner" != "$INJECT_PROXY_NAME" ]; then
      if [ "$owner" = "new-api" ]; then
        ensure_compose_for_inject_mode "1"
        compose up -d --force-recreate "$MAIN_SERVICE"
      else
        docker rm -f "$owner" >/dev/null 2>&1 || true
      fi
    fi
    docker run -d \
      --name "$INJECT_PROXY_NAME" \
      --network "$network" \
      --restart unless-stopped \
      -p "${BASE_PORT}:3000" \
      -v "$INJECT_NGINX_FILE:/etc/nginx/conf.d/default.conf:ro" \
      -v "$INJECT_PAGE_FILE:/usr/share/nginx/html/model-status.html:ro" \
      nginx:1.27-alpine >/dev/null
  fi

  python3 "$INJECT_NAV_PATCHER" install "$INJECT_NGINX_FILE"
  if container_running "$INJECT_PROXY_NAME"; then
    if ! docker exec "$INJECT_PROXY_NAME" nginx -t; then
      python3 "$INJECT_NAV_PATCHER" remove "$INJECT_NGINX_FILE"
      docker exec "$INJECT_PROXY_NAME" nginx -t >/dev/null 2>&1 || true
      docker exec "$INJECT_PROXY_NAME" nginx -s reload >/dev/null 2>&1 || true
      die "Nginx rejected the NewAPI sidebar injection; managed directives were removed"
    fi
    docker exec "$INJECT_PROXY_NAME" nginx -s reload
  fi
}

ensure_compose_for_inject_mode() {
  local enabled="$1"
  local tmp
  tmp="$(mktemp)"
  if [ "$enabled" = "1" ]; then
    cat > "$tmp" <<COMPOSE
services:
  new-api:
    image: ${OFFICIAL_IMAGE}
    container_name: new-api
    dns:
      - 1.1.1.1
      - 1.0.0.1
    restart: unless-stopped
    command: --log-dir /app/logs
    expose:
      - "3000"
    volumes:
      - ${NEWAPI_DIR}/data:/data
      - ${NEWAPI_DIR}/logs:/app/logs
    environment:
      - TZ=Asia/Shanghai
      - SESSION_SECRET=change-this-session-secret
      - CRYPTO_SECRET=change-this-crypto-secret
      - PORT=3000
    networks:
      - newapi-network

networks:
  newapi-network:
    driver: bridge
COMPOSE
  else
    cat > "$tmp" <<COMPOSE
services:
  new-api:
    image: ${OFFICIAL_IMAGE}
    container_name: new-api
    dns:
      - 1.1.1.1
      - 1.0.0.1
    restart: unless-stopped
    command: --log-dir /app/logs
    ports:
      - "${BASE_PORT}:3000"
    volumes:
      - ${NEWAPI_DIR}/data:/data
      - ${NEWAPI_DIR}/logs:/app/logs
    environment:
      - TZ=Asia/Shanghai
      - SESSION_SECRET=change-this-session-secret
      - CRYPTO_SECRET=change-this-crypto-secret
      - PORT=3000
    networks:
      - newapi-network

networks:
  newapi-network:
    driver: bridge
COMPOSE
  fi
  if ! cmp -s "$tmp" "$COMPOSE_FILE"; then
    cp "$COMPOSE_FILE" "$COMPOSE_FILE.bak.$(date '+%Y%m%d_%H%M%S')" 2>/dev/null || true
    mv "$tmp" "$COMPOSE_FILE"
    echo "已更新 docker-compose.yml（inject=$( [ "$enabled" = "1" ] && echo on || echo off )）"
  else
    rm -f "$tmp"
  fi
}

remove_inject_runtime() {
  if [ -f "$INJECT_NGINX_FILE" ] && [ -f "$INJECT_NAV_PATCHER" ]; then
    python3 "$INJECT_NAV_PATCHER" remove "$INJECT_NGINX_FILE"
    if container_running "$INJECT_PROXY_NAME"; then
      docker exec "$INJECT_PROXY_NAME" nginx -t
      docker exec "$INJECT_PROXY_NAME" nginx -s reload
    fi
  fi
  stop_inject_containers
  ensure_compose_for_inject_mode "0"
  # bring official back with public port
  compose up -d --force-recreate "$MAIN_SERVICE" >/dev/null
}

apply_inject_if_needed() {
  if ! inject_enabled; then
    echo "注入未启用，跳过。"
    return 0
  fi

  ensure_inject_assets
  ensure_public_embed_option
  start_inject_sidecar

  local need_runtime=0
  local need_about=0

  if model_status_ready; then
    echo "检测到 model-status 接口已可用，跳过接口注入。"
  else
    need_runtime=1
  fi

  if [ "$need_runtime" -eq 1 ]; then
    local ready_attempt
    for ((ready_attempt = 1; ready_attempt <= 30; ready_attempt++)); do
      if model_status_ready; then
        break
      fi
      sleep 1
    done
    model_status_ready || die "model-status 接口注入后仍不可用，请检查 new-api-model-status / new-api-proxy 日志"
  fi

  if about_injected; then
    echo "检测到 About 页已注入，跳过 About 写入。"
  else
    need_about=1
  fi

  if [ "$need_runtime" -eq 1 ]; then
    echo "model-status 接口注入完成。"
  fi

  if ! model_status_nav_injected; then
    die "NewAPI Nginx 配置中没有模型状态侧栏注入，请检查 $INJECT_NGINX_FILE"
  fi
  if ! model_status_nav_ready; then
    local nav_attempt
    for ((nav_attempt = 1; nav_attempt <= 30; nav_attempt++)); do
      if model_status_nav_ready; then
        break
      fi
      sleep 1
    done
    model_status_nav_ready || die "模型状态侧栏脚本不可用，请检查 new-api-model-status / new-api-proxy 日志"
  fi

  if [ "$need_about" -eq 1 ]; then
    inject_about_html
  fi
}

inject_status() {
  local enabled_txt runtime_txt api_txt nav_txt about_txt
  if inject_enabled; then
    enabled_txt="enabled"
  else
    enabled_txt="disabled"
  fi

  if container_running "$INJECT_PROXY_NAME" || container_running "$INJECT_MS_NAME"; then
    runtime_txt="sidecar-up"
  else
    runtime_txt="sidecar-down"
  fi

  if model_status_ready; then
    api_txt="ready"
  else
    api_txt="missing"
  fi

  if model_status_nav_injected && model_status_nav_ready; then
    nav_txt="ready"
  else
    nav_txt="missing"
  fi

  if about_injected; then
    about_txt="injected"
  else
    about_txt="not-injected"
  fi

  echo "inject switch : $enabled_txt"
  echo "inject runtime: $runtime_txt"
  echo "model-status  : $api_txt"
  echo "sidebar menu : $nav_txt"
  echo "about html    : $about_txt"
  echo "endpoint      : $API_BASE_URL/api/enhancements/model-status/embed/config"
  docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' | awk 'NR==1 || $1 ~ /^(new-api|new-api-proxy|new-api-model-status)$/'
}

cmd_inject() {
  local sub="${1:-}"
  case "$sub" in
    enable)
      set_inject_enabled "1"
      echo "已启用注入开关。"
      apply_inject_if_needed
      inject_status
      ;;
    disable)
      set_inject_enabled "0"
      echo "已关闭注入开关，正在恢复官方直连..."
      remove_inject_runtime
      echo "注入运行时已移除（About 内容保留，可手动改回）。"
      inject_status
      ;;
    status)
      inject_status
      ;;
    apply|ensure|check)
      apply_inject_if_needed
      inject_status
      ;;
    *)
      usage >&2
      die "unknown inject command: ${sub:-<empty>}"
      ;;
  esac
}

cmd_pricing() {
  local sub="${1:-status}"
  case "$sub" in
    setup|enable|disable)
      [ -f "$PRICING_CONFIGURATOR" ] || die "missing pricing configurator: $PRICING_CONFIGURATOR"
      python3 "$PRICING_CONFIGURATOR" "$NEWAPI_DIR/data/one-api.db" "$PRICING_CONFIG" "$sub"
      if inject_enabled; then
        ensure_inject_assets
        ensure_public_embed_option
        start_inject_sidecar
      else
        die "pricing requires the model-status sidecar; run: newapi inject enable"
      fi
      ;;
    preview|sync|status)
      container_running "$INJECT_MS_NAME" || die "model-status container is not running"
      docker exec "$INJECT_MS_NAME" python3 /app/pricing_sync.py "$sub"
      ;;
    *)
      die "unknown pricing command: $sub"
      ;;
  esac
}

post_stack_hook() {
  # Used by start/update/fresh after stack is up.
  if inject_enabled; then
    apply_inject_if_needed
  fi
}

case "${1:-}" in
  start)
    require_stack
    if inject_enabled; then
      ensure_compose_for_inject_mode "1"
      compose up -d
      apply_inject_if_needed
    else
      ensure_compose_for_inject_mode "0"
      compose up -d
    fi
    ;;
  stop)
    require_stack
    stop_inject_containers
    compose stop
    ;;
  status)
    require_stack
    compose ps
    if inject_enabled || container_running "$INJECT_PROXY_NAME" || container_running "$INJECT_MS_NAME"; then
      echo
      inject_status
    fi
    ;;
  log|logs)
    require_stack
    shift || true
    if [ "$#" -eq 0 ]; then
      compose logs --tail=200 "$MAIN_SERVICE"
    else
      compose logs --tail=200 "$@" "$MAIN_SERVICE"
    fi
    ;;
  restart)
    require_stack
    compose restart "$MAIN_SERVICE"
    if inject_enabled; then
      # proxy/ms keep running; recreate if missing
      apply_inject_if_needed
    fi
    ;;
  update)
    require_stack
    backup_data
    compose pull "$MAIN_SERVICE"
    if inject_enabled; then
      ensure_compose_for_inject_mode "1"
      compose up -d "$MAIN_SERVICE"
      # force re-check after image update; runtime containers may still be fine
      apply_inject_if_needed
    else
      ensure_compose_for_inject_mode "0"
      compose up -d "$MAIN_SERVICE"
    fi
    compose ps
    ;;
  deploy|self-install)
    deploy_newapi
    ;;
  fresh)
    fresh_newapi
    if inject_enabled; then
      ensure_compose_for_inject_mode "1"
    else
      ensure_compose_for_inject_mode "0"
    fi
    echo "docker-compose.yml 已更新到新目录路径"
    if inject_enabled; then
      echo "注入已启用，fresh 后可执行: newapi start"
    fi
    ;;
  inject)
    shift || true
    cmd_inject "${1:-}"
    ;;
  pricing)
    shift || true
    cmd_pricing "${1:-status}"
    ;;
  help|-h|--help|"")
    usage
    ;;
  *)
    usage >&2
    die "unknown command: $1"
    ;;
esac
