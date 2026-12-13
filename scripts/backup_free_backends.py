#!/usr/bin/env python3
"""Dump every persistent free backend into a dated R2 object.

One backup key is produced for each of the four persistent free backends
(Atlas, Turso, MotherDuck and Neon). The table groups included in each dump are
resolved from the canonical ``FREE_ROUTES`` map through the storage factory, so
a group is read exactly once from its single owner. Rows are serialized as JSON
lines and gzipped. When the bucket supports S3 Object Lock the upload requests
COMPLIANCE mode; if the bucket does not support it the backup still uploads and
logs a warning. Only the newest seven keys per backend are retained.

Usage:
    doppler run -- python scripts/backup_free_backends.py [--destination r2://backups/free]

Requires ``R2_ENDPOINT_URL``, ``R2_ACCESS_KEY_ID``, ``R2_SECRET_ACCESS_KEY``
and ``R2_BUCKET`` for the real upload; all R2 seams are module-level functions
so tests can inject in-memory doubles.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from aeropredict import storage_factory
from aeropredict.storage_config import get_free_routes
from aeropredict.storage_factory import reset_backends

logger = logging.getLogger(__name__)

BACKENDS: tuple[str, ...] = ("atlas", "turso", "motherduck", "neon")
LOCK_HEADER = "x-amz-object-lock-mode"
MAX_BACKUPS = 7
BATCH_SIZE = 500
DEFAULT_DESTINATION = "r2://backups/free"
_REGION = "auto"


def _s3_client():
    import boto3

    endpoint, access, secret, _bucket = _r2_settings()
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name=_REGION,
    )


def _r2_settings() -> tuple[str, str, str, str]:
    """Read R2 settings, failing before any request when one is missing."""
    endpoint = os.environ.get("R2_ENDPOINT_URL", "").strip().rstrip("/")
    access = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    missing = [
        name
        for name, value in (
            ("R2_ENDPOINT_URL", endpoint),
            ("R2_ACCESS_KEY_ID", access),
            ("R2_SECRET_ACCESS_KEY", secret),
            ("R2_BUCKET", bucket),
        )
        if not value
    ]
    if missing:
        raise ValueError(f"Missing R2 settings: {', '.join(missing)}")
    return endpoint, access, secret, bucket


def upload(key: str, data: bytes, headers: dict[str, str]) -> None:
    """Upload one gzipped dump to R2.

    Tries with the requested headers (including Object Lock) first. If the
    bucket rejects Object Lock as unsupported, retries once without lock headers
    so backups still work on buckets without Object Lock enabled.
    """
    _endpoint, _access, _secret, bucket = _r2_settings()
    s3 = _s3_client()
    extra: dict[str, str] = {}
    lock = None
    for k, v in (headers or {}).items():
        if k.lower() == LOCK_HEADER:
            lock = str(v)
        else:
            extra[k] = str(v)
    kwargs = {"Bucket": bucket, "Key": key, "Body": bytes(data)}
    if lock:
        kwargs["ObjectLockMode"] = lock
    kwargs.update(extra)
    try:
        s3.put_object(**kwargs)
        return
    except Exception as exc:
        msg = str(exc).lower()
        lock_requested = lock is not None
        unsupported = lock_requested and (
            "not implemented" in msg
            or "object lock" in msg
            or "objectlock" in msg
            or "x-amz-object-lock" in msg
        )
        if not unsupported:
            raise
        logger.warning("R2 bucket does not support Object Lock; uploading without lock for %s", key)
        kwargs.pop("ObjectLockMode", None)
        s3.put_object(**kwargs)


def list_keys(prefix: str) -> list[str]:
    """List all R2 keys under ``prefix``, following S3 pagination tokens."""
    _endpoint, _access, _secret, bucket = _r2_settings()
    s3 = _s3_client()
    keys: list[str] = []
    token: str | None = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kwargs)
        for item in resp.get("Contents", []) or []:
            key = item.get("Key")
            if key:
                keys.append(key)
        if not resp.get("IsTruncated"):
            return keys
        token = resp.get("NextContinuationToken")
        if not token:
            return keys


def delete_key(key: str) -> None:
    """Delete one stale backup key (never called for the newest seven)."""
    _endpoint, _access, _secret, bucket = _r2_settings()
    s3 = _s3_client()
    s3.delete_object(Bucket=bucket, Key=key)


def _key_prefix(destination: str) -> str:
    """Turn an ``r2://bucket/prefix`` destination into a safe object prefix."""
    raw = destination.split("://", 1)[-1].strip().strip("/")
    parts = [part for part in raw.split("/") if part and part not in {".", ".."}]
    return "/".join(parts) or "free"


