import asyncio
import base64
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest
import yaml

from app import api as api_module
from app.api import create_app
from app.models import AppState, EngineStatus, GeoIpResult, LatencyResult, PoolMember, ProxyPool
from app.routes import relay as relay_routes_module
from app.store import StateStore


class DummyRelayEngine:
    def __init__(self, binary_path: Path | None = None):
        self.running = False
        self.started_configs: list[Path] = []
        self._binary = binary_path or Path("bin/sing-box.exe")

    def status(self):
        return EngineStatus(running=self.running, pid=5678 if self.running else None)

    def binary_path(self):
        return self._binary

    def _binary_version(self, path):
        return "1.14.8"

    def managed_pids(self):
        return {5678} if self.running else set()

    async def ensure_binary(self):
        return self._binary

    async def start(self, config_path):
        self.started_configs.append(config_path)
        self.running = True

    async def stop(self, config_path=None):
        self.running = False


@pytest.fixture(autouse=True)
def mock_relay_keygen_and_router(monkeypatch):
    async def _no_spawn_start(self, config_path=None):
        return None

    async def _no_spawn_stop(self):
        return None

    async def _fake_router_status(self):
        return {"listeners": [{"listen": "127.0.0.1:8201"}], "failed_listeners": []}

    monkeypatch.setattr(api_module.PoolRouterManager, "start", _no_spawn_start)
    monkeypatch.setattr(api_module.PoolRouterManager, "stop", _no_spawn_stop)
    monkeypatch.setattr(api_module.PoolRouterManager, "status", _fake_router_status)
    monkeypatch.setattr(api_module, "_listening_local_ports", lambda ports: list(ports))
    monkeypatch.setattr(relay_routes_module, "generate_reality_keypair", lambda binary: ("priv_key_val", "pub_key_val"))
    monkeypatch.setattr(
        relay_routes_module,
        "generate_tls_keypair",
        lambda binary, domain="localhost", months=120: (
            "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
            "-----BEGIN PRIVATE KEY-----\nMIGH\n-----END PRIVATE KEY-----\n",
            "AA:BB:CC:DD",
        ),
    )


def test_relay_crud_redaction_port_conflicts_and_ss2022_exports(tmp_path):
    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    # 1. Import raw HTTP + SOCKS5 nodes
    imp = client.post(
        "/api/import",
        json={"text": "1.2.3.4:8080:hu:hp#US-Home", "raw_proxy_protocol": "http"},
    )
    assert imp.status_code == 200
    http_tag = imp.json()["nodes"][0]["tag"]
    assert imp.json()["nodes"][0]["type"] == "http"

    # 2. Create ACME Cloudflare & Self-Signed TLS profiles and verify redaction
    acme = client.post(
        "/api/relay/tls-profiles",
        json={
            "name": "CF-Domain",
            "mode": "acme_cloudflare",
            "domain": "relay.example.com",
            "cloudflare_api_token": "cf_secret_token_abcd1234",
            "acme_email": "ops@example.com",
        },
    )
    assert acme.status_code == 200
    acme_prof = acme.json()["profile"]
    assert acme_prof["has_token"] is True
    assert acme_prof["cloudflare_api_token_masked"] == "****1234"
    assert "cloudflare_api_token" not in acme_prof

    self_tls = client.post(
        "/api/relay/tls-profiles",
        json={"name": "Self-Signed", "mode": "self_signed", "domain": "localhost"},
    )
    assert self_tls.status_code == 200
    self_prof = self_tls.json()["profile"]
    assert self_prof["has_key_pem"] is True
    assert "key_pem" not in self_prof

    # 3. Create VLESS Reality + Hysteria2 ACME + SS-2022 + Legacy SS listeners
    l_vless = client.post(
        "/api/relay/listeners",
        json={"name": "VLESS-R", "protocol": "vless", "listen_port": 18443},
    )
    assert l_vless.status_code == 200
    vless_data = l_vless.json()["listener"]
    assert vless_data["reality_public_key"] == "pub_key_val"
    assert vless_data["has_reality_private_key"] is True
    assert "reality_private_key" not in vless_data

    # Port conflict check: local assign cannot steal relay listener port 18443!
    bad_assign = client.put("/api/assign", json={"mappings": {"18443": http_tag}})
    assert bad_assign.status_code == 409

    l_hy2 = client.post(
        "/api/relay/listeners",
        json={"name": "HY2", "protocol": "hysteria2", "listen_port": 18444, "tls_mode": "tls", "tls_profile_id": self_prof["id"]},
    )
    assert l_hy2.status_code == 200

    # Deleting TLS profile still referenced by HY2 must fail 409
    del_tls_busy = client.delete(f"/api/relay/tls-profiles/{self_prof['id']}")
    assert del_tls_busy.status_code == 409

    l_ss22 = client.post(
        "/api/relay/listeners",
        json={"name": "SS22", "protocol": "shadowsocks", "listen_port": 18447, "ss_method": "2022-blake3-aes-128-gcm"},
    )
    assert l_ss22.status_code == 200
    assert l_ss22.json()["listener"]["has_ss_server_password"] is True
    assert "ss_server_password" not in l_ss22.json()["listener"]

    l_ss_legacy = client.post(
        "/api/relay/listeners",
        json={"name": "SS-Old", "protocol": "shadowsocks", "listen_port": 18448, "ss_method": "aes-256-gcm"},
    )
    assert l_ss_legacy.status_code == 200
    assert l_ss_legacy.json()["listener"]["effective_single_user"] is True

    # 4. Bind routes (Direct, HTTP Node, Legacy SS single-user guard, SS-2022)
    r_direct = client.post(
        "/api/relay/routes",
        json={"name": "VPS-Direct", "listener_id": vless_data["id"], "target_type": "direct"},
    )
    assert r_direct.status_code == 200

    r_http = client.post(
        "/api/relay/routes",
        json={
            "name": "US-Home-HTTP",
            "listener_id": l_hy2.json()["listener"]["id"],
            "target_type": "node",
            "target_node_tag": http_tag,
        },
    )
    assert r_http.status_code == 200
    assert r_http.json()["route"]["http_udp_protected"] is True
    assert "insecure=1" in r_http.json()["route"]["share_uri"]

    r_ss22 = client.post(
        "/api/relay/routes",
        json={"name": "SS22-Direct", "listener_id": l_ss22.json()["listener"]["id"], "target_type": "direct"},
    )
    assert r_ss22.status_code == 200
    ss_uri = r_ss22.json()["route"]["share_uri"]
    b64_cred = ss_uri.split("ss://", 1)[1].split("@", 1)[0]
    pad = "=" * (-len(b64_cred) % 4)
    decoded_cred = base64.urlsafe_b64decode(b64_cred + pad).decode("utf-8")
    # Format MUST be method:server_psk:user_psk
    assert decoded_cred.count(":") == 2

    # Legacy SS single-user rejects 2nd route with 409
    r_old_1 = client.post(
        "/api/relay/routes",
        json={"name": "Old-1", "listener_id": l_ss_legacy.json()["listener"]["id"], "target_type": "direct"},
    )
    assert r_old_1.status_code == 200
    r_old_2 = client.post(
        "/api/relay/routes",
        json={"name": "Old-2", "listener_id": l_ss_legacy.json()["listener"]["id"], "target_type": "direct"},
    )
    assert r_old_2.status_code == 409

    # 5. Apply in Relay-only mode (no local port mappings!)
    applied = client.post("/api/relay/apply")
    assert applied.status_code == 200
    assert applied.json()["engine"]["running"] is True
    assert applied.json()["engine"]["relay_listener_count"] == 4
    assert applied.json()["engine"]["relay_route_count"] == 4
    assert set(applied.json()["engine"]["expected_udp_ports"]) == {18444, 18447, 18448}

    # 6. Deleting HTTP node disables referencing route safely
    deleted_node = client.post("/api/nodes/delete", json={"node_tags": [http_tag]})
    assert deleted_node.status_code == 200
    routes_after = {r["name"]: r for r in client.get("/api/relay/routes").json()["routes"]}
    assert routes_after["US-Home-HTTP"]["enabled"] is False


