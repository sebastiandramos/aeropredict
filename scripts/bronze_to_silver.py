#!/usr/bin/env python3
"""Script 2/5: promote datos de Bronze a Silver.

Este script procesa los registros crudos almacenados en Bronze (Delta Lake) y
los convierte en documentos listos para MongoDB. Maneja siete tipos de
ingestión:

- vuelos OpenSky (`bronze/opensky`) → `flights` en MongoDB
- datos meteorológicos Open-Meteo (`bronze/weather_openmeteo`) → `weather` en MongoDB
- datos AENA Infovuelos (`bronze/aena_infovuelos`) → `aena_infovuelos` en MongoDB
- informes METAR (`bronze/metar_awc`) → `metar` en MongoDB
- festivos de España (`bronze/holidays_nager_date` + `bronze/holidays_python`)
  → `holidays` en MongoDB
- filas CSV de EUROCONTROL PRU (`bronze/eurocontrol_pru`) → `eurocontrol_pru`
  en MongoDB
- NOTAM de ENAIRE (`bronze/notam_enaire`) → `notam` en MongoDB

AENA y METAR se promocionan por hora UTC con checkpoints independientes de
OpenSky: cada hora pendiente se procesa y solo se marca como completada si toda
su escritura termina correctamente. Festivos (por ``source_año``), EUROCONTROL
(por ``filename_año``) y NOTAM (por ``snapshot_at``) usan el mismo patrón de
checkpoint clave-valor con marcado solo tras escritura correcta.

Uso:
    python scripts/bronze_to_silver.py [--date YYYY-MM-DD] [--delta-root PATH]
                                         [--aena-window-days N] [--dry-run]

Flujo:
    1. lee la tabla Delta Bronze
    2. parsea los payloads crudos
    3. escribe los documentos transformados en MongoDB
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from datetime import date as date_type
from typing import Any

from aeropredict.opensky.checkpoint_mongo import (
    add_to_checkpoint_set,
    get_checkpoint_set,
)
from aeropredict.opensky.config import get_delta_root, get_storage_options
from aeropredict.opensky.extract_flights import parse_flight_list
from aeropredict.opensky.logging_config import setup_daily_logger
from aeropredict.opensky.models import Flight
from aeropredict.opensky.storage import _build_table_uri
from aeropredict.opensky.storage_silver import (
    _flight_to_doc,
    write_aena_infovuelos,
    write_eurocontrol_pru,
    write_flights_silver,
    write_holidays,
    write_metar,
    write_notam,
    write_weather,
)
from aeropredict.opensky.storage_silver import (
    close as close_silver,
)
from aeropredict.sources.aena_infovuelos import AENA_FLIGHTS_ENDPOINT, AenaInfovuelosAdapter
from aeropredict.sources.airport_codes import get_icao_for_iata
from aeropredict.validators import validate_flights, validate_weather

CHECKPOINT_COLLECTION = "bronze_to_silver"
CHECKPOINT_COLLECTION_AENA = "bronze_to_silver_aena"
CHECKPOINT_COLLECTION_METAR = "bronze_to_silver_metar"
CHECKPOINT_COLLECTION_HOLIDAYS = "bronze_to_silver_holidays"
CHECKPOINT_COLLECTION_EUROCONTROL = "bronze_to_silver_eurocontrol"
CHECKPOINT_COLLECTION_NOTAM = "bronze_to_silver_notam"
logger = logging.getLogger("bronze_to_silver")

_FLIGHT_KEYS = ("icao24", "first_seen", "callsign")
_ENTITY_KEYS = {
    "weather": ("airport_code", "timestamp"),
    "aena_infovuelos": ("_id",),
    "metar": ("icao_id", "obs_time"),
    "holidays": ("source", "subdivision", "date"),
    "eurocontrol_pru": ("source_file", "year"),
    "notam": ("snapshot_at", "layer"),
}


def _is_free_mode() -> bool:
    from aeropredict.storage_config import get_storage_mode

    return get_storage_mode() == "free"


def _backend(group: str):
    """Resolve the owning backend only when it is actually needed."""
    from aeropredict.storage_factory import get_storage_backend

    return get_storage_backend(group)


def _get_checkpoint_values(collection: str) -> set[str]:
    if not _is_free_mode():
        return get_checkpoint_set(collection)
    value = _backend("checkpoints").get_checkpoint(collection, "dates_done")
    return set(value) if isinstance(value, list) else set()


def _add_checkpoint_value(collection: str, value: str) -> None:
    if not _is_free_mode():
        add_to_checkpoint_set(collection, value)
        return
    backend = _backend("checkpoints")
    current = list(_get_checkpoint_values(collection))
    if value not in current:
        current.append(value)
    backend.set_checkpoint(collection, "dates_done", current)


def _aena_doc_id(doc: dict[str, Any]) -> str:
    """Deterministic free-mode key for an AENA flight (Mongo generates one itself)."""
    parts = (
        doc.get("snapshot_at_utc"),
        doc.get("query_airport_iata"),
        doc.get("query_flight_type"),
        doc.get("flight_number"),
        doc.get("scheduled_local"),
    )
    return "|".join("" if part is None else str(part) for part in parts)


# --- AENA dedupe (free mode) ---------------------------------------------------
# AENA snapshots repeat ~13.5k flight docs on every promotion and each doc's
# ``_id`` is snapshot-scoped, so each run inserted brand-new rows into the
# Turso ``ops`` table. Turso bills one row-write per index entry and ``ops``
# carries a unique index per entity, so snapshot churn dominated the
# rows-written quota. In free mode we skip docs whose content fingerprint is
# already stored for the same flight: the stored row represents that state.
_AENA_FLIGHT_KEY_FIELDS = (
    "query_airport_iata",
    "query_flight_type",
    "flight_number",
    "scheduled_local",
)
_AENA_FINGERPRINT_EXCLUDE = frozenset({
    "_id",
    "_rowid",
    "snapshot_at_utc",
    "fetched_at",
    "endpoint",
    "params",
    "response",
})


def _aena_flight_key(doc: dict[str, Any]) -> tuple[str, ...]:
    """Stable identity of one AENA flight across snapshots."""
    return tuple(
        "" if doc.get(field) is None else str(doc.get(field))
        for field in _AENA_FLIGHT_KEY_FIELDS
    )


def _aena_fingerprint(doc: dict[str, Any]) -> str:
    """Content fingerprint ignoring snapshot/ingestion metadata.

    ``None`` values are dropped so a freshly normalized doc (keys absent)
    matches its stored row (same columns present but NULL).
    """
    payload: dict[str, Any] = {}
    for key, value in doc.items():
        if key in _AENA_FINGERPRINT_EXCLUDE or value is None:
            continue
        payload[str(key)] = int(value) if isinstance(value, bool) else value
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _filter_unchanged_aena_docs(
    docs: list[dict[str, Any]],
    existing: dict[tuple[str, ...], set[str]],
) -> list[dict[str, Any]]:
    """Return only docs whose content is not already stored for that flight."""
    return [
        doc
        for doc in docs
        if _aena_fingerprint(doc) not in existing.get(_aena_flight_key(doc), set())
    ]


def _load_aena_fingerprints(backend: Any) -> dict[tuple[str, ...], set[str]]:
    """Index stored AENA entity docs in ``ops`` by flight key -> fingerprints.

    Raw collector payloads (``response`` present) are not entity docs and are
    skipped, as are rows without ``_id`` (not promoted AENA documents).
    """
    fingerprints: dict[tuple[str, ...], set[str]] = {}
    for row in backend.iterate("ops", {"source": "aena_infovuelos"}, 5000):
        if row.get("response") is not None or row.get("_id") is None:
            continue
        fingerprints.setdefault(_aena_flight_key(row), set()).add(_aena_fingerprint(row))
    return fingerprints


def _write_silver_entity(name: str, docs: list[dict[str, Any]]) -> int:
    """Write transformed documents to exactly one backend."""
    if _is_free_mode():
        if name == "aena_infovuelos":
            docs = [
                doc if "_id" in doc else {**doc, "_id": _aena_doc_id(doc)}
                for doc in docs
            ]
        return _backend("ops").upsert_entity("ops", docs, _ENTITY_KEYS[name])
    if name == "weather":
        return write_weather(docs)
    if name == "aena_infovuelos":
        return write_aena_infovuelos(docs)
    if name == "metar":
        return write_metar(docs)
    if name == "holidays":
        return write_holidays(docs)
    if name == "eurocontrol_pru":
        return write_eurocontrol_pru(docs)
    if name == "notam":
        return write_notam(docs)
    raise ValueError(f"Unknown Silver entity {name!r}")


def _flights_from_raw_rows(rows: list[dict[str, Any]]) -> list[Flight]:
    """Parse raw OpenSky responses held by the routed ``raw`` backend."""
    all_flights: list[Flight] = []
    for row in rows:
        response = row.get("response")
        if not response:
            continue
        try:
            all_flights.extend(parse_flight_list(json.loads(response)))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Error parseando fila raw: %s", exc)
            _record_free_rejection(
                "raw",
                "parse_error",
                {"response": row.get("response"), "error": str(exc)},
            )

    seen: set[tuple[str, int | None, str | None]] = set()
    deduped: list[Flight] = []
    for flight in all_flights:
        key = (
            flight.icao24,
            int(flight.first_seen.timestamp()) if flight.first_seen else None,
            flight.callsign,
        )
        if key not in seen:
            seen.add(key)
            deduped.append(flight)
    return deduped


_RAW_PAYLOAD_MARKERS = ("endpoint", "params", "response")


def _rejection_payload(payload: Any) -> str:
    """Stable JSON representation used as part of the rejection unique key."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


