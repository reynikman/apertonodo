from __future__ import annotations

import hashlib
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.main import AppSubsonicPlayback, create_app
from app.store import token_hash
from app.subsonic import SubsonicError, SubsonicPlayback
from app.variants import asset_variant_path, read_asset_version, write_asset_version

TRACK_ID = "11111111-1111-1111-1111-111111111111"
TRACK_KEY = "metallica|nothing else matters"
FILE_ID = "file-abc"
ASSET_ID = f"ext:{FILE_ID}"


def _sample_track(**extra: Any) -> dict[str, Any]:
    return {
        "id": TRACK_ID,
        "title": "Nothing Else Matters",
        "artist": "Metallica",
        "duration_ms": 180000,
        "artwork_url": "",
        **extra,
    }


def _serve_ext(state: dict[str, Any]) -> FastAPI:
    ext = FastAPI()

    @ext.post("/v1/find")
    async def find() -> JSONResponse:
        return JSONResponse(
            {
                "items": [
                    {
                        "id": state.get("file_id", FILE_ID),
                        "title": "Nothing Else Matters",
                        "artist": "Metallica",
                        "confidence": 1.0,
                        "quality": state.get("quality", "lossless"),
                    }
                ]
            }
        )

    @ext.post("/v1/prepare")
    async def prepare() -> JSONResponse:
        answer: dict[str, Any] = {"state": "ready", "format": state.get("format", "flac")}
        if "file_version" in state and state["file_version"] is not None:
            answer["file_version"] = state["file_version"]
        return JSONResponse(answer)

    @ext.get("/v1/files/{fid}")
    async def get_file(fid: str, request: Request) -> Response:
        redirect_to = state.get("redirect_to")
        if redirect_to:
            return Response(status_code=307, headers={"Location": str(redirect_to)})
        status = int(state.get("status", 200))
        if status >= 400:
            return Response(status_code=status)
        body: bytes = state["body"]
        headers: dict[str, str] = dict(state.get("headers", {}))
        content_type = str(state.get("content_type", "audio/flac"))
        range_hdr = request.headers.get("range")
        if state.get("supports_range", True) and range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr.removeprefix("bytes=").split(",")[0]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else len(body) - 1
            end = min(end, len(body) - 1)
            chunk = body[start : end + 1]
            headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
            headers["Accept-Ranges"] = "bytes"
            return Response(content=chunk, status_code=206, media_type=content_type, headers=headers)
        return Response(content=body, status_code=200, media_type=content_type, headers=headers)

    @ext.get("/missing")
    async def missing() -> Response:
        return Response(status_code=404)

    return ext


@contextmanager
def _run_ext(state: dict[str, Any]) -> Iterator[str]:
    app = _serve_ext(state)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started:
        assert time.monotonic() < deadline, "extension server failed to start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


async def _resolve(playback: SubsonicPlayback, **kwargs: Any) -> Any:
    return await playback.resolve_audio(
        track_id=kwargs.pop("track_id", TRACK_ID),
        canonical_key=kwargs.pop("canonical_key", TRACK_KEY),
        title=kwargs.pop("title", "Nothing Else Matters"),
        artist=kwargs.pop("artist", "Metallica"),
        **kwargs,
    )


def test_app_wires_subsonic_playback_before_requests(tmp_path: Path) -> None:
    app = create_app(catalog=[_sample_track()], variant_dir=tmp_path)
    playback = app.state.subsonic_playback
    assert isinstance(playback, AppSubsonicPlayback)


async def test_missing_track_raises_70(tmp_path: Path) -> None:
    app = create_app(catalog=[], variant_dir=tmp_path)
    with pytest.raises(SubsonicError) as exc:
        await _resolve(
            app.state.subsonic_playback,
            track_id="00000000-0000-0000-0000-000000000000",
            title="",
            artist="",
        )
    assert exc.value.code == 70
    with pytest.raises(SubsonicError) as exc_ws:
        await _resolve(
            app.state.subsonic_playback,
            track_id="00000000-0000-0000-0000-000000000000",
            title="   ",
            artist="Metallica",
        )
    assert exc_ws.value.code == 70


