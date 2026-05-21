# Hyde Deep Agent End-to-End Testing

This guide is a standalone runbook for comprehensive live testing of Hyde Deep Agent. It verifies the full application surface:

- Control Plane API resources and runtime rendering.
- OpenCode runtime startup, parent sessions, child subagent sessions, tools, and events.
- LiteLLM-backed loopback model proxy to Bedrock.
- S3 lossless trajectory, artifact, patch, and graph backup persistence.
- RDS context graph persistence.
- Governance allow/block behavior and redaction.
- Runtime hardening and data-root protections.

The goal is to prove the system works as a real user would operate it: configure the control plane, activate the runtime, run OpenCode agents/subagents against `/home/ec2-user/data`, persist detailed evidence to S3, and persist only the context graph to RDS.

## Expected Environment

Run these commands on the EC2 host.

```text
Repository: /home/ec2-user/hyde-deep-agent
Data root: /home/ec2-user/data
Container env file mount: /opt/asr-docker-dev
Docker image: hyde-deep-agent:linux-amd64
API URL from host: http://127.0.0.1:8080
Runtime URL inside container: http://127.0.0.1:4096
Bedrock model: us.anthropic.claude-sonnet-4-5-20250929-v1:0
Default tenant id: 00000000-0000-0000-0000-000000000001
```

The API process uses the EC2 role through the AWS SDK. OpenCode must not receive static AWS keys, Hyde tokens, or runtime passwords. OpenCode reaches Bedrock through Hyde's loopback OpenAI-compatible model proxy. Non-health API routes require the caller to be in the API process loopback namespace or to present a configured admin token, so run live control-plane checks with `docker exec` unless you intentionally configure `HYDE_DEEP_AGENT_ADMIN_TOKEN`.

Before starting, check the host:

```bash
cd /home/ec2-user/hyde-deep-agent
test -d /home/ec2-user/data
test -f /opt/asr-docker-dev/env
docker --version
```

## Build And Start

Build the linux/amd64 image:

```bash
cd /home/ec2-user/hyde-deep-agent
docker build --platform linux/amd64 -t hyde-deep-agent:linux-amd64 .
```

Run unit tests in the image:

```bash
docker run --rm --platform linux/amd64 \
  -v /home/ec2-user/hyde-deep-agent/tests:/app/tests:ro \
  -v /home/ec2-user/hyde-deep-agent/Dockerfile:/app/Dockerfile:ro \
  -v /home/ec2-user/hyde-deep-agent/docker:/app/docker:ro \
  hyde-deep-agent:linux-amd64 \
  python -m unittest discover -s /app/tests -v
```

Passing criteria:

- The command exits `0`.
- All tests pass.
- Tests cover governance, scanner/path hardening, runtime URL hardening, API docs/auth behavior, subprocess environment isolation, provider rendering, and model proxy behavior.

Start the live container:

```bash
docker rm -f hyde-deep-agent || true
docker run -d \
  --name hyde-deep-agent \
  --platform linux/amd64 \
  -p 8080:8080 \
  -e HYDE_DEEP_AGENT_API_PORT=8080 \
  -e HYDE_DEEP_AGENT_RUNTIME_HOST=127.0.0.1 \
  -e HYDE_DEEP_AGENT_RUNTIME_PORT=4096 \
  -v /home/ec2-user/data:/home/ec2-user/data:ro \
  -v /opt/asr-docker-dev:/opt/asr-docker-dev:ro \
  -v hyde-deep-agent-workspace:/workspace \
  hyde-deep-agent:linux-amd64
```

Wait for health:

```bash
python3 - <<'PY'
import time, urllib.request

for attempt in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/v1/health", timeout=2) as response:
            print(response.read().decode())
            break
    except Exception as exc:
        print("waiting", attempt, type(exc).__name__, exc)
        time.sleep(2)
else:
    raise SystemExit("Hyde API did not become healthy")
PY
```

## Verify Runtime Hardening

Check the OpenCode subprocess environment:

