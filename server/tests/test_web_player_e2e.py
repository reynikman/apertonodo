"""W3B-H2: Strict static audit of server/app/data/web/ and live PostgreSQL E2E tests."""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import asyncpg
import httpx
import pytest
from fakes import folder_extension

from app.auth import (
    MEDIA_COOKIE_NAME,
    WEB_REFRESH_COOKIE_NAME,
)
from app.main import create_app
from app.migrate import apply
from app.store import token_hash
from app.users import create_user

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"
DESIGN_MD = ROOT / "DESIGN.md"
CATALOG = json.loads((ROOT / "contracts" / "fixtures" / "catalog.json").read_text())["tracks"]
DUALITY_ID = "33333333-3333-3333-3333-333333333333"
API_KEY = secrets.token_urlsafe(24)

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
ALL_JS_FILES = (*JS_MODULES, "sw.js")
CSS_FILES = ("app.css", "catalog.css", "library.css", "media.css")
RUNTIME_TEXT_FILES = ("index.html", "manifest.webmanifest", "icon.svg", *CSS_FILES, *ALL_JS_FILES)

FORBIDDEN_JS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("console.", re.compile(r"console\s*\.")),
    ("document.write", re.compile(r"document\s*\.\s*write")),
    ("document.cookie", re.compile(r"document\s*\.\s*cookie")),
    ("eval(", re.compile(r"\beval\s*\(")),
    ("new Function", re.compile(r"new\s+Function\b")),
    ("innerHTML", re.compile(r"\binnerHTML\b")),
    ("outerHTML", re.compile(r"\bouterHTML\b")),
    ("insertAdjacentHTML", re.compile(r"\binsertAdjacentHTML\b")),
    ("sessionStorage", re.compile(r"\bsessionStorage\b")),
    ("indexedDB", re.compile(r"\bindexedDB\b")),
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

COLOR_PROPERTIES = frozenset(
    {
        "color",
        "background",
        "background-color",
        "border",
        "border-top",
        "border-right",
        "border-bottom",
        "border-left",
        "border-color",
        "border-top-color",
        "border-right-color",
        "border-bottom-color",
        "border-left-color",
        "outline",
        "outline-color",
        "fill",
        "stroke",
        "accent-color",
        "caret-color",
        "text-decoration-color",
        "column-rule-color",
        "scrollbar-color",
        "background-image",
        "box-shadow",
        "text-shadow",
    }
)
SAFE_COLOR_KEYWORDS = frozenset(
    {
        "transparent",
        "currentcolor",
        "inherit",
        "none",
        "initial",
        "unset",
        "solid",
        "dashed",
        "dotted",
        "double",
        "inset",
        "outset",
        "to",
        "top",
        "bottom",
        "left",
        "right",
    }
)
CSS_DECL_RE = re.compile(r"((?:--)?[A-Za-z][A-Za-z0-9-]*)\s*:\s*([^;{}]+)")
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{3,8}\b")
COLOR_FUNC_RE = re.compile(r"\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\s*\(", re.IGNORECASE)
VAR_CALL_RE = re.compile(r"var\s*\(\s*([^)]*)\)", re.IGNORECASE)
LINEAR_GRADIENT_RE = re.compile(r"linear-gradient\s*\(([^()]+|\([^()]*\))*\)", re.IGNORECASE)
NUMERIC_TOKEN_RE = re.compile(r"^-?\d+(?:\.\d+)?(?:px|em|rem|%|deg|rad|turn|vh|vw|ms|s)?$", re.IGNORECASE)
URL_SCHEME_RE = re.compile(r"(?:https?|wss?|ftp)\s*://[^\s\"'<>`)\]]*", re.IGNORECASE)
PROTO_REL_RE = re.compile(
    r"(?<![A-Za-z0-9_:])//(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9][A-Za-z0-9.-]*)",
    re.IGNORECASE,
)
AT_IMPORT_RE = re.compile(r"@import\b", re.IGNORECASE)
CSS_URL_RE = re.compile(r"url\(\s*[\"']?([^\"')]+)[\"']?\s*\)", re.IGNORECASE)


class _StrictIndexParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.errors: list[str] = []
        self.scripts: list[dict[str, str]] = []
        self.data_t_keys: list[str] = []
        self._in_script = False
        self._script_body: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        if lower_tag == "style":
            self.errors.append("Forbidden <style> element in index.html")
        attr_map: dict[str, str] = {}
        for raw_name, raw_val in attrs:
            name = raw_name.lower()
            val = "" if raw_val is None else raw_val
            if name == "style":
                self.errors.append(f"Forbidden inline style attribute on <{lower_tag}>")
            if name.startswith("on"):
                self.errors.append(f"Forbidden event handler attribute '{name}' on <{lower_tag}>")
            normalized = re.sub(r"[\s\x00-\x1f]+", "", val).lower()
            if "javascript:" in normalized:
                self.errors.append(f"Forbidden javascript: URL in '{name}' on <{lower_tag}>")
            if name == "data-t" and val:
                self.data_t_keys.append(val)
            if name in attr_map:
                self.errors.append(f"Duplicate attribute '{name}' on <{lower_tag}>")
            attr_map[name] = val
        if lower_tag == "link":
            href = attr_map.get("href", "")
            if href and (not href.startswith("/app/") or ".." in href or href.startswith("//")):
                self.errors.append(f"Disallowed <link href> '{href}'")
        if lower_tag == "script":
            self._in_script = True
            self._script_body = []
            if "data-src" in attr_map:
                self.errors.append("<script> must use exact src attribute, not data-src")
            src = attr_map.get("src")
            if not src or not src.startswith("/app/") or ".." in src or src.startswith("//"):
                self.errors.append(f"<script> must have exact src='/app/...', got {src!r}")
            self.scripts.append(attr_map)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() == "script":
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_body.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            body = "".join(self._script_body).strip()
            if body:
                self.errors.append(f"<script> must have empty body, found: {body[:60]!r}")
            self._in_script = False
            self._script_body = []


