from __future__ import annotations

import json
from typing import Any, Dict

import boto3
from botocore.config import Config as BotoConfig

from hyde_deep_agent.config import Settings, get_settings
from hyde_deep_agent.models import DbSecret


def boto_config() -> BotoConfig:
    return BotoConfig(
        retries={"max_attempts": 5, "mode": "standard"},
        connect_timeout=10,
        read_timeout=120,
    )


class AwsClients:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.session = boto3.Session(region_name=settings.aws_region)

    def client(self, service_name: str) -> Any:
        return self.session.client(service_name, region_name=self.settings.aws_region, config=boto_config())

    @property
    def s3(self) -> Any:
        return self.client("s3")

    @property
    def secretsmanager(self) -> Any:
        return self.client("secretsmanager")

    @property
    def bedrock_runtime(self) -> Any:
        return self.client("bedrock-runtime")

    @property
    def sts(self) -> Any:
        return self.client("sts")

    def identity(self) -> Dict[str, Any]:
        return self.sts.get_caller_identity()

    def rds_secret(self) -> DbSecret:
        response = self.secretsmanager.get_secret_value(SecretId=self.settings.rds_secret_id)
        payload = response.get("SecretString")
        if not payload:
            raise RuntimeError("RDS secret %s did not contain SecretString" % self.settings.rds_secret_id)
        return DbSecret.model_validate(json.loads(payload))

    def check_s3_bucket(self) -> Dict[str, Any]:
        self.s3.head_bucket(Bucket=self.settings.s3_bucket)
        return {"bucket": self.settings.s3_bucket, "ok": True}


def get_aws_clients() -> AwsClients:
    return AwsClients(get_settings())
