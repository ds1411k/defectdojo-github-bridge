"""
GitHub Issues client (REST API v3), scoped to a single repo.

Handles primary+secondary rate limiting (403 with rate limit headers) and
transient 5xx errors with backoff/retry. All write operations are simple,
single-purpose calls -- no batching -- so partial failures in the
orchestrator's loop don't cascade.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

import requests

from issue_formatter import extract_finding_id

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {500, 502, 503, 504}
STATE_OPEN = "open"
STATE_CLOSED = "closed"

# Label a developer applies to a GitHub issue to signal "this finding is a
# false positive". Detected during two-way sync and written back to
# DefectDojo so its dedup engine suppresses future recurrences.
FALSE_POSITIVE_LABEL = "false-positive"


class GitHubApiError(RuntimeError):
    """Raised for unrecoverable GitHub API errors (e.g. auth failures)."""


def normalize_labels(issue: Dict[str, Any]) -> List[str]:
    """
    Return an issue's labels as a flat list of label-name strings.

    GitHub returns labels as objects ({"name": ..., "color": ...}), but the
    API also permits plain strings in some payloads. Normalizing here means
    downstream code can check for a label without an extra API call per
    issue and without caring which shape came back.
    """
    normalized: List[str] = []
    for label in issue.get("labels") or []:
        if isinstance(label, dict):
            name = label.get("name")
            if name:
                normalized.append(str(name))
        elif label is not None:
            normalized.append(str(label))
    return normalized


def issue_has_label(issue: Dict[str, Any], label_name: str) -> bool:
    """Case-insensitive check for whether an issue carries a given label."""
    target = label_name.lower()
    return any(name.lower() == target for name in normalize_labels(issue))


class GitHubClient:
    def __init__(
        self,
        token: str,
        owner: str,
        repo: str,
        max_retries: int = 5,
        backoff_base_seconds: float = 1.0,
        timeout_seconds: float = 30.0,
        api_base_url: str = "https://api.github.com",
        session: Optional[requests.Session] = None,
    ):
        self.token = token
        self.owner = owner
        self.repo = repo
        self.max_retries = max_retries
        self.backoff_base_seconds = backoff_base_seconds
        self.timeout_seconds = timeout_seconds
        self.api_base_url = api_base_url.rstrip("/")
        self.session = session or requests.Session()

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _issues_url(self, suffix: str = "") -> str:
        return f"{self.api_base_url}/repos/{self.owner}/{self.repo}/issues{suffix}"

    def _request_with_retries(self, method: str, url: str, **kwargs) -> requests.Response:
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self.session.request(
                    method, url, timeout=self.timeout_seconds, **kwargs
                )
            except requests.RequestException as exc:
                if attempt > self.max_retries:
                    raise GitHubApiError(
                        f"Network error calling GitHub after {attempt} attempts: {exc}"
                    ) from exc
                sleep_for = self.backoff_base_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "Network error calling GitHub (%s), retrying in %.1fs (attempt %s/%s)",
                    exc,
                    sleep_for,
                    attempt,
                    self.max_retries,
                )
                time.sleep(sleep_for)
                continue

            if response.status_code == 401:
                raise GitHubApiError(
                    "GitHub authentication failed (HTTP 401). Check GITHUB_TOKEN."
                )

            if response.status_code == 403:
                remaining = response.headers.get("X-RateLimit-Remaining")
                reset_at = response.headers.get("X-RateLimit-Reset")
                retry_after_header = response.headers.get("Retry-After")
                if remaining == "0" or retry_after_header is not None:
                    if attempt > self.max_retries:
                        raise GitHubApiError(
                            f"GitHub rate limit exceeded after {attempt} attempts"
                        )
                    if retry_after_header is not None:
                        sleep_for = float(retry_after_header)
                    elif reset_at is not None:
                        sleep_for = max(float(reset_at) - time.time(), 1.0)
                    else:
                        sleep_for = self.backoff_base_seconds * (2 ** (attempt - 1))
                    logger.warning(
                        "GitHub rate limit hit, sleeping %.1fs before retry (attempt %s/%s)",
                        sleep_for,
                        attempt,
                        self.max_retries,
                    )
                    time.sleep(sleep_for)
                    continue
                # 403 that isn't rate-limit related (e.g. permissions) -- not retryable.
                raise GitHubApiError(
                    f"GitHub API returned 403 (not rate-limit related): {response.text[:500]}"
                )

            if response.status_code in _RETRYABLE_STATUS_CODES:
                if attempt > self.max_retries:
                    raise GitHubApiError(
                        f"GitHub API returned HTTP {response.status_code} after "
                        f"{attempt} attempts: {response.text[:500]}"
                    )
                sleep_for = self.backoff_base_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "GitHub API returned HTTP %s, retrying in %.1fs (attempt %s/%s)",
                    response.status_code,
                    sleep_for,
                    attempt,
                    self.max_retries,
                )
                time.sleep(sleep_for)
                continue

            if not response.ok:
                raise GitHubApiError(
                    f"GitHub API request failed: HTTP {response.status_code} "
                    f"{response.text[:500]}"
                )

            return response

    # ------------------------------------------------------------------
    # Issue operations
    # ------------------------------------------------------------------

    def create_issue(
        self, title: str, body: str, labels: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
        response = self._request_with_retries(
            "POST", self._issues_url(), headers=self._headers(), json=payload
        )
        issue = response.json()
        logger.info("Created GitHub issue #%s: %s", issue.get("number"), title)
        return issue

    def close_issue(self, issue_number: int, reason: str = "completed") -> Dict[str, Any]:
        """
        Close an issue. `reason` maps to GitHub's `state_reason` field
        ('completed' or 'not_planned').
        """
        payload = {"state": STATE_CLOSED, "state_reason": reason}
        response = self._request_with_retries(
            "PATCH",
            self._issues_url(f"/{issue_number}"),
            headers=self._headers(),
            json=payload,
        )
        logger.info("Closed GitHub issue #%s (reason=%s)", issue_number, reason)
        return response.json()

    def reopen_issue(self, issue_number: int) -> Dict[str, Any]:
        """
        Reopen a previously-closed issue.

        Called by the one-way sync when a DefectDojo finding that the bridge
        had closed becomes active again -- i.e. the vulnerability has recurred
        in a later scan. The trigger is always DefectDojo's own data (the
        finding being active again), never a unilateral bridge decision.
        """
        payload = {"state": STATE_OPEN}
        response = self._request_with_retries(
            "PATCH",
            self._issues_url(f"/{issue_number}"),
            headers=self._headers(),
            json=payload,
        )
        logger.info("Reopened GitHub issue #%s", issue_number)
        return response.json()

    def add_comment(self, issue_number: int, body: str) -> Dict[str, Any]:
        response = self._request_with_retries(
            "POST",
            self._issues_url(f"/{issue_number}/comments"),
            headers=self._headers(),
            json={"body": body},
        )
        logger.info("Added comment to GitHub issue #%s", issue_number)
        return response.json()

    def get_issue(self, issue_number: int) -> Dict[str, Any]:
        response = self._request_with_retries(
            "GET", self._issues_url(f"/{issue_number}"), headers=self._headers()
        )
        return response.json()

    def list_recently_closed(self, since: str) -> List[Dict[str, Any]]:
        """
        List issues closed since the given ISO 8601 timestamp.

        Uses GitHub's `state=closed` + `since` filters. `since` filters on
        *last updated* time per GitHub's API, so results may include issues
        updated (not necessarily closed) since that time; callers should
        check `state == 'closed'` on returned issues, which we do here.

        Each returned issue has its `labels` field normalized to a flat list
        of label-name strings, so callers can check for labels such as
        `false-positive` without a follow-up API call per issue.
        """
        issues: List[Dict[str, Any]] = []
        page = 1
        while True:
            params = {
                "state": "closed",
                "since": since,
                "per_page": 100,
                "page": page,
            }
            response = self._request_with_retries(
                "GET", self._issues_url(), headers=self._headers(), params=params
            )
            batch = response.json()
            if not batch:
                break
            for issue in batch:
                # Exclude pull requests, which also show up in the issues endpoint.
                if "pull_request" in issue:
                    continue
                if issue.get("state") == "closed":
                    issue["labels"] = normalize_labels(issue)
                    issues.append(issue)
            if len(batch) < 100:
                break
            page += 1
        return issues

    def list_all_open(self, labels: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        issues: List[Dict[str, Any]] = []
        page = 1
        while True:
            params: Dict[str, Any] = {"state": "open", "per_page": 100, "page": page}
            if labels:
                params["labels"] = ",".join(labels)
            response = self._request_with_retries(
                "GET", self._issues_url(), headers=self._headers(), params=params
            )
            batch = response.json()
            if not batch:
                break
            for issue in batch:
                if "pull_request" in issue:
                    continue
                issues.append(issue)
            if len(batch) < 100:
                break
            page += 1
        return issues

    @staticmethod
    def extract_finding_id_from_issue(issue: Dict[str, Any]) -> Optional[int]:
        """Convenience wrapper around issue_formatter.extract_finding_id."""
        return extract_finding_id(issue.get("body"))
