#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CONTAINER_NAME="${CONTAINER_NAME:-reveal}"
IMAGE_NAME="${IMAGE_NAME:-reveal:latest}"
ENV_FILE="${ENV_FILE:-.env}"
DATA_DIR="${DATA_DIR:-data}"
APP_PORT="${APP_PORT:-10000}"
HOST_PORT="${HOST_PORT:-8000}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:${HOST_PORT}/health}"
PULL_MODE="${PULL_MODE:---ff-only}"

LONGBRIDGE_API_BASE="${LONGBRIDGE_API_BASE:-https://openapi.longbridge.cn}"
LONGBRIDGE_TOKEN_FILE="${LONGBRIDGE_TOKEN_FILE:-reveal-oauth.json}"
LONGBRIDGE_SECRET_DIR="${LONGBRIDGE_SECRET_DIR:-/opt/reveal/secrets/longbridge}"
LONGBRIDGE_SECRET_CONTAINER_DIR="${LONGBRIDGE_SECRET_CONTAINER_DIR:-/app/secrets/longbridge}"
LONGBRIDGE_QUERY_HOME_HOST="${LONGBRIDGE_QUERY_HOME_HOST:-/opt/reveal/secrets/longbridge-home}"
LONGBRIDGE_QUERY_HOME_CONTAINER="${LONGBRIDGE_QUERY_HOME_CONTAINER:-/app/secrets/longbridge-home}"
LONGBRIDGE_QUERY_COMMAND="${LONGBRIDGE_QUERY_COMMAND:-longbridge}"
LONGBRIDGE_QUERY_REQUIRED="${LONGBRIDGE_QUERY_REQUIRED:-true}"
LONGBRIDGE_QUERY_AUTH_MODE="${LONGBRIDGE_QUERY_AUTH_MODE:-auto}"
LONGBRIDGE_QUERY_AUTH_AUTO_LOGIN="${LONGBRIDGE_QUERY_AUTH_AUTO_LOGIN:-true}"
LONGBRIDGE_QUERY_HOME_SOURCE="${LONGBRIDGE_QUERY_HOME_SOURCE:-}"
LONGBRIDGE_TERMINAL_VERSION="${LONGBRIDGE_TERMINAL_VERSION:-}"
LONGBRIDGE_SMOKE_SYMBOL="${LONGBRIDGE_SMOKE_SYMBOL:-RKLB.US}"

OLD_CONTAINER=""
LONG_BRIDGE_QUERY_AUTH_MODE_EFFECTIVE="container"
LONG_BRIDGE_QUERY_HOME_EFFECTIVE_CONTAINER="$LONGBRIDGE_QUERY_HOME_CONTAINER"

log() {
  printf '\n==> %s\n' "$*"
}

warn() {
  printf 'WARN: %s\n' "$*" >&2
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

truthy() {
  case "${1:-}" in
    1|true|TRUE|yes|YES|y|Y|on|ON) return 0 ;;
    *) return 1 ;;
  esac
}

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    die "Missing required command: $1"
  fi
}

container_exists() {
  docker container inspect "$1" >/dev/null 2>&1
}

restore_old_container() {
  if [[ -z "$OLD_CONTAINER" ]]; then
    return
  fi
  if ! container_exists "$OLD_CONTAINER"; then
    return
  fi

  warn "Restoring previous container: ${OLD_CONTAINER} -> ${CONTAINER_NAME}"
  docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  docker rename "$OLD_CONTAINER" "$CONTAINER_NAME" >/dev/null
  docker start "$CONTAINER_NAME" >/dev/null
}

rollback_on_error() {
  local exit_code=$?
  if [[ $exit_code -ne 0 ]]; then
    restore_old_container || true
  fi
  exit "$exit_code"
}

resolve_longbridge_token_path() {
  if [[ -n "${LONGBRIDGE_HOST_TOKEN_PATH:-}" ]]; then
    printf '%s\n' "$LONGBRIDGE_HOST_TOKEN_PATH"
    return
  fi
  local candidates=(
    "${LONGBRIDGE_SECRET_DIR}/${LONGBRIDGE_TOKEN_FILE}"
    "${HOME}/.longbridge/${LONGBRIDGE_TOKEN_FILE}"
    "${LONGBRIDGE_SECRET_DIR}/reveal-auth.json"
    "${HOME}/.longbridge/reveal-auth.json"
  )
  local candidate
  for candidate in "${candidates[@]}"; do
    if [[ -f "$candidate" ]]; then
      printf '%s\n' "$candidate"
      return
    fi
  done
}

