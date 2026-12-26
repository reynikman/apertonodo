"""Tests for W3A-04A: OpenSubsonic core catalog endpoints."""

from __future__ import annotations

from typing import Any
from uuid import uuid4
from xml.etree import ElementTree

import asyncpg
import httpx
from fastapi import FastAPI

from app.migrate import apply
from app.subsonic import SubsonicUser, install_subsonic
from app.subsonic_catalog import register_catalog_core_methods
from app.subsonic_models import track_id

NS = "{http://subsonic.org/restapi}"


class _MapAuth:
    def __init__(self, users: dict[str, SubsonicUser]) -> None:
        self._users = users

    async def by_password(self, username: str, password: str) -> SubsonicUser | None:
        return None

    async def by_api_key(self, api_key: str) -> SubsonicUser | None:
        return self._users.get(api_key)


def _make_app(
    *,
    users: dict[str, SubsonicUser],
    database_url: str | None = None,
    catalog: list[dict[str, Any]] | None = None,
) -> FastAPI:
    app = FastAPI()
    if catalog is not None:
        app.state.catalog = catalog
    reg = install_subsonic(
        app,
        auth=_MapAuth(users),
        server_version="0.9.0",
        database_url=database_url,
    )
    register_catalog_core_methods(reg)
    return app


async def _call(
    client: httpx.AsyncClient,
    method: str,
    api_key: str,
    *,
    fmt: str = "json",
    **params: str,
) -> httpx.Response:
    query = {"apiKey": api_key, "f": fmt, **params}
    return await client.get(f"/rest/{method}", params=query)


def _json_body(resp: httpx.Response) -> dict[str, Any]:
    assert resp.status_code == 200
    return resp.json()["subsonic-response"]


def _xml_root(resp: httpx.Response) -> ElementTree.Element:
    assert resp.status_code == 200
    assert "xml" in resp.headers["content-type"]
    root = ElementTree.fromstring(resp.content)
    assert root.tag == f"{NS}subsonic-response"
    return root


def _assert_artist_id3_json(obj: dict[str, Any]) -> None:
    assert obj["id"].startswith("ar-")
    assert "name" in obj
    assert isinstance(obj["albumCount"], int)
    assert "isDir" not in obj


def _assert_album_id3_json(obj: dict[str, Any]) -> None:
    assert obj["id"].startswith("al-")
    assert obj["artistId"].startswith("ar-")
    assert "name" in obj
    assert isinstance(obj["songCount"], int)
    assert isinstance(obj["duration"], int)
    assert "isDir" not in obj
    assert "parent" not in obj
    assert "title" not in obj


def _assert_artist_id3_xml(el: ElementTree.Element) -> None:
    assert el.attrib["id"].startswith("ar-")
    assert "name" in el.attrib
    assert "albumCount" in el.attrib
    assert "isDir" not in el.attrib


def _assert_album_id3_xml(el: ElementTree.Element) -> None:
    assert el.attrib["id"].startswith("al-")
    assert el.attrib["artistId"].startswith("ar-")
    assert "name" in el.attrib
    assert "songCount" in el.attrib
    assert "duration" in el.attrib
    assert "isDir" not in el.attrib
    assert "parent" not in el.attrib
    assert "title" not in el.attrib


def _assert_error(resp: httpx.Response, code: int, *, fmt: str) -> None:
    if fmt == "json":
        body = _json_body(resp)
        assert body["status"] == "failed"
        assert body["error"]["code"] == code
    else:
        root = _xml_root(resp)
        assert root.attrib["status"] == "failed"
        err = root.find(f"{NS}error")
        assert err is not None
        assert err.attrib["code"] == str(code)


