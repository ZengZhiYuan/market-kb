ALTER TABLE public.org_membership
    ADD COLUMN role_scope_department_ids text[] NOT NULL DEFAULT '{}';
