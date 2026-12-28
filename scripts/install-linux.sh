#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="${SERVICE_NAME:-proxy-pool-manager}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=_common.sh
. "$ROOT/scripts/_common.sh"

VERSION=""
SING_BOX_ARCHIVE=""
INSTALL_SYSTEMD=0
START_SERVICE=0
HOST_VALUE="${PPM_HOST:-127.0.0.1}"
PORT_VALUE="${PPM_PORT:-9100}"
PROXY_LISTEN_HOST_VALUE="${PPM_PROXY_LISTEN_HOST:-0.0.0.0}"
PROXY_PUBLIC_HOST_VALUE="${PPM_PROXY_PUBLIC_HOST:-}"
CLASH_API_ADDR_VALUE="${PPM_CLASH_API_ADDR:-127.0.0.1:9090}"
DOMAIN_RESOLVE_STRATEGY_VALUE="${PPM_DOMAIN_RESOLVE_STRATEGY:-ipv4_only}"
PROFILE_VALUE="${PPM_PERFORMANCE_PROFILE:-auto}"
ADMIN_KEY_VALUE="${PPM_ADMIN_KEY:-}"
GENERATE_ADMIN_KEY=0
SERVICE_USER="${SERVICE_USER:-${SUDO_USER:-}}"
FORCED_CONFIG_KEYS=()

usage() {
  cat <<EOF
Usage: bash scripts/install-linux.sh [options] [sing-box-version]

Options:
  --systemd                 Register and enable a systemd service (with LimitNOFILE=65535).
  --start                   Start or restart the service after installation.
  --user USER               User for the systemd service. Default: sudo user or root.
  --host HOST               Web listen host. Default: ${HOST_VALUE} (use 127.0.0.1 behind Nginx/Caddy).
  --port PORT               Web port. Default: ${PORT_VALUE}
  --proxy-listen HOST       Proxy inbound listen host. Default: ${PROXY_LISTEN_HOST_VALUE}
  --proxy-public HOST       Public proxy host shown in links (VPS IP or domain).
  --clash-api ADDR          Clash API listen address. Default: ${CLASH_API_ADDR_VALUE}
  --domain-strategy VAL     sing-box domain resolve strategy. Default: ${DOMAIN_RESOLVE_STRATEGY_VALUE}
  --profile MODE            Performance profile: auto | normal | low | ultra_low.
                            'auto' selects ultra_low when RAM <= 768 MiB, low when <= 1536 MiB.
  --admin-key KEY           Set Web console admin_key in config/app.json.
  --generate-admin-key      Auto-generate a random 32-char admin_key if unset.
  --sing-box-archive PATH   Install sing-box from a local .tar.gz archive (offline install).
  -h, --help                Show this help.

Examples:
  # Standard VPS with systemd (reverse proxy on 127.0.0.1:9100)
  sudo bash scripts/install-linux.sh --systemd --start

  # Ultra-low-spec VPS (256MB-512MB RAM, no Docker, no Go)
  sudo bash scripts/install-linux.sh --systemd --start --profile ultra_low --generate-admin-key
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --systemd|--service)
      INSTALL_SYSTEMD=1
      shift
      ;;
    --start)
      START_SERVICE=1
      shift
      ;;
    --user)
      SERVICE_USER="${2:-}"
      shift 2
      ;;
    --host)
      HOST_VALUE="${2:-}"
      FORCED_CONFIG_KEYS+=("host")
      shift 2
      ;;
    --port)
      PORT_VALUE="${2:-}"
      FORCED_CONFIG_KEYS+=("port")
      shift 2
      ;;
    --proxy-listen)
      PROXY_LISTEN_HOST_VALUE="${2:-}"
      FORCED_CONFIG_KEYS+=("proxy_listen_host")
      shift 2
      ;;
    --proxy-public)
      PROXY_PUBLIC_HOST_VALUE="${2:-}"
      FORCED_CONFIG_KEYS+=("proxy_public_host")
      shift 2
      ;;
    --clash-api)
      CLASH_API_ADDR_VALUE="${2:-}"
      FORCED_CONFIG_KEYS+=("clash_api_addr")
      shift 2
      ;;
    --domain-strategy)
      DOMAIN_RESOLVE_STRATEGY_VALUE="${2:-}"
      FORCED_CONFIG_KEYS+=("domain_resolve_strategy")
      shift 2
      ;;
    --profile)
      PROFILE_VALUE="${2:-auto}"
      FORCED_CONFIG_KEYS+=("performance_profile")
      shift 2
      ;;
    --admin-key)
      ADMIN_KEY_VALUE="${2:-}"
      FORCED_CONFIG_KEYS+=("admin_key")
      shift 2
      ;;
    --generate-admin-key)
      GENERATE_ADMIN_KEY=1
      shift
      ;;
    --sing-box-archive)
      SING_BOX_ARCHIVE="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      VERSION="$1"
      shift
      ;;
  esac
