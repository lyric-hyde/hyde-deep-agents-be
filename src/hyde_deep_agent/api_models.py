from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator

from hyde_deep_agent.config import (
    DEFAULT_BEDROCK_MODEL_ID,
    DEFAULT_BUCKET,
    DEFAULT_DATA_ROOT,
    DEFAULT_REGION,
    DEFAULT_RDS_SECRET_ID,
    DEFAULT_TENANT_ID,
)
from hyde_deep_agent.runtime_security import validate_loopback_host


IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def validate_identifier(value: str) -> str:
    if not IDENTIFIER_RE.match(value):
        raise ValueError("identifier must match %s" % IDENTIFIER_RE.pattern)
    return value


def validate_slug(value: str) -> str:
    if not SLUG_RE.match(value):
        raise ValueError("name must match %s" % SLUG_RE.pattern)
    return value


class ResourceMetadata(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    tenant_id: str = DEFAULT_TENANT_ID
    workspace_id: str = "default"
    name: str = "default"
    labels: Dict[str, str] = Field(default_factory=dict)
    annotations: Dict[str, str] = Field(default_factory=dict)
    version: int = 1
    etag: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @field_validator("id")
    @classmethod
    def id_must_be_safe_identifier(cls, value: str) -> str:
        return validate_identifier(value)


class RuntimePermissionProfile(str, Enum):
    yolo = "yolo"
    ask = "ask"
    restricted = "restricted"


class AgentMode(str, Enum):
    primary = "primary"
    subagent = "subagent"
    all = "all"


class ModelSelector(BaseModel):
    provider: str = "amazon-bedrock"
    model: str = DEFAULT_BEDROCK_MODEL_ID

    @property
    def opencode_model(self) -> str:
        return "%s/%s" % (self.provider, self.model)


class PermissionConfig(BaseModel):
    default_mode: str = "allow"
    rules: Dict[str, Any] = Field(default_factory=lambda: {"*": "allow"})


class AgentSpec(BaseModel):
    name: str
    description: str
    mode: AgentMode = AgentMode.subagent
    prompt: str
    model: ModelSelector = Field(default_factory=ModelSelector)
    temperature: float = 0.0
    top_p: Optional[float] = None
    steps: Optional[int] = 24
    hidden: bool = False
    color: Optional[str] = None
    skills: List[str] = Field(default_factory=list)
    tools: List[str] = Field(default_factory=list)
    mcp_servers: List[str] = Field(default_factory=list)
    permission: Optional[PermissionConfig] = None
    max_concurrent_tasks: int = Field(default=1, ge=1)
    timeout_seconds: int = Field(default=1800, ge=30)
    delegation_triggers: List[str] = Field(default_factory=list)
    options: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def name_must_be_slug(cls, value: str) -> str:
        return validate_slug(value)


class AgentResource(BaseModel):
    api_version: str = "hyde.ai/v1"
    kind: str = "Agent"
    metadata: ResourceMetadata
    spec: AgentSpec
    status: Dict[str, Any] = Field(default_factory=dict)


class SkillSpec(BaseModel):
    name: str
    description: str
    body: str = Field(max_length=200000)
    license: Optional[str] = None
    compatibility: str = "opencode"
    metadata: Dict[str, str] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def name_must_be_slug(cls, value: str) -> str:
        return validate_slug(value)


class SkillResource(BaseModel):
    api_version: str = "hyde.ai/v1"
    kind: str = "Skill"
    metadata: ResourceMetadata
    spec: SkillSpec
    status: Dict[str, Any] = Field(default_factory=dict)


class DataSourceType(str, Enum):
    local = "local"
    s3 = "s3"
    rds = "rds"
    git = "git"
    http = "http"


class DataSourceSpec(BaseModel):
    name: str = "default-local"
    type: DataSourceType = DataSourceType.local
    root: str = DEFAULT_DATA_ROOT
    bucket: Optional[str] = None
    prefix: Optional[str] = None
    uri: Optional[str] = None
    access_mode: str = "readonly"
    scout_types: List[str] = Field(default_factory=lambda: ["dataset", "source", "query", "contracts"])
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def name_must_be_safe_identifier(cls, value: str) -> str:
        return validate_identifier(value)


class DataSourceResource(BaseModel):
    api_version: str = "hyde.ai/v1"
    kind: str = "DataSource"
    metadata: ResourceMetadata
    spec: DataSourceSpec
    status: Dict[str, Any] = Field(default_factory=dict)


class AwsIntegrationConfig(BaseModel):
    region: str = DEFAULT_REGION
    s3_bucket: str = DEFAULT_BUCKET
    s3_prefix: str = "hyde-deep-agent"
    rds_secret_id: str = DEFAULT_RDS_SECRET_ID
    bedrock_model_id: str = DEFAULT_BEDROCK_MODEL_ID


class RuntimeSpec(BaseModel):
    permission_profile: RuntimePermissionProfile = RuntimePermissionProfile.yolo
    host: str = "127.0.0.1"
    port: int = 4096
    share: str = "disabled"
    snapshot: bool = False
    autoupdate: bool = False
    config: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("host")
    @classmethod
    def host_must_be_loopback(cls, value: str) -> str:
        return validate_loopback_host(value)


class GovernancePolicy(BaseModel):
    id: str
    description: str
    effect: str = "allow"
    condition: Dict[str, Any] = Field(default_factory=dict)
    message: Optional[str] = None

    @field_validator("id")
    @classmethod
    def id_must_be_safe_identifier(cls, value: str) -> str:
        return validate_identifier(value)


class ControlPlaneSpec(BaseModel):
    orchestrator: AgentSpec
    subagents: List[AgentSpec] = Field(default_factory=list)
    skills: List[SkillSpec] = Field(default_factory=list)
    data_sources: List[DataSourceSpec] = Field(default_factory=list)
    runtime: RuntimeSpec = Field(default_factory=RuntimeSpec)
    aws: AwsIntegrationConfig = Field(default_factory=AwsIntegrationConfig)
    governance: List[GovernancePolicy] = Field(default_factory=list)


class ControlPlaneResource(BaseModel):
    api_version: str = "hyde.ai/v1"
    kind: str = "ControlPlane"
    metadata: ResourceMetadata
    spec: ControlPlaneSpec
    status: Dict[str, Any] = Field(default_factory=dict)


class RuntimeInstance(BaseModel):
    id: str = "default"
    control_plane_id: str = "default"
    url: str
    pid: Optional[int] = None
    status: str = "stopped"
    config: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class SessionResource(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    runtime_id: str = "default"
    title: str = "Hyde Deep Agent Session"
    status: str = "idle"
    parent_id: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class RunStatus(str, Enum):
    queued = "queued"
    planning = "planning"
    running = "running"
    waiting_for_approval = "waiting_for_approval"
    paused = "paused"
    cancelling = "cancelling"
    cancelled = "cancelled"
    failed = "failed"
    succeeded = "succeeded"


class RunCreateRequest(BaseModel):
    control_plane_id: str = "default"
    session_id: Optional[str] = None
    prompt: str = "Run Hyde Deep Agent over configured data sources."
    limit: Optional[int] = Field(default=None, ge=1)
    max_workers: Optional[int] = Field(default=None, ge=1)
    dry_run: bool = False
    data_source_ids: List[str] = Field(default_factory=list)
    context: Dict[str, Any] = Field(default_factory=dict)


class RunResource(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    control_plane_id: str = "default"
    session_id: Optional[str] = None
    status: RunStatus = RunStatus.queued
    current_agent: Optional[str] = None
    progress: Dict[str, Any] = Field(default_factory=dict)
    result: Dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class RunEvent(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    run_id: str
    sequence: int = 0
    type: str
    timestamp: datetime = Field(default_factory=utcnow)
    actor: str = "system"
    payload: Dict[str, Any] = Field(default_factory=dict)


class GraphNode(BaseModel):
    type: str
    canonical_key: str
    display_name: str
    attributes: Dict[str, Any] = Field(default_factory=dict)
    policy_tags: List[str] = Field(default_factory=list)
    source_uri: Optional[str] = None
    source_hash: Optional[str] = None


class GraphEdge(BaseModel):
    type: str
    from_key: str
    to_key: str
    confidence: float = 0.5
    attributes: Dict[str, Any] = Field(default_factory=dict)


class GraphPatch(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    run_id: str
    scout_name: str
    nodes: List[GraphNode] = Field(default_factory=list)
    edges: List[GraphEdge] = Field(default_factory=list)
    policy_entries: List[Dict[str, Any]] = Field(default_factory=list)
    proposed_tags: List[str] = Field(default_factory=list)
    source_refs: List[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class GovernanceDecision(BaseModel):
    action: str = "allow"
    policy_hits: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    rationale: str = ""
    redactions: List[Dict[str, Any]] = Field(default_factory=list)
    sanitized_patch: Optional[GraphPatch] = None


class PatchResource(BaseModel):
    id: str
    run_id: str
    status: str = "proposed"
    patch: GraphPatch
    governance: Optional[GovernanceDecision] = None
    created_at: datetime = Field(default_factory=utcnow)


class ReplyRequest(BaseModel):
    response: Literal["approve", "reject", "once", "always"] = "approve"
    remember: bool = False
    rationale: Optional[str] = None


class PromptRequest(BaseModel):
    prompt: str
    agent: Optional[str] = None
    model: Optional[ModelSelector] = None
    parts: List[Dict[str, Any]] = Field(default_factory=list)
    context: Dict[str, Any] = Field(default_factory=dict)


class CommandRequest(BaseModel):
    command: str
    arguments: str = ""
    agent: Optional[str] = None
    model: Optional[ModelSelector] = None


class ShellRequest(BaseModel):
    command: str
    agent: Optional[str] = None
    model: Optional[ModelSelector] = None


class HealthResponse(BaseModel):
    healthy: bool
    version: str = "0.1.0"
    checks: Dict[str, Any] = Field(default_factory=dict)
