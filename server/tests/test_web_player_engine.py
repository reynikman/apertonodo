"""W3B-03B: HTML5 player.js engine tests executed via node --check and node --test."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLAYER_JS = ROOT / "server" / "app" / "data" / "web" / "player.js"

NODE_TEST_SCRIPT = r"""
import assert from "node:assert/strict";
import test from "node:test";
import { pathToFileURL } from "node:url";

const { createPlayer } = await import(pathToFileURL(process.env.PLAYER_JS).href);

function makeDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeFakeAudio() {
  const et = new EventTarget();
  const audio = {
    preload: "",
    src: "",
    currentTime: 0,
    duration: 100,
    volume: 1,
    muted: false,
    playbackRate: 1,
    paused: true,
    error: null,
    srcHistory: [],
    playCalls: 0,
    pauseCalls: 0,
    loadCalls: 0,
    playBehavior: null,
    addEventListener: (...args) => et.addEventListener(...args),
    removeEventListener: (...args) => et.removeEventListener(...args),
    emit(type) {
      et.dispatchEvent(new Event(type));
    },
    setAttribute(name, value) {
      if (name === "src") audio.src = value;
    },
    removeAttribute(name) {
      if (name === "src") audio.src = "";
    },
    load() {
      audio.loadCalls += 1;
    },
    play() {
      audio.playCalls += 1;
      if (audio.playBehavior) return audio.playBehavior();
      audio.paused = false;
      return Promise.resolve();
    },
    pause() {
      audio.pauseCalls += 1;
      audio.paused = true;
    },
  };
  let rawSrc = "";
  Object.defineProperty(audio, "src", {
    get: () => rawSrc,
    set: (v) => {
      rawSrc = v;
      audio.srcHistory.push(v);
    },
  });
  return audio;
}

function makeMockApi(overrides = {}) {
  const calls = {
    ensureMediaCookie: [],
    startPlayback: [],
    reportPlaybackFailed: [],
    recordHistory: [],
    savePodcastProgress: [],
    playBookPart: [],
    saveBookPositions: [],
    getLyrics: [],
  };
  const api = {
    calls,
    ensureMediaCookie: async (force = false) => {
      calls.ensureMediaCookie.push(force);
      return { status: "ok" };
    },
    startPlayback: async (trackId, opts = {}) => {
      calls.startPlayback.push({ trackId, prepare: Boolean(opts.prepare), signal: opts.signal });
      return { token: `tok-${trackId}-${opts.prepare ? "prep" : "play"}` };
    },
    reportPlaybackFailed: async (token) => {
      calls.reportPlaybackFailed.push(token);
    },
    recordHistory: async (trackId, playedMs) => {
      calls.recordHistory.push({ trackId, playedMs });
    },
    savePodcastProgress: async (payload) => {
      calls.savePodcastProgress.push(payload);
    },
    playBookPart: async (bookId, part) => {
      calls.playBookPart.push({ bookId, part });
      return { token: `book-${bookId}-${part}` };
    },
    saveBookPositions: async (payload) => {
      calls.saveBookPositions.push(payload);
    },
    getLyrics: async (trackId) => {
      calls.getLyrics.push(trackId);
      return { plain: `lyrics-${trackId}` };
    },
    ...overrides,
  };
  return api;
}

function track(id, durationMs = 100_000) {
  return {
    kind: "track",
    id,
    title: `Track ${id}`,
    subtitle: "Artist",
    artworkUrl: null,
    durationMs,
  };
}

function installFakeMediaSession() {
  const handlers = {};
  const session = {
    metadata: null,
    setActionHandler(name, fn) {
      handlers[name] = fn;
    },
  };
  Object.defineProperty(globalThis, "navigator", {
    value: { mediaSession: session },
    configurable: true,
  });
  return { session, handlers };
}

