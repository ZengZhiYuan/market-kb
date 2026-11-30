CREATE TABLE public.ingest_alert (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope_id uuid NOT NULL REFERENCES public.source_scope (id),
    subject_id uuid NOT NULL,
    code text NOT NULL CHECK (code ~ '^[A-Z0-9_]{1,96}$'),
    trace_id text NOT NULL CHECK (btrim(trace_id) <> ''),
    opened_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz,
    acknowledged_at timestamptz
);

CREATE UNIQUE INDEX ingest_alert_active_subject_idx
    ON public.ingest_alert (scope_id, subject_id, code) WHERE resolved_at IS NULL;
