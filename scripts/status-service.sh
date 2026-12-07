#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# shellcheck source=_common.sh
. "$ROOT/scripts/_common.sh"

CLI_PORT=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --port)
      CLI_PORT="${2:-}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--port PORT]"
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

echo "Web service:"
if [ -f tmp/server.pid ]; then
  PID_FILE_VAL="$(tr -d '[:space:]' < tmp/server.pid || true)"
  if [ -n "$PID_FILE_VAL" ] && kill -0 "$PID_FILE_VAL" 2>/dev/null; then
    echo "  pid file: $PID_FILE_VAL (running)"
  else
    echo "  pid file: ${PID_FILE_VAL:-empty} (stale)"
  fi
fi

WEB_PIDS=()
while IFS= read -r _pid; do
  [ -n "$_pid" ] && WEB_PIDS+=("$_pid")
done < <(ppm_find_web_pids)

if ppm_port_listening "$PROBE_HOST" "$PORT"; then
  echo "  listening on ${HOST}:${PORT} (pid ${WEB_PIDS[*]:-unknown})"
  if probe_out="$(ppm_probe_web "$PROBE_HOST" "$PORT" 2>/dev/null)"; then
    KIND="$(printf '%s\n' "$probe_out" | head -n 1)"
    BODY="$(printf '%s\n' "$probe_out" | tail -n +2)"
    if [ "$KIND" = "AUTH" ]; then
      echo "  API reachable (authentication enabled; /api/status requires login)"
    fi
    echo "$BODY"
  else
    echo "  API status probe failed or non-Proxy-Pool-Manager response"
  fi
elif [ "${#WEB_PIDS[@]}" -gt 0 ]; then
  echo "  process running (pid ${WEB_PIDS[*]}), not listening on port ${PORT}"
else
  echo "  not running"
fi

echo
echo "Project sing-box:"
CONFIG_PATH="$ROOT/config/sing-box.json"
if command -v pgrep >/dev/null 2>&1; then
  pgrep -af "sing-box.*$CONFIG_PATH" || echo "  not running"
else
  echo "  pgrep not available"
fi

echo
echo "Project pool-router:"
ROUTER_CONFIG="$ROOT/config/pool-router.json"
if command -v pgrep >/dev/null 2>&1; then
  pgrep -af "pool-router.*$ROUTER_CONFIG" || echo "  not running"
else
  echo "  pgrep not available"
fi
