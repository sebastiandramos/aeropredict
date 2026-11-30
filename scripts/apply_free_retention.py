#!/usr/bin/env python3
"""Retention job for the federated free backends.

Only two windows are pruned: raw events keep ``RETENTION_RAW_DAYS`` days and
AENA operational rows keep ``RETENTION_AENA_DAYS`` days. Both groups are
resolved through the storage factory, so the owning backend owns the native
delete as well. Dry-run computes the cutoffs without touching any backend.

Concurrent invocations serialize on a module-level lock and each
``(group, cutoff)`` pair is applied at most once per process, so two overlapping
cron runs cannot double-delete or double-count the same rows.

Usage::

    python scripts/apply_free_retention.py [--date YYYY-MM-DD] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import threading
from datetime import date, timedelta

from aeropredict import storage_factory

RETENTION_RAW_DAYS = 30
RETENTION_AENA_DAYS = 7

_DATE_FORMAT = "%Y-%m-%d"

# AENA is the shorter window and is pruned first; the raw cutoff is therefore
# the last one applied when a backend owns both groups.
_RETENTION_TARGETS: tuple[tuple[str, str, int], ...] = (
    ("ops", "RETENTION_AENA_DAYS", RETENTION_AENA_DAYS),
    ("raw", "RETENTION_RAW_DAYS", RETENTION_RAW_DAYS),
)

_LOCK = threading.Lock()
_APPLIED: set[tuple[str, str]] = set()


def reset_retention_guard() -> None:
    """Clear the in-process ``(group, cutoff)`` memory (test and CLI bootstrap)."""
    with _LOCK:
        _APPLIED.clear()


def retention_cutoff(today: date, env_name: str, default_days: int) -> str:
    """Return the inclusive ISO cutoff ``today - days``.

    Rows dated exactly on the cutoff are kept; only strictly older rows expire.
    An invalid or negative window fails before any backend is resolved.
    """
    raw = os.getenv(env_name)
    if raw is None:
        days = default_days
    else:
        try:
            days = int(raw)
        except ValueError as exc:
            raise ValueError(f"{env_name} must be an integer, got {raw!r}") from exc
    if days < 0:
        raise ValueError(f"{env_name} must be non-negative, got {days}")
    return (today - timedelta(days=days)).strftime(_DATE_FORMAT)


def apply_retention(today: date, dry_run: bool = False) -> dict[str, int]:
    """Delete expired raw and AENA rows; return one count per table group.

    ``dry_run`` resolves no backend and performs no write. The lock covers the
    whole operation so two threads cannot interleave their deletes, and the
    applied-pair set makes a repeated group/cutoff a no-op within the process.
    """
    cutoffs = {
        group: retention_cutoff(today, env_name, default_days)
        for group, env_name, default_days in _RETENTION_TARGETS
    }
    counts: dict[str, int] = dict.fromkeys(cutoffs, 0)
    if dry_run:
        return counts

    with _LOCK:
        for group, _env_name, _default_days in _RETENTION_TARGETS:
            cutoff = cutoffs[group]
            key = (group, cutoff)
            if key in _APPLIED:
                continue
            backend = storage_factory.get_storage_backend(group)
            counts[group] = int(backend.delete_older_than(cutoff))
            _APPLIED.add(key)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=date.today(),
        help="Reference day in YYYY-MM-DD (default: today)",
    )
    parser.add_argument("--dry-run", action="store_true", help="print cutoffs without deleting")
    args = parser.parse_args(argv)

    counts = apply_retention(args.date, dry_run=args.dry_run)
    cutoffs = {
        group: retention_cutoff(args.date, env_name, default_days)
        for group, env_name, default_days in _RETENTION_TARGETS
    }
    print(
        json.dumps(
            {"dry_run": args.dry_run, "cutoffs": cutoffs, "deleted": counts},
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
