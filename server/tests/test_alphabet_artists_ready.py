"""Precomputed alphabetical artist list (063_alphabet_artists_ready.sql)."""

from __future__ import annotations

import asyncio

import asyncpg

from app.catalog import alphabet_artists, letter_artists, letters
from app.migrate import apply

REF_ALPHABET = (
    "SELECT name, count(*) OVER () AS total FROM ("
    "  SELECT DISTINCT ON (artist_key) artist_key, c.name FROM catalog_artists c"
    "  LEFT JOIN catalog_open_names o ON o.name = c.name"
    "  WHERE o.listed OR NOT EXISTS (SELECT 1 FROM catalog_open_names)"
    "  ORDER BY artist_key, popularity DESC, c.name"
    ") one ORDER BY artist_key LIMIT $1 OFFSET $2"
)


async def _seed_catalog(conn: asyncpg.Connection) -> None:
    await conn.execute("DELETE FROM catalog_alphabet_artists_state")
    await conn.execute("DELETE FROM catalog_alphabet_artists")
    await conn.execute("DELETE FROM catalog_open_names")
    await conn.execute("DELETE FROM catalog_artists")
    await conn.executemany(
        "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) VALUES ($1, $2, $3, $4, $5)",
        [
            ("rock", "ac dc", "AC/DC", "A", 100),
            ("metal", "ac dc", "Ac/Dc", "A", 50),
            ("pop", "adele", "Adele", "A", 90),
            ("pop", "beyonce", "Beyonce", "B", 80),
            # Tie on popularity: deterministic ORDER BY name picks "Coldplay"
            ("rock", "coldplay", "Coldplay", "C", 70),
            ("pop", "coldplay", "coldplay", "C", 70),
            ("rock", "unlisted band", "Unlisted Band", "U", 500),
            ("rock", "кино", "Кино", "К", 200),
            ("pop", "123", "123", "#", 10),
        ],
    )
    await conn.executemany(
        "INSERT INTO catalog_open_names (name, listed) VALUES ($1, $2)",
        [
            ("AC/DC", True),
            ("Adele", True),
            ("Beyonce", True),
            ("Coldplay", True),
            ("coldplay", True),
            ("Unlisted Band", False),
            ("Кино", True),
            ("123", True),
        ],
    )


def test_alphabet_letter_and_letters_match_reference(postgres_url: str) -> None:
    async def run() -> None:
        await apply(postgres_url)
        conn = await asyncpg.connect(postgres_url)
        try:
            await _seed_catalog(conn)
            await conn.execute("SELECT public.build_catalog_alphabet_artists()")

            ref_rows = await conn.fetch(REF_ALPHABET, 100, 0)
            want_all = [r["name"] for r in ref_rows]
            want_total = int(ref_rows[0]["total"])

            for offset, limit in ((0, 100), (0, 2), (2, 2), (5, 10), (99, 10)):
                names, total = await alphabet_artists(conn, offset, limit)
                assert total == want_total
                assert names == want_all[offset : offset + limit]

            a_names, a_total = await letter_artists(conn, "A", 0, 10)
            assert a_names == ["AC/DC", "Adele"] and a_total == 2
            a_page, a_total2 = await letter_artists(conn, "A", 1, 1)
            assert a_page == ["Adele"] and a_total2 == 2
            z_names, z_total = await letter_artists(conn, "Z", 0, 10)
            assert z_names == [] and z_total == 0

            ltrs = await letters(conn)
            assert ltrs == [
                {"letter": "К", "artists": 1},
                {"letter": "A", "artists": 2},
                {"letter": "B", "artists": 1},
                {"letter": "C", "artists": 1},
                {"letter": "#", "artists": 1},
            ]
        finally:
            await conn.close()

    asyncio.run(run())


def test_answers_while_catalog_artists_is_locked(postgres_url: str) -> None:
    async def run() -> None:
        await apply(postgres_url)
        conn = await asyncpg.connect(postgres_url)
        locker = await asyncpg.connect(postgres_url)
        try:
            await _seed_catalog(conn)
            await conn.execute("SELECT public.build_catalog_alphabet_artists()")

            async with locker.transaction():
                await locker.execute("LOCK TABLE catalog_artists IN ACCESS EXCLUSIVE MODE")
                names, total = await asyncio.wait_for(alphabet_artists(conn, 0, 10), timeout=2.0)
                assert total == 6 and "AC/DC" in names
                a_names, a_total = await asyncio.wait_for(letter_artists(conn, "A", 0, 10), timeout=2.0)
                assert a_total == 2 and a_names == ["AC/DC", "Adele"]
                ltrs = await asyncio.wait_for(letters(conn), timeout=2.0)
                assert any(item["letter"] == "A" and item["artists"] == 2 for item in ltrs)
        finally:
            await locker.close()
            await conn.close()

    asyncio.run(run())