```bash
docker exec hyde-deep-agent curl -sS -X POST \
  http://127.0.0.1:8080/v1/control-planes/default:activate >/tmp/hyde-activate.json

docker exec -i hyde-deep-agent python - <<'PY'
from pathlib import Path

matches = []
for proc in Path("/proc").iterdir():
    if not proc.name.isdigit():
        continue
    try:
        cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except Exception:
        continue
    if "opencode" in cmd and "serve" in cmd:
        matches.append(proc.name)

if not matches:
    raise SystemExit("no OpenCode serve process found")

for pid in matches:
    data = Path("/proc", pid, "environ").read_bytes().split(b"\0")
    env = {}
    for item in data:
        if not item:
            continue
        key, _, value = item.partition(b"=")
        env[key.decode()] = value.decode(errors="replace")

    interesting = sorted(
        key for key in env
        if key.startswith("AWS")
        or key.startswith("HYDE")
        or key.startswith("OPENCODE")
    )
    print({"pid": pid, "interesting_env_keys": interesting})

    forbidden = {
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "HYDE_DEEP_AGENT_API_TOKEN",
        "HYDE_API_TOKEN",
        "HYDE_TOOL_TOKEN",
        "OPENCODE_SERVER_PASSWORD",
    }
    leaked = sorted(forbidden.intersection(env))
    if leaked:
        raise SystemExit(f"forbidden env keys in OpenCode process: {leaked}")
PY
```

Passing criteria:

- An OpenCode `serve` process exists.
- Allowed keys include `AWS_REGION`, `AWS_DEFAULT_REGION`, `AWS_EC2_METADATA_DISABLED`, `HYDE_TOOL_BASE_URL`, `OPENCODE_CONFIG_CONTENT`, and `OPENCODE_DISABLE_AUTOUPDATE`.
- No AWS access key, AWS secret key, AWS session token, Hyde token, or runtime password appears in the OpenCode environment.

## Verify Loopback Model Proxy

The model proxy must be inaccessible through the host-published API interface but accessible from inside the container on loopback.

```bash
curl -sS -o /tmp/hyde-model-proxy-host.json -w '%{http_code}\n' \
  http://127.0.0.1:8080/v1/model-proxy/openai/models

docker exec hyde-deep-agent curl -sS -o /tmp/hyde-model-proxy-container.json -w '%{http_code}\n' \
  http://127.0.0.1:8080/v1/model-proxy/openai/models
```

Passing criteria:

- Host request returns `403`.
- In-container loopback request returns `200`.

Smoke test a Bedrock call through the proxy:

```bash
docker exec -i hyde-deep-agent python - <<'PY'
import json, urllib.request

payload = {
    "model": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "messages": [{"role": "user", "content": "Reply with one word: ok"}],
    "max_tokens": 32,
    "stream": False,
}
request = urllib.request.Request(
    "http://127.0.0.1:8080/v1/model-proxy/openai/chat/completions",
    data=json.dumps(payload).encode(),
    headers={"content-type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(request, timeout=120) as response:
    print(response.status)
    print(response.read().decode()[:1000])
PY
```

Passing criteria:

- Status is `200`.
- Response shape is OpenAI-compatible `chat.completion`.
- The response model is the configured Bedrock model id.

Smoke test streaming:

```bash
docker exec -i hyde-deep-agent python - <<'PY'
import json, urllib.request

payload = {
    "model": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "messages": [{"role": "user", "content": "Reply with one word: ok"}],
    "max_tokens": 32,
    "stream": True,
}
request = urllib.request.Request(
    "http://127.0.0.1:8080/v1/model-proxy/openai/chat/completions",
    data=json.dumps(payload).encode(),
    headers={"content-type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(request, timeout=120) as response:
    print(response.status)
    print(response.read(2000).decode(errors="replace"))
PY
```

Passing criteria:

- Status is `200`.
- Response is SSE with `data: {...}` chunks and `data: [DONE]`.
- No `Unexpected message received` error appears in container logs.

## Run The Exhaustive Verifier

Run the main live verification script from inside the container. Hyde internal tool routes are loopback-only, so a host-side request through the published Docker port is intentionally rejected for those calls.

```bash
docker exec -i hyde-deep-agent \
  python /app/scripts/verify_exhaustive_api_and_s3.py \
    --base-url http://127.0.0.1:8080 \
    --timeout-seconds 900 \
    --report /tmp/hyde-exhaustive-full-retest.json
```

Copy the report to the host if you want to inspect it after restarting the container:

```bash
docker cp hyde-deep-agent:/tmp/hyde-exhaustive-full-retest.json /tmp/hyde-exhaustive-full-retest.json
```

For a non-container local development run, use the same loopback namespace as the API process:

