#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# shellcheck source=_common.sh
. "$ROOT/scripts/_common.sh"

CLI_PORT=""
KEEP_ENGINE=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --port)
      CLI_PORT="${2:-}"
      shift 2
      ;;
    --keep-engine)
      KEEP_ENGINE=1
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--port PORT] [--keep-engine]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

HOST="${PPM_HOST:-$(ppm_read_config host 127.0.0.1)}"
PORT="${CLI_PORT:-${PPM_PORT:-$(ppm_read_config port 9000)}}"
PROBE_HOST="$(ppm_probe_host "$HOST")"

WEB_PIDS=()
while IFS= read -r _pid; do
  [ -n "$_pid" ] && WEB_PIDS+=("$_pid")
done < <(ppm_find_web_pids)

if [ "${#WEB_PIDS[@]}" -gt 0 ]; then
  if [ "$KEEP_ENGINE" -eq 1 ]; then
    # Use SIGKILL so FastAPI lifespan shutdown does not tear down running sing-box/pool-router.
    ppm_stop_pids_gracefully KILL "${WEB_PIDS[@]}"
  else
    ppm_stop_pids_gracefully TERM "${WEB_PIDS[@]}"
  fi
  echo "Stopped Web service on port ${PORT} (pid ${WEB_PIDS[*]})."
else
  echo "Web service on port ${PORT} is not running."
fi

rm -f tmp/server.pid

CONFIG_DIR="$ROOT/config"
if command -v pgrep >/dev/null 2>&1; then
  if [ "$KEEP_ENGINE" -eq 1 ]; then
    TEST_PIDS=()
    while IFS= read -r _pid; do
      [ -n "$_pid" ] && TEST_PIDS+=("$_pid")
    done < <(pgrep -f "sing-box.*$CONFIG_DIR/sing-box-test.json" || true)
    if [ "${#TEST_PIDS[@]}" -gt 0 ]; then
      ppm_stop_pids_gracefully TERM "${TEST_PIDS[@]}"
      echo "Stopped temporary test sing-box (pid ${TEST_PIDS[*]})."
    fi
    echo "Kept running proxy engine processes (--keep-engine)."
  else
    ROUTER_PIDS=()
    while IFS= read -r _pid; do
      [ -n "$_pid" ] && ROUTER_PIDS+=("$_pid")
    done < <(pgrep -f "pool-router.*$CONFIG_DIR/pool-router.json" || true)
    if [ "${#ROUTER_PIDS[@]}" -gt 0 ]; then
      ppm_stop_pids_gracefully TERM "${ROUTER_PIDS[@]}"
      echo "Stopped project pool-router (pid ${ROUTER_PIDS[*]})."
    fi
    ENGINE_PIDS=()
    while IFS= read -r _pid; do
      [ -n "$_pid" ] && ENGINE_PIDS+=("$_pid")
    done < <(pgrep -f "sing-box.*$CONFIG_DIR/" || true)
    if [ "${#ENGINE_PIDS[@]}" -gt 0 ]; then
      ppm_stop_pids_gracefully TERM "${ENGINE_PIDS[@]}"
      echo "Stopped project sing-box (pid ${ENGINE_PIDS[*]})."
    fi
  fi
fi

if [ "${#WEB_PIDS[@]}" -gt 0 ]; then
  for _ in $(seq 1 25); do
    if ! ppm_port_listening "$PROBE_HOST" "$PORT"; then
      break
    fi
    sleep 0.2
  done
fi
