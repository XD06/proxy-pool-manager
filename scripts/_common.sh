#!/usr/bin/env bash
# Shared helpers for Proxy Pool Manager Linux service scripts.

ppm_standalone_bin() {
  if [ -n "${ROOT:-}" ] && [ -x "$ROOT/proxy-pool-manager" ] && [ ! -d "$ROOT/proxy-pool-manager" ]; then
    printf '%s\n' "$ROOT/proxy-pool-manager"
    return 0
  fi
  return 1
}

ppm_find_project_binary() {
  local name="$1"
  if [ -x "$ROOT/bin/$name" ]; then
    printf '%s\n' "$ROOT/bin/$name"
    return 0
  fi
  if [ -x "$ROOT/proxycheck-api/$name" ]; then
    printf '%s\n' "$ROOT/proxycheck-api/$name"
    return 0
  fi
  return 1
}

ppm_any_python() {
  if [ -n "${ROOT:-}" ] && [ -x "$ROOT/.venv/bin/python" ]; then
    printf '%s\n' "$ROOT/.venv/bin/python"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return 0
  fi
  if command -v python >/dev/null 2>&1; then
    command -v python
    return 0
  fi
  return 1
}

ppm_runtime_python() {
  local candidates=()
  if [ -x "$ROOT/.venv/bin/python" ]; then
    candidates+=("$ROOT/.venv/bin/python")
  fi
  if command -v python3 >/dev/null 2>&1; then
    candidates+=("$(command -v python3)")
  fi
  if command -v python >/dev/null 2>&1; then
    candidates+=("$(command -v python)")
  fi

  local first_runnable=""
  local py=""
  for py in "${candidates[@]}"; do
    [ -x "$py" ] || continue
    if ! "$py" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      continue
    fi
    if [ -z "$first_runnable" ]; then
      first_runnable="$py"
    fi
    if "$py" -c 'import fastapi, uvicorn' >/dev/null 2>&1; then
      printf '%s\n' "$py"
      return 0
    fi
  done

  if [ -n "$first_runnable" ]; then
    echo "Python found at '$first_runnable', but required dependencies (fastapi, uvicorn) are missing. Run ./scripts/install-linux.sh or pip install -r requirements.txt." >&2
  else
    echo "No working Python 3.10+ installation found. Install Python 3.12+ or use the standalone Linux release archive." >&2
  fi
  return 1
}

ppm_read_config() {
  local key="$1"
  local default_value="$2"
  local py
  if py="$(ppm_any_python)"; then
    "$py" - "$ROOT/config/app.json" "$key" "$default_value" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
key, default = sys.argv[2], sys.argv[3]
if not path.exists():
    print(default)
    raise SystemExit(0)
try:
    data = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    data = {}
value = data.get(key) if isinstance(data, dict) else None
print(default if value in (None, "") else value)
PY
    return 0
  fi
  # Zero-Python fallback for standalone release packages on minimal VPS
  if [ -f "$ROOT/config/app.json" ]; then
    local val
    val="$(grep -E "\"${key}\"[[:space:]]*:" "$ROOT/config/app.json" | head -n 1 | sed -E 's/^[^:]*:[[:space:]]*"?([^",}]*)"?.*$/\1/' | tr -d '\r' || true)"
    if [ -n "$val" ] && [ "$val" != "null" ]; then
      printf '%s\n' "$val"
      return 0
    fi
  fi
  printf '%s\n' "$default_value"
}

ppm_probe_host() {
  local bind_host="$1"
  case "$bind_host" in
    ""|"0.0.0.0"|"*") printf '%s\n' "127.0.0.1" ;;
    "::") printf '%s\n' "[::1]" ;;
    *:*)
      case "$bind_host" in
        \[*\]) printf '%s\n' "$bind_host" ;;
        *) printf '[%s]\n' "$bind_host" ;;
      esac
      ;;
    *) printf '%s\n' "$bind_host" ;;
  esac
}

ppm_port_listening() {
  local host="$1"
  local port="$2"
  local py
  if py="$(ppm_any_python)"; then
    "$py" - "$host" "$port" <<'PY'
import socket
import sys

host = sys.argv[1].strip("[]")
port = int(sys.argv[2])
family = socket.AF_INET6 if ":" in host else socket.AF_INET
try:
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        raise SystemExit(0 if sock.connect_ex((host, port)) == 0 else 1)
except OSError:
    raise SystemExit(1)
PY
    return $?
  fi
  if command -v curl >/dev/null 2>&1; then
    curl --noproxy '*' -sS -o /dev/null --connect-timeout 1 --max-time 2 "http://${host}:${port}/api/auth/status" >/dev/null 2>&1
    return $?
  fi
  return 1
}

