"""Tests for the Atlas M0 storage adapter (no network and no real database)."""

from __future__ import annotations

from typing import Any

import pytest

from aeropredict import storage_factory
from aeropredict.storage_atlas import AtlasBackend, assert_atlas_tier, get_atlas_uri
from aeropredict.storage_factory import get_storage_backend, reset_backends


class FakeResult:
    def __init__(self) -> None:
        self.modified_count = 1
        self.upserted_id = None
        self.deleted_count = 0


class FakeCursor:
    def __init__(self, docs: list[dict[str, Any]], calls: list[tuple]) -> None:
        self._docs = docs
        self._calls = calls

    def limit(self, limit: int) -> FakeCursor:
        self._calls.append(("limit", limit))
        self._docs = self._docs[:limit]
        return self

    def batch_size(self, batch_size: int) -> FakeCursor:
        self._calls.append(("batch_size", batch_size))
        return self

    def __iter__(self):
        return iter(self._docs)


class FakeCollection:
    """Minimal in-memory pymongo collection recording every call."""

    def __init__(self, name: str, calls: list[tuple]) -> None:
        self.name = name
        self.calls = calls
        self.docs: list[dict[str, Any]] = []

    def _matches(self, doc: dict[str, Any], filters: dict[str, Any]) -> bool:
        return all(doc.get(key) == value for key, value in filters.items())

    def create_index(self, keys: Any, **options: Any) -> None:
        self.calls.append((self.name, "create_index", keys, options))

    def update_one(
        self, filters: dict[str, Any], update: dict[str, Any], upsert: bool = False
    ) -> FakeResult:
        self.calls.append((self.name, "update_one", filters, update, upsert))
        for doc in self.docs:
            if self._matches(doc, filters):
                doc.update(update.get("$set", {}))
                return FakeResult()
        if upsert:
            doc = dict(filters)
            doc.update(update.get("$set", {}))
            self.docs.append(doc)
        return FakeResult()

    def find_one(
        self, filters: dict[str, Any], projection: dict[str, int] | None = None, sort=None
    ) -> dict[str, Any] | None:
        self.calls.append((self.name, "find_one", filters, projection, sort))
        matches = [dict(doc) for doc in self.docs if self._matches(doc, filters)]
        if sort and matches:
            column, direction = sort[0]
            matches.sort(key=lambda doc: doc.get(column), reverse=direction < 0)
        if not matches:
            return None
        doc = matches[0]
        if projection:
            doc = {key: value for key, value in doc.items() if projection.get(key)}
        return doc

    def find(
        self, filters: dict[str, Any], projection: dict[str, int] | None = None
    ) -> FakeCursor:
        self.calls.append((self.name, "find", filters, projection))
        docs = [dict(doc) for doc in self.docs if self._matches(doc, filters)]
        if projection:
            docs = [
                {key: value for key, value in doc.items() if projection.get(key)}
                for doc in docs
            ]
        return FakeCursor(docs, self.calls)

    def count_documents(self, filters: dict[str, Any]) -> int:
        self.calls.append((self.name, "count_documents", filters))
        return sum(1 for doc in self.docs if self._matches(doc, filters))

    def delete_many(self, filters: dict[str, Any]) -> FakeResult:
        self.calls.append((self.name, "delete_many", filters))
        kept = [doc for doc in self.docs if not self._matches(doc, filters)]
        result = FakeResult()
        result.deleted_count = len(self.docs) - len(kept)
        self.docs = kept
        return result


class FakeDatabase:
    def __init__(self, calls: list[tuple]) -> None:
        self.calls = calls
        self.collections: dict[str, FakeCollection] = {}

    def __getitem__(self, name: str) -> FakeCollection:
        return self.collections.setdefault(name, FakeCollection(name, self.calls))


