ALTER TABLE public.source_user_link
    ADD COLUMN revoked_at timestamptz,
    DROP CONSTRAINT source_user_link_user_id_fkey,
    DROP CONSTRAINT source_user_link_verified_by_fkey,
    ADD CONSTRAINT source_user_link_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id),
    ADD CONSTRAINT source_user_link_verified_by_fkey FOREIGN KEY (verified_by) REFERENCES public.kb_user (id);

ALTER TABLE public.ingest_run
    DROP CONSTRAINT ingest_run_requested_by_fkey,
    ADD CONSTRAINT ingest_run_requested_by_fkey FOREIGN KEY (requested_by) REFERENCES public.kb_user (id);

-- A legacy verification cannot authorize a local account. Revoke any pending link
-- that carries old grants too, so the re-verification path clears those grants.
WITH needs_review AS (
    SELECT link.id, link.state
    FROM public.source_user_link AS link
    WHERE link.state = 'VERIFIED' OR (
        link.state = 'PENDING' AND EXISTS (
            SELECT 1 FROM public.kb_item_grant AS grant_row WHERE grant_row.source_user_link_id = link.id
        )
    )
), suspended AS (
    UPDATE public.source_user_link AS link
    SET state = 'REVOKED', revoked_at = CURRENT_TIMESTAMP
    FROM needs_review
    WHERE link.id = needs_review.id
    RETURNING link.id, link.connection_id, needs_review.state AS previous_state
)
INSERT INTO public.audit_event
    (actor_kind, resource_id, action, result, reason_code, trace_id, details)
SELECT 'SYSTEM', id, 'SOURCE_LINK_MIGRATION_REVIEW_REQUIRED', 'SUCCESS', 'LEGACY_SOURCE_IDENTITY',
       replace(gen_random_uuid()::text, '-', ''),
       jsonb_build_object('migrationVersion', 16, 'connectionId', connection_id,
                          'previousState', previous_state, 'state', 'REVOKED')
FROM suspended;

ALTER TABLE public.source_user_link
    DROP CONSTRAINT source_user_link_verified_check,
    ADD CONSTRAINT source_user_link_verified_check CHECK (
        state <> 'VERIFIED' OR (
            user_id IS NOT NULL AND verified_by IS NOT NULL AND verified_at IS NOT NULL
            AND verification_ref IS NOT NULL AND btrim(verification_ref) <> ''
        )
    );
