import base64
import asyncio
import json

from app import parser as parser_module
from app.parser import import_nodes, parse_text


def test_parse_vless_link():
    text = (
        "vless://00000000-0000-0000-0000-000000000000@example.com:443"
        "?security=tls&type=ws&host=edge.example.com&path=%2Fws&sni=edge.example.com#HK"
    )
    result = parse_text(text)
    assert result.count == 1
    node = result.nodes[0]
    assert node.name == "HK"
    assert node.type == "vless"
    assert node.server == "example.com"
    assert node.outbound["transport"]["type"] == "ws"
    assert node.outbound["tls"]["server_name"] == "edge.example.com"


def test_parse_vless_httpupgrade_transport_preserves_host_and_path():
    result = parse_text(
        "vless://00000000-0000-0000-0000-000000000000@example.com:443"
        "?security=tls&type=httpupgrade&host=edge.example.com&path=%2Fupgrade#HTTPUpgrade"
    )

    assert result.count == 1
    assert result.nodes[0].outbound["transport"] == {
        "type": "httpupgrade",
        "host": "edge.example.com",
        "path": "/upgrade",
    }


def test_parse_text_reports_unsupported_v2ray_transport_instead_of_creating_a_broken_node():
    result = parse_text(
        "vless://00000000-0000-0000-0000-000000000000@example.com:443"
        "?security=tls&type=xhttp#Unsupported"
    )

    assert result.count == 0
    assert result.warnings == ["Skipped invalid vless link: Unsupported V2Ray transport: xhttp"]
    assert result.diagnostics[0].kind == "unsupported_transport"
    assert result.diagnostics[0].scheme == "vless"
    assert result.diagnostics[0].message == "Unsupported V2Ray transport: xhttp"


