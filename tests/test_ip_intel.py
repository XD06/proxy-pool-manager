import time

from fastapi.testclient import TestClient
import pytest

from app import api as api_module
from app.api import create_app
from app.ip_intel import IpIntelService
from app.iprecon import IpRecon, is_private_ip, validate_ip
from app.iprecon.merge import RISK_FLAGS, compute_verdict, resolve_native_broadcast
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


def test_resolve_native_broadcast_handles_arin_and_rdap():
    # 1) Explicit RDAP country matches geolocation -> Native
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {"countryCode": {"value": "HK"}, "registeredCountry": {"value": "HK"}},
        results={"rdap": {"ok": True, "fields": {"registeredCountry": "HK", "rir": "APNIC"}}},
    )
    assert (is_bc, reg_cc, loc_cc) == (False, "HK", "HK")

    # 2) Explicit RDAP country differs from geolocation -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {"countryCode": {"value": "JP"}, "registeredCountry": {"value": "US"}},
        results={"rdap": {"ok": True, "fields": {"registeredCountry": "US", "rir": "ARIN"}}},
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "US", "JP")

    # 3) ARIN omits top-level RDAP country (e.g. AWS Singapore 47.129.201.130): RIR=ARIN + asnCountry=US vs loc=SG -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {"countryCode": {"value": "SG"}, "rir": {"value": "ARIN"}, "asnCountry": {"value": "US"}},
        results={
            "rdap": {"ok": True, "fields": {"registeredCountry": None, "rir": "ARIN"}},
            "ipapi.is": {"ok": True, "fields": {"rir": "ARIN", "asnCountry": "US"}, "extra": {"rir": "ARIN", "asnCountry": "US"}},
            "ipok": {"ok": True, "extra": {"nativeType": "unknown"}},
        },
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "US", "SG")

    # 4) ARIN block physically located inside US -> Native (also supports raw scalar field values)
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {"countryCode": {"value": "US"}, "rir": {"value": "ARIN"}, "asnCountry": "US"},
        results={
            "rdap": {"ok": True, "fields": {"registeredCountry": None, "rir": "ARIN"}},
            "ipapi.is": {"ok": True, "fields": {"rir": "ARIN", "asnCountry": "US"}, "extra": {"rir": "ARIN", "asnCountry": "US"}},
        },
    )
    assert (is_bc, reg_cc, loc_cc) == (False, "US", "US")

    # 5) Multi-country RIR without explicit registration evidence -> Unknown (None)
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {"countryCode": {"value": "DE"}, "rir": {"value": "RIPE"}},
        results={"rdap": {"ok": True, "fields": {"registeredCountry": None, "rir": "RIPE"}}},
    )
    assert (is_bc, reg_cc, loc_cc) == (None, None, "DE")


