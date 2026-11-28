"""
Unit tests for the two-way sync path in orchestrator.run_two_way_sync,
focused on false-positive write-back and reopen detection. The mapping store
is a real throwaway Postgres DB (configured via BRIDGE_TEST_DB_* env vars);
the DefectDojo/GitHub clients are fakes. When no test DB is configured these
classes are skipped.
"""
import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional

from dojo_client import DojoApiError
from issue_formatter import build_marker
from mapping_store import MappingStore, STATUS_CLOSED, STATUS_OPEN

try:
    from tests import pg_test_utils
except ImportError:  # when the tests dir is the top-level package during discovery
    import pg_test_utils


class FakeDojoClient:
    """
    Stand-in for DojoClient exposing only the two-way sync surface:
    get_finding_by_id and mark_false_positive. Records calls so tests can
    assert exactly which path fired.
    """

    def __init__(
        self,
        findings_by_id=None,
        raise_on_mark_false_positive=False,
        raise_on_mark_active=False,
    ):
        self._findings_by_id = findings_by_id or {}
        self.raise_on_mark_false_positive = raise_on_mark_false_positive
        self.raise_on_mark_active = raise_on_mark_active
        self.mark_false_positive_calls: List[int] = []
        self.mark_active_calls: List[int] = []
        self.get_finding_by_id_calls: List[int] = []

    def get_finding_by_id(self, finding_id: int) -> Optional[Dict[str, Any]]:
        self.get_finding_by_id_calls.append(finding_id)
        return self._findings_by_id.get(finding_id)

    def mark_false_positive(self, finding_id: int) -> None:
        self.mark_false_positive_calls.append(finding_id)
        if self.raise_on_mark_false_positive:
            raise DojoApiError("simulated DefectDojo write failure")

    def mark_active(self, finding_id: int) -> None:
        self.mark_active_calls.append(finding_id)
        if self.raise_on_mark_active:
            raise DojoApiError("simulated DefectDojo reactivate failure")


class FakeGitHubClient:
    """Stand-in for GitHubClient covering the two-way sync surface."""

    def __init__(
        self,
        closed_issues: List[Dict[str, Any]],
        open_issues: Optional[List[Dict[str, Any]]] = None,
    ):
        self._closed_issues = closed_issues
        self._open_issues = open_issues or []
        self.comments: List[Dict[str, Any]] = []

    def list_recently_closed(self, since: str) -> List[Dict[str, Any]]:
        return list(self._closed_issues)

    def list_all_open(self, labels=None) -> List[Dict[str, Any]]:
        return list(self._open_issues)

    def add_comment(self, issue_number: int, body: str) -> Dict[str, Any]:
        self.comments.append({"issue_number": issue_number, "body": body})
        return {"id": 1, "body": body}

    @staticmethod
    def extract_finding_id_from_issue(issue: Dict[str, Any]) -> Optional[int]:
        # Mirror the real client: parse the hidden marker out of the body.
        from issue_formatter import extract_finding_id

        return extract_finding_id(issue.get("body"))


class FakeConfig:
    def __init__(self, last_sync_state_path: str):
        self.last_sync_state_path = last_sync_state_path
        self.dojo_api_url = "https://dojo.example.com"
        self.github_repo = "org/repo"


def _make_closed_issue(number: int, finding_id: int, labels: List[str]) -> Dict[str, Any]:
    return {
        "number": number,
        "state": "closed",
        "labels": labels,
        "body": f"Some issue body\n{build_marker(finding_id)}",
    }


def _make_open_issue(number: int, finding_id: int) -> Dict[str, Any]:
    return {
        "number": number,
        "state": "open",
        "labels": [],
        "body": f"Some issue body\n{build_marker(finding_id)}",
    }


