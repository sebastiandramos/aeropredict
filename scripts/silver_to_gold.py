#!/usr/bin/env python3
"""Script 3/5: Silver (MongoDB) → Gold (PostgreSQL).

Este script sincroniza los vuelos que ya se ingireron en Silver hacia Gold.
Actualmente se encarga de:

- flights: convierte documentos MongoDB a objetos Flight y los escribe en Gold

Uso:
    python scripts/silver_to_gold.py [--date YYYY-MM-DD] [--dry-run]

Sin --date: detecta automáticamente las fechas presentes en Silver que aún no
han sido marcadas como procesadas en Gold.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date as date_type
from datetime import datetime
from typing import Any

import pymongo

from aeropredict.opensky.checkpoint_mongo import (
    add_to_checkpoint_set,
    get_checkpoint_set,
)
from aeropredict.opensky.config import get_mongo_uri
from aeropredict.opensky.logging_config import setup_daily_logger
from aeropredict.opensky.models import Flight
from aeropredict.opensky.storage_gold import (
    close as close_gold,
)
from aeropredict.opensky.storage_gold import (
    write_flights_gold,
)

CHECKPOINT_COLLECTION = "silver_to_gold_dates"

logger = logging.getLogger("silver_to_gold")

# Campos MongoDB → constructor Flight
_FIELD_MAP: dict[str, str] = {
    "icao24": "icao24",
    "callsign": "callsign",
    "first_seen": "first_seen",
    "last_seen": "last_seen",
    "est_departure_airport": "est_departure_airport",
    "est_arrival_airport": "est_arrival_airport",
    "departure_airport_horiz_distance": "est_departure_airport_horiz_distance",
    "departure_airport_vert_distance": "est_departure_airport_vert_distance",
    "arrival_airport_horiz_distance": "est_arrival_airport_horiz_distance",
    "arrival_airport_vert_distance": "est_arrival_airport_vert_distance",
    "departure_airport_candidates_count": "departure_airport_candidates_count",
    "arrival_airport_candidates_count": "arrival_airport_candidates_count",
}


def _is_free_mode() -> bool:
    from aeropredict.storage_config import get_storage_mode

    return get_storage_mode() == "free"


def _backend(group: str):
    """Resolve the owning backend only when it is actually needed."""
    from aeropredict.storage_factory import get_storage_backend

    return get_storage_backend(group)


def _free_gold_dates() -> set[date_type]:
    value = _backend("checkpoints").get_checkpoint(CHECKPOINT_COLLECTION, "dates_done")
    if not isinstance(value, list):
        return set()
    dates: set[date_type] = set()
    for item in value:
        try:
            dates.add(date_type.fromisoformat(str(item)[:10]))
        except ValueError:
            continue
    return dates


def _mark_free_gold_date(target_date: date_type) -> None:
    dates = sorted(_free_gold_dates() | {target_date})
    _backend("checkpoints").set_checkpoint(
        CHECKPOINT_COLLECTION, "dates_done", [d.isoformat() for d in dates]
    )


_COLLECTOR_MARKERS = ("source", "endpoint", "params", "response")
_FLIGHT_IDENTITY_FIELDS = ("first_seen", "callsign", "flight_date")


def _free_flight_date(value: Any) -> str | None:
    """Normalize a stored date to ``YYYY-MM-DD``; return None when unusable."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date_type):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return date_type.fromisoformat(value.strip()[:10]).isoformat()
        except ValueError:
            return None
    return None


def _free_rows_for_date(
    ops: Any, target_date: date_type, explicit_date: bool
) -> list[dict[str, Any]]:
    """Select genuine flight rows for ``target_date`` in one deterministic pass.

    Collector payloads and transformed entities share the ``ops`` table; neither
    is a flight. Rows without a usable date are discarded instead of collapsing
    into a phantom ``(None, None, None, "None")`` key. An exact query is never
    used as an entry point: stored dates can be ``YYYY-MM-DD``, datetime objects
    or ISO strings, and all of them must be visible in the same pass.
    """
    page_limit = 100000
    if hasattr(ops, "iterate"):
        rows = ops.iterate("ops", {}, page_limit)
    else:
        rows = ops.query("ops", {}, (), page_limit)

    wanted = target_date.isoformat()
    selected: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for row in rows:
        if any(row.get(marker) is not None for marker in _COLLECTOR_MARKERS):
            continue
        if not row.get("icao24") or not any(
            row.get(field) for field in _FLIGHT_IDENTITY_FIELDS
        ):
            continue
        normalized = _free_flight_date(row.get("flight_date"))
        if normalized is None and explicit_date:
            # Historical Silver docs have no flight_date; their UTC first_seen
            # still provides a usable day when a date was requested explicitly.
            normalized = _free_flight_date(row.get("first_seen"))
        if normalized != wanted:
            continue
        key = (row.get("icao24"), row.get("first_seen"), row.get("callsign"), normalized)
        if key in seen:
            continue
        seen.add(key)
        selected.append(row)
    return selected


