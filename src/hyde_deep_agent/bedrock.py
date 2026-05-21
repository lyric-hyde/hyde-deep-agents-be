from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from hyde_deep_agent.aws_clients import AwsClients, get_aws_clients
from hyde_deep_agent.config import Settings, get_settings


class BedrockClient:
    def __init__(self, settings: Optional[Settings] = None, aws: Optional[AwsClients] = None) -> None:
        self.settings = settings or get_settings()
        self.aws = aws or get_aws_clients()

    def invoke_text(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> str:
        messages: List[Dict[str, Any]] = [{"role": "user", "content": prompt}]
        body: Dict[str, Any] = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": max_tokens or self.settings.bedrock_max_tokens,
            "temperature": self.settings.bedrock_temperature if temperature is None else temperature,
            "messages": messages,
        }
        if system:
            body["system"] = system
        response = self.aws.bedrock_runtime.invoke_model(
            modelId=self.settings.bedrock_model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(body),
        )
        data = json.loads(response["body"].read())
        content = data.get("content") or []
        if content and isinstance(content[0], dict):
            return str(content[0].get("text", ""))
        return json.dumps(data)

    def classify_json(self, prompt: str, schema_hint: str) -> Dict[str, Any]:
        text = self.invoke_text(
            prompt + "\n\nReturn only compact JSON matching this schema hint:\n" + schema_hint,
            system="You are a governance classifier. Return valid JSON only.",
            max_tokens=1200,
            temperature=0,
        )
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                pass
        return {"raw": text, "parse_error": True}


def smoke_test() -> str:
    return BedrockClient().invoke_text("Hello. Reply with exactly: ok", max_tokens=32)
