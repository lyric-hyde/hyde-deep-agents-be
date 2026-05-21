from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from pydantic import BaseModel

from hyde_deep_agent.aws_clients import AwsClients, get_aws_clients
from hyde_deep_agent.config import Settings, get_settings


SAFE_KEY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return str(value)


def _clean_prefix(prefix: str) -> str:
    value = prefix.strip("/")
    if not value:
        return ""
    for segment in value.split("/"):
        _clean_segment(segment)
    return value


def _clean_segment(part: str) -> str:
    value = str(part).strip("/")
    if (
        not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or not SAFE_KEY_SEGMENT_RE.match(value)
    ):
        raise ValueError("unsafe S3 key segment: %r" % part)
    return value


class S3Store:
    def __init__(self, settings: Optional[Settings] = None, aws: Optional[AwsClients] = None) -> None:
        self.settings = settings or get_settings()
        self.aws = aws or get_aws_clients()

    def key(self, *parts: str) -> str:
        clean = [_clean_prefix(self.settings.s3_base_prefix)]
        clean.extend(_clean_segment(part) for part in parts if part)
        return "/".join(part for part in clean if part)

    def uri(self, key: str) -> str:
        return "s3://%s/%s" % (self.settings.s3_bucket, key)

    def put_json(self, key: str, payload: Any) -> str:
        body = json.dumps(payload, default=_json_default, indent=2).encode("utf-8")
        self.aws.s3.put_object(
            Bucket=self.settings.s3_bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
            ServerSideEncryption="aws:kms",
        )
        return self.uri(key)

    def read_json(self, key: str) -> Any:
        response = self.aws.s3.get_object(Bucket=self.settings.s3_bucket, Key=key)
        body = response["Body"].read()
        return json.loads(body.decode("utf-8"))

    def list_keys(self, prefix: str) -> List[str]:
        keys: List[str] = []
        paginator = self.aws.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.settings.s3_bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                key = item.get("Key")
                if key:
                    keys.append(key)
        return sorted(keys)

    def put_text(self, key: str, text: str, content_type: str = "text/plain") -> str:
        self.aws.s3.put_object(
            Bucket=self.settings.s3_bucket,
            Key=key,
            Body=text.encode("utf-8"),
            ContentType=content_type,
            ServerSideEncryption="aws:kms",
        )
        return self.uri(key)

    def append_jsonl(self, key: str, rows: Iterable[Any]) -> str:
        body = "".join(json.dumps(row, default=_json_default) + "\n" for row in rows)
        return self.put_text(key, body, "application/x-ndjson")

    def run_index_prefix(self) -> str:
        return self.key("tenants", self.settings.tenant_id, "runs")

    def run_key(self, run_id: str, *parts: str) -> str:
        return self.key("tenants", self.settings.tenant_id, "runs", run_id, *parts)

    def write_run_index(self, run_id: str, payload: Dict[str, Any]) -> str:
        payload = dict(payload)
        payload.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
        return self.put_json(self.run_key(run_id, "index.json"), payload)

    def write_run_event(self, run_id: str, sequence: int, payload: Any) -> str:
        return self.put_json(self.run_key(run_id, "events", "%06d.json" % sequence), payload)

    def read_run_events(self, run_id: str, after: Optional[int] = None) -> List[Any]:
        events: List[Any] = []
        for key in self.list_keys(self.run_key(run_id, "events")):
            try:
                event = self.read_json(key)
            except Exception:
                continue
            sequence = int(event.get("sequence") or 0) if isinstance(event, dict) else 0
            if after is None or sequence > after:
                events.append(event)
        return sorted(events, key=lambda row: int(row.get("sequence", 0)) if isinstance(row, dict) else 0)

    def write_proposed_patch(self, run_id: str, patch_id: str, payload: Any) -> str:
        return self.put_json(self.run_key(run_id, "patches", "proposed", "%s.json" % patch_id), payload)

    def write_sanitized_patch(self, run_id: str, patch_id: str, payload: Any) -> str:
        return self.put_json(self.run_key(run_id, "patches", "sanitized", "%s.json" % patch_id), payload)

    def write_graph_backup(self, tenant_id: str, export_id: str, payload: Any) -> str:
        return self.put_json(self.key("graph-backups", tenant_id, "%s.json" % export_id), payload)

    def write_trajectory_manifest(self, run_id: str, payload: Any) -> str:
        return self.put_json(self.run_key(run_id, "trajectory", "manifest.json"), payload)

    def write_trajectory_object(self, run_id: str, *parts: str, payload: Any) -> str:
        return self.put_json(self.run_key(run_id, "trajectory", *parts), payload)

    def list_run_trajectory(self, run_id: str) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        prefix = self.run_key(run_id, "trajectory")
        for key in self.list_keys(prefix):
            result.append(
                {
                    "key": key,
                    "uri": self.uri(key),
                    "relative_key": key[len(prefix) :].lstrip("/"),
                }
            )
        return result

    def read_run_trajectory_category(self, run_id: str, *parts: str) -> List[Any]:
        rows: List[Any] = []
        for key in self.list_keys(self.run_key(run_id, "trajectory", *parts)):
            if not key.endswith(".json"):
                continue
            try:
                rows.append(self.read_json(key))
            except Exception:
                continue
        return rows
