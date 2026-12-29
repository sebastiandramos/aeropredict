"""Hourly AENA collector: free-mode writes carry an hour-scoped upsert key.

The free ``ops`` table is keyed by (source, endpoint, params); without a
``snapshot_hour`` component every hourly snapshot would overwrite the previous
payload before promotion could read it.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any

import pytest


def _load_module() -> Any:
    path = Path("scripts") / "collect_aena_infovuelos.py"
    spec = importlib.util.spec_from_file_location("collect_aena_infovuelos", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeAdapter:
    def warmup(self) -> None:
        pass

    def get_flights(self, airport: str, label: str) -> list[dict[str, Any]]:
        return [{"numVuelo": "123"}]

    @staticmethod
    def normalize_flight(raw: Any, airport: str, flight_type: str, snapshot_at: Any) -> dict:
        return {}


class _Sink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]], tuple[str, ...]]] = []

    def write_raw(
        self, group: str, rows: list[dict[str, Any]], key_fields: tuple[str, ...]
    ) -> int:
        self.calls.append((group, rows, key_fields))
        return len(rows)


def test_collect_free_writes_hour_scoped_params(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_module()
    monkeypatch.setattr(module, "AenaInfovuelosAdapter", _FakeAdapter)
    monkeypatch.setattr(module, "_is_free_mode", lambda: True)
    sink = _Sink()
    monkeypatch.setattr(module, "_backend", lambda group: sink)

    result = module.collect(
        ["BCN"],
        ["S"],
        tmp_path / "out",
        sleep_seconds=0,
        write_csv=False,
        write_json=False,
        warmup=False,
    )

    assert result["rows"] == 1
    assert len(sink.calls) == 1
    group, rows, key_fields = sink.calls[0]
    assert group == "ops"
    assert key_fields == ("source", "endpoint", "params")
    params = json.loads(rows[0]["params"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}", params["snapshot_hour"])
    assert params["snapshot_hour"] == rows[0]["fetched_at"][:13]


def test_collect_medallion_params_have_no_snapshot_hour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_module()
    monkeypatch.setattr(module, "AenaInfovuelosAdapter", _FakeAdapter)
    monkeypatch.setattr(module, "_is_free_mode", lambda: False)
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(module, "write_raw_json", lambda *args: captured.append(args[2]))

    result = module.collect(
        ["BCN"],
        ["S"],
        tmp_path / "out",
        sleep_seconds=0,
        write_csv=False,
        write_json=False,
        warmup=False,
    )

    assert result["rows"] == 1
    assert len(captured) == 1
    assert "snapshot_hour" not in captured[0]
