from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_REGION = "us-east-1"
DEFAULT_BUCKET = ""
DEFAULT_RDS_SECRET_ID = ""
DEFAULT_BEDROCK_MODEL_ID = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
DEFAULT_TENANT_ID = "00000000-0000-0000-0000-000000000001"
DEFAULT_DATA_ROOT = "/home/ec2-user/data"
DEFAULT_ENV_FILE = "/opt/asr-docker-dev/env"


def read_env_file(path: str = DEFAULT_ENV_FILE) -> Dict[str, str]:
    """Parse simple KEY=VALUE files without exporting secrets to process env."""
    env_path = Path(path)
    if not env_path.exists():
        return {}
    values: Dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HYDE_DEEP_AGENT_",
        env_file=".env",
        extra="ignore",
    )

    aws_region: str = DEFAULT_REGION
    s3_bucket: str = DEFAULT_BUCKET
    s3_prefix: str = "hyde-deep-agent"
    rds_secret_id: str = DEFAULT_RDS_SECRET_ID
    bedrock_model_id: str = DEFAULT_BEDROCK_MODEL_ID
    tenant_id: str = DEFAULT_TENANT_ID
    tenant_name: str = "Fiserv PoC"
    data_root: str = DEFAULT_DATA_ROOT
    env_file_path: str = DEFAULT_ENV_FILE

    workspace_root: Path = Path("/tmp/hyde-deep-agent/workspace")
    runtime_host: str = "127.0.0.1"
    runtime_port: int = Field(default=4096, ge=1, le=65535)
    runtime_permission_profile: str = "restricted"
    control_plane_id: str = "default"
    api_host: str = "0.0.0.0"
    api_port: int = Field(default=8080, ge=1, le=65535)
    max_workers: int = Field(default=4, ge=1, le=64)
    bedrock_max_tokens: int = Field(default=1200, ge=128, le=8192)
    bedrock_temperature: float = Field(default=0.0, ge=0.0, le=1.0)
    opencode_command: str = "opencode"
    admin_token: Optional[str] = Field(default=None, repr=False)

    @classmethod
    def load(cls) -> "Settings":
        env_values = read_env_file(os.environ.get("HYDE_DEEP_AGENT_ENV_FILE_PATH", DEFAULT_ENV_FILE))
        aliases = {
            "DATA_ROOT": "HYDE_DEEP_AGENT_DATA_ROOT",
            "ASR_DATA_ROOT": "HYDE_DEEP_AGENT_DATA_ROOT",
            "ASR_DATA_MOUNT": "HYDE_DEEP_AGENT_DATA_ROOT",
            "S3_BUCKET": "HYDE_DEEP_AGENT_S3_BUCKET",
            "ASR_S3_BUCKET": "HYDE_DEEP_AGENT_S3_BUCKET",
            "AWS_REGION": "HYDE_DEEP_AGENT_AWS_REGION",
            "RDS_SECRET_ID": "HYDE_DEEP_AGENT_RDS_SECRET_ID",
            "ASR_RDS_APP_SECRET": "HYDE_DEEP_AGENT_RDS_SECRET_ID",
            "BEDROCK_MODEL_ID": "HYDE_DEEP_AGENT_BEDROCK_MODEL_ID",
        }
        for source, target in aliases.items():
            if target not in os.environ and source in env_values:
                os.environ[target] = env_values[source]
        return cls()

    @property
    def s3_base_prefix(self) -> str:
        return self.s3_prefix.strip("/")

    @property
    def runtime_url(self) -> str:
        return "http://%s:%s" % (self.runtime_host, self.runtime_port)


_settings: Optional[Settings] = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.load()
    return _settings
