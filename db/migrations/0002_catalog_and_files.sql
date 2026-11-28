CREATE TABLE public.kb_blob (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    bucket text NOT NULL CHECK (btrim(bucket) <> ''),
    object_key text NOT NULL CHECK (btrim(object_key) <> ''),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    content_type text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT kb_blob_object_unique UNIQUE (bucket, object_key)
);

CREATE TABLE public.kb_item (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    space_id uuid NOT NULL REFERENCES public.kb_space (id),
    parent_id uuid,
    kind text NOT NULL CHECK (
        kind IN ('FOLDER', 'DOCUMENT', 'CHAT_MESSAGE', 'CHAT_ATTACHMENT', 'MEETING_RECORDING',
                 'MEETING_TRANSCRIPT', 'MEETING_MINUTES', 'MEETING_ATTACHMENT')
    ),
    title text NOT NULL CHECK (btrim(title) <> ''),
    name_key text NOT NULL CHECK (btrim(name_key) <> ''),
    state text NOT NULL DEFAULT 'PENDING'
        CHECK (state IN ('PENDING', 'ACTIVE', 'TRASHED', 'PURGING', 'PURGED')),
    access_mode text NOT NULL DEFAULT 'INHERIT' CHECK (access_mode IN ('INHERIT', 'SOURCE', 'PUBLISHED')),
    policy_evidence_ref text,
    policy_checked_at timestamptz,
    policy_valid_until timestamptz,
    agent_allowed boolean NOT NULL DEFAULT false,
    allow_manual_write boolean NOT NULL DEFAULT false,
    current_version_id uuid,
    source_object_id uuid,
    meeting_id uuid,
    message_source_object_id uuid,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_by uuid REFERENCES public.org_user (id),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    trashed_at timestamptz,
    retain_until timestamptz,
    retention_hold boolean NOT NULL DEFAULT false,
    CONSTRAINT kb_item_space_id_unique UNIQUE (space_id, id),
    CONSTRAINT kb_item_source_in_space_unique UNIQUE (space_id, source_object_id),
    CONSTRAINT kb_item_parent_fk
        FOREIGN KEY (space_id, parent_id) REFERENCES public.kb_item (space_id, id),
    CONSTRAINT kb_item_parent_check CHECK (parent_id IS NULL OR parent_id <> id),
    CONSTRAINT kb_item_folder_version_check CHECK (kind <> 'FOLDER' OR current_version_id IS NULL),
    CONSTRAINT kb_item_active_version_check
        CHECK (state <> 'ACTIVE' OR kind = 'FOLDER' OR current_version_id IS NOT NULL),
    CONSTRAINT kb_item_active_source_check CHECK (
        state <> 'ACTIVE' OR access_mode <> 'SOURCE' OR (
            source_object_id IS NOT NULL AND policy_checked_at IS NOT NULL
            AND policy_valid_until IS NOT NULL AND policy_valid_until > policy_checked_at
        )
    ),
    CONSTRAINT kb_item_active_publication_check CHECK (
        state <> 'ACTIVE' OR access_mode <> 'PUBLISHED'
        OR (policy_evidence_ref IS NOT NULL AND btrim(policy_evidence_ref) <> '')
    )
);

CREATE INDEX kb_item_tree_idx ON public.kb_item (space_id, parent_id, state, name_key, id);
CREATE INDEX kb_item_source_idx ON public.kb_item (source_object_id) WHERE source_object_id IS NOT NULL;

CREATE UNIQUE INDEX kb_folder_name_unique
    ON public.kb_item (space_id, parent_id, name_key) NULLS NOT DISTINCT
    WHERE kind = 'FOLDER' AND state IN ('PENDING', 'ACTIVE');

CREATE TABLE public.kb_version (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    item_id uuid NOT NULL REFERENCES public.kb_item (id),
    version_no integer NOT NULL CHECK (version_no > 0),
    blob_id uuid REFERENCES public.kb_blob (id),
    body_text text,
    source_payload jsonb,
    source_revision_key text CHECK (btrim(source_revision_key) <> ''),
    derived_from_version_id uuid REFERENCES public.kb_version (id),
    content_at timestamptz,
    released_at timestamptz,
    created_by uuid REFERENCES public.org_user (id),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT kb_version_item_id_unique UNIQUE (item_id, id),
    CONSTRAINT kb_version_item_number_unique UNIQUE (item_id, version_no),
    CONSTRAINT kb_version_derivation_check
        CHECK (derived_from_version_id IS NULL OR derived_from_version_id <> id)
);

CREATE INDEX kb_version_blob_idx ON public.kb_version (blob_id) WHERE blob_id IS NOT NULL;

CREATE UNIQUE INDEX kb_source_version_unique
    ON public.kb_version (item_id, source_revision_key)
    WHERE source_revision_key IS NOT NULL;

