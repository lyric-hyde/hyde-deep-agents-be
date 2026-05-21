from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from uuid import uuid4

from pydantic import BaseModel, Field


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class SourceFile(BaseModel):
    path: str
    relative_path: str
    size_bytes: int
    sha256: str
    media_type: str
    scout_type: str
    modified_at: Optional[datetime] = None


class SourceManifest(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    data_root: str
    files: List[SourceFile] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=now_utc)

    def by_scout(self, scout_type: str) -> List[SourceFile]:
        return [item for item in self.files if item.scout_type == scout_type]


class LogRecord(BaseModel):
    timestamp: datetime = Field(default_factory=now_utc)
    level: str = "info"
    event: str
    run_id: Optional[str] = None
    agent: Optional[str] = None
    fields: Dict[str, Any] = Field(default_factory=dict)


class ExportResult(BaseModel):
    tenant_id: str
    s3_uri: str
    entity_count: int = 0
    relation_count: int = 0
    exported_at: datetime = Field(default_factory=now_utc)


class DbSecret(BaseModel):
    username: str
    password: str
    host: str
    port: int = 5432
    dbname: str

    def dsn(self) -> str:
        return (
            "postgresql://{username}:{password}@{host}:{port}/{dbname}?sslmode=require"
        ).format(
            username=quote(self.username, safe=""),
            password=quote(self.password, safe=""),
            host=self.host,
            port=self.port,
            dbname=quote(self.dbname, safe=""),
        )


class RuntimeRequest(BaseModel):
    method: str
    path: str
    body: Optional[Dict[str, Any]] = None
    query: Dict[str, Any] = Field(default_factory=dict)


class RuntimeResponse(BaseModel):
    status_code: int
    body: Any = None
    headers: Dict[str, str] = Field(default_factory=dict)


class ArtifactRef(BaseModel):
    name: str
    kind: str
    s3_uri: str
    content_type: str = "application/json"
    created_at: datetime = Field(default_factory=now_utc)


class ScanRequest(BaseModel):
    data_root: Path
    limit: Optional[int] = None
