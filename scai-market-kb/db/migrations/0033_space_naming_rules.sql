ALTER TABLE public.kb_space
    ADD COLUMN naming_pattern text NOT NULL DEFAULT '{原名}',
    ADD COLUMN naming_defaults jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(naming_defaults) = 'object'),
    ADD COLUMN naming_revision integer NOT NULL DEFAULT 1 CHECK (naming_revision > 0);

-- Preserve the template in effect for every space present at upgrade time.
UPDATE public.kb_space SET naming_pattern = previous.pattern, naming_revision = previous.revision
FROM public.kb_naming_rule AS previous WHERE previous.singleton;
