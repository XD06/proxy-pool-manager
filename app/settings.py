from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import json
import os
import sys


def _resolve_bundle_dir() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _resolve_root_dir() -> Path:
    override = os.environ.get("PPM_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


BUNDLE_DIR = _resolve_bundle_dir()
ROOT_DIR = _resolve_root_dir()
CONFIG_DIR = ROOT_DIR / "config"
BIN_DIR = ROOT_DIR / "bin"
TEMPLATES_DIR = BUNDLE_DIR / "templates"
STATIC_DIR = BUNDLE_DIR / "static"

STATE_PATH = CONFIG_DIR / "assignments.json"
APP_CONFIG_PATH = CONFIG_DIR / "app.json"
SING_BOX_CONFIG_PATH = CONFIG_DIR / "sing-box.json"
SING_BOX_TEST_CONFIG_PATH = CONFIG_DIR / "sing-box-test.json"
SING_BOX_LOG_PATH = CONFIG_DIR / "sing-box.log"
POOL_ROUTER_CONFIG_PATH = CONFIG_DIR / "pool-router.json"
TRAFFIC_DB_PATH = CONFIG_DIR / "traffic.db"
IP_RECON_CACHE_DB_PATH = CONFIG_DIR / "ip-recon-cache.db"
RELAY_ACME_DIR = CONFIG_DIR / "acme"

def _load_app_config() -> dict:
    if not APP_CONFIG_PATH.exists():
        _APP_CONFIG_CACHE.update(path=None, mtime=None, config={})
        return {}
    try:
        mtime = APP_CONFIG_PATH.stat().st_mtime_ns
    except OSError:
        mtime = None
    if (
        mtime is not None
        and _APP_CONFIG_CACHE["path"] == str(APP_CONFIG_PATH)
        and _APP_CONFIG_CACHE["mtime"] == mtime
    ):
        return dict(_APP_CONFIG_CACHE["config"])  # type: ignore[arg-type]
    try:
        config = json.loads(APP_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(config, dict):
        config = {}
    _APP_CONFIG_CACHE.update(path=str(APP_CONFIG_PATH), mtime=mtime, config=dict(config))
    return dict(config)


# (path, mtime)-keyed cache: runtime_setting()/current_performance_settings()
# are called on hot request paths and must not re-read app.json every time.
_APP_CONFIG_CACHE: dict[str, object] = {"path": None, "mtime": None, "config": {}}


def _setting(config: dict, key: str, env_name: str, default: str) -> str:
    return os.environ.get(env_name) or str(config.get(key) or default)


def _int_setting(
    config: dict,
    key: str,
    env_name: str,
    default: int,
    *,
    minimum: int = 0,
    maximum: int = 10_000,
) -> int:
    raw = os.environ.get(env_name)
    if raw is None:
        raw = config.get(key, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


def runtime_setting(key: str, env_name: str, default: str) -> str:
    config = _load_app_config()
    return _setting(config, key, env_name, default)


_APP_CONFIG = _load_app_config()

HOST = _setting(_APP_CONFIG, "host", "PPM_HOST", "127.0.0.1")
PORT = int(_setting(_APP_CONFIG, "port", "PPM_PORT", "9000"))
PROXY_LISTEN_HOST = _setting(_APP_CONFIG, "proxy_listen_host", "PPM_PROXY_LISTEN_HOST", "127.0.0.1")
PROXY_PUBLIC_HOST = os.environ.get("PPM_PROXY_PUBLIC_HOST") or str(_APP_CONFIG.get("proxy_public_host") or "")
CLASH_API_ADDR = _setting(_APP_CONFIG, "clash_api_addr", "PPM_CLASH_API_ADDR", "127.0.0.1:9090")
DOMAIN_RESOLVE_STRATEGY = _setting(
    _APP_CONFIG,
    "domain_resolve_strategy",
    "PPM_DOMAIN_RESOLVE_STRATEGY",
    str(_APP_CONFIG.get("outbound_domain_strategy") or ""),
)
ASSET_VERSION = _setting(_APP_CONFIG, "asset_version", "PPM_ASSET_VERSION", "20261228-monitor-pools-groups")
DEFAULT_START_PORT = 8001
TEST_START_PORT = 19001
POOL_ROUTER_CONTROL_ADDR = _setting(_APP_CONFIG, "pool_router_control_addr", "PPM_POOL_ROUTER_CONTROL_ADDR", "127.0.0.1:9091")


def current_proxy_listen_host() -> str:
    return runtime_setting("proxy_listen_host", "PPM_PROXY_LISTEN_HOST", PROXY_LISTEN_HOST)


def current_proxy_public_host() -> str:
    return runtime_setting("proxy_public_host", "PPM_PROXY_PUBLIC_HOST", PROXY_PUBLIC_HOST)


def current_clash_api_addr() -> str:
    return runtime_setting("clash_api_addr", "PPM_CLASH_API_ADDR", CLASH_API_ADDR)


def current_pool_router_control_addr() -> str:
    return runtime_setting("pool_router_control_addr", "PPM_POOL_ROUTER_CONTROL_ADDR", POOL_ROUTER_CONTROL_ADDR)


def current_domain_resolve_strategy() -> str:
    config = _load_app_config()
    fallback = str(config.get("outbound_domain_strategy") or DOMAIN_RESOLVE_STRATEGY)
    return _setting(config, "domain_resolve_strategy", "PPM_DOMAIN_RESOLVE_STRATEGY", fallback)


@dataclass(frozen=True)
class PerformanceSettings:
    profile: str
    max_node_test_concurrency: int
    node_test_batch_size: int
    max_port_test_concurrency: int
    max_proxycheck_concurrency: int
    max_geoip_concurrency: int
    state_save_debounce_ms: int
    job_retention_minutes: int
    max_jobs_per_type: int
    traffic_sample_interval_seconds: int = 3
    runtime_poll_interval_seconds: int = 5
    go_memlimit: str = ""
    go_gc: int = 0


def current_relay_port_range() -> tuple[int, int]:
    """Return configured (min_port, max_port) for randomized relay port suggestions."""
    config = _load_app_config()
    raw = str(_setting(config, "relay_port_range", "PPM_RELAY_PORT_RANGE", "20000-59999")).strip()
    if "-" in raw:
        parts = raw.split("-", 1)
        try:
            lo = max(1024, min(65000, int(parts[0].strip())))
            hi = max(lo + 100, min(65535, int(parts[1].strip())))
            return lo, hi
        except ValueError:
            pass
    return 20000, 59999


def current_ip_recon_settings() -> dict[str, Any]:
    """Read optional ip-recon integration configuration (`env > config/app.json > defaults`)."""
    config = _load_app_config()
    url = str(os.environ.get("IP_RECON_URL") or os.environ.get("PPM_IP_RECON_URL") or config.get("ip_recon_url") or "").strip()
    api_key = str(os.environ.get("IP_RECON_API_KEY") or os.environ.get("PPM_IP_RECON_API_KEY") or config.get("ip_recon_api_key") or "").strip()
    proxy = str(os.environ.get("IP_RECON_PROXY") or os.environ.get("PPM_IP_RECON_PROXY") or config.get("ip_recon_proxy") or "").strip()
    raw_budget = os.environ.get("IP_RECON_BUDGET") or os.environ.get("PPM_IP_RECON_BUDGET") or config.get("ip_recon_budget") or "3.0"
    try:
        budget = max(1.0, min(20.0, float(raw_budget)))
    except (TypeError, ValueError):
        budget = 3.0
    raw_ttl = os.environ.get("IP_RECON_CACHE_TTL") or os.environ.get("PPM_IP_RECON_CACHE_TTL") or config.get("ip_recon_cache_ttl") or "21600"
    try:
        cache_ttl = max(60, min(604_800, int(raw_ttl)))
    except (TypeError, ValueError):
        cache_ttl = 21600
    return {
        "url": url,
        "api_key": api_key,
        "proxy": proxy,
        "budget": budget,
        "cache_ttl": cache_ttl,
    }


def current_performance_settings() -> PerformanceSettings:
    config = _load_app_config()
    raw_profile = _setting(config, "performance_profile", "PPM_PERFORMANCE_PROFILE", "normal").strip().lower()
    if raw_profile in {"ultra_low", "ultralow", "micro", "tiny"}:
        profile = "ultra_low"
    elif raw_profile == "low":
        profile = "low"
    else:
        profile = "normal"
    ultra_low = profile == "ultra_low"
    low = profile == "low"
    default_memlimit = "96MiB" if ultra_low else ("192MiB" if low else "")
    go_memlimit = str(
        os.environ.get("PPM_GO_MEMLIMIT")
        or config.get("go_memlimit")
        or default_memlimit
    ).strip()
    go_gc = _int_setting(
        config,
        "go_gc",
        "PPM_GO_GC",
        50 if ultra_low else (75 if low else 0),
        minimum=0,
        maximum=400,
    )
    return PerformanceSettings(
        profile=profile,
        max_node_test_concurrency=_int_setting(
            config,
            "max_node_test_concurrency",
            "PPM_MAX_NODE_TEST_CONCURRENCY",
            # Probes are one connection each and cost the event loop almost
            # nothing (shared SSL context), so throughput scales with slots:
            # dead nodes hold a slot for the full timeout and dominate large
            # batches unless plenty of probes run at once.
            6 if ultra_low else (16 if low else 64),
            minimum=1,
            maximum=256,
        ),
        node_test_batch_size=_int_setting(
            config,
            "node_test_batch_size",
            "PPM_NODE_TEST_BATCH_SIZE",
            20 if ultra_low else (50 if low else 100),
            minimum=1,
            maximum=1000,
        ),
        max_port_test_concurrency=_int_setting(
            config,
            "max_port_test_concurrency",
            "PPM_MAX_PORT_TEST_CONCURRENCY",
            # Assigned-port validation goes through the already-running
            # engine; 8 slots made 170 mapped nodes take 5+ minutes.
            4 if ultra_low else (8 if low else 32),
            minimum=1,
            maximum=128,
        ),
        max_proxycheck_concurrency=_int_setting(
            config,
            "max_proxycheck_concurrency",
            "PPM_MAX_PROXYCHECK_CONCURRENCY",
            1 if ultra_low else (2 if low else 10),
            minimum=1,
            maximum=32,
        ),
        max_geoip_concurrency=_int_setting(
            config,
            "max_geoip_concurrency",
            "PPM_MAX_GEOIP_CONCURRENCY",
            1 if ultra_low else (2 if low else 4),
            minimum=1,
            maximum=32,
        ),
        state_save_debounce_ms=_int_setting(
            config,
            "state_save_debounce_ms",
            "PPM_STATE_SAVE_DEBOUNCE_MS",
            2000 if ultra_low else (1000 if low else 500),
            minimum=0,
            maximum=60_000,
        ),
        job_retention_minutes=_int_setting(
            config,
            "job_retention_minutes",
            "PPM_JOB_RETENTION_MINUTES",
            20 if ultra_low else 60,
            minimum=1,
            maximum=10_080,
        ),
        max_jobs_per_type=_int_setting(
            config,
            "max_jobs_per_type",
            "PPM_MAX_JOBS_PER_TYPE",
            8 if ultra_low else 20,
            minimum=1,
            maximum=1000,
        ),
        traffic_sample_interval_seconds=_int_setting(
            config,
            "traffic_sample_interval_seconds",
            "PPM_TRAFFIC_SAMPLE_INTERVAL",
            10 if ultra_low else (5 if low else 3),
            minimum=1,
            maximum=300,
        ),
        runtime_poll_interval_seconds=_int_setting(
            config,
            "runtime_poll_interval_seconds",
            "PPM_RUNTIME_POLL_INTERVAL",
            10 if ultra_low else 5,
            minimum=2,
            maximum=300,
        ),
        go_memlimit=go_memlimit,
        go_gc=go_gc,
    )


def go_subprocess_env() -> dict[str, str] | None:
    """Return environment dict with Go runtime memory limits when configured, else None."""
    perf = current_performance_settings()
    if not perf.go_memlimit and not perf.go_gc:
        return None
    env = os.environ.copy()
    if perf.go_memlimit and not env.get("GOMEMLIMIT"):
        env["GOMEMLIMIT"] = perf.go_memlimit
    if perf.go_gc > 0 and not env.get("GOGC"):
        env["GOGC"] = str(perf.go_gc)
    return env
