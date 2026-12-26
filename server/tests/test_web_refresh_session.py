"""W3C-01: Persistent browser refresh sessions and tab access tokens."""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timedelta

import asyncpg
import httpx
import pytest
from fastapi import Request

from app.auth import (
    MEDIA_COOKIE_NAME,
    WEB_ACCESS_TTL,
    WEB_REFRESH_COOKIE_NAME,
    WEB_REFRESH_COOKIE_PATH,
    WEB_REFRESH_HEADER,
    WEB_REFRESH_HEADER_VALUE,
    WEB_REFRESH_IDLE_TTL,
)
from app.main import create_app
from app.migrate import apply
from app.store import token_hash
from app.users import create_user

KEY = secrets.token_urlsafe(32)
REFRESH_CSRF = {
    WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE,
    "Sec-Fetch-Site": "same-origin",
    "Origin": "http://test",
}


def _client(
    app: object, base_url: str = "http://test", client_host: str = "203.0.113.10"
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(client_host, 50000)),  # type: ignore[arg-type]
        base_url=base_url,
    )


def _extract_named_cookie(set_cookie_headers: list[str], name: str) -> tuple[str, str]:
    for header in set_cookie_headers:
        first = header.split(";", 1)[0]
        cname, sep, value = first.partition("=")
        if sep == "=" and cname == name:
            return value, header
    raise AssertionError(f"cookie {name} not found in {set_cookie_headers!r}")


async def _create_and_login(
    client: httpx.AsyncClient,
    database_url: str,
    *,
    is_admin: bool = False,
    device: str = "web-browser",
) -> tuple[str, str, str, str]:
    username = f"u_{secrets.token_hex(6)}"
    password = secrets.token_urlsafe(16)
    conn = await asyncpg.connect(database_url)
    try:
        user_id = await create_user(conn, username, password, is_admin=is_admin)
    finally:
        await conn.close()
    resp = await client.post(
        "/v1/auth/login",
        json={"username": username, "password": password, "device_name": device},
    )
    assert resp.status_code == 200, resp.text
    return str(user_id), username, password, resp.json()["token"]


