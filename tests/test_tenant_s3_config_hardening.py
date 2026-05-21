import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.requests import Request

from hyde_deep_agent import api
from hyde_deep_agent.api import app
from hyde_deep_agent.api_models import AgentSpec, ResourceMetadata, RunResource
from hyde_deep_agent.config import DEFAULT_BUCKET, DEFAULT_RDS_SECRET_ID, DEFAULT_TENANT_ID, Settings
from hyde_deep_agent.defaults import default_control_plane
from hyde_deep_agent.s3_store import S3Store
from hyde_deep_agent.store import store


def loopback_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 12345)})


def control_plane_with_root(root: str):
    control_plane = default_control_plane()
    for source in control_plane.spec.data_sources:
        source_type = source.type.value if hasattr(source.type, "value") else str(source.type)
        if source_type == "local":
            source.root = root
    return control_plane


class TenantS3ConfigHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_root=self.tmp.name)
        self.settings_patcher = patch.object(api, "get_settings", return_value=self.settings)
        self.settings_patcher.start()
        self.auth_patcher = patch.object(api, "is_loopback_client", return_value=True)
        self.auth_patcher.start()
        store.control_planes.clear()
        default = control_plane_with_root(self.tmp.name)
        store.control_planes[default.metadata.id] = default
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.auth_patcher.stop()
        self.settings_patcher.stop()
        self.tmp.cleanup()

    def test_control_plane_tenant_id_is_forced_to_configured_tenant(self) -> None:
        payload = control_plane_with_root(self.tmp.name).model_dump(mode="json")
        payload["metadata"]["id"] = "tenant-poison"
        payload["metadata"]["tenant_id"] = "00000000-0000-0000-0000-DEADBEEF0042"

        response = self.client.post("/v1/control-planes", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["metadata"]["tenant_id"], DEFAULT_TENANT_ID)

    def test_default_control_plane_patch_is_rejected(self) -> None:
        response = self.client.patch(
            "/v1/control-planes/default",
            json={"metadata": {"tenant_id": "00000000-0000-0000-0000-DEADBEEF0042"}},
        )

        self.assertEqual(response.status_code, 400)

    def test_graph_export_rejects_mismatched_tenant(self) -> None:
        response = self.client.get("/v1/graphs/not-the-configured-tenant:export")
        self.assertEqual(response.status_code, 403)

    def test_run_s3_keys_are_tenant_namespaced(self) -> None:
        settings = Settings(s3_prefix="hyde", tenant_id="tenant-a", s3_bucket="bucket", rds_secret_id="secret")
        key = S3Store(settings=settings, aws=None).run_key("run-1", "index.json")
        self.assertEqual(key, "hyde/tenants/tenant-a/runs/run-1/index.json")

    def test_run_index_prefix_is_tenant_namespaced(self) -> None:
        settings = Settings(s3_prefix="hyde", tenant_id="tenant-a", s3_bucket="bucket", rds_secret_id="secret")
        store = S3Store(settings=settings, aws=None)
        self.assertTrue(hasattr(store, "run_index_prefix"))
        self.assertEqual(store.run_index_prefix(), "hyde/tenants/tenant-a/runs")

    def test_s3_store_rejects_unsafe_key_segments(self) -> None:
        settings = Settings(s3_prefix="hyde", tenant_id="tenant-a", s3_bucket="bucket", rds_secret_id="secret")
        s3 = S3Store(settings=settings, aws=None)

        for run_id in ("../poison", "run/poison", ".", "bad\x00id"):
            with self.subTest(run_id=run_id):
                with self.assertRaises(ValueError):
                    s3.run_key(run_id, "index.json")

    def test_models_reject_path_like_identifiers(self) -> None:
        with self.assertRaises(ValueError):
            ResourceMetadata(id="../poison")
        with self.assertRaises(ValueError):
            AgentSpec(name="../agent", description="x", prompt="x")

    def test_source_defaults_do_not_publish_account_specific_infra_ids(self) -> None:
        self.assertEqual(DEFAULT_BUCKET, "")
        self.assertEqual(DEFAULT_RDS_SECRET_ID, "")

    def test_outside_data_root_returns_client_error_not_500(self) -> None:
        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            "/v1/data-sources",
            json={
                "metadata": {"id": "bad-root", "name": "bad-root"},
                "spec": {"name": "bad-root", "type": "local", "root": "/etc", "access_mode": "readonly", "enabled": True},
            },
        )

        self.assertEqual(response.status_code, 422)

    def test_artifact_writes_with_same_name_use_unique_keys(self) -> None:
        store.runs["run-artifacts"] = RunResource(id="run-artifacts", control_plane_id="default")

        class FakeS3Store:
            def run_key(self, run_id, *parts):
                return "/".join(("runs", run_id, *parts))

            def put_json(self, key, _payload):
                return "s3://bucket/%s" % key

            def put_text(self, key, _payload, _content_type):
                return "s3://bucket/%s" % key

        payload = {"run_id": "run-artifacts", "name": "summary", "payload": {"ok": True}}
        with patch.object(api, "S3Store", FakeS3Store), patch.object(
            api, "record_tool_start", return_value="call"
        ), patch.object(api, "record_tool_finish"), patch.object(
            api, "tool_recorder"
        ) as recorder, patch.object(
            api, "append_high_level_event"
        ):
            recorder.return_value.record.return_value = None
            first = api.internal_artifact_write(payload, loopback_request())
            second = api.internal_artifact_write(payload, loopback_request())

        self.assertNotEqual(first["s3_uri"], second["s3_uri"])


if __name__ == "__main__":
    unittest.main()
