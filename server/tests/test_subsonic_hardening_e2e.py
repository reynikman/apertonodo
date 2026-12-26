"""End-to-end tests for Astra pre-prod hardening fixes (P0-1, P1-1, P1-2, P1-3)."""

from __future__ import annotations

import hashlib
import json
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import uvicorn
from fakes import folder_extension
from fake_extension import AUDIO as _FAKE_AUDIO_DIR
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

import app.subsonic_tracks as st_mod
from app import images
from app.main import create_app
from app.migrate import apply
from app.subsonic_models import album_id, deterministic_track_uuid, parse_track_id
from app.users import create_user
from app.variants import asset_variant_path, read_asset_version, write_asset_version

pytestmark = pytest.mark.real_auth

_DUALITY_FILE_ID = hashlib.sha1(b"tone-440hz-4s.mp3").hexdigest()[:16]
_DUALITY_ASSET_ID = f"fake:{_DUALITY_FILE_ID}"
_TRUNCATE_SQL = (
    "TRUNCATE subsonic_catalog_ids, catalog_tracks, catalog_artists, catalog_open_names, "
    "tracks, mb_track, mb_medium, mb_release, mb_release_group, "
    "favorites, ratings, playlist_items, playlists, listens, downloads, "
    "history_pause, subsonic_scrobbles, album_images, users CASCADE"
)


def _ffmpeg_audio(target: Path, *, frequency: int, duration: float, codec_args: list[str]) -> bytes:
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
            f"sine=frequency={frequency}:duration={duration}",
            *codec_args,
            str(target),
        ],
        check=True,
        timeout=30,
    )
    return target.read_bytes()


def _write_opus(target: Path, *, frequency: int = 440, duration: float = 1.0) -> bytes:
    return _ffmpeg_audio(
        target,
        frequency=frequency,
        duration=duration,
        codec_args=["-c:a", "libopus", "-b:a", "64k"],
    )


def _write_flac(target: Path, *, frequency: int = 880, duration: float = 1.2) -> bytes:
    return _ffmpeg_audio(
        target,
        frequency=frequency,
        duration=duration,
        codec_args=["-c:a", "flac"],
    )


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