done

if [ "$INSTALL_SYSTEMD" -eq 1 ] && [ "${EUID}" -ne 0 ]; then
  echo "systemd install requires root. Run: sudo bash scripts/install-linux.sh --systemd --start" >&2
  exit 1
fi

if [ -z "$SERVICE_USER" ] || [ "$SERVICE_USER" = "root" ]; then
  SERVICE_USER="$(logname 2>/dev/null || echo root)"
fi

detect_mem_mib() {
  if [ -r /proc/meminfo ]; then
    awk '/^MemTotal:/ { printf "%d\n", $2 / 1024; exit }' /proc/meminfo
  else
    echo 2048
  fi
}

MEM_MIB="$(detect_mem_mib)"
if [ "$PROFILE_VALUE" = "auto" ]; then
  if [ "$MEM_MIB" -le 768 ]; then
    PROFILE_VALUE="ultra_low"
    echo "Detected low RAM (${MEM_MIB} MiB); auto-selecting performance_profile=ultra_low (GOMEMLIMIT=96MiB)."
  elif [ "$MEM_MIB" -le 1536 ]; then
    PROFILE_VALUE="low"
    echo "Detected modest RAM (${MEM_MIB} MiB); auto-selecting performance_profile=low (GOMEMLIMIT=192MiB)."
  else
    PROFILE_VALUE="normal"
  fi
fi

if [ "$GENERATE_ADMIN_KEY" -eq 1 ] && [ -z "$ADMIN_KEY_VALUE" ]; then
  if command -v openssl >/dev/null 2>&1; then
    ADMIN_KEY_VALUE="$(openssl rand -hex 16)"
  elif command -v python3 >/dev/null 2>&1; then
    ADMIN_KEY_VALUE="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
  else
    ADMIN_KEY_VALUE="$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
  fi
  FORCED_CONFIG_KEYS+=("admin_key")
fi

cd "$ROOT"
mkdir -p bin config tmp

STANDALONE_BIN=""
if STANDALONE_BIN="$(ppm_standalone_bin)"; then
  echo "Standalone binary detected ($STANDALONE_BIN); skipping Python virtualenv setup."
else
  if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required (or use a standalone Linux release archive)." >&2
    exit 1
  fi
  if [ ! -x ".venv/bin/python" ]; then
    python3 -m venv .venv
  fi
  # On low-RAM VPS, --no-cache-dir avoids wasting tempfs/RAM during pip install
  ".venv/bin/python" -m pip install --no-cache-dir --upgrade pip
  ".venv/bin/python" -m pip install --no-cache-dir -r requirements.txt
fi

if EXISTING_PC="$(ppm_find_project_binary proxycheck)"; then
  echo "proxycheck binary already exists at $EXISTING_PC, skipping build"
elif [ -f proxycheck-api/go.mod ] && command -v go >/dev/null 2>&1; then
  echo "Building proxycheck binary into bin/proxycheck..."
  (cd proxycheck-api && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o "$ROOT/bin/proxycheck" ./cmd/proxycheck)
  chmod +x bin/proxycheck
