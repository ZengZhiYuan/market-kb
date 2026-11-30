ALTER TABLE public.kb_item
    DROP CONSTRAINT kb_item_created_by_fkey,
    ADD CONSTRAINT kb_item_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.kb_user (id);

ALTER TABLE public.kb_version
    DROP CONSTRAINT kb_version_created_by_fkey,
    ADD CONSTRAINT kb_version_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.kb_user (id);

ALTER TABLE public.kb_item_grant
    DROP CONSTRAINT kb_item_grant_user_id_fkey,
    ADD CONSTRAINT kb_item_grant_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id);

ALTER TABLE public.upload_session
    DROP CONSTRAINT upload_session_user_id_fkey,
    ADD CONSTRAINT upload_session_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id);

ALTER TABLE public.api_idempotency
    DROP CONSTRAINT api_idempotency_user_id_fkey,
    ADD CONSTRAINT api_idempotency_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.kb_user (id);

ALTER TABLE public.audit_event
    DROP CONSTRAINT audit_event_actor_user_id_fkey,
    ADD CONSTRAINT audit_event_actor_user_id_fkey FOREIGN KEY (actor_user_id) REFERENCES public.kb_user (id);

-- Keep the old grants for review. A pending ancestor also blocks reads of its children.
WITH suspended AS (
    UPDATE public.kb_item AS item
    SET state = 'PENDING', revision = item.revision + 1, updated_at = CURRENT_TIMESTAMP
    WHERE item.state = 'ACTIVE' AND item.access_mode = 'PUBLISHED'
      AND EXISTS (
          SELECT 1 FROM public.kb_item_grant AS grant_row
          WHERE grant_row.item_id = item.id AND grant_row.unit_id IS NOT NULL
      )
    RETURNING item.id, item.space_id, item.current_version_id, item.revision
)
INSERT INTO public.audit_event
    (actor_kind, space_id, resource_id, version_id, action, result, reason_code, trace_id, details)
SELECT 'SYSTEM', space_id, id, current_version_id, 'ITEM_POLICY_MIGRATION_REVIEW_REQUIRED',
       'SUCCESS', 'LEGACY_ORG_UNIT_GRANT', replace(gen_random_uuid()::text, '-', ''),
       jsonb_build_object('migrationVersion', 15, 'previousState', 'ACTIVE', 'state', 'PENDING', 'revision', revision)
FROM suspended;
