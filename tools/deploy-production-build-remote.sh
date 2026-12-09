#!/bin/sh
set -eu

ARCHIVE_PATH=${1:?missing archive path}
RELEASE_ID=${2:?missing release id}
SOURCE_REVISION=${3:?missing source revision}
FORCE=${4:-0}
DRY_RUN=${5:-0}
ARCHIVE_SHA256=${6:?missing archive sha256}
EXISTING_IMAGE=${7:-}
EXPECTED_CONTAINER_ID=${8:-}
EXPECTED_IMAGE_ID=${9:-}

DOCKER=/var/packages/Docker/target/usr/bin/docker
CONTAINER=elena39-kikoerumanager
KEEP_RELEASES=3
SWITCHED=0
BACKUP_CONTAINER=
RELEASE_DIR=

log() {
  printf '[生产发布] %s\n' "$*"
}

fail() {
  printf '[生产发布] 错误: %s\n' "$*" >&2
  exit 1
}

cleanup_upload() {
  rm -f "$ARCHIVE_PATH"
}

rollback() {
  status=$?
  if [ "$status" -ne 0 ] && [ "$SWITCHED" -eq 1 ] && [ -n "$BACKUP_CONTAINER" ]; then
    log "新容器启动失败，开始回滚到 $BACKUP_CONTAINER"
    "$DOCKER" rm -f "$CONTAINER" >/dev/null 2>&1 || true
    "$DOCKER" rename "$BACKUP_CONTAINER" "$CONTAINER" >/dev/null 2>&1 || true
    "$DOCKER" start "$CONTAINER" >/dev/null 2>&1 || true
    refresh_host_mover || log '回滚后宿主执行器刷新失败，需检查'
    refresh_synology_registration || log '回滚后群晖登记刷新失败，需检查'
  fi
  cleanup_upload
  exit "$status"
}

trap rollback EXIT INT TERM

[ "$(hostname)" = 'Elena' ] || fail "生产主机校验失败: $(hostname)"
[ -f "$ARCHIVE_PATH" ] || fail "源码快照不存在: $ARCHIVE_PATH"
case "$ARCHIVE_SHA256" in *[!0-9a-f]*|'') fail '发布包摘要格式错误' ;; esac
[ "$(sha256sum "$ARCHIVE_PATH" | cut -d ' ' -f 1)" = "$ARCHIVE_SHA256" ] || fail '发布包 SHA-256 校验失败'
case "$RELEASE_ID" in
  *[!0-9A-Za-z-]*|'') fail "非法发布版本号: $RELEASE_ID" ;;
esac
case "$SOURCE_REVISION" in
  *[!0-9a-f]*|'') fail "非法源码 revision" ;;
esac

"$DOCKER" inspect "$CONTAINER" >/dev/null 2>&1 || fail "生产容器不存在: $CONTAINER"
DATA_SOURCE=$("$DOCKER" inspect --format '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Source}}{{end}}{{end}}' "$CONTAINER")
[ -n "$DATA_SOURCE" ] || fail '无法定位生产容器的 /app/data 宿主机挂载'

DEPLOY_ROOT="$DATA_SOURCE/.deploy"
RELEASES_ROOT="$DEPLOY_ROOT/releases"
RELEASE_DIR="$RELEASES_ROOT/$RELEASE_ID"
CONTEXT_DIR="$RELEASE_DIR/context"
MANIFEST_FILE="$RELEASE_DIR/manifest.txt"
IMAGE="elena39/kikoerumanager:hotfix-$RELEASE_ID"
if [ -n "$EXISTING_IMAGE" ]; then
  IMAGE=$EXISTING_IMAGE
  [ "$("$DOCKER" image inspect --format '{{.Id}}' "$IMAGE")" = "$EXPECTED_IMAGE_ID" ] || fail '已有镜像摘要变化'
  [ "$("$DOCKER" inspect --format '{{.Id}}' "$CONTAINER")" = "$EXPECTED_CONTAINER_ID" ] || fail '生产容器身份变化'
fi

if [ -e "$RELEASE_DIR" ]; then
  fail "发布版本已存在: $RELEASE_ID"
fi

mkdir -p "$CONTEXT_DIR"
chmod 700 "$RELEASE_DIR"
tar -xzf "$ARCHIVE_PATH" -C "$CONTEXT_DIR"
for required in Dockerfile .dockerignore backend/requirements.txt frontend/package-lock.json; do
  [ -f "$CONTEXT_DIR/$required" ] || fail "源码快照缺少构建必需文件: $required"
done

cat > "$MANIFEST_FILE" <<EOF
release_id=$RELEASE_ID
source_revision=$SOURCE_REVISION
created_at=$(date '+%Y-%m-%dT%H:%M:%S%z')
image=$IMAGE
archive_sha256=$ARCHIVE_SHA256
EOF