def _write_free_aggregates(rows: list[dict[str, Any]], target_date: date_type) -> int:
    """Write only the in-memory aggregate to ``derived`` (no source-row copy)."""
    aggregates = [{"day": target_date.isoformat(), "total": len(rows)}]
    return _backend("derived").write_aggregate("derived", aggregates, ("day",))


def build_daily_aggregates(
    target_date: date_type, *, explicit_date: bool = False
) -> int:
    """Transform one day of ``ops`` rows into a single ``derived`` aggregate.

    The source rows are read transiently with the routed input backend; only the
    aggregate computed in memory is persisted. ``write_raw``/``upsert_entity``
    are never called on the source group during this transformation.
    """
    rows = _free_rows_for_date(_backend("ops"), target_date, explicit_date)
    logger.info("--- Fecha %s: %d docs en Silver (ops) ---", target_date, len(rows))
    if not rows:
        return 0
    return _write_free_aggregates(rows, target_date)


def _main_free(args: argparse.Namespace) -> int:
    ops = _backend("ops")
    if args.date:
        pending_dates = [date_type.fromisoformat(args.date)]
    else:
        source_dates: set[date_type] = set()
        for row in ops.query("ops", {}, ("flight_date",), 100000):
            value = row.get("flight_date")
            if value is None:
                continue
            if isinstance(value, datetime):
                value = value.date()
            try:
                parsed = (
                    value
                    if isinstance(value, date_type)
                    else date_type.fromisoformat(str(value)[:10])
                )
                source_dates.add(parsed)
            except ValueError:
                continue
        pending_dates = sorted(source_dates - _free_gold_dates())

    if not pending_dates:
        logger.info("No hay fechas pendientes en Silver para procesar")
        return 0

    total_flights = 0
    for target_date in pending_dates:
        if args.dry_run:
            rows = _free_rows_for_date(ops, target_date, explicit_date=bool(args.date))
            logger.info("--- Fecha %s: %d docs en Silver (ops) ---", target_date, len(rows))
            total_flights += len(rows)
            continue
        if build_daily_aggregates(target_date, explicit_date=bool(args.date)):
            total_flights += 1
            _mark_free_gold_date(target_date)

    logger.info(
        "SILVER→GOLD COMPLETADO (free): %d fechas, %d vuelos",
        len(pending_dates), total_flights,
    )
    return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Script 3/5: Procesa Silver (MongoDB) → Gold (PostgreSQL)",
    )
    parser.add_argument(
        "--date", type=str, default=None,
        help="Fecha concreta YYYY-MM-DD (default: autodetecta fechas pendientes)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Solo muestra lo que procesaría")
    return parser.parse_args(argv)


def _mongo_doc_to_flight(doc: dict[str, Any]) -> Flight | None:
    """Convierte un documento de MongoDB a objeto Flight."""
    first_seen = doc.get("first_seen")
    last_seen = doc.get("last_seen")

    if not first_seen or not last_seen:
        return None

    return Flight(
        icao24=str(doc.get("icao24", "")),
        first_seen=first_seen if isinstance(first_seen, datetime) else None,
        last_seen=last_seen if isinstance(last_seen, datetime) else None,
        est_departure_airport=doc.get("est_departure_airport"),
        est_arrival_airport=doc.get("est_arrival_airport"),
        callsign=doc.get("callsign"),
        est_departure_airport_horiz_distance=doc.get("departure_airport_horiz_distance"),
        est_departure_airport_vert_distance=doc.get("departure_airport_vert_distance"),
        est_arrival_airport_horiz_distance=doc.get("arrival_airport_horiz_distance"),
        est_arrival_airport_vert_distance=doc.get("arrival_airport_vert_distance"),
        departure_airport_candidates_count=doc.get("departure_airport_candidates_count"),
        arrival_airport_candidates_count=doc.get("arrival_airport_candidates_count"),
    )


