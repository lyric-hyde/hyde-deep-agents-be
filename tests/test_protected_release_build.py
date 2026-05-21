import unittest
from pathlib import Path

from scripts.security.build_protected_context import (
    PROTECTED_APP_DIR,
    NUITKA_OUTPUT_DIR,
    protected_python_sources,
    raw_source_guard_command,
)


ROOT = Path(__file__).resolve().parents[1]


class ProtectedReleaseBuildTests(unittest.TestCase):
    def test_protected_source_selection_includes_app_entrypoints(self) -> None:
        sources = {path.as_posix() for path in protected_python_sources(ROOT)}

        self.assertIn("main.py", sources)
        self.assertIn("src/hyde_deep_agent/api.py", sources)
        self.assertNotIn("tests/test_auth_removal.py", sources)

    def test_release_dockerfile_uses_protected_artifacts_not_raw_source(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("COPY build/protected/app /app/protected", dockerfile)
        self.assertIn("uv sync --frozen --no-dev --no-install-project", dockerfile)
        self.assertIn(raw_source_guard_command(PROTECTED_APP_DIR), dockerfile)
        self.assertIn("USER hyde", dockerfile)
        self.assertIn("HYDE_DEEP_AGENT_WORKSPACE_ROOT=/workspace", dockerfile)
        self.assertNotIn("COPY src ./src", dockerfile)
        self.assertNotIn("COPY main.py ./", dockerfile)
        self.assertNotIn("pip install --no-cache-dir .", dockerfile)

    def test_protected_build_uses_only_nuitka_compilation(self) -> None:
        helper = (ROOT / "scripts" / "security" / "build_protected_context.py").read_text(encoding="utf-8")
        workflow = (ROOT / ".github" / "workflows" / "release-main.yml").read_text(encoding="utf-8")
        combined = "\n".join([helper, workflow])

        self.assertIn("Nuitka", helper)
        self.assertIn("nuitka", workflow)
        self.assertEqual(NUITKA_OUTPUT_DIR.as_posix(), "build/protected/nuitka")
        self.assertNotIn("py" + "armor", combined.lower())
        self.assertNotIn("cy" + "thon", combined.lower())

    def test_release_dockerfile_uses_locked_opencode_install(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("ARG OPENCODE_AI_VERSION=1.15.5", dockerfile)
        self.assertIn("COPY docker/opencode/package.json docker/opencode/package-lock.json", dockerfile)
        self.assertIn("npm ci --omit=dev", dockerfile)
        self.assertNotIn("npm install -g", dockerfile)
        self.assertNotIn("|| npm install", dockerfile)


if __name__ == "__main__":
    unittest.main()
