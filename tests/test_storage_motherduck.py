"""Tests for the optional MotherDuck adapter (no network, no real client)."""

from __future__ import annotations

import sqlite3
import sys
import types
from typing import Any

import pytest

from aeropredict import storage_factory
from aeropredict.storage_factory import get_storage_backend, reset_backends
from aeropredict.storage_motherduck import MotherDuckBackend


class FakeDuckDB(types.ModuleType):
    """Stand-in for the lazily imported duckdb client."""

    def __init__(self) -> None:
        super().__init__("duckdb")
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.connection = object()

    def connect(self, database: str = "md:", config: dict[str, Any] | None = None) -> Any:
        self.calls.append((database, config))
        return self.connection


class SQLiteConnection:
    """sqlite3 stand-in; the adapter's SQL is compatible with DuckDB and SQLite."""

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
        return self.raw.execute(sql, params)

    def commit(self) -> None:
        self.raw.commit()

    def close(self) -> None:
        self.closed = True
        self.raw.close()


@pytest.fixture
def sqlite_backend():
    conn = SQLiteConnection()
    reset_backends()
    yield MotherDuckBackend("token", connection_factory=lambda: conn), conn
    reset_backends()


# ── Brief assertions (kept verbatim) ────────────────────────────────────────


def test_motherduck_requires_token(monkeypatch):
    monkeypatch.delenv("MOTHERDUCK_TOKEN", raising=False)
    with pytest.raises(ValueError, match="MOTHERDUCK_TOKEN"):
        MotherDuckBackend()


# ── Adapter behaviour ───────────────────────────────────────────────────────


def test_constructor_has_no_io_and_exposes_protocol(monkeypatch):
    fake_client = FakeDuckDB()
    monkeypatch.setitem(sys.modules, "duckdb", fake_client)
    monkeypatch.setenv("MOTHERDUCK_TOKEN", "token")

    backend = MotherDuckBackend()

    assert backend.name == "motherduck"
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
    fake_client = FakeDuckDB()
    monkeypatch.setitem(sys.modules, "duckdb", fake_client)
    monkeypatch.setenv("MOTHERDUCK_TOKEN", "token")

    backend = MotherDuckBackend()
    connection = backend._connect()

    assert fake_client.calls == [("md:", {"motherduck_token": "token"})]
    assert connection is fake_client.connection
    assert backend._connect() is connection


def test_unowned_groups_are_rejected_before_connecting(monkeypatch):
    monkeypatch.setenv("MOTHERDUCK_TOKEN", "token")
    backend = MotherDuckBackend()

    def fail_connect() -> None:
        raise AssertionError("no connection for an unowned group")

    monkeypatch.setattr(backend, "_connect", fail_connect)
    rows = [{"flight_date": "2026-11-29", "total": 1}]
    for call in (
        lambda: backend.write_raw("raw", rows, ("flight_date",)),
        lambda: backend.upsert_entity("ops", rows, ("flight_date",)),
        lambda: backend.write_aggregate("feature_store", rows, ("flight_date",)),
        lambda: backend.write_feature_row("users", rows, ("flight_date",)),
        lambda: backend.query("raw", {}, ("total",), 10),
        lambda: backend.count("ops", {}),
        lambda: backend.max("feature_store", "total", {}),
        lambda: list(backend.iterate("users", {}, 10)),
        lambda: backend.get_checkpoint("bronze_extract", "2026-11-29"),
        lambda: backend.set_checkpoint("bronze_extract", "2026-11-29", "v"),
        lambda: backend.get_user_by_email("a@example.com"),
        lambda: backend.write_prediction({"request_id": "r1"}),
        lambda: backend.write_alert({"alert_id": "a1"}),
        lambda: backend.delete_entity("raw", {"flight_date": "2026-11-29"}),
        lambda: backend.delete_all("raw"),
    ):
        with pytest.raises(ValueError, match="motherduck"):
            call()


def test_delete_all_returns_zero_for_owned_group(sqlite_backend):
    backend, _ = sqlite_backend
    backend.write_aggregate("derived", [{"flight_date": "2026-11-29"}], ("flight_date",))
    assert backend.delete_all("derived") == 0
    assert backend.count("derived", {}) == 1


def test_derived_writes_are_idempotent_and_query_methods_work(sqlite_backend):
    backend, conn = sqlite_backend
    rows = [
        {"flight_date": "2026-11-29", "airport": "LEMD", "total": "2"},
        {"flight_date": "2026-11-28", "airport": "LEBL", "total": "5"},
    ]

    assert backend.write_aggregate("derived", rows, ("flight_date", "airport")) == 2
    rows[0]["total"] = "3"
    assert backend.upsert_entity("derived", rows, ("flight_date", "airport")) == 2
    assert backend.count("derived", {}) == 2
    assert backend.query(
        "derived", {"flight_date": "2026-11-29"}, ("airport", "total"), 10
    ) == [{"airport": "LEMD", "total": "3"}]
    assert backend.max("derived", "total", {}) == "5"
    assert sorted(
        (row["flight_date"], row["total"]) for row in backend.iterate("derived", {}, 1)
    ) == [("2026-11-28", "5"), ("2026-11-29", "3")]
    assert conn.closed is False


def test_delete_entity_removes_derived_rows(sqlite_backend):
    backend, _ = sqlite_backend
    backend.write_aggregate(
        "derived",
        [
            {"flight_date": "2026-11-29", "total": "1"},
            {"flight_date": "2026-11-28", "total": "2"},
        ],
        ("flight_date",),
    )
    assert backend.delete_entity("derived", {"flight_date": "2026-11-29"}) == 1
    assert backend.count("derived", {}) == 1
    assert backend.query("derived", {}, ("flight_date",), 10) == [
        {"flight_date": "2026-11-28"}
    ]


def test_add_column_ddl_declares_a_sql_type(sqlite_backend):
    backend, conn = sqlite_backend

    backend.write_aggregate(
        "derived", [{"flight_date": "2026-11-29", "total": "1"}], ("flight_date",)
    )

    adds = [sql for sql in conn.statements if "ADD COLUMN" in sql]
    assert adds
    assert all(sql.endswith(" TEXT") for sql in adds)


def test_delete_older_than_ignores_non_retention_group(sqlite_backend):
    backend, _ = sqlite_backend
    backend.retention_group = "derived"
    assert backend.delete_older_than("2026-10-30") == 0


def test_delete_older_than_ops_removes_old_aena_rows(sqlite_backend, monkeypatch):
    monkeypatch.setenv("FREE_ROUTES", "ops:motherduck")
    backend, conn = sqlite_backend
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
    monkeypatch.setenv("FREE_ROUTES", "raw:turso,derived:motherduck")
    backend, _ = sqlite_backend
    backend.retention_group = "raw"

    def fail_connect():
        raise AssertionError("no connection for an unowned group")

    monkeypatch.setattr(backend, "_connect", fail_connect)
    with pytest.raises(ValueError, match="motherduck"):
        backend.delete_older_than("2026-10-30")


def test_factory_returns_real_adapter_and_validates_before_first_use(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "derived:motherduck")
    monkeypatch.delenv("MOTHERDUCK_TOKEN", raising=False)
    reset_backends()

    backend = get_storage_backend("derived")

    assert type(backend) is MotherDuckBackend
    assert storage_factory.MotherDuckBackend is MotherDuckBackend
    assert backend.name == "motherduck"
    with pytest.raises(ValueError, match="MOTHERDUCK_TOKEN"):
        backend.write_aggregate("derived", [{"day": "2026-11-29"}], ("day",))
    reset_backends()
