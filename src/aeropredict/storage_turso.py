"""Turso/libSQL storage adapter.

Uses SQLite/libSQL connections behind the StorageBackend protocol. When a
``connection_factory`` is injected, no libSQL client is imported at module
import time.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import time
from collections.abc import Callable, Iterator
from typing import Any

_SCHEMA_TABLES = ("raw", "ops", "feature_store", "ingest_rejections")
_OWNED_GROUPS = frozenset((*_SCHEMA_TABLES, "checkpoints"))
# Native retention targets: table and its indexed date column(s), in priority order.
_RETENTION_TABLES = {
    "raw": ("raw", ("flight_date", "ingestion_date")),
    "ops": ("ops", ("scheduled_local",)),
}
_VALID_IDENTIFIER = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


def _assert_identifier(name: str, kind: str) -> str:
    if not name or not set(name) <= _VALID_IDENTIFIER or name[0].isdigit():
        raise ValueError(f"Invalid {kind}: {name!r}")
    return name


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# Remote Hrana statements pay a network round-trip each: batch rows into
# multi-VALUES inserts. 4000 bind params is safely below the limits probed on
# real Turso (3000 params OK in <0.4s) and local SQLite (32766 default).
_MAX_ROWS_PER_STATEMENT = 500
_MAX_PARAMS_PER_STATEMENT = 4000


def _chunk_rows(rows: list[dict]) -> Iterator[list[dict]]:
    """Yield row chunks sized so one multi-VALUES insert stays under limits."""
    ncols = max((len(r) for r in rows), default=1) or 1
    size = max(1, min(_MAX_ROWS_PER_STATEMENT, _MAX_PARAMS_PER_STATEMENT // ncols))
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def _set_busy_timeout(connection: Any) -> None:
    """Best-effort busy timeout; remote Turso/Hrana may reject PRAGMA."""
    try:
        connection.execute("PRAGMA busy_timeout=5000")
    except Exception as exc:
        msg = str(exc).lower()
        if "not allowed" in msg or "sql_parse_error" in msg or "parse" in msg:
            return
        # Ignore unsupported PRAGMA on non-sqlite/libsql engines; keep local sqlite strict.
        if "pragma" in msg and "syntax" in msg:
            return
        raise


def apply_schema(connection: Any) -> None:
    """Create the base Turso/libSQL tables if they do not exist."""
    _set_busy_timeout(connection)
    for table in _SCHEMA_TABLES:
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {_quote(table)} (_rowid INTEGER PRIMARY KEY AUTOINCREMENT)"
        )
    connection.commit()


def retry_on_locked(call: Callable[[], Any]) -> Any:
    """Retry a callable on SQLite/libSQL database-locked errors."""
    delay = 0.05
    for attempt in range(5):
        try:
            return call()
        except Exception as exc:
            if attempt >= 4 or not _is_locked_error(exc):
                raise
            time.sleep(delay + random.uniform(0, delay))
            delay *= 2
    raise RuntimeError("retry_on_locked exhausted attempts")


def _is_locked_error(exc: Exception) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    locked = "locked" in name or "busy" in name
    return locked and ("database" in msg or "locked" in msg or "busy" in msg)


class TursoBackend:
    """Storage backend backed by Turso/libSQL or a SQLite-compatible connection."""

    name = "turso"

    def __init__(
        self,
        url: str | None = None,
        auth_token: str | None = None,
        connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._url = url if url is not None else os.getenv("TURSO_DATABASE_URL")
        self._auth_token = (
            auth_token if auth_token is not None else os.getenv("TURSO_AUTH_TOKEN")
        )
        self._connection_factory = connection_factory
        self._connection: Any | None = None
        self.retention_group: str | None = None

    def _connect(self) -> Any:
        if self._connection is not None:
            return self._connection
        if self._connection_factory is not None:
            self._connection = self._connection_factory()
        else:
            if not self._url:
                raise ValueError("TURSO_DATABASE_URL is required for TursoBackend")
            import libsql  # type: ignore[import-not-found]

            self._connection = libsql.connect(database=self._url, auth_token=self._auth_token)
        _set_busy_timeout(self._connection)
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            close = getattr(self._connection, "close", None)
            if callable(close):
                close()
            self._connection = None

    def _ensure_table(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> None:
        table = _assert_identifier(group, "group")
        conn = self._connect()
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {_quote(table)} (_rowid INTEGER PRIMARY KEY AUTOINCREMENT)"
        )
        columns = self._table_columns(table)
        # SQLite identifiers are case-insensitive: "YEAR" and "year" collide,
        # so membership checks must be case-folded to keep ALTER TABLE valid.
        lowered = {column.lower() for column in columns}
        wanted: list[str] = []
        seen: set[str] = set()
        for field in key_fields:
            name = _assert_identifier(field, "key field")
            if name.lower() not in seen:
                seen.add(name.lower())
                wanted.append(name)
        for row in rows:
            for field in row.keys():
                name = _assert_identifier(str(field), "column")
                if name.lower() not in seen:
                    seen.add(name.lower())
                    wanted.append(name)
        for column in wanted:
            if column.lower() not in lowered:
                conn.execute(f"ALTER TABLE {_quote(table)} ADD COLUMN {_quote(column)}")
                lowered.add(column.lower())
        if key_fields:
            key_cols = ", ".join(_quote(_assert_identifier(f, "key field")) for f in key_fields)
            index_name = _quote(f"ux_{table}_{'_'.join(key_fields)}")
            conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} ON {_quote(table)} ({key_cols})"
            )

    def _table_columns(self, table: str) -> set[str]:
        conn = self._connect()
        rows = conn.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
        columns: set[str] = set()
        for row in rows:
            try:
                columns.add(row["name"])
            except Exception:
                columns.add(row[1])
        return columns

    def _normalize_value(self, value: Any) -> Any:
        """Coerce values to SQLite/libSQL-safe scalars.

        Remote Turso/Hrana rejects Python datetime/bytes/arbitrary objects as
        bind parameters ("Unsupported parameter type"), so everything that is
        not a plain scalar is stringified here.
        """
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (dict, list)):
            return json.dumps(value, sort_keys=True, separators=(",", ":"))
        if hasattr(value, "isoformat"):
            return value.isoformat()
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).hex()
        return str(value)

    def _upsert_rows(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        if not rows:
            return 0
        if not key_fields:
            raise ValueError(f"key_fields must not be empty for group {group!r}")
        table = _assert_identifier(group, "group")
        keys = tuple(_assert_identifier(f, "key field") for f in key_fields)
        self._ensure_table(group, rows, keys)
        conn = self._connect()

        def do_write() -> int:
            for chunk in _chunk_rows(rows):
                columns: list[str] = []
                seen: set[str] = set()
                for row in chunk:
                    missing = [key for key in keys if key not in row]
                    if missing:
                        raise ValueError(
                            f"Row for group {group!r} is missing key field {missing[0]!r}"
                        )
                    for name in row:
                        column = _assert_identifier(str(name), "column")
                        if column not in seen:
                            seen.add(column)
                            columns.append(column)
                quoted_cols = ", ".join(_quote(c) for c in columns)
                row_placeholders = "(" + ", ".join("?" for _ in columns) + ")"
                values_sql = ", ".join(row_placeholders for _ in chunk)
                update_cols = [c for c in columns if c not in keys]
                if update_cols:
                    updates = ", ".join(f"{_quote(c)}=excluded.{_quote(c)}" for c in update_cols)
                    conflict = ", ".join(_quote(k) for k in keys)
                    sql = (
                        f"INSERT INTO {_quote(table)} ({quoted_cols}) VALUES {values_sql} "
                        f"ON CONFLICT({conflict}) DO UPDATE SET {updates}"
                    )
                else:
                    conflict = ", ".join(_quote(k) for k in keys)
                    sql = (
                        f"INSERT INTO {_quote(table)} ({quoted_cols}) VALUES {values_sql} "
                        f"ON CONFLICT({conflict}) DO NOTHING"
                    )
                params: list[Any] = []
                for row in chunk:
                    row_map = {str(k): v for k, v in row.items()}
                    params.extend(self._normalize_value(row_map.get(c)) for c in columns)
                conn.execute(sql, params)
            conn.commit()
            return len(rows)

        return int(retry_on_locked(do_write))

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    @staticmethod
    def _assert_owned_group(group: str) -> str:
        if group not in _OWNED_GROUPS:
            owned = ", ".join(sorted(_OWNED_GROUPS))
            raise ValueError(
                f"Storage backend turso does not own group {group!r}; owned groups: {owned}"
            )
        return _assert_identifier(group, "group")

    def delete_entity(self, group: str, filters: dict) -> int:
        table = self._assert_owned_group(group)
        if not filters:
            raise ValueError(f"filters must not be empty for group {group!r}")
        where, params = self._where(filters)
        conn = self._connect()
        if not self._table_exists(table):
            return 0
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM {_quote(table)}{where}", params
        ).fetchone()
        if row is None:
            return 0
        count = int(row["c"] if _row_supports_mapping(row) else row[0])
        if count:
            conn.execute(f"DELETE FROM {_quote(table)}{where}", params)
            conn.commit()
        return count

    def delete_all(self, group: str) -> int:
        # Ownership is checked before connecting; only the feature store is
        # whole-table deletable, so no other owned group can be wiped here.
        table = self._assert_owned_group(group)
        if group != "feature_store":
            return 0
        conn = self._connect()
        if not self._table_exists(table):
            return 0
        row = conn.execute(f"SELECT COUNT(*) AS c FROM {_quote(table)}").fetchone()
        if row is None:
            return 0
        count = int(row["c"] if _row_supports_mapping(row) else row[0])
        if count:
            conn.execute(f"DELETE FROM {_quote(table)}")
            conn.commit()
        return count

    def delete_older_than(self, cutoff: str) -> int:
        if self.retention_group is None:
            return 0
        self._assert_owned_group(self.retention_group)
        target = _RETENTION_TABLES.get(self.retention_group)
        if target is None:
            return 0
        table, date_columns = target
        conn = self._connect()
        if not self._table_exists(table):
            return 0
        present = self._table_columns(table)
        column = next((name for name in date_columns if name in present), None)
        if column is None:
            return 0
        index = _quote(f"ix_{table}_{column}")
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS {index} ON {_quote(table)} ({_quote(column)})"
        )
        where = f" WHERE {_quote(column)} < ?"
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM {_quote(table)}{where}", (cutoff,)
        ).fetchone()
        if row is None:
            return 0
        deleted = int(row["c"] if _row_supports_mapping(row) else row[0])
        if deleted:
            conn.execute(f"DELETE FROM {_quote(table)}{where}", (cutoff,))
            conn.commit()
        if self.retention_group == "ops" and {"fetched_at", "response"} <= present:
            # Raw collector payloads carry no scheduled_local; prune them by
            # fetch time so hourly snapshots do not accumulate forever.
            # fetched_at values are ISO strings, so the date cutoff compares
            # lexicographically and rows on the cutoff day are kept.
            raw_where = (
                f" WHERE {_quote('response')} IS NOT NULL"
                f" AND {_quote('fetched_at')} < ?"
            )
            row = conn.execute(
                f"SELECT COUNT(*) AS c FROM {_quote(table)}{raw_where}", (cutoff,)
            ).fetchone()
            if row is not None:
                raw_deleted = int(row["c"] if _row_supports_mapping(row) else row[0])
                if raw_deleted:
                    conn.execute(f"DELETE FROM {_quote(table)}{raw_where}", (cutoff,))
                    conn.commit()
                    deleted += raw_deleted
        return deleted

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert_rows(group, rows, key_fields)

    def get_checkpoint(self, source: str, key: str) -> object | None:
        table = "checkpoints"
        conn = self._connect()
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {_quote(table)} ("
            "source TEXT NOT NULL, key TEXT NOT NULL, value TEXT, "
            "PRIMARY KEY(source, key))"
        )
        row = conn.execute(
            f"SELECT value FROM {_quote(table)} WHERE source=? AND key=?",
            (source, key),
        ).fetchone()
        if row is None:
            return None
        value = row["value"] if _row_supports_mapping(row) else row[0]
        if value is None:
            return None
        try:
            return json.loads(value)
        except Exception:
            return value

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        table = "checkpoints"
        conn = self._connect()
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {_quote(table)} ("
            "source TEXT NOT NULL, key TEXT NOT NULL, value TEXT, "
            "PRIMARY KEY(source, key))"
        )
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"))

        def do_write() -> None:
            conn.execute(
                f"INSERT INTO {_quote(table)} (source, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(source, key) DO UPDATE SET value=excluded.value",
                (source, key, payload),
            )
            conn.commit()

        retry_on_locked(do_write)

    def get_user_by_email(self, email: str) -> dict | None:
        rows = self.query("users", {"email": email}, (), 1)
        return rows[0] if rows else None

    def write_prediction(self, row: dict) -> int:
        return self._upsert_rows("predictions", [row], ("request_id",))

    def write_alert(self, row: dict) -> int:
        key_fields = ("alert_id",) if "alert_id" in row else ("user_id", "flight_key", "severity")
        return self._upsert_rows("alerts", [row], key_fields)

    @staticmethod
    def _cursor_columns(cursor: Any) -> tuple[str, ...]:
        description = getattr(cursor, "description", None)
        if not description:
            return ()
        return tuple(str(item[0]) for item in description)

    def _row_to_dict(
        self,
        row: Any,
        columns: tuple[str, ...],
        cursor_columns: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if _row_supports_mapping(row):
            data = {k: row[k] for k in row.keys()}
        elif cursor_columns:
            # Remote libSQL/Hrana rows are plain sequences; name them via cursor.description.
            data = {str(name): value for name, value in zip(cursor_columns, row, strict=False)}
        else:
            # Last resort: positional names when the cursor exposes no description.
            data = {str(i): v for i, v in enumerate(row)}
        if columns:
            return {col: data.get(col) for col in columns}
        data.pop("_rowid", None)
        return data

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        table = _assert_identifier(group, "group")
        conn = self._connect()
        if not self._table_exists(table):
            return []
        where, params = self._where(filters)
        sql = f"SELECT * FROM {_quote(table)}{where}"
        if limit is not None and limit >= 0:
            sql += " LIMIT ?"
            params = (*params, int(limit))
        cursor = conn.execute(sql, params)
        names = self._cursor_columns(cursor)
        rows = cursor.fetchall()
        return [self._row_to_dict(row, columns, names) for row in rows]

    def count(self, group: str, filters: dict) -> int:
        table = _assert_identifier(group, "group")
        conn = self._connect()
        if not self._table_exists(table):
            return 0
        where, params = self._where(filters)
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM {_quote(table)}{where}", params
        ).fetchone()
        if row is None:
            return 0
        value = row["c"] if _row_supports_mapping(row) else row[0]
        return int(value)

    def max(self, group: str, column: str, filters: dict) -> object | None:
        table = _assert_identifier(group, "group")
        col = _assert_identifier(column, "column")
        conn = self._connect()
        if not self._table_exists(table):
            return None
        where, params = self._where(filters)
        row = conn.execute(
            f"SELECT MAX({_quote(col)}) AS m FROM {_quote(table)}{where}", params
        ).fetchone()
        if row is None:
            return None
        value = row["m"] if _row_supports_mapping(row) else row[0]
        return value

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        batch = int(batch_size)
        if batch < 1:
            raise ValueError("batch_size must be positive")
        table = _assert_identifier(group, "group")
        conn = self._connect()
        if not self._table_exists(table):
            return iter(())
        where, params = self._where(filters)
        # Keyset pagination on the guaranteed ``_rowid`` column: each page
        # resumes strictly after the last rowid seen, staying linear in the
        # table size (OFFSET rescans from the top on every page).
        last_rowid: Any = None
        while True:
            page_where = where
            page_params = params
            if last_rowid is not None:
                condition = f'{_quote("_rowid")} > ?'
                page_where = f"{where} AND {condition}" if where else f" WHERE {condition}"
                page_params = (*params, last_rowid)
            cursor = conn.execute(
                f'SELECT *, "_rowid" AS "__kr" FROM {_quote(table)}{page_where}'
                ' ORDER BY "_rowid" LIMIT ?',
                (*page_params, batch),
            )
            names = self._cursor_columns(cursor)
            rows = cursor.fetchall()
            if not rows:
                break
            kr_index = names.index("__kr") if "__kr" in names else None
            for row in rows:
                data = self._row_to_dict(row, (), names)
                data.pop("__kr", None)
                yield data
            if kr_index is None:
                break
            last = rows[-1]
            last_rowid = last["__kr"] if _row_supports_mapping(last) else last[kr_index]
            if len(rows) < batch:
                break

    def _table_exists(self, table: str) -> bool:
        conn = self._connect()
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        return row is not None

    def _where(self, filters: dict) -> tuple[str, tuple[Any, ...]]:
        if not filters:
            return "", ()
        parts = []
        params: list[Any] = []
        for key, value in filters.items():
            col = _assert_identifier(str(key), "filter")
            parts.append(f"{_quote(col)} = ?")
            params.append(self._normalize_value(value))
        return " WHERE " + " AND ".join(parts), tuple(params)


def _row_supports_mapping(row: Any) -> bool:
    try:
        row.keys()  # type: ignore[attr-defined]
        return True
    except Exception:
        return False
