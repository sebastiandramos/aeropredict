"""Tests de los doc builders puros de Bronze → Silver (fuentes complementarias).

Patrón importlib de ``tests/test_bronze_to_silver_weather.py``: se carga
``scripts/bronze_to_silver.py`` sin ejecutar su ``main`` y se prueban los
builders puros (sin Delta, sin Mongo) con fixtures pequeños y realistas.
"""

import importlib.util
import json
from datetime import UTC, date, datetime
from pathlib import Path


def _load_bronze_to_silver_module():
    module_path = Path(__file__).resolve().parents[1] / "scripts" / "bronze_to_silver.py"
    spec = importlib.util.spec_from_file_location("bronze_to_silver_module", module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _bronze_row(source, endpoint, params, response):
    """Fila Bronze realista según RAW_ROW_SCHEMA (fetched_at se omite aquí)."""
    return {
        "source": source,
        "endpoint": endpoint,
        "params": json.dumps(params),
        "response": response,
    }


# ---------------------------------------------------------------------------
# METAR (NOAA AWC) — CSV camelCase, skip filas sin icaoId, coerción numérica
# ---------------------------------------------------------------------------

METAR_CSV = (
    "icaoId,rawOb,receiptTime,obsTime,temp,dewp,wdir,wspd,wgst,visib,altim,fltCat,clouds_base\n"
    "LEMD,LEMD 010900Z 28005KT 9999 SCT030 18/12 Q1020 NOSIG,2026-08-01T09:00:00Z,1754046000,"
    "18.0,12.0,280,5,8,9999,1020.0,VFR,3000\n"
    ",,,,,,,,,,,,\n"
    "LEBL,LEBL 010905Z 09003KT 9000 -RA BKN012 20/M,2026-08-01T09:05:00Z,1754046300,"
    "M,,N/A,3,,9000,1019.0,MVFR,\n"
)


def test_build_metar_docs_maps_camelcase_and_skips_empty_icao():
    module = _load_bronze_to_silver_module()
    rows = [_bronze_row("metar_awc", "https://aviationweather.gov/api/data/metar",
                        {"ids": "LEMD,LEBL", "hours": 48}, METAR_CSV)]

    docs = module._build_metar_docs(rows)

    assert len(docs) == 2  # la fila con icaoId vacío se omite
    assert docs[0] == {
        "icao_id": "LEMD",
        "raw_ob": "LEMD 010900Z 28005KT 9999 SCT030 18/12 Q1020 NOSIG",
        "receipt_time": "2026-08-01T09:00:00Z",
        "obs_time": 1754046000,
        "temp": 18.0,
        "dewp": 12.0,
        "relh": 68.0,
        "wdir": 280,
        "wspd": 5,
        "wgst": 8,
        "visib": "9999",
        "altim": 1020.0,
        "flt_cat": "VFR",
        "clouds_base": 3000,
    }
    assert docs[1] == {
        "icao_id": "LEBL",
        "raw_ob": "LEBL 010905Z 09003KT 9000 -RA BKN012 20/M",
        "receipt_time": "2026-08-01T09:05:00Z",
        "obs_time": 1754046300,
        "temp": None,          # "M" → None
        "dewp": None,          # vacío → None
        "relh": None,          # temp or dewp missing → None
        "wdir": None,          # "N/A" → None
        "wspd": 3,
        "wgst": None,          # vacío → None
        "visib": "9000",
        "altim": 1019.0,
        "flt_cat": "MVFR",
        "clouds_base": None,   # vacío → None
    }


def test_build_metar_docs_empty_response_yields_no_docs():
    module = _load_bronze_to_silver_module()

    assert module._build_metar_docs([]) == []
    assert module._build_metar_docs([{"response": None}]) == []


# ---------------------------------------------------------------------------
# METAR (NOAA AWC) - respuesta JSON real de la API (camelCase)
# ---------------------------------------------------------------------------

METAR_JSON = json.dumps([
    {
        "icaoId": "LEMD",
        "rawOb": "METAR LEMD 140930Z 25008KT 9999 FEW025 12/07 Q1015 NOSIG",
        "receiptTime": "2026-12-14T09:35:00.000Z",
        "obsTime": 1765707000,
        "temp": 12.0,
        "dewp": 7.0,
        "wdir": 250,
        "wspd": 8,
        "wgst": None,
        "visib": "9999",
        "altim": 1015.0,
        "fltCat": "VFR",
        "clouds_base": 2500,
    },
    {
        "icaoId": None, "rawOb": "", "receiptTime": "", "obsTime": None,
        "temp": None, "dewp": None, "wdir": None, "wspd": None, "wgst": None,
        "visib": "", "altim": None, "fltCat": "", "clouds_base": None,
    },
])


def test_build_metar_docs_parses_json_response_from_ops():
    """La API AWC devuelve JSON; el builder no debe tratarlo como CSV vacío."""
    module = _load_bronze_to_silver_module()
    rows = [_bronze_row("metar_awc", "https://aviationweather.gov/api/data/metar",
                        {"ids": "LEMD", "hours": 48}, METAR_JSON)]

    docs = module._build_metar_docs(rows)

    assert len(docs) == 1  # la entrada sin icaoId se omite
    assert docs[0]["icao_id"] == "LEMD"
    assert docs[0]["obs_time"] == 1765707000
    assert docs[0]["temp"] == 12.0
    assert docs[0]["raw_ob"].startswith("METAR LEMD")


def test_weather_docs_selected_by_fetched_at_not_flight_date():
    """Un payload weather cubre un rango: el día de ingesta es fetched_at."""
    module = _load_bronze_to_silver_module()
    rows = [{
        "source": "weather_openmeteo",
        "endpoint": "https://api.open-meteo.com/v1/archive",
        "params": json.dumps({"latitude": 40.4, "longitude": -3.7}),
        "response": json.dumps({
            "airport_code": "LEMD",
            "hourly": {
                "time": ["2026-12-15T10:00:00+00:00"],
                "temperature_2m": [11.5],
                "relative_humidity_2m": [70.0],
                "dew_point_2m": [6.4],
            },
        }),
        "flight_date": "2026-12-13",
        "fetched_at": datetime(2026, 12, 15, 2, 28, tzinfo=UTC),
    }]

    docs = module._weather_docs_from_rows(rows, date(2026, 12, 15))

    assert len(docs) == 1  # flight_date (12-13) no filtra; manda fetched_at
    assert docs[0]["airport_code"] == "LEMD"
    assert docs[0]["temperature_2m"] == 11.5
    assert docs[0]["timestamp"] == "2026-12-15T10:00:00+00:00"


def test_raw_flight_dates_uses_max_not_truncated_query(monkeypatch):
    """La fecha a procesar en free sale de MAX(ingestion_date), no de un scan LIMIT 100k."""
    module = _load_bronze_to_silver_module()
    queries: list[int] = []

    class FakeRaw:
        def max(self, group, column, filters):
            assert group == "raw" and column == "ingestion_date"
            return "2026-12-17"

        def query(self, group, filters, projection, limit):
            queries.append(limit)
            return []

    monkeypatch.setattr(module, "_backend", lambda group: FakeRaw())

    dates = module._raw_flight_dates()

    assert dates == [date(2026, 12, 17)]
    assert queries == []  # MAX, sin scan con LIMIT


def test_process_metar_rows_does_not_checkpoint_hours_without_docs(monkeypatch):
    """Horas con filas pero 0 docs no se checkpointean (reintento en el siguiente run)."""
    from datetime import UTC, datetime

    module = _load_bronze_to_silver_module()
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(module, "_get_checkpoint_values", lambda collection: set())
    monkeypatch.setattr(
        module, "_add_checkpoint_value",
        lambda collection, value: calls.append((collection, value)),
    )
    monkeypatch.setattr(module, "_write_silver_entity", lambda name, docs: len(docs))

    fetched = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    empty = [{"fetched_at": fetched, "response": "[{\"icaoId\": null}]"}]
    assert module._process_metar_rows(empty, False, None) == 0
    assert calls == []  # docs=0 → sin checkpoint

    valid = [{"fetched_at": fetched, "response": METAR_CSV}]
    assert module._process_metar_rows(valid, False, None) == 0
    assert calls == [(module.CHECKPOINT_COLLECTION_METAR, "2026-12-14T09:00")]


# ---------------------------------------------------------------------------
# Humedad relativa (Magnus-Tetens) — compute_relative_humidity
# ---------------------------------------------------------------------------


def test_compute_relative_humidity_normal_values():
    module = _load_bronze_to_silver_module()
    relh = module.compute_relative_humidity(20.0, 15.0)
    assert relh is not None
    assert isinstance(relh, float)
    assert abs(relh - 72.9) < 0.1  # 72.938... → 72.9


def test_compute_relative_humidity_temp_equals_dewp():
    module = _load_bronze_to_silver_module()
    assert module.compute_relative_humidity(10.0, 10.0) == 100.0


def test_compute_relative_humidity_none_temp_returns_none():
    module = _load_bronze_to_silver_module()
    assert module.compute_relative_humidity(None, 15.0) is None


def test_compute_relative_humidity_none_dewp_returns_none():
    module = _load_bronze_to_silver_module()
    assert module.compute_relative_humidity(20.0, None) is None


def test_compute_relative_humidity_both_none_returns_none():
    module = _load_bronze_to_silver_module()
    assert module.compute_relative_humidity(None, None) is None


def test_compute_relative_humidity_clamped_to_100():
    """dewp > temp should clamp to 100.0."""
    module = _load_bronze_to_silver_module()
    assert module.compute_relative_humidity(10.0, 15.0) == 100.0


# ---------------------------------------------------------------------------
# Nager.Date — CSV con global/counties/types
# ---------------------------------------------------------------------------

NAGER_CSV = (
    "date,localName,name,countryCode,global,counties,types\n"
    "2026-01-01,Año Nuevo,New Year's Day,ES,true,,Public\n"
    "2026-03-19,San José,San Jose,ES,false,VC|AN,Public|Local\n"
)


def test_build_nager_docs_maps_csv_row_and_splits_pipes():
    module = _load_bronze_to_silver_module()
    rows = [_bronze_row("holidays_nager_date", "https://date.nager.at/api/v4/Holidays/ES/2026",
                        {"country": "ES", "year": 2026}, NAGER_CSV)]

    docs = module._build_nager_docs(rows)

    assert len(docs) == 2
    assert docs[0] == {
        "date": "2026-01-01",
        "name": "New Year's Day",
        "local_name": "Año Nuevo",
        "country_code": "ES",
        "is_global": True,
        "counties": [],
        "types": ["Public"],
        "source": "nager_date",
        "subdivision": "",
    }
    assert docs[1] == {
        "date": "2026-03-19",
        "name": "San Jose",
        "local_name": "San José",
        "country_code": "ES",
        "is_global": False,
        "counties": ["VC", "AN"],
        "types": ["Public", "Local"],
        "source": "nager_date",
        "subdivision": "",
    }


# ---------------------------------------------------------------------------
# python-holidays — JSON snapshot {subdiv: {fecha: nombre}}
# ---------------------------------------------------------------------------

PYTHON_PAYLOAD = {
    "raw": {
        "AN": {"2026-01-01": "Año Nuevo", "2026-02-28": "Día de Andalucía"},
        "ES": {"2026-01-01": "Año Nuevo"},
    },
    "count": 3,
    "subdivisions": "all",
}


def test_build_python_holidays_docs_emits_one_doc_per_subdivision_date():
    module = _load_bronze_to_silver_module()
    rows = [_bronze_row(
        "holidays_python", "python_holidays://ES/2026",
        {"country": "ES", "year": 2026, "subdivisions": "all"},
        json.dumps(PYTHON_PAYLOAD),
    )]

    docs = module._build_python_holidays_docs(rows)

    assert len(docs) == 3
    assert docs[0] == {
        "date": "2026-01-01",
        "name": "Año Nuevo",
        "local_name": "",
        "country_code": "ES",
        "is_global": False,
        "counties": [],
        "types": [],
        "source": "python_holidays",
        "subdivision": "AN",
    }
    assert docs[1]["date"] == "2026-02-28"
    assert docs[1]["name"] == "Día de Andalucía"
    assert docs[1]["subdivision"] == "AN"
    assert docs[2] == {
        "date": "2026-01-01",
        "name": "Año Nuevo",
        "local_name": "",
        "country_code": "ES",
        "is_global": False,
        "counties": [],
        "types": [],
        "source": "python_holidays",
        "subdivision": "ES",
    }


def test_build_python_holidays_docs_invalid_json_yields_no_docs():
    module = _load_bronze_to_silver_module()

    assert module._build_python_holidays_docs([{"response": "{not json"}]) == []


# ---------------------------------------------------------------------------
# EUROCONTROL PRU — CSV extranjero con BOM, spread de columnas + source_file/year
# ---------------------------------------------------------------------------

EUROCONTROL_CSV = (
    "\ufeffYear,Month,APT_ICAO,APT_NAME,Flights\r\n"
    "2026,1,LEMD,Madrid Barajas,1200\r\n"
    "2026,1,LEBL,Barcelona El Prat,900\r\n"
)


def test_build_eurocontrol_docs_spreads_csv_columns_and_adds_metadata():
    module = _load_bronze_to_silver_module()
    rows = [_bronze_row(
        "eurocontrol_pru", "https://ansperformance.eu/economics/...",
        {"filename": "airport_traffic", "year": 2026},
        EUROCONTROL_CSV,
    )]

    docs = module._build_eurocontrol_docs(rows)

    assert len(docs) == 2
    # El BOM se elimina: la primera clave es "Year", no "\ufeffYear".
    assert docs[0] == {
        "Year": "2026",
        "Month": "1",
        "APT_ICAO": "LEMD",
        "APT_NAME": "Madrid Barajas",
        "Flights": "1200",
        "source_file": "airport_traffic",
        "year": 2026,
    }
    assert docs[1] == {
        "Year": "2026",
        "Month": "1",
        "APT_ICAO": "LEBL",
        "APT_NAME": "Barcelona El Prat",
        "Flights": "900",
        "source_file": "airport_traffic",
        "year": 2026,
    }


def test_build_eurocontrol_docs_missing_params_yields_no_docs():
    module = _load_bronze_to_silver_module()

    rows = [_bronze_row("eurocontrol_pru", "u", {}, EUROCONTROL_CSV)]
    assert module._build_eurocontrol_docs(rows) == []


# ---------------------------------------------------------------------------
# NOTAM (ENAIRE) — JSON snapshot con layers → un doc por feature GeoJSON
# ---------------------------------------------------------------------------

NOTAM_PAYLOAD = {
    "source": "notam_enaire",
    "snapshot_at": "2026-08-04T06:00:00Z",
    "layers": [
        {
            "raw": {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"id": "P1"}, "geometry": None},
                    {"type": "Feature", "properties": {"id": "P2"}, "geometry": None},
                ],
            },
            "count": 2,
            "layer": 0,
        },
        {
            "raw": {
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "properties": {"id": "A1"}, "geometry": None}],
            },
            "count": 1,
            "layer": 1,
        },
    ],
}