# Rejections are accumulated in memory and flushed once at the end of
# ``main``: pure builders run before any backend exists (CI parity), so
# recording a rejection must never construct a backend.
_INGEST_REJECTIONS: list[dict[str, Any]] = []


def _record_free_rejection(source: str, reason: str, payload: Any) -> None:
    """Accumulate an invalid row for the Turso-owned ``ingest_rejections`` table."""
    if not _is_free_mode():
        return
    _INGEST_REJECTIONS.append({
        "source": source,
        "reason": reason,
        "payload": _rejection_payload(payload),
    })


def _flush_ingest_rejections(backend: Any) -> int:
    """Upsert accumulated rejections and clear the buffer; returns rows written."""
    if not _INGEST_REJECTIONS:
        return 0
    pending = list(_INGEST_REJECTIONS)
    backend.upsert_entity(
        "ingest_rejections",
        pending,
        ("source", "reason", "payload"),
    )
    _INGEST_REJECTIONS.clear()
    return len(pending)


def _free_ops_rows(source: str) -> list[dict[str, Any]]:
    """Read raw collector payloads from ``ops`` instead of Delta.

    Collectors and transformed entities share the ``ops`` table and can both
    carry a ``source`` value. The raw-payload markers distinguish them.
    """
    filters: dict[str, Any] = {"source": source}
    if source == "aena_infovuelos":
        # Entity docs share this source but carry no endpoint; filtering by
        # the collector endpoint in SQL keeps the scan on raw payload rows
        # even as entity docs accumulate.
        filters["endpoint"] = AENA_FLIGHTS_ENDPOINT
    # Full scan via keyset iterate: a fixed LIMIT silently truncated any
    # source whose stored rows exceeded it.
    rows = list(_backend("ops").iterate("ops", filters, 5000))
    selected: list[dict[str, Any]] = []
    for row in rows:
        if not all(row.get(marker) is not None for marker in _RAW_PAYLOAD_MARKERS):
            continue
        item = dict(row)
        raw_fetched_at = item.get("fetched_at")
        if isinstance(raw_fetched_at, datetime):
            fetched_at = raw_fetched_at
        elif isinstance(raw_fetched_at, str):
            try:
                fetched_at = datetime.fromisoformat(raw_fetched_at.replace("Z", "+00:00"))
            except ValueError:
                _record_free_rejection(source, "invalid_fetched_at", row)
                continue
        else:
            _record_free_rejection(source, "invalid_fetched_at", row)
            continue
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=UTC)
        item["fetched_at"] = fetched_at
        selected.append(item)
    logger.info("ops %s: %d filas crudas", source, len(selected))
    return selected


def _nager_rows_to_csv(raw: list[Any]) -> str:
    """Rebuild the Nager CSV shape expected by ``_build_nager_docs``."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([
        "date", "localName", "name", "countryCode", "global", "counties", "types",
    ])
    for item in raw:
        if not isinstance(item, dict):
            continue
        counties = item.get("counties") or []
        types = item.get("types") or []
        writer.writerow([
            item.get("date", ""),
            item.get("localName", ""),
            item.get("name", ""),
            item.get("countryCode", "ES"),
            "true" if str(item.get("global", "")).lower() == "true" else "false",
            "|".join(str(value) for value in counties) if isinstance(counties, list) else counties,
            "|".join(str(value) for value in types) if isinstance(types, list) else types,
        ])
    return buffer.getvalue()


def _free_response_text(row: dict[str, Any], source: str) -> str | None:
    """Normalize a collector JSON response into the text builders expect."""
    response = row.get("response")
    if not isinstance(response, str):
        return None
    try:
        decoded = json.loads(response)
    except (TypeError, json.JSONDecodeError):
        return response
    if isinstance(decoded, str):
        return decoded
    if source == "holidays_nager_date" and isinstance(decoded, list):
        return _nager_rows_to_csv(decoded)
    return json.dumps(decoded, ensure_ascii=False, default=str)


def _free_rows_for_builders(source: str) -> list[dict[str, Any]]:
    """Read raw rows from ``ops`` and normalize ``response`` for the builders."""
    rows: list[dict[str, Any]] = []
    for row in _free_ops_rows(source):
        item = dict(row)
        item["response"] = _free_response_text(row, source)
        rows.append(item)
    return rows


def _free_flight_doc(flight: Flight) -> dict[str, Any]:
    """Build a Silver flight doc with an ISO ``flight_date`` for free mode."""
    doc = _flight_to_doc(flight)
    value = doc.get("flight_date")
    if isinstance(value, datetime):
        doc["flight_date"] = value.date().isoformat()
    elif isinstance(value, date_type):
        doc["flight_date"] = value.isoformat()
    elif isinstance(value, str) and value:
        doc["flight_date"] = value[:10]
    return doc


def _raw_flight_dates() -> list[date_type]:
    """Fecha de ingesta más reciente del backend ``raw`` (free).

    ``query`` con LIMIT 100000 truncaba al bloque más antiguo cuando ``raw``
    superara ese tamaño; el máximo se resuelve con una única consulta MAX.
    """
    max_date = _backend("raw").max("raw", "ingestion_date", {})
    if not max_date:
        return []
    return [date_type.fromisoformat(str(max_date)[:10])]


def _build_weather_docs(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Construye documentos meteorológicos para MongoDB a partir de un payload Bronze.

    El payload debe incluir claves de hora en la sección ``hourly`` y un
    ``airport_code`` válido. Cada fila horaria se transforma en un documento
    independiente con los valores meteorológicos correspondientes.
    """
    hourly = payload.get("hourly", {})
    times = hourly.get("time", [])
    if not times:
        return []

    airport_code = payload.get("airport_code")
    if not airport_code:
        return []

    docs: list[dict[str, Any]] = []
    for i, timestamp in enumerate(times):
        docs.append({
            "airport_code": airport_code,
            "timestamp": timestamp,
            "flight_date": timestamp[:10],
            "temperature_2m": _safe(hourly.get("temperature_2m", []), i),
            "dew_point_2m": _safe(hourly.get("dew_point_2m", []), i),
            "precipitation": _safe(hourly.get("precipitation", []), i),
            "wind_speed_10m": _safe(hourly.get("wind_speed_10m", []), i),
            "wind_gusts_10m": _safe(hourly.get("wind_gusts_10m", []), i),
            "visibility": _safe(hourly.get("visibility", []), i),
            "cloud_cover": _safe(hourly.get("cloud_cover", []), i),
            "relative_humidity_2m": _safe(hourly.get("relative_humidity_2m", []), i),
        })
    return docs


