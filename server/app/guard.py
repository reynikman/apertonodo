from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import asyncpg
from fastapi.responses import JSONResponse

from app.auth import MEDIA_COOKIE_NAME, extract_cookie, resolve_token_session
from app.store import token_hash

logger = logging.getLogger("apertonodo")

# Header where application passes the key. Intentionally not a query parameter:
# query parameters do not reach access log (app/access_log.py), but remain in proxy
# history and in shareable URLs that can be forwarded accidentally.
API_KEY_HEADER = b"x-apertonodo-key"
# Old header name: production CI, owner scripts and installed apps still send it.
OLD_API_KEY_HEADER = b"x-flowtune-key"  # old name, accepted until clients are moved

# Exact allowlist of public paths: smoke check, auth entry points, /admin
# static shell (FT-699), and /app static PWA shell (contains no user data;
# all /v1/* APIs remain locked). An allowlist rather than a blocklist: any new
# endpoint is locked by default.
OPEN_PATHS = frozenset(
    {
        "/v1/health",
        "/v1/auth/login",
        "/v1/auth/claim",
        "/v1/auth/web-refresh",
        "/v1/auth/web-logout",
        "/admin",
        "/admin/admin.css",
        "/admin/admin.js",
        "/app",
        "/app/manifest.webmanifest",
        "/app/sw.js",
        "/app/icon.svg",
        "/app/icon-maskable.svg",
        "/app/icon-192.png",
        "/app/icon-512.png",
        "/app/apple-touch-icon.png",
        "/app/icons.js",
        "/app/genres/alternative-v1.jpg",
        "/app/genres/books-v1.jpg",
        "/app/genres/classical-v1.jpg",
        "/app/genres/electronic-v1.jpg",
        "/app/genres/hip-hop-v1.jpg",
        "/app/genres/jazz-v1.jpg",
        "/app/genres/metal-v1.jpg",
        "/app/genres/podcasts-v1.jpg",
        "/app/genres/pop-v1.jpg",
        "/app/genres/reggae-v1.jpg",
        "/app/genres/rnb-v1.jpg",
        "/app/genres/rock-v1.jpg",
        "/app/app.css",
        "/app/catalog.css",
        "/app/library.css",
        "/app/media.css",
        "/app/dom.js",
        "/app/i18n.js",
        "/app/api.js",
        "/app/player.js",
        "/app/media.js",
        "/app/auth.js",
        "/app/catalog.js",
        "/app/library.js",
        "/app/settings.js",
        "/app/views.js",
        "/app/app.js",
        "/app/fonts/onest-400-v1.ttf",
        "/app/fonts/onest-500-v1.ttf",
        "/app/fonts/onest-600-v1.ttf",
        "/app/fonts/onest-700-v1.ttf",
        "/app/fonts/jetbrains-mono-500-v1.ttf",
    }
)

# OpenSubsonic endpoints perform their own authentication inside /rest/{method}.
# Checked strictly before trailing-slash normalization so traversal or multi-segment
# paths are rejected by the perimeter guard.
_REST_PATH_RE = re.compile(r"/rest/[A-Za-z0-9]+(?:\.view)?")
_STREAM_PATH_RE = re.compile(r"/v1/stream/[A-Za-z0-9_-]+")
_COVER_OR_PHOTO_PATH_RE = re.compile(r"/v1/(?:covers|photos)/[0-9a-fA-F-]+")
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})


def is_web_media_request(method: str, raw_path: str) -> bool:
    """Allow opaque media-ticket cookies only on exact safe media endpoints."""
    if method in ("GET", "HEAD") and _STREAM_PATH_RE.fullmatch(raw_path):
        return True
    return method == "GET" and (
        bool(_COVER_OR_PHOTO_PATH_RE.fullmatch(raw_path))
        or raw_path == "/v1/covers/podcast/image"
    )


def _extract_media_cookie(headers: Any) -> tuple[str | None, bool]:
    """Return `(value, invalid_or_duplicate)` without logging cookie contents."""
    return extract_cookie(headers, MEDIA_COOKIE_NAME)


def _sec_fetch_site_allowed(headers: Any) -> bool:
    values = [v for n, v in headers if n.lower() == b"sec-fetch-site"]
    if not values:
        return True
    if len(values) > 1:
        return False
    try:
        site = values[0].decode("ascii").strip()
    except UnicodeDecodeError:
        return False
    return site in _ALLOWED_FETCH_SITES

# A shorter key is a typo or placeholder like "test", not real security.
MIN_API_KEY_LEN = 32

