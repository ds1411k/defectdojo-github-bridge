"""
Shared helpers for the Postgres-backed mapping-store tests.

These tests need a real PostgreSQL database. Configure it via environment
variables before running:
    BRIDGE_TEST_DB_HOST, BRIDGE_TEST_DB_NAME,
    BRIDGE_TEST_DB_USER, BRIDGE_TEST_DB_PASSWORD,
    BRIDGE_TEST_DB_PORT (optional, default 5432)

When those are not set, the DB-backed test classes are skipped, so the rest
of the suite (e.g. the offline issue_formatter tests) still runs cleanly.

WARNING: reset() issues TRUNCATE on finding_mapping, so always point these at
a throwaway test database, never a real one.
"""
import os
import unittest

_REQUIRED = (
    "BRIDGE_TEST_DB_HOST",
    "BRIDGE_TEST_DB_NAME",
    "BRIDGE_TEST_DB_USER",
    "BRIDGE_TEST_DB_PASSWORD",
)


def pg_available() -> bool:
    return all(os.environ.get(k) for k in _REQUIRED)


requires_pg = unittest.skipUnless(
    pg_available(),
    "Postgres test DB not configured (set BRIDGE_TEST_DB_HOST/NAME/USER/PASSWORD).",
)


def make_store():
    from mapping_store import MappingStore

    return MappingStore(
        host=os.environ["BRIDGE_TEST_DB_HOST"],
        dbname=os.environ["BRIDGE_TEST_DB_NAME"],
        user=os.environ["BRIDGE_TEST_DB_USER"],
        password=os.environ["BRIDGE_TEST_DB_PASSWORD"],
        port=int(os.environ.get("BRIDGE_TEST_DB_PORT", "5432")),
    )


def reset(store) -> None:
    """Wipe the finding_mapping table so each test starts from a clean slate."""
    with store._conn.cursor() as cur:
        cur.execute("TRUNCATE finding_mapping")