```bash
cd /home/ec2-user/hyde-deep-agent
HYDE_API_BASE_URL=http://127.0.0.1:8080 \
PYTHONPATH=src \
python3 scripts/verify_exhaustive_api_and_s3.py \
  --timeout-seconds 900 \
  --report /tmp/hyde-exhaustive-full-retest.json
```

What the verifier does:

- Calls health, liveness, status, docs-disabled, and readiness routes.
- Creates temporary skills, agents, data sources, and governance policies through the Control Plane API.
- Activates the default control plane and renders runtime configuration into OpenCode.
- Starts a real OpenCode-backed run.
- Requires a configured subagent to run.
- Calls internal tools for source manifest creation, patch proposal, governance evaluation, patch commit, artifact writing, patch listing, and graph export.
- Exercises safe control plane, runtime, session, workspace, search, model, tool, MCP, approval, and question routes.
- Correlates run-scoped API calls to S3 `api-calls` envelopes.
- Checks required S3 trajectory categories and fields.
- Checks S3 KMS encryption.
- Checks generated markers appear in trajectory/config evidence.

Extract the report summary:

```bash
python3 - <<'PY'
import json

report = json.load(open("/tmp/hyde-exhaustive-full-retest.json"))
print(json.dumps({
    "ok": report.get("ok"),
    "run_id": report.get("run_id"),
    "session_id": report.get("session_id"),
    "api_calls_exercised": report.get("api_calls_exercised"),
    "logged_api_calls_expected": report.get("logged_api_calls_expected"),
    "s3_objects": report.get("s3", {}).get("objects"),
    "category_counts": report.get("s3", {}).get("category_counts"),
    "api_envelopes": report.get("s3", {}).get("api_envelopes"),
    "internal_tool_envelopes": report.get("s3", {}).get("internal_tool_envelopes"),
    "marker_hits": report.get("s3", {}).get("marker_hits"),
    "event_types": report.get("s3", {}).get("event_types"),
}, indent=2, sort_keys=True))
PY
```

Passing criteria:

- `ok` is `true`.
- `run_id` and `session_id` are non-empty.
- `api_calls_exercised` is non-zero.
- Every expected run-correlated API call has a matching S3 `api-calls` envelope.
- `category_counts` includes `api-calls`, `runtime-events`, `model-proxy`, `sessions`, `children`, `tool-calls`, `internal-tools`, `governance`, `commits`, `artifacts`, and `manifest.json`.
- `event_types` includes `model_proxy.chat_completion`, `session.child.snapshot`, `tool_call.snapshot`, `internal_tool.*.request`, `internal_tool.*.response`, `governance.decision`, and `graph_patch.commit`.
- Marker hits are positive for the generated marker, skill, agent, data source, and policy.
- KMS samples show `ServerSideEncryption == aws:kms`.

Example known-good summary shape:

```json
{
  "ok": true,
  "api_calls_exercised": 113,
  "logged_api_calls_expected": 107,
  "s3_objects": 790,
  "category_counts": {
    "api-calls": 141,
    "artifacts": 2,
    "children": 1,
    "commits": 3,
    "governance": 2,
    "internal-tools": 30,
    "manifest.json": 1,
    "model-proxy": 12,
    "runtime-events": 526,
    "sessions": 62,
    "tool-calls": 10
  }
}
```

Set `RUN_ID` and `SESSION_ID` for follow-up checks:

```bash
export RUN_ID=$(python3 - <<'PY'
import json
print(json.load(open("/tmp/hyde-exhaustive-full-retest.json"))["run_id"])
PY
)

export SESSION_ID=$(python3 - <<'PY'
import json
print(json.load(open("/tmp/hyde-exhaustive-full-retest.json"))["session_id"])
PY
)

echo "$RUN_ID"
echo "$SESSION_ID"
```

## Verify OpenCode Runtime And Control Plane Rendering

Inspect the active control plane, rendered runtime config, runtime agents, and session children:

```bash
docker exec hyde-deep-agent curl -s http://127.0.0.1:8080/v1/control-planes/default | python3 -m json.tool | sed -n '1,160p'
docker exec hyde-deep-agent curl -s -X POST http://127.0.0.1:8080/v1/control-planes/default:render-runtime | python3 -m json.tool | sed -n '1,220p'
docker exec hyde-deep-agent curl -s http://127.0.0.1:8080/v1/runtimes/default/config | python3 -m json.tool | sed -n '1,260p'
docker exec hyde-deep-agent curl -s http://127.0.0.1:8080/v1/runtimes/default/agents | python3 -m json.tool | sed -n '1,260p'
docker exec -e SESSION_ID="$SESSION_ID" hyde-deep-agent sh -c 'curl -s "http://127.0.0.1:8080/v1/sessions/$SESSION_ID/children"' | python3 -m json.tool
```