def _safe(arr: list[Any], idx: int) -> Any:
    """Devuelve el valor en el índice indicado o None si no existe.

    Esto permite procesar arrays horarias incompletas sin lanzar excepciones.
    """
    try:
        return arr[idx]
    except (IndexError, TypeError):
        return None


def _coerce_int(value: Any) -> int | None:
    """Coerce a entero; None si vacío o no numérico (defensivo, sin crash).

    Acepta ``"1200"`` y ``"18.0"``; ``""``, ``"M"`` o ``"N/A"`` devuelven None.
    """
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> float | None:
    """Coerce a float; None si vacío o no numérico (defensivo, sin crash)."""
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _split_pipe(value: Any) -> list[str]:
    """Divide un valor CSV separado por ``|`` en lista (vacío → [])."""
    if not value:
        return []
    return [part for part in str(value).split("|") if part]


# ===================================================================
# Doc builders de las fuentes complementarias (puros, sin DB)
# ===================================================================

# Magnus-Tetens formula constants
_MAGNUS_A = 17.625
_MAGNUS_B = 243.04


def compute_relative_humidity(temp: float | None, dewp: float | None) -> float | None:
    """Humedad relativa (%) a partir de temperatura y punto de rocío (°C).

    Usa la fórmula de Magnus-Tetens:
        RH = 100 * exp(a*dewp / (B+dewp)) / exp(a*temp / (B+temp))

    Devuelve ``None`` si *temp* o *dewp* no son numéricos.  El resultado se
    redondea a 1 decimal y se recorta al rango [0.0, 100.0].
    """
    if temp is None or dewp is None:
        return None
    numerator = math.exp((_MAGNUS_A * dewp) / (_MAGNUS_B + dewp))
    denominator = math.exp((_MAGNUS_A * temp) / (_MAGNUS_B + temp))
    relh = 100.0 * numerator / denominator
    return round(max(0.0, min(100.0, relh)), 1)


def _metar_response_records(response: str) -> list[dict[str, Any]]:
    """Interpreta un payload METAR crudo como JSON (API AWC) o CSV (legacy).

    El colector guarda ``response`` tal y como llega de aviationweather.gov:
    hoy es un array JSON con claves camelCase; se mantiene el fallback CSV
    para payloads antiguos y fixtures.
    """
    text = response.strip()
    if text.startswith("[") or text.startswith("{"):
        decoded = json.loads(text)
        if isinstance(decoded, dict):
            decoded = [decoded]
        return [item for item in decoded if isinstance(item, dict)]
    return list(csv.DictReader(io.StringIO(text)))


def _build_metar_docs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Construye documentos METAR para MongoDB a partir de filas Bronze.

    Cada fila Bronze contiene en ``response`` el payload crudo de la API AWC
    (JSON camelCase hoy, CSV en fixtures antiguos). Se omiten las filas sin
    ``icaoId``. Los campos numéricos se coercionan con ``_coerce_int``/
    ``_coerce_float`` (vacío o no numérico → None).
    """
    docs: list[dict[str, Any]] = []
    for row in rows:
        response = row.get("response")
        if not response:
            continue
        try:
            for csv_row in _metar_response_records(response):
                icao_id = str(csv_row.get("icao_id") or csv_row.get("icaoId") or "").strip()
                if not icao_id:
                    continue
                temp = _coerce_float(csv_row.get("temp"))
                dewp = _coerce_float(csv_row.get("dewp"))
                docs.append({
                    "icao_id": icao_id,
                    "raw_ob": csv_row.get("rawOb", ""),
                    "receipt_time": csv_row.get("receiptTime", ""),
                    "obs_time": _coerce_int(csv_row.get("obsTime")),
                    "temp": temp,
                    "dewp": dewp,
                    "relh": compute_relative_humidity(temp, dewp),
                    "wdir": _coerce_int(csv_row.get("wdir")),
                    "wspd": _coerce_int(csv_row.get("wspd")),
                    "wgst": _coerce_int(csv_row.get("wgst")),
                    "visib": csv_row.get("visib", ""),
                    "altim": _coerce_float(csv_row.get("altim")),
                    "flt_cat": csv_row.get("fltCat", ""),
                    "clouds_base": _coerce_int(csv_row.get("clouds_base")),
                })
        except (csv.Error, TypeError, ValueError) as exc:
            logger.warning("METAR: fila no parseable: %s", exc)
            _record_free_rejection(
                "metar_awc", "parse_error", {"response": response, "error": str(exc)}
            )
            continue
    return docs


def _build_nager_docs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Construye documentos de festivos Nager.Date a partir de filas Bronze.

    ``response`` es el CSV plano con header ``date,localName,name,countryCode,
    global,counties,types``. ``global`` se interpreta como bool
    (``"true"`` → True) y ``counties``/``types`` se dividen por ``|``.
    """
    docs: list[dict[str, Any]] = []
    for row in rows:
        response = row.get("response")
        if not response:
            continue
        try:
            reader = csv.DictReader(io.StringIO(response))
            for csv_row in reader:
                docs.append({
                    "date": csv_row.get("date", ""),
                    "name": csv_row.get("name", ""),
                    "local_name": csv_row.get("localName", ""),
                    "country_code": csv_row.get("countryCode", "ES"),
                    "is_global": csv_row.get("global", "").strip().lower() == "true",
                    "counties": _split_pipe(csv_row.get("counties")),
                    "types": _split_pipe(csv_row.get("types")),
                    "source": "nager_date",
                    "subdivision": "",
                })
        except (csv.Error, TypeError, ValueError) as exc:
            logger.warning("Nager.Date: fila no parseable: %s", exc)
            _record_free_rejection(
                "holidays_nager_date",
                "parse_error",
                {"response": response, "error": str(exc)},
            )
            continue
    return docs


