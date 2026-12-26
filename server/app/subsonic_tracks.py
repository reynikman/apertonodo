"""Unified OpenSubsonic library-scope queries and fixture fallback."""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import asyncpg

from app.canonical import canonical_key
from app.names import norm
from app.subsonic import SubsonicContext
from app.subsonic_models import (
    SUBSONIC_ID_NAMESPACE,
    AlbumRecord,
    ArtistRecord,
    TrackRecord,
    album_id,
    deterministic_album_uuid,
    deterministic_artist_uuid,
    deterministic_track_uuid,
    parse_track_id,
)

__all__ = [
    "LIBRARY_SCOPE_SQL",
    "list_visible_artists",
    "get_visible_artist",
    "get_visible_album",
    "list_visible_albums",
    "list_visible_genres",
    "list_random_visible_tracks",
    "search_visible",
    "resolve_visible_tracks_batch",
    "resolve_visible_track",
    "list_visible_artist_tracks",
    "list_visible_scoped_by_keys",
]


def _norm_name_sql(expr: str) -> str:
    """SQL equivalent of app.names.norm() for catalog_open_names matching."""
    return (
        f"btrim(regexp_replace(replace(replace(lower({expr}), 'ё', 'е'), '&', ' and '), "
        "'[^[:alnum:]_]+', ' ', 'g'))"
    )


_NORM_OPEN_NAME_SQL = _norm_name_sql("con.name")

# Single executable library-scope predicate for all OpenSubsonic modules.
# A row is visible to $1 (user_id) iff:
#   1. Open playable catalog: (ct.artist_key, ct.title_key) is in catalog_tracks
#      AND ct.artist_key matches a listed row in catalog_open_names normalized
#      to artist_key (never by raw display name). `catalog_artists` and `tracks`
#      are ONLY LEFT JOINed for metadata and never grant access on their own.
#   2. Personal library of $1: favorites, ratings, playlists+playlist_items,
#      listens, or downloads strictly WHERE user_id = $1::uuid.
LIBRARY_SCOPE_SQL = (
    """
WITH open_keys AS (
    SELECT DISTINCT
        """
    + _NORM_OPEN_NAME_SQL
    + """ AS artist_key
    FROM catalog_open_names con
    WHERE con.listed
),"""
) + """
artist_genres AS (
    SELECT
        ca.artist_key,
        (array_agg(ca.genre ORDER BY ca.popularity DESC, ca.genre))[1] AS genre
    FROM catalog_artists ca
    INNER JOIN open_keys ok ON ok.artist_key = ca.artist_key
    GROUP BY ca.artist_key
),
catalog_rows AS (
    SELECT
        ct.artist_key || '|' || ct.title_key AS canonical_key,
        ct.artist_key AS artist_key,
        ct.artist AS artist,
        ct.title AS title,
        t.id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        ag.genre AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        ct.weight AS weight,
        NULL::timestamptz AS created_at,
        1 AS source_rank
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    LEFT JOIN artist_genres ag ON ag.artist_key = ct.artist_key
    LEFT JOIN LATERAL (
        SELECT tr.id, tr.duration_ms, tr.artwork_url
        FROM tracks tr
        WHERE tr.canonical_key = (ct.artist_key || '|' || ct.title_key)
        ORDER BY tr.id
        LIMIT 1
    ) t ON true
),
personal_rows AS (
    SELECT
        f.canonical_key,
        NULL::text AS artist_key,
        f.artist,
        f.title,
        f.track_id AS track_uuid,
        f.duration_ms,
        NULL::text AS genre,
        NULLIF(f.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        f.added_at AS created_at,
        2 AS source_rank
    FROM favorites f
    WHERE f.user_id = $1::uuid
    UNION ALL
    SELECT
        r.canonical_key,
        NULL::text AS artist_key,
        r.artist,
        r.title,
        r.track_id AS track_uuid,
        r.duration_ms,
        NULL::text AS genre,
        NULL::text AS artwork_url,
        0::bigint AS weight,
        r.rated_at AS created_at,
        3 AS source_rank
    FROM ratings r
    WHERE r.user_id = $1::uuid
    UNION ALL
    SELECT
        pi.canonical_key,
        NULL::text AS artist_key,
        pi.artist,
        pi.title,
        pi.track_id AS track_uuid,
        pi.duration_ms,
        NULL::text AS genre,
        NULLIF(pi.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        p.created_at AS created_at,
        4 AS source_rank
    FROM playlists p
    INNER JOIN playlist_items pi ON pi.playlist_id = p.id
    WHERE p.user_id = $1::uuid
    UNION ALL
    SELECT
        l.canonical_key,
        NULL::text AS artist_key,
        l.artist,
        l.title,
        l.track_id AS track_uuid,
        l.duration_ms,
        NULL::text AS genre,
        NULLIF(l.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        l.played_at AS created_at,
        5 AS source_rank
    FROM listens l
    WHERE l.user_id = $1::uuid
    UNION ALL
    SELECT
        COALESCE(t.canonical_key, d.track_id::text) AS canonical_key,
        NULL::text AS artist_key,
        COALESCE(t.artist, '') AS artist,
        COALESCE(t.title, '') AS title,
        d.track_id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        NULL::text AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        d.created_at AS created_at,
        6 AS source_rank
    FROM downloads d
    LEFT JOIN tracks t ON t.id = d.track_id
    WHERE d.user_id = $1::uuid
),
all_rows AS (
    SELECT * FROM catalog_rows
    UNION ALL
    SELECT * FROM personal_rows
),
chosen AS (
    SELECT DISTINCT ON (canonical_key)
        canonical_key,
        artist_key,
        artist,
        title,
        track_uuid,
        duration_ms,
        genre,
        artwork_url,
        weight,
        created_at
    FROM all_rows
    ORDER BY
        canonical_key,
        (track_uuid IS NOT NULL) DESC,
        (artist <> '' AND title <> '') DESC,
        (genre IS NOT NULL) DESC,
        (duration_ms > 0) DESC,
        source_rank ASC
),
alias_ids AS (
    SELECT
        canonical_key,
        array_agg(DISTINCT track_uuid) FILTER (WHERE track_uuid IS NOT NULL) AS track_uuids
    FROM all_rows
    GROUP BY canonical_key
),
fav_stats AS (
    SELECT f.canonical_key, f.added_at AS starred_at
    FROM favorites f
    WHERE f.user_id = $1::uuid
),
rating_stats AS (
    SELECT r.canonical_key, r.stars::integer AS user_rating
    FROM ratings r
    WHERE r.user_id = $1::uuid AND r.stars > 0 AND NOT r.disliked
),
listen_stats AS (
    SELECT
        l.canonical_key,
        COUNT(l.id)::integer AS play_count,
        MAX(l.played_at) AS last_played_at
    FROM listens l
    WHERE l.user_id = $1::uuid
    GROUP BY l.canonical_key
)
SELECT
    c.canonical_key,
    c.artist_key,
    c.artist,
    c.title,
    c.track_uuid,
    COALESCE(ai.track_uuids, ARRAY[]::uuid[]) AS track_uuids,
    mb.album_uuid,
    mb.album,
    mb.year AS album_year,
    mb.track_no,
    mb.disc_no,
    c.duration_ms,
    c.genre,
    c.artwork_url,
    c.weight,
    c.created_at,
    fs.starred_at,
    rs.user_rating,
    COALESCE(ls.play_count, 0) AS play_count,
    ls.last_played_at
FROM chosen c
LEFT JOIN alias_ids ai ON ai.canonical_key = c.canonical_key
LEFT JOIN fav_stats fs ON fs.canonical_key = c.canonical_key
LEFT JOIN rating_stats rs ON rs.canonical_key = c.canonical_key
LEFT JOIN listen_stats ls ON ls.canonical_key = c.canonical_key
LEFT JOIN LATERAL (
    SELECT
        rg.mbid AS album_uuid,
        rg.title AS album,
        CASE
            WHEN COALESCE(NULLIF(rg.first_date, ''), r.date) ~ '^[0-9]{4}'
            THEN substr(COALESCE(NULLIF(rg.first_date, ''), r.date), 1, 4)::integer
        END AS year,
        mt.position AS track_no,
        mm.position AS disc_no
    FROM (
        SELECT mt0.medium_id, mt0.position, 0 AS src_prio
        FROM mb_track mt0
        WHERE mt0.recording_mbid = c.track_uuid
        UNION ALL
        SELECT mt1.medium_id, mt1.position, 1 AS src_prio
        FROM mb_track mt1
        WHERE mt1.mbid = c.track_uuid
    ) mt
    INNER JOIN mb_medium mm ON mm.id = mt.medium_id
    INNER JOIN mb_release r ON r.mbid = mm.release_mbid
    INNER JOIN mb_release_group rg ON rg.mbid = r.group_mbid
    ORDER BY
        mt.src_prio ASC,
        (r.status = 'Official') DESC NULLS LAST,
        (rg.primary_type = 'Album') DESC NULLS LAST,
        COALESCE(NULLIF(rg.first_date, ''), r.date) NULLS LAST,
        rg.mbid,
        mm.position,
        mt.position
    LIMIT 1
) mb ON c.track_uuid IS NOT NULL
ORDER BY c.artist_key NULLS LAST, c.artist, c.title, c.canonical_key
"""


_PERSIST_CATALOG_IDS_SQL = """
INSERT INTO subsonic_catalog_ids (kind, id, artist_key, album_key, title_key, canonical_key)
SELECT u.kind, u.id, u.artist_key, u.album_key, u.title_key, u.canonical_key
FROM unnest(
    $1::text[],
    $2::uuid[],
    $3::text[],
    $4::text[],
    $5::text[],
    $6::text[]
) AS u(kind, id, artist_key, album_key, title_key, canonical_key)
WHERE EXISTS (
    SELECT 1
    FROM catalog_tracks ct
    WHERE ct.artist_key = u.artist_key
      AND (u.title_key = '' OR ct.title_key = u.title_key)
)
AND NOT EXISTS (
    SELECT 1
    FROM subsonic_catalog_ids s
    WHERE s.kind = u.kind AND s.id = u.id
)
ON CONFLICT (kind, id) DO NOTHING
"""

_RESOLVE_BATCH_SQL = ("""
WITH matched_uuids AS (
    SELECT tr.canonical_key, tr.id AS track_uuid
    FROM tracks tr
    WHERE tr.id = ANY($2::uuid[])
      AND tr.canonical_key <> ''
    UNION
    SELECT sci.canonical_key, sci.id AS track_uuid
    FROM subsonic_catalog_ids sci
    WHERE sci.kind = 'track'
      AND sci.id = ANY($2::uuid[])
      AND sci.canonical_key <> ''
    UNION
    SELECT f.canonical_key, f.track_id AS track_uuid
    FROM favorites f
    WHERE f.user_id = $1::uuid
      AND f.track_id = ANY($2::uuid[])
      AND f.canonical_key <> ''
    UNION
    SELECT r.canonical_key, r.track_id AS track_uuid
    FROM ratings r
    WHERE r.user_id = $1::uuid
      AND r.track_id = ANY($2::uuid[])
      AND r.canonical_key <> ''
    UNION
    SELECT pi.canonical_key, pi.track_id AS track_uuid
    FROM playlists p
    INNER JOIN playlist_items pi ON pi.playlist_id = p.id
    WHERE p.user_id = $1::uuid
      AND pi.track_id = ANY($2::uuid[])
      AND pi.canonical_key <> ''
    UNION
    SELECT l.canonical_key, l.track_id AS track_uuid
    FROM listens l
    WHERE l.user_id = $1::uuid
      AND l.track_id = ANY($2::uuid[])
      AND l.canonical_key <> ''
    UNION
    SELECT
        COALESCE(t.canonical_key, d.track_id::text) AS canonical_key,
        d.track_id AS track_uuid
    FROM downloads d
    LEFT JOIN tracks t ON t.id = d.track_id
    WHERE d.user_id = $1::uuid
      AND d.track_id = ANY($2::uuid[])
),
candidate_keys AS (
    SELECT mu.canonical_key
    FROM matched_uuids mu
    WHERE mu.canonical_key <> ''
    UNION
    SELECT ck
    FROM unnest($3::text[]) AS ck
    WHERE ck <> ''
),
personal_all AS (
    SELECT
        f.canonical_key,
        NULL::text AS artist_key,
        f.artist,
        f.title,
        f.track_id AS track_uuid,
        f.duration_ms,
        NULL::text AS genre,
        NULLIF(f.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        f.added_at AS created_at,
        2 AS source_rank
    FROM favorites f
    WHERE f.user_id = $1::uuid
      AND f.canonical_key IN (SELECT canonical_key FROM candidate_keys)
    UNION ALL
    SELECT
        r.canonical_key,
        NULL::text AS artist_key,
        r.artist,
        r.title,
        r.track_id AS track_uuid,
        r.duration_ms,
        NULL::text AS genre,
        NULL::text AS artwork_url,
        0::bigint AS weight,
        r.rated_at AS created_at,
        3 AS source_rank
    FROM ratings r
    WHERE r.user_id = $1::uuid
      AND r.canonical_key IN (SELECT canonical_key FROM candidate_keys)
    UNION ALL
    SELECT
        pi.canonical_key,
        NULL::text AS artist_key,
        pi.artist,
        pi.title,
        pi.track_id AS track_uuid,
        pi.duration_ms,
        NULL::text AS genre,
        NULLIF(pi.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        p.created_at AS created_at,
        4 AS source_rank
    FROM playlists p
    INNER JOIN playlist_items pi ON pi.playlist_id = p.id
    WHERE p.user_id = $1::uuid
      AND pi.canonical_key IN (SELECT canonical_key FROM candidate_keys)
    UNION ALL
    SELECT
        l.canonical_key,
        NULL::text AS artist_key,
        l.artist,
        l.title,
        l.track_id AS track_uuid,
        l.duration_ms,
        NULL::text AS genre,
        NULLIF(l.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        l.played_at AS created_at,
        5 AS source_rank
    FROM candidate_keys ck
    CROSS JOIN LATERAL (
        SELECT l.canonical_key, l.artist, l.title, l.track_id, l.duration_ms, l.artwork_url, l.played_at
        FROM listens l
        WHERE l.user_id = $1::uuid
          AND l.canonical_key = ck.canonical_key
        OFFSET 0
    ) l
    UNION ALL
    SELECT
        COALESCE(t.canonical_key, d.track_id::text) AS canonical_key,
        NULL::text AS artist_key,
        COALESCE(t.artist, '') AS artist,
        COALESCE(t.title, '') AS title,
        d.track_id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        NULL::text AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        d.created_at AS created_at,
        6 AS source_rank
    FROM downloads d
    LEFT JOIN tracks t ON t.id = d.track_id
    WHERE d.user_id = $1::uuid
      AND (
          d.track_id = ANY($2::uuid[])
          OR COALESCE(t.canonical_key, d.track_id::text) IN (SELECT canonical_key FROM candidate_keys)
      )
),
candidate_pairs AS (
    SELECT sci.artist_key, sci.title_key
    FROM subsonic_catalog_ids sci
    WHERE sci.kind = 'track'
      AND sci.id = ANY($2::uuid[])
      AND sci.artist_key <> ''
      AND sci.title_key <> ''
    UNION
    SELECT
        split_part(ck.canonical_key, '|', 1) AS artist_key,
        substr(ck.canonical_key, position('|' IN ck.canonical_key) + 1) AS title_key
    FROM candidate_keys ck
    WHERE position('|' IN ck.canonical_key) > 0
    UNION
    SELECT
        left(ck.canonical_key, pos.idx - 1) AS artist_key,
        substr(ck.canonical_key, pos.idx + 1) AS title_key
    FROM candidate_keys ck
    CROSS JOIN LATERAL (
        SELECT i AS idx
        FROM generate_series(
            position('|' IN ck.canonical_key) + 1,
            length(ck.canonical_key)
        ) AS g(i)
        WHERE substr(ck.canonical_key, i, 1) = '|'
    ) pos
    WHERE position('|' IN substr(ck.canonical_key, position('|' IN ck.canonical_key) + 1)) > 0
),
catalog_rows AS (
    SELECT
        ct.artist_key || '|' || ct.title_key AS canonical_key,
        ct.artist_key AS artist_key,
        ct.artist AS artist,
        ct.title AS title,
        t.id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        ag.genre AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        ct.weight AS weight,
        NULL::timestamptz AS created_at,
        1 AS source_rank
    FROM candidate_pairs cp
    INNER JOIN catalog_tracks ct
        ON ct.artist_key = cp.artist_key
       AND ct.title_key = cp.title_key
    LEFT JOIN LATERAL (
        SELECT ca.genre
        FROM catalog_artists ca
        WHERE ca.artist_key = ct.artist_key
        ORDER BY ca.popularity DESC, ca.genre
        LIMIT 1
    ) ag ON true
    LEFT JOIN LATERAL (
        SELECT tr.id, tr.duration_ms, tr.artwork_url
        FROM tracks tr
        WHERE tr.canonical_key = ct.artist_key || '|' || ct.title_key
        ORDER BY tr.id
        LIMIT 1
    ) t ON true
    WHERE position('|' IN cp.artist_key || '|' || cp.title_key) > 0
      AND EXISTS (
          SELECT 1
          FROM catalog_open_names con
          WHERE con.listed
            AND """
+ _NORM_OPEN_NAME_SQL
+ """ = ct.artist_key
      )
),
all_rows AS (
    SELECT * FROM catalog_rows
    UNION ALL
    SELECT * FROM personal_all
),
chosen AS (
    SELECT DISTINCT ON (canonical_key)
        canonical_key,
        artist_key,
        artist,
        title,
        track_uuid,
        duration_ms,
        genre,
        artwork_url,
        weight,
        created_at
    FROM all_rows
    ORDER BY
        canonical_key,
        (track_uuid IS NOT NULL) DESC,
        (artist <> '' AND title <> '') DESC,
        (genre IS NOT NULL) DESC,
        (duration_ms > 0) DESC,
        source_rank ASC
),
alias_ids AS (
    SELECT
        canonical_key,
        array_agg(DISTINCT track_uuid) FILTER (WHERE track_uuid IS NOT NULL) AS track_uuids
    FROM (
        SELECT canonical_key, track_uuid FROM all_rows
        UNION ALL
        SELECT canonical_key, track_uuid FROM matched_uuids
    ) src
    GROUP BY canonical_key
),
fav_stats AS (
    SELECT f.canonical_key, f.added_at AS starred_at
    FROM favorites f
    WHERE f.user_id = $1::uuid
      AND f.canonical_key IN (SELECT canonical_key FROM chosen)
),
rating_stats AS (
    SELECT r.canonical_key, r.stars::integer AS user_rating
    FROM ratings r
    WHERE r.user_id = $1::uuid
      AND r.stars > 0
      AND NOT r.disliked
      AND r.canonical_key IN (SELECT canonical_key FROM chosen)
)
SELECT
    c.canonical_key,
    c.artist_key,
    c.artist,
    c.title,
    c.track_uuid,
    COALESCE(ai.track_uuids, ARRAY[]::uuid[]) AS track_uuids,
    mb.album_uuid,
    mb.album,
    mb.year AS album_year,
    mb.track_no,
    mb.disc_no,
    c.duration_ms,
    c.genre,
    c.artwork_url,
    c.weight,
    c.created_at,
    fs.starred_at,
    rs.user_rating,
    COALESCE(ls.play_count, 0) AS play_count,
    ls.last_played_at
FROM chosen c
LEFT JOIN alias_ids ai ON ai.canonical_key = c.canonical_key
LEFT JOIN fav_stats fs ON fs.canonical_key = c.canonical_key
LEFT JOIN rating_stats rs ON rs.canonical_key = c.canonical_key
LEFT JOIN LATERAL (
    SELECT
        COUNT(l.id)::integer AS play_count,
        MAX(l.played_at) AS last_played_at
    FROM listens l
    WHERE l.user_id = $1::uuid
      AND l.canonical_key = c.canonical_key
) ls ON true
LEFT JOIN LATERAL (
    SELECT
        rg.mbid AS album_uuid,
        rg.title AS album,
        CASE
            WHEN COALESCE(NULLIF(rg.first_date, ''), r.date) ~ '^[0-9]{4}'
            THEN substr(COALESCE(NULLIF(rg.first_date, ''), r.date), 1, 4)::integer
        END AS year,
        mt.position AS track_no,
        mm.position AS disc_no
    FROM (
        SELECT mt0.medium_id, mt0.position, 0 AS src_prio
        FROM mb_track mt0
        WHERE mt0.recording_mbid = c.track_uuid
        UNION ALL
        SELECT mt1.medium_id, mt1.position, 1 AS src_prio
        FROM mb_track mt1
        WHERE mt1.mbid = c.track_uuid
    ) mt
    INNER JOIN mb_medium mm ON mm.id = mt.medium_id
    INNER JOIN mb_release r ON r.mbid = mm.release_mbid
    INNER JOIN mb_release_group rg ON rg.mbid = r.group_mbid
    ORDER BY
        mt.src_prio ASC,
        (r.status = 'Official') DESC NULLS LAST,
        (rg.primary_type = 'Album') DESC NULLS LAST,
        COALESCE(NULLIF(rg.first_date, ''), r.date) NULLS LAST,
        rg.mbid,
        mm.position,
        mt.position
    LIMIT 1
) mb ON c.track_uuid IS NOT NULL
""")

