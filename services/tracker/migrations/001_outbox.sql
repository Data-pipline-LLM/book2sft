CREATE TABLE IF NOT EXISTS tracker_outbox (
    id text PRIMARY KEY,
    routing_key text NOT NULL,
    body bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz
);
CREATE INDEX IF NOT EXISTS tracker_outbox_pending
    ON tracker_outbox (created_at, id) WHERE delivered_at IS NULL;