def _build_python_holidays_docs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Construye documentos de festivos python-holidays a partir de filas Bronze.

    ``response`` es JSON con ``{"raw": {subdiv: {fecha: nombre}}}``. Se genera
    un documento por (subdivisión, fecha) con ``source="python_holidays"``.
    """
    docs: list[dict[str, Any]] = []
    for row in rows:
        response = row.get("response")
        if not response:
            continue
        try:
            payload = json.loads(response)
        except (TypeError, json.JSONDecodeError) as exc:
            logger.warning("python-holidays: payload no parseable: %s", exc)
            _record_free_rejection(
                "holidays_python",
                "parse_error",
                {"response": response, "error": str(exc)},
            )
            continue
        raw = payload.get("raw", {}) if isinstance(payload, dict) else {}
        if not isinstance(raw, dict):
            continue
        for subdivision, holidays_map in raw.items():
            if not isinstance(holidays_map, dict):
                continue
            for holiday_date, name in holidays_map.items():
                docs.append({
                    "date": holiday_date,
                    "name": name,
                    "local_name": "",
                    "country_code": "ES",
                    "is_global": False,
                    "counties": [],
                    "types": [],
                    "source": "python_holidays",
                    "subdivision": subdivision,
                })
    return docs


def _build_eurocontrol_docs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Construye documentos EUROCONTROL PRU a partir de filas Bronze.

    ``params`` (JSON) aporta ``filename`` y ``year``; ``response`` es el CSV
    anual plano (con header extranjero, opcionalmente con BOM UTF-8). Se
    extiende cada fila CSV con ``source_file`` y ``year`` (int).
    """
    docs: list[dict[str, Any]] = []
    for row in rows:
        response = row.get("response")
        raw_params = row.get("params")
        if not response or not raw_params:
            continue
        try:
            params = json.loads(raw_params)
        except (TypeError, json.JSONDecodeError):
            continue
        filename = params.get("filename")
        year = params.get("year")
        if not filename or year is None:
            continue
        text = response
        if text.startswith("\ufeff"):
            text = text[1:]
        try:
            reader = csv.DictReader(io.StringIO(text))
            for csv_row in reader:
                doc: dict[str, Any] = dict(csv_row)
                doc["source_file"] = filename
                doc["year"] = int(year)
                docs.append(doc)
        except (csv.Error, TypeError, ValueError) as exc:
            logger.warning("EUROCONTROL: fila no parseable: %s", exc)
            _record_free_rejection(
                "eurocontrol_pru",
                "parse_error",
                {"response": response, "error": str(exc)},
            )
            continue
    return docs