class FakeClient:
    def __init__(self, db: FakeDatabase) -> None:
        self.db = db
        self.closed = False

    def get_database(self) -> FakeDatabase:
        return self.db

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_atlas(monkeypatch):
    """Wire a fake pymongo client; no env credential is ever needed here."""
    monkeypatch.setenv("ATLAS_TIER", "m0")
    monkeypatch.setenv("ATLAS_URI", "mongodb://fake.example/aeropredict")
    reset_backends()
    calls: list[tuple] = []
    db = FakeDatabase(calls)
    client = FakeClient(db)
    monkeypatch.setattr(
        "aeropredict.storage_atlas.pymongo.MongoClient", lambda *args, **kwargs: client
    )
    yield client, db, calls
    reset_backends()


# ── Brief assertions (kept verbatim) ────────────────────────────────────────


def test_missing_atlas_tier_fails(monkeypatch):
    reset_backends()
    monkeypatch.delenv("ATLAS_TIER", raising=False)
    with pytest.raises(ValueError, match="ATLAS_TIER"):
        assert_atlas_tier()


def test_paid_tier_fails(monkeypatch):
    reset_backends()
    monkeypatch.setenv("ATLAS_TIER", "m10")
    with pytest.raises(ValueError, match="m0"):
        assert_atlas_tier()


def test_uri_is_required(monkeypatch):
    reset_backends()
    monkeypatch.delenv("ATLAS_URI", raising=False)
    with pytest.raises(ValueError, match="ATLAS_URI"):
        get_atlas_uri()


# ── Adapter behaviour ───────────────────────────────────────────────────────


def test_constructor_has_no_io_and_exposes_protocol(monkeypatch):
    reset_backends()
    monkeypatch.delenv("ATLAS_URI", raising=False)
    monkeypatch.delenv("ATLAS_TIER", raising=False)

    def fail_client(*args, **kwargs):
        raise AssertionError("no MongoClient may be built in the constructor")

    monkeypatch.setattr("aeropredict.storage_atlas.pymongo.MongoClient", fail_client)
    backend = AtlasBackend()
    assert backend.name == "atlas"
    for method in (
        "write_raw",
        "upsert_entity",
        "write_aggregate",
        "write_feature_row",
        "get_checkpoint",
        "set_checkpoint",
        "get_user_by_email",
        "write_prediction",
        "write_alert",
        "query",
        "count",
        "max",
        "iterate",
        "delete_entity",
        "delete_all",
        "delete_older_than",
    ):
        assert callable(getattr(backend, method))


def test_delete_all_returns_zero_for_owned_state_group_without_connecting(
    fake_atlas, monkeypatch
):
    backend = AtlasBackend()

    def fail_db():
        raise AssertionError("state collections have no whole-collection delete")

    monkeypatch.setattr(backend, "_db", fail_db)
    assert backend.delete_all("users") == 0


def test_delete_all_rejects_unowned_group_before_connecting(fake_atlas, monkeypatch):
    backend = AtlasBackend()

    def fail_db():
        raise AssertionError("no connection for an unowned group")

    monkeypatch.setattr(backend, "_db", fail_db)
    with pytest.raises(ValueError, match="Atlas"):
        backend.delete_all("feature_store")


def test_delete_older_than_has_no_date_bearing_group(fake_atlas):
    backend = AtlasBackend()
    backend.retention_group = "subscriptions"
    assert backend.delete_older_than("2026-10-30") == 0


def test_delete_older_than_rejects_retention_group_before_connecting(fake_atlas, monkeypatch):
    backend = AtlasBackend()
    backend.retention_group = "raw"

    def fail_db():
        raise AssertionError("no connection for an unowned group")

    monkeypatch.setattr(backend, "_db", fail_db)
    with pytest.raises(ValueError, match="Atlas"):
        backend.delete_older_than("2026-10-30")


def test_tier_is_checked_before_first_connection(fake_atlas, monkeypatch):
    client, _, _ = fake_atlas
    monkeypatch.delenv("ATLAS_TIER", raising=False)
    monkeypatch.setenv("ATLAS_URI", "mongodb://fake.example/aeropredict")

    def fail_client(*args, **kwargs):
        raise AssertionError("no connection before validating the tier")

    monkeypatch.setattr("aeropredict.storage_atlas.pymongo.MongoClient", fail_client)
    with pytest.raises(ValueError, match="ATLAS_TIER"):
        AtlasBackend().upsert_entity("users", [{"email": "a@example.com"}], ("email",))
    assert client.closed is False


