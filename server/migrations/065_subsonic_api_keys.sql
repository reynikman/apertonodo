CREATE TABLE IF NOT EXISTS subsonic_api_keys (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    key_hash text UNIQUE NOT NULL,
    label text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS subsonic_api_keys_user_idx ON subsonic_api_keys (user_id, revoked_at);
