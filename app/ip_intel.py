"""IP intelligence service backed by vendored ip-recon SDK or remote ip-recon API."""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .httpclient import shared_ssl_context
from .iprecon import IpRecon, is_private_ip, validate_ip
from .iprecon.sources import get_keys
from .settings import CONFIG_DIR, ROOT_DIR, current_ip_recon_settings

logger = logging.getLogger("proxy_pool_manager.ip_intel")

_ENV_KEYS_TO_IMPORT = (
    "IP_RECON_URL",
    "IP_RECON_API_KEY",
    "IP_RECON_PROXY",
    "IP_RECON_TIMEOUT",
    "IP_RECON_BUDGET",
    "PROXYCHECK_KEY",
    "IP2LOCATION_KEY",
    "IPAPI_IS_KEY",
    "IPREGISTRY_KEY",
    "ABUSEIPDB_KEY",
    "SCAMALYTICS_KEY",
    "CLOUDFLARE_RADAR_TOKEN",
)


def _load_env_file_defaults(path: Path) -> None:
    """Load non-empty key=value pairs from a dotenv file without overriding os.environ."""
    if not path.is_file():
        return
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key in _ENV_KEYS_TO_IMPORT and val and key not in os.environ:
            os.environ[key] = val


def ensure_ip_recon_env_loaded() -> None:
    """Import keys from project .env, config/ip-recon.env, or sibling ip-recon/.env if present."""
    for candidate in (
        ROOT_DIR / ".env",
        CONFIG_DIR / "ip-recon.env",
        ROOT_DIR.parent / "ip-recon" / ".env",
    ):
        _load_env_file_defaults(candidate)


def _normalize_proxy_url(raw: str | None) -> str | None:
    val = (raw or "").strip()
    if not val or val.lower() in {"direct", "none", "off"}:
        return None
    return val if "://" in val else f"http://{val}"


