from __future__ import annotations

from uuid import uuid4

from hyde_deep_agent.config import get_settings
from hyde_deep_agent.db import ContextGraphDb
from hyde_deep_agent.models import ExportResult
from hyde_deep_agent.s3_store import S3Store


def export_graph_to_s3() -> ExportResult:
    settings = get_settings()
    db = ContextGraphDb(settings)
    graph = db.export_graph()
    export_id = str(uuid4())
    uri = S3Store(settings).write_graph_backup(settings.tenant_id, export_id, graph)
    return ExportResult(
        tenant_id=settings.tenant_id,
        s3_uri=uri,
        entity_count=len(graph.get("nodes", [])),
        relation_count=len(graph.get("edges", [])),
    )
