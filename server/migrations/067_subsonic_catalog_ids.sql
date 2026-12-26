-- OpenSubsonic catalog ID cache and normalized open-name lookup index (W3A-H2A).
-- Stores issued deterministic UUIDs so resolve_visible_tracks_batch resolves by PK in O(1).

CREATE TABLE IF NOT EXISTS subsonic_catalog_ids (
    kind text NOT NULL,
    id uuid NOT NULL,
    artist_key text NOT NULL DEFAULT '',
    album_key text NOT NULL DEFAULT '',
    title_key text NOT NULL DEFAULT '',
    canonical_key text NOT NULL DEFAULT '',
    PRIMARY KEY (kind, id)
);

CREATE INDEX IF NOT EXISTS catalog_open_names_norm_idx
    ON catalog_open_names (
        btrim(regexp_replace(
            replace(replace(lower(name), 'ё', 'е'), '&', ' and '),
            '[^[:alnum:]_]+', ' ', 'g'
        ))
    )
    WHERE listed;
