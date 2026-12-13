"""Atlas M0 storage backend for the small state collections.

Only the groups routed to Atlas in ``FREE_ROUTES`` (``users``, ``alerts``,
``predictions``, ``checkpoints`` and ``subscriptions``) are owned here.
Subscriptions keep their existing ``user_flight_subscriptions`` collection and
unique ``(user_id, flight_key)`` index, and are written/deleted through this
adapter. An operation on an unowned group fails before any connection is opened.

Credentials are validated lazily, before the first operation, and the pymongo
client is built on first use. Constructing :class:`AtlasBackend` performs no I/O.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pymongo

_WRITE_GROUPS = frozenset(
    {"users", "alerts", "predictions", "checkpoints", "subscriptions"}
)
_READ_GROUPS = _WRITE_GROUPS

# Collection names follow the existing app state (``app.persistence``,
# ``checkpoint_mongo``) and the free-mode design (``pipeline_checkpoints``).
_COLLECTIONS = {
    "users": "users",
    "subscriptions": "user_flight_subscriptions",
    "alerts": "alerts",
    "predictions": "predictions",
    "checkpoints": "pipeline_checkpoints",
}

# Indexes already relied upon by the current persistence layer. They are
# re-created on first use so the free-mode collections keep the same uniqueness
# guarantees; ``create_index`` is idempotent.
_INDEXES = {
    "users": ("email", {"unique": True}),
    "subscriptions": ([("user_id", 1), ("flight_key", 1)], {"unique": True}),
    "alerts": ("user_id", {}),
    "checkpoints": ([("source", 1), ("key", 1)], {"unique": True}),
}


def assert_atlas_tier() -> None:
    """Fail unless the configured Atlas tier is exactly the free M0 tier."""
    tier = os.getenv("ATLAS_TIER")
    if tier is None:
        raise ValueError("ATLAS_TIER is required; only the free M0 tier is allowed")
    if tier.strip().lower() != "m0":
        raise ValueError(f"ATLAS_TIER must be 'm0' (got {tier!r}); paid tiers are not allowed")


def get_atlas_uri() -> str:
    """Return the configured Atlas URI, failing before any connection is made."""
    uri = os.getenv("ATLAS_URI")
    if uri is None or not uri.strip():
        raise ValueError("ATLAS_URI is required for the Atlas M0 backend")
    return uri


class AtlasBackend:
    """Expose the Atlas M0 document collections behind ``StorageBackend``."""

    name = "atlas"

    def __init__(self) -> None:
        """No connection, credential lookup or index creation happens here."""
        self._client: pymongo.MongoClient[Any] | None = None
        self._indexes_ensured = False
        self.retention_group: str | None = None

    def _db(self) -> pymongo.database.Database[Any]:
        if self._client is None:
            assert_atlas_tier()
            self._client = pymongo.MongoClient(
                get_atlas_uri(), serverSelectionTimeoutMS=5000
            )
        db = self._client.get_database()
        if not self._indexes_ensured:
            for group, (keys, options) in _INDEXES.items():
                db[_COLLECTIONS[group]].create_index(keys, **options)
            self._indexes_ensured = True
        return db

    @staticmethod
    def _collection_name(group: str, groups: frozenset[str] | set[str]) -> str:
        if group not in groups:
            owned = ", ".join(sorted(_WRITE_GROUPS))
            raise ValueError(
                f"Atlas M0 does not own group {group!r}; writable groups: {owned}"
            )
        return _COLLECTIONS[group]

    def _collection(self, group: str, writable: bool = False):
        groups = _WRITE_GROUPS if writable else _READ_GROUPS
        return self._db()[self._collection_name(group, groups)]

    def _upsert(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        # Validate ownership before opening the database.
        self._collection_name(group, _WRITE_GROUPS)
        collection = self._collection(group, writable=True)
        if not key_fields:
            raise ValueError(f"key_fields must not be empty for Atlas group {group!r}")
        for row in rows:
            try:
                filters = {field: row[field] for field in key_fields}
            except KeyError as exc:
                raise ValueError(
                    f"Row for Atlas group {group!r} is missing key field {exc.args[0]!r}"
                ) from exc
            collection.update_one(filters, {"$set": dict(row)}, upsert=True)
        return len(rows)

    @staticmethod
    def _checkpoint_id(source: str, key: str) -> str:
        # Pipeline source names are fixed identifiers without colons.
        return f"{source}:{key}"

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        self._collection_name(group, _WRITE_GROUPS)
        raise ValueError(f"Atlas M0 has no raw storage for group {group!r}")

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._upsert(group, rows, key_fields)

    def delete_entity(self, group: str, filters: dict) -> int:
        # Validate ownership and filters before opening the database.
        self._collection_name(group, _WRITE_GROUPS)
        if not filters:
            raise ValueError(f"filters must not be empty for Atlas group {group!r}")
        result = self._collection(group, writable=True).delete_many(filters)
        return int(result.deleted_count)

    def delete_all(self, group: str) -> int:
        # Atlas owns small state collections only; none has a whole-collection
        # delete. Validate ownership before any credentials or connection exist.
        self._collection_name(group, _WRITE_GROUPS)
        return 0

    def delete_older_than(self, cutoff: str) -> int:
        # Atlas owns only small state collections; no date-bearing retention table.
        if self.retention_group in {"raw", "ops"}:
            self._collection_name(self.retention_group, _WRITE_GROUPS)
        return 0

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        self._collection_name(group, _WRITE_GROUPS)
        raise ValueError(f"Atlas M0 has no aggregate storage for group {group!r}")

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        self._collection_name(group, _WRITE_GROUPS)
        raise ValueError(f"Atlas M0 has no feature store for group {group!r}")

    def get_checkpoint(self, source: str, key: str) -> object | None:
        doc = self._collection("checkpoints").find_one({"_id": self._checkpoint_id(source, key)})
        return doc.get("value") if doc else None

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        collection = self._collection("checkpoints", writable=True)
        doc_id = self._checkpoint_id(source, key)
        collection.update_one(
            {"_id": doc_id},
            {"$set": {"source": source, "key": key, "value": value}},
            upsert=True,
        )

    def get_user_by_email(self, email: str) -> dict | None:
        return self._collection("users").find_one({"email": email})

    def write_prediction(self, row: dict) -> int:
        return self._upsert("predictions", [row], ("request_id",))

    def write_alert(self, row: dict) -> int:
        key_fields = ("alert_id",) if "alert_id" in row else ("user_id", "flight_key", "severity")
        return self._upsert("alerts", [row], key_fields)

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        collection = self._collection(group)
        projection = dict.fromkeys(columns, 1) if columns else None
        return list(collection.find(filters, projection).limit(limit))

    def count(self, group: str, filters: dict) -> int:
        return int(self._collection(group).count_documents(filters))

    def max(self, group: str, column: str, filters: dict) -> object | None:
        doc = self._collection(group).find_one(filters, {column: 1}, sort=[(column, -1)])
        return doc.get(column) if doc else None

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        batch = int(batch_size)
        if batch < 1:
            raise ValueError("batch_size must be positive")
        cursor = self._collection(group).find(filters).batch_size(batch)
        yield from cursor

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