async def _rest_get(
    client: httpx.AsyncClient,
    endpoint: str,
    sub_key: str,
    params: dict[str, str] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    items: list[tuple[str, str]] = [("apiKey", sub_key), ("f", "json")]
    if params:
        items.extend(params.items())
    return await client.get(f"/rest/{endpoint}", params=items, headers=headers)


async def _rest_post(
    client: httpx.AsyncClient,
    endpoint: str,
    sub_key: str,
    params: list[tuple[str, str]],
) -> httpx.Response:
    items = [("apiKey", sub_key), ("f", "json"), *params]
    return await client.post(
        f"/rest/{endpoint}",
        content=urlencode(items).encode("utf-8"),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


async def _issue_subsonic_key(client: httpx.AsyncClient, username: str, password: str) -> str:
    login_resp = await client.post(
        "/v1/auth/login",
        json={"username": username, "password": password, "device_name": "hardening-e2e"},
    )
    assert login_resp.status_code == 200, login_resp.text
    bearer = {"Authorization": f"Bearer {login_resp.json()['token']}"}
    key_resp = await client.post(
        "/v1/auth/subsonic-keys",
        headers=bearer,
        json={"label": "HardeningE2E"},
    )
    assert key_resp.status_code == 201, key_resp.text
    sub_key = str(key_resp.json()["key"])
    assert sub_key.startswith("apsk_")
    return sub_key


async def _seed_catalog(
    postgres_url: str,
    *,
    with_tracks_row: bool = False,
    with_mb_album: bool = False,
) -> dict[str, Any]:
    await apply(postgres_url)
    username = f"h_e2e_{secrets.token_hex(5)}"
    password = f"pw_{secrets.token_urlsafe(12)}"
    track_uuid = uuid4()
    rg_uuid = uuid4()
    rel_uuid = uuid4()
    mt_uuid = uuid4()

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(_TRUNCATE_SQL)
        user_id = await create_user(conn, username, password)
        await conn.execute(
            "INSERT INTO catalog_open_names (name, listed) VALUES ('Slipknot', true)"
        )
        await conn.execute(
            "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) VALUES "
            "('Metal', 'slipknot', 'Slipknot', 'S', 200)"
        )
        await conn.execute(
            "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) VALUES "
            "('slipknot', 'duality', 'Slipknot', 'Duality', 100)"
        )
        if with_tracks_row:
            await conn.execute(
                "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) VALUES "
                "($1, 'Duality', 'Slipknot', 252000, 'slipknot|duality')",
                track_uuid,
            )
        if with_mb_album:
            assert with_tracks_row, "mb_track links to tracks.id"
            await conn.execute(
                "INSERT INTO mb_release_group (mbid, title, primary_type, first_date) VALUES "
                "($1, 'Vol. 3: (The Subliminal Verses)', 'Album', '2004-05-25')",
                rg_uuid,
            )
            await conn.execute(
                "INSERT INTO mb_release (mbid, group_mbid, title, status, country, date) VALUES "
                "($1, $2, 'Vol. 3: (The Subliminal Verses)', 'Official', 'US', '2004-05-25')",
                rel_uuid,
                rg_uuid,
            )
            await conn.execute(
                "INSERT INTO mb_medium (id, release_mbid, position, format) VALUES "
                "(1001, $1, 1, 'CD')",
                rel_uuid,
            )
            await conn.execute(
                "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) "
                "VALUES ($1, 1001, $2, 4, 'Duality', 252000)",
                mt_uuid,
                track_uuid,
            )
    finally:
        await conn.close()

    return {
        "user_id": UUID(str(user_id)),
        "username": username,
        "password": password,
        "track_uuid": track_uuid if with_tracks_row else deterministic_track_uuid("slipknot|duality"),
        "rg_uuid": rg_uuid,
    }


@contextmanager
def _run_versioned_extension(state: dict[str, Any]) -> Iterator[str]:
    ext = FastAPI()

    @ext.post("/v1/find")
    async def find() -> JSONResponse:
        return JSONResponse(
            {
                "items": [
                    {
                        "id": state["file_id"],
                        "title": "Duality",
                        "artist": "Slipknot",
                        "confidence": 1.0,
                        "quality": "lossless",
                    }
                ]
            }
        )

    @ext.post("/v1/prepare")
    async def prepare() -> JSONResponse:
        return JSONResponse(
            {
                "state": "ready",
                "format": state["format"],
                "file_version": state["file_version"],
            }
        )

    @ext.get("/v1/files/{fid}")
    async def get_file(fid: str, request: Request) -> Response:
        assert fid == state["file_id"]
        body: bytes = state["body"]
        headers = {"X-Apertono-File-Version": state["file_version"]}
        media_type = state["content_type"]
        range_hdr = request.headers.get("range")
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr.removeprefix("bytes=").split(",")[0]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s) if start_s else 0
            end = min(int(end_s) if end_s else len(body) - 1, len(body) - 1)
            headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
            headers["Accept-Ranges"] = "bytes"
            return Response(content=body[start : end + 1], status_code=206, media_type=media_type, headers=headers)
        return Response(content=body, status_code=200, media_type=media_type, headers=headers)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(ext, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started:
        assert time.monotonic() < deadline, "versioned extension failed to start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.real_auth
async def test_p0_1_catalog_only_track_streams_and_downloads_without_tracks_row(
    postgres_url: str,
    tmp_path: Path,
) -> None:
    """P0-1: track in catalog_tracks + catalog_open_names without tracks row streams and downloads."""
    seeded = await _seed_catalog(postgres_url, with_tracks_row=False)
    conn = await asyncpg.connect(postgres_url)
    try:
        assert await conn.fetchval("SELECT count(*) FROM tracks") == 0
    finally:
        await conn.close()

    variant_dir = tmp_path / "variants"
    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    opus_bytes = _write_opus(asset_variant_path(variant_dir, _DUALITY_ASSET_ID))
    raw_mp3_bytes = (_FAKE_AUDIO_DIR / "tone-440hz-4s.mp3").read_bytes()
    shared_key = "h-" + secrets.token_hex(16)

    with folder_extension() as extensions:
        app = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions=extensions,
        )
        async with _client_for(app) as client:
            sub_key = await _issue_subsonic_key(client, seeded["username"], seeded["password"])
            search_body = _ok_json(
                await _rest_get(client, "search3.view", sub_key, {"query": "Duality"})
            )
            songs = search_body["searchResult3"]["song"]
            assert len(songs) == 1
            song_id = songs[0]["id"]
            assert parse_track_id(song_id) == seeded["track_uuid"]

            stream_resp = await _rest_get(client, "stream.view", sub_key, {"id": song_id})
            assert stream_resp.status_code == 200
            assert stream_resp.headers["content-type"].startswith("audio/ogg")
            assert stream_resp.content == opus_bytes

            download_resp = await _rest_get(client, "download.view", sub_key, {"id": song_id})
            assert download_resp.status_code == 200
            assert "attachment" in download_resp.headers.get("content-disposition", "")
            assert download_resp.headers["content-type"].startswith("audio/mpeg")
            assert download_resp.content == raw_mp3_bytes


@pytest.mark.real_auth
async def test_p1_2_file_version_change_invalidates_opus_and_changes_etag_and_bytes(
    postgres_url: str,
    tmp_path: Path,
) -> None:
    """P1-2: changing file_version (hash:1 -> hash:2) invalidates stale Opus, ETag, and bytes."""
    seeded = await _seed_catalog(postgres_url, with_tracks_row=False)
    variant_dir = tmp_path / "variants"
    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    file_id = "duality-v-id"
    asset_id = f"ver:{file_id}"
    opus_path = asset_variant_path(variant_dir, asset_id)
    opus_v1 = _write_opus(opus_path, frequency=440, duration=1.0)
    write_asset_version(variant_dir, asset_id, "hash:1")
    flac_v2 = _write_flac(tmp_path / "duality_v2.flac", frequency=880, duration=1.2)
    assert flac_v2 != opus_v1

    state: dict[str, Any] = {
        "file_id": file_id,
        "format": "flac",
        "content_type": "audio/flac",
        "file_version": "hash:1",
        "body": _write_flac(tmp_path / "duality_v1.flac", frequency=440, duration=1.0),
    }
    shared_key = "h-" + secrets.token_hex(16)

    with _run_versioned_extension(state) as url:
        app = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions={"ver": url},
        )
        async with _client_for(app) as client:
            sub_key = await _issue_subsonic_key(client, seeded["username"], seeded["password"])
            search_body = _ok_json(
                await _rest_get(client, "search3.view", sub_key, {"query": "Duality"})
            )
            song_id = search_body["searchResult3"]["song"][0]["id"]

            resp_v1 = await _rest_get(client, "stream.view", sub_key, {"id": song_id})
            assert resp_v1.status_code == 200
            assert resp_v1.headers["content-type"].startswith("audio/ogg")
            etag_v1 = resp_v1.headers["etag"]
            assert "fv:hash:1" in etag_v1
            assert resp_v1.content == opus_v1

            state["file_version"] = "hash:2"
            state["body"] = flac_v2

            resp_v2 = await _rest_get(
                client,
                "stream.view",
                sub_key,
                {"id": song_id},
                headers={"Range": "bytes=0-63", "If-Range": etag_v1},
            )
            assert resp_v2.status_code == 200
            assert resp_v2.headers["content-type"].startswith("audio/flac")
            etag_v2 = resp_v2.headers["etag"]
            assert "fv:hash:2" in etag_v2
            assert etag_v2 != etag_v1
            assert resp_v2.content == flac_v2
            assert resp_v2.content != opus_v1
            assert not opus_path.exists()
            assert read_asset_version(variant_dir, asset_id) is None
            assert app.state.asset_versions[asset_id] == "hash:2"


