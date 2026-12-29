"""Task 7: the five pipeline scripts must route storage through the factory."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aeropredict.opensky.models import Flight
from aeropredict.storage_factory import reset_backends

_SCRIPTS = Path("scripts")
_DATE = "2026-11-29"


def _load_script(name: str) -> Any:
    """Load a script as a standalone module, like the existing pipeline tests."""
    path = _SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"routing_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeSink:
    """Minimal StorageBackend double: records groups and written rows."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.checkpoints: dict[tuple[str, str], object] = {}

    def _store(self, group: str, rows: list[dict[str, Any]], key_fields: tuple[str, ...]) -> int:
        self.rows.setdefault(group, []).extend(rows)
        return len(rows)

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def get_checkpoint(self, source: str, key: str) -> object | None:
        return self.checkpoints.get((source, key))

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        self.checkpoints[(source, key)] = value

    def get_user_by_email(self, email: str) -> dict | None:
        return None

    def write_prediction(self, row: dict) -> int:
        return 1

    def write_alert(self, row: dict) -> int:
        return 1

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        rows = self.rows.get(group, [])
        if columns:
            return [{key: row.get(key) for key in columns} for row in rows[:limit]]
        return [dict(row) for row in rows[:limit]]

    def count(self, group: str, filters: dict) -> int:
        return len(self.rows.get(group, []))

    def max(self, group: str, column: str, filters: dict) -> object | None:
        rows = self.rows.get(group, [])
        return max((row.get(column) for row in rows), default=None)

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        return iter([dict(row) for row in self.rows.get(group, [])])


