ALTER TABLE public.source_connection ADD COLUMN revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0);
ALTER TABLE public.source_scope ADD COLUMN revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0);
CREATE INDEX source_scope_space_state_idx ON public.source_scope (space_id, state, id);