@contextmanager
def _free_mode() -> Iterator[None]:
    """Read through the free routes without permanently changing the caller's mode."""
    previous = os.environ.get("DATA_BACKEND")
    os.environ["DATA_BACKEND"] = "free"
    reset_backends()
    try:
        yield
    finally:
        reset_backends()
        if previous is None:
            os.environ.pop("DATA_BACKEND", None)
        else:
            os.environ["DATA_BACKEND"] = previous


def _owned_groups(backend: str, routes: dict[str, str]) -> list[str]:
    unsupported = sorted({owner for owner in routes.values() if owner not in BACKENDS})
    if unsupported:
        raise ValueError(f"Unsupported free backend(s) in FREE_ROUTES: {', '.join(unsupported)}")
    return sorted(group for group, owner in routes.items() if owner == backend)


def _dump_backend(groups: list[str], batch_size: int) -> bytes:
    """Serialize owned groups to JSON lines in a temp file, then gzip it."""
    with tempfile.TemporaryDirectory(prefix="aeropredict_backup_") as temp_dir:
        dump_path = Path(temp_dir) / "dump.jsonl"
        with dump_path.open("w", encoding="utf-8") as handle:
            for group in groups:
                backend = storage_factory.get_storage_backend(group)
                for row in backend.iterate(group, {}, batch_size):
                    entry = {"group": group, "row": row}
                    handle.write(json.dumps(entry, default=str, sort_keys=True) + "\n")
        gz_path = Path(f"{dump_path}.gz")
        with dump_path.open("rb") as source, gzip.open(gz_path, "wb") as target:
            shutil.copyfileobj(source, target)
        return gz_path.read_bytes()


def _prune(prefix: str) -> None:
    """Keep the seven lexicographically newest (dated) keys under ``prefix``."""
    keys = sorted(list_keys(prefix))
    for stale in keys[:-MAX_BACKUPS]:
        delete_key(stale)
        logger.info("Pruned stale backup %s", stale)


def backup_backends(destination: str) -> list[str]:
    """Create one dated gzipped backup per persistent free backend.

    Args:
        destination: R2-style URI whose path is used as the object prefix.

    Returns:
        The four uploaded R2 keys, in ``BACKENDS`` order.
    """
    prefix = _key_prefix(destination)
    routes = get_free_routes()
    owned = {backend: _owned_groups(backend, routes) for backend in BACKENDS}
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%S-%fZ")
    keys: list[str] = []

    with _free_mode():
        for backend in BACKENDS:
            data = _dump_backend(owned[backend], BATCH_SIZE)
            key = f"{prefix}/{backend}/{stamp}.json.gz"
            upload(key, data, {LOCK_HEADER: "COMPLIANCE"})
            _prune(f"{prefix}/{backend}/")
            keys.append(key)
            logger.info("Backed up %s: %s (%d groups)", backend, key, len(owned[backend]))
    return keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backup free backends to R2")
    parser.add_argument(
        "--destination",
        default=DEFAULT_DESTINATION,
        help="R2-style URI used as key prefix (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    for key in backup_backends(args.destination):
        print(key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
