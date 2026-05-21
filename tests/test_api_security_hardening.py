import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from hyde_deep_agent import api
from hyde_deep_agent.api import app, require_runtime_session_id
from hyde_deep_agent.api_models import RunResource
from hyde_deep_agent.store import store


class FailingRuntimeClient:
    async def request(self, *_args, **_kwargs):
        raise RuntimeError("runtime rejected request")


class ApiSecurityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        store.sessions.clear()
        store.runs.clear()
        store.approvals.clear()
        store.questions.clear()
        self.client = TestClient(app)

    def test_unknown_runtime_session_id_is_rejected_even_with_ses_prefix(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            require_runtime_session_id("ses_attacker_guess")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_admin_credentials_reject_unknown_provider_before_proxy(self) -> None:
        with patch.object(api, "is_loopback_client", return_value=True):
            response = self.client.put("/v1/admin/credentials/not-a-provider", json={"apiKey": "secret"})
        self.assertEqual(response.status_code, 403)

    def test_admin_credentials_are_not_mutable_from_public_api(self) -> None:
        response = self.client.put("/v1/admin/credentials/amazon-bedrock", json={"apiKey": "secret"})
        self.assertEqual(response.status_code, 403)

    def test_internal_tool_routes_are_loopback_only(self) -> None:
        store.runs["run-public-internal"] = RunResource(id="run-public-internal", control_plane_id="default")
        response = self.client.post(
            "/v1/internal/tools/artifacts:write",
            json={"run_id": "run-public-internal", "name": "summary", "payload": {"ok": True}},
        )
        self.assertEqual(response.status_code, 403)

    def test_runtime_dispose_routes_are_not_mutable_from_public_api(self) -> None:
        single = self.client.post("/v1/admin/runtimes/default:dispose")
        all_runtimes = self.client.post("/v1/admin/runtimes:dispose-all")

        self.assertEqual(single.status_code, 403)
        self.assertEqual(all_runtimes.status_code, 403)

    def test_session_shell_route_is_removed(self) -> None:
        routes = {getattr(route, "path", "") for route in app.routes}
        self.assertNotIn("/v1/sessions/{session_id}:shell", routes)
        with patch.object(api, "is_loopback_client", return_value=True):
            response = self.client.post("/v1/sessions/ses_any:shell", json={"command": "id"})
        self.assertEqual(response.status_code, 405)

    def test_approval_reply_does_not_fabricate_success_on_runtime_failure(self) -> None:
        store.approvals["approval-1"] = {"response": "pending"}
        with patch.object(api, "is_loopback_client", return_value=True), patch.object(api, "runtime_client", return_value=FailingRuntimeClient()):
            response = self.client.post("/v1/approvals/approval-1:reply", json={"response": "approve"})

        self.assertEqual(response.status_code, 502)
        self.assertEqual(store.approvals["approval-1"], {"response": "pending"})


if __name__ == "__main__":
    unittest.main()
