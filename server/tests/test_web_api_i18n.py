"""W3B-03A: dom.js, i18n.js, and api.js syntax, unit tests, static hygiene, and route parity."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"
CORE_WORDS = ROOT / "scripts" / "core_words.py"
TARGET_FILES = ("dom.js", "i18n.js", "api.js")
KEY = secrets.token_urlsafe(32)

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

CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
API_PATH_RE = re.compile(r"""request\(\s*["'](GET|POST|PUT|PATCH|DELETE)["']\s*,\s*[`"'](/v1/[^`"']*)""")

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
    this.textContent = "";
    this.attrs = new Map();
    this.dataset = {};
    this.listeners = new Map();
    this.children = [];
    this.disabled = false;
  }
  setAttribute(k, v) { this.attrs.set(k, v); }
  getAttribute(k) { return this.attrs.get(k); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatch(type, ev = {}) {
    for (const fn of this.listeners.get(type) || []) fn(ev);
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = [...items]; }
}

globalThis.Node = FakeNode;
globalThis.document = {
  documentElement: { lang: "en" },
  visibilityState: "visible",
  _listeners: new Map(),
  createElement: (tag) => new FakeNode(tag.toUpperCase(), 1),
  createTextNode: (text) => {
    const n = new FakeNode("#text", 3);
    n.textContent = String(text);
    return n;
  },
  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, new Set());
    this._listeners.get(type).add(fn);
  },
  removeEventListener(type, fn) {
    this._listeners.get(type)?.delete(fn);
  },
  emit(type) {
    for (const fn of this._listeners.get(type) || []) fn();
  },
};

class FakeBroadcastChannel {
  static instances = [];
  constructor(name) {
    this.name = name;
    this.posted = [];
    this.closed = false;
    this.listeners = new Set();
    FakeBroadcastChannel.instances.push(this);
  }
  addEventListener(type, fn) {
    if (type === "message") this.listeners.add(fn);
  }
  removeEventListener(type, fn) {
    if (type === "message") this.listeners.delete(fn);
  }
  postMessage(data) {
    this.posted.push(data);
    for (const other of FakeBroadcastChannel.instances) {
      if (other !== this && !other.closed && other.name === this.name) {
        for (const fn of other.listeners) fn({ data });
      }
    }
  }
  close() {
    this.closed = true;
    this.listeners.clear();
  }
  static reset() {
    FakeBroadcastChannel.instances = [];
  }
}
globalThis.BroadcastChannel = FakeBroadcastChannel;

function makeResp(status, body = null, headers = {}) {
  const map = new Map(
    Object.entries(headers).map(([k, v]) => [k.toLowerCase(), String(v)]),
  );
  if (body !== null && !map.has("content-type")) {
    map.set("content-type", "application/json");
  }
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => map.get(String(k).toLowerCase()) ?? null },
    json: async () => body,
  };
}

test("dom.js helpers: el, clear, fmtTime, once, coverImg", async () => {
  const { el, clear, fmtTime, once, coverImg } = await load("dom.js");

  assert.equal(fmtTime(0), "0:00");
  assert.equal(fmtTime(-5), "0:00");
  assert.equal(fmtTime(NaN), "0:00");
  assert.equal(fmtTime(Infinity), "0:00");
  assert.equal(fmtTime(9.9), "0:09");
  assert.equal(fmtTime(125), "2:05");
  assert.equal(fmtTime(3661), "1:01:01");

  let clicks = 0;
  const btn = el(
    "button",
    {
      class: "btn",
      style: "color:red",
      onClick: () => { clicks += 1; },
      onInvalid: "alert(1)",
      dataset: { id: 42 },
      disabled: false,
      "aria-label": "Play",
    },
    ["Go", null, false],
  );
  assert.equal(btn.className, "btn");
  assert.equal(btn.getAttribute("style"), undefined);
  assert.equal(btn.getAttribute("onInvalid"), undefined);
  assert.equal(btn.getAttribute("onClick"), undefined);
  assert.equal(btn.getAttribute("aria-label"), "Play");
  assert.equal(btn.dataset.id, "42");
  assert.equal(btn.children.length, 1);
  assert.equal(btn.children[0].textContent, "Go");
  btn.dispatch("click");
  assert.equal(clicks, 1);

  clear(btn);
  assert.equal(btn.children.length, 0);

  let release;
  let calls = 0;
  const guardedBtn = el("button", null, "Save");
  const wrapped = once(guardedBtn, () => {
    calls += 1;
    return new Promise((resolve) => { release = resolve; });
  });
  const p1 = wrapped();
  const p2 = wrapped();
  assert.equal(guardedBtn.disabled, true);
  assert.equal(calls, 1);
  release("done");
  assert.equal(await p1, "done");
  assert.equal(await p2, undefined);
  assert.equal(guardedBtn.disabled, false);

  const img = coverImg("/v1/covers/abc", "Album");
  assert.equal(img.tagName, "IMG");
  assert.equal(img.getAttribute("src"), "/v1/covers/abc");
  const httpsImg = coverImg("https://cdn.example/cover.jpg", "Remote");
  assert.equal(httpsImg.tagName, "IMG");
  assert.equal(httpsImg.getAttribute("src"), "https://cdn.example/cover.jpg");
  const blobImg = coverImg("blob:local/1", "Cover");
  assert.equal(blobImg.tagName, "IMG");
  const dataImg = coverImg("data:image/png;base64,AAAA", "Inline");
  assert.equal(dataImg.tagName, "IMG");
  const fbEmpty = coverImg(null, "nocturne");
  assert.equal(fbEmpty.tagName, "DIV");
  assert.equal(fbEmpty.children[0].textContent, "N");
  for (const bad of ["//evil.example/x.png", "http://insecure.example/x.png", "javascript:alert(1)", "https://"]) {
    const fb = coverImg(bad, "Bad");
    assert.equal(fb.tagName, "DIV", `expected fallback for ${bad}`);
  }
});

test("i18n.js RU/EN detection, switching, interpolation, and listener", async () => {
  const { STRINGS, getLang, setLang, t, onLangChange } = await load("i18n.js");
  assert.deepEqual(Object.keys(STRINGS.en).sort(), Object.keys(STRINGS.ru).sort());

  const seen = [];
  const off = onLangChange((lang) => seen.push(lang));
  setLang("ru");
  assert.equal(getLang(), "ru");
  assert.equal(globalThis.document.documentElement.lang, "ru");
  assert.equal(t("navHome"), STRINGS.ru.navHome);
  assert.equal(t("errorRateLimitedSeconds", { seconds: 15 }), "Слишком много запросов. Повторите через 15 с.");
  setLang("en");
  assert.equal(getLang(), "en");
  assert.equal(t("navHome"), STRINGS.en.navHome);
  assert.equal(t("errorRateLimitedSeconds", { seconds: 15 }), "Too many requests. Retry in 15 s.");
  assert.equal(t("missingKeyFallback"), "missingKeyFallback");
  assert.deepEqual(seen, ["ru", "en"]);
  off();
  setLang("ru");
  assert.deepEqual(seen, ["ru", "en"]);
  setLang("en");
});

test("api.js login -> media-cookie, credentials policy, errors, logout, and multi-tab sync", async () => {
  FakeBroadcastChannel.reset();
  const { ApiError, createApiClient } = await load("api.js");
  const calls = [];
  const handlers = new Map();

  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    const key = `${init.method} ${String(url).split("?")[0]}`;
    const fn = handlers.get(key);
    if (fn) return fn(url, init);
    return makeResp(200, { ok: true });
  };

  let unauthA = 0;
  let unauthB = 0;
  const acctA = [];
  const acctB = [];

  const tabA = createApiClient({
    onUnauthorized: () => { unauthA += 1; },
    onAccountChanged: (u) => { acctA.push(u); },
  });
  const tabB = createApiClient({
    onUnauthorized: () => { unauthB += 1; },
    onAccountChanged: (u) => { acctB.push(u); },
  });

  // 1. Login triggers POST /v1/auth/login (omit) -> POST /v1/auth/web-session (same-origin) -> POST /v1/auth/media-cookie (same-origin)
  handlers.set("POST /v1/auth/login", () =>
    makeResp(200, { token: "tok-1", user: { id: "u1", username: "alice", is_admin: false } }),
  );
  handlers.set("POST /v1/auth/web-session", () =>
    makeResp(200, { status: "ok", expires_in: 3600 }),
  );
  handlers.set("POST /v1/auth/media-cookie", () =>
    makeResp(200, { status: "ok", expires_in: 1800 }),
  );
  await tabA.login("alice", "pw123456", "Browser");
  assert.equal(tabA.isAuthenticated(), true);
  assert.equal(tabA.getToken(), "tok-1");
  assert.equal(calls[0].url, "/v1/auth/login");
  assert.equal(calls[0].init.credentials, "omit");
  assert.equal(calls[0].init.headers.Authorization, undefined);
  assert.equal(calls[1].url, "/v1/auth/web-session");
  assert.equal(calls[1].init.credentials, "same-origin");
  assert.equal(calls[1].init.headers.Authorization, "Bearer tok-1");
  assert.equal(calls[2].url, "/v1/auth/media-cookie");
  assert.equal(calls[2].init.credentials, "same-origin");
  assert.equal(calls[2].init.headers.Authorization, "Bearer tok-1");

  // Sibling tab received account_changed
  assert.equal(acctB.length, 1);
  assert.equal(acctB[0], null);

  // ensureMediaCookie(false) uses cache, force=true re-issues
  const cached = await tabA.ensureMediaCookie(false);
  assert.equal(cached.cached, true);
  assert.equal(calls.length, 3);
  await tabA.ensureMediaCookie(true);
  assert.equal(calls.length, 4);

  // Best-effort web-session: 404/503 must not fail login
  for (const status of [404, 503]) {
    handlers.set("POST /v1/auth/web-session", () => makeResp(status, { status: "unavailable" }));
    await tabA.login("alice", "pw123456", "Browser");
    assert.equal(tabA.isAuthenticated(), true);
  }
  handlers.set("POST /v1/auth/web-session", () =>
    makeResp(200, { status: "ok", expires_in: 3600 }),
  );

  // restoreSession(): 200 restores silently (notify: false) + issues media-cookie
  const acctABeforeRestore = acctA.length;
  const tabC = createApiClient({
    onAccountChanged: () => { throw new Error("restoreSession must not notify"); },
  });
  calls.length = 0;
  handlers.set("POST /v1/auth/web-refresh", () =>
    makeResp(200, { token: "tok-restored", user_id: "u9", username: "carol" }),
  );
  const restoredOk = await tabC.restoreSession();
  assert.equal(restoredOk, true);
  assert.equal(tabC.isAuthenticated(), true);
  assert.equal(tabC.getToken(), "tok-restored");
  assert.deepEqual(tabC.getUser(), { id: "u9", username: "carol" });
  assert.equal(calls[0].url, "/v1/auth/web-refresh");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.headers["X-Requested-With"], "Apertono-Web");
  assert.equal(calls[0].init.headers.Authorization, undefined);
  assert.equal(calls[1].url, "/v1/auth/media-cookie");
  assert.equal(calls[1].init.credentials, "same-origin");
  assert.equal(calls[1].init.headers.Authorization, "Bearer tok-restored");
  assert.equal(acctA.length, acctABeforeRestore);
  tabC.dispose();

  // restoreSession(): 401/403/network error returns false without throwing
  const tabD = createApiClient();
  for (const status of [401, 403]) {
    handlers.set("POST /v1/auth/web-refresh", () => makeResp(status, { status: "unauthorized" }));
    assert.equal(await tabD.restoreSession(), false);
    assert.equal(tabD.isAuthenticated(), false);
  }
  handlers.set("POST /v1/auth/web-refresh", () => { throw new Error("offline"); });
  assert.equal(await tabD.restoreSession(), false);
  assert.equal(tabD.isAuthenticated(), false);
  tabD.dispose();

  // Normal JSON request uses credentials: "omit" + Bearer
  await tabA.search("miles", 10);
  const searchCall = calls.at(-1);
  assert.equal(searchCall.url, "/v1/search?q=miles&limit=10");
  assert.equal(searchCall.init.credentials, "omit");
  assert.equal(searchCall.init.headers.Authorization, "Bearer tok-1");

  // Non-POST to cookie path must stay credentials: "omit"
  await tabA.request("GET", "/v1/auth/media-cookie");
  assert.equal(calls.at(-1).init.credentials, "omit");

  // 429 numeric Retry-After
  handlers.set("GET /v1/genres", () =>
    makeResp(429, { code: "rate_limited", detail: "Slow down" }, { "Retry-After": "12" }),
  );
  await assert.rejects(
    () => tabA.getGenres(),
    (err) => err instanceof ApiError && err.status === 429 && err.code === "rate_limited" && err.retryAfter === 12,
  );

  // 503 error propagation
  handlers.set("GET /v1/favorites", () =>
    makeResp(503, { code: "unavailable", detail: "Down" }),
  );
  await assert.rejects(
    () => tabA.getFavorites(),
    (err) => err instanceof ApiError && err.status === 503 && err.code === "unavailable",
  );

  // 401 clears session and invokes onUnauthorized when web-refresh also returns 401
  handlers.set("POST /v1/auth/web-refresh", () =>
    makeResp(401, { code: "unauthorized", detail: "Session expired" }),
  );
  handlers.set("GET /v1/playlists", () =>
    makeResp(401, { code: "unauthorized", detail: "Expired" }),
  );
  await assert.rejects(
    () => tabA.getPlaylists(),
    (err) => err instanceof ApiError && err.status === 401,
  );
  assert.equal(tabA.isAuthenticated(), false);
  assert.equal(unauthA, 1);

  // Same-account login in tabB clears tabA's old token and fires onAccountChanged(null)
  await tabA.login("alice", "pw123456", "Browser");
  assert.equal(tabA.isAuthenticated(), true);
  const acctABeforeSame = acctA.length;
  handlers.set("POST /v1/auth/login", () =>
    makeResp(200, { token: "tok-2", user: { id: "u1", username: "alice", is_admin: false } }),
  );
  await tabB.login("alice", "pw123456", "Browser");
  assert.equal(tabB.isAuthenticated(), true);
  assert.equal(tabA.isAuthenticated(), false);
  assert.equal(tabA.getToken(), null);
  assert.equal(acctA.length, acctABeforeSame + 1);
  assert.equal(acctA.at(-1), null);

  // Logout on tabB calls POST /v1/auth/logout with same-origin and broadcasts logout
  handlers.set("POST /v1/auth/logout", () => makeResp(200, { status: "logged_out" }));
  calls.length = 0;
  await tabB.logout();
  assert.equal(calls[0].url, "/v1/auth/logout");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.headers.Authorization, "Bearer tok-2");
  assert.equal(tabB.isAuthenticated(), false);
  assert.equal(unauthA, 2);

  // Logout on a tab with no token (e.g. after 401) STILL broadcasts logout to sibling tab
  await tabB.login("alice", "pw123456", "Browser");
  assert.equal(tabB.isAuthenticated(), true);
  assert.equal(tabA.isAuthenticated(), false);
  const unauthBBefore = unauthB;
  calls.length = 0;
  await tabA.logout();
  assert.equal(calls.length, 0);
  assert.equal(tabB.isAuthenticated(), false);
  assert.equal(tabB.getToken(), null);
  assert.equal(unauthB, unauthBBefore + 1);

  // Claim calls media-cookie immediately too (and different user u2 clears sibling tab)
  handlers.set("POST /v1/auth/login", () =>
    makeResp(200, { token: "tok-2", user: { id: "u1", username: "alice", is_admin: false } }),
  );
  await tabB.login("alice", "pw123456", "Browser");
  assert.equal(tabB.isAuthenticated(), true);
  const acctABeforeClaim = acctA.length;

  handlers.set("POST /v1/auth/claim", () =>
    makeResp(200, { token: "tok-3", user: { id: "u2", username: "bob", is_admin: false } }),
  );
  calls.length = 0;
  await tabA.claim("bob", "INV-1", "pw123456", "Web");
  assert.equal(calls[0].url, "/v1/auth/claim");
  assert.equal(calls[0].init.credentials, "omit");
  assert.equal(calls[1].url, "/v1/auth/web-session");
  assert.equal(calls[1].init.credentials, "same-origin");
  assert.equal(calls[2].url, "/v1/auth/media-cookie");
  assert.equal(calls[2].init.credentials, "same-origin");
  assert.equal(tabA.getUser().id, "u2");
  assert.equal(tabB.isAuthenticated(), false);
  assert.equal(acctA.length, acctABeforeClaim + 1);

  // Race: tabA switches Alice -> Bob and waits for media-cookie while tabB logs in as Alice.
  // TabA must NOT broadcast a stale/null account_changed after its session was cleared.
  handlers.set("POST /v1/auth/login", () =>
    makeResp(200, { token: "tok-a1", user: { id: "u1", username: "alice", is_admin: false } }),
  );
  await tabA.login("alice", "pw123456", "Browser");
  let releaseMediaCookie;
  let mcCalls = 0;
  handlers.set("POST /v1/auth/media-cookie", () => {
    mcCalls += 1;
    if (mcCalls === 1) {
      return new Promise((resolve) => { releaseMediaCookie = () => resolve(makeResp(200, { status: "ok", expires_in: 1800 })); });
    }
    return makeResp(200, { status: "ok", expires_in: 1800 });
  });
  handlers.set("POST /v1/auth/login", () =>
    makeResp(200, { token: "tok-b1", user: { id: "u2", username: "bob", is_admin: false } }),
  );
  const pendingTabALogin = tabA.login("bob", "pw123456", "Browser");
  await new Promise((resolve) => setImmediate(resolve));
  const [chanA, chanB] = FakeBroadcastChannel.instances;
  const postedABefore = chanA.posted.length;
  handlers.set("POST /v1/auth/login", () =>
    makeResp(200, { token: "tok-a2", user: { id: "u1", username: "alice", is_admin: false } }),
  );
  await tabB.login("alice", "pw123456", "Browser");
  assert.equal(tabA.isAuthenticated(), false);
  assert.equal(tabB.isAuthenticated(), true);
  assert.equal(tabB.getToken(), "tok-a2");
  releaseMediaCookie();
  await pendingTabALogin;
  assert.equal(chanA.posted.length, postedABefore);
  assert.equal(tabB.isAuthenticated(), true);
  assert.equal(tabB.getToken(), "tok-a2");

  // Restore tabA session for visibilitychange & domain tests
  handlers.set("POST /v1/auth/media-cookie", () =>
    makeResp(200, { status: "ok", expires_in: 1800 }),
  );
  handlers.set("POST /v1/auth/login", () =>
    makeResp(200, { token: "tok-v", user: { id: "u2", username: "bob", is_admin: false } }),
  );
  const realNow = Date.now;
  try {
    let fakeNow = 1_000_000;
    Date.now = () => fakeNow;
    await tabA.login("bob", "pw123456", "Browser");
    // Fresh ticket + visible -> no renewal
    calls.length = 0;
    globalThis.document.visibilityState = "visible";
    globalThis.document.emit("visibilitychange");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(calls.length, 0);
    // Expired ticket + hidden -> no renewal
    fakeNow += 1800 * 1000;
    globalThis.document.visibilityState = "hidden";
    globalThis.document.emit("visibilitychange");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(calls.length, 0);
    // Expired ticket + visible -> renews media-cookie with same-origin + Bearer
    globalThis.document.visibilityState = "visible";
    globalThis.document.emit("visibilitychange");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "/v1/auth/media-cookie");
    assert.equal(calls[0].init.credentials, "same-origin");
    assert.equal(calls[0].init.headers.Authorization, "Bearer tok-v");
  } finally {
    Date.now = realNow;
  }

  // Verify exact paths across domain methods
  calls.length = 0;
  handlers.clear();
  await tabA.suggest("ab");
  await tabA.getArtists({ genre: "jazz", letter: "M", limit: 20, offset: 0 });
  await tabA.getArtist({ name: "Miles" });
  await tabA.getAlbum("alb-1");
  await tabA.startPlayback("tr-1", { prepare: true, prefer: "opus" });
  await tabA.playbackStatus("pt-1");
  await tabA.reportPlaybackFailed("pt-1");
  await tabA.getLyrics("tr-1");
  await tabA.addFavorite("tr-1");
  await tabA.removeFavorite("tr-1");
  await tabA.favoritesContains(["tr-1"]);
  await tabA.createPlaylist("Mix");
  await tabA.getPlaylist("pl-1");
  await tabA.renamePlaylist("pl-1", "Mix 2");
  await tabA.deletePlaylist("pl-1");
  await tabA.addPlaylistTrack("pl-1", "tr-1");
  await tabA.removePlaylistTrack("pl-1", "tr-1");
  await tabA.reorderPlaylist("pl-1", ["tr-1"]);
  await tabA.getRatings();
  await tabA.setRating("tr-1", 5, false);
  await tabA.ratingsOf(["tr-1"]);
  await tabA.getHistory();
  await tabA.recordHistory("tr-1", 5000.6);
  assert.deepEqual(JSON.parse(calls.at(-1).init.body), { track_id: "tr-1", listened_ms: 5001 });
  await tabA.recordHistory("tr-1", -20);
  assert.deepEqual(JSON.parse(calls.at(-1).init.body), { track_id: "tr-1", listened_ms: 0 });
  await tabA.removeHistory("h-1", "2026-01-02T10:00:00.000Z");
  assert.deepEqual(JSON.parse(calls.at(-1).init.body), {
    track_id: "h-1",
    played_at: "2026-01-02T10:00:00.000Z",
  });
  await tabA.clearHistory();
  await tabA.getHistoryPause();
  const beforePauseMs = Date.now();
  await tabA.setHistoryPause(true, 2);
  const pauseWithHours = JSON.parse(calls.at(-1).init.body);
  assert.equal(pauseWithHours.paused, true);
  assert.equal(Object.hasOwn(pauseWithHours, "hours"), false);
  const untilMs = Date.parse(pauseWithHours.until);
  assert.ok(Number.isFinite(untilMs) && untilMs >= beforePauseMs + 7_190_000);
  await tabA.setHistoryPause(true);
  assert.deepEqual(JSON.parse(calls.at(-1).init.body), { paused: true });
  await tabA.setHistoryPause(false);
  assert.deepEqual(JSON.parse(calls.at(-1).init.body), { paused: false });
  await tabA.getSubsonicKeys();
  await tabA.createSubsonicKey("phone");
  await tabA.revokeSubsonicKey("k-1");
  await tabA.getPodcasts();
  await tabA.searchPodcasts("tech");
  await tabA.subscribePodcast({ feed_url: "https://example.test/feed" });
  await tabA.unsubscribePodcast({ feed_url: "https://example.test/feed" });
  await tabA.getPodcastEpisodes("https://example.test/feed");
  await tabA.getPodcastNew();
  await tabA.getPodcastContinue();
  await tabA.getPodcastProgress({ feed_url: "https://example.test/feed" });
  await tabA.savePodcastProgress({ feed_url: "https://example.test/feed", guid: "g1", position_ms: 1000 });
  await tabA.getBookShelf();
  await tabA.searchBooks("dune");
  await tabA.addBookToShelf({ id: "b-1" });
  await tabA.removeBookFromShelf("b-1");
  await tabA.getBook("b-1");
  await tabA.playBookPart("b-1", 1);
  await tabA.getBookPositions();
  await tabA.saveBookPositions({ id: "b-1", part: 1, position_ms: 500 });

  assert.ok(calls.every((c) => c.init.credentials === "omit"));
  assert.ok(calls.length >= 47);

  tabA.dispose();
  tabB.dispose();
  await assert.rejects(() => tabA.getGenres(), (err) => err instanceof ApiError && err.code === "disposed");

  // restoreSession(): remote account_changed while refresh is in flight invalidates stale 200
  calls.length = 0;
  let releaseRefresh = null;
  const tabRace = createApiClient();
  handlers.set("POST /v1/auth/web-refresh", () =>
    new Promise((resolve) => {
      releaseRefresh = resolve;
    }),
  );
  const racePromise = tabRace.restoreSession();
  const remoteRace = new FakeBroadcastChannel("apertonodo-auth");
  remoteRace.postMessage({ type: "account_changed", userId: "u-b" });
  releaseRefresh(makeResp(200, { token: "stale-tok-a", user_id: "u-a", username: "alice" }));
  assert.equal(await racePromise, false);
  assert.equal(tabRace.isAuthenticated(), false);
  assert.equal(tabRace.getToken(), null);
  assert.equal(calls.some((c) => c.url === "/v1/auth/media-cookie"), false);
  remoteRace.close();
  tabRace.dispose();
});

test("dom.js cover queue limits concurrency to 6, uses IntersectionObserver, retries once, and cancels cleanly", async () => {
  const realIO = globalThis.IntersectionObserver;
  const realSetTimeout = globalThis.setTimeout;
  const realClearTimeout = globalThis.clearTimeout;
  let observerInstance = null;
  const pendingTimers = [];

  class FakeIntersectionObserver {
    constructor(cb, opts) {
      this.cb = cb;
      this.opts = opts;
      this.observed = new Set();
      this.unobserved = [];
      observerInstance = this;
    }
    observe(target) { this.observed.add(target); }
    unobserve(target) {
      this.observed.delete(target);
      this.unobserved.push(target);
    }
    trigger(targets, isIntersecting = true) {
      this.cb(targets.map((target) => ({ target, isIntersecting })));
    }
  }

  class TrackedImgNode extends FakeNode {
    constructor() {
      super("IMG", 1);
      this.isConnected = true;
      this.events = [];
    }
    addEventListener(type, fn) {
      this.events.push(`listen:${type}`);
      super.addEventListener(type, fn);
    }
    removeEventListener(type, fn) {
      const list = this.listeners.get(type);
      if (list) this.listeners.set(type, list.filter((f) => f !== fn));
    }
    setAttribute(k, v) {
      if (k === "src") {
        // Listeners MUST be subscribed strictly before assigning src.
        const listenLoadIdx = this.events.lastIndexOf("listen:load");
        const listenErrIdx = this.events.lastIndexOf("listen:error");
        assert.ok(listenLoadIdx >= 0 && listenErrIdx >= 0, "load/error must be bound before src");
        this.events.push(`src:${v}`);
      }
      super.setAttribute(k, v);
    }
    removeAttribute(k) { this.attrs.delete(k); }
    dispatch(type, ev = {}) {
      for (const fn of [...(this.listeners.get(type) || [])]) fn(ev);
    }
  }

  const origCreateElement = globalThis.document.createElement;
  globalThis.document.createElement = (tag) =>
    String(tag).toLowerCase() === "img" ? new TrackedImgNode() : origCreateElement(tag);
  globalThis.IntersectionObserver = FakeIntersectionObserver;
  globalThis.setTimeout = (fn, ms) => {
    const id = pendingTimers.length + 1;
    pendingTimers.push({ id, fn, ms, cleared: false });
    return id;
  };
  globalThis.clearTimeout = (id) => {
    const t = pendingTimers.find((item) => item.id === id);
    if (t) t.cleared = true;
  };

  try {
    const { clear, coverImg, cancelPendingCovers, MAX_CONCURRENT_COVERS, MAX_PENDING_COVERS } = await load("dom.js");
    assert.equal(MAX_CONCURRENT_COVERS, 6);
    assert.equal(MAX_PENDING_COVERS, 128);

    const imgs = [];
    for (let i = 0; i < 10; i += 1) {
      imgs.push(coverImg(`/v1/covers/t${i}`, `Track ${i}`));
    }
    assert.equal(observerInstance.opts.rootMargin, "200px");
    assert.equal(observerInstance.observed.size, 10);
    assert.ok(imgs.every((img) => img.getAttribute("src") === undefined));

    // Only intersecting images enter the queue; active count caps at 6.
    // Pending intersecting images remain observed so scrolling out removes them.
    observerInstance.trigger(imgs.slice(0, 8), true);
    assert.equal(observerInstance.observed.size, 4);
    const activeCount = () => imgs.filter((img) => Boolean(img.getAttribute("src"))).length;
    assert.equal(activeCount(), 6);
    assert.equal(imgs[6].getAttribute("src"), undefined);
    assert.equal(imgs[7].getAttribute("src"), undefined);

    // Scrolled-out pending image leaves the queue and does not steal a slot.
    observerInstance.trigger([imgs[6]], false);
    imgs[0].dispatch("load");
    imgs[0].dispatch("load"); // Duplicate load must NOT release more than 1 slot.
    assert.equal(imgs[6].getAttribute("src"), undefined);
    assert.equal(imgs[7].getAttribute("src"), "/v1/covers/t7");
    assert.equal(observerInstance.observed.size, 3);

    // Scrolling imgs[6] back into view re-enqueues it and fills the freed slot on error.
    observerInstance.trigger([imgs[6]], true);
    assert.equal(imgs[6].getAttribute("src"), undefined);

    // Error frees slot immediately and schedules exactly 1 retry after 350ms.
    imgs[1].dispatch("error");
    imgs[1].dispatch("error"); // Duplicate error must NOT decrement active below 0 or schedule twice.
    assert.equal(imgs[1].getAttribute("src"), undefined);
    assert.equal(imgs[6].getAttribute("src"), "/v1/covers/t6");
    assert.equal(pendingTimers.length, 1);
    assert.equal(pendingTimers[0].ms, 350);

    // Complete remaining active loads so retry starts immediately when timer fires.
    for (const img of [imgs[2], imgs[3], imgs[4], imgs[5], imgs[6], imgs[7]]) {
      img.dispatch("load");
    }
    pendingTimers[0].fn();
    assert.equal(imgs[1].getAttribute("src"), "/v1/covers/t1");
    // Second error does NOT schedule another retry.
    imgs[1].dispatch("error");
    assert.equal(pendingTimers.length, 1);
    cancelPendingCovers();

    // Cancel pending queue while 6 active loads are still in flight:
    // none of the cancelled pending tasks may receive a src during cancelPendingCovers().
    const cancelBatch = [];
    for (let i = 0; i < 10; i += 1) {
      cancelBatch.push(coverImg(`/v1/covers/c${i}`, `Cancel ${i}`));
    }
    observerInstance.trigger(cancelBatch.slice(0, 9), true); // 6 active, 3 pending, 1 unobserved
    assert.equal(cancelBatch.filter((img) => Boolean(img.getAttribute("src"))).length, 6);
    assert.equal(cancelBatch[6].getAttribute("src"), undefined);
    assert.equal(cancelBatch[7].getAttribute("src"), undefined);
    assert.equal(cancelBatch[8].getAttribute("src"), undefined);
    cancelBatch[0].dispatch("error"); // Also add a retry timer to verify it gets cancelled
    const retryTimerIdx = pendingTimers.length - 1;
    // Wait: error freed slot 0 so c6 started; c7 and c8 are still pending.
    assert.equal(cancelBatch[6].getAttribute("src"), "/v1/covers/c6");
    const cancelContainer = { querySelectorAll: () => cancelBatch };
    cancelPendingCovers(cancelContainer);
    assert.equal(pendingTimers[retryTimerIdx].cleared, true);
    assert.equal(cancelBatch[7].getAttribute("src"), undefined);
    assert.equal(cancelBatch[8].getAttribute("src"), undefined);
    assert.equal(cancelBatch[9].getAttribute("src"), undefined);
    assert.equal(observerInstance.observed.size, 0);

    // clear(container) cancels covers inside container (re-render cleanup)
    // without touching unrelated detached images not yet appended.
    const orphan = coverImg("/v1/covers/orphan", "Orphan");
    orphan.isConnected = false;
    const staleInList = coverImg("/v1/covers/stale", "Stale");
    const listWrap = {
      querySelectorAll: () => [staleInList],
      contains: (n) => n === staleInList,
      replaceChildren: () => {},
    };
    clear(listWrap);
    assert.equal(observerInstance.observed.has(staleInList), false);
    assert.equal(observerInstance.observed.has(orphan), true);
    cancelPendingCovers();

    // After cancellations and duplicate events, concurrency still caps strictly at 6.
    const capCheck = [];
    for (let i = 0; i < 8; i += 1) {
      capCheck.push(coverImg(`/v1/covers/cap${i}`, `Cap ${i}`));
    }
    observerInstance.trigger(capCheck, true);
    assert.equal(capCheck.filter((img) => Boolean(img.getAttribute("src"))).length, 6);
    cancelPendingCovers();

    // Cap pending queue at MAX_PENDING_COVERS (128).
    const burst = [];
    for (let i = 0; i < MAX_PENDING_COVERS + 12; i += 1) {
      burst.push(coverImg(`/v1/covers/b${i}`, `B ${i}`));
    }
    observerInstance.trigger(burst, true);
    const startedBurst = burst.filter((img) => Boolean(img.getAttribute("src"))).length;
    assert.equal(startedBurst, 6);
    // Finish active ones and drain remaining queue; evicted items must never load.
    let loadedTotal = 0;
    while (true) {
      const loading = burst.filter((img) => Boolean(img.getAttribute("src")));
      if (!loading.length) break;
      for (const img of loading) {
        loadedTotal += 1;
        img.dispatch("load");
        img.removeAttribute("src");
      }
    }
    assert.ok(loadedTotal <= MAX_PENDING_COVERS + 6);
    cancelPendingCovers();
  } finally {
    globalThis.IntersectionObserver = realIO;
    globalThis.setTimeout = realSetTimeout;
    globalThis.clearTimeout = realClearTimeout;
    globalThis.document.createElement = origCreateElement;
  }
});

test("W3C-06 api.js exportPlaylist, backward-compatible getFavorites/getRatings, and getAllDislikedTracks", async () => {
  const { createApiClient } = await load("api.js");
  const api = createApiClient();
  const seen = [];
  const origFetch = globalThis.fetch;

  try {
    globalThis.fetch = async (url, init = {}) => {
      seen.push({ url: String(url), init });
      if (String(url).includes("/export")) {
        const isXspf = String(url).includes("format=xspf");
        return {
          ok: true,
          status: 200,
          headers: {
            get: (k) => {
              const lk = k.toLowerCase();
              if (lk === "content-disposition") {
                return isXspf
                  ? "attachment; filename*=UTF-8''My%20Mix.xspf"
                  : 'attachment; filename="road.m3u8"';
              }
              return null;
            },
          },
          blob: async () => ({ size: 42 }),
        };
      }
      if (String(url).startsWith("/v1/ratings")) {
        const sp = new URLSearchParams(String(url).split("?")[1] || "");
        const offset = Number(sp.get("offset") || 0);
        if (sp.get("disliked") === "true" && sp.get("limit") === "500") {
          const count = offset === 0 ? 500 : 2;
          const tracks = Array.from({ length: count }, (_, i) => ({
            id: `d-${offset + i + 1}`,
            title: `T${offset + i + 1}`,
            artist: `A${offset + i + 1}`,
            disliked: true,
          }));
          return makeResp(200, { tracks, total: 502 });
        }
        return makeResp(200, { tracks: [], total: 0 });
      }
      return makeResp(200, { tracks: [] });
    };

    const m3u = await api.exportPlaylist("pl-1", "m3u");
    assert.equal(m3u.filename, "road.m3u8");
    assert.equal(m3u.blob.size, 42);
    assert.equal(seen[0].url, "/v1/playlists/pl-1/export?format=m3u");
    assert.equal(seen[0].init.credentials, "omit");

    const xspf = await api.exportPlaylist("pl-1", "xspf");
    assert.equal(xspf.filename, "My Mix.xspf");
    assert.equal(seen[1].url, "/v1/playlists/pl-1/export?format=xspf");

    // Backward-compatible getFavorites({ signal }) vs getFavorites(params, { signal })
    const ac = new AbortController();
    await api.getFavorites({ signal: ac.signal });
    assert.equal(seen[2].url, "/v1/favorites");
    assert.equal(seen[2].init.signal, ac.signal);

    await api.getFavorites({ exclude_disliked: true, min_stars: 4, sort: "title_asc" }, { signal: ac.signal });
    assert.ok(seen[3].url.includes("exclude_disliked=true"));
    assert.ok(seen[3].url.includes("min_stars=4"));
    assert.ok(seen[3].url.includes("sort=title_asc"));
    assert.equal(seen[3].init.signal, ac.signal);

    // Backward-compatible getRatings({ signal }) vs getRatings(params, { signal })
    await api.getRatings({ signal: ac.signal });
    assert.equal(seen[4].url, "/v1/ratings");
    await api.getRatings({ min_stars: 5, sort: "stars_desc" }, { signal: ac.signal });
    assert.ok(seen[5].url.includes("min_stars=5"));
    assert.ok(seen[5].url.includes("sort=stars_desc"));

    // Paginated getAllDislikedTracks returns all 502 records
    const allDisliked = await api.getAllDislikedTracks();
    assert.equal(allDisliked.length, 502);
    assert.equal(allDisliked[0].id, "d-1");
    assert.equal(allDisliked[501].id, "d-502");
  } finally {
    globalThis.fetch = origFetch;
    api.dispose();
  }
});

test("P1-05 logout on 503 marks pending_logout, blocks restoreSession, and revokes on retry", async () => {
  const { createApiClient } = await load("api.js");
  const origFetch = globalThis.fetch;
  const origLocalStorage = globalThis.localStorage;
  const origWindow = globalThis.window;
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
  };
  const listeners = new Map();
  globalThis.window = {
    addEventListener: (name, fn) => { listeners.set(name, fn); },
    removeEventListener: (name) => { listeners.delete(name); },
  };

  let logoutStatus = 503;
  let webLogoutCalls = 0;
  let webRefreshCalls = 0;
  const jsonResp = (status, body) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => body,
    text: async () => JSON.stringify(body),
  });
  globalThis.fetch = async (url, init) => {
    const pathStr = String(url);
    if (pathStr === "/v1/auth/login") {
      return jsonResp(200, { token: "tok-503", user: { id: "u1", username: "alice" } });
    }
    if (pathStr === "/v1/auth/web-session") return jsonResp(200, { status: "ok" });
    if (pathStr === "/v1/auth/media-cookie") return jsonResp(200, { status: "ok", expires_in: 1800 });
    if (pathStr === "/v1/auth/logout") {
      return jsonResp(logoutStatus, { status: logoutStatus === 503 ? "unavailable" : "logged_out" });
    }
    if (pathStr === "/v1/auth/web-logout") {
      webLogoutCalls += 1;
      assert.equal(init.credentials, "same-origin");
      assert.equal(init.headers["X-Requested-With"], "Apertono-Web");
      return jsonResp(logoutStatus, { status: logoutStatus === 503 ? "unavailable" : "logged_out" });
    }
    if (pathStr === "/v1/auth/web-refresh") {
      webRefreshCalls += 1;
      return jsonResp(200, { token: "should-not-restore", user_id: "u1", username: "alice" });
    }
    return jsonResp(200, {});
  };

  try {
    const client = createApiClient();
    await client.login("alice", "pw");
    const out = await client.logout();
    assert.equal(out.confirmed, false);
    assert.equal(client.isAuthenticated(), false);
    assert.equal(client.hasPendingLogout(), true);
    assert.equal(store.get("apertonodo:pending_logout"), "1");
    client.dispose();

    const reloaded = createApiClient();
    const restoredWhileDown = await reloaded.restoreSession();
    assert.equal(restoredWhileDown, false);
    assert.equal(webRefreshCalls, 0);
    assert.equal(webLogoutCalls, 1);
    assert.equal(reloaded.hasPendingLogout(), true);

    logoutStatus = 200;
    const onlineHandler = listeners.get("online");
    assert.ok(onlineHandler);
    onlineHandler();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(webLogoutCalls, 2);
    assert.equal(reloaded.hasPendingLogout(), false);
    assert.equal(store.has("apertonodo:pending_logout"), false);
    reloaded.dispose();
  } finally {
    globalThis.fetch = origFetch;
    if (origLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = origLocalStorage;
    if (origWindow === undefined) delete globalThis.window;
    else globalThis.window = origWindow;
  }
});

test("P2-02 401 triggers single-flight web-refresh, retries safe GET once, never retries mutating POST", async () => {
  const { createApiClient, ApiError } = await load("api.js");
  const origFetch = globalThis.fetch;
  let refreshCalls = 0;
  let favGetAttempts = 0;
  let homeGetAttempts = 0;
  let postMutateAttempts = 0;
  let unauthCalls = 0;
  const jsonResp = (status, body) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => body,
    text: async () => JSON.stringify(body),
  });

  globalThis.fetch = async (url, init) => {
    const pathStr = String(url).split("?")[0];
    const auth = (init && init.headers && init.headers.Authorization) || "";
    if (pathStr === "/v1/auth/login") {
      return jsonResp(200, { token: "expired-tok", user: { id: "u1", username: "alice" } });
    }
    if (pathStr === "/v1/auth/web-session") return jsonResp(200, { status: "ok" });
    if (pathStr === "/v1/auth/media-cookie") return jsonResp(200, { status: "ok", expires_in: 1800 });
    if (pathStr === "/v1/auth/web-refresh") {
      refreshCalls += 1;
      await new Promise((r) => setTimeout(r, 10));
      return jsonResp(200, { token: "fresh-tok", user_id: "u1", username: "alice", expires_in: 86400 });
    }
    if (pathStr === "/v1/favorites" && init.method === "GET") {
      favGetAttempts += 1;
      return auth === "Bearer fresh-tok"
        ? jsonResp(200, { items: [{ id: "t1" }] })
        : jsonResp(401, { code: "unauthorized" });
    }
    if (pathStr === "/v1/genres" && init.method === "GET") {
      homeGetAttempts += 1;
      return auth === "Bearer fresh-tok"
        ? jsonResp(200, { items: ["Rock"] })
        : jsonResp(401, { code: "unauthorized" });
    }
    if (pathStr === "/v1/playlists" && init.method === "POST") {
      postMutateAttempts += 1;
      return jsonResp(401, { code: "unauthorized" });
    }
    return jsonResp(200, {});
  };

  const client = createApiClient({ onUnauthorized: () => { unauthCalls += 1; } });
  try {
    await client.login("alice", "pw");
    const [favs, genres] = await Promise.all([client.getFavorites(), client.getGenres()]);
    assert.equal(refreshCalls, 1);
    assert.equal(favGetAttempts, 2);
    assert.equal(homeGetAttempts, 2);
    assert.equal(unauthCalls, 0);
    assert.deepEqual(favs, { items: [{ id: "t1" }] });
    assert.deepEqual(genres, { items: ["Rock"] });
    assert.equal(client.getToken(), "fresh-tok");

    await assert.rejects(
      () => client.createPlaylist("My Mix"),
      (err) => err instanceof ApiError && err.status === 401,
    );
    assert.equal(postMutateAttempts, 1);
    assert.equal(refreshCalls, 2);
    assert.equal(unauthCalls, 0);
  } finally {
    globalThis.fetch = origFetch;
    client.dispose();
  }
});

test("EXTRA-B-01 401 on media-cookie inside refreshAccessToken completes without deadlock", async () => {
  const { createApiClient } = await load("api.js");
  const origFetch = globalThis.fetch;
  let mediaCookieCalls = 0;
  let refreshCalls = 0;
  let favAttempts = 0;
  const jsonResp = (status, body) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => body,
    text: async () => JSON.stringify(body),
  });
  globalThis.fetch = async (url, init) => {
    const pathStr = String(url).split("?")[0];
    const auth = (init && init.headers && init.headers.Authorization) || "";
    if (pathStr === "/v1/auth/login") return jsonResp(200, { token: "tok-1", user_id: "u1" });
    if (pathStr === "/v1/auth/web-session") return jsonResp(200, { status: "ok" });
    if (pathStr === "/v1/auth/media-cookie") {
      mediaCookieCalls += 1;
      return jsonResp(401, { code: "unauthorized" });
    }
    if (pathStr === "/v1/auth/web-refresh") {
      refreshCalls += 1;
      return jsonResp(200, { token: "tok-2", user_id: "u1", username: "alice" });
    }
    if (pathStr === "/v1/favorites") {
      favAttempts += 1;
      return auth === "Bearer tok-2" ? jsonResp(200, { tracks: [] }) : jsonResp(401, { code: "unauthorized" });
    }
    return jsonResp(200, {});
  };
  const client = createApiClient();
  try {
    await client.login("alice", "pw");
    assert.equal(client.getUser().id, "u1"); // NEW-02 flat user_id preserved
    const res = await client.getFavorites();
    assert.deepEqual(res, { tracks: [] });
    assert.equal(refreshCalls, 1);
    assert.equal(favAttempts, 2);
    assert.ok(mediaCookieCalls >= 2);
  } finally {
    globalThis.fetch = origFetch;
    client.dispose();
  }
});

test("NEW-01/NEW-03 principal mismatch blocks cross-account retry and 503 on web-refresh does not logout", async () => {
  const { createApiClient, ApiError } = await load("api.js");
  const origFetch = globalThis.fetch;
  let unauthCount = 0;
  let accountChangedCount = 0;
  let refreshMode = "503";
  let playbackAttempts = 0;
  const jsonResp = (status, body) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => body,
    text: async () => JSON.stringify(body),
  });
  globalThis.fetch = async (url, init) => {
    const pathStr = String(url).split("?")[0];
    const auth = (init && init.headers && init.headers.Authorization) || "";
    if (pathStr === "/v1/auth/login") return jsonResp(200, { token: "tok-a", user_id: "user-A" });
    if (pathStr === "/v1/auth/web-session") return jsonResp(200, { status: "ok" });
    if (pathStr === "/v1/auth/media-cookie") return jsonResp(200, { status: "ok", expires_in: 1800 });
    if (pathStr === "/v1/auth/web-refresh") {
      if (refreshMode === "503") return jsonResp(503, { code: "unavailable" });
      if (refreshMode === "other_user") return jsonResp(200, { token: "tok-b", user_id: "user-B", username: "bob" });
      return jsonResp(200, { token: "tok-a2", user_id: "user-A", username: "alice" });
    }
    if (pathStr === "/v1/playback") {
      playbackAttempts += 1;
      return auth === "Bearer tok-a2" ? jsonResp(200, { token: "stream-ok" }) : jsonResp(401, { code: "unauthorized" });
    }
    return jsonResp(200, {});
  };
  const client = createApiClient({
    onUnauthorized: () => { unauthCount += 1; },
    onAccountChanged: () => { accountChangedCount += 1; },
  });
  try {
    await client.login("alice", "pw");
    // 503 on web-refresh preserves in-memory session
    await assert.rejects(
      () => client.startPlayback("tr-1"),
      (err) => err instanceof ApiError && err.status === 503,
    );
    assert.equal(unauthCount, 0);
    assert.equal(client.isAuthenticated(), true);

    // Same user refresh retries POST /v1/playback once
    refreshMode = "same_user";
    const okPlay = await client.startPlayback("tr-1");
    assert.deepEqual(okPlay, { token: "stream-ok" });

    // Re-login as user-A, then refresh returns user-B -> must NOT retry as user-B
    await client.login("alice", "pw");
    const prevAttempts = playbackAttempts;
    refreshMode = "other_user";
    await assert.rejects(() => client.startPlayback("tr-1"));
    assert.equal(playbackAttempts, prevAttempts + 1);
    assert.equal(client.isAuthenticated(), false);
    assert.ok(accountChangedCount >= 2);
  } finally {
    globalThis.fetch = origFetch;
    client.dispose();
  }
});
"""


def _run_node(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    import os

    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(
        ["node", *args],
        capture_output=True,
        text=True,
        check=False,
        env=full_env,
    )


def _dump_i18n_strings() -> dict[str, dict[str, str]]:
    script = (
        f"import {{ STRINGS }} from {json.dumps((WEB_DIR / 'i18n.js').as_uri())}; "
        "process.stdout.write(JSON.stringify(STRINGS));"
    )
    proc = _run_node(["--input-type=module", "-e", script])
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _normalize_path_template(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def test_modules_pass_node_check() -> None:
    for name in TARGET_FILES:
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


def test_static_hygiene_and_i18n_parity() -> None:
    for name in TARGET_FILES:
        text = (WEB_DIR / name).read_text(encoding="utf-8")
        assert "flowtune" not in text.lower(), name
        for token in FORBIDDEN_TEXT:
            assert token not in text, f"{token} found in {name}"
        if name not in ALLOWED_LOCAL_STORAGE_FILES:
            assert "localStorage" not in text, f"localStorage found in {name}"
        else:
            for m in re.finditer(r"localStorage\.(?:getItem|setItem|removeItem)\(([^,)]+)", text):
                key_arg = m.group(1).strip()
                assert key_arg in ALLOWED_LOCAL_STORAGE_KEY_IDENTIFIERS, (
                    f"Non-allowlisted localStorage key {key_arg!r} in {name}"
                )
        assert re.findall(r"(?:https?:)?//[A-Za-z0-9]", text) == [], name

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_web = Path(tmp_dir) / "server" / "app" / "data" / "web"
        tmp_web.mkdir(parents=True)
        for name in TARGET_FILES:
            (tmp_web / name).write_text((WEB_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
        cw = subprocess.run(
            [sys.executable, str(CORE_WORDS), "--root", tmp_dir, "--strict"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert cw.returncode == 0, f"core_words failed:\n{cw.stdout}\n{cw.stderr}"

    strings = _dump_i18n_strings()
    assert set(strings.keys()) == {"en", "ru"}
    en_keys = set(strings["en"].keys())
    ru_keys = set(strings["ru"].keys())
    assert en_keys == ru_keys, f"mismatch: {en_keys ^ ru_keys}"
    assert "playerClose" in en_keys
    for key, val in strings["en"].items():
        assert isinstance(val, str) and val.strip(), f"empty en[{key}]"
        assert CYRILLIC_RE.search(val) is None, f"Cyrillic found in en[{key}]: {val}"
    for key, val in strings["ru"].items():
        assert isinstance(val, str) and val.strip(), f"empty ru[{key}]"


def _iter_routes(routes: object) -> list[object]:
    """Flatten application routes together with FastAPI nested included routers."""
    flat: list[object] = []
    for route in routes:  # type: ignore[attr-defined]
        inner = getattr(route, "original_router", None)
        if inner is not None:
            flat.extend(_iter_routes(inner.routes))
        else:
            flat.append(route)
    return flat


def test_every_api_js_route_registered_in_create_app() -> None:
    app = create_app(database_url=None, catalog=[], api_key=KEY)
    registered: set[tuple[str, str]] = set()
    for route in _iter_routes(app.routes):
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if not methods or not path or not path.startswith("/v1/"):
            continue
        norm = _normalize_path_template(path)
        for method in methods:
            registered.add((method.upper(), norm))

    api_text = (WEB_DIR / "api.js").read_text(encoding="utf-8")
    used = API_PATH_RE.findall(api_text)
    assert len(used) >= 45, f"expected full domain method coverage, got {len(used)}"

    for method, raw_path in used:
        base = raw_path.split("?", 1)[0]
        base = re.sub(r"\$\{buildQuery\([^)]*\)\}", "", base)
        norm = re.sub(r"\$\{enc\([^)]*\)\}", "{}", base)
        assert (method.upper(), norm) in registered, f"unregistered API call: {method} {norm}"
