"""Task 10: API and app persistence must route storage through the factory.

The three assertions from the brief are preserved verbatim. ``RecordingBackend``
is a local double (the brief marks it as illustrative) that keeps
``users_written``; medallion helpers are neutralised in free-mode tests so a
red run fails on routing, not on an unreachable Mongo/Postgres service.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg2
import pytest
from fastapi.testclient import TestClient

from aeropredict.api import server
from aeropredict.api.server import app
from aeropredict.app import persistence
from aeropredict.app.persistence import create_user
from aeropredict.storage_factory import reset_backends


class RecordingBackend:
    """Minimal StorageBackend double that records writes per group."""

    def __init__(self) -> None:
        self.users: list[dict[str, Any]] = []
        self.subscriptions: list[dict[str, Any]] = []
        self.alerts: list[dict[str, Any]] = []
        self.predictions: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.users_written = 0

    def _store(self, group: str) -> list[dict[str, Any]]:
        stores = {
            "users": self.users,
            "subscriptions": self.subscriptions,
            "alerts": self.alerts,
            "predictions": self.predictions,
        }
        if group not in stores:
            raise ValueError(f"unexpected group {group!r}")
        return stores[group]

    def upsert_entity(
        self, group: str, rows: list[dict], key_fields: tuple[str, ...]
    ) -> int:
        self.calls.append(group)
        store = self._store(group)
        for row in rows:
            keys = {field: row[field] for field in key_fields}
            existing = next(
                (item for item in store if all(item.get(k) == v for k, v in keys.items())),
                None,
            )
            if existing is None:
                store.append(dict(row))
            else:
                existing.update(row)
            if group == "users":
                self.users_written += 1
        return len(rows)

    def get_user_by_email(self, email: str) -> dict | None:
        self.calls.append("get_user_by_email")
        return next((dict(user) for user in self.users if user.get("email") == email), None)

    def write_prediction(self, row: dict) -> int:
        self.predictions.append(dict(row))
        return 1

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        self.calls.append(f"query:{group}")
        rows = [
            row
            for row in self._store(group)
            if all(row.get(key) == value for key, value in filters.items())
        ]
        return [
            {column: row.get(column) for column in columns} if columns else dict(row)
            for row in rows[:limit]
        ]

    def max(self, group: str, column: str, filters: dict) -> object | None:
        self.calls.append(f"max:{group}")
        return max(
            (row.get(column) for row in self._store(group) if row.get(column) is not None),
            default=None,
        )

    def delete_entity(self, group: str, filters: dict) -> int:
        self.calls.append(f"delete:{group}")
        store = self._store(group)
        kept = [
            row for row in store if not all(row.get(key) == value for key, value in filters.items())
        ]
        deleted = len(store) - len(kept)
        store[:] = kept
        return deleted


class _InsertOnlyCollection:
    """Collection minimal para la rama medallion de ``create_user``."""

    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    def insert_one(self, doc: dict[str, Any]) -> None:
        self.docs.append(dict(doc))


class _FakeTwoStage:
    """Artefacto local falso para probar el lifespan sin MLflow."""

    version = "test"
    threshold = 0.5


def _reject(message: str):
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(message)

    return fail


@pytest.fixture(autouse=True)
def _clean_backends() -> Iterator[None]:
    """Un backend cacheado bajo otro modo no debe filtrarse al siguiente test."""
    reset_backends()
    yield
    reset_backends()


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch) -> RecordingBackend:
    """Factory en memoria que devuelve siempre el mismo doble."""
    backend = RecordingBackend()

    def make_backend(group: str) -> RecordingBackend:
        backend.calls.append(f"factory:{group}")
        return backend

    monkeypatch.setattr("aeropredict.storage_factory.get_storage_backend", make_backend)
    return backend


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """TestClient mínimo sin lifespan: el contrato HTTP no carga modelos."""
    monkeypatch.setattr(app.state, "model", object(), raising=False)
    monkeypatch.setattr(app.state, "model_version", "test-version", raising=False)
    return TestClient(app)


def test_create_user_uses_atlas_route_in_free_mode(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    monkeypatch.setattr(
        "aeropredict.app.persistence._get_users_collection",
        _reject("medallion users path must not run in free mode"),
    )
    sink = RecordingBackend()
    monkeypatch.setattr("aeropredict.storage_factory.get_storage_backend", lambda g: sink)
    assert create_user("a@example.com", "hash") is not None
    assert sink.users_written == 1


def test_http_contract_is_unchanged(client):
    assert client.get("/health").status_code == 200


def test_predict_does_not_call_mlflow(monkeypatch, client):
    def fail(*args, **kwargs):
        raise AssertionError("MLflow must not be called")

    monkeypatch.setattr("aeropredict.api.predict.mlflow", None, raising=False)
    monkeypatch.setattr("aeropredict.api.predict.get_mlflow_model", fail, raising=False)
    assert client.post("/predict/delay", json={}).status_code in (400, 422)


def test_user_crud_routes_through_factory_in_free_mode(
    monkeypatch: pytest.MonkeyPatch, sink: RecordingBackend
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    monkeypatch.setattr(
        persistence, "_get_users_collection", _reject("medallion users path in free mode")
    )

    user = create_user("b@example.com", "hash")
    assert user is not None
    assert persistence.get_user_by_email("b@example.com")["user_id"] == user["user_id"]
    assert persistence.get_user_by_id(user["user_id"])["email"] == "b@example.com"
    updated = persistence.update_user(user["user_id"], password_hash="new-hash")
    assert updated is not None and updated["password_hash"] == "new-hash"
    assert "factory:users" in sink.calls
    assert sink.users_written >= 2


def test_alert_crud_routes_through_factory_in_free_mode(
    monkeypatch: pytest.MonkeyPatch, sink: RecordingBackend
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    monkeypatch.setattr(persistence, "_get_conn", _reject("medallion Postgres in free mode"))

    alert_id = persistence.insert_alert("u1", "fk1", "alta", 12.5, {"weather": True})
    assert isinstance(alert_id, int)
    assert sink.alerts[0]["id"] == alert_id
    assert persistence.list_alerts("u1") == sink.alerts
    marked = persistence.mark_alert_read(alert_id, "u1")
    assert marked is not None and marked["read"] is True
    assert "factory:alerts" in sink.calls


def test_prediction_archive_uses_factory_in_free_mode(
    monkeypatch: pytest.MonkeyPatch, sink: RecordingBackend
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    monkeypatch.setattr(psycopg2, "connect", _reject("medallion Postgres in free mode"))

    server._log_prediction_to_db(
        request_id="req-1",
        model_version="two-stage-test",
        flight_features={"hour_of_day": 1},
        predicted_delay_minutes=12.5,
        predicted_eta="2026-11-29T10:00:00+00:00",
    )

    assert len(sink.predictions) == 1
    assert sink.predictions[0]["request_id"] == "req-1"
    assert sink.predictions[0]["predicted_delay_minutes"] == 12.5


def test_subscription_crud_routes_through_factory_in_free_mode(
    monkeypatch: pytest.MonkeyPatch, sink: RecordingBackend
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    monkeypatch.setattr(
        persistence,
        "_get_subscriptions_collection",
        _reject("medallion subscriptions path in free mode"),
    )

    created = persistence.create_subscription(
        user_id="u1",
        flight_key="IB123",
        flight_number="IB123",
        from_airport="LEMD",
        to_airport="LEBL",
        schedule_local="2026-11-29T10:00:00",
        threshold_minutes=30,
        email="ana@example.com",
    )
    assert created["user_id"] == "u1"
    assert persistence.get_subscription("u1", "IB123")["flight_number"] == "IB123"
    assert persistence.list_subscriptions("u1") == [created]
    assert persistence.get_subscription("u2", "IB123") is None

    original_created_at = created["created_at"]
    updated = persistence.create_subscription(
        user_id="u1",
        flight_key="IB123",
        flight_number="IB123",
        from_airport="LEMD",
        to_airport="LEBL",
        schedule_local="2026-11-29T10:00:00",
        threshold_minutes=15,
        email="ana@example.com",
    )
    assert updated["created_at"] == original_created_at
    assert updated["threshold_minutes"] == 15
    assert len(sink.subscriptions) == 1

    assert persistence.delete_subscription("u1", "IB123") is True
    assert persistence.delete_subscription("u1", "IB123") is False
    assert "factory:subscriptions" in sink.calls
    assert "delete:subscriptions" in sink.calls


def test_subscription_http_routes_through_factory_in_free_mode(
    monkeypatch: pytest.MonkeyPatch, sink: RecordingBackend, client: TestClient
) -> None:
    from aeropredict.auth import create_token

    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("JWT_SECRET", "test-secret-for-aeropredict-tests")
    reset_backends()
    monkeypatch.setattr(
        persistence,
        "_get_subscriptions_collection",
        _reject("medallion subscriptions path in free mode"),
    )
    headers = {"Authorization": f"Bearer {create_token('web-user')}"}
    body = {
        "flight_key": "IB1234-2026-09-01",
        "flight_number": "IB1234",
        "from_airport": "LEMD",
        "to_airport": "LEBL",
        "schedule_local": "2026-09-01T10:00:00",
        "threshold_minutes": 60,
    }

    created = client.post("/alerts/subscriptions", json=body, headers=headers)
    assert created.status_code == 201
    assert created.json()["user_id"] == "web-user"
    assert sink.subscriptions[0]["flight_key"] == body["flight_key"]

    listed = client.get("/alerts/subscriptions", headers=headers)
    assert listed.status_code == 200
    assert [row["flight_key"] for row in listed.json()] == [body["flight_key"]]

    deleted = client.delete(f"/alerts/subscriptions/{body['flight_key']}", headers=headers)
    assert deleted.status_code == 204
    assert sink.subscriptions == []


def test_free_mode_lifespan_does_not_call_mlflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    monkeypatch.setattr(server.mlflow, "set_tracking_uri", _reject("MLflow set_tracking_uri"))
    monkeypatch.setattr(server.mlflow.pyfunc, "load_model", _reject("MLflow load_model"))
    monkeypatch.setattr(server, "_load_two_stage_artifact", lambda: _FakeTwoStage())

    names = ("model", "model_version", "two_stage_model", "model_source")
    previous = {name: getattr(app.state, name, None) for name in names}
    try:
        with TestClient(app) as lifespan_client:
            assert lifespan_client.get("/health").status_code == 200
    finally:
        for name, value in previous.items():
            setattr(app.state, name, value)


def test_medallion_create_user_keeps_mongo_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATA_BACKEND", raising=False)
    reset_backends()
    collection = _InsertOnlyCollection()
    monkeypatch.setattr(persistence, "_get_users_collection", lambda: collection)
    monkeypatch.setattr(
        "aeropredict.storage_factory.get_storage_backend",
        _reject("factory must not be used in medallion mode"),
    )

    user = create_user("c@example.com", "hash")
    assert user is not None
    assert len(collection.docs) == 1
    assert collection.docs[0]["email"] == "c@example.com"
