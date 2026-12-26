"""OpenSubsonic search and sync endpoints (`search3`, `search2`)."""

from __future__ import annotations

import sys
from typing import Any

from app.subsonic import (
    SubsonicContext,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
)
from app.subsonic_models import (
    format_subsonic_album,
    format_subsonic_artist,
    format_subsonic_song,
)
from app.subsonic_tracks import search_visible

__all__ = ["register_search_methods"]

_DEFAULT_COUNT = 20
_MAX_COUNT = 100
_MAX_OFFSET = sys.maxsize - _MAX_COUNT


def _parse_nonneg_int(
    params: dict[str, str],
    key: str,
    default: int,
    *,
    max_value: int | None = None,
) -> int:
    if key not in params:
        return default
    raw = params[key]
    if not raw or not raw.isascii() or not raw.isdigit():
        raise SubsonicError(10)
    normalized = raw.lstrip("0") or "0"
    cap = _MAX_OFFSET if max_value is None else max_value
    if len(normalized) > len(str(cap)):
        return cap
    value = int(normalized)
    return value if value <= cap else cap


def _normalize_query(params: dict[str, str]) -> str:
    if "query" not in params:
        raise SubsonicError(10)
    raw = params["query"]
    if raw.strip() == '""':
        return ""
    return raw


async def _handle_search(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
    *,
    result_key: str,
    id3: bool,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    query = _normalize_query(params)

    artist_count = _parse_nonneg_int(params, "artistCount", _DEFAULT_COUNT, max_value=_MAX_COUNT)
    artist_offset = _parse_nonneg_int(params, "artistOffset", 0)
    album_count = _parse_nonneg_int(params, "albumCount", _DEFAULT_COUNT, max_value=_MAX_COUNT)
    album_offset = _parse_nonneg_int(params, "albumOffset", 0)
    song_count = _parse_nonneg_int(params, "songCount", _DEFAULT_COUNT, max_value=_MAX_COUNT)
    song_offset = _parse_nonneg_int(params, "songOffset", 0)

    artists, albums, songs = await search_visible(
        ctx,
        user_id,
        query=query,
        artist_count=artist_count,
        artist_offset=artist_offset,
        album_count=album_count,
        album_offset=album_offset,
        song_count=song_count,
        song_offset=song_offset,
    )
    return {
        result_key: {
            "artist": [format_subsonic_artist(a, id3=id3) for a in artists],
            "album": [format_subsonic_album(a, id3=id3) for a in albums],
            "song": [format_subsonic_song(s) for s in songs],
        }
    }


async def _search3(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _handle_search(user, params, ctx, result_key="searchResult3", id3=True)


async def _search2(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _handle_search(user, params, ctx, result_key="searchResult2", id3=False)


def register_search_methods(registry: SubsonicRegistry) -> None:
    """Register OpenSubsonic `search3` and `search2` endpoints on `registry`."""
    registry.register("search3", _search3)
    registry.register("search2", _search2)
