"""W3B-04C: SPA integration, router, player chrome, tab sync, and i18n completeness tests."""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"

JS_MODULES = (
    "dom.js",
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

FORBIDDEN_TEXT = (
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
    "style=",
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

NODE_INTEGRATION_TEST = r"""
import assert from "node:assert/strict";
import { test } from "node:test";
import path from "node:path";
import { pathToFileURL } from "node:url";

const webDir = process.env.WEB_DIR;
const load = (name) => import(pathToFileURL(path.join(webDir, name)).href);

class FakeClassList {
  constructor() { this.set = new Set(); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) this.set.add(name); else this.set.delete(name);
    return Boolean(force);
  }
  contains(name) { return this.set.has(name); }
}

class FakeNode {
  constructor(tag, nodeType = 1, id = "") {
    this.tagName = tag;
    this.nodeType = nodeType;
    this.id = id;
    this.className = "";
    this.classList = new FakeClassList();
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.max = "";
    this.isContentEditable = false;
    this.attrs = new Map();
    this.dataset = {};
    this.listeners = new Map();
    this.children = [];
  }
  setAttribute(k, v) {
    const val = String(v);
    this.attrs.set(k, val);
    if (k === "id") this.id = val;
    if (k === "value") this.value = val;
    if (k === "max") this.max = val;
  }
  getAttribute(k) { return this.attrs.get(k); }
  removeAttribute(k) { this.attrs.delete(k); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) {
    this.listeners.get(type)?.delete(fn);
  }
  dispatch(type, ev = {}) {
    const event = { target: this, preventDefault() {}, ...ev };
    for (const fn of [...(this.listeners.get(type) || [])]) fn(event);
    return event;
  }
  append(...items) {
    for (const it of items) {
      if (it !== null && it !== undefined && it !== false) this.children.push(it);
    }
  }
  replaceChildren(...items) { this.children = [...items]; }
  querySelectorAll(sel) {
    const found = [];
    const match = (node) => {
      if (!node || node.nodeType !== 1) return false;
      if (sel === "img") return node.tagName === "IMG";
      if (sel === "[aria-controls]") return node.attrs.has("aria-controls");
      return false;
    };
    const walk = (node) => {
      for (const ch of node.children || []) {
        if (match(ch)) found.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return found;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function findAll(root, pred) {
  const out = [];
  const walk = (node) => {
    if (!node) return;
    if (pred(node)) out.push(node);
    for (const ch of node.children || []) walk(ch);
  };
  walk(root);
  return out;
}

function textOf(node) {
  if (!node) return "";
  if (node.nodeType === 3) return node.textContent;
  return (node.textContent || "") + (node.children || []).map(textOf).join("");
}

function makeFakeWindow() {
  const listeners = new Map();
  return {
    location: { hash: "" },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) { listeners.get(type)?.delete(fn); },
    dispatch(type, ev = {}) {
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
    },
  };
}

function makeFakeDocument(elementsById = {}) {
  const listeners = new Map();
  const body = new FakeNode("BODY", 1, "body");
  return {
    body,
    documentElement: { lang: "en" },
    getElementById: (id) => elementsById[id] || null,
    createElement: (tag) => new FakeNode(tag.toUpperCase(), 1),
    createTextNode: (text) => {
      const n = new FakeNode("#text", 3);
      n.textContent = String(text);
      return n;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) { listeners.get(type)?.delete(fn); },
    dispatch(type, ev = {}) {
      const event = { preventDefault() {}, ...ev };
      for (const fn of [...(listeners.get(type) || [])]) fn(event);
      return event;
    },
  };
}

class FakeBroadcastChannel {
  static instances = [];
  constructor(name) {
    this.name = name;
    this.listeners = new Set();
    this.posted = [];
    this.closed = false;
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
  static reset() { FakeBroadcastChannel.instances = []; }
}

function makeFakePlayer(initialState = {}) {
  const subs = new Map();
  const calls = [];
  let state = {
    status: "idle",
    queue: [],
    index: -1,
    item: null,
    currentTime: 0,
    duration: 0,
    volume: 1,
    muted: false,
    rate: 1,
    shuffle: false,
    repeat: "off",
    error: null,
    ...initialState,
  };
  let lyricsFn = async () => ({ plain: "Line one\nLine two" });
  const emit = (ev, detail = state) => {
    for (const fn of [...(subs.get(ev) || [])]) fn(detail);
  };
  return {
    calls,
    setState(patch, ev = "state") {
      state = { ...state, ...patch };
      emit(ev, state);
    },
    emitError(err) { emit("error", err); },
    setLyricsHandler(fn) { lyricsFn = fn; },
    getState: () => ({ ...state, queue: [...state.queue] }),
    subscribe(ev, fn) {
      if (!subs.has(ev)) subs.set(ev, new Set());
      subs.get(ev).add(fn);
      return () => subs.get(ev)?.delete(fn);
    },
    togglePlay() { calls.push(["togglePlay"]); },
    prev() { calls.push(["prev"]); },
    next() { calls.push(["next"]); },
    seek(sec) { calls.push(["seek", sec]); },
    skipBy(delta) { calls.push(["skipBy", delta]); },
    setVolume(v) { calls.push(["setVolume", v]); state.volume = v; emit("state", state); },
    toggleMute() { calls.push(["toggleMute"]); state.muted = !state.muted; emit("state", state); },
    setRate(r) { calls.push(["setRate", r]); state.rate = r; emit("state", state); },
    toggleShuffle() { calls.push(["toggleShuffle"]); state.shuffle = !state.shuffle; emit("state", state); },
    cycleRepeat() {
      calls.push(["cycleRepeat"]);
      const order = ["off", "all", "one"];
      state.repeat = order[(order.indexOf(state.repeat) + 1) % 3];
      emit("state", state);
    },
    playAt(idx) { calls.push(["playAt", idx]); state.index = idx; state.item = state.queue[idx] || null; emit("state", state); },
    clearQueue() {
      calls.push(["clearQueue"]);
      state = { ...state, status: "idle", queue: [], index: -1, item: null, currentTime: 0, duration: 0, error: null };
      emit("queue", state);
      emit("state", state);
    },
    getLyricsForCurrent: () => lyricsFn(),
    dispose() { calls.push(["dispose"]); },
  };
}

const flush = () => new Promise((r) => setTimeout(r, 0));

test("parseHashRoute and buildHashRoute handle SPA routes and query params", async () => {
  const { parseHashRoute, buildHashRoute } = await load("views.js");
  assert.deepEqual(parseHashRoute(""), { route: "home", params: {} });
  assert.deepEqual(parseHashRoute("#/search"), { route: "search", params: {} });
  assert.deepEqual(parseHashRoute("#/artist?key=a1&name=Miles"), {
    route: "artist",
    params: { key: "a1", name: "Miles" },
  });
  assert.deepEqual(parseHashRoute("#/album?id=alb-7"), {
    route: "album",
    params: { id: "alb-7" },
  });
  assert.deepEqual(parseHashRoute("#/unknown"), { route: "home", params: {} });
  assert.equal(buildHashRoute("artist", { name: "Miles" }), "#/artist?name=Miles");
  assert.equal(buildHashRoute("library"), "#/library");
});

test("createRouter disposes previous view, syncs hash, highlights nav, and blocks unauth hashchange", async () => {
  globalThis.Node = FakeNode;
  globalThis.window = makeFakeWindow();
  globalThis.document = makeFakeDocument();
  const { createRouter } = await load("views.js");

  const outlet = new FakeNode("MAIN", 1, "outlet");
  const events = [];
  let authed = true;
  const routes = {
    auth: (el) => { events.push("mount:auth"); el.append("auth"); return { dispose: () => events.push("dispose:auth") }; },
    home: (el) => { events.push("mount:home"); el.append("home"); return { dispose: () => events.push("dispose:home") }; },
    artist: (el, _c, params) => {
      events.push(`mount:artist:${params.name}`);
      return { dispose: () => events.push("dispose:artist") };
    },
    library: () => { events.push("mount:library"); return { dispose: () => events.push("dispose:library") }; },
  };
  const router = createRouter(routes, outlet, {
    api: { isAuthenticated: () => authed },
    onRouteChange: (route) => events.push(`nav:${route}`),
  });

  router.navigate("home");
  assert.equal(globalThis.window.location.hash, "#/home");
  router.navigate("artist", { name: "Coltrane" });
  assert.equal(globalThis.window.location.hash, "#/artist?name=Coltrane");
  assert.deepEqual(events, [
    "nav:home",
    "mount:home",
    "dispose:home",
    "nav:artist",
    "mount:artist:Coltrane",
  ]);
  assert.deepEqual(router.current(), { route: "artist", params: { name: "Coltrane" } });

  // External hashchange while unauthenticated routes to auth instead of /v1 view
  authed = false;
  globalThis.window.location.hash = "#/library";
  globalThis.window.dispatch("hashchange");
  assert.equal(router.current().route, "auth");
  assert.ok(!events.includes("mount:library"));

  router.dispose();
  assert.equal(events.at(-1), "dispose:auth");
});

test("mountPlayerChrome wires state/time/queue/error events, seek in-place, lyrics race guard, and favorites", async () => {
  globalThis.Node = FakeNode;
  globalThis.window = makeFakeWindow();
  const bar = new FakeNode("FOOTER", 1, "player-bar");
  const drawer = new FakeNode("ASIDE", 1, "drawer");
  drawer.hidden = true;
  const toast = new FakeNode("DIV", 1, "toast");
  toast.hidden = true;
  globalThis.document = makeFakeDocument({ "player-bar": bar, drawer, toast });

  const { setLang } = await load("i18n.js");
  setLang("en");
  const { mountPlayerChrome } = await load("views.js");

  const track1 = { kind: "track", id: "t1", title: "Blue", subtitle: "Artist A", artworkUrl: null, durationMs: 180000 };
  const track2 = { kind: "track", id: "t2", title: "Green", subtitle: "Artist B", artworkUrl: null, durationMs: 240000 };
  const player = makeFakePlayer({ queue: [track1, track2], index: 0, item: track1, duration: 180, status: "playing" });

  const favCalls = [];
  const api = {
    isAuthenticated: () => true,
    favoritesContains: async (ids) => ({ track_ids: ids[0] === "t1" ? ["t1"] : [] }),
    addFavorite: async (id) => { favCalls.push(["add", id]); },
    removeFavorite: async (id) => { favCalls.push(["remove", id]); },
  };

  let resolveOldLyrics;
  player.setLyricsHandler(() => new Promise((r) => { resolveOldLyrics = r; }));

  const chrome = mountPlayerChrome(bar, drawer, { player, api, toastEl: toast });
  await flush();

  // Seek input updates in-place on time event (preserves DOM node identity)
  const seekBefore = findAll(bar, (n) => n.className === "player-seek")[0];
  assert.ok(seekBefore);
  player.setState({ currentTime: 42, duration: 180 }, "time");
  const seekAfter = findAll(bar, (n) => n.className === "player-seek")[0];
  assert.equal(seekBefore, seekAfter);
  assert.equal(seekAfter.value, "42");
  seekAfter.dispatch("input", { target: { value: "90" } });
  assert.deepEqual(player.calls.at(-1), ["seek", 90]);

  // Shuffle, repeat, mute controls
  findAll(bar, (n) => n.dataset?.action === "shuffle")[0].dispatch("click");
  findAll(bar, (n) => n.dataset?.action === "repeat")[0].dispatch("click");
  findAll(bar, (n) => n.dataset?.action === "mute")[0].dispatch("click");
  assert.equal(player.getState().shuffle, true);
  assert.equal(player.getState().repeat, "all");
  assert.equal(player.getState().muted, true);

  // Favorite toggle (t1 started favorited)
  const favBtn = findAll(bar, (n) => n.dataset?.action === "favorite")[0];
  assert.equal(favBtn.disabled, false);
  assert.equal(favBtn.getAttribute("aria-pressed"), "true");
  favBtn.dispatch("click");
  await flush();
  assert.deepEqual(favCalls, [["remove", "t1"]]);

  // Open lyrics drawer, switch track before old lyrics resolves -> stale response ignored
  const lyricsBtn = findAll(bar, (n) => n.dataset?.action === "drawer-lyrics")[0];
  lyricsBtn.dispatch("click");
  assert.equal(drawer.hidden, false);
  assert.equal(lyricsBtn.getAttribute("aria-expanded"), "true");

  player.setLyricsHandler(async () => ({ plain: "Fresh Track 2 Lyrics" }));
  player.setState({ index: 1, item: track2, currentTime: 0, duration: 240 }, "state");
  await flush();
  resolveOldLyrics({ plain: "STALE TRACK 1 LYRICS" });
  await flush();
  const drawerText = textOf(drawer);
  assert.ok(drawerText.includes("Fresh Track 2 Lyrics"));
  assert.ok(!drawerText.includes("STALE TRACK 1 LYRICS"));

  // Close drawer resets aria-expanded
  const closeBtn = findAll(drawer, (n) => n.getAttribute("aria-label") === "Close")[0];
  closeBtn.dispatch("click");
  assert.equal(drawer.hidden, true);
  assert.equal(bar.querySelector("[aria-controls]").getAttribute("aria-expanded"), "false");

  // Switching from track with pending lyrics to podcast episode invalidates stale lyrics response
  const track3 = { kind: "track", id: "t3", title: "Red", subtitle: "Artist C", artworkUrl: null, durationMs: 200000 };
  let resolveTrack3Lyrics;
  player.setLyricsHandler(() => new Promise((r) => { resolveTrack3Lyrics = r; }));
  lyricsBtn.dispatch("click");
  player.setState({ queue: [track1, track2, track3], index: 2, item: track3, currentTime: 0, duration: 200 }, "state");
  assert.equal(typeof resolveTrack3Lyrics, "function");
  const ep = { kind: "episode", id: "e1", title: "Ep 1", subtitle: "Pod", artworkUrl: null, durationMs: 600000 };
  player.setState({ item: ep, duration: 600 }, "state");
  resolveTrack3Lyrics({ plain: "STALE TRACK 3 OVER EPISODE" });
  await flush();
  assert.ok(!textOf(drawer).includes("STALE TRACK 3 OVER EPISODE"));

  // Speed selector enabled for podcast episodes
  const speedSel = findAll(bar, (n) => n.className === "player-speed")[0];
  assert.equal(speedSel.disabled, false);
  speedSel.dispatch("change", { target: { value: "1.5" } });
  assert.equal(player.getState().rate, 1.5);

  // Volume slider preserves DOM node identity on input -> state emit
  findAll(bar, (n) => n.dataset?.action === "mute")[0].dispatch("click");
  assert.equal(player.getState().muted, false);
  const volBefore = findAll(bar, (n) => n.className === "player-volume")[0];
  assert.ok(volBefore);
  volBefore.dispatch("input", { target: { value: "0.4" } });
  const volAfter = findAll(bar, (n) => n.className === "player-volume")[0];
  assert.equal(volBefore, volAfter);
  assert.equal(player.getState().volume, 0.4);
  assert.equal(volAfter.value, "0.4");

  // Error toast has role="alert" for autoplay/network/decode/HTTP podcast and re-translates on refresh
  player.emitError({ code: "insecure_audio_url" });
  assert.equal(toast.getAttribute("role"), "alert");
  assert.equal(toast.hidden, false);
  assert.ok(toast.textContent.includes("HTTP"));

  player.emitError({ code: 3 });
  assert.ok(toast.textContent.includes("decoded"));

  player.emitError({ code: 2 });
  assert.ok(toast.textContent.includes("Network"));
  setLang("ru");
  chrome.refresh();
  assert.ok(toast.textContent.includes("Ошибка сети"));
  setLang("en");
  chrome.refresh();
  assert.ok(toast.textContent.includes("Network"));

  chrome.dispose();
});

test("mountPlayerChrome disables favorite until loaded and then toggles real state", async () => {
  globalThis.Node = FakeNode;
  globalThis.window = makeFakeWindow();
  const bar = new FakeNode("FOOTER", 1, "player-bar");
  const drawer = new FakeNode("ASIDE", 1, "drawer");
  drawer.hidden = true;
  const toast = new FakeNode("DIV", 1, "toast");
  toast.hidden = true;
  globalThis.document = makeFakeDocument({ "player-bar": bar, drawer, toast });

  const { setLang } = await load("i18n.js");
  setLang("en");
  const { mountPlayerChrome } = await load("views.js");

  const track1 = { kind: "track", id: "t-fav", title: "Fav", subtitle: "Artist", artworkUrl: null, durationMs: 120000 };
  const player = makeFakePlayer({ queue: [track1], index: 0, item: track1, duration: 120, status: "playing" });
  let resolveFav;
  const favCalls = [];
  const api = {
    isAuthenticated: () => true,
    favoritesContains: () => new Promise((r) => { resolveFav = r; }),
    addFavorite: async (id) => { favCalls.push(["add", id]); },
    removeFavorite: async (id) => { favCalls.push(["remove", id]); },
  };
  const chrome = mountPlayerChrome(bar, drawer, { player, api, toastEl: toast });
  chrome.openDrawerTab("now");
  const favBtn = findAll(bar, (n) => n.dataset?.action === "favorite")[0];
  const nowFavBtn = findAll(drawer, (n) => n.dataset?.action === "now-favorite")[0];
  assert.ok(nowFavBtn);
  assert.equal(favBtn.disabled, true);
  assert.equal(nowFavBtn.disabled, true);
  assert.equal(favBtn.getAttribute("aria-busy"), "true");
  favBtn.dispatch("click");
  await flush();
  assert.deepEqual(favCalls, []);

  resolveFav({ track_ids: ["t-fav"] });
  await flush();
  const liveNowFavBtn = findAll(drawer, (n) => n.dataset?.action === "now-favorite")[0];
  assert.ok(liveNowFavBtn);
  assert.equal(favBtn.disabled, false);
  assert.equal(liveNowFavBtn.disabled, false);
  assert.equal(favBtn.getAttribute("aria-pressed"), "true");
  assert.equal(liveNowFavBtn.getAttribute("aria-pressed"), "true");
  liveNowFavBtn.dispatch("click");
  await flush();
  assert.deepEqual(favCalls, [["remove", "t-fav"]]);
  assert.equal(favBtn.getAttribute("aria-pressed"), "false");
  assert.equal(liveNowFavBtn.getAttribute("aria-pressed"), "false");
  chrome.dispose();
});

test("app.js enforces auth gate, BroadcastChannel tab sync, shortcuts, SW registration, and lang re-render", async () => {
  FakeBroadcastChannel.reset();
  const sidebar = new FakeNode("NAV", 1, "sidebar");
  const tabBar = new FakeNode("NAV", 1, "tab-bar");
  const outlet = new FakeNode("MAIN", 1, "outlet");
  const bar = new FakeNode("FOOTER", 1, "player-bar");
  const drawer = new FakeNode("ASIDE", 1, "drawer");
  const toast = new FakeNode("DIV", 1, "toast");
  const fakeWin = makeFakeWindow();
  const fakeDoc = makeFakeDocument({
    sidebar,
    "tab-bar": tabBar,
    outlet,
    "player-bar": bar,
    drawer,
    toast,
  });

  const swCalls = [];
  const fetchCalls = [];
  let holdLogout = false;
  const pendingLogouts = [];
  globalThis.Node = FakeNode;
  globalThis.window = fakeWin;
  globalThis.document = fakeDoc;
  globalThis.BroadcastChannel = FakeBroadcastChannel;
  globalThis.MediaMetadata = class { constructor(init) { Object.assign(this, init); } };
  globalThis.Audio = class {
    constructor() {
      this.volume = 1;
      this.muted = false;
      this.playbackRate = 1;
      this.currentTime = 0;
      this.duration = 0;
      this.paused = true;
      this.src = "";
    }
    addEventListener() {}
    removeEventListener() {}
    load() {}
    play() { return Promise.resolve(); }
    pause() {}
    removeAttribute(attr) { if (attr === "src") this.src = ""; }
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      language: "en-US",
      serviceWorker: { register: async (url, opts) => { swCalls.push({ url, opts }); } },
    },
  });
  globalThis.fetch = async (url, init = {}) => {
    fetchCalls.push({ url: String(url), method: init.method || "GET" });
    if (String(url) === "/v1/auth/login") {
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({ token: "tok-1", user: { id: "u1", username: "alice" } }),
      };
    }
    if (String(url) === "/v1/auth/logout" && holdLogout) {
      await new Promise((r) => { pendingLogouts.push(r); });
      return { ok: true, status: 204, headers: { get: () => "" }, json: async () => null };
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({ status: "ok", genres: [], artists: [], expires_in: 1800, keys: [] }),
    };
  };

  await load("app.js");
  await flush();

  // 1. SW registered at /app/sw.js with scope /app/
  assert.deepEqual(swCalls, [{ url: "/app/sw.js", opts: { scope: "/app/" } }]);
  // 2. Only silent web-refresh probe fires before authentication (no data endpoints).
  assert.deepEqual(fetchCalls, [{ url: "/v1/auth/web-refresh", method: "POST" }]);
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  // 3. Auth view mounted with login form
  assert.ok(textOf(outlet).includes("Sign in"));
  // 4. Mobile tab bar includes all 6 routes including Settings
  assert.equal(tabBar.children.length, 5);

  // 5. Language switch re-renders auth view and nav labels
  const { setLang } = await load("i18n.js");
  setLang("ru");
  assert.ok(textOf(outlet).includes("Войти"));
  setLang("en");

  // 6. Sign in triggers auth layout flip and loads home
  const userInput = findAll(outlet, (n) => n.id === "auth-username")[0];
  const passInput = findAll(outlet, (n) => n.id === "auth-password")[0];
  userInput.value = "alice";
  passInput.value = "secret123";
  const form = findAll(outlet, (n) => n.tagName === "FORM")[0];
  form.dispatch("submit");
  await flush();
  await flush();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), false);

  // 7. BroadcastChannel account-changed (hyphen) clears state and blocks Back/hashchange
  const img = new FakeNode("IMG");
  img.setAttribute("src", "/v1/covers/123");
  outlet.append(img);
  drawer.hidden = false;

  const otherTab = new FakeBroadcastChannel("apertonodo-auth");
  otherTab.postMessage({ type: "account-changed" });
  await flush();
  assert.equal(img.getAttribute("src"), undefined);
  assert.equal(drawer.hidden, true);
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  assert.ok(textOf(outlet).includes("Sign in"));
  assert.equal(toast.getAttribute("role"), "alert");
  assert.ok(toast.textContent.includes("Account changed"));

  // Visible auth alert re-translates on language switch
  setLang("ru");
  assert.ok(toast.textContent.includes("Аккаунт изменён"));
  assert.ok(textOf(outlet).includes("Войти"));
  setLang("en");

  // Pressing Back / changing hash after account-changed keeps user on auth screen
  fakeWin.location.hash = "#/library";
  fakeWin.dispatch("hashchange");
  await flush();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  assert.ok(textOf(outlet).includes("Sign in"));
  otherTab.close();

  // 8. Re-authenticate, then slow local logout resets UI and stays on auth immediately
  const userInput2 = findAll(outlet, (n) => n.id === "auth-username")[0];
  const passInput2 = findAll(outlet, (n) => n.id === "auth-password")[0];
  userInput2.value = "alice";
  passInput2.value = "secret123";
  findAll(outlet, (n) => n.tagName === "FORM")[0].dispatch("submit");
  await flush();
  await flush();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), false);

  const settingsNavBtn = findAll(tabBar, (n) => n.tagName === "BUTTON" && textOf(n).includes("Settings"))[0];
  assert.ok(settingsNavBtn);
  settingsNavBtn.dispatch("click");
  await flush();
  await flush();

  holdLogout = true;
  const logoutBtn = findAll(outlet, (n) => n.tagName === "BUTTON" && textOf(n).includes("Log out"))[0];
  assert.ok(logoutBtn);
  const img2 = new FakeNode("IMG");
  img2.setAttribute("src", "/v1/covers/456");
  outlet.append(img2);
  logoutBtn.dispatch("click");
  // Synchronously reset before slow logout HTTP response resolves!
  assert.equal(img2.getAttribute("src"), undefined);
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  assert.ok(textOf(outlet).includes("Sign in"));
  assert.ok(pendingLogouts.length === 1, "logout fetch should still be pending");
  pendingLogouts.shift()();
  await flush();
  await flush();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  assert.equal(toast.hidden, true);

  // 8b. Re-login while previous slow logout is still pending must still honor cross-tab resets
  const signIn = async () => {
    findAll(outlet, (n) => n.id === "auth-username")[0].value = "alice";
    findAll(outlet, (n) => n.id === "auth-password")[0].value = "secret123";
    findAll(outlet, (n) => n.tagName === "FORM")[0].dispatch("submit");
    await flush();
    await flush();
    assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), false);
  };
  const startSlowLogout = async () => {
    const settingsBtn = findAll(tabBar, (n) => n.tagName === "BUTTON" && textOf(n).includes("Settings"))[0];
    settingsBtn.dispatch("click");
    await flush();
    await flush();
    const outBtn = findAll(outlet, (n) => n.tagName === "BUTTON" && textOf(n).includes("Log out"))[0];
    outBtn.dispatch("click");
    assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
    assert.equal(pendingLogouts.length, 1);
  };
  for (const [msgType, expectedAlert] of [
    ["account-changed", "Account changed"],
    ["logout", "session has expired"],
  ]) {
    await signIn();
    await startSlowLogout();
    await signIn();
    const cover = new FakeNode("IMG");
    cover.setAttribute("src", `/v1/covers/${msgType}`);
    outlet.append(cover);
    drawer.hidden = false;
    const remoteTab = new FakeBroadcastChannel("apertonodo-auth");
    remoteTab.postMessage({ type: msgType });
    await flush();
    assert.equal(cover.getAttribute("src"), undefined, `${msgType} should clear loaded images`);
    assert.equal(drawer.hidden, true, `${msgType} should hide drawer`);
    assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true, `${msgType} should reset to auth`);
    assert.ok(textOf(outlet).includes("Sign in"), `${msgType} should show auth view`);
    assert.equal(toast.getAttribute("role"), "alert");
    assert.ok(toast.textContent.includes(expectedAlert), `${msgType} should show alert`);
    remoteTab.close();
    pendingLogouts.shift()();
    await flush();
    await flush();
    assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  }

  // 9. Clean shutdown via non-persisted pagehide
  fakeWin.dispatch("pagehide", { persisted: false });
});

test("app.js restores persistent session on boot via web-refresh (200 -> home/deep link, 401 -> auth)", async () => {
  const runBoot = async (initialHash, refreshResp) => {
    FakeBroadcastChannel.reset();
    const sidebar = new FakeNode("NAV", 1, "sidebar");
    const tabBar = new FakeNode("NAV", 1, "tab-bar");
    const outlet = new FakeNode("MAIN", 1, "outlet");
    const bar = new FakeNode("FOOTER", 1, "player-bar");
    const drawer = new FakeNode("ASIDE", 1, "drawer");
    const toast = new FakeNode("DIV", 1, "toast");
    toast.hidden = true;
    const fakeWin = makeFakeWindow();
    fakeWin.location.hash = initialHash;
    const fakeDoc = makeFakeDocument({
      sidebar,
      "tab-bar": tabBar,
      outlet,
      "player-bar": bar,
      drawer,
      toast,
    });
    const calls = [];
    globalThis.Node = FakeNode;
    globalThis.window = fakeWin;
    globalThis.document = fakeDoc;
    globalThis.BroadcastChannel = FakeBroadcastChannel;
    globalThis.MediaMetadata = class { constructor(init) { Object.assign(this, init); } };
    globalThis.Audio = class {
      constructor() { this.volume = 1; this.muted = false; this.playbackRate = 1; this.paused = true; this.src = ""; }
      addEventListener() {}
      removeEventListener() {}
      load() {}
      play() { return Promise.resolve(); }
      pause() {}
      removeAttribute(attr) { if (attr === "src") this.src = ""; }
    };
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { language: "en-US", serviceWorker: { register: async () => {} } },
    });
    globalThis.fetch = async (url, init = {}) => {
      calls.push({ url: String(url), method: init.method || "GET", init });
      if (String(url) === "/v1/auth/web-refresh") return refreshResp;
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({ status: "ok", genres: [], artists: [], tracks: [], expires_in: 1800 }),
      };
    };
    const tag = `${Date.now()}-${Math.random()}`;
    await import(`${pathToFileURL(path.join(webDir, "app.js")).href}?boot=${tag}`);
    await flush();
    await flush();
    const outletText = textOf(outlet);
    const res = { fakeDoc, fakeWin, outlet, outletText, toast, calls };
    fakeWin.dispatch("pagehide", { persisted: false });
    return res;
  };

  // Case A: 200 refresh on #/auth lands on #/home
  const okHome = await runBoot("#/auth", {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => ({ token: "tok-boot", user_id: "u7", username: "dana" }),
  });
  assert.equal(okHome.fakeDoc.body.classList.contains("is-unauthenticated"), false);
  assert.equal(okHome.fakeWin.location.hash, "#/home");
  assert.equal(okHome.calls[0].url, "/v1/auth/web-refresh");
  assert.equal(okHome.calls[0].init.credentials, "same-origin");
  assert.equal(okHome.calls[0].init.headers["X-Requested-With"], "Apertono-Web");
  assert.equal(okHome.calls[1].url, "/v1/auth/media-cookie");
  assert.equal(okHome.calls[1].init.headers.Authorization, "Bearer tok-boot");

  // Case B: 200 refresh preserves deep hash #/library
  const okDeep = await runBoot("#/library", {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => ({ token: "tok-deep", user_id: "u7", username: "dana" }),
  });
  assert.equal(okDeep.fakeDoc.body.classList.contains("is-unauthenticated"), false);
  assert.equal(okDeep.fakeWin.location.hash, "#/library");

  // Case C: 401 refresh falls back silently to #/auth without error toast
  const failAuth = await runBoot("#/home", {
    ok: false,
    status: 401,
    headers: { get: () => "application/json" },
    json: async () => ({ status: "unauthorized" }),
  });
  assert.equal(failAuth.fakeDoc.body.classList.contains("is-unauthenticated"), true);
  assert.equal(failAuth.fakeWin.location.hash, "#/auth");
  assert.ok(failAuth.outletText.includes("Sign in"));
  assert.equal(failAuth.toast.hidden, true);

  // Case D: account_changed during in-flight boot web-refresh discards delayed 200
  {
    FakeBroadcastChannel.reset();
    const sidebar = new FakeNode("NAV", 1, "sidebar");
    const tabBar = new FakeNode("NAV", 1, "tab-bar");
    const outlet = new FakeNode("MAIN", 1, "outlet");
    const bar = new FakeNode("FOOTER", 1, "player-bar");
    const drawer = new FakeNode("ASIDE", 1, "drawer");
    const toast = new FakeNode("DIV", 1, "toast");
    toast.hidden = true;
    const fakeWin = makeFakeWindow();
    fakeWin.location.hash = "#/home";
    const fakeDoc = makeFakeDocument({ sidebar, "tab-bar": tabBar, outlet, "player-bar": bar, drawer, toast });
    const calls = [];
    let releaseRefresh = null;
    globalThis.Node = FakeNode;
    globalThis.window = fakeWin;
    globalThis.document = fakeDoc;
    globalThis.BroadcastChannel = FakeBroadcastChannel;
    globalThis.MediaMetadata = class { constructor(init) { Object.assign(this, init); } };
    globalThis.Audio = class {
      constructor() { this.volume = 1; this.muted = false; this.playbackRate = 1; this.paused = true; this.src = ""; }
      addEventListener() {}
      removeEventListener() {}
      load() {}
      play() { return Promise.resolve(); }
      pause() {}
      removeAttribute(attr) { if (attr === "src") this.src = ""; }
    };
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { language: "en-US", serviceWorker: { register: async () => {} } },
    });
    globalThis.fetch = async (url, init = {}) => {
      calls.push({ url: String(url), method: init.method || "GET", init });
      if (String(url) === "/v1/auth/web-refresh") {
        return new Promise((resolve) => { releaseRefresh = resolve; });
      }
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({ status: "ok", genres: [], artists: [], tracks: [], expires_in: 1800 }),
      };
    };
    const tag = `${Date.now()}-${Math.random()}`;
    await import(`${pathToFileURL(path.join(webDir, "app.js")).href}?race=${tag}`);
    await flush();
    const otherTab = new FakeBroadcastChannel("apertonodo-auth");
    otherTab.postMessage({ type: "account_changed", userId: "u-b" });
    await flush();
    releaseRefresh({
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({ token: "stale-tok-a", user_id: "u-a", username: "alice" }),
    });
    await flush();
    await flush();
    assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
    assert.equal(fakeWin.location.hash, "#/auth");
    assert.equal(calls.some((c) => c.url === "/v1/auth/media-cookie"), false);
    assert.ok(textOf(outlet).includes("Sign in"));
    otherTab.close();
    fakeWin.dispatch("pagehide", { persisted: false });
  }
});

test("single BroadcastChannel in api.js prevents self-logout on login/claim and honors remote tab messages", async () => {
  class EchoBroadcastChannel {
    static instances = [];
    constructor(name) {
      this.name = name;
      this.listeners = new Set();
      this.closed = false;
      EchoBroadcastChannel.instances.push(this);
    }
    addEventListener(type, fn) {
      if (type === "message") this.listeners.add(fn);
    }
    removeEventListener(type, fn) {
      if (type === "message") this.listeners.delete(fn);
    }
    postMessage(data) {
      // Deliver asynchronously to ALL open instances with the same name (including self!).
      setTimeout(() => {
        for (const target of EchoBroadcastChannel.instances) {
          if (!target.closed && target.name === this.name) {
            for (const fn of target.listeners) fn({ data });
          }
        }
      }, 0);
    }
    close() {
      this.closed = true;
      this.listeners.clear();
    }
    static reset() { EchoBroadcastChannel.instances = []; }
  }

  EchoBroadcastChannel.reset();
  const sidebar = new FakeNode("NAV", 1, "sidebar");
  const tabBar = new FakeNode("NAV", 1, "tab-bar");
  const outlet = new FakeNode("MAIN", 1, "outlet");
  const bar = new FakeNode("FOOTER", 1, "player-bar");
  const drawer = new FakeNode("ASIDE", 1, "drawer");
  const toast = new FakeNode("DIV", 1, "toast");
  const fakeWin = makeFakeWindow();
  const fakeDoc = makeFakeDocument({
    sidebar,
    "tab-bar": tabBar,
    outlet,
    "player-bar": bar,
    drawer,
    toast,
  });

  globalThis.Node = FakeNode;
  globalThis.window = fakeWin;
  globalThis.document = fakeDoc;
  globalThis.BroadcastChannel = EchoBroadcastChannel;
  globalThis.MediaMetadata = class { constructor(init) { Object.assign(this, init); } };
  const audioClearCalls = [];
  globalThis.Audio = class {
    constructor() {
      this.volume = 1;
      this.muted = false;
      this.playbackRate = 1;
      this.currentTime = 0;
      this.duration = 0;
      this.paused = true;
      this.src = "";
    }
    addEventListener() {}
    removeEventListener() {}
    load() { audioClearCalls.push("load"); }
    play() { return Promise.resolve(); }
    pause() { audioClearCalls.push("pause"); }
    removeAttribute(attr) { if (attr === "src") { this.src = ""; audioClearCalls.push("removeSrc"); } }
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      language: "en-US",
      serviceWorker: { register: async () => {} },
    },
  });
  globalThis.fetch = async (url) => {
    if (String(url) === "/v1/auth/login" || String(url) === "/v1/auth/claim") {
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({ token: "tok-echo", user: { id: "u1", username: "alice" } }),
      };
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({ status: "ok", genres: [], artists: [], expires_in: 1800, keys: [] }),
    };
  };

  // Fresh app.js instance: only api.js may open BroadcastChannel("apertonodo-auth").
  await import(`${pathToFileURL(path.join(webDir, "app.js")).href}?echo=1`);
  await flush();
  assert.equal(EchoBroadcastChannel.instances.length, 1);

  const waitTicks = async () => {
    await flush();
    await flush();
    await flush();
  };

  // 1. Login + onAuthenticated() stays authenticated after echoed BroadcastChannel tick.
  findAll(outlet, (n) => n.id === "auth-username")[0].value = "alice";
  findAll(outlet, (n) => n.id === "auth-password")[0].value = "secret123";
  findAll(outlet, (n) => n.tagName === "FORM")[0].dispatch("submit");
  await waitTicks();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), false);
  assert.equal(textOf(outlet).includes("Sign in"), false);

  // 2. Remote logout clears player queue and returns to auth.
  audioClearCalls.length = 0;
  const secondTab = new EchoBroadcastChannel("apertonodo-auth");
  secondTab.postMessage({ type: "logout" });
  await waitTicks();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  assert.ok(textOf(outlet).includes("Sign in"));
  assert.ok(audioClearCalls.includes("removeSrc"));

  // 3. Claim + onAuthenticated() stays authenticated after echoed BroadcastChannel tick.
  const claimBtn = findAll(outlet, (n) => n.getAttribute("role") === "tab").at(1);
  assert.ok(claimBtn);
  claimBtn.dispatch("click");
  await flush();
  findAll(outlet, (n) => n.id === "auth-username")[0].value = "alice";
  findAll(outlet, (n) => n.id === "auth-code")[0].value = "INV-123";
  findAll(outlet, (n) => n.id === "auth-password")[0].value = "secret123";
  findAll(outlet, (n) => n.tagName === "FORM")[0].dispatch("submit");
  await waitTicks();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), false);
  assert.equal(textOf(outlet).includes("Sign in"), false);

  // 4. Remote account_changed (underscore) clears player queue and returns to auth.
  audioClearCalls.length = 0;
  secondTab.postMessage({ type: "account_changed", userId: "u2" });
  await waitTicks();
  assert.equal(fakeDoc.body.classList.contains("is-unauthenticated"), true);
  assert.ok(textOf(outlet).includes("Sign in"));
  assert.ok(audioClearCalls.includes("removeSrc"));

  // 5. Direct api.js check with EchoBroadcastChannel confirms login/claim stay authenticated
  //    and remote createApiClient logout/account_changed triggers callbacks.
  const { createApiClient } = await load("api.js");
  let unauthCount = 0;
  let acctEvents = [];
  const c1 = createApiClient({
    onUnauthorized: () => { unauthCount += 1; },
    onAccountChanged: (u) => { acctEvents.push(u); },
  });
  await c1.login("alice", "secret123", "Web");
  await waitTicks();
  assert.equal(c1.isAuthenticated(), true);
  await c1.claim("alice", "INV-1", "secret123", "Web");
  await waitTicks();
  assert.equal(c1.isAuthenticated(), true);
  const c2 = createApiClient();
  await c2.logout();
  await waitTicks();
  assert.equal(c1.isAuthenticated(), false);
  assert.equal(unauthCount, 1);

  await c1.login("alice", "secret123", "Web");
  await waitTicks();
  assert.equal(c1.isAuthenticated(), true);
  acctEvents = [];
  await c2.login("bob", "secret123", "Web");
  await waitTicks();
  assert.equal(c1.isAuthenticated(), false);
  assert.deepEqual(acctEvents, [null]);

  c1.dispose();
  c2.dispose();
  secondTab.close();
  fakeWin.dispatch("pagehide", { persisted: false });
});

test("W3C-06 app.js loads all 502 paginated dislikes and preserves in-flight user mutations", async () => {
  const outlet = new FakeNode("MAIN", 1, "outlet");
  const bar = new FakeNode("DIV", 1, "player-bar");
  const drawer = new FakeNode("DIV", 1, "drawer");
  const sidebar = new FakeNode("NAV", 1, "sidebar");
  const tabBar = new FakeNode("NAV", 1, "tab-bar");
  const toast = new FakeNode("DIV", 1, "toast");
  const fakeDoc = makeFakeDocument({
    outlet,
    "player-bar": bar,
    drawer,
    sidebar,
    "tab-bar": tabBar,
    toast,
  });
  const fakeWin = makeFakeWindow();
  globalThis.document = fakeDoc;
  globalThis.window = fakeWin;
  globalThis.Audio = class FakeAudio {
    constructor() {
      this.preload = "";
      this.src = "";
      this.currentTime = 0;
      this.duration = 0;
      this.volume = 1;
      this.muted = false;
      this.playbackRate = 1;
      this.paused = true;
    }
    addEventListener() {}
    removeEventListener() {}
    removeAttribute() { this.src = ""; }
    load() {}
    play() { this.paused = false; return Promise.resolve(); }
    pause() { this.paused = true; }
  };

  const fs = await import("node:fs");
  const os = await import("node:os");
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "w3c-app-"));
  for (const name of fs.readdirSync(webDir)) {
    if (!name.endsWith(".js")) continue;
    const dst = name === "views.js" ? "views_real.js" : name;
    fs.copyFileSync(path.join(webDir, name), path.join(tmpDir, dst));
  }
  fs.writeFileSync(
    path.join(tmpDir, "views.js"),
    [
      'import * as real from "./views_real.js";',
      "export const parseHashRoute = real.parseHashRoute;",
      "export const mountPlayerChrome = real.mountPlayerChrome;",
      "export function createRouter(routes, outlet, ctx) {",
      "  globalThis.__w3cCtx = ctx;",
      "  return real.createRouter(routes, outlet, ctx);",
      "}",
    ].join("\n"),
    "utf8",
  );

  let releasePage2;
  let page2Gate = new Promise((r) => { releasePage2 = r; });
  let requestedOffsets = [];
  const all502 = Array.from({ length: 502 }, (_, i) => ({
    id: `dis-${i + 1}`,
    title: `Disliked ${i + 1}`,
    artist: `Artist ${i + 1}`,
    stars: 0,
    disliked: true,
  }));

  const origNavDesc = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { language: "en" },
  });

  try {
    globalThis.fetch = async (url) => {
      const s = String(url);
      const jsonResp = (data, status = 200) => ({
        ok: status >= 200 && status < 300,
        status,
        headers: { get: (k) => (k.toLowerCase() === "content-type" ? "application/json" : null) },
        json: async () => data,
      });
      if (s.startsWith("/v1/auth/web-refresh")) {
        return jsonResp({ token: "tok-w3c", user_id: "u1", username: "alice" });
      }
      if (s.startsWith("/v1/auth/media-cookie")) {
        return jsonResp({ status: "ok", expires_in: 1800 });
      }
      if (s.startsWith("/v1/auth/logout")) {
        return jsonResp({ status: "ok" });
      }
      if (s.startsWith("/v1/ratings?")) {
        const sp = new URLSearchParams(s.split("?")[1] || "");
        const offset = Number(sp.get("offset") || 0);
        requestedOffsets.push(offset);
        if (offset === 0) {
          return jsonResp({ tracks: all502.slice(0, 500), total: 502 });
        }
        await page2Gate;
        return jsonResp({ tracks: all502.slice(500, 502), total: 502 });
      }
      if (s.startsWith("/v1/genres")) return jsonResp({ genres: [] });
      if (s.startsWith("/v1/artists")) return jsonResp({ artists: [] });
      return jsonResp({ ok: true });
    };

    await import(pathToFileURL(path.join(tmpDir, "app.js")).href + `?w3c=${Date.now()}`);
    await new Promise((r) => setTimeout(r, 20));
    const ctx = globalThis.__w3cCtx;
    assert.ok(ctx && ctx.player && typeof ctx.onDislikeChange === "function");

    // 1. Real app.js loads both pages and passes ALL 502 records to its own player
    assert.deepEqual(requestedOffsets, [0, 500]);
    releasePage2();
    await new Promise((r) => setTimeout(r, 20));

    const loaded = ctx.player.getDislikedTracks();
    const loadedIds = new Set(loaded.map((t) => t.id));
    assert.equal(loaded.length, 502);
    assert.equal(loaded[0].id, "dis-1");
    assert.equal(loaded[501].id, "dis-502");
    assert.equal(loadedIds.has("dis-500"), true);
    assert.equal(loadedIds.has("dis-501"), true);

    // 2. Real app.js preserves in-flight user mutations over a delayed paginated snapshot
    requestedOffsets = [];
    page2Gate = new Promise((r) => { releasePage2 = r; });
    ctx.onAuthenticated();
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(requestedOffsets, [0, 500]);

    ctx.onDislikeChange({ id: "new-1", artist: "New", title: "Track" }, true);
    ctx.onDislikeChange({ id: "dis-1", artist: "Artist 1", title: "Disliked 1" }, false);
    releasePage2();
    await new Promise((r) => setTimeout(r, 20));

    const mergedIds = new Set(ctx.player.getDislikedTracks().map((t) => t.id));
    assert.equal(mergedIds.size, 502); // 502 - dis-1 + new-1
    assert.equal(mergedIds.has("dis-1"), false);
    assert.equal(mergedIds.has("new-1"), true);
    assert.equal(mergedIds.has("dis-502"), true);

    // 3. Real logout clears blacklist and cancels any subsequent in-flight load
    requestedOffsets = [];
    page2Gate = new Promise((r) => { releasePage2 = r; });
    ctx.onAuthenticated();
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(requestedOffsets, [0, 500]);
    await ctx.logout();
    assert.equal(ctx.player.getDislikedCount(), 0);
    releasePage2();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(ctx.player.getDislikedCount(), 0);
  } finally {
    delete globalThis.__w3cCtx;
    fs.rmSync(tmpDir, { recursive: true, force: true });
    if (origNavDesc) {
      Object.defineProperty(globalThis, "navigator", origNavDesc);
    }
    fakeWin.dispatch("pagehide", { persisted: false });
  }
});

test("P1-06 Web/Desktop error diagnostics are OFF by default and only send after explicit opt-in", async () => {
  const fs = await import("node:fs");
  const os = await import("node:os");
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "apertonodo-p106-"));
  for (const fname of fs.readdirSync(webDir)) {
    if (fname.endsWith(".js")) {
      fs.copyFileSync(path.join(webDir, fname), path.join(tmpDir, fname));
    }
  }
  const origAppSrc = fs.readFileSync(path.join(tmpDir, "app.js"), "utf-8");
  fs.writeFileSync(
    path.join(tmpDir, "app.js"),
    origAppSrc.replace("const ctx = {", "const ctx = globalThis.__p106Ctx = {"),
  );

  const store = new Map();
  const origLocalStorage = globalThis.localStorage;
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
  };

  const outlet = new FakeNode("MAIN", 1, "outlet");
  const bar = new FakeNode("DIV", 1, "player-bar");
  const drawer = new FakeNode("DIV", 1, "drawer");
  const sidebar = new FakeNode("NAV", 1, "sidebar");
  const tabBar = new FakeNode("NAV", 1, "tab-bar");
  const toast = new FakeNode("DIV", 1, "toast");
  const fakeDoc = makeFakeDocument({
    outlet,
    "player-bar": bar,
    drawer,
    sidebar,
    "tab-bar": tabBar,
    toast,
  });
  const fakeWin = makeFakeWindow();
  globalThis.document = fakeDoc;
  globalThis.window = fakeWin;
  fakeWin.location.hash = "#/settings";

  const reports = [];
  globalThis.fetch = async (url, init) => {
    const s = String(url);
    if (s === "/v1/auth/web-refresh") {
      return {
        ok: true, status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({ token: "tok-diag", user_id: "u1", username: "alice", expires_in: 86400 }),
      };
    }
    if (s === "/v1/reports") {
      reports.push(JSON.parse(init.body));
      return { ok: true, status: 202, headers: { get: () => "application/json" }, json: async () => ({ status: "accepted" }) };
    }
    if (s === "/v1/auth/subsonic-keys") {
      return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ keys: [] }) };
    }
    return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ items: [] }) };
  };

  try {
    await import(pathToFileURL(path.join(tmpDir, "app.js")).href + "?p106=" + Date.now());
    await new Promise((r) => setTimeout(r, 30));

    // 1. Default consent is OFF: error events MUST NOT send /v1/reports
    assert.equal(globalThis.__p106Ctx.isErrorReportsEnabled(), false);
    fakeWin.dispatch("error", { filename: "/app/player.js", lineno: 10 });
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(reports.length, 0);

    // 2. Toggle ON in Settings UI -> persists consent and sends anonymized report on next error
    const checkbox = findAll(outlet, (n) => n.tagName === "INPUT" && n.dataset && n.dataset.action === "toggle-error-reports")[0];
    assert.ok(checkbox, "diagnostics opt-in checkbox must exist in settings");
    assert.equal(checkbox.checked, false);
    checkbox.checked = true;
    checkbox.dispatch("change");
    assert.equal(globalThis.__p106Ctx.isErrorReportsEnabled(), true);
    assert.equal(store.get("apertonodo:error_reports"), "1");

    fakeWin.dispatch("error", { filename: "/app/player.js", lineno: 42 });
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(reports.length, 1);
    assert.equal(reports[0].kind, "web_js_error");
    assert.equal(reports[0].frames[0].file, "web:player.js");
    assert.equal(reports[0].frames[0].line, 42);

    // 3. Toggle OFF -> stops sending further reports and removes stored flag
    const checkbox2 = findAll(outlet, (n) => n.tagName === "INPUT" && n.dataset && n.dataset.action === "toggle-error-reports")[0];
    assert.ok(checkbox2);
    checkbox2.checked = false;
    checkbox2.dispatch("change");
    assert.equal(globalThis.__p106Ctx.isErrorReportsEnabled(), false);
    assert.equal(store.has("apertonodo:error_reports"), false);

    fakeWin.dispatch("error", { filename: "/app/catalog.js", lineno: 99 });
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(reports.length, 1);
  } finally {
    delete globalThis.__p106Ctx;
    fs.rmSync(tmpDir, { recursive: true, force: true });
    if (origLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = origLocalStorage;
    fakeWin.dispatch("pagehide", { persisted: false });
  }
});
"""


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


def test_spa_router_chrome_and_app_integration_node_suite() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        test_file = Path(tmp_dir) / "integration.test.mjs"
        test_file.write_text(NODE_INTEGRATION_TEST, encoding="utf-8")
        proc = subprocess.run(
            ["node", "--test", "--test-reporter=tap", str(test_file)],
            env={"WEB_DIR": str(WEB_DIR), "PATH": "/usr/local/bin:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
    output = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0, f"node integration tests failed:\n{output}"
    tests_m = re.search(r"^# tests (\d+)$", proc.stdout, re.M)
    pass_m = re.search(r"^# pass (\d+)$", proc.stdout, re.M)
    fail_m = re.search(r"^# fail (\d+)$", proc.stdout, re.M)
    skip_m = re.search(r"^# skipped (\d+)$", proc.stdout, re.M)
    assert tests_m and pass_m and fail_m and skip_m, f"unexpected TAP output:\n{output}"
    total = int(tests_m.group(1))
    passed = int(pass_m.group(1))
    failed = int(fail_m.group(1))
    skipped = int(skip_m.group(1))
    assert total >= 5, f"expected at least 5 executed node tests, got {total}:\n{output}"
    assert passed == total and failed == 0 and skipped == 0, output


def _strip_js_comments(source: str) -> str:
    return re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", "", source)


def _strip_html_comments(source: str) -> str:
    return re.sub(r"<!--[\s\S]*?-->", "", source)


def _extract_call_args(src: str, start_idx: int) -> str:
    idx = start_idx
    depth = 1
    while idx < len(src) and depth > 0:
        if src[idx] == "(":
            depth += 1
        elif src[idx] == ")":
            depth -= 1
        idx += 1
    return src[start_idx : idx - 1].strip()


def _extract_translation_keys(js_sources: dict[str, str], html_source: str) -> set[str]:
    found: set[str] = set()
    call_re = re.compile(r"\b(?:t|translate|showAlertKey|resetToAuth)\s*\(")
    for name, src in js_sources.items():
        for match in call_re.finditer(src):
            args = _extract_call_args(src, match.end())
            if args.startswith("ctx,"):
                args = args[4:].strip()
            first = args.split(",", 1)[0].strip()
            if first in ("null", "undefined", ""):
                continue
            found.update(re.findall(r'["\']([a-zA-Z0-9_]+)["\']', first))
        for match in re.finditer(r"\bmkLangBtn\s*\(", src):
            args = _extract_call_args(src, match.end())
            parts = args.split(",", 1)
            if len(parts) == 2:
                found.update(re.findall(r'["\']([a-zA-Z0-9_]+)["\']', parts[1]))
        if name == "app.js":
            for match in re.finditer(r"\bconst NAV_ITEMS\s*=\s*\[([\s\S]*?)\];", src):
                found.update(re.findall(r'\blabel\s*:\s*["\']([a-zA-Z0-9_]+)["\']', match.group(1)))
        if name == "library.js":
            for match in re.finditer(r"\bkey\s*:\s*[" + r'"\'' + r"]([a-zA-Z0-9_]+)[" + r'"\'' + r"]", src):
                found.add(match.group(1))
        if name == "views.js":
            for fn_match in re.finditer(r"\b(?:repeatLabelKey|mapPlayerErrorSpec)\s*\([^)]*\)\s*\{([\s\S]*?)\n\}", src):
                found.update(re.findall(r'\bkey\s*:\s*["\']([a-zA-Z0-9_]+)["\']', fn_match.group(1)))
                found.update(re.findall(r'\breturn\s+["\']([a-zA-Z0-9_]+)["\']', fn_match.group(1)))

    for match in re.finditer(
        r'\bdata-i18n(?:-[a-z]+)?\s*=\s*["\']([a-zA-Z0-9_]+)["\']',
        html_source,
    ):
        found.add(match.group(1))
    return found


def test_i18n_parity_zero_missing_zero_unused() -> None:
    i18n_text = (WEB_DIR / "i18n.js").read_text(encoding="utf-8")
    en_block = i18n_text.split("  ru: {")[0].split("  en: {")[1]
    ru_block = i18n_text.split("  ru: {")[1].split("};\n")[0]
    en_keys = re.findall(r"^\s{4}([a-zA-Z0-9_]+):", en_block, re.M)
    ru_keys = re.findall(r"^\s{4}([a-zA-Z0-9_]+):", ru_block, re.M)
    assert len(en_keys) == len(set(en_keys)), "duplicate EN keys"
    assert len(ru_keys) == len(set(ru_keys)), "duplicate RU keys"
    assert set(en_keys) == set(ru_keys), f"EN/RU mismatch: {set(en_keys) ^ set(ru_keys)}"

    key_set = set(en_keys)
    js_sources = {
        p.name: _strip_js_comments(p.read_text(encoding="utf-8"))
        for p in sorted(WEB_DIR.glob("*.js"))
        if p.name not in ("i18n.js", "sw.js")
    }
    html_source = _strip_html_comments((WEB_DIR / "index.html").read_text(encoding="utf-8"))

    used_keys = _extract_translation_keys(js_sources, html_source)
    missing = sorted(used_keys - key_set)
    assert missing == [], f"missing i18n keys: {missing}"

    unused = sorted(key_set - used_keys)
    assert unused == [], f"unused i18n keys: {unused}"


def test_mobile_player_keeps_volume_control_accessible() -> None:
    app_css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    mobile_match = re.search(r"@media\s*\(max-width:\s*899px\)\s*\{([\s\S]*?)\n\}", app_css)
    assert mobile_match is not None
    mobile_css = mobile_match.group(1)
    assert not re.search(r"\.player-volume\s*\{[^}]*display\s*:\s*none", mobile_css)
    assert not re.search(r"\.player-volume\s*,[^{]*\{[^}]*display\s*:\s*none", mobile_css)


def test_web_assets_hygiene_and_design_tokens() -> None:
    targets = [WEB_DIR / "index.html", WEB_DIR / "sw.js"]
    targets.extend(WEB_DIR / name for name in CSS_FILES)
    targets.extend(WEB_DIR / name for name in JS_MODULES)
    for path in targets:
        text = path.read_text(encoding="utf-8")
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

    app_css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    head = (ROOT / "DESIGN.md").read_text(encoding="utf-8").split("---")[1]
    design_colors = {c.upper() for c in re.findall(r"#[0-9A-Fa-f]{6,8}\b", head)}
    used_colors = {c.upper() for c in re.findall(r"#[0-9A-Fa-f]{3,8}\b", app_css)}
    assert used_colors <= design_colors
    root_match = re.search(r":root\s*\{([^}]*)\}", app_css)
    assert root_match is not None
    body = app_css.replace(root_match.group(1), "")
    assert re.findall(r"#[0-9A-Fa-f]{3,8}\b", body) == []
    defined = set(re.findall(r"--(\w+):", root_match.group(1)))
    used_vars = set(re.findall(r"var\(--(\w+)\)", app_css))
    assert used_vars == defined
