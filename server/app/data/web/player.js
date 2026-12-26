/**
 * HTML5 audio playback engine with unified track|episode|chapter queue,
 * race protection, next-track preload, MediaSession integration,
 * progress/history reporting, and strict error classification.
 */

const REPEAT_MODES = ["off", "all", "one"];
const MEDIA_ERR_NETWORK = 2;
const MEDIA_ERR_DECODE = 3;
const PRELOAD_THRESHOLD_SEC = 20;
const PROGRESS_INTERVAL_SEC = 15;
const HISTORY_MIN_SEC = 30;
const HISTORY_MIN_RATIO = 0.5;
const STREAM_PREFIX = "/v1/stream/";
const SKIP_DEFAULT_SEC = 10;

function isValidHttpsUrl(url) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed.toLowerCase().startsWith("https://")) return false;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function makeIsoNow() {
  return new Date().toISOString();
}

export function canonicalTrackKey(artist, title) {
  return String(artist || "").trim().toLowerCase() + "|" + String(title || "").trim().toLowerCase();
}

const ANON_DISLIKE_REF = "__anon__";

function clamp(val, min, max, fallback) {
  const num = Number(val);
  if (!Number.isFinite(num)) return fallback;
  return Math.max(min, Math.min(max, num));
}

export function createPlayer(api, { audioFactory } = {}) {
  const bus = new EventTarget();
  const audio = audioFactory ? audioFactory() : new Audio();
  audio.preload = "auto";
  const hostWindow = typeof window !== "undefined" ? window : null;

  let queue = [];
  let index = -1;
  let status = "idle";
  let currentToken = null;
  let loadSeq = 0;
  let pendingAbort = null;
  let prepared = null;
  let preparingTrackId = null;
  let plannedNextIndex = -1;
  let loadedSource = false;
  let playbackStarted = false;
  let wantPlay = false;
  let mediaHandlersActive = false;
  let historyRecorded = false;
  let listenedSec = 0;
  let lastTimeSec = 0;
  let lastProgressSaveSec = 0;
  let lastSavedProgressSec = null;
  let cookieRetryUsed = false;
  let shuffle = false;
  let repeat = "off";
  let volume = 1;
  let muted = false;
  let rate = 1;
  let skipDisliked = true;
  const dislikedIds = new Set();
  const dislikedIdToKey = new Map();
  const dislikedKeyRefs = new Map();
  const dislikedMetaById = new Map();
  const dislikedAnonByKey = new Map();
  let lastError = null;
  let disposed = false;

  function itemCanonicalKey(item) {
    if (!item || typeof item !== "object") return "";
    return canonicalTrackKey(item.artist ?? item.subtitle, item.title);
  }

  function removeKeyRef(key, refId) {
    if (!key) return;
    const refs = dislikedKeyRefs.get(key);
    if (!refs) return;
    refs.delete(refId);
    if (refs.size === 0) {
      dislikedKeyRefs.delete(key);
    }
  }

  function addDislikedEntry(track) {
    if (!track || typeof track !== "object") return;
    const id =
      track.id !== undefined && track.id !== null && String(track.id) !== ""
        ? String(track.id)
        : "";
    const key = itemCanonicalKey(track);
    if (id) {
      const prevKey = dislikedIdToKey.get(id);
      if (prevKey && prevKey !== key) {
        removeKeyRef(prevKey, id);
      }
      dislikedIds.add(id);
      dislikedMetaById.set(id, { ...track, id });
      if (key) {
        dislikedIdToKey.set(id, key);
        let refs = dislikedKeyRefs.get(key);
        if (!refs) {
          refs = new Set();
          dislikedKeyRefs.set(key, refs);
        }
        refs.add(id);
      } else if (prevKey) {
        dislikedIdToKey.delete(id);
      }
    } else if (key) {
      let refs = dislikedKeyRefs.get(key);
      if (!refs) {
        refs = new Set();
        dislikedKeyRefs.set(key, refs);
      }
      refs.add(ANON_DISLIKE_REF);
      dislikedAnonByKey.set(key, { ...track });
    }
  }

  function removeDislikedEntry(track) {
    if (!track || typeof track !== "object") return;
    const id =
      track.id !== undefined && track.id !== null && String(track.id) !== ""
        ? String(track.id)
        : "";
    const key = itemCanonicalKey(track);
    if (id) {
      dislikedIds.delete(id);
      dislikedMetaById.delete(id);
      const prevKey = dislikedIdToKey.get(id);
      dislikedIdToKey.delete(id);
      removeKeyRef(prevKey, id);
      if (key && key !== prevKey) {
        removeKeyRef(key, id);
      }
    } else if (key) {
      dislikedKeyRefs.delete(key);
      dislikedAnonByKey.delete(key);
    }
  }

  function isTrackDisliked(item) {
    if (!item || (item.kind && item.kind !== "track")) return false;
    if (item.id !== undefined && item.id !== null && String(item.id) !== "") {
      if (dislikedIds.has(String(item.id))) return true;
    }
    const key = itemCanonicalKey(item);
    if (key) {
      const refs = dislikedKeyRefs.get(key);
      if (refs && refs.size > 0) return true;
    }
    return false;
  }

  function shouldSkipItem(item) {
    return skipDisliked && isTrackDisliked(item);
  }

  function setDislikedTracks(tracks) {
    dislikedIds.clear();
    dislikedIdToKey.clear();
    dislikedKeyRefs.clear();
    dislikedMetaById.clear();
    dislikedAnonByKey.clear();
    if (Array.isArray(tracks)) {
      for (const tr of tracks) addDislikedEntry(tr);
    }
    clearPrepared();
  }

  function markDisliked(track, isDisliked) {
    if (isDisliked) {
      addDislikedEntry(track);
    } else {
      removeDislikedEntry(track);
    }
    clearPrepared();
  }

  function setSkipDisliked(enabled) {
    skipDisliked = Boolean(enabled);
    clearPrepared();
  }

  function isSkipDisliked() {
    return skipDisliked;
  }

  function getDislikedTracks() {
    return [...dislikedMetaById.values(), ...dislikedAnonByKey.values()];
  }

  function getDislikedCount() {
    return dislikedMetaById.size + dislikedAnonByKey.size;
  }

  function emit(name, detail) {
    bus.dispatchEvent(new CustomEvent(name, { detail }));
  }

  function currentItem() {
    return index >= 0 && index < queue.length ? queue[index] : null;
  }

  function itemDurationSec(item) {
    const d = Number(audio.duration);
    if (Number.isFinite(d) && d > 0) return d;
    if (item && Number(item.durationMs) > 0) return Number(item.durationMs) / 1000;
    return 0;
  }

  function getState() {
    const item = currentItem();
    const cur = Number(audio.currentTime);
    return {
      status,
      queue: [...queue],
      index,
      item,
      currentTime: Number.isFinite(cur) && cur >= 0 ? cur : 0,
      duration: itemDurationSec(item),
      volume,
      muted,
      rate,
      shuffle,
      repeat,
      error: lastError,
    };
  }

  function abortPending() {
    loadSeq += 1;
    if (pendingAbort) {
      pendingAbort.abort();
      pendingAbort = null;
    }
    preparingTrackId = null;
  }

  function clearPrepared() {
    prepared = null;
    preparingTrackId = null;
    plannedNextIndex = -1;
  }

  function getMediaSession() {
    if (typeof navigator === "undefined" || !navigator.mediaSession) return null;
    return navigator.mediaSession;
  }

  function updateMediaSessionMetadata(item) {
    const ms = getMediaSession();
    if (!ms) return;
    try {
      if (!item) {
        ms.metadata = null;
        return;
      }
      const init = {
        title: String(item.title || ""),
        artist: String(item.subtitle || ""),
        artwork: item.artworkUrl ? [{ src: String(item.artworkUrl) }] : [],
      };
      ms.metadata = typeof MediaMetadata === "function" ? new MediaMetadata(init) : init;
    } catch {
      // Ignore MediaSession errors in restricted environments.
    }
  }

  function setMediaHandler(name, fn) {
    const ms = getMediaSession();
    if (!ms || typeof ms.setActionHandler !== "function") return;
    try {
      ms.setActionHandler(name, fn);
    } catch {
      // Unsupported action handler.
    }
  }

  function registerMediaSessionHandlers() {
    if (mediaHandlersActive) return;
    mediaHandlersActive = true;
    setMediaHandler("play", () => {
      if (audio.paused) togglePlay();
    });
    setMediaHandler("pause", () => pause());
    setMediaHandler("previoustrack", () => prev());
    setMediaHandler("nexttrack", () => next());
    setMediaHandler("seekbackward", (details) => {
      const offset = details && Number(details.seekOffset) > 0 ? Number(details.seekOffset) : SKIP_DEFAULT_SEC;
      skipBy(-offset);
    });
    setMediaHandler("seekforward", (details) => {
      const offset = details && Number(details.seekOffset) > 0 ? Number(details.seekOffset) : SKIP_DEFAULT_SEC;
      skipBy(offset);
    });
    setMediaHandler("seekto", (details) => {
      if (details && details.seekTime !== undefined) seek(details.seekTime);
    });
  }

  function clearMediaSessionHandlers() {
    mediaHandlersActive = false;
    for (const action of [
      "play",
      "pause",
      "previoustrack",
      "nexttrack",
      "seekbackward",
      "seekforward",
      "seekto",
    ]) {
      setMediaHandler(action, null);
    }
  }

  function nextSequentialIndex() {
    const len = queue.length;
    if (len === 0) return -1;
    const limit = repeat === "all" ? len : Math.max(0, len - 1 - index);
    for (let step = 1; step <= limit; step += 1) {
      const candidate = (index + step) % len;
      if (!shouldSkipItem(queue[candidate])) return candidate;
    }
    return -1;
  }

  function pickShuffleIndex() {
    const eligible = [];
    for (let i = 0; i < queue.length; i += 1) {
      if (i !== index && !shouldSkipItem(queue[i])) {
        eligible.push(i);
      }
    }
    if (eligible.length === 0) {
      if (repeat === "all" && index >= 0 && index < queue.length && !shouldSkipItem(queue[index])) {
        return index;
      }
      return -1;
    }
    return eligible[Math.floor(Math.random() * eligible.length)];
  }

  function pickNextIndex() {
    if (queue.length === 0) return -1;
    if (shuffle && queue.length > 1) {
      if (
        plannedNextIndex >= 0 &&
        plannedNextIndex < queue.length &&
        plannedNextIndex !== index &&
        !shouldSkipItem(queue[plannedNextIndex])
      ) {
        return plannedNextIndex;
      }
      plannedNextIndex = pickShuffleIndex();
      return plannedNextIndex;
    }
    plannedNextIndex = nextSequentialIndex();
    return plannedNextIndex;
  }

  function emitError(code, extra = null) {
    lastError = extra ? { code, ...extra } : { code };
    emit("error", lastError);
  }

  function recordTrackHistory(item, positionSec) {
    if (historyRecorded || !item || item.kind !== "track") return;
    if (!api || typeof api.recordHistory !== "function") return;
    historyRecorded = true;
    const playedMs = Math.max(0, Math.round(positionSec * 1000));
    Promise.resolve(api.recordHistory(item.id, playedMs)).catch(() => null);
  }

  function saveItemProgress(item, positionSec, done = false) {
    if (!item || !api) return;
    const posMs = Math.max(0, Math.round(positionSec * 1000));
    if (item.kind === "episode" && item.feedUrl && item.guid) {
      if (typeof api.savePodcastProgress !== "function") return;
      Promise.resolve(
        api.savePodcastProgress({
          items: [
            {
              feed_url: item.feedUrl,
              guid: item.guid,
              position_ms: posMs,
              done: Boolean(done),
              updated_at: makeIsoNow(),
            },
          ],
        }),
      ).catch(() => null);
    } else if (item.kind === "chapter" && item.bookId && Number.isInteger(item.part)) {
      if (typeof api.saveBookPositions !== "function") return;
      Promise.resolve(
        api.saveBookPositions({
          items: [
            {
              book_id: item.bookId,
              part: item.part,
              position_ms: posMs,
              finished: Boolean(done),
              updated_at: makeIsoNow(),
            },
          ],
        }),
      ).catch(() => null);
    }
  }

  function maybePrepareNext(item, remainingSec) {
    if (!item || item.kind !== "track" || repeat === "one") return;
    if (remainingSec > PRELOAD_THRESHOLD_SEC) return;
    if (!api || typeof api.startPlayback !== "function") return;
    const nextIdx = pickNextIndex();
    if (nextIdx < 0 || nextIdx === index) return;
    const nextItem = queue[nextIdx];
    if (!nextItem || nextItem.kind !== "track" || !nextItem.id) return;
    if (prepared && prepared.trackId === nextItem.id) return;
    if (preparingTrackId === nextItem.id) return;

    const run = loadSeq;
    const targetId = nextItem.id;
    preparingTrackId = targetId;
    const signal = pendingAbort ? pendingAbort.signal : undefined;
    Promise.resolve(api.startPlayback(targetId, { prepare: true, signal }))
      .then((res) => {
        if (disposed || run !== loadSeq || preparingTrackId !== targetId) return;
        preparingTrackId = null;
        if (res && res.token) {
          prepared = { trackId: targetId, token: String(res.token) };
        }
      })
      .catch(() => {
        if (run === loadSeq && preparingTrackId === targetId) {
          preparingTrackId = null;
        }
      });
  }

  function applyInitialSeek(item, run) {
    if (run !== loadSeq || !item) return;
    const raw = item.startTimeSec;
    if (raw === undefined || raw === null || raw === "") return;
    const target = Number(raw);
    if (!Number.isFinite(target) || target < 0) return;
    const dur = itemDurationSec(item);
    const clamped = dur > 0 ? Math.min(target, dur) : target;
    audio.currentTime = clamped;
    lastTimeSec = clamped;
    lastProgressSaveSec = clamped;
  }

  function startAudioPlay(run) {
    let playResult;
    try {
      playResult = audio.play();
    } catch {
      if (run === loadSeq && wantPlay) {
        status = "paused";
        emitError("autoplay_blocked");
        emit("state", getState());
      }
      return Promise.resolve();
    }
    return Promise.resolve(playResult).then(
      () => {
        if (disposed || run !== loadSeq || !wantPlay) return;
        playbackStarted = true;
      },
      () => {
        if (disposed || run !== loadSeq || !wantPlay) return;
        status = "paused";
        emitError("autoplay_blocked");
        emit("state", getState());
      },
    );
  }

  function onTimeUpdate() {
    const item = currentItem();
    if (!loadedSource || !item) return;
    const cur = Math.max(0, Number(audio.currentTime) || 0);
    const dur = itemDurationSec(item);

    if (item.kind === "track") {
      if (cur > lastTimeSec) {
        listenedSec += cur - lastTimeSec;
      }
      lastTimeSec = cur;
      if (!historyRecorded && (listenedSec >= HISTORY_MIN_SEC || (dur > 0 && listenedSec >= dur * HISTORY_MIN_RATIO))) {
        recordTrackHistory(item, listenedSec);
      }
      if (dur > 0) {
        maybePrepareNext(item, dur - cur);
      }
    } else if (item.kind === "episode" || item.kind === "chapter") {
      lastTimeSec = cur;
      if (cur < lastProgressSaveSec) {
        lastProgressSaveSec = cur;
      } else if (cur - lastProgressSaveSec >= PROGRESS_INTERVAL_SEC) {
        lastProgressSaveSec = cur;
        lastSavedProgressSec = cur;
        saveItemProgress(item, cur, false);
      }
    }
    emit("time", getState());
  }

  function onSeeked() {
    if (!loadedSource) return;
    const cur = Math.max(0, Number(audio.currentTime) || 0);
    lastTimeSec = cur;
    lastProgressSaveSec = cur;
  }

  function onDurationChange() {
    if (!loadedSource) return;
    emit("time", getState());
  }

  function onEnded() {
    const item = currentItem();
    if (!loadedSource || !item) return;
    const cur = Math.max(0, Number(audio.currentTime) || 0);
    if (item.kind === "track") {
      if (cur > lastTimeSec) {
        listenedSec += cur - lastTimeSec;
      }
      lastTimeSec = cur;
      const dur = itemDurationSec(item);
      if (!historyRecorded && (listenedSec >= HISTORY_MIN_SEC || (dur > 0 && listenedSec >= dur * HISTORY_MIN_RATIO))) {
        recordTrackHistory(item, listenedSec);
      }
    } else {
      const endPos = cur || itemDurationSec(item);
      lastProgressSaveSec = endPos;
      lastSavedProgressSec = endPos;
      saveItemProgress(item, endPos, true);
    }

    if (repeat === "one") {
      const run = loadSeq;
      audio.currentTime = 0;
      lastTimeSec = 0;
      listenedSec = 0;
      historyRecorded = false;
      lastProgressSaveSec = 0;
      lastSavedProgressSec = null;
      playbackStarted = false;
      status = "playing";
      wantPlay = true;
      emit("state", getState());
      startAudioPlay(run);
      return;
    }

    const nextIdx = pickNextIndex();
    if (nextIdx >= 0) {
      playAt(nextIdx);
    } else {
      wantPlay = false;
      status = "paused";
      emit("state", getState());
    }
  }

  function onAudioError() {
    const item = currentItem();
    if (!loadedSource || !item) return;
    const code = audio.error ? Number(audio.error.code || 0) : 0;

    if (item.kind === "track" && code === MEDIA_ERR_DECODE && currentToken) {
      if (api && typeof api.reportPlaybackFailed === "function") {
        Promise.resolve(api.reportPlaybackFailed(currentToken)).catch(() => null);
      }
    } else if (
      (item.kind === "track" || item.kind === "chapter") &&
      code === MEDIA_ERR_NETWORK &&
      !cookieRetryUsed &&
      api &&
      typeof api.ensureMediaCookie === "function"
    ) {
      cookieRetryUsed = true;
      Promise.resolve(api.ensureMediaCookie(true)).catch(() => null);
    }

    status = "error";
    emitError(code);
    emit("state", getState());
  }

  function onPageHide() {
    const item = currentItem();
    if (!loadedSource || !playbackStarted || !item || (item.kind !== "episode" && item.kind !== "chapter")) return;
    const cur = Math.max(0, Number(audio.currentTime) || 0);
    if (audio.paused && lastSavedProgressSec === cur) return;
    lastProgressSaveSec = cur;
    lastSavedProgressSec = cur;
    saveItemProgress(item, cur, false);
  }

  audio.addEventListener("timeupdate", onTimeUpdate);
  audio.addEventListener("seeked", onSeeked);
  audio.addEventListener("durationchange", onDurationChange);
  audio.addEventListener("loadedmetadata", onDurationChange);
  audio.addEventListener("ended", onEnded);
  audio.addEventListener("error", onAudioError);
  if (hostWindow && typeof hostWindow.addEventListener === "function") {
    hostWindow.addEventListener("pagehide", onPageHide);
  }
  registerMediaSessionHandlers();

  function clearAudioElement() {
    try {
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
    } catch {
      // Headless audio doubles may omit load/removeAttribute.
    }
  }

  function clearQueue() {
    abortPending();
    clearPrepared();
    currentToken = null;
    loadedSource = false;
    playbackStarted = false;
    wantPlay = false;
    historyRecorded = false;
    listenedSec = 0;
    lastTimeSec = 0;
    lastProgressSaveSec = 0;
    lastSavedProgressSec = null;
    cookieRetryUsed = false;
    lastError = null;
    queue = [];
    index = -1;
    status = "idle";
    clearAudioElement();
    updateMediaSessionMetadata(null);
    clearMediaSessionHandlers();
    emit("queue", getState());
    emit("state", getState());
  }

  async function ensureCookieSafe() {
    if (!api || typeof api.ensureMediaCookie !== "function") return;
    await api.ensureMediaCookie();
  }

  async function playAt(nextIndex) {
    if (disposed || nextIndex < 0 || nextIndex >= queue.length) return;
    abortPending();
    const run = loadSeq;
    const controller = new AbortController();
    pendingAbort = controller;
    const wasLoaded = loadedSource || Boolean(audio.src);
    loadedSource = false;
    playbackStarted = false;
    wantPlay = true;
    plannedNextIndex = -1;
    if (wasLoaded) {
      clearAudioElement();
    }
    index = nextIndex;
    currentToken = null;
    historyRecorded = false;
    listenedSec = 0;
    lastTimeSec = 0;
    lastProgressSaveSec = 0;
    lastSavedProgressSec = null;
    cookieRetryUsed = false;
    lastError = null;
    status = "loading";

    const item = currentItem();
    registerMediaSessionHandlers();
    updateMediaSessionMetadata(item);
    emit("state", getState());

    if (!item || run !== loadSeq) return;

    try {
      if (item.kind === "episode") {
        if (!isValidHttpsUrl(item.audioUrl)) {
          if (run !== loadSeq) return;
          clearAudioElement();
          status = "error";
          emitError("insecure_audio_url");
          emit("state", getState());
          return;
        }
        if (run !== loadSeq) return;
        audio.src = item.audioUrl.trim();
        audio.playbackRate = rate;
        loadedSource = true;
        applyInitialSeek(item, run);
        if (!wantPlay) {
          status = "paused";
          emit("state", getState());
          return;
        }
        status = "playing";
        emit("state", getState());
        await startAudioPlay(run);
        return;
      }

      if (item.kind === "chapter") {
        await ensureCookieSafe();
        if (run !== loadSeq) return;
        const res = await api.playBookPart(item.bookId, item.part);
        if (run !== loadSeq) return;
        if (!res || !res.token) {
          status = "error";
          emitError("playback_unavailable");
          emit("state", getState());
          return;
        }
        currentToken = String(res.token);
        audio.src = `${STREAM_PREFIX}${encodeURIComponent(currentToken)}`;
        audio.playbackRate = rate;
        loadedSource = true;
        applyInitialSeek(item, run);
        if (!wantPlay) {
          status = "paused";
          emit("state", getState());
          return;
        }
        status = "playing";
        emit("state", getState());
        await startAudioPlay(run);
        return;
      }

      // Default kind: "track"
      await ensureCookieSafe();
      if (run !== loadSeq) return;

      let token = null;
      if (prepared && prepared.trackId === item.id && prepared.token) {
        token = prepared.token;
        prepared = null;
      } else {
        clearPrepared();
        const res = await api.startPlayback(item.id, {
          prepare: false,
          signal: controller.signal,
        });
        if (run !== loadSeq) return;
        if (!res || !res.token) {
          status = "error";
          emitError("playback_unavailable");
          emit("state", getState());
          return;
        }
        token = String(res.token);
      }

      if (run !== loadSeq) return;
      currentToken = token;
      audio.src = `${STREAM_PREFIX}${encodeURIComponent(currentToken)}`;
      audio.playbackRate = rate;
      loadedSource = true;
      applyInitialSeek(item, run);
      if (!wantPlay) {
        status = "paused";
        emit("state", getState());
        return;
      }
      status = "playing";
      emit("state", getState());
      await startAudioPlay(run);
    } catch (err) {
      if (disposed || run !== loadSeq) return;
      status = "error";
      const code = (err && (err.code || err.status)) || "playback_error";
      emitError(code);
      emit("state", getState());
    } finally {
      if (pendingAbort === controller) {
        pendingAbort = null;
      }
    }
  }

  function playQueue(items, startIndex = 0) {
    clearPrepared();
    queue = Array.isArray(items) ? [...items] : [];
    emit("queue", getState());
    if (queue.length > 0) {
      const idx = Math.max(0, Math.min(Number(startIndex) || 0, queue.length - 1));
      return playAt(idx);
    }
    clearQueue();
    return Promise.resolve();
  }

  function enqueue(item) {
    if (!item) return;
    queue = [...queue, item];
    emit("queue", getState());
  }

  function togglePlay() {
    if (audio.paused) {
      const item = currentItem();
      if (!item) return Promise.resolve();
      wantPlay = true;
      if (status === "loading") {
        return Promise.resolve();
      }
      if (!loadedSource) {
        return playAt(index);
      }
      const run = loadSeq;
      status = "playing";
      emit("state", getState());
      return startAudioPlay(run);
    }
    return pause();
  }

  function pause() {
    wantPlay = false;
    audio.pause();
    const item = currentItem();
    if (loadedSource && item && (item.kind === "episode" || item.kind === "chapter")) {
      const cur = Math.max(0, Number(audio.currentTime) || 0);
      lastProgressSaveSec = cur;
      lastSavedProgressSec = cur;
      saveItemProgress(item, cur, false);
    }
    status = item ? "paused" : "idle";
    emit("state", getState());
    return Promise.resolve();
  }

  function next() {
    const nextIdx = pickNextIndex();
    if (nextIdx < 0) {
      if (queue.length > 0 && queue.every((it) => shouldSkipItem(it))) {
        wantPlay = false;
        audio.pause();
        status = currentItem() ? "paused" : "idle";
        emit("state", getState());
      }
      return Promise.resolve();
    }
    return playAt(nextIdx);
  }

  function prev() {
    if (queue.length === 0) return Promise.resolve();
    if (index > 0) return playAt(index - 1);
    if (repeat === "all") return playAt(queue.length - 1);
    seek(0);
    return Promise.resolve();
  }

  function seek(seconds) {
    const item = currentItem();
    if (!item) return;
    const target = Math.max(0, Number(seconds) || 0);
    const dur = itemDurationSec(item);
    const clamped = dur > 0 ? Math.min(target, dur) : target;
    audio.currentTime = clamped;
    lastTimeSec = clamped;
    lastProgressSaveSec = clamped;
    emit("time", getState());
  }

  function skipBy(deltaSeconds) {
    seek((Number(audio.currentTime) || 0) + (Number(deltaSeconds) || 0));
  }

  function setVolume(v) {
    volume = clamp(v, 0, 1, volume);
    audio.volume = volume;
    emit("state", getState());
  }

  function toggleMute() {
    muted = !muted;
    audio.muted = muted;
    emit("state", getState());
  }

  function setRate(nextRate) {
    rate = clamp(nextRate, 0.5, 2.0, 1);
    audio.playbackRate = rate;
    emit("state", getState());
  }

  function toggleShuffle() {
    shuffle = !shuffle;
    clearPrepared();
    emit("state", getState());
  }

  function cycleRepeat() {
    const pos = REPEAT_MODES.indexOf(repeat);
    repeat = REPEAT_MODES[(pos + 1) % REPEAT_MODES.length];
    if (!shuffle || queue.length <= 1) {
      const nextIdx = nextSequentialIndex();
      const nextItem = nextIdx >= 0 ? queue[nextIdx] : null;
      if (!nextItem || nextItem.kind !== "track" || nextIdx !== plannedNextIndex) {
        clearPrepared();
      }
    }
    emit("state", getState());
  }

  function subscribe(eventName, fn) {
    const handler = (ev) => fn(ev.detail);
    bus.addEventListener(eventName, handler);
    return () => bus.removeEventListener(eventName, handler);
  }

  async function getLyricsForCurrent() {
    const item = currentItem();
    if (!item || item.kind !== "track") return null;
    return api.getLyrics(item.id);
  }

  function dispose() {
    disposed = true;
    audio.removeEventListener("timeupdate", onTimeUpdate);
    audio.removeEventListener("seeked", onSeeked);
    audio.removeEventListener("durationchange", onDurationChange);
    audio.removeEventListener("loadedmetadata", onDurationChange);
    audio.removeEventListener("ended", onEnded);
    audio.removeEventListener("error", onAudioError);
    if (hostWindow && typeof hostWindow.removeEventListener === "function") {
      hostWindow.removeEventListener("pagehide", onPageHide);
    }
    clearMediaSessionHandlers();
    clearQueue();
  }

  return {
    playQueue,
    enqueue,
    playAt,
    togglePlay,
    pause,
    next,
    prev,
    seek,
    skipBy,
    setVolume,
    toggleMute,
    setRate,
    toggleShuffle,
    cycleRepeat,
    clearQueue,
    setDislikedTracks,
    markDisliked,
    setSkipDisliked,
    isSkipDisliked,
    getDislikedTracks,
    getDislikedCount,
    getState,
    subscribe,
    getLyricsForCurrent,
    dispose,
  };
}
