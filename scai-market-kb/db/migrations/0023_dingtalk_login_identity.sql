ALTER TABLE public.kb_user
    ADD COLUMN login_method text NOT NULL DEFAULT 'PASSWORD' CHECK (login_method IN ('PASSWORD', 'DINGTALK')),
    DROP CONSTRAINT kb_user_active_password_check,
    ADD CONSTRAINT kb_user_login_credentials_check CHECK (
        (login_method = 'DINGTALK' AND password_hash IS NULL)
        OR (login_method = 'PASSWORD' AND (status <> 'ACTIVE' OR coalesce(btrim(password_hash), '') <> ''))
    );

CREATE TABLE public.kb_login_identity (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.kb_user (id),
    provider text NOT NULL CHECK (provider = 'DINGTALK'),
    corp_id text NOT NULL CHECK (btrim(corp_id) <> ''),
    external_user_id text NOT NULL CHECK (btrim(external_user_id) <> ''),
    verified_by uuid NOT NULL REFERENCES public.kb_user (id),
    verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    revoked_at timestamptz
);

CREATE UNIQUE INDEX kb_login_identity_external_active
    ON public.kb_login_identity (provider, corp_id, external_user_id) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX kb_login_identity_user_active
    ON public.kb_login_identity (user_id, provider, corp_id) WHERE revoked_at IS NULL;

ALTER TABLE public.auth_request
    DROP CONSTRAINT auth_request_identity_source_check,
    ADD CONSTRAINT auth_request_identity_source_check CHECK (
        (identity_source = 'LOCAL' AND kind IN ('OAUTH_CODE', 'MCP_LOGIN', 'DINGTALK_STATE'))
        OR (identity_source = 'DINGTALK' AND consumed_at IS NOT NULL)
    );

ALTER TABLE public.auth_session ADD COLUMN web_auth_method text CHECK (
    web_auth_method IS NULL OR (client_kind = 'WEB' AND identity_source = 'LOCAL' AND web_auth_method IN ('PASSWORD', 'DINGTALK'))
);
