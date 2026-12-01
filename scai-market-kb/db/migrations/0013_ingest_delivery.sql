ALTER TABLE public.ingest_run
    ADD COLUMN scope_revision bigint NOT NULL DEFAULT 0 CHECK (scope_revision >= 0),
    ADD COLUMN connection_revision bigint NOT NULL DEFAULT 0 CHECK (connection_revision >= 0),
    ADD COLUMN discovery_finished_at timestamptz;

ALTER TABLE public.ingest_item
    DROP CONSTRAINT ingest_item_artifact_unique,
    ADD COLUMN source_locator jsonb CHECK (source_locator IS NULL OR jsonb_typeof(source_locator) = 'object'),
    ADD COLUMN observed_at timestamptz,
    ADD COLUMN phase text,
    ADD CONSTRAINT ingest_item_artifact_unique UNIQUE NULLS NOT DISTINCT (run_id, discovered_key, artifact_kind, source_revision_key);
