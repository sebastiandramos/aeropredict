"""TDD tests for free-backend R2 backup and restore (Task 12).

Every double is in memory: no R2 credentials, Mongo, Postgres or Delta are used.
The two assertions fixed by the brief are kept verbatim. Group ownership comes
from the canonical ``FREE_ROUTES`` map and is read through the storage factory.
"""

from __future__ import annotations

import gzip
import json
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from aeropredict import storage_factory  # noqa: E402
from aeropredict.storage_config import get_free_routes  # noqa: E402
from aeropredict.storage_factory import reset_backends  # noqa: E402
from scripts import backup_free_backends, restore_free_backends  # noqa: E402
from scripts.backup_free_backends import backup_backends  # noqa: E402


class MemoryBackend:
    """In-memory substitute for a routed ``StorageBackend`` (read path only)."""

    def __init__(self, group: str) -> None:
        self.group = group
        self.rows = [{"pk": f"{group}-1"}, {"pk": f"{group}-2"}]
        self.iterate_calls: list[tuple[str, dict, int]] = []

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        self.iterate_calls.append((group, dict(filters), batch_size))
        yield from self.rows


class FakeR2:
    """Minimal S3-like store capturing keys, payloads and headers."""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.objects: dict[str, bytes] = {}
        self.headers: list[dict[str, str]] = []
        self.deleted: list[str] = []

    def upload(self, key: str, data: bytes, headers: dict[str, str]) -> None:
        self.keys.append(key)
        self.objects[key] = bytes(data)
        self.headers.append(dict(headers))

    def list(self, prefix: str) -> list[str]:
        return [key for key in self.keys if key.startswith(prefix)]

    def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.keys.remove(key)
        self.objects.pop(key, None)


@pytest.fixture(autouse=True)
def offline_backends(monkeypatch):
    """Patch the factory and R2 seams; reset the factory cache on both sides."""
    monkeypatch.setenv("DATA_BACKEND", "free")
    monkeypatch.delenv("FREE_ROUTES", raising=False)
    reset_backends()
    routes = get_free_routes()
    backends = {group: MemoryBackend(group) for group in routes}
    monkeypatch.setattr(
        storage_factory,
        "get_storage_backend",
        lambda group: backends[group],
    )
    r2 = FakeR2()
    monkeypatch.setattr(backup_free_backends, "list_keys", r2.list)
    monkeypatch.setattr(backup_free_backends, "delete_key", r2.delete)
    monkeypatch.setattr(restore_free_backends, "download", lambda key: r2.objects[key])
    try:
        yield SimpleNamespace(r2=r2, backends=backends, routes=routes)
    finally:
        reset_backends()


def test_backup_creates_one_key_per_backend(monkeypatch):
    sink = FakeR2()
    monkeypatch.setattr("scripts.backup_free_backends.upload", sink.upload)
    assert len(backup_backends("r2://test")) == 4


def test_backup_uses_bucket_lock_header(monkeypatch):
    headers = []
    monkeypatch.setattr("scripts.backup_free_backends.upload", lambda k, d, h: headers.append(h))
    backup_backends("r2://test")
    assert any(h.get("x-amz-object-lock-mode") == "COMPLIANCE" for h in headers)


def test_backup_keys_are_dated_gzipped_and_read_through_factory(monkeypatch, offline_backends):
    sink = offline_backends.r2
    monkeypatch.setattr(backup_free_backends, "upload", sink.upload)

    keys = backup_backends("r2://test")

    assert len(keys) == 4
    today = date.today().isoformat()
    assert all(today in key and key.endswith(".json.gz") for key in keys)
    assert {key.split("/")[1] for key in keys} == set(backup_free_backends.BACKENDS)

    for backend in backup_free_backends.BACKENDS:
        key = next(item for item in keys if f"/{backend}/" in item)
        text = gzip.decompress(sink.objects[key]).decode("utf-8")
        entries = [json.loads(line) for line in text.splitlines() if line.strip()]
        owned = sorted(
            group for group, owner in offline_backends.routes.items() if owner == backend
        )
        assert {entry["group"] for entry in entries} == set(owned)
        for group in owned:
            assert [call[0] for call in offline_backends.backends[group].iterate_calls] == [group]

    assert sum(len(backend.iterate_calls) for backend in offline_backends.backends.values()) == len(
        offline_backends.routes
    )


