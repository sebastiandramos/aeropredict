import importlib.util
from pathlib import Path

import pytest


def _load_collect_weather_module():
    module_path = Path(__file__).resolve().parents[1] / "scripts" / "collect_weather.py"
    spec = importlib.util.spec_from_file_location("collect_weather_module", module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class DummyAdapter:
    """Réplica del contrato real de OpenMeteoAdapter.get_weather_batch:

    Devuelve el dict enriquecido con ``airport_code`` (que es lo que consume
    ``bronze_to_silver._build_weather_docs``) y el payload crudo en ``raw``.
    """

    def get_weather_batch(self, icao, start_date, end_date):
        return {
            "airport_code": icao,
            "latitude": 40.0,
            "longitude": -3.0,
            "start_date": start_date,
            "end_date": end_date,
            "hourly": {
                "time": ["2026-06-01T00:00:00"],
                "temperature_2m": [20.0],
                "precipitation": [0.0],
                "wind_speed_10m": [5.0],
                "wind_gusts_10m": [7.0],
                "visibility": [10000.0],
                "cloud_cover": [20.0],
                "relative_humidity_2m": [60.0],
            },
            "raw": {"ok": True},
        }


@pytest.mark.usefixtures("medallion_mode")
def test_collect_weather_only_writes_bronze(monkeypatch):
    module = _load_collect_weather_module()

    monkeypatch.setattr(
        module, "_get_airport_date_ranges",
        lambda airport=None: [
            ("LEAL", "2026-06-01", "2026-06-02")
        ],
    )
    monkeypatch.setattr(module, "_has_weather", lambda airport, date: False)

    monkeypatch.setattr(module, "OpenMeteoAdapter", DummyAdapter)

    raw_calls = []

    def fake_write_raw_json(*args, **kwargs):
        raw_calls.append((args, kwargs))
        return 1

    monkeypatch.setattr(module, "write_raw_json", fake_write_raw_json)

    stats = module.collect_weather(
        airport="LEAL", days_back=2,
        dry_run=False, delta_root="data/raw",
    )

    assert stats["weather_written"] == 1
    assert raw_calls


@pytest.mark.usefixtures("medallion_mode")
def test_collect_weather_persists_airport_code_in_bronze_payload(monkeypatch):
    """El payload guardado en Bronze debe conservar ``airport_code``.

    Regression: se escribía ``data.get("raw", data)`` (payload crudo de
    Open-Meteo sin ``airport_code``), por lo que
    ``bronze_to_silver._build_weather_docs`` devolvía siempre [] y la
    colección Silver ``weather`` nunca se poblaba (observado en Neon:
    MONGO_weather: 0).
    """
    module = _load_collect_weather_module()

    monkeypatch.setattr(
        module, "_get_airport_date_ranges",
        lambda airport=None: [
            ("LEAL", "2026-06-01", "2026-06-02")
        ],
    )
    monkeypatch.setattr(module, "_has_weather", lambda airport, date: False)
    monkeypatch.setattr(module, "OpenMeteoAdapter", DummyAdapter)

    written = []

    def fake_write_raw_json(*args, **kwargs):
        written.append(args)
        return 1

    monkeypatch.setattr(module, "write_raw_json", fake_write_raw_json)

    module.collect_weather(
        airport="LEAL", days_back=2,
        dry_run=False, delta_root="data/raw",
    )

    assert written, "write_raw_json debe haberse llamado"
    # write_raw_json(source_name, path, params, data, delta_root)
    stored_payload = written[0][3]
    assert stored_payload.get("airport_code") == "LEAL", (
        "el payload Bronze debe conservar airport_code para que "
        "bronze_to_silver._build_weather_docs genere documentos"
    )


class FakeOpsWeather:
    """Backend ops falso: max() para rangos, query() para _has_weather."""

    def __init__(self, has_days):
        self.has_days = has_days
        self.queries: list[dict] = []
        self.written: list[dict] = []

    def max(self, group, column, filters):
        assert group == "ops" and column == "flight_date"
        return "2026-12-16"

    def query(self, group, filters, projection, limit):
        self.queries.append(dict(filters))
        key = (filters.get("airport_code"), filters.get("flight_date"))
        return [{"x": 1}] if key in self.has_days else []

    def write_raw(self, group, rows, keys):
        self.written.extend(rows)
        return len(rows)


def _free_weather_module(monkeypatch, fake_ops):
    monkeypatch.setenv("DATA_BACKEND", "free")
    from aeropredict import storage_factory

    storage_factory.reset_backends()
    module = _load_collect_weather_module()
    monkeypatch.setattr(module, "_backend", lambda group: fake_ops)
    monkeypatch.setattr(module, "OpenMeteoAdapter", DummyAdapter)
    return module


def test_free_ranges_come_from_max_not_truncated_query(monkeypatch):
    """Los rangos free usan MAX(flight_date); sin escaneo de 100k filas."""
    fake_ops = FakeOpsWeather(has_days=set())
    module = _free_weather_module(monkeypatch, fake_ops)

    ranges = module._free_airport_date_ranges("LEAL")

    assert ranges == [("LEAL", "2026-12-16", "2026-12-16")]
    assert fake_ops.queries == []  # MAX, no query con LIMIT


def test_free_skip_requires_full_range_so_end_day_gets_collected(monkeypatch):
    """Si start tiene weather pero end no, se colecta (no se salta entero)."""
    fake_ops = FakeOpsWeather(has_days={("LEAL", "2026-12-15")})
    module = _free_weather_module(monkeypatch, fake_ops)

    stats = module.collect_weather(
        airport="LEAL", days_back=2, dry_run=False, delta_root="data/raw",
    )

    assert stats["weather_written"] == 1
    assert stats["skipped"] == 0
    assert fake_ops.written, "el payload del día end debe escribirse"


def test_free_skip_when_full_range_already_has_weather(monkeypatch):
    """Con start y end cubiertos, se salta (comportamiento idempotente)."""
    fake_ops = FakeOpsWeather(has_days={("LEAL", "2026-12-15"), ("LEAL", "2026-12-16")})
    module = _free_weather_module(monkeypatch, fake_ops)

    stats = module.collect_weather(
        airport="LEAL", days_back=2, dry_run=False, delta_root="data/raw",
    )

    assert stats["weather_written"] == 0
    assert stats["skipped"] == 1
    assert not fake_ops.written
