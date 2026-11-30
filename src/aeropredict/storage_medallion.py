"""Medallion storage backend: thin adapter over the existing storage stack.

Nothing in this module reimplements persistence logic: Bronze writes go to the
existing Delta helper, Silver writes to ``storage_silver``, Gold writes to
``storage_gold``, checkpoints to ``checkpoint_mongo`` and app state to
``app.persistence``. Connections stay lazy and no free-tier credential is read.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from datetime import date
from typing import Any

from aeropredict.app import persistence
from aeropredict.opensky import storage_gold, storage_silver
from aeropredict.opensky.checkpoint_mongo import get_checkpoint_value, set_checkpoint_value
from aeropredict.opensky.storage_gold import _get_conn
from aeropredict.opensky.storage_silver import _get_collection as _get_silver_collection

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Destination tables owned by the Gold layer. Keys are trusted, fixed group names:
# SQL is built only from these values and from validated column identifiers.
_SQL_TABLES = {
    "derived": "gold.daily_airport_traffic",
    "daily_airport_traffic": "gold.daily_airport_traffic",
    "route_density": "gold.route_density",
    "hourly_distribution": "gold.hourly_distribution",
    "feature_store": "gold.feature_store",
    "alerts": "gold.alerts",
    "predictions": "gold.predictions",
    "flights": "gold.flights",
    "aircraft": "gold.aircraft",
    "weather": "gold.weather",
    "aena_infovuelos": "gold.aena_infovuelos",
    "metar": "gold.metar",
    "holidays": "gold.holidays",
    "eurocontrol_pru": "gold.eurocontrol_pru",
    "notam": "gold.notam",
    "airports": "gold.airports",
    "runways": "gold.runways",
}

# Generic pipeline groups read the Silver collection that represents them; the
# medallion raw layer itself is Delta and is not queryable through this contract.
_MONGO_COLLECTIONS = {
    "raw": "flights",
    "ops": "flights",
    "users": "users",
    "state_vectors": "state_vectors",
    "track_waypoints": "track_waypoints",
    "schedules": "schedules",
}

# Names of existing writer functions, resolved at call time so monkeypatching the
# legacy modules reaches the adapter.
_SILVER_WRITERS = {
    "flights": "write_flights_silver",
    "state_vectors": "write_state_vectors_silver",
    "track_waypoints": "write_tracks_silver",
    "schedules": "write_schedules",
    "aircraft": "write_aircraft",
    "weather": "write_weather",
    "aena_infovuelos": "write_aena_infovuelos",
    "airports": "write_airports",
    "runways": "write_runways",
    "metar": "write_metar",
    "holidays": "write_holidays",
    "eurocontrol_pru": "write_eurocontrol_pru",
    "notam": "write_notam",
}
_GOLD_WRITERS = {
    "flights": "write_flights_gold_raw",
    "aircraft": "write_aircraft_gold",
    "weather": "write_weather_gold",
    "aena_infovuelos": "write_aena_infovuelos_gold",
    "metar": "write_metar_gold",
    "holidays": "write_holidays_gold",
    "eurocontrol_pru": "write_eurocontrol_pru_gold",
    "notam": "write_notam_gold",
    "airports": "write_airports_gold",
    "runways": "write_runways_gold",
}


def _delta_table(delta_root: str) -> Any:
    """Open the legacy Bronze Delta table with its configured storage options."""
    from deltalake import DeltaTable

    from aeropredict.opensky.config import get_storage_options
    from aeropredict.opensky.storage import _build_table_uri

    return DeltaTable(
        _build_table_uri(delta_root, "bronze", "opensky"),
        storage_options=get_storage_options(),
    )


def _quoted(identifier: str) -> str:
    """Return a safely quoted SQL identifier."""
    if not _IDENTIFIER.fullmatch(identifier):
        raise ValueError(f"Invalid SQL identifier {identifier!r}")
    return f'"{identifier}"'


def _target(group: str) -> tuple[str, str]:
    """Resolve a group to its medallion engine and destination name."""
    if group in _SQL_TABLES:
        return "sql", _SQL_TABLES[group]
    if group in _MONGO_COLLECTIONS:
        return "mongo", _MONGO_COLLECTIONS[group]
    raise ValueError(f"Unsupported medallion storage group {group!r}")


def _where(filters: dict) -> tuple[str, list[Any]]:
    clauses = []
    params: list[Any] = []
    for column, value in filters.items():
        quoted = _quoted(column)
        if value is None:
            clauses.append(f"{quoted} IS NULL")
        else:
            clauses.append(f"{quoted} = %s")
            params.append(value)
    if not clauses:
        return "", params
    return " WHERE " + " AND ".join(clauses), params


def _rows_to_dicts(cursor: Any) -> list[dict]:
    names = [description[0] for description in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _write_silver(group: str, rows: list[dict]) -> int:
    writer_name = _SILVER_WRITERS.get(group)
    if writer_name is None:
        raise ValueError(f"Unsupported medallion Silver group {group!r}")
    return getattr(storage_silver, writer_name)(rows)


def _write_gold(group: str, rows: list[dict]) -> int:
    writer_name = _GOLD_WRITERS.get(group)
    if writer_name is None:
        raise ValueError(f"Unsupported medallion Gold group {group!r}")
    return getattr(storage_gold, writer_name)(rows)


class MedallionBackend:
    """Expose the current medallion pipeline behind the ``StorageBackend`` contract."""

    name = "medallion"

    def __init__(self) -> None:
        """No I/O and no credential lookup happens here."""
        self.retention_group: str | None = None

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        if group in {"raw", "bronze"}:
            from aeropredict.opensky import storage as bronze_storage

            delta_root = os.environ.get("OPENSKY_DELTA_ROOT", "data/raw")
            return bronze_storage.write_raw(group, None, rows, delta_root)
        return _write_silver(group, rows)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return _write_silver(group, rows)

    def delete_entity(self, group: str, filters: dict) -> int:
        if group != "subscriptions":
            raise ValueError(f"Medallion has no delete writer for group {group!r}")
        missing = [key for key in ("user_id", "flight_key") if key not in filters]
        if missing:
            raise ValueError(
                f"Subscription delete needs {missing[0]!r} in filters"
            )
        return int(
            persistence.delete_subscription(filters["user_id"], filters["flight_key"])
        )

    def delete_all(self, group: str) -> int:
        # Resolve the group first so an unowned group fails before any connection.
        # Owned groups have no safe whole-table writer: medallion builds tables in
        # dedicated pipeline scripts, so clearing one here would be destructive.
        _target(group)
        raise ValueError(f"Medallion has no whole-table delete for group {group!r}")

    def delete_older_than(self, cutoff: str) -> int:
        try:
            date.fromisoformat(cutoff)
        except ValueError as exc:
            raise ValueError(f"Invalid retention cutoff {cutoff!r}") from exc
        if self.retention_group == "ops":
            collection = storage_silver._get_aena_collection()
            collection.create_index("scheduled_local")
            result = collection.delete_many({"scheduled_local": {"$lt": cutoff}})
            return int(result.deleted_count)
        if self.retention_group == "raw":
            delta_root = os.environ.get("OPENSKY_DELTA_ROOT", "data/raw")
            result = _delta_table(delta_root).delete(f"ingestion_date < '{cutoff}'")
            return int(result["num_deleted_rows"])
        return 0

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return _write_gold(group, rows)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        # The medallion feature store is materialised by scripts/build_feature_store.py;
        # there is no row-level writer to delegate to without duplicating its SQL.
        raise ValueError("Medallion feature_store is built by scripts/build_feature_store.py")

    def get_checkpoint(self, source: str, key: str) -> object | None:
        return get_checkpoint_value(source, key)

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        set_checkpoint_value(source, key, value)

    def get_user_by_email(self, email: str) -> dict | None:
        return persistence.get_user_by_email(email)

    def write_prediction(self, row: dict) -> int:
        from aeropredict.api import server

        server._log_prediction_to_db(
            request_id=row["request_id"],
            model_version=row["model_version"],
            flight_features=row["flight_features"],
            predicted_delay_minutes=row["predicted_delay_minutes"],
            predicted_eta=row["predicted_eta"],
        )
        return 1

    def write_alert(self, row: dict) -> int:
        return persistence.insert_alert(
            user_id=row["user_id"],
            flight_key=row["flight_key"],
            severity=row["severity"],
            delay_minutes_predicted=row["delay_minutes_predicted"],
            factor_jsonb=row["factor_jsonb"],
            email_sent=row["email_sent"],
        )

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        engine, name = _target(group)
        if engine == "mongo":
            projection = dict.fromkeys(columns, 1) if columns else None
            return list(_get_silver_collection(name).find(filters, projection).limit(limit))
        selected = ", ".join(_quoted(column) for column in columns) if columns else "*"
        where, params = _where(filters)
        sql = f"SELECT {selected} FROM {name}{where} LIMIT %s"
        with _get_conn().cursor() as cursor:
            cursor.execute(sql, [*params, int(limit)])
            return _rows_to_dicts(cursor)

    def count(self, group: str, filters: dict) -> int:
        engine, name = _target(group)
        if engine == "mongo":
            return _get_silver_collection(name).count_documents(filters)
        where, params = _where(filters)
        with _get_conn().cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM {name}{where}", params)
            row = cursor.fetchone()
        return int(row[0])

    def max(self, group: str, column: str, filters: dict) -> object | None:
        engine, name = _target(group)
        if engine == "mongo":
            doc = _get_silver_collection(name).find_one(
                filters, {column: 1}, sort=[(column, -1)]
            )
            return doc.get(column) if doc else None
        where, params = _where(filters)
        with _get_conn().cursor() as cursor:
            cursor.execute(f"SELECT MAX({_quoted(column)}) FROM {name}{where}", params)
            row = cursor.fetchone()
        return row[0] if row else None

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        engine, name = _target(group)
        batch = int(batch_size)
        if batch < 1:
            raise ValueError("batch_size must be positive")
        if engine == "mongo":
            cursor = _get_silver_collection(name).find(filters).batch_size(batch)
            yield from cursor
            return
        where, params = _where(filters)
        offset = 0
        while True:
            with _get_conn().cursor() as cursor:
                cursor.execute(
                    f"SELECT * FROM {name}{where} LIMIT %s OFFSET %s", [*params, batch, offset]
                )
                rows = _rows_to_dicts(cursor)
            if not rows:
                return
            yield from rows
            if len(rows) < batch:
                return
            offset += len(rows)