@pg_test_utils.requires_pg
class TwoWaySyncFalsePositiveTest(unittest.TestCase):
    def setUp(self):
        self._state = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        self._state.close()
        # Start with a clean state file (removed) so first-run default applies.
        os.unlink(self._state.name)

        self.store = pg_test_utils.make_store()
        pg_test_utils.reset(self.store)
        self.cfg = FakeConfig(last_sync_state_path=self._state.name)

    def tearDown(self):
        self.store.close()
        if os.path.exists(self._state.name):
            os.unlink(self._state.name)

    def _seed_open_mapping(self, finding_id: int, issue_number: int):
        self.store.create_mapping(
            dojo_finding_id=finding_id,
            github_issue_number=issue_number,
            github_repo="org/repo",
            status=STATUS_OPEN,
        )

    def test_false_positive_label_triggers_writeback(self):
        from orchestrator import run_two_way_sync

        self._seed_open_mapping(finding_id=42, issue_number=7)
        issue = _make_closed_issue(number=7, finding_id=42, labels=["false-positive"])
        dojo = FakeDojoClient()
        github = FakeGitHubClient([issue])

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # mark_false_positive called with the correct finding id.
        self.assertEqual(dojo.mark_false_positive_calls, [42])
        # Mapping updated to closed.
        self.assertEqual(self.store.get_mapping(42).status, STATUS_CLOSED)
        # Confirmation comment posted on the issue.
        self.assertEqual(len(github.comments), 1)
        self.assertEqual(github.comments[0]["issue_number"], 7)
        self.assertIn("False Positive", github.comments[0]["body"])
        # Summary counter incremented; no live-state check needed for this branch.
        self.assertEqual(summary.false_positives_marked, 1)
        self.assertEqual(dojo.get_finding_by_id_calls, [])

    def test_false_positive_writeback_failure_leaves_mapping_open(self):
        from orchestrator import run_two_way_sync

        self._seed_open_mapping(finding_id=42, issue_number=7)
        issue = _make_closed_issue(number=7, finding_id=42, labels=["false-positive"])
        dojo = FakeDojoClient(raise_on_mark_false_positive=True)
        github = FakeGitHubClient([issue])

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # Attempted the write...
        self.assertEqual(dojo.mark_false_positive_calls, [42])
        # ...but mapping stays open for retry next run.
        self.assertEqual(self.store.get_mapping(42).status, STATUS_OPEN)
        # No confirmation comment (nothing was synced).
        self.assertEqual(github.comments, [])
        # Not counted as marked, error recorded, but no exception propagated.
        self.assertEqual(summary.false_positives_marked, 0)
        self.assertEqual(len(summary.errors), 1)

    def test_no_label_dojo_still_active_flags_mismatch_no_writeback(self):
        from orchestrator import run_two_way_sync

        self._seed_open_mapping(finding_id=42, issue_number=7)
        issue = _make_closed_issue(number=7, finding_id=42, labels=[])
        dojo = FakeDojoClient(
            findings_by_id={42: {"id": 42, "active": True, "is_mitigated": False}}
        )
        github = FakeGitHubClient([issue])

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # No write-back attempted.
        self.assertEqual(dojo.mark_false_positive_calls, [])
        # Live state was checked.
        self.assertEqual(dojo.get_finding_by_id_calls, [42])
        # Mismatch flagged with a comment; mapping stays open.
        self.assertEqual(summary.mismatches_found, 1)
        self.assertEqual(summary.false_positives_marked, 0)
        self.assertEqual(self.store.get_mapping(42).status, STATUS_OPEN)
        self.assertEqual(len(github.comments), 1)
        self.assertEqual(github.comments[0]["issue_number"], 7)

    def test_no_label_dojo_resolved_syncs_closed_no_writeback(self):
        from orchestrator import run_two_way_sync

        self._seed_open_mapping(finding_id=42, issue_number=7)
        issue = _make_closed_issue(number=7, finding_id=42, labels=[])
        dojo = FakeDojoClient(
            findings_by_id={42: {"id": 42, "active": False, "is_mitigated": True}}
        )
        github = FakeGitHubClient([issue])

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # No DefectDojo write-back, but live state checked and mapping synced
        # to closed -- and an audit comment is now posted (no silent changes).
        self.assertEqual(dojo.mark_false_positive_calls, [])
        self.assertEqual(dojo.get_finding_by_id_calls, [42])
        self.assertEqual(self.store.get_mapping(42).status, STATUS_CLOSED)
        # Neither a false positive nor a mismatch.
        self.assertEqual(summary.false_positives_marked, 0)
        self.assertEqual(summary.mismatches_found, 0)
        # Audit comment confirming the mapping was synced to closed.
        self.assertEqual(len(github.comments), 1)
        self.assertEqual(github.comments[0]["issue_number"], 7)
        self.assertIn("resolved", github.comments[0]["body"].lower())


