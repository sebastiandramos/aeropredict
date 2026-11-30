"""Tests for the optional Neon adapter (no network, no real client)."""

from __future__ import annotations

import sqlite3
import sys
import types
from typing import Any

import pytest

from aeropredict import storage_factory
from aeropredict.storage_factory import get_storage_backend, reset_backends
from aeropredict.storage_neon import NeonBackend


class FakePsycopg2(types.ModuleType):
    """Stand-in for the lazily imported psycopg2 client."""

    def __init__(self) -> None:
        super().__init__("psycopg2")
        self.calls: list[str] = []
        self.connection = object()

    def connect(self, dsn: str) -> Any:
        self.calls.append(dsn)
        return self.connection


class SQLiteConnection:
    """sqlite3 stand-in with psycopg2's ``%s`` placeholders translated to ``?``."""

    def __init__(self) -> None:
        self.raw = sqlite3.connect(":memory:", check_same_thread=False)
        self.raw.row_factory = sqlite3.Row
        self.statements: list[str] = []
        self.closed = False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        self.statements.append(sql)
        if "information_schema.tables" in sql:
            sql = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
            params = (params[0],)
        return self.raw.execute(sql.replace("%s", "?"), params)

    def commit(self) -> None:
        self.raw.commit()

    def close(self) -> None:
        self.closed = True
        self.raw.close()


@pytest.fixture
def sqlite_backend():
    conn = SQLiteConnection()
    reset_backends()
    backend = NeonBackend(
        "postgresql://fake", owned_groups=("feature_store",), connection_factory=lambda: conn
    )
    yield backend, conn
    reset_backends()


# ── Brief assertions (kept verbatim) ────────────────────────────────────────


def test_neon_requires_url(monkeypatch):
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="NEON_DATABASE_URL"):
        NeonBackend()


# ── Adapter behaviour ───────────────────────────────────────────────────────


def test_constructor_has_no_io_and_exposes_protocol(monkeypatch):
    fake_client = FakePsycopg2()
    monkeypatch.setitem(sys.modules, "psycopg2", fake_client)
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://fake")

    backend = NeonBackend()

    assert backend.name == "neon"
    assert fake_client.calls == []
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


def test_client_is_imported_only_when_connecting(monkeypatch):
    fake_client = FakePsycopg2()
    monkeypatch.setitem(sys.modules, "psycopg2", fake_client)
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://fake/example")

    backend = NeonBackend()
    connection = backend._connect()

    assert fake_client.calls == ["postgresql://fake/example"]
    assert connection is fake_client.connection
    assert backend._connect() is connection


def test_only_explicitly_routed_groups_are_owned(monkeypatch):
    monkeypatch.delenv("FREE_ROUTES", raising=False)
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://fake")
    backend = NeonBackend()
    rows = [{"flight_date": "2026-11-29", "value": 1}]

    with pytest.raises(ValueError, match="neon"):
        backend.upsert_entity("feature_store", rows, ("flight_date",))

    monkeypatch.setenv("FREE_ROUTES", "feature_store:neon")
    owned = NeonBackend(connection_factory=lambda: SQLiteConnection())
    assert owned.write_aggregate("feature_store", rows, ("flight_date",)) == 1
    with pytest.raises(ValueError, match="neon"):
        owned.write_aggregate("derived", rows, ("flight_date",))


def test_unowned_groups_are_rejected_before_connecting(monkeypatch):
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://fake")
    monkeypatch.delenv("FREE_ROUTES", raising=False)
    backend = NeonBackend()

    def fail_connect() -> None:
        raise AssertionError("no connection for an unowned group")

    monkeypatch.setattr(backend, "_connect", fail_connect)
    rows = [{"flight_date": "2026-11-29", "value": 1}]
    for call in (
        lambda: backend.write_raw("raw", rows, ("flight_date",)),
        lambda: backend.upsert_entity("ops", rows, ("flight_date",)),
        lambda: backend.write_aggregate("derived", rows, ("flight_date",)),
        lambda: backend.write_feature_row("feature_store", rows, ("flight_date",)),
        lambda: backend.query("raw", {}, ("value",), 10),
        lambda: backend.count("ops", {}),
        lambda: backend.max("derived", "value", {}),
        lambda: list(backend.iterate("feature_store", {}, 10)),
        lambda: backend.get_checkpoint("bronze_extract", "2026-11-29"),
        lambda: backend.set_checkpoint("bronze_extract", "2026-11-29", "v"),
        lambda: backend.get_user_by_email("a@example.com"),
        lambda: backend.write_prediction({"request_id": "r1"}),
        lambda: backend.write_alert({"alert_id": "a1"}),
        lambda: backend.delete_entity("raw", {"flight_date": "2026-11-29"}),
        lambda: backend.delete_all("raw"),
    ):
        with pytest.raises(ValueError, match="neon"):
            call()


def test_routed_writes_are_idempotent_and_query_methods_work(sqlite_backend):
    backend, conn = sqlite_backend
    rows = [
        {"flight_date": "2026-11-29", "airport": "LEMD", "total": "2"},
        {"flight_date": "2026-11-28", "airport": "LEBL", "total": "5"},
    ]

    assert backend.write_aggregate("feature_store", rows, ("flight_date", "airport")) == 2
    rows[0]["total"] = "3"
    assert backend.upsert_entity("feature_store", rows, ("flight_date", "airport")) == 2
    assert backend.count("feature_store", {}) == 2
    assert backend.query(
        "feature_store", {"flight_date": "2026-11-29"}, ("airport", "total"), 10
    ) == [{"airport": "LEMD", "total": "3"}]
    assert backend.max("feature_store", "total", {}) == "5"
    assert sorted(
        (row["flight_date"], row["total"]) for row in backend.iterate("feature_store", {}, 1)
    ) == [("2026-11-28", "5"), ("2026-11-29", "3")]
    assert conn.closed is False


