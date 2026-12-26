"""Tests for W3A-05: OpenSubsonic search endpoints (`search3`, `search2`)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from xml.etree import ElementTree

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app.migrate import apply
from app.subsonic import SubsonicUser, install_subsonic
from app.subsonic_models import track_id
from app.subsonic_search import register_search_methods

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
    register_search_methods(reg)
    return app


def _sample_catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": "11111111-1111-4111-8111-111111111111",
            "artist": "Radiohead",
            "album": "OK Computer",
            "title": "Paranoid Android",
            "year": 1997,
            "genre": "Rock",
            "duration_ms": 383_000,
            "track": 2,
        },
        {
            "id": "22222222-2222-4222-8222-222222222222",
            "artist": "Radiohead",
            "album": "OK Computer",
            "title": "Airbag",
            "year": 1997,
            "genre": "Rock",
            "duration_ms": 284_000,
            "track": 1,
        },
        {
            "id": "33333333-3333-4333-8333-333333333333",
            "artist": "Portishead",
            "album": "Dummy",
            "title": "Sour Times",
            "year": 1994,
            "genre": "Trip-Hop",
            "duration_ms": 251_000,
            "track": 2,
        },
        {
            "id": "44444444-4444-4444-8444-444444444444",
            "artist": "Кино",
            "album": "Группа крови",
            "title": "Группа крови",
            "year": 1988,
            "genre": "Rock",
            "duration_ms": 286_000,
        },
    ]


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


async def test_search3_vs_search2_json_and_xml() -> None:
    users = {"k-a": SubsonicUser(id=str(uuid4()), username="alice")}
    app = _make_app(users=users, catalog=_sample_catalog())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # search3 JSON (ID3)
        r3_json = _json_body(await _call(client, "search3", "k-a", fmt="json", query="Radiohead"))
        assert r3_json["status"] == "ok"
        res3 = r3_json["searchResult3"]
        assert "searchResult2" not in r3_json
        assert len(res3["artist"]) == 1
        ar3 = res3["artist"][0]
        assert ar3["id"].startswith("ar-")
        assert ar3["name"] == "Radiohead"
        assert ar3["albumCount"] == 1
        assert len(res3["album"]) == 1
        al3 = res3["album"][0]
        assert al3["id"].startswith("al-")
        assert al3["name"] == "OK Computer"
        assert al3["artistId"] == ar3["id"]
        assert al3["songCount"] == 2
        assert isinstance(al3["duration"], int)
        assert "isDir" not in al3
        assert "parent" not in al3
        assert "title" not in al3
        assert [s["title"] for s in res3["song"]] == ["Airbag", "Paranoid Android"]

        # search2 JSON (non-ID3)
        r2_json = _json_body(await _call(client, "search2", "k-a", fmt="json", query="Radiohead"))
        assert r2_json["status"] == "ok"
        res2 = r2_json["searchResult2"]
        assert "searchResult3" not in r2_json
        assert len(res2["artist"]) == 1
        ar2 = res2["artist"][0]
        assert ar2["id"] == ar3["id"]
        assert ar2["name"] == "Radiohead"
        assert "albumCount" not in ar2
        assert len(res2["album"]) == 1
        al2 = res2["album"][0]
        assert al2["id"] == al3["id"]
        assert al2["isDir"] is True
        assert al2["parent"] == ar2["id"]
        assert al2["title"] == "OK Computer"
        assert al2["album"] == "OK Computer"
        assert "artistId" not in al2
        assert "songCount" not in al2
        assert "duration" not in al2
        assert [s["title"] for s in res2["song"]] == ["Airbag", "Paranoid Android"]

        # search3 XML
        r3_xml = _xml_root(await _call(client, "search3", "k-a", fmt="xml", query="Radiohead"))
        assert r3_xml.attrib["status"] == "ok"
        el3 = r3_xml.find(f"{NS}searchResult3")
        assert el3 is not None
        assert r3_xml.find(f"{NS}searchResult2") is None
        ar3_el = el3.find(f"{NS}artist")
        al3_el = el3.find(f"{NS}album")
        assert ar3_el is not None and ar3_el.attrib["albumCount"] == "1"
        assert al3_el is not None
        assert al3_el.attrib["artistId"] == ar3_el.attrib["id"]
        assert al3_el.attrib["songCount"] == "2"
        assert "isDir" not in al3_el.attrib
        assert "parent" not in al3_el.attrib
        assert [s.attrib["title"] for s in el3.findall(f"{NS}song")] == [
            "Airbag",
            "Paranoid Android",
        ]

        # search2 XML
        r2_xml = _xml_root(await _call(client, "search2", "k-a", fmt="xml", query="Radiohead"))
        assert r2_xml.attrib["status"] == "ok"
        el2 = r2_xml.find(f"{NS}searchResult2")
        assert el2 is not None
        assert r2_xml.find(f"{NS}searchResult3") is None
        ar2_el = el2.find(f"{NS}artist")
        al2_el = el2.find(f"{NS}album")
        assert ar2_el is not None and "albumCount" not in ar2_el.attrib
        assert al2_el is not None
        assert al2_el.attrib["isDir"] == "true"
        assert al2_el.attrib["parent"] == ar2_el.attrib["id"]
        assert al2_el.attrib["title"] == "OK Computer"
        assert "artistId" not in al2_el.attrib
        assert "songCount" not in al2_el.attrib
        assert [s.attrib["title"] for s in el2.findall(f"{NS}song")] == [
            "Airbag",
            "Paranoid Android",
        ]


async def test_full_sync_quotes_offsets_and_zero_counts() -> None:
    users = {"k-a": SubsonicUser(id=str(uuid4()), username="alice")}
    app = _make_app(users=users, catalog=_sample_catalog())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        full_empty = _json_body(await _call(client, "search3", "k-a", query=""))["searchResult3"]
        full_quotes = _json_body(await _call(client, "search3", "k-a", query='""'))["searchResult3"]
        assert full_empty == full_quotes
        assert [a["name"] for a in full_empty["artist"]] == ["Portishead", "Radiohead", "Кино"]
        assert [a["name"] for a in full_empty["album"]] == ["Dummy", "OK Computer", "Группа крови"]
        assert [s["title"] for s in full_empty["song"]] == [
            "Airbag",
            "Paranoid Android",
            "Sour Times",
            "Группа крови",
        ]

        # Offsets and Count=0
        paged = _json_body(
            await _call(
                client,
                "search3",
                "k-a",
                query="",
                artistCount="1",
                artistOffset="1",
                albumCount="0",
                albumOffset="0",
                songCount="2",
                songOffset="1",
            )
        )["searchResult3"]
        assert [a["name"] for a in paged["artist"]] == ["Radiohead"]
        assert paged["album"] == []
        assert [s["title"] for s in paged["song"]] == ["Paranoid Android", "Sour Times"]

        # XML omits empty arrays cleanly when Count=0
        paged_xml = _xml_root(
            await _call(
                client,
                "search3",
                "k-a",
                fmt="xml",
                query="",
                artistCount="0",
                albumCount="0",
                songCount="0",
            )
        )
        res_el = paged_xml.find(f"{NS}searchResult3")
        assert res_el is not None
        assert res_el.findall(f"{NS}artist") == []
        assert res_el.findall(f"{NS}album") == []
        assert res_el.findall(f"{NS}song") == []

        # Count above 100 is clamped safely without error (exact boundary tested below)
        clamped = _json_body(
            await _call(client, "search3", "k-a", query="", songCount="500")
        )
        assert clamped["status"] == "ok"
        assert len(clamped["searchResult3"]["song"]) == 4


async def test_count_cap_100_and_long_leading_zero_offset() -> None:
    users = {"k-a": SubsonicUser(id=str(uuid4()), username="alice")}
    catalog = [
        {
            "id": f"00000000-0000-4000-8000-{i:012d}",
            "artist": f"Artist {i:03d}",
            "album": f"Album {i:03d}",
            "title": f"Song {i:03d}",
            "year": 2000,
            "genre": "Rock",
            "duration_ms": 180_000,
        }
        for i in range(101)
    ]
    app = _make_app(users=users, catalog=catalog)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        clamped_body = _json_body(
            await _call(
                client,
                "search3",
                "k-a",
                query="",
                artistCount="500",
                albumCount="500",
                songCount="500",
            )
        )
        assert clamped_body["status"] == "ok"
        clamped = clamped_body["searchResult3"]
        assert len(clamped["artist"]) == 100
        assert len(clamped["album"]) == 100
        assert len(clamped["song"]) == 100

        # Offset with >4300 leading ASCII zeros is valid (value 1)
        offset_body = _json_body(
            await _call(
                client,
                "search3",
                "k-a",
                query="",
                songCount="100",
                songOffset=("0" * 4300) + "1",
            )
        )
        assert offset_body["status"] == "ok"
        offset_songs = [s["title"] for s in offset_body["searchResult3"]["song"]]
        assert len(offset_songs) == 100
        assert offset_songs[0] == "Song 001"
        assert offset_songs[-1] == "Song 100"

        # Count with >4300 leading ASCII zeros is valid (value 1)
        count_zero_padded = _json_body(
            await _call(
                client,
                "search3",
                "k-a",
                query="",
                songCount=("0" * 4300) + "1",
            )
        )
        assert count_zero_padded["status"] == "ok"
        assert [s["title"] for s in count_zero_padded["searchResult3"]["song"]] == ["Song 000"]

        # Huge offset exceeding Python int_max_str_digits clamps cleanly to empty page
        huge_offset = _json_body(
            await _call(
                client,
                "search3",
                "k-a",
                query="",
                songOffset="9" * 4301,
            )
        )
        assert huge_offset["status"] == "ok"
        assert huge_offset["searchResult3"]["song"] == []

        # Huge count exceeding Python int_max_str_digits clamps cleanly to 100
        huge_count = _json_body(
            await _call(
                client,
                "search3",
                "k-a",
                query="",
                songCount="9" * 4301,
            )
        )
        assert huge_count["status"] == "ok"
        assert len(huge_count["searchResult3"]["song"]) == 100


async def test_validation_errors_json_and_xml() -> None:
    users = {"k-a": SubsonicUser(id=str(uuid4()), username="alice")}
    app = _make_app(users=users, catalog=_sample_catalog())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for method in ("search3", "search2"):
            for fmt in ("json", "xml"):
                # Missing query -> 10
                _assert_error(await _call(client, method, "k-a", fmt=fmt), 10, fmt=fmt)
                # Invalid counts and offsets -> 10
                for param, bad_val in (
                    ("songCount", "abc"),
                    ("songCount", "-1"),
                    ("songCount", ""),
                    ("songCount", "1.5"),
                    ("artistCount", "-5"),
                    ("albumCount", "nope"),
                    ("songOffset", "-1"),
                    ("artistOffset", "x"),
                    ("albumOffset", "-2"),
                ):
                    _assert_error(
                        await _call(
                            client,
                            method,
                            "k-a",
                            fmt=fmt,
                            query="a",
                            **{param: bad_val},
                        ),
                        10,
                        fmt=fmt,
                    )


async def test_query_text_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    secret_query = "super-secret-search-phrase-987654321"
    users = {"k-a": SubsonicUser(id=str(uuid4()), username="alice")}
    app = _make_app(users=users, catalog=_sample_catalog())
    transport = httpx.ASGITransport(app=app)

    with (
        caplog.at_level(logging.DEBUG, logger="apertonodo"),
        caplog.at_level(logging.DEBUG, logger="app"),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await _call(client, "search3", "k-a", query=secret_query)
            await _call(client, "search2", "k-a", query=secret_query)
            await _call(client, "search3", "k-a", query=secret_query, songCount="bad")
            with patch(
                "app.subsonic_search.search_visible",
                new=AsyncMock(side_effect=RuntimeError(f"boom {secret_query}")),
            ):
                resp = await _call(client, "search3", "k-a", query=secret_query)
                _assert_error(resp, 0, fmt="json")

    assert secret_query not in caplog.text
    for record in caplog.records:
        assert secret_query not in record.getMessage()


async def test_postgres_excludes_unreachable_mbid_and_other_users_private_tracks(
    postgres_url: str,
) -> None:
    await apply(postgres_url)
    user_a = uuid4()
    user_b = uuid4()
    open_track_id = uuid4()
    private_b_track_id = uuid4()
    unlisted_mbid = uuid4()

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
            "($2, 'MB Ghost Song', 'Ghost Artist', 200000, 'ghost artist|mb ghost song')",
            open_track_id,
            unlisted_mbid,
        )
        await conn.execute(
            "INSERT INTO mb_recording (mbid, title, length_ms) VALUES ($1, 'MB Ghost Song', 200000)",
            unlisted_mbid,
        )
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'secret|private song', $2, 'Private Song', 'Secret Artist', 150000)",
            user_b,
            private_b_track_id,
        )
    finally:
        await conn.close()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for method, key in (("search3", "searchResult3"), ("search2", "searchResult2")):
            # Full sync for user_a returns only open track
            a_all = _json_body(await _call(client, method, "k-a", query=""))[key]
            assert [s["id"] for s in a_all["song"]] == [track_id(open_track_id)]
            assert [a["name"] for a in a_all["artist"]] == ["Open Artist"]

            # Direct queries for unreachable MBID and Bob's private track return empty
            a_mb = _json_body(await _call(client, method, "k-a", query="Ghost"))[key]
            assert a_mb["artist"] == [] and a_mb["album"] == [] and a_mb["song"] == []

            a_priv = _json_body(await _call(client, method, "k-a", query="Private"))[key]
            assert a_priv["artist"] == [] and a_priv["album"] == [] and a_priv["song"] == []

            # Bob still sees his own private track
            b_priv = _json_body(await _call(client, method, "k-b", query="Private"))[key]
            assert [s["id"] for s in b_priv["song"]] == [track_id(private_b_track_id)]