@pytest.mark.real_auth
async def test_p1_3_playlist_preserves_mb_release_group_album_id_and_get_album_succeeds(
    postgres_url: str,
    tmp_path: Path,
) -> None:
    """P1-3: getPlaylist returns the same real release-group albumId as search3, and getAlbum works."""
    seeded = await _seed_catalog(postgres_url, with_tracks_row=True, with_mb_album=True)
    expected_album_id = album_id(seeded["rg_uuid"])
    variant_dir = tmp_path / "variants"
    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    shared_key = "h-" + secrets.token_hex(16)

    with folder_extension() as extensions:
        app = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions=extensions,
        )
        async with _client_for(app) as client:
            sub_key = await _issue_subsonic_key(client, seeded["username"], seeded["password"])
            search_body = _ok_json(
                await _rest_get(client, "search3.view", sub_key, {"query": "Duality"})
            )
            search_song = search_body["searchResult3"]["song"][0]
            assert search_song["albumId"] == expected_album_id

            created = _ok_json(
                await _rest_post(
                    client,
                    "createPlaylist.view",
                    sub_key,
                    [("name", "MB Album Mix"), ("songId", search_song["id"])],
                )
            )
            pl_id = created["playlist"]["id"]

            playlist_body = _ok_json(
                await _rest_get(client, "getPlaylist.view", sub_key, {"id": pl_id})
            )
            pl_entry = playlist_body["playlist"]["entry"][0]
            assert pl_entry["id"] == search_song["id"]
            assert pl_entry["albumId"] == search_song["albumId"] == expected_album_id

            album_body = _ok_json(
                await _rest_get(client, "getAlbum.view", sub_key, {"id": pl_entry["albumId"]})
            )
            assert album_body["album"]["id"] == expected_album_id
            assert album_body["album"]["name"] == "Vol. 3: (The Subliminal Verses)"
            assert any(s["id"] == search_song["id"] for s in album_body["album"]["song"])