def test_uri_is_checked_before_first_write(fake_atlas, monkeypatch):
    monkeypatch.delenv("ATLAS_URI", raising=False)

    def fail_client(*args, **kwargs):
        raise AssertionError("no connection before validating the URI")

    monkeypatch.setattr("aeropredict.storage_atlas.pymongo.MongoClient", fail_client)
    with pytest.raises(ValueError, match="ATLAS_URI"):
        AtlasBackend().get_checkpoint("bronze_extract", "2026-11-29")


def test_existing_indexes_are_preserved(fake_atlas):
    _, _, calls = fake_atlas
    AtlasBackend().upsert_entity("users", [{"email": "a@example.com"}], ("email",))
    created = {
        call[0]: (call[2], call[3])
        for call in calls
        if len(call) == 4 and call[1] == "create_index"
    }
    assert created["users"] == ("email", {"unique": True})
    assert created["user_flight_subscriptions"] == (
        [("user_id", 1), ("flight_key", 1)],
        {"unique": True},
    )
    assert created["alerts"] == ("user_id", {})
    assert created["pipeline_checkpoints"] == (
        [("source", 1), ("key", 1)],
        {"unique": True},
    )


def test_entity_writes_use_upsert_and_are_idempotent(fake_atlas):
    _, db, calls = fake_atlas
    backend = AtlasBackend()
    row = {"email": "a@example.com", "user_id": "u1", "password_hash": "h1"}
    first_row = dict(row)
    assert backend.upsert_entity("users", [row], ("email",)) == 1
    row["password_hash"] = "h2"
    assert backend.upsert_entity("users", [row], ("email",)) == 1
    users = db["users"].docs
    assert users == [{"email": "a@example.com", "user_id": "u1", "password_hash": "h2"}]
    writes = [call for call in calls if call[1] == "update_one"]
    assert writes[0] == (
        "users",
        "update_one",
        {"email": "a@example.com"},
        {"$set": first_row},
        True,
    )
    assert all(call[4] is True for call in writes)


def test_checkpoint_roundtrip_uses_upsert(fake_atlas):
    _, _, calls = fake_atlas
    backend = AtlasBackend()
    backend.set_checkpoint("bronze_extract", "2026-11-29", ["LEMD"])
    assert backend.get_checkpoint("bronze_extract", "2026-11-29") == ["LEMD"]
    assert backend.get_checkpoint("bronze_extract", "2026-11-30") is None
    writes = [call for call in calls if call[0] == "pipeline_checkpoints"]
    updates = [call for call in writes if call[1] == "update_one"]
    assert updates[0][2] == {"_id": "bronze_extract:2026-11-29"}
    assert updates[0][4] is True


def test_prediction_and_alert_writes_dedupe_by_natural_key(fake_atlas):
    _, _, calls = fake_atlas
    backend = AtlasBackend()
    prediction = {"request_id": "r1", "model_version": "v1", "predicted_delay_minutes": 3.0}
    alert = {"user_id": "u1", "flight_key": "IB123", "severity": "high", "email_sent": False}
    assert backend.write_prediction(prediction) == 1
    assert backend.write_alert(alert) == 1
    filters = [call[2] for call in calls if call[1] == "update_one"]
    assert {"request_id": "r1"} in filters
    assert {"user_id": "u1", "flight_key": "IB123", "severity": "high"} in filters
    assert all(call[4] is True for call in calls if call[1] == "update_one")


def test_get_user_by_email_reads_users_collection(fake_atlas):
    _, db, calls = fake_atlas
    db["users"].docs.append({"email": "a@example.com", "user_id": "u1"})
    assert AtlasBackend().get_user_by_email("a@example.com")["user_id"] == "u1"
    assert ("users", "find_one", {"email": "a@example.com"}, None, None) in calls


