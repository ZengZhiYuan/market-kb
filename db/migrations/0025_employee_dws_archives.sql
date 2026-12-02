-- 企业采集连接仍按提供方和企业唯一。员工手工归档另按员工、钉钉身份及目标空间隔离。
ALTER TABLE public.source_connection
    DROP CONSTRAINT source_connection_provider_tenant_unique,
    ADD COLUMN employee_owner_id uuid REFERENCES public.kb_user(id),
    ADD COLUMN employee_external_id text,
    ADD COLUMN employee_space_id uuid REFERENCES public.kb_space(id),
    ADD CHECK (num_nonnulls(employee_owner_id,employee_external_id,employee_space_id) IN (0,3));
CREATE UNIQUE INDEX source_enterprise_connection ON public.source_connection(provider,provider_tenant_key)
    WHERE employee_owner_id IS NULL;
CREATE UNIQUE INDEX source_employee_connection ON public.source_connection
    (provider,provider_tenant_key,employee_owner_id,employee_external_id,employee_space_id) WHERE employee_owner_id IS NOT NULL;

-- 一个任务对应一次选择；各选项单独排队，其中附件与父消息在同一事务中归档。
CREATE TABLE public.dws_archive (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor_id uuid NOT NULL REFERENCES public.kb_user(id),
    owner_id uuid NOT NULL REFERENCES public.kb_user(id),
    grant_version bigint NOT NULL,
    space_id uuid NOT NULL REFERENCES public.kb_space(id),
    request_key text NOT NULL,
    request_digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(actor_id,request_key)
);
CREATE INDEX dws_archive_owner_idx ON public.dws_archive(owner_id,created_at DESC);
CREATE TABLE public.dws_archive_selection (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    archive_id uuid NOT NULL REFERENCES public.dws_archive(id),
    position integer NOT NULL,
    selection jsonb NOT NULL,
    outbox_id uuid REFERENCES public.outbox_event(id),
    UNIQUE(archive_id,position)
);
CREATE TABLE public.dws_archive_output (
    selection_id uuid NOT NULL REFERENCES public.dws_archive_selection(id),
    scope_id uuid NOT NULL REFERENCES public.source_scope(id),
    item_id uuid NOT NULL REFERENCES public.kb_item(id),
    version_id uuid NOT NULL REFERENCES public.kb_version(id),
    is_selected boolean NOT NULL,
    PRIMARY KEY(selection_id,version_id)
);
CREATE INDEX dws_archive_version_idx ON public.dws_archive_output(scope_id,version_id);

-- 所有人主动保存到本人私有空间的副本没有外部 ACL 快照的有效期；
-- 读侧仍要求员工来源、私有空间所有者与资料来源连接一致。
ALTER TABLE public.kb_item DROP CONSTRAINT kb_item_active_source_check,
    ADD CONSTRAINT kb_item_active_source_check CHECK (
        state <> 'ACTIVE' OR access_mode <> 'SOURCE' OR
        (source_object_id IS NOT NULL AND policy_checked_at IS NOT NULL AND
            ((policy_valid_until IS NOT NULL AND policy_valid_until > policy_checked_at)
             OR (policy_valid_until IS NULL AND policy_evidence_ref IS NOT NULL
                 AND policy_evidence_ref='dws:personal-owner'))));
