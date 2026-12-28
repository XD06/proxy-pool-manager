import json

from app import settings


def test_current_performance_settings_low_profile_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_CONFIG_PATH", tmp_path / "app.json")
    monkeypatch.delenv("PPM_PERFORMANCE_PROFILE", raising=False)
    monkeypatch.delenv("PPM_MAX_PORT_TEST_CONCURRENCY", raising=False)
    settings.APP_CONFIG_PATH.write_text(
        json.dumps({"performance_profile": "low"}),
        encoding="utf-8",
    )

    perf = settings.current_performance_settings()

    assert perf.profile == "low"
    assert perf.max_node_test_concurrency == 16
    assert perf.node_test_batch_size == 50
    assert perf.max_port_test_concurrency == 8
    assert perf.max_proxycheck_concurrency == 2
    assert perf.max_geoip_concurrency == 2
    assert perf.state_save_debounce_ms == 1000


def test_current_performance_settings_env_overrides_are_clamped(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_CONFIG_PATH", tmp_path / "app.json")
    monkeypatch.setenv("PPM_PERFORMANCE_PROFILE", "low")
    monkeypatch.setenv("PPM_MAX_PORT_TEST_CONCURRENCY", "9999")
    monkeypatch.setenv("PPM_STATE_SAVE_DEBOUNCE_MS", "-50")

    perf = settings.current_performance_settings()

    assert perf.profile == "low"
    assert perf.max_port_test_concurrency == 128
    assert perf.state_save_debounce_ms == 0


def test_current_performance_settings_normal_profile_batches_large_node_sets(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_CONFIG_PATH", tmp_path / "app.json")
    monkeypatch.delenv("PPM_PERFORMANCE_PROFILE", raising=False)
    monkeypatch.delenv("PPM_NODE_TEST_BATCH_SIZE", raising=False)

    perf = settings.current_performance_settings()

    assert perf.profile == "normal"
    assert perf.node_test_batch_size == 100
    assert perf.traffic_sample_interval_seconds == 3
    assert perf.go_memlimit == ""
    assert settings.go_subprocess_env() is None


def test_current_performance_settings_ultra_low_profile_and_go_memlimit(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_CONFIG_PATH", tmp_path / "app.json")
    for env_key in (
        "PPM_PERFORMANCE_PROFILE",
        "PPM_GO_MEMLIMIT",
        "PPM_GO_GC",
        "PPM_TRAFFIC_SAMPLE_INTERVAL",
        "PPM_RUNTIME_POLL_INTERVAL",
        "GOMEMLIMIT",
        "GOGC",
    ):
        monkeypatch.delenv(env_key, raising=False)
    settings.APP_CONFIG_PATH.write_text(
        json.dumps({"performance_profile": "ultra_low"}),
        encoding="utf-8",
    )

    perf = settings.current_performance_settings()
    assert perf.profile == "ultra_low"
    assert perf.max_node_test_concurrency == 6
    assert perf.node_test_batch_size == 20
    assert perf.max_port_test_concurrency == 4
    assert perf.max_proxycheck_concurrency == 1
    assert perf.max_geoip_concurrency == 1
    assert perf.state_save_debounce_ms == 2000
    assert perf.job_retention_minutes == 20
    assert perf.max_jobs_per_type == 8
    assert perf.traffic_sample_interval_seconds == 10
    assert perf.runtime_poll_interval_seconds == 10
    assert perf.go_memlimit == "96MiB"
    assert perf.go_gc == 50

    env = settings.go_subprocess_env()
    assert env is not None
    assert env["GOMEMLIMIT"] == "96MiB"
    assert env["GOGC"] == "50"

    # Explicit user GOMEMLIMIT in process environment must be respected.
    monkeypatch.setenv("GOMEMLIMIT", "128MiB")
    env2 = settings.go_subprocess_env()
    assert env2 is not None
    assert env2["GOMEMLIMIT"] == "128MiB"


def test_pool_router_and_proxycheck_prefer_bin_directory(tmp_path, monkeypatch):
    from app import pool_router as pr_mod
    from app import proxy_check as pc_mod

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setattr(pr_mod, "BIN_DIR", bin_dir)
    monkeypatch.setattr(pr_mod, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(pc_mod, "BIN_DIR", bin_dir)
    monkeypatch.setattr(pc_mod, "PROXYCHECK_DIR", tmp_path / "proxycheck-api")
    monkeypatch.delenv("PPM_POOL_ROUTER_PATH", raising=False)
    monkeypatch.delenv("PROXYCHECK_BIN", raising=False)

    suffix = ".exe" if pr_mod.platform.system().lower() == "windows" else ""
    pr_bin = bin_dir / f"pool-router{suffix}"
    pc_bin = bin_dir / f"proxycheck{suffix}"
    pr_bin.write_bytes(b"bin")
    pc_bin.write_bytes(b"bin")

    mgr = pr_mod.PoolRouterManager(tmp_path / "pool-router.json")
    assert mgr.binary_path() == pr_bin
    assert pc_mod.proxycheck_binary_path() == pc_bin