ppm_is_web_pid() {
  local pid="$1"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  local args
  args="$(ps -p "$pid" -o args= 2>/dev/null || true)"
  case "$args" in
    *python*main.py*|*python*main:app*|*uvicorn*main:app*|*"$ROOT/proxy-pool-manager"*|*./proxy-pool-manager*) return 0 ;;
    *) return 1 ;;
  esac
}

ppm_find_web_pids() {
  local pids=()
  local pid
  if [ -f "$ROOT/tmp/server.pid" ]; then
    pid="$(tr -d '[:space:]' < "$ROOT/tmp/server.pid" || true)"
    if [[ "$pid" =~ ^[0-9]+$ ]] && ppm_is_web_pid "$pid"; then
      pids+=("$pid")
    fi
  fi
  if command -v pgrep >/dev/null 2>&1; then
    local pattern
    for pattern in "$ROOT/main.py" "$ROOT/proxy-pool-manager"; do
      while IFS= read -r pid; do
        [ -n "$pid" ] || continue
        [ "$pid" = "$$" ] && continue
        if ppm_is_web_pid "$pid"; then
          local seen=0 existing
          for existing in "${pids[@]:-}"; do
            if [ "$existing" = "$pid" ]; then
              seen=1
              break
            fi
          done
          [ "$seen" -eq 0 ] && pids+=("$pid")
        fi
      done < <(pgrep -f "$pattern" || true)
    done
  fi
  if [ "${#pids[@]}" -gt 0 ]; then
    printf '%s\n' "${pids[@]}"
  fi
}

ppm_probe_web() {
  local probe_host="$1"
  local port="$2"
  local py
  if py="$(ppm_any_python)"; then
    "$py" - "$probe_host" "$port" <<'PY'
import json
import sys
import urllib.error
import urllib.request

host, port = sys.argv[1], sys.argv[2]
base = f"http://{host}:{port}"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def fetch(path: str):
    req = urllib.request.Request(f"{base}{path}", method="GET")
    try:
        with opener.open(req, timeout=2.5) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, body
    except Exception:
        return None, ""

code, body = fetch("/api/status")
if code == 200:
    try:
        data = json.loads(body)
        if isinstance(data, dict) and "expected_ports" in data:
            print("READY")
            print(body)
            raise SystemExit(0)
    except Exception:
        pass
    print("FOREIGN")
    raise SystemExit(2)

if code == 401:
    acode, abody = fetch("/api/auth/status")
    if acode == 200:
        try:
            adata = json.loads(abody)
            if isinstance(adata, dict) and "enabled" in adata:
                print("AUTH")
                print(abody)
                raise SystemExit(0)
        except Exception:
            pass
raise SystemExit(1)
PY
    return $?
  fi
  if command -v curl >/dev/null 2>&1; then
    local base="http://${probe_host}:${port}"
    local tmp_body
    tmp_body="$(mktemp)"
    local code
    code="$(curl --noproxy '*' -sS -o "$tmp_body" -w '%{http_code}' --connect-timeout 2 --max-time 3 "$base/api/status" 2>/dev/null || echo 000)"
    if [ "$code" = "200" ] && grep -q '"expected_ports"' "$tmp_body" 2>/dev/null; then
      printf 'READY\n'
      cat "$tmp_body"
      rm -f "$tmp_body"
      return 0
    fi
    if [ "$code" = "401" ]; then
      code="$(curl --noproxy '*' -sS -o "$tmp_body" -w '%{http_code}' --connect-timeout 2 --max-time 3 "$base/api/auth/status" 2>/dev/null || echo 000)"
      if [ "$code" = "200" ] && grep -q '"enabled"' "$tmp_body" 2>/dev/null; then
        printf 'AUTH\n'
        cat "$tmp_body"
        rm -f "$tmp_body"
        return 0
      fi
    fi
    rm -f "$tmp_body"
  fi
  return 1
}

ppm_stop_pids_gracefully() {
  local signal_mode="${1:-TERM}"
  shift
  local pids=("$@")
  [ "${#pids[@]}" -gt 0 ] || return 0

  local pid
  for pid in "${pids[@]}"; do
    kill -"$signal_mode" "$pid" 2>/dev/null || true
  done

  local i still_alive
  for i in $(seq 1 25); do
    still_alive=0
    for pid in "${pids[@]}"; do
      if kill -0 "$pid" 2>/dev/null; then
        still_alive=1
        break
      fi
    done
    [ "$still_alive" -eq 0 ] && return 0
    sleep 0.2
  done

  for pid in "${pids[@]}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
  sleep 0.2
}

ppm_print_log_tail() {
  local err_log="$ROOT/tmp/server.err.log"
  local out_log="$ROOT/tmp/server.out.log"
  if [ -s "$err_log" ]; then
    echo "--- server.err.log ---" >&2
    tail -n 30 "$err_log" >&2 || true
  elif [ -s "$out_log" ]; then
    echo "--- server.out.log ---" >&2
    tail -n 30 "$out_log" >&2 || true
  fi
}
