import json
import tempfile
import unittest
from pathlib import Path

from scripts.security.summarize_sarif import summarize_sarif
from scripts.security.summarize_trivy import summarize_trivy


class SecurityEvidenceToolTests(unittest.TestCase):
    def test_sarif_summary_counts_severities_and_top_findings(self) -> None:
        sarif = {
            "runs": [
                {
                    "tool": {"driver": {"name": "CodeQL", "semanticVersion": "3.28.0"}},
                    "results": [
                        {
                            "ruleId": "py/sql-injection",
                            "level": "error",
                            "message": {"text": "SQL injection"},
                            "locations": [
                                {
                                    "physicalLocation": {
                                        "artifactLocation": {"uri": "src/app.py"},
                                        "region": {"startLine": 12},
                                    }
                                }
                            ],
                            "properties": {"security-severity": "9.1"},
                        },
                        {
                            "ruleId": "py/log-injection",
                            "level": "warning",
                            "locations": [
                                {
                                    "physicalLocation": {
                                        "artifactLocation": {"uri": "src/log.py"},
                                        "region": {"startLine": 3},
                                    }
                                }
                            ],
                            "properties": {"security-severity": "6.4"},
                        },
                    ],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            sarif_path = Path(tmp) / "results.sarif"
            summary_path = Path(tmp) / "summary.md"
            sarif_path.write_text(json.dumps(sarif), encoding="utf-8")

            summary = summarize_sarif(
                sarif_path,
                summary_path,
                repo_url="https://github.com/Hyde-Inc/hyde-deep-agent",
                branch="staging",
                commit_sha="abc123",
                scan_timestamp="2026-05-21T15:00:00Z",
                scanner="CodeQL",
            )

            self.assertEqual(summary["counts"]["critical"], 1)
            self.assertEqual(summary["counts"]["medium"], 1)
            text = summary_path.read_text(encoding="utf-8")
            self.assertIn("Repo: https://github.com/Hyde-Inc/hyde-deep-agent", text)
            self.assertIn("| py/sql-injection | src/app.py | 12 | critical |", text)

    def test_trivy_summary_counts_severities_and_top_cves(self) -> None:
        report = {
            "Results": [
                {
                    "Target": "python:3.11-slim",
                    "Vulnerabilities": [
                        {
                            "VulnerabilityID": "CVE-1",
                            "PkgName": "openssl",
                            "InstalledVersion": "1.0",
                            "FixedVersion": "1.1",
                            "Severity": "CRITICAL",
                            "Title": "critical vuln",
                        },
                        {
                            "VulnerabilityID": "CVE-2",
                            "PkgName": "zlib",
                            "InstalledVersion": "2.0",
                            "FixedVersion": "",
                            "Severity": "HIGH",
                        },
                    ],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            report_path = Path(tmp) / "trivy.json"
            summary_path = Path(tmp) / "summary.md"
            report_path.write_text(json.dumps(report), encoding="utf-8")

            summary = summarize_trivy(
                report_path,
                summary_path,
                image_ref="241511115902.dkr.ecr.ap-south-1.amazonaws.com/hyde/deep-agent:abc123",
                image_digest="sha256:deadbeef",
                trivy_version="Version: 0.63.0",
                scan_timestamp="2026-05-21T15:00:00Z",
            )

            self.assertEqual(summary["counts"]["critical"], 1)
            self.assertEqual(summary["counts"]["high"], 1)
            text = summary_path.read_text(encoding="utf-8")
            self.assertIn("Image digest: sha256:deadbeef", text)
            self.assertIn("| CVE-1 | openssl | 1.0 | 1.1 | critical |", text)


if __name__ == "__main__":
    unittest.main()
