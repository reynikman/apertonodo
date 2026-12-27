"""W3B-02: /app/ static PWA shell routes, security headers, CSP, and module syntax."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"
KEY = secrets.token_urlsafe(32)

# Independent reference copied from plan/web_contract.md section 1 (never import app.web_player.CSP).
EXPECTED_CSP = (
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

JS_MODULES = (
    "dom.js",
    "icons.js",
    "i18n.js",
    "api.js",
    "player.js",
    "media.js",
    "auth.js",
    "catalog.js",
    "library.js",
    "settings.js",
    "views.js",
    "app.js",
)

CSS_FILES = ("app.css", "catalog.css", "library.css", "media.css")

FONT_FILES = (
    "onest-400-v1.ttf",
    "onest-500-v1.ttf",
    "onest-600-v1.ttf",
    "onest-700-v1.ttf",
    "jetbrains-mono-500-v1.ttf",
)

EXPECTED_ASSETS: list[tuple[str, str, str]] = [
    ("/app/", "text/html; charset=utf-8", "no-store"),
    ("/app/manifest.webmanifest", "application/manifest+json; charset=utf-8", "no-store"),
    ("/app/sw.js", "text/javascript; charset=utf-8", "no-store"),
    ("/app/icon.svg", "image/svg+xml; charset=utf-8", "public, max-age=86400"),
    ("/app/icon-maskable.svg", "image/svg+xml; charset=utf-8", "public, max-age=86400"),
    ("/app/icon-192.png", "image/png", "public, max-age=86400"),
    ("/app/icon-512.png", "image/png", "public, max-age=86400"),
    ("/app/apple-touch-icon.png", "image/png", "public, max-age=86400"),
    *[(f"/app/{name}", "text/css; charset=utf-8", "no-store") for name in CSS_FILES],
    *[(f"/app/{name}", "text/javascript; charset=utf-8", "no-store") for name in JS_MODULES],
    *[
        (f"/app/fonts/{name}", "font/ttf", "public, max-age=31536000, immutable")
        for name in FONT_FILES
    ],
]

FORBIDDEN_TEXT = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
    "sessionStorage",
    "document.cookie",
    "indexedDB",
    "console.",
    "javascript:",
)
ALLOWED_LOCAL_STORAGE_FILES = frozenset({"api.js", "app.js"})
ALLOWED_LOCAL_STORAGE_KEY_IDENTIFIERS = frozenset(
    {
        "PENDING_LOGOUT_STORAGE_KEY",
        "ERROR_REPORTS_STORAGE_KEY",
        "LAYOUT_PREFS_STORAGE_KEY",
        "DEVICE_PREFS_STORAGE_KEY",
    }
)


def _assert_security_headers(headers: object) -> None:
    h = headers  # type: ignore[assignment]
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "no-referrer"
    assert h["content-security-policy"] == EXPECTED_CSP


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(database_url=None, catalog=[], api_key=KEY))


def test_app_redirects_to_trailing_slash_with_security_headers(client: TestClient) -> None:
    resp = client.get("/app", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/app/"
    assert resp.headers["cache-control"] == "no-store"
    _assert_security_headers(resp.headers)


@pytest.mark.parametrize(("path", "media_type", "cache_control"), EXPECTED_ASSETS)
def test_allowlisted_assets_served_with_headers(
    client: TestClient, path: str, media_type: str, cache_control: str
) -> None:
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == media_type
    assert resp.headers["cache-control"] == cache_control
    _assert_security_headers(resp.headers)
    assert resp.content
    if path == "/app/sw.js":
        assert resp.headers["service-worker-allowed"] == "/app/"


@pytest.mark.parametrize(
    "path",
    [
        "/app/index.html",
        "/app/../main.py",
        "/app/%2e%2e/main.py",
        "/app/web_player.py",
        "/app/fonts/OFL-Onest.txt",
        "/app/nonexistent.js",
    ],
)
def test_disallowed_paths_rejected(client: TestClient, path: str) -> None:
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code in (401, 404)
    if resp.request.url.path == "/app" or resp.request.url.path.startswith("/app/"):
        _assert_security_headers(resp.headers)


def test_not_found_under_app_keeps_security_headers(client: TestClient) -> None:
    resp = client.get(
        "/app/index.html",
        headers={"x-apertonodo-key": KEY},
        follow_redirects=False,
    )
    assert resp.status_code == 404
    _assert_security_headers(resp.headers)


def test_post_app_rejected_with_405(client: TestClient) -> None:
    resp = client.post("/app/", follow_redirects=False)
    assert resp.status_code == 405
    _assert_security_headers(resp.headers)


def test_head_app_routes_succeed_with_security_headers(client: TestClient) -> None:
    redirect = client.head("/app", follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "/app/"
    assert redirect.headers["cache-control"] == "no-store"
    _assert_security_headers(redirect.headers)

    root = client.head("/app/", follow_redirects=False)
    assert root.status_code == 200
    assert root.headers["content-type"] == "text/html; charset=utf-8"
    assert root.headers["cache-control"] == "no-store"
    _assert_security_headers(root.headers)
    assert root.content == b""

    script = client.head("/app/app.js", follow_redirects=False)
    assert script.status_code == 200
    assert script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert script.headers["cache-control"] == "no-store"
    _assert_security_headers(script.headers)
    assert script.content == b""


def test_all_js_modules_and_sw_pass_node_check() -> None:
    for name in (*JS_MODULES, "sw.js"):
        target = WEB_DIR / name
        assert target.is_file(), f"missing {target}"
        proc = subprocess.run(
            ["node", "--check", str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {name}: {proc.stderr}"


def test_manifest_is_valid_and_matches_contract() -> None:
    manifest = json.loads((WEB_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["name"] == "Apertono"
    assert manifest["short_name"] == "Apertono"
    assert manifest["start_url"] == "/app/"
    assert manifest["scope"] == "/app/"
    assert manifest["display"] == "standalone"
    assert manifest["background_color"] == "#07090C"
    assert manifest["theme_color"] == "#07090C"
    assert manifest["icons"] == [
        {"src": "/app/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        {"src": "/app/icon-maskable.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "maskable"},
        {"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
    ]


def test_html_has_no_inline_code_or_styles_and_only_local_assets() -> None:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert 'lang="en"' in html
    assert 'name="robots" content="noindex"' in html
    assert "<title>Apertono</title>" in html
    assert re.findall(r"<script(?![^>]*\bsrc=)", html) == []
    assert "<style" not in html.lower()
    assert re.findall(r"\sstyle\s*=", html) == []
    assert re.findall(r"\son[a-z]+\s*=", html) == []
    refs = re.findall(r'(?:src|href)="([^"]*)"', html)
    assert refs == [
        "/app/manifest.webmanifest",
        "/app/icon.svg",
        "/app/apple-touch-icon.png",
        "/app/app.css",
        "/app/catalog.css",
        "/app/library.css",
        "/app/media.css",
        "/app/app.js",
    ]


def test_static_files_have_no_forbidden_patterns_or_external_urls() -> None:
    targets = [WEB_DIR / "index.html", WEB_DIR / "sw.js", WEB_DIR / "icon.svg"]
    targets.extend(WEB_DIR / name for name in CSS_FILES)
    targets.extend(WEB_DIR / name for name in JS_MODULES)
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert "flowtune" not in text.lower(), path.name
        for token in FORBIDDEN_TEXT:
            assert token not in text, f"{token} found in {path.name}"
        if path.name not in ALLOWED_LOCAL_STORAGE_FILES:
            assert "localStorage" not in text, f"localStorage found in {path.name}"
        else:
            for m in re.finditer(r"localStorage\.(?:getItem|setItem|removeItem)\(([^,)]+)", text):
                key_arg = m.group(1).strip()
                assert key_arg in ALLOWED_LOCAL_STORAGE_KEY_IDENTIFIERS, (
                    f"Non-allowlisted localStorage key {key_arg!r} in {path.name}"
                )
        if path.suffix in (".html", ".js", ".css"):
            check_text = text.replace("http://www.w3.org/2000/svg", "") if path.name == "icons.js" else text
            assert re.findall(r"(?:https?:)?//[A-Za-z0-9]", check_text) == [], path.name
    sw_text = (WEB_DIR / "sw.js").read_text(encoding="utf-8")
    assert "caches.open" not in sw_text
    assert "skipWaiting" in sw_text
    assert "clients.claim" in sw_text


def test_css_tokens_follow_design_md() -> None:
    app_css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    head = (ROOT / "DESIGN.md").read_text(encoding="utf-8").split("---")[1]
    design_colors = {c.upper() for c in re.findall(r"#[0-9A-Fa-f]{6,8}\b", head)}
    used_colors = {c.upper() for c in re.findall(r"#[0-9A-Fa-f]{3,8}\b", app_css)}
    assert used_colors <= design_colors
    assert re.findall(r"\b(?:rgb|rgba|hsl|hsla)\(", app_css) == []
    root_match = re.search(r":root\s*\{([^}]*)\}", app_css)
    assert root_match is not None
    body = app_css.replace(root_match.group(1), "")
    assert re.findall(r"#[0-9A-Fa-f]{3,8}\b", body) == []
    defined = re.findall(r"--(\w+):", root_match.group(1))
    assert len(defined) == len(set(defined))
    used_vars = set(re.findall(r"var\(--(\w+)\)", app_css))
    assert used_vars == set(defined)
    assert "Onest" in app_css and "JetBrains Mono" in app_css
    assert "@import" not in app_css
    for font_name in FONT_FILES:
        assert f"/app/fonts/{font_name}" in app_css


def test_shell_controls_mobile_layout_and_bfcache() -> None:
    app_css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    assert 'input:not([type="checkbox"])' not in app_css
    assert 'input:not([type="range"])' not in app_css
    assert re.search(r'input\[type="checkbox"\]\s*\{[^}]*min-height:\s*48px', app_css)
    assert re.search(r'input\[type="range"\]\s*\{[^}]*min-height:\s*48px', app_css)
    assert re.search(r"\.player-bar\s*\{[^}]*flex-wrap:\s*wrap", app_css)
    base_controls = re.search(r"\.player-controls\s*\{[^}]*flex:\s*1 1 100%", app_css)
    desktop_media = re.search(r"@media\s*\(min-width:\s*900px\)", app_css)
    desktop_controls = re.search(
        r"\.player-controls\s*\{[^}]*flex:\s*0 0 auto[^}]*justify-content:\s*flex-end",
        app_css,
    )
    assert base_controls and desktop_media and desktop_controls
    assert base_controls.start() < desktop_media.start() < desktop_controls.start()
    assert ".drawer-header" in app_css

    views_js = (WEB_DIR / "views.js").read_text(encoding="utf-8")
    assert 't("playerClose")' in views_js
    assert "drawerEl.hidden = true" in views_js
    assert '"aria-expanded"' in views_js

    i18n_js = (WEB_DIR / "i18n.js").read_text(encoding="utf-8")
    assert i18n_js.count("playerClose:") == 2

    app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    assert "ev.persisted" in app_js
