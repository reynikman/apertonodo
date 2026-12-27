"""Static PWA shell for /app/ (GET/HEAD): fixed allowlist and strict security headers.

No request path is ever joined to a directory. Every asset is listed explicitly
in STATIC_FILES or FONT_FILES with its exact MIME type and Cache-Control policy.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.responses import RedirectResponse, Response

_DIR = Path(__file__).parent / "data" / "web"
_FONTS_DIR = _DIR / "fonts"
_GENRES_DIR = _DIR / "genres"

CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' blob: data:; "
    "media-src 'self' https: blob:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "manifest-src 'self'; "
    "worker-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

NO_STORE_HEADERS: dict[str, str] = {
    **SECURITY_HEADERS,
    "Cache-Control": "no-store",
}

SW_HEADERS: dict[str, str] = {
    **NO_STORE_HEADERS,
    "Service-Worker-Allowed": "/app/",
}

ICON_HEADERS: dict[str, str] = {
    **SECURITY_HEADERS,
    "Cache-Control": "public, max-age=86400",
}

FONT_HEADERS: dict[str, str] = {
    **SECURITY_HEADERS,
    "Cache-Control": "public, max-age=31536000, immutable",
}

# Exact allowlist: route suffix -> (relative path under _DIR, media_type, headers).
STATIC_FILES: dict[str, tuple[str, str, dict[str, str]]] = {
    "/": ("index.html", "text/html; charset=utf-8", NO_STORE_HEADERS),
    "/manifest.webmanifest": (
        "manifest.webmanifest",
        "application/manifest+json; charset=utf-8",
        NO_STORE_HEADERS,
    ),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8", SW_HEADERS),
    "/icon.svg": ("icon.svg", "image/svg+xml; charset=utf-8", ICON_HEADERS),
    "/icon-maskable.svg": ("icon-maskable.svg", "image/svg+xml; charset=utf-8", ICON_HEADERS),
    "/icon-192.png": ("icon-192.png", "image/png", ICON_HEADERS),
    "/icon-512.png": ("icon-512.png", "image/png", ICON_HEADERS),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png", ICON_HEADERS),
    "/app.css": ("app.css", "text/css; charset=utf-8", NO_STORE_HEADERS),
    "/catalog.css": ("catalog.css", "text/css; charset=utf-8", NO_STORE_HEADERS),
    "/library.css": ("library.css", "text/css; charset=utf-8", NO_STORE_HEADERS),
    "/media.css": ("media.css", "text/css; charset=utf-8", NO_STORE_HEADERS),
    "/dom.js": ("dom.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/icons.js": ("icons.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/i18n.js": ("i18n.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/api.js": ("api.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/player.js": ("player.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/media.js": ("media.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/auth.js": ("auth.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/catalog.js": ("catalog.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/library.js": ("library.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/settings.js": ("settings.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/views.js": ("views.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
    "/app.js": ("app.js", "text/javascript; charset=utf-8", NO_STORE_HEADERS),
}

FONT_FILES: dict[str, tuple[str, str, dict[str, str]]] = {
    "/fonts/onest-400-v1.ttf": ("onest-400-v1.ttf", "font/ttf", FONT_HEADERS),
    "/fonts/onest-500-v1.ttf": ("onest-500-v1.ttf", "font/ttf", FONT_HEADERS),
    "/fonts/onest-600-v1.ttf": ("onest-600-v1.ttf", "font/ttf", FONT_HEADERS),
    "/fonts/onest-700-v1.ttf": ("onest-700-v1.ttf", "font/ttf", FONT_HEADERS),
    "/fonts/jetbrains-mono-500-v1.ttf": (
        "jetbrains-mono-500-v1.ttf",
        "font/ttf",
        FONT_HEADERS,
    ),
}


GENRE_IMAGE_FILES: dict[str, tuple[str, str, dict[str, str]]] = {
    "/genres/alternative-v1.jpg": ("alternative-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/books-v1.jpg": ("books-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/classical-v1.jpg": ("classical-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/electronic-v1.jpg": ("electronic-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/hip-hop-v1.jpg": ("hip-hop-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/jazz-v1.jpg": ("jazz-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/metal-v1.jpg": ("metal-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/podcasts-v1.jpg": ("podcasts-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/pop-v1.jpg": ("pop-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/reggae-v1.jpg": ("reggae-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/rnb-v1.jpg": ("rnb-v1.jpg", "image/jpeg", FONT_HEADERS),
    "/genres/rock-v1.jpg": ("rock-v1.jpg", "image/jpeg", FONT_HEADERS),
}

router = APIRouter(prefix="/app")
root_router = APIRouter()


def _redirect_root() -> Response:
    return RedirectResponse("/app/", status_code=307, headers=NO_STORE_HEADERS)


def _robots_txt() -> Response:
    return Response(
        "User-agent: *\nDisallow: /\n",
        media_type="text/plain; charset=utf-8",
        headers=NO_STORE_HEADERS,
    )


root_router.add_api_route("/", _redirect_root, methods=["GET", "HEAD"], include_in_schema=False)
root_router.add_api_route("/robots.txt", _robots_txt, methods=["GET", "HEAD"], include_in_schema=False)


def _add_static_route(
    path: str, base_dir: Path, filename: str, media_type: str, headers: dict[str, str]
) -> None:
    file_path = base_dir / filename

    async def asset() -> Response:
        return Response(file_path.read_bytes(), media_type=media_type, headers=headers)

    router.add_api_route(path, asset, methods=["GET", "HEAD"], include_in_schema=False)


router.add_api_route("", _redirect_root, methods=["GET", "HEAD"], include_in_schema=False)

for _path, (_name, _media_type, _headers) in STATIC_FILES.items():
    _add_static_route(_path, _DIR, _name, _media_type, _headers)

for _path, (_name, _media_type, _headers) in FONT_FILES.items():
    _add_static_route(_path, _FONTS_DIR, _name, _media_type, _headers)

for _path, (_name, _media_type, _headers) in GENRE_IMAGE_FILES.items():
    _add_static_route(_path, _GENRES_DIR, _name, _media_type, _headers)


_SECURITY_HEADER_ITEMS: tuple[tuple[bytes, bytes], ...] = tuple(
    (name.lower().encode("latin-1"), value.encode("latin-1"))
    for name, value in SECURITY_HEADERS.items()
)
_SECURITY_HEADER_NAMES: frozenset[bytes] = frozenset(
    name for name, _ in _SECURITY_HEADER_ITEMS
)


class _WebPlayerSecurityHeaders:
    """Apply strict security headers to every HTTP response under /app*."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = str(scope.get("path", ""))
        if scope.get("type") != "http" or (path != "/app" and not path.startswith("/app/")):
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in (message.get("headers") or ())
                    if k.lower() not in _SECURITY_HEADER_NAMES
                ]
                headers.extend(_SECURITY_HEADER_ITEMS)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def install_web_player(app: FastAPI) -> None:
    app.include_router(root_router)
    app.include_router(router)
    app.add_middleware(_WebPlayerSecurityHeaders)
