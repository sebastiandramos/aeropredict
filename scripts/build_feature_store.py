"""Build the gold.feature_store table.

Joins AENA flight info (departures) with cut-time METAR weather to create a
flat feature table ready for model training.  Only departure flights are
included (model predicts departure delay).

Data sources (all PostgreSQL gold schema):
    1. gold.aena_infovuelos  — flight schedules & estimated times (snapshot table;
       latest snapshot per flight deduped).
    2. gold.metar            — METAR weather observations (obs_time, temp, dewp, relh).
    3. gold.airports         — fallback IATA→ICAO mapping when airport_codes.py
       doesn't cover the airport.

Derivations:
    hora_vuelo      — hour of scheduled_local (0-23).
    dia_semana      — ISO weekday (1=Mon..7=Sun).
    retraso_minutos — (estimated - scheduled) in minutes, rounded to 1 decimal.
    retraso_10_min  — 'RETRASO' if >= 10 else 'NO_RETRASO'.
    METAR join      — most recent obs_time <= cut_epoch (scheduled departure
                      converted to UTC).  No data leakage.

Skips if checkpoint exists (use --force to rebuild).

CLI:
    --reset     Drops and recreates the table
    --dry-run   Shows how many rows would be inserted
    --force     Ignore checkpoint and process all history
"""

from __future__ import annotations

import argparse
import logging
import math
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import psycopg2
from psycopg2.extras import execute_values

from aeropredict.opensky.checkpoint_mongo import (
    add_to_checkpoint_set,
    clear_checkpoints,
    get_checkpoint_set,
)
from aeropredict.opensky.storage_gold import (
    FEATURE_STORE_DDL,
    _get_conn,
    _reconcile_feature_store_schema,
)
from aeropredict.sources.airport_codes import get_icao_for_iata

CHECKPOINT_COLLECTION = "build_feature_store"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

MADRID_TZ = ZoneInfo("Europe/Madrid")

INFERENCE_VIEW_SQL = """
CREATE OR REPLACE VIEW gold.feature_store_inference AS
SELECT
    hora_vuelo,
    dia_semana,
    airline_iata,
    other_airport_iata,
    temperatura_metar,
    punto_rocio_metar,
    relh
FROM gold.feature_store;
"""

# ---------------------------------------------------------------------------
# Pure helpers — testable without DB
# ---------------------------------------------------------------------------


def compute_retraso(scheduled_local: str, estimated_local: str | None) -> float | None:
    """Compute departure delay in minutes (estimated - scheduled).

    Both strings are naive ISO timestamps (e.g. "2026-08-03T12:00:00").

    Returns:
        Delay in minutes rounded to 1 decimal, or None if estimated_local
        is missing/unparseable.
    """
    if not estimated_local:
        return None
    try:
        scheduled_dt = datetime.fromisoformat(scheduled_local)
        estimated_dt = datetime.fromisoformat(estimated_local)
    except (ValueError, TypeError):
        return None
    delta = (estimated_dt - scheduled_dt).total_seconds() / 60.0
    return round(delta, 1)


def compute_retraso_10_min(retraso_minutos: float | None) -> str | None:
    """Map delay minutes to binary target (spec §8).

    Returns:
        'RETRASO' if retraso_minutos >= 10, 'NO_RETRASO' otherwise,
        or None if retraso_minutos is None.
    """
    if retraso_minutos is None:
        return None
    return "RETRASO" if retraso_minutos >= 10 else "NO_RETRASO"


def select_cut_time_metar(
    metar_rows: list[dict[str, Any]],
    cut_epoch: float,
) -> dict[str, Any] | None:
    """Select the most recent METAR obs with obs_time <= cut_epoch.

    The *metar_rows* must be pre-sorted by obs_time ascending.
    This implements the data-leakage rule (spec §10): only weather
    information available *before* the scheduled departure is used.

    Args:
        metar_rows: List of dicts with at least 'obs_time' (int/float epoch).
        cut_epoch:  Scheduled departure time converted to UTC epoch seconds.

    Returns:
        The matching METAR dict, or None if no observation exists at/before cut.
    """
    best: dict[str, Any] | None = None
    for row in metar_rows:
        obs_time = row.get("obs_time")
        if obs_time is None:
            continue
        if float(obs_time) <= cut_epoch:
            best = row
        else:
            break  # ascending order — no more candidates after this
    return best


