from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List


SEVERITIES = ("critical", "high", "medium", "low", "note")
SEVERITY_RANK = {severity: index for index, severity in enumerate(SEVERITIES)}


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def severity_from_result(result: Dict[str, Any]) -> str:
    properties = result.get("properties") or {}
    raw_score = properties.get("security-severity") or properties.get("security_severity")
    if raw_score is not None:
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            score = 0.0
        if score >= 9.0:
            return "critical"
        if score >= 7.0:
            return "high"
        if score >= 4.0:
            return "medium"
        if score > 0:
            return "low"
    problem_severity = str(properties.get("problem.severity") or properties.get("severity") or "").lower()
    if problem_severity in SEVERITIES:
        return problem_severity
    level = str(result.get("level") or "note").lower()
    if level == "error":
        return "high"
    if level == "warning":
        return "medium"
    return "note"


def result_location(result: Dict[str, Any]) -> Dict[str, Any]:
    locations = result.get("locations") or []
    if not locations:
        return {"file": "", "line": ""}
    physical = (locations[0].get("physicalLocation") or {})
    artifact = physical.get("artifactLocation") or {}
    region = physical.get("region") or {}
    return {"file": artifact.get("uri", ""), "line": region.get("startLine", "")}


def iter_results(sarif: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    for run in sarif.get("runs", []):
        for result in run.get("results", []):
            yield result


def top_findings(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    findings = []
    for result in results:
        location = result_location(result)
        severity = severity_from_result(result)
        findings.append(
            {
                "rule_id": result.get("ruleId", ""),
                "file": location["file"],
                "line": location["line"],
                "severity": severity,
            }
        )
    return sorted(findings, key=lambda item: (SEVERITY_RANK[item["severity"]], item["rule_id"]))[:10]


def summarize_sarif(
    sarif_path: Path,
    output_path: Path,
    *,
    repo_url: str,
    branch: str,
    commit_sha: str,
    scan_timestamp: str,
    scanner: str,
) -> Dict[str, Any]:
    sarif = json.loads(sarif_path.read_text(encoding="utf-8"))
    results = list(iter_results(sarif))
    counts = Counter(severity_from_result(result) for result in results)
    normalized_counts = {severity: counts.get(severity, 0) for severity in SEVERITIES}
    findings = top_findings(results)

    lines = [
        "# SAST Summary",
        "",
        "- Repo: %s" % repo_url,
        "- Branch: %s" % branch,
        "- Commit SHA: %s" % commit_sha,
        "- Scanner: %s" % scanner,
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
            "## Top 10 Findings",
            "",
            "| Rule ID | File | Line | Severity |",
            "| --- | --- | ---: | --- |",
        ]
    )
    if findings:
        for finding in findings:
            lines.append(
                "| {rule_id} | {file} | {line} | {severity} |".format(
                    rule_id=finding["rule_id"],
                    file=finding["file"],
                    line=finding["line"],
                    severity=finding["severity"],
                )
            )
    else:
        lines.append("| None |  |  | note |")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"counts": normalized_counts, "top_findings": findings}


def main() -> int:
    parser = argparse.ArgumentParser(description="Summarize SARIF SAST evidence.")
    parser.add_argument("--sarif", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repo-url", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--commit-sha", required=True)
    parser.add_argument("--scanner", required=True)
    parser.add_argument("--scan-timestamp", default=utc_timestamp())
    args = parser.parse_args()
    summarize_sarif(
        args.sarif,
        args.output,
        repo_url=args.repo_url,
        branch=args.branch,
        commit_sha=args.commit_sha,
        scan_timestamp=args.scan_timestamp,
        scanner=args.scanner,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
