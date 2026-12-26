from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import pytest
from fake_extension import running_extension
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from test_opus_variant import _tone, _wait

from app.downloads import install_downloads
from app.extensions import Extensions
from app.main import create_app
from app.variants import (
    BadAssetStore,
    VariantFailed,
    asset_variant_path,
    asset_version_path,
    invalidate_stale_variant,
    make_opus,
    read_asset_version,
    write_asset_version,
)


class _MockExt:
    """Minimal extension server supporting file versions, failed, and unquarantine."""

    def __init__(self, files: dict[str, tuple[Path, str | None]]) -> None:
        self.files = files
        self.failed_calls: list[dict[str, Any]] = []
        self.unquarantine_calls: list[dict[str, Any]] = []
        self.fail_status = 204
        self.unquarantine_status = 204
        self.omit_prepare_file_version = False
        self.quarantined: set[tuple[str, str | None]] = set()

    def app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/v1/info")
        def info() -> dict[str, Any]:
            return {
                "api": 1,
                "name": "mock",
                "version": "0.1.0",
                "kind": "music",
                "features": [],
            }

        @app.get("/v1/health")
        def health() -> dict[str, Any]:
            return {"ok": True}

        @app.post("/v1/find")
        def find() -> dict[str, Any]:
            return {
                "items": [
                    {
                        "id": fid,
                        "confidence": 0.99 - i * 0.05,
                        "format": path.suffix.lstrip("."),
                        "size": path.stat().st_size,
                        "quality": "lossless",
                    }
                    for i, (fid, (path, _)) in enumerate(self.files.items())
                ]
            }

        @app.post("/v1/prepare")
        async def prepare(request: Request) -> Response:
            body = await request.json()
            entry = self.files.get(body["id"])
            if entry is None:
                return JSONResponse({"error": "unknown_id"}, status_code=404)
            path, fv = entry
            if (body["id"], fv) in self.quarantined:
                return JSONResponse({"error": "quarantined"}, status_code=410)
            answer: dict[str, Any] = {
                "state": "ready",
                "format": path.suffix.lstrip("."),
                "size": path.stat().st_size,
            }
            if fv is not None and not self.omit_prepare_file_version:
                answer["file_version"] = fv
            return JSONResponse(answer)

        @app.get("/v1/files/{file_id}")
        def get_file(file_id: str) -> Response:
            entry = self.files.get(file_id)
            if entry is None:
                return JSONResponse({"error": "unknown_id"}, status_code=404)
            path, fv = entry
            headers: dict[str, str] = {}
            if fv is not None:
                headers["X-Apertono-File-Version"] = fv
            return Response(
                path.read_bytes(),
                media_type="audio/flac",
                headers=headers,
            )

        @app.post("/v1/failed")
        async def failed(request: Request) -> Response:
            body = await request.json()
            self.failed_calls.append(body)
            if 200 <= self.fail_status < 300:
                if body.get("reason") == "confirmed_decode_failure":
                    self.quarantined.add((body["id"], body.get("file_version")))
            return Response(status_code=self.fail_status)

        @app.post("/v1/unquarantine")
        async def unquarantine(request: Request) -> Response:
            body = await request.json()
            self.unquarantine_calls.append(body)
            if 200 <= self.unquarantine_status < 300:
                self.quarantined.discard((body["id"], body.get("file_version")))
            return Response(status_code=self.unquarantine_status)

        return app


def _song() -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "title": "Test Song",
        "artist": "Test Artist",
        "duration_ms": 2000,
        "artwork_url": "",
    }


def _patch_make_opus(
    monkeypatch: pytest.MonkeyPatch, exc: VariantFailed
) -> None:
    def fake_make_opus(source: Path, target: Path, *, timeout_s: float = 600.0) -> None:
        raise exc

    monkeypatch.setattr("app.main.make_opus", fake_make_opus)


def _core(url: str, song: dict[str, Any], variant_dir: Path) -> FastAPI:
    return create_app(
        catalog=[song],
        variant_dir=variant_dir,
        download_poll_s=0.05,
        extensions={"mock": url},
    )