def _tcp_reachable(proxy_url: str, timeout: float = 0.25) -> bool:
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname
        port = parsed.port
        if not host or not port:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class IpIntelService:
    """Thread-safe lifecycle wrapper around vendored ip-recon or an external ip-recon HTTP server."""

    def __init__(self, cache_db_fn, *, warmup_tor: bool = True) -> None:
        self._cache_db_fn = cache_db_fn
        self._warmup_tor = warmup_tor
        self._lock = threading.Lock()
        self._sdk: IpRecon | None = None
        self._sdk_sig: tuple[str, str, float, int] | None = None
        self._proxy_probe_cache: tuple[str, float, bool] | None = None
        self._http_client: httpx.AsyncClient | None = None

    def _effective_proxy(self, configured_proxy: str) -> tuple[str, bool, bool]:
        """Return (sdk_proxy_arg, proxy_configured, proxy_reachable)."""
        normalized = _normalize_proxy_url(configured_proxy)
        if not normalized:
            return "", False, False
        now = time.monotonic()
        cached = self._proxy_probe_cache
        if cached and cached[0] == normalized and (now - cached[1]) < 30.0:
            reachable = cached[2]
        else:
            reachable = _tcp_reachable(normalized)
            self._proxy_probe_cache = (normalized, now, reachable)
        return (normalized if reachable else ""), True, reachable

    def _get_sdk(self) -> IpRecon:
        ensure_ip_recon_env_loaded()
        cfg = current_ip_recon_settings()
        sdk_proxy, _, _ = self._effective_proxy(cfg["proxy"])
        cache_path = str(self._cache_db_fn())
        budget = float(cfg["budget"])
        cache_ttl = int(cfg["cache_ttl"])
        sig = (cache_path, sdk_proxy, budget, cache_ttl)
        with self._lock:
            if self._sdk is not None and self._sdk_sig == sig:
                return self._sdk
            if self._sdk is not None:
                self._sdk.close()
            self._sdk = IpRecon(
                proxy=sdk_proxy,
                budget=budget,
                retries=0,
                cache_ttl=cache_ttl,
                cache_db=cache_path,
                warmup_tor=self._warmup_tor,
            )
            self._sdk_sig = sig
            return self._sdk

    def configured_keys(self) -> list[str]:
        ensure_ip_recon_env_loaded()
        keys = get_keys()
        return sorted(k for k, v in keys.items() if v)

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=12.0,
                verify=shared_ssl_context(),
                proxy=None,
                trust_env=False,
            )
        return self._http_client

    def status_payload(self) -> dict[str, Any]:
        ensure_ip_recon_env_loaded()
        cfg = current_ip_recon_settings()
        keys = get_keys()
        configured = sorted(k for k, v in keys.items() if v)
        if cfg["url"]:
            return {
                "mode": "external",
                "external_url_configured": True,
                "keys_configured": configured,
                "proxy_configured": bool(_normalize_proxy_url(cfg["proxy"])),
                "proxy_reachable": None,
                "cache_entries": None,
                "tor_loaded": None,
            }
        sdk = self._get_sdk()
        health = sdk.health()
        _, proxy_configured, proxy_reachable = self._effective_proxy(cfg["proxy"])
        return {
            "mode": "embedded",
            "external_url_configured": False,
            "keys_configured": health.get("keysConfigured") or configured,
            "proxy_configured": proxy_configured,
            "proxy_reachable": proxy_reachable,
            "cache_entries": health.get("cacheEntries", 0),
            "tor_loaded": bool(health.get("torLoaded")),
        }

    def lookup_sync(
        self,
        ip: str,
        *,
        fast: bool = False,
        nocache: bool = False,
        client_timezone: str | None = None,
        client_language: str | None = None,
    ) -> dict[str, Any]:
        clean_ip = validate_ip(ip)
        if is_private_ip(clean_ip):
            raise ValueError(f"Private or loopback IP cannot be queried: {clean_ip}")
        cfg = current_ip_recon_settings()
        sdk = self._get_sdk()
        budget = min(float(cfg["budget"]), 2.5) if fast else float(cfg["budget"])
        return sdk.check(
            clean_ip,
            view="full",
            fast=fast,
            budget=budget,
            nocache=nocache,
            client_timezone=client_timezone,
            client_language=client_language,
        )

    async def lookup_ip(
        self,
        ip: str,
        *,
        fast: bool = False,
        nocache: bool = False,
        client_timezone: str | None = None,
        client_language: str | None = None,
    ) -> dict[str, Any]:
        ensure_ip_recon_env_loaded()
        clean_ip = validate_ip(ip)
        if is_private_ip(clean_ip):
            raise ValueError(f"Private or loopback IP cannot be queried: {clean_ip}")
        cfg = current_ip_recon_settings()
        ext_url = cfg["url"]
        if ext_url:
            client = await self._get_http_client()
            params: dict[str, str] = {"view": "full"}
            if fast:
                params["fast"] = "1"
            if nocache:
                params["nocache"] = "1"
            if cfg["budget"]:
                params["budget"] = str(cfg["budget"])
            headers: dict[str, str] = {}
            if cfg["api_key"]:
                headers["X-API-Key"] = cfg["api_key"]
            if client_timezone:
                headers["X-Client-Timezone"] = client_timezone
            if client_language:
                headers["X-Client-Language"] = client_language
            resp = await client.get(f"{ext_url.rstrip('/')}/ip/{clean_ip}", params=params, headers=headers)
            resp.raise_for_status()
            return resp.json()

        import asyncio

        return await asyncio.to_thread(
            self.lookup_sync,
            clean_ip,
            fast=fast,
            nocache=nocache,
            client_timezone=client_timezone,
            client_language=client_language,
        )

    async def close(self) -> None:
        with self._lock:
            if self._sdk is not None:
                self._sdk.close()
                self._sdk = None
                self._sdk_sig = None
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None
