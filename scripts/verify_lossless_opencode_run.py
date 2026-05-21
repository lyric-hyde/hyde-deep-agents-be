#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

import boto3
import httpx
from tqdm import tqdm


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hyde_deep_agent.config import get_settings  # noqa: E402


def client(args: argparse.Namespace) -> httpx.Client:
    headers = {"authorization": "Bearer %s" % args.token} if args.token else {}
    return httpx.Client(base_url=args.base_url.rstrip("/"), headers=headers, timeout=120)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def post_json(c: httpx.Client, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    response = c.post(path, json=payload)
    response.raise_for_status()
    return response.json()


def get_json(c: httpx.Client, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
    response = c.get(path, params=params)
    response.raise_for_status()
    return response.json()


def create_temp_control_plane_resources(c: httpx.Client) -> Dict[str, str]:
    suffix = str(uuid4())[:8]
    skill_name = "lossless-verify-%s" % suffix
    agent_name = "hyde-lossless-verifier-%s" % suffix
    skill = {
        "metadata": {"id": skill_name, "name": skill_name},
        "spec": {
            "name": skill_name,
            "description": "Verification skill marker for lossless OpenCode runs.",
            "body": "When used, include marker HYDE_LOSSLESS_VERIFY in the final response and call Hyde tools.",
            "enabled": True,
        },
    }
    agent = {
        "metadata": {"id": agent_name, "name": agent_name},
        "spec": {
            "name": agent_name,
            "description": "Temporary verification subagent for lossless trajectory checks.",
            "mode": "subagent",
            "prompt": "Inspect one configured source and report HYDE_LOSSLESS_VERIFY with structured graph patch ideas.",
            "skills": [skill_name],
            "tools": ["read", "glob", "grep", "list", "bash", "skill"],
            "steps": 12,
        },
    }
    post_json(c, "/v1/skills", skill)
    post_json(c, "/v1/agents", agent)
    post_json(c, "/v1/control-planes/default:activate", {})
    return {"skill": skill_name, "agent": agent_name}


def create_run(c: httpx.Client, args: argparse.Namespace) -> str:
    prompt = (
        "Verification run: inspect configured data with OpenCode, delegate exactly one task to hyde-dataset-profiler, "
        "call Hyde internal tools to create one small patch, and include HYDE_LOSSLESS_VERIFY in the final summary."
    )
    payload = {
        "control_plane_id": "default",
        "prompt": prompt,
        "limit": args.limit,
        "dry_run": args.dry_run,
        "context": {"timeout_seconds": args.timeout_seconds, "verification_fast": True},
    }
    response = post_json(c, "/v1/runs", payload)
    return response["runId"]


def wait_for_run(c: httpx.Client, run_id: str, timeout_seconds: int) -> Dict[str, Any]:
    deadline = time.time() + timeout_seconds
    last: Dict[str, Any] = {}
    with tqdm(total=timeout_seconds, desc="wait run", unit="s") as progress:
        previous = time.time()
        while time.time() < deadline:
            last = get_json(c, "/v1/runs/%s" % run_id)
            if last.get("status") in {"succeeded", "failed", "cancelled"}:
                return last
            time.sleep(5)
            now = time.time()
            progress.update(min(timeout_seconds - progress.n, int(now - previous)))
            previous = now
    return last


def verify_api_surfaces(c: httpx.Client, run_id: str) -> Dict[str, Any]:
    logs = get_json(c, "/v1/runs/%s/logs" % run_id)
    artifacts = get_json(c, "/v1/runs/%s/artifacts" % run_id)
    messages = get_json(c, "/v1/runs/%s/messages" % run_id, {"include_parts": True})
    trajectory = get_json(c, "/v1/runs/%s/trajectory" % run_id)
    require(logs.get("trajectory_prefix"), "logs response is missing trajectory_prefix")
    require(artifacts.get("trajectory"), "artifacts response is missing trajectory objects")
    require("messages" in messages, "messages response missing messages key")
    require(trajectory.get("objects"), "trajectory route returned no objects")
    return {"logs": logs, "artifacts": artifacts, "messages": messages, "trajectory": trajectory}


def verify_s3(run_id: str) -> Dict[str, int]:
    settings = get_settings()
    s3 = boto3.client("s3", region_name=settings.aws_region)
    prefix = "%s/runs/%s/trajectory/" % (settings.s3_base_prefix, run_id)
    counts: Dict[str, int] = {}
    paginator = s3.get_paginator("list_objects_v2")
    keys: List[str] = []
    for page in tqdm(paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix), desc="list s3 trajectory"):
        for item in page.get("Contents", []):
            key = item["Key"]
            keys.append(key)
            category = key[len(prefix) :].split("/", 1)[0]
            counts[category] = counts.get(category, 0) + 1
    require(keys, "no S3 trajectory objects found")
    required = ["api-calls", "runtime-events", "sessions", "internal-tools"]
    missing = [category for category in required if counts.get(category, 0) == 0]
    require(not missing, "missing S3 trajectory categories: %s" % missing)
    for key in tqdm(keys[:50], desc="check kms"):
        head = s3.head_object(Bucket=settings.s3_bucket, Key=key)
        require(head.get("ServerSideEncryption") == "aws:kms", "object is not KMS encrypted: %s" % key)
    return counts


def verify_no_deterministic_scout_path() -> None:
    src = ROOT / "src" / "hyde_deep_agent"
    combined = ""
    for path in tqdm(list(src.glob("*.py")), desc="scan source"):
        combined += path.read_text(encoding="utf-8", errors="replace")
    require("default_scouts()" not in combined, "default_scouts() still appears in source")
    require("from hyde_deep_agent.scouts" not in combined, "deterministic scouts are still imported")
    require("hyde scouts" not in combined, "old scout loop marker still appears in source")


def main() -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Verify an OpenCode-orchestrated Hyde run with S3 lossless logs.")
    parser.add_argument("--base-url", default=os.environ.get("HYDE_API_BASE_URL", "http://127.0.0.1:%s" % settings.api_port))
    parser.add_argument("--token", default=os.environ.get("HYDE_DEEP_AGENT_API_TOKEN", settings.api_token))
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--timeout-seconds", type=int, default=900)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with client(args) as c:
        get_json(c, "/v1/health")
        created = create_temp_control_plane_resources(c)
        run_id = create_run(c, args)
        run = wait_for_run(c, run_id, args.timeout_seconds)
        require(run.get("status") == "succeeded", "run did not succeed: %s" % json.dumps(run, default=str))
        surfaces = verify_api_surfaces(c, run_id)
    counts = verify_s3(run_id)
    verify_no_deterministic_scout_path()
    print(
        json.dumps(
            {
                "ok": True,
                "run_id": run_id,
                "created": created,
                "s3_counts": counts,
                "trajectory_objects": len(surfaces["trajectory"]["objects"]),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
