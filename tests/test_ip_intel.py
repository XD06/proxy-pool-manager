from fastapi.testclient import TestClient
import pytest

from app import api as api_module
from app.api import create_app
from app.ip_intel import IpIntelService
from app.iprecon import IpRecon, is_private_ip, validate_ip
from app.iprecon.merge import RISK_FLAGS, compute_verdict
from app.models import EngineStatus, LatencyResult
from app.store import StateStore


class _StoppedEngine:
    def status(self):
        return EngineStatus(running=False)

    async def start(self, config_path):
        return None

    async def stop(self):
        return None


class _RunningEngine:
    def status(self):
        return EngineStatus(running=True, pid=4321)

    async def start(self, config_path):
        return None

    async def stop(self):
        return None


def _sample_recon(ip: str = "1.1.1.1") -> dict:
    return {
        "schema": "ip-recon/v2",
        "ip": ip,
        "verdict": {
            "score": 12,
            "level": "low",
            "risk": "low",
            "recommendation": "pass",
            "confidence": 0.91,
        },
        "location": {"country": "United States", "countryCode": "US", "city": "Los Angeles", "timezone": "America/Los_Angeles"},
        "network": {"asn": 13335, "org": "Cloudflare, Inc.", "isp": "Cloudflare", "cidr": "1.1.1.0/24"},
        "classification": {"ipType": "anycast", "isAnycast": True, "isHosting": True},
        "security": {"proxy": False, "vpn": False, "tor": False, "hosting": True, "datacenter": True, "relay": False, "mobile": False},
        "insights": {"riskScores": {"ipok": 8}, "purity": {"score": 92}},
        "coverage": {"succeeded": 10, "queried": 12, "total": 15, "elapsedMs": 620},
    }


def test_iprecon_sdk_validation_and_cache_isolation(tmp_path):
    assert validate_ip(" 1.1.1.1 ") == "1.1.1.1"
    assert validate_ip("2001:4860:4860::8888") == "2001:4860:4860::8888"
    with pytest.raises(ValueError):
        validate_ip("not-an-ip")

    assert is_private_ip("127.0.0.1") is True
    assert is_private_ip("10.0.0.5") is True
    assert is_private_ip("192.168.1.10") is True
    assert is_private_ip("1.1.1.1") is False

    sdk_db = tmp_path / "sdk-cache.db"
    sdk = IpRecon(proxy="", cache_db=str(sdk_db), warmup_tor=False)
    try:
        health = sdk.health()
        assert health["ok"] is True
        assert health["cacheEntries"] == 0
        assert sdk_db.exists()
    finally:
        sdk.close()


def test_ip_recon_status_masks_secrets_and_isolates_cache_db(tmp_path, monkeypatch):
    sentinel = "secret-proxycheck-token-never-expose"
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)
    monkeypatch.setenv("PROXYCHECK_KEY", sentinel)
    monkeypatch.setenv("IP_RECON_URL", "")
    monkeypatch.setenv("IP_RECON_PROXY", "")

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())
    with TestClient(app) as client:
        resp = client.get("/api/ip-recon/status")
        assert resp.status_code == 200
        assert sentinel not in resp.text
        data = resp.json()
        assert data["mode"] == "embedded"
        assert "proxycheck" in data["keys_configured"]
        assert (tmp_path / "ip-recon-cache.db").exists()


