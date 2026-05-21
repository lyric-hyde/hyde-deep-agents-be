import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from hyde_deep_agent.api import app
from hyde_deep_agent.config import Settings
from hyde_deep_agent.opencode_render import hyde_tool_script


class AuthRemovalTests(unittest.TestCase):
    def setUp(self) -> None:
        app.openapi_schema = None
        self.client = TestClient(app)

    def test_control_plane_routes_require_loopback_or_admin_auth(self) -> None:
        response = self.client.get("/v1/status")
        self.assertEqual(response.status_code, 403)

        stale_auth = self.client.get("/v1/status", headers={"authorization": "Bearer definitely-wrong"})
        self.assertEqual(stale_auth.status_code, 403)

        with patch("hyde_deep_agent.api.get_settings", return_value=Settings(admin_token="secret-token")):
            authorized = self.client.get("/v1/status", headers={"authorization": "Bearer secret-token"})
        self.assertEqual(authorized.status_code, 200)

    def test_openapi_and_docs_endpoints_are_disabled(self) -> None:
        for path in ("/openapi.json", "/docs", "/redoc"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)

    def test_settings_do_not_expose_api_or_runtime_auth_secrets(self) -> None:
        settings = Settings()
        self.assertFalse(hasattr(settings, "api_token"))
        self.assertTrue(hasattr(settings, "admin_token"))
        self.assertFalse(hasattr(settings, "runtime_password"))

    def test_generated_tool_script_does_not_send_auth_headers(self) -> None:
        script = hyde_tool_script()
        self.assertNotIn("HYDE_TOOL_TOKEN", script)
        self.assertNotIn("HYDE_API_TOKEN", script)
        self.assertNotIn("authorization", script.lower())
        self.assertNotIn("x-hyde-tool-token", script)


if __name__ == "__main__":
    unittest.main()
