CREATE TABLE public.kb_tag_category (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    space_id uuid NOT NULL REFERENCES public.kb_space(id),
    name text NOT NULL,
    name_key text NOT NULL,
    UNIQUE (space_id, name_key),
    UNIQUE (space_id, id)
);

ALTER TABLE public.kb_tag
    DROP CONSTRAINT kb_tag_name_key_key,
    ADD COLUMN space_id uuid REFERENCES public.kb_space(id),
    ADD COLUMN category_id uuid,
    ADD COLUMN color text NOT NULL DEFAULT '#2563EB' CHECK (color ~ '^#[0-9A-F]{6}$'),
    ADD UNIQUE (space_id, name_key),
    ADD FOREIGN KEY (space_id, category_id) REFERENCES public.kb_tag_category(space_id, id);

-- Keep one original tag ID, then give each existing space its own copy of
-- the previously shared library, including disabled tags and inactive spaces.
UPDATE public.kb_tag SET space_id = (SELECT id FROM public.kb_space ORDER BY created_at,id LIMIT 1);
-- An installation can have a configured library before its first space.
-- Keep those rows private until the first enterprise space can own them.
DO $migration$
BEGIN
    IF EXISTS (SELECT FROM public.kb_tag WHERE space_id IS NULL) THEN
        ALTER TABLE public.kb_tag ADD CONSTRAINT kb_tag_requires_space CHECK (space_id IS NOT NULL) NOT VALID;
        CREATE FUNCTION public.claim_legacy_tag_library() RETURNS trigger LANGUAGE plpgsql AS $claim$
        BEGIN
            UPDATE public.kb_tag SET space_id=NEW.id WHERE space_id IS NULL;
            RETURN NEW;
        END;
        $claim$;
        CREATE TRIGGER claim_legacy_tag_library AFTER INSERT ON public.kb_space
            FOR EACH ROW WHEN (NEW.kind <> 'PERSONAL') EXECUTE FUNCTION public.claim_legacy_tag_library();
    ELSE
        ALTER TABLE public.kb_tag ALTER COLUMN space_id SET NOT NULL;
    END IF;
END;
$migration$;
INSERT INTO public.kb_tag(space_id,name,name_key,active)
SELECT s.id,t.name,t.name_key,t.active
FROM public.kb_tag t JOIN public.kb_space s ON s.id <> t.space_id;

UPDATE public.kb_version_tag vt SET tag_id = local.id
FROM public.kb_version v
JOIN public.kb_item i ON i.id=v.item_id
JOIN public.kb_tag local ON local.space_id=i.space_id
JOIN public.kb_tag original ON original.name_key=local.name_key
WHERE v.id=vt.version_id AND original.id=vt.tag_id AND local.id<>original.id;

CREATE FUNCTION public.check_version_tag_space() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.kb_version v JOIN public.kb_item i ON i.id=v.item_id
        JOIN public.kb_tag t ON t.space_id=i.space_id
        WHERE v.id=NEW.version_id AND t.id=NEW.tag_id
    ) THEN
        RAISE EXCEPTION 'The tag must belong to the document space' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER kb_version_tag_space BEFORE INSERT OR UPDATE ON public.kb_version_tag
FOR EACH ROW EXECUTE FUNCTION public.check_version_tag_space();
