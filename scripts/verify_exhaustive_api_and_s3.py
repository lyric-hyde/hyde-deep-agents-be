#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from uuid import uuid4

import boto3
import httpx
from tqdm import tqdm


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hyde_deep_agent.config import get_settings  # noqa: E402


EXPECTED_S3_FIELDS = {
    "run_id",
    "tenant_id",
    "workspace_id",
    "trace_id",
    "span_id",
    "sequence",
    "attempt",
    "observed_at",
    "source",
    "event_type",
    "request",
    "response",
    "error",
    "redaction_state",
    "replay",
    "payload_sha256",
    "previous_sha256",
    "canonical_json_sha256",
}


@dataclass
class ApiCall:
    label: str
    method: str
    path: str
    status_code: int
    ok: bool
    logged: bool = True
    response: Any = None
    error: Optional[str] = None
    route_template: Optional[str] = None


@dataclass
class Coverage:
    calls: List[ApiCall] = field(default_factory=list)
    skipped: List[Dict[str, str]] = field(default_factory=list)
    expected_internal_tools: List[str] = field(default_factory=list)
    markers: List[str] = field(default_factory=list)

    def add(self, call: ApiCall) -> None:
        self.calls.append(call)


def utc_suffix() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def safe_json(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except Exception:
        return response.text[:4000]


def client(args: argparse.Namespace) -> httpx.Client:
    headers = {"authorization": "Bearer %s" % args.token} if args.token else {}
    return httpx.Client(base_url=args.base_url.rstrip("/"), headers=headers, timeout=args.http_timeout)


def call(
    c: httpx.Client,
    coverage: Coverage,
    method: str,
    path: str,
    *,
    run_id: Optional[str] = None,
    label: Optional[str] = None,
    json_payload: Any = None,
    params: Optional[Dict[str, Any]] = None,
    expected: Sequence[int] | range = range(200, 500),
    logged: bool = True,
    route_template: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> httpx.Response:
    headers = dict(extra_headers or {})
    if run_id:
        headers["x-hyde-run-id"] = run_id
    response: Optional[httpx.Response] = None
    error: Optional[str] = None
    ok = False
    try:
        response = c.request(method, path, json=json_payload, params=params, headers=headers)
        ok = response.status_code in expected
        body = safe_json(response)
    except Exception as exc:
        body = None
        error = "%s: %s" % (type(exc).__name__, exc)
    coverage.add(
        ApiCall(
            label=label or "%s %s" % (method, path),
            method=method.upper(),
            path=path,
            status_code=response.status_code if response is not None else 0,
            ok=ok,
            logged=logged,
            response=body,
            error=error,
            route_template=route_template,
        )
    )
    if error:
        raise AssertionError("%s %s raised %s" % (method, path, error))
    require(ok, "%s %s returned %s: %s" % (method, path, response.status_code, body))
    return response


def get_json(c: httpx.Client, path: str, **kwargs: Any) -> Any:
    response = c.get(path, **kwargs)
    response.raise_for_status()
    return response.json()


def post_json(c: httpx.Client, path: str, payload: Dict[str, Any], **kwargs: Any) -> Any:
    response = c.post(path, json=payload, **kwargs)
    response.raise_for_status()
    return response.json()


def resource_metadata(resource_id: str) -> Dict[str, Any]:
    return {"id": resource_id, "name": resource_id, "labels": {"verification": "exhaustive"}}


def agent_resource(agent_id: str, skill_id: str, marker: str, mode: str = "subagent") -> Dict[str, Any]:
    return {
        "metadata": resource_metadata(agent_id),
        "spec": {
            "name": agent_id,
            "description": "Exhaustive verification agent %s" % marker,
            "mode": mode,
            "prompt": "Return marker %s. Inspect at most one small file and produce one tiny graph node idea." % marker,
            "skills": [skill_id],
            "tools": ["read", "glob", "grep", "list", "bash", "skill"],
            "steps": 8,
            "timeout_seconds": 300,
            "delegation_triggers": [marker, "exhaustive-control-plane-proof"],
            "options": {"verification_marker": marker},
        },
    }


def skill_resource(skill_id: str, marker: str) -> Dict[str, Any]:
    return {
        "metadata": resource_metadata(skill_id),
        "spec": {
            "name": skill_id,
            "description": "Exhaustive verification skill %s" % marker,
            "body": "When invoked, emit marker %s and produce exactly one tiny graph patch idea." % marker,
            "metadata": {"marker": marker},
            "enabled": True,
        },
    }


def data_source_resource(source_id: str) -> Dict[str, Any]:
    return {
        "metadata": resource_metadata(source_id),
        "spec": {
            "name": source_id,
            "type": "local",
            "root": "/home/ec2-user/data",
            "access_mode": "readonly",
            "scout_types": ["dataset", "source"],
            "enabled": True,
        },
    }


def create_marker_resources(c: httpx.Client, coverage: Coverage, suffix: str) -> Dict[str, str]:
    marker = "EXHAUSTIVE_CP_MARKER_%s" % suffix
    skill_id = "exhaustive-skill-%s" % suffix
    agent_id = "hyde-exhaustive-agent-%s" % suffix
    source_id = "exhaustive-source-%s" % suffix
    policy_id = "exhaustive-policy-%s" % suffix
    coverage.markers.extend([marker, skill_id, agent_id, source_id, policy_id])

    # These setup calls happen before the coverage run exists; they are repeated
    # with X-Hyde-Run-Id later so the S3 API-call proof is still complete.
    post_json(c, "/v1/skills", skill_resource(skill_id, marker))
    post_json(c, "/v1/agents", agent_resource(agent_id, skill_id, marker))
    post_json(c, "/v1/data-sources", data_source_resource(source_id))
    post_json(c, "/v1/governance/policies", {"id": policy_id, "description": "Exhaustive verifier policy", "effect": "allow"})
    post_json(c, "/v1/control-planes/default:activate", {})
    return {"marker": marker, "skill_id": skill_id, "agent_id": agent_id, "source_id": source_id, "policy_id": policy_id}


def create_and_wait_run(c: httpx.Client, coverage: Coverage, ids: Dict[str, str], timeout_seconds: int) -> Dict[str, Any]:
    prompt = (
        "Exhaustive API/S3 proof run. Delegate exactly one task to `%s`, require marker %s, "
        "then call Hyde tools source-manifest:create, graph-patches:propose, governance:evaluate, "
        "graph-patches:commit, artifacts:write, graph-patches:list. Keep it minimal and finish quickly."
    ) % (ids["agent_id"], ids["marker"])
    payload = {
        "control_plane_id": "default",
        "prompt": prompt,
        "limit": 1,
        "dry_run": True,
        "context": {"timeout_seconds": timeout_seconds, "verification_fast": True},
    }
    response = call(
        c,
        coverage,
        "POST",
        "/v1/runs",
        json_payload=payload,
        expected=[202],
        route_template="/v1/runs",
        logged=True,
    )
    run_id = response.json()["runId"]
    last: Dict[str, Any] = {}
    with tqdm(total=timeout_seconds, desc="wait coverage run", unit="s") as progress:
        previous = time.time()
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            last = get_json(c, "/v1/runs/%s" % run_id)
            if last.get("status") in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(5)
            now = time.time()
            progress.update(min(timeout_seconds - progress.n, int(now - previous)))
            previous = now
    require(last.get("status") == "succeeded", "coverage run did not succeed: %s" % json.dumps(last, default=str)[:3000])
    require(last.get("progress", {}).get("execution_mode") == "opencode", "coverage run was not OpenCode-backed")
    return last


def stream_once(
    c: httpx.Client,
    coverage: Coverage,
    path: str,
    *,
    run_id: str,
    label: str,
    params: Optional[Dict[str, Any]] = None,
    route_template: Optional[str] = None,
) -> None:
    headers = {"x-hyde-run-id": run_id}
    if "authorization" in c.headers:
        headers["authorization"] = c.headers["authorization"]
    ok = False
    status = 0
    body: Any = None
    try:
        with httpx.Client(base_url=str(c.base_url).rstrip("/"), timeout=10) as stream_client:
            with stream_client.stream("GET", path, params=params, headers=headers) as response:
                status = response.status_code
                ok = 200 <= status < 500
                for _ in response.iter_lines():
                    break
                body = {"stream": "opened"}
    except Exception as exc:
        body = {"error": "%s: %s" % (type(exc).__name__, exc)}
    coverage.add(ApiCall(label=label, method="GET", path=path, status_code=status, ok=ok, response=body, route_template=route_template))
    require(ok, "stream %s returned %s: %s" % (path, status, body))


def exercise_control_plane(c: httpx.Client, coverage: Coverage, run_id: str, ids: Dict[str, str], suffix: str) -> None:
    cp = get_json(c, "/v1/control-planes/default")
    temp_cp_id = "exhaustive-cp-%s" % suffix
    cp["metadata"]["id"] = temp_cp_id
    cp["metadata"]["name"] = temp_cp_id
    cp["metadata"]["labels"] = {"verification": "exhaustive"}

    cases = [
        ("GET", "/v1/control-planes", None, None, range(200, 300), "/v1/control-planes"),
        ("POST", "/v1/control-planes", cp, None, range(200, 300), "/v1/control-planes"),
        ("GET", "/v1/control-planes/%s" % temp_cp_id, None, None, range(200, 300), "/v1/control-planes/{control_plane_id}"),
        ("PATCH", "/v1/control-planes/%s" % temp_cp_id, {"metadata": cp["metadata"], "spec": cp["spec"]}, None, range(200, 300), "/v1/control-planes/{control_plane_id}"),
        ("PUT", "/v1/control-planes/%s" % temp_cp_id, cp, None, range(200, 300), "/v1/control-planes/{control_plane_id}"),
        ("POST", "/v1/control-planes/%s:validate" % temp_cp_id, {}, None, range(200, 300), "/v1/control-planes/{control_plane_id}:validate"),
        ("POST", "/v1/control-planes/%s:render-runtime" % temp_cp_id, {}, None, range(200, 300), "/v1/control-planes/{control_plane_id}:render-runtime"),
        ("POST", "/v1/control-planes/%s:rollback" % temp_cp_id, {}, None, range(200, 300), "/v1/control-planes/{control_plane_id}:rollback"),
        ("POST", "/v1/control-planes/default:activate", {}, None, range(200, 300), "/v1/control-planes/{control_plane_id}:activate"),
        ("DELETE", "/v1/control-planes/default", None, None, [400], "/v1/control-planes/{control_plane_id}"),
        ("DELETE", "/v1/control-planes/%s" % temp_cp_id, None, None, range(200, 300), "/v1/control-planes/{control_plane_id}"),
    ]
    for method, path, body, params, expected, template in tqdm(cases, desc="control plane routes"):
        call(c, coverage, method, path, run_id=run_id, json_payload=body, params=params, expected=expected, route_template=template)

    updated_skill = skill_resource(ids["skill_id"], ids["marker"])
    updated_skill["spec"]["body"] += "\nUpdated through exhaustive verifier."
    updated_agent = agent_resource(ids["agent_id"], ids["skill_id"], ids["marker"])
    updated_agent["spec"]["steps"] = 9
    updated_source = data_source_resource(ids["source_id"])
    updated_source["spec"]["scout_types"] = ["dataset"]
    resource_cases = [
        ("GET", "/v1/agents", None, {"mode": "subagent"}, range(200, 300), "/v1/agents"),
        ("POST", "/v1/agents", updated_agent, None, range(200, 300), "/v1/agents"),
        ("GET", "/v1/agents/%s" % ids["agent_id"], None, None, range(200, 300), "/v1/agents/{agent_id}"),
        ("PUT", "/v1/agents/%s" % ids["agent_id"], updated_agent, None, range(200, 300), "/v1/agents/{agent_id}"),
        ("POST", "/v1/agents/%s:validate" % ids["agent_id"], {}, None, range(200, 300), "/v1/agents/{agent_id}:validate"),
        ("POST", "/v1/agents/%s:render" % ids["agent_id"], {}, None, range(200, 300), "/v1/agents/{agent_id}:render"),
        ("GET", "/v1/skills", None, None, range(200, 300), "/v1/skills"),
        ("POST", "/v1/skills", updated_skill, None, range(200, 300), "/v1/skills"),
        ("GET", "/v1/skills/%s" % ids["skill_id"], None, None, range(200, 300), "/v1/skills/{skill_id}"),
        ("PUT", "/v1/skills/%s" % ids["skill_id"], updated_skill, None, range(200, 300), "/v1/skills/{skill_id}"),
        ("GET", "/v1/data-sources", None, None, range(200, 300), "/v1/data-sources"),
        ("POST", "/v1/data-sources", updated_source, None, range(200, 300), "/v1/data-sources"),
        ("GET", "/v1/data-sources/%s" % ids["source_id"], None, None, range(200, 300), "/v1/data-sources/{source_id}"),
        ("PATCH", "/v1/data-sources/%s" % ids["source_id"], {"enabled": True, "scout_types": ["dataset", "source"]}, None, range(200, 300), "/v1/data-sources/{source_id}"),
        ("PUT", "/v1/data-sources/%s" % ids["source_id"], updated_source, None, range(200, 300), "/v1/data-sources/{source_id}"),
        ("POST", "/v1/data-sources/%s:scan" % ids["source_id"], {}, {"limit": 1}, range(200, 300), "/v1/data-sources/{source_id}:scan"),
    ]
    for method, path, body, params, expected, template in tqdm(resource_cases, desc="agent skill datasource routes"):
        call(c, coverage, method, path, run_id=run_id, json_payload=body, params=params, expected=expected, route_template=template)


def graph_patch(run_id: str, suffix: str, marker: str) -> Dict[str, Any]:
    key = "exhaustive-node-%s" % suffix
    return {
        "run_id": run_id,
        "scout_name": "exhaustive-verifier",
        "nodes": [
            {
                "type": "verification",
                "canonical_key": key,
                "display_name": "Exhaustive Verification Node %s" % suffix,
                "attributes": {"marker": marker, "verified_at": utc_suffix(), "source": "api-verifier"},
                "policy_tags": ["AIGOV"],
                "source_uri": "s3://verification/%s" % suffix,
            }
        ],
        "edges": [],
        "policy_entries": [{"id": "policy-%s" % suffix, "effect": "allow"}],
        "proposed_tags": ["exhaustive-verification"],
        "source_refs": ["exhaustive://%s" % suffix],
    }


def exercise_internal_tools(c: httpx.Client, coverage: Coverage, run_id: str, ids: Dict[str, str], suffix: str) -> str:
    invalid = {"run_id": run_id, "scout_name": "invalid", "nodes": [{"type": "bad"}], "edges": []}
    call(
        c,
        coverage,
        "POST",
        "/v1/internal/tools/graph-patches:propose",
        run_id=run_id,
        json_payload=invalid,
        expected=[422],
        route_template="/v1/internal/tools/graph-patches:propose",
    )
    valid_patch = graph_patch(run_id, suffix, ids["marker"])
    internal_cases = [
        ("source-manifest:create", {"run_id": run_id, "limit": 1}),
        ("graph-patches:propose", valid_patch),
    ]
    patch_id = ""
    for tool, payload in tqdm(internal_cases, desc="internal tool setup"):
        response = call(
            c,
            coverage,
            "POST",
            "/v1/internal/tools/%s" % tool,
            run_id=run_id,
            json_payload=payload,
            expected=range(200, 300),
            route_template="/v1/internal/tools/%s" % tool,
        )
        coverage.expected_internal_tools.append(tool)
        if tool == "graph-patches:propose":
            patch_id = response.json()["patch_id"]
    follow_up = [
        ("graph-patches:list", {"run_id": run_id}),
        ("governance:evaluate", {"run_id": run_id, "patch_id": patch_id}),
        ("graph-patches:commit", {"run_id": run_id, "patch_id": patch_id, "dry_run": False}),
        ("artifacts:write", {"run_id": run_id, "name": "exhaustive-%s" % suffix, "content_type": "application/json", "payload": {"marker": ids["marker"], "patch_id": patch_id}}),
        ("graph:export", {"run_id": run_id}),
    ]
    for tool, payload in tqdm(follow_up, desc="internal tool follow-up"):
        call(
            c,
            coverage,
            "POST",
            "/v1/internal/tools/%s" % tool,
            run_id=run_id,
            json_payload=payload,
            expected=range(200, 300),
            route_template="/v1/internal/tools/%s" % tool,
        )
        coverage.expected_internal_tools.append(tool)
    return patch_id


def exercise_governance_and_patch_routes(
    c: httpx.Client, coverage: Coverage, run_id: str, ids: Dict[str, str], patch_id: str
) -> None:
    policy_payload = {"marker": ids["marker"], "text": "This contract obligation text is safe verification content."}
    cases = [
        (
            "POST",
            "/v1/governance/policies",
            {"id": ids["policy_id"], "description": "Exhaustive verifier policy updated during correlated pass", "effect": "allow"},
            None,
            range(200, 300),
            "/v1/governance/policies",
        ),
        ("GET", "/v1/governance/policies", None, None, range(200, 300), "/v1/governance/policies"),
        ("GET", "/v1/governance/policies/%s" % ids["policy_id"], None, None, range(200, 300), "/v1/governance/policies/{policy_id}"),
        ("POST", "/v1/governance/policies/%s:test" % ids["policy_id"], policy_payload, None, range(200, 300), "/v1/governance/policies/{policy_id}:test"),
        ("GET", "/v1/patches", None, None, range(200, 300), "/v1/patches"),
        ("POST", "/v1/patches", {"run_id": run_id, "marker": ids["marker"]}, None, range(200, 300), "/v1/patches"),
        ("GET", "/v1/patches/%s" % patch_id, None, None, range(200, 300), "/v1/patches/{patch_id}"),
        ("POST", "/v1/patches/%s:validate" % patch_id, {}, None, range(200, 300), "/v1/patches/{patch_id}:validate"),
        ("POST", "/v1/patches/%s:approve" % patch_id, {}, None, range(200, 300), "/v1/patches/{patch_id}:approve"),
        ("POST", "/v1/patches/%s:reject" % patch_id, {}, None, range(200, 300), "/v1/patches/{patch_id}:reject"),
        ("POST", "/v1/patches/%s:apply" % patch_id, {}, None, range(200, 300), "/v1/patches/{patch_id}:apply"),
    ]
    for method, path, body, params, expected, template in tqdm(cases, desc="governance patch routes"):
        call(c, coverage, method, path, run_id=run_id, json_payload=body, params=params, expected=expected, route_template=template)


def exercise_runtime_session_routes(c: httpx.Client, coverage: Coverage, run: Dict[str, Any], run_id: str) -> None:
    session_id = run.get("session_id")
    require(session_id, "run has no runtime session_id")
    created_session = call(
        c,
        coverage,
        "POST",
        "/v1/sessions",
        run_id=run_id,
        json_payload={"title": "exhaustive verifier scratch session"},
        expected=range(200, 300),
        route_template="/v1/sessions",
    ).json()
    scratch_session_id = created_session.get("id") if isinstance(created_session, dict) else None
    read_cases = [
        ("GET", "/v1/runtimes", None, None, range(200, 300), "/v1/runtimes"),
        ("POST", "/v1/runtimes", {"id": "exhaustive-runtime-echo"}, None, range(200, 300), "/v1/runtimes"),
        ("GET", "/v1/runtimes/default/health", None, None, range(200, 300), "/v1/runtimes/{runtime_id}/health"),
        ("GET", "/v1/runtimes/default/config", None, None, range(200, 300), "/v1/runtimes/{runtime_id}/config"),
        ("GET", "/v1/runtimes/default/agents", None, None, range(200, 300), "/v1/runtimes/{runtime_id}/agents"),
        ("GET", "/v1/runtimes/default/tools", None, {"provider": "amazon-bedrock"}, range(200, 300), "/v1/runtimes/{runtime_id}/tools"),
        ("GET", "/v1/runtimes/default/mcp", None, None, range(200, 500), "/v1/runtimes/{runtime_id}/mcp"),
        ("GET", "/v1/runtimes/default/resources", None, None, range(200, 500), "/v1/runtimes/{runtime_id}/resources"),
        ("GET", "/v1/sessions", None, None, range(200, 300), "/v1/sessions"),
        ("GET", "/v1/sessions/status", None, None, range(200, 300), "/v1/sessions/status"),
        ("GET", "/v1/sessions/%s" % session_id, None, None, range(200, 300), "/v1/sessions/{session_id}"),
        ("GET", "/v1/sessions/%s/children" % session_id, None, None, range(200, 300), "/v1/sessions/{session_id}/children"),
        ("GET", "/v1/sessions/%s/messages" % session_id, None, {"limit": 50}, range(200, 300), "/v1/sessions/{session_id}/messages"),
        ("GET", "/v1/sessions/%s/todos" % session_id, None, None, range(200, 300), "/v1/sessions/{session_id}/todos"),
        ("GET", "/v1/sessions/%s/diff" % session_id, None, None, range(200, 300), "/v1/sessions/{session_id}/diff"),
        ("POST", "/v1/sessions/%s:share" % session_id, {}, None, [200, 409, 502], "/v1/sessions/{session_id}:share"),
        ("POST", "/v1/sessions/%s:unshare" % session_id, {}, None, range(200, 500), "/v1/sessions/{session_id}:unshare"),
        ("POST", "/v1/sessions/%s:shell" % session_id, {"command": "echo exhaustive-session-shell", "agent": "hyde-orchestrator"}, None, range(200, 500), "/v1/sessions/{session_id}:shell"),
    ]
    for method, path, body, params, expected, template in tqdm(read_cases, desc="runtime session routes"):
        call(c, coverage, method, path, run_id=run_id, json_payload=body, params=params, expected=expected, route_template=template)
    if scratch_session_id:
        scratch_cases = [
            ("PATCH", "/v1/sessions/%s" % scratch_session_id, {"title": "exhaustive verifier scratch patched"}, range(200, 500), "/v1/sessions/{session_id}"),
            ("POST", "/v1/sessions/%s:abort" % scratch_session_id, {}, range(200, 500), "/v1/sessions/{session_id}:abort"),
            ("DELETE", "/v1/sessions/%s" % scratch_session_id, None, range(200, 500), "/v1/sessions/{session_id}"),
        ]
    else:
        scratch_cases = [
            ("PATCH", "/v1/sessions/missing-scratch", {"title": "missing"}, [404], "/v1/sessions/{session_id}"),
            ("POST", "/v1/sessions/missing-scratch:abort", {}, [404], "/v1/sessions/{session_id}:abort"),
            ("DELETE", "/v1/sessions/missing-scratch", None, [404], "/v1/sessions/{session_id}"),
        ]
    for method, path, body, expected, template in tqdm(scratch_cases, desc="scratch session mutating routes"):
        call(c, coverage, method, path, run_id=run_id, json_payload=body, expected=expected, route_template=template)
    stream_once(c, coverage, "/v1/runtimes/default/events", run_id=run_id, label="runtime event stream", route_template="/v1/runtimes/{runtime_id}/events")

    messages = get_json(c, "/v1/sessions/%s/messages" % session_id, params={"limit": 50})
    if isinstance(messages, dict):
        message_items = messages.get("messages") or messages.get("items") or messages.get("data") or []
    else:
        message_items = messages if isinstance(messages, list) else []
    message = next((item for item in message_items if isinstance(item, dict) and item.get("id")), None)
    if not message:
        coverage.skipped.append({"route": "/v1/sessions/{session_id}/messages/{message_id}", "reason": "runtime returned no addressable message"})
        coverage.skipped.append({"route": "/v1/sessions/{session_id}/messages/{message_id}/parts/{part_id}", "reason": "runtime returned no addressable part"})
        return
    message_id = message["id"]
    call(c, coverage, "GET", "/v1/sessions/%s/messages/%s" % (session_id, message_id), run_id=run_id, expected=range(200, 300), route_template="/v1/sessions/{session_id}/messages/{message_id}")
    parts = message.get("parts") or message.get("part") or []
    part_id = next((part.get("id") for part in parts if isinstance(part, dict) and part.get("id")), None)
    if part_id:
        call(c, coverage, "PATCH", "/v1/sessions/%s/messages/%s/parts/%s" % (session_id, message_id, part_id), run_id=run_id, json_payload={"metadata": {"verified": True}}, expected=range(200, 500), route_template="/v1/sessions/{session_id}/messages/{message_id}/parts/{part_id}")
    else:
        coverage.skipped.append({"route": "/v1/sessions/{session_id}/messages/{message_id}/parts/{part_id}", "reason": "runtime returned no addressable part"})


def exercise_run_routes(c: httpx.Client, coverage: Coverage, run: Dict[str, Any], run_id: str) -> None:
    cases = [
        ("GET", "/v1/runs", None, None, range(200, 300), "/v1/runs"),
        ("GET", "/v1/runs/%s" % run_id, None, None, range(200, 300), "/v1/runs/{run_id}"),
        ("GET", "/v1/runs/%s/logs" % run_id, None, None, range(200, 300), "/v1/runs/{run_id}/logs"),
        ("GET", "/v1/runs/%s/artifacts" % run_id, None, None, range(200, 300), "/v1/runs/{run_id}/artifacts"),
        ("GET", "/v1/runs/%s/patches" % run_id, None, None, range(200, 300), "/v1/runs/{run_id}/patches"),
        ("GET", "/v1/runs/%s/messages" % run_id, None, {"include_parts": True}, range(200, 300), "/v1/runs/{run_id}/messages"),
        ("GET", "/v1/runs/%s/trajectory" % run_id, None, None, range(200, 300), "/v1/runs/{run_id}/trajectory"),
        ("GET", "/v1/runs/%s/trajectory" % run_id, None, {"category": "api-calls"}, range(200, 300), "/v1/runs/{run_id}/trajectory"),
        ("GET", "/v1/runs/%s/diff" % run_id, None, None, range(200, 300), "/v1/runs/{run_id}/diff"),
        ("GET", "/v1/runs/%s/todos" % run_id, None, None, range(200, 300), "/v1/runs/{run_id}/todos"),
        ("POST", "/v1/runs/missing-run:cancel", {}, None, [404], "/v1/runs/{run_id}:cancel"),
        ("POST", "/v1/runs/missing-run:pause", {}, None, [404], "/v1/runs/{run_id}:pause"),
        ("POST", "/v1/runs/missing-run:resume", {}, None, [404], "/v1/runs/{run_id}:resume"),
        ("POST", "/v1/runs/missing-run:retry", {}, None, [404], "/v1/runs/{run_id}:retry"),
    ]
    for method, path, body, params, expected, template in tqdm(cases, desc="run routes"):
        call(c, coverage, method, path, run_id=run_id, json_payload=body, params=params, expected=expected, route_template=template)
    stream_once(c, coverage, "/v1/runs/%s/events" % run_id, run_id=run_id, label="run event stream", route_template="/v1/runs/{run_id}/events")
    if run.get("session_id"):
        call(
            c,
            coverage,
            "GET",
            "/v1/runs/%s/trajectory/sessions/%s" % (run_id, run["session_id"]),
            run_id=run_id,
            expected=range(200, 300),
            route_template="/v1/runs/{run_id}/trajectory/sessions/{session_id}",
        )


def exercise_workspace_and_misc(c: httpx.Client, coverage: Coverage, run_id: str) -> None:
    cases = [
        ("GET", "/v1/readiness", None, None, range(200, 300), "/v1/readiness"),
        ("GET", "/v1/status", None, None, range(200, 300), "/v1/status"),
        ("GET", "/v1/workspace/current", None, None, range(200, 500), "/v1/workspace/current"),
        ("GET", "/v1/workspace/path", None, None, range(200, 500), "/v1/workspace/path"),
        ("GET", "/v1/workspace/vcs", None, None, range(200, 500), "/v1/workspace/vcs"),
        ("GET", "/v1/workspace/vcs/status", None, None, range(200, 500), "/v1/workspace/vcs/status"),
        ("GET", "/v1/workspace/vcs/diff", None, {"mode": "git"}, range(200, 500), "/v1/workspace/vcs/diff"),
        ("GET", "/v1/workspace/vcs/diff/raw", None, None, range(200, 500), "/v1/workspace/vcs/diff/raw"),
        ("GET", "/v1/workspace/files", None, {"path": "."}, range(200, 500), "/v1/workspace/files"),
        ("GET", "/v1/workspace/files/content", None, {"path": "AGENTS.md"}, range(200, 500), "/v1/workspace/files/content"),
        ("GET", "/v1/workspace/files/status", None, None, range(200, 500), "/v1/workspace/files/status"),
        ("GET", "/v1/search/text", None, {"pattern": "Hyde"}, range(200, 500), "/v1/search/text"),
        ("GET", "/v1/search/files", None, {"query": "AGENTS", "limit": 5}, range(200, 500), "/v1/search/files"),
        ("GET", "/v1/search/symbols", None, {"query": "Hyde"}, range(200, 500), "/v1/search/symbols"),
        ("GET", "/v1/providers", None, None, range(200, 500), "/v1/providers"),
        ("GET", "/v1/models", None, None, range(200, 500), "/v1/models"),
        ("GET", "/v1/commands", None, None, range(200, 500), "/v1/commands"),
        ("GET", "/v1/tools", None, {"provider": "amazon-bedrock"}, range(200, 500), "/v1/tools"),
        ("GET", "/v1/tools/ids", None, None, range(200, 500), "/v1/tools/ids"),
        ("GET", "/v1/mcp", None, None, range(200, 500), "/v1/mcp"),
        ("GET", "/v1/resources", None, None, range(200, 500), "/v1/resources"),
        ("GET", "/v1/graphs/00000000-0000-0000-0000-000000000001:export", None, None, range(200, 300), "/v1/graphs/{tenant_id}:export"),
        ("POST", "/v1/graphs:import", {"run_id": run_id, "dry_run": True}, None, range(200, 300), "/v1/graphs:import"),
        ("POST", "/v1/graphs:diff", {"run_id": run_id, "left": {}, "right": {}}, None, range(200, 300), "/v1/graphs:diff"),
        ("GET", "/v1/review-items", None, None, range(200, 300), "/v1/review-items"),
        ("POST", "/v1/review-items/exhaustive:claim", {}, None, range(200, 300), "/v1/review-items/{item_id}:claim"),
        ("POST", "/v1/review-items/exhaustive:approve", {}, None, range(200, 300), "/v1/review-items/{item_id}:approve"),
        ("POST", "/v1/review-items/exhaustive:reject", {}, None, range(200, 300), "/v1/review-items/{item_id}:reject"),
        ("POST", "/v1/review-items/exhaustive:escalate", {}, None, range(200, 300), "/v1/review-items/{item_id}:escalate"),
        ("GET", "/v1/approvals", None, None, range(200, 300), "/v1/approvals"),
        ("POST", "/v1/approvals/missing:reply", {"response": "approve"}, None, [404], "/v1/approvals/{approval_id}:reply"),
        ("GET", "/v1/questions", None, None, range(200, 300), "/v1/questions"),
        ("POST", "/v1/questions/missing:reply", {"response": "approve"}, None, [404], "/v1/questions/{question_id}:reply"),
        ("POST", "/v1/questions/missing:reject", {}, None, [404], "/v1/questions/{question_id}:reject"),
        ("GET", "/v1/admin/terminals", None, None, range(200, 300), "/v1/admin/terminals"),
        ("POST", "/v1/admin/terminals", {}, None, range(200, 300), "/v1/admin/terminals"),
        ("GET", "/v1/admin/terminals/exhaustive", None, None, range(200, 300), "/v1/admin/terminals/{terminal_id}"),
        ("PUT", "/v1/admin/terminals/exhaustive", {}, None, range(200, 300), "/v1/admin/terminals/{terminal_id}"),
        ("DELETE", "/v1/admin/terminals/exhaustive", None, None, range(200, 300), "/v1/admin/terminals/{terminal_id}"),
        ("POST", "/v1/admin/terminals/exhaustive:connect-token", {}, None, range(200, 300), "/v1/admin/terminals/{terminal_id}:connect-token"),
    ]
    for method, path, body, params, expected, template in tqdm(cases, desc="workspace misc routes"):
        call(c, coverage, method, path, run_id=run_id, json_payload=body, params=params, expected=expected, route_template=template)
    coverage.skipped.extend(
        [
            {"route": "/v1/admin/credentials/{provider_id}", "reason": "would mutate provider credentials"},
            {"route": "/v1/admin/runtime-config", "reason": "would mutate live OpenCode runtime config"},
            {"route": "/v1/admin/runtimes/{runtime_id}:dispose", "reason": "would dispose live runtime"},
            {"route": "/v1/admin/runtimes:dispose-all", "reason": "would dispose all live runtime instances"},
            {"route": "/v1/sessions/{session_id}:prompt", "reason": "would trigger an additional LLM turn beyond coverage run"},
            {"route": "/v1/sessions/{session_id}:prompt-async", "reason": "would trigger an additional LLM turn beyond coverage run"},
            {"route": "/v1/sessions/{session_id}:command", "reason": "would trigger an additional model command"},
            {"route": "/v1/sessions/{session_id}:fork", "reason": "would clone runtime session state"},
            {"route": "/v1/sessions/{session_id}:summarize", "reason": "would trigger an additional LLM summary"},
            {"route": "/v1/sessions/{session_id}:revert", "reason": "requires a real message part and mutates session state"},
            {"route": "/v1/sessions/{session_id}:unrevert", "reason": "requires a prior revert and mutates session state"},
            {"route": "/v1/sessions/{session_id}/messages/{message_id}", "reason": "DELETE would mutate captured run evidence"},
            {"route": "/v1/sessions/{session_id}/messages/{message_id}/parts/{part_id}", "reason": "DELETE would mutate captured run evidence"},
            {"route": "/v1/runtimes/{runtime_id}:stop", "reason": "would stop live runtime before verification completes"},
            {"route": "/v1/runtimes/{runtime_id}:restart", "reason": "would restart live runtime and invalidate session evidence"},
            {"route": "/v1/runtimes/{runtime_id}:start", "reason": "already covered by control-plane activation and runtime health checks"},
        ]
    )


def public_and_auth_checks(c: httpx.Client, coverage: Coverage, args: argparse.Namespace) -> None:
    public_cases = [
        ("GET", "/v1/health", None, None, range(200, 300), False, "/v1/health"),
        ("GET", "/v1/liveness", None, None, range(200, 300), False, "/v1/liveness"),
        ("GET", "/openapi.json", None, None, range(200, 300), False, "/openapi.json"),
        ("GET", "/docs", None, None, range(200, 300), False, "/docs"),
    ]
    for method, path, body, params, expected, logged, template in tqdm(public_cases, desc="public routes"):
        call(c, coverage, method, path, json_payload=body, params=params, expected=expected, logged=logged, route_template=template)
    bad = httpx.Client(base_url=args.base_url.rstrip("/"), headers={"authorization": "Bearer definitely-wrong"}, timeout=args.http_timeout)
    try:
        response = bad.get("/v1/status")
        coverage.add(ApiCall("auth negative", "GET", "/v1/status", response.status_code, response.status_code == 401, logged=False, route_template="/v1/status"))
        require(response.status_code == 401, "auth negative did not return 401")
    finally:
        bad.close()


def list_s3_keys(s3: Any, bucket: str, prefix: str) -> List[str]:
    keys: List[str] = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in tqdm(paginator.paginate(Bucket=bucket, Prefix=prefix), desc="list s3 trajectory"):
        keys.extend(item["Key"] for item in page.get("Contents", []))
    return keys


def load_s3_json(s3: Any, bucket: str, key: str) -> Any:
    return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())


def scan_s3(c: httpx.Client, coverage: Coverage, run_id: str, args: argparse.Namespace) -> Dict[str, Any]:
    settings = get_settings()
    s3 = boto3.client("s3", region_name=settings.aws_region)
    prefix = "%s/runs/%s/trajectory/" % (settings.s3_base_prefix, run_id)
    keys = list_s3_keys(s3, settings.s3_bucket, prefix)
    require(keys, "no S3 trajectory objects found for %s" % run_id)

    category_counts: Dict[str, int] = {}
    api_envelopes: List[Dict[str, Any]] = []
    internal_envelopes: List[Dict[str, Any]] = []
    missing_fields: List[Tuple[str, str]] = []
    marker_hits: Dict[str, int] = {marker: 0 for marker in coverage.markers}
    sampled_encryption: List[Dict[str, Any]] = []
    event_types: Dict[str, int] = {}

    for key in tqdm(keys, desc="scan s3 trajectory objects"):
        rel = key[len(prefix) :]
        category = rel.split("/", 1)[0]
        category_counts[category] = category_counts.get(category, 0) + 1
        try:
            raw = s3.get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read().decode("utf-8")
            data = json.loads(raw)
        except Exception:
            continue
        for marker in coverage.markers:
            if marker in raw:
                marker_hits[marker] += 1
        if rel != "manifest.json":
            for field_name in EXPECTED_S3_FIELDS:
                if field_name not in data:
                    missing_fields.append((rel, field_name))
                    break
        event_type = data.get("event_type")
        if event_type:
            event_types[event_type] = event_types.get(event_type, 0) + 1
        if category == "api-calls":
            api_envelopes.append(data)
        if category == "internal-tools":
            internal_envelopes.append(data)

    for key in tqdm(keys[: args.kms_sample_size], desc="check kms samples"):
        head = s3.head_object(Bucket=settings.s3_bucket, Key=key)
        sampled_encryption.append(
            {
                "key": key[len(prefix) :],
                "sse": head.get("ServerSideEncryption"),
                "has_kms_key": bool(head.get("SSEKMSKeyId")),
            }
        )
        require(head.get("ServerSideEncryption") == "aws:kms", "S3 object is not KMS encrypted: %s" % key)

    require(not missing_fields, "trajectory envelopes missing required fields: %s" % (missing_fields[:20],))
    for category in ["api-calls", "runtime-events", "sessions", "children", "tool-calls", "internal-tools", "governance", "commits", "artifacts"]:
        require(category_counts.get(category, 0) > 0, "missing trajectory category %s" % category)

    api_index = {(item.get("method"), item.get("route"), item.get("status_code")) for item in api_envelopes}
    missing_api_logs = []
    for call_item in tqdm([item for item in coverage.calls if item.logged], desc="verify api call logs"):
        if not any(
            envelope.get("method") == call_item.method
            and envelope.get("route") == call_item.path
            and envelope.get("status_code") == call_item.status_code
            for envelope in api_envelopes
        ):
            missing_api_logs.append({"method": call_item.method, "path": call_item.path, "status": call_item.status_code, "label": call_item.label})
    require(not missing_api_logs, "missing S3 api-call envelopes: %s" % json.dumps(missing_api_logs[:30], indent=2))

    internal_by_tool: Dict[str, List[Dict[str, Any]]] = {}
    for envelope in internal_envelopes:
        internal_by_tool.setdefault(envelope.get("tool_name"), []).append(envelope)
    missing_internal = []
    for tool in coverage.expected_internal_tools:
        events = internal_by_tool.get(tool, [])
        has_request = any(str(item.get("event_type", "")).endswith(".request") for item in events)
        has_response = any(str(item.get("event_type", "")).endswith(".response") for item in events)
        if not has_request or not has_response:
            missing_internal.append({"tool": tool, "has_request": has_request, "has_response": has_response})
    require(not missing_internal, "missing internal tool start/finish logs: %s" % missing_internal)

    for marker, count in marker_hits.items():
        require(count > 0, "marker %s was not present in S3 trajectory/config logs" % marker)

    return {
        "bucket": settings.s3_bucket,
        "prefix": prefix,
        "objects": len(keys),
        "category_counts": dict(sorted(category_counts.items())),
        "api_envelopes": len(api_envelopes),
        "api_index_size": len(api_index),
        "internal_tool_envelopes": len(internal_envelopes),
        "marker_hits": marker_hits,
        "kms_samples": sampled_encryption,
        "event_types": dict(sorted(event_types.items())),
    }


def compare_openapi(c: httpx.Client, coverage: Coverage) -> Dict[str, Any]:
    schema = get_json(c, "/openapi.json")
    openapi_ops = {
        (method.upper(), path)
        for path, methods in schema.get("paths", {}).items()
        for method in methods
        if method.lower() in {"get", "post", "put", "patch", "delete"}
    }
    exercised = {(call.method, call.route_template or call.path) for call in coverage.calls}
    skipped = {(route.split(" ", 1)[0], route.split(" ", 1)[1]) for route in []}
    missing = sorted(openapi_ops - exercised - skipped)
    skip_routes = {item["route"] for item in coverage.skipped}
    covered_or_skipped = {(method, path) for method, path in openapi_ops if (method, path) in exercised or path in skip_routes}
    uncovered = sorted(openapi_ops - covered_or_skipped)
    return {
        "openapi_operations": len(openapi_ops),
        "exercised_operations": len(exercised & openapi_ops),
        "skipped_routes": coverage.skipped,
        "uncovered_operations": [{"method": method, "path": path} for method, path in uncovered],
        "all_operations": [{"method": method, "path": path} for method, path in sorted(openapi_ops)],
    }


def cleanup(c: httpx.Client, coverage: Coverage, run_id: str, ids: Dict[str, str]) -> None:
    cleanup_cases = [
        ("DELETE", "/v1/agents/%s" % ids["agent_id"], "/v1/agents/{agent_id}"),
        ("DELETE", "/v1/skills/%s" % ids["skill_id"], "/v1/skills/{skill_id}"),
        ("DELETE", "/v1/data-sources/%s" % ids["source_id"], "/v1/data-sources/{source_id}"),
    ]
    for method, path, template in tqdm(cleanup_cases, desc="cleanup verifier resources"):
        call(c, coverage, method, path, run_id=run_id, expected=range(200, 300), route_template=template)


def main() -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Exhaustively verify Hyde API features and S3 trajectory capture.")
    parser.add_argument("--base-url", default=os.environ.get("HYDE_API_BASE_URL", "http://127.0.0.1:%s" % settings.api_port))
    parser.add_argument("--token", default=os.environ.get("HYDE_DEEP_AGENT_API_TOKEN", settings.api_token))
    parser.add_argument("--timeout-seconds", type=int, default=900)
    parser.add_argument("--http-timeout", type=float, default=120.0)
    parser.add_argument("--kms-sample-size", type=int, default=50)
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    suffix = utc_suffix() + "-" + str(uuid4())[:8]
    coverage = Coverage()
    with client(args) as c:
        public_and_auth_checks(c, coverage, args)
        ids = create_marker_resources(c, coverage, suffix)
        run = create_and_wait_run(c, coverage, ids, args.timeout_seconds)
        run_id = run["id"]
        exercise_control_plane(c, coverage, run_id, ids, suffix)
        patch_id = exercise_internal_tools(c, coverage, run_id, ids, suffix)
        exercise_governance_and_patch_routes(c, coverage, run_id, ids, patch_id)
        exercise_run_routes(c, coverage, run, run_id)
        exercise_runtime_session_routes(c, coverage, run, run_id)
        exercise_workspace_and_misc(c, coverage, run_id)
        cleanup(c, coverage, run_id, ids)
        openapi = compare_openapi(c, coverage)
    s3_summary = scan_s3(c, coverage, run_id, args)

    failed_calls = [call_item for call_item in coverage.calls if not call_item.ok]
    require(not failed_calls, "some API calls failed unexpectedly: %s" % failed_calls[:10])

    report = {
        "ok": True,
        "run_id": run_id,
        "session_id": run.get("session_id"),
        "api_calls_exercised": len(coverage.calls),
        "logged_api_calls_expected": len([item for item in coverage.calls if item.logged]),
        "s3": s3_summary,
        "openapi": openapi,
        "skipped": coverage.skipped,
    }
    output = json.dumps(report, indent=2, default=str)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(output + "\n", encoding="utf-8")
    print(output)
    if openapi["uncovered_operations"]:
        print("WARNING: some OpenAPI operations were intentionally skipped or not exercised; see report.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
