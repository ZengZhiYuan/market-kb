-- 授权属于知识库员工和已验证的钉钉身份。凭据本体由 DWS 管理，库内仅保存槽位引用。
CREATE TABLE public.dws_employee_grant (
    owner_id uuid PRIMARY KEY REFERENCES public.kb_user(id),
    identity_id uuid NOT NULL REFERENCES public.kb_login_identity(id),
    credential_ref uuid NOT NULL UNIQUE,
    profile text NOT NULL,
    state text NOT NULL CHECK (state IN ('AUTHORIZED','REAUTH_REQUIRED','REVOKED')),
    version bigint NOT NULL CHECK (version > 0),
    consent_version text NOT NULL,
    confirmed_at timestamptz NOT NULL,
    verified_at timestamptz NOT NULL
);

-- 重授权期间不覆盖已生效的凭证。回执只能完成对应申请，设备码仅在等待时可见。
CREATE TABLE public.dws_employee_attempt (
    owner_id uuid PRIMARY KEY REFERENCES public.kb_user(id),
    id uuid NOT NULL UNIQUE,
    identity_id uuid NOT NULL REFERENCES public.kb_login_identity(id),
    consent_version text NOT NULL,
    state text NOT NULL CHECK (state IN ('PENDING','FAILED')),
    reason text,
    verification_url text,
    user_code text,
    expires_at timestamptz
);

CREATE FUNCTION public.invalidate_employee_dws_binding() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    employee uuid;
    revoked_identity uuid;
BEGIN
    IF TG_TABLE_NAME = 'kb_user' THEN
        employee := NEW.id;
    ELSE
        employee := NEW.user_id;
        revoked_identity := NEW.id;
    END IF;
    UPDATE public.dws_employee_grant SET state='REVOKED',version=version+1
      WHERE owner_id=employee AND (revoked_identity IS NULL OR identity_id=revoked_identity) AND state<>'REVOKED';
    DELETE FROM public.dws_employee_attempt
      WHERE owner_id=employee AND (revoked_identity IS NULL OR identity_id=revoked_identity);
    RETURN NEW;
END $$;

CREATE TRIGGER dws_employee_disabled AFTER UPDATE OF status ON public.kb_user
    FOR EACH ROW WHEN (NEW.status='DISABLED' AND OLD.status IS DISTINCT FROM NEW.status)
    EXECUTE FUNCTION public.invalidate_employee_dws_binding();
CREATE TRIGGER dws_employee_unbound AFTER UPDATE OF revoked_at ON public.kb_login_identity
    FOR EACH ROW WHEN (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL)
    EXECUTE FUNCTION public.invalidate_employee_dws_binding();