Passing criteria:

- Rendered OpenCode config uses provider `hyde-bedrock-proxy`.
- Rendered model values use `hyde-bedrock-proxy/<bedrock-model-id>`.
- The provider base URL is `http://127.0.0.1:8080/v1/model-proxy/openai`.
- No runtime provider config requires direct `amazon-bedrock` credentials.
- Default orchestrator and configured subagents exist in runtime agents.
- The verifier-created subagent exists in runtime config and S3 evidence.
- The session has at least one child session.
- Child session agent matches a configured subagent, such as `hyde-exhaustive-agent-*`.
- Runtime permission profile does not render shell tools such as `bash`; durable graph writes still go through Hyde internal tools and governance.

Inspect parent and child messages:

```bash
docker exec -e SESSION_ID="$SESSION_ID" hyde-deep-agent sh -c 'curl -s "http://127.0.0.1:8080/v1/sessions/$SESSION_ID/messages?limit=50"' | python3 -m json.tool | sed -n '1,260p'
```

Passing criteria:

- Parent session messages show the OpenCode run contract.
- Tool calls include OpenCode `task` delegation and Hyde internal tool calls.
- Child session contains the configured marker from the verifier.

## Verify S3 Trajectory Evidence

Inspect all trajectory categories for the run:

```bash
docker exec -e RUN_ID="$RUN_ID" -i hyde-deep-agent python - <<'PY'
import boto3, json, os
from collections import Counter
from hyde_deep_agent.config import get_settings

run_id = os.environ["RUN_ID"]
settings = get_settings()
s3 = boto3.client("s3", region_name=settings.aws_region)
prefix = f"{settings.s3_base_prefix}/tenants/{settings.tenant_id}/runs/{run_id}/trajectory/"

keys = []
token = None
while True:
    kwargs = {"Bucket": settings.s3_bucket, "Prefix": prefix}
    if token:
        kwargs["ContinuationToken"] = token
    page = s3.list_objects_v2(**kwargs)
    keys.extend(item["Key"] for item in page.get("Contents", []))
    if not page.get("IsTruncated"):
        break
    token = page["NextContinuationToken"]

categories = Counter(key[len(prefix):].split("/", 1)[0] for key in keys)
event_types = Counter()
samples = []

for key in keys:
    rel = key[len(prefix):]
    if rel == "manifest.json":
        continue
    data = json.loads(s3.get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read())
    event_types[data.get("event_type")] += 1
    if (
        rel.startswith("model-proxy/")
        or rel.startswith("children/")
        or rel.startswith("tool-calls/")
        or data.get("event_type") in {"governance.decision", "graph_patch.commit"}
    ):
        samples.append({
            "rel": rel,
            "event_type": data.get("event_type"),
            "source": data.get("source"),
            "status_code": data.get("status_code"),
            "redaction_state": data.get("redaction_state"),
            "has_request": data.get("request") is not None,
            "has_response": data.get("response") is not None,
            "has_error": data.get("error") is not None,
        })

print(json.dumps({
    "prefix": prefix,
    "objects": len(keys),
    "categories": dict(categories),
    "event_types": dict(event_types),
    "samples": samples[:40],
}, indent=2, default=str))
PY
```

Passing criteria:

- The prefix includes `tenants/<tenant-id>/runs/<run-id>/trajectory/`.
- `model-proxy` category exists and contains request/response/error envelopes for Bedrock calls.
- `children` category exists and includes a child session snapshot.
- `tool-calls` category exists and includes OpenCode tool snapshots.
- `internal-tools` includes request and response envelopes for every Hyde internal tool.
- `governance` includes governance decisions.
- `commits` includes graph patch commit records.
- Every non-manifest envelope has `observed_at`, `trace_id`, `span_id`, `payload_sha256`, `previous_sha256`, and `canonical_json_sha256`.

Check KMS encryption:

