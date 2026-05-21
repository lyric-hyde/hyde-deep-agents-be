from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict

from hyde_deep_agent.api_models import AgentSpec, ControlPlaneResource, SkillSpec
from hyde_deep_agent.config import get_settings


HYDE_BEDROCK_PROXY_PROVIDER = "hyde-bedrock-proxy"


SKILL_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SAFE_RUNTIME_TOOLS = {
    "read",
    "edit",
    "glob",
    "grep",
    "list",
    "task",
    "skill",
    "todowrite",
    "question",
    "webfetch",
    "websearch",
    "repo_clone",
    "repo_overview",
    "lsp",
    "doom_loop",
}
DISALLOWED_RUNTIME_TOOLS = {"bash", "external_directory"}


def safe_tool_permissions(value: str) -> Dict[str, str]:
    return {tool: value for tool in sorted(SAFE_RUNTIME_TOOLS)}


def strip_shell_permissions(rules: Any) -> Any:
    if isinstance(rules, str):
        if rules in {"allow", "ask"}:
            return safe_tool_permissions(rules)
        return rules
    if not isinstance(rules, dict):
        return rules
    sanitized: Dict[str, Any] = {}
    wildcard = rules.get("*")
    if wildcard in {"allow", "ask"}:
        sanitized.update(safe_tool_permissions(wildcard))
    elif wildcard is not None:
        sanitized["*"] = wildcard
    for tool, value in rules.items():
        if tool == "*" or tool in DISALLOWED_RUNTIME_TOOLS:
            continue
        sanitized[tool] = value
    return sanitized


def permission_for_profile(profile: str) -> Any:
    if profile == "yolo":
        return safe_tool_permissions("allow")
    if profile == "restricted":
        return {
            "*": "deny",
            "read": "allow",
            "glob": "allow",
            "grep": "allow",
            "list": "allow",
            "skill": "allow",
            "task": "allow",
            "webfetch": "allow",
            "websearch": "allow",
        }
    return safe_tool_permissions("ask")


def agent_permission_rules(profile: str, override: Any = None) -> Any:
    if override and profile == "yolo":
        if isinstance(override, dict):
            return strip_shell_permissions(override)
    if profile == "restricted":
        return {
            "*": "deny",
            "read": "allow",
            "glob": "allow",
            "grep": "allow",
            "list": "allow",
            "task": {"hyde-*": "allow"},
            "skill": "allow",
        }
    if profile == "ask":
        return safe_tool_permissions("ask")
    return safe_tool_permissions("allow")


def runtime_provider_id(provider_id: str) -> str:
    return HYDE_BEDROCK_PROXY_PROVIDER if provider_id == "amazon-bedrock" else provider_id


def runtime_model_name(model: Any) -> str:
    return "%s/%s" % (runtime_provider_id(model.provider), model.model)


def runtime_model_selector(model: Any) -> Dict[str, str]:
    return {"providerID": runtime_provider_id(model.provider), "modelID": model.model}


def agent_config(agent: AgentSpec, profile: str) -> Dict[str, Any]:
    config: Dict[str, Any] = {
        "description": agent.description,
        "mode": agent.mode.value,
        "model": runtime_model_name(agent.model),
        "temperature": agent.temperature,
        "prompt": agent.prompt,
        "permission": agent_permission_rules(profile, agent.permission.rules if agent.permission else None),
        "steps": agent.steps,
        "hidden": agent.hidden,
        "options": agent.options,
    }
    if agent.top_p is not None:
        config["top_p"] = agent.top_p
    if agent.color:
        config["color"] = agent.color
    return {key: value for key, value in config.items() if value is not None}


