"""OpenSubsonic playlist endpoints (`getPlaylists`, `getPlaylist`, `createPlaylist`, `updatePlaylist`, `deletePlaylist`)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.names import norm
from app.subsonic import (
    SubsonicContext,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
)
from app.subsonic_models import (
    PlaylistRecord,
    TrackRecord,
    album_id,
    deterministic_album_uuid,
    deterministic_artist_uuid,
    deterministic_track_uuid,
    format_subsonic_playlist,
)
from app.subsonic_tracks import resolve_visible_tracks_batch

__all__ = ["register_playlist_methods"]

_PLAYLIST_ITEMS_SQL = """
SELECT canonical_key, position, track_id, title, artist, duration_ms, artwork_url, missing
FROM playlist_items
WHERE playlist_id = $1
ORDER BY position ASC, canonical_key ASC
"""

_LOCK_PLAYLIST_SQL = """
SELECT id, name, created_at
FROM playlists
WHERE id = $1 AND user_id = $2
FOR UPDATE
"""


def _iso(value: datetime | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_uuid(raw: str | None, *, missing_code: int = 10) -> UUID:
    stripped = raw.strip() if raw is not None else ""
    if not stripped:
        raise SubsonicError(missing_code)
    try:
        return UUID(stripped)
    except ValueError:
        raise SubsonicError(70) from None


def _parse_remove_indices(raw_values: list[str]) -> list[int]:
    indices: list[int] = []
    for raw in raw_values:
        stripped = raw.strip()
        if not stripped:
            raise SubsonicError(10)
        try:
            indices.append(int(stripped))
        except ValueError:
            raise SubsonicError(10) from None
    return indices


def _require_db_url(ctx: SubsonicContext) -> str:
    if not ctx.database_url:
        raise SubsonicError(0)
    return ctx.database_url


def _row_to_track(row: Any) -> TrackRecord:
    ckey = str(row["canonical_key"])
    raw_artist = str(row["artist"] or "")
    raw_title = str(row["title"] or "")
    missing = bool(row["missing"])
    artist = raw_artist if missing else (raw_artist or "Unknown")
    title = raw_title if missing else (raw_title or ckey)
    artist_key = ckey.split("|", 1)[0].strip() if "|" in ckey else ""
    if not artist_key:
        artist_key = norm(raw_artist) or ckey
    try:
        trid = row["track_id"] if isinstance(row["track_id"], UUID) else UUID(str(row["track_id"]))
    except (ValueError, TypeError):
        trid = deterministic_track_uuid(ckey)
    arid = deterministic_artist_uuid(artist_key)
    alid = deterministic_album_uuid(artist_key, "")
    artwork = str(row["artwork_url"] or "")
    duration_ms = max(0, int(row["duration_ms"] or 0))
    return TrackRecord(
        id=trid,
        canonical_key=ckey,
        title=title,
        artist=artist,
        artist_id=arid,
        album=artist,
        album_id=alid,
        duration_ms=duration_ms,
        cover_art=None if missing else (album_id(alid) if artwork else None),
    )


def _playlist_record(
    *,
    playlist_id: UUID,
    name: str,
    owner: str,
    song_count: int,
    duration_ms: int,
    created_at: datetime | None,
) -> PlaylistRecord:
    stamp = _iso(created_at)
    return PlaylistRecord(
        id=str(playlist_id),
        name=name,
        owner=owner,
        song_count=song_count,
        duration_s=max(0, duration_ms // 1000),
        created=stamp,
        changed=stamp,
        public=False,
    )


async def _resolve_unique_tracks(
    ctx: SubsonicContext,
    user_id: UUID,
    raw_ids: list[str],
) -> list[TrackRecord]:
    if not raw_ids:
        return []
    unique_raw = list(dict.fromkeys(raw_ids))
    resolved = await resolve_visible_tracks_batch(ctx, user_id, unique_raw)
    tracks: list[TrackRecord] = []
    seen_keys: set[str] = set()
    for raw_id in raw_ids:
        track = resolved.get(raw_id)
        if track is None:
            raise SubsonicError(70)
        if track.canonical_key in seen_keys:
            continue
        seen_keys.add(track.canonical_key)
        tracks.append(track)
    return tracks


async def _insert_playlist_rows(
    conn: asyncpg.Connection,
    playlist_id: UUID,
    rows: list[tuple[str, UUID, str, str, int, str, bool]],
) -> None:
    if not rows:
        return
    await conn.executemany(
        """
        INSERT INTO playlist_items
            (playlist_id, canonical_key, position, track_id, title, artist,
             duration_ms, artwork_url, missing)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        """,
        [
            (playlist_id, ckey, pos, trid, title, artist, dur_ms, artwork, missing)
            for pos, (ckey, trid, title, artist, dur_ms, artwork, missing) in enumerate(rows)
        ],
    )


def _track_to_row(track: TrackRecord) -> tuple[str, UUID, str, str, int, str, bool]:
    return (
        track.canonical_key,
        track.id,
        track.title,
        track.artist,
        max(0, track.duration_ms),
        "",
        False,
    )


def _db_row_to_tuple(row: Any) -> tuple[str, UUID, str, str, int, str, bool]:
    return (
        str(row["canonical_key"]),
        row["track_id"] if isinstance(row["track_id"], UUID) else UUID(str(row["track_id"])),
        str(row["title"] or ""),
        str(row["artist"] or ""),
        max(0, int(row["duration_ms"] or 0)),
        str(row["artwork_url"] or ""),
        bool(row["missing"]),
    )


async def _get_playlists(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    assert user is not None
    db_url = _require_db_url(ctx)
    conn = await asyncpg.connect(db_url)
    try:
        rows = await conn.fetch(
            """
            SELECT p.id, p.name, p.created_at,
                   COUNT(i.canonical_key)::integer AS song_count,
                   COALESCE(SUM(i.duration_ms), 0)::bigint AS duration_ms
            FROM playlists p
            LEFT JOIN playlist_items i ON i.playlist_id = p.id
            WHERE p.user_id = $1
            GROUP BY p.id
            ORDER BY p.created_at ASC, p.id ASC
            """,
            user_id,
        )
    finally:
        await conn.close()
    items = [
        format_subsonic_playlist(
            _playlist_record(
                playlist_id=row["id"],
                name=str(row["name"]),
                owner=user.username,
                song_count=int(row["song_count"] or 0),
                duration_ms=int(row["duration_ms"] or 0),
                created_at=row["created_at"],
            )
        )
        for row in rows
    ]
    return {"playlists": {"playlist": items}}


async def _get_playlist(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    assert user is not None
    playlist_id = _parse_uuid(ctx.param("id"), missing_code=10)
    db_url = _require_db_url(ctx)
    conn = await asyncpg.connect(db_url)
    try:
        pl_row = await conn.fetchrow(
            "SELECT id, name, created_at FROM playlists WHERE id = $1 AND user_id = $2",
            playlist_id,
            user_id,
        )
        if pl_row is None:
            raise SubsonicError(70)
        item_rows = await conn.fetch(_PLAYLIST_ITEMS_SQL, playlist_id)
    finally:
        await conn.close()
    live_rows = [row for row in item_rows if not bool(row["missing"])]
    if live_rows:
        live_ids = [str(row["track_id"]) for row in live_rows if row["track_id"] is not None]
        live_ckeys = list(
            dict.fromkeys(str(row["canonical_key"]) for row in live_rows if row["canonical_key"])
        )
        resolved_map = await resolve_visible_tracks_batch(
            ctx,
            user_id,
            live_ids,
            canonical_keys=live_ckeys,
        )
    else:
        resolved_map = {}

    entries: list[TrackRecord] = []
    for row in item_rows:
        if bool(row["missing"]):
            entries.append(_row_to_track(row))
            continue
        raw_tid = str(row["track_id"]) if row["track_id"] is not None else ""
        ckey = str(row["canonical_key"] or "")
        resolved = (resolved_map.get(raw_tid) if raw_tid else None) or (
            resolved_map.get(ckey) if ckey else None
        )
        entries.append(resolved if resolved is not None else _row_to_track(row))
    total_ms = sum(e.duration_ms for e in entries)
    pl = _playlist_record(
        playlist_id=pl_row["id"],
        name=str(pl_row["name"]),
        owner=user.username,
        song_count=len(entries),
        duration_ms=total_ms,
        created_at=pl_row["created_at"],
    )
    return {"playlist": format_subsonic_playlist(pl, entries=entries)}


async def _create_playlist(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    assert user is not None
    raw_playlist_id = ctx.param("playlistId")
    raw_name = ctx.param("name")
    song_ids = ctx.param_list("songId")

    is_overwrite = raw_playlist_id is not None
    target_id: UUID | None = None
    if is_overwrite:
        target_id = _parse_uuid(raw_playlist_id, missing_code=10)
        new_name = raw_name.strip() if raw_name and raw_name.strip() else None
    else:
        new_name = (raw_name or "").strip()
        if not new_name:
            raise SubsonicError(10)

    tracks = await _resolve_unique_tracks(ctx, user_id, song_ids)
    db_url = _require_db_url(ctx)
    conn = await asyncpg.connect(db_url)
    try:
        async with conn.transaction():
            if is_overwrite:
                assert target_id is not None
                pl_row = await conn.fetchrow(_LOCK_PLAYLIST_SQL, target_id, user_id)
                if pl_row is None:
                    raise SubsonicError(70)
                final_name = str(pl_row["name"])
                if new_name is not None:
                    await conn.execute(
                        "UPDATE playlists SET name = $1 WHERE id = $2 AND user_id = $3",
                        new_name,
                        target_id,
                        user_id,
                    )
                    final_name = new_name
                created_at = pl_row["created_at"]
                await conn.execute(
                    "DELETE FROM playlist_items WHERE playlist_id = $1",
                    target_id,
                )
                playlist_id = target_id
            else:
                playlist_id = uuid4()
                assert new_name is not None
                created_at = await conn.fetchval(
                    "INSERT INTO playlists (id, name, user_id) VALUES ($1, $2, $3) RETURNING created_at",
                    playlist_id,
                    new_name,
                    user_id,
                )
                final_name = new_name
            await _insert_playlist_rows(
                conn,
                playlist_id,
                [_track_to_row(t) for t in tracks],
            )
    finally:
        await conn.close()

    total_ms = sum(max(0, t.duration_ms) for t in tracks)
    pl = _playlist_record(
        playlist_id=playlist_id,
        name=final_name,
        owner=user.username,
        song_count=len(tracks),
        duration_ms=total_ms,
        created_at=created_at,
    )
    return {"playlist": format_subsonic_playlist(pl, entries=tracks)}


async def _update_playlist(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    playlist_id = _parse_uuid(ctx.param("playlistId"), missing_code=10)
    raw_name = ctx.param("name")
    new_name = raw_name.strip() if raw_name and raw_name.strip() else None
    remove_indices = _parse_remove_indices(ctx.param_list("songIndexToRemove"))
    song_ids_to_add = ctx.param_list("songIdToAdd")

    db_url = _require_db_url(ctx)
    conn = await asyncpg.connect(db_url)
    try:
        async with conn.transaction():
            pl_row = await conn.fetchrow(_LOCK_PLAYLIST_SQL, playlist_id, user_id)
            if pl_row is None:
                raise SubsonicError(70)
            orig_items = await conn.fetch(_PLAYLIST_ITEMS_SQL, playlist_id)
            item_count = len(orig_items)
            for idx in remove_indices:
                if idx < 0 or idx >= item_count:
                    raise SubsonicError(10)
            remove_set = set(remove_indices)
            songs_to_add = (
                await _resolve_unique_tracks(ctx, user_id, song_ids_to_add)
                if song_ids_to_add
                else []
            )

            if new_name is not None:
                await conn.execute(
                    "UPDATE playlists SET name = $1 WHERE id = $2 AND user_id = $3",
                    new_name,
                    playlist_id,
                    user_id,
                )

            if remove_set or songs_to_add:
                kept_rows = [
                    _db_row_to_tuple(row)
                    for pos, row in enumerate(orig_items)
                    if pos not in remove_set
                ]
                seen_keys = {row[0] for row in kept_rows}
                for track in songs_to_add:
                    if track.canonical_key in seen_keys:
                        continue
                    seen_keys.add(track.canonical_key)
                    kept_rows.append(_track_to_row(track))

                await conn.execute(
                    "DELETE FROM playlist_items WHERE playlist_id = $1",
                    playlist_id,
                )
                await _insert_playlist_rows(conn, playlist_id, kept_rows)
    finally:
        await conn.close()
    return {}


async def _delete_playlist(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    playlist_id = _parse_uuid(ctx.param("id"), missing_code=10)
    db_url = _require_db_url(ctx)
    conn = await asyncpg.connect(db_url)
    try:
        async with conn.transaction():
            pl_row = await conn.fetchrow(_LOCK_PLAYLIST_SQL, playlist_id, user_id)
            if pl_row is None:
                raise SubsonicError(70)
            await conn.execute(
                "DELETE FROM playlists WHERE id = $1 AND user_id = $2",
                playlist_id,
                user_id,
            )
    finally:
        await conn.close()
    return {}


def register_playlist_methods(registry: SubsonicRegistry) -> None:
    """Register the five OpenSubsonic playlist endpoints on `registry`."""
    registry.register("getPlaylists", _get_playlists)
    registry.register("getPlaylist", _get_playlist)
    registry.register("createPlaylist", _create_playlist)
    registry.register("updatePlaylist", _update_playlist)
    registry.register("deletePlaylist", _delete_playlist)
