"""OpenSubsonic library mutation and scrobble endpoints (`star`, `unstar`, `getStarred`, `getStarred2`, `setRating`, `scrobble`)."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
from uuid import UUID, uuid5

import asyncpg

from app.library import HISTORY_MAX
from app.subsonic import (
    SubsonicContext,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
)
from app.subsonic_models import (
    TrackRecord,
    format_subsonic_album,
    format_subsonic_artist,
    format_subsonic_song,
    parse_album_id,
    parse_artist_id,
)
from app.subsonic_tracks import (
    _group_albums,
    _group_artists,
    get_visible_album,
    list_visible_artist_tracks,
    list_visible_scoped_by_keys,
    resolve_visible_track,
    resolve_visible_tracks_batch,
)

__all__ = ["SUBSONIC_SCROBBLE_NS", "register_library_methods"]

SUBSONIC_SCROBBLE_NS = UUID("8b7d3c2e-5f1a-4d9c-a2e6-3f4b5c6d7e8f")

_PAUSE_CHECK_SQL = "SELECT 1 FROM history_pause WHERE user_id = $1 AND until > now()"

_INSERT_FAVORITE_SQL = """
INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms, artwork_url)
VALUES ($1, $2, $3, $4, $5, $6, '')
ON CONFLICT (user_id, canonical_key) DO NOTHING
"""

_DELETE_FAVORITES_SQL = """
DELETE FROM favorites
WHERE user_id = $1 AND canonical_key = ANY($2::text[])
"""

_UPSERT_RATING_SQL = """
INSERT INTO ratings (user_id, canonical_key, track_id, title, artist, duration_ms, stars, disliked, rated_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, false, now())
ON CONFLICT (user_id, canonical_key) DO UPDATE
    SET stars = EXCLUDED.stars,
        disliked = false,
        rated_at = now()
