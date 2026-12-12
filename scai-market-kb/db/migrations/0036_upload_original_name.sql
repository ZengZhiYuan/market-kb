ALTER TABLE public.upload_session ADD COLUMN original_file_name text;
ALTER TABLE public.kb_version ADD COLUMN original_file_name text;

UPDATE public.upload_session SET original_file_name = file_name
WHERE target_item_id IS NOT NULL OR import_item_id IS NOT NULL;

UPDATE public.kb_version v SET original_file_name = u.original_file_name
FROM public.upload_session u
WHERE v.id = u.result_version_id AND u.original_file_name IS NOT NULL;

WITH RECURSIVE inherited AS (
    SELECT id, declared_source_platform, original_file_name
    FROM public.kb_version WHERE derived_from_version_id IS NULL
    UNION ALL
    SELECT v.id, coalesce(v.declared_source_platform, p.declared_source_platform),
           coalesce(v.original_file_name, p.original_file_name)
    FROM public.kb_version v JOIN inherited p ON v.derived_from_version_id = p.id
)
UPDATE public.kb_version v SET declared_source_platform = p.declared_source_platform,
                               original_file_name = p.original_file_name
FROM inherited p WHERE v.id = p.id AND (v.declared_source_platform, v.original_file_name)
    IS DISTINCT FROM (p.declared_source_platform, p.original_file_name);
