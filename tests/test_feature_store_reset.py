"""Batch C: ``--reset`` must clear the free-mode feature store before rebuilding.

The recording backend stands in for every routed backend so the ordering of the
clear relative to the first source read is observable. The Turso case uses a real
in-memory SQLite connection through the concrete adapter.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aeropredict.storage_factory import reset_backends
from aeropredict.storage_turso import TursoBackend, apply_schema

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_feature_store.py"
_FLIGHT = {
    "_entity": "departures",
    "aena_airport_iata": "MAD",
    "flight_number": "IB123",
    "flight_type": "departures",
    "scheduled_local": "2026-11-29T10:00:00",
    "estimated_local": "2026-11-29T10:20:00",
    "airline_iata": "IB",
    "other_airport_iata": "BCN",
}


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("feature_store_reset_script", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RecordingBackend:
    """One fake serving checkpoints, source rows and the feature-store destination."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, *, checkpoint_done: bool = False):
        self.rows = {"derived": [dict(row) for row in (rows or [])]}
        self.checkpoint_done = checkpoint_done
        self.events: list[tuple[str, str]] = []
        self.delete_all_calls: list[tuple[str]] = []
        self.written_rows: list[dict[str, Any]] = []
        self.checkpoints_set: list[tuple[str, str, object]] = []

    def get_checkpoint(self, source: str, key: str) -> object | None:
        return True if self.checkpoint_done else None

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        self.checkpoints_set.append((source, key, value))

    def delete_all(self, group: str) -> int:
        self.events.append(("delete_all", group))
        self.delete_all_calls.append((group,))
        return 2

    def iterate(self, group: str, filters: dict, batch_size: int):
        self.events.append(("iterate", group))
        yield from (dict(row) for row in self.rows.get(group, []))

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        self.events.append(("write_feature_row", group))
        self.written_rows.extend(dict(row) for row in rows)
        return len(rows)


@pytest.fixture(autouse=True)
def _clean_factory():
    reset_backends()
    yield
    reset_backends()


def _patch_backend(monkeypatch: pytest.MonkeyPatch, backend: RecordingBackend) -> None:
    monkeypatch.setattr(
        "aeropredict.storage_factory.get_storage_backend", lambda group: backend
    )


def test_reset_deletes_before_reading_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a completed checkpoint and reset, the store is cleared before any read."""
    module = _load_script()
    backend = RecordingBackend([_FLIGHT], checkpoint_done=True)
    _patch_backend(monkeypatch, backend)
    monkeypatch.setattr(module, "get_icao_for_iata", lambda iata: "LEMD")

    inserted = module.build_features_from_source(reset=True)

    assert inserted == 1
    assert backend.delete_all_calls == [("feature_store",)]
    assert backend.events[:2] == [
        ("delete_all", "feature_store"),
        ("iterate", "derived"),
    ]
    assert len(backend.written_rows) == 1


def test_without_reset_does_not_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given no reset, a normal rebuild leaves existing feature rows untouched."""
    module = _load_script()
    backend = RecordingBackend([_FLIGHT])
    _patch_backend(monkeypatch, backend)
    monkeypatch.setattr(module, "get_icao_for_iata", lambda iata: "LEMD")

    inserted = module.build_features_from_source()

    assert inserted == 1
    assert backend.delete_all_calls == []
    assert backend.written_rows != []


def test_dry_run_reset_does_not_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given reset plus dry-run, the store is not cleared and nothing is written."""
    module = _load_script()
    backend = RecordingBackend([_FLIGHT], checkpoint_done=True)
    _patch_backend(monkeypatch, backend)
    monkeypatch.setattr(module, "get_icao_for_iata", lambda iata: "LEMD")

    assert module.build_features_from_source(reset=True, dry_run=True) == 0
    assert backend.delete_all_calls == []
    assert backend.written_rows == []


def test_reset_deletes_even_when_source_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given no source rows, reset still clears stale rows before the early return."""
    module = _load_script()
    backend = RecordingBackend([], checkpoint_done=True)
    _patch_backend(monkeypatch, backend)

    assert module.build_features_from_source(reset=True) == 0
    assert backend.delete_all_calls == [("feature_store",)]
    assert backend.events[:1] == [("delete_all", "feature_store")]


class RecordingConnection(sqlite3.Connection):
    """SQLite connection that records emitted SQL for the native-delete assertion."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.statements: list[str] = []

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        self.statements.append(sql)
        return super().execute(sql, parameters)


def _turso_with_feature_rows() -> tuple[TursoBackend, RecordingConnection]:
    conn = sqlite3.connect(":memory:", factory=RecordingConnection, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    apply_schema(conn)
    backend = TursoBackend("file:test", None, connection_factory=lambda: conn)
    backend.write_feature_row(
        "feature_store",
        [
            {"flight_number": "IB1", "scheduled_local": "2026-11-29T10:00:00"},
            {"flight_number": "IB2", "scheduled_local": "2026-11-29T11:00:00"},
        ],
        ("flight_number", "scheduled_local"),
    )
    return backend, conn


def test_turso_delete_all_clears_feature_store_with_native_delete() -> None:
    """Given two stored features, the real adapter clears them with one native DELETE."""
    backend, conn = _turso_with_feature_rows()

    assert backend.count("feature_store", {}) == 2
    assert backend.delete_all("feature_store") == 2
    assert backend.count("feature_store", {}) == 0
    assert 'DELETE FROM "feature_store"' in conn.statements
