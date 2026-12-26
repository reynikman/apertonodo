"""Tests for GET /v1/web/home and new static assets (icons.js, icon-maskable.svg, genres/*-v1.jpg)."""

from __future__ import annotations

import secrets
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.guard import OPEN_PATHS
from app.main import create_app
from app.web_player import GENRE_IMAGE_FILES, STATIC_FILES

KEY = secrets.token_urlsafe(32)


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(database_url=None, catalog=[], api_key=KEY))


def test_web_home_route_is_registered(client: TestClient) -> None:
    paths = set(client.app.openapi().get("paths", {}).keys())
    assert "/v1/web/home" in paths


def test_web_home_rejects_anonymous_and_legacy_api_key(client: TestClient) -> None:
    anon = client.get("/v1/web/home")
    assert anon.status_code == 401

    legacy = client.get("/v1/web/home", headers={"X-Flowtune-Key": KEY})
    assert legacy.status_code == 401
    assert legacy.headers.get("cache-control") == "private, no-store"


def test_web_home_rejects_media_cookie_only(client: TestClient) -> None:
    resp = client.get("/v1/web/home", cookies={"apertonodo_media": "opaque-ticket"})
    assert resp.status_code == 401


def test_web_home_returns_503_with_bearer_when_database_missing(client: TestClient) -> None:
    resp = client.get("/v1/web/home", headers={"Authorization": "Bearer fake-token"})
    assert resp.status_code == 503


def test_guard_open_paths_matches_all_web_player_assets() -> None:
    assert "/app/icons.js" in OPEN_PATHS
    assert "/app/icon-maskable.svg" in OPEN_PATHS
    for suffix in GENRE_IMAGE_FILES:
        assert f"/app{suffix}" in OPEN_PATHS
    for suffix in STATIC_FILES:
        if suffix != "/":
            assert f"/app{suffix}" in OPEN_PATHS


@pytest.mark.parametrize(
    ("path", "media_type", "cache_control"),
    [
        ("/app/icons.js", "text/javascript; charset=utf-8", "no-store"),
        ("/app/icon-maskable.svg", "image/svg+xml; charset=utf-8", "public, max-age=86400"),
        *[(f"/app{suffix}", "image/jpeg", "public, max-age=31536000, immutable") for suffix in GENRE_IMAGE_FILES],
    ],
)
def test_new_static_assets_accessible_anonymously_get_and_head(
    client: TestClient, path: str, media_type: str, cache_control: str
) -> None:
    get_resp = client.get(path)
    assert get_resp.status_code == 200
    assert get_resp.headers["content-type"] == media_type
    assert get_resp.headers["cache-control"] == cache_control
    assert len(get_resp.content) > 0

    head_resp = client.head(path)
    assert head_resp.status_code == 200
    assert head_resp.headers["content-type"] == media_type
    assert head_resp.headers["cache-control"] == cache_control


def test_web_home_returns_empty_library_payload_for_authenticated_user(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(database_url=None, catalog=[], api_key=KEY)
    fake_conn = AsyncMock()
    fake_conn.fetchval = AsyncMock(return_value=0)
    fake_conn.fetch = AsyncMock(return_value=[])
    fake_conn.close = AsyncMock()
    app.state.library.connect = AsyncMock(return_value=fake_conn)

    async def fake_genres(_conn: object) -> list[dict[str, object]]:
        return [{"id": "rock", "name": "Rock", "name_ru": "Рок", "artists": 42}]

    monkeypatch.setattr("app.web_home.get_genres", fake_genres)

    # Call handler directly with an authenticated user session on request.state.user
    from starlette.requests import Request
    from app.web_home import web_home
    import asyncio

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/v1/web/home",
        "headers": [(b"authorization", b"Bearer test-session-token")],
        "app": app,
    }
    req = Request(scope)
    req.state.user = {"id": "00000000-0000-4000-8000-000000000001", "username": "alice"}
    resp = asyncio.run(web_home(req))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, no-store"
    import json

    body = json.loads(resp.body.decode("utf-8"))
    assert body["favorites"]["count"] == 0
    assert body["playlists"] == []
    assert body["recent_tracks"] == []
    assert body["recent_artists"] == []
    assert body["podcasts"]["subscription_count"] == 0
    assert body["books"]["shelf_count"] == 0
    assert body["genres"][0]["id"] == "rock"
    fake_conn.close.assert_awaited_once()
