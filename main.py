from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _load_dotenv_defaults() -> None:
    """Load optional .env beside the app root without overriding explicit os.environ."""
    if os.environ.get("PPM_DATA_DIR"):
        base = Path(os.environ["PPM_DATA_DIR"]).expanduser().resolve()
    elif getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    env_file = base / ".env"
    if not env_file.is_file():
        return
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key and val and key not in os.environ:
            os.environ[key] = val


_load_dotenv_defaults()

import uvicorn  # noqa: E402

from app.api import create_app  # noqa: E402
from app.settings import ASSET_VERSION, BUNDLE_DIR, HOST, PORT, ROOT_DIR, current_performance_settings  # noqa: E402


app = create_app()


def _probe_url(bind_host: str, port: int) -> str:
    host = bind_host.strip()
    if host in {"", "0.0.0.0", "*"}:
        host = "127.0.0.1"
    elif host == "::":
        host = "[::1]"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _open_browser_delayed(url: str, delay_seconds: float = 1.2) -> None:
    def _worker() -> None:
        time.sleep(delay_seconds)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Proxy Pool Manager web & sing-box control server")
    parser.add_argument("--host", default=None, help=f"Web listen host (default: {HOST})")
    parser.add_argument("--port", type=int, default=None, help=f"Web listen port (default: {PORT})")
    parser.add_argument("--open", action="store_true", help="Open Web UI in the default browser after startup")
    parser.add_argument("--info", action="store_true", help="Print resolved runtime paths and performance profile, then exit")
    args = parser.parse_args(argv)

    listen_host = args.host or HOST
    listen_port = args.port or PORT
    if args.info:
        perf = current_performance_settings()
        print(f"Proxy Pool Manager ({ASSET_VERSION})")
        print(f"  frozen:      {bool(getattr(sys, 'frozen', False))}")
        print(f"  root_dir:    {ROOT_DIR}")
        print(f"  bundle_dir:  {BUNDLE_DIR}")
        print(f"  listen:      {listen_host}:{listen_port}")
        print(f"  profile:     {perf.profile} (go_memlimit={perf.go_memlimit or 'default'}, traffic_interval={perf.traffic_sample_interval_seconds}s)")
        return

    if args.open:
        _open_browser_delayed(_probe_url(listen_host, listen_port))

    # Passing the app object directly works identically in source checkouts AND frozen PyInstaller binaries.
    uvicorn.run(app, host=listen_host, port=listen_port, reload=False, access_log=False)


if __name__ == "__main__":
    main()
