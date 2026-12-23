from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import platform
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import yaml

from .models import RelayListener, RelayRoute, TlsProfile


RELAY_TCP_PROTOCOLS = {"vless", "anytls", "vmess", "trojan", "shadowsocks"}
RELAY_UDP_PROTOCOLS = {"hysteria2", "tuic", "shadowsocks"}
SUPPORTED_RELAY_PROTOCOLS = RELAY_TCP_PROTOCOLS | RELAY_UDP_PROTOCOLS
SUPPORTED_TLS_MODES = {"acme_cloudflare", "self_signed", "custom_files"}
SUPPORTED_SS_METHODS = {
    "2022-blake3-aes-128-gcm",
    "2022-blake3-aes-256-gcm",
    "2022-blake3-chacha20-poly1305",
    "aes-128-gcm",
    "aes-256-gcm",
    "chacha20-ietf-poly1305",
}

_PEM_BLOCK_RE = re.compile(r"-----BEGIN ([^-]+)-----[\r\n]+([\s\S]+?)-----END \1-----")


def is_ss_2022_method(method: str) -> bool:
    return (method or "").strip().lower().startswith("2022-blake3-")


def effective_single_user(listener: RelayListener) -> bool:
    if listener.protocol == "shadowsocks" and not is_ss_2022_method(listener.ss_method):
        return True
    return bool(listener.single_user)


def listener_uses_tcp(listener: RelayListener) -> bool:
    return listener.protocol in RELAY_TCP_PROTOCOLS


def listener_uses_udp(listener: RelayListener) -> bool:
    return listener.protocol in RELAY_UDP_PROTOCOLS


def default_tls_mode_for_protocol(protocol: str) -> str:
    if protocol == "vless":
        return "reality"
    if protocol in {"hysteria2", "tuic", "anytls", "trojan"}:
        return "tls"
    return "none"


def validate_listener_tls_mode(protocol: str, tls_mode: str) -> None:
    if protocol not in SUPPORTED_RELAY_PROTOCOLS:
        raise ValueError(f"Unsupported relay protocol: {protocol}")
    if protocol == "vless" and tls_mode not in {"reality", "tls"}:
        raise ValueError("VLESS listener tls_mode must be 'reality' or 'tls'")
    if protocol in {"hysteria2", "tuic", "anytls", "trojan"} and tls_mode != "tls":
        raise ValueError(f"{protocol} listener requires tls_mode='tls'")
    if protocol == "shadowsocks" and tls_mode != "none":
        raise ValueError("Shadowsocks listener must use tls_mode='none'")
    if protocol == "vmess" and tls_mode not in {"none", "tls"}:
        raise ValueError("VMess listener tls_mode must be 'none' or 'tls'")


def generate_short_id() -> str:
    return secrets.token_hex(8)


def generate_ss2022_key(method: str) -> str:
    lowered = (method or "").strip().lower()
    if not is_ss_2022_method(lowered):
        return secrets.token_urlsafe(18)
    size = 16 if "128" in lowered else 32
    return base64.b64encode(secrets.token_bytes(size)).decode("ascii")


def compute_cert_sha256_from_pem(cert_pem: str) -> str:
    match = _PEM_BLOCK_RE.search(cert_pem or "")
    if not match or "CERTIFICATE" not in match.group(1):
        return ""
    body = re.sub(r"\s+", "", match.group(2))
    try:
        der = base64.b64decode(body.encode("ascii"))
    except Exception:
        return ""
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _parse_pem_blocks(text: str) -> tuple[str, str]:
    cert_pem = ""
    key_pem = ""
    for match in _PEM_BLOCK_RE.finditer(text or ""):
        header = match.group(1).upper()
        block = match.group(0).strip() + "\n"
        if "PRIVATE KEY" in header and not key_pem:
            key_pem = block
        elif "CERTIFICATE" in header and not cert_pem:
            cert_pem = block
    if not cert_pem or not key_pem:
        raise RuntimeError("sing-box tls-keypair did not return valid certificate and private key PEM blocks")
    return cert_pem, key_pem