def _strip_js_comments(source: str) -> str:
    """Strip // and /* */ comments from JS while preserving string and template literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch in ('"', "'", "`"):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = source[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    out.append(source[i + 1])
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    break
                i += 1
        elif ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
        elif ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _strip_css_comments(source: str) -> str:
    return re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)


def _scan_external_urls(rel_path: str, text: str) -> list[str]:
    """Return violations for forbidden external URLs, protocol-relative URLs, and @import."""
    if rel_path.endswith(".js"):
        scanned = _strip_js_comments(text)
    elif rel_path.endswith(".css"):
        scanned = _strip_css_comments(text)
    else:
        scanned = text

    violations: list[str] = []
    for m in AT_IMPORT_RE.finditer(scanned):
        violations.append(f"{rel_path}: forbidden @import at offset {m.start()}")

    for m in URL_SCHEME_RE.finditer(scanned):
        hit = m.group(0)
        low = hit.lower()
        if rel_path in ("icon.svg", "icon-maskable.svg", "icons.js") and low == "http://www.w3.org/2000/svg":
            before = scanned[max(0, m.start() - 16) : m.start()]
            if re.search(r'(?:\bxmlns|\bSVG_NS)\s*=\s*["\']$', before, re.IGNORECASE):
                continue
        if rel_path in ("media.js", "player.js", "dom.js", "catalog.js") and low == "https://":
            # Existing bare startsWith("https://") scheme-validation checks only
            # (dom.js and catalog.js are outside this card's owns_paths).
            before = scanned[max(0, m.start() - 32) : m.start()]
            after = scanned[m.end() : m.end() + 8]
            if re.search(r"startsWith\s*\(\s*[\"']$", before, re.IGNORECASE) and re.match(
                r"^[\"']\s*\)", after
            ):
                continue
        violations.append(f"{rel_path}: forbidden external URL {hit!r}")

    for m in PROTO_REL_RE.finditer(scanned):
        violations.append(f"{rel_path}: forbidden protocol-relative URL {m.group(0)!r}")

    if rel_path.endswith(".css"):
        for m in CSS_URL_RE.finditer(scanned):
            target = m.group(1).strip()
            if not target.startswith("/app/") or target.startswith("//") or ".." in target:
                violations.append(f"{rel_path}: disallowed CSS url({target!r})")

    return violations


def _load_design_palette() -> set[str]:
    text = DESIGN_MD.read_text(encoding="utf-8")
    fm = re.match(r"^---\n(.*?)\n---", text, flags=re.DOTALL)
    assert fm is not None, "DESIGN.md missing YAML frontmatter"
    colors_block = re.search(r"^colors:\n((?:  [^\n]+\n)+)", fm.group(1), flags=re.MULTILINE)
    assert colors_block is not None, "DESIGN.md missing colors block"
    return {h.upper() for h in HEX_COLOR_RE.findall(colors_block.group(1))}


def _extract_root_vars(app_css: str) -> tuple[set[str], list[str]]:
    cleaned = _strip_css_comments(app_css)
    m = re.search(r":root\s*\{([^}]*)\}", cleaned)
    assert m is not None, "app.css missing :root block"
    body = m.group(1)
    defined = set(re.findall(r"(--[A-Za-z][A-Za-z0-9-]*)\s*:", body))
    hexes = [h.upper() for h in HEX_COLOR_RE.findall(body)]
    return defined, hexes


def _validate_var_expr(expr: str, defined_vars: set[str], label: str) -> list[str]:
    issues: list[str] = []
    for vm in VAR_CALL_RE.finditer(expr):
        inner = vm.group(1).strip()
        if "," in inner:
            issues.append(f"{label}: var() fallback forbidden in '{vm.group(0)}'")
        elif inner not in defined_vars:
            issues.append(f"{label}: undefined CSS variable '{inner}'")
    return issues


def _check_css_declarations(css_text: str, defined_vars: set[str], label: str) -> list[str]:
    cleaned = _strip_css_comments(css_text)
    no_root = re.sub(r":root\s*\{[^}]*\}", "", cleaned)
    issues: list[str] = []
    for prop, raw_val in CSS_DECL_RE.findall(no_root):
        prop_l = prop.lower()
        val = raw_val.strip()
        if HEX_COLOR_RE.search(val):
            issues.append(f"{label}: raw hex color outside :root in '{prop}: {val}'")
            continue
        if COLOR_FUNC_RE.search(val):
            issues.append(f"{label}: raw color function outside :root in '{prop}: {val}'")
            continue
        if prop_l not in COLOR_PROPERTIES:
            continue

        issues.extend(_validate_var_expr(val, defined_vars, label))

        remainder = val
        if "linear-gradient(" in val.lower():
            for gm in LINEAR_GRADIENT_RE.finditer(val):
                inner = gm.group(0)[gm.group(0).index("(") + 1 : -1]
                parts = [p.strip() for p in re.split(r",(?![^(]*\))", inner)]
                stops = [
                    p
                    for p in parts
                    if not re.match(r"^(?:-?\d+(?:\.\d+)?(?:deg|rad|turn)|to\s+[a-z\s]+)$", p, re.I)
                ]
                if len(stops) < 2:
                    issues.append(f"{label}: linear-gradient needs >=2 color stops in '{val}'")
                for stop in stops:
                    if not re.fullmatch(r"var\(\s*--[A-Za-z][A-Za-z0-9-]*\s*\)(?:\s+\d+(?:\.\d+)?%)?", stop):
                        issues.append(f"{label}: non-token gradient stop '{stop}' in '{val}'")
            remainder = LINEAR_GRADIENT_RE.sub("", remainder)

        remainder = VAR_CALL_RE.sub("", remainder)
        for token in re.split(r"[\s,/()]+", remainder):
            tok = token.strip().lower()
            if not tok or tok in SAFE_COLOR_KEYWORDS or NUMERIC_TOKEN_RE.match(tok):
                continue
            issues.append(f"{label}: disallowed color token '{token}' in '{prop}: {val}'")
    return issues


def _extract_js_literals(source: str) -> list[tuple[str, bool, int, int]]:
    """Return (content, is_template, start_idx, end_idx) for JS string/template literals."""
    literals: list[tuple[str, bool, int, int]] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch in ('"', "'"):
            quote = ch
            start = i
            i += 1
            buf: list[str] = []
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    buf.append(source[i + 1])
                    i += 2
                    continue
                if c == quote:
                    literals.append(("".join(buf), False, start, i + 1))
                    i += 1
                    break
                buf.append(c)
                i += 1
            continue
        if ch == "`":
            start = i
            i += 1
            buf = []
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    buf.append(source[i + 1])
                    i += 2
                    continue
                if c == "$" and i + 1 < n and source[i + 1] == "{":
                    buf.append("${")
                    i += 2
                    depth = 1
                    while i < n and depth > 0:
                        cc = source[i]
                        if cc == "{":
                            depth += 1
                        elif cc == "}":
                            depth -= 1
                        buf.append(cc)
                        i += 1
                    continue
                if c == "`":
                    literals.append(("".join(buf), True, start, i + 1))
                    i += 1
                    break
                buf.append(c)
                i += 1
            continue
        i += 1
    return literals


def _normalize_v1_literal(raw: str) -> str:
    # Replace nested ${...} expressions cleanly.
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "$" and i + 1 < n and raw[i + 1] == "{":
            i += 2
            depth = 1
            expr_start = i
            while i < n and depth > 0:
                if raw[i] == "{":
                    depth += 1
                elif raw[i] == "}":
                    depth -= 1
                i += 1
            expr = raw[expr_start : i - 1]
            if "buildQuery" in expr:
                continue
            out.append("{_param}")
        else:
            out.append(raw[i])
            i += 1
    path = "".join(out).split("?", 1)[0]
    return path


def _matches_fastapi_route(normalized_path: str, route_patterns: list[re.Pattern[str]]) -> bool:
    sample = re.sub(r"\{_param\}", "sample-token-1", normalized_path)
    return any(pat.fullmatch(sample) for pat in route_patterns)


def _node_run(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=env,
    )


def _parse_cookie_attrs(set_cookie: str) -> tuple[str, set[str]]:
    parts = [p.strip() for p in set_cookie.split(";") if p.strip()]
    name_val = parts[0]
    attrs = {p.lower() for p in parts[1:]}
    return name_val, attrs


def _cookie_ticket(set_cookie: str) -> str:
    name_val, _ = _parse_cookie_attrs(set_cookie)
    name, sep, value = name_val.partition("=")
    assert sep == "=" and name == MEDIA_COOKIE_NAME and len(value) == 43
    return value


def _client(app: Any, *, base_url: str = "http://test") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)),  # type: ignore[arg-type]
        base_url=base_url,
    )


async def _create_and_login(
    client: httpx.AsyncClient,
    database_url: str,
    device: str,
    *,
    is_admin: bool = False,
) -> tuple[str, str, str]:
    username = f"w3bh2_{secrets.token_hex(5)}"
    password = f"pw_{secrets.token_urlsafe(12)}"
    conn = await asyncpg.connect(database_url)
    try:
        await create_user(conn, username, password, is_admin=is_admin)
    finally:
        await conn.close()
    resp = await client.post(
        "/v1/auth/login",
        json={"username": username, "password": password, "device_name": device},
    )
    assert resp.status_code == 200, resp.text
    return username, password, str(resp.json()["token"])


def _named_cookie(set_cookie_headers: list[str], name: str) -> str:
    for header in set_cookie_headers:
        first = header.split(";", 1)[0]
        cname, sep, value = first.partition("=")
        if sep == "=" and cname == name:
            return value
    raise AssertionError(f"cookie {name} not found in {set_cookie_headers!r}")


# ---------------------------------------------------------------------------
# 1. Static audit of server/app/data/web/ (fail-closed, zero loopholes)
# ---------------------------------------------------------------------------


def test_index_html_strict_htmlparser() -> None:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    parser = _StrictIndexParser()
    parser.feed(html)
    parser.close()
    assert not parser.errors, "\n".join(parser.errors)
    assert parser.scripts, "index.html must contain at least one <script>"


def test_forbidden_js_apis_across_all_js_and_sw() -> None:
    actual_js = sorted(p.name for p in WEB_DIR.glob("*.js"))
    assert actual_js == sorted(ALL_JS_FILES), f"Unexpected JS files: {actual_js}"
    hits: list[str] = []
    for name in ALL_JS_FILES:
        text = (WEB_DIR / name).read_text(encoding="utf-8")
        for label, pattern in FORBIDDEN_JS_PATTERNS:
            for m in pattern.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                hits.append(f"{name}:{line}: forbidden {label} ({m.group(0)!r})")
        if name not in ALLOWED_LOCAL_STORAGE_FILES:
            for m in re.finditer(r"\blocalStorage\b", text):
                line = text.count("\n", 0, m.start()) + 1
                hits.append(f"{name}:{line}: forbidden localStorage")
        else:
            for m in re.finditer(r"localStorage\.(?:getItem|setItem|removeItem)\(([^,)]+)", text):
                key_arg = m.group(1).strip()
                if key_arg not in ALLOWED_LOCAL_STORAGE_KEY_IDENTIFIERS:
                    line = text.count("\n", 0, m.start()) + 1
                    hits.append(f"{name}:{line}: non-allowlisted localStorage key {key_arg!r}")
    assert not hits, "\n".join(hits)


def test_no_external_urls_or_at_import_strict() -> None:
    # Self-checks proving the scanner catches every bypass vector.
    assert _scan_external_urls("probe.css", '@import "https://evil.test/a.css";')
    assert _scan_external_urls("probe.js", 'const u = "http://[::1]/x";')
    assert _scan_external_urls("probe.js", 'const u = "//[::1]/x";')
    assert _scan_external_urls("probe.js", 'const u = "ws://example.com";')
    assert _scan_external_urls("api.js", 'x.startsWith("https://");')
    assert _scan_external_urls("catalog.js", 'const u = "https://evil.test/a.png";')
    assert _scan_external_urls("catalog.js", 'if (x.startsWith("https://")) fetch("https://");')
    assert _scan_external_urls("dom.js", 'const u = "https://";')
    assert not _scan_external_urls("icon.svg", '<svg xmlns="http://www.w3.org/2000/svg"/>')
    assert not _scan_external_urls("icons.js", 'const SVG_NS = "http://www.w3.org/2000/svg";')
    assert _scan_external_urls("icons.js", 'const u = "https://evil.test/x.svg";')
    assert not _scan_external_urls("player.js", 'if (u.startsWith("https://")) return true;')

    violations: list[str] = []
    for rel in RUNTIME_TEXT_FILES:
        text = (WEB_DIR / rel).read_text(encoding="utf-8")
        violations.extend(_scan_external_urls(rel, text))
    assert not violations, "\n".join(violations)


def test_css_design_md_tokens_strict() -> None:
    palette = _load_design_palette()
    app_css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    defined_vars, root_hexes = _extract_root_vars(app_css)
    assert root_hexes, ":root must define palette hex colors"
    bad_root = [h for h in root_hexes if h not in palette]
    assert not bad_root, f"Colors in :root not in DESIGN.md palette: {bad_root}"

    # Self-checks: named colors, raw hex, and var() fallback MUST fail.
    assert _check_css_declarations(".label { color: red; }", defined_vars, "probe-named")
    assert _check_css_declarations(".label { background-color: #fff; }", defined_vars, "probe-hex")
    assert _check_css_declarations(
        ".label { border: 1px solid var(--border, #000); }", defined_vars, "probe-fallback"
    )
    assert _check_css_declarations(
        ".label { background: linear-gradient(180deg, var(--cardGradTop)); }",
        defined_vars,
        "probe-grad",
    )
    assert _check_css_declarations(
        ".label { background-image: linear-gradient(180deg, red, blue); }",
        defined_vars,
        "probe-bg-image",
    )
    assert _check_css_declarations(
        ".dark { --bg: #000; }",
        defined_vars,
        "probe-root-leak",
    )

    issues: list[str] = []
    for name in CSS_FILES:
        text = (WEB_DIR / name).read_text(encoding="utf-8")
        issues.extend(_check_css_declarations(text, defined_vars, name))
    assert not issues, "\n".join(issues)


def test_js_syntax_and_esm_module_linking() -> None:
    for name in ALL_JS_FILES:
        res = subprocess.run(
            ["node", "--check", str(WEB_DIR / name)],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert res.returncode == 0, f"node --check failed for {name}: {res.stderr}"

    link_script = r"""
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const webDir = process.env.WEB_DIR;
const files = fs.readdirSync(webDir).filter((f) => f.endsWith(".js") && f !== "sw.js").sort();
const importRe = /^\s*import\s+([^;]+?)\s+from\s+["']([^"']+)["']\s*;/gm;
const sideEffectRe = /^\s*import\s+["']([^"']+)["']\s*;/gm;
const cache = new Map();
const errors = [];