else
  echo "Warning: prebuilt proxycheck not found and Go is not installed; local AI connectivity check will be unavailable." >&2
fi

if EXISTING_PR="$(ppm_find_project_binary pool-router)"; then
  echo "pool-router binary already exists at $EXISTING_PR, skipping build"
elif [ -f proxycheck-api/go.mod ] && command -v go >/dev/null 2>&1; then
  echo "Building pool-router binary into bin/pool-router..."
  (cd proxycheck-api && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o "$ROOT/bin/pool-router" ./cmd/pool-router)
  chmod +x bin/pool-router
else
  echo "Warning: prebuilt pool-router not found and Go is not installed; node pools will be unavailable." >&2
  echo "Tip: use the prebuilt non-Docker Linux release tarball so no Go compiler is needed on this VPS." >&2
fi

latest_sing_box_version() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL https://api.github.com/repos/SagerNet/sing-box/releases/latest \
      | sed -n 's/.*"tag_name":[[:space:]]*"v\?\([^"]*\)".*/\1/p' | head -n 1
  fi
}

if [ -z "$VERSION" ]; then
  VERSION="$(latest_sing_box_version || true)"
fi
VERSION="${VERSION:-1.14.8}"

if [ -x bin/sing-box ] && [ -z "$SING_BOX_ARCHIVE" ]; then
  echo "sing-box binary already exists at bin/sing-box, skipping download"
else
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64|amd64) ASSET_ARCH="amd64" ;;
    aarch64|arm64) ASSET_ARCH="arm64" ;;
    *)
      echo "Unsupported Linux architecture: $ARCH" >&2
      exit 1
      ;;
  esac

  ASSET="sing-box-${VERSION}-linux-${ASSET_ARCH}.tar.gz"
  ARCHIVE="${SING_BOX_ARCHIVE:-tmp/${ASSET}}"
  EXTRACT_DIR="tmp/sing-box-${VERSION}-linux-${ASSET_ARCH}"

  if [ ! -f "$ARCHIVE" ]; then
    URL="https://github.com/SagerNet/sing-box/releases/download/v${VERSION}/${ASSET}"
    if command -v curl >/dev/null 2>&1; then
      curl -fL "$URL" -o "$ARCHIVE"
    elif command -v wget >/dev/null 2>&1; then
      wget -O "$ARCHIVE" "$URL"
    else
      echo "curl or wget is required to download sing-box (or pass --sing-box-archive PATH)" >&2
      exit 1
    fi
  fi

  rm -rf "$EXTRACT_DIR"
  mkdir -p "$EXTRACT_DIR"
  tar -xzf "$ARCHIVE" -C "$EXTRACT_DIR"

  BINARY="$(find "$EXTRACT_DIR" -type f -name sing-box | head -n 1)"
  if [ -z "$BINARY" ]; then
    echo "sing-box binary not found in $ARCHIVE" >&2
    exit 1
  fi

  cp "$BINARY" bin/sing-box
  chmod +x bin/sing-box
  rm -rf "$EXTRACT_DIR"
fi

CONFIG_PY="$(ppm_any_python || true)"
if [ -n "$CONFIG_PY" ]; then
  "$CONFIG_PY" - "$HOST_VALUE" "$PORT_VALUE" "$PROXY_LISTEN_HOST_VALUE" "$PROXY_PUBLIC_HOST_VALUE" "$CLASH_API_ADDR_VALUE" "$DOMAIN_RESOLVE_STRATEGY_VALUE" "$PROFILE_VALUE" "$ADMIN_KEY_VALUE" "${FORCED_CONFIG_KEYS[*]}" <<'PY'
import json
import sys
from pathlib import Path

keys = [
    "host",
    "port",
    "proxy_listen_host",
    "proxy_public_host",
    "clash_api_addr",
    "domain_resolve_strategy",
    "performance_profile",
    "admin_key",
]
values = dict(zip(keys, sys.argv[1:9]))
forced = set((sys.argv[9] if len(sys.argv) > 9 else "").split())
values["port"] = int(values["port"])
path = Path("config/app.json")
try:
    data = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    data = {}