test("queue navigation, repeat modes (off/all/one), shuffle, rate, seek, skipBy", async () => {
  const audio = makeFakeAudio();
  const api = makeMockApi();
  const { session, handlers } = installFakeMediaSession();
  const player = createPlayer(api, { audioFactory: () => audio });

  assert.equal(audio.preload, "auto");
  assert.equal(typeof handlers.play, "function");
  assert.equal(typeof handlers.seekto, "function");

  await player.playQueue([track("a"), track("b"), track("c")], 0);
  assert.equal(player.getState().item.id, "a");
  assert.equal(audio.src, "/v1/stream/tok-a-play");
  assert.equal(session.metadata.title, "Track a");

  player.setRate(3.0);
  // Music tracks always stay at 1.0x while mediaRate clamps to [0.5, 2.0] for podcasts/books
  assert.equal(player.getState().rate, 1.0);
  assert.equal(player.getState().mediaRate, 2.0);
  assert.equal(audio.playbackRate, 1.0);
  player.setRate(0.2);
  assert.equal(player.getState().rate, 1.0);
  assert.equal(player.getState().mediaRate, 0.5);
  assert.equal(audio.playbackRate, 1.0);

  // Podcast episode applies mediaRate; switching back to track restores 1.0x
  const speedEp = {
    kind: "episode",
    id: "ep-rate",
    title: "Ep",
    subtitle: "Pod",
    artworkUrl: null,
    durationMs: 120_000,
    audioUrl: "https://example.com/ep-rate.mp3",
  };
  await player.playQueue([speedEp, track("a"), track("b"), track("c")], 0);
  assert.equal(player.getState().rate, 0.5);
  assert.equal(audio.playbackRate, 0.5);
  player.setRate(1.5);
  assert.equal(player.getState().rate, 1.5);
  assert.equal(audio.playbackRate, 1.5);
  await player.playQueue([track("a"), track("b"), track("c")], 0);
  assert.equal(player.getState().rate, 1.0);
  assert.equal(audio.playbackRate, 1.0);

  player.seek(25);
  assert.equal(audio.currentTime, 25);
  player.skipBy(15);
  assert.equal(audio.currentTime, 40);
  player.skipBy(-100);
  assert.equal(audio.currentTime, 0);

  // repeat = off
  await player.next();
  assert.equal(player.getState().item.id, "b");
  await player.next();
  assert.equal(player.getState().item.id, "c");
  await player.next();
  assert.equal(player.getState().item.id, "c");
  await player.prev();
  assert.equal(player.getState().item.id, "b");

  // repeat = all
  player.cycleRepeat();
  assert.equal(player.getState().repeat, "all");
  await player.playAt(2);
  await player.next();
  assert.equal(player.getState().item.id, "a");
  await player.prev();
  assert.equal(player.getState().item.id, "c");

  // repeat = one replays current on ended
  player.cycleRepeat();
  assert.equal(player.getState().repeat, "one");
  const playCallsBeforeRepeat = audio.playCalls;
  audio.currentTime = 50;
  audio.emit("ended");
  assert.equal(player.getState().item.id, "c");
  assert.equal(audio.currentTime, 0);
  assert.equal(audio.playCalls, playCallsBeforeRepeat + 1);
  assert.equal(audio.paused, false);
  assert.equal(player.getState().status, "playing");

  // shuffle picks a different track when queue.length > 1
  player.cycleRepeat();
  assert.equal(player.getState().repeat, "off");
  player.toggleShuffle();
  assert.equal(player.getState().shuffle, true);
  await player.playAt(0);
  await player.next();
  assert.notEqual(player.getState().index, 0);

  player.dispose();
});

test("race protection discards stale async startPlayback response", async () => {
  const audio = makeFakeAudio();
  const startedA = makeDeferred();
  const startedB = makeDeferred();
  const dA = makeDeferred();
  const dB = makeDeferred();
  let signalA = null;
  const api = makeMockApi({
    ensureMediaCookie: async () => {
      await Promise.resolve();
      return { status: "ok" };
    },
    startPlayback: async (trackId, opts = {}) => {
      if (trackId === "A") {
        signalA = opts.signal;
        startedA.resolve();
        return dA.promise;
      }
      startedB.resolve();
      return dB.promise;
    },
  });
  const player = createPlayer(api, { audioFactory: () => audio });

  const pA = player.playQueue([track("A"), track("B")], 0);
  await startedA.promise;
  const pB = player.playAt(1);
  await startedB.promise;
  assert.equal(signalA.aborted, true);

  dB.resolve({ token: "tok-B" });
  await pB;
  assert.equal(audio.src, "/v1/stream/tok-B");

  dA.resolve({ token: "tok-A" });
  await pA;
  assert.equal(audio.src, "/v1/stream/tok-B");
  assert.deepEqual(audio.srcHistory, ["/v1/stream/tok-B"]);

  player.dispose();
});

