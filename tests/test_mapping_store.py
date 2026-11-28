"""
Unit tests for mapping_store.py (PostgreSQL-backed).

These use a real throwaway Postgres database, configured via the
BRIDGE_TEST_DB_* env vars (see tests/pg_test_utils.py). When those are not
set, the DB-backed classes are skipped so the rest of the suite still runs.

Includes the required idempotency test: a finding already present in the
mapping store must NOT trigger a second create_issue call. That is proven
here by exercising orchestrator.run_one_way_sync against fake Dojo/GitHub
clients and asserting create_issue is called exactly once across two runs.
"""
import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional

from mapping_store import MappingStore, STATUS_CLOSED, STATUS_OPEN

try:
    from tests import pg_test_utils
except ImportError:  # when the tests dir is the top-level package during discovery
    import pg_test_utils


@pg_test_utils.requires_pg
class MappingStoreBasicTest(unittest.TestCase):
    def setUp(self):
        self.store = pg_test_utils.make_store()
        pg_test_utils.reset(self.store)

    def tearDown(self):
        self.store.close()

    def test_get_mapping_returns_none_when_absent(self):
        self.assertIsNone(self.store.get_mapping(999))

    def test_create_and_get_mapping(self):
        created = self.store.create_mapping(
            dojo_finding_id=1, github_issue_number=42, github_repo="org/repo"
        )
        self.assertEqual(created.status, STATUS_OPEN)

        fetched = self.store.get_mapping(1)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.github_issue_number, 42)
        self.assertEqual(fetched.github_repo, "org/repo")
        self.assertEqual(fetched.status, STATUS_OPEN)

    def test_create_mapping_duplicate_primary_key_raises(self):
        self.store.create_mapping(1, 42, "org/repo")
        with self.assertRaises(Exception):
            self.store.create_mapping(1, 43, "org/repo")

    def test_update_mapping_changes_status(self):
        self.store.create_mapping(1, 42, "org/repo")
        updated = self.store.update_mapping(1, status=STATUS_CLOSED)
        self.assertEqual(updated.status, STATUS_CLOSED)
        self.assertEqual(self.store.get_mapping(1).status, STATUS_CLOSED)

    def test_update_mapping_returns_none_for_unknown_id(self):
        self.assertIsNone(self.store.update_mapping(999, status=STATUS_CLOSED))

    def test_get_all_open_mappings(self):
        self.store.create_mapping(1, 42, "org/repo")
        self.store.create_mapping(2, 43, "org/repo", status=STATUS_CLOSED)
        self.store.create_mapping(3, 44, "org/repo")

        open_mappings = self.store.get_all_open_mappings()
        open_ids = {m.dojo_finding_id for m in open_mappings}
        self.assertEqual(open_ids, {1, 3})

    def test_get_mapping_by_issue_number(self):
        self.store.create_mapping(1, 42, "org/repo")
        found = self.store.get_mapping_by_issue_number(42, "org/repo")
        self.assertIsNotNone(found)
        self.assertEqual(found.dojo_finding_id, 1)

    def test_get_mapping_by_issue_number_missing_returns_none(self):
        self.assertIsNone(self.store.get_mapping_by_issue_number(9999))

    def test_persists_across_reconnect(self):
        self.store.create_mapping(1, 42, "org/repo")
        self.store.close()

        # Open a fresh connection to the same database and confirm the row
        # persisted (Postgres commits it independently of the connection).
        reopened = pg_test_utils.make_store()
        try:
            mapping = reopened.get_mapping(1)
            self.assertIsNotNone(mapping)
            self.assertEqual(mapping.github_issue_number, 42)
        finally:
            reopened.close()
        # Give tearDown a live connection to close.
        self.store = pg_test_utils.make_store()


# ---------------------------------------------------------------------------
# Fakes for the idempotency test below. Kept local to this test module since
# they only need to satisfy the subset of the client interfaces the
# orchestrator actually calls during a one-way sync.
# ---------------------------------------------------------------------------

