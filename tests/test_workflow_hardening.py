import unittest
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

from hyde_deep_agent import api
from hyde_deep_agent.api import (
    cancel_run,
    internal_commit_patch,
    internal_governance_evaluate,
    internal_propose_patch,
    resume_run,
    retry_run,
)
from hyde_deep_agent.api_models import GraphPatch, GraphNode, PatchResource, RunCreateRequest, RunResource
from hyde_deep_agent.store import store
from hyde_deep_agent.worker import submit_run


def loopback_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("127.0.0.1", 12345)})


class WorkflowHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        store.runs.clear()
        store.patches.clear()
        self.run_a = RunResource(id="run-a", control_plane_id="default")
        self.run_b = RunResource(id="run-b", control_plane_id="default")
        self.run_a.result["dry_run"] = True
        self.run_b.result["dry_run"] = False
        store.runs[self.run_a.id] = self.run_a
        store.runs[self.run_b.id] = self.run_b

    def test_duplicate_patch_id_is_rejected(self) -> None:
        graph_patch = GraphPatch(
            id="patch-1",
            run_id="run-a",
            scout_name="scout",
            nodes=[GraphNode(type="fact", canonical_key="k", display_name="v")],
        )
        store.patches[graph_patch.id] = PatchResource(id=graph_patch.id, run_id="run-a", patch=graph_patch)

        with patch.object(api, "record_tool_start", return_value="call"), patch.object(api, "record_tool_finish"), patch.object(
            api, "append_high_level_event"
        ):
            with self.assertRaises(HTTPException) as ctx:
                internal_propose_patch({"run_id": "run-a", "patch": graph_patch.model_dump(mode="json")}, loopback_request())

        self.assertEqual(ctx.exception.status_code, 409)

    def test_cross_run_patch_commit_is_rejected(self) -> None:
        graph_patch = GraphPatch(
            id="patch-cross",
            run_id="run-a",
            scout_name="scout",
            nodes=[GraphNode(type="fact", canonical_key="k", display_name="v")],
        )
        store.patches[graph_patch.id] = PatchResource(id=graph_patch.id, run_id="run-a", patch=graph_patch)

        with patch.object(api, "record_tool_start", return_value="call"), patch.object(api, "record_tool_finish"):
            with self.assertRaises(HTTPException) as ctx:
                internal_commit_patch({"run_id": "run-b", "patch_id": graph_patch.id}, loopback_request())

        self.assertEqual(ctx.exception.status_code, 409)

    def test_cross_run_governance_evaluate_is_rejected(self) -> None:
        graph_patch = GraphPatch(
            id="patch-governance-cross",
            run_id="run-a",
            scout_name="scout",
            nodes=[GraphNode(type="fact", canonical_key="k", display_name="v")],
        )
        store.patches[graph_patch.id] = PatchResource(id=graph_patch.id, run_id="run-a", patch=graph_patch)

        with patch.object(api, "record_tool_start", return_value="call"), patch.object(api, "record_tool_finish"):
            with self.assertRaises(HTTPException) as ctx:
                internal_governance_evaluate({"run_id": "run-b", "patch_id": graph_patch.id}, loopback_request())

        self.assertEqual(ctx.exception.status_code, 409)

    def test_embedded_mismatched_patch_run_id_is_rejected(self) -> None:
        graph_patch = GraphPatch(
            id="patch-mismatch",
            run_id="run-b",
            scout_name="scout",
            nodes=[GraphNode(type="fact", canonical_key="k", display_name="v")],
        )

        with patch.object(api, "record_tool_start", return_value="call"), patch.object(api, "record_tool_finish"):
            with self.assertRaises(HTTPException) as ctx:
                internal_propose_patch({"run_id": "run-a", "patch": graph_patch.model_dump(mode="json")}, loopback_request())

        self.assertEqual(ctx.exception.status_code, 409)

    def test_retry_preserves_original_request(self) -> None:
        original = RunCreateRequest(
            control_plane_id="default",
            prompt="original prompt",
            limit=7,
            max_workers=2,
            dry_run=True,
            data_source_ids=["source-a"],
            context={"verification_fast": True},
        )
        self.run_a.progress["request"] = original.model_dump(mode="json")
        captured = {}

        def fake_submit(request):
            captured["request"] = request
            return RunResource(id="retry-run", control_plane_id=request.control_plane_id)

        with patch.object(api, "submit_run", side_effect=fake_submit):
            retry_run("run-a")

        self.assertEqual(captured["request"].prompt, "original prompt")
        self.assertTrue(captured["request"].dry_run)
        self.assertEqual(captured["request"].limit, 7)
        self.assertEqual(captured["request"].data_source_ids, ["source-a"])

    def test_submit_run_records_original_request_on_placeholder(self) -> None:
        class FakeFuture:
            def add_done_callback(self, _callback):
                return None

        request = RunCreateRequest(prompt="queued prompt", dry_run=True, limit=3)
        with patch("hyde_deep_agent.worker.executor.submit", return_value=FakeFuture()):
            placeholder = submit_run(request)

        self.assertEqual(store.runs[placeholder.id].progress["request"]["prompt"], "queued prompt")
        self.assertTrue(store.runs[placeholder.id].progress["request"]["dry_run"])
        self.assertEqual(store.runs[placeholder.id].progress["request"]["limit"], 3)

    def test_submit_run_rejects_request_above_configured_worker_limit(self) -> None:
        class FakeFuture:
            def add_done_callback(self, _callback):
                return None

        request = RunCreateRequest(prompt="too many workers", max_workers=65)
        with patch("hyde_deep_agent.worker.executor.submit", return_value=FakeFuture()):
            with self.assertRaises(ValueError):
                submit_run(request)

    def test_resume_from_cancelled_run_is_rejected(self) -> None:
        cancel_run("run-a")
        with self.assertRaises(HTTPException) as ctx:
            resume_run("run-a")
        self.assertEqual(ctx.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