ALTER TABLE public.kb_item
    ADD CONSTRAINT kb_item_current_version_fk
    FOREIGN KEY (id, current_version_id) REFERENCES public.kb_version (item_id, id);

CREATE TABLE public.kb_item_grant (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    item_id uuid NOT NULL REFERENCES public.kb_item (id),
    user_id uuid REFERENCES public.org_user (id),
    unit_id uuid REFERENCES public.org_unit (id),
    source_user_link_id uuid,
    include_descendants boolean NOT NULL DEFAULT false,
    action text NOT NULL CHECK (action IN ('VIEW', 'PREVIEW', 'DOWNLOAD', 'AGENT_READ')),
    version_id uuid,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT kb_item_grant_subject_check CHECK (num_nonnulls(user_id, unit_id, source_user_link_id) = 1),
    CONSTRAINT kb_item_grant_descendants_check CHECK (NOT include_descendants OR unit_id IS NOT NULL),
    CONSTRAINT kb_item_grant_version_fk
        FOREIGN KEY (item_id, version_id) REFERENCES public.kb_version (item_id, id),
    CONSTRAINT kb_item_grant_unique
        UNIQUE NULLS NOT DISTINCT (item_id, action, version_id, user_id, unit_id, source_user_link_id)
);

CREATE TABLE public.kb_preview (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    version_id uuid NOT NULL REFERENCES public.kb_version (id),
    format text NOT NULL,
    part_no integer NOT NULL CHECK (part_no >= 0),
    blob_id uuid REFERENCES public.kb_blob (id),
    state text NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING', 'READY', 'UNSUPPORTED', 'FAILED')),
    error_code text,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT kb_preview_version_part_unique UNIQUE (version_id, format, part_no),
    CONSTRAINT kb_preview_ready_blob_check CHECK (state <> 'READY' OR blob_id IS NOT NULL)
);

CREATE INDEX kb_preview_blob_idx ON public.kb_preview (blob_id) WHERE blob_id IS NOT NULL;

CREATE TABLE public.kb_search_chunk (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    version_id uuid NOT NULL REFERENCES public.kb_version (id),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    text text NOT NULL,
    terms tsvector NOT NULL,
    page_no integer CHECK (page_no > 0),
    start_ms bigint,
    end_ms bigint,
    CONSTRAINT kb_search_chunk_version_ordinal_unique UNIQUE (version_id, ordinal),
    CONSTRAINT kb_search_chunk_time_check CHECK (
        (start_ms IS NULL AND end_ms IS NULL) OR
        (start_ms IS NOT NULL AND end_ms IS NOT NULL AND 0 <= start_ms AND start_ms <= end_ms)
    )
);

CREATE INDEX kb_search_chunk_terms_idx ON public.kb_search_chunk USING gin (terms);

CREATE TABLE public.upload_session (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.org_user (id),
    space_id uuid NOT NULL REFERENCES public.kb_space (id),
    parent_id uuid,
    target_item_id uuid,
    expected_version_id uuid,
    file_name text NOT NULL CHECK (btrim(file_name) <> ''),
    declared_content_type text NOT NULL,
    declared_size_bytes bigint NOT NULL CHECK (declared_size_bytes >= 0),
    declared_sha256 text NOT NULL CHECK (declared_sha256 ~ '^[0-9a-f]{64}$'),
    staging_key text NOT NULL UNIQUE,
    multipart_id text,
    import_item_id uuid,
    state text NOT NULL DEFAULT 'CREATED'
        CHECK (state IN ('CREATED', 'VERIFYING', 'COMPLETED', 'FAILED', 'EXPIRED')),
    expires_at timestamptz NOT NULL,
    result_version_id uuid REFERENCES public.kb_version (id),
    trace_id text NOT NULL,
    error_code text,
    CONSTRAINT upload_session_parent_fk
        FOREIGN KEY (space_id, parent_id) REFERENCES public.kb_item (space_id, id),
    CONSTRAINT upload_session_target_fk
        FOREIGN KEY (space_id, target_item_id) REFERENCES public.kb_item (space_id, id),
    CONSTRAINT upload_session_expected_version_fk
        FOREIGN KEY (target_item_id, expected_version_id) REFERENCES public.kb_version (item_id, id),
    CONSTRAINT upload_session_target_version_check
        CHECK ((target_item_id IS NULL) = (expected_version_id IS NULL)),
    CONSTRAINT upload_session_result_check CHECK (state <> 'COMPLETED' OR result_version_id IS NOT NULL)
);

CREATE INDEX upload_session_expiry_idx ON public.upload_session (state, expires_at);

CREATE TABLE public.api_idempotency (
    user_id uuid NOT NULL REFERENCES public.org_user (id),
    operation text NOT NULL,
    request_key text NOT NULL,
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    result_ref text,
    status_code integer CHECK (status_code BETWEEN 100 AND 599),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, operation, request_key)
);

CREATE INDEX api_idempotency_expiry_idx ON public.api_idempotency (expires_at);
