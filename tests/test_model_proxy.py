import json
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from hyde_deep_agent import api
from hyde_deep_agent.api import is_loopback_client, require_loopback_client, runtime_model
from hyde_deep_agent.api_models import ModelSelector
from hyde_deep_agent.config import Settings
from hyde_deep_agent.defaults import default_control_plane
from hyde_deep_agent.model_proxy import BedrockOpenAIProxy, extract_run_id, sse_from_litellm_chunk
from hyde_deep_agent.opencode_render import HYDE_BEDROCK_PROXY_PROVIDER, render_config


def request_with_client(host: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": (host, 12345)})


class ModelProxyTests(unittest.TestCase):
    def test_litellm_forwards_openai_payload_to_bedrock_model(self) -> None:
        settings = Settings(
            bedrock_model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            bedrock_max_tokens=777,
            bedrock_temperature=0.2,
        )
        payload = {
            "model": settings.bedrock_model_id,
            "messages": [
                {"role": "system", "content": "System guidance"},
                {"role": "user", "content": "Run ID: 11111111-1111-1111-1111-111111111111. Say hello."},
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "hyde_tool",
                        "description": "Call Hyde",
                        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
                    },
                }
            ],
            "tool_choice": "auto",
        }
        fake_response = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": "bedrock/%s" % settings.bedrock_model_id,
            "choices": [{"message": {"role": "assistant", "content": "hello from bedrock"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        }

        proxy = BedrockOpenAIProxy(settings=settings)
        with patch("hyde_deep_agent.model_proxy.litellm_completion", return_value=fake_response) as completion:
            response, upstream_request, upstream_response = proxy.chat_completion(payload)

        kwargs = completion.call_args.kwargs
        self.assertEqual(kwargs["model"], "bedrock/%s" % settings.bedrock_model_id)
        self.assertEqual(kwargs["aws_region_name"], settings.aws_region)
        self.assertEqual(kwargs["max_tokens"], 777)
        self.assertEqual(kwargs["temperature"], 0.2)
        self.assertEqual(kwargs["messages"], payload["messages"])
        self.assertEqual(kwargs["tools"], payload["tools"])
        self.assertFalse(kwargs["stream"])
        self.assertEqual(response["model"], settings.bedrock_model_id)
        self.assertEqual(response["choices"][0]["message"]["content"], "hello from bedrock")
        self.assertEqual(upstream_request["model"], settings.bedrock_model_id)
        self.assertEqual(upstream_request["credential_source"], "hyde-backend-aws-sdk")
        self.assertNotIn("aws_access_key_id", upstream_request)
        self.assertEqual(upstream_response["litellm_response"]["id"], "chatcmpl-test")

    def test_litellm_kwargs_drop_agent_options_before_bedrock(self) -> None:
        proxy = BedrockOpenAIProxy(settings=Settings())
        kwargs, _ = proxy.litellm_kwargs(
            {
                "model": "model-1",
                "messages": [{"role": "user", "content": "hi"}],
                "verification_marker": "must-not-reach-bedrock",
                "custom_agent_option": True,
            },
            stream=True,
        )

        self.assertEqual(kwargs["model"], "bedrock/model-1")
        self.assertEqual(kwargs["messages"], [{"role": "user", "content": "hi"}])
        self.assertNotIn("verification_marker", kwargs)
        self.assertNotIn("custom_agent_option", kwargs)

    def test_streaming_delegates_to_litellm_and_preserves_chunk_shape(self) -> None:
        proxy = BedrockOpenAIProxy(settings=Settings())
        chunk = {
            "id": "chatcmpl-chunk",
            "object": "chat.completion.chunk",
            "model": "bedrock/model-1",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "toolu_1",
                                "type": "function",
                                "function": {"name": "hyde_tool", "arguments": '{"name":"scan"}'},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        with patch("hyde_deep_agent.model_proxy.litellm_completion", return_value=iter([chunk])) as completion:
            stream, upstream_request = proxy.chat_completion_stream({"model": "model-1", "messages": [{"role": "user", "content": "hi"}]})

        event, data = sse_from_litellm_chunk(next(iter(stream)), model="model-1")
        self.assertTrue(event.startswith("data: "))
        self.assertEqual(data["model"], "model-1")
        self.assertEqual(data["choices"][0]["delta"]["tool_calls"][0]["index"], 0)
        self.assertEqual(completion.call_args.kwargs["model"], "bedrock/model-1")
        self.assertTrue(completion.call_args.kwargs["stream"])
        self.assertEqual(upstream_request["credential_source"], "hyde-backend-aws-sdk")

    def test_sse_chunk_is_json_serialized(self) -> None:
        event, data = sse_from_litellm_chunk(
            {
                "id": "chunk",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
            },
            model="model-1",
        )

        parsed = json.loads(event.removeprefix("data: ").strip())
        self.assertEqual(parsed, data)
        self.assertEqual(parsed["model"], "model-1")

    def test_run_id_extraction_from_prompt_content(self) -> None:
        self.assertEqual(
            extract_run_id({"messages": [{"content": "Hyde run_id 22222222-2222-2222-2222-222222222222"}]}),
            "22222222-2222-2222-2222-222222222222",
        )

    def test_model_proxy_loopback_guard(self) -> None:
        self.assertTrue(is_loopback_client(request_with_client("127.0.0.1")))
        self.assertTrue(is_loopback_client(request_with_client("::1")))
        with self.assertRaises(HTTPException):
            require_loopback_client(request_with_client("203.0.113.10"))

    def test_rendered_config_uses_hyde_bedrock_proxy(self) -> None:
        control_plane = default_control_plane()
        settings = Settings(api_port=18888, workspace_root=Path("/tmp/hyde-test"))
        with patch("hyde_deep_agent.opencode_render.get_settings", return_value=settings):
            config = render_config(control_plane)

        self.assertEqual(config["model"], "%s/%s" % (HYDE_BEDROCK_PROXY_PROVIDER, control_plane.spec.orchestrator.model.model))
        self.assertEqual(config["small_model"], config["model"])
        self.assertIn(HYDE_BEDROCK_PROXY_PROVIDER, config["provider"])
        self.assertEqual(
            config["provider"][HYDE_BEDROCK_PROXY_PROVIDER]["options"]["baseURL"],
            "http://127.0.0.1:18888/v1/model-proxy/openai",
        )
        self.assertNotIn("amazon-bedrock", config["provider"])
        for agent_config in config["agent"].values():
            self.assertTrue(agent_config["model"].startswith("%s/" % HYDE_BEDROCK_PROXY_PROVIDER))

    def test_rendered_runtime_permissions_do_not_include_shell_tools(self) -> None:
        config = render_config(default_control_plane())

        self.assertIsInstance(config["permission"], dict)
        self.assertNotEqual(config["permission"], "allow")
        self.assertNotIn("bash", config["permission"])
        self.assertNotIn("external_directory", config["permission"])
        for command in config["command"].values():
            self.assertNotIn("bash", command["template"].lower())
        for agent_config in config["agent"].values():
            permissions = agent_config["permission"]
            self.assertIsInstance(permissions, dict)
            self.assertNotIn("bash", permissions)
            self.assertNotIn("external_directory", permissions)

    def test_runtime_model_selector_keeps_api_semantics_but_maps_runtime_provider(self) -> None:
        self.assertEqual(
            runtime_model(ModelSelector(provider="amazon-bedrock", model="model-1")),
            {"providerID": HYDE_BEDROCK_PROXY_PROVIDER, "modelID": "model-1"},
        )

    def test_model_proxy_does_not_expose_upstream_exception_text(self) -> None:
        client = TestClient(api.app)
        with (
            patch.object(api, "is_loopback_client", return_value=True),
            patch.object(api.BedrockOpenAIProxy, "chat_completion", side_effect=RuntimeError("secret stack detail")),
        ):
            response = client.post(
                "/v1/model-proxy/openai/chat/completions",
                json={"model": "model-1", "messages": [{"role": "user", "content": "hi"}]},
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], {"error": "upstream model proxy request failed"})
        self.assertNotIn("secret stack detail", response.text)

    def test_streaming_model_proxy_does_not_expose_upstream_exception_text(self) -> None:
        def failing_stream():
            raise RuntimeError("streaming secret stack detail")
            yield {}

        client = TestClient(api.app)
        with (
            patch.object(api, "is_loopback_client", return_value=True),
            patch.object(api.BedrockOpenAIProxy, "chat_completion_stream", return_value=(failing_stream(), {})),
        ):
            response = client.post(
                "/v1/model-proxy/openai/chat/completions",
                json={"stream": True, "model": "model-1", "messages": [{"role": "user", "content": "hi"}]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn('"error":"upstream model proxy request failed"', response.text)
        self.assertNotIn("streaming secret stack detail", response.text)


if __name__ == "__main__":
    unittest.main()