def _iter_plan_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _iter_plan_nodes(child)


async def _assert_o1_catalog_resolution(
    connect: Any,
    postgres_url: str,
    captured: list[tuple[str, tuple[Any, ...]]],
    *,
    label: str,
) -> None:
    assert not any("LIMIT 5001" in q for q, _ in captured), f"{label}: hit small-DB fallback"
    select_calls = [
        (q, args)
        for q, args in captured
        if q.lstrip().upper().startswith(("SELECT", "WITH"))
        and ("subsonic_catalog_ids" in q or "catalog_tracks" in q)
    ]
    assert any("subsonic_catalog_ids" in q for q, _ in select_calls), (
        f"{label}: expected subsonic_catalog_ids lookup, got {[q for q, _ in captured]}"
    )

    saw_cache_node = False
    saw_catalog_node = False
    conn = await connect(postgres_url)
    try:
        for query, args in select_calls:
            sql = query.strip().rstrip(";")
            raw_plan = await conn.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", *args)
            plan_doc = json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
            for node in _iter_plan_nodes(plan_doc[0]["Plan"]):
                rel = node.get("Relation Name")
                if rel not in {"subsonic_catalog_ids", "catalog_tracks"}:
                    continue
                if rel == "subsonic_catalog_ids":
                    saw_cache_node = True
                else:
                    saw_catalog_node = True
                node_type = node.get("Node Type", "")
                total_rows = node.get("Actual Rows", 0) * max(node.get("Actual Loops", 1), 1)
                removed = node.get("Rows Removed by Filter", 0) * max(node.get("Actual Loops", 1), 1)
                assert node_type != "Seq Scan", f"{label}: linear Seq Scan on {rel}: {node}"
                assert total_rows <= 10, f"{label}: scanned {total_rows} rows from {rel}: {node}"
                assert removed <= 10, f"{label}: filtered {removed} rows from {rel}: {node}"
    finally:
        await conn.close()
    assert saw_cache_node, f"{label}: EXPLAIN plan never scanned subsonic_catalog_ids index"
    assert saw_catalog_node, f"{label}: EXPLAIN plan never probed catalog_tracks index"