def test_backup_keeps_only_last_seven_keys_per_backend(monkeypatch, offline_backends):
    sink = offline_backends.r2
    monkeypatch.setattr(backup_free_backends, "upload", sink.upload)
    for backend in backup_free_backends.BACKENDS:
        for day in range(1, 11):
            key = f"test/{backend}/2026-11-{day:02d}T00-00-00-000000Z.json.gz"
            sink.keys.append(key)
            sink.objects[key] = b"old"

    keys = backup_backends("r2://test")

    assert len(keys) == 4
    for backend in backup_free_backends.BACKENDS:
        kept = sorted(sink.list(f"test/{backend}/"))
        newest = keys[backup_free_backends.BACKENDS.index(backend)]
        assert len(kept) == 7
        assert newest in kept
        assert f"test/{backend}/2026-11-01T00-00-00-000000Z.json.gz" in sink.deleted


def test_backup_includes_neon_without_routed_groups(monkeypatch, offline_backends):
    monkeypatch.setenv("FREE_ROUTES", "users:atlas,alerts:atlas")
    monkeypatch.setattr(backup_free_backends, "upload", offline_backends.r2.upload)

    keys = backup_backends("r2://test")

    assert len(keys) == 4
    neon_key = next(key for key in keys if "/neon/" in key)
    assert gzip.decompress(offline_backends.r2.objects[neon_key]) == b""


def test_backup_rejects_unsupported_route_owner(monkeypatch, offline_backends):
    monkeypatch.setenv("FREE_ROUTES", "raw:bogus")
    monkeypatch.setattr(backup_free_backends, "upload", offline_backends.r2.upload)

    with pytest.raises(ValueError, match="bogus"):
        backup_backends("r2://test")
    assert offline_backends.r2.keys == []


def test_restore_writes_only_to_local_temporary_destination(
    monkeypatch, tmp_path, offline_backends
):
    sink = offline_backends.r2
    monkeypatch.setattr(backup_free_backends, "upload", sink.upload)
    key = next(k for k in backup_backends("r2://test") if "/atlas/" in k)
    before = {
        group: list(backend.rows) for group, backend in offline_backends.backends.items()
    }

    assert restore_free_backends.restore_backup(key, str(tmp_path)) is None

    assert {
        group: list(backend.rows) for group, backend in offline_backends.backends.items()
    } == before
    restored_dirs = list(tmp_path.iterdir())
    assert len(restored_dirs) == 1
    assert restored_dirs[0].is_dir()
    files = sorted(restored_dirs[0].glob("*.jsonl"))
    groups = {path.stem for path in files}
    assert groups == {"users", "alerts", "subscriptions", "predictions", "checkpoints"}
    entries = [
        json.loads(line)
        for path in files
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert {entry["pk"] for entry in entries} == {
        f"{group}-{index}" for group in groups for index in (1, 2)
    }
    assert all(
        path.resolve().is_relative_to(tmp_path.resolve())
        for path in tmp_path.rglob("*")
    )


def test_restore_uri_destination_stays_under_temporary_root(monkeypatch, tmp_path):
    monkeypatch.setattr(restore_free_backends.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(
        restore_free_backends,
        "download",
        lambda key: gzip.compress(b'{"group": "raw", "row": {"pk": "r1"}}\n'),
    )

    restore_free_backends.restore_backup(
        "test/turso/2026-11-29T00-00-00-000000Z.json.gz", "r2://restore-target"
    )

    assert any("restore-target" in path.name for path in tmp_path.rglob("*") if path.is_dir())
    files = list(tmp_path.rglob("*.jsonl"))
    assert [path.name for path in files] == ["raw.jsonl"]
    assert json.loads(files[0].read_text(encoding="utf-8").strip()) == {"pk": "r1"}
    assert all(path.resolve().is_relative_to(tmp_path.resolve()) for path in tmp_path.rglob("*"))
