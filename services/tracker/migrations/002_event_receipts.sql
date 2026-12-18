CREATE TABLE IF NOT EXISTS tracker_event_receipts (
    id text PRIMARY KEY,
    job_id text NOT NULL,
    outcome text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tracker_event_receipts_job ON tracker_event_receipts (job_id);
