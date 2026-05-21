from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any, Dict, List, Optional

import httpx
from tqdm import tqdm

from hyde_deep_agent.api_models import (
    ControlPlaneResource,
    RunCreateRequest,
    RunEvent,
    RunResource,
    RunStatus,
)
from hyde_deep_agent.config import Settings, get_settings
from hyde_deep_agent.data_sources import active_data_sources
from hyde_deep_agent.opencode_render import runtime_model_selector
from hyde_deep_agent.opencode_runtime import RuntimeManager
from hyde_deep_agent.runtime_security import validate_runtime_base_url
from hyde_deep_agent.s3_store import S3Store
from hyde_deep_agent.store import store
from hyde_deep_agent.trajectory import TrajectoryRecorder


class HydeOrchestrator:
    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.s3 = S3Store(self.settings)

    def emit(self, run_id: str, event_type: str, payload: Dict[str, Any], actor: str = "orchestrator") -> RunEvent:
        event = RunEvent(run_id=run_id, type=event_type, payload=payload, actor=actor)
        event = store.append_event(event)
        try:
            self.s3.write_run_event(run_id, event.sequence, event)
        except Exception:
            pass
        return event

    def create_or_prompt_runtime_session(
        self,
        run: RunResource,
        request: RunCreateRequest,
        control_plane: ControlPlaneResource,
        recorder: TrajectoryRecorder,
    ) -> str:
        instance = store.runtimes.get("default")
        if instance is None or instance.status != "running":
            raise RuntimeError("OpenCode runtime did not start")
        base_url = validate_runtime_base_url(instance.url)
        with httpx.Client(timeout=60) as client:
            session_id = request.session_id
            if not session_id:
                started = time.perf_counter()
                response = client.post(base_url + "/session", json={"title": "Hyde run %s" % run.id})
                recorder.record_runtime_http(
                    method="POST",
                    path="/session",
                    status_code=response.status_code,
                    request_payload={"title": "Hyde run %s" % run.id},
                    response_payload=response.json() if response.content else None,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    identifiers={"runtime_id": instance.id},
                )
                response.raise_for_status()
                session_id = response.json().get("id")
                run.session_id = session_id
            if not session_id:
                raise RuntimeError("OpenCode runtime did not return a session id")
            prompt = self.build_run_prompt(run, request, control_plane)
            body = {
                "agent": control_plane.spec.orchestrator.name,
                "parts": [{"type": "text", "text": prompt}],
            }
            body.update(runtime_model_selector(control_plane.spec.orchestrator.model))
            started = time.perf_counter()
            response = client.post(base_url + "/session/%s/prompt_async" % session_id, json=body)
            try:
                response_payload = response.json() if response.content else None
            except Exception:
                response_payload = {"raw": response.text}
            recorder.record_runtime_http(
                method="POST",
                path="/session/%s/prompt_async" % session_id,
                status_code=response.status_code,
                request_payload=body,
                response_payload=response_payload,
                duration_ms=(time.perf_counter() - started) * 1000,
                identifiers={"runtime_id": instance.id, "session_id": session_id},
            )
            response.raise_for_status()
            self.emit(run.id, "runtime.session.prompted", {"session_id": session_id, "runtime_id": instance.id})
            return str(session_id)

    def build_run_prompt(self, run: RunResource, request: RunCreateRequest, control_plane: ControlPlaneResource) -> str:
        sources = [
            {
                "name": source.name,
                "type": source.type.value if hasattr(source.type, "value") else str(source.type),
                "root": source.root,
                "bucket": source.bucket,
                "prefix": source.prefix,
                "uri": source.uri,
            }
            for source in active_data_sources(control_plane, request.data_source_ids)
        ]
        verification_fast = bool(request.context.get("verification_fast"))
        verification_instruction = ""
        if verification_fast:
            verification_instruction = (
                "\nVerification fast mode is enabled: delegate exactly one task to `hyde-dataset-profiler`, "
                "inspect at most one source file after the manifest, create exactly one small graph patch, "
                "evaluate/commit it, and finish immediately with HYDE_LOSSLESS_VERIFY.\n"
            )
        return (
            "%s\n\n"
            "Hyde run contract:\n"
            "- Run ID: %s\n"
            "- Execution mode: opencode\n"
            "- Control plane ID/version: %s/%s\n"
            "- Data source IDs: %s\n"
            "- Effective data sources: %s\n"
            "- Limit: %s\n"
            "- Dry run: %s\n"
            "- Tool base URL: http://127.0.0.1:%s\n\n"
            "You are the OpenCode Hyde orchestrator. Perform Plan -> Execute -> Merge entirely through OpenCode agents/subagents and Hyde tools.%s\n"
            "Do not use deterministic Python scouts. Do not write directly to RDS or S3.\n\n"
            "Required tool workflow:\n"
            "1. Inspect the configured data sources using OpenCode read/glob/grep/list/bash tools.\n"
            "2. Delegate to configured subagents with task for dataset profiling, source reflection, query-log analysis, contracts, and any control-plane-defined work.\n"
            "3. Call `python .opencode/tools/hyde_tool.py source-manifest:create '{\"run_id\":\"%s\",\"limit\":%s}'`.\n"
            "4. Create concise structured graph patches from your and subagent findings. Each patch must include `run_id`, `scout_name`, `nodes`, `edges`, `policy_entries`, `proposed_tags`, and `source_refs`.\n"
            "5. For each patch call `graph-patches:propose`, then `governance:evaluate`, then `graph-patches:commit` through `.opencode/tools/hyde_tool.py`.\n"
            "6. If dry_run is false, call `graph:export` after commits.\n"
            "7. Finish with committed counts, governance decisions, and S3 artifact URIs.\n"
        ) % (
            request.prompt,
            run.id,
            control_plane.metadata.id,
            control_plane.metadata.version,
            request.data_source_ids,
            sources,
            request.limit,
            request.dry_run,
            self.settings.api_port,
            verification_instruction,
            run.id,
            "null" if request.limit is None else request.limit,
        )

    def wait_for_runtime_completion(
        self,
        run: RunResource,
        recorder: TrajectoryRecorder,
        timeout_seconds: int,
    ) -> Dict[str, Any]:
        if not run.session_id:
            raise RuntimeError("run has no runtime session")
        instance = store.runtimes.get("default")
        if instance is None:
            raise RuntimeError("runtime instance missing")
        deadline = time.monotonic() + timeout_seconds
        stable = 0
        last_fingerprint: Optional[str] = None
        last_state: Dict[str, Any] = {}
        with tqdm(total=timeout_seconds, desc="opencode run poll", unit="s") as progress:
            last_progress = 0
            while time.monotonic() < deadline:
                if store.runs.get(run.id) and str(store.runs[run.id].status) == "cancelled":
                    raise RuntimeError("run was cancelled")
                last_state = self.lightweight_runtime_state(instance.url, run.session_id, recorder)
                fingerprint = self.snapshot_fingerprint(last_state)
                committed_patches = [
                    patch for patch in store.patches.values() if patch.run_id == run.id and patch.governance is not None
                ]
                if fingerprint == last_fingerprint and (self.snapshot_has_completed_assistant(last_state) or committed_patches):
                    stable += 1
                else:
                    stable = 0
                last_fingerprint = fingerprint
                if stable >= 2 and not self.snapshot_has_active_parts(last_state):
                    final_snapshot = recorder.snapshot_runtime_session(
                        base_url=instance.url,
                        session_id=run.session_id,
                        include_children=True,
                    )
                    return {"completed": True, "snapshot": final_snapshot}
                elapsed = min(timeout_seconds, int(timeout_seconds - max(0, deadline - time.monotonic())))
                if elapsed > last_progress:
                    progress.update(elapsed - last_progress)
                    last_progress = elapsed
                time.sleep(min(5, max(0.1, deadline - time.monotonic())))
        return {"completed": False, "snapshot": last_state, "timeout_seconds": timeout_seconds}

    def lightweight_runtime_state(self, base_url: str, session_id: str, recorder: TrajectoryRecorder) -> Dict[str, Any]:
        state: Dict[str, Any] = {"session_id": session_id, "messages": []}
        safe_base_url = validate_runtime_base_url(base_url)
        with httpx.Client(timeout=30) as client:
            for path, key, params in [
                ("/session/%s" % session_id, "session", None),
                ("/session/%s/message" % session_id, "messages", {"limit": 50}),
                ("/session/%s/children" % session_id, "children", None),
            ]:
                started = time.perf_counter()
                try:
                    response = client.get(safe_base_url + path, params=params)
                    payload = response.json() if response.content else None
                    recorder.record_runtime_http(
                        method="GET",
                        path=path,
                        status_code=response.status_code,
                        response_payload=payload,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        identifiers={"session_id": session_id},
                    )
                    response.raise_for_status()
                    state[key] = payload
                except Exception as exc:
                    recorder.record_runtime_http(
                        method="GET",
                        path=path,
                        status_code=getattr(getattr(exc, "response", None), "status_code", 502),
                        error_payload={"error": "%s: %s" % (type(exc).__name__, exc)},
                        duration_ms=(time.perf_counter() - started) * 1000,
                        identifiers={"session_id": session_id},
                    )
        if isinstance(state.get("messages"), dict):
            for key in ("data", "items", "messages"):
                if isinstance(state["messages"].get(key), list):
                    state["messages"] = state["messages"][key]
                    break
        return state

    def snapshot_fingerprint(self, snapshot: Dict[str, Any]) -> str:
        import hashlib
        import json

        return hashlib.sha256(json.dumps(snapshot.get("messages", []), sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def snapshot_has_completed_assistant(self, snapshot: Dict[str, Any]) -> bool:
        for message in reversed(snapshot.get("messages") or []):
            role = message.get("role") or message.get("info", {}).get("role") or message.get("author", {}).get("role")
            if role == "assistant":
                return True
        return False

    def snapshot_has_active_parts(self, snapshot: Dict[str, Any]) -> bool:
        active_markers = {"running", "pending", "queued", "in_progress"}
        for message in snapshot.get("messages") or []:
            for part in message.get("parts") or message.get("part") or []:
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                status = str(part.get("status") or state.get("status") or part.get("state") or "").lower()
                if status in active_markers:
                    return True
        return False

    def run(self, request: RunCreateRequest, control_plane: ControlPlaneResource) -> RunResource:
        run_kwargs: Dict[str, Any] = {
            "control_plane_id": request.control_plane_id,
            "session_id": request.session_id,
        }
        if request.context.get("run_id"):
            run_kwargs["id"] = str(request.context["run_id"])
        existing = store.runs.get(str(run_kwargs.get("id"))) if run_kwargs.get("id") else None
        run = existing if existing is not None else RunResource(**run_kwargs)
        run.control_plane_id = request.control_plane_id
        run.session_id = request.session_id
        store.runs[run.id] = run
        run.status = RunStatus.running
        run.started_at = datetime.now(timezone.utc)
        run.current_agent = control_plane.spec.orchestrator.name
        run.progress["execution_mode"] = "opencode"
        run.progress["request"] = request.model_dump(mode="json")
        run.result["dry_run"] = request.dry_run
        recorder = TrajectoryRecorder(run.id, control_plane=control_plane, s3=self.s3)
        self.s3.write_run_index(run.id, run.model_dump(mode="json"))
        self.s3.put_json(self.s3.run_key(run.id, "control-plane.json"), control_plane)
        manager = RuntimeManager(self.settings)
        rendered_config = manager.render(control_plane, "default")
        self.s3.put_json(self.s3.run_key(run.id, "runtime-config.json"), rendered_config)
        recorder.record(
            category="runtime-events",
            source="hyde-api",
            event_type="run.execution_mode",
            payload={"execution_mode": "opencode", "deterministic_scouts": False},
            redaction_state="metadata-only",
        )
        self.emit(run.id, "run.started", {"request": request.model_dump(mode="json")})

        sse_stop = None
        sse_thread = None
        try:
            instance = manager.start(control_plane, "default")
            self.emit(run.id, "runtime.started", {"runtime_id": instance.id, "url": instance.url, "status": instance.status})
            sse_stop, sse_thread = recorder.start_runtime_event_stream(
                base_url=instance.url,
                runtime_id=instance.id,
            )
            session_id = self.create_or_prompt_runtime_session(run, request, control_plane, recorder)
            run.session_id = session_id
            timeout_seconds = int(request.context.get("timeout_seconds") or control_plane.spec.orchestrator.timeout_seconds)
            completion = self.wait_for_runtime_completion(run, recorder, timeout_seconds)
            if not completion.get("completed"):
                raise TimeoutError("OpenCode session did not settle within %s seconds" % timeout_seconds)
            committed_patches = [patch for patch in store.patches.values() if patch.run_id == run.id]
            decisions = [
                patch.governance.model_dump(mode="json", exclude={"sanitized_patch"})
                for patch in committed_patches
                if patch.governance is not None
            ]
            run.status = RunStatus.succeeded
            run.completed_at = datetime.now(timezone.utc)
            run.result = {
                "execution_mode": "opencode",
                "patches": len(committed_patches),
                "decisions": decisions,
                "trajectory_prefix": self.s3.uri(self.s3.run_key(run.id, "trajectory")),
                "session_id": run.session_id,
            }
            self.emit(run.id, "run.completed", run.result)
        except Exception as exc:
            run.status = RunStatus.failed
            run.error = "%s: %s" % (type(exc).__name__, exc)
            run.completed_at = datetime.now(timezone.utc)
            recorder.record(
                category="runtime-events",
                source="hyde-api",
                event_type="run.failed",
                error_payload={"error": run.error},
                redaction_state="metadata-only",
            )
            self.emit(run.id, "run.failed", {"error": run.error})
            raise
        finally:
            if sse_stop is not None:
                sse_stop.set()
            if sse_thread is not None:
                sse_thread.join(timeout=2)
            self.s3.write_run_index(run.id, run.model_dump(mode="json"))
        return run

