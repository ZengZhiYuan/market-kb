ALTER TABLE public.outbox_event
    ADD COLUMN trace_id text CHECK (btrim(trace_id) <> '');

CREATE INDEX outbox_event_expired_lease_idx
    ON public.outbox_event (lease_until)
    WHERE state = 'RUNNING';