def test_relay_selector_hot_switch_pool_guard_and_subscription_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("PPM_ADMIN_KEY", "secret-admin-key")
    monkeypatch.setattr(api_module.PoolRouterManager, "available", lambda self: True)

    clash_calls = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def put(self, url, json=None):
            clash_calls.append((url, json))
            return httpx.Response(204, request=httpx.Request("PUT", url))

    monkeypatch.setattr(relay_routes_module.httpx, "AsyncClient", FakeAsyncClient)

    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    # Admin API requires login cookie
    assert client.get("/api/relay/routes").status_code == 401
    assert client.post("/api/auth/login", json={"key": "secret-admin-key"}).status_code == 200

    # Import nodes + create pool
    imp = client.post(
        "/api/import",
        json={"text": "1.2.3.4:8080:u:p#HTTP-1\nsocks5://u:p@5.6.7.8:1080#SOCKS-2"},
    )
    tags = [n["tag"] for n in imp.json()["nodes"]]
    pool_res = client.post(
        "/api/pools",
        json={"name": "PoolRelay", "listen_port": 8201, "members": [{"node_tag": tags[1]}]},
    )
    assert pool_res.status_code == 200
    pool_id = pool_res.json()["pool"]["id"]

    l_vless = client.post(
        "/api/relay/listeners",
        json={"name": "VLESS", "protocol": "vless", "listen_port": 18443},
    ).json()["listener"]

    r_sel = client.post(
        "/api/relay/routes",
        json={
            "name": "Multi-Exit",
            "listener_id": l_vless["id"],
            "target_type": "selector",
            "selector_node_tags": tags,
            "selector_include_direct": True,
            "selector_default_tag": "direct",
        },
    )
    assert r_sel.status_code == 200
    sel_id = r_sel.json()["route"]["id"]

    r_pool = client.post(
        "/api/relay/routes",
        json={
            "name": "Via-Pool",
            "listener_id": l_vless["id"],
            "target_type": "pool",
            "target_pool_id": pool_id,
        },
    )
    assert r_pool.status_code == 200

    # Pool deletion & disable blocked while Relay route points to it
    assert client.delete(f"/api/pools/{pool_id}").status_code == 409
    assert client.patch(f"/api/pools/{pool_id}/enabled", json={"enabled": False}).status_code == 409

    # Apply engine then hot-switch selector without restart
    assert client.post("/api/relay/apply").status_code == 200
    switched = client.post(f"/api/relay/routes/{sel_id}/switch-exit", json={"target_tag": tags[0]})
    assert switched.status_code == 200
    assert switched.json()["switched_live"] is True
    assert switched.json()["route"]["active_exit_tag"] == tags[0]
    assert len(clash_calls) == 1 and clash_calls[0][1] == {"name": tags[0]}

    # Check-exit end-to-end verification route
    async def fake_test_temp(nodes, **kwargs):
        return {nodes[0].tag: LatencyResult(alive=True, delay=42, exit_ip="203.0.113.55")}

    async def fake_lookup_geoip(ip, state, **kwargs):
        return GeoIpResult(ip=ip, country="United States", country_code="US")

    monkeypatch.setattr(relay_routes_module, "test_nodes_with_temporary_engine", fake_test_temp)
    monkeypatch.setattr(api_module, "lookup_geoip", fake_lookup_geoip)
    checked = client.post(f"/api/relay/routes/{sel_id}/check-exit")
    assert checked.status_code == 200
    assert checked.json()["alive"] is True
    assert checked.json()["delay"] == 42
    assert checked.json()["exit_ip"] == "203.0.113.55"

    # Export formats & unauthenticated token-only subscription endpoint
    sub_info = client.get("/api/relay/subscription-info").json()
    token = sub_info["token"]

    anon = TestClient(app)  # NO admin session cookie!
    assert anon.get("/api/relay/subscribe/wrong-token").status_code == 403

    b64_resp = anon.get(f"/api/relay/subscribe/{token}?format=base64")
    assert b64_resp.status_code == 200
    decoded_links = base64.b64decode(b64_resp.text).decode("utf-8").splitlines()
    assert len(decoded_links) == 2

    clash_resp = anon.get(f"/api/relay/subscribe/{token}?format=clash")
    assert clash_resp.status_code == 200
    clash_doc = yaml.safe_load(clash_resp.text)
    assert len(clash_doc["proxies"]) == 2

    sb_resp = anon.get(f"/api/relay/subscribe/{token}?format=singbox")
    assert sb_resp.status_code == 200
    assert len(sb_resp.json()["outbounds"]) >= 3

    # Rotate token invalidates old token immediately
    rotated = client.post("/api/relay/subscription-token/rotate").json()
    assert rotated["token"] != token
    assert anon.get(f"/api/relay/subscribe/{token}").status_code == 403
    assert anon.get(f"/api/relay/subscribe/{rotated['token']}").status_code == 200