async function loadMod(filePath) {
  if (!cache.has(filePath)) {
    cache.set(filePath, await import(pathToFileURL(filePath).href));
  }
  return cache.get(filePath);
}

for (const file of files) {
  const full = path.join(webDir, file);
  const src = fs.readFileSync(full, "utf8");
  for (const m of src.matchAll(sideEffectRe)) {
    const target = path.resolve(path.dirname(full), m[1]);
    if (!target.startsWith(webDir + path.sep) || !fs.existsSync(target)) {
      errors.push(`${file}: invalid side-effect import ${m[1]}`);
    }
  }
  for (const m of src.matchAll(importRe)) {
    const clause = m[1].trim();
    const spec = m[2];
    const target = path.resolve(path.dirname(full), spec);
    if (!target.startsWith(webDir + path.sep) || !fs.existsSync(target)) {
      errors.push(`${file}: unresolved import ${spec}`);
      continue;
    }
    const mod = await loadMod(target);
    const namedMatch = clause.match(/\{([\s\S]*)\}/);
    if (namedMatch) {
      for (const raw of namedMatch[1].split(",")) {
        const part = raw.trim();
        if (!part) continue;
        const imported = part.split(/\s+as\s+/)[0].trim();
        if (!(imported in mod)) {
          errors.push(`${file}: missing named export '${imported}' from ${spec}`);
        }
      }
    }
    const withoutBraces = clause.replace(/\{[\s\S]*\}/, "").replace(/,\s*$/, "").trim();
    if (withoutBraces && !withoutBraces.startsWith("*")) {
      if (!("default" in mod)) {
        errors.push(`${file}: missing default export from ${spec}`);
      }
    }
  }
}

