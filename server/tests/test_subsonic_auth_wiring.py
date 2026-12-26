from __future__ import annotations

import asyncio
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import app.auth as auth_module
import asyncpg
import httpx
import pytest

from app.guard import API_KEY_HEADER, ApiKeyGuard
from app.main import create_app
from app.migrate import apply
from app.store import token_hash
from app.subsonic import SubsonicError
from app.subsonic_auth import DbSubsonicAuth, SubsonicPasswordLimiter
from app.users import create_user

pytestmark = pytest.mark.real_auth

HEADER = API_KEY_HEADER.decode()


def _subsonic(resp: httpx.Response) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    return resp.json()["subsonic-response"]


async def _make_user(postgres_url: str, *, active: bool = True) -> tuple[str, str, str]:
    username = f"sub_{secrets.token_hex(6)}"
    password = f"pw_{secrets.token_urlsafe(12)}"
    conn = await asyncpg.connect(postgres_url)
    try:
        user_id = await create_user(conn, username, password)
        if not active:
            await conn.execute("UPDATE users SET is_active = false WHERE id = $1::uuid", user_id)
    finally:
        await conn.close()
    return user_id, username, password


async def _login_bearer(client: httpx.AsyncClient, username: str, password: str) -> str:
    resp = await client.post(
        "/v1/auth/login",
        json={"username": username, "password": password, "device_name": "subsonic-test"},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["token"])


@pytest.mark.real_auth
async def test_subsonic_keys_lifecycle_and_shared_key_forbidden(postgres_url: str) -> None:
    await apply(postgres_url)
    api_key = secrets.token_urlsafe(32)
    _, user_a, pw_a = await _make_user(postgres_url)
    _, user_b, pw_b = await _make_user(postgres_url)
    app = create_app(database_url=postgres_url, catalog=[], api_key=api_key)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        bearer_a = {"Authorization": f"Bearer {await _login_bearer(client, user_a, pw_a)}"}
        bearer_b = {"Authorization": f"Bearer {await _login_bearer(client, user_b, pw_b)}"}
        shared = {HEADER: api_key}

        # Shared MUSIC_API_KEY must be rejected with 403 on all personal key routes.
        assert (await client.get("/v1/auth/subsonic-keys", headers=shared)).status_code == 403
        assert (
            await client.post("/v1/auth/subsonic-keys", headers=shared, json={"label": "shared"})
        ).status_code == 403
        assert (
            await client.delete(
                "/v1/auth/subsonic-keys/00000000-0000-0000-0000-000000000000", headers=shared
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/auth/subsonic-keys/00000000-0000-0000-0000-000000000000/revoke",
                headers=shared,
            )
        ).status_code == 403

        # Issue key for user A.
        created = await client.post(
            "/v1/auth/subsonic-keys", headers=bearer_a, json={"label": "Symfonium"}
        )
        assert created.status_code == 201
        assert created.headers.get("cache-control") == "no-store"
        body = created.json()
        key_id = body["id"]
        raw_key = body["key"]
        assert raw_key.startswith("apsk_")
        assert body["label"] == "Symfonium"
        assert "created_at" in body

        # Only digest is stored in PostgreSQL.
        conn = await asyncpg.connect(postgres_url)
        try:
            stored_hash = await conn.fetchval(
                "SELECT key_hash FROM subsonic_api_keys WHERE id = $1::uuid", key_id
            )
        finally:
            await conn.close()
        assert stored_hash == token_hash(raw_key)
        assert stored_hash != raw_key

        # List exposes active keys without raw key or hash.
        listed = await client.get("/v1/auth/subsonic-keys", headers=bearer_a)
        assert listed.status_code == 200
        assert listed.headers.get("cache-control") == "no-store"
        items = listed.json()
        assert len(items) == 1
        assert set(items[0]) == {"id", "label", "created_at"}
        assert items[0]["id"] == key_id
        assert raw_key not in listed.text
        assert stored_hash not in listed.text

        # User B cannot revoke user A's key.
        other_del = await client.delete(f"/v1/auth/subsonic-keys/{key_id}", headers=bearer_b)
        assert other_del.status_code == 404

        # Key authenticates /rest/ping.
        ping = _subsonic(await client.get("/rest/ping", params={"apiKey": raw_key, "f": "json"}))
        assert ping["status"] == "ok"

        # Revoke own key -> 204, repeated revoke -> 404, subsequent auth -> 44.
        deleted = await client.delete(f"/v1/auth/subsonic-keys/{key_id}", headers=bearer_a)
        assert deleted.status_code == 204
        assert (
            await client.delete(f"/v1/auth/subsonic-keys/{key_id}", headers=bearer_a)
        ).status_code == 404
        after_list = (await client.get("/v1/auth/subsonic-keys", headers=bearer_a)).json()
        assert after_list == []
        revoked_ping = _subsonic(
            await client.get("/rest/ping", params={"apiKey": raw_key, "f": "json"})
        )
        assert revoked_ping["status"] == "failed"
        assert revoked_ping["error"]["code"] == 44

        # POST /revoke behaves identically to DELETE (for proxies blocking DELETE).
        created2 = await client.post(
            "/v1/auth/subsonic-keys", headers=bearer_a, json={"label": "Feishin"}
        )
        assert created2.status_code == 201
        key_id2 = created2.json()["id"]
        raw_key2 = created2.json()["key"]
        assert (
            await client.post(f"/v1/auth/subsonic-keys/{key_id2}/revoke", headers=bearer_b)
        ).status_code == 404
        revoked2 = await client.post(f"/v1/auth/subsonic-keys/{key_id2}/revoke", headers=bearer_a)
        assert revoked2.status_code == 204
        assert revoked2.headers.get("cache-control") == "no-store"
        assert (
            await client.post(f"/v1/auth/subsonic-keys/{key_id2}/revoke", headers=bearer_a)
        ).status_code == 404
        assert (await client.get("/v1/auth/subsonic-keys", headers=bearer_a)).json() == []
        revoked_ping2 = _subsonic(
            await client.get("/rest/ping", params={"apiKey": raw_key2, "f": "json"})
        )
        assert revoked_ping2["status"] == "failed"
        assert revoked_ping2["error"]["code"] == 44


