"""Tests for the medallion adapter wrapping the existing storage stack."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aeropredict import storage_factory
from aeropredict.storage_factory import get_storage_backend, reset_backends
from aeropredict.storage_medallion import MedallionBackend


class FakeCursor:
    """Minimum psycopg2-compatible cursor with recorded statements."""

    def __init__(self, conn):
        self.conn = conn
        self.description = [(name,) for name in conn.columns]
        self._rows = conn.rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        if "LIMIT" in sql:
            limit = params[-2] if "OFFSET" in sql else params[-1]
            offset = params[-1] if "OFFSET" in sql else 0
            self._rows = self.conn.rows[offset : offset + limit]
        else:
            self._rows = self.conn.rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows
        self.executed = []

    def cursor(self):
        return FakeCursor(self)


class FakeMongoCursor:
    def __init__(self, docs, calls):
        self.docs = docs
        self.calls = calls

    def limit(self, limit):
        self.calls.append(("limit", limit))
        return self

    def batch_size(self, batch_size):
        self.calls.append(("batch_size", batch_size))
        return self

    def __iter__(self):
        return iter(self.docs)


class FakeCollection:
    def __init__(self, docs, value=None):
        self.docs = docs
        self.value = value
        self.calls = []

    def find(self, filters, projection=None):
        self.calls.append(("find", filters, projection))
        return FakeMongoCursor(self.docs, self.calls)

    def count_documents(self, filters):
        self.calls.append(("count_documents", filters))
        return len(self.docs)

    def find_one(self, filters, projection=None, sort=None):
        self.calls.append(("find_one", filters, projection, sort))
        return {next(iter(projection)): self.value} if projection else None


def test_backend_exposes_full_protocol_surface():
    backend = MedallionBackend()
    for method in (
        "write_raw",
        "upsert_entity",
        "write_aggregate",
        "write_feature_row",
        "get_checkpoint",
        "set_checkpoint",
        "get_user_by_email",
        "write_prediction",
        "write_alert",
        "query",
        "count",
        "max",
        "iterate",
        "delete_entity",
        "delete_all",
        "delete_older_than",
    ):
        assert callable(getattr(backend, method))


def test_delete_all_rejects_before_connecting(monkeypatch):
    def fail_connect():
        raise AssertionError("no connection for a whole-table delete")

    monkeypatch.setattr("aeropredict.storage_medallion._get_conn", fail_connect)
    with pytest.raises(ValueError, match="delete"):
        MedallionBackend().delete_all("feature_store")
    with pytest.raises(ValueError, match="Unsupported medallion storage group"):
        MedallionBackend().delete_all("unknown")


def test_delete_older_than_ops_prunes_aena_by_scheduled_local(monkeypatch):
    calls: list[tuple] = []

    class FakeCollection:
        def create_index(self, field):
            calls.append(("index", field))

        def delete_many(self, filters):
            calls.append(("delete", filters))
            return SimpleNamespace(deleted_count=2)

    monkeypatch.setattr(
        "aeropredict.storage_medallion.storage_silver._get_aena_collection",
        lambda: FakeCollection(),
    )
    backend = MedallionBackend()
    backend.retention_group = "ops"

    assert backend.delete_older_than("2026-11-22") == 2
    assert calls == [
        ("index", "scheduled_local"),
        ("delete", {"scheduled_local": {"$lt": "2026-11-22"}}),
    ]


def test_delete_older_than_raw_prunes_delta_by_ingestion_date(monkeypatch):
    predicates: list[str] = []

    class FakeDeltaTable:
        def delete(self, predicate):
            predicates.append(predicate)
            return {"num_deleted_rows": 3}

    monkeypatch.setattr(
        "aeropredict.storage_medallion._delta_table", lambda root: FakeDeltaTable()
    )
    backend = MedallionBackend()
    backend.retention_group = "raw"

    assert backend.delete_older_than("2026-10-30") == 3
    assert predicates == ["ingestion_date < '2026-10-30'"]


def test_delete_older_than_rejects_bad_cutoff_before_any_delete(monkeypatch):
    def fail_delete(*args, **kwargs):
        raise AssertionError("no delete with an invalid cutoff")

    monkeypatch.setattr(
        "aeropredict.storage_medallion.storage_silver._get_aena_collection", fail_delete
    )
    backend = MedallionBackend()
    backend.retention_group = "ops"
    with pytest.raises(ValueError, match="cutoff"):
        backend.delete_older_than("not-a-date")


def test_medallion_delegates_checkpoint(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "aeropredict.storage_medallion.get_checkpoint_value",
        lambda c, k: calls.append((c, k)) or "v",
    )
    backend = MedallionBackend()
    assert backend.get_checkpoint("bronze_extract", "2026-11-29") == "v"
    assert calls == [("bronze_extract", "2026-11-29")]


def test_medallion_delegates_checkpoint_write(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "aeropredict.storage_medallion.set_checkpoint_value",
        lambda c, k, v: calls.append((c, k, v)),
    )
    MedallionBackend().set_checkpoint("bronze_extract", "2026-11-29", ["LEMD"])
    assert calls == [("bronze_extract", "2026-11-29", ["LEMD"])]


def test_factory_returns_real_adapter_without_free_credentials(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "medallion")
    for name in (
        "ATLAS_URI",
        "ATLAS_TIER",
        "TURSO_DATABASE_URL",
        "TURSO_AUTH_TOKEN",
        "MOTHERDUCK_TOKEN",
        "NEON_DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_backends()
    backend = get_storage_backend("raw")
    assert type(backend) is MedallionBackend
    assert storage_factory.MedallionBackend is MedallionBackend
    assert backend.name == "medallion"
    reset_backends()


def test_get_user_by_email_delegates_to_persistence(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "aeropredict.app.persistence.get_user_by_email",
        lambda email: seen.append(email) or {"email": email},
    )
    assert MedallionBackend().get_user_by_email("a@example.com") == {"email": "a@example.com"}
    assert seen == ["a@example.com"]


def test_write_alert_delegates_to_persistence(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "aeropredict.app.persistence.insert_alert",
        lambda **kwargs: captured.update(kwargs) or 7,
    )
    row = {
        "user_id": "u1",
        "flight_key": "IB123",
        "severity": "high",
        "delay_minutes_predicted": 25.0,
        "factor_jsonb": {"weather": "storm"},
        "email_sent": True,
    }
    assert MedallionBackend().write_alert(row) == 7
    assert captured == row


def test_write_prediction_delegates_to_existing_archiver(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "aeropredict.api.server._log_prediction_to_db",
        lambda **kwargs: captured.update(kwargs),
    )
    row = {
        "request_id": "req-1",
        "model_version": "v1",
        "flight_features": {"hour": 8},
        "predicted_delay_minutes": 12.5,
        "predicted_eta": "2026-11-29T10:00:00Z",
    }
    assert MedallionBackend().write_prediction(row) == 1
    assert captured == row


def test_delete_entity_delegates_to_subscription_persistence(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        "aeropredict.app.persistence.delete_subscription",
        lambda user_id, flight_key: calls.append((user_id, flight_key)) or True,
    )
    filters = {"user_id": "u1", "flight_key": "IB123"}
    assert MedallionBackend().delete_entity("subscriptions", filters) == 1
    assert calls == [("u1", "IB123")]
    with pytest.raises(ValueError, match="flight_key"):
        MedallionBackend().delete_entity("subscriptions", {"user_id": "u1"})


def test_upsert_entity_delegates_to_silver_writer(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "aeropredict.opensky.storage_silver.write_metar",
        lambda rows: seen.append(rows) or len(rows),
    )
    rows = [{"icao_id": "LEMD", "raw": "METAR"}]
    assert MedallionBackend().upsert_entity("metar", rows, ("icao_id",)) == 1
    assert seen == [rows]


def test_write_aggregate_delegates_to_gold_writer(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "aeropredict.opensky.storage_gold.write_aircraft_gold",
        lambda rows: seen.append(rows) or len(rows),
    )
    rows = [{"registration": "EC-ABC"}]
    assert MedallionBackend().write_aggregate("aircraft", rows, ("registration",)) == 1
    assert seen == [rows]


def test_write_raw_delegates_to_bronze_writer(monkeypatch):
    monkeypatch.setenv("OPENSKY_DELTA_ROOT", "data/raw-test")
    reset_backends()
    seen = []
    monkeypatch.setattr(
        "aeropredict.opensky.storage.write_raw",
        lambda *args: seen.append(args) or len(args[2]),
    )
    rows = [{"icao24": "abc"}]
    assert MedallionBackend().write_raw("raw", rows, ("icao24",)) == 1
    assert seen == [("raw", None, rows, "data/raw-test")]


def test_query_and_count_delegate_to_gold_connection(monkeypatch):
    conn = FakeConn(["flight_date", "total"], [("2026-11-29", 3)])
    monkeypatch.setattr("aeropredict.storage_medallion._get_conn", lambda: conn)
    backend = MedallionBackend()
    rows = backend.query("derived", {"flight_date": "2026-11-29"}, ("flight_date", "total"), 10)
    assert rows == [{"flight_date": "2026-11-29", "total": 3}]
    sql, params = conn.executed[-1]
    assert "FROM gold.daily_airport_traffic" in sql
    assert params == ["2026-11-29", 10]
    count_conn = FakeConn(["n"], [(3,)])
    monkeypatch.setattr("aeropredict.storage_medallion._get_conn", lambda: count_conn)
    assert backend.count("derived", {"flight_date": "2026-11-29"}) == 3
    sql, params = count_conn.executed[-1]
    assert sql.startswith("SELECT COUNT(*) FROM gold.daily_airport_traffic")
    assert params == ["2026-11-29"]


def test_max_delegates_to_gold_connection(monkeypatch):
    conn = FakeConn(["maximum"], [("2026-11-29",)])
    monkeypatch.setattr("aeropredict.storage_medallion._get_conn", lambda: conn)
    assert MedallionBackend().max("feature_store", "scheduled_local", {}) == "2026-11-29"
    sql, params = conn.executed[-1]
    assert 'SELECT MAX("scheduled_local") FROM gold.feature_store' in sql
    assert params == []


def test_iterate_delegates_to_gold_connection(monkeypatch):
    conn = FakeConn(["icao24", "flight_date"], [("abc", "2026-11-29")])
    monkeypatch.setattr("aeropredict.storage_medallion._get_conn", lambda: conn)
    rows = list(MedallionBackend().iterate("feature_store", {}, 1))
    assert rows == [{"icao24": "abc", "flight_date": "2026-11-29"}]
    sql, params = conn.executed[0]
    assert "OFFSET" in sql
    assert params == [1, 0]
    assert conn.executed[1][1] == [1, 1]


def test_query_count_max_and_iterate_delegate_to_silver_collection(monkeypatch):
    col = FakeCollection([{"icao24": "abc", "flight_date": "2026-11-29"}], value="abc")
    collected = []
    monkeypatch.setattr(
        "aeropredict.storage_medallion._get_silver_collection",
        lambda name: collected.append(name) or col,
    )
    backend = MedallionBackend()
    assert backend.query("ops", {"flight_date": "2026-11-29"}, ("icao24",), 5) == [
        {"icao24": "abc", "flight_date": "2026-11-29"}
    ]
    assert backend.count("ops", {"flight_date": "2026-11-29"}) == 1
    assert backend.max("ops", "icao24", {}) == "abc"
    assert list(backend.iterate("ops", {}, 5)) == col.docs
    assert collected == ["flights"] * 4
    assert ("limit", 5) in col.calls
    assert ("batch_size", 5) in col.calls


def test_unknown_group_is_rejected_before_connecting(monkeypatch):
    def fail():
        raise AssertionError("no connection should be opened")

    monkeypatch.setattr("aeropredict.storage_medallion._get_conn", fail)
    monkeypatch.setattr("aeropredict.storage_medallion._get_silver_collection", fail)
    with pytest.raises(ValueError, match="bogus"):
        MedallionBackend().query("bogus", {}, (), 10)
    with pytest.raises(ValueError, match="bogus"):
        MedallionBackend().delete_entity("bogus", {"user_id": "u1"})