def test_parse_vmess_link():
    payload = {
        "v": "2",
        "ps": "JP",
        "add": "jp.example.com",
        "port": "443",
        "id": "00000000-0000-0000-0000-000000000001",
        "aid": "0",
        "net": "ws",
        "type": "none",
        "host": "jp.example.com",
        "path": "/ray",
        "tls": "tls",
        "sni": "jp.example.com",
        "scy": "auto",
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    result = parse_text(f"vmess://{encoded}")
    assert result.count == 1
    node = result.nodes[0]
    assert node.name == "JP"
    assert node.type == "vmess"
    assert node.outbound["alter_id"] == 0
    assert node.outbound["transport"]["path"] == "/ray"
    assert node.outbound["tls"]["enabled"] is True


def test_parse_vmess_tls_accepts_truthy_variants():
    for tls_value in ("1", "true", True):
        payload = {
            "v": "2",
            "ps": "TLS",
            "add": "jp.example.com",
            "port": "443",
            "id": "00000000-0000-0000-0000-000000000001",
            "aid": "0",
            "tls": tls_value,
            "sni": "jp.example.com",
        }
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        result = parse_text(f"vmess://{encoded}")
        assert result.count == 1
        assert result.nodes[0].outbound["tls"]["enabled"] is True


def test_parse_ss_link():
    userinfo = base64.urlsafe_b64encode(b"aes-256-gcm:secret").decode().rstrip("=")
    result = parse_text(f"ss://{userinfo}@ss.example.com:8388#SS")
    assert result.count == 1
    node = result.nodes[0]
    assert node.type == "shadowsocks"
    assert node.outbound["method"] == "aes-256-gcm"
    assert node.outbound["password"] == "secret"


def test_parse_trojan_link():
    result = parse_text("trojan://password@trojan.example.com:443?sni=trojan.example.com#TR")
    assert result.count == 1
    node = result.nodes[0]
    assert node.name == "TR"
    assert node.type == "trojan"
    assert node.outbound["password"] == "password"


def test_parse_hysteria2_link_with_mport():
    link = (
        "hysteria2://e65273d3-d654-4f2a-b81c-23e82ecea918@138.2.2.120:20000"
        "?sni=www.bing.com&insecure=1&allowInsecure=1&mport=20000-55000"
        "#%F0%9F%87%AF%F0%9F%87%B5%E6%97%A5%E6%9C%AC%E4%B8%93%E7%BA%BF7"
    )
    result = parse_text(link)
    assert result.count == 1
    node = result.nodes[0]
    assert node.type == "hysteria2"
    assert node.server == "138.2.2.120"
    assert node.outbound["password"] == "e65273d3-d654-4f2a-b81c-23e82ecea918"
    assert node.outbound["server_ports"] == ["20000:55000"]
    assert node.outbound["tls"]["server_name"] == "www.bing.com"
    assert node.outbound["tls"]["insecure"] is True


def test_parse_base64_subscription_with_trailing_noise():
    subscription = "\r\n".join([
        (
            "hysteria2://e65273d3-d654-4f2a-b81c-23e82ecea918@203.10.98.187:443/"
            "?insecure=1&sni=www.bing.com#JP"
        ),
        (
            "hysteria2://e65273d3-d654-4f2a-b81c-23e82ecea918@203.10.99.51:20000/"
            "?insecure=1&sni=www.bing.com&mport=20000-55000#JP2"
        ),
    ])
    encoded = base64.urlsafe_b64encode(subscription.encode()).decode()
    text = encoded + "zheg1fefji1https://www.yfjc.xyz/api/v1/client/subscribe?token=bad"

    result = parse_text(text)

    assert result.count == 2
    assert {node.server for node in result.nodes} == {"203.10.98.187", "203.10.99.51"}
    assert result.nodes[1].outbound["server_ports"] == ["20000:55000"]


def _fake_subscription_client(monkeypatch, seen, chunks, charset="utf-8"):
    class FakeResponse:
        charset_encoding = charset

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            for chunk in chunks:
                yield chunk

    class FakeStream:
        async def __aenter__(self):
            return FakeResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        def stream(self, method, url):
            seen["url"] = url
            seen["method"] = method
            return FakeStream()

    monkeypatch.setattr(parser_module.httpx, "AsyncClient", FakeClient)


def test_import_nodes_url_uses_subscription_client_options(monkeypatch):
    seen = {}
    _fake_subscription_client(
        monkeypatch,
        seen,
        chunks=[(
            "hysteria2://e65273d3-d654-4f2a-b81c-23e82ecea918@203.10.98.187:443/"
            "?insecure=1&sni=www.bing.com#JP"
        ).encode("utf-8")],
    )

    result = asyncio.run(import_nodes(url="https://example.com/sub"))

    assert result.count == 1
    assert seen["url"] == "https://example.com/sub"
    assert seen["method"] == "GET"
    assert seen["follow_redirects"] is True
    assert seen["timeout"] == 30
    assert "Clash.Meta" in seen["headers"]["User-Agent"]


def test_import_nodes_rejects_subscription_body_over_size_cap(monkeypatch):
    monkeypatch.setattr(parser_module, "MAX_SUBSCRIPTION_BYTES", 16)
    seen = {}
    _fake_subscription_client(monkeypatch, seen, chunks=[b"vless://uuid@example", b"more-bytes-here"])

    try:
        asyncio.run(import_nodes(url="https://example.com/sub"))
    except ValueError as exc:
        assert "MB limit" in str(exc)
    else:
        raise AssertionError("Expected subscription size cap to raise ValueError")


def test_parse_clash_yaml():
    text = """
proxies:
  - name: HK-SS
    type: ss
    server: ss.example.com
    port: 8388
    cipher: aes-256-gcm
    password: secret
  - name: HK-VLESS
    type: vless
    server: vless.example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000000
    tls: true
    servername: vless.example.com
"""
    result = parse_text(text)
    assert result.count == 2
    assert {node.type for node in result.nodes} == {"shadowsocks", "vless"}


def test_parse_clash_vless_grpc_transport():
    result = parse_text(
        """
proxies:
  - name: VLESS gRPC
    type: vless
    server: grpc.example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000000
    tls: true
    servername: grpc.example.com
    network: grpc
    grpc-opts:
      grpc-service-name: edge
"""
    )

    assert result.count == 1
    assert result.nodes[0].outbound["transport"] == {"type": "grpc", "service_name": "edge"}


def test_parse_clash_vless_http_transport():
    result = parse_text(
        """
proxies:
  - name: VLESS HTTP
    type: vless
    server: http.example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000000
    tls: true
    network: h2
    http-opts:
      path: /edge
      headers:
        Host: [cdn.example.com, backup.example.com]
"""
    )

    assert result.count == 1
    assert result.nodes[0].outbound["transport"] == {
        "type": "http",
        "path": "/edge",
        "host": ["cdn.example.com", "backup.example.com"],
    }


def test_unsupported_link_is_warning():
    result = parse_text("ssr://unsupported")
    assert result.count == 0
    assert result.warnings


def test_parse_vless_reality_link():
    text = (
        "vless://00000000-0000-0000-0000-000000000000@example.com:443"
        "?security=reality&flow=xtls-rprx-vision&fp=chrome&sni=www.mozilla.org&pbk=publicKey123&sid=abcd1234&spx=%2Fprobe#US"
    )
    result = parse_text(text)
    assert result.count == 1
    node = result.nodes[0]
    assert node.outbound["flow"] == "xtls-rprx-vision"
    assert node.outbound["tls"]["reality"]["enabled"] is True
    assert node.outbound["tls"]["reality"]["public_key"] == "publicKey123"
    assert node.outbound["tls"]["reality"]["short_id"] == "abcd1234"
    # Xray-only spiderX must never reach sing-box (unknown field hard-fails check).
    assert "spider_x" not in node.outbound["tls"]["reality"]


def test_parse_vless_preserves_udp_packet_encoding():
    result = parse_text(
        "vless://00000000-0000-0000-0000-000000000000@example.com:443"
        "?security=tls&packetEncoding=packetaddr#PacketAddr"
    )

    assert result.count == 1
    assert result.nodes[0].outbound["packet_encoding"] == "packetaddr"


def test_parse_tuic_link():
    text = (
        "tuic://00000000-0000-0000-0000-000000000000:secret@example.com:443"
        "?sni=www.example.com&congestion_control=bbr&udp_over_stream=1&alpn=h3,hq-29#TUIC"
    )
    result = parse_text(text)
    assert result.count == 1
    node = result.nodes[0]
    assert node.type == "tuic"
    assert node.outbound["password"] == "secret"
    assert node.outbound["tls"]["server_name"] == "www.example.com"
    assert node.outbound["tls"]["alpn"] == ["h3", "hq-29"]
    assert node.outbound["congestion_control"] == "bbr"
    assert node.outbound["udp_over_stream"] is True


def test_parse_tuic_normalizes_heartbeat_and_rejects_udp_mode_conflict():
    text = (
        "tuic://00000000-0000-0000-0000-000000000000:secret@example.com:443"
        "?sni=www.example.com&heartbeat=10&udp_over_stream=1&udp_relay_mode=native#TUIC"
    )
    result = parse_text(text)
    assert result.count == 1
    node = result.nodes[0]
    assert node.outbound["heartbeat"] == "10s"
    assert node.outbound["udp_over_stream"] is True
    assert "udp_relay_mode" not in node.outbound


def test_parse_tuic_defaults_alpn_bbr_heartbeat_and_ms_clash_interval():
    uri_res = parse_text("tuic://00000000-0000-0000-0000-000000000000:secret@example.com:443?sni=www.bing.com&reduce_rtt=1#T")
    assert uri_res.count == 1
    ob = uri_res.nodes[0].outbound
    assert ob["tls"]["alpn"] == ["h3"]
    assert ob["congestion_control"] == "bbr"
    assert ob["udp_relay_mode"] == "native"
    assert ob["heartbeat"] == "10s"
    assert ob["zero_rtt_handshake"] is True

    clash_res = parse_text(
        """
proxies:
  - name: TUIC-MS
    type: tuic
    server: example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000000
    password: secret
    heartbeat-interval: 10000
"""
    )
    assert clash_res.count == 1
    cob = clash_res.nodes[0].outbound
    assert cob["tls"]["alpn"] == ["h3"]
    assert cob["heartbeat"] == "10000ms"


def test_parse_anytls_link():
    link = (
        "anytls://test-password@node.example.com:13301"
        "?security=tls&sni=cdn.example.com&insecure=1&type=tcp&headerType=none"
        "&fp=chrome&alpn=h2,http%2F1.1&idle_session_check_interval=30"
        "&idle-session-timeout=45s&min_idle_session=2#%F0%9F%87%B8%F0%9F%87%AC%20SG%2001"
    )
    result = parse_text(link)

    assert result.count == 1
    node = result.nodes[0]
    assert node.name == "🇸🇬 SG 01"
    assert node.type == "anytls"
    assert node.server == "node.example.com"
    assert node.server_port == 13301
    assert node.outbound["password"] == "test-password"
    assert node.outbound["tls"]["server_name"] == "cdn.example.com"
    assert node.outbound["tls"]["insecure"] is True
    assert node.outbound["tls"]["utls"]["fingerprint"] == "chrome"
    assert node.outbound["tls"]["alpn"] == ["h2", "http/1.1"]
    assert node.outbound["idle_session_check_interval"] == "30s"
    assert node.outbound["idle_session_timeout"] == "45s"
    assert node.outbound["min_idle_session"] == 2
    assert "transport" not in node.outbound


def test_parse_base64_anytls_subscription():
    link = "anytls://secret@node.example.com:443?sni=cdn.example.com#AnyTLS"
    encoded = base64.urlsafe_b64encode((link + "\r\n").encode()).decode()

    result = parse_text(encoded)

    assert result.count == 1
    assert result.nodes[0].type == "anytls"
    assert result.nodes[0].outbound["password"] == "secret"


def test_parse_clash_yaml_tuic():
    text = """
proxies:
  - name: SG TUIC
    type: tuic
    server: node.example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000000
    password: secret
    sni: cdn.example.com
    client-fingerprint: chrome
    skip-cert-verify: true
    alpn: [h3]
    congestion-controller: bbr
    udp-relay-mode: native
    reduce-rtt: true
    heartbeat-interval: 10s
"""
    result = parse_text(text)

    assert result.count == 1
    node = result.nodes[0]
    assert node.type == "tuic"
    assert node.outbound["uuid"] == "00000000-0000-0000-0000-000000000000"
    assert node.outbound["password"] == "secret"
    assert node.outbound["tls"]["server_name"] == "cdn.example.com"
    assert node.outbound["tls"]["insecure"] is True
    assert node.outbound["tls"]["utls"]["fingerprint"] == "chrome"
    assert node.outbound["tls"]["alpn"] == ["h3"]
    assert node.outbound["congestion_control"] == "bbr"
    assert node.outbound["udp_relay_mode"] == "native"
    assert node.outbound["zero_rtt_handshake"] is True
    assert node.outbound["heartbeat"] == "10s"


def test_same_credentials_with_different_transport_are_not_deduped():
    text = "\n".join([
        "vless://00000000-0000-0000-0000-000000000000@example.com:443?security=tls&type=ws&path=%2Fa#A",
        "vless://00000000-0000-0000-0000-000000000000@example.com:443?security=tls&type=ws&path=%2Fb#B",
    ])

    result = parse_text(text)

    assert result.count == 2
    assert len({node.tag for node in result.nodes}) == 2
    assert {node.outbound["transport"]["path"] for node in result.nodes} == {"/a", "/b"}


def test_identical_nodes_are_still_deduped():
    link = "trojan://secret@example.com:443?sni=example.com#A"
    result = parse_text(f"{link}\n{link}")

    assert result.count == 1


def test_parse_clash_yaml_anytls():
    text = """
proxies:
  - name: SG AnyTLS
    type: anytls
    server: node.example.com
    port: 443
    password: secret
    sni: cdn.example.com
    client-fingerprint: chrome
    skip-cert-verify: true
    alpn: [h2, http/1.1]
    idle-session-check-interval: 30
    idle-session-timeout: 45s
    min-idle-session: 1
"""
    result = parse_text(text)

    assert result.count == 1
    node = result.nodes[0]
    assert node.type == "anytls"
    assert node.outbound["tls"]["server_name"] == "cdn.example.com"
    assert node.outbound["tls"]["insecure"] is True
    assert node.outbound["tls"]["utls"]["fingerprint"] == "chrome"
    assert node.outbound["tls"]["alpn"] == ["h2", "http/1.1"]
    assert node.outbound["idle_session_check_interval"] == "30s"
    assert node.outbound["idle_session_timeout"] == "45s"
    assert node.outbound["min_idle_session"] == 1


def test_invalid_anytls_is_warning():
    result = parse_text("anytls://@node.example.com:443#Invalid")

    assert result.count == 0
    assert "AnyTLS password is required" in result.warnings[0]


def test_parse_ss_v2ray_plugin_link():
    userinfo = base64.urlsafe_b64encode(b"aes-256-gcm:secret").decode().rstrip("=")
    text = f"ss://{userinfo}@ss.example.com:8388?plugin=v2ray-plugin%3Btls%3Bhost%3Dcdn.example.com%3Bpath%3D%252Fws#SS"
    result = parse_text(text)
    assert result.count == 1
    node = result.nodes[0]
    assert node.outbound["plugin"] == "v2ray-plugin"
    assert node.outbound["plugin_opts"] == "tls;host=cdn.example.com;path=/ws"


def test_parse_subscription_skips_info_lines():
    text = "\n".join([
        "vless://00000000-0000-0000-0000-000000000000@example.com:443?security=reality&pbk=pk&sid=11&sni=www.mozilla.org#剩余流量：10GB",
        "vless://00000000-0000-0000-0000-000000000001@example.com:443?security=tls&sni=www.mozilla.org#Node-1",
    ])
    result = parse_text(text)
    assert result.count == 1
    assert result.nodes[0].name == "Node-1"
    assert result.warnings



def test_parse_base64_subscription_with_non_ascii_noise():
    subscription = "\n".join([
        "vless://00000000-0000-0000-0000-000000000000@example.com:443?security=reality&pbk=pk123&sid=1122&sni=www.mozilla.org#Node-1",
        "vless://00000000-0000-0000-0000-000000000001@example.com:443?security=tls&sni=www.mozilla.org#Node-2",
    ])
    encoded = base64.urlsafe_b64encode(subscription.encode()).decode()
    noisy = "﻿" + encoded[:40] + "剩余流量" + encoded[40:] + "​"

    result = parse_text(noisy)

    assert result.count == 2
    assert result.nodes[0].outbound["tls"]["reality"]["public_key"] == "pk123"



def test_parse_clash_yaml_vless_reality_and_skip_info_nodes():
    text = """
proxies:
  - name: 剩余流量：10GB
    type: vless
    server: hk.example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000000
    tls: true
    servername: www.mozilla.org
    client-fingerprint: chrome
    flow: xtls-rprx-vision
    reality-opts:
      public-key: pk-info
      short-id: 1111aaaa
  - name: HK-REALITY
    type: vless
    server: hk2.example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000001
    tls: true
    servername: www.mozilla.org
    client-fingerprint: chrome
    flow: xtls-rprx-vision
    reality-opts:
      public-key: pk-real
      short-id: abcd1234
      spider-x: /probe
"""
    result = parse_text(text)
    assert result.count == 1
    node = result.nodes[0]
    assert node.name == "HK-REALITY"
    assert node.outbound["flow"] == "xtls-rprx-vision"
    assert node.outbound["tls"]["reality"]["public_key"] == "pk-real"
    assert node.outbound["tls"]["reality"]["short_id"] == "abcd1234"
    assert "spider_x" not in node.outbound["tls"]["reality"]
    assert result.warnings


def test_parse_clash_yaml_reality_without_explicit_tls_flag():
    text = """
proxies:
  - name: ImplicitTLS
    type: vless
    server: hk.example.com
    port: 443
    uuid: 00000000-0000-0000-0000-000000000002
    servername: www.mozilla.org
    client-fingerprint: chrome
    flow: xtls-rprx-vision
    reality-opts:
      public-key: pk-implicit
      short-id: abcd
"""
    result = parse_text(text)
    assert result.count == 1
    node = result.nodes[0]
    assert node.outbound["tls"]["enabled"] is True
    assert node.outbound["tls"]["reality"]["public_key"] == "pk-implicit"
    assert node.outbound["tls"]["reality"]["short_id"] == "abcd"


def test_parse_hysteria2_single_mport_is_normalized():
    result = parse_text(
        "hysteria2://secret@hy2.example.com:443?mport=443&sni=cdn.example.com#HY2"
    )
    assert result.count == 1
    assert result.nodes[0].outbound["server_ports"] == ["443:443"]

def test_parse_http_https_and_socks_proxy_uris():
    tg_user = base64.urlsafe_b64encode(b"alice:p@ss").decode().rstrip("=")
    full_socks = base64.urlsafe_b64encode(b"bob:pw@9.9.9.9:1080").decode().rstrip("=")
    text = "\n".join([
        "http://u1:p1@1.2.3.4:8080#US-HTTP",
        "https://u2:p2@res.example.com:8443?sni=res.example.com&insecure=1#US-HTTPS",
        "socks5://u3:p3@5.6.7.8:1080#JP-SOCKS5",
        f"socks://{tg_user}@2.3.4.5:1081#TG-SOCKS",
        f"socks://{full_socks}#B64-SOCKS",
        "https://example.com/subscription?token=abc",
    ])
    result = parse_text(text)
    assert result.count == 5
    by_name = {n.name: n for n in result.nodes}
    assert by_name["US-HTTP"].outbound["type"] == "http"
    assert by_name["US-HTTP"].outbound["username"] == "u1"
    assert by_name["US-HTTPS"].outbound["tls"]["insecure"] is True
    assert by_name["JP-SOCKS5"].outbound["type"] == "socks"
    assert by_name["TG-SOCKS"].outbound["username"] == "alice"
    assert by_name["TG-SOCKS"].outbound["password"] == "p@ss"
    assert by_name["B64-SOCKS"].server == "9.9.9.9"
    assert by_name["B64-SOCKS"].outbound["username"] == "bob"
    assert result.warnings


def test_parse_raw_residential_proxy_lines_with_protocol_choice():
    raw_lines = "\n".join([
        "1.2.3.4:8080:user1:pa:ss:123#ResHTTP",
        "user2:pw2@5.6.7.8:1080",
        "[2001:db8::1]:3128:u6:p6",
        "9.9.9.9:8888",
        "1.2.3.4:99999",
        "Random comment line: ignore me",
    ])
    res_http = parse_text(raw_lines, raw_proxy_protocol="http")
    assert res_http.count == 4
    assert all(n.type == "http" for n in res_http.nodes)
    assert res_http.nodes[0].outbound["password"] == "pa:ss:123"
    assert res_http.nodes[1].outbound["username"] == "user2"
    assert res_http.nodes[2].server == "2001:db8::1"
    assert any("99999" in w or "out of range" in w for w in res_http.warnings)

    res_socks = parse_text("1.2.3.4:1080:su:sp", raw_proxy_protocol="socks5")
    assert res_socks.count == 1
    assert res_socks.nodes[0].outbound["type"] == "socks"
    assert res_socks.nodes[0].outbound["version"] == "5"


def test_parse_all_six_single_line_proxy_variants_and_edge_cases():
    lines = "\n".join([
        "198.51.100.1:8080:u_col_front:p_col_front#Fmt1",
        "u_col_back:p_col_back:198.51.100.2:8081#Fmt2",
        "user.dot:9090:198.51.100.3:8082#Fmt2Dot",
        "u_at_front:p@ss:198@198.51.100.4:8083#Fmt3",
        "198.51.100.5:8084@u_at_back:p_at_back#Fmt4",
        "hk.res.example.com:8085@u_dom:p_dom#Fmt4Dom",
        "198.51.100.6:8086#Fmt5Whitelist",
        "http://u_uri:p_uri@198.51.100.7:8087#Fmt6Http",
        "socks5h://u_sh:p_sh@198.51.100.8:1080#Fmt6Socks5h",
        "http://198.51.100.9:8088:u_scol:p_scol#Fmt6SchemeColon",
        "socks5://198.51.100.10:1081@u_sat:p_sat#Fmt6SchemeAt",
        "u_v6:p_v6:[2001:db8::2]:3129#Fmt2V6",
    ])
    result = parse_text(lines, raw_proxy_protocol="http")
    assert result.count == 12, f"warnings={result.warnings}"
    by_name = {node.name: node for node in result.nodes}
    assert by_name["Fmt1"].server == "198.51.100.1"
    assert by_name["Fmt1"].outbound["server_port"] == 8080
    assert by_name["Fmt1"].outbound["username"] == "u_col_front"
    assert by_name["Fmt2"].server == "198.51.100.2"
    assert by_name["Fmt2"].outbound["server_port"] == 8081
    assert by_name["Fmt2"].outbound["username"] == "u_col_back"
    assert by_name["Fmt2"].outbound["password"] == "p_col_back"
    assert by_name["Fmt2Dot"].server == "198.51.100.3"
    assert by_name["Fmt2Dot"].outbound["username"] == "user.dot"
    assert by_name["Fmt3"].server == "198.51.100.4"
    assert by_name["Fmt3"].outbound["username"] == "u_at_front"
    assert by_name["Fmt3"].outbound["password"] == "p@ss:198"
    assert by_name["Fmt4"].server == "198.51.100.5"
    assert by_name["Fmt4"].outbound["server_port"] == 8084
    assert by_name["Fmt4"].outbound["username"] == "u_at_back"
    assert by_name["Fmt4"].outbound["password"] == "p_at_back"
    assert by_name["Fmt4Dom"].server == "hk.res.example.com"
    assert by_name["Fmt4Dom"].outbound["username"] == "u_dom"
    assert by_name["Fmt5Whitelist"].server == "198.51.100.6"
    assert "username" not in by_name["Fmt5Whitelist"].outbound
    assert by_name["Fmt6Http"].type == "http"
    assert by_name["Fmt6Http"].server == "198.51.100.7"
    assert by_name["Fmt6Socks5h"].type == "socks"
    assert by_name["Fmt6Socks5h"].outbound["version"] == "5"
    assert by_name["Fmt6SchemeColon"].server == "198.51.100.9"
    assert by_name["Fmt6SchemeColon"].outbound["username"] == "u_scol"
    assert by_name["Fmt6SchemeAt"].type == "socks"
    assert by_name["Fmt6SchemeAt"].server == "198.51.100.10"
    assert by_name["Fmt6SchemeAt"].outbound["password"] == "p_sat"
    assert by_name["Fmt2V6"].server == "2001:db8::2"
    assert by_name["Fmt2V6"].outbound["username"] == "u_v6"


def test_parse_clash_yaml_http_and_socks5():
    text = """
proxies:
  - name: Home-HTTP
    type: http
    server: 1.2.3.4
    port: 8080
    username: hu
    password: hp
    tls: true
    skip-cert-verify: true
  - name: Home-Socks
    type: socks5
    server: 5.6.7.8
    port: 1080
    username: su
    password: sp
"""
    result = parse_text(text)
    assert result.count == 2
    assert result.nodes[0].outbound["type"] == "http"
    assert result.nodes[0].outbound["tls"]["insecure"] is True
    assert result.nodes[1].outbound["type"] == "socks"
    assert result.nodes[1].outbound["version"] == "5"