test("preload next track uses prepared token and records history once", async () => {
  const audio = makeFakeAudio();
  audio.duration = 100;
  const api = makeMockApi();
  const player = createPlayer(api, { audioFactory: () => audio });

  await player.playQueue([track("t1", 100_000), track("t2", 100_000)], 0);
  assert.equal(api.calls.startPlayback.length, 1);

  audio.currentTime = 35;
  audio.emit("timeupdate");
  audio.currentTime = 55;
  audio.emit("timeupdate");
  assert.equal(api.calls.recordHistory.length, 1);
  assert.equal(api.calls.recordHistory[0].trackId, "t1");

  audio.currentTime = 85;
  audio.emit("timeupdate");
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(api.calls.startPlayback.length, 2);
  assert.equal(api.calls.startPlayback[1].trackId, "t2");
  assert.equal(api.calls.startPlayback[1].prepare, true);

  await player.next();
  assert.equal(audio.src, "/v1/stream/tok-t2-prep");
  assert.equal(api.calls.startPlayback.length, 2);

  player.dispose();
});

test("strict error classification reports only MEDIA_ERR_DECODE for tracks", async () => {
  const audio = makeFakeAudio();
  const api = makeMockApi();
  const errors = [];
  const player = createPlayer(api, { audioFactory: () => audio });
  player.subscribe("error", (e) => errors.push(e));

  await player.playQueue([track("t1")], 0);
  const cookiesBefore = api.calls.ensureMediaCookie.length;

  audio.error = { code: 1 }; // MEDIA_ERR_ABORTED
  audio.emit("error");
  assert.equal(api.calls.reportPlaybackFailed.length, 0);

  audio.error = { code: 2 }; // MEDIA_ERR_NETWORK
  audio.emit("error");
  assert.equal(api.calls.reportPlaybackFailed.length, 0);
  assert.equal(api.calls.ensureMediaCookie.length, cookiesBefore + 1);
  assert.equal(api.calls.ensureMediaCookie[api.calls.ensureMediaCookie.length - 1], true);

  audio.error = { code: 4 }; // MEDIA_ERR_SRC_NOT_SUPPORTED
  audio.emit("error");
  assert.equal(api.calls.reportPlaybackFailed.length, 0);

  audio.error = { code: 3 }; // MEDIA_ERR_DECODE
  audio.emit("error");
  assert.equal(api.calls.reportPlaybackFailed.length, 1);
  assert.equal(api.calls.reportPlaybackFailed[0], "tok-t1-play");

  assert.deepEqual(
    errors.map((e) => e.code),
    [1, 2, 4, 3],
  );
  player.dispose();
});

test("episode rejects http URL, saves https progress; chapter uses playBookPart", async () => {
  const audio = makeFakeAudio();
  const api = makeMockApi();
  const errors = [];
  const player = createPlayer(api, { audioFactory: () => audio });
  player.subscribe("error", (e) => errors.push(e));

  const badEp = {
    kind: "episode",
    id: "ep1",
    title: "Bad Ep",
    subtitle: "Pod",
    artworkUrl: null,
    durationMs: 60_000,
    audioUrl: "http://example.com/a.mp3",
    feedUrl: "https://example.com/feed.xml",
    guid: "g1",
  };
  await player.playQueue([badEp], 0);
  assert.equal(errors[0].code, "insecure_audio_url");
  assert.equal(audio.src, "");

  const goodEp = { ...badEp, id: "ep2", audioUrl: "https://example.com/ep2.mp3" };
  await player.playQueue([goodEp], 0);
  assert.equal(audio.src, "https://example.com/ep2.mp3");
  audio.currentTime = 20;
  audio.emit("timeupdate");
  await player.pause();
  assert.equal(api.calls.savePodcastProgress.length, 2);
  assert.equal(api.calls.savePodcastProgress[0].items[0].guid, "g1");

  const ch = {
    kind: "chapter",
    id: "ch1",
    title: "Ch 1",
    subtitle: "Book",
    artworkUrl: null,
    durationMs: 120_000,
    bookId: "11111111-1111-1111-1111-111111111111",
    part: 2,
  };
  await player.playQueue([ch], 0);
  assert.equal(api.calls.playBookPart.length, 1);
  assert.equal(audio.src, "/v1/stream/book-11111111-1111-1111-1111-111111111111-2");
  audio.currentTime = 16;
  audio.emit("timeupdate");
  audio.emit("ended");
  assert.equal(api.calls.saveBookPositions.length, 2);
  assert.equal(api.calls.saveBookPositions[1].items[0].finished, true);

  player.dispose();
});

