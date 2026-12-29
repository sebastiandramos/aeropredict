"""Final review batch B: free-mode dates, ops sources and ingest rejections.

These tests inject a real SQLite-backed Turso adapter through the storage
factory cache. ``get_storage_backend`` is never patched, so the factory routing
is exercised exactly as in production.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aeropredict.sources.aena_infovuelos import AENA_FLIGHTS_ENDPOINT
from aeropredict.storage_factory import _backends, reset_backends
from aeropredict.storage_turso import TursoBackend, apply_schema

_DATE = "2026-11-29"
_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load_script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"batch_b_{name}", _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def free_backends(monkeypatch: pytest.MonkeyPatch) -> Iterator[TursoBackend]:
    """Inject one in-memory Turso backend for every free group used here."""
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv(
        "FREE_ROUTES",
        "raw:turso,ops:turso,derived:turso,checkpoints:turso",
    )
    reset_backends()
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    apply_schema(connection)
    backend = TursoBackend("file:batch-b", "token", connection_factory=lambda: connection)
    for group in ("raw", "ops", "derived", "checkpoints"):
        _backends[("turso", group)] = backend
    yield backend
    reset_backends()
    connection.close()


@pytest.fixture(autouse=True)
def _no_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any accidental Delta import fail loudly in these free-mode tests."""
    monkeypatch.setitem(sys.modules, "deltalake", None)


def _silence_logging(monkeypatch: pytest.MonkeyPatch, module: Any) -> Any:
    monkeypatch.setattr(module, "setup_daily_logger", lambda: None, raising=False)
    monkeypatch.setattr(module, "close_silver", lambda: None, raising=False)
    return module


def _bronze(monkeypatch: pytest.MonkeyPatch) -> Any:
    return _silence_logging(monkeypatch, _load_script("bronze_to_silver"))


def _gold(monkeypatch: pytest.MonkeyPatch) -> Any:
    return _silence_logging(monkeypatch, _load_script("silver_to_gold"))


def _flight_payload(icao24: str, callsign: str) -> dict[str, Any]:
    moment = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    epoch = int(moment.timestamp())
    return {
        "icao24": icao24,
        "firstSeen": epoch,
        "lastSeen": epoch + 60,
        "callsign": callsign,
        "estDepartureAirport": "LEMD",
        "estArrivalAirport": "LEBL",
        "estDepartureAirportHorizDistance": 1.0,
        "estDepartureAirportVertDistance": 2.0,
        "estArrivalAirportHorizDistance": 3.0,
        "estArrivalAirportVertDistance": 4.0,
        "departureAirportCandidatesCount": 1,
        "arrivalAirportCandidatesCount": 1,
    }


def _write_raw_flights(backend: TursoBackend, flights: list[dict[str, Any]]) -> None:
    backend.write_raw(
        "raw",
        [{
            "source": "opensky",
            "endpoint": "/flights/departure",
            "params": json.dumps({"date": _DATE}),
            "ingestion_date": _DATE,
            "response": json.dumps(flights),
        }],
        ("ingestion_date", "endpoint", "params"),
    )


def _ops_row(source: str, params: dict[str, Any], response: Any, fetched_at: str) -> dict[str, Any]:
    # Free promotion filters AENA raw payloads by endpoint in SQL (entity docs
    # share the source but carry none), so seed the real collector endpoint.
    endpoint = AENA_FLIGHTS_ENDPOINT if source == "aena_infovuelos" else f"free://{source}"
    return {
        "source": source,
        "endpoint": endpoint,
        "params": json.dumps(params, sort_keys=True, default=str),
        "response": json.dumps(response, ensure_ascii=False, default=str),
        "fetched_at": fetched_at,
    }


def _write_ops_rows(backend: TursoBackend, rows: list[dict[str, Any]]) -> None:
    backend.write_raw("ops", rows, ("source", "endpoint", "params"))