if (errors.length > 0) {
  console.error(errors.join("\n"));
  process.exit(1);
}
console.log(JSON.stringify({ checkedFiles: files.length, loadedModules: cache.size }));
"""
    env = {**os.environ, "WEB_DIR": str(WEB_DIR)}
    res = _node_run(link_script, env=env)
    assert res.returncode == 0, f"ESM linking failed:\n{res.stderr}\n{res.stdout}"
    meta = json.loads(res.stdout)
    assert meta["checkedFiles"] == len(JS_MODULES)
    assert meta["loadedModules"] >= 1


def test_i18n_en_ru_parity_and_key_coverage() -> None:
    script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";
const { STRINGS } = await import(pathToFileURL(path.join(process.env.WEB_DIR, "i18n.js")).href);
console.log(JSON.stringify(STRINGS));
"""
    res = _node_run(script, env={**os.environ, "WEB_DIR": str(WEB_DIR)})
    assert res.returncode == 0, f"Failed loading i18n.js: {res.stderr}"
    strings = json.loads(res.stdout)
    en: dict[str, str] = strings["en"]
    ru: dict[str, str] = strings["ru"]
    assert set(en.keys()) == set(ru.keys()), (
        f"en/ru mismatch: only_en={sorted(set(en) - set(ru))}, only_ru={sorted(set(ru) - set(en))}"
    )
    placeholder_re = re.compile(r"\{[A-Za-z0-9_]+\}")
    for key in sorted(en):
        assert isinstance(en[key], str) and en[key].strip(), f"Empty en value for {key}"
        assert isinstance(ru[key], str) and ru[key].strip(), f"Empty ru value for {key}"
        assert set(placeholder_re.findall(en[key])) == set(placeholder_re.findall(ru[key])), (
            f"Placeholder mismatch for {key}: en={en[key]!r} ru={ru[key]!r}"
        )

    referenced: set[tuple[str, str]] = set()
    t_call_re = re.compile(r"\b(?:t|translate)\s*\(\s*(?:ctx\s*,\s*)?[\"'`]([A-Za-z0-9_.-]+)[\"'`]")
    for name in ALL_JS_FILES:
        if name == "i18n.js":
            continue
        text = _strip_js_comments((WEB_DIR / name).read_text(encoding="utf-8"))
        for m in t_call_re.finditer(text):
            referenced.add((name, m.group(1)))

    parser = _StrictIndexParser()
    parser.feed((WEB_DIR / "index.html").read_text(encoding="utf-8"))
    parser.close()
    for key in parser.data_t_keys:
        referenced.add(("index.html", key))

    missing = sorted(f"{src}: {k}" for src, k in referenced if k not in en)
    assert not missing, "Missing i18n keys:\n" + "\n".join(missing)


