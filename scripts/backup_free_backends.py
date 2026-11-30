#!/usr/bin/env python3
"""Dump every persistent free backend into a dated, Bucket-Locked R2 object.

One backup key is produced for each of the four persistent free backends
(Atlas, Turso, MotherDuck and Neon). The table groups included in each dump are
resolved from the canonical ``FREE_ROUTES`` map through the storage factory, so
a group is read exactly once from its single owner. Rows are serialized as JSON
lines, gzipped and uploaded with ``x-amz-object-lock-mode: COMPLIANCE``. Only
the newest seven keys per backend are retained.

Usage:
    doppler run -- python scripts/backup_free_backends.py [--destination r2://backups/free]

Requires ``R2_ENDPOINT_URL``, ``R2_ACCESS_KEY_ID``, ``R2_SECRET_ACCESS_KEY``
and ``R2_BUCKET`` for the real upload; all R2 seams are module-level functions
so tests can inject in-memory doubles.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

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


def _r2_request(
    method: str,
    key: str,
    payload: bytes = b"",
    extra_headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> bytes:
    """Perform a signed S3-compatible request against R2 using the stdlib."""
    endpoint, access, secret, bucket = _r2_settings()
    quoted_bucket = quote(bucket, safe="")
    quoted_key = quote(key, safe="/~-._")
    canonical_uri = f"/{quoted_bucket}/{quoted_key}"
    url = f"{endpoint}{canonical_uri}"

    canonical_query = ""
    if query:
        canonical_query = "&".join(
            f"{quote(name, safe='~-._')}={quote(value, safe='~-._')}"
            for name, value in sorted(query.items())
        )
        url = f"{url}?{canonical_query}"

    now = datetime.now(UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()
    headers = {
        "host": urlsplit(endpoint).netloc,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    headers.update({name.lower(): str(value) for name, value in (extra_headers or {}).items()})
    canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in sorted(headers))
    signed_headers = ";".join(sorted(headers))
    canonical_request = (
        f"{method}\n{canonical_uri}\n{canonical_query}\n"
        f"{canonical_headers}{signed_headers}\n{payload_hash}"
    )
    scope = f"{date_stamp}/{_REGION}/s3/aws4_request"
    string_to_sign = "\n".join(
        (
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        )
    )
    signing_key = hmac.new(
        ("AWS4" + secret).encode(), date_stamp.encode(), hashlib.sha256
    ).digest()
    for part in (_REGION, "s3", "aws4_request"):
        signing_key = hmac.new(signing_key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    request_headers = dict(headers)
    request_headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    request = Request(url, data=payload or None, headers=request_headers, method=method)
    with urlopen(request, timeout=30) as response:
        return response.read()


def upload(key: str, data: bytes, headers: dict[str, str]) -> None:
    """Upload one gzipped dump to R2 with the supplied object-lock headers."""
    _r2_request("PUT", key, bytes(data), extra_headers=headers)


def list_keys(prefix: str) -> list[str]:
    """List all R2 keys under ``prefix``, following S3 pagination tokens."""
    keys: list[str] = []
    token: str | None = None
    while True:
        query = {"list-type": "2", "prefix": prefix}
        if token:
            query["continuation-token"] = token
        root = ElementTree.fromstring(_r2_request("GET", "", query=query))
        nodes = list(root.iter())
        keys.extend(
            node.text
            for node in nodes
            if node.tag.rsplit("}", 1)[-1] == "Key" and node.text
        )
        truncated = any(
            node.tag.rsplit("}", 1)[-1] == "IsTruncated" and node.text == "true"
            for node in nodes
        )
        next_token = next(
            (
                node.text
                for node in nodes
                if node.tag.rsplit("}", 1)[-1] == "NextContinuationToken" and node.text
            ),
            None,
        )
        if not truncated or not next_token:
            return keys
        token = next_token


def delete_key(key: str) -> None:
    """Delete one stale backup key (never called for the newest seven)."""
    _r2_request("DELETE", key)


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
