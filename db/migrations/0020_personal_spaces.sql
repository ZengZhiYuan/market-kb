ALTER TABLE public.kb_space
    DROP CONSTRAINT kb_space_kind_check,
    ADD COLUMN personal_owner_id uuid REFERENCES public.kb_user (id),
    ADD CONSTRAINT kb_space_personal_owner_unique UNIQUE (personal_owner_id),
    ADD CONSTRAINT kb_space_kind_check CHECK (
        (kind IN ('PARK', 'GROUP') AND personal_owner_id IS NULL)
        OR (kind = 'PERSONAL' AND personal_owner_id IS NOT NULL)
    );