class FakeDojoClient:
    def __init__(self, findings: List[Dict[str, Any]]):
        self._findings = findings
        self.fetch_calls = 0

    def fetch_findings(self, product_id=None, product_name=None, min_severity="High", page_size=100):
        self.fetch_calls += 1
        # Model the REAL API's server-side filtering: fetch_findings only ever
        # returns active, non-duplicate findings (active=true & duplicate=false).
        # A mitigated/inactive/duplicate finding is excluded here -- exactly
        # what the real DojoClient does. (The previous version of this fake
        # returned everything unfiltered, which is what let the old
        # "close on mitigation" test pass against an unreachable code path.)
        return [
            f
            for f in self._findings
            if f.get("active") is not False
            and f.get("is_mitigated") is not True
            and f.get("duplicate") is not True
        ]

    def get_finding_by_id(self, finding_id: int) -> Optional[Dict[str, Any]]:
        # Unlike fetch_findings, this returns the finding regardless of its
        # active/duplicate/mitigated state (mirrors GET /findings/{id}/),
        # or None if it has been removed from DefectDojo entirely.
        for f in self._findings:
            if f["id"] == finding_id:
                return f
        return None


class FakeGitHubClient:
    def __init__(self, raise_on_add_comment=False):
        self.created_issues: List[Dict[str, Any]] = []
        self.closed_issue_numbers: List[int] = []
        self.comments: List[Dict[str, Any]] = []
        self.raise_on_add_comment = raise_on_add_comment
        self.reopened_issue_numbers: List[int] = []
        # Ordered log of ("comment"|"close"|"reopen", issue_number) so tests can
        # assert the comment is posted before the close/reopen.
        self.call_order: List[tuple] = []
        self._next_issue_number = 100

    def create_issue(self, title, body, labels=None):
        self._next_issue_number += 1
        issue = {"number": self._next_issue_number, "title": title, "body": body, "labels": labels}
        self.created_issues.append(issue)
        return issue

    def close_issue(self, issue_number, reason="completed"):
        self.closed_issue_numbers.append(issue_number)
        self.call_order.append(("close", issue_number))
        return {"number": issue_number, "state": "closed", "state_reason": reason}

    def reopen_issue(self, issue_number):
        self.reopened_issue_numbers.append(issue_number)
        self.call_order.append(("reopen", issue_number))
        return {"number": issue_number, "state": "open"}

    def add_comment(self, issue_number, body):
        if self.raise_on_add_comment:
            # Simulate a transient GitHub failure on the comment call only.
            raise RuntimeError("simulated add_comment failure")
        self.comments.append({"issue_number": issue_number, "body": body})
        self.call_order.append(("comment", issue_number))
        return {"id": 1, "body": body}


class FakeConfig:
    """Minimal stand-in for config.Config with just the fields orchestrator uses."""

    def __init__(self):
        self.dojo_product_id = 1
        self.dojo_product_name = None
        self.min_severity = "High"
        self.dojo_api_url = "https://dojo.example.com"
        self.github_repo = "org/repo"


@pg_test_utils.requires_pg
class OneWaySyncIdempotencyTest(unittest.TestCase):
    """
    Proves that a finding already present in the mapping store does NOT
    trigger a second create_issue call, even across repeated orchestrator
    runs (the core idempotency guarantee of the bridge).
    """

    def setUp(self):
        self.store = pg_test_utils.make_store()
        pg_test_utils.reset(self.store)
        self.finding = {
            "id": 555,
            "title": "Hardcoded AWS secret key",
            "description": "Secret detected by TruffleHog.",
            "severity": "Critical",
            "cwe": None,
            "file_path": "infra/main.tf",
            "component_name": None,
            "component_version": None,
            "found_by": ["TruffleHog Scan"],
            "duplicate": False,
            "duplicate_finding": None,
            "active": True,
            "is_mitigated": False,
            "created": "2024-01-01T00:00:00Z",
        }

    def tearDown(self):
        self.store.close()

    def test_second_run_does_not_recreate_issue(self):
        # Import locally to avoid orchestrator's module-level logging setup
        # interfering with other test modules at import time.
        from orchestrator import run_one_way_sync

        dojo = FakeDojoClient([self.finding])
        github = FakeGitHubClient()
        cfg = FakeConfig()

        # First run: no mapping exists yet -> exactly one issue created.
        summary1 = run_one_way_sync(cfg, dojo, github, self.store)
        self.assertEqual(summary1.issues_created, 1)
        self.assertEqual(len(github.created_issues), 1)
        self.assertIsNotNone(self.store.get_mapping(555))

        # Second run: mapping now exists -> create_issue must NOT be called again.
        summary2 = run_one_way_sync(cfg, dojo, github, self.store)
        self.assertEqual(summary2.issues_created, 0)
        self.assertEqual(summary2.duplicates_skipped, 1)
        self.assertEqual(len(github.created_issues), 1)  # still just the one

    def test_mitigated_finding_closes_open_mapped_issue(self):
        from orchestrator import run_one_way_sync

        dojo = FakeDojoClient([self.finding])
        github = FakeGitHubClient()
        cfg = FakeConfig()

        run_one_way_sync(cfg, dojo, github, self.store)  # creates issue #101

        # Now the finding becomes mitigated in DefectDojo.
        self.finding["is_mitigated"] = True
        summary = run_one_way_sync(cfg, dojo, github, self.store)

        self.assertEqual(summary.issues_closed, 1)
        self.assertEqual(len(github.closed_issue_numbers), 1)
        self.assertEqual(self.store.get_mapping(555).status, STATUS_CLOSED)

        # Running again should not try to close it a second time.
        summary_again = run_one_way_sync(cfg, dojo, github, self.store)
        self.assertEqual(summary_again.issues_closed, 0)
        self.assertEqual(len(github.closed_issue_numbers), 1)


