from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from .models import (
    PortMapping,
    ProxyNode,
    ProxyPool,
    RelayListener,
    RelayRoute,
    TlsProfile,
)
from .relay import effective_single_user, is_ss_2022_method
from .settings import (
    RELAY_ACME_DIR,
    SING_BOX_LOG_PATH,
    current_clash_api_addr,
    current_domain_resolve_strategy,
    current_pool_router_control_addr,
    current_proxy_listen_host,
)


class ConfigError(ValueError):
    pass


def _validate_port(port: int) -> None:
    if port < 1024 or port > 65535:
        raise ConfigError(f"Invalid port {port}; expected 1024-65535")


def _parse_version_tuple(version: str | None) -> tuple[int, ...]:
    parts = [int(item) for item in re.findall(r"\d+", version or "")]
    return tuple(parts) if parts else (1, 14)


def _supports_certificate_providers(sing_box_version: str | None) -> bool:
    return _parse_version_tuple(sing_box_version)[:2] >= (1, 14)


def _runtime_inbound_plan(
    mappings: dict[str, PortMapping],
    pools: list[ProxyPool],
    *,
    router_mode: bool,
    extra_reserved_ports: set[int] | None = None,
) -> list[dict]:
    """Return deterministic sing-box inbound records used by both runtimes."""
    public_ports: set[int] = set(extra_reserved_ports or ())
    for port in sorted(public_ports):
        _validate_port(port)
    plan: list[dict] = []
    for port_text, mapping in sorted(mappings.items(), key=lambda item: int(item[0])):
        try:
            port = int(port_text)
        except ValueError as exc:
            raise ConfigError(f"Invalid port {port_text}") from exc
        _validate_port(port)
        if port in public_ports:
            raise ConfigError(f"Duplicate public port: {port}")
        public_ports.add(port)
        plan.append({"kind": "port", "id": str(port), "public_port": port, "node_tag": mapping.node_tag})
    for pool in sorted(pools, key=lambda item: item.id):
        _validate_port(pool.listen_port)
        if pool.listen_port in public_ports:
            raise ConfigError(f"Pool {pool.name} uses an already assigned port: {pool.listen_port}")
        public_ports.add(pool.listen_port)
        # A disabled pool owns its public port in persistent state but must not
        # create internal sing-box listeners or outbound routes at runtime.
        if not pool.enabled:
            continue
        if pool.enabled and not any(member.enabled and not member.draining for member in pool.members):
            raise ConfigError(f"Pool {pool.name} has no active members")
        for member in sorted(pool.members, key=lambda item: item.node_tag):
            if not member.enabled:
                continue
            plan.append(
                {
                    "kind": "pool_member",
                    "id": pool.id,
                    "public_port": pool.listen_port,
                    "node_tag": member.node_tag,
                    "member": member,
                }
            )
    if pools and not router_mode:
        raise ConfigError("Node pools require the pool-router binary")
    if not router_mode:
        for item in plan:
            item["listen_port"] = item["public_port"]
        return plan

    used = set(public_ports)
    next_internal = 18000
    for item in plan:
        while next_internal in used:
            next_internal += 1
        if next_internal > 65535:
            raise ConfigError("No internal port available for pool router")
        item["listen_port"] = next_internal
        used.add(next_internal)
        next_internal += 1
    return plan