if [ "$DRY_RUN" = '1' ]; then
  log "演练完成，源码快照已验证: $RELEASE_ID"
  rm -rf "$RELEASE_DIR"
  trap - EXIT INT TERM
  cleanup_upload
  exit 0
fi

require_idle_or_force() {
  processing=$("$DOCKER" exec -i "$CONTAINER" sh -lc '
    export PGPASSWORD="$POSTGRES_PASSWORD"
    psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U kikoerumanager -d kikoerumanager -At
  ' <<'SQL'
SELECT
  (SELECT count(*) FROM tasks WHERE status = 'processing')
  + (SELECT count(*) FROM task_center_items WHERE status = 'processing');
SQL
  ) || fail '无法查询生产 PostgreSQL 中的运行任务数'
  case "$processing" in ''|*[!0-9]*) fail '生产任务数查询结果无效' ;; esac
  [ "$processing" -eq 0 ] || fail "生产仍有 $processing 个处理中任务，拒绝切换容器"
  if [ -n "$EXISTING_IMAGE" ]; then
    [ "$("$DOCKER" image inspect --format '{{.Id}}' "$IMAGE")" = "$EXPECTED_IMAGE_ID" ] || fail '已有镜像摘要变化'
    [ "$("$DOCKER" inspect --format '{{.Id}}' "$CONTAINER")" = "$EXPECTED_CONTAINER_ID" ] || fail '生产容器身份变化'
  fi
}

refresh_host_mover() {
  if [ -e /var/lib/kikoerumanager-file-mover/current/config.json ]; then
    /bin/python3 "$CONTEXT_DIR/tools/host-file-mover-install.py" --refresh --production
  fi
}

refresh_synology_registration() {
  /bin/python3 "$CONTEXT_DIR/tools/sync-production-synology.py" "$RELEASE_DIR"
}

backup_database() {
  log '迁移前备份生产数据库'
  umask 077
  "$DOCKER" exec "$CONTAINER" sh -lc '
    export PGPASSWORD="$POSTGRES_PASSWORD"
    pg_dump -h 127.0.0.1 -U kikoerumanager -d kikoerumanager -Fc
  ' > "$RELEASE_DIR/database-before.dump.partial"
  "$DOCKER" exec -i "$CONTAINER" pg_restore --list \
    < "$RELEASE_DIR/database-before.dump.partial" > "$RELEASE_DIR/database-before.list"
  [ -s "$RELEASE_DIR/database-before.list" ] || fail '数据库备份目录校验失败'
  mv "$RELEASE_DIR/database-before.dump.partial" "$RELEASE_DIR/database-before.dump"
  sha256sum "$RELEASE_DIR/database-before.dump" > "$RELEASE_DIR/database-before.sha256"
  chmod 600 "$RELEASE_DIR/database-before.dump" "$RELEASE_DIR/database-before.list" "$RELEASE_DIR/database-before.sha256"
}

build_image() {
  attempt=1
  while [ "$attempt" -le 3 ]; do
    if "$DOCKER" build \
      --tag "$IMAGE" \
      --build-arg "KIKOERUMANAGER_VERSION=hotfix-$RELEASE_ID" \
      "$CONTEXT_DIR"; then
      return 0
    fi
    if [ "$attempt" -eq 3 ]; then
      return 1
    fi
    delay=$((attempt * 20))
    log "镜像构建第 $attempt 次失败，$delay 秒后重试"
    sleep "$delay"
    attempt=$((attempt + 1))
  done
}

clone_container() {
  source_container=$1
  target_container=$2
  target_image=$3

  "$DOCKER" run --rm -i \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --entrypoint python "$target_image" - "$source_container" "$target_container" "$target_image" <<'PY'
import http.client
import json
import socket
import sys
from urllib.parse import quote

source_name, target_name, target_image = sys.argv[1:4]

class DockerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")

def request(method, path, payload=None):
    body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    client = DockerConnection("localhost", timeout=60)
    try:
        client.request(method, path, body=body, headers={"Content-Type": "application/json"})
        response = client.getresponse()
        # 标准库负责解码 Docker 的分块响应，不能把分块长度当成 JSON。
        response_body = response.read()
        if not 200 <= response.status < 300:
            detail = response_body.decode("utf-8", "replace")
            raise RuntimeError(f"Docker API {method} {path} failed: {response.status} {detail}")
        return response_body
    finally:
        client.close()

source = json.loads(request("GET", f"/v1.41/containers/{quote(source_name, safe='')}/json"))
config = dict(source["Config"])
config["Image"] = target_image
image = json.loads(request("GET", f"/v1.41/images/{quote(target_image, safe='')}/json"))
# 应用版本来自新镜像，不能把旧容器烘焙的版本号当成用户配置继承。
version = next((entry for entry in image["Config"].get("Env", []) if entry.startswith("KIKOERUMANAGER_VERSION=")), None)
if version is not None:
    config["Env"] = [entry for entry in config.get("Env", []) if not entry.startswith("KIKOERUMANAGER_VERSION=")] + [version]
config["Labels"] = {**(config.get("Labels") or {}), **(image["Config"].get("Labels") or {})}

allowed_endpoint_keys = {"IPAMConfig", "Links", "Aliases", "DriverOpts", "GwPriority"}
endpoints = {}
for name, endpoint in (source.get("NetworkSettings", {}).get("Networks", {}) or {}).items():
    endpoints[name] = {key: endpoint[key] for key in allowed_endpoint_keys if key in endpoint}

config["HostConfig"] = dict(source["HostConfig"])
# 群晖 Docker 扩展会用 HostConfig.Env 覆盖标准 Config.Env。
if version is not None and "Env" in config["HostConfig"]:
    config["HostConfig"]["Env"] = [entry for entry in config["HostConfig"]["Env"] if not entry.startswith("KIKOERUMANAGER_VERSION=")] + [version]
config["NetworkingConfig"] = {"EndpointsConfig": endpoints}
request(
    "POST",
    f"/v1.41/containers/create?name={quote(target_name, safe='')}",
    config,
)
PY
}

