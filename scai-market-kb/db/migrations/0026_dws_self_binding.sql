-- 首次设备授权尚无钉钉身份，正式授权记录仍必须引用已核验的身份。
ALTER TABLE public.dws_employee_attempt ALTER COLUMN identity_id DROP NOT NULL;

-- 管理员以前核验的扫码绑定沿用原权限。员工本人在 DWS 确认仅开通工作台。
ALTER TABLE public.kb_login_identity ADD COLUMN scan_login_enabled boolean NOT NULL DEFAULT true;