def test_ip_recon_lookup_rejects_private_ip_and_returns_report(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)
    monkeypatch.setenv("IP_RECON_URL", "")
    monkeypatch.setenv("IP_RECON_PROXY", "")
    seen = {}

    def _fake_check(self, ip=None, **kwargs):
        seen["ip"] = ip
        seen["fast"] = kwargs.get("fast")
        seen["nocache"] = kwargs.get("nocache")
        seen["tz"] = kwargs.get("client_timezone")
        return _sample_recon(ip)

    monkeypatch.setattr(IpRecon, "check", _fake_check)

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())
    with TestClient(app) as client:
        assert client.get("/api/ip-recon/lookup", params={"ip": "127.0.0.1"}).status_code == 400
        assert client.get("/api/ip-recon/lookup", params={"ip": "invalid-ip"}).status_code == 400

        ok = client.get("/api/ip-recon/lookup", params={"ip": "1.1.1.1", "fast": "true", "tz": "Asia/Shanghai"})
        assert ok.status_code == 200
        body = ok.json()
        assert body["ok"] is True
        assert body["target_ip"] == "1.1.1.1"
        assert body["target_source"] == "manual"
        assert body["recon"]["verdict"]["score"] == 12
        assert seen == {"ip": "1.1.1.1", "fast": True, "nocache": False, "tz": "Asia/Shanghai"}


def test_ip_recon_node_uses_cached_exit_ip_without_probing(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)
    probe_calls = 0

    async def _probe_once(node, **kwargs):
        nonlocal probe_calls
        probe_calls += 1
        return LatencyResult(alive=True, delay=95, exit_ip="1.1.1.1")

    async def _fake_lookup(self, ip, **kwargs):
        return _sample_recon(ip)

    monkeypatch.setattr(api_module, "probe_node_exit_ip_fast", _probe_once)
    monkeypatch.setattr(IpIntelService, "lookup_ip", _fake_lookup)

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())
    with TestClient(app) as client:
        imported = client.post(
            "/api/import",
            json={"text": "vless://00000000-0000-0000-0000-000000000000@example.com:443?security=tls#US"},
        )
        tag = imported.json()["nodes"][0]["tag"]

        first = client.post("/api/ip-recon/node", json={"node_tag": tag})
        assert first.status_code == 200
        assert first.json()["target_source"] == "probed_exit"
        assert first.json()["target_ip"] == "1.1.1.1"
        assert probe_calls == 1

        second = client.post("/api/ip-recon/node", json={"node_tag": tag})
        assert second.status_code == 200
        body = second.json()
        assert body["target_ip"] == "1.1.1.1"
        assert body["target_source"] == "cached_exit"
        assert body["probe_error"] is None
        assert body["recon"]["ip"] == "1.1.1.1"
        assert probe_calls == 1


def test_ip_recon_node_probes_exit_ip_when_uncached(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)

    async def _fake_probe(node, **kwargs):
        return LatencyResult(alive=True, delay=140, exit_ip="8.8.8.8")

    async def _fake_lookup(self, ip, **kwargs):
        return _sample_recon(ip)

    monkeypatch.setattr(api_module, "probe_node_exit_ip_fast", _fake_probe)
    monkeypatch.setattr(IpIntelService, "lookup_ip", _fake_lookup)

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())
    with TestClient(app) as client:
        imported = client.post(
            "/api/import",
            json={"text": "vless://00000000-0000-0000-0000-000000000000@203.0.113.10:443?security=tls#JP"},
        )
        tag = imported.json()["nodes"][0]["tag"]

        resp = client.post("/api/ip-recon/node", json={"node_tag": tag})
        assert resp.status_code == 200
        body = resp.json()
        assert body["target_ip"] == "8.8.8.8"
        assert body["target_source"] == "probed_exit"
        assert body["probed_latency"]["exit_ip"] == "8.8.8.8"
        assert body["recon"]["ip"] == "8.8.8.8"