test("autoplay rejection emits autoplay_blocked and clearQueue resets state", async () => {
  const audio = makeFakeAudio();
  const api = makeMockApi();
  const { session, handlers } = installFakeMediaSession();
  const errors = [];
  const timeEvents = [];
  audio.playBehavior = () => Promise.reject(new Error("NotAllowedError"));

  const player = createPlayer(api, { audioFactory: () => audio });
  player.subscribe("error", (e) => errors.push(e));
  player.subscribe("time", () => timeEvents.push(audio.currentTime));

  await player.playQueue([track("x")], 0);
  assert.equal(player.getState().status, "paused");
  assert.equal(errors[0].code, "autoplay_blocked");

  const startedLate = makeDeferred();
  const dPending = makeDeferred();
  let lateSignal = null;
  api.ensureMediaCookie = async () => {
    await Promise.resolve();
    return { status: "ok" };
  };
  api.startPlayback = async (_id, opts = {}) => {
    lateSignal = opts.signal;
    startedLate.resolve();
    return dPending.promise;
  };
  const pendingPromise = player.playQueue([track("late")], 0);
  await startedLate.promise;
  player.clearQueue();
  assert.equal(lateSignal.aborted, true);
  dPending.resolve({ token: "tok-late" });
  await pendingPromise;

  assert.equal(audio.src, "");
  assert.equal(player.getState().queue.length, 0);
  assert.equal(player.getState().status, "idle");
  assert.equal(session.metadata, null);
  for (const action of ["play", "pause", "previoustrack", "nexttrack", "seekbackward", "seekforward", "seekto"]) {
    assert.equal(handlers[action], null);
  }
  const timeCountBefore = timeEvents.length;
  audio.currentTime = 5;
  player.seek(25);
  assert.equal(audio.currentTime, 5);
  assert.equal(timeEvents.length, timeCountBefore);
  assert.ok(audio.loadCalls >= 1);

  api.startPlayback = async (trackId) => ({ token: `tok-${trackId}-after` });
  await player.playQueue([track("y")], 0);
  assert.equal(typeof handlers.seekto, "function");

  player.dispose();
});

test("switching items ignores stale ended and pause during load skips save(0) and autoplay", async () => {
  const audio = makeFakeAudio();
  const startedBook = makeDeferred();
  const bookDeferred = makeDeferred();
  const api = makeMockApi({
    playBookPart: async () => {
      startedBook.resolve();
      return bookDeferred.promise;
    },
  });
  const player = createPlayer(api, { audioFactory: () => audio });

  const epA = {
    kind: "episode",
    id: "epA",
    title: "Ep A",
    subtitle: "Pod",
    artworkUrl: null,
    durationMs: 60_000,
    audioUrl: "https://example.com/a.mp3",
    feedUrl: "https://example.com/feed.xml",
    guid: "ga",
  };
  const chB = {
    kind: "chapter",
    id: "chB",
    title: "Ch B",
    subtitle: "Book",
    artworkUrl: null,
    durationMs: 120_000,
    bookId: "22222222-2222-2222-2222-222222222222",
    part: 1,
  };
  const chC = { ...chB, id: "chC", title: "Ch C", part: 2 };

  await player.playQueue([epA, chB, chC], 0);
  audio.currentTime = 59;
  const pB = player.playAt(1);
  await startedBook.promise;
  // Stale ended from A must not save B or advance to C.
  audio.emit("ended");
  assert.equal(api.calls.saveBookPositions.length, 0);
  assert.equal(player.getState().index, 1);

  // Pausing while B is loading must not save position 0 or trigger audio.play() on resolve.
  const playCallsBeforePause = audio.playCalls;
  await player.pause();
  assert.equal(api.calls.saveBookPositions.length, 0);
  bookDeferred.resolve({ token: "tok-chB" });
  await pB;
  assert.equal(audio.playCalls, playCallsBeforePause);
  assert.equal(player.getState().status, "paused");

  player.dispose();
});

