#!/usr/bin/env python3
"""One-time import from the medallion stack into the routed free backends.

Only the configured retention windows (``RETENTION_RAW_DAYS`` and
``RETENTION_AENA_DAYS``) and the five small state groups (``STATE_GROUPS``) are
exported. Derived tables and the feature store are materialisations, so they
are deliberately left out. Each row is written exactly once, to the single
backend that owns its group in ``FREE_ROUTES``.

The script resolves the medallion *source* and the free *target* through the
storage factory with an internal, temporary ``DATA_BACKEND`` selection; the
caller's global mode is left untouched. There is no reverse (free ->
medallion) path: switching back to medallion is a code rollback only.

Usage::

    python scripts/migrate_medallion_to_free.py [--dry-run] [--batch-size 500]
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

STATE_GROUPS: tuple[str, ...] = (
    "users",
    "alerts",
    "subscriptions",
    "predictions",
    "checkpoints",
)

WINDOW_GROUPS: tuple[str, ...] = ("raw", "ops")

_VALID_BACKENDS = frozenset({"turso", "atlas", "motherduck", "neon"})
_DATE_FORMAT = "%Y-%m-%d"


@dataclass(frozen=True)
class _WindowTable:
    """A medallion table exported only inside its retention window."""

    name: str
    group: str
    source_group: str
    date_field: str
    retention_env: str
    default_days: int
    key_fields: tuple[str, ...]
    writer: str


_WINDOW_TABLES: tuple[_WindowTable, ...] = (
    _WindowTable(
        name="raw",
        group="raw",
        source_group="raw",
        date_field="flight_date",
        retention_env="RETENTION_RAW_DAYS",
        default_days=30,
        key_fields=("icao24", "first_seen", "callsign"),
        writer="write_raw",
    ),
    _WindowTable(
        name="aena_infovuelos",
        group="ops",
        source_group="aena_infovuelos",
        date_field="snapshot_at_utc",
        retention_env="RETENTION_AENA_DAYS",
        default_days=7,
        key_fields=(
            "snapshot_at_utc",
            "flight_number",
            "aena_airport_iata",
            "flight_type",
            "scheduled_local",
        ),
        writer="upsert_entity",
    ),
)

_STATE_KEY_FIELDS: dict[str, tuple[str, ...]] = {
    "users": ("user_id",),
    "alerts": ("id",),
    "subscriptions": ("user_id", "flight_key"),
    "predictions": ("request_id",),
}


@contextmanager
def _mode(mode: str) -> Iterator[None]:
    """Temporarily select a storage mode and always restore the previous value."""
    previous = os.environ.get("DATA_BACKEND")
    os.environ["DATA_BACKEND"] = mode
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("DATA_BACKEND", None)
        else:
            os.environ["DATA_BACKEND"] = previous


def _backend_for_mode(mode: str, group: str) -> Any:
    """Resolve a backend for ``mode`` regardless of the caller's global mode.

    The selection is internal to this script: the factory still owns every
    routing decision and caches medallion/free instances under different keys.
    """
    if mode not in ("medallion", "free"):
        raise ValueError(f"Unsupported migration mode {mode!r}")
    from aeropredict import storage_factory

    with _mode(mode):
        return storage_factory.get_storage_backend(group)


def retention_cutoff(today: date, env_name: str, default_days: int) -> str:
    """Return the inclusive ISO cutoff ``today - days``.

    Rows with a date equal to the cutoff are kept; anything older is not
    exported. The environment value wins over ``default_days`` so the window
    used by the import matches the one later applied by the retention job.
    """
    raw = os.getenv(env_name)
    if raw is None:
        days = default_days
    else:
        try:
            days = int(raw)
        except ValueError as exc:
            raise ValueError(f"{env_name} must be an integer, got {raw!r}") from exc
    if days < 0:
        raise ValueError(f"{env_name} must be non-negative, got {days}")
    return (today - timedelta(days=days)).strftime(_DATE_FORMAT)


def validate_ownership() -> dict[str, str]:
    """Return group -> owner only when every migrated group has one owner.

    Ambiguity in ``FREE_ROUTES`` (the same group claimed twice), an unknown or
    unsupported owner, or a table mapped to two groups aborts before any write.
    """
    from aeropredict.storage_config import get_free_routes, validate_routes

    try:
        routes = get_free_routes()
        validate_routes(list(routes.items()))
    except ValueError as exc:
        raise ValueError(
            f"Ambiguous FREE_ROUTES: two owners for one group/table: {exc}"
        ) from exc

    expected = set(WINDOW_GROUPS) | set(STATE_GROUPS)
    missing = sorted(expected - set(routes))
    if missing:
        raise ValueError(f"FREE_ROUTES is missing migrated groups: {', '.join(missing)}")

    owners = {group: routes[group] for group in sorted(expected)}
    unsupported = {group: owner for group, owner in owners.items() if owner not in _VALID_BACKENDS}
    if unsupported:
        raise ValueError(f"Unsupported FREE_ROUTES owners: {unsupported}")

    claimed: dict[str, str] = {}
    for table in _WINDOW_TABLES:
        previous = claimed.get(table.name)
        if previous is not None and previous != table.group:
            raise ValueError(
                f"Table {table.name!r} has two owners: {previous!r} and {table.group!r}"
            )
        claimed[table.name] = table.group
    return owners


def _normalize_value(value: Any) -> Any:
    """Make Mongo/BSON values safe for free backends (JSON/SQLite/libSQL)."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    # datetime/date
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass
    # bson ObjectId / Decimal128 / other scalar-like objects
    type_name = type(value).__name__
    if type_name in {"ObjectId", "Decimal128", "UUID"}:
        return str(value)
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_normalize_value(v) for v in value]
    # bytes
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    # fallback
    return str(value)


