import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DockerHardeningTests(unittest.TestCase):
    def test_dockerfile_uses_non_root_user_and_separate_workspace(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("USER hyde", dockerfile)
        self.assertIn("HYDE_DEEP_AGENT_WORKSPACE_ROOT=/workspace", dockerfile)
        self.assertIn("mkdir -p /app /workspace /home/hyde", dockerfile)

    def test_dockerfile_uses_locked_opencode_install_without_fallback(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("FROM node:20-bookworm-slim AS opencode-build", dockerfile)
        self.assertIn("ARG OPENCODE_AI_VERSION=1.15.5", dockerfile)
        self.assertIn("COPY docker/opencode/package.json docker/opencode/package-lock.json", dockerfile)
        self.assertIn("USER node", dockerfile)
        self.assertIn("npm ci --omit=dev", dockerfile)
        self.assertNotIn("npm install -g", dockerfile)
        self.assertNotIn("|| npm install", dockerfile)

    def test_opencode_lockfile_pins_reviewed_package_with_integrity(self) -> None:
        package = json.loads((ROOT / "docker" / "opencode" / "package.json").read_text(encoding="utf-8"))
        lockfile = json.loads((ROOT / "docker" / "opencode" / "package-lock.json").read_text(encoding="utf-8"))

        self.assertEqual(package["dependencies"], {"opencode-ai": "1.15.5"})
        package_node = lockfile["packages"]["node_modules/opencode-ai"]
        self.assertEqual(package_node["version"], "1.15.5")
        self.assertTrue(package_node["integrity"].startswith("sha512-"))

    def test_dockerfile_installs_python_from_uv_lock(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("COPY pyproject.toml uv.lock README.md ./", dockerfile)
        self.assertIn("uv sync --frozen --no-dev", dockerfile)
        self.assertNotIn("pip install --no-cache-dir .", dockerfile)


if __name__ == "__main__":
    unittest.main()
