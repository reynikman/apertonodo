"""W3B-04B: library.js, settings.js, and library.css syntax, unit tests, and static hygiene."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT / "server" / "app" / "data" / "web"
JS_FILES = ("library.js", "settings.js")
CSS_FILE = "library.css"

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
    "<script",
    "<style",
)

RAW_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
RAW_FUNC_COLOR_RE = re.compile(r"\b(?:rgba?|hsla?)\s*\(", re.IGNORECASE)
T_KEY_RE = re.compile(r"""\bt\(\s*["']([A-Za-z0-9_]+)["']""")
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")

NODE_TEST = r"""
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
    this.value = "";
    this.disabled = false;
    this.attrs = new Map();
    this.dataset = {};
    this.listeners = new Map();
    this.children = [];
  }
  setAttribute(k, v) {
    this.attrs.set(k, String(v));
    if (k === "disabled") this.disabled = true;
  }
  getAttribute(k) { return this.attrs.get(k); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  async dispatch(type, ev = { preventDefault() {} }) {
    for (const fn of [...(this.listeners.get(type) || [])]) {
      await fn(ev);
    }
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = [...items]; }
  remove() {}
  select() {}
}

function walk(node, out = []) {
  if (!node || typeof node !== "object") return out;
  out.push(node);
  for (const child of node.children || []) walk(child, out);
  return out;
}

function findAll(root, pred) {
  return walk(root).filter(pred);
}

function findOne(root, pred) {
  return findAll(root, pred)[0] || null;
}

function textOf(node) {
  return walk(node)
    .map((n) => (n.textContent ? n.textContent : ""))
    .join("");
}

async function flush() {
  for (let i = 0; i < 6; i += 1) {
    await new Promise((r) => setImmediate(r));
  }
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

globalThis.Node = FakeNode;
globalThis.document = {
  documentElement: { lang: "en" },
  body: new FakeNode("BODY", 1),
  createElement: (tag) => new FakeNode(tag.toUpperCase(), 1),
  createTextNode: (text) => {
    const n = new FakeNode("#text", 3);
    n.textContent = String(text);
    return n;
  },
  execCommand: () => true,
};

test("library.js favorites queue play, remove, and add to playlist dialog", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const calls = [];
  const played = [];
  const api = {
    getFavorites: async () => ({
      tracks: [
        { id: "t1", title: "Track One", artist: "Artist A", duration_ms: 120000 },
        { id: "t2", title: "Track Two", artist: "Artist B", duration_ms: 180000 },
      ],
    }),
    removeFavorite: async (id) => { calls.push(["removeFavorite", id]); return { status: "ok" }; },
    getPlaylists: async () => ({ playlists: [{ id: "p1", name: "Mix", tracks: 2 }] }),
    addPlaylistTrack: async (pid, tid) => { calls.push(["addPlaylistTrack", pid, tid]); return { status: "ok" }; },
  };
  const player = { playQueue: (items, idx) => played.push({ items, idx }) };

  const view = mountLibraryView(root, { api, player, undoDelayMs: 0 });
  await flush();

  assert.equal(findAll(root, (n) => n.dataset?.trackId).length, 2);
  await findOne(root, (n) => n.dataset?.action === "play-favorites").dispatch("click");
  assert.equal(played.length, 1);
  assert.equal(played[0].items.length, 2);
  assert.equal(played[0].idx, 0);

  await findOne(root, (n) => n.dataset?.addToPlaylistId === "t1").dispatch("click");
  await flush();
  await findOne(root, (n) => n.dataset?.pickPlaylistId === "p1").dispatch("click");
  await flush();
  assert.deepEqual(calls[0], ["addPlaylistTrack", "p1", "t1"]);

  await findOne(root, (n) => n.dataset?.removeFavoriteId === "t1").dispatch("click");
  await flush();
  assert.deepEqual(calls[1], ["removeFavorite", "t1"]);
  assert.equal(findAll(root, (n) => n.dataset?.trackId).length, 1);

  view.dispose();
  assert.equal(root.children.length, 0);
});

test("library.js playlists CRUD, reorder, and inline delete confirmation", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const calls = [];
  const api = {
    getPlaylists: async () => ({ playlists: [{ id: "p1", name: "Road", tracks: 2 }] }),
    createPlaylist: async (name) => {
      calls.push(["create", name]);
      return { id: "p2", name, tracks: 0 };
    },
    getPlaylist: async (id) => ({
      id,
      name: "Road",
      tracks: [
        { id: "t1", title: "First", artist: "A", duration_ms: 100000 },
        { id: "t2", title: "Second", artist: "B", duration_ms: 110000 },
      ],
    }),
    renamePlaylist: async (id, name) => { calls.push(["rename", id, name]); return { status: "ok" }; },
    reorderPlaylist: async (id, ids) => { calls.push(["reorder", id, ids]); return { status: "ok" }; },
    removePlaylistTrack: async (id, tid) => { calls.push(["removeTrack", id, tid]); return { status: "ok" }; },
    deletePlaylist: async (id) => { calls.push(["delete", id]); return { status: "ok" }; },
  };

  const view = mountLibraryView(root, { api, undoDelayMs: 0 }, { tab: "playlists" });
  await flush();

  const createForm = findOne(root, (n) => n.dataset?.form === "create-playlist");
  findOne(createForm, (n) => n.tagName === "INPUT").value = "Chill";
  await createForm.dispatch("submit");
  await flush();
  assert.deepEqual(calls[0], ["create", "Chill"]);
  assert.equal(findAll(root, (n) => n.dataset?.openPlaylistId).length, 2);

  await findOne(root, (n) => n.dataset?.openPlaylistId === "p1").dispatch("click");
  await flush();

  const renameForm = findOne(root, (n) => n.dataset?.form === "rename-playlist");
  findOne(renameForm, (n) => n.tagName === "INPUT").value = "Highway";
  await renameForm.dispatch("submit");
  await flush();
  assert.deepEqual(calls[1], ["rename", "p1", "Highway"]);

  await findOne(root, (n) => n.dataset?.moveDownTrackId === "t1").dispatch("click");
  await flush();
  assert.deepEqual(calls[2], ["reorder", "p1", ["t2", "t1"]]);
  const rowsAfterMove = findAll(root, (n) => n.dataset?.playlistTrackId).map((n) => n.dataset.playlistTrackId);
  assert.deepEqual(rowsAfterMove, ["t2", "t1"]);

  await findOne(root, (n) => n.dataset?.removePlaylistTrackId === "t2").dispatch("click");
  await flush();
  assert.deepEqual(calls[3], ["removeTrack", "p1", "t2"]);
  assert.equal(findAll(root, (n) => n.dataset?.playlistTrackId).length, 1);

  await findOne(root, (n) => n.dataset?.action === "delete-playlist").dispatch("click");
  assert.ok(findOne(root, (n) => n.dataset?.action === "confirm-delete-playlist"));
  assert.equal(calls.filter((c) => c[0] === "delete").length, 0);
  await findOne(root, (n) => n.dataset?.action === "confirm-delete-playlist").dispatch("click");
  await flush();
  assert.equal(calls.filter((c) => c[0] === "delete").length, 1);
  assert.equal(calls.length, 5);
  assert.deepEqual(calls[4], ["delete", "p1"]);

  view.dispose();
  assert.equal(root.children.length, 0);
});

test("library.js ratings stars, dislike toggle, and clear", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const calls = [];
  const api = {
    getRatings: async (params) => {
      if (params?.disliked) {
        return {
          tracks: [{ id: "t1", title: "Track", artist: "Art", stars: 0, disliked: true }],
        };
      }
      return {
        tracks: [{ id: "t1", title: "Track", artist: "Art", stars: 3, disliked: false }],
      };
    },
    setRating: async (id, stars, disliked) => {
      calls.push([id, stars, disliked]);
      return { stars, disliked };
    },
  };

  const view = mountLibraryView(root, { api }, { tab: "ratings" });
  await flush();

  await findOne(root, (n) => n.dataset?.rateStars === "5").dispatch("click");
  await flush();
  assert.deepEqual(calls[0], ["t1", 5, false]);

  // Disliking in Rated mode (disliked: false) removes the track immediately
  await findOne(root, (n) => n.dataset?.dislikeTrackId === "t1").dispatch("click");
  await flush();
  assert.deepEqual(calls[1], ["t1", 0, true]);
  assert.equal(findAll(root, (n) => n.dataset?.ratedTrackId).length, 0);

  // Switch to Blacklist mode to see the disliked track and clear it
  await findOne(root, (n) => n.dataset?.action === "ratings-mode-disliked").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.dislikeTrackId === "t1").getAttribute("aria-pressed"), "true");

  await findOne(root, (n) => n.dataset?.clearRatingTrackId === "t1").dispatch("click");
  await flush();
  assert.deepEqual(calls[2], ["t1", 0, false]);
  assert.equal(findAll(root, (n) => n.dataset?.ratedTrackId).length, 0);

  view.dispose();
});

test("library.js history pause toggle, remove entry, and clear with confirmation", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const calls = [];
  const futureUntil = new Date(Date.now() + 3 * 3600 * 1000).toISOString();
  const api = {
    getHistory: async () => ({
      tracks: [
        { id: "h1", title: "One", artist: "A", played_at: "2025-01-02T10:00:00Z" },
        { id: "h2", title: "Two", artist: "B", played_at: "2025-01-02T09:00:00Z" },
      ],
    }),
    getHistoryPause: async () => ({ paused: false, until: null }),
    setHistoryPause: async (paused, hours) => {
      calls.push(["pause", paused, hours ?? null]);
      return { paused, until: paused ? futureUntil : null };
    },
    removeHistory: async (id, playedAt) => {
      calls.push(["remove", id, playedAt]);
      return { removed: 1 };
    },
    clearHistory: async () => { calls.push(["clear"]); return { removed: 1 }; },
  };

  const view = mountLibraryView(root, { api }, { tab: "history" });
  await flush();

  assert.equal(textOf(findOne(root, (n) => n.dataset?.action === "toggle-history-pause")), "Pause history");
  await findOne(root, (n) => n.dataset?.action === "toggle-history-pause").dispatch("click");
  await flush();
  assert.deepEqual(calls[0], ["pause", true, 3]);
  assert.equal(textOf(findOne(root, (n) => n.dataset?.action === "toggle-history-pause")), "Resume history");

  await findOne(root, (n) => n.dataset?.action === "toggle-history-pause").dispatch("click");
  await flush();
  assert.deepEqual(calls[1], ["pause", false, null]);

  await findOne(root, (n) => n.dataset?.removeHistoryId === "h1").dispatch("click");
  await flush();
  assert.deepEqual(calls[2], ["remove", "h1", "2025-01-02T10:00:00Z"]);
  assert.equal(findAll(root, (n) => n.dataset?.historyId).length, 1);

  await findOne(root, (n) => n.dataset?.action === "clear-history").dispatch("click");
  assert.ok(findOne(root, (n) => n.dataset?.action === "confirm-clear-history"));
  assert.equal(calls.filter((c) => c[0] === "clear").length, 0);
  await findOne(root, (n) => n.dataset?.action === "confirm-clear-history").dispatch("click");
  await flush();
  assert.equal(calls.filter((c) => c[0] === "clear").length, 1);
  assert.deepEqual(calls[3], ["clear"]);
  assert.equal(findAll(root, (n) => n.dataset?.historyId).length, 0);

  view.dispose();
});

test("library.js removeHistory distinguishes rows by (id, played_at)", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const calls = [];
  const api = {
    getHistory: async () => ({
      tracks: [
        { id: "h1", title: "Repeat", artist: "A", played_at: "2025-01-02T10:00:00Z" },
        { id: "h1", title: "Repeat", artist: "A", played_at: "2025-01-02T08:00:00Z" },
      ],
    }),
    getHistoryPause: async () => ({ paused: false, until: null }),
    removeHistory: async (id, playedAt) => {
      calls.push([id, playedAt]);
      return { removed: 1 };
    },
  };
  const view = mountLibraryView(root, { api }, { tab: "history" });
  await flush();
  await findOne(root, (n) => n.dataset?.removeHistoryId === "h1").dispatch("click");
  await flush();
  assert.deepEqual(calls, [["h1", "2025-01-02T10:00:00Z"]]);
  assert.equal(findAll(root, (n) => n.dataset?.historyId).length, 1);
  view.dispose();
});

test("library.js playlist switch isolates stale A mutations from B", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const dReorder = deferred();
  const dRename = deferred();
  const dDelete = deferred();
  const dRemove = deferred();
  const api = {
    getPlaylists: async () => ({
      playlists: [
        { id: "pA", name: "Playlist A", tracks: 2 },
        { id: "pB", name: "Playlist B", tracks: 2 },
      ],
    }),
    getPlaylist: async (id) =>
      id === "pA"
        ? { id: "pA", name: "Playlist A", tracks: [{ id: "a1", title: "A1" }, { id: "a2", title: "A2" }] }
        : { id: "pB", name: "Playlist B", tracks: [{ id: "b1", title: "B1" }, { id: "b2", title: "B2" }] },
    reorderPlaylist: () => dReorder.promise,
    renamePlaylist: () => dRename.promise,
    deletePlaylist: () => dDelete.promise,
    removePlaylistTrack: () => dRemove.promise,
  };

  const view = mountLibraryView(root, { api, undoDelayMs: 0 }, { tab: "playlists" });
  await flush();
  await findOne(root, (n) => n.dataset?.openPlaylistId === "pA").dispatch("click");
  await flush();

  const renameForm = findOne(root, (n) => n.dataset?.form === "rename-playlist");
  findOne(renameForm, (n) => n.tagName === "INPUT").value = "Renamed A";
  renameForm.dispatch("submit");
  findOne(root, (n) => n.dataset?.moveDownTrackId === "a1").dispatch("click");
  await findOne(root, (n) => n.dataset?.action === "delete-playlist").dispatch("click");
  findOne(root, (n) => n.dataset?.action === "confirm-delete-playlist").dispatch("click");
  await flush();

  await findOne(root, (n) => n.dataset?.action === "playlist-back").dispatch("click");
  await flush();
  await findOne(root, (n) => n.dataset?.openPlaylistId === "pB").dispatch("click");
  await flush();

  dReorder.resolve({ status: "ok" });
  dRename.resolve({ status: "ok" });
  dDelete.resolve({ status: "ok" });
  dRemove.resolve({ status: "ok" });
  await flush();

  assert.equal(textOf(findOne(root, (n) => n.tagName === "H2")), "Playlist B");
  assert.deepEqual(
    findAll(root, (n) => n.dataset?.playlistTrackId).map((n) => n.dataset.playlistTrackId),
    ["b1", "b2"],
  );
  view.dispose();
});

test("library.js concurrent playlist reorder serializes moves", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const reorderCalls = [];
  const d1 = deferred();
  const api = {
    getPlaylists: async () => ({ playlists: [{ id: "p1", name: "Four", tracks: 4 }] }),
    getPlaylist: async () => ({
      id: "p1",
      name: "Four",
      tracks: [
        { id: "A", title: "A" },
        { id: "B", title: "B" },
        { id: "C", title: "C" },
        { id: "D", title: "D" },
      ],
    }),
    reorderPlaylist: (id, ids) => {
      reorderCalls.push(ids);
      return reorderCalls.length === 1 ? d1.promise : Promise.resolve({ status: "ok" });
    },
  };

  const view = mountLibraryView(root, { api, undoDelayMs: 0 }, { tab: "playlists" });
  await flush();
  await findOne(root, (n) => n.dataset?.openPlaylistId === "p1").dispatch("click");
  await flush();

  findOne(root, (n) => n.dataset?.moveDownTrackId === "A").dispatch("click");
  assert.equal(findOne(root, (n) => n.dataset?.moveUpTrackId === "D").disabled, true);
  await findOne(root, (n) => n.dataset?.moveUpTrackId === "D").dispatch("click");
  assert.equal(reorderCalls.length, 1);

  d1.resolve({ status: "ok" });
  await flush();
  assert.deepEqual(
    findAll(root, (n) => n.dataset?.playlistTrackId).map((n) => n.dataset.playlistTrackId),
    ["B", "A", "C", "D"],
  );

  await findOne(root, (n) => n.dataset?.moveUpTrackId === "D").dispatch("click");
  await flush();
  assert.deepEqual(reorderCalls[1], ["B", "A", "D", "C"]);
  assert.deepEqual(
    findAll(root, (n) => n.dataset?.playlistTrackId).map((n) => n.dataset.playlistTrackId),
    ["B", "A", "D", "C"],
  );
  view.dispose();
});

test("library.js favorites rating controls and clear-then-star race", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const rateCalls = [];
  const dClear = deferred();
  const dStar = deferred();
  const api = {
    getFavorites: async () => ({ tracks: [{ id: "f1", title: "Fav", artist: "Art" }] }),
    ratingsOf: async () => ({ ratings: {} }),
    getRatings: async () => ({ tracks: [{ id: "r1", title: "Rated", artist: "Art", stars: 3, disliked: false }] }),
    setRating: (id, stars, disliked) => {
      rateCalls.push([id, stars, disliked]);
      if (id === "r1" && stars === 0 && !disliked) return dClear.promise;
      if (id === "r1" && stars === 5) return dStar.promise;
      return Promise.resolve({ stars, disliked });
    },
  };

  const view = mountLibraryView(root, { api }, { tab: "favorites" });
  await flush();

  const favStar = findOne(root, (n) => n.dataset?.rateTrackId === "f1" && n.dataset?.rateStars === "4");
  assert.ok(favStar);
  await favStar.dispatch("click");
  await flush();
  assert.deepEqual(rateCalls[0], ["f1", 4, false]);
  assert.equal(
    findOne(root, (n) => n.dataset?.rateTrackId === "f1" && n.dataset?.rateStars === "4").getAttribute("aria-pressed"),
    "true",
  );

  await findOne(root, (n) => n.dataset?.tab === "ratings").dispatch("click");
  await flush();

  findOne(root, (n) => n.dataset?.clearRatingTrackId === "r1").dispatch("click");
  findOne(root, (n) => n.dataset?.rateTrackId === "r1" && n.dataset?.rateStars === "5").dispatch("click");
  dClear.resolve({ stars: 0, disliked: false });
  await flush();
  dStar.resolve({ stars: 5, disliked: false });
  await flush();

  assert.ok(findOne(root, (n) => n.dataset?.ratedTrackId === "r1"));
  assert.equal(
    findOne(root, (n) => n.dataset?.rateTrackId === "r1" && n.dataset?.rateStars === "5").getAttribute("aria-pressed"),
    "true",
  );
  view.dispose();
});

test("library.js history pause expiry triggers re-pause instead of resume", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const realNow = Date.now;
  let fakeNow = Date.parse("2026-01-01T10:00:00Z");
  Date.now = () => fakeNow;
  const calls = [];
  const api = {
    getHistory: async () => ({ tracks: [] }),
    getHistoryPause: async () => ({ paused: true, until: "2026-01-01T10:05:00Z" }),
    setHistoryPause: async (paused, hours) => {
      calls.push([paused, hours ?? null]);
      return { paused, until: paused ? "2026-01-01T13:05:00Z" : null };
    },
  };

  try {
    const view = mountLibraryView(root, { api }, { tab: "history" });
    await flush();
    assert.equal(textOf(findOne(root, (n) => n.dataset?.action === "toggle-history-pause")), "Resume history");

    fakeNow = Date.parse("2026-01-01T10:06:00Z");
    await findOne(root, (n) => n.dataset?.action === "toggle-history-pause").dispatch("click");
    await flush();
    assert.deepEqual(calls[0], [true, 3]);
    view.dispose();
  } finally {
    Date.now = realNow;
  }
});

test("library.js history pause expiry timer updates UI automatically", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const soonUntil = new Date(Date.now() + 25).toISOString();
  const api = {
    getHistory: async () => ({ tracks: [] }),
    getHistoryPause: async () => ({ paused: true, until: soonUntil }),
    setHistoryPause: async (paused, hours) => ({ paused, until: null }),
  };

  const view = mountLibraryView(root, { api }, { tab: "history" });
  await flush();
  assert.equal(textOf(findOne(root, (n) => n.dataset?.action === "toggle-history-pause")), "Resume history");

  await new Promise((r) => setTimeout(r, 60));
  assert.equal(textOf(findOne(root, (n) => n.dataset?.action === "toggle-history-pause")), "Pause history");
  view.dispose();
});

test("settings.js language switch, OpenSubsonic key issue/copy-once/revoke, logout, and dispose", async () => {
  const { mountSettingsView } = await load("settings.js");
  const { getLang, setLang } = await load("i18n.js");
  setLang("en");

  const copied = [];
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      language: "en",
      clipboard: { writeText: async (text) => { copied.push(text); } },
    },
  });

  const root = new FakeNode("DIV");
  const calls = [];
  let loggedOut = false;
  const secretKey = "apn_test_once_secret_123";
  const api = {
    getUser: () => ({ id: "u1", username: "alice" }),
    getSubsonicKeys: async () => [
      { id: "k1", label: "Feishin", prefix: "apn_old", created_at: "2025-01-01T00:00:00Z", last_used_at: null },
    ],
    createSubsonicKey: async (label) => {
      calls.push(["create", label]);
      return { id: "k2", label, prefix: "apn_tes", key: secretKey, created_at: "2025-01-02T00:00:00Z" };
    },
    revokeSubsonicKey: async (id) => {
      calls.push(["revoke", id]);
      return null;
    },
  };

  const view = mountSettingsView(root, { api, logout: async () => { loggedOut = true; } });
  await flush();

  assert.equal(findAll(root, (n) => n.dataset?.keyRow).length, 1);

  await findOne(root, (n) => n.dataset?.lang === "ru").dispatch("click");
  assert.equal(getLang(), "ru");
  setLang("en");

  const form = findOne(root, (n) => n.tagName === "FORM");
  findOne(form, (n) => n.tagName === "INPUT").value = "Symfonium";
  await form.dispatch("submit");
  await flush();
  assert.deepEqual(calls[0], ["create", "Symfonium"]);

  const bannerKey = findOne(root, (n) => n.dataset?.keyOnce === "true");
  assert.ok(bannerKey);
  assert.equal(textOf(bannerKey), secretKey);

  const copyBtn = findOne(root, (n) => n.tagName === "BUTTON" && textOf(n).includes("Copy"));
  await copyBtn.dispatch("click");
  await flush();
  assert.deepEqual(copied, [secretKey]);

  await findOne(root, (n) => n.dataset?.action === "close-key-once").dispatch("click");
  assert.equal(findOne(root, (n) => n.dataset?.keyOnce === "true"), null);
  assert.equal(findAll(root, (n) => n.dataset?.keyRow).length, 2);
  assert.ok(findOne(root, (n) => n.dataset?.revokeKeyId === "k2"));

  await findOne(root, (n) => n.dataset?.revokeKeyId === "k2").dispatch("click");
  await flush();
  assert.deepEqual(calls[1], ["revoke", "k2"]);
  assert.equal(findOne(root, (n) => n.dataset?.keyOnce === "true"), null);
  assert.equal(findAll(root, (n) => n.dataset?.keyRow).length, 1);

  await findOne(root, (n) => n.dataset?.action === "logout").dispatch("click");
  await flush();
  assert.equal(loggedOut, true);

  view.dispose();
  assert.equal(root.children.length, 0);
});

test("settings.js late initial key list does not drop newly created key", async () => {
  const { mountSettingsView } = await load("settings.js");
  const dList = deferred();
  const root = new FakeNode("DIV");
  const calls = [];
  const api = {
    getUser: () => ({ id: "u1", username: "alice" }),
    getSubsonicKeys: () => dList.promise,
    createSubsonicKey: async (label) => {
      calls.push(["create", label]);
      return { id: "k2", label, prefix: "apn_new", key: "apn_secret_new", created_at: "2025-01-02T00:00:00Z" };
    },
    revokeSubsonicKey: async (id) => {
      calls.push(["revoke", id]);
      return null;
    },
  };

  const view = mountSettingsView(root, { api });
  await flush();

  const form = findOne(root, (n) => n.tagName === "FORM");
  findOne(form, (n) => n.tagName === "INPUT").value = "Feishin New";
  await form.dispatch("submit");
  await flush();

  assert.ok(findOne(root, (n) => n.dataset?.keyRow === "k2"));

  dList.resolve([
    { id: "k1", label: "Old Key", prefix: "apn_old", created_at: "2025-01-01T00:00:00Z", last_used_at: null },
  ]);
  await flush();

  assert.equal(findAll(root, (n) => n.dataset?.keyRow).length, 2);
  assert.ok(findOne(root, (n) => n.dataset?.keyRow === "k1"));
  assert.ok(findOne(root, (n) => n.dataset?.keyRow === "k2"));

  await findOne(root, (n) => n.dataset?.revokeKeyId === "k2").dispatch("click");
  await flush();
  assert.deepEqual(calls[1], ["revoke", "k2"]);
  assert.equal(findAll(root, (n) => n.dataset?.keyRow).length, 1);

  view.dispose();
});

test("library.js reopen playlist while reorder or remove is pending unlocks and refreshes", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const dReorder = deferred();
  const dRemove = deferred();
  const api = {
    getPlaylists: async () => ({ playlists: [{ id: "pA", name: "Playlist A", tracks: 2 }] }),
    getPlaylist: async () => ({
      id: "pA",
      name: "Playlist A",
      tracks: [{ id: "a1", title: "A1" }, { id: "a2", title: "A2" }],
    }),
    reorderPlaylist: () => dReorder.promise,
    removePlaylistTrack: () => dRemove.promise,
  };

  const view = mountLibraryView(root, { api, undoDelayMs: 0 }, { tab: "playlists" });
  await flush();
  await findOne(root, (n) => n.dataset?.openPlaylistId === "pA").dispatch("click");
  await flush();

  findOne(root, (n) => n.dataset?.moveDownTrackId === "a1").dispatch("click");
  await findOne(root, (n) => n.dataset?.action === "playlist-back").dispatch("click");
  await flush();
  await findOne(root, (n) => n.dataset?.openPlaylistId === "pA").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.moveDownTrackId === "a1").disabled, true);

  dReorder.resolve({ status: "ok" });
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.removePlaylistTrackId === "a1").disabled, false);
  assert.deepEqual(
    findAll(root, (n) => n.dataset?.playlistTrackId).map((n) => n.dataset.playlistTrackId),
    ["a2", "a1"],
  );

  findOne(root, (n) => n.dataset?.removePlaylistTrackId === "a1").dispatch("click");
  await findOne(root, (n) => n.dataset?.action === "playlist-back").dispatch("click");
  await flush();
  await findOne(root, (n) => n.dataset?.openPlaylistId === "pA").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.removePlaylistTrackId === "a2").disabled, true);

  dRemove.resolve({ status: "ok" });
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.removePlaylistTrackId === "a2").disabled, false);
  assert.deepEqual(
    findAll(root, (n) => n.dataset?.playlistTrackId).map((n) => n.dataset.playlistTrackId),
    ["a2"],
  );
  view.dispose();
});

test("library.js delete playlist then return to list removes row when response arrives", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const dDelete = deferred();
  const api = {
    getPlaylists: async () => ({
      playlists: [
        { id: "pA", name: "Playlist A", tracks: 1 },
        { id: "pB", name: "Playlist B", tracks: 1 },
      ],
    }),
    getPlaylist: async () => ({ id: "pA", name: "Playlist A", tracks: [{ id: "a1", title: "A1" }] }),
    deletePlaylist: () => dDelete.promise,
  };

  const view = mountLibraryView(root, { api, undoDelayMs: 0 }, { tab: "playlists" });
  await flush();
  await findOne(root, (n) => n.dataset?.openPlaylistId === "pA").dispatch("click");
  await flush();
  await findOne(root, (n) => n.dataset?.action === "delete-playlist").dispatch("click");
  findOne(root, (n) => n.dataset?.action === "confirm-delete-playlist").dispatch("click");
  await flush();

  await findOne(root, (n) => n.dataset?.action === "playlist-back").dispatch("click");
  await flush();
  assert.ok(findOne(root, (n) => n.dataset?.openPlaylistId === "pA"));

  dDelete.resolve({ status: "ok" });
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.openPlaylistId === "pA"), null);
  assert.ok(findOne(root, (n) => n.dataset?.openPlaylistId === "pB"));
  view.dispose();
});

test("library.js clear rating succeeds then follow-up star fails removes row and preserves newer success", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const dClear1 = deferred();
  const dStarFail = deferred();
  const dClear2 = deferred();
  const dStarOk = deferred();
  const api = {
    getRatings: async () => ({
      tracks: [
        { id: "r1", title: "Rated 1", artist: "Art", stars: 3, disliked: false },
        { id: "r2", title: "Rated 2", artist: "Art", stars: 2, disliked: false },
      ],
    }),
    setRating: (id, stars, disliked) => {
      if (id === "r1") return stars === 0 ? dClear1.promise : dStarFail.promise;
      return stars === 0 ? dClear2.promise : dStarOk.promise;
    },
  };

  const view = mountLibraryView(root, { api }, { tab: "ratings" });
  await flush();

  findOne(root, (n) => n.dataset?.clearRatingTrackId === "r1").dispatch("click");
  findOne(root, (n) => n.dataset?.rateTrackId === "r1" && n.dataset?.rateStars === "5").dispatch("click");
  dClear1.resolve({ stars: 0, disliked: false });
  await flush();
  dStarFail.reject(new Error("boom"));
  await flush();

  assert.equal(findOne(root, (n) => n.dataset?.ratedTrackId === "r1"), null);
  assert.ok(findOne(root, (n) => n.getAttribute("role") === "status").className.includes("error"));

  findOne(root, (n) => n.dataset?.clearRatingTrackId === "r2").dispatch("click");
  findOne(root, (n) => n.dataset?.rateTrackId === "r2" && n.dataset?.rateStars === "4").dispatch("click");
  dStarOk.resolve({ stars: 4, disliked: false });
  await flush();
  dClear2.resolve({ stars: 0, disliked: false });
  await flush();

  assert.ok(findOne(root, (n) => n.dataset?.ratedTrackId === "r2"));
  assert.equal(
    findOne(root, (n) => n.dataset?.rateTrackId === "r2" && n.dataset?.rateStars === "4").getAttribute("aria-pressed"),
    "true",
  );
  view.dispose();
});

test("W3C-06 library.js playlist export M3U8/XSPF triggers blob download", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const exportCalls = [];
  const clicked = [];
  const revoked = [];
  const origURL = globalThis.URL;
  const origCreateEl = globalThis.document.createElement;
  globalThis.URL = {
    createObjectURL: () => "blob:mock-1",
    revokeObjectURL: (u) => revoked.push(u),
  };
  globalThis.document.createElement = (tag) => {
    const node = origCreateEl(tag);
    if (tag.toLowerCase() === "a") {
      node.click = () => clicked.push({ href: node.href, download: node.download });
    }
    return node;
  };
  try {
    const api = {
      getPlaylists: async () => ({ playlists: [{ id: "p1", name: "Road", tracks: 1 }] }),
      getPlaylist: async () => ({ id: "p1", name: "Road", tracks: [{ id: "t1", title: "One", artist: "A" }] }),
      exportPlaylist: async (id, fmt) => {
        exportCalls.push([id, fmt]);
        return { blob: { size: 10 }, filename: `road.${fmt === "xspf" ? "xspf" : "m3u8"}` };
      },
    };
    const view = mountLibraryView(root, { api, undoDelayMs: 0 }, { tab: "playlists" });
    await flush();
    await findOne(root, (n) => n.dataset?.openPlaylistId === "p1").dispatch("click");
    await flush();

    await findOne(root, (n) => n.dataset?.action === "export-m3u").dispatch("click");
    await flush();
    await findOne(root, (n) => n.dataset?.action === "export-xspf").dispatch("click");
    await flush();

    assert.deepEqual(exportCalls, [["p1", "m3u"], ["p1", "xspf"]]);
    assert.deepEqual(clicked, [
      { href: "blob:mock-1", download: "road.m3u8" },
      { href: "blob:mock-1", download: "road.xspf" },
    ]);
    assert.deepEqual(revoked, ["blob:mock-1", "blob:mock-1"]);
    view.dispose();
  } finally {
    globalThis.URL = origURL;
    globalThis.document.createElement = origCreateEl;
  }
});

test("W3C-06 library.js favorites filters and ratings modes keep lists consistent", async () => {
  const { mountLibraryView } = await load("library.js");
  const root = new FakeNode("DIV");
  const favCalls = [];
  const ratingCalls = [];
  const dislikeEvents = [];
  const api = {
    getFavorites: async (params) => {
      favCalls.push(params);
      return {
        tracks: [
          { id: "f1", title: "Fav 1", artist: "A", duration_ms: 100000 },
          { id: "f2", title: "Fav 2", artist: "B", duration_ms: 100000 },
        ],
      };
    },
    getRatings: async (params) => {
      ratingCalls.push(params);
      if (params && params.disliked) {
        return { tracks: [{ id: "d1", title: "Bad", artist: "X", stars: 0, disliked: true }] };
      }
      return {
        tracks: [
          { id: "r5a", title: "Zeta", artist: "A", stars: 5, disliked: false },
          { id: "r5b", title: "Alpha", artist: "B", stars: 5, disliked: false },
          { id: "r1", title: "Good 1", artist: "A", stars: 4, disliked: false },
          { id: "r0", title: "Low", artist: "C", stars: 3, disliked: false },
        ],
      };
    },
    setRating: async (id, stars, disliked) => ({ id, stars, disliked }),
  };

  const view = mountLibraryView(
    root,
    { api, onDislikeChange: (tr, dis) => dislikeEvents.push([tr.id, dis]) },
    { tab: "favorites" },
  );
  await flush();
  assert.deepEqual(favCalls[0], { sort: "added_desc" });

  // Change sort, exclude_disliked, and min_stars
  const sortSel = findOne(root, (n) => n.dataset?.filter === "favorites-sort");
  await sortSel.dispatch("change", { target: { value: "title_asc" } });
  await flush();
  assert.deepEqual(favCalls[1], { sort: "title_asc" });

  const exclCheck = findOne(root, (n) => n.dataset?.filter === "favorites-exclude-disliked");
  await exclCheck.dispatch("change", { target: { checked: true } });
  await flush();
  assert.deepEqual(favCalls[2], { sort: "title_asc", exclude_disliked: true });

  const favStarsSel = findOne(root, (n) => n.dataset?.filter === "favorites-min-stars");
  await favStarsSel.dispatch("change", { target: { value: "4" } });
  await flush();
  assert.deepEqual(favCalls[3], { sort: "title_asc", exclude_disliked: true, min_stars: 4 });

  // Disliking f1 removes it immediately because exclude_disliked is active
  await findOne(root, (n) => n.dataset?.dislikeTrackId === "f1").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.trackId === "f1"), null);
  assert.ok(findOne(root, (n) => n.dataset?.trackId === "f2"));
  assert.deepEqual(dislikeEvents[0], ["f1", true]);

  // Rating f2 below min_stars (3 < 4) removes it immediately
  await findOne(root, (n) => n.dataset?.rateTrackId === "f2" && n.dataset?.rateStars === "3").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.trackId === "f2"), null);

  // Switch to Ratings tab: Rated mode with default min_stars=1
  await findOne(root, (n) => n.dataset?.tab === "ratings").dispatch("click");
  await flush();
  assert.deepEqual(ratingCalls[0], { disliked: false, sort: "stars_desc", min_stars: 1, limit: 50, offset: 0 });

  // Disliking a visible track in Rated mode removes it even when min_stars=1
  assert.ok(findOne(root, (n) => n.dataset?.ratedTrackId === "r0"));
  await findOne(root, (n) => n.dataset?.dislikeTrackId === "r0").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.ratedTrackId === "r0"), null);
  assert.deepEqual(dislikeEvents.at(-1), ["r0", true]);

  // Filter min_stars=4 and change sort to title_asc preserving active filters
  await findOne(root, (n) => n.dataset?.filter === "ratings-min-stars").dispatch("change", { target: { value: "4" } });
  await flush();
  assert.deepEqual(ratingCalls[1], { disliked: false, sort: "stars_desc", min_stars: 4, limit: 50, offset: 0 });

  // Rating first 5-star track down to 4 stars restores stars_desc order (5-star above 4-star)
  const ratedRowsBefore = () => findAll(root, (n) => Boolean(n.dataset?.ratedTrackId)).map((n) => n.dataset.ratedTrackId);
  assert.deepEqual(ratedRowsBefore().slice(0, 2), ["r5a", "r5b"]);
  await findOne(root, (n) => n.dataset?.rateTrackId === "r5a" && n.dataset?.rateStars === "4").dispatch("click");
  await flush();
  assert.deepEqual(ratedRowsBefore().slice(0, 2), ["r5b", "r5a"]);

  await findOne(root, (n) => n.dataset?.filter === "ratings-sort").dispatch("change", { target: { value: "title_asc" } });
  await flush();
  assert.deepEqual(ratingCalls[2], { disliked: false, sort: "title_asc", min_stars: 4, limit: 50, offset: 0 });

  // Rating r1 to 2 stars removes it when min_stars=4
  await findOne(root, (n) => n.dataset?.rateTrackId === "r1" && n.dataset?.rateStars === "2").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.ratedTrackId === "r1"), null);

  // Switch to Blacklist mode
  await findOne(root, (n) => n.dataset?.action === "ratings-mode-disliked").dispatch("click");
  await flush();
  assert.deepEqual(ratingCalls[3], { disliked: true, sort: "rated_desc", limit: 50, offset: 0 });
  assert.ok(findOne(root, (n) => n.dataset?.ratedTrackId === "d1"));

  // Undislike removes track from Blacklist immediately and notifies callback
  await findOne(root, (n) => n.dataset?.dislikeTrackId === "d1").dispatch("click");
  await flush();
  assert.equal(findOne(root, (n) => n.dataset?.ratedTrackId === "d1"), null);
  assert.deepEqual(dislikeEvents.at(-1), ["d1", false]);

  view.dispose();
});

test("library.js opens params.playlistId directly, refreshes sidebar on CRUD, and chunks ratingsOf by 500 with signal", async () => {
  const { mountLibraryView } = await load("library.js");
  const { setLang } = await load("i18n.js");
  setLang("en");

  let sidebarRefreshes = 0;
  let playlistCalls = [];
  const root = new FakeNode("DIV");
  const api = {
    getPlaylist: async (id) => {
      playlistCalls.push(id);
      return { playlist: { id, name: "Roadtrip" }, tracks: [] };
    },
    renamePlaylist: async (id, name) => ({ id, name }),
    deletePlaylist: async () => null,
  };
  const view = mountLibraryView(
    root,
    { api, refreshSidebar: () => { sidebarRefreshes += 1; } },
    { tab: "playlists", playlistId: "pl-direct" },
  );
  await flush();
  assert.deepEqual(playlistCalls, ["pl-direct"]);
  assert.ok(textOf(root).includes("Roadtrip"));

  const renameForm = findOne(root, (n) => n.dataset?.form === "rename-playlist");
  findOne(renameForm, (n) => n.tagName === "INPUT").value = "Roadtrip 2";
  await renameForm.dispatch("submit");
  await flush();
  assert.equal(sidebarRefreshes, 1);
  view.dispose();

  // Chunk ratingsOf by 500 with signal
  const batches = [];
  const signals = [];
  const favRoot = new FakeNode("DIV");
  const manyTracks = Array.from({ length: 505 }, (_, i) => ({
    id: `t-${i}`,
    title: `Song ${i}`,
    artist: "Band",
    duration_ms: 1000,
    playable: true,
  }));
  const favApi = {
    getFavorites: async () => ({ tracks: manyTracks }),
    ratingsOf: async (ids, opts) => {
      batches.push(ids.length);
      signals.push(Boolean(opts && opts.signal));
      return { ratings: {} };
    },
  };
  const favView = mountLibraryView(favRoot, { api: favApi }, { tab: "favorites" });
  await flush();
  assert.deepEqual(batches, [500, 5]);
  assert.deepEqual(signals, [true, true]);
  favView.dispose();
});

test("NEW-06 delayed delete Undo restores exact track position including missing tracks without DELETE call", async () => {
  const { mountLibraryView } = await load("library.js");
  const { setLang } = await load("i18n.js");
  setLang("en");

  const deletedCalls = [];
  const root = new FakeNode("DIV");
  const api = {
    getPlaylist: async () => ({
      playlist: { id: "p-undo", name: "Undo Mix" },
      tracks: [
        { id: "t1", title: "First", artist: "A", playable: true },
        { id: "missing-uuid", title: "Imported Missing", artist: "B", missing: true, playable: false },
        { id: "t3", title: "Third", artist: "C", playable: true },
      ],
    }),
    removePlaylistTrack: async (pid, tid) => {
      deletedCalls.push([pid, tid]);
      return { status: "ok" };
    },
  };
  const view = mountLibraryView(
    root,
    { api, undoDelayMs: 50 },
    { tab: "playlists", playlistId: "p-undo" },
  );
  await flush();

  // Remove middle missing track -> hidden immediately, DELETE not called yet
  findOne(root, (n) => n.dataset?.removePlaylistTrackId === "missing-uuid").dispatch("click");
  await flush();
  assert.deepEqual(deletedCalls, []);
  assert.deepEqual(
    findAll(root, (n) => Boolean(n.dataset?.playlistTrackId)).map((n) => n.dataset.playlistTrackId),
    ["t1", "t3"],
  );

  // Click Undo -> restored at exact index 1, DELETE never fires
  const undoBtn = findOne(root, (n) => n.dataset?.action === "undo-delete");
  assert.ok(undoBtn);
  undoBtn.dispatch("click");
  await flush();
  assert.deepEqual(
    findAll(root, (n) => Boolean(n.dataset?.playlistTrackId)).map((n) => n.dataset.playlistTrackId),
    ["t1", "missing-uuid", "t3"],
  );
  await new Promise((r) => setTimeout(r, 70));
  assert.deepEqual(deletedCalls, []);

  // Remove again and dispose -> flushes DELETE immediately
  findOne(root, (n) => n.dataset?.removePlaylistTrackId === "t1").dispatch("click");
  await flush();
  assert.deepEqual(deletedCalls, []);
  view.dispose();
  await flush();
  assert.deepEqual(deletedCalls, [["p-undo", "t1"]]);
});
"""


def _extract_i18n_keys() -> set[str]:
    text = (WEB_DIR / "i18n.js").read_text(encoding="utf-8")
    en_block = text.split("ru: {", 1)[0]
    return set(re.findall(r"^\s+([A-Za-z0-9_]+):", en_block, re.MULTILINE))


def test_js_syntax_check() -> None:
    for name in JS_FILES:
        proc = subprocess.run(
            ["node", "--check", str(WEB_DIR / name)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {name}: {proc.stderr}"


def test_js_node_unit_tests() -> None:
    env = {**os.environ, "WEB_DIR": str(WEB_DIR)}
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "library_settings.test.mjs"
        script.write_text(NODE_TEST, encoding="utf-8")
        proc = subprocess.run(
            ["node", "--test", str(script)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    assert proc.returncode == 0, f"node --test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_static_hygiene_and_i18n_keys() -> None:
    known_keys = _extract_i18n_keys()
    assert known_keys, "failed to parse i18n keys"

    for name in JS_FILES:
        text = (WEB_DIR / name).read_text(encoding="utf-8")
        for token in FORBIDDEN_TEXT:
            assert token not in text, f"{name} contains forbidden token {token!r}"
        assert not CYRILLIC_RE.search(text), f"{name} must not contain raw Cyrillic text"
        used_keys = set(T_KEY_RE.findall(text))
        missing = sorted(used_keys - known_keys)
        assert not missing, f"{name} references unknown i18n keys: {missing}"


def test_library_css_tokens_only() -> None:
    css = (WEB_DIR / CSS_FILE).read_text(encoding="utf-8")
    assert not RAW_HEX_RE.findall(css), f"{CSS_FILE} contains raw hex colors: {RAW_HEX_RE.findall(css)}"
    assert not RAW_FUNC_COLOR_RE.findall(css), (
        f"{CSS_FILE} contains raw color functions: {RAW_FUNC_COLOR_RE.findall(css)}"
    )
    assert "var(--" in css, f"{CSS_FILE} must reference CSS custom properties"
