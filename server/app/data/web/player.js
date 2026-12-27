/**
 * HTML5 audio playback engine with unified track|episode|chapter queue,
 * race protection, next-track preload, MediaSession integration,
 * progress/history reporting, and strict error classification.
 */

const REPEAT_MODES = ["off", "all", "one"];
const MEDIA_ERR_NETWORK = 2;
const MEDIA_ERR_DECODE = 3;
const PRELOAD_THRESHOLD_SEC = 20;
const PREPARED_TTL_MS = 10 * 60 * 1000;
const PROGRESS_INTERVAL_SEC = 15;
const HISTORY_MIN_SEC = 30;
const HISTORY_MIN_RATIO = 0.5;
const STREAM_PREFIX = "/v1/stream/";
const SKIP_DEFAULT_SEC = 10;
const PREV_RESTART_SEC = 3;
const MAX_CONSECUTIVE_ERRORS = 3;

let listenIdCounter = 0;

function makeListenId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  listenIdCounter += 1;
  return `listen-${Date.now()}-${listenIdCounter}`;
}

function shuffleArrayInPlace(arr) {
  for (let i = arr.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    const tmp = arr[i];
    arr[i] = arr[j];
    arr[j] = tmp;
  }
  return arr;
}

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

export function createPlayer(
  api,
  { audioFactory, initialVolume = 1, initialMuted = false, initialMediaRate = 1 } = {},
) {
  const bus = new EventTarget();
  const audio = audioFactory ? audioFactory() : new Audio();
  audio.preload = "auto";
  const hostWindow = typeof window !== "undefined" ? window : null;

  let queue = [];
  let index = -1;
  let status = "idle";
  let currentToken = null;
  let currentListenId = null;
  let loadSeq = 0;
  let pendingAbort = null;
  let prepareAbort = null;
  let prepared = null;
  let preparingTrackId = null;
  let plannedNextIndex = -1;
  let loadedSource = false;
  let playbackStarted = false;
  let wantPlay = false;
  let mediaHandlersActive = false;
  let historyRecorded = false;
  let historyRecordingInFlight = false;
  let listenedSec = 0;
  let lastTimeSec = 0;
  let lastProgressSaveSec = 0;
  let lastSavedProgressSec = null;
  let cookieRetryUsed = false;
  let recoveryUsedForLoad = false;
  let consecutiveErrors = 0;
  let pendingSeekCleanup = null;
  let shuffle = false;
  let shuffleBag = [];
  let playHistory = [];
  let repeat = "off";
  let volume = clamp(initialVolume, 0, 1, 1);
  let muted = Boolean(initialMuted);
  let mediaRate = clamp(initialMediaRate, 0.5, 2.0, 1);
  audio.volume = volume;
  audio.muted = muted;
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
    const cur = currentItem();
    if (isDisliked && skipDisliked && cur && isTrackDisliked(cur) && (status === "playing" || status === "loading")) {
      next();
    }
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

  function effectiveRateFor(item) {
    if (item && (item.kind === "episode" || item.kind === "chapter")) {
      return mediaRate;
    }
    return 1;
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
      rate: effectiveRateFor(item),
      mediaRate,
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
    if (prepareAbort) {
      prepareAbort.abort();
      prepareAbort = null;
    }
    preparingTrackId = null;
  }

  function clearPrepared() {
    if (prepareAbort) {
      prepareAbort.abort();
      prepareAbort = null;
    }
    prepared = null;
    preparingTrackId = null;
    plannedNextIndex = -1;
  }

  function clearPendingSeek() {
    if (pendingSeekCleanup) {
      pendingSeekCleanup();
      pendingSeekCleanup = null;
    }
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
        ms.playbackState = "none";
        return;
      }
      const init = {
        title: String(item.title || ""),
        artist: String(item.subtitle || ""),
        album: String(item.album || ""),
        artwork: item.artworkUrl ? [{ src: String(item.artworkUrl) }] : [],
      };
      ms.metadata = typeof MediaMetadata === "function" ? new MediaMetadata(init) : init;
    } catch {
      // Ignore MediaSession errors in restricted environments.
    }
  }

  function updateMediaSessionPlaybackState() {
    const ms = getMediaSession();
    if (!ms) return;
    try {
      if (status === "playing") ms.playbackState = "playing";
      else if (status === "paused" || status === "loading") ms.playbackState = "paused";
      else ms.playbackState = "none";
    } catch {
      // Ignore unsupported playbackState.
    }
  }

  function updateMediaSessionPosition() {
    const ms = getMediaSession();
    if (!ms || typeof ms.setPositionState !== "function") return;
    const item = currentItem();
    if (!item) return;
    const duration = itemDurationSec(item);
    const position = Math.max(0, Number(audio.currentTime) || 0);
    if (!Number.isFinite(duration) || duration <= 0) return;
    try {
      ms.setPositionState({
        duration,
        playbackRate: effectiveRateFor(item),
        position: Math.min(position, duration),
      });
    } catch {
      // Ignore invalid position state errors.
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

  function rebuildShuffleBag(excludeIdx = index) {
    const indices = [];
    for (let i = 0; i < queue.length; i += 1) {
      if (i !== excludeIdx && !shouldSkipItem(queue[i])) {
        indices.push(i);
      }
    }
    shuffleBag = shuffleArrayInPlace(indices);
  }

  function pickShuffleIndex() {
    while (shuffleBag.length > 0) {
      const candidate = shuffleBag.pop();
      if (
        candidate >= 0 &&
        candidate < queue.length &&
        candidate !== index &&
        !shouldSkipItem(queue[candidate])
      ) {
        return candidate;
      }
    }
    if (repeat === "all" && queue.length > 0) {
      rebuildShuffleBag(index);
      if (shuffleBag.length > 0) return shuffleBag.pop();
      if (index >= 0 && index < queue.length && !shouldSkipItem(queue[index])) {
        return index;
      }
    }
    return -1;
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
    if (historyRecorded || historyRecordingInFlight || !item || item.kind !== "track") return;
    if (!api || typeof api.recordHistory !== "function") return;
    historyRecordingInFlight = true;
    const run = loadSeq;
    const playedMs = Math.max(0, Math.round(positionSec * 1000));
    const listenId = currentListenId || (currentListenId = makeListenId());
    Promise.resolve(api.recordHistory(item.id, playedMs, listenId))
      .then(() => {
        if (run === loadSeq && currentListenId === listenId) {
          historyRecorded = true;
          historyRecordingInFlight = false;
        }
      })
      .catch(() => {
        if (run === loadSeq && currentListenId === listenId) {
          historyRecordingInFlight = false;
        }
      });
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
    if (prepareAbort) prepareAbort.abort();
    const prepCtrl = typeof AbortController === "function" ? new AbortController() : null;
    prepareAbort = prepCtrl;
    const signal = prepCtrl ? prepCtrl.signal : undefined;
    Promise.resolve(api.startPlayback(targetId, { prepare: true, signal }))
      .then((res) => {
        if (disposed || run !== loadSeq || preparingTrackId !== targetId) return;
        preparingTrackId = null;
        if (prepareAbort === prepCtrl) prepareAbort = null;
        if (res && res.token) {
          prepared = { trackId: targetId, token: String(res.token), preparedAt: Date.now() };
        }
      })
      .catch(() => {
        if (run === loadSeq && preparingTrackId === targetId) {
          preparingTrackId = null;
        }
        if (prepareAbort === prepCtrl) prepareAbort = null;
      });
  }

  function applyInitialSeek(item, run, overrideSec = null) {
    clearPendingSeek();
    if (run !== loadSeq || !item) return;
    const raw = overrideSec !== null && overrideSec !== undefined ? overrideSec : item.startTimeSec;
    if (raw === undefined || raw === null || raw === "") return;
    const target = Number(raw);
    if (!Number.isFinite(target) || target < 0) return;

    const doSeek = () => {
      if (disposed || run !== loadSeq) return;
      const dur = itemDurationSec(item);
      const clamped = dur > 0 ? Math.min(target, dur) : target;
      audio.currentTime = clamped;
      lastTimeSec = clamped;
      lastProgressSaveSec = clamped;
    };

    if (typeof audio.readyState !== "number" || audio.readyState >= 1) {
      doSeek();
      return;
    }
    const onMeta = () => {
      clearPendingSeek();
      doSeek();
    };
    audio.addEventListener("loadedmetadata", onMeta);
    pendingSeekCleanup = () => {
      audio.removeEventListener("loadedmetadata", onMeta);
    };
  }

  function startAudioPlay(run) {
    let playResult;
    try {
      playResult = audio.play();
    } catch {
      if (run === loadSeq && wantPlay) {
        status = "paused";
        updateMediaSessionPlaybackState();
        emitError("autoplay_blocked");
        emit("state", getState());
      }
      return Promise.resolve();
    }
    return Promise.resolve(playResult).then(
      () => {
        if (disposed || run !== loadSeq || !wantPlay) return;
        playbackStarted = true;
        consecutiveErrors = 0;
        updateMediaSessionPlaybackState();
        updateMediaSessionPosition();
      },
      () => {
        if (disposed || run !== loadSeq || !wantPlay) return;
        status = "paused";
        updateMediaSessionPlaybackState();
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
      currentListenId = makeListenId();
      historyRecorded = false;
      historyRecordingInFlight = false;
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

  function onAudioPlay() {
    if (disposed || !loadedSource || !currentItem()) return;
    if (status !== "playing") {
      status = "playing";
      wantPlay = true;
      updateMediaSessionPlaybackState();
      updateMediaSessionPosition();
      emit("state", getState());
    }
  }

  function onAudioPause() {
    if (disposed || !loadedSource || !currentItem()) return;
    if (status === "playing") {
      status = "paused";
      wantPlay = false;
      updateMediaSessionPlaybackState();
      emit("state", getState());
    }
  }

  function onAudioWaiting() {
    if (disposed || !loadedSource || !currentItem()) return;
    if (status === "playing") {
      status = "loading";
      updateMediaSessionPlaybackState();
      emit("state", getState());
    }
  }

  function onAudioPlaying() {
    if (disposed || !loadedSource || !currentItem()) return;
    consecutiveErrors = 0;
    if (status !== "playing") {
      status = "playing";
      wantPlay = true;
      updateMediaSessionPlaybackState();
      updateMediaSessionPosition();
      emit("state", getState());
    }
  }

  function onAudioError() {
    const item = currentItem();
    if (!item || (status === "idle" && !loadedSource)) return;
    const code = audio.error ? Number(audio.error.code || 0) : 0;
    const resumeSec = Math.max(0, Number(audio.currentTime) || lastTimeSec || 0);
    const run = loadSeq;
    loadedSource = false;

    if (item.kind === "track" && code === MEDIA_ERR_DECODE && currentToken) {
      if (api && typeof api.reportPlaybackFailed === "function") {
        Promise.resolve(api.reportPlaybackFailed(currentToken)).catch(() => null);
      }
    } else if (code === MEDIA_ERR_NETWORK && !recoveryUsedForLoad) {
      recoveryUsedForLoad = true;
      if (
        (item.kind === "track" || item.kind === "chapter") &&
        !cookieRetryUsed &&
        api &&
        typeof api.ensureMediaCookie === "function"
      ) {
        cookieRetryUsed = true;
        Promise.resolve(api.ensureMediaCookie(true, { skipRefresh: true }))
          .then(() => {
            if (disposed || run !== loadSeq || !wantPlay || status !== "error") return;
            return playAt(index, { resumeSec, isRecovery: true });
          })
          .catch(() => null);
      } else if (item.kind === "episode" && wantPlay) {
        Promise.resolve().then(() => {
          if (disposed || run !== loadSeq || !wantPlay || status !== "error") return;
          return playAt(index, { resumeSec, isRecovery: true });
        });
      }
    }

    status = "error";
    updateMediaSessionPlaybackState();
    emitError(code);
    emit("state", getState());

    const isUnrecoverableSourceErr =
      code === MEDIA_ERR_DECODE || code === 4;
    if (
      isUnrecoverableSourceErr &&
      wantPlay &&
      consecutiveErrors < MAX_CONSECUTIVE_ERRORS
    ) {
      const nextIdx = pickNextIndex();
      if (nextIdx >= 0 && nextIdx !== index) {
        consecutiveErrors += 1;
        Promise.resolve().then(() => {
          if (disposed || run !== loadSeq || status !== "error") return;
          return playAt(nextIdx);
        });
      }
    }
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
  audio.addEventListener("play", onAudioPlay);
  audio.addEventListener("pause", onAudioPause);
  audio.addEventListener("waiting", onAudioWaiting);
  audio.addEventListener("stalled", onAudioWaiting);
  audio.addEventListener("playing", onAudioPlaying);
  audio.addEventListener("ended", onEnded);
  audio.addEventListener("error", onAudioError);
  if (hostWindow && typeof hostWindow.addEventListener === "function") {
    hostWindow.addEventListener("pagehide", onPageHide);
  }
  registerMediaSessionHandlers();

  function clearAudioElement() {
    clearPendingSeek();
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
    currentListenId = null;
    loadedSource = false;
    playbackStarted = false;
    wantPlay = false;
    historyRecorded = false;
    historyRecordingInFlight = false;
    listenedSec = 0;
    lastTimeSec = 0;
    lastProgressSaveSec = 0;
    lastSavedProgressSec = null;
    cookieRetryUsed = false;
    recoveryUsedForLoad = false;
    consecutiveErrors = 0;
    shuffleBag = [];
    playHistory = [];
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

  function clearUpcoming() {
    const cur = currentItem();
    if (!cur) {
      clearQueue();
      return;
    }
    clearPrepared();
    queue = [cur];
    index = 0;
    shuffleBag = [];
    playHistory = [];
    emit("queue", getState());
    emit("state", getState());
  }

  async function ensureCookieSafe() {
    if (!api || typeof api.ensureMediaCookie !== "function") return;
    await api.ensureMediaCookie();
  }

  async function playAt(nextIndex, { resumeSec = null, fromHistory = false, isRecovery = false } = {}) {
    if (disposed || nextIndex < 0 || nextIndex >= queue.length) return;
    const prevItem = currentItem();
    const prevIndex = index;
    if (
      !isRecovery &&
      loadedSource &&
      prevItem &&
      (prevItem.kind === "episode" || prevItem.kind === "chapter")
    ) {
      const prevPos = Math.max(0, Number(audio.currentTime) || 0);
      if (!(audio.paused && lastSavedProgressSec === prevPos)) {
        lastProgressSaveSec = prevPos;
        lastSavedProgressSec = prevPos;
        saveItemProgress(prevItem, prevPos, false);
      }
    }
    if (!fromHistory && !isRecovery && prevIndex >= 0 && prevIndex !== nextIndex) {
      playHistory.push(prevIndex);
      if (playHistory.length > 200) playHistory.shift();
    }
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
    if (!isRecovery) {
      currentListenId = makeListenId();
      historyRecorded = false;
      historyRecordingInFlight = false;
      listenedSec = 0;
      lastTimeSec = 0;
      lastProgressSaveSec = 0;
      lastSavedProgressSec = null;
      cookieRetryUsed = false;
      recoveryUsedForLoad = false;
    } else {
      recoveryUsedForLoad = true;
    }
    lastError = null;
    status = "loading";

    const item = currentItem();
    registerMediaSessionHandlers();
    updateMediaSessionMetadata(item);
    updateMediaSessionPlaybackState();
    emit("state", getState());

    if (!item || run !== loadSeq) return;

    try {
      if (item.kind === "episode") {
        if (!isValidHttpsUrl(item.audioUrl)) {
          if (run !== loadSeq) return;
          clearAudioElement();
          status = "error";
          updateMediaSessionPlaybackState();
          emitError("insecure_audio_url");
          emit("state", getState());
          return;
        }
        if (run !== loadSeq) return;
        audio.src = item.audioUrl.trim();
        audio.playbackRate = effectiveRateFor(item);
        loadedSource = true;
        applyInitialSeek(item, run, resumeSec);
        if (!wantPlay) {
          status = "paused";
          updateMediaSessionPlaybackState();
          emit("state", getState());
          return;
        }
        status = "playing";
        updateMediaSessionPlaybackState();
        emit("state", getState());
        await startAudioPlay(run);
        return;
      }

      if (item.kind === "chapter") {
        await ensureCookieSafe();
        if (run !== loadSeq) return;
        const res = await api.playBookPart(item.bookId, item.part, {
          signal: controller.signal,
        });
        if (run !== loadSeq) return;
        if (!res || !res.token) {
          status = "error";
          updateMediaSessionPlaybackState();
          emitError("playback_unavailable");
          emit("state", getState());
          return;
        }
        currentToken = String(res.token);
        audio.src = `${STREAM_PREFIX}${encodeURIComponent(currentToken)}`;
        audio.playbackRate = effectiveRateFor(item);
        loadedSource = true;
        applyInitialSeek(item, run, resumeSec);
        if (!wantPlay) {
          status = "paused";
          updateMediaSessionPlaybackState();
          emit("state", getState());
          return;
        }
        status = "playing";
        updateMediaSessionPlaybackState();
        emit("state", getState());
        await startAudioPlay(run);
        return;
      }

      // Default kind: "track"
      await ensureCookieSafe();
      if (run !== loadSeq) return;

      let token = null;
      const preparedFresh =
        prepared &&
        prepared.trackId === item.id &&
        prepared.token &&
        Date.now() - Number(prepared.preparedAt || 0) <= PREPARED_TTL_MS;
      if (!isRecovery && preparedFresh) {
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
          updateMediaSessionPlaybackState();
          emitError("playback_unavailable");
          emit("state", getState());
          return;
        }
        token = String(res.token);
      }

      if (run !== loadSeq) return;
      currentToken = token;
      audio.src = `${STREAM_PREFIX}${encodeURIComponent(currentToken)}`;
      audio.playbackRate = effectiveRateFor(item);
      loadedSource = true;
      applyInitialSeek(item, run, resumeSec);
      if (!wantPlay) {
        status = "paused";
        updateMediaSessionPlaybackState();
        emit("state", getState());
        return;
      }
      status = "playing";
      updateMediaSessionPlaybackState();
      emit("state", getState());
      await startAudioPlay(run);
    } catch (err) {
      if (disposed || run !== loadSeq) return;
      if (err && err.name === "AbortError") return;
      loadedSource = false;
      status = "error";
      updateMediaSessionPlaybackState();
      const statusCode = err && typeof err.status === "number" ? err.status : 0;
      const code = (err && (err.code || err.status)) || "playback_error";
      emitError(code, statusCode ? { status: statusCode } : null);
      emit("state", getState());

      const isTransientAuthOrNet =
        statusCode === 401 ||
        statusCode === 403 ||
        statusCode === 429 ||
        statusCode === 503 ||
        statusCode === 0;
      if (
        !isTransientAuthOrNet &&
        wantPlay &&
        consecutiveErrors < MAX_CONSECUTIVE_ERRORS
      ) {
        const nextIdx = pickNextIndex();
        if (nextIdx >= 0 && nextIdx !== index) {
          consecutiveErrors += 1;
          Promise.resolve().then(() => {
            if (disposed || run !== loadSeq || status !== "error") return;
            return playAt(nextIdx);
          });
        }
      }
    } finally {
      if (pendingAbort === controller) {
        pendingAbort = null;
      }
    }
  }

  function playQueue(items, startIndex = 0) {
    clearPrepared();
    queue = Array.isArray(items) ? [...items] : [];
    playHistory = [];
    consecutiveErrors = 0;
    const idx = queue.length > 0 ? Math.max(0, Math.min(Number(startIndex) || 0, queue.length - 1)) : -1;
    if (shuffle) rebuildShuffleBag(idx);
    else shuffleBag = [];
    emit("queue", getState());
    if (queue.length > 0) {
      return playAt(idx, { fromHistory: true });
    }
    clearQueue();
    return Promise.resolve();
  }

  function enqueue(item) {
    if (!item) return;
    const wasEmpty = queue.length === 0;
    queue = [...queue, item];
    if (wasEmpty) {
      index = 0;
      status = "paused";
      updateMediaSessionMetadata(item);
      updateMediaSessionPlaybackState();
    } else if (shuffle) {
      shuffleBag.push(queue.length - 1);
      shuffleArrayInPlace(shuffleBag);
    }
    emit("queue", getState());
    if (wasEmpty) emit("state", getState());
  }

  function enqueueNext(item) {
    if (!item) return;
    if (queue.length === 0) {
      enqueue(item);
      return;
    }
    const insertAt = Math.max(0, index + 1);
    queue = [...queue.slice(0, insertAt), item, ...queue.slice(insertAt)];
    clearPrepared();
    if (shuffle) {
      shuffleBag = shuffleBag.map((i) => (i >= insertAt ? i + 1 : i));
      shuffleBag.push(insertAt);
    }
    playHistory = playHistory.map((i) => (i >= insertAt ? i + 1 : i));
    emit("queue", getState());
  }

  function removeAt(idx) {
    const pos = Number(idx);
    if (!Number.isInteger(pos) || pos < 0 || pos >= queue.length) return;
    clearPrepared();
    if (queue.length === 1) {
      clearQueue();
      return;
    }
    const removingCurrent = pos === index;
    queue = [...queue.slice(0, pos), ...queue.slice(pos + 1)];
    if (pos < index) {
      index -= 1;
    } else if (removingCurrent) {
      if (index >= queue.length) index = queue.length - 1;
    }
    playHistory = playHistory
      .filter((i) => i !== pos)
      .map((i) => (i > pos ? i - 1 : i));
    if (shuffle) rebuildShuffleBag(index);
    emit("queue", getState());
    if (removingCurrent) {
      if (wantPlay) {
        playAt(index, { fromHistory: true });
      } else {
        loadedSource = false;
        clearAudioElement();
        status = "paused";
        updateMediaSessionMetadata(currentItem());
        updateMediaSessionPlaybackState();
        emit("state", getState());
      }
    } else {
      emit("state", getState());
    }
  }

  function moveItem(fromIdx, toIdx) {
    const from = Number(fromIdx);
    const to = Number(toIdx);
    if (
      !Number.isInteger(from) ||
      !Number.isInteger(to) ||
      from < 0 ||
      to < 0 ||
      from >= queue.length ||
      to >= queue.length ||
      from === to
    ) {
      return;
    }
    const nextQueue = [...queue];
    const [moved] = nextQueue.splice(from, 1);
    nextQueue.splice(to, 0, moved);
    queue = nextQueue;
    if (index === from) {
      index = to;
    } else if (from < index && to >= index) {
      index -= 1;
    } else if (from > index && to <= index) {
      index += 1;
    }
    clearPrepared();
    if (shuffle) rebuildShuffleBag(index);
    emit("queue", getState());
    emit("state", getState());
  }

  function togglePlay() {
    if (status === "loading" && wantPlay) {
      return pause();
    }
    if (audio.paused || status === "error") {
      const item = currentItem();
      if (!item) return Promise.resolve();
      wantPlay = true;
      if (!loadedSource || status === "error") {
        const resumeSec = status === "error" && lastTimeSec > 0 ? lastTimeSec : null;
        return playAt(index, { resumeSec, fromHistory: true });
      }
      const run = loadSeq;
      status = "playing";
      updateMediaSessionPlaybackState();
      emit("state", getState());
      return startAudioPlay(run);
    }
    return pause();
  }

  function pause() {
    wantPlay = false;
    if (status === "loading") {
      abortPending();
    }
    audio.pause();
    const item = currentItem();
    if (loadedSource && item && (item.kind === "episode" || item.kind === "chapter")) {
      const cur = Math.max(0, Number(audio.currentTime) || 0);
      lastProgressSaveSec = cur;
      lastSavedProgressSec = cur;
      saveItemProgress(item, cur, false);
    }
    status = item ? "paused" : "idle";
    updateMediaSessionPlaybackState();
    emit("state", getState());
    return Promise.resolve();
  }

  function next() {
    const nextIdx = pickNextIndex();
    if (nextIdx < 0) {
      const cur = currentItem();
      if (
        (cur && shouldSkipItem(cur)) ||
        (queue.length > 0 && queue.every((it) => shouldSkipItem(it)))
      ) {
        wantPlay = false;
        if (status === "loading") abortPending();
        audio.pause();
        status = cur ? "paused" : "idle";
        updateMediaSessionPlaybackState();
        emit("state", getState());
      }
      return Promise.resolve();
    }
    return playAt(nextIdx);
  }

  function prev() {
    if (queue.length === 0) return Promise.resolve();
    const curPos = Number(audio.currentTime) || 0;
    if (curPos > PREV_RESTART_SEC) {
      seek(0);
      return Promise.resolve();
    }
    if (shuffle && playHistory.length > 0) {
      while (playHistory.length > 0) {
        const histIdx = playHistory.pop();
        if (histIdx >= 0 && histIdx < queue.length && histIdx !== index) {
          return playAt(histIdx, { fromHistory: true });
        }
      }
    }
    if (index > 0) return playAt(index - 1, { fromHistory: true });
    if (repeat === "all") return playAt(queue.length - 1, { fromHistory: true });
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
    updateMediaSessionPosition();
    emit("time", getState());
  }

  function skipBy(deltaSeconds) {
    seek((Number(audio.currentTime) || 0) + (Number(deltaSeconds) || 0));
  }

  function setVolume(v) {
    volume = clamp(v, 0, 1, volume);
    audio.volume = volume;
    if (volume > 0 && muted) {
      muted = false;
      audio.muted = false;
    }
    emit("state", getState());
  }

  function toggleMute() {
    muted = !muted;
    audio.muted = muted;
    emit("state", getState());
  }

  function setRate(nextRate) {
    mediaRate = clamp(nextRate, 0.5, 2.0, 1);
    audio.playbackRate = effectiveRateFor(currentItem());
    updateMediaSessionPosition();
    emit("state", getState());
  }

  function toggleShuffle() {
    shuffle = !shuffle;
    clearPrepared();
    if (shuffle) rebuildShuffleBag(index);
    else shuffleBag = [];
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
    clearPendingSeek();
    audio.removeEventListener("timeupdate", onTimeUpdate);
    audio.removeEventListener("seeked", onSeeked);
    audio.removeEventListener("durationchange", onDurationChange);
    audio.removeEventListener("loadedmetadata", onDurationChange);
    audio.removeEventListener("play", onAudioPlay);
    audio.removeEventListener("pause", onAudioPause);
    audio.removeEventListener("waiting", onAudioWaiting);
    audio.removeEventListener("stalled", onAudioWaiting);
    audio.removeEventListener("playing", onAudioPlaying);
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
    enqueueNext,
    removeAt,
    moveItem,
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
    clearUpcoming,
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
