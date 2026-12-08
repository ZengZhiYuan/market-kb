-- Reschedule existing personal trash. Jobs for superseded revisions safely skip the item.
WITH rescheduled AS (
    UPDATE public.kb_item AS item
    SET retain_until = item.trashed_at + interval '7 days',
        revision = item.revision + 1
    FROM public.kb_space AS space
    WHERE space.id = item.space_id AND space.kind = 'PERSONAL'
      AND item.state = 'TRASHED'
      AND item.retain_until IS DISTINCT FROM item.trashed_at + interval '7 days'
    RETURNING item.id, item.revision, item.retain_until
)
INSERT INTO public.outbox_event (event_type, aggregate_id, dedupe_key, payload, trace_id, next_run_at)
SELECT 'PURGE_ITEM', id, 'purge:' || id || ':' || revision,
       jsonb_build_object('revision', revision), gen_random_uuid()::text, retain_until
FROM rescheduled;
