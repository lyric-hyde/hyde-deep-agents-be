from __future__ import annotations

from hyde_deep_agent.api_models import (
    AgentMode,
    AgentSpec,
    AwsIntegrationConfig,
    ControlPlaneResource,
    ControlPlaneSpec,
    DataSourceSpec,
    GovernancePolicy,
    ModelSelector,
    ResourceMetadata,
    RuntimeSpec,
    SkillSpec,
)
from hyde_deep_agent.config import get_settings


def default_control_plane() -> ControlPlaneResource:
    settings = get_settings()
    model = ModelSelector(provider="amazon-bedrock", model=settings.bedrock_model_id)
    orchestrator = AgentSpec(
        name="hyde-orchestrator",
        description="Owns the Plan, Execute, Merge cycle for the Hyde context graph run.",
        mode=AgentMode.primary,
        prompt=(
            "You are the Hyde Deep Agent orchestrator. Build a scout plan from configured "
            "data sources, dispatch subagents, collect graph patches, and ensure every "
            "durable write crosses the Governance Gate."
        ),
        model=model,
        skills=["governance-gate", "context-graph"],
        tools=["task", "read", "glob", "grep", "list", "webfetch", "websearch", "skill"],
        steps=48,
        max_concurrent_tasks=settings.max_workers,
    )
    subagents = [
        AgentSpec(
            name="hyde-dataset-profiler",
            description="Profiles data dictionaries, CSV/PSV/JSONL extracts, schemas, columns, and relationships.",
            mode=AgentMode.subagent,
            prompt="Draft context graph nodes for datasets, tables, columns, data quality facts, and sensitivity tags.",
            model=model,
            skills=["dataset-profiling", "governance-gate"],
            delegation_triggers=["dataset", "csv", "psv", "jsonl", "schema"],
        ),
        AgentSpec(
            name="hyde-source-reflector",
            description="Reflects source code, transformations, functions, modules, and lineage edges.",
            mode=AgentMode.subagent,
            prompt="Read mounted source repositories and propose graph nodes and edges for code, functions, and transformations.",
            model=model,
            skills=["source-reflection", "context-graph"],
            delegation_triggers=["source", "repo", "code", "function"],
        ),
        AgentSpec(
            name="hyde-query-log-analyzer",
            description="Analyzes query logs and dashboards for usage patterns and hot joins.",
            mode=AgentMode.subagent,
            prompt="Infer query patterns, hot columns, join shapes, and business-critical paths from logs and dashboards.",
            model=model,
            skills=["query-analysis", "context-graph"],
            delegation_triggers=["query", "sql", "dashboard", "kpi"],
        ),
        AgentSpec(
            name="hyde-contracts-scout",
            description="Extracts governance policies, obligations, counterparties, and data-use clauses.",
            mode=AgentMode.subagent,
            prompt="Read contracts, tickets, email, and policy documents; propose policy nodes and obligations.",
            model=model,
            skills=["contract-extraction", "governance-gate"],
            delegation_triggers=["contract", "policy", "legal", "obligation"],
        ),
    ]
    skills = [
        SkillSpec(
            name="governance-gate",
            description="Apply Hyde/Fiserv governance tagging, redaction, and strictest-action policy.",
            body=(
                "All scout outputs are proposed only. Classify PCI, PHI, PII, GOVID, "
                "CRED, LEGAL, REG, AIGOV, IR, MLD, PROP, EDU, and BIO. Never treat a "
                "scout tag as authoritative; the Gate decides allow, redact, block, or escalate."
            ),
        ),
        SkillSpec(
            name="context-graph",
            description="Produce stable context graph nodes, edges, citations, and provenance.",
            body=(
                "Use stable canonical keys, cite every fact with source URI and hash, and "
                "prefer typed metadata over free text where possible."
            ),
        ),
        SkillSpec(
            name="dataset-profiling",
            description="Profile data dictionaries and extracts into dataset/table/column context.",
            body="Summarize schema intent, relationships, hot columns, sensitivity, and lineage hints.",
        ),
        SkillSpec(
            name="source-reflection",
            description="Reflect source code structure and transformations into the context graph.",
            body="Summarize modules, functions, data transformations, dependencies, and proprietary sensitivity.",
        ),
        SkillSpec(
            name="query-analysis",
            description="Infer usage patterns, joins, and business-critical paths from query logs and dashboards.",
            body="Extract query templates, join relationships, filter columns, dashboards, and KPI dependencies.",
        ),
        SkillSpec(
            name="contract-extraction",
            description="Extract policies, obligations, counterparties, and data-use clauses from documents.",
            body="Map clauses to policy entries with citations, effective windows, and conflict candidates.",
        ),
    ]
    data_sources = [
        DataSourceSpec(
            name="default-local",
            root=settings.data_root,
            enabled=True,
        )
    ]
    governance = [
        GovernancePolicy(id="strictest-action", description="Apply block > escalate > redact > allow.", effect="allow"),
        GovernancePolicy(id="no-raw-pci", description="Block raw PCI PAN/CVV from durable graph storage.", effect="deny"),
        GovernancePolicy(id="credentials-block", description="Block leaked credentials and emit audit events.", effect="deny"),
    ]
    return ControlPlaneResource(
        metadata=ResourceMetadata(id="default", name="default", tenant_id=settings.tenant_id),
        spec=ControlPlaneSpec(
            orchestrator=orchestrator,
            subagents=subagents,
            skills=skills,
            data_sources=data_sources,
            runtime=RuntimeSpec(permission_profile=settings.runtime_permission_profile, host=settings.runtime_host, port=settings.runtime_port),
            aws=AwsIntegrationConfig(
                region=settings.aws_region,
                s3_bucket=settings.s3_bucket,
                s3_prefix=settings.s3_prefix,
                rds_secret_id=settings.rds_secret_id,
                bedrock_model_id=settings.bedrock_model_id,
            ),
            governance=governance,
        ),
    )
