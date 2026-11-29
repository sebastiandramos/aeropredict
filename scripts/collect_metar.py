"""Script: NOAA AWC METAR → Bronze (Delta Lake).

Recolecta los informes METAR de los aeropuertos configurados (NOAA Aviation
Weather Center, sin API key) y los persiste como CSV aplanado en la tabla
``bronze/metar_awc`` (append + dedup por (endpoint, params)).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import UTC, datetime
from io import StringIO
from typing import Any

from aeropredict.opensky.config import get_airport_icao_codes, get_delta_root
from aeropredict.opensky.storage import table_row_exists, write_raw_csv
from aeropredict.sources.metar import CSV_FIELDS, METAR_URL, MetarAWCAdapter, chunk_codes

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

TABLE_NAME = "metar_awc"
DEFAULT_DAYS = 2
_BRONZE_KEYS = ("source", "endpoint", "params")


def _is_free_mode() -> bool:
    from aeropredict.storage_config import get_storage_mode

    return get_storage_mode() == "free"


def _backend(group: str):
    """Resolve the owning backend only when it is actually needed."""
    from aeropredict.storage_factory import get_storage_backend

    return get_storage_backend(group)


def _write_free(params: dict[str, Any], response: Any) -> int:
    """Write one collector response to ``ops`` in the configured backend."""
    row = {
        "source": TABLE_NAME,
        "endpoint": METAR_URL,
        "params": json.dumps(params, sort_keys=True, default=str),
        "response": json.dumps(response, ensure_ascii=False, default=str),
        "fetched_at": datetime.now(UTC).isoformat(),
    }
    return _backend("ops").write_raw("ops", [row], _BRONZE_KEYS)


def _row_exists(params: dict[str, Any], delta_root: str) -> bool:
    if not _is_free_mode():
        return table_row_exists(delta_root, TABLE_NAME, METAR_URL, params)
    expected = json.dumps(params, sort_keys=True, default=str)
    rows = _backend("ops").query(
        "ops", {"source": TABLE_NAME, "endpoint": METAR_URL}, ("params",), 100000
    )
    return any(row.get("params") == expected for row in rows)


def _ingestion_key() -> str:
    """Clave de ingestión (timestamp UTC) para distinguir runs diarios.

    Se incluye en los ``params`` del dedup y de la escritura para que cada run
    (06:30 y 19:30 UTC) recolecte METAR fresco en lugar de ser un no-op por el
    dedup estático (endpoint, ids, hours).
    """
    return datetime.now(UTC).isoformat(timespec="seconds")


def _select_codes(airport: str | None) -> list[str]:
    """Códigos ICAO a consultar: todos los AEROPUERTOS o uno específico."""
    if airport:
        return [airport.upper()]
    return get_airport_icao_codes()


def _reports_to_csv(reports: list[dict[str, Any]]) -> str:
    """Convierte informes aplanados en texto CSV (header + una fila por informe)."""
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
    writer.writeheader()
    for report in reports:
        writer.writerow({
            field: (report[field] if report[field] is not None else "")
            for field in CSV_FIELDS
        })
    return buffer.getvalue()


def collect_metar(
    airport: str | None = None,
    days_back: int = DEFAULT_DAYS,
    dry_run: bool = False,
    delta_root: str = "data/raw",
    force: bool = False,
) -> dict[str, int]:
    """Recolecta METAR de la NOAA AWC y los persiste en ``bronze/metar_awc``.

    Un run = una fila Delta con params ``{"ids": ..., "hours": ...,
    "ingestion_ts": ...}`` (la ventana ``hours`` = días x 24; ``ingestion_ts``
    distingue cada run para que el dedup no suprima el segundo run diario).
    Idempotente: si la fila (endpoint, params) ya existe se salta; ``force``
    la reescribe. Respuestas vacías (HTTP 204 -> ``{}``) se registran como
    skip sin escribir. Si TODOS los lotes fallan se reporta ``errors == total``
    (exit 1); un fallo parcial conserva los lotes obtenidos y reporta el
    número de lotes fallidos.

    Args:
        airport: Código ICAO específico (None = todos los AEROPUERTOS).
        days_back: Ventana hacia atrás en días.
        dry_run: Solo mostrar lo que haría.
        delta_root: Ruta base Delta.
        force: Ignorar el dedup por (endpoint, params).

    Returns:
        Stats: total (nº de lotes), metar_written, skipped, errors.
    """
    codes = _select_codes(airport)
    if not codes:
        logger.warning("Sin códigos ICAO que consultar")
        return {"total": 0, "metar_written": 0, "skipped": 0, "errors": 0}

    hours = max(1, days_back * 24)
    params: dict[str, Any] = {
        "ids": ",".join(codes),
        "hours": hours,
        "ingestion_ts": _ingestion_key(),
    }
    total = len(chunk_codes(codes))

    if dry_run:
        logger.info(
            "Consultaría METAR de %d aeropuertos (%s, hours=%d)",
            len(codes), params["ids"], hours,
        )
        return {"total": total, "metar_written": 0, "skipped": 0, "errors": 0}

    if not force and _row_exists(params, delta_root):
        logger.info("METAR ya existe para %s (skip)", params["ids"])
        return {"total": total, "metar_written": 0, "skipped": 1, "errors": 0}

    data = MetarAWCAdapter().get_metars(codes, hours=hours)

    if data is None:
        logger.error("Todos los lotes METAR fallaron")
        return {"total": total, "metar_written": 0, "skipped": 0, "errors": total}

    errors = data.get("errors", 0)
    if data.get("count", 0) == 0:
        logger.info("Sin METAR disponibles para %s (skip)", params["ids"])
        return {"total": total, "metar_written": 0, "skipped": 1, "errors": errors}

    if _is_free_mode():
        _write_free(params, data["raw"])
    else:
        csv_text = _reports_to_csv(data["raw"])
        write_raw_csv(TABLE_NAME, METAR_URL, params, csv_text, delta_root)
    logger.info("METAR guardado en Bronze: %d informes", data["count"])

    return {"total": total, "metar_written": 1, "skipped": 0, "errors": errors}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Colección de METAR (NOAA Aviation Weather Center)",
    )
    parser.add_argument("--airport", default=None, help="Código ICAO específico")
    parser.add_argument(
        "--days", type=int, default=DEFAULT_DAYS,
        help="Ventana hacia atrás en días (-> hours = días x 24)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--force", action="store_true",
        help="Reescribir aunque (endpoint, params) ya exista en Bronze",
    )
    args = parser.parse_args(argv)

    stats = collect_metar(
        airport=args.airport,
        days_back=args.days,
        dry_run=args.dry_run,
        delta_root=get_delta_root(),
        force=args.force,
    )

    logger.info("--- Resultados ---")
    logger.info(
        "Total: %d | METAR escrito: %d | Saltados: %d | Errores: %d",
        stats["total"], stats["metar_written"], stats["skipped"], stats["errors"],
    )

    failed = stats["errors"]
    total = stats["total"]
    if failed and failed >= total:
        logger.error("Todos los lotes fallaron: collector run failed")
        return 1
    if failed:
        logger.warning("Fallo parcial: %d/%d — el run continúa", failed, total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