def test_relay_suggest_port_listener_status_x_forwarded_proto_and_router_tick(tmp_path, monkeypatch):
    monkeypatch.setattr(api_module.PoolRouterManager, "available", lambda self: True)
    started = []

    async def record_start(self, config_path=None):
        started.append(config_path)

    monkeypatch.setattr(api_module.PoolRouterManager, "start", record_start)

    # Simulate 8443 held by foreign service (e.g. 1Panel) and 8444 held UDP-only
    monkeypatch.setattr(api_module, "_can_bind_tcp_port", lambda port: port != 8443)
    monkeypatch.setattr(api_module, "_can_bind_udp_port", lambda port: port != 8444)

    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    # suggest-port skips TCP 8443 + UDP 8444 for shadowsocks (TCP+UDP), returns 8445
    sug_ss = client.get("/api/relay/suggest-port", params={"protocol": "shadowsocks", "start_port": 8443})
    assert sug_ss.status_code == 200
    assert sug_ss.json()["port"] == 8445

    # suggest-port for hysteria2 (UDP only) skips UDP 8444 and can take free UDP 8443
    sug_hy2 = client.get("/api/relay/suggest-port", params={"protocol": "hysteria2", "start_port": 8443})
    assert sug_hy2.status_code == 200
    assert sug_hy2.json()["port"] == 8443

    # suggest-port for vless (TCP only) skips TCP 8443 and takes 8444
    sug_vless = client.get("/api/relay/suggest-port", params={"protocol": "vless", "start_port": 8443})
    assert sug_vless.status_code == 200
    assert sug_vless.json()["port"] == 8444

    # Create listener with 0 routes, engine started via other route -> idle listener must NOT report "已接管"
    l_idle = client.post(
        "/api/relay/listeners",
        json={"name": "Idle-VLESS", "protocol": "vless", "listen_port": 8445},
    )
    assert l_idle.status_code == 200
    l_active = client.post(
        "/api/relay/listeners",
        json={"name": "Active-VLESS", "protocol": "vless", "listen_port": 8446},
    )
    assert l_active.status_code == 200
    client.post(
        "/api/relay/routes",
        json={"name": "Direct-Only", "listener_id": l_active.json()["listener"]["id"], "target_type": "direct"},
    )
    assert client.post("/api/relay/apply").status_code == 200

    # router_runtime_tick in Relay-only mode must NOT attempt to spawn pool-router
    asyncio.run(app.state.proxy_pool_router_tick())
    assert started == []

    listeners = {item["name"]: item for item in client.get("/api/relay/listeners").json()["listeners"]}
    assert listeners["Idle-VLESS"]["port_status"]["label"] == "待挂载节点"
    assert listeners["Active-VLESS"]["port_status"]["label"] == "运行中"

    # Reverse-proxy X-Forwarded-Proto & X-Forwarded-Host honored in subscription URLs
    sub_info = client.get(
        "/api/relay/subscription-info",
        headers={"x-forwarded-proto": "https", "x-forwarded-host": "proxypool.example.com"},
    )
    assert sub_info.status_code == 200
    assert sub_info.json()["urls"]["clash"].startswith("https://proxypool.example.com/api/relay/subscribe/")


