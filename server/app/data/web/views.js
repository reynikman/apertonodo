/**
 * Hash-aware SPA router and persistent player chrome (bar, queue/lyrics drawer, error alerts).
 */

import { cancelPendingCovers, clear, coverImg, coverWithGlow, el, fmtTime } from "./dom.js";
import { t as defaultT } from "./i18n.js";
import { createIcon } from "./icons.js";
import { openAddToPlaylistDialog } from "./library.js";

const PUBLIC_ROUTES = new Set([
  "home",
  "browse",
  "search",
  "library",
  "podcasts",
  "books",
  "settings",
  "artist",
  "album",
]);

const SPEED_OPTIONS = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
const SLEEP_OPTIONS = [0, 15, 30, 45, 60];

function translate(ctx, key, vars = null) {
  if (ctx && typeof ctx.t === "function") return ctx.t(key, vars);
  return defaultT(key, vars);
}

export function parseHashRoute(rawHash) {
  const cleaned = String(rawHash || "").replace(/^#\/?/, "");
  if (!cleaned) return { route: "home", params: {} };
  const qIndex = cleaned.indexOf("?");
  const routePart = (qIndex >= 0 ? cleaned.slice(0, qIndex) : cleaned).trim().toLowerCase();
  const queryPart = qIndex >= 0 ? cleaned.slice(qIndex + 1) : "";
  const params = {};
  if (queryPart) {
    const sp = new URLSearchParams(queryPart);
    for (const [k, v] of sp.entries()) params[k] = v;
  }
  const route = PUBLIC_ROUTES.has(routePart) ? routePart : "home";
  return { route, params };
}

export function buildHashRoute(route, params = {}) {
  const safeRoute = PUBLIC_ROUTES.has(route) ? route : "home";
  const sp = new URLSearchParams();
  if (params && typeof params === "object") {
    for (const [k, v] of Object.entries(params)) {
      if (v !== null && v !== undefined && v !== "") {
        sp.set(k, String(v));
      }
    }
  }
  const qs = sp.toString();
  return qs ? `#/${safeRoute}?${qs}` : `#/${safeRoute}`;
}

function isRouterAuthed(ctx) {
  if (!ctx) return true;
  if (typeof ctx.isAuthenticated === "function") return Boolean(ctx.isAuthenticated());
  if (ctx.api && typeof ctx.api.isAuthenticated === "function") return Boolean(ctx.api.isAuthenticated());
  return true;
}

export function createRouter(routes, outletEl, ctx) {
  let activeRoute = null;
  let activeParams = {};
  let activeView = null;
  let lastHash = null;
  const hostWindow = typeof window !== "undefined" ? window : null;

  function unmount() {
    cancelPendingCovers(outletEl);
    if (activeView && typeof activeView.dispose === "function") {
      activeView.dispose();
    }
    activeView = null;
    clear(outletEl);
  }

  function syncHash(route, params) {
    if (!hostWindow || !hostWindow.location || route === "auth") return;
    const nextHash = buildHashRoute(route, params);
    lastHash = nextHash;
    if (hostWindow.location.hash !== nextHash) {
      hostWindow.location.hash = nextHash;
    }
  }

  function navigate(route, params = {}, opts = {}) {
    const resolved = routes[route] ? route : (routes.home ? "home" : Object.keys(routes)[0]);
    const handler = resolved ? routes[resolved] : null;
    if (!handler) return;
    unmount();
    activeRoute = resolved;
    activeParams = params && typeof params === "object" ? { ...params } : {};
    if (!opts.skipHash) {
      syncHash(activeRoute, activeParams);
    } else if (hostWindow && hostWindow.location) {
      lastHash = hostWindow.location.hash;
    }
    if (ctx && typeof ctx.onRouteChange === "function") {
      ctx.onRouteChange(activeRoute, activeParams);
    }
    const mounted = handler(outletEl, ctx, activeParams);
    activeView = mounted || null;
  }

  function onHashChange() {
    if (!hostWindow || !hostWindow.location) return;
    const curHash = hostWindow.location.hash;
    if (curHash === lastHash) return;
    lastHash = curHash;
    if (!isRouterAuthed(ctx)) {
      navigate("auth", {}, { skipHash: true });
      return;
    }
    const parsed = parseHashRoute(curHash);
    navigate(parsed.route, parsed.params, { skipHash: true });
  }

  if (hostWindow && typeof hostWindow.addEventListener === "function") {
    hostWindow.addEventListener("hashchange", onHashChange);
  }

  return {
    navigate,
    current: () => ({ route: activeRoute, params: { ...activeParams } }),
    dispose: () => {
      if (hostWindow && typeof hostWindow.removeEventListener === "function") {
        hostWindow.removeEventListener("hashchange", onHashChange);
      }
      unmount();
    },
  };
}

function mapPlayerErrorSpec(err) {
  if (!err) return { key: "playerError" };
  const code = err.code;
  const status = typeof err.status === "number" ? err.status : Number(code);
  const codeStr = typeof code === "string" ? code.toLowerCase() : "";
  if (codeStr === "insecure_audio_url") return { key: "errorInsecurePodcast" };
  if (codeStr === "autoplay_blocked") return { key: "playerError" };
  if (code === 2 || codeStr === "network_error" || codeStr === "network") {
    return { key: "errorNetwork" };
  }
  if (code === 3 || codeStr === "decode_error") return { key: "playerDecodeError" };
  if (status === 401 || codeStr === "unauthorized") return { key: "errorUnauthorized" };
  if (status === 403 || codeStr === "forbidden") return { key: "errorForbidden" };
  if (status === 404 || codeStr === "not_found") return { key: "errorNotFound" };
  if (status === 429 || codeStr === "rate_limited") return { key: "errorRateLimited" };
  if (status === 503 || codeStr === "service_unavailable" || codeStr === "unavailable") {
    return { key: "errorServiceUnavailable" };
  }
  return { key: "playerError" };
}

function parseLyricTimeSec(entry) {
  if (!entry || typeof entry !== "object") return null;
  if (Number.isFinite(Number(entry.time_ms))) return Number(entry.time_ms) / 1000;
  if (Number.isFinite(Number(entry.start_ms))) return Number(entry.start_ms) / 1000;
  if (Number.isFinite(Number(entry.ms))) return Number(entry.ms) / 1000;
  if (Number.isFinite(Number(entry.time))) return Number(entry.time);
  if (Number.isFinite(Number(entry.start))) return Number(entry.start);
  return null;
}

function repeatLabelKey(mode) {
  if (mode === "all") return "playerRepeatAll";
  if (mode === "one") return "playerRepeatOne";
  return "playerRepeatOff";
}

function isAuthed(api) {
  if (!api) return false;
  if (typeof api.isAuthenticated === "function") return Boolean(api.isAuthenticated());
  return true;
}

function isChromeAuthed(ctx) {
  if (ctx && typeof ctx.isAuthenticated === "function") return Boolean(ctx.isAuthenticated());
  return isAuthed(ctx && ctx.api ? ctx.api : null);
}

export function mountPlayerChrome(barEl, drawerEl, ctx) {
  const player = ctx && ctx.player ? ctx.player : null;
  const api = ctx && ctx.api ? ctx.api : null;
  const toastEl =
    (ctx && ctx.toastEl) ||
    (typeof document !== "undefined" && typeof document.getElementById === "function"
      ? document.getElementById("toast")
      : null);

  let drawerTab = "queue";
  let lastTrackId = null;
  let favState = false;
  let favLoaded = false;
  let favPending = false;
  let favReqSeq = 0;
  let lyricsTrackId = null;
  let lyricsData = null;
  let lyricsLoading = false;
  let lyricsError = false;
  let lyricsReqSeq = 0;
  let lastCoverKey = null;
  let barRefs = null;
  let nowFavBtnRef = null;
  let seekInputEl = null;
  let isSeeking = false;
  let timeTextEl = null;
  let volumeInputEl = null;
  let statusBadgeEl = null;
  let alertSpec = null;
  let toastTimer = null;
  let lastDrawerSig = null;
  let syncedLyricRows = [];
  let activeLyricIndex = -1;
  let openDialog = null;
  let sleepMinutes = 0;
  let sleepTimerId = null;
  let mobileExpanded = false;
  let disposed = false;

  function clearSleepTimer() {
    if (sleepTimerId !== null) {
      clearTimeout(sleepTimerId);
      sleepTimerId = null;
    }
    sleepMinutes = 0;
  }

  function setSleepTimer(minutes) {
    clearSleepTimer();
    const mins = Number(minutes) || 0;
    if (mins <= 0) return;
    sleepMinutes = mins;
    sleepTimerId = setTimeout(() => {
      sleepTimerId = null;
      sleepMinutes = 0;
      if (player && typeof player.pause === "function") player.pause();
      if (!disposed) renderBar(player ? player.getState() : null);
    }, mins * 60 * 1000);
    if (sleepTimerId && typeof sleepTimerId.unref === "function") {
      sleepTimerId.unref();
    }
  }

  function renderAlertText() {
    if (!toastEl || !alertSpec) return;
    const text = alertSpec.key
      ? translate(ctx, alertSpec.key, alertSpec.vars)
      : alertSpec.message;
    if (alertSpec.onAction && alertSpec.actionLabel) {
      clear(toastEl);
      toastEl.append(
        el("span", { text }),
        el(
          "button",
          {
            type: "button",
            class: "toast-action-btn",
            dataset: { action: "toast-undo" },
            onClick: () => {
              const fn = alertSpec && alertSpec.onAction;
              clearAlert();
              if (typeof fn === "function") fn();
            },
          },
          alertSpec.actionLabel,
        ),
      );
      return;
    }
    toastEl.textContent = text;
  }

  function showAlertSpec(spec, { isError = true, durationMs = 6000 } = {}) {
    if (!toastEl || !spec) return;
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    alertSpec = spec;
    toastEl.setAttribute("role", isError ? "alert" : "status");
    toastEl.setAttribute("aria-live", isError ? "assertive" : "polite");
    toastEl.className = isError ? "toast toast-error" : "toast";
    renderAlertText();
    toastEl.hidden = false;
    toastTimer = setTimeout(() => {
      if (toastEl) toastEl.hidden = true;
      alertSpec = null;
      toastTimer = null;
    }, durationMs);
  }

  function showAlert(message) {
    if (!message) return;
    showAlertSpec({ key: null, vars: null, message: String(message) }, { isError: true });
  }

  function showAlertKey(key, vars = null) {
    if (!key) return;
    showAlertSpec({ key, vars, message: null }, { isError: true });
  }

  function showNotice(message, { actionLabel = null, onAction = null, durationMs = 4000 } = {}) {
    if (!message) return;
    showAlertSpec(
      { key: null, vars: null, message: String(message), actionLabel, onAction },
      { isError: false, durationMs },
    );
  }

  function showNoticeKey(key, vars = null, opts = {}) {
    if (!key) return;
    showAlertSpec(
      {
        key,
        vars,
        message: null,
        actionLabel: opts.actionLabel || null,
        onAction: opts.onAction || null,
      },
      { isError: false, durationMs: opts.durationMs || 4000 },
    );
  }

  function clearAlert() {
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    alertSpec = null;
    if (toastEl) {
      toastEl.textContent = "";
      toastEl.hidden = true;
    }
  }

  let lastOpenerEl = null;

  function setButtonIcon(btn, iconName, cls = "ui-icon") {
    if (!btn) return;
    if (btn.dataset && btn.dataset.iconName === iconName) return;
    clear(btn);
    btn.append(createIcon(iconName, { className: cls }));
    if (btn.dataset) btn.dataset.iconName = iconName;
  }

  function setDrawerOpen(open, { restoreFocus = false, silent = false } = {}) {
    if (!drawerEl) return;
    drawerEl.hidden = !open;
    const toggles = barEl.querySelectorAll ? barEl.querySelectorAll("[aria-controls]") : [];
    for (const node of toggles) {
      node.setAttribute("aria-expanded", String(Boolean(open)));
    }
    if (!open && barEl.querySelector) {
      const firstToggle = barEl.querySelector("[aria-controls]");
      if (firstToggle) firstToggle.setAttribute("aria-expanded", "false");
    }
    if (!silent && ctx && typeof ctx.onDrawerToggle === "function") {
      ctx.onDrawerToggle(Boolean(open));
    }
    if (!open && restoreFocus && lastOpenerEl && typeof lastOpenerEl.focus === "function") {
      lastOpenerEl.focus();
      lastOpenerEl = null;
    }
  }

  function syncNowFavButton(state) {
    if (!nowFavBtnRef) return;
    const item = state && state.item ? state.item : null;
    const isTrack = Boolean(item && item.kind === "track");
    const favReady = isTrack && favLoaded && !favPending;
    nowFavBtnRef.className = favState ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    nowFavBtnRef.disabled = !favReady;
    const label = translate(ctx, favState ? "libraryRemoveFavorite" : "libraryAddFavorite");
    nowFavBtnRef.setAttribute("aria-label", label);
    nowFavBtnRef.setAttribute("title", label);
    nowFavBtnRef.setAttribute("aria-pressed", String(favState));
    if (isTrack && (!favLoaded || favPending)) {
      nowFavBtnRef.setAttribute("aria-busy", "true");
    } else {
      nowFavBtnRef.removeAttribute("aria-busy");
    }
    setButtonIcon(nowFavBtnRef, favState ? "heartFilled" : "heart", "ui-icon");
  }

  function syncFavoriteForItem(item) {
    const isTrack = Boolean(item && item.kind === "track" && item.id);
    const nextId = isTrack ? String(item.id) : null;
    if (nextId === lastTrackId) return;
    lastTrackId = nextId;
    favState = false;
    favLoaded = false;
    favPending = false;
    favReqSeq += 1;
    const seq = favReqSeq;
    if (!isTrack || !api || typeof api.favoritesContains !== "function" || !isChromeAuthed(ctx)) {
      syncNowFavButton(player ? player.getState() : null);
      return;
    }
    Promise.resolve(api.favoritesContains([nextId]))
      .then((res) => {
        if (disposed || seq !== favReqSeq) return;
        const list =
          res && Array.isArray(res.track_ids)
            ? res.track_ids
            : res && Array.isArray(res.favorites)
              ? res.favorites
              : [];
        favState = list.map(String).includes(nextId);
        favLoaded = true;
        favPending = false;
        const curState = player ? player.getState() : null;
        renderBar(curState);
        syncNowFavButton(curState);
      })
      .catch(() => {
        if (disposed || seq !== favReqSeq) return;
        favLoaded = false;
        favPending = false;
        const curState = player ? player.getState() : null;
        renderBar(curState);
        syncNowFavButton(curState);
      });
  }

  function loadLyricsIfNeeded(force = false) {
    const state = player ? player.getState() : null;
    const item = state && state.item ? state.item : null;
    const isTrack = Boolean(item && item.kind === "track" && item.id);
    if (!isTrack || !player || typeof player.getLyricsForCurrent !== "function" || !isChromeAuthed(ctx)) {
      lyricsReqSeq += 1;
      lyricsTrackId = null;
      lyricsData = null;
      lyricsLoading = false;
      lyricsError = false;
      return;
    }
    const id = String(item.id);
    if (!force && lyricsTrackId === id && (lyricsData !== null || lyricsLoading || lyricsError)) {
      return;
    }
    lyricsTrackId = id;
    lyricsData = null;
    lyricsLoading = true;
    lyricsError = false;
    lyricsReqSeq += 1;
    const seq = lyricsReqSeq;
    Promise.resolve(player.getLyricsForCurrent())
      .then((res) => {
        if (disposed || seq !== lyricsReqSeq) return;
        lyricsLoading = false;
        lyricsData = res || null;
        if (drawerEl && !drawerEl.hidden && (drawerTab === "lyrics" || drawerTab === "now")) {
          renderDrawer(player ? player.getState() : null);
        }
      })
      .catch(() => {
        if (disposed || seq !== lyricsReqSeq) return;
        lyricsLoading = false;
        lyricsError = true;
        if (drawerEl && !drawerEl.hidden && (drawerTab === "lyrics" || drawerTab === "now")) {
          renderDrawer(player ? player.getState() : null);
        }
      });
  }

  function openDrawerTab(tab, openerEl = null) {
    const isSameOpen = drawerEl && !drawerEl.hidden && drawerTab === tab;
    if (isSameOpen) {
      setDrawerOpen(false, { restoreFocus: Boolean(openerEl) });
      renderBar(player ? player.getState() : null);
      return;
    }
    if (openerEl) lastOpenerEl = openerEl;
    drawerTab = tab;
    setDrawerOpen(true);
    if (tab === "lyrics" || tab === "now") {
      loadLyricsIfNeeded();
    }
    renderBar(player ? player.getState() : null);
    renderDrawer(player ? player.getState() : null);
  }

  async function toggleFavorite() {
    const state = player ? player.getState() : null;
    const item = state && state.item ? state.item : null;
    if (!item || item.kind !== "track" || !item.id || !api || !isChromeAuthed(ctx)) return;
    if (!favLoaded || favPending) return;
    const id = String(item.id);
    if (lastTrackId !== id) return;
    const seq = favReqSeq;
    const prev = favState;
    favState = !prev;
    favPending = true;
    renderBar(state);
    syncNowFavButton(state);
    try {
      if (favState && typeof api.addFavorite === "function") {
        await api.addFavorite(id);
      } else if (!favState && typeof api.removeFavorite === "function") {
        await api.removeFavorite(id);
      }
    } catch {
      if (disposed || seq !== favReqSeq) return;
      if (lastTrackId === id) {
        favState = prev;
      }
      showAlertKey("errorNetwork");
    } finally {
      if (!disposed && seq === favReqSeq) {
        favPending = false;
        const curState = player ? player.getState() : null;
        renderBar(curState);
        syncNowFavButton(curState);
      }
    }
  }

  function syncSyncedLyricsHighlight(currentTime) {
    if (!syncedLyricRows.length) return;
    let nextActive = -1;
    for (let i = 0; i < syncedLyricRows.length; i += 1) {
      if (syncedLyricRows[i].timeSec <= currentTime + 0.15) {
        nextActive = i;
      } else {
        break;
      }
    }
    if (nextActive === activeLyricIndex) return;
    if (activeLyricIndex >= 0 && syncedLyricRows[activeLyricIndex]) {
      syncedLyricRows[activeLyricIndex].node.className = "lyrics-line";
    }
    activeLyricIndex = nextActive;
    if (activeLyricIndex >= 0 && syncedLyricRows[activeLyricIndex]) {
      const node = syncedLyricRows[activeLyricIndex].node;
      node.className = "lyrics-line is-active";
      if (typeof node.scrollIntoView === "function") {
        try {
          node.scrollIntoView({ block: "nearest", behavior: "smooth" });
        } catch {
          // Ignore scrollIntoView options errors in headless environments.
        }
      }
    }
  }

  function updateTime(state) {
    const duration = Number(state && state.duration ? state.duration : 0);
    const currentTime = Number(state && state.currentTime ? state.currentTime : 0);
    if (!seekInputEl || !timeTextEl) {
      renderBar(state);
      return;
    }
    const maxVal = duration > 0 ? String(Math.floor(duration)) : "0";
    const curVal = String(Math.floor(Math.max(0, currentTime)));
    seekInputEl.setAttribute("max", maxVal);
    seekInputEl.max = maxVal;
    seekInputEl.disabled = !(state && state.item && duration > 0);
    if (!isSeeking) {
      seekInputEl.value = curVal;
      timeTextEl.textContent = `${fmtTime(currentTime)} / ${fmtTime(duration)}`;
    }
    if (drawerEl && !drawerEl.hidden && drawerTab === "lyrics") {
      syncSyncedLyricsHighlight(currentTime);
    }
  }

  function ensureBar() {
    if (barRefs) return barRefs;
    clear(barEl);

    const coverSlot = el("div", { class: "player-cover-slot" });
    const titleEl = el("div", { class: "track-title player-title" });
    const subtitleEl = el("div", { class: "track-artist player-subtitle" });
    statusBadgeEl = el("span", { class: "badge player-status", hidden: true });

    const favBtn = el("button", {
      type: "button",
      class: "btn-icon btn-ghost",
      dataset: { action: "favorite" },
      onClick: toggleFavorite,
    });

    const shuffleBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost",
        dataset: { action: "shuffle" },
        onClick: () => player && player.toggleShuffle(),
      },
      createIcon("shuffle", { className: "ui-icon ui-icon-sm" }),
    );

    const prevBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost",
        dataset: { action: "prev" },
        onClick: () => player && player.prev(),
      },
      createIcon("prev", { className: "ui-icon" }),
    );

    const skipBackBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost player-skip-btn",
        dataset: { action: "skip-back-15" },
        hidden: true,
        onClick: () => player && player.skipBy(-15),
      },
      createIcon("rewind", { className: "ui-icon ui-icon-sm" }),
    );

    const skipFwdBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost player-skip-btn",
        dataset: { action: "skip-fwd-30" },
        hidden: true,
        onClick: () => player && player.skipBy(30),
      },
      createIcon("forward", { className: "ui-icon ui-icon-sm" }),
    );

    const toggleBtn = el("button", {
      type: "button",
      class: "btn-icon btn-primary player-play-btn",
      onClick: () => player && player.togglePlay(),
    });

    const nextBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost",
        dataset: { action: "next" },
        onClick: () => player && player.next(),
      },
      createIcon("next", { className: "ui-icon" }),
    );

    const repeatBtn = el("button", {
      type: "button",
      class: "btn-icon btn-ghost",
      dataset: { action: "repeat" },
      onClick: () => player && player.cycleRepeat(),
    });

    const commitSeek = (ev) => {
      if (!isSeeking) return;
      isSeeking = false;
      const val = ev && ev.target ? Number(ev.target.value) : Number(seekInputEl.value);
      if (player && Number.isFinite(val)) player.seek(val);
    };

    seekInputEl = el("input", {
      type: "range",
      class: "player-seek",
      min: "0",
      max: "0",
      step: "1",
      value: "0",
      onPointerdown: () => {
        isSeeking = true;
      },
      onMousedown: () => {
        isSeeking = true;
      },
      onTouchstart: () => {
        isSeeking = true;
      },
      onInput: (ev) => {
        const val = ev && ev.target ? Number(ev.target.value) : 0;
        if (!Number.isFinite(val)) return;
        if (isSeeking) {
          const st = player ? player.getState() : null;
          const dur = Number(st && st.duration ? st.duration : 0);
          if (timeTextEl) timeTextEl.textContent = `${fmtTime(val)} / ${fmtTime(dur)}`;
          return;
        }
        if (player) player.seek(val);
      },
      onChange: (ev) => {
        if (isSeeking) {
          commitSeek(ev);
          return;
        }
        const val = ev && ev.target ? Number(ev.target.value) : 0;
        if (player && Number.isFinite(val)) player.seek(val);
      },
      onPointerup: commitSeek,
      onMouseup: commitSeek,
      onTouchend: commitSeek,
    });

    timeTextEl = el("span", { class: "mono-time player-time" });

    const speedOptions = SPEED_OPTIONS.map((sp) => el("option", { value: String(sp) }));
    const speedSelectEl = el(
      "select",
      {
        class: "player-speed",
        onChange: (ev) => {
          const val = ev && ev.target ? Number(ev.target.value) : 1;
          if (player && Number.isFinite(val)) player.setRate(val);
        },
      },
      speedOptions,
    );

    const sleepOptions = SLEEP_OPTIONS.map((mins) => el("option", { value: String(mins) }));
    const sleepSelectEl = el(
      "select",
      {
        class: "player-sleep",
        dataset: { action: "sleep-timer" },
        onChange: (ev) => {
          const mins = ev && ev.target ? Number(ev.target.value) : 0;
          setSleepTimer(mins);
        },
      },
      sleepOptions,
    );

    const expandBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost player-expand-btn",
        dataset: { action: "toggle-mobile-expand" },
        "aria-expanded": "false",
        onClick: () => {
          mobileExpanded = !mobileExpanded;
          if (barEl && barEl.classList && typeof barEl.classList.toggle === "function") {
            barEl.classList.toggle("is-expanded", mobileExpanded);
          }
          expandBtn.setAttribute("aria-expanded", String(mobileExpanded));
        },
      },
      createIcon("chevronRight", { className: "ui-icon ui-icon-sm" }),
    );

    const muteBtn = el("button", {
      type: "button",
      class: "btn-icon btn-ghost",
      dataset: { action: "mute" },
      onClick: () => player && player.toggleMute(),
    });

    volumeInputEl = el("input", {
      type: "range",
      class: "player-volume",
      min: "0",
      max: "1",
      step: "0.05",
      value: "1",
      onInput: (ev) => {
        const val = ev && ev.target ? Number(ev.target.value) : 0;
        if (player && Number.isFinite(val)) player.setVolume(val);
      },
    });

    const nowBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost",
        dataset: { action: "drawer-now" },
        "aria-controls": drawerEl ? drawerEl.id || null : null,
        onClick: (ev) => openDrawerTab("now", ev ? ev.currentTarget : null),
      },
      createIcon("panelRight", { className: "ui-icon ui-icon-sm" }),
    );

    const lyricsBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost",
        dataset: { action: "drawer-lyrics" },
        "aria-controls": drawerEl ? drawerEl.id || null : null,
        onClick: (ev) => openDrawerTab("lyrics", ev ? ev.currentTarget : null),
      },
      createIcon("lyrics", { className: "ui-icon ui-icon-sm" }),
    );

    const queueBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost",
        dataset: { action: "drawer-queue" },
        "aria-controls": drawerEl ? drawerEl.id || null : null,
        onClick: (ev) => openDrawerTab("queue", ev ? ev.currentTarget : null),
      },
      createIcon("queue", { className: "ui-icon ui-icon-sm" }),
    );

    barEl.append(
      el(
        "div",
        { class: "player-now" },
        coverSlot,
        el("div", { class: "player-meta" }, titleEl, subtitleEl),
        statusBadgeEl,
        favBtn,
        expandBtn,
      ),
      el(
        "div",
        { class: "player-center" },
        el(
          "div",
          { class: "player-controls" },
          shuffleBtn,
          prevBtn,
          skipBackBtn,
          toggleBtn,
          skipFwdBtn,
          nextBtn,
          repeatBtn,
        ),
        el("div", { class: "player-progress-row" }, seekInputEl, timeTextEl),
      ),
      el(
        "div",
        { class: "player-extra" },
        speedSelectEl,
        sleepSelectEl,
        nowBtn,
        lyricsBtn,
        queueBtn,
        muteBtn,
        volumeInputEl,
      ),
    );

    barRefs = {
      coverSlot,
      titleEl,
      subtitleEl,
      favBtn,
      expandBtn,
      shuffleBtn,
      prevBtn,
      skipBackBtn,
      toggleBtn,
      skipFwdBtn,
      nextBtn,
      repeatBtn,
      speedSelectEl,
      speedOptions,
      sleepSelectEl,
      sleepOptions,
      muteBtn,
      nowBtn,
      lyricsBtn,
      queueBtn,
    };
    return barRefs;
  }

  function renderBar(state) {
    const refs = ensureBar();
    const item = state && state.item ? state.item : null;
    const status = state && state.status ? state.status : "idle";
    const isPlaying = status === "playing";
    const isLoading = status === "loading";
    const duration = Number(state && state.duration ? state.duration : 0);
    const currentTime = Number(state && state.currentTime ? state.currentTime : 0);
    const volume = state && typeof state.volume === "number" ? state.volume : 1;
    const muted = Boolean(state && state.muted);
    const rate = state && typeof state.rate === "number" ? state.rate : 1;
    const shuffle = Boolean(state && state.shuffle);
    const repeat = state && state.repeat ? state.repeat : "off";
    const isTrack = Boolean(item && item.kind === "track");
    const isLongForm = Boolean(item && (item.kind === "episode" || item.kind === "chapter"));

    syncFavoriteForItem(item);

    const coverUrl = item ? item.artworkUrl : null;
    const coverAlt = item ? item.title : translate(ctx, "appName");
    const coverKey = `${coverUrl || ""}\0${coverAlt || ""}`;
    if (coverKey !== lastCoverKey) {
      lastCoverKey = coverKey;
      clear(refs.coverSlot);
      refs.coverSlot.append(coverImg(coverUrl, coverAlt));
    }

    refs.titleEl.textContent = item ? item.title : translate(ctx, "playerNothing");
    refs.subtitleEl.textContent = item ? item.subtitle || "" : "";

    statusBadgeEl.hidden = !isLoading;
    statusBadgeEl.textContent = isLoading ? translate(ctx, "playerLoading") : "";

    const playLabel = translate(ctx, isPlaying ? "playerPause" : "playerPlay");
    refs.toggleBtn.setAttribute("aria-label", playLabel);
    refs.toggleBtn.setAttribute("title", playLabel);
    setButtonIcon(refs.toggleBtn, isPlaying ? "pause" : "play", "ui-icon");

    const prevLabel = translate(ctx, "playerPrev");
    refs.prevBtn.setAttribute("aria-label", prevLabel);
    refs.prevBtn.setAttribute("title", prevLabel);
    const nextLabel = translate(ctx, "playerNext");
    refs.nextBtn.setAttribute("aria-label", nextLabel);
    refs.nextBtn.setAttribute("title", nextLabel);

    const skipBackLabel = translate(ctx, "playerSkipBack");
    refs.skipBackBtn.hidden = !isLongForm;
    refs.skipBackBtn.setAttribute("aria-label", skipBackLabel);
    refs.skipBackBtn.setAttribute("title", skipBackLabel);

    const skipFwdLabel = translate(ctx, "playerSkipForward");
    refs.skipFwdBtn.hidden = !isLongForm;
    refs.skipFwdBtn.setAttribute("aria-label", skipFwdLabel);
    refs.skipFwdBtn.setAttribute("title", skipFwdLabel);

    const expandLabel = translate(ctx, "playerExpand");
    refs.expandBtn.setAttribute("aria-label", expandLabel);
    refs.expandBtn.setAttribute("title", expandLabel);
    refs.expandBtn.setAttribute("aria-expanded", String(mobileExpanded));

    const shuffleLabel = translate(ctx, shuffle ? "playerShuffleOn" : "playerShuffleOff");
    refs.shuffleBtn.className = shuffle ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.shuffleBtn.setAttribute("aria-label", shuffleLabel);
    refs.shuffleBtn.setAttribute("title", shuffleLabel);
    refs.shuffleBtn.setAttribute("aria-pressed", String(shuffle));

    const repeatLabel = translate(ctx, repeatLabelKey(repeat));
    refs.repeatBtn.className = repeat !== "off" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.repeatBtn.dataset.repeat = repeat;
    refs.repeatBtn.setAttribute("aria-label", repeatLabel);
    refs.repeatBtn.setAttribute("title", repeatLabel);
    refs.repeatBtn.setAttribute("aria-pressed", String(repeat !== "off"));
    setButtonIcon(refs.repeatBtn, repeat === "one" ? "repeatOne" : "repeat", "ui-icon ui-icon-sm");

    const favReady = isTrack && favLoaded && !favPending;
    const favLabel = translate(ctx, favState ? "libraryRemoveFavorite" : "libraryAddFavorite");
    refs.favBtn.className = favState ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.favBtn.disabled = !favReady;
    refs.favBtn.setAttribute("aria-label", favLabel);
    refs.favBtn.setAttribute("title", favLabel);
    refs.favBtn.setAttribute("aria-pressed", String(favState));
    if (isTrack && (!favLoaded || favPending)) {
      refs.favBtn.setAttribute("aria-busy", "true");
    } else {
      refs.favBtn.removeAttribute("aria-busy");
    }
    setButtonIcon(refs.favBtn, favState ? "heartFilled" : "heart", "ui-icon ui-icon-sm");

    const maxVal = duration > 0 ? String(Math.floor(duration)) : "0";
    const curVal = String(Math.floor(Math.max(0, currentTime)));
    seekInputEl.setAttribute("max", maxVal);
    seekInputEl.max = maxVal;
    if (!isSeeking) {
      seekInputEl.value = curVal;
      timeTextEl.textContent = `${fmtTime(currentTime)} / ${fmtTime(duration)}`;
    }
    seekInputEl.disabled = !(item && duration > 0);
    seekInputEl.setAttribute("aria-label", translate(ctx, "playerSeek"));

    const muteLabel = translate(ctx, muted ? "playerUnmute" : "playerMute");
    refs.muteBtn.className = muted ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.muteBtn.setAttribute("aria-label", muteLabel);
    refs.muteBtn.setAttribute("title", muteLabel);
    refs.muteBtn.setAttribute("aria-pressed", String(muted));
    setButtonIcon(refs.muteBtn, muted ? "volumeMute" : "volumeHigh", "ui-icon ui-icon-sm");

    volumeInputEl.value = String(muted ? 0 : volume);
    volumeInputEl.setAttribute("aria-label", translate(ctx, "playerVolume"));

    refs.speedSelectEl.disabled = !isLongForm;
    refs.speedSelectEl.setAttribute("aria-label", translate(ctx, "playerSpeed"));
    SPEED_OPTIONS.forEach((sp, idx) => {
      const opt = refs.speedOptions[idx];
      opt.textContent = translate(ctx, "playerSpeedValue", { speed: sp });
      opt.selected = Math.abs(rate - sp) < 0.01;
    });
    refs.speedSelectEl.value = String(rate);

    const sleepLabel = translate(ctx, "playerSleepTimer");
    refs.sleepSelectEl.setAttribute("aria-label", sleepLabel);
    refs.sleepSelectEl.setAttribute("title", sleepLabel);
    SLEEP_OPTIONS.forEach((mins, idx) => {
      const opt = refs.sleepOptions[idx];
      opt.textContent =
        mins === 0
          ? translate(ctx, "playerSleepOff")
          : translate(ctx, "playerSleepMinutes", { minutes: mins });
      opt.selected = sleepMinutes === mins;
    });
    refs.sleepSelectEl.value = String(sleepMinutes);

    const drawerOpen = Boolean(drawerEl && !drawerEl.hidden);
    const nowLabel = translate(ctx, "playerTogglePanel");
    refs.nowBtn.className = drawerOpen && drawerTab === "now" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.nowBtn.setAttribute("aria-label", nowLabel);
    refs.nowBtn.setAttribute("title", nowLabel);
    refs.nowBtn.setAttribute("aria-expanded", drawerEl ? String(drawerOpen && drawerTab === "now") : "false");

    const queueLabel = translate(ctx, "playerQueue");
    refs.queueBtn.className = drawerOpen && drawerTab === "queue" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.queueBtn.setAttribute("aria-label", queueLabel);
    refs.queueBtn.setAttribute("title", queueLabel);
    refs.queueBtn.setAttribute("aria-expanded", drawerEl ? String(drawerOpen && drawerTab === "queue") : "false");

    const lyricsLabel = translate(ctx, "playerLyrics");
    refs.lyricsBtn.className = drawerOpen && drawerTab === "lyrics" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.lyricsBtn.setAttribute("aria-label", lyricsLabel);
    refs.lyricsBtn.setAttribute("title", lyricsLabel);
    refs.lyricsBtn.setAttribute("aria-expanded", drawerEl ? String(drawerOpen && drawerTab === "lyrics") : "false");

    if (typeof document !== "undefined") {
      const appTitle = translate(ctx, "appName");
      if (isPlaying && item && item.title) {
        const sub = item.subtitle ? ` — ${item.subtitle}` : "";
        document.title = `▶ ${item.title}${sub} · ${appTitle}`;
      } else {
        document.title = appTitle;
      }
    }
  }

  function renderDrawerQueue(state) {
    const items = state && Array.isArray(state.queue) ? state.queue : [];
    const activeIndex = state && typeof state.index === "number" ? state.index : -1;
    if (items.length === 0) {
      drawerEl.append(el("p", { class: "empty-state", text: translate(ctx, "playerEmptyQueue") }));
      return;
    }
    const canClearUpcoming = items.length > 1 && activeIndex >= 0 && player && typeof player.clearUpcoming === "function";
    drawerEl.append(
      el(
        "button",
        {
          type: "button",
          class: "btn-ghost drawer-clear-btn",
          dataset: { action: "clear-queue" },
          onClick: () => {
            if (!player) return;
            if (canClearUpcoming) player.clearUpcoming();
            else player.clearQueue();
          },
        },
        translate(ctx, canClearUpcoming ? "playerQueueClearUpcoming" : "playerQueueClear"),
      ),
    );
    const list = el("div", { class: "library-list drawer-queue-list" });
    items.forEach((item, idx) => {
      const isActive = idx === activeIndex;
      const durText = item && Number(item.durationMs) > 0 ? fmtTime(Number(item.durationMs) / 1000) : "";
      const rowControls = [];
      if (player && typeof player.moveItem === "function") {
        rowControls.push(
          el(
            "button",
            {
              type: "button",
              class: "btn-icon btn-ghost",
              disabled: idx === 0,
              dataset: { queueMoveUp: String(idx) },
              "aria-label": translate(ctx, "libraryPlaylistMoveUp"),
              title: translate(ctx, "libraryPlaylistMoveUp"),
              onClick: () => player.moveItem(idx, idx - 1),
            },
            "↑",
          ),
          el(
            "button",
            {
              type: "button",
              class: "btn-icon btn-ghost",
              disabled: idx === items.length - 1,
              dataset: { queueMoveDown: String(idx) },
              "aria-label": translate(ctx, "libraryPlaylistMoveDown"),
              title: translate(ctx, "libraryPlaylistMoveDown"),
              onClick: () => player.moveItem(idx, idx + 1),
            },
            "↓",
          ),
        );
      }
      if (player && typeof player.removeAt === "function") {
        rowControls.push(
          el(
            "button",
            {
              type: "button",
              class: "btn-icon btn-ghost",
              dataset: { queueRemove: String(idx) },
              "aria-label": translate(ctx, "playerQueueRemove"),
              title: translate(ctx, "playerQueueRemove"),
              onClick: () => player.removeAt(idx),
            },
            createIcon("close", { className: "ui-icon ui-icon-sm" }),
          ),
        );
      }
      list.append(
        el(
          "div",
          { class: "drawer-queue-row" },
          el(
            "button",
            {
              type: "button",
              class: isActive ? "surface-row drawer-queue-item is-active" : "surface-row drawer-queue-item",
              "aria-current": isActive ? "true" : null,
              onClick: () => player && player.playAt(idx),
            },
            el(
              "div",
              { class: "player-meta" },
              el("span", { class: "track-title player-title", text: (item && item.title) || "" }),
              item && item.subtitle
                ? el("span", { class: "track-artist player-subtitle", text: item.subtitle })
                : null,
            ),
            durText ? el("span", { class: "mono-time", text: durText }) : null,
          ),
          rowControls.length ? el("div", { class: "drawer-queue-controls" }, ...rowControls) : null,
        ),
      );
    });
    drawerEl.append(list);
  }

  function renderDrawerLyrics(state) {
    syncedLyricRows = [];
    activeLyricIndex = -1;
    if (lyricsLoading) {
      drawerEl.append(el("p", { class: "loading-state", text: translate(ctx, "playerLyricsLoading") }));
      return;
    }
    if (lyricsError || !lyricsData) {
      drawerEl.append(el("p", { class: "empty-state", text: translate(ctx, "playerLyricsEmpty") }));
      return;
    }
    const synced = Array.isArray(lyricsData.synced) ? lyricsData.synced : null;
    const plain = typeof lyricsData.plain === "string" ? lyricsData.plain.trim() : "";
    if (synced && synced.length > 0) {
      const hasTimes = synced.some((entry) => parseLyricTimeSec(entry) !== null);
      drawerEl.append(
        el("span", {
          class: "badge lyrics-badge",
          text: translate(ctx, hasTimes ? "playerLyricsSynced" : "playerLyricsPlain"),
        }),
      );
      const lines = el("div", { class: "lyrics-lines" });
      for (const entry of synced) {
        const text = typeof entry === "string" ? entry : (entry && entry.text) || "";
        const lineEl = el("p", { class: "lyrics-line", text });
        lines.append(lineEl);
        const timeSec = parseLyricTimeSec(entry);
        if (timeSec !== null) {
          syncedLyricRows.push({ timeSec, node: lineEl });
        }
      }
      drawerEl.append(lines);
      const curTime = Number(state && state.currentTime ? state.currentTime : 0);
      if (syncedLyricRows.length > 0) {
        syncSyncedLyricsHighlight(curTime);
      }
      return;
    }
    if (plain) {
      drawerEl.append(el("span", { class: "badge lyrics-badge", text: translate(ctx, "playerLyricsPlain") }));
      drawerEl.append(el("p", { class: "lyrics-plain", text: plain }));
      return;
    }
    drawerEl.append(el("p", { class: "empty-state", text: translate(ctx, "playerLyricsEmpty") }));
  }

  function renderDrawerNow(state) {
    const item = state && state.item ? state.item : null;
    if (!item) {
      drawerEl.append(el("p", { class: "empty-state", text: translate(ctx, "playerNothing") }));
      return;
    }
    const isTrack = item.kind === "track";
    const body = el("div", { class: "np-panel-body" });
    body.append(coverWithGlow(item.artworkUrl, item.title || translate(ctx, "appName"), "np-cover"));

    const artistEl = item.subtitle
      ? el("button", {
          type: "button",
          class: "np-track-artist",
          text: item.subtitle,
          onClick: () => {
            if (isTrack && ctx && typeof ctx.navigate === "function") {
              ctx.navigate("artist", { name: item.subtitle });
            }
          },
        })
      : null;

    const favAction = isTrack
      ? el(
          "button",
          {
            type: "button",
            class: favState ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost",
            dataset: { action: "now-favorite" },
            disabled: !(favLoaded && !favPending),
            "aria-label": translate(ctx, favState ? "libraryRemoveFavorite" : "libraryAddFavorite"),
            title: translate(ctx, favState ? "libraryRemoveFavorite" : "libraryAddFavorite"),
            "aria-pressed": String(favState),
            "aria-busy": !favLoaded || favPending ? "true" : null,
            onClick: toggleFavorite,
          },
          createIcon(favState ? "heartFilled" : "heart", { className: "ui-icon" }),
        )
      : null;
    nowFavBtnRef = favAction;
    if (nowFavBtnRef) syncNowFavButton(state);

    body.append(
      el(
        "div",
        { class: "np-track-head" },
        el(
          "div",
          { class: "np-track-titles" },
          el("h2", { class: "np-track-title", text: item.title || "" }),
          artistEl,
        ),
        favAction,
      ),
    );

    if (isTrack && api && isChromeAuthed(ctx)) {
      const actions = [];
      if (typeof api.getPlaylists === "function") {
        actions.push(
          el(
            "button",
            {
              type: "button",
              class: "btn-ghost",
              dataset: { action: "now-add-playlist" },
              onClick: () => {
                if (openDialog) openDialog.close();
                const hostRoot =
                  (typeof document !== "undefined" && document.body) || drawerEl;
                openDialog = openAddToPlaylistDialog({
                  root: hostRoot,
                  api,
                  track: { id: item.id, title: item.title, artist: item.subtitle },
                  onDone: () => {
                    openDialog = null;
                    if (ctx && typeof ctx.refreshSidebar === "function") ctx.refreshSidebar();
                    showNoticeKey("stateSaved");
                  },
                  onError: () => {
                    openDialog = null;
                    showAlertKey("errorNetwork");
                  },
                });
              },
            },
            createIcon("playlist", { className: "ui-icon ui-icon-sm" }),
            translate(ctx, "libraryPlaylistAddTrack"),
          ),
        );
      }
      if (typeof api.setRating === "function") {
        actions.push(
          el(
            "button",
            {
              type: "button",
              class: "btn-icon btn-ghost",
              dataset: { action: "now-dislike" },
              "aria-label": translate(ctx, "libraryDislike"),
              title: translate(ctx, "libraryDislike"),
              onClick: async () => {
                try {
                  await api.setRating(item.id, 0, true);
                  if (ctx && typeof ctx.onDislikeChange === "function") {
                    ctx.onDislikeChange(
                      { id: item.id, title: item.title, artist: item.subtitle },
                      true,
                    );
                  } else if (player && typeof player.markDisliked === "function") {
                    player.markDisliked(
                      { id: item.id, title: item.title, artist: item.subtitle },
                      true,
                    );
                  }
                  showNoticeKey("stateSaved");
                } catch {
                  showAlertKey("errorNetwork");
                }
              },
            },
            createIcon("thumbDown", { className: "ui-icon ui-icon-sm" }),
          ),
        );
      }
      if (actions.length > 0) {
        body.append(el("div", { class: "np-actions-row" }, ...actions));
      }
    }

    if (isTrack) {
      const previewLines = [];
      if (lyricsData && Array.isArray(lyricsData.synced)) {
        for (const entry of lyricsData.synced.slice(0, 4)) {
          const line = typeof entry === "string" ? entry : (entry && entry.text) || "";
          if (line.trim()) previewLines.push(line.trim());
        }
      } else if (lyricsData && typeof lyricsData.plain === "string" && lyricsData.plain.trim()) {
        for (const line of lyricsData.plain.trim().split("\n").slice(0, 4)) {
          if (line.trim()) previewLines.push(line.trim());
        }
      }
      if (previewLines.length > 0 || lyricsLoading) {
        const lyricsCard = el(
          "section",
          { class: "np-card" },
          el(
            "div",
            { class: "np-card-head" },
            el("h3", { class: "np-card-title", text: translate(ctx, "playerLyrics") }),
            el(
              "button",
              {
                type: "button",
                class: "section-link",
                text: translate(ctx, "homeBrowseAll"),
                onClick: () => {
                  drawerTab = "lyrics";
                  renderDrawer(player ? player.getState() : null);
                },
              },
            ),
          ),
        );
        if (lyricsLoading) {
          lyricsCard.append(el("p", { class: "note", text: translate(ctx, "playerLyricsLoading") }));
        } else {
          for (const line of previewLines) {
            lyricsCard.append(el("p", { class: "lyrics-line", text: line }));
          }
        }
        body.append(lyricsCard);
      }
    }

    const items = state && Array.isArray(state.queue) ? state.queue : [];
    const activeIndex = state && typeof state.index === "number" ? state.index : -1;
    const nextItem = activeIndex >= 0 && activeIndex + 1 < items.length ? items[activeIndex + 1] : null;
    if (nextItem) {
      body.append(
        el(
          "section",
          { class: "np-card" },
          el(
            "div",
            { class: "np-card-head" },
            el("h3", { class: "np-card-title", text: translate(ctx, "playerUpNext") }),
            el(
              "button",
              {
                type: "button",
                class: "section-link",
                text: translate(ctx, "playerQueue"),
                onClick: () => {
                  drawerTab = "queue";
                  renderDrawer(player ? player.getState() : null);
                },
              },
            ),
          ),
          el(
            "button",
            {
              type: "button",
              class: "np-next-item",
              onClick: () => player && player.playAt(activeIndex + 1),
            },
            coverImg(nextItem.artworkUrl, nextItem.title || "", "np-next-cover"),
            el(
              "div",
              { class: "np-next-meta" },
              el("span", { class: "track-title player-title", text: nextItem.title || "" }),
              nextItem.subtitle
                ? el("span", { class: "track-artist player-subtitle", text: nextItem.subtitle })
                : null,
            ),
          ),
        ),
      );
    }

    drawerEl.append(body);
  }

  function computeDrawerSignature(state) {
    const items = state && Array.isArray(state.queue) ? state.queue : [];
    const activeIndex = state && typeof state.index === "number" ? state.index : -1;
    const item = state && state.item ? state.item : null;
    const itemKey = item ? `${item.kind || ""}:${item.id || ""}:${item.title || ""}` : "";
    const langTag = ctx && typeof ctx.getLang === "function" ? ctx.getLang() : "";
    const queueKey =
      drawerTab === "queue"
        ? items.map((it) => `${it && it.kind}:${it && it.id}`).join(",")
        : `${items.length}:${activeIndex + 1 < items.length ? items[activeIndex + 1]?.id : ""}`;
    const lyricsKey =
      drawerTab === "lyrics" || drawerTab === "now"
        ? `${lyricsTrackId || ""}:${lyricsLoading ? 1 : 0}:${lyricsError ? 1 : 0}:${lyricsData ? 1 : 0}`
        : "";
    return `${langTag}|${drawerTab}|${activeIndex}|${itemKey}|${queueKey}|${lyricsKey}`;
  }

  function renderDrawer(state, { force = false } = {}) {
    const sig = computeDrawerSignature(state);
    if (!force && sig === lastDrawerSig) {
      if (nowFavBtnRef) syncNowFavButton(state);
      return;
    }
    lastDrawerSig = sig;
    nowFavBtnRef = null;
    syncedLyricRows = [];
    activeLyricIndex = -1;
    clear(drawerEl);
    const closeBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost",
        "aria-label": t("playerClose"),
        onClick: () => {
          drawerEl.hidden = true;
          setDrawerOpen(false, { restoreFocus: true });
          renderBar(player ? player.getState() : null);
        },
      },
      createIcon("close", { className: "ui-icon ui-icon-sm" }),
    );

    const nowTabBtn = el(
      "button",
      {
        type: "button",
        role: "tab",
        class: drawerTab === "now" ? "drawer-tab is-active" : "drawer-tab",
        "aria-selected": String(drawerTab === "now"),
        onClick: () => {
          drawerTab = "now";
          loadLyricsIfNeeded();
          renderBar(player ? player.getState() : null);
          renderDrawer(player ? player.getState() : null);
        },
      },
      translate(ctx, "playerNowPlaying"),
    );

    const queueTabBtn = el(
      "button",
      {
        type: "button",
        role: "tab",
        class: drawerTab === "queue" ? "drawer-tab is-active" : "drawer-tab",
        "aria-selected": String(drawerTab === "queue"),
        onClick: () => {
          drawerTab = "queue";
          renderBar(player ? player.getState() : null);
          renderDrawer(player ? player.getState() : null);
        },
      },
      translate(ctx, "playerQueue"),
    );

    const lyricsTabBtn = el(
      "button",
      {
        type: "button",
        role: "tab",
        class: drawerTab === "lyrics" ? "drawer-tab is-active" : "drawer-tab",
        "aria-selected": String(drawerTab === "lyrics"),
        onClick: () => {
          drawerTab = "lyrics";
          loadLyricsIfNeeded();
          renderBar(player ? player.getState() : null);
          renderDrawer(player ? player.getState() : null);
        },
      },
      translate(ctx, "playerLyrics"),
    );

    drawerEl.append(
      el(
        "div",
        { class: "drawer-header" },
        el("div", { class: "drawer-tabs", role: "tablist" }, nowTabBtn, queueTabBtn, lyricsTabBtn),
        closeBtn,
      ),
    );

    if (drawerTab === "lyrics") {
      renderDrawerLyrics(state);
    } else if (drawerTab === "now") {
      renderDrawerNow(state);
    } else {
      renderDrawerQueue(state);
    }
  }

  function t(key, vars = null) {
    return translate(ctx, key, vars);
  }

  function onState(state) {
    const item = state && state.item ? state.item : null;
    const nextId = item && item.kind === "track" && item.id ? String(item.id) : null;
    if (nextId !== lyricsTrackId) {
      lyricsReqSeq += 1;
      lyricsTrackId = null;
      lyricsData = null;
      lyricsLoading = false;
      lyricsError = false;
      if (drawerEl && !drawerEl.hidden && (drawerTab === "lyrics" || drawerTab === "now")) {
        loadLyricsIfNeeded();
      }
    }
    renderBar(state);
    if (drawerEl && !drawerEl.hidden) {
      renderDrawer(state);
    }
  }

  function onQueue(state) {
    if (drawerEl && !drawerEl.hidden) {
      renderDrawer(state);
    }
  }

  function onError(err) {
    showAlertSpec(mapPlayerErrorSpec(err));
  }

  function onDrawerKeyDown(ev) {
    if (!ev || ev.key !== "Escape") return;
    if (!drawerEl || drawerEl.hidden) return;
    ev.preventDefault();
    setDrawerOpen(false, { restoreFocus: true });
    renderBar(player ? player.getState() : null);
  }

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("keydown", onDrawerKeyDown);
  }

  const initial = player ? player.getState() : null;
  renderBar(initial);
  renderDrawer(initial);

  const unsubs = player
    ? [
        player.subscribe("state", onState),
        player.subscribe("time", updateTime),
        player.subscribe("queue", onQueue),
        player.subscribe("error", onError),
      ]
    : [];

  return {
    refresh: () => {
      const cur = player ? player.getState() : null;
      renderBar(cur);
      if (drawerEl && !drawerEl.hidden) {
        renderDrawer(cur, { force: true });
      }
      if (toastEl && !toastEl.hidden && alertSpec && alertSpec.key) {
        renderAlertText();
      }
    },
    openDrawerTab: (tab = "now") => {
      if (drawerEl && !drawerEl.hidden && drawerTab === tab) return;
      drawerTab = tab;
      setDrawerOpen(true, { silent: true });
      if (tab === "lyrics" || tab === "now") loadLyricsIfNeeded();
      renderBar(player ? player.getState() : null);
      renderDrawer(player ? player.getState() : null, { force: true });
    },
    closeDrawer: () => {
      setDrawerOpen(false, { silent: true });
      renderBar(player ? player.getState() : null);
    },
    isDrawerOpen: () => Boolean(drawerEl && !drawerEl.hidden),
    reset: () => {
      clearSleepTimer();
      mobileExpanded = false;
      if (barEl && barEl.classList && typeof barEl.classList.remove === "function") {
        barEl.classList.remove("is-expanded");
      }
      lastTrackId = null;
      lastOpenerEl = null;
      lastDrawerSig = null;
      syncedLyricRows = [];
      activeLyricIndex = -1;
      if (openDialog) {
        openDialog.close();
        openDialog = null;
      }
      favState = false;
      favLoaded = false;
      favPending = false;
      favReqSeq += 1;
      lyricsTrackId = null;
      lyricsData = null;
      lyricsLoading = false;
      lyricsError = false;
      lyricsReqSeq += 1;
      lastCoverKey = null;
      setDrawerOpen(false, { silent: true });
      clearAlert();
      const cur = player ? player.getState() : null;
      renderBar(cur);
      renderDrawer(cur, { force: true });
    },
    showAlert,
    showAlertKey,
    showNotice,
    showNoticeKey,
    dispose: () => {
      disposed = true;
      clearSleepTimer();
      favReqSeq += 1;
      lyricsReqSeq += 1;
      if (openDialog) {
        openDialog.close();
        openDialog = null;
      }
      if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
        document.removeEventListener("keydown", onDrawerKeyDown);
      }
      for (const fn of unsubs) fn();
      clearAlert();
      barRefs = null;
      nowFavBtnRef = null;
      lastDrawerSig = null;
      syncedLyricRows = [];
      lastCoverKey = null;
      clear(barEl);
      clear(drawerEl);
    },
  };
}
