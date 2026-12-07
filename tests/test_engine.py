import asyncio
import io
import json
import os
import platform
import socket
import zipfile
from pathlib import Path

import pytest

from app.engine import (
    EngineError,
    EngineManager,
    _can_bind_tcp_port,
    _config_listen_ports,
    _drop_unavailable_inbounds,
    _can_bind_udp_port,
    _config_protocol_ports,
    diagnose_bind_failure,
    diagnose_udp_bind_failure,
    listening_udp_ports,
)
from app.models import EngineStatus


def test_status_uses_cached_managed_sing_box_process(monkeypatch):
    manager = EngineManager()
    calls = []

    def discover(config_path=None):
        calls.append(config_path)
        return [{"ProcessId": 1234, "ExecutablePath": "bin/sing-box.exe"}]

    monkeypatch.setattr(
        manager,
        "_managed_processes",
        discover,
    )

    assert manager.status().running is False
    assert calls == []

    asyncio.run(manager.refresh_runtime_status())
    status = manager.status()

    assert status.running is True
    assert status.pid == 1234
    assert status.last_error is None
    assert calls == [None]


def test_stop_cleans_managed_orphans_when_no_tracked_process(monkeypatch):
    manager = EngineManager()
    calls = []
    monkeypatch.setattr(manager, "_kill_managed_orphans", lambda keep_pid=None, config_path=None: calls.append((keep_pid, config_path)))

    asyncio.run(manager.stop())

    assert calls == [(None, None)]


def test_stop_can_target_config_specific_orphans(monkeypatch):
    manager = EngineManager()
    calls = []
    test_config = Path("config/sing-box-test.json")
    monkeypatch.setattr(manager, "_kill_managed_orphans", lambda keep_pid=None, config_path=None: calls.append((keep_pid, config_path)))

    asyncio.run(manager.stop(config_path=test_config))

    assert calls == [(None, test_config)]


def test_concurrent_start_stop_does_not_corrupt_process(monkeypatch):
    manager = EngineManager()
    test_config = Path("config/sing-box.json")

    class FakeProc:
        pid = 4321

        def __init__(self):
            self.returncode = None
            self.stderr = io.BytesIO()

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = 0

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

    async def run():
        monkeypatch.setattr(manager, "ensure_binary", lambda: asyncio.sleep(0, result=Path("sing-box.exe")))
        monkeypatch.setattr(manager, "_kill_managed_orphans", lambda keep_pid=None, config_path=None: None)
        monkeypatch.setattr("app.engine._unavailable_ports", lambda ports: [])
        monkeypatch.setattr("app.engine.subprocess.Popen", lambda *args, **kwargs: FakeProc())
        await asyncio.gather(
            manager.start(test_config, check=False, settle_seconds=0.01),
            manager.stop(config_path=test_config),
        )

    asyncio.run(run())
    assert manager.process is None