@pytest.fixture(autouse=True)
def _clean_factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Avoid the factory cache leaking routes between tests."""
    monkeypatch.delenv("FREE_ROUTES", raising=False)
    reset_backends()
    yield
    reset_backends()


def _fake_factory(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> dict[str, FakeSink]:
    sinks: dict[str, FakeSink] = {}

    def make_backend(group: str) -> FakeSink:
        calls.append(group)
        return sinks.setdefault(group, FakeSink())

    monkeypatch.setattr(
        "aeropredict.storage_factory.get_storage_backend", make_backend, raising=True
    )
    return sinks


def _seed(sinks: dict[str, FakeSink], group: str, rows: list[dict[str, Any]]) -> None:
    """Seed a fake backend with source rows before running a script."""
    sinks.setdefault(group, FakeSink()).rows.setdefault(group, []).extend(rows)


def _sample_flight() -> Flight:
    moment = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    return Flight(
        icao24="abc123",
        first_seen=moment,
        est_departure_airport="LEMD",
        last_seen=moment,
        est_arrival_airport="LEBL",
        callsign="IB123",
        est_departure_airport_horiz_distance=1.0,
        est_departure_airport_vert_distance=2.0,
        est_arrival_airport_horiz_distance=3.0,
        est_arrival_airport_vert_distance=4.0,
        departure_airport_candidates_count=1,
        arrival_airport_candidates_count=1,
    )


def run_bronze_to_silver_for_test(
    monkeypatch: pytest.MonkeyPatch,
    dates: list[str],
    writers: dict[str, Any] | None = None,
) -> Any:
    """Run the Bronze→Silver main loop without Delta, Mongo or real writers."""
    module = _load_script("bronze_to_silver")
    parsed_dates = [datetime.fromisoformat(value).date() for value in dates]
    writers = writers or {}

    def noop_write(docs: list[Any]) -> int:
        return len(docs)

    monkeypatch.setattr(module, "setup_daily_logger", lambda: None)
    monkeypatch.setattr(module, "get_delta_root", lambda: "unused")
    monkeypatch.setattr(module, "_get_bronze_dates", lambda root: parsed_dates)
    monkeypatch.setattr(module, "get_checkpoint_set", lambda collection: set())
    monkeypatch.setattr(module, "add_to_checkpoint_set", lambda collection, value: None)
    monkeypatch.setattr(
        module,
        "_read_bronze_flights",
        lambda root, target_date, dry_run=False: [_sample_flight()],
    )
    monkeypatch.setattr(module, "_read_bronze_weather", lambda root, target_date: [])
    monkeypatch.setattr(module, "_get_aena_bronze_hours", lambda *args, **kwargs: [])
    for name in (
        "_read_bronze_metar",
        "_read_bronze_holidays_nager",
        "_read_bronze_holidays_python",
        "_read_bronze_eurocontrol",
        "_read_bronze_notam",
    ):
        monkeypatch.setattr(module, name, lambda root: [])
    monkeypatch.setattr(module, "close_silver", lambda: None)
    for name in (
        "write_flights_silver",
        "write_weather",
        "write_aena_infovuelos",
        "write_metar",
        "write_holidays",
        "write_eurocontrol_pru",
        "write_notam",
    ):
        monkeypatch.setattr(module, name, writers.get(name, noop_write))
    return module


def test_bronze_to_silver_uses_factory_in_free_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    _fake_factory(monkeypatch, calls)

    module = run_bronze_to_silver_for_test(monkeypatch, [_DATE])
    assert module.main(["--date", _DATE]) == 0
    assert "ops" in calls
    assert "raw" in calls


def test_bronze_to_silver_medallion_never_calls_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "medallion")
    reset_backends()
    calls: list[str] = []
    monkeypatch.setattr(
        "aeropredict.storage_factory.get_storage_backend",
        lambda group: calls.append(group) or FakeSink(),
    )
    written: list[str] = []
    writers = {
        "write_flights_silver": lambda docs: written.append("flights") or len(docs),
        "write_weather": lambda docs: written.append("weather") or len(docs),
    }
    module = run_bronze_to_silver_for_test(monkeypatch, [_DATE], writers)
    assert module.main(["--date", _DATE]) == 0
    assert calls == []
    assert written == ["flights"]


def test_extract_uses_factory_in_free_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)
    module = _load_script("extract_opensky_to_bronze")

    monkeypatch.setattr(module, "setup_daily_logger", lambda: None)
    monkeypatch.setattr(module, "get_delta_root", lambda: "unused")
    monkeypatch.setattr(module, "get_all_credentials", lambda: [("id", "secret")])
    monkeypatch.setattr(module, "can_extract", lambda **kwargs: (True, {}))
    monkeypatch.setattr(module, "ClientPool", lambda creds: object())
    monkeypatch.setattr(module, "REQUEST_DELAY", 0.0)
    monkeypatch.setattr(module, "SPANISH_AIRPORT_CODES", ["LEMD"])
    monkeypatch.setattr(
        module,
        "fetch_arrivals_raw",
        lambda client, apt, start, end: ("arrivals", {"icao24": apt}, [{"icao24": apt}]),
    )
    monkeypatch.setattr(
        module,
        "fetch_departures_raw",
        lambda client, apt, start, end: ("departures", {"icao24": apt}, [{"icao24": apt}]),
    )
    monkeypatch.setattr(module, "is_airport_empty", lambda *args: False)
    monkeypatch.setattr(module, "cache_empty_airport", lambda *args: None)
    monkeypatch.setattr(
        module,
        "write_raw",
        lambda *args: pytest.fail("medallion writer must not run in free mode"),
    )

    assert module.main(["--days", "1"]) == 0
    assert "raw" in calls
    assert "checkpoints" in calls
    assert len(sinks["raw"].rows["raw"]) == 2


def test_silver_to_gold_uses_factory_in_free_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)
    _seed(sinks, "ops", [
        {
            "icao24": "abc123",
            "first_seen": datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
            "last_seen": datetime(2026, 11, 29, 10, 1, tzinfo=UTC),
            "est_departure_airport": "LEMD",
            "est_arrival_airport": "LEBL",
            "callsign": "IB123",
        },
    ])
    module = _load_script("silver_to_gold")
    monkeypatch.setattr(module, "setup_daily_logger", lambda: None)
    monkeypatch.setattr(
        module,
        "write_flights_gold",
        lambda flights: pytest.fail("medallion writer must not run in free mode"),
    )

    assert module.main(["--date", _DATE]) == 0
    assert "ops" in calls
    assert "derived" in calls
    assert "checkpoints" in calls
    assert sinks["derived"].rows["derived"]


def test_silver_to_gold_entities_uses_factory_in_free_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)
    _seed(sinks, "ops", [
        {"icao24": "abc123", "typecode": "A320", "flight_date": _DATE}
    ])
    module = _load_script("silver_to_gold_entities")
    monkeypatch.setattr(
        module,
        "_sync_entity",
        lambda *args, **kwargs: pytest.fail("medallion writer must not run in free mode"),
    )

    assert module.main([]) == 0
    assert "ops" in calls
    assert "checkpoints" in calls
    # Free mode: entidades ya en ops (una sola copia); derived ni se construye.
    assert "derived" not in sinks


def test_build_feature_store_uses_factory_in_free_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)
    _seed(sinks, "ops", [
        {
            "_entity": "departures",
            "aena_airport_iata": "MAD",
            "flight_number": "IB123",
            "flight_type": "departures",
            "scheduled_local": "2026-11-29T10:00:00",
            "estimated_local": "2026-11-29T10:15:00",
            "airline_iata": "IB",
            "other_airport_iata": "BCN",
        },
    ])
    module = _load_script("build_feature_store")
    monkeypatch.setattr(
        module,
        "_reconcile_feature_store_schema",
        lambda *args, **kwargs: pytest.fail("Postgres must not be used in free mode"),
    )

    assert module.build_feature_store() == 1
    assert "feature_store" in calls
    assert "checkpoints" in calls
    assert len(sinks["feature_store"].rows["feature_store"]) == 1


# ---------------------------------------------------------------------------
# AENA dedupe (free mode): unchanged snapshot docs must not be re-inserted.
# ---------------------------------------------------------------------------


def _aena_doc(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "source": "aena_infovuelos",
        "query_airport_iata": "MAD",
        "query_flight_type": "departures",
        "flight_type": "departures",
        "flight_number": "IB123",
        "scheduled_local": "2026-12-29T10:05:00",
        "scheduled_date": "29/12/2026",
        "scheduled_time": "10:05:00",
        "status": "A tiempo",
        "gate_first": "T4",
        "snapshot_at_utc": "2026-12-29T08:00:00",
        "_id": "2026-12-29T08:00:00|MAD|departures|IB123|2026-12-29T10:05:00",
    }
    doc.update(overrides)
    return doc


def test_aena_fingerprint_ignores_snapshot_metadata() -> None:
    module = _load_script("bronze_to_silver")
    fresh = _aena_doc(
        snapshot_at_utc="2026-12-29T09:00:00",
        _id="2026-12-29T09:00:00|MAD|departures|IB123|2026-12-29T10:05:00",
        fetched_at="2026-12-29T09:00:00+00:00",
    )
    assert module._aena_fingerprint(fresh) == module._aena_fingerprint(_aena_doc())


def test_aena_fingerprint_matches_stored_row_with_null_columns() -> None:
    module = _load_script("bronze_to_silver")
    stored = _aena_doc(estimated_local=None, terminal=None, response=None)
    fresh = _aena_doc(snapshot_at_utc="2026-12-29T09:00:00")
    del fresh["_id"]
    assert module._aena_fingerprint(fresh) == module._aena_fingerprint(stored)


def test_aena_fingerprint_differs_when_content_changes() -> None:
    module = _load_script("bronze_to_silver")
    changed = _aena_doc(status="Retrasado", snapshot_at_utc="2026-12-29T09:00:00")
    assert module._aena_fingerprint(changed) != module._aena_fingerprint(_aena_doc())


def test_aena_filter_unchanged_docs_keeps_changed_and_new() -> None:
    module = _load_script("bronze_to_silver")
    existing = module._load_aena_fingerprints(
        _SinkWithRows([_aena_doc(), _raw_aena_row(), _row_without_id()])
    )
    unchanged = _aena_doc(snapshot_at_utc="2026-12-29T09:00:00")
    changed = _aena_doc(status="Retrasado", snapshot_at_utc="2026-12-29T09:00:00")
    new_flight = _aena_doc(flight_number="UX456", snapshot_at_utc="2026-12-29T09:00:00")
    kept = module._filter_unchanged_aena_docs([unchanged, changed, new_flight], existing)
    assert kept == [changed, new_flight]


def _raw_aena_row() -> dict[str, Any]:
    return {
        "source": "aena_infovuelos",
        "endpoint": "https://example.invalid/flights",
        "params": "{}",
        "response": '[{"numVuelo": "123"}]',
        "fetched_at": "2026-12-29T09:00:00+00:00",
        "_id": None,
    }


def _row_without_id() -> dict[str, Any]:
    row = _aena_doc()
    row["_id"] = None
    return row


class _SinkWithRows(FakeSink):
    """FakeSink pre-seeded with ops rows for the fingerprint loader."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self.rows["ops"] = list(rows)