```bash
docker exec -e RUN_ID="$RUN_ID" -i hyde-deep-agent python - <<'PY'
import boto3, os
from hyde_deep_agent.config import get_settings

run_id = os.environ["RUN_ID"]
settings = get_settings()
s3 = boto3.client("s3", region_name=settings.aws_region)
prefix = f"{settings.s3_base_prefix}/tenants/{settings.tenant_id}/runs/{run_id}/trajectory/"
page = s3.list_objects_v2(Bucket=settings.s3_bucket, Prefix=prefix)
for item in page.get("Contents", [])[:50]:
    head = s3.head_object(Bucket=settings.s3_bucket, Key=item["Key"])
    if head.get("ServerSideEncryption") != "aws:kms":
        raise SystemExit(f"not KMS encrypted: {item['Key']}")
print("first 50 trajectory objects are KMS encrypted")
PY
```

## Verify RDS Context Graph Persistence

The exhaustive verifier exercises dry-run and safe tool flows. For a direct data-derived RDS proof, commit one explicit non-dry-run patch based on the source manifest.

```bash
docker exec -i hyde-deep-agent python - <<'PY'
import json, httpx

with httpx.Client(base_url="http://127.0.0.1:8080", timeout=120) as client:
    created = client.post(
        "/v1/runs",
        json={"prompt": "RDS context graph proof helper run.", "dry_run": False, "limit": 1},
    ).json()
    run_id = created["runId"]
    headers = {"x-hyde-run-id": run_id}
    manifest = client.post(
        "/v1/internal/tools/source-manifest:create",
        headers=headers,
        json={"run_id": run_id, "limit": 1},
    ).json()["manifest"]

    first_file = manifest["files"][0]
    rel = first_file["relative_path"]
    patch = {
        "run_id": run_id,
        "scout_name": "data-context-graph-verifier",
        "nodes": [{
            "type": "dataset_file",
            "canonical_key": f"dataset-file:{rel}",
            "display_name": f"Data file {rel}",
            "attributes": {
                "data_root": "/home/ec2-user/data",
                "relative_path": rel,
                "size_bytes": first_file["size_bytes"],
                "media_type": first_file["media_type"],
                "scout_type": first_file["scout_type"],
            },
            "policy_tags": ["AIGOV"],
            "source_uri": f"file:///home/ec2-user/data/{rel}",
            "source_hash": first_file["sha256"],
        }],
        "edges": [],
        "policy_entries": [{
            "id": "data-source-policy-" + rel.replace("/", "-").replace(".", "-"),
            "category": "AIGOV",
            "source_uri": f"file:///home/ec2-user/data/{rel}",
            "source_hash": first_file["sha256"],
            "effect": "allow",
        }],
        "proposed_tags": ["data-derived-context-graph"],
        "source_refs": [f"file:///home/ec2-user/data/{rel}"],
    }

    proposed = client.post("/v1/internal/tools/graph-patches:propose", headers=headers, json=patch).json()
    patch_id = proposed["patch_id"]
    decision = client.post(
        "/v1/internal/tools/governance:evaluate",
        headers=headers,
        json={"run_id": run_id, "patch_id": patch_id},
    ).json()
    commit = client.post(
        "/v1/internal/tools/graph-patches:commit",
        headers=headers,
        json={"run_id": run_id, "patch_id": patch_id},
    ).json()
    export = client.post("/v1/internal/tools/graph:export", headers=headers, json={"run_id": run_id}).json()

result = {
    "run_id": run_id,
    "manifest_file": first_file,
    "patch_id": patch_id,
    "decision": decision["decision"],
    "commit": commit,
    "export_uri": export["export"].get("s3_uri"),
}
open("/tmp/hyde-rds-proof.json", "w", encoding="utf-8").write(json.dumps(result, default=str))
print(json.dumps(result, indent=2, default=str))
PY
```

Passing criteria:

- Manifest file comes from `/home/ec2-user/data`.
- Governance decision is `allow`.
- Commit returns `dry_run=false`.
- Commit counts include at least `nodes=1` and `policies=1`.
- Proposed patch, sanitized patch, artifact, and graph backup S3 URIs are present.

Query RDS through the application DB client:

