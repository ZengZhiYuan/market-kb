CREATE TABLE public.kb_permission_module (
    code text PRIMARY KEY CHECK (code ~ '^[a-z][a-z_]*$'),
    label text NOT NULL CHECK (btrim(label) <> ''),
    display_order integer NOT NULL UNIQUE,
    default_enabled boolean NOT NULL DEFAULT true
);

INSERT INTO public.kb_permission_module (code, label, display_order) VALUES
    ('browse', '浏览资料和版本', 10), ('search', '搜索资料', 20),
    ('preview', '预览资料', 30), ('download', '下载原件', 40),
    ('upload', '上传和追加版本', 50), ('organize', '新建、重命名和移动', 60),
    ('personal', '个人资料', 70), ('favorites', '我的收藏', 80),
    ('lifecycle', '下架和恢复', 90), ('publishing', '资料策略与发布', 100),
    ('source_acl', '审核来源资料授权', 110), ('source_tasks', '采集任务与授权导入', 120),
    ('source_config', '来源连接与范围', 130), ('audit', '查看空间审计', 140),
    ('workbuddy', 'WorkBuddy 接入', 150), ('codex', 'Codex 接入', 160),
    ('accounts', '员工开户与账号维护', 170), ('space_roles', '配置景区和集团角色', 180),
    ('source_identities', '绑定员工来源账号', 190);

CREATE TABLE public.kb_permission_template (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL CHECK (btrim(name) <> '' AND char_length(name) <= 80),
    built_in boolean NOT NULL DEFAULT false,
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX kb_permission_template_name_unique ON public.kb_permission_template (lower(name));

CREATE TABLE public.kb_permission_template_module (
    template_id uuid NOT NULL REFERENCES public.kb_permission_template (id) ON DELETE CASCADE,
    module_code text NOT NULL REFERENCES public.kb_permission_module (code),
    PRIMARY KEY (template_id, module_code)
);

CREATE TABLE public.kb_user_module_policy (
    user_id uuid PRIMARY KEY REFERENCES public.kb_user (id),
    template_id uuid REFERENCES public.kb_permission_template (id),
    template_revision bigint CHECK (template_revision > 0),
    revision bigint NOT NULL CHECK (revision > 0),
    updated_by uuid NOT NULL REFERENCES public.kb_user (id),
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((template_id IS NULL) = (template_revision IS NULL))
);

CREATE TABLE public.kb_user_module (
    user_id uuid NOT NULL REFERENCES public.kb_user_module_policy (user_id) ON DELETE CASCADE,
    module_code text NOT NULL REFERENCES public.kb_permission_module (code),
    PRIMARY KEY (user_id, module_code)
);

WITH presets AS (
    INSERT INTO public.kb_permission_template (name, built_in)
    VALUES ('资料查阅', true), ('内容编辑', true), ('空间运营', true), ('账号配置', true)
    RETURNING id, name
)
INSERT INTO public.kb_permission_template_module (template_id, module_code)
SELECT p.id, m.code FROM presets p CROSS JOIN public.kb_permission_module m WHERE
    (p.name = '资料查阅' AND m.code IN ('browse','search','preview','download','favorites'))
    OR (p.name = '内容编辑' AND m.code IN ('browse','search','preview','download','upload','organize','personal','favorites'))
    OR (p.name = '空间运营' AND m.display_order <= 140 AND m.code <> 'source_config')
    OR (p.name = '账号配置' AND m.code IN ('accounts','space_roles','source_identities','source_config'));
