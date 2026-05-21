from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from hyde_deep_agent.api_models import (
    AgentResource,
    CommandRequest,
    ControlPlaneResource,
    DataSourceSpec,
    DataSourceResource,
    GraphNode,
    GraphPatch,
    GovernanceDecision,
    GovernancePolicy,
    HealthResponse,
    ModelSelector,
    PromptRequest,
    PatchResource,
    ReplyRequest,
    RunCreateRequest,
    RunEvent,
    SessionResource,
    SkillResource,
    validate_identifier,
)
from hyde_deep_agent.aws_clients import get_aws_clients
from hyde_deep_agent.config import get_settings
from hyde_deep_agent.data_sources import active_data_sources, first_local_root
from hyde_deep_agent.db import ContextGraphDb
from hyde_deep_agent.export import export_graph_to_s3
from hyde_deep_agent.governance import GovernanceGate
from hyde_deep_agent.opencode_client import RuntimeClient, RuntimeRequestError
from hyde_deep_agent.model_proxy import BedrockOpenAIProxy, extract_run_id, sse_done, sse_from_litellm_chunk
from hyde_deep_agent.opencode_render import render_config, runtime_model_selector
from hyde_deep_agent.opencode_runtime import RuntimeManager, validate_runtime_id
from hyde_deep_agent.orchestrator import HydeOrchestrator
from hyde_deep_agent.scanner import resolve_allowed_data_root, scan_data_root
from hyde_deep_agent.s3_store import S3Store
from hyde_deep_agent.store import store
from hyde_deep_agent.trajectory import TrajectoryRecorder
from hyde_deep_agent.worker import submit_run


app = FastAPI(
    title="Hyde Deep Agent Control Plane API",
    version="0.1.0",
    openapi_version="3.1.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


PUBLIC_PATH_PREFIXES = ("/v1/health", "/v1/liveness", "/v1/readiness")
RUN_PATH_RE = re.compile(r"^/v1/runs/([^/:]+)")
SESSION_PATH_RE = re.compile(r"^/v1/sessions/([^/:]+)")
SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ALLOWED_CREDENTIAL_PROVIDERS = {"amazon-bedrock"}
TERMINAL_RUN_STATUSES = {"cancelled", "failed", "succeeded"}


@app.middleware("http")
async def record_run_scoped_api_calls(request: Request, call_next: Any) -> Any:
    if not request.url.path.startswith("/v1/"):
        return await call_next(request)
    if request.url.path.startswith(PUBLIC_PATH_PREFIXES):
        return await call_next(request)
    if request.url.path.startswith("/v1/model-proxy/"):
        return await call_next(request)
    if not request_is_authorized(request):
        return JSONResponse(status_code=403, content={"detail": "route requires loopback or admin authorization"})
    started = time.perf_counter()
    started_at = datetime_iso()
    content_length = request.headers.get("content-length")
    should_buffer_body = request.method not in {"GET", "HEAD", "OPTIONS"} and content_length not in {None, "0"}
    body_bytes = await request.body() if should_buffer_body else b""
    request_payload = decode_json_body(body_bytes)
    if request_payload is None and request.query_params:
        request_payload = {"query": dict(request.query_params)}
    run_id = run_id_from_request(
        request.url.path,
        request_payload,
        headers=dict(request.headers),
        query=dict(request.query_params),
    )

    if body_bytes:
        body_replayed = False

        async def receive() -> Dict[str, Any]:
            nonlocal body_replayed
            if body_replayed:
                return {"type": "http.request", "body": b"", "more_body": False}
            body_replayed = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}

        request._receive = receive  # type: ignore[attr-defined]
    try:
        response = await call_next(request)
    except Exception as exc:
        if run_id:
            record_api_envelope(
                run_id=run_id,
                method=request.method,
                route=request.url.path,
                status_code=500,
                request_payload=request_payload,
                error_payload={"error": "%s: %s" % (type(exc).__name__, exc)},
                started_at=started_at,
                duration_ms=(time.perf_counter() - started) * 1000,
                headers=dict(request.headers),
            )
        raise

    if response.headers.get("content-type", "").startswith("text/event-stream"):
        if run_id:
            record_api_envelope(
                run_id=run_id,
                method=request.method,
                route=request.url.path,
                status_code=response.status_code,
                request_payload=request_payload,
                response_payload={"stream": "opened", "content_type": response.headers.get("content-type")},
                started_at=started_at,
                duration_ms=(time.perf_counter() - started) * 1000,
                headers=dict(request.headers),
            )
        return response

    response_body = b""
    async for chunk in response.body_iterator:
        response_body += chunk
    response_payload = decode_json_body(response_body)
    run_id = run_id or run_id_from_response(response_payload)
    if run_id:
        record_api_envelope(
            run_id=run_id,
            method=request.method,
            route=request.url.path,
            status_code=response.status_code,
            request_payload=request_payload,
            response_payload=response_payload,
            started_at=started_at,
            duration_ms=(time.perf_counter() - started) * 1000,
            headers=dict(request.headers),
        )
    return Response(
        content=response_body,
        status_code=response.status_code,
        headers=dict(response.headers),
        media_type=response.media_type,
    )


@app.exception_handler(RuntimeRequestError)
async def runtime_request_exception_handler(_: Any, exc: RuntimeRequestError) -> JSONResponse:
    status_code = exc.status_code if exc.status_code in {400, 401, 403, 404, 409, 422} else 502
    return JSONResponse(status_code=status_code, content={"detail": exc.body})


def runtime_client(runtime_id: str = "default") -> RuntimeClient:
    runtime_id = require_safe_runtime_id(runtime_id)
    settings = get_settings()
    instance = RuntimeManager(settings).get_instance(runtime_id)
    if instance is None:
        raise not_found("runtime", runtime_id)
    return RuntimeClient(instance.url)


def datetime_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def decode_json_body(body: bytes) -> Any:
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return {"raw": body.decode("utf-8", errors="replace")}