"""

_DELETE_RATING_SQL = """
DELETE FROM ratings
WHERE user_id = $1 AND canonical_key = $2 AND NOT disliked
"""

_INSERT_SCROBBLE_SQL = """
INSERT INTO subsonic_scrobbles (user_id, event_id, track_id, played_at)
VALUES ($1, $2, $3, $4)
ON CONFLICT (user_id, event_id) DO NOTHING
RETURNING event_id
"""

_INSERT_LISTEN_SQL = """
INSERT INTO listens (user_id, canonical_key, track_id, title, artist, duration_ms, played_at)
VALUES ($1, $2, $3, $4, $5, $6, $7)
"""

_TRIM_LISTENS_SQL = """
DELETE FROM listens
WHERE user_id = $1 AND id NOT IN (
    SELECT id FROM listens
    WHERE user_id = $1
    ORDER BY played_at DESC, id DESC
    LIMIT $2
)
"""


def _require_db_url(ctx: SubsonicContext) -> str:
    if not ctx.database_url:
        raise SubsonicError(0)
    return ctx.database_url


async def _collect_star_targets(
    ctx: SubsonicContext,
    user_id: UUID,
    *,
    track_ids: list[str],
    album_ids: list[str],
    artist_ids: list[str],
) -> list[TrackRecord]:
    if not track_ids and not album_ids and not artist_ids:
        raise SubsonicError(10)

    collected: list[TrackRecord] = []
    seen_keys: set[str] = set()

    def _add(rec: TrackRecord) -> None:
        if rec.canonical_key not in seen_keys:
            seen_keys.add(rec.canonical_key)
            collected.append(rec)

    if track_ids:
        resolved_tracks = await resolve_visible_tracks_batch(ctx, user_id, track_ids)
        for raw in track_ids:
            track = resolved_tracks.get(raw)
            if track is None:
                raise SubsonicError(70)
            _add(track)

    for raw in album_ids:
        aid = parse_album_id(raw)
        if aid is None:
            raise SubsonicError(70)
        album_res = await get_visible_album(ctx, user_id, aid)
        if album_res is None or not album_res[1]:
            raise SubsonicError(70)
        for rec in album_res[1]:
            _add(rec)

    for raw in artist_ids:
        arid = parse_artist_id(raw)
        if arid is None:
            raise SubsonicError(70)
        artist_tracks = await list_visible_artist_tracks(ctx, user_id, arid)
        if not artist_tracks:
            raise SubsonicError(70)
        for rec in artist_tracks:
            _add(rec)

    return collected


_DECIMAL_INT_RE = re.compile(r"-?[0-9]+")


def _parse_int_strict(raw: str, *, min_value: int | None = None, max_value: int | None = None) -> int:
    stripped = raw.strip()
    if not _DECIMAL_INT_RE.fullmatch(stripped):
        raise SubsonicError(10)
    value = int(stripped)
    if min_value is not None and value < min_value:
        raise SubsonicError(10)
    if max_value is not None and value > max_value:
        raise SubsonicError(10)
    return value


def _parse_submission(raw: str | None) -> bool:
    if raw is None or not raw.strip():
        return True
    lowered = raw.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise SubsonicError(10)


def _parse_scrobble_times(ids: list[str], times_raw: list[str]) -> list[tuple[int, datetime]]:
    if not times_raw:
        now = datetime.now(timezone.utc)
        now_ms = int(now.timestamp() * 1000)
        bucket_ms = (now_ms // 60_000) * 60_000
        return [(bucket_ms, now) for _ in ids]
    if len(times_raw) != len(ids):
        raise SubsonicError(10)
    parsed: list[tuple[int, datetime]] = []
    for raw_time in times_raw:
        ms = _parse_int_strict(raw_time, min_value=0)
        try:
            played_at = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise SubsonicError(10) from None
        parsed.append((ms, played_at))
    return parsed


def _record_now_playing(
    ctx: SubsonicContext,
    user_id: UUID,
    entries: list[tuple[TrackRecord, datetime]],
) -> None:
    store = getattr(ctx.app.state, "subsonic_now_playing", None)
    if not isinstance(store, dict):
        store = {}
        ctx.app.state.subsonic_now_playing = store
    now = datetime.now(timezone.utc)
    if entries:
        track, played_at = entries[-1]
        store[str(user_id)] = {
            "track_id": str(track.id),
            "canonical_key": track.canonical_key,
            "title": track.title,
            "artist": track.artist,
            "played_at": played_at,
            "updated_at": now,
        }


async def _set_starred(
    user: SubsonicUser | None,
    ctx: SubsonicContext,
    *,
    star: bool,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    track_ids = ctx.param_list("id")
    album_ids = ctx.param_list("albumId")
    artist_ids = ctx.param_list("artistId")
    if not track_ids and not album_ids and not artist_ids:
        raise SubsonicError(10)
    db_url = _require_db_url(ctx)
    targets = await _collect_star_targets(
        ctx,
        user_id,
        track_ids=track_ids,
        album_ids=album_ids,
        artist_ids=artist_ids,
    )
    conn = await asyncpg.connect(db_url)
    try:
        async with conn.transaction():
            if star:
                await conn.executemany(
                    _INSERT_FAVORITE_SQL,
                    [
                        (
                            user_id,
                            t.canonical_key,
                            t.id,
                            t.title,
                            t.artist,
                            max(0, t.duration_ms),
                        )
                        for t in targets
                    ],
                )
            else:
                await conn.execute(
                    _DELETE_FAVORITES_SQL,
                    user_id,
                    [t.canonical_key for t in targets],
                )
    finally:
        await conn.close()
    return {}


async def _star(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _set_starred(user, ctx, star=True)


async def _unstar(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _set_starred(user, ctx, star=False)


async def _build_starred(
    user: SubsonicUser | None,
    ctx: SubsonicContext,
    *,
    root_key: str,
    id3: bool,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    db_url = _require_db_url(ctx)
    conn = await asyncpg.connect(db_url)
    try:
        fav_rows = await conn.fetch(
            "SELECT canonical_key FROM favorites WHERE user_id = $1", user_id
        )
    finally:
        await conn.close()
    fav_keys = [str(r["canonical_key"]) for r in fav_rows if r["canonical_key"]]
    if not fav_keys:
        return {root_key: {"artist": [], "album": [], "song": []}}
    scoped = await list_visible_scoped_by_keys(ctx, user_id, fav_keys)

    artists = [a for a in _group_artists(scoped) if a.starred is not None]
    albums = [
        agg.to_record()
        for agg in _group_albums(scoped).values()
        if agg.has_starred()
    ]
    albums.sort(key=lambda a: (a.starred or "", a.name.casefold(), str(a.id)))
    songs = [item.record for item in scoped if item.record.starred is not None]
    songs.sort(key=lambda t: (t.starred or "", t.title.casefold(), str(t.id)))

    return {
        root_key: {
            "artist": [format_subsonic_artist(a, id3=id3) for a in artists],
            "album": [format_subsonic_album(a, id3=id3) for a in albums],
            "song": [format_subsonic_song(t) for t in songs],
        }
    }


async def _get_starred(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _build_starred(user, ctx, root_key="starred", id3=False)


async def _get_starred2(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _build_starred(user, ctx, root_key="starred2", id3=True)


async def _set_rating(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    raw_id = ctx.param("id")
    if not raw_id or not raw_id.strip():
        raise SubsonicError(10)
    raw_rating = ctx.param("rating")
    if raw_rating is None:
        raise SubsonicError(10)
    rating = _parse_int_strict(raw_rating, min_value=0, max_value=5)

    db_url = _require_db_url(ctx)
    track = await resolve_visible_track(ctx, user_id, raw_id.strip())
    if track is None:
        raise SubsonicError(70)
    conn = await asyncpg.connect(db_url)
    try:
        if rating == 0:
            await conn.execute(_DELETE_RATING_SQL, user_id, track.canonical_key)
        else:
            await conn.execute(
                _UPSERT_RATING_SQL,
                user_id,
                track.canonical_key,
                track.id,
                track.title,
                track.artist,
                max(0, track.duration_ms),
                rating,
            )
    finally:
        await conn.close()
    return {}


async def _scrobble(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    raw_ids = ctx.param_list("id")
    if not raw_ids or any(not rid.strip() for rid in raw_ids):
        raise SubsonicError(10)
    ids = [rid.strip() for rid in raw_ids]
    times = _parse_scrobble_times(ids, ctx.param_list("time"))
    submission = _parse_submission(ctx.param("submission"))

    db_url = _require_db_url(ctx)
    conn = await asyncpg.connect(db_url)
    try:
        if submission:
            paused = await conn.fetchval(_PAUSE_CHECK_SQL, user_id)
            if paused is not None:
                return {}

        resolved_map = await resolve_visible_tracks_batch(ctx, user_id, ids)
        resolved: list[tuple[TrackRecord, int, datetime]] = []
        for raw_id, (bucket_ms, played_at) in zip(ids, times, strict=True):
            track = resolved_map.get(raw_id)
            if track is None:
                raise SubsonicError(70)
            resolved.append((track, bucket_ms, played_at))

        if not submission:
            _record_now_playing(
                ctx,
                user_id,
                [(track, played_at) for track, _bucket_ms, played_at in resolved],
            )
            return {}

        inserted_any = False
        async with conn.transaction():
            # Match app/library.py: serialize listens inserts and HISTORY_MAX trimming.
            await conn.execute("LOCK TABLE listens IN SHARE ROW EXCLUSIVE MODE")
            for track, bucket_ms, played_at in resolved:
                event_id = uuid5(
                    SUBSONIC_SCROBBLE_NS, f"{user_id}:{track.id}:{bucket_ms}"
                )
                inserted = await conn.fetchval(
                    _INSERT_SCROBBLE_SQL,
                    user_id,
                    event_id,
                    track.id,
                    played_at,
                )
                if inserted is not None:
                    inserted_any = True
                    await conn.execute(
                        _INSERT_LISTEN_SQL,
                        user_id,
                        track.canonical_key,
                        track.id,
                        track.title,
                        track.artist,
                        max(0, track.duration_ms),
                        played_at,
                    )
            if inserted_any:
                await conn.execute(_TRIM_LISTENS_SQL, user_id, HISTORY_MAX)
    finally:
        await conn.close()
    return {}


def register_library_methods(registry: SubsonicRegistry) -> None:
    """Register OpenSubsonic favorites, ratings, and scrobble endpoints on `registry`."""
    registry.register("star", _star)
    registry.register("unstar", _unstar)
    registry.register("getStarred", _get_starred)
    registry.register("getStarred2", _get_starred2)
    registry.register("setRating", _set_rating)
    registry.register("scrobble", _scrobble)
