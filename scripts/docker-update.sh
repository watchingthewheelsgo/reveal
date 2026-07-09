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

OLD_CONTAINER=""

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

trap rollback_on_error EXIT

need_cmd git
need_cmd docker

if [[ ! -f "$ENV_FILE" ]]; then
  die "Missing env file: ${ENV_FILE}. Create it first or run with ENV_FILE=/path/to/.env"
fi

LONG_BRIDGE_DOCKER_ARGS=()
LONG_BRIDGE_TOKEN_HOST_PATH="$(resolve_longbridge_token_path || true)"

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

log "Pull latest code"
git pull "$PULL_MODE"

log "Build Docker image: ${IMAGE_NAME}"
if [[ "${NO_CACHE:-}" == "1" ]]; then
  docker build --no-cache -t "$IMAGE_NAME" .
else
  docker build -t "$IMAGE_NAME" .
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