@pytest.mark.real_auth
async def test_p1_1_restart_resolves_catalog_track_via_subsonic_catalog_ids_o1(
    postgres_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1: after create_app restart on same DB, repeated getSong/stream resolve via subsonic_catalog_ids in O(1)."""
    seeded = await _seed_catalog(postgres_url, with_tracks_row=False)
    variant_dir = tmp_path / "variants"
    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    opus_bytes = _write_opus(asset_variant_path(variant_dir, _DUALITY_ASSET_ID))
    shared_key = "h-" + secrets.token_hex(16)

    with folder_extension() as extensions:
        app_1 = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions=extensions,
        )
        async with _client_for(app_1) as client_1:
            sub_key = await _issue_subsonic_key(client_1, seeded["username"], seeded["password"])
            search_body = _ok_json(
                await _rest_get(client_1, "search3.view", sub_key, {"query": "Duality"})
            )
            song_id = search_body["searchResult3"]["song"][0]["id"]

            first_song = _ok_json(
                await _rest_get(client_1, "getSong.view", sub_key, {"id": song_id})
            )
            assert first_song["song"]["id"] == song_id
            assert first_song["song"]["title"] == "Duality"
            assert first_song["song"]["artist"] == "Slipknot"

            first_stream = await _rest_get(client_1, "stream.view", sub_key, {"id": song_id})
            assert first_stream.status_code == 200
            assert first_stream.headers["content-type"].startswith("audio/ogg")
            assert first_stream.content == opus_bytes

        song_uuid = parse_track_id(song_id)
        assert song_uuid == seeded["track_uuid"]
        conn = await asyncpg.connect(postgres_url)
        try:
            assert await conn.fetchval("SELECT count(*) FROM tracks") == 0
            row = await conn.fetchrow(
                "SELECT kind, artist_key, title_key, canonical_key "
                "FROM subsonic_catalog_ids WHERE kind = 'track' AND id = $1",
                song_uuid,
            )
            assert row is not None
            assert row["artist_key"] == "slipknot"
            assert row["title_key"] == "duality"
            assert row["canonical_key"] == "slipknot|duality"

            # Add >5000 catalog_tracks rows (under the same open artist) and bulk cache rows so:
            # - the <=5000 small-DB fallback cannot satisfy the lookup, and
            # - any linear scan over catalog_tracks or subsonic_catalog_ids shows up in EXPLAIN.
            await conn.execute(
                "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
                "SELECT 'slipknot', 'filler_' || g, 'Slipknot', 'Filler ' || g, 1 "
                "FROM generate_series(1, 10000) AS g"
            )
            await conn.execute(
                "INSERT INTO subsonic_catalog_ids (kind, id, artist_key, album_key, title_key, canonical_key) "
                "SELECT 'track', md5('filler-id-' || g)::uuid, 'filler_' || g, '', 't_' || g, "
                "'filler_' || g || '|t_' || g "
                "FROM generate_series(1, 2000) AS g "
                "ON CONFLICT (kind, id) DO NOTHING"
            )
            await conn.execute(
                "ANALYZE subsonic_catalog_ids, catalog_tracks, catalog_open_names, "
                "tracks, favorites, ratings, playlist_items, playlists, listens, downloads"
            )
        finally:
            await conn.close()

        # Simulate server restart on the exact same DB, variant_dir, image_dir, and extensions.
        app_2 = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions=extensions,
        )

        captured: list[tuple[str, tuple[Any, ...]]] = []
        orig_connect = asyncpg.connect

        class _SpyConn:
            def __init__(self, inner: asyncpg.Connection) -> None:
                self._inner = inner

            async def fetch(self, query: str, *args: Any, **kwargs: Any) -> Any:
                captured.append((query, args))
                return await self._inner.fetch(query, *args, **kwargs)

            async def fetchrow(self, query: str, *args: Any, **kwargs: Any) -> Any:
                captured.append((query, args))
                return await self._inner.fetchrow(query, *args, **kwargs)

            async def fetchval(self, query: str, *args: Any, **kwargs: Any) -> Any:
                captured.append((query, args))
                return await self._inner.fetchval(query, *args, **kwargs)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        async def _spy_connect(*args: Any, **kwargs: Any) -> Any:
            return _SpyConn(await orig_connect(*args, **kwargs))

        monkeypatch.setattr(asyncpg, "connect", _spy_connect)

        async with _client_for(app_2) as client_2:
            song_body = _ok_json(
                await _rest_get(client_2, "getSong.view", sub_key, {"id": song_id})
            )
            assert song_body["song"]["id"] == song_id
            assert song_body["song"]["title"] == "Duality"
            assert song_body["song"]["artist"] == "Slipknot"
            await _assert_o1_catalog_resolution(
                orig_connect, postgres_url, captured, label="getSong.view"
            )

            captured.clear()
            stream_resp = await _rest_get(client_2, "stream.view", sub_key, {"id": song_id})
            assert stream_resp.status_code == 200
            assert stream_resp.headers["content-type"].startswith("audio/ogg")
            assert stream_resp.content == opus_bytes
            await _assert_o1_catalog_resolution(
                orig_connect, postgres_url, captured, label="stream.view"
            )


@contextmanager
def _run_multi_track_extension(
    tracks: list[tuple[str, str, str]],
    mp3_bytes: bytes,
    find_calls: list[tuple[str, str]],
) -> Iterator[str]:
    by_artist = {artist.casefold(): (fid, artist, title) for fid, artist, title in tracks}
    by_id = {fid: (artist, title) for fid, artist, title in tracks}
    ext = FastAPI()

    @ext.get("/v1/info")
    async def info() -> dict[str, Any]:
        return {"api": 1, "name": "norm", "version": "0", "kind": "music", "features": []}

    @ext.post("/v1/find")
    async def find(request: Request) -> JSONResponse:
        payload = await request.json()
        track = payload.get("track") or {}
        artist = str(track.get("artist") or "")
        title = str(track.get("title") or "")
        find_calls.append((artist, title))
        match = by_artist.get(artist.casefold())
        if match is None:
            return JSONResponse({"items": []})
        fid, matched_artist, matched_title = match
        return JSONResponse(
            {
                "items": [
                    {
                        "id": fid,
                        "title": matched_title,
                        "artist": matched_artist,
                        "confidence": 1.0,
                        "quality": "mp3",
                    }
                ]
            }
        )

    @ext.post("/v1/prepare")
    async def prepare(request: Request) -> JSONResponse:
        payload = await request.json()
        fid = str(payload.get("id") or "")
        assert fid in by_id
        return JSONResponse(
            {
                "state": "ready",
                "format": "mp3",
                "file_version": f"{fid}:1",
            }
        )

    @ext.get("/v1/files/{fid}")
    async def get_file(fid: str) -> Response:
        assert fid in by_id
        return Response(
            content=mp3_bytes,
            status_code=200,
            media_type="audio/mpeg",
            headers={"X-Apertono-File-Version": f"{fid}:1"},
        )

    host = "127.0.0.1"
    sock = socket.socket()
    sock.bind((host, 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(ext, host=host, port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started:
        assert time.monotonic() < deadline, "multi-track extension failed to start"
        time.sleep(0.02)
    try:
        yield f"http://{host}:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.real_auth
async def test_w3a_h4a_normalized_open_names_stream_and_download(
    postgres_url: str,
    tmp_path: Path,
) -> None:
    """W3A-H4A: search3 -> stream & download succeed for Queen, AC/DC, Simon & Garfunkel, Ёлка."""
    await apply(postgres_url)
    username = f"h4a_{secrets.token_hex(5)}"
    password = f"pw_{secrets.token_urlsafe(12)}"
    cases = [
        ("Queen", "queen", "Bohemian Rhapsody", "bohemian rhapsody", "Rock"),
        ("AC/DC", "ac dc", "Thunderstruck", "thunderstruck", "Hard Rock"),
        (
            "Simon & Garfunkel",
            "simon and garfunkel",
            "The Sound of Silence",
            "the sound of silence",
            "Folk",
        ),
        ("Ёлка", "елка", "Прованс", "прованс", "Pop"),
    ]
    ext_tracks = [
        (hashlib.sha1(f"{akey}|{tkey}".encode()).hexdigest()[:16], artist, title)
        for artist, akey, title, tkey, _ in cases
    ]

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(_TRUNCATE_SQL)
        await create_user(conn, username, password)
        for artist, akey, title, tkey, genre in cases:
            await conn.execute(
                "INSERT INTO catalog_open_names (name, listed) VALUES ($1, true)",
                artist,
            )
            await conn.execute(
                "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) "
                "VALUES ($1, $2, $3, $4, 150)",
                genre,
                akey,
                artist,
                artist[0],
            )
            await conn.execute(
                "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
                "VALUES ($1, $2, $3, $4, 100)",
                akey,
                tkey,
                artist,
                title,
            )
        assert await conn.fetchval("SELECT count(*) FROM tracks") == 0
    finally:
        await conn.close()

    variant_dir = tmp_path / "variants"
    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    raw_mp3_bytes = (_FAKE_AUDIO_DIR / "tone-440hz-4s.mp3").read_bytes()
    opus_bytes = _write_opus(tmp_path / "shared.opus")
    for fid, _, _ in ext_tracks:
        asset_id = f"norm:{fid}"
        vpath = asset_variant_path(variant_dir, asset_id)
        vpath.parent.mkdir(parents=True, exist_ok=True)
        vpath.write_bytes(opus_bytes)
        write_asset_version(variant_dir, asset_id, f"{fid}:1")

    shared_key = "h4a-" + secrets.token_hex(16)
    find_calls: list[tuple[str, str]] = []
    with _run_multi_track_extension(ext_tracks, raw_mp3_bytes, find_calls) as ext_url:
        app = _build_app(
            database_url=postgres_url,
            shared_key=shared_key,
            variant_dir=variant_dir,
            image_dir=image_dir,
            extensions={"norm": ext_url},
        )
        async with _client_for(app) as client:
            sub_key = await _issue_subsonic_key(client, username, password)
            song_ids: list[tuple[str, str, str]] = []
            for artist, akey, title, tkey, _ in cases:
                search_body = _ok_json(
                    await _rest_get(client, "search3.view", sub_key, {"query": title})
                )
                songs = search_body["searchResult3"]["song"]
                assert len(songs) == 1, (artist, songs)
                song_id = songs[0]["id"]
                assert parse_track_id(song_id) == deterministic_track_uuid(f"{akey}|{tkey}")
                song_ids.append((artist, title, song_id))

            # Warm path: subsonic_catalog_ids populated by search3
            for artist, _title, song_id in song_ids:
                before = len(find_calls)
                stream_resp = await _rest_get(client, "stream.view", sub_key, {"id": song_id})
                assert stream_resp.status_code == 200, (artist, stream_resp.text)
                assert stream_resp.headers["content-type"].startswith("audio/ogg"), artist
                assert stream_resp.content == opus_bytes
                assert len(find_calls) > before, f"{artist} did not reach _select_extension"

                download_resp = await _rest_get(client, "download.view", sub_key, {"id": song_id})
                assert download_resp.status_code == 200, (artist, download_resp.text)
                assert download_resp.headers["content-type"].startswith("audio/mpeg"), artist
                assert "attachment" in download_resp.headers.get("content-disposition", "")
                assert download_resp.content == raw_mp3_bytes

            # Cold path: clear subsonic_catalog_ids to verify _SMALL_DB_CATALOG_KEYS_SQL too
            conn = await asyncpg.connect(postgres_url)
            try:
                await conn.execute("DELETE FROM subsonic_catalog_ids")
            finally:
                await conn.close()

            for artist, _, song_id in song_ids:
                stream_resp = await _rest_get(client, "stream.view", sub_key, {"id": song_id})
                assert stream_resp.status_code == 200, (artist, stream_resp.text)
                assert stream_resp.headers["content-type"].startswith("audio/ogg"), artist
                assert stream_resp.content == opus_bytes


@pytest.mark.real_auth
async def test_get_genres_endpoint_uses_sql_without_load_scoped(
    postgres_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W3A-H4B: /rest/getGenres.view returns exact SQL genre counts without _load_scoped."""
    await apply(postgres_url)
    username = f"h4b_{secrets.token_hex(5)}"
    password = f"pw_{secrets.token_urlsafe(12)}"

    albums = [
        (
            "AC/DC",
            "ac dc",
            "Hard Rock",
            "The Razors Edge",
            1990,
            2001,
            [("Thunderstruck", "thunderstruck"), ("Moneytalks", "moneytalks")],
        ),
        (
            "AC/DC",
            "ac dc",
            "Hard Rock",
            "Back in Black",
            1980,
            2002,
            [("Back in Black", "back in black")],
        ),
        (
            "Simon & Garfunkel",
            "simon and garfunkel",
            "Folk",
            "Wednesday Morning, 3 A.M.",
            1964,
            2003,
            [("The Sound of Silence", "the sound of silence")],
        ),
    ]

    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute(_TRUNCATE_SQL)
        await create_user(conn, username, password)
        for artist, akey, genre, album_title, year, medium_id, tracks in albums:
            await conn.execute(
                "INSERT INTO catalog_open_names (name, listed) VALUES ($1, true) "
                "ON CONFLICT (name) DO NOTHING",
                artist,
            )
            await conn.execute(
                "INSERT INTO catalog_artists (genre, artist_key, name, letter, popularity) "
                "VALUES ($1, $2, $3, $4, 150) ON CONFLICT (genre, artist_key) DO NOTHING",
                genre,
                akey,
                artist,
                artist[0],
            )
            rg_id, rel_id = uuid4(), uuid4()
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
            for pos, (title, tkey) in enumerate(tracks, start=1):
                tr_id = uuid4()
                await conn.execute(
                    "INSERT INTO catalog_tracks (artist_key, title_key, artist, title, weight) "
                    "VALUES ($1, $2, $3, $4, 100)",
                    akey,
                    tkey,
                    artist,
                    title,
                )
                await conn.execute(
                    "INSERT INTO tracks (id, title, artist, duration_ms, canonical_key) "
                    "VALUES ($1, $2, $3, 180000, $4)",
                    tr_id,
                    title,
                    artist,
                    f"{akey}|{tkey}",
                )
                await conn.execute(
                    "INSERT INTO mb_track (mbid, medium_id, recording_mbid, position, title, length_ms) "
                    "VALUES ($1, $2, $3, $4, $5, 180000)",
                    uuid4(),
                    medium_id,
                    tr_id,
                    pos,
                    title,
                )
    finally:
        await conn.close()

    async def _forbid_load_scoped(*args: object, **kwargs: object) -> list[object]:
        raise AssertionError("_load_scoped must not be called")

    monkeypatch.setattr(st_mod, "_load_scoped", _forbid_load_scoped)

    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    app = _build_app(
        database_url=postgres_url,
        shared_key="h4b-" + secrets.token_hex(16),
        variant_dir=tmp_path / "variants",
        image_dir=image_dir,
        extensions={},
    )
    async with _client_for(app) as client:
        sub_key = await _issue_subsonic_key(client, username, password)
        body = _ok_json(await _rest_get(client, "getGenres.view", sub_key))

    genres = [
        (g["value"], g["songCount"], g["albumCount"])
        for g in body["genres"]["genre"]
    ]
    assert genres == [("Folk", 1, 1), ("Hard Rock", 3, 2)]
