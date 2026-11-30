"""TDD tests for the free-backend retention job (Task 13).

All doubles are in memory: no Mongo, libSQL, DuckDB, Postgres, Delta or R2 is
used. The assertion fixed by the brief is kept verbatim.
"""

from __future__ import annotations

import threading
from datetime import date

import pytest

from aeropredict import storage_factory
from aeropredict.storage_factory import reset_backends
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