def render_config(control_plane: ControlPlaneResource) -> Dict[str, Any]:
    settings = get_settings()
    profile = control_plane.spec.runtime.permission_profile.value
    permission = permission_for_profile(profile)
    agents = {control_plane.spec.orchestrator.name: agent_config(control_plane.spec.orchestrator, profile)}
    for subagent in control_plane.spec.subagents:
        agents[subagent.name] = agent_config(subagent, profile)
    model = runtime_model_name(control_plane.spec.orchestrator.model)
    bedrock_models = {
        item.model
        for item in [control_plane.spec.orchestrator.model, *[subagent.model for subagent in control_plane.spec.subagents]]
        if item.provider == "amazon-bedrock"
    }
    if control_plane.spec.aws.bedrock_model_id:
        bedrock_models.add(control_plane.spec.aws.bedrock_model_id)
    commands = {
        "hyde-run": {
            "description": "Run the Hyde orchestrator over configured data sources",
            "agent": control_plane.spec.orchestrator.name,
            "template": "Run the Hyde Deep Agent workflow for $ARGUMENTS.",
        },
        "hyde-tool": {
            "description": "Call a governed Hyde internal tool. Arguments: <tool-name> <json-payload>",
            "agent": control_plane.spec.orchestrator.name,
            "template": "Call the Hyde internal tool adapter with: python .opencode/tools/hyde_tool.py $ARGUMENTS",
        },
        "hyde-source-manifest": {
            "description": "Create a governed source manifest through Hyde",
            "agent": control_plane.spec.orchestrator.name,
            "template": "Call the Hyde internal tool adapter with: python .opencode/tools/hyde_tool.py source-manifest:create '$ARGUMENTS'",
        },
        "hyde-propose-patch": {
            "description": "Submit a structured graph patch proposal through Hyde",
            "agent": control_plane.spec.orchestrator.name,
            "template": "Call the Hyde internal tool adapter with: python .opencode/tools/hyde_tool.py graph-patches:propose '$ARGUMENTS'",
        },
        "hyde-commit-patch": {
            "description": "Govern and commit a structured graph patch through Hyde",
            "agent": control_plane.spec.orchestrator.name,
            "template": "Call the Hyde internal tool adapter with: python .opencode/tools/hyde_tool.py graph-patches:commit '$ARGUMENTS'",
        },
        "hyde-export-graph": {
            "description": "Export the governed context graph backup through Hyde",
            "agent": control_plane.spec.orchestrator.name,
            "template": "Call the Hyde internal tool adapter with: python .opencode/tools/hyde_tool.py graph:export '$ARGUMENTS'",
        },
    }
    return {
        "$schema": "https://opencode.ai/config.json",
        "share": "disabled",
        "autoupdate": False,
        "model": model,
        "small_model": model,
        "default_agent": control_plane.spec.orchestrator.name,
        "permission": permission,
        "agent": agents,
        "skills": {"paths": [".opencode/skills"]},
        "instructions": ["AGENTS.md"],
        "server": {
            "hostname": control_plane.spec.runtime.host,
            "port": control_plane.spec.runtime.port,
        },
        "provider": {
            HYDE_BEDROCK_PROXY_PROVIDER: {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Hyde Bedrock Proxy",
                "options": {
                    "baseURL": "http://127.0.0.1:%s/v1/model-proxy/openai" % settings.api_port,
                },
                "models": {
                    bedrock_model: {"name": bedrock_model}
                    for bedrock_model in sorted(bedrock_models or {control_plane.spec.orchestrator.model.model})
                },
            }
        },
        "mcp": {},
        "command": commands,
        "snapshot": control_plane.spec.runtime.snapshot,
        "watcher": {"ignore": ["**/.git/**", "**/__pycache__/**", "**/.venv/**"]},
        "tool_output": {"max_lines": 4000, "max_bytes": 200000},
    }


