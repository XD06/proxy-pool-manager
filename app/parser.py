from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import yaml

from .httpclient import shared_ssl_context
from .models import ImportDiagnostic, ImportResult, ProxyNode


SUPPORTED_LINK_SCHEMES = {
    "vless", "vmess", "ss", "trojan", "hysteria2", "hy2", "tuic", "anytls",
    "http", "https", "socks", "socks5", "socks5h", "socks4",
}
_PROXY_DETECTION_SCHEMES = {
    "vless", "vmess", "ss", "trojan", "hysteria2", "hy2", "tuic", "anytls",
    "socks", "socks5", "socks5h", "socks4",
}
_HTTP_PROXY_LINK_RE = re.compile(r"https?://(?:[^\s/@]+@)?(?:\[[^\]]+\]|[^\s/:?#]+):\d+(?:[/?#]|$)", re.IGNORECASE)
_HOST_LIKE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
BASE64_SUBSCRIPTION_RE = re.compile(r"[A-Za-z0-9+/_-]{80,}={0,2}")
SUBSCRIPTION_INFO_RE = re.compile(
    r"(remaining|expire|reset|traffic|\u5269\u4f59\u6d41\u91cf|\u5230\u671f|\u5957\u9910|\u91cd\u7f6e)",
    re.IGNORECASE,
)
SUBSCRIPTION_HEADERS = {
    "User-Agent": "Clash.Meta/1.18.0 ProxyPoolManager/1.0",
    "Accept": "text/plain, application/octet-stream, application/yaml, text/yaml, */*",
}
# Cap applies to decompressed bytes: a hostile subscription host must not be
# able to exhaust memory by streaming a huge (or gzip-bomb) body.
MAX_SUBSCRIPTION_BYTES = 32 * 1024 * 1024


def _normalize_base64_text(value: str) -> str:
    compact = value.replace("﻿", "").replace("​", "").replace("‌", "").replace("‍", "")
    compact = re.sub(r"\s+", "", compact)
    return compact


def _decode_base64(value: str) -> str:
    compact = _normalize_base64_text(value)
    padding = "=" * (-len(compact) % 4)
    raw = base64.urlsafe_b64decode((compact + padding).encode("utf-8"))
    return raw.decode("utf-8", errors="replace")


def _short_hash(*parts: object) -> str:
    text = "|".join(str(part) for part in parts)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


def _clean_name(name: str | None, fallback: str) -> str:
    if not name:
        return fallback
    decoded = unquote(name).strip()
    return decoded or fallback


def _node_tag(protocol: str, outbound: dict[str, Any]) -> str:
    credential = outbound.get("uuid") or outbound.get("password") or outbound.get("username") or outbound.get("method") or ""
    return f"node-{protocol}-{_short_hash(outbound.get('server'), outbound.get('server_port'), credential)}"


def _outbound_fingerprint(outbound: dict[str, Any]) -> str:
    payload = {key: value for key, value in outbound.items() if key != "tag"}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _query(parsed) -> dict[str, str]:
    return {key: values[-1] for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}


def _query_list(parsed) -> dict[str, list[str]]:
    return {key: values for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}


def _truthy(value: str | None) -> bool:
    return value in {"1", "true", "True", "yes", "on"}