async def test_catalog_track_without_tracks_row_resolves_via_title_artist(tmp_path: Path) -> None:
    state: dict[str, Any] = {
        "body": b"C" * 4096,
        "format": "flac",
        "content_type": "audio/flac",
        "file_version": "cat-v1",
        "headers": {"X-Apertono-File-Version": "cat-v1"},
    }
    with _run_ext(state) as url:
        app = create_app(catalog=[], variant_dir=tmp_path, extensions={"ext": url})
        resolved = await _resolve(
            app.state.subsonic_playback,
            track_id="22222222-2222-2222-2222-222222222222",
            canonical_key="metallica|nothing else matters",
            title="Nothing Else Matters",
            artist="Metallica",
        )
        assert resolved.track_id == "22222222-2222-2222-2222-222222222222"
        assert resolved.stream_url == f"{url}/v1/files/{FILE_ID}"
        assert resolved.variant_version == "flac:4096:fv:cat-v1"
        assert resolved.etag == f'"{token_hash(ASSET_ID)}-{resolved.variant_version}"'


async def test_subsonic_invalidates_stale_opus_on_file_version_change(tmp_path: Path) -> None:
    state: dict[str, Any] = {
        "body": b"V" * 4096,
        "format": "flac",
        "content_type": "audio/flac",
        "file_version": "v1",
        "headers": {"X-Apertono-File-Version": "v1"},
    }
    with _run_ext(state) as url:
        app = create_app(
            catalog=[_sample_track()],
            variant_dir=tmp_path,
            extensions={"ext": url},
        )
        playback = app.state.subsonic_playback
        opus_path = asset_variant_path(tmp_path, ASSET_ID)
        opus_path.parent.mkdir(parents=True, exist_ok=True)
        opus_path.write_bytes(b"opus-old")
        write_asset_version(tmp_path, ASSET_ID, "v1")

        # Matching file_version serves cached Opus and embeds fv:v1 in ETag.
        cached = await _resolve(playback)
        assert cached.path == opus_path
        assert ":fv:v1" in cached.variant_version
        assert cached.etag == f'"{token_hash(ASSET_ID)}-{cached.variant_version}"'

        # Extension updates file_version -> stale Opus + .version are removed and remote is used.
        state["file_version"] = "v2"
        state["headers"] = {"X-Apertono-File-Version": "v2"}
        updated = await _resolve(playback)
        assert updated.path is None
        assert updated.stream_url == f"{url}/v1/files/{FILE_ID}"
        assert updated.variant_version == "flac:4096:fv:v2"
        assert updated.etag != cached.etag
        assert not opus_path.exists()
        assert read_asset_version(tmp_path, ASSET_ID) is None

        # Legacy unversioned Opus is also invalidated when current file_version is known.
        opus_path.write_bytes(b"opus-legacy")
        rebuilt_remote = await _resolve(playback)
        assert rebuilt_remote.path is None
        assert not opus_path.exists()

        # /v1/prepare omits file_version; header-only X-Apertono-File-Version invalidates stale Opus
        # both with stale in-memory asset_versions and with empty asset_versions (after restart).
        for clear_cache, new_ver in ((False, "v3"), (True, "v4")):
            opus_path.write_bytes(b"opus-stale")
            write_asset_version(tmp_path, ASSET_ID, app.state.asset_versions.get(ASSET_ID, "v2"))
            state["file_version"] = None
            state["headers"] = {"X-Apertono-File-Version": new_ver}
            if clear_cache:
                app.state.asset_versions.clear()
            hdr_updated = await _resolve(playback)
            assert hdr_updated.path is None
            assert hdr_updated.variant_version == f"flac:4096:fv:{new_ver}"
            assert not opus_path.exists()
            assert read_asset_version(tmp_path, ASSET_ID) is None


async def test_quarantined_asset_raises_70(tmp_path: Path) -> None:
    state: dict[str, Any] = {"body": b"audio-data", "headers": {"X-Apertono-File-Version": "v1"}}
    with _run_ext(state) as url:
        app = create_app(
            catalog=[_sample_track()],
            variant_dir=tmp_path,
            extensions={"ext": url},
        )
        app.state.bad_assets.mark_bad(
            ASSET_ID, ext_name="ext", ext_file_id=FILE_ID, reason="confirmed_decode_failure"
        )
        with pytest.raises(SubsonicError) as exc:
            await _resolve(app.state.subsonic_playback)
        assert exc.value.code == 70


