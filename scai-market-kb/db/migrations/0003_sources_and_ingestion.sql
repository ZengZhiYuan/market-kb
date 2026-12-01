CREATE TABLE public.source_connection (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL CHECK (
        provider IN ('DINGTALK', 'WECOM', 'FEISHU', 'DINGTALK_MEETING', 'TENCENT_MEETING', 'FEISHU_MEETING')
    ),
    provider_tenant_key text NOT NULL CHECK (btrim(provider_tenant_key) <> ''),
    credential_ref text NOT NULL CHECK (btrim(credential_ref) <> ''),
    state text NOT NULL DEFAULT 'ACTIVE' CHECK (state IN ('ACTIVE', 'PAUSED')),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT source_connection_provider_tenant_unique UNIQUE (provider, provider_tenant_key)
);

CREATE TABLE public.source_scope (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    connection_id uuid NOT NULL REFERENCES public.source_connection (id),
    space_id uuid NOT NULL REFERENCES public.kb_space (id),
    parent_id uuid,
    selector jsonb NOT NULL CHECK (jsonb_typeof(selector) = 'object'),
    history_from timestamptz NOT NULL,
    history_to timestamptz,
    authorization_ref text NOT NULL CHECK (btrim(authorization_ref) <> ''),
    authorization_expires_at timestamptz,
    acl_max_age_seconds integer CHECK (acl_max_age_seconds > 0),
    cursor jsonb,
    state text NOT NULL DEFAULT 'ACTIVE' CHECK (state IN ('ACTIVE', 'PAUSED', 'REVOKED')),
    last_success_at timestamptz,
    CONSTRAINT source_scope_connection_id_unique UNIQUE (connection_id, id),
    CONSTRAINT source_scope_parent_fk
        FOREIGN KEY (space_id, parent_id) REFERENCES public.kb_item (space_id, id),
    CONSTRAINT source_scope_history_check CHECK (history_to IS NULL OR history_from <= history_to)
);

CREATE INDEX source_scope_connection_state_idx ON public.source_scope (connection_id, state);

CREATE TABLE public.source_user_link (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    connection_id uuid NOT NULL REFERENCES public.source_connection (id),
    external_user_key text NOT NULL CHECK (btrim(external_user_key) <> ''),
    user_id uuid REFERENCES public.org_user (id),
    state text NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING', 'VERIFIED', 'REVOKED')),
    verification_ref text,
    verified_by uuid REFERENCES public.org_user (id),
    verified_at timestamptz,
    CONSTRAINT source_user_link_external_unique UNIQUE (connection_id, external_user_key),
    CONSTRAINT source_user_link_verified_check CHECK (
        state <> 'VERIFIED' OR (
            user_id IS NOT NULL AND verified_at IS NOT NULL AND verification_ref IS NOT NULL
            AND btrim(verification_ref) <> ''
        )
    )
);

CREATE INDEX source_user_link_user_state_idx ON public.source_user_link (user_id, state);

CREATE TABLE public.source_object (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    connection_id uuid NOT NULL,
    scope_id uuid NOT NULL,
    kind text NOT NULL CHECK (btrim(kind) <> ''),
    external_key text NOT NULL CHECK (btrim(external_key) <> ''),
    source_url text,
    source_state text NOT NULL DEFAULT 'ACTIVE' CHECK (source_state IN ('ACTIVE', 'RECALLED', 'REMOVED', 'REVOKED')),
    first_seen_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source_updated_at timestamptz,
    CONSTRAINT source_object_scope_fk
        FOREIGN KEY (connection_id, scope_id) REFERENCES public.source_scope (connection_id, id),
    CONSTRAINT source_object_external_unique UNIQUE (connection_id, kind, external_key)
);

CREATE INDEX source_object_scope_idx ON public.source_object (scope_id);

CREATE TABLE public.kb_conversation (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    connection_id uuid NOT NULL REFERENCES public.source_connection (id),
    external_conversation_id text NOT NULL CHECK (btrim(external_conversation_id) <> ''),
    kind text NOT NULL,
    CONSTRAINT kb_conversation_external_unique UNIQUE (connection_id, external_conversation_id)
);

CREATE TABLE public.kb_message (
    source_object_id uuid PRIMARY KEY REFERENCES public.source_object (id),
    conversation_id uuid NOT NULL REFERENCES public.kb_conversation (id),
    external_message_id text NOT NULL CHECK (btrim(external_message_id) <> ''),
    sender_external_key text NOT NULL,
    sent_at timestamptz NOT NULL,
    CONSTRAINT kb_message_external_unique UNIQUE (conversation_id, external_message_id)
);

CREATE INDEX kb_message_conversation_time_idx
    ON public.kb_message (conversation_id, sent_at, source_object_id);