def test_no_flowtune_in_any_web_file_including_binary_fonts() -> None:
    needle_ascii = b"flowtune"
    needle_utf16be = re.compile(
        b"\x00[fF]\x00[lL]\x00[oO]\x00[wW]\x00[tT]\x00[uU]\x00[nN]\x00[eE]"
    )
    needle_utf16le = re.compile(
        b"[fF]\x00[lL]\x00[oO]\x00[wW]\x00[tT]\x00[uU]\x00[nN]\x00[eE]\x00"
    )
    hits: list[str] = []
    for path in sorted(WEB_DIR.rglob("*")):
        if not path.is_file():
            continue
        raw = path.read_bytes()
        rel = str(path.relative_to(WEB_DIR))
        if needle_ascii in raw.lower():
            hits.append(f"{rel}: ascii match")
        if needle_utf16be.search(raw):
            hits.append(f"{rel}: utf-16-be match")
        if needle_utf16le.search(raw):
            hits.append(f"{rel}: utf-16-le match")
    assert not hits, "\n".join(hits)


def _iter_routes(routes: Any) -> list[Any]:
    """Flatten application routes including FastAPI nested included routers."""
    flat: list[Any] = []
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            flat.extend(_iter_routes(inner.routes))
        else:
            flat.append(route)
    return flat


