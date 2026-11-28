CREATE TABLE public.org_sync_state (
    corp_id text PRIMARY KEY CHECK (btrim(corp_id) <> ''),
    status text NOT NULL DEFAULT 'INITIALIZING'
        CHECK (status IN ('INITIALIZING', 'READY', 'ERROR')),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    cursor jsonb,
    last_success_at timestamptz,
    last_full_at timestamptz,
    error_code text
);

CREATE TABLE public.org_user (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    corp_id text NOT NULL REFERENCES public.org_sync_state (corp_id),
    ding_user_id text NOT NULL CHECK (btrim(ding_user_id) <> ''),
    display_name text NOT NULL,
    status text NOT NULL CHECK (status IN ('ACTIVE', 'DISABLED')),
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT org_user_ding_identity_unique UNIQUE (corp_id, ding_user_id),
    CONSTRAINT org_user_corp_id_unique UNIQUE (corp_id, id)
);

CREATE TABLE public.org_unit (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    corp_id text NOT NULL REFERENCES public.org_sync_state (corp_id),
    kind text NOT NULL CHECK (kind IN ('DEPARTMENT', 'ROLE')),
    ding_unit_id text NOT NULL CHECK (btrim(ding_unit_id) <> ''),
    parent_id uuid,
    name text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT org_unit_ding_identity_unique UNIQUE (corp_id, kind, ding_unit_id),
    CONSTRAINT org_unit_corp_id_unique UNIQUE (corp_id, id),
    CONSTRAINT org_unit_parent_fk
        FOREIGN KEY (corp_id, parent_id) REFERENCES public.org_unit (corp_id, id),
    CONSTRAINT org_unit_parent_check
        CHECK (parent_id IS NULL OR (kind = 'DEPARTMENT' AND parent_id <> id))
);

CREATE INDEX org_unit_parent_idx ON public.org_unit (corp_id, parent_id);

CREATE TABLE public.org_membership (
    corp_id text NOT NULL,
    unit_id uuid NOT NULL,
    user_id uuid NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (unit_id, user_id),
    CONSTRAINT org_membership_unit_fk
        FOREIGN KEY (corp_id, unit_id) REFERENCES public.org_unit (corp_id, id),
    CONSTRAINT org_membership_user_fk
        FOREIGN KEY (corp_id, user_id) REFERENCES public.org_user (corp_id, id)
);

CREATE INDEX org_membership_user_idx ON public.org_membership (user_id, unit_id);

CREATE TABLE public.kb_space (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code text NOT NULL UNIQUE CHECK (btrim(code) <> ''),
    name text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('PARK', 'GROUP')),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE public.kb_space_role (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    space_id uuid NOT NULL REFERENCES public.kb_space (id),
    user_id uuid REFERENCES public.org_user (id),
    unit_id uuid REFERENCES public.org_unit (id),
    include_descendants boolean NOT NULL DEFAULT false,
    role text NOT NULL CHECK (role IN ('VIEWER', 'EDITOR', 'SPACE_ADMIN')),
    granted_by uuid REFERENCES public.org_user (id),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT kb_space_role_subject_check CHECK (num_nonnulls(user_id, unit_id) = 1),
    CONSTRAINT kb_space_role_descendants_check CHECK (NOT include_descendants OR unit_id IS NOT NULL),
    CONSTRAINT kb_space_role_unique
        UNIQUE NULLS NOT DISTINCT (space_id, user_id, unit_id, role)
);

CREATE INDEX kb_space_role_user_idx ON public.kb_space_role (user_id) WHERE user_id IS NOT NULL;
CREATE INDEX kb_space_role_unit_idx ON public.kb_space_role (unit_id) WHERE unit_id IS NOT NULL;

CREATE TABLE public.kb_system_admin (
    user_id uuid PRIMARY KEY REFERENCES public.org_user (id),
    granted_by uuid REFERENCES public.org_user (id),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE public.auth_request (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL CHECK (kind IN ('DINGTALK_STATE', 'OAUTH_CODE')),
    digest text NOT NULL UNIQUE CHECK (digest ~ '^[0-9a-f]{64}$'),
    client_id text NOT NULL,
    redirect_uri text NOT NULL,
    user_id uuid REFERENCES public.org_user (id),
    pkce_challenge text,
    context jsonb NOT NULL DEFAULT '{}'::jsonb,
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    CONSTRAINT auth_request_code_user_check CHECK (kind <> 'OAUTH_CODE' OR user_id IS NOT NULL)
);

CREATE INDEX auth_request_expiry_idx ON public.auth_request (expires_at);

CREATE TABLE public.auth_session (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.org_user (id),
    client_id text NOT NULL,
    client_kind text NOT NULL CHECK (client_kind IN ('WEB', 'MCP')),
    credential_digest text NOT NULL UNIQUE CHECK (credential_digest ~ '^[0-9a-f]{64}$'),
    scopes text[] NOT NULL DEFAULT '{}',
    expires_at timestamptz NOT NULL,
    refresh_digest text UNIQUE CHECK (refresh_digest ~ '^[0-9a-f]{64}$'),
    refresh_expires_at timestamptz,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT auth_session_expiry_check CHECK (expires_at > created_at),
    CONSTRAINT auth_session_refresh_pair_check
        CHECK ((refresh_digest IS NULL) = (refresh_expires_at IS NULL))
);

CREATE INDEX auth_session_user_expiry_idx ON public.auth_session (user_id, expires_at);