longbridge_query_auth_help() {
  cat >&2 <<EOF
Generate or refresh Longbridge Terminal auth inside the Docker-mounted home:
  docker run --rm -it \\
    -e HOME=${LONGBRIDGE_QUERY_HOME_CONTAINER} \\
    -v ${LONGBRIDGE_QUERY_HOME_HOST}:${LONGBRIDGE_QUERY_HOME_CONTAINER}:rw \\
    ${IMAGE_NAME} \\
    ${LONGBRIDGE_QUERY_COMMAND} auth login

Or with an auth code:
  docker run --rm -it \\
    -e HOME=${LONGBRIDGE_QUERY_HOME_CONTAINER} \\
    -v ${LONGBRIDGE_QUERY_HOME_HOST}:${LONGBRIDGE_QUERY_HOME_CONTAINER}:rw \\
    ${IMAGE_NAME} \\
    ${LONGBRIDGE_QUERY_COMMAND} auth login --auth-code '<CODE_FROM_OPEN_LONGBRIDGE_CONNECT>'

Then rerun ${0}.
EOF
}

backup_invalid_longbridge_query_auth() {
  local openapi_dir="${LONGBRIDGE_QUERY_HOME_HOST}/.longbridge/openapi"
  if [[ ! -d "$openapi_dir" ]]; then
    return
  fi

  local backup_dir="${LONGBRIDGE_QUERY_HOME_HOST}/.longbridge/openapi.invalid.$(date +%Y%m%d%H%M%S)"
  if mv "$openapi_dir" "$backup_dir"; then
    warn "Backed up invalid Longbridge CLI auth: ${openapi_dir} -> ${backup_dir}"
  else
    warn "Could not back up invalid Longbridge CLI auth: ${openapi_dir}"
  fi
}

detect_longbridge_terminal_version() {
  if [[ -n "${LONGBRIDGE_TERMINAL_VERSION:-}" ]]; then
    if [[ "$LONGBRIDGE_TERMINAL_VERSION" == v* ]]; then
      printf '%s\n' "$LONGBRIDGE_TERMINAL_VERSION"
    else
      printf 'v%s\n' "$LONGBRIDGE_TERMINAL_VERSION"
    fi
    return
  fi

  local command_name="${LONGBRIDGE_QUERY_COMMAND%% *}"
  local version_output=""
  if command -v "$command_name" >/dev/null 2>&1; then
    version_output="$("$command_name" --version 2>/dev/null || true)"
  fi
  if [[ "$version_output" =~ ([0-9]+[.][0-9]+[.][0-9]+) ]]; then
    printf 'v%s\n' "${BASH_REMATCH[1]}"
    return
  fi

  printf 'v0.24.0\n'
}

resolve_longbridge_query_source() {
  local candidates=()
  if [[ -n "${LONGBRIDGE_QUERY_HOME_SOURCE:-}" ]]; then
    candidates+=("$LONGBRIDGE_QUERY_HOME_SOURCE")
  else
    candidates+=("${HOME}/.longbridge")
    if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
      local sudo_home=""
      local passwd_entry=""
      passwd_entry="$(getent passwd "$SUDO_USER" 2>/dev/null || true)"
      if [[ -n "$passwd_entry" ]]; then
        sudo_home="${passwd_entry#*:*:*:*:*:}"
        sudo_home="${sudo_home%%:*}"
      fi
      if [[ -z "$sudo_home" && -d "/home/${SUDO_USER}" ]]; then
        sudo_home="/home/${SUDO_USER}"
      fi
      if [[ -z "$sudo_home" && -d "/Users/${SUDO_USER}" ]]; then
        sudo_home="/Users/${SUDO_USER}"
      fi
      if [[ -n "$sudo_home" ]]; then
        candidates+=("${sudo_home}/.longbridge")
      fi
    fi
  fi

  local candidate
  for candidate in "${candidates[@]}"; do
    if [[ -f "$candidate/openapi/cli-auth" ]]; then
      printf '%s\n' "$candidate"
      return
    fi
    if [[ -f "$candidate/.longbridge/openapi/cli-auth" ]]; then
      printf '%s\n' "$candidate/.longbridge"
      return
    fi
  done
}