def test_all_v1_routes_in_js_match_create_app_routes() -> None:
    app = create_app(database_url=None, catalog=[], api_key=API_KEY)
    route_patterns: list[re.Pattern[str]] = []
    for route in _iter_routes(app.routes):
        path = getattr(route, "path", "")
        if path.startswith("/v1/"):
            regex_str = re.sub(r"\{[^}]+\}", r"[^/]+", re.escape(path).replace(r"\{", "{").replace(r"\}", "}"))
            route_patterns.append(re.compile(f"^{regex_str}$"))
    assert route_patterns, "create_app exposed no /v1/ routes"

    # Self-check: bare '/v1/stream/' MUST NOT match '/v1/stream/{token}'.
    assert not _matches_fastapi_route("/v1/stream/", route_patterns)
    assert _matches_fastapi_route("/v1/stream/{_param}", route_patterns)

    bad: list[str] = []
    found_any = 0
    for name in ALL_JS_FILES:
        src = (WEB_DIR / name).read_text(encoding="utf-8")
        const_prefix_map: dict[str, str] = {}
        for cm in re.finditer(r"\bconst\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*[\"'](/v1/[^\"']*)[\"']", src):
            const_prefix_map[cm.group(1)] = cm.group(2)

        for content, _is_tpl, start, _end in _extract_js_literals(src):
            if not content.startswith("/v1/"):
                continue
            found_any += 1
            normalized = _normalize_v1_literal(content)
            # If this is a constant prefix like STREAM_PREFIX = "/v1/stream/", verify every
            # usage appends a parameter/query and check the resulting path instead of bare prefix.
            before = src[max(0, start - 60) : start]
            const_m = re.search(r"\bconst\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*$", before)
            if const_m and const_m.group(1) in const_prefix_map and content.endswith("/"):
                ident = const_m.group(1)
                usages = list(re.finditer(rf"\b{re.escape(ident)}\b", src))
                concat_usages = 0
                for um in usages:
                    if um.start() == const_m.start(1) + max(0, start - 60):
                        continue
                    # Expect `${IDENT}${...}` or IDENT + expr
                    prev_ch = src[um.start() - 1] if um.start() > 0 else ""
                    after = src[um.end() : um.end() + 24]
                    if prev_ch == "{" and after.startswith("}${"):
                        concat_usages += 1
                    elif re.match(r"\s*\+", after):
                        concat_usages += 1
                    else:
                        bad.append(f"{name}: non-concatenated use of prefix {ident}={content!r}")
                if concat_usages == 0:
                    bad.append(f"{name}: unused bare route prefix {content!r}")
                else:
                    candidate = f"{normalized}{{_param}}"
                    if not _matches_fastapi_route(candidate, route_patterns):
                        bad.append(f"{name}: prefix {ident}={content!r} -> {candidate!r} has no route")
                continue

            if not _matches_fastapi_route(normalized, route_patterns):
                bad.append(f"{name}: {content!r} (normalized {normalized!r}) matches no /v1/ route")

    assert found_any >= 20
    assert not bad, "\n".join(bad)


