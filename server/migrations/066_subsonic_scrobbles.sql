-- OpenSubsonic scrobble deduplication log (W3A-07B, P0-F).
-- Tracks deterministic event_id per user to prevent duplicate listen inserts on retries.

CREATE TABLE IF NOT EXISTS subsonic_scrobbles (
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_id uuid NOT NULL,
    track_id uuid NOT NULL,
    played_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, event_id)
);
