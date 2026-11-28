ALTER TABLE public.upload_session
    ADD COLUMN staging_bucket text,
    ADD COLUMN completion_parts jsonb,
    ADD CONSTRAINT upload_session_completion_parts_check
        CHECK (completion_parts IS NULL OR jsonb_typeof(completion_parts) = 'array');
