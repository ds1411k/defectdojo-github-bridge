"""
DefectDojo API v2 client.

Responsible only for reading findings. Deliberately contains NO
duplicate-detection logic of its own -- it trusts DefectDojo's
`duplicate` / `duplicate_finding` / `active` fields completely, per the
bridge's design: DefectDojo is the single source of truth for dedup.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

import requests

from config import SEVERITY_ORDER

logger = logging.getLogger(__name__)

# Fields we care about extracting from each raw DefectDojo finding payload.
FINDING_FIELDS = [
    "id",
    "title",
    "description",
    "severity",
    "cwe",
    "file_path",
    "component_name",
    "component_version",
    "found_by",
    "duplicate",
    "duplicate_finding",
    "active",
    "is_mitigated",
    "created",
]

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class DojoApiError(RuntimeError):
    """Raised for unrecoverable DefectDojo API errors (e.g. auth failures)."""


class DojoClient:
    def __init__(
        self,
        api_url: str,
        api_token: str,
        max_retries: int = 5,
        backoff_base_seconds: float = 1.0,
        timeout_seconds: float = 30.0,
        session: Optional[requests.Session] = None,
    ):
        self.api_url = api_url.rstrip("/")
        self.api_token = api_token
        self.max_retries = max_retries
        self.backoff_base_seconds = backoff_base_seconds
        self.timeout_seconds = timeout_seconds
        self.session = session or requests.Session()

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Token {self.api_token}",
            "Accept": "application/json",
        }

    def _request_with_retries(
        self,
        method: str,
        url: str,
        allow_status_codes: Optional[set] = None,
        **kwargs,
    ) -> requests.Response:
        """
        Perform an HTTP request with retry/backoff for rate limiting and
        transient 5xx errors. Raises DojoApiError on auth failures (401/403)
        or after exhausting retries.

        `allow_status_codes` lists status codes that should be returned to
        the caller as-is (not raised as errors) even though `response.ok`
        would be False -- e.g. 404 for "does this finding still exist".
        """
        allow_status_codes = allow_status_codes or set()
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self.session.request(
                    method, url, timeout=self.timeout_seconds, **kwargs
                )
            except requests.RequestException as exc:
                if attempt > self.max_retries:
                    raise DojoApiError(
                        f"Network error calling DefectDojo after {attempt} attempts: {exc}"
                    ) from exc
                sleep_for = self.backoff_base_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "Network error calling DefectDojo (%s), retrying in %.1fs (attempt %s/%s)",
                    exc,
                    sleep_for,
                    attempt,
                    self.max_retries,
                )
                time.sleep(sleep_for)
                continue

            if response.status_code in (401, 403):
                raise DojoApiError(
                    f"DefectDojo authentication failed (HTTP {response.status_code}). "
                    "Check DOJO_API_TOKEN."
                )

            if response.status_code in _RETRYABLE_STATUS_CODES:
                if attempt > self.max_retries:
                    raise DojoApiError(
                        f"DefectDojo API returned HTTP {response.status_code} after "
                        f"{attempt} attempts: {response.text[:500]}"
                    )
                retry_after = response.headers.get("Retry-After")
                if retry_after is not None:
                    try:
                        sleep_for = float(retry_after)
                    except ValueError:
                        sleep_for = self.backoff_base_seconds * (2 ** (attempt - 1))
                else:
                    sleep_for = self.backoff_base_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "DefectDojo API returned HTTP %s, retrying in %.1fs (attempt %s/%s)",
                    response.status_code,
                    sleep_for,
                    attempt,
                    self.max_retries,
                )
                time.sleep(sleep_for)
                continue

            if not response.ok and response.status_code not in allow_status_codes:
                raise DojoApiError(
                    f"DefectDojo API request failed: HTTP {response.status_code} "
                    f"{response.text[:500]}"
                )

            return response

    def _extract_finding(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        return {field: raw.get(field) for field in FINDING_FIELDS}

    def get_finding_by_id(self, finding_id: int) -> Optional[Dict[str, Any]]:
        """
        Fetch a single finding by its DefectDojo id, regardless of its
        active/duplicate state. Used by two-way sync to check the *current*
        state of a finding whose GitHub issue was manually closed -- that
        finding may no longer satisfy active=true (e.g. it's already been
        mitigated), so it wouldn't show up in fetch_findings() above.

        Returns None if the finding does not exist (HTTP 404).
        """
        url = f"{self.api_url}/api/v2/findings/{finding_id}/"
        response = self._request_with_retries(
            "GET", url, headers=self._headers(), allow_status_codes={404}
        )
        if response.status_code == 404:
            return None
        return self._extract_finding(response.json())

    def mark_false_positive(self, finding_id: int) -> None:
        """
        Mark a finding as a false positive in DefectDojo.

        Sends PATCH /api/v2/findings/{id}/ with false_positive=true and
        active=false. Setting false_positive is what lets DefectDojo's dedup
        engine suppress future recurrences of the same finding, so this is
        the one write-back the bridge performs.

        Returns cleanly on HTTP 200. Raises DojoApiError on auth failures
        (no retry), after exhausting retries on 429/5xx, or on any other
        unexpected status code.
        """
        url = f"{self.api_url}/api/v2/findings/{finding_id}/"
        headers = dict(self._headers())
        headers["Content-Type"] = "application/json"

        response = self._request_with_retries(
            "PATCH",
            url,
            headers=headers,
            json={"false_positive": True, "active": False},
        )

        if response.status_code != 200:
            raise DojoApiError(
                f"Unexpected response marking finding {finding_id} as false positive: "
                f"HTTP {response.status_code} {response.text[:500]}"
            )

        logger.info("Marked DefectDojo finding id=%s as false positive", finding_id)

    def mark_active(self, finding_id: int) -> None:
        """
        Reactivate a finding in DefectDojo.

        Sends PATCH /api/v2/findings/{id}/ with active=true, and clears any
        prior false_positive/is_mitigated state (false_positive=false,
        is_mitigated=false). Used when a developer reopens a GitHub issue the
        bridge had closed: reopening asserts the vulnerability is still
        present, so any earlier "resolved" flags must be undone.

        Returns cleanly on HTTP 200. Raises DojoApiError on auth failures
        (no retry), after exhausting retries on 429/5xx, or on any other
        unexpected status code.
        """
        url = f"{self.api_url}/api/v2/findings/{finding_id}/"
        headers = dict(self._headers())
        headers["Content-Type"] = "application/json"

        response = self._request_with_retries(
            "PATCH",
            url,
            headers=headers,
            json={"active": True, "false_positive": False, "is_mitigated": False},
        )

        if response.status_code != 200:
            raise DojoApiError(
                f"Unexpected response marking finding {finding_id} as active: "
                f"HTTP {response.status_code} {response.text[:500]}"
            )

        logger.info("Marked DefectDojo finding id=%s as active", finding_id)

    def fetch_findings(
        self,
        product_id: Optional[int] = None,
        product_name: Optional[str] = None,
        min_severity: str = "High",
        page_size: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Fetch all active, non-duplicate findings at or above min_severity for
        the configured product, following pagination until exhausted.

        The `active=true` and `duplicate=false` filters are the crux of this
        bridge's design: they restrict results to DefectDojo's canonical,
        deduplicated findings. No additional dedup logic is applied here or
        anywhere else in the bridge.
        """
        if min_severity not in SEVERITY_ORDER:
            raise ValueError(f"Unknown severity {min_severity!r}, expected one of {SEVERITY_ORDER}")

        min_index = SEVERITY_ORDER.index(min_severity)
        allowed_severities = set(SEVERITY_ORDER[min_index:])

        params: Dict[str, Any] = {
            "active": "true",
            "duplicate": "false",
            "limit": page_size,
            "offset": 0,
        }
        if product_id is not None:
            params["test__engagement__product"] = product_id
        elif product_name:
            params["test__engagement__product__name"] = product_name

        url = f"{self.api_url}/api/v2/findings/"
        findings: List[Dict[str, Any]] = []
        next_url: Optional[str] = url
        next_params: Optional[Dict[str, Any]] = params

        while next_url:
            response = self._request_with_retries(
                "GET", next_url, headers=self._headers(), params=next_params
            )
            payload = response.json()
            results = payload.get("results", [])

            for raw in results:
                severity = raw.get("severity")
                if severity not in allowed_severities:
                    continue
                findings.append(self._extract_finding(raw))

            next_url = payload.get("next")
            # `next` from DefectDojo is already a fully-qualified URL with its
            # own query string, so no params are needed on subsequent calls.
            next_params = None

        logger.info(
            "Fetched %s findings from DefectDojo (active=true, duplicate=false, "
            "min_severity=%s)",
            len(findings),
            min_severity,
        )
        return findings