async def test_fixture_chain_grouping_formats_and_errors() -> None:
    user_id = uuid4()
    users = {"k-alice": SubsonicUser(id=str(user_id), username="alice")}
    catalog = [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "artist": "Radiohead",
            "album": "OK Computer",
            "title": "Paranoid Android",
            "year": 1997,
            "genre": "Rock",
            "duration_ms": 383_000,
            "track": 2,
            "disc_number": 1,
        },
        {
            "id": "22222222-2222-2222-2222-222222222222",
            "artist": "Radiohead",
            "album": "OK Computer",
            "title": "Airbag",
            "year": 1997,
            "genre": "Rock",
            "duration_ms": 284_000,
            "track": 1,
            "disc_number": 1,
        },
        {
            "id": "33333333-3333-3333-3333-333333333333",
            "artist": "2Pac",
            "album": "All Eyez on Me",
            "title": "California Love",
            "year": 1996,
            "genre": "Hip-Hop",
            "duration_ms": 285_000,
        },
        {
            "id": "44444444-4444-4444-4444-444444444444",
            "artist": "Кино",
            "album": "Группа крови",
            "title": "Группа крови",
            "year": 1988,
            "genre": "Rock",
            "duration_ms": 286_000,
        },
        {
            "id": "55555555-5555-5555-5555-555555555555",
            "artist": "Аквариум",
            "album": "Радио Африка",
            "title": "Рок-н-ролл мёртв",
            "year": 1983,
            "genre": "Rock",
            "duration_ms": 240_000,
        },
        {
            "id": "66666666-6666-6666-6666-666666666666",
            "artist": "Ёлка",
            "album": "Точки расставлены",
            "title": "Прованс",
            "year": 2011,
            "genre": "Pop",
            "duration_ms": 200_000,
        },
        {
            "id": "77777777-7777-7777-7777-777777777777",
            "artist": "alpha band",
            "album": "First",
            "title": "One",
            "year": 2020,
            "duration_ms": 120_000,
        },
        {
            "id": "99999999-9999-4999-8999-999999999999",
            "artist": "Євген",
            "album": "Світ",
            "title": "Пісня",
            "year": 2022,
            "duration_ms": 150_000,
        },
        {
            "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "artist": "іван",
            "album": "Ранок",
            "title": "Сонце",
            "year": 2023,
            "duration_ms": 160_000,
        },
        {
            "id": "88888888-8888-8888-8888-888888888888",
            "artist": "!Exclaim",
            "album": "Bang",
            "title": "Boom",
            "year": 2021,
            "duration_ms": 100_000,
        },
    ]
    app = _make_app(users=users, catalog=catalog)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. getMusicFolders (JSON & XML)
        mf_json = _json_body(await _call(client, "getMusicFolders", "k-alice", fmt="json"))
        assert mf_json["status"] == "ok"
        assert mf_json["musicFolders"]["musicFolder"] == [{"id": 1, "name": "Music"}]

        mf_xml = _xml_root(await _call(client, "getMusicFolders", "k-alice", fmt="xml"))
        assert mf_xml.attrib["status"] == "ok"
        folder_el = mf_xml.find(f"{NS}musicFolders/{NS}musicFolder")
        assert folder_el is not None
        assert folder_el.attrib == {"id": "1", "name": "Music"}

        # 2. getArtists grouping order: A-Z, Cyrillic (А, Ё, Є, І, К), # (digits/symbols)
        expected_indexes = ["A", "R", "А", "Ё", "Є", "І", "К", "#"]
        artists_json = _json_body(await _call(client, "getArtists", "k-alice", fmt="json"))
        assert artists_json["status"] == "ok"
        indexes = artists_json["artists"]["index"]
        assert [idx["name"] for idx in indexes] == expected_indexes
        by_letter = {idx["name"]: idx["artist"] for idx in indexes}
        assert [a["name"] for a in by_letter["Є"]] == ["Євген"]
        assert [a["name"] for a in by_letter["І"]] == ["іван"]
        assert [a["name"] for a in by_letter["#"]] == ["!Exclaim", "2Pac"]
        for idx in indexes:
            assert idx["artist"]
            for artist_obj in idx["artist"]:
                _assert_artist_id3_json(artist_obj)

        artists_xml = _xml_root(await _call(client, "getArtists", "k-alice", fmt="xml"))
        assert artists_xml.attrib["status"] == "ok"
        xml_indexes = artists_xml.findall(f"{NS}artists/{NS}index")
        assert [el.attrib["name"] for el in xml_indexes] == expected_indexes
        for idx_el, idx in zip(xml_indexes, indexes, strict=True):
            ar_els = idx_el.findall(f"{NS}artist")
            assert ar_els, f"index {idx_el.attrib['name']!r} missing {NS}artist elements"
            assert [el.attrib["id"] for el in ar_els] == [a["id"] for a in idx["artist"]]
            assert [el.attrib["name"] for el in ar_els] == [a["name"] for a in idx["artist"]]
            for ar_el in ar_els:
                _assert_artist_id3_xml(ar_el)

        # 3. Chain: getArtists -> getArtist -> getAlbum -> getSong (JSON & XML)
        radiohead_id = by_letter["R"][0]["id"]
        ar_json = _json_body(
            await _call(client, "getArtist", "k-alice", fmt="json", id=radiohead_id)
        )
        assert ar_json["status"] == "ok"
        _assert_artist_id3_json(ar_json["artist"])
        assert ar_json["artist"]["name"] == "Radiohead"
        assert len(ar_json["artist"]["album"]) == 1
        _assert_album_id3_json(ar_json["artist"]["album"][0])
        album_id_val = ar_json["artist"]["album"][0]["id"]

        ar_xml = _xml_root(
            await _call(client, "getArtist", "k-alice", fmt="xml", id=radiohead_id)
        )
        ar_el = ar_xml.find(f"{NS}artist")
        assert ar_el is not None
        _assert_artist_id3_xml(ar_el)
        nested_alb_el = ar_el.find(f"{NS}album")
        assert nested_alb_el is not None
        _assert_album_id3_xml(nested_alb_el)

        alb_json = _json_body(
            await _call(client, "getAlbum", "k-alice", fmt="json", id=album_id_val)
        )
        assert alb_json["status"] == "ok"
        _assert_album_id3_json(alb_json["album"])
        assert [s["title"] for s in alb_json["album"]["song"]] == ["Airbag", "Paranoid Android"]
        song_id_val = alb_json["album"]["song"][1]["id"]

        alb_xml = _xml_root(
            await _call(client, "getAlbum", "k-alice", fmt="xml", id=album_id_val)
        )
        alb_el = alb_xml.find(f"{NS}album")
        assert alb_el is not None
        _assert_album_id3_xml(alb_el)
        xml_songs = alb_el.findall(f"{NS}song")
        assert [s.attrib["title"] for s in xml_songs] == ["Airbag", "Paranoid Android"]

        song_json = _json_body(
            await _call(client, "getSong", "k-alice", fmt="json", id=song_id_val)
        )
        assert song_json["status"] == "ok"
        assert song_json["song"]["id"] == song_id_val
        assert song_json["song"]["title"] == "Paranoid Android"
        assert song_json["song"]["artistId"] == radiohead_id
        assert song_json["song"]["albumId"] == album_id_val
        assert song_json["song"]["isDir"] is False

        song_xml = _xml_root(
            await _call(client, "getSong", "k-alice", fmt="xml", id=song_id_val)
        )
        song_el = song_xml.find(f"{NS}song")
        assert song_el is not None
        assert song_el.attrib["id"] == song_id_val
        assert song_el.attrib["title"] == "Paranoid Android"
        assert song_el.attrib["isDir"] == "false"

        # 4. Missing id -> 10; invalid / wrong-prefix / missing-entity id -> 70
        missing_uid = uuid4()
        for method in ("getArtist", "getAlbum", "getSong"):
            for fmt in ("json", "xml"):
                _assert_error(await _call(client, method, "k-alice", fmt=fmt), 10, fmt=fmt)
                _assert_error(await _call(client, method, "k-alice", fmt=fmt, id=""), 10, fmt=fmt)
                _assert_error(
                    await _call(client, method, "k-alice", fmt=fmt, id="../../etc/passwd"),
                    70,
                    fmt=fmt,
                )
        for fmt in ("json", "xml"):
            _assert_error(
                await _call(client, "getArtist", "k-alice", fmt=fmt, id=f"al-{missing_uid}"),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(client, "getArtist", "k-alice", fmt=fmt, id=f"ar-{missing_uid}"),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(client, "getAlbum", "k-alice", fmt=fmt, id=f"ar-{missing_uid}"),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(client, "getAlbum", "k-alice", fmt=fmt, id=f"al-{missing_uid}"),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(client, "getSong", "k-alice", fmt=fmt, id=f"tr-{missing_uid}"),
                70,
                fmt=fmt,
            )