def test_raw_flight_is_written_with_iso_date_and_aggregated_in_derived(
    free_backends: TursoBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_raw_flights(free_backends, [_flight_payload("abc123", "IB123")])

    bronze = _bronze(monkeypatch)
    assert bronze.main(["--date", _DATE, "--delta-root", "/missing/delta"]) == 0

    flight_rows = [
        row for row in free_backends.query("ops", {}, (), 100000)
        if row.get("icao24") == "abc123"
    ]
    assert len(flight_rows) == 1
    assert flight_rows[0]["flight_date"] == _DATE

    gold = _gold(monkeypatch)
    assert gold.main(["--date", _DATE]) == 0
    assert free_backends.query("derived", {"day": _DATE}, ("day", "total"), 10) == [
        {"day": _DATE, "total": 1}
    ]


def test_datetime_iso_flight_date_is_aggregated_without_duplicates(
    free_backends: TursoBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    moment = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    free_backends.write_raw(
        "ops",
        [{
            "icao24": "abc123",
            "callsign": "IB123",
            "first_seen": moment.isoformat(),
            "last_seen": moment.isoformat(),
            "flight_date": "2026-11-29 00:00:00+00:00",
        }],
        ("icao24", "first_seen", "callsign"),
    )

    gold = _gold(monkeypatch)
    assert gold.main(["--date", _DATE]) == 0
    assert free_backends.query("derived", {"day": _DATE}, ("day", "total"), 10) == [
        {"day": _DATE, "total": 1}
    ]


def test_mixed_ops_rows_only_count_valid_flights_for_explicit_date(
    free_backends: TursoBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Collector rows and date-less flights must not inflate ``derived.total``."""
    moment = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    previous = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    free_backends.write_raw("ops", [
        {
            "icao24": "abc123",
            "callsign": "IB123",
            "first_seen": moment.isoformat(),
            "last_seen": moment.isoformat(),
            "flight_date": _DATE,
        },
        {
            "icao24": "def456",
            "callsign": "VY456",
            "first_seen": moment.isoformat(),
            "last_seen": moment.isoformat(),
            "flight_date": "2026-11-29T00:00:00+00:00",
        },
        {
            "source": "weather_openmeteo",
            "endpoint": "free://weather_openmeteo",
            "params": "{}",
            "response": "{}",
            "fetched_at": moment.isoformat(),
            "flight_date": None,
        },
        {
            "icao24": "ghi789",
            "callsign": "UX789",
            "first_seen": previous.isoformat(),
            "last_seen": previous.isoformat(),
            "flight_date": None,
        },
        {
            "icao24": "jkl000",
            "callsign": "LH000",
            "first_seen": previous.isoformat(),
            "last_seen": previous.isoformat(),
            "flight_date": "2026-11-28",
        },
    ], ("flight_date",))

    gold = _gold(monkeypatch)
    assert gold.main(["--date", _DATE]) == 0

    derived = free_backends.query("derived", {}, (), 100000)
    assert derived == [{"day": _DATE, "total": 2}]
    assert all(row.get("day") not in (None, "None") for row in derived)
    assert all(row.get("total") not in (None, "None") for row in derived)
    source_fields = ("icao24", "callsign", "source", "endpoint", "params", "response")
    assert all(not any(field in row for field in source_fields) for row in derived)


def test_exact_and_iso_flight_dates_are_both_counted(
    free_backends: TursoBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exact date must not hide a second flight stored as ISO datetime."""
    moment = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
    free_backends.write_raw("ops", [
        {
            "icao24": "abc123",
            "callsign": "IB123",
            "first_seen": moment.isoformat(),
            "last_seen": moment.isoformat(),
            "flight_date": _DATE,
        },
        {
            "icao24": "def456",
            "callsign": "VY456",
            "first_seen": moment.isoformat(),
            "last_seen": moment.isoformat(),
            "flight_date": "2026-11-29T10:00:00Z",
        },
    ], ("icao24", "first_seen", "callsign"))

    gold = _gold(monkeypatch)
    assert gold.main(["--date", _DATE]) == 0
    assert free_backends.query("derived", {"day": _DATE}, ("day", "total"), 10) == [
        {"day": _DATE, "total": 2}
    ]


def test_six_collector_sources_are_promoted_from_ops_without_delta(
    free_backends: TursoBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched_at = f"{_DATE}T10:00:00+00:00"
    metar_csv = (
        "icaoId,rawOb,receiptTime,obsTime,temp,dewp,wdir,wspd,wgst,visib,altim,fltCat,clouds_base\n"
        "LEMD,LEMD 291000Z 28005KT 9999 SCT030 18/12 Q1020 NOSIG,2026-11-29T10:00:00Z,"
        "1764415200,18.0,12.0,280,5,8,9999,1020.0,VFR,3000\n"
    )
    euro_csv = "year,value\n2026,7\n"
    nager_rows = [{
        "date": "2026-11-29",
        "localName": "San José",
        "name": "San Jose",
        "countryCode": "ES",
        "global": False,
        "counties": ["AN"],
        "types": ["Public"],
    }]
    notam_snapshot = {
        "snapshot_at": f"{_DATE}T00:00:00Z",
        "layers": [{
            "layer": 1,
            "raw": {"features": [{"type": "Feature", "geometry": None, "properties": {}}]},
        }],
    }
    aena_flights = [{
        "numVuelo": "123",
        "iataCompania": "IB",
        "iataAena": "MAD",
        "fecha": "29/11/2026",
        "horaProgramada": "10:00:00",
        "tipoVuelo": "D",
    }]

    _write_ops_rows(free_backends, [
        _ops_row("weather_openmeteo", {"airport": "LEMD"}, {
            "airport_code": "LEMD",
            "hourly": {"time": [f"{_DATE}T10:00:00"], "temperature_2m": [18.0]},
        }, fetched_at),
        _ops_row("metar_awc", {"ids": "LEMD"}, metar_csv, fetched_at),
        _ops_row("holidays_nager_date", {"year": 2026}, nager_rows, fetched_at),
        _ops_row("holidays_python", {"year": 2026}, {
            "raw": {"ES": {"2026-11-29": "San José"}},
        }, fetched_at),
        _ops_row("eurocontrol_pru", {"filename": "pru.csv", "year": 2026}, euro_csv, fetched_at),
        _ops_row("notam_enaire", {"snapshot": _DATE}, notam_snapshot, fetched_at),
        _ops_row(
            "aena_infovuelos",
            {"airport": "MAD", "flightType": "departures"},
            aena_flights,
            fetched_at,
        ),
    ])

    bronze = _bronze(monkeypatch)
    assert bronze.main(["--date", _DATE, "--delta-root", "/missing/delta"]) == 0

    rows = free_backends.query("ops", {}, (), 100000)
    assert any(row.get("temperature_2m") == 18.0 for row in rows)  # weather
    assert any(row.get("icao_id") == "LEMD" for row in rows)  # metar
    assert any(row.get("source") == "nager_date" for row in rows)  # holidays Nager
    assert any(row.get("source") == "python_holidays" for row in rows)  # python-holidays
    assert any(row.get("source_file") == "pru.csv" for row in rows)  # EUROCONTROL
    assert any("feature" in row for row in rows)  # NOTAM
    assert any(row.get("snapshot_at_utc") for row in rows)  # AENA


def test_valid_flight_does_not_create_ingest_rejection(
    free_backends: TursoBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_raw_flights(free_backends, [_flight_payload("abc123", "IB123")])

    bronze = _bronze(monkeypatch)
    assert bronze.main(["--date", _DATE]) == 0

    assert free_backends.count("ingest_rejections", {"reason": "invalid_flight"}) == 0


def test_invalid_flight_creates_exactly_one_ingest_rejection(
    free_backends: TursoBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_raw_flights(
        free_backends,
        [_flight_payload("abc123", "IB123"), _flight_payload("not-hex", "IB999")],
    )

    bronze = _bronze(monkeypatch)
    assert bronze.main(["--date", _DATE]) == 0

    assert free_backends.count("ingest_rejections", {"reason": "invalid_flight"}) == 1
    assert len([
        row for row in free_backends.query("ops", {}, (), 100000)
        if row.get("icao24") == "abc123"
    ]) == 1