_REGISTERED_TRACK_IDS_SQL = """
SELECT id
FROM subsonic_catalog_ids
WHERE kind = 'track'
  AND id = ANY($1::uuid[])
"""

_PERSONAL_UNTRACKED_KEYS_SQL = """
SELECT DISTINCT canonical_key
FROM (
    SELECT f.canonical_key FROM favorites f WHERE f.user_id = $1::uuid AND f.canonical_key <> ''
    UNION ALL
    SELECT r.canonical_key FROM ratings r WHERE r.user_id = $1::uuid AND r.canonical_key <> ''
    UNION ALL
    SELECT pi.canonical_key
    FROM playlists p
    INNER JOIN playlist_items pi ON pi.playlist_id = p.id
    WHERE p.user_id = $1::uuid AND pi.canonical_key <> ''
    UNION ALL
    SELECT l.canonical_key FROM listens l WHERE l.user_id = $1::uuid AND l.canonical_key <> ''
    UNION ALL
    SELECT COALESCE(t.canonical_key, d.track_id::text) AS canonical_key
    FROM downloads d
    LEFT JOIN tracks t ON t.id = d.track_id
    WHERE d.user_id = $1::uuid
      AND COALESCE(t.canonical_key, d.track_id::text) <> ''
) src
"""

_SMALL_DB_COUNT_SQL = "SELECT count(*) FROM (SELECT 1 FROM catalog_tracks LIMIT 5001) s"

_SMALL_DB_CATALOG_KEYS_SQL = (
    """
SELECT ct.artist_key, ct.title_key
FROM catalog_tracks ct
WHERE EXISTS (
    SELECT 1
    FROM catalog_open_names con
    WHERE con.listed
      AND """
    + _NORM_OPEN_NAME_SQL
    + """ = ct.artist_key
)
"""
)

_SMALL_DB_OPEN_KEYS_SQL = f"""
SELECT DISTINCT
    {_NORM_OPEN_NAME_SQL} AS artist_key
FROM catalog_open_names con
WHERE con.listed
"""

_MAX_SQL_OFFSET = (1 << 63) - 1

_IS_LARGE_CATALOG_CTE = """is_large AS MATERIALIZED (
    SELECT EXISTS (SELECT 1 FROM catalog_tracks OFFSET 5000 LIMIT 1) AS v
)"""

_COVER_ALBUM_UUID_COND = "t.artwork_url LIKE '/v1/covers/%' AND length(t.artwork_url) = 47"

_OPEN_KEYS_CTE = f"""open_keys AS MATERIALIZED (
    SELECT DISTINCT
        {_NORM_OPEN_NAME_SQL} AS artist_key
    FROM catalog_open_names con
    WHERE con.listed
)"""

_ARTIST_GENRES_CTE = """artist_genres AS (
    SELECT
        ca.artist_key,
        (array_agg(ca.genre ORDER BY ca.popularity DESC, ca.genre))[1] AS genre
    FROM catalog_artists ca
    INNER JOIN open_keys ok ON ok.artist_key = ca.artist_key
    GROUP BY ca.artist_key
)"""

_PERSONAL_ROWS_SQL = """SELECT
        f.canonical_key,
        NULL::text AS artist_key,
        f.artist,
        f.title,
        f.track_id AS track_uuid,
        f.duration_ms,
        NULL::text AS genre,
        NULLIF(f.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        f.added_at AS created_at,
        2 AS source_rank
    FROM favorites f
    WHERE f.user_id = $1::uuid
    UNION ALL
    SELECT
        r.canonical_key,
        NULL::text AS artist_key,
        r.artist,
        r.title,
        r.track_id AS track_uuid,
        r.duration_ms,
        NULL::text AS genre,
        NULL::text AS artwork_url,
        0::bigint AS weight,
        r.rated_at AS created_at,
        3 AS source_rank
    FROM ratings r
    WHERE r.user_id = $1::uuid
    UNION ALL
    SELECT
        pi.canonical_key,
        NULL::text AS artist_key,
        pi.artist,
        pi.title,
        pi.track_id AS track_uuid,
        pi.duration_ms,
        NULL::text AS genre,
        NULLIF(pi.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        p.created_at AS created_at,
        4 AS source_rank
    FROM playlists p
    INNER JOIN playlist_items pi ON pi.playlist_id = p.id
    WHERE p.user_id = $1::uuid
    UNION ALL
    SELECT
        l.canonical_key,
        NULL::text AS artist_key,
        l.artist,
        l.title,
        l.track_id AS track_uuid,
        l.duration_ms,
        NULL::text AS genre,
        NULLIF(l.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        l.played_at AS created_at,
        5 AS source_rank
    FROM listens l
    WHERE l.user_id = $1::uuid
    UNION ALL
    SELECT
        COALESCE(t.canonical_key, d.track_id::text) AS canonical_key,
        NULL::text AS artist_key,
        COALESCE(t.artist, '') AS artist,
        COALESCE(t.title, '') AS title,
        d.track_id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        NULL::text AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        d.created_at AS created_at,
        6 AS source_rank
    FROM downloads d
    LEFT JOIN tracks t ON t.id = d.track_id
    WHERE d.user_id = $1::uuid"""

_MB_LATERAL_JOIN_SQL = """LEFT JOIN LATERAL (
    SELECT
        rg.mbid AS album_uuid,
        rg.title AS album,
        CASE
            WHEN COALESCE(NULLIF(rg.first_date, ''), r.date) ~ '^[0-9]{4}'
            THEN substr(COALESCE(NULLIF(rg.first_date, ''), r.date), 1, 4)::integer
        END AS year,
        mt.position AS track_no,
        mm.position AS disc_no
    FROM (
        SELECT mt0.medium_id, mt0.position, 0 AS src_prio
        FROM mb_track mt0
        WHERE mt0.recording_mbid = c.track_uuid
        UNION ALL
        SELECT mt1.medium_id, mt1.position, 1 AS src_prio
        FROM mb_track mt1
        WHERE mt1.mbid = c.track_uuid
    ) mt
    INNER JOIN mb_medium mm ON mm.id = mt.medium_id
    INNER JOIN mb_release r ON r.mbid = mm.release_mbid
    INNER JOIN mb_release_group rg ON rg.mbid = r.group_mbid
    ORDER BY
        mt.src_prio ASC,
        (r.status = 'Official') DESC NULLS LAST,
        (rg.primary_type = 'Album') DESC NULLS LAST,
        COALESCE(NULLIF(rg.first_date, ''), r.date) NULLS LAST,
        rg.mbid,
        mm.position,
        mt.position
    LIMIT 1
) mb ON c.track_uuid IS NOT NULL"""

def _eff_artist_key_sql(alias: str, *, has_artist_key: bool = True) -> str:
    ak_part = f"    NULLIF({alias}.artist_key, ''),\n" if has_artist_key else ""
    return (
        "COALESCE(\n"
        f"{ak_part}"
        f"    CASE\n"
        f"        WHEN position('|' IN {alias}.canonical_key) > 0\n"
        f"        THEN NULLIF(btrim(split_part({alias}.canonical_key, '|', 1)), '')\n"
        f"    END,\n"
        f"    NULLIF({_norm_name_sql(f'{alias}.artist')}, ''),\n"
        f"    {alias}.canonical_key\n"
        ")"
    )


_EFF_ARTIST_KEY_SQL = _eff_artist_key_sql("c")
_EFF_PERSONAL_ARTIST_KEY_SQL = _eff_artist_key_sql("p", has_artist_key=False)
_SUBSONIC_NS_HEX = SUBSONIC_ID_NAMESPACE.hex


def _pg_sha1_block_words_sql(padded_expr: str, blk_expr: str) -> str:
    base = f"({blk_expr}) * 64"
    words = []
    for idx in range(16):
        off = idx * 4
        words.append(
            f"((get_byte({padded_expr}, {base} + {off})::bigint << 24) | "
            f"(get_byte({padded_expr}, {base} + {off + 1})::bigint << 16) | "
            f"(get_byte({padded_expr}, {base} + {off + 2})::bigint << 8) | "
            f"get_byte({padded_expr}, {base} + {off + 3})::bigint)"
        )
    return "ARRAY[\n            " + ",\n            ".join(words) + "\n        ]::bigint[]"


def _sql_uuid5_expr(name_expr: str) -> str:
    """Compute exact RFC 4122 uuid5(SUBSONIC_ID_NAMESPACE, name_expr) in pure PostgreSQL SQL."""
    m = 4294967295
    w0 = _pg_sha1_block_words_sql("s.padded", "0")
    wn = _pg_sha1_block_words_sql("r.padded", "r.blk + 1")
    return (
        f"(WITH RECURSIVE sha_in AS (\n"
        f"        SELECT\n"
        f"            m.msg || decode('80', 'hex') ||\n"
        f"            decode(repeat('00', ((55 - (octet_length(m.msg) % 64) + 64) % 64)::integer), 'hex') ||\n"
        f"            decode(lpad(to_hex(octet_length(m.msg)::bigint * 8), 16, '0'), 'hex') AS padded\n"
        f"        FROM (SELECT decode('{_SUBSONIC_NS_HEX}', 'hex') || convert_to(({name_expr}), 'UTF8') AS msg) m\n"
        f"    ), sha_r AS (\n"
        f"        SELECT\n"
        f"            s.padded,\n"
        f"            (octet_length(s.padded) / 64)::integer AS n_blocks,\n"
        f"            0::integer AS blk,\n"
        f"            0::integer AS t,\n"
        f"            1732584193::bigint AS h0,\n"
        f"            4023233417::bigint AS h1,\n"
        f"            2562383102::bigint AS h2,\n"
        f"            271733878::bigint AS h3,\n"
        f"            3285377520::bigint AS h4,\n"
        f"            1732584193::bigint AS a,\n"
        f"            4023233417::bigint AS b,\n"
        f"            2562383102::bigint AS c,\n"
        f"            271733878::bigint AS d,\n"
        f"            3285377520::bigint AS e,\n"
        f"            {w0} AS w\n"
        f"        FROM sha_in s\n"
        f"        UNION ALL\n"
        f"        SELECT\n"
        f"            r.padded,\n"
        f"            r.n_blocks,\n"
        f"            CASE WHEN r.t < 79 THEN r.blk ELSE r.blk + 1 END,\n"
        f"            CASE WHEN r.t < 79 THEN r.t + 1 ELSE 0 END,\n"
        f"            CASE WHEN r.t < 79 THEN r.h0 ELSE (r.h0 + s2.temp) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN r.h1 ELSE (r.h1 + r.a) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN r.h2 ELSE (r.h2 + (((r.b << 30) | (r.b >> 2)) & {m})) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN r.h3 ELSE (r.h3 + r.c) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN r.h4 ELSE (r.h4 + r.d) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN s2.temp ELSE (r.h0 + s2.temp) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN r.a ELSE (r.h1 + r.a) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN (((r.b << 30) | (r.b >> 2)) & {m}) ELSE (r.h2 + (((r.b << 30) | (r.b >> 2)) & {m})) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN r.c ELSE (r.h3 + r.c) & {m} END,\n"
        f"            CASE WHEN r.t < 79 THEN r.d ELSE (r.h4 + r.d) & {m} END,\n"
        f"            CASE\n"
        f"                WHEN r.t < 16 THEN r.w\n"
        f"                WHEN r.t < 79 THEN r.w[2:16] || s1.w_cur\n"
        f"                WHEN r.blk + 1 < r.n_blocks THEN {wn}\n"
        f"                ELSE r.w\n"
        f"            END\n"
        f"        FROM sha_r r\n"
        f"        CROSS JOIN LATERAL (\n"
        f"            SELECT\n"
        f"                CASE WHEN r.t < 16 THEN r.w[r.t + 1]\n"
        f"                     ELSE (((r.w[14] # r.w[9] # r.w[3] # r.w[1]) << 1) | ((r.w[14] # r.w[9] # r.w[3] # r.w[1]) >> 31)) & {m}\n"
        f"                END AS w_cur,\n"
        f"                CASE\n"
        f"                    WHEN r.t < 20 THEN (r.b & r.c) | ((~r.b & {m}) & r.d)\n"
        f"                    WHEN r.t < 40 THEN r.b # r.c # r.d\n"
        f"                    WHEN r.t < 60 THEN (r.b & r.c) | (r.b & r.d) | (r.c & r.d)\n"
        f"                    ELSE r.b # r.c # r.d\n"
        f"                END AS f,\n"
        f"                CASE\n"
        f"                    WHEN r.t < 20 THEN 1518500249::bigint\n"
        f"                    WHEN r.t < 40 THEN 1859775393::bigint\n"
        f"                    WHEN r.t < 60 THEN 2400959708::bigint\n"
        f"                    ELSE 3395469782::bigint\n"
        f"                END AS k\n"
        f"        ) s1\n"
        f"        CROSS JOIN LATERAL (\n"
        f"            SELECT ((((r.a << 5) | (r.a >> 27)) & {m}) + s1.f + r.e + s1.k + s1.w_cur) & {m} AS temp\n"
        f"        ) s2\n"
        f"        WHERE r.blk < r.n_blocks\n"
        f"    )\n"
        f"    SELECT ((\n"
        f"        lpad(to_hex(h0), 8, '0') ||\n"
        f"        lpad(to_hex((h1 & 4294905855) | 20480), 8, '0') ||\n"
        f"        lpad(to_hex((h2 & 1073741823) | 2147483648), 8, '0') ||\n"
        f"        lpad(to_hex(h3), 8, '0')\n"
        f"    )::uuid)::text\n"
        f"    FROM sha_r\n"
        f"    WHERE blk = n_blocks\n"
        f"    LIMIT 1)"
    )


def _album_tie_id_sql() -> str:
    uuid5_sql = _sql_uuid5_expr("'album:' || a.artist_key || '|'")
    return (
        "CASE\n"
        "        WHEN a.album_uuid IS NOT NULL THEN a.album_uuid::text\n"
        "        WHEN a._tie_cnt <= 1 THEN ''\n"
        f"        ELSE {uuid5_sql}\n"
        "    END"
    )


def _artist_tie_id_sql() -> str:
    uuid5_sql = _sql_uuid5_expr("'artist:' || a.artist_key")
    return (
        "CASE\n"
        "        WHEN a._tie_cnt <= 1 THEN ''\n"
        f"        ELSE {uuid5_sql}\n"
        "    END"
    )


def _track_tie_id_sql() -> str:
    uuid5_sql = _sql_uuid5_expr("'track:' || e.canonical_key")
    return (
        "CASE\n"
        "        WHEN e.track_uuid IS NOT NULL THEN e.track_uuid::text\n"
        "        WHEN e._tie_cnt <= 1 THEN ''\n"
        f"        ELSE {uuid5_sql}\n"
        "    END"
    )