async def _issue_web_session(client: httpx.AsyncClient, bearer: str) -> tuple[str, str]:
    resp = await client.post(
        "/v1/auth/web-session",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    value, header = _extract_named_cookie(
        resp.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
    )
    assert len(value) == 43
    assert "HttpOnly" in header
    assert "SameSite=Strict" in header
    assert f"Path={WEB_REFRESH_COOKIE_PATH}" in header
    return value, header


async def _refresh(
    client: httpx.AsyncClient,
    refresh_cookie: str,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    req_headers = dict(REFRESH_CSRF if headers is None else headers)
    req_headers["Cookie"] = f"{WEB_REFRESH_COOKIE_NAME}={refresh_cookie}"
    return await client.post("/v1/auth/web-refresh", headers=req_headers)


async def _counts(database_url: str, user_id: str) -> dict[str, int]:
    conn = await asyncpg.connect(database_url)
    try:
        return {
            table: int(
                await conn.fetchval(
                    f"SELECT count(*) FROM {table} WHERE user_id = $1::uuid", user_id
                )
            )
            for table in (
                "user_tokens",
                "web_refresh_sessions",
                "web_access_tokens",
                "web_media_tickets",
            )
        }
    finally:
        await conn.close()


@pytest.mark.real_auth
async def test_refresh_cycle_keeps_single_logical_device_and_supports_multitab(
    postgres_url: str,
) -> None:
    await apply(postgres_url)
    conn = await asyncpg.connect(postgres_url)
    try:
        # Clear users left by earlier tests so the global /v1/admin/state device count starts at 0.
        await conn.execute("TRUNCATE users CASCADE")
    finally:
        await conn.close()
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        _, _, _, admin_bearer = await _create_and_login(
            client, postgres_url, is_admin=True, device="admin-cli"
        )
        user_id, username, _, parent_bearer = await _create_and_login(
            client, postgres_url, device="web-browser"
        )
        admin_hdr = {"Authorization": f"Bearer {admin_bearer}"}

        refresh_raw, set_cookie = await _issue_web_session(client, parent_bearer)
        assert "Max-Age=" in set_cookie

        tokens: list[str] = []
        for _ in range(12):
            r = await _refresh(client, refresh_raw)
            assert r.status_code == 200, r.text
            assert r.headers.get("cache-control") == "no-store"
            body = r.json()
            assert body["user_id"] == user_id
            assert body["username"] == username
            assert 1 <= body["expires_in"] <= WEB_ACCESS_TTL
            assert len(body["token"]) == 43
            tokens.append(body["token"])
            _, refresh_header = _extract_named_cookie(
                r.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
            )
            assert "HttpOnly" in refresh_header
            assert "SameSite=Strict" in refresh_header
            assert f"Path={WEB_REFRESH_COOKIE_PATH}" in refresh_header

        # Multi-tab: first and last issued access tokens work simultaneously.
        seen_users: list[dict[str, object]] = []

        @app.get("/v1/_test_state_user")
        async def _probe_state_user(request: Request) -> dict[str, object]:
            state_user = dict(request.state.user)
            seen_users.append(state_user)
            return state_user

        for tok in (tokens[0], tokens[-1]):
            fav = await client.get("/v1/favorites", headers={"Authorization": f"Bearer {tok}"})
            assert fav.status_code == 200, fav.text
            probe = await client.get(
                "/v1/_test_state_user", headers={"Authorization": f"Bearer {tok}"}
            )
            assert probe.status_code == 200, probe.text
            assert probe.json() == {"id": user_id, "username": username, "is_admin": False}
        assert len(seen_users) == 2

        # Logical device registry stays strictly invariant at 1 device.
        counts = await _counts(postgres_url, user_id)
        assert counts["user_tokens"] == 1
        assert counts["web_refresh_sessions"] == 1
        assert counts["web_access_tokens"] == 12

        dev_resp = await client.get(f"/v1/admin/users/{user_id}/devices", headers=admin_hdr)
        assert dev_resp.status_code == 200, dev_resp.text
        assert len(dev_resp.json()["devices"]) == 1

        state_resp = await client.get("/v1/admin/state", headers=admin_hdr)
        assert state_resp.status_code == 200, state_resp.text
        assert state_resp.json()["devices"] == 2  # admin-cli + 1 web-browser

        # Media cookie issued with web_access_token binds to parent_token_hash.
        mc = await client.post(
            "/v1/auth/media-cookie", headers={"Authorization": f"Bearer {tokens[-1]}"}
        )
        assert mc.status_code == 200, mc.text
        conn = await asyncpg.connect(postgres_url)
        try:
            parent_ref = await conn.fetchval(
                "SELECT parent_token_hash FROM web_media_tickets WHERE user_id = $1::uuid",
                user_id,
            )
        finally:
            await conn.close()
        assert parent_ref == token_hash(parent_bearer)


@pytest.mark.real_auth
async def test_web_session_requires_bearer_not_media_or_api_key(postgres_url: str) -> None:
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        # API key alone has no bearer_hash -> 403.
        r_key = await client.post("/v1/auth/web-session", headers={"x-apertonodo-key": KEY})
        assert r_key.status_code == 403

        _, _, _, bearer = await _create_and_login(client, postgres_url)
        mc = await client.post("/v1/auth/media-cookie", headers={"Authorization": f"Bearer {bearer}"})
        assert mc.status_code == 200
        ticket, _ = _extract_named_cookie(mc.headers.get_list("set-cookie"), MEDIA_COOKIE_NAME)
        r_media = await client.post(
            "/v1/auth/web-session",
            headers={"Cookie": f"{MEDIA_COOKIE_NAME}={ticket}", "Sec-Fetch-Site": "same-origin"},
        )
        assert r_media.status_code == 401


@pytest.mark.real_auth
async def test_revocation_parity_logout_admin_password_and_deactivation(
    postgres_url: str,
) -> None:
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        # (a) Logout via web_access_token kills session, sibling access token, media ticket, and signals parent.
        user_a, _, _, parent_a = await _create_and_login(client, postgres_url, device="web-a")
        refresh_a, _ = await _issue_web_session(client, parent_a)
        acc_a1 = (await _refresh(client, refresh_a)).json()["token"]
        acc_a2 = (await _refresh(client, refresh_a)).json()["token"]
        mc_a = await client.post(
            "/v1/auth/media-cookie", headers={"Authorization": f"Bearer {acc_a1}"}
        )
        assert mc_a.status_code == 200, mc_a.text
        _extract_named_cookie(mc_a.headers.get_list("set-cookie"), MEDIA_COOKIE_NAME)
        assert (await _counts(postgres_url, user_a))["web_media_tickets"] == 1
        ev_a = asyncio.Event()
        app.state.revocation_events[token_hash(parent_a)] = [ev_a]

        out = await client.post(
            "/v1/auth/logout",
            headers={
                "Authorization": f"Bearer {acc_a1}",
                "Cookie": f"{WEB_REFRESH_COOKIE_NAME}={refresh_a}",
            },
        )
        assert out.status_code == 200, out.text
        assert ev_a.is_set()
        cookies_out = out.headers.get_list("set-cookie")
        m_val, m_hdr = _extract_named_cookie(cookies_out, MEDIA_COOKIE_NAME)
        r_val, r_hdr = _extract_named_cookie(cookies_out, WEB_REFRESH_COOKIE_NAME)
        assert m_val == "" and "Max-Age=0" in m_hdr and "Path=/v1/" in m_hdr
        assert r_val == "" and "Max-Age=0" in r_hdr and f"Path={WEB_REFRESH_COOKIE_PATH}" in r_hdr
        assert await _counts(postgres_url, user_a) == {
            "user_tokens": 0,
            "web_refresh_sessions": 0,
            "web_access_tokens": 0,
            "web_media_tickets": 0,
        }
        assert (
            await client.get("/v1/favorites", headers={"Authorization": f"Bearer {acc_a2}"})
        ).status_code == 401
        assert (await _refresh(client, refresh_a)).status_code == 401

        # (b) Admin device revoke cascades everything and signals parent digest.
        _, _, _, admin_bearer = await _create_and_login(
            client, postgres_url, is_admin=True, device="admin"
        )
        admin_hdr = {"Authorization": f"Bearer {admin_bearer}"}
        user_b, _, _, parent_b = await _create_and_login(client, postgres_url, device="web-b")
        refresh_b, _ = await _issue_web_session(client, parent_b)
        acc_b = (await _refresh(client, refresh_b)).json()["token"]
        mc_b = await client.post(
            "/v1/auth/media-cookie", headers={"Authorization": f"Bearer {acc_b}"}
        )
        assert mc_b.status_code == 200, mc_b.text
        _extract_named_cookie(mc_b.headers.get_list("set-cookie"), MEDIA_COOKIE_NAME)
        assert (await _counts(postgres_url, user_b))["web_media_tickets"] == 1
        ev_b = asyncio.Event()
        app.state.revocation_events[token_hash(parent_b)] = [ev_b]
        device_b = (
            await client.get(f"/v1/admin/users/{user_b}/devices", headers=admin_hdr)
        ).json()["devices"][0]["id"]
        rev = await client.post(
            f"/v1/admin/users/{user_b}/devices/{device_b}/revoke", headers=admin_hdr
        )
        assert rev.status_code == 200
        assert ev_b.is_set()
        assert await _counts(postgres_url, user_b) == {
            "user_tokens": 0,
            "web_refresh_sessions": 0,
            "web_access_tokens": 0,
            "web_media_tickets": 0,
        }
        assert (await _refresh(client, refresh_b)).status_code == 401

        # (c) Password change keeps current web device and revokes other browser sessions.
        user_c, username_c, password_c, parent_c1 = await _create_and_login(
            client, postgres_url, device="web-c1"
        )
        login_c2 = await client.post(
            "/v1/auth/login",
            json={"username": username_c, "password": password_c, "device_name": "web-c2"},
        )
        parent_c2 = login_c2.json()["token"]
        refresh_c1, _ = await _issue_web_session(client, parent_c1)
        refresh_c2, _ = await _issue_web_session(client, parent_c2)
        acc_c1 = (await _refresh(client, refresh_c1)).json()["token"]
        acc_c2 = (await _refresh(client, refresh_c2)).json()["token"]

        pw = await client.post(
            "/v1/auth/password",
            headers={"Authorization": f"Bearer {acc_c1}"},
            json={"old_password": password_c, "new_password": secrets.token_urlsafe(18)},
        )
        assert pw.status_code == 200, pw.text
        assert (
            await client.get("/v1/favorites", headers={"Authorization": f"Bearer {acc_c1}"})
        ).status_code == 200
        assert (await _refresh(client, refresh_c1)).status_code == 200
        assert (
            await client.get("/v1/favorites", headers={"Authorization": f"Bearer {acc_c2}"})
        ).status_code == 401
        assert (await _refresh(client, refresh_c2)).status_code == 401
        assert (await _counts(postgres_url, user_c))["user_tokens"] == 1

        # (d) Deactivating user blocks web-refresh.
        user_d, _, _, parent_d = await _create_and_login(client, postgres_url, device="web-d")
        refresh_d, _ = await _issue_web_session(client, parent_d)
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute("UPDATE users SET is_active = false WHERE id = $1::uuid", user_d)
        finally:
            await conn.close()
        r_deact = await _refresh(client, refresh_d)
        assert r_deact.status_code == 401
        clr_val, clr_hdr = _extract_named_cookie(
            r_deact.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
        )
        assert clr_val == "" and "Max-Age=0" in clr_hdr


@pytest.mark.real_auth
async def test_ttl_bounds_absolute_not_extended_and_expiry_clears_cookie(
    postgres_url: str,
) -> None:
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        _, _, _, bearer = await _create_and_login(client, postgres_url)
        refresh_raw, _ = await _issue_web_session(client, bearer)
        digest = token_hash(refresh_raw)

        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute(
                """UPDATE web_refresh_sessions
                   SET idle_expires_at = now() + interval '1 hour',
                       absolute_expires_at = now() + interval '2 days'
                   WHERE session_hash = $1""",
                digest,
            )
            before = await conn.fetchrow(
                "SELECT idle_expires_at, absolute_expires_at FROM web_refresh_sessions WHERE session_hash = $1",
                digest,
            )
            idle_before: datetime = before["idle_expires_at"]
            abs_before: datetime = before["absolute_expires_at"]
        finally:
            await conn.close()

        r = await _refresh(client, refresh_raw)
        assert r.status_code == 200
        assert r.json()["expires_in"] <= WEB_ACCESS_TTL

        conn = await asyncpg.connect(postgres_url)
        try:
            row = await conn.fetchrow(
                "SELECT idle_expires_at, absolute_expires_at FROM web_refresh_sessions WHERE session_hash = $1",
                digest,
            )
        finally:
            await conn.close()
        assert row["absolute_expires_at"] == abs_before
        assert row["idle_expires_at"] == abs_before
        assert row["idle_expires_at"] > idle_before + timedelta(hours=24)

        # Sliding idle TTL is also capped by the parent user_tokens.expires_at.
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute(
                """UPDATE user_tokens SET expires_at = now() + interval '12 hours'
                   WHERE token_hash = $1""",
                token_hash(bearer),
            )
            await conn.execute(
                """UPDATE web_refresh_sessions
                   SET idle_expires_at = now() + interval '1 hour',
                       absolute_expires_at = now() + interval '40 days'
                   WHERE session_hash = $1""",
                digest,
            )
            parent_before = await conn.fetchval(
                "SELECT expires_at FROM user_tokens WHERE token_hash = $1",
                token_hash(bearer),
            )
            idle_cap_before = await conn.fetchval(
                "SELECT idle_expires_at FROM web_refresh_sessions WHERE session_hash = $1",
                digest,
            )
        finally:
            await conn.close()
        r_cap = await _refresh(client, refresh_raw)
        assert r_cap.status_code == 200
        assert r_cap.json()["expires_in"] <= 12 * 3600
        conn = await asyncpg.connect(postgres_url)
        try:
            capped = await conn.fetchrow(
                "SELECT idle_expires_at, absolute_expires_at FROM web_refresh_sessions WHERE session_hash = $1",
                digest,
            )
        finally:
            await conn.close()
        assert capped["idle_expires_at"] > idle_cap_before + timedelta(hours=10)
        assert capped["idle_expires_at"] == parent_before
        assert capped["idle_expires_at"] < capped["absolute_expires_at"]

        # Expired idle -> 401 + cookie clear.
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute(
                "UPDATE web_refresh_sessions SET idle_expires_at = now() - interval '1 second' WHERE session_hash = $1",
                digest,
            )
        finally:
            await conn.close()
        r_idle = await _refresh(client, refresh_raw)
        assert r_idle.status_code == 401
        val, hdr = _extract_named_cookie(
            r_idle.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
        )
        assert val == "" and "Max-Age=0" in hdr

        # Expired absolute -> 401 + cookie clear.
        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute(
                """UPDATE web_refresh_sessions
                   SET idle_expires_at = now() + interval '10 days',
                       absolute_expires_at = now() - interval '1 second'
                   WHERE session_hash = $1""",
                digest,
            )
        finally:
            await conn.close()
        r_abs = await _refresh(client, refresh_raw)
        assert r_abs.status_code == 401
        val, hdr = _extract_named_cookie(
            r_abs.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
        )
        assert val == "" and "Max-Age=0" in hdr


@pytest.mark.real_auth
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Sec-Fetch-Site": "same-origin", "Origin": "http://test"}, 403),
        (
            {
                WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE,
                "Sec-Fetch-Site": "cross-site",
                "Origin": "http://test",
            },
            403,
        ),
        (
            {
                WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE,
                "Sec-Fetch-Site": "same-site",
                "Origin": "http://test",
            },
            403,
        ),
        (
            {
                WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE,
                "Sec-Fetch-Site": "none",
                "Origin": "http://test",
            },
            403,
        ),
        (
            {
                WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE,
                "Sec-Fetch-Site": "same-origin",
                "Origin": "https://evil.example",
            },
            403,
        ),
        ({WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE}, 403),
    ],
)
async def test_refresh_csrf_matrix_and_duplicate_cookie(
    postgres_url: str, headers: dict[str, str], expected: int
) -> None:
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        _, _, _, bearer = await _create_and_login(client, postgres_url)
        refresh_raw, _ = await _issue_web_session(client, bearer)
        r = await _refresh(client, refresh_raw, headers=headers)
        assert r.status_code == expected, r.text


