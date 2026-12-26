"""W3B-04A: auth.js, catalog.js, and catalog.css unit and static hygiene tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"
CORE_WORDS = ROOT / "scripts" / "core_words.py"
JS_FILES = ("auth.js", "catalog.js")
CSS_FILE = "catalog.css"

FORBIDDEN_TEXT = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
    "localStorage",
    "sessionStorage",
    "document.cookie",
    "indexedDB",
    "console.",
    "javascript:",
)

RAW_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
TRANSLATE_KEY_RE = re.compile(r"""(?:translate\(\s*ctx\s*,|\bt\()\s*["']([a-zA-Z0-9_]+)["']""")
TERNARY_TRANSLATE_RE = re.compile(
    r"""(?:translate\(\s*ctx\s*,|\bt\()\s*[^,)]*\?\s*["']([a-zA-Z0-9_]+)["']\s*:\s*["']([a-zA-Z0-9_]+)["']"""
)
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")

NODE_UNIT_TEST = r"""
import assert from "node:assert/strict";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import path from "node:path";

const webDir = process.env.WEB_DIR;
const load = (name) => import(pathToFileURL(path.join(webDir, name)).href);

class FakeNode {
  constructor(tag, nodeType = 1) {
    this.tagName = tag;
    this.nodeType = nodeType;
    this.className = "";
    this._text = "";
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.attrs = new Map();
    this.dataset = {};
    this.listeners = new Map();
    this.children = [];
  }
  get textContent() {
    if (this._text) return this._text;
    return this.children.map((c) => c.textContent || "").join("");
  }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  setAttribute(k, v) {
    this.attrs.set(k, String(v));
    if (k === "value") this.value = String(v);
    if (k === "disabled") this.disabled = true;
    if (k === "hidden") this.hidden = true;
  }
  getAttribute(k) { return this.attrs.get(k); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatch(type, ev = { preventDefault() {} }) {
    for (const fn of this.listeners.get(type) || []) fn(ev);
  }
  append(...items) {
    for (const it of items) this.children.push(it);
  }
  replaceChildren(...items) {
    this._text = "";
    this.children = [...items];
  }
}

globalThis.Node = FakeNode;
globalThis.document = {
  documentElement: { lang: "en" },
  createElement: (tag) => new FakeNode(tag.toUpperCase(), 1),
  createTextNode: (text) => {
    const n = new FakeNode("#text", 3);
    n._text = String(text);
    return n;
  },
};

function findAll(root, pred, out = []) {
  if (!root || typeof root !== "object") return out;
  if (pred(root)) out.push(root);
  for (const ch of root.children || []) findAll(ch, pred, out);
  return out;
}

function findOne(root, pred) {
  return findAll(root, pred)[0] || null;
}

const hasClass = (node, cls) => String(node.className || "").split(/\s+/).includes(cls);
const flush = () => new Promise((r) => setTimeout(r, 0));
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

test("auth.js login, double-click guard, claim mode, 429/503 alerts, and dispose", async () => {
  const { mountAuthView } = await load("auth.js");
  const { setLang } = await load("i18n.js");
  setLang("en");

  const root = new FakeNode("DIV");
  const calls = [];
  let authed = 0;
  let releaseLogin;

  const ctx = {
    api: {
      login: (u, p, d) => {
        calls.push({ kind: "login", u, p, d });
        return new Promise((resolve) => { releaseLogin = resolve; });
      },
      claim: async (u, c, p, d) => {
        calls.push({ kind: "claim", u, c, p, d });
        return { token: "tok-claim" };
      },
    },
    onAuthenticated: () => { authed += 1; },
  };

  const view = mountAuthView(root, ctx);
  const userInput = findOne(root, (n) => n.getAttribute("autocomplete") === "username");
  const pwInput = findOne(root, (n) => n.getAttribute("autocomplete") === "current-password");
  const deviceInput = findOne(root, (n) => n.getAttribute("name") === "device_name");
  const form = findOne(root, (n) => n.tagName === "FORM");

  assert.ok(userInput && pwInput && deviceInput && form);
  assert.equal(deviceInput.value, "Apertono Web");

  userInput.value = "alice";
  pwInput.value = "secret1234";
  form.dispatch("submit");
  form.dispatch("submit");
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0], { kind: "login", u: "alice", p: "secret1234", d: "Apertono Web" });
  releaseLogin({ token: "tok-1" });
  await flush();
  assert.equal(authed, 1);

  // Switch to claim tab
  const claimTab = findOne(root, (n) => n.getAttribute("role") === "tab" && n.getAttribute("aria-selected") === "false");
  assert.ok(claimTab);
  claimTab.dispatch("click");
  const newPw = findOne(root, (n) => n.getAttribute("autocomplete") === "new-password");
  const codeInput = findOne(root, (n) => n.getAttribute("name") === "code");
  const claimUser = findOne(root, (n) => n.getAttribute("autocomplete") === "username");
  const claimForm = findOne(root, (n) => n.tagName === "FORM");
  assert.ok(newPw && codeInput && claimUser && claimForm);

  claimUser.value = "bob";
  codeInput.value = "INV-1";
  newPw.value = "newpass123";
  claimForm.dispatch("submit");
  await flush();
  assert.deepEqual(calls[1], { kind: "claim", u: "bob", c: "INV-1", p: "newpass123", d: "Apertono Web" });
  assert.equal(authed, 2);

  // 429 with Retry-After and 503 alerts
  const errRoot = new FakeNode("DIV");
  let nextErr = { status: 429, retryAfter: 12 };
  const errView = mountAuthView(errRoot, {
    api: { login: async () => { throw nextErr; }, claim: async () => { throw nextErr; } },
    onAuthenticated: () => { authed += 1; },
  });
  findOne(errRoot, (n) => n.getAttribute("name") === "username").value = "alice";
  findOne(errRoot, (n) => n.getAttribute("name") === "password").value = "pw";
  findOne(errRoot, (n) => n.tagName === "FORM").dispatch("submit");
  await flush();
  const alertEl = findOne(errRoot, (n) => n.getAttribute("role") === "alert");
  assert.equal(alertEl.hidden, false);
  assert.match(alertEl.textContent, /12/);

  nextErr = { status: 503 };
  findOne(errRoot, (n) => n.tagName === "FORM").dispatch("submit");
  await flush();
  assert.equal(alertEl.hidden, false);
  assert.match(alertEl.textContent, /unavailable/i);
  errView.dispose();

  // Dispose prevents late onAuthenticated
  let lateFinish;
  let lateAuthed = 0;
  const dispRoot = new FakeNode("DIV");
  const dispView = mountAuthView(dispRoot, {
    api: { login: () => new Promise((r) => { lateFinish = r; }) },
    onAuthenticated: () => { lateAuthed += 1; },
  });
  findOne(dispRoot, (n) => n.getAttribute("name") === "username").value = "u";
  findOne(dispRoot, (n) => n.getAttribute("name") === "password").value = "p";
  findOne(dispRoot, (n) => n.tagName === "FORM").dispatch("submit");
  dispView.dispose();
  lateFinish({ token: "late" });
  await flush();
  assert.equal(lateAuthed, 0);

  // Switching login -> claim ignores stale 401 from login request
  let rejectLogin;
  const swRoot = new FakeNode("DIV");
  const swView = mountAuthView(swRoot, {
    api: {
      login: () => new Promise((_, rej) => { rejectLogin = rej; }),
      claim: async () => ({ token: "[SECRET]" }),
    },
    onAuthenticated: () => { lateAuthed += 1; },
  });
  findOne(swRoot, (n) => n.getAttribute("name") === "username").value = "alice";
  findOne(swRoot, (n) => n.getAttribute("name") === "password").value = "badpw";
  findOne(swRoot, (n) => n.tagName === "FORM").dispatch("submit");
  const swClaimTab = findOne(swRoot, (n) => n.getAttribute("role") === "tab" && n.getAttribute("aria-selected") === "false");
  swClaimTab.dispatch("click");
  rejectLogin({ status: 401 });
  await flush();
  const swAlert = findOne(swRoot, (n) => n.getAttribute("role") === "alert");
  assert.equal(swAlert.hidden, true);
  assert.equal(swAlert.textContent, "");
  swView.dispose();

  // Switching login -> claim before successful login still notifies onAuthenticated
  let resolveLogin;
  let swAuthed = 0;
  const swOkRoot = new FakeNode("DIV");
  const swOkView = mountAuthView(swOkRoot, {
    api: {
      login: () => new Promise((res) => { resolveLogin = res; }),
      claim: async () => ({ token: "claim-ok" }),
    },
    onAuthenticated: () => { swAuthed += 1; },
  });
  findOne(swOkRoot, (n) => n.getAttribute("name") === "username").value = "alice";
  findOne(swOkRoot, (n) => n.getAttribute("name") === "password").value = "goodpw";
  findOne(swOkRoot, (n) => n.tagName === "FORM").dispatch("submit");
  const swOkClaimTab = findOne(swOkRoot, (n) => n.getAttribute("role") === "tab" && n.getAttribute("aria-selected") === "false");
  swOkClaimTab.dispatch("click");
  resolveLogin({ token: "ok" });
  await flush();
  assert.equal(swAuthed, 1);
  swOkView.dispose();
  view.dispose();
});

test("catalog.js mountHomeView genres, letter exclusivity, and artist navigation", async () => {
  const { mountHomeView } = await load("catalog.js");
  const root = new FakeNode("DIV");
  const artistCalls = [];
  const navCalls = [];

  const view = mountHomeView(root, {
    api: {
      getGenres: async () => ({ genres: [{ slug: "rock", name: "Rock", count: 12 }] }),
      getArtists: async (params) => {
        artistCalls.push(params);
        return { artists: [{ id: "a1", name: "Metric", photo: "p1" }], total: 1 };
      },
    },
    navigate: (route, params) => navCalls.push({ route, params }),
  });
  await flush();

  const rockBtn = findOne(root, (n) => n.dataset && n.dataset.genre === "rock");
  assert.ok(rockBtn);
  rockBtn.dispatch("click");
  await flush();
  assert.equal(artistCalls.at(-1).genre, "rock");
  assert.equal(artistCalls.at(-1).letter, undefined);

  const chipB = findOne(root, (n) => n.dataset && n.dataset.letter === "B");
  assert.ok(chipB);
  chipB.dispatch("click");
  await flush();
  assert.equal(artistCalls.at(-1).letter, "B");
  assert.equal(artistCalls.at(-1).genre, undefined);

  const artistCard = findOne(root, (n) => hasClass(n, "artist-card"));
  assert.ok(artistCard);
  artistCard.dispatch("click");
  assert.equal(navCalls[0].route, "artist");
  assert.equal(navCalls[0].params.name, "Metric");

  view.dispose();
  assert.equal(root.children.length, 0);
});

test("catalog.js mountSearchView debounce, suggestions, unavailable tracks, and actions", async () => {
  const { mountSearchView } = await load("catalog.js");
  const root = new FakeNode("DIV");
  const searchCalls = [];
  const suggestCalls = [];
  const played = [];
  const queued = [];
  const favs = [];
  const navs = [];

  const view = mountSearchView(root, {
    api: {
      suggest: async (q) => {
        suggestCalls.push(q);
        return { suggestions: ["Miles Davis"] };
      },
      search: async (q) => {
        searchCalls.push(q);
        return {
          artists: [{ id: "art1", name: "Miles Davis" }],
          tracks: [
            { id: "t1", title: "So What", artist: "Miles Davis", album_id: "alb1", album: "Kind of Blue", duration_ms: 562000, playable: true },
            { id: "t2", title: "Blocked", artist: "Miles Davis", duration_ms: 120000, playable: false },
          ],
        };
      },
      favoritesContains: async () => ({ favorites: [] }),
      addFavorite: async (id) => { favs.push(["add", id]); },
      removeFavorite: async (id) => { favs.push(["rm", id]); },
    },
    player: {
      playQueue: (items, idx) => played.push({ items, idx }),
      enqueue: (item) => queued.push(item),
    },
    navigate: (route, params) => navs.push({ route, params }),
  });

  const input = findOne(root, (n) => hasClass(n, "search-field"));
  input.value = "mi";
  input.dispatch("input");
  await wait(120);
  assert.equal(searchCalls.length, 0);
  assert.equal(suggestCalls.length, 0);
  input.value = "miles";
  input.dispatch("input");
  await wait(180);
  // Still inside the 250ms debounce window after the latest input event
  assert.equal(searchCalls.length, 0);
  assert.equal(suggestCalls.length, 0);

  await wait(120);
  assert.deepEqual(suggestCalls, ["miles"]);
  assert.deepEqual(searchCalls, ["miles"]);

  const suggestion = findOne(root, (n) => hasClass(n, "suggestion-item"));
  assert.ok(suggestion);
  assert.equal(suggestion.textContent, "Miles Davis");

  const rows = findAll(root, (n) => hasClass(n, "track-row"));
  assert.equal(rows.length, 2);
  assert.equal(hasClass(rows[0], "is-unavailable"), false);
  assert.equal(hasClass(rows[1], "is-unavailable"), true);

  const row1Btns = findAll(rows[0], (n) => n.tagName === "BUTTON");
  const playBtn = row1Btns.find((b) => b.getAttribute("aria-label") === "Play track");
  const enqBtn = row1Btns.find((b) => b.getAttribute("aria-label") === "Add to queue");
  const favBtn = row1Btns.find((b) => hasClass(b, "track-fav-btn"));
  playBtn.dispatch("click");
  enqBtn.dispatch("click");
  favBtn.dispatch("click");
  await flush();

  assert.equal(played.length, 1);
  assert.equal(played[0].items.length, 1); // unplayable skipped from queue
  assert.equal(played[0].items[0].id, "t1");
  assert.equal(queued[0].id, "t1");
  assert.deepEqual(favs, [["add", "t1"]]);

  const row2Play = findAll(rows[1], (n) => n.tagName === "BUTTON" && hasClass(n, "btn-primary"))[0];
  assert.equal(row2Play.disabled, true);

  const albumLink = findOne(rows[0], (n) => hasClass(n, "track-meta-link") && n.textContent === "Kind of Blue");
  albumLink.dispatch("click");
  assert.deepEqual(navs[0], { route: "album", params: { albumId: "alb1" } });

  // Dispose cancels pending debounce
  input.value = "after";
  input.dispatch("input");
  view.dispose();
  await wait(300);
  assert.deepEqual(searchCalls, ["miles"]);

  // Clearing input while search/suggest are in flight drops stale responses
  let resolveStaleSuggest;
  let resolveStaleSearch;
  let suggestSignal;
  let searchSignal;
  const raceSearchRoot = new FakeNode("DIV");
  const raceSearchView = mountSearchView(raceSearchRoot, {
    api: {
      suggest: (_q, opts) => {
        suggestSignal = opts && opts.signal;
        return new Promise((r) => { resolveStaleSuggest = r; });
      },
      search: (_q, _limit, opts) => {
        searchSignal = opts && opts.signal;
        return new Promise((r) => { resolveStaleSearch = r; });
      },
    },
  });
  const raceInput = findOne(raceSearchRoot, (n) => hasClass(n, "search-field"));
  raceInput.value = "miles";
  raceInput.dispatch("input");
  await wait(290);
  assert.ok(resolveStaleSuggest && resolveStaleSearch);
  raceInput.value = "";
  raceInput.dispatch("input");
  assert.equal(suggestSignal.aborted, true);
  assert.equal(searchSignal.aborted, true);
  resolveStaleSuggest({ suggestions: ["Miles Davis"] });
  resolveStaleSearch({
    artists: [{ id: "art1", name: "Miles Davis" }],
    tracks: [{ id: "t1", title: "So What", artist: "Miles Davis", duration_ms: 562000, playable: true }],
  });
  await flush();
  const staleSuggestBox = findOne(raceSearchRoot, (n) => hasClass(n, "search-suggestions"));
  const staleResultsBox = findOne(raceSearchRoot, (n) => hasClass(n, "search-results"));
  assert.equal(staleSuggestBox.hidden, true);
  assert.equal(staleSuggestBox.children.length, 0);
  assert.equal(staleResultsBox.children.length, 0);
  raceSearchView.dispose();
});

test("catalog.js mountArtistView and mountAlbumView queue launch and dispose race safety", async () => {
  const { mountArtistView, mountAlbumView } = await load("catalog.js");

  const playedArtist = [];
  const artistRoot = new FakeNode("DIV");
  const artistView = mountArtistView(artistRoot, {
    api: {
      getArtist: async () => ({
        artist: { id: "11111111-1111-1111-1111-111111111111", name: "Portishead", photo: "ph1" },
        top_tracks: [
          { id: "tr1", title: "Roads", duration_ms: 302000, playable: true },
          { id: "tr2", title: "Glory Box", duration_ms: 306000, playable: false },
        ],
        albums: [{ id: "alb-dummy", title: "Dummy", year: 1994, playable: true }],
      }),
    },
    player: { playQueue: (items, idx) => playedArtist.push({ items, idx }) },
    navigate: () => {},
  }, { name: "Portishead" });
  await flush();

  const photo = findOne(artistRoot, (n) => hasClass(n, "artist-hero-photo"));
  assert.equal(photo.getAttribute("src"), "/v1/photos/11111111-1111-1111-1111-111111111111");
  const playAllBtn = findOne(artistRoot, (n) => hasClass(n, "artist-play-btn"));
  playAllBtn.dispatch("click");
  assert.equal(playedArtist.length, 1);
  assert.equal(playedArtist[0].items.length, 1);
  assert.equal(playedArtist[0].items[0].id, "tr1");
  artistView.dispose();

  // Album view
  const playedAlbum = [];
  const albumRoot = new FakeNode("DIV");
  const albumView = mountAlbumView(albumRoot, {
    api: {
      getAlbum: async (id) => ({
        album: {
          id,
          title: "Dummy",
          artist: "Portishead",
          year: 1994,
          tracks: [
            { id: "t1", position: 1, title: "Mysterons", duration_ms: 302000, playable: true },
            { id: "t2", position: 2, title: "Sour Times", duration_ms: 251000, playable: true },
          ],
        },
      }),
    },
    player: { playQueue: (items, idx) => playedAlbum.push({ items, idx }) },
    navigate: () => {},
  }, { albumId: "alb-dummy" });
  await flush();

  const cover = findOne(albumRoot, (n) => hasClass(n, "cover-album"));
  assert.equal(cover.getAttribute("src"), "/v1/covers/alb-dummy");
  const monoTimes = findAll(albumRoot, (n) => hasClass(n, "mono-time"));
  assert.ok(monoTimes.some((n) => n.textContent === "5:02"));
  assert.ok(monoTimes.some((n) => n.textContent === "4:11"));

  const playAlbumBtn = findOne(albumRoot, (n) => hasClass(n, "album-play-btn"));
  playAlbumBtn.dispatch("click");
  assert.equal(playedAlbum.length, 1);
  assert.equal(playedAlbum[0].idx, 0);
  assert.deepEqual(playedAlbum[0].items.map((t) => t.id), ["t1", "t2"]);
  albumView.dispose();

  // Race guard on dispose
  let resolveSlow;
  let slowSignal;
  const raceRoot = new FakeNode("DIV");
  const raceView = mountAlbumView(raceRoot, {
    api: {
      getAlbum: (_id, opts) => {
        slowSignal = opts && opts.signal;
        return new Promise((r) => { resolveSlow = r; });
      },
    },
  }, { albumId: "slow" });
  const detachedContent = findOne(raceRoot, (n) => hasClass(n, "album-view"));
  const detachedStatus = findOne(raceRoot, (n) => hasClass(n, "note"));
  raceView.dispose();
  assert.equal(slowSignal.aborted, true);
  resolveSlow({
    album: {
      id: "slow",
      title: "Late",
      tracks: [{ id: "late1", title: "Late Track", duration_ms: 1000, playable: true }],
    },
  });
  await flush();
  assert.equal(raceRoot.children.length, 0);
  assert.equal(detachedContent.children.length, 0);
  assert.equal(detachedStatus.hidden, false);
});
"""


def _run_node(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    assert node is not None, "node runtime is required for web module tests"
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    return subprocess.run([node, *args], capture_output=True, text=True, check=False, env=merged_env)


def _dump_i18n_strings() -> dict[str, dict[str, str]]:
    script = (
        f"import {{ STRINGS }} from {json.dumps((WEB_DIR / 'i18n.js').as_uri())}; "
        "process.stdout.write(JSON.stringify(STRINGS));"
    )
    proc = _run_node(["--input-type=module", "-e", script])
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_modules_pass_node_check() -> None:
    for name in JS_FILES:
        proc = _run_node(["--check", str(WEB_DIR / name)])
        assert proc.returncode == 0, f"node --check failed for {name}: {proc.stderr}"


def test_node_unit_tests_pass() -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".test.mjs", delete=False, encoding="utf-8") as tmp:
        tmp.write(NODE_UNIT_TEST)
        tmp_path = Path(tmp.name)
    try:
        proc = _run_node(["--test", str(tmp_path)], env={"WEB_DIR": str(WEB_DIR)})
        assert proc.returncode == 0, f"node --test failed:\n{proc.stdout}\n{proc.stderr}"
    finally:
        tmp_path.unlink(missing_ok=True)


def test_static_hygiene_css_tokens_and_i18n_keys() -> None:
    strings = _dump_i18n_strings()
    known_keys = set(strings["en"].keys()) & set(strings["ru"].keys())

    for name in JS_FILES:
        text = (WEB_DIR / name).read_text(encoding="utf-8")
        assert "flowtune" not in text.lower(), name
        for token in FORBIDDEN_TEXT:
            assert token not in text, f"{token} found in {name}"
        assert CYRILLIC_RE.search(text) is None, f"raw Cyrillic found in {name}"
        assert re.findall(r"(?:https?:)?//[A-Za-z0-9]", text) == [], name

        keys = set(TRANSLATE_KEY_RE.findall(text))
        for k1, k2 in TERNARY_TRANSLATE_RE.findall(text):
            keys.add(k1)
            keys.add(k2)
        assert keys, f"expected i18n keys in {name}"
        missing = sorted(keys - known_keys)
        assert not missing, f"missing i18n keys in {name}: {missing}"

    css_text = (WEB_DIR / CSS_FILE).read_text(encoding="utf-8")
    assert RAW_HEX_RE.findall(css_text) == [], f"raw hex found in {CSS_FILE}"
    assert "opacity: 0.38" in css_text, "unavailable track opacity missing in catalog.css"
    assert ".track-row.is-unavailable" in css_text
    btn_link_match = re.search(r"\.btn-link\s*\{([^}]*)\}", css_text)
    assert btn_link_match is not None, ".btn-link rule missing in catalog.css"
    btn_link_body = btn_link_match.group(1)
    assert "min-width: 48px" in btn_link_body, ".btn-link must have >= 48px min-width"
    assert "min-height: 48px" in btn_link_body, ".btn-link must have >= 48px min-height"

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_web = Path(tmp_dir) / "server" / "app" / "data" / "web"
        tmp_web.mkdir(parents=True)
        for name in (*JS_FILES, CSS_FILE):
            (tmp_web / name).write_text((WEB_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
        cw = subprocess.run(
            [sys.executable, str(CORE_WORDS), "--root", tmp_dir, "--strict"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert cw.returncode == 0, f"core_words failed:\n{cw.stdout}\n{cw.stderr}"
