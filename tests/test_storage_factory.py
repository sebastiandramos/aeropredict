"""Tests for the storage backend factory and its instance cache."""

import pytest

from aeropredict import storage_factory
from aeropredict.storage_factory import (
    StorageBackend,
    TursoBackend,
    close_all,
    get_storage_backend,
    reset_backends,
)
from aeropredict.storage_turso import TursoBackend as RealTursoBackend


class FakeBackend:
    def __init__(self, name):
        self.name = name
        self.closed = False

    def close(self):
        self.closed = True


def test_medallion_mode_returns_medallion_backend(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "medallion")
    reset_backends()
    assert type(get_storage_backend("raw")).__name__ == "MedallionBackend"


def test_free_mode_uses_route(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:atlas")
    reset_backends()
    assert get_storage_backend("raw").name == "atlas"


def test_unknown_backend_fails(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:bogus")
    reset_backends()
    with pytest.raises(ValueError, match="backend"):
        get_storage_backend("raw")


def test_backend_is_cached_per_backend_and_group(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:atlas,ops:atlas")
    reset_backends()
    raw = get_storage_backend("raw")
    assert get_storage_backend("raw") is raw
    assert get_storage_backend("ops") is not raw


def test_close_all_closes_and_evicts_cached_backends(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:atlas")
    made = []

    def make_fake():
        fake = FakeBackend("atlas")
        made.append(fake)
        return fake

    monkeypatch.setattr(storage_factory, "AtlasBackend", make_fake)
    reset_backends()
    first = get_storage_backend("raw")
    assert first is made[0]
    close_all()
    assert first.closed is True
    second = get_storage_backend("raw")
    assert second is not first
    assert second.closed is False


def test_protocol_exposes_delete_entity():
    assert callable(StorageBackend.delete_entity)
    backend = TursoBackend()
    assert callable(backend.delete_entity)
    # The real adapter validates ownership before touching a connection.
    with pytest.raises(ValueError, match="turso"):
        backend.delete_entity("users", {"user_id": "u1"})


def test_protocol_exposes_delete_older_than():
    assert callable(StorageBackend.delete_older_than)
    backend = TursoBackend()
    assert callable(backend.delete_older_than)
    assert type(backend) is RealTursoBackend
    assert backend.delete_older_than.__func__ is RealTursoBackend.delete_older_than


def test_protocol_exposes_delete_all():
    assert callable(StorageBackend.delete_all)
    backend = TursoBackend()
    assert callable(backend.delete_all)
    assert type(backend) is RealTursoBackend
    assert backend.delete_all.__func__ is RealTursoBackend.delete_all
    # The real adapter validates ownership before touching a connection.
    with pytest.raises(ValueError, match="turso"):
        backend.delete_all("users")


def test_free_factory_delegates_delete_all(monkeypatch):
    calls: list[str] = []

    class FakeTurso:
        retention_group: str | None = None

        def delete_all(self, group: str) -> int:
            calls.append(group)
            return 4

    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "feature_store:turso")
    monkeypatch.setattr(storage_factory, "TursoBackend", FakeTurso)
    reset_backends()

    backend = get_storage_backend("feature_store")
    assert backend.delete_all("feature_store") == 4
    assert calls == ["feature_store"]
    reset_backends()


def test_free_factory_returns_real_turso_backend_for_routed_groups(monkeypatch):
    assert TursoBackend is RealTursoBackend
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "raw:turso,ops:turso")
    reset_backends()

    for group in ("raw", "ops"):
        backend = get_storage_backend(group)
        assert type(backend) is RealTursoBackend
        assert backend.retention_group == group
        assert backend.delete_older_than.__func__ is RealTursoBackend.delete_older_than

    reset_backends()


def test_free_factory_binds_group_for_retention(monkeypatch):
    calls: list[tuple[str, str]] = []

    class FakeAtlas:
        retention_group: str | None = None

        def delete_older_than(self, cutoff: str) -> int:
            calls.append((self.retention_group or "", cutoff))
            return 3

    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "ops:atlas")
    monkeypatch.setattr(storage_factory, "AtlasBackend", FakeAtlas)
    reset_backends()

    backend = get_storage_backend("ops")
    assert backend.retention_group == "ops"
    assert backend.delete_older_than("2026-11-22") == 3
    assert calls == [("ops", "2026-11-22")]
    reset_backends()


def test_free_factory_delegates_delete_entity(monkeypatch):
    calls: list[tuple] = []

    class FakeAtlas:
        def delete_entity(self, group: str, filters: dict) -> int:
            calls.append((group, filters))
            return 2

    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.setenv("FREE_ROUTES", "subscriptions:atlas")
    monkeypatch.setattr(storage_factory, "AtlasBackend", FakeAtlas)
    reset_backends()

    backend = get_storage_backend("subscriptions")
    assert backend.delete_entity("subscriptions", {"user_id": "u1"}) == 2
    assert calls == [("subscriptions", {"user_id": "u1"})]
    reset_backends()


def test_medallion_mode_needs_no_free_credentials(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "medallion")
    for name in (
        "ATLAS_URI",
        "ATLAS_TIER",
        "TURSO_DATABASE_URL",
        "TURSO_AUTH_TOKEN",
        "MOTHERDUCK_TOKEN",
        "NEON_DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_backends()
    assert type(get_storage_backend("any_group")).__name__ == "MedallionBackend"