```bash
docker exec -i hyde-deep-agent python - <<'PY'
import json, os
from psycopg.rows import dict_row
from hyde_deep_agent.db import ContextGraphDb

run_id = json.load(open("/tmp/hyde-rds-proof.json"))["run_id"]
db = ContextGraphDb()

with db.connect() as conn:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT entity_type, canonical_key, display_name, source_uri, source_hash,
                   trace_ref, policy_tags, attributes
            FROM entities
            WHERE tenant_id = %s AND trace_ref = %s
            ORDER BY updated_at DESC
            LIMIT 20
            """,
            (db.settings.tenant_id, run_id),
        )
        entities = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT source_uri, source_hash, excerpt, agent_run_id
            FROM citations
            WHERE tenant_id = %s AND agent_run_id = %s
            LIMIT 20
            """,
            (db.settings.tenant_id, run_id),
        )
        citations = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT policy_key, category, source_uri, source_hash, attributes
            FROM policy_entries
            WHERE tenant_id = %s AND source_uri LIKE 'file:///home/ec2-user/data/%%'
            ORDER BY policy_key
            LIMIT 20
            """,
            (db.settings.tenant_id,),
        )
        policies = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT action, target_type, target_id, after
            FROM audit_log
            WHERE tenant_id = %s AND target_type = 'graph_patch'
            ORDER BY id DESC
            LIMIT 20
            """,
            (db.settings.tenant_id,),
        )
        audit = [dict(row) for row in cur.fetchall()]

print(json.dumps({
    "counts": db.counts(),
    "entities_for_run": entities,
    "citations_for_run": citations,
    "data_policies": policies,
    "recent_graph_patch_audit": audit,
}, indent=2, default=str))
PY
```

Passing criteria:

- `entities_for_run` includes a data-derived `dataset_file` entity.
- Entity `source_uri` starts with `file:///home/ec2-user/data/`.
- Entity `source_hash` matches the manifest SHA256.
- Entity `trace_ref` equals `RUN_ID`.
- Entity attributes include `relative_path`, `media_type`, `scout_type`, and `size_bytes`.
- `citations_for_run` references the same data source and run.
- `data_policies` includes a policy entry sourced from `/home/ec2-user/data`.
- `audit_log` includes graph patch audit rows.

Verify RDS remains context-graph scoped:

```bash
docker exec -i hyde-deep-agent python - <<'PY'
from psycopg.rows import dict_row
from hyde_deep_agent.db import ContextGraphDb

db = ContextGraphDb()
with db.connect() as conn:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
            ORDER BY table_name
        """)
        print([row["table_name"] for row in cur.fetchall()])
PY
```

Expected context graph tables include:

```text
tenants, entities, relations, citations, audit_log, policy_entries, policy_conflicts
```

Detailed runtime messages, tool calls, model proxy calls, and API trajectories should be in S3, not RDS.

## Verify Governance Gates

The data-derived patch above verifies the safe `allow` path. Also test a blocked sensitive patch:

```bash
docker exec -i hyde-deep-agent python - <<'PY'
import json, httpx

with httpx.Client(base_url="http://127.0.0.1:8080", timeout=120) as client:
    created = client.post(
        "/v1/runs",
        json={"prompt": "Governance block proof helper run.", "dry_run": False, "limit": 1},
    ).json()
    run_id = created["runId"]
    headers = {"x-hyde-run-id": run_id}
    patch = {
        "run_id": run_id,
        "scout_name": "governance-block-verifier",
        "nodes": [{
            "type": "secret",
            "canonical_key": "secret:AKIAABCDEFGHIJKLMNOP",
            "display_name": "Card 4111111111111111",
            "attributes": {
                "email": "person@example.com",
                "secret": "AKIAABCDEFGHIJKLMNOP",
                "card": "4111111111111111",
            },
            "policy_tags": [],
            "source_uri": "file:///home/ec2-user/data/x.json",
        }],
        "edges": [],
        "policy_entries": [],
        "proposed_tags": [],
        "source_refs": ["file:///home/ec2-user/data/x.json"],
    }
    commit = client.post("/v1/internal/tools/graph-patches:commit", headers=headers, json=patch).json()

print(json.dumps({"run_id": run_id, "commit": commit}, indent=2, default=str))
PY
```

Passing criteria:

- `commit.action == "block"`.
- Commit action is blocked.
- Commit counts do not add graph nodes.
- S3 contains proposed and sanitized/blocked evidence.
- Governance and commit trajectory envelopes show the blocked/redacted state.

## Verify Data Root Protections

The scanner must only scan allowed data roots and must reject symlink escapes or arbitrary absolute paths. Unit tests cover the edge cases; run them explicitly if needed:

