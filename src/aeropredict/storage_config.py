"""Storage mode and route registry for federated free storage.

``DATA_BACKEND`` selects the storage mode (``medallion`` or ``free``).
``FREE_ROUTES`` maps logical table groups to backend owners in free mode.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Literal

StorageMode = Literal["medallion", "free"]

_VALID_MODES: tuple[StorageMode, ...] = ("medallion", "free")
_DEFAULT_FREE_ROUTES: dict[str, str] = {
    "raw": "turso",
    "ops": "turso",
    "derived": "motherduck",
    "feature_store": "turso",
    "users": "atlas",
    "alerts": "atlas",
    "predictions": "atlas",
    "checkpoints": "atlas",
    "subscriptions": "atlas",
}


def get_storage_mode() -> StorageMode:
    """Return the configured storage mode.

    Defaults to ``medallion`` when ``DATA_BACKEND`` is unset.
    Raises ``ValueError`` before any backend connection when the value is invalid.
    """
    raw = os.getenv("DATA_BACKEND")
    if raw is None:
        return "medallion"
    mode = raw.strip().lower()
    if mode not in _VALID_MODES:
        raise ValueError(
            f"Invalid DATA_BACKEND={raw!r}; expected one of {', '.join(_VALID_MODES)}"
        )
    return mode  # type: ignore[return-value]


def _parse_free_routes(raw: str) -> dict[str, str]:
    routes: dict[str, str] = {}
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(f"Invalid FREE_ROUTES entry {item!r}; expected 'group:backend'")
        group, backend = item.split(":", 1)
        group = group.strip()
        backend = backend.strip()
        if not group:
            raise ValueError("Invalid FREE_ROUTES entry with empty group")
        if not backend:
            raise ValueError(f"Invalid FREE_ROUTES entry {item!r}; empty backend")
        if group in routes:
            raise ValueError(f"Grupo duplicado en FREE_ROUTES: {group!r}")
        routes[group] = backend
    validate_routes(routes)
    return routes


def get_free_routes() -> dict[str, str]:
    """Return the free-mode route map.

    Defaults to the canonical free-route map when ``FREE_ROUTES`` is unset.
    """
    raw = os.getenv("FREE_ROUTES")
    if raw is None:
        return dict(_DEFAULT_FREE_ROUTES)
    return _parse_free_routes(raw)


def validate_routes(routes: Mapping[str, str] | Sequence[tuple[str, str]]) -> None:
    """Validate that route owners are present and not duplicated.

    Rejects empty backends and duplicate group owners. Accepts a mapping or a
    sequence of ``(group, backend)`` pairs so duplicate keys can be detected.
    """
    if isinstance(routes, Mapping):
        items = list(routes.items())
    else:
        items = list(routes)

    seen: set[str] = set()
    for group, backend in items:
        if not isinstance(group, str) or not group.strip():
            raise ValueError("Invalid route group: empty group")
        if group in seen:
            raise ValueError(f"Grupo duplicado en rutas: {group!r}")
        if not isinstance(backend, str) or not backend.strip():
            raise ValueError(f"Invalid route for group {group!r}: empty backend")
        seen.add(group)


def backend_for(table_group: str) -> str:
    """Return the backend owner for ``table_group`` in free mode.

    Raises ``KeyError`` for an unknown group.
    """
    routes = get_free_routes()
    if table_group not in routes:
        raise KeyError(f"Unknown table group {table_group!r}")
    return routes[table_group]
