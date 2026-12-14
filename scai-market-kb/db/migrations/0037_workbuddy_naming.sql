CREATE TABLE public.wb_naming_connection (
    session_id uuid PRIMARY KEY REFERENCES public.auth_session(id) ON DELETE CASCADE,
    state_hash text UNIQUE,
    state_until timestamptz,
    grant_cipher bytea,
    grant_until timestamptz,
    generation uuid NOT NULL
);

CREATE TABLE public.wb_naming_job (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES public.wb_naming_connection(session_id) ON DELETE CASCADE,
    reply_key uuid NOT NULL DEFAULT gen_random_uuid(),
    generation uuid NOT NULL,
    space_id uuid NOT NULL,
    sample jsonb NOT NULL,
    message_id text,
    expires_at timestamptz NOT NULL
);
CREATE INDEX wb_naming_job_expiration ON public.wb_naming_job(expires_at);
