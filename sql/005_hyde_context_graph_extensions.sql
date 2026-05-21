CREATE TABLE IF NOT EXISTS policy_entries (
    policy_entry_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    policy_key TEXT NOT NULL,
    category TEXT NOT NULL,
    source_uri TEXT,
    source_hash TEXT,
    effective_from TIMESTAMPTZ,
    effective_to TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'active',
    attributes JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, policy_key, source_hash)
);

CREATE TABLE IF NOT EXISTS policy_conflicts (
    conflict_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    entity_id UUID REFERENCES entities(entity_id) ON DELETE CASCADE,
    relation_id UUID REFERENCES relations(relation_id) ON DELETE CASCADE,
    contested_classification TEXT NOT NULL,
    source_patch_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL DEFAULT 'policy_pending',
    rationale TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS policy_entries_tenant_category_idx ON policy_entries (tenant_id, category);
CREATE INDEX IF NOT EXISTS policy_conflicts_status_idx ON policy_conflicts (tenant_id, status);

ALTER TABLE entities ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE relations ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE citations ADD COLUMN IF NOT EXISTS citation_type TEXT NOT NULL DEFAULT 'source';
ALTER TABLE citations ADD COLUMN IF NOT EXISTS citation_ref TEXT;