def test_query_count_max_and_iterate_route_to_atlas_collections(fake_atlas):
    _, db, calls = fake_atlas
    db["users"].docs.extend(
        [{"email": "a@example.com", "user_id": "u1"}, {"email": "b@example.com", "user_id": "u2"}]
    )
    backend = AtlasBackend()
    assert backend.query("users", {"email": "a@example.com"}, ("email",), 5) == [
        {"email": "a@example.com"}
    ]
    assert backend.count("users", {"email": "a@example.com"}) == 1
    assert backend.max("users", "user_id", {}) == "u2"
    assert list(backend.iterate("users", {}, 5)) == db["users"].docs
    assert ("find", {"email": "a@example.com"}, {"email": 1}) in [
        call[1:] for call in calls if call[0] == "users"
    ]
    assert ("batch_size", 5) in calls


def test_subscriptions_are_writable_queryable_and_deletable(fake_atlas):
    _, _, calls = fake_atlas
    backend = AtlasBackend()
    row = {
        "user_id": "u1",
        "flight_key": "IB123",
        "flight_number": "IB123",
        "threshold_minutes": 60,
    }
    assert backend.upsert_entity("subscriptions", [row], ("user_id", "flight_key")) == 1
    assert backend.count("subscriptions", {"user_id": "u1"}) == 1
    assert backend.query(
        "subscriptions", {"user_id": "u1"}, ("flight_key",), 10
    ) == [{"flight_key": "IB123"}]
    assert backend.max("subscriptions", "threshold_minutes", {}) == 60
    assert next(iter(backend.iterate("subscriptions", {}, 5)))["user_id"] == "u1"
    assert backend.delete_entity(
        "subscriptions", {"user_id": "u1", "flight_key": "IB123"}
    ) == 1
    assert backend.count("subscriptions", {}) == 0
    with pytest.raises(ValueError, match="filters must not be empty"):
        backend.delete_entity("subscriptions", {})
    created = {
        call[0]: (call[2], call[3])
        for call in calls
        if len(call) == 4 and call[1] == "create_index"
    }
    assert created["user_flight_subscriptions"] == (
        [("user_id", 1), ("flight_key", 1)],
        {"unique": True},
    )


def test_delete_rejects_unowned_group_before_connecting(fake_atlas, monkeypatch):
    backend = AtlasBackend()

    def fail_db():
        raise AssertionError("no connection for an unowned group")

    monkeypatch.setattr(backend, "_db", fail_db)
    with pytest.raises(ValueError, match="subscriptions"):
        backend.delete_entity("raw", {"flight_date": "2026-11-29"})


def test_writes_to_unrouted_groups_are_rejected_before_connecting(fake_atlas, monkeypatch):
    backend = AtlasBackend()

    def fail_db():
        raise AssertionError("no connection for an unrouted group")

    monkeypatch.setattr(backend, "_db", fail_db)
    rows = [{"flight_date": "2026-11-29"}]
    for call in (
        lambda: backend.write_raw("raw", rows, ("flight_date",)),
        lambda: backend.write_raw("ops", rows, ("flight_date",)),
        lambda: backend.write_aggregate("derived", rows, ("flight_date",)),
        lambda: backend.write_feature_row("feature_store", rows, ("flight_date",)),
        lambda: backend.upsert_entity("raw", rows, ("flight_date",)),
        lambda: backend.delete_entity("raw", {"flight_date": "2026-11-29"}),
    ):
        with pytest.raises(ValueError, match="Atlas"):
            call()


def test_close_releases_client(fake_atlas):
    client, _, _ = fake_atlas
    backend = AtlasBackend()
    backend.count("users", {})
    backend.close()
    assert client.closed is True


# ── Factory wiring ──────────────────────────────────────────────────────────


def test_factory_returns_real_atlas_adapter(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "users:atlas")
    reset_backends()
    backend = get_storage_backend("users")
    assert type(backend) is AtlasBackend
    assert storage_factory.AtlasBackend is AtlasBackend
    assert backend.name == "atlas"
    reset_backends()


def test_factory_keeps_medallion_and_other_placeholders(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "medallion")
    reset_backends()
    assert type(get_storage_backend("raw")).__name__ == "MedallionBackend"
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:turso,derived:motherduck,feature_store:neon")
    reset_backends()
    assert get_storage_backend("raw").name == "turso"
    assert get_storage_backend("derived").name == "motherduck"
    assert get_storage_backend("feature_store").name == "neon"
    reset_backends()
