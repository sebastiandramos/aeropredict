"""TDD tests for the one-time medallion -> free import.

Local doubles keep the tests offline: no network, Mongo, Postgres, Delta or
free-tier credentials are touched. The two brief assertions are preserved
verbatim; the rest guard single-copy routing and the pre-write ownership gate.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from scripts.migrate_medallion_to_free import (  # noqa: E402
    _WINDOW_TABLES,
    STATE_GROUPS,
    WINDOW_GROUPS,
    MedallionSource,
    _backend_for_mode,
    migrate_all,
    migrate_state_group,
    migrate_window,
    retention_cutoff,
    validate_ownership,
)


class SourceWithDates:
    """Minimal read-only source exposing ISO ``flight_date`` rows."""

    def __init__(self, dates: list[str]) -> None:
        self.rows = [
            {"flight_date": value, "flight_key": f"key-{index}"}
            for index, value in enumerate(dates)
        ]

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        assert group == "raw"
        assert filters == {}
        assert batch_size > 0
        yield from self.rows


class StateSource:
    """Minimal source for state groups with every possible key field present."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        assert group != "raw"
        yield from self.rows


class AllGroupsSource:
    """Source that serves different rows per group for the orchestration test."""

    def __init__(self, rows_by_group: dict[str, list[dict]]) -> None:
        self.rows_by_group = rows_by_group

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        yield from self.rows_by_group.get(group, [])


class RecordingBackend:
    """In-memory target recording every write, grouped by backend method."""

    def __init__(self) -> None:
        self.write_raw_calls: list[tuple[str, list[dict], tuple[str, ...]]] = []
        self.upsert_calls: list[tuple[str, list[dict], tuple[str, ...]]] = []
        self.checkpoint_calls: list[tuple[str, str, Any]] = []
        self.written: list[dict] = []

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        self.write_raw_calls.append((group, list(rows), tuple(key_fields)))
        self.written.extend(rows)
        return len(rows)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        self.upsert_calls.append((group, list(rows), tuple(key_fields)))
        self.written.extend(rows)
        return len(rows)

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        self.checkpoint_calls.append((source, key, value))


def migrate_window_for_test(source: Any, target: Any, cutoff: str) -> int:
    """Illustrative helper from the brief, kept local to the test module."""
    return migrate_window(
        source,
        target,
        cutoff,
        group="raw",
        date_field="flight_date",
        key_fields=("flight_key",),
    )


def test_import_only_retention_window(monkeypatch):
    monkeypatch.setenv("RETENTION_RAW_DAYS", "30")
    source = SourceWithDates(["2026-10-01", "2026-11-29"])
    target = RecordingBackend()
    migrated = migrate_window_for_test(source, target, cutoff="2026-10-30")
    assert migrated == 1


def test_state_tables_are_imported(monkeypatch):
    from scripts.migrate_medallion_to_free import STATE_GROUPS
    assert set(STATE_GROUPS) == {"users", "alerts", "subscriptions", "predictions", "checkpoints"}


def test_cutoff_is_inclusive_and_env_overridable(monkeypatch):
    monkeypatch.setenv("RETENTION_RAW_DAYS", "30")
    monkeypatch.setenv("RETENTION_AENA_DAYS", "7")
    today = date(2026, 11, 29)
    assert retention_cutoff(today, "RETENTION_RAW_DAYS", 30) == "2026-10-30"
    assert retention_cutoff(today, "RETENTION_AENA_DAYS", 7) == "2026-11-22"


def test_cutoff_row_is_migrated_and_older_one_is_not():
    source = SourceWithDates(["2026-10-29", "2026-10-30", "2026-10-31"])
    target = RecordingBackend()
    assert migrate_window_for_test(source, target, cutoff="2026-10-30") == 2
    assert [row["flight_date"] for row in target.written] == ["2026-10-30", "2026-10-31"]


def test_window_group_is_validated():
    with pytest.raises(ValueError, match="window group"):
        migrate_window(
            SourceWithDates(["2026-11-29"]),
            RecordingBackend(),
            cutoff="2026-10-30",
            group="users",
        )