GENERATE_HINT = "python3 -c 'import secrets; print(secrets.token_urlsafe(32))'"


def require_api_key(env: Mapping[str, str]) -> str:
    """Retrieve key from environment or fail startup.

    Failing fast was chosen over "start up and lock everything": a server
    silently responding 401 to every request looks like a broken client,
    and debugging would start on the phone. A failed process reports the
    cause directly — and public smoke test fails in CI immediately.
    """
    key = str(env.get("MUSIC_API_KEY", "")).strip()
    if len(key) < MIN_API_KEY_LEN:
        raise RuntimeError(
            f"MUSIC_API_KEY is not set or shorter than {MIN_API_KEY_LEN} characters — "
            "public perimeter must not be opened without a key. "
            f"Generate: {GENERATE_HINT}"
        )
    return key


def _key_ok(headers: Any, key: bytes) -> bool:
    """At most one header per name; every key header sent (new, old or both) must be right."""
    new = [v for n, v in headers if n.lower() == API_KEY_HEADER]
    old = [v for n, v in headers if n.lower() == OLD_API_KEY_HEADER]
    if len(new) > 1 or len(old) > 1 or not (new or old):
        return False
    return all(secrets.compare_digest(v, key) for v in new + old)


class ApiKeyGuard:
    """Guard for public perimeter: ASGI middleware, not `@app.middleware`.

    `@app.middleware("http")` wraps every response in BaseHTTPMiddleware,
    which wraps the long-running StreamingResponse of audio streams — an extra
    task group on every client disconnect mid-song is undesirable here. This
    implementation wraps nothing: it either returns 401 directly or steps aside.
    """

    def __init__(self, app: Any, key: str) -> None:
        self.app = app
        self.key = key.strip().encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        # Check websocket as well, not only http: otherwise "new endpoint is
        # locked by default" would only be half true — websocket routes would
        # bypass the guard. Only lifespan is allowed through unconditionally.
        kind = scope.get("type")
        if kind not in ("http", "websocket") or self._allowed(scope):
            await self.app(scope, receive, send)
            return
        # Neither provided value nor request path with query are logged.
        logger.info("unauthorized")
        if kind == "websocket":
            # Close before accept — per ASGI spec this rejects with 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse({"status": "unauthorized"}, status_code=401)
        await response(scope, receive, send)

    def _allowed(self, scope: dict[str, Any]) -> bool:
        raw_path = str(scope.get("path", ""))
        method = str(scope.get("method", "GET"))
        if (
            scope.get("type", "http") == "http"
            and method in ("GET", "HEAD")
            and raw_path in ("/", "/robots.txt")
        ):
            return True
        if (
            scope.get("type", "http") == "http"
            and method in ("GET", "POST")
            and _REST_PATH_RE.fullmatch(raw_path)
        ):
            return True
        path = raw_path.rstrip("/") or "/"
        if path in OPEN_PATHS:
            return True
        # A bearer is let through only where UserGuard checks it against the token table:
        # under /v1/. Outside it a made-up "Bearer x" opened /docs and /openapi.json.
        raw_headers = scope.get("headers") or ()
        has_auth = any(name.lower() == b"authorization" for name, _ in raw_headers)
        for name, value in raw_headers if path.startswith("/v1/") else ():
            if name.lower() == b"authorization":
                parts = value.split(b" ", 1)
                if len(parts) == 2 and parts[0].lower() == b"bearer":
                    return True
        if (
            not has_auth
            and scope.get("type", "http") == "http"
            and is_web_media_request(method, raw_path)
            and _sec_fetch_site_allowed(raw_headers)
        ):
            ticket, bad_cookie = _extract_media_cookie(raw_headers)
            if ticket is not None and not bad_cookie:
                return True
        if not self.key:
            # Guard without key is locked, not open: otherwise an empty
            # environment variable would quietly expose the entire perimeter.
            return False
        # compare_digest, not ==: standard comparison aborts on the
        # first mismatched byte, leaking key timing information.
        return _key_ok(raw_headers, self.key)


