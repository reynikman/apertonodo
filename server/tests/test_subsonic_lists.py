"""Tests for W3A-04B: OpenSubsonic lists, indexes, and genres endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app.migrate import apply
from app.subsonic import SubsonicUser, install_subsonic
from app.subsonic_lists import register_catalog_list_methods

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
    register_catalog_list_methods(reg)
    return app


async def _call(
    client: httpx.AsyncClient,
    method: str,
    api_key: str,
    *,
    fmt: str = "json",
    **params: str,
) -> httpx.Response:
    return await client.get(
        f"/rest/{method}", params={"apiKey": api_key, "f": fmt, **params}
    )


def _json_body(resp: httpx.Response) -> dict[str, Any]:
    assert resp.status_code == 200
    return resp.json()["subsonic-response"]


def _xml_root(resp: httpx.Response) -> ElementTree.Element:
    assert resp.status_code == 200
    assert "xml" in resp.headers["content-type"]
    root = ElementTree.fromstring(resp.content)
    assert root.tag == f"{NS}subsonic-response"
    return root


def _assert_error(resp: httpx.Response, code: int, *, fmt: str = "json") -> None:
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


def _assert_album_non_id3(obj: dict[str, Any]) -> None:
    assert obj["id"].startswith("al-")
    assert obj["parent"].startswith("ar-")
    assert obj["isDir"] is True
    assert "title" in obj
    assert "album" in obj
    assert "artistId" not in obj
    assert "songCount" not in obj
    assert "duration" not in obj
    assert "name" not in obj


def _assert_album_id3(obj: dict[str, Any]) -> None:
    assert obj["id"].startswith("al-")
    assert obj["artistId"].startswith("ar-")
    assert "name" in obj
    assert isinstance(obj["songCount"], int)
    assert isinstance(obj["duration"], int)
    assert "isDir" not in obj
    assert "parent" not in obj
    assert "title" not in obj


def _sample_catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "artist": "Radiohead",
            "album": "OK Computer",
            "title": "Airbag",
            "year": 1997,
            "genre": "Rock",
            "duration_ms": 284_000,
        },
        {
            "id": "22222222-2222-2222-2222-222222222222",
            "artist": "Radiohead",
            "album": "OK Computer",
            "title": "Paranoid Android",
            "year": 1997,
            "genre": "Rock",
            "duration_ms": 383_000,
        },
        {
            "id": "33333333-3333-3333-3333-333333333333",
            "artist": "Кино",
            "album": "Группа крови",
            "title": "Группа крови",
            "year": 1988,
            "genre": "Rock",
            "duration_ms": 286_000,
        },
        {
            "id": "44444444-4444-4444-4444-444444444444",
            "artist": "Daft Punk",
            "album": "Discovery",
            "title": "One More Time",
            "year": 2001,
            "genre": "Electronic",
            "duration_ms": 320_000,
        },
        {
            "id": "55555555-5555-5555-5555-555555555555",
            "artist": "2Pac",
            "album": "All Eyez on Me",
            "title": "California Love",
            "year": 1996,
            "genre": "Hip-Hop",
            "duration_ms": 285_000,
        },
        {
            "id": "66666666-6666-6666-6666-666666666666",
            "artist": "Billie Eilish",
            "album": "Happier Than Ever",
            "title": "NDA",
            "year": 2021,
            "genre": "Pop",
            "duration_ms": 195_000,
        },
    ]


async def test_all_five_methods_json_and_xml() -> None:
    users = {"k-alice": SubsonicUser(id=str(uuid4()), username="alice")}
    app = _make_app(users=users, catalog=_sample_catalog())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. getIndexes (id3=False, lastModified, index ordering A-Z -> Cyrillic -> #)
        idx_json = _json_body(await _call(client, "getIndexes", "k-alice", fmt="json"))
        assert idx_json["status"] == "ok"
        assert isinstance(idx_json["indexes"]["lastModified"], int)
        groups = idx_json["indexes"]["index"]
        expected_index_groups = [
            ("B", ["Billie Eilish"]),
            ("D", ["Daft Punk"]),
            ("R", ["Radiohead"]),
            ("К", ["Кино"]),
            ("#", ["2Pac"]),
        ]
        assert [
            (g["name"], [ar["name"] for ar in g["artist"]]) for g in groups
        ] == expected_index_groups
        for g in groups:
            for ar in g["artist"]:
                assert ar["id"].startswith("ar-")
                assert "name" in ar
                assert "albumCount" not in ar
                assert "isDir" not in ar
                assert "album" not in ar

        idx_xml = _xml_root(await _call(client, "getIndexes", "k-alice", fmt="xml"))
        assert idx_xml.attrib["status"] == "ok"
        indexes_el = idx_xml.find(f"{NS}indexes")
        assert indexes_el is not None
        assert "lastModified" in indexes_el.attrib
        xml_groups = indexes_el.findall(f"{NS}index")
        assert [
            (g.attrib["name"], [el.attrib["name"] for el in g.findall(f"{NS}artist")])
            for g in xml_groups
        ] == expected_index_groups
        xml_artists = indexes_el.findall(f"{NS}index/{NS}artist")
        assert len(xml_artists) == 5
        for el in xml_artists:
            assert el.attrib["id"].startswith("ar-")
            assert "albumCount" not in el.attrib
            assert "isDir" not in el.attrib

        # 2. getGenres (JSON "value": "Rock", XML <genre songCount="..." albumCount="...">Rock</genre>)
        genres_json = _json_body(await _call(client, "getGenres", "k-alice", fmt="json"))
        assert genres_json["status"] == "ok"
        genre_items = genres_json["genres"]["genre"]
        rock_json = next(g for g in genre_items if g["value"] == "Rock")
        assert rock_json == {"value": "Rock", "songCount": 3, "albumCount": 2}
        assert [g["value"] for g in genre_items] == ["Electronic", "Hip-Hop", "Pop", "Rock"]

        genres_xml = _xml_root(await _call(client, "getGenres", "k-alice", fmt="xml"))
        assert genres_xml.attrib["status"] == "ok"
        xml_genres = genres_xml.findall(f"{NS}genres/{NS}genre")
        rock_xml = next(el for el in xml_genres if el.text == "Rock")
        assert rock_xml.attrib == {"songCount": "3", "albumCount": "2"}

        # 3. getAlbumList (non-ID3 Album) vs 4. getAlbumList2 (AlbumID3)
        al1_json = _json_body(
            await _call(client, "getAlbumList", "k-alice", fmt="json", type="alphabeticalByName")
        )
        assert al1_json["status"] == "ok"
        al1_items = al1_json["albumList"]["album"]
        assert [a["album"] for a in al1_items] == [
            "All Eyez on Me",
            "Discovery",
            "Happier Than Ever",
            "OK Computer",
            "Группа крови",
        ]
        for a in al1_items:
            _assert_album_non_id3(a)

        al1_xml = _xml_root(
            await _call(client, "getAlbumList", "k-alice", fmt="xml", type="alphabeticalByName")
        )
        al1_xml_items = al1_xml.findall(f"{NS}albumList/{NS}album")
        assert len(al1_xml_items) == 5
        for el in al1_xml_items:
            assert el.attrib["isDir"] == "true"
            assert el.attrib["parent"].startswith("ar-")
            assert "artistId" not in el.attrib
            assert "songCount" not in el.attrib

        al2_json = _json_body(
            await _call(client, "getAlbumList2", "k-alice", fmt="json", type="alphabeticalByArtist")
        )
        assert al2_json["status"] == "ok"
        al2_items = al2_json["albumList2"]["album"]
        assert [a["artist"] for a in al2_items] == [
            "2Pac",
            "Billie Eilish",
            "Daft Punk",
            "Radiohead",
            "Кино",
        ]
        for a in al2_items:
            _assert_album_id3(a)

        al2_xml = _xml_root(
            await _call(client, "getAlbumList2", "k-alice", fmt="xml", type="alphabeticalByArtist")
        )
        al2_xml_items = al2_xml.findall(f"{NS}albumList2/{NS}album")
        assert len(al2_xml_items) == 5
        for el in al2_xml_items:
            assert el.attrib["artistId"].startswith("ar-")
            assert "songCount" in el.attrib
            assert "duration" in el.attrib
            assert "isDir" not in el.attrib

        # byGenre, byYear (forward & reverse), newest, random
        by_genre = _json_body(
            await _call(client, "getAlbumList2", "k-alice", type="byGenre", genre="rock")
        )
        assert sorted(a["name"] for a in by_genre["albumList2"]["album"]) == [
            "OK Computer",
            "Группа крови",
        ]

        fwd = _json_body(
            await _call(client, "getAlbumList2", "k-alice", type="byYear", fromYear="1995", toYear="2005")
        )
        assert [a["year"] for a in fwd["albumList2"]["album"]] == [1996, 1997, 2001]

        rev = _json_body(
            await _call(client, "getAlbumList2", "k-alice", type="byYear", fromYear="2005", toYear="1995")
        )
        assert [a["year"] for a in rev["albumList2"]["album"]] == [2001, 1997, 1996]

        newest = _json_body(await _call(client, "getAlbumList2", "k-alice", type="newest"))
        assert [a["year"] for a in newest["albumList2"]["album"]] == [2021, 2001, 1997, 1996, 1988]

        rnd_al = _json_body(await _call(client, "getAlbumList2", "k-alice", type="random", size="3"))
        rnd_items = rnd_al["albumList2"]["album"]
        alpha_names = [
            "All Eyez on Me",
            "Discovery",
            "Happier Than Ever",
            "OK Computer",
            "Группа крови",
        ]
        assert len(rnd_items) == 3
        rnd_names = [a["name"] for a in rnd_items]
        assert len(set(rnd_names)) == 3
        assert set(rnd_names).issubset(alpha_names)
        for a in rnd_items:
            _assert_album_id3(a)

        seen_orders: set[tuple[str, ...]] = set()
        for _ in range(10):
            full_rnd = _json_body(
                await _call(client, "getAlbumList2", "k-alice", type="random", size="5")
            )
            order = tuple(a["name"] for a in full_rnd["albumList2"]["album"])
            assert sorted(order) == alpha_names
            seen_orders.add(order)
            if len(seen_orders) >= 2 and any(list(o) != alpha_names for o in seen_orders):
                break
        assert len(seen_orders) >= 2
        assert any(list(o) != alpha_names for o in seen_orders)

        # 5. getRandomSongs (JSON & XML, optional genre & year filters)
        rs_json = _json_body(
            await _call(
                client,
                "getRandomSongs",
                "k-alice",
                fmt="json",
                size="10",
                genre="Rock",
                fromYear="1990",
                toYear="2000",
            )
        )
        assert rs_json["status"] == "ok"
        songs = rs_json["randomSongs"]["song"]
        assert sorted(s["title"] for s in songs) == ["Airbag", "Paranoid Android"]

        rs_xml = _xml_root(
            await _call(client, "getRandomSongs", "k-alice", fmt="xml", genre="Electronic")
        )
        assert rs_xml.attrib["status"] == "ok"
        xml_songs = rs_xml.findall(f"{NS}randomSongs/{NS}song")
        assert [el.attrib["title"] for el in xml_songs] == ["One More Time"]


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("getAlbumList", {}),
        ("getAlbumList", {"type": "unknown"}),
        ("getAlbumList2", {"type": "byGenre"}),
        ("getAlbumList2", {"type": "byGenre", "genre": "   "}),
        ("getAlbumList2", {"type": "byYear"}),
        ("getAlbumList2", {"type": "byYear", "fromYear": "2000"}),
        ("getAlbumList2", {"type": "byYear", "toYear": "2005"}),
        ("getAlbumList2", {"type": "byYear", "fromYear": "abc", "toYear": "2005"}),
        ("getAlbumList", {"type": "newest", "size": "-1"}),
        ("getAlbumList", {"type": "newest", "size": "notanint"}),
        ("getAlbumList", {"type": "newest", "size": ""}),
        ("getAlbumList2", {"type": "newest", "offset": "-2"}),
        ("getAlbumList2", {"type": "newest", "offset": "bad"}),
        ("getRandomSongs", {"size": "-5"}),
        ("getRandomSongs", {"size": "bad"}),
        ("getRandomSongs", {"fromYear": "nope"}),
        ("getRandomSongs", {"toYear": "nope"}),
    ],
)
async def test_parameter_validation_errors(method: str, params: dict[str, str]) -> None:
    users = {"k-alice": SubsonicUser(id=str(uuid4()), username="alice")}
    app = _make_app(users=users, catalog=_sample_catalog())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        _assert_error(await _call(client, method, "k-alice", fmt="json", **params), 10, fmt="json")
        _assert_error(await _call(client, method, "k-alice", fmt="xml", **params), 10, fmt="xml")


async def test_size_cap_500_default_10_and_pagination() -> None:
    catalog = [
        {
            "id": str(uuid4()),
            "artist": f"Artist {i:03d}",
            "album": f"Album {i:03d}",
            "title": f"Track {i:03d}",
            "year": 2000,
            "duration_ms": 180_000,
        }
        for i in range(520)
    ]
    users = {"k-alice": SubsonicUser(id=str(uuid4()), username="alice")}
    app = _make_app(users=users, catalog=catalog)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # default size = 10
        d1 = _json_body(await _call(client, "getAlbumList2", "k-alice", type="alphabeticalByName"))
        assert len(d1["albumList2"]["album"]) == 10
        rs_def = _json_body(await _call(client, "getRandomSongs", "k-alice"))
        assert len(rs_def["randomSongs"]["song"]) == 10

        # cap at 500
        c1 = _json_body(
            await _call(client, "getAlbumList", "k-alice", type="alphabeticalByName", size="999")
        )
        assert len(c1["albumList"]["album"]) == 500
        c2 = _json_body(
            await _call(client, "getAlbumList2", "k-alice", type="alphabeticalByName", size="999")
        )
        assert len(c2["albumList2"]["album"]) == 500
        rs_cap = _json_body(await _call(client, "getRandomSongs", "k-alice", size="999"))
        assert len(rs_cap["randomSongs"]["song"]) == 500

        # pagination offset
        page = _json_body(
            await _call(
                client,
                "getAlbumList2",
                "k-alice",
                type="alphabeticalByName",
                size="5",
                offset="518",
            )
        )
        assert [a["name"] for a in page["albumList2"]["album"]] == ["Album 518", "Album 519"]

        # size=0 returns empty
        zero = _json_body(
            await _call(client, "getAlbumList2", "k-alice", type="alphabeticalByName", size="0")
        )
        assert zero["albumList2"]["album"] == []


async def test_postgres_user_scoped_album_list_types(postgres_url: str) -> None:
    await apply(postgres_url)
    user_a = uuid4()
    user_b = uuid4()
    users = {
        "k-a": SubsonicUser(id=str(user_a), username="alice"),
        "k-b": SubsonicUser(id=str(user_b), username="bob"),
    }
    specs = [
        ("alpha", "Song A", "Album Alpha", 2020, "Rock"),
        ("beta", "Song B", "Album Beta", 2023, "Jazz"),
        ("gamma", "Song C", "Album Gamma", 2018, "Rock"),
    ]
    now = datetime.now(timezone.utc)
    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, mb_track, mb_medium, mb_release, mb_release_group, mb_recording, "
            "favorites, ratings, playlist_items, playlists, listens, downloads CASCADE"
        )
        tids: dict[str, Any] = {}
        for idx, (akey, title, album, year, genre) in enumerate(specs, start=1):
            tr_id, rg_id, rel_id = uuid4(), uuid4(), uuid4()
            tids[akey] = tr_id
            artist_name = akey.title()
            ckey = f"{akey}|{title.lower()}"
            await conn.execute(
                "INSERT INTO catalog_open_names (name, listed) VALUES ($1, true)", artist_name
            )
            await conn.execute(
                "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) "
                "VALUES ($1, $2, $3, $4, 100)",
                genre,
                akey,
                artist_name,
                artist_name[0],
            )
            await conn.execute(
                "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
                "VALUES ($1, $2, $3, $4, 10)",
                akey,
                title.lower(),
                artist_name,
                title,
            )
            await conn.execute(
                "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) "
                "VALUES ($1, $2, $3, 180000, $4)",
                tr_id,
                title,
                artist_name,
                ckey,
            )
            await conn.execute(
                "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) "
                "VALUES ($1, $2, 'Album', $3)",
                rg_id,
                album,
                f"{year}-01-01",
            )
            await conn.execute(
                "INSERT INTO mb_release (mbid, group_mbid, title, status, date) "
                "VALUES ($1, $2, $3, 'Official', $4)",
                rel_id,
                rg_id,
                album,
                f"{year}-01-01",
            )
            await conn.execute(
                "INSERT INTO mb_medium (id, release_mbid, position) VALUES ($1, $2, 1)",
                idx,
                rel_id,
            )
            await conn.execute(
                "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) "
                "VALUES ($1, $2, $3, 1, $4, 180000)",
                uuid4(),
                idx,
                tr_id,
                title,
            )

        # User A: starred=gamma, highest=alpha(5), beta(3); frequent=gamma(3), alpha(1); recent=alpha(latest), gamma(older)
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'gamma|song c', $2, 'Song C', 'Gamma', 180000)",
            user_a,
            tids["gamma"],
        )
        await conn.execute(
            "INSERT INTO ratings (user_id, canonical_key, track_id, title, artist, duration_ms, stars) "
            "VALUES ($1, 'alpha|song a', $2, 'Song A', 'Alpha', 180000, 5), "
            "($1, 'beta|song b', $3, 'Song B', 'Beta', 180000, 3)",
            user_a,
            tids["alpha"],
            tids["beta"],
        )
        for offset_min in (60, 50, 40):
            await conn.execute(
                "INSERT INTO listens (user_id, canonical_key, track_id, title, artist, duration_ms, played_at) "
                "VALUES ($1, 'gamma|song c', $2, 'Song C', 'Gamma', 180000, $3)",
                user_a,
                tids["gamma"],
                now - timedelta(minutes=offset_min),
            )
        await conn.execute(
            "INSERT INTO listens (user_id, canonical_key, track_id, title, artist, duration_ms, played_at) "
            "VALUES ($1, 'alpha|song a', $2, 'Song A', 'Alpha', 180000, $3)",
            user_a,
            tids["alpha"],
            now - timedelta(minutes=5),
        )
        # User B: starred=beta, highest=gamma(4); frequent=beta(2), gamma(1); recent=gamma(latest), beta(older)
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'beta|song b', $2, 'Song B', 'Beta', 180000)",
            user_b,
            tids["beta"],
        )
        await conn.execute(
            "INSERT INTO ratings (user_id, canonical_key, track_id, title, artist, duration_ms, stars) "
            "VALUES ($1, 'gamma|song c', $2, 'Song C', 'Gamma', 180000, 4)",
            user_b,
            tids["gamma"],
        )
        for offset_min in (20, 10):
            await conn.execute(
                "INSERT INTO listens (user_id, canonical_key, track_id, title, artist, duration_ms, played_at) "
                "VALUES ($1, 'beta|song b', $2, 'Song B', 'Beta', 180000, $3)",
                user_b,
                tids["beta"],
                now - timedelta(minutes=offset_min),
            )
        await conn.execute(
            "INSERT INTO listens (user_id, canonical_key, track_id, title, artist, duration_ms, played_at) "
            "VALUES ($1, 'gamma|song c', $2, 'Song C', 'Gamma', 180000, $3)",
            user_b,
            tids["gamma"],
            now - timedelta(minutes=1),
        )
    finally:
        await conn.close()

    app = _make_app(users=users, database_url=postgres_url)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        starred_a = _json_body(await _call(client, "getAlbumList2", "k-a", type="starred"))
        assert [a["name"] for a in starred_a["albumList2"]["album"]] == ["Album Gamma"]
        starred_b = _json_body(await _call(client, "getAlbumList2", "k-b", type="starred"))
        assert [a["name"] for a in starred_b["albumList2"]["album"]] == ["Album Beta"]

        highest_a = _json_body(await _call(client, "getAlbumList2", "k-a", type="highest"))
        assert [a["name"] for a in highest_a["albumList2"]["album"]] == ["Album Alpha", "Album Beta"]
        highest_b = _json_body(await _call(client, "getAlbumList2", "k-b", type="highest"))
        assert [a["name"] for a in highest_b["albumList2"]["album"]] == ["Album Gamma"]

        frequent_a = _json_body(await _call(client, "getAlbumList2", "k-a", type="frequent"))
        assert [a["name"] for a in frequent_a["albumList2"]["album"]] == [
            "Album Gamma",
            "Album Alpha",
            "Album Beta",
        ]
        frequent_b = _json_body(await _call(client, "getAlbumList2", "k-b", type="frequent"))
        assert [a["name"] for a in frequent_b["albumList2"]["album"]] == [
            "Album Beta",
            "Album Gamma",
            "Album Alpha",
        ]

        recent_a = _json_body(await _call(client, "getAlbumList2", "k-a", type="recent"))
        assert [a["name"] for a in recent_a["albumList2"]["album"]] == [
            "Album Alpha",
            "Album Gamma",
            "Album Beta",
        ]
        recent_b = _json_body(await _call(client, "getAlbumList2", "k-b", type="recent"))
        assert [a["name"] for a in recent_b["albumList2"]["album"]] == [
            "Album Gamma",
            "Album Beta",
            "Album Alpha",
        ]

        newest_a = _json_body(await _call(client, "getAlbumList2", "k-a", type="newest"))
        assert [a["name"] for a in newest_a["albumList2"]["album"]] == [
            "Album Beta",
            "Album Alpha",
            "Album Gamma",
        ]
