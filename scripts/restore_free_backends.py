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
import hashlib
import hmac
import json
import logging
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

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


def _r2_request(key: str) -> bytes:
    """Perform a signed S3-compatible GET against R2 using the stdlib."""
    endpoint, access, secret, bucket = _r2_settings()
    canonical_uri = f"/{quote(bucket, safe='')}/{quote(key, safe='/~-._')}"
    now = datetime.now(UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(b"").hexdigest()
    headers = {
        "host": urlsplit(endpoint).netloc,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
    signed_headers = ";".join(sorted(headers))
    canonical_request = (
        f"GET\n{canonical_uri}\n\n{canonical_headers}{signed_headers}\n{payload_hash}"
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

    request = Request(f"{endpoint}{canonical_uri}", headers=request_headers, method="GET")
    with urlopen(request, timeout=30) as response:
        return response.read()


def download(key: str) -> bytes:
    """Read one gzipped backup object from R2."""
    return _r2_request(key)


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
