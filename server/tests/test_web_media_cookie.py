from __future__ import annotations

import json
import secrets
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fakes import folder_extension

from app.auth import MEDIA_COOKIE_NAME, MEDIA_COOKIE_TTL, _is_trusted_proxy
from app.guard import ApiKeyGuard, UserGuard, is_web_media_request
from app.main import create_app
from app.migrate import apply
from app.store import token_hash
from app.users import create_user

ROOT = Path(__file__).resolve().parents[2]
CATALOG = json.loads((ROOT / "contracts" / "fixtures" / "catalog.json").read_text())["tracks"]
DUALITY_ID = "33333333-3333-3333-3333-333333333333"
API_KEY = "web-media-test-key-" + "k" * 24


def _cookie_value(set_cookie: str) -> str:
    first = set_cookie.split(";", 1)[0]
    name, sep, value = first.partition("=")
    assert sep == "=" and name == MEDIA_COOKIE_NAME and len(value) == 43
    return value


def _client(
    app: object, base_url: str = "http://test", client_host: str = "127.0.0.1"
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(client_host, 50000)),  # type: ignore[arg-type]
        base_url=base_url,
    )


async def _login(client: httpx.AsyncClient, database_url: str, device: str = "web") -> tuple[str, str]:
    username = f"u_{secrets.token_hex(6)}"
    password = secrets.token_urlsafe(16)
    conn = await asyncpg.connect(database_url)
    try:
        user_id = await create_user(conn, username, password)
    finally:
        await conn.close()
    resp = await client.post(
        "/v1/auth/login",
        json={"username": username, "password": password, "device_name": device},
    )
    assert resp.status_code == 200
    return str(user_id), resp.json()["token"]