def _build_notam_docs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Construye documentos NOTAM a partir de filas Bronze.

    ``response`` es JSON con ``{"snapshot_at": ISO, "layers": [{"raw":
    <FeatureCollection GeoJSON>, "layer": int}]}``. Se genera un documento por
    feature GeoJSON con ``feature`` tal cual, ``layer`` y ``snapshot_at``.
    """
    docs: list[dict[str, Any]] = []
    for row in rows:
        response = row.get("response")
        if not response:
            continue
        try:
            payload = json.loads(response)
        except (TypeError, json.JSONDecodeError) as exc:
            logger.warning("NOTAM: payload no parseable: %s", exc)
            _record_free_rejection(
                "notam_enaire",
                "parse_error",
                {"response": response, "error": str(exc)},
            )
            continue
        if not isinstance(payload, dict):
            continue
        snapshot_at = payload.get("snapshot_at")
        if not snapshot_at:
            continue
        layers = payload.get("layers", [])
        if not isinstance(layers, list):
            continue
        for layer in layers:
            if not isinstance(layer, dict):
                continue
            raw = layer.get("raw")
            features = raw.get("features") if isinstance(raw, dict) else None
            if not isinstance(features, list):
                continue
            for feature in features:
                docs.append({
                    "feature": feature,
                    "layer": layer.get("layer"),
                    "snapshot_at": snapshot_at,
                })
    return docs


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Script 2/5: Procesa Bronze (Delta Lake) → Silver (MongoDB)",
    )
    parser.add_argument(
        "--date", type=str, default=None,
        help="Fecha concreta YYYY-MM-DD (default: todas las disponibles en Bronze)",
    )
    parser.add_argument(
        "--delta-root", type=str, default=None,
        help="Override de delta_root (útil para leer desde local: data/raw)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Solo muestra lo que procesaría")
    parser.add_argument(
        "--aena-window-days", type=int, default=7,
        help="Ventana en días para descubrir horas AENA pendientes (default: 7)",
    )
    return parser.parse_args(argv)


def _get_bronze_dates(delta_root: str) -> list[date_type]:
    """Lista las fechas disponibles en la tabla Bronze de vuelos.

    Lee las particiones de ``bronze/opensky`` y devuelve todas las fechas de
    ``ingestion_date`` encontradas. Si ocurre un error, devuelve una lista vacía.
    """
    from deltalake import DeltaTable

    try:
        table_uri = _build_table_uri(delta_root, "bronze", "opensky")
        dt = DeltaTable(table_uri, storage_options=get_storage_options())
        partitions = dt.partitions()
        # Cada partición: {ingestion_date: YYYY-MM-DD}
        seen: set[date_type] = set()
        for p in partitions:
            raw = p.get("ingestion_date")
            if raw:
                try:
                    d = date_type.fromisoformat(str(raw))
                    seen.add(d)
                except (ValueError, TypeError):
                    continue
        return sorted(seen)
    except Exception as exc:
        logger.warning("No se pudo leer bronze/opensky: %s", exc)
        return []


def _read_bronze_flights(
    delta_root: str,
    target_date: date_type | None = None,
    dry_run: bool = False,
) -> list[Flight]:
    """Lee y parsea vuelos desde Bronze.

    Args:
        delta_root: Ruta base Delta.
        target_date: Si se especifica, filtra por ingestion_date.
        dry_run: Si es True, solo cuenta.

    Returns:
        Lista de Flight objects deduplicados.
    """
    from deltalake import DeltaTable

    table_uri = _build_table_uri(delta_root, "bronze", "opensky")
    logger.info("Leyendo Bronze: %s", table_uri)

    dt = DeltaTable(table_uri, storage_options=get_storage_options())

    # Filtrar por fecha si se especifica con predicate pushdown
    if target_date:
        filters = [("ingestion_date", "=", target_date)]
        table = dt.to_pyarrow_table(filters=filters)
        logger.info("Filtrado por ingestion_date=%s → %d filas", target_date, table.num_rows)
    else:
        table = dt.to_pyarrow_table()
        logger.info("Total filas en bronze/opensky: %d", table.num_rows)

    all_flights: list[Flight] = []
    parse_errors = 0
    start = time.time()

    # Vectorized: convert entire table to dict of lists once (O(n) instead of O(n²))
    columns = table.to_pydict()
    responses = columns["response"]
    num_rows = len(responses)

    for i in range(num_rows):
        response_str = responses[i]
        if not response_str:
            continue

        try:
            data = json.loads(response_str)
            flights = parse_flight_list(data)
            all_flights.extend(flights)
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            parse_errors += 1
            if parse_errors <= 3:
                logger.warning("Error parseando fila %d: %s", i, e)

    # Dedup por (icao24, first_seen, callsign)
    seen: set[tuple[str, int | None, str | None]] = set()
    deduped: list[Flight] = []
    for f in all_flights:
        key = (f.icao24, int(f.first_seen.timestamp()) if f.first_seen else None, f.callsign)
        if key not in seen:
            seen.add(key)
            deduped.append(f)

    elapsed = time.time() - start
    logger.info(
        "Bronze: %d filas → %d vuelos (%d únicos, %d errores parseo) | %.1fs",
        table.num_rows, len(all_flights), len(deduped), parse_errors, elapsed,
    )
    return deduped


def _row_matches_date(row: dict[str, Any], target_date: date_type) -> bool:
    """Match raw weather payloads by ``fetched_at`` day.

    Un payload de Open-Meteo cubre un *rango* de fechas (ventana del archive),
    así que su ``flight_date`` es el inicio de esa ventana, no el día de
    ingesta: la ruta medallion filtra Delta por ``fetched_at`` y free debe
    usar la misma semántica.
    """
    fetched_at = row.get("fetched_at")
    if isinstance(fetched_at, datetime):
        return fetched_at.date() == target_date
    if isinstance(fetched_at, str) and fetched_at[:10] == target_date.isoformat():
        return True
    raw_date = row.get("flight_date")
    return bool(raw_date) and str(raw_date)[:10] == target_date.isoformat()


def _weather_docs_from_rows(
    rows: list[dict[str, Any]], target_date: date_type | None = None
) -> list[dict[str, Any]]:
    """Build weather docs from raw payload rows (Delta rows or ``ops`` rows)."""
    selected = rows if target_date is None else [
        row for row in rows if _row_matches_date(row, target_date)
    ]
    weather_docs: list[dict[str, Any]] = []
    for row in selected:
        response = row.get("response")
        if not response:
            continue
        try:
            payload = json.loads(response)
        except (TypeError, json.JSONDecodeError) as exc:
            logger.warning("Weather: payload no parseable: %s", exc)
            _record_free_rejection(
                "weather_openmeteo",
                "parse_error",
                {"response": response, "error": str(exc)},
            )
            continue
        if not isinstance(payload, dict):
            _record_free_rejection(
                "weather_openmeteo", "parse_error", {"response": response}
            )
            continue
        weather_docs.extend(_build_weather_docs(payload))
    logger.info("Bronze weather: %d filas → %d docs weather", len(selected), len(weather_docs))
    return weather_docs


def _read_bronze_weather(
    delta_root: str, target_date: date_type | None = None
) -> list[dict[str, Any]]:
    """Lee la tabla Bronze de weather y devuelve documentos para MongoDB.

    Cada fila de Bronze contiene un payload crudo de Open-Meteo. Esta función
    deserializa el JSON, extrae la sección ``hourly`` y construye los documentos
    que se insertarán en la colección ``weather``. En modo free las filas crudas
    se leen de ``ops`` y Delta no se consulta.
    """
    if _is_free_mode():
        return _weather_docs_from_rows(_free_ops_rows("weather_openmeteo"), target_date)

    from deltalake import DeltaTable

    table_uri = _build_table_uri(delta_root, "bronze", "weather_openmeteo")
    logger.info("Leyendo Bronze weather: %s", table_uri)

    try:
        dt = DeltaTable(table_uri, storage_options=get_storage_options())
    except Exception as exc:
        logger.warning("No se pudo leer bronze/weather_openmeteo: %s", exc)
        return []

    # Predicate pushdown: the weather table is unpartitioned and grows daily,
    # so a full read is expensive. Filter to the target day at scan time.
    filters: list[tuple[str, str, Any]] | None = None
    if target_date:
        day_start = datetime(target_date.year, target_date.month, target_date.day, tzinfo=UTC)
        day_end = day_start + timedelta(days=1)
        filters = [("fetched_at", ">=", day_start), ("fetched_at", "<", day_end)]

    table = dt.to_pyarrow_table(filters=filters)
    if target_date:
        import pyarrow as pa
        import pyarrow.compute as pc

        # weather_openmeteo has `fetched_at` (timestamp), not `ingestion_date`
        fetched_dates = pc.cast(
            pc.floor_temporal(table.column("fetched_at"), unit="day"),
            pa.date32(),
        )
        mask = pc.equal(fetched_dates, pa.scalar(target_date, type=pa.date32()))
        table = table.filter(mask)

    return _weather_docs_from_rows(table.to_pylist())


def _get_aena_bronze_hours(
    delta_root: str,
    window_days: int = 3,
    date_override: date_type | str | None = None,
) -> list[datetime]:
    """Descubre las horas UTC disponibles en Bronze AENA infovuelos.

    Lee la tabla no particionada ``bronze/aena_infovuelos`` y agrupa las filas
    por ``floor(fetched_at, unit="hour")``. Si ``date_override`` se indica,
    devuelve las horas de esa fecha concreta (backfill); en caso contrario,
    las horas dentro de la ventana ``[now - window_days, now]``. Devuelve las
    horas ordenadas de forma ascendente.
    """
    if isinstance(date_override, str):
        override = date_type.fromisoformat(date_override)
    else:
        override = date_override

    if _is_free_mode():
        hours = sorted({
            row["fetched_at"].replace(minute=0, second=0, microsecond=0)
            for row in _free_ops_rows("aena_infovuelos")
        })
        if override is not None:
            return [hour for hour in hours if hour.date() == override]
        now = datetime.now(UTC)
        window_start = now - timedelta(days=window_days)
        return [hour for hour in hours if window_start <= hour <= now]

    from deltalake import DeltaTable

    table_uri = _build_table_uri(delta_root, "bronze", "aena_infovuelos")
    logger.info("Leyendo Bronze AENA infovuelos: %s", table_uri)

    try:
        dt = DeltaTable(table_uri, storage_options=get_storage_options())
    except Exception as exc:
        logger.warning("No se pudo leer bronze/aena_infovuelos: %s", exc)
        return []

    # Predicate pushdown: bronze/aena_infovuelos is unpartitioned and grows
    # hourly, so a full scan is expensive. Push the hour window into Delta at
    # scan time and keep the in-memory floor() filter below as a safety net.
    if override is not None:
        day_start = datetime(override.year, override.month, override.day, tzinfo=UTC)
        day_end = day_start + timedelta(days=1)
        filters: list[tuple[str, str, Any]] | None = [
            ("fetched_at", ">=", day_start),
            ("fetched_at", "<", day_end),
        ]
    else:
        now = datetime.now(UTC)
        window_start = now - timedelta(days=window_days)
        filters = [("fetched_at", ">=", window_start), ("fetched_at", "<=", now)]

    table = dt.to_pyarrow_table(filters=filters)
    if table.num_rows == 0:
        return []

    import pyarrow.compute as pc

    hours = pc.unique(
        pc.floor_temporal(table.column("fetched_at"), unit="hour"),
    )
    hour_list = sorted(hours.to_pylist())

    if override is not None:
        return [h for h in hour_list if h.date() == override]

    now = datetime.now(UTC)
    window_start = now - timedelta(days=window_days)
    return [h for h in hour_list if window_start <= h <= now]


def _aena_docs_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize AENA rows already filtered to one hour."""
    aena_docs: list[dict[str, Any]] = []
    parse_errors = 0

    for row in rows:
        raw_params = row.get("params")
        raw_response = row.get("response")
        snapshot_at = row.get("fetched_at")
        if not raw_params or not raw_response:
            continue
        try:
            params = json.loads(raw_params)
            flights_list = json.loads(raw_response)
        except (TypeError, json.JSONDecodeError) as exc:
            parse_errors += 1
            logger.warning("AENA: payload no parseable: %s", exc)
            _record_free_rejection(
                "aena_infovuelos",
                "parse_error",
                {
                    "params": raw_params,
                    "response": raw_response,
                    "error": str(exc),
                },
            )
            continue
        if not isinstance(params, dict):
            parse_errors += 1
            continue
        if not isinstance(flights_list, list):
            parse_errors += 1
            continue

        airport_iata = params.get("airport", "")
        flight_type_code = params.get("flightType", "")

        for raw_flight in flights_list:
            try:
                doc = AenaInfovuelosAdapter.normalize_flight(
                    raw_flight, airport_iata, flight_type_code, snapshot_at,
                )
            except (KeyError, TypeError, ValueError) as exc:
                parse_errors += 1
                _record_free_rejection(
                    "aena_infovuelos", "parse_error", {"flight": raw_flight, "error": str(exc)}
                )
                continue
            doc["icao24_airport"] = get_icao_for_iata(
                doc.get("aena_airport_iata", ""),
            )
            aena_docs.append(doc)

    if parse_errors:
        logger.warning("AENA infovuelos: %d errores de parseo", parse_errors)
    logger.info(
        "Bronze AENA: %d filas → %d docs infovuelos",
        len(rows), len(aena_docs),
    )
    return aena_docs


