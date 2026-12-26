"""Tests for W3A-H2B: SQL-level filtering, aggregation, and LIMIT/OFFSET in subsonic_tracks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest

import app.subsonic_tracks as st_mod
from app.migrate import apply
from app.subsonic import SubsonicContext
from app.subsonic_models import deterministic_album_uuid, deterministic_artist_uuid
from app.subsonic_tracks import (
    LIBRARY_SCOPE_SQL,
    get_visible_album,
    get_visible_artist,
    list_random_visible_tracks,
    list_visible_albums,
    list_visible_artists,
    list_visible_genres,
    search_visible,
)


def _ctx(database_url: str) -> SubsonicContext:
    app = SimpleNamespace(state=SimpleNamespace(catalog=[], fixture_tracks={}))
    return SubsonicContext(
        app=app,  # type: ignore[arg-type]
        request=SimpleNamespace(),  # type: ignore[arg-type]
        database_url=database_url,
        multi_params={},
        playback=None,
    )


def _install_query_spy(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[str], list[tuple[str, tuple[object, ...]]]]:
    queries: list[str] = []
    calls: list[tuple[str, tuple[object, ...]]] = []
    real_connect = asyncpg.connect

    async def _forbid_load_scoped(*args: object, **kwargs: object) -> list[object]:
        raise AssertionError("_load_scoped must not be called")

    class _CountingConn:
        def __init__(self, inner: asyncpg.Connection[asyncpg.Record]) -> None:
            self._inner = inner

        async def fetch(self, query: str, *args: object) -> list[asyncpg.Record]:
            queries.append(query)
            calls.append((query, args))
            return await self._inner.fetch(query, *args)

        async def fetchval(self, query: str, *args: object) -> object:
            queries.append(query)
            calls.append((query, args))
            return await self._inner.fetchval(query, *args)

        async def execute(self, query: str, *args: object) -> str:
            queries.append(query)
            calls.append((query, args))
            return await self._inner.execute(query, *args)

        async def close(self) -> None:
            await self._inner.close()

    async def _counting_connect(*args: object, **kwargs: object) -> _CountingConn:
        return _CountingConn(await real_connect(*args, **kwargs))  # type: ignore[arg-type]

    monkeypatch.setattr(st_mod, "_load_scoped", _forbid_load_scoped)
    monkeypatch.setattr(st_mod.asyncpg, "connect", _counting_connect)
    return queries, calls


async def _truncate_all(conn: Any) -> None:
    await conn.execute(
        "TRUNCATE subsonic_catalog_ids, catalog_tracks, catalog_artists, catalog_open_names, "
        "tracks, mb_track, mb_medium, mb_release, mb_release_group, mb_artist, "
        "favorites, ratings, playlist_items, playlists, listens, downloads CASCADE"
    )


async def _seed_album_track(
    conn: Any,
    *,
    artist_key: str,
    artist: str,
    title_key: str,
    title: str,
    weight: int,
    genre: str,
    year: int,
    rg_id: UUID,
    rel_id: UUID,
    medium_id: int,
    track_no: int = 1,
    album_title: str,
    track_uuid: UUID | None = None,
    ensure_open: bool = True,
    ensure_mb_group: bool = True,
) -> UUID:
    tr_id = track_uuid or uuid4()
    ckey = f"{artist_key}|{title_key}"
    if ensure_open:
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES ($1, true) "
            "ON CONFLICT (name) DO NOTHING",
            artist,
        )
        await conn.execute(
            "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) "
            "VALUES ($1, $2, $3, $4, 100) "
            "ON CONFLICT (genre, artist_key) DO NOTHING",
            genre,
            artist_key,
            artist,
            artist[0],
        )
    await conn.execute(
        "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
        "VALUES ($1, $2, $3, $4, $5)",
        artist_key,
        title_key,
        artist,
        title,
        weight,
    )
    await conn.execute(
        "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) "
        "VALUES ($1, $2, $3, 180000, $4)",
        tr_id,
        title,
        artist,
        ckey,
    )
    if ensure_mb_group:
        await conn.execute(
            "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) "
            "VALUES ($1, $2, 'Album', $3)",
            rg_id,
            album_title,
            f"{year}-01-01",
        )
        await conn.execute(
            "INSERT INTO mb_release (mbid, group_mbid, title, status, date) "
            "VALUES ($1, $2, $3, 'Official', $4)",
            rel_id,
            rg_id,
            album_title,
            f"{year}-01-01",
        )
        await conn.execute(
            "INSERT INTO mb_medium (id, release_mbid, position) VALUES ($1, $2, 1)",
            medium_id,
            rel_id,
        )
    await conn.execute(
        "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) "
        "VALUES ($1, $2, $3, $4, $5, 180000)",
        uuid4(),
        medium_id,
        tr_id,
        track_no,
        title,
    )
    return tr_id


async def test_substring_search_uses_sql_limit_offset_and_persists_ids(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await apply(postgres_url)
    user_a = uuid4()
    user_b = uuid4()
    rg_cache, rel_cache = uuid4(), uuid4()
    rg_other, rel_other = uuid4(), uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await _truncate_all(conn)
        await _seed_album_track(
            conn,
            artist_key="cache band",
            artist="Cache Band",
            title_key="signal",
            title="Signal",
            weight=10,
            genre="Rock",
            year=1999,
            rg_id=rg_cache,
            rel_id=rel_cache,
            medium_id=1,
            album_title="Hidden Vault",
        )
        await _seed_album_track(
            conn,
            artist_key="other band",
            artist="Other Band",
            title_key="echo",
            title="Echo",
            weight=20,
            genre="Jazz",
            year=2020,
            rg_id=rg_other,
            rel_id=rel_other,
            medium_id=2,
            album_title="Bright Day",
        )
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'secret|ache song', $2, 'Ache Song', 'Secret Act', 120000)",
            user_b,
            uuid4(),
        )
    finally:
        await conn.close()

    queries, _ = _install_query_spy(monkeypatch)
    ctx = _ctx(postgres_url)

    # Substring "ache" must match "Cache Band" and never leak user_b's private track
    artists, albums, songs = await search_visible(
        ctx,
        user_a,
        query="ache",
        artist_count=5,
        artist_offset=0,
        album_count=5,
        album_offset=0,
        song_count=5,
        song_offset=0,
    )
    assert [a.name for a in artists] == ["Cache Band"]
    assert [a.name for a in albums] == ["Hidden Vault"]
    assert [s.title for s in songs] == ["Signal"]

    select_queries = [q for q in queries if "SELECT" in q and "INSERT INTO subsonic_catalog_ids" not in q]
    assert len(select_queries) == 3
    for q in select_queries:
        assert "LIMIT" in q and "OFFSET" in q
        assert q != LIBRARY_SCOPE_SQL

    # Album-name substring match via mb_release_group
    queries.clear()
    _, vault_albums, vault_songs = await search_visible(
        ctx,
        user_a,
        query="vault",
        artist_count=0,
        artist_offset=0,
        album_count=5,
        album_offset=0,
        song_count=5,
        song_offset=0,
    )
    assert [a.name for a in vault_albums] == ["Hidden Vault"]
    assert [s.title for s in vault_songs] == ["Signal"]

    # Empty query sync uses LIMIT/OFFSET and pagination
    queries.clear()
    _, _, paged_songs = await search_visible(
        ctx,
        user_a,
        query="",
        artist_count=0,
        artist_offset=0,
        album_count=0,
        album_offset=0,
        song_count=1,
        song_offset=1,
    )
    assert [s.title for s in paged_songs] == ["Signal"]
    assert len(queries) >= 1
    assert "LIMIT" in queries[0] and "OFFSET" in queries[0]

    # Deterministic IDs persisted for open catalog, not private tracks
    check_conn = await asyncpg.connect(postgres_url)
    try:
        cache_ar = deterministic_artist_uuid("cache band")
        assert (
            await check_conn.fetchval(
                "SELECT count(*) FROM subsonic_catalog_ids WHERE kind = 'artist' AND id = $1",
                cache_ar,
            )
            == 1
        )
        assert (
            await check_conn.fetchval(
                "SELECT count(*) FROM subsonic_catalog_ids WHERE kind = 'album' AND id = $1",
                rg_cache,
            )
            == 1
        )
    finally:
        await check_conn.close()


async def test_year_and_genre_filters_apply_before_limit_and_all_sort_modes(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await apply(postgres_url)
    user_id = uuid4()
    now = datetime.now(timezone.utc)
    rg_old, rel_old = uuid4(), uuid4()
    rg_ancient, rel_ancient = uuid4(), uuid4()
    rg_future, rel_future = uuid4(), uuid4()
    rgs_new = [(uuid4(), uuid4()) for _ in range(5)]

    conn = await asyncpg.connect(postgres_url)
    try:
        await _truncate_all(conn)
        # Album strictly BELOW both target ranges (sorts FIRST in byYear ASC!)
        await _seed_album_track(
            conn,
            artist_key="ancient act",
            artist="Ancient Act",
            title_key="ancient",
            title="Ancient",
            weight=500,
            genre="Jazz",
            year=1980,
            rg_id=rg_ancient,
            rel_id=rel_ancient,
            medium_id=11,
            album_title="Ancient LP",
        )
        # 5 heavy albums outside target year range (2020-2024)
        heavy_tr_ids: list[UUID] = []
        for idx, (rg_id, rel_id) in enumerate(rgs_new, start=1):
            tr_id = await _seed_album_track(
                conn,
                artist_key=f"heavy {idx}",
                artist=f"Heavy {idx}",
                title_key=f"hit {idx}",
                title=f"Hit {idx}",
                weight=1000 - idx,
                genre="Pop",
                year=2020 + idx - 1,
                rg_id=rg_id,
                rel_id=rel_id,
                medium_id=idx,
                album_title=f"Heavy Album {idx}",
            )
            heavy_tr_ids.append(tr_id)
        # Album strictly ABOVE reverse range 2024..1990
        await _seed_album_track(
            conn,
            artist_key="future act",
            artist="Future Act",
            title_key="future",
            title="Future",
            weight=2000,
            genre="Pop",
            year=2025,
            rg_id=rg_future,
            rel_id=rel_future,
            medium_id=12,
            album_title="Future LP",
        )

        # Low-weight album strictly inside 1990-1999
        old_tr_id = await _seed_album_track(
            conn,
            artist_key="classic act",
            artist="Classic Act",
            title_key="vintage",
            title="Vintage",
            weight=1,
            genre="Rock",
            year=1995,
            rg_id=rg_old,
            rel_id=rel_old,
            medium_id=10,
            album_title="Vintage LP",
        )
        # Personal metadata for sort modes
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'classic act|vintage', $2, 'Vintage', 'Classic Act', 180000)",
            user_id,
            old_tr_id,
        )
        await conn.execute(
            "INSERT INTO ratings (user_id, canonical_key, track_id, title, artist, duration_ms, stars) "
            "VALUES ($1, 'classic act|vintage', $2, 'Vintage', 'Classic Act', 180000, 5), "
            "($1, 'heavy 1|hit 1', $3, 'Hit 1', 'Heavy 1', 180000, 2)",
            user_id,
            old_tr_id,
            heavy_tr_ids[0],
        )
        await conn.execute(
            "INSERT INTO listens (user_id, canonical_key, track_id, title, artist, duration_ms, played_at) "
            "VALUES ($1, 'classic act|vintage', $2, 'Vintage', 'Classic Act', 180000, $3), "
            "($1, 'classic act|vintage', $2, 'Vintage', 'Classic Act', 180000, $4)",
            user_id,
            old_tr_id,
            now - timedelta(minutes=10),
            now - timedelta(minutes=5),
        )
    finally:
        await conn.close()

    queries, _ = _install_query_spy(monkeypatch)
    ctx = _ctx(postgres_url)

    # Both bounds enforced BEFORE LIMIT: excludes 1980 (below) and 2020..2025 (above)
    range_res = await list_visible_albums(
        ctx,
        user_id,
        list_type="byYear",
        size=10,
        offset=0,
        from_year=1990,
        to_year=1999,
    )
    assert [a.name for a in range_res] == ["Vintage LP"]
    assert "LIMIT" in queries[0] and "OFFSET" in queries[0]

    # Single to_year in newest (where 2020..2025 sort FIRST) MUST exclude >1999 before LIMIT=1
    to_newest = await list_visible_albums(
        ctx,
        user_id,
        list_type="newest",
        size=1,
        offset=0,
        to_year=1999,
    )
    assert [a.name for a in to_newest] == ["Vintage LP"]

    to_only_all = await list_visible_albums(
        ctx,
        user_id,
        list_type="alphabeticalByName",
        size=10,
        offset=0,
        to_year=1999,
    )
    assert [a.name for a in to_only_all] == ["Ancient LP", "Vintage LP"]

    # Single from_year filter excludes 1980 and 1995
    from_only = await list_visible_albums(
        ctx,
        user_id,
        list_type="byYear",
        size=10,
        offset=0,
        from_year=2024,
    )
    assert [a.name for a in from_only] == ["Heavy Album 5", "Future LP"]

    # Random tracks enforce both lower and upper year bounds + genre before LIMIT
    rnd_range = await list_random_visible_tracks(
        ctx, user_id, size=10, from_year=1990, to_year=1999
    )
    assert [t.title for t in rnd_range] == ["Vintage"]
    rnd_to_only = await list_random_visible_tracks(ctx, user_id, size=10, to_year=1999)
    assert {t.title for t in rnd_to_only} == {"Ancient", "Vintage"}
    rnd_new = await list_random_visible_tracks(
        ctx, user_id, size=1, genre="Pop", from_year=2024, to_year=2024
    )
    assert [t.title for t in rnd_new] == ["Hit 5"]

    # Verify all 10 album list sort modes execute cleanly without _load_scoped
    all_modes = (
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
    )
    for mode in all_modes:
        queries.clear()
        res = await list_visible_albums(
            ctx,
            user_id,
            list_type=mode,
            size=10,
            offset=0,
            genre="Rock" if mode == "byGenre" else None,
            from_year=2024 if mode == "byYear" else None,
            to_year=1990 if mode == "byYear" else None,
        )
        assert res, f"mode {mode} returned empty"
        assert "LIMIT" in queries[0] and "OFFSET" in queries[0]
        if mode == "starred":
            assert [a.name for a in res] == ["Vintage LP"]
        elif mode == "highest":
            assert [a.name for a in res] == ["Vintage LP", "Heavy Album 1"]
        elif mode == "frequent":
            assert res[0].name == "Vintage LP"
        elif mode == "recent":
            assert res[0].name == "Vintage LP"
        elif mode == "byYear":
            # Strictly excludes both 1980 (below 1990) and 2025 (above 2024)
            assert [a.year for a in res] == [2024, 2023, 2022, 2021, 2020, 1995]


async def test_artist_album_count_and_targeted_get_missing_uuid(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await apply(postgres_url)
    user_id = uuid4()
    rg_shared, rel_shared = uuid4(), uuid4()
    rg_second, rel_second = uuid4(), uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await _truncate_all(conn)
        # 2 tracks on the SAME album -> album_count MUST be 1
        await _seed_album_track(
            conn,
            artist_key="duo band",
            artist="Duo Band",
            title_key="track one",
            title="Track One",
            weight=10,
            genre="Rock",
            year=2001,
            rg_id=rg_shared,
            rel_id=rel_shared,
            medium_id=1,
            track_no=1,
            album_title="Shared LP",
        )
        await _seed_album_track(
            conn,
            artist_key="duo band",
            artist="Duo Band",
            title_key="track two",
            title="Track Two",
            weight=20,
            genre="Rock",
            year=2001,
            rg_id=rg_shared,
            rel_id=rel_shared,
            medium_id=1,
            track_no=2,
            album_title="Shared LP",
            ensure_open=False,
            ensure_mb_group=False,
        )
        # Another artist with 2 distinct albums -> album_count == 2
        await _seed_album_track(
            conn,
            artist_key="solo star",
            artist="Solo Star",
            title_key="a song",
            title="A Song",
            weight=10,
            genre="Pop",
            year=2010,
            rg_id=rg_second,
            rel_id=rel_second,
            medium_id=2,
            album_title="First Solo",
        )
        await _seed_album_track(
            conn,
            artist_key="solo star",
            artist="Solo Star",
            title_key="b song",
            title="B Song",
            weight=10,
            genre="Pop",
            year=2012,
            rg_id=uuid4(),
            rel_id=uuid4(),
            medium_id=3,
            album_title="Second Solo",
            ensure_open=False,
        )
    finally:
        await conn.close()

    queries, calls = _install_query_spy(monkeypatch)
    ctx = _ctx(postgres_url)

    artists = await list_visible_artists(ctx, user_id)
    counts = {a.name: a.album_count for a in artists}
    assert counts == {"Duo Band": 1, "Solo Star": 2}

    # Existing artist and album resolve cleanly without _load_scoped
    duo_ar_id = deterministic_artist_uuid("duo band")
    ar_res = await get_visible_artist(ctx, user_id, duo_ar_id)
    assert ar_res is not None
    assert ar_res[0].album_count == 1
    assert [a.name for a in ar_res[1]] == ["Shared LP"]

    # Targeted get_visible_album for MB album MUST NOT pass artist_key to catalog_where
    calls.clear()
    al_res = await get_visible_album(ctx, user_id, rg_second)
    assert al_res is not None
    assert [s.title for s in al_res[1]] == ["A Song"]
    scoped_calls = [args for q, args in calls if "FROM enriched e" in q]
    assert len(scoped_calls) == 1
    assert scoped_calls[0][1] == []  # det_artist_keys must be empty for MB albums

    # Missing UUIDs MUST NOT call _load_scoped or LIBRARY_SCOPE_SQL or scan catalog_tracks rows
    missing = uuid4()
    queries.clear()
    assert await get_visible_artist(ctx, user_id, missing) is None
    assert not any(LIBRARY_SCOPE_SQL in q or "FROM catalog_tracks ct" in q for q in queries)

    queries.clear()
    assert await get_visible_album(ctx, user_id, missing) is None
    assert not any(LIBRARY_SCOPE_SQL in q or "FROM catalog_tracks ct" in q for q in queries)
    assert deterministic_album_uuid("duo band", "") != rg_shared


async def test_review_regressions_search_tiebreaks_and_mb_artist(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await apply(postgres_url)
    user_id = uuid4()
    mb_artist_id = uuid4()
    rg_priv, rel_priv, rec_priv = uuid4(), uuid4(), uuid4()
    rg_comp, rel_comp = uuid4(), uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await _truncate_all(conn)
        # 1. Personal-only favorite with MB recording_mbid and NO row in tracks
        await conn.execute(
            "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) "
            "VALUES ($1, 'Private Vault', 'Album', '2005-01-01')",
            rg_priv,
        )
        await conn.execute(
            "INSERT INTO mb_release (mbid, group_mbid, title, status, date) "
            "VALUES ($1, $2, 'Private Vault', 'Official', '2005-01-01')",
            rel_priv,
            rg_priv,
        )
        await conn.execute(
            "INSERT INTO mb_medium (id, release_mbid, position) VALUES (50, $1, 1)",
            rel_priv,
        )
        await conn.execute(
            "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) "
            "VALUES ($1, 50, $2, 1, 'Hidden Gem', 150000)",
            uuid4(),
            rec_priv,
        )
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'vault act|hidden gem', $2, 'Hidden Gem', 'Vault Act', 150000)",
            user_id,
            rec_priv,
        )

        # 2. Compilation album with 2 visible tracks by different artists (same rg_id)
        await _seed_album_track(
            conn,
            artist_key="alpha lead",
            artist="Alpha Lead",
            title_key="lead cut",
            title="Lead Cut",
            weight=10,
            genre="Rock",
            year=2015,
            rg_id=rg_comp,
            rel_id=rel_comp,
            medium_id=51,
            track_no=1,
            album_title="Joint Session",
        )
        await _seed_album_track(
            conn,
            artist_key="beta guest",
            artist="Beta Guest",
            title_key="guest cut",
            title="Guest Cut",
            weight=10,
            genre="Rock",
            year=2015,
            rg_id=rg_comp,
            rel_id=rel_comp,
            medium_id=51,
            track_no=2,
            album_title="Joint Session",
            ensure_mb_group=False,
        )

        # 3. mb_artist row with MBID != deterministic_artist_uuid("alpha lead")
        await conn.execute(
            "INSERT INTO mb_artist (mbid, name, sort_name, ended) "
            "VALUES ($1, 'Alpha Lead', 'Alpha Lead', false)",
            mb_artist_id,
        )

        # 4. Non-MB, yearless tie-break albums ("alpha" vs "beta": text alpha < beta, uuid5 beta < alpha)
        for akey in ("alpha", "beta"):
            await conn.execute(
                "INSERT INTO catalog_open_names (name, listed) VALUES ($1, true) "
                "ON CONFLICT (name) DO NOTHING",
                akey,
            )
            await conn.execute(
                "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
                "VALUES ($1, 'tie', 'Same', 'Same', 1)",
                akey,
            )
    finally:
        await conn.close()

    _install_query_spy(monkeypatch)
    ctx = _ctx(postgres_url)

    # Personal album-name search finds album and song without tracks row
    _, priv_albums, priv_songs = await search_visible(
        ctx, user_id, query="private vault",
        artist_count=0, artist_offset=0, album_count=5, album_offset=0, song_count=5, song_offset=0,
    )
    assert [a.name for a in priv_albums] == ["Private Vault"]
    assert [s.title for s in priv_songs] == ["Hidden Gem"]

    # Compilation search by primary artist preserves full song_count=2 and duration_s=360
    _, comp_albums, _ = await search_visible(
        ctx, user_id, query="alpha lead",
        artist_count=0, artist_offset=0, album_count=5, album_offset=0, song_count=0, song_offset=0,
    )
    assert [(a.name, a.song_count, a.duration_s) for a in comp_albums] == [
        ("Joint Session", 2, 360)
    ]

    # get_visible_artist resolves mb_artist MBID even when != deterministic_artist_uuid
    assert mb_artist_id != deterministic_artist_uuid("alpha lead")
    mb_res = await get_visible_artist(ctx, user_id, mb_artist_id)
    assert mb_res is not None
    assert mb_res[0].name == "Alpha Lead"

    # Deterministic UUID tie-breaker for non-MB yearless albums (uuid5(beta) < uuid5(alpha))
    expected_al_order = sorted(
        [deterministic_album_uuid("alpha", ""), deterministic_album_uuid("beta", "")],
        key=str,
    )
    # Order: Joint Session (0), Private Vault (1), Same (2), Same (3)
    p0 = await list_visible_albums(ctx, user_id, list_type="alphabeticalByName", size=1, offset=2)
    p1 = await list_visible_albums(ctx, user_id, list_type="alphabeticalByName", size=1, offset=3)
    assert [p0[0].name, p1[0].name] == ["Same", "Same"]
    assert [p0[0].id, p1[0].id] == expected_al_order

    # Same exact deterministic UUID tie-breakers in search_visible for artists, albums, songs
    expected_ar_order = sorted(
        [deterministic_artist_uuid("alpha"), deterministic_artist_uuid("beta")],
        key=str,
    )
    sar0, sal0, sso0 = await search_visible(
        ctx, user_id, query="same",
        artist_count=1, artist_offset=0, album_count=1, album_offset=0, song_count=1, song_offset=0,
    )
    sar1, sal1, sso1 = await search_visible(
        ctx, user_id, query="same",
        artist_count=1, artist_offset=1, album_count=1, album_offset=1, song_count=1, song_offset=1,
    )
    assert [sar0[0].id, sar1[0].id] == expected_ar_order
    assert [sal0[0].id, sal1[0].id] == expected_al_order
    expected_tr_order = sorted(
        [
            st_mod.deterministic_track_uuid("alpha|tie"),
            st_mod.deterministic_track_uuid("beta|tie"),
        ],
        key=str,
    )
    assert [sso0[0].id, sso1[0].id] == expected_tr_order


async def test_list_visible_genres_uses_single_sql_query_and_normalizes_open_names(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await apply(postgres_url)
    user_a, user_b = uuid4(), uuid4()
    rg_acdc_1, rel_acdc_1 = uuid4(), uuid4()
    rg_acdc_2, rel_acdc_2 = uuid4(), uuid4()
    rg_sg, rel_sg = uuid4(), uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await _truncate_all(conn)
        # AC/DC: 3 songs across 2 albums -> Hard Rock (3, 2)
        await _seed_album_track(
            conn,
            artist_key="ac dc",
            artist="AC/DC",
            title_key="thunderstruck",
            title="Thunderstruck",
            weight=30,
            genre="Hard Rock",
            year=1990,
            rg_id=rg_acdc_1,
            rel_id=rel_acdc_1,
            medium_id=101,
            track_no=1,
            album_title="The Razors Edge",
        )
        await _seed_album_track(
            conn,
            artist_key="ac dc",
            artist="AC/DC",
            title_key="moneytalks",
            title="Moneytalks",
            weight=25,
            genre="Hard Rock",
            year=1990,
            rg_id=rg_acdc_1,
            rel_id=rel_acdc_1,
            medium_id=101,
            track_no=2,
            album_title="The Razors Edge",
            ensure_open=False,
            ensure_mb_group=False,
        )
        await _seed_album_track(
            conn,
            artist_key="ac dc",
            artist="AC/DC",
            title_key="back in black",
            title="Back in Black",
            weight=40,
            genre="Hard Rock",
            year=1980,
            rg_id=rg_acdc_2,
            rel_id=rel_acdc_2,
            medium_id=102,
            track_no=1,
            album_title="Back in Black",
            ensure_open=False,
        )
        # Simon & Garfunkel: 1 song across 1 album -> Folk (1, 1)
        await _seed_album_track(
            conn,
            artist_key="simon and garfunkel",
            artist="Simon & Garfunkel",
            title_key="the sound of silence",
            title="The Sound of Silence",
            weight=20,
            genre="Folk",
            year=1964,
            rg_id=rg_sg,
            rel_id=rel_sg,
            medium_id=103,
            track_no=1,
            album_title="Wednesday Morning, 3 A.M.",
        )
        # Listed artist with empty genre must be skipped
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES ('No Genre', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) "
            "VALUES ('', 'no genre', 'No Genre', 'N', 10)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
            "VALUES ('no genre', 'silent', 'No Genre', 'Silent', 5)"
        )
        # Unlisted artist (must not appear even if another user favorited it)
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES ('Hidden Band', false)"
        )
        await conn.execute(
            "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) "
            "VALUES ('Secret', 'hidden band', 'Hidden Band', 'H', 100)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
            "VALUES ('hidden band', 'vault', 'Hidden Band', 'Vault', 50)"
        )
        await conn.execute(
            "INSERT INTO favorites (user_id, canonical_key, track_id, title, artist, duration_ms) "
            "VALUES ($1, 'hidden band|vault', $2, 'Vault', 'Hidden Band', 180000)",
            user_b,
            uuid4(),
        )
    finally:
        await conn.close()

    queries, _ = _install_query_spy(monkeypatch)
    genres = await list_visible_genres(_ctx(postgres_url), user_a)
    assert len(queries) == 1
    assert "GROUP BY e.genre" in queries[0]
    assert genres == [("Folk", 1, 1), ("Hard Rock", 3, 2)]


async def test_resolve_single_track_does_not_scan_large_personal_history(
    postgres_url: str,
) -> None:
    """P1-04: Resolving one catalog track stays O(1) even with a large personal listens history."""
    await apply(postgres_url)
    user_id = uuid4()
    rg_id, rel_id = uuid4(), uuid4()
    ckey = "nirvana|smells like teen spirit"
    target_det_uuid = st_mod.deterministic_track_uuid(ckey)

    conn = await asyncpg.connect(postgres_url)
    try:
        await _truncate_all(conn)
        await conn.execute("INSERT INTO users (id, username) VALUES ($1, 'heavy-listener')", user_id)
        await _seed_album_track(
            conn,
            artist_key="nirvana",
            artist="Nirvana",
            title_key="smells like teen spirit",
            title="Smells Like Teen Spirit",
            weight=100,
            genre="Grunge",
            year=1991,
            rg_id=rg_id,
            rel_id=rel_id,
            medium_id=701,
            track_no=1,
            album_title="Nevermind",
        )
        await conn.execute(
            "INSERT INTO subsonic_catalog_ids (kind, id, artist_key, album_key, title_key, canonical_key) "
            "VALUES ('track', $1, 'nirvana', '', 'smells like teen spirit', $2)",
            target_det_uuid,
            ckey,
        )
        await conn.execute(
            "INSERT INTO listens (user_id, track_id, artist, title, canonical_key, duration_ms, played_at) "
            "SELECT $1, gen_random_uuid(), 'History Band ' || g, 'History Song ' || g, "
            "'history band ' || g || '|history song ' || g, 180000, now() - (g || ' seconds')::interval "
            "FROM generate_series(1, 1200) AS g",
            user_id,
        )
        private_ckey = "private artist|private demo"
        private_track_id = uuid4()
        await conn.execute(
            "INSERT INTO favorites (user_id, track_id, artist, title, canonical_key, duration_ms) "
            "VALUES ($1, $2, 'Private Artist', 'Private Demo', $3, 210000)",
            user_id,
            private_track_id,
            private_ckey,
        )

        plan_rows = await conn.fetch(
            "EXPLAIN (ANALYZE, FORMAT JSON) " + st_mod._RESOLVE_BATCH_SQL,
            user_id,
            [target_det_uuid],
            [],
        )
        plan_json = str(plan_rows[0][0])
        assert '"Actual Rows": 1' in plan_json
        assert '"Actual Loops": 1200' not in plan_json
        assert '"Actual Loops": 1201' not in plan_json
    finally:
        await conn.close()

    ctx = _ctx(postgres_url)
    resolved = await st_mod.resolve_visible_tracks_batch(ctx, user_id, [str(target_det_uuid)])
    assert str(target_det_uuid) in resolved
    assert resolved[str(target_det_uuid)].title == "Smells Like Teen Spirit"
    assert resolved[str(target_det_uuid)].album == "Nevermind"

    pers_resolved = await st_mod.resolve_visible_tracks_batch(
        ctx, user_id, [str(private_track_id)]
    )
    assert str(private_track_id) in pers_resolved
    assert pers_resolved[str(private_track_id)].canonical_key == private_ckey


async def test_search_visible_large_catalog_fast_path(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-03: Large catalog (>5000 rows) uses search3 fast path with LIMIT/OFFSET."""
    await apply(postgres_url)
    user_id = uuid4()
    rg_id = uuid4()
    track_id = uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await _truncate_all(conn)
        await conn.execute("INSERT INTO users (id, username) VALUES ($1, 'big-cat-user')", user_id)
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) "
            "VALUES ('Nirvana', true), ('Love Story Band', true)"
        )
        await conn.execute(
            "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) "
            "VALUES ($1, 'Nevermind Love Edition', 'Album', '1991-09-24')",
            rg_id,
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
            "VALUES ('nirvana', 'in bloom', 'Nirvana', 'In Bloom', 100), "
            "('love story band', 'endless love', 'Love Story Band', 'Endless Love', 90)"
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, artwork_url, canonical_key) "
            "VALUES ($1, 'In Bloom', 'Nirvana', 254000, $2, 'nirvana|in bloom')",
            track_id,
            f"/v1/covers/{rg_id}",
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
            "SELECT 'filler artist ' || g, 'filler song ' || g, "
            "'Filler Artist ' || g, 'Filler Song ' || g, 1 "
            "FROM generate_series(1, 5050) AS g"
        )
    finally:
        await conn.close()

    queries, _ = _install_query_spy(monkeypatch)
    ctx = _ctx(postgres_url)

    artists, albums, songs = await search_visible(
        ctx,
        user_id,
        query="love",
        artist_count=10,
        artist_offset=0,
        album_count=10,
        album_offset=0,
        song_count=10,
        song_offset=0,
    )
    select_queries = [
        q for q in queries if "SELECT" in q and "INSERT INTO subsonic_catalog_ids" not in q
    ]
    assert len(select_queries) == 3
    for q in select_queries:
        assert "LIMIT" in q and "OFFSET" in q

    assert any(a.name == "Love Story Band" for a in artists)
    assert any(al.name == "Nevermind Love Edition" for al in albums)
    assert any(s.title == "Endless Love" for s in songs)
    assert any(s.title == "In Bloom" and s.album == "Nevermind Love Edition" for s in songs)

    _, _, paged_songs = await search_visible(
        ctx,
        user_id,
        query="",
        artist_count=0,
        artist_offset=0,
        album_count=0,
        album_offset=0,
        song_count=5,
        song_offset=0,
    )
    assert len(paged_songs) >= 1
