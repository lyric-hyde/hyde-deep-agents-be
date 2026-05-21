from __future__ import annotations

import argparse
import json
from typing import Any

import uvicorn
from tqdm import tqdm

from hyde_deep_agent.aws_clients import get_aws_clients
from hyde_deep_agent.bedrock import smoke_test
from hyde_deep_agent.config import get_settings
from hyde_deep_agent.data_sources import first_local_root
from hyde_deep_agent.db import ContextGraphDb
from hyde_deep_agent.export import export_graph_to_s3
from hyde_deep_agent.orchestrator import HydeOrchestrator
from hyde_deep_agent.opencode_runtime import RuntimeManager
from hyde_deep_agent.scanner import scan_data_root
from hyde_deep_agent.s3_store import S3Store
from hyde_deep_agent.store import store
from hyde_deep_agent.trajectory import TrajectoryRecorder
from hyde_deep_agent.api_models import RunCreateRequest


def print_json(payload: Any) -> None:
    print(json.dumps(payload, default=str, indent=2))


def cmd_bootstrap(args: argparse.Namespace) -> None:
    settings = get_settings()
    aws = get_aws_clients()
    db_result = ContextGraphDb(settings, aws).bootstrap()
    result = {
        "aws_identity": aws.identity(),
        "s3": aws.check_s3_bucket(),
        "db": db_result,
    }
    if args.bedrock_smoke_test:
        result["bedrock"] = smoke_test()
    print_json(result)


def cmd_scan(args: argparse.Namespace) -> None:
    control_plane = store.get_control_plane(args.control_plane_id)
    data_root = args.data_root or first_local_root(control_plane)
    manifest = scan_data_root(data_root, args.limit)
    print_json(manifest.model_dump(mode="json"))


def cmd_run(args: argparse.Namespace) -> None:
    request = RunCreateRequest(
        control_plane_id=args.control_plane_id,
        limit=args.limit,
        max_workers=args.max_workers,
        dry_run=args.dry_run,
    )
    run = HydeOrchestrator().run(request, store.get_control_plane(args.control_plane_id))
    print_json(run.model_dump(mode="json"))


def cmd_export(args: argparse.Namespace) -> None:
    print_json(export_graph_to_s3().model_dump(mode="json"))


def cmd_backfill_trajectories(args: argparse.Namespace) -> None:
    settings = get_settings()
    s3 = S3Store(settings)
    run_ids = []
    for key in s3.list_keys(s3.key("runs")):
        parts = key.split("/")
        if len(parts) >= 3 and parts[-1] == "index.json":
            run_ids.append(parts[-2])
    if args.limit:
        run_ids = run_ids[: args.limit]
    runtime = RuntimeManager(settings).get_instance("default")
    result = {"processed": 0, "snapshotted": 0, "partial": 0, "runs": []}
    for run_id in tqdm(run_ids, desc="backfill trajectories"):
        index = {}
        try:
            index = s3.read_json(s3.run_key(run_id, "index.json"))
        except Exception:
            pass
        session_id = index.get("session_id") or index.get("sessionId")
        recorder = TrajectoryRecorder(run_id, control_plane=store.get_control_plane("default"), settings=settings, s3=s3)
        row = {"run_id": run_id, "session_id": session_id, "trajectory_completeness": "partial"}
        if args.snapshot_runtime and runtime and runtime.status == "running" and session_id:
            try:
                recorder.snapshot_runtime_session(
                    base_url=runtime.url,
                    password=settings.runtime_password,
                    session_id=session_id,
                    include_children=True,
                )
                row["trajectory_completeness"] = "best_effort_backfilled"
                result["snapshotted"] += 1
            except Exception as exc:
                row["partial_reason"] = "%s: %s" % (type(exc).__name__, exc)
                result["partial"] += 1
        else:
            row["partial_reason"] = "runtime session unavailable"
            result["partial"] += 1
        s3.write_trajectory_manifest(
            run_id,
            {
                "run_id": run_id,
                "trajectory_completeness": row["trajectory_completeness"],
                "partial_reason": row.get("partial_reason"),
                "s3_prefix": s3.uri(s3.run_key(run_id, "trajectory")),
            },
        )
        result["processed"] += 1
        result["runs"].append(row)
    print_json(result)


def cmd_serve_api(args: argparse.Namespace) -> None:
    uvicorn.run(
        "hyde_deep_agent.api:app",
        host=args.host,
        port=args.port,
        reload=False,
        log_level="info",
    )


def build_parser() -> argparse.ArgumentParser:
    settings = get_settings()
    parser = argparse.ArgumentParser(prog="hyde-deep-agent")
    sub = parser.add_subparsers(dest="command", required=True)

    bootstrap = sub.add_parser("bootstrap")
    bootstrap.add_argument("--bedrock-smoke-test", action="store_true")
    bootstrap.set_defaults(func=cmd_bootstrap)

    scan = sub.add_parser("scan")
    scan.add_argument("--control-plane-id", default="default")
    scan.add_argument("--data-root")
    scan.add_argument("--limit", type=int)
    scan.set_defaults(func=cmd_scan)

    run = sub.add_parser("run")
    run.add_argument("--control-plane-id", default="default")
    run.add_argument("--limit", type=int)
    run.add_argument("--max-workers", type=int, default=settings.max_workers)
    run.add_argument("--dry-run", action="store_true")
    run.set_defaults(func=cmd_run)

    export = sub.add_parser("export")
    export.set_defaults(func=cmd_export)

    backfill = sub.add_parser("backfill-trajectories")
    backfill.add_argument("--limit", type=int)
    backfill.add_argument("--snapshot-runtime", action="store_true")
    backfill.set_defaults(func=cmd_backfill_trajectories)

    serve = sub.add_parser("serve-api")
    serve.add_argument("--host", default=settings.api_host)
    serve.add_argument("--port", type=int, default=settings.api_port)
    serve.set_defaults(func=cmd_serve_api)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)
