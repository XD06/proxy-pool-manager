#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# shellcheck source=_common.sh
. "$ROOT/scripts/_common.sh"

CLI_HOST=""
CLI_PORT=""
CLI_PROXY_LISTEN_HOST=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --host)
      CLI_HOST="${2:-}"
      shift 2
      ;;
    --port)
      CLI_PORT="${2:-}"
      shift 2
      ;;
    --proxy-listen)
      CLI_PROXY_LISTEN_HOST="${2:-}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--host HOST] [--port PORT] [--proxy-listen HOST]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

mkdir -p tmp

HOST="${CLI_HOST:-${PPM_HOST:-$(ppm_read_config host 127.0.0.1)}}"
PORT="${CLI_PORT:-${PPM_PORT:-$(ppm_read_config port 9000)}}"
PROXY_LISTEN_HOST="${CLI_PROXY_LISTEN_HOST:-${PPM_PROXY_LISTEN_HOST:-$(ppm_read_config proxy_listen_host 127.0.0.1)}}"
PROBE_HOST="$(ppm_probe_host "$HOST")"

if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "Invalid port: $PORT (expected 1-65535)" >&2
  exit 1
fi

EXISTING_PIDS=()
while IFS= read -r _pid; do
  [ -n "$_pid" ] && EXISTING_PIDS+=("$_pid")
done < <(ppm_find_web_pids)

if ppm_port_listening "$PROBE_HOST" "$PORT"; then
  if ppm_probe_web "$PROBE_HOST" "$PORT" >/dev/null 2>&1; then
    if [ "${#EXISTING_PIDS[@]}" -gt 0 ]; then
      printf '%s\n' "${EXISTING_PIDS[0]}" > tmp/server.pid
    fi
    echo "Proxy Pool Manager is already listening on http://${PROBE_HOST}:${PORT} (pid ${EXISTING_PIDS[*]:-unknown})."
    exit 0
  fi
  echo "Port $PORT is already in use by another process on ${PROBE_HOST}." >&2
  exit 1
fi

if [ "${#EXISTING_PIDS[@]}" -gt 0 ]; then
  echo "Proxy Pool Manager is already running (pid ${EXISTING_PIDS[*]}). Run ./scripts/stop-service.sh first." >&2
  exit 1
fi

rm -f tmp/server.pid

if [ -n "$CLI_HOST" ]; then
  export PPM_HOST="$HOST"
fi
if [ -n "$CLI_PORT" ]; then
  export PPM_PORT="$PORT"
fi
if [ -n "$CLI_PROXY_LISTEN_HOST" ]; then
  export PPM_PROXY_LISTEN_HOST="$PROXY_LISTEN_HOST"
fi

# Raise soft open-file limit when permitted (prevents FD exhaustion on low-spec VPS)
ulimit -n 65535 2>/dev/null || ulimit -n 8192 2>/dev/null || true

if STANDALONE_BIN="$(ppm_standalone_bin)"; then
  nohup "$STANDALONE_BIN" > tmp/server.out.log 2> tmp/server.err.log &
else
  PYTHON_BIN="$(ppm_runtime_python)"
  nohup "$PYTHON_BIN" "$ROOT/main.py" > tmp/server.out.log 2> tmp/server.err.log &
fi
PID=$!
printf '%s\n' "$PID" > tmp/server.pid

READY_OUT=""
for _ in $(seq 1 50); do
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f tmp/server.pid
    echo "Proxy Pool Manager exited prematurely." >&2
    ppm_print_log_tail
    exit 1
  fi
  if READY_OUT="$(ppm_probe_web "$PROBE_HOST" "$PORT" 2>/dev/null)"; then
    break
  fi
  READY_OUT=""
  sleep 0.3
done

if [ -z "$READY_OUT" ]; then
  ppm_stop_pids_gracefully TERM "$PID"
  rm -f tmp/server.pid
  echo "Proxy Pool Manager did not become ready within 15s on http://${PROBE_HOST}:${PORT}." >&2
  ppm_print_log_tail
  exit 1
fi

echo "Started Proxy Pool Manager: http://${HOST}:${PORT}"
if [ "$PROBE_HOST" != "$HOST" ]; then
  echo "Local access URL: http://${PROBE_HOST}:${PORT}"
fi
echo "Proxy listen host: ${PROXY_LISTEN_HOST}"
KIND="$(printf '%s\n' "$READY_OUT" | head -n 1)"
BODY="$(printf '%s\n' "$READY_OUT" | tail -n +2)"
if [ "$KIND" = "AUTH" ]; then
  echo "Authentication enabled (admin_key set); /api/status requires login."
fi
echo "$BODY"
