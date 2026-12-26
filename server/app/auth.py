"""Password login and digest-only device token storage."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import secrets
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import UUID

import app.auth as auth_module
import asyncpg
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import login_limits
from app.admin import MAX_PASSWORD, MIN_PASSWORD, invite_digest
from app.store import token_hash
from app.users import PASSWORD_HASHER, normalize_username

MEDIA_COOKIE_NAME = "apertonodo_media"
MEDIA_COOKIE_PATH = "/v1/"
MEDIA_COOKIE_TTL = 1800

WEB_REFRESH_COOKIE_NAME = "apertonodo_web_refresh"
WEB_REFRESH_COOKIE_PATH = "/v1/auth/"
WEB_REFRESH_IDLE_TTL = 30 * 86400
WEB_REFRESH_ABSOLUTE_TTL = 90 * 86400
WEB_ACCESS_TTL = 24 * 3600
WEB_REFRESH_HEADER = "x-requested-with"
WEB_REFRESH_HEADER_VALUE = "Apertono-Web"

_UNAUTHORIZED = {"status": "unauthorized"}
# Verify a real Argon2 hash for missing/disabled accounts, too, without a fixed secret.
_DUMMY_HASH = PASSWORD_HASHER.hash(secrets.token_urlsafe(32))
_MAX_BODY = 4096


def verify_password(stored_hash: str | None, password: str) -> bool:
    """An absent account incurs the same Argon2 verification as a real account."""
    try:
        verified = PASSWORD_HASHER.verify(stored_hash or _DUMMY_HASH, password)
    except (VerificationError, InvalidHashError):
        return False
    return stored_hash is not None and verified


async def resolve_token_session(conn: asyncpg.Connection, token: str) -> dict[str, str] | None:
    """Resolve a device token or tab web_access_token to its logical device session."""
    if len(token) != 43 or not token.isascii():
        return None
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    row = await conn.fetchrow(
        """SELECT t.user_id, t.last_used_date <> CURRENT_DATE AS needs_touch
           FROM user_tokens AS t
           JOIN users AS u ON t.user_id = u.id
           WHERE t.token_hash = $1 AND u.is_active AND t.expires_at > now()""",
        digest,
    )
    if row is not None:
        if row["needs_touch"]:
            user_id = await conn.fetchval(
                """UPDATE user_tokens AS t SET last_used_date = CURRENT_DATE
                   FROM users AS u
                   WHERE t.token_hash = $1 AND t.user_id = u.id
                     AND u.is_active AND t.expires_at > now()
                   RETURNING t.user_id""",
                digest,
            )
            if user_id is None:
                return None
            return {"user_id": str(user_id), "parent_token_hash": digest}
        return {"user_id": str(row["user_id"]), "parent_token_hash": digest}

    web_row = await conn.fetchrow(
        """SELECT wat.user_id, wat.parent_token_hash, wat.session_hash,
                  ut.last_used_date <> CURRENT_DATE AS needs_touch
           FROM web_access_tokens AS wat
           JOIN web_refresh_sessions AS wrs ON wrs.session_hash = wat.session_hash
           JOIN user_tokens AS ut ON ut.token_hash = wat.parent_token_hash
           JOIN users AS u ON u.id = wat.user_id
           WHERE wat.token_hash = $1
             AND wat.user_id = ut.user_id
             AND wrs.user_id = wat.user_id
             AND wrs.parent_token_hash = wat.parent_token_hash
             AND wat.expires_at > now()
             AND wrs.idle_expires_at > now()
             AND wrs.absolute_expires_at > now()
             AND ut.expires_at > now()
             AND u.is_active""",
        digest,
    )
    if web_row is None:
        return None
    parent_hash = str(web_row["parent_token_hash"])
    if web_row["needs_touch"]:
        user_id = await conn.fetchval(
            """UPDATE user_tokens AS t SET last_used_date = CURRENT_DATE
               FROM users AS u
               WHERE t.token_hash = $1 AND t.user_id = u.id
                 AND u.is_active AND t.expires_at > now()
               RETURNING t.user_id""",
            parent_hash,
        )
        if user_id is None:
            return None
        resolved_user_id = str(user_id)
    else:
        resolved_user_id = str(web_row["user_id"])
    return {
        "user_id": resolved_user_id,
        "parent_token_hash": parent_hash,
        "web_access_hash": digest,
        "web_session_hash": str(web_row["session_hash"]),
    }


async def user_for_token(conn: asyncpg.Connection, token: str) -> str | None:
    session = await resolve_token_session(conn, token)
    return session["user_id"] if session is not None else None


def extract_cookie(
    headers: Iterable[tuple[bytes, bytes]], cookie_name: str
) -> tuple[str | None, bool]:
    """Return `(value, invalid_or_duplicate)` without logging cookie contents."""
    values: list[str] = []
    for name, raw in headers:
        if name.lower() != b"cookie":
            continue
        try:
            text = raw.decode("latin-1")
        except UnicodeDecodeError:
            return None, True
        for part in text.split(";"):
            item = part.strip()
            if not item or "=" not in item:
                continue
            cname, cvalue = item.split("=", 1)
            if cname.strip() == cookie_name:
                values.append(cvalue.strip())
    if len(values) > 1:
        return None, True
    if not values:
        return None, False
    value = values[0]
    if len(value) != 43 or not value.isascii():
        return None, True
    return value, False


def _is_trusted_proxy(client_host: str) -> bool:
    try:
        ip = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    raw = os.environ.get("TRUSTED_PROXIES", "")
    if not raw.strip():
        return ip.is_private
    for entry in raw.split(","):
        text = entry.strip()
        if not text:
            continue
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError:
            continue
        if (net.is_loopback or net.is_private) and ip in net:
            return True
    return False


def _first_forwarded_proto(values: list[str] | None) -> str | None:
    if not values:
        return None
    for header in values:
        for item in header.split(","):
            candidate = item.strip().lower()
            if candidate in _DEFAULT_PORTS:
                return candidate
    return None


def _first_forwarded_host(values: list[str] | None, scheme: str) -> str | None:
    if not values:
        return None
    for header in values:
        for item in header.split(","):
            candidate = item.strip()
            if _parse_host_port(candidate, scheme) is not None:
                return candidate
    return None


def _is_secure_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    client_host = request.client.host if request.client is not None else ""
    if not _is_trusted_proxy(client_host):
        return False
    xfp = _header_values(request, b"x-forwarded-proto")
    return _first_forwarded_proto(xfp) == "https"


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _cookie_header(name: str, path: str, value: str, max_age: int, *, secure: bool) -> str:
    header = f"{name}={value}; HttpOnly; SameSite=Strict; Path={path}; Max-Age={max_age}"
    if secure:
        header += "; Secure"
    return header


def _media_cookie_header(value: str, max_age: int, *, secure: bool) -> str:
    return _cookie_header(MEDIA_COOKIE_NAME, MEDIA_COOKIE_PATH, value, max_age, secure=secure)


def _web_refresh_cookie_header(value: str, max_age: int, *, secure: bool) -> str:
    return _cookie_header(
        WEB_REFRESH_COOKIE_NAME, WEB_REFRESH_COOKIE_PATH, value, max_age, secure=secure
    )


def _header_values(request: Request, name: bytes) -> list[str] | None:
    values: list[str] = []
    for raw_name, raw_value in request.headers.raw:
        if raw_name.lower() != name:
            continue
        try:
            values.append(raw_value.decode("ascii"))
        except UnicodeDecodeError:
            return None
    return values


def _parse_host_port(value: str, scheme: str) -> tuple[str, int] | None:
    if not value or any(ord(ch) <= 32 or ord(ch) == 127 or ch in "/\\?#@," for ch in value):
        return None
    try:
        parsed = urlsplit(f"{scheme}://{value}")
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
    ):
        return None
    return parsed.hostname.lower(), port if port is not None else _DEFAULT_PORTS[scheme]


def _parse_origin(value: str) -> tuple[str, str, int] | None:
    if not value or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if (
        scheme not in _DEFAULT_PORTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
    ):
        return None
    return scheme, parsed.hostname.lower(), port if port is not None else _DEFAULT_PORTS[scheme]


def _web_refresh_csrf_ok(request: Request) -> bool:
    xrw = _header_values(request, WEB_REFRESH_HEADER.encode("ascii"))
    if xrw != [WEB_REFRESH_HEADER_VALUE]:
        return False
    sfs = _header_values(request, b"sec-fetch-site")
    origins = _header_values(request, b"origin")
    if sfs is None or origins is None:
        return False
    if not sfs and not origins:
        return False
    if sfs and (len(sfs) != 1 or sfs[0].strip() != "same-origin"):
        return False
    if origins:
        if len(origins) != 1:
            return False
        origin = _parse_origin(origins[0].strip())
        if origin is None:
            return False
        client_host = request.client.host if request.client is not None else ""
        trusted = _is_trusted_proxy(client_host)
        eff_scheme = request.url.scheme.lower()
        if trusted:
            xfp = _header_values(request, b"x-forwarded-proto")
            if xfp is None:
                return False
            candidate_scheme = _first_forwarded_proto(xfp)
            if candidate_scheme is not None:
                eff_scheme = candidate_scheme
        if eff_scheme not in _DEFAULT_PORTS:
            return False
        host_raw: str | None = None
        if trusted:
            xfh = _header_values(request, b"x-forwarded-host")
            if xfh is None:
                return False
            host_raw = _first_forwarded_host(xfh, eff_scheme)
        if host_raw is None:
            hosts = _header_values(request, b"host")
            if hosts is None or len(hosts) > 1:
                return False
            host_raw = hosts[0].strip() if hosts else request.url.netloc
        eff_hp = _parse_host_port(host_raw, eff_scheme)
        if eff_hp is None or origin != (eff_scheme, eff_hp[0], eff_hp[1]):
            return False
    return True


def install_auth(
    app: FastAPI, database_url: str | None, *, now: Callable[[], datetime] | None = None
) -> None:
    clock = now or (lambda: datetime.now(timezone.utc))

    @app.post("/v1/auth/login")
    async def login(request: Request) -> JSONResponse:
        size = 0
        chunks = []
        async for chunk in request.stream():
            size += len(chunk)
            if size > _MAX_BODY:
                return JSONResponse({"status": "invalid_request"}, status_code=400)
            chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks))
        except (ValueError, UnicodeDecodeError):
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        if not isinstance(body, dict) or any(
            not isinstance(body.get(key), str) for key in ("username", "password", "device_name")
        ):
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        username, password, device_name = (body[key] for key in ("username", "password", "device_name"))
        if not (len(username) <= 128 and len(password) <= 1024
                and 1 <= len(device_name.strip()) <= 100 and device_name.strip().isprintable()):
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        try:
            password.encode("utf-8")
        except UnicodeEncodeError:
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        try:
            name = normalize_username(username)
        except ValueError:
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        if database_url is None:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        try:
            conn = await asyncpg.connect(database_url)
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        try:
            row = await conn.fetchrow(
                "SELECT id, password_hash, is_active FROM users WHERE username = $1", name
            )
            stored = row["password_hash"] if row and row["is_active"] else None
            try:
                with login_limits.using(conn):
                    async with login_limits.admit(name, clock):
                        matches = await asyncio.to_thread(auth_module.verify_password, stored, password)
            except login_limits.LoginLimited as exc:
                return JSONResponse(
                    {"status": "too_many_attempts"}, status_code=429,
                    headers={"Retry-After": str(exc.retry_after)},
                )
            except Exception:
                return JSONResponse({"status": "unavailable"}, status_code=503)
            if not row or not row["is_active"] or not row["password_hash"] or not matches:
                try:
                    await login_limits.record_failure(conn, name, clock())
                except Exception:
                    return JSONResponse({"status": "unavailable"}, status_code=503)
                return JSONResponse(_UNAUTHORIZED, status_code=401)
            try:
                await login_limits.reset_failures(conn, name)
            except Exception:
                return JSONResponse({"status": "unavailable"}, status_code=503)
            token = secrets.token_urlsafe(32)
            issued = await conn.fetchval(
                """INSERT INTO user_tokens (user_id, token_hash, device_name, last_used_date, expires_at)
                   SELECT id, $2, $3, CURRENT_DATE, now() + interval '90 days'
                   FROM users WHERE id = $1 AND is_active AND password_hash = $4 FOR UPDATE
                   RETURNING id""",
                row["id"], hashlib.sha256(token.encode()).hexdigest(), device_name.strip(), stored,
            )
            if issued is None:
                return JSONResponse(_UNAUTHORIZED, status_code=401)
            # user_id is the key under which the application holds downloads for this user
            # (contracts/auth-login.response.json).
            return JSONResponse(
                {"token": token, "user_id": str(row["id"])}, headers={"Cache-Control": "no-store"}
            )
        finally:
            await conn.close()

    async def _connection() -> asyncpg.Connection | None:
        if not database_url:
            return None
        return await asyncpg.connect(database_url)

    def _signal(digest: str) -> None:
        for event in app.state.revocation_events.get(digest, ()):
            event.set()

    @app.get("/v1/auth/devices")
    async def devices(request: Request) -> JSONResponse:
        try:
            conn = await _connection()
            if conn is None:
                raise RuntimeError("database unavailable")
            try:
                rows = await conn.fetch(
                    """SELECT id, device_name, last_used_date FROM user_tokens
                       WHERE user_id = $1 AND expires_at > now()
                       ORDER BY created_at, id""",
                    UUID(request.state.user["id"]),
                )
            finally:
                await conn.close()
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse(
            [{"id": str(row["id"]), "device_name": row["device_name"],
              "last_used_date": row["last_used_date"].isoformat()} for row in rows],
            headers={"Cache-Control": "no-store"},
        )

    # The existing proxy rejects DELETE; keep this route out of the public
    # OpenAPI listing until that separate proxy rollout is authorized.
    @app.delete("/v1/auth/devices/{device_id}", include_in_schema=False)
    async def revoke_device(device_id: str, request: Request) -> JSONResponse:
        not_found = JSONResponse({"status": "not_found"}, status_code=404)
        try:
            target = UUID(device_id)
        except ValueError:
            return not_found
        try:
            conn = await _connection()
            if conn is None:
                raise RuntimeError("database unavailable")
            try:
                digest = await conn.fetchval(
                    """DELETE FROM user_tokens WHERE id = $1 AND user_id = $2
                       RETURNING token_hash""",
                    target, UUID(request.state.user["id"]),
                )
            finally:
                await conn.close()
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        if digest is None:
            return not_found
        _signal(digest)
        return JSONResponse({"status": "revoked"}, headers={"Cache-Control": "no-store"})

    async def _json(request: Request) -> dict | None:
        size = 0
        chunks = []
        async for chunk in request.stream():
            size += len(chunk)
            if size > _MAX_BODY:
                return None
            chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks))
        except (ValueError, UnicodeDecodeError):
            return None
        return body if isinstance(body, dict) else None

    def _strong(password: str) -> bool:
        if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
            return False
        try:
            password.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True

    @app.post("/v1/auth/claim")
    async def claim(request: Request) -> JSONResponse:
        """FT-856: an invited person makes up their own password and signs this device in."""
        body = await _json(request)
        keys = ("username", "code", "password", "device_name")
        if body is None or any(not isinstance(body.get(key), str) for key in keys):
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        username, code, password, device_name = (body[key] for key in keys)
        device = device_name.strip()
        if not (len(username) <= 128 and len(code) <= 64 and 1 <= len(device) <= 100 and device.isprintable()):
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        if not _strong(password):
            return JSONResponse({"status": "weak_password"}, status_code=422)
        refused = JSONResponse({"status": "invalid_code"}, status_code=401)
        try:
            name = normalize_username(username)
        except ValueError:
            return refused
        if database_url is None:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        try:
            conn = await asyncpg.connect(database_url)
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        try:
            try:
                with login_limits.using(conn):
                    async with login_limits.admit(name, clock):
                        row = await conn.fetchrow(
                            """SELECT u.id, i.code_hash FROM users u
                               JOIN user_invites i ON i.user_id = u.id
                               WHERE u.username = $1 AND u.is_active AND i.expires_at > now()""",
                            name,
                        )
            except login_limits.LoginLimited as exc:
                return JSONResponse(
                    {"status": "too_many_attempts"}, status_code=429,
                    headers={"Retry-After": str(exc.retry_after)},
                )
            if row is None or not secrets.compare_digest(row["code_hash"], invite_digest(code)):
                await login_limits.record_failure(conn, name, clock())
                return refused
            digest = await asyncio.to_thread(PASSWORD_HASHER.hash, password)
            token = secrets.token_urlsafe(32)
            async with conn.transaction():
                taken = await conn.fetchval(
                    "DELETE FROM user_invites WHERE user_id = $1 AND code_hash = $2 RETURNING user_id",
                    row["id"], row["code_hash"],
                )
                if taken is None:
                    return refused
                await conn.execute(
                    "UPDATE users SET password_hash = $2 WHERE id = $1", row["id"], digest
                )
                await conn.execute(
                    """INSERT INTO user_tokens (user_id, token_hash, device_name, last_used_date, expires_at)
                       VALUES ($1, $2, $3, CURRENT_DATE, now() + interval '90 days')""",
                    row["id"], hashlib.sha256(token.encode()).hexdigest(), device,
                )
            await login_limits.reset_failures(conn, name)
            return JSONResponse(
                {"token": token, "user_id": str(row["id"])}, headers={"Cache-Control": "no-store"}
            )
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        finally:
            await conn.close()

    @app.post("/v1/auth/password")
    async def change_password(request: Request) -> JSONResponse:
        """FT-856: a signed-in person changes their own password; other devices sign out."""
        current = getattr(request.state, "bearer_hash", None)
        if current is None:
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        body = await _json(request)
        if body is None or any(
            not isinstance(body.get(key), str) for key in ("old_password", "new_password")
        ):
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        if len(body["old_password"]) > MAX_PASSWORD:
            return JSONResponse({"status": "invalid_request"}, status_code=400)
        if not _strong(body["new_password"]):
            return JSONResponse({"status": "weak_password"}, status_code=422)
        user_id = UUID(request.state.user["id"])
        try:
            conn = await _connection()
            if conn is None:
                raise RuntimeError("database unavailable")
            try:
                stored = await conn.fetchval("SELECT password_hash FROM users WHERE id = $1", user_id)
                if not await asyncio.to_thread(auth_module.verify_password, stored, body["old_password"]):
                    return JSONResponse({"status": "wrong_password"}, status_code=403)
                digest = await asyncio.to_thread(PASSWORD_HASHER.hash, body["new_password"])
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE users SET password_hash = $2 WHERE id = $1", user_id, digest
                    )
                    gone = await conn.fetch(
                        "DELETE FROM user_tokens WHERE user_id = $1 AND token_hash <> $2 RETURNING token_hash",
                        user_id, current,
                    )
            finally:
                await conn.close()
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        for row in gone:
            _signal(row["token_hash"])
        return JSONResponse({"status": "changed"}, headers={"Cache-Control": "no-store"})

    @app.post("/v1/auth/media-cookie")
    async def issue_media_cookie(request: Request) -> JSONResponse:
        if getattr(request.state, "auth_via", None) == "media_cookie":
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        parent_hash = getattr(request.state, "bearer_hash", None)
        if not parent_hash:
            return JSONResponse({"status": "forbidden"}, status_code=403)
        user_id = UUID(request.state.user["id"])
        raw = secrets.token_urlsafe(32)
        digest = token_hash(raw)
        now_ts = clock()
        expires_at = now_ts + timedelta(seconds=MEDIA_COOKIE_TTL)
        try:
            conn = await _connection()
            if conn is None:
                raise RuntimeError("database unavailable")
            try:
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM web_media_tickets WHERE parent_token_hash = $1 AND expires_at <= $2",
                        parent_hash,
                        now_ts,
                    )
                    inserted = await conn.fetchval(
                        """INSERT INTO web_media_tickets (ticket_hash, user_id, parent_token_hash, expires_at)
                           SELECT $1, ut.user_id, ut.token_hash, $4
                           FROM user_tokens ut
                           JOIN users u ON u.id = ut.user_id
                           WHERE ut.token_hash = $2 AND ut.user_id = $3
                             AND ut.expires_at > now() AND u.is_active
                           RETURNING ticket_hash""",
                        digest,
                        parent_hash,
                        user_id,
                        expires_at,
                    )
            finally:
                await conn.close()
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        if inserted is None:
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        response = JSONResponse(
            {"status": "ok", "expires_in": MEDIA_COOKIE_TTL},
            headers={"Cache-Control": "no-store"},
        )
        response.headers.append(
            "Set-Cookie",
            _media_cookie_header(raw, MEDIA_COOKIE_TTL, secure=_is_secure_request(request)),
        )
        return response

    def _clear_refresh_response(request: Request, status_code: int = 401) -> JSONResponse:
        response = JSONResponse(
            _UNAUTHORIZED, status_code=status_code, headers={"Cache-Control": "no-store"}
        )
        response.headers.append(
            "Set-Cookie",
            _web_refresh_cookie_header("", 0, secure=_is_secure_request(request)),
        )
        return response

    @app.post("/v1/auth/web-session")
    async def issue_web_session(request: Request) -> JSONResponse:
        if getattr(request.state, "auth_via", None) == "media_cookie":
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        if getattr(request.state, "web_access_hash", None):
            return JSONResponse({"status": "forbidden"}, status_code=403)
        parent_hash = getattr(request.state, "bearer_hash", None)
        if not parent_hash:
            return JSONResponse({"status": "forbidden"}, status_code=403)
        user_id = UUID(request.state.user["id"])
        raw = secrets.token_urlsafe(32)
        session_hash = token_hash(raw)
        try:
            conn = await _connection()
            if conn is None:
                raise RuntimeError("database unavailable")
            try:
                async with conn.transaction():
                    await conn.execute(
                        """DELETE FROM web_refresh_sessions
                           WHERE parent_token_hash = $1
                             AND (idle_expires_at <= now() OR absolute_expires_at <= now())""",
                        parent_hash,
                    )
                    row = await conn.fetchrow(
                        """INSERT INTO web_refresh_sessions (
                               session_hash, user_id, parent_token_hash,
                               idle_expires_at, absolute_expires_at
                           )
                           SELECT $1, ut.user_id, ut.token_hash,
                                  LEAST(now() + make_interval(secs => $4), ut.expires_at),
                                  LEAST(now() + make_interval(secs => $5), ut.expires_at)
                           FROM user_tokens ut
                           JOIN users u ON u.id = ut.user_id
                           WHERE ut.token_hash = $2 AND ut.user_id = $3
                             AND ut.expires_at > now() AND u.is_active
                           RETURNING idle_expires_at, now() AS server_now""",
                        session_hash,
                        parent_hash,
                        user_id,
                        float(WEB_REFRESH_IDLE_TTL),
                        float(WEB_REFRESH_ABSOLUTE_TTL),
                    )
            finally:
                await conn.close()
        except asyncpg.ForeignKeyViolationError:
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        if row is None:
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        idle_ttl = max(
            1,
            min(
                WEB_REFRESH_IDLE_TTL,
                int((row["idle_expires_at"] - row["server_now"]).total_seconds()),
            ),
        )
        response = JSONResponse(
            {"status": "ok", "expires_in": idle_ttl},
            headers={"Cache-Control": "no-store"},
        )
        response.headers.append(
            "Set-Cookie",
            _web_refresh_cookie_header(raw, idle_ttl, secure=_is_secure_request(request)),
        )
        return response

    @app.post("/v1/auth/web-refresh")
    async def refresh_web_session(request: Request) -> JSONResponse:
        if not _web_refresh_csrf_ok(request):
            return JSONResponse(
                {"status": "forbidden"}, status_code=403, headers={"Cache-Control": "no-store"}
            )
        raw_refresh, bad_cookie = extract_cookie(request.headers.raw, WEB_REFRESH_COOKIE_NAME)
        if raw_refresh is None or bad_cookie:
            return _clear_refresh_response(request, 401)
        session_hash = token_hash(raw_refresh)
        new_access = secrets.token_urlsafe(32)
        new_access_hash = token_hash(new_access)
        try:
            conn = await _connection()
            if conn is None:
                raise RuntimeError("database unavailable")
            try:
                async with conn.transaction():
                    # Lock in the global hierarchy: users -> user_tokens -> web_refresh_sessions
                    # so concurrent logout/revoke/disable cannot deadlock with refresh.
                    meta = await conn.fetchrow(
                        """SELECT user_id, parent_token_hash
                           FROM web_refresh_sessions
                           WHERE session_hash = $1""",
                        session_hash,
                    )
                    if meta is None:
                        return _clear_refresh_response(request, 401)
                    username = await conn.fetchval(
                        "SELECT username FROM users WHERE id = $1 AND is_active FOR SHARE",
                        meta["user_id"],
                    )
                    if username is None:
                        return _clear_refresh_response(request, 401)
                    parent_expires_at = await conn.fetchval(
                        """SELECT expires_at FROM user_tokens
                           WHERE token_hash = $1 AND user_id = $2 AND expires_at > now()
                           FOR SHARE""",
                        meta["parent_token_hash"],
                        meta["user_id"],
                    )
                    if parent_expires_at is None:
                        return _clear_refresh_response(request, 401)
                    session_row = await conn.fetchrow(
                        """SELECT session_hash, user_id, parent_token_hash
                           FROM web_refresh_sessions
                           WHERE session_hash = $1
                             AND user_id = $2
                             AND parent_token_hash = $3
                             AND idle_expires_at > now()
                             AND absolute_expires_at > now()
                           FOR NO KEY UPDATE""",
                        session_hash,
                        meta["user_id"],
                        meta["parent_token_hash"],
                    )
                    if session_row is None:
                        return _clear_refresh_response(request, 401)
                    await conn.execute(
                        """DELETE FROM web_access_tokens
                           WHERE session_hash = $1 AND expires_at <= now()""",
                        session_hash,
                    )
                    updated = await conn.fetchrow(
                        """UPDATE web_refresh_sessions
                           SET idle_expires_at = LEAST(
                               now() + make_interval(secs => $2),
                               absolute_expires_at,
                               $3
                           )
                           WHERE session_hash = $1
                             AND idle_expires_at > now()
                             AND absolute_expires_at > now()
                           RETURNING idle_expires_at, now() AS server_now""",
                        session_hash,
                        float(WEB_REFRESH_IDLE_TTL),
                        parent_expires_at,
                    )
                    if updated is None:
                        return _clear_refresh_response(request, 401)
                    access_expires_at = await conn.fetchval(
                        """INSERT INTO web_access_tokens (
                               token_hash, user_id, session_hash, parent_token_hash, expires_at
                           )
                           VALUES (
                               $1, $2, $3, $4,
                               LEAST($5::timestamptz + make_interval(secs => $6), $7::timestamptz)
                           )
                           RETURNING expires_at""",
                        new_access_hash,
                        session_row["user_id"],
                        session_row["session_hash"],
                        session_row["parent_token_hash"],
                        updated["server_now"],
                        float(WEB_ACCESS_TTL),
                        updated["idle_expires_at"],
                    )
            finally:
                await conn.close()
        except asyncpg.ForeignKeyViolationError:
            return _clear_refresh_response(request, 401)
        except Exception:
            return JSONResponse(
                {"status": "unavailable"}, status_code=503, headers={"Cache-Control": "no-store"}
            )
        idle_ttl = max(
            1,
            min(
                WEB_REFRESH_IDLE_TTL,
                int((updated["idle_expires_at"] - updated["server_now"]).total_seconds()),
            ),
        )
        access_ttl = max(
            1,
            min(
                WEB_ACCESS_TTL,
                int((access_expires_at - updated["server_now"]).total_seconds()),
            ),
        )
        response = JSONResponse(
            {
                "token": new_access,
                "user_id": str(session_row["user_id"]),
                "username": str(username),
                "expires_in": access_ttl,
            },
            headers={"Cache-Control": "no-store"},
        )
        response.headers.append(
            "Set-Cookie",
            _web_refresh_cookie_header(raw_refresh, idle_ttl, secure=_is_secure_request(request)),
        )
        return response

    @app.post("/v1/auth/logout")
    async def logout(request: Request) -> JSONResponse:
        digest = getattr(request.state, "bearer_hash", None)
        if digest is None:
            # The legacy key has no device of its own to log out.
            return JSONResponse(_UNAUTHORIZED, status_code=401)
        user_id = UUID(request.state.user["id"])
        raw_refresh, bad_cookie = extract_cookie(request.headers.raw, WEB_REFRESH_COOKIE_NAME)
        extra_digest: str | None = None
        try:
            conn = await _connection()
            if conn is None:
                raise RuntimeError("database unavailable")
            try:
                async with conn.transaction():
                    digests_to_delete = [digest]
                    if raw_refresh is not None and not bad_cookie:
                        extra_parent = await conn.fetchval(
                            """SELECT parent_token_hash FROM web_refresh_sessions
                               WHERE session_hash = $1 AND user_id = $2""",
                            token_hash(raw_refresh),
                            user_id,
                        )
                        if extra_parent is not None and str(extra_parent) != digest:
                            digests_to_delete.append(str(extra_parent))
                    for target_digest in sorted(digests_to_delete):
                        deleted = await conn.fetchval(
                            """DELETE FROM user_tokens
                               WHERE token_hash = $1 AND user_id = $2
                               RETURNING token_hash""",
                            target_digest,
                            user_id,
                        )
                        if deleted is not None and target_digest != digest:
                            extra_digest = str(deleted)
            finally:
                await conn.close()
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        _signal(digest)
        if extra_digest is not None:
            _signal(str(extra_digest))
        secure = _is_secure_request(request)
        response = JSONResponse({"status": "logged_out"}, headers={"Cache-Control": "no-store"})
        response.headers.append(
            "Set-Cookie",
            _media_cookie_header("", 0, secure=secure),
        )
        response.headers.append(
            "Set-Cookie",
            _web_refresh_cookie_header("", 0, secure=secure),
        )
        return response

    @app.post("/v1/auth/web-logout")
    async def web_logout(request: Request) -> JSONResponse:
        """Cookie-backed web logout so pending logout retries work after tab reload or access expiry."""
        if not _web_refresh_csrf_ok(request):
            return JSONResponse(
                {"status": "forbidden"}, status_code=403, headers={"Cache-Control": "no-store"}
            )
        raw_refresh, bad_cookie = extract_cookie(request.headers.raw, WEB_REFRESH_COOKIE_NAME)
        revoked_digest: str | None = None
        if raw_refresh is not None and not bad_cookie:
            session_hash = token_hash(raw_refresh)
            try:
                conn = await _connection()
                if conn is None:
                    raise RuntimeError("database unavailable")
                try:
                    async with conn.transaction():
                        row = await conn.fetchrow(
                            """SELECT user_id, parent_token_hash
                               FROM web_refresh_sessions
                               WHERE session_hash = $1""",
                            session_hash,
                        )
                        if row is not None:
                            deleted = await conn.fetchval(
                                """DELETE FROM user_tokens
                                   WHERE token_hash = $1 AND user_id = $2
                                   RETURNING token_hash""",
                                str(row["parent_token_hash"]),
                                row["user_id"],
                            )
                            if deleted is not None:
                                revoked_digest = str(deleted)
                finally:
                    await conn.close()
            except Exception:
                return JSONResponse({"status": "unavailable"}, status_code=503)
        if revoked_digest is not None:
            _signal(revoked_digest)
        secure = _is_secure_request(request)
        response = JSONResponse({"status": "logged_out"}, headers={"Cache-Control": "no-store"})
        response.headers.append(
            "Set-Cookie",
            _media_cookie_header("", 0, secure=secure),
        )
        response.headers.append(
            "Set-Cookie",
            _web_refresh_cookie_header("", 0, secure=secure),
        )
        return response