test("backward seek resets 15s progress throttle and pagehide saves active progress", async () => {
  const audio = makeFakeAudio();
  audio.duration = 900;
  const fakeWindow = new EventTarget();
  Object.defineProperty(globalThis, "window", { value: fakeWindow, configurable: true });
  try {
    const api = makeMockApi();
    const player = createPlayer(api, { audioFactory: () => audio });
    const ep = {
      kind: "episode",
      id: "ep1",
      title: "Long Ep",
      subtitle: "Pod",
      artworkUrl: null,
      durationMs: 900_000,
      audioUrl: "https://example.com/long.mp3",
      feedUrl: "https://example.com/feed.xml",
      guid: "glong",
    };

    await player.playQueue([ep], 0);
    audio.currentTime = 600;
    audio.emit("timeupdate");
    assert.equal(api.calls.savePodcastProgress.length, 1);

    player.seek(300);
    audio.currentTime = 315;
    audio.emit("timeupdate");
    assert.equal(api.calls.savePodcastProgress.length, 2);
    assert.equal(api.calls.savePodcastProgress[1].items[0].position_ms, 315_000);

    audio.currentTime = 322;
    fakeWindow.dispatchEvent(new Event("pagehide"));
    assert.equal(api.calls.savePodcastProgress.length, 3);
    assert.equal(api.calls.savePodcastProgress[2].items[0].position_ms, 322_000);

    player.dispose();
  } finally {
    delete globalThis.window;
  }
});

test("history uses actual listened time, resets on repeat=one, and shuffle preload matches next", async () => {
  const audio = makeFakeAudio();
  audio.duration = 100;
  const api = makeMockApi();
  const player = createPlayer(api, { audioFactory: () => audio });

  await player.playQueue([track("a", 100_000), track("b", 100_000), track("c", 100_000)], 0);
  // Seeking immediately to 60s must not record history.
  player.seek(60);
  audio.emit("timeupdate");
  assert.equal(api.calls.recordHistory.length, 0);

  // Playing 60 -> 100 listens for 40s, records 40_000ms.
  audio.currentTime = 100;
  player.cycleRepeat(); // all
  player.cycleRepeat(); // one
  audio.emit("ended");
  assert.equal(api.calls.recordHistory.length, 1);
  assert.equal(api.calls.recordHistory[0].playedMs, 40_000);

  // Second playthrough under repeat=one records again after >= 30s listened.
  audio.currentTime = 35;
  audio.emit("timeupdate");
  assert.equal(api.calls.recordHistory.length, 2);
  assert.equal(api.calls.recordHistory[1].playedMs, 35_000);

  // Shuffle preload prepares the exact track that next() chooses and reuses its token.
  player.cycleRepeat(); // off
  player.toggleShuffle();
  api.calls.startPlayback.length = 0;
  audio.currentTime = 85;
  audio.emit("timeupdate");
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(api.calls.startPlayback.length, 1);
  assert.equal(api.calls.startPlayback[0].prepare, true);
  const preloadedId = api.calls.startPlayback[0].trackId;

  await player.next();
  assert.equal(player.getState().item.id, preloadedId);
  assert.equal(audio.src, `/v1/stream/tok-${preloadedId}-prep`);
  assert.equal(api.calls.startPlayback.length, 1);

  player.dispose();
});

test("episode rejects https: without double slash", async () => {
  const audio = makeFakeAudio();
  const api = makeMockApi();
  const errors = [];
  const player = createPlayer(api, { audioFactory: () => audio });
  player.subscribe("error", (e) => errors.push(e));

  await player.playQueue([
    {
      kind: "episode",
      id: "ep-malformed",
      title: "Malformed",
      subtitle: "Pod",
      artworkUrl: null,
      durationMs: 60_000,
      audioUrl: "https:example.com/ep.mp3",
      feedUrl: "https://example.com/feed.xml",
      guid: "g-bad",
    },
  ], 0);
  assert.equal(errors[0].code, "insecure_audio_url");
  assert.equal(audio.src, "");
  player.dispose();
});

