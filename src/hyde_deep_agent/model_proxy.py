from __future__ import annotations

import copy
import json
import re
from typing import Any, Dict, Iterable, Optional, Tuple

from pydantic import BaseModel

from hyde_deep_agent.config import Settings, get_settings


RUN_ID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
OPENAI_CHAT_COMPLETION_PARAMS = {
    "messages",
    "tools",
    "tool_choice",
    "max_tokens",
    "max_completion_tokens",
    "temperature",
    "top_p",
    "stop",
    "stream",
    "stream_options",
    "response_format",
    "parallel_tool_calls",
    "metadata",
    "user",
    "n",
}


def extract_run_id(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        for key in ("run_id", "runId"):
            if value.get(key):
                return str(value[key])
        for item in value.values():
            found = extract_run_id(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = extract_run_id(item)
            if found:
                return found
    elif isinstance(value, str):
        if "run" in value.lower() or "hyde" in value.lower():
            match = RUN_ID_RE.search(value)
            if match:
                return match.group(0)
    return None


def plain_json(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): plain_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain_json(item) for item in value]
    return json.loads(json.dumps(value, default=str))


def litellm_completion(**kwargs: Any) -> Any:
    import litellm

    # OpenCode may send provider-specific extras. LiteLLM should translate what
    # Bedrock supports and drop harmless OpenAI extras instead of failing.
    litellm.drop_params = True
    return litellm.completion(**kwargs)


class BedrockOpenAIProxy:
    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()

    def models(self) -> Dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {
                    "id": self.settings.bedrock_model_id,
                    "object": "model",
                    "owned_by": "hyde-bedrock-proxy",
                }
            ],
        }

    def litellm_kwargs(self, payload: Dict[str, Any], *, stream: Optional[bool] = None) -> Tuple[Dict[str, Any], str]:
        model = str(payload.get("model") or self.settings.bedrock_model_id)
        kwargs = {key: copy.deepcopy(payload[key]) for key in OPENAI_CHAT_COMPLETION_PARAMS if key in payload}
        kwargs["model"] = model if model.startswith("bedrock/") else "bedrock/%s" % model
        kwargs["aws_region_name"] = self.settings.aws_region
        kwargs.setdefault("max_tokens", self.settings.bedrock_max_tokens)
        kwargs.setdefault("temperature", self.settings.bedrock_temperature)
        if stream is not None:
            kwargs["stream"] = stream
        return kwargs, model.removeprefix("bedrock/")

    def chat_completion(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        kwargs, model = self.litellm_kwargs(payload, stream=False)
        response = plain_json(litellm_completion(**kwargs))
        if isinstance(response, dict):
            response["model"] = model
        return response, self.logged_request(kwargs, model), {"litellm_response": response}

    def chat_completion_stream(self, payload: Dict[str, Any]) -> Tuple[Iterable[Any], Dict[str, Any]]:
        kwargs, model = self.litellm_kwargs(payload, stream=True)
        return litellm_completion(**kwargs), self.logged_request(kwargs, model)

    def logged_request(self, kwargs: Dict[str, Any], model: str) -> Dict[str, Any]:
        request = copy.deepcopy(kwargs)
        request["model"] = model
        request["credential_source"] = "hyde-backend-aws-sdk"
        request.pop("aws_access_key_id", None)
        request.pop("aws_secret_access_key", None)
        request.pop("aws_session_token", None)
        return request


def sse_from_litellm_chunk(chunk: Any, *, model: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    data = plain_json(chunk)
    if isinstance(data, dict) and model:
        data["model"] = model
    return "data: %s\n\n" % json.dumps(data, separators=(",", ":")), data


def sse_done() -> str:
    return "data: [DONE]\n\n"
