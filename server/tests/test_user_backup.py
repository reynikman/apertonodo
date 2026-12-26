"""Nightly backup of user data (R-A25): the same archive as `scripts/backup.sh`.

The Apertono database is excluded from PBS backups — it is restored from a MusicBrainz
dump. Only user-created data cannot be restored. The nightly dump is created not by a separate
command, but by `scripts/backup.sh` itself (FT-034): its archive is verified by `scripts/restore_check.sh`,
and a plain `pg_dump -t` would lose trigger functions, causing restoration to fail. Therefore:

- the `PERSONAL` list in backup.sh stays in sync with the schema: a new table with
  `user_id` (or child via FK) omitted from the list would be silently lost;
  the list itself is wider — `song_alias` and `song_identity` keep song links
  alive after catalog rebuilds;
- restore_check.sh restores the exact same list;
- other schemas are excluded from the archive: during the weekly catalog swap,
  a `catalog_gen_*` schema of tens of gigabytes resides alongside;
- the script ships in the server image — the nightly task runs it from the active
  container, rather than from a host copy that might lag behind code.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg

ROOT = Path(__file__).resolve().parents[2]


def _personal(script: str) -> set[str]:
    match = re.search(
        r"^PERSONAL='([^']*)'", (ROOT / "scripts" / script).read_text(), re.MULTILINE
    )
    assert match, f"no PERSONAL list in scripts/{script}"
    return set(match.group(1).split())


async def _people_tables(conn: asyncpg.Connection) -> set[str]:
    tables = {"users"} | {
        r["table_name"]
        for r in await conn.fetch(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name = 'user_id'"
        )
    }
    edges = await conn.fetch(
        "SELECT conrelid::regclass::text AS child, confrelid::regclass::text AS parent "
        "FROM pg_constraint WHERE contype = 'f' AND connamespace = 'public'::regnamespace"
    )
    grown = True
    while grown:
        children = {e["child"] for e in edges if e["parent"] in tables}
        grown = not children <= tables
        tables |= children
    return tables


async def test_every_table_of_people_is_in_backup_sh(postgres_url: str) -> None:
    from app.migrate import apply

    await apply(postgres_url)
    conn = await asyncpg.connect(postgres_url)
    try:
        expected = await _people_tables(conn)
    finally:
        await conn.close()
    assert {
        "users",
        "user_tokens",
        "web_refresh_sessions",
        "web_access_tokens",
        "listens",
        "playlists",
        "playlist_items",
        "favorites",
    } <= expected
    personal = _personal("backup.sh")
    assert expected <= personal, f"missing from backup.sh: {sorted(expected - personal)}"
    assert "subsonic_catalog_ids" in personal, (
        "subsonic_catalog_ids must be backed up so previously issued OpenSubsonic IDs survive restore"
    )


def test_restore_check_restores_the_same_list() -> None:
    assert _personal("restore_check.sh") == _personal("backup.sh")


def test_backup_script_ships_in_the_server_image() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert re.search(r"^COPY\s+.*\bscripts/backup\.sh\b", dockerfile, re.MULTILINE), (
        "scripts/backup.sh is not copied into server image — nightly task has nowhere to take it from"
    )


async def test_archive_holds_no_other_schema(postgres_url: str, tmp_path: Path) -> None:
    from app.migrate import apply

    name = f"ft445_{os.getpid()}"
    parts = urlsplit(postgres_url)
    scratch = urlunsplit(parts._replace(path=f"/{name}"))
    admin = await asyncpg.connect(postgres_url)
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.execute(
            f"CREATE DATABASE {name} TEMPLATE template0 ENCODING 'UTF8'"
        )
        await apply(scratch)
        conn = await asyncpg.connect(scratch)
        try:
            await conn.execute(
                "CREATE SCHEMA catalog_gen_probe;"
                "CREATE TABLE catalog_gen_probe.song_probe (id int);"
                "INSERT INTO catalog_gen_probe.song_probe VALUES (1);"
            )
        finally:
            await conn.close()

        toc = await asyncio.to_thread(_dump_toc, scratch, tmp_path)
        assert " users " in toc, (
            "no users table in archive — check proves nothing"
        )
        assert " web_refresh_sessions " in toc, (
            "web_refresh_sessions missing from archive"
        )
        assert " web_access_tokens " in toc, (
            "web_access_tokens missing from archive"
        )
        assert " subsonic_catalog_ids " in toc, (
            "subsonic_catalog_ids missing from archive"
        )
        assert "catalog_gen_probe" not in toc, (
            "foreign schema catalog_gen_* got into the archive"
        )
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.close()


async def test_rollback_drill_real_two_databases_and_negative_checks(
    postgres_url: str, tmp_path: Path
) -> None:
    import json

    from app.migrate import apply

    pid = os.getpid()
    src_name = f"drill_src_{pid}"
    tgt_name = f"drill_tgt_{pid}"
    parts = urlsplit(postgres_url)
    src_url = urlunsplit(parts._replace(path=f"/{src_name}"))
    tgt_url = urlunsplit(parts._replace(path=f"/{tgt_name}"))

    admin = await asyncpg.connect(postgres_url)
    try:
        for db in (src_name, tgt_name):
            await admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
            await admin.execute(f"CREATE DATABASE {db} TEMPLATE template0 ENCODING 'UTF8'")

        # 1. Empty migrated source without --seed MUST fail the drill
        await apply(src_url)
        env = dict(os.environ)
        env.pop("DRILL_DATABASE_URL", None)
        env.pop("DATABASE_URL", None)
        env["DRILL_SOURCE_DATABASE_URL"] = src_url
        env["DRILL_TARGET_DATABASE_URL"] = tgt_url
        empty_proc = await asyncio.to_thread(
            subprocess.run,
            ["sh", str(ROOT / "scripts" / "rollback_drill.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert empty_proc.returncode != 0, (
            "rollback_drill.sh must fail when source database has no rows in 065-069 tables"
        )

        # 2. Seeded source -> empty target MUST succeed and verify all 065-069 tables & IDs
        seed_proc = await asyncio.to_thread(
            subprocess.run,
            ["sh", str(ROOT / "scripts" / "rollback_drill.sh"), "--seed"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert seed_proc.returncode == 0, f"stderr:\n{seed_proc.stderr}\nstdout:\n{seed_proc.stdout}"
        payload = json.loads(seed_proc.stdout.strip().splitlines()[-1])
        assert payload["status"] == "completed"
        assert payload["manifest_verified"] is True
        for tbl in (
            "users",
            "user_tokens",
            "subsonic_api_keys",
            "subsonic_scrobbles",
            "subsonic_catalog_ids",
            "web_media_tickets",
            "web_refresh_sessions",
            "web_access_tokens",
        ):
            assert payload["counts"][tbl] >= 1, f"{tbl} missing or empty in drill output"

        # 3. Tampered manifest MUST fail restore_check.sh
        await admin.execute(f"DROP DATABASE IF EXISTS {tgt_name} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {tgt_name} TEMPLATE template0 ENCODING 'UTF8'")
        dump_proc = await asyncio.to_thread(
            subprocess.run,
            [
                "sh",
                str(ROOT / "scripts" / "backup.sh"),
                "--database-url",
                src_url,
                "--directory",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        dump_info = json.loads(dump_proc.stdout.strip().splitlines()[-1])
        manifest_path = Path(dump_info["manifest"])
        tampered = tmp_path / "tampered.manifest.json"

        def _write_tampered_manifest() -> None:
            manifest_text = manifest_path.read_text(encoding="utf-8")
            tampered.write_text(
                manifest_text.replace(
                    f'"total_rows": {dump_info["total_rows"]}',
                    f'"total_rows": {int(dump_info["total_rows"]) + 99}',
                ),
                encoding="utf-8",
            )

        await asyncio.to_thread(_write_tampered_manifest)
        tamper_proc = await asyncio.to_thread(
            subprocess.run,
            [
                "sh",
                str(ROOT / "scripts" / "restore_check.sh"),
                "--archive",
                dump_info["archive"],
                "--manifest",
                str(tampered),
                "--source-database-url",
                src_url,
                "--database-url",
                tgt_url,
                "--require-nonempty",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert tamper_proc.returncode != 0, "restore_check.sh must fail on manifest mismatch"
    finally:
        for db in (src_name, tgt_name):
            await admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        await admin.close()


async def test_restored_subsonic_catalog_ids_resolve_on_large_catalog(
    postgres_url: str, tmp_path: Path
) -> None:
    """P2-09: Previously issued OpenSubsonic IDs survive restore even when catalog_tracks > 5000."""
    import json
    from typing import Any, cast
    from uuid import UUID

    from app.migrate import apply
    from app.subsonic import SubsonicContext
    from app.subsonic_models import deterministic_track_uuid
    from app.subsonic_tracks import resolve_visible_tracks_batch

    pid = os.getpid()
    src_name = f"p209_src_{pid}"
    tgt_name = f"p209_tgt_{pid}"
    parts = urlsplit(postgres_url)
    src_url = urlunsplit(parts._replace(path=f"/{src_name}"))
    tgt_url = urlunsplit(parts._replace(path=f"/{tgt_name}"))
    user_id = UUID("00000000-0000-4000-8000-000000000209")
    ckey = "restore artist|restore anthem"
    track_uuid = deterministic_track_uuid(ckey)

    admin = await asyncpg.connect(postgres_url)
    try:
        for db in (src_name, tgt_name):
            await admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
            await admin.execute(f"CREATE DATABASE {db} TEMPLATE template0 ENCODING 'UTF8'")

        await apply(src_url)
        conn = await asyncpg.connect(src_url)
        try:
            await conn.execute(
                "INSERT INTO users (id, username) VALUES ($1, 'p209-user')",
                user_id,
            )
            await conn.execute(
                "INSERT INTO subsonic_catalog_ids (kind, id, artist_key, album_key, title_key, canonical_key) "
                "VALUES ('track', $1, 'restore artist', '', 'restore anthem', $2)",
                track_uuid,
                ckey,
            )
        finally:
            await conn.close()

        dump_proc = await asyncio.to_thread(
            subprocess.run,
            [
                "sh",
                str(ROOT / "scripts" / "backup.sh"),
                "--database-url",
                src_url,
                "--directory",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        dump_info = json.loads(dump_proc.stdout.strip().splitlines()[-1])

        restore_proc = await asyncio.to_thread(
            subprocess.run,
            [
                "sh",
                str(ROOT / "scripts" / "restore_check.sh"),
                "--archive",
                dump_info["archive"],
                "--manifest",
                dump_info["manifest"],
                "--source-database-url",
                src_url,
                "--database-url",
                tgt_url,
                "--require-nonempty",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert restore_proc.returncode == 0, restore_proc.stderr

        # Recreate catalog & MB schema alongside restored personal + subsonic_catalog_ids tables
        # (simulating catalog rebuild on a restored DB where >5000 catalog_tracks exist).
        tconn = await asyncpg.connect(tgt_url)
        try:
            await tconn.execute(
                """
                CREATE TABLE IF NOT EXISTS catalog_open_names (
                    name text PRIMARY KEY,
                    listed boolean NOT NULL DEFAULT true
                );
                CREATE TABLE IF NOT EXISTS catalog_artists (
                    genre text NOT NULL,
                    artist_key text NOT NULL,
                    name text NOT NULL DEFAULT '',
                    letter text NOT NULL DEFAULT '',
                    popularity integer NOT NULL DEFAULT 0,
                    PRIMARY KEY (genre, artist_key)
                );
                CREATE TABLE IF NOT EXISTS catalog_tracks (
                    artist_key text NOT NULL,
                    title_key text NOT NULL,
                    artist text NOT NULL,
                    title text NOT NULL,
                    weight bigint NOT NULL,
                    PRIMARY KEY (artist_key, title_key)
                );
                CREATE TABLE IF NOT EXISTS mb_release_group (
                    mbid uuid PRIMARY KEY,
                    artist_mbid uuid,
                    title text NOT NULL,
                    primary_type text,
                    secondary_types text[] NOT NULL DEFAULT '{}'::text[],
                    first_date text
                );
                CREATE TABLE IF NOT EXISTS mb_release (
                    mbid uuid PRIMARY KEY,
                    group_mbid uuid NOT NULL,
                    title text NOT NULL,
                    status text,
                    country text,
                    date text
                );
                CREATE TABLE IF NOT EXISTS mb_medium (
                    id bigint PRIMARY KEY,
                    release_mbid uuid NOT NULL,
                    position integer NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mb_track (
                    mbid uuid PRIMARY KEY,
                    medium_id bigint NOT NULL,
                    recording_mbid uuid NOT NULL,
                    position integer NOT NULL,
                    title text NOT NULL,
                    length_ms integer
                );
                """
            )
            await tconn.execute(
                "INSERT INTO catalog_open_names (name, listed) VALUES ('Restore Artist', true) "
                "ON CONFLICT DO NOTHING"
            )
            await tconn.execute(
                "INSERT INTO catalog_tracks (artist, title, artist_key, title_key, weight) "
                "VALUES ('Restore Artist', 'Restore Anthem', 'restore artist', 'restore anthem', 100)"
            )
            await tconn.execute(
                "INSERT INTO catalog_tracks (artist, title, artist_key, title_key, weight) "
                "SELECT 'Filler Artist ' || g, 'Filler Track ' || g, 'filler artist ' || g, 'filler track ' || g, 1 "
                "FROM generate_series(1, 5050) AS g"
            )
        finally:
            await tconn.close()

        ctx = SubsonicContext(
            app=cast(Any, None),
            request=cast(Any, None),
            database_url=tgt_url,
            multi_params={},
            playback=None,
        )
        resolved = await resolve_visible_tracks_batch(ctx, user_id, [str(track_uuid)])
        assert str(track_uuid) in resolved
        assert resolved[str(track_uuid)].canonical_key == ckey
    finally:
        for db in (src_name, tgt_name):
            await admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        await admin.close()


def _dump_toc(url: str, directory: Path) -> str:
    """Archive created by real backup.sh and its table of contents (`pg_restore --list`)."""
    out = subprocess.run(
        [
            "sh",
            str(ROOT / "scripts" / "backup.sh"),
            "--database-url",
            url,
            "--directory",
            str(directory),
        ],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    archives = list(directory.glob("flowtune-backup-*.dump"))
    assert len(archives) == 1, archives
    return subprocess.run(
        [_pg_restore(), "--list", str(archives[0])],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _pg_restore() -> str:
    for candidate in (
        os.environ.get("FLOWTUNE_PG_BIN", ""),
        "/opt/homebrew/opt/postgresql@16/bin",
        "/usr/local/opt/postgresql@16/bin",
        *sorted(str(p) for p in Path("/usr/lib/postgresql").glob("*/bin")),
    ):
        if candidate and (Path(candidate) / "pg_restore").is_file():
            return str(Path(candidate) / "pg_restore")
    raise AssertionError("pg_restore not found — same lookup as in scripts/backup.sh")