@pg_test_utils.requires_pg
class OneWayCloseCommentTest(unittest.TestCase):
    """
    Covers the reason-specific comment posted when run_one_way_sync
    auto-closes a GitHub issue because its DefectDojo finding became
    mitigated / no longer active.
    """

    def setUp(self):
        self.store = pg_test_utils.make_store()
        pg_test_utils.reset(self.store)
        self.finding = {
            "id": 555,
            "title": "Hardcoded AWS secret key",
            "description": "Secret detected by TruffleHog.",
            "severity": "Critical",
            "cwe": None,
            "file_path": "infra/main.tf",
            "component_name": None,
            "component_version": None,
            "found_by": ["TruffleHog Scan"],
            "duplicate": False,
            "duplicate_finding": None,
            "active": True,
            "is_mitigated": False,
            "created": "2024-01-01T00:00:00Z",
        }

    def tearDown(self):
        self.store.close()

    def test_mitigated_finding_comments_then_closes(self):
        from orchestrator import run_one_way_sync

        dojo = FakeDojoClient([self.finding])
        github = FakeGitHubClient()
        cfg = FakeConfig()

        run_one_way_sync(cfg, dojo, github, self.store)  # creates the issue

        self.finding["is_mitigated"] = True
        summary = run_one_way_sync(cfg, dojo, github, self.store)

        self.assertEqual(summary.issues_closed, 1)
        # A single comment posted, with the mitigated-specific reason.
        self.assertEqual(len(github.comments), 1)
        self.assertIn("mitigated", github.comments[0]["body"].lower())
        # Comment came before the close in the timeline.
        self.assertEqual(
            github.call_order,
            [("comment", 101), ("close", 101)],
        )

    def test_inactive_finding_comments_then_closes(self):
        from orchestrator import run_one_way_sync

        dojo = FakeDojoClient([self.finding])
        github = FakeGitHubClient()
        cfg = FakeConfig()

        run_one_way_sync(cfg, dojo, github, self.store)

        # No longer detected on re-scan: active=false but not explicitly mitigated.
        self.finding["active"] = False
        self.finding["is_mitigated"] = False
        summary = run_one_way_sync(cfg, dojo, github, self.store)

        self.assertEqual(summary.issues_closed, 1)
        self.assertEqual(len(github.comments), 1)
        body = github.comments[0]["body"].lower()
        self.assertIn("no longer", body)
        self.assertIn("active", body)
        # Distinct from the mitigated wording.
        self.assertNotIn("mitigated", body)
        self.assertEqual(
            github.call_order,
            [("comment", 101), ("close", 101)],
        )

    def test_comment_failure_still_closes_issue(self):
        from orchestrator import run_one_way_sync

        dojo = FakeDojoClient([self.finding])
        # First run creates the issue (needs a working add_comment=off path).
        github = FakeGitHubClient()
        cfg = FakeConfig()
        run_one_way_sync(cfg, dojo, github, self.store)

        # Now make add_comment blow up and mitigate the finding.
        github.raise_on_add_comment = True
        self.finding["is_mitigated"] = True
        summary = run_one_way_sync(cfg, dojo, github, self.store)

        # Comment failed (none recorded) but the close still happened...
        self.assertEqual(github.comments, [])
        self.assertEqual(github.closed_issue_numbers, [101])
        # ...mapping still updated to closed, and no exception propagated.
        self.assertEqual(self.store.get_mapping(555).status, STATUS_CLOSED)
        self.assertEqual(summary.issues_closed, 1)
        self.assertEqual(summary.errors, [])

    def test_create_issue_path_posts_no_comment(self):
        from orchestrator import run_one_way_sync

        dojo = FakeDojoClient([self.finding])
        github = FakeGitHubClient()
        cfg = FakeConfig()

        summary = run_one_way_sync(cfg, dojo, github, self.store)

        # Issue created, but the create path must not post any comment.
        self.assertEqual(summary.issues_created, 1)
        self.assertEqual(len(github.created_issues), 1)
        self.assertEqual(github.comments, [])
        self.assertEqual(github.call_order, [])