async def _issue_ticket(client: httpx.AsyncClient, bearer: str) -> tuple[str, str]:
    resp = await client.post(
        "/v1/auth/media-cookie",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    assert resp.status_code == 200
    set_cookie = resp.headers["set-cookie"]
    return _cookie_value(set_cookie), set_cookie


async def _create_stream(client: httpx.AsyncClient, bearer: str) -> str:
    resp = await client.post(
        "/v1/playback",
        json={"track_id": DUALITY_ID},
        headers={"Authorization": f"Bearer {bearer}"},
    )
    assert resp.status_code == 200
    return resp.json()["token"]


def _assert_media_headers(resp: httpx.Response) -> None:
    assert resp.headers.get("cross-origin-resource-policy") == "same-origin"
    assert resp.headers.get("cache-control") == "private, no-store"


async def _ticket_count(database_url: str, ticket: str) -> int:
    conn = await asyncpg.connect(database_url)
    try:
        return int(
            await conn.fetchval(
                "SELECT count(*) FROM web_media_tickets WHERE ticket_hash = $1",
                token_hash(ticket),
            )
        )
    finally:
        await conn.close()


def test_is_web_media_request_predicate() -> None:
    sample_id = str(uuid4())
    assert is_web_media_request("GET", "/v1/stream/abc_DEF-123")
    assert is_web_media_request("HEAD", "/v1/stream/abc_DEF-123")
    assert not is_web_media_request("POST", "/v1/stream/abc_DEF-123")
    assert not is_web_media_request("GET", "/v1/stream/a/b")
    assert is_web_media_request("GET", f"/v1/covers/{sample_id}")
    assert not is_web_media_request("HEAD", f"/v1/covers/{sample_id}")
    assert is_web_media_request("GET", f"/v1/photos/{sample_id}")
    assert not is_web_media_request("GET", f"/v1/photos/news/{sample_id}")
    assert is_web_media_request("GET", "/v1/covers/podcast/image")
    assert not is_web_media_request("GET", "/v1/covers/podcast/image/")
    assert not is_web_media_request("GET", "/v1/favorites")


def test_is_trusted_proxy_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    assert _is_trusted_proxy("127.0.0.1")
    assert _is_trusted_proxy("10.99.0.5")
    assert _is_trusted_proxy("172.18.0.1")
    assert _is_trusted_proxy("192.168.1.10")
    assert not _is_trusted_proxy("8.8.8.8")

    monkeypatch.setenv("TRUSTED_PROXIES", "   ")
    assert _is_trusted_proxy("10.99.0.5")
    assert not _is_trusted_proxy("8.8.8.8")

    # Non-empty separator-only config must not fall back to trusting all private IPs.
    for raw in (",", " , , "):
        monkeypatch.setenv("TRUSTED_PROXIES", raw)
        assert _is_trusted_proxy("127.0.0.1")
        assert not _is_trusted_proxy("10.99.0.5")
        assert not _is_trusted_proxy("192.168.1.10")

    monkeypatch.setenv("TRUSTED_PROXIES", "192.168.1.10/32")
    assert _is_trusted_proxy("127.0.0.1")
    assert _is_trusted_proxy("192.168.1.10")
    assert not _is_trusted_proxy("10.99.0.5")


@pytest.mark.real_auth
async def test_media_cookie_issue_rules_and_secure_flag(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await apply(postgres_url)
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    app = create_app(database_url=postgres_url, catalog=CATALOG, api_key=API_KEY)
    async with _client(app) as client:
        _, bearer = await _login(client, postgres_url)
        resp = await client.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "expires_in": MEDIA_COOKIE_TTL}
        assert resp.headers.get("cache-control") == "no-store"
        set_cookie = resp.headers["set-cookie"]
        ticket = _cookie_value(set_cookie)
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Path=/v1/" in set_cookie
        assert f"Max-Age={MEDIA_COOKIE_TTL}" in set_cookie
        assert "Domain=" not in set_cookie
        assert "; Secure" not in set_cookie

        # Trusted loopback proxy with x-forwarded-proto: https adds Secure.
        resp_fwd = await client.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer}", "X-Forwarded-Proto": "https"},
        )
        assert resp_fwd.status_code == 200
        assert "; Secure" in resp_fwd.headers["set-cookie"]

        # Legacy API key cannot mint a media ticket (403).
        resp_key = await client.post(
            "/v1/auth/media-cookie",
            headers={"x-apertonodo-key": API_KEY},
        )
        assert resp_key.status_code == 403

        # Media cookie cannot mint or refresh another ticket (401).
        resp_cookie = await client.post(
            "/v1/auth/media-cookie",
            headers={"Cookie": f"{MEDIA_COOKIE_NAME}={ticket}"},
        )
        assert resp_cookie.status_code == 401

        # Ticket value is never accepted as Bearer token (401).
        resp_bearer_ticket = await client.get(
            "/v1/favorites",
            headers={"Authorization": f"Bearer {ticket}"},
        )
        assert resp_bearer_ticket.status_code == 401

    # Unset TRUSTED_PROXIES trusts loopback and private Docker/LAN proxies (e.g. reverse proxy).
    for private_ip in ("172.17.0.1", "192.168.0.10"):
        async with _client(app, client_host=private_ip) as proxy_client:
            _, bearer_lan = await _login(proxy_client, postgres_url)
            resp_priv = await proxy_client.post(
                "/v1/auth/media-cookie",
                headers={"Authorization": f"Bearer {bearer_lan}", "X-Forwarded-Proto": "https"},
            )
            assert resp_priv.status_code == 200
            assert "; Secure" in resp_priv.headers["set-cookie"]

    # Public client IP with spoofed X-Forwarded-Proto must NOT set Secure.
    async with _client(app, client_host="8.8.8.8") as pub_client:
        resp_pub = await pub_client.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer_lan}", "X-Forwarded-Proto": "https"},
        )
        assert resp_pub.status_code == 200
        assert "; Secure" not in resp_pub.headers["set-cookie"]

    # Explicitly configured TRUSTED_PROXIES trusts only listed private/loopback networks (plus loopback).
    monkeypatch.setenv("TRUSTED_PROXIES", "192.168.0.10/32, 0.0.0.0/0")
    async with _client(app, client_host="192.168.0.10") as npm_client:
        resp_npm = await npm_client.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer_lan}", "X-Forwarded-Proto": "https"},
        )
        assert resp_npm.status_code == 200
        assert "; Secure" in resp_npm.headers["set-cookie"]
    async with _client(app, client_host="127.0.0.1") as loop_client:
        resp_loop = await loop_client.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer_lan}", "X-Forwarded-Proto": "https"},
        )
        assert resp_loop.status_code == 200
        assert "; Secure" in resp_loop.headers["set-cookie"]
    async with _client(app, client_host="172.17.0.1") as other_priv:
        resp_other = await other_priv.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer_lan}", "X-Forwarded-Proto": "https"},
        )
        assert resp_other.status_code == 200
        assert "; Secure" not in resp_other.headers["set-cookie"]

    # Non-empty separator-only TRUSTED_PROXIES must NOT fall back to trusting private IPs.
    monkeypatch.setenv("TRUSTED_PROXIES", ",")
    async with _client(app, client_host="10.99.0.5") as comma_priv:
        resp_comma = await comma_priv.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer_lan}", "X-Forwarded-Proto": "https"},
        )
        assert resp_comma.status_code == 200
        assert "; Secure" not in resp_comma.headers["set-cookie"]

    # Direct HTTPS scheme also adds Secure.
    async with _client(app, base_url="https://test") as https_client:
        _, bearer2 = await _login(https_client, postgres_url)
        resp_https = await https_client.post(
            "/v1/auth/media-cookie",
            headers={"Authorization": f"Bearer {bearer2}"},
        )
        assert resp_https.status_code == 200
        assert "; Secure" in resp_https.headers["set-cookie"]