def test_router_runtime_tick_stops_idle_router_and_respects_restart_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(api_module.PoolRouterManager, "available", lambda self: True)
    router_running = True
    stop_calls = 0

    async def fake_stop(self):
        nonlocal router_running, stop_calls
        router_running = False
        stop_calls += 1

    async def fake_refresh_payload(self):
        return {"available": True, "running": router_running, "pid": 999 if router_running else None, "last_error": None}

    def fake_payload(self):
        return {"available": True, "running": router_running, "pid": 999 if router_running else None, "last_error": None}

    monkeypatch.setattr(api_module.PoolRouterManager, "stop", fake_stop)
    monkeypatch.setattr(api_module.PoolRouterManager, "refresh_runtime_payload", fake_refresh_payload)
    monkeypatch.setattr(api_module.PoolRouterManager, "payload", fake_payload)

    class SlowStartEngine(DummyRelayEngine):
        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def start(self, config_path):
            self.entered.set()
            await self.release.wait()
            await super().start(config_path)

    store = StateStore(tmp_path / "assignments.json")
    engine = SlowStartEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    l_vless = client.post(
        "/api/relay/listeners",
        json={"name": "LockTest", "protocol": "vless", "listen_port": 18449},
    ).json()["listener"]
    client.post(
        "/api/relay/routes",
        json={"name": "Direct", "listener_id": l_vless["id"], "target_type": "direct"},
    )

    async def exercise_concurrency():
        nonlocal router_running, stop_calls
        engine_task = asyncio.create_task(client_async_start(app))
        await engine.entered.wait()
        # Reset after restart_runtime()'s pre-start pool_router.stop() call
        router_running = True
        stop_calls = 0
        # Tick during locked restart must NOT stop pool router concurrently
        await app.state.proxy_pool_router_tick()
        assert stop_calls == 0
        assert router_running is True
        engine.release.set()
        await engine_task

    async def client_async_start(target_app):
        # Invoke route handler via ASGI lifespan/router or directly via AsyncClient
        transport = httpx.ASGITransport(app=target_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            resp = await ac.post("/api/relay/apply")
            assert resp.status_code == 200

    asyncio.run(exercise_concurrency())
    # Wait: after /api/relay/apply finishes, router_running was set False by pool_router.stop() during restart!
    # Now simulate stale router_running=True in Relay-only mode -> tick MUST stop idle router cleanly!
    router_running = True
    stop_calls = 0
    asyncio.run(app.state.proxy_pool_router_tick())
    assert stop_calls == 1
    assert router_running is False


def test_bootstrap_endpoint_gzip_and_static_cache_headers(tmp_path):
    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    client.post(
        "/api/relay/listeners",
        json={"name": "Boot-VLESS", "protocol": "vless", "listen_port": 18461},
    )
    resp = client.get("/api/bootstrap?page=1&page_size=25")
    assert resp.status_code == 200
    body = resp.json()
    for key in ("status", "nodes", "node_page", "ports", "pools", "groups", "subscriptions", "relay"):
        assert key in body
    assert body["status"]["service"] == "ok"
    assert len(body["relay"]["listeners"]) == 1
    assert body["relay"]["listeners"][0]["name"] == "Boot-VLESS"
    assert body["node_page"]["pagination"]["page_size"] == 25

    html_resp = client.get("/")
    assert html_resp.status_code == 200
    assert html_resp.headers.get("cache-control") == "no-store"

    css_resp = client.get("/static/style.css?v=test-cache")
    assert css_resp.status_code == 200
    assert "immutable" in (css_resp.headers.get("cache-control") or "")


def test_random_suggest_port_ufw_command_and_immediate_delete_release(tmp_path):
    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    # 1. Suggest-port without start_port returns random uncommon port in [20000, 59999] + UFW command
    sug_tcp = client.get("/api/relay/suggest-port", params={"protocol": "vless"}).json()
    assert 20000 <= sug_tcp["port"] <= 59999
    assert sug_tcp["ufw_command"] == f"sudo ufw allow {sug_tcp['port']}/tcp"

    sug_udp = client.get("/api/relay/suggest-port", params={"protocol": "hysteria2"}).json()
    assert 20000 <= sug_udp["port"] <= 59999
    assert sug_udp["ufw_command"] == f"sudo ufw allow {sug_udp['port']}/udp"

    sug_dual = client.get("/api/relay/suggest-port", params={"protocol": "shadowsocks"}).json()
    assert sug_dual["ufw_command"] == f"sudo ufw allow {sug_dual['port']}/tcp && sudo ufw allow {sug_dual['port']}/udp"

    # 2. Create self-signed TLS profile + Hysteria2 listener + route, start engine, then delete route
    self_prof = client.post(
        "/api/relay/tls-profiles",
        json={"name": "Rand-TLS", "mode": "self_signed", "domain": "localhost"},
    ).json()["profile"]
    l_resp = client.post(
        "/api/relay/listeners",
        json={
            "name": "Rand-Hy2",
            "protocol": "hysteria2",
            "listen_port": sug_udp["port"],
            "tls_mode": "tls",
            "tls_profile_id": self_prof["id"],
        },
    ).json()
    assert l_resp["listener"]["listen_port"] == sug_udp["port"]
    r_resp = client.post(
        "/api/relay/routes",
        json={"name": "Hy2-Direct", "listener_id": l_resp["listener"]["id"], "target_type": "direct"},
    ).json()
    assert r_resp["route"]["ufw_command"] == f"sudo ufw allow {sug_udp['port']}/udp"

    assert client.post("/api/relay/apply").status_code == 200
    assert engine.running is True

    # Deleting the route stops the now-empty running engine AND cleans orphaned listener
    del_resp = client.delete(
        f"/api/relay/routes/{r_resp['route']['id']}",
        params={"cleanup_empty_listener": "true"},
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["removed_listener"] is True
    assert del_resp.json()["engine_reloaded"] is True
    assert engine.running is False
    assert client.get("/api/relay/listeners").json()["listeners"] == []


def test_delete_nodes_reloads_and_stops_running_engine_immediately(tmp_path):
    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    imported = client.post(
        "/api/import",
        json={"text": "vless://00000000-0000-0000-0000-000000000001@example.com:443?security=tls#N1"},
    ).json()
    tag = imported["nodes"][0]["tag"]
    assert client.put("/api/assign", json={"mappings": {"18011": tag}}).status_code == 200
    assert client.post("/api/start").status_code == 200
    assert engine.running is True

    deleted = client.post("/api/nodes/delete", json={"node_tags": [tag]})
    assert deleted.status_code == 200
    assert deleted.json()["removed"] == 1
    assert engine.running is False


def test_relay_clash_full_profile_export_and_selective_subscription(tmp_path):
    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    prof = client.post(
        "/api/relay/tls-profiles",
        json={"name": "Edge-TLS", "mode": "self_signed", "domain": "clash.example.com"},
    ).json()["profile"]

    l_vless = client.post(
        "/api/relay/listeners",
        json={
            "name": "VLESS-In",
            "protocol": "vless",
            "listen_port": 41201,
            "tls_mode": "reality",
            "reality_target": "www.microsoft.com:443",
        },
    ).json()["listener"]
    l_hy2 = client.post(
        "/api/relay/listeners",
        json={
            "name": "Hy2-In",
            "protocol": "hysteria2",
            "listen_port": 41202,
            "tls_mode": "tls",
            "tls_profile_id": prof["id"],
        },
    ).json()["listener"]

    r1 = client.post(
        "/api/relay/routes",
        json={"name": "JP-Reality", "listener_id": l_vless["id"], "target_type": "direct"},
    ).json()["route"]
    r2 = client.post(
        "/api/relay/routes",
        json={"name": "US-Hy2", "listener_id": l_hy2["id"], "target_type": "direct"},
    ).json()["route"]

    # 1. Single-route export must include standalone full Clash Meta YAML profile + QR deep link
    exp_cn = client.get(f"/api/relay/routes/{r1['id']}/export").json()
    assert exp_cn["clash_install_uri"].startswith("clash://install-config?url=")
    assert f"routes%3D{r1['id']}" in exp_cn["clash_install_uri"] or f"routes={r1['id']}" in exp_cn["clash_subscribe_url"]
    assert exp_cn["clash_profile"]
    single_doc = yaml.safe_load(exp_cn["clash_profile"])
    assert single_doc["mixed-port"] == 7890
    assert single_doc["ipv6"] is False
    assert single_doc["geodata-mode"] is True
    assert single_doc["geo-auto-update"] is True
    assert single_doc["geo-update-interval"] == 24
    assert {"geoip", "geosite", "mmdb"} <= set(single_doc["geox-url"].keys())
    assert single_doc["dns"]["enable"] is True
    assert single_doc["dns"]["ipv6"] is False
    assert single_doc["dns"]["respect-rules"] is True
    assert single_doc["dns"]["enhanced-mode"] == "fake-ip"
    assert single_doc["dns"]["proxy-server-nameserver"] == ["https://dns.alidns.com/dns-query", "https://doh.pub/dns-query"]
    assert single_doc["dns"]["nameserver"] == ["https://dns.google/dns-query", "https://cloudflare-dns.com/dns-query"]
    assert "geosite:cn,private,apple-cn,microsoft@cn,steam@cn" in single_doc["dns"]["nameserver-policy"]
    assert "geosite:cn" in single_doc["dns"]["fake-ip-filter"]
    assert "sniffer" not in single_doc
    assert "fallback-filter" not in single_doc["dns"]
    assert len(single_doc["proxies"]) == 1
    assert single_doc["proxies"][0]["name"] == "JP-Reality"
    assert single_doc["proxies"][0]["udp"] is True
    assert [g["name"] for g in single_doc["proxy-groups"]] == ["PROXY", "GLOBAL"]
    assert single_doc["proxy-groups"][1]["proxies"] == ["PROXY", "JP-Reality", "DIRECT"]
    assert "global-client-fingerprint" not in single_doc
    assert single_doc["dns"]["fake-ip-filter-mode"] == "blacklist"
    assert single_doc["rules"] == [
        "GEOSITE,private,DIRECT",
        "GEOIP,private,DIRECT,no-resolve",
        "GEOSITE,apple-cn,DIRECT",
        "GEOSITE,microsoft@cn,DIRECT",
        "GEOSITE,steam@cn,DIRECT",
        "GEOSITE,category-games@cn,DIRECT",
        "GEOSITE,geolocation-!cn,PROXY",
        "GEOSITE,cn,DIRECT",
        "GEOIP,CN,DIRECT",
        "MATCH,PROXY",
    ]

    # Single-route global_proxy mode removes GeoIP/GeoSite dependency cleanly
    exp_global = client.get(f"/api/relay/routes/{r1['id']}/export", params={"rule_mode": "global_proxy"}).json()
    global_doc = yaml.safe_load(exp_global["clash_profile"])
    assert global_doc["mode"] == "rule"
    assert "geodata-mode" not in global_doc
    assert global_doc["dns"]["respect-rules"] is True
    assert global_doc["dns"]["fake-ip-filter-mode"] == "blacklist"
    assert all("GEOIP," not in rule and "GEOSITE," not in rule for rule in global_doc["rules"])
    assert "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve" in global_doc["rules"]
    assert global_doc["rules"][-1] == "MATCH,PROXY"

    # Single-route strict_global mode uses FlClash/Mihomo mode: global + GLOBAL primary group
    exp_strict = client.get(f"/api/relay/routes/{r1['id']}/export", params={"rule_mode": "strict_global"}).json()
    strict_doc = yaml.safe_load(exp_strict["clash_profile"])
    assert strict_doc["mode"] == "global"
    assert "global-client-fingerprint" not in strict_doc
    assert [g["name"] for g in strict_doc["proxy-groups"]] == ["GLOBAL", "PROXY"]
    assert strict_doc["proxy-groups"][0]["proxies"] == ["JP-Reality", "DIRECT"]
    assert strict_doc["rules"][-1] == "MATCH,GLOBAL"

    # 2. Multi-node subscription filtering across Clash, Base64, sing-box
    sub_info = client.get("/api/relay/subscription-info").json()
    token = sub_info["token"]
    anon = TestClient(app)

    clash_all = anon.get(f"/api/relay/subscribe/{token}", params={"format": "clash"})
    assert clash_all.status_code == 200
    assert "Profile-Update-Interval" in clash_all.headers
    clash_all_doc = yaml.safe_load(clash_all.text)
    assert [p["name"] for p in clash_all_doc["proxies"]] == ["JP-Reality", "US-Hy2"]
    assert clash_all_doc["proxies"][1]["alpn"] == ["h3"]
    assert [g["name"] for g in clash_all_doc["proxy-groups"]] == ["PROXY", "AUTO", "GLOBAL"]
    assert clash_all_doc["proxy-groups"][0]["proxies"][0] == "AUTO"
    assert clash_all_doc["proxy-groups"][1]["type"] == "url-test"
    assert clash_all_doc["proxy-groups"][1]["url"] == "http://www.gstatic.com/generate_204"
    assert clash_all_doc["proxy-groups"][2]["proxies"] == ["PROXY", "AUTO", "JP-Reality", "US-Hy2", "DIRECT"]

    # Multi-node FlClash strict_global subscription
    clash_strict_all = anon.get(f"/api/relay/subscribe/{token}", params={"format": "clash", "rule_mode": "strict_global"})
    assert clash_strict_all.status_code == 200
    strict_all_doc = yaml.safe_load(clash_strict_all.text)
    assert strict_all_doc["mode"] == "global"
    assert [g["name"] for g in strict_all_doc["proxy-groups"]] == ["GLOBAL", "PROXY", "AUTO"]
    assert strict_all_doc["proxy-groups"][0]["proxies"] == ["AUTO", "JP-Reality", "US-Hy2", "DIRECT"]
    assert strict_all_doc["rules"][-1] == "MATCH,GLOBAL"

    clash_only_r2 = anon.get(
        f"/api/relay/subscribe/{token}",
        params={"format": "clash", "routes": r2["id"], "rule_mode": "global_proxy"},
    )
    assert clash_only_r2.status_code == 200
    r2_doc = yaml.safe_load(clash_only_r2.text)
    assert [p["name"] for p in r2_doc["proxies"]] == ["US-Hy2"]
    assert "AUTO" not in [g["name"] for g in r2_doc["proxy-groups"]]

    b64_only_r1 = anon.get(f"/api/relay/subscribe/{token}", params={"format": "base64", "routes": r1["id"]})
    assert b64_only_r1.status_code == 200
    links = base64.b64decode(b64_only_r1.text).decode("utf-8").splitlines()
    assert len(links) == 1 and links[0].startswith("vless://")

    sb_only_r2 = anon.get(f"/api/relay/subscribe/{token}", params={"format": "singbox", "routes": r2["id"]})
    assert sb_only_r2.status_code == 200
    sb_tags = [ob["tag"] for ob in sb_only_r2.json()["outbounds"]]
    assert "US-Hy2" in sb_tags and "JP-Reality" not in sb_tags

    missing_filter = anon.get(f"/api/relay/subscribe/{token}", params={"format": "clash", "routes": "nonexistent-route"})
    assert missing_filter.status_code == 400


def test_relay_clash_api_traffic_sampling_and_live_metrics(tmp_path, monkeypatch):
    import asyncio

    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    imported = client.post(
        "/api/import",
        json={"text": "vless://00000000-0000-0000-0000-000000000099@exit.example.com:443?security=tls#HK-Exit"},
    ).json()
    exit_tag = imported["nodes"][0]["tag"]
    listener = client.post(
        "/api/relay/listeners",
        json={"name": "Relay-Metrics", "protocol": "vless", "listen_port": 41250, "tls_mode": "reality"},
    ).json()["listener"]
    route = client.post(
        "/api/relay/routes",
        json={
            "name": "HK-Chain",
            "listener_id": listener["id"],
            "target_type": "node",
            "target_node_tag": exit_tag,
        },
    ).json()["route"]

    assert client.post("/api/relay/apply").status_code == 200
    assert engine.running is True

    # Two snapshots: first open stream, then short-lived closed burst in uploadTotal/downloadTotal
    snapshots = [
        {
            "uploadTotal": 1200,
            "downloadTotal": 6400,
            "connections": [
                {
                    "id": "c-relay-1",
                    "upload": 1200,
                    "download": 6400,
                    "chains": [exit_tag],
                    "metadata": {
                        "inbound": f"relay-{listener['id']}",
                        "inboundUser": route["auth_user"],
                    },
                }
            ],
        },
        {
            "uploadTotal": 2000,
            "downloadTotal": 10000,
            "connections": [],
        },
    ]

    class FakeResp:
        def __init__(self, body):
            self.status_code = 200
            self._body = body

        def json(self):
            return self._body

    class FakeClient:
        is_closed = False

        async def get(self, url, timeout=1.5):
            return FakeResp(snapshots.pop(0))

        async def aclose(self):
            pass

    monkeypatch.setattr(api_module.httpx, "AsyncClient", lambda **kwargs: FakeClient())

    asyncio.run(app.state.proxy_traffic_sample())
    ov1 = client.get("/api/traffic/overview").json()
    assert ov1["upload"] == 1200
    assert ov1["download"] == 6400
    assert ov1["active"] == 1
    assert ov1["download_rate"] > 0

    relay_rows = client.get("/api/traffic/entities", params={"type": "relay"}).json()["items"]
    assert len(relay_rows) == 1
    assert relay_rows[0]["entity_id"] == route["id"]
    assert relay_rows[0]["name"] == "HK-Chain"
    assert relay_rows[0]["port"] == 41250
    assert relay_rows[0]["protocol"] == "vless"
    assert relay_rows[0]["upload"] == 1200
    assert relay_rows[0]["download"] == 6400

    # Second sample: connection closed + 800 up / 3600 down short burst reconciled cleanly
    asyncio.run(app.state.proxy_traffic_sample())
    ov2 = client.get("/api/traffic/overview").json()
    assert ov2["upload"] == 2000
    assert ov2["download"] == 10000
    assert ov2["active"] == 0

    detail = client.get(f"/api/traffic/entities/relay/{route['id']}").json()
    assert detail["upload"] == 2000
    assert detail["download"] == 10000

    node_rows = client.get("/api/traffic/entities", params={"type": "node"}).json()["items"]
    assert any(row["entity_id"] == exit_tag and row["download"] == 10000 for row in node_rows)


def test_relay_protocol_exports_sni_disguise_keepalive_and_batch_check(tmp_path, monkeypatch):
    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    self_prof = client.post(
        "/api/relay/tls-profiles",
        json={"name": "Self-Local", "mode": "self_signed", "domain": "localhost"},
    ).json()["profile"]
    l_tuic = client.post(
        "/api/relay/listeners",
        json={"name": "TUIC-In", "protocol": "tuic", "listen_port": 42101, "tls_mode": "tls", "tls_profile_id": self_prof["id"]},
    ).json()["listener"]
    l_anytls = client.post(
        "/api/relay/listeners",
        json={"name": "AnyTLS-In", "protocol": "anytls", "listen_port": 42102, "tls_mode": "tls", "tls_profile_id": self_prof["id"]},
    ).json()["listener"]
    l_vless = client.post(
        "/api/relay/listeners",
        json={"name": "VLESS-In", "protocol": "vless", "listen_port": 42103, "tls_mode": "reality"},
    ).json()["listener"]

    r_tuic = client.post("/api/relay/routes", json={"name": "TUIC-Direct", "listener_id": l_tuic["id"], "target_type": "direct"}).json()["route"]
    r_anytls = client.post("/api/relay/routes", json={"name": "AnyTLS-Direct", "listener_id": l_anytls["id"], "target_type": "direct"}).json()["route"]
    r_vless = client.post("/api/relay/routes", json={"name": "VLESS-Direct", "listener_id": l_vless["id"], "target_type": "direct"}).json()["route"]

    # Exported Clash profile must use www.bing.com (never localhost), keep-alive, and protocol tuning
    sub_token = client.get("/api/relay/subscription-info").json()["token"]
    clash_doc = yaml.safe_load(client.get(f"/api/relay/subscribe/{sub_token}?format=clash").text)
    assert clash_doc["keep-alive-interval"] == 15
    assert clash_doc["keep-alive-idle"] == 600
    assert "global-client-fingerprint" not in clash_doc
    assert clash_doc["profile"]["store-selected"] is True
    assert clash_doc["dns"]["cache-algorithm"] == "arc"
    assert clash_doc["dns"]["fake-ip-filter-mode"] == "blacklist"
    assert clash_doc["proxy-groups"][1]["lazy"] is True
    assert clash_doc["proxy-groups"][2]["name"] == "GLOBAL"

    by_name = {p["name"]: p for p in clash_doc["proxies"]}
    assert by_name["TUIC-Direct"]["sni"] == "www.bing.com"
    assert by_name["TUIC-Direct"]["alpn"] == ["h3"]
    assert by_name["TUIC-Direct"]["heartbeat-interval"] == 10000
    assert by_name["TUIC-Direct"]["request-timeout"] == 8000
    assert by_name["AnyTLS-Direct"]["sni"] == "www.bing.com"
    assert by_name["AnyTLS-Direct"]["alpn"] == ["h2", "http/1.1"]
    assert by_name["AnyTLS-Direct"]["min-idle-session"] == 3
    assert by_name["VLESS-Direct"]["packet-encoding"] == "xudp"
    assert by_name["VLESS-Direct"]["smux"] == {"enabled": False}

    # Batch check runs all routes in ONE temporary sing-box call
    assert client.post("/api/relay/apply").status_code == 200
    batch_calls = []

    async def fake_batch_temp(nodes, **kwargs):
        batch_calls.append(len(nodes))
        return {node.tag: LatencyResult(alive=True, delay=33, exit_ip="203.0.113.77") for node in nodes}

    async def fake_geo(ip, state, **kwargs):
        return GeoIpResult(ip=ip, country="Japan", country_code="JP")

    monkeypatch.setattr(relay_routes_module, "test_nodes_with_temporary_engine", fake_batch_temp)
    monkeypatch.setattr(api_module, "lookup_geoip", fake_geo)

    resp = client.post(
        "/api/relay/routes/check-batch",
        json={"route_ids": [r_tuic["id"], r_anytls["id"], r_vless["id"]]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert batch_calls == [3]
    assert body["total"] == 3 and body["passed"] == 3 and body["failed"] == 0
    assert body["results"][r_tuic["id"]]["exit_ip"] == "203.0.113.77"


def test_relay_clash_api_singbox_114_multi_user_attribution_and_no_zero_spam(tmp_path, monkeypatch):
    import asyncio

    store = StateStore(tmp_path / "assignments.json")
    engine = DummyRelayEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    imported = client.post(
        "/api/import",
        json={"text": "vless://00000000-0000-0000-0000-000000000088@exit2.example.com:443?security=tls#SG-Exit"},
    ).json()
    exit_tag = imported["nodes"][0]["tag"]
    tls_prof = client.post(
        "/api/relay/tls-profiles",
        json={"name": "Self-114", "mode": "self_signed", "domain": "www.bing.com"},
    ).json()["profile"]
    shared_listener = client.post(
        "/api/relay/listeners",
        json={
            "name": "TUIC-Shared",
            "protocol": "tuic",
            "listen_port": 42160,
            "tls_mode": "tls",
            "tls_profile_id": tls_prof["id"],
        },
    ).json()["listener"]
    idle_listener = client.post(
        "/api/relay/listeners",
        json={"name": "VLESS-Idle", "protocol": "vless", "listen_port": 42161, "tls_mode": "reality"},
    ).json()["listener"]

    route_a = client.post(
        "/api/relay/routes",
        json={"name": "TUIC-Direct-A", "listener_id": shared_listener["id"], "target_type": "direct"},
    ).json()["route"]
    route_b = client.post(
        "/api/relay/routes",
        json={
            "name": "TUIC-SG-B",
            "listener_id": shared_listener["id"],
            "target_type": "node",
            "target_node_tag": exit_tag,
        },
    ).json()["route"]
    route_idle = client.post(
        "/api/relay/routes",
        json={"name": "VLESS-Idle-C", "listener_id": idle_listener["id"], "target_type": "direct"},
    ).json()["route"]

    assert client.post("/api/relay/apply").status_code == 200

    # Real sing-box 1.14.8 /connections payload:
    # - metadata has NO inbound / inboundUser keys; type is "<proto>/relay-in-<lid>"
    # - rule carries "inbound=relay-in-<lid> auth_user=<auth_user> => route(...)"
    # - Poll 1 also includes large pre-existing uploadTotal/downloadTotal (simulating web restart on long-running sing-box)
    snapshots = [
        {
            "uploadTotal": 500_000,
            "downloadTotal": 900_000,
            "connections": [
                {
                    "id": "c-a1",
                    "upload": 1000,
                    "download": 4000,
                    "chains": ["direct"],
                    "rule": f"inbound=relay-in-{shared_listener['id']} auth_user={route_a['auth_user']} => route(direct)",
                    "metadata": {"type": f"tuic/relay-in-{shared_listener['id']}", "host": "example.com"},
                },
                {
                    "id": "c-b1",
                    "upload": 3000,
                    "download": 12000,
                    "chains": [exit_tag],
                    "rule": f"inbound=relay-in-{shared_listener['id']} auth_user={route_b['auth_user']} => route({exit_tag})",
                    "metadata": {"type": f"tuic/relay-in-{shared_listener['id']}", "host": "api.openai.com"},
                },
                {
                    "id": "c-b2",
                    "upload": 500,
                    "download": 1500,
                    "chains": [exit_tag],
                    "rule": f"inbound=relay-in-{shared_listener['id']} auth_user={route_b['auth_user']} => route({exit_tag})",
                    "metadata": {"type": f"tuic/relay-in-{shared_listener['id']}", "host": "api.openai.com"},
                },
            ],
        },
        # Poll 2: c-a1 grows by 1000/2000, c-b1 grows by 3000/6000, plus a 400/800 short-lived residual burst
        {
            "uploadTotal": 504_400,
            "downloadTotal": 908_800,
            "connections": [
                {
                    "id": "c-a1",
                    "upload": 2000,
                    "download": 6000,
                    "chains": ["direct"],
                    "rule": f"inbound=relay-in-{shared_listener['id']} auth_user={route_a['auth_user']} => route(direct)",
                    "metadata": {"type": f"tuic/relay-in-{shared_listener['id']}", "host": "example.com"},
                },
                {
                    "id": "c-b1",
                    "upload": 6000,
                    "download": 18000,
                    "chains": [exit_tag],
                    "rule": f"inbound=relay-in-{shared_listener['id']} auth_user={route_b['auth_user']} => route({exit_tag})",
                    "metadata": {"type": f"tuic/relay-in-{shared_listener['id']}", "host": "api.openai.com"},
                },
            ],
        },
    ]

    class FakeResp:
        def __init__(self, body):
            self.status_code = 200
            self._body = body

        def json(self):
            return self._body

    class FakeClient:
        is_closed = False

        async def get(self, url, timeout=1.5):
            return FakeResp(snapshots.pop(0))

        async def aclose(self):
            pass

    monkeypatch.setattr(api_module.httpx, "AsyncClient", lambda **kwargs: FakeClient())

    asyncio.run(app.state.proxy_traffic_sample())
    rows1 = {item["entity_id"]: item for item in client.get("/api/traffic/entities", params={"type": "relay"}).json()["items"]}

    # Baseline total_seeded protection: 500KB/900KB historical totals must NOT be dumped onto any route
    assert rows1[route_a["id"]]["upload"] == 1000
    assert rows1[route_a["id"]]["download"] == 4000
    assert rows1[route_a["id"]]["active"] == 1
    assert rows1[route_b["id"]]["upload"] == 3500
    assert rows1[route_b["id"]]["download"] == 13500
    assert rows1[route_b["id"]]["active"] == 2
    assert rows1[route_idle["id"]]["upload"] == 0
    assert rows1[route_idle["id"]]["download"] == 0
    assert rows1[route_idle["id"]]["active"] == 0
    assert rows1[route_idle["id"]]["last_activity"] is None

    # Poll 2: proportional residual distribution keeps idle route strictly at 0
    asyncio.run(app.state.proxy_traffic_sample())
    rows2 = {item["entity_id"]: item for item in client.get("/api/traffic/entities", params={"type": "relay"}).json()["items"]}
    assert rows2[route_idle["id"]]["upload"] == 0
    assert rows2[route_idle["id"]]["download"] == 0
    assert rows2[route_idle["id"]]["last_activity"] is None
    assert rows2[route_a["id"]]["download"] + rows2[route_b["id"]]["download"] == 4000 + 13500 + 2000 + 6000 + 800
    assert rows2[route_a["id"]]["active"] == 1
    assert rows2[route_b["id"]]["active"] == 1
