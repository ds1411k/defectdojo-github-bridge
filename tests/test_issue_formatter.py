"""Unit tests for issue_formatter.py. Fully offline, no network calls."""
import unittest

from issue_formatter import (
    build_issue_body,
    build_issue_labels,
    build_issue_title,
    build_marker,
    extract_finding_id,
)


SAMPLE_FINDING = {
    "id": 1234,
    "title": "Log4Shell RCE in log4j-core",
    "description": "Remote code execution via JNDI lookup in log4j-core.",
    "severity": "Critical",
    "cwe": 502,
    "file_path": "app/lib/log4j-core-2.14.1.jar",
    "component_name": "log4j-core",
    "component_version": "2.14.1",
    "found_by": ["Grype Scan"],
    "duplicate": False,
    "duplicate_finding": None,
    "active": True,
    "is_mitigated": False,
    "created": "2024-01-01T00:00:00Z",
}


class BuildIssueTitleTest(unittest.TestCase):
    def test_title_format(self):
        title = build_issue_title(SAMPLE_FINDING)
        self.assertEqual(title, "[Critical] Log4Shell RCE in log4j-core")

    def test_title_falls_back_when_severity_missing(self):
        finding = dict(SAMPLE_FINDING)
        finding["severity"] = None
        title = build_issue_title(finding)
        self.assertEqual(title, "[Unknown] Log4Shell RCE in log4j-core")

    def test_title_falls_back_when_title_missing(self):
        finding = dict(SAMPLE_FINDING)
        finding["title"] = None
        title = build_issue_title(finding)
        self.assertEqual(title, "[Critical] DefectDojo finding 1234")


class BuildIssueBodyTest(unittest.TestCase):
    def test_body_contains_all_required_sections(self):
        body = build_issue_body(SAMPLE_FINDING, "https://dojo.example.com")

        self.assertIn("Remote code execution via JNDI lookup", body)
        self.assertIn("**Severity:** Critical", body)
        self.assertIn("CWE-502", body)
        self.assertIn("log4j-core @ 2.14.1", body)
        self.assertIn("app/lib/log4j-core-2.14.1.jar", body)
        self.assertIn("Grype Scan", body)
        self.assertIn("https://dojo.example.com/finding/1234", body)
        self.assertIn("<!-- dojo_finding_id: 1234 -->", body)

    def test_body_handles_missing_optional_fields(self):
        finding = dict(SAMPLE_FINDING)
        finding["cwe"] = None
        finding["file_path"] = None
        finding["component_name"] = None
        finding["component_version"] = None
        finding["found_by"] = None

        body = build_issue_body(finding, "https://dojo.example.com")

        self.assertNotIn("CWE-", body)
        self.assertNotIn("File path", body)
        self.assertNotIn("Affected component", body)
        self.assertNotIn("Source tool", body)
        # Marker must always be present regardless of what's missing.
        self.assertIn("<!-- dojo_finding_id: 1234 -->", body)

    def test_body_handles_missing_description(self):
        finding = dict(SAMPLE_FINDING)
        finding["description"] = ""
        body = build_issue_body(finding, "https://dojo.example.com")
        self.assertIn("_No description provided._", body)

    def test_found_by_accepts_string_or_list(self):
        finding_list = dict(SAMPLE_FINDING)
        finding_list["found_by"] = ["Trivy", "Grype"]
        body_list = build_issue_body(finding_list, "https://dojo.example.com")
        self.assertIn("Trivy, Grype", body_list)

        finding_str = dict(SAMPLE_FINDING)
        finding_str["found_by"] = "TruffleHog"
        body_str = build_issue_body(finding_str, "https://dojo.example.com")
        self.assertIn("**Source tool:** TruffleHog", body_str)

    def test_marker_is_last_line_and_hidden_html_comment(self):
        body = build_issue_body(SAMPLE_FINDING, "https://dojo.example.com")
        last_line = body.strip().splitlines()[-1]
        self.assertEqual(last_line, "<!-- dojo_finding_id: 1234 -->")


class MarkerRoundTripTest(unittest.TestCase):
    def test_build_then_extract_round_trip(self):
        marker = build_marker(9999)
        self.assertEqual(extract_finding_id(marker), 9999)

    def test_extract_from_full_body(self):
        body = build_issue_body(SAMPLE_FINDING, "https://dojo.example.com")
        self.assertEqual(extract_finding_id(body), 1234)

    def test_extract_returns_none_when_absent(self):
        self.assertIsNone(extract_finding_id("no marker here"))

    def test_extract_returns_none_for_empty_body(self):
        self.assertIsNone(extract_finding_id(""))
        self.assertIsNone(extract_finding_id(None))

    def test_extract_ignores_malformed_marker(self):
        self.assertIsNone(extract_finding_id("<!-- dojo_finding_id: abc -->"))


class BuildIssueLabelsTest(unittest.TestCase):
    def test_labels_include_security_and_severity(self):
        labels = build_issue_labels(SAMPLE_FINDING)
        self.assertIn("security", labels)
        self.assertIn("severity:critical", labels)

    def test_labels_handle_missing_severity(self):
        finding = dict(SAMPLE_FINDING)
        finding["severity"] = None
        labels = build_issue_labels(finding)
        self.assertIn("severity:unknown", labels)


if __name__ == "__main__":
    unittest.main()