def _read_bronze_aena_infovuelos(
    delta_root: str,
    hour: datetime,
) -> list[dict[str, Any]]:
    """Lee la tabla Bronze de AENA Infovuelos y devuelve documentos normalizados.

    Cada fila de Bronze contiene ``params`` (JSON con airport y flightType)
    y ``response`` (JSON con la lista de vuelos crudos de AENA). Esta función
    deserializa ambos campos, normaliza cada vuelo con ``AenaInfovuelosAdapter``
    y enriquece con el código ICAO del aeropuerto. Solo se procesan las filas
    cuya ``fetched_at`` cae en la hora UTC indicada.
    """
    if _is_free_mode():
        hour_rows = [
            row for row in _free_ops_rows("aena_infovuelos")
            if hour <= row["fetched_at"] < hour + timedelta(hours=1)
        ]
        return _aena_docs_from_rows(hour_rows)

    from deltalake import DeltaTable

    table_uri = _build_table_uri(delta_root, "bronze", "aena_infovuelos")
    logger.info("Leyendo Bronze AENA infovuelos: %s", table_uri)

    try:
        dt = DeltaTable(table_uri, storage_options=get_storage_options())
    except Exception as exc:
        logger.warning("No se pudo leer bronze/aena_infovuelos: %s", exc)
        return []

    # Predicate pushdown: only read the requested hour instead of the full
    # unpartitioned table. The in-memory floor() filter stays as a safety net.
    filters: list[tuple[str, str, Any]] | None = [
        ("fetched_at", ">=", hour),
        ("fetched_at", "<", hour + timedelta(hours=1)),
    ]
    table = dt.to_pyarrow_table(filters=filters)
    import pyarrow as pa
    import pyarrow.compute as pc

    hour_scalar = pa.scalar(hour, type=table.schema.field("fetched_at").type)
    mask = pc.equal(
        pc.floor_temporal(table.column("fetched_at"), unit="hour"),
        hour_scalar,
    )
    table = table.filter(mask)
    return _aena_docs_from_rows(table.to_pylist())


def _read_bronze_table(delta_root: str, table_name: str) -> list[dict[str, Any]]:
    """Lee una tabla Bronze (Delta Lake) y devuelve sus filas como dicts.

    Usa las mismas opciones de storage que el resto de lecturas del script;
    si la tabla no existe devuelve una lista vacía (los collectores pueden no
    haber corrido aún). En modo free se leen las filas crudas desde ``ops``.
    """
    if _is_free_mode():
        return _free_rows_for_builders(table_name)

    from deltalake import DeltaTable

    table_uri = _build_table_uri(delta_root, "bronze", table_name)
    logger.info("Leyendo Bronze %s: %s", table_name, table_uri)

    try:
        dt = DeltaTable(table_uri, storage_options=get_storage_options())
    except Exception as exc:
        logger.warning("No se pudo leer bronze/%s: %s", table_name, exc)
        return []

    table = dt.to_pyarrow_table()
    rows = table.to_pylist()
    logger.info("Bronze %s: %d filas", table_name, len(rows))
    return rows


def _read_bronze_metar(delta_root: str) -> list[dict[str, Any]]:
    """Lee la tabla Bronze de METAR (``bronze/metar_awc``, append)."""
    return _read_bronze_table(delta_root, "metar_awc")


def _read_bronze_holidays_nager(delta_root: str) -> list[dict[str, Any]]:
    """Lee la tabla Bronze de Nager.Date (``bronze/holidays_nager_date``, append)."""
    return _read_bronze_table(delta_root, "holidays_nager_date")


def _read_bronze_holidays_python(delta_root: str) -> list[dict[str, Any]]:
    """Lee la tabla Bronze de python-holidays (``bronze/holidays_python``, snapshot)."""
    return _read_bronze_table(delta_root, "holidays_python")


def _read_bronze_eurocontrol(delta_root: str) -> list[dict[str, Any]]:
    """Lee la tabla Bronze de EUROCONTROL PRU (``bronze/eurocontrol_pru``)."""
    return _read_bronze_table(delta_root, "eurocontrol_pru")


def _read_bronze_notam(delta_root: str) -> list[dict[str, Any]]:
    """Lee la tabla Bronze de NOTAM (``bronze/notam_enaire``, snapshot)."""
    return _read_bronze_table(delta_root, "notam_enaire")


