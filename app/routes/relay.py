from __future__ import annotations

import asyncio
import hmac
import secrets
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from ..engine import (
    EngineError,
    EngineManager,
    diagnose_bind_failure,
    diagnose_udp_bind_failure,
    inspect_tcp_ports,
    inspect_udp_ports,
)
from ..generator import ConfigError
from ..models import AppState, ProxyNode, RelayListener, RelayRoute, TlsProfile, utc_now_iso
from ..pool_router import PoolRouterError, PoolRouterManager
from ..relay import (
    DEFAULT_SELF_SIGNED_SNI,
    SUPPORTED_SS_METHODS,
    build_relay_clash_proxy,
    build_relay_share_uri,
    build_relay_singbox_outbound,
    compute_cert_sha256_from_pem,
    default_tls_mode_for_protocol,
    effective_single_user,
    generate_reality_keypair,
    generate_short_id,
    generate_ss2022_key,
    generate_tls_keypair,
    is_ss_2022_method,
    listener_uses_tcp,
    listener_uses_udp,
    redact_relay_listener,
    redact_tls_profile,
    render_relay_subscription,
    resolve_listener_public_host,
    resolve_listener_public_port,
    validate_listener_tls_mode,
)
from ..schemas import (
    RelayBatchCheckRequest,
    RelayListenerUpsertRequest,
    RelayRouteUpsertRequest,
    RelaySwitchExitRequest,
    TlsProfileUpsertRequest,
)
from ..settings import current_clash_api_addr, current_relay_port_range
from ..tester import test_nodes_with_temporary_engine
from ..traffic import TrafficStore


@dataclass
class RelayContext:
    get_state: Callable[[], AppState]
    refresh_state_from_disk: Callable[[], bool]
    save_async: Callable[[], Awaitable[None]]
    engine_manager: EngineManager
    pool_router: PoolRouterManager
    traffic_store: TrafficStore
    reserved_ports: Callable[[], dict[int, tuple[str, str]]]
    mapped_ports: Callable[[], list[int]]
    proxy_connect_host: Callable[[Request | None], str]
    node_test_running: Callable[[], bool]
    test_job_lock: asyncio.Lock
    restart_runtime: Callable[[], Awaitable[tuple[bool, bool]]]
    engine_status_payload: Callable[[Request | None], dict]
    wait_for_ports_released: Callable[..., Awaitable[None]]
    clear_runtime_port_caches: Callable[..., None]
    can_bind_tcp: Callable[[int], bool]
    can_bind_udp: Callable[[int], bool]
    runtime_ports: Callable[[], list[int]]
    geoip_payload_with_summaries: Callable[[str | None], dict | None]
    enrich_geoip_now: Callable[[str | None], Awaitable[dict | None]]


_COMMON_WELL_KNOWN_PORTS = frozenset({
    20000, 22222, 25565, 27017, 28017, 30000, 32400, 33060, 33890, 40000, 50000, 51413, 51820, 54321,
})


def ufw_command_for_listener(protocol: str, port: int, *, use_tcp: bool | None = None, use_udp: bool | None = None) -> str:
    """Return exact UFW allow command matching the listener's transport stacks."""
    if use_tcp is None or use_udp is None:
        probe = RelayListener(name="ufw-probe", protocol=protocol, listen_port=port)  # type: ignore[arg-type]
        use_tcp = listener_uses_tcp(probe)
        use_udp = listener_uses_udp(probe)
    if use_tcp and use_udp:
        return f"sudo ufw allow {port}/tcp && sudo ufw allow {port}/udp"
    if use_udp:
        return f"sudo ufw allow {port}/udp"
    return f"sudo ufw allow {port}/tcp"


def _tls_ref_counts(state: AppState) -> dict[str, int]:
    counts: dict[str, int] = {}
    for listener in state.relay_listeners:
        if listener.tls_profile_id:
            counts[listener.tls_profile_id] = counts.get(listener.tls_profile_id, 0) + 1
    return counts


def _route_counts(state: AppState) -> dict[str, int]:
    counts: dict[str, int] = {}
    for route in state.relay_routes:
        counts[route.listener_id] = counts.get(route.listener_id, 0) + 1
    return counts


def _relay_lookups(state: AppState) -> tuple[dict[str, RelayListener], dict[str, TlsProfile], dict[str, ProxyNode], dict[str, Any]]:
    return (
        {item.id: item for item in state.relay_listeners},
        {item.id: item for item in state.tls_profiles},
        {item.tag: item for item in state.nodes},
        {item.id: item for item in state.pools},
    )


def build_relay_tls_profiles(state: AppState) -> list[dict[str, Any]]:
    refs = _tls_ref_counts(state)
    return [
        redact_tls_profile(item, ref_count=refs.get(item.id, 0))
        for item in state.tls_profiles
    ]