def scheduled_to_cut_epoch(scheduled_local: str) -> float:
    """Convert naive local scheduled time to UTC epoch for METAR cut.

    Uses Europe/Madrid timezone (spec §10).
    """
    local_dt = datetime.fromisoformat(scheduled_local).replace(tzinfo=MADRID_TZ)
    return local_dt.astimezone(UTC).timestamp()


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

_IATA_ICAO_FALLBACK_SQL = "SELECT icao_code FROM gold.airports WHERE iata_code = %s"

_FEATURE_KEYS = (
    "aena_airport_iata",
    "flight_number",
    "flight_type",
    "scheduled_local",
)


def _is_free_mode() -> bool:
    from aeropredict.storage_config import get_storage_mode

    return get_storage_mode() == "free"


def _backend(group: str):
    """Resolve the owning backend only when it is actually needed."""
    from aeropredict.storage_factory import get_storage_backend

    return get_storage_backend(group)


def _timestamp_to_epoch(value: Any) -> float | None:
    """Epoch segundos desde un n�mero epoch o un string ISO-8601."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return None


def _normalize_weather_row(row: dict[str, Any]) -> dict[str, Any]:
    """Expone claves estilo METAR (obs_time/temp/dewp/relh) en filas Open-Meteo.

    Los docs METAR ya las traen; las filas Open-Meteo llevan
    ``timestamp``/``temperature_2m``/``relative_humidity_2m``/``dew_point_2m``.
    Si falta ``dew_point_2m`` se deriva con Magnus (mismo fallback que la ruta
    medallion de weather).
    """
    if row.get("obs_time") is not None:
        return row
    obs = _timestamp_to_epoch(row.get("timestamp"))
    if obs is None:
        return row
    normalized = dict(row)
    normalized["obs_time"] = obs
    normalized["temp"] = row.get("temperature_2m")
    normalized["relh"] = row.get("relative_humidity_2m")
    normalized["dewp"] = row.get("dew_point_2m")
    if normalized["dewp"] is None:
        normalized["dewp"] = _magnus_dew_point(normalized["temp"], normalized["relh"])
    return normalized


def _index_weather_rows(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Agrupa filas METAR/weather por ICAO (icao_id o airport_code).

    Evita re-escanear todo el origen por cada departure: la b�squeda del METAR
    de corte pasa de O(fuentes x departures) a O(1) con buckets peque�os.
    """
    index: dict[str, list[dict[str, Any]]] = {}
    for raw_row in rows:
        row = _normalize_weather_row(raw_row)
        if row.get("obs_time") is None:
            continue
        key = row.get("icao_id") or row.get("airport_code")
        if key:
            index.setdefault(str(key), []).append(row)
    return index


def _free_weather(rows: list[dict[str, Any]], icao: str, cut_epoch: float) -> dict[str, Any] | None:
    candidates = [
        row for row in rows
        if row.get("obs_time") is not None
        and (row.get("icao_id") == icao or row.get("airport_code") == icao)
    ]
    candidates.sort(key=lambda row: float(row["obs_time"]))
    return select_cut_time_metar(candidates, cut_epoch)