@pg_test_utils.requires_pg
class TwoWaySyncReopenDetectionTest(unittest.TestCase):
    def setUp(self):
        self._state = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        self._state.close()
        os.unlink(self._state.name)

        self.store = pg_test_utils.make_store()
        pg_test_utils.reset(self.store)
        self.cfg = FakeConfig(last_sync_state_path=self._state.name)

    def tearDown(self):
        self.store.close()
        if os.path.exists(self._state.name):
            os.unlink(self._state.name)

    def _seed_mapping(self, finding_id: int, issue_number: int, status: str):
        self.store.create_mapping(
            dojo_finding_id=finding_id,
            github_issue_number=issue_number,
            github_repo="org/repo",
            status=status,
        )

    def test_closed_mapping_with_open_issue_is_reactivated(self):
        from orchestrator import run_two_way_sync

        # Mapping is closed in our store, but the GitHub issue is now open.
        self._seed_mapping(finding_id=42, issue_number=7, status=STATUS_CLOSED)
        open_issue = _make_open_issue(number=7, finding_id=42)
        dojo = FakeDojoClient()
        github = FakeGitHubClient(closed_issues=[], open_issues=[open_issue])

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # Finding reactivated with the correct id.
        self.assertEqual(dojo.mark_active_calls, [42])
        # Mapping flipped back to open.
        self.assertEqual(self.store.get_mapping(42).status, STATUS_OPEN)
        # Confirmation comment posted.
        self.assertEqual(len(github.comments), 1)
        self.assertEqual(github.comments[0]["issue_number"], 7)
        self.assertIn("reopened", github.comments[0]["body"])
        self.assertEqual(summary.reopened_synced, 1)

    def test_reactivate_failure_leaves_mapping_closed(self):
        from orchestrator import run_two_way_sync

        self._seed_mapping(finding_id=42, issue_number=7, status=STATUS_CLOSED)
        open_issue = _make_open_issue(number=7, finding_id=42)
        dojo = FakeDojoClient(raise_on_mark_active=True)
        github = FakeGitHubClient(closed_issues=[], open_issues=[open_issue])

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # Attempted the write...
        self.assertEqual(dojo.mark_active_calls, [42])
        # ...but mapping stays closed for retry next run.
        self.assertEqual(self.store.get_mapping(42).status, STATUS_CLOSED)
        # No comment posted (nothing was synced).
        self.assertEqual(github.comments, [])
        self.assertEqual(summary.reopened_synced, 0)
        self.assertEqual(len(summary.errors), 1)

    def test_closed_mapping_with_still_closed_issue_no_action(self):
        from orchestrator import run_two_way_sync

        # Mapping closed, and the issue is NOT in the open list -> still closed.
        self._seed_mapping(finding_id=42, issue_number=7, status=STATUS_CLOSED)
        dojo = FakeDojoClient()
        github = FakeGitHubClient(closed_issues=[], open_issues=[])

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # No reactivation, no false-positive detection on this path.
        self.assertEqual(dojo.mark_active_calls, [])
        self.assertEqual(dojo.mark_false_positive_calls, [])
        self.assertEqual(self.store.get_mapping(42).status, STATUS_CLOSED)
        self.assertEqual(github.comments, [])
        self.assertEqual(summary.reopened_synced, 0)

    def test_reopen_step_independent_of_false_positive_step(self):
        """
        A false-positive close (step 1) and a reopen (step 2) in the same run
        must not interfere: the FP-closed issue is closed on GitHub so it must
        not be reprocessed by the reopen step, and the reopened issue must be
        handled exactly once.
        """
        from orchestrator import run_two_way_sync

        # Finding 42: open mapping, closed issue with false-positive label (step 1).
        self._seed_mapping(finding_id=42, issue_number=7, status=STATUS_OPEN)
        fp_closed_issue = _make_closed_issue(number=7, finding_id=42, labels=["false-positive"])

        # Finding 99: closed mapping, issue now open again (step 2 reopen).
        self._seed_mapping(finding_id=99, issue_number=13, status=STATUS_CLOSED)
        reopened_issue = _make_open_issue(number=13, finding_id=99)

        dojo = FakeDojoClient()
        github = FakeGitHubClient(
            closed_issues=[fp_closed_issue],
            open_issues=[reopened_issue],
        )

        summary = run_two_way_sync(self.cfg, dojo, github, self.store)

        # Step 1 handled finding 42 exactly once.
        self.assertEqual(dojo.mark_false_positive_calls, [42])
        self.assertEqual(self.store.get_mapping(42).status, STATUS_CLOSED)

        # Step 2 handled finding 99 exactly once, and did NOT touch finding 42
        # (its GitHub issue #7 is closed, so it's absent from list_all_open).
        self.assertEqual(dojo.mark_active_calls, [99])
        self.assertEqual(self.store.get_mapping(99).status, STATUS_OPEN)

        self.assertEqual(summary.false_positives_marked, 1)
        self.assertEqual(summary.reopened_synced, 1)
        # One comment per action, on the right issues.
        commented_issues = sorted(c["issue_number"] for c in github.comments)
        self.assertEqual(commented_issues, [7, 13])


if __name__ == "__main__":
    unittest.main()
