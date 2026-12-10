-- Keep definitions for the whole space, including fields not selected in its template.
ALTER TABLE public.kb_space ALTER COLUMN naming_field_rules SET DEFAULT
    '{"日期":{"mode":"system"},"空间":{"mode":"system"},"原名":{"mode":"system"},"上传人":{"mode":"system"}}';

UPDATE public.kb_space SET naming_field_rules =
    '{"日期":{"mode":"system"},"空间":{"mode":"system"},"原名":{"mode":"system"},"上传人":{"mode":"system"}}'::jsonb
    || naming_field_rules;
