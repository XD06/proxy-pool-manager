from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import socket
import subprocess
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logger = logging.getLogger("proxy_pool_manager")

from .engine import (
    EngineError,
    EngineManager,
    _can_bind_tcp_port,
    _can_bind_udp_port,
    diagnose_bind_failure,
    inspect_tcp_ports,
    listening_udp_ports,
)
from .httpclient import shared_ssl_context
from .jobs import JobManager
from .relay import effective_single_user, listener_uses_tcp, listener_uses_udp
from .routes.auth import AUTH_SESSION_TTL_SECONDS, AuthContext, create_auth_router
from .routes.relay import RelayContext, build_relay_snapshot, create_relay_router
from .generator import ConfigError, generate_config, generate_pool_router_config
from .geoip import geoip_compact_summary, geoip_summary, lookup_geoip, prune_expired_geoip
from .models import (
    AppState,
    ExitIpCache,
    IpReconSummary,
    LatencyResult,
    NodeGroup,
    PoolMember,
    PortMapping,
    ProxyNode,
    ProxyPool,
    RelayListener,
    SubscriptionSource,
    utc_now_iso,
)
from .pool_router import PoolRouterError, PoolRouterManager
from .traffic import TrafficStore
from .ip_intel import IpIntelService
from .iprecon import is_private_ip, validate_ip
from .parser import import_nodes
from .schemas import (
    AssignRequest,
    DoctorRequest,
    DeleteNodesRequest,
    GeoIpConfig,
    ImportRequest,
    IpReconBatchJob,
    IpReconBatchStartRequest,
    IpReconNodeRequest,
    LocalProxyCheckJob,
    LocalProxyCheckRequest,
    LocalProxyCheckStartRequest,
    LoginRequest,
    PortAllocateRequest,
    PortAvailabilityRequest,
    PortTestJob,
    PortTestRequest,
    PoolDrainRequest,
    PoolEnabledRequest,
    PoolUpsertRequest,
    SubscriptionConfigRequest,
    SubscriptionSourceRequest,
    NodeGroupMembersRequest,
    NodeGroupRequest,
    NodeRenameRequest,
    TestJob,
    TestRequest,
)
from .utils import (
    PRIMARY_TEST_URL,
    _doctor_command,
    _extract_ip_from_targets,
    _first_target_error,
    _listening_local_ports,
    _write_json_if_changed,
    default_port_validation_urls,
    run_doctor_script,
)
from .proxy_check import check_proxy_quality
from .settings import (
    APP_CONFIG_PATH,
    ASSET_VERSION,
    IP_RECON_CACHE_DB_PATH,
    PORT,
    ROOT_DIR,
    SING_BOX_CONFIG_PATH,
    SING_BOX_TEST_CONFIG_PATH,
    POOL_ROUTER_CONFIG_PATH,
    STATIC_DIR,
    TEMPLATES_DIR,
    TRAFFIC_DB_PATH,
    current_clash_api_addr,
    current_performance_settings,
    current_pool_router_control_addr,
    current_proxy_listen_host,
    current_proxy_public_host,
)
from .store import StateStore, StateStoreError
from .tester import (
    measure_port_latency,
    probe_exit_ip_via_port,
    probe_node_exit_ip_fast,
    prune_same_exit_ip,
    query_exit_ip,
    sort_nodes_by_test_result,
    test_nodes_with_temporary_engine,
    validate_proxy_targets,
)