def _get_gold_dates() -> set[date_type]:
    """Obtiene fechas ya procesadas en Gold desde MongoDB checkpoint."""
    raw = get_checkpoint_set(CHECKPOINT_COLLECTION)
    result: set[date_type] = set()
    for s in raw:
        try:
            result.add(date_type.fromisoformat(s))
        except ValueError:
            pass
    return result


def main(argv: list[str] | None = None) -> int:
    setup_daily_logger()
    args = _parse_args(argv)

    logger.info("=" * 60)
    logger.info("Script 3/5: Silver → Gold (flights)")
    logger.info("=" * 60)

    if _is_free_mode():
        logger.info("Storage: free")
        return _main_free(args)

    # Early exit: --dry-run + --date no requiere conexión a BD
    if args.dry_run and args.date:
        target_date = date_type.fromisoformat(args.date)
        logger.info("DRY RUN: procesaría fecha %s desde Silver → Gold", target_date)
        logger.info("  (sin conexión MongoDB — usa `--dry-run` sin `--date` para conteo real)")
        logger.info("=" * 60)
        logger.info("GOLD DRY RUN: 1 fecha")
        logger.info("=" * 60)
        return 0

    uri = get_mongo_uri()
    logger.debug("Conectando a MongoDB: %s", uri)

    try:
        mongo_client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=5000)
        mongo_client.admin.command("ping")
    except Exception as e:
        logger.error("No se pudo conectar a MongoDB: %s", e)
        return 1

    db = mongo_client.get_database()
    flights_col = db["flights"]

    # Determinar fechas a procesar
    if args.date:
        target_date = date_type.fromisoformat(args.date)
        pending_dates: list[date_type] = [target_date]
        logger.info("Fecha específica: %s", target_date)
    else:
        gold_dates = _get_gold_dates()
        flight_dates = {
            d.date() if isinstance(d, datetime) else d
            for d in flights_col.distinct("flight_date")
            if d is not None
        }
        pending_dates = sorted(flight_dates - gold_dates)
        logger.info(
            "Silver flights: %d fechas | Gold: %d fechas | Pendientes: %d",
            len(flight_dates), len(gold_dates), len(pending_dates),
        )

    if not pending_dates:
        logger.info("No hay fechas pendientes en Silver para procesar")
        mongo_client.close()
        return 0

    total_flights = 0
    total_dates = 0

    for target_date in pending_dates:
        # Leer vuelos de MongoDB para esta fecha
        # MongoDB almacena flight_date sin timezone (tzinfo=None)
        target_dt = datetime(target_date.year, target_date.month, target_date.day)
        cursor = flights_col.find({"flight_date": target_dt})
        docs = list(cursor)
        logger.info("--- Fecha %s: %d docs en Silver (flights) ---", target_date, len(docs))

        if args.dry_run:
            logger.info("  DRY RUN: %d vuelos listos para Gold", len(docs))
            total_flights += len(docs)
            total_dates += 1
            continue

        if not docs:
            continue

        # Convertir a Flight objects para la carga de vuelos en Gold
        flights: list[Flight] = []
        skipped = 0
        for doc in docs:
            f = _mongo_doc_to_flight(doc)
            if f is not None:
                flights.append(f)
            else:
                skipped += 1

        if skipped:
            logger.debug("  %d docs saltados (sin first_seen/last_seen)", skipped)

        # Escribir a Gold
        try:
            if flights:
                counts = write_flights_gold(flights)
                logger.info("  Gold flights: %s", counts)
        except Exception as e:
            logger.error("  Error escribiendo Gold para %s: %s", target_date, e)
            continue

        # Checkpoint en MongoDB
        add_to_checkpoint_set(CHECKPOINT_COLLECTION, target_date.isoformat())

        total_flights += len(flights)
        total_dates += 1

    mongo_client.close()
    close_gold()

    logger.info("=" * 60)
    if args.dry_run:
        logger.info("GOLD DRY RUN: %d fechas, %d vuelos", total_dates, total_flights)
    else:
        logger.info(
            "SILVER→GOLD COMPLETADO: %d fechas, %d vuelos",
            total_dates, total_flights,
        )
    logger.info("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