test("cycleRepeat preserves prepared token when next track is unchanged and clears when it changes", async () => {
  const audio = makeFakeAudio();
  audio.duration = 100;
  const api = makeMockApi();
  const player = createPlayer(api, { audioFactory: () => audio });

  await player.playQueue([track("a", 100_000), track("b", 100_000)], 0);
  audio.currentTime = 85;
  audio.emit("timeupdate");
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(api.calls.startPlayback.length, 2);
  assert.equal(api.calls.startPlayback[1].trackId, "b");
  assert.equal(api.calls.startPlayback[1].prepare, true);

  // off -> all at index 0 keeps B as the next track; prepared token must be reused.
  player.cycleRepeat();
  assert.equal(player.getState().repeat, "all");
  await player.next();
  assert.equal(player.getState().item.id, "b");
  assert.equal(audio.src, "/v1/stream/tok-b-prep");
  assert.equal(api.calls.startPlayback.length, 2);

  // At index 1 with repeat=all, A is prepared; switching all -> one -> off changes next to -1 and clears it.
  audio.currentTime = 85;
  audio.emit("timeupdate");
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(api.calls.startPlayback.length, 3);
  assert.equal(api.calls.startPlayback[2].trackId, "a");
  assert.equal(api.calls.startPlayback[2].prepare, true);

  player.cycleRepeat(); // one
  player.cycleRepeat(); // off
  assert.equal(player.getState().repeat, "off");
  await player.playAt(0);
  assert.equal(api.calls.startPlayback.length, 4);
  assert.equal(api.calls.startPlayback[3].trackId, "a");
  assert.equal(api.calls.startPlayback[3].prepare, false);
  assert.equal(audio.src, "/v1/stream/tok-a-play");

  player.dispose();
});

test("pagehide skips saving progress when autoplay is blocked for episode or chapter", async () => {
  const audio = makeFakeAudio();
  audio.playBehavior = () => Promise.reject(new Error("NotAllowedError"));
  const fakeWindow = new EventTarget();
  Object.defineProperty(globalThis, "window", { value: fakeWindow, configurable: true });
  try {
    const api = makeMockApi();
    const errors = [];
    const player = createPlayer(api, { audioFactory: () => audio });
    player.subscribe("error", (e) => errors.push(e));

    const ep = {
      kind: "episode",
      id: "ep-blocked",
      title: "Blocked Ep",
      subtitle: "Pod",
      artworkUrl: null,
      durationMs: 300_000,
      audioUrl: "https://example.com/blocked.mp3",
      feedUrl: "https://example.com/feed.xml",
      guid: "g-blocked",
    };
    const ch = {
      kind: "chapter",
      id: "ch-blocked",
      title: "Blocked Ch",
      subtitle: "Book",
      artworkUrl: null,
      durationMs: 300_000,
      bookId: "33333333-3333-3333-3333-333333333333",
      part: 1,
    };

    await player.playQueue([ep, ch], 0);
    assert.equal(player.getState().status, "paused");
    assert.equal(errors[0].code, "autoplay_blocked");
    fakeWindow.dispatchEvent(new Event("pagehide"));
    assert.equal(api.calls.savePodcastProgress.length, 0);

    await player.playAt(1);
    assert.equal(player.getState().status, "paused");
    assert.equal(errors[1].code, "autoplay_blocked");
    fakeWindow.dispatchEvent(new Event("pagehide"));
    assert.equal(api.calls.saveBookPositions.length, 0);

    // Once playback actually starts, pagehide saves active progress normally.
    audio.playBehavior = () => Promise.resolve();
    await player.togglePlay();
    audio.currentTime = 45;
    fakeWindow.dispatchEvent(new Event("pagehide"));
    assert.equal(api.calls.saveBookPositions.length, 1);
    assert.equal(api.calls.saveBookPositions[0].items[0].position_ms, 45_000);

    player.dispose();
  } finally {
    delete globalThis.window;
  }
});

