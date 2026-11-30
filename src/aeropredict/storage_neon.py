"""Optional Neon (Postgres) storage adapter for explicitly routed groups.

The psycopg2 client is imported inside :meth:`NeonBackend._connect`, never when
this module is imported. Neon owns only the groups explicitly routed to it in
``FREE_ROUTES``; by default it owns none. Constructing a backend performs no
I/O, and ``NEON_DATABASE_URL`` is re-checked before every connection.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from aeropredict.storage_config import get_free_routes

# TEXT is accepted by SQLite, DuckDB and Postgres for heterogeneous row values.
_COLUMN_TYPE = "TEXT"
# Retention is native to the owning backend; only these date-bearing tables count.
_RETENTION_TABLES = {
    "raw": ("raw", ("flight_date", "ingestion_date")),
    "ops": ("ops", ("scheduled_local",)),
}
_VALID_IDENTIFIER = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


def require_neon_dsn(dsn: str | None = None) -> str:
    """Return the Neon DSN, failing before any client is imported."""
    value = dsn if dsn is not None else os.getenv("NEON_DATABASE_URL")
    if value is None or not value.strip():
        raise ValueError("NEON_DATABASE_URL is required for NeonBackend")
    return value


def _default_owned_groups() -> frozenset[str]:
    """Return only the groups whose configured owner is ``neon``."""
    return frozenset(group for group, owner in get_free_routes().items() if owner == "neon")


def _assert_identifier(name: str, kind: str) -> str:
    if not name or not set(name) <= _VALID_IDENTIFIER or name[0].isdigit():
        raise ValueError(f"Invalid {kind}: {name!r}")
    return name


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _normalize_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return value


class NeonBackend:
    """Expose the groups explicitly routed to Neon behind ``StorageBackend``."""

    name = "neon"
    _placeholder = "%s"

    def __init__(
        self,
        dsn: str | None = None,
        owned_groups: Iterable[str] | None = None,
        connection_factory: Callable[[], Any] | None = None,
        validate_credentials: bool = True,
    ) -> None:
        self._dsn = dsn
        self._owned = (
            frozenset(owned_groups) if owned_groups is not None else _default_owned_groups()
        )
        self._connection_factory = connection_factory
        self._connection: Any | None = None
        self.retention_group: str | None = None
        if validate_credentials:
            require_neon_dsn(dsn)

    def _connect(self) -> Any:
        if self._connection is None:
            dsn = require_neon_dsn(self._dsn)
            if self._connection_factory is not None:
                self._connection = self._connection_factory()
            else:
                import psycopg2

                self._connection = psycopg2.connect(dsn)
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            close = getattr(self._connection, "close", None)
            if callable(close):
                close()
            self._connection = None

    def _owned_group(self, group: str) -> str:
        if group not in self._owned:
            owned = ", ".join(sorted(self._owned)) or "none"
            raise ValueError(
                f"Storage backend neon does not own group {group!r}; owned groups: {owned}"
            )
        return _assert_identifier(group, "group")

    def _ensure_table(
        self, conn: Any, table: str, keys: tuple[str, ...], rows: list[dict]
    ) -> None:
        conn.execute(f"CREATE TABLE IF NOT EXISTS {_quote(table)} (_rowid INTEGER)")
        columns = self._table_columns(conn, table)
        wanted = list(keys)
        for row in rows:
            for field in row:
                column = _assert_identifier(str(field), "column")
                if column not in wanted:
                    wanted.append(column)
        for column in wanted:
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE {_quote(table)} ADD COLUMN {_quote(column)} {_COLUMN_TYPE}"
                )
                columns.add(column)
        if keys:
            key_cols = ", ".join(_quote(key) for key in keys)
            index = _quote(f"ux_{table}_{'_'.join(keys)}")
            conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {_quote(table)} ({key_cols})"
            )

    def _table_columns(self, conn: Any, table: str) -> set[str]:
        cursor = conn.execute(f"SELECT * FROM {_quote(table)} LIMIT 0")
        if cursor.description is None:
            return set()
        return {str(column[0]) for column in cursor.description}

    def _table_exists(self, conn: Any, table: str) -> bool:
        cursor = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            f"WHERE table_name = {self._placeholder} LIMIT 1",
            (table,),
        )
        return cursor.fetchone() is not None

    def _where(self, filters: dict) -> tuple[str, tuple[Any, ...]]:
        if not filters:
            return "", ()
        parts = []
        params: list[Any] = []
        for key, value in filters.items():
            column = _assert_identifier(str(key), "filter")
            parts.append(f"{_quote(column)} = {self._placeholder}")
            params.append(_normalize_value(value))
        return " WHERE " + " AND ".join(parts), tuple(params)

    def _upsert_rows(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        table = self._owned_group(group)
        if not rows:
            return 0
        if not key_fields:
            raise ValueError(f"key_fields must not be empty for group {group!r}")
        keys = tuple(_assert_identifier(str(field), "key field") for field in key_fields)
        conn = self._connect()
        self._ensure_table(conn, table, keys, rows)
        for row in rows:
            missing = [key for key in keys if key not in row]
            if missing:
                raise ValueError(
                    f"Row for group {group!r} is missing key field {missing[0]!r}"
                )
            columns = tuple(_assert_identifier(str(key), "column") for key in row)
            quoted = ", ".join(_quote(column) for column in columns)
            placeholders = ", ".join(self._placeholder for _ in columns)
            conflict = ", ".join(_quote(key) for key in keys)
            updates = [column for column in columns if column not in keys]
            if updates:
                assignments = ", ".join(
                    f"{_quote(column)} = excluded.{_quote(column)}" for column in updates
                )
                suffix = f"ON CONFLICT ({conflict}) DO UPDATE SET {assignments}"
            else:
                suffix = f"ON CONFLICT ({conflict}) DO NOTHING"
            values = tuple(_normalize_value(row[column]) for column in columns)
            conn.execute(
                f"INSERT INTO {_quote(table)} ({quoted}) VALUES ({placeholders}) {suffix}",
                values,
            )
        conn.commit()
        return len(rows)

    def _fetch(
        self, conn: Any, sql: str, params: tuple[Any, ...], columns: tuple[str, ...]
    ) -> list[dict]:
        cursor = conn.execute(sql, params)
        names = [str(column[0]) for column in cursor.description] if cursor.description else []
        if columns:
            selected = tuple(_assert_identifier(str(column), "column") for column in columns)
            return [
                {column: dict(zip(names, row, strict=False)).get(column) for column in selected}
                for row in cursor.fetchall()
            ]
        return [
            {key: value for key, value in zip(names, row, strict=False) if key != "_rowid"}
            for row in cursor.fetchall()
        ]

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    def delete_entity(self, group: str, filters: dict) -> int:
        table = self._owned_group(group)
        if not filters:
            raise ValueError(f"filters must not be empty for group {group!r}")
        conn = self._connect()
        if not self._table_exists(conn, table):
            return 0
        where, params = self._where(filters)
        row = conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}{where}", params).fetchone()
        count = int(row[0]) if row is not None else 0
        if count:
            conn.execute(f"DELETE FROM {_quote(table)}{where}", params)
            conn.commit()
        return count

    def delete_all(self, group: str) -> int:
        # Ownership is resolved from configuration before any connection opens.
        table = self._owned_group(group)
        conn = self._connect()
        if not self._table_exists(conn, table):
            return 0
        row = conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()
        count = int(row[0]) if row is not None else 0
        if count:
            conn.execute(f"DELETE FROM {_quote(table)}")
            conn.commit()
        return count

    def delete_older_than(self, cutoff: str) -> int:
        if self.retention_group is None:
            return 0
        self._owned_group(self.retention_group)
        target = _RETENTION_TABLES.get(self.retention_group)
        if target is None:
            return 0
        table, date_columns = target
        table = _assert_identifier(table, "group")
        conn = self._connect()
        if not self._table_exists(conn, table):
            return 0
        present = self._table_columns(conn, table)
        column = next((name for name in date_columns if name in present), None)
        if column is None:
            return 0
        index = _quote(f"ix_{table}_{column}")
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS {index} ON {_quote(table)} ({_quote(column)})"
        )
        where = f" WHERE {_quote(column)} < {self._placeholder}"
        row = conn.execute(
            f"SELECT COUNT(*) FROM {_quote(table)}{where}", (cutoff,)
        ).fetchone()
        count = int(row[0]) if row is not None else 0
        if count:
            conn.execute(f"DELETE FROM {_quote(table)}{where}", (cutoff,))
            conn.commit()
        return count

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    def get_checkpoint(self, source: str, key: str) -> object | None:
        self._owned_group("checkpoints")
        rows = self.query("checkpoints", {"source": source, "key": key}, ("value",), 1)
        if not rows or rows[0]["value"] is None:
            return None
        try:
            return json.loads(rows[0]["value"])
        except (TypeError, ValueError):
            return rows[0]["value"]

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
        self._upsert_rows(
            "checkpoints",
            [{"source": source, "key": key, "value": payload}],
            ("source", "key"),
        )

    def get_user_by_email(self, email: str) -> dict | None:
        self._owned_group("users")
        rows = self.query("users", {"email": email}, (), 1)
        return rows[0] if rows else None

    def write_prediction(self, row: dict) -> int:
        return self._upsert_rows("predictions", [row], ("request_id",))

    def write_alert(self, row: dict) -> int:
        key_fields = ("alert_id",) if "alert_id" in row else ("user_id", "flight_key", "severity")
        return self._upsert_rows("alerts", [row], key_fields)

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        table = self._owned_group(group)
        conn = self._connect()
        if not self._table_exists(conn, table):
            return []
        where, params = self._where(filters)
        sql = f"SELECT * FROM {_quote(table)}{where}"
        if limit is not None and limit >= 0:
            sql += f" LIMIT {self._placeholder}"
            params = (*params, int(limit))
        return self._fetch(conn, sql, params, columns)

    def count(self, group: str, filters: dict) -> int:
        table = self._owned_group(group)
        conn = self._connect()
        if not self._table_exists(conn, table):
            return 0
        where, params = self._where(filters)
        row = conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}{where}", params).fetchone()
        return int(row[0]) if row is not None else 0

    def max(self, group: str, column: str, filters: dict) -> object | None:
        table = self._owned_group(group)
        name = _assert_identifier(column, "column")
        conn = self._connect()
        if not self._table_exists(conn, table):
            return None
        where, params = self._where(filters)
        row = conn.execute(
            f"SELECT MAX({_quote(name)}) FROM {_quote(table)}{where}", params
        ).fetchone()
        return row[0] if row is not None else None

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        batch = int(batch_size)
        if batch < 1:
            raise ValueError("batch_size must be positive")
        table = self._owned_group(group)
        conn = self._connect()
        if not self._table_exists(conn, table):
            return
        where, params = self._where(filters)
        offset = 0
        while True:
            rows = self._fetch(
                conn,
                f"SELECT * FROM {_quote(table)}{where} LIMIT {self._placeholder} "
                f"OFFSET {self._placeholder}",
                (*params, batch, offset),
                (),
            )
            if not rows:
                break
            yield from rows
            if len(rows) < batch:
                break
            offset += batch