def _clean_row(row: dict, group: str) -> dict:
    """Return a writable copy safe for free backends.

    Drops Mongo ``_id`` (immutable on Atlas; meaningless in SQL backends) and
    normalizes BSON/Python types to JSON/SQL-safe scalars.
    """
    clean = {}
    for key, value in row.items():
        if key == "_id":
            continue
        clean[str(key)] = _normalize_value(value)
    return clean


def _write_rows(
    target: Any, writer: str, group: str, rows: list[dict], keys: tuple[str, ...]
) -> int:
    method = getattr(target, writer, None)
    if not callable(method):
        raise ValueError(f"Target backend has no {writer!r} writer for group {group!r}")
    return int(method(group, rows, keys))


def migrate_window(
    source: Any,
    target: Any,
    cutoff: str,
    *,
    group: str = "raw",
    source_group: str | None = None,
    date_field: str = "flight_date",
    key_fields: tuple[str, ...] = ("flight_key",),
    writer: str = "write_raw",
    batch_size: int = 500,
) -> int:
    """Copy rows on/after the inclusive ``cutoff`` to their routed backend."""
    if group not in WINDOW_GROUPS:
        owned = ", ".join(WINDOW_GROUPS)
        raise ValueError(f"{group!r} is not a window group; expected one of {owned}")
    if batch_size < 1:
        raise ValueError("batch_size must be positive")

    cutoff_text = str(cutoff)
    migrated = 0
    pending: list[dict] = []
    for row in source.iterate(source_group or group, {}, batch_size):
        value = row.get(date_field)
        if value is None or str(value)[:10] < cutoff_text:
            continue
        pending.append(_clean_row(row, group))
        if len(pending) >= batch_size:
            migrated += _write_rows(target, writer, group, pending, key_fields)
            pending = []
    if pending:
        migrated += _write_rows(target, writer, group, pending, key_fields)
    return migrated


def migrate_state_group(
    source: Any,
    target: Any,
    group: str,
    *,
    batch_size: int = 500,
) -> int:
    """Copy a small state group to its routed backend, without duplicates."""
    if group not in STATE_GROUPS:
        owned = ", ".join(STATE_GROUPS)
        raise ValueError(f"{group!r} is not a state group; expected one of {owned}")
    if batch_size < 1:
        raise ValueError("batch_size must be positive")

    migrated = 0
    if group == "checkpoints":
        for row in source.iterate(group, {}, batch_size):
            target.set_checkpoint(str(row["source"]), str(row["key"]), row.get("value"))
            migrated += 1
        return migrated

    keys = _STATE_KEY_FIELDS[group]
    pending: list[dict] = []
    for row in source.iterate(group, {}, batch_size):
        pending.append(_clean_row(row, group))
        if len(pending) >= batch_size:
            migrated += _write_rows(target, "upsert_entity", group, pending, keys)
            pending = []
    if pending:
        migrated += _write_rows(target, "upsert_entity", group, pending, keys)
    return migrated


