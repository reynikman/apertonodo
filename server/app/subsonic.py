"""OpenSubsonic: protocol layer allowing third-party players to handshake with Apertonodo.

Only Subsonic protocol logic lives here: `/rest/{method}` and `/rest/{method}.view` paths, parameter parsing,
authentication, unified response envelope (JSON or XML), error codes, per-app method registry, and shared
playback/context contracts. No music domain logic here: feature modules register handlers on `SubsonicRegistry`.

The module does not access the database directly: username, password, and API key verification
is provided externally via `SubsonicAuth`. Passwords use one-way hashing, so "token + salt" login
(md5 of password) cannot be verified — we return code 41.

Privacy: credentials contain passwords and keys, so the log omits request paths, parameters,
exception messages, and tracebacks — only static message strings and exception class names.
Responses do not echo user input: errors use fixed text messages.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl
from uuid import UUID
from xml.etree import ElementTree

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

log = logging.getLogger("apertonodo")

API_VERSION = "1.16.1"
SERVER_TYPE = "Apertonodo"
XML_NAMESPACE = "http://subsonic.org/restapi"

# English text: displayed to user by third-party players; user locale is unknown to server.
ERRORS = {
    0: "Server error or method not supported.",
    10: "Required login parameter is missing.",
    40: "Wrong username or password.",
    41: "Token and salt login is not supported: use a password or an API key.",
    43: "Multiple conflicting authentication mechanisms provided.",
    44: "Invalid API key.",
    50: "User is not authorized for the given operation.",
    70: "The requested data was not found.",
}

_AUTH_KEYS = frozenset({"u", "p", "t", "s", "apiKey"})


@dataclass(frozen=True)
class SubsonicUser:
    id: str
    username: str


class SubsonicAuth(Protocol):
    async def by_password(
        self, username: str, password: str
    ) -> SubsonicUser | None: ...

    async def by_api_key(self, api_key: str) -> SubsonicUser | None: ...


class SubsonicError(Exception):
    def __init__(self, code: int, message: str | None = None) -> None:
        self.code = code
        self.message = message
        super().__init__(
            message if message is not None else ERRORS.get(code, ERRORS[0])
        )


_Failed = SubsonicError


@dataclass(frozen=True)
class ResolvedAudio:
    track_id: str
    asset_id: str
    path: Path | None
    stream_url: str | None
    stream_headers: dict[str, str]
    size: int | None
    media_type: str
    suffix: str
    bit_rate: int | None
    etag: str
    variant_version: str
    supports_range: bool = True
    cleanup: Callable[[], Awaitable[None]] | None = None


class SubsonicPlayback(Protocol):
    async def resolve_audio(
        self,
        *,
        track_id: str,
        canonical_key: str,
        title: str,
        artist: str,
        fmt: str | None = None,
        max_bit_rate: int | None = None,
        raw: bool = False,
    ) -> ResolvedAudio: ...


@dataclass(frozen=True)
class SubsonicContext:
    app: FastAPI
    request: Request
    database_url: str | None
    multi_params: dict[str, list[str]]
    playback: SubsonicPlayback | None

    def param(self, key: str, default: str | None = None) -> str | None:
        values = self.multi_params.get(key)
        if not values:
            return default
        return values[0]

    def param_list(self, key: str) -> list[str]:
        return list(self.multi_params.get(key, ()))

    def user_uuid(self, user: SubsonicUser | None) -> UUID:
        if user is None:
            raise SubsonicError(50)
        try:
            return UUID(user.id)
        except (ValueError, TypeError):
            raise SubsonicError(50) from None


SubsonicHandler = Callable[
    [SubsonicUser | None, dict[str, str], SubsonicContext],
    Awaitable[dict[str, Any] | Response],
]


async def _ping(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext | None = None,
) -> dict[str, Any]:
    return {}


async def _license(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext | None = None,
) -> dict[str, Any]:
    return {"license": {"valid": True}}


async def _token_info(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext | None = None,
) -> dict[str, Any]:
    assert user is not None
    return {"tokenInfo": {"username": user.username}}


async def _extensions(
    user: SubsonicUser | None,
    params: dict[str, str],
    ctx: SubsonicContext | None = None,
) -> dict[str, Any]:
    return {
        "openSubsonicExtensions": [
            {"name": "apiKeyAuthentication", "versions": [1]},
            {"name": "formPost", "versions": [1]},
        ]
    }


class SubsonicRegistry:
    """Per-application registry of OpenSubsonic method handlers."""

    def __init__(self) -> None:
        self._methods: dict[str, SubsonicHandler] = {}
        self._public: set[str] = set()
        self.register("ping", _ping)
        self.register("getLicense", _license)
        self.register("tokenInfo", _token_info)
        self.register("getOpenSubsonicExtensions", _extensions, public=True)

    def register(
        self, name: str, fn: SubsonicHandler, *, public: bool = False
    ) -> None:
        self._methods[name] = fn
        if public:
            self._public.add(name)
        else:
            self._public.discard(name)

    def get(self, name: str) -> SubsonicHandler | None:
        return self._methods.get(name)

    def is_public(self, name: str) -> bool:
        return name in self._public

    def names(self) -> frozenset[str]:
        return frozenset(self._methods)


async def _params_multi(request: Request) -> dict[str, list[str]]:
    """Multi-value parameters from query string; for POST, form-urlencoded body supplements query string (formPost)."""
    multi: dict[str, list[str]] = {}
    for key, value in parse_qsl(request.url.query, keep_blank_values=True):
        multi.setdefault(key, []).append(value)
    if request.method == "POST":
        content_type = request.headers.get("content-type", "").lower()
        if content_type.startswith("application/x-www-form-urlencoded"):
            text = (await request.body()).decode("utf-8", errors="replace")
            for key, value in parse_qsl(text, keep_blank_values=True):
                multi.setdefault(key, []).append(value)
    return multi


async def _login(auth: SubsonicAuth, params: dict[str, str]) -> SubsonicUser:
    try:
        if "apiKey" in params:
            if any(k in params for k in ("u", "p", "t")):
                raise SubsonicError(43)
            if not params["apiKey"]:
                raise SubsonicError(10)
            user = await auth.by_api_key(params["apiKey"])
            if user is None:
                raise SubsonicError(44)
            return user
        if "u" in params and ("t" in params or "s" in params) and "p" not in params:
            raise SubsonicError(41)
        if not params.get("u") or not params.get("p"):
            raise SubsonicError(10)
        password = params["p"]
        if password.startswith("enc:"):
            try:
                password = bytes.fromhex(password[4:]).decode("utf-8")
            except ValueError:
                raise SubsonicError(40) from None
        user = await auth.by_password(params["u"], password)
        if user is None:
            raise SubsonicError(40)
        return user
    except SubsonicError:
        raise
    except Exception as exc:
        # Exception text might contain key or password — log only class name.
        log.warning("subsonic: auth check failed (%s)", type(exc).__name__)
        raise SubsonicError(0) from None


def _xml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _fill(element: ElementTree.Element, data: dict[str, Any]) -> None:
    """Scalars become attributes; `_text` becomes text content; dicts/lists become nested elements; None is skipped."""
    for key, value in data.items():
        if value is None:
            continue
        if key == "_text":
            element.text = _xml_value(value)
            continue
        items = value if isinstance(value, list) else [value]
        for item in items:
            if item is None:
                continue
            if isinstance(item, dict):
                _fill(ElementTree.SubElement(element, key), item)
            elif isinstance(value, list):
                ElementTree.SubElement(element, key).text = _xml_value(item)
            else:
                element.set(key, _xml_value(item))


def _json_normalize(value: Any) -> Any:
    """Recursively omit None values and rename `_text` keys to `value` for JSON responses."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if item is None:
                continue
            target_key = "value" if key == "_text" else key
            result[target_key] = _json_normalize(item)
        return result
    if isinstance(value, list):
        return [_json_normalize(item) for item in value if item is not None]
    return value


