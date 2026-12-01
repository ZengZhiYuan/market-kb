CREATE TABLE public.kb_user (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    login_name text,
    login_name_key text UNIQUE,
    display_name text NOT NULL,
    password_hash text,
    status text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'ACTIVE', 'DISABLED')),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT kb_user_login_name_check CHECK (
        (login_name IS NULL AND login_name_key IS NULL AND status = 'DISABLED')
        OR (login_name IS NOT NULL AND login_name_key IS NOT NULL
            AND btrim(login_name) <> '' AND btrim(login_name_key) <> '')
    ),
    CONSTRAINT kb_user_active_password_check CHECK (
        status <> 'ACTIVE' OR (password_hash IS NOT NULL AND btrim(password_hash) <> '')
    )
);

-- Preserve each historical subject before repointing references. Local onboarding
-- verifies the person and sets credentials on the existing UUID after migration.
LOCK TABLE public.org_user IN SHARE MODE;
INSERT INTO public.kb_user (id, display_name, status)
SELECT id, display_name, 'DISABLED' FROM public.org_user;

CREATE TABLE public.auth_enrollment (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.kb_user (id),
    kind text NOT NULL CHECK (kind IN ('ACTIVATE', 'RESET')),
    token_digest text NOT NULL UNIQUE CHECK (token_digest ~ '^[0-9a-f]{64}$'),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    revoked_at timestamptz,
    issued_by uuid NOT NULL REFERENCES public.kb_user (id),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT auth_enrollment_expiry_check CHECK (expires_at > created_at)
);

CREATE INDEX auth_enrollment_user_idx ON public.auth_enrollment (user_id);
CREATE UNIQUE INDEX auth_enrollment_outstanding_user_unique ON public.auth_enrollment (user_id)
    WHERE consumed_at IS NULL AND revoked_at IS NULL;

-- Existing grants remain available for review. New grants use explicit local users.
ALTER TABLE public.kb_space_role ADD COLUMN revoked_at timestamptz;
UPDATE public.kb_space_role SET revoked_at = CURRENT_TIMESTAMP;
ALTER TABLE public.kb_space_role
    DROP CONSTRAINT kb_space_role_user_id_fkey,
    DROP CONSTRAINT kb_space_role_granted_by_fkey,
    DROP CONSTRAINT kb_space_role_unique,
    ADD CONSTRAINT kb_space_role_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id),
    ADD CONSTRAINT kb_space_role_granted_by_fkey FOREIGN KEY (granted_by) REFERENCES public.kb_user (id),
    ADD CONSTRAINT kb_space_role_active_user_check CHECK (revoked_at IS NOT NULL OR user_id IS NOT NULL);

CREATE UNIQUE INDEX kb_space_role_active_user_unique ON public.kb_space_role (space_id, user_id)
    WHERE revoked_at IS NULL;

ALTER TABLE public.kb_system_admin ADD COLUMN revoked_at timestamptz;
UPDATE public.kb_system_admin SET revoked_at = CURRENT_TIMESTAMP;
ALTER TABLE public.kb_system_admin
    DROP CONSTRAINT kb_system_admin_user_id_fkey,
    DROP CONSTRAINT kb_system_admin_granted_by_fkey,
    ADD CONSTRAINT kb_system_admin_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id),
    ADD CONSTRAINT kb_system_admin_granted_by_fkey FOREIGN KEY (granted_by) REFERENCES public.kb_user (id);

-- A legacy writer cannot issue credentials after cutover. New writers must
-- explicitly classify credentials as local.
ALTER TABLE public.auth_session ADD COLUMN identity_source text NOT NULL DEFAULT 'DINGTALK';
UPDATE public.auth_session SET revoked_at = CURRENT_TIMESTAMP WHERE revoked_at IS NULL;
ALTER TABLE public.auth_session
    ALTER COLUMN identity_source DROP DEFAULT,
    DROP CONSTRAINT auth_session_user_id_fkey,
    ADD CONSTRAINT auth_session_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id),
    ADD CONSTRAINT auth_session_identity_source_check
        CHECK (identity_source = 'LOCAL' OR (identity_source = 'DINGTALK' AND revoked_at IS NOT NULL));

ALTER TABLE public.auth_request ADD COLUMN identity_source text NOT NULL DEFAULT 'DINGTALK';
UPDATE public.auth_request SET consumed_at = CURRENT_TIMESTAMP WHERE consumed_at IS NULL;
ALTER TABLE public.auth_request
    ALTER COLUMN identity_source DROP DEFAULT,
    DROP CONSTRAINT auth_request_user_id_fkey,
    ADD CONSTRAINT auth_request_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id),
    ADD CONSTRAINT auth_request_identity_source_check CHECK (
        (identity_source = 'LOCAL' AND kind IN ('OAUTH_CODE', 'MCP_LOGIN'))
        OR (identity_source = 'DINGTALK' AND consumed_at IS NOT NULL)
    );