longbridge_machine_id_mount_args() {
  local found=0
  if [[ -f /etc/machine-id ]]; then
    printf '%s\n' "-v" "/etc/machine-id:/etc/machine-id:ro"
    found=1
  fi
  if [[ -f /var/lib/dbus/machine-id ]]; then
    printf '%s\n' "-v" "/var/lib/dbus/machine-id:/var/lib/dbus/machine-id:ro"
    found=1
  fi
  if [[ "$found" == "0" ]]; then
    warn "Host machine-id file not found; host Longbridge CLI auth may not decrypt in Docker."
  fi
}

trap rollback_on_error EXIT

need_cmd git
need_cmd docker

LONGBRIDGE_TERMINAL_VERSION="$(detect_longbridge_terminal_version)"
log "Longbridge terminal image version: ${LONGBRIDGE_TERMINAL_VERSION}"

if [[ ! -f "$ENV_FILE" ]]; then
  die "Missing env file: ${ENV_FILE}. Create it first or run with ENV_FILE=/path/to/.env"
fi

LONG_BRIDGE_DOCKER_ARGS=()
LONG_BRIDGE_TOKEN_HOST_PATH="$(resolve_longbridge_token_path || true)"

mkdir -p "$LONGBRIDGE_QUERY_HOME_HOST"
chmod 700 "$LONGBRIDGE_QUERY_HOME_HOST" || true

LONG_BRIDGE_QUERY_MOUNT_ARGS=(
  -v "${LONGBRIDGE_QUERY_HOME_HOST}:${LONGBRIDGE_QUERY_HOME_CONTAINER}:rw"
)
case "$LONGBRIDGE_QUERY_AUTH_MODE" in
  auto|host)
    LONG_BRIDGE_QUERY_SOURCE_PATH="$(resolve_longbridge_query_source || true)"
    if [[ -n "$LONG_BRIDGE_QUERY_SOURCE_PATH" ]]; then
      LONG_BRIDGE_QUERY_SOURCE_PATH="$(cd "$LONG_BRIDGE_QUERY_SOURCE_PATH" && pwd -P)"
      LONG_BRIDGE_QUERY_SOURCE_HOME="$(dirname "$LONG_BRIDGE_QUERY_SOURCE_PATH")"
      LONG_BRIDGE_QUERY_HOME_EFFECTIVE_CONTAINER="$LONG_BRIDGE_QUERY_SOURCE_HOME"
      LONG_BRIDGE_QUERY_AUTH_MODE_EFFECTIVE="host"
      LONG_BRIDGE_QUERY_MOUNT_ARGS=(
        -v "${LONG_BRIDGE_QUERY_SOURCE_PATH}:${LONG_BRIDGE_QUERY_SOURCE_HOME}/.longbridge:rw"
      )
      while IFS= read -r arg; do
        LONG_BRIDGE_QUERY_MOUNT_ARGS+=("$arg")
      done < <(longbridge_machine_id_mount_args)
      log "Longbridge query auth mode: host"
      log "Longbridge query host auth: ${LONG_BRIDGE_QUERY_SOURCE_PATH}"
      log "Longbridge query Docker HOME: ${LONG_BRIDGE_QUERY_HOME_EFFECTIVE_CONTAINER}"
    elif [[ "$LONGBRIDGE_QUERY_AUTH_MODE" == "host" ]]; then
      die "LONGBRIDGE_QUERY_AUTH_MODE=host but host Longbridge CLI auth was not found. Set LONGBRIDGE_QUERY_HOME_SOURCE=/path/to/.longbridge"
    else
      log "Longbridge query auth mode: container"
      log "Longbridge query home will be mounted: ${LONGBRIDGE_QUERY_HOME_HOST} -> ${LONGBRIDGE_QUERY_HOME_CONTAINER}"
    fi
    ;;
  container)
    log "Longbridge query auth mode: container"
    log "Longbridge query home will be mounted: ${LONGBRIDGE_QUERY_HOME_HOST} -> ${LONGBRIDGE_QUERY_HOME_CONTAINER}"
    ;;
  *)
    die "Invalid LONGBRIDGE_QUERY_AUTH_MODE=${LONGBRIDGE_QUERY_AUTH_MODE}. Use auto, host, or container."
    ;;
esac

