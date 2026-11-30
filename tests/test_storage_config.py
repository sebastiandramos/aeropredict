import pytest

from aeropredict.storage_config import (
    backend_for,
    get_free_routes,
    get_storage_mode,
    validate_routes,
)


def test_default_mode_is_medallion(monkeypatch):
    monkeypatch.delenv("DATA_BACKEND", raising=False)
    assert get_storage_mode() == "medallion"

def test_valid_mode_is_returned(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "free")
    assert get_storage_mode() == "free"

def test_invalid_mode_fails(monkeypatch):
    monkeypatch.setenv("DATA_BACKEND", "bogus")
    with pytest.raises(ValueError, match="DATA_BACKEND"):
        get_storage_mode()

def test_free_routes_default_map(monkeypatch):
    monkeypatch.delenv("FREE_ROUTES", raising=False)
    assert get_free_routes() == {
        "raw": "turso", "ops": "turso", "derived": "motherduck",
        "feature_store": "turso", "users": "atlas", "alerts": "atlas",
        "predictions": "atlas", "checkpoints": "atlas", "subscriptions": "atlas",
    }
    assert len(get_free_routes()) == 9

def test_duplicate_owner_is_rejected():
    with pytest.raises(ValueError, match="duplicad"):
        validate_routes([("raw", "turso"), ("raw", "atlas")])

def test_backend_for_group(monkeypatch):
    monkeypatch.delenv("FREE_ROUTES", raising=False)
    assert backend_for("checkpoints") == "atlas"


def test_backend_for_subscriptions(monkeypatch):
    monkeypatch.delenv("FREE_ROUTES", raising=False)
    assert backend_for("subscriptions") == "atlas"
