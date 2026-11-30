"""TDD tests for the free-backend retention job (Task 13).

All doubles are in memory: no Mongo, libSQL, DuckDB, Postgres, Delta or R2 is
used. The assertion fixed by the brief is kept verbatim.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import date

import pytest

from aeropredict import storage_factory
from aeropredict.storage_factory import reset_backends
from aeropredict.storage_turso import TursoBackend as RealTursoBackend
from aeropredict.storage_turso import apply_schema
from scripts import apply_free_retention as retention
from scripts.apply_free_retention import apply_retention


class FakeRetentionBackend:
    def __init__(self): self.deleted_cutoff = None
    def delete_older_than(self, cutoff):
        self.deleted_cutoff = cutoff
        return 1


class RecordingBackend:
    """Captures every cutoff it is asked to delete."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def delete_older_than(self, cutoff: str) -> int:
        self.calls.append(cutoff)
        return 1


class NonIdempotentBackend:
    """Returns a different count on every call, exposing duplicate deletes."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[str] = []

    def delete_older_than(self, cutoff: str) -> int:
        with self.lock:
            self.calls.append(cutoff)
            return len(self.calls)


@pytest.fixture(autouse=True)
def _reset_guards():
    reset_backends()
    retention.reset_retention_guard()
    yield
    reset_backends()
    retention.reset_retention_guard()


def test_retention_deletes_only_old_rows(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("RETENTION_RAW_DAYS", "30")
    backend = FakeRetentionBackend()
    monkeypatch.setattr("aeropredict.storage_factory.get_storage_backend", lambda g: backend)
    result = apply_retention(date(2026, 11, 29), dry_run=False)
    assert result["raw"] == 1
    assert backend.deleted_cutoff == "2026-10-30"


def test_aena_uses_seven_day_window(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    backend = RecordingBackend()
    monkeypatch.setattr(storage_factory, "get_storage_backend", lambda group: backend)

    result = apply_retention(date(2026, 11, 29))

    assert result == {"ops": 1, "raw": 1}
    assert backend.calls == ["2026-11-22", "2026-10-30"]


def test_retention_window_can_be_overridden(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("RETENTION_AENA_DAYS", "3")
    backend = RecordingBackend()
    monkeypatch.setattr(storage_factory, "get_storage_backend", lambda group: backend)

    apply_retention(date(2026, 11, 29))

    assert backend.calls[0] == "2026-11-26"


def test_dry_run_never_calls_a_backend(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    backend = RecordingBackend()

    def fail(group: str) -> object:
        raise AssertionError("dry-run must not resolve a backend")

    monkeypatch.setattr(storage_factory, "get_storage_backend", fail)

    assert apply_retention(date(2026, 11, 29), dry_run=True) == {"ops": 0, "raw": 0}
    assert backend.calls == []


def test_concurrent_runs_delete_each_group_and_cutoff_once(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    backend = NonIdempotentBackend()
    monkeypatch.setattr(storage_factory, "get_storage_backend", lambda group: backend)
    barrier = threading.Barrier(2)
    results: dict[int, dict[str, int]] = {}
    errors: list[Exception] = []

    def run(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            results[index] = apply_retention(date(2026, 11, 29))
        except Exception as exc:  # pragma: no cover - surfaced by the assertions
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    assert sorted(backend.calls) == ["2026-10-30", "2026-11-22"]
    assert sum(count for result in results.values() for count in result.values()) == 3


def test_invalid_retention_window_fails_before_deleting(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("RETENTION_RAW_DAYS", "not-a-number")
    backend = RecordingBackend()
    monkeypatch.setattr(storage_factory, "get_storage_backend", lambda group: backend)

    with pytest.raises(ValueError, match="RETENTION_RAW_DAYS"):
        apply_retention(date(2026, 11, 29))

    assert backend.calls == []


def test_apply_retention_reaches_real_turso_backend(monkeypatch):
    """No factory patch: only the SQL connection is replaced with SQLite."""
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:turso,ops:turso")
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    apply_schema(conn)
    conn.execute("ALTER TABLE raw ADD COLUMN flight_date TEXT")
    conn.execute("ALTER TABLE raw ADD COLUMN icao24 TEXT")
    conn.execute("ALTER TABLE ops ADD COLUMN scheduled_local TEXT")
    conn.execute("ALTER TABLE ops ADD COLUMN flight_number TEXT")
    conn.executemany(
        "INSERT INTO raw (flight_date, icao24) VALUES (?, ?)",
        [("2026-10-29", "old"), ("2026-10-30", "cutoff"), ("2026-11-29", "new")],
    )
    conn.executemany(
        "INSERT INTO ops (scheduled_local, flight_number) VALUES (?, ?)",
        [("2026-11-21", "old"), ("2026-11-22", "cutoff")],
    )
    conn.commit()
    monkeypatch.setattr(RealTursoBackend, "_connect", lambda self: conn)

    result = apply_retention(date(2026, 11, 29))

    assert result == {"ops": 1, "raw": 1}
    assert type(storage_factory.get_storage_backend("raw")) is RealTursoBackend
    assert type(storage_factory.get_storage_backend("ops")) is RealTursoBackend
    assert [
        row["icao24"] for row in conn.execute("SELECT icao24 FROM raw ORDER BY icao24")
    ] == ["cutoff", "new"]
    assert [
        row["flight_number"]
        for row in conn.execute("SELECT flight_number FROM ops ORDER BY flight_number")
    ] == ["cutoff"]