def _build_scoped_cte_sql(
    *,
    extra_ctes: str = "",
    catalog_where: str = "",
    personal_where: str = "",
) -> str:
    """Build parameterized scope CTEs producing `enriched` track rows."""
    extra_block = f"{extra_ctes},\n" if extra_ctes else ""
    cat_where = f"\n    WHERE {catalog_where}" if catalog_where else ""
    per_where = f"\n    WHERE {personal_where}" if personal_where else ""
    return f"""WITH {_OPEN_KEYS_CTE},
{_ARTIST_GENRES_CTE},
personal_raw AS (
    {_PERSONAL_ROWS_SQL}
),
{extra_block}catalog_rows AS (
    SELECT
        ct.artist_key || '|' || ct.title_key AS canonical_key,
        ct.artist_key AS artist_key,
        ct.artist AS artist,
        ct.title AS title,
        t.id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        ag.genre AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        ct.weight AS weight,
        NULL::timestamptz AS created_at,
        1 AS source_rank
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    LEFT JOIN artist_genres ag ON ag.artist_key = ct.artist_key
    LEFT JOIN LATERAL (
        SELECT tr.id, tr.duration_ms, tr.artwork_url
        FROM tracks tr
        WHERE tr.canonical_key = (ct.artist_key || '|' || ct.title_key)
        ORDER BY tr.id
        LIMIT 1
    ) t ON true{cat_where}
),
personal_rows AS (
    SELECT * FROM personal_raw p{per_where}
),
all_rows AS (
    SELECT * FROM catalog_rows
    UNION ALL
    SELECT * FROM personal_rows
),
chosen AS (
    SELECT DISTINCT ON (canonical_key)
        canonical_key,
        artist_key,
        artist,
        title,
        track_uuid,
        duration_ms,
        genre,
        artwork_url,
        weight,
        created_at
    FROM all_rows
    ORDER BY
        canonical_key,
        (track_uuid IS NOT NULL) DESC,
        (artist <> '' AND title <> '') DESC,
        (genre IS NOT NULL) DESC,
        (duration_ms > 0) DESC,
        source_rank ASC
),
fav_stats AS (
    SELECT f.canonical_key, f.added_at AS starred_at
    FROM favorites f
    WHERE f.user_id = $1::uuid
      AND f.canonical_key IN (SELECT canonical_key FROM chosen)
),
rating_stats AS (
    SELECT r.canonical_key, r.stars::integer AS user_rating
    FROM ratings r
    WHERE r.user_id = $1::uuid
      AND r.stars > 0
      AND NOT r.disliked
      AND r.canonical_key IN (SELECT canonical_key FROM chosen)
),
listen_stats AS (
    SELECT
        l.canonical_key,
        COUNT(l.id)::integer AS play_count,
        MAX(l.played_at) AS last_played_at
    FROM listens l
    WHERE l.user_id = $1::uuid
      AND l.canonical_key IN (SELECT canonical_key FROM chosen)
    GROUP BY l.canonical_key
),
enriched AS (
    SELECT
        c.canonical_key,
        {_EFF_ARTIST_KEY_SQL} AS eff_artist_key,
        COALESCE(NULLIF(c.artist, ''), 'Unknown') AS eff_artist_name,
        COALESCE(NULLIF(c.title, ''), c.canonical_key) AS eff_title,
        c.artist_key,
        c.artist,
        c.title,
        c.track_uuid,
        mb.album_uuid,
        mb.album,
        btrim(COALESCE(mb.album, '')) AS raw_album,
        COALESCE(NULLIF(btrim(mb.album), ''), NULLIF(c.artist, ''), 'Unknown') AS eff_album_name,
        COALESCE('mb:' || mb.album_uuid::text, 'det:' || ({_EFF_ARTIST_KEY_SQL})) AS album_group_key,
        mb.year AS album_year,
        mb.track_no,
        mb.disc_no,
        c.duration_ms,
        c.genre,
        c.artwork_url,
        c.weight,
        c.created_at,
        fs.starred_at,
        rs.user_rating,
        COALESCE(ls.play_count, 0) AS play_count,
        ls.last_played_at
    FROM chosen c
    LEFT JOIN fav_stats fs ON fs.canonical_key = c.canonical_key
    LEFT JOIN rating_stats rs ON rs.canonical_key = c.canonical_key
    LEFT JOIN listen_stats ls ON ls.canonical_key = c.canonical_key
    {_MB_LATERAL_JOIN_SQL}
)"""


_LIST_ARTISTS_SQL = (
    "WITH "
    + _IS_LARGE_CATALOG_CTE
    + ",\n"
    + _build_scoped_cte_sql(catalog_where="NOT (SELECT v FROM is_large)", personal_where="NOT (SELECT v FROM is_large)")[5:]
    + f""",
fast_cat_artists AS (
    SELECT
        ct.artist_key AS artist_key,
        (array_agg(ct.artist ORDER BY ct.title_key))[1] AS artist_name
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    WHERE (SELECT v FROM is_large)
    GROUP BY ct.artist_key
),
fast_art_albums AS (
    SELECT
        split_part(t.canonical_key, '|', 1) AS artist_key,
        COUNT(DISTINCT substr(t.artwork_url, 12))::integer AS album_count,
        (array_agg(substr(t.artwork_url, 12)::uuid ORDER BY t.canonical_key))[1] AS cover_album_uuid
    FROM tracks t
    INNER JOIN open_keys ok ON ok.artist_key = split_part(t.canonical_key, '|', 1)
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
    GROUP BY 1
),
fast_personal_artists AS (
    SELECT
        {_EFF_PERSONAL_ARTIST_KEY_SQL} AS artist_key,
        (array_agg(COALESCE(NULLIF(p.artist, ''), 'Unknown') ORDER BY p.canonical_key))[1] AS artist_name,
        bool_or(p.artwork_url IS NOT NULL) AS has_cover
    FROM personal_raw p
    WHERE (SELECT v FROM is_large)
    GROUP BY 1
),
fast_fav_artists AS (
    SELECT
        CASE
            WHEN position('|' IN f.canonical_key) > 0
            THEN NULLIF(btrim(split_part(f.canonical_key, '|', 1)), '')
            ELSE NULLIF({_norm_name_sql("f.artist")}, '')
        END AS artist_key,
        MIN(f.added_at) AS starred_at
    FROM favorites f
    WHERE f.user_id = $1::uuid
      AND (SELECT v FROM is_large)
    GROUP BY 1
),
fast_artists_combined AS (
    SELECT
        COALESCE(ca.artist_key, pa.artist_key) AS artist_key,
        COALESCE(NULLIF(ca.artist_name, ''), NULLIF(pa.artist_name, ''), 'Unknown') AS artist_name,
        GREATEST(COALESCE(aa.album_count, 0), 1)::integer AS album_count,
        aa.cover_album_uuid AS cover_album_uuid,
        (aa.cover_album_uuid IS NOT NULL OR COALESCE(pa.has_cover, false)) AS has_cover,
        fa.starred_at AS starred_at
    FROM fast_cat_artists ca
    FULL OUTER JOIN fast_personal_artists pa ON pa.artist_key = ca.artist_key
    LEFT JOIN fast_art_albums aa ON aa.artist_key = COALESCE(ca.artist_key, pa.artist_key)
    LEFT JOIN fast_fav_artists fa ON fa.artist_key = COALESCE(ca.artist_key, pa.artist_key)
    WHERE (SELECT v FROM is_large)
),
small_artists AS (
    SELECT
        e.eff_artist_key AS artist_key,
        (array_agg(e.eff_artist_name ORDER BY e.canonical_key))[1] AS artist_name,
        COUNT(DISTINCT e.album_group_key)::integer AS album_count,
        (array_agg(e.album_uuid ORDER BY e.canonical_key)
            FILTER (WHERE e.artwork_url IS NOT NULL))[1] AS cover_album_uuid,
        bool_or(e.artwork_url IS NOT NULL) AS has_cover,
        MIN(e.starred_at) AS starred_at
    FROM enriched e
    WHERE NOT (SELECT v FROM is_large)
    GROUP BY e.eff_artist_key
)
SELECT artist_key, artist_name, album_count, cover_album_uuid, has_cover, starred_at
FROM (
    SELECT * FROM small_artists WHERE NOT (SELECT v FROM is_large)
    UNION ALL
    SELECT * FROM fast_artists_combined WHERE (SELECT v FROM is_large)
) combined
ORDER BY lower(artist_name), artist_key
"""
)

_MATCHING_ARTIST_KEYS_CTE = f"""matching_artist_keys AS (
    SELECT DISTINCT ct.artist_key AS artist_key
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    WHERE ct.artist ILIKE $2::text ESCAPE '\\'
    UNION
    SELECT DISTINCT {_EFF_PERSONAL_ARTIST_KEY_SQL} AS artist_key
    FROM personal_raw p
    WHERE p.artist ILIKE $2::text ESCAPE '\\'
)"""

_MATCHING_ALBUM_KEYS_CTE = """matching_album_mb_tracks AS (
    SELECT mt.recording_mbid, mt.mbid
    FROM mb_release_group rg
    INNER JOIN mb_release r ON r.group_mbid = rg.mbid
    INNER JOIN mb_medium mm ON mm.release_mbid = r.mbid
    INNER JOIN mb_track mt ON mt.medium_id = mm.id
    WHERE rg.title ILIKE $2::text ESCAPE '\\'
),
matching_album_keys AS (
    SELECT tr.canonical_key
    FROM matching_album_mb_tracks mmb
    INNER JOIN tracks tr ON tr.id = mmb.recording_mbid
    WHERE mmb.recording_mbid IS NOT NULL AND tr.canonical_key <> ''
    UNION
    SELECT tr.canonical_key
    FROM matching_album_mb_tracks mmb
    INNER JOIN tracks tr ON tr.id = mmb.mbid
    WHERE mmb.mbid IS NOT NULL AND tr.canonical_key <> ''
),
matching_album_track_uuids AS (
    SELECT recording_mbid AS track_uuid
    FROM matching_album_mb_tracks
    WHERE recording_mbid IS NOT NULL
    UNION
    SELECT mbid AS track_uuid
    FROM matching_album_mb_tracks
    WHERE mbid IS NOT NULL
)"""

_MATCHING_ALBUM_SEARCH_CTES = f"""{_MATCHING_ARTIST_KEYS_CTE},
matching_artist_tracks AS (
    SELECT t.id AS track_uuid
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    INNER JOIN tracks t ON t.canonical_key = (ct.artist_key || '|' || ct.title_key)
    WHERE ct.artist ILIKE $2::text ESCAPE '\\'
    UNION
    SELECT p.track_uuid
    FROM personal_raw p
    WHERE p.artist ILIKE $2::text ESCAPE '\\'
      AND p.track_uuid IS NOT NULL
),
matching_album_rgs AS (
    SELECT rg.mbid
    FROM mb_release_group rg
    WHERE rg.title ILIKE $2::text ESCAPE '\\'
    UNION
    SELECT r.group_mbid AS mbid
    FROM (
        SELECT mt0.medium_id
        FROM mb_track mt0
        INNER JOIN matching_artist_tracks mat ON mat.track_uuid = mt0.recording_mbid
        UNION
        SELECT mt1.medium_id
        FROM mb_track mt1
        INNER JOIN matching_artist_tracks mat ON mat.track_uuid = mt1.mbid
    ) m_med
    INNER JOIN mb_medium mm ON mm.id = m_med.medium_id
    INNER JOIN mb_release r ON r.mbid = mm.release_mbid
),
matching_album_mb_tracks AS (
    SELECT mt.recording_mbid, mt.mbid
    FROM matching_album_rgs mrg
    INNER JOIN mb_release r ON r.group_mbid = mrg.mbid
    INNER JOIN mb_medium mm ON mm.release_mbid = r.mbid
    INNER JOIN mb_track mt ON mt.medium_id = mm.id
),
matching_album_keys AS (
    SELECT tr.canonical_key
    FROM matching_album_mb_tracks mmb
    INNER JOIN tracks tr ON tr.id = mmb.recording_mbid
    WHERE mmb.recording_mbid IS NOT NULL AND tr.canonical_key <> ''
    UNION
    SELECT tr.canonical_key
    FROM matching_album_mb_tracks mmb
    INNER JOIN tracks tr ON tr.id = mmb.mbid
    WHERE mmb.mbid IS NOT NULL AND tr.canonical_key <> ''
),
matching_album_track_uuids AS (
    SELECT recording_mbid AS track_uuid
    FROM matching_album_mb_tracks
    WHERE recording_mbid IS NOT NULL
    UNION
    SELECT mbid AS track_uuid
    FROM matching_album_mb_tracks
    WHERE mbid IS NOT NULL
)"""

_SCOPED_TRACK_COLS = """e.canonical_key,
    e.artist_key,
    e.artist,
    e.title,
    e.track_uuid,
    ARRAY[]::uuid[] AS track_uuids,
    e.album_uuid,
    e.album,
    e.album_year,
    e.track_no,
    e.disc_no,
    e.duration_ms,
    e.genre,
    e.artwork_url,
    e.weight,
    e.created_at,
    e.starred_at,
    e.user_rating,
    e.play_count,
    e.last_played_at"""

_SCOPED_BY_ARTIST_KEYS_SQL = (
    _build_scoped_cte_sql(
        catalog_where="ct.artist_key = ANY($2::text[])",
    )
    + f"""
SELECT {_SCOPED_TRACK_COLS}
FROM enriched e
WHERE e.eff_artist_key = ANY($2::text[])
ORDER BY e.artist_key NULLS LAST, e.artist, e.title, e.canonical_key
"""
)

_SCOPED_BY_ALBUM_CANDIDATES_SQL = (
    _build_scoped_cte_sql(
        catalog_where=(
            "ct.artist_key = ANY($2::text[]) "
            "OR (ct.artist_key || '|' || ct.title_key) = ANY($3::text[])"
        ),
        personal_where=(
            "p.canonical_key = ANY($3::text[]) "
            "OR p.track_uuid = ANY($4::uuid[]) "
            f"OR (cardinality($2::text[]) > 0 AND {_EFF_PERSONAL_ARTIST_KEY_SQL} = ANY($2::text[]))"
        ),
    )
    + f"""
SELECT {_SCOPED_TRACK_COLS}
FROM enriched e
WHERE (e.album_uuid IS NULL AND e.eff_artist_key = ANY($2::text[]))
   OR e.album_uuid = $5::uuid
ORDER BY e.artist_key NULLS LAST, e.artist, e.title, e.canonical_key
"""
)

_LOOKUP_ARTIST_ID_SQL = """
SELECT artist_key
FROM subsonic_catalog_ids
WHERE kind = 'artist'
  AND id = $1::uuid
  AND artist_key <> ''
"""

_LOOKUP_MB_ARTIST_SQL = """
SELECT name
FROM mb_artist
WHERE mbid = $1::uuid
"""

_LOOKUP_ALBUM_ID_SQL = """
SELECT artist_key, album_key
FROM subsonic_catalog_ids
WHERE kind = 'album'
  AND id = $1::uuid
  AND artist_key <> ''
"""

_LOOKUP_MB_ALBUM_KEYS_SQL = """
SELECT DISTINCT tr.canonical_key
FROM mb_release_group rg
INNER JOIN mb_release r ON r.group_mbid = rg.mbid
INNER JOIN mb_medium mm ON mm.release_mbid = r.mbid
INNER JOIN mb_track mt ON mt.medium_id = mm.id
INNER JOIN tracks tr ON (tr.id = mt.recording_mbid OR tr.id = mt.mbid)
WHERE rg.mbid = $1::uuid
  AND tr.canonical_key <> ''
"""

_PERSONAL_ARTIST_CANDIDATES_SQL = f"""
WITH personal_raw AS (
    {_PERSONAL_ROWS_SQL}
)
SELECT DISTINCT canonical_key, artist
FROM personal_raw
"""

_PERSONAL_ALBUM_CANDIDATES_SQL = f"""
WITH personal_raw AS (
    {_PERSONAL_ROWS_SQL}
)
SELECT DISTINCT
    p.canonical_key,
    p.artist,
    p.track_uuid,
    EXISTS (
        SELECT 1
        FROM (
            SELECT mt0.medium_id
            FROM mb_track mt0
            WHERE mt0.recording_mbid = p.track_uuid
            UNION ALL
            SELECT mt1.medium_id
            FROM mb_track mt1
            WHERE mt1.mbid = p.track_uuid
        ) mt
        INNER JOIN mb_medium mm ON mm.id = mt.medium_id
        INNER JOIN mb_release r ON r.mbid = mm.release_mbid
        WHERE r.group_mbid = $2::uuid
    ) AS matches_mb_album
FROM personal_raw p
"""

_ALBUMS_AGG_CTE = """albums_agg AS (
    SELECT
        e.album_group_key,
        (array_agg(e.eff_artist_key ORDER BY e.canonical_key))[1] AS artist_key,
        (array_agg(e.eff_artist_name ORDER BY e.canonical_key))[1] AS artist_name,
        (array_agg(e.eff_album_name ORDER BY e.canonical_key))[1] AS album_name,
        (array_agg(e.raw_album ORDER BY e.canonical_key))[1] AS raw_album,
        (array_agg(e.album_uuid ORDER BY e.canonical_key)
            FILTER (WHERE e.album_uuid IS NOT NULL))[1] AS album_uuid,
        COUNT(*)::integer AS song_count,
        COALESCE(SUM(GREATEST(0, e.duration_ms / 1000)), 0)::integer AS duration_s,
        MAX(e.album_year) AS album_year,
        (array_agg(e.genre ORDER BY e.canonical_key)
            FILTER (WHERE e.genre IS NOT NULL))[1] AS genre,
        bool_or(e.artwork_url IS NOT NULL) AS has_cover,
        MIN(e.created_at) AS created_at,
        MIN(e.starred_at) AS starred_at,
        COALESCE(SUM(e.user_rating), 0)::bigint AS rating_sum,
        COUNT(e.user_rating)::integer AS rating_cnt,
        CASE
            WHEN COUNT(e.user_rating) > 0
            THEN SUM(e.user_rating)::double precision / COUNT(e.user_rating)
        END AS rating_avg,
        COALESCE(SUM(e.play_count), 0)::integer AS play_count,
        MAX(e.last_played_at) AS last_played_at
    FROM enriched e
    GROUP BY e.album_group_key
)"""


