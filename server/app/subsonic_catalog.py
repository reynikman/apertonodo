"""OpenSubsonic core catalog methods (`getMusicFolders`, `getArtists`, `getArtist`, `getAlbum`, `getSong`)."""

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
    format_subsonic_song,
    parse_album_id,
    parse_artist_id,
)
from app.subsonic_tracks import (
    get_visible_album,
    get_visible_artist,
    list_visible_artists,
    resolve_visible_track,
)

__all__ = ["register_catalog_core_methods"]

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


def _require_id(params: dict[str, str]) -> str:
    raw = params.get("id")
    if not raw:
        raise SubsonicError(10)
    return raw


def _group_artists_by_index(artists: list[ArtistRecord]) -> list[dict[str, Any]]:
    buckets: dict[str, list[ArtistRecord]] = {}
    for artist in artists:
        letter = _index_letter(artist.name)
        buckets.setdefault(letter, []).append(artist)

    indexes: list[dict[str, Any]] = []
    for letter in sorted(buckets, key=_index_sort_key):
        items = sorted(buckets[letter], key=lambda a: (a.name.casefold(), str(a.id)))
        indexes.append(
            {
                "name": letter,
                "artist": [format_subsonic_artist(a, id3=True) for a in items],
            }
        )
    return indexes


async def _get_music_folders(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    ctx.user_uuid(user)
    return {"musicFolders": {"musicFolder": [{"id": 1, "name": "Music"}]}}


async def _get_artists(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    artists = await list_visible_artists(ctx, user_id)
    return {
        "artists": {
            "ignoredArticles": "",
            "index": _group_artists_by_index(artists),
        }
    }


async def _get_artist(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    artist_uuid = parse_artist_id(_require_id(params))
    if artist_uuid is None:
        raise SubsonicError(70)
    result = await get_visible_artist(ctx, user_id, artist_uuid)
    if result is None:
        raise SubsonicError(70)
    artist, albums = result
    return {"artist": format_subsonic_artist(artist, id3=True, albums=albums)}


async def _get_album(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    album_uuid = parse_album_id(_require_id(params))
    if album_uuid is None:
        raise SubsonicError(70)
    result = await get_visible_album(ctx, user_id, album_uuid)
    if result is None:
        raise SubsonicError(70)
    album, songs = result
    return {"album": format_subsonic_album(album, id3=True, songs=songs)}


async def _get_song(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext,
) -> dict[str, Any]:
    user_id = ctx.user_uuid(user)
    track = await resolve_visible_track(ctx, user_id, _require_id(params))
    if track is None:
        raise SubsonicError(70)
    return {"song": format_subsonic_song(track)}


def register_catalog_core_methods(registry: SubsonicRegistry) -> None:
    """Register the five core OpenSubsonic catalog endpoints on `registry`."""
    registry.register("getMusicFolders", _get_music_folders)
    registry.register("getArtists", _get_artists)
    registry.register("getArtist", _get_artist)
    registry.register("getAlbum", _get_album)
    registry.register("getSong", _get_song)