def test_resolve_native_broadcast_cross_rir_and_asn_mismatch():
    # 1) RIPE block spoofing MO (178.253.32.119) -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {
            "countryCode": {"value": "MO"},
            "registeredCountry": {"value": "MO"},
            "rir": {"value": "RIPE"},
            "asnCountry": {"value": "GB"},
            "registrantCountryRaw": {"value": "London"},
        },
        results={
            "rdap": {"ok": True, "fields": {"registeredCountry": "MO", "rir": "RIPE", "registrantCountryRaw": "London"}},
            "ipapi.is": {"ok": True, "extra": {"rir": "RIPE", "asnCountry": "GB"}},
        },
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "GB", "MO")

    # 2) RIPE block spoofing TW with London registrant address (2.27.174.19 / 141.11.76.42 pattern) -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {
            "countryCode": {"value": "TW"},
            "registeredCountry": {"value": "TW"},
            "rir": {"value": "RIPE"},
            "asnCountry": {"value": "US"},
            "registrantCountryRaw": {"value": "6th Floor 9 Appold Street London, EC2A 2AP"},
        },
        results={
            "rdap": {"ok": True, "fields": {"registeredCountry": "TW", "rir": "RIPE", "registrantCountryRaw": "6th Floor 9 Appold Street London, EC2A 2AP"}},
            "ipapi.is": {"ok": True, "extra": {"rir": "RIPE", "asnCountry": "US"}},
            "ipok": {"ok": True, "extra": {"nativeType": "native"}},
        },
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "GB", "TW")

    # 3) AFRINIC block spoofing HK with South Africa registrant & US ASN (45.192.195.63) -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {
            "countryCode": {"value": "HK"},
            "registeredCountry": {"value": "HK"},
            "rir": {"value": "AFRINIC"},
            "asnCountry": {"value": "US"},
            "registrantCountryRaw": {"value": "South Africa"},
        },
        results={
            "rdap": {"ok": True, "fields": {"registeredCountry": "HK", "rir": "AFRINIC", "registrantCountryRaw": "South Africa"}},
            "ipapi.is": {"ok": True, "extra": {"rir": "AFRINIC", "asnCountry": "US"}},
        },
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "ZA", "HK")

    # 4) ARIN block announced by Singapore ASN in Japan (172.238.7.44) -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {
            "countryCode": {"value": "JP"},
            "rir": {"value": "ARIN"},
            "asnCountry": {"value": "SG"},
            "registrantCountryRaw": {"value": "United States"},
        },
        results={
            "rdap": {"ok": True, "fields": {"registeredCountry": None, "rir": "ARIN", "registrantCountryRaw": "United States"}},
            "ipapi.is": {"ok": True, "extra": {"rir": "ARIN", "asnCountry": "SG"}},
        },
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "US", "JP")

    # 5) ARIN AWS Tokyo with local registrant "Japan" but US ASN (54.95.128.78) -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {
            "countryCode": {"value": "JP"},
            "rir": {"value": "ARIN"},
            "asnCountry": {"value": "US"},
            "registrantCountryRaw": {"value": "Japan"},
        },
        results={
            "rdap": {"ok": True, "fields": {"registeredCountry": None, "rir": "ARIN", "registrantCountryRaw": "Japan"}},
            "ipapi.is": {"ok": True, "extra": {"rir": "ARIN", "asnCountry": "US"}},
        },
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "US", "JP")

    # 6) Intra-RIR APNIC with mismatched ASN country (HK -> JP) -> Broadcast
    is_bc, reg_cc, loc_cc = resolve_native_broadcast(
        {"countryCode": {"value": "JP"}, "rir": {"value": "APNIC"}, "asnCountry": {"value": "HK"}},
        results={"ipapi.is": {"ok": True, "extra": {"rir": "APNIC", "asnCountry": "HK"}}},
    )
    assert (is_bc, reg_cc, loc_cc) == (True, "HK", "JP")

    # 7) True native IPs: HKBN, JPNIC MULTIFEED, Comcast US -> Native (False)
    assert resolve_native_broadcast(
        {"countryCode": {"value": "HK"}, "registeredCountry": {"value": "HK"}, "rir": {"value": "APNIC"}, "asnCountry": {"value": "HK"}, "registrantCountryRaw": {"value": "Trans Asia Centre"}},
        results={"rdap": {"ok": True, "fields": {"registeredCountry": "HK", "rir": "APNIC"}}, "ipapi.is": {"ok": True, "extra": {"rir": "APNIC", "asnCountry": "HK"}}},
    ) == (False, "HK", "HK")

    assert resolve_native_broadcast(
        {"countryCode": {"value": "JP"}, "registeredCountry": {"value": "JP"}, "rir": {"value": "APNIC"}, "asnCountry": {"value": "JP"}, "registrantCountryRaw": {"value": "Chiyoda-ku, Tokyo 101-0047, Japan"}},
        results={"rdap": {"ok": True, "fields": {"registeredCountry": "JP", "rir": "APNIC"}}, "ipapi.is": {"ok": True, "extra": {"rir": "JPNIC", "asnCountry": "JP"}}},
    ) == (False, "JP", "JP")

    assert resolve_native_broadcast(
        {"countryCode": {"value": "US"}, "rir": {"value": "ARIN"}, "asnCountry": {"value": "US"}, "registrantCountryRaw": {"value": "United States"}},
        results={"rdap": {"ok": True, "fields": {"registeredCountry": None, "rir": "ARIN"}}, "ipapi.is": {"ok": True, "extra": {"rir": "ARIN", "asnCountry": "US"}}},
    ) == (False, "US", "US")