def _play_and_stream(client: TestClient, song: dict[str, Any]) -> tuple[str, Any]:
    resp = client.post("/v1/playback", json={"track_id": song["id"], "prefer": "opus"})
    assert resp.status_code == 200, resp.text
    token = resp.json()["token"]
    return token, client.get(f"/v1/stream/{token}")


@contextmanager
def _fake_downloads_app(
    row: dict[str, Any],
    is_bad: Any,
) -> Iterator[tuple[TestClient, Any, dict[str, Any]]]:
    state: dict[str, Any] = {"row": dict(row)}

    class FakeConn:
        async def execute(self, sql: str, *args: Any) -> str:
            if "SET state = 'ready'" in sql and state["row"]["state"] == "preparing":
                state["row"].update(
                    state="ready", media_path=args[1], format=args[2], bytes=args[3]
                )
            elif "SET state = 'failed'" in sql:
                if "state = 'ready'" not in sql or state["row"]["state"] == "ready":
                    state["row"].update(state="failed", format=None, bytes=None)
            return "UPDATE 1"

        async def fetchval(self, sql: str, *args: Any) -> Any:
            if "SET state = 'failed'" in sql and state["row"]["state"] in ("queued", "preparing"):
                state["row"].update(state="failed", format=None, bytes=None)
                return state["row"]["id"]
            return None

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            return dict(state["row"])

    app = FastAPI()

    async def noop_acquire(track_id: str, ref: str) -> dict[str, Any]:
        return {}

    async def noop_prepare(r: dict[str, Any]) -> None:
        return None

    dl = install_downloads(
        app,
        database_url="fake://db",
        poll_s=1.0,
        acquire=noop_acquire,
        prepare=noop_prepare,
        is_bad_asset=is_bad,
    )

    @asynccontextmanager
    async def fake_connect() -> Any:
        yield FakeConn()

    dl.connect = fake_connect  # type: ignore[method-assign]

    @app.middleware("http")
    async def inject_user(request: Request, call_next: Any) -> Response:
        request.state.user = {"id": str(state["row"]["user_id"])}
        return await call_next(request)

    with TestClient(app) as client:
        yield client, dl, state