@pytest.mark.real_auth
async def test_refresh_duplicate_cookie_and_trusted_proxy_secure(
    postgres_url: str,
) -> None:
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    private_proxy = ".".join(["192", "168", "1", "222"])
    async with _client(app, client_host=private_proxy) as client:
        _, _, _, bearer = await _create_and_login(client, postgres_url)
        refresh_raw, _ = await _issue_web_session(client, bearer)

        dup = await client.post(
            "/v1/auth/web-refresh",
            headers={
                **REFRESH_CSRF,
                "Cookie": f"{WEB_REFRESH_COOKIE_NAME}={refresh_raw}; {WEB_REFRESH_COOKIE_NAME}={refresh_raw}",
            },
        )
        assert dup.status_code == 401
        val, hdr = _extract_named_cookie(
            dup.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
        )
        assert val == "" and "Max-Age=0" in hdr

        proxied = await _refresh(
            client,
            refresh_raw,
            headers={
                WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE,
                "Sec-Fetch-Site": "same-origin",
                "Origin": "https://music.example.test",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "music.example.test",
            },
        )
        assert proxied.status_code == 200, proxied.text
        _, proxied_hdr = _extract_named_cookie(
            proxied.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
        )
        assert "; Secure" in proxied_hdr
        assert f"Max-Age={WEB_REFRESH_IDLE_TTL}" in proxied_hdr or "Max-Age=" in proxied_hdr

        chained = await _refresh(
            client,
            refresh_raw,
            headers={
                WEB_REFRESH_HEADER: WEB_REFRESH_HEADER_VALUE,
                "Sec-Fetch-Site": "same-origin",
                "Origin": "https://music.example.test",
                "X-Forwarded-Proto": "bogus, https",
                "X-Forwarded-Host": "unknown/path, music.example.test",
            },
        )
        assert chained.status_code == 200, chained.text
        _, chained_hdr = _extract_named_cookie(
            chained.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
        )
        assert "; Secure" in chained_hdr


