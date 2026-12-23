import pytest

from app.generator import ConfigError, generate_config, generate_pool_router_config
import json
import subprocess
from pathlib import Path

from app.models import PoolMember, PortMapping, ProxyNode, ProxyPool, RelayListener, RelayRoute, TlsProfile
from app.relay import generate_reality_keypair, generate_ss2022_key, generate_tls_keypair


def make_node(tag="node-vless-a"):
    outbound = {
        "type": "vless",
        "tag": tag,
        "server": "example.com",
        "server_port": 443,
        "uuid": "00000000-0000-0000-0000-000000000000",
    }
    return ProxyNode(
        tag=tag,
        name="Node",
        type="vless",
        server="example.com",
        server_port=443,
        outbound=outbound,
    )


def test_generate_config_binds_port_to_outbound():
    node = make_node()
    config = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})
    assert config["inbounds"][0]["tag"] == "port-8001"
    assert config["inbounds"][0]["type"] == "mixed"
    assert config["route"]["rules"][0] == {"ip_cidr": ["::/0"], "action": "reject"}
    port_rules = [r for r in config["route"]["rules"] if r.get("inbound") == ["port-8001"]]
    assert port_rules[0]["action"] == "sniff"
    assert port_rules[1]["outbound"] == node.tag
    assert config["dns"]["strategy"] == "ipv4_only"
    assert {"type": "direct", "tag": "direct", "connect_timeout": "8s", "tcp_keep_alive": "30s", "tcp_keep_alive_interval": "10s"} in config["outbounds"]


def test_generate_config_uses_current_runtime_addresses(monkeypatch):
    monkeypatch.setattr("app.generator.current_proxy_listen_host", lambda: "0.0.0.0")
    monkeypatch.setattr("app.generator.current_clash_api_addr", lambda: "127.0.0.1:10000")
    monkeypatch.setattr("app.generator.current_domain_resolve_strategy", lambda: "ipv4_only")
    node = make_node()

    config = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})

    assert config["inbounds"][0]["listen"] == "0.0.0.0"
    assert config["experimental"]["clash_api"]["external_controller"] == "127.0.0.1:10000"
    assert config["route"]["rules"][0] == {"ip_cidr": ["::/0"], "action": "reject"}
    port_rules = [r for r in config["route"]["rules"] if r.get("inbound") == ["port-8001"]]
    assert port_rules[0]["action"] == "sniff"
    assert port_rules[1]["action"] == "resolve"
    assert port_rules[1]["strategy"] == "ipv4_only"
    assert port_rules[2]["outbound"] == node.tag


def test_generate_config_rejects_missing_node():
    with pytest.raises(ConfigError):
        generate_config([], {"8001": PortMapping(node_tag="missing")})


def test_generate_config_rejects_invalid_port():
    node = make_node()
    with pytest.raises(ConfigError):
        generate_config([node], {"80": PortMapping(node_tag=node.tag)})


def test_generate_temp_config_can_disable_clash_api():
    node = make_node()
    config = generate_config(
        [node],
        {"19001": PortMapping(node_tag=node.tag)},
        include_clash_api=False,
    )
    assert "experimental" not in config
    assert config["inbounds"][0]["listen_port"] == 19001


def test_generate_config_allows_explicit_listen_host_override(monkeypatch):
    monkeypatch.setattr("app.generator.current_proxy_listen_host", lambda: "0.0.0.0")
    node = make_node()

    config = generate_config(
        [node],
        {"19001": PortMapping(node_tag=node.tag)},
        include_clash_api=False,
        listen_host="127.0.0.1",
    )
    assert config["inbounds"][0]["listen"] == "127.0.0.1"


def test_generate_config_enables_sniffing():
    node = make_node()
    config = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})
    inbound = config["inbounds"][0]
    assert "sniff" not in inbound
    assert "sniff_override_destination" not in inbound
    assert "sniff_timeout" not in inbound
    port_rules = [r for r in config["route"]["rules"] if r.get("inbound") == ["port-8001"]]
    assert port_rules[0]["action"] == "sniff"


def test_generate_config_includes_dns_config(monkeypatch):
    monkeypatch.setattr("app.generator.current_domain_resolve_strategy", lambda: "ipv4_only")
    node = make_node()
    config = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})
    dns = config["dns"]
    assert len(dns["servers"]) == 1
    assert dns["servers"][0]["tag"] == "dns_direct"
    assert dns["servers"][0]["type"] == "local"
    assert dns["strategy"] == "ipv4_only"
    assert config["route"]["default_domain_resolver"] == "dns_direct"