def _make_finding(finding_id=555, active=True, is_mitigated=False, duplicate=False):
    return {
        "id": finding_id,
        "title": "Hardcoded AWS secret key",
        "description": "Secret detected by TruffleHog.",
        "severity": "Critical",
        "cwe": None,
        "file_path": "infra/main.tf",
        "component_name": None,
        "component_version": None,
        "found_by": ["TruffleHog Scan"],
        "duplicate": duplicate,
        "duplicate_finding": None,
        "active": active,
        "is_mitigated": is_mitigated,
        "created": "2024-01-01T00:00:00Z",
    }


@pg_test_utils.requires_pg
class ResolutionCloseViaStateCheckTest(unittest.TestCase):
    """
    Verifies the fixed resolution-close path: a finding that has resolved is
    EXCLUDED from fetch_findings() (active-only), so the close is driven by the
    per-open-mapping live-state check via get_finding_by_id(), not the fetch
    loop. Seeds the open mapping directly to isolate this path.
    """

    def setUp(self):
        self.store = pg_test_utils.make_store()
        pg_test_utils.reset(self.store)
        self.cfg = FakeConfig()
        # An issue was created for finding 555 on some prior run.
        self.store.create_mapping(
            dojo_finding_id=555, github_issue_number=101, github_repo="org/repo",
            status=STATUS_OPEN,
        )

    def tearDown(self):
        self.store.close()

    def test_open_mapping_with_now_mitigated_finding_is_closed(self):
        from orchestrator import run_one_way_sync

        # Finding is mitigated -> excluded from fetch, visible via get_finding_by_id.
        mitigated = _make_finding(555, active=True, is_mitigated=True)
        dojo = FakeDojoClient([mitigated])
        github = FakeGitHubClient()

        summary = run_one_way_sync(self.cfg, dojo, github, self.store)

        # Fetch returned nothing usable; close happened via the state-check path.
        self.assertEqual(dojo.fetch_calls, 1)
        self.assertEqual(github.closed_issue_numbers, [101])
        self.assertEqual(self.store.get_mapping(555).status, STATUS_CLOSED)
        self.assertEqual(summary.issues_closed, 1)
        self.assertEqual(summary.stale_closed, 0)
        # Comment posted before close, with mitigated-specific wording.
        self.assertEqual(github.call_order, [("comment", 101), ("close", 101)])
        self.assertIn("mitigated", github.comments[0]["body"].lower())

    def test_open_mapping_with_inactive_finding_is_closed(self):
        from orchestrator import run_one_way_sync

        inactive = _make_finding(555, active=False, is_mitigated=False)
        dojo = FakeDojoClient([inactive])
        github = FakeGitHubClient()

        summary = run_one_way_sync(self.cfg, dojo, github, self.store)

        self.assertEqual(github.closed_issue_numbers, [101])
        self.assertEqual(self.store.get_mapping(555).status, STATUS_CLOSED)
        self.assertEqual(summary.issues_closed, 1)
        self.assertEqual(summary.stale_closed, 0)
        body = github.comments[0]["body"].lower()
        self.assertIn("no longer", body)
        self.assertNotIn("mitigated", body)

    def test_open_mapping_with_deleted_finding_is_closed_as_stale(self):
        from orchestrator import run_one_way_sync

        # DefectDojo has no such finding anymore -> get_finding_by_id -> None.
        dojo = FakeDojoClient([])
        github = FakeGitHubClient()

        summary = run_one_way_sync(self.cfg, dojo, github, self.store)

        self.assertEqual(github.closed_issue_numbers, [101])
        self.assertEqual(self.store.get_mapping(555).status, STATUS_CLOSED)
        # Counted distinctly as a stale close, not a normal resolution close.
        self.assertEqual(summary.stale_closed, 1)
        self.assertEqual(summary.issues_closed, 0)
        self.assertIn("stale", github.comments[0]["body"].lower())

    def test_open_mapping_with_still_active_finding_stays_open(self):
        from orchestrator import run_one_way_sync

        active = _make_finding(555, active=True, is_mitigated=False)
        dojo = FakeDojoClient([active])
        github = FakeGitHubClient()

        summary = run_one_way_sync(self.cfg, dojo, github, self.store)

        # Finding is in the active fetch -> skipped by state-check, no close,
        # no redundant get_finding_by_id-driven close, no comment.
        self.assertEqual(github.closed_issue_numbers, [])
        self.assertEqual(self.store.get_mapping(555).status, STATUS_OPEN)
        self.assertEqual(summary.issues_closed, 0)
        self.assertEqual(summary.stale_closed, 0)
        self.assertEqual(summary.duplicates_skipped, 1)
        self.assertEqual(github.comments, [])

    def test_now_duplicate_but_still_active_finding_stays_open(self):
        from orchestrator import run_one_way_sync

        # Finding became a duplicate (so excluded from fetch) but is still
        # active and not mitigated -> NOT a resolution -> issue stays open.
        dup = _make_finding(555, active=True, is_mitigated=False, duplicate=True)
        dojo = FakeDojoClient([dup])
        github = FakeGitHubClient()

        summary = run_one_way_sync(self.cfg, dojo, github, self.store)

        self.assertEqual(github.closed_issue_numbers, [])
        self.assertEqual(self.store.get_mapping(555).status, STATUS_OPEN)
        self.assertEqual(summary.issues_closed, 0)
        self.assertEqual(summary.stale_closed, 0)


