"""Tests for W3A-07B: OpenSubsonic favorites, ratings, and scrobble endpoints."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4
from xml.etree import ElementTree

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app import play_reports, subsonic_library
from app.migrate import apply
from app.subsonic import SubsonicUser, install_subsonic
from app.subsonic_library import SUBSONIC_SCROBBLE_NS, register_library_methods
from app.subsonic_models import (
    album_id,
    artist_id,
    deterministic_album_uuid,
    deterministic_artist_uuid,
    track_id,
)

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
    register_library_methods(reg)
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


def _assert_ok(resp: httpx.Response, *, fmt: str = "json") -> Any:
    assert resp.status_code == 200
    if fmt == "json":
        body = resp.json()["subsonic-response"]
        assert body["status"] == "ok", body
        return body
    root = ElementTree.fromstring(resp.content)
    assert root.tag == f"{NS}subsonic-response"
    assert root.attrib["status"] == "ok", ElementTree.tostring(root, encoding="unicode")
    return root


def _assert_error(resp: httpx.Response, code: int, *, fmt: str = "json") -> None:
    assert resp.status_code == 200
    if fmt == "json":
        body = resp.json()["subsonic-response"]
        assert body["status"] == "failed", body
        assert body["error"]["code"] == code, body
    else:
        root = ElementTree.fromstring(resp.content)
        assert root.attrib["status"] == "failed"
        err = root.find(f"{NS}error")
        assert err is not None
        assert err.attrib["code"] == str(code)


async def _seed(postgres_url: str) -> dict[str, Any]:
    await apply(postgres_url)
    owner_id, user_a, user_b = uuid4(), uuid4(), uuid4()
    t1, t2, t3, t_priv_b = uuid4(), uuid4(), uuid4(), uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, favorites, ratings, playlist_items, playlists, listens, "
            "downloads, history_pause, subsonic_scrobbles, users CASCADE"
        )
        await conn.execute(
            "INSERT INTO users (id, username, is_admin, is_active) VALUES "
            "($1, 'owner', true, true), "
            "($2, 'alice', false, true), "
            "($3, 'bob', false, true)",
            owner_id,
            user_a,
            user_b,
        )
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES "
            "('Artist One', true), ('Artist Two', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) VALUES "
            "('artist one', 'song one', 'Artist One', 'Song One', 10), "
            "('artist one', 'song two', 'Artist One', 'Song Two', 9), "
            "('artist two', 'song three', 'Artist Two', 'Song Three', 8)"
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
            "($1, 'Song One', 'Artist One', 120000, 'artist one|song one'), "
            "($2, 'Song Two', 'Artist One', 180000, 'artist one|song two'), "
            "($3, 'Song Three', 'Artist Two', 240000, 'artist two|song three')",
            t1,
            t2,
            t3,
        )
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) VALUES "
            "($1, 'secret|private', $2, 'Private B', 'Secret', 150000)",
            user_b,
            t_priv_b,
        )
    finally:
        await conn.close()

    return {
        "owner_id": owner_id,
        "user_a": user_a,
        "user_b": user_b,
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "t_priv_b": t_priv_b,
        "ar1": artist_id(deterministic_artist_uuid("artist one")),
        "al1": album_id(deterministic_album_uuid("artist one", "")),
        "ar2": artist_id(deterministic_artist_uuid("artist two")),
        "al2": album_id(deterministic_album_uuid("artist two", "")),
        "users": {
            "k-a": SubsonicUser(id=str(user_a), username="alice"),
            "k-b": SubsonicUser(id=str(user_b), username="bob"),
        },
    }


async def _fetch_all(postgres_url: str, sql: str, *args: Any) -> list[dict[str, Any]]:
    conn = await asyncpg.connect(postgres_url)
    try:
        rows = await conn.fetch(sql, *args)
        return [dict(r) for r in rows]
    finally:
        await conn.close()


async def _exec(postgres_url: str, sql: str, *args: Any) -> None:
    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(sql, *args)
    finally:
        await conn.close()


async def test_star_unstar_get_starred_and_isolation(postgres_url: str) -> None:
    s = await _seed(postgres_url)
    app = _make_app(s["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Missing params -> 10
        _assert_error(await _call(client, "star", "k-a"), 10)
        _assert_error(await _call(client, "unstar", "k-a"), 10)
        # Other user's private track -> 70
        _assert_error(
            await _call(client, "star", "k-a", {"id": track_id(s["t_priv_b"])}), 70
        )

        # Star by repeated albumId in XML format and verify all tracks are starred
        _assert_ok(
            await _call(
                client,
                "star",
                "k-a",
                [("albumId", s["al1"]), ("albumId", s["al2"])],
                fmt="xml",
            ),
            fmt="xml",
        )
        # User B also stars t1 to confirm user A's unstar does not affect user B
        _assert_ok(await _call(client, "star", "k-b", {"id": track_id(s["t1"])}))
        # JSON getStarred (non-ID3) & getStarred2 (ID3)
        st1 = _assert_ok(await _call(client, "getStarred", "k-a", fmt="json"))["starred"]
        assert {x["id"] for x in st1["song"]} == {
            track_id(s["t1"]),
            track_id(s["t2"]),
            track_id(s["t3"]),
        }
        assert {x["id"] for x in st1["album"]} == {s["al1"], s["al2"]}
        assert {x["id"] for x in st1["artist"]} == {s["ar1"], s["ar2"]}
        assert "isDir" in st1["album"][0] and "albumCount" not in st1["artist"][0]

        st2 = _assert_ok(await _call(client, "getStarred2", "k-a", fmt="json"))["starred2"]
        assert {x["id"] for x in st2["song"]} == {
            track_id(s["t1"]),
            track_id(s["t2"]),
            track_id(s["t3"]),
        }
        assert "songCount" in st2["album"][0] and "albumCount" in st2["artist"][0]

        # XML format check
        xml1 = _assert_ok(await _call(client, "getStarred", "k-a", fmt="xml"), fmt="xml")
        starred_el = xml1.find(f"{NS}starred")
        assert starred_el is not None
        assert len(starred_el.findall(f"{NS}song")) == 3
        xml2 = _assert_ok(await _call(client, "getStarred2", "k-a", fmt="xml"), fmt="xml")
        starred2_el = xml2.find(f"{NS}starred2")
        assert starred2_el is not None
        assert len(starred2_el.findall(f"{NS}album")) == 2

        # User B sees only own private favorite + own starred t1 (both non-ID3 and ID3)
        expected_b = {track_id(s["t_priv_b"]), track_id(s["t1"])}
        b_st1 = _assert_ok(await _call(client, "getStarred", "k-b"))["starred"]
        assert {x["id"] for x in b_st1["song"]} == expected_b
        b_st2 = _assert_ok(await _call(client, "getStarred2", "k-b"))["starred2"]
        assert {x["id"] for x in b_st2["song"]} == expected_b

        # Unstar by repeated albumId in XML removes all starred tracks of user A only
        _assert_ok(
            await _call(
                client,
                "unstar",
                "k-a",
                [("albumId", s["al1"]), ("albumId", s["al2"])],
                fmt="xml",
            ),
            fmt="xml",
        )
        empty = _assert_ok(await _call(client, "getStarred2", "k-a"))["starred2"]
        assert empty["song"] == [] and empty["album"] == [] and empty["artist"] == []

        # Repeated id: star then unstar
        _assert_ok(
            await _call(
                client,
                "star",
                "k-a",
                [("id", track_id(s["t1"])), ("id", track_id(s["t3"]))],
            )
        )
        by_id = _assert_ok(await _call(client, "getStarred", "k-a"))["starred"]
        assert {x["id"] for x in by_id["song"]} == {track_id(s["t1"]), track_id(s["t3"])}
        _assert_ok(
            await _call(
                client,
                "unstar",
                "k-a",
                [("id", track_id(s["t1"])), ("id", track_id(s["t3"]))],
                fmt="xml",
            ),
            fmt="xml",
        )
        assert _assert_ok(await _call(client, "getStarred", "k-a"))["starred"]["song"] == []

        # Repeated artistId: star then unstar; user B's favorites remain untouched
        _assert_ok(
            await _call(
                client,
                "star",
                "k-a",
                [("artistId", s["ar1"]), ("artistId", s["ar2"])],
            )
        )
        by_ar = _assert_ok(await _call(client, "getStarred2", "k-a"))["starred2"]
        assert {x["id"] for x in by_ar["song"]} == {
            track_id(s["t1"]),
            track_id(s["t2"]),
            track_id(s["t3"]),
        }
        _assert_ok(
            await _call(
                client,
                "unstar",
                "k-a",
                [("artistId", s["ar1"]), ("artistId", s["ar2"])],
            )
        )
        empty = _assert_ok(await _call(client, "getStarred2", "k-a"))["starred2"]
        assert empty["song"] == [] and empty["album"] == [] and empty["artist"] == []

        b_after = _assert_ok(await _call(client, "getStarred2", "k-b"))["starred2"]
        assert {x["id"] for x in b_after["song"]} == expected_b
        b_after1 = _assert_ok(await _call(client, "getStarred", "k-b"))["starred"]
        assert {x["id"] for x in b_after1["song"]} == expected_b


async def test_set_rating_preserves_dislike(postgres_url: str) -> None:
    s = await _seed(postgres_url)
    # Seed a disliked row for user_a on t2
    await _exec(
        postgres_url,
        "INSERT INTO ratings (user_id, canonical_key, track_id, title, artist, duration_ms, stars, disliked) "
        "VALUES ($1, 'artist one|song two', $2, 'Song Two', 'Artist One', 180000, 0, true)",
        s["user_a"],
        s["t2"],
    )

    app = _make_app(s["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Validation errors
        _assert_error(await _call(client, "setRating", "k-a", {"rating": "3"}), 10)
        _assert_error(await _call(client, "setRating", "k-a", {"id": track_id(s["t1"])}), 10)
        _assert_error(
            await _call(client, "setRating", "k-a", {"id": track_id(s["t1"]), "rating": "6"}),
            10,
        )
        _assert_error(
            await _call(client, "setRating", "k-a", {"id": track_id(s["t1"]), "rating": "-1"}),
            10,
        )
        _assert_error(
            await _call(client, "setRating", "k-a", {"id": track_id(s["t1"]), "rating": "abc"}),
            10,
        )
        for bad_rating in ("0_5", "+3"):
            _assert_error(
                await _call(
                    client,
                    "setRating",
                    "k-a",
                    {"id": track_id(s["t1"]), "rating": bad_rating},
                ),
                10,
            )
        _assert_error(
            await _call(
                client, "setRating", "k-a", {"id": track_id(s["t_priv_b"]), "rating": "4"}
            ),
            70,
        )

        # Every rating 1..5 persists accurately on t1, then rating=0 deletes it
        for stars in range(1, 6):
            _assert_ok(
                await _call(
                    client, "setRating", "k-a", {"id": track_id(s["t1"]), "rating": str(stars)}
                )
            )
            rows = await _fetch_all(
                postgres_url,
                "SELECT stars, disliked FROM ratings WHERE user_id = $1 AND canonical_key = 'artist one|song one'",
                s["user_a"],
            )
            assert rows == [{"stars": stars, "disliked": False}]

        _assert_ok(
            await _call(client, "setRating", "k-a", {"id": track_id(s["t1"]), "rating": "0"})
        )
        rows = await _fetch_all(
            postgres_url,
            "SELECT stars, disliked FROM ratings WHERE user_id = $1 AND canonical_key = 'artist one|song one'",
            s["user_a"],
        )
        assert rows == []

        # rating=0 on disliked t2 MUST preserve disliked=true
        _assert_ok(
            await _call(client, "setRating", "k-a", {"id": track_id(s["t2"]), "rating": "0"})
        )
        rows = await _fetch_all(
            postgres_url,
            "SELECT stars, disliked FROM ratings WHERE user_id = $1 AND canonical_key = 'artist one|song two'",
            s["user_a"],
        )
        assert rows == [{"stars": 0, "disliked": True}]

        # Setting rating=4 on disliked t2 overwrites dislike with stars=4
        _assert_ok(
            await _call(client, "setRating", "k-a", {"id": track_id(s["t2"]), "rating": "4"})
        )
        rows = await _fetch_all(
            postgres_url,
            "SELECT stars, disliked FROM ratings WHERE user_id = $1 AND canonical_key = 'artist one|song two'",
            s["user_a"],
        )
        assert rows == [{"stars": 4, "disliked": False}]


async def test_scrobble_validation_and_now_playing(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await _seed(postgres_url)

    def _forbid_report(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("play_reports.report must not be called by scrobble")

    monkeypatch.setattr(play_reports, "report", _forbid_report)

    app = _make_app(s["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        _assert_error(await _call(client, "scrobble", "k-a"), 10)
        _assert_error(
            await _call(
                client,
                "scrobble",
                "k-a",
                [("id", track_id(s["t1"])), ("id", track_id(s["t2"])), ("time", "1700000000000")],
            ),
            10,
        )
        for bad_time in ("not-a-number", "-5", "1_000", "+1000"):
            _assert_error(
                await _call(
                    client,
                    "scrobble",
                    "k-a",
                    [("id", track_id(s["t1"])), ("time", bad_time)],
                ),
                10,
            )
        _assert_error(
            await _call(
                client, "scrobble", "k-a", {"id": track_id(s["t_priv_b"])}
            ),
            70,
        )

        # submission=false (case-insensitive) updates only in-memory now_playing
        _assert_ok(
            await _call(
                client,
                "scrobble",
                "k-a",
                [("id", track_id(s["t1"])), ("submission", "FaLsE")],
            )
        )
        assert app.state.subsonic_now_playing[str(s["user_a"])]["track_id"] == str(s["t1"])
        assert await _fetch_all(postgres_url, "SELECT * FROM listens") == []
        assert await _fetch_all(postgres_url, "SELECT * FROM subsonic_scrobbles") == []


async def test_scrobble_users_dedup_pause_and_history_max(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await _seed(postgres_url)
    assert isinstance(SUBSONIC_SCROBBLE_NS, UUID)

    def _forbid_report(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("play_reports.report must not be called by scrobble")

    monkeypatch.setattr(play_reports, "report", _forbid_report)

    app = _make_app(s["users"], postgres_url)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Two non-owner users scrobble: listens.user_id must match user_a / user_b, NOT owner
        ts1 = 1_700_000_000_123
        ts2 = 1_700_000_000_456
        _assert_ok(
            await _call(
                client,
                "scrobble",
                "k-a",
                [("id", track_id(s["t1"])), ("time", str(ts1))],
            )
        )
        # Repeat same (id, time) -> deduplicated
        _assert_ok(
            await _call(
                client,
                "scrobble",
                "k-a",
                [("id", track_id(s["t1"])), ("time", str(ts1))],
            )
        )
        # Different time (even within same minute) -> recorded as second listen
        _assert_ok(
            await _call(
                client,
                "scrobble",
                "k-a",
                [("id", track_id(s["t1"])), ("time", str(ts2))],
            )
        )
        # User B scrobbles same track and timestamp -> separate user row
        _assert_ok(
            await _call(
                client,
                "scrobble",
                "k-b",
                [("id", track_id(s["t1"])), ("time", str(ts1))],
            )
        )

        listens = await _fetch_all(
            postgres_url,
            "SELECT user_id, canonical_key, played_at FROM listens ORDER BY user_id, played_at",
        )
        owner_rows = [r for r in listens if r["user_id"] == s["owner_id"]]
        a_rows = [r for r in listens if r["user_id"] == s["user_a"]]
        b_rows = [r for r in listens if r["user_id"] == s["user_b"]]
        expected_ts1 = datetime.fromtimestamp(ts1 / 1000, tz=timezone.utc)
        expected_ts2 = datetime.fromtimestamp(ts2 / 1000, tz=timezone.utc)
        assert owner_rows == []
        assert [r["played_at"] for r in a_rows] == [expected_ts1, expected_ts2]
        assert [r["played_at"] for r in b_rows] == [expected_ts1]

        # Positional matching for multiple (id[i], time[i]) in one request
        ts_m1 = 1_700_000_002_111
        ts_m2 = 1_700_000_003_222
        _assert_ok(
            await _call(
                client,
                "scrobble",
                "k-a",
                [
                    ("id", track_id(s["t1"])),
                    ("id", track_id(s["t2"])),
                    ("time", str(ts_m1)),
                    ("time", str(ts_m2)),
                ],
            )
        )
        multi_listens = await _fetch_all(
            postgres_url,
            "SELECT track_id, played_at FROM listens WHERE user_id = $1 AND played_at >= $2 ORDER BY played_at",
            s["user_a"],
            datetime.fromtimestamp(ts_m1 / 1000, tz=timezone.utc),
        )
        assert multi_listens == [
            {"track_id": s["t1"], "played_at": datetime.fromtimestamp(ts_m1 / 1000, tz=timezone.utc)},
            {"track_id": s["t2"], "played_at": datetime.fromtimestamp(ts_m2 / 1000, tz=timezone.utc)},
        ]
        multi_scrobbles = await _fetch_all(
            postgres_url,
            "SELECT track_id, played_at FROM subsonic_scrobbles WHERE user_id = $1 AND played_at >= $2 ORDER BY played_at",
            s["user_a"],
            datetime.fromtimestamp(ts_m1 / 1000, tz=timezone.utc),
        )
        assert multi_scrobbles == multi_listens

        # Deduplication without time within a fixed 60-second window (no minute-boundary flake)
        base_now = datetime.fromtimestamp(1_700_000_040, tz=timezone.utc)

        class _FixedDateTime(datetime):
            current = base_now

            @classmethod
            def now(cls, tz: timezone | None = None) -> datetime:
                return cls.current if tz is None else cls.current.astimezone(tz)

        monkeypatch.setattr(subsonic_library, "datetime", _FixedDateTime)
        _assert_ok(await _call(client, "scrobble", "k-a", {"id": track_id(s["t3"])}))
        _FixedDateTime.current = base_now + timedelta(seconds=5)
        _assert_ok(await _call(client, "scrobble", "k-a", {"id": track_id(s["t3"])}))
        t3_rows = await _fetch_all(
            postgres_url,
            "SELECT played_at FROM listens WHERE user_id = $1 AND canonical_key = 'artist two|song three'",
            s["user_a"],
        )
        assert t3_rows == [{"played_at": base_now}]

        # Active history_pause suppresses writes for user_b only (uses DB now(), not base_now)
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        await _exec(
            postgres_url,
            "INSERT INTO history_pause (user_id, until) VALUES ($1, $2)",
            s["user_b"],
            until,
        )
        _assert_ok(await _call(client, "scrobble", "k-b", {"id": track_id(s["t3"])}))
        b_t3 = await _fetch_all(
            postgres_url,
            "SELECT * FROM listens WHERE user_id = $1 AND canonical_key = 'artist two|song three'",
            s["user_b"],
        )
        assert b_t3 == []
        b_scrobbles = await _fetch_all(
            postgres_url,
            "SELECT * FROM subsonic_scrobbles WHERE user_id = $1",
            s["user_b"],
        )
        assert len(b_scrobbles) == 1

        # HISTORY_MAX cap is enforced under both sequential and concurrent scrobbles
        monkeypatch.setattr(subsonic_library, "HISTORY_MAX", 2)
        _assert_ok(
            await _call(
                client,
                "scrobble",
                "k-a",
                [("id", track_id(s["t3"])), ("time", str(1_700_000_010_000))],
            )
        )
        a_capped = await _fetch_all(
            postgres_url,
            "SELECT user_id, canonical_key FROM listens WHERE user_id = $1",
            s["user_a"],
        )
        assert len(a_capped) == 2

        orig_resolve = subsonic_library.resolve_visible_tracks_batch
        barrier = asyncio.Barrier(2)

        async def _sync_resolve(*args: Any, **kwargs: Any) -> Any:
            res = await orig_resolve(*args, **kwargs)
            await barrier.wait()
            return res

        monkeypatch.setattr(subsonic_library, "resolve_visible_tracks_batch", _sync_resolve)
        ts_c1 = 1_700_000_100_000
        ts_c2 = 1_700_000_200_000
        r1, r2 = await asyncio.gather(
            _call(client, "scrobble", "k-a", [("id", track_id(s["t1"])), ("time", str(ts_c1))]),
            _call(client, "scrobble", "k-a", [("id", track_id(s["t2"])), ("time", str(ts_c2))]),
        )
        _assert_ok(r1)
        _assert_ok(r2)
        a_conc = await _fetch_all(
            postgres_url,
            "SELECT played_at FROM listens WHERE user_id = $1 ORDER BY played_at",
            s["user_a"],
        )
        assert a_conc == [
            {"played_at": datetime.fromtimestamp(ts_c1 / 1000, tz=timezone.utc)},
            {"played_at": datetime.fromtimestamp(ts_c2 / 1000, tz=timezone.utc)},
        ]