def test_empty_published_catalog_and_state_clear_fallback(postgres_url: str) -> None:
    async def run() -> None:
        await apply(postgres_url)
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute("DELETE FROM catalog_artists")
            await conn.execute("DELETE FROM catalog_open_names")
            await conn.execute("SELECT public.build_catalog_alphabet_artists()")

            assert await alphabet_artists(conn, 0, 10) == ([], 0)
            assert await letter_artists(conn, "A", 0, 10) == ([], 0)
            assert await letters(conn) == []

            # Simulate publisher rollback clearing state: API falls back to live catalog_artists
            await conn.execute("DELETE FROM catalog_alphabet_artists_state")
            await conn.execute(
                "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) "
                "VALUES ('rock', 'live artist', 'Live Artist', 'L', 42)"
            )
            names, total = await alphabet_artists(conn, 0, 10)
            assert names == ["Live Artist"] and total == 1
        finally:
            await conn.close()

    asyncio.run(run())


def test_same_artist_key_under_two_letters_matches_live_queries(postgres_url: str) -> None:
    """Counterexample: one artist_key present under two letters must stay identical to live queries."""

    async def run() -> None:
        await apply(postgres_url)
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute("DELETE FROM catalog_alphabet_artists_state")
            await conn.execute("DELETE FROM catalog_alphabet_artists")
            await conn.execute("DELETE FROM catalog_letter_artists")
            await conn.execute("DELETE FROM catalog_open_names")
            await conn.execute("DELETE FROM catalog_artists")
            await conn.executemany(
                "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) VALUES ($1, $2, $3, $4, $5)",
                [
                    ("pop", "shared key", "Shared A", "A", 100),
                    ("rock", "shared key", "Shared B", "B", 50),
                    ("pop", "other", "Other", "B", 80),
                ],
            )
            await conn.executemany(
                "INSERT INTO catalog_open_names (name, listed) VALUES ($1, $2)",
                [("Shared A", True), ("Shared B", True), ("Other", True)],
            )

            # Live results (state absent)
            live_all = await alphabet_artists(conn, 0, 50)
            live_a = await letter_artists(conn, "A", 0, 50)
            live_b = await letter_artists(conn, "B", 0, 50)
            live_letters = await letters(conn)

            # Build precomputed tables and compare all 3 methods
            await conn.execute("SELECT public.build_catalog_alphabet_artists()")
            assert await alphabet_artists(conn, 0, 50) == live_all
            assert await letter_artists(conn, "A", 0, 50) == live_a
            assert await letter_artists(conn, "B", 0, 50) == live_b
            assert await letters(conn) == live_letters
        finally:
            await conn.close()

    asyncio.run(run())


def test_upgrade_063_to_064_with_empty_open_names_populates_letter_table(postgres_url: str) -> None:
    """Upgrading from 063 when catalog_open_names is empty and ready=true must populate catalog_letter_artists."""
    from pathlib import Path

    mig_dir = Path(__file__).resolve().parent.parent / "migrations"
    sql_063 = (mig_dir / "063_alphabet_artists_ready.sql").read_text(encoding="utf-8")
    sql_064 = (mig_dir / "064_alphabet_artists_hardening.sql").read_text(encoding="utf-8")

    async def run() -> None:
        await apply(postgres_url)
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute("DELETE FROM catalog_alphabet_artists_state")
            await conn.execute("DELETE FROM catalog_alphabet_artists")
            await conn.execute("DELETE FROM catalog_letter_artists")
            await conn.execute("DELETE FROM catalog_open_names")
            await conn.execute("DELETE FROM catalog_artists")
            await conn.executemany(
                "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) VALUES ($1, $2, $3, $4, $5)",
                [
                    ("pop", "adele", "Adele", "A", 90),
                    ("rock", "muse", "Muse", "M", 80),
                ],
            )
            # Capture live answers before 063->064 upgrade simulation
            live_all = await alphabet_artists(conn, 0, 50)
            live_a = await letter_artists(conn, "A", 0, 50)
            live_m = await letter_artists(conn, "M", 0, 50)
            live_letters = await letters(conn)

            # Simulate a 063 installation (before 064 existed) with empty open_names and ready=true
            await conn.execute("DROP TABLE IF EXISTS public.catalog_letter_artists")
            await conn.execute(sql_063)
            await conn.execute("SELECT public.build_catalog_alphabet_artists()")
            assert await conn.fetchval("SELECT ready FROM catalog_alphabet_artists_state") is True

            # Apply 064 directly WITHOUT manually calling build_catalog_alphabet_artists()
            await conn.execute(sql_064)

            assert await alphabet_artists(conn, 0, 50) == live_all
            assert await letter_artists(conn, "A", 0, 50) == live_a
            assert await letter_artists(conn, "M", 0, 50) == live_m
            assert await letters(conn) == live_letters
        finally:
            await conn.close()

    asyncio.run(run())
