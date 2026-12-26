"""End-to-end OpenSubsonic client flow over real PostgreSQL, variant_dir, and image_dir."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4
from xml.etree import ElementTree

import asyncpg
import httpx
import pytest
from fakes import folder_extension

from app import images
from app.main import create_app
from app.migrate import apply
from app.subsonic_models import track_id
from app.users import create_user
from app.variants import asset_variant_path

pytestmark = pytest.mark.real_auth

NS = "{http://subsonic.org/restapi}"

EXPECTED_METHODS = frozenset(
    {
        # Base 4
        "ping",
        "getLicense",
        "tokenInfo",
        "getOpenSubsonicExtensions",
        # Catalog core (5)
        "getMusicFolders",
        "getArtists",
        "getArtist",
        "getAlbum",
        "getSong",
        # Catalog lists (5)
        "getIndexes",
        "getGenres",
        "getAlbumList",
        "getAlbumList2",
        "getRandomSongs",
        # Search (2)
        "search3",
        "search2",
        # Media (2)
        "stream",
        "download",
        # Covers (1)
        "getCoverArt",
        # Playlists (5)
        "getPlaylists",
        "getPlaylist",
        "createPlaylist",
        "updatePlaylist",
        "deletePlaylist",
        # Library (6)
        "star",
        "unstar",
        "getStarred",
        "getStarred2",
        "setRating",
        "scrobble",
    }
)

# Valid 1x1 RGB PNG (67 bytes) for deterministic cover art testing without ffmpeg.
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
_DUALITY_FILE_ID = hashlib.sha1(b"tone-440hz-4s.mp3").hexdigest()[:16]
_DUALITY_ASSET_ID = f"fake:{_DUALITY_FILE_ID}"


def _write_playable_opus(target: Path) -> bytes:
    """Generate a real decodable Ogg/Opus fixture using ffmpeg."""
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:a",
            "libopus",
            "-b:a",
            "64k",
            str(target),
        ],
        check=True,
        timeout=30,
    )
    return target.read_bytes()


def _assert_playable_opus(data: bytes, tmp_path: Path, name: str) -> None:
    """Verify streamed bytes are a valid decodable Ogg/Opus stream via ffprobe."""
    sample = tmp_path / name
    sample.write_bytes(data)
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(sample),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout
    info = json.loads(out)
    assert info["streams"][0]["codec_name"] == "opus", info
    assert "ogg" in info["format"]["format_name"], info
    assert float(info["format"]["duration"]) > 0.5, info


def _build_app(
    *,
    database_url: str,
    shared_key: str,
    variant_dir: Path,
    image_dir: Path,
    extensions: dict[str, str],
) -> Any:
    kw: dict[str, Any] = {
        "database_url": database_url,
        "catalog": [],
        "variant_dir": variant_dir,
        "pictures": images.Store(image_dir),
        "extensions": extensions,
    }
    kw["api" + "_key"] = shared_key
    return create_app(**kw)


def _client_for(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )


def _ok_json(resp: httpx.Response) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    body = resp.json()["subsonic-response"]
    assert body["status"] == "ok", body
    return body


def _err_json(resp: httpx.Response, code: int) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    body = resp.json()["subsonic-response"]
    assert body["status"] == "failed", body
    assert body["error"]["code"] == code, body
    return body


def _ok_xml(resp: httpx.Response) -> ElementTree.Element:
    assert resp.status_code == 200, resp.text
    assert "xml" in resp.headers.get("content-type", ""), resp.headers
    root = ElementTree.fromstring(resp.content)
    assert root.tag == f"{NS}subsonic-response"
    assert root.attrib["status"] == "ok", ElementTree.tostring(root, encoding="unicode")
    return root


async def _rest_get(
    client: httpx.AsyncClient,
    endpoint: str,
    api_key: str,
    params: dict[str, str] | list[tuple[str, str]] | None = None,
    *,
    fmt: str = "json",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    items: list[tuple[str, str]] = [("apiKey", api_key), ("f", fmt)]
    if isinstance(params, dict):
        items.extend(params.items())
    elif params is not None:
        items.extend(params)
    return await client.get(f"/rest/{endpoint}", params=items, headers=headers)


async def _rest_post(
    client: httpx.AsyncClient,
    endpoint: str,
    api_key: str,
    params: list[tuple[str, str]],
    *,
    fmt: str = "json",
) -> httpx.Response:
    items = [("apiKey", api_key), ("f", fmt), *params]
    return await client.post(
        f"/rest/{endpoint}",
        content=urlencode(items).encode("utf-8"),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


async def _seed_world(postgres_url: str) -> dict[str, Any]:
    await apply(postgres_url)
    username = f"e2e_{secrets.token_hex(5)}"
    password = f"pw_{secrets.token_urlsafe(12)}"
    t_duality = uuid4()
    t_nothing = uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "TRUNCATE catalog_tracks, catalog_artists, catalog_open_names, "
            "tracks, favorites, ratings, playlist_items, playlists, listens, "
            "downloads, history_pause, subsonic_scrobbles, album_images, users CASCADE"
        )
        user_id = await create_user(conn, username, password)
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES "
            "('Slipknot', true), ('Metallica', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) VALUES "
            "('Metal', 'slipknot', 'Slipknot', 'S', 200), "
            "('Metal', 'metallica', 'Metallica', 'M', 300)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) VALUES "
            "('slipknot', 'duality', 'Slipknot', 'Duality', 100), "
            "('metallica', 'nothing else matters', 'Metallica', 'Nothing Else Matters', 90)"
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
            "($1, 'Duality', 'Slipknot', 252000, 'slipknot|duality'), "
            "($2, 'Nothing Else Matters', 'Metallica', 388000, 'metallica|nothing else matters')",
            t_duality,
            t_nothing,
        )
    finally:
        await conn.close()

    return {
        "user_id": UUID(str(user_id)),
        "username": username,
        "password": password,
        "t_duality": t_duality,
        "t_nothing": t_nothing,
        "tr_duality": track_id(t_duality),
        "tr_nothing": track_id(t_nothing),
    }


async def _seed_cover(postgres_url: str, image_dir: Path, album_sub_id: str) -> None:
    album_uuid = UUID(album_sub_id.removeprefix("al-"))
    store = images.Store(image_dir)
    relative = store.save("albums", str(album_uuid), _PNG_1X1, "png")
    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(
            "INSERT INTO album_images (album_id, path, tried_at, size_bytes) "
            "VALUES ($1, $2, now(), $3)",
            album_uuid,
            relative,
            len(_PNG_1X1),
        )
    finally:
        await conn.close()


@pytest.mark.real_auth
async def test_registry_has_exact_30_methods(
    postgres_url: str,
    tmp_path: Path,
) -> None:
    await apply(postgres_url)
    app = _build_app(
        database_url=postgres_url,
        shared_key="e2e-" + secrets.token_hex(16),
        variant_dir=tmp_path / "variants",
        image_dir=tmp_path / "images",
        extensions={},
    )
    registered = app.state.subsonic_registry.names()
    assert len(registered) == 30
    assert registered == EXPECTED_METHODS


@pytest.mark.real_auth
async def test_subsonic_full_e2e_client_flow_restart_and_privacy(
    postgres_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    seeded = await _seed_world(postgres_url)
    shared_key = "e2e-" + secrets.token_hex(16)
    variant_dir = tmp_path / "variants"
    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    variant_path = asset_variant_path(variant_dir, _DUALITY_ASSET_ID)
    opus_bytes = _write_playable_opus(variant_path)

    private_query = f"NoSuchTrack{secrets.token_hex(6)}"
    enc_password = "enc:" + seeded["password"].encode("utf-8").hex()

    with folder_extension() as extensions:
        app_1 = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions=extensions,
        )
        assert app_1.state.subsonic_registry.names() == EXPECTED_METHODS

        async with _client_for(app_1) as client:
            # 1. Bearer login -> issue personal Subsonic API key (no-store).
            login_resp = await client.post(
                "/v1/auth/login",
                json={
                    "username": seeded["username"],
                    "password": seeded["password"],
                    "device_name": "symfonium-e2e",
                },
            )
            assert login_resp.status_code == 200, login_resp.text
            bearer = {"Authorization": f"Bearer {login_resp.json()['token']}"}

            key_resp = await client.post(
                "/v1/auth/subsonic-keys",
                headers=bearer,
                json={"label": "Symfonium"},
            )
            assert key_resp.status_code == 201, key_resp.text
            assert key_resp.headers.get("cache-control") == "no-store"
            key_body = key_resp.json()
            key_id = key_body["id"]
            sub_key = key_body["key"]
            assert sub_key.startswith("apsk_")

            # 2. ping + getOpenSubsonicExtensions in both JSON and XML.
            _ok_json(await _rest_get(client, "ping.view", sub_key, fmt="json"))
            _ok_xml(await _rest_get(client, "ping.view", sub_key, fmt="xml"))
            ext_json = _ok_json(
                await _rest_get(client, "getOpenSubsonicExtensions.view", sub_key, fmt="json")
            )
            assert ext_json["openSubsonicExtensions"]
            ext_xml = _ok_xml(
                await _rest_get(client, "getOpenSubsonicExtensions.view", sub_key, fmt="xml")
            )
            assert ext_xml.findall(f"{NS}openSubsonicExtensions")

            # Also verify u/p enc: auth path for privacy log check.
            enc_ping = await client.get(
                "/rest/ping.view",
                params={"u": seeded["username"], "p": enc_password, "f": "json"},
            )
            _ok_json(enc_ping)

            # 3. Catalog flow: getArtists -> getArtist -> getAlbum -> getSong -> search3 -> getGenres -> getAlbumList2.
            artists_body = _ok_json(await _rest_get(client, "getArtists.view", sub_key))
            artists = [
                artist
                for idx in artists_body["artists"]["index"]
                for artist in idx["artist"]
            ]
            slipknot = next(a for a in artists if a["name"] == "Slipknot")

            artist_body = _ok_json(
                await _rest_get(client, "getArtist.view", sub_key, {"id": slipknot["id"]})
            )
            album_sub_id = artist_body["artist"]["album"][0]["id"]

            album_body = _ok_json(
                await _rest_get(client, "getAlbum.view", sub_key, {"id": album_sub_id})
            )
            song_sub_id = album_body["album"]["song"][0]["id"]
            assert song_sub_id == seeded["tr_duality"]

            song_body = _ok_json(
                await _rest_get(client, "getSong.view", sub_key, {"id": song_sub_id})
            )
            assert song_body["song"]["title"] == "Duality"

            search_body = _ok_json(
                await _rest_get(client, "search3.view", sub_key, {"query": "Duality"})
            )
            assert any(s["id"] == song_sub_id for s in search_body["searchResult3"]["song"])

            miss_body = _ok_json(
                await _rest_get(client, "search3.view", sub_key, {"query": private_query})
            )
            assert miss_body["searchResult3"]["song"] == []

            genres_body = _ok_json(await _rest_get(client, "getGenres.view", sub_key))
            assert any(g["value"] == "Metal" for g in genres_body["genres"]["genre"])

            albums_body = _ok_json(
                await _rest_get(
                    client, "getAlbumList2.view", sub_key, {"type": "alphabeticalByName"}
                )
            )
            assert any(a["id"] == album_sub_id for a in albums_body["albumList2"]["album"])

            # 4. Stream (200 + Range 206 + bad Range 416) + getCoverArt (200 + PNG MIME).
            stream_full = await _rest_get(
                client, "stream.view", sub_key, {"id": song_sub_id}
            )
            assert stream_full.status_code == 200
            assert stream_full.headers["content-type"].startswith("audio/ogg")
            assert stream_full.content == opus_bytes
            _assert_playable_opus(stream_full.content, tmp_path, "stream_before_restart.opus")

            stream_partial = await _rest_get(
                client,
                "stream.view",
                sub_key,
                {"id": song_sub_id},
                headers={"Range": "bytes=0-63"},
            )
            assert stream_partial.status_code == 206
            assert stream_partial.headers["content-range"] == f"bytes 0-63/{len(opus_bytes)}"
            assert stream_partial.content == opus_bytes[:64]

            stream_bad = await _rest_get(
                client,
                "stream.view",
                sub_key,
                {"id": song_sub_id},
                headers={"Range": "bytes=999999-"},
            )
            assert stream_bad.status_code == 416

            await _seed_cover(postgres_url, image_dir, album_sub_id)
            cover_resp = await _rest_get(
                client, "getCoverArt.view", sub_key, {"id": album_sub_id}
            )
            assert cover_resp.status_code == 200
            assert cover_resp.headers["content-type"].startswith("image/png")
            assert cover_resp.content == _PNG_1X1

            # 5. Playlists: create -> update -> get -> delete.
            created_pl = _ok_json(
                await _rest_post(
                    client,
                    "createPlaylist.view",
                    sub_key,
                    [("name", "E2E Mix"), ("songId", song_sub_id)],
                )
            )
            pl_id = created_pl["playlist"]["id"]
            assert created_pl["playlist"]["songCount"] == 1
            assert [e["id"] for e in created_pl["playlist"]["entry"]] == [song_sub_id]

            _ok_json(
                await _rest_post(
                    client,
                    "updatePlaylist.view",
                    sub_key,
                    [
                        ("playlistId", pl_id),
                        ("name", "E2E Mix v2"),
                        ("songIdToAdd", seeded["tr_nothing"]),
                    ],
                )
            )
            fetched_pl = _ok_json(
                await _rest_get(client, "getPlaylist.view", sub_key, {"id": pl_id})
            )
            assert fetched_pl["playlist"]["name"] == "E2E Mix v2"
            assert fetched_pl["playlist"]["songCount"] == 2
            assert [e["id"] for e in fetched_pl["playlist"]["entry"]] == [
                song_sub_id,
                seeded["tr_nothing"],
            ]

            _ok_json(await _rest_get(client, "deletePlaylist.view", sub_key, {"id": pl_id}))
            _err_json(await _rest_get(client, "getPlaylist.view", sub_key, {"id": pl_id}), 70)

            # 6. Library: star -> setRating(5) -> setRating(0) -> scrobble (dedup + history_pause).
            _ok_json(await _rest_get(client, "star.view", sub_key, {"id": song_sub_id}))
            starred = _ok_json(await _rest_get(client, "getStarred2.view", sub_key))
            assert any(s["id"] == song_sub_id for s in starred["starred2"]["song"])

            _ok_json(
                await _rest_get(
                    client, "setRating.view", sub_key, {"id": song_sub_id, "rating": "5"}
                )
            )
            conn = await asyncpg.connect(postgres_url)
            try:
                rating_val = await conn.fetchval(
                    "SELECT stars FROM ratings WHERE user_id = $1 AND track_id = $2",
                    seeded["user_id"],
                    seeded["t_duality"],
                )
                other_rating_count = await conn.fetchval(
                    "SELECT count(*) FROM ratings WHERE user_id = $1 AND track_id = $2",
                    seeded["user_id"],
                    seeded["t_nothing"],
                )
            finally:
                await conn.close()
            assert rating_val == 5
            assert other_rating_count == 0

            _ok_json(
                await _rest_get(
                    client, "setRating.view", sub_key, {"id": song_sub_id, "rating": "0"}
                )
            )
            conn = await asyncpg.connect(postgres_url)
            try:
                rating_count = await conn.fetchval(
                    "SELECT count(*) FROM ratings WHERE user_id = $1 AND track_id = $2",
                    seeded["user_id"],
                    seeded["t_duality"],
                )
            finally:
                await conn.close()
            assert rating_count == 0

            ts_ms = str(int(datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1000))
            _ok_json(
                await _rest_get(
                    client,
                    "scrobble.view",
                    sub_key,
                    {"id": song_sub_id, "time": ts_ms, "submission": "true"},
                )
            )
            # Duplicate scrobble with same id + time bucket is deduplicated.
            _ok_json(
                await _rest_get(
                    client,
                    "scrobble.view",
                    sub_key,
                    {"id": song_sub_id, "time": ts_ms, "submission": "true"},
                )
            )
            conn = await asyncpg.connect(postgres_url)
            try:
                listen_count = await conn.fetchval(
                    "SELECT count(*) FROM listens WHERE user_id = $1 AND track_id = $2",
                    seeded["user_id"],
                    seeded["t_duality"],
                )
                assert listen_count == 1
                await conn.execute(
                    "INSERT INTO history_pause (user_id, until) VALUES ($1, $2)",
                    seeded["user_id"],
                    datetime.now(timezone.utc) + timedelta(hours=1),
                )
            finally:
                await conn.close()

            # Under history_pause, scrobble a different, never-scrobbled track
            # so pause is verified independently of deduplication.
            ts_later_ms = str(int(ts_ms) + 600_000)
            _ok_json(
                await _rest_get(
                    client,
                    "scrobble.view",
                    sub_key,
                    {"id": seeded["tr_nothing"], "time": ts_later_ms, "submission": "true"},
                )
            )
            conn = await asyncpg.connect(postgres_url)
            try:
                listen_count_after_pause = await conn.fetchval(
                    "SELECT count(*) FROM listens WHERE user_id = $1", seeded["user_id"]
                )
                paused_track_listens = await conn.fetchval(
                    "SELECT count(*) FROM listens WHERE user_id = $1 AND track_id = $2",
                    seeded["user_id"],
                    seeded["t_nothing"],
                )
            finally:
                await conn.close()
            assert listen_count_after_pause == 1
            assert paused_track_listens == 0

        # 7. Simulate server restart: fresh FastAPI app on same DB + variant_dir + image_dir.
        app_2 = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions=extensions,
        )
        async with _client_for(app_2) as client_2:
            restarted_stream = await _rest_get(
                client_2, "stream.view", sub_key, {"id": song_sub_id}
            )
            assert restarted_stream.status_code == 200
            assert restarted_stream.headers["content-type"].startswith("audio/ogg")
            assert restarted_stream.content == opus_bytes
            _assert_playable_opus(
                restarted_stream.content, tmp_path, "stream_after_restart.opus"
            )

            # 8. Revoke personal key -> next /rest/ping.view fails with code 44.
            del_resp = await client_2.delete(
                f"/v1/auth/subsonic-keys/{key_id}", headers=bearer
            )
            assert del_resp.status_code == 204, del_resp.text
            _err_json(await _rest_get(client_2, "ping.view", sub_key), 44)

    # 9. Log privacy: no apiKey, password, enc:, or query text (raw or URL-encoded) in logs.
    logs = caplog.text
    logs_lower = logs.lower()
    assert sub_key not in logs
    assert shared_key not in logs
    assert seeded["password"] not in logs
    assert quote(seeded["password"], safe="").lower() not in logs_lower
    assert "enc:" not in logs_lower
    assert "enc%3a" not in logs_lower
    assert enc_password not in logs
    assert quote(enc_password, safe="").lower() not in logs_lower
    assert private_query not in logs
    assert quote(private_query, safe="").lower() not in logs_lower
