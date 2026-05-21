from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator, Dict, Optional

import httpx


class RuntimeRequestError(Exception):
    def __init__(self, status_code: int, body: Any) -> None:
        super().__init__("runtime request failed with status %s" % status_code)
        self.status_code = status_code
        self.body = body


class RuntimeClient:
    def __init__(
        self,
        base_url: str,
        username: str = "opencode",
        password: Optional[str] = None,
        recorder: Any = None,
        runtime_id: str = "default",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth = (username, password) if password else None
        self.recorder = recorder
        self.runtime_id = runtime_id

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        started = time.perf_counter()
        request_payload = kwargs.get("json") if "json" in kwargs else {"params": kwargs.get("params")}
        async with httpx.AsyncClient(auth=self.auth, timeout=120) as client:
            response = await client.request(method, self.base_url + path, **kwargs)
            duration_ms = (time.perf_counter() - started) * 1000
            if response.status_code >= 400:
                try:
                    body = response.json()
                except Exception:
                    body = {"detail": response.text}
                self._record_http(method, path, response.status_code, request_payload, None, body, duration_ms)
                raise RuntimeRequestError(response.status_code, body)
            if not response.content:
                self._record_http(method, path, response.status_code, request_payload, None, None, duration_ms)
                return None
            body = response.json()
            self._record_http(method, path, response.status_code, request_payload, body, None, duration_ms)
            return body

    def _record_http(
        self,
        method: str,
        path: str,
        status_code: int,
        request_payload: Any,
        response_payload: Any,
        error_payload: Any,
        duration_ms: float,
    ) -> None:
        if self.recorder is None:
            return
        try:
            self.recorder.record_runtime_http(
                method=method,
                path=path,
                status_code=status_code,
                request_payload=request_payload,
                response_payload=response_payload,
                error_payload=error_payload,
                duration_ms=duration_ms,
                identifiers={"runtime_id": self.runtime_id},
            )
        except Exception:
            pass

    async def health(self) -> Any:
        return await self.request("GET", "/global/health")

    async def list_sessions(self) -> Any:
        return await self.request("GET", "/session")

    async def create_session(self, title: str = "Hyde Deep Agent") -> Any:
        return await self.request("POST", "/session", json={"title": title})

    async def messages(self, session_id: str, limit: int = 100) -> Any:
        return await self.request("GET", "/session/%s/message" % session_id, params={"limit": limit})

    async def prompt_async(
        self,
        session_id: str,
        prompt: str,
        agent: Optional[str] = None,
        model: Optional[Dict[str, str]] = None,
    ) -> Any:
        body: Dict[str, Any] = {"parts": [{"type": "text", "text": prompt}]}
        if agent:
            body["agent"] = agent
        if model:
            body.update(model)
        return await self.request("POST", "/session/%s/prompt_async" % session_id, json=body)

    async def command(
        self,
        session_id: str,
        command: str,
        arguments: str = "",
        agent: Optional[str] = None,
        model: Optional[Dict[str, str]] = None,
    ) -> Any:
        body: Dict[str, Any] = {"command": command, "arguments": arguments}
        if agent:
            body["agent"] = agent
        if model:
            body.update(model)
        return await self.request("POST", "/session/%s/command" % session_id, json=body)

    async def abort(self, session_id: str) -> Any:
        return await self.request("POST", "/session/%s/abort" % session_id)

    async def event_stream(self) -> AsyncIterator[Dict[str, Any]]:
        async with httpx.AsyncClient(auth=self.auth, timeout=None) as client:
            async with client.stream("GET", self.base_url + "/event") as response:
                if response.status_code >= 400:
                    raw = await response.aread()
                    raise RuntimeRequestError(response.status_code, {"detail": raw.decode("utf-8", errors="replace")})
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[len("data:") :].strip()
                    if raw:
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            event = {"raw": raw}
                        if self.recorder is not None:
                            try:
                                self.recorder.record(
                                    category="runtime-events",
                                    source="opencode-runtime",
                                    event_type="runtime.sse.event",
                                    payload=event,
                                    method="GET",
                                    route="/event",
                                    source_endpoint="/event",
                                    identifiers={"runtime_id": self.runtime_id},
                                )
                            except Exception:
                                pass
                        yield event
