"""Task 9: collectors and the alert cron must route storage through the factory.

FakeSink / run_check_alerts_for_test are minimal local doubles: the brief's
illustrative helpers are not production contracts, but the exact assertion
``assert "checkpoints" in calls`` is preserved verbatim.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from aeropredict.storage_factory import reset_backends

_SCRIPTS = Path("scripts")


def _load_script(name: str) -> Any:
    """Load a script as a standalone module, like the existing collector tests."""
    path = _SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"routing_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeSink:
    """Minimal StorageBackend double: records groups and written rows."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.checkpoints: dict[tuple[str, str], object] = {}

    def _store(self, group: str, rows: list[dict[str, Any]], key_fields: tuple[str, ...]) -> int:
        self.rows.setdefault(group, []).extend(rows)
        return len(rows)

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        return self._store(group, rows, key_fields)

    def get_checkpoint(self, source: str, key: str) -> object | None:
        return self.checkpoints.get((source, key))

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        self.checkpoints[(source, key)] = value

    def get_user_by_email(self, email: str) -> dict | None:
        return None

    def write_prediction(self, row: dict) -> int:
        return self._store("predictions", [row], ("request_id",))

    def write_alert(self, row: dict) -> int:
        return self._store("alerts", [row], ("user_id", "flight_key"))

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        rows = self.rows.get(group, [])
        return [
            {key: row.get(key) for key in columns} if columns else dict(row)
            for row in rows[:limit]
        ]

    def count(self, group: str, filters: dict) -> int:
        return len(self.rows.get(group, []))

    def max(self, group: str, column: str, filters: dict) -> object | None:
        return max((row.get(column) for row in self.rows.get(group, [])), default=None)

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        return iter([dict(row) for row in self.rows.get(group, [])])

    def delete_entity(self, group: str, filters: dict) -> int:
        rows = self.rows.get(group, [])
        kept = [
            row for row in rows if not all(row.get(key) == value for key, value in filters.items())
        ]
        deleted = len(rows) - len(kept)
        self.rows[group] = kept
        return deleted


@pytest.fixture(autouse=True)
def _clean_factory() -> Iterator[None]:
    """A factory cache loaded under one mode must not leak into the next test."""
    reset_backends()
    yield
    reset_backends()


def _fake_factory(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> dict[str, FakeSink]:
    sinks: dict[str, FakeSink] = {}

    def make_backend(group: str) -> FakeSink:
        calls.append(group)
        return sinks.setdefault(group, FakeSink())

    monkeypatch.setattr("aeropredict.storage_factory.get_storage_backend", make_backend)
    return sinks


class _FakeModel:
    """Modelo mínimo: ``predict`` devuelve un retraso fijo."""

    def __init__(self, delay: float = 0.0) -> None:
        self._delay = delay

    def predict(self, df: Any) -> list[float]:
        return [self._delay]


def run_check_alerts_for_test() -> None:
    """Run the alert cron without MLflow, Mongo or Postgres."""
    module = _load_script("check_alerts")
    # Medallion helper is neutralised so the pre-fix run fails on the routing
    # assertion alone (no live persistence is reachable in the test harness).
    module._list_all_subscriptions = lambda: []
    module.check_alerts(model=_FakeModel())


def test_check_alerts_uses_checkpoint_route(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    calls = []
    monkeypatch.setattr("aeropredict.storage_factory.get_storage_backend",
                        lambda group: calls.append(group) or FakeSink())
    run_check_alerts_for_test()
    assert "checkpoints" in calls


def test_check_alerts_routes_app_state_groups_in_free_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)
    subscriptions_sink = sinks.setdefault("subscriptions", FakeSink())
    subscriptions_sink.rows["subscriptions"] = [{
        "user_id": "u1",
        "flight_key": "IB1234-2026-11-29",
        "flight_number": "IB1234",
        "from_airport": "LEMD",
        "to_airport": "LEBL",
        "schedule_local": "2026-11-29T10:00:00",
        "threshold_minutes": 30,
        "email": None,
    }]
    sinks.setdefault("users", FakeSink()).rows["users"] = [
        {"user_id": "u1", "email": "u1@example.com"}
    ]

    module = _load_script("check_alerts")
    monkeypatch.setattr(module, "send_alert_email", lambda *a, **k: False)

    stats = module.check_alerts(model=_FakeModel(45.0))

    assert stats["alerts_written"] == 1
    assert {"users", "subscriptions", "predictions", "alerts", "checkpoints"}.issubset(calls)
    assert sinks["alerts"].rows["alerts"]
    assert sinks["predictions"].rows["predictions"]
    assert sinks["checkpoints"].checkpoints


def test_free_alert_row_matches_alert_response(monkeypatch: pytest.MonkeyPatch) -> None:
    from aeropredict.api.models import AlertResponse

    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)
    _seed_free_subscription(sinks)

    module = _load_script("check_alerts")
    monkeypatch.setattr(module, "send_alert_email", lambda *a, **k: False)

    module.check_alerts(model=_FakeModel(45.0))

    row = sinks["alerts"].rows["alerts"][0]
    assert isinstance(row["id"], int)
    assert "alert_id" not in row
    AlertResponse(**row)