def _ilike_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _build_album_list_sql(
    *,
    list_type: str,
    from_year: int | None,
    to_year: int | None,
) -> str:
    where_clauses = [
        "($2::text IS NULL OR lower(a.genre) = lower($2::text))",
        "($3::integer IS NULL OR (a.album_year IS NOT NULL AND a.album_year >= $3::integer))",
        "($4::integer IS NULL OR (a.album_year IS NOT NULL AND a.album_year <= $4::integer))",
    ]
    tie_partition: str | None
    if list_type == "starred":
        where_clauses.append("a.starred_at IS NOT NULL")
        tie_partition = "a.starred_at"
        order_by = "a.starred_at ASC, _tie_id ASC"
    elif list_type == "highest":
        where_clauses.append("a.rating_cnt > 0")
        tie_partition = "a.rating_avg, a.rating_cnt"
        order_by = "a.rating_avg DESC, a.rating_cnt DESC, _tie_id ASC"
    elif list_type == "frequent":
        tie_partition = "a.play_count"
        order_by = "a.play_count DESC, _tie_id ASC"
    elif list_type == "recent":
        tie_partition = "(a.last_played_at IS NULL), a.last_played_at"
        order_by = "(a.last_played_at IS NULL) ASC, a.last_played_at DESC NULLS LAST, _tie_id ASC"
    elif list_type == "newest":
        tie_partition = "COALESCE(a.album_year, 0)"
        order_by = "COALESCE(a.album_year, 0) DESC, _tie_id ASC"
    elif list_type == "alphabeticalByName":
        tie_partition = "lower(a.album_name)"
        order_by = "lower(a.album_name) ASC, _tie_id ASC"
    elif list_type == "alphabeticalByArtist":
        tie_partition = "lower(a.artist_name), lower(a.album_name)"
        order_by = "lower(a.artist_name) ASC, lower(a.album_name) ASC, _tie_id ASC"
    elif list_type == "byYear":
        desc = from_year is not None and to_year is not None and from_year > to_year
        year_dir = "DESC" if desc else "ASC"
        tie_partition = "COALESCE(a.album_year, 0), lower(a.album_name)"
        order_by = f"COALESCE(a.album_year, 0) {year_dir}, lower(a.album_name) ASC, _tie_id ASC"
    elif list_type == "random":
        tie_partition = None
        order_by = "random()"
    else:
        tie_partition = "lower(a.album_name)"
        order_by = "lower(a.album_name) ASC, _tie_id ASC"

    where_sql = "\n  AND ".join(where_clauses)
    tie_cnt_expr = (
        f"COUNT(*) OVER (PARTITION BY {tie_partition})" if tie_partition is not None else "1"
    )
    tie_id_col = f",\n    {_album_tie_id_sql()} AS _tie_id" if tie_partition is not None else ""
    if list_type == "starred":
        fast_track_filter = "AND EXISTS (SELECT 1 FROM favorites f WHERE f.user_id = $1::uuid AND f.canonical_key = t.canonical_key)"
    elif list_type == "highest":
        fast_track_filter = "AND EXISTS (SELECT 1 FROM ratings r WHERE r.user_id = $1::uuid AND r.canonical_key = t.canonical_key AND NOT r.disliked AND r.stars > 0)"
    else:
        fast_track_filter = ""
    return (
        "WITH "
        + _IS_LARGE_CATALOG_CTE
        + ",\n"
        + _build_scoped_cte_sql(catalog_where="NOT (SELECT v FROM is_large)", personal_where="NOT (SELECT v FROM is_large)")[5:]
        + f""",
albums_small AS (
    SELECT
        e.album_group_key,
        (array_agg(e.eff_artist_key ORDER BY e.canonical_key))[1] AS artist_key,
        (array_agg(e.eff_artist_name ORDER BY e.canonical_key))[1] AS artist_name,
        (array_agg(e.eff_album_name ORDER BY e.canonical_key))[1] AS album_name,
        (array_agg(e.raw_album ORDER BY e.canonical_key))[1] AS raw_album,
        (array_agg(e.album_uuid ORDER BY e.canonical_key)
            FILTER (WHERE e.album_uuid IS NOT NULL))[1] AS album_uuid,
        COUNT(*)::integer AS song_count,
        COALESCE(SUM(GREATEST(0, e.duration_ms / 1000)), 0)::integer AS duration_s,
        MAX(e.album_year) AS album_year,
        (array_agg(e.genre ORDER BY e.canonical_key)
            FILTER (WHERE e.genre IS NOT NULL))[1] AS genre,
        bool_or(e.artwork_url IS NOT NULL) AS has_cover,
        MIN(e.created_at) AS created_at,
        MIN(e.starred_at) AS starred_at,
        COALESCE(SUM(e.user_rating), 0)::bigint AS rating_sum,
        COUNT(e.user_rating)::integer AS rating_cnt,
        CASE
            WHEN COUNT(e.user_rating) > 0
            THEN SUM(e.user_rating)::double precision / COUNT(e.user_rating)
        END AS rating_avg,
        COALESCE(SUM(e.play_count), 0)::integer AS play_count,
        MAX(e.last_played_at) AS last_played_at
    FROM enriched e
    WHERE NOT (SELECT v FROM is_large)
    GROUP BY e.album_group_key
),
fast_track_albums AS (
    SELECT
        substr(t.artwork_url, 12)::uuid AS album_uuid,
        split_part(t.canonical_key, '|', 1) AS artist_key,
        (array_agg(COALESCE(NULLIF(t.artist, ''), 'Unknown') ORDER BY t.canonical_key))[1] AS artist_name,
        COUNT(*)::integer AS song_count,
        COALESCE(SUM(GREATEST(0, t.duration_ms / 1000)), 0)::integer AS duration_s,
        MIN(fs.starred_at) AS starred_at,
        COALESCE(SUM(rs.user_rating), 0)::bigint AS rating_sum,
        COUNT(rs.user_rating)::integer AS rating_cnt,
        CASE
            WHEN COUNT(rs.user_rating) > 0
            THEN SUM(rs.user_rating)::double precision / COUNT(rs.user_rating)
        END AS rating_avg,
        COALESCE(SUM(COALESCE(ls.play_count, 0)), 0)::integer AS play_count,
        MAX(ls.last_played_at) AS last_played_at
    FROM tracks t
    INNER JOIN open_keys ok ON ok.artist_key = split_part(t.canonical_key, '|', 1)
    LEFT JOIN fav_stats fs ON fs.canonical_key = t.canonical_key
    LEFT JOIN rating_stats rs ON rs.canonical_key = t.canonical_key
    LEFT JOIN listen_stats ls ON ls.canonical_key = t.canonical_key
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
      {fast_track_filter}
    GROUP BY 1, 2
),
albums_fast AS (
    SELECT
        'mb:' || ta.album_uuid::text AS album_group_key,
        ta.artist_key AS artist_key,
        ta.artist_name AS artist_name,
        COALESCE(NULLIF(rg.title, ''), ta.artist_name, 'Unknown') AS album_name,
        COALESCE(rg.title, '') AS raw_album,
        ta.album_uuid AS album_uuid,
        ta.song_count AS song_count,
        ta.duration_s AS duration_s,
        CASE
            WHEN rg.first_date ~ '^[0-9]{4}'
            THEN substr(rg.first_date, 1, 4)::integer
        END AS album_year,
        ag.genre AS genre,
        true AS has_cover,
        NULL::timestamptz AS created_at,
        ta.starred_at AS starred_at,
        ta.rating_sum AS rating_sum,
        ta.rating_cnt AS rating_cnt,
        ta.rating_avg AS rating_avg,
        ta.play_count AS play_count,
        ta.last_played_at AS last_played_at
    FROM fast_track_albums ta
    INNER JOIN mb_release_group rg ON rg.mbid = ta.album_uuid
    LEFT JOIN artist_genres ag ON ag.artist_key = ta.artist_key
    WHERE (SELECT v FROM is_large)
),
albums_agg AS (
    SELECT * FROM albums_small WHERE NOT (SELECT v FROM is_large)
    UNION ALL
    SELECT * FROM albums_fast WHERE (SELECT v FROM is_large)
),
albums_filtered AS (
    SELECT a.*, {tie_cnt_expr} AS _tie_cnt
    FROM albums_agg a
    WHERE {where_sql}
)
SELECT
    a.artist_key,
    a.artist_name,
    a.album_name,
    a.raw_album,
    a.album_uuid,
    a.song_count,
    a.duration_s,
    a.album_year,
    a.genre,
    a.has_cover,
    a.created_at,
    a.starred_at,
    a.rating_sum,
    a.rating_cnt,
    a.play_count{tie_id_col}
FROM albums_filtered a
ORDER BY {order_by}
LIMIT $5::integer OFFSET $6::bigint
"""
    )


_RANDOM_TRACKS_SQL = (
    _build_scoped_cte_sql()
    + f"""
SELECT {_SCOPED_TRACK_COLS}
FROM enriched e
WHERE ($2::text IS NULL OR lower(e.genre) = lower($2::text))
  AND ($3::integer IS NULL OR (e.album_year IS NOT NULL AND e.album_year >= $3::integer))
  AND ($4::integer IS NULL OR (e.album_year IS NOT NULL AND e.album_year <= $4::integer))
  AND NOT EXISTS (
      SELECT 1 FROM ratings r
      WHERE r.user_id = $1::uuid
        AND r.canonical_key = e.canonical_key
        AND r.disliked
  )
ORDER BY random()
LIMIT $5::integer
"""
)

_RANDOM_TRACKS_FAST_SQL = (
    "WITH "
    + _IS_LARGE_CATALOG_CTE
    + ",\n"
    + _OPEN_KEYS_CTE
    + ",\n"
    + _ARTIST_GENRES_CTE
    + f""",
personal_raw AS (
    {_PERSONAL_ROWS_SQL}
),
small_catalog_rows AS (
    SELECT
        ct.artist_key || '|' || ct.title_key AS canonical_key,
        ct.artist_key AS artist_key,
        ct.artist AS artist,
        ct.title AS title,
        t.id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        ag.genre AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        ct.weight AS weight,
        NULL::timestamptz AS created_at,
        1 AS source_rank
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    LEFT JOIN artist_genres ag ON ag.artist_key = ct.artist_key
    LEFT JOIN LATERAL (
        SELECT tr.id, tr.duration_ms, tr.artwork_url
        FROM tracks tr
        WHERE tr.canonical_key = (ct.artist_key || '|' || ct.title_key)
        ORDER BY tr.id
        LIMIT 1
    ) t ON true
    WHERE NOT (SELECT v FROM is_large)
),
fast_sampled_unfiltered AS (
    SELECT
        ct.artist_key,
        ct.title_key,
        ct.artist,
        ct.title,
        ct.weight,
        ag.genre
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    LEFT JOIN artist_genres ag ON ag.artist_key = ct.artist_key
    WHERE (SELECT v FROM is_large)
      AND $3::integer IS NULL
      AND $4::integer IS NULL
      AND ($2::text IS NULL OR lower(ag.genre) = lower($2::text))
      AND NOT EXISTS (
          SELECT 1 FROM ratings r
          WHERE r.user_id = $1::uuid
            AND r.canonical_key = (ct.artist_key || '|' || ct.title_key)
            AND r.disliked
      )
    ORDER BY random()
    LIMIT GREATEST($5::integer * 4, 200)
),
fast_sampled_by_year AS (
    SELECT
        split_part(t.canonical_key, '|', 1) AS artist_key,
        substr(t.canonical_key, position('|' IN t.canonical_key) + 1) AS title_key,
        t.artist,
        t.title,
        0::bigint AS weight,
        ag.genre
    FROM tracks t
    INNER JOIN open_keys ok ON ok.artist_key = split_part(t.canonical_key, '|', 1)
    INNER JOIN mb_release_group rg ON rg.mbid = substr(t.artwork_url, 12)::uuid
    LEFT JOIN artist_genres ag ON ag.artist_key = split_part(t.canonical_key, '|', 1)
    WHERE (SELECT v FROM is_large)
      AND ($3::integer IS NOT NULL OR $4::integer IS NOT NULL)
      AND {_COVER_ALBUM_UUID_COND}
      AND rg.first_date ~ '^[0-9]{4}'
      AND ($3::integer IS NULL OR substr(rg.first_date, 1, 4)::integer >= $3::integer)
      AND ($4::integer IS NULL OR substr(rg.first_date, 1, 4)::integer <= $4::integer)
      AND ($2::text IS NULL OR lower(ag.genre) = lower($2::text))
      AND NOT EXISTS (
          SELECT 1 FROM ratings r
          WHERE r.user_id = $1::uuid
            AND r.canonical_key = t.canonical_key
            AND r.disliked
      )
    ORDER BY random()
    LIMIT GREATEST($5::integer * 4, 200)
),
fast_catalog_rows AS (
    SELECT
        sc.artist_key || '|' || sc.title_key AS canonical_key,
        sc.artist_key AS artist_key,
        sc.artist AS artist,
        sc.title AS title,
        t.id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        sc.genre AS genre,
        NULLIF(t.artwork_url, '') AS artwork_url,
        sc.weight AS weight,
        NULL::timestamptz AS created_at,
        1 AS source_rank
    FROM (
        SELECT * FROM fast_sampled_unfiltered
        UNION ALL
        SELECT * FROM fast_sampled_by_year
    ) sc
    LEFT JOIN LATERAL (
        SELECT tr.id, tr.duration_ms, tr.artwork_url
        FROM tracks tr
        WHERE tr.canonical_key = (sc.artist_key || '|' || sc.title_key)
        ORDER BY tr.id
        LIMIT 1
    ) t ON true
    WHERE (SELECT v FROM is_large)
),
all_rows AS (
    SELECT * FROM small_catalog_rows WHERE NOT (SELECT v FROM is_large)
    UNION ALL
    SELECT * FROM fast_catalog_rows WHERE (SELECT v FROM is_large)
    UNION ALL
    SELECT * FROM personal_raw p
    WHERE NOT EXISTS (
        SELECT 1 FROM ratings r
        WHERE r.user_id = $1::uuid
          AND r.canonical_key = p.canonical_key
          AND r.disliked
    )
),
chosen AS (
    SELECT DISTINCT ON (canonical_key)
        canonical_key,
        artist_key,
        artist,
        title,
        track_uuid,
        duration_ms,
        genre,
        artwork_url,
        weight,
        created_at
    FROM all_rows
    ORDER BY
        canonical_key,
        (track_uuid IS NOT NULL) DESC,
        (artist <> '' AND title <> '') DESC,
        (genre IS NOT NULL) DESC,
        (duration_ms > 0) DESC,
        source_rank ASC
),
fav_stats AS (
    SELECT f.canonical_key, f.added_at AS starred_at
    FROM favorites f
    WHERE f.user_id = $1::uuid
),
rating_stats AS (
    SELECT r.canonical_key, r.stars AS user_rating
    FROM ratings r
    WHERE r.user_id = $1::uuid AND NOT r.disliked AND r.stars > 0
),
listen_stats AS (
    SELECT l.canonical_key, COUNT(*)::integer AS play_count, MAX(l.played_at) AS last_played_at
    FROM listens l
    WHERE l.user_id = $1::uuid
    GROUP BY l.canonical_key
),
enriched AS (
    SELECT
        c.canonical_key,
        c.artist_key,
        c.artist,
        c.title,
        c.track_uuid,
        c.duration_ms,
        c.genre,
        c.artwork_url,
        c.weight,
        c.created_at,
        mb.album_uuid,
        mb.album,
        mb.year AS album_year,
        mb.track_no,
        mb.disc_no,
        fs.starred_at,
        rs.user_rating,
        COALESCE(ls.play_count, 0) AS play_count,
        ls.last_played_at
    FROM chosen c
    LEFT JOIN fav_stats fs ON fs.canonical_key = c.canonical_key
    LEFT JOIN rating_stats rs ON rs.canonical_key = c.canonical_key
    LEFT JOIN listen_stats ls ON ls.canonical_key = c.canonical_key
    {_MB_LATERAL_JOIN_SQL}
)
SELECT {_SCOPED_TRACK_COLS}
FROM enriched e
WHERE ($2::text IS NULL OR lower(e.genre) = lower($2::text))
  AND ($3::integer IS NULL OR (e.album_year IS NOT NULL AND e.album_year >= $3::integer))
  AND ($4::integer IS NULL OR (e.album_year IS NOT NULL AND e.album_year <= $4::integer))
  AND NOT EXISTS (
      SELECT 1 FROM ratings r
      WHERE r.user_id = $1::uuid
        AND r.canonical_key = e.canonical_key
        AND r.disliked
  )
ORDER BY random()
LIMIT $5::integer
"""
)


