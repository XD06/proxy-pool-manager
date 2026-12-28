import time

from app.traffic import TrafficStore


def test_traffic_store_aggregates_counter_deltas_and_never_records_negative_values(tmp_path):
    store = TrafficStore(tmp_path / "traffic.db")
    now = int(time.time())
    store.sample(source_key="listener:port-8001", entity_type="port", entity_id="8001", upload=100, download=200, active=2, now=now)
    store.sample(source_key="listener:port-8001", entity_type="port", entity_id="8001", upload=160, download=260, active=3, now=now + 20)
    store.sample(source_key="listener:port-8001", entity_type="port", entity_id="8001", upload=10, download=20, active=1, now=now + 30)

    detail = store.detail("port", "8001", 10_000_000)

    assert detail["upload"] == 60
    assert detail["download"] == 60
    assert max(item["active_peak"] for item in detail["series"]) == 3


def test_traffic_store_filters_events_without_storing_request_data(tmp_path):
    store = TrafficStore(tmp_path / "traffic.db")
    store.event("pool_advanced", "Advanced next selection", entity_type="pool", entity_id="pool-a", now=1_700_000_001)
    store.event("pool_created", "Created pool", entity_type="pool", entity_id="pool-b", now=1_700_000_002)

    events = store.events(entity_type="pool", entity_id="pool-a")

    assert [item["event_type"] for item in events] == ["pool_advanced"]


def test_traffic_prune_removes_only_rows_older_than_retention(tmp_path):
    store = TrafficStore(tmp_path / "traffic.db")
    now = int(time.time())
    store.sample(source_key="listener:port-8001", entity_type="port", entity_id="8001", upload=10, download=5, active=1, now=now - 1)
    store.sample(source_key="listener:port-8001", entity_type="port", entity_id="8001", upload=20, download=10, active=1, now=now)
    store.sample(source_key="listener:port-8002", entity_type="port", entity_id="8002", upload=10, download=5, active=1, now=now - 40 * 86_400)
    store.sample(source_key="listener:port-8002", entity_type="port", entity_id="8002", upload=20, download=10, active=1, now=now - 40 * 86_400 + 30)
    store.event("pool_created", "old event", now=now - 40 * 86_400)
    store.event("pool_created", "new event", now=now)

    removed = store.prune(now=now)

    assert removed == 1
    assert store.detail("port", "8001", 86_400)["upload"] == 10
    assert store.detail("port", "8002", 10_000_000)["series"] == []
    assert [item["message"] for item in store.events(limit=10)] == ["new event"]


def test_traffic_store_record_deltas_includes_relay_in_overview_and_entities(tmp_path):
    store = TrafficStore(tmp_path / "traffic.db")
    now = int(time.time())
    store.record_deltas(
        [
            ("relay", "route-jp", 400, 1200, 2),
            ("node", "node-jp", 400, 1200, 2),
        ],
        now=now,
    )
    store.record_deltas(
        [
            ("relay", "route-jp", 100, 300, 1),
        ],
        now=now + 10,
    )

    overview = store.overview(3600)
    assert overview["upload"] == 500
    assert overview["download"] == 1500
    assert overview["active"] == 2

    relays = store.entities("relay", 3600)
    assert len(relays) == 1
    assert relays[0]["entity_id"] == "route-jp"
    assert relays[0]["upload"] == 500
    assert relays[0]["download"] == 1500

    detail = store.detail("relay", "route-jp", 3600)
    assert detail["upload"] == 500
    assert detail["download"] == 1500


def test_traffic_store_skips_zero_rows_and_cleans_legacy_zero_buckets(tmp_path):
    db_path = tmp_path / "traffic.db"
    store = TrafficStore(db_path)
    now = int(time.time())
    store.sample(source_key="listener:port-8001", entity_type="port", entity_id="8001", upload=0, download=0, active=0, now=now)
    store.record_deltas(
        [
            ("relay", "idle-route", 0, 0, 0),
            ("relay", "busy-route", 300, 900, 1),
        ],
        now=now,
    )

    relays = store.entities("relay", 3600)
    assert [row["entity_id"] for row in relays] == ["busy-route"]
    assert store.entities("port", 3600) == []
    assert store.detail("relay", "idle-route", 3600)["series"] == []

    # Simulate legacy zero-only rows written before the fix and confirm re-init cleans them.
    with store._connect() as db:
        db.execute(
            "INSERT INTO traffic_bucket(entity_type, entity_id, bucket_start, upload, download, selections, active_peak) "
            "VALUES ('relay', 'legacy-idle', ?, 0, 0, 0, 0)",
            (now - (now % 60),),
        )
    reopened = TrafficStore(db_path)
    assert reopened.detail("relay", "legacy-idle", 3600)["series"] == []
    assert [row["entity_id"] for row in reopened.entities("relay", 3600)] == ["busy-route"]
