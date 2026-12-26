"""Tests for W3A-07A: OpenSubsonic playlist endpoints."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4
from xml.etree import ElementTree

import asyncpg
import httpx
from fastapi import FastAPI

from app.migrate import apply
from app.subsonic import SubsonicUser, install_subsonic
from app.subsonic_models import album_id, parse_album_id, track_id
from app.subsonic_playlists import register_playlist_methods
from app.subsonic_tracks import get_visible_album

NS = "{http://subsonic.org/restapi}"


class _MapAuth:
    def __init__(self, users: dict[str, SubsonicUser]) -> None:
        self._users = users

    async def by_password(self, username: str, password: str) -> SubsonicUser | None:
        return None

    async def by_api_key(self, api_key: str) -> SubsonicUser | None:
        return self._users.get(api_key)


def _make_app(users: dict[str, SubsonicUser], database_url: str) -> FastAPI:
    app = FastAPI()
    reg = install_subsonic(
        app,
        auth=_MapAuth(users),
        server_version="0.9.0",
        database_url=database_url,
    )
    register_playlist_methods(reg)
    return app


async def _call(
    client: httpx.AsyncClient,
    method: str,
    api_key: str,
    params: list[tuple[str, str]] | dict[str, str] | None = None,
    *,
    fmt: str = "json",
    post: bool = False,
) -> httpx.Response:
    items: list[tuple[str, str]] = [("apiKey", api_key), ("f", fmt)]
    if isinstance(params, dict):
        items.extend(params.items())
    elif params is not None:
        items.extend(params)
    if post:
        return await client.post(
            f"/rest/{method}",
            content=urlencode(items).encode("utf-8"),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    return await client.get(f"/rest/{method}", params=items)


def _json_body(resp: httpx.Response) -> dict[str, Any]:
    assert resp.status_code == 200
    return resp.json()["subsonic-response"]


def _xml_root(resp: httpx.Response) -> ElementTree.Element:
    assert resp.status_code == 200
    assert "xml" in resp.headers["content-type"]
    root = ElementTree.fromstring(resp.content)
    assert root.tag == f"{NS}subsonic-response"
    return root


def _assert_ok(resp: httpx.Response, *, fmt: str) -> Any:
    if fmt == "json":
        body = _json_body(resp)
        assert body["status"] == "ok", body
        return body
    root = _xml_root(resp)
    assert root.attrib["status"] == "ok", ElementTree.tostring(root, encoding="unicode")
    return root


def _assert_error(resp: httpx.Response, code: int, *, fmt: str) -> None:
    if fmt == "json":
        body = _json_body(resp)
        assert body["status"] == "failed", body
        assert body["error"]["code"] == code, body
    else:
        root = _xml_root(resp)
        assert root.attrib["status"] == "failed"
        err = root.find(f"{NS}error")
        assert err is not None
        assert err.attrib["code"] == str(code)


async def _seed(postgres_url: str) -> dict[str, Any]:
    await apply(postgres_url)
    user_a = uuid4()
    user_b = uuid4()
    t1, t2, t3, t4, t1_alias, t_priv_b = (uuid4() for _ in range(6))

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, favorites, ratings, playlist_items, playlists, listens, downloads CASCADE"
        )
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES ('Artist One', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) VALUES "
            "('artist one', 'song one', 'Artist One', 'Song One', 10), "
            "('artist one', 'song two', 'Artist One', 'Song Two', 9), "
            "('artist one', 'song three', 'Artist One', 'Song Three', 8), "
            "('artist one', 'song four', 'Artist One', 'Song Four', 7)"
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
            "($1, 'Song One', 'Artist One', 120000, 'artist one|song one'), "
            "($2, 'Song Two', 'Artist One', 180000, 'artist one|song two'), "
            "($3, 'Song Three', 'Artist One', 240000, 'artist one|song three'), "
            "($4, 'Song Four', 'Artist One', 300000, 'artist one|song four')",
            t1,
            t2,
            t3,
            t4,
        )
        # Alias track UUID in user_a's favorites pointing to the same canonical_key as t1
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) VALUES "
            "($1, 'artist one|song one', $2, 'Song One', 'Artist One', 120000), "
            "($3, 'secret|private', $4, 'Private B', 'Secret', 150000)",
            user_a,
            t1_alias,
            user_b,
            t_priv_b,
        )
    finally:
        await conn.close()

    return {
        "user_a": user_a,
        "user_b": user_b,
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "t4": t4,
        "t1_alias": t1_alias,
        "t_priv_b": t_priv_b,
        "users": {
            "k-a": SubsonicUser(id=str(user_a), username="alice"),
            "k-b": SubsonicUser(id=str(user_b), username="bob"),
        },
    }


async def _fetch_items(postgres_url: str, playlist_id: str) -> list[dict[str, Any]]:
    conn = await asyncpg.connect(postgres_url)
    try:
        rows = await conn.fetch(
            "SELECT canonical_key, position, track_id, title, artist, duration_ms, missing "
            "FROM playlist_items WHERE playlist_id = $1 ORDER BY position ASC",
            UUID(playlist_id),
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


async def _fetch_playlist_name(postgres_url: str, playlist_id: str) -> str | None:
    conn = await asyncpg.connect(postgres_url)
    try:
        return await conn.fetchval(
            "SELECT name FROM playlists WHERE id = $1", UUID(playlist_id)
        )
    finally:
        await conn.close()


async def test_crud_json_xml_dedup_and_isolation(postgres_url: str) -> None:
    data = await _seed(postgres_url)
    app = _make_app(data["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Missing required parameters -> 10 (including explicit empty/blank playlistId)
        for fmt in ("json", "xml"):
            _assert_error(await _call(client, "createPlaylist", "k-a", {}, fmt=fmt), 10, fmt=fmt)
            _assert_error(
                await _call(client, "createPlaylist", "k-a", {"name": "   "}, fmt=fmt), 10, fmt=fmt
            )
            _assert_error(
                await _call(
                    client, "createPlaylist", "k-a", {"playlistId": "", "name": "Roadtrip"}, fmt=fmt
                ),
                10,
                fmt=fmt,
            )
            _assert_error(
                await _call(
                    client,
                    "createPlaylist",
                    "k-a",
                    {"playlistId": "   ", "name": "Roadtrip"},
                    fmt=fmt,
                ),
                10,
                fmt=fmt,
            )
            _assert_error(await _call(client, "getPlaylist", "k-a", {}, fmt=fmt), 10, fmt=fmt)
            _assert_error(await _call(client, "updatePlaylist", "k-a", {}, fmt=fmt), 10, fmt=fmt)
            _assert_error(await _call(client, "deletePlaylist", "k-a", {}, fmt=fmt), 10, fmt=fmt)
        empty_list = _assert_ok(await _call(client, "getPlaylists", "k-a", fmt="json"), fmt="json")
        assert empty_list["playlists"]["playlist"] == []

        # Create playlist with duplicates + canonical alias -> deduplicated preserving order
        create_params = [
            ("name", "Roadtrip"),
            ("songId", track_id(data["t1"])),
            ("songId", track_id(data["t2"])),
            ("songId", track_id(data["t1"])),
            ("songId", track_id(data["t1_alias"])),
            ("songId", track_id(data["t3"])),
        ]
        created = _assert_ok(
            await _call(client, "createPlaylist", "k-a", create_params, fmt="json", post=True),
            fmt="json",
        )["playlist"]
        pl_id = created["id"]
        assert created["name"] == "Roadtrip"
        assert created["owner"] == "alice"
        assert created["songCount"] == 3
        assert created["duration"] == 540
        assert [e["title"] for e in created["entry"]] == ["Song One", "Song Two", "Song Three"]

        # getPlaylists JSON + XML
        pls_json = _assert_ok(await _call(client, "getPlaylists", "k-a", fmt="json"), fmt="json")
        assert len(pls_json["playlists"]["playlist"]) == 1
        assert pls_json["playlists"]["playlist"][0]["id"] == pl_id
        assert pls_json["playlists"]["playlist"][0]["songCount"] == 3

        pls_xml = _assert_ok(await _call(client, "getPlaylists", "k-a", fmt="xml"), fmt="xml")
        xml_pls = pls_xml.findall(f"{NS}playlists/{NS}playlist")
        assert len(xml_pls) == 1
        assert xml_pls[0].attrib["id"] == pl_id
        assert xml_pls[0].attrib["songCount"] == "3"

        # getPlaylist JSON + XML
        pl_json = _assert_ok(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="json"), fmt="json"
        )["playlist"]
        assert [e["title"] for e in pl_json["entry"]] == ["Song One", "Song Two", "Song Three"]

        pl_xml = _assert_ok(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="xml"), fmt="xml"
        )
        xml_pl = pl_xml.find(f"{NS}playlist")
        assert xml_pl is not None
        assert [e.attrib["title"] for e in xml_pl.findall(f"{NS}entry")] == [
            "Song One",
            "Song Two",
            "Song Three",
        ]

        # Isolation: user_b cannot see, read, overwrite, update, or delete user_a's playlist
        b_list = _assert_ok(await _call(client, "getPlaylists", "k-b", fmt="json"), fmt="json")
        assert b_list["playlists"]["playlist"] == []
        for fmt in ("json", "xml"):
            _assert_error(
                await _call(client, "getPlaylist", "k-b", {"id": pl_id}, fmt=fmt), 70, fmt=fmt
            )
            _assert_error(
                await _call(
                    client,
                    "createPlaylist",
                    "k-b",
                    [("playlistId", pl_id), ("songId", track_id(data["t1"]))],
                    fmt=fmt,
                ),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(
                    client, "updatePlaylist", "k-b", {"playlistId": pl_id, "name": "Hijack"}, fmt=fmt
                ),
                70,
                fmt=fmt,
            )
            _assert_error(
                await _call(client, "deletePlaylist", "k-b", {"id": pl_id}, fmt=fmt), 70, fmt=fmt
            )
        # user_a cannot add user_b's private track
        _assert_error(
            await _call(
                client,
                "createPlaylist",
                "k-a",
                [("name", "Steal"), ("songId", track_id(data["t_priv_b"]))],
                fmt="json",
            ),
            70,
            fmt="json",
        )

        # createPlaylist with playlistId overwrites existing playlist tracks (XML response + DB check)
        overwrite_xml = _assert_ok(
            await _call(
                client,
                "createPlaylist",
                "k-a",
                [
                    ("playlistId", pl_id),
                    ("songId", track_id(data["t4"])),
                    ("songId", track_id(data["t4"])),
                ],
                fmt="xml",
            ),
            fmt="xml",
        )
        ow_el = overwrite_xml.find(f"{NS}playlist")
        assert ow_el is not None
        assert ow_el.attrib["name"] == "Roadtrip"
        assert [e.attrib["title"] for e in ow_el.findall(f"{NS}entry")] == ["Song Four"]
        # Verify overwrite actually persisted in DB and via getPlaylist
        ow_rows = await _fetch_items(postgres_url, pl_id)
        assert [(r["position"], r["title"]) for r in ow_rows] == [(0, "Song Four")]
        ow_get = _assert_ok(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="json"), fmt="json"
        )["playlist"]
        assert ow_get["songCount"] == 1
        assert [e["title"] for e in ow_get["entry"]] == ["Song Four"]

        # deletePlaylist XML -> gone
        _assert_ok(await _call(client, "deletePlaylist", "k-a", {"id": pl_id}, fmt="xml"), fmt="xml")
        _assert_error(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="json"), 70, fmt="json"
        )
        _assert_error(
            await _call(client, "deletePlaylist", "k-a", {"id": pl_id}, fmt="json"), 70, fmt="json"
        )

        # Complete XML create + JSON overwrite + XML update + JSON delete parity
        xml_created = _assert_ok(
            await _call(
                client,
                "createPlaylist",
                "k-a",
                [("name", "XmlList"), ("songId", track_id(data["t1"]))],
                fmt="xml",
            ),
            fmt="xml",
        )
        xml_pl_el = xml_created.find(f"{NS}playlist")
        assert xml_pl_el is not None
        pl2_id = xml_pl_el.attrib["id"]
        assert xml_pl_el.attrib["name"] == "XmlList"

        ow_json = _assert_ok(
            await _call(
                client,
                "createPlaylist",
                "k-a",
                [("playlistId", pl2_id), ("songId", track_id(data["t2"]))],
                fmt="json",
            ),
            fmt="json",
        )["playlist"]
        assert [e["title"] for e in ow_json["entry"]] == ["Song Two"]
        assert [(r["position"], r["title"]) for r in await _fetch_items(postgres_url, pl2_id)] == [
            (0, "Song Two")
        ]

        _assert_ok(
            await _call(
                client,
                "updatePlaylist",
                "k-a",
                [("playlistId", pl2_id), ("name", "XmlRenamed"), ("songIdToAdd", track_id(data["t3"]))],
                fmt="xml",
            ),
            fmt="xml",
        )
        assert await _fetch_playlist_name(postgres_url, pl2_id) == "XmlRenamed"
        assert [(r["position"], r["title"]) for r in await _fetch_items(postgres_url, pl2_id)] == [
            (0, "Song Two"),
            (1, "Song Three"),
        ]

        _assert_ok(
            await _call(client, "deletePlaylist", "k-a", {"id": pl2_id}, fmt="json"), fmt="json"
        )
        _assert_error(
            await _call(client, "getPlaylist", "k-a", {"id": pl2_id}, fmt="xml"), 70, fmt="xml"
        )


async def test_update_playlist_indices_rollback_and_add(postgres_url: str) -> None:
    data = await _seed(postgres_url)
    app = _make_app(data["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pl_id = _assert_ok(
            await _call(
                client,
                "createPlaylist",
                "k-a",
                [
                    ("name", "Original"),
                    ("songId", track_id(data["t1"])),
                    ("songId", track_id(data["t2"])),
                    ("songId", track_id(data["t3"])),
                ],
            ),
            fmt="json",
        )["playlist"]["id"]

        before_items = await _fetch_items(postgres_url, pl_id)

        # Out-of-bounds (99, -1) and non-numeric indices -> code 10 and atomic rollback
        for bad_idx in ("99", "-1", "abc"):
            for fmt in ("json", "xml"):
                _assert_error(
                    await _call(
                        client,
                        "updatePlaylist",
                        "k-a",
                        [
                            ("playlistId", pl_id),
                            ("name", "ShouldRollback"),
                            ("songIndexToRemove", "0"),
                            ("songIndexToRemove", bad_idx),
                            ("songIdToAdd", track_id(data["t4"])),
                        ],
                        fmt=fmt,
                    ),
                    10,
                    fmt=fmt,
                )
            assert await _fetch_playlist_name(postgres_url, pl_id) == "Original"
            assert await _fetch_items(postgres_url, pl_id) == before_items

        # Out-of-bounds index combined with unavailable track ID -> code 10 (not 70) and rollback
        for fmt in ("json", "xml"):
            _assert_error(
                await _call(
                    client,
                    "updatePlaylist",
                    "k-a",
                    [
                        ("playlistId", pl_id),
                        ("name", "ShouldRollback"),
                        ("songIndexToRemove", "99"),
                        ("songIdToAdd", track_id(data["t_priv_b"])),
                    ],
                    fmt=fmt,
                ),
                10,
                fmt=fmt,
            )
            assert await _fetch_playlist_name(postgres_url, pl_id) == "Original"
            assert await _fetch_items(postgres_url, pl_id) == before_items

        # Multiple + duplicate indices removed relative to original snapshot + add + dedup
        # Original: [t1 (0), t2 (1), t3 (2)]
        # Remove {0, 1} (with dup 1), keep [t3], add [t4, t3 (dup skipped), t1 (re-added), t4 (dup)]
        _assert_ok(
            await _call(
                client,
                "updatePlaylist",
                "k-a",
                [
                    ("playlistId", pl_id),
                    ("name", "Updated"),
                    ("songIndexToRemove", "1"),
                    ("songIndexToRemove", "1"),
                    ("songIndexToRemove", "0"),
                    ("songIdToAdd", track_id(data["t4"])),
                    ("songIdToAdd", track_id(data["t3"])),
                    ("songIdToAdd", track_id(data["t1"])),
                    ("songIdToAdd", track_id(data["t4"])),
                ],
                fmt="json",
                post=True,
            ),
            fmt="json",
        )
        assert await _fetch_playlist_name(postgres_url, pl_id) == "Updated"
        after_items = await _fetch_items(postgres_url, pl_id)
        assert [row["title"] for row in after_items] == ["Song Three", "Song Four", "Song One"]
        assert [row["position"] for row in after_items] == [0, 1, 2]

        # Successful updatePlaylist in XML as well
        _assert_ok(
            await _call(
                client,
                "updatePlaylist",
                "k-a",
                [
                    ("playlistId", pl_id),
                    ("name", "UpdatedXml"),
                    ("songIndexToRemove", "1"),
                    ("songIdToAdd", track_id(data["t2"])),
                ],
                fmt="xml",
                post=True,
            ),
            fmt="xml",
        )
        assert await _fetch_playlist_name(postgres_url, pl_id) == "UpdatedXml"
        after_xml_items = await _fetch_items(postgres_url, pl_id)
        assert [row["title"] for row in after_xml_items] == ["Song Three", "Song One", "Song Two"]
        assert [row["position"] for row in after_xml_items] == [0, 1, 2]


async def test_missing_imported_row_in_get_and_update(postgres_url: str) -> None:
    data = await _seed(postgres_url)
    app = _make_app(data["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)
    missing_track_id = uuid4()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pl_id = _assert_ok(
            await _call(
                client,
                "createPlaylist",
                "k-a",
                [
                    ("name", "Imported"),
                    ("songId", track_id(data["t1"])),
                    ("songId", track_id(data["t2"])),
                ],
            ),
            fmt="json",
        )["playlist"]["id"]

        # Inject missing=true rows: empty artist at position 1, empty title+artist at position 3
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute(
                "UPDATE playlist_items SET position = 2 WHERE playlist_id = $1 AND position = 1",
                UUID(pl_id),
            )
            await conn.execute(
                "INSERT INTO playlist_items "
                "(playlist_id, canonical_key, position, track_id, title, artist, duration_ms, artwork_url, missing) "
                "VALUES ($1, 'ghost artist|lost song', 1, $2, 'Lost Song', '', 210000, '', true), "
                "($1, 'ghost artist|untitled', 3, $3, '', '', 60000, '', true)",
                UUID(pl_id),
                missing_track_id,
                uuid4(),
            )
        finally:
            await conn.close()

        # getPlaylist JSON + XML serializes missing=true rows with exact saved metadata (no fallback substitution)
        pl_json = _assert_ok(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="json"), fmt="json"
        )["playlist"]
        assert pl_json["songCount"] == 4
        assert pl_json["duration"] == 570
        assert [(e["title"], e["artist"], e["duration"]) for e in pl_json["entry"]] == [
            ("Song One", "Artist One", 120),
            ("Lost Song", "", 210),
            ("Song Two", "Artist One", 180),
            ("", "", 60),
        ]

        pl_xml = _assert_ok(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="xml"), fmt="xml"
        )
        xml_entries = pl_xml.findall(f"{NS}playlist/{NS}entry")
        assert [(e.attrib["title"], e.attrib["artist"], e.attrib["duration"]) for e in xml_entries] == [
            ("Song One", "Artist One", "120"),
            ("Lost Song", "", "210"),
            ("Song Two", "Artist One", "180"),
            ("", "", "60"),
        ]

        # updatePlaylist removes index 2 (Song Two after missing row at 1) and adds Song Three
        _assert_ok(
            await _call(
                client,
                "updatePlaylist",
                "k-a",
                [
                    ("playlistId", pl_id),
                    ("songIndexToRemove", "2"),
                    ("songIdToAdd", track_id(data["t3"])),
                ],
                fmt="json",
            ),
            fmt="json",
        )
        rows = await _fetch_items(postgres_url, pl_id)
        assert [(r["position"], r["title"], r["artist"], r["missing"]) for r in rows] == [
            (0, "Song One", "Artist One", False),
            (1, "Lost Song", "", True),
            (2, "", "", True),
            (3, "Song Three", "Artist One", False),
        ]

        # Removing index 1 deletes the missing=true row itself (not Song Three)
        _assert_ok(
            await _call(
                client,
                "updatePlaylist",
                "k-a",
                [("playlistId", pl_id), ("songIndexToRemove", "1")],
                fmt="xml",
            ),
            fmt="xml",
        )
        rows_after = await _fetch_items(postgres_url, pl_id)
        assert [(r["position"], r["title"], r["missing"]) for r in rows_after] == [
            (0, "Song One", False),
            (1, "", True),
            (2, "Song Three", False),
        ]


async def test_get_playlist_returns_real_album_and_cover_and_batches_adds(
    postgres_url: str,
    monkeypatch: Any,
) -> None:
    import app.subsonic_playlists as sp_mod
    from app.subsonic import SubsonicContext

    data = await _seed(postgres_url)
    rg_id = uuid4()
    rel_id = uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE mb_track, mb_medium, mb_release, mb_release_group CASCADE"
        )
        await conn.execute(
            "UPDATE tracks SET artwork_url = 'https://img.example/song-one.jpg' WHERE id = $1",
            data["t1"],
        )
        await conn.execute(
            "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) "
            "VALUES ($1, 'Real Album', 'Album', '2021-04-05')",
            rg_id,
        )
        await conn.execute(
            "INSERT INTO mb_release (mbid, group_mbid, title, status, date) "
            "VALUES ($1, $2, 'Real Album', 'Official', '2021-04-05')",
            rel_id,
            rg_id,
        )
        await conn.execute(
            "INSERT INTO mb_medium (id, release_mbid, position) VALUES (10, $1, 1)",
            rel_id,
        )
        await conn.execute(
            "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) "
            "VALUES ($1, 10, $2, 1, 'Song One', 120000)",
            uuid4(),
            data["t1"],
        )
    finally:
        await conn.close()

    app = _make_app(data["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pl_id = _assert_ok(
            await _call(
                client,
                "createPlaylist",
                "k-a",
                [("name", "WithAlbum"), ("songId", track_id(data["t1"]))],
            ),
            fmt="json",
        )["playlist"]["id"]

        pl = _assert_ok(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="json"),
            fmt="json",
        )["playlist"]
        entry = pl["entry"][0]
        assert entry["album"] == "Real Album"
        assert entry["albumId"] == album_id(rg_id)
        assert entry["coverArt"] == album_id(rg_id)

        # Verify get_visible_album finds the album using the albumId returned by getPlaylist
        ctx = SubsonicContext(
            app=app,
            request=None,  # type: ignore[arg-type]
            database_url=postgres_url,
            multi_params={},
            playback=None,
        )
        parsed_alb = parse_album_id(entry["albumId"])
        assert parsed_alb is not None and parsed_alb == rg_id
        album_res = await get_visible_album(ctx, data["user_a"], parsed_alb)
        assert album_res is not None
        assert album_res[0].id == rg_id
        assert album_res[0].cover_art == album_id(rg_id)

        # Adding multiple songIdToAdd resolves them in a single resolve_visible_tracks_batch call
        seen_calls: list[list[str]] = []
        real_batch = sp_mod.resolve_visible_tracks_batch

        async def _spy_batch(
            ctx: Any,
            user_id: UUID,
            raw_ids: Any,
            *args: Any,
            **kwargs: Any,
        ) -> dict[str, Any]:
            seen_calls.append(list(raw_ids))
            return await real_batch(ctx, user_id, raw_ids, *args, **kwargs)

        monkeypatch.setattr(sp_mod, "resolve_visible_tracks_batch", _spy_batch)
        expected_added = [track_id(data["t2"]), track_id(data["t3"]), track_id(data["t4"])]
        _assert_ok(
            await _call(
                client,
                "updatePlaylist",
                "k-a",
                [
                    ("playlistId", pl_id),
                    ("songIdToAdd", expected_added[0]),
                    ("songIdToAdd", expected_added[1]),
                    ("songIdToAdd", expected_added[2]),
                ],
                fmt="json",
                post=True,
            ),
            fmt="json",
        )
        assert seen_calls == [expected_added]

        pl_after = _assert_ok(
            await _call(client, "getPlaylist", "k-a", {"id": pl_id}, fmt="json"),
            fmt="json",
        )["playlist"]
        assert pl_after["songCount"] == 4
        assert [e["id"] for e in pl_after["entry"]] == [
            track_id(data["t1"]),
            *expected_added,
        ]
