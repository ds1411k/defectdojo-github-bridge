"""
Builds GitHub issue title/body from a DefectDojo finding dict, and extracts
the hidden dojo_finding_id marker back out of an issue body for reverse
lookups during two-way sync.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

MARKER_PREFIX = "dojo_finding_id"
_MARKER_TEMPLATE = "<!-- {prefix}: {finding_id} -->"
_MARKER_RE = re.compile(r"<!--\s*dojo_finding_id:\s*(\d+)\s*-->")


def build_marker(dojo_finding_id: int) -> str:
    """Return the hidden HTML comment marker for a given finding id."""
    return _MARKER_TEMPLATE.format(prefix=MARKER_PREFIX, finding_id=dojo_finding_id)


def extract_finding_id(issue_body: Optional[str]) -> Optional[int]:
    """
    Extract the dojo_finding_id from a GitHub issue body.

    Returns None if the body is empty or no marker is present.
    """
    if not issue_body:
        return None
    match = _MARKER_RE.search(issue_body)
    if not match:
        return None
    return int(match.group(1))


def build_issue_title(finding: Dict[str, Any]) -> str:
    """Title format: "[{severity}] {finding title}" """
    severity = finding.get("severity") or "Unknown"
    title = finding.get("title") or f"DefectDojo finding {finding.get('id')}"
    return f"[{severity}] {title}"


def build_dojo_finding_url(dojo_api_url: str, finding_id: int) -> str:
    """
    Build a link back to the finding in the DefectDojo UI.

    DefectDojo's UI finding view lives at /finding/<id>, distinct from the
    API path (/api/v2/findings/<id>/).
    """
    base = dojo_api_url.rstrip("/")
    return f"{base}/finding/{finding_id}"


def build_issue_body(finding: Dict[str, Any], dojo_api_url: str) -> str:
    """
    Build the full markdown body for a GitHub issue from a finding dict.

    Includes: description, severity, CWE (if present), affected component +
    version, file path (if present), source tool (found_by), a link back to
    the finding in the DefectDojo UI, and the hidden dojo_finding_id marker
    at the end (not visible in rendered markdown).
    """
    finding_id = finding.get("id")
    description = (finding.get("description") or "").strip() or "_No description provided._"
    severity = finding.get("severity") or "Unknown"
    cwe = finding.get("cwe")
    component_name = finding.get("component_name")
    component_version = finding.get("component_version")
    file_path = finding.get("file_path")
    found_by = finding.get("found_by")
    dojo_url = build_dojo_finding_url(dojo_api_url, finding_id) if finding_id is not None else None

    lines = []
    lines.append("## Description")
    lines.append("")
    lines.append(description)
    lines.append("")
    lines.append("## Details")
    lines.append("")
    lines.append(f"- **Severity:** {severity}")
    if cwe:
        lines.append(f"- **CWE:** CWE-{cwe}")

    if component_name:
        component_str = component_name
        if component_version:
            component_str = f"{component_name} @ {component_version}"
        lines.append(f"- **Affected component:** {component_str}")

    if file_path:
        lines.append(f"- **File path:** `{file_path}`")

    if found_by:
        # found_by can be a list of scanner/test names or a single string,
        # depending on the DefectDojo endpoint/version.
        if isinstance(found_by, (list, tuple)):
            found_by_str = ", ".join(str(x) for x in found_by)
        else:
            found_by_str = str(found_by)
        lines.append(f"- **Source tool:** {found_by_str}")

    if dojo_url:
        lines.append("")
        lines.append(f"[View finding in DefectDojo]({dojo_url})")

    lines.append("")
    lines.append(build_marker(finding_id))

    return "\n".join(lines)


def build_issue_labels(finding: Dict[str, Any]) -> list:
    """
    Default label set applied to created issues. Kept intentionally simple:
    a 'security' label plus a severity-specific label. Callers can extend or
    override this.
    """
    severity = (finding.get("severity") or "unknown").lower()
    return ["security", f"severity:{severity}"]
