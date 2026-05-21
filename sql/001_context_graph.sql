CREATE TABLE IF NOT EXISTS tenants (
    tenant_id UUID PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS entities (
    entity_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    entity_type TEXT NOT NULL,
    canonical_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    attributes JSONB NOT NULL DEFAULT '{}'::jsonb,
    policy_tags JSONB NOT NULL DEFAULT '[]'::jsonb,
    entitlements JSONB NOT NULL DEFAULT '[]'::jsonb,
    source TEXT NOT NULL DEFAULT 'discovered',
    status TEXT NOT NULL DEFAULT 'active',
    trace_ref TEXT,
    source_uri TEXT,
    source_hash TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    version INT NOT NULL DEFAULT 1,
    UNIQUE (tenant_id, entity_type, canonical_key)
);

CREATE TABLE IF NOT EXISTS relations (
    relation_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    from_entity_id UUID NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
    to_entity_id UUID NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    confidence NUMERIC(5, 4) NOT NULL DEFAULT 0.5,
    attributes JSONB NOT NULL DEFAULT '{}'::jsonb,
    policy_tags JSONB NOT NULL DEFAULT '[]'::jsonb,
    source TEXT NOT NULL DEFAULT 'discovered',
    status TEXT NOT NULL DEFAULT 'active',
    trace_ref TEXT,
    source_uri TEXT,
    source_hash TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    provenance_run_id UUID,
    UNIQUE (tenant_id, from_entity_id, to_entity_id, relation_type, source)
);

CREATE TABLE IF NOT EXISTS citations (
    citation_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    subject_type TEXT NOT NULL,
    subject_id UUID NOT NULL,
    source_system TEXT NOT NULL,
    source_uri TEXT NOT NULL,
    source_hash TEXT,
    excerpt TEXT,
    extracted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    agent_run_id UUID
);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id BIGSERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id UUID,
    before JSONB,
    after JSONB,
    at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS entities_tenant_type_idx ON entities (tenant_id, entity_type);
CREATE INDEX IF NOT EXISTS entities_canonical_idx ON entities (tenant_id, entity_type, canonical_key);
CREATE INDEX IF NOT EXISTS entities_attributes_gin_idx ON entities USING GIN (attributes jsonb_path_ops);
CREATE INDEX IF NOT EXISTS entities_policy_tags_gin_idx ON entities USING GIN (policy_tags jsonb_path_ops);
CREATE INDEX IF NOT EXISTS relations_tenant_from_idx ON relations (tenant_id, from_entity_id);
CREATE INDEX IF NOT EXISTS relations_tenant_to_idx ON relations (tenant_id, to_entity_id);
CREATE INDEX IF NOT EXISTS relations_tenant_type_idx ON relations (tenant_id, relation_type);
CREATE INDEX IF NOT EXISTS citations_tenant_subject_idx ON citations (tenant_id, subject_type, subject_id);
CREATE INDEX IF NOT EXISTS audit_log_tenant_at_idx ON audit_log (tenant_id, at DESC);
