ALTER TABLE public.kb_user_module_policy ADD COLUMN mode text NOT NULL DEFAULT 'PERSONAL'
    CHECK (mode IN ('PERSONAL','ROLE','EXTEND'));

CREATE TABLE public.kb_permission_role_member (
    user_id uuid NOT NULL REFERENCES public.kb_user_module_policy(user_id) ON DELETE CASCADE,
    template_id uuid NOT NULL REFERENCES public.kb_permission_template(id),
    PRIMARY KEY (user_id, template_id)
);
CREATE INDEX kb_permission_role_members ON public.kb_permission_role_member(template_id,user_id);

INSERT INTO public.kb_permission_module (code,label,display_order,default_enabled)
SELECT action.code,action.label,action.display_order,m.default_enabled
FROM public.kb_permission_module m CROSS JOIN (VALUES
    ('create_folder','新建文件夹',61), ('rename','重命名',62), ('move','移动及批量移动',63)
) AS action(code,label,display_order) WHERE m.code='organize';

INSERT INTO public.kb_user_module (user_id,module_code)
SELECT user_id,unnest(ARRAY['create_folder','rename','move']) FROM public.kb_user_module WHERE module_code='organize';
INSERT INTO public.kb_permission_template_module (template_id,module_code)
SELECT template_id,unnest(ARRAY['create_folder','rename','move']) FROM public.kb_permission_template_module WHERE module_code='organize';
DELETE FROM public.kb_user_module WHERE module_code='organize';
DELETE FROM public.kb_permission_template_module WHERE module_code='organize';
DELETE FROM public.kb_permission_module WHERE code='organize';

UPDATE public.kb_permission_module SET label='企业空间资料管理与回收站' WHERE code='lifecycle';
INSERT INTO public.kb_permission_module (code,label,display_order) VALUES
    ('trash','删除资料',91), ('restore','恢复资料',92);
INSERT INTO public.kb_user_module (user_id,module_code)
SELECT DISTINCT user_id,unnest(ARRAY['trash','restore']) FROM public.kb_user_module WHERE module_code IN ('personal','lifecycle');
INSERT INTO public.kb_permission_template_module (template_id,module_code)
SELECT DISTINCT template_id,unnest(ARRAY['trash','restore']) FROM public.kb_permission_template_module WHERE module_code IN ('personal','lifecycle');
