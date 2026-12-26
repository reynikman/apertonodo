CREATE TABLE IF NOT EXISTS web_media_tickets (
    ticket_hash text PRIMARY KEY CHECK (ticket_hash ~ '^[0-9a-f]{64}$'),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    parent_token_hash text NOT NULL REFERENCES user_tokens(token_hash) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS web_media_tickets_parent_token_hash_idx
    ON web_media_tickets (parent_token_hash);

CREATE INDEX IF NOT EXISTS web_media_tickets_expires_at_idx
    ON web_media_tickets (expires_at);