@pytest.mark.real_auth
async def test_up_success_burst_and_failure_limit_and_privacy_logs(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await apply(postgres_url)
    api_key = secrets.token_urlsafe(32)
    _, username, password = await _make_user(postgres_url)
    enc_password = "enc:" + password.encode("utf-8").hex()
    current = [datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)]
    app = create_app(
        database_url=postgres_url, catalog=[], api_key=api_key, now=lambda: current[0]
    )

    real_verify = auth_module.verify_password
    verify_calls = 0

    def spy_verify(stored_hash: str | None, candidate: str) -> bool:
        nonlocal verify_calls
        verify_calls += 1
        return real_verify(stored_hash, candidate)

    monkeypatch.setattr(auth_module, "verify_password", spy_verify)
    caplog.set_level(logging.INFO, logger="apertonodo")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 25 successful u+p requests within 60s must pass without rate limiting.
        for _ in range(25):
            resp = _subsonic(
                await client.get(
                    "/rest/ping", params={"u": username, "p": password, "f": "json"}
                )
            )
            assert resp["status"] == "ok"

        # enc: password login also works.
        enc_resp = _subsonic(
            await client.get(
                "/rest/ping", params={"u": username, "p": enc_password, "f": "json"}
            )
        )
        assert enc_resp["status"] == "ok"

        # t+s rejected with code 41.
        ts_resp = _subsonic(
            await client.get(
                "/rest/ping",
                params={"u": username, "t": "deadbeef", "s": "salt", "f": "json"},
            )
        )
        assert ts_resp["status"] == "failed"
        assert ts_resp["error"]["code"] == 41

        # Create a key for log leakage verification.
        bearer = {"Authorization": f"Bearer {await _login_bearer(client, username, password)}"}
        issued_key = (
            await client.post("/v1/auth/subsonic-keys", headers=bearer, json={"label": "log"})
        ).json()["key"]
        assert (
            _subsonic(await client.get("/rest/ping", params={"apiKey": issued_key, "f": "json"}))[
                "status"
            ]
            == "ok"
        )

        # 6 wrong passwords: first 5 invoke Argon2, 6th is blocked before Argon2 with code 40.
        verify_calls = 0
        for idx in range(6):
            bad = _subsonic(
                await client.get(
                    "/rest/ping", params={"u": username, "p": f"wrong-{idx}", "f": "json"}
                )
            )
            assert bad["status"] == "failed"
            assert bad["error"]["code"] == 40
        assert verify_calls == 5

        # After the 15-minute window expires, valid login succeeds again.
        current[0] += timedelta(minutes=15, seconds=1)
        recovered = _subsonic(
            await client.get("/rest/ping", params={"u": username, "p": password, "f": "json"})
        )
        assert recovered["status"] == "ok"

    # Logs must never leak API key, password, enc: marker/value, or username.
    joined = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (issued_key, password, enc_password, username):
        assert secret not in joined
    assert "enc:" not in joined.lower()


@pytest.mark.real_auth
async def test_inactive_user_rejected_for_key_and_password(postgres_url: str) -> None:
    await apply(postgres_url)
    api_key = secrets.token_urlsafe(32)
    user_id, username, password = await _make_user(postgres_url, active=True)
    app = create_app(database_url=postgres_url, catalog=[], api_key=api_key)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        bearer = {"Authorization": f"Bearer {await _login_bearer(client, username, password)}"}
        issued_key = (
            await client.post("/v1/auth/subsonic-keys", headers=bearer, json={"label": "phone"})
        ).json()["key"]

        conn = await asyncpg.connect(postgres_url)
        try:
            await conn.execute("UPDATE users SET is_active = false WHERE id = $1::uuid", user_id)
        finally:
            await conn.close()

        key_resp = _subsonic(
            await client.get("/rest/ping", params={"apiKey": issued_key, "f": "json"})
        )
        assert key_resp["status"] == "failed"
        assert key_resp["error"]["code"] == 44

        pw_resp = _subsonic(
            await client.get("/rest/ping", params={"u": username, "p": password, "f": "json"})
        )
        assert pw_resp["status"] == "failed"
        assert pw_resp["error"]["code"] == 40