def test_aena_dedupe_wiring_skips_unchanged_in_free_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    module = _load_script("bronze_to_silver")
    sink = _SinkWithRows([_aena_doc(), _raw_aena_row()])
    monkeypatch.setattr(module, "_backend", lambda group: sink)

    unchanged = _aena_doc(snapshot_at_utc="2026-12-29T09:00:00")
    del unchanged["_id"]
    changed = _aena_doc(status="Retrasado", snapshot_at_utc="2026-12-29T09:00:00")
    del changed["_id"]
    new_flight = _aena_doc(flight_number="UX456", snapshot_at_utc="2026-12-29T09:00:00")
    del new_flight["_id"]
    docs_by_hour = {
        datetime(2026, 12, 29, 9, tzinfo=UTC): [unchanged, changed, new_flight],
        datetime(2026, 12, 29, 10, tzinfo=UTC): [
            _aena_doc(status="Retrasado", snapshot_at_utc="2026-12-29T10:00:00"),
            _aena_doc(
                flight_number="UX456", snapshot_at_utc="2026-12-29T10:00:00"
            ),
        ],
    }
    for docs in docs_by_hour.values():
        for doc in docs:
            doc.pop("_id", None)
    monkeypatch.setattr(
        module,
        "_read_bronze_aena_infovuelos",
        lambda root, hour: docs_by_hour[hour],
    )

    hours = [datetime(2026, 12, 29, 9, tzinfo=UTC), datetime(2026, 12, 29, 10, tzinfo=UTC)]
    assert module._process_aena_hours("unused", hours, dry_run=False) == 0

    written = sink.rows["ops"][2:]  # first two are the seeded rows
    assert [row["flight_number"] for row in written] == ["IB123", "UX456"]
    assert written[0]["status"] == "Retrasado"
    done = sink.checkpoints[(module.CHECKPOINT_COLLECTION_AENA, "dates_done")]
    assert done == ["2026-12-29T09:00", "2026-12-29T10:00"]


class _OpsQuerySink:
    """Double recording the filters passed to ``query``."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = list(rows)
        self.filters: dict[str, Any] | None = None

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict[str, Any]]:
        self.filters = filters
        return [dict(row) for row in self.rows[:limit]]


def test_free_ops_rows_aena_filters_by_endpoint_in_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Entity docs share source=aena_infovuelos but carry no endpoint; the SQL
    # filter keeps the LIMIT scan on raw payload rows.
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    module = _load_script("bronze_to_silver")
    sink = _OpsQuerySink([_raw_aena_row()])
    monkeypatch.setattr(module, "_backend", lambda group: sink)

    rows = module._free_ops_rows("aena_infovuelos")

    assert sink.filters == {
        "source": "aena_infovuelos",
        "endpoint": module.AENA_FLIGHTS_ENDPOINT,
    }
    assert len(rows) == 1