def test_ip_recon_node_fallback_and_missing_node(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)

    async def _failed_probe(node, **kwargs):
        return LatencyResult(alive=False, error="timeout")

    async def _fake_lookup(self, ip, **kwargs):
        return _sample_recon(ip)

    monkeypatch.setattr(api_module, "probe_node_exit_ip_fast", _failed_probe)
    monkeypatch.setattr(IpIntelService, "lookup_ip", _fake_lookup)

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())
    with TestClient(app) as client:
        assert client.post("/api/ip-recon/node", json={"node_tag": "does-not-exist"}).status_code == 404

        imported = client.post("/api/import", json={"text": "http://93.184.216.34:8080#FallbackNode"})
        tag = imported.json()["nodes"][0]["tag"]

        fallback_resp = client.post("/api/ip-recon/node", json={"node_tag": tag, "fallback_server": True})
        assert fallback_resp.status_code == 200
        body = fallback_resp.json()
        assert body["target_ip"] == "93.184.216.34"
        assert body["target_source"] == "server_fallback"
        assert body["probe_error"] == "timeout"

        strict_resp = client.post("/api/ip-recon/node", json={"node_tag": tag, "fallback_server": False})
        assert strict_resp.status_code == 400


def test_node_rename_persists_across_reimport_and_restore(tmp_path):
    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())
    link = "vless://00000000-0000-0000-0000-000000000000@example.com:443?security=tls#HK-Orig"
    with TestClient(app) as client:
        assert client.post("/api/nodes/rename", json={"tag": "missing", "name": "X"}).status_code == 404

        imported = client.post("/api/import", json={"text": link})
        tag = imported.json()["nodes"][0]["tag"]

        renamed = client.post("/api/nodes/rename", json={"tag": tag, "name": "我的独享住宅节点"})
        assert renamed.status_code == 200
        rnode = renamed.json()["node"]
        assert rnode["name"] == "我的独享住宅节点"
        assert rnode["custom_name"] is True
        assert rnode["original_name"] == "HK-Orig"

        assert client.get("/api/nodes", params={"query": "独享住宅"}).json()["nodes"][0]["tag"] == tag
        assert client.get("/api/nodes", params={"query": "HK-Orig"}).json()["nodes"][0]["tag"] == tag

        reimported = client.post("/api/import", json={"text": link})
        assert reimported.status_code == 200
        after_reimport = client.get("/api/nodes").json()["nodes"][0]
        assert after_reimport["name"] == "我的独享住宅节点"
        assert after_reimport["custom_name"] is True
        assert after_reimport["original_name"] == "HK-Orig"

        restored = client.post("/api/nodes/rename", json={"tag": tag, "name": ""})
        assert restored.status_code == 200
        restored_node = restored.json()["node"]
        assert restored_node["name"] == "HK-Orig"
        assert restored_node["custom_name"] is False
        assert restored_node["original_name"] is None


def test_iprecon_nocache_populates_cache_for_subsequent_queries(tmp_path, monkeypatch):
    calls = 0

    def _fake_call(self, name, ip, retries, timeout):
        nonlocal calls
        calls += 1
        return {
            "ok": True,
            "err": None,
            "fields": {"countryCode": "US", "country": "United States"},
            "sec": {"datacenter": True},
            "extra": {},
            "latencyMs": 12,
            "attempts": 1,
        }

    monkeypatch.setattr(IpRecon, "_call_source", _fake_call)
    sdk = IpRecon(proxy="", cache_db=str(tmp_path / "cache.db"), cache_ttl=3600, warmup_tor=False)
    try:
        first = sdk.check("1.1.1.1", sources=["ip-api"], nocache=True)
        assert first["cache"]["hit"] is False
        first_calls = calls
        assert first_calls == 1

        second = sdk.check("1.1.1.1", sources=["ip-api"], nocache=False)
        assert second["cache"]["hit"] is True
        assert calls == first_calls
    finally:
        sdk.close()


