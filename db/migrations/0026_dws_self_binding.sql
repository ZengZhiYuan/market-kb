-- 首次设备授权尚无钉钉身份，正式授权记录仍必须引用已核验的身份。
ALTER TABLE public.dws_employee_attempt ALTER COLUMN identity_id DROP NOT NULL;

-- 管理员以前核验的扫码绑定沿用原权限。员工本人在 DWS 确认仅开通工作台。
ALTER TABLE public.kb_login_identity ADD COLUMN scan_login_enabled boolean NOT NULL DEFAULT true;

-- 管理员可在账号管理或钉钉看板绑定身份。绑定一旦落地，之前的首次申请不再有效，
-- 即使管理员随后解绑，迟到的设备回执也不能重新创建这条绑定。
CREATE FUNCTION public.cancel_dws_first_binding_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM public.dws_employee_attempt WHERE owner_id=NEW.user_id AND identity_id IS NULL;
    RETURN NEW;
END $$;

CREATE TRIGGER dws_employee_identity_created AFTER INSERT ON public.kb_login_identity
    FOR EACH ROW WHEN (NEW.provider='DINGTALK' AND NEW.revoked_at IS NULL)
    EXECUTE FUNCTION public.cancel_dws_first_binding_attempt();