LONG_BRIDGE_QUERY_DOCKER_ARGS=(
  -e "HOME=${LONG_BRIDGE_QUERY_HOME_EFFECTIVE_CONTAINER}"
  -e "LONGBRIDGE_ENABLED=true"
  -e "LONGBRIDGE_QUERY_ENABLED=true"
  -e "LONGBRIDGE_QUERY_COMMAND=${LONGBRIDGE_QUERY_COMMAND}"
  -e "LONGBRIDGE_QUERY_HOME=${LONG_BRIDGE_QUERY_HOME_EFFECTIVE_CONTAINER}"
  "${LONG_BRIDGE_QUERY_MOUNT_ARGS[@]}"
)

if [[ -n "$LONG_BRIDGE_TOKEN_HOST_PATH" && -f "$LONG_BRIDGE_TOKEN_HOST_PATH" ]]; then
  LONG_BRIDGE_TOKEN_HOST_DIR="$(cd "$(dirname "$LONG_BRIDGE_TOKEN_HOST_PATH")" && pwd)"
  LONG_BRIDGE_TOKEN_NAME="$(basename "$LONG_BRIDGE_TOKEN_HOST_PATH")"
  LONG_BRIDGE_CONTAINER_TOKEN_PATH="${LONGBRIDGE_SECRET_CONTAINER_DIR}/${LONG_BRIDGE_TOKEN_NAME}"
  chmod 700 "$LONG_BRIDGE_TOKEN_HOST_DIR" || true
  chmod 600 "$LONG_BRIDGE_TOKEN_HOST_PATH" || true

  LONG_BRIDGE_DOCKER_ARGS+=(
    -e "LONGBRIDGE_ENABLED=true"
    -e "LONGBRIDGE_API_BASE=${LONGBRIDGE_API_BASE}"
    -e "LONGBRIDGE_OAUTH_TOKEN_PATH=${LONG_BRIDGE_CONTAINER_TOKEN_PATH}"
    -v "${LONG_BRIDGE_TOKEN_HOST_DIR}:${LONGBRIDGE_SECRET_CONTAINER_DIR}:ro"
  )
  log "Longbridge OAuth token will be mounted: ${LONG_BRIDGE_TOKEN_HOST_PATH} -> ${LONG_BRIDGE_CONTAINER_TOKEN_PATH}"
else
  warn "Longbridge OAuth token not found."
  warn "Expected one of:"
  warn "  ${LONGBRIDGE_SECRET_DIR}/${LONGBRIDGE_TOKEN_FILE}"
  warn "  ${HOME}/.longbridge/${LONGBRIDGE_TOKEN_FILE}"
  warn "  ${LONGBRIDGE_SECRET_DIR}/reveal-auth.json"
  warn "  ${HOME}/.longbridge/reveal-auth.json"
  warn "Or set LONGBRIDGE_HOST_TOKEN_PATH=/path/to/reveal-oauth.json"
  if truthy "${LONGBRIDGE_AUTH_REQUIRED:-false}"; then
    die "Longbridge OAuth token is required."
  fi
fi

LONG_BRIDGE_DOCKER_ARGS+=("${LONG_BRIDGE_QUERY_DOCKER_ARGS[@]}")

log "Pull latest code"
git pull "$PULL_MODE"

log "Build Docker image: ${IMAGE_NAME}"
if [[ "${NO_CACHE:-}" == "1" ]]; then
  docker build --no-cache --build-arg "LONGBRIDGE_TERMINAL_VERSION=${LONGBRIDGE_TERMINAL_VERSION}" -t "$IMAGE_NAME" .
else
  docker build --build-arg "LONGBRIDGE_TERMINAL_VERSION=${LONGBRIDGE_TERMINAL_VERSION}" -t "$IMAGE_NAME" .
fi