def test_config_listen_ports_includes_inbounds_and_clash_api(tmp_path):
    config_path = tmp_path / "sing-box.json"
    config_path.write_text(
        json.dumps(
            {
                "inbounds": [
                    {"type": "mixed", "listen_port": 8001},
                    {"type": "mixed", "listen_port": 8002},
                ],
                "experimental": {
                    "clash_api": {
                        "external_controller": "127.0.0.1:10000",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert _config_listen_ports(config_path) == [8001, 8002, 10000]


def test_start_fails_before_popen_when_config_ports_are_unavailable(monkeypatch, tmp_path):
    manager = EngineManager()
    config_path = tmp_path / "sing-box.json"
    config_path.write_text(json.dumps({"inbounds": [{"listen_port": 8001}]}), encoding="utf-8")
    popen_called = False

    def fake_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("Popen should not be called when ports are unavailable")

    async def run():
        monkeypatch.setattr(manager, "ensure_binary", lambda: asyncio.sleep(0, result=Path("sing-box.exe")))
        monkeypatch.setattr(manager, "_kill_managed_orphans", lambda keep_pid=None, config_path=None: None)
        monkeypatch.setattr("app.engine._unavailable_ports", lambda ports: ports)
        monkeypatch.setattr("app.engine.subprocess.Popen", fake_popen)
        with pytest.raises(EngineError, match="Ports are not available: 8001"):
            await manager.start(config_path, check=False, settle_seconds=0, port_wait_timeout=0)

    asyncio.run(run())
    assert not popen_called


def test_drop_unavailable_inbounds_prunes_inbounds_and_rules():
    config = {
        "inbounds": [
            {"type": "mixed", "tag": "port-8001", "listen_port": 8001},
            {"type": "mixed", "tag": "port-8002", "listen_port": 8002},
        ],
        "outbounds": [{"type": "direct", "tag": "direct"}],
        "route": {
            "rules": [
                {"inbound": ["port-8001"], "action": "sniff"},
                {"inbound": ["port-8001"], "action": "route", "outbound": "node-a"},
                {"inbound": ["port-8002"], "action": "sniff"},
                {"inbound": ["port-8002"], "action": "route", "outbound": "node-b"},
            ],
            "final": "direct",
        },
    }

    trimmed, dropped = _drop_unavailable_inbounds(config, {8001})

    assert dropped == [8001]
    assert [inbound["listen_port"] for inbound in trimmed["inbounds"]] == [8002]
    assert [rule["inbound"] for rule in trimmed["route"]["rules"]] == [["port-8002"], ["port-8002"]]
    # The source config must not be mutated in place.
    assert len(config["inbounds"]) == 2
    assert len(config["route"]["rules"]) == 4


def test_start_skips_occupied_inbound_and_launches_remaining(monkeypatch, tmp_path):
    manager = EngineManager()
    config_path = tmp_path / "sing-box.json"
    config_path.write_text(
        json.dumps(
            {
                "inbounds": [
                    {"type": "mixed", "tag": "port-8001", "listen_port": 8001},
                    {"type": "mixed", "tag": "port-8002", "listen_port": 8002},
                ],
                "route": {
                    "rules": [
                        {"inbound": ["port-8001"], "action": "route", "outbound": "a"},
                        {"inbound": ["port-8002"], "action": "route", "outbound": "b"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    class FakeProc:
        pid = 4321
        returncode = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

    started = {}

    def fake_popen(*args, **kwargs):
        started["called"] = True
        return FakeProc()

    async def run():
        monkeypatch.setattr(manager, "ensure_binary", lambda: asyncio.sleep(0, result=Path("sing-box.exe")))
        monkeypatch.setattr(manager, "_kill_managed_orphans", lambda keep_pid=None, config_path=None: None)
        # 8001 is held by a foreign process; 8002 is free.
        monkeypatch.setattr("app.engine._unavailable_ports", lambda ports: [8001])
        monkeypatch.setattr("app.engine.subprocess.Popen", fake_popen)
        await manager.start(config_path, check=False, settle_seconds=0, port_wait_timeout=0)

    asyncio.run(run())

    assert started.get("called") is True
    assert manager.skipped_ports == [8001]
    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert [inbound["listen_port"] for inbound in written["inbounds"]] == [8002]
    assert written["route"]["rules"] == [{"inbound": ["port-8002"], "action": "route", "outbound": "b"}]
    assert manager.status().skipped_ports == [8001]


def test_managed_processes_parses_linux_ps_output(monkeypatch):
    config_path = Path("/tmp/sing-box-test.json")
    manager = EngineManager(config_path)
    config_text = str(config_path)

    class Completed:
        returncode = 0
        stdout = f"1234 /usr/bin/sing-box run -c {config_text}\n5678 other-process\n"

    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr("app.engine.subprocess.run", lambda *args, **kwargs: Completed())

    managed = manager._managed_processes(config_path)

    assert managed == [
        {
            "ProcessId": 1234,
            "ExecutablePath": None,
            "CommandLine": f"/usr/bin/sing-box run -c {config_text}",
        }
    ]


def test_release_asset_detects_platform_and_architecture(monkeypatch):
    manager = EngineManager()
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    release = {
        "tag_name": "v1.13.14",
        "assets": [
            {
                "name": "sing-box-1.13.14-linux-arm64.tar.gz",
                "browser_download_url": "https://example.test/sing-box.tar.gz",
            }
        ],
    }

    asset, version = manager._release_asset(release)

    assert version == "1.13.14"
    assert asset["name"] == "sing-box-1.13.14-linux-arm64.tar.gz"


def test_update_and_rollback_managed_binary(monkeypatch, tmp_path):
    manager = EngineManager(tmp_path / "sing-box.json")
    monkeypatch.setattr("app.engine.BIN_DIR", tmp_path / "bin")
    monkeypatch.setattr("app.engine.SING_BOX_CONFIG_PATH", tmp_path / "sing-box.json")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    target = manager.binary_path()
    target.parent.mkdir(parents=True)
    target.write_text("old", encoding="utf-8")

    monkeypatch.setattr(manager, "_binary_version", lambda path: "1.13.13" if path.read_text(encoding="utf-8") == "old" else "1.13.14")
    monkeypatch.setattr(
        manager,
        "_latest_release",
        lambda: asyncio.sleep(0, result={
            "tag_name": "v1.13.14",
            "assets": [{
                "name": "sing-box-1.13.14-windows-amd64.zip",
                "browser_download_url": "https://example.test/sing-box.zip",
            }],
        }),
    )

    async def fake_download(release, destination):
        destination.write_text("new", encoding="utf-8")
        return "1.13.14"

    monkeypatch.setattr(manager, "_download_release_binary", fake_download)
    monkeypatch.setattr(manager, "status", lambda: EngineStatus(running=False))

    updated = asyncio.run(manager.update_binary())

    assert updated["updated"] is True
    assert updated["current_version"] == "1.13.14"
    assert target.read_text(encoding="utf-8") == "new"
    assert manager.backup_path().read_text(encoding="utf-8") == "old"

    rolled_back = asyncio.run(manager.rollback_binary())

    assert rolled_back["rolled_back"] is True
    assert rolled_back["current_version"] == "1.13.13"
    assert target.read_text(encoding="utf-8") == "old"
    assert manager.backup_path().read_text(encoding="utf-8") == "new"


def test_extract_binary_rejects_path_traversal(tmp_path):
    archive_path = tmp_path / "sing-box.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../escape.exe", "payload")
    manager = EngineManager()

    with pytest.raises(EngineError, match="Unsafe path"):
        manager._extract_binary(archive_path, "windows")

    # Nothing must be written outside the extraction directory.
    assert not (tmp_path / "escape.exe").exists()


def test_extract_binary_returns_expected_member(tmp_path):
    archive_path = tmp_path / "sing-box.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("sing-box-1.13/sing-box.exe", "binary")
    manager = EngineManager()

    result = manager._extract_binary(archive_path, "windows")

    assert result.name == "sing-box.exe"
    assert result.read_text(encoding="utf-8") == "binary"


def test_real_tcp_port_bind_and_diagnose_detects_listener_and_release():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        assert _can_bind_tcp_port(port) is False
        diag = diagnose_bind_failure(port)
        assert diag["available"] is False
        assert diag["reason"] == "busy"
        if os.name == "nt":
            assert diag.get("owner_pid") == os.getpid()
            assert str(os.getpid()) in diag["label"]
    finally:
        sock.close()

    assert _can_bind_tcp_port(port) is True

def test_real_udp_port_bind_diagnose_and_protocol_ports(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(
        json.dumps({
            "inbounds": [
                {"type": "hysteria2", "listen_port": 18444},
                {"type": "vless", "listen_port": 18443},
                {"type": "shadowsocks", "listen_port": 18447},
            ]
        }),
        encoding="utf-8",
    )
    tcp_ports, udp_ports = _config_protocol_ports(cfg)
    assert tcp_ports == {18443, 18447}
    assert udp_ports == {18444, 18447}

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    try:
        assert _can_bind_udp_port(port) is False
        diag = diagnose_udp_bind_failure(port)
        assert diag["available"] is False
        assert diag["reason"] == "busy"
        assert port in listening_udp_ports([port], allowed_pids={os.getpid()} if os.name == "nt" else None)
    finally:
        sock.close()
    assert _can_bind_udp_port(port) is True


def test_managed_processes_windows_skips_powershell_when_no_matching_exe(monkeypatch, tmp_path):
    config_path = tmp_path / "sing-box.json"
    manager = EngineManager(config_path)
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr("app.engine._windows_pids_by_name", lambda _name: [])
    called = []
    monkeypatch.setattr("app.engine.subprocess.run", lambda *args, **kwargs: called.append(args))

    assert manager._managed_processes(config_path) == []
    assert called == []


def test_windows_process_details_filters_and_caches_per_pid(monkeypatch):
    from app import engine as engine_module

    engine_module._WINDOWS_CMDLINE_CACHE.clear()
    calls = []

    class Completed:
        returncode = 0
        stdout = json.dumps({
            "ProcessId": 9991,
            "ExecutablePath": "C:/bin/sing-box.exe",
            "CommandLine": "sing-box.exe run -c config/sing-box.json",
        })

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        return Completed()

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr("app.engine.subprocess.run", fake_run)

    first = engine_module._windows_process_details([9991])
    second = engine_module._windows_process_details([9991])
    assert len(first) == 1 and first[0]["ProcessId"] == 9991
    assert second == first
    assert len(calls) == 1
    engine_module._WINDOWS_CMDLINE_CACHE.clear()