def test_iprecon_calibrated_verdict_differentiation():
    def _empty_risks():
        return {f: {"state": "no_signal", "positives": [], "negatives": [], "coverage": "ok"} for f in RISK_FLAGS}

    sources_meta = {
        "ip-api": {"status": "ok"},
        "ipinfo": {"status": "ok"},
        "ipok": {"status": "ok"},
        "proxycheck": {"status": "ok"},
    }

    clean = compute_verdict(_empty_risks(), [], sources_meta)
    assert clean["score"] == 0
    assert clean["riskBand"] == "clean"

    dc_risks = _empty_risks()
    dc_risks["datacenter"] = {"state": "confirmed", "positives": [{"source": "ip-api"}], "negatives": []}
    dc_only = compute_verdict(dc_risks, [], sources_meta, results={"ipok": {"ok": True, "extra": {"risk": 15}}})
    assert 15 <= dc_only["score"] <= 30

    proxy_dc = _empty_risks()
    proxy_dc["datacenter"] = {"state": "confirmed", "positives": [{"source": "ipok"}], "negatives": []}
    proxy_dc["proxy"] = {"state": "likely", "positives": [{"source": "proxycheck"}], "negatives": ["ip-api", "ip2location", "ipregistry", "ipwho.is"]}
    proxy_dc["vpn"] = {"state": "likely", "positives": [{"source": "proxycheck"}], "negatives": ["ipregistry", "ip-api"]}
    high_res = compute_verdict(
        proxy_dc,
        [],
        sources_meta,
        results={
            "ipok": {"ok": True, "extra": {"risk": 65}},
            "proxycheck": {"ok": True, "extra": {"risk": 78}},
        },
        radar={"ok": True, "botPercent": 88.0, "humanPercent": 12.0},
    )
    assert high_res["score"] > dc_only["score"]
    assert high_res["score"] != 60
    assert high_res["riskBand"] in {"high", "critical"}


def test_ip_recon_node_uses_mapped_running_port_and_hostname_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)

    async def _via_port(port, **kwargs):
        return LatencyResult(alive=True, delay=45, exit_ip="9.9.9.9", test_port=port)

    async def _fail_if_fast_probed(*args, **kwargs):
        raise AssertionError("mapped running port should avoid spinning temporary sing-box")

    async def _fake_lookup(self, ip, **kwargs):
        return _sample_recon(ip)

    monkeypatch.setattr(api_module, "probe_exit_ip_via_port", _via_port)
    monkeypatch.setattr(api_module, "probe_node_exit_ip_fast", _fail_if_fast_probed)
    monkeypatch.setattr(IpIntelService, "lookup_ip", _fake_lookup)

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_RunningEngine())
    with TestClient(app) as client:
        imported = client.post(
            "/api/import",
            json={"text": "vless://00000000-0000-0000-0000-000000000000@relay.example.com:443?security=tls#RelayHost"},
        )
        tag = imported.json()["nodes"][0]["tag"]
        assert client.put("/api/assign", json={"mappings": {"8001": tag}}).status_code == 200

        mapped_resp = client.post("/api/ip-recon/node", json={"node_tag": tag})
        assert mapped_resp.status_code == 200
        assert mapped_resp.json()["target_ip"] == "9.9.9.9"
        assert mapped_resp.json()["target_source"] == "probed_exit"

    # Now test hostname DNS fallback when probe fails
    async def _fail_port(port, **kwargs):
        return LatencyResult(alive=False, error="port timeout")

    async def _fail_fast(node, **kwargs):
        return LatencyResult(alive=False, error="probe failed")

    import socket

    async def _fake_getaddrinfo(self, host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(api_module, "probe_exit_ip_via_port", _fail_port)
    monkeypatch.setattr(api_module, "probe_node_exit_ip_fast", _fail_fast)
    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", _fake_getaddrinfo)

    with TestClient(app) as client:
        imported2 = client.post(
            "/api/import",
            json={"text": "vless://00000000-0000-0000-0000-000000000000@fallback-host.example.com:443?security=tls#HostNode"},
        )
        tag2 = imported2.json()["nodes"][0]["tag"]
        fb_resp = client.post("/api/ip-recon/node", json={"node_tag": tag2, "fallback_server": True})
        assert fb_resp.status_code == 200
        assert fb_resp.json()["target_ip"] == "93.184.216.34"
        assert fb_resp.json()["target_source"] == "server_fallback"
        assert fb_resp.json()["probe_error"] == "probe failed"