new_file = not path.exists()
for key, value in values.items():
    if key == "admin_key" and not value and key in data:
        continue
    if new_file or key in forced or key not in data or data[key] in ("", None):
        data[key] = value
if values["performance_profile"] == "ultra_low":
    data.setdefault("go_memlimit", "96MiB")
    data.setdefault("go_gc", 50)
elif values["performance_profile"] == "low":
    data.setdefault("go_memlimit", "192MiB")
    data.setdefault("go_gc", 75)
path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
elif [ ! -f config/app.json ]; then
  cat > config/app.json <<EOF
{
  "host": "${HOST_VALUE}",
  "port": ${PORT_VALUE},
  "proxy_listen_host": "${PROXY_LISTEN_HOST_VALUE}",
  "proxy_public_host": "${PROXY_PUBLIC_HOST_VALUE}",
  "clash_api_addr": "${CLASH_API_ADDR_VALUE}",
  "domain_resolve_strategy": "${DOMAIN_RESOLVE_STRATEGY_VALUE}",
  "performance_profile": "${PROFILE_VALUE}",
  "admin_key": "${ADMIN_KEY_VALUE}"
}
EOF
fi

if [ "$INSTALL_SYSTEMD" -eq 1 ]; then
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl is not available; cannot install systemd service" >&2
    exit 1
  fi

  chown -R "${SERVICE_USER}:${SERVICE_USER}" "$ROOT"
  SERVICE_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
  EXEC_CMD="${STANDALONE_BIN:-${ROOT}/.venv/bin/python main.py}"
  EXTRA_ENV=""
  if [ "$PROFILE_VALUE" = "ultra_low" ]; then
    EXTRA_ENV=$'Environment=PPM_PERFORMANCE_PROFILE=ultra_low\nEnvironment=GOMEMLIMIT=96MiB\nEnvironment=GOGC=50\nMemoryHigh=220M\nMemoryMax=320M'
  elif [ "$PROFILE_VALUE" = "low" ]; then
    EXTRA_ENV=$'Environment=PPM_PERFORMANCE_PROFILE=low\nEnvironment=GOMEMLIMIT=192MiB\nEnvironment=GOGC=75'
  fi

  cat > "$SERVICE_PATH" <<EOF
[Unit]
Description=Proxy Pool Manager
Documentation=https://github.com/XD06/proxy-pool-manager
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
WorkingDirectory=${ROOT}
EnvironmentFile=-${ROOT}/.env
Environment=PYTHONUNBUFFERED=1
${EXTRA_ENV}
LimitNOFILE=65535
ExecStart=${EXEC_CMD}
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

  systemctl daemon-reload
  systemctl enable "$SERVICE_NAME"
  if [ "$START_SERVICE" -eq 1 ]; then
    systemctl restart "$SERVICE_NAME"
  fi
fi

bin/sing-box version | head -n 1 || true
echo "Installed Proxy Pool Manager at $ROOT (profile=${PROFILE_VALUE}, mem=${MEM_MIB}MiB)"
if [ -n "$ADMIN_KEY_VALUE" ]; then
  echo "Generated/configured admin_key: ${ADMIN_KEY_VALUE}"
elif [ "$HOST_VALUE" = "0.0.0.0" ] || [ "$HOST_VALUE" = "::" ]; then
  echo "WARNING: Web console is listening on ${HOST_VALUE} with NO admin_key set! Set admin_key in config/app.json immediately." >&2
fi
if [ "$INSTALL_SYSTEMD" -eq 1 ]; then
  echo "Service: $SERVICE_NAME"
  echo "Start:  sudo systemctl start $SERVICE_NAME"
  echo "Status: sudo systemctl status $SERVICE_NAME"
  echo "Logs:   journalctl -u $SERVICE_NAME -f"
else
  echo "Start: ./scripts/start-service.sh"
fi
echo "Web: http://$(ppm_probe_host "$HOST_VALUE"):${PORT_VALUE}"