def _build_search_artists_sql(*, has_query: bool) -> str:
    if has_query:
        small_cat_where = (
            "NOT (SELECT v FROM is_large) "
            "AND ct.artist_key IN (SELECT artist_key FROM matching_artist_keys)"
        )
        small_pers_where = (
            "NOT (SELECT v FROM is_large) "
            f"AND {_EFF_PERSONAL_ARTIST_KEY_SQL} IN (SELECT artist_key FROM matching_artist_keys)"
        )
        small_extra = f"{_IS_LARGE_CATALOG_CTE},\n{_MATCHING_ARTIST_KEYS_CTE}"
        fast_cat_cond = "AND ct.artist ILIKE $2::text ESCAPE '\\'"
        fast_pers_cond = "AND p.artist ILIKE $2::text ESCAPE '\\'"
        where_sql = "WHERE a.artist_name ILIKE $2::text ESCAPE '\\'"
        lim_param, off_param = "$3", "$4"
    else:
        small_cat_where = "NOT (SELECT v FROM is_large)"
        small_pers_where = "NOT (SELECT v FROM is_large)"
        small_extra = _IS_LARGE_CATALOG_CTE
        fast_cat_cond = ""
        fast_pers_cond = ""
        where_sql = ""
        lim_param, off_param = "$2", "$3"

    ctes = _build_scoped_cte_sql(
        extra_ctes=small_extra,
        catalog_where=small_cat_where,
        personal_where=small_pers_where,
    )
    return (
        ctes
        + f""",
artists_agg_small AS (
    SELECT
        e.eff_artist_key AS artist_key,
        (array_agg(e.eff_artist_name ORDER BY e.canonical_key))[1] AS artist_name,
        COUNT(DISTINCT e.album_group_key)::integer AS album_count,
        (array_agg(e.album_uuid ORDER BY e.canonical_key)
            FILTER (WHERE e.artwork_url IS NOT NULL))[1] AS cover_album_uuid,
        bool_or(e.artwork_url IS NOT NULL) AS has_cover,
        MIN(e.starred_at) AS starred_at
    FROM enriched e
    WHERE NOT (SELECT v FROM is_large)
    GROUP BY e.eff_artist_key
),
artists_filtered_small AS (
    SELECT a.*, COUNT(*) OVER (PARTITION BY lower(a.artist_name)) AS _tie_cnt
    FROM artists_agg_small a
    {where_sql}
),
artists_page_small AS (
    SELECT
        a.artist_key,
        a.artist_name,
        a.album_count,
        a.cover_album_uuid,
        a.has_cover,
        a.starred_at,
        {_artist_tie_id_sql()} AS _tie_id
    FROM artists_filtered_small a
    WHERE NOT (SELECT v FROM is_large)
    ORDER BY lower(a.artist_name) ASC, _tie_id ASC
    LIMIT {lim_param}::integer OFFSET {off_param}::bigint
),
fast_search_cat_artists AS (
    SELECT
        ct.artist_key AS artist_key,
        (array_agg(ct.artist ORDER BY ct.title_key))[1] AS artist_name
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    WHERE (SELECT v FROM is_large)
      {fast_cat_cond}
    GROUP BY ct.artist_key
),
fast_search_pers_artists AS (
    SELECT
        {_EFF_PERSONAL_ARTIST_KEY_SQL} AS artist_key,
        (array_agg(COALESCE(NULLIF(p.artist, ''), 'Unknown') ORDER BY p.canonical_key))[1] AS artist_name,
        bool_or(p.artwork_url IS NOT NULL) AS has_cover
    FROM personal_raw p
    WHERE (SELECT v FROM is_large)
      {fast_pers_cond}
    GROUP BY 1
),
fast_search_artists_combined AS (
    SELECT
        COALESCE(c.artist_key, p.artist_key) AS artist_key,
        COALESCE(c.artist_name, p.artist_name, 'Unknown') AS artist_name,
        COALESCE(p.has_cover, false) AS pers_has_cover
    FROM fast_search_cat_artists c
    FULL OUTER JOIN fast_search_pers_artists p ON p.artist_key = c.artist_key
    WHERE (SELECT v FROM is_large)
),
fast_search_artists_filtered AS (
    SELECT a.*, COUNT(*) OVER (PARTITION BY lower(a.artist_name)) AS _tie_cnt
    FROM fast_search_artists_combined a
    {where_sql}
),
fast_search_artists_paged AS (
    SELECT
        a.artist_key,
        a.artist_name,
        a.pers_has_cover,
        {_artist_tie_id_sql()} AS _tie_id
    FROM fast_search_artists_filtered a
    WHERE (SELECT v FROM is_large)
    ORDER BY lower(a.artist_name) ASC, _tie_id ASC
    LIMIT {lim_param}::integer OFFSET {off_param}::bigint
),
fast_search_page_albums AS (
    SELECT
        ct.artist_key,
        COUNT(DISTINCT substr(t.artwork_url, 12))::integer AS album_count,
        (array_agg(substr(t.artwork_url, 12)::uuid ORDER BY t.canonical_key))[1] AS cover_album_uuid
    FROM fast_search_artists_paged pa
    INNER JOIN catalog_tracks ct ON ct.artist_key = pa.artist_key
    INNER JOIN tracks t ON t.canonical_key = (ct.artist_key || '|' || ct.title_key)
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
    GROUP BY ct.artist_key
),
fast_search_page_favs AS (
    SELECT
        CASE
            WHEN position('|' IN f.canonical_key) > 0
            THEN split_part(f.canonical_key, '|', 1)
            ELSE {_norm_name_sql("f.artist")}
        END AS artist_key,
        MIN(f.added_at) AS starred_at
    FROM favorites f
    WHERE (SELECT v FROM is_large)
      AND f.user_id = $1::uuid
    GROUP BY 1
),
artists_page_fast AS (
    SELECT
        pa.artist_key,
        pa.artist_name,
        GREATEST(COALESCE(al.album_count, 0), 1)::integer AS album_count,
        al.cover_album_uuid,
        (al.cover_album_uuid IS NOT NULL OR pa.pers_has_cover) AS has_cover,
        fv.starred_at,
        pa._tie_id
    FROM fast_search_artists_paged pa
    LEFT JOIN fast_search_page_albums al ON al.artist_key = pa.artist_key
    LEFT JOIN fast_search_page_favs fv ON fv.artist_key = pa.artist_key
    WHERE (SELECT v FROM is_large)
)
SELECT
    artist_key,
    artist_name,
    album_count,
    cover_album_uuid,
    has_cover,
    starred_at,
    _tie_id
FROM (
    SELECT * FROM artists_page_small
    UNION ALL
    SELECT * FROM artists_page_fast
) final_artists
ORDER BY lower(artist_name) ASC, _tie_id ASC
LIMIT {lim_param}::integer OFFSET 0
"""
    )


def _build_search_albums_sql(*, has_query: bool) -> str:
    if has_query:
        small_extra = f"{_IS_LARGE_CATALOG_CTE},\n{_MATCHING_ALBUM_SEARCH_CTES}"
        small_cat_where = (
            "NOT (SELECT v FROM is_large) AND ("
            "ct.artist_key IN (SELECT artist_key FROM matching_artist_keys) "
            "OR (ct.artist_key || '|' || ct.title_key) IN "
            "(SELECT canonical_key FROM matching_album_keys))"
        )
        small_pers_where = (
            "NOT (SELECT v FROM is_large) AND ("
            f"{_EFF_PERSONAL_ARTIST_KEY_SQL} IN (SELECT artist_key FROM matching_artist_keys) "
            "OR p.canonical_key IN (SELECT canonical_key FROM matching_album_keys) "
            "OR p.track_uuid IN (SELECT track_uuid FROM matching_album_track_uuids))"
        )
        where_sql = (
            "WHERE a.album_name ILIKE $2::text ESCAPE '\\' "
            "OR a.artist_name ILIKE $2::text ESCAPE '\\'"
        )
        fast_album_sources = f"""fast_matching_rgs AS MATERIALIZED (
    SELECT rg.mbid, rg.title, rg.first_date
    FROM mb_release_group rg
    WHERE (SELECT v FROM is_large)
      AND rg.title ILIKE $2::text ESCAPE '\\'
),
fast_matching_artist_keys AS MATERIALIZED (
    SELECT DISTINCT ct.artist_key
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    WHERE (SELECT v FROM is_large)
      AND ct.artist ILIKE $2::text ESCAPE '\\'
),
fast_artist_tracks AS (
    SELECT
        substr(t.artwork_url, 12)::uuid AS album_uuid,
        ct.artist_key AS artist_key,
        t.canonical_key AS canonical_key,
        COALESCE(NULLIF(t.artist, ''), ct.artist, 'Unknown') AS artist_name,
        t.duration_ms AS duration_ms
    FROM fast_matching_artist_keys mak
    INNER JOIN catalog_tracks ct ON ct.artist_key = mak.artist_key
    INNER JOIN tracks t ON t.canonical_key = (ct.artist_key || '|' || ct.title_key)
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
),
fast_title_tracks AS (
    SELECT
        mrg.mbid AS album_uuid,
        split_part(t.canonical_key, '|', 1) AS artist_key,
        t.canonical_key AS canonical_key,
        COALESCE(NULLIF(t.artist, ''), 'Unknown') AS artist_name,
        t.duration_ms AS duration_ms
    FROM fast_matching_rgs mrg
    INNER JOIN tracks t ON t.artwork_url = ('/v1/covers/' || mrg.mbid::text)
    INNER JOIN open_keys ok ON ok.artist_key = split_part(t.canonical_key, '|', 1)
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
),
fast_cand_tracks AS (
    SELECT DISTINCT ON (album_uuid, artist_key, canonical_key)
        album_uuid, artist_key, canonical_key, artist_name, duration_ms
    FROM (
        SELECT * FROM fast_artist_tracks
        UNION ALL
        SELECT * FROM fast_title_tracks
    ) u
)"""
        lim_param, off_param = "$3", "$4"
    else:
        small_extra = _IS_LARGE_CATALOG_CTE
        small_cat_where = "NOT (SELECT v FROM is_large)"
        small_pers_where = "NOT (SELECT v FROM is_large)"
        where_sql = ""
        fast_album_sources = f"""fast_cand_tracks AS (
    SELECT
        substr(t.artwork_url, 12)::uuid AS album_uuid,
        split_part(t.canonical_key, '|', 1) AS artist_key,
        t.canonical_key AS canonical_key,
        COALESCE(NULLIF(t.artist, ''), 'Unknown') AS artist_name,
        t.duration_ms AS duration_ms
    FROM tracks t
    INNER JOIN open_keys ok ON ok.artist_key = split_part(t.canonical_key, '|', 1)
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
)"""
        lim_param, off_param = "$2", "$3"

    ctes = _build_scoped_cte_sql(
        extra_ctes=small_extra,
        catalog_where=small_cat_where,
        personal_where=small_pers_where,
    )
    return (
        ctes
        + f""",
{_ALBUMS_AGG_CTE},
albums_filtered_small AS (
    SELECT a.*, COUNT(*) OVER (PARTITION BY lower(a.album_name), lower(a.artist_name)) AS _tie_cnt
    FROM albums_agg a
    WHERE NOT (SELECT v FROM is_large)
      {("AND (" + where_sql[6:] + ")") if where_sql else ""}
),
albums_page_small AS (
    SELECT
        a.artist_key,
        a.artist_name,
        a.album_name,
        a.raw_album,
        a.album_uuid,
        a.song_count,
        a.duration_s,
        a.album_year,
        a.genre,
        a.has_cover,
        a.created_at,
        a.starred_at,
        a.rating_sum,
        a.rating_cnt,
        a.play_count,
        {_album_tie_id_sql()} AS _tie_id
    FROM albums_filtered_small a
    WHERE NOT (SELECT v FROM is_large)
    ORDER BY lower(a.album_name) ASC, lower(a.artist_name) ASC, _tie_id ASC
    LIMIT {lim_param}::integer OFFSET {off_param}::bigint
),
{fast_album_sources},
fast_user_listens AS MATERIALIZED (
    SELECT l.canonical_key, COUNT(l.id)::integer AS play_count
    FROM listens l
    WHERE (SELECT v FROM is_large)
      AND l.user_id = $1::uuid
    GROUP BY l.canonical_key
),
fast_albums_grouped AS (
    SELECT
        ct.album_uuid AS album_uuid,
        ct.artist_key AS artist_key,
        (array_agg(ct.artist_name ORDER BY ct.canonical_key))[1] AS artist_name,
        COUNT(*)::integer AS song_count,
        COALESCE(SUM(GREATEST(0, ct.duration_ms / 1000)), 0)::integer AS duration_s,
        MIN(f.added_at) AS starred_at,
        COALESCE(SUM(CASE WHEN r.stars > 0 AND NOT r.disliked THEN r.stars::integer END), 0)::bigint AS rating_sum,
        COUNT(CASE WHEN r.stars > 0 AND NOT r.disliked THEN 1 END)::integer AS rating_cnt,
        COALESCE(SUM(COALESCE(ls.play_count, 0)), 0)::integer AS play_count
    FROM fast_cand_tracks ct
    LEFT JOIN favorites f ON f.user_id = $1::uuid AND f.canonical_key = ct.canonical_key
    LEFT JOIN ratings r ON r.user_id = $1::uuid AND r.canonical_key = ct.canonical_key
    LEFT JOIN fast_user_listens ls ON ls.canonical_key = ct.canonical_key
    WHERE (SELECT v FROM is_large)
    GROUP BY ct.album_uuid, ct.artist_key
),
fast_albums_agg AS (
    SELECT
        g.artist_key AS artist_key,
        g.artist_name AS artist_name,
        COALESCE(NULLIF(rg.title, ''), g.artist_name, 'Unknown') AS album_name,
        COALESCE(rg.title, '') AS raw_album,
        g.album_uuid AS album_uuid,
        g.song_count AS song_count,
        g.duration_s AS duration_s,
        CASE
            WHEN rg.first_date ~ '^[0-9]{{4}}'
            THEN substr(rg.first_date, 1, 4)::integer
        END AS album_year,
        true AS has_cover,
        NULL::timestamptz AS created_at,
        g.starred_at AS starred_at,
        g.rating_sum AS rating_sum,
        g.rating_cnt AS rating_cnt,
        g.play_count AS play_count
    FROM fast_albums_grouped g
    INNER JOIN LATERAL (
        SELECT rg0.title, rg0.first_date
        FROM mb_release_group rg0
        WHERE rg0.mbid = g.album_uuid
        LIMIT 1
    ) rg ON true
    WHERE (SELECT v FROM is_large)
),
fast_albums_filtered AS (
    SELECT a.*, COUNT(*) OVER (PARTITION BY lower(a.album_name), lower(a.artist_name)) AS _tie_cnt
    FROM fast_albums_agg a
    {where_sql}
),
fast_albums_paged AS (
    SELECT
        a.*,
        {_album_tie_id_sql()} AS _tie_id
    FROM fast_albums_filtered a
    WHERE (SELECT v FROM is_large)
    ORDER BY lower(a.album_name) ASC, lower(a.artist_name) ASC, _tie_id ASC
    LIMIT {lim_param}::integer OFFSET {off_param}::bigint
),
albums_page_fast AS (
    SELECT
        a.artist_key,
        a.artist_name,
        a.album_name,
        a.raw_album,
        a.album_uuid,
        a.song_count,
        a.duration_s,
        a.album_year,
        ag.genre,
        a.has_cover,
        a.created_at,
        a.starred_at,
        a.rating_sum,
        a.rating_cnt,
        a.play_count,
        a._tie_id
    FROM fast_albums_paged a
    LEFT JOIN LATERAL (
        SELECT ca.genre
        FROM catalog_artists ca
        WHERE ca.artist_key = a.artist_key
        ORDER BY ca.popularity DESC, ca.genre
        LIMIT 1
    ) ag ON true
    WHERE (SELECT v FROM is_large)
)
SELECT
    artist_key,
    artist_name,
    album_name,
    raw_album,
    album_uuid,
    song_count,
    duration_s,
    album_year,
    genre,
    has_cover,
    created_at,
    starred_at,
    rating_sum,
    rating_cnt,
    play_count,
    _tie_id
FROM (
    SELECT * FROM albums_page_small
    UNION ALL
    SELECT * FROM albums_page_fast
) final_albums
ORDER BY lower(album_name) ASC, lower(artist_name) ASC, _tie_id ASC
LIMIT {lim_param}::integer OFFSET 0
"""
    )