```bash
docker run --rm --platform linux/amd64 \
  -v /home/ec2-user/hyde-deep-agent/tests:/app/tests:ro \
  -v /home/ec2-user/hyde-deep-agent/Dockerfile:/app/Dockerfile:ro \
  -v /home/ec2-user/hyde-deep-agent/docker:/app/docker:ro \
  hyde-deep-agent:linux-amd64 \
  python -m unittest tests.test_scanner_hardening tests.test_tenant_s3_config_hardening -v
```

Manually verify the API rejects a local data source outside the allowed root:

```bash
docker exec -i hyde-deep-agent curl -sS -X POST http://127.0.0.1:8080/v1/data-sources \
  -H 'content-type: application/json' \
  -d '{
    "metadata": {"id": "bad-root", "name": "bad-root"},
    "spec": {"name": "bad-root", "type": "local", "root": "/etc", "access_mode": "readonly", "enabled": true}
  }' | python3 -m json.tool
```

Passing criteria:

- Request fails with a 4xx response.
- No data source with `/etc` is activated.

## Verify Route Surface

List current HTTP routes:

```bash
docker exec -i hyde-deep-agent python - <<'PY'
from hyde_deep_agent.api import app

routes = []
for route in app.routes:
    path = getattr(route, "path", "")
    methods = sorted(getattr(route, "methods", []) or [])
    methods = [method for method in methods if method not in {"HEAD", "OPTIONS"}]
    if path and methods:
        routes.append({"path": path, "methods": methods})

print({"http_route_count": len(routes)})
for route in routes:
    print(route)
PY
```

Passing criteria:

- Control plane routes exist for control planes, agents, skills, data sources, policies, runs, sessions, runtime, workspace, search, providers/models/tools/MCP/resources, approvals, questions, graph export, internal tools, and model proxy.
- Public OpenAPI docs are not exposed by default in this deployment:

```bash
curl -sS -o /tmp/openapi-check.json -w '%{http_code}\n' http://127.0.0.1:8080/openapi.json
curl -sS -o /tmp/docs-check.html -w '%{http_code}\n' http://127.0.0.1:8080/docs
curl -sS -o /tmp/redoc-check.html -w '%{http_code}\n' http://127.0.0.1:8080/redoc
```

Expected status code is `404` for each docs route.

## Verify Logs Are Clean

Scan recent container logs:

```bash
docker logs --since 20m hyde-deep-agent > /tmp/hyde-retest-container.log
python3 - <<'PY'
from pathlib import Path

text = Path("/tmp/hyde-retest-container.log").read_text(errors="replace")
needles = [
    "AWS SigV4",
    "Unexpected message received",
    "Traceback",
    "ERROR",
    "ParamValidationError",
]
print({needle: text.count(needle) for needle in needles})
PY
```

Passing criteria:

```text
AWS SigV4: 0
Unexpected message received: 0
Traceback: 0
ERROR: 0
ParamValidationError: 0
```

If unrelated historical logs are present in the last 20 minutes, narrow the window to the current run.

## Troubleshooting

### Missing `model-proxy` Trajectory Category

Meaning:

- OpenCode did not call the Hyde loopback model proxy, or model-proxy routes were not correlated to the run.

Check:

```bash
docker exec hyde-deep-agent curl -s http://127.0.0.1:8080/v1/runtimes/default/config | python3 -m json.tool | sed -n '1,220p'
docker logs --since 10m hyde-deep-agent | python3 -c 'import sys; [print(line, end="") for line in sys.stdin if "model-proxy" in line]'
```

Expected:

- Runtime config provider is `hyde-bedrock-proxy`.
- Provider `baseURL` is `http://127.0.0.1:8080/v1/model-proxy/openai`.

### Missing `children` Trajectory Category

Meaning:

- OpenCode did not successfully create a child subagent session.

Check:

```bash
docker exec -e SESSION_ID="$SESSION_ID" hyde-deep-agent sh -c 'curl -s "http://127.0.0.1:8080/v1/sessions/$SESSION_ID/children"' | python3 -m json.tool
docker exec -e SESSION_ID="$SESSION_ID" hyde-deep-agent sh -c 'curl -s "http://127.0.0.1:8080/v1/sessions/$SESSION_ID/messages?limit=50"' | python3 -m json.tool | sed -n '1,260p'
```