def create_app(store: StateStore | None = None, engine: EngineManager | None = None) -> FastAPI:
    web_started_at = utc_now_iso()
    state_store = store or StateStore()
    app_state = state_store.load()
    state_loaded_mtime_ns = state_store.path.stat().st_mtime_ns if state_store.path.exists() else None
    engine_manager = engine or EngineManager(SING_BOX_CONFIG_PATH)
    pool_router = PoolRouterManager(POOL_ROUTER_CONFIG_PATH)
    traffic_store = TrafficStore(TRAFFIC_DB_PATH)
    performance = current_performance_settings()
    ip_intel_service = IpIntelService(
        lambda: IP_RECON_CACHE_DB_PATH,
        warmup_tor=(performance.profile != "ultra_low"),
    )
    test_mgr = JobManager()
    test_jobs = test_mgr.jobs
    test_job_lock = test_mgr.lock
    active_test_job: dict[str, str | None] = {"id": None}
    canceled_test_jobs = test_mgr.canceled
    port_test_mgr = JobManager()
    port_test_jobs = port_test_mgr.jobs
    port_test_job_lock = port_test_mgr.lock
    active_port_test_job: dict[str, str | None] = {"id": None}
    canceled_port_test_jobs = port_test_mgr.canceled
    local_proxy_check_mgr = JobManager()
    local_proxy_check_jobs = local_proxy_check_mgr.jobs
    local_proxy_check_job_lock = local_proxy_check_mgr.lock
    active_local_proxy_check_job: dict[str, str | None] = {"id": None}
    canceled_local_proxy_check_jobs = local_proxy_check_mgr.canceled
    ip_recon_batch_mgr = JobManager()
    ip_recon_batch_jobs = ip_recon_batch_mgr.jobs
    ip_recon_batch_lock = ip_recon_batch_mgr.lock
    active_ip_recon_batch_job: dict[str, str | None] = {"id": None}
    canceled_ip_recon_batch_jobs = ip_recon_batch_mgr.canceled
    # token -> unix expiry timestamp
    auth_sessions: dict[str, float] = {}
    auth_failures: dict[str, list[float]] = {}
    geoip_tasks: dict[str, asyncio.Task] = {}
    geoip_semaphore = asyncio.Semaphore(performance.max_geoip_concurrency)
    subscription_refresh_lock = asyncio.Lock()
    next_subscription_refresh_at: dict[str, float | None] = {"value": None}
    subscription_next_refresh_at: dict[str, float] = {}

    monitor_task: asyncio.Task | None = None
    subscription_task: asyncio.Task | None = None
    job_cleanup_task: asyncio.Task | None = None
    traffic_task: asyncio.Task | None = None
    router_runtime_task: asyncio.Task | None = None
    engine_runtime_task: asyncio.Task | None = None
    router_listener_ports: set[int] = set()
    router_failed_listeners: list[dict] = []
    # Background-refreshed listening set so /api/status never does a full port
    # scan on the event loop (that freezes the web UI after many mappings).
    listening_ports_cache: dict[str, object] = {
        "ports": set(),
        "udp_ports": set(),
        "expected": [],
        "checked_at": None,
    }
    router_telemetry = {
        "telemetry_stale": False,
        "telemetry_error": None,
        "telemetry_checked_at": None,
        "telemetry_sampled_at": None,
        "live_active": 0,
        "live_upload_rate": 0.0,
        "live_download_rate": 0.0,
    }
    router_prev_totals: dict[str, tuple[int, int]] = {}
    clash_conn_tracker: dict[str, Any] = {
        "pid": None,
        "conns": {},
        "total_up": 0,
        "total_down": 0,
        "total_seeded": False,
        "last_relay_id": None,
        "last_relay_ts": 0.0,
        "last_port_id": None,
        "rate_samples": [],
        "live_relay_active": {},
        "live_port_active": {},
        "live_pool_active": {},
        "live_node_active": {},
    }
    _clash_rule_inbound_re = re.compile(r"\binbound=([^\s,=>]+)")
    _clash_rule_user_re = re.compile(r"\bauth_user=([^\s,=>]+)")

    def _extract_clash_conn_identity(conn: dict) -> tuple[str, str]:
        meta = conn.get("metadata") or {}
        rule = str(conn.get("rule") or "")
        inbound = str(meta.get("inbound") or meta.get("inboundName") or "").strip()
        if not inbound:
            meta_type = str(meta.get("type") or "").strip()
            if "/" in meta_type:
                inbound = meta_type.split("/", 1)[1].strip()
        if not inbound and rule:
            match = _clash_rule_inbound_re.search(rule)
            if match:
                inbound = match.group(1).strip()
        inbound_user = str(meta.get("inboundUser") or "").strip()
        if not inbound_user and rule:
            match = _clash_rule_user_re.search(rule)
            if match:
                inbound_user = match.group(1).strip()
        return inbound, inbound_user
    clash_api_client: httpx.AsyncClient | None = None

    def get_clash_api_client() -> httpx.AsyncClient:
        nonlocal clash_api_client
        if clash_api_client is None or clash_api_client.is_closed:
            clash_api_client = httpx.AsyncClient(
                timeout=1.5,
                verify=shared_ssl_context(),
                proxy=None,
                trust_env=False,
            )
        return clash_api_client

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal monitor_task, subscription_task, job_cleanup_task, traffic_task, router_runtime_task, engine_runtime_task
        monitor = getattr(engine_manager, "monitor", None)
        if monitor and not monitor_task:
            monitor_task = asyncio.create_task(monitor(SING_BOX_CONFIG_PATH))
        if not subscription_task:
            subscription_task = asyncio.create_task(subscription_refresh_loop())
        if not job_cleanup_task:
            job_cleanup_task = asyncio.create_task(job_cleanup_loop())
        await refresh_engine_runtime()
        await refresh_pool_router_runtime()
        await refresh_listening_ports_cache()
        if not engine_runtime_task:
            engine_runtime_task = asyncio.create_task(engine_runtime_loop())
        if not router_runtime_task:
            router_runtime_task = asyncio.create_task(router_runtime_loop())
        if not traffic_task:
            traffic_task = asyncio.create_task(traffic_sampling_loop())
        try:
            yield
        finally:
            if monitor_task:
                monitor_task.cancel()
            if subscription_task:
                subscription_task.cancel()
            if job_cleanup_task:
                job_cleanup_task.cancel()
            if traffic_task:
                traffic_task.cancel()
            if engine_runtime_task:
                engine_runtime_task.cancel()
            if router_runtime_task:
                router_runtime_task.cancel()
            try:
                await engine_manager.stop(SING_BOX_CONFIG_PATH)
            except TypeError:
                # Test doubles may expose a zero-argument stop().
                await engine_manager.stop()
            except Exception:
                logger.exception("Failed to stop sing-box engine on shutdown")
            try:
                await pool_router.stop()
            except Exception:
                logger.exception("Failed to stop pool router on shutdown")
            if clash_api_client is not None and not clash_api_client.is_closed:
                await clash_api_client.aclose()
            await ip_intel_service.close()
            await flush_save()

    # No default docs routes: the auth middleware only guards /api/*, so /docs
    # and /openapi.json would otherwise stay reachable without a session.
    app = FastAPI(
        title="Proxy Pool Manager",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(GZipMiddleware, minimum_size=512)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def admin_key() -> str:
        config = load_app_config()
        return os.environ.get("PPM_ADMIN_KEY") or str(config.get("admin_key") or "")

    def auth_enabled() -> bool:
        return bool(admin_key())

    def auth_cookie_name() -> str:
        return "ppm_session"

    def auth_cookie_secure() -> bool:
        value = os.environ.get("PPM_COOKIE_SECURE") or str(load_app_config().get("cookie_secure") or "")
        return value.lower() in {"1", "true", "yes", "on"}

    def auth_trust_proxy() -> bool:
        value = os.environ.get("PPM_TRUST_PROXY") or str(load_app_config().get("trust_proxy") or "")
        return value.lower() in {"1", "true", "yes", "on"}

    def purge_expired_auth_sessions(now: float | None = None) -> None:
        current = time.time() if now is None else now
        expired = [token for token, expires_at in auth_sessions.items() if expires_at <= current]
        for token in expired:
            auth_sessions.pop(token, None)

    def is_authenticated(request: Request) -> bool:
        if not auth_enabled():
            return True
        token = request.cookies.get(auth_cookie_name())
        if not token:
            return False
        purge_expired_auth_sessions()
        expires_at = auth_sessions.get(token)
        if expires_at is None:
            return False
        if expires_at <= time.time():
            auth_sessions.pop(token, None)
            return False
        return True

    @app.middleware("http")
    async def require_auth(request: Request, call_next):
        path = request.url.path
        public = (
            path.startswith("/static/")
            or path.startswith("/api/relay/subscribe/")
            or path in {"/", "/api/auth/status", "/api/auth/login", "/favicon.ico"}
        )
        if not public and not is_authenticated(request):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Authentication required"}, status_code=401)
        response = await call_next(request)
        if response.status_code == 200:
            if path.startswith("/static/") and "v" in request.query_params:
                response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
            elif path == "/":
                response.headers.setdefault("Cache-Control", "no-store")
        return response

    pending_save_task: dict[str, asyncio.Task | None] = {"task": None}
    save_dirty: dict[str, bool] = {"value": False}

    def save_now() -> None:
        nonlocal state_loaded_mtime_ns
        state_store.save(app_state)
        state_loaded_mtime_ns = state_store.path.stat().st_mtime_ns if state_store.path.exists() else None

    async def save_async() -> None:
        await asyncio.to_thread(save_now)

    def save() -> None:
        save_now()

    async def _run_debounced_save() -> None:
        try:
            await asyncio.sleep(performance.state_save_debounce_ms / 1000)
            if save_dirty["value"]:
                save_dirty["value"] = False
                try:
                    await asyncio.to_thread(save_now)
                except Exception:
                    # Keep the dirty flag so the next debounce retries the write.
                    save_dirty["value"] = True
                    logger.exception("Debounced state save failed")
        finally:
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            if current_task is None or pending_save_task["task"] is current_task:
                pending_save_task["task"] = None

    def save_later() -> None:
        if performance.state_save_debounce_ms <= 0:
            save()
            return
        save_dirty["value"] = True
        task = pending_save_task["task"]
        if task is None or task.done():
            pending_save_task["task"] = asyncio.create_task(_run_debounced_save())

    async def flush_save() -> None:
        task = pending_save_task["task"]
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if save_dirty["value"]:
            save_dirty["value"] = False
            try:
                await asyncio.to_thread(save_now)
            except Exception:
                save_dirty["value"] = True
                logger.exception("Flush state save failed")

    def touch_job(job) -> None:
        job.touched_at = time.monotonic()

    def touch_test_job(job: TestJob, result_tag: str | None = None) -> None:
        job.revision += 1
        if result_tag:
            job.result_revisions[result_tag] = job.revision
        job.touched_at = time.monotonic()

    def tail_test_engine_log(lines: int = 40) -> list[str]:
        log_path = SING_BOX_TEST_CONFIG_PATH.with_suffix(".log")
        if not log_path.exists():
            return []
        try:
            # Read only the tail: this runs on the event loop once per test
            # result, and slurping a multi-MB log 100+ times per batch adds up.
            with open(log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 64 * 1024))
                content = handle.read().decode("utf-8", errors="replace").splitlines()
        except Exception:
            return []
        return content[-max(1, lines):]

    def cleanup_all_jobs() -> None:
        retention = performance.job_retention_minutes * 60
        test_mgr.cleanup(active_test_job["id"], retention, performance.max_jobs_per_type)
        port_test_mgr.cleanup(active_port_test_job["id"], retention, performance.max_jobs_per_type)
        local_proxy_check_mgr.cleanup(active_local_proxy_check_job["id"], retention, performance.max_jobs_per_type)
        ip_recon_batch_mgr.cleanup(active_ip_recon_batch_job["id"], retention, performance.max_jobs_per_type)

    async def job_cleanup_loop() -> None:
        while True:
            await asyncio.sleep(60)
            cleanup_all_jobs()
            removed = prune_expired_geoip(app_state, geoip_config().cache_ttl_hours)
            if removed:
                logger.info("Pruned %d expired geoip cache entries", removed)
                save_later()

    def refresh_state_from_disk() -> bool:
        nonlocal state_loaded_mtime_ns
        try:
            mtime_ns = state_store.path.stat().st_mtime_ns
        except OSError:
            return False
        if state_loaded_mtime_ns is not None and mtime_ns <= state_loaded_mtime_ns:
            return False
        try:
            fresh = state_store.load()
        except StateStoreError:
            # Keep serving the last known-good state. A failed disk reload must
            # never replace active data with an empty state.
            state_loaded_mtime_ns = mtime_ns
            return False
        for field in AppState.model_fields:
            setattr(app_state, field, getattr(fresh, field))
        state_loaded_mtime_ns = mtime_ns
        return True

    def primary_subscription() -> SubscriptionSource | None:
        return app_state.subscription_sources[0] if app_state.subscription_sources else None

    def source_payload(source: SubscriptionSource) -> dict:
        next_at = subscription_next_refresh_at.get(source.id)
        return {
            **source.model_dump(),
            "next_refresh_in_seconds": max(0, int(next_at - time.time())) if next_at else None,
        }

    def subscription_payload() -> dict:
        source = primary_subscription()
        if source:
            payload = source_payload(source)
            return {
                "url": source.url,
                "refresh_interval_minutes": source.refresh_interval_minutes,
                "sync_mode": source.sync_mode,
                "last_refresh_at": source.last_refresh_at,
                "last_error": source.last_error,
                "last_count": source.last_count,
                "last_sync_summary": source.last_sync_summary,
                "next_refresh_in_seconds": payload["next_refresh_in_seconds"],
            }
        next_at = next_subscription_refresh_at["value"]
        return {
            "url": app_state.subscription_url or "",
            "refresh_interval_minutes": app_state.subscription_refresh_interval_minutes,
            "sync_mode": "smart",
            "last_refresh_at": app_state.subscription_last_refresh_at,
            "last_error": app_state.subscription_last_error,
            "last_count": app_state.subscription_last_count,
            "last_sync_summary": None,
            "next_refresh_in_seconds": max(0, int(next_at - time.time())) if next_at else None,
        }

    def source_display_name(url: str, fallback: str = "订阅") -> str:
        match = re.match(r"https?://([^/?#]+)", url, re.IGNORECASE)
        return match.group(1) if match else fallback

    def ensure_subscription_group(source: SubscriptionSource) -> NodeGroup:
        group = next((item for item in app_state.node_groups if item.id == source.group_id), None)
        if group:
            return group
        group = NodeGroup(
            name=source.name,
            kind="subscription",
            source_id=source.id,
        )
        source.group_id = group.id
        app_state.node_groups.append(group)
        return group

    def sync_legacy_subscription(source: SubscriptionSource | None = None) -> None:
        source = source or primary_subscription()
        if not source:
            app_state.subscription_url = None
            app_state.subscription_refresh_interval_minutes = 0
            app_state.subscription_last_refresh_at = None
            app_state.subscription_last_error = None
            app_state.subscription_last_count = 0
            next_subscription_refresh_at["value"] = None
            return
        app_state.subscription_url = source.url
        app_state.subscription_refresh_interval_minutes = source.refresh_interval_minutes
        app_state.subscription_last_refresh_at = source.last_refresh_at
        app_state.subscription_last_error = source.last_error
        app_state.subscription_last_count = source.last_count
        next_subscription_refresh_at["value"] = subscription_next_refresh_at.get(source.id)

    def _preserve_custom_name(existing_node: ProxyNode | None, incoming: ProxyNode) -> ProxyNode:
        if existing_node and existing_node.custom_name:
            return incoming.model_copy(
                update={
                    "original_name": incoming.name,
                    "name": existing_node.name,
                    "custom_name": True,
                }
            )
        return incoming

    def _norm_node_match_name(value: str | None) -> str:
        return re.sub(r"\s+", " ", (value or "").strip()).lower()

    def _active_bound_node_tags() -> set[str]:
        bound: set[str] = {m.node_tag for m in app_state.port_mappings.values()}
        for pool in app_state.pools:
            for member in pool.members:
                bound.add(member.node_tag)
        for route in app_state.relay_routes:
            if route.target_node_tag:
                bound.add(route.target_node_tag)
            if route.selector_default_tag and route.selector_default_tag != "direct":
                bound.add(route.selector_default_tag)
            for tag in route.selector_node_tags:
                if tag and tag != "direct":
                    bound.add(tag)
        return bound

    def _rebind_node_references(old_tag: str, new_tag: str) -> int:
        changes = 0
        for mapping in app_state.port_mappings.values():
            if mapping.node_tag == old_tag:
                mapping.node_tag = new_tag
                changes += 1
        for pool in app_state.pools:
            seen_tags: set[str] = set()
            deduped_members: list[PoolMember] = []
            for member in pool.members:
                if member.node_tag == old_tag:
                    member.node_tag = new_tag
                    changes += 1
                if member.node_tag not in seen_tags:
                    seen_tags.add(member.node_tag)
                    deduped_members.append(member)
            pool.members = deduped_members
        for route in app_state.relay_routes:
            if route.target_node_tag == old_tag:
                route.target_node_tag = new_tag
                changes += 1
            if route.selector_default_tag == old_tag:
                route.selector_default_tag = new_tag
                changes += 1
            if old_tag in route.selector_node_tags:
                updated_sel: list[str] = []
                for tag in route.selector_node_tags:
                    replaced = new_tag if tag == old_tag else tag
                    if replaced not in updated_sel:
                        updated_sel.append(replaced)
                route.selector_node_tags = updated_sel
                changes += 1
        return changes

    def _sync_subscription_nodes(source: SubscriptionSource, incoming_nodes: list[ProxyNode]) -> dict:
        """Apply incoming subscription nodes using the source's sync_mode.

        Modes:
        - smart (default): update matching tags, auto-migrate active port/pool/relay
          bindings to uniquely matched same-name replacement nodes when an airport
          rotates IP/port/credentials, protect unmigratable in-use nodes, and prune
          unreferenced nodes dropped by this subscription.
        - prune_failed: protect in-use & last-known-alive old nodes; prune only failed
          or untested unreferenced nodes dropped by this subscription.
        - append: keep all existing nodes, only add/update incoming nodes.
        """
        if not incoming_nodes:
            raise ValueError("Subscription returned 0 valid nodes; kept existing nodes unchanged")

        sync_mode = source.sync_mode or "smart"
        group = ensure_subscription_group(source)
        old_group_tags = list(group.node_tags)
        existing = node_by_tag()
        active_bound = _active_bound_node_tags()

        added = 0
        updated = 0
        added_nodes: list[ProxyNode] = []
        bound_outbound_changed = False

        for node in incoming_nodes:
            prev = existing.get(node.tag)
            if prev is not None:
                updated += 1
                if prev.tag in active_bound and prev.outbound != node.outbound:
                    bound_outbound_changed = True
                if prev.server != node.server or prev.server_port != node.server_port:
                    app_state.latency_cache.pop(node.tag, None)
            else:
                added += 1
                added_nodes.append(node)
            existing[node.tag] = _preserve_custom_name(prev, node)

        new_tag_set = {node.tag for node in incoming_nodes}
        other_group_tags: set[str] = set()
        for other_group in app_state.node_groups:
            if other_group.id != group.id:
                other_group_tags.update(other_group.node_tags)

        # Build lookup tables for unambiguous same-name replacement matching
        # (used in smart mode when an airport rotates server/port/UUID of a bound node).
        added_by_name_proto: dict[tuple[str, str], list[ProxyNode]] = {}
        added_by_name: dict[str, list[ProxyNode]] = {}
        for cand in added_nodes:
            norm_name = _norm_node_match_name(cand.original_name or cand.name)
            if not norm_name:
                continue
            added_by_name_proto.setdefault((norm_name, cand.type), []).append(cand)
            added_by_name.setdefault(norm_name, []).append(cand)

        removed_tags: list[str] = []
        migrated_pairs: list[tuple[str, str, str]] = []
        retained_in_use: list[str] = []
        retained_alive = 0
        claimed_new_tags: set[str] = set()
        bindings_changed = False

        for old_tag in old_group_tags:
            if old_tag in new_tag_set or old_tag not in existing:
                continue
            old_node = existing[old_tag]
            in_active_binding = old_tag in active_bound
            in_other_group = old_tag in other_group_tags

            if in_active_binding:
                replacement: ProxyNode | None = None
                if sync_mode == "smart":
                    old_key = _norm_node_match_name(old_node.original_name or old_node.name)
                    if old_key:
                        same_proto = [
                            item
                            for item in added_by_name_proto.get((old_key, old_node.type), [])
                            if item.tag not in claimed_new_tags
                        ]
                        if len(same_proto) == 1:
                            replacement = same_proto[0]
                        else:
                            same_name = [
                                item
                                for item in added_by_name.get(old_key, [])
                                if item.tag not in claimed_new_tags
                            ]
                            if len(same_name) == 1:
                                replacement = same_name[0]
                if replacement is not None:
                    claimed_new_tags.add(replacement.tag)
                    if old_node.custom_name:
                        existing[replacement.tag] = existing[replacement.tag].model_copy(
                            update={
                                "original_name": replacement.name,
                                "name": old_node.name,
                                "custom_name": True,
                            }
                        )
                    if _rebind_node_references(old_tag, replacement.tag) > 0:
                        bindings_changed = True
                    migrated_pairs.append((old_tag, replacement.tag, old_node.name))
                    if not in_other_group:
                        existing.pop(old_tag, None)
                        app_state.latency_cache.pop(old_tag, None)
                        app_state.ip_recon_summaries.pop(old_tag, None)
                        removed_tags.append(old_tag)
                else:
                    retained_in_use.append(old_tag)
                continue

            if in_other_group or sync_mode == "append":
                continue

            if sync_mode == "prune_failed":
                lat = app_state.latency_cache.get(old_tag)
                if lat and lat.alive:
                    retained_alive += 1
                    continue

            existing.pop(old_tag, None)
            app_state.latency_cache.pop(old_tag, None)
            app_state.ip_recon_summaries.pop(old_tag, None)
            removed_tags.append(old_tag)

        app_state.nodes = list(existing.values())
        group.name = source.name
        group.node_tags = [node.tag for node in incoming_nodes]
        group.updated_at = utc_now_iso()

        summary_parts = [f"+{added}", f"~{updated}"]
        if removed_tags:
            summary_parts.append(f"-{len(removed_tags)}")
        if migrated_pairs:
            summary_parts.append(f"↻{len(migrated_pairs)}")
        if retained_in_use:
            summary_parts.append(f"保{len(retained_in_use)}")
        source.last_sync_summary = " ".join(summary_parts)

        for old_tag, new_tag, node_name in migrated_pairs:
            traffic_store.event(
                "subscription_migrate",
                f"订阅「{source.name}」自动迁移引用节点 {node_name} ({old_tag} -> {new_tag})",
                entity_type="node",
                entity_id=new_tag,
            )

        return {
            "group": group,
            "added": added,
            "updated": updated,
            "removed": len(removed_tags),
            "migrated": len(migrated_pairs),
            "retained_in_use": len(retained_in_use),
            "retained_alive": retained_alive,
            "needs_reload": bindings_changed or bound_outbound_changed,
        }

    async def refresh_subscription_source(source: SubscriptionSource) -> dict:
        async with subscription_refresh_lock:
            try:
                result = await import_nodes(url=source.url)
                sync_stats = _sync_subscription_nodes(source, result.nodes)
                source.last_refresh_at = utc_now_iso()
                source.last_error = None
                source.last_count = result.count
                source.updated_at = utc_now_iso()
                sync_legacy_subscription()
                await save_async()

                engine_reloaded = False
                if (
                    sync_stats["needs_reload"]
                    and engine_manager.status().running
                    and not node_test_running()
                ):
                    try:
                        await restart_runtime()
                        engine_reloaded = True
                    except Exception:
                        logger.warning("Engine auto-reload after subscription refresh failed", exc_info=True)

                return {
                    **source_payload(source),
                    "imported": result.count,
                    "added": sync_stats["added"],
                    "updated": sync_stats["updated"],
                    "removed": sync_stats["removed"],
                    "migrated": sync_stats["migrated"],
                    "retained_in_use": sync_stats["retained_in_use"],
                    "retained_alive": sync_stats["retained_alive"],
                    "engine_reloaded": engine_reloaded,
                    "total_nodes": len(app_state.nodes),
                    "warnings": result.warnings,
                }
            except Exception as exc:
                source.last_refresh_at = utc_now_iso()
                source.last_error = str(exc)
                source.updated_at = utc_now_iso()
                sync_legacy_subscription()
                await save_async()
                raise

    async def refresh_subscription_now() -> dict:
        refresh_state_from_disk()
        source = primary_subscription()
        if not source:
            raise ValueError("Subscription URL is not configured")
        return await refresh_subscription_source(source)

    async def subscription_refresh_loop() -> None:
        while True:
            try:
                await _subscription_refresh_tick()
            except Exception:
                logger.exception("Subscription refresh loop iteration failed")
            await asyncio.sleep(15)

    def _initial_subscription_due_at(source: SubscriptionSource, now: float, interval_minutes: int) -> float:
        if source.last_refresh_at:
            try:
                parsed = datetime.fromisoformat(source.last_refresh_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                target = parsed.timestamp() + interval_minutes * 60
                # If already overdue after a process restart, stagger slightly so startup settles.
                return max(now + 15.0, target)
            except ValueError:
                pass
        return now + interval_minutes * 60

    async def _subscription_refresh_tick() -> None:
        refresh_state_from_disk()
        active_ids = {source.id for source in app_state.subscription_sources}
        for source_id in list(subscription_next_refresh_at):
            if source_id not in active_ids:
                subscription_next_refresh_at.pop(source_id, None)
        now = time.time()
        for source in app_state.subscription_sources:
            interval = int(source.refresh_interval_minutes or 0)
            if interval <= 0:
                subscription_next_refresh_at.pop(source.id, None)
                continue
            if source.id not in subscription_next_refresh_at:
                subscription_next_refresh_at[source.id] = _initial_subscription_due_at(source, now, interval)
            due_at = subscription_next_refresh_at[source.id]
            if due_at > now:
                continue
            try:
                await refresh_subscription_source(source)
            except Exception:
                logger.warning("Auto refresh failed for subscription %s", source.id, exc_info=True)
            finally:
                subscription_next_refresh_at[source.id] = time.time() + interval * 60
        sync_legacy_subscription()

    # (path, mtime)-keyed cache so hot paths (auth middleware, status) do not
    # re-read and re-parse app.json from disk on every request.
    _app_config_cache: dict[str, object] = {"path": None, "mtime": None, "config": {}}

    def load_app_config() -> dict:
        path = APP_CONFIG_PATH
        if not path.exists():
            _app_config_cache.update(path=str(path), mtime=None, config={})
            return {}
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = None
        if (
            mtime is not None
            and _app_config_cache["path"] == str(path)
            and _app_config_cache["mtime"] == mtime
        ):
            return dict(_app_config_cache["config"])  # type: ignore[arg-type]
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(config, dict):
            config = {}
        _app_config_cache.update(path=str(path), mtime=mtime, config=dict(config))
        return dict(config)

    def save_app_config(config: dict) -> None:
        APP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(config, ensure_ascii=False, indent=2)
        tmp_path = APP_CONFIG_PATH.with_name(APP_CONFIG_PATH.name + ".tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, APP_CONFIG_PATH)
        _app_config_cache.update(path=None, mtime=None, config={})

    def auth_payload(request: Request) -> dict:
        return {
            "enabled": auth_enabled(),
            "authenticated": is_authenticated(request),
        }

    def geoip_config() -> GeoIpConfig:
        config = load_app_config().get("geoip") or {}
        return GeoIpConfig.model_validate(config)

    def geoip_payload(ip: str | None) -> dict | None:
        if not ip:
            return None
        result = app_state.geoip_cache.get(ip)
        return result.model_dump() if result else None

    def geoip_payload_with_summaries(ip: str | None) -> dict | None:
        payload = geoip_payload(ip)
        if not payload:
            return None
        payload["summary"] = geoip_summary(payload)
        payload["compact"] = geoip_compact_summary(payload)
        return payload

    def attach_geoip_to_result(result: LatencyResult) -> LatencyResult:
        if result.exit_ip:
            cached = geoip_payload_with_summaries(result.exit_ip)
            if cached:
                result.geoip = cached
        return result

    def enrich_result_dict(result: dict) -> dict:
        exit_ip = result.get("exit_ip")
        if exit_ip and not result.get("geoip"):
            cached = geoip_payload_with_summaries(exit_ip)
            if cached:
                result["geoip"] = cached
        return result

    def schedule_geoip_lookup(ip: str | None) -> None:
        if not ip:
            return
        config = geoip_config()
        if not config.enabled:
            return
        cached = app_state.geoip_cache.get(ip)
        if cached and not cached.error:
            return
        existing = geoip_tasks.get(ip)
        if existing and not existing.done():
            return

        async def runner():
            try:
                async with geoip_semaphore:
                    await lookup_geoip(
                        ip,
                        app_state,
                        ttl_hours=config.cache_ttl_hours,
                        enabled=config.enabled,
                    )
                for latency in app_state.latency_cache.values():
                    if latency.exit_ip == ip:
                        cached_result = geoip_payload_with_summaries(ip)
                        if cached_result:
                            latency.geoip = cached_result
                for cache in app_state.exit_ip_cache.values():
                    if cache.ip == ip:
                        cache.geoip = geoip_payload_with_summaries(ip)
                save_later()
            finally:
                geoip_tasks.pop(ip, None)

        geoip_tasks[ip] = asyncio.create_task(runner())

    async def enrich_geoip_now(ip: str | None) -> dict | None:
        if not ip:
            return None
        config = geoip_config()
        result = await lookup_geoip(
            ip,
            app_state,
            ttl_hours=config.cache_ttl_hours,
            enabled=config.enabled,
        )
        if not result:
            return None
        payload = result.model_dump()
        payload["summary"] = geoip_summary(payload)
        payload["compact"] = geoip_compact_summary(payload)
        return payload

    def node_by_tag():
        return {node.tag: node for node in app_state.nodes}

    def mapped_ports() -> list[int]:
        return sorted(int(port) for port in app_state.port_mappings)

    def active_relay_listeners() -> list[RelayListener]:
        active_listener_ids = {route.listener_id for route in app_state.relay_routes if route.enabled}
        return [
            listener
            for listener in app_state.relay_listeners
            if listener.enabled and listener.id in active_listener_ids
        ]

    def relay_tcp_ports() -> list[int]:
        return sorted(listener.listen_port for listener in active_relay_listeners() if listener_uses_tcp(listener))

    def relay_udp_ports() -> list[int]:
        return sorted(listener.listen_port for listener in active_relay_listeners() if listener_uses_udp(listener))

    def relay_ports() -> list[int]:
        return sorted(listener.listen_port for listener in active_relay_listeners())

    def router_expected_ports() -> list[int]:
        return sorted({*mapped_ports(), *(pool.listen_port for pool in app_state.pools if pool.enabled)})

    def runtime_ports() -> list[int]:
        return sorted({*router_expected_ports(), *relay_ports()})

    def router_mode() -> bool:
        return pool_router.available()

    _sing_box_version_cache: dict[str, object] = {"mtime": None, "version": None}

    def cached_sing_box_version() -> str | None:
        binary_fn = getattr(engine_manager, "binary_path", None)
        version_fn = getattr(engine_manager, "_binary_version", None)
        if not callable(binary_fn) or not callable(version_fn):
            return None
        binary = binary_fn()
        if not binary or not binary.exists():
            return None
        try:
            mtime = binary.stat().st_mtime_ns
        except OSError:
            return None
        if _sing_box_version_cache["mtime"] == mtime:
            return _sing_box_version_cache["version"]  # type: ignore[return-value]
        try:
            ver = version_fn(binary)
        except EngineError:
            ver = None
        _sing_box_version_cache["mtime"] = mtime
        _sing_box_version_cache["version"] = ver
        return ver

    def write_runtime_configs() -> tuple[bool, bool]:
        use_router = router_mode()
        config = generate_config(
            app_state.nodes,
            app_state.port_mappings,
            pools=app_state.pools,
            tls_profiles=app_state.tls_profiles,
            relay_listeners=app_state.relay_listeners,
            relay_routes=app_state.relay_routes,
            sing_box_version=cached_sing_box_version(),
            router_mode=use_router,
            include_clash_api=include_clash_api_for_next_start(),
        )
        config_written = _write_json_if_changed(SING_BOX_CONFIG_PATH, config)
        router_written = False
        if use_router and router_expected_ports():
            router_written = _write_json_if_changed(
                POOL_ROUTER_CONFIG_PATH,
                generate_pool_router_config(
                    app_state.port_mappings,
                    app_state.pools,
                    unhealthy_node_tags={
                        tag
                        for tag, result in app_state.latency_cache.items()
                        if not result.alive
                    },
                    extra_reserved_ports={listener.listen_port for listener in app_state.relay_listeners},
                ),
            )
        return config_written, router_written

    # Serialize full runtime restarts; concurrent restarts would race the
    # engine/router stop-start sequence and can strand orphan processes.
    runtime_restart_lock = asyncio.Lock()

    async def restart_runtime() -> tuple[bool, bool]:
        async with runtime_restart_lock:
            config_written, router_written = write_runtime_configs()
            await pool_router.stop()
            await engine_manager.start(SING_BOX_CONFIG_PATH)
            if router_mode() and router_expected_ports():
                await pool_router.start(POOL_ROUTER_CONFIG_PATH)
                await refresh_router_listener_ports()
            await wait_for_runtime_ports()
            return config_written, router_written

    _configured_ports_cache: dict[str, object] = {"mtime": None, "ports": []}

    def configured_ports() -> list[int]:
        if not SING_BOX_CONFIG_PATH.exists():
            _configured_ports_cache["mtime"] = None
            _configured_ports_cache["ports"] = []
            return []
        try:
            mtime = SING_BOX_CONFIG_PATH.stat().st_mtime_ns
        except OSError:
            return list(_configured_ports_cache["ports"])  # type: ignore[arg-type]
        if _configured_ports_cache["mtime"] == mtime:
            return list(_configured_ports_cache["ports"])  # type: ignore[arg-type]
        try:
            config = json.loads(SING_BOX_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return list(_configured_ports_cache["ports"])  # type: ignore[arg-type]
        ports = sorted(
            item.get("listen_port")
            for item in config.get("inbounds", [])
            if isinstance(item, dict) and isinstance(item.get("listen_port"), int)
        )
        _configured_ports_cache["mtime"] = mtime
        _configured_ports_cache["ports"] = ports
        return list(ports)

    def proxy_connect_host(request: Request | None = None) -> str:
        proxy_public_host = current_proxy_public_host()
        proxy_listen_host = current_proxy_listen_host()
        if proxy_public_host:
            return proxy_public_host
        if proxy_listen_host not in {"0.0.0.0", "::", ""}:
            return proxy_listen_host
        if request and request.url.hostname:
            return request.url.hostname
        return "127.0.0.1"

    def proxy_authority(port: int, request: Request | None = None) -> str:
        host = proxy_connect_host(request)
        formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"{formatted_host}:{port}"

    def cached_listening_ports(expected: list[int]) -> list[int]:
        """Return listening ports from the background cache (non-blocking)."""
        cached_ports = listening_ports_cache.get("ports") or set()
        if not isinstance(cached_ports, set):
            cached_ports = set(cached_ports)  # type: ignore[arg-type]
        return sorted(set(expected) & cached_ports)

    def engine_status_payload(request: Request | None = None) -> dict:
        payload = engine_manager.status().model_dump()
        payload["runtime_checked_at"] = getattr(engine_manager, "runtime_checked_at", None)
        expected = runtime_ports()
        router_expected = router_expected_ports()
        r_tcp = relay_tcp_ports()
        r_udp = relay_udp_ports()
        r_all = relay_ports()
        config_ports = [] if not expected and not payload["running"] else configured_ports()
        router = pool_router.payload()
        cached_udp = listening_ports_cache.get("udp_ports") or set()
        if not isinstance(cached_udp, set):
            cached_udp = set(cached_udp)  # type: ignore[arg-type]
        listening_udp = sorted(set(r_udp) & cached_udp) if payload["running"] else []
        missing_udp = sorted(set(r_udp) - set(listening_udp))

        if payload["running"] and router["running"]:
            relay_listening = set(cached_listening_ports(r_tcp)) | set(listening_udp)
            listening = sorted((set(router_expected) & router_listener_ports) | relay_listening)
        elif payload["running"] and router_mode() and router_expected:
            # Router mode with router expected & down: router ports aren"t served;
            # Relay ports bound directly by sing-box are still reported from cache.
            relay_listening = set(cached_listening_ports(r_tcp)) | set(listening_udp)
            listening = sorted(relay_listening)
        elif payload["running"]:
            # Never scan sockets on the request path; the runtime loop refreshes
            # listening_ports_cache every few seconds.
            listening = cached_listening_ports(expected)
        else:
            listening = []

        config_relay_ports = sorted(set(config_ports) & ({l.listen_port for l in app_state.relay_listeners} | set(r_all)))
        relay_matches = config_relay_ports == r_all
        if router_mode() and router_expected:
            config_matches = bool(router["running"]) and relay_matches
        else:
            config_matches = config_ports == expected

        payload["expected_ports"] = expected
        payload["config_ports"] = config_ports
        payload["config_matches_state"] = config_matches
        payload["listening_ports"] = listening
        payload["missing_ports"] = sorted(set(expected) - set(listening))
        payload["expected_count"] = len(expected)
        payload["listening_count"] = len(listening)
        payload["ready"] = bool(payload["running"]) and len(listening) == len(expected) and not missing_udp
        payload["listening_checked_at"] = listening_ports_cache.get("checked_at")
        payload["failed_listeners"] = router_failed_listeners if (router_mode() and router["running"]) else []
        payload["proxy_listen_host"] = current_proxy_listen_host()
        payload["proxy_public_host"] = current_proxy_public_host()
        payload["proxy_connect_host"] = proxy_connect_host(request)
        payload["pool_router"] = router
        payload["relay_listener_count"] = len(app_state.relay_listeners)
        payload["relay_route_count"] = len(app_state.relay_routes)
        payload["expected_udp_ports"] = r_udp
        payload["listening_udp_ports"] = listening_udp
        payload["missing_udp_ports"] = missing_udp
        return payload

    async def refresh_listening_ports_cache() -> list[int]:
        """Probe expected TCP and UDP ports off the event loop and publish to cache."""
        expected = runtime_ports()
        if not expected or not engine_manager.status().running:
            listening_ports_cache["ports"] = set()
            listening_ports_cache["udp_ports"] = set()
            listening_ports_cache["expected"] = expected
            listening_ports_cache["checked_at"] = time.time()
            return []
        router_expected = router_expected_ports()
        r_tcp = relay_tcp_ports()
        r_udp = relay_udp_ports()

        listening: set[int] = set()
        if router_expected:
            if router_mode():
                if pool_router.payload()["running"]:
                    await refresh_router_listener_ports()
                    listening.update(set(router_expected) & router_listener_ports)
            else:
                listening.update(await asyncio.to_thread(_listening_local_ports, router_expected))
        if r_tcp:
            listening.update(await asyncio.to_thread(_listening_local_ports, r_tcp))
        udp_listening: set[int] = set()
        if r_udp:
            pids_fn = getattr(engine_manager, "managed_pids", None)
            pids = (pids_fn() or None) if callable(pids_fn) else None
            udp_listening.update(await asyncio.to_thread(listening_udp_ports, r_udp, allowed_pids=pids))
            listening.update(udp_listening)

        listening_ports_cache["ports"] = listening
        listening_ports_cache["udp_ports"] = udp_listening
        listening_ports_cache["expected"] = list(expected)
        listening_ports_cache["checked_at"] = time.time()
        return sorted(listening)

    async def refresh_engine_runtime():
        refresh = getattr(engine_manager, "refresh_runtime_status", None)
        if not callable(refresh):
            return engine_manager.status()
        try:
            return await refresh()
        except Exception as exc:
            engine_manager.last_error = f"sing-box process discovery unavailable: {exc}"
            return engine_manager.status()

    def node_test_running() -> bool:
        return active_test_job["id"] is not None or test_job_lock.locked()

    def include_clash_api_for_next_start() -> bool:
        if engine_manager.status().running:
            return True
        port = configured_clash_api_port()
        if port is None:
            return False
        return _can_bind_tcp_port(port)

    def configured_clash_api_port() -> int | None:
        controller = current_clash_api_addr()
        match = re.search(r":(\d+)$", controller)
        if not match:
            return None
        return int(match.group(1))

    def configured_web_port() -> int:
        config = load_app_config()
        raw = os.environ.get("PPM_PORT") or config.get("port") or PORT
        try:
            return int(raw)
        except (TypeError, ValueError):
            return int(PORT)

    def configured_pool_router_control_port() -> int | None:
        controller = current_pool_router_control_addr()
        match = re.search(r":(\d+)$", controller)
        if not match:
            return None
        return int(match.group(1))

    def reserved_ports() -> dict[int, tuple[str, str]]:
        """Return project-owned ports that must not be assigned as proxy ports.

        Values are (reason, label) pairs used by diagnostics and assign/pool validation.
        """
        reserved: dict[int, tuple[str, str]] = {
            configured_web_port(): ("reserved-web", "Web 管理台端口"),
        }
        clash_port = configured_clash_api_port()
        if clash_port is not None:
            reserved[clash_port] = ("reserved-clash-api", "Clash API 控制端口")
        control_port = configured_pool_router_control_port()
        if control_port is not None:
            reserved[control_port] = ("reserved-pool-router", "Pool Router 控制端口")
        return reserved

    def port_diagnostic(
        port: int,
        *,
        clash_port: int | None = None,
        engine_running: bool | None = None,
        project_listening: set[int] | None = None,
        reserved: dict[int, tuple[str, str]] | None = None,
        pool_by_port: dict[int, ProxyPool] | None = None,
        tcp_info: dict[int, dict] | None = None,
    ) -> dict:
        if port < 1024 or port > 65535:
            return {"available": False, "reason": "invalid", "label": "端口无效"}
        if reserved is None:
            reserved = reserved_ports()
        # Keep the clash_port kwarg for older call sites/tests; merge into reserved map.
        if clash_port is not None and clash_port not in reserved:
            reserved = {
                **reserved,
                clash_port: ("reserved-clash-api", "Clash API 控制端口"),
            }
        if port in reserved:
            reason, label = reserved[port]
            return {"available": False, "reason": reason, "label": label}
        if pool_by_port is None:
            pool_by_port = {pool.listen_port: pool for pool in app_state.pools}
        relay_by_port = {item.listen_port: item for item in app_state.relay_listeners}
        if port in pool_by_port:
            pool = pool_by_port[port]
            return {
                "available": False,
                "reason": "project-pool",
                "label": f"已被节点池「{pool.name}」占用",
            }
        relay_by_port = {item.listen_port: item for item in app_state.relay_listeners}
        if port in relay_by_port:
            listener = relay_by_port[port]
            return {
                "available": False,
                "reason": "project-relay",
                "label": f"已被中转监听「{listener.name}」占用",
            }
        if engine_running is None:
            engine_running = engine_manager.status().running
        if project_listening is None:
            project_listening = set(_listening_local_ports([port])) if engine_running else set()
        if engine_running and port in project_listening:
            return {
                "available": False,
                "reason": "project-listening",
                "label": "本项目正在监听",
            }
        if _can_bind_tcp_port(port):
            return {
                "available": True,
                "reason": "available",
                "label": "可用",
            }
        return diagnose_bind_failure(port, tcp_info=tcp_info)

    async def local_proxy_port_open(port: int) -> bool:
        def check() -> bool:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                    return True
            except OSError:
                return False

        return await asyncio.to_thread(check)

    async def run_local_proxy_check(payload: LocalProxyCheckRequest) -> dict:
        proxy_url = (payload.proxy_url or "").strip()
        proxy_id = int(payload.port or 0)
        if not proxy_url:
            if not payload.port:
                raise ValueError("port or proxy_url is required")
            if payload.port < 1 or payload.port > 65535:
                raise ValueError("invalid port")
            if not await local_proxy_port_open(payload.port):
                return {
                    "id": int(payload.port),
                    "proxy_url": f"http://127.0.0.1:{payload.port}/",
                    "exit_ip": "",
                    "country": "",
                    "country_code": "",
                    "score": 0,
                    "grade": "ERR",
                    "summary": "本地代理端口未监听",
                    "items": [
                        {
                            "target": "base_connectivity",
                            "status": "fail",
                            "http_status": None,
                            "latency_ms": None,
                            "message": f"127.0.0.1:{payload.port} 未监听，请先启动或重启引擎",
                        }
                    ],
                }
            proxy_url = f"http://127.0.0.1:{payload.port}/"
        result = await check_proxy_quality(proxy_url, proxy_id, payload.timeout)
        base_failed = any(
            item.get("target") == "base_connectivity" and item.get("status") == "fail"
            for item in result.get("items") or []
        )
        if base_failed and not result.get("exit_ip"):
            result["grade"] = "ERR"
            result["score"] = 0
            result["error"] = next(
                (
                    item.get("message")
                    for item in result.get("items") or []
                    if item.get("target") == "base_connectivity" and item.get("status") == "fail"
                ),
                "base connectivity failed",
            )
        return result

    def allocate_available_ports(
        start_port: int,
        count: int,
        exclude: list[int],
        ignore_ports: list[int] | None = None,
    ) -> dict:
        if count < 0 or count > 1000:
            raise HTTPException(status_code=400, detail="Invalid allocation count")
        if start_port < 1024 or start_port > 65535:
            raise HTTPException(status_code=400, detail=f"Invalid start port: {start_port}")
        # Caller-provided excludes (UI drafts) plus every port this app already owns,
        # minus mapped ports explicitly marked as pending release/reassignment.
        excluded = {int(port) for port in exclude}
        ignored = {int(port) for port in (ignore_ports or [])}
        mapped_set = set(mapped_ports())
        active_mapped = mapped_set - ignored
        pool_by_port = {pool.listen_port: pool for pool in app_state.pools}
        relay_by_port = {item.listen_port: item for item in app_state.relay_listeners}
        reserved = reserved_ports()
        engine_running = engine_manager.status().running
        if not engine_running:
            project_listening: set[int] = set()
        elif router_mode():
            project_listening = set(router_listener_ports) if pool_router.payload()["running"] else set()
        else:
            project_listening = set(cached_listening_ports(mapped_ports()))
        ports: list[int] = []
        skipped: dict[str, dict] = {}
        tcp_info: dict[int, dict] | None = None
        port = start_port
        probes = 0
        # Cap actual OS bind probes (do not burn budget skipping already-known exclusions/mappings).
        max_probes = max(count * 20, 512)
        while len(ports) < count and port <= 65535 and probes < max_probes:
            if port in excluded:
                skipped.setdefault(
                    str(port),
                    {"available": False, "reason": "excluded", "label": "已排除"},
                )
                port += 1
                continue
            if port in reserved:
                reason, label = reserved[port]
                skipped[str(port)] = {"available": False, "reason": reason, "label": label}
                port += 1
                continue
            if port in pool_by_port:
                skipped[str(port)] = {
                    "available": False,
                    "reason": "project-pool",
                    "label": f"已被节点池「{pool_by_port[port].name}」占用",
                }
                port += 1
                continue
            if port in relay_by_port:
                skipped[str(port)] = {
                    "available": False,
                    "reason": "project-relay",
                    "label": f"已被中转监听「{relay_by_port[port].name}」占用",
                }
                port += 1
                continue
            if port in active_mapped:
                skipped[str(port)] = {
                    "available": False,
                    "reason": "project-mapped",
                    "label": "已分配端口",
                }
                port += 1
                continue
            if port in ignored and port in mapped_set:
                if engine_running and port in project_listening:
                    ports.append(port)
                    port += 1
                    continue
                probes += 1
                if engine_running and port not in project_listening and not _can_bind_tcp_port(port):
                    skipped[str(port)] = {
                        "available": False,
                        "reason": "project-mapped-conflict",
                        "label": "已分配但被其他程序占用",
                    }
                    port += 1
                    continue
                if _can_bind_tcp_port(port):
                    ports.append(port)
                else:
                    if tcp_info is None:
                        tcp_info = inspect_tcp_ports(range(port, min(65536, port + 256)))
                    skipped[str(port)] = diagnose_bind_failure(port, tcp_info=tcp_info)
                port += 1
                continue
            probes += 1
            if not _can_bind_tcp_port(port):
                if tcp_info is None:
                    tcp_info = inspect_tcp_ports(range(port, min(65536, port + 256)))
                skipped[str(port)] = diagnose_bind_failure(port, tcp_info=tcp_info)
            else:
                ports.append(port)
            port += 1
        if len(ports) < count:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Could not allocate {count} ports from {start_port}; "
                    f"found {len(ports)} available ports after probing {probes} candidates."
                ),
            )
        return {"ports": ports, "skipped": skipped}

    def clear_runtime_port_caches(*, expected_ports: list[int] | None = None) -> None:
        nonlocal router_listener_ports, router_failed_listeners
        router_listener_ports = set()
        router_failed_listeners = []
        listening_ports_cache["ports"] = set()
        listening_ports_cache["udp_ports"] = set()
        listening_ports_cache["expected"] = (
            list(expected_ports) if expected_ports is not None else runtime_ports()
        )
        listening_ports_cache["checked_at"] = time.time()

    async def wait_for_ports_released(
        ports: list[int],
        timeout_seconds: float = 1.5,
        *,
        udp_ports: list[int] | None = None,
    ) -> None:
        tcp_targets = sorted({int(port) for port in ports if 1024 <= int(port) <= 65535})
        udp_targets = sorted({int(port) for port in (udp_ports or []) if 1024 <= int(port) <= 65535})
        if not tcp_targets and not udp_targets:
            return
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            pending_tcp, pending_udp = await asyncio.to_thread(
                lambda: (
                    [port for port in tcp_targets if not _can_bind_tcp_port(port)],
                    [port for port in udp_targets if not _can_bind_udp_port(port)],
                )
            )
            if (not pending_tcp and not pending_udp) or asyncio.get_running_loop().time() >= deadline:
                return
            await asyncio.sleep(0.02)

    async def wait_for_runtime_ports(timeout_seconds: float = 8.0) -> None:
        expected = runtime_ports()
        if not expected:
            return
        router_expected = router_expected_ports()
        r_tcp = relay_tcp_ports()
        r_udp = relay_udp_ports()
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            listening: set[int] = set()
            if router_expected:
                if router_mode():
                    if pool_router.payload()["running"]:
                        await refresh_router_listener_ports()
                        listening.update(set(router_expected) & router_listener_ports)
                else:
                    listening.update(await asyncio.to_thread(_listening_local_ports, router_expected))
            if r_tcp:
                listening.update(await asyncio.to_thread(_listening_local_ports, r_tcp))
            udp_listening: set[int] = set()
            if r_udp:
                pids_fn = getattr(engine_manager, "managed_pids", None)
                pids = (pids_fn() or None) if callable(pids_fn) else None
                udp_listening.update(await asyncio.to_thread(listening_udp_ports, r_udp, allowed_pids=pids))
                listening.update(udp_listening)
            listening_ports_cache["ports"] = set(listening)
            listening_ports_cache["udp_ports"] = set(udp_listening)
            listening_ports_cache["expected"] = list(expected)
            listening_ports_cache["checked_at"] = time.time()
            if len(listening) == len(expected) and len(udp_listening) == len(r_udp):
                return
            await asyncio.sleep(0.04)

    async def refresh_router_listener_ports() -> dict:
        nonlocal router_listener_ports, router_failed_listeners
        status = await pool_router.status()
        listening: set[int] = set()
        for listener in status.get("listeners") or []:
            address = str(listener.get("listen") or "")
            try:
                listening.add(int(address.rsplit(":", 1)[-1]))
            except ValueError:
                continue
        router_listener_ports = listening
        router_failed_listeners = status.get("failed_listeners") or []
        return status

    async def refresh_pool_router_runtime() -> dict:
        try:
            return await pool_router.refresh_runtime_payload()
        except Exception as exc:
            pool_router.last_error = f"Pool router process discovery unavailable: {exc}"
            return pool_router.payload()

    def traffic_router_payload() -> dict:
        return {**pool_router.payload(), **router_telemetry}

    async def sample_router_traffic() -> None:
        now_ts = time.time()
        now = int(now_ts)
        router_running = bool(pool_router.payload()["running"])
        engine_status = engine_manager.status()
        engine_running = bool(engine_status.running)

        step_router_up = 0
        step_router_down = 0
        router_live_active = 0
        router_port_active: dict[str, int] = {}
        router_pool_active: dict[str, int] = {}
        router_node_active: dict[str, int] = {}
        step_other_up = 0
        step_other_down = 0
        clash_live_active = 0
        sampled_any = False

        # 1. Sample Go pool-router (covers router-mode local port mappings & pools)
        if not router_running:
            router_prev_totals.clear()
            router_telemetry.update({
                "telemetry_stale": False,
                "telemetry_error": None,
                "telemetry_checked_at": now,
            })
        else:
            try:
                status = await refresh_router_listener_ports()
                sampled_any = True
                for listener in status.get("listeners") or []:
                    listener_id = str(listener.get("id") or "")
                    if listener_id.startswith("port-"):
                        entity_type, entity_id = "port", listener_id.removeprefix("port-")
                    elif listener_id.startswith("pool-"):
                        entity_type, entity_id = "pool", listener_id.removeprefix("pool-")
                    else:
                        continue
                    up = int(listener.get("upload") or 0)
                    down = int(listener.get("download") or 0)
                    act = int(listener.get("active") or 0)
                    router_live_active += act
                    if act > 0:
                        if entity_type == "port":
                            router_port_active[entity_id] = router_port_active.get(entity_id, 0) + act
                        else:
                            router_pool_active[entity_id] = router_pool_active.get(entity_id, 0) + act
                    src_key = f"listener:{listener_id}"
                    prev_pair = router_prev_totals.get(src_key)
                    if prev_pair is not None:
                        step_router_up += max(0, up - prev_pair[0]) if up >= prev_pair[0] else 0
                        step_router_down += max(0, down - prev_pair[1]) if down >= prev_pair[1] else 0
                    router_prev_totals[src_key] = (up, down)
                    await asyncio.to_thread(
                        traffic_store.sample,
                        source_key=src_key, entity_type=entity_type, entity_id=entity_id,
                        upload=up, download=down, active=act,
                        selections=int(listener.get("selections") or 0), now=now,
                    )
                    for backend in listener.get("backends") or []:
                        node_tag = str(backend.get("id") or "")
                        if not node_tag:
                            continue
                        b_act = int(backend.get("active") or 0)
                        if b_act > 0:
                            router_node_active[node_tag] = router_node_active.get(node_tag, 0) + b_act
                        await asyncio.to_thread(
                            traffic_store.sample,
                            source_key=f"backend:{listener_id}:{node_tag}", entity_type="node", entity_id=node_tag,
                            upload=int(backend.get("upload") or 0), download=int(backend.get("download") or 0),
                            active=b_act, selections=int(backend.get("selections") or 0), now=now,
                        )
                router_telemetry.update({
                    "telemetry_stale": False,
                    "telemetry_error": None,
                    "telemetry_checked_at": now,
                    "telemetry_sampled_at": now,
                })
            except PoolRouterError as exc:
                router_telemetry.update({
                    "telemetry_stale": True,
                    "telemetry_error": str(exc),
                    "telemetry_checked_at": now,
                })

        # 2. Sample sing-box Clash API (captures VPS relay-* routes AND local port-* fallback when pool-router is not running)
        if not engine_running:
            clash_conn_tracker["pid"] = None
            clash_conn_tracker["conns"] = {}
            clash_conn_tracker["total_up"] = 0
            clash_conn_tracker["total_down"] = 0
            clash_conn_tracker["total_seeded"] = False
            clash_conn_tracker["last_relay_id"] = None
            clash_conn_tracker["last_relay_ts"] = 0.0
            clash_conn_tracker["last_port_id"] = None
            clash_conn_tracker["rate_samples"] = []
            clash_conn_tracker["live_relay_active"] = {}
            clash_conn_tracker["live_port_active"] = {}
            clash_conn_tracker["live_pool_active"] = {}
            clash_conn_tracker["live_node_active"] = {}
            router_telemetry["live_active"] = 0
            router_telemetry["live_upload_rate"] = 0.0
            router_telemetry["live_download_rate"] = 0.0
            return

        current_pid = engine_status.pid
        if clash_conn_tracker["pid"] != current_pid:
            clash_conn_tracker["pid"] = current_pid
            clash_conn_tracker["conns"] = {}
            clash_conn_tracker["total_up"] = 0
            clash_conn_tracker["total_down"] = 0
            clash_conn_tracker["total_seeded"] = False
            clash_conn_tracker["last_relay_id"] = None
            clash_conn_tracker["last_relay_ts"] = 0.0
            clash_conn_tracker["last_port_id"] = None
            clash_conn_tracker["live_relay_active"] = {}
            clash_conn_tracker["live_port_active"] = {}
            clash_conn_tracker["live_pool_active"] = {}
            clash_conn_tracker["live_node_active"] = {}

        listeners_by_id = {item.id: item for item in app_state.relay_listeners if item.enabled}
        routes_by_listener: dict[str, list] = {}
        enabled_relays: list = []
        for route in app_state.relay_routes:
            if route.enabled and route.listener_id in listeners_by_id:
                routes_by_listener.setdefault(route.listener_id, []).append(route)
                enabled_relays.append(route)
        routes_by_id = {route.id: route for route in enabled_relays}
        node_tags = {node.tag for node in app_state.nodes}
        clash_relay_active: dict[str, int] = {}
        clash_port_active: dict[str, int] = {}
        clash_node_active: dict[str, int] = {}

        if enabled_relays or (not router_running and app_state.port_mappings):
            try:
                client = get_clash_api_client()
                resp = await client.get(f"http://{current_clash_api_addr()}/connections", timeout=1.5)
                if resp.status_code == 200:
                    payload = resp.json()
                    sampled_any = True
                    seen = clash_conn_tracker["conns"]
                    new_seen: dict[str, tuple[int, int]] = {}
                    sum_conn_du = 0
                    sum_conn_dd = 0
                    relay_up: dict[str, int] = {r.id: 0 for r in enabled_relays}
                    relay_down: dict[str, int] = {r.id: 0 for r in enabled_relays}
                    relay_active: dict[str, int] = {r.id: 0 for r in enabled_relays}
                    port_up: dict[str, int] = {str(p): 0 for p in app_state.port_mappings} if not router_running else {}
                    port_down: dict[str, int] = {str(p): 0 for p in app_state.port_mappings} if not router_running else {}
                    port_active: dict[str, int] = {str(p): 0 for p in app_state.port_mappings} if not router_running else {}
                    node_up: dict[str, int] = {}
                    node_down: dict[str, int] = {}
                    node_active: dict[str, int] = {}

                    for conn in payload.get("connections") or []:
                        cid = str(conn.get("id") or "")
                        cu = int(conn.get("upload") or 0)
                        cd = int(conn.get("download") or 0)
                        pu, pd = seen.get(cid, (0, 0))
                        du = (cu - pu) if cu >= pu else cu
                        dd = (cd - pd) if cd >= pd else cd
                        if cid:
                            new_seen[cid] = (cu, cd)
                        sum_conn_du += du
                        sum_conn_dd += dd

                        inbound, inbound_user = _extract_clash_conn_identity(conn)
                        chains = [str(ch) for ch in (conn.get("chains") or [])]

                        if inbound.startswith("relay-in-") or inbound.startswith("relay-"):
                            lid = (
                                inbound.removeprefix("relay-in-")
                                if inbound.startswith("relay-in-")
                                else inbound.removeprefix("relay-")
                            )
                            listener = listeners_by_id.get(lid)
                            candidates = routes_by_listener.get(lid) or []
                            matched = None
                            if candidates:
                                if len(candidates) == 1 or (listener and effective_single_user(listener)):
                                    matched = candidates[0]
                                elif inbound_user:
                                    matched = next((r for r in candidates if r.auth_user == inbound_user), None)
                                else:
                                    matched = candidates[0]
                            if matched:
                                rid = matched.id
                                relay_up[rid] = relay_up.get(rid, 0) + du
                                relay_down[rid] = relay_down.get(rid, 0) + dd
                                relay_active[rid] = relay_active.get(rid, 0) + 1
                                clash_live_active += 1
                                step_other_up += du
                                step_other_down += dd
                                if du > 0 or dd > 0 or clash_conn_tracker["last_relay_id"] is None:
                                    clash_conn_tracker["last_relay_id"] = rid
                                    clash_conn_tracker["last_relay_ts"] = now_ts
                                if matched.target_type == "node":
                                    out_tag = matched.target_node_tag
                                elif matched.target_type == "selector":
                                    out_tag = next((ch for ch in chains if ch in node_tags), None)
                                else:
                                    out_tag = None
                                if out_tag:
                                    node_up[out_tag] = node_up.get(out_tag, 0) + du
                                    node_down[out_tag] = node_down.get(out_tag, 0) + dd
                                    node_active[out_tag] = node_active.get(out_tag, 0) + 1
                        elif inbound.startswith("port-") and not router_running:
                            pid_port = inbound.removeprefix("port-")
                            port_up[pid_port] = port_up.get(pid_port, 0) + du
                            port_down[pid_port] = port_down.get(pid_port, 0) + dd
                            port_active[pid_port] = port_active.get(pid_port, 0) + 1
                            clash_live_active += 1
                            step_other_up += du
                            step_other_down += dd
                            clash_conn_tracker["last_port_id"] = pid_port
                            mapping = app_state.port_mappings.get(pid_port)
                            out_tag = next((ch for ch in chains if ch in node_tags), None) or (mapping.node_tag if mapping else None)
                            if out_tag:
                                node_up[out_tag] = node_up.get(out_tag, 0) + du
                                node_down[out_tag] = node_down.get(out_tag, 0) + dd
                                node_active[out_tag] = node_active.get(out_tag, 0) + 1

                    clash_conn_tracker["conns"] = new_seen

                    # Reconcile ultra-short connections that opened and closed between 3s polls.
                    # Only apply global residual after seeding the running sing-box PID baseline
                    # so restarting the web server never dumps historical cumulative traffic into 1 minute.
                    sb_up = int(payload.get("uploadTotal") or 0)
                    sb_down = int(payload.get("downloadTotal") or 0)
                    was_seeded = bool(clash_conn_tracker.get("total_seeded"))
                    prev_su = int(clash_conn_tracker["total_up"] or 0)
                    prev_sd = int(clash_conn_tracker["total_down"] or 0)
                    global_du = ((sb_up - prev_su) if sb_up >= prev_su else sb_up) if was_seeded else 0
                    global_dd = ((sb_down - prev_sd) if sb_down >= prev_sd else sb_down) if was_seeded else 0
                    clash_conn_tracker["total_up"] = sb_up
                    clash_conn_tracker["total_down"] = sb_down
                    clash_conn_tracker["total_seeded"] = True

                    residual_du = max(0, global_du - sum_conn_du - step_router_up)
                    residual_dd = max(0, global_dd - sum_conn_dd - step_router_down)
                    if (residual_du > 0 or residual_dd > 0) and enabled_relays and (router_running or not app_state.port_mappings):
                        active_byte_rids = [rid for rid in relay_up if (relay_up[rid] + relay_down[rid]) > 0]
                        active_conn_rids = [rid for rid in relay_active if relay_active[rid] > 0]
                        if len(enabled_relays) == 1:
                            weights: dict[str, int] = {enabled_relays[0].id: 1}
                        elif active_byte_rids:
                            weights = {rid: relay_up[rid] + relay_down[rid] for rid in active_byte_rids}
                        elif active_conn_rids:
                            weights = {rid: relay_active[rid] for rid in active_conn_rids}
                        elif (
                            clash_conn_tracker["last_relay_id"] in routes_by_id
                            and (now_ts - float(clash_conn_tracker.get("last_relay_ts") or 0.0)) <= 120.0
                        ):
                            weights = {str(clash_conn_tracker["last_relay_id"]): 1}
                        else:
                            weights = {}

                        total_w = sum(weights.values())
                        if total_w > 0:
                            items_w = list(weights.items())
                            rem_u, rem_d = residual_du, residual_dd
                            for idx_w, (rid, w) in enumerate(items_w):
                                if idx_w == len(items_w) - 1:
                                    add_u, add_d = rem_u, rem_d
                                else:
                                    add_u = (residual_du * w) // total_w
                                    add_d = (residual_dd * w) // total_w
                                    rem_u -= add_u
                                    rem_d -= add_d
                                relay_up[rid] = relay_up.get(rid, 0) + add_u
                                relay_down[rid] = relay_down.get(rid, 0) + add_d
                                target_route = routes_by_id.get(rid)
                                if target_route and target_route.target_type == "node" and target_route.target_node_tag:
                                    ot = target_route.target_node_tag
                                    node_up[ot] = node_up.get(ot, 0) + add_u
                                    node_down[ot] = node_down.get(ot, 0) + add_d
                            step_other_up += residual_du
                            step_other_down += residual_dd
                    elif (residual_du > 0 or residual_dd > 0) and not router_running and not enabled_relays and len(app_state.port_mappings) == 1:
                        only_port = next(iter(app_state.port_mappings))
                        port_up[only_port] = port_up.get(only_port, 0) + residual_du
                        port_down[only_port] = port_down.get(only_port, 0) + residual_dd
                        step_other_up += residual_du
                        step_other_down += residual_dd
                        only_node = app_state.port_mappings[only_port].node_tag
                        if only_node:
                            node_up[only_node] = node_up.get(only_node, 0) + residual_du
                            node_down[only_node] = node_down.get(only_node, 0) + residual_dd

                    clash_relay_active = {k: v for k, v in relay_active.items() if v > 0}
                    clash_port_active = {k: v for k, v in port_active.items() if v > 0}
                    clash_node_active = {k: v for k, v in node_active.items() if v > 0}

                    delta_entries: list[tuple[str, str, int, int, int]] = []
                    for r in enabled_relays:
                        u, d, a = relay_up.get(r.id, 0), relay_down.get(r.id, 0), relay_active.get(r.id, 0)
                        if u > 0 or d > 0 or a > 0:
                            delta_entries.append(("relay", r.id, u, d, a))
                    if not router_running:
                        for pid_port in port_up:
                            u, d, a = port_up[pid_port], port_down.get(pid_port, 0), port_active.get(pid_port, 0)
                            if u > 0 or d > 0 or a > 0:
                                delta_entries.append(("port", pid_port, u, d, a))
                    for ntag in set(node_up) | set(node_down) | set(node_active):
                        u, d, a = node_up.get(ntag, 0), node_down.get(ntag, 0), node_active.get(ntag, 0)
                        if u > 0 or d > 0 or a > 0:
                            delta_entries.append(("node", ntag, u, d, a))
                    if delta_entries:
                        await asyncio.to_thread(traffic_store.record_deltas, delta_entries, now=now)
                    router_telemetry["telemetry_sampled_at"] = now
            except Exception:
                logger.debug("sing-box clash API traffic probe unavailable", exc_info=True)

        clash_conn_tracker["live_relay_active"] = clash_relay_active
        clash_conn_tracker["live_port_active"] = router_port_active if router_running else clash_port_active
        clash_conn_tracker["live_pool_active"] = router_pool_active
        merged_node_active = dict(router_node_active)
        for ntag, cnt in clash_node_active.items():
            merged_node_active[ntag] = merged_node_active.get(ntag, 0) + cnt
        clash_conn_tracker["live_node_active"] = merged_node_active

        # 3. Compute live active & 15s sliding transfer rates
        samples = [
            (ts, up_b, down_b)
            for ts, up_b, down_b in clash_conn_tracker["rate_samples"]
            if now_ts - ts <= 15.0
        ]
        samples.append((now_ts, step_router_up + step_other_up, step_router_down + step_other_down))
        clash_conn_tracker["rate_samples"] = samples
        span = max(3.0, now_ts - samples[0][0]) if len(samples) >= 2 else 3.0
        router_telemetry["live_active"] = router_live_active + clash_live_active
        router_telemetry["live_upload_rate"] = sum(item[1] for item in samples) / span
        router_telemetry["live_download_rate"] = sum(item[2] for item in samples) / span
        if sampled_any:
            router_telemetry["telemetry_checked_at"] = now

    router_monitor_failures = 0

    async def router_runtime_tick() -> None:
        nonlocal router_monitor_failures
        if runtime_restart_lock.locked():
            return
        await refresh_pool_router_runtime()
        if (
            router_monitor_failures >= 3
            and router_mode()
            and engine_manager.status().running
            and bool(router_expected_ports())
            and not pool_router.payload()["running"]
        ):
            # Slow down outside the restart lock so transient crash storms
            # do not block explicit user start/stop calls.
            pool_router.last_error = "Pool router crashed repeatedly; retrying every 60s"
            logger.error("Pool router crashed %d times in a row; retry slowed to 60s", router_monitor_failures)
            await asyncio.sleep(55)
        async with runtime_restart_lock:
            # The router must serve only when the engine runs in router mode with
            # local mappings or pools (Relay-only mode is served directly by sing-box).
            should_run = (
                router_mode()
                and engine_manager.status().running
                and bool(router_expected_ports())
            )
            if not should_run:
                router_monitor_failures = 0
                if pool_router.payload()["running"]:
                    try:
                        await pool_router.stop()
                    except PoolRouterError:
                        logger.warning("Failed to stop idle pool router", exc_info=True)
                return
            if pool_router.payload()["running"]:
                router_monitor_failures = 0
                return
            router_monitor_failures += 1
            try:
                # Regenerate configs from current state first so a stale or
                # corrupted pool-router.json on disk cannot resurrect the router
                # with the wrong listener set.
                write_runtime_configs()
                await pool_router.start(POOL_ROUTER_CONFIG_PATH)
                await refresh_router_listener_ports()
                router_monitor_failures = 0
            except (ConfigError, PoolRouterError):
                logger.warning("Pool router auto-restart failed", exc_info=True)

    async def router_runtime_loop() -> None:
        while True:
            await asyncio.sleep(performance.runtime_poll_interval_seconds)
            try:
                await router_runtime_tick()
            except Exception:
                logger.exception("Router runtime loop iteration failed")

    async def engine_runtime_loop() -> None:
        while True:
            try:
                await refresh_engine_runtime()
                await refresh_listening_ports_cache()
            except Exception:
                # Keep the loop alive; a single probe failure must not stop status updates.
                logger.warning("Engine runtime probe failed", exc_info=True)
            await asyncio.sleep(performance.runtime_poll_interval_seconds)

    async def traffic_sampling_loop() -> None:
        last_prune = {"at": 0.0}
        while True:
            try:
                await sample_router_traffic()
            except PoolRouterError:
                pass
            except Exception:
                logger.warning("Traffic sampling failed", exc_info=True)
            if time.time() - last_prune["at"] >= 3600:
                last_prune["at"] = time.time()
                try:
                    removed = await asyncio.to_thread(traffic_store.prune)
                    if removed:
                        logger.info("Pruned %d expired traffic buckets", removed)
                except Exception:
                    logger.warning("Traffic prune failed", exc_info=True)
            active_interval = max(1, performance.traffic_sample_interval_seconds)
            idle_interval = max(10, active_interval * 2)
            interval = active_interval if (engine_manager.status().running or pool_router.payload()["running"]) else idle_interval
            await asyncio.sleep(interval)

    def assigned_tags_for_ports(ports: list[int] | None = None) -> list[tuple[str, int]]:
        port_by_tag = {mapping.node_tag: int(port) for port, mapping in app_state.port_mappings.items()}
        requested_ports = set(ports or [])
        if requested_ports:
            return [
                (tag, port)
                for tag, port in port_by_tag.items()
                if port in requested_ports
            ]
        return list(port_by_tag.items())

    async def validate_assigned_tag(tag: str, port: int, urls: list[str] | None):
        targets = default_port_validation_urls(urls)
        if not engine_manager.status().running:
            target_results = [
                {
                    "url": url,
                    "ok": False,
                    "status_code": None,
                    "elapsed_ms": None,
                    "body_preview": "",
                    "error": "sing-box is not running",
                }
                for url in targets
            ]
            return tag, port, {
                "alive": False,
                "error": "sing-box is not running",
                "delay": None,
                "target_url": targets[0] if targets else None,
            }, {
                "node_tag": tag,
                "exit_ip": None,
                "targets": target_results,
            }
        target_results = await validate_proxy_targets(port, targets)
        ok_targets = [item for item in target_results if item.get("ok")]
        first_ok = ok_targets[0] if ok_targets else None
        first_target = first_ok or (target_results[0] if target_results else None)
        exit_ip = _extract_ip_from_targets(target_results)
        if not exit_ip and first_ok:
            try:
                exit_result = await asyncio.wait_for(query_exit_ip(port, app_state, engine_manager), timeout=3.0)
                exit_ip = exit_result.ip
                if exit_ip:
                    app_state.exit_ip_cache[str(port)] = exit_result
            except Exception:
                exit_ip = None
        geoip = geoip_payload_with_summaries(exit_ip) if exit_ip else None
        if exit_ip and not geoip:
            schedule_geoip_lookup(exit_ip)
        result = {
            "alive": bool(first_ok),
            "delay": first_ok.get("elapsed_ms") if first_ok else None,
            "exit_ip": exit_ip,
            "geoip": geoip,
            "test_port": None,
            "target_url": first_target.get("url") if first_target else None,
            "status_code": first_target.get("status_code") if first_target else None,
            "body_preview": first_target.get("body_preview") if first_target else None,
            "error": None if first_ok else _first_target_error(target_results),
        }
        return tag, port, result, {
            "node_tag": tag,
            "exit_ip": exit_ip,
            "geoip": geoip,
            "targets": target_results,
        }

    def store_port_test_result(tag: str, port: int | None, result: dict, detail: dict | None) -> None:
        result = enrich_result_dict(result)
        if tag in node_by_tag():
            app_state.latency_cache[tag] = LatencyResult.model_validate(result)
        if port and detail and detail.get("exit_ip"):
            geoip = geoip_payload_with_summaries(detail["exit_ip"])
            if geoip:
                detail["geoip"] = geoip
            app_state.exit_ip_cache[str(port)] = ExitIpCache(ip=detail["exit_ip"], geoip=geoip, error=None)
            schedule_geoip_lookup(detail["exit_ip"])

    @app.get("/", response_class=HTMLResponse)
    async def index():
        index_path = TEMPLATES_DIR / "index.html"
        if not index_path.exists():
            return HTMLResponse("<h1>Proxy Pool Manager</h1>")
        asset_paths = [STATIC_DIR / "style.css", STATIC_DIR / "helpers.js", STATIC_DIR / "app.js"]
        asset_stamp = max((path.stat().st_mtime_ns for path in asset_paths if path.exists()), default=0)
        html = index_path.read_text(encoding="utf-8").replace("__ASSET_VERSION__", f"{ASSET_VERSION}-{asset_stamp}")
        return HTMLResponse(html)

    auth_ctx = AuthContext(
        sessions=auth_sessions,
        failures=auth_failures,
        auth_enabled=auth_enabled,
        admin_key=admin_key,
        cookie_name=auth_cookie_name,
        cookie_secure=auth_cookie_secure,
        trust_proxy=auth_trust_proxy,
        session_ttl_seconds=AUTH_SESSION_TTL_SECONDS,
    )
    app.include_router(create_auth_router(auth_ctx))
    relay_ctx = RelayContext(
        get_state=lambda: app_state,
        refresh_state_from_disk=refresh_state_from_disk,
        save_async=save_async,
        engine_manager=engine_manager,
        pool_router=pool_router,
        traffic_store=traffic_store,
        reserved_ports=reserved_ports,
        mapped_ports=mapped_ports,
        proxy_connect_host=proxy_connect_host,
        node_test_running=node_test_running,
        test_job_lock=test_job_lock,
        restart_runtime=restart_runtime,
        engine_status_payload=engine_status_payload,
        wait_for_ports_released=wait_for_ports_released,
        clear_runtime_port_caches=clear_runtime_port_caches,
        can_bind_tcp=lambda p: _can_bind_tcp_port(p),
        can_bind_udp=lambda p: _can_bind_udp_port(p),
        runtime_ports=runtime_ports,
        geoip_payload_with_summaries=geoip_payload_with_summaries,
        enrich_geoip_now=enrich_geoip_now,
    )
    app.include_router(create_relay_router(relay_ctx))

    def _status_payload(request: Request | None = None, *, engine_status: dict | None = None) -> dict:
        resolved_engine_status = engine_status if engine_status is not None else engine_status_payload(request)
        return {
            "service": "ok",
            "store_warning": state_store.warning,
            "node_count": len(app_state.nodes),
            "mapping_count": len(app_state.port_mappings),
            "pool_count": len(app_state.pools),
            "subscription": subscription_payload(),
            "web": {
                "pid": os.getpid(),
                "started_at": web_started_at,
                "asset_version": ASSET_VERSION,
            },
            "performance": performance.__dict__,
            "engine": resolved_engine_status,
            **resolved_engine_status,
        }

    def _ports_payload() -> dict:
        by_tag = node_by_tag()
        response = {}
        for port, mapping in app_state.port_mappings.items():
            node = by_tag.get(mapping.node_tag)
            latency = app_state.latency_cache.get(mapping.node_tag)
            exit_cache = app_state.exit_ip_cache.get(port)
            exit_ip = exit_cache.ip if exit_cache else None
            geoip = exit_cache.geoip if exit_cache else None
            if exit_ip and not geoip:
                geoip = geoip_payload_with_summaries(exit_ip)
                if geoip and exit_cache:
                    exit_cache.geoip = geoip
                else:
                    schedule_geoip_lookup(exit_ip)
            response[port] = {
                "node_tag": mapping.node_tag,
                "node_name": node.name if node else None,
                "type": node.type if node else None,
                "exit_ip": exit_ip,
                "geoip": geoip,
                "latency": attach_geoip_to_result(latency).model_dump() if latency else None,
                "local_proxy_check": app_state.local_proxy_check_results.get(port),
            }
        local_checks = {
            port: app_state.local_proxy_check_results.get(port)
            for port in response
            if app_state.local_proxy_check_results.get(port)
        }
        return {"ports": response, "local_proxy_checks": local_checks}

    def _serialize_nodes(values: list) -> list[dict]:
        return [
            {
                **node.model_dump(exclude={"outbound"}),
                "latency": attach_geoip_to_result(app_state.latency_cache.get(node.tag)).model_dump()
                if node.tag in app_state.latency_cache
                else None,
                "ip_intel": app_state.ip_recon_summaries[node.tag].model_dump()
                if node.tag in app_state.ip_recon_summaries
                else None,
            }
            for node in values
        ]

    def sort_nodes_by_ip_quality(values: list[ProxyNode]) -> list[ProxyNode]:
        def key(node: ProxyNode):
            intel = app_state.ip_recon_summaries.get(node.tag)
            lat = app_state.latency_cache.get(node.tag)
            dead = bool(lat and not lat.alive)
            delay = lat.delay if (lat and lat.alive and lat.delay is not None) else 10**9
            if intel:
                tier = 1 if dead else 0
                high_risk = 1 if intel.score >= 60 else 0
                if intel.ip_type in {"residential", "mobile"}:
                    type_bonus = -28
                    type_rank = 0
                elif intel.ip_type in {"business", "education", "government"}:
                    type_bonus = -12
                    type_rank = 1
                elif intel.ip_type == "hosting":
                    type_bonus = 0
                    type_rank = 2
                else:
                    type_bonus = 0
                    type_rank = 3
                if intel.is_broadcast is False:
                    native_bonus = -14
                    native_rank = 0
                elif intel.is_broadcast is True:
                    native_bonus = 6
                    native_rank = 2
                else:
                    native_bonus = 0
                    native_rank = 1
                composite = intel.score + type_bonus + native_bonus
                return (tier, high_risk, composite, intel.score, type_rank, native_rank, delay, node.name.lower())
            tier = 3 if dead else 2
            return (tier, 1, 999, 999, 9, 9, delay, node.name.lower())

        return sorted(values, key=key)

    @app.get("/api/status")
    async def status(request: Request):
        refresh_state_from_disk()
        engine_status = engine_status_payload(request)
        return _status_payload(request, engine_status=engine_status)

    @app.get("/api/bootstrap")
    async def bootstrap_snapshot(
        request: Request,
        page: int = 1,
        page_size: int = 50,
        group_id: str | None = None,
        status: str | None = None,
        query: str | None = None,
        sort: str = "quality",
    ):
        refresh_state_from_disk()
        status_data = _status_payload(request)
        all_nodes = list(app_state.nodes)
        serialized_by_tag = {item["tag"]: item for item in _serialize_nodes(all_nodes)}

        filtered = all_nodes
        if group_id:
            group = next((item for item in app_state.node_groups if item.id == group_id), None)
            allowed = set(group.node_tags) if group else set()
            filtered = [node for node in filtered if node.tag in allowed]
        if status in {"alive", "failed", "untested"}:
            def _status_ok(node):
                result = app_state.latency_cache.get(node.tag)
                return (
                    (status == "alive" and bool(result and result.alive))
                    or (status == "failed" and bool(result and not result.alive))
                    or (status == "untested" and result is None)
                )
            filtered = [node for node in filtered if _status_ok(node)]
        normalized_query = (query or "").strip().lower()
        if normalized_query:
            filtered = [
                node
                for node in filtered
                if normalized_query in f"{node.name} {node.original_name or ''} {node.tag} {node.type} {node.server} {node.server_port}".lower()
            ]
        if sort == "name":
            filtered.sort(key=lambda node: node.name.lower())
        elif sort == "ip_quality":
            filtered = sort_nodes_by_ip_quality(filtered)
        else:
            filtered = sort_nodes_by_test_result(filtered, app_state.latency_cache)
        page = max(1, page)
        page_size = max(10, min(page_size, 100))
        total_filtered = len(filtered)
        start_idx = (page - 1) * page_size
        page_slice = filtered[start_idx:start_idx + page_size]

        relay_data = await build_relay_snapshot(relay_ctx, request, status_payload=status_data)
        return {
            "status": status_data,
            "nodes": {
                "nodes": [serialized_by_tag[node.tag] for node in all_nodes],
                "pagination": {
                    "page": 1,
                    "page_size": len(all_nodes),
                    "total": len(all_nodes),
                    "total_pages": 1,
                },
            },
            "node_page": {
                "nodes": [serialized_by_tag[node.tag] for node in page_slice],
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": total_filtered,
                    "total_pages": max(1, (total_filtered + page_size - 1) // page_size),
                },
            },
            "ports": _ports_payload(),
            "pools": {
                "router": pool_router.payload(),
                "pools": [pool_payload(pool, request) for pool in app_state.pools],
            },
            "groups": {"groups": [group_payload(group) for group in app_state.node_groups]},
            "subscriptions": {"sources": [source_payload(source) for source in app_state.subscription_sources]},
            "relay": relay_data,
        }

    @app.get("/api/engine/version")
    async def engine_version(check_latest: bool = False):
        try:
            return await engine_manager.binary_info(check_latest=check_latest)
        except EngineError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/engine/update")
    async def update_engine_binary():
        if node_test_running():
            raise HTTPException(status_code=409, detail="A node test is running")
        try:
            return await engine_manager.update_binary()
        except EngineError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/engine/rollback")
    async def rollback_engine_binary():
        if node_test_running():
            raise HTTPException(status_code=409, detail="A node test is running")
        try:
            return await engine_manager.rollback_binary()
        except EngineError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


    @app.get("/api/subscription")
    async def get_subscription():
        refresh_state_from_disk()
        return subscription_payload()

    @app.put("/api/subscription")
    async def save_subscription(payload: SubscriptionConfigRequest):
        refresh_state_from_disk()
        url = (payload.url or "").strip()
        interval = max(0, min(int(payload.refresh_interval_minutes or 0), 10080))
        source = primary_subscription()
        if not url:
            if source:
                app_state.subscription_sources = [item for item in app_state.subscription_sources if item.id != source.id]
                app_state.node_groups = [item for item in app_state.node_groups if item.id != source.group_id]
                subscription_next_refresh_at.pop(source.id, None)
            sync_legacy_subscription()
            await save_async()
            return subscription_payload()
        if source is None:
            source = SubscriptionSource(name=source_display_name(url), url=url)
            app_state.subscription_sources.append(source)
            ensure_subscription_group(source)
        source.url = url
        source.refresh_interval_minutes = interval
        source.sync_mode = payload.sync_mode
        source.last_error = None
        source.updated_at = utc_now_iso()
        if interval > 0:
            subscription_next_refresh_at[source.id] = time.time() + interval * 60
        else:
            subscription_next_refresh_at.pop(source.id, None)
        sync_legacy_subscription()
        await save_async()
        return subscription_payload()

    @app.post("/api/subscription/refresh")
    async def refresh_subscription():
        try:
            return await refresh_subscription_now()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/subscriptions")
    async def list_subscription_sources():
        refresh_state_from_disk()
        return {"sources": [source_payload(source) for source in app_state.subscription_sources]}

    @app.post("/api/subscriptions")
    async def create_subscription_source(payload: SubscriptionSourceRequest):
        url = payload.url.strip()
        if any(item.url == url for item in app_state.subscription_sources):
            raise HTTPException(status_code=409, detail="This subscription URL already exists")
        source = SubscriptionSource(
            name=payload.name.strip(),
            url=url,
            refresh_interval_minutes=payload.refresh_interval_minutes,
            sync_mode=payload.sync_mode,
        )
        app_state.subscription_sources.append(source)
        ensure_subscription_group(source)
        if source.refresh_interval_minutes:
            subscription_next_refresh_at[source.id] = time.time() + source.refresh_interval_minutes * 60
        sync_legacy_subscription()
        await save_async()
        return {"ok": True, "source": source_payload(source)}

    @app.put("/api/subscriptions/{source_id}")
    async def update_subscription_source(source_id: str, payload: SubscriptionSourceRequest):
        source = next((item for item in app_state.subscription_sources if item.id == source_id), None)
        if not source:
            raise HTTPException(status_code=404, detail="Subscription source not found")
        url = payload.url.strip()
        if any(item.id != source_id and item.url == url for item in app_state.subscription_sources):
            raise HTTPException(status_code=409, detail="This subscription URL already exists")
        source.name = payload.name.strip()
        source.url = url
        source.refresh_interval_minutes = payload.refresh_interval_minutes
        source.sync_mode = payload.sync_mode
        source.updated_at = utc_now_iso()
        group = ensure_subscription_group(source)
        group.name = source.name
        group.updated_at = utc_now_iso()
        if source.refresh_interval_minutes:
            subscription_next_refresh_at[source.id] = time.time() + source.refresh_interval_minutes * 60
        else:
            subscription_next_refresh_at.pop(source.id, None)
        sync_legacy_subscription()
        await save_async()
        return {"ok": True, "source": source_payload(source)}

    @app.delete("/api/subscriptions/{source_id}")
    async def delete_subscription_source(source_id: str):
        source = next((item for item in app_state.subscription_sources if item.id == source_id), None)
        if not source:
            raise HTTPException(status_code=404, detail="Subscription source not found")
        app_state.subscription_sources = [item for item in app_state.subscription_sources if item.id != source_id]
        app_state.node_groups = [item for item in app_state.node_groups if item.id != source.group_id]
        subscription_next_refresh_at.pop(source_id, None)
        sync_legacy_subscription()
        await save_async()
        return {"ok": True}

    @app.post("/api/subscriptions/{source_id}/refresh")
    async def refresh_subscription_source_api(source_id: str):
        source = next((item for item in app_state.subscription_sources if item.id == source_id), None)
        if not source:
            raise HTTPException(status_code=404, detail="Subscription source not found")
        try:
            return await refresh_subscription_source(source)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/import")
    async def api_import(payload: ImportRequest):
        target_group: NodeGroup | None = None
        if payload.group_id:
            target_group = next((item for item in app_state.node_groups if item.id == payload.group_id), None)
            if not target_group:
                raise HTTPException(status_code=404, detail="指定的目标分组不存在")
        try:
            result = await import_nodes(url=payload.url, text=payload.text, raw_proxy_protocol=payload.raw_proxy_protocol)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result.count == 0:
            detail = "No supported nodes were imported"
            if result.warnings:
                detail += ": " + "; ".join(result.warnings)
            raise HTTPException(status_code=400, detail=detail)
        custom_group_name = (payload.group_name or "").strip()
        imported_tags = [node.tag for node in result.nodes]
        if payload.url:
            source = next((item for item in app_state.subscription_sources if item.url == payload.url), None)
            if source is None:
                source = SubscriptionSource(
                    name=custom_group_name or source_display_name(payload.url),
                    url=payload.url,
                )
                app_state.subscription_sources.append(source)
            elif custom_group_name:
                source.name = custom_group_name
            sync_stats = _sync_subscription_nodes(source, result.nodes)
            group = sync_stats["group"]
            if custom_group_name:
                group.name = custom_group_name
                group.updated_at = utc_now_iso()
            if target_group and target_group.id != group.id:
                target_group.node_tags = list(dict.fromkeys([*target_group.node_tags, *imported_tags]))
                target_group.updated_at = utc_now_iso()
            source.last_refresh_at = utc_now_iso()
            source.last_error = None
            source.last_count = result.count
            source.updated_at = utc_now_iso()
            sync_legacy_subscription()
            await save_async()
            engine_reloaded = False
            if (
                sync_stats["needs_reload"]
                and engine_manager.status().running
                and not node_test_running()
            ):
                try:
                    await restart_runtime()
                    engine_reloaded = True
                except Exception:
                    logger.warning("Engine auto-reload after subscription import failed", exc_info=True)
            return {
                "ok": True,
                "group_id": target_group.id if target_group else group.id,
                "subscription_group_id": group.id,
                "added": sync_stats["added"],
                "updated": sync_stats["updated"],
                "removed": sync_stats["removed"],
                "migrated": sync_stats["migrated"],
                "retained_in_use": sync_stats["retained_in_use"],
                "engine_reloaded": engine_reloaded,
                **result.model_dump(),
            }
        existing = node_by_tag()
        for node in result.nodes:
            existing[node.tag] = _preserve_custom_name(existing.get(node.tag), node)
        app_state.nodes = list(existing.values())
        if target_group:
            target_group.node_tags = list(dict.fromkeys([*target_group.node_tags, *imported_tags]))
            target_group.updated_at = utc_now_iso()
            group = target_group
        else:
            group = NodeGroup(
                name=custom_group_name or f"粘贴导入 {time.strftime('%m/%d %H:%M')}",
                kind="import_batch",
                node_tags=list(dict.fromkeys(imported_tags)),
            )
            app_state.node_groups.append(group)
        await save_async()
        return {"ok": True, "group_id": group.id, "group_name": group.name, **result.model_dump()}

    def group_payload(group: NodeGroup) -> dict:
        known_tags = {node.tag for node in app_state.nodes}
        tags = [tag for tag in group.node_tags if tag in known_tags]
        results = [app_state.latency_cache.get(tag) for tag in tags]
        healthy = [result for result in results if result and result.alive]
        failed = [result for result in results if result and not result.alive]
        delays = [result.delay for result in healthy if result.delay is not None]
        pool_count = sum(bool({member.node_tag for member in pool.members} & set(tags)) for pool in app_state.pools)
        return {
            **group.model_dump(),
            "node_tags": tags,
            "node_count": len(tags),
            "healthy_count": len(healthy),
            "failed_count": len(failed),
            "untested_count": len(tags) - len(healthy) - len(failed),
            "average_delay": round(sum(delays) / len(delays)) if delays else None,
            "pool_count": pool_count,
        }

    @app.get("/api/groups")
    async def list_node_groups():
        refresh_state_from_disk()
        return {"groups": [group_payload(group) for group in app_state.node_groups]}

    @app.post("/api/groups")
    async def create_node_group(payload: NodeGroupRequest):
        kind = payload.kind if payload.kind in {"manual", "quality_snapshot"} else "manual"
        tags = list(dict.fromkeys(payload.node_tags))
        missing = sorted(set(tags) - set(node_by_tag()))
        if missing:
            raise HTTPException(status_code=400, detail=f"Unknown group node: {', '.join(missing)}")
        group = NodeGroup(name=payload.name.strip(), kind=kind, node_tags=tags)
        app_state.node_groups.append(group)
        await save_async()
        return {"ok": True, "group": group_payload(group)}

    @app.put("/api/groups/{group_id}")
    async def update_node_group(group_id: str, payload: NodeGroupRequest):
        group = next((item for item in app_state.node_groups if item.id == group_id), None)
        if not group:
            raise HTTPException(status_code=404, detail="Node group not found")
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="分组名称不能为空")
        tags = list(dict.fromkeys(payload.node_tags))
        missing = sorted(set(tags) - set(node_by_tag()))
        if missing:
            raise HTTPException(status_code=400, detail=f"Unknown group node: {', '.join(missing)}")
        group.name = name
        group.node_tags = tags
        group.updated_at = utc_now_iso()
        if group.kind == "subscription" and group.source_id:
            source = next((item for item in app_state.subscription_sources if item.id == group.source_id), None)
            if source:
                source.name = name
                source.updated_at = utc_now_iso()
                sync_legacy_subscription()
        await save_async()
        return {"ok": True, "group": group_payload(group)}

    @app.post("/api/groups/{group_id}/members")
    async def update_node_group_members(group_id: str, payload: NodeGroupMembersRequest):
        group = next((item for item in app_state.node_groups if item.id == group_id), None)
        if not group:
            raise HTTPException(status_code=404, detail="Node group not found")
        known = set(node_by_tag())
        add_tags = list(dict.fromkeys(tag for tag in payload.add_tags if tag))
        missing = sorted(set(add_tags) - known)
        if missing:
            raise HTTPException(status_code=400, detail=f"Unknown group node: {', '.join(missing)}")
        remove_set = set(payload.remove_tags)
        before_set = set(group.node_tags)
        merged = [tag for tag in group.node_tags if tag in known and tag not in remove_set]
        added_count = 0
        for tag in add_tags:
            if tag not in merged and tag not in remove_set:
                merged.append(tag)
                if tag not in before_set:
                    added_count += 1
        removed_count = len(before_set & remove_set)
        group.node_tags = merged
        group.updated_at = utc_now_iso()
        await save_async()
        return {
            "ok": True,
            "group": group_payload(group),
            "added": added_count,
            "removed": removed_count,
        }

    @app.delete("/api/groups/{group_id}")
    async def delete_node_group(group_id: str):
        group = next((item for item in app_state.node_groups if item.id == group_id), None)
        if not group:
            raise HTTPException(status_code=404, detail="Node group not found")
        if group.kind == "subscription":
            source = next((item for item in app_state.subscription_sources if item.id == group.source_id), None)
            if source:
                source.group_id = None
        app_state.node_groups = [item for item in app_state.node_groups if item.id != group_id]
        await save_async()
        return {"ok": True}

    @app.get("/api/nodes")
    async def nodes(
        page: int | None = None,
        page_size: int = 50,
        group_id: str | None = None,
        status: str | None = None,
        query: str | None = None,
        sort: str = "quality",
    ):
        refresh_state_from_disk()
        values = list(app_state.nodes)
        if group_id:
            group = next((item for item in app_state.node_groups if item.id == group_id), None)
            allowed = set(group.node_tags) if group else set()
            values = [node for node in values if node.tag in allowed]
        if status in {"alive", "failed", "untested"}:
            def status_matches(node):
                result = app_state.latency_cache.get(node.tag)
                return (
                    (status == "alive" and bool(result and result.alive))
                    or (status == "failed" and bool(result and not result.alive))
                    or (status == "untested" and result is None)
                )
            values = [node for node in values if status_matches(node)]
        normalized_query = (query or "").strip().lower()
        if normalized_query:
            values = [node for node in values if normalized_query in f"{node.name} {node.original_name or ''} {node.tag} {node.type} {node.server} {node.server_port}".lower()]
        if page is not None or sort == "ip_quality":
            if sort == "name":
                values.sort(key=lambda node: node.name.lower())
            elif sort == "ip_quality":
                values = sort_nodes_by_ip_quality(values)
            else:
                values = sort_nodes_by_test_result(values, app_state.latency_cache)
        total = len(values)
        if page is not None:
            page = max(1, page)
            page_size = max(10, min(page_size, 100))
            start = (page - 1) * page_size
            values = values[start:start + page_size]
        return {
            "nodes": _serialize_nodes(values),
            "pagination": {
                "page": page or 1,
                "page_size": page_size if page is not None else total,
                "total": total,
                "total_pages": max(1, (total + max(1, page_size) - 1) // max(1, page_size)) if page is not None else 1,
            },
        }

    @app.post("/api/nodes/rename")
    async def rename_node(payload: NodeRenameRequest):
        node = next((item for item in app_state.nodes if item.tag == payload.tag), None)
        if not node:
            raise HTTPException(status_code=404, detail="Node not found")
        clean = payload.name.strip()
        if clean:
            if not node.custom_name and not node.original_name:
                node.original_name = node.name
            node.name = clean
            node.custom_name = clean != (node.original_name or "")
            if not node.custom_name:
                node.original_name = None
        else:
            if not node.original_name:
                raise HTTPException(status_code=400, detail="节点名称不能为空")
            node.name = node.original_name
            node.custom_name = False
            node.original_name = None
        await save_async()
        return {"ok": True, "node": _serialize_nodes([node])[0]}

    @app.post("/api/nodes/delete")
    async def delete_nodes(payload: DeleteNodesRequest):
        if payload.all:
            remove_tags = {node.tag for node in app_state.nodes}
        else:
            remove_tags = set(payload.node_tags or [])
        if not remove_tags:
            return {"ok": True, "removed": 0}
        before = len(app_state.nodes)
        listener_by_id = {item.id: item for item in app_state.relay_listeners}
        released_tcp: set[int] = {
            int(port)
            for port, mapping in app_state.port_mappings.items()
            if mapping.node_tag in remove_tags
        }
        released_udp: set[int] = set()
        was_running = engine_manager.status().running or bool(pool_router.payload().get("running"))
        app_state.nodes = [node for node in app_state.nodes if node.tag not in remove_tags]
        app_state.port_mappings = {
            port: mapping
            for port, mapping in app_state.port_mappings.items()
            if mapping.node_tag not in remove_tags
        }
        for pool in app_state.pools:
            was_pool_enabled = pool.enabled
            pool.members = [member for member in pool.members if member.node_tag not in remove_tags]
            if not any(member.enabled and not member.draining for member in pool.members):
                pool.enabled = False
                pool.updated_at = utc_now_iso()
                if was_pool_enabled:
                    released_tcp.add(pool.listen_port)
        for route in app_state.relay_routes:
            was_route_enabled = route.enabled
            disabled_here = False
            if route.target_type == "node" and route.target_node_tag in remove_tags:
                route.target_node_tag = ""
                route.enabled = False
                route.updated_at = utc_now_iso()
                disabled_here = was_route_enabled
            elif route.target_type == "selector":
                filtered = [t for t in route.selector_node_tags if t not in remove_tags]
                if len(filtered) != len(route.selector_node_tags):
                    route.selector_node_tags = filtered
                    candidates = (["direct"] if route.selector_include_direct else []) + filtered
                    if route.selector_default_tag not in candidates:
                        route.selector_default_tag = candidates[0] if candidates else ""
                    if not candidates:
                        route.enabled = False
                        disabled_here = was_route_enabled
                    route.updated_at = utc_now_iso()
            if disabled_here:
                listener = listener_by_id.get(route.listener_id)
                still_active = any(
                    r.enabled and r.listener_id == route.listener_id for r in app_state.relay_routes
                )
                if listener and listener.enabled and not still_active:
                    if listener_uses_tcp(listener):
                        released_tcp.add(listener.listen_port)
                    if listener_uses_udp(listener):
                        released_udp.add(listener.listen_port)
        for group in app_state.node_groups:
            group.node_tags = [tag for tag in group.node_tags if tag not in remove_tags]
            group.updated_at = utc_now_iso()
        app_state.latency_cache = {
            tag: result
            for tag, result in app_state.latency_cache.items()
            if tag not in remove_tags
        }
        app_state.ip_recon_summaries = {
            tag: summary
            for tag, summary in app_state.ip_recon_summaries.items()
            if tag not in remove_tags
        }
        assigned_tags = {mapping.node_tag for mapping in app_state.port_mappings.values()}
        app_state.exit_ip_cache = {
            port: cache
            for port, cache in app_state.exit_ip_cache.items()
            if app_state.port_mappings.get(port) and app_state.port_mappings[port].node_tag in assigned_tags
        }
        await save_async()
        if was_running and (released_tcp or released_udp) and not node_test_running():
            if runtime_ports():
                try:
                    await restart_runtime()
                except (ConfigError, EngineError, PoolRouterError) as exc:
                    logger.warning("Runtime reload after deleting nodes failed: %s", exc)
            else:
                await asyncio.gather(pool_router.stop(), engine_manager.stop())
                clear_runtime_port_caches(expected_ports=[])
            remaining_tcp = set(runtime_ports())
            remaining_udp = set(relay_udp_ports())
            await wait_for_ports_released(
                sorted(released_tcp - remaining_tcp),
                udp_ports=sorted(released_udp - remaining_udp),
            )
        return {"ok": True, "removed": before - len(app_state.nodes)}

    @app.post("/api/test")
    async def test_nodes(payload: TestRequest):
        # Share the async job lock so sync and progressive tests never race on
        # the same temporary sing-box config path.
        if node_test_running():
            raise HTTPException(status_code=409, detail="A node test is already running")
        async with test_job_lock:
            tags = payload.node_tags if payload.node_tags is not None else [node.tag for node in app_state.nodes]
            by_tag = node_by_tag()
            selected = [by_tag[tag] for tag in tags if tag in by_tag]
            missing = [tag for tag in tags if tag not in by_tag]
            results = {tag: {"alive": False, "error": "node not found", "delay": None} for tag in missing}
            try:
                tested = await test_nodes_with_temporary_engine(
                    selected,
                    target_url=payload.target_url,
                    target_urls=payload.target_urls,
                    include_exit_ip=payload.prune_same_ip or payload.include_geoip,
                    concurrency=performance.max_node_test_concurrency,
                    batch_size=performance.node_test_batch_size,
                )
            except EngineError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            for tag, result in tested.items():
                attach_geoip_to_result(result)
                app_state.latency_cache[tag] = result
                results[tag] = result.model_dump()
                schedule_geoip_lookup(result.exit_ip)
            removed = []
            if payload.prune_same_ip:
                app_state.nodes, removed = prune_same_exit_ip(app_state.nodes, app_state.latency_cache)
                kept_tags = {node.tag for node in app_state.nodes}
                app_state.port_mappings = {
                    port: mapping
                    for port, mapping in app_state.port_mappings.items()
                    if mapping.node_tag in kept_tags
                }
                app_state.latency_cache = {
                    tag: value
                    for tag, value in app_state.latency_cache.items()
                    if tag in kept_tags
                }
                for pool in app_state.pools:
                    pool.members = [member for member in pool.members if member.node_tag in kept_tags]
                    if not any(member.enabled and not member.draining for member in pool.members):
                        pool.enabled = False
                        pool.updated_at = utc_now_iso()
                for group in app_state.node_groups:
                    group.node_tags = [tag for tag in group.node_tags if tag in kept_tags]
                    group.updated_at = utc_now_iso()
            app_state.nodes = sort_nodes_by_test_result(app_state.nodes, app_state.latency_cache)
            await save_async()
            return {"results": results, "removed": removed, "node_count": len(app_state.nodes)}

    @app.post("/api/test/start")
    async def start_test_job(payload: TestRequest):
        if active_test_job["id"] is not None or test_job_lock.locked():
            raise HTTPException(status_code=409, detail="A node test is already running")
        cleanup_all_jobs()
        tags = payload.node_tags if payload.node_tags is not None else [node.tag for node in app_state.nodes]
        by_tag = node_by_tag()
        selected = [by_tag[tag] for tag in tags if tag in by_tag]
        missing = [tag for tag in tags if tag not in by_tag]
        job = TestJob(id=str(uuid.uuid4()), total=len(selected) + len(missing))
        for tag in missing:
            job.completed += 1
            job.results[tag] = {"alive": False, "error": "node not found", "delay": None}
            touch_test_job(job, tag)
        test_jobs[job.id] = job
        active_test_job["id"] = job.id
        asyncio.create_task(run_test_job(job.id, selected, payload.prune_same_ip, payload.include_geoip, payload.target_url, payload.target_urls))
        return job.model_dump()

    @app.get("/api/test/jobs/{job_id}")
    async def get_test_job(job_id: str, since: int = 0):
        job = test_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Test job not found")
        payload = job.model_dump()
        if since > 0:
            payload["results"] = {
                tag: result
                for tag, result in job.results.items()
                if job.result_revisions.get(tag, 0) > since
            }
            payload["details"] = {
                tag: detail
                for tag, detail in job.details.items()
                if job.result_revisions.get(tag, 0) > since
            }
        return payload

    @app.post("/api/test/jobs/{job_id}/cancel")
    async def cancel_test_job(job_id: str):
        job = test_mgr.request_cancel(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Test job not found")
        return job.model_dump()

    async def run_test_job(job_id: str, selected, prune_same_ip: bool, include_geoip: bool, target_url: str | None, target_urls: list[str] | None) -> None:
        job = test_jobs[job_id]
        async with test_job_lock:
            try:
                def update(tag, result, detail: dict | None = None):
                    if job_id in canceled_test_jobs:
                        return
                    attach_geoip_to_result(result)
                    result_payload = result.model_dump()
                    if detail:
                        detail = dict(detail)
                        detail.setdefault("node_tag", tag)
                        if result.test_port is not None:
                            detail.setdefault("test_port", result.test_port)
                        detail.setdefault("engine_log_tail", tail_test_engine_log())
                        detail.setdefault("result", result_payload)
                        job.details[tag] = detail
                    app_state.latency_cache[tag] = result
                    job.results[tag] = result_payload
                    schedule_geoip_lookup(result.exit_ip)
                    job.completed += 1
                    touch_test_job(job, tag)
                    save_later()

                assigned_port_by_tag = {
                    mapping.node_tag: int(port)
                    for port, mapping in app_state.port_mappings.items()
                }
                remaining = []
                assigned = []
                if engine_manager.status().running:
                    for node in selected:
                        assigned_port = assigned_port_by_tag.get(node.tag)
                        if assigned_port:
                            assigned.append((node, assigned_port))
                        else:
                            remaining.append(node)
                else:
                    remaining = selected

                if assigned and job_id not in canceled_test_jobs:
                    semaphore = asyncio.Semaphore(performance.max_node_test_concurrency)

                    async def validate_assigned_node(node, assigned_port: int):
                        async with semaphore:
                            if job_id in canceled_test_jobs:
                                return
                            _tag, _port, result, _detail = await validate_assigned_tag(
                                node.tag,
                                assigned_port,
                                target_urls or ([target_url] if target_url else None),
                            )
                            update(node.tag, LatencyResult.model_validate(result), _detail)

                    tasks = [
                        asyncio.create_task(validate_assigned_node(node, assigned_port))
                        for node, assigned_port in assigned
                    ]
                    await asyncio.gather(*tasks)
                if remaining and job_id not in canceled_test_jobs:
                    def on_temp_result(tag, result):
                        target_items = result.target_results or []
                        detail = {
                            "node_tag": tag,
                            "test_port": result.test_port,
                            "exit_ip": result.exit_ip,
                            "geoip": result.geoip,
                            "targets": target_items,
                            "engine_log_tail": tail_test_engine_log(),
                            "result": result.model_dump(),
                        }
                        update(tag, result, detail)

                    await test_nodes_with_temporary_engine(
                        remaining,
                        on_result=on_temp_result,
                        target_url=target_url,
                        target_urls=target_urls,
                        include_exit_ip=prune_same_ip or include_geoip,
                        should_cancel=lambda: job_id in canceled_test_jobs,
                        concurrency=performance.max_node_test_concurrency,
                        batch_size=performance.node_test_batch_size,
                    )
                if job_id in canceled_test_jobs:
                    job.status = "canceled"
                    touch_test_job(job)
                    return
                if include_geoip and performance.profile != "low":
                    ips = sorted({result.exit_ip for result in app_state.latency_cache.values() if result.exit_ip})

                    # Look up IPs concurrently (bounded by the shared GeoIP
                    # semaphore); a serial loop once added minutes for large
                    # node sets with many distinct exit IPs.
                    async def enrich_one(ip: str) -> tuple[str, dict | None]:
                        async with geoip_semaphore:
                            return ip, await enrich_geoip_now(ip)

                    for ip, geoip in await asyncio.gather(*(enrich_one(ip) for ip in ips)):
                        if not geoip:
                            continue
                        for tag, result in app_state.latency_cache.items():
                            if result.exit_ip == ip:
                                result.geoip = geoip
                                if tag in job.results:
                                    job.results[tag] = result.model_dump()
                        save_later()
                if prune_same_ip:
                    app_state.nodes, job.removed = prune_same_exit_ip(app_state.nodes, app_state.latency_cache)
                    kept_tags = {node.tag for node in app_state.nodes}
                    app_state.port_mappings = {
                        port: mapping
                        for port, mapping in app_state.port_mappings.items()
                        if mapping.node_tag in kept_tags
                    }
                    app_state.latency_cache = {
                        tag: value
                        for tag, value in app_state.latency_cache.items()
                        if tag in kept_tags
                    }
                    for pool in app_state.pools:
                        pool.members = [member for member in pool.members if member.node_tag in kept_tags]
                        if not any(member.enabled and not member.draining for member in pool.members):
                            pool.enabled = False
                            pool.updated_at = utc_now_iso()
                    for group in app_state.node_groups:
                        group.node_tags = [tag for tag in group.node_tags if tag in kept_tags]
                        group.updated_at = utc_now_iso()
                app_state.nodes = sort_nodes_by_test_result(app_state.nodes, app_state.latency_cache)
                job.status = "done"
                touch_test_job(job)
                await save_async()
                if engine_manager.status().running and app_state.pools:
                    await restart_runtime()
                    await asyncio.to_thread(traffic_store.event, "pool_health_refreshed", "Applied latest node health to node pools")
            except EngineError as exc:
                job.status = "error"
                job.error = str(exc)
                job.details["__engine__"] = {"engine_log_tail": tail_test_engine_log()}
                touch_test_job(job)
            except Exception as exc:
                job.status = "error"
                job.error = str(exc)
                job.details["__engine__"] = {"engine_log_tail": tail_test_engine_log()}
                touch_test_job(job)
            finally:
                await flush_save()
                if active_test_job["id"] == job_id:
                    active_test_job["id"] = None
                canceled_test_jobs.discard(job_id)

    @app.get("/api/ip-recon/status")
    async def ip_recon_status():
        return await asyncio.to_thread(ip_intel_service.status_payload)

    @app.get("/api/ip-recon/lookup")
    async def ip_recon_lookup(
        ip: str,
        request: Request,
        fast: bool = False,
        nocache: bool = False,
        tz: str | None = None,
    ):
        try:
            report = await ip_intel_service.lookup_ip(
                ip,
                fast=fast,
                nocache=nocache,
                client_timezone=tz,
                client_language=request.headers.get("accept-language"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            raise HTTPException(status_code=502, detail=f"ip-recon upstream HTTP {exc.response.status_code}") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"ip-recon query failed: {exc}") from exc
        return {
            "ok": True,
            "target_ip": report.get("ip") or ip.strip(),
            "target_source": "manual",
            "probe_error": None,
            "keys_configured": ip_intel_service.configured_keys(),
            "recon": report,
        }

    async def _resolve_public_server_ipv4(server: str) -> str | None:
        raw = (server or "").strip()
        if not raw:
            return None
        try:
            cand = validate_ip(raw)
            return cand if not is_private_ip(cand) else None
        except ValueError:
            pass
        try:
            loop = asyncio.get_running_loop()
            infos = await asyncio.wait_for(
                loop.getaddrinfo(raw, None, family=socket.AF_INET, type=socket.SOCK_STREAM),
                timeout=2.0,
            )
            for item in infos:
                addr = item[4][0] if item and len(item) >= 5 and item[4] else None
                if addr and not is_private_ip(addr):
                    return addr
        except Exception:
            return None
        return None

    def summarize_ip_recon(target_ip: str, report: dict, *, target_source: str) -> IpReconSummary:
        verdict = report.get("verdict") or {}
        insights = report.get("insights") or {}
        purity = insights.get("purity") or {}
        classification = report.get("classification") or {}
        network = report.get("network") or {}
        fields = report.get("fields") or {}
        isp_val = (
            (fields.get("ispName") or {}).get("value")
            or (fields.get("isp") or {}).get("value")
            or network.get("isp")
        )
        raw_score = verdict.get("score")
        score_int = max(0, min(100, int(raw_score))) if isinstance(raw_score, (int, float)) else 0
        ip_type = str(classification.get("value") or network.get("type") or "").strip().lower()
        return IpReconSummary(
            ip=str(report.get("ip") or target_ip),
            score=score_int,
            risk_band=str(verdict.get("riskBand") or "unknown"),
            ip_type=ip_type,
            is_broadcast=purity.get("isBroadcast") if isinstance(purity.get("isBroadcast"), bool) else None,
            registered_country=purity.get("registeredCountry"),
            located_country=purity.get("locatedCountry"),
            isp=str(isp_val) if isp_val else None,
            target_source=target_source,
        )

    @app.post("/api/ip-recon/node")
    async def ip_recon_for_node(payload: IpReconNodeRequest, request: Request):
        node = next((item for item in app_state.nodes if item.tag == payload.node_tag), None)
        if not node:
            raise HTTPException(status_code=404, detail="Node not found")

        target_ip: str | None = None
        target_source = "cached_exit"
        probe_error: str | None = None
        probed_latency: dict | None = None

        cached = app_state.latency_cache.get(node.tag)
        if not payload.force_probe and cached and cached.exit_ip and not is_private_ip(cached.exit_ip):
            target_ip = cached.exit_ip
            target_source = "cached_exit"
            attach_geoip_to_result(cached)
            probed_latency = cached.model_dump()
        else:
            mapped_port = next(
                (int(p) for p, m in app_state.port_mappings.items() if m.node_tag == node.tag),
                None,
            )
            result: LatencyResult | None = None
            if mapped_port and engine_manager.status().running and not pool_router.payload().get("running"):
                result = await probe_exit_ip_via_port(mapped_port)
            elif mapped_port and engine_manager.status().running and mapped_port in set(pool_router.listening_ports()):
                result = await probe_exit_ip_via_port(mapped_port)

            if result is None or not (result.exit_ip and not is_private_ip(result.exit_ip)):
                if not test_job_lock.locked():
                    async with test_job_lock:
                        try:
                            result = await probe_node_exit_ip_fast(node)
                        except EngineError as exc:
                            probe_error = str(exc)
                else:
                    probe_error = "正在运行批量测速，暂不能临时探测节点出口"

            if result:
                if result.exit_ip and not is_private_ip(result.exit_ip):
                    merged = (
                        cached.model_copy(
                            update={
                                "exit_ip": result.exit_ip,
                                "alive": True,
                                "delay": cached.delay if cached and cached.delay is not None else result.delay,
                            }
                        )
                        if cached
                        else result
                    )
                    attach_geoip_to_result(merged)
                    app_state.latency_cache[node.tag] = merged
                    probed_latency = merged.model_dump()
                    schedule_geoip_lookup(merged.exit_ip)
                    save_later()
                    target_ip = merged.exit_ip
                    target_source = "probed_exit"
                else:
                    if not probe_error:
                        probe_error = result.error or "节点未能获取到有效公网出口 IP"

            if target_ip is None and payload.fallback_server and node.server:
                cand = await _resolve_public_server_ipv4(node.server)
                if cand:
                    target_ip = cand
                    target_source = "server_fallback"

        if target_ip is None:
            raise HTTPException(status_code=400, detail=probe_error or "无法解析该节点的公网出口 IP，请先测速或检查节点连通性")

        try:
            report = await ip_intel_service.lookup_ip(
                target_ip,
                fast=payload.fast,
                nocache=payload.nocache,
                client_timezone=payload.tz,
                client_language=request.headers.get("accept-language"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            raise HTTPException(status_code=502, detail=f"ip-recon upstream HTTP {exc.response.status_code}") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"ip-recon query failed: {exc}") from exc

        summary = summarize_ip_recon(target_ip, report, target_source=target_source)
        app_state.ip_recon_summaries[node.tag] = summary
        save_later()

        return {
            "ok": True,
            "node": {
                "tag": node.tag,
                "name": node.name,
                "type": node.type,
                "server": node.server,
                "server_port": node.server_port,
            },
            "target_ip": target_ip,
            "target_source": target_source,
            "probe_error": probe_error,
            "probed_latency": probed_latency,
            "ip_intel": summary.model_dump(),
            "keys_configured": ip_intel_service.configured_keys(),
            "recon": report,
        }

    @app.post("/api/ip-recon/batch/start")
    async def start_ip_recon_batch_job(request: Request, payload: IpReconBatchStartRequest | None = None):
        payload = payload or IpReconBatchStartRequest()
        if active_ip_recon_batch_job["id"] is not None or ip_recon_batch_lock.locked():
            raise HTTPException(status_code=409, detail="An IP recon batch job is already running")
        cleanup_all_jobs()
        if payload.node_tags is not None:
            by_tag = node_by_tag()
            target_nodes = [by_tag[tag] for tag in dict.fromkeys(payload.node_tags) if tag in by_tag]
        else:
            target_nodes = list(app_state.nodes)
        if payload.only_alive:
            target_nodes = [
                n for n in target_nodes
                if app_state.latency_cache.get(n.tag) and app_state.latency_cache[n.tag].alive
            ]
        if not target_nodes:
            raise HTTPException(status_code=400, detail="没有可供批量检测的节点")
        job = IpReconBatchJob(id=str(uuid.uuid4()), total=len(target_nodes))
        ip_recon_batch_jobs[job.id] = job
        active_ip_recon_batch_job["id"] = job.id
        accept_lang = request.headers.get("accept-language")
        asyncio.create_task(run_ip_recon_batch_job(job.id, target_nodes, payload, accept_lang))
        return job.model_dump()

    @app.get("/api/ip-recon/batch/jobs/{job_id}")
    async def get_ip_recon_batch_job(job_id: str):
        job = ip_recon_batch_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="IP recon batch job not found")
        return job.model_dump()

    @app.post("/api/ip-recon/batch/jobs/{job_id}/cancel")
    async def cancel_ip_recon_batch_job(job_id: str):
        job = ip_recon_batch_mgr.request_cancel(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="IP recon batch job not found")
        return job.model_dump()

    async def run_ip_recon_batch_job(
        job_id: str,
        target_nodes: list[ProxyNode],
        payload: IpReconBatchStartRequest,
        accept_language: str | None,
    ) -> None:
        job = ip_recon_batch_jobs[job_id]
        async with ip_recon_batch_lock:
            try:
                resolved: dict[str, tuple[str, str]] = {}
                probe_errors: dict[str, str] = {}
                need_probe: list[ProxyNode] = []

                port_by_tag = {m.node_tag: int(p) for p, m in app_state.port_mappings.items()}
                engine_running = engine_manager.status().running
                router_up = bool(pool_router.payload().get("running"))
                live_router_ports = set(pool_router.listening_ports()) if router_up else None

                mapped_to_probe: list[tuple[ProxyNode, int]] = []
                for node in target_nodes:
                    cached = app_state.latency_cache.get(node.tag)
                    if not payload.force_probe and cached and cached.exit_ip and not is_private_ip(cached.exit_ip):
                        resolved[node.tag] = (cached.exit_ip, "cached_exit")
                        continue
                    mp = port_by_tag.get(node.tag)
                    if mp and engine_running and (live_router_ports is None or mp in live_router_ports):
                        mapped_to_probe.append((node, mp))
                    else:
                        need_probe.append(node)

                if mapped_to_probe and job_id not in canceled_ip_recon_batch_jobs:
                    job.current_node = "正在探测已映射端口出口…"
                    touch_job(job)

                    async def _probe_mapped(node: ProxyNode, port: int):
                        res = await probe_exit_ip_via_port(port)
                        return node, res

                    mapped_res = await asyncio.gather(*(_probe_mapped(n, p) for n, p in mapped_to_probe))
                    for node, res in mapped_res:
                        if res.exit_ip and not is_private_ip(res.exit_ip):
                            prev = app_state.latency_cache.get(node.tag)
                            merged = (
                                prev.model_copy(
                                    update={
                                        "exit_ip": res.exit_ip,
                                        "alive": True,
                                        "delay": prev.delay if prev and prev.delay is not None else res.delay,
                                    }
                                )
                                if prev
                                else res
                            )
                            attach_geoip_to_result(merged)
                            app_state.latency_cache[node.tag] = merged
                            schedule_geoip_lookup(merged.exit_ip)
                            resolved[node.tag] = (merged.exit_ip, "probed_exit")
                        else:
                            need_probe.append(node)

                if need_probe and job_id not in canceled_ip_recon_batch_jobs:
                    job.current_node = f"正在拨测 {len(need_probe)} 个节点真实出口…"
                    touch_job(job)
                    if not test_job_lock.locked():
                        async with test_job_lock:
                            try:
                                if len(need_probe) == 1:
                                    single_node = need_probe[0]
                                    tested = {single_node.tag: await probe_node_exit_ip_fast(single_node)}
                                else:
                                    tested = await test_nodes_with_temporary_engine(
                                        need_probe,
                                        include_exit_ip=True,
                                        should_cancel=lambda: job_id in canceled_ip_recon_batch_jobs,
                                        concurrency=min(12, performance.max_node_test_concurrency),
                                        batch_size=performance.node_test_batch_size,
                                    )
                                for node in need_probe:
                                    res = tested.get(node.tag)
                                    if not res:
                                        continue
                                    prev = app_state.latency_cache.get(node.tag)
                                    if res.exit_ip and not is_private_ip(res.exit_ip):
                                        merged = (
                                            prev.model_copy(
                                                update={
                                                    "exit_ip": res.exit_ip,
                                                    "alive": True,
                                                    "delay": prev.delay if prev and prev.delay is not None else res.delay,
                                                }
                                            )
                                            if prev
                                            else res
                                        )
                                        attach_geoip_to_result(merged)
                                        app_state.latency_cache[node.tag] = merged
                                        schedule_geoip_lookup(merged.exit_ip)
                                        resolved[node.tag] = (merged.exit_ip, "probed_exit")
                                    else:
                                        if not prev:
                                            app_state.latency_cache[node.tag] = res
                                        probe_errors[node.tag] = res.error or "节点未能获取到公网出口 IP"
                            except EngineError as exc:
                                for node in need_probe:
                                    probe_errors[node.tag] = str(exc)
                    else:
                        for node in need_probe:
                            probe_errors[node.tag] = "正在运行批量测速，无法同时探测节点出口"

                resolved_servers: dict[str, str | None] = {}
                for node in target_nodes:
                    if node.tag in resolved:
                        continue
                    if payload.fallback_server and node.server:
                        srv = node.server.strip()
                        if srv not in resolved_servers:
                            resolved_servers[srv] = await _resolve_public_server_ipv4(srv)
                        cand = resolved_servers[srv]
                        if cand:
                            resolved[node.tag] = (cand, "server_fallback")
                            continue
                    job.errors[node.tag] = probe_errors.get(node.tag) or "无法解析公网 IP"
                    job.failed += 1
                    job.completed += 1
                    touch_job(job)

                by_ip: dict[str, list[tuple[ProxyNode, str]]] = {}
                for node in target_nodes:
                    pair = resolved.get(node.tag)
                    if not pair:
                        continue
                    ip_addr, src_kind = pair
                    by_ip.setdefault(ip_addr, []).append((node, src_kind))

                sem = asyncio.Semaphore(4)

                async def _lookup_group(ip_addr: str, entries: list[tuple[ProxyNode, str]]) -> None:
                    if job_id in canceled_ip_recon_batch_jobs:
                        return
                    async with sem:
                        if job_id in canceled_ip_recon_batch_jobs:
                            return
                        job.current_node = f"{entries[0][0].name} ({ip_addr})"
                        touch_job(job)
                        try:
                            report = await ip_intel_service.lookup_ip(
                                ip_addr,
                                fast=payload.fast,
                                nocache=payload.nocache,
                                client_timezone=payload.tz,
                                client_language=accept_language,
                            )
                        except Exception as exc:
                            err_msg = str(exc)
                            for node, _ in entries:
                                job.errors[node.tag] = err_msg
                                job.failed += 1
                                job.completed += 1
                            touch_job(job)
                            return

                        for node, src_kind in entries:
                            summary = summarize_ip_recon(ip_addr, report, target_source=src_kind)
                            app_state.ip_recon_summaries[node.tag] = summary
                            summary_dict = summary.model_dump()
                            job.results[node.tag] = summary_dict
                            job.succeeded += 1
                            job.completed += 1
                        save_later()
                        touch_job(job)

                if by_ip and job_id not in canceled_ip_recon_batch_jobs:
                    await asyncio.gather(*(_lookup_group(ip_addr, entries) for ip_addr, entries in by_ip.items()))

                await flush_save()
                if job_id in canceled_ip_recon_batch_jobs:
                    job.status = "canceled"
                else:
                    job.status = "done"
                job.current_node = None
                touch_job(job)
            except Exception as exc:
                if job_id in canceled_ip_recon_batch_jobs:
                    job.status = "canceled"
                else:
                    job.status = "error"
                    job.error = str(exc)
                job.current_node = None
                touch_job(job)
            finally:
                await flush_save()
                if active_ip_recon_batch_job["id"] == job_id:
                    active_ip_recon_batch_job["id"] = None
                canceled_ip_recon_batch_jobs.discard(job_id)

    @app.post("/api/test-ports")
    async def test_ports(payload: PortTestRequest | None = None):
        payload = payload or PortTestRequest()
        payload.urls = default_port_validation_urls(payload.urls)
        tag_ports = assigned_tags_for_ports(payload.ports)
        semaphore = asyncio.Semaphore(performance.max_port_test_concurrency)

        async def validate_one(tag: str, port: int):
            async with semaphore:
                return await validate_assigned_tag(tag, port, payload.urls)

        validated = await asyncio.gather(*(validate_one(tag, port) for tag, port in tag_ports))
        results = {}
        details = {}
        for tag, port, result, detail in validated:
            results[tag] = result
            if port and detail:
                details[str(port)] = detail
                store_port_test_result(tag, port, result, detail)
        await save_async()
        return {"results": results, "details": details}

    @app.post("/api/test-ports/start")
    async def start_port_test_job(payload: PortTestRequest | None = None):
        payload = payload or PortTestRequest()
        payload.urls = default_port_validation_urls(payload.urls)
        if active_port_test_job["id"] is not None or port_test_job_lock.locked():
            raise HTTPException(status_code=409, detail="A port validation job is already running")
        cleanup_all_jobs()
        tag_ports = assigned_tags_for_ports(payload.ports)
        job = PortTestJob(id=str(uuid.uuid4()), total=len(tag_ports))
        port_test_jobs[job.id] = job
        active_port_test_job["id"] = job.id
        asyncio.create_task(run_port_test_job(job.id, tag_ports, payload.urls))
        return job.model_dump()

    @app.get("/api/test-ports/jobs/{job_id}")
    async def get_port_test_job(job_id: str):
        job = port_test_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Port validation job not found")
        return job.model_dump()

    @app.post("/api/test-ports/jobs/{job_id}/cancel")
    async def cancel_port_test_job(job_id: str):
        job = port_test_mgr.request_cancel(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Port validation job not found")
        return job.model_dump()

    async def run_port_test_job(job_id: str, tag_ports: list[tuple[str, int]], urls: list[str] | None) -> None:
        job = port_test_jobs[job_id]
        async with port_test_job_lock:
            try:
                idx = 0
                worker_count = max(1, min(performance.max_port_test_concurrency, len(tag_ports) or 1))

                async def worker():
                    nonlocal idx
                    while idx < len(tag_ports):
                        current = idx
                        idx += 1
                        if job_id in canceled_port_test_jobs:
                            return
                        tag, port = tag_ports[current]
                        tag, port, result, detail = await validate_assigned_tag(tag, port, urls)
                        job.results[tag] = result
                        if port and detail:
                            job.details[str(port)] = detail
                            store_port_test_result(tag, port, result, detail)
                        job.completed += 1
                        touch_job(job)
                        save_later()

                await asyncio.gather(*(worker() for _ in range(worker_count)))
                if job_id in canceled_port_test_jobs:
                    job.status = "canceled"
                else:
                    job.status = "done"
                touch_job(job)
            except Exception as exc:
                if job_id in canceled_port_test_jobs:
                    job.status = "canceled"
                else:
                    job.status = "error"
                    job.error = str(exc)
                touch_job(job)
            finally:
                await flush_save()
                if active_port_test_job["id"] == job_id:
                    active_port_test_job["id"] = None
                canceled_port_test_jobs.discard(job_id)

    @app.put("/api/assign")
    async def assign(payload: AssignRequest):
        known = node_by_tag()
        mappings: dict[str, PortMapping] = {}
        for port_text, tag in payload.mappings.items():
            try:
                port = int(port_text)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid port: {port_text}") from exc
            if port < 1024 or port > 65535:
                raise HTTPException(status_code=400, detail=f"Invalid port: {port}")
            if tag not in known:
                raise HTTPException(status_code=400, detail=f"Unknown node tag: {tag}")
            mappings[str(port)] = PortMapping(node_tag=tag)

        previous_mappings = app_state.port_mappings
        reserved = reserved_ports()
        pool_by_port = {pool.listen_port: pool for pool in app_state.pools}
        relay_by_port = {item.listen_port: item for item in app_state.relay_listeners}
        unavailable: list[str] = []
        tcp_info: dict[int, dict] | None = None
        for port_text in mappings:
            port = int(port_text)
            if port in pool_by_port:
                unavailable.append(f"{port}（已被节点池「{pool_by_port[port].name}」占用）")
                continue
            if port in relay_by_port:
                unavailable.append(f"{port}（已被中转监听「{relay_by_port[port].name}」占用）")
                continue
            if port_text in previous_mappings:
                continue
            if port in reserved:
                unavailable.append(f"{port}（{reserved[port][1]}）")
                continue
            if not _can_bind_tcp_port(port):
                if tcp_info is None:
                    tcp_info = await asyncio.to_thread(
                        inspect_tcp_ports, [int(p) for p in mappings]
                    )
                diag = diagnose_bind_failure(port, tcp_info=tcp_info)
                unavailable.append(f"{port}（{diag['label']}）")
        if unavailable:
            raise HTTPException(
                status_code=409,
                detail=f"以下端口不可用，无法分配：{', '.join(unavailable)}。请更换端口后重试。",
            )

        was_engine_running = engine_manager.status().running
        was_router_running = bool(pool_router.payload().get("running"))
        if (was_engine_running or was_router_running) and node_test_running():
            raise HTTPException(
                status_code=409,
                detail="A node test is running. Wait for it to finish before restarting the engine.",
            )

        released_ports = [int(port) for port in previous_mappings if port not in mappings]
        app_state.port_mappings = dict(sorted(mappings.items(), key=lambda item: int(item[0])))

        def same_port_node(port: str) -> bool:
            previous = previous_mappings.get(port)
            current = app_state.port_mappings.get(port)
            return bool(previous and current and previous.node_tag == current.node_tag)

        app_state.exit_ip_cache = {
            port: cache
            for port, cache in app_state.exit_ip_cache.items()
            if same_port_node(port)
        }
        app_state.local_proxy_check_results = {
            port: result
            for port, result in app_state.local_proxy_check_results.items()
            if same_port_node(port)
        }
        await save_async()
        restarted = False
        stopped = False
        if was_engine_running or was_router_running:
            if runtime_ports():
                try:
                    await restart_runtime()
                    remaining_runtime = set(runtime_ports())
                    await wait_for_ports_released(
                        [port for port in released_ports if port not in remaining_runtime]
                    )
                    restarted = True
                except (ConfigError, EngineError, PoolRouterError) as exc:
                    raise HTTPException(status_code=400, detail=f"Port mappings saved, but engine restart failed: {exc}") from exc
            else:
                await pool_router.stop()
                await engine_manager.stop()
                clear_runtime_port_caches(expected_ports=[])
                await wait_for_ports_released(released_ports)
                stopped = True
        return {
            "ok": True,
            "mappings": {key: value.model_dump() for key, value in app_state.port_mappings.items()},
            "engine_restarted": restarted,
            "engine_stopped": stopped,
            "engine": engine_status_payload(),
        }

    def pool_payload(pool: ProxyPool, request: Request | None = None) -> dict:
        by_tag = node_by_tag()
        members = []
        for member in pool.members:
            node = by_tag.get(member.node_tag)
            latency = app_state.latency_cache.get(member.node_tag)
            members.append(
                {
                    **member.model_dump(),
                    "node_name": node.name if node else None,
                    "node_type": node.type if node else None,
                    "alive": latency.alive if latency else None,
                    "delay": latency.delay if latency else None,
                }
            )
        authority = proxy_authority(pool.listen_port, request)
        return {
            **pool.model_dump(exclude={"members"}),
            "members": members,
            "http_proxy": f"http://{authority}",
            "socks5_proxy": f"socks5://{authority}",
        }

    def validate_pool_request(payload: PoolUpsertRequest, *, pool_id: str | None = None) -> ProxyPool:
        if payload.policy not in {"round_robin", "weighted_round_robin", "time_window"}:
            raise HTTPException(status_code=400, detail="不支持的节点池调度策略")
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="节点池名称不能为空")
        known = node_by_tag()
        tags = [member.node_tag for member in payload.members]
        missing = sorted(set(tags) - set(known))
        if missing:
            raise HTTPException(status_code=400, detail=f"包含不存在的节点：{', '.join(missing)}")
        if len(tags) != len(set(tags)):
            raise HTTPException(status_code=400, detail="同一节点池内不能重复添加相同节点")
        if payload.enabled and not any(member.enabled and not member.draining for member in payload.members):
            raise HTTPException(status_code=400, detail="启用的节点池至少需要 1 个活跃成员")

        port = int(payload.listen_port)
        conflict_pool = next((pool for pool in app_state.pools if pool.id != pool_id and pool.listen_port == port), None)
        if conflict_pool:
            raise HTTPException(status_code=409, detail=f"端口 {port} 已被节点池「{conflict_pool.name}」占用")
        if str(port) in app_state.port_mappings:
            raise HTTPException(status_code=409, detail=f"端口 {port} 已被本地端口映射占用")
        conflict_relay = next((listener for listener in app_state.relay_listeners if listener.listen_port == port), None)
        if conflict_relay:
            raise HTTPException(status_code=409, detail=f"端口 {port} 已被链式中转入口「{conflict_relay.name}」占用")
        reserved = reserved_ports()
        if port in reserved:
            raise HTTPException(
                status_code=409,
                detail=f"端口 {port} 为系统保留端口（{reserved[port][1]}）",
            )
        old = next((pool for pool in app_state.pools if pool.id == pool_id), None)
        if (old is None or old.listen_port != port) and not _can_bind_tcp_port(port):
            raise HTTPException(status_code=409, detail=f"端口 {port} 已被系统其他进程占用，请点击「推荐空闲端口」更换")

        now = utc_now_iso()
        return ProxyPool(
            id=pool_id or ProxyPool(name=name, listen_port=port).id,
            name=name, listen_port=port, policy=payload.policy,
            rotation_interval_seconds=payload.rotation_interval_seconds,
            enabled=payload.enabled, members=payload.members,
            created_at=old.created_at if old else now, updated_at=now,
        )

    async def restart_for_pool_change() -> None:
        if not engine_manager.status().running:
            return
        if node_test_running():
            raise HTTPException(status_code=409, detail="当前有节点测速正在运行，请等待测速结束后再保存节点池。")
        if runtime_ports():
            await restart_runtime()
        else:
            await pool_router.stop()
            await engine_manager.stop()
            clear_runtime_port_caches(expected_ports=[])

    def require_pool_router() -> None:
        if not pool_router.available():
            raise HTTPException(status_code=409, detail="Pool Router 未安装，请先运行安装脚本构建 Go Router。")

    @app.get("/api/pools")
    async def pools(request: Request):
        refresh_state_from_disk()
        return {"router": pool_router.payload(), "pools": [pool_payload(pool, request) for pool in app_state.pools]}

    @app.get("/api/pools/suggest-port")
    async def suggest_pool_port(start_port: int = 8201):
        refresh_state_from_disk()
        start = max(1024, min(65535, int(start_port)))
        if engine_manager.status().running and router_mode() and pool_router.payload().get("running"):
            try:
                await refresh_router_listener_ports()
            except PoolRouterError:
                pass
        allocated = await asyncio.to_thread(allocate_available_ports, start, 1, [], [])
        ports_found = allocated.get("ports") or []
        if not ports_found:
            raise HTTPException(status_code=409, detail="未能找到空闲端口，请手动指定 1024-65535 范围内的端口")
        return {"ok": True, "port": int(ports_found[0])}

    @app.post("/api/pools")
    async def create_pool(payload: PoolUpsertRequest, request: Request):
        require_pool_router()
        pool = validate_pool_request(payload)
        prev_pools = [item.model_copy(deep=True) for item in app_state.pools]
        app_state.pools.append(pool)
        await save_async()
        try:
            await restart_for_pool_change()
        except HTTPException:
            app_state.pools = prev_pools
            await save_async()
            raise
        except (ConfigError, EngineError, PoolRouterError) as exc:
            app_state.pools = prev_pools
            await save_async()
            raise HTTPException(status_code=400, detail=f"节点池创建已回滚，引擎重载失败：{exc}") from exc
        await asyncio.to_thread(traffic_store.event, "pool_created", f"创建节点池「{pool.name}」(:{pool.listen_port})", entity_type="pool", entity_id=pool.id)
        return {"ok": True, "pool": pool_payload(pool, request)}

    @app.put("/api/pools/{pool_id}")
    async def update_pool(pool_id: str, payload: PoolUpsertRequest, request: Request):
        require_pool_router()
        index = next((i for i, pool in enumerate(app_state.pools) if pool.id == pool_id), None)
        if index is None:
            raise HTTPException(status_code=404, detail="节点池不存在")
        pool = validate_pool_request(payload, pool_id=pool_id)
        prev_pools = [item.model_copy(deep=True) for item in app_state.pools]
        app_state.pools[index] = pool
        await save_async()
        try:
            await restart_for_pool_change()
        except HTTPException:
            app_state.pools = prev_pools
            await save_async()
            raise
        except (ConfigError, EngineError, PoolRouterError) as exc:
            app_state.pools = prev_pools
            await save_async()
            raise HTTPException(status_code=400, detail=f"节点池更新已回滚，引擎重载失败：{exc}") from exc
        await asyncio.to_thread(traffic_store.event, "pool_updated", f"更新节点池「{pool.name}」(:{pool.listen_port})", entity_type="pool", entity_id=pool.id)
        return {"ok": True, "pool": pool_payload(pool, request)}

    @app.patch("/api/pools/{pool_id}/enabled")
    async def set_pool_enabled(pool_id: str, payload: PoolEnabledRequest, request: Request):
        require_pool_router()
        pool = next((item for item in app_state.pools if item.id == pool_id), None)
        if not pool:
            raise HTTPException(status_code=404, detail="节点池不存在")
        if payload.enabled and not any(member.enabled and not member.draining for member in pool.members):
            raise HTTPException(status_code=400, detail="启用的节点池至少需要 1 个活跃成员")
        if pool.enabled == payload.enabled:
            return {"ok": True, "pool": pool_payload(pool, request)}
        if not payload.enabled and any(r.enabled and r.target_type == "pool" and r.target_pool_id == pool_id for r in app_state.relay_routes):
            raise HTTPException(status_code=409, detail="仍有启用的中转节点路由使用该节点池，请先停用或切换对应中转节点")
        prev_pools = [item.model_copy(deep=True) for item in app_state.pools]
        pool.enabled = payload.enabled
        pool.updated_at = utc_now_iso()
        await save_async()
        try:
            await restart_for_pool_change()
        except HTTPException:
            app_state.pools = prev_pools
            await save_async()
            raise
        except (ConfigError, EngineError, PoolRouterError) as exc:
            app_state.pools = prev_pools
            await save_async()
            raise HTTPException(status_code=400, detail=f"节点池状态变更已回滚，引擎重载失败：{exc}") from exc
        action = "pool_enabled" if pool.enabled else "pool_disabled"
        message = f"启用节点池「{pool.name}」" if pool.enabled else f"停用节点池「{pool.name}」"
        await asyncio.to_thread(traffic_store.event, action, message, entity_type="pool", entity_id=pool.id)
        return {"ok": True, "pool": pool_payload(pool, request)}

    @app.post("/api/pools/{pool_id}/advance")
    async def advance_pool(pool_id: str):
        pool = next((item for item in app_state.pools if item.id == pool_id), None)
        if not pool:
            raise HTTPException(status_code=404, detail="节点池不存在")
        try:
            result = await pool_router.advance(f"pool-{pool_id}")
        except PoolRouterError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await asyncio.to_thread(traffic_store.event, "pool_advanced", f"手动切换「{pool.name}」下一出口成员", entity_type="pool", entity_id=pool.id)
        return result

    @app.post("/api/pools/{pool_id}/members/{node_tag}/drain")
    async def drain_pool_member(pool_id: str, node_tag: str, payload: PoolDrainRequest):
        require_pool_router()
        pool = next((item for item in app_state.pools if item.id == pool_id), None)
        if not pool:
            raise HTTPException(status_code=404, detail="节点池不存在")
        member = next((item for item in pool.members if item.node_tag == node_tag), None)
        if not member:
            raise HTTPException(status_code=404, detail="节点池成员不存在")
        prev_pools = [item.model_copy(deep=True) for item in app_state.pools]
        member.draining = payload.draining
        pool.updated_at = utc_now_iso()
        if pool.enabled and not any(item.enabled and not item.draining for item in pool.members):
            app_state.pools = prev_pools
            raise HTTPException(status_code=400, detail="启用的节点池至少需要 1 个活跃成员")
        await save_async()
        try:
            await restart_for_pool_change()
        except HTTPException:
            app_state.pools = prev_pools
            await save_async()
            raise
        except (ConfigError, EngineError, PoolRouterError) as exc:
            app_state.pools = prev_pools
            await save_async()
            raise HTTPException(status_code=400, detail=f"成员排空状态已回滚，引擎重载失败：{exc}") from exc
        action = "排空成员" if payload.draining else "恢复成员"
        node_obj = node_by_tag().get(node_tag)
        node_label = node_obj.name if node_obj else node_tag
        await asyncio.to_thread(traffic_store.event, "pool_member_state", f"节点池「{pool.name}」{action}：{node_label}", entity_type="pool", entity_id=pool.id)
        return {"ok": True, "pool": pool_payload(pool)}

    @app.delete("/api/pools/{pool_id}")
    async def delete_pool(pool_id: str):
        pool = next((item for item in app_state.pools if item.id == pool_id), None)
        if not pool:
            raise HTTPException(status_code=404, detail="节点池不存在")
        if any(r.enabled and r.target_type == "pool" and r.target_pool_id == pool_id for r in app_state.relay_routes):
            raise HTTPException(status_code=409, detail="仍有启用的中转节点路由使用该节点池，请先解绑对应中转节点")
        prev_pools = [item.model_copy(deep=True) for item in app_state.pools]
        app_state.pools = [item for item in app_state.pools if item.id != pool_id]
        await save_async()
        try:
            await restart_for_pool_change()
        except HTTPException:
            app_state.pools = prev_pools
            await save_async()
            raise
        except (ConfigError, EngineError, PoolRouterError) as exc:
            app_state.pools = prev_pools
            await save_async()
            raise HTTPException(status_code=400, detail=f"节点池删除已回滚，引擎重载失败：{exc}") from exc
        await asyncio.to_thread(traffic_store.event, "pool_deleted", f"删除节点池「{pool.name}」(:{pool.listen_port})", entity_type="pool", entity_id=pool.id)
        return {"ok": True}

    def traffic_seconds(value: str) -> int:
        ranges = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}
        if value not in ranges:
            raise HTTPException(status_code=400, detail="Invalid traffic range")
        return ranges[value]

    @app.get("/api/traffic/overview")
    async def traffic_overview(range: str = "24h"):
        seconds = traffic_seconds(range)
        overview = await asyncio.to_thread(traffic_store.overview, seconds)
        running = engine_manager.status().running
        overview["active_peak"] = int(overview.get("active") or 0)
        overview["active"] = int(router_telemetry.get("live_active") or 0) if running else 0
        overview.update({
            "range": range,
            "upload_rate": float(router_telemetry.get("live_upload_rate") or 0.0) if running else 0.0,
            "download_rate": float(router_telemetry.get("live_download_rate") or 0.0) if running else 0.0,
            "router": traffic_router_payload(),
        })
        return overview

    @app.get("/api/traffic/entities")
    async def traffic_entities(type: str = "port", range: str = "24h"):
        if type not in {"port", "pool", "relay", "node"}:
            raise HTTPException(status_code=400, detail="Invalid traffic entity type")
        db_rows = await asyncio.to_thread(traffic_store.entities, type, traffic_seconds(range))
        running = engine_manager.status().running
        live_map: dict[str, int] = (clash_conn_tracker.get(f"live_{type}_active") or {}) if running else {}
        by_id: dict[str, dict] = {}
        for row in db_rows:
            eid = str(row["entity_id"])
            by_id[eid] = {
                "entity_id": eid,
                "upload": int(row.get("upload") or 0),
                "download": int(row.get("download") or 0),
                "active_peak": int(row.get("active") or 0),
                "active": int(live_map.get(eid, 0)),
                "last_activity": row.get("last_activity"),
            }

        def _ensure_entry(eid: str) -> dict:
            entry = by_id.get(eid)
            if entry is None:
                entry = {
                    "entity_id": eid,
                    "upload": 0,
                    "download": 0,
                    "active_peak": 0,
                    "active": int(live_map.get(eid, 0)),
                    "last_activity": None,
                }
                by_id[eid] = entry
            return entry

        if type == "port":
            for port_str in app_state.port_mappings:
                _ensure_entry(str(port_str))
        elif type == "pool":
            for pool in app_state.pools:
                _ensure_entry(pool.id)
        elif type == "relay":
            for route in app_state.relay_routes:
                _ensure_entry(route.id)
        else:
            for ntag in live_map:
                _ensure_entry(ntag)

        names = {node.tag: node.name for node in app_state.nodes}
        pools_by_id = {pool.id: pool for pool in app_state.pools}
        routes_by_id = {route.id: route for route in app_state.relay_routes}
        listeners_by_id = {item.id: item for item in app_state.relay_listeners}
        values: list[dict] = []
        for eid, item in by_id.items():
            if type == "port":
                mapping = app_state.port_mappings.get(eid)
                item["name"] = names.get(mapping.node_tag) if mapping else eid
                item["enabled"] = bool(mapping)
            elif type == "pool":
                pool_obj = pools_by_id.get(eid)
                if pool_obj:
                    item["name"] = pool_obj.name
                    item["port"] = pool_obj.listen_port
                    item["enabled"] = pool_obj.enabled
                else:
                    item["name"] = eid
                    item["enabled"] = False
            elif type == "relay":
                route = routes_by_id.get(eid)
                if route:
                    listener = listeners_by_id.get(route.listener_id)
                    port_label = listener.public_port or listener.listen_port if listener else None
                    item["name"] = route.name or route.auth_user or route.id
                    item["enabled"] = bool(route.enabled and listener and listener.enabled)
                    item["target_type"] = route.target_type
                    if route.target_type == "direct":
                        item["target_label"] = "VPS 直连"
                    elif route.target_type == "node":
                        item["target_label"] = names.get(route.target_node_tag, route.target_node_tag or "单节点")
                    elif route.target_type == "pool":
                        pool_obj = pools_by_id.get(route.target_pool_id)
                        item["target_label"] = f"节点池: {pool_obj.name}" if pool_obj else "节点池"
                    elif route.target_type == "selector":
                        item["target_label"] = "热切换组"
                    if port_label:
                        item["port"] = port_label
                    if listener:
                        item["protocol"] = listener.protocol
                else:
                    item["name"] = eid
                    item["enabled"] = False
            else:
                item["name"] = names.get(eid, eid)
            values.append(item)

        values.sort(
            key=lambda row: (
                -(int(row.get("upload") or 0) + int(row.get("download") or 0)),
                -int(row.get("active") or 0),
                0 if row.get("enabled", True) else 1,
                str(row.get("name") or row.get("entity_id") or "").lower(),
            )
        )
        return {"type": type, "range": range, "items": values}

    @app.get("/api/traffic/entities/{entity_type}/{entity_id}")
    async def traffic_entity(entity_type: str, entity_id: str, range: str = "24h"):
        if entity_type not in {"port", "pool", "relay", "node"}:
            raise HTTPException(status_code=400, detail="Invalid traffic entity type")
        return await asyncio.to_thread(traffic_store.detail, entity_type, entity_id, traffic_seconds(range))

    @app.get("/api/traffic/events")
    async def traffic_events(limit: int = 100, entity_type: str | None = None, entity_id: str | None = None):
        return {"items": await asyncio.to_thread(traffic_store.events, limit, entity_type, entity_id)}

    @app.get("/api/ports")
    async def ports():
        refresh_state_from_disk()
        return _ports_payload()

    @app.post("/api/ports/check")
    async def check_ports(payload: PortAvailabilityRequest):
        if engine_manager.status().running and router_mode() and pool_router.payload().get("running"):
            try:
                await refresh_router_listener_ports()
            except PoolRouterError:
                pass

        def run_check() -> dict:
            checked = {}
            reserved = reserved_ports()
            pool_by_port = {pool.listen_port: pool for pool in app_state.pools}
            relay_by_port = {item.listen_port: item for item in app_state.relay_listeners}
            ignored = {int(port) for port in payload.ignore_ports}
            engine_running = engine_manager.status().running
            if not engine_running:
                project_listening: set[int] = set()
            elif router_mode():
                # Public ports are served by the router; a blind connect probe
                # would attribute foreign listeners to this project.
                project_listening = (
                    set(router_listener_ports) if pool_router.payload()["running"] else set()
                )
            else:
                # Fresh probe for explicit check requests; keep it off the event loop.
                project_listening = set(_listening_local_ports(mapped_ports()))
            tcp_info: dict[int, dict] | None = None
            for port in payload.ports:
                if port < 1024 or port > 65535:
                    checked[str(port)] = {"available": False, "reason": "invalid", "label": "端口无效"}
                    continue
                if port in reserved:
                    reason, label = reserved[port]
                    checked[str(port)] = {"available": False, "reason": reason, "label": label}
                    continue
                if port in pool_by_port:
                    checked[str(port)] = {
                        "available": False,
                        "reason": "project-pool",
                        "label": f"已被节点池「{pool_by_port[port].name}」占用",
                    }
                    continue
                if port in relay_by_port:
                    checked[str(port)] = {
                        "available": False,
                        "reason": "project-relay",
                        "label": f"已被中转监听「{relay_by_port[port].name}」占用",
                    }
                    continue
                if str(port) in app_state.port_mappings:
                    if engine_running and port not in project_listening and not _can_bind_tcp_port(port):
                        # Mapped but not served and not bindable: a foreign
                        # process holds the port, so the runtime skipped it.
                        if tcp_info is None:
                            tcp_info = inspect_tcp_ports(payload.ports)
                        extra = diagnose_bind_failure(port, tcp_info=tcp_info)
                        item = {
                            "available": False,
                            "reason": "project-mapped-conflict",
                            "label": "已分配但被其他程序占用",
                        }
                        if extra.get("owner_pid"):
                            item["owner_pid"] = extra["owner_pid"]
                        if extra.get("owner_process"):
                            item["owner_process"] = extra["owner_process"]
                        checked[str(port)] = item
                        continue
                    if port in ignored:
                        checked[str(port)] = {
                            "available": True,
                            "reason": "reusable",
                            "label": "可复用（保存后释放原映射）",
                        }
                        continue
                    if engine_running and port in project_listening:
                        checked[str(port)] = {
                            "available": False,
                            "reason": "project-listening",
                            "label": "本项目正在监听",
                        }
                    else:
                        checked[str(port)] = {
                            "available": False,
                            "reason": "project-mapped",
                            "label": "已分配端口",
                        }
                    continue
                if not _can_bind_tcp_port(port):
                    if tcp_info is None:
                        tcp_info = inspect_tcp_ports(payload.ports)
                    checked[str(port)] = diagnose_bind_failure(port, tcp_info=tcp_info)
                else:
                    checked[str(port)] = {"available": True, "reason": "available", "label": "可用"}
            return checked

        return {"ports": await asyncio.to_thread(run_check)}

    @app.post("/api/ports/allocate")
    async def allocate_ports(payload: PortAllocateRequest):
        if engine_manager.status().running and router_mode() and pool_router.payload().get("running"):
            try:
                await refresh_router_listener_ports()
            except PoolRouterError:
                pass
        return await asyncio.to_thread(
            allocate_available_ports,
            payload.start_port,
            payload.count,
            payload.exclude,
            payload.ignore_ports,
        )

    @app.post("/api/proxy-check")
    async def local_proxy_check(payload: LocalProxyCheckRequest):
        try:
            result = await run_local_proxy_check(payload)
            if payload.port:
                app_state.local_proxy_check_results[str(payload.port)] = result
                await save_async()
            return result
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/proxy-check/start")
    async def start_local_proxy_check(payload: LocalProxyCheckStartRequest):
        if active_local_proxy_check_job["id"] is not None or local_proxy_check_job_lock.locked():
            raise HTTPException(status_code=409, detail="A local proxy check job is already running")
        cleanup_all_jobs()
        ports = [int(port) for port in (payload.ports or mapped_ports())]
        ports = sorted(dict.fromkeys(ports))
        if not ports:
            raise HTTPException(status_code=400, detail="No ports to check")
        job = LocalProxyCheckJob(id=str(uuid.uuid4()), total=len(ports))
        local_proxy_check_jobs[job.id] = job
        active_local_proxy_check_job["id"] = job.id
        asyncio.create_task(run_local_proxy_check_job(job.id, ports, payload.timeout, payload.concurrency))
        return job.model_dump()

    @app.get("/api/proxy-check/jobs/{job_id}")
    async def get_local_proxy_check_job(job_id: str):
        job = local_proxy_check_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Local proxy check job not found")
        return job.model_dump()

    @app.post("/api/proxy-check/jobs/{job_id}/cancel")
    async def cancel_local_proxy_check_job(job_id: str):
        job = local_proxy_check_mgr.request_cancel(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Local proxy check job not found")
        return job.model_dump()

    async def run_local_proxy_check_job(job_id: str, ports: list[int], timeout: int, concurrency: int) -> None:
        job = local_proxy_check_jobs[job_id]
        async with local_proxy_check_job_lock:
            try:
                idx = 0
                worker_count = max(
                    1,
                    min(int(concurrency or 3), performance.max_proxycheck_concurrency, len(ports)),
                )

                async def worker():
                    nonlocal idx
                    while idx < len(ports):
                        if job_id in canceled_local_proxy_check_jobs:
                            return
                        port = ports[idx]
                        idx += 1
                        try:
                            result = await run_local_proxy_check(
                                LocalProxyCheckRequest(port=port, timeout=timeout)
                            )
                        except Exception as exc:
                            result = {
                                "id": port,
                                "proxy_url": f"http://127.0.0.1:{port}/",
                                "exit_ip": "",
                                "country": "",
                                "country_code": "",
                                "score": 0,
                                "grade": "ERR",
                                "summary": "本地检测失败",
                                "error": str(exc),
                                "items": [
                                    {
                                        "target": "base_connectivity",
                                        "status": "fail",
                                        "message": str(exc),
                                    }
                                ],
                            }
                        job.results[str(port)] = result
                        app_state.local_proxy_check_results[str(port)] = result
                        job.completed += 1
                        touch_job(job)
                        save_later()

                await asyncio.gather(*(worker() for _ in range(worker_count)))
                job.status = "canceled" if job_id in canceled_local_proxy_check_jobs else "done"
                touch_job(job)
            except Exception as exc:
                if job_id in canceled_local_proxy_check_jobs:
                    job.status = "canceled"
                else:
                    job.status = "error"
                    job.error = str(exc)
                touch_job(job)
            finally:
                await flush_save()
                if active_local_proxy_check_job["id"] == job_id:
                    active_local_proxy_check_job["id"] = None
                canceled_local_proxy_check_jobs.discard(job_id)

    @app.get("/api/ports/{port}/ip")
    async def port_ip(port: int):
        if str(port) not in app_state.port_mappings:
            raise HTTPException(status_code=404, detail="Port mapping not found")
        result = await query_exit_ip(port, app_state, engine_manager)
        geoip = await enrich_geoip_now(result.ip) if result.ip else None
        result.geoip = geoip
        app_state.exit_ip_cache[str(port)] = result
        await save_async()
        return {
            "port": port,
            "node_tag": app_state.port_mappings[str(port)].node_tag,
            "exit_ip": result.ip,
            "geoip": geoip,
            "geoip_summary": geoip_summary(geoip),
            "geoip_compact": geoip_compact_summary(geoip),
            "error": result.error,
        }

    @app.get("/api/proxy/fastest")
    async def fastest_proxy(
        request: Request,
        scheme: str = "http",
        require_running: bool = True,
        check: bool = False,
        target_url: str | None = None,
    ):
        refreshed = refresh_state_from_disk()
        scheme = scheme.lower().strip()
        if scheme not in {"http", "socks5"}:
            raise HTTPException(status_code=400, detail="scheme must be http or socks5")
        engine_status = engine_status_payload(request)
        if require_running and not engine_status["ready"]:
            raise HTTPException(status_code=409, detail="Engine is not running or mapped ports are not ready")
        by_tag = node_by_tag()
        candidates = []
        for port_text, mapping in app_state.port_mappings.items():
            latency = app_state.latency_cache.get(mapping.node_tag)
            if not latency or not latency.alive:
                continue
            try:
                port = int(port_text)
            except ValueError:
                continue
            success_count = sum(1 for item in latency.target_results or [] if item.get("ok"))
            if not latency.target_results and latency.alive:
                success_count = 1
            delay = latency.delay if latency.delay is not None else 10**9
            candidates.append((success_count, delay, port, mapping, latency))
        candidates = sorted(candidates, key=lambda item: (-item[0], item[1], item[2]))
        if not candidates:
            raise HTTPException(status_code=404, detail="No tested alive proxy mapping is available")
        if check:
            urls = [target_url] if target_url else None
            # Same bounded concurrency as /api/test-ports; a serial loop over
            # hundreds of mapped ports could hold this request for minutes.
            semaphore = asyncio.Semaphore(performance.max_port_test_concurrency)

            async def check_candidate(port: int, mapping: PortMapping) -> None:
                async with semaphore:
                    tag, checked_port, result, detail = await validate_assigned_tag(mapping.node_tag, port, urls)
                store_port_test_result(tag, checked_port, result, detail)

            await asyncio.gather(*(check_candidate(port, mapping) for _, _, port, mapping, _ in candidates))
            await save_async()
            checked_candidates = []
            for _, _, port, mapping, _ in candidates:
                latency = app_state.latency_cache.get(mapping.node_tag)
                if not latency or not latency.alive:
                    continue
                success_count = sum(1 for item in latency.target_results or [] if item.get("ok"))
                if not latency.target_results:
                    success_count = 1
                delay = latency.delay if latency.delay is not None else 10**9
                checked_candidates.append((success_count, delay, port, mapping, latency))
            candidates = sorted(checked_candidates, key=lambda item: (-item[0], item[1], item[2]))
            if not candidates:
                raise HTTPException(status_code=404, detail="No live proxy mapping passed real-time validation")
        success_count, delay, port, mapping, latency = candidates[0]
        authority = proxy_authority(port, request)
        node = by_tag.get(mapping.node_tag)
        exit_cache = app_state.exit_ip_cache.get(str(port))
        return {
            "ok": True,
            "scheme": scheme,
            "proxy": f"{scheme}://{authority}",
            "http_proxy": f"http://{authority}",
            "socks5_proxy": f"socks5://{authority}",
            "host": proxy_connect_host(request),
            "port": port,
            "node_tag": mapping.node_tag,
            "node_name": node.name if node else None,
            "type": node.type if node else None,
            "node": node.model_dump(exclude={"outbound"}) if node else None,
            "delay": delay,
            "target_success_count": success_count,
            "real_time_checked": check,
            "check_target_url": target_url,
            "exit_ip": exit_cache.ip if exit_cache else latency.exit_ip,
            "geoip": exit_cache.geoip if exit_cache else latency.geoip,
            "latency": attach_geoip_to_result(latency).model_dump(),
            "engine": engine_status,
            "state_updated_at": app_state.updated_at,
            "state_refreshed": refreshed,
        }

    @app.post("/api/start")
    async def start():
        if not runtime_ports():
            if app_state.relay_listeners and not relay_ports():
                detail = "已配置中转入口，但尚未绑定启用的中转节点；请先为入口创建路由，或在本地端口分配中映射节点"
            elif not app_state.pools and not app_state.relay_routes:
                detail = "尚未配置任何可运行的服务：请先创建一个链式中转节点，或在本地分配节点/节点池"
            else:
                detail = "当前节点池与中转节点均未启用，请至少启用一个入口路由、节点池或本地端口映射"
            raise HTTPException(status_code=400, detail=detail)
        if node_test_running():
            raise HTTPException(
                status_code=409,
                detail="A node test is running. Wait for it to finish before starting the engine.",
        )
        try:
            config_written, router_written = await restart_runtime()
            return {"ok": True, "engine": engine_status_payload(), "config_written": config_written, "router_config_written": router_written}
        except (ConfigError, EngineError, PoolRouterError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/stop")
    async def stop():
        previous_tcp = sorted(
            set(router_listener_ports)
            | set(listening_ports_cache.get("ports") or set())
            | set(router_expected_ports())
            | set(relay_tcp_ports())
        )
        previous_udp = sorted(set(relay_udp_ports()))
        was_running = engine_manager.status().running or bool(pool_router.payload().get("running"))
        await asyncio.gather(pool_router.stop(), engine_manager.stop())
        clear_runtime_port_caches()
        if was_running and (previous_tcp or previous_udp):
            await wait_for_ports_released(previous_tcp, udp_ports=previous_udp)
        return {"ok": True, "engine": engine_manager.status().model_dump()}

    @app.post("/api/doctor")
    async def doctor(payload: DoctorRequest | None = None):
        return await asyncio.to_thread(run_doctor_script, (payload or DoctorRequest()).timeout)

    app.state.proxy_pool_state = app_state
    app.state.proxy_pool_store = state_store
    app.state.proxy_pool_engine = engine_manager
    app.state.proxy_pool_router_tick = router_runtime_tick
    app.state.proxy_traffic_sample = sample_router_traffic
    return app


def run_doctor_script(timeout: int = 30) -> dict:
    """Wrapper that delegates to utils.run_doctor_script but uses this module's
    _doctor_command so test monkeypatching of api_module._doctor_command works."""
    from .utils import run_doctor_script as _impl
    return _impl(timeout, command_fn=_doctor_command)
