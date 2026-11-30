"""Storage backend protocol and factory.

Callers obtain a backend with :func:`get_storage_backend` and never import a
concrete adapter. ``medallion`` keeps the current pipeline behaviour; ``free``
resolves the owner of each table group from ``FREE_ROUTES`` (see
:mod:`aeropredict.storage_config`). Concrete adapters are wired in lazily so
that importing this module never loads a pymongo, libSQL, MotherDuck or Neon
client. Atlas, Turso, MotherDuck and Neon use their real adapters.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from typing import Protocol

from aeropredict.storage_config import backend_for, get_storage_mode
from aeropredict.storage_medallion import MedallionBackend


class StorageBackend(Protocol):
    """Common contract implemented by every storage backend.

    ``retention_group`` is bound by the factory to the group used to resolve the
    instance, so a backend prunes only the date-bearing tables it owns.
    """

    retention_group: str | None

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int: ...

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int: ...

    def delete_entity(self, group: str, filters: dict) -> int: ...

    def delete_all(self, group: str) -> int: ...

    def delete_older_than(self, cutoff: str) -> int: ...

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int: ...

    def write_feature_row(
        self, group: str, rows: list[dict], key_fields: tuple[str, ...]
    ) -> int: ...

    def get_checkpoint(self, source: str, key: str) -> object | None: ...

    def set_checkpoint(self, source: str, key: str, value: object) -> None: ...

    def get_user_by_email(self, email: str) -> dict | None: ...

    def write_prediction(self, row: dict) -> int: ...

    def write_alert(self, row: dict) -> int: ...

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]: ...

    def count(self, group: str, filters: dict) -> int: ...

    def max(self, group: str, column: str, filters: dict) -> object | None: ...

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]: ...


def _unimplemented(name: str) -> NotImplementedError:
    return NotImplementedError(f"Storage backend {name!r} is not wired yet")


class _BackendPlaceholder:
    """No-I/O placeholder until the concrete adapters replace it (Tasks 3-6)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.retention_group: str | None = None

    def write_raw(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        raise _unimplemented(self.name)

    def upsert_entity(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        raise _unimplemented(self.name)

    def delete_entity(self, group: str, filters: dict) -> int:
        raise _unimplemented(self.name)

    def delete_all(self, group: str) -> int:
        raise _unimplemented(self.name)

    def delete_older_than(self, cutoff: str) -> int:
        raise _unimplemented(self.name)

    def write_aggregate(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        raise _unimplemented(self.name)

    def write_feature_row(self, group: str, rows: list[dict], key_fields: tuple[str, ...]) -> int:
        raise _unimplemented(self.name)

    def get_checkpoint(self, source: str, key: str) -> object | None:
        raise _unimplemented(self.name)

    def set_checkpoint(self, source: str, key: str, value: object) -> None:
        raise _unimplemented(self.name)

    def get_user_by_email(self, email: str) -> dict | None:
        raise _unimplemented(self.name)

    def write_prediction(self, row: dict) -> int:
        raise _unimplemented(self.name)

    def write_alert(self, row: dict) -> int:
        raise _unimplemented(self.name)

    def query(
        self, group: str, filters: dict, columns: tuple[str, ...], limit: int
    ) -> list[dict]:
        raise _unimplemented(self.name)

    def count(self, group: str, filters: dict) -> int:
        raise _unimplemented(self.name)

    def max(self, group: str, column: str, filters: dict) -> object | None:
        raise _unimplemented(self.name)

    def iterate(self, group: str, filters: dict, batch_size: int) -> Iterator[dict]:
        raise _unimplemented(self.name)


_backends: dict[tuple[str, str], StorageBackend] = {}


def __getattr__(name: str) -> object:
    """Expose the real adapters only when they are first requested."""
    if name == "AtlasBackend":
        from aeropredict.storage_atlas import AtlasBackend as RealAtlasBackend

        return RealAtlasBackend
    if name == "TursoBackend":
        from aeropredict.storage_turso import TursoBackend as RealTursoBackend

        return RealTursoBackend
    if name == "MotherDuckBackend":
        from aeropredict.storage_motherduck import MotherDuckBackend as RealMotherDuckBackend

        return RealMotherDuckBackend
    if name == "NeonBackend":
        from aeropredict.storage_neon import NeonBackend as RealNeonBackend

        return RealNeonBackend
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _free_backend_builder(backend_name: str) -> Callable[[], StorageBackend]:
    """Resolve a free backend constructor without importing its client here."""
    module = sys.modules[__name__]

    def make_turso() -> StorageBackend:
        builder: Callable[..., StorageBackend] = module.TursoBackend
        # Credentials are resolved in _connect(), before the first operation.
        return builder()

    def make_motherduck() -> StorageBackend:
        builder: Callable[..., StorageBackend] = module.MotherDuckBackend
        # Credentials are re-checked in _connect(), before the first operation.
        return builder(validate_credentials=False)

    def make_neon() -> StorageBackend:
        builder: Callable[..., StorageBackend] = module.NeonBackend
        return builder(validate_credentials=False)

    builders: dict[str, Callable[[], StorageBackend]] = {
        "turso": make_turso,
        "motherduck": make_motherduck,
        "neon": make_neon,
    }
    builder = builders.get(backend_name)
    if builder is None and backend_name == "atlas":
        builder = getattr(module, "AtlasBackend", None)
    if builder is None:
        raise ValueError(f"Unsupported storage backend {backend_name!r}")
    return builder


def get_storage_backend(table_group: str) -> StorageBackend:
    """Return the cached backend that owns ``table_group``.

    In ``medallion`` mode every group is owned by ``MedallionBackend`` and no
    free-mode route is consulted. In ``free`` mode the owner comes from
    ``backend_for``; an unmapped or unsupported backend fails before any I/O.
    """
    mode = get_storage_mode()
    if mode == "medallion":
        backend_name = "medallion"
        builder: Callable[[], StorageBackend] = MedallionBackend
    else:
        backend_name = backend_for(table_group)
        builder = _free_backend_builder(backend_name)

    key = (backend_name, table_group)
    backend = _backends.get(key)
    if backend is None:
        backend = builder()
        backend.retention_group = table_group
        _backends[key] = backend
    return backend


def close_all() -> None:
    """Close cached backends that expose ``close()`` and drop the cache."""
    for backend in list(_backends.values()):
        closer = getattr(backend, "close", None)
        if callable(closer):
            closer()
    _backends.clear()


def reset_backends() -> None:
    """Drop cached instances so a changed mode or route map takes effect.

    Use :func:`close_all` first when live connections need to be released.
    """
    _backends.clear()
