CREATE TABLE public.kb_naming_rule (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    pattern text NOT NULL,
    revision integer NOT NULL DEFAULT 1
);
INSERT INTO public.kb_naming_rule (pattern) VALUES ('{原名}');

CREATE TABLE public.kb_tag (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    name_key text NOT NULL UNIQUE,
    active boolean NOT NULL DEFAULT true
);
CREATE TABLE public.kb_version_tag (
    version_id uuid NOT NULL REFERENCES public.kb_version(id),
    tag_id uuid NOT NULL REFERENCES public.kb_tag(id),
    PRIMARY KEY (version_id,tag_id)
);
CREATE TABLE public.kb_tag_suggestion (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    version_id uuid NOT NULL REFERENCES public.kb_version(id),
    name text NOT NULL,
    name_key text NOT NULL,
    reason text NOT NULL,
    decision boolean,
    UNIQUE (version_id,name_key)
);
ALTER TABLE public.upload_session ADD COLUMN auto_tag boolean NOT NULL DEFAULT false,
    ADD COLUMN agent_tags jsonb;
ALTER TABLE public.kb_version ADD COLUMN upload_content_type text;
INSERT INTO public.kb_permission_module (code,label,display_order,default_enabled)
VALUES ('create_tag','新增知识库标签',245,false);
CREATE INDEX kb_blob_content_lookup ON public.kb_blob(bucket,sha256,size_bytes);
CREATE INDEX upload_result_version_idx ON public.upload_session(result_version_id) WHERE result_version_id IS NOT NULL;

-- Only enqueue consolidation of historical manual-upload originals. The worker verifies
-- both objects before changing references and uses the existing private-object cleanup.
WITH uploads AS (
    SELECT id, row_number() OVER (PARTITION BY bucket,sha256,size_bytes ORDER BY id) AS position
    FROM public.kb_blob WHERE object_key ~ '(^|/)final/uploads/[0-9a-f-]+/[0-9a-f]{64}$'
)
INSERT INTO public.outbox_event (event_type,aggregate_id,dedupe_key,payload,trace_id)
SELECT 'CONSOLIDATE_UPLOAD', id, 'consolidate-upload:'||id, '{}', gen_random_uuid()::text
FROM uploads WHERE position > 1;
