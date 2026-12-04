CREATE INDEX kb_item_all_active_name_idx
    ON public.kb_item (name_key, id) INCLUDE (space_id, kind) WHERE state = 'ACTIVE';
