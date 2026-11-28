ALTER TABLE public.kb_item ADD COLUMN trashed_from_state text
    CHECK (trashed_from_state IN ('ACTIVE', 'PENDING'));