def test_build_notam_docs_emits_one_doc_per_feature():
    module = _load_bronze_to_silver_module()
    rows = [_bronze_row(
        "notam_enaire", "https://servais.enaire.es/.../FeatureServer",
        {"layers": "0,1"},
        json.dumps(NOTAM_PAYLOAD),
    )]

    docs = module._build_notam_docs(rows)

    assert len(docs) == 3
    assert docs[0]["feature"] == {"type": "Feature", "properties": {"id": "P1"}, "geometry": None}
    assert docs[0]["layer"] == 0
    assert docs[0]["snapshot_at"] == "2026-08-04T06:00:00Z"
    assert docs[1]["feature"] == {"type": "Feature", "properties": {"id": "P2"}, "geometry": None}
    assert docs[1]["layer"] == 0
    assert docs[2]["feature"] == {"type": "Feature", "properties": {"id": "A1"}, "geometry": None}
    assert docs[2]["layer"] == 1


def test_build_notam_docs_skips_layer_without_features():
    module = _load_bronze_to_silver_module()
    payload = {
        "snapshot_at": "2026-08-04T06:00:00Z",
        "layers": [
            {"raw": {"features": []}, "count": 0, "layer": 0},
            {"raw": {"features": [{"type": "Feature"}]}, "count": 1, "layer": 1},
        ],
    }
    rows = [_bronze_row("notam_enaire", "u", {"layers": "0,1"}, json.dumps(payload))]

    docs = module._build_notam_docs(rows)

    assert len(docs) == 1
    assert docs[0]["layer"] == 1
