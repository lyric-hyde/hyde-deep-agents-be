from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from hyde_deep_agent.api_models import GraphEdge, GraphNode, GraphPatch
from hyde_deep_agent.aws_clients import AwsClients, get_aws_clients
from hyde_deep_agent.config import Settings, get_settings
from hyde_deep_agent.schema import migration_sql


class ContextGraphDb:
    def __init__(self, settings: Optional[Settings] = None, aws: Optional[AwsClients] = None) -> None:
        self.settings = settings or get_settings()
        self.aws = aws or get_aws_clients()

    @contextmanager
    def connect(self) -> Iterator[psycopg.Connection[Any]]:
        secret = self.aws.rds_secret()
        with psycopg.connect(secret.dsn(), row_factory=dict_row, autocommit=False) as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (self.settings.tenant_id,))
                except Exception:
                    conn.rollback()
                    cur.execute("SELECT 1")
            yield conn

    def bootstrap(self) -> Dict[str, Any]:
        applied = 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                for sql in migration_sql():
                    cur.execute(sql)
                    applied += 1
                cur.execute(
                    """
                    INSERT INTO tenants (tenant_id, name)
                    VALUES (%s, %s)
                    ON CONFLICT (tenant_id) DO UPDATE SET name = EXCLUDED.name
                    """,
                    (self.settings.tenant_id, self.settings.tenant_name),
                )
            conn.commit()
        return {"migrations_applied": applied, "tenant_id": self.settings.tenant_id}

    def upsert_node(self, cur: Any, run_id: str, node: GraphNode) -> str:
        cur.execute(
            """
            INSERT INTO entities (
                tenant_id, entity_type, canonical_key, display_name, attributes, policy_tags,
                source_uri, source_hash, trace_ref, metadata, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (tenant_id, entity_type, canonical_key)
            DO UPDATE SET
                display_name = EXCLUDED.display_name,
                attributes = entities.attributes || EXCLUDED.attributes,
                policy_tags = EXCLUDED.policy_tags,
                source_uri = COALESCE(EXCLUDED.source_uri, entities.source_uri),
                source_hash = COALESCE(EXCLUDED.source_hash, entities.source_hash),
                trace_ref = COALESCE(EXCLUDED.trace_ref, entities.trace_ref),
                metadata = entities.metadata || EXCLUDED.metadata,
                updated_at = now(),
                version = entities.version + 1
            RETURNING entity_id
            """,
            (
                self.settings.tenant_id,
                node.type,
                node.canonical_key,
                node.display_name,
                Jsonb(node.attributes),
                Jsonb(node.policy_tags),
                node.source_uri,
                node.source_hash,
                run_id,
                Jsonb({"last_patch_run_id": run_id}),
            ),
        )
        row = cur.fetchone()
        entity_id = str(row["entity_id"])
        cur.execute(
            """
            INSERT INTO citations (tenant_id, subject_type, subject_id, source_system, source_uri, source_hash, excerpt, agent_run_id)
            VALUES (%s, 'entity', %s, %s, %s, %s, %s, %s)
            """,
            (
                self.settings.tenant_id,
                entity_id,
                "hyde-deep-agent",
                node.source_uri or node.canonical_key,
                node.source_hash,
                node.display_name,
                run_id,
            ),
        )
        return entity_id

    def upsert_edge(self, cur: Any, run_id: str, edge: GraphEdge, node_ids: Dict[str, str]) -> Optional[str]:
        from_id = node_ids.get(edge.from_key)
        to_id = node_ids.get(edge.to_key)
        if not from_id or not to_id:
            return None
        cur.execute(
            """
            INSERT INTO relations (
                tenant_id, from_entity_id, to_entity_id, relation_type, confidence,
                attributes, trace_ref, provenance_run_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, from_entity_id, to_entity_id, relation_type, source)
            DO UPDATE SET
                confidence = GREATEST(relations.confidence, EXCLUDED.confidence),
                attributes = relations.attributes || EXCLUDED.attributes,
                trace_ref = EXCLUDED.trace_ref,
                provenance_run_id = EXCLUDED.provenance_run_id
            RETURNING relation_id
            """,
            (
                self.settings.tenant_id,
                from_id,
                to_id,
                edge.type,
                edge.confidence,
                Jsonb(edge.attributes),
                run_id,
                run_id,
            ),
        )
        row = cur.fetchone()
        relation_id = str(row["relation_id"])
        cur.execute(
            """
            INSERT INTO citations (tenant_id, subject_type, subject_id, source_system, source_uri, excerpt, agent_run_id)
            VALUES (%s, 'relation', %s, %s, %s, %s, %s)
            """,
            (
                self.settings.tenant_id,
                relation_id,
                "hyde-deep-agent",
                edge.attributes.get("source_uri", edge.type),
                "%s -> %s" % (edge.from_key, edge.to_key),
                run_id,
            ),
        )
        return relation_id

    def merge_patch(self, patch: GraphPatch, governance_action: str, governance_payload: Dict[str, Any]) -> Dict[str, int]:
        node_ids: Dict[str, str] = {}
        counts = {"nodes": 0, "edges": 0, "policies": 0}
        with self.connect() as conn:
            with conn.cursor() as cur:
                for node in patch.nodes:
                    node_ids[node.canonical_key] = self.upsert_node(cur, patch.run_id, node)
                    counts["nodes"] += 1
                for edge in patch.edges:
                    if self.upsert_edge(cur, patch.run_id, edge, node_ids):
                        counts["edges"] += 1
                for policy in patch.policy_entries:
                    cur.execute(
                        """
                        INSERT INTO policy_entries (tenant_id, policy_key, category, source_uri, source_hash, attributes)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (tenant_id, policy_key, source_hash)
                        DO UPDATE SET attributes = EXCLUDED.attributes
                        """,
                        (
                            self.settings.tenant_id,
                            policy.get("policy_key", policy.get("id", patch.id)),
                            policy.get("category", "LEGAL"),
                            policy.get("source_uri"),
                            policy.get("source_hash"),
                            Jsonb(policy),
                        ),
                    )
                    counts["policies"] += 1
                cur.execute(
                    """
                    INSERT INTO audit_log (tenant_id, actor, action, target_type, target_id, before, after)
                    VALUES (%s, %s, %s, %s, %s, NULL, %s)
                    """,
                    (
                        self.settings.tenant_id,
                        "governance-gate",
                        governance_action,
                        "graph_patch",
                        patch.id,
                        Jsonb(governance_payload),
                    ),
                )
            conn.commit()
        return counts

    def export_graph(self) -> Dict[str, Any]:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM entities WHERE tenant_id = %s ORDER BY entity_type, canonical_key", (self.settings.tenant_id,))
                entities = [dict(row) for row in cur.fetchall()]
                cur.execute("SELECT * FROM relations WHERE tenant_id = %s ORDER BY relation_type, created_at", (self.settings.tenant_id,))
                relations = [dict(row) for row in cur.fetchall()]
                cur.execute("SELECT * FROM policy_entries WHERE tenant_id = %s ORDER BY category, policy_key", (self.settings.tenant_id,))
                policies = [dict(row) for row in cur.fetchall()]
        return {
            "tenant_id": self.settings.tenant_id,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "nodes": entities,
            "edges": relations,
            "policies": policies,
        }

    def counts(self) -> Dict[str, int]:
        tables = ["entities", "relations", "citations", "policy_entries", "policy_conflicts", "audit_log"]
        counts: Dict[str, int] = {}
        with self.connect() as conn:
            with conn.cursor() as cur:
                for table in tables:
                    cur.execute("SELECT count(*) AS count FROM %s WHERE tenant_id = %%s" % table, (self.settings.tenant_id,))
                    counts[table] = int(cur.fetchone()["count"])
        return counts