def _process_aena_hours(
    delta_root: str,
    pending_hours: list[datetime],
    dry_run: bool,
) -> int:
    """Procesa las horas AENA pendientes (de más antigua a más reciente).

    Cada hora se lee de Bronze y se escribe a Silver (MongoDB) de forma
    atómica: el checkpoint por hora solo se marca tras una escritura
    correcta. Si una hora falla, no se checkpointea y se reintenta en la
    siguiente ejecución. Devuelve el número de horas fallidas.
    """
    failures = 0
    # Free mode: load stored AENA fingerprints once so unchanged docs are not
    # re-inserted on every snapshot (Turso rows-written quota). Medallion keeps
    # the Mongo write path untouched.
    fingerprints: dict[tuple[str, ...], set[str]] | None = None
    if _is_free_mode() and not dry_run and pending_hours:
        fingerprints = _load_aena_fingerprints(_backend("ops"))
    for hour in pending_hours:
        hour_key = hour.strftime("%Y-%m-%dT%H:00")
        try:
            docs = _read_bronze_aena_infovuelos(delta_root, hour)
            if dry_run:
                logger.info("hour=%s rows=%d (dry-run)", hour_key, len(docs))
                continue
            if fingerprints is not None:
                pending = _filter_unchanged_aena_docs(docs, fingerprints)
                if len(pending) < len(docs):
                    logger.info(
                        "hour=%s rows=%d skipped_unchanged=%d (aena dedupe)",
                        hour_key,
                        len(docs),
                        len(docs) - len(pending),
                    )
                docs = pending
                if docs:
                    _write_silver_entity("aena_infovuelos", docs)
                    for doc in docs:
                        fingerprints.setdefault(_aena_flight_key(doc), set()).add(
                            _aena_fingerprint(doc)
                        )
            else:
                _write_silver_entity("aena_infovuelos", docs)
            _add_checkpoint_value(CHECKPOINT_COLLECTION_AENA, hour_key)
        except Exception as exc:
            failures += 1
            logger.error("Error procesando hora AENA %s: %s", hour_key, exc)
    return failures


def _process_metar_rows(
    rows: list[dict[str, Any]],
    dry_run: bool,
    date_prefix: str | None = None,
) -> int:
    """Procesa las horas METAR pendientes (agrupadas por fetched_at hora UTC).

    Cada hora se lee y escribe de forma atómica: el checkpoint por hora solo se
    marca tras una escritura correcta. Si una hora falla, no se checkpointea y
    se reintenta en la siguiente ejecución. Devuelve el número de horas
    fallidas. Con ``date_prefix`` (YYYY-MM-DD) solo se procesan horas de esa
    fecha (backfill con ``--date``).
    """
    by_hour: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        fetched_at = row.get("fetched_at")
        if not isinstance(fetched_at, datetime):
            continue
        hour_key = fetched_at.strftime("%Y-%m-%dT%H:00")
        if date_prefix and not hour_key.startswith(date_prefix):
            continue
        by_hour.setdefault(hour_key, []).append(row)

    checkpointed = _get_checkpoint_values(CHECKPOINT_COLLECTION_METAR)
    failures = 0
    for hour_key in sorted(by_hour):
        if hour_key in checkpointed:
            continue
        hour_rows = by_hour[hour_key]
        try:
            docs = _build_metar_docs(hour_rows)
            if dry_run:
                logger.info(
                    "METAR: hour=%s rows=%d docs=%d (dry-run)",
                    hour_key, len(hour_rows), len(docs),
                )
                continue
            if not docs:
                logger.warning(
                    "METAR: hour=%s rows=%d docs=0; no se checkpointea para permitir reintento",
                    hour_key, len(hour_rows),
                )
                continue
            _write_silver_entity("metar", docs)
            _add_checkpoint_value(CHECKPOINT_COLLECTION_METAR, hour_key)
        except Exception as exc:
            failures += 1
            logger.error("Error procesando hora METAR %s: %s", hour_key, exc)
    return failures


def _process_holidays_rows(
    rows: list[dict[str, Any]],
    source: str,
    builder: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    dry_run: bool,
) -> int:
    """Procesa festivos pendientes agrupados por clave ``{source}_{year}``.

    El año se extrae de ``json.loads(row["params"])["year"]``. Devuelve el
    número de grupos fallidos; el checkpoint solo se marca tras escritura
    correcta.
    """
    by_year: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        raw_params = row.get("params")
        if not raw_params:
            continue
        try:
            year = json.loads(raw_params).get("year")
        except (TypeError, json.JSONDecodeError, AttributeError):
            continue
        if year is None:
            continue
        by_year.setdefault(f"{source}_{year}", []).append(row)

    checkpointed = _get_checkpoint_values(CHECKPOINT_COLLECTION_HOLIDAYS)
    failures = 0
    for key in sorted(by_year):
        if key in checkpointed:
            continue
        group_rows = by_year[key]
        try:
            docs = builder(group_rows)
            if dry_run:
                logger.info(
                    "Festivos: key=%s rows=%d docs=%d (dry-run)",
                    key, len(group_rows), len(docs),
                )
                continue
            _write_silver_entity("holidays", docs)
            _add_checkpoint_value(CHECKPOINT_COLLECTION_HOLIDAYS, key)
        except Exception as exc:
            failures += 1
            logger.error("Error procesando festivos %s: %s", key, exc)
    return failures


def _process_eurocontrol_rows(
    rows: list[dict[str, Any]],
    dry_run: bool,
) -> int:
    """Procesa filas EUROCONTROL pendientes agrupadas por ``{filename}_{year}``.

    Devuelve el número de grupos fallidos; el checkpoint solo se marca tras
    escritura correcta.
    """
    by_key: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        raw_params = row.get("params")
        if not raw_params:
            continue
        try:
            params = json.loads(raw_params)
        except (TypeError, json.JSONDecodeError, AttributeError):
            continue
        filename = params.get("filename")
        year = params.get("year")
        if not filename or year is None:
            continue
        by_key.setdefault(f"{filename}_{year}", []).append(row)

    checkpointed = _get_checkpoint_values(CHECKPOINT_COLLECTION_EUROCONTROL)
    failures = 0
    for key in sorted(by_key):
        if key in checkpointed:
            continue
        group_rows = by_key[key]
        try:
            docs = _build_eurocontrol_docs(group_rows)
            if dry_run:
                logger.info(
                    "EUROCONTROL: key=%s rows=%d docs=%d (dry-run)",
                    key, len(group_rows), len(docs),
                )
                continue
            _write_silver_entity("eurocontrol_pru", docs)
            _add_checkpoint_value(CHECKPOINT_COLLECTION_EUROCONTROL, key)
        except Exception as exc:
            failures += 1
            logger.error("Error procesando EUROCONTROL %s: %s", key, exc)
    return failures


def _process_notam_rows(
    rows: list[dict[str, Any]],
    dry_run: bool,
) -> int:
    """Procesa snapshots NOTAM pendientes (clave = ``snapshot_at``).

    Devuelve el número de snapshots fallidos; el checkpoint solo se marca tras
    escritura correcta.
    """
    by_snapshot: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        raw_response = row.get("response")
        if not raw_response:
            continue
        try:
            snapshot_at = json.loads(raw_response).get("snapshot_at")
        except (TypeError, json.JSONDecodeError, AttributeError):
            continue
        if not snapshot_at:
            continue
        by_snapshot.setdefault(str(snapshot_at), []).append(row)

    checkpointed = _get_checkpoint_values(CHECKPOINT_COLLECTION_NOTAM)
    failures = 0
    for key in sorted(by_snapshot):
        if key in checkpointed:
            continue
        snapshot_rows = by_snapshot[key]
        try:
            docs = _build_notam_docs(snapshot_rows)
            if dry_run:
                logger.info(
                    "NOTAM: snapshot_at=%s rows=%d docs=%d (dry-run)",
                    key, len(snapshot_rows), len(docs),
                )
                continue
            _write_silver_entity("notam", docs)
            _add_checkpoint_value(CHECKPOINT_COLLECTION_NOTAM, key)
        except Exception as exc:
            failures += 1
            logger.error("Error procesando NOTAM %s: %s", key, exc)
    return failures