wait_for_health() {
  attempt=1
  while [ "$attempt" -le 36 ]; do
    health=$("$DOCKER" inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER" 2>/dev/null || true)
    if [ "$health" = 'healthy' ] && curl --max-time 5 -fsS http://127.0.0.1:5555/api/health >/dev/null; then
      return 0
    fi
    sleep 5
    attempt=$((attempt + 1))
  done
  return 1
}

cleanup_old_releases() {
  kept=1
  for path in $(ls -1t "$RELEASES_ROOT" 2>/dev/null); do
    [ "$path" != "$RELEASE_ID" ] || continue
    kept=$((kept + 1))
    if [ "$kept" -le "$KEEP_RELEASES" ]; then
      continue
    fi
    old_image=$(sed -n 's/^image=//p' "$RELEASES_ROOT/$path/manifest.txt" 2>/dev/null | head -n 1)
    [ -z "$old_image" ] || "$DOCKER" image rm "$old_image" >/dev/null 2>&1 || true
    rm -rf "$RELEASES_ROOT/$path"
    log "已清理过期源码版本: $path"
  done

  mkdir -p "$RELEASE_DIR/rollback-containers"
  for name in $("$DOCKER" ps -a --format '{{.Names}}' | grep "^${CONTAINER}-rollback-" | sort -r || true); do
    [ "$("$DOCKER" inspect --format '{{.State.Running}}' "$name")" = 'false' ] || fail "回滚容器仍在运行，拒绝清理: $name"
    # 恢复信息保存在私有发布目录，回滚镜像沿用三版本保留规则。
    "$DOCKER" inspect "$name" > "$RELEASE_DIR/rollback-containers/$name.json"
    chmod 600 "$RELEASE_DIR/rollback-containers/$name.json"
    "$DOCKER" rm "$name" >/dev/null
    log "已保存恢复配置并清理旧生产容器: $name"
  done
}

require_idle_or_force
if [ -n "$EXISTING_IMAGE" ]; then
  log "应用已下载镜像，不构建、不拉取: $IMAGE"
else
  log "开始在生产服务器构建镜像: $IMAGE"
  build_image || fail '生产镜像构建连续三次失败'
fi

"$DOCKER" image inspect "$IMAGE" >/dev/null
PRECHECK_CONTAINER="${CONTAINER}-precheck-$RELEASE_ID"
clone_container "$CONTAINER" "$PRECHECK_CONTAINER" "$IMAGE"
"$DOCKER" rm "$PRECHECK_CONTAINER" >/dev/null
log '候选镜像已通过容器配置预检'

require_idle_or_force
BACKUP_CONTAINER="${CONTAINER}-rollback-$RELEASE_ID"
backup_database
require_idle_or_force
log '停止当前生产容器'
"$DOCKER" stop --time 45 "$CONTAINER"
"$DOCKER" rename "$CONTAINER" "$BACKUP_CONTAINER"
SWITCHED=1

log '使用新镜像创建生产容器'
clone_container "$BACKUP_CONTAINER" "$CONTAINER" "$IMAGE"
"$DOCKER" start "$CONTAINER"

if ! wait_for_health; then
  fail '新容器在 180 秒内未恢复健康状态'
fi
refresh_host_mover || fail '宿主执行器身份刷新或真实容器能力验证失败'
refresh_synology_registration || fail '群晖生产容器登记校验失败'

printf 'deployed_image_id=%s\n' "$("$DOCKER" image inspect --format '{{.Id}}' "$IMAGE")" >> "$MANIFEST_FILE"
printf 'deployed_at=%s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" >> "$MANIFEST_FILE"
SWITCHED=0
cleanup_old_releases

log "发布成功: $RELEASE_ID"
trap - EXIT INT TERM
cleanup_upload
exit 0