async def test_local_opus_variant_etag_and_directory_ignored(tmp_path: Path) -> None:
    state: dict[str, Any] = {
        "body": b"A" * 5000,
        "headers": {"X-Apertono-File-Version": "v1"},
        "format": "flac",
        "content_type": "audio/flac",
    }
    with _run_ext(state) as url:
        app = create_app(
            catalog=[_sample_track()],
            variant_dir=tmp_path,
            extensions={"ext": url},
        )
        playback = app.state.subsonic_playback
        opus_path = asset_variant_path(tmp_path, ASSET_ID)

        # Directory at Opus path must be ignored via S_ISREG check.
        opus_path.mkdir(parents=True)
        remote = await _resolve(playback)
        assert remote.path is None
        assert remote.stream_url == f"{url}/v1/files/{FILE_ID}"
        assert remote.variant_version == "flac:5000:fv:v1"
        assert remote.etag == f'"{token_hash(ASSET_ID)}-{remote.variant_version}"'
        opus_path.rmdir()

        # Regular Opus file with matching .version takes priority over remote stream.
        opus_path.write_bytes(b"opus-v1")
        write_asset_version(tmp_path, ASSET_ID, "v1")
        st1 = opus_path.stat()
        local1 = await _resolve(playback)
        assert local1.path == opus_path
        assert local1.stream_url is None
        assert local1.size == st1.st_size
        assert local1.media_type == "audio/ogg"
        assert local1.suffix == "opus"
        assert local1.supports_range is True
        assert local1.variant_version == f"opus:{st1.st_size}:{st1.st_mtime_ns}:fv:v1"
        assert local1.etag == f'"{token_hash(ASSET_ID)}-{local1.variant_version}"'
        assert local1.etag != remote.etag

        # Replacing file with same size and newer mtime changes variant_version and etag.
        opus_path.write_bytes(b"opus-v2")
        os.utime(opus_path, ns=(st1.st_atime_ns, st1.st_mtime_ns + 1_000_000))
        st2 = opus_path.stat()
        local2 = await _resolve(playback)
        assert local2.variant_version == f"opus:{st2.st_size}:{st2.st_mtime_ns}:fv:v1"
        assert local2.etag != local1.etag


async def test_local_fixture_file_and_directory_ignored(tmp_path: Path) -> None:
    audio_file = tmp_path / "fixture.mp3"
    audio_file.write_bytes(b"mp3-bytes-1")
    st1 = audio_file.stat()
    app = create_app(
        catalog=[_sample_track(media_path=str(audio_file))],
        variant_dir=tmp_path / "variants",
    )
    resolved1 = await _resolve(app.state.subsonic_playback)
    assert resolved1.path == audio_file
    assert resolved1.supports_range is True
    assert resolved1.size == st1.st_size
    assert resolved1.media_type == "audio/mpeg"
    assert resolved1.variant_version == f"mp3:{st1.st_size}:{st1.st_mtime_ns}"

    audio_file.write_bytes(b"mp3-bytes-2")
    os.utime(audio_file, ns=(st1.st_atime_ns, st1.st_mtime_ns + 5_000_000))
    resolved2 = await _resolve(app.state.subsonic_playback)
    assert resolved2.etag != resolved1.etag

    # Directory in media_path is ignored -> falls back to extension (none configured) -> error 0.
    bad_dir = tmp_path / "not_a_file.mp3"
    bad_dir.mkdir()
    app_dir = create_app(
        catalog=[_sample_track(media_path=str(bad_dir))],
        variant_dir=tmp_path / "variants",
    )
    with pytest.raises(SubsonicError) as exc:
        await _resolve(app_dir.state.subsonic_playback)
    assert exc.value.code == 0

    # Quarantined local:<track_id> asset without explicit `asset` must raise SubsonicError(70).
    app.state.bad_assets.mark_bad(
        f"local:{TRACK_ID}", ext_name="local", ext_file_id=TRACK_ID, reason="confirmed_decode_failure"
    )
    with pytest.raises(SubsonicError) as exc_q:
        await _resolve(app.state.subsonic_playback)
    assert exc_q.value.code == 70