async def test_postgres_empty_db_and_library_scope_enforcement(postgres_url: str) -> None:
    await apply(postgres_url)
    user_a = uuid4()
    user_b = uuid4()
    open_track_id = uuid4()
    private_b_track_id = uuid4()
    unlisted_mbid = uuid4()
    rg_id = uuid4()
    rel_id = uuid4()

    users = {
        "k-a": SubsonicUser(id=str(user_a), username="alice"),
        "k-b": SubsonicUser(id=str(user_b), username="bob"),
    }
    app = _make_app(users=users, database_url=postgres_url)
    transport = httpx.ASGITransport(app=app)

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, mb_track, mb_medium, mb_release, mb_release_group, mb_recording, "
            "favorites, ratings, playlist_items, playlists, listens, downloads CASCADE"
        )
    finally:
        await conn.close()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Empty DB returns 200 ok (no 500)
        empty_mf = _json_body(await _call(client, "getMusicFolders", "k-a"))
        assert empty_mf["status"] == "ok"
        empty_mf_xml = _xml_root(await _call(client, "getMusicFolders", "k-a", fmt="xml"))
        assert empty_mf_xml.attrib["status"] == "ok"
        empty_ar = _json_body(await _call(client, "getArtists", "k-a"))
        assert empty_ar["status"] == "ok"
        assert empty_ar["artists"]["index"] == []
        empty_ar_xml = _xml_root(await _call(client, "getArtists", "k-a", fmt="xml"))
        assert empty_ar_xml.attrib["status"] == "ok"
        assert empty_ar_xml.findall(f"{NS}artists/{NS}index") == []
        probe_id = uuid4()
        _assert_error(await _call(client, "getArtist", "k-a", id=f"ar-{probe_id}"), 70, fmt="json")
        _assert_error(await _call(client, "getAlbum", "k-a", id=f"al-{probe_id}"), 70, fmt="json")
        _assert_error(await _call(client, "getSong", "k-a", id=f"tr-{probe_id}"), 70, fmt="json")

    # Populate DB: 1 open track (with MB album), 1 private track for user_b, 1 unreachable MBID
    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES ('Open Artist', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
            "VALUES ('open artist', 'open song', 'Open Artist', 'Open Song', 10)"
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
            "($1, 'Open Song', 'Open Artist', 180000, 'open artist|open song'), "
            "($2, 'MB Only', 'Ghost', 200000, 'ghost|mb only')",
            open_track_id,
            unlisted_mbid,
        )
        await conn.execute(
            "INSERT INTO mb_recording (mbid, title, length_ms) VALUES ($1, 'MB Only', 200000)",
            unlisted_mbid,
        )
        await conn.execute(
            "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) "
            "VALUES ($1, 'Open Album', 'Album', '2022-01-01')",
            rg_id,
        )
        await conn.execute(
            "INSERT INTO mb_release (mbid, group_mbid, title, status, date) "
            "VALUES ($1, $2, 'Open Album', 'Official', '2022-01-01')",
            rel_id,
            rg_id,
        )
        await conn.execute(
            "INSERT INTO mb_medium (id, release_mbid, position) VALUES (1, $1, 1)",
            rel_id,
        )
        await conn.execute(
            "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) "
            "VALUES ($1, 1, $2, 1, 'Open Song', 180000)",
            uuid4(),
            open_track_id,
        )
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'secret|private', $2, 'Private Song', 'Secret Artist', 150000)",
            user_b,
            private_b_track_id,
        )
    finally:
        await conn.close()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Full chain for user_a succeeds for open track
        ar_list = _json_body(await _call(client, "getArtists", "k-a"))
        open_artists = [a for idx in ar_list["artists"]["index"] for a in idx["artist"]]
        assert [a["name"] for a in open_artists] == ["Open Artist"]
        ar_id = open_artists[0]["id"]

        ar_detail = _json_body(await _call(client, "getArtist", "k-a", id=ar_id))
        assert [a["name"] for a in ar_detail["artist"]["album"]] == ["Open Album"]
        al_id = ar_detail["artist"]["album"][0]["id"]
        assert al_id == f"al-{rg_id}"

        al_detail = _json_body(await _call(client, "getAlbum", "k-a", id=al_id))
        assert [s["title"] for s in al_detail["album"]["song"]] == ["Open Song"]
        s_id = al_detail["album"]["song"][0]["id"]
        assert s_id == track_id(open_track_id)

        s_detail = _json_body(await _call(client, "getSong", "k-a", id=s_id))
        assert s_detail["song"]["title"] == "Open Song"

        # user_b sees their own private track; user_a gets SubsonicError(70)
        b_song = _json_body(await _call(client, "getSong", "k-b", id=track_id(private_b_track_id)))
        assert b_song["status"] == "ok" and b_song["song"]["title"] == "Private Song"

        b_artists = _json_body(await _call(client, "getArtists", "k-b"))
        b_secret_artist = next(
            a
            for idx in b_artists["artists"]["index"]
            for a in idx["artist"]
            if a["name"] == "Secret Artist"
        )
        b_secret_album = _json_body(
            await _call(client, "getArtist", "k-b", id=b_secret_artist["id"])
        )["artist"]["album"][0]

        for fmt in ("json", "xml"):
            # Private track/artist/album of user_b -> 70 for user_a
            _assert_error(
                await _call(client, "getSong", "k-a", fmt=fmt, id=track_id(private_b_track_id)),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(client, "getArtist", "k-a", fmt=fmt, id=b_secret_artist["id"]),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(client, "getAlbum", "k-a", fmt=fmt, id=b_secret_album["id"]),
                70,
                fmt=fmt,
            )
            # Inaccessible MBID (not in catalog_tracks / personal library) -> 70
            _assert_error(
                await _call(client, "getSong", "k-a", fmt=fmt, id=track_id(unlisted_mbid)),
                70,
                fmt=fmt,
            )