def test_generate_config_adds_tcp_fast_open_but_not_multiplex_by_default():
    node = make_node()
    config = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})
    outbound = [o for o in config["outbounds"] if o["tag"] == node.tag][0]
    assert outbound["tcp_fast_open"] is True
    assert "multiplex" not in outbound


def test_generate_config_does_not_add_unsupported_tcp_fast_open_to_anytls():
    node = ProxyNode(
        tag="node-anytls-a",
        name="AnyTLS",
        type="anytls",
        server="node.example.com",
        server_port=443,
        outbound={
            "type": "anytls",
            "tag": "node-anytls-a",
            "server": "node.example.com",
            "server_port": 443,
            "password": "secret",
            "tls": {"enabled": True, "server_name": "cdn.example.com"},
        },
    )

    config = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})

    outbound = [item for item in config["outbounds"] if item["tag"] == node.tag][0]
    assert "tcp_fast_open" not in outbound


def test_generate_config_preserves_existing_multiplex():
    node = make_node()
    node.outbound["multiplex"] = {
        "enabled": True,
        "protocol": "h2mux",
        "max_streams": 16,
    }
    config = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})
    outbound = [o for o in config["outbounds"] if o["tag"] == node.tag][0]
    assert outbound["tcp_fast_open"] is True
    assert outbound["multiplex"]["enabled"] is True
    assert outbound["multiplex"]["protocol"] == "h2mux"
    assert outbound["multiplex"]["max_streams"] == 16


def test_generate_router_mode_creates_internal_fixed_and_pool_member_inbounds():
    first = make_node("node-a")
    second = make_node("node-b")
    pool = ProxyPool(
        id="pool-ai",
        name="AI",
        listen_port=8201,
        members=[PoolMember(node_tag=first.tag), PoolMember(node_tag=second.tag, weight=3)],
    )

    config = generate_config(
        [first, second], {"8001": PortMapping(node_tag=first.tag)}, pools=[pool], router_mode=True
    )

    assert {item["listen"] for item in config["inbounds"]} == {"127.0.0.1"}
    assert {item["tag"] for item in config["inbounds"]} == {
        "port-8001", "pool-member-pool-ai-node-a", "pool-member-pool-ai-node-b"
    }
    assert all(item["listen_port"] >= 18000 for item in config["inbounds"])


def test_generate_pool_router_config_keeps_fixed_routes_and_weights(monkeypatch):
    monkeypatch.setattr("app.generator.current_proxy_listen_host", lambda: "0.0.0.0")
    first = make_node("node-a")
    second = make_node("node-b")
    pool = ProxyPool(
        id="pool-ai", name="AI", listen_port=8201,
        members=[PoolMember(node_tag=first.tag), PoolMember(node_tag=second.tag, weight=3)],
    )

    config = generate_pool_router_config({"8001": PortMapping(node_tag=first.tag)}, [pool])

    listeners = {item["id"]: item for item in config["listeners"]}
    assert listeners["port-8001"]["listen"] == "0.0.0.0:8001"
    assert listeners["pool-pool-ai"]["policy"] == "weighted_round_robin"
    assert [item["weight"] for item in listeners["pool-pool-ai"]["backends"]] == [1, 3]


def test_generate_config_rejects_pool_port_collision():
    node = make_node()
    pool = ProxyPool(id="pool-a", name="A", listen_port=8001, members=[PoolMember(node_tag=node.tag)])

    with pytest.raises(ConfigError, match="already assigned"):
        generate_config([node], {"8001": PortMapping(node_tag=node.tag)}, pools=[pool], router_mode=True)

