"""Database-backed OpenSubsonic auth, failure-only password limiter, and personal API keys."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import UUID

import app.auth as auth_module
import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.store import token_hash
from app.subsonic import SubsonicError, SubsonicUser
from app.users import normalize_username

_NO_STORE = {"Cache-Control": "no-store"}
_UNAVAILABLE = {"status": "unavailable"}
_MAX_BODY = 4096
_MAX_LABEL_LEN = 100
_MAX_PASSWORD_LEN = 1024
_API_KEY_PREFIX = "apsk_"


def _user_key(username: str) -> str:
    return hashlib.sha256(username.encode("utf-8")).hexdigest()


def _prune(entries: deque[datetime], cutoff: datetime) -> None:
    while entries and entries[0] <= cutoff:
        entries.popleft()


class SubsonicPasswordLimiter:
    """Failure-only rate limiter for OpenSubsonic `u+p` authentication.

    Unlike `login_limits.admit()`, successful logins do NOT consume budget so
    third-party players can fetch screens of covers/metadata in `u+p` mode.
    """

    def __init__(
        self,
        *,
        now: Callable[[], datetime] | None = None,
        user_limit: int = 5,
        user_window: timedelta = timedelta(minutes=15),
        global_limit: int = 20,
        global_window: timedelta = timedelta(seconds=60),
    ) -> None:
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._user_limit = user_limit
        self._user_window = user_window
        self._global_limit = global_limit
        self._global_window = global_window
        self._global_failures: deque[datetime] = deque()
        self._user_failures: dict[str, deque[datetime]] = {}
        self._global_inflight = 0
        self._user_inflight: dict[str, int] = {}

    def _prune_all(self, current: datetime) -> None:
        _prune(self._global_failures, current - self._global_window)
        user_cutoff = current - self._user_window
        expired: list[str] = []
        for digest, bucket in self._user_failures.items():
            if bucket and bucket[-1] > user_cutoff:
                break
            expired.append(digest)
        for digest in expired:
            self._user_failures.pop(digest, None)

    def _user_failure_count(self, digest: str, current: datetime) -> int:
        bucket = self._user_failures.get(digest)
        if bucket is None:
            return 0
        _prune(bucket, current - self._user_window)
        if not bucket:
            self._user_failures.pop(digest, None)
            return 0
        return len(bucket)

    def is_limited(self, normalized_username: str) -> bool:
        current = self._now()
        self._prune_all(current)
        if len(self._global_failures) >= self._global_limit:
            return True
        return self._user_failure_count(_user_key(normalized_username), current) >= self._user_limit

    def can_start(self, normalized_username: str) -> bool:
        current = self._now()
        self._prune_all(current)
        if len(self._global_failures) + self._global_inflight >= self._global_limit:
            return False
        digest = _user_key(normalized_username)
        return self._user_failure_count(digest, current) + self._user_inflight.get(digest, 0) < self._user_limit

    def begin(self, normalized_username: str) -> None:
        digest = _user_key(normalized_username)
        self._global_inflight += 1
        self._user_inflight[digest] = self._user_inflight.get(digest, 0) + 1

    def finish(self, normalized_username: str, *, failed: bool | None) -> None:
        digest = _user_key(normalized_username)
        if self._global_inflight > 0:
            self._global_inflight -= 1
        count = self._user_inflight.get(digest, 0)
        if count <= 1:
            self._user_inflight.pop(digest, None)
        else:
            self._user_inflight[digest] = count - 1
        if failed is True:
            self.record_failure(normalized_username)
        elif failed is False:
            self.reset(normalized_username)

    def record_failure(self, normalized_username: str) -> None:
        current = self._now()
        self._prune_all(current)
        self._global_failures.append(current)
        digest = _user_key(normalized_username)
        bucket = self._user_failures.pop(digest, None)
        if bucket is None:
            bucket = deque()
        else:
            _prune(bucket, current - self._user_window)
        bucket.append(current)
        self._user_failures[digest] = bucket

    def reset(self, normalized_username: str) -> None:
        self._user_failures.pop(_user_key(normalized_username), None)


class DbSubsonicAuth:
    """OpenSubsonic authenticator backed by PostgreSQL users and `subsonic_api_keys`."""

    def __init__(
        self,
        database_url: str | None,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database_url = database_url
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.limiter = SubsonicPasswordLimiter(now=self._now)
        self._hash_slots = asyncio.Semaphore(2)
        self._limit_cond = asyncio.Condition()

    async def by_api_key(self, api_key: str) -> SubsonicUser | None:
        if self._database_url is None:
            raise SubsonicError(0)
        if not api_key:
            return None
        digest = token_hash(api_key)
        conn = await asyncpg.connect(self._database_url)
        try:
            row = await conn.fetchrow(
                """SELECT u.id, u.username
                   FROM subsonic_api_keys AS k
                   JOIN users AS u ON u.id = k.user_id
                   WHERE k.key_hash = $1 AND k.revoked_at IS NULL AND u.is_active = true""",
                digest,
            )
        finally:
            await conn.close()
        if row is None:
            return None
        return SubsonicUser(id=str(row["id"]), username=row["username"])

    async def by_password(self, username: str, password: str) -> SubsonicUser | None:
        if self._database_url is None:
            raise SubsonicError(0)
        try:
            name = normalize_username(username)
        except ValueError:
            return None
        if self.limiter.is_limited(name):
            return None
        if not password or len(password) > _MAX_PASSWORD_LEN:
            self.limiter.record_failure(name)
            return None
        conn = await asyncpg.connect(self._database_url)
        try:
            row = await conn.fetchrow(
                "SELECT id, username, password_hash, is_active FROM users WHERE username = $1",
                name,
            )
        finally:
            await conn.close()
        stored = row["password_hash"] if row and row["is_active"] else None
        async with self._limit_cond:
            while not self.limiter.can_start(name):
                if self.limiter.is_limited(name):
                    return None
                await self._limit_cond.wait()
            self.limiter.begin(name)
        failed: bool | None = None
        ok = False
        try:
            async with self._hash_slots:
                matches = await asyncio.to_thread(
                    auth_module.verify_password, stored, password
                )
            ok = bool(row and row["is_active"] and stored and matches)
            failed = not ok
        finally:
            async with self._limit_cond:
                self.limiter.finish(name, failed=failed)
                self._limit_cond.notify_all()
        if not ok:
            return None
        return SubsonicUser(id=str(row["id"]), username=row["username"])


def _personal_user_id(request: Request) -> UUID | None:
    """Require a personal Bearer session (`bearer_hash` set by `UserGuard`), not shared API key."""
    bearer_hash = getattr(request.state, "bearer_hash", None)
    if not isinstance(bearer_hash, str) or not bearer_hash:
        return None
    user = getattr(request.state, "user", None)
    raw_id = user.get("id") if isinstance(user, dict) else None
    if not raw_id:
        return None
    try:
        return UUID(str(raw_id))
    except (ValueError, TypeError):
        return None


async def _parse_label(request: Request) -> tuple[bool, str]:
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_BODY:
            return False, ""
        chunks.append(chunk)
    raw = b"".join(chunks).strip()
    if not raw:
        return True, ""
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return False, ""
    if not isinstance(body, dict):
        return False, ""
    label = body.get("label", "")
    if not isinstance(label, str):
        return False, ""
    cleaned = label.strip()
    if len(cleaned) > _MAX_LABEL_LEN or (cleaned and not cleaned.isprintable()):
        return False, ""
    return True, cleaned


def install_subsonic_keys(app: FastAPI, database_url: str | None) -> None:
    """Mount `/v1/auth/subsonic-keys` endpoints strictly for personal Bearer sessions."""

    async def _guard_and_connect(request: Request) -> UUID | JSONResponse:
        if database_url is None:
            return JSONResponse(_UNAVAILABLE, status_code=503)
        user_id = _personal_user_id(request)
        if user_id is None:
            return JSONResponse({"status": "forbidden"}, status_code=403)
        return user_id

    @app.get("/v1/auth/subsonic-keys")
    async def list_subsonic_keys(request: Request) -> JSONResponse:
        user_id = await _guard_and_connect(request)
        if isinstance(user_id, JSONResponse):
            return user_id
        assert database_url is not None
        try:
            conn = await asyncpg.connect(database_url)
            try:
                rows = await conn.fetch(
                    """SELECT id, label, created_at
                       FROM subsonic_api_keys
                       WHERE user_id = $1 AND revoked_at IS NULL
                       ORDER BY created_at, id""",
                    user_id,
                )
            finally:
                await conn.close()
        except Exception:
            return JSONResponse(_UNAVAILABLE, status_code=503)
        return JSONResponse(
            [
                {
                    "id": str(row["id"]),
                    "label": row["label"],
                    "created_at": row["created_at"].isoformat(),
                }
                for row in rows
            ],
            headers=_NO_STORE,
        )

    @app.post("/v1/auth/subsonic-keys")
    async def create_subsonic_key(request: Request) -> JSONResponse:
        user_id = await _guard_and_connect(request)
        if isinstance(user_id, JSONResponse):
            return user_id
        assert database_url is not None
        ok, label = await _parse_label(request)
        if not ok:
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        raw_key = _API_KEY_PREFIX + secrets.token_urlsafe(32)
        digest = token_hash(raw_key)
        try:
            conn = await asyncpg.connect(database_url)
            try:
                row = await conn.fetchrow(
                    """INSERT INTO subsonic_api_keys (user_id, key_hash, label)
                       SELECT id, $2, $3 FROM users WHERE id = $1 AND is_active = true
                       RETURNING id, label, created_at""",
                    user_id,
                    digest,
                    label,
                )
            finally:
                await conn.close()
        except Exception:
            return JSONResponse(_UNAVAILABLE, status_code=503)
        if row is None:
            return JSONResponse({"status": "unauthorized"}, status_code=401)
        return JSONResponse(
            {
                "id": str(row["id"]),
                "key": raw_key,
                "label": row["label"],
                "created_at": row["created_at"].isoformat(),
            },
            status_code=201,
            headers=_NO_STORE,
        )

    # The existing proxy rejects DELETE; keep this route out of the public
    # OpenAPI listing until that separate proxy rollout is authorized.
    @app.delete("/v1/auth/subsonic-keys/{key_id}", include_in_schema=False)
    @app.post("/v1/auth/subsonic-keys/{key_id}/revoke")
    async def revoke_subsonic_key(key_id: str, request: Request) -> Response:
        user_id = await _guard_and_connect(request)
        if isinstance(user_id, JSONResponse):
            return user_id
        assert database_url is not None
        not_found = JSONResponse({"status": "not_found"}, status_code=404)
        try:
            target = UUID(key_id)
        except ValueError:
            return not_found
        try:
            conn = await asyncpg.connect(database_url)
            try:
                revoked = await conn.fetchval(
                    """UPDATE subsonic_api_keys
                       SET revoked_at = now()
                       WHERE id = $1 AND user_id = $2 AND revoked_at IS NULL
                       RETURNING id""",
                    target,
                    user_id,
                )
            finally:
                await conn.close()
        except Exception:
            return JSONResponse(_UNAVAILABLE, status_code=503)
        if revoked is None:
            return not_found
        return Response(status_code=204, headers=_NO_STORE)
