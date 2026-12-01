CREATE TABLE public.source_user_revocation (
    connection_id uuid NOT NULL REFERENCES public.source_connection (id),
    user_id uuid NOT NULL REFERENCES public.kb_user (id),
    revoked_at timestamptz NOT NULL,
    PRIMARY KEY (connection_id, user_id)
);

-- A publication addressed to the old local user must remain closed after a rebind.
INSERT INTO public.source_user_revocation (connection_id, user_id, revoked_at)
SELECT connection_id, user_id, max(coalesce(revoked_at, CURRENT_TIMESTAMP))
FROM public.source_user_link
WHERE state = 'REVOKED' AND user_id IS NOT NULL
GROUP BY connection_id, user_id;

CREATE INDEX kb_item_grant_source_user_link_idx ON public.kb_item_grant (source_user_link_id)
    WHERE source_user_link_id IS NOT NULL;