class UserGuard:
    """Resolve a live bearer once for each protected API request."""

    OPEN_PATHS = frozenset({"/v1/health", "/v1/auth/login", "/v1/auth/claim", "/v1/auth/web-refresh", "/v1/auth/web-logout"})

    def __init__(
        self, app: Any, database_url: str | None, api_key: str | None = None
    ) -> None:
        self.app = app
        self.database_url = database_url
        self.api_key_bytes = api_key.strip().encode() if api_key and api_key.strip() else None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        kind = scope.get("type")
        path = str(scope.get("path", ""))
        if kind not in ("http", "websocket") or not path.startswith("/v1/") or path in self.OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        headers = [value for name, value in scope.get("headers", ()) if name.lower() == b"authorization"]
        if headers:
            parts = headers[0].split(b" ", 1) if len(headers) == 1 else []
            if len(parts) != 2 or parts[0] != b"Bearer" or not parts[1].isascii() or not parts[1]:
                await self._deny(scope, receive, send, 401)
                return
            if not self.database_url:
                await self._deny(scope, receive, send, 503)
                return
            raw_token = parts[1].decode("ascii")
            try:
                conn = await asyncpg.connect(self.database_url)
                try:
                    session = await resolve_token_session(conn, raw_token)
                    user = await conn.fetchrow(
                        "SELECT id, username, is_admin FROM users WHERE id = $1 AND is_active",
                        UUID(session["user_id"]),
                    ) if session else None
                finally:
                    await conn.close()
            except Exception:
                await self._deny(scope, receive, send, 503)
                return
            if session is None or user is None:
                await self._deny(scope, receive, send, 401)
                return
            state = scope.setdefault("state", {})
            state["user"] = {
                "id": str(user["id"]),
                "username": str(user["username"]),
                "is_admin": user["is_admin"],
            }
            state["bearer_hash"] = session["parent_token_hash"]
            if "web_access_hash" in session:
                state["web_access_hash"] = session["web_access_hash"]
                state["web_session_hash"] = session["web_session_hash"]
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers", ())
        if self.api_key_bytes is not None:
            if _key_ok(raw_headers, self.api_key_bytes):
                owner_id: UUID | None = None
                if self.database_url:
                    try:
                        conn = await asyncpg.connect(self.database_url)
                        try:
                            from app.users import ensure_owner_id

                            owner_id = await ensure_owner_id(conn)
                            owner_active = await conn.fetchval(
                                "SELECT is_active FROM users WHERE id = $1", owner_id
                            )
                        finally:
                            await conn.close()
                    except Exception:
                        await self._deny(scope, receive, send, 503)
                        return
                    if not owner_active:
                        await self._deny(scope, receive, send, 401)
                        return
                elif owner_id is None:
                    owner_id = UUID(int=0)
                scope.setdefault("state", {})["user"] = {"id": str(owner_id), "is_admin": False}
                await self.app(scope, receive, send)
                return

        method = str(scope.get("method", "GET"))
        if kind == "http" and is_web_media_request(method, path):
            ticket, bad_cookie = _extract_media_cookie(raw_headers)
            if ticket is not None and not bad_cookie and _sec_fetch_site_allowed(raw_headers):
                if not self.database_url:
                    await self._deny(scope, receive, send, 503)
                    return
                try:
                    conn = await asyncpg.connect(self.database_url)
                    try:
                        row = await conn.fetchrow(
                            """SELECT t.user_id, t.parent_token_hash, u.is_active, u.is_admin
                               FROM web_media_tickets t
                               JOIN user_tokens ut ON ut.token_hash = t.parent_token_hash
                               JOIN users u ON u.id = t.user_id
                               WHERE t.ticket_hash = $1
                                 AND t.expires_at > now()
                                 AND ut.expires_at > now()
                                 AND u.is_active""",
                            token_hash(ticket),
                        )
                    finally:
                        await conn.close()
                except Exception:
                    await self._deny(scope, receive, send, 503)
                    return
                if row is not None:
                    state = scope.setdefault("state", {})
                    state["user"] = {
                        "id": str(row["user_id"]),
                        "is_admin": bool(row["is_admin"]),
                    }
                    state["bearer_hash"] = row["parent_token_hash"]
                    state["auth_via"] = "media_cookie"

                    async def send_with_media_headers(message: dict[str, Any]) -> None:
                        if message.get("type") == "http.response.start":
                            filtered = [
                                (k, v)
                                for k, v in (message.get("headers") or ())
                                if k.lower()
                                not in (b"cross-origin-resource-policy", b"cache-control")
                            ]
                            filtered.append((b"cross-origin-resource-policy", b"same-origin"))
                            filtered.append((b"cache-control", b"private, no-store"))
                            message = {**message, "headers": filtered}
                        await send(message)

                    await self.app(scope, receive, send_with_media_headers)
                    return

        await self._deny(scope, receive, send, 401)

    @staticmethod
    async def _deny(scope: dict[str, Any], receive: Any, send: Any, status: int) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013 if status == 503 else 1008})
            return
        body = {"status": "unavailable" if status == 503 else "unauthorized"}
        await JSONResponse(body, status_code=status)(scope, receive, send)
