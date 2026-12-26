"""Tests for W3A-06A: OpenSubsonic audio streaming & download (`stream`, `download`)."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse

from app import subsonic_media
from app.subsonic import (
    ResolvedAudio,
    SubsonicError,
    SubsonicRegistry,
    SubsonicUser,
    install_subsonic,
)
from app.subsonic_media import register_media_methods
from app.subsonic_models import TrackRecord

API_KEY = "media-test-key"
USER = SubsonicUser(id=str(uuid4()), username="listener")
TRACK_UUID = UUID("22222222-2222-2222-2222-222222222222")
TRACK_ID = str(TRACK_UUID)
FLAC_BYTES = b"fLaC" + bytes(range(256)) * 4  # 1028 bytes
OPUS_BYTES = b"OggS" + b"opus-payload" * 32  # 388 bytes


class _MapAuth:
    def __init__(self, users: dict[str, SubsonicUser]) -> None:
        self._users = users

    async def by_password(self, username: str, password: str) -> SubsonicUser | None:
        return None

    async def by_api_key(self, api_key: str) -> SubsonicUser | None:
        return self._users.get(api_key)


class _FakePlayback:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def resolve_audio(self, **kwargs: Any) -> ResolvedAudio:
        self.calls.append(dict(kwargs))
        return await self._handler(**kwargs)


ARTIST_UUID = UUID("11111111-1111-1111-1111-111111111111")
ALBUM_UUID = UUID("11111111-1111-1111-1111-222222222222")


def _track(
    *,
    track_id: UUID = TRACK_UUID,
    canonical_key: str = "kino|gruppa krovi",
    artist: str = "КИНО",
    title: str = 'Группа "Крови" / Live',
    album: str = "Группа крови",
    duration_ms: int = 240000,
) -> TrackRecord:
    return TrackRecord(
        id=track_id,
        canonical_key=canonical_key,
        title=title,
        artist=artist,
        artist_id=ARTIST_UUID,
        album=album,
        album_id=ALBUM_UUID,
        duration_ms=duration_ms,
        track=1,
        disc_number=1,
        year=1988,
        genre="Rock",
    )


def _make_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tracks: dict[str, TrackRecord] | None = None,
    playback: Any = None,
) -> FastAPI:
    visible = {TRACK_ID: _track()} if tracks is None else tracks

    async def _fake_resolve(ctx: Any, user_id: UUID, raw_id: str) -> TrackRecord | None:
        assert user_id == UUID(USER.id)
        return visible.get(raw_id)

    monkeypatch.setattr(subsonic_media, "resolve_visible_track", _fake_resolve)
    app = FastAPI()
    registry = SubsonicRegistry()
    register_media_methods(registry)
    install_subsonic(
        app,
        auth=_MapAuth({API_KEY: USER}),
        server_version="test",
        registry=registry,
    )
    app.state.subsonic_playback = playback
    return app


def _local_audio(
    path: Path,
    *,
    media_type: str = "audio/flac",
    suffix: str = "flac",
    bit_rate: int | None = None,
    etag: str = '"orig-v1"',
    supports_range: bool = True,
    size: int | None = None,
    cleanup: Any = None,
) -> ResolvedAudio:
    actual_size = path.stat().st_size if size is None and supports_range else size
    return ResolvedAudio(
        track_id=TRACK_ID,
        asset_id="ext:file-1",
        path=path,
        stream_url=None,
        stream_headers={},
        size=actual_size,
        media_type=media_type,
        suffix=suffix,
        bit_rate=bit_rate,
        etag=etag,
        variant_version=etag.strip('"'),
        supports_range=supports_range,
        cleanup=cleanup,
    )


async def _get(
    app: FastAPI,
    method: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
) -> httpx.Response:
    query = {"apiKey": API_KEY, "f": "json", **(params or {})}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        return await client.get(f"/rest/{method}", params=query, headers=headers)


def _error_code(resp: httpx.Response) -> int:
    data = resp.json()["subsonic-response"]
    assert data["status"] == "failed"
    return int(data["error"]["code"])


@contextmanager
def _run_remote(state: dict[str, Any]) -> Iterator[str]:
    upstream = FastAPI()

    @upstream.get("/audio")
    async def audio(request: Request) -> Response:
        state["received_headers"].append(dict(request.headers))
        body: bytes = state["body"]
        mode = state.get("mode", "normal")
        if mode == "chunked":
            chunk_size = int(state.get("chunk_size", 256))

            async def _gen() -> AsyncIterator[bytes]:
                for offset in range(0, len(body), chunk_size):
                    yield body[offset : offset + chunk_size]
                    await asyncio.sleep(0.01)

            return StreamingResponse(
                _gen(),
                status_code=200,
                media_type="audio/flac",
                headers={"Content-Length": str(len(body))},
            )
        range_hdr = request.headers.get("range")
        if range_hdr and range_hdr.startswith("bytes=") and mode != "ignore_range":
            start_s, _, end_s = range_hdr.removeprefix("bytes=").partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(body) - 1
            if mode == "superset_206":
                up_start, up_end = 0, min(end + 20, len(body) - 1)
                return Response(
                    content=body[up_start : up_end + 1],
                    status_code=206,
                    media_type="audio/flac",
                    headers={
                        "Content-Range": f"bytes {up_start}-{up_end}/{len(body)}",
                        "Accept-Ranges": "bytes",
                    },
                )
            if mode == "short_206":
                short_end = max(start, end - 5)
                return Response(
                    content=body[start : short_end + 1],
                    status_code=206,
                    media_type="audio/flac",
                    headers={
                        "Content-Range": f"bytes {start}-{short_end}/{len(body)}",
                        "Accept-Ranges": "bytes",
                    },
                )
            if mode == "bad_total_206":
                return Response(
                    content=body[start : end + 1],
                    status_code=206,
                    media_type="audio/flac",
                    headers={
                        "Content-Range": f"bytes {start}-{end}/{len(body) + 100}",
                        "Accept-Ranges": "bytes",
                    },
                )
            if mode == "missing_cr_206":
                return Response(
                    content=body[start : end + 1],
                    status_code=206,
                    media_type="audio/flac",
                )
            chunk = body[start : end + 1]
            return Response(
                content=chunk,
                status_code=206,
                media_type="audio/flac",
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(body)}",
                    "Accept-Ranges": "bytes",
                },
            )
        return Response(
            content=body,
            status_code=int(state.get("status", 200)),
            media_type="audio/flac",
            headers=dict(state.get("response_headers", {})),
        )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(upstream, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/audio"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


async def test_stream_full_range_and_416(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig = tmp_path / "orig.flac"
    orig.write_bytes(FLAC_BYTES)
    cleaned = 0

    async def _cleanup() -> None:
        nonlocal cleaned
        cleaned += 1

    async def _resolve(**_: Any) -> ResolvedAudio:
        return _local_audio(orig, etag='"flac-v1"', cleanup=_cleanup)

    app = _make_app(monkeypatch, playback=_FakePlayback(_resolve))

    full = await _get(app, "stream", {"id": TRACK_ID})
    assert full.status_code == 200
    assert full.content == FLAC_BYTES
    assert full.headers["etag"] == '"flac-v1"'
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["content-length"] == str(len(FLAC_BYTES))
    assert full.headers["content-type"].startswith("audio/flac")

    # Bounded, open-ended, and suffix ranges -> 206.
    r1 = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=10-25"})
    assert r1.status_code == 206
    assert r1.content == FLAC_BYTES[10:26]
    assert r1.headers["content-range"] == f"bytes 10-25/{len(FLAC_BYTES)}"
    assert r1.headers["content-length"] == "16"

    r2 = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=1000-"})
    assert r2.status_code == 206
    assert r2.content == FLAC_BYTES[1000:]
    assert r2.headers["content-range"] == f"bytes 1000-{len(FLAC_BYTES) - 1}/{len(FLAC_BYTES)}"

    r3 = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=-12"})
    assert r3.status_code == 206
    assert r3.content == FLAC_BYTES[-12:]
    assert r3.headers["content-range"] == (
        f"bytes {len(FLAC_BYTES) - 12}-{len(FLAC_BYTES) - 1}/{len(FLAC_BYTES)}"
    )

    # Huge suffix length saturates safely to the whole resource (no 500 ValueError).
    r4 = await _get(app, "stream", {"id": TRACK_ID}, {"Range": f"bytes=-{'9' * 5000}"})
    assert r4.status_code == 206
    assert r4.content == FLAC_BYTES
    assert r4.headers["content-range"] == f"bytes 0-{len(FLAC_BYTES) - 1}/{len(FLAC_BYTES)}"

    # Malformed and out-of-bounds ranges -> 416 (never Starlette's 400 or 200).
    bad_ranges = (
        "",
        "   ",
        "bytes=",
        "bytes=-",
        "bytes=-0",
        "bytes=abc",
        "bytes=50-10",
        "bytes=10 - 25",
        "bytes= 10-25",
        "bytes=10- 25",
        "bytes=10 -25",
        "bytes=+0-10",
        "bytes=1_0-2_0",
        "items=0-10",
        "bytes=999999-",
        f"bytes={'9' * 5000}-",
        "bytes=0-1,2-3",
    )
    for bad in bad_ranges:
        resp = await _get(app, "stream", {"id": TRACK_ID}, {"Range": bad})
        assert resp.status_code == 416, f"expected 416 for {bad!r}, got {resp.status_code}"
        assert resp.headers["content-range"] == f"bytes */{len(FLAC_BYTES)}"

    # Duplicate Range headers -> 416.
    dup = await _get(
        app,
        "stream",
        {"id": TRACK_ID},
        [("Range", "bytes=0-1"), ("Range", "bytes=2-3")],
    )
    assert dup.status_code == 416
    assert dup.headers["content-range"] == f"bytes */{len(FLAC_BYTES)}"

    assert cleaned == 6 + len(bad_ranges)


async def test_if_range_stale_etag_returns_200_new_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig = tmp_path / "orig.flac"
    orig.write_bytes(FLAC_BYTES)
    opus = tmp_path / "copy.opus"
    opus.write_bytes(OPUS_BYTES)
    state = {"opus_ready": False}

    async def _resolve(**kwargs: Any) -> ResolvedAudio:
        if state["opus_ready"] and not kwargs.get("raw"):
            return _local_audio(
                opus, media_type="audio/ogg", suffix="opus", bit_rate=160, etag='"opus-v2"'
            )
        return _local_audio(orig, etag='"orig-v1"')

    app = _make_app(monkeypatch, playback=_FakePlayback(_resolve))

    first = await _get(app, "stream", {"id": TRACK_ID})
    assert first.headers["etag"] == '"orig-v1"'

    # Opus variant appears -> stale If-Range must return full 200 with new ETag.
    state["opus_ready"] = True
    stale = await _get(
        app,
        "stream",
        {"id": TRACK_ID},
        {"Range": "bytes=0-15", "If-Range": '"orig-v1"'},
    )
    assert stale.status_code == 200
    assert stale.content == OPUS_BYTES
    assert stale.headers["etag"] == '"opus-v2"'
    assert stale.headers["content-length"] == str(len(OPUS_BYTES))

    # Fresh If-Range matches -> 206.
    fresh = await _get(
        app,
        "stream",
        {"id": TRACK_ID},
        {"Range": "bytes=0-15", "If-Range": '"opus-v2"'},
    )
    assert fresh.status_code == 206
    assert fresh.content == OPUS_BYTES[:16]


async def test_unsized_or_non_range_source_ignores_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig = tmp_path / "stream.flac"
    orig.write_bytes(FLAC_BYTES)

    async def _resolve(**_: Any) -> ResolvedAudio:
        return _local_audio(orig, supports_range=False, size=None, etag='"live-v1"')

    app = _make_app(monkeypatch, playback=_FakePlayback(_resolve))
    resp = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=abc"})
    assert resp.status_code == 200
    assert resp.content == FLAC_BYTES
    assert resp.headers["accept-ranges"] == "none"
    assert "content-length" not in resp.headers


async def test_format_and_max_bitrate_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig = tmp_path / "orig.flac"
    orig.write_bytes(FLAC_BYTES)
    opus = tmp_path / "copy.opus"
    opus.write_bytes(OPUS_BYTES)
    state = {"has_opus": True, "opus_bitrate": 160}
    cleaned = 0

    async def _cleanup() -> None:
        nonlocal cleaned
        cleaned += 1

    async def _resolve(**kwargs: Any) -> ResolvedAudio:
        fmt = kwargs.get("fmt")
        max_br = kwargs.get("max_bit_rate")
        if not kwargs.get("raw") and state["has_opus"]:
            # Distinguish explicit format=opus from omitted format without maxBitRate.
            if fmt == "opus" or (fmt is None and max_br is not None):
                return _local_audio(
                    opus,
                    media_type="audio/ogg",
                    suffix="opus",
                    bit_rate=state["opus_bitrate"],
                    etag='"opus-160"',
                    cleanup=_cleanup,
                )
        return _local_audio(orig, etag='"orig-flac"')

    playback = _FakePlayback(_resolve)
    app = _make_app(monkeypatch, playback=playback)

    # Omitted format and omitted maxBitRate -> resolver receives fmt=None, max_bit_rate=None.
    r_default = await _get(app, "stream", {"id": TRACK_ID})
    assert r_default.status_code == 200 and r_default.headers["content-type"].startswith("audio/flac")
    assert playback.calls[-1]["fmt"] is None
    assert playback.calls[-1]["max_bit_rate"] is None
    assert playback.calls[-1]["raw"] is False

    # format=raw -> original
    r_raw = await _get(app, "stream", {"id": TRACK_ID, "format": "raw"})
    assert r_raw.status_code == 200 and r_raw.headers["content-type"].startswith("audio/flac")
    assert playback.calls[-1]["fmt"] == "raw" and playback.calls[-1]["raw"] is True

    # format=opus -> explicit fmt="opus" returns opus 160k
    r_opus = await _get(app, "stream", {"id": TRACK_ID, "format": "opus"})
    assert r_opus.status_code == 200 and r_opus.headers["content-type"].startswith("audio/ogg")
    assert playback.calls[-1]["fmt"] == "opus" and playback.calls[-1]["raw"] is False
    assert cleaned == 1

    # format=opus&maxBitRate=96 -> never serve 160k as <=96k; fallback to original + cleanup 160k
    cleaned = 0
    r_96 = await _get(app, "stream", {"id": TRACK_ID, "format": "opus", "maxBitRate": "96"})
    assert r_96.status_code == 200 and r_96.headers["content-type"].startswith("audio/flac")
    assert cleaned == 1

    # maxBitRate without format: 0 -> raw, 160 -> opus, 96 -> fallback original
    r_mb0 = await _get(app, "stream", {"id": TRACK_ID, "maxBitRate": "0"})
    assert r_mb0.status_code == 200 and r_mb0.headers["content-type"].startswith("audio/flac")
    assert playback.calls[-1]["fmt"] is None and playback.calls[-1]["raw"] is True

    r_mb160 = await _get(app, "stream", {"id": TRACK_ID, "maxBitRate": "160"})
    assert r_mb160.status_code == 200 and r_mb160.headers["content-type"].startswith("audio/ogg")
    assert playback.calls[-1]["fmt"] is None and playback.calls[-1]["max_bit_rate"] == 160
    assert cleaned == 2

    cleaned = 0
    r_mb96 = await _get(app, "stream", {"id": TRACK_ID, "maxBitRate": "96"})
    assert r_mb96.status_code == 200 and r_mb96.headers["content-type"].startswith("audio/flac")
    assert cleaned == 1

    # If a 96k Opus variant exists, serve it honestly.
    state["opus_bitrate"] = 96
    r_ok96 = await _get(app, "stream", {"id": TRACK_ID, "format": "opus", "maxBitRate": "96"})
    assert r_ok96.status_code == 200 and r_ok96.headers["content-type"].startswith("audio/ogg")

    # No Opus variant -> honest fallback to original.
    state["has_opus"] = False
    r_fb = await _get(app, "stream", {"id": TRACK_ID, "format": "opus"})
    assert r_fb.status_code == 200 and r_fb.headers["content-type"].startswith("audio/flac")

    # Unknown format & invalid (including empty/whitespace) maxBitRate -> code 10.
    assert _error_code(await _get(app, "stream", {"id": TRACK_ID, "format": "wma"})) == 10
    assert _error_code(await _get(app, "stream", {"id": TRACK_ID, "maxBitRate": ""})) == 10
    assert _error_code(await _get(app, "stream", {"id": TRACK_ID, "maxBitRate": "   "})) == 10
    assert _error_code(await _get(app, "stream", {"id": TRACK_ID, "maxBitRate": "abc"})) == 10
    assert _error_code(await _get(app, "stream", {"id": TRACK_ID, "maxBitRate": "-5"})) == 10


async def test_download_attachment_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig = tmp_path / "orig.flac"
    orig.write_bytes(FLAC_BYTES)
    calls: list[dict[str, Any]] = []

    async def _resolve(**kwargs: Any) -> ResolvedAudio:
        calls.append(kwargs)
        if kwargs["track_id"] == "33333333-3333-3333-3333-333333333333":
            raise SubsonicError(70)
        return _local_audio(orig, etag='"dl-v1"')

    quarantined_id = "33333333-3333-3333-3333-333333333333"
    tracks = {
        TRACK_ID: _track(),
        quarantined_id: _track(
            track_id=UUID(quarantined_id),
            canonical_key="bad|track",
            title="Bad",
            artist="Artist",
            album="",
            duration_ms=1000,
        ),
    }
    app = _make_app(monkeypatch, tracks=tracks, playback=_FakePlayback(_resolve))

    dl = await _get(app, "download", {"id": TRACK_ID})
    assert dl.status_code == 200
    assert dl.content == FLAC_BYTES
    assert calls[-1]["raw"] is True
    disp = dl.headers["content-disposition"]
    assert disp.startswith('attachment; filename="') and disp.endswith('.flac"')
    disp.encode("ascii")  # Must be safe ASCII.

    # Missing id -> 10, unknown id -> 70, quarantined -> 70, unavailable audio -> 0.
    assert _error_code(await _get(app, "stream")) == 10
    assert _error_code(await _get(app, "stream", {"id": str(uuid4())})) == 70
    assert _error_code(await _get(app, "stream", {"id": quarantined_id})) == 70

    app.state.subsonic_playback = None
    assert _error_code(await _get(app, "stream", {"id": TRACK_ID})) == 0


async def test_remote_proxy_identity_encoding_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"body": FLAC_BYTES, "received_headers": []}
    cleaned = 0

    async def _cleanup() -> None:
        nonlocal cleaned
        cleaned += 1

    with _run_remote(state) as url:

        async def _resolve(**_: Any) -> ResolvedAudio:
            return ResolvedAudio(
                track_id=TRACK_ID,
                asset_id="ext:remote-1",
                path=None,
                stream_url=url,
                stream_headers={"accept-encoding": "gzip", "X-Custom": "ok"},
                size=len(FLAC_BYTES),
                media_type="audio/flac",
                suffix="flac",
                bit_rate=None,
                etag='"rem-v1"',
                variant_version="rem-v1",
                supports_range=True,
                cleanup=_cleanup,
            )

        app = _make_app(monkeypatch, playback=_FakePlayback(_resolve))
        resp = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=4-19"})
        assert resp.status_code == 206
        assert resp.content == FLAC_BYTES[4:20]
        assert resp.headers["content-range"] == f"bytes 4-19/{len(FLAC_BYTES)}"
        sent = state["received_headers"][-1]
        assert sent["accept-encoding"] == "identity"
        assert sent["x-custom"] == "ok"
        assert sent["range"] == "bytes=4-19"
        assert cleaned == 1

        # Upstream ignores Range (returns 200) -> still return exact 206 window.
        state["mode"] = "ignore_range"
        r_ign = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=4-19"})
        assert r_ign.status_code == 206
        assert r_ign.content == FLAC_BYTES[4:20]
        assert r_ign.headers["content-range"] == f"bytes 4-19/{len(FLAC_BYTES)}"
        assert r_ign.headers["content-length"] == "16"
        assert cleaned == 2

        # Upstream returns covering superset 206 -> slice down to exact 206 window.
        state["mode"] = "superset_206"
        r_sup = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=4-19"})
        assert r_sup.status_code == 206
        assert r_sup.content == FLAC_BYTES[4:20]
        assert r_sup.headers["content-range"] == f"bytes 4-19/{len(FLAC_BYTES)}"
        assert r_sup.headers["content-length"] == "16"
        assert cleaned == 3

        # Partial/short, mismatched-total, or headerless upstream 206 -> error 0 + cleanup.
        state["mode"] = "short_206"
        assert _error_code(await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=4-19"})) == 0
        state["mode"] = "bad_total_206"
        assert _error_code(await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=4-19"})) == 0
        state["mode"] = "missing_cr_206"
        assert _error_code(await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=4-19"})) == 0
        assert cleaned == 6
        state["mode"] = "normal"

        # Malformed Range on remote rangeable stream returns 416 and still runs cleanup().
        r416 = await _get(app, "stream", {"id": TRACK_ID}, {"Range": "bytes=abc"})
        assert r416.status_code == 416
        assert r416.headers["content-range"] == f"bytes */{len(FLAC_BYTES)}"
        assert cleaned == 7

        # Upstream error closes and cleans up, returning SubsonicError(0).
        state["status"] = 502
        err = await _get(app, "stream", {"id": TRACK_ID})
        assert _error_code(err) == 0
        assert cleaned == 8


async def _abort_after_first_chunk(app: FastAPI, query: str) -> None:
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/rest/stream",
        "raw_path": b"/rest/stream",
        "query_string": query.encode("ascii"),
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    sent_body = 0

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal sent_body
        if message["type"] == "http.response.body":
            sent_body += 1
            if sent_body >= 1:
                raise RuntimeError("client aborted after first chunk")

    with pytest.raises(RuntimeError, match="client aborted"):
        await app(scope, receive, send)


async def test_cleanup_on_asgi_send_abort_local_and_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    big = tmp_path / "big.flac"
    big.write_bytes(b"fLaC" * 40000)  # > 2 * 64 KiB chunks
    local_cleaned = 0
    opened_files: list[Any] = []
    real_open = open

    def _spy_open(*args: Any, **kwargs: Any) -> Any:
        fh = real_open(*args, **kwargs)
        opened_files.append(fh)
        return fh

    async def _local_cleanup() -> None:
        nonlocal local_cleaned
        local_cleaned += 1

    async def _resolve_local(**_: Any) -> ResolvedAudio:
        return _local_audio(big, etag='"local-abort"', cleanup=_local_cleanup)

    monkeypatch.setattr(subsonic_media, "open", _spy_open, raising=False)
    local_app = _make_app(monkeypatch, playback=_FakePlayback(_resolve_local))
    query = f"apiKey={API_KEY}&f=json&id={TRACK_ID}"
    await _abort_after_first_chunk(local_app, query)
    assert local_cleaned == 1
    assert opened_files and opened_files[-1].closed

    # Remote proxy: verify upstream.aclose(), client.aclose(), and cleanup() all run.
    state: dict[str, Any] = {
        "body": b"A" * 1024,
        "received_headers": [],
        "mode": "chunked",
        "chunk_size": 256,
    }
    remote_events: list[str] = []
    orig_client_cls = httpx.AsyncClient

    class _SpyClient(orig_client_cls):
        async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
            resp = await super().send(request, **kwargs)
            orig_aclose = resp.aclose

            async def _spy_resp_aclose() -> None:
                remote_events.append("upstream_closed")
                await orig_aclose()

            resp.aclose = _spy_resp_aclose  # type: ignore[method-assign]
            return resp

        async def aclose(self) -> None:
            remote_events.append("client_closed")
            await super().aclose()

    async def _remote_cleanup() -> None:
        remote_events.append("cleanup")

    monkeypatch.setattr(subsonic_media.httpx, "AsyncClient", _SpyClient)
    with _run_remote(state) as url:

        async def _resolve_remote(**_: Any) -> ResolvedAudio:
            return ResolvedAudio(
                track_id=TRACK_ID,
                asset_id="ext:remote-abort",
                path=None,
                stream_url=url,
                stream_headers={},
                size=1024,
                media_type="audio/flac",
                suffix="flac",
                bit_rate=None,
                etag='"rem-abort"',
                variant_version="rem-abort",
                supports_range=True,
                cleanup=_remote_cleanup,
            )

        remote_app = _make_app(monkeypatch, playback=_FakePlayback(_resolve_remote))
        await _abort_after_first_chunk(remote_app, query)
        assert remote_events == ["upstream_closed", "client_closed", "cleanup"]
