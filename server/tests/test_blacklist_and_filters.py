"""Tests for W3C-04: local dislike blacklist and library filters/sorting."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import library as library_mod
from app import ratings as ratings_mod
from app.canonical import canonical_key
from app.main import create_app
from app.migrate import apply
from app.ratings import install_ratings
from app.store import persist_tracks
from app.subsonic import SubsonicContext
from app.subsonic_tracks import _RANDOM_TRACKS_SQL, list_random_visible_tracks

ROOT = Path(__file__).resolve().parents[2]
CATALOG = json.loads((ROOT / "contracts" / "fixtures" / "catalog.json").read_text())[
    "tracks"
]

# Deterministic songs chosen to exercise title_asc, artist_asc, and canonical_key tie-breakers.
T_ALPHA_B = str(uuid.uuid4())
T_ALPHA_A = str(uuid.uuid4())
T_BETA_Z = str(uuid.uuid4())
T_BETA_M = str(uuid.uuid4())
T_GAMMA_A = str(uuid.uuid4())


def _song(track_id: str, title: str, artist: str) -> dict[str, Any]:
    return {
        "id": track_id,
        "title": title,
        "artist": artist,
        "duration_ms": 180_000,
        "artwork_url": "",
    }


SONGS = [
    _song(T_ALPHA_B, "Alpha", "Boreal"),
    _song(T_ALPHA_A, "alpha", "Aether"),
    _song(T_BETA_Z, "Beta", "Zephyr"),
    _song(T_BETA_M, "Gamma", "Aether"),
    _song(T_GAMMA_A, "Delta", "boreal"),
]


def _ctx(
    *,
    database_url: str | None = None,
    catalog: list[dict[str, Any]] | None = None,
    fixture_disliked: dict[str, set[str]] | None = None,
) -> SubsonicContext:
    state = SimpleNamespace(
        catalog=catalog or [],
        fixture_tracks={},
        fixture_disliked=fixture_disliked or {},
    )
    app = SimpleNamespace(state=state)
    return SubsonicContext(
        app=app,  # type: ignore[arg-type]
        request=SimpleNamespace(),  # type: ignore[arg-type]
        database_url=database_url,
        multi_params={},
        playback=None,
    )


def _app(url: str | None) -> FastAPI:
    app = create_app(database_url=url, catalog=CATALOG)
    install_ratings(app, database_url=url)
    return app


def _prepare(url: str) -> None:
    async def run() -> None:
        await apply(url)
        conn = await asyncpg.connect(url)
        try:
            await conn.execute("TRUNCATE favorites, ratings, listens")
            await conn.execute(
                "DELETE FROM tracks WHERE id = ANY($1::uuid[])",
                [s["id"] for s in SONGS],
            )
        finally:
            await conn.close()
        await persist_tracks(url, SONGS)

    asyncio.run(run())


async def _seed_favorites(
    url: str,
    user_id: uuid.UUID,
    ordered_songs: list[dict[str, Any]],
    *,
    timestamps: dict[str, datetime] | None = None,
) -> None:
    base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    conn = await asyncpg.connect(url)
    try:
        for idx, song in enumerate(ordered_songs):
            added_at = (
                timestamps[song["id"]]
                if timestamps and song["id"] in timestamps
                else base + timedelta(minutes=idx)
            )
            await conn.execute(
                """
                INSERT INTO favorites
                    (user_id, canonical_key, track_id, title, artist, duration_ms, added_at)
                VALUES ($1, $2, $3::uuid, $4, $5, $6, $7)
                """,
                user_id,
                canonical_key(song["artist"], song["title"]),
                song["id"],
                song["title"],
                song["artist"],
                song["duration_ms"],
                added_at,
            )
    finally:
        await conn.close()


async def _seed_rating(
    url: str,
    user_id: uuid.UUID,
    song: dict[str, Any],
    *,
    stars: int = 0,
    disliked: bool = False,
    rated_at: datetime | None = None,
) -> None:
    ts = rated_at or datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(
            """
            INSERT INTO ratings
                (user_id, canonical_key, track_id, title, artist, duration_ms, stars, disliked, rated_at)
            VALUES ($1, $2, $3::uuid, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (user_id, canonical_key) DO UPDATE
            SET stars = EXCLUDED.stars,
                disliked = EXCLUDED.disliked,
                rated_at = EXCLUDED.rated_at
            """,
            user_id,
            canonical_key(song["artist"], song["title"]),
            song["id"],
            song["title"],
            song["artist"],
            song["duration_ms"],
            stars,
            disliked,
            ts,
        )
    finally:
        await conn.close()


def _ids(payload: dict[str, Any]) -> list[str]:
    return [t["id"] for t in payload["tracks"]]


def test_static_order_maps_and_random_sql_predicate() -> None:
    assert set(library_mod._FAVORITES_ORDER_BY) == {
        "added_desc",
        "added_asc",
        "title_asc",
        "artist_asc",
    }
    for sql_order in library_mod._FAVORITES_ORDER_BY.values():
        assert sql_order.endswith("f.canonical_key ASC")

    assert set(ratings_mod._RATINGS_ORDER_BY) == {
        "rated_desc",
        "stars_desc",
        "title_asc",
        "artist_asc",
    }
    for sql_order in ratings_mod._RATINGS_ORDER_BY.values():
        assert sql_order.endswith("canonical_key ASC")

    lower_sql = _RANDOM_TRACKS_SQL.lower()
    not_exists_pos = lower_sql.index("not exists")
    order_pos = lower_sql.index("order by random()")
    limit_pos = lower_sql.index("limit $5::integer")
    assert not_exists_pos < order_pos < limit_pos
    predicate = lower_sql[not_exists_pos:order_pos]
    assert "from ratings r" in predicate
    assert "r.user_id = $1::uuid" in predicate
    assert "r.canonical_key = e.canonical_key" in predicate
    assert "r.disliked" in predicate


@pytest.mark.parametrize(
    ("params", "expected_arg_count", "expect_not_exists", "expect_exists"),
    [
        ({}, 1, False, False),
        ({"exclude_disliked": "true"}, 1, True, False),
        ({"min_stars": 4}, 2, False, True),
        ({"exclude_disliked": "true", "min_stars": 4, "sort": "artist_asc"}, 2, True, True),
    ],
)
def test_favorites_sql_parameter_numbering(
    monkeypatch: pytest.MonkeyPatch,
    params: dict[str, Any],
    expected_arg_count: int,
    expect_not_exists: bool,
    expect_exists: bool,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeConn:
        async def fetch(self, query: str, *args: Any) -> list[Any]:
            captured["query"] = query
            captured["args"] = args
            return []

        async def close(self) -> None:
            return None

    app = _app(None)
    fake_library = app.state.library

    async def _fake_open(_request: Any) -> tuple[Any, Any]:
        return fake_library, _FakeConn()

    monkeypatch.setattr(library_mod, "_open", _fake_open)
    client = TestClient(app)
    resp = client.get("/v1/favorites", params=params)
    assert resp.status_code == 200
    assert resp.json() == {"tracks": []}
    assert len(captured["args"]) == expected_arg_count

    query = captured["query"]
    assert ("NOT EXISTS (" in query) is expect_not_exists
    assert ("EXISTS (" in query.replace("NOT EXISTS (", "")) is expect_exists
    if expected_arg_count == 2:
        assert "$1" in query
        assert "$2" in query
        assert captured["args"][1] == 4
    else:
        assert "$1" in query
        assert "$2" not in query


def test_favorites_filters_sorting_and_user_isolation(
    postgres_url: str,
    test_principal: dict[str, Any],
) -> None:
    _prepare(postgres_url)
    user_a = uuid.UUID(str(test_principal["id"]))
    user_b = uuid.uuid4()
    by_id = {s["id"]: s for s in SONGS}

    # Tie T_BETA_Z ("zephyr|beta", inserted first) and T_BETA_M ("aether|gamma", inserted second)
    # on added_at so both added_desc and added_asc exercise canonical_key ASC tie-breaking.
    tied_added_at = datetime(2026, 1, 1, 12, 2, tzinfo=UTC)
    asyncio.run(
        _seed_favorites(
            postgres_url,
            user_a,
            SONGS,
            timestamps={T_BETA_Z: tied_added_at, T_BETA_M: tied_added_at},
        )
    )
    # User A dislikes T_ALPHA_B, gives 5 stars to T_BETA_M, 4 to T_ALPHA_A, 3 to T_GAMMA_A.
    asyncio.run(_seed_rating(postgres_url, user_a, by_id[T_ALPHA_B], disliked=True))
    asyncio.run(_seed_rating(postgres_url, user_a, by_id[T_BETA_M], stars=5))
    asyncio.run(_seed_rating(postgres_url, user_a, by_id[T_ALPHA_A], stars=4))
    asyncio.run(_seed_rating(postgres_url, user_a, by_id[T_GAMMA_A], stars=3))
    # User B dislikes T_BETA_M: must NOT affect User A.
    asyncio.run(_seed_rating(postgres_url, user_b, by_id[T_BETA_M], disliked=True))

    client = TestClient(_app(postgres_url))

    # Default and explicit added_desc preserve added_at DESC, canonical_key ASC.
    expected_added_desc = [
        T_GAMMA_A,
        T_BETA_M,
        T_BETA_Z,
        T_ALPHA_A,
        T_ALPHA_B,
    ]
    assert _ids(client.get("/v1/favorites").json()) == expected_added_desc
    assert (
        _ids(client.get("/v1/favorites", params={"sort": "added_desc"}).json())
        == expected_added_desc
    )
    # added_asc breaks the tied added_at by canonical_key ASC: T_BETA_M before T_BETA_Z.
    assert _ids(client.get("/v1/favorites", params={"sort": "added_asc"}).json()) == [
        T_ALPHA_B,
        T_ALPHA_A,
        T_BETA_M,
        T_BETA_Z,
        T_GAMMA_A,
    ]
    # title_asc breaks "alpha"/"Alpha" tie by lower(artist): Aether before Boreal.
    assert _ids(client.get("/v1/favorites", params={"sort": "title_asc"}).json()) == [
        T_ALPHA_A,
        T_ALPHA_B,
        T_BETA_Z,
        T_GAMMA_A,
        T_BETA_M,
    ]
    # artist_asc breaks "Aether" and "Boreal"/"boreal" ties by lower(title).
    assert _ids(client.get("/v1/favorites", params={"sort": "artist_asc"}).json()) == [
        T_ALPHA_A,
        T_BETA_M,
        T_ALPHA_B,
        T_GAMMA_A,
        T_BETA_Z,
    ]
    # exclude_disliked hides only User A's dislike (T_ALPHA_B), not User B's (T_BETA_M).
    assert _ids(
        client.get("/v1/favorites", params={"exclude_disliked": "true"}).json()
    ) == [T_GAMMA_A, T_BETA_M, T_BETA_Z, T_ALPHA_A]
    # min_stars=4 keeps only 4- and 5-star non-disliked songs.
    assert _ids(client.get("/v1/favorites", params={"min_stars": 4}).json()) == [
        T_BETA_M,
        T_ALPHA_A,
    ]
    # Combination of exclude_disliked, min_stars, and sort.
    assert _ids(
        client.get(
            "/v1/favorites",
            params={"exclude_disliked": "true", "min_stars": 4, "sort": "artist_asc"},
        ).json()
    ) == [T_ALPHA_A, T_BETA_M]

    for bad_params in (
        {"min_stars": 0},
        {"min_stars": 6},
        {"sort": "unknown"},
    ):
        assert client.get("/v1/favorites", params=bad_params).status_code == 422


def test_ratings_sorting_for_stars_and_dislikes(
    postgres_url: str,
    test_principal: dict[str, Any],
) -> None:
    _prepare(postgres_url)
    user_id = uuid.UUID(str(test_principal["id"]))
    by_id = {s["id"]: s for s in SONGS}
    t0 = datetime(2026, 1, 2, 10, 0, tzinfo=UTC)

    # Rated songs: T_BETA_Z has lowest stars (3) but newest timestamp to separate rated_desc from stars_desc.
    asyncio.run(
        _seed_rating(
            postgres_url,
            user_id,
            by_id[T_BETA_Z],
            stars=3,
            rated_at=t0 + timedelta(minutes=5),
        )
    )
    asyncio.run(
        _seed_rating(
            postgres_url,
            user_id,
            by_id[T_ALPHA_B],
            stars=5,
            rated_at=t0 + timedelta(minutes=1),
        )
    )
    asyncio.run(
        _seed_rating(
            postgres_url,
            user_id,
            by_id[T_BETA_M],
            stars=5,
            rated_at=t0 + timedelta(minutes=2),
        )
    )
    # Disliked songs: T_GAMMA_A is newer so title_asc/artist_asc differ from rated_desc.
    asyncio.run(
        _seed_rating(
            postgres_url,
            user_id,
            by_id[T_GAMMA_A],
            disliked=True,
            rated_at=t0 + timedelta(minutes=6),
        )
    )
    asyncio.run(
        _seed_rating(
            postgres_url,
            user_id,
            by_id[T_ALPHA_A],
            disliked=True,
            rated_at=t0 + timedelta(minutes=4),
        )
    )

    client = TestClient(_app(postgres_url))

    # Default sort=None preserves stars DESC, rated_at DESC, canonical_key ASC.
    default_rated = _ids(client.get("/v1/ratings").json())
    assert default_rated == [T_BETA_M, T_ALPHA_B, T_BETA_Z]
    assert _ids(client.get("/v1/ratings", params={"sort": "stars_desc"}).json()) == default_rated
    assert _ids(client.get("/v1/ratings", params={"sort": "rated_desc"}).json()) == [
        T_BETA_Z,
        T_BETA_M,
        T_ALPHA_B,
    ]
    assert _ids(client.get("/v1/ratings", params={"sort": "title_asc"}).json()) == [
        T_ALPHA_B,
        T_BETA_Z,
        T_BETA_M,
    ]
    assert _ids(client.get("/v1/ratings", params={"sort": "artist_asc"}).json()) == [
        T_BETA_M,
        T_ALPHA_B,
        T_BETA_Z,
    ]

    # Disliked defaults to rated_at DESC, canonical_key ASC.
    default_disliked = _ids(client.get("/v1/ratings", params={"disliked": "true"}).json())
    assert default_disliked == [T_GAMMA_A, T_ALPHA_A]
    assert _ids(
        client.get("/v1/ratings", params={"disliked": "true", "sort": "rated_desc"}).json()
    ) == default_disliked
    disliked_stars_resp = client.get(
        "/v1/ratings", params={"disliked": "true", "sort": "stars_desc"}
    )
    assert disliked_stars_resp.status_code == 200
    assert _ids(disliked_stars_resp.json()) == default_disliked
    assert _ids(
        client.get("/v1/ratings", params={"disliked": "true", "sort": "title_asc"}).json()
    ) == [T_ALPHA_A, T_GAMMA_A]
    assert _ids(
        client.get("/v1/ratings", params={"disliked": "true", "sort": "artist_asc"}).json()
    ) == [T_ALPHA_A, T_GAMMA_A]
    assert client.get("/v1/ratings", params={"sort": "invalid"}).status_code == 422


async def test_random_visible_tracks_excludes_disliked_fixture_fallback() -> None:
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    ckey_first = canonical_key(SONGS[0]["artist"], SONGS[0]["title"])
    disliked: dict[str, set[str]] = {
        str(user_a): {ckey_first, SONGS[1]["id"]},
    }
    ctx = _ctx(database_url=None, catalog=SONGS[:3], fixture_disliked=disliked)

    got_a = await list_random_visible_tracks(ctx, user_a, size=10)
    assert [str(t.id) for t in got_a] == [T_BETA_Z]

    got_b = await list_random_visible_tracks(ctx, user_b, size=10)
    assert {str(t.id) for t in got_b} == {T_ALPHA_B, T_ALPHA_A, T_BETA_Z}

    disliked[str(user_a)] = set()
    restored_a = await list_random_visible_tracks(ctx, user_a, size=10)
    assert {str(t.id) for t in restored_a} == {T_ALPHA_B, T_ALPHA_A, T_BETA_Z}


async def test_random_visible_tracks_excludes_disliked_postgres(
    postgres_url: str,
) -> None:
    await apply(postgres_url)
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    subset = SONGS[:3]

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute("TRUNCATE favorites, ratings")
    finally:
        await conn.close()

    await _seed_favorites(postgres_url, user_a, subset)
    await _seed_favorites(postgres_url, user_b, subset)
    await _seed_rating(postgres_url, user_a, subset[0], disliked=True)

    ctx = _ctx(database_url=postgres_url)

    for _ in range(5):
        got_a = await list_random_visible_tracks(ctx, user_a, size=10)
        assert {str(t.id) for t in got_a} == {T_ALPHA_A, T_BETA_Z}

    got_b = await list_random_visible_tracks(ctx, user_b, size=10)
    assert {str(t.id) for t in got_b} == {T_ALPHA_B, T_ALPHA_A, T_BETA_Z}

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "DELETE FROM ratings WHERE user_id = $1 AND canonical_key = $2",
            user_a,
            canonical_key(subset[0]["artist"], subset[0]["title"]),
        )
    finally:
        await conn.close()

    restored_a = await list_random_visible_tracks(ctx, user_a, size=10)
    assert {str(t.id) for t in restored_a} == {T_ALPHA_B, T_ALPHA_A, T_BETA_Z}