def _envelope(
    data: dict[str, Any],
    failed: int | None,
    server_version: str,
    fmt: str,
    *,
    error_message: str | None = None,
) -> Response:
    body: dict[str, Any] = {
        "status": "failed" if failed is not None else "ok",
        "version": API_VERSION,
        "type": SERVER_TYPE,
        "serverVersion": server_version,
        "openSubsonic": True,
    }
    body.update(
        {
            "error": {
                "code": failed,
                "message": error_message or ERRORS.get(failed, ERRORS[0]),
            }
        }
        if failed is not None
        else data
    )
    if fmt == "json":
        return JSONResponse({"subsonic-response": _json_normalize(body)})
    root = ElementTree.Element("subsonic-response", {"xmlns": XML_NAMESPACE})
    _fill(root, body)
    return Response(
        ElementTree.tostring(root, encoding="utf-8", xml_declaration=True),
        media_type="application/xml",
    )


def install_subsonic(
    app: FastAPI,
    *,
    auth: SubsonicAuth,
    server_version: str,
    database_url: str | None = None,
    registry: SubsonicRegistry | None = None,
) -> SubsonicRegistry:
    """Mount `/rest/{method}` and `/rest/{method}.view` (GET and POST). In main.py — single line."""
    reg = registry if registry is not None else SubsonicRegistry()
    app.state.subsonic_registry = reg

    async def rest(request: Request) -> Response:
        query_fmt = next(
            (
                v
                for k, v in parse_qsl(request.url.query, keep_blank_values=True)
                if k == "f"
            ),
            None,
        )
        fmt = "json" if query_fmt == "json" else "xml"
        name = request.path_params["name"].removesuffix(".view")
        try:
            multi_params = await _params_multi(request)
            params = {k: v[0] for k, v in multi_params.items() if v}
            if "f" in params:
                fmt = "json" if params["f"] == "json" else "xml"
            for auth_key in _AUTH_KEYS:
                values = multi_params.get(auth_key)
                if values and len(set(values)) > 1:
                    raise SubsonicError(43)
            handler = reg.get(name)
            user = None if reg.is_public(name) else await _login(auth, params)
            if handler is None:
                raise SubsonicError(0)
            playback: SubsonicPlayback | None = getattr(
                app.state, "subsonic_playback", None
            )
            ctx = SubsonicContext(
                app=app,
                request=request,
                database_url=database_url,
                multi_params=multi_params,
                playback=playback,
            )
            try:
                data = await handler(user, params, ctx)
            except SubsonicError:
                # Method's specific error code ("not found", etc.) preserved as-is rather than generic 0.
                raise
            except Exception as exc:
                log.warning("subsonic: method failed (%s)", type(exc).__name__)
                raise SubsonicError(0) from None
        except SubsonicError as failed:
            return _envelope(
                {},
                failed.code,
                server_version,
                fmt,
                error_message=failed.message,
            )
        if isinstance(data, Response):
            return data
        return _envelope(data, None, server_version, fmt)

    app.add_api_route(
        "/rest/{name}", rest, methods=["GET", "POST"], include_in_schema=False
    )
    return reg