@pytest.mark.real_auth
async def test_without_db_extensions_public_and_auth_unavailable() -> None:
    api_key = secrets.token_urlsafe(32)
    app = create_app(database_url=None, catalog=[], api_key=api_key)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ext = _subsonic(await client.get("/rest/getOpenSubsonicExtensions", params={"f": "json"}))
        assert ext["status"] == "ok"
        assert ext["openSubsonicExtensions"]

        ping = _subsonic(await client.get("/rest/ping", params={"apiKey": "apsk_x", "f": "json"}))
        assert ping["status"] == "failed"
        assert ping["error"]["code"] == 0

        keys_resp = await client.get("/v1/auth/subsonic-keys", headers={HEADER: api_key})
        assert keys_resp.status_code == 503
        assert keys_resp.json() == {"status": "unavailable"}

        # Protected and malformed /rest paths remain locked with 401.
        for method, path in (
            ("GET", "/docs"),
            ("GET", "/openapi.json"),
            ("GET", "/rest/a/b"),
            ("GET", "/rest/ping/"),
            ("DELETE", "/rest/ping"),
        ):
            res = await client.request(method, path)
            assert res.status_code == 401, f"{method} {path} -> {res.status_code}"

    # Direct ASGI check ensures literal unnormalized traversal path is denied with 401.
    guard = ApiKeyGuard(app, api_key)
    assert not guard._allowed({"type": "http", "method": "GET", "path": "/rest/../../v1/search"})

    auth = DbSubsonicAuth(None)
    with pytest.raises(SubsonicError) as err_key:
        await auth.by_api_key("apsk_dummy")
    assert err_key.value.code == 0
    with pytest.raises(SubsonicError) as err_pw:
        await auth.by_password("alice", "secret")
    assert err_pw.value.code == 0


@pytest.mark.real_auth
def test_password_limiter_failure_only_and_global_window() -> None:
    now = [datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)]
    limiter = SubsonicPasswordLimiter(now=lambda: now[0])

    # Failures on one user trip user limit at 5 and reset clears only that user.
    for _ in range(4):
        limiter.record_failure("alice")
        assert not limiter.is_limited("alice")
    limiter.record_failure("alice")
    assert limiter.is_limited("alice")
    assert not limiter.is_limited("bob")
    limiter.reset("alice")
    assert not limiter.is_limited("alice")

    # 20 global failures within 60s block unrelated usernames until window expires.
    for i in range(20):
        limiter.record_failure(f"user-{i}")
    assert limiter.is_limited("fresh-user")
    now[0] += timedelta(seconds=61)
    assert not limiter.is_limited("fresh-user")


@pytest.mark.real_auth
def test_password_limiter_prunes_expired_user_buckets() -> None:
    now = [datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)]
    limiter = SubsonicPasswordLimiter(now=lambda: now[0])

    # One failure every 4s on distinct usernames stays under 20/60s global limit,
    # yet expired buckets beyond the 15-minute user window must be evicted.
    for i in range(500):
        limiter.record_failure(f"ghost-{i}")
        assert len(limiter._user_failures) <= 226
        now[0] += timedelta(seconds=4)

    now[0] += timedelta(minutes=15, seconds=1)
    assert not limiter.is_limited("ghost-check")
    assert limiter._user_failures == {}


@pytest.mark.real_auth
async def test_concurrent_password_checks_respect_failure_limits_without_blocking_valid(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await apply(postgres_url)
    _, username, password = await _make_user(postgres_url)
    real_verify = auth_module.verify_password
    calls = 0

    def slow_verify(stored_hash: str | None, candidate: str) -> bool:
        nonlocal calls
        calls += 1
        time.sleep(0.02)
        return real_verify(stored_hash, candidate)

    monkeypatch.setattr(auth_module, "verify_password", slow_verify)
    now = [datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)]
    auth = DbSubsonicAuth(postgres_url, now=lambda: now[0])

    # 10 concurrent wrong passwords for one user must invoke Argon2 at most 5 times.
    results = await asyncio.gather(
        *(auth.by_password(username, f"bad-{i}") for i in range(10))
    )
    assert all(res is None for res in results)
    assert calls == 5
    assert auth.limiter.is_limited(username)

    # After window expiry: 4 failures + 8 concurrent VALID passwords all succeed.
    now[0] += timedelta(minutes=15, seconds=1)
    for _ in range(4):
        auth.limiter.record_failure(username)
    calls = 0
    valid_results = await asyncio.gather(*(auth.by_password(username, password) for _ in range(8)))
    assert all(res is not None and res.username == username for res in valid_results)
    assert calls == 8

    # 25 concurrent wrong passwords for distinct usernames invoke Argon2 at most 20 times.
    now[0] += timedelta(minutes=15, seconds=1)
    calls = 0
    global_results = await asyncio.gather(
        *(auth.by_password(f"nobody_{i}", "wrong-pw") for i in range(25))
    )
    assert all(res is None for res in global_results)
    assert calls == 20