def _seed_free_subscription(sinks: dict[str, FakeSink]) -> None:
    """Seeds one alertable subscription through the routed ``subscriptions`` backend."""
    sinks.setdefault("subscriptions", FakeSink()).rows["subscriptions"] = [{
        "user_id": "u1",
        "flight_key": "IB1234-2026-11-29",
        "flight_number": "IB1234",
        "from_airport": "LEMD",
        "to_airport": "LEBL",
        "schedule_local": "2026-11-29T10:00:00",
        "threshold_minutes": 30,
        "email": None,
    }]
    sinks.setdefault("users", FakeSink()).rows["users"] = [
        {"user_id": "u1", "email": "u1@example.com"}
    ]


def test_check_alerts_dry_run_does_not_mark_checkpoint_in_free_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)
    _seed_free_subscription(sinks)

    module = _load_script("check_alerts")
    monkeypatch.setattr(module, "send_alert_email", lambda *a, **k: False)
    monkeypatch.setattr(
        module,
        "_free_mark_run",
        lambda *a, **k: pytest.fail("dry-run must not write the cron checkpoint"),
    )
    monkeypatch.setattr(
        "aeropredict.app.persistence.insert_alert",
        lambda **k: pytest.fail("medallion alert writer must not run in free mode"),
    )

    stats = module.check_alerts(dry_run=True, model=_FakeModel(45.0))

    assert stats["alerts_written"] == 0
    assert not sinks["checkpoints"].checkpoints
    assert not sinks.get("alerts") or not sinks["alerts"].rows.get("alerts")
    assert not sinks.get("predictions") or not sinks["predictions"].rows.get("predictions")


def test_check_alerts_dry_run_without_subscriptions_does_not_mark_checkpoint_in_free_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)

    module = _load_script("check_alerts")
    monkeypatch.setattr(
        module,
        "_free_mark_run",
        lambda *a, **k: pytest.fail("dry-run must not write the cron checkpoint"),
    )

    stats = module.check_alerts(dry_run=True, model=_FakeModel())

    assert stats["subscriptions"] == 0
    assert not sinks["checkpoints"].checkpoints


def test_collect_metar_uses_ops_route_in_free_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_BACKEND", "free")
    reset_backends()
    calls: list[str] = []
    sinks = _fake_factory(monkeypatch, calls)

    module = _load_script("collect_metar")
    monkeypatch.setattr(module, "_select_codes", lambda airport: ["LEMD"])
    monkeypatch.setattr(module, "_ingestion_key", lambda: "2026-11-29T10:00:00+00:00")

    class _Adapter:
        def get_metars(self, codes: list[str], hours: int) -> dict[str, Any]:
            return {"count": 1, "errors": 0, "raw": [{"icaoId": "LEMD"}]}

    monkeypatch.setattr(module, "MetarAWCAdapter", _Adapter)
    monkeypatch.setattr(
        module,
        "write_raw_csv",
        lambda *a, **k: pytest.fail("medallion writer must not run in free mode"),
    )
    monkeypatch.setattr(
        module,
        "table_row_exists",
        lambda *a, **k: pytest.fail("medallion dedup must not run in free mode"),
    )

    stats = module.collect_metar(delta_root="data/raw")
    assert stats["metar_written"] == 1
    assert "ops" in calls
    assert sinks["ops"].rows["ops"]