Expected:

- At least one child session exists.
- Parent messages include a `task` tool call.

### Bedrock Rejects Unknown Fields

Symptom:

```text
Extra inputs are not permitted
```

Meaning:

- A non-model agent option leaked into the Bedrock request.

Expected current behavior:

- The model proxy allowlists OpenAI chat completion fields before calling LiteLLM.
- Control-plane agent `options` can exist in OpenCode config but should not be forwarded to Bedrock.

### ASGI Streaming Error

Symptom:

```text
Unexpected message received: http.request
```

Meaning:

- Generic API logging middleware interfered with a streaming route.

Expected current behavior:

- Model-proxy routes are logged by the model-proxy handler, not the generic API middleware.
- SSE routes should open and close without ASGI receive errors.

### S3 Prefix Looks Empty

Use the tenant-scoped run prefix:

```text
hyde-deep-agent/tenants/<tenant-id>/runs/<run-id>/trajectory/
```

Do not look under the old non-tenant run prefix.

### RDS Has No Data-Derived Rows

Meaning:

- The run may have been dry-run only.

Fix:

- Run the explicit non-dry-run data-derived patch flow in this guide.
- Confirm commit counts include at least one node and one policy.

## Final Acceptance Checklist

Mark the E2E test complete only when all items are true:

- [ ] Image builds as `linux/amd64`.
- [ ] Unit tests pass.
- [ ] Live API health passes.
- [ ] OpenCode subprocess is running.
- [ ] OpenCode subprocess has no AWS access key, AWS secret key, AWS session token, Hyde token, or runtime password.
- [ ] Model proxy rejects host access with `403`.
- [ ] Model proxy allows in-container loopback access with `200`.
- [ ] Direct non-stream Bedrock smoke test through Hyde proxy succeeds.
- [ ] Direct streaming Bedrock smoke test through Hyde proxy succeeds.
- [ ] Exhaustive verifier passes with `ok=true`.
- [ ] Run status is `succeeded`.
- [ ] Run progress has `execution_mode="opencode"`.
- [ ] At least one OpenCode child subagent session exists.
- [ ] Runtime config is fully rendered from Control Plane resources.
- [ ] Runtime config uses `hyde-bedrock-proxy`, not direct Bedrock credentials.
- [ ] S3 trajectory categories include `api-calls`, `runtime-events`, `model-proxy`, `sessions`, `children`, `tool-calls`, `internal-tools`, `governance`, `commits`, `artifacts`, and `manifest.json`.
- [ ] S3 trajectory envelopes include timestamps, IDs, payload hashes, request/response/error fields, and redaction state.
- [ ] S3 trajectory and artifact samples are KMS encrypted.
- [ ] RDS contains data-derived context graph rows after a non-dry-run commit.
- [ ] RDS stores context graph data only, not detailed runtime trajectories.
- [ ] Governance allow path commits a safe graph patch.
- [ ] Governance block path blocks sensitive data and records sanitized evidence.
- [ ] Recent logs are free of Bedrock auth, ASGI streaming, traceback, and S3 parameter errors.

## Result Report Template

```text
Image:
- tag:
- build command:
- unit test result:

Live stack:
- container id:
- health response:
- OpenCode process env check:
- model proxy host status:
- model proxy loopback status:
- Bedrock smoke result:

Exhaustive verifier:
- report path:
- run_id:
- session_id:
- api_calls_exercised:
- logged_api_calls_expected:
- s3_object_count:
- trajectory_category_counts:
- model_proxy_events:
- internal_tool_envelopes:
- marker_hits:

OpenCode:
- execution_mode:
- runtime provider:
- child_session_count:
- child agents:
- tool calls observed:

S3:
- run trajectory prefix:
- KMS sample result:
- graph backup uri:
- proposed patch uri:
- sanitized patch uri:

RDS:
- counts:
- data-derived entity canonical_key:
- data-derived source_uri:
- data-derived source_hash:
- policy entries:
- citations:
- audit rows:

Governance:
- allow patch id:
- allow decision:
- allow commit counts:
- block patch id:
- block decision:
- block commit counts:

Log scan:
- AWS SigV4 count:
- Unexpected message count:
- Traceback count:
- ERROR count:
- ParamValidationError count:

Residual caveats:
- skipped destructive/admin/session mutation routes:
- any environment-specific notes:
```
