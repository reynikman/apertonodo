-- Persistent browser refresh sessions and short-lived tab access tokens.
-- Kept separate from user_tokens so user_tokens remains the single logical device registry.

CREATE TABLE IF NOT EXISTS web_refresh_sessions (
    session_hash text PRIMARY KEY CHECK (session_hash ~ '^[0-9a-f]{64}$'),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    parent_token_hash text NOT NULL REFERENCES user_tokens(token_hash) ON DELETE CASCADE,
    idle_expires_at timestamptz NOT NULL,
    absolute_expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS web_refresh_sessions_parent_token_hash_idx
    ON web_refresh_sessions (parent_token_hash);

CREATE INDEX IF NOT EXISTS web_refresh_sessions_user_id_idx
    ON web_refresh_sessions (user_id);

CREATE INDEX IF NOT EXISTS web_refresh_sessions_idle_expires_at_idx
    ON web_refresh_sessions (idle_expires_at);

CREATE TABLE IF NOT EXISTS web_access_tokens (
    token_hash text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    session_hash text NOT NULL REFERENCES web_refresh_sessions(session_hash) ON DELETE CASCADE,
    parent_token_hash text NOT NULL REFERENCES user_tokens(token_hash) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS web_access_tokens_session_hash_idx
    ON web_access_tokens (session_hash);

CREATE INDEX IF NOT EXISTS web_access_tokens_parent_token_hash_idx
    ON web_access_tokens (parent_token_hash);

CREATE INDEX IF NOT EXISTS web_access_tokens_expires_at_idx
    ON web_access_tokens (expires_at);
