#!/usr/bin/env python3
"""Restore an R2 free-backend dump into a local temporary directory.

The backup is read-only from R2 and is never applied to a live backend: rows are
written as JSON-lines files under a temporary directory derived from
``destination``. This keeps a restore testable and reversible; replaying a dump
into the backends is deliberately out of scope.

Usage:
    doppler run -- python scripts/restore_free_backends.py --key <r2-key> \
        [--destination /tmp/aeropredict-restore]

Requires the same ``R2_*`` settings as ``backup_free_backends.py`` for the real
download. ``download`` is a module-level seam so tests inject bytes directly.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import re
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)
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


def download(key: str) -> bytes:
    """Read one gzipped backup object from R2."""
    import boto3

    endpoint, access, secret, bucket = _r2_settings()
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name=_REGION,
    )
    obj = s3.get_object(Bucket=bucket, Key=key)
    return obj["Body"].read()


def _safe_name(value: str) -> str:
    """Reduce a URI or key fragment to a portable directory/file name."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value).strip("._")[:60] or "restore"


def _local_destination(destination: str, key: str) -> Path:
    """Create a fresh temporary directory derived from ``destination``."""
    if "://" in destination:
        parent = Path(tempfile.gettempdir()) / _safe_name(destination.split("://", 1)[1])
    else:
        parent = Path(destination)
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"restore_{_safe_name(key)}_", dir=parent))


def restore_backup(key: str, destination: str) -> None:
    """Write a downloaded dump to local temporary files, never to a live backend."""
    payload = gzip.decompress(download(key))
    target = _local_destination(destination, key)
    by_group: dict[str, list[dict]] = {}
    for line in payload.splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        group = entry["group"]
        if not isinstance(group, str) or not group:
            raise ValueError(f"Invalid group in backup {key!r}")
        by_group.setdefault(group, []).append(entry["row"])

    for group, rows in by_group.items():
        path = target / f"{_safe_name(group)}.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, default=str, sort_keys=True) + "\n")
    logger.info("Restored %d group(s) from %s into %s", len(by_group), key, target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore a free-backend R2 dump locally")
    parser.add_argument("--key", required=True, help="R2 object key to download")
    parser.add_argument(
        "--destination",
        default="data/restore",
        help="Local directory (or R2-style URI) under which the temp dir is created",
    )
    args = parser.parse_args(argv)
    restore_backup(args.key, args.destination)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