CREATE TABLE public.kb_meeting (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    connection_id uuid NOT NULL REFERENCES public.source_connection (id),
    external_meeting_key text NOT NULL CHECK (btrim(external_meeting_key) <> ''),
    subject text NOT NULL,
    organizer_external_key text,
    started_at timestamptz NOT NULL,
    ended_at timestamptz,
    CONSTRAINT kb_meeting_external_unique UNIQUE (connection_id, external_meeting_key),
    CONSTRAINT kb_meeting_time_check CHECK (ended_at IS NULL OR started_at <= ended_at)
);

CREATE TABLE public.kb_transcript_segment (
    version_id uuid NOT NULL REFERENCES public.kb_version (id),
    segment_no integer NOT NULL CHECK (segment_no >= 0),
    start_ms bigint NOT NULL,
    end_ms bigint NOT NULL,
    speaker_external_key text,
    body_text text NOT NULL,
    PRIMARY KEY (version_id, segment_no),
    CONSTRAINT kb_transcript_segment_time_check CHECK (0 <= start_ms AND start_ms <= end_ms)
);

CREATE TABLE public.ingest_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope_id uuid NOT NULL REFERENCES public.source_scope (id),
    kind text NOT NULL CHECK (kind IN ('BACKFILL', 'INCREMENTAL', 'IMPORT')),
    state text NOT NULL DEFAULT 'QUEUED'
        CHECK (state IN ('QUEUED', 'RUNNING', 'COMPLETED', 'NEEDS_ATTENTION', 'FAILED')),
    window_start timestamptz,
    window_end timestamptz,
    cursor_before jsonb,
    cursor_after jsonb,
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    lease_until timestamptz,
    lease_revision bigint NOT NULL DEFAULT 0 CHECK (lease_revision >= 0),
    requested_by uuid REFERENCES public.org_user (id),
    started_at timestamptz,
    finished_at timestamptz,
    trace_id text NOT NULL CHECK (btrim(trace_id) <> ''),
    error_code text,
    CONSTRAINT ingest_run_window_check
        CHECK (window_start IS NULL OR window_end IS NULL OR window_start <= window_end)
);

CREATE INDEX ingest_run_scope_state_idx ON public.ingest_run (scope_id, state, started_at);

CREATE UNIQUE INDEX ingest_running_scope_unique
    ON public.ingest_run (scope_id)
    WHERE state = 'RUNNING';

CREATE TABLE public.ingest_item (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES public.ingest_run (id),
    source_object_id uuid REFERENCES public.source_object (id),
    discovered_key text NOT NULL CHECK (btrim(discovered_key) <> ''),
    artifact_kind text NOT NULL CHECK (
        artifact_kind IN ('DOCUMENT', 'CHAT_MESSAGE', 'CHAT_ATTACHMENT', 'MEETING_RECORDING',
                          'MEETING_TRANSCRIPT', 'MEETING_MINUTES', 'MEETING_ATTACHMENT')
    ),
    source_revision_key text,
    acquisition_mode text NOT NULL CHECK (acquisition_mode IN ('API', 'AUTHORIZED_EXPORT')),
    state text NOT NULL DEFAULT 'PENDING'
        CHECK (state IN ('PENDING', 'WAITING_SOURCE', 'STORED', 'NOT_GENERATED', 'BLOCKED', 'FAILED')),
    item_id uuid REFERENCES public.kb_item (id),
    version_id uuid,
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_retry_at timestamptz,
    error_code text,
    error_detail text,
    provider_request_id text,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ingest_item_artifact_unique UNIQUE (run_id, discovered_key, artifact_kind),
    CONSTRAINT ingest_item_version_fk
        FOREIGN KEY (item_id, version_id) REFERENCES public.kb_version (item_id, id),
    CONSTRAINT ingest_item_version_requires_item CHECK (version_id IS NULL OR item_id IS NOT NULL),
    CONSTRAINT ingest_item_stored_version_check
        CHECK (state <> 'STORED' OR (item_id IS NOT NULL AND version_id IS NOT NULL))
);

CREATE INDEX ingest_item_run_state_idx ON public.ingest_item (run_id, state);
CREATE INDEX ingest_item_retry_idx ON public.ingest_item (state, next_retry_at);

ALTER TABLE public.kb_item
    ADD CONSTRAINT kb_item_source_object_fk FOREIGN KEY (source_object_id) REFERENCES public.source_object (id),
    ADD CONSTRAINT kb_item_meeting_fk FOREIGN KEY (meeting_id) REFERENCES public.kb_meeting (id),
    ADD CONSTRAINT kb_item_message_source_fk
        FOREIGN KEY (message_source_object_id) REFERENCES public.kb_message (source_object_id);

ALTER TABLE public.kb_item_grant
    ADD CONSTRAINT kb_item_grant_source_user_fk FOREIGN KEY (source_user_link_id) REFERENCES public.source_user_link (id);

ALTER TABLE public.upload_session
    ADD CONSTRAINT upload_session_import_item_fk FOREIGN KEY (import_item_id) REFERENCES public.ingest_item (id);
