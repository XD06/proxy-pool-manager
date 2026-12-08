from fastapi.testclient import TestClient
import pytest

from app import api as api_module
from app.api import create_app
from app.ip_intel import IpIntelService
from app.iprecon import IpRecon, is_private_ip, validate_ip
from app.models import EngineStatus, LatencyResult
from app.store import StateStore


class _StoppedEngine:
    def status(self):
        return EngineStatus(running=False)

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

    async def _probe_once(nodes, **kwargs):
        nonlocal probe_calls
        probe_calls += 1
        tag = nodes[0].tag
        return {tag: LatencyResult(alive=True, delay=95, exit_ip="1.1.1.1")}

    async def _fake_lookup(self, ip, **kwargs):
        return _sample_recon(ip)

    monkeypatch.setattr(api_module, "test_nodes_with_temporary_engine", _probe_once)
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

    async def _fake_probe(nodes, **kwargs):
        tag = nodes[0].tag
        return {tag: LatencyResult(alive=True, delay=140, exit_ip="8.8.8.8")}

    async def _fake_lookup(self, ip, **kwargs):
        return _sample_recon(ip)

    monkeypatch.setattr(api_module, "test_nodes_with_temporary_engine", _fake_probe)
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

    async def _failed_probe(nodes, **kwargs):
        tag = nodes[0].tag
        return {tag: LatencyResult(alive=False, error="timeout")}

    async def _fake_lookup(self, ip, **kwargs):
        return _sample_recon(ip)

    monkeypatch.setattr(api_module, "test_nodes_with_temporary_engine", _failed_probe)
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