def _build_search_songs_sql(*, has_query: bool) -> str:
    if has_query:
        small_extra = f"{_IS_LARGE_CATALOG_CTE},\n{_MATCHING_ALBUM_KEYS_CTE}"
        small_cat_where = (
            "NOT (SELECT v FROM is_large) AND ("
            "ct.artist ILIKE $2::text ESCAPE '\\' "
            "OR ct.title ILIKE $2::text ESCAPE '\\' "
            "OR (ct.artist_key || '|' || ct.title_key) IN "
            "(SELECT canonical_key FROM matching_album_keys))"
        )
        small_pers_where = (
            "NOT (SELECT v FROM is_large) AND ("
            "p.artist ILIKE $2::text ESCAPE '\\' "
            "OR p.title ILIKE $2::text ESCAPE '\\' "
            "OR p.canonical_key IN (SELECT canonical_key FROM matching_album_keys) "
            "OR p.track_uuid IN (SELECT track_uuid FROM matching_album_track_uuids))"
        )
        where_sql = (
            "WHERE e.eff_title ILIKE $2::text ESCAPE '\\' "
            "OR e.eff_artist_name ILIKE $2::text ESCAPE '\\' "
            "OR e.eff_album_name ILIKE $2::text ESCAPE '\\'"
        )
        fast_song_sources = f"""fast_song_matching_rgs AS MATERIALIZED (
    SELECT rg.mbid, rg.title, rg.first_date
    FROM mb_release_group rg
    WHERE (SELECT v FROM is_large)
      AND rg.title ILIKE $2::text ESCAPE '\\'
),
fast_song_cat_direct AS (
    SELECT
        ct.artist_key || '|' || ct.title_key AS canonical_key,
        ct.artist_key AS artist_key,
        ct.artist AS artist,
        ct.title AS title,
        NULL::uuid AS track_uuid,
        0::integer AS duration_ms,
        NULL::text AS artwork_url,
        ct.weight AS weight,
        NULL::timestamptz AS created_at,
        1 AS source_rank
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    WHERE (SELECT v FROM is_large)
      AND (ct.artist ILIKE $2::text ESCAPE '\\' OR ct.title ILIKE $2::text ESCAPE '\\')
),
fast_song_cat_album AS (
    SELECT
        t.canonical_key AS canonical_key,
        split_part(t.canonical_key, '|', 1) AS artist_key,
        t.artist AS artist,
        t.title AS title,
        t.id AS track_uuid,
        COALESCE(t.duration_ms, 0) AS duration_ms,
        NULLIF(t.artwork_url, '') AS artwork_url,
        0::bigint AS weight,
        NULL::timestamptz AS created_at,
        1 AS source_rank
    FROM fast_song_matching_rgs mrg
    INNER JOIN tracks t ON t.artwork_url = ('/v1/covers/' || mrg.mbid::text)
    INNER JOIN open_keys ok ON ok.artist_key = split_part(t.canonical_key, '|', 1)
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
),
fast_song_pers AS (
    SELECT
        p.canonical_key,
        {_EFF_PERSONAL_ARTIST_KEY_SQL} AS artist_key,
        p.artist,
        p.title,
        p.track_uuid,
        p.duration_ms,
        p.artwork_url,
        0::bigint AS weight,
        p.created_at,
        p.source_rank
    FROM personal_raw p
    WHERE (SELECT v FROM is_large)
      AND (
          p.artist ILIKE $2::text ESCAPE '\\'
          OR p.title ILIKE $2::text ESCAPE '\\'
          OR (
              p.artwork_url LIKE '/v1/covers/%'
              AND length(p.artwork_url) = 47
              AND p.artwork_url IN (SELECT '/v1/covers/' || mbid::text FROM fast_song_matching_rgs)
          )
      )
),
fast_song_chosen AS (
    SELECT DISTINCT ON (canonical_key)
        canonical_key,
        artist_key,
        artist,
        title,
        track_uuid,
        duration_ms,
        artwork_url,
        weight,
        created_at
    FROM (
        SELECT * FROM fast_song_cat_direct
        UNION ALL
        SELECT * FROM fast_song_cat_album
        UNION ALL
        SELECT * FROM fast_song_pers
    ) u
    ORDER BY
        canonical_key,
        (track_uuid IS NOT NULL) DESC,
        (artist <> '' AND title <> '') DESC,
        (duration_ms > 0) DESC,
        source_rank ASC
)"""
        lim_param, off_param = "$3", "$4"
    else:
        small_extra = _IS_LARGE_CATALOG_CTE
        small_cat_where = "NOT (SELECT v FROM is_large)"
        small_pers_where = "NOT (SELECT v FROM is_large)"
        where_sql = ""
        fast_song_sources = f"""fast_song_chosen AS (
    SELECT DISTINCT ON (canonical_key)
        canonical_key,
        artist_key,
        artist,
        title,
        track_uuid,
        duration_ms,
        artwork_url,
        weight,
        created_at
    FROM (
        SELECT
            ct.artist_key || '|' || ct.title_key AS canonical_key,
            ct.artist_key AS artist_key,
            ct.artist AS artist,
            ct.title AS title,
            NULL::uuid AS track_uuid,
            0::integer AS duration_ms,
            NULL::text AS artwork_url,
            ct.weight AS weight,
            NULL::timestamptz AS created_at,
            1 AS source_rank
        FROM catalog_tracks ct
        INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
        WHERE (SELECT v FROM is_large)
        UNION ALL
        SELECT
            p.canonical_key,
            {_EFF_PERSONAL_ARTIST_KEY_SQL} AS artist_key,
            p.artist,
            p.title,
            p.track_uuid,
            p.duration_ms,
            p.artwork_url,
            0::bigint AS weight,
            p.created_at,
            p.source_rank
        FROM personal_raw p
        WHERE (SELECT v FROM is_large)
    ) u
    ORDER BY
        canonical_key,
        (track_uuid IS NOT NULL) DESC,
        (artist <> '' AND title <> '') DESC,
        (duration_ms > 0) DESC,
        source_rank ASC
)"""
        lim_param, off_param = "$2", "$3"

    ctes = _build_scoped_cte_sql(
        extra_ctes=small_extra,
        catalog_where=small_cat_where,
        personal_where=small_pers_where,
    )
    return (
        ctes
        + f""",
songs_filtered_small AS (
    SELECT e.*, COUNT(*) OVER (PARTITION BY lower(e.eff_title), lower(e.eff_artist_name)) AS _tie_cnt
    FROM enriched e
    WHERE NOT (SELECT v FROM is_large)
      {("AND (" + where_sql[6:] + ")") if where_sql else ""}
),
songs_page_small AS (
    SELECT {_SCOPED_TRACK_COLS},
        {_track_tie_id_sql()} AS _tie_id
    FROM songs_filtered_small e
    WHERE NOT (SELECT v FROM is_large)
    ORDER BY
        lower(e.eff_title) ASC,
        lower(e.eff_artist_name) ASC,
        _tie_id ASC
    LIMIT {lim_param}::integer OFFSET {off_param}::bigint
),
{fast_song_sources},
fast_songs_ranked AS (
    SELECT
        s.*,
        COALESCE(NULLIF(s.title, ''), 'Unknown') AS eff_title,
        COALESCE(NULLIF(s.artist, ''), 'Unknown') AS eff_artist_name,
        COUNT(*) OVER (
            PARTITION BY lower(COALESCE(NULLIF(s.title, ''), 'Unknown')),
                         lower(COALESCE(NULLIF(s.artist, ''), 'Unknown'))
        ) AS _tie_cnt
    FROM fast_song_chosen s
    WHERE (SELECT v FROM is_large)
),
fast_songs_paged AS (
    SELECT
        e.*,
        {_track_tie_id_sql()} AS _tie_id
    FROM fast_songs_ranked e
    WHERE (SELECT v FROM is_large)
    ORDER BY
        lower(e.eff_title) ASC,
        lower(e.eff_artist_name) ASC,
        _tie_id ASC
    LIMIT {lim_param}::integer OFFSET {off_param}::bigint
),
fast_songs_with_track AS (
    SELECT
        p.canonical_key,
        p.artist_key,
        p.artist,
        p.title,
        p.eff_title,
        p.eff_artist_name,
        COALESCE(p.track_uuid, tr.id) AS track_uuid,
        GREATEST(p.duration_ms, COALESCE(tr.duration_ms, 0)) AS duration_ms,
        COALESCE(p.artwork_url, NULLIF(tr.artwork_url, '')) AS artwork_url,
        p.weight,
        p.created_at,
        p._tie_id
    FROM fast_songs_paged p
    LEFT JOIN LATERAL (
        SELECT t.id, t.duration_ms, t.artwork_url
        FROM tracks t
        WHERE t.canonical_key = p.canonical_key
        ORDER BY t.id
        LIMIT 1
    ) tr ON p.track_uuid IS NULL
    WHERE (SELECT v FROM is_large)
),
songs_page_fast AS (
    SELECT
        c.canonical_key,
        c.artist_key,
        c.artist,
        c.title,
        c.track_uuid,
        ARRAY[]::uuid[] AS track_uuids,
        COALESCE(rg_cov.mbid, mb.album_uuid) AS album_uuid,
        COALESCE(rg_cov.title, mb.album) AS album,
        COALESCE(
            CASE
                WHEN rg_cov.first_date ~ '^[0-9]{{4}}'
                THEN substr(rg_cov.first_date, 1, 4)::integer
            END,
            mb.year
        ) AS album_year,
        mb.track_no,
        mb.disc_no,
        c.duration_ms,
        ag.genre,
        c.artwork_url,
        c.weight,
        c.created_at,
        f.added_at AS starred_at,
        CASE WHEN r.stars > 0 AND NOT r.disliked THEN r.stars::integer END AS user_rating,
        COALESCE(ls.play_count, 0) AS play_count,
        ls.last_played_at,
        c._tie_id
    FROM fast_songs_with_track c
    LEFT JOIN mb_release_group rg_cov
        ON rg_cov.mbid = (
            CASE
                WHEN c.artwork_url LIKE '/v1/covers/%' AND length(c.artwork_url) = 47
                THEN substr(c.artwork_url, 12)::uuid
            END
        )
    LEFT JOIN LATERAL (
        SELECT
            rg.mbid AS album_uuid,
            rg.title AS album,
            CASE
                WHEN COALESCE(NULLIF(rg.first_date, ''), r_mb.date) ~ '^[0-9]{{4}}'
                THEN substr(COALESCE(NULLIF(rg.first_date, ''), r_mb.date), 1, 4)::integer
            END AS year,
            mt.position AS track_no,
            mm.position AS disc_no
        FROM (
            SELECT mt0.medium_id, mt0.position, 0 AS src_prio
            FROM mb_track mt0
            WHERE mt0.recording_mbid = c.track_uuid
            UNION ALL
            SELECT mt1.medium_id, mt1.position, 1 AS src_prio
            FROM mb_track mt1
            WHERE mt1.mbid = c.track_uuid
        ) mt
        INNER JOIN mb_medium mm ON mm.id = mt.medium_id
        INNER JOIN mb_release r_mb ON r_mb.mbid = mm.release_mbid
        INNER JOIN mb_release_group rg ON rg.mbid = r_mb.group_mbid
        ORDER BY
            mt.src_prio ASC,
            (r_mb.status = 'Official') DESC NULLS LAST,
            (rg.primary_type = 'Album') DESC NULLS LAST,
            COALESCE(NULLIF(rg.first_date, ''), r_mb.date) NULLS LAST,
            rg.mbid,
            mm.position,
            mt.position
        LIMIT 1
    ) mb ON c.track_uuid IS NOT NULL AND rg_cov.mbid IS NULL
    LEFT JOIN LATERAL (
        SELECT ca.genre
        FROM catalog_artists ca
        WHERE ca.artist_key = c.artist_key
        ORDER BY ca.popularity DESC, ca.genre
        LIMIT 1
    ) ag ON true
    LEFT JOIN favorites f ON f.user_id = $1::uuid AND f.canonical_key = c.canonical_key
    LEFT JOIN ratings r ON r.user_id = $1::uuid AND r.canonical_key = c.canonical_key
    LEFT JOIN LATERAL (
        SELECT COUNT(l.id)::integer AS play_count, MAX(l.played_at) AS last_played_at
        FROM listens l
        WHERE l.user_id = $1::uuid AND l.canonical_key = c.canonical_key
    ) ls ON true
    WHERE (SELECT v FROM is_large)
)
SELECT
    canonical_key,
    artist_key,
    artist,
    title,
    track_uuid,
    track_uuids,
    album_uuid,
    album,
    album_year,
    track_no,
    disc_no,
    duration_ms,
    genre,
    artwork_url,
    weight,
    created_at,
    starred_at,
    user_rating,
    play_count,
    last_played_at,
    _tie_id
FROM (
    SELECT * FROM songs_page_small
    UNION ALL
    SELECT * FROM songs_page_fast
) final_songs
ORDER BY
    lower(COALESCE(NULLIF(title, ''), 'Unknown')) ASC,
    lower(COALESCE(NULLIF(artist, ''), 'Unknown')) ASC,
    _tie_id ASC
LIMIT {lim_param}::integer OFFSET 0
"""
    )


def _artist_row_to_record(row: Any) -> tuple[ArtistRecord, str]:
    akey = str(row["artist_key"])
    arid = deterministic_artist_uuid(akey)
    cover_uuid = _safe_uuid(row["cover_album_uuid"]) or deterministic_album_uuid(akey, "")
    cover = album_id(cover_uuid) if row["has_cover"] else None
    record = ArtistRecord(
        id=arid,
        name=str(row["artist_name"] or "Unknown"),
        album_count=max(0, int(row["album_count"] or 0)),
        cover_art=cover,
        starred=_iso(row["starred_at"]),
    )
    return record, akey


def _album_row_to_record(row: Any) -> tuple[AlbumRecord, str, str]:
    akey = str(row["artist_key"])
    raw_album = str(row["raw_album"] or "").strip()
    album_key = norm(raw_album) if raw_album else ""
    arid = deterministic_artist_uuid(akey)
    alid = _safe_uuid(row["album_uuid"]) or deterministic_album_uuid(akey, album_key)
    rating_cnt = int(row["rating_cnt"] or 0)
    avg_rating = round(int(row["rating_sum"] or 0) / rating_cnt) if rating_cnt > 0 else None
    cover = album_id(alid) if row["has_cover"] else None
    record = AlbumRecord(
        id=alid,
        name=str(row["album_name"] or row["artist_name"] or "Unknown"),
        artist=str(row["artist_name"] or "Unknown"),
        artist_id=arid,
        song_count=max(0, int(row["song_count"] or 0)),
        duration_s=max(0, int(row["duration_s"] or 0)),
        year=_parse_int(row["album_year"]),
        genre=str(row["genre"]) if row["genre"] else None,
        cover_art=cover,
        created=_iso(row["created_at"]),
        starred=_iso(row["starred_at"]),
        user_rating=avg_rating,
        play_count=max(0, int(row["play_count"] or 0)),
    )
    return record, akey, album_key


@dataclass(frozen=True)
class _ScopedTrack:
    record: TrackRecord
    artist_key: str
    album_key: str
    last_played_at: datetime | None = None
    alias_uuids: frozenset[UUID] = frozenset()


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_uuid(raw: Any) -> UUID | None:
    if isinstance(raw, UUID):
        return raw
    if isinstance(raw, str):
        try:
            return UUID(raw)
        except ValueError:
            return None
    return None


def _artist_key_for(row_artist_key: str | None, ckey: str, artist: str) -> str:
    if row_artist_key:
        return row_artist_key
    if "|" in ckey:
        prefix = ckey.split("|", 1)[0].strip()
        if prefix:
            return prefix
    return norm(artist) or ckey


def _year_bounds(from_year: int | None, to_year: int | None) -> tuple[int | None, int | None]:
    if from_year is not None and to_year is not None:
        return min(from_year, to_year), max(from_year, to_year)
    return from_year, to_year


def _matches_year(year: int | None, from_year: int | None, to_year: int | None) -> bool:
    low, high = _year_bounds(from_year, to_year)
    if low is None and high is None:
        return True
    if year is None:
        return False
    if low is not None and year < low:
        return False
    if high is not None and year > high:
        return False
    return True


def _matches_genre(genre: str | None, wanted: str | None) -> bool:
    if not wanted:
        return True
    if not genre:
        return False
    return genre.casefold() == wanted.casefold()


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit()):
            return int(stripped)
    return None


def _row_to_scoped(row: Any) -> _ScopedTrack:
    ckey = str(row["canonical_key"])
    artist = str(row["artist"] or "")
    title = str(row["title"] or "")
    akey = _artist_key_for(row["artist_key"], ckey, artist)
    raw_album = str(row["album"]).strip() if row["album"] else ""
    album_name = raw_album or artist or "Unknown"
    album_key = norm(raw_album) if raw_album else ""
    arid = deterministic_artist_uuid(akey)
    alid = _safe_uuid(row["album_uuid"]) or deterministic_album_uuid(akey, album_key)
    trid = _safe_uuid(row["track_uuid"]) or deterministic_track_uuid(ckey)
    raw_aliases = row["track_uuids"] or ()
    alias_uuids = frozenset(
        u for raw_u in raw_aliases if (u := _safe_uuid(raw_u)) is not None
    )
    artwork = row["artwork_url"]
    cover = album_id(alid) if artwork else None
    duration_ms = max(0, int(row["duration_ms"] or 0))
    year = _parse_int(row["album_year"])
    track_no = _parse_int(row["track_no"])
    disc_no = _parse_int(row["disc_no"])
    genre = str(row["genre"]) if row["genre"] else None
    play_count = max(0, int(row["play_count"] or 0))
    user_rating = int(row["user_rating"]) if row["user_rating"] is not None else None
    starred = _iso(row["starred_at"])
    created = _iso(row["created_at"])
    last_played = row["last_played_at"]
    record = TrackRecord(
        id=trid,
        canonical_key=ckey,
        title=title or ckey,
        artist=artist or "Unknown",
        artist_id=arid,
        album=album_name,
        album_id=alid,
        duration_ms=duration_ms,
        track=track_no,
        disc_number=disc_no,
        year=year,
        genre=genre,
        cover_art=cover,
        play_count=play_count,
        user_rating=user_rating,
        starred=starred,
        created=created,
    )
    return _ScopedTrack(
        record=record,
        artist_key=akey,
        album_key=album_key,
        last_played_at=last_played if isinstance(last_played, datetime) else None,
        alias_uuids=alias_uuids,
    )


def _fixture_to_scoped(app: Any) -> list[_ScopedTrack]:
    state = getattr(app, "state", None)
    if state is None:
        return []
    raw_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    catalog = getattr(state, "catalog", None)
    if isinstance(catalog, list):
        for item in catalog:
            if isinstance(item, dict):
                raw_items.append(item)
                if "id" in item and item["id"] is not None:
                    seen_ids.add(str(item["id"]))
    fixtures = getattr(state, "fixture_tracks", None)
    if isinstance(fixtures, dict):
        for key, item in fixtures.items():
            if isinstance(item, dict) and str(key) not in seen_ids:
                entry = item if item.get("id") is not None else {**item, "id": key}
                raw_items.append(entry)
                if entry.get("id") is not None:
                    seen_ids.add(str(entry["id"]))

    items: list[_ScopedTrack] = []
    for raw in raw_items:
        artist = str(raw.get("artist") or "Unknown")
        title = str(raw.get("title") or "")
        ckey = str(raw.get("canonical_key") or canonical_key(artist, title))
        akey = norm(artist) or ckey
        album_name = str(raw.get("album") or artist)
        album_key = norm(album_name)
        arid = _safe_uuid(raw.get("artist_id")) or deterministic_artist_uuid(akey)
        alid = _safe_uuid(raw.get("album_id")) or deterministic_album_uuid(akey, album_key)
        trid = _safe_uuid(raw.get("id")) or deterministic_track_uuid(ckey)
        duration_ms = max(0, _parse_int(raw.get("duration_ms")) or 0)
        year = _parse_int(raw.get("year"))
        genre = str(raw["genre"]) if raw.get("genre") else None
        track_no = _parse_int(raw.get("track"))
        disc_no = _parse_int(raw.get("disc_number"))
        artwork = raw.get("artwork_url")
        cover = album_id(alid) if artwork else None
        items.append(
            _ScopedTrack(
                record=TrackRecord(
                    id=trid,
                    canonical_key=ckey,
                    title=title or ckey,
                    artist=artist,
                    artist_id=arid,
                    album=album_name,
                    album_id=alid,
                    duration_ms=duration_ms,
                    track=track_no,
                    disc_number=disc_no,
                    year=year,
                    genre=genre,
                    cover_art=cover,
                    content_type=str(raw.get("content_type") or "audio/mpeg"),
                    suffix=str(raw.get("suffix") or "mp3"),
                    bit_rate=_parse_int(raw.get("bit_rate")),
                    size=_parse_int(raw.get("size")),
                    play_count=max(0, _parse_int(raw.get("play_count")) or 0),
                    user_rating=_parse_int(raw.get("user_rating")),
                    starred=str(raw["starred"]) if raw.get("starred") else None,
                    created=str(raw["created"]) if raw.get("created") else None,
                ),
                artist_key=akey,
                album_key=album_key,
            )
        )
    return items


async def _load_scoped(ctx: SubsonicContext, user_id: UUID) -> list[_ScopedTrack]:
    if ctx.database_url is None:
        return _fixture_to_scoped(ctx.app)
    conn = await asyncpg.connect(ctx.database_url)
    try:
        rows = await conn.fetch(LIBRARY_SCOPE_SQL, user_id)
    finally:
        await conn.close()
    return [_row_to_scoped(row) for row in rows]