def run_id_from_request(
    path: str,
    payload: Any,
    headers: Optional[Dict[str, Any]] = None,
    query: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    headers = headers or {}
    query = query or {}
    header_run_id = headers.get("x-hyde-run-id") or headers.get("X-Hyde-Run-Id")
    if header_run_id:
        return safe_run_id_or_none(str(header_run_id))
    query_run_id = query.get("run_id") or query.get("runId")
    if query_run_id:
        return safe_run_id_or_none(str(query_run_id))
    match = RUN_PATH_RE.match(path)
    if match:
        return safe_run_id_or_none(match.group(1))
    session_match = SESSION_PATH_RE.match(path)
    if session_match:
        session_id = session_match.group(1)
        for run in store.runs.values():
            if run.session_id == session_id:
                return run.id
    if isinstance(payload, dict):
        run_id = payload.get("run_id") or payload.get("runId")
        if run_id:
            return safe_run_id_or_none(str(run_id))
        context = payload.get("context")
        if isinstance(context, dict) and context.get("run_id"):
            return safe_run_id_or_none(str(context["run_id"]))
    return None


def run_id_from_response(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        run_id = payload.get("runId") or payload.get("run_id")
        if run_id:
            return safe_run_id_or_none(str(run_id))
    return None


def record_api_envelope(**kwargs: Any) -> None:
    run_id = kwargs.pop("run_id")
    if run_id not in store.runs:
        return
    try:
        control_plane = store.get_control_plane(store.runs[run_id].control_plane_id)
        TrajectoryRecorder(run_id, control_plane=control_plane).record_api_call(**kwargs)
    except Exception:
        pass


def append_high_level_event(run_id: str, event_type: str, payload: Dict[str, Any], actor: str = "hyde-api") -> RunEvent:
    event = store.append_event(RunEvent(run_id=run_id, type=event_type, payload=payload, actor=actor))
    try:
        S3Store().write_run_event(run_id, event.sequence, event)
    except Exception:
        pass
    return event


def runtime_model(selector: Optional[ModelSelector]) -> Optional[Dict[str, str]]:
    if selector is None:
        return None
    return runtime_model_selector(selector)


def not_found(name: str, item_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail="%s not found: %s" % (name, item_id))


def require_safe_identifier(value: str, name: str = "identifier") -> str:
    try:
        return validate_identifier(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="%s: %s" % (name, exc))


def require_safe_runtime_id(runtime_id: str) -> str:
    try:
        return validate_runtime_id(runtime_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def default_control_plane() -> ControlPlaneResource:
    return store.get_control_plane("default")


def is_loopback_client(request: Request) -> bool:
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def safe_run_id_or_none(value: str) -> Optional[str]:
    return value if SAFE_RUN_ID_RE.match(value) else None


def bearer_token(request: Request) -> Optional[str]:
    authorization = request.headers.get("authorization") or ""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token:
        return token
    return None


def request_is_authorized(request: Request) -> bool:
    if is_loopback_client(request):
        return True
    configured_token = get_settings().admin_token
    if not configured_token:
        return False
    provided_token = request.headers.get("x-hyde-admin-token") or bearer_token(request)
    return bool(provided_token and hmac.compare_digest(str(provided_token), str(configured_token)))


def require_loopback_client(request: Request) -> None:
    if not is_loopback_client(request):
        raise HTTPException(status_code=403, detail="route is loopback-only")


def require_internal_loopback(request: Request) -> None:
    require_loopback_client(request)


def status_value(value: Any) -> str:
    return str(value.value if hasattr(value, "value") else value)


def allowed_data_roots() -> List[str]:
    return [get_settings().data_root]


def validate_local_data_source(source: DataSourceSpec) -> None:
    source_type = source.type.value if hasattr(source.type, "value") else str(source.type)
    if source_type == "local":
        try:
            resolve_allowed_data_root(source.root, allowed_data_roots())
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc))


def validate_control_plane_data_sources(control_plane: ControlPlaneResource) -> None:
    for source in control_plane.spec.data_sources:
        validate_local_data_source(source)


def force_configured_tenant(resource: Any) -> None:
    metadata = getattr(resource, "metadata", None)
    if metadata is not None and hasattr(metadata, "tenant_id"):
        metadata.tenant_id = get_settings().tenant_id


def persist_active_control_plane() -> None:
    control_plane = default_control_plane()
    try:
        S3Store().put_json(
            S3Store().key("control-planes", control_plane.metadata.id, "active.json"),
            control_plane,
        )
    except Exception:
        pass


def require_runtime_session_id(session_id: str) -> None:
    if session_id in store.sessions:
        return
    for run in store.runs.values():
        if run.session_id == session_id:
            return
    raise not_found("session", session_id)


def record_model_proxy_envelope(
    *,
    run_id: Optional[str],
    request_payload: Any,
    response_payload: Any = None,
    error_payload: Any = None,
    status_code: int,
    started_at: str,
    duration_ms: float,
    upstream_request: Any = None,
    upstream_response: Any = None,
) -> None:
    if not run_id:
        return
    run_id = safe_run_id_or_none(run_id)
    if not run_id or run_id not in store.runs:
        return
    try:
        control_plane = store.get_control_plane(store.runs[run_id].control_plane_id)
        TrajectoryRecorder(run_id, control_plane=control_plane).record(
            category="model-proxy",
            source="hyde-model-proxy",
            event_type="model_proxy.chat_completion",
            method="POST",
            route="/v1/model-proxy/openai/chat/completions",
            source_endpoint="/v1/model-proxy/openai/chat/completions",
            status_code=status_code,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=error_payload,
            started_at=started_at,
            duration_ms=duration_ms,
            payload={
                "provider": "hyde-bedrock-proxy",
                "upstream_provider": "amazon-bedrock",
                "upstream_request": upstream_request,
                "upstream_response": upstream_response,
            },
            identifiers={"model": request_payload.get("model") if isinstance(request_payload, dict) else None},
            redaction_state="raw-runtime-trajectory",
        )
    except Exception:
        pass


@app.get("/v1/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(healthy=True, checks={"settings": "loaded"})


@app.get("/v1/readiness", response_model=HealthResponse)
def readiness() -> HealthResponse:
    checks: Dict[str, Any] = {}
    healthy = True
    try:
        checks["aws_identity"] = get_aws_clients().identity()
    except Exception as exc:
        healthy = False
        checks["aws_identity"] = str(exc)
    return HealthResponse(healthy=healthy, checks=checks)


@app.get("/v1/liveness", response_model=HealthResponse)
def liveness() -> HealthResponse:
    return HealthResponse(healthy=True)


@app.get("/v1/model-proxy/openai/models")
def model_proxy_models(request: Request) -> Dict[str, Any]:
    require_loopback_client(request)
    return BedrockOpenAIProxy().models()


def model_proxy_client_error() -> Dict[str, str]:
    return {"error": "upstream model proxy request failed"}


@app.post("/v1/model-proxy/openai/chat/completions")
async def model_proxy_chat_completions(request: Request) -> Any:
    require_loopback_client(request)
    started = time.perf_counter()
    started_at = datetime_iso()
    payload = await request.json()
    run_id = safe_run_id_or_none(str(request.headers.get("x-hyde-run-id") or extract_run_id(payload) or ""))
    proxy = BedrockOpenAIProxy()
    try:
        if payload.get("stream"):
            stream, upstream_request = proxy.chat_completion_stream(payload)
            model = str(payload.get("model") or get_settings().bedrock_model_id).removeprefix("bedrock/")

            def generate_model_stream() -> Any:
                chunks: List[Any] = []
                try:
                    for chunk in stream:
                        event, data = sse_from_litellm_chunk(chunk, model=model)
                        chunks.append(data)
                        yield event
                    yield sse_done()
                    record_model_proxy_envelope(
                        run_id=run_id,
                        request_payload=payload,
                        response_payload={"stream": True, "chunks": chunks},
                        status_code=200,
                        started_at=started_at,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        upstream_request=upstream_request,
                        upstream_response={"litellm_chunks": chunks},
                    )
                except Exception:
                    error_payload = model_proxy_client_error()
                    record_model_proxy_envelope(
                        run_id=run_id,
                        request_payload=payload,
                        error_payload=error_payload,
                        status_code=502,
                        started_at=started_at,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        upstream_request=upstream_request,
                    )
                    yield "data: %s\n\n" % json.dumps(error_payload, separators=(",", ":"))
                    yield sse_done()

            return StreamingResponse(generate_model_stream(), media_type="text/event-stream")

        response_payload, upstream_request, upstream_response = proxy.chat_completion(payload)
        record_model_proxy_envelope(
            run_id=run_id,
            request_payload=payload,
            response_payload=response_payload,
            status_code=200,
            started_at=started_at,
            duration_ms=(time.perf_counter() - started) * 1000,
            upstream_request=upstream_request,
            upstream_response=upstream_response,
        )
        return JSONResponse(response_payload)
    except Exception:
        error_payload = model_proxy_client_error()
        record_model_proxy_envelope(
            run_id=run_id,
            request_payload=payload,
            error_payload=error_payload,
            status_code=502,
            started_at=started_at,
            duration_ms=(time.perf_counter() - started) * 1000,
        )
        raise HTTPException(status_code=502, detail=error_payload)


@app.get("/v1/status")
def status() -> Dict[str, Any]:
    return {
        "control_planes": len(store.control_planes),
        "runtimes": len(store.runtimes),
        "sessions": len(store.sessions),
        "runs": len(store.runs),
    }


@app.get("/v1/control-planes")
def list_control_planes() -> List[ControlPlaneResource]:
    return list(store.control_planes.values())


@app.post("/v1/control-planes")
def create_control_plane(resource: ControlPlaneResource) -> ControlPlaneResource:
    require_safe_identifier(resource.metadata.id, "control_plane_id")
    force_configured_tenant(resource)
    validate_control_plane_data_sources(resource)
    store.control_planes[resource.metadata.id] = resource
    return resource


@app.get("/v1/control-planes/{control_plane_id}")
def get_control_plane(control_plane_id: str) -> ControlPlaneResource:
    require_safe_identifier(control_plane_id, "control_plane_id")
    try:
        return store.get_control_plane(control_plane_id)
    except KeyError:
        raise not_found("control plane", control_plane_id)


@app.put("/v1/control-planes/{control_plane_id}")
def put_control_plane(control_plane_id: str, resource: ControlPlaneResource) -> ControlPlaneResource:
    require_safe_identifier(control_plane_id, "control_plane_id")
    resource.metadata.id = control_plane_id
    force_configured_tenant(resource)
    validate_control_plane_data_sources(resource)
    return store.put_control_plane(resource)


@app.patch("/v1/control-planes/{control_plane_id}")
def patch_control_plane(control_plane_id: str, patch: Dict[str, Any]) -> ControlPlaneResource:
    require_safe_identifier(control_plane_id, "control_plane_id")
    if control_plane_id == "default":
        raise HTTPException(status_code=400, detail="default control plane is immutable")
    current = get_control_plane(control_plane_id)
    payload = current.model_dump(mode="json")
    patch_payload = dict(patch)
    metadata_patch = patch_payload.pop("metadata", None)
    if isinstance(metadata_patch, dict):
        payload["metadata"].update(metadata_patch)
    payload.update(patch_payload)
    updated = ControlPlaneResource.model_validate(payload)
    updated.metadata.id = control_plane_id
    force_configured_tenant(updated)
    validate_control_plane_data_sources(updated)
    return store.put_control_plane(updated)


@app.delete("/v1/control-planes/{control_plane_id}")
def delete_control_plane(control_plane_id: str) -> Dict[str, bool]:
    require_safe_identifier(control_plane_id, "control_plane_id")
    if control_plane_id == "default":
        raise HTTPException(status_code=400, detail="default control plane cannot be deleted")
    store.control_planes.pop(control_plane_id, None)
    return {"deleted": True}


@app.post("/v1/control-planes/{control_plane_id}:validate")
def validate_control_plane(control_plane_id: str) -> Dict[str, Any]:
    control_plane = get_control_plane(control_plane_id)
    return {"valid": True, "agents": 1 + len(control_plane.spec.subagents), "skills": len(control_plane.spec.skills)}


@app.post("/v1/control-planes/{control_plane_id}:render-runtime")
def render_runtime(control_plane_id: str) -> Dict[str, Any]:
    return render_config(get_control_plane(control_plane_id))


@app.post("/v1/control-planes/{control_plane_id}:activate")
def activate_control_plane(control_plane_id: str) -> Dict[str, Any]:
    require_safe_identifier(control_plane_id, "control_plane_id")
    control_plane = get_control_plane(control_plane_id)
    S3Store().put_json(S3Store().key("control-planes", control_plane.metadata.id, "active.json"), control_plane)
    instance = RuntimeManager().start(control_plane)
    return {"activated": True, "runtime": instance}


@app.get("/v1/agents")
def list_agents(mode: Optional[str] = None) -> List[Dict[str, Any]]:
    control_plane = store.get_control_plane("default")
    agents = [control_plane.spec.orchestrator] + control_plane.spec.subagents
    if mode:
        agents = [agent for agent in agents if agent.mode.value == mode]
    return [agent.model_dump(mode="json") for agent in agents]


@app.post("/v1/agents")
def create_agent(resource: AgentResource) -> AgentResource:
    require_safe_identifier(resource.metadata.id, "agent_id")
    force_configured_tenant(resource)
    store.agents[resource.metadata.id] = resource
    control_plane = default_control_plane()
    if resource.spec.mode.value == "primary":
        control_plane.spec.orchestrator = resource.spec
    else:
        control_plane.spec.subagents = [agent for agent in control_plane.spec.subagents if agent.name != resource.spec.name]
        control_plane.spec.subagents.append(resource.spec)
    persist_active_control_plane()
    return resource


@app.get("/v1/agents/{agent_id}")
def get_agent(agent_id: str) -> Dict[str, Any]:
    require_safe_identifier(agent_id, "agent_id")
    if agent_id in store.agents:
        return store.agents[agent_id].model_dump(mode="json")
    for agent in [store.get_control_plane("default").spec.orchestrator] + store.get_control_plane("default").spec.subagents:
        if agent.name == agent_id:
            return agent.model_dump(mode="json")
    raise not_found("agent", agent_id)


@app.put("/v1/agents/{agent_id}")
def put_agent(agent_id: str, resource: AgentResource) -> AgentResource:
    require_safe_identifier(agent_id, "agent_id")
    resource.metadata.id = agent_id
    force_configured_tenant(resource)
    store.agents[agent_id] = resource
    create_agent(resource)
    return resource


@app.delete("/v1/agents/{agent_id}")
def delete_agent(agent_id: str) -> Dict[str, bool]:
    require_safe_identifier(agent_id, "agent_id")
    store.agents.pop(agent_id, None)
    control_plane = default_control_plane()
    control_plane.spec.subagents = [agent for agent in control_plane.spec.subagents if agent.name != agent_id]
    persist_active_control_plane()
    return {"deleted": True}


@app.post("/v1/agents/{agent_id}:validate")
def validate_agent(agent_id: str) -> Dict[str, Any]:
    return {"valid": True, "agent": get_agent(agent_id)}


@app.post("/v1/agents/{agent_id}:render")
def render_agent(agent_id: str) -> Dict[str, Any]:
    return {"agent": get_agent(agent_id)}


@app.get("/v1/skills")
def list_skills() -> List[Dict[str, Any]]:
    return [skill.model_dump(mode="json") for skill in store.get_control_plane("default").spec.skills] + [
        skill.model_dump(mode="json") for skill in store.skills.values()
    ]


@app.post("/v1/skills")
def create_skill(resource: SkillResource) -> SkillResource:
    require_safe_identifier(resource.metadata.id, "skill_id")
    force_configured_tenant(resource)
    store.skills[resource.metadata.id] = resource
    control_plane = default_control_plane()
    control_plane.spec.skills = [skill for skill in control_plane.spec.skills if skill.name != resource.spec.name]
    control_plane.spec.skills.append(resource.spec)
    persist_active_control_plane()
    return resource


@app.get("/v1/skills/{skill_id}")
def get_skill(skill_id: str) -> Dict[str, Any]:
    require_safe_identifier(skill_id, "skill_id")
    if skill_id in store.skills:
        return store.skills[skill_id].model_dump(mode="json")
    for skill in store.get_control_plane("default").spec.skills:
        if skill.name == skill_id:
            return skill.model_dump(mode="json")
    raise not_found("skill", skill_id)


@app.put("/v1/skills/{skill_id}")
def put_skill(skill_id: str, resource: SkillResource) -> SkillResource:
    require_safe_identifier(skill_id, "skill_id")
    resource.metadata.id = skill_id
    force_configured_tenant(resource)
    store.skills[skill_id] = resource
    create_skill(resource)
    return resource


@app.delete("/v1/skills/{skill_id}")
def delete_skill(skill_id: str) -> Dict[str, bool]:
    require_safe_identifier(skill_id, "skill_id")
    store.skills.pop(skill_id, None)
    control_plane = default_control_plane()
    control_plane.spec.skills = [skill for skill in control_plane.spec.skills if skill.name != skill_id]
    persist_active_control_plane()
    return {"deleted": True}


@app.get("/v1/data-sources")
def list_data_sources() -> List[Dict[str, Any]]:
    return [source.model_dump(mode="json") for source in store.get_control_plane("default").spec.data_sources] + [
        source.model_dump(mode="json") for source in store.data_sources.values()
    ]


@app.post("/v1/data-sources")
def create_data_source(resource: DataSourceResource) -> DataSourceResource:
    require_safe_identifier(resource.metadata.id, "source_id")
    force_configured_tenant(resource)
    validate_local_data_source(resource.spec)
    store.data_sources[resource.metadata.id] = resource
    control_plane = default_control_plane()
    control_plane.spec.data_sources = [source for source in control_plane.spec.data_sources if source.name != resource.spec.name]
    control_plane.spec.data_sources.append(resource.spec)
    persist_active_control_plane()
    return resource


@app.get("/v1/data-sources/{source_id}")
def get_data_source(source_id: str) -> Dict[str, Any]:
    require_safe_identifier(source_id, "source_id")
    if source_id in store.data_sources:
        return store.data_sources[source_id].model_dump(mode="json")
    for source in store.get_control_plane("default").spec.data_sources:
        if source.name == source_id:
            return source.model_dump(mode="json")
    raise not_found("data source", source_id)


@app.patch("/v1/data-sources/{source_id}")
def patch_data_source(source_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
    require_safe_identifier(source_id, "source_id")
    control_plane = store.get_control_plane("default")
    for idx, source in enumerate(control_plane.spec.data_sources):
        if source.name == source_id:
            payload = source.model_dump(mode="json")
            payload.update(patch.get("spec", patch))
            try:
                updated = type(source).model_validate(payload)
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=exc.errors())
            validate_local_data_source(updated)
            control_plane.spec.data_sources[idx] = updated
            persist_active_control_plane()
            return control_plane.spec.data_sources[idx].model_dump(mode="json")
    raise not_found("data source", source_id)


@app.put("/v1/data-sources/{source_id}")
def put_data_source(source_id: str, resource: DataSourceResource) -> DataSourceResource:
    require_safe_identifier(source_id, "source_id")
    resource.metadata.id = source_id
    force_configured_tenant(resource)
    resource.spec.name = resource.spec.name or source_id
    validate_local_data_source(resource.spec)
    store.data_sources[source_id] = resource
    control_plane = default_control_plane()
    control_plane.spec.data_sources = [source for source in control_plane.spec.data_sources if source.name != source_id and source.name != resource.spec.name]
    control_plane.spec.data_sources.append(resource.spec)
    persist_active_control_plane()
    return resource


@app.delete("/v1/data-sources/{source_id}")
def delete_data_source(source_id: str) -> Dict[str, bool]:
    require_safe_identifier(source_id, "source_id")
    store.data_sources.pop(source_id, None)
    control_plane = default_control_plane()
    control_plane.spec.data_sources = [source for source in control_plane.spec.data_sources if source.name != source_id]
    persist_active_control_plane()
    return {"deleted": True}


@app.post("/v1/data-sources/{source_id}:scan")
def scan_data_source(source_id: str, limit: Optional[int] = None) -> Dict[str, Any]:
    require_safe_identifier(source_id, "source_id")
    source = get_data_source(source_id)
    manifest = scan_data_root(source.get("root") or source.get("spec", {}).get("root"), limit, allowed_roots=allowed_data_roots())
    return manifest.model_dump(mode="json")


@app.get("/v1/runtimes")
def list_runtimes() -> List[Any]:
    return list(store.runtimes.values())


@app.post("/v1/runtimes/{runtime_id}:start")
def start_runtime(runtime_id: str) -> Any:
    runtime_id = require_safe_runtime_id(runtime_id)
    return RuntimeManager().start(store.get_control_plane("default"), runtime_id)


@app.post("/v1/runtimes/{runtime_id}:stop")
def stop_runtime(runtime_id: str) -> Any:
    runtime_id = require_safe_runtime_id(runtime_id)
    try:
        return RuntimeManager().stop(runtime_id)
    except KeyError:
        raise not_found("runtime", runtime_id)


@app.post("/v1/runtimes/{runtime_id}:restart")
def restart_runtime(runtime_id: str) -> Any:
    runtime_id = require_safe_runtime_id(runtime_id)
    return RuntimeManager().restart(store.get_control_plane("default"), runtime_id)


@app.get("/v1/runtimes/{runtime_id}/health")
def runtime_health(runtime_id: str) -> Dict[str, Any]:
    runtime_id = require_safe_runtime_id(runtime_id)
    if RuntimeManager().get_instance(runtime_id) is None:
        raise not_found("runtime", runtime_id)
    return RuntimeManager().health(runtime_id)


@app.get("/v1/runtimes/{runtime_id}/config")
def runtime_config(runtime_id: str) -> Dict[str, Any]:
    runtime_id = require_safe_runtime_id(runtime_id)
    instance = RuntimeManager().get_instance(runtime_id)
    if instance is None:
        raise not_found("runtime", runtime_id)
    return instance.config or render_runtime("default")


@app.get("/v1/runtimes/{runtime_id}/agents")
async def runtime_agents(runtime_id: str) -> Any:
    runtime_id = require_safe_runtime_id(runtime_id)
    return await runtime_client(runtime_id).request("GET", "/agent")


@app.get("/v1/runtimes/{runtime_id}/tools")
async def runtime_tools(runtime_id: str, provider: str = "amazon-bedrock", model: str = Query(default="")) -> Any:
    runtime_id = require_safe_runtime_id(runtime_id)
    model = model or get_settings().bedrock_model_id
    return await runtime_client(runtime_id).request("GET", "/experimental/tool", params={"provider": provider, "model": model})


@app.get("/v1/runtimes/{runtime_id}/mcp")
async def runtime_mcp(runtime_id: str) -> Any:
    runtime_id = require_safe_runtime_id(runtime_id)
    return await runtime_client(runtime_id).request("GET", "/mcp")


@app.get("/v1/runtimes/{runtime_id}/resources")
async def runtime_resources(runtime_id: str) -> Any:
    runtime_id = require_safe_runtime_id(runtime_id)
    return await runtime_client(runtime_id).request("GET", "/experimental/resource")


@app.get("/v1/runtimes/{runtime_id}/events")
async def runtime_events(runtime_id: str) -> StreamingResponse:
    runtime_id = require_safe_runtime_id(runtime_id)
    async def stream() -> Any:
        async for event in runtime_client(runtime_id).event_stream():
            yield "event: runtime\ndata: %s\n\n" % json.dumps(event)

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/v1/sessions")
async def list_sessions() -> Any:
    try:
        return await runtime_client().list_sessions()
    except Exception:
        return list(store.sessions.values())


@app.post("/v1/sessions")
async def create_session(payload: Dict[str, Any]) -> Any:
    title = payload.get("title", "Hyde Deep Agent Session")
    try:
        return await runtime_client().create_session(title)
    except Exception:
        session = SessionResource(title=title)
        store.sessions[session.id] = session
        return session


@app.get("/v1/sessions/status")
async def session_status() -> Any:
    return await runtime_client().request("GET", "/session/status")


@app.get("/v1/sessions/{session_id}")
async def get_session(session_id: str) -> Any:
    try:
        return await runtime_client().request("GET", "/session/%s" % session_id)
    except Exception:
        if session_id in store.sessions:
            return store.sessions[session_id]
        raise not_found("session", session_id)


@app.patch("/v1/sessions/{session_id}")
async def patch_session(session_id: str, payload: Dict[str, Any]) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("PATCH", "/session/%s" % session_id, json=payload)


@app.delete("/v1/sessions/{session_id}")
async def delete_session(session_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("DELETE", "/session/%s" % session_id)


@app.get("/v1/sessions/{session_id}/children")
async def session_children(session_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("GET", "/session/%s/children" % session_id)


@app.get("/v1/sessions/{session_id}/messages")
async def session_messages(session_id: str, limit: int = Query(default=100, ge=1, le=1000), before: Optional[str] = None) -> Any:
    require_runtime_session_id(session_id)
    params: Dict[str, Any] = {"limit": limit}
    if before:
        params["before"] = before
    return await runtime_client().request("GET", "/session/%s/message" % session_id, params=params)


@app.get("/v1/sessions/{session_id}/messages/{message_id}")
async def session_message(session_id: str, message_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("GET", "/session/%s/message/%s" % (session_id, message_id))


@app.get("/v1/sessions/{session_id}/todos")
async def session_todos(session_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("GET", "/session/%s/todo" % session_id)


@app.get("/v1/sessions/{session_id}/diff")
async def session_diff(session_id: str, message_id: Optional[str] = None) -> Any:
    require_runtime_session_id(session_id)
    params = {"messageID": message_id} if message_id else {}
    return await runtime_client().request("GET", "/session/%s/diff" % session_id, params=params)


@app.post("/v1/sessions/{session_id}:prompt")
async def session_prompt(session_id: str, request: PromptRequest) -> Any:
    require_runtime_session_id(session_id)
    body = {"parts": request.parts or [{"type": "text", "text": request.prompt}]}
    if request.agent:
        body["agent"] = request.agent
    model = runtime_model(request.model)
    if model:
        body.update(model)
    return await runtime_client().request("POST", "/session/%s/message" % session_id, json=body)


@app.post("/v1/sessions/{session_id}:prompt-async")
async def session_prompt_async(session_id: str, request: PromptRequest) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().prompt_async(session_id, request.prompt, request.agent, runtime_model(request.model))


@app.post("/v1/sessions/{session_id}:command")
async def session_command(session_id: str, request: CommandRequest) -> Any:
    require_runtime_session_id(session_id)
    try:
        return await runtime_client().command(session_id, request.command, request.arguments, request.agent, runtime_model(request.model))
    except RuntimeRequestError as exc:
        if exc.status_code >= 500:
            raise HTTPException(status_code=400, detail={"runtime": "command rejected", "body": exc.body})
        raise


@app.post("/v1/sessions/{session_id}:abort")
async def session_abort(session_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().abort(session_id)


@app.post("/v1/sessions/{session_id}:fork")
async def session_fork(session_id: str, payload: Dict[str, Any]) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("POST", "/session/%s/fork" % session_id, json=payload)


@app.post("/v1/sessions/{session_id}:summarize")
async def session_summarize(session_id: str, payload: Dict[str, Any]) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("POST", "/session/%s/summarize" % session_id, json=payload)


@app.post("/v1/sessions/{session_id}:share")
async def session_share(session_id: str) -> Any:
    require_runtime_session_id(session_id)
    if default_control_plane().spec.runtime.share == "disabled":
        raise HTTPException(status_code=409, detail="session sharing is disabled by the active control plane")
    return await runtime_client().request("POST", "/session/%s/share" % session_id)


@app.post("/v1/sessions/{session_id}:unshare")
async def session_unshare(session_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("DELETE", "/session/%s/share" % session_id)


@app.post("/v1/sessions/{session_id}:revert")
async def session_revert(session_id: str, payload: Dict[str, Any]) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("POST", "/session/%s/revert" % session_id, json=payload)


@app.post("/v1/sessions/{session_id}:unrevert")
async def session_unrevert(session_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("POST", "/session/%s/unrevert" % session_id)


@app.delete("/v1/sessions/{session_id}/messages/{message_id}")
async def delete_message(session_id: str, message_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("DELETE", "/session/%s/message/%s" % (session_id, message_id))


@app.patch("/v1/sessions/{session_id}/messages/{message_id}/parts/{part_id}")
async def update_part(session_id: str, message_id: str, part_id: str, payload: Dict[str, Any]) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("PATCH", "/session/%s/message/%s/part/%s" % (session_id, message_id, part_id), json=payload)


@app.delete("/v1/sessions/{session_id}/messages/{message_id}/parts/{part_id}")
async def delete_part(session_id: str, message_id: str, part_id: str) -> Any:
    require_runtime_session_id(session_id)
    return await runtime_client().request("DELETE", "/session/%s/message/%s/part/%s" % (session_id, message_id, part_id))


@app.get("/v1/runs")
def list_runs() -> List[Any]:
    return list(store.runs.values())


@app.post("/v1/runs", status_code=202)
def create_run(request: RunCreateRequest, background_tasks: BackgroundTasks, response: Response) -> Dict[str, Any]:
    try:
        store.get_control_plane(request.control_plane_id)
    except KeyError:
        raise not_found("control plane", request.control_plane_id)
    try:
        run = submit_run(request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    response.headers["Location"] = "/v1/runs/%s" % run.id
    return {
        "runId": run.id,
        "statusUrl": "/v1/runs/%s" % run.id,
        "eventsUrl": "/v1/runs/%s/events" % run.id,
        "logsUrl": "/v1/runs/%s/logs" % run.id,
    }


@app.get("/v1/runs/{run_id}")
def get_run(run_id: str) -> Any:
    if run_id not in store.runs:
        raise not_found("run", run_id)
    return store.runs[run_id]


@app.post("/v1/runs/{run_id}:cancel")
def cancel_run(run_id: str) -> Any:
    run = get_run(run_id)
    if status_value(run.status) in TERMINAL_RUN_STATUSES:
        return run
    run.status = "cancelled"
    return run


@app.post("/v1/runs/{run_id}:pause")
def pause_run(run_id: str) -> Any:
    run = get_run(run_id)
    if status_value(run.status) not in {"queued", "planning", "running", "waiting_for_approval"}:
        raise HTTPException(status_code=409, detail="run cannot be paused from status %s" % status_value(run.status))
    run.status = "paused"
    return run


@app.post("/v1/runs/{run_id}:resume")
def resume_run(run_id: str) -> Any:
    run = get_run(run_id)
    if status_value(run.status) != "paused":
        raise HTTPException(status_code=409, detail="run cannot be resumed from status %s" % status_value(run.status))
    run.status = "running"
    return run


@app.post("/v1/runs/{run_id}:retry")
def retry_run(run_id: str) -> Dict[str, Any]:
    original = get_run(run_id)
    raw_request = original.progress.get("request") if isinstance(original.progress, dict) else None
    if isinstance(raw_request, dict):
        request = RunCreateRequest.model_validate(raw_request)
    else:
        request = RunCreateRequest(control_plane_id=original.control_plane_id, session_id=original.session_id)
    return {"retryOf": run_id, "run": submit_run(request).model_dump(mode="json")}


@app.get("/v1/runs/{run_id}/events")
async def run_events(run_id: str, after: Optional[int] = None) -> StreamingResponse:
    get_run(run_id)

    async def stream() -> Any:
        seen = after or 0
        while True:
            rows = S3Store().read_run_events(run_id, seen)
            if not rows:
                rows = [event.model_dump(mode="json") for event in store.list_events(run_id, seen)]
            for event in rows:
                sequence = int(event.get("sequence") or 0)
                seen = sequence
                try:
                    tool_recorder(run_id).record(
                        category="api-calls",
                        source="hyde-api",
                        event_type="sse.run_event",
                        payload=event,
                        route="/v1/runs/%s/events" % run_id,
                        method="GET",
                        redaction_state="metadata-only",
                    )
                except Exception:
                    pass
                yield "event: %s\nid: %s\ndata: %s\n\n" % (
                    event.get("type", "run.event"),
                    sequence,
                    json.dumps(event),
                )
            current = store.runs.get(run_id)
            if current and current.status in {"succeeded", "failed", "cancelled"} and not rows:
                break
            await asyncio.sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/v1/runs/{run_id}/logs")
def run_logs(run_id: str) -> Dict[str, Any]:
    get_run(run_id)
    s3 = S3Store()
    events = s3.read_run_events(run_id)
    if not events:
        events = [event.model_dump(mode="json") for event in store.list_events(run_id)]
    return {
        "run_id": run_id,
        "events": events,
        "s3_prefix": s3.uri(s3.run_key(run_id)),
        "trajectory_prefix": s3.uri(s3.run_key(run_id, "trajectory")),
        "trajectory_manifest": s3.uri(s3.run_key(run_id, "trajectory", "manifest.json")),
    }


@app.get("/v1/runs/{run_id}/artifacts")
def run_artifacts(run_id: str) -> Dict[str, Any]:
    get_run(run_id)
    s3 = S3Store()
    run_prefix = s3.run_key(run_id)
    keys = s3.list_keys(run_prefix)
    return {
        "run_id": run_id,
        "s3_prefix": s3.uri(run_prefix),
        "trajectory_prefix": s3.uri(s3.run_key(run_id, "trajectory")),
        "artifacts": [
            {
                "key": key,
                "uri": s3.uri(key),
                "relative_key": key[len(run_prefix) :].lstrip("/"),
            }
            for key in keys
        ],
        "trajectory": s3.list_run_trajectory(run_id),
    }


@app.get("/v1/runs/{run_id}/patches")
def run_patches(run_id: str) -> List[Any]:
    get_run(run_id)
    return [patch for patch in store.patches.values() if patch.run_id == run_id]


@app.get("/v1/runs/{run_id}/messages")
def run_messages(run_id: str, include_parts: bool = Query(default=False)) -> Dict[str, Any]:
    get_run(run_id)
    s3 = S3Store()
    envelopes = s3.read_run_trajectory_category(run_id, "sessions")
    messages: List[Any] = []
    parts: List[Any] = []
    for envelope in envelopes:
        event_type = envelope.get("event_type") if isinstance(envelope, dict) else None
        if event_type == "message.snapshot":
            messages.append(envelope if include_parts else envelope.get("payload"))
        elif event_type == "message.part.snapshot":
            parts.append(envelope if include_parts else envelope.get("payload"))
    if not messages:
        events = store.list_events(run_id)
        messages = [event.model_dump(mode="json") for event in events]
    response: Dict[str, Any] = {"run_id": run_id, "messages": messages}
    if include_parts:
        response["parts"] = parts
    return response


@app.get("/v1/runs/{run_id}/trajectory")
def run_trajectory(run_id: str, category: Optional[str] = None) -> Dict[str, Any]:
    get_run(run_id)
    s3 = S3Store()
    if category:
        rows = s3.read_run_trajectory_category(run_id, category)
        return {"run_id": run_id, "category": category, "items": rows}
    return {
        "run_id": run_id,
        "manifest": read_optional_json(s3, s3.run_key(run_id, "trajectory", "manifest.json")),
        "objects": s3.list_run_trajectory(run_id),
    }


@app.get("/v1/runs/{run_id}/trajectory/sessions/{session_id}")
def run_trajectory_session(run_id: str, session_id: str, include_messages: bool = Query(default=True)) -> Dict[str, Any]:
    get_run(run_id)
    s3 = S3Store()
    session_key = s3.run_key(run_id, "trajectory", "sessions", "%s.json" % session_id)
    response: Dict[str, Any] = {
        "run_id": run_id,
        "session_id": session_id,
        "session": read_optional_json(s3, session_key),
        "s3_prefix": s3.uri(s3.run_key(run_id, "trajectory", "sessions", session_id)),
    }
    if include_messages:
        response["messages"] = s3.read_run_trajectory_category(run_id, "sessions", session_id, "messages")
        response["parts"] = s3.read_run_trajectory_category(run_id, "sessions", session_id, "parts")
    return response


def read_optional_json(s3: S3Store, key: str) -> Any:
    try:
        return s3.read_json(key)
    except Exception:
        return None


def tool_recorder(run_id: str) -> TrajectoryRecorder:
    control_plane = store.get_control_plane(store.runs[run_id].control_plane_id) if run_id in store.runs else default_control_plane()
    return TrajectoryRecorder(run_id, control_plane=control_plane)


def require_tool_run(payload: Dict[str, Any]) -> str:
    run_id = str(payload.get("run_id") or payload.get("runId") or "")
    if not run_id:
        raise HTTPException(status_code=422, detail="run_id is required")
    if not SAFE_RUN_ID_RE.match(run_id):
        raise HTTPException(status_code=422, detail="invalid run_id")
    if run_id not in store.runs:
        raise not_found("run", run_id)
    return run_id


def require_run_mutable(run_id: str) -> None:
    run = store.runs[run_id]
    if status_value(run.status) in TERMINAL_RUN_STATUSES:
        raise HTTPException(status_code=409, detail="run is terminal: %s" % status_value(run.status))


def validate_patch_payload(payload: Dict[str, Any], run_id: str) -> GraphPatch:
    raw_patch = dict(payload.get("patch") or payload)
    raw_patch.setdefault("run_id", run_id)
    raw_patch.setdefault("scout_name", payload.get("agent") or payload.get("subagent") or "opencode-agent")
    raw_patch.setdefault("nodes", [])
    raw_patch.setdefault("edges", [])
    raw_patch.setdefault("policy_entries", [])
    raw_patch.setdefault("proposed_tags", [])
    raw_patch.setdefault("source_refs", [])
    try:
        patch = GraphPatch.model_validate(raw_patch)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors())
    if patch.run_id != run_id:
        raise HTTPException(status_code=409, detail="patch run_id does not match tool run_id")
    return patch


def patch_content_hash(patch: GraphPatch) -> str:
    payload = patch.model_dump(mode="json")
    payload.pop("id", None)
    payload.pop("created_at", None)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def request_dry_run(run_id: str) -> bool:
    run = store.runs[run_id]
    raw_request = run.progress.get("request") if isinstance(run.progress, dict) else None
    if isinstance(raw_request, dict) and "dry_run" in raw_request:
        return bool(raw_request["dry_run"])
    return bool(run.result.get("dry_run"))


def record_tool_start(run_id: str, tool_name: str, payload: Dict[str, Any]) -> str:
    call_id = str(payload.get("tool_call_id") or uuid4())
    tool_recorder(run_id).record_internal_tool(
        phase="request",
        tool_name=tool_name,
        input_payload=payload,
        identifiers={
            "tool_call_id": call_id,
            "session_id": payload.get("session_id"),
            "agent": payload.get("agent"),
            "subagent": payload.get("subagent"),
        },
    )
    return call_id


def record_tool_finish(
    run_id: str,
    tool_name: str,
    call_id: str,
    output: Optional[Dict[str, Any]] = None,
    error: Optional[Dict[str, Any]] = None,
    status_code: int = 200,
    started: Optional[float] = None,
    redaction_state: str = "raw-runtime-trajectory",
) -> None:
    duration_ms = ((time.perf_counter() - started) * 1000) if started is not None else None
    tool_recorder(run_id).record_internal_tool(
        phase="response",
        tool_name=tool_name,
        output_payload=output,
        error_payload=error,
        status_code=status_code,
        duration_ms=duration_ms,
        identifiers={"tool_call_id": call_id},
        redaction_state=redaction_state,
    )


@app.post("/v1/internal/tools/source-manifest:create")
def internal_source_manifest(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
    require_internal_loopback(request)
    run_id = require_tool_run(payload)
    require_run_mutable(run_id)
    started = time.perf_counter()
    call_id = record_tool_start(run_id, "source-manifest:create", payload)
    try:
        run = store.runs[run_id]
        control_plane = store.get_control_plane(run.control_plane_id)
        source_id = payload.get("data_source_id") or payload.get("source_id")
        data_source_ids = [str(source_id)] if source_id else payload.get("data_source_ids")
        try:
            sources = active_data_sources(control_plane, data_source_ids)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        data_root = None
        for source in sources:
            source_type = source.type.value if hasattr(source.type, "value") else str(source.type)
            if source_type == "local":
                data_root = source.root
                break
        if not data_root:
            raise HTTPException(status_code=422, detail="no local data source root available")
        manifest = scan_data_root(str(data_root), payload.get("limit"), allowed_roots=allowed_data_roots())
        uri = S3Store().put_json(S3Store().run_key(run_id, "manifest.json"), manifest)
        output = {"run_id": run_id, "manifest": manifest.model_dump(mode="json"), "s3_uri": uri}
        append_high_level_event(run_id, "source_manifest.created", {"files": len(manifest.files), "s3_uri": uri}, "hyde-internal-tool")
        record_tool_finish(run_id, "source-manifest:create", call_id, output, started=started)
        return output
    except HTTPException as exc:
        error = {"detail": exc.detail}
        record_tool_finish(run_id, "source-manifest:create", call_id, error=error, status_code=exc.status_code, started=started)
        raise
    except Exception as exc:
        error = {"error": "%s: %s" % (type(exc).__name__, exc)}
        record_tool_finish(run_id, "source-manifest:create", call_id, error=error, status_code=500, started=started)
        raise HTTPException(status_code=500, detail=error)


@app.post("/v1/internal/tools/graph-patches:propose")
def internal_propose_patch(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
    require_internal_loopback(request)
    run_id = require_tool_run(payload)
    require_run_mutable(run_id)
    started = time.perf_counter()
    call_id = record_tool_start(run_id, "graph-patches:propose", payload)
    try:
        patch = validate_patch_payload(payload, run_id)
        if patch.id in store.patches:
            raise HTTPException(status_code=409, detail="patch already exists: %s" % patch.id)
        new_hash = patch_content_hash(patch)
        for existing in store.patches.values():
            if existing.run_id == run_id and patch_content_hash(existing.patch) == new_hash:
                raise HTTPException(status_code=409, detail="identical patch content already proposed for this run")
        resource = PatchResource(id=patch.id, run_id=run_id, status="proposed", patch=patch)
        store.patches[patch.id] = resource
        output = {"run_id": run_id, "patch_id": patch.id, "nodes": len(patch.nodes), "edges": len(patch.edges), "status": "proposed"}
        append_high_level_event(run_id, "patch.proposed", output, payload.get("agent") or "opencode-agent")
        record_tool_finish(run_id, "graph-patches:propose", call_id, output, started=started)
        return output
    except HTTPException as exc:
        error = {"detail": exc.detail}
        record_tool_finish(run_id, "graph-patches:propose", call_id, error=error, status_code=exc.status_code, started=started)
        raise


@app.post("/v1/internal/tools/graph-patches:list")
def internal_list_patches(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
    require_internal_loopback(request)
    run_id = require_tool_run(payload)
    started = time.perf_counter()
    call_id = record_tool_start(run_id, "graph-patches:list", payload)
    patches = [
        {
            "patch_id": patch.id,
            "status": patch.status,
            "nodes": len(patch.patch.nodes),
            "edges": len(patch.patch.edges),
            "has_governance": patch.governance is not None,
        }
        for patch in store.patches.values()
        if patch.run_id == run_id
    ]
    output = {"run_id": run_id, "patches": patches}
    record_tool_finish(run_id, "graph-patches:list", call_id, output, started=started, redaction_state="metadata-only")
    return output


@app.post("/v1/internal/tools/governance:evaluate")
def internal_governance_evaluate(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
    require_internal_loopback(request)
    run_id = require_tool_run(payload)
    require_run_mutable(run_id)
    started = time.perf_counter()
    call_id = record_tool_start(run_id, "governance:evaluate", payload)
    try:
        patch_id = payload.get("patch_id")
        existing = store.patches.get(str(patch_id)) if patch_id else None
        if existing and existing.run_id != run_id:
            raise HTTPException(status_code=409, detail="patch belongs to a different run")
        patch = existing.patch if existing else validate_patch_payload(payload, run_id)
        decision = GovernanceGate().evaluate(patch, use_llm=False)
        sanitized = decision.sanitized_patch or patch
        decision_id = str(uuid4())
        store.patches[patch.id] = PatchResource(id=patch.id, run_id=run_id, status=decision.action, patch=sanitized, governance=decision)
        output = {
            "run_id": run_id,
            "patch_id": patch.id,
            "governance_decision_id": decision_id,
            "decision": decision.model_dump(mode="json", exclude={"sanitized_patch"}),
            "sanitized_patch": sanitized.model_dump(mode="json"),
        }
        tool_recorder(run_id).record(
            category="governance",
            source="governance-gate",
            event_type="governance.decision",
            payload=output,
            identifiers={"governance_decision_id": decision_id, "tool_call_id": call_id},
            redaction_state="sanitized-graph-payload" if decision.action != "block" else "blocked-payload",
        )
        append_high_level_event(run_id, "patch.governed", {"patch_id": patch.id, "action": decision.action}, "governance-gate")
        record_tool_finish(
            run_id,
            "governance:evaluate",
            call_id,
            output,
            started=started,
            redaction_state="sanitized-graph-payload" if decision.action != "block" else "blocked-payload",
        )
        return output
    except HTTPException as exc:
        error = {"detail": exc.detail}
        record_tool_finish(run_id, "governance:evaluate", call_id, error=error, status_code=exc.status_code, started=started)
        raise


@app.post("/v1/internal/tools/graph-patches:commit")
def internal_commit_patch(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
    require_internal_loopback(request)
    run_id = require_tool_run(payload)
    require_run_mutable(run_id)
    started = time.perf_counter()
    call_id = record_tool_start(run_id, "graph-patches:commit", payload)
    try:
        patch_id = payload.get("patch_id")
        existing = store.patches.get(str(patch_id)) if patch_id else None
        if existing and existing.run_id != run_id:
            raise HTTPException(status_code=409, detail="patch belongs to a different run")
        if existing and existing.status in {"committed", "dry-run"}:
            raise HTTPException(status_code=409, detail="patch already committed: %s" % existing.id)
        patch = existing.patch if existing else validate_patch_payload(payload, run_id)
        decision: GovernanceDecision
        if existing and existing.governance:
            decision = existing.governance
            sanitized = existing.patch
        else:
            decision = GovernanceGate().evaluate(patch, use_llm=False)
            sanitized = decision.sanitized_patch or patch
        action = decision.action
        proposed_uri = S3Store().write_proposed_patch(run_id, sanitized.id, sanitized)
        sanitized_uri = S3Store().write_sanitized_patch(run_id, sanitized.id, sanitized)
        counts = {"nodes": 0, "edges": 0, "policies": 0}
        dry_run = request_dry_run(run_id)
        if action in {"allow", "redact"} and not dry_run:
            counts = ContextGraphDb().merge_patch(sanitized, action, decision.model_dump(mode="json", exclude={"sanitized_patch"}))
        status = "dry-run" if dry_run else "committed"
        store.patches[sanitized.id] = PatchResource(id=sanitized.id, run_id=run_id, status=status, patch=sanitized, governance=decision)
        output = {
            "run_id": run_id,
            "patch_id": sanitized.id,
            "action": action,
            "dry_run": dry_run,
            "counts": counts,
            "proposed_uri": proposed_uri,
            "sanitized_uri": sanitized_uri,
        }
        tool_recorder(run_id).record(
            category="commits",
            source="rds-commit",
            event_type="graph_patch.commit",
            payload=output,
            request_payload={"patch_id": sanitized.id, "dry_run": dry_run},
            response_payload=output,
            identifiers={"tool_call_id": call_id},
            redaction_state="sanitized-graph-payload" if action != "block" else "blocked-payload",
        )
        append_high_level_event(run_id, "patch.committed", output, "governance-gate")
        record_tool_finish(
            run_id,
            "graph-patches:commit",
            call_id,
            output,
            started=started,
            redaction_state="sanitized-graph-payload" if action != "block" else "blocked-payload",
        )
        return output
    except HTTPException as exc:
        error = {"detail": exc.detail}
        record_tool_finish(run_id, "graph-patches:commit", call_id, error=error, status_code=exc.status_code, started=started)
        raise
    except Exception as exc:
        error = {"error": "%s: %s" % (type(exc).__name__, exc)}
        record_tool_finish(run_id, "graph-patches:commit", call_id, error=error, status_code=500, started=started)
        raise HTTPException(status_code=500, detail=error)


@app.post("/v1/internal/tools/artifacts:write")
def internal_artifact_write(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
    require_internal_loopback(request)
    run_id = require_tool_run(payload)
    require_run_mutable(run_id)
    started = time.perf_counter()
    call_id = record_tool_start(run_id, "artifacts:write", payload)
    try:
        name = str(payload.get("name") or payload.get("artifact_id") or uuid4())
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:180]
        artifact_id = "%s-%s" % (safe_name, uuid4().hex)
        content_type = str(payload.get("content_type") or "application/json")
        artifact_payload = payload.get("payload")
        if content_type == "application/json":
            uri = S3Store().put_json(S3Store().run_key(run_id, "artifacts", "%s.json" % artifact_id), artifact_payload)
        else:
            uri = S3Store().put_text(S3Store().run_key(run_id, "artifacts", artifact_id), str(artifact_payload), content_type)
        output = {"run_id": run_id, "artifact_id": artifact_id, "name": safe_name, "s3_uri": uri, "content_type": content_type}
        tool_recorder(run_id).record(
            category="artifacts",
            source="s3-write",
            event_type="artifact.write",
            payload=output,
            request_payload=payload,
            response_payload=output,
            identifiers={"tool_call_id": call_id, "artifact_id": artifact_id},
        )
        append_high_level_event(run_id, "artifact.written", output, "hyde-internal-tool")
        record_tool_finish(run_id, "artifacts:write", call_id, output, started=started)
        return output
    except Exception as exc:
        error = {"error": "%s: %s" % (type(exc).__name__, exc)}
        record_tool_finish(run_id, "artifacts:write", call_id, error=error, status_code=500, started=started)
        raise HTTPException(status_code=500, detail=error)


@app.post("/v1/internal/tools/graph:export")
def internal_graph_export(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
    require_internal_loopback(request)
    run_id = require_tool_run(payload)
    require_run_mutable(run_id)
    started = time.perf_counter()
    call_id = record_tool_start(run_id, "graph:export", payload)
    try:
        export_result = export_graph_to_s3()
        output = {"run_id": run_id, "export": export_result.model_dump(mode="json")}
        tool_recorder(run_id).record(
            category="commits",
            source="s3-write",
            event_type="graph.export",
            payload=output,
            response_payload=output,
            identifiers={"tool_call_id": call_id},
        )
        append_high_level_event(run_id, "graph.exported", output, "hyde-internal-tool")
        record_tool_finish(run_id, "graph:export", call_id, output, started=started)
        return output
    except Exception as exc:
        error = {"error": "%s: %s" % (type(exc).__name__, exc)}
        record_tool_finish(run_id, "graph:export", call_id, error=error, status_code=500, started=started)
        raise HTTPException(status_code=500, detail=error)


@app.get("/v1/patches")
def list_patches() -> List[Any]:
    return list(store.patches.values())


@app.get("/v1/patches/{patch_id}")
def get_patch(patch_id: str) -> Any:
    if patch_id not in store.patches:
        raise not_found("patch", patch_id)
    return store.patches[patch_id]


@app.get("/v1/governance/policies")
def list_policies() -> List[Any]:
    return [policy.model_dump(mode="json") for policy in store.get_control_plane("default").spec.governance]


@app.post("/v1/governance/policies")
def create_policy(payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        policy = GovernancePolicy.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors())
    control_plane = default_control_plane()
    control_plane.spec.governance = [item for item in control_plane.spec.governance if item.id != policy.id]
    control_plane.spec.governance.append(policy)
    persist_active_control_plane()
    return policy.model_dump(mode="json")


@app.get("/v1/governance/policies/{policy_id}")
def get_policy(policy_id: str) -> Dict[str, Any]:
    for policy in store.get_control_plane("default").spec.governance:
        if policy.id == policy_id:
            return policy.model_dump(mode="json")
    raise not_found("policy", policy_id)


@app.post("/v1/governance/policies/{policy_id}:test")
def test_policy(policy_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    get_policy(policy_id)
    text = json.dumps(payload)
    patch = GraphPatch(
        run_id="policy-test",
        scout_name="governance-policy-test",
        nodes=[
            GraphNode(
                type="fact",
                canonical_key="policy-test",
                display_name="Policy test payload",
                attributes={"payload": text},
            )
        ],
    )
    decision = GovernanceGate().evaluate(patch)
    return {"policy_id": policy_id, "decision": decision.model_dump(mode="json")}


@app.get("/v1/approvals")
def approvals() -> List[Any]:
    return list(store.approvals.values())


@app.post("/v1/approvals/{approval_id}:reply")
def approval_reply(approval_id: str, request: ReplyRequest) -> Dict[str, Any]:
    if approval_id not in store.approvals:
        raise not_found("approval", approval_id)
    runtime_response = "once" if request.response == "approve" else request.response
    try:
        # Best-effort bridge to the runtime's current permission reply endpoint.
        asyncio.run(runtime_client().request("POST", "/permission/%s/reply" % approval_id, json={"response": runtime_response}))
    except Exception as exc:
        raise HTTPException(status_code=502, detail={"runtime": "approval reply rejected", "error": "%s: %s" % (type(exc).__name__, exc)})
    store.approvals[approval_id] = request.model_dump(mode="json")
    return {"approval_id": approval_id, "reply": request}


@app.get("/v1/questions")
def questions() -> List[Any]:
    return list(store.questions.values())


@app.post("/v1/questions/{question_id}:reply")
def question_reply(question_id: str, request: ReplyRequest) -> Dict[str, Any]:
    if question_id not in store.questions:
        raise not_found("question", question_id)
    try:
        asyncio.run(runtime_client().request("POST", "/question/%s/reply" % question_id, json={"response": request.response}))
    except Exception as exc:
        raise HTTPException(status_code=502, detail={"runtime": "question reply rejected", "error": "%s: %s" % (type(exc).__name__, exc)})
    store.questions[question_id] = request.model_dump(mode="json")
    return {"question_id": question_id, "reply": request}


@app.post("/v1/questions/{question_id}:reject")
def question_reject(question_id: str) -> Dict[str, Any]:
    if question_id not in store.questions:
        raise not_found("question", question_id)
    try:
        asyncio.run(runtime_client().request("POST", "/question/%s/reject" % question_id))
    except Exception as exc:
        raise HTTPException(status_code=502, detail={"runtime": "question reject rejected", "error": "%s: %s" % (type(exc).__name__, exc)})
    store.questions[question_id] = {"response": "reject"}
    return {"question_id": question_id, "rejected": True}


@app.get("/v1/workspace/current")
async def workspace_current() -> Any:
    return await runtime_client().request("GET", "/project/current")


@app.get("/v1/workspace/path")
async def workspace_path() -> Any:
    return await runtime_client().request("GET", "/path")


@app.get("/v1/workspace/vcs")
async def workspace_vcs() -> Any:
    return await runtime_client().request("GET", "/vcs")


@app.get("/v1/workspace/vcs/status")
async def workspace_vcs_status() -> Any:
    return await runtime_client().request("GET", "/vcs/status")


@app.get("/v1/workspace/vcs/diff")
async def workspace_vcs_diff(mode: str = "git") -> Any:
    return await runtime_client().request("GET", "/vcs/diff", params={"mode": mode})


@app.get("/v1/workspace/vcs/diff/raw")
async def workspace_vcs_raw_diff() -> Any:
    return await runtime_client().request("GET", "/vcs/diff/raw")


@app.get("/v1/workspace/files")
async def workspace_files(path: str = ".") -> Any:
    return await runtime_client().request("GET", "/file", params={"path": path})


@app.get("/v1/workspace/files/content")
async def workspace_file_content(path: str) -> Any:
    workspace = (get_settings().workspace_root / "default").resolve()
    candidate = (workspace / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    if not (workspace in candidate.parents or candidate == workspace):
        raise HTTPException(status_code=403, detail="workspace file reads are confined to the runtime workspace")
    if not candidate.exists() or not candidate.is_file():
        raise not_found("workspace file", path)
    return await runtime_client().request("GET", "/file/content", params={"path": path})


@app.get("/v1/workspace/files/status")
async def workspace_file_status() -> Any:
    return await runtime_client().request("GET", "/file/status")


@app.get("/v1/search/text")
async def search_text(pattern: str) -> Any:
    return await runtime_client().request("GET", "/find", params={"pattern": pattern})


@app.get("/v1/search/files")
async def search_files(query: str, type: Optional[str] = None, limit: int = 50) -> Any:
    params: Dict[str, Any] = {"query": query, "limit": limit}
    if type:
        params["type"] = type
    return await runtime_client().request("GET", "/find/file", params=params)


@app.get("/v1/search/symbols")
async def search_symbols(query: str) -> Any:
    return await runtime_client().request("GET", "/find/symbol", params={"query": query})


@app.get("/v1/providers")
async def providers() -> Any:
    return await runtime_client().request("GET", "/provider")


@app.get("/v1/models")
async def models() -> Any:
    return await runtime_client().request("GET", "/config/providers")


@app.get("/v1/commands")
async def commands() -> Any:
    return await runtime_client().request("GET", "/command")


@app.get("/v1/tools")
async def tools(provider: str = "amazon-bedrock", model: str = Query(default="")) -> Any:
    model = model or get_settings().bedrock_model_id
    return await runtime_client().request("GET", "/experimental/tool", params={"provider": provider, "model": model})


@app.get("/v1/tools/ids")
async def tool_ids() -> Any:
    return await runtime_client().request("GET", "/experimental/tool/ids")


@app.get("/v1/mcp")
async def mcp() -> Any:
    return await runtime_client().request("GET", "/mcp")


@app.get("/v1/resources")
async def resources() -> Any:
    return await runtime_client().request("GET", "/experimental/resource")


@app.get("/v1/graphs/{tenant_id}:export")
def export_graph(tenant_id: str) -> Any:
    if tenant_id != get_settings().tenant_id:
        raise HTTPException(status_code=403, detail="tenant mismatch")
    return export_graph_to_s3()


@app.put("/v1/admin/credentials/{provider_id}")
async def set_credential(provider_id: str, payload: Dict[str, Any], request: Request) -> Any:
    require_internal_loopback(request)
    if provider_id not in ALLOWED_CREDENTIAL_PROVIDERS:
        raise HTTPException(status_code=403, detail="provider is not allowed for credential updates")
    return await runtime_client().request("PUT", "/auth/%s" % provider_id, json=payload)


@app.delete("/v1/admin/credentials/{provider_id}")
async def delete_credential(provider_id: str, request: Request) -> Any:
    require_internal_loopback(request)
    if provider_id not in ALLOWED_CREDENTIAL_PROVIDERS:
        raise HTTPException(status_code=403, detail="provider is not allowed for credential updates")
    return await runtime_client().request("DELETE", "/auth/%s" % provider_id)


@app.patch("/v1/admin/runtime-config")
async def update_runtime_config(payload: Dict[str, Any], request: Request) -> Any:
    require_internal_loopback(request)
    return await runtime_client().request("PATCH", "/config", json=payload)


@app.post("/v1/admin/runtimes/{runtime_id}:dispose")
async def dispose_runtime(runtime_id: str, request: Request) -> Any:
    require_internal_loopback(request)
    return await runtime_client(runtime_id).request("POST", "/instance/dispose")


@app.post("/v1/admin/runtimes:dispose-all")
async def dispose_all_runtimes(request: Request) -> Any:
    require_internal_loopback(request)
    return await runtime_client().request("POST", "/global/dispose")
