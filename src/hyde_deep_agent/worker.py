from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict

from hyde_deep_agent.api_models import RunCreateRequest, RunResource
from hyde_deep_agent.config import get_settings
from hyde_deep_agent.orchestrator import HydeOrchestrator
from hyde_deep_agent.store import store


executor = ThreadPoolExecutor(max_workers=4)


def submit_run(request: RunCreateRequest) -> RunResource:
    if request.max_workers is not None and request.max_workers > get_settings().max_workers:
        raise ValueError("max_workers exceeds configured limit: %s" % get_settings().max_workers)
    control_plane = store.get_control_plane(request.control_plane_id)
    orchestrator = HydeOrchestrator()
    placeholder = RunResource(control_plane_id=request.control_plane_id, session_id=request.session_id)
    placeholder.status = "queued"
    placeholder.progress["request"] = request.model_dump(mode="json")
    store.runs[placeholder.id] = placeholder
    context: Dict[str, Any] = dict(request.context)
    context["run_id"] = placeholder.id
    request = request.model_copy(update={"context": context})
    future = executor.submit(orchestrator.run, request, control_plane)

    def finish_callback(_: object) -> None:
        try:
            run = future.result()
            store.runs[run.id] = run
        except Exception as exc:
            placeholder.status = "failed"
            placeholder.error = "%s: %s" % (type(exc).__name__, exc)

    future.add_done_callback(finish_callback)
    return placeholder