@pytest.mark.real_auth
async def test_concurrent_refresh_and_logout_leaves_no_live_tokens(
    postgres_url: str,
) -> None:
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        user_id, _, _, parent_bearer = await _create_and_login(client, postgres_url)
        refresh_raw, _ = await _issue_web_session(client, parent_bearer)

        ref_task = asyncio.create_task(_refresh(client, refresh_raw))
        out_task = asyncio.create_task(
            client.post(
                "/v1/auth/logout",
                headers={
                    "Authorization": f"Bearer {parent_bearer}",
                    "Cookie": f"{WEB_REFRESH_COOKIE_NAME}={refresh_raw}",
                },
            )
        )
        ref_resp, out_resp = await asyncio.gather(ref_task, out_task)
        assert out_resp.status_code == 200
        assert ref_resp.status_code in (200, 401)
        assert await _counts(postgres_url, user_id) == {
            "user_tokens": 0,
            "web_refresh_sessions": 0,
            "web_access_tokens": 0,
            "web_media_tickets": 0,
        }
        if ref_resp.status_code == 200:
            issued = ref_resp.json()["token"]
            check = await client.get(
                "/v1/favorites", headers={"Authorization": f"Bearer {issued}"}
            )
            assert check.status_code == 401


@pytest.mark.real_auth
async def test_web_access_token_cannot_mint_new_web_session(postgres_url: str) -> None:
    """Refreshed 24h web_access_token must not mint a new 90d web_refresh_session."""
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        _, _, _, parent_bearer = await _create_and_login(client, postgres_url)
        refresh_raw, _ = await _issue_web_session(client, parent_bearer)
        ref = await _refresh(client, refresh_raw)
        assert ref.status_code == 200, ref.text
        web_access = ref.json()["token"]
        blocked = await client.post(
            "/v1/auth/web-session",
            headers={"Authorization": f"Bearer {web_access}"},
        )
        assert blocked.status_code == 403


