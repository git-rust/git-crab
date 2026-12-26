-- An outbound process or peer can accept a request while the queue transaction
-- rolls back. Keep the claim independently durable and free of payloads/URLs.
CREATE TABLE delivery_effects (
    destination text NOT NULL CHECK (destination IN ('project_hook','system_hook','mail','integration_mail')),
    queue_id bigint NOT NULL,
    part integer NOT NULL DEFAULT 0,
    source_id text NOT NULL,
    object_kind text NOT NULL,
    object_id bigint,
    payload_sha256 bytea NOT NULL CHECK (octet_length(payload_sha256)=32),
    state text NOT NULL CHECK (state IN ('retry','delivered','failed','uncertain')),
    receipt text,
    reply_digest bytea,
    unsubscribe_digest bytea,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (destination,queue_id,part)
);