def test_generate_relay_config_supports_acme_114_fallback_113_http_protection_and_pool_reservation():
    http_node = ProxyNode(
        tag="http-us",
        name="US-Home",
        type="http",
        server="1.2.3.4",
        server_port=8080,
        outbound={"type": "http", "tag": "http-us", "server": "1.2.3.4", "server_port": 8080, "username": "u", "password": "p"},
    )
    pool = ProxyPool(id="p1", name="P1", listen_port=8201, members=[PoolMember(node_tag="http-us")])
    tls = TlsProfile(id="t1", name="CF", mode="acme_cloudflare", domain="r.example.com", cloudflare_api_token="tok-123")
    hy2 = RelayListener(id="l-hy2", name="HY2", protocol="hysteria2", listen_port=18000, tls_mode="tls", tls_profile_id="t1")
    r_direct = RelayRoute(id="r1", name="Direct", listener_id="l-hy2", auth_user="u_r1", password="p1", target_type="direct")
    r_http = RelayRoute(id="r2", name="HTTP", listener_id="l-hy2", auth_user="u_r2", password="p2", target_type="node", target_node_tag="http-us")
    r_pool = RelayRoute(id="r3", name="Pool", listener_id="l-hy2", auth_user="u_r3", password="p3", target_type="pool", target_pool_id="p1")

    cfg14 = generate_config(
        [http_node],
        {},
        pools=[pool],
        tls_profiles=[tls],
        relay_listeners=[hy2],
        relay_routes=[r_direct, r_http, r_pool],
        sing_box_version="1.14.8",
        router_mode=True,
    )
    assert cfg14["certificate_providers"][0]["tag"] == "cert-t1"
    hy2_in = [i for i in cfg14["inbounds"] if i["tag"] == "relay-in-l-hy2"][0]
    assert hy2_in["tls"]["certificate_provider"] == "cert-t1"
    # Pool member internal port must skip 18000 because l-hy2 owns 18000!
    pool_member = [i for i in cfg14["inbounds"] if i["tag"].startswith("pool-member-")][0]
    assert pool_member["listen_port"] != 18000
    assert any(r.get("action") == "hijack-dns" and r.get("auth_user") == ["u_r2"] for r in cfg14["route"]["rules"])
    assert any(r.get("action") == "reject" and r.get("port") == 443 and r.get("auth_user") == ["u_r3"] for r in cfg14["route"]["rules"])
    assert cfg14["dns"]["final"] == "dns_remote"

    cfg13 = generate_config(
        [http_node],
        {},
        tls_profiles=[tls],
        relay_listeners=[hy2],
        relay_routes=[r_direct],
        sing_box_version="1.13.14",
    )
    assert "certificate_providers" not in cfg13
    assert cfg13["inbounds"][0]["tls"]["acme"]["dns01_challenge"]["provider"] == "cloudflare"


