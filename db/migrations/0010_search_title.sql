ALTER TABLE public.kb_version ADD COLUMN search_title_terms tsvector NOT NULL DEFAULT ''::tsvector;

CREATE INDEX kb_version_search_title_terms_idx ON public.kb_version USING gin (search_title_terms);

INSERT INTO public.outbox_event (event_type, aggregate_id, dedupe_key, payload, trace_id)
SELECT 'ITEM_VERSION_STORED', v.item_id, 'version:' || v.id,
       jsonb_build_object('versionId', v.id), replace(gen_random_uuid()::text, '-', '')
FROM public.kb_version v JOIN public.kb_item i ON i.id = v.item_id
WHERE i.state NOT IN ('PURGING', 'PURGED')
ON CONFLICT (dedupe_key) DO NOTHING;