def test_node_sort_by_ip_quality_prefers_low_risk_native_residential(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)

    async def _mock_fast_probe(node, **kwargs):
        return LatencyResult(alive=True, delay=40, exit_ip=node.server)

    reports_by_ip = {
        "1.1.1.1": {
            "ip": "1.1.1.1",
            "verdict": {"score": 10, "riskBand": "clean"},
            "classification": {"value": "residential"},
            "network": {"type": "residential", "isp": "Home ISP"},
            "insights": {"purity": {"isBroadcast": False, "registeredCountry": "US", "locatedCountry": "US"}},
            "fields": {"ispName": {"value": "Home ISP"}},
        },
        "2.2.2.2": {
            "ip": "2.2.2.2",
            "verdict": {"score": 15, "riskBand": "low"},
            "classification": {"value": "residential"},
            "network": {"type": "residential", "isp": "Relay Home ISP"},
            "insights": {"purity": {"isBroadcast": True, "registeredCountry": "US", "locatedCountry": "JP"}},
            "fields": {"ispName": {"value": "Relay Home ISP"}},
        },
        "3.3.3.3": {
            "ip": "3.3.3.3",
            "verdict": {"score": 20, "riskBand": "low"},
            "classification": {"value": "hosting"},
            "network": {"type": "hosting", "isp": "Clean Cloud"},
            "insights": {"purity": {"isBroadcast": True, "registeredCountry": "US", "locatedCountry": "SG"}},
            "fields": {"ispName": {"value": "Clean Cloud"}},
        },
        "4.4.4.4": {
            "ip": "4.4.4.4",
            "verdict": {"score": 85, "riskBand": "high"},
            "classification": {"value": "hosting"},
            "network": {"type": "hosting", "isp": "Dirty Cloud"},
            "insights": {"purity": {"isBroadcast": True, "registeredCountry": "US", "locatedCountry": "DE"}},
            "fields": {"ispName": {"value": "Dirty Cloud"}},
        },
    }

    async def _mock_lookup(self, target_ip: str, **kwargs):
        return reports_by_ip[target_ip]

    monkeypatch.setattr(api_module, "probe_node_exit_ip_fast", _mock_fast_probe)
    monkeypatch.setattr(IpIntelService, "lookup_ip", _mock_lookup)

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())

    lines = "\n".join(
        [
            "vless://00000000-0000-0000-0000-000000000001@5.5.5.5:443?security=tls#UntestedNode",
            "vless://00000000-0000-0000-0000-000000000002@4.4.4.4:443?security=tls#HighIdcNode",
            "vless://00000000-0000-0000-0000-000000000003@3.3.3.3:443?security=tls#LowBroadcastIdcNode",
            "vless://00000000-0000-0000-0000-000000000004@2.2.2.2:443?security=tls#LowBroadcastResNode",
            "vless://00000000-0000-0000-0000-000000000005@1.1.1.1:443?security=tls#LowNativeResNode",
        ]
    )

    with TestClient(app) as client:
        imported = client.post("/api/import", json={"text": lines})
        assert imported.status_code == 200
        tags_by_name = {item["name"]: item["tag"] for item in imported.json()["nodes"]}

        for name in ("HighIdcNode", "LowBroadcastIdcNode", "LowBroadcastResNode", "LowNativeResNode"):
            r = client.post("/api/ip-recon/node", json={"node_tag": tags_by_name[name]})
            assert r.status_code == 200

        sorted_resp = client.get("/api/nodes", params={"sort": "ip_quality"})
        assert sorted_resp.status_code == 200
        ordered = sorted_resp.json()["nodes"]
        assert [n["name"] for n in ordered] == [
            "LowNativeResNode",
            "LowBroadcastResNode",
            "LowBroadcastIdcNode",
            "HighIdcNode",
            "UntestedNode",
        ]
        assert ordered[0]["ip_intel"]["ip_type"] == "residential"
        assert ordered[0]["ip_intel"]["is_broadcast"] is False
        assert ordered[-1]["ip_intel"] is None