def render_agent_file(path: Path, agent: AgentSpec, profile: str) -> None:
    if not SKILL_RE.match(agent.name):
        raise ValueError("invalid agent name %s" % agent.name)
    agents_dir = path.parent.resolve()
    target = path.resolve()
    if not (target.parent == agents_dir and target.name == "%s.md" % agent.name):
        raise ValueError("agent file path escapes agents directory: %s" % agent.name)
    frontmatter = {
        "description": agent.description,
        "mode": agent.mode.value,
        "model": runtime_model_name(agent.model),
        "temperature": agent.temperature,
        "steps": agent.steps,
        "hidden": agent.hidden,
        "permission": agent_permission_rules(profile, agent.permission.rules if agent.permission else None),
    }
    lines = ["---"]
    for key, value in frontmatter.items():
        if value is None:
            continue
        lines.append("%s: %s" % (key, json.dumps(value) if isinstance(value, (dict, list, bool)) else value))
    lines.append("---")
    lines.append("")
    lines.append(agent.prompt)
    lines.append("")
    lines.append("## Hyde Governed Persistence Tools")
    lines.append("")
    lines.append("Use OpenCode read/glob/grep/list/task/skill tools for exploration.")
    lines.append("Do not write to RDS or S3 directly. Durable graph and artifact writes must go through the local Hyde tool adapter:")
    lines.append("")
    lines.append("```text")
    lines.append("python .opencode/tools/hyde_tool.py source-manifest:create '{\"run_id\":\"$HYDE_RUN_ID\"}'")
    lines.append("python .opencode/tools/hyde_tool.py graph-patches:propose '{\"run_id\":\"$HYDE_RUN_ID\",\"patch\":{...}}'")
    lines.append("python .opencode/tools/hyde_tool.py governance:evaluate '{\"run_id\":\"$HYDE_RUN_ID\",\"patch\":{...}}'")
    lines.append("python .opencode/tools/hyde_tool.py graph-patches:commit '{\"run_id\":\"$HYDE_RUN_ID\",\"patch\":{...}}'")
    lines.append("python .opencode/tools/hyde_tool.py artifacts:write '{\"run_id\":\"$HYDE_RUN_ID\",\"name\":\"summary\",\"payload\":{...}}'")
    lines.append("python .opencode/tools/hyde_tool.py graph:export '{\"run_id\":\"$HYDE_RUN_ID\"}'")
    lines.append("```")
    lines.append("")
    lines.append("Every graph patch must include run_id, scout_name, nodes, edges, policy_entries, proposed_tags, and source_refs.")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_skill(path: Path, skill: SkillSpec) -> None:
    if not SKILL_RE.match(skill.name):
        raise ValueError("invalid skill name %s" % skill.name)
    skill_dir = path / skill.name
    skill_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        "name: %s" % skill.name,
        "description: %s" % skill.description,
        "compatibility: %s" % skill.compatibility,
        "---",
        "",
        skill.body,
    ]
    (skill_dir / "SKILL.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_workspace(control_plane: ControlPlaneResource, workspace: Path) -> Dict[str, Any]:
    workspace.mkdir(parents=True, exist_ok=True)
    opencode_dir = workspace / ".opencode"
    agents_dir = opencode_dir / "agents"
    skills_dir = opencode_dir / "skills"
    commands_dir = opencode_dir / "commands"
    tools_dir = opencode_dir / "tools"
    agents_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)
    commands_dir.mkdir(parents=True, exist_ok=True)
    tools_dir.mkdir(parents=True, exist_ok=True)

    config = render_config(control_plane)
    (workspace / "opencode.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    (workspace / "AGENTS.md").write_text(agent_instructions(control_plane), encoding="utf-8")
    profile = control_plane.spec.runtime.permission_profile.value
    render_agent_file(agents_dir / ("%s.md" % control_plane.spec.orchestrator.name), control_plane.spec.orchestrator, profile)
    for agent in control_plane.spec.subagents:
        render_agent_file(agents_dir / ("%s.md" % agent.name), agent, profile)
    for skill in control_plane.spec.skills:
        render_skill(skills_dir, skill)
    (commands_dir / "hyde-run.md").write_text(
        "---\ndescription: Run Hyde Deep Agent\nagent: %s\n---\n\nRun Hyde Deep Agent for $ARGUMENTS.\n"
        % control_plane.spec.orchestrator.name,
        encoding="utf-8",
    )
    (commands_dir / "hyde-tool.md").write_text(
        "---\ndescription: Call a governed Hyde internal tool\nagent: %s\n---\n\nCall the Hyde tool adapter with `python .opencode/tools/hyde_tool.py $ARGUMENTS`.\n"
        % control_plane.spec.orchestrator.name,
        encoding="utf-8",
    )
    tool_script = tools_dir / "hyde_tool.py"
    tool_script.write_text(hyde_tool_script(), encoding="utf-8")
    tool_script.chmod(0o755)
    return config


def agent_instructions(control_plane: ControlPlaneResource) -> str:
    data_sources = [
        {
            "name": source.name,
            "type": source.type.value if hasattr(source.type, "value") else str(source.type),
            "root": source.root,
            "bucket": source.bucket,
            "prefix": source.prefix,
            "uri": source.uri,
            "enabled": source.enabled,
        }
        for source in control_plane.spec.data_sources
    ]
    return (
        "# Hyde Deep Agent\n\n"
        "OpenCode is the execution driver for Hyde runs. Explore with normal OpenCode tools and delegate to configured "
        "subagents with `task` when useful. Do not use deterministic Python scouts and do not write raw RDS/S3 credentials.\n\n"
        "Durable persistence is only through the governed Hyde tool adapter at `.opencode/tools/hyde_tool.py`. The backend "
        "records all tool invocations and runtime trajectory into S3, and the Governance Gate is authoritative for graph commits.\n\n"
        "Required workflow for each run:\n\n"
        "1. Read the run prompt for `HYDE_RUN_ID`, selected data source IDs, limit, dry-run state, and tool base URL.\n"
        "2. Inspect configured data sources directly with OpenCode tools. Data sources: `%s`.\n"
        "3. Delegate profiling, source reflection, query-log analysis, contract review, and extra configured work to subagents.\n"
        "4. Call `python .opencode/tools/hyde_tool.py source-manifest:create '{\"run_id\":\"<run-id>\"}'`.\n"
        "5. Create structured graph patch JSON from agent/subagent findings and call `graph-patches:propose`.\n"
        "6. Call `governance:evaluate`, then `graph-patches:commit` for allowed/redacted patches.\n"
        "7. For non-dry runs call `graph:export` and summarize committed counts plus S3 artifact URIs.\n\n"
        "Graph patches must be concise, structured, and sanitized for durable graph storage. Runtime/tool trajectory detail is captured in S3.\n"
        % json.dumps(data_sources, default=str)
    )


def hyde_tool_script() -> str:
    return """#!/usr/bin/env python3
from __future__ import annotations

import json
import ipaddress
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

ALLOWED_TOOLS = {
    "source-manifest:create",
    "graph-patches:propose",
    "graph-patches:list",
    "graph-patches:commit",
    "governance:evaluate",
    "artifacts:write",
    "graph:export",
}


def loopback_base_url(value: str) -> str:
    parsed = urllib.parse.urlparse(value.rstrip("/"))
    if parsed.scheme != "http" or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("HYDE_TOOL_BASE_URL must be an http loopback origin")
    host = parsed.hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        raise ValueError("HYDE_TOOL_BASE_URL host must be loopback")
    for family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(host, parsed.port or 80, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(sockaddr[0]).is_loopback:
            raise ValueError("HYDE_TOOL_BASE_URL resolved to a non-loopback address")
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "", "", "", "")).rstrip("/")


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: hyde_tool.py <tool-name> <json-payload>", file=sys.stderr)
        return 2
    tool = sys.argv[1].strip("/")
    if tool not in ALLOWED_TOOLS:
        print("invalid tool: %s" % tool, file=sys.stderr)
        return 2
    raw_payload = " ".join(sys.argv[2:])
    try:
        payload = json.loads(raw_payload)
    except json.JSONDecodeError as exc:
        print("invalid json payload: %s" % exc, file=sys.stderr)
        return 2
    try:
        base_url = loopback_base_url(os.environ.get("HYDE_TOOL_BASE_URL", "http://127.0.0.1:8000"))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    run_id = os.environ.get("HYDE_RUN_ID")
    if run_id and isinstance(payload, dict):
        payload.setdefault("run_id", run_id)
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        "%s/v1/internal/tools/%s" % (base_url, urllib.parse.quote(tool, safe=":")),
        data=body,
        method="POST",
        headers={"content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            print(response.read().decode("utf-8"))
            return 0
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"), file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
"""
