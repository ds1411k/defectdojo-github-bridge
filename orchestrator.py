"""
Main sync orchestration for defectdojo-github-bridge.

Run as: python orchestrator.py

Performs, in order:
  1. One-way sync (DefectDojo -> GitHub): create issues for newly-seen
     deduplicated findings, and close issues (with an explanatory comment)
     for findings that have since been mitigated/deactivated in DefectDojo.
  2. Two-way sync (GitHub -> DefectDojo): mirror developer-driven GitHub
     state changes back to DefectDojo -- false-positive closures and issue
     reopens are written back so the two systems don't drift; ambiguous
     manual closes are flagged with a comment only.

Intended to be invoked on a schedule (cron), not as a long-running daemon.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from config import Config, ConfigError, load_config
from dojo_client import DojoClient, DojoApiError
from github_client import (
    FALSE_POSITIVE_LABEL,
    GitHubApiError,
    GitHubClient,
    issue_has_label,
)
from issue_formatter import build_issue_body, build_issue_labels, build_issue_title
from mapping_store import MappingStore, STATUS_CLOSED, STATUS_OPEN

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("orchestrator")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class OneWaySyncSummary:
    findings_fetched: int = 0
    issues_created: int = 0
    # Closed because DefectDojo reports the finding mitigated/inactive, detected
    # via the per-open-mapping live-state check (not via the active-only fetch).
    issues_closed: int = 0
    # Closed because the finding no longer exists in DefectDojo (deleted/404).
    stale_closed: int = 0
    # Reopened because a previously-closed finding recurred (active again).
    issues_reopened: int = 0
    duplicates_skipped: int = 0
    errors: List[str] = field(default_factory=list)

    def log(self) -> None:
        logger.info(
            "One-way sync summary: findings_fetched=%s issues_created=%s "
            "issues_closed=%s stale_closed=%s issues_reopened=%s "
            "duplicates_skipped=%s errors=%s",
            self.findings_fetched,
            self.issues_created,
            self.issues_closed,
            self.stale_closed,
            self.issues_reopened,
            self.duplicates_skipped,
            len(self.errors),
        )
        for err in self.errors:
            logger.error("  - %s", err)


@dataclass
class TwoWaySyncSummary:
    issues_checked: int = 0
    mismatches_found: int = 0
    false_positives_marked: int = 0
    reopened_synced: int = 0
    errors: List[str] = field(default_factory=list)

    def log(self) -> None:
        logger.info(
            "Two-way sync summary: issues_checked=%s mismatches_found=%s "
            "false_positives_marked=%s reopened_synced=%s errors=%s",
            self.issues_checked,
            self.mismatches_found,
            self.false_positives_marked,
            self.reopened_synced,
            len(self.errors),
        )
        for err in self.errors:
            logger.error("  - %s", err)


def run_one_way_sync(
    cfg: Config,
    dojo: DojoClient,
    github: GitHubClient,
    store: MappingStore,
) -> OneWaySyncSummary:
    """
    DefectDojo -> GitHub sync.

    Relies entirely on DefectDojo's own dedup (active=true, duplicate=false,
    enforced inside dojo.fetch_findings) plus the local mapping store for
    idempotency. No fuzzy-matching or additional duplicate detection is
    performed here.
    """
    summary = OneWaySyncSummary()

    try:
        findings = dojo.fetch_findings(
            product_id=cfg.dojo_product_id,
            product_name=cfg.dojo_product_name,
            min_severity=cfg.min_severity,
        )
    except DojoApiError as exc:
        summary.errors.append(f"Failed to fetch findings from DefectDojo: {exc}")
        summary.log()
        return summary

    summary.findings_fetched = len(findings)

    # Phase 1: process the active, non-duplicate findings the fetch returned.
    # Create issues for unmapped findings, and reopen issues for findings that
    # have *recurred* (active again but whose mapping we had already closed).
    active_finding_ids = set()
    for finding in findings:
        finding_id = finding.get("id")
        active_finding_ids.add(finding_id)
        try:
            existing_mapping = store.get_mapping(finding_id)

            if existing_mapping is None:
                # Never synced before -- create exactly one GitHub issue.
                title = build_issue_title(finding)
                body = build_issue_body(finding, cfg.dojo_api_url)
                labels = build_issue_labels(finding)
                issue = github.create_issue(title=title, body=body, labels=labels)
                store.create_mapping(
                    dojo_finding_id=finding_id,
                    github_issue_number=issue["number"],
                    github_repo=cfg.github_repo,
                    status=STATUS_OPEN,
                )
                summary.issues_created += 1
                continue

            if existing_mapping.status == STATUS_CLOSED:
                # The finding is active in this fetch but we had previously
                # closed its issue -> the vulnerability has recurred. Reopen
                # the issue and re-track it. The trigger is DefectDojo's own
                # data (the finding being active again), never a unilateral
                # bridge decision.
                _reopen_recurred_finding(
                    github,
                    store,
                    summary,
                    finding_id,
                    existing_mapping.github_issue_number,
                )
                continue

            # Already mapped and open, and still active -> nothing to mirror.
            # (DefectDojo-confirmed dedup / previously-synced finding.)
            summary.duplicates_skipped += 1

        except (GitHubApiError, DojoApiError) as exc:
            summary.errors.append(f"Finding id={finding_id}: {exc}")
            logger.exception("Error processing finding id=%s", finding_id)
        except Exception as exc:  # noqa: BLE001 - one bad finding must not stop the run
            summary.errors.append(f"Finding id={finding_id}: unexpected error: {exc}")
            logger.exception("Unexpected error processing finding id=%s", finding_id)

    # Phase 2: close issues whose findings have resolved. A mitigated/inactive
    # (or deleted) finding is EXCLUDED from fetch_findings() above -- it's
    # filtered out by active=true & duplicate=false -- so it never appears in
    # phase 1. The only correct way to detect resolution is to check the live
    # state of the findings we still believe are open.
    _close_resolved_open_mappings(dojo, github, store, summary, active_finding_ids)

    summary.log()
    return summary


# --- Automated-comment templates (one-way sync) ---------------------------
_MITIGATED_CLOSE_COMMENT = (
    "**defectdojo-github-bridge:** Synced: DefectDojo reports this finding as "
    "mitigated. Closing issue."
)
_INACTIVE_CLOSE_COMMENT = (
    "**defectdojo-github-bridge:** Synced: DefectDojo no longer reports this "
    "finding as active. Closing issue."
)
_STALE_CLOSE_COMMENT = (
    "**defectdojo-github-bridge:** Synced: this finding no longer exists in "
    "DefectDojo; closing issue as stale."
)
_RECURRENCE_REOPEN_COMMENT = (
    "**defectdojo-github-bridge:** Synced: DefectDojo reports this finding as "
    "active again (recurred). Reopening issue."
)


def _post_comment_best_effort(
    github: GitHubClient, issue_number: int, finding_id: int, body: str
) -> None:
    """
    Post a comment, logging a warning on failure but never raising.

    Used so a comment failure can never prevent the accompanying close/reopen
    state change from proceeding. Posting happens before the state change so
    the comment lands in the issue timeline first.
    """
    try:
        github.add_comment(issue_number, body)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to post comment on issue #%s (finding id=%s); "
            "continuing with the state change anyway: %s",
            issue_number,
            finding_id,
            exc,
        )


def _reopen_recurred_finding(
    github: GitHubClient,
    store: MappingStore,
    summary: OneWaySyncSummary,
    finding_id: int,
    issue_number: int,
) -> None:
    """Reopen a GitHub issue for a DefectDojo finding that has recurred."""
    _post_comment_best_effort(github, issue_number, finding_id, _RECURRENCE_REOPEN_COMMENT)
    github.reopen_issue(issue_number)
    store.update_mapping(finding_id, status=STATUS_OPEN)
    summary.issues_reopened += 1
    logger.info(
        "Reopened GitHub issue #%s: DefectDojo finding id=%s has recurred (active again)",
        issue_number,
        finding_id,
    )


def _close_resolved_open_mappings(
    dojo: DojoClient,
    github: GitHubClient,
    store: MappingStore,
    summary: OneWaySyncSummary,
    active_finding_ids: set,
) -> None:
    """
    Close issues whose findings have resolved or disappeared in DefectDojo.

    COST TRADE-OFF: this makes one dojo.get_finding_by_id() call per currently
    open mapping that did NOT appear in this run's active fetch. That is the
    price of correctness -- a mitigated/inactive finding is excluded from
    fetch_findings() (active=true & duplicate=false), so a direct live-state
    lookup is the only way to notice it resolved. Mappings whose finding_id was
    in the active fetch are skipped entirely: we just saw them active, so they
    cannot be resolved.
    """
    for mapping in store.get_all_open_mappings():
        finding_id = mapping.dojo_finding_id
        issue_number = mapping.github_issue_number

        if finding_id in active_finding_ids:
            # Seen active (and non-duplicate) in this run's fetch -> not resolved.
            continue

        try:
            current = dojo.get_finding_by_id(finding_id)

            if current is None:
                # Finding no longer exists in DefectDojo (deleted). Treat this
                # the same as resolved and close the now-stale issue.
                logger.info(
                    "DefectDojo finding id=%s no longer exists; closing stale issue #%s",
                    finding_id,
                    issue_number,
                )
                _post_comment_best_effort(github, issue_number, finding_id, _STALE_CLOSE_COMMENT)
                github.close_issue(issue_number, reason="completed")
                store.update_mapping(finding_id, status=STATUS_CLOSED)
                summary.stale_closed += 1
                continue

            is_resolved = (
                current.get("is_mitigated") is True or current.get("active") is False
            )
            if not is_resolved:
                # Still active (it may now be a duplicate, but that is not a
                # resolution) -> leave the issue open.
                continue

            if current.get("is_mitigated") is True:
                comment = _MITIGATED_CLOSE_COMMENT
            else:
                comment = _INACTIVE_CLOSE_COMMENT

            _post_comment_best_effort(github, issue_number, finding_id, comment)
            github.close_issue(issue_number, reason="completed")
            store.update_mapping(finding_id, status=STATUS_CLOSED)
            summary.issues_closed += 1
            logger.info(
                "Closed GitHub issue #%s: DefectDojo finding id=%s is resolved "
                "(is_mitigated=%s, active=%s)",
                issue_number,
                finding_id,
                current.get("is_mitigated"),
                current.get("active"),
            )

        except (GitHubApiError, DojoApiError) as exc:
            summary.errors.append(f"Finding id={finding_id}: {exc}")
            logger.exception("Error closing resolved finding id=%s", finding_id)
        except Exception as exc:  # noqa: BLE001 - one bad mapping must not stop the run
            summary.errors.append(f"Finding id={finding_id}: unexpected error: {exc}")
            logger.exception("Unexpected error closing resolved finding id=%s", finding_id)


def _load_last_sync_timestamp(path: str) -> str:
    """
    Return the ISO 8601 timestamp of the last two-way sync check, read from
    a small local JSON state file. Defaults to now-24h on first run so we
    have a bounded initial lookback window instead of scanning full history.
    """
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            ts = data.get("last_two_way_sync_at")
            if ts:
                return ts
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Could not read last-sync state file %s: %s", path, exc)

    from datetime import timedelta

    return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()


def _save_last_sync_timestamp(path: str, timestamp: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"last_two_way_sync_at": timestamp}, fh)
    except OSError as exc:
        logger.warning("Could not write last-sync state file %s: %s", path, exc)


def run_two_way_sync(
    cfg: Config,
    dojo: DojoClient,
    github: GitHubClient,
    store: MappingStore,
) -> TwoWaySyncSummary:
    """
    GitHub -> DefectDojo state-awareness check. Handles both directions of
    manual GitHub state change in a single pass:

    Step 1 -- recently *closed* issues (via list_recently_closed). For each
    that carries a dojo_finding_id marker with a still-"open" mapping:

    * If the issue is labelled `false-positive`, this is treated as an
      explicit developer signal: the finding is marked false_positive (and
      inactive) back in DefectDojo so its dedup engine suppresses future
      recurrences, the mapping is closed, and a confirmation comment is
      posted.
    * Otherwise (an ambiguous manual close with no label), we only read
      DefectDojo's current state: if it already agrees the finding is
      resolved/mitigated we quietly sync the mapping to closed; if it still
      shows the finding active we log the mismatch and comment on the issue,
      without writing anything back.

    Step 2 -- *reopened* issues. Any mapping whose status is "closed" but
    whose GitHub issue is currently open (cross-referenced against
    github.list_all_open, avoiding per-issue Events API calls) is a reopen:
    we mark the finding active again in DefectDojo (clearing any prior
    false_positive/mitigated flags), flip the mapping back to "open", and
    post a confirmation comment.
    """
    summary = TwoWaySyncSummary()

    since = _load_last_sync_timestamp(cfg.last_sync_state_path)
    run_started_at = _utcnow_iso()

    try:
        closed_issues = github.list_recently_closed(since=since)
    except GitHubApiError as exc:
        summary.errors.append(f"Failed to list recently closed GitHub issues: {exc}")
        summary.log()
        return summary

    for issue in closed_issues:
        issue_number = issue.get("number")
        try:
            finding_id = github.extract_finding_id_from_issue(issue)
            if finding_id is None:
                # Not a bridge-managed issue (no marker) -- skip silently.
                continue

            summary.issues_checked += 1

            mapping = store.get_mapping(finding_id)
            if mapping is None:
                logger.warning(
                    "Issue #%s references dojo_finding_id=%s with no local mapping "
                    "(possibly created outside the bridge); skipping",
                    issue_number,
                    finding_id,
                )
                continue

            if mapping.status == STATUS_CLOSED:
                # Bridge already knows about this closure (it closed the
                # issue itself in the one-way sync). Nothing to flag.
                continue

            # False-positive write-back takes priority over the live-state
            # check: an explicit false-positive label is a deliberate signal
            # from a developer, so we act on it regardless of DefectDojo's
            # current view of the finding.
            if issue_has_label(issue, FALSE_POSITIVE_LABEL):
                try:
                    dojo.mark_false_positive(finding_id)
                except DojoApiError as exc:
                    # Leave the mapping "open" so this is retried next run;
                    # don't comment (nothing was synced) and don't let this
                    # kill the loop.
                    summary.errors.append(
                        f"Issue #{issue_number}: failed to mark finding "
                        f"id={finding_id} as false positive: {exc}"
                    )
                    logger.warning(
                        "Failed to mark finding id=%s (issue #%s) as false positive; "
                        "leaving mapping open for retry: %s",
                        finding_id,
                        issue_number,
                        exc,
                    )
                    continue

                store.update_mapping(finding_id, status=STATUS_CLOSED)
                summary.false_positives_marked += 1
                logger.info(
                    "Marked finding id=%s as false positive in DefectDojo "
                    "(triggered by closed GitHub issue #%s)",
                    finding_id,
                    issue_number,
                )
                github.add_comment(
                    issue_number,
                    "**defectdojo-github-bridge:** Synced: marked as False Positive in "
                    "DefectDojo. Future recurrences of this finding will be automatically "
                    "suppressed.",
                )
                continue

            # No false-positive label -> ambiguous manual close. Fall back to
            # checking current DefectDojo state; never write back in this branch.
            current_finding = dojo.get_finding_by_id(finding_id)
            if current_finding is None:
                logger.warning(
                    "dojo_finding_id=%s (issue #%s) no longer exists in DefectDojo",
                    finding_id,
                    issue_number,
                )
                continue

            is_resolved_in_dojo = (
                current_finding.get("is_mitigated") is True
                or current_finding.get("active") is False
            )

            if is_resolved_in_dojo:
                # Human closed it, and DefectDojo agrees it's resolved. Bring
                # the mapping store in line with reality, and leave an audit
                # comment so that no automated mapping-status change is silent.
                store.update_mapping(finding_id, status=STATUS_CLOSED)
                github.add_comment(
                    issue_number,
                    "**defectdojo-github-bridge:** Synced: issue was already closed and "
                    "DefectDojo confirms this finding is resolved. Mapping updated.",
                )
                continue

            # Mismatch: human closed the issue, but DefectDojo still
            # considers the finding active. Detect and log only -- no
            # DefectDojo write-back, no auto-reopen.
            summary.mismatches_found += 1
            message = (
                f"Mismatch: GitHub issue #{issue_number} was manually closed but "
                f"DefectDojo finding id={finding_id} is still active "
                f"(active={current_finding.get('active')}, "
                f"is_mitigated={current_finding.get('is_mitigated')})."
            )
            logger.warning(message)
            github.add_comment(
                issue_number,
                "**defectdojo-github-bridge:** This issue was closed manually, but the "
                f"corresponding DefectDojo finding (id={finding_id}) is still marked "
                "active and not mitigated. Please confirm whether this finding was "
                "actually resolved and update DefectDojo accordingly.",
            )

        except (GitHubApiError, DojoApiError) as exc:
            summary.errors.append(f"Issue #{issue_number}: {exc}")
            logger.exception("Error during two-way sync for issue #%s", issue_number)
        except Exception as exc:  # noqa: BLE001
            summary.errors.append(f"Issue #{issue_number}: unexpected error: {exc}")
            logger.exception("Unexpected error during two-way sync for issue #%s", issue_number)

    # ------------------------------------------------------------------
    # Step 2: reopen detection.
    #
    # A mapping we track as "closed" whose GitHub issue is now open means a
    # developer manually reopened it -> reactivate the finding in DefectDojo.
    # We detect this by cross-referencing our closed mappings against the set
    # of currently-open GitHub issue numbers, which avoids an Events API call
    # per issue. Issues handled in step 1 (false-positive / silent close)
    # were *closed* on GitHub, so they don't appear here and aren't
    # reprocessed within the same run.
    # ------------------------------------------------------------------
    _run_reopen_detection(cfg, dojo, github, store, summary)

    _save_last_sync_timestamp(cfg.last_sync_state_path, run_started_at)
    summary.log()
    return summary


def _run_reopen_detection(
    cfg: Config,
    dojo: DojoClient,
    github: GitHubClient,
    store: MappingStore,
    summary: TwoWaySyncSummary,
) -> None:
    """
    Detect GitHub issues reopened since the bridge closed them and reactivate
    the corresponding DefectDojo findings. Mutates `summary` in place.
    """
    try:
        open_issues = github.list_all_open()
    except GitHubApiError as exc:
        summary.errors.append(f"Failed to list open GitHub issues for reopen detection: {exc}")
        logger.warning("Reopen detection skipped: %s", exc)
        return

    open_issue_numbers = {issue.get("number") for issue in open_issues}
    closed_mappings = store.get_all_closed_mappings()

    for mapping in closed_mappings:
        finding_id = mapping.dojo_finding_id
        issue_number = mapping.github_issue_number
        try:
            if issue_number not in open_issue_numbers:
                # Still closed on GitHub -> nothing to do.
                continue

            # Issue is open on GitHub but closed in our store -> a reopen.
            try:
                dojo.mark_active(finding_id)
            except DojoApiError as exc:
                # Leave the mapping "closed" so this is retried next run;
                # don't comment (nothing was synced) and don't kill the loop.
                summary.errors.append(
                    f"Issue #{issue_number}: failed to reactivate finding "
                    f"id={finding_id}: {exc}"
                )
                logger.warning(
                    "Failed to reactivate finding id=%s (reopened issue #%s); "
                    "leaving mapping closed for retry: %s",
                    finding_id,
                    issue_number,
                    exc,
                )
                continue

            store.update_mapping(finding_id, status=STATUS_OPEN)
            summary.reopened_synced += 1
            logger.info(
                "Reactivated finding id=%s in DefectDojo (triggered by reopened "
                "GitHub issue #%s)",
                finding_id,
                issue_number,
            )
            github.add_comment(
                issue_number,
                "**defectdojo-github-bridge:** Synced: issue reopened, finding marked "
                "active again in DefectDojo.",
            )

        except (GitHubApiError, DojoApiError) as exc:
            summary.errors.append(f"Issue #{issue_number}: {exc}")
            logger.exception("Error during reopen detection for issue #%s", issue_number)
        except Exception as exc:  # noqa: BLE001
            summary.errors.append(f"Issue #{issue_number}: unexpected error: {exc}")
            logger.exception("Unexpected error during reopen detection for issue #%s", issue_number)


def main() -> int:
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    dojo = DojoClient(
        api_url=cfg.dojo_api_url,
        api_token=cfg.dojo_api_token,
        max_retries=cfg.http_max_retries,
        backoff_base_seconds=cfg.http_backoff_base_seconds,
        timeout_seconds=cfg.http_timeout_seconds,
    )
    github = GitHubClient(
        token=cfg.github_token,
        owner=cfg.github_owner,
        repo=cfg.github_repo,
        max_retries=cfg.http_max_retries,
        backoff_base_seconds=cfg.http_backoff_base_seconds,
        timeout_seconds=cfg.http_timeout_seconds,
    )

    with MappingStore(
        host=cfg.db_host,
        port=cfg.db_port,
        dbname=cfg.db_name,
        user=cfg.db_user,
        password=cfg.db_password,
        sslmode=cfg.db_sslmode,
    ) as store:
        logger.info("Starting one-way sync (DefectDojo -> GitHub)")
        one_way_summary = run_one_way_sync(cfg, dojo, github, store)

        logger.info("Starting two-way sync detection (GitHub -> DefectDojo awareness)")
        two_way_summary = run_two_way_sync(cfg, dojo, github, store)

    had_errors = bool(one_way_summary.errors or two_way_summary.errors)
    return 1 if had_errors else 0


if __name__ == "__main__":
    sys.exit(main())
