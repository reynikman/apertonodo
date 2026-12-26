"""W3B-03C: Podcasts & Audiobooks view module checks and Node unit tests."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"
MEDIA_JS = WEB_DIR / "media.js"
MEDIA_CSS = WEB_DIR / "media.css"
APP_CSS = WEB_DIR / "app.css"

FORBIDDEN_TOKENS = (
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

NODE_TEST_SCRIPT = r"""
import assert from "node:assert/strict";
import test from "node:test";
import { pathToFileURL } from "node:url";

class FakeNode {
  constructor(tag, text = "") {
    this.tagName = String(tag || "").toUpperCase();
    this.nodeType = tag === "#text" ? 3 : 1;
    this.children = [];
    this.attrs = {};
    this.dataset = {};
    this.listeners = new Map();
    this.className = "";
    this.textContent = text;
    this.value = "";
    this.disabled = false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatch(type, ev = {}) {
    const fns = this.listeners.get(type) || [];
    for (const fn of fns) fn(ev);
  }
  append(...nodes) {
    for (const n of nodes) this.children.push(typeof n === "string" ? new FakeNode("#text", n) : n);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
}

globalThis.Node = FakeNode;
globalThis.document = {
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => new FakeNode("#text", text),
};

function walk(root, out = []) {
  if (!root || typeof root !== "object") return out;
  out.push(root);
  if (Array.isArray(root.children)) {
    for (const c of root.children) walk(c, out);
  }
  return out;
}

function findAll(root, pred) {
  return walk(root).filter(pred);
}

function flush() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

function makePlayer() {
  const calls = { playQueue: [], seek: [], skipBy: [], setRate: [] };
  const subs = new Set();
  const state = { rate: 1 };
  return {
    calls,
    subs,
    playQueue: async (items, startIndex = 0) => { calls.playQueue.push({ items, startIndex }); },
    seek: (sec) => { calls.seek.push(sec); },
    skipBy: (delta) => { calls.skipBy.push(delta); },
    setRate: (rate) => { state.rate = rate; calls.setRate.push(rate); },
    getState: () => ({ ...state }),
    subscribe: (_name, fn) => {
      subs.add(fn);
      return () => subs.delete(fn);
    },
  };
}

const mediaUrl = pathToFileURL(process.env.MEDIA_JS_PATH).href;
const { isHttpsAudioUrl, mountPodcastsView, mountBooksView } = await import(mediaUrl);

test("isHttpsAudioUrl accepts only valid https URLs", () => {
  assert.equal(isHttpsAudioUrl("https://audio.example.com/ep1.mp3"), true);
  assert.equal(isHttpsAudioUrl("  HTTPS://cdn.example.org/a.m4a?x=1  "), true);
  assert.equal(isHttpsAudioUrl("http://audio.example.com/ep1.mp3"), false);
  assert.equal(isHttpsAudioUrl("javascript:alert(1)"), false);
  assert.equal(isHttpsAudioUrl("data:audio/mpeg;base64,AAAA"), false);
  assert.equal(isHttpsAudioUrl("https:audio.example.com/ep1.mp3"), false);
  assert.equal(isHttpsAudioUrl("https://"), false);
  assert.equal(isHttpsAudioUrl(""), false);
  assert.equal(isHttpsAudioUrl("   "), false);
  assert.equal(isHttpsAudioUrl(null), false);
  assert.equal(isHttpsAudioUrl(undefined), false);
  assert.equal(isHttpsAudioUrl(42), false);
});

test("podcasts view proxies https covers, blocks http covers, handles tabs & episodes", async () => {
  const root = new FakeNode("div");
  const player = makePlayer();
  const apiCalls = [];
  const feedA = "https://feeds.example.com/a.xml";
  const feedB = "https://feeds.example.com/b.xml";
  const imgHttps = "https://img.example.com/cover.jpg";

  const api = {
    getPodcasts: async () => {
      apiCalls.push("getPodcasts");
      return {
        podcasts: [
          { feed_url: feedA, title: "Alpha", author: "Host A", image: imgHttps, episodes: 2 },
          { feed_url: feedB, title: "Beta", author: "Host B", image: "http://insecure.example.com/c.jpg", episodes: 1 },
        ],
      };
    },
    getPodcastNew: async () => {
      apiCalls.push("getPodcastNew");
      return { episodes: [{ feed_url: feedA, feed_title: "Alpha", guid: "n1", title: "New Ep", audio_url: "https://cdn.example.com/new.mp3", duration_ms: 120000 }] };
    },
    getPodcastContinue: async () => {
      apiCalls.push("getPodcastContinue");
      return { episodes: [{ feed_url: feedA, feed_title: "Alpha", guid: "c1", title: "Cont Ep", audio_url: "https://cdn.example.com/c1.mp3", duration_ms: 180000, position_ms: 45000 }] };
    },
    searchPodcasts: async (q) => {
      apiCalls.push(`searchPodcasts:${q}`);
      return { podcasts: [{ feed_url: "https://feeds.example.com/s.xml", title: "Found", image: imgHttps, episodes: 5 }] };
    },
    subscribePodcast: async (p) => { apiCalls.push(`subscribe:${p.feed_url}`); return { result: "new" }; },
    unsubscribePodcast: async (p) => { apiCalls.push(`unsubscribe:${p.feed_url}`); return { removed: true }; },
    getPodcastEpisodes: async (url) => {
      apiCalls.push(`getPodcastEpisodes:${url}`);
      return {
        episodes: [
          { guid: "ep1", title: "Secure Ep", audio_url: "https://cdn.example.com/ep1.mp3", duration_ms: 300000, image: imgHttps },
          { guid: "ep2", title: "Plain Http Ep", audio_url: "http://cdn.example.com/ep2.mp3", duration_ms: 200000 },
        ],
      };
    },
    getPodcastProgress: async () => ({
      items: [{ feed_url: feedA, guid: "ep1", position_ms: 60000, done: false }],
    }),
    savePodcastProgress: async (p) => { apiCalls.push("savePodcastProgress"); return p; },
  };

  const view = mountPodcastsView(root, { api, player });
  await flush();

  const imgs = findAll(root, (n) => n.tagName === "IMG");
  assert.equal(imgs.length, 1);
  assert.equal(imgs[0].getAttribute("src"), `/v1/covers/podcast/image?u=${encodeURIComponent(imgHttps)}`);
  const fallbacks = findAll(root, (n) => String(n.className).includes("cover-fallback"));
  assert.equal(fallbacks.length, 1);

  const openBtns = findAll(root, (n) => n.dataset.action === "open-podcast");
  assert.equal(openBtns.length, 2);
  openBtns[0].dispatch("click");
  await flush();

  const playBtns = findAll(root, (n) => n.dataset.action === "play-episode");
  assert.equal(playBtns.length, 2);

  // Secure episode queues kind: "episode" and seeks to saved progress.
  playBtns[0].dispatch("click");
  await flush();
  assert.equal(player.calls.playQueue.length, 1);
  const queued = player.calls.playQueue[0].items;
  assert.equal(queued.length, 1);
  assert.equal(queued[0].kind, "episode");
  assert.equal(queued[0].feedUrl, feedA);
  assert.equal(queued[0].guid, "ep1");
  assert.equal(queued[0].artworkUrl, `/v1/covers/podcast/image?u=${encodeURIComponent(imgHttps)}`);
  assert.equal(queued[0].startTimeSec, 60);
  assert.deepEqual(player.calls.seek, []);

  // Insecure http:// episode must NOT call playQueue and must show warning.
  playBtns[1].dispatch("click");
  await flush();
  assert.equal(player.calls.playQueue.length, 1);
  const warnings = findAll(root, (n) => String(n.className).includes("media-warning"));
  assert.ok(warnings.length >= 1);

  // Playback skip and speed controls.
  const controlBtns = findAll(root, (n) => String(n.className).includes("media-btn-control"));
  controlBtns[0].dispatch("click");
  controlBtns[1].dispatch("click");
  assert.deepEqual(player.calls.skipBy, [-15, 30]);
  const speedSel = findAll(root, (n) => String(n.className).includes("media-speed-select"))[0];
  speedSel.value = "1.5";
  speedSel.dispatch("change");
  assert.deepEqual(player.calls.setRate, [1.5]);

  // Switch subtabs: new, continue, search + subscribe.
  let tabs = findAll(root, (n) => n.getAttribute("role") === "tab");
  tabs[1].dispatch("click");
  await flush();
  assert.ok(apiCalls.includes("getPodcastNew"));

  tabs = findAll(root, (n) => n.getAttribute("role") === "tab");
  tabs[2].dispatch("click");
  await flush();
  assert.ok(apiCalls.includes("getPodcastContinue"));

  tabs = findAll(root, (n) => n.getAttribute("role") === "tab");
  tabs[3].dispatch("click");
  await flush();
  const input = findAll(root, (n) => n.tagName === "INPUT")[0];
  input.value = "tech";
  const form = findAll(root, (n) => n.tagName === "FORM")[0];
  form.dispatch("submit", { preventDefault() {} });
  await flush();
  assert.ok(apiCalls.includes("searchPodcasts:tech"));
  const subBtn = findAll(root, (n) => n.dataset.action === "subscribe")[0];
  subBtn.dispatch("click");
  await flush();
  assert.ok(apiCalls.includes("subscribe:https://feeds.example.com/s.xml"));

  // Unsubscribe from subscriptions tab.
  tabs = findAll(root, (n) => n.getAttribute("role") === "tab");
  tabs[0].dispatch("click");
  await flush();
  const unsubBtn = findAll(root, (n) => n.dataset.action === "unsubscribe")[0];
  unsubBtn.dispatch("click");
  await flush();
  assert.ok(apiCalls.includes(`unsubscribe:${feedA}`));

  assert.equal(player.subs.size, 1);
  view.dispose();
  assert.equal(player.subs.size, 0);
  assert.equal(root.children.length, 0);
});

test("podcasts dispose aborts pending fetch and suppresses late DOM writes", async () => {
  const root = new FakeNode("div");
  const player = makePlayer();
  let aborted = false;
  let resolveFetch = null;
  const api = {
    getPodcasts: ({ signal }) => new Promise((resolve) => {
      signal.addEventListener("abort", () => { aborted = true; });
      resolveFetch = resolve;
    }),
  };

  const view = mountPodcastsView(root, { api, player });
  assert.ok(root.children.length > 0);
  view.dispose();
  assert.equal(aborted, true);
  assert.equal(root.children.length, 0);
  resolveFetch({ podcasts: [{ feed_url: "https://feeds.example.com/late.xml", title: "Late" }] });
  await flush();
  assert.equal(root.children.length, 0);
});

test("books view handles shelf, search, add/remove, chapter queue & resume", async () => {
  const root = new FakeNode("div");
  const player = makePlayer();
  const apiCalls = [];
  const bookId = "11111111-1111-1111-1111-111111111111";

  const api = {
    getBookShelf: async () => {
      apiCalls.push("getBookShelf");
      return { books: [{ id: bookId, title: "Dune", author: "Frank Herbert", parts: 2 }] };
    },
    getBookPositions: async () => ({
      items: [{ book_id: bookId, part: 2, position_ms: 90000, finished: false }],
    }),
    getBook: async (id) => {
      apiCalls.push(`getBook:${id}`);
      return {
        book: { id, title: "Dune", author: "Frank Herbert", parts: 2 },
        parts: [
          { number: 1, title: "Part One", start_ms: 0, end_ms: 120000 },
          { number: 2, title: "Part Two", start_ms: 120000, end_ms: 300000 },
        ],
      };
    },
    searchBooks: async (q) => {
      apiCalls.push(`searchBooks:${q}`);
      return { books: [{ ref: "ref-1", title: "Foundation", author: "Asimov" }] };
    },
    addBookToShelf: async (p) => { apiCalls.push(`add:${p.ref}`); return { state: "ok" }; },
    removeBookFromShelf: async (id) => { apiCalls.push(`remove:${id}`); return null; },
  };

  const view = mountBooksView(root, { api, player });
  await flush();
  assert.ok(apiCalls.includes("getBookShelf"));

  const openBtn = findAll(root, (n) => n.dataset.action === "open-book")[0];
  openBtn.dispatch("click");
  await flush();
  assert.ok(apiCalls.includes(`getBook:${bookId}`));

  const chapterBtns = findAll(root, (n) => n.dataset.action === "play-chapter");
  assert.equal(chapterBtns.length, 2);
  chapterBtns[1].dispatch("click");
  await flush();
  assert.equal(player.calls.playQueue.length, 1);
  assert.equal(player.calls.playQueue[0].startIndex, 1);
  const chapters = player.calls.playQueue[0].items;
  assert.equal(chapters.length, 2);
  assert.equal(chapters[0].kind, "chapter");
  assert.equal(chapters[0].bookId, bookId);
  assert.equal(chapters[0].part, 1);
  assert.equal(chapters[0].durationMs, 120000);
  assert.equal(chapters[1].part, 2);
  assert.equal(chapters[1].durationMs, 180000);
  assert.equal(chapters[1].startTimeSec, 90);
  assert.deepEqual(player.calls.seek, []);

  // Search and add to shelf.
  const tabs = findAll(root, (n) => n.getAttribute("role") === "tab");
  tabs[1].dispatch("click");
  await flush();
  const input = findAll(root, (n) => n.tagName === "INPUT")[0];
  input.value = "Foundation";
  findAll(root, (n) => n.tagName === "FORM")[0].dispatch("submit", { preventDefault() {} });
  await flush();
  assert.ok(apiCalls.includes("searchBooks:Foundation"));
  findAll(root, (n) => n.dataset.action === "add-book")[0].dispatch("click");
  await flush();
  assert.ok(apiCalls.includes("add:ref-1"));

  // Remove from shelf.
  findAll(root, (n) => n.dataset.action === "remove-book")[0].dispatch("click");
  await flush();
  assert.ok(apiCalls.includes(`remove:${bookId}`));

  view.dispose();
  assert.equal(player.subs.size, 0);
  assert.equal(root.children.length, 0);
});

test("search tab with empty query aborts initial load and blocks stale render", async () => {
  for (const kind of ["podcasts", "books"]) {
    const root = new FakeNode("div");
    const player = makePlayer();
    let aborted = false;
    let resolveInitial = null;
    const deferred = ({ signal }) => new Promise((resolve) => {
      signal.addEventListener("abort", () => { aborted = true; });
      resolveInitial = resolve;
    });
    const api = kind === "podcasts"
      ? { getPodcasts: deferred }
      : { getBookShelf: deferred };

    const view = kind === "podcasts"
      ? mountPodcastsView(root, { api, player })
      : mountBooksView(root, { api, player });

    const tabs = findAll(root, (n) => n.getAttribute("role") === "tab");
    const searchTab = tabs[tabs.length - 1];
    searchTab.dispatch("click");
    assert.equal(aborted, true, `${kind}: initial load should be aborted`);
    assert.equal(findAll(root, (n) => n.tagName === "FORM").length, 1);

    resolveInitial(
      kind === "podcasts"
        ? { podcasts: [{ feed_url: "https://feeds.example.com/late.xml", title: "Stale Pod" }] }
        : { books: [{ id: "b-stale", title: "Stale Book" }] },
    );
    await flush();
    assert.equal(findAll(root, (n) => n.tagName === "FORM").length, 1, `${kind}: search form overwritten`);
    assert.equal(findAll(root, (n) => String(n.className).includes("media-row")).length, 0);
    view.dispose();
  }
});

test("stale unsubscribe/remove from card A does not close card B", async () => {
  // Podcasts
  {
    const root = new FakeNode("div");
    const player = makePlayer();
    const feedA = "https://feeds.example.com/a.xml";
    const feedB = "https://feeds.example.com/b.xml";
    let resolveUnsub = null;
    const api = {
      getPodcasts: async () => ({
        podcasts: [
          { feed_url: feedA, title: "Pod A" },
          { feed_url: feedB, title: "Pod B" },
        ],
      }),
      getPodcastEpisodes: async (url) => ({
        episodes: [{ guid: url, title: url === feedB ? "Ep B" : "Ep A", audio_url: "https://cdn.example.com/e.mp3" }],
      }),
      getPodcastProgress: async () => ({ items: [] }),
      unsubscribePodcast: () => new Promise((resolve) => { resolveUnsub = resolve; }),
    };
    const view = mountPodcastsView(root, { api, player });
    await flush();
    findAll(root, (n) => n.dataset.action === "open-podcast")[0].dispatch("click");
    await flush();
    findAll(root, (n) => n.dataset.action === "unsubscribe")[0].dispatch("click");
    // Navigate back and open podcast B before A's unsubscribe resolves.
    findAll(root, (n) => n.tagName === "BUTTON" && !n.dataset.action && n.className === "media-btn")[0].dispatch("click");
    await flush();
    findAll(root, (n) => n.dataset.action === "open-podcast")[1].dispatch("click");
    await flush();
    assert.ok(findAll(root, (n) => n.textContent === "Ep B").length === 1);

    resolveUnsub({ removed: true });
    await flush();
    assert.ok(findAll(root, (n) => n.textContent === "Ep B").length === 1, "Pod B should remain open");
    view.dispose();
  }

  // Books
  {
    const root = new FakeNode("div");
    const player = makePlayer();
    let resolveRemove = null;
    const api = {
      getBookShelf: async () => ({
        books: [
          { id: "book-a", title: "Book A", parts: 1 },
          { id: "book-b", title: "Book B", parts: 1 },
        ],
      }),
      getBookPositions: async () => ({ items: [] }),
      getBook: async (id) => ({
        book: { id, title: id === "book-b" ? "Book B" : "Book A" },
        parts: [{ number: 1, title: id === "book-b" ? "Ch B" : "Ch A", start_ms: 0, end_ms: 10000 }],
      }),
      removeBookFromShelf: () => new Promise((resolve) => { resolveRemove = resolve; }),
    };
    const view = mountBooksView(root, { api, player });
    await flush();
    findAll(root, (n) => n.dataset.action === "open-book")[0].dispatch("click");
    await flush();
    findAll(root, (n) => n.dataset.action === "remove-book")[0].dispatch("click");
    // Navigate back and open book B before A's remove resolves.
    findAll(root, (n) => n.tagName === "BUTTON" && !n.dataset.action && n.className === "media-btn")[0].dispatch("click");
    await flush();
    findAll(root, (n) => n.dataset.action === "open-book")[1].dispatch("click");
    await flush();
    assert.ok(findAll(root, (n) => n.textContent === "Ch B").length === 1);

    resolveRemove(null);
    await flush();
    assert.ok(findAll(root, (n) => n.textContent === "Ch B").length === 1, "Book B should remain open");
    view.dispose();
  }
});

test("podcasts new tab loads saved progress and cover proxy requires exact https:// prefix", async () => {
  const root = new FakeNode("div");
  const player = makePlayer();
  const feedA = "https://feeds.example.com/a.xml";
  const goodCover = "https://img.example.com/ok.jpg";
  let progressCalls = 0;
  const api = {
    getPodcasts: async () => ({
      podcasts: [
        { feed_url: feedA, title: "Alpha", image: " HTTPS://img.example.com/bad-prefix.jpg" },
        { feed_url: "https://feeds.example.com/b.xml", title: "Beta", image: goodCover },
      ],
    }),
    getPodcastNew: async () => ({
      episodes: [
        { feed_url: feedA, feed_title: "Alpha", guid: "n1", title: "New Ep", audio_url: "https://cdn.example.com/n1.mp3", duration_ms: 120000 },
      ],
    }),
    getPodcastProgress: async () => {
      progressCalls += 1;
      return { items: [{ feed_url: feedA, guid: "n1", position_ms: 60000, done: false }] };
    },
  };

  const view = mountPodcastsView(root, { api, player });
  await flush();
  const imgs = findAll(root, (n) => n.tagName === "IMG");
  assert.equal(imgs.length, 1);
  assert.equal(imgs[0].getAttribute("src"), `/v1/covers/podcast/image?u=${encodeURIComponent(goodCover)}`);

  // Switch immediately to New tab and play episode missing inline position_ms.
  const tabs = findAll(root, (n) => n.getAttribute("role") === "tab");
  tabs[1].dispatch("click");
  await flush();
  assert.ok(progressCalls >= 1, "getPodcastProgress should be called on New tab");
  findAll(root, (n) => n.dataset.action === "play-episode")[0].dispatch("click");
  await flush();
  assert.equal(player.calls.playQueue.length, 1);
  assert.equal(player.calls.playQueue[0].items[0].startTimeSec, 60);
  assert.deepEqual(player.calls.seek, []);
  view.dispose();
});

test("rapid book chapter switch A (delayed, 420s) -> B (fast, 0s) does not seek B to 420s", async () => {
  const { createPlayer } = await import(new URL("./player.js", mediaUrl).href);
  const root = new FakeNode("div");
  const bookId = "22222222-2222-2222-2222-222222222222";
  const audio = {
    preload: "",
    src: "",
    currentTime: 0,
    duration: 600,
    volume: 1,
    muted: false,
    playbackRate: 1,
    paused: true,
    error: null,
    addEventListener() {},
    removeEventListener() {},
    removeAttribute(attr) { if (attr === "src") this.src = ""; },
    load() {},
    play() { this.paused = false; return Promise.resolve(); },
    pause() { this.paused = true; },
  };
  let resolveA;
  let delayA = true;
  const api = {
    ensureMediaCookie: async () => ({ status: "ok" }),
    getBookShelf: async () => ({ books: [{ id: bookId, title: "Long Book", parts: 2 }] }),
    getBookPositions: async () => ({
      items: [{ book_id: bookId, part: 1, position_ms: 420_000, finished: false }],
    }),
    getBook: async (id) => ({
      book: { id, title: "Long Book", parts: 2 },
      parts: [
        { number: 1, title: "Chapter A", start_ms: 0, end_ms: 600_000 },
        { number: 2, title: "Chapter B", start_ms: 600_000, end_ms: 1_200_000 },
      ],
    }),
    playBookPart: async (_id, part) => {
      if (part === 1) {
        if (delayA) return new Promise((resolve) => { resolveA = resolve; });
        return { token: "A" };
      }
      return { token: "B" };
    },
  };
  const player = createPlayer(api, { audioFactory: () => audio });
  const view = mountBooksView(root, { api, player });
  await flush();
  findAll(root, (n) => n.dataset.action === "open-book")[0].dispatch("click");
  await flush();

  const chapterBtns = findAll(root, (n) => n.dataset.action === "play-chapter");
  chapterBtns[0].dispatch("click");
  await flush();
  chapterBtns[1].dispatch("click");
  await flush();
  assert.equal(audio.src, "/v1/stream/B");
  assert.equal(audio.currentTime, 0);

  resolveA({ token: "A" });
  await flush();
  await flush();
  assert.equal(audio.src, "/v1/stream/B");
  assert.equal(audio.currentTime, 0);

  // Active chapter A load restores its saved 420s position through startTimeSec.
  delayA = false;
  chapterBtns[0].dispatch("click");
  await flush();
  await flush();
  assert.equal(audio.src, "/v1/stream/A");
  assert.equal(audio.currentTime, 420);

  view.dispose();
  player.dispose();
});
"""


def test_media_js_passes_node_check() -> None:
    proc = subprocess.run(
        ["node", "--check", str(MEDIA_JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node --check failed: {proc.stderr}"


def test_media_js_and_css_static_invariants() -> None:
    js_text = MEDIA_JS.read_text(encoding="utf-8")
    css_text = MEDIA_CSS.read_text(encoding="utf-8")
    app_css = APP_CSS.read_text(encoding="utf-8")

    for name, text in (("media.js", js_text), ("media.css", css_text)):
        assert "flowtune" not in text.lower(), name
        for token in FORBIDDEN_TOKENS:
            assert token not in text, f"{token} found in {name}"
        assert re.findall(r"(?:https?:)?//[A-Za-z0-9]", text) == [], name

    exports = set(re.findall(r"^export\s+function\s+(\w+)", js_text, flags=re.MULTILINE))
    assert exports == {"isHttpsAudioUrl", "mountPodcastsView", "mountBooksView"}

    assert re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_text) == []
    assert re.findall(r"\b(?:rgb|rgba|hsl|hsla)\(", css_text) == []

    root_match = re.search(r":root\s*\{([^}]*)\}", app_css)
    assert root_match is not None
    defined_vars = set(re.findall(r"--(\w+):", root_match.group(1)))
    used_vars = set(re.findall(r"var\(--(\w+)\)", css_text))
    assert used_vars and used_vars <= defined_vars

    for selector in (".media-tab", ".media-btn", ".media-speed-select", ".media-search-input"):
        block = re.search(rf"{re.escape(selector)}(?![\w-])(?:,[^{{]*)?\s*\{{([^}}]*)\}}", css_text)
        assert block is not None, selector
        assert "min-height: 48px" in block.group(1), selector


def test_media_views_node_behavior() -> None:
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        test_file = Path(tmp) / "media_views.test.mjs"
        test_file.write_text(NODE_TEST_SCRIPT, encoding="utf-8")
        proc = subprocess.run(
            ["node", "--test", str(test_file)],
            env={"MEDIA_JS_PATH": str(MEDIA_JS), "PATH": os.environ.get("PATH", "")},
            capture_output=True,
            text=True,
            check=False,
        )
    assert proc.returncode == 0, f"node --test failed:\n{proc.stdout}\n{proc.stderr}"
    assert "# tests 0" not in proc.stdout, f"node --test ran 0 tests:\n{proc.stdout}"
    assert "# fail 0" in proc.stdout, f"node --test reported failures:\n{proc.stdout}"
