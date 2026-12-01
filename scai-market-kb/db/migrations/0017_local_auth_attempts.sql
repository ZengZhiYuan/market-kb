CREATE TABLE public.auth_attempt_bucket (
    key_digest text PRIMARY KEY CHECK (key_digest ~ '^[0-9a-f]{64}$'),
    attempts integer NOT NULL CHECK (attempts > 0),
    expires_at timestamptz NOT NULL
);

CREATE INDEX auth_attempt_bucket_expiry_idx ON public.auth_attempt_bucket (expires_at);