@dataclass
class _AlbumAgg:
    id: UUID
    name: str
    artist: str
    artist_id: UUID
    tracks: list[_ScopedTrack]
    last_played_at: datetime | None = None

    def to_record(self) -> AlbumRecord:
        duration_s = sum(max(0, t.record.duration_ms // 1000) for t in self.tracks)
        years = [t.record.year for t in self.tracks if t.record.year is not None]
        genre = next((t.record.genre for t in self.tracks if t.record.genre), None)
        cover = next((t.record.cover_art for t in self.tracks if t.record.cover_art), None)
        starred_vals = [t.record.starred for t in self.tracks if t.record.starred]
        created_vals = [t.record.created for t in self.tracks if t.record.created]
        ratings = [t.record.user_rating for t in self.tracks if t.record.user_rating is not None]
        play_count = sum(t.record.play_count for t in self.tracks)
        avg_rating = round(sum(ratings) / len(ratings)) if ratings else None
        return AlbumRecord(
            id=self.id,
            name=self.name,
            artist=self.artist,
            artist_id=self.artist_id,
            song_count=len(self.tracks),
            duration_s=duration_s,
            year=max(years) if years else None,
            genre=genre,
            cover_art=cover,
            created=min(created_vals) if created_vals else None,
            starred=min(starred_vals) if starred_vals else None,
            user_rating=avg_rating,
            play_count=play_count,
        )

    def rating_key(self) -> tuple[float, int] | None:
        ratings = [t.record.user_rating for t in self.tracks if t.record.user_rating is not None]
        if not ratings:
            return None
        return sum(ratings) / len(ratings), len(ratings)

    def has_starred(self) -> bool:
        return any(t.record.starred is not None for t in self.tracks)

    def listen_count(self) -> int:
        return sum(t.record.play_count for t in self.tracks)


def _group_albums(items: list[_ScopedTrack]) -> dict[UUID, _AlbumAgg]:
    albums: dict[UUID, _AlbumAgg] = {}
    for item in items:
        rec = item.record
        agg = albums.get(rec.album_id)
        if agg is None:
            agg = _AlbumAgg(
                id=rec.album_id,
                name=rec.album,
                artist=rec.artist,
                artist_id=rec.artist_id,
                tracks=[],
                last_played_at=item.last_played_at,
            )
            albums[rec.album_id] = agg
        agg.tracks.append(item)
        if item.last_played_at is not None and (
            agg.last_played_at is None or item.last_played_at > agg.last_played_at
        ):
            agg.last_played_at = item.last_played_at
    return albums


def _group_artists(items: list[_ScopedTrack]) -> list[ArtistRecord]:
    albums = _group_albums(items)
    by_artist: dict[UUID, dict[str, Any]] = {}
    for agg in albums.values():
        entry = by_artist.get(agg.artist_id)
        if entry is None:
            entry = {
                "id": agg.artist_id,
                "name": agg.artist,
                "album_count": 0,
                "cover_art": None,
                "starred": None,
            }
            by_artist[agg.artist_id] = entry
        entry["album_count"] += 1
        for item in agg.tracks:
            if entry["cover_art"] is None and item.record.cover_art:
                entry["cover_art"] = item.record.cover_art
            if item.record.starred is not None and (
                entry["starred"] is None or item.record.starred < entry["starred"]
            ):
                entry["starred"] = item.record.starred
    artists = [
        ArtistRecord(
            id=v["id"],
            name=v["name"],
            album_count=v["album_count"],
            cover_art=v["cover_art"],
            starred=v["starred"],
        )
        for v in by_artist.values()
    ]
    artists.sort(key=lambda a: (a.name.casefold(), str(a.id)))
    return artists


def _slice(seq: list[Any], size: int, offset: int) -> list[Any]:
    if size <= 0:
        return []
    start = max(0, offset)
    return seq[start : start + size]


def _title_key_for(ckey: str, title: str, *, artist_key: str = "") -> str:
    prefix = f"{artist_key}|"
    if artist_key and ckey.startswith(prefix):
        suffix = ckey[len(prefix) :].strip()
        if suffix:
            return suffix
    if "|" in ckey:
        suffix = ckey.split("|", 1)[1].strip()
        if suffix:
            return suffix
    return norm(title)


def _collect_catalog_id_rows(
    items: Sequence[_ScopedTrack],
    *,
    artists: bool = False,
    albums: bool = False,
    tracks: bool = False,
) -> list[tuple[str, UUID, str, str, str, str]]:
    seen: set[tuple[str, UUID]] = set()
    rows: list[tuple[str, UUID, str, str, str, str]] = []

    def add(kind: str, uid: UUID, akey: str, alkey: str, tkey: str, ckey: str) -> None:
        if not akey:
            return
        pair = (kind, uid)
        if pair in seen:
            return
        seen.add(pair)
        rows.append((kind, uid, akey, alkey, tkey, ckey))

    for item in items:
        rec = item.record
        akey = item.artist_key
        alkey = item.album_key
        if artists:
            det_ar = deterministic_artist_uuid(akey)
            add("artist", det_ar, akey, "", "", "")
            if rec.artist_id != det_ar:
                add("artist", rec.artist_id, akey, "", "", "")
        if albums:
            det_al = deterministic_album_uuid(akey, alkey)
            add("album", det_al, akey, alkey, "", "")
            if rec.album_id != det_al:
                add("album", rec.album_id, akey, alkey, "", "")
        if tracks:
            tkey = _title_key_for(rec.canonical_key, rec.title, artist_key=akey)
            det_tr = deterministic_track_uuid(rec.canonical_key)
            add("track", det_tr, akey, alkey, tkey, rec.canonical_key)
            if rec.id != det_tr:
                add("track", rec.id, akey, alkey, tkey, rec.canonical_key)
    return rows


async def _persist_catalog_ids_conn(
    conn: Any,
    rows: Sequence[tuple[str, UUID, str, str, str, str]],
) -> None:
    if not rows:
        return
    await conn.execute(
        _PERSIST_CATALOG_IDS_SQL,
        [r[0] for r in rows],
        [r[1] for r in rows],
        [r[2] for r in rows],
        [r[3] for r in rows],
        [r[4] for r in rows],
        [r[5] for r in rows],
    )


async def _persist_catalog_ids(
    ctx: SubsonicContext,
    rows: Sequence[tuple[str, UUID, str, str, str, str]],
) -> None:
    if not rows or ctx.database_url is None:
        return
    conn = await asyncpg.connect(ctx.database_url)
    try:
        await _persist_catalog_ids_conn(conn, rows)
    finally:
        await conn.close()


def _add_id_row(
    rows: dict[tuple[str, UUID], tuple[str, UUID, str, str, str, str]],
    kind: str,
    uid: UUID,
    akey: str,
    alkey: str,
    tkey: str,
    ckey: str,
) -> None:
    if not akey:
        return
    pair = (kind, uid)
    if pair not in rows:
        rows[pair] = (kind, uid, akey, alkey, tkey, ckey)


def _artist_id_rows(
    entries: Sequence[tuple[ArtistRecord, str]],
) -> list[tuple[str, UUID, str, str, str, str]]:
    rows: dict[tuple[str, UUID], tuple[str, UUID, str, str, str, str]] = {}
    for rec, akey in entries:
        det_ar = deterministic_artist_uuid(akey)
        _add_id_row(rows, "artist", det_ar, akey, "", "", "")
        if rec.id != det_ar:
            _add_id_row(rows, "artist", rec.id, akey, "", "", "")
    return list(rows.values())


def _album_id_rows(
    entries: Sequence[tuple[AlbumRecord, str, str]],
) -> list[tuple[str, UUID, str, str, str, str]]:
    rows: dict[tuple[str, UUID], tuple[str, UUID, str, str, str, str]] = {}
    for rec, akey, alkey in entries:
        det_ar = deterministic_artist_uuid(akey)
        _add_id_row(rows, "artist", det_ar, akey, "", "", "")
        if rec.artist_id != det_ar:
            _add_id_row(rows, "artist", rec.artist_id, akey, "", "", "")
        det_al = deterministic_album_uuid(akey, alkey)
        _add_id_row(rows, "album", det_al, akey, alkey, "", "")
        if rec.id != det_al:
            _add_id_row(rows, "album", rec.id, akey, alkey, "", "")
    return list(rows.values())


async def list_visible_artists(ctx: SubsonicContext, user_id: UUID) -> list[ArtistRecord]:
    if ctx.database_url is None:
        return _group_artists(_fixture_to_scoped(ctx.app))
    conn = await asyncpg.connect(ctx.database_url)
    try:
        rows = await conn.fetch(_LIST_ARTISTS_SQL, user_id)
        entries = [_artist_row_to_record(row) for row in rows]
        await _persist_catalog_ids_conn(conn, _artist_id_rows(entries))
    finally:
        await conn.close()
    return [rec for rec, _ in entries]


async def get_visible_artist(
    ctx: SubsonicContext,
    user_id: UUID,
    artist_uuid: UUID,
) -> tuple[ArtistRecord, list[AlbumRecord]] | None:
    if ctx.database_url is None:
        items = _fixture_to_scoped(ctx.app)
        matched = [item for item in items if item.record.artist_id == artist_uuid]
        if not matched:
            return None
        artist = _group_artists(matched)[0]
        albums = [agg.to_record() for agg in _group_albums(matched).values()]
        albums.sort(key=lambda a: (-(a.year or 0), a.name.casefold(), str(a.id)))
        return artist, albums

    conn = await asyncpg.connect(ctx.database_url)
    try:
        candidate_keys: list[str] = []
        seen_keys: set[str] = set()

        def _add_key(raw_key: str) -> None:
            if raw_key and raw_key not in seen_keys:
                seen_keys.add(raw_key)
                candidate_keys.append(raw_key)

        for row in await conn.fetch(_LOOKUP_ARTIST_ID_SQL, artist_uuid):
            _add_key(str(row["artist_key"]))

        mb_artist_keys: set[str] = set()
        for row in await conn.fetch(_LOOKUP_MB_ARTIST_SQL, artist_uuid):
            mb_key = norm(str(row["name"] or ""))
            if mb_key:
                mb_artist_keys.add(mb_key)
                _add_key(mb_key)

        for row in await conn.fetch(_PERSONAL_ARTIST_CANDIDATES_SQL, user_id):
            akey = _artist_key_for(None, str(row["canonical_key"]), str(row["artist"] or ""))
            if deterministic_artist_uuid(akey) == artist_uuid:
                _add_key(akey)

        if not candidate_keys:
            count = int(await conn.fetchval(_SMALL_DB_COUNT_SQL) or 0)
            if count <= 5000:
                for row in await conn.fetch(_SMALL_DB_OPEN_KEYS_SQL):
                    akey = str(row["artist_key"])
                    if deterministic_artist_uuid(akey) == artist_uuid:
                        _add_key(akey)

        if not candidate_keys:
            return None

        rows = await conn.fetch(_SCOPED_BY_ARTIST_KEYS_SQL, user_id, candidate_keys)
        items = [_row_to_scoped(row) for row in rows]
        matched = [
            item
            for item in items
            if item.record.artist_id == artist_uuid or item.artist_key in mb_artist_keys
        ]
        if not matched:
            return None
        await _persist_catalog_ids_conn(
            conn, _collect_catalog_id_rows(matched, artists=True, albums=True)
        )
    finally:
        await conn.close()
    artist = _group_artists(matched)[0]
    albums = [agg.to_record() for agg in _group_albums(matched).values()]
    albums.sort(key=lambda a: (-(a.year or 0), a.name.casefold(), str(a.id)))
    return artist, albums


async def get_visible_album(
    ctx: SubsonicContext,
    user_id: UUID,
    album_uuid: UUID,
) -> tuple[AlbumRecord, list[TrackRecord]] | None:
    if ctx.database_url is None:
        items = _fixture_to_scoped(ctx.app)
        matched = [item for item in items if item.record.album_id == album_uuid]
        if not matched:
            return None
        agg = _group_albums(matched)[album_uuid]
        songs = sorted(
            (item.record for item in agg.tracks),
            key=lambda t: (t.disc_number or 0, t.track or 0, t.title.casefold(), str(t.id)),
        )
        return agg.to_record(), songs

    conn = await asyncpg.connect(ctx.database_url)
    try:
        det_artist_keys: list[str] = []
        seen_det_artist_keys: set[str] = set()
        candidate_ckeys: list[str] = []
        seen_ckeys: set[str] = set()
        candidate_track_uuids: list[UUID] = []
        seen_track_uuids: set[UUID] = set()

        def _add_det_artist_key(raw_key: str) -> None:
            if raw_key and raw_key not in seen_det_artist_keys:
                seen_det_artist_keys.add(raw_key)
                det_artist_keys.append(raw_key)

        def _add_ckey(raw_ckey: str) -> None:
            if raw_ckey and raw_ckey not in seen_ckeys:
                seen_ckeys.add(raw_ckey)
                candidate_ckeys.append(raw_ckey)

        def _add_track_uuid(raw_uuid: Any) -> None:
            parsed = _safe_uuid(raw_uuid)
            if parsed is not None and parsed not in seen_track_uuids:
                seen_track_uuids.add(parsed)
                candidate_track_uuids.append(parsed)

        for row in await conn.fetch(_LOOKUP_ALBUM_ID_SQL, album_uuid):
            akey = str(row["artist_key"])
            alkey = str(row["album_key"] or "")
            if not alkey and deterministic_album_uuid(akey, "") == album_uuid:
                _add_det_artist_key(akey)

        for row in await conn.fetch(_LOOKUP_MB_ALBUM_KEYS_SQL, album_uuid):
            _add_ckey(str(row["canonical_key"]))

        for row in await conn.fetch(_PERSONAL_ALBUM_CANDIDATES_SQL, user_id, album_uuid):
            ckey = str(row["canonical_key"])
            akey = _artist_key_for(None, ckey, str(row["artist"] or ""))
            if bool(row["matches_mb_album"]):
                _add_ckey(ckey)
                _add_track_uuid(row["track_uuid"])
            elif deterministic_album_uuid(akey, "") == album_uuid:
                _add_det_artist_key(akey)
                _add_ckey(ckey)
                _add_track_uuid(row["track_uuid"])

        if not det_artist_keys and not candidate_ckeys and not candidate_track_uuids:
            count = int(await conn.fetchval(_SMALL_DB_COUNT_SQL) or 0)
            if count <= 5000:
                for row in await conn.fetch(_SMALL_DB_OPEN_KEYS_SQL):
                    akey = str(row["artist_key"])
                    if deterministic_album_uuid(akey, "") == album_uuid:
                        _add_det_artist_key(akey)

        if not det_artist_keys and not candidate_ckeys and not candidate_track_uuids:
            return None

        rows = await conn.fetch(
            _SCOPED_BY_ALBUM_CANDIDATES_SQL,
            user_id,
            det_artist_keys,
            candidate_ckeys,
            candidate_track_uuids,
            album_uuid,
        )
        items = [_row_to_scoped(row) for row in rows]
        matched = [item for item in items if item.record.album_id == album_uuid]
        if not matched:
            return None
        await _persist_catalog_ids_conn(
            conn, _collect_catalog_id_rows(matched, artists=True, albums=True, tracks=True)
        )
    finally:
        await conn.close()
    agg = _group_albums(matched)[album_uuid]
    songs = sorted(
        (item.record for item in agg.tracks),
        key=lambda t: (t.disc_number or 0, t.track or 0, t.title.casefold(), str(t.id)),
    )
    return agg.to_record(), songs


async def list_visible_albums(
    ctx: SubsonicContext,
    user_id: UUID,
    *,
    list_type: str,
    size: int,
    offset: int,
    genre: str | None = None,
    from_year: int | None = None,
    to_year: int | None = None,
) -> list[AlbumRecord]:
    if size <= 0:
        return []
    safe_offset = max(0, offset)
    if safe_offset > _MAX_SQL_OFFSET:
        return []
    if ctx.database_url is None:
        items = _fixture_to_scoped(ctx.app)
        aggs = list(_group_albums(items).values())
        if genre:
            aggs = [agg for agg in aggs if _matches_genre(agg.to_record().genre, genre)]
        if from_year is not None or to_year is not None:
            aggs = [
                agg
                for agg in aggs
                if _matches_year(agg.to_record().year, from_year, to_year)
            ]

        if list_type == "starred":
            aggs = [agg for agg in aggs if agg.has_starred()]
            aggs.sort(key=lambda agg: (agg.to_record().starred or "", str(agg.id)))
        elif list_type == "highest":
            scored: list[tuple[float, int, _AlbumAgg]] = []
            for agg in aggs:
                rk = agg.rating_key()
                if rk is not None:
                    scored.append((rk[0], rk[1], agg))
            scored.sort(key=lambda entry: (-entry[0], -entry[1], str(entry[2].id)))
            aggs = [entry[2] for entry in scored]
        elif list_type == "frequent":
            aggs.sort(key=lambda agg: (-agg.listen_count(), str(agg.id)))
        elif list_type == "recent":
            aggs.sort(
                key=lambda agg: (
                    agg.last_played_at is None,
                    -(agg.last_played_at.timestamp() if agg.last_played_at is not None else 0.0),
                    str(agg.id),
                )
            )
        elif list_type == "newest":
            aggs.sort(key=lambda agg: (-(agg.to_record().year or 0), str(agg.id)))
        elif list_type == "alphabeticalByName":
            aggs.sort(key=lambda agg: (agg.name.casefold(), str(agg.id)))
        elif list_type == "alphabeticalByArtist":
            aggs.sort(key=lambda agg: (agg.artist.casefold(), agg.name.casefold(), str(agg.id)))
        elif list_type == "byYear":
            desc = from_year is not None and to_year is not None and from_year > to_year
            aggs.sort(
                key=lambda agg: (
                    -(agg.to_record().year or 0) if desc else (agg.to_record().year or 0),
                    agg.name.casefold(),
                    str(agg.id),
                )
            )
        elif list_type == "random":
            random.shuffle(aggs)
        else:
            aggs.sort(key=lambda agg: (agg.name.casefold(), str(agg.id)))

        sliced = _slice(aggs, size, safe_offset)
        return [agg.to_record() for agg in sliced]

    low_year, high_year = _year_bounds(from_year, to_year)
    sql = _build_album_list_sql(list_type=list_type, from_year=from_year, to_year=to_year)
    genre_param = genre.strip() if genre and genre.strip() else None
    conn = await asyncpg.connect(ctx.database_url)
    try:
        rows = await conn.fetch(sql, user_id, genre_param, low_year, high_year, size, safe_offset)
        entries = [_album_row_to_record(row) for row in rows]
        await _persist_catalog_ids_conn(conn, _album_id_rows(entries))
    finally:
        await conn.close()
    return [rec for rec, _, _ in entries]


_LIST_GENRES_SQL = (
    "WITH "
    + _IS_LARGE_CATALOG_CTE
    + ",\n"
    + _build_scoped_cte_sql(catalog_where="NOT (SELECT v FROM is_large)", personal_where="NOT (SELECT v FROM is_large)")[5:]
    + f""",
genres_small AS (
    SELECT
        e.genre AS genre,
        COUNT(*)::integer AS song_count,
        COUNT(DISTINCT e.album_group_key)::integer AS album_count
    FROM enriched e
    WHERE NOT (SELECT v FROM is_large)
      AND e.genre IS NOT NULL AND e.genre <> ''
    GROUP BY e.genre
),
fast_genre_songs AS (
    SELECT
        ag.genre AS genre,
        COUNT(*)::integer AS song_count
    FROM catalog_tracks ct
    INNER JOIN open_keys ok ON ok.artist_key = ct.artist_key
    INNER JOIN artist_genres ag ON ag.artist_key = ct.artist_key
    WHERE (SELECT v FROM is_large)
      AND ag.genre IS NOT NULL AND ag.genre <> ''
    GROUP BY ag.genre
),
fast_genre_albums AS (
    SELECT
        ag.genre AS genre,
        COUNT(DISTINCT substr(t.artwork_url, 12))::integer AS album_count
    FROM tracks t
    INNER JOIN open_keys ok ON ok.artist_key = split_part(t.canonical_key, '|', 1)
    INNER JOIN artist_genres ag ON ag.artist_key = split_part(t.canonical_key, '|', 1)
    WHERE (SELECT v FROM is_large)
      AND {_COVER_ALBUM_UUID_COND}
      AND ag.genre IS NOT NULL AND ag.genre <> ''
    GROUP BY ag.genre
),
genres_fast AS (
    SELECT
        s.genre AS genre,
        s.song_count AS song_count,
        GREATEST(COALESCE(a.album_count, 0), 1)::integer AS album_count
    FROM fast_genre_songs s
    LEFT JOIN fast_genre_albums a ON a.genre = s.genre
    WHERE (SELECT v FROM is_large)
)
SELECT genre, song_count, album_count
FROM (
    SELECT * FROM genres_small WHERE NOT (SELECT v FROM is_large)
    UNION ALL
    SELECT * FROM genres_fast WHERE (SELECT v FROM is_large)
) g
ORDER BY lower(genre), genre
"""
)


async def list_visible_genres(
    ctx: SubsonicContext,
    user_id: UUID,
) -> list[tuple[str, int, int]]:
    if ctx.database_url is None:
        items = _fixture_to_scoped(ctx.app)
        counts: dict[str, tuple[int, set[UUID]]] = {}
        for item in items:
            genre = item.record.genre
            if not genre:
                continue
            song_count, album_ids = counts.get(genre, (0, set()))
            album_ids.add(item.record.album_id)
            counts[genre] = (song_count + 1, album_ids)
        result = [
            (name, song_count, len(album_ids))
            for name, (song_count, album_ids) in counts.items()
        ]
        result.sort(key=lambda entry: entry[0].casefold())
        return result

    conn = await asyncpg.connect(ctx.database_url)
    try:
        rows = await conn.fetch(_LIST_GENRES_SQL, user_id)
    finally:
        await conn.close()
    result = [
        (str(row["genre"]), int(row["song_count"]), int(row["album_count"]))
        for row in rows
    ]
    result.sort(key=lambda entry: entry[0].casefold())
    return result


def _fixture_disliked_keys(app: Any, user_id: UUID) -> set[str]:
    state = getattr(app, "state", None)
    if state is None:
        return set()
    disliked = getattr(state, "fixture_disliked", None)
    if not isinstance(disliked, dict):
        return set()
    entries = disliked.get(str(user_id))
    if entries is None:
        entries = disliked.get(user_id)
    if not entries:
        return set()
    return {str(entry) for entry in entries}


async def list_random_visible_tracks(
    ctx: SubsonicContext,
    user_id: UUID,
    *,
    size: int,
    genre: str | None = None,
    from_year: int | None = None,
    to_year: int | None = None,
) -> list[TrackRecord]:
    if size <= 0:
        return []
    if ctx.database_url is None:
        items = _fixture_to_scoped(ctx.app)
        disliked = _fixture_disliked_keys(ctx.app, user_id)
        eligible = [
            item
            for item in items
            if _matches_genre(item.record.genre, genre)
            and _matches_year(item.record.year, from_year, to_year)
            and item.record.canonical_key not in disliked
            and str(item.record.id) not in disliked
        ]
        if len(eligible) <= size:
            random.shuffle(eligible)
            chosen = eligible
        else:
            chosen = random.sample(eligible, size)
        return [item.record for item in chosen]

    low_year, high_year = _year_bounds(from_year, to_year)
    genre_param = genre.strip() if genre and genre.strip() else None
    conn = await asyncpg.connect(ctx.database_url)
    try:
        count = int(await conn.fetchval(_SMALL_DB_COUNT_SQL) or 0)
        random_sql = _RANDOM_TRACKS_FAST_SQL if count > 5000 else _RANDOM_TRACKS_SQL
        rows = await conn.fetch(random_sql, user_id, genre_param, low_year, high_year, size)
        chosen = [_row_to_scoped(row) for row in rows]
        await _persist_catalog_ids_conn(
            conn, _collect_catalog_id_rows(chosen, artists=True, albums=True, tracks=True)
        )
    finally:
        await conn.close()
    return [item.record for item in chosen]


async def search_visible(
    ctx: SubsonicContext,
    user_id: UUID,
    *,
    query: str,
    artist_count: int,
    artist_offset: int,
    album_count: int,
    album_offset: int,
    song_count: int,
    song_offset: int,
) -> tuple[list[ArtistRecord], list[AlbumRecord], list[TrackRecord]]:
    if ctx.database_url is None:
        items = _fixture_to_scoped(ctx.app)
        needle = query.strip().casefold()

        artists = _group_artists(items)
        albums = [agg.to_record() for agg in _group_albums(items).values()]
        albums.sort(key=lambda a: (a.name.casefold(), a.artist.casefold(), str(a.id)))
        songs = [item.record for item in items]
        songs.sort(key=lambda t: (t.title.casefold(), t.artist.casefold(), str(t.id)))

        if needle:
            artists = [a for a in artists if needle in a.name.casefold()]
            albums = [
                a
                for a in albums
                if needle in a.name.casefold() or needle in a.artist.casefold()
            ]
            songs = [
                t
                for t in songs
                if needle in t.title.casefold()
                or needle in t.artist.casefold()
                or needle in t.album.casefold()
            ]

        return (
            _slice(artists, artist_count, artist_offset),
            _slice(albums, album_count, album_offset),
            _slice(songs, song_count, song_offset),
        )

    stripped = query.strip()
    has_query = bool(stripped)
    pattern = _ilike_pattern(stripped) if has_query else None
    safe_ar_off = max(0, artist_offset)
    safe_al_off = max(0, album_offset)
    safe_so_off = max(0, song_offset)
    need_artists = artist_count > 0 and safe_ar_off <= _MAX_SQL_OFFSET
    need_albums = album_count > 0 and safe_al_off <= _MAX_SQL_OFFSET
    need_songs = song_count > 0 and safe_so_off <= _MAX_SQL_OFFSET
    if not (need_artists or need_albums or need_songs):
        return [], [], []

    artist_entries: list[tuple[ArtistRecord, str]] = []
    album_entries: list[tuple[AlbumRecord, str, str]] = []
    song_items: list[_ScopedTrack] = []
    conn = await asyncpg.connect(ctx.database_url)
    try:
        if need_artists:
            sql = _build_search_artists_sql(has_query=has_query)
            args: tuple[Any, ...] = (
                (user_id, pattern, artist_count, safe_ar_off)
                if has_query
                else (user_id, artist_count, safe_ar_off)
            )
            artist_entries = [_artist_row_to_record(r) for r in await conn.fetch(sql, *args)]
        if need_albums:
            sql = _build_search_albums_sql(has_query=has_query)
            args = (
                (user_id, pattern, album_count, safe_al_off)
                if has_query
                else (user_id, album_count, safe_al_off)
            )
            album_entries = [_album_row_to_record(r) for r in await conn.fetch(sql, *args)]
        if need_songs:
            sql = _build_search_songs_sql(has_query=has_query)
            args = (
                (user_id, pattern, song_count, safe_so_off)
                if has_query
                else (user_id, song_count, safe_so_off)
            )
            song_items = [_row_to_scoped(r) for r in await conn.fetch(sql, *args)]

        id_rows: list[tuple[str, UUID, str, str, str, str]] = []
        id_rows.extend(_artist_id_rows(artist_entries))
        id_rows.extend(_album_id_rows(album_entries))
        id_rows.extend(
            _collect_catalog_id_rows(song_items, artists=True, albums=True, tracks=True)
        )
        deduped_rows = list({(r[0], r[1]): r for r in id_rows}.values())
        await _persist_catalog_ids_conn(conn, deduped_rows)
    finally:
        await conn.close()

    return (
        [rec for rec, _ in artist_entries],
        [rec for rec, _, _ in album_entries],
        [item.record for item in song_items],
    )


def _match_scoped_into_result(
    items: Sequence[_ScopedTrack],
    raws_by_uuid: dict[UUID, list[str]],
    target_ckey_set: set[str],
    result: dict[str, TrackRecord],
) -> None:
    for item in items:
        rec = item.record
        if rec.canonical_key in target_ckey_set and rec.canonical_key not in result:
            result[rec.canonical_key] = rec
        if not raws_by_uuid:
            continue
        candidate_uuids = {rec.id, *item.alias_uuids, deterministic_track_uuid(rec.canonical_key)}
        for uid in candidate_uuids:
            raws = raws_by_uuid.get(uid)
            if not raws:
                continue
            for raw in raws:
                if raw not in result:
                    result[raw] = rec


async def resolve_visible_tracks_batch(
    ctx: SubsonicContext,
    user_id: UUID,
    raw_ids: Sequence[str],
    *,
    canonical_keys: Sequence[str] = (),
) -> dict[str, TrackRecord]:
    """Resolve track IDs and canonical keys in a single batched scope query."""
    raws_by_uuid: dict[UUID, list[str]] = {}
    for raw in raw_ids:
        parsed = parse_track_id(raw)
        if parsed is None:
            continue
        raws_by_uuid.setdefault(parsed, [])
        if raw not in raws_by_uuid[parsed]:
            raws_by_uuid[parsed].append(raw)

    target_ckeys = list(dict.fromkeys(k for k in canonical_keys if k))
    target_ckey_set = set(target_ckeys)
    if not raws_by_uuid and not target_ckeys:
        return {}

    result: dict[str, TrackRecord] = {}
    if ctx.database_url is None:
        _match_scoped_into_result(
            _fixture_to_scoped(ctx.app), raws_by_uuid, target_ckey_set, result
        )
        return result

    target_uuids = list(raws_by_uuid.keys())
    conn = await asyncpg.connect(ctx.database_url)
    try:
        rows = await conn.fetch(_RESOLVE_BATCH_SQL, user_id, target_uuids, target_ckeys)
        _match_scoped_into_result(
            [_row_to_scoped(row) for row in rows],
            raws_by_uuid,
            target_ckey_set,
            result,
        )

        # Guarded fallback 1: personal-only rows with track_id IS NULL queried by deterministic UUID
        unresolved_uuids = {
            uid
            for uid, raws in raws_by_uuid.items()
            if any(raw not in result for raw in raws)
        }
        if unresolved_uuids:
            pers_rows = await conn.fetch(_PERSONAL_UNTRACKED_KEYS_SQL, user_id)
            pers_ckeys = [
                ck
                for row in pers_rows
                if (ck := str(row["canonical_key"] or ""))
                and deterministic_track_uuid(ck) in unresolved_uuids
            ]
            if pers_ckeys:
                pf_rows = await conn.fetch(
                    _RESOLVE_BATCH_SQL, user_id, list(unresolved_uuids), pers_ckeys
                )
                _match_scoped_into_result(
                    [_row_to_scoped(row) for row in pf_rows],
                    raws_by_uuid,
                    target_ckey_set,
                    result,
                )
                unresolved_uuids = {
                    uid
                    for uid, raws in raws_by_uuid.items()
                    if any(raw not in result for raw in raws)
                }

        # Guarded fallback 2 ONLY for small test DBs (<= 5000 catalog_tracks rows)
        # when a deterministic UUID has not yet been recorded in subsonic_catalog_ids.
        if unresolved_uuids:
            reg_rows = await conn.fetch(_REGISTERED_TRACK_IDS_SQL, list(unresolved_uuids))
            registered_uuids = {
                u for row in reg_rows if (u := _safe_uuid(row["id"])) is not None
            }
            unresolved_uuids -= registered_uuids
        if unresolved_uuids:
            count = int(await conn.fetchval(_SMALL_DB_COUNT_SQL) or 0)
            if count <= 5000:
                cat_rows = await conn.fetch(_SMALL_DB_CATALOG_KEYS_SQL)
                fallback_ckeys: list[str] = []
                persist_rows: list[tuple[str, UUID, str, str, str, str]] = []
                for cat_row in cat_rows:
                    akey = str(cat_row["artist_key"])
                    tkey = str(cat_row["title_key"])
                    ckey = f"{akey}|{tkey}"
                    det_uid = deterministic_track_uuid(ckey)
                    if det_uid in unresolved_uuids:
                        fallback_ckeys.append(ckey)
                        persist_rows.append(("track", det_uid, akey, "", tkey, ckey))
                if fallback_ckeys:
                    await conn.execute(
                        _PERSIST_CATALOG_IDS_SQL,
                        [r[0] for r in persist_rows],
                        [r[1] for r in persist_rows],
                        [r[2] for r in persist_rows],
                        [r[3] for r in persist_rows],
                        [r[4] for r in persist_rows],
                        [r[5] for r in persist_rows],
                    )
                    fb_rows = await conn.fetch(
                        _RESOLVE_BATCH_SQL, user_id, list(unresolved_uuids), fallback_ckeys
                    )
                    _match_scoped_into_result(
                        [_row_to_scoped(row) for row in fb_rows],
                        raws_by_uuid,
                        target_ckey_set,
                        result,
                    )
    finally:
        await conn.close()
    return result


async def resolve_visible_track(
    ctx: SubsonicContext,
    user_id: UUID,
    raw_id: str,
) -> TrackRecord | None:
    if parse_track_id(raw_id) is None:
        return None
    found = await resolve_visible_tracks_batch(ctx, user_id, [raw_id])
    return found.get(raw_id)


async def list_visible_artist_tracks(
    ctx: SubsonicContext,
    user_id: UUID,
    artist_uuid: UUID,
) -> list[TrackRecord] | None:
    """Return all visible tracks for a single artist UUID without full-catalog scan."""
    if ctx.database_url is None:
        items = _fixture_to_scoped(ctx.app)
        matched = [item.record for item in items if item.record.artist_id == artist_uuid]
        return matched or None

    conn = await asyncpg.connect(ctx.database_url)
    try:
        candidate_keys: list[str] = []
        seen_keys: set[str] = set()

        def _add_key(raw_key: str) -> None:
            if raw_key and raw_key not in seen_keys:
                seen_keys.add(raw_key)
                candidate_keys.append(raw_key)

        for row in await conn.fetch(_LOOKUP_ARTIST_ID_SQL, artist_uuid):
            _add_key(str(row["artist_key"]))

        mb_artist_keys: set[str] = set()
        for row in await conn.fetch(_LOOKUP_MB_ARTIST_SQL, artist_uuid):
            mb_key = norm(str(row["name"] or ""))
            if mb_key:
                mb_artist_keys.add(mb_key)
                _add_key(mb_key)

        for row in await conn.fetch(_PERSONAL_ARTIST_CANDIDATES_SQL, user_id):
            akey = _artist_key_for(None, str(row["canonical_key"]), str(row["artist"] or ""))
            if deterministic_artist_uuid(akey) == artist_uuid:
                _add_key(akey)

        if not candidate_keys:
            count = int(await conn.fetchval(_SMALL_DB_COUNT_SQL) or 0)
            if count <= 5000:
                for row in await conn.fetch(_SMALL_DB_OPEN_KEYS_SQL):
                    akey = str(row["artist_key"])
                    if deterministic_artist_uuid(akey) == artist_uuid:
                        _add_key(akey)

        if not candidate_keys:
            return None

        rows = await conn.fetch(_SCOPED_BY_ARTIST_KEYS_SQL, user_id, candidate_keys)
        items = [_row_to_scoped(row) for row in rows]
        matched = [
            item.record
            for item in items
            if item.record.artist_id == artist_uuid or item.artist_key in mb_artist_keys
        ]
        return matched or None
    finally:
        await conn.close()


async def list_visible_scoped_by_keys(
    ctx: SubsonicContext,
    user_id: UUID,
    canonical_keys: Sequence[str],
) -> list[_ScopedTrack]:
    """Return scoped tracks for an explicit list of canonical keys."""
    target_ckeys = list(dict.fromkeys(k for k in canonical_keys if k))
    if not target_ckeys:
        return []
    if ctx.database_url is None:
        key_set = set(target_ckeys)
        return [
            item
            for item in _fixture_to_scoped(ctx.app)
            if item.record.canonical_key in key_set
        ]
    conn = await asyncpg.connect(ctx.database_url)
    try:
        rows = await conn.fetch(_RESOLVE_BATCH_SQL, user_id, [], target_ckeys)
        return [_row_to_scoped(row) for row in rows]
    finally:
        await conn.close()
