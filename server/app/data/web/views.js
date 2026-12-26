/**
 * Hash-aware SPA router and persistent player chrome (bar, queue/lyrics drawer, error alerts).
 */

import { cancelPendingCovers, clear, coverImg, coverWithGlow, el, fmtTime } from "./dom.js";
import { t as defaultT } from "./i18n.js";
import { createIcon } from "./icons.js";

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
  if (code === "insecure_audio_url") return { key: "errorInsecurePodcast" };
  if (code === "autoplay_blocked") return { key: "playerError" };
  if (code === 2 || code === "network_error") return { key: "errorNetwork" };
  if (code === 3) return { key: "playerDecodeError" };
  if (code === 401) return { key: "errorUnauthorized" };
  if (code === 403) return { key: "errorForbidden" };
  if (code === 404) return { key: "errorNotFound" };
  if (code === 429) return { key: "errorRateLimited" };
  if (code === 503) return { key: "errorServiceUnavailable" };
  return { key: "playerError" };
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
  let seekInputEl = null;
  let timeTextEl = null;
  let volumeInputEl = null;
  let statusBadgeEl = null;
  let alertSpec = null;
  let toastTimer = null;
  let disposed = false;

  function renderAlertText() {
    if (!toastEl || !alertSpec) return;
    toastEl.textContent = alertSpec.key
      ? translate(ctx, alertSpec.key, alertSpec.vars)
      : alertSpec.message;
  }

  function showAlertSpec(spec) {
    if (!toastEl || !spec) return;
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    alertSpec = spec;
    toastEl.setAttribute("role", "alert");
    toastEl.setAttribute("aria-live", "assertive");
    toastEl.className = "toast toast-error";
    renderAlertText();
    toastEl.hidden = false;
    toastTimer = setTimeout(() => {
      if (toastEl) toastEl.hidden = true;
      alertSpec = null;
      toastTimer = null;
    }, 6000);
  }

  function showAlert(message) {
    if (!message) return;
    showAlertSpec({ key: null, vars: null, message: String(message) });
  }

  function showAlertKey(key, vars = null) {
    if (!key) return;
    showAlertSpec({ key, vars, message: null });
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
      return;
    }
    Promise.resolve(api.favoritesContains([nextId]))
      .then((res) => {
        if (disposed || seq !== favReqSeq) return;
        const list = res && Array.isArray(res.favorites) ? res.favorites : [];
        favState = list.map(String).includes(nextId);
        favLoaded = true;
        favPending = false;
        renderBar(player ? player.getState() : null);
      })
      .catch(() => {
        if (disposed || seq !== favReqSeq) return;
        favLoaded = false;
        favPending = false;
        renderBar(player ? player.getState() : null);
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
        renderBar(player ? player.getState() : null);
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
    seekInputEl.value = curVal;
    seekInputEl.disabled = !(state && state.item && duration > 0);
    timeTextEl.textContent = `${fmtTime(currentTime)} / ${fmtTime(duration)}`;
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

    seekInputEl = el("input", {
      type: "range",
      class: "player-seek",
      min: "0",
      max: "0",
      step: "1",
      value: "0",
      onInput: (ev) => {
        const val = ev && ev.target ? Number(ev.target.value) : 0;
        if (player && Number.isFinite(val)) player.seek(val);
      },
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
      ),
      el(
        "div",
        { class: "player-center" },
        el("div", { class: "player-controls" }, shuffleBtn, prevBtn, toggleBtn, nextBtn, repeatBtn),
        el("div", { class: "player-progress-row" }, seekInputEl, timeTextEl),
      ),
      el(
        "div",
        { class: "player-extra" },
        speedSelectEl,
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
      shuffleBtn,
      prevBtn,
      toggleBtn,
      nextBtn,
      repeatBtn,
      speedSelectEl,
      speedOptions,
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

    refs.toggleBtn.setAttribute("aria-label", translate(ctx, isPlaying ? "playerPause" : "playerPlay"));
    setButtonIcon(refs.toggleBtn, isPlaying ? "pause" : "play", "ui-icon");

    refs.prevBtn.setAttribute("aria-label", translate(ctx, "playerPrev"));
    refs.nextBtn.setAttribute("aria-label", translate(ctx, "playerNext"));

    refs.shuffleBtn.className = shuffle ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.shuffleBtn.setAttribute("aria-label", translate(ctx, shuffle ? "playerShuffleOn" : "playerShuffleOff"));
    refs.shuffleBtn.setAttribute("aria-pressed", String(shuffle));

    refs.repeatBtn.className = repeat !== "off" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.repeatBtn.dataset.repeat = repeat;
    refs.repeatBtn.setAttribute("aria-label", translate(ctx, repeatLabelKey(repeat)));
    refs.repeatBtn.setAttribute("aria-pressed", String(repeat !== "off"));
    setButtonIcon(refs.repeatBtn, repeat === "one" ? "repeatOne" : "repeat", "ui-icon ui-icon-sm");

    const favReady = isTrack && favLoaded && !favPending;
    refs.favBtn.className = favState ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.favBtn.disabled = !favReady;
    refs.favBtn.setAttribute("aria-label", translate(ctx, favState ? "libraryRemoveFavorite" : "libraryAddFavorite"));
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
    seekInputEl.value = curVal;
    seekInputEl.disabled = !(item && duration > 0);
    seekInputEl.setAttribute("aria-label", translate(ctx, "playerSeek"));
    timeTextEl.textContent = `${fmtTime(currentTime)} / ${fmtTime(duration)}`;

    refs.muteBtn.className = muted ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.muteBtn.setAttribute("aria-label", translate(ctx, muted ? "playerUnmute" : "playerMute"));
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

    const drawerOpen = Boolean(drawerEl && !drawerEl.hidden);
    refs.nowBtn.className = drawerOpen && drawerTab === "now" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.nowBtn.setAttribute("aria-label", translate(ctx, "playerTogglePanel"));
    refs.nowBtn.setAttribute("aria-expanded", drawerEl ? String(drawerOpen && drawerTab === "now") : "false");

    refs.queueBtn.className = drawerOpen && drawerTab === "queue" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.queueBtn.setAttribute("aria-label", translate(ctx, "playerQueue"));
    refs.queueBtn.setAttribute("aria-expanded", drawerEl ? String(drawerOpen && drawerTab === "queue") : "false");

    refs.lyricsBtn.className = drawerOpen && drawerTab === "lyrics" ? "btn-icon btn-ghost is-active" : "btn-icon btn-ghost";
    refs.lyricsBtn.setAttribute("aria-label", translate(ctx, "playerLyrics"));
    refs.lyricsBtn.setAttribute("aria-expanded", drawerEl ? String(drawerOpen && drawerTab === "lyrics") : "false");
  }

  function renderDrawerQueue(state) {
    const items = state && Array.isArray(state.queue) ? state.queue : [];
    const activeIndex = state && typeof state.index === "number" ? state.index : -1;
    if (items.length === 0) {
      drawerEl.append(el("p", { class: "empty-state", text: translate(ctx, "playerEmptyQueue") }));
      return;
    }
    drawerEl.append(
      el(
        "button",
        {
          type: "button",
          class: "btn-ghost drawer-clear-btn",
          dataset: { action: "clear-queue" },
          onClick: () => player && player.clearQueue(),
        },
        translate(ctx, "playerQueueClear"),
      ),
    );
    const list = el("div", { class: "library-list drawer-queue-list" });
    items.forEach((item, idx) => {
      const isActive = idx === activeIndex;
      const durText = item && Number(item.durationMs) > 0 ? fmtTime(Number(item.durationMs) / 1000) : "";
      list.append(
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
      );
    });
    drawerEl.append(list);
  }

  function renderDrawerLyrics() {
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
      drawerEl.append(el("span", { class: "badge lyrics-badge", text: translate(ctx, "playerLyricsSynced") }));
      const lines = el("div", { class: "lyrics-lines" });
      for (const entry of synced) {
        const text = typeof entry === "string" ? entry : (entry && entry.text) || "";
        lines.append(el("p", { class: "lyrics-line", text }));
      }
      drawerEl.append(lines);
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
            disabled: !(favLoaded && !favPending),
            "aria-label": translate(ctx, favState ? "libraryRemoveFavorite" : "libraryAddFavorite"),
            "aria-pressed": String(favState),
            onClick: toggleFavorite,
          },
          createIcon(favState ? "heartFilled" : "heart", { className: "ui-icon" }),
        )
      : null;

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

  function renderDrawer(state) {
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
      renderDrawerLyrics();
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
        renderDrawer(cur);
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
      renderDrawer(player ? player.getState() : null);
    },
    closeDrawer: () => {
      setDrawerOpen(false, { silent: true });
      renderBar(player ? player.getState() : null);
    },
    isDrawerOpen: () => Boolean(drawerEl && !drawerEl.hidden),
    reset: () => {
      lastTrackId = null;
      lastOpenerEl = null;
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
      renderDrawer(cur);
    },
    showAlert,
    showAlertKey,
    dispose: () => {
      disposed = true;
      favReqSeq += 1;
      lyricsReqSeq += 1;
      if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
        document.removeEventListener("keydown", onDrawerKeyDown);
      }
      for (const fn of unsubs) fn();
      clearAlert();
      barRefs = null;
      lastCoverKey = null;
      clear(barEl);
      clear(drawerEl);
    },
  };
}
