-- Empty configuration inherits system values for built-ins and required manual values for legacy custom fields.
ALTER TABLE public.kb_space
    ADD COLUMN naming_field_rules jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(naming_field_rules) = 'object');
