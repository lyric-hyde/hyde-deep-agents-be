import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from hyde_deep_agent.api_models import RuntimeSpec
from hyde_deep_agent.config import Settings
from hyde_deep_agent.defaults import default_control_plane
from hyde_deep_agent.opencode_client import RuntimeClient
from hyde_deep_agent.opencode_runtime import RuntimeManager
from hyde_deep_agent.store import store
from hyde_deep_agent.trajectory import TrajectoryRecorder


class FakeResponse:
    def __init__(self, status_code=200) -> None:
        self.status_code = status_code

    content = b"{}"

    def json(self):
        return {"ok": True}


class RuntimeSsrfTests(unittest.TestCase):
    def setUp(self) -> None:
        store.runtimes.clear()

    def test_runtime_spec_rejects_non_loopback_hosts(self) -> None:
        bad_hosts = [
            "169.254.169.254",
            "10.0.0.10",
            "example.com",
            "0.0.0.0",
            "127.0.0.1/latest#",
            "user@127.0.0.1",
            "http://127.0.0.1",
        ]
        for host in bad_hosts:
            with self.subTest(host=host):
                with self.assertRaises(ValidationError):
                    RuntimeSpec(host=host, port=4096)

    def test_runtime_manager_uses_trusted_settings_url_for_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(runtime_host="127.0.0.1", runtime_port=4096, workspace_root=Path(tmp))
            control_plane = default_control_plane()
            control_plane.spec.runtime.host = "169.254.169.254"
            control_plane.spec.runtime.port = 80
            manager = RuntimeManager(settings)

            requested_urls = []
            health_responses = [FakeResponse(503), FakeResponse(200)]

            def fake_get(url, **_kwargs):
                requested_urls.append(url)
                return health_responses.pop(0)

            class FakeProcess:
                pid = 123

                def poll(self):
                    return None

            with patch.object(manager, "render", return_value={}), patch("hyde_deep_agent.opencode_runtime.httpx.get", side_effect=fake_get):
                with patch("hyde_deep_agent.opencode_runtime.subprocess.Popen", return_value=FakeProcess()), patch(
                    "hyde_deep_agent.opencode_runtime.time.sleep", return_value=None
                ):
                    instance = manager.start(control_plane)

        self.assertEqual(instance.url, "http://127.0.0.1:4096")
        self.assertEqual(requested_urls, ["http://127.0.0.1:4096/global/health", "http://127.0.0.1:4096/global/health"])

    def test_runtime_config_uses_trusted_settings_host_and_port(self) -> None:
        captured_env = {}

        class FakeProcess:
            pid = 123

            def poll(self):
                return None

        def fake_popen(_command, **kwargs):
            captured_env.update(kwargs["env"])
            return FakeProcess()

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(runtime_host="127.0.0.1", runtime_port=4096, workspace_root=Path(tmp))
            control_plane = default_control_plane()
            control_plane.spec.runtime.host = "169.254.169.254"
            control_plane.spec.runtime.port = 80
            manager = RuntimeManager(settings)
            with patch("hyde_deep_agent.opencode_runtime.subprocess.Popen", side_effect=fake_popen), patch(
                "hyde_deep_agent.opencode_runtime.httpx.get", return_value=FakeResponse()
            ), patch("hyde_deep_agent.opencode_runtime.time.sleep", return_value=None):
                manager.start(control_plane)

        server = json.loads(captured_env["OPENCODE_CONFIG_CONTENT"])["server"]
        self.assertEqual(server["hostname"], "127.0.0.1")
        self.assertEqual(server["port"], 4096)

    def test_runtime_client_rejects_tainted_base_url(self) -> None:
        with self.assertRaises(ValueError):
            RuntimeClient("http://169.254.169.254:80")

    def test_trajectory_snapshot_rejects_tainted_base_url(self) -> None:
        recorder = TrajectoryRecorder("run-test")
        with self.assertRaises(ValueError):
            recorder.snapshot_runtime_session(base_url="http://example.com:80", session_id="ses_bad")


if __name__ == "__main__":
    unittest.main()