test("startTimeSec applies under loadSeq and stale chapter A cannot seek chapter B", async () => {
  const audio = makeFakeAudio();
  audio.duration = 600;
  const dA = makeDeferred();
  const startedA = makeDeferred();
  let delayA = true;
  const api = makeMockApi({
    playBookPart: async (_bookId, part) => {
      if (part === 1) {
        if (delayA) {
          startedA.resolve();
          return dA.promise;
        }
        return { token: "A" };
      }
      return { token: "B" };
    },
  });
  const player = createPlayer(api, { audioFactory: () => audio });
  const chapters = [
    {
      kind: "chapter",
      id: "b1:1",
      title: "Ch A",
      subtitle: "Book",
      artworkUrl: null,
      durationMs: 600_000,
      bookId: "b1",
      part: 1,
      startTimeSec: 420,
    },
    {
      kind: "chapter",
      id: "b1:2",
      title: "Ch B",
      subtitle: "Book",
      artworkUrl: null,
      durationMs: 600_000,
      bookId: "b1",
      part: 2,
      startTimeSec: 0,
    },
  ];

  // Start slow chapter A (saved 420s), then switch immediately to fast chapter B (0s).
  const pA = player.playQueue(chapters, 0);
  await startedA.promise;
  const pB = player.playQueue(chapters, 1);
  await pB;
  assert.equal(audio.src, "/v1/stream/B");
  assert.equal(audio.currentTime, 0);

  dA.resolve({ token: "A" });
  await pA;
  assert.equal(audio.src, "/v1/stream/B");
  assert.equal(audio.currentTime, 0);

  // Active chapter load applies startTimeSec properly.
  delayA = false;
  await player.playQueue(chapters, 0);
  assert.equal(audio.src, "/v1/stream/A");
  assert.equal(audio.currentTime, 420);

  // Active episode load also applies startTimeSec properly.
  const ep = {
    kind: "episode",
    id: "ep-start",
    title: "Ep",
    subtitle: "Pod",
    artworkUrl: null,
    durationMs: 600_000,
    audioUrl: "https://example.com/ep.mp3",
    feedUrl: "https://example.com/feed.xml",
    guid: "g-start",
    startTimeSec: 125,
  };
  await player.playQueue([ep], 0);
  assert.equal(audio.currentTime, 125);

  player.dispose();
});