def _build_relay_tls(
    listener: RelayListener,
    tls_by_id: dict[str, TlsProfile],
    *,
    use_cert_providers: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if listener.tls_mode == "none":
        return None, None
    if listener.tls_mode == "reality":
        if not listener.reality_private_key:
            raise ConfigError(f"Relay listener {listener.name} is missing Reality private key")
        server_name = (listener.reality_server_name or "www.microsoft.com").strip()
        return (
            {
                "enabled": True,
                "server_name": server_name,
                "reality": {
                    "enabled": True,
                    "handshake": {
                        "server": server_name,
                        "server_port": int(listener.reality_handshake_port or 443),
                    },
                    "private_key": listener.reality_private_key,
                    "short_id": list(listener.reality_short_ids or ["1a2b3c4d"]),
                    "max_time_difference": "2m",
                },
            },
            None,
        )
    profile = tls_by_id.get(listener.tls_profile_id)
    if not profile:
        raise ConfigError(f"Relay listener {listener.name} references missing TLS profile")
    if profile.mode == "self_signed":
        if not profile.cert_pem or not profile.key_pem:
            raise ConfigError(f"TLS profile {profile.name} is missing certificate or private key PEM")
        return {"enabled": True, "certificate": [profile.cert_pem], "key": [profile.key_pem]}, None
    if profile.mode == "custom_files":
        if not profile.cert_path or not profile.key_path:
            raise ConfigError(f"TLS profile {profile.name} is missing cert_path or key_path")
        return {"enabled": True, "certificate_path": profile.cert_path, "key_path": profile.key_path}, None
    if profile.mode == "acme_cloudflare":
        domain = (profile.domain or "").strip()
        if not domain or not (profile.cloudflare_api_token or "").strip():
            raise ConfigError(f"ACME profile {profile.name} requires domain and Cloudflare API token")
        acme_spec: dict[str, Any] = {
            "domain": [domain],
            "data_directory": str(RELAY_ACME_DIR / profile.id),
            "provider": "letsencrypt",
            "disable_http_challenge": True,
            "disable_tls_alpn_challenge": True,
            "dns01_challenge": {
                "provider": "cloudflare",
                "api_token": profile.cloudflare_api_token,
            },
        }
        if (profile.acme_email or "").strip():
            acme_spec["email"] = profile.acme_email.strip()
        if use_cert_providers:
            tag = f"cert-{profile.id}"
            return {"enabled": True, "certificate_provider": tag}, {"type": "acme", "tag": tag, **acme_spec}
        return {"enabled": True, "acme": acme_spec}, None
    raise ConfigError(f"Unsupported TLS profile mode: {profile.mode}")


def _build_relay_transport(listener: RelayListener) -> dict[str, Any] | None:
    ttype = (listener.transport_type or "tcp").strip().lower()
    if ttype == "ws":
        transport: dict[str, Any] = {"type": "ws", "path": listener.ws_path or "/ws"}
        if (listener.ws_host or "").strip():
            transport["headers"] = {"Host": listener.ws_host.strip()}
        return transport
    if ttype == "grpc":
        return {"type": "grpc", "service_name": (listener.grpc_service_name or "grpc").strip() or "grpc"}
    return None


_ANYTLS_DEFAULT_PADDING_SCHEME = [
    "stop=8",
    "0=30-30",
    "1=100-400",
    "2=400-500,c,500-1000,c,500-1000,c,500-1000,c,500-1000",
    "3=9-9,500-1000",
    "4=500-1000",
    "5=500-1000",
    "6=500-1000",
    "7=500-1000",
]


def _tls_with_alpn(tls_block: dict[str, Any] | None, alpn: list[str], *, enforce_tls13: bool = True) -> dict[str, Any]:
    tls = dict(tls_block) if tls_block else {"enabled": True}
    if enforce_tls13 and not tls.get("reality"):
        tls.setdefault("min_version", "1.3")
    if alpn and not tls.get("alpn"):
        tls["alpn"] = list(alpn)
    return tls


def _build_relay_inbound(
    listener: RelayListener,
    active_routes: list[RelayRoute],
    tls_block: dict[str, Any] | None,
    default_listen_host: str,
) -> dict[str, Any]:
    listen_host = (listener.listen_host or "").strip() or default_listen_host
    proto = listener.protocol
    inbound: dict[str, Any] = {
        "type": proto,
        "tag": f"relay-in-{listener.id}",
        "listen": listen_host,
        "listen_port": listener.listen_port,
    }
    single_user = effective_single_user(listener)
    if single_user and len(active_routes) > 1:
        raise ConfigError(f"Relay listener {listener.name} only supports one route")

    if proto == "vless":
        inbound["users"] = [
            {
                "name": route.auth_user,
                "uuid": route.uuid,
                **(
                    {"flow": listener.flow}
                    if listener.flow and listener.transport_type == "tcp"
                    else {}
                ),
            }
            for route in active_routes
        ]
        if tls_block:
            tls_copy = dict(tls_block)
            if not tls_copy.get("reality"):
                tls_copy.setdefault("min_version", "1.3")
            inbound["tls"] = tls_copy
        transport = _build_relay_transport(listener)
        if transport:
            inbound["transport"] = transport
        return inbound

    if proto == "hysteria2":
        inbound["users"] = [{"name": route.auth_user, "password": route.password} for route in active_routes]
        if listener.up_mbps > 0:
            inbound["up_mbps"] = int(listener.up_mbps)
        if listener.down_mbps > 0:
            inbound["down_mbps"] = int(listener.down_mbps)
        inbound["ignore_client_bandwidth"] = False
        if listener.obfs_type == "salamander" and listener.obfs_password:
            inbound["obfs"] = {"type": "salamander", "password": listener.obfs_password}
        inbound["tls"] = _tls_with_alpn(tls_block, ["h3"])
        return inbound

    if proto == "tuic":
        inbound["users"] = [
            {"name": route.auth_user, "uuid": route.uuid, "password": route.password}
            for route in active_routes
        ]
        inbound["congestion_control"] = listener.congestion_control or "bbr"
        inbound["auth_timeout"] = "5s"
        inbound["heartbeat"] = "10s"
        if listener.zero_rtt_handshake:
            inbound["zero_rtt_handshake"] = True
        inbound["tls"] = _tls_with_alpn(tls_block, ["h3"])
        return inbound

    if proto == "anytls":
        inbound["users"] = [{"name": route.auth_user, "password": route.password} for route in active_routes]
        inbound["padding_scheme"] = list(_ANYTLS_DEFAULT_PADDING_SCHEME)
        inbound["tls"] = _tls_with_alpn(tls_block, ["h2", "http/1.1"])
        return inbound

    if proto == "shadowsocks":
        inbound["method"] = listener.ss_method
        if is_ss_2022_method(listener.ss_method) and not single_user:
            inbound["password"] = listener.ss_server_password
            inbound["users"] = [{"name": route.auth_user, "password": route.password} for route in active_routes]
        else:
            inbound["password"] = active_routes[0].password
        return inbound

    if proto == "vmess":
        inbound["users"] = [{"name": route.auth_user, "uuid": route.uuid} for route in active_routes]
        transport = _build_relay_transport(listener)
        if transport:
            inbound["transport"] = transport
        if tls_block:
            tls_copy = dict(tls_block)
            if not tls_copy.get("reality"):
                tls_copy.setdefault("min_version", "1.3")
            inbound["tls"] = tls_copy
        return inbound

    if proto == "trojan":
        inbound["users"] = [{"name": route.auth_user, "password": route.password} for route in active_routes]
        inbound["tls"] = _tls_with_alpn(tls_block, [])
        transport = _build_relay_transport(listener)
        if transport:
            inbound["transport"] = transport
        return inbound

    raise ConfigError(f"Unsupported relay protocol: {proto}")


def generate_config(
    nodes: Iterable[ProxyNode],
    mappings: dict[str, PortMapping],
    *,
    pools: list[ProxyPool] | None = None,
    tls_profiles: list[TlsProfile] | None = None,
    relay_listeners: list[RelayListener] | None = None,
    relay_routes: list[RelayRoute] | None = None,
    sing_box_version: str | None = None,
    router_mode: bool = False,
    include_clash_api: bool = True,
    log_path: Path | None = None,
    listen_host: str | None = None,
) -> dict:
    node_by_tag = {node.tag: node for node in nodes}
    inbounds: list[dict] = []
    outbounds: list[dict] = []
    rules: list[dict] = []
    used_tags: set[str] = set()
    cert_providers: dict[str, dict[str, Any]] = {}
    proxy_listen_host = listen_host or current_proxy_listen_host()
    domain_resolve_strategy = current_domain_resolve_strategy()
    effective_dns_strategy = domain_resolve_strategy or "ipv4_only"
    pools_list = pools or []
    listeners_list = relay_listeners or []
    routes_list = relay_routes or []

    if effective_dns_strategy == "ipv4_only":
        # Fail-fast on literal IPv6 destinations (e.g. Meta/WhatsApp hardcoded v6)
        # so clients fall back to IPv4 immediately instead of stalling 10s+ on flaky VPS IPv6.
        rules.append({"ip_cidr": ["::/0"], "action": "reject"})

    def _add_node_outbound(tag: str) -> ProxyNode:
        node = node_by_tag.get(tag)
        if not node:
            raise ConfigError(f"Node tag not found: {tag}")
        if node.tag not in used_tags:
            outbound = dict(node.outbound)
            outbound["tag"] = node.tag
            ob_type = outbound.get("type")
            if ob_type in {"anytls", "tuic", "hysteria2"}:
                outbound.pop("tcp_fast_open", None)
            else:
                outbound["tcp_fast_open"] = True
            outbound.setdefault("connect_timeout", "8s")
            if ob_type not in {"tuic", "hysteria2"}:
                outbound.setdefault("tcp_keep_alive", "30s")
                outbound.setdefault("tcp_keep_alive_interval", "10s")
            if ob_type == "anytls":
                if isinstance(outbound.get("tls"), dict):
                    tls_copy = dict(outbound["tls"])
                    tls_copy.setdefault("alpn", ["h2", "http/1.1"])
                    outbound["tls"] = tls_copy
                if include_clash_api:
                    outbound.setdefault("idle_session_check_interval", "30s")
                    outbound.setdefault("idle_session_timeout", "60s")
                    outbound.setdefault("min_idle_session", 3)
            elif ob_type == "tuic":
                outbound.setdefault("congestion_control", "bbr")
                if not outbound.get("udp_over_stream"):
                    outbound.setdefault("udp_relay_mode", "native")
                outbound.setdefault("heartbeat", "10s")
                if isinstance(outbound.get("tls"), dict):
                    tls_copy = dict(outbound["tls"])
                    tls_copy.setdefault("alpn", ["h3"])
                    outbound["tls"] = tls_copy
            elif ob_type == "hysteria2":
                if isinstance(outbound.get("tls"), dict):
                    tls_copy = dict(outbound["tls"])
                    tls_copy.setdefault("alpn", ["h3"])
                    outbound["tls"] = tls_copy
            outbounds.append(outbound)
            used_tags.add(node.tag)
        return node

    relay_reserved: set[int] = set()
    for listener in listeners_list:
        _validate_port(listener.listen_port)
        if listener.listen_port in relay_reserved:
            raise ConfigError(f"Duplicate relay listener port: {listener.listen_port}")
        relay_reserved.add(listener.listen_port)

    plan = _runtime_inbound_plan(
        mappings,
        pools_list,
        router_mode=router_mode,
        extra_reserved_ports=relay_reserved,
    )
    for item in plan:
        node = _add_node_outbound(item["node_tag"])
        if item["kind"] == "port":
            inbound_tag = f"port-{item['id']}"
        else:
            inbound_tag = f"pool-member-{item['id']}-{node.tag}"
        inbounds.append(
            {
                "type": "mixed",
                "tag": inbound_tag,
                "listen": "127.0.0.1" if router_mode else proxy_listen_host,
                "listen_port": item["listen_port"],
            }
        )
        rules.append({"inbound": [inbound_tag], "action": "sniff", "timeout": "50ms"})
        if domain_resolve_strategy:
            rules.append({"inbound": [inbound_tag], "action": "resolve", "strategy": domain_resolve_strategy})
        rules.append({"inbound": [inbound_tag], "action": "route", "outbound": node.tag})

    tls_by_id = {profile.id: profile for profile in (tls_profiles or [])}
    pool_by_id = {pool.id: pool for pool in pools_list}
    routes_by_listener: dict[str, list[RelayRoute]] = {}
    for route in routes_list:
        if route.enabled:
            routes_by_listener.setdefault(route.listener_id, []).append(route)

    use_cert_providers = _supports_certificate_providers(sing_box_version)
    needs_relay_dns = False
    added_pool_bridges: set[str] = set()
    bridge_host = "127.0.0.1" if proxy_listen_host in {"", "0.0.0.0", "::", "*"} else proxy_listen_host

    for listener in sorted(listeners_list, key=lambda item: item.listen_port):
        if not listener.enabled:
            continue
        active_routes = routes_by_listener.get(listener.id) or []
        if not active_routes:
            continue
        tls_block, provider_obj = _build_relay_tls(
            listener,
            tls_by_id,
            use_cert_providers=use_cert_providers,
        )
        if provider_obj:
            cert_providers[provider_obj["tag"]] = provider_obj
        inbound_obj = _build_relay_inbound(listener, active_routes, tls_block, proxy_listen_host)
        inbound_tag = inbound_obj["tag"]
        inbounds.append(inbound_obj)

        single_user = effective_single_user(listener)
        seen_auth_users: set[str] = set()
        listener_rules: list[dict[str, Any]] = []
        listener_needs_sniff = bool(domain_resolve_strategy)
        for route in active_routes:
            if not single_user:
                if not route.auth_user or route.auth_user in seen_auth_users:
                    raise ConfigError(f"Duplicate or empty auth_user on listener {listener.name}: {route.auth_user}")
                seen_auth_users.add(route.auth_user)
            matcher: dict[str, Any] = {"inbound": [inbound_tag]}
            if not single_user:
                matcher["auth_user"] = [route.auth_user]

            needs_tcp_protection = False
            if route.target_type == "direct":
                target_tag = "direct"
            elif route.target_type == "node":
                node = _add_node_outbound(route.target_node_tag)
                target_tag = node.tag
                needs_tcp_protection = node.type == "http"
            elif route.target_type == "pool":
                pool = pool_by_id.get(route.target_pool_id)
                if not pool or not pool.enabled:
                    raise ConfigError(f"Relay route {route.name} requires an enabled pool: {route.target_pool_id}")
                target_tag = f"relay-pool-{pool.id}"
                if target_tag not in added_pool_bridges:
                    outbounds.append(
                        {
                            "type": "socks",
                            "tag": target_tag,
                            "server": bridge_host,
                            "server_port": pool.listen_port,
                            "version": "5",
                        }
                    )
                    added_pool_bridges.add(target_tag)
                needs_tcp_protection = True
            elif route.target_type == "selector":
                candidates: list[str] = []
                if route.selector_include_direct:
                    candidates.append("direct")
                for ntag in route.selector_node_tags:
                    if ntag in candidates or not ntag:
                        continue
                    node = _add_node_outbound(ntag)
                    candidates.append(node.tag)
                    if node.type == "http":
                        needs_tcp_protection = True
                if not candidates:
                    raise ConfigError(f"Relay selector route {route.name} has no exit candidates")
                default_tag = route.selector_default_tag if route.selector_default_tag in candidates else candidates[0]
                target_tag = f"relay-sel-{route.id}"
                outbounds.append(
                    {
                        "type": "selector",
                        "tag": target_tag,
                        "outbounds": candidates,
                        "default": default_tag,
                    }
                )
            else:
                raise ConfigError(f"Unsupported relay target_type: {route.target_type}")

            if needs_tcp_protection:
                needs_relay_dns = True
                listener_needs_sniff = True
                listener_rules.append({**matcher, "protocol": "dns", "action": "hijack-dns"})
                listener_rules.append({**matcher, "network": "udp", "port": 443, "action": "reject"})
            listener_rules.append({**matcher, "action": "route", "outbound": target_tag})

        if listener_needs_sniff:
            rules.append({"inbound": [inbound_tag], "action": "sniff", "timeout": "50ms"})
        if domain_resolve_strategy:
            rules.append({"inbound": [inbound_tag], "action": "resolve", "strategy": domain_resolve_strategy})
        rules.extend(listener_rules)

    outbounds.append(
        {
            "type": "direct",
            "tag": "direct",
            "connect_timeout": "8s",
            "tcp_keep_alive": "30s",
            "tcp_keep_alive_interval": "10s",
        }
    )

    config: dict[str, Any] = {
        "log": {
            "level": "warn",
            "output": str(log_path or SING_BOX_LOG_PATH),
            "disabled": False,
        },
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {
            "rules": rules,
            "final": "direct",
            "default_domain_resolver": "dns_direct",
        },
    }

    if cert_providers:
        config["certificate_providers"] = [cert_providers[tag] for tag in sorted(cert_providers)]

    servers: list[dict[str, Any]] = [{"tag": "dns_direct", "type": "local"}]
    dns_cfg: dict[str, Any] = {
        "servers": servers,
        "strategy": effective_dns_strategy,
    }
    if needs_relay_dns:
        servers.append({"tag": "dns_remote", "type": "udp", "server": "1.1.1.1"})
        dns_cfg["final"] = "dns_remote"
    config["dns"] = dns_cfg

    if include_clash_api:
        config["experimental"] = {
            "clash_api": {
                "external_controller": current_clash_api_addr(),
                "secret": "",
            },
            "cache_file": {
                "enabled": True,
                "path": "config/cache.db",
            },
        }
    return config


def generate_pool_router_config(
    mappings: dict[str, PortMapping],
    pools: list[ProxyPool],
    *,
    listen_host: str | None = None,
    unhealthy_node_tags: set[str] | None = None,
    extra_reserved_ports: set[int] | None = None,
) -> dict:
    """Generate the Go edge-router configuration for public proxy ports."""
    plan = _runtime_inbound_plan(
        mappings,
        pools,
        router_mode=True,
        extra_reserved_ports=extra_reserved_ports,
    )
    unhealthy = unhealthy_node_tags or set()
    fixed = [item for item in plan if item["kind"] == "port"]
    members = [item for item in plan if item["kind"] == "pool_member"]
    listeners: list[dict] = [
        {
            "id": f"port-{item['id']}",
            "listen": f"{listen_host or current_proxy_listen_host()}:{item['public_port']}",
            "policy": "round_robin",
            "backends": [{"id": item["node_tag"], "address": f"127.0.0.1:{item['listen_port']}", "weight": 1, "enabled": True}],
        }
        for item in fixed
    ]
    for pool in sorted(pools, key=lambda item: item.id):
        pool_members = [item for item in members if item["id"] == pool.id]
        if not pool.enabled:
            continue
        listeners.append(
            {
                "id": f"pool-{pool.id}",
                "listen": f"{listen_host or current_proxy_listen_host()}:{pool.listen_port}",
                "policy": pool.policy,
                "rotation_interval_seconds": pool.rotation_interval_seconds,
                "backends": [
                    {
                        "id": item["node_tag"],
                        "address": f"127.0.0.1:{item['listen_port']}",
                        "weight": item["member"].weight,
                        "enabled": item["member"].enabled and not item["member"].draining and item["node_tag"] not in unhealthy,
                        "draining": item["member"].draining,
                    }
                    for item in pool_members
                ],
            }
        )
    return {"control_listen": current_pool_router_control_addr(), "listeners": listeners}
