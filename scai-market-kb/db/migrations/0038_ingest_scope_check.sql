-- 记录每个来源范围最近一次完成告警核查的时间；该时间不代表本轮采集成功。
CREATE TABLE public.ingest_scope_check (
    scope_id uuid PRIMARY KEY REFERENCES public.source_scope (id),
    checked_at timestamptz NOT NULL
);