def test_state_groups_use_upsert_or_checkpoint_api():
    row = {
        "user_id": "u1",
        "flight_key": "f1",
        "request_id": "r1",
        "alert_id": "a1",
        "id": 7,
        "_id": "legacy",
    }
    for group in ("users", "alerts", "subscriptions", "predictions"):
        target = RecordingBackend()
        assert migrate_state_group(StateSource([row]), target, group, batch_size=1) == 1
        assert [call[0] for call in target.upsert_calls] == [group]
        assert "_id" not in target.upsert_calls[0][1][0]
        assert target.write_raw_calls == []
        assert target.checkpoint_calls == []

    target = RecordingBackend()
    checkpoint = {"source": "check_alerts", "key": "last_run", "value": "2026-11-29T00:00:00Z"}
    assert migrate_state_group(StateSource([checkpoint]), target, "checkpoints") == 1
    assert target.checkpoint_calls == [("check_alerts", "last_run", "2026-11-29T00:00:00Z")]
    assert target.upsert_calls == []


def test_state_group_is_validated():
    with pytest.raises(ValueError, match="state group"):
        migrate_state_group(StateSource([]), RecordingBackend(), "raw")


def test_dual_owner_aborts_before_any_write(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:atlas,raw:neon")
    target = RecordingBackend()
    with pytest.raises(ValueError, match="two owners"):
        validate_ownership()
    with pytest.raises(ValueError, match="two owners"):
        migrate_all(
            SourceWithDates(["2026-11-29"]),
            dict.fromkeys((*WINDOW_GROUPS, *STATE_GROUPS), target),
            today=date(2026, 11, 29),
        )
    assert target.write_raw_calls == []
    assert target.upsert_calls == []
    assert target.checkpoint_calls == []


def test_migrate_all_routes_each_group_to_its_own_target():
    targets = {group: RecordingBackend() for group in (*WINDOW_GROUPS, *STATE_GROUPS)}
    state_row = {"user_id": "u1", "flight_key": "f1", "request_id": "r1", "id": 1}
    source = AllGroupsSource(
        {"raw": SourceWithDates(["2026-11-29"]).rows, "users": [state_row]}
    )

    counts = migrate_all(source, targets, today=date(2026, 11, 29))

    assert counts["raw"] == 1
    assert counts["users"] == 1
    assert targets["raw"].write_raw_calls[0][0] == "raw"
    assert targets["users"].upsert_calls[0][0] == "users"
    assert targets["alerts"].written == []
    assert targets["checkpoints"].checkpoint_calls == []


def test_backends_are_resolved_for_both_modes(monkeypatch):
    calls: list[tuple[str | None, str]] = []

    def fake_get(group: str) -> object:
        calls.append((os.environ.get("DATA_BACKEND"), group))
        return object()

    monkeypatch.setattr("aeropredict.storage_factory.get_storage_backend", fake_get)
    monkeypatch.setenv("DATA_BACKEND", "free")
    source = _backend_for_mode("medallion", "raw")
    target = _backend_for_mode("free", "raw")

    assert calls == [("medallion", "raw"), ("free", "raw")]
    assert os.environ["DATA_BACKEND"] == "free"
    assert source is not target


def test_aena_window_uses_gold_snapshot_key_and_ops_route():
    aena = next(table for table in _WINDOW_TABLES if table.name == "aena_infovuelos")
    assert aena.group == "ops"
    assert aena.date_field == "snapshot_at_utc"
    assert aena.retention_env == "RETENTION_AENA_DAYS"
    assert aena.key_fields == (
        "snapshot_at_utc",
        "flight_number",
        "aena_airport_iata",
        "flight_type",
        "scheduled_local",
    )

    row = {"snapshot_at_utc": "2026-11-29T10:00:00Z", "flight_number": "IB1234"}
    source = AllGroupsSource({"aena_infovuelos": [row]})
    target = RecordingBackend()
    assert migrate_window(
        source,
        target,
        "2026-11-22",
        group="ops",
        source_group=aena.source_group,
        date_field=aena.date_field,
        key_fields=aena.key_fields,
        writer=aena.writer,
    ) == 1
    assert target.upsert_calls[0][0] == "ops"
    assert target.write_raw_calls == []


def test_ownership_rejects_unsupported_owner(monkeypatch):
    routes = ",".join(
        (
            "raw:bogus",
            "ops:turso",
            "users:atlas",
            "alerts:atlas",
            "subscriptions:atlas",
            "predictions:atlas",
            "checkpoints:atlas",
        )
    )
    monkeypatch.setenv("FREE_ROUTES", routes)
    with pytest.raises(ValueError, match="Unsupported"):
        validate_ownership()


class FakeCheckpointCollection:
    """Minimal legacy Mongo collection returning the given documents."""

    def __init__(self, docs: list[dict]) -> None:
        self.docs = docs

    def find(self, filters: dict, batch_size: int) -> Iterator[dict]:
        assert filters == {}
        assert batch_size > 0
        yield from self.docs


class FakeCheckpointDatabase:
    """Minimal legacy database exposing checkpoint collections by name."""

    def __init__(self, collections: dict[str, FakeCheckpointCollection]) -> None:
        self.collections = collections

    def list_collection_names(self) -> list[str]:
        return list(self.collections)

    def __getitem__(self, name: str) -> FakeCheckpointCollection:
        return self.collections[name]


def test_legacy_checkpoints_preserve_airports_dates_and_value(monkeypatch):
    database = FakeCheckpointDatabase(
        {
            "checkpoints_bronze_extract": FakeCheckpointCollection(
                [{"_id": "2026-11-29", "airports": ["LEMD", "LEBL"]}]
            ),
            "checkpoints_bronze_to_silver": FakeCheckpointCollection(
                [{"_id": "dates_done", "dates": ["2026-11-28", "2026-11-29"]}]
            ),
            "checkpoints_check_alerts": FakeCheckpointCollection(
                [{"_id": "last_run", "value": "2026-11-29T00:00:00Z"}]
            ),
            "checkpoints_unknown": FakeCheckpointCollection([{"_id": "nothing"}]),
        }
    )
    monkeypatch.setattr(MedallionSource, "_database", staticmethod(lambda: database))
    source = MedallionSource(object())

    rows = list(source.iterate("checkpoints", {}, 500))

    assert rows == [
        {"source": "bronze_extract", "key": "2026-11-29", "value": ["LEMD", "LEBL"]},
        {
            "source": "bronze_to_silver",
            "key": "dates_done",
            "value": ["2026-11-28", "2026-11-29"],
        },
        {"source": "check_alerts", "key": "last_run", "value": "2026-11-29T00:00:00Z"},
    ]
    assert all(row["value"] is not None for row in rows)

    target = RecordingBackend()
    assert migrate_state_group(source, target, "checkpoints") == 3
    assert target.checkpoint_calls == [
        ("bronze_extract", "2026-11-29", ["LEMD", "LEBL"]),
        ("bronze_to_silver", "dates_done", ["2026-11-28", "2026-11-29"]),
        ("check_alerts", "last_run", "2026-11-29T00:00:00Z"),
    ]


def test_rerun_does_not_duplicate_rows_when_backend_dedupes():
    class DedupingBackend(RecordingBackend):
        def __init__(self) -> None:
            super().__init__()
            self.seen: set[str] = set()

        def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
            added = 0
            for row in rows:
                if row["flight_key"] not in self.seen:
                    self.seen.add(row["flight_key"])
                    added += 1
            self.write_raw_calls.append((group, list(rows), tuple(key_fields)))
            return added

    source = SourceWithDates(["2026-11-29"])
    target = DedupingBackend()
    assert migrate_window_for_test(source, target, cutoff="2026-10-30") == 1
    assert migrate_window_for_test(source, target, cutoff="2026-10-30") == 0
    assert target.seen == {"key-0"}
