"""OpenSubsonic catalog lists, indexes, and genres endpoints."""

from __future__ import annotations

import unicodedata
from typing import Any

from app.subsonic import (
    SubsonicContext,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
)
from app.subsonic_models import (
    ArtistRecord,
    format_subsonic_album,
    format_subsonic_artist,
    format_subsonic_genre,
    format_subsonic_song,
)
from app.subsonic_tracks import (
    list_random_visible_tracks,
    list_visible_albums,
    list_visible_artists,
    list_visible_genres,
)

__all__ = ["register_catalog_list_methods"]

_DEFAULT_SIZE = 10
_MAX_SIZE = 500
_ALBUM_LIST_TYPES = frozenset(
    {
        "alphabeticalByName",
        "alphabeticalByArtist",
        "newest",
        "recent",
        "frequent",
        "highest",
        "random",
        "starred",
        "byGenre",
        "byYear",
    }
)
_CYRILLIC_ALPHABET = "АБВГҐДЂЕЁЄЖЗЅИІЇЙЈКЛЉМНЊОПРСТЋУЎФХЦЧЏШЩЪЫЬЭЮЯ"
_CYRILLIC_RANK = {ch: idx for idx, ch in enumerate(_CYRILLIC_ALPHABET)}


def _is_cyrillic_letter(ch: str) -> bool:
    return ch.isalpha() and unicodedata.name(ch, "").startswith("CYRILLIC ")


def _index_letter(name: str) -> str:
    stripped = name.lstrip()
    if not stripped:
        return "#"
    ch = stripped[0].upper()[:1]
    if ch.isascii() and "A" <= ch <= "Z":
        return ch
    if _is_cyrillic_letter(ch):
        return ch
    return "#"


def _index_sort_key(letter: str) -> tuple[int, int, int, str]:
    if letter.isascii() and "A" <= letter <= "Z":
        return (0, ord(letter), 0, letter)
    if _is_cyrillic_letter(letter):
        if letter in _CYRILLIC_RANK:
            return (1, _CYRILLIC_RANK[letter], 0, letter)
        base = unicodedata.normalize("NFD", letter)[:1]
        if base in _CYRILLIC_RANK:
            return (1, _CYRILLIC_RANK[base], 1, letter)
        return (1, len(_CYRILLIC_ALPHABET), ord(letter), letter)
    return (2, 0, 0, letter)


def _group_artists_for_indexes(artists: list[ArtistRecord]) -> list[dict[str, Any]]:
    buckets: dict[str, list[ArtistRecord]] = {}
    for artist in artists:
        buckets.setdefault(_index_letter(artist.name), []).append(artist)

    indexes: list[dict[str, Any]] = []
    for letter in sorted(buckets, key=_index_sort_key):
        items = sorted(buckets[letter], key=lambda a: (a.name.casefold(), str(a.id)))
        indexes.append(
            {
                "name": letter,
                "artist": [format_subsonic_artist(a, id3=False) for a in items],
            }
        )
    return indexes


def _parse_int_param(
    params: dict[str, str],
    key: str,
    *,
    default: int | None = None,
    required: bool = False,
    min_value: int | None = None,
) -> int | None:
    raw = params.get(key)
    if raw is None:
        if required:
            raise SubsonicError(10)
        return default
    stripped = raw.strip()
    if not stripped:
        raise SubsonicError(10)
    try:
        value = int(stripped)
    except ValueError:
        raise SubsonicError(10) from None
    if min_value is not None and value < min_value:
        raise SubsonicError(10)
    return value


def _parse_size(params: dict[str, str]) -> int:
    value = _parse_int_param(params, "size", default=_DEFAULT_SIZE, min_value=0)
    assert value is not None
    return min(value, _MAX_SIZE)


def _parse_offset(params: dict[str, str]) -> int:
    value = _parse_int_param(params, "offset", default=0, min_value=0)
    assert value is not None
    return value


def _parse_album_list_args(
    params: dict[str, str],
) -> tuple[str, int, int, str | None, int | None, int | None]:
    list_type = params.get("type", "").strip()
    if list_type not in _ALBUM_LIST_TYPES:
        raise SubsonicError(10)
    size = _parse_size(params)
    offset = _parse_offset(params)
    genre: str | None = None
    from_year: int | None = None
    to_year: int | None = None
    if list_type == "byGenre":
        genre = (params.get("genre") or "").strip()
        if not genre:
            raise SubsonicError(10)
    elif list_type == "byYear":
        from_year = _parse_int_param(params, "fromYear", required=True)
        to_year = _parse_int_param(params, "toYear", required=True)
    return list_type, size, offset, genre, from_year, to_year


async def _get_indexes(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    artists = await list_visible_artists(ctx, user_id)
    return {
        "indexes": {
            "lastModified": 0,
            "index": _group_artists_for_indexes(artists),
        }
    }


async def _get_genres(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    genres = await list_visible_genres(ctx, user_id)
    return {
        "genres": {
            "genre": [
                format_subsonic_genre(name, song_count, album_count)
                for name, song_count, album_count in genres
            ]
        }
    }


async def _album_list_response(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
    *,
    root_key: str,
    id3: bool,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    list_type, size, offset, genre, from_year, to_year = _parse_album_list_args(params)
    albums = await list_visible_albums(
        ctx,
        user_id,
        list_type=list_type,
        size=size,
        offset=offset,
        genre=genre,
        from_year=from_year,
        to_year=to_year,
    )
    return {
        root_key: {
            "album": [format_subsonic_album(album, id3=id3) for album in albums]
        }
    }


async def _get_album_list(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _album_list_response(
        user, params, ctx, root_key="albumList", id3=False
    )


async def _get_album_list2(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    return await _album_list_response(
        user, params, ctx, root_key="albumList2", id3=True
    )


async def _get_random_songs(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    size = _parse_size(params)
    raw_genre = params.get("genre")
    genre = raw_genre.strip() if raw_genre and raw_genre.strip() else None
    from_year = _parse_int_param(params, "fromYear")
    to_year = _parse_int_param(params, "toYear")
    songs = await list_random_visible_tracks(
        ctx,
        user_id,
        size=size,
        genre=genre,
        from_year=from_year,
        to_year=to_year,
    )
    return {
        "randomSongs": {
            "song": [format_subsonic_song(song) for song in songs]
        }
    }


def register_catalog_list_methods(registry: SubsonicRegistry) -> None:
    """Register OpenSubsonic list, index, and genre endpoints on `registry`."""
    registry.register("getIndexes", _get_indexes)
    registry.register("getGenres", _get_genres)
    registry.register("getAlbumList", _get_album_list)
    registry.register("getAlbumList2", _get_album_list2)
    registry.register("getRandomSongs", _get_random_songs)
