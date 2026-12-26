"""Tests for W3A-06B: OpenSubsonic cover art endpoint (`getCoverArt`)."""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import threading
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from xml.etree import ElementTree

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app import images
from app.subsonic import SubsonicUser, install_subsonic
from app.subsonic_covers import register_cover_methods
from app.subsonic_models import album_id, artist_id

NS = "{http://subsonic.org/restapi}"
API_KEY = "k-cover-test"
USER = SubsonicUser(id=str(uuid4()), username="listener")


class _MapAuth:
    def __init__(self, users: dict[str, SubsonicUser]) -> None:
        self._users = users

    async def by_password(self, username: str, password: str) -> SubsonicUser | None:
        return None

    async def by_api_key(self, api_key: str) -> SubsonicUser | None:
        return self._users.get(api_key)


class _FakeConn:
    def __init__(self, albums: dict[UUID, str], artists: dict[UUID, str]) -> None:
        self._albums = albums
        self._artists = artists
        self.closed = False

    async def fetchval(self, sql: str, *args: Any) -> str | None:
        key = args[0]
        assert isinstance(key, UUID)
        if "album_images" in sql:
            return self._albums.get(key)
        if "artist_photos" in sql:
            return self._artists.get(key)
        raise AssertionError(f"unexpected SQL: {sql}")

    async def close(self) -> None:
        self.closed = True


def _make_image(tmp_path: Path, name: str, side: int = 128) -> bytes:
    path = tmp_path / name
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=navy:s={side}x{side}",
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


def _max_side(blob: bytes, tmp_path: Path, suffix: str) -> int:
    path = tmp_path / f"probe.{suffix}"
    path.write_bytes(blob)
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return max(int(v) for v in out.split(","))


def _make_app(
    *,
    store: images.Store | None = None,
    database_url: str | None = "postgresql://fake/test",
) -> FastAPI:
    app = FastAPI()
    if store is not None:
        app.state.images = store
    reg = install_subsonic(
        app,
        auth=_MapAuth({API_KEY: USER}),
        server_version="0.9.0",
        database_url=database_url,
    )
    register_cover_methods(reg)
    return app


def _patch_db(
    monkeypatch: pytest.MonkeyPatch,
    *,
    albums: dict[UUID, str] | None = None,
    artists: dict[UUID, str] | None = None,
) -> list[_FakeConn]:
    conns: list[_FakeConn] = []

    async def _connect(_url: str) -> _FakeConn:
        conn = _FakeConn(albums or {}, artists or {})
        conns.append(conn)
        return conn

    monkeypatch.setattr(asyncpg, "connect", _connect)
    return conns


async def _call(
    client: httpx.AsyncClient, *, fmt: str = "json", **params: str
) -> httpx.Response:
    return await client.get(
        "/rest/getCoverArt", params={"apiKey": API_KEY, "f": fmt, **params}
    )


def _assert_error(resp: httpx.Response, code: int, *, fmt: str = "json") -> None:
    assert resp.status_code == 200
    if fmt == "json":
        body = resp.json()["subsonic-response"]
        assert body["status"] == "failed"
        assert body["error"]["code"] == code
    else:
        root = ElementTree.fromstring(resp.content)
        assert root.attrib["status"] == "failed"
        err = root.find(f"{NS}error")
        assert err is not None
        assert err.attrib["code"] == str(code)


def _expected_etag(data: bytes) -> str:
    return f'"{hashlib.sha256(data).hexdigest()[:32]}"'