def build_relay_listeners(
    ctx: RelayContext,
    state: AppState,
    *,
    status_payload: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    counts = _route_counts(state)
    tls_by_id = {item.id: item for item in state.tls_profiles}
    resolved_status = status_payload if status_payload is not None else ctx.engine_status_payload(None)
    engine_running = bool(resolved_status.get("running"))
    listening_ports_set = set(resolved_status.get("listening_ports") or [])
    active_listener_ids = {route.listener_id for route in state.relay_routes if route.enabled}

    probes: dict[str, tuple[bool, bool]] = {}
    failed_tcp_ports: set[int] = set()
    failed_udp_ports: set[int] = set()
    for listener in state.relay_listeners:
        has_route = listener.id in active_listener_ids
        if not listener.enabled or (engine_running and has_route and listener.listen_port in listening_ports_set):
            continue
        port = listener.listen_port
        tcp_ok = (not listener_uses_tcp(listener)) or ctx.can_bind_tcp(port)
        udp_ok = (not listener_uses_udp(listener)) or ctx.can_bind_udp(port)
        probes[listener.id] = (tcp_ok, udp_ok)
        if not tcp_ok:
            failed_tcp_ports.add(port)
        elif not udp_ok:
            failed_udp_ports.add(port)

    # Batch OS socket table inspection across all blocked listeners instead of once per row.
    tcp_info_map = inspect_tcp_ports(sorted(failed_tcp_ports)) if failed_tcp_ports else {}
    udp_info_map = inspect_udp_ports(sorted(failed_udp_ports)) if failed_udp_ports else {}

    items: list[dict[str, Any]] = []
    for listener in state.relay_listeners:
        data = redact_relay_listener(
            listener,
            route_count=counts.get(listener.id, 0),
            tls_profile=tls_by_id.get(listener.tls_profile_id),
        )
        port = listener.listen_port
        has_route = listener.id in active_listener_ids
        if not listener.enabled:
            port_status = {"ok": True, "label": "已停用"}
        elif engine_running and has_route and port in listening_ports_set:
            port_status = {"ok": True, "label": "运行中"}
        else:
            tcp_ok, udp_ok = probes.get(listener.id, (True, True))
            if tcp_ok and udp_ok:
                if not has_route:
                    port_status = {"ok": True, "label": "待挂载节点"}
                elif engine_running:
                    port_status = {"ok": True, "label": "待重载生效"}
                else:
                    port_status = {"ok": True, "label": "端口可用"}
            elif not tcp_ok:
                port_status = {"ok": False, "label": diagnose_bind_failure(port, tcp_info=tcp_info_map).get("label", "TCP 占用")}
            else:
                port_status = {"ok": False, "label": diagnose_udp_bind_failure(port, udp_info=udp_info_map).get("label", "UDP 占用")}
        data["port_status"] = port_status
        data["ufw_command"] = ufw_command_for_listener(
            listener.protocol,
            port,
            use_tcp=listener_uses_tcp(listener),
            use_udp=listener_uses_udp(listener),
        )
        items.append(data)
    return items


def enrich_relay_route(
    ctx: RelayContext,
    route: RelayRoute,
    state: AppState,
    request: Request,
    *,
    lookups: tuple[dict[str, RelayListener], dict[str, TlsProfile], dict[str, ProxyNode], dict[str, Any]] | None = None,
    connect_host: str | None = None,
) -> dict[str, Any]:
    listener_by_id, tls_by_id, node_by_tag, pool_by_id = lookups or _relay_lookups(state)
    listener = listener_by_id.get(route.listener_id)
    tls_profile = tls_by_id.get(listener.tls_profile_id) if listener else None
    resolved_host = connect_host if connect_host is not None else ctx.proxy_connect_host(request)

    target_summary = ""
    exit_ip = ""
    geoip = None
    http_warning = False
    selector_candidates: list[dict[str, Any]] = []
    active_exit_tag = ""

    if route.target_type == "direct":
        target_summary = "VPS 直连本机 IP"
        active_exit_tag = "direct"
    elif route.target_type == "node":
        node = node_by_tag.get(route.target_node_tag)
        if node:
            target_summary = f"[{node.type.upper()}] {node.name}"
            http_warning = node.type == "http"
            latency = state.latency_cache.get(node.tag)
            if latency and latency.exit_ip:
                exit_ip = latency.exit_ip
                geoip = ctx.geoip_payload_with_summaries(exit_ip) or latency.geoip
            active_exit_tag = node.tag
        else:
            target_summary = f"节点缺失 ({route.target_node_tag})"
    elif route.target_type == "pool":
        pool = pool_by_id.get(route.target_pool_id)
        if pool:
            target_summary = f"节点池「{pool.name}」(:{pool.listen_port})"
            http_warning = True
            active_exit_tag = f"pool:{pool.id}"
        else:
            target_summary = f"节点池缺失 ({route.target_pool_id})"
    elif route.target_type == "selector":
        if route.selector_include_direct:
            selector_candidates.append({"tag": "direct", "label": "VPS 直连 (direct)", "type": "direct"})
        for ntag in route.selector_node_tags:
            node = node_by_tag.get(ntag)
            if not node:
                continue
            if node.type == "http":
                http_warning = True
            lat = state.latency_cache.get(node.tag)
            delay_suffix = f" · {lat.delay}ms" if lat and lat.alive and lat.delay is not None else ""
            ip_suffix = f" · {lat.exit_ip}" if lat and lat.exit_ip else ""
            selector_candidates.append(
                {
                    "tag": node.tag,
                    "label": f"[{node.type.upper()}] {node.name}{ip_suffix}{delay_suffix}",
                    "type": node.type,
                    "exit_ip": lat.exit_ip if lat else "",
                }
            )
        cand_tags = [item["tag"] for item in selector_candidates]
        active_exit_tag = (
            route.selector_default_tag
            if route.selector_default_tag in cand_tags
            else (cand_tags[0] if cand_tags else "")
        )
        if active_exit_tag == "direct":
            target_summary = f"热切换组 ({len(cand_tags)}项 · 当前: VPS 直连)"
        elif active_exit_tag in node_by_tag:
            active_node = node_by_tag[active_exit_tag]
            target_summary = f"热切换组 ({len(cand_tags)}项 · 当前: {active_node.name})"
            lat = state.latency_cache.get(active_exit_tag)
            if lat and lat.exit_ip:
                exit_ip = lat.exit_ip
                geoip = ctx.geoip_payload_with_summaries(exit_ip) or lat.geoip
        else:
            target_summary = "热切换组 (无候选)"

    share_uri = ""
    public_host = ""
    public_port = None
    if listener:
        public_host = resolve_listener_public_host(listener, tls_profile, resolved_host)
        public_port = resolve_listener_public_port(listener)
        try:
            share_uri = build_relay_share_uri(
                route,
                listener,
                tls_profile=tls_profile,
                connect_host=resolved_host,
            )
        except Exception:
            share_uri = ""

    return {
        **route.model_dump(),
        "listener_name": listener.name if listener else "",
        "listener_protocol": listener.protocol if listener else "",
        "listener_port": listener.listen_port if listener else None,
        "listener_enabled": listener.enabled if listener else False,
        "listener_tls_mode": listener.tls_mode if listener else "",
        "ufw_command": ufw_command_for_listener(
            listener.protocol,
            listener.listen_port,
            use_tcp=listener_uses_tcp(listener),
            use_udp=listener_uses_udp(listener),
        ) if listener else "",
        "effective_single_user": effective_single_user(listener) if listener else False,
        "public_host": public_host,
        "public_port": public_port,
        "target_summary": target_summary,
        "active_exit_tag": active_exit_tag,
        "selector_candidates": selector_candidates,
        "exit_ip": exit_ip,
        "geoip": geoip,
        "http_udp_protected": http_warning,
        "share_uri": share_uri,
    }


def build_relay_routes(ctx: RelayContext, state: AppState, request: Request) -> list[dict[str, Any]]:
    lookups = _relay_lookups(state)
    connect_host = ctx.proxy_connect_host(request)
    return [
        enrich_relay_route(ctx, route, state, request, lookups=lookups, connect_host=connect_host)
        for route in state.relay_routes
    ]


async def build_relay_snapshot(
    ctx: RelayContext,
    request: Request,
    *,
    status_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state = ctx.get_state()
    listeners = await asyncio.to_thread(build_relay_listeners, ctx, state, status_payload=status_payload)
    return {
        "tls_profiles": build_relay_tls_profiles(state),
        "listeners": listeners,
        "routes": build_relay_routes(ctx, state, request),
    }


def create_relay_router(ctx: RelayContext) -> APIRouter:
    router = APIRouter(tags=["relay"])

    def _state() -> AppState:
        return ctx.get_state()

    async def _ensure_subscription_token(state: AppState) -> str:
        if not state.relay_subscription_token:
            state.relay_subscription_token = secrets.token_urlsafe(24)
            await ctx.save_async()
        return state.relay_subscription_token

    async def _validate_listener_port_available(
        state: AppState,
        port: int,
        protocol: str,
        *,
        ignore_listener_id: str | None = None,
    ) -> None:
        reserved = ctx.reserved_ports()
        if port in reserved:
            raise HTTPException(status_code=409, detail=f"端口 {port} 已被系统组件占用（{reserved[port][1]}）")
        if port in set(ctx.mapped_ports()):
            raise HTTPException(status_code=409, detail=f"端口 {port} 已被本地固定映射占用")
        for pool in state.pools:
            if pool.listen_port == port:
                raise HTTPException(status_code=409, detail=f"端口 {port} 已被节点池「{pool.name}」占用")
        for existing in state.relay_listeners:
            if existing.id != ignore_listener_id and existing.listen_port == port:
                raise HTTPException(status_code=409, detail=f"端口 {port} 已被中转入口「{existing.name}」占用")

        old_listener = next(
            (item for item in state.relay_listeners if item.id == ignore_listener_id),
            None,
        )
        engine_running = ctx.engine_manager.status().running
        already_held_by_this_listener = bool(
            engine_running and old_listener is not None and old_listener.enabled and old_listener.listen_port == port
        )
        if already_held_by_this_listener:
            return

        temp_listener = RelayListener(name="probe", protocol=protocol, listen_port=port)  # type: ignore[arg-type]
        if listener_uses_tcp(temp_listener) and not await asyncio.to_thread(ctx.can_bind_tcp, port):
            tcp_info = await asyncio.to_thread(inspect_tcp_ports, [port])
            diag = diagnose_bind_failure(port, tcp_info=tcp_info)
            raise HTTPException(status_code=409, detail=f"TCP 端口 {port} 不可用（{diag['label']}）")
        if listener_uses_udp(temp_listener) and not await asyncio.to_thread(ctx.can_bind_udp, port):
            udp_info = await asyncio.to_thread(inspect_udp_ports, [port])
            diag = diagnose_udp_bind_failure(port, udp_info=udp_info)
            raise HTTPException(status_code=409, detail=f"UDP 端口 {port} 不可用（{diag['label']}）")

    def _enrich_route(route: RelayRoute, state: AppState, request: Request) -> dict[str, Any]:
        return enrich_relay_route(ctx, route, state, request)

    # ── TLS Profiles ────────────────────────────────────────────────────────

    @router.get("/api/relay/tls-profiles")
    async def list_tls_profiles():
        ctx.refresh_state_from_disk()
        state = _state()
        refs = _tls_ref_counts(state)
        return {
            "profiles": [
                redact_tls_profile(item, ref_count=refs.get(item.id, 0))
                for item in state.tls_profiles
            ]
        }

    @router.post("/api/relay/tls-profiles")
    async def create_tls_profile(payload: TlsProfileUpsertRequest):
        state = _state()
        now = utc_now_iso()
        cert_pem = ""
        key_pem = ""
        fingerprint = ""
        domain = payload.domain.strip()
        token = payload.cloudflare_api_token.strip()
        cert_path = payload.cert_path.strip()
        key_path = payload.key_path.strip()

        if payload.mode == "acme_cloudflare":
            if not domain:
                raise HTTPException(status_code=400, detail="Cloudflare ACME 模式必须填写域名")
            if not token:
                raise HTTPException(status_code=400, detail="Cloudflare ACME 模式必须填写 API Token")
        elif payload.mode == "custom_files":
            if not cert_path or not key_path:
                raise HTTPException(status_code=400, detail="自定义证书模式必须填写 cert_path 和 key_path")
        else:
            binary = await ctx.engine_manager.ensure_binary()
            try:
                cert_pem, key_pem, fingerprint = await asyncio.to_thread(
                    generate_tls_keypair, binary, domain or DEFAULT_SELF_SIGNED_SNI, 120
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"生成自签证书失败: {exc}") from exc

        profile = TlsProfile(
            name=payload.name.strip(),
            mode=payload.mode,
            domain=domain,
            cloudflare_api_token=token,
            acme_email=payload.acme_email.strip(),
            cert_pem=cert_pem,
            key_pem=key_pem,
            cert_path=cert_path,
            key_path=key_path,
            fingerprint_sha256=fingerprint,
            created_at=now,
            updated_at=now,
        )
        state.tls_profiles.append(profile)
        await ctx.save_async()
        return {"ok": True, "profile": redact_tls_profile(profile)}

    @router.put("/api/relay/tls-profiles/{profile_id}")
    async def update_tls_profile(profile_id: str, payload: TlsProfileUpsertRequest):
        state = _state()
        index = next((i for i, item in enumerate(state.tls_profiles) if item.id == profile_id), None)
        if index is None:
            raise HTTPException(status_code=404, detail="TLS profile not found")
        old = state.tls_profiles[index]
        now = utc_now_iso()
        domain = payload.domain.strip()
        token = payload.cloudflare_api_token.strip() or (old.cloudflare_api_token if payload.mode == "acme_cloudflare" else "")
        cert_pem = old.cert_pem
        key_pem = old.key_pem
        fingerprint = old.fingerprint_sha256 or compute_cert_sha256_from_pem(cert_pem)
        cert_path = payload.cert_path.strip()
        key_path = payload.key_path.strip()

        if payload.mode == "acme_cloudflare":
            if not domain:
                raise HTTPException(status_code=400, detail="Cloudflare ACME 模式必须填写域名")
            if not token:
                raise HTTPException(status_code=400, detail="Cloudflare ACME 模式必须填写 API Token")
        elif payload.mode == "custom_files":
            if not cert_path or not key_path:
                raise HTTPException(status_code=400, detail="自定义证书模式必须填写 cert_path 和 key_path")
        elif not cert_pem or not key_pem or old.mode != "self_signed":
            binary = await ctx.engine_manager.ensure_binary()
            try:
                cert_pem, key_pem, fingerprint = await asyncio.to_thread(
                    generate_tls_keypair, binary, domain or DEFAULT_SELF_SIGNED_SNI, 120
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"生成自签证书失败: {exc}") from exc

        updated = TlsProfile(
            id=old.id,
            name=payload.name.strip(),
            mode=payload.mode,
            domain=domain,
            cloudflare_api_token=token,
            acme_email=payload.acme_email.strip(),
            cert_pem=cert_pem,
            key_pem=key_pem,
            cert_path=cert_path,
            key_path=key_path,
            fingerprint_sha256=fingerprint,
            created_at=old.created_at,
            updated_at=now,
        )
        state.tls_profiles[index] = updated
        await ctx.save_async()
        refs = _tls_ref_counts(state)
        return {"ok": True, "profile": redact_tls_profile(updated, ref_count=refs.get(updated.id, 0))}

    @router.post("/api/relay/tls-profiles/{profile_id}/regenerate")
    async def regenerate_tls_profile(profile_id: str):
        state = _state()
        profile = next((item for item in state.tls_profiles if item.id == profile_id), None)
        if not profile:
            raise HTTPException(status_code=404, detail="TLS profile not found")
        if profile.mode != "self_signed":
            raise HTTPException(status_code=400, detail="仅自签证书支持重新签发")
        binary = await ctx.engine_manager.ensure_binary()
        try:
            cert_pem, key_pem, fingerprint = await asyncio.to_thread(
                generate_tls_keypair, binary, profile.domain or DEFAULT_SELF_SIGNED_SNI, 120
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"重新签发自签证书失败: {exc}") from exc
        profile.cert_pem = cert_pem
        profile.key_pem = key_pem
        profile.fingerprint_sha256 = fingerprint
        profile.updated_at = utc_now_iso()
        await ctx.save_async()
        refs = _tls_ref_counts(state)
        return {"ok": True, "profile": redact_tls_profile(profile, ref_count=refs.get(profile.id, 0))}

    @router.delete("/api/relay/tls-profiles/{profile_id}")
    async def delete_tls_profile(profile_id: str):
        state = _state()
        profile = next((item for item in state.tls_profiles if item.id == profile_id), None)
        if not profile:
            raise HTTPException(status_code=404, detail="TLS profile not found")
        refs = _tls_ref_counts(state)
        if refs.get(profile_id, 0) > 0:
            raise HTTPException(status_code=409, detail="该证书仍被中转入口引用，请先切换或删除对应入口")
        state.tls_profiles = [item for item in state.tls_profiles if item.id != profile_id]
        await ctx.save_async()
        return {"ok": True}

    # ── Relay Listeners ─────────────────────────────────────────────────────

    @router.get("/api/relay/suggest-port")
    async def suggest_relay_port(protocol: str = "vless", start_port: int | None = None, exclude: str = ""):
        valid_protocols = {"vless", "hysteria2", "tuic", "anytls", "trojan", "vmess", "shadowsocks"}
        if protocol not in valid_protocols:
            raise HTTPException(status_code=400, detail=f"Unsupported relay protocol: {protocol}")
        ctx.refresh_state_from_disk()
        state = _state()
        used: set[int] = (
            set(ctx.reserved_ports().keys())
            | set(ctx.mapped_ports())
            | {pool.listen_port for pool in state.pools}
            | {listener.listen_port for listener in state.relay_listeners}
        )
        for token in (exclude or "").split(","):
            token = token.strip()
            if token.isdigit():
                used.add(int(token))

        range_lo, range_hi = current_relay_port_range()

        def _find_free() -> int | None:
            probe = RelayListener(name="probe", protocol=protocol, listen_port=28443)  # type: ignore[arg-type]
            need_tcp = listener_uses_tcp(probe)
            need_udp = listener_uses_udp(probe)

            def _port_free(candidate: int, *, avoid_common: bool) -> bool:
                if candidate in used:
                    return False
                if avoid_common and candidate in _COMMON_WELL_KNOWN_PORTS:
                    return False
                if need_tcp and not ctx.can_bind_tcp(candidate):
                    return False
                if need_udp and not ctx.can_bind_udp(candidate):
                    return False
                return True

            if start_port is None:
                span = range_hi - range_lo + 1
                tried: set[int] = set()
                for _ in range(240):
                    candidate = range_lo + secrets.randbelow(span)
                    if candidate in tried:
                        continue
                    tried.add(candidate)
                    if _port_free(candidate, avoid_common=True):
                        return candidate
                offset = secrets.randbelow(span)
                for idx in range(span):
                    candidate = range_lo + ((offset + idx) % span)
                    if candidate in tried:
                        continue
                    if _port_free(candidate, avoid_common=True):
                        return candidate
                return None

            base = start_port if 1024 <= start_port <= 65535 else range_lo
            ranges = [range(base, min(base + 300, 65535) + 1)]
            if base < 18443:
                ranges.append(range(18443, 18744))
            for port_range in ranges:
                for candidate in port_range:
                    if _port_free(candidate, avoid_common=False):
                        return candidate
            return None

        port = await asyncio.to_thread(_find_free)
        if port is None:
            raise HTTPException(status_code=409, detail="未找到可用的空闲监听端口，请手动指定")
        return {
            "port": port,
            "protocol": protocol,
            "port_range": [range_lo, range_hi],
            "ufw_command": ufw_command_for_listener(protocol, port),
        }

    @router.get("/api/relay/listeners")
    async def list_relay_listeners():
        ctx.refresh_state_from_disk()
        state = _state()
        status_payload = ctx.engine_status_payload(None)
        return {
            "listeners": await asyncio.to_thread(
                build_relay_listeners,
                ctx,
                state,
                status_payload=status_payload,
            )
        }

    async def _build_or_update_listener(
        state: AppState,
        payload: RelayListenerUpsertRequest,
        *,
        existing: RelayListener | None = None,
    ) -> RelayListener:
        tls_mode = payload.tls_mode or default_tls_mode_for_protocol(payload.protocol)
        try:
            validate_listener_tls_mode(payload.protocol, tls_mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if payload.protocol == "shadowsocks" and payload.ss_method not in SUPPORTED_SS_METHODS:
            raise HTTPException(status_code=400, detail=f"Unsupported Shadowsocks method: {payload.ss_method}")

        if tls_mode == "tls":
            if not payload.tls_profile_id or not any(p.id == payload.tls_profile_id for p in state.tls_profiles):
                raise HTTPException(status_code=400, detail="TLS 模式必须选择已配置的 TLS 证书")
        tls_profile_id = payload.tls_profile_id if tls_mode == "tls" else ""

        await _validate_listener_port_available(
            state,
            payload.listen_port,
            payload.protocol,
            ignore_listener_id=existing.id if existing else None,
        )

        forced_single = payload.protocol == "shadowsocks" and not is_ss_2022_method(payload.ss_method)
        single_user = True if forced_single else bool(payload.single_user)
        if existing and single_user:
            route_count = sum(1 for r in state.relay_routes if r.listener_id == existing.id)
            if route_count > 1:
                raise HTTPException(
                    status_code=409,
                    detail="该入口下当前绑定了多条路由，无法切换为单用户模式或传统 SS 协议",
                )

        reality_private_key = existing.reality_private_key if existing else ""
        reality_public_key = existing.reality_public_key if existing else ""
        reality_short_ids = list(existing.reality_short_ids) if existing else []
        if payload.protocol == "vless" and tls_mode == "reality":
            if not reality_private_key or not reality_public_key:
                binary = await ctx.engine_manager.ensure_binary()
                try:
                    reality_private_key, reality_public_key = await asyncio.to_thread(
                        generate_reality_keypair, binary
                    )
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=f"生成 Reality 密钥对失败: {exc}") from exc
            if not reality_short_ids:
                reality_short_ids = [generate_short_id()]

        ss_server_password = existing.ss_server_password if existing else ""
        if payload.protocol == "shadowsocks" and is_ss_2022_method(payload.ss_method) and not single_user:
            expected_len = len(generate_ss2022_key(payload.ss_method))
            if not ss_server_password or len(ss_server_password) != expected_len:
                ss_server_password = generate_ss2022_key(payload.ss_method)

        now = utc_now_iso()
        return RelayListener(
            id=existing.id if existing else RelayListener(name=payload.name, protocol=payload.protocol, listen_port=payload.listen_port).id,
            name=payload.name.strip(),
            enabled=payload.enabled,
            protocol=payload.protocol,
            listen_host=payload.listen_host.strip(),
            listen_port=payload.listen_port,
            public_host=payload.public_host.strip(),
            public_port=payload.public_port,
            single_user=single_user,
            tls_mode=tls_mode,  # type: ignore[arg-type]
            tls_profile_id=tls_profile_id,
            reality_server_name=payload.reality_server_name.strip() or "www.microsoft.com",
            reality_handshake_port=payload.reality_handshake_port,
            reality_private_key=reality_private_key,
            reality_public_key=reality_public_key,
            reality_short_ids=reality_short_ids,
            flow=payload.flow.strip() if payload.protocol == "vless" else "",
            transport_type=payload.transport_type,
            ws_path=payload.ws_path.strip() or "/ws",
            ws_host=payload.ws_host.strip(),
            grpc_service_name=payload.grpc_service_name.strip() or "grpc",
            up_mbps=payload.up_mbps,
            down_mbps=payload.down_mbps,
            obfs_type=payload.obfs_type,
            obfs_password=payload.obfs_password,
            congestion_control=payload.congestion_control,
            zero_rtt_handshake=payload.zero_rtt_handshake,
            ss_method=payload.ss_method,
            ss_server_password=ss_server_password,
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )

    @router.post("/api/relay/listeners")
    async def create_relay_listener(payload: RelayListenerUpsertRequest):
        state = _state()
        listener = await _build_or_update_listener(state, payload)
        state.relay_listeners.append(listener)
        await ctx.save_async()
        tls_by_id = {item.id: item for item in state.tls_profiles}
        return {
            "ok": True,
            "listener": redact_relay_listener(listener, tls_profile=tls_by_id.get(listener.tls_profile_id)),
        }

    @router.put("/api/relay/listeners/{listener_id}")
    async def update_relay_listener(listener_id: str, payload: RelayListenerUpsertRequest):
        state = _state()
        index = next((i for i, item in enumerate(state.relay_listeners) if item.id == listener_id), None)
        if index is None:
            raise HTTPException(status_code=404, detail="Relay listener not found")
        listener = await _build_or_update_listener(state, payload, existing=state.relay_listeners[index])
        state.relay_listeners[index] = listener
        await ctx.save_async()
        tls_by_id = {item.id: item for item in state.tls_profiles}
        counts = _route_counts(state)
        return {
            "ok": True,
            "listener": redact_relay_listener(
                listener,
                route_count=counts.get(listener.id, 0),
                tls_profile=tls_by_id.get(listener.tls_profile_id),
            ),
        }

    @router.post("/api/relay/listeners/{listener_id}/keygen")
    async def keygen_relay_listener(listener_id: str):
        state = _state()
        listener = next((item for item in state.relay_listeners if item.id == listener_id), None)
        if not listener:
            raise HTTPException(status_code=404, detail="Relay listener not found")
        if listener.protocol == "vless" and listener.tls_mode == "reality":
            binary = await ctx.engine_manager.ensure_binary()
            try:
                priv, pub = await asyncio.to_thread(generate_reality_keypair, binary)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"重置 Reality 密钥对失败: {exc}") from exc
            listener.reality_private_key = priv
            listener.reality_public_key = pub
            listener.reality_short_ids = [generate_short_id()]
        elif listener.protocol == "shadowsocks" and is_ss_2022_method(listener.ss_method):
            listener.ss_server_password = generate_ss2022_key(listener.ss_method)
        else:
            raise HTTPException(status_code=400, detail="当前监听协议无需重新生成服务端密钥")
        listener.updated_at = utc_now_iso()
        await ctx.save_async()
        tls_by_id = {item.id: item for item in state.tls_profiles}
        counts = _route_counts(state)
        return {
            "ok": True,
            "listener": redact_relay_listener(
                listener,
                route_count=counts.get(listener.id, 0),
                tls_profile=tls_by_id.get(listener.tls_profile_id),
            ),
        }

    async def _release_deleted_ports(
        released_tcp: list[int],
        released_udp: list[int],
    ) -> bool:
        was_running = ctx.engine_manager.status().running or bool(ctx.pool_router.payload().get("running"))
        if not was_running or ctx.node_test_running():
            return False
        if not released_tcp and not released_udp:
            return False
        if ctx.runtime_ports():
            try:
                await ctx.restart_runtime()
            except (ConfigError, EngineError, PoolRouterError):
                return False
        else:
            await asyncio.gather(ctx.pool_router.stop(), ctx.engine_manager.stop())
            ctx.clear_runtime_port_caches(expected_ports=[])
        active_ports = set(ctx.runtime_ports())
        await ctx.wait_for_ports_released(
            [p for p in released_tcp if p not in active_ports],
            udp_ports=[p for p in released_udp if p not in active_ports],
        )
        return True

    @router.delete("/api/relay/listeners/{listener_id}")
    async def delete_relay_listener(listener_id: str, cascade: bool = False):
        state = _state()
        listener = next((item for item in state.relay_listeners if item.id == listener_id), None)
        if not listener:
            raise HTTPException(status_code=404, detail="Relay listener not found")
        bound = [item for item in state.relay_routes if item.listener_id == listener_id]
        if bound and not cascade:
            raise HTTPException(
                status_code=409,
                detail=f"该入口下仍有 {len(bound)} 条对外节点路由，请先删除或使用 cascade=true 级联清理",
            )
        had_active_route = listener.enabled and any(r.enabled for r in bound)
        rel_tcp = [listener.listen_port] if (had_active_route and listener_uses_tcp(listener)) else []
        rel_udp = [listener.listen_port] if (had_active_route and listener_uses_udp(listener)) else []
        state.relay_routes = [item for item in state.relay_routes if item.listener_id != listener_id]
        state.relay_listeners = [item for item in state.relay_listeners if item.id != listener_id]
        await ctx.save_async()
        reloaded = await _release_deleted_ports(rel_tcp, rel_udp)
        return {"ok": True, "removed_routes": len(bound), "engine_reloaded": reloaded}

    # ── Relay Routes ────────────────────────────────────────────────────────

    def _validate_and_build_route(
        state: AppState,
        payload: RelayRouteUpsertRequest,
        *,
        existing: RelayRoute | None = None,
    ) -> RelayRoute:
        listener = next((item for item in state.relay_listeners if item.id == payload.listener_id), None)
        if not listener:
            raise HTTPException(status_code=404, detail="关联的中转入口不存在")

        other_routes = [
            item
            for item in state.relay_routes
            if item.listener_id == listener.id and (existing is None or item.id != existing.id)
        ]
        if effective_single_user(listener) and other_routes:
            raise HTTPException(
                status_code=409,
                detail="该入口为单用户模式或传统 Shadowsocks 协议，最多仅支持绑定 1 条节点路由；如需单端口复用多出口，请新建 VLESS/Hy2/TUIC/AnyTLS/SS-2022 入口",
            )

        node_by_tag = {item.tag: item for item in state.nodes}
        pool_by_id = {item.id: item for item in state.pools}
        target_node_tag = payload.target_node_tag.strip()
        target_pool_id = payload.target_pool_id.strip()
        selector_tags = [tag for tag in payload.selector_node_tags if tag]
        selector_include_direct = bool(payload.selector_include_direct)
        selector_default_tag = payload.selector_default_tag.strip()

        if payload.target_type == "direct":
            target_node_tag = ""
            target_pool_id = ""
            selector_tags = []
            selector_include_direct = False
            selector_default_tag = ""
        elif payload.target_type == "node":
            if target_node_tag not in node_by_tag:
                raise HTTPException(status_code=400, detail="请选择有效的出口节点")
            target_pool_id = ""
            selector_tags = []
            selector_include_direct = False
            selector_default_tag = ""
        elif payload.target_type == "pool":
            if not ctx.pool_router.available():
                raise HTTPException(status_code=409, detail="Pool Router 未就绪，无法将中转节点绑定到节点池")
            pool = pool_by_id.get(target_pool_id)
            if not pool:
                raise HTTPException(status_code=400, detail="请选择有效的节点池")
            if not pool.enabled:
                raise HTTPException(status_code=409, detail=f"节点池「{pool.name}」未启用，请先启用节点池")
            target_node_tag = ""
            selector_tags = []
            selector_include_direct = False
            selector_default_tag = ""
        elif payload.target_type == "selector":
            deduped_tags: list[str] = []
            for tag in selector_tags:
                if tag not in node_by_tag:
                    raise HTTPException(status_code=400, detail=f"热切换候选节点不存在: {tag}")
                if tag not in deduped_tags:
                    deduped_tags.append(tag)
            selector_tags = deduped_tags
            candidates = (["direct"] if selector_include_direct else []) + selector_tags
            if not candidates:
                raise HTTPException(status_code=400, detail="热切换组至少需要包含 1 个候选出口")
            if selector_default_tag not in candidates:
                selector_default_tag = candidates[0]
            target_node_tag = ""
            target_pool_id = ""

        route_id = existing.id if existing else RelayRoute(name=payload.name, listener_id=listener.id).id
        auth_user = (existing.auth_user if existing and existing.auth_user else f"u_{route_id}")
        route_uuid = (payload.uuid or "").strip() or (existing.uuid if existing else "") or str(uuid.uuid4())
        route_password = (payload.password or "").strip() or (existing.password if existing else "")
        if listener.protocol == "shadowsocks" and is_ss_2022_method(listener.ss_method) and not effective_single_user(listener):
            expected_len = len(generate_ss2022_key(listener.ss_method))
            if not route_password or len(route_password) != expected_len:
                route_password = generate_ss2022_key(listener.ss_method)
        elif not route_password:
            route_password = secrets.token_urlsafe(12)

        now = utc_now_iso()
        return RelayRoute(
            id=route_id,
            name=payload.name.strip(),
            enabled=payload.enabled,
            listener_id=listener.id,
            auth_user=auth_user,
            uuid=route_uuid,
            password=route_password,
            target_type=payload.target_type,
            target_node_tag=target_node_tag,
            target_pool_id=target_pool_id,
            selector_node_tags=selector_tags,
            selector_include_direct=selector_include_direct,
            selector_default_tag=selector_default_tag,
            remark=payload.remark.strip(),
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )

    @router.get("/api/relay/routes")
    async def list_relay_routes(request: Request):
        ctx.refresh_state_from_disk()
        return {"routes": build_relay_routes(ctx, _state(), request)}

    @router.post("/api/relay/routes")
    async def create_relay_route(payload: RelayRouteUpsertRequest, request: Request):
        state = _state()
        route = _validate_and_build_route(state, payload)
        state.relay_routes.append(route)
        await ctx.save_async()
        return {"ok": True, "route": _enrich_route(route, state, request)}

    @router.put("/api/relay/routes/{route_id}")
    async def update_relay_route(route_id: str, payload: RelayRouteUpsertRequest, request: Request):
        state = _state()
        index = next((i for i, item in enumerate(state.relay_routes) if item.id == route_id), None)
        if index is None:
            raise HTTPException(status_code=404, detail="Relay route not found")
        route = _validate_and_build_route(state, payload, existing=state.relay_routes[index])
        state.relay_routes[index] = route
        await ctx.save_async()
        return {"ok": True, "route": _enrich_route(route, state, request)}

    @router.delete("/api/relay/routes/{route_id}")
    async def delete_relay_route(route_id: str, cleanup_empty_listener: bool = False):
        state = _state()
        route = next((item for item in state.relay_routes if item.id == route_id), None)
        if not route:
            raise HTTPException(status_code=404, detail="Relay route not found")
        listener = next((item for item in state.relay_listeners if item.id == route.listener_id), None)
        state.relay_routes = [item for item in state.relay_routes if item.id != route_id]
        still_used = any(r.listener_id == route.listener_id for r in state.relay_routes)
        still_active = any(r.enabled and r.listener_id == route.listener_id for r in state.relay_routes)
        removed_listener = False
        if cleanup_empty_listener and listener and not still_used:
            state.relay_listeners = [item for item in state.relay_listeners if item.id != listener.id]
            removed_listener = True
        await ctx.save_async()
        rel_tcp = [listener.listen_port] if (listener and listener.enabled and route.enabled and not still_active and listener_uses_tcp(listener)) else []
        rel_udp = [listener.listen_port] if (listener and listener.enabled and route.enabled and not still_active and listener_uses_udp(listener)) else []
        reloaded = await _release_deleted_ports(rel_tcp, rel_udp)
        return {"ok": True, "removed_listener": removed_listener, "engine_reloaded": reloaded}

    @router.post("/api/relay/routes/{route_id}/switch-exit")
    async def switch_relay_route_exit(route_id: str, payload: RelaySwitchExitRequest, request: Request):
        state = _state()
        route = next((item for item in state.relay_routes if item.id == route_id), None)
        if not route:
            raise HTTPException(status_code=404, detail="Relay route not found")
        if route.target_type != "selector":
            raise HTTPException(status_code=400, detail="仅 selector 热切换组类型节点支持热切换出口")
        candidates = (["direct"] if route.selector_include_direct else []) + list(route.selector_node_tags)
        if payload.target_tag not in candidates:
            raise HTTPException(status_code=400, detail=f"无效的候选出口标签: {payload.target_tag}")

        switched_live = False
        if ctx.engine_manager.status().running and route.enabled:
            clash_addr = current_clash_api_addr()
            url = f"http://{clash_addr}/proxies/relay-sel-{route.id}"
            try:
                async with httpx.AsyncClient(timeout=5, proxy=None) as client:
                    resp = await client.put(url, json={"name": payload.target_tag})
                if resp.status_code == 404:
                    raise HTTPException(
                        status_code=409,
                        detail="运行中的引擎尚未包含该热切换组，请先点击「应用并重载引擎」",
                    )
                if resp.status_code >= 400:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Clash API 热切换失败 ({resp.status_code}): {resp.text}",
                    )
                switched_live = True
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"无法连接 Clash API ({clash_addr}): {exc}") from exc

        route.selector_default_tag = payload.target_tag
        route.updated_at = utc_now_iso()
        await ctx.save_async()
        return {
            "ok": True,
            "switched_live": switched_live,
            "route": _enrich_route(route, state, request),
        }

    def _build_relay_probe_node(
        route: RelayRoute,
        listener: RelayListener,
        tls_by_id: dict[str, TlsProfile],
    ) -> ProxyNode:
        tls_profile = tls_by_id.get(listener.tls_profile_id)
        local_host = (
            listener.listen_host.strip()
            if listener.listen_host.strip() not in {"", "0.0.0.0", "::", "*"}
            else "127.0.0.1"
        )
        client_outbound = build_relay_singbox_outbound(
            route,
            listener,
            tls_profile=tls_profile,
            connect_host=local_host,
        )
        client_outbound["tag"] = f"relay-verify-{route.id}"
        client_outbound["server"] = local_host
        client_outbound["server_port"] = listener.listen_port
        if isinstance(client_outbound.get("tls"), dict) and listener.tls_mode == "tls":
            # Verify against local bound port safely regardless of external DNS / self-signed cert.
            client_outbound["tls"]["insecure"] = True
        return ProxyNode(
            tag=client_outbound["tag"],
            name=route.name,
            type=str(client_outbound["type"]),
            server=local_host,
            server_port=listener.listen_port,
            outbound=client_outbound,
        )

    @router.post("/api/relay/routes/check-batch")
    async def check_relay_routes_batch(payload: RelayBatchCheckRequest | None = None):
        state = _state()
        if not ctx.engine_manager.status().running:
            raise HTTPException(status_code=409, detail="请先应用并启动中转引擎，再执行端到端出口验真")
        if ctx.node_test_running():
            raise HTTPException(status_code=409, detail="测速任务正在运行中，请稍后再执行端到端验真")

        listener_by_id = {item.id: item for item in state.relay_listeners}
        tls_by_id = {item.id: item for item in state.tls_profiles}
        requested = set(payload.route_ids) if (payload and payload.route_ids) else None

        probe_pairs: list[tuple[RelayRoute, ProxyNode]] = []
        for route in state.relay_routes:
            if requested is not None:
                if route.id not in requested:
                    continue
            elif not route.enabled:
                continue
            listener = listener_by_id.get(route.listener_id)
            if not listener or not listener.enabled:
                continue
            probe_pairs.append((route, _build_relay_probe_node(route, listener, tls_by_id)))

        if not probe_pairs:
            return {"ok": True, "total": 0, "passed": 0, "failed": 0, "results": {}}

        probe_nodes = [node for _, node in probe_pairs]
        async with ctx.test_job_lock:
            raw_results = await test_nodes_with_temporary_engine(
                probe_nodes,
                include_exit_ip=True,
                concurrency=min(12, max(1, len(probe_nodes))),
            )

        unique_ips = sorted({res.exit_ip for res in raw_results.values() if res and res.exit_ip})
        geoip_by_ip: dict[str, dict | None] = {}
        if unique_ips:
            enriched = await asyncio.gather(
                *(ctx.enrich_geoip_now(ip) for ip in unique_ips),
                return_exceptions=True,
            )
            for ip, val in zip(unique_ips, enriched):
                geoip_by_ip[ip] = val if isinstance(val, dict) else None

        out: dict[str, dict[str, Any]] = {}
        passed = 0
        failed = 0
        for route, probe_node in probe_pairs:
            res = raw_results.get(probe_node.tag)
            if not res:
                out[route.id] = {"ok": False, "alive": False, "error": "未获得端到端测试结果"}
                failed += 1
                continue
            alive = bool(res.alive)
            if alive:
                passed += 1
            else:
                failed += 1
            out[route.id] = {
                "ok": alive,
                "alive": alive,
                "delay": res.delay,
                "exit_ip": res.exit_ip,
                "geoip": geoip_by_ip.get(res.exit_ip) if res.exit_ip else None,
                "error": res.error,
            }
        return {
            "ok": True,
            "total": len(probe_pairs),
            "passed": passed,
            "failed": failed,
            "results": out,
        }

    @router.post("/api/relay/routes/{route_id}/check-exit")
    async def check_relay_route_exit(route_id: str):
        state = _state()
        route = next((item for item in state.relay_routes if item.id == route_id), None)
        if not route:
            raise HTTPException(status_code=404, detail="Relay route not found")
        listener = next((item for item in state.relay_listeners if item.id == route.listener_id), None)
        if not listener:
            raise HTTPException(status_code=404, detail="Relay listener not found")
        if not ctx.engine_manager.status().running:
            raise HTTPException(status_code=409, detail="请先应用并启动中转引擎，再执行端到端出口验真")
        if ctx.node_test_running():
            raise HTTPException(status_code=409, detail="测速任务正在运行中，请稍后再执行端到端验真")

        tls_by_id = {item.id: item for item in state.tls_profiles}
        probe_node = _build_relay_probe_node(route, listener, tls_by_id)
        async with ctx.test_job_lock:
            results = await test_nodes_with_temporary_engine(
                [probe_node],
                include_exit_ip=True,
            )
        result = results.get(probe_node.tag)
        if not result:
            return {"ok": False, "alive": False, "error": "未获得端到端测试结果"}
        geoip = await ctx.enrich_geoip_now(result.exit_ip) if result.exit_ip else None
        return {
            "ok": bool(result.alive),
            "alive": bool(result.alive),
            "delay": result.delay,
            "exit_ip": result.exit_ip,
            "geoip": geoip,
            "error": result.error,
        }

    def _subscription_base_url(request: Request, token: str) -> str:
        forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        scheme = forwarded_proto if forwarded_proto in {"http", "https"} else (request.url.scheme or "http")
        forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
        host = forwarded_host or request.headers.get("host") or f"{ctx.proxy_connect_host(request)}:9000"
        return f"{scheme}://{host}/api/relay/subscribe/{token}"

    def _parse_route_ids_param(routes: str | None) -> list[str] | None:
        if not routes or not routes.strip():
            return None
        parsed = [item.strip() for item in routes.split(",") if item.strip()]
        return parsed or None

    @router.get("/api/relay/routes/{route_id}/export")
    async def export_relay_route(route_id: str, request: Request, rule_mode: str = "cn_direct"):
        ctx.refresh_state_from_disk()
        state = _state()
        route = next((item for item in state.relay_routes if item.id == route_id), None)
        if not route:
            raise HTTPException(status_code=404, detail="Relay route not found")
        listener = next((item for item in state.relay_listeners if item.id == route.listener_id), None)
        if not listener:
            raise HTTPException(status_code=404, detail="Relay listener not found")
        tls_profile = next((item for item in state.tls_profiles if item.id == listener.tls_profile_id), None)
        token = await _ensure_subscription_token(state)
        connect_host = ctx.proxy_connect_host(request)
        base = _subscription_base_url(request, token)
        profile_title = (route.name or route.auth_user or route.id).strip() or route.id
        raw_rule = (rule_mode or "").strip().lower()
        if raw_rule in {"strict_global", "global_mode", "flclash_global", "global_strict"}:
            normalized_rule = "strict_global"
        elif raw_rule in {"global", "global_proxy", "proxy_all"}:
            normalized_rule = "global_proxy"
        else:
            normalized_rule = "cn_direct"
        clash_sub_url = f"{base}?format=clash&routes={quote(route.id, safe='')}&rule_mode={normalized_rule}"
        singbox_sub_url = f"{base}?format=singbox&routes={quote(route.id, safe='')}"
        clash_install_uri = f"clash://install-config?url={quote(clash_sub_url, safe='')}&name={quote(profile_title, safe='')}"
        clash_profile, _ = render_relay_subscription(
            [route],
            [listener],
            state.tls_profiles,
            connect_host=connect_host,
            fmt="clash",
            clash_rule_mode=normalized_rule,
            profile_name=profile_title,
            include_disabled=True,
        )
        singbox_config, _ = render_relay_subscription(
            [route],
            [listener],
            state.tls_profiles,
            connect_host=connect_host,
            fmt="singbox",
            profile_name=profile_title,
            include_disabled=True,
        )
        public_host = resolve_listener_public_host(listener, tls_profile, connect_host)
        is_loopback = public_host in {"127.0.0.1", "localhost", "::1"} or "127.0.0.1" in base or "localhost" in base
        return {
            "uri": build_relay_share_uri(route, listener, tls_profile=tls_profile, connect_host=connect_host),
            "clash_proxy": build_relay_clash_proxy(route, listener, tls_profile=tls_profile, connect_host=connect_host),
            "clash_profile": clash_profile,
            "clash_subscribe_url": clash_sub_url,
            "clash_install_uri": clash_install_uri,
            "singbox_outbound": build_relay_singbox_outbound(route, listener, tls_profile=tls_profile, connect_host=connect_host),
            "singbox_config": singbox_config,
            "singbox_subscribe_url": singbox_sub_url,
            "host": public_host,
            "port": resolve_listener_public_port(listener),
            "route_name": profile_title,
            "rule_mode": normalized_rule,
            "is_loopback_host": is_loopback,
        }

    # ── Apply & Subscription ────────────────────────────────────────────────

    @router.post("/api/relay/apply")
    async def apply_relay_config(request: Request):
        state = _state()
        if not ctx.runtime_ports():
            previous_listeners = [item for item in state.relay_listeners if item.enabled]
            tcp_rel = [item.listen_port for item in previous_listeners if listener_uses_tcp(item)]
            udp_rel = [item.listen_port for item in previous_listeners if listener_uses_udp(item)]
            await asyncio.gather(ctx.pool_router.stop(), ctx.engine_manager.stop())
            ctx.clear_runtime_port_caches(expected_ports=[])
            await ctx.wait_for_ports_released(tcp_rel, udp_ports=udp_rel)
            return {"ok": True, "engine_stopped": True, "engine": ctx.engine_status_payload(request)}
        if ctx.node_test_running():
            raise HTTPException(status_code=409, detail="A node test is running. Wait for it to finish before applying relay config.")
        try:
            config_written, router_written = await ctx.restart_runtime()
            return {
                "ok": True,
                "engine": ctx.engine_status_payload(request),
                "config_written": config_written,
                "router_config_written": router_written,
            }
        except (ConfigError, EngineError, PoolRouterError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/relay/subscription-info")
    async def get_relay_subscription_info(request: Request):
        ctx.refresh_state_from_disk()
        state = _state()
        token = await _ensure_subscription_token(state)
        base = _subscription_base_url(request, token)
        return {
            "token": token,
            "base_url": base,
            "urls": {
                "base64": f"{base}?format=base64",
                "clash": f"{base}?format=clash",
                "singbox": f"{base}?format=singbox",
            },
        }

    @router.post("/api/relay/subscription-token/rotate")
    async def rotate_relay_subscription_token(request: Request):
        state = _state()
        state.relay_subscription_token = secrets.token_urlsafe(24)
        await ctx.save_async()
        return await get_relay_subscription_info(request)

    @router.get("/api/relay/subscribe/{token}")
    async def pull_relay_subscription(
        token: str,
        request: Request,
        format: str | None = None,
        routes: str | None = None,
        rule_mode: str = "cn_direct",
        name: str | None = None,
    ):
        ctx.refresh_state_from_disk()
        state = _state()
        expected = state.relay_subscription_token or ""
        if not expected or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(status_code=403, detail="Invalid subscription token")
        chosen_fmt = (format or "").strip().lower()
        if not chosen_fmt:
            ua = (request.headers.get("user-agent") or "").lower()
            if "clash" in ua or "mihomo" in ua:
                chosen_fmt = "clash"
            elif "sing-box" in ua or "sfa" in ua or "sfi" in ua or "sfm" in ua:
                chosen_fmt = "singbox"
            else:
                chosen_fmt = "base64"
        try:
            body, media_type = render_relay_subscription(
                state.relay_routes,
                state.relay_listeners,
                state.tls_profiles,
                connect_host=ctx.proxy_connect_host(request),
                fmt=chosen_fmt,
                route_ids=_parse_route_ids_param(routes),
                clash_rule_mode=rule_mode,
                profile_name=name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        headers = {"Profile-Update-Interval": "24"}
        if chosen_fmt == "base64":
            return PlainTextResponse(content=body, media_type=media_type, headers=headers)
        ext = "yaml" if chosen_fmt == "clash" else "json"
        headers["Content-Disposition"] = f'inline; filename="proxy-pool.{ext}"'
        return Response(content=body, media_type=media_type, headers=headers)

    return router
