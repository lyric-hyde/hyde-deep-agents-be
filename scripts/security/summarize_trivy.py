from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List


SEVERITIES = ("critical", "high", "medium", "low")
SEVERITY_RANK = {severity: index for index, severity in enumerate(SEVERITIES)}


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def iter_vulnerabilities(report: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    for result in report.get("Results", []):
        for vulnerability in result.get("Vulnerabilities") or []:
            yield vulnerability


def top_vulnerabilities(vulnerabilities: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    rows = []
    for item in vulnerabilities:
        severity = str(item.get("Severity") or "UNKNOWN").lower()
        rows.append(
            {
                "cve": str(item.get("VulnerabilityID") or ""),
                "package": str(item.get("PkgName") or ""),
                "installed": str(item.get("InstalledVersion") or ""),
                "fixed": str(item.get("FixedVersion") or ""),
                "severity": severity,
            }
        )
    return sorted(rows, key=lambda item: (SEVERITY_RANK.get(item["severity"], 99), item["cve"]))[:10]


def summarize_trivy(
    report_path: Path,
    output_path: Path,
    *,
    image_ref: str,
    image_digest: str,
    trivy_version: str,
    scan_timestamp: str,
) -> Dict[str, Any]:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    vulnerabilities = list(iter_vulnerabilities(report))
    counts = Counter(str(item.get("Severity") or "").lower() for item in vulnerabilities)
    normalized_counts = {severity: counts.get(severity, 0) for severity in SEVERITIES}
    top_cves = top_vulnerabilities(vulnerabilities)

    lines = [
        "# Trivy Container Summary",
        "",
        "- Image ref: %s" % image_ref,
        "- Image digest: %s" % image_digest,
        "- Trivy version: %s" % trivy_version.strip(),
        "- Scan timestamp (UTC): %s" % scan_timestamp,
        "",
        "## Severity Counts",
        "",
        "| Severity | Count |",
        "| --- | ---: |",
    ]
    for severity in SEVERITIES:
        lines.append("| %s | %s |" % (severity, normalized_counts[severity]))
    lines.extend(
        [
            "",
            "## Top 10 CVEs",
            "",
            "| CVE | Package | Installed | Fixed | Severity |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    if top_cves:
        for item in top_cves:
            lines.append(
                "| {cve} | {package} | {installed} | {fixed} | {severity} |".format(
                    cve=item["cve"],
                    package=item["package"],
                    installed=item["installed"],
                    fixed=item["fixed"],
                    severity=item["severity"],
                )
            )
    else:
        lines.append("| None |  |  |  | low |")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"counts": normalized_counts, "top_cves": top_cves}


def main() -> int:
    parser = argparse.ArgumentParser(description="Summarize Trivy container evidence.")
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--image-ref", required=True)
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--trivy-version", required=True)
    parser.add_argument("--scan-timestamp", default=utc_timestamp())
    args = parser.parse_args()
    summarize_trivy(
        args.report,
        args.output,
        image_ref=args.image_ref,
        image_digest=args.image_digest,
        trivy_version=args.trivy_version,
        scan_timestamp=args.scan_timestamp,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