test("W3C-06 dislike blacklist skips by id and canonical key, avoids loops, and ref-counts keys", async () => {
  const { canonicalTrackKey } = await import(pathToFileURL(process.env.PLAYER_JS).href);
  assert.equal(canonicalTrackKey(" Artist ", " Song "), "artist|song");
  assert.equal(canonicalTrackKey("", ""), "|");

  const audio = makeFakeAudio();
  const api = makeMockApi();
  const player = createPlayer(api, { audioFactory: () => audio });
  assert.equal(player.isSkipDisliked(), true);

  const mkTrack = (id, artist, title) => ({
    kind: "track",
    id,
    title,
    subtitle: artist,
    artworkUrl: null,
    durationMs: 100_000,
  });

  // Skip by id and by canonicalTrackKey in sequential mode
  player.setDislikedTracks([
    { id: "bad-id", artist: "X", title: "Bad" },
    { id: "other-id", artist: "Same Artist", title: "Same Title" },
  ]);
  assert.equal(player.getDislikedCount(), 2);

  const q = [
    mkTrack("t1", "Good", "One"),
    mkTrack("bad-id", "Good", "Two"),
    mkTrack("dup-id", " same artist ", "SAME TITLE"),
    mkTrack("t4", "Good", "Four"),
  ];
  await player.playQueue(q, 0);
  assert.equal(player.getState().item.id, "t1");
  await player.next();
  assert.equal(player.getState().item.id, "t4");

  // Manual playQueue still plays a disliked track
  await player.playQueue(q, 1);
  assert.equal(player.getState().item.id, "bad-id");

  // Ref-counting canonical key across two distinct ids
  player.setDislikedTracks([
    { id: "d1", artist: "Band", title: "Track" },
    { id: "d2", artist: "Band", title: "Track" },
  ]);
  player.markDisliked({ id: "d1", artist: "Band", title: "Track" }, false);
  const dupQ = [mkTrack("ok1", "A", "1"), mkTrack("d3", "Band", "Track"), mkTrack("ok2", "A", "2")];
  await player.playQueue(dupQ, 0);
  await player.next();
  assert.equal(player.getState().item.id, "ok2");
  player.markDisliked({ id: "d2", artist: "Band", title: "Track" }, false);
  await player.playQueue(dupQ, 0);
  await player.next();
  assert.equal(player.getState().item.id, "d3");

  // Removing without id clears the canonical key
  player.markDisliked({ id: "k1", artist: "Solo", title: "Tune" }, true);
  player.markDisliked({ artist: "Solo", title: "Tune" }, false);
  const soloQ = [mkTrack("s0", "A", "0"), mkTrack("k2", "Solo", "Tune")];
  await player.playQueue(soloQ, 0);
  await player.next();
  assert.equal(player.getState().item.id, "k2");

  // Empty artist and title canonical key ("|") still participates in blacklist matching
  player.setDislikedTracks([{ id: "empty-a", artist: "", title: "" }]);
  const emptyQ = [mkTrack("e-ok", "Ok", "Start"), mkTrack("empty-b", "", ""), mkTrack("e-end", "Ok", "End")];
  await player.playQueue(emptyQ, 0);
  await player.next();
  assert.equal(player.getState().item.id, "e-end");

  // NEW-04: disliking the last track in repeat=off pauses playback instead of continuing
  player.setDislikedTracks([]);
  const lastQ = [mkTrack("first-ok", "A", "1"), mkTrack("last-bad", "B", "2")];
  await player.playQueue(lastQ, 1);
  assert.equal(player.getState().status, "playing");
  player.markDisliked(lastQ[1], true);
  assert.equal(player.getState().status, "paused");
  // Manual playQueue of a disliked track still plays
  await player.playQueue(lastQ, 1);
  assert.equal(player.getState().item.id, "last-bad");
  assert.equal(player.getState().status, "playing");

  // Volume change unmutes; queue ops (enqueueNext, moveItem, removeAt, clearUpcoming) work
  player.toggleMute();
  assert.equal(player.getState().muted, true);
  player.setVolume(0.6);
  assert.equal(player.getState().muted, false);
  await player.playQueue([mkTrack("q1", "A", "1"), mkTrack("q3", "A", "3")], 0);
  player.enqueueNext(mkTrack("q2", "A", "2"));
  assert.deepEqual(player.getState().queue.map((t) => t.id), ["q1", "q2", "q3"]);
  player.moveItem(2, 1);
  assert.deepEqual(player.getState().queue.map((t) => t.id), ["q1", "q3", "q2"]);
  player.removeAt(1);
  assert.deepEqual(player.getState().queue.map((t) => t.id), ["q1", "q2"]);
  player.clearUpcoming();
  assert.deepEqual(player.getState().queue.map((t) => t.id), ["q1"]);
  assert.equal(player.getState().index, 0);

  // Shuffle skips disliked tracks matching ONLY by id AND ONLY by canonical key
  player.setDislikedTracks([
    { id: "sh-bad-id", artist: "Different", title: "Artist" },
    { id: "sh-other-id", artist: "Key Artist", title: "Key Title" },
  ]);
  player.toggleShuffle();
  await player.playQueue(
    [
      mkTrack("s1", "A", "1"),
      mkTrack("sh-bad-id", "Unrelated", "Song"),
      mkTrack("sh-key-dup", " key artist ", "KEY TITLE"),
      mkTrack("s2", "A", "2"),
    ],
    0,
  );
  await player.next();
  assert.equal(player.getState().item.id, "s2");

  // All disliked with repeat="all" and shuffle=true terminates cleanly without infinite loop
  player.cycleRepeat(); // "all"
  player.setDislikedTracks([
    { id: "a", artist: "A", title: "A" },
    { id: "b", artist: "B", title: "B" },
  ]);
  await player.playQueue([mkTrack("a", "A", "A"), mkTrack("b", "B", "B")], 0);
  await player.next();
  assert.equal(player.getState().status, "paused");
  assert.equal(player.getState().item.id, "a");

  // ended event also stops cleanly when all disliked
  player.togglePlay();
  audio.emit("ended");
  assert.equal(player.getState().status, "paused");

  // setSkipDisliked(false) disables auto-skip
  player.setSkipDisliked(false);
  player.toggleShuffle();
  await player.playQueue([mkTrack("a", "A", "A"), mkTrack("b", "B", "B")], 0);
  await player.next();
  assert.equal(player.getState().item.id, "b");

  player.dispose();
});
"""


def test_player_js_syntax() -> None:
    proc = subprocess.run(
        ["node", "--check", str(PLAYER_JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node --check failed: {proc.stderr}"


def test_player_engine_node_suite() -> None:
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as fh:
        fh.write(NODE_TEST_SCRIPT)
        script_path = Path(fh.name)
    try:
        proc = subprocess.run(
            ["node", "--test", str(script_path)],
            env={**os.environ, "PLAYER_JS": str(PLAYER_JS)},
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        script_path.unlink(missing_ok=True)
    assert proc.returncode == 0, f"node --test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "# tests 0" not in proc.stdout, f"node --test ran zero tests:\n{proc.stdout}"
    assert "# fail 0" in proc.stdout, f"node --test had failures:\n{proc.stdout}"
