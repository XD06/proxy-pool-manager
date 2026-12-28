#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# shellcheck source=_common.sh
. "$ROOT/scripts/_common.sh"

OK=0
WARN=0
FAIL=0

pass() { OK=$((OK + 1)); printf '[OK]   %s\n' "$*"; }
warn() { WARN=$((WARN + 1)); printf '[WARN] %s\n' "$*"; }
fail() { FAIL=$((FAIL + 1)); printf '[FAIL] %s\n' "$*"; }

echo "=== Proxy Pool Manager doctor (Linux) ==="
echo "root: $ROOT"

if STANDALONE_BIN="$(ppm_standalone_bin)"; then
  pass "standalone runtime: $STANDALONE_BIN"
else
  if command -v python3 >/dev/null 2>&1; then
    pass "python3: $(command -v python3)"
  else
    fail "python3 not found"
  fi
  if [ -x ".venv/bin/python" ]; then
    pass "venv python: .venv/bin/python"
  else
    warn "venv python not found; run ./scripts/install-linux.sh"
  fi
  if [ -f requirements.txt ]; then
    pass "requirements.txt exists"
  else
    fail "requirements.txt missing"
  fi
fi

if [ -r /proc/meminfo ]; then
  MEM_MIB="$(awk '/^MemTotal:/ { printf "%d", $2 / 1024; exit }' /proc/meminfo)"
  SWAP_MIB="$(awk '/^SwapTotal:/ { printf "%d", $2 / 1024; exit }' /proc/meminfo)"
  NOFILE="$(ulimit -n 2>/dev/null || echo 0)"
  echo "system: ram=${MEM_MIB}MiB swap=${SWAP_MIB}MiB ulimit_n=${NOFILE}"
  if [ "${MEM_MIB:-0}" -le 640 ] && [ "${SWAP_MIB:-0}" -lt 256 ]; then
    warn "low RAM (${MEM_MIB}MiB) with minimal swap (${SWAP_MIB}MiB); recommend adding 512M-1G swap and performance_profile=ultra_low"
  fi
  if [[ "$NOFILE" =~ ^[0-9]+$ ]] && [ "$NOFILE" -lt 4096 ]; then
    warn "ulimit -n is ${NOFILE} (<4096); systemd install sets LimitNOFILE=65535 automatically"
  fi
fi

if [ -f config/app.json ]; then
  pass "config/app.json exists"
else
  warn "config/app.json missing; run ./scripts/install-linux.sh"
fi

PORT="$(ppm_read_config port 9000)"
HOST="$(ppm_read_config host 127.0.0.1)"
PROBE_HOST="$(ppm_probe_host "$HOST")"
PROXY_LISTEN_HOST="$(ppm_read_config proxy_listen_host 127.0.0.1)"
CLASH_API_ADDR="$(ppm_read_config clash_api_addr 127.0.0.1:9090)"
PROFILE="$(ppm_read_config performance_profile normal)"
echo "config: host=$HOST port=$PORT proxy_listen_host=$PROXY_LISTEN_HOST clash_api_addr=$CLASH_API_ADDR profile=$PROFILE"

if [ -x bin/sing-box ]; then
  pass "sing-box executable: bin/sing-box"
  bin/sing-box version | head -n 1 || warn "sing-box version failed"
else
  warn "bin/sing-box missing or not executable"
fi

if PR_BIN="$(ppm_find_project_binary pool-router)"; then
  pass "pool-router executable: $PR_BIN"
else
  warn "pool-router binary missing (node pools unavailable)"
fi

if PC_BIN="$(ppm_find_project_binary proxycheck)"; then
  pass "proxycheck executable: $PC_BIN"
else
  warn "proxycheck binary missing (AI connectivity check unavailable)"
fi

if [ -f tmp/server.pid ] && kill -0 "$(cat tmp/server.pid)" 2>/dev/null; then
  pass "web pid file running: $(cat tmp/server.pid)"
else
  warn "web service not running by tmp/server.pid"
fi

if PROBE_OUT="$(ppm_probe_web "$PROBE_HOST" "$PORT" 2>/dev/null)"; then
  KIND="$(printf '%s\n' "$PROBE_OUT" | head -n 1)"
  BODY="$(printf '%s\n' "$PROBE_OUT" | tail -n +2)"
  if [ "$KIND" = "AUTH" ]; then
    pass "web API reachable (authentication enabled): http://${PROBE_HOST}:${PORT}"
  else
    pass "web API reachable: http://${PROBE_HOST}:${PORT}/api/status"
    PY_BIN="$(ppm_any_python || true)"
    if [ -n "$PY_BIN" ]; then
      "$PY_BIN" - "$BODY" <<'PY' || true
import json, sys
data = json.loads(sys.argv[1])
running = data.get("running")
ready = data.get("ready")
expected = data.get("expected_ports") or []
listening = data.get("listening_ports") or []
missing = sorted(set(expected) - set(listening))
print(f"status: running={running} ready={ready} listening={len(listening)}/{len(expected)}")
if missing:
    print("missing ports:", ",".join(map(str, missing[:20])))
PY
    fi
  fi
else
  warn "web API not reachable on http://${PROBE_HOST}:${PORT}"
fi

CONFIG_PATH="$ROOT/config/sing-box.json"
if command -v pgrep >/dev/null 2>&1; then
  if pgrep -f "sing-box.*$CONFIG_PATH" >/dev/null 2>&1; then
    pass "project sing-box process found"
  else
    warn "project sing-box process not found"
  fi
else
  warn "pgrep not found; skip sing-box process check"
fi

echo "=== Summary: ok=$OK warn=$WARN fail=$FAIL ==="
if [ "$FAIL" -gt 0 ]; then
  exit 1
fi
