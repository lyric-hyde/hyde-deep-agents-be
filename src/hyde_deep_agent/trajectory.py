from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from uuid import uuid4

import httpx
from pydantic import BaseModel

from hyde_deep_agent.api_models import ControlPlaneResource
from hyde_deep_agent.config import Settings, get_settings
from hyde_deep_agent.s3_store import S3Store


HASH_FIELDS = {"payload_sha256", "previous_sha256", "canonical_json_sha256"}
SAFE_HEADER_NAMES = {
    "accept",
    "content-type",
    "content-length",
    "user-agent",
    "x-request-id",
    "x-correlation-id",
    "x-hyde-run-id",
}


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return str(value)


def canonical_json(value: Any) -> str:
    return json.dumps(value, default=json_default, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def header_allowlist(headers: Any) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for key, value in dict(headers or {}).items():
        lower = str(key).lower()
        if lower in SAFE_HEADER_NAMES:
            result[lower] = str(value)
    return result


def compact_for_filename(value: str) -> str:
    allowed = []
    for char in value:
        if char.isalnum() or char in {"-", "_", "."}:
            allowed.append(char)
        else:
            allowed.append("_")
    return "".join(allowed)[:180] or str(uuid4())


class TrajectoryRecorder:
    """S3-only recorder for Hyde run trajectories.

    Detailed API/runtime/tool logs intentionally live only in S3. RDS remains
    dedicated to the context graph and governance rows that belong to graph
    provenance.
    """

    _lock = threading.Lock()
    _sequences: Dict[Tuple[str, str], int] = {}
    _last_hashes: Dict[str, str] = {}

    def __init__(
        self,
        run_id: str,
        control_plane: Optional[ControlPlaneResource] = None,
        settings: Optional[Settings] = None,
        s3: Optional[S3Store] = None,
        trace_id: Optional[str] = None,
    ) -> None:
        self.run_id = run_id
        self.control_plane = control_plane
        self.settings = settings or get_settings()
        self.s3 = s3 or S3Store(self.settings)
        self.trace_id = trace_id or str(uuid4())

    @property
    def tenant_id(self) -> str:
        if self.control_plane:
            return self.control_plane.metadata.tenant_id
        return self.settings.tenant_id

    @property
    def workspace_id(self) -> str:
        if self.control_plane:
            return self.control_plane.metadata.workspace_id
        return "default"

    @property
    def control_plane_id(self) -> Optional[str]:
        return self.control_plane.metadata.id if self.control_plane else None

    @property
    def control_plane_version(self) -> Optional[int]:
        return self.control_plane.metadata.version if self.control_plane else None

    def _next_sequence(self, category: str) -> int:
        key = (self.run_id, category)
        with self._lock:
            sequence = self._sequences.get(key, 0) + 1
            self._sequences[key] = sequence
            return sequence

    def _path(self, category: str, sequence: int, ids: Dict[str, Any]) -> str:
        if category == "api-calls":
            return self.s3.run_key(self.run_id, "trajectory", "api-calls", "%06d.json" % sequence)
        if category == "runtime-events":
            return self.s3.run_key(self.run_id, "trajectory", "runtime-events", "%06d.json" % sequence)
        if category == "internal-tools":
            return self.s3.run_key(self.run_id, "trajectory", "internal-tools", "%06d.json" % sequence)
        if category == "governance":
            decision_id = compact_for_filename(str(ids.get("governance_decision_id") or ids.get("decision_id") or uuid4()))
            return self.s3.run_key(self.run_id, "trajectory", "governance", "%s.json" % decision_id)
        if category == "commits":
            return self.s3.run_key(self.run_id, "trajectory", "commits", "%06d.json" % sequence)
        if category == "tool-calls":
            call_id = compact_for_filename(str(ids.get("tool_call_id") or ids.get("call_id") or uuid4()))
            return self.s3.run_key(self.run_id, "trajectory", "tool-calls", "%s.json" % call_id)
        if category == "sessions":
            session_id = compact_for_filename(str(ids.get("session_id") or uuid4()))
            return self.s3.run_key(self.run_id, "trajectory", "sessions", "%s.json" % session_id)
        if category == "messages":
            session_id = compact_for_filename(str(ids.get("session_id") or "unknown-session"))
            message_id = compact_for_filename(str(ids.get("message_id") or uuid4()))
            return self.s3.run_key(self.run_id, "trajectory", "sessions", session_id, "messages", "%s.json" % message_id)
        if category == "parts":
            session_id = compact_for_filename(str(ids.get("session_id") or "unknown-session"))
            message_id = compact_for_filename(str(ids.get("message_id") or "unknown-message"))
            part_id = compact_for_filename(str(ids.get("part_id") or uuid4()))
            return self.s3.run_key(self.run_id, "trajectory", "sessions", session_id, "parts", message_id, "%s.json" % part_id)
        if category == "children":
            parent = compact_for_filename(str(ids.get("parent_session_id") or "unknown-parent"))
            child = compact_for_filename(str(ids.get("session_id") or ids.get("child_session_id") or uuid4()))
            return self.s3.run_key(self.run_id, "trajectory", "children", parent, "%s.json" % child)
        if category == "artifacts":
            artifact_id = compact_for_filename(str(ids.get("artifact_id") or ids.get("name") or uuid4()))
            return self.s3.run_key(self.run_id, "trajectory", "artifacts", "%s.json" % artifact_id)
        return self.s3.run_key(self.run_id, "trajectory", category, "%06d.json" % sequence)

    def record(
        self,
        *,
        category: str,
        source: str,
        event_type: str,
        payload: Any = None,
        request_payload: Any = None,
        response_payload: Any = None,
        error_payload: Any = None,
        redaction_state: str = "raw-runtime-trajectory",
        identifiers: Optional[Dict[str, Any]] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
        status_code: Optional[int] = None,
        duration_ms: Optional[float] = None,
        method: Optional[str] = None,
        route: Optional[str] = None,
        source_endpoint: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        retry: Optional[Dict[str, Any]] = None,
        attempt: int = 1,
    ) -> str:
        identifiers = dict(identifiers or {})
        sequence = self._next_sequence(category)
        span_id = str(uuid4())
        parent_span_id = identifiers.pop("parent_span_id", None)
        observed_at = utcnow_iso()
        envelope: Dict[str, Any] = {
            "run_id": self.run_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "control_plane_id": self.control_plane_id,
            "control_plane_version": self.control_plane_version,
            "trace_id": self.trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "sequence": sequence,
            "attempt": attempt,
            "observed_at": observed_at,
            "started_at": started_at,
            "completed_at": completed_at,
            "source": source,
            "event_type": event_type,
            "source_endpoint": source_endpoint,
            "method": method,
            "route": route,
            "status_code": status_code,
            "duration_ms": duration_ms,
            "headers": header_allowlist(headers),
            "request": request_payload,
            "response": response_payload,
            "payload": payload,
            "error": error_payload,
            "retry": retry or {},
            "redaction_state": redaction_state,
            "replay": {
                "category": category,
                "object_schema": "hyde.trajectory.envelope.v1",
                "canonicalization": "json-sort-keys-separators-v1",
            },
        }
        envelope.update({key: value for key, value in identifiers.items() if value is not None})
        hash_payload = {
            "payload": payload,
            "request": request_payload,
            "response": response_payload,
            "error": error_payload,
        }
        envelope["payload_sha256"] = sha256_json(hash_payload)
        with self._lock:
            envelope["previous_sha256"] = self._last_hashes.get(self.run_id)
            canonical_without_hashes = {key: value for key, value in envelope.items() if key not in HASH_FIELDS}
            envelope["canonical_json_sha256"] = sha256_json(canonical_without_hashes)
            self._last_hashes[self.run_id] = envelope["canonical_json_sha256"]
        key = self._path(category, sequence, envelope)
        uri = self.s3.put_json(key, envelope)
        self._write_manifest_marker(category, uri)
        return uri

    def _write_manifest_marker(self, category: str, uri: str) -> None:
        manifest = {
            "run_id": self.run_id,
            "updated_at": utcnow_iso(),
            "trace_id": self.trace_id,
            "latest_category": category,
            "latest_uri": uri,
            "s3_prefix": self.s3.uri(self.s3.run_key(self.run_id, "trajectory")),
        }
        try:
            self.s3.write_trajectory_manifest(self.run_id, manifest)
        except Exception:
            pass

    def record_api_call(
        self,
        *,
        method: str,
        route: str,
        status_code: int,
        request_payload: Any = None,
        response_payload: Any = None,
        error_payload: Any = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
        duration_ms: Optional[float] = None,
        headers: Optional[Dict[str, str]] = None,
        identifiers: Optional[Dict[str, Any]] = None,
        redaction_state: str = "raw-runtime-trajectory",
    ) -> str:
        return self.record(
            category="api-calls",
            source="hyde-api",
            event_type="api.call",
            method=method,
            route=route,
            source_endpoint=route,
            status_code=status_code,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=error_payload,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            headers=headers,
            identifiers=identifiers,
            redaction_state=redaction_state,
        )

    def record_internal_tool(
        self,
        *,
        phase: str,
        tool_name: str,
        input_payload: Any = None,
        output_payload: Any = None,
        error_payload: Any = None,
        status_code: int = 200,
        duration_ms: Optional[float] = None,
        identifiers: Optional[Dict[str, Any]] = None,
        redaction_state: str = "raw-runtime-trajectory",
    ) -> str:
        ids = dict(identifiers or {})
        ids.setdefault("tool_call_id", str(uuid4()))
        ids["tool_name"] = tool_name
        return self.record(
            category="internal-tools",
            source="hyde-internal-tool",
            event_type="internal_tool.%s.%s" % (tool_name, phase),
            source_endpoint="/v1/internal/tools/%s" % tool_name,
            status_code=status_code,
            request_payload=input_payload,
            response_payload=output_payload,
            error_payload=error_payload,
            duration_ms=duration_ms,
            identifiers=ids,
            redaction_state=redaction_state,
        )

    def record_runtime_http(
        self,
        *,
        method: str,
        path: str,
        status_code: int,
        request_payload: Any = None,
        response_payload: Any = None,
        error_payload: Any = None,
        duration_ms: Optional[float] = None,
        identifiers: Optional[Dict[str, Any]] = None,
    ) -> str:
        return self.record(
            category="runtime-events",
            source="opencode-runtime",
            event_type="runtime.http",
            method=method,
            route=path,
            source_endpoint=path,
            status_code=status_code,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=error_payload,
            duration_ms=duration_ms,
            identifiers=identifiers,
        )

    def snapshot_runtime_session(
        self,
        *,
        base_url: str,
        password: str,
        session_id: str,
        parent_session_id: Optional[str] = None,
        include_children: bool = True,
    ) -> Dict[str, Any]:
        auth = ("opencode", password)
        base = base_url.rstrip("/")
        snapshot: Dict[str, Any] = {"session_id": session_id, "captured_at": utcnow_iso(), "children": []}
        with httpx.Client(auth=auth, timeout=60) as client:
            session = self._runtime_get(client, base, "/session/%s" % session_id)
            snapshot["session"] = session
            self.record(
                category="sessions",
                source="opencode-runtime",
                event_type="session.snapshot",
                payload=session,
                identifiers={"session_id": session_id, "parent_session_id": parent_session_id},
            )
            messages = self._runtime_get(client, base, "/session/%s/message" % session_id, params={"limit": 1000})
            snapshot["messages"] = messages
            for message in as_list(messages):
                message_id = str(message.get("id") or message.get("messageID") or uuid4())
                self.record(
                    category="messages",
                    source="opencode-runtime",
                    event_type="message.snapshot",
                    payload=message,
                    identifiers={"session_id": session_id, "parent_session_id": parent_session_id, "message_id": message_id},
                )
                for idx, part in enumerate(as_list(message.get("parts") or message.get("part"))):
                    part_id = str(part.get("id") or part.get("partID") or idx)
                    self.record(
                        category="parts",
                        source="opencode-runtime",
                        event_type="message.part.snapshot",
                        payload=part,
                        identifiers={
                            "session_id": session_id,
                            "parent_session_id": parent_session_id,
                            "message_id": message_id,
                            "part_id": part_id,
                            "tool_call_id": part.get("toolCallID") or part.get("callID"),
                        },
                    )
                    for tool_call in extract_tool_calls(part):
                        self.record(
                            category="tool-calls",
                            source="opencode-runtime",
                            event_type="tool_call.snapshot",
                            payload=tool_call,
                            identifiers={
                                "session_id": session_id,
                                "parent_session_id": parent_session_id,
                                "message_id": message_id,
                                "part_id": part_id,
                                "tool_call_id": str(tool_call.get("id") or tool_call.get("toolCallID") or uuid4()),
                            },
                        )
            for endpoint, category, event_type in [
                ("/session/%s/todo" % session_id, "runtime-events", "session.todos.snapshot"),
                ("/session/%s/diff" % session_id, "runtime-events", "session.diff.snapshot"),
            ]:
                try:
                    payload = self._runtime_get(client, base, endpoint)
                    self.record(
                        category=category,
                        source="opencode-runtime",
                        event_type=event_type,
                        payload=payload,
                        identifiers={"session_id": session_id, "parent_session_id": parent_session_id},
                        source_endpoint=endpoint,
                        route=endpoint,
                        method="GET",
                    )
                except Exception as exc:
                    self.record(
                        category="runtime-events",
                        source="opencode-runtime",
                        event_type=event_type + ".failed",
                        error_payload={"error": "%s: %s" % (type(exc).__name__, exc)},
                        identifiers={"session_id": session_id, "parent_session_id": parent_session_id},
                        source_endpoint=endpoint,
                        route=endpoint,
                        method="GET",
                        status_code=502,
                    )
            if include_children:
                try:
                    children = self._runtime_get(client, base, "/session/%s/children" % session_id)
                    snapshot["children"] = children
                    for child in as_list(children):
                        child_id = child.get("id") or child.get("sessionID") or child.get("session_id")
                        if not child_id:
                            continue
                        self.record(
                            category="children",
                            source="opencode-runtime",
                            event_type="session.child.snapshot",
                            payload=child,
                            identifiers={"session_id": str(child_id), "parent_session_id": session_id},
                        )
                        try:
                            self.snapshot_runtime_session(
                                base_url=base,
                                password=password,
                                session_id=str(child_id),
                                parent_session_id=session_id,
                                include_children=False,
                            )
                        except Exception as exc:
                            self.record(
                                category="runtime-events",
                                source="opencode-runtime",
                                event_type="session.child.snapshot.failed",
                                error_payload={"child_session_id": child_id, "error": "%s: %s" % (type(exc).__name__, exc)},
                                identifiers={"session_id": str(child_id), "parent_session_id": session_id},
                            )
                except Exception as exc:
                    self.record(
                        category="runtime-events",
                        source="opencode-runtime",
                        event_type="session.children.snapshot.failed",
                        error_payload={"error": "%s: %s" % (type(exc).__name__, exc)},
                        identifiers={"session_id": session_id, "parent_session_id": parent_session_id},
                    )
        return snapshot

    def start_runtime_event_stream(
        self,
        *,
        base_url: str,
        password: str,
        runtime_id: str = "default",
    ) -> Tuple[threading.Event, threading.Thread]:
        stop_event = threading.Event()

        def worker() -> None:
            auth = ("opencode", password)
            endpoint = base_url.rstrip("/") + "/event"
            while not stop_event.is_set():
                try:
                    self.record(
                        category="runtime-events",
                        source="opencode-runtime",
                        event_type="runtime.sse.open",
                        payload={"runtime_id": runtime_id, "endpoint": "/event"},
                        method="GET",
                        route="/event",
                        source_endpoint="/event",
                        identifiers={"runtime_id": runtime_id},
                        redaction_state="metadata-only",
                    )
                    timeout = httpx.Timeout(connect=10, read=5, write=10, pool=10)
                    with httpx.Client(auth=auth, timeout=timeout) as client:
                        with client.stream("GET", endpoint) as response:
                            self.record_runtime_http(
                                method="GET",
                                path="/event",
                                status_code=response.status_code,
                                response_payload={"stream": "opened"},
                                identifiers={"runtime_id": runtime_id},
                            )
                            response.raise_for_status()
                            for line in response.iter_lines():
                                if stop_event.is_set():
                                    break
                                if not line.startswith("data:"):
                                    continue
                                raw = line[len("data:") :].strip()
                                if not raw:
                                    continue
                                try:
                                    payload = json.loads(raw)
                                except json.JSONDecodeError:
                                    payload = {"raw": raw}
                                self.record(
                                    category="runtime-events",
                                    source="opencode-runtime",
                                    event_type="runtime.sse.event",
                                    payload=payload,
                                    method="GET",
                                    route="/event",
                                    source_endpoint="/event",
                                    identifiers={"runtime_id": runtime_id},
                                )
                    self.record(
                        category="runtime-events",
                        source="opencode-runtime",
                        event_type="runtime.sse.close",
                        payload={"runtime_id": runtime_id, "endpoint": "/event"},
                        method="GET",
                        route="/event",
                        source_endpoint="/event",
                        identifiers={"runtime_id": runtime_id},
                        redaction_state="metadata-only",
                    )
                except Exception as exc:
                    if stop_event.is_set():
                        break
                    self.record(
                        category="runtime-events",
                        source="opencode-runtime",
                        event_type="runtime.sse.error",
                        error_payload={"error": "%s: %s" % (type(exc).__name__, exc)},
                        method="GET",
                        route="/event",
                        source_endpoint="/event",
                        identifiers={"runtime_id": runtime_id},
                    )
                    time.sleep(1)

        thread = threading.Thread(target=worker, name="hyde-trajectory-sse-%s" % self.run_id, daemon=True)
        thread.start()
        return stop_event, thread

    def _runtime_get(self, client: httpx.Client, base_url: str, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        started = time.perf_counter()
        try:
            response = client.get(base_url + path, params=params)
            duration_ms = (time.perf_counter() - started) * 1000
            payload = response.json() if response.content else None
            self.record_runtime_http(
                method="GET",
                path=path,
                status_code=response.status_code,
                response_payload=payload,
                duration_ms=duration_ms,
                identifiers={},
            )
            response.raise_for_status()
            return payload
        except Exception as exc:
            duration_ms = (time.perf_counter() - started) * 1000
            self.record_runtime_http(
                method="GET",
                path=path,
                status_code=getattr(getattr(exc, "response", None), "status_code", 502),
                error_payload={"error": "%s: %s" % (type(exc).__name__, exc)},
                duration_ms=duration_ms,
            )
            raise


def as_list(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("data", "items", "messages", "children"):
            if isinstance(value.get(key), list):
                return [item for item in value[key] if isinstance(item, dict)]
        return [value]
    return []


def extract_tool_calls(value: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(value, dict):
        lower_keys = {str(key).lower() for key in value}
        if "toolcallid" in lower_keys or value.get("type") in {"tool", "tool-call", "tool_call"}:
            yield value
        for nested in value.values():
            yield from extract_tool_calls(nested)
    elif isinstance(value, list):
        for item in value:
            yield from extract_tool_calls(item)