def test_ip_recon_batch_start_deduplicates_ips_and_persists_summaries(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ip_intel.ensure_ip_recon_env_loaded", lambda: None)

    async def _mock_temp_test(nodes, **kwargs):
        assert kwargs.get("include_exit_ip") is True
        mapping = {}
        for idx, node in enumerate(nodes):
            exit_ip = "1.1.1.1" if idx < 2 else "8.8.4.4"
            mapping[node.tag] = LatencyResult(alive=True, delay=30 + idx * 10, exit_ip=exit_ip)
        return mapping

    looked_up_ips: list[str] = []

    async def _mock_lookup(self, target_ip: str, **kwargs):
        looked_up_ips.append(target_ip)
        if target_ip == "1.1.1.1":
            return {
                "ip": "1.1.1.1",
                "verdict": {"score": 12, "riskBand": "low"},
                "classification": {"value": "residential"},
                "network": {"type": "residential", "isp": "AT&T Fiber"},
                "insights": {"purity": {"isBroadcast": False, "registeredCountry": "US", "locatedCountry": "US"}},
                "fields": {"ispName": {"value": "AT&T Fiber"}},
            }
        return {
            "ip": target_ip,
            "verdict": {"score": 42, "riskBand": "medium"},
            "classification": {"value": "hosting"},
            "network": {"type": "hosting", "isp": "Cloud Corp"},
            "insights": {"purity": {"isBroadcast": True, "registeredCountry": "US", "locatedCountry": "JP"}},
            "fields": {"ispName": {"value": "Cloud Corp"}},
        }

    monkeypatch.setattr(api_module, "test_nodes_with_temporary_engine", _mock_temp_test)
    monkeypatch.setattr(IpIntelService, "lookup_ip", _mock_lookup)

    store = StateStore(tmp_path / "assignments.json")
    app = create_app(store=store, engine=_StoppedEngine())

    lines = "\n".join(
        [
            "vless://00000000-0000-0000-0000-000000000011@shared-a.example.com:443?security=tls#SharedExitA",
            "vless://00000000-0000-0000-0000-000000000012@shared-b.example.com:443?security=tls#SharedExitB",
            "vless://00000000-0000-0000-0000-000000000013@cloud-c.example.com:443?security=tls#CloudExitC",
        ]
    )

    with TestClient(app) as client:
        imported = client.post("/api/import", json={"text": lines})
        assert imported.status_code == 200
        tags_by_name = {item["name"]: item["tag"] for item in imported.json()["nodes"]}

        start_resp = client.post(
            "/api/ip-recon/batch/start",
            json={"only_alive": False, "fallback_server": False},
        )
        assert start_resp.status_code == 200
        job_id = start_resp.json()["id"]

        job = start_resp.json()
        deadline = time.monotonic() + 5.0
        while job["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
            poll_resp = client.get(f"/api/ip-recon/batch/jobs/{job_id}")
            assert poll_resp.status_code == 200
            job = poll_resp.json()

        assert job["status"] == "done"
        assert job["total"] == 3
        assert job["succeeded"] == 3
        assert job["failed"] == 0
        # Two nodes share 1.1.1.1, so IP recon upstream runs only once per unique exit IP.
        assert len(looked_up_ips) == 2
        assert set(looked_up_ips) == {"1.1.1.1", "8.8.4.4"}

        nodes_resp = client.get("/api/nodes", params={"sort": "ip_quality"})
        assert nodes_resp.status_code == 200
        names = [n["name"] for n in nodes_resp.json()["nodes"]]
        assert set(names[:2]) == {"SharedExitA", "SharedExitB"}
        assert names[2] == "CloudExitC"
        for node in nodes_resp.json()["nodes"]:
            assert node["ip_intel"] is not None
            assert node["ip_intel"]["target_source"] == "probed_exit"

    persisted = store.load()
    assert set(persisted.ip_recon_summaries.keys()) == set(tags_by_name.values())
    assert persisted.ip_recon_summaries[tags_by_name["SharedExitA"]].ip == "1.1.1.1"
    assert persisted.ip_recon_summaries[tags_by_name["CloudExitC"]].is_broadcast is True