@pytest.mark.skipif(not Path("bin/sing-box.exe").exists(), reason="sing-box binary not present")
def test_generated_all_protocol_relay_config_passes_real_sing_box_check(tmp_path):
    sb = Path("bin/sing-box.exe")
    priv, pub = generate_reality_keypair(sb)
    cert_pem, key_pem, _ = generate_tls_keypair(sb, "localhost")
    http_node = ProxyNode(tag="http-us", name="US-Home", type="http", server="1.2.3.4", server_port=8080, outbound={"type": "http", "server": "1.2.3.4", "server_port": 8080, "tag": "http-us"})
    socks_node = ProxyNode(tag="socks-jp", name="JP-Socks", type="socks", server="5.6.7.8", server_port=1080, outbound={"type": "socks", "server": "5.6.7.8", "server_port": 1080, "version": "5", "tag": "socks-jp"})
    pool = ProxyPool(id="pool1", name="P1", listen_port=8201, members=[PoolMember(node_tag="socks-jp")])
    tls_self = TlsProfile(id="ts", name="Self", mode="self_signed", domain="localhost", cert_pem=cert_pem, key_pem=key_pem)
    tls_acme = TlsProfile(id="ta", name="CF", mode="acme_cloudflare", domain="relay.example.com", cloudflare_api_token="cf-token")
    ss_master = generate_ss2022_key("2022-blake3-aes-128-gcm")

    listeners = [
        RelayListener(id="l1", name="V", protocol="vless", listen_port=18443, tls_mode="reality", reality_private_key=priv, reality_public_key=pub, reality_short_ids=["1a2b3c4d"]),
        RelayListener(id="l2", name="H", protocol="hysteria2", listen_port=18444, tls_mode="tls", tls_profile_id="ta"),
        RelayListener(id="l3", name="T", protocol="tuic", listen_port=18445, tls_mode="tls", tls_profile_id="ta"),
        RelayListener(id="l4", name="A", protocol="anytls", listen_port=18446, tls_mode="tls", tls_profile_id="ts"),
        RelayListener(id="l5", name="S2", protocol="shadowsocks", listen_port=18447, tls_mode="none", ss_method="2022-blake3-aes-128-gcm", ss_server_password=ss_master),
        RelayListener(id="l6", name="SL", protocol="shadowsocks", listen_port=18448, tls_mode="none", ss_method="aes-256-gcm"),
        RelayListener(id="l7", name="VM", protocol="vmess", listen_port=18449, tls_mode="none", transport_type="ws"),
        RelayListener(id="l8", name="TR", protocol="trojan", listen_port=18450, tls_mode="tls", tls_profile_id="ts"),
    ]
    routes = [
        RelayRoute(id="r1", name="D", listener_id="l1", auth_user="u_1", uuid="11111111-1111-4111-8111-111111111111", target_type="direct"),
        RelayRoute(id="r2", name="N", listener_id="l1", auth_user="u_2", uuid="22222222-2222-4222-8222-222222222222", target_type="node", target_node_tag="http-us"),
        RelayRoute(id="r3", name="S", listener_id="l2", auth_user="u_3", password="pw3", target_type="selector", selector_node_tags=["http-us", "socks-jp"], selector_include_direct=True, selector_default_tag="direct"),
        RelayRoute(id="r4", name="P", listener_id="l3", auth_user="u_4", uuid="33333333-3333-4333-8333-333333333333", password="pw4", target_type="pool", target_pool_id="pool1"),
        RelayRoute(id="r5", name="A", listener_id="l4", auth_user="u_5", password="pw5", target_type="direct"),
        RelayRoute(id="r6", name="S2", listener_id="l5", auth_user="u_6", password=generate_ss2022_key("2022-blake3-aes-128-gcm"), target_type="node", target_node_tag="socks-jp"),
        RelayRoute(id="r7", name="SL", listener_id="l6", auth_user="u_7", password="legacy-password", target_type="node", target_node_tag="http-us"),
        RelayRoute(id="r8", name="VM", listener_id="l7", auth_user="u_8", uuid="44444444-4444-4444-8444-444444444444", target_type="direct"),
        RelayRoute(id="r9", name="TR", listener_id="l8", auth_user="u_9", password="pw9", target_type="direct"),
    ]
    cfg = generate_config(
        [http_node, socks_node], {}, pools=[pool], tls_profiles=[tls_self, tls_acme],
        relay_listeners=listeners, relay_routes=routes, router_mode=True, log_path=tmp_path / "sb.log",
    )
    cfg_path = tmp_path / "relay.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    proc = subprocess.run(
        [str(sb), "check", "-c", str(cfg_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_relay_protocol_alpn_tuning_dns_and_no_udp_tfo():
    tuic_node = ProxyNode(
        tag="node-tuic-1",
        name="TUIC-Exit",
        type="tuic",
        server="tuic.example.com",
        server_port=443,
        outbound={
            "type": "tuic",
            "tag": "node-tuic-1",
            "server": "tuic.example.com",
            "server_port": 443,
            "uuid": "11111111-1111-4111-8111-111111111111",
            "password": "pw",
            "tls": {"enabled": True, "server_name": "www.bing.com"},
        },
    )
    hy2_node = ProxyNode(
        tag="node-hy2-1",
        name="HY2-Exit",
        type="hysteria2",
        server="hy2.example.com",
        server_port=443,
        outbound={
            "type": "hysteria2",
            "tag": "node-hy2-1",
            "server": "hy2.example.com",
            "server_port": 443,
            "password": "pw",
            "tls": {"enabled": True, "server_name": "www.bing.com"},
        },
    )
    anytls_node = ProxyNode(
        tag="node-anytls-1",
        name="AnyTLS-Exit",
        type="anytls",
        server="anytls.example.com",
        server_port=443,
        outbound={
            "type": "anytls",
            "tag": "node-anytls-1",
            "server": "anytls.example.com",
            "server_port": 443,
            "password": "pw",
            "tls": {"enabled": True, "server_name": "www.bing.com"},
        },
    )
    tls_self = TlsProfile(id="ts", name="Self", mode="self_signed", domain="localhost", cert_pem="CERT", key_pem="KEY")
    listeners = [
        RelayListener(id="lt", name="TUIC", protocol="tuic", listen_port=28001, tls_mode="tls", tls_profile_id="ts"),
        RelayListener(id="lh", name="HY2", protocol="hysteria2", listen_port=28002, tls_mode="tls", tls_profile_id="ts"),
        RelayListener(id="la", name="AnyTLS", protocol="anytls", listen_port=28003, tls_mode="tls", tls_profile_id="ts"),
        RelayListener(id="lv", name="VLESS", protocol="vless", listen_port=28004, tls_mode="reality", reality_private_key="priv", reality_public_key="pub", reality_short_ids=["abcd1234"]),
    ]
    routes = [
        RelayRoute(id="rt", name="T", listener_id="lt", auth_user="u_t", uuid="11111111-1111-4111-8111-111111111111", password="p", target_type="node", target_node_tag="node-tuic-1"),
        RelayRoute(id="rh", name="H", listener_id="lh", auth_user="u_h", password="p", target_type="node", target_node_tag="node-hy2-1"),
        RelayRoute(id="ra", name="A", listener_id="la", auth_user="u_a", password="p", target_type="node", target_node_tag="node-anytls-1"),
        RelayRoute(id="rv", name="V", listener_id="lv", auth_user="u_v", uuid="22222222-2222-4222-8222-222222222222", target_type="direct"),
    ]
    cfg = generate_config(
        [tuic_node, hy2_node, anytls_node],
        {},
        tls_profiles=[tls_self],
        relay_listeners=listeners,
        relay_routes=routes,
    )
    inbounds = {item["tag"]: item for item in cfg["inbounds"]}
    assert inbounds["relay-in-lt"]["tls"]["alpn"] == ["h3"]
    assert inbounds["relay-in-lt"]["tls"]["min_version"] == "1.3"
    assert inbounds["relay-in-lt"]["auth_timeout"] == "5s"
    assert inbounds["relay-in-lt"]["heartbeat"] == "10s"
    assert inbounds["relay-in-lh"]["tls"]["alpn"] == ["h3"]
    assert inbounds["relay-in-lh"]["tls"]["min_version"] == "1.3"
    assert inbounds["relay-in-lh"]["ignore_client_bandwidth"] is False
    assert "up_mbps" not in inbounds["relay-in-lh"]
    assert "down_mbps" not in inbounds["relay-in-lh"]
    assert inbounds["relay-in-la"]["tls"]["alpn"] == ["h2", "http/1.1"]
    assert inbounds["relay-in-la"]["tls"]["min_version"] == "1.3"
    assert inbounds["relay-in-la"]["padding_scheme"]
    assert inbounds["relay-in-lv"]["tls"]["reality"]["max_time_difference"] == "2m"
    assert "min_version" not in inbounds["relay-in-lv"]["tls"]

    outbounds = {item["tag"]: item for item in cfg["outbounds"]}
    assert "tcp_fast_open" not in outbounds["node-tuic-1"]
    assert outbounds["node-tuic-1"]["tls"]["alpn"] == ["h3"]
    assert outbounds["node-tuic-1"]["heartbeat"] == "10s"
    assert "tcp_fast_open" not in outbounds["node-hy2-1"]
    assert outbounds["node-hy2-1"]["tls"]["alpn"] == ["h3"]
    assert "tcp_fast_open" not in outbounds["node-anytls-1"]
    assert outbounds["node-anytls-1"]["min_idle_session"] == 3
    assert outbounds["node-anytls-1"]["tls"]["alpn"] == ["h2", "http/1.1"]

    # Pure relay routes must not stall behind sniff rules
    assert not any(r.get("action") == "sniff" for r in cfg["route"]["rules"])
    # Default IPv4-only: DNS ipv4_only + fast reject on ::/0 literals; auto_detect_interface omitted
    assert cfg["dns"]["strategy"] == "ipv4_only"
    assert cfg["route"]["rules"][0] == {"ip_cidr": ["::/0"], "action": "reject"}
    assert cfg["route"]["default_domain_resolver"] == "dns_direct"
    assert "auto_detect_interface" not in cfg["route"]


def test_generate_config_allows_opting_back_into_ipv6_via_prefer_ipv4(monkeypatch):
    monkeypatch.setattr("app.generator.current_domain_resolve_strategy", lambda: "prefer_ipv4")
    node = make_node()
    cfg = generate_config([node], {"8001": PortMapping(node_tag=node.tag)})
    assert cfg["dns"]["strategy"] == "prefer_ipv4"
    assert not any(r.get("ip_cidr") == ["::/0"] and r.get("action") == "reject" for r in cfg["route"]["rules"])
