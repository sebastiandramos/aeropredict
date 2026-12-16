"""Tests for scripts/build_feature_store.py — pure helpers & integration fakes.

Covers:
    - compute_retraso (delay derivation)
    - compute_retraso_10_min (binary target mapping)
    - select_cut_time_metar (data-leakage-safe METAR selection)
    - scheduled_to_cut_epoch (local→UTC conversion)

No network, no real DB, no real PostgreSQL.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_feature_store as bfs

pytestmark = pytest.mark.usefixtures("medallion_mode")

# ------------------------------------------------------------------
# compute_retraso
# ------------------------------------------------------------------


class TestComputeRetraso:
    """Unit tests for compute_retraso."""

    def test_positive_delay(self) -> None:
        """Given: scheduled 12:00, estimated 12:35. When: compute. Then: 35.0."""
        result = bfs.compute_retraso("2026-08-03T12:00:00", "2026-08-03T12:35:00")
        assert result == 35.0

    def test_zero_delay(self) -> None:
        """Given: same scheduled and estimated. When: compute. Then: 0.0."""
        result = bfs.compute_retraso("2026-08-03T12:00:00", "2026-08-03T12:00:00")
        assert result == 0.0

    def test_negative_delay(self) -> None:
        """Given: estimated before scheduled. When: compute. Then: negative."""
        result = bfs.compute_retraso("2026-08-03T12:00:00", "2026-08-03T11:50:00")
        assert result == -10.0

    def test_none_estimated(self) -> None:
        """Given: no estimated_local. When: compute. Then: None."""
        result = bfs.compute_retraso("2026-08-03T12:00:00", None)
        assert result is None

    def test_empty_estimated(self) -> None:
        """Given: empty estimated_local. When: compute. Then: None."""
        result = bfs.compute_retraso("2026-08-03T12:00:00", "")
        assert result is None

    def test_unparseable_estimated(self) -> None:
        """Given: bad estimated_local. When: compute. Then: None."""
        result = bfs.compute_retraso("2026-08-03T12:00:00", "not-a-date")
        assert result is None

    def test_unparseable_scheduled(self) -> None:
        """Given: bad scheduled_local. When: compute. Then: None."""
        result = bfs.compute_retraso("bad", "2026-08-03T12:00:00")
        assert result is None

    def test_rounding(self) -> None:
        """Given: 35 min 22 sec delay. When: compute. Then: 35.4 (rounded)."""
        result = bfs.compute_retraso("2026-08-03T12:00:00", "2026-08-03T12:35:22")
        assert result == 35.4

    def test_none_scheduled(self) -> None:
        """Given: None scheduled. When: compute. Then: None (TypeError caught)."""
        result = bfs.compute_retraso(None, "2026-08-03T12:00:00")  # type: ignore[arg-type]
        assert result is None


# ------------------------------------------------------------------
# compute_retraso_10_min
# ------------------------------------------------------------------


class TestComputeRetraso10Min:
    """Unit tests for compute_retraso_10_min binary target mapping."""

    def test_no_retraso_below_threshold(self) -> None:
        """Given: 9.9 min delay. When: map. Then: 'NO_RETRASO'."""
        assert bfs.compute_retraso_10_min(9.9) == "NO_RETRASO"

    def test_retraso_at_threshold(self) -> None:
        """Given: 10.0 min delay. When: map. Then: 'RETRASO'."""
        assert bfs.compute_retraso_10_min(10.0) == "RETRASO"

    def test_retraso_above_threshold(self) -> None:
        """Given: 35.0 min delay. When: map. Then: 'RETRASO'."""
        assert bfs.compute_retraso_10_min(35.0) == "RETRASO"

    def test_no_retraso_zero(self) -> None:
        """Given: 0.0 min delay. When: map. Then: 'NO_RETRASO'."""
        assert bfs.compute_retraso_10_min(0.0) == "NO_RETRASO"

    def test_no_retraso_negative(self) -> None:
        """Given: -5.0 min delay (early). When: map. Then: 'NO_RETRASO'."""
        assert bfs.compute_retraso_10_min(-5.0) == "NO_RETRASO"

    def test_none_delay(self) -> None:
        """Given: None delay. When: map. Then: None."""
        assert bfs.compute_retraso_10_min(None) is None

    def test_boundary_9_99(self) -> None:
        """Given: 9.99 min delay. When: map. Then: 'NO_RETRASO'."""
        assert bfs.compute_retraso_10_min(9.99) == "NO_RETRASO"

    def test_boundary_10_01(self) -> None:
        """Given: 10.01 min delay. When: map. Then: 'RETRASO'."""
        assert bfs.compute_retraso_10_min(10.01) == "RETRASO"


# ------------------------------------------------------------------
# select_cut_time_metar
# ------------------------------------------------------------------


def _metar_row(obs_time: int, temp: float = 25.0) -> dict:
    """Helper to create a minimal METAR row dict."""
    return {"obs_time": obs_time, "temp": temp, "dewp": 10.0, "relh": 40.0}


class TestSelectCutTimeMetar:
    """Unit tests for select_cut_time_metar (data-leakage-safe join)."""

    def test_returns_latest_before_cut(self) -> None:
        """Given: rows at t=100,200,300 and cut=250. When: select. Then: row at t=200."""
        rows = [_metar_row(100), _metar_row(200), _metar_row(300)]
        result = bfs.select_cut_time_metar(rows, 250)
        assert result is not None
        assert result["obs_time"] == 200

    def test_exact_cut_matches(self) -> None:
        """Given: row at t=200 and cut=200. When: select. Then: row at t=200."""
        rows = [_metar_row(100), _metar_row(200)]
        result = bfs.select_cut_time_metar(rows, 200)
        assert result is not None
        assert result["obs_time"] == 200

    def test_no_observation_before_cut(self) -> None:
        """Given: rows at t=300,400 and cut=200. When: select. Then: None."""
        rows = [_metar_row(300), _metar_row(400)]
        result = bfs.select_cut_time_metar(rows, 200)
        assert result is None

    def test_empty_list(self) -> None:
        """Given: empty metar list. When: select. Then: None."""
        result = bfs.select_cut_time_metar([], 1000)
        assert result is None

    def test_never_selects_after_cut(self) -> None:
        """Given: rows at t=100,200,300 and cut=150. When: select. Then: t=100, NOT t=200."""
        rows = [_metar_row(100), _metar_row(200), _metar_row(300)]
        result = bfs.select_cut_time_metar(rows, 150)
        assert result is not None
        assert result["obs_time"] == 100
        # Verify we never selected the row with obs_time > cut
        assert result["obs_time"] <= 150

    def test_single_row_before_cut(self) -> None:
        """Given: one row at t=100 and cut=200. When: select. Then: row at t=100."""
        rows = [_metar_row(100)]
        result = bfs.select_cut_time_metar(rows, 200)
        assert result is not None
        assert result["obs_time"] == 100

    def test_skips_none_obs_time(self) -> None:
        """Given: rows with obs_time=None interspersed. When: select. Then: correct row."""
        rows = [{"obs_time": None}, _metar_row(100), {"obs_time": None}, _metar_row(200)]
        result = bfs.select_cut_time_metar(rows, 150)
        assert result is not None
        assert result["obs_time"] == 100

    def test_all_none_obs_time(self) -> None:
        """Given: all rows have obs_time=None. When: select. Then: None."""
        rows = [{"obs_time": None}, {"obs_time": None}]
        result = bfs.select_cut_time_metar(rows, 1000)
        assert result is None

    def test_preserves_row_data(self) -> None:
        """Given: matching row with temp=27.3. When: select. Then: row preserved."""
        rows = [_metar_row(100, temp=27.3), _metar_row(200, temp=18.0)]
        result = bfs.select_cut_time_metar(rows, 150)
        assert result is not None
        assert result["temp"] == 27.3
        assert result["dewp"] == 10.0
        assert result["relh"] == 40.0


# ------------------------------------------------------------------
# scheduled_to_cut_epoch
# ------------------------------------------------------------------


class TestScheduledToCutEpoch:
    """Unit tests for scheduled_to_cut_epoch (local→UTC conversion)."""

    def test_midday_madrid_in_summer(self) -> None:
        """Given: 2026-08-03T12:00:00 (CEST = UTC+2). When: convert. Then: 10:00 UTC."""
        epoch = bfs.scheduled_to_cut_epoch("2026-08-03T12:00:00")
        # Verify: the UTC hour should be 10 (CEST offset = +2 in summer)
        utc_dt = datetime.fromtimestamp(epoch, tz=UTC)
        assert utc_dt.hour == 10
        assert utc_dt.minute == 0

    def test_midday_madrid_in_winter(self) -> None:
        """Given: 2026-01-15T12:00:00 (CET = UTC+1). When: convert. Then: 11:00 UTC."""
        epoch = bfs.scheduled_to_cut_epoch("2026-01-15T12:00:00")
        utc_dt = datetime.fromtimestamp(epoch, tz=UTC)
        assert utc_dt.hour == 11
        assert utc_dt.minute == 0

    def test_midnight(self) -> None:
        """Given: 2026-08-03T00:00:00 (CEST). When: convert. Then: previous day 22:00 UTC."""
        epoch = bfs.scheduled_to_cut_epoch("2026-08-03T00:00:00")
        utc_dt = datetime.fromtimestamp(epoch, tz=UTC)
        assert utc_dt.day == 2
        assert utc_dt.hour == 22

    def test_returns_float(self) -> None:
        """Given: valid local time. When: convert. Then: float."""
        epoch = bfs.scheduled_to_cut_epoch("2026-08-03T12:00:00")
        assert isinstance(epoch, float)


# ------------------------------------------------------------------
# Integration: build_feature_store with fake DB
# ------------------------------------------------------------------

# Columnas del schema NUEVO (13 columnas) de gold.feature_store.
NEW_FEATURE_STORE_COLUMNS = [
    "aena_airport_iata",
    "flight_number",
    "flight_type",
    "scheduled_local",
    "hora_vuelo",
    "dia_semana",
    "airline_iata",
    "other_airport_iata",
    "temperatura_metar",
    "punto_rocio_metar",
    "relh",
    "retraso_minutos",
    "retraso_10_min",
    "created_at",
]

# Columnas del schema ANTIGUO (28 columnas) que existía en Neon.
STALE_FEATURE_STORE_COLUMNS = [
    "icao24",
    "flight_date",
    "callsign",
    "departure_airport",
    "arrival_airport",
    "delay_minutes",
    "airborne_minutes",
    "departure_hour",
    "day_of_week",
    "month",
    "aircraft_type",
    "aircraft_manufacturer",
    "aircraft_operator",
    "aircraft_age_years",
    "route_daily_traffic",
    "route_total_density",
    "departure_airport_hourly_traffic",
    "arrival_airport_hourly_traffic",
    "dep_temperature",
    "dep_precipitation",
    "dep_wind_speed",
    "dep_visibility",
    "arr_temperature",
    "arr_precipitation",
    "arr_wind_speed",
    "arr_visibility",
    "schedule_source",
    "created_at",
]


class FakeCursor:
    """Minimal cursor stub for integration tests."""

    def __init__(
        self,
        results: list[tuple] | None = None,
        executed_sql: list[str] | None = None,
    ):
        self._results = results or []
        self.description: list[tuple] = []
        self.executed: list[tuple] = []
        self._executed_sql = executed_sql

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.executed.append((sql, params))
        if self._executed_sql is not None:
            self._executed_sql.append(sql)
        if self._results:
            self.description = [("col",)] * len(self._results[0])

    def fetchall(self) -> list[tuple]:
        return list(self._results)

    def fetchone(self) -> tuple | None:
        return self._results[0] if self._results else None

    def close(self) -> None:
        pass


class FakeConn:
    """Fake PostgreSQL connection for integration tests.

    The first ``cursor()`` call answers the information_schema query from
    ``_reconcile_feature_store_schema`` with a controllable column set
    (defaults to the NEW 13-column schema so existing tests no-op the
    reconcile). All executed SQL is aggregated in ``executed_sql``.
    """

    def __init__(
        self,
        departures: list[tuple] | None = None,
        feature_store_columns: list[str] | None = None,
    ):
        self.departures = departures or []
        self.feature_store_columns = (
            feature_store_columns
            if feature_store_columns is not None
            else list(NEW_FEATURE_STORE_COLUMNS)
        )
        self._schema_checked = False
        self.insert_calls: list[tuple] = []
        self.executed_sql: list[str] = []
        self.commits = 0
        self.closed = False

    def cursor(self) -> FakeCursor:
        # First cursor() is the information_schema query from the reconcile.
        if not self._schema_checked:
            self._schema_checked = True
            cur = FakeCursor(
                [(c,) for c in self.feature_store_columns],
                executed_sql=self.executed_sql,
            )
            cur.description = [("column_name",)]
            return cur
        # If first query is the deduped departures query, return those
        if self.departures and not self.insert_calls:
            cur = FakeCursor(self.departures, executed_sql=self.executed_sql)
            cur.description = [
                ("flight_number",), ("aena_airport_iata",), ("flight_type",),
                ("scheduled_local",), ("estimated_local",), ("airline_iata",),
                ("other_airport_iata",),
            ]
            return cur
        return FakeCursor(executed_sql=self.executed_sql)

    def commit(self) -> None:
        self.commits += 1


def _make_departure_row(
    flight_number: str = "IB1234",
    airport_iata: str = "MAD",
    scheduled_local: str = "2026-08-03T12:00:00",
    estimated_local: str | None = "2026-08-03T12:35:00",
    airline_iata: str = "IB",
    other_airport_iata: str = "BCN",
) -> dict:
    """Create a fake departure row dict matching _fetch_deduped_departures output."""
    return {
        "flight_number": flight_number,
        "aena_airport_iata": airport_iata,
        "flight_type": "departures",
        "scheduled_local": scheduled_local,
        "estimated_local": estimated_local,
        "airline_iata": airline_iata,
        "other_airport_iata": other_airport_iata,
    }


class TestBuildFeatureStoreIntegration:
    """Integration tests using fake connections and monkeypatched METAR/ICAO."""

    def test_dry_run_counts_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given: 2 departures, dry_run=True. When: build. Then: returns 0, no insert."""
        departures = [_make_departure_row(), _make_departure_row("VY5678", "BCN")]
        conn = FakeConn(departures)
        monkeypatch.setattr(bfs, "_get_conn", lambda: conn)
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures", lambda c: [_make_departure_row()],
        )

        # Patch checkpoint to return empty set
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())

        # Patch ICAO resolution
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")

        # Patch METAR fetch
        monkeypatch.setattr(
            bfs, "_fetch_metar_for_airport",
            lambda c, icao, epoch, min_epoch=None: [
                {"obs_time": int(epoch) - 3600, "temp": 25.0, "dewp": 10.0, "relh": 40.0},
            ],
        )

        n = bfs.build_feature_store(dry_run=True)
        assert n == 0
        assert conn.insert_calls == []

    def test_checkpoint_blocks_rebuild(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given: checkpoint 'done' exists. When: build without --force. Then: skip."""
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: {"done"})

        n = bfs.build_feature_store()
        assert n == 0

    def test_inserts_correct_columns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given: one departure with known values. When: build. Then: row has 13 columns."""
        departure = _make_departure_row()
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures", lambda c: [departure],
        )
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")
        monkeypatch.setattr(
            bfs, "_fetch_metar_for_airport",
            lambda c, icao, epoch, min_epoch=None: [
                {"obs_time": int(epoch) - 600, "temp": 22.5, "dewp": 8.0, "relh": 35.0},
            ],
        )

        # Capture inserted rows
        captured_rows: list = []

        def fake_execute_values(cur, sql, argslist, **kwargs):
            captured_rows.extend(argslist)

        monkeypatch.setattr(bfs, "execute_values", fake_execute_values)

        n = bfs.build_feature_store()
        assert n == 1
        assert len(captured_rows) == 1
        row = captured_rows[0]
        assert row[0] == "MAD"  # aena_airport_iata
        assert row[1] == "IB1234"  # flight_number
        assert row[2] == "departures"  # flight_type
        assert row[3] == "2026-08-03T12:00:00"  # scheduled_local
        assert row[4] == 12  # hora_vuelo
        assert row[5] == 1  # dia_semana (Mon=1)
        assert row[6] == "IB"  # airline_iata
        assert row[7] == "BCN"  # other_airport_iata
        assert row[8] == 22.5  # temperatura_metar
        assert row[9] == 8.0  # punto_rocio_metar
        assert row[10] == 35.0  # relh
        assert row[11] == 35.0  # retraso_minutos (35 min)
        assert row[12] == "RETRASO"  # retraso_10_min

    def test_no_estimated_local_sets_none_targets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given: departure without estimated_local. When: build. Then: targets are None."""
        departure = _make_departure_row(estimated_local=None)
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures", lambda c: [departure],
        )
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")
        monkeypatch.setattr(bfs, "_fetch_metar_for_airport", lambda c, i, e, min_epoch=None: [])

        captured_rows: list = []
        monkeypatch.setattr(
            bfs, "execute_values",
            lambda cur, sql, al, **kw: captured_rows.extend(al),
        )

        n = bfs.build_feature_store()
        assert n == 1
        row = captured_rows[0]
        assert row[11] is None  # retraso_minutos
        assert row[12] is None  # retraso_10_min

    def test_no_metar_sets_null_weather(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given: no METAR for airport. When: build. Then: weather cols are None."""
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures",
            lambda c: [_make_departure_row()],
        )
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")
        monkeypatch.setattr(bfs, "_fetch_metar_for_airport", lambda c, i, e, min_epoch=None: [])

        captured_rows: list = []
        monkeypatch.setattr(
            bfs, "execute_values",
            lambda cur, sql, al, **kw: captured_rows.extend(al),
        )

        n = bfs.build_feature_store()
        assert n == 1
        row = captured_rows[0]
        assert row[8] is None  # temperatura_metar
        assert row[9] is None  # punto_rocio_metar
        assert row[10] is None  # relh

    def test_unresolvable_icao_skips_flight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given: airport not in ICAO mapping. When: build. Then: flight skipped."""
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures",
            lambda c: [_make_departure_row(airport_iata="ZZZ")],
        )
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: None)

        n = bfs.build_feature_store()
        assert n == 0

    def test_metar_leakage_prevention(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given: METAR obs AFTER cut time. When: build. Then: weather is None (no leak)."""
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures",
            lambda c: [_make_departure_row()],
        )
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")
        # METAR obs_time is AFTER the cut (future observation = leakage)
        monkeypatch.setattr(
            bfs, "_fetch_metar_for_airport",
            lambda c, i, e, min_epoch=None: [
                {"obs_time": int(e) + 3600, "temp": 99.0, "dewp": 0.0, "relh": 0.0},
            ],
        )

        captured_rows: list = []
        monkeypatch.setattr(
            bfs, "execute_values",
            lambda cur, sql, al, **kw: captured_rows.extend(al),
        )

        n = bfs.build_feature_store()
        assert n == 1
        row = captured_rows[0]
        assert row[8] is None  # temperatura_metar — no leakage
        assert row[9] is None  # punto_rocio_metar
        assert row[10] is None  # relh

    def test_invalid_retraso_category_skips_flight(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Given: compute_retraso_10_min returns a value outside the catalog.
        When: build. Then: flight skipped (invariant violation)."""
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures",
            lambda c: [_make_departure_row()],
        )
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")
        monkeypatch.setattr(
            bfs, "_fetch_metar_for_airport",
            lambda c, i, e, min_epoch=None: [
                {"obs_time": int(e) - 600, "temp": 22.5, "dewp": 8.0, "relh": 35.0},
            ],
        )
        monkeypatch.setattr(
            bfs, "compute_retraso_10_min",
            lambda _retraso: "DESCONOCIDO",  # fuera de {None, RETRASO, NO_RETRASO}
        )

        captured_rows: list = []
        monkeypatch.setattr(
            bfs, "execute_values",
            lambda cur, sql, al, **kw: captured_rows.extend(al),
        )

        n = bfs.build_feature_store()
        assert n == 0
        assert captured_rows == []

    def test_metar_preload_covers_later_flights(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Given: two departures for the same airport, the first outside METAR
        coverage (August) and the second inside it (2026-09-18). When: build.
        Then: the METAR fetch happens ONCE over the GLOBAL window and the later
        flight gets non-NULL weather (the old lazy cache froze the window to
        the first flight's cut_epoch → NULL features)."""
        early = _make_departure_row("IB0001", "MAD", "2026-08-03T12:00:00")
        late = _make_departure_row("IB0002", "MAD", "2026-09-18T12:00:00")
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(bfs, "_fetch_deduped_departures", lambda c: [early, late])
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")

        cut_late = bfs.scheduled_to_cut_epoch("2026-09-18T12:00:00")
        obs = [
            {"obs_time": int(cut_late) - 3600, "temp": 21.0, "dewp": 9.0, "relh": 55.0},
        ]
        fetch_calls: list[tuple] = []

        def fake_fetch(c, icao, max_epoch, min_epoch=None):
            fetch_calls.append((icao, min_epoch, max_epoch))
            lo = min_epoch if min_epoch is not None else int(max_epoch) - 7 * 86400
            return [r for r in obs if lo <= r["obs_time"] <= max_epoch]

        monkeypatch.setattr(bfs, "_fetch_metar_for_airport", fake_fetch)
        captured_rows: list = []
        monkeypatch.setattr(
            bfs, "execute_values",
            lambda cur, sql, al, **kw: captured_rows.extend(al),
        )

        n = bfs.build_feature_store()
        assert n == 2
        # ONE fetch (the preload) over the global window, not per-flight
        assert len(fetch_calls) == 1
        icao, min_epoch, max_epoch = fetch_calls[0]
        assert icao == "LEMD"
        assert min_epoch == bfs.scheduled_to_cut_epoch("2026-08-03T12:00:00") - 7 * 86400
        assert max_epoch == cut_late
        # Early flight: no METAR in its window → None (correct)
        assert captured_rows[0][8] is None
        # Late flight: inside coverage → the obs is joined (the bug fix)
        assert captured_rows[1][8] == 21.0
        assert captured_rows[1][9] == 9.0
        assert captured_rows[1][10] == 55.0


# ------------------------------------------------------------------
# _reconcile_feature_store_schema — direct unit tests
# ------------------------------------------------------------------


class TestReconcileFeatureStoreSchema:
    """Direct unit tests for _reconcile_feature_store_schema branches."""

    def test_new_schema_returns_false(self) -> None:
        """Given: new 13-col schema. When: reconcile. Then: False (no-op)."""
        conn = FakeConn(feature_store_columns=NEW_FEATURE_STORE_COLUMNS)
        assert bfs._reconcile_feature_store_schema(conn) is False
        assert not any("DROP TABLE" in s for s in conn.executed_sql)

    def test_missing_table_returns_false(self) -> None:
        """Given: no rows from information_schema. When: reconcile. Then: False."""
        conn = FakeConn(feature_store_columns=[])
        assert bfs._reconcile_feature_store_schema(conn) is False

    def test_stale_schema_migrates_returns_true(self) -> None:
        """Given: stale 28-col schema. When: reconcile. Then: True + DROP+CREATE."""
        conn = FakeConn(feature_store_columns=STALE_FEATURE_STORE_COLUMNS)
        assert bfs._reconcile_feature_store_schema(conn) is True
        assert "DROP TABLE IF EXISTS gold.feature_store CASCADE" in conn.executed_sql
        assert any(
            "CREATE TABLE IF NOT EXISTS gold.feature_store" in s
            for s in conn.executed_sql
        )

    def test_stale_schema_dry_run_returns_none(self) -> None:
        """Given: stale schema + dry_run. When: reconcile. Then: None, no DROP."""
        conn = FakeConn(feature_store_columns=STALE_FEATURE_STORE_COLUMNS)
        assert bfs._reconcile_feature_store_schema(conn, dry_run=True) is None
        assert not any("DROP TABLE" in s for s in conn.executed_sql)


# ------------------------------------------------------------------
# Schema auto-migration — integration tests
# ------------------------------------------------------------------


class TestFeatureStoreSchemaMigration:
    """build_feature_store auto-migration of a stale gold.feature_store."""

    def test_stale_schema_migrates_clears_checkpoint_and_repopulates(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Given: stale 28-col feature_store + checkpoint 'done'. When: build.
        Then: DROP+CREATE executed, checkpoint cleared, rows inserted."""
        conn = FakeConn(feature_store_columns=STALE_FEATURE_STORE_COLUMNS)
        monkeypatch.setattr(bfs, "_get_conn", lambda: conn)

        # Mutable checkpoint store: clear_checkpoints empties it so the
        # short-circuit no longer fires and the INSERT loop repopulates.
        checkpoint_store = {"done"}

        def fake_get_checkpoint_set(_collection: str) -> set[str]:
            return set(checkpoint_store)

        def fake_clear_checkpoints(_collection: str) -> None:
            checkpoint_store.clear()

        monkeypatch.setattr(bfs, "get_checkpoint_set", fake_get_checkpoint_set)
        monkeypatch.setattr(bfs, "clear_checkpoints", fake_clear_checkpoints)
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures", lambda c: [_make_departure_row()],
        )
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")
        monkeypatch.setattr(bfs, "_fetch_metar_for_airport", lambda c, i, e, min_epoch=None: [])

        captured_rows: list = []
        monkeypatch.setattr(
            bfs, "execute_values",
            lambda cur, sql, al, **kw: captured_rows.extend(al),
        )

        n = bfs.build_feature_store()
        assert n == 1
        assert checkpoint_store == set()  # checkpoint cleared
        assert "DROP TABLE IF EXISTS gold.feature_store CASCADE" in conn.executed_sql
        assert len(captured_rows) == 1

    def test_dry_run_stale_schema_short_circuits(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Given: stale schema + dry_run=True. When: build. Then: returns 0,
        no DROP executed, checkpoint NOT cleared."""
        conn = FakeConn(feature_store_columns=STALE_FEATURE_STORE_COLUMNS)
        monkeypatch.setattr(bfs, "_get_conn", lambda: conn)
        cleared: list[str] = []
        monkeypatch.setattr(bfs, "clear_checkpoints", lambda c: cleared.append(c))

        n = bfs.build_feature_store(dry_run=True)
        assert n == 0
        assert not any("DROP TABLE" in s for s in conn.executed_sql)
        assert cleared == []

    def test_new_schema_with_checkpoint_short_circuits(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Given: new schema + checkpoint 'done'. When: build. Then: reconcile
        no-ops and the existing short-circuit returns 0."""
        conn = FakeConn(feature_store_columns=NEW_FEATURE_STORE_COLUMNS)
        monkeypatch.setattr(bfs, "_get_conn", lambda: conn)
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: {"done"})

        n = bfs.build_feature_store()
        assert n == 0
        assert not any("DROP TABLE" in s for s in conn.executed_sql)

    def test_missing_flight_type_skips_flight(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Given: departure without flight_type (NOT NULL + PK in gold).
        When: build. Then: flight skipped before insert."""
        departure = _make_departure_row()
        departure["flight_type"] = None
        monkeypatch.setattr(bfs, "_get_conn", lambda: FakeConn())
        monkeypatch.setattr(
            bfs, "_fetch_deduped_departures",
            lambda c: [departure],
        )
        monkeypatch.setattr(bfs, "get_checkpoint_set", lambda c: set())
        monkeypatch.setattr(bfs, "_resolve_icao", lambda iata, c: "LEMD")
        monkeypatch.setattr(
            bfs, "_fetch_metar_for_airport",
            lambda c, i, e, min_epoch=None: [
                {"obs_time": int(e) - 600, "temp": 22.5, "dewp": 8.0, "relh": 35.0},
            ],
        )

        captured_rows: list = []
        monkeypatch.setattr(
            bfs, "execute_values",
            lambda cur, sql, al, **kw: captured_rows.extend(al),
        )

        n = bfs.build_feature_store()
        assert n == 0
        assert captured_rows == []


# ------------------------------------------------------------------
# _magnus_dew_point (dew point for the Open-Meteo fallback path)
# ------------------------------------------------------------------


class TestMagnusDewPoint:
    """Unit tests for the Magnus approximation used when gold.weather lacks dew_point_2m."""

    def test_known_value_matches_reference(self) -> None:
        """Given: 20 C / 50% RH. Then: ~9.3 C (reference Magnus result)."""
        assert bfs._magnus_dew_point(20.0, 50.0) == pytest.approx(9.3, abs=0.2)

    def test_saturated_air_equals_temperature(self) -> None:
        """Given: RH 100%. Then: dew point equals temperature."""
        assert bfs._magnus_dew_point(15.0, 100.0) == pytest.approx(15.0, abs=0.05)

    def test_dry_air_dew_point_far_below_temperature(self) -> None:
        """Given: 30 C / 19% RH. Then: dew point well below temperature."""
        dewp = bfs._magnus_dew_point(30.0, 19.0)
        assert dewp is not None
        assert dewp < 10.0

    def test_returns_none_when_temp_missing(self) -> None:
        """Given: no temperature. Then: None (cannot derive)."""
        assert bfs._magnus_dew_point(None, 50.0) is None

    def test_returns_none_when_relh_missing(self) -> None:
        """Given: no relative humidity. Then: None (cannot derive)."""
        assert bfs._magnus_dew_point(20.0, None) is None

    def test_returns_none_for_out_of_range_relh(self) -> None:
        """Given: RH 0 / negative / >100. Then: None (guards the log domain)."""
        assert bfs._magnus_dew_point(20.0, 0.0) is None
        assert bfs._magnus_dew_point(20.0, -5.0) is None
        assert bfs._magnus_dew_point(20.0, 150.0) is None


# ------------------------------------------------------------------
# Free mode: feature store reads Turso ops (AENA departures + METAR)
# ------------------------------------------------------------------


class TestFreeFeatureStoreReadsOps:
    """In free mode the source group must be ``ops`` (not ``derived``)."""

    def _fake_backend(self, rows=None):
        class FakeBackend:
            def __init__(self):
                self.rows = rows or []
                self.written = []
                self.checkpoint = None

            def iterate(self, group, filters, batch_size):
                return iter(self.rows)

            def delete_all(self, group):
                return 0

            def write_feature_row(self, group, new_rows, keys):
                self.written.extend(new_rows)
                return len(new_rows)

            def get_checkpoint(self, collection, key):
                return self.checkpoint

            def set_checkpoint(self, collection, key, value):
                self.checkpoint = value

        return FakeBackend()

    def test_free_build_reads_ops_and_joins_metar(self, monkeypatch):
        monkeypatch.setenv("DATA_BACKEND", "free")
        from aeropredict import storage_factory

        storage_factory.reset_backends()

        cut_epoch = int(bfs.scheduled_to_cut_epoch("2026-12-14T09:30:00"))
        ops_rows = [
            {
                "flight_type": "departures",
                "aena_airport_iata": "MAD",
                "flight_number": "IB1234",
                "scheduled_local": "2026-12-14T09:30:00",
                "estimated_local": "2026-12-14T09:45:00",
                "airline_iata": "IB",
                "other_airport_iata": "IBZ",
            },
            {
                "icao_id": "LEMD",
                "obs_time": cut_epoch - 600,
                "temp": 12.0,
                "dewp": 7.0,
                "relh": 68.0,
            },
        ]
        fakes = {
            "ops": self._fake_backend(ops_rows),
            "checkpoints": self._fake_backend(),
            "feature_store": self._fake_backend(),
        }
        requested_groups: list[str] = []

        def fake_backend(group):
            requested_groups.append(group)
            return fakes[group]

        monkeypatch.setattr(bfs, "_backend", fake_backend)
        monkeypatch.setattr(bfs, "get_icao_for_iata", lambda iata: "LEMD")

        inserted = bfs._build_feature_store_free(dry_run=False, reset=False, force=False)

        assert "ops" in requested_groups  # Fix: la fuente free es ops, no derived
        assert inserted == 1
        row = fakes["feature_store"].written[0]
        assert row["aena_airport_iata"] == "MAD"
        assert row["flight_number"] == "IB1234"
        assert row["temperatura_metar"] == 12.0  # METAR unido por icao + cut time
        assert row["retraso_minutos"] == 15.0
        assert fakes["checkpoints"].checkpoint is True

        storage_factory.reset_backends()

    def test_free_fallback_uses_open_meteo_when_no_metar(self, monkeypatch):
        """Sin METAR, el corte usa la fila Open-Meteo (timestamp ISO + Magnus)."""
        monkeypatch.setenv("DATA_BACKEND", "free")
        from aeropredict import storage_factory

        storage_factory.reset_backends()

        ops_rows = [
            {
                "flight_type": "departures",
                "aena_airport_iata": "MAD",
                "flight_number": "IB1234",
                "scheduled_local": "2026-12-14T09:30:00",
                "estimated_local": "2026-12-14T09:45:00",
                "airline_iata": "IB",
                "other_airport_iata": "IBZ",
            },
            {
                "airport_code": "LEMD",
                "timestamp": "2026-12-14T08:00:00+00:00",
                "temperature_2m": 11.5,
                "relative_humidity_2m": 70.0,
                "dew_point_2m": None,
            },
        ]
        fakes = {
            "ops": self._fake_backend(ops_rows),
            "checkpoints": self._fake_backend(),
            "feature_store": self._fake_backend(),
        }
        monkeypatch.setattr(bfs, "_backend", lambda group: fakes[group])
        monkeypatch.setattr(bfs, "get_icao_for_iata", lambda iata: "LEMD")

        inserted = bfs._build_feature_store_free(dry_run=False, reset=False, force=False)

        assert inserted == 1
        row = fakes["feature_store"].written[0]
        assert row["temperatura_metar"] == 11.5
        # dew_point_2m ausente → Magnus con (11.5, 70.0); debe ser < temp
        assert row["punto_rocio_metar"] is not None
        assert row["punto_rocio_metar"] < row["temperatura_metar"]
        assert row["relh"] == 70.0

        storage_factory.reset_backends()

    def test_free_metar_wins_over_open_meteo_at_cut(self, monkeypatch):
        """Con ambos, gana el METAR más reciente en/bajo el cut time."""
        monkeypatch.setenv("DATA_BACKEND", "free")
        from aeropredict import storage_factory

        storage_factory.reset_backends()

        cut_epoch = int(bfs.scheduled_to_cut_epoch("2026-12-14T09:30:00"))
        ops_rows = [
            {
                "flight_type": "departures",
                "aena_airport_iata": "MAD",
                "flight_number": "IB1234",
                "scheduled_local": "2026-12-14T09:30:00",
                "estimated_local": "2026-12-14T09:45:00",
                "airline_iata": "IB",
                "other_airport_iata": "IBZ",
            },
            {
                "airport_code": "LEMD",
                "timestamp": "2026-12-14T08:00:00+00:00",
                "temperature_2m": 11.5,
                "relative_humidity_2m": 70.0,
                "dew_point_2m": 6.4,
            },
            {
                "icao_id": "LEMD",
                "obs_time": cut_epoch - 300,
                "temp": 9.0,
                "dewp": 5.0,
                "relh": 75.0,
            },
        ]
        fakes = {
            "ops": self._fake_backend(ops_rows),
            "checkpoints": self._fake_backend(),
            "feature_store": self._fake_backend(),
        }
        monkeypatch.setattr(bfs, "_backend", lambda group: fakes[group])
        monkeypatch.setattr(bfs, "get_icao_for_iata", lambda iata: "LEMD")

        assert bfs._build_feature_store_free(dry_run=False, reset=False, force=False) == 1
        row = fakes["feature_store"].written[0]
        assert row["temperatura_metar"] == 9.0  # METAR (08:25) > Open-Meteo (08:00)

        storage_factory.reset_backends()
