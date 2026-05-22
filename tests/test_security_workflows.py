import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class SecurityWorkflowTests(unittest.TestCase):
    def test_staging_sast_workflow_collects_codeql_evidence(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "security-sast.yml").read_text(encoding="utf-8")

        self.assertIn("branches: [staging]", workflow)
        self.assertIn("actions: read", workflow)
        self.assertIn("FORCE_JAVASCRIPT_ACTIONS_TO_NODE24", workflow)
        self.assertIn("github/codeql-action/init@v4", workflow)
        self.assertIn("github/codeql-action/analyze@v4", workflow)
        self.assertIn("CodeQL SAST", workflow)
        self.assertIn("Collect CodeQL SARIF", workflow)
        self.assertNotIn("semgrep", workflow.lower())
        self.assertNotIn("continue-on-error: true", workflow)
        self.assertIn("security-evidence/2026-05-21/sast/codeql-results.sarif", workflow)
        self.assertIn("scripts/security/summarize_sarif.py", workflow)
        self.assertIn("actions/upload-artifact@v7", workflow)

    def test_main_release_workflow_runs_protected_build_dast_trivy_and_ecr_push(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "release-main.yml").read_text(encoding="utf-8")

        self.assertIn("branches: [main]", workflow)
        self.assertIn("pull_request:", workflow)
        self.assertIn("publish:", workflow)
        self.assertIn("PUBLISH_IMAGE", workflow)
        self.assertIn("if: env.PUBLISH_IMAGE == 'true'", workflow)
        self.assertIn("actions: read", workflow)
        self.assertIn("FORCE_JAVASCRIPT_ACTIONS_TO_NODE24", workflow)
        self.assertIn("astral-sh/setup-uv@v8.1.0", workflow)
        self.assertIn("aquasecurity/trivy-action@v0.36.0", workflow)
        self.assertNotIn("astral-sh/setup-uv@v8\n", workflow)
        self.assertNotIn("aquasecurity/trivy-action@0.36.0", workflow)
        self.assertIn("uv sync --python 3.11", workflow)
        self.assertIn("uv run --python 3.11 python scripts/security/build_protected_context.py", workflow)
        self.assertIn("uv pip install --python .venv/bin/python", workflow)
        self.assertIn("docker logs hyde-deep-agent-release-smoke", workflow)
        self.assertIn("scripts/security/build_protected_context.py", workflow)
        self.assertIn("nuitka", workflow)
        self.assertNotIn("py" + "armor", workflow.lower())
        self.assertNotIn("cy" + "thon", workflow.lower())
        self.assertIn("docker build", workflow)
        self.assertIn("ghcr.io/zaproxy/zaproxy:stable", workflow)
        self.assertIn("--network host", workflow)
        self.assertIn("Run OWASP ZAP OpenAPI DAST", workflow)
        self.assertIn("app.openapi()", workflow)
        self.assertIn('"/v1/internal/"', workflow)
        self.assertIn('"/v1/admin/"', workflow)
        self.assertIn('"/v1/model-proxy/"', workflow)
        self.assertIn("zap-api-scan.py", workflow)
        self.assertIn("-f openapi", workflow)
        self.assertIn('install -d -m 0777 "${EVIDENCE_DIR}/dast"', workflow)
        self.assertIn('test -s "${EVIDENCE_DIR}/dast/openapi.json"', workflow)
        self.assertIn('test -s "${EVIDENCE_DIR}/dast/zap-openapi.json"', workflow)
        self.assertIn('test -s "${EVIDENCE_DIR}/dast/zap-openapi.html"', workflow)
        self.assertIn('test -s "${EVIDENCE_DIR}/dast/zap-openapi.md"', workflow)
        self.assertNotIn("zap-baseline", workflow)
        self.assertIn("aquasecurity/trivy-action", workflow)
        self.assertIn("scripts/security/summarize_trivy.py", workflow)
        self.assertIn("aws-actions/configure-aws-credentials", workflow)
        self.assertIn("docker push", workflow)
        self.assertIn("241511115902.dkr.ecr.ap-south-1.amazonaws.com/hyde/deep-agent", workflow)


if __name__ == "__main__":
    unittest.main()