async def test_album_and_artist_covers_and_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = images.Store(tmp_path / "images")
    jpg = _make_image(tmp_path, "album.jpg", 128)
    png = _make_image(tmp_path, "artist.png", 128)
    assert images.kind_of(jpg) == "jpg"
    assert images.kind_of(png) == "png"

    al_uid, ar_uid = uuid4(), uuid4()
    al_rel = store.save("covers", str(al_uid), jpg, "jpg")
    ar_rel = store.save("photos", str(ar_uid), png, "png")
    conns = _patch_db(monkeypatch, albums={al_uid: al_rel}, artists={ar_uid: ar_rel})
    app = _make_app(store=store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_al = await _call(client, id=album_id(al_uid))
        assert r_al.status_code == 200
        assert r_al.headers["content-type"] == images.CONTENT_TYPE["jpg"]
        assert r_al.headers["cache-control"] == "public, max-age=86400"
        assert r_al.headers["etag"] == _expected_etag(jpg)
        assert r_al.content == jpg

        r_ar = await _call(client, id=artist_id(ar_uid))
        assert r_ar.status_code == 200
        assert r_ar.headers["content-type"] == images.CONTENT_TYPE["png"]
        assert r_ar.headers["cache-control"] == "public, max-age=86400"
        assert r_ar.headers["etag"] == _expected_etag(png)
        assert r_ar.content == png

        # Bare UUID resolves as album cover via parse_cover_id.
        r_bare = await _call(client, id=str(al_uid))
        assert r_bare.status_code == 200
        assert r_bare.content == jpg

    assert all(c.closed for c in conns)


async def test_image_dir_env_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "env_images"
    store = images.Store(root)
    jpg = _make_image(tmp_path, "env.jpg", 96)
    al_uid = uuid4()
    rel = store.save("covers", str(al_uid), jpg, "jpg")
    _patch_db(monkeypatch, albums={al_uid: rel})
    monkeypatch.setenv("IMAGE_DIR", str(root))
    app = _make_app(store=None)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await _call(client, id=album_id(al_uid))
        assert resp.status_code == 200
        assert resp.headers["content-type"] == images.CONTENT_TYPE["jpg"]
        assert resp.content == jpg


async def test_resize_runs_in_worker_thread_and_updates_etag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = images.Store(tmp_path / "images")
    large = _make_image(tmp_path, "big.png", 400)
    al_uid = uuid4()
    rel = store.save("covers", str(al_uid), large, "png")
    _patch_db(monkeypatch, albums={al_uid: rel})

    loop_thread = threading.get_ident()
    shrink_threads: list[int] = []
    shrink_sides: list[int] = []
    real_shrink = images.shrink

    def _spy_shrink(blob: bytes, side: int) -> bytes:
        shrink_threads.append(threading.get_ident())
        shrink_sides.append(side)
        return real_shrink(blob, side)

    monkeypatch.setattr(images, "shrink", _spy_shrink)
    app = _make_app(store=store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        orig = await _call(client, id=album_id(al_uid))
        resized = await _call(client, id=album_id(al_uid), size="200")

    assert shrink_threads
    assert all(tid != loop_thread for tid in shrink_threads)
    assert shrink_sides == [200]
    assert resized.status_code == 200
    assert resized.headers["content-type"] == images.CONTENT_TYPE["jpg"]
    assert resized.headers["cache-control"] == "public, max-age=86400"
    assert resized.headers["etag"] == _expected_etag(resized.content)
    assert resized.headers["etag"] != orig.headers["etag"]
    assert _max_side(resized.content, tmp_path, "jpg") == 200


async def test_corrupt_or_unknown_kind_returns_70_not_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = images.Store(tmp_path / "images")
    corrupt_uid, unknown_uid, bad_shrink_uid = uuid4(), uuid4(), uuid4()
    corrupt_rel = store.save("covers", str(corrupt_uid), b"not-an-image", "jpg")
    jpg = _make_image(tmp_path, "ok.jpg", 64)
    unknown_rel = store.save("covers", str(unknown_uid), jpg, "jpg")
    bad_shrink_rel = store.save("covers", str(bad_shrink_uid), jpg, "jpg")
    _patch_db(
        monkeypatch,
        albums={
            corrupt_uid: corrupt_rel,
            unknown_uid: unknown_rel,
            bad_shrink_uid: bad_shrink_rel,
        },
    )
    app = _make_app(store=store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # kind_of -> None on unrecognized bytes
        _assert_error(await _call(client, id=album_id(corrupt_uid)), 70)
        _assert_error(await _call(client, id=album_id(corrupt_uid), fmt="xml"), 70, fmt="xml")

        # kind_of -> format not in images.CONTENT_TYPE
        with monkeypatch.context() as mp:
            mp.setattr(images, "kind_of", lambda _blob: "webp")
            _assert_error(await _call(client, id=album_id(unknown_uid)), 70)

        # shrink returns unrecognized bytes -> 70, never KeyError/500
        with monkeypatch.context() as mp:
            mp.setattr(images, "shrink", lambda _blob, _side: b"corrupt")
            _assert_error(
                await _call(client, id=album_id(bad_shrink_uid), size="128"), 70
            )


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"id": ""},
        {"id": album_id(uuid4()), "size": "-1"},
        {"id": album_id(uuid4()), "size": "0"},
        {"id": album_id(uuid4()), "size": "31"},
        {"id": album_id(uuid4()), "size": "2049"},
        {"id": album_id(uuid4()), "size": "abc"},
        {"id": album_id(uuid4()), "size": ""},
    ],
)
async def test_invalid_params_return_10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, params: dict[str, str]
) -> None:
    _patch_db(monkeypatch)
    app = _make_app(store=images.Store(tmp_path / "images"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        _assert_error(await _call(client, **params), 10)


@pytest.mark.parametrize(
    "bad_id",
    [
        "../etc/passwd",
        "al-../etc/passwd",
        "ar-not-a-uuid",
        "garbage",
    ],
)
async def test_traversal_and_malformed_ids_return_70(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    _patch_db(monkeypatch)
    app = _make_app(store=images.Store(tmp_path / "images"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        _assert_error(await _call(client, id=bad_id), 70)


async def test_missing_cover_and_db_traversal_return_70(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = images.Store(tmp_path / "images")
    missing_file_uid, traversal_uid, absent_uid = uuid4(), uuid4(), uuid4()
    _patch_db(
        monkeypatch,
        albums={
            missing_file_uid: "covers/no/such-file.jpg",
            traversal_uid: "../../etc/passwd",
        },
    )
    app = _make_app(store=store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        _assert_error(await _call(client, id=album_id(absent_uid)), 70)
        _assert_error(await _call(client, id=artist_id(uuid4())), 70)
        _assert_error(await _call(client, id=album_id(missing_file_uid)), 70)
        _assert_error(await _call(client, id=album_id(traversal_uid)), 70)

    # No IMAGE_DIR and no app.state.images
    monkeypatch.delenv("IMAGE_DIR", raising=False)
    app_no_store = _make_app(store=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_store), base_url="http://test"
    ) as client:
        _assert_error(await _call(client, id=album_id(absent_uid)), 70)


async def test_read_runs_via_asyncio_to_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = images.Store(tmp_path / "images")
    jpg = _make_image(tmp_path, "thread.jpg", 64)
    al_uid = uuid4()
    rel = store.save("covers", str(al_uid), jpg, "jpg")
    _patch_db(monkeypatch, albums={al_uid: rel})

    loop_thread = threading.get_ident()
    target_path = store.open(rel)
    assert target_path is not None
    read_events: list[tuple[int, int | None]] = []
    active_to_thread = threading.local()
    real_read_bytes = Path.read_bytes
    real_to_thread = asyncio.to_thread

    def _spy_read_bytes(self: Path) -> bytes:
        if self.resolve() == target_path:
            read_events.append(
                (threading.get_ident(), getattr(active_to_thread, "tid", None))
            )
        return real_read_bytes(self)

    async def _spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        def _wrapped() -> Any:
            active_to_thread.tid = threading.get_ident()
            try:
                return func(*args, **kwargs)
            finally:
                active_to_thread.tid = None

        return await real_to_thread(_wrapped)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)
    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)
    app = _make_app(store=store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await _call(client, id=album_id(al_uid))
    assert resp.status_code == 200
    assert resp.content == jpg
    assert read_events
    assert all(
        tid != loop_thread and tid == active_tid for tid, active_tid in read_events
    )
