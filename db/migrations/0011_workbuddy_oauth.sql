ALTER TABLE public.auth_request DROP CONSTRAINT auth_request_kind_check;
ALTER TABLE public.auth_request ADD CONSTRAINT auth_request_kind_check
    CHECK (kind IN ('DINGTALK_STATE', 'OAUTH_CODE', 'MCP_LOGIN'));

ALTER TABLE public.auth_session ADD COLUMN audience text;
ALTER TABLE public.auth_session ADD CONSTRAINT auth_session_client_audience_check
    CHECK ((client_kind = 'WEB' AND audience IS NULL) OR (client_kind = 'MCP' AND audience IS NOT NULL AND btrim(audience) <> ''));
