"""
PostgreSQL-backed mapping store: dojo_finding_id -> github_issue_number.

This replaces the original SQLite implementation. The PUBLIC INTERFACE is
unchanged (same method names, arguments, and FindingMapping return type), so
orchestrator.py and the clients are unaffected -- only the storage backend
and the constructor arguments differ.

This is the bridge's own idempotency layer. DefectDojo's `duplicate=false`
filter guarantees each unique vulnerability appears once in the findings we
fetch; this store additionally guarantees the bridge never creates a second
GitHub issue for a finding it has already synced, even across repeated runs.

psycopg2 is imported lazily inside __init__ so importing this module (e.g. for
the offline issue_formatter tests, or tooling) does not require the driver.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

logger = logging.getLogger(__name__)

STATUS_OPEN = "open"
STATUS_CLOSED = "closed"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS finding_mapping (
    dojo_finding_id     BIGINT PRIMARY KEY,
    github_issue_number BIGINT NOT NULL,
    github_repo         TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    last_synced_at      TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_finding_mapping_issue_number
    ON finding_mapping (github_issue_number, github_repo);
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_iso(value) -> str:
    """Normalize a timestamp column value to an ISO-8601 string."""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _as_dt(value: Optional[str]) -> datetime:
    """Turn an optional ISO-8601 string into a datetime (default: now, UTC)."""
    if not value:
        return _utcnow()
    return datetime.fromisoformat(value)


@dataclass(frozen=True)
class FindingMapping:
    dojo_finding_id: int
    github_issue_number: int
    github_repo: str
    status: str
    last_synced_at: str

    @staticmethod
    def from_row(row) -> "FindingMapping":
        return FindingMapping(
            dojo_finding_id=row["dojo_finding_id"],
            github_issue_number=row["github_issue_number"],
            github_repo=row["github_repo"],
            status=row["status"],
            last_synced_at=_as_iso(row["last_synced_at"]),
        )


class MappingStore:
    """
    PostgreSQL-backed store of finding->issue mappings.

    The connection runs in autocommit mode: every method issues a single
    statement, so there is no multi-statement transaction to manage, and a
    failed INSERT (e.g. duplicate primary key) does not leave the connection
    in an aborted-transaction state.
    """

    def __init__(
        self,
        host: str,
        dbname: str,
        user: str,
        password: str,
        port: int = 5432,
        sslmode: Optional[str] = None,
        connect_timeout: int = 10,
    ):
        # Imported here (not at module top) so this module can be imported
        # without psycopg2 installed; only constructing a store needs it.
        import psycopg2
        import psycopg2.extras

        self._RealDictCursor = psycopg2.extras.RealDictCursor

        conn_kwargs = dict(
            host=host,
            dbname=dbname,
            user=user,
            password=password,
            port=port,
            connect_timeout=connect_timeout,
        )
        if sslmode:
            conn_kwargs["sslmode"] = sslmode

        self._conn = psycopg2.connect(**conn_kwargs)
        self._conn.autocommit = True
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn.cursor() as cur:
            cur.execute(_SCHEMA)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_mapping(self, dojo_finding_id: int) -> Optional[FindingMapping]:
        """Return the mapping for a given DefectDojo finding id, or None."""
        with self._conn.cursor(cursor_factory=self._RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM finding_mapping WHERE dojo_finding_id = %s",
                (dojo_finding_id,),
            )
            row = cur.fetchone()
        return FindingMapping.from_row(row) if row else None

    def get_mapping_by_issue_number(
        self, github_issue_number: int, github_repo: Optional[str] = None
    ) -> Optional[FindingMapping]:
        """Return the mapping for a given GitHub issue number (reverse lookup)."""
        with self._conn.cursor(cursor_factory=self._RealDictCursor) as cur:
            if github_repo is not None:
                cur.execute(
                    "SELECT * FROM finding_mapping WHERE github_issue_number = %s "
                    "AND github_repo = %s",
                    (github_issue_number, github_repo),
                )
            else:
                cur.execute(
                    "SELECT * FROM finding_mapping WHERE github_issue_number = %s",
                    (github_issue_number,),
                )
            row = cur.fetchone()
        return FindingMapping.from_row(row) if row else None

    def get_all_open_mappings(self) -> List[FindingMapping]:
        """Return every mapping currently tracked as 'open'."""
        return self._select_by_status(STATUS_OPEN)

    def get_all_closed_mappings(self) -> List[FindingMapping]:
        """Return every mapping currently tracked as 'closed'."""
        return self._select_by_status(STATUS_CLOSED)

    def _select_by_status(self, status: str) -> List[FindingMapping]:
        with self._conn.cursor(cursor_factory=self._RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM finding_mapping WHERE status = %s ORDER BY dojo_finding_id",
                (status,),
            )
            rows = cur.fetchall()
        return [FindingMapping.from_row(r) for r in rows]

    def get_all_mappings(self) -> List[FindingMapping]:
        """Return every mapping regardless of status (mainly for tests/debug)."""
        with self._conn.cursor(cursor_factory=self._RealDictCursor) as cur:
            cur.execute("SELECT * FROM finding_mapping ORDER BY dojo_finding_id")
            rows = cur.fetchall()
        return [FindingMapping.from_row(r) for r in rows]

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def create_mapping(
        self,
        dojo_finding_id: int,
        github_issue_number: int,
        github_repo: str,
        status: str = STATUS_OPEN,
        last_synced_at: Optional[str] = None,
    ) -> FindingMapping:
        """
        Insert a new mapping.

        Raises psycopg2.errors.UniqueViolation (a subclass of Exception) if
        dojo_finding_id already has a mapping -- callers must check
        get_mapping() first to keep the bridge idempotent.
        """
        ts = _as_dt(last_synced_at)
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO finding_mapping "
                "(dojo_finding_id, github_issue_number, github_repo, status, last_synced_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (dojo_finding_id, github_issue_number, github_repo, status, ts),
            )
        logger.info(
            "Created mapping: dojo_finding_id=%s -> github_issue_number=%s (%s)",
            dojo_finding_id,
            github_issue_number,
            github_repo,
        )
        return FindingMapping(
            dojo_finding_id=dojo_finding_id,
            github_issue_number=github_issue_number,
            github_repo=github_repo,
            status=status,
            last_synced_at=ts.isoformat(),
        )

    def update_mapping(
        self,
        dojo_finding_id: int,
        status: Optional[str] = None,
        last_synced_at: Optional[str] = None,
    ) -> Optional[FindingMapping]:
        """
        Update the status and/or last_synced_at of an existing mapping.

        Returns the updated mapping, or None if no mapping existed for
        dojo_finding_id.
        """
        existing = self.get_mapping(dojo_finding_id)
        if existing is None:
            logger.warning(
                "update_mapping called for unknown dojo_finding_id=%s", dojo_finding_id
            )
            return None

        new_status = status if status is not None else existing.status
        new_ts = _as_dt(last_synced_at)

        with self._conn.cursor() as cur:
            cur.execute(
                "UPDATE finding_mapping SET status = %s, last_synced_at = %s "
                "WHERE dojo_finding_id = %s",
                (new_status, new_ts, dojo_finding_id),
            )
        logger.info(
            "Updated mapping: dojo_finding_id=%s status=%s", dojo_finding_id, new_status
        )
        return self.get_mapping(dojo_finding_id)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "MappingStore":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