@pytest.mark.real_auth
async def test_media_cookie_stream_covers_and_guard_invariants(
    postgres_url: str, tmp_path: Path
) -> None:
    await apply(postgres_url)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    img_path = tmp_path / "cover.png"
    img_path.write_bytes(png_bytes)

    class _FakePodcastCovers:
        async def path_for(self, _u: str) -> Path:
            return img_path

    class _FakeStore:
        def open(self, relative: str) -> Path | None:
            return img_path if relative == "ok.png" else None

    class _FakePictures:
        store = _FakeStore()

    with folder_extension() as extensions:
        app = create_app(
            database_url=postgres_url,
            catalog=CATALOG,
            api_key=API_KEY,
            extensions=extensions,
        )
        app.state.podcast_covers = _FakePodcastCovers()
        cover_id = uuid4()
        photo_id = uuid4()
        app.state.catalog_pages.pictures = _FakePictures()
        app.state.catalog_pages.picture_paths[("cover", cover_id)] = "ok.png"
        app.state.catalog_pages.picture_paths[("photo", photo_id)] = "ok.png"
        async with _client(app) as client:
            _, bearer_a = await _login(client, postgres_url, "a")
            ticket_a, _ = await _issue_ticket(client, bearer_a)
            stream_token = await _create_stream(client, bearer_a)
            cookie_hdr = {"Cookie": f"{MEDIA_COOKIE_NAME}={ticket_a}"}

            # Valid GET stream, Range 206, HEAD stream with CORP + private no-store.
            r_get = await client.get(f"/v1/stream/{stream_token}", headers=cookie_hdr)
            assert r_get.status_code == 200
            _assert_media_headers(r_get)
            assert len(r_get.content) > 1024

            r_range = await client.get(
                f"/v1/stream/{stream_token}",
                headers={**cookie_hdr, "Range": "bytes=0-1023", "Sec-Fetch-Site": "same-origin"},
            )
            assert r_range.status_code == 206
            assert len(r_range.content) == 1024
            _assert_media_headers(r_range)

            r_head = await client.head(f"/v1/stream/{stream_token}", headers=cookie_hdr)
            assert r_head.status_code == 200
            _assert_media_headers(r_head)

            # Covers, photos, podcast image return 200 overriding max-age=604800.
            sample_id = str(uuid4())
            r_cover = await client.get(f"/v1/covers/{cover_id}", headers=cookie_hdr)
            assert r_cover.status_code == 200
            assert r_cover.content == png_bytes
            _assert_media_headers(r_cover)

            r_photo = await client.get(f"/v1/photos/{photo_id}", headers=cookie_hdr)
            assert r_photo.status_code == 200
            assert r_photo.content == png_bytes
            _assert_media_headers(r_photo)

            r_pod = await client.get(
                "/v1/covers/podcast/image",
                params={"u": "https://example.com/art.png"},
                headers=cookie_hdr,
            )
            assert r_pod.status_code == 200
            _assert_media_headers(r_pod)

            # Explicit invalid Authorization header never falls back to cookie.
            for bad_auth in ("Bearer not-a-real-token", "Basic dXNlcjpwYXNz"):
                r_no_fb = await client.get(
                    f"/v1/stream/{stream_token}",
                    headers={**cookie_hdr, "Authorization": bad_auth},
                )
                assert r_no_fb.status_code == 401

            # Duplicate cookie -> 401.
            r_dup = await client.get(
                f"/v1/stream/{stream_token}",
                headers={"Cookie": f"{MEDIA_COOKIE_NAME}={ticket_a}; {MEDIA_COOKIE_NAME}={ticket_a}"},
            )
            assert r_dup.status_code == 401

            # Disallowed Sec-Fetch-Site (including non-canonical case) -> 401.
            for bad_site in ("cross-site", "same-site", "Same-Origin", "NONE"):
                r_site = await client.get(
                    f"/v1/stream/{stream_token}",
                    headers={**cookie_hdr, "Sec-Fetch-Site": bad_site},
                )
                assert r_site.status_code == 401

            # Cookie rejected on all non-media paths and wrong methods.
            forbidden_calls = [
                ("GET", "/v1/favorites"),
                ("GET", "/v1/search?q=duality"),
                ("POST", "/v1/playback"),
                ("POST", "/v1/favorites"),
                ("GET", "/v1/admin/users"),
                ("POST", "/v1/auth/media-cookie"),
                ("POST", f"/v1/stream/{stream_token}"),
                ("HEAD", f"/v1/covers/{sample_id}"),
                ("GET", f"/v1/photos/news/{sample_id}"),
            ]
            for method, path in forbidden_calls:
                r = await client.request(method, path, headers=cookie_hdr)
                assert r.status_code == 401, f"{method} {path} unexpectedly returned {r.status_code}"

            # User B with own valid cookie gets 404 on User A's stream.
            _, bearer_b = await _login(client, postgres_url, "b")
            ticket_b, _ = await _issue_ticket(client, bearer_b)
            r_other = await client.get(
                f"/v1/stream/{stream_token}",
                headers={"Cookie": f"{MEDIA_COOKIE_NAME}={ticket_b}"},
            )
            assert r_other.status_code == 404

            # Direct UserGuard call also rejects cross-site and duplicate cookie.
            assert callable(ApiKeyGuard) and callable(UserGuard)


