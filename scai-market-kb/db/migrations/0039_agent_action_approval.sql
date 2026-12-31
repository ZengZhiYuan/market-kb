-- 对话内资料管理的一次性批准记录；确认必须在员工本人的网页会话中完成，MCP 不提供代确认工具。
CREATE TABLE public.agent_action_approval (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.kb_user (id),
    client_id text NOT NULL CHECK (btrim(client_id) <> ''),
    client_module text NOT NULL CHECK (btrim(client_module) <> ''),
    action text NOT NULL CHECK (action IN ('create_folder', 'rename', 'move')),
    params jsonb NOT NULL CHECK (jsonb_typeof(params) = 'object'),
    target_revision bigint NOT NULL DEFAULT 0 CHECK (target_revision >= 0),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    expires_at timestamptz NOT NULL,
    confirmed_at timestamptz,
    cancelled_at timestamptz,
    consumed_at timestamptz,
    consumed_key text,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT agent_action_approval_consumed_check CHECK (
        (consumed_at IS NULL AND consumed_key IS NULL AND result IS NULL)
        OR (consumed_at IS NOT NULL AND consumed_key IS NOT NULL AND result IS NOT NULL)
    )
);
CREATE INDEX agent_action_approval_user_idx ON public.agent_action_approval (user_id, created_at);
