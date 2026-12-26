"""Tests for W3A-03C1: OpenSubsonic IDs, XML/JSON formatters, and library scope."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4
from xml.etree import ElementTree

import asyncpg
import pytest

from app.migrate import apply
from app.subsonic import SubsonicContext, _envelope, _fill, _json_normalize
from app.subsonic_models import (
    SUBSONIC_ID_NAMESPACE,
    AlbumRecord,
    ArtistRecord,
    PlaylistRecord,
    ResolvedAudio,
    SubsonicPlayback,
    TrackRecord,
    album_id,
    artist_id,
    deterministic_album_uuid,
    deterministic_artist_uuid,
    deterministic_track_uuid,
    format_subsonic_album,
    format_subsonic_artist,
    format_subsonic_genre,
    format_subsonic_playlist,
    format_subsonic_song,
    parse_album_id,
    parse_artist_id,
    parse_cover_id,
    parse_track_id,
    track_id,
)
from app.subsonic_tracks import (
    get_visible_album,
    get_visible_artist,
    list_random_visible_tracks,
    list_visible_albums,
    list_visible_artists,
    list_visible_genres,
    resolve_visible_track,
    resolve_visible_tracks_batch,
    search_visible,
)

SAMPLE_UID = UUID("11111111-2222-3333-4444-555555555555")
ALBUM_UID = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
ARTIST_UID = UUID("99999999-8888-7777-6666-555555555555")
NS = "{http://subsonic.org/restapi}"


def _ctx(
    *,
    database_url: str | None = None,
    catalog: list[dict] | None = None,
    fixture_tracks: dict[str, dict] | None = None,
) -> SubsonicContext:
    state = SimpleNamespace(catalog=catalog or [], fixture_tracks=fixture_tracks or {})
    app = SimpleNamespace(state=state)
    return SubsonicContext(
        app=app,  # type: ignore[arg-type]
        request=SimpleNamespace(),  # type: ignore[arg-type]
        database_url=database_url,
        multi_params={},
        playback=None,
    )


def _sample_records() -> tuple[ArtistRecord, AlbumRecord, TrackRecord, PlaylistRecord]:
    track = TrackRecord(
        id=SAMPLE_UID,
        canonical_key="radiohead|creep",
        title="Creep",
        artist="Radiohead",
        artist_id=ARTIST_UID,
        album="Pablo Honey",
        album_id=ALBUM_UID,
        duration_ms=238900,
        track=2,
        disc_number=1,
        year=1993,
        genre="Alternative",
        cover_art=album_id(ALBUM_UID),
        bit_rate=320,
        size=9_500_000,
        play_count=4,
        user_rating=5,
        starred="2025-01-01T00:00:00Z",
        created="2025-01-02T00:00:00Z",
    )
    album = AlbumRecord(
        id=ALBUM_UID,
        name="Pablo Honey",
        artist="Radiohead",
        artist_id=ARTIST_UID,
        song_count=1,
        duration_s=238,
        year=1993,
        genre="Alternative",
        cover_art=album_id(ALBUM_UID),
        created="2025-01-02T00:00:00Z",
        starred="2025-01-01T00:00:00Z",
        user_rating=5,
        play_count=4,
    )
    artist = ArtistRecord(
        id=ARTIST_UID,
        name="Radiohead",
        album_count=1,
        cover_art=album_id(ALBUM_UID),
        starred="2025-01-01T00:00:00Z",
    )
    playlist = PlaylistRecord(
        id=str(uuid4()),
        name="Favorites",
        owner="alice",
        song_count=1,
        duration_s=238,
        created="2025-01-01T00:00:00Z",
        changed="2025-01-02T00:00:00Z",
        public=False,
        comment="Late night",
        cover_art=album_id(ALBUM_UID),
    )
    return artist, album, track, playlist


def test_id_roundtrip_determinism_and_traversal_rejected() -> None:
    assert SUBSONIC_ID_NAMESPACE == UUID("6e8b9c3d-4a5f-4c2e-9b7a-1d3e5f7a9b0c")
    assert deterministic_artist_uuid("radiohead") == deterministic_artist_uuid("radiohead")
    assert deterministic_album_uuid("radiohead", "ok computer") == deterministic_album_uuid(
        "radiohead", "ok computer"
    )
    assert deterministic_track_uuid("radiohead|creep") == deterministic_track_uuid(
        "radiohead|creep"
    )
    assert deterministic_artist_uuid("a") != deterministic_artist_uuid("b")

    assert parse_artist_id(artist_id(ARTIST_UID)) == ARTIST_UID
    assert parse_album_id(album_id(ALBUM_UID)) == ALBUM_UID
    assert parse_track_id(track_id(SAMPLE_UID)) == SAMPLE_UID
    assert parse_track_id(str(SAMPLE_UID)) == SAMPLE_UID

    assert parse_cover_id(album_id(ALBUM_UID)) == ("album", ALBUM_UID)
    assert parse_cover_id(artist_id(ARTIST_UID)) == ("artist", ARTIST_UID)
    assert parse_cover_id(str(ALBUM_UID)) == ("album", ALBUM_UID)

    bad_values = [
        "",
        "../../etc/passwd",
        f"ar-{ARTIST_UID}/../x",
        f"al-{ALBUM_UID}\\x",
        f"tr-{SAMPLE_UID} ",
        f"ar-{ALBUM_UID}",  # wrong prefix check below for album/track
        "al-not-a-uuid",
        f"{{{SAMPLE_UID}}}",
        f"urn:uuid:{SAMPLE_UID}",
        SAMPLE_UID.hex,
    ]
    for bad in bad_values:
        if bad == f"ar-{ALBUM_UID}":
            assert parse_album_id(bad) is None
            assert parse_track_id(bad) is None
            continue
        assert parse_artist_id(bad) is None
        assert parse_album_id(bad) is None
        assert parse_track_id(bad) is None
        assert parse_cover_id(bad) is None


def test_reexports_from_subsonic_protocol() -> None:
    assert ResolvedAudio is not None
    assert SubsonicPlayback is not None


def test_formatters_json_and_xml() -> None:
    artist, album, track, playlist = _sample_records()
    aid = artist_id(ARTIST_UID)
    alid = album_id(ALBUM_UID)
    tid = track_id(SAMPLE_UID)

    plain_artist = format_subsonic_artist(artist, id3=False)
    id3_artist = format_subsonic_artist(artist, id3=True, albums=[album])
    plain_album = format_subsonic_album(album, id3=False)
    id3_album = format_subsonic_album(album, id3=True, songs=[track])
    song = format_subsonic_song(track)
    genre = format_subsonic_genre("Alternative", 12, 3)
    pl_data = format_subsonic_playlist(playlist, entries=[track])

    expected_song_json = {
        "id": tid,
        "parent": alid,
        "isDir": False,
        "isVideo": False,
        "type": "music",
        "title": "Creep",
        "album": "Pablo Honey",
        "artist": "Radiohead",
        "artistId": aid,
        "albumId": alid,
        "duration": 238,
        "track": 2,
        "discNumber": 1,
        "year": 1993,
        "genre": "Alternative",
        "coverArt": alid,
        "contentType": "audio/mpeg",
        "suffix": "mp3",
        "bitRate": 320,
        "size": 9_500_000,
        "playCount": 4,
        "userRating": 5,
        "starred": "2025-01-01T00:00:00Z",
        "created": "2025-01-02T00:00:00Z",
    }
    expected_id3_album_json = {
        "id": alid,
        "name": "Pablo Honey",
        "artist": "Radiohead",
        "artistId": aid,
        "songCount": 1,
        "duration": 238,
        "year": 1993,
        "genre": "Alternative",
        "coverArt": alid,
        "created": "2025-01-02T00:00:00Z",
        "starred": "2025-01-01T00:00:00Z",
        "userRating": 5,
        "playCount": 4,
    }

    # Normalized JSON for all 7 canonical shapes
    assert _json_normalize(plain_artist) == {
        "id": aid,
        "name": "Radiohead",
        "coverArt": alid,
        "starred": "2025-01-01T00:00:00Z",
    }
    assert _json_normalize(id3_artist) == {
        "id": aid,
        "name": "Radiohead",
        "coverArt": alid,
        "starred": "2025-01-01T00:00:00Z",
        "albumCount": 1,
        "album": [expected_id3_album_json],
    }
    assert _json_normalize(plain_album) == {
        "id": alid,
        "parent": aid,
        "isDir": True,
        "title": "Pablo Honey",
        "album": "Pablo Honey",
        "artist": "Radiohead",
        "year": 1993,
        "genre": "Alternative",
        "coverArt": alid,
        "created": "2025-01-02T00:00:00Z",
    }
    assert _json_normalize(id3_album) == {**expected_id3_album_json, "song": [expected_song_json]}
    assert _json_normalize(song) == expected_song_json
    assert genre == {"_text": "Alternative", "songCount": 12, "albumCount": 3}
    assert _json_normalize({"genre": [genre]}) == {
        "genre": [{"value": "Alternative", "songCount": 12, "albumCount": 3}]
    }
    assert _json_normalize(pl_data) == {
        "id": playlist.id,
        "name": "Favorites",
        "owner": "alice",
        "songCount": 1,
        "duration": 238,
        "created": "2025-01-01T00:00:00Z",
        "changed": "2025-01-02T00:00:00Z",
        "public": False,
        "comment": "Late night",
        "coverArt": alid,
        "entry": [expected_song_json],
    }

    # XML envelope for all 7 canonical shapes (attributes, text, booleans, nesting)
    resp = _envelope(
        {
            "plainArtist": plain_artist,
            "artist": id3_artist,
            "plainAlbum": plain_album,
            "album": id3_album,
            "song": song,
            "genres": {"genre": [genre]},
            "playlist": pl_data,
        },
        None,
        "1.0.0",
        "xml",
    )
    root = ElementTree.fromstring(resp.body)
    assert root.tag == f"{NS}subsonic-response"

    plain_artist_el = root.find(f"{NS}plainArtist")
    assert plain_artist_el is not None
    assert plain_artist_el.attrib == {
        "id": aid,
        "name": "Radiohead",
        "coverArt": alid,
        "starred": "2025-01-01T00:00:00Z",
    }

    id3_artist_el = root.find(f"{NS}artist")
    assert id3_artist_el is not None
    assert id3_artist_el.attrib == {
        "id": aid,
        "name": "Radiohead",
        "coverArt": alid,
        "starred": "2025-01-01T00:00:00Z",
        "albumCount": "1",
    }
    nested_alb_el = id3_artist_el.find(f"{NS}album")
    assert nested_alb_el is not None
    assert nested_alb_el.attrib == {
        "id": alid,
        "name": "Pablo Honey",
        "artist": "Radiohead",
        "artistId": aid,
        "songCount": "1",
        "duration": "238",
        "year": "1993",
        "genre": "Alternative",
        "coverArt": alid,
        "created": "2025-01-02T00:00:00Z",
        "starred": "2025-01-01T00:00:00Z",
        "userRating": "5",
        "playCount": "4",
    }

    plain_album_el = root.find(f"{NS}plainAlbum")
    assert plain_album_el is not None
    assert plain_album_el.attrib == {
        "id": alid,
        "parent": aid,
        "isDir": "true",
        "title": "Pablo Honey",
        "album": "Pablo Honey",
        "artist": "Radiohead",
        "year": "1993",
        "genre": "Alternative",
        "coverArt": alid,
        "created": "2025-01-02T00:00:00Z",
    }

    expected_song_attrib = {
        "id": tid,
        "parent": alid,
        "isDir": "false",
        "isVideo": "false",
        "type": "music",
        "title": "Creep",
        "album": "Pablo Honey",
        "artist": "Radiohead",
        "artistId": aid,
        "albumId": alid,
        "duration": "238",
        "track": "2",
        "discNumber": "1",
        "year": "1993",
        "genre": "Alternative",
        "coverArt": alid,
        "contentType": "audio/mpeg",
        "suffix": "mp3",
        "bitRate": "320",
        "size": "9500000",
        "playCount": "4",
        "userRating": "5",
        "starred": "2025-01-01T00:00:00Z",
        "created": "2025-01-02T00:00:00Z",
    }

    id3_album_el = root.find(f"{NS}album")
    assert id3_album_el is not None
    assert id3_album_el.attrib == nested_alb_el.attrib
    nested_song_el = id3_album_el.find(f"{NS}song")
    assert nested_song_el is not None and nested_song_el.attrib == expected_song_attrib

    song_el = root.find(f"{NS}song")
    assert song_el is not None and song_el.attrib == expected_song_attrib

    genre_el = root.find(f".//{NS}genre")
    assert genre_el is not None
    assert genre_el.text == "Alternative"
    assert genre_el.attrib == {"songCount": "12", "albumCount": "3"}

    pl_el = root.find(f"{NS}playlist")
    assert pl_el is not None
    assert pl_el.attrib == {
        "id": playlist.id,
        "name": "Favorites",
        "owner": "alice",
        "songCount": "1",
        "duration": "238",
        "created": "2025-01-01T00:00:00Z",
        "changed": "2025-01-02T00:00:00Z",
        "public": "false",
        "comment": "Late night",
        "coverArt": alid,
    }
    entry_el = pl_el.find(f"{NS}entry")
    assert entry_el is not None and entry_el.attrib == expected_song_attrib

    # Direct _fill sanity check for plain Album
    album_el = ElementTree.Element("album")
    _fill(album_el, plain_album)
    assert album_el.attrib["isDir"] == "true"
    assert album_el.attrib["title"] == "Pablo Honey"


async def test_fixture_fallback_year_bounds_and_deterministic_id() -> None:
    fixtures = [
        {
            "id": str(SAMPLE_UID),
            "title": "Early",
            "artist": "Band",
            "album": "First",
            "year": 1995,
            "genre": "Rock",
            "duration_ms": 180_000,
        },
        {
            "id": str(ALBUM_UID),
            "title": "Mid",
            "artist": "Band",
            "album": "Second",
            "year": 2005,
            "genre": "Rock",
            "duration_ms": 200_000,
        },
        {
            "id": str(ARTIST_UID),
            "title": "Late",
            "artist": "Band",
            "album": "Third",
            "year": 2015,
            "genre": "Jazz",
            "duration_ms": 210_000,
        },
    ]
    ctx1 = _ctx(catalog=fixtures)
    user = uuid4()

    # Original fixture UUID preserved and deterministic alias also resolves
    resolved_orig = await resolve_visible_track(ctx1, user, track_id(SAMPLE_UID))
    assert resolved_orig is not None and resolved_orig.id == SAMPLE_UID
    alias = deterministic_track_uuid("band|early")
    resolved_alias = await resolve_visible_track(ctx1, user, track_id(alias))
    assert resolved_alias is not None and resolved_alias.id == SAMPLE_UID
    assert await resolve_visible_track(ctx1, user, "../../etc/passwd") is None

    # Single-sided year bounds + reversed range
    from_only = await list_visible_albums(
        ctx1, user, list_type="byYear", size=10, offset=0, from_year=2005
    )
    assert [a.year for a in from_only] == [2005, 2015]
    to_only = await list_visible_albums(
        ctx1, user, list_type="byYear", size=10, offset=0, to_year=2005
    )
    assert [a.year for a in to_only] == [1995, 2005]
    reversed_range = await list_visible_albums(
        ctx1, user, list_type="byYear", size=10, offset=0, from_year=2015, to_year=2000
    )
    assert [a.year for a in reversed_range] == [2015, 2005]

    random_tracks = await list_random_visible_tracks(ctx1, user, size=5, from_year=2000, to_year=2010)
    assert [t.title for t in random_tracks] == ["Mid"]

    # New app instance preserves deterministic IDs
    ctx2 = _ctx(catalog=fixtures)
    assert await resolve_visible_track(ctx2, user, track_id(alias)) == resolved_orig

    # fixture_tracks dict key preserves original UUID when item lacks "id"
    fx_uid = uuid4()
    ctx_fx = _ctx(fixture_tracks={str(fx_uid): {"artist": "Band", "title": "Keyed"}})
    fx_orig = await resolve_visible_track(ctx_fx, user, track_id(fx_uid))
    assert fx_orig is not None and fx_orig.id == fx_uid
    fx_alias = deterministic_track_uuid("band|keyed")
    assert await resolve_visible_track(ctx_fx, user, track_id(fx_alias)) == fx_orig


async def test_postgres_library_scope_isolation_and_aggregations(postgres_url: str) -> None:
    await apply(postgres_url)
    user_a = uuid4()
    user_b = uuid4()
    user_c = uuid4()
    only_in_tracks_id = uuid4()
    private_b_id = uuid4()
    open_playable_id = uuid4()
    open_only_id = uuid4()
    old_playable_id = uuid4()
    rg_early_id = uuid4()
    rg_late_id = uuid4()
    rel_early_id = uuid4()
    rel_late_id = uuid4()

    ctx = _ctx(database_url=postgres_url)

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, mb_track, mb_medium, mb_release, mb_release_group, mb_recording, "
            "favorites, ratings, playlist_items, playlists, listens, downloads CASCADE"
        )
    finally:
        await conn.close()

    # Empty catalog returns empty lists without 500
    assert await list_visible_artists(ctx, user_a) == []
    assert await list_visible_albums(ctx, user_a, list_type="newest", size=10, offset=0) == []
    assert await list_visible_genres(ctx, user_a) == []
    assert await search_visible(
        ctx,
        user_a,
        query="anything",
        artist_count=5,
        artist_offset=0,
        album_count=5,
        album_offset=0,
        song_count=5,
        song_offset=0,
    ) == ([], [], [])

    conn = await asyncpg.connect(postgres_url)
    try:
        # Open artist key matches catalog_open_names by artist_key even when display name differs.
        # Two genres must not duplicate tracks. One track exists only in tracks+mb_recording.
        await conn.execute(
            "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) VALUES "
            "('rock', 'alpha band', 'ALPHA BAND', 'A', 100), "
            "('indie', 'alpha band', 'ALPHA BAND', 'A', 40), "
            "('pop', 'unlisted band', 'Unlisted Band', 'U', 80)"
        )
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES "
            "('Alpha Band', true), ('Unlisted Band', false)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) VALUES "
            "('alpha band', 'playable', 'ALPHA BAND', 'Playable', 50), "
            "('alpha band', 'open only', 'ALPHA BAND', 'Open Only', 60), "
            "('unlisted band', 'blocked', 'Unlisted Band', 'Blocked', 50)"
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
            "($1, 'Playable', 'ALPHA BAND', 180000, 'alpha band|playable'), "
            "($2, 'Open Only', 'ALPHA BAND', 210000, 'alpha band|open only'), "
            "($3, 'Unplayable', 'ALPHA BAND', 200000, 'alpha band|unplayable')",
            open_playable_id,
            open_only_id,
            only_in_tracks_id,
        )
        await conn.execute(
            "INSERT INTO mb_recording (mbid, title, length_ms) VALUES ($1, 'Unplayable', 200000)",
            only_in_tracks_id,
        )
        # MusicBrainz album + year metadata for the two open playable tracks
        await conn.execute(
            "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) VALUES "
            "($1, 'First Album', 'Album', '1995-05-01'), "
            "($2, 'Second Album', 'Album', '2010-08-10')",
            rg_early_id,
            rg_late_id,
        )
        await conn.execute(
            "INSERT INTO mb_release (mbid, group_mbid, title, status, date) VALUES "
            "($1, $2, 'First Album', 'Official', '1995-05-01'), "
            "($3, $4, 'Second Album', 'Official', '2010-08-10')",
            rel_early_id,
            rg_early_id,
            rel_late_id,
            rg_late_id,
        )
        await conn.execute(
            "INSERT INTO mb_medium (id, release_mbid, position) VALUES (1, $1, 1), (2, $2, 1)",
            rel_early_id,
            rel_late_id,
        )
        await conn.execute(
            "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) VALUES "
            "($1, 1, $2, 1, 'Playable', 180000), "
            "($3, 2, $4, 1, 'Open Only', 210000)",
            uuid4(),
            open_playable_id,
            uuid4(),
            open_only_id,
        )
        # Private tracks belonging strictly to user_b (favorite + playlist + download)
        playlist_b_id = uuid4()
        playlist_b_track_id = uuid4()
        download_b_track_id = uuid4()
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'secret b|hidden', $2, 'Hidden', 'Secret B', 150000)",
            user_b,
            private_b_id,
        )
        await conn.execute(
            "INSERT INTO playlists (id, name, user_id) VALUES ($1, 'Private B', $2)",
            playlist_b_id,
            user_b,
        )
        await conn.execute(
            "INSERT INTO playlist_items (playlist_id, canonical_key, position, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'secret b|pl song', 0, $2, 'PL Song', 'Secret B', 120000)",
            playlist_b_id,
            playlist_b_track_id,
        )
        await conn.execute(
            "INSERT INTO downloads (user_id, track_id) VALUES ($1, $2)",
            user_b,
            download_b_track_id,
        )
        # Personal library entries for user_a ONLY on 'Playable' (including old re-import UUID)
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'alpha band|playable', $2, 'Playable', 'ALPHA BAND', 180000)",
            user_a,
            old_playable_id,
        )
        await conn.execute(
            "INSERT INTO ratings (user_id, canonical_key, track_id, title, artist, duration_ms, stars) "
            "VALUES ($1, 'alpha band|playable', $2, 'Playable', 'ALPHA BAND', 180000, 5)",
            user_a,
            open_playable_id,
        )
        await conn.execute(
            "INSERT INTO listens (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'alpha band|playable', $2, 'Playable', 'ALPHA BAND', 180000)",
            user_a,
            open_playable_id,
        )
    finally:
        await conn.close()

    # Open branch independently: 'Open Only' has NO personal rows for user_a or user_c,
    # and catalog_open_names display name differs from catalog_artists/catalog_tracks name.
    open_only = await resolve_visible_track(ctx, user_c, track_id(open_only_id))
    assert open_only is not None and open_only.title == "Open Only"
    assert open_only.album == "Second Album" and open_only.year == 2010
    det_open_only = deterministic_track_uuid("alpha band|open only")
    # Re-resolve deterministic uuid5 on a fresh app/context instance against Postgres
    ctx_fresh = _ctx(database_url=postgres_url)
    assert await resolve_visible_track(ctx_fresh, user_c, track_id(det_open_only)) == open_only

    # Re-import alias: user_a's old favorite UUID resolves; user_c (no personal row) cannot see it
    found_old = await resolve_visible_track(ctx, user_a, track_id(old_playable_id))
    assert found_old is not None and found_old.id == open_playable_id
    assert await resolve_visible_track(ctx, user_c, track_id(old_playable_id)) is None

    # Track present only in `tracks`/`mb_recording` (absent from `catalog_tracks`) is NOT visible
    assert await resolve_visible_track(ctx, user_a, track_id(only_in_tracks_id)) is None

    # Unlisted artist in catalog_open_names is NOT visible
    assert await resolve_visible_track(
        ctx, user_a, track_id(deterministic_track_uuid("unlisted band|blocked"))
    ) is None

    # user_b's private favorite/playlist/download are visible to user_b, NEVER to user_a
    assert await resolve_visible_track(ctx, user_a, track_id(private_b_id)) is None
    assert await resolve_visible_track(ctx, user_a, track_id(playlist_b_track_id)) is None
    assert await resolve_visible_track(ctx, user_a, track_id(download_b_track_id)) is None
    found_b = await resolve_visible_track(ctx, user_b, track_id(private_b_id))
    assert found_b is not None and found_b.title == "Hidden"
    assert await resolve_visible_track(ctx, user_b, track_id(playlist_b_track_id)) is not None
    assert await resolve_visible_track(ctx, user_b, track_id(download_b_track_id)) is not None

    # Artist / albums / tracks / genres / year bounds on Postgres
    artists_a = await list_visible_artists(ctx, user_a)
    assert [a.name for a in artists_a] == ["ALPHA BAND"]
    assert artists_a[0].album_count == 2
    artist_detail = await get_visible_artist(ctx, user_a, artists_a[0].id)
    assert artist_detail is not None
    assert [a.name for a in artist_detail[1]] == ["Second Album", "First Album"]
    album_detail = await get_visible_album(ctx, user_a, rg_early_id)
    assert album_detail is not None and [t.title for t in album_detail[1]] == ["Playable"]

    assert await list_visible_genres(ctx, user_a) == [("rock", 2, 2)]
    assert [
        a.name for a in await list_visible_albums(ctx, user_a, list_type="newest", size=10, offset=0)
    ] == ["Second Album", "First Album"]
    assert [
        a.name for a in await list_visible_albums(ctx, user_a, list_type="byYear", size=10, offset=0, from_year=2000)
    ] == ["Second Album"]
    assert [
        a.name for a in await list_visible_albums(ctx, user_a, list_type="byYear", size=10, offset=0, to_year=2000)
    ] == ["First Album"]
    assert [
        a.name
        for a in await list_visible_albums(
            ctx, user_a, list_type="byYear", size=10, offset=0, from_year=2015, to_year=1990
        )
    ] == ["Second Album", "First Album"]

    # Aggregations: frequent and recent keep unplayed visible albums (ordered after played ones)
    assert [
        a.name for a in await list_visible_albums(ctx, user_a, list_type="highest", size=10, offset=0)
    ] == ["First Album"]
    assert [
        a.name for a in await list_visible_albums(ctx, user_a, list_type="frequent", size=10, offset=0)
    ] == ["First Album", "Second Album"]
    assert [
        a.name for a in await list_visible_albums(ctx, user_a, list_type="recent", size=10, offset=0)
    ] == ["First Album", "Second Album"]
    assert [
        a.name for a in await list_visible_albums(ctx, user_a, list_type="starred", size=10, offset=0)
    ] == ["First Album"]
    assert len(await list_visible_albums(ctx, user_c, list_type="frequent", size=10, offset=0)) == 2
    assert len(await list_visible_albums(ctx, user_c, list_type="recent", size=10, offset=0)) == 2
    assert await list_visible_albums(ctx, user_c, list_type="starred", size=10, offset=0) == []
    assert len(await list_visible_albums(ctx, user_b, list_type="starred", size=10, offset=0)) == 1
    s_art, s_alb, s_song = await search_visible(
        ctx,
        user_a,
        query="hidden",
        artist_count=5,
        artist_offset=0,
        album_count=5,
        album_offset=0,
        song_count=5,
        song_offset=0,
    )
    assert (s_art, s_alb, s_song) == ([], [], [])


async def test_resolve_visible_tracks_batch_o1_and_personal_alias(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await apply(postgres_url)
    user_a = uuid4()
    user_b = uuid4()
    t_cat_id = uuid4()
    t_priv_id = uuid4()
    ctx = _ctx(database_url=postgres_url)

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE subsonic_catalog_ids, catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, favorites, ratings, playlist_items, playlists, listens, downloads CASCADE"
        )
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES ('Cache Band', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) VALUES "
            "('cache band', 'det song', 'Cache Band', 'Det Song', 20), "
            "('cache band', 'real song', 'Cache Band', 'Real Song', 10)"
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
            "($1, 'Real Song', 'Cache Band', 180000, 'cache band|real song')",
            t_cat_id,
        )
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'private artist|only mine', $2, 'Only Mine', 'Private Artist', 150000)",
            user_a,
            t_priv_id,
        )
    finally:
        await conn.close()

    # Persist deterministic UUIDs via search_visible (simulating pre-restart issuance)
    det_cat_uid = deterministic_track_uuid("cache band|det song")
    det_priv_uid = deterministic_track_uuid("private artist|only mine")
    _, _, found_songs = await search_visible(
        ctx,
        user_b,
        query="det song",
        artist_count=5,
        artist_offset=0,
        album_count=5,
        album_offset=0,
        song_count=5,
        song_offset=0,
    )
    assert [s.id for s in found_songs] == [det_cat_uid]

    # Verify subsonic_catalog_ids holds the catalog deterministic ID and NOT user_a's private track
    conn = await asyncpg.connect(postgres_url)
    try:
        cached = await conn.fetchrow(
            "SELECT kind, artist_key, title_key, canonical_key FROM subsonic_catalog_ids "
            "WHERE kind = 'track' AND id = $1",
            det_cat_uid,
        )
        assert cached is not None
        assert cached["canonical_key"] == "cache band|det song"
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM subsonic_catalog_ids WHERE id = $1",
                det_priv_uid,
            )
            == 0
        )
    finally:
        await conn.close()

    # After restart: _load_scoped MUST NOT be called and batch resolve executes exactly 1 SQL query
    import app.subsonic_tracks as st_mod

    async def _forbid_load_scoped(*args: object, **kwargs: object) -> list[object]:
        raise AssertionError("_load_scoped must not be called for resolve_visible_tracks_batch")

    queries: list[str] = []
    real_connect = asyncpg.connect

    class _CountingConn:
        def __init__(self, inner: asyncpg.Connection[asyncpg.Record]) -> None:
            self._inner = inner

        async def fetch(self, query: str, *args: object) -> list[asyncpg.Record]:
            queries.append(query)
            return await self._inner.fetch(query, *args)

        async def fetchval(self, query: str, *args: object) -> object:
            queries.append(query)
            return await self._inner.fetchval(query, *args)

        async def execute(self, query: str, *args: object) -> str:
            queries.append(query)
            return await self._inner.execute(query, *args)

        async def close(self) -> None:
            await self._inner.close()

    async def _counting_connect(*args: object, **kwargs: object) -> _CountingConn:
        return _CountingConn(await real_connect(*args, **kwargs))  # type: ignore[arg-type]

    monkeypatch.setattr(st_mod, "_load_scoped", _forbid_load_scoped)
    monkeypatch.setattr(st_mod.asyncpg, "connect", _counting_connect)

    ctx_fresh = _ctx(database_url=postgres_url)
    fast_batch = await resolve_visible_tracks_batch(
        ctx_fresh,
        user_a,
        [track_id(det_cat_uid), track_id(t_cat_id)],
    )
    assert len(queries) == 1
    assert fast_batch[track_id(det_cat_uid)].title == "Det Song"
    assert fast_batch[track_id(t_cat_id)].id == t_cat_id

    queries.clear()
    batch = await resolve_visible_tracks_batch(
        ctx_fresh,
        user_a,
        [track_id(det_cat_uid), track_id(t_cat_id), track_id(det_priv_uid)],
    )
    assert len(queries) <= 3
    assert batch[track_id(det_cat_uid)].title == "Det Song"
    assert batch[track_id(t_cat_id)].id == t_cat_id
    assert batch[track_id(det_priv_uid)].id == t_priv_id
    assert batch[track_id(det_priv_uid)].title == "Only Mine"

    # Single resolve_visible_track also uses 1 query and isolates user_b from user_a's private alias
    queries.clear()
    assert await resolve_visible_track(ctx_fresh, user_b, track_id(det_cat_uid)) is not None
    assert len(queries) == 1
    assert await resolve_visible_track(ctx_fresh, user_b, track_id(det_priv_uid)) is None


async def test_resolve_batch_edge_cases_and_song_id_persistence(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.subsonic_tracks as st_mod

    await apply(postgres_url)
    user_a = uuid4()
    low_uid, high_uid = sorted((uuid4(), uuid4()))
    saved_alias_uid = uuid4()
    ctx = _ctx(database_url=postgres_url)

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE subsonic_catalog_ids, catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, favorites, ratings, playlist_items, playlists, listens, downloads CASCADE"
        )
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES "
            "('AC/DC', true), ('Pipe|Artist', true), ('Reimport Band', true), ('Gone Band', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) VALUES "
            "('ac dc', 'thunderstruck', 'AC/DC', 'Thunderstruck', 40), "
            "('pipe artist', 'song', 'Pipe|Artist', 'Song', 30), "
            "('reimport band', 'track', 'Reimport Band', 'Track', 20), "
            "('gone band', 'fade', 'Gone Band', 'Fade', 10)"
        )
        pipe_fav_uid = uuid4()
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'pipe|artist|song', $2, 'Pipe Song', 'Pipe|Artist', 120000)",
            user_a,
            pipe_fav_uid,
        )
        # Two track rows with the same canonical_key (re-import); low_uid wins ORDER BY tr.id LIMIT 1
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
            "($1, 'Track', 'Reimport Band', 180000, 'reimport band|track'), "
            "($2, 'Track', 'Reimport Band', 180000, 'reimport band|track')",
            low_uid,
            high_uid,
        )
        await conn.execute(
            "INSERT INTO subsonic_catalog_ids (kind, id, artist_key, album_key, title_key, canonical_key) "
            "VALUES ('track', $1, 'reimport band', '', 'track', 'reimport band|track')",
            saved_alias_uid,
        )
    finally:
        await conn.close()

    # 1) search_visible with artist_count=0, album_count=0, song_count>0 persists artist+album+track IDs
    _, _, re_songs = await search_visible(
        ctx,
        user_a,
        query="reimport band",
        artist_count=0,
        artist_offset=0,
        album_count=0,
        album_offset=0,
        song_count=5,
        song_offset=0,
    )
    assert len(re_songs) == 1
    re_song = re_songs[0]
    assert re_song.id == low_uid

    conn = await asyncpg.connect(postgres_url)
    try:
        persisted_kinds = {
            (r["kind"], r["id"])
            for r in await conn.fetch("SELECT kind, id FROM subsonic_catalog_ids")
        }
        assert ("artist", re_song.artist_id) in persisted_kinds
        assert ("album", re_song.album_id) in persisted_kinds
        assert ("track", re_song.id) in persisted_kinds

        # Verify get_visible_album also persists artist+album+track IDs
        await conn.execute("DELETE FROM subsonic_catalog_ids WHERE id <> $1", saved_alias_uid)
        alb_res = await get_visible_album(ctx, user_a, re_song.album_id)
        assert alb_res is not None
        alb_kinds = {
            (r["kind"], r["id"])
            for r in await conn.fetch("SELECT kind, id FROM subsonic_catalog_ids")
        }
        assert ("artist", re_song.artist_id) in alb_kinds
        assert ("album", re_song.album_id) in alb_kinds
        assert ("track", re_song.id) in alb_kinds

        # Persist 'gone band|fade' then unpublish 'Gone Band'
        gone_det_uid = deterministic_track_uuid("gone band|fade")
        await conn.execute(
            "INSERT INTO subsonic_catalog_ids (kind, id, artist_key, album_key, title_key, canonical_key) "
            "VALUES ('track', $1, 'gone band', '', 'fade', 'gone band|fade')",
            gone_det_uid,
        )
        await conn.execute(
            "UPDATE catalog_open_names SET listed = false WHERE name = 'Gone Band'"
        )
    finally:
        await conn.close()

    # 2) Re-imported high_uid and saved subsonic_catalog_ids alias resolve to the visible track
    # 3) Normalized open names ('AC/DC' -> 'ac dc', 'Pipe|Artist' -> 'pipe artist') resolve,
    #    and a '|' inside a personal favorite canonical_key does not break batch parsing.
    acdc_det_uid = deterministic_track_uuid("ac dc|thunderstruck")
    pipe_norm_det_uid = deterministic_track_uuid("pipe artist|song")
    res = await resolve_visible_tracks_batch(
        ctx,
        user_a,
        [track_id(high_uid), track_id(saved_alias_uid)],
        canonical_keys=["ac dc|thunderstruck", "pipe artist|song", "pipe|artist|song"],
    )
    assert res[track_id(high_uid)].id == low_uid
    assert res[track_id(saved_alias_uid)].id == low_uid
    assert res["ac dc|thunderstruck"].id == acdc_det_uid
    assert res["pipe artist|song"].id == pipe_norm_det_uid
    assert res["pipe|artist|song"].id == pipe_fav_uid

    # First UUID lookup for unpersisted acdc_det_uid succeeds via fallback and registers it
    assert await resolve_visible_track(ctx, user_a, track_id(acdc_det_uid)) is not None

    # 4) Subsequent lookup for acdc_det_uid is 1 query; unpublished registered UUID skips fallback
    queries: list[str] = []
    real_connect = asyncpg.connect

    class _CountingConn:
        def __init__(self, inner: asyncpg.Connection[asyncpg.Record]) -> None:
            self._inner = inner

        async def fetch(self, query: str, *args: object) -> list[asyncpg.Record]:
            queries.append(query)
            return await self._inner.fetch(query, *args)

        async def fetchval(self, query: str, *args: object) -> object:
            queries.append(query)
            return await self._inner.fetchval(query, *args)

        async def close(self) -> None:
            await self._inner.close()

    async def _counting_connect(*args: object, **kwargs: object) -> _CountingConn:
        return _CountingConn(await real_connect(*args, **kwargs))  # type: ignore[arg-type]

    monkeypatch.setattr(st_mod.asyncpg, "connect", _counting_connect)
    assert await resolve_visible_track(ctx, user_a, track_id(acdc_det_uid)) is not None
    assert len(queries) == 1

    queries.clear()
    assert await resolve_visible_track(ctx, user_a, track_id(gone_det_uid)) is None
    assert st_mod._SMALL_DB_COUNT_SQL not in queries
    assert st_mod._SMALL_DB_CATALOG_KEYS_SQL not in queries
