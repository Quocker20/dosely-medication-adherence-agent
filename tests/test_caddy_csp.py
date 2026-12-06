"""L3-02 (SEC-12, B12): CSP ships report-only, never enforcing."""

import re
from pathlib import Path

CADDYFILE = Path(__file__).resolve().parents[1] / "Caddyfile"


def _directive_lines() -> list[str]:
    lines = []
    for raw in CADDYFILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def test_csp_report_only_present_and_not_enforcing():  # spec: L3-02
    lines = _directive_lines()
    report_only = [
        ln for ln in lines if re.match(r"^\+?Content-Security-Policy-Report-Only\s", ln)
    ]
    assert report_only, "Content-Security-Policy-Report-Only header missing"
    value = " ".join(report_only)
    assert "default-src 'self'" in value
    assert "frame-ancestors 'none'" in value
    enforcing = [ln for ln in lines if re.match(r"^\+?Content-Security-Policy\s", ln)]
    assert not enforcing, "enforcing Content-Security-Policy must not be set yet"