def migrate_all(
    source: Any,
    targets: dict[str, Any],
    *,
    today: date | None = None,
    batch_size: int = 500,
) -> dict[str, int]:
    """Validate ownership first, then import windows and state groups once each."""
    validate_ownership()  # gate before every write
    required = (*WINDOW_GROUPS, *STATE_GROUPS)
    missing_targets = [group for group in required if group not in targets]
    if missing_targets:
        raise ValueError(f"Missing target backend for groups: {', '.join(missing_targets)}")

    source_backend = getattr(source, "backend", None)
    if source_backend is not None and any(
        target is source_backend for target in targets.values()
    ):
        raise ValueError("Migration source and target must be different backends")

    today = today or date.today()
    counts: dict[str, int] = {}
    for table in _WINDOW_TABLES:
        cutoff = retention_cutoff(today, table.retention_env, table.default_days)
        counts[table.name] = migrate_window(
            source,
            targets[table.group],
            cutoff,
            group=table.group,
            source_group=table.source_group,
            date_field=table.date_field,
            key_fields=table.key_fields,
            writer=table.writer,
            batch_size=batch_size,
        )
    for group in STATE_GROUPS:
        counts[group] = migrate_state_group(source, targets[group], group, batch_size=batch_size)
    return counts


class MedallionSource:
    """Read-only legacy source for the one-time import.

    ``MedallionBackend.iterate`` covers the raw flights and Gold SQL tables.
    Subscriptions and checkpoints are read from their legacy Mongo collections
    on this *source* side only; every destination write goes through a
    ``StorageBackend`` resolved in free mode.
    """

    def __init__(self, backend: Any, batch_size: int = 500) -> None:
        self.backend = backend
        self.batch_size = batch_size

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        if group == "subscriptions":
            yield from self._legacy_subscriptions()
            return
        if group == "checkpoints":
            yield from self._legacy_checkpoints()
            return
        try:
            yield from self.backend.iterate(group, filters, batch_size)
        except Exception as exc:
            # predictions/alerts are SQL-backed in medallion but the table may not
            # exist yet; treat a missing source table as empty so migration is
            # idempotent and safe on partially-initialized environments.
            msg = str(exc).lower()
            name = type(exc).__name__.lower()
            if "undefinedtable" in name or "does not exist" in msg or "no such table" in msg:
                return
            raise

    @staticmethod
    def _database() -> Any:
        from aeropredict.app import persistence

        return persistence._get_db()

    def _legacy_subscriptions(self) -> Iterator[dict]:
        collection = self._database()["user_flight_subscriptions"]
        for doc in collection.find({}, batch_size=self.batch_size):
            yield {key: value for key, value in doc.items() if key != "_id"}

    def _legacy_checkpoints(self) -> Iterator[dict]:
        database = self._database()
        for name in database.list_collection_names():
            if not name.startswith("checkpoints_"):
                continue
            source = name.removeprefix("checkpoints_")
            collection = database[name]
            for doc in collection.find({}, batch_size=self.batch_size):
                if doc.get("_id") is None:
                    continue
                # checkpoint_mongo.py uses three payload shapes: {airports: [...]},
                # {dates: [...]} and an arbitrary BSON {value: ...}. Never emit
                # value=None for a document that has no checkpoint payload.
                if "airports" in doc:
                    value: Any = list(doc["airports"])
                elif "dates" in doc:
                    value = list(doc["dates"])
                elif "value" in doc:
                    value = doc["value"]
                else:
                    continue
                yield {"source": source, "key": str(doc["_id"]), "value": value}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate ownership and print the single-owner map without writing",
    )
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")

    owners = validate_ownership()
    if args.dry_run:
        print(json.dumps({"mode": "dry-run", "owners": owners}, sort_keys=True))
        return 0

    source = MedallionSource(_backend_for_mode("medallion", "raw"), args.batch_size)
    targets = {
        group: _backend_for_mode("free", group) for group in (*WINDOW_GROUPS, *STATE_GROUPS)
    }
    counts = migrate_all(source, targets, today=date.today(), batch_size=args.batch_size)
    print(json.dumps({"owners": owners, "migrated": counts}, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