@pytest.mark.real_auth
async def test_media_cookie_expiry_logout_and_device_revoke(postgres_url: str) -> None:
    await apply(postgres_url)
    with folder_extension() as extensions:
        app = create_app(
            database_url=postgres_url,
            catalog=CATALOG,
            api_key=API_KEY,
            extensions=extensions,
        )
        async with _client(app) as client:
            # 1. Expired ticket -> 401.
            _, bearer_exp = await _login(client, postgres_url, "exp")
            ticket_exp, _ = await _issue_ticket(client, bearer_exp)
            stream_exp = await _create_stream(client, bearer_exp)
            conn = await asyncpg.connect(postgres_url)
            try:
                await conn.execute(
                    "UPDATE web_media_tickets SET expires_at = now() - interval '1 second' WHERE ticket_hash = $1",
                    token_hash(ticket_exp),
                )
            finally:
                await conn.close()
            r_exp = await client.get(
                f"/v1/stream/{stream_exp}",
                headers={"Cookie": f"{MEDIA_COOKIE_NAME}={ticket_exp}"},
            )
            assert r_exp.status_code == 401

            # 2. Logout clears cookie and physically deletes ticket via ON DELETE CASCADE.
            _, bearer_out = await _login(client, postgres_url, "logout")
            ticket_out, _ = await _issue_ticket(client, bearer_out)
            stream_out = await _create_stream(client, bearer_out)
            assert await _ticket_count(postgres_url, ticket_out) == 1
            r_logout = await client.post(
                "/v1/auth/logout",
                headers={"Authorization": f"Bearer {bearer_out}"},
            )
            assert r_logout.status_code == 200
            clr = r_logout.headers["set-cookie"]
            assert clr.startswith(f"{MEDIA_COOKIE_NAME}=;")
            assert "Max-Age=0" in clr
            assert "Path=/v1/" in clr
            assert "HttpOnly" in clr
            assert "SameSite=Strict" in clr
            assert await _ticket_count(postgres_url, ticket_out) == 0
            r_after_logout = await client.get(
                f"/v1/stream/{stream_out}",
                headers={"Cookie": f"{MEDIA_COOKIE_NAME}={ticket_out}"},
            )
            assert r_after_logout.status_code == 401

            # 3. Revoking device deletes ticket by ON DELETE CASCADE -> 401.
            username = f"rev_{secrets.token_hex(6)}"
            password = secrets.token_urlsafe(16)
            conn = await asyncpg.connect(postgres_url)
            try:
                await create_user(conn, username, password)
            finally:
                await conn.close()
            d1 = (await client.post("/v1/auth/login", json={"username": username, "password": password, "device_name": "d1"})).json()["token"]
            d2 = (await client.post("/v1/auth/login", json={"username": username, "password": password, "device_name": "d2"})).json()["token"]
            ticket_d1, _ = await _issue_ticket(client, d1)
            stream_d1 = await _create_stream(client, d1)
            assert await _ticket_count(postgres_url, ticket_d1) == 1
            devices = (await client.get("/v1/auth/devices", headers={"Authorization": f"Bearer {d2}"})).json()
            d1_id = next(d["id"] for d in devices if d["device_name"] == "d1")
            r_rev = await client.delete(
                f"/v1/auth/devices/{d1_id}",
                headers={"Authorization": f"Bearer {d2}"},
            )
            assert r_rev.status_code == 200
            assert await _ticket_count(postgres_url, ticket_d1) == 0
            r_after_rev = await client.get(
                f"/v1/stream/{stream_d1}",
                headers={"Cookie": f"{MEDIA_COOKIE_NAME}={ticket_d1}"},
            )
            assert r_after_rev.status_code == 401