if truthy "$LONGBRIDGE_QUERY_REQUIRED"; then
  log "Longbridge query preflight: CLI version"
  docker run --rm "${LONG_BRIDGE_QUERY_DOCKER_ARGS[@]}" "$IMAGE_NAME" \
    "$LONGBRIDGE_QUERY_COMMAND" --version

  log "Longbridge query preflight: auth/API check"
  LONG_BRIDGE_CHECK_OUTPUT="$(docker run --rm "${LONG_BRIDGE_QUERY_DOCKER_ARGS[@]}" "$IMAGE_NAME" \
    "$LONGBRIDGE_QUERY_COMMAND" check --format json 2>&1)" || {
    printf '%s\n' "$LONG_BRIDGE_CHECK_OUTPUT" >&2
    longbridge_query_auth_help
    exit 1
  }
  printf '%s\n' "$LONG_BRIDGE_CHECK_OUTPUT"

  if [[ "$LONG_BRIDGE_CHECK_OUTPUT" != *'"token": "valid"'* ]]; then
    warn "Longbridge query auth is not valid inside Docker."
    if [[ "$LONG_BRIDGE_QUERY_AUTH_MODE_EFFECTIVE" == "host" ]]; then
      warn "Host Longbridge auth did not decrypt in Docker even with host machine-id mounted."
      warn "Rerun with LONGBRIDGE_QUERY_AUTH_MODE=container to use container-local auth instead."
    elif truthy "$LONGBRIDGE_QUERY_AUTH_AUTO_LOGIN" && [[ -t 0 && -t 1 ]]; then
      if [[ "$LONG_BRIDGE_CHECK_OUTPUT" == *"Failed to decrypt auth token"* ]]; then
        backup_invalid_longbridge_query_auth
      fi
      log "Start Longbridge auth login inside Docker-mounted home"
      docker run --rm -it "${LONG_BRIDGE_QUERY_DOCKER_ARGS[@]}" "$IMAGE_NAME" \
        "$LONGBRIDGE_QUERY_COMMAND" auth login

      log "Longbridge query preflight: auth/API recheck"
      LONG_BRIDGE_CHECK_OUTPUT="$(docker run --rm "${LONG_BRIDGE_QUERY_DOCKER_ARGS[@]}" "$IMAGE_NAME" \
        "$LONGBRIDGE_QUERY_COMMAND" check --format json 2>&1)" || {
        printf '%s\n' "$LONG_BRIDGE_CHECK_OUTPUT" >&2
        longbridge_query_auth_help
        exit 1
      }
      printf '%s\n' "$LONG_BRIDGE_CHECK_OUTPUT"
    fi

    if [[ "$LONG_BRIDGE_CHECK_OUTPUT" != *'"token": "valid"'* ]]; then
      longbridge_query_auth_help
      exit 1
    fi
  fi

  log "Longbridge query preflight: K-line smoke test ${LONGBRIDGE_SMOKE_SYMBOL}"
  if ! docker run --rm "${LONG_BRIDGE_QUERY_DOCKER_ARGS[@]}" "$IMAGE_NAME" \
    "$LONGBRIDGE_QUERY_COMMAND" kline "$LONGBRIDGE_SMOKE_SYMBOL" \
    --period day --count 5 --adjust none --format json >/dev/null; then
    die "Longbridge query K-line smoke test failed inside Docker."
  fi
fi

mkdir -p "$DATA_DIR"

if container_exists "$CONTAINER_NAME"; then
  OLD_CONTAINER="${CONTAINER_NAME}-previous-$(date +%Y%m%d%H%M%S)"
  log "Park old container: ${CONTAINER_NAME} -> ${OLD_CONTAINER}"
  docker rename "$CONTAINER_NAME" "$OLD_CONTAINER"
  docker stop "$OLD_CONTAINER" >/dev/null
else
  log "No existing container named ${CONTAINER_NAME}"
fi

log "Run new container"
docker run -d \
  --name "$CONTAINER_NAME" \
  --restart unless-stopped \
  --env-file "$ENV_FILE" \
  -e PORT="$APP_PORT" \
  -p "${HOST_PORT}:${APP_PORT}" \
  -v "${ROOT_DIR}/${DATA_DIR}:/app/data" \
  "${LONG_BRIDGE_DOCKER_ARGS[@]}" \
  "$IMAGE_NAME" >/dev/null

log "Container status"
docker ps --filter "name=^/${CONTAINER_NAME}$"

if command -v curl >/dev/null 2>&1; then
  log "Health check: ${HEALTH_URL}"
  for _ in {1..30}; do
    if curl -fsS "$HEALTH_URL" >/dev/null; then
      printf 'Health check passed.\n'
      if [[ -n "$OLD_CONTAINER" ]] && truthy "${REMOVE_OLD_CONTAINER:-1}"; then
        docker rm "$OLD_CONTAINER" >/dev/null 2>&1 || true
      fi
      trap - EXIT
      exit 0
    fi
    sleep 1
  done
  printf 'Health check failed. Recent logs:\n' >&2
else
  log "curl not found; printing recent logs"
fi

docker logs --tail 120 "$CONTAINER_NAME" >&2
exit 1
