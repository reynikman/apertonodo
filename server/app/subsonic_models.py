"""Shared OpenSubsonic identifiers, typed records, and XML/JSON formatters."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid5

from app.subsonic import ResolvedAudio, SubsonicPlayback

__all__ = [
    "SUBSONIC_ID_NAMESPACE",
    "ResolvedAudio",
    "SubsonicPlayback",
    "ArtistRecord",
    "AlbumRecord",
    "TrackRecord",
    "PlaylistRecord",
    "deterministic_artist_uuid",
    "deterministic_album_uuid",
    "deterministic_track_uuid",
    "artist_id",
    "parse_artist_id",
    "album_id",
    "parse_album_id",
    "track_id",
    "parse_track_id",
    "parse_cover_id",
    "format_subsonic_artist",
    "format_subsonic_album",
    "format_subsonic_song",
    "format_subsonic_genre",
    "format_subsonic_playlist",
]

SUBSONIC_ID_NAMESPACE = UUID("6e8b9c3d-4a5f-4c2e-9b7a-1d3e5f7a9b0c")

_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def deterministic_artist_uuid(artist_key: str) -> UUID:
    return uuid5(SUBSONIC_ID_NAMESPACE, f"artist:{artist_key}")


def deterministic_album_uuid(artist_key: str, album_key: str) -> UUID:
    return uuid5(SUBSONIC_ID_NAMESPACE, f"album:{artist_key}|{album_key}")


def deterministic_track_uuid(canonical_key: str) -> UUID:
    return uuid5(SUBSONIC_ID_NAMESPACE, f"track:{canonical_key}")


def _coerce_uuid(uid: UUID | str) -> UUID:
    if isinstance(uid, UUID):
        return uid
    parsed = _parse_uuid_strict(uid)
    if parsed is None:
        raise ValueError(f"invalid UUID: {uid!r}")
    return parsed


def _parse_uuid_strict(raw: str) -> UUID | None:
    if not isinstance(raw, str) or not _CANONICAL_UUID_RE.fullmatch(raw):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _parse_prefixed(raw: str, prefix: str, *, allow_bare: bool = False) -> UUID | None:
    if not isinstance(raw, str) or not raw:
        return None
    if raw.startswith(prefix):
        return _parse_uuid_strict(raw[len(prefix) :])
    if allow_bare:
        return _parse_uuid_strict(raw)
    return None


def artist_id(uid: UUID | str) -> str:
    return f"ar-{_coerce_uuid(uid)}"


def parse_artist_id(raw: str) -> UUID | None:
    return _parse_prefixed(raw, "ar-")


def album_id(uid: UUID | str) -> str:
    return f"al-{_coerce_uuid(uid)}"


def parse_album_id(raw: str) -> UUID | None:
    return _parse_prefixed(raw, "al-")


def track_id(uid: UUID | str) -> str:
    return f"tr-{_coerce_uuid(uid)}"


def parse_track_id(raw: str) -> UUID | None:
    return _parse_prefixed(raw, "tr-", allow_bare=True)


def parse_cover_id(raw: str) -> tuple[str, UUID] | None:
    if not isinstance(raw, str) or not raw:
        return None
    if raw.startswith("al-"):
        parsed = _parse_uuid_strict(raw[3:])
        return ("album", parsed) if parsed is not None else None
    if raw.startswith("ar-"):
        parsed = _parse_uuid_strict(raw[3:])
        return ("artist", parsed) if parsed is not None else None
    parsed = _parse_uuid_strict(raw)
    return ("album", parsed) if parsed is not None else None


@dataclass(frozen=True)
class ArtistRecord:
    id: UUID
    name: str
    album_count: int
    cover_art: str | None = None
    starred: str | None = None


@dataclass(frozen=True)
class AlbumRecord:
    id: UUID
    name: str
    artist: str
    artist_id: UUID
    song_count: int
    duration_s: int
    year: int | None = None
    genre: str | None = None
    cover_art: str | None = None
    created: str | None = None
    starred: str | None = None
    user_rating: int | None = None
    play_count: int = 0


@dataclass(frozen=True)
class TrackRecord:
    id: UUID
    canonical_key: str
    title: str
    artist: str
    artist_id: UUID
    album: str
    album_id: UUID
    duration_ms: int
    track: int | None = None
    disc_number: int | None = None
    year: int | None = None
    genre: str | None = None
    cover_art: str | None = None
    content_type: str = "audio/mpeg"
    suffix: str = "mp3"
    bit_rate: int | None = None
    size: int | None = None
    play_count: int = 0
    user_rating: int | None = None
    starred: str | None = None
    created: str | None = None


@dataclass(frozen=True)
class PlaylistRecord:
    id: str
    name: str
    owner: str
    song_count: int
    duration_s: int
    created: str
    changed: str
    public: bool = False
    comment: str | None = None
    cover_art: str | None = None


def _drop_none(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None}


def format_subsonic_artist(
    artist: ArtistRecord,
    *,
    id3: bool,
    albums: list[AlbumRecord] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": artist_id(artist.id),
        "name": artist.name,
        "coverArt": artist.cover_art,
        "starred": artist.starred,
    }
    if id3:
        data["albumCount"] = artist.album_count
        if albums is not None:
            data["album"] = [format_subsonic_album(a, id3=True) for a in albums]
    return _drop_none(data)


def format_subsonic_album(
    album: AlbumRecord,
    *,
    id3: bool,
    songs: list[TrackRecord] | None = None,
) -> dict[str, Any]:
    aid = album_id(album.id)
    arid = artist_id(album.artist_id)
    if id3:
        data: dict[str, Any] = {
            "id": aid,
            "name": album.name,
            "artist": album.artist,
            "artistId": arid,
            "songCount": album.song_count,
            "duration": album.duration_s,
            "year": album.year,
            "genre": album.genre,
            "coverArt": album.cover_art,
            "created": album.created,
            "starred": album.starred,
            "userRating": album.user_rating,
            "playCount": album.play_count if album.play_count > 0 else None,
        }
        if songs is not None:
            data["song"] = [format_subsonic_song(s) for s in songs]
        return _drop_none(data)
    return _drop_none(
        {
            "id": aid,
            "parent": arid,
            "isDir": True,
            "title": album.name,
            "album": album.name,
            "artist": album.artist,
            "year": album.year,
            "genre": album.genre,
            "coverArt": album.cover_art,
            "created": album.created,
        }
    )


def format_subsonic_song(track: TrackRecord) -> dict[str, Any]:
    arid = artist_id(track.artist_id)
    alid = album_id(track.album_id)
    return _drop_none(
        {
            "id": track_id(track.id),
            "parent": alid,
            "isDir": False,
            "isVideo": False,
            "type": "music",
            "title": track.title,
            "album": track.album,
            "artist": track.artist,
            "artistId": arid,
            "albumId": alid,
            "duration": max(0, track.duration_ms // 1000),
            "track": track.track,
            "discNumber": track.disc_number,
            "year": track.year,
            "genre": track.genre,
            "coverArt": track.cover_art,
            "contentType": track.content_type,
            "suffix": track.suffix,
            "bitRate": track.bit_rate,
            "size": track.size,
            "playCount": track.play_count if track.play_count > 0 else None,
            "userRating": track.user_rating,
            "starred": track.starred,
            "created": track.created,
        }
    )


def format_subsonic_genre(name: str, song_count: int, album_count: int) -> dict[str, Any]:
    return {
        "_text": name,
        "songCount": song_count,
        "albumCount": album_count,
    }


def format_subsonic_playlist(
    pl: PlaylistRecord,
    *,
    entries: list[TrackRecord] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": pl.id,
        "name": pl.name,
        "owner": pl.owner,
        "songCount": pl.song_count,
        "duration": pl.duration_s,
        "created": pl.created,
        "changed": pl.changed,
        "public": pl.public,
        "comment": pl.comment,
        "coverArt": pl.cover_art,
    }
    if entries is not None:
        data["entry"] = [format_subsonic_song(e) for e in entries]
    return _drop_none(data)