def test_manifest_and_service_worker_invariants() -> None:
    manifest = json.loads((WEB_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["start_url"] == "/app/"
    assert manifest["scope"] == "/app/"

    sw_raw = (WEB_DIR / "sw.js").read_text(encoding="utf-8")
    sw = _strip_js_comments(sw_raw)
    assert not re.search(r"addEventListener\s*\(\s*[\"']fetch[\"']", sw), "sw.js must not handle fetch"
    assert not re.search(r"\bonfetch\b", sw), "sw.js must not assign onfetch"
    assert not re.search(r"\bfetch\s*\(", sw), "sw.js must not call fetch()"
    assert not re.search(r"\bcaches\b|\bCacheStorage\b", sw), "sw.js must not touch CacheStorage"


# ---------------------------------------------------------------------------
# 2. Live PostgreSQL E2E (@pytest.mark.real_auth)
# ---------------------------------------------------------------------------


@pytest.mark.real_auth
async def test_web_player_live_e2e_flow_and_security_boundaries(postgres_url: str) -> None:
    await apply(postgres_url)
    with folder_extension() as extensions:
        app = create_app(
            database_url=postgres_url,
            catalog=CATALOG,
            api_key=API_KEY,
            extensions=extensions,
        )
        async with _client(app) as client:
            # /app -> 307 /app/, /app/ -> 200 + CSP + XFO.
            r_redir = await client.get("/app", follow_redirects=False)
            assert r_redir.status_code == 307
            assert r_redir.headers["location"] == "/app/"
            assert r_redir.headers["content-security-policy"] == EXPECTED_CSP
            assert r_redir.headers["x-frame-options"] == "DENY"

            r_index = await client.get("/app/", follow_redirects=False)
            assert r_index.status_code == 200
            assert r_index.headers["content-security-policy"] == EXPECTED_CSP
            assert r_index.headers["x-frame-options"] == "DENY"
            assert r_index.headers["x-content-type-options"] == "nosniff"
            assert r_index.headers["referrer-policy"] == "no-referrer"

            # Login -> media-cookie (exact cookie attribute tokens).
            username, password, bearer_web = await _create_and_login(client, postgres_url, "web-e2e")
            web_auth = {"Authorization": f"Bearer {bearer_web}"}
            r_mc = await client.post("/v1/auth/media-cookie", headers=web_auth)
            assert r_mc.status_code == 200, r_mc.text
            set_cookie = r_mc.headers["set-cookie"]
            ticket = _cookie_ticket(set_cookie)
            _, cookie_attrs = _parse_cookie_attrs(set_cookie)
            assert "path=/v1/" in cookie_attrs
            assert "httponly" in cookie_attrs
            assert "samesite=strict" in cookie_attrs
            assert r_mc.headers.get("cache-control") == "no-store"

            # Create a LIVE OpenSubsonic key via Bearer so we can verify cookie-only revoke fails.
            r_key = await client.post(
                "/v1/auth/subsonic-keys",
                headers=web_auth,
                json={"label": "LiveE2EKey"},
            )
            assert r_key.status_code == 201, r_key.text
            live_key_id = str(r_key.json()["id"])
            live_key_secret = str(r_key.json()["key"])
            assert live_key_secret.startswith("apsk_")

            # Search -> playback -> Range stream with cookie + Sec-Fetch-Site: same-origin.
            r_search = await client.get("/v1/search", params={"q": "duality"}, headers=web_auth)
            assert r_search.status_code == 200, r_search.text
            assert r_search.json()

            r_play = await client.post(
                "/v1/playback",
                json={"track_id": DUALITY_ID},
                headers=web_auth,
            )
            assert r_play.status_code == 200, r_play.text
            stream_token = r_play.json()["token"]

            cookie_same_origin = {
                "Cookie": f"{MEDIA_COOKIE_NAME}={ticket}",
                "Sec-Fetch-Site": "same-origin",
            }
            r_stream = await client.get(
                f"/v1/stream/{stream_token}",
                headers={**cookie_same_origin, "Range": "bytes=0-4095"},
            )
            assert r_stream.status_code == 206, r_stream.text
            assert len(r_stream.content) == 4096
            assert r_stream.headers.get("cross-origin-resource-policy") == "same-origin"
            assert r_stream.headers.get("cache-control") == "private, no-store"

            # Negative cookie-only requests with Sec-Fetch-Site: same-origin -> ALL 401.
            neg_calls = [
                ("POST", "/v1/favorites", {"track_id": DUALITY_ID}),
                ("POST", "/v1/playlists", {"name": "CookieDenied"}),
                ("POST", "/v1/ratings", {"track_id": DUALITY_ID, "stars": 5}),
                ("POST", "/v1/auth/subsonic-keys", {"label": "CookieDenied"}),
                ("POST", f"/v1/auth/subsonic-keys/{live_key_id}/revoke", None),
            ]
            for method, path, payload in neg_calls:
                kwargs: dict[str, Any] = {"headers": cookie_same_origin}
                if payload is not None:
                    kwargs["json"] = payload
                r_neg = await client.request(method, path, **kwargs)
                assert r_neg.status_code == 401, f"{method} {path} returned {r_neg.status_code}"

            # Live OpenSubsonic key MUST still work after blocked cookie-only revoke.
            r_ping = await client.get(
                f"/rest/ping.view?{urlencode({'apiKey': live_key_secret, 'f': 'json'})}"
            )
            assert r_ping.status_code == 200, r_ping.text
            assert r_ping.json()["subsonic-response"]["status"] == "ok"

            # Positive Bearer operations + mobile Bearer regression check.
            assert (await client.post("/v1/favorites", json={"track_id": DUALITY_ID}, headers=web_auth)).status_code == 200
            r_pl = await client.post("/v1/playlists", json={"name": "E2E Mix"}, headers=web_auth)
            assert r_pl.status_code == 201, r_pl.text
            assert (
                await client.post("/v1/ratings", json={"track_id": DUALITY_ID, "stars": 5}, headers=web_auth)
            ).status_code == 200

            r_mobile = await client.post(
                "/v1/auth/login",
                json={"username": username, "password": password, "device_name": "mobile-e2e"},
            )
            assert r_mobile.status_code == 200
            mobile_bearer = r_mobile.json()["token"]
            mobile_auth = {"Authorization": f"Bearer {mobile_bearer}"}
            r_favs = await client.get("/v1/favorites", headers=mobile_auth)
            assert r_favs.status_code == 200
            assert DUALITY_ID in json.dumps(r_favs.json())

            # /admin has no regression.
            r_admin = await client.get("/admin", follow_redirects=False)
            assert r_admin.status_code in (200, 307), r_admin.status_code

            # Logout invalidates web media cookie immediately.
            r_logout = await client.post("/v1/auth/logout", headers=web_auth)
            assert r_logout.status_code == 200
            conn = await asyncpg.connect(postgres_url)
            try:
                cnt = int(
                    await conn.fetchval(
                        "SELECT count(*) FROM web_media_tickets WHERE ticket_hash = $1",
                        token_hash(ticket),
                    )
                )
            finally:
                await conn.close()
            assert cnt == 0
            assert (await client.get(f"/v1/stream/{stream_token}", headers=cookie_same_origin)).status_code == 401

            # Device revoke invalidates a second device's media cookie immediately.
            r_d2 = await client.post(
                "/v1/auth/login",
                json={"username": username, "password": password, "device_name": "web-revoke-target"},
            )
            assert r_d2.status_code == 200
            d2_bearer = r_d2.json()["token"]
            d2_auth = {"Authorization": f"Bearer {d2_bearer}"}
            d2_ticket = _cookie_ticket((await client.post("/v1/auth/media-cookie", headers=d2_auth)).headers["set-cookie"])
            d2_stream = (await client.post("/v1/playback", json={"track_id": DUALITY_ID}, headers=d2_auth)).json()["token"]
            devices = (await client.get("/v1/auth/devices", headers=mobile_auth)).json()
            d2_id = next(d["id"] for d in devices if d["device_name"] == "web-revoke-target")
            assert (await client.delete(f"/v1/auth/devices/{d2_id}", headers=mobile_auth)).status_code == 200
            r_d2_after = await client.get(
                f"/v1/stream/{d2_stream}",
                headers={"Cookie": f"{MEDIA_COOKIE_NAME}={d2_ticket}", "Sec-Fetch-Site": "same-origin"},
            )
            assert r_d2_after.status_code == 401
            # Leave no active device token behind for subsequent tests sharing this database.
            assert (await client.post("/v1/auth/logout", headers=mobile_auth)).status_code == 200


@pytest.mark.real_auth
async def test_wave3c_web_player_live_e2e(postgres_url: str) -> None:
    await apply(postgres_url)
    conn = await asyncpg.connect(postgres_url)
    try:
        await conn.execute("TRUNCATE users CASCADE")
    finally:
        await conn.close()

    with folder_extension() as extensions:
        app = create_app(
            database_url=postgres_url,
            catalog=CATALOG,
            api_key=API_KEY,
            extensions=extensions,
        )
        async with _client(app) as client:
            r_head_redir = await client.head("/app", follow_redirects=False)
            assert r_head_redir.status_code == 307
            assert r_head_redir.headers["location"] == "/app/"

            r_head_index = await client.head("/app/", follow_redirects=False)
            assert r_head_index.status_code == 200
            assert r_head_index.headers["content-security-policy"] == EXPECTED_CSP
            assert r_head_index.headers["x-frame-options"] == "DENY"

            _, _, parent_bearer = await _create_and_login(client, postgres_url, "w3c-web")
            r_session = await client.post(
                "/v1/auth/web-session",
                headers={"Authorization": f"Bearer {parent_bearer}"},
            )
            assert r_session.status_code == 200, r_session.text
            refresh_cookie = _named_cookie(
                r_session.headers.get_list("set-cookie"), WEB_REFRESH_COOKIE_NAME
            )
            refresh_headers = {
                "X-Requested-With": "Apertono-Web",
                "Sec-Fetch-Site": "same-origin",
                "Cookie": f"{WEB_REFRESH_COOKIE_NAME}={refresh_cookie}",
            }

            r_refresh = await client.post("/v1/auth/web-refresh", headers=refresh_headers)
            assert r_refresh.status_code == 200, r_refresh.text
            web_access_token = str(r_refresh.json()["token"])
            web_auth = {"Authorization": f"Bearer {web_access_token}"}

            r_hist = await client.post(
                "/v1/history",
                json={"track_id": DUALITY_ID, "listened_ms": 45_000},
                headers=web_auth,
            )
            assert r_hist.status_code == 200, r_hist.text
            assert r_hist.json()["recorded"] is True

            assert (
                await client.post("/v1/favorites", json={"track_id": DUALITY_ID}, headers=web_auth)
            ).status_code == 200
            r_favs = await client.get(
                "/v1/favorites",
                params={"exclude_disliked": "true", "sort": "title_asc"},
                headers=web_auth,
            )
            assert r_favs.status_code == 200, r_favs.text
            assert DUALITY_ID in json.dumps(r_favs.json())

            r_pl = await client.post("/v1/playlists", json={"name": "Wave3C Mix"}, headers=web_auth)
            assert r_pl.status_code == 201, r_pl.text
            playlist_id = str(r_pl.json()["id"])
            assert (
                await client.post(
                    f"/v1/playlists/{playlist_id}/tracks",
                    json={"track_id": DUALITY_ID},
                    headers=web_auth,
                )
            ).status_code == 200

            r_m3u = await client.get(
                f"/v1/playlists/{playlist_id}/export",
                params={"format": "m3u"},
                headers=web_auth,
            )
            assert r_m3u.status_code == 200, r_m3u.text
            assert r_m3u.headers["content-type"] == "audio/x-mpegurl; charset=utf-8"
            assert f"apertonodo:track:{DUALITY_ID}" in r_m3u.text

            r_xspf = await client.get(
                f"/v1/playlists/{playlist_id}/export",
                params={"format": "xspf"},
                headers=web_auth,
            )
            assert r_xspf.status_code == 200, r_xspf.text
            assert r_xspf.headers["content-type"] == "application/xspf+xml; charset=utf-8"
            assert "<playlist" in r_xspf.text

            # Logical device count remains 1 across web-session + web-refresh.
            r_state = await client.get("/v1/admin/state", headers={"x-apertonodo-key": API_KEY})
            assert r_state.status_code == 200, r_state.text
            assert r_state.json()["devices"] == 1

            # Non-admin user cannot inspect storage health.
            assert (await client.get("/v1/admin/storage/health", headers=web_auth)).status_code == 403

            # Logout invalidates the refresh session immediately.
            r_logout = await client.post(
                "/v1/auth/logout",
                headers={**web_auth, "Cookie": f"{WEB_REFRESH_COOKIE_NAME}={refresh_cookie}"},
            )
            assert r_logout.status_code == 200, r_logout.text
            assert (await client.post("/v1/auth/web-refresh", headers=refresh_headers)).status_code == 401

            _, _, admin_bearer = await _create_and_login(
                client, postgres_url, "w3c-admin", is_admin=True
            )
            admin_auth = {"Authorization": f"Bearer {admin_bearer}"}
            r_health = await client.get("/v1/admin/storage/health", headers=admin_auth)
            assert r_health.status_code == 200, r_health.text
            health = r_health.json()
            for key in (
                "status",
                "low_threshold_bytes",
                "critical_threshold_bytes",
                "cache_no_space_count",
            ):
                assert key in health, f"missing key {key!r} in {health!r}"
            assert (await client.post("/v1/auth/logout", headers=admin_auth)).status_code == 200
