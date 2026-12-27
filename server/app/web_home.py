"""GET /v1/web/home — compact authenticated summary for the Web / Desktop Home screen.

Strictly adheres to R-A118 (personal library + catalog genres only, no external calls,
no recommendation mixes). Requires a real Bearer user session (rejects legacy API keys
without user context) and returns `Cache-Control: private, no-store`.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from app.catalog_browse import get_genres
from app.library import UNAVAILABLE, Library, Unavailable

router = APIRouter()

HOME_CACHE_HEADERS = {"Cache-Control": "private, no-store"}
RECENT_TRACKS_LIMIT = 8
RECENT_ARTISTS_LIMIT = 8
PLAYLISTS_PREVIEW_LIMIT = 6


def _session_user_id(request: Request) -> UUID | None:
    """Return authenticated Bearer user UUID or None for legacy API-key / anonymous requests."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    user = getattr(request.state, "user", None)
    if not isinstance(user, dict) or not user.get("id"):
        return None
    try:
        return UUID(str(user["id"]))
    except (ValueError, TypeError):
        return None


async def _safe_count(conn: asyncpg.Connection, sql: str, owner: UUID) -> int:
    try:
        val = await conn.fetchval(sql, owner)
        return int(val or 0)
    except asyncpg.UndefinedTableError:
        return 0


