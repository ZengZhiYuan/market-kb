CREATE TABLE public.outbox_event (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_type text NOT NULL CHECK (btrim(event_type) <> ''),
    aggregate_id uuid NOT NULL,
    dedupe_key text NOT NULL UNIQUE CHECK (btrim(dedupe_key) <> ''),
    payload jsonb NOT NULL,
    state text NOT NULL DEFAULT 'QUEUED' CHECK (state IN ('QUEUED', 'RUNNING', 'COMPLETED', 'FAILED')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_run_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    lease_until timestamptz,
    lease_revision bigint NOT NULL DEFAULT 0 CHECK (lease_revision >= 0),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    error_code text
);

CREATE INDEX outbox_event_next_run_idx ON public.outbox_event (state, next_run_at);

CREATE TABLE public.audit_event (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor_user_id uuid REFERENCES public.org_user (id),
    actor_kind text NOT NULL CHECK (btrim(actor_kind) <> ''),
    space_id uuid REFERENCES public.kb_space (id),
    resource_id uuid,
    version_id uuid,
    action text NOT NULL CHECK (btrim(action) <> ''),
    result text NOT NULL CHECK (btrim(result) <> ''),
    reason_code text,
    trace_id text NOT NULL CHECK (btrim(trace_id) <> ''),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    details jsonb
);

CREATE INDEX audit_event_space_time_idx ON public.audit_event (space_id, created_at, id);
CREATE INDEX audit_event_resource_time_idx ON public.audit_event (resource_id, created_at);
CREATE INDEX audit_event_trace_idx ON public.audit_event (trace_id);
