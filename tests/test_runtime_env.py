import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hyde_deep_agent.config import Settings
from hyde_deep_agent.defaults import default_control_plane
from hyde_deep_agent.opencode_render import agent_permission_rules
from hyde_deep_agent.opencode_runtime import RuntimeManager
from hyde_deep_agent.store import store


class FakeHealthResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code

    def json(self):
        return {"healthy": self.status_code == 200}


class FakeProcess:
    pid = 12345

    def poll(self):
        return None


class RuntimeEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        store.runtimes.clear()

    def test_opencode_subprocess_env_does_not_inherit_parent_secrets(self) -> None:
        captured_env = {}
        captured_command = []
        captured_cwd = []
        health_kwargs = []

        def fake_popen(command, **kwargs):
            captured_command.extend(command)
            captured_env.update(kwargs["env"])
            captured_cwd.append(kwargs["cwd"])
            return FakeProcess()

        health_responses = [FakeHealthResponse(503), FakeHealthResponse(200)]

        def fake_get(_url, **kwargs):
            health_kwargs.append(kwargs)
            return health_responses.pop(0)

        parent_env = {
            "AWS_ACCESS_KEY_ID": "parent-access-key",
            "AWS_SECRET_ACCESS_KEY": "parent-secret-key",
            "AWS_SESSION_TOKEN": "parent-session-token",
            "HYDE_DEEP_AGENT_API_TOKEN": "old-admin-token",
            "HYDE_TOOL_TOKEN": "old-tool-token",
            "HYDE_API_TOKEN": "old-api-token",
            "OPENCODE_SERVER_PASSWORD": "old-runtime-password",
            "UNRELATED_SECRET": "must-not-leak",
            "HYDE_TOOL_BASE_URL": "http://169.254.169.254:80",
            "PATH": os.environ.get("PATH", ""),
        }

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, parent_env, clear=True):
            settings = Settings(runtime_host="127.0.0.1", runtime_port=4096, workspace_root=Path(tmp))
            manager = RuntimeManager(settings)
            with patch.object(manager, "render", return_value={}), patch(
                "hyde_deep_agent.opencode_runtime.subprocess.Popen", side_effect=fake_popen
            ), patch(
                "hyde_deep_agent.opencode_runtime.httpx.get", side_effect=fake_get
            ), patch("hyde_deep_agent.opencode_runtime.time.sleep", return_value=None):
                instance = manager.start(default_control_plane())

        self.assertEqual(instance.status, "running")
        self.assertEqual(instance.url, "http://127.0.0.1:4096")
        self.assertEqual(captured_command, ["opencode", "serve", "--hostname", "127.0.0.1", "--port", "4096"])
        self.assertEqual(captured_cwd, [str(Path(tmp) / "default")])
        self.assertTrue(all("auth" not in kwargs for kwargs in health_kwargs))
        self.assertEqual(json.loads(captured_env["OPENCODE_CONFIG_CONTENT"])["server"], {"hostname": "127.0.0.1", "port": 4096})
        self.assertEqual(captured_env["HYDE_TOOL_BASE_URL"], "http://127.0.0.1:8080")
        self.assertEqual(captured_env["AWS_REGION"], settings.aws_region)
        self.assertEqual(captured_env["AWS_DEFAULT_REGION"], settings.aws_region)
        self.assertEqual(captured_env["AWS_EC2_METADATA_DISABLED"], "true")
        self.assertIn("PATH", captured_env)

        forbidden = {
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "HYDE_DEEP_AGENT_API_TOKEN",
            "HYDE_TOOL_TOKEN",
            "HYDE_API_TOKEN",
            "OPENCODE_SERVER_PASSWORD",
            "UNRELATED_SECRET",
        }
        self.assertTrue(forbidden.isdisjoint(captured_env), captured_env)

    def test_runtime_workspace_must_not_live_under_data_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "data"
            data_root.mkdir()
            settings = Settings(data_root=str(data_root), workspace_root=data_root / "workspace")
            manager = RuntimeManager(settings)

            with self.assertRaises(ValueError):
                manager.start(default_control_plane())

    def test_runtime_id_must_be_safe_path_segment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(workspace_root=Path(tmp))
            manager = RuntimeManager(settings)

            for runtime_id in (".", "..", "bad/runtime", "bad\\runtime"):
                with self.subTest(runtime_id=runtime_id):
                    with self.assertRaises(ValueError):
                        manager.workspace_for(runtime_id)

    def test_restricted_profile_ignores_widening_agent_override(self) -> None:
        rules = agent_permission_rules("restricted", {"*": "allow", "bash": "allow", "read": "allow"})

        self.assertEqual(rules["*"], "deny")
        self.assertNotIn("bash", rules)


if __name__ == "__main__":
    unittest.main()