def test_delete_entity_removes_routed_rows(sqlite_backend):
    backend, _ = sqlite_backend
    backend.write_aggregate(
        "feature_store",
        [
            {"flight_date": "2026-11-29", "total": "1"},
            {"flight_date": "2026-11-28", "total": "2"},
        ],
        ("flight_date",),
    )
    assert backend.delete_entity("feature_store", {"flight_date": "2026-11-29"}) == 1
    assert backend.count("feature_store", {}) == 1
    assert backend.query("feature_store", {}, ("flight_date",), 10) == [
        {"flight_date": "2026-11-28"}
    ]


def test_delete_all_removes_routed_feature_rows(sqlite_backend):
    backend, _ = sqlite_backend
    backend.write_aggregate(
        "feature_store",
        [
            {"flight_number": "IB1", "scheduled_local": "2026-11-29T10:00:00"},
            {"flight_number": "IB2", "scheduled_local": "2026-11-29T11:00:00"},
        ],
        ("flight_number", "scheduled_local"),
    )
    assert backend.delete_all("feature_store") == 2
    assert backend.count("feature_store", {}) == 0


def test_delete_older_than_ignores_non_retention_group(sqlite_backend):
    backend, _ = sqlite_backend
    backend.retention_group = "feature_store"
    assert backend.delete_older_than("2026-10-30") == 0


def test_delete_older_than_ops_removes_old_aena_rows():
    conn = SQLiteConnection()
    backend = NeonBackend(
        "postgresql://fake", owned_groups=("ops",), connection_factory=lambda: conn
    )
    backend.retention_group = "ops"
    conn.raw.execute(
        "CREATE TABLE ops (_rowid INTEGER PRIMARY KEY AUTOINCREMENT, scheduled_local TEXT)"
    )
    conn.raw.executemany(
        "INSERT INTO ops (scheduled_local) VALUES (?)",
        [("2026-11-21",), ("2026-11-22",)],
    )
    conn.raw.commit()

    assert backend.delete_older_than("2026-11-22") == 1
    rows = conn.raw.execute("SELECT scheduled_local FROM ops ORDER BY scheduled_local").fetchall()
    assert [row[0] for row in rows] == ["2026-11-22"]
    assert any("ix_ops_scheduled_local" in sql for sql in conn.statements)


def test_delete_older_than_rejects_unowned_group_before_connecting(sqlite_backend, monkeypatch):
    backend, _ = sqlite_backend
    backend.retention_group = "ops"

    def fail_connect():
        raise AssertionError("no connection for an unowned group")

    monkeypatch.setattr(backend, "_connect", fail_connect)
    with pytest.raises(ValueError, match="neon"):
        backend.delete_older_than("2026-11-22")


def test_add_column_ddl_declares_a_sql_type(sqlite_backend):
    backend, conn = sqlite_backend

    backend.write_aggregate(
        "feature_store", [{"flight_date": "2026-11-29", "total": "1"}], ("flight_date",)
    )

    adds = [sql for sql in conn.statements if "ADD COLUMN" in sql]
    assert adds
    assert all(sql.endswith(" TEXT") for sql in adds)


def test_write_raw_when_raw_is_explicitly_routed_to_neon(monkeypatch):
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://fake")
    monkeypatch.setenv("FREE_ROUTES", "raw:neon")
    conn = SQLiteConnection()
    backend = NeonBackend(connection_factory=lambda: conn)

    rows = [{"flight_date": "2026-11-29", "icao24": "abc"}]
    assert backend.write_raw("raw", rows, ("flight_date", "icao24")) == 1
    assert backend.count("raw", {"flight_date": "2026-11-29"}) == 1
    assert backend.query("raw", {}, ("icao24",), 10) == [{"icao24": "abc"}]


def test_checkpoint_and_state_writes_when_explicitly_routed(monkeypatch):
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://fake")
    monkeypatch.setenv("FREE_ROUTES", "checkpoints:neon,users:neon,predictions:neon,alerts:neon")
    conn = SQLiteConnection()
    backend = NeonBackend(connection_factory=lambda: conn)

    backend.set_checkpoint("bronze_extract", "2026-11-29", ["LEMD"])
    assert backend.get_checkpoint("bronze_extract", "2026-11-29") == ["LEMD"]
    user = {"email": "a@example.com", "user_id": "u1"}
    assert backend.upsert_entity("users", [user], ("email",)) == 1
    assert backend.get_user_by_email("a@example.com")["user_id"] == "u1"
    assert backend.write_prediction({"request_id": "r1", "delay": 3}) == 1
    assert backend.write_alert({"alert_id": "a1", "severity": "high"}) == 1
    assert backend.count("predictions", {"request_id": "r1"}) == 1
    assert backend.count("alerts", {"alert_id": "a1"}) == 1


def test_factory_returns_real_adapter_and_validates_before_first_use(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "feature_store:neon")
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)
    reset_backends()

    backend = get_storage_backend("feature_store")

    assert type(backend) is NeonBackend
    assert storage_factory.NeonBackend is NeonBackend
    assert backend.name == "neon"
    with pytest.raises(ValueError, match="NEON_DATABASE_URL"):
        backend.write_feature_row("feature_store", [{"day": "2026-11-29"}], ("day",))
    reset_backends()
