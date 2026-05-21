# Hyde Deep Agent

Hyde Deep Agent is an EC2-native control plane for configuring and running a Hyde/Fiserv context-graph agent mesh. It exposes a private FastAPI control plane, renders an OpenCode runtime workspace, lets agents/subagents inspect configured data sources directly, gates every durable graph write through Governance, stores the Context Graph in RDS Postgres, and stores full run trajectories/logs in S3.

## Confirmed PoC Defaults

- AWS region: `us-east-1`
- S3 bucket: set `HYDE_DEEP_AGENT_S3_BUCKET`
- RDS secret: set `HYDE_DEEP_AGENT_RDS_SECRET_ID`
- Bedrock model: `us.anthropic.claude-sonnet-4-5-20250929-v1:0`
- Initial local data source: `/home/ec2-user/data`

AWS credentials are resolved from the EC2 instance role. Do not bake static keys into the image.

## Local Commands

```bash
python -m hyde_deep_agent bootstrap --bedrock-smoke-test
python -m hyde_deep_agent serve-api --host 0.0.0.0 --port 8080
python -m hyde_deep_agent scan --limit 50
python -m hyde_deep_agent run --limit 50
python -m hyde_deep_agent export
python -m hyde_deep_agent backfill-trajectories --snapshot-runtime
```

The API is intended to be exposed only inside a private subnet. It does not require application-layer bearer tokens.

```bash
curl http://127.0.0.1:8080/v1/status
```

## Control Plane Examples

Validate and render the active runtime config:

```bash
curl -X POST http://127.0.0.1:8080/v1/control-planes/default:validate
curl -X POST http://127.0.0.1:8080/v1/control-planes/default:render-runtime
```

Change the default local data root through the API:

```bash
curl -X PATCH http://127.0.0.1:8080/v1/data-sources/default-local \
  -H 'content-type: application/json' \
  -d '{"spec":{"root":"/home/ec2-user/data"}}'
```

Start a run:

```bash
curl -X POST http://127.0.0.1:8080/v1/runs \
  -H 'content-type: application/json' \
  -d '{"control_plane_id":"default","limit":50}'
```

Stream run events:

```bash
curl -N http://127.0.0.1:8080/v1/runs/<run-id>/events
```

## Runtime API Surface

Public route names intentionally avoid the underlying runtime vendor name. Use:

- `/v1/runtimes/*` for runtime lifecycle, config, tools, agents, MCP, resources, health, and event streams.
- `/v1/sessions/*` for live session rendering and input.
- `/v1/runs/*` for Hyde run lifecycle, durable S3 logs, patches, messages, todos, diffs, and trajectory objects.
- `/v1/workspace/*` and `/v1/search/*` for read-only workspace rendering.
- `/v1/approvals` and `/v1/questions` for gates surfaced from runtime permission/question prompts.

The default runtime permission profile is `yolo`, which renders allow-all runtime tool permissions for PoC speed. Durable storage is still protected by the Hyde Governance Gate.

Hyde runs use `execution_mode="opencode"`. The backend no longer invokes deterministic Python scouts to generate graph patches; OpenCode agents/subagents explore data and call governed Hyde internal tools for manifests, patch proposals, governance, commits, artifact writes, and graph export.

## Docker

Build:

```bash
docker build -t hyde-deep-agent:latest .
```

Run on the EC2 instance. Mount data sources read-only and use a separate writable workspace for execution state:

```bash
docker run --rm -p 8080:8080 \
  -v /home/ec2-user/data:/home/ec2-user/data:ro \
  -v /opt/asr-docker-dev:/opt/asr-docker-dev:ro \
  -v hyde-deep-agent-workspace:/workspace \
  hyde-deep-agent:latest
```

## End-To-End Testing

For the full reviewer workflow covering both implementation plans, OpenCode subagents, lossless S3 trajectories, Governance Gate behavior, and RDS context graph evidence, see [`docs/end_to_end_testing.md`](docs/end_to_end_testing.md).

## S3 Layout

The app writes under:

Set `HYDE_DEEP_AGENT_S3_BUCKET`; objects are written under the configured prefix.

Important prefixes:

- `tenants/<tenant-id>/runs/<run-id>/manifest.json`
- `tenants/<tenant-id>/runs/<run-id>/patches/proposed/*.json`
- `tenants/<tenant-id>/runs/<run-id>/patches/sanitized/*.json`
- `tenants/<tenant-id>/runs/<run-id>/index.json`
- `tenants/<tenant-id>/runs/<run-id>/control-plane.json`
- `tenants/<tenant-id>/runs/<run-id>/runtime-config.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/api-calls/*.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/runtime-events/*.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/sessions/**/*.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/tool-calls/*.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/internal-tools/*.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/governance/*.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/commits/*.json`
- `tenants/<tenant-id>/runs/<run-id>/trajectory/manifest.json`
- `graph-backups/<tenant-id>/*.json`

## RDS

`bootstrap` fetches the app database secret from Secrets Manager and creates idempotent tables for the context graph only:

- Context graph: `tenants`, `entities`, `relations`, `citations`, `audit_log`, `policy_entries`, `policy_conflicts`

The app sets `app.tenant_id` on connections when supported and stores `tenant_id` explicitly on graph rows. Detailed run logs, runtime messages, tool calls, API envelopes, tokens/cost metadata, and trajectories are not written to RDS; they live under the S3 run prefix.