def _run_sing_box_command(binary: Path, args: list[str]) -> str:
    if not binary or not binary.exists():
        raise RuntimeError(f"sing-box binary not found: {binary}")
    completed = subprocess.run(
        [str(binary), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW if platform.system().lower() == "windows" else 0,
    )
    output = f"{completed.stdout}\n{completed.stderr}".strip()
    if completed.returncode != 0:
        raise RuntimeError(f"sing-box {' '.join(args)} failed: {output[-800:]}")
    return output


def generate_reality_keypair(binary: Path) -> tuple[str, str]:
    output = _run_sing_box_command(binary, ["generate", "reality-keypair"])
    priv_match = re.search(r"PrivateKey:\s*(\S+)", output)
    pub_match = re.search(r"PublicKey:\s*(\S+)", output)
    if not priv_match or not pub_match:
        raise RuntimeError(f"Could not parse reality-keypair output: {output}")
    return priv_match.group(1), pub_match.group(1)


DEFAULT_SELF_SIGNED_SNI = "www.bing.com"


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address((value or "").strip().strip("[]"))
        return True
    except ValueError:
        return False


def generate_tls_keypair(binary: Path, domain: str = DEFAULT_SELF_SIGNED_SNI, months: int = 120) -> tuple[str, str, str]:
    raw_domain = (domain or "").strip()
    server_name = DEFAULT_SELF_SIGNED_SNI if (not raw_domain or raw_domain.lower() == "localhost" or _is_ip_literal(raw_domain)) else raw_domain
    output = _run_sing_box_command(
        binary,
        ["generate", "tls-keypair", server_name, "-m", str(max(1, int(months)))],
    )
    cert_pem, key_pem = _parse_pem_blocks(output)
    return cert_pem, key_pem, compute_cert_sha256_from_pem(cert_pem)


def _mask_secret(value: str) -> str:
    raw = str(value or "")
    if not raw:
        return ""
    if len(raw) <= 6:
        return "****"
    return f"****{raw[-4:]}"


def redact_tls_profile(profile: TlsProfile, ref_count: int = 0) -> dict[str, Any]:
    data = profile.model_dump()
    token = data.pop("cloudflare_api_token", "")
    key_pem = data.pop("key_pem", "")
    data["has_token"] = bool(token)
    data["cloudflare_api_token_masked"] = _mask_secret(token)
    data["has_key_pem"] = bool(key_pem)
    data["ref_count"] = ref_count
    if not data.get("fingerprint_sha256") and data.get("cert_pem"):
        data["fingerprint_sha256"] = compute_cert_sha256_from_pem(str(data["cert_pem"]))
    return data


def redact_relay_listener(
    listener: RelayListener,
    *,
    route_count: int = 0,
    tls_profile: TlsProfile | None = None,
) -> dict[str, Any]:
    data = listener.model_dump()
    priv = data.pop("reality_private_key", "")
    ss_master = data.pop("ss_server_password", "")
    data["has_reality_private_key"] = bool(priv)
    data["has_ss_server_password"] = bool(ss_master)
    data["effective_single_user"] = effective_single_user(listener)
    data["uses_tcp"] = listener_uses_tcp(listener)
    data["uses_udp"] = listener_uses_udp(listener)
    data["route_count"] = route_count
    data["tls_profile_name"] = tls_profile.name if tls_profile else ""
    data["tls_profile_mode"] = tls_profile.mode if tls_profile else ""
    data["tls_profile_domain"] = tls_profile.domain if tls_profile else ""
    return data


def _format_host_for_uri(host: str) -> str:
    clean = (host or "").strip()
    if ":" in clean and not clean.startswith("["):
        return f"[{clean}]"
    return clean


def resolve_listener_public_host(
    listener: RelayListener,
    tls_profile: TlsProfile | None,
    connect_host: str,
) -> str:
    if (listener.public_host or "").strip():
        return listener.public_host.strip()
    if listener.tls_mode == "tls" and tls_profile and tls_profile.mode == "acme_cloudflare" and tls_profile.domain.strip():
        return tls_profile.domain.strip()
    return (connect_host or "127.0.0.1").strip() or "127.0.0.1"


def resolve_listener_public_port(listener: RelayListener) -> int:
    return int(listener.public_port or listener.listen_port)


def _listener_sni(listener: RelayListener, tls_profile: TlsProfile | None, public_host: str) -> str:
    if listener.tls_mode == "reality":
        return (listener.reality_server_name or "www.microsoft.com").strip()
    domain = (tls_profile.domain or "").strip() if tls_profile else ""
    if tls_profile and tls_profile.mode == "self_signed":
        if domain and domain.lower() != "localhost" and not _is_ip_literal(domain):
            return domain
        return DEFAULT_SELF_SIGNED_SNI
    if domain:
        return domain
    if public_host and public_host.lower() != "localhost" and not _is_ip_literal(public_host):
        return public_host
    return DEFAULT_SELF_SIGNED_SNI


def _listener_is_insecure(listener: RelayListener, tls_profile: TlsProfile | None) -> bool:
    return bool(listener.tls_mode == "tls" and tls_profile and tls_profile.mode == "self_signed")


def _ss_client_password(route: RelayRoute, listener: RelayListener) -> str:
    if is_ss_2022_method(listener.ss_method) and not effective_single_user(listener):
        return f"{listener.ss_server_password}:{route.password}"
    return route.password


def build_relay_share_uri(
    route: RelayRoute,
    listener: RelayListener,
    *,
    tls_profile: TlsProfile | None = None,
    connect_host: str = "127.0.0.1",
) -> str:
    host = resolve_listener_public_host(listener, tls_profile, connect_host)
    uri_host = _format_host_for_uri(host)
    port = resolve_listener_public_port(listener)
    sni = _listener_sni(listener, tls_profile, host)
    insecure = _listener_is_insecure(listener, tls_profile)
    fragment = quote(route.name or route.auth_user or listener.name, safe="")
    proto = listener.protocol

    if proto == "vless":
        params: dict[str, str] = {"encryption": "none", "type": listener.transport_type or "tcp"}
        if listener.tls_mode == "reality":
            params["security"] = "reality"
            params["sni"] = sni
            params["fp"] = "chrome"
            params["pbk"] = listener.reality_public_key
            if listener.reality_short_ids:
                params["sid"] = listener.reality_short_ids[0]
            if listener.transport_type == "tcp" and listener.flow:
                params["flow"] = listener.flow
        elif listener.tls_mode == "tls":
            params["security"] = "tls"
            params["sni"] = sni
            params["fp"] = "chrome"
            if insecure:
                params["allowInsecure"] = "1"
                params["insecure"] = "1"
            if listener.transport_type == "tcp" and listener.flow:
                params["flow"] = listener.flow
        else:
            params["security"] = "none"
        if listener.transport_type == "ws":
            if listener.ws_host:
                params["host"] = listener.ws_host
            if listener.ws_path:
                params["path"] = listener.ws_path
        elif listener.transport_type == "grpc" and listener.grpc_service_name:
            params["serviceName"] = listener.grpc_service_name
        return f"vless://{quote(route.uuid, safe='')}@{uri_host}:{port}?{urlencode(params)}#{fragment}"

    if proto == "hysteria2":
        params = {"sni": sni, "alpn": "h3"}
        if insecure:
            params["insecure"] = "1"
        if listener.obfs_type == "salamander" and listener.obfs_password:
            params["obfs"] = "salamander"
            params["obfs-password"] = listener.obfs_password
        return f"hysteria2://{quote(route.password, safe='')}@{uri_host}:{port}?{urlencode(params)}#{fragment}"

    if proto == "tuic":
        params = {
            "congestion_control": listener.congestion_control or "bbr",
            "alpn": "h3",
            "sni": sni,
            "udp_relay_mode": "native",
            "heartbeat": "10s",
        }
        if listener.zero_rtt_handshake:
            params["reduce_rtt"] = "1"
        if insecure:
            params["allow_insecure"] = "1"
            params["insecure"] = "1"
        return (
            f"tuic://{quote(route.uuid, safe='')}:{quote(route.password, safe='')}"
            f"@{uri_host}:{port}?{urlencode(params)}#{fragment}"
        )

    if proto == "anytls":
        params = {"sni": sni, "alpn": "h2,http/1.1", "fp": "chrome"}
        if insecure:
            params["insecure"] = "1"
        return f"anytls://{quote(route.password, safe='')}@{uri_host}:{port}?{urlencode(params)}#{fragment}"

    if proto == "shadowsocks":
        client_pw = _ss_client_password(route, listener)
        userinfo = base64.urlsafe_b64encode(f"{listener.ss_method}:{client_pw}".encode("utf-8")).decode("ascii").rstrip("=")
        return f"ss://{userinfo}@{uri_host}:{port}#{fragment}"

    if proto == "vmess":
        payload: dict[str, Any] = {
            "v": "2",
            "ps": route.name or route.auth_user,
            "add": host,
            "port": str(port),
            "id": route.uuid,
            "aid": "0",
            "scy": "auto",
            "net": listener.transport_type or "tcp",
            "type": "none",
            "host": listener.ws_host or "",
            "path": listener.ws_path if listener.transport_type == "ws" else "",
            "tls": "tls" if listener.tls_mode == "tls" else "",
            "sni": sni if listener.tls_mode == "tls" else "",
        }
        encoded = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
        return f"vmess://{encoded}"

    if proto == "trojan":
        params = {"security": "tls", "sni": sni}
        if insecure:
            params["allowInsecure"] = "1"
            params["insecure"] = "1"
        if listener.transport_type and listener.transport_type != "tcp":
            params["type"] = listener.transport_type
            if listener.transport_type == "ws":
                if listener.ws_host:
                    params["host"] = listener.ws_host
                if listener.ws_path:
                    params["path"] = listener.ws_path
            elif listener.transport_type == "grpc" and listener.grpc_service_name:
                params["serviceName"] = listener.grpc_service_name
        return f"trojan://{quote(route.password, safe='')}@{uri_host}:{port}?{urlencode(params)}#{fragment}"

    raise ValueError(f"Unsupported relay protocol for URI export: {proto}")


def build_relay_clash_proxy(
    route: RelayRoute,
    listener: RelayListener,
    *,
    tls_profile: TlsProfile | None = None,
    connect_host: str = "127.0.0.1",
) -> dict[str, Any]:
    host = resolve_listener_public_host(listener, tls_profile, connect_host)
    port = resolve_listener_public_port(listener)
    sni = _listener_sni(listener, tls_profile, host)
    insecure = _listener_is_insecure(listener, tls_profile)
    name = route.name or route.auth_user
    proto = listener.protocol

    def _add_transport(proxy: dict[str, Any]) -> None:
        if listener.transport_type == "ws":
            proxy["network"] = "ws"
            ws_opts: dict[str, Any] = {"path": listener.ws_path or "/ws"}
            if listener.ws_host:
                ws_opts["headers"] = {"Host": listener.ws_host}
            proxy["ws-opts"] = ws_opts
        elif listener.transport_type == "grpc":
            proxy["network"] = "grpc"
            proxy["grpc-opts"] = {"grpc-service-name": listener.grpc_service_name or "grpc"}

    if proto == "vless":
        proxy: dict[str, Any] = {
            "name": name,
            "type": "vless",
            "server": host,
            "port": port,
            "uuid": route.uuid,
            "tls": True,
            "udp": True,
            "packet-encoding": "xudp",
            "servername": sni,
            "client-fingerprint": "chrome",
        }
        if listener.tls_mode == "reality":
            reality_opts: dict[str, Any] = {"public-key": listener.reality_public_key}
            if listener.reality_short_ids:
                reality_opts["short-id"] = listener.reality_short_ids[0]
            proxy["reality-opts"] = reality_opts
        elif insecure:
            proxy["skip-cert-verify"] = True
        if listener.transport_type == "tcp":
            proxy["network"] = "tcp"
            if listener.flow:
                proxy["flow"] = listener.flow
                if listener.flow == "xtls-rprx-vision":
                    proxy["smux"] = {"enabled": False}
        _add_transport(proxy)
        return proxy

    if proto == "hysteria2":
        proxy = {
            "name": name,
            "type": "hysteria2",
            "server": host,
            "port": port,
            "password": route.password,
            "sni": sni,
            "skip-cert-verify": insecure,
            "alpn": ["h3"],
            "udp": True,
        }
        if listener.up_mbps:
            proxy["up"] = f"{listener.up_mbps} Mbps"
        if listener.down_mbps:
            proxy["down"] = f"{listener.down_mbps} Mbps"
        if listener.obfs_type == "salamander" and listener.obfs_password:
            proxy["obfs"] = "salamander"
            proxy["obfs-password"] = listener.obfs_password
        return proxy

    if proto == "tuic":
        return {
            "name": name,
            "type": "tuic",
            "server": host,
            "port": port,
            "uuid": route.uuid,
            "password": route.password,
            "congestion-controller": listener.congestion_control or "bbr",
            "udp-relay-mode": "native",
            "heartbeat-interval": 10000,
            "request-timeout": 8000,
            "alpn": ["h3"],
            "sni": sni,
            "skip-cert-verify": insecure,
            "reduce-rtt": bool(listener.zero_rtt_handshake),
            "udp": True,
        }

    if proto == "anytls":
        return {
            "name": name,
            "type": "anytls",
            "server": host,
            "port": port,
            "password": route.password,
            "sni": sni,
            "alpn": ["h2", "http/1.1"],
            "skip-cert-verify": insecure,
            "client-fingerprint": "chrome",
            "idle-session-check-interval": 30,
            "idle-session-timeout": 30,
            "min-idle-session": 3,
            "udp": True,
        }

    if proto == "shadowsocks":
        return {
            "name": name,
            "type": "ss",
            "server": host,
            "port": port,
            "cipher": listener.ss_method,
            "password": _ss_client_password(route, listener),
            "udp": True,
        }

    if proto == "vmess":
        proxy = {
            "name": name,
            "type": "vmess",
            "server": host,
            "port": port,
            "uuid": route.uuid,
            "alterId": 0,
            "cipher": "auto",
            "tls": listener.tls_mode == "tls",
            "udp": True,
        }
        if listener.tls_mode == "tls":
            proxy["servername"] = sni
            proxy["client-fingerprint"] = "chrome"
            if insecure:
                proxy["skip-cert-verify"] = True
        _add_transport(proxy)
        return proxy

    if proto == "trojan":
        proxy = {
            "name": name,
            "type": "trojan",
            "server": host,
            "port": port,
            "password": route.password,
            "sni": sni,
            "client-fingerprint": "chrome",
            "skip-cert-verify": insecure,
            "udp": True,
        }
        _add_transport(proxy)
        return proxy

    raise ValueError(f"Unsupported relay protocol for Clash export: {proto}")


def build_relay_singbox_outbound(
    route: RelayRoute,
    listener: RelayListener,
    *,
    tls_profile: TlsProfile | None = None,
    connect_host: str = "127.0.0.1",
) -> dict[str, Any]:
    host = resolve_listener_public_host(listener, tls_profile, connect_host)
    port = resolve_listener_public_port(listener)
    sni = _listener_sni(listener, tls_profile, host)
    insecure = _listener_is_insecure(listener, tls_profile)
    tag = route.name or route.auth_user
    proto = listener.protocol

    def _tls_obj() -> dict[str, Any]:
        tls: dict[str, Any] = {"enabled": True, "server_name": sni}
        if listener.tls_mode == "reality":
            reality: dict[str, Any] = {"enabled": True, "public_key": listener.reality_public_key}
            if listener.reality_short_ids:
                reality["short_id"] = listener.reality_short_ids[0]
            tls["reality"] = reality
            tls["utls"] = {"enabled": True, "fingerprint": "chrome"}
        elif insecure:
            tls["insecure"] = True
        if proto in {"tuic", "hysteria2"}:
            tls["alpn"] = ["h3"]
        elif proto == "anytls":
            tls["alpn"] = ["h2", "http/1.1"]
            tls.setdefault("utls", {"enabled": True, "fingerprint": "chrome"})
        elif proto == "vless":
            tls.setdefault("utls", {"enabled": True, "fingerprint": "chrome"})
        return tls

    def _transport_obj() -> dict[str, Any] | None:
        if listener.transport_type == "ws":
            transport: dict[str, Any] = {"type": "ws", "path": listener.ws_path or "/ws"}
            if listener.ws_host:
                transport["headers"] = {"Host": listener.ws_host}
            return transport
        if listener.transport_type == "grpc":
            return {"type": "grpc", "service_name": listener.grpc_service_name or "grpc"}
        return None

    if proto == "vless":
        outbound: dict[str, Any] = {
            "type": "vless",
            "tag": tag,
            "server": host,
            "server_port": port,
            "uuid": route.uuid,
            "tls": _tls_obj(),
        }
        if listener.transport_type == "tcp":
            outbound["packet_encoding"] = "xudp"
            if listener.flow:
                outbound["flow"] = listener.flow
        tr = _transport_obj()
        if tr:
            outbound["transport"] = tr
        return outbound

    if proto == "hysteria2":
        outbound = {
            "type": "hysteria2",
            "tag": tag,
            "server": host,
            "server_port": port,
            "password": route.password,
            "tls": _tls_obj(),
        }
        if listener.up_mbps:
            outbound["up_mbps"] = listener.up_mbps
        if listener.down_mbps:
            outbound["down_mbps"] = listener.down_mbps
        if listener.obfs_type == "salamander" and listener.obfs_password:
            outbound["obfs"] = {"type": "salamander", "password": listener.obfs_password}
        return outbound

    if proto == "tuic":
        outbound = {
            "type": "tuic",
            "tag": tag,
            "server": host,
            "server_port": port,
            "uuid": route.uuid,
            "password": route.password,
            "congestion_control": listener.congestion_control or "bbr",
            "udp_relay_mode": "native",
            "heartbeat": "10s",
            "tls": _tls_obj(),
        }
        if listener.zero_rtt_handshake:
            outbound["zero_rtt_handshake"] = True
        return outbound

    if proto == "anytls":
        return {
            "type": "anytls",
            "tag": tag,
            "server": host,
            "server_port": port,
            "password": route.password,
            "idle_session_check_interval": "30s",
            "idle_session_timeout": "60s",
            "min_idle_session": 3,
            "tls": _tls_obj(),
        }

    if proto == "shadowsocks":
        return {
            "type": "shadowsocks",
            "tag": tag,
            "server": host,
            "server_port": port,
            "method": listener.ss_method,
            "password": _ss_client_password(route, listener),
        }

    if proto == "vmess":
        outbound = {
            "type": "vmess",
            "tag": tag,
            "server": host,
            "server_port": port,
            "uuid": route.uuid,
            "security": "auto",
            "alter_id": 0,
        }
        if listener.tls_mode == "tls":
            outbound["tls"] = _tls_obj()
        tr = _transport_obj()
        if tr:
            outbound["transport"] = tr
        return outbound

    if proto == "trojan":
        outbound = {
            "type": "trojan",
            "tag": tag,
            "server": host,
            "server_port": port,
            "password": route.password,
            "tls": _tls_obj(),
        }
        tr = _transport_obj()
        if tr:
            outbound["transport"] = tr
        return outbound

    raise ValueError(f"Unsupported relay protocol for sing-box export: {proto}")


def _unique_export_names(routes: list[RelayRoute]) -> dict[str, str]:
    seen: dict[str, int] = {}
    names: dict[str, str] = {}
    for route in routes:
        base = (route.name or route.auth_user or route.id).strip() or route.id
        count = seen.get(base, 0) + 1
        seen[base] = count
        names[route.id] = base if count == 1 else f"{base}-{count}"
    return names


def render_relay_subscription(
    routes: list[RelayRoute],
    listeners: list[RelayListener],
    tls_profiles: list[TlsProfile],
    *,
    connect_host: str,
    fmt: str = "base64",
    route_ids: list[str] | None = None,
    clash_rule_mode: str = "cn_direct",
    profile_name: str | None = None,
    include_disabled: bool = False,
) -> tuple[str, str]:
    listener_by_id = {item.id: item for item in listeners}
    tls_by_id = {item.id: item for item in tls_profiles}
    active_routes = [
        route
        for route in routes
        if (listener := listener_by_id.get(route.listener_id)) is not None
        and (include_disabled or (route.enabled and listener.enabled))
    ]
    if route_ids is not None:
        wanted = [rid.strip() for rid in route_ids if rid and rid.strip()]
        if wanted:
            wanted_set = set(wanted)
            active_routes = [route for route in active_routes if route.id in wanted_set]
            if not active_routes:
                raise ValueError("No matching enabled relay routes found for requested selection")
    export_names = _unique_export_names(active_routes)

    normalized = (fmt or "base64").strip().lower()
    if normalized == "base64":
        links = []
        for route in active_routes:
            listener = listener_by_id[route.listener_id]
            tls_profile = tls_by_id.get(listener.tls_profile_id)
            renamed = route.model_copy(update={"name": export_names[route.id]})
            links.append(
                build_relay_share_uri(
                    renamed,
                    listener,
                    tls_profile=tls_profile,
                    connect_host=connect_host,
                )
            )
        encoded = base64.b64encode("\n".join(links).encode("utf-8")).decode("ascii")
        return encoded, "text/plain; charset=utf-8"

    if normalized == "clash":
        proxies = []
        proxy_names: list[str] = []
        for route in active_routes:
            listener = listener_by_id[route.listener_id]
            tls_profile = tls_by_id.get(listener.tls_profile_id)
            renamed = route.model_copy(update={"name": export_names[route.id]})
            proxy_entry = build_relay_clash_proxy(
                renamed,
                listener,
                tls_profile=tls_profile,
                connect_host=connect_host,
            )
            proxies.append(proxy_entry)
            proxy_names.append(proxy_entry["name"])

        rule_norm = (clash_rule_mode or "cn_direct").strip().lower()
        strict_global = rule_norm in {"strict_global", "global_mode", "flclash_global", "global_strict"}
        global_proxy = strict_global or rule_norm in {"global", "global_proxy", "proxy_all"}
        select_name = "PROXY"
        auto_name = "AUTO"
        global_name = "GLOBAL"
        clean_profile_comment = (profile_name or "").strip().replace("\r", " ").replace("\n", " ")[:48]

        proxy_groups: list[dict[str, Any]] = []
        if len(proxy_names) > 1:
            if strict_global:
                proxy_groups.append({"name": global_name, "type": "select", "proxies": [auto_name, *proxy_names, "DIRECT"]})
                proxy_groups.append({"name": select_name, "type": "select", "proxies": [auto_name, *proxy_names]})
            else:
                proxy_groups.append({"name": select_name, "type": "select", "proxies": [auto_name, *proxy_names]})
            proxy_groups.append(
                {
                    "name": auto_name,
                    "type": "url-test",
                    "url": "http://www.gstatic.com/generate_204",
                    "interval": 300,
                    "tolerance": 50,
                    "lazy": True,
                    "proxies": proxy_names,
                }
            )
            if not strict_global:
                proxy_groups.append(
                    {
                        "name": global_name,
                        "type": "select",
                        "proxies": [select_name, auto_name, *proxy_names, "DIRECT"],
                    }
                )
        elif proxy_names:
            if strict_global:
                proxy_groups.append({"name": global_name, "type": "select", "proxies": [*proxy_names, "DIRECT"]})
                proxy_groups.append({"name": select_name, "type": "select", "proxies": [*proxy_names]})
            else:
                proxy_groups.append({"name": select_name, "type": "select", "proxies": [*proxy_names]})
                proxy_groups.append({"name": global_name, "type": "select", "proxies": [select_name, *proxy_names, "DIRECT"]})
        else:
            proxy_groups.append({"name": select_name, "type": "select", "proxies": ["DIRECT"]})
            proxy_groups.append({"name": global_name, "type": "select", "proxies": ["DIRECT"]})

        lan_direct_rules = [
            "DOMAIN-SUFFIX,local,DIRECT",
            "DOMAIN-SUFFIX,lan,DIRECT",
            "DOMAIN-SUFFIX,localhost,DIRECT",
            "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
            "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
            "IP-CIDR,169.254.0.0/16,DIRECT,no-resolve",
            "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve",
            "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve",
            "IP-CIDR,100.64.0.0/10,DIRECT,no-resolve",
            "IP-CIDR6,::1/128,DIRECT,no-resolve",
            "IP-CIDR6,fc00::/7,DIRECT,no-resolve",
            "IP-CIDR6,fe80::/10,DIRECT,no-resolve",
        ]
        if strict_global:
            rules = [*lan_direct_rules, f"MATCH,{global_name}"]
        elif global_proxy:
            rules = [*lan_direct_rules, f"MATCH,{select_name}"]
        else:
            rules = [
                "GEOSITE,private,DIRECT",
                "GEOIP,private,DIRECT,no-resolve",
                "GEOSITE,apple-cn,DIRECT",
                "GEOSITE,microsoft@cn,DIRECT",
                "GEOSITE,steam@cn,DIRECT",
                "GEOSITE,category-games@cn,DIRECT",
                f"GEOSITE,geolocation-!cn,{select_name}",
                "GEOSITE,cn,DIRECT",
                "GEOIP,CN,DIRECT",
                f"MATCH,{select_name}",
            ]

        base_fake_ip_filter = [
            "+.lan",
            "+.local",
            "time.*.com",
            "ntp.*.com",
            "+.msftconnecttest.com",
            "+.msftncsi.com",
        ]
        dns_cfg: dict[str, Any] = {
            "enable": True,
            "ipv6": False,
            "use-hosts": False,
            "use-system-hosts": False,
            "cache-algorithm": "arc",
            "respect-rules": True,
            "enhanced-mode": "fake-ip",
            "fake-ip-range": "198.18.0.1/16",
            "fake-ip-filter-mode": "blacklist",
            "fake-ip-filter": (
                base_fake_ip_filter
                if global_proxy
                else [*base_fake_ip_filter, "geosite:private", "geosite:cn"]
            ),
            "default-nameserver": ["223.5.5.5", "119.29.29.29"],
            "proxy-server-nameserver": ["https://dns.alidns.com/dns-query", "https://doh.pub/dns-query"],
            "direct-nameserver": ["https://dns.alidns.com/dns-query", "https://doh.pub/dns-query"],
            "nameserver": ["https://dns.google/dns-query", "https://cloudflare-dns.com/dns-query"],
        }
        if not global_proxy:
            dns_cfg["nameserver-policy"] = {
                "geosite:cn,private,apple-cn,microsoft@cn,steam@cn": [
                    "https://dns.alidns.com/dns-query",
                    "https://doh.pub/dns-query",
                ]
            }

        # Mihomo 1.19+ / FlClash compatible top-level options (omits deprecated
        # `global-client-fingerprint`, using per-node `client-fingerprint` instead).
        doc: dict[str, Any] = {
            "mixed-port": 7890,
            "allow-lan": False,
            "mode": "global" if strict_global else "rule",
            "log-level": "info",
            "ipv6": False,
            "unified-delay": True,
            "tcp-concurrent": True,
            "keep-alive-interval": 15,
            "keep-alive-idle": 600,
            "profile": {
                "store-selected": True,
                "store-fake-ip": True,
            },
        }
        if not global_proxy:
            doc["geodata-mode"] = True
            doc["geo-auto-update"] = True
            doc["geo-update-interval"] = 24
            doc["geox-url"] = {
                "geoip": "https://github.com/MetaCubeX/meta-rules-dat/releases/latest/download/geoip.dat",
                "geosite": "https://github.com/MetaCubeX/meta-rules-dat/releases/latest/download/geosite.dat",
                "mmdb": "https://github.com/MetaCubeX/meta-rules-dat/releases/latest/download/country.mmdb",
            }
        doc["dns"] = dns_cfg
        doc["proxies"] = proxies
        doc["proxy-groups"] = proxy_groups
        doc["rules"] = rules
        yaml_text = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)
        if clean_profile_comment:
            yaml_text = f"# Clash Meta / Mihomo Profile: {clean_profile_comment}\n{yaml_text}"
        return yaml_text, "application/yaml; charset=utf-8"

    if normalized == "singbox":
        outbounds: list[dict[str, Any]] = []
        tags: list[str] = []
        for route in active_routes:
            listener = listener_by_id[route.listener_id]
            tls_profile = tls_by_id.get(listener.tls_profile_id)
            renamed = route.model_copy(update={"name": export_names[route.id]})
            ob = build_relay_singbox_outbound(
                renamed,
                listener,
                tls_profile=tls_profile,
                connect_host=connect_host,
            )
            outbounds.append(ob)
            tags.append(ob["tag"])
        config = {
            "log": {"level": "info"},
            "dns": {
                "servers": [
                    {"tag": "remote", "type": "udp", "server": "1.1.1.1", "detour": "proxy"},
                    {"tag": "local", "type": "local"},
                ],
                "strategy": "prefer_ipv4",
                "final": "remote",
            },
            "inbounds": [
                {"type": "mixed", "tag": "mixed-in", "listen": "127.0.0.1", "listen_port": 7890}
            ],
            "outbounds": [
                {"type": "selector", "tag": "proxy", "outbounds": tags or ["direct"], "default": tags[0] if tags else "direct"},
                *outbounds,
                {"type": "direct", "tag": "direct"},
            ],
            "route": {
                "rules": [
                    {"inbound": ["mixed-in"], "action": "sniff"},
                    {"protocol": "dns", "action": "hijack-dns"},
                ],
                "final": "proxy",
                "auto_detect_interface": True,
                "default_domain_resolver": "local",
            },
        }
        return json.dumps(config, ensure_ascii=False, indent=2), "application/json; charset=utf-8"

    raise ValueError(f"Unsupported subscription format: {fmt}")