def _duration(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    return f"{text}s" if re.fullmatch(r"\d+(?:\.\d+)?", text) else text


def _tuic_heartbeat_duration(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    if re.fullmatch(r"\d+", text):
        num = int(text)
        # Mihomo/Clash YAML specifies heartbeat-interval in milliseconds (e.g. 10000 = 10s),
        # while URI links typically specify seconds (e.g. 10 = 10s).
        if num >= 1000:
            return f"{num}ms"
        return f"{num}s"
    return _duration(text)


def _nonnegative_int(value: object, field: str) -> int:
    number = int(value)
    if number < 0:
        raise ValueError(f"{field} must be non-negative")
    return number


def _server_port_range(value: object) -> str:
    # sing-box `server_ports` entries must be START:END; single ports from
    # `mport=443` style sources are normalized to a one-port range.
    text = str(value).strip()
    if "-" in text:
        return text.replace("-", ":")
    return f"{text}:{text}"


def _tls_from_query(params: dict[str, str]) -> dict[str, Any] | None:
    security = params.get("security") or params.get("tls")
    enabled = security in {"tls", "reality"} or params.get("sni") or params.get("fp")
    if not enabled:
        return None
    tls: dict[str, Any] = {"enabled": True}
    sni = params.get("sni") or params.get("peer")
    if sni:
        tls["server_name"] = sni
    fp = params.get("fp")
    if fp:
        tls["utls"] = {"enabled": True, "fingerprint": fp}
    insecure = params.get("allowInsecure") or params.get("skip-cert-verify")
    if insecure in {"1", "true", "True"}:
        tls["insecure"] = True
    alpn = params.get("alpn")
    if alpn:
        tls["alpn"] = [item for item in alpn.split(",") if item]
    if security == "reality":
        tls["reality"] = {"enabled": True}
        public_key = params.get("pbk") or params.get("public-key")
        if public_key:
            tls["reality"]["public_key"] = public_key
        short_id = params.get("sid") or params.get("short-id")
        if short_id:
            tls["reality"]["short_id"] = short_id
        # `spx`/`spiderX` is an Xray-only parameter; sing-box rejects unknown
        # fields, so it must never reach the generated outbound.
    return tls


def _transport_from_query(params: dict[str, str]) -> dict[str, Any] | None:
    transport_type = (params.get("type") or params.get("net") or "").strip().lower()
    if not transport_type or transport_type in {"tcp", "none"}:
        return None
    if transport_type == "ws":
        transport: dict[str, Any] = {"type": "ws"}
        path = params.get("path")
        if path:
            transport["path"] = unquote(path)
        host = params.get("host")
        if host:
            transport["headers"] = {"Host": host}
        return transport
    if transport_type == "grpc":
        transport = {"type": "grpc"}
        service_name = params.get("serviceName") or params.get("service_name")
        if service_name:
            transport["service_name"] = service_name
        return transport
    if transport_type == "http" or transport_type == "h2":
        transport = {"type": "http"}
        path = params.get("path")
        if path:
            transport["path"] = unquote(path)
        host = params.get("host")
        if host:
            transport["host"] = [host]
        return transport
    if transport_type == "httpupgrade":
        transport = {"type": "httpupgrade"}
        host = params.get("host")
        if host:
            transport["host"] = host
        path = params.get("path")
        if path:
            transport["path"] = unquote(path)
        return transport
    raise ValueError(f"Unsupported V2Ray transport: {transport_type}")


def _build_node(name: str, protocol: str, outbound: dict[str, Any]) -> ProxyNode:
    tag = outbound.get("tag") or _node_tag(protocol, outbound)
    outbound["tag"] = tag
    return ProxyNode(
        tag=tag,
        name=name,
        type=outbound["type"],
        server=outbound["server"],
        server_port=int(outbound["server_port"]),
        outbound=outbound,
    )


def parse_vless(link: str) -> ProxyNode:
    parsed = urlparse(link)
    params = _query(parsed)
    outbound: dict[str, Any] = {
        "type": "vless",
        "server": parsed.hostname or "",
        "server_port": int(parsed.port or 443),
        "uuid": unquote(parsed.username or ""),
    }
    flow = params.get("flow")
    if flow:
        outbound["flow"] = flow
    packet_encoding = params.get("packetEncoding") or params.get("packet_encoding")
    if packet_encoding:
        outbound["packet_encoding"] = packet_encoding
    tls = _tls_from_query(params)
    if tls:
        outbound["tls"] = tls
    transport = _transport_from_query(params)
    if transport:
        outbound["transport"] = transport
    return _build_node(_clean_name(parsed.fragment, parsed.hostname or "vless"), "vless", outbound)


def parse_trojan(link: str) -> ProxyNode:
    parsed = urlparse(link)
    params = _query(parsed)
    outbound: dict[str, Any] = {
        "type": "trojan",
        "server": parsed.hostname or "",
        "server_port": int(parsed.port or 443),
        "password": unquote(parsed.username or ""),
    }
    tls = _tls_from_query(params)
    if tls:
        outbound["tls"] = tls
    elif params.get("security") != "none":
        outbound["tls"] = {"enabled": True, "server_name": params.get("sni") or parsed.hostname}
    transport = _transport_from_query(params)
    if transport:
        outbound["transport"] = transport
    return _build_node(_clean_name(parsed.fragment, parsed.hostname or "trojan"), "trojan", outbound)


def parse_hysteria2(link: str) -> ProxyNode:
    parsed = urlparse(link)
    params = _query(parsed)
    outbound: dict[str, Any] = {
        "type": "hysteria2",
        "server": parsed.hostname or "",
        "server_port": int(parsed.port or 443),
        "password": unquote(parsed.username or ""),
        "tls": {
            "enabled": True,
            "server_name": params.get("sni") or parsed.hostname,
        },
    }
    mport = params.get("mport")
    if mport:
        outbound["server_ports"] = [_server_port_range(mport)]
    insecure = params.get("insecure") or params.get("allowInsecure")
    if insecure in {"1", "true", "True"}:
        outbound["tls"]["insecure"] = True
    alpn = params.get("alpn")
    if alpn:
        outbound["tls"]["alpn"] = [item for item in alpn.split(",") if item]
    else:
        outbound["tls"]["alpn"] = ["h3"]
    obfs = params.get("obfs")
    obfs_password = params.get("obfs-password") or params.get("obfs_password")
    if obfs:
        outbound["obfs"] = {"type": obfs}
        if obfs_password:
            outbound["obfs"]["password"] = obfs_password
    return _build_node(_clean_name(parsed.fragment, parsed.hostname or "hysteria2"), "hysteria2", outbound)



def _split_plugin(value: str) -> tuple[str, list[str]]:
    parts = [part for part in (value or "").split(";") if part]
    if not parts:
        return "", []
    return parts[0], parts[1:]


def _parse_ss_plugin(plugin: str) -> tuple[str, str | None] | None:
    plugin_name, options = _split_plugin(unquote(plugin))
    if not plugin_name:
        return None
    # sing-box delegates Shadowsocks plugins to their external binary. Its
    # schema requires the plugin name and options as separate strings.
    return plugin_name, ";".join(options) or None


def parse_tuic(link: str) -> ProxyNode:
    parsed = urlparse(link)
    params = _query(parsed)
    query_values = _query_list(parsed)
    uuid = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    outbound: dict[str, Any] = {
        "type": "tuic",
        "server": parsed.hostname or "",
        "server_port": int(parsed.port or 443),
        "uuid": uuid,
        "password": password or params.get("password") or params.get("token") or "",
        "tls": {
            "enabled": True,
            "server_name": params.get("sni") or parsed.hostname,
        },
    }
    alpn_values = query_values.get("alpn") or []
    if alpn_values:
        tls_alpn: list[str] = []
        for value in alpn_values:
            tls_alpn.extend(item for item in value.split(",") if item)
        if tls_alpn:
            outbound["tls"]["alpn"] = tls_alpn
    if not outbound["tls"].get("alpn"):
        outbound["tls"]["alpn"] = ["h3"]
    if _truthy(params.get("allowInsecure") or params.get("insecure") or params.get("skip-cert-verify") or params.get("allow_insecure")):
        outbound["tls"]["insecure"] = True
    congestion = params.get("congestion_control") or params.get("congestion-control") or "bbr"
    outbound["congestion_control"] = congestion
    # sing-box rejects configs that set both fields; udp_over_stream wins.
    if _truthy(params.get("udp_over_stream") or params.get("udp-over-stream")):
        outbound["udp_over_stream"] = True
    else:
        udp_relay_mode = params.get("udp_relay_mode") or params.get("udp-relay-mode") or "native"
        outbound["udp_relay_mode"] = udp_relay_mode
    if _truthy(
        params.get("zero_rtt_handshake")
        or params.get("zero-rtt-handshake")
        or params.get("reduce_rtt")
        or params.get("reduce-rtt")
    ):
        outbound["zero_rtt_handshake"] = True
    heartbeat = params.get("heartbeat") or params.get("heartbeat_interval") or params.get("heartbeat-interval")
    outbound["heartbeat"] = _tuic_heartbeat_duration(heartbeat) if heartbeat else "10s"
    return _build_node(_clean_name(parsed.fragment, parsed.hostname or "tuic"), "tuic", outbound)


def parse_anytls(link: str) -> ProxyNode:
    parsed = urlparse(link)
    params = _query(parsed)
    query_values = _query_list(parsed)
    password = unquote(parsed.username or "")
    server = parsed.hostname or ""
    if not server:
        raise ValueError("AnyTLS server is required")
    if not password:
        raise ValueError("AnyTLS password is required")
    port = int(parsed.port or 443)
    if not 1 <= port <= 65535:
        raise ValueError("AnyTLS port must be between 1 and 65535")

    outbound: dict[str, Any] = {
        "type": "anytls",
        "server": server,
        "server_port": port,
        "password": password,
        "tls": {
            "enabled": True,
            "server_name": params.get("sni") or params.get("peer") or server,
        },
    }
    if _truthy(params.get("insecure") or params.get("allowInsecure") or params.get("skip-cert-verify")):
        outbound["tls"]["insecure"] = True
    fingerprint = params.get("fp")
    if fingerprint:
        outbound["tls"]["utls"] = {"enabled": True, "fingerprint": fingerprint}
    alpn_values = query_values.get("alpn") or []
    if alpn_values:
        alpn = [item for value in alpn_values for item in value.split(",") if item]
        if alpn:
            outbound["tls"]["alpn"] = alpn
    if not outbound["tls"].get("alpn"):
        outbound["tls"]["alpn"] = ["h2", "http/1.1"]

    for target, aliases in {
        "idle_session_check_interval": ("idle_session_check_interval", "idle-session-check-interval"),
        "idle_session_timeout": ("idle_session_timeout", "idle-session-timeout"),
    }.items():
        duration = _duration(next((params[key] for key in aliases if params.get(key)), None))
        if duration:
            outbound[target] = duration
    min_idle = params.get("min_idle_session") or params.get("min-idle-session")
    if min_idle not in {None, ""}:
        outbound["min_idle_session"] = _nonnegative_int(min_idle, "min_idle_session")

    return _build_node(_clean_name(parsed.fragment, server), "anytls", outbound)


def parse_vmess(link: str) -> ProxyNode:
    payload = link[len("vmess://") :]
    data = json.loads(_decode_base64(payload))
    outbound: dict[str, Any] = {
        "type": "vmess",
        "server": data["add"],
        "server_port": int(data["port"]),
        "uuid": data["id"],
        "security": data.get("scy") or "auto",
        "alter_id": int(data.get("aid") or 0),
    }
    tls_value = data.get("tls")
    if tls_value is True or str(tls_value or "").strip().lower() in {"tls", "1", "true"}:
        tls = {"enabled": True}
        if data.get("sni"):
            tls["server_name"] = data["sni"]
        if data.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": data["fp"]}
        outbound["tls"] = tls
    net = data.get("net")
    if net and net not in {"tcp", "none"}:
        params = {
            "type": net,
            "path": data.get("path") or "",
            "host": data.get("host") or "",
        }
        transport = _transport_from_query(params)
        if transport:
            outbound["transport"] = transport
    return _build_node(_clean_name(data.get("ps"), data.get("add", "vmess")), "vmess", outbound)


def parse_ss(link: str) -> ProxyNode:
    parsed = urlparse(link)
    fragment = parsed.fragment
    raw_user = parsed.username or ""
    method = ""
    password = ""
    host = parsed.hostname
    port = parsed.port

    if host and port:
        userinfo = unquote(raw_user)
        if ":" in userinfo:
            method, password = userinfo.split(":", 1)
        else:
            decoded = _decode_base64(userinfo)
            method, password = decoded.split(":", 1)
    else:
        decoded = _decode_base64(link[len("ss://") :].split("#", 1)[0].split("?", 1)[0])
        parsed_decoded = urlparse(f"ss://{decoded}")
        host = parsed_decoded.hostname
        port = parsed_decoded.port
        method, password = unquote(parsed_decoded.username or "").split(":", 1)

    outbound: dict[str, Any] = {
        "type": "shadowsocks",
        "server": host or "",
        "server_port": int(port or 0),
        "method": method,
        "password": password,
    }
    params = _query(parsed)
    plugin = params.get("plugin")
    if plugin:
        plugin_config = _parse_ss_plugin(plugin)
        if plugin_config:
            plugin_name, plugin_opts = plugin_config
            outbound["plugin"] = plugin_name
            if plugin_opts:
                outbound["plugin_opts"] = plugin_opts
    return _build_node(_clean_name(fragment, host or "ss"), "ss", outbound)


def _extract_scheme_core_parts(link: str) -> tuple[str, str, dict[str, str]] | None:
    """Split scheme URI into (authority_core, fragment, query_dict) when path is empty or root."""
    if "://" not in link:
        return None
    rest = link.split("://", 1)[1]
    fragment = ""
    if "#" in rest:
        rest, fragment = rest.split("#", 1)
    query_str = ""
    if "?" in rest:
        rest, query_str = rest.split("?", 1)
    core = rest.rstrip("/")
    if not core or "/" in core:
        return None
    params = {k: v[-1] for k, v in parse_qs(query_str, keep_blank_values=True).items()} if query_str else {}
    return core, fragment, params


def parse_http_proxy(link: str) -> ProxyNode:
    scheme = link.split("://", 1)[0].lower()
    host = ""
    port: int | None = None
    username: str | None = None
    password: str | None = None
    fragment = ""
    params: dict[str, str] = {}

    extracted = _extract_scheme_core_parts(link)
    use_fallback = False
    try:
        parsed = urlparse(link)
        if parsed.path not in {"", "/"}:
            raise ValueError("HTTP URL with non-root path is not a proxy URI")
        parsed_host = parsed.hostname or ""
        parsed_port = parsed.port
        parsed_user = parsed.username
        # Handle reversed host:port@user:pass (e.g. http://1.2.3.4:8080@user:8888)
        if "@" in (parsed.netloc or "") and _is_ip_literal(unquote(parsed_user or "")) and not _is_ip_literal(parsed_host):
            use_fallback = True
        elif parsed_host and parsed_port is not None:
            host = parsed_host
            port = int(parsed_port)
            username = unquote(parsed_user) if parsed_user is not None else None
            password = unquote(parsed.password) if parsed.password is not None else None
            fragment = parsed.fragment
            params = _query(parsed)
        else:
            use_fallback = True
    except ValueError as exc:
        if "non-root path" in str(exc):
            raise
        use_fallback = True

    if use_fallback and extracted is not None:
        core, fragment, params = extracted
        raw = _extract_proxy_credentials_and_host(core)
        if raw is not None:
            host, port, raw_u, raw_p = raw
            username = unquote(raw_u) if raw_u else None
            password = unquote(raw_p) if raw_p else None

    if not host or port is None:
        raise ValueError("HTTP proxy URI requires explicit host and port")
    if not 1 <= port <= 65535:
        raise ValueError("HTTP proxy port must be between 1 and 65535")
    outbound: dict[str, Any] = {
        "type": "http",
        "server": host,
        "server_port": port,
    }
    if username:
        outbound["username"] = username
    if password:
        outbound["password"] = password
    if scheme == "https":
        tls: dict[str, Any] = {
            "enabled": True,
            "server_name": params.get("sni") or params.get("peer") or host,
        }
        if _truthy(params.get("insecure") or params.get("allowInsecure") or params.get("skip-cert-verify")):
            tls["insecure"] = True
        outbound["tls"] = tls
    return _build_node(_clean_name(fragment, f"{host}:{port}"), "http", outbound)


def parse_socks_proxy(link: str, *, socks_version: str = "5") -> ProxyNode:
    fragment = ""
    host = ""
    port: int | None = None
    username = ""
    password = ""

    extracted = _extract_scheme_core_parts(link)
    use_fallback = False
    try:
        parsed = urlparse(link)
        if parsed.path not in {"", "/"}:
            raise ValueError("SOCKS proxy URL with non-root path is not a proxy URI")
        parsed_host = parsed.hostname or ""
        parsed_port = parsed.port
        parsed_user = parsed.username
        if "@" in (parsed.netloc or "") and _is_ip_literal(unquote(parsed_user or "")) and not _is_ip_literal(parsed_host):
            use_fallback = True
        elif parsed_host and parsed_port is not None:
            host = parsed_host
            port = int(parsed_port)
            fragment = parsed.fragment
            username = unquote(parsed_user) if parsed_user is not None else ""
            password = unquote(parsed.password) if parsed.password is not None else ""
            if username and parsed.password is None and ":" not in username:
                try:
                    decoded_user = _decode_base64(username)
                    if ":" in decoded_user and decoded_user.isprintable():
                        username, password = decoded_user.split(":", 1)
                except Exception:
                    pass
        else:
            use_fallback = True
    except ValueError as exc:
        if "non-root path" in str(exc):
            raise
        use_fallback = True

    if use_fallback and extracted is not None:
        core, fragment, _ = extracted
        raw = _extract_proxy_credentials_and_host(core)
        if raw is not None:
            host, port, raw_u, raw_p = raw
            username = unquote(raw_u) if raw_u else ""
            password = unquote(raw_p) if raw_p else ""

    if not host or port is None:
        body = link.split("://", 1)[1]
        if "#" in body:
            body, fragment = body.split("#", 1)
        body = body.split("?", 1)[0].strip().rstrip("/")
        decoded = _decode_base64(body)
        reparsed = urlparse(f"socks5://{decoded}")
        host = reparsed.hostname or ""
        port = reparsed.port
        username = unquote(reparsed.username) if reparsed.username is not None else ""
        password = unquote(reparsed.password) if reparsed.password is not None else ""

    if not host or port is None:
        raise ValueError("SOCKS5 proxy URI requires host and port")
    port_num = int(port)
    if not 1 <= port_num <= 65535:
        raise ValueError("SOCKS5 proxy port must be between 1 and 65535")
    outbound: dict[str, Any] = {
        "type": "socks",
        "server": host,
        "server_port": port_num,
        "version": socks_version,
    }
    if username:
        outbound["username"] = username
    if password:
        outbound["password"] = password
    return _build_node(_clean_name(fragment, f"{host}:{port_num}"), "socks", outbound)


def _is_ip_literal(host: str) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _is_valid_raw_host(host: str) -> bool:
    if not host:
        return False
    if _is_ip_literal(host):
        return True
    if "." not in host or not _HOST_LIKE_RE.fullmatch(host) or host.startswith(".") or host.endswith("."):
        return False
    # Reject invalid numeric dotted quads like 999.1.1.1 so domain usernames aren't mistaken for IPs.
    return not all(part.isdigit() for part in host.split("."))


def _split_raw_host_port_suffix(value: str) -> tuple[str, int] | None:
    raw = value.strip()
    if raw.startswith("["):
        if "]:" not in raw:
            return None
        host, port_text = raw[1:].split("]:", 1)
        if not port_text.isdigit():
            return None
        return host, int(port_text)
    if raw.count(":") != 1:
        return None
    host, port_text = raw.split(":", 1)
    if not port_text.isdigit():
        return None
    return host, int(port_text)


def _split_cred_pair(cred: str) -> tuple[str, str]:
    if ":" in cred:
        return cred.split(":", 1)
    return cred, ""


def _extract_proxy_credentials_and_host(body: str) -> tuple[str, int, str, str] | None:
    """Parse ip:port, ip:port:user:pass, user:pass:ip:port, user:pass@ip:port, ip:port@user:pass (incl. IPv6)."""
    if not body or any(ch.isspace() for ch in body) or any(ch in body for ch in "<>{};,"):
        return None

    if "@" in body:
        cred_r, hp_r_str = body.rsplit("@", 1)
        hp_r = _split_raw_host_port_suffix(hp_r_str)
        ok_r = hp_r is not None and _is_valid_raw_host(hp_r[0])

        hp_l_str, cred_l = body.split("@", 1)
        hp_l = _split_raw_host_port_suffix(hp_l_str)
        ok_l = hp_l is not None and _is_valid_raw_host(hp_l[0])

        if ok_r and ok_l:
            assert hp_l is not None and hp_r is not None
            if _is_ip_literal(hp_l[0]) and not _is_ip_literal(hp_r[0]):
                u, p = _split_cred_pair(cred_l)
                return hp_l[0], hp_l[1], u, p
            u, p = _split_cred_pair(cred_r)
            return hp_r[0], hp_r[1], u, p
        if ok_r and hp_r is not None:
            u, p = _split_cred_pair(cred_r)
            return hp_r[0], hp_r[1], u, p
        if ok_l and hp_l is not None:
            u, p = _split_cred_pair(cred_l)
            return hp_l[0], hp_l[1], u, p
        return None

    if body.startswith("[") and "]:" in body:
        addr_part, rest = body[1:].split("]:", 1)
        rest_parts = rest.split(":", 2)
        if len(rest_parts) == 1 and rest_parts[0].isdigit() and _is_valid_raw_host(addr_part):
            return addr_part, int(rest_parts[0]), "", ""
        if len(rest_parts) == 3 and rest_parts[0].isdigit() and _is_valid_raw_host(addr_part):
            return addr_part, int(rest_parts[0]), rest_parts[1], rest_parts[2]
        return None

    ipv6_tail = re.match(r"^([^:]+):([^:]*):\[([^\]]+)\]:(\d+)$", body)
    if ipv6_tail:
        u, p, addr_part, port_s = ipv6_tail.groups()
        if _is_valid_raw_host(addr_part):
            return addr_part, int(port_s), u, p
        return None

    colon_count = body.count(":")
    if colon_count == 1:
        p0, p1 = body.split(":", 1)
        if p1.isdigit() and _is_valid_raw_host(p0):
            return p0, int(p1), "", ""
        return None

    if colon_count >= 3:
        cand_f: tuple[str, int, str, str] | None = None
        f_parts = body.split(":", 3)
        if len(f_parts) == 4 and f_parts[1].isdigit() and _is_valid_raw_host(f_parts[0]):
            cand_f = (f_parts[0], int(f_parts[1]), f_parts[2], f_parts[3])

        cand_b: tuple[str, int, str, str] | None = None
        cred_prefix, b_host, b_port_s = body.rsplit(":", 2)
        if ":" in cred_prefix and b_port_s.isdigit() and _is_valid_raw_host(b_host):
            b_user, b_pass = cred_prefix.split(":", 1)
            cand_b = (b_host, int(b_port_s), b_user, b_pass)

        f_ok = cand_f is not None and 1 <= cand_f[1] <= 65535
        b_ok = cand_b is not None and 1 <= cand_b[1] <= 65535
        if f_ok and b_ok:
            assert cand_f is not None and cand_b is not None
            if _is_ip_literal(cand_b[0]) and not _is_ip_literal(cand_f[0]):
                return cand_b
            return cand_f
        if f_ok:
            return cand_f
        if b_ok:
            return cand_b
        return cand_f or cand_b

    return None


def parse_raw_proxy_line(line: str, default_protocol: str = "http") -> ProxyNode | None:
    cleaned = line.strip()
    if not cleaned or cleaned.startswith("#") or cleaned.startswith("//") or "://" in cleaned:
        return None
    body, _, remark = cleaned.partition("#")
    extracted = _extract_proxy_credentials_and_host(body.strip())
    if extracted is None:
        return None
    host, port, username, password = extracted
    if not 1 <= port <= 65535:
        raise ValueError(f"Proxy port out of range: {port}")

    proto = "socks" if (default_protocol or "").strip().lower() in {"socks", "socks5"} else "http"
    outbound: dict[str, Any] = {
        "type": proto,
        "server": host,
        "server_port": port,
    }
    if proto == "socks":
        outbound["version"] = "5"
    if username:
        outbound["username"] = username
    if password:
        outbound["password"] = password
    name = _clean_name(remark, f"{host}:{port}")
    return _build_node(name, proto, outbound)


def parse_link(link: str) -> ProxyNode:
    scheme = link.split("://", 1)[0].lower()
    if scheme == "vless":
        return parse_vless(link)
    if scheme == "vmess":
        return parse_vmess(link)
    if scheme == "ss":
        return parse_ss(link)
    if scheme == "trojan":
        return parse_trojan(link)
    if scheme in {"hysteria2", "hy2"}:
        return parse_hysteria2(link)
    if scheme == "tuic":
        return parse_tuic(link)
    if scheme == "anytls":
        return parse_anytls(link)
    if scheme in {"http", "https"}:
        return parse_http_proxy(link)
    if scheme in {"socks", "socks5", "socks5h"}:
        return parse_socks_proxy(link)
    if scheme == "socks4":
        return parse_socks_proxy(link, socks_version="4")
    raise ValueError(f"Unsupported link scheme: {scheme}")


def _clash_tls(proxy: dict[str, Any]) -> dict[str, Any] | None:
    # `reality-opts` implies TLS even when the source omits `tls: true`.
    if (
        not proxy.get("tls")
        and not proxy.get("servername")
        and not proxy.get("sni")
        and not proxy.get("reality-opts")
    ):
        return None
    tls: dict[str, Any] = {"enabled": bool(proxy.get("tls", True))}
    server_name = proxy.get("servername") or proxy.get("sni")
    if server_name:
        tls["server_name"] = server_name
    if proxy.get("skip-cert-verify"):
        tls["insecure"] = True
    if proxy.get("client-fingerprint"):
        tls["utls"] = {"enabled": True, "fingerprint": proxy["client-fingerprint"]}
    return tls




def _clash_reality(proxy: dict[str, Any]) -> dict[str, Any] | None:
    reality_opts = proxy.get("reality-opts") or {}
    if not isinstance(reality_opts, dict) or not reality_opts:
        return None
    reality: dict[str, Any] = {"enabled": True}
    public_key = reality_opts.get("public-key") or reality_opts.get("public_key")
    if public_key:
        reality["public_key"] = str(public_key)
    short_id = reality_opts.get("short-id") or reality_opts.get("short_id")
    if short_id is not None:
        reality["short_id"] = str(short_id)
    # `spider-x` is Xray-only; sing-box hard-fails on unknown reality fields.
    return reality

def parse_clash_yaml(text: str) -> tuple[list[ProxyNode], list[str]]:
    data = yaml.safe_load(text) or {}
    proxies = data.get("proxies") or []
    nodes: list[ProxyNode] = []
    warnings: list[str] = []
    for index, proxy in enumerate(proxies, start=1):
        try:
            ptype = proxy.get("type")
            if ptype == "ss":
                outbound = {
                    "type": "shadowsocks",
                    "server": proxy["server"],
                    "server_port": int(proxy["port"]),
                    "method": proxy["cipher"],
                    "password": str(proxy["password"]),
                }
            elif ptype in {"vmess", "vless"}:
                outbound = {
                    "type": ptype,
                    "server": proxy["server"],
                    "server_port": int(proxy["port"]),
                    "uuid": proxy["uuid"],
                }
                if ptype == "vmess":
                    outbound["security"] = proxy.get("cipher") or "auto"
                    outbound["alter_id"] = int(proxy.get("alterId") or proxy.get("alter-id") or 0)
                flow = proxy.get("flow")
                if flow:
                    outbound["flow"] = str(flow)
                tls = _clash_tls(proxy)
                if tls:
                    reality = _clash_reality(proxy)
                    if reality:
                        tls["reality"] = reality
                    outbound["tls"] = tls
                network = str(proxy.get("network") or "").lower()
                if network == "ws":
                    ws_opts = proxy.get("ws-opts") or {}
                    transport: dict[str, Any] = {"type": "ws"}
                    if ws_opts.get("path"):
                        transport["path"] = ws_opts["path"]
                    headers = ws_opts.get("headers") or {}
                    host = headers.get("Host") or headers.get("host")
                    if host:
                        transport["headers"] = {"Host": host}
                    outbound["transport"] = transport
                elif network == "grpc":
                    grpc_opts = proxy.get("grpc-opts") or {}
                    transport = {"type": "grpc"}
                    service_name = grpc_opts.get("grpc-service-name") or grpc_opts.get("service-name") or grpc_opts.get("service_name")
                    if service_name:
                        transport["service_name"] = str(service_name)
                    outbound["transport"] = transport
                elif network in {"http", "h2"}:
                    http_opts = proxy.get("http-opts") or {}
                    transport = {"type": "http"}
                    path = http_opts.get("path")
                    if path:
                        transport["path"] = str(path)
                    headers = http_opts.get("headers") or {}
                    hosts = headers.get("Host") or headers.get("host")
                    if hosts:
                        transport["host"] = list(hosts) if isinstance(hosts, list) else [str(hosts)]
                    outbound["transport"] = transport
            elif ptype == "trojan":
                outbound = {
                    "type": "trojan",
                    "server": proxy["server"],
                    "server_port": int(proxy["port"]),
                    "password": str(proxy["password"]),
                }
                tls = _clash_tls(proxy) or {"enabled": True, "server_name": proxy.get("sni") or proxy["server"]}
                outbound["tls"] = tls
            elif ptype == "hysteria2":
                hy2_tls = _clash_tls(proxy) or {"enabled": True, "server_name": proxy.get("sni") or proxy["server"]}
                hy2_alpn = proxy.get("alpn")
                if hy2_alpn:
                    hy2_tls["alpn"] = list(hy2_alpn) if isinstance(hy2_alpn, list) else [item for item in str(hy2_alpn).split(",") if item]
                elif not hy2_tls.get("alpn"):
                    hy2_tls["alpn"] = ["h3"]
                outbound = {
                    "type": "hysteria2",
                    "server": proxy["server"],
                    "server_port": int(proxy["port"]),
                    "password": str(proxy.get("password") or proxy.get("auth") or ""),
                    "tls": hy2_tls,
                }
                ports = proxy.get("ports") or proxy.get("mport")
                if ports:
                    outbound["server_ports"] = [_server_port_range(ports)]
                obfs = proxy.get("obfs")
                if obfs:
                    outbound["obfs"] = {"type": str(obfs)}
                    if proxy.get("obfs-password"):
                        outbound["obfs"]["password"] = str(proxy["obfs-password"])
            elif ptype == "tuic":
                uuid = str(proxy.get("uuid") or "")
                password = str(proxy.get("password") or proxy.get("token") or "")
                if not uuid:
                    raise ValueError("TUIC uuid is required")
                if not password:
                    raise ValueError("TUIC password is required")
                tls: dict[str, Any] = {
                    "enabled": True,
                    "server_name": proxy.get("sni") or proxy.get("servername") or proxy["server"],
                }
                if proxy.get("skip-cert-verify"):
                    tls["insecure"] = True
                fingerprint = proxy.get("client-fingerprint")
                if fingerprint:
                    tls["utls"] = {"enabled": True, "fingerprint": str(fingerprint)}
                alpn = proxy.get("alpn")
                if alpn:
                    tls["alpn"] = list(alpn) if isinstance(alpn, list) else [item for item in str(alpn).split(",") if item]
                else:
                    tls["alpn"] = ["h3"]
                outbound = {
                    "type": "tuic",
                    "server": proxy["server"],
                    "server_port": int(proxy["port"]),
                    "uuid": uuid,
                    "password": password,
                    "tls": tls,
                }
                congestion = proxy.get("congestion-controller") or proxy.get("congestion-control") or "bbr"
                outbound["congestion_control"] = str(congestion)
                # sing-box rejects configs that set both fields; udp_over_stream wins.
                if proxy.get("udp-over-stream"):
                    outbound["udp_over_stream"] = True
                else:
                    udp_relay_mode = proxy.get("udp-relay-mode") or "native"
                    outbound["udp_relay_mode"] = str(udp_relay_mode)
                if proxy.get("reduce-rtt") or proxy.get("zero-rtt-handshake"):
                    outbound["zero_rtt_handshake"] = True
                heartbeat = proxy.get("heartbeat-interval") or proxy.get("heartbeat")
                outbound["heartbeat"] = _tuic_heartbeat_duration(heartbeat) if heartbeat else "10s"
            elif ptype == "anytls":
                password = str(proxy.get("password") or "")
                if not password:
                    raise ValueError("AnyTLS password is required")
                tls: dict[str, Any] = {
                    "enabled": True,
                    "server_name": proxy.get("sni") or proxy.get("servername") or proxy["server"],
                }
                if proxy.get("skip-cert-verify"):
                    tls["insecure"] = True
                fingerprint = proxy.get("client-fingerprint")
                if fingerprint:
                    tls["utls"] = {"enabled": True, "fingerprint": str(fingerprint)}
                alpn = proxy.get("alpn")
                if alpn:
                    tls["alpn"] = list(alpn) if isinstance(alpn, list) else [item for item in str(alpn).split(",") if item]
                else:
                    tls["alpn"] = ["h2", "http/1.1"]
                port = int(proxy["port"])
                if not 1 <= port <= 65535:
                    raise ValueError("AnyTLS port must be between 1 and 65535")
                outbound = {
                    "type": "anytls",
                    "server": proxy["server"],
                    "server_port": port,
                    "password": password,
                    "tls": tls,
                }
                for target, aliases in {
                    "idle_session_check_interval": ("idle-session-check-interval", "idle_session_check_interval"),
                    "idle_session_timeout": ("idle-session-timeout", "idle_session_timeout"),
                }.items():
                    duration = _duration(next((proxy[key] for key in aliases if proxy.get(key) is not None), None))
                    if duration:
                        outbound[target] = duration
                min_idle = proxy.get("min-idle-session", proxy.get("min_idle_session"))
                if min_idle is not None:
                    outbound["min_idle_session"] = _nonnegative_int(min_idle, "min_idle_session")
            elif ptype == "http":
                outbound = {
                    "type": "http",
                    "server": proxy["server"],
                    "server_port": int(proxy["port"]),
                }
                if proxy.get("username") is not None:
                    outbound["username"] = str(proxy["username"])
                if proxy.get("password") is not None:
                    outbound["password"] = str(proxy["password"])
                if proxy.get("tls"):
                    tls = _clash_tls(proxy)
                    if tls:
                        outbound["tls"] = tls
            elif ptype in {"socks5", "socks"}:
                outbound = {
                    "type": "socks",
                    "server": proxy["server"],
                    "server_port": int(proxy["port"]),
                    "version": "5",
                }
                if proxy.get("username") is not None:
                    outbound["username"] = str(proxy["username"])
                if proxy.get("password") is not None:
                    outbound["password"] = str(proxy["password"])
            else:
                warnings.append(f"Skipped unsupported Clash node type at #{index}: {ptype}")
                continue
            name = _clean_name(proxy.get("name"), f"node-{index}")
            if SUBSCRIPTION_INFO_RE.search(name):
                warnings.append(f"Skipped subscription info line: {name}")
                continue
            nodes.append(_build_node(name, outbound["type"], outbound))
        except Exception as exc:
            warnings.append(f"Skipped Clash node #{index}: {exc}")
    return nodes, warnings


def _looks_base64_subscription(text: str) -> bool:
    try:
        decoded = _decode_base64(text)
    except Exception:
        return False
    return "://" in decoded


def _decode_base64_subscription_text(text: str) -> str | None:
    direct_candidates = [text, _normalize_base64_text(text)]
    ascii_only = ''.join(ch for ch in text if ord(ch) < 128)
    if ascii_only:
        direct_candidates.extend([
            ascii_only,
            _normalize_base64_text(ascii_only),
        ])

    seen: set[str] = set()
    for candidate in direct_candidates:
        candidate = candidate.strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            decoded = _decode_base64(candidate)
        except Exception:
            continue
        if _contains_supported_link(decoded):
            return decoded

    search_texts = [text, ascii_only]
    extracted_candidates: list[str] = []
    for source in search_texts:
        if not source:
            continue
        extracted_candidates.extend(BASE64_SUBSCRIPTION_RE.findall(source))

    candidates = sorted(set(extracted_candidates), key=len, reverse=True)
    for candidate in candidates:
        try:
            decoded = _decode_base64(candidate)
        except Exception:
            continue
        if _contains_supported_link(decoded):
            return decoded
    return None


def _contains_supported_link(text: str) -> bool:
    lowered = text.lower()
    if any(f"{scheme}://" in lowered for scheme in _PROXY_DETECTION_SCHEMES):
        return True
    return bool(_HTTP_PROXY_LINK_RE.search(text))


def _should_skip_subscription_line(line: str) -> bool:
    parsed = urlparse(line)
    name = unquote(parsed.fragment or "").strip()
    if not name:
        return False
    return bool(SUBSCRIPTION_INFO_RE.search(name))


def parse_text(text: str, *, raw_proxy_protocol: str = "http") -> ImportResult:
    warnings: list[str] = []
    diagnostics: list[ImportDiagnostic] = []
    nodes: list[ProxyNode] = []
    working_text = text.strip()

    if "proxies:" in working_text:
        nodes, warnings = parse_clash_yaml(working_text)
        diagnostics = [ImportDiagnostic(kind="clash_warning", message=warning) for warning in warnings]
    else:
        decoded_subscription = _decode_base64_subscription_text(working_text)
        if decoded_subscription:
            working_text = decoded_subscription
        for raw_line in working_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if "://" not in line:
                try:
                    raw_node = parse_raw_proxy_line(line, default_protocol=raw_proxy_protocol)
                    if raw_node is not None:
                        nodes.append(raw_node)
                except Exception as exc:
                    message = str(exc)
                    warnings.append(f"Skipped invalid proxy line: {message}")
                    diagnostics.append(ImportDiagnostic(kind="invalid_node", scheme=raw_proxy_protocol, message=message))
                continue
            scheme = line.split("://", 1)[0].lower()
            if scheme not in SUPPORTED_LINK_SCHEMES:
                message = f"Skipped unsupported link scheme: {scheme}"
                warnings.append(message)
                diagnostics.append(ImportDiagnostic(kind="unsupported_scheme", scheme=scheme, message=message))
                continue
            if _should_skip_subscription_line(line):
                message = f"Skipped subscription info line: {unquote(urlparse(line).fragment or line)}"
                warnings.append(message)
                diagnostics.append(ImportDiagnostic(kind="subscription_metadata", scheme=scheme, message=message))
                continue
            try:
                nodes.append(parse_link(line))
            except Exception as exc:
                message = str(exc)
                warnings.append(f"Skipped invalid {scheme} link: {message}")
                kind = "unsupported_transport" if message.startswith("Unsupported V2Ray transport:") else "invalid_node"
                diagnostics.append(ImportDiagnostic(kind=kind, scheme=scheme, message=message))

    deduped: dict[str, tuple[str, ProxyNode]] = {}
    for node in nodes:
        fingerprint = _outbound_fingerprint(node.outbound)
        existing = deduped.get(node.tag)
        if not existing:
            deduped[node.tag] = (fingerprint, node)
            continue
        if existing[0] == fingerprint:
            continue
        node.tag = f"{node.tag}-{_short_hash(fingerprint)}"
        node.outbound["tag"] = node.tag
        deduped.setdefault(node.tag, (fingerprint, node))
    result_nodes = [node for _, node in deduped.values()]
    return ImportResult(nodes=result_nodes, count=len(result_nodes), warnings=warnings, diagnostics=diagnostics)


def _allow_private_subscription() -> bool:
    return os.environ.get("PPM_ALLOW_PRIVATE_SUBSCRIPTION", "").strip().lower() in {"1", "true", "yes", "on"}


def _resolves_to_private_address(host: str) -> bool:
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        # Let the HTTP client surface DNS failures with its own error.
        return False
    for info in infos:
        try:
            candidate = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if not candidate.is_global:
            return True
    return False


async def _guard_subscription_request(request: httpx.Request) -> None:
    """Block SSRF via subscription URLs, including redirect hops."""
    if _allow_private_subscription():
        return
    host = request.url.host or ""
    if await asyncio.to_thread(_resolves_to_private_address, host):
        raise ValueError(
            f"Subscription URL resolves to a private/internal address and was blocked: {host}. "
            "Set PPM_ALLOW_PRIVATE_SUBSCRIPTION=1 to allow internal subscription servers."
        )


async def _download_subscription(url: str) -> str:
    async with httpx.AsyncClient(
        timeout=30,
        follow_redirects=True,
        headers=SUBSCRIPTION_HEADERS,
        event_hooks={"request": [_guard_subscription_request]},
        verify=shared_ssl_context(),
    ) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            received = 0
            async for chunk in response.aiter_bytes():
                received += len(chunk)
                if received > MAX_SUBSCRIPTION_BYTES:
                    raise ValueError(
                        f"Subscription response exceeds the {MAX_SUBSCRIPTION_BYTES // (1024 * 1024)} MB limit"
                    )
                chunks.append(chunk)
            # Same decoding rules as httpx Response.text (charset header, else utf-8).
            return b"".join(chunks).decode(response.charset_encoding or "utf-8", errors="replace")


async def import_nodes(
    url: str | None = None,
    text: str | None = None,
    *,
    raw_proxy_protocol: str = "http",
) -> ImportResult:
    if not url and not text:
        raise ValueError("Either url or text is required")
    if url:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"Unsupported subscription URL scheme: {parsed.scheme or '(none)'}")
        text = await _download_subscription(url)
    assert text is not None
    return parse_text(text, raw_proxy_protocol=raw_proxy_protocol)







