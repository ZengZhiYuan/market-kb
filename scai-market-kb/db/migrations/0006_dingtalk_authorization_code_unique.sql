CREATE UNIQUE INDEX auth_request_dingtalk_code_unique
    ON public.auth_request (client_id, (context ->> 'authorization_code_digest'))
    WHERE kind = 'DINGTALK_STATE' AND context ->> 'authorization_code_digest' IS NOT NULL;
