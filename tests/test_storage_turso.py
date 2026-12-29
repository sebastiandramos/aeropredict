import sqlite3

import pytest

from aeropredict.storage_turso import TursoBackend, apply_schema


def make_backend():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    apply_schema(conn)
    return TursoBackend("file:test", None, connection_factory=lambda: conn)

def test_upsert_is_idempotent():
    b = make_backend()
    row = {"flight_date": "2026-11-29", "icao24": "abc", "value": 1}
    assert b.upsert_entity("ops", [row], ("flight_date", "icao24")) == 1
    row["value"] = 2
    assert b.upsert_entity("ops", [row], ("flight_date", "icao24")) == 1
    assert b.count("ops", {"flight_date": "2026-11-29"}) == 1

def test_iterate_keyset_pages_in_rowid_order():
    b = make_backend()
    b.write_raw("raw", [
        {"flight_date": "2026-11-28", "icao24": "a"},
        {"flight_date": "2026-11-29", "icao24": "b"},
        {"flight_date": "2026-11-29", "icao24": "c"},
        {"flight_date": "2026-11-30", "icao24": "d"},
        {"flight_date": "2026-11-30", "icao24": "e"},
    ], ("flight_date", "icao24"))
    rows = list(b.iterate("raw", {}, 2))
    assert [row["icao24"] for row in rows] == ["a", "b", "c", "d", "e"]
    # The internal keyset alias must not leak into yielded dicts.
    assert all("__kr" not in row for row in rows)
    filtered = list(b.iterate("raw", {"flight_date": "2026-11-29"}, 1))
    assert [row["icao24"] for row in filtered] == ["b", "c"]

def test_query_filters_by_date():
    b = make_backend()
    b.write_raw("raw", [
        {"flight_date": "2026-11-28", "icao24": "a"},
        {"flight_date": "2026-11-29", "icao24": "b"},
    ], ("flight_date", "icao24"))
    rows = b.query("raw", {"flight_date": "2026-11-29"}, ("icao24",), 10)
    assert rows == [{"icao24": "b"}]

def test_ensure_table_tolerates_case_insensitive_duplicate_columns():
    b = make_backend()
    # SQLite identifiers are case-insensitive: a later batch carrying "YEAR"
    # (e.g. EUROCONTROL PRU headers) must not ALTER a column already created
    # as "year".
    row_low = {"flight_date": "2026-12-13", "icao24": "x", "year": 2025}
    row_up = {"flight_date": "2026-12-13", "icao24": "y", "YEAR": 2026}
    b.write_raw("ops", [row_low], ("flight_date", "icao24"))
    b.write_raw("ops", [row_up], ("flight_date", "icao24"))
    rows = b.query("ops", {"icao24": "y"}, (), 10)
    assert rows[0]["year"] == 2026


def test_invalid_row_is_written_to_ingest_rejections():
    b = make_backend()
    b.upsert_entity("ingest_rejections", [
        {"source": "raw", "reason": "invalid_date", "payload": "{}"}
    ], ("source", "reason"))
    assert b.count("ingest_rejections", {"reason": "invalid_date"}) == 1


def test_delete_entity_removes_only_matching_rows():
    b = make_backend()
    rows = [
        {"flight_date": "2026-11-28", "icao24": "a"},
        {"flight_date": "2026-11-29", "icao24": "b"},
    ]
    b.write_raw("raw", rows, ("flight_date", "icao24"))
    assert b.delete_entity("raw", {"flight_date": "2026-11-29"}) == 1
    assert b.query("raw", {}, ("icao24",), 10) == [{"icao24": "a"}]
    with pytest.raises(ValueError, match="filters must not be empty"):
        b.delete_entity("raw", {})


def test_delete_rejects_unowned_group_before_connecting():
    def fail_connect():
        raise AssertionError("no connection for an unowned group")

    backend = TursoBackend("file:test", None, connection_factory=fail_connect)
    with pytest.raises(ValueError, match="turso"):
        backend.delete_entity("users", {"user_id": "u1"})


def test_delete_all_removes_all_feature_store_rows():
    b = make_backend()
    b.write_feature_row(
        "feature_store",
        [
            {"flight_number": "IB1", "scheduled_local": "2026-11-29T10:00:00"},
            {"flight_number": "IB2", "scheduled_local": "2026-11-29T11:00:00"},
        ],
        ("flight_number", "scheduled_local"),
    )
    assert b.delete_all("feature_store") == 2
    assert b.count("feature_store", {}) == 0


def test_delete_all_rejects_unowned_group_before_connecting():
    def fail_connect():
        raise AssertionError("no connection for an unowned group")

    backend = TursoBackend("file:test", None, connection_factory=fail_connect)
    with pytest.raises(ValueError, match="turso"):
        backend.delete_all("users")


def test_delete_older_than_raw_uses_indexed_flight_date():
    b = make_backend()
    b.retention_group = "raw"
    b.write_raw(
        "raw",
        [
            {"flight_date": "2026-10-29", "icao24": "old"},
            {"flight_date": "2026-10-30", "icao24": "cutoff"},
            {"flight_date": "2026-11-29", "icao24": "new"},
        ],
        ("flight_date", "icao24"),
    )

    assert b.delete_older_than("2026-10-30") == 1
    assert b.query("raw", {}, ("icao24",), 10) == [
        {"icao24": "cutoff"},
        {"icao24": "new"},
    ]
    indexes = b._connect().execute("PRAGMA index_list('raw')").fetchall()
    assert any(row["name"] == "ix_raw_flight_date" for row in indexes)


def test_delete_older_than_ops_uses_scheduled_local():
    b = make_backend()
    b.retention_group = "ops"
    b.upsert_entity(
        "ops",
        [
            {"scheduled_local": "2026-11-21", "flight_number": "old"},
            {"scheduled_local": "2026-11-22", "flight_number": "cutoff"},
        ],
        ("scheduled_local", "flight_number"),
    )

    assert b.delete_older_than("2026-11-22") == 1
    assert b.query("ops", {}, ("flight_number",), 10) == [{"flight_number": "cutoff"}]


def test_delete_older_than_ops_prunes_raw_payloads_by_fetched_at():
    b = make_backend()
    b.retention_group = "ops"
    b.write_raw(
        "ops",
        [
            {
                "tag": "old-raw",
                "response": "[]",
                "fetched_at": "2026-11-20T09:00:00+00:00",
                "scheduled_local": None,
            },
            {
                "tag": "cutoff-raw",
                "response": "[]",
                "fetched_at": "2026-11-22T09:00:00+00:00",
                "scheduled_local": None,
            },
            {
                "tag": "old-entity",
                "response": None,
                "fetched_at": "2026-11-20T09:00:00+00:00",
                "scheduled_local": "2026-11-21",
            },
        ],
        ("tag",),
    )

    # Two independent prunes: the entity doc by scheduled_local and the raw
    # payload by fetched_at. The cutoff-day payload survives (ISO compare).
    assert b.delete_older_than("2026-11-22") == 2
    assert b.query("ops", {}, ("tag",), 10) == [{"tag": "cutoff-raw"}]


def test_delete_older_than_rejects_unowned_group_before_connecting():
    def fail_connect():
        raise AssertionError("no connection for an unowned group")

    backend = TursoBackend("file:test", None, connection_factory=fail_connect)
    backend.retention_group = "users"
    with pytest.raises(ValueError, match="turso"):
        backend.delete_older_than("2026-10-30")