@pg_test_utils.requires_pg
class RecurrenceReopenTest(unittest.TestCase):
    """
    Fix 4 (Option B): a finding that recurs active in DefectDojo after its
    issue was closed must reopen the GitHub issue and re-track it.
    """

    def setUp(self):
        self.store = pg_test_utils.make_store()
        pg_test_utils.reset(self.store)
        self.cfg = FakeConfig()
        # A prior run closed the issue for finding 555.
        self.store.create_mapping(
            dojo_finding_id=555, github_issue_number=101, github_repo="org/repo",
            status=STATUS_CLOSED,
        )

    def tearDown(self):
        self.store.close()

    def test_recurred_active_finding_reopens_closed_issue(self):
        from orchestrator import run_one_way_sync

        # Finding is active again -> appears in fetch with a CLOSED mapping.
        recurred = _make_finding(555, active=True, is_mitigated=False)
        dojo = FakeDojoClient([recurred])
        github = FakeGitHubClient()

        summary = run_one_way_sync(self.cfg, dojo, github, self.store)

        # Reopened (not created), mapping flipped back to open, comment posted.
        self.assertEqual(github.reopened_issue_numbers, [101])
        self.assertEqual(summary.issues_reopened, 1)
        self.assertEqual(summary.issues_created, 0)
        self.assertEqual(self.store.get_mapping(555).status, STATUS_OPEN)
        self.assertEqual(github.call_order, [("comment", 101), ("reopen", 101)])
        self.assertIn("recur", github.comments[0]["body"].lower())
        # Must not then be re-closed by the phase-2 state check in the same run.
        self.assertEqual(github.closed_issue_numbers, [])


if __name__ == "__main__":
    unittest.main()