def test_variant_failed_structured_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _tone(tmp_path / "in.flac", 1.0)
    target = tmp_path / "out.opus"

    def run_for(rc: int | None, *, raise_exc: Exception | None = None) -> VariantFailed:
        def fake_run(cmd: list[str], **kwargs: Any) -> Any:
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, stdout=b'{"streams":[{"codec_name":"flac"}],"format":{"duration":"1.0"}}')
            if raise_exc is not None:
                raise raise_exc
            return subprocess.CompletedProcess(cmd, rc or 0)

        monkeypatch.setattr("app.variants.subprocess.run", fake_run)
        with pytest.raises(VariantFailed) as info:
            make_opus(source, target)
        return info.value

    e69 = run_for(69)
    assert (e69.code, e69.kind, str(e69)) == (69, "decode_corrupt", "ffmpeg exited with code 69")

    e1 = run_for(1)
    assert (e1.code, e1.kind, str(e1)) == (1, "ffmpeg_error", "ffmpeg exited with code 1")

    et = run_for(None, raise_exc=subprocess.TimeoutExpired(["ffmpeg"], 1.0))
    assert (et.code, et.kind, str(et)) == (None, "timeout", "ffmpeg timed out")

    eio = run_for(None, raise_exc=OSError("disk"))
    assert (eio.code, eio.kind, str(eio)) == (None, "io_error", "file operation failed")

    # Duration mismatch
    probe_calls = {"n": 0}

    def fake_dur_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "ffprobe":
            probe_calls["n"] += 1
            dur = "1.0" if probe_calls["n"] == 1 else "0.2"
            return subprocess.CompletedProcess(cmd, 0, stdout=f'{{"format":{{"duration":"{dur}"}}}}'.encode())
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr("app.variants.subprocess.run", fake_dur_run)
    with pytest.raises(VariantFailed) as info:
        make_opus(source, target)
    assert (info.value.code, info.value.kind, str(info.value)) == (
        None,
        "duration_mismatch",
        "duration mismatch",
    )

    # ffprobe timeout on output file
    probe_calls["n"] = 0

    def fake_probe_timeout(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "ffprobe":
            probe_calls["n"] += 1
            if probe_calls["n"] == 2:
                raise subprocess.TimeoutExpired(cmd, 1.0)
            return subprocess.CompletedProcess(cmd, 0, stdout=b'{"format":{"duration":"1.0"}}')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr("app.variants.subprocess.run", fake_probe_timeout)
    with pytest.raises(VariantFailed) as info:
        make_opus(source, target)
    assert (info.value.code, info.value.kind, str(info.value)) == (
        None,
        "timeout",
        "ffprobe timed out",
    )


def test_code_69_bans_persists_notifies_and_neighbor_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    song = _song()
    bad_file = _tone(tmp_path / "bad.flac", 1.0)
    good_file = _tone(tmp_path / "good.flac", 1.0)
    ext = _MockExt({"bad1": (bad_file, "v1:bad"), "good1": (good_file, "v1:good")})
    vdir = tmp_path / "variants"

    _patch_make_opus(
        monkeypatch,
        VariantFailed("ffmpeg exited with code 69", code=69, kind="decode_corrupt"),
    )

    with running_extension(ext.app()) as url, TestClient(_core(url, song, vdir)) as client:
        old_token, first = _play_and_stream(client, song)
        assert first.status_code == 200

        store_path = vdir / "bad_assets.json"

        def _persisted_and_notified() -> bool:
            if not store_path.is_file() or len(ext.failed_calls) != 1:
                return False
            saved = json.loads(store_path.read_text(encoding="utf-8"))
            return saved.get("mock:bad1", {}).get("ext_notified") is True

        assert _wait(_persisted_and_notified, 10.0)

        data = json.loads(store_path.read_text(encoding="utf-8"))
        assert data["mock:bad1"]["reason"] == "confirmed_decode_failure"
        assert data["mock:bad1"]["ext_name"] == "mock"
        assert data["mock:bad1"]["ext_file_id"] == "bad1"
        assert data["mock:bad1"]["file_version"] == "v1:bad"
        assert data["mock:bad1"]["ext_notified"] is True
        assert isinstance(data["mock:bad1"]["marked_at"], float)

        assert ext.failed_calls[0] == {
            "id": "bad1",
            "reason": "confirmed_decode_failure",
            "file_version": "v1:bad",
        }
        assert not asset_variant_path(vdir, "mock:bad1").exists()
        assert not list(vdir.rglob("*.src"))

        # Replaying old stream token returns 410
        assert client.get(f"/v1/stream/{old_token}").status_code == 410

        # New playback skips quarantined bad1 and selects healthy good1
        monkeypatch.setattr("app.main.make_opus", make_opus)
        _, neighbor = _play_and_stream(client, song)
        assert neighbor.status_code == 200
        assert neighbor.content == good_file.read_bytes()


def test_lost_notification_survives_restart_and_retries_with_file_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    song = _song()
    bad_file = _tone(tmp_path / "bad.flac", 1.0)
    ext = _MockExt({"bad1": (bad_file, "ver-42")})
    ext.fail_status = 500
    vdir = tmp_path / "variants"

    _patch_make_opus(
        monkeypatch,
        VariantFailed("ffmpeg exited with code 69", code=69, kind="decode_corrupt"),
    )

    with running_extension(ext.app()) as url:
        with TestClient(_core(url, song, vdir)) as client:
            old_token, resp = _play_and_stream(client, song)
            assert resp.status_code == 200
            assert _wait(lambda: len(ext.failed_calls) == 1, 10.0)
            assert _wait(lambda: client.get(f"/v1/stream/{old_token}").status_code == 410, 10.0)

        saved = json.loads((vdir / "bad_assets.json").read_text(encoding="utf-8"))
        assert saved["mock:bad1"]["ext_notified"] is False
        assert saved["mock:bad1"]["file_version"] == "ver-42"

        # Restart with extension recovered: quarantine persists and notification retries
        ext.fail_status = 204
        with TestClient(_core(url, song, vdir)) as client2:
            assert client2.app.state.bad_assets.is_bad("mock:bad1") is True
            assert _wait(lambda: len(ext.failed_calls) == 2, 10.0)
            assert ext.failed_calls[1] == {
                "id": "bad1",
                "reason": "confirmed_decode_failure",
                "file_version": "ver-42",
            }
            updated = json.loads((vdir / "bad_assets.json").read_text(encoding="utf-8"))
            assert updated["mock:bad1"]["ext_notified"] is True
            assert client2.post("/v1/playback", json={"track_id": song["id"]}).status_code == 409


def test_clear_bad_asset_requires_extension_confirmation(tmp_path: Path) -> None:
    ext = _MockExt({})
    vdir = tmp_path / "variants"
    store = BadAssetStore(vdir)
    store.mark_bad(
        "mock:bad1",
        ext_name="mock",
        ext_file_id="bad1",
        file_version="ver-99",
        ext_notified=True,
    )

    with running_extension(ext.app()) as url:
        client = Extensions({"mock": url})
        ext.unquarantine_status = 503
        assert store.clear_bad_asset("mock:bad1", extensions=client) is False
        assert store.is_bad("mock:bad1") is True

        ext.unquarantine_status = 204
        assert store.clear_bad_asset("mock:bad1", extensions=client) is True
        assert store.is_bad("mock:bad1") is False
        assert ext.unquarantine_calls[-1] == {"id": "bad1", "file_version": "ver-99"}


def test_notify_and_clear_are_serialized_no_late_requarantine(tmp_path: Path) -> None:
    vdir = tmp_path / "variants"
    store = BadAssetStore(vdir)
    events: list[str] = []
    failed_started = threading.Event()
    allow_failed = threading.Event()
    clear_started = threading.Event()
    allow_clear = threading.Event()
    quarantined: set[tuple[str, str | None]] = set()

    class _OrderedExt:
        def failed_sync(
            self, name: str, file_id: str, reason: str, *, file_version: str | None = None
        ) -> bool:
            events.append("failed:start")
            failed_started.set()
            allow_failed.wait(5.0)
            quarantined.add((file_id, file_version))
            events.append("failed:end")
            return True

        def unquarantine_sync(
            self, name: str, file_id: str, *, file_version: str | None = None
        ) -> bool:
            events.append("clear:start")
            clear_started.set()
            allow_clear.wait(5.0)
            quarantined.discard((file_id, file_version))
            events.append("clear:end")
            return True

    ext = _OrderedExt()
    # Case 1: failed_sync enters first; clear_bad_asset must wait until it finishes.
    store.mark_bad("mock:a1", ext_name="mock", ext_file_id="a1", file_version="v1", ext_notified=False)
    t_fail = threading.Thread(
        target=lambda: store.notify_bad_asset("mock:a1", extensions=ext, file_version="v1")
    )
    t_clear = threading.Thread(target=lambda: store.clear_bad_asset("mock:a1", extensions=ext))
    t_fail.start()
    assert failed_started.wait(5.0)
    t_clear.start()
    assert not clear_started.wait(0.05)
    allow_failed.set()
    allow_clear.set()
    t_fail.join(5.0)
    t_clear.join(5.0)
    assert events == ["failed:start", "failed:end", "clear:start", "clear:end"]
    assert not store.is_bad("mock:a1")
    assert ("a1", "v1") not in quarantined

    # Case 2: clear_bad_asset enters first; retry_pending_notifications skips cleared entry.
    events.clear()
    clear_started.clear()
    allow_clear.clear()
    store.mark_bad("mock:a2", ext_name="mock", ext_file_id="a2", file_version="v2", ext_notified=False)
    pending = store.pending_notifications()
    assert len(pending) == 1
    t_clear2 = threading.Thread(target=lambda: store.clear_bad_asset("mock:a2", extensions=ext))
    t_retry = threading.Thread(target=lambda: store.retry_pending_notifications(ext))
    t_clear2.start()
    assert clear_started.wait(5.0)
    t_retry.start()
    allow_clear.set()
    t_clear2.join(5.0)
    t_retry.join(5.0)
    assert events == ["clear:start", "clear:end"]
    assert not store.is_bad("mock:a2")
    assert ("a2", "v2") not in quarantined


@pytest.mark.parametrize(
    "exc",
    [
        VariantFailed("ffmpeg exited with code 1", code=1, kind="ffmpeg_error"),
        VariantFailed("ffmpeg timed out", kind="timeout"),
        VariantFailed("duration mismatch", kind="duration_mismatch"),
        VariantFailed("file operation failed", kind="io_error"),
    ],
)
def test_non_69_failures_do_not_ban(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: VariantFailed
) -> None:
    song = _song()
    f = _tone(tmp_path / "src.flac", 1.0)
    ext = _MockExt({"one": (f, "ver-1")})
    vdir = tmp_path / "variants"
    _patch_make_opus(monkeypatch, exc)

    with running_extension(ext.app()) as url, TestClient(_core(url, song, vdir)) as client:
        token, resp = _play_and_stream(client, song)
        assert resp.status_code == 200
        # Wait for worker executor to complete
        assert _wait(lambda: not client.app.state.variant_pending, 10.0)
        assert not (vdir / "bad_assets.json").exists()
        assert client.app.state.bad_assets.is_bad("mock:one") is False
        assert ext.failed_calls == []
        assert client.get(f"/v1/stream/{token}").status_code == 200


def test_downloads_block_quarantined_asset_in_finish_and_file_route(
    tmp_path: Path,
) -> None:
    user_id = uuid.uuid4()
    track_id = uuid.uuid4()
    media = tmp_path / "done.opus"
    media.write_bytes(b"corrupt-bytes")
    quarantined = {"mock:bad1"}

    # finish() must not mark quarantined asset ready and must delete file
    prep_row = {
        "id": 1,
        "user_id": user_id,
        "track_id": track_id,
        "state": "preparing",
        "asset": "mock:bad1",
        "media_path": str(media),
        "format": None,
        "bytes": None,
    }
    with _fake_downloads_app(prep_row, lambda a: a in quarantined) as (_, dl, state):
        asyncio.run(dl.finish(prep_row, media, "opus"))
        assert state["row"]["state"] == "failed"
        assert not media.exists()

    # Already-ready download with quarantined asset returns 409 on GET and HEAD
    media2 = tmp_path / "ready.opus"
    media2.write_bytes(b"old-bytes")
    for method in ("GET", "HEAD"):
        ready_row = {
            "id": 2,
            "user_id": user_id,
            "track_id": track_id,
            "state": "ready",
            "asset": "mock:bad1",
            "media_path": str(media2),
            "format": "opus",
            "bytes": len(b"old-bytes"),
        }
        with _fake_downloads_app(ready_row, lambda a: a in quarantined) as (client, _, state):
            resp = client.request(method, f"/v1/downloads/{track_id}/file")
            assert resp.status_code == 409
            if method == "GET":
                assert resp.json() == {"status": "asset_quarantined"}
            assert state["row"]["state"] == "failed"


def test_downloads_quarantine_race_during_stat_and_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id = uuid.uuid4()
    track_id = uuid.uuid4()
    orig_to_thread = asyncio.to_thread

    def _row(row_id: int, state: str, media: Path) -> dict[str, Any]:
        return {
            "id": row_id,
            "user_id": user_id,
            "track_id": track_id,
            "state": state,
            "asset": "mock:race1",
            "media_path": str(media),
            "format": "opus" if state == "ready" else None,
            "bytes": media.stat().st_size if state == "ready" else None,
        }

    # Case 1: finish() — asset quarantined during stat()
    media_stat = tmp_path / "stat.opus"
    media_stat.write_bytes(b"lossy-bytes")
    bad_set: set[str] = set()
    prep = _row(10, "preparing", media_stat)
    with _fake_downloads_app(prep, lambda a: a in bad_set) as (_, dl, state):
        async def flip_during_stat(fn: Any, *args: Any, **kwargs: Any) -> Any:
            res = await orig_to_thread(fn, *args, **kwargs)
            if fn is not media_stat.unlink:
                bad_set.add("mock:race1")
            return res

        monkeypatch.setattr("app.downloads.asyncio.to_thread", flip_during_stat)
        asyncio.run(dl.finish(prep, media_stat, "opus"))
        monkeypatch.setattr("app.downloads.asyncio.to_thread", orig_to_thread)
        assert state["row"]["state"] == "failed"
        assert not media_stat.exists()

    # Case 2: finish() — asset quarantined during connect()
    media_conn = tmp_path / "conn.opus"
    media_conn.write_bytes(b"lossy-bytes")
    bad_set.clear()
    prep2 = _row(11, "preparing", media_conn)
    with _fake_downloads_app(prep2, lambda a: a in bad_set) as (_, dl, state):
        orig_connect = dl.connect

        @asynccontextmanager
        async def flip_connect() -> Any:
            bad_set.add("mock:race1")
            async with orig_connect() as conn:
                yield conn

        dl.connect = flip_connect  # type: ignore[method-assign]
        asyncio.run(dl.finish(prep2, media_conn, "opus"))
        assert state["row"]["state"] == "failed"
        assert not media_conn.exists()

    # Case 3: GET and HEAD /v1/downloads/{track_id}/file — quarantined during path.stat()
    media_file = tmp_path / "serve.opus"
    media_file.write_bytes(b"ready-bytes")
    for method in ("GET", "HEAD"):
        bad_set.clear()
        ready = _row(12, "ready", media_file)
        with _fake_downloads_app(ready, lambda a: a in bad_set) as (client, _, state):
            async def flip_on_file_stat(fn: Any, *args: Any, **kwargs: Any) -> Any:
                res = await orig_to_thread(fn, *args, **kwargs)
                bad_set.add("mock:race1")
                return res

            monkeypatch.setattr("app.downloads.asyncio.to_thread", flip_on_file_stat)
            resp = client.request(method, f"/v1/downloads/{track_id}/file")
            monkeypatch.setattr("app.downloads.asyncio.to_thread", orig_to_thread)
            assert resp.status_code == 409
            if method == "GET":
                assert resp.json() == {"status": "asset_quarantined"}
            else:
                assert "content-type" not in resp.headers or "ogg" not in resp.headers["content-type"]
            assert state["row"]["state"] == "failed"


def test_asset_version_helpers_and_invalidate_stale_variant(tmp_path: Path) -> None:
    asset = "mock:track1"
    opus = asset_variant_path(tmp_path, asset)
    ver = asset_version_path(tmp_path, asset)
    assert ver == opus.with_suffix(".version")
    assert read_asset_version(tmp_path, asset) is None

    # Empty cache (read_asset_version is None) != non-empty current version -> True.
    assert invalidate_stale_variant(tmp_path, asset, "v1") is True
    assert invalidate_stale_variant(tmp_path, "invalid", "v1") is False

    # Legacy .opus without .version -> invalidated when current_file_version is known.
    opus.parent.mkdir(parents=True, exist_ok=True)
    opus.write_bytes(b"old-opus")
    assert invalidate_stale_variant(tmp_path, asset, None) is False
    assert invalidate_stale_variant(tmp_path, asset, "  ") is False
    assert opus.exists()
    assert invalidate_stale_variant(tmp_path, asset, "v1") is True
    assert not opus.exists()
    assert not ver.exists()

    # Atomic write + matching version keeps cached Opus.
    opus.write_bytes(b"v1-opus")
    write_asset_version(tmp_path, asset, "v1")
    assert read_asset_version(tmp_path, asset) == "v1"
    assert not list(ver.parent.glob("*.tmp"))
    assert invalidate_stale_variant(tmp_path, asset, "v1") is False
    assert opus.exists()

    # Changing version deletes both .opus and .version.
    assert invalidate_stale_variant(tmp_path, asset, "v2") is True
    assert not opus.exists()
    assert not ver.exists()
    assert read_asset_version(tmp_path, asset) is None


def test_stream_invalidates_stale_opus_and_writes_new_file_version(tmp_path: Path) -> None:
    song = _song()
    f_v1 = _tone(tmp_path / "v1.flac", 1.0)
    f_v2 = _tone(tmp_path / "v2.flac", 2.0)
    ext = _MockExt({"one": (f_v1, "v1")})
    vdir = tmp_path / "variants"
    opus = asset_variant_path(vdir, "mock:one")

    with running_extension(ext.app()) as url, TestClient(_core(url, song, vdir)) as client:
        _, resp1 = _play_and_stream(client, song)
        assert resp1.status_code == 200
        assert _wait(
            lambda: opus.is_file() and read_asset_version(vdir, "mock:one") == "v1",
            15.0,
        )
        old_opus_bytes = opus.read_bytes()

        # Serving v1 again hits cached Opus with ETag tied to file_version v1.
        _, resp1_cached = _play_and_stream(client, song)
        assert resp1_cached.status_code == 200
        assert resp1_cached.content == old_opus_bytes
        assert ":fv:v1" in resp1_cached.headers["etag"]

        # File changes to v2 -> stream() invalidates v1 Opus, serves v2 FLAC, rebuilds v2 Opus.
        ext.files["one"] = (f_v2, "v2")
        _, resp2 = _play_and_stream(client, song)
        assert resp2.status_code == 200
        assert resp2.content == f_v2.read_bytes()
        assert _wait(
            lambda: opus.is_file() and read_asset_version(vdir, "mock:one") == "v2",
            15.0,
        )
        assert opus.read_bytes() != old_opus_bytes

        # Cached v2 Opus carries ETag tied to v2 and differs from v1 ETag.
        _, resp2_cached = _play_and_stream(client, song)
        assert resp2_cached.status_code == 200
        assert ":fv:v2" in resp2_cached.headers["etag"]
        assert resp2_cached.headers["etag"] != resp1_cached.headers["etag"]

        # Even when /v1/prepare omits file_version and in-memory cache is cleared (restart),
        # /v1/files X-Apertono-File-Version: v3 invalidates stale v2 Opus.
        ext.omit_prepare_file_version = True
        ext.files["one"] = (f_v1, "v3")
        client.app.state.asset_versions.clear()
        _, resp3 = _play_and_stream(client, song)
        assert resp3.status_code == 200
        assert resp3.content == f_v1.read_bytes()
        assert _wait(
            lambda: opus.is_file() and read_asset_version(vdir, "mock:one") == "v3",
            15.0,
        )


def test_make_opus_never_exposes_opus_without_matching_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    song = _song()
    f_v2 = _tone(tmp_path / "v2.flac", 1.0)
    ext = _MockExt({"one": (f_v2, "v2")})
    vdir = tmp_path / "variants"
    opus = asset_variant_path(vdir, "mock:one")
    seen_without_version: list[bool] = []
    real_replace = os.replace

    def check_before_publish(src: Any, dst: Any) -> None:
        if Path(dst) == opus:
            seen_without_version.append(read_asset_version(vdir, "mock:one") != "v2")
            assert not opus.exists()
        real_replace(src, dst)

    monkeypatch.setattr("app.main.os.replace", check_before_publish)

    with running_extension(ext.app()) as url, TestClient(_core(url, song, vdir)) as client:
        _, resp = _play_and_stream(client, song)
        assert resp.status_code == 200
        assert _wait(
            lambda: opus.is_file() and read_asset_version(vdir, "mock:one") == "v2",
            15.0,
        )
        assert seen_without_version == [False]
        assert not invalidate_stale_variant(vdir, "mock:one", "v2")
        assert opus.is_file()
