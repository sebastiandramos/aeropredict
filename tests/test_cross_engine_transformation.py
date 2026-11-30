"""Task 8: cross-engine transformations read source rows but never copy them."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from datetime import date as date_type
from pathlib import Path
from typing import Any

import pytest

from aeropredict.storage_factory import reset_backends

_SCRIPTS = Path("scripts")
_DATE = "2026-11-29"


def _load_script(name: str) -> Any:
    """Load a pipeline script as a standalone module (repo-wide test pattern)."""
    spec = importlib.util.spec_from_file_location(f"cross_engine_{name}", _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeBackendWithRows:
    """Minimal input backend: serves rows and records any attempted write."""

    def __init__(self, rows: list[dict[str, Any]], group: str = "ops") -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {group: [dict(row) for row in rows]}
        self.write_calls: list[tuple[str, str]] = []

    def _matching(self, group: str, filters: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            row for row in self.rows.get(group, [])
            if all(row.get(key) == value for key, value in filters.items())
        ]

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        matched = self._matching(group, filters)[:limit]
        if columns:
            return [{key: row.get(key) for key in columns} for row in matched]
        return [dict(row) for row in matched]

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        matched = self._matching(group, filters)
        for start in range(0, len(matched), batch_size):
            yield from (dict(row) for row in matched[start : start + batch_size])

    def _record(self, method: str, group: str, rows: list[dict]) -> int:
        self.write_calls.append((method, group))
        return len(rows)

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._record("write_raw", group, rows)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._record("upsert_entity", group, rows)

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._record("write_aggregate", group, rows)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._record("write_feature_row", group, rows)


class RecordingBackend:
    """Minimal destination backend: records what a transformation writes."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.written_rows: list[dict[str, Any]] = []
        self.write_calls: list[tuple[str, str]] = []
        self.delete_all_calls: list[str] = []
        self.checkpoints: dict[tuple[str, str], object] = {}

    def _store(self, method: str, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        self.write_calls.append((method, group))
        self.written_rows.extend(dict(row) for row in rows)
        self.rows.setdefault(group, []).extend(dict(row) for row in rows)
        return len(rows)

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store("write_raw", group, rows, key_fields)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store("upsert_entity", group, rows, key_fields)

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store("write_aggregate", group, rows, key_fields)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store("write_feature_row", group, rows, key_fields)

    def delete_all(self, group: str) -> int:
        self.delete_all_calls.append(group)
        return 0

    def get_checkpoint(self, source: str, key: str) -> object | None:
        return self.checkpoints.get((source, key))

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        self.checkpoints[(source, key)] = value

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        matched = [
            row for row in self.rows.get(group, [])
            if all(row.get(key) == value for key, value in filters.items())
        ][:limit]
        if columns:
            return [{key: row.get(key) for key in columns} for row in matched]
        return [dict(row) for row in matched]

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        yield from self.query(group, filters, (), batch_size)


@pytest.fixture(autouse=True)
def _clean_factory() -> Iterator[None]:
    """Never leak a cached backend between transformations."""
    reset_backends()
    yield
    reset_backends()


def build_aggregates_for_test(day: str) -> None:
    """Run the ops → derived transformation with the patched factory."""
    module = _load_script("silver_to_gold")
    module.build_daily_aggregates(date_type.fromisoformat(day), explicit_date=True)


def build_features_for_test(day: str) -> None:
    """Run the source → feature_store transformation with the patched factory."""
    module = _load_script("build_feature_store")
    module.build_features_from_source()


def test_derived_reads_ops_but_does_not_copy_source_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    ops = FakeBackendWithRows([{"icao24": "abc", "flight_date": "2026-11-29"}])
    derived = RecordingBackend()
    monkeypatch.setattr(
        "aeropredict.storage_factory.get_storage_backend",
        lambda group: ops if group == "ops" else derived,
    )
    build_aggregates_for_test("2026-11-29")
    assert derived.written_rows == [{"day": "2026-11-29", "total": 1}]
    assert derived.query("ops", {}, ("icao24",), 10) == []


def test_feature_store_writes_only_features_not_source_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = FakeBackendWithRows(
        [{
            "_entity": "departures",
            "aena_airport_iata": "MAD",
            "flight_number": "IB123",
            "flight_type": "departures",
            "scheduled_local": f"{_DATE}T10:00:00",
            "estimated_local": f"{_DATE}T10:20:00",
            "airline_iata": "IB",
            "other_airport_iata": "BCN",
        }],
        group="derived",
    )
    target = RecordingBackend()
    monkeypatch.setattr(
        "aeropredict.storage_factory.get_storage_backend",
        lambda group: source if group == "derived" else target,
    )
    build_features_for_test(_DATE)

    assert len(target.written_rows) == 1
    feature = target.written_rows[0]
    assert feature["hora_vuelo"] == 10
    assert feature["dia_semana"] == 7
    assert feature["retraso_minutos"] == 20.0
    assert isinstance(feature["hora_vuelo"], int)
    assert isinstance(feature["dia_semana"], int)
    assert source.write_calls == []
    assert target.delete_all_calls == []
    assert target.query("derived", {}, ("flight_number",), 10) == []