def main(argv: list[str] | None = None) -> int:
    setup_daily_logger()
    args = _parse_args(argv)
    delta_root = args.delta_root or get_delta_root()

    logger.info("=" * 60)
    logger.info("Script 2/5: Bronze → Silver")
    logger.info("Delta root: %s", delta_root)
    logger.info("=" * 60)

    free = _is_free_mode()
    raw_backend = _backend("raw") if free else None
    ops_backend = _backend("ops") if free else None

    exit_code = 0

    # Determinar fechas a procesar (OpenSky)
    target_date: date_type | None = None
    if args.date:
        target_date = date_type.fromisoformat(args.date)
        logger.info("Fecha específica: %s", target_date)
    else:
        dates = _raw_flight_dates() if free else _get_bronze_dates(delta_root)
        if not dates:
            logger.warning("No hay datos en Bronze para procesar")
        else:
            logger.info("Fechas disponibles en Bronze: %s", dates)
            # Si no se especifica fecha, procesar la más reciente
            target_date = dates[-1]
            logger.info("Procesando la más reciente: %s", target_date)

    # Ruta OpenSky + weather (sin cambios de comportamiento)
    if target_date is not None:
        # Checkpoint: saltar si la fecha ya fue procesada a Silver
        processed_dates = _get_checkpoint_values(CHECKPOINT_COLLECTION)
        if str(target_date) in processed_dates:
            logger.info("%s ya procesado a Silver (checkpoint), saltando", target_date)
        else:
            # Leer y parsear vuelos desde el backend propietario de ``raw``.
            if free and raw_backend is not None:
                raw_rows = raw_backend.query(
                    "raw", {"ingestion_date": str(target_date)}, ("response",), 100000
                )
                flights = _flights_from_raw_rows(raw_rows)
            else:
                flights = _read_bronze_flights(delta_root, target_date, dry_run=args.dry_run)

            # Leer y parsear weather
            weather_docs = _read_bronze_weather(delta_root, target_date)

            # Validación no bloqueante contra schemas (aeropredict.validators):
            # rechaza documentos que violan el contrato Silver y, en weather,
            # propaga la normalización de pydantic (uppercase, UTC).
            if flights:
                flight_docs = [
                    _free_flight_doc(f) if free else _flight_to_doc(f) for f in flights
                ]
                _valid_flights, invalid_flights = validate_flights(flight_docs)
                if invalid_flights:
                    logger.warning(
                        "Validación flights: %d documentos rechazados por schema (%.1f%%)",
                        len(invalid_flights),
                        100.0 * len(invalid_flights) / len(flight_docs),
                    )
                    rejected = {id(iv["row"]) for iv in invalid_flights}
                    for invalid in invalid_flights:
                        _record_free_rejection("flights", "invalid_flight", invalid["row"])
                    kept = [
                        (f, d)
                        for f, d in zip(flights, flight_docs, strict=True)
                        if id(d) not in rejected
                    ]
                    flights = [f for f, _ in kept]
                    flight_docs = [d for _, d in kept]
            if weather_docs:
                valid_weather, invalid_weather = validate_weather(weather_docs)
                if invalid_weather:
                    logger.warning(
                        "Validación weather: %d documentos rechazados por schema (%.1f%%)",
                        len(invalid_weather),
                        100.0 * len(invalid_weather) / len(weather_docs),
                    )
                    for invalid in invalid_weather:
                        _record_free_rejection("weather", "invalid_weather", invalid["row"])
                weather_docs = [m.model_dump() for m in valid_weather]

            if args.dry_run:
                logger.info(
                    "DRY RUN: %d vuelos y %d weather docs listos para Silver (MongoDB)",
                    len(flights),
                    len(weather_docs),
                )
            else:
                # Escribir a Silver (MongoDB)
                try:
                    if flights:
                        if free and ops_backend is not None:
                            n_flights = ops_backend.upsert_entity(
                                "ops", flight_docs, _FLIGHT_KEYS
                            )
                        else:
                            n_flights = write_flights_silver(flights)
                        logger.info("Silver (MongoDB): %d vuelos insertados", n_flights)
                    if weather_docs:
                        if free and ops_backend is not None:
                            n_weather = ops_backend.upsert_entity(
                                "ops", weather_docs, _ENTITY_KEYS["weather"]
                            )
                        else:
                            n_weather = write_weather(weather_docs)
                        logger.info("Silver (MongoDB): %d weather docs insertados", n_weather)
                    _add_checkpoint_value(CHECKPOINT_COLLECTION, str(target_date))

                    logger.info("=" * 60)
                    logger.info(
                        "BRONZE→SILVER COMPLETADO: %d vuelos y %d weather docs",
                        len(flights), len(weather_docs),
                    )
                    logger.info("=" * 60)
                except Exception as e:
                    logger.error("Error escribiendo a Silver: %s", e)
                    exit_code = 1

    # Ruta AENA: independiente del checkpoint OpenSky, por horas UTC
    pending_hours = _get_aena_bronze_hours(
        delta_root,
        window_days=args.aena_window_days,
        date_override=args.date,
    )
    checkpointed_hours = _get_checkpoint_values(CHECKPOINT_COLLECTION_AENA)
    pending = [
        h for h in pending_hours
        if h.strftime("%Y-%m-%dT%H:00") not in checkpointed_hours
    ]
    if not pending:
        logger.info("AENA: 0 pending")
    else:
        logger.info("AENA: %d pending hours", len(pending))
        aena_failures = _process_aena_hours(delta_root, pending, args.dry_run)
        if aena_failures and not args.dry_run:
            exit_code = 1

    # Ruta METAR: por hora UTC, checkpoint independiente (patrón AENA)
    metar_rows = _read_bronze_metar(delta_root)
    metar_failures = _process_metar_rows(
        metar_rows, args.dry_run,
        date_prefix=str(target_date) if target_date else None,
    )
    if metar_failures and not args.dry_run:
        exit_code = 1

    # Ruta festivos: Nager.Date + python-holidays (clave {source}_{year})
    nager_rows = _read_bronze_holidays_nager(delta_root)
    nager_failures = _process_holidays_rows(
        nager_rows, "nager_date", _build_nager_docs, args.dry_run,
    )
    if nager_failures and not args.dry_run:
        exit_code = 1
    python_rows = _read_bronze_holidays_python(delta_root)
    python_failures = _process_holidays_rows(
        python_rows, "python_holidays", _build_python_holidays_docs, args.dry_run,
    )
    if python_failures and not args.dry_run:
        exit_code = 1

    # Ruta EUROCONTROL PRU: clave {filename}_{year}
    eurocontrol_rows = _read_bronze_eurocontrol(delta_root)
    eurocontrol_failures = _process_eurocontrol_rows(eurocontrol_rows, args.dry_run)
    if eurocontrol_failures and not args.dry_run:
        exit_code = 1

    # Ruta NOTAM: clave snapshot_at (del payload de la respuesta)
    notam_rows = _read_bronze_notam(delta_root)
    notam_failures = _process_notam_rows(notam_rows, args.dry_run)
    if notam_failures and not args.dry_run:
        exit_code = 1

    if free and ops_backend is not None:
        _flush_ingest_rejections(ops_backend)

    close_silver()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