def build_features_from_source(
    source_group: str = "derived",
    *,
    dry_run: bool = False,
    reset: bool = False,
    force: bool = False,
) -> int:
    """Transform routed source rows into ``feature_store`` feature rows.

    Rows from ``ops``/``raw``/``derived`` are read transiently with ``iterate``
    on their owning backend and the features are computed in memory. Only the
    result rows go to ``feature_store``; the source group is never written to
    and no source row is duplicated into the destination.
    """
    checkpoints = _backend("checkpoints")
    if checkpoints.get_checkpoint(CHECKPOINT_COLLECTION, "done") and not (force or reset):
        logger.info("Checkpoint exists: feature_store already built. Use --force to rebuild.")
        return 0

    if reset and not dry_run:
        cleared = _backend("feature_store").delete_all("feature_store")
        logger.info("Reset: cleared %d stale feature_store rows", cleared)

    source_rows = list(_backend(source_group).iterate(source_group, {}, PAGE_SIZE))
    departures = [
        row for row in source_rows
        if row.get("flight_type") == "departures" or row.get("_entity") == "departures"
    ]
    logger.info("Deduped departures: %d flights", len(departures))
    if not departures:
        return 0

    weather_by_icao = _index_weather_rows(source_rows)

    rows: list[dict[str, Any]] = []
    for flight in departures:
        scheduled_local = flight.get("scheduled_local")
        airport_iata = flight.get("aena_airport_iata")
        flight_number = flight.get("flight_number")
        flight_type = flight.get("flight_type")
        if not scheduled_local or not airport_iata or not flight_number or not flight_type:
            continue

        icao = get_icao_for_iata(airport_iata)
        if not icao:
            continue
        try:
            sched_dt = datetime.fromisoformat(scheduled_local)
        except (ValueError, TypeError):
            continue
        retraso = compute_retraso(scheduled_local, flight.get("estimated_local"))
        retraso_cat = compute_retraso_10_min(retraso)
        if not (0 <= sched_dt.hour <= 23 and 1 <= sched_dt.isoweekday() <= 7):
            continue

        weather = _free_weather(
            weather_by_icao.get(icao, []), icao, scheduled_to_cut_epoch(scheduled_local)
        )
        rows.append({
            "aena_airport_iata": airport_iata,
            "flight_number": flight_number,
            "flight_type": flight_type,
            "scheduled_local": scheduled_local,
            "hora_vuelo": int(sched_dt.hour),
            "dia_semana": int(sched_dt.isoweekday()),
            "airline_iata": flight.get("airline_iata"),
            "other_airport_iata": flight.get("other_airport_iata"),
            "temperatura_metar": weather.get("temp") if weather else None,
            "punto_rocio_metar": weather.get("dewp") if weather else None,
            "relh": weather.get("relh") if weather else None,
            "retraso_minutos": retraso,
            "retraso_10_min": retraso_cat,
        })

    if dry_run:
        logger.info("Dry-run: %d rows ready to insert", len(rows))
        return 0
    if not rows:
        logger.warning("No rows to insert")
        return 0

    inserted = _backend("feature_store").write_feature_row("feature_store", rows, _FEATURE_KEYS)
    checkpoints.set_checkpoint(CHECKPOINT_COLLECTION, "done", True)
    logger.info("Feature store: %d rows inserted", inserted)
    return inserted


def _build_feature_store_free(dry_run: bool, reset: bool, force: bool) -> int:
    """Materialize computed features into the routed feature_store backend.

    In free mode the AENA departures and the METAR rows both live in the
    Turso-owned ``ops`` group (``derived`` only holds aggregates/entities), so
    the source must be ``ops``.
    """
    return build_features_from_source(
        source_group="ops", dry_run=dry_run, reset=reset, force=force
    )


def _resolve_icao(iata: str, pg_conn: Any) -> str | None:
    """Resolve IATA airport code to ICAO, with DB fallback."""
    icao = get_icao_for_iata(iata)
    if icao:
        return icao
    try:
        cur = pg_conn.cursor()
        cur.execute(_IATA_ICAO_FALLBACK_SQL, (iata,))
        row = cur.fetchone()
        cur.close()
        return row[0] if row else None
    except Exception:
        logger.warning("Could not resolve IATA→ICAO for %s via DB fallback", iata)
        return None