@pytest.mark.real_auth
async def test_web_logout_revokes_refresh_cookie_with_csrf_without_bearer(
    postgres_url: str,
) -> None:
    """P1-05: /v1/auth/web-logout requires CSRF header and revokes refresh session without Bearer."""
    await apply(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=KEY)
    async with _client(app) as client:
        _, _, _, parent_bearer = await _create_and_login(client, postgres_url)
        refresh_raw, _ = await _issue_web_session(client, parent_bearer)

        # Missing CSRF header -> 403
        no_csrf = await client.post(
            "/v1/auth/web-logout",
            headers={"Cookie": f"apertonodo_web_refresh={refresh_raw}"},
        )
        assert no_csrf.status_code == 403

        # Valid CSRF + cookie -> 200, revokes parent token & refresh session, clears cookies
        ok = await client.post(
            "/v1/auth/web-logout",
            headers={
                **REFRESH_CSRF,
                "Cookie": f"apertonodo_web_refresh={refresh_raw}",
            },
        )
        assert ok.status_code == 200, ok.text
        set_cookies = ok.headers.get_list("set-cookie")
        assert any("apertonodo_web_refresh=" in c and "Max-Age=0" in c for c in set_cookies)
        assert any("apertonodo_media=" in c and "Max-Age=0" in c for c in set_cookies)

        # Subsequent web-refresh with the old cookie MUST fail 401
        ref_after = await _refresh(client, refresh_raw)
        assert ref_after.status_code == 401