async def test_remote_validator_priority_and_prefix_hash_on_same_size_replace(
    tmp_path: Path,
) -> None:
    state: dict[str, Any] = {
        "body": b"X" * 8192,
        "content_type": "audio/flac",
        "format": "flac",
        "headers": {
            "X-Apertono-File-Version": "fv-1",
            "ETag": '"et-1"',
            "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        },
    }
    with _run_ext(state) as url:
        app = create_app(
            catalog=[_sample_track()],
            variant_dir=tmp_path,
            extensions={"ext": url},
        )
        playback = app.state.subsonic_playback

        # X-Apertono-File-Version wins over ETag and Last-Modified.
        r1 = await _resolve(playback)
        assert r1.variant_version == "flac:8192:fv:fv-1"
        assert r1.supports_range is True

        # Without X-Apertono-File-Version, ETag wins over Last-Modified.
        state["headers"] = {
            "ETag": '"et-2"',
            "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        }
        r2 = await _resolve(playback)
        assert r2.variant_version == "flac:8192:et:s:et-2"
        assert r2.etag != r1.etag
        assert r2.etag.count('"') == 2

        # Weak W/"v1" and strong "W/v1" must produce distinct validators and ETags.
        state["headers"] = {"ETag": 'W/"v1"'}
        r_weak = await _resolve(playback)
        state["headers"] = {"ETag": '"W/v1"'}
        r_strong = await _resolve(playback)
        assert r_weak.variant_version != r_strong.variant_version
        assert r_weak.etag != r_strong.etag
        assert r_weak.etag.count('"') == 2
        assert r_strong.etag.count('"') == 2

        # Without validators, full content SHA-256 changes even when first 4096 bytes match.
        state["headers"] = {}
        body_a = b"P" * 4096 + b"A" * 4096
        body_b = b"P" * 4096 + b"B" * 4096
        state["body"] = body_a
        r3 = await _resolve(playback)
        digest_a = hashlib.sha256(body_a).hexdigest()[:16]
        assert r3.variant_version == f"flac:8192:h:{digest_a}"

        state["body"] = body_b
        r4 = await _resolve(playback)
        digest_b = hashlib.sha256(body_b).hexdigest()[:16]
        assert r4.variant_version == f"flac:8192:h:{digest_b}"
        assert r4.etag != r3.etag


async def test_remote_404_and_500_raise_error_0(tmp_path: Path) -> None:
    state: dict[str, Any] = {"body": b"data", "status": 404}
    with _run_ext(state) as url:
        app = create_app(
            catalog=[_sample_track()],
            variant_dir=tmp_path,
            extensions={"ext": url},
        )
        with pytest.raises(SubsonicError) as exc404:
            await _resolve(app.state.subsonic_playback)
        assert exc404.value.code == 0

        state["status"] = 502
        with pytest.raises(SubsonicError) as exc502:
            await _resolve(app.state.subsonic_playback)
        assert exc502.value.code == 0

        state["status"] = 200
        state["redirect_to"] = f"{url}/missing"
        with pytest.raises(SubsonicError) as exc307:
            await _resolve(app.state.subsonic_playback)
        assert exc307.value.code == 0


async def test_remote_without_range_and_without_validator_sets_supports_range_false(
    tmp_path: Path,
) -> None:
    state: dict[str, Any] = {
        "body": b"Z" * 1024,
        "content_type": "audio/mpeg",
        "format": "mp3",
        "supports_range": False,
        "headers": {"Accept-Ranges": "bytes"},
    }
    with _run_ext(state) as url:
        app = create_app(
            catalog=[_sample_track()],
            variant_dir=tmp_path,
            extensions={"ext": url},
        )
        resolved = await _resolve(app.state.subsonic_playback)
        assert resolved.path is None
        assert resolved.supports_range is False
        assert resolved.size == 1024
        digest = hashlib.sha256(b"Z" * 1024).hexdigest()[:16]
        assert resolved.variant_version == f"mp3:1024:h:{digest}"
        assert "mtime=0" not in resolved.variant_version