def _fetch_deduped_departures(pg_conn: Any) -> list[dict[str, Any]]:
    """Fetch latest-snapshot departures from gold.aena_infovuelos.

    Deduplicates by (flight_number, aena_airport_iata, flight_type, scheduled_local),
    keeping the row with max(snapshot_at_utc).
    """
    sql = """
        SELECT DISTINCT ON (flight_number, aena_airport_iata, flight_type, scheduled_local)
            flight_number,
            aena_airport_iata,
            flight_type,
            scheduled_local,
            estimated_local,
            airline_iata,
            other_airport_iata
        FROM gold.aena_infovuelos
        WHERE flight_type = 'departures'
        ORDER BY flight_number, aena_airport_iata, flight_type, scheduled_local,
                 snapshot_at_utc DESC
    """
    cur = pg_conn.cursor()
    cur.execute(sql)
    cols = [desc[0] for desc in cur.description]
    rows = [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
    cur.close()
    return rows


def _fetch_metar_for_airport(
    pg_conn: Any, icao_id: str, max_epoch: float, min_epoch: float | None = None,
) -> list[dict[str, Any]]:
    """Fetch METAR rows for an airport with obs_time <= max_epoch.

    Returns rows sorted by obs_time ascending (for efficient cut-time scan).
    Fetches a 7-day lookback window by default to keep memory bounded; pass
    *min_epoch* to override the lower bound (the preload uses the global
    scheduled window of the build).
    """
    if min_epoch is None:
        min_epoch = int(max_epoch) - 7 * 86400  # 7-day lookback
    sql = """
        SELECT obs_time, temp, dewp, relh
        FROM gold.metar
        WHERE icao_id = %s AND obs_time >= %s AND obs_time <= %s
        ORDER BY obs_time ASC
    """
    cur = pg_conn.cursor()
    cur.execute(sql, (icao_id, min_epoch, int(max_epoch)))
    cols = [desc[0] for desc in cur.description]
    rows = [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
    cur.close()
    return rows


def _magnus_dew_point(temp: float | None, relh: float | None) -> float | None:
    """Dew point (°C) from temperature + relative humidity via Magnus formula.

    Used to backfill ``dewp`` when the weather/METAR source does not provide it.
    Returns None if inputs are missing or out of the formula's valid range.
    """
    if temp is None or relh is None:
        return None
    if not (0.0 < relh <= 100.0):
        return None
    a, b = 17.27, 237.7
    alpha = (a * temp) / (b + temp) + math.log(relh / 100.0)
    return (b * alpha) / (a - alpha)


def _fetch_weather_for_airport(
    pg_conn: Any, icao_id: str, max_epoch: float, min_epoch: float | None = None,
) -> list[dict[str, Any]]:
    """Fetch Open-Meteo weather rows for an airport with timestamp <= max_epoch.

    Returns rows sorted by timestamp ascending.
    Used as silent fallback when METAR is unavailable.
    ``dewp`` comes from the Open-Meteo ``dew_point_2m`` column; when absent it is
    derived from ``temperature_2m`` + ``relative_humidity_2m`` (Magnus formula).
    """
    if min_epoch is None:
        min_epoch = int(max_epoch) - 7 * 86400
    sql = """
        SELECT timestamp, temperature_2m AS temp, relative_humidity_2m AS relh,
               dew_point_2m AS dewp
        FROM gold.weather
        WHERE airport_code = %s AND timestamp >= to_timestamp(%s) AND timestamp <= to_timestamp(%s)
        ORDER BY timestamp ASC
    """
    cur = pg_conn.cursor()
    cur.execute(sql, (icao_id, int(min_epoch), int(max_epoch)))
    cols = [desc[0] for desc in cur.description]
    rows = [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
    cur.close()
    for row in rows:
        if row.get("dewp") is None:
            row["dewp"] = _magnus_dew_point(row.get("temp"), row.get("relh"))
    return rows


# ---------------------------------------------------------------------------
# Main build
# ---------------------------------------------------------------------------

PAGE_SIZE = 5000  # pagination for deduped departure read


def build_feature_store(
    dry_run: bool = False,
    reset: bool = False,
    force: bool = False,
) -> int:
    """Build gold.feature_store from AENA departures + METAR.

    Args:
        dry_run: Only count rows, don't insert.
        reset: Drop and recreate the table.
        force: Ignore checkpoint and process all history.

    Returns:
        Number of rows inserted.
    """
    if _is_free_mode():
        return _build_feature_store_free(dry_run, reset, force)

    pg_conn = _get_conn()

    # -- Reconcile schema (auto-migrate a stale 28-column feature_store) --
    reconciled = _reconcile_feature_store_schema(pg_conn, dry_run=dry_run)
    if reconciled is None:
        logger.warning(
            "Dry-run: gold.feature_store has a stale schema; a real run would "
            "DROP+recreate it and clear the checkpoint to repopulate."
        )
        return 0
    if reconciled:
        clear_checkpoints(CHECKPOINT_COLLECTION)
        logger.info(
            "gold.feature_store migrated to the new schema; checkpoint cleared "
            "so the table is repopulated."
        )

    # -- Checkpoint --
    checkpoint = get_checkpoint_set(CHECKPOINT_COLLECTION)
    if "done" in checkpoint and not force and not reset:
        logger.info(
            "Checkpoint exists: feature_store already built. "
            "Use --force to rebuild."
        )
        return 0

    # -- Reset / create DDL --
    if reset:
        logger.info("Resetting gold.feature_store...")
        with pg_conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS gold.feature_store CASCADE")
            cur.execute(FEATURE_STORE_DDL)
        pg_conn.commit()
        logger.info("Table recreated")
    else:
        # Ensure table exists
        with pg_conn.cursor() as cur:
            cur.execute(FEATURE_STORE_DDL)
        pg_conn.commit()

    # -- Ensure inference view --
    with pg_conn.cursor() as cur:
        cur.execute(INFERENCE_VIEW_SQL)
    pg_conn.commit()

    # -- Fetch deduped departures --
    logger.info("Fetching deduped departures from gold.aena_infovuelos...")
    departures = _fetch_deduped_departures(pg_conn)
    logger.info("Deduped departures: %d flights", len(departures))

    if not departures:
        logger.warning("No departure flights found in gold.aena_infovuelos")
        return 0

    # -- METAR + Open-Meteo preload cache
    # Fetch once per airport over global window to avoid stale cache.
    metar_cache: dict[str, list[dict[str, Any]]] = {}
    weather_cache: dict[str, list[dict[str, Any]]] = {}
    scheds = [f["scheduled_local"] for f in departures if f.get("scheduled_local")]
    if scheds:
        min_cut = scheduled_to_cut_epoch(min(scheds)) - 7 * 86400  # lookback floor
        max_cut = scheduled_to_cut_epoch(max(scheds))
        distinct_iatas = sorted({
            f.get("aena_airport_iata") for f in departures if f.get("aena_airport_iata")
        })
        for iata in distinct_iatas:
            preload_icao = _resolve_icao(iata, pg_conn)
            if preload_icao:
                metar_cache[preload_icao] = _fetch_metar_for_airport(
                    pg_conn, preload_icao, max_cut, min_epoch=min_cut
                )
                weather_cache[preload_icao] = _fetch_weather_for_airport(
                    pg_conn, preload_icao, max_cut, min_epoch=min_cut
                )

    # -- Build rows --
    insert_sql = """
        INSERT INTO gold.feature_store (
            aena_airport_iata, flight_number, flight_type, scheduled_local,
            hora_vuelo, dia_semana,
            airline_iata, other_airport_iata,
            temperatura_metar, punto_rocio_metar, relh,
            retraso_minutos, retraso_10_min
        ) VALUES %s
        ON CONFLICT (aena_airport_iata, flight_number, flight_type, scheduled_local)
        DO NOTHING
    """

    rows: list[tuple[Any, ...]] = []
    total_processed = 0
    skipped_no_sched = 0
    skipped_no_airport = 0
    skipped_invalid = 0

    for flight in departures:
        total_processed += 1
        if total_processed % 5000 == 0:
            logger.info("Processed %d flights...", total_processed)

        scheduled_local = flight.get("scheduled_local")
        airport_iata = flight.get("aena_airport_iata")
        flight_number = flight.get("flight_number")
        flight_type = flight.get("flight_type")

        if not scheduled_local or not airport_iata or not flight_number or not flight_type:
            skipped_no_sched += 1
            continue

        # -- Resolve ICAO for METAR join --
        icao = _resolve_icao(airport_iata, pg_conn)
        if not icao:
            skipped_no_airport += 1
            continue

        # -- Time features --
        try:
            sched_dt = datetime.fromisoformat(scheduled_local)
        except (ValueError, TypeError):
            skipped_no_sched += 1
            continue

        hora_vuelo = sched_dt.hour
        dia_semana = sched_dt.isoweekday()

        # -- Delay targets --
        estimated_local = flight.get("estimated_local")
        retraso = compute_retraso(scheduled_local, estimated_local)
        retraso_cat = compute_retraso_10_min(retraso)

        # -- Invariantes de dominio (contrato del feature store) --
        if not (
            0 <= hora_vuelo <= 23
            and 1 <= dia_semana <= 7
            and retraso_cat in {None, "RETRASO", "NO_RETRASO"}
        ):
            skipped_invalid += 1
            continue

        # -- METAR cut-time join (preloaded cache, see preload above) --
        cut_epoch = scheduled_to_cut_epoch(scheduled_local)

        metar_rows = metar_cache.get(icao, [])
        metar = select_cut_time_metar(metar_rows, cut_epoch)

        if metar:
            temp = metar.get("temp")
            dewp = metar.get("dewp")
            relh = metar.get("relh")
        else:
            # Silent fallback to Open-Meteo reanalysis
            weather_rows = weather_cache.get(icao, [])
            # Build list compatible with select_cut_time_metar
            weather_for_select = []
            for w in weather_rows:
                ts = w.get("timestamp")
                if ts is None:
                    continue
                try:
                    # timestamp is datetime from PostgreSQL
                    if isinstance(ts, datetime):
                        epoch = int(ts.timestamp())
                    else:
                        epoch = int(ts)
                    weather_for_select.append({
                        "obs_time": epoch,
                        "temp": w.get("temp"),
                        "relh": w.get("relh"),
                        "dewp": w.get("dewp"),
                    })
                except Exception:
                    continue
            weather_sel = select_cut_time_metar(weather_for_select, cut_epoch)
            if weather_sel:
                temp = weather_sel.get("temp")
                dewp = weather_sel.get("dewp")
                relh = weather_sel.get("relh")
            else:
                temp = None
                dewp = None
                relh = None

        rows.append((
            airport_iata,
            flight_number,
            flight_type,
            scheduled_local,
            hora_vuelo,
            dia_semana,
            flight.get("airline_iata"),
            flight.get("other_airport_iata"),
            temp,
            dewp,
            relh,
            retraso,
            retraso_cat,
        ))

    logger.info(
        "Processed %d flights (%d skipped: %d no schedule, %d no ICAO, %d invalid values)",
        total_processed,
        skipped_no_sched + skipped_no_airport + skipped_invalid,
        skipped_no_sched,
        skipped_no_airport,
        skipped_invalid,
    )

    if dry_run:
        logger.info("Dry-run: %d rows ready to insert", len(rows))
        return 0

    if not rows:
        logger.warning("No rows to insert")
        return 0

    # -- Batch insert with retry --
    batch_size = 2000
    total_batches = (len(rows) + batch_size - 1) // batch_size
    inserted = 0
    max_retries = 3

    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        batch_num = (i // batch_size) + 1

        for attempt in range(1, max_retries + 1):
            try:
                if pg_conn.closed:
                    pg_conn = _get_conn()
                with pg_conn.cursor() as cur:
                    execute_values(cur, insert_sql, batch, page_size=1000)
                pg_conn.commit()
                inserted += len(batch)
                logger.info(
                    "Inserted batch %d/%d (%d rows)...", batch_num, total_batches, len(batch)
                )
                break
            except psycopg2.OperationalError:
                logger.warning(
                    "Connection lost at batch %d, retry %d/%d",
                    batch_num, attempt, max_retries,
                )
                if attempt < max_retries:
                    pg_conn = _get_conn()
                else:
                    raise

    logger.info("Feature store: %d rows inserted", inserted)
    return inserted


def main() -> None:
    parser = argparse.ArgumentParser(description="Build gold.feature_store")
    parser.add_argument("--reset", action="store_true", help="Drop and recreate table")
    parser.add_argument("--dry-run", action="store_true", help="Only count rows")
    parser.add_argument(
        "--force", action="store_true",
        help="Ignore checkpoint and process all history",
    )
    args = parser.parse_args()

    n = build_feature_store(dry_run=args.dry_run, reset=args.reset, force=args.force)

    if n > 0 and not args.dry_run and not _is_free_mode():
        add_to_checkpoint_set(CHECKPOINT_COLLECTION, "done")
        logger.info("Checkpoint feature_store saved.")


if __name__ == "__main__":
    main()
