-- Indexes to accelerate OpenSubsonic search3 (P1-03) and single-track resolve (P1-04)
-- on large (~1M+ track) catalogs and large user listening histories.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- Substring search (ILIKE '%...%') on catalog artist and track titles
CREATE INDEX IF NOT EXISTS catalog_tracks_artist_trgm
    ON catalog_tracks USING gin (artist gin_trgm_ops);

CREATE INDEX IF NOT EXISTS catalog_tracks_title_trgm
    ON catalog_tracks USING gin (title gin_trgm_ops);

-- Fast cover-URL join from mb_release_group.mbid -> tracks without scanning mb_track
CREATE INDEX IF NOT EXISTS tracks_cover_artwork_url_idx
    ON tracks (artwork_url)
    WHERE artwork_url LIKE '/v1/covers/%' AND length(artwork_url) = 47;

-- Fast LATERAL top-genre lookup per artist_key (avoids full catalog_artists scan)
CREATE INDEX IF NOT EXISTS catalog_artists_key_pop_idx
    ON catalog_artists (artist_key, popularity DESC, genre);

-- O(1) personal history lookup for single-track resolve & listen_stats regardless of history size
CREATE INDEX IF NOT EXISTS listens_user_canonical_idx
    ON listens (user_id, canonical_key);

CREATE INDEX IF NOT EXISTS listens_user_track_id_idx
    ON listens (user_id, track_id)
    WHERE track_id IS NOT NULL;