@router.get("/v1/web/home")
async def web_home(request: Request) -> Any:
    owner = _session_user_id(request)
    if owner is None:
        return JSONResponse(
            {"error": {"code": "unauthorized", "message": "User session required."}},
            status_code=401,
            headers=HOME_CACHE_HEADERS,
        )

    library: Library | None = getattr(request.app.state, "library", None)
    if library is None:
        return JSONResponse(UNAVAILABLE, status_code=503, headers=HOME_CACHE_HEADERS)

    try:
        conn = await library.connect()
    except Unavailable:
        return JSONResponse(UNAVAILABLE, status_code=503, headers=HOME_CACHE_HEADERS)

    try:
        fav_count = await _safe_count(
            conn,
            "SELECT count(*) FROM favorites WHERE user_id = $1",
            owner,
        )
        fav_cover_urls: list[str] = []
        try:
            fav_cover_rows = await conn.fetch(
                """
                SELECT DISTINCT artwork_url
                FROM (
                    SELECT artwork_url, added_at
                    FROM favorites
                    WHERE user_id = $1 AND artwork_url IS NOT NULL AND artwork_url <> ''
                    ORDER BY added_at DESC
                    LIMIT 16
                ) sub
                LIMIT 4
                """,
                owner,
            )
            fav_cover_urls = [
                str(r["artwork_url"]) for r in fav_cover_rows if r and r.get("artwork_url")
            ][:4]
        except asyncpg.UndefinedTableError:
            fav_cover_urls = []

        pl_rows = await conn.fetch(
            """
            SELECT p.id, p.name, count(i.canonical_key) AS tracks
            FROM playlists p
            LEFT JOIN playlist_items i ON i.playlist_id = p.id
            WHERE p.user_id = $1
            GROUP BY p.id
            ORDER BY p.created_at DESC, p.id
            LIMIT $2
            """,
            owner,
            PLAYLISTS_PREVIEW_LIMIT,
        )
        pl_covers_by_id: dict[str, list[str]] = {}
        pl_ids = [row["id"] for row in pl_rows]
        if pl_ids:
            try:
                pl_cover_rows = await conn.fetch(
                    """
                    SELECT playlist_id, artwork_url
                    FROM playlist_items
                    WHERE playlist_id = ANY($1::uuid[])
                      AND NOT missing
                      AND artwork_url IS NOT NULL
                      AND artwork_url <> ''
                    ORDER BY playlist_id, position ASC
                    """,
                    pl_ids,
                )
                for crow in pl_cover_rows:
                    pid = str(crow["playlist_id"])
                    url = str(crow["artwork_url"])
                    bucket = pl_covers_by_id.setdefault(pid, [])
                    if url not in bucket and len(bucket) < 4:
                        bucket.append(url)
            except asyncpg.UndefinedTableError:
                pl_covers_by_id = {}

        playlists_out = [
            {
                "id": str(row["id"]),
                "name": row["name"],
                "track_count": int(row["tracks"]),
                "cover_urls": pl_covers_by_id.get(str(row["id"]), []),
            }
            for row in pl_rows
        ]

        listen_rows = await conn.fetch(
            """
            SELECT * FROM listens
            WHERE user_id = $1
            ORDER BY played_at DESC, id DESC
            LIMIT $2
            """,
            owner,
            RECENT_TRACKS_LIMIT * 2,
        )
        public_tracks = await library.public(conn, listen_rows) if listen_rows else []

        recent_tracks: list[dict[str, Any]] = []
        seen_track_ids: set[str] = set()
        recent_artist_names: list[str] = []
        seen_artists: set[str] = set()
        for track in public_tracks:
            tid = str(track.get("id") or "")
            if tid and tid not in seen_track_ids and len(recent_tracks) < RECENT_TRACKS_LIMIT:
                seen_track_ids.add(tid)
                recent_tracks.append(
                    {
                        "id": tid,
                        "title": track.get("title") or "",
                        "artist": track.get("artist") or "",
                        "duration_ms": int(track.get("duration_ms") or 0),
                        "playable": bool(track.get("playable", False)),
                        "artwork_url": track.get("artwork_url") or track.get("cover"),
                        "album_id": track.get("album_id"),
                    }
                )
            aname = str(track.get("artist") or "").strip()
            anorm = aname.lower()
            if aname and anorm not in seen_artists and len(recent_artist_names) < RECENT_ARTISTS_LIMIT:
                seen_artists.add(anorm)
                recent_artist_names.append(aname)

        pages = getattr(request.app.state, "catalog_pages", None)
        artist_photos = await pages.listed(conn, recent_artist_names) if (pages is not None and recent_artist_names) else []
        recent_artists = [
            {
                "id": None,
                "name": name,
                "photo_url": artist_photos[i]["photo"] if i < len(artist_photos) else None,
            }
            for i, name in enumerate(recent_artist_names)
        ]

        podcast_count = await _safe_count(
            conn,
            "SELECT count(*) FROM podcast_subscriptions WHERE user_id = $1",
            owner,
        )
        continue_episodes: list[dict[str, Any]] = []
        try:
            ep_rows = await conn.fetch(
                """
                SELECT p.feed_url, p.guid, p.position_ms,
                       e.title, e.audio_url, e.duration_ms,
                       coalesce(e.image, f.image) AS image,
                       coalesce(f.title, '') AS feed_title
                FROM podcast_progress p
                JOIN podcast_episodes e
                  ON e.feed_url = p.feed_url AND e.guid = p.guid
                LEFT JOIN podcast_feeds f
                  ON f.feed_url = p.feed_url
                WHERE p.user_id = $1 AND NOT p.done AND p.position_ms > 0
                ORDER BY p.updated_at DESC
                LIMIT 6
                """,
                owner,
            )
            continue_episodes = [
                {
                    "feed_url": str(r["feed_url"]),
                    "feed_title": str(r["feed_title"] or ""),
                    "guid": str(r["guid"]),
                    "title": str(r["title"] or ""),
                    "audio_url": str(r["audio_url"] or ""),
                    "duration_ms": int(r["duration_ms"] or 0),
                    "position_ms": int(r["position_ms"] or 0),
                    "image": r["image"],
                }
                for r in ep_rows
            ]
        except asyncpg.UndefinedTableError:
            continue_episodes = []

        book_count = await _safe_count(
            conn,
            "SELECT count(*) FROM book_shelf WHERE user_id = $1",
            owner,
        )
        recent_books: list[dict[str, Any]] = []
        try:
            book_rows = await conn.fetch(
                """
                SELECT b.id, b.title, b.author, b.narrator, b.part_count
                FROM book_shelf s
                JOIN books b ON b.id = s.book_id
                WHERE s.user_id = $1
                ORDER BY s.added_at DESC, b.id
                LIMIT 6
                """,
                owner,
            )
            recent_books = [
                {
                    "id": str(r["id"]),
                    "title": str(r["title"] or ""),
                    "author": str(r["author"] or ""),
                    "narrator": str(r["narrator"] or ""),
                    "parts": int(r["part_count"] or 0),
                }
                for r in book_rows
            ]
        except asyncpg.UndefinedTableError:
            recent_books = []

        try:
            genres = await get_genres(conn)
        except asyncpg.UndefinedTableError:
            genres = []

        return JSONResponse(
            {
                "favorites": {"count": fav_count, "cover_urls": fav_cover_urls},
                "playlists": playlists_out,
                "recent_tracks": recent_tracks,
                "recent_artists": recent_artists,
                "podcasts": {
                    "subscription_count": podcast_count,
                    "continue_episodes": continue_episodes,
                },
                "books": {"shelf_count": book_count, "recent_books": recent_books},
                "genres": genres,
            },
            status_code=200,
            headers=HOME_CACHE_HEADERS,
        )
    finally:
        await conn.close()


def install_web_home(app: FastAPI) -> None:
    """Attach the Web/Desktop Home summary router to the FastAPI application."""
    app.include_router(router)
