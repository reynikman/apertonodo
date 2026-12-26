/**
 * Apertono Web / PWA application entry point.
 * 4-zone Spotify-ergonomics desktop shell + Dark Obsidian 2.0 mobile layout.
 */

import { createApiClient } from "./api.js";
import { mountAuthView } from "./auth.js";
import {
  mountAlbumView,
  mountArtistView,
  mountBrowseView,
  mountHomeView,
  mountSearchView,
} from "./catalog.js";
import { cancelPendingCovers, clear, coverImg, el } from "./dom.js";
import { getLang, onLangChange, t } from "./i18n.js";
import { createIcon } from "./icons.js";
import { mountLibraryView } from "./library.js";
import { mountBooksView, mountPodcastsView } from "./media.js";
import { canonicalTrackKey, createPlayer } from "./player.js";
import { mountSettingsView } from "./settings.js";
import { createRouter, mountPlayerChrome, parseHashRoute } from "./views.js";

const MOBILE_TAB_ITEMS = [
  { id: "home", label: "navHome", icon: "home", activeIcon: "homeFilled" },
  { id: "browse", label: "navBrowse", icon: "browse", activeIcon: "browseFilled" },
  { id: "search", label: "navSearch", icon: "search", activeIcon: "search" },
  { id: "library", label: "navLibrary", icon: "library", activeIcon: "libraryFilled" },
  { id: "settings", label: "navSettings", icon: "settings", activeIcon: "settings" },
];

const NAV_PARENT = {
  artist: "browse",
  album: "browse",
};

const SIDEBAR_FILTERS = [
  { id: "all", label: "homeAllLetters" },
  { id: "playlists", label: "libraryPlaylists" },
  { id: "podcasts", label: "navPodcasts" },
  { id: "books", label: "navBooks" },
  { id: "ratings", label: "libraryRatings" },
];

function isTypingTarget(target) {
  if (!target) return false;
  const tag = String(target.tagName || "").toLowerCase();
  return tag === "input" || tag === "textarea" || tag === "select" || target.isContentEditable;
}

const CLIENT_REPORT_VERSION = "0.1.1";
const CLIENT_REPORT_MAX_PER_SESSION = 10;
const ERROR_REPORTS_STORAGE_KEY = "apertonodo:error_reports";
const LAYOUT_PREFS_STORAGE_KEY = "apertonodo:layout_prefs";
const TOP_SUGGEST_DEBOUNCE_MS = 220;

function readErrorReportsConsent() {
  try {
    if (typeof localStorage !== "undefined" && localStorage) {
      return localStorage.getItem(ERROR_REPORTS_STORAGE_KEY) === "1";
    }
  } catch {
    // Default OFF when storage is unavailable.
  }
  return false;
}

function writeErrorReportsConsent(enabled) {
  try {
    if (typeof localStorage !== "undefined" && localStorage) {
      if (enabled) {
        localStorage.setItem(ERROR_REPORTS_STORAGE_KEY, "1");
      } else {
        localStorage.removeItem(ERROR_REPORTS_STORAGE_KEY);
      }
    }
  } catch {
    // Ignore restricted storage environments.
  }
}

function readLayoutPrefs() {
  const fallback = { leftMode: "expanded", rightOpen: true };
  try {
    if (typeof localStorage !== "undefined" && localStorage) {
      const raw = localStorage.getItem(LAYOUT_PREFS_STORAGE_KEY);
      if (!raw) return fallback;
      const parsed = JSON.parse(raw);
      const mode =
        parsed && (parsed.leftMode === "compact" || parsed.leftMode === "expanded" || parsed.leftMode === "wide")
          ? parsed.leftMode
          : "expanded";
      const rightOpen = parsed && typeof parsed.rightOpen === "boolean" ? parsed.rightOpen : true;
      return { leftMode: mode, rightOpen };
    }
  } catch {
    // Fallback to defaults on malformed storage.
  }
  return fallback;
}

function writeLayoutPrefs(prefs) {
  try {
    if (typeof localStorage !== "undefined" && localStorage) {
      const safe = {
        leftMode:
          prefs && (prefs.leftMode === "compact" || prefs.leftMode === "expanded" || prefs.leftMode === "wide")
            ? prefs.leftMode
            : "expanded",
        rightOpen: Boolean(prefs && prefs.rightOpen),
      };
      localStorage.setItem(LAYOUT_PREFS_STORAGE_KEY, JSON.stringify(safe));
    }
  } catch {
    // Ignore storage quota/security errors.
  }
}

function computeEffectiveLeftMode(viewportWidth, preferredMode, rightOpen) {
  if (viewportWidth < 900) return "mobile";
  if (viewportWidth < 1100) return "compact";
  if (viewportWidth < 1280) {
    return rightOpen ? "compact" : (preferredMode === "compact" ? "compact" : "expanded");
  }
  if (viewportWidth < 1440) {
    return preferredMode === "compact" ? "compact" : "expanded";
  }
  return preferredMode;
}

function detectClientOs() {
  if (typeof navigator === "undefined") return "Web";
  const ua = String(navigator.userAgent || "");
  if (/Mac OS X|Macintosh/i.test(ua)) return "macOS";
  if (/Windows/i.test(ua)) return "Windows";
  if (/Android/i.test(ua)) return "Android";
  if (/iPhone|iPad/i.test(ua)) return "iOS";
  if (/Linux/i.test(ua)) return "Linux";
  return "Web";
}

function sanitizeWebFrameFile(rawFilename) {
  const raw = String(rawFilename || "");
  const match = raw.match(/\/app\/([A-Za-z0-9_.-]+\.js)(?:$|[?#])/);
  if (match && match[1]) return "web:" + match[1];
  return "web:app.js";
}

function sanitizeScreenName(rawScreen) {
  const s = String(rawScreen || "home").toLowerCase().replace(/[^a-z0-9_.-]/g, "");
  return /^[a-z]/.test(s) ? s.slice(0, 64) : "home";
}

function installClientErrorReporter(getApi, getScreen, isEnabled) {
  if (typeof window === "undefined" || typeof window.addEventListener !== "function") {
    return () => {};
  }
  let sentCount = 0;
  const seen = new Set();

  function emit(kind, fnName, rawFile, rawLine) {
    if (typeof isEnabled !== "function" || !isEnabled()) return;
    if (sentCount >= CLIENT_REPORT_MAX_PER_SESSION) return;
    const api = typeof getApi === "function" ? getApi() : null;
    if (!api || typeof api.isAuthenticated !== "function" || !api.isAuthenticated()) return;
    if (typeof api.sendReport !== "function") return;

    const screen = sanitizeScreenName(typeof getScreen === "function" ? getScreen() : "home");
    const file = sanitizeWebFrameFile(rawFile);
    const line = Number.isInteger(rawLine) && rawLine >= 0 ? rawLine : 0;
    const key = [kind, screen, file, line].join("|");
    if (seen.has(key)) return;
    seen.add(key);
    sentCount += 1;

    api.sendReport({
      kind,
      screen,
      app_version: CLIENT_REPORT_VERSION,
      os: detectClientOs(),
      frames: [{ function: fnName, file, line }],
    });
  }

  function onError(ev) {
    if (!ev) return;
    const target = ev.target;
    if (target && target.tagName && String(target.tagName).toLowerCase() === "audio") {
      emit("web_audio_error", "audio.error", "/app/player.js", 0);
      return;
    }
    emit("web_js_error", "window.onerror", ev.filename, Number(ev.lineno) || 0);
  }

  function onRejection(ev) {
    const reason = ev && ev.reason;
    const status = reason && typeof reason === "object" ? Number(reason.status) : 0;
    if (status >= 500 && status < 600) {
      emit("web_api_5xx", "api.request", "/app/api.js", status);
      return;
    }
    emit("web_unhandled_rejection", "window.onunhandledrejection", "/app/app.js", 0);
  }

  window.addEventListener("error", onError, true);
  window.addEventListener("unhandledrejection", onRejection);
  return () => {
    window.removeEventListener("error", onError, true);
    window.removeEventListener("unhandledrejection", onRejection);
  };
}

function registerServiceWorker() {
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return;
  navigator.serviceWorker.register("/app/sw.js", { scope: "/app/" }).catch(() => null);
}

function clearLoadedImages(container) {
  cancelPendingCovers(container);
  if (!container || typeof container.querySelectorAll !== "function") return;
  for (const img of container.querySelectorAll("img")) {
    img.removeAttribute("src");
  }
}

function setAuthLayout(isAuthenticated) {
  if (typeof document === "undefined" || !document.body || !document.body.classList) return;
  document.body.classList.toggle("is-unauthenticated", !isAuthenticated);
}

function currentViewportWidth() {
  if (typeof window !== "undefined" && Number.isFinite(window.innerWidth) && window.innerWidth > 0) {
    return window.innerWidth;
  }
  return 1280;
}

function bootstrap() {
  const topBarEl = document.getElementById("top-bar");
  const shellEl = document.getElementById("app-shell");
  const sidebarEl = document.getElementById("sidebar");
  const tabBarEl = document.getElementById("tab-bar");
  const outletEl = document.getElementById("outlet");
  const barEl = document.getElementById("player-bar");
  const drawerEl = document.getElementById("drawer");
  const toastEl = document.getElementById("toast");
  if (!outletEl || !barEl || !drawerEl) return;

  let router = null;
  let chrome = null;
  let player = null;
  let api = null;
  let sessionActive = false;
  let handlingAuthReset = false;
  let disposed = false;
  let errorReportsEnabled = readErrorReportsConsent();
  let layoutPrefs = readLayoutPrefs();
  let activeRouteState = "home";
  let sidebarFilter = "all";
  let sidebarPlaylists = [];
  let sidebarEpoch = 0;
  let sidebarAbort = null;

  let blacklistEpoch = 0;
  let blacklistAbort = null;
  const pendingDislikeById = new Map();
  const pendingDislikeByKey = new Map();

  // Top-bar global search state (reuses /v1/suggest with debounce + abort + IME guard)
  let topSearchInputEl = null;
  let topSuggestEl = null;
  let topSuggestItems = [];
  let topSuggestSelected = -1;
  let topSuggestTimer = null;
  let topSuggestAbort = null;
  let topSuggestEpoch = 0;
  let topSearchComposing = false;

  function cancelTopSuggest() {
    topSuggestEpoch += 1;
    if (topSuggestTimer) {
      clearTimeout(topSuggestTimer);
      topSuggestTimer = null;
    }
    if (topSuggestAbort) {
      topSuggestAbort.abort();
      topSuggestAbort = null;
    }
    topSuggestItems = [];
    topSuggestSelected = -1;
    if (topSuggestEl) {
      clear(topSuggestEl);
      topSuggestEl.hidden = true;
    }
  }

  function cancelSidebarLoad() {
    sidebarEpoch += 1;
    if (sidebarAbort) {
      sidebarAbort.abort();
      sidebarAbort = null;
    }
  }

  function cancelBlacklistLoad() {
    blacklistEpoch += 1;
    if (blacklistAbort) {
      blacklistAbort.abort();
      blacklistAbort = null;
    }
    pendingDislikeById.clear();
    pendingDislikeByKey.clear();
  }

  function syncLayoutPanels() {
    if (!shellEl) return;
    const width = currentViewportWidth();
    const rightOpen = Boolean(drawerEl && !drawerEl.hidden);
    const effective = computeEffectiveLeftMode(width, layoutPrefs.leftMode, rightOpen);
    shellEl.dataset.leftEffective = effective;
    shellEl.dataset.rightOpen = rightOpen ? "1" : "0";
  }

  function cycleLeftMode() {
    const width = currentViewportWidth();
    const order = width >= 1440 ? ["compact", "expanded", "wide"] : ["compact", "expanded"];
    const idx = order.indexOf(layoutPrefs.leftMode);
    layoutPrefs = {
      ...layoutPrefs,
      leftMode: order[(idx + 1) % order.length],
    };
    writeLayoutPrefs(layoutPrefs);
    syncLayoutPanels();
  }

  function loadSidebarLibrary() {
    cancelSidebarLoad();
    if (!isSessionAuthenticated() || !api || typeof api.getPlaylists !== "function") {
      sidebarPlaylists = [];
      return Promise.resolve();
    }
    const epoch = sidebarEpoch;
    const ac = typeof AbortController === "function" ? new AbortController() : null;
    sidebarAbort = ac;
    return Promise.resolve(api.getPlaylists(ac ? { signal: ac.signal } : undefined))
      .then((res) => {
        if (disposed || epoch !== sidebarEpoch || !isSessionAuthenticated()) return;
        sidebarAbort = null;
        const list = res && Array.isArray(res.playlists) ? res.playlists : Array.isArray(res) ? res : [];
        sidebarPlaylists = list;
        renderSidebar(activeRouteState);
      })
      .catch(() => {
        if (epoch === sidebarEpoch) {
          sidebarAbort = null;
        }
      });
  }

  function handleDislikeChange(track, disliked) {
    if (!track || typeof track !== "object") return;
    if (player && typeof player.markDisliked === "function") {
      player.markDisliked(track, Boolean(disliked));
    }
    if (blacklistAbort !== null) {
      const id =
        track.id !== undefined && track.id !== null && String(track.id) !== ""
          ? String(track.id)
          : "";
      const key = canonicalTrackKey(track.artist ?? track.subtitle, track.title);
      if (id) {
        pendingDislikeById.set(id, { track: { ...track, id }, disliked: Boolean(disliked) });
      } else if (key) {
        pendingDislikeByKey.set(key, { track: { ...track }, disliked: Boolean(disliked) });
      }
    }
  }

  function loadDislikedBlacklist() {
    cancelBlacklistLoad();
    if (!isSessionAuthenticated() || !api || typeof api.getAllDislikedTracks !== "function") {
      return Promise.resolve();
    }
    const epoch = blacklistEpoch;
    const ac = typeof AbortController === "function" ? new AbortController() : null;
    blacklistAbort = ac;
    return Promise.resolve(api.getAllDislikedTracks(ac ? { signal: ac.signal } : undefined))
      .then((tracks) => {
        if (disposed || epoch !== blacklistEpoch || !isSessionAuthenticated()) return;
        blacklistAbort = null;
        if (player && typeof player.setDislikedTracks === "function") {
          player.setDislikedTracks(Array.isArray(tracks) ? tracks : []);
        }
        for (const m of pendingDislikeById.values()) {
          if (player && typeof player.markDisliked === "function") {
            player.markDisliked(m.track, m.disliked);
          }
        }
        for (const m of pendingDislikeByKey.values()) {
          if (player && typeof player.markDisliked === "function") {
            player.markDisliked(m.track, m.disliked);
          }
        }
        pendingDislikeById.clear();
        pendingDislikeByKey.clear();
      })
      .catch(() => {
        if (epoch === blacklistEpoch) {
          blacklistAbort = null;
        }
      });
  }

  function isSessionAuthenticated() {
    return Boolean(sessionActive && api && api.isAuthenticated());
  }

  function renderTopSuggestions() {
    if (!topSuggestEl) return;
    clear(topSuggestEl);
    if (topSuggestItems.length === 0) {
      topSuggestEl.hidden = true;
      return;
    }
    topSuggestItems.forEach((label, idx) => {
      topSuggestEl.append(
        el(
          "button",
          {
            type: "button",
            role: "option",
            class: idx === topSuggestSelected ? "top-suggestion-item is-selected" : "top-suggestion-item",
            "aria-selected": String(idx === topSuggestSelected),
            onMouseDown: (ev) => {
              if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
            },
            onClick: () => submitTopSearch(label),
          },
          createIcon("search", { className: "ui-icon ui-icon-sm" }),
          label,
        ),
      );
    });
    topSuggestEl.hidden = false;
  }

  function submitTopSearch(rawQuery) {
    const q = String(rawQuery || "").trim();
    cancelTopSuggest();
    if (topSearchInputEl) topSearchInputEl.value = q;
    if (router) {
      router.navigate("search", q ? { q } : {});
    }
  }

  function scheduleTopSuggest() {
    if (!topSearchInputEl || topSearchComposing || !isSessionAuthenticated()) return;
    const q = String(topSearchInputEl.value || "").trim();
    if (topSuggestTimer) {
      clearTimeout(topSuggestTimer);
      topSuggestTimer = null;
    }
    if (q.length < 2 || !api || typeof api.suggest !== "function") {
      cancelTopSuggest();
      return;
    }
    topSuggestTimer = setTimeout(() => {
      topSuggestTimer = null;
      topSuggestEpoch += 1;
      const epoch = topSuggestEpoch;
      if (topSuggestAbort) topSuggestAbort.abort();
      const ac = typeof AbortController === "function" ? new AbortController() : null;
      topSuggestAbort = ac;
      Promise.resolve(api.suggest(q, ac ? { signal: ac.signal } : undefined))
        .then((res) => {
          if (disposed || epoch !== topSuggestEpoch || !isSessionAuthenticated()) return;
          topSuggestAbort = null;
          const raw = res && Array.isArray(res.suggestions) ? res.suggestions : [];
          topSuggestItems = raw
            .map((entry) => {
              if (typeof entry === "string") return entry.trim();
              if (entry && typeof entry === "object") {
                return String(entry.text || entry.title || entry.name || entry.query || "").trim();
              }
              return "";
            })
            .filter(Boolean)
            .slice(0, 6);
          topSuggestSelected = -1;
          renderTopSuggestions();
        })
        .catch(() => {
          if (epoch === topSuggestEpoch) {
            topSuggestAbort = null;
          }
        });
    }, TOP_SUGGEST_DEBOUNCE_MS);
  }

  function renderTopBar(activeRoute) {
    if (!topBarEl) return;
    const highlighted = NAV_PARENT[activeRoute] || activeRoute;
    const prevValue = topSearchInputEl ? topSearchInputEl.value : "";
    clear(topBarEl);

    const brandBtn = el(
      "button",
      {
        type: "button",
        class: "top-brand-btn",
        "aria-label": t("navHome"),
        onClick: () => router && router.navigate("home"),
      },
      el("img", { class: "top-brand-logo", src: "/app/icon.svg", alt: "" }),
      el("span", { text: t("appName") }),
    );

    const backBtn = el(
      "button",
      {
        type: "button",
        class: "top-icon-btn",
        "aria-label": t("navBack"),
        onClick: () => {
          if (typeof window !== "undefined" && window.history) window.history.back();
        },
      },
      createIcon("chevronLeft", { className: "ui-icon ui-icon-sm" }),
    );

    const forwardBtn = el(
      "button",
      {
        type: "button",
        class: "top-icon-btn",
        "aria-label": t("navForward"),
        onClick: () => {
          if (typeof window !== "undefined" && window.history) window.history.forward();
        },
      },
      createIcon("chevronRight", { className: "ui-icon ui-icon-sm" }),
    );

    const homeBtn = el(
      "button",
      {
        type: "button",
        class: "top-icon-btn",
        "aria-label": t("navHome"),
        "aria-current": highlighted === "home" ? "page" : null,
        onClick: () => router && router.navigate("home"),
      },
      createIcon(highlighted === "home" ? "homeFilled" : "home", { className: "ui-icon" }),
    );

    topSearchInputEl = el("input", {
      type: "search",
      class: "top-search-input",
      placeholder: t("searchPlaceholder"),
      "aria-label": t("searchTitle"),
      autocomplete: "off",
      value: prevValue,
      onInput: scheduleTopSuggest,
      onCompositionstart: () => {
        topSearchComposing = true;
      },
      onCompositionend: () => {
        topSearchComposing = false;
        scheduleTopSuggest();
      },
      onKeydown: (ev) => {
        if (!ev) return;
        if (ev.key === "ArrowDown" && topSuggestItems.length > 0) {
          ev.preventDefault();
          topSuggestSelected = (topSuggestSelected + 1) % topSuggestItems.length;
          renderTopSuggestions();
        } else if (ev.key === "ArrowUp" && topSuggestItems.length > 0) {
          ev.preventDefault();
          topSuggestSelected = (topSuggestSelected - 1 + topSuggestItems.length) % topSuggestItems.length;
          renderTopSuggestions();
        } else if (ev.key === "Escape") {
          cancelTopSuggest();
        } else if (ev.key === "Enter") {
          ev.preventDefault();
          const chosen =
            topSuggestSelected >= 0 && topSuggestSelected < topSuggestItems.length
              ? topSuggestItems[topSuggestSelected]
              : topSearchInputEl.value;
          submitTopSearch(chosen);
        }
      },
      onBlur: () => {
        setTimeout(() => {
          if (topSuggestEl) topSuggestEl.hidden = true;
        }, 120);
      },
    });
    if (prevValue) topSearchInputEl.value = prevValue;

    const browseBtn = el(
      "button",
      {
        type: "button",
        class: "top-browse-btn",
        "aria-label": t("navBrowse"),
        "aria-current": highlighted === "browse" ? "page" : null,
        onClick: () => router && router.navigate("browse"),
      },
      createIcon(highlighted === "browse" ? "browseFilled" : "browse", { className: "ui-icon" }),
    );

    topSuggestEl = el("div", {
      class: "top-suggestions",
      role: "listbox",
      "aria-label": t("searchSuggestions"),
      hidden: true,
    });

    const searchShell = el(
      "form",
      {
        class: "top-search-shell",
        role: "search",
        onSubmit: (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
          submitTopSearch(topSearchInputEl ? topSearchInputEl.value : "");
        },
      },
      createIcon("search", { className: "ui-icon ui-icon-sm top-search-icon" }),
      topSearchInputEl,
      el("span", { class: "top-search-divider", "aria-hidden": "true" }),
      browseBtn,
      topSuggestEl,
    );

    const settingsBtn = el(
      "button",
      {
        type: "button",
        class: "top-icon-btn",
        "aria-label": t("navSettings"),
        "aria-current": highlighted === "settings" ? "page" : null,
        onClick: () => router && router.navigate("settings"),
      },
      createIcon("settings", { className: "ui-icon" }),
    );

    topBarEl.append(
      el("div", { class: "top-bar-left" }, brandBtn, backBtn, forwardBtn),
      el("div", { class: "top-bar-center" }, homeBtn, searchShell),
      el("div", { class: "top-bar-right" }, settingsBtn),
    );
  }

  function renderSidebar(activeRoute) {
    if (!sidebarEl) return;
    const highlighted = NAV_PARENT[activeRoute] || activeRoute;
    clear(sidebarEl);

    const header = el(
      "div",
      { class: "sidebar-header" },
      el(
        "button",
        {
          type: "button",
          class: "sidebar-brand",
          "aria-label": t("navLibrary"),
          onClick: cycleLeftMode,
        },
        createIcon(highlighted === "library" ? "libraryFilled" : "library", { className: "ui-icon" }),
        el("span", { class: "sidebar-brand-label", text: t("navLibrary") }),
      ),
      el(
        "button",
        {
          type: "button",
          class: "sidebar-toggle-btn",
          "aria-label": t("sidebarToggle"),
          onClick: cycleLeftMode,
        },
        createIcon("sidebarToggle", { className: "ui-icon ui-icon-sm" }),
      ),
    );

    const pills = el(
      "div",
      { class: "sidebar-pills", role: "group", "aria-label": t("navLibrary") },
      ...SIDEBAR_FILTERS.map((f) =>
        el(
          "button",
          {
            type: "button",
            class: sidebarFilter === f.id ? "sidebar-pill is-active" : "sidebar-pill",
            "aria-pressed": String(sidebarFilter === f.id),
            onClick: () => {
              sidebarFilter = f.id;
              renderSidebar(activeRouteState);
            },
          },
          t(f.label),
        ),
      ),
    );

    const scrollList = el("div", { class: "sidebar-scroll" });

    const showAll = sidebarFilter === "all";
    if (showAll || sidebarFilter === "playlists") {
      scrollList.append(
        el(
          "button",
          {
            type: "button",
            class: "nav-item",
            "aria-current": highlighted === "library" ? "page" : null,
            onClick: () => router && router.navigate("library", { tab: "favorites" }),
          },
          el(
            "span",
            { class: "sidebar-entry-thumb sidebar-entry-thumb-accent" },
            createIcon("heartFilled", { className: "ui-icon ui-icon-sm" }),
          ),
          el(
            "span",
            { class: "sidebar-entry-text" },
            el("span", { class: "sidebar-entry-title", text: t("libraryFavorites") }),
            el("span", { class: "sidebar-entry-sub", text: t("libraryTitle") }),
          ),
        ),
      );

      for (const pl of sidebarPlaylists) {
        const plName = String((pl && pl.name) || "");
        const rawCount =
          pl && pl.track_count !== undefined
            ? pl.track_count
            : pl && pl.tracks !== undefined
              ? pl.tracks
              : null;
        const plCount = rawCount !== null ? Number(rawCount) : null;
        const plCover =
          pl && Array.isArray(pl.cover_urls) && pl.cover_urls.length > 0
            ? pl.cover_urls[0]
            : pl && pl.cover_url
              ? pl.cover_url
              : null;
        scrollList.append(
          el(
            "button",
            {
              type: "button",
              class: "nav-item",
              onClick: () =>
                router && router.navigate("library", { tab: "playlists", playlistId: pl.id }),
            },
            plCover
              ? coverImg(plCover, plName, "sidebar-entry-thumb")
              : el(
                  "span",
                  { class: "sidebar-entry-thumb" },
                  createIcon("playlist", { className: "ui-icon ui-icon-sm" }),
                ),
            el(
              "span",
              { class: "sidebar-entry-text" },
              el("span", { class: "sidebar-entry-title", text: plName }),
              plCount !== null
                ? el("span", {
                    class: "sidebar-entry-sub",
                    text: t("libraryPlaylistTracksCount", { count: plCount }),
                  })
                : null,
            ),
          ),
        );
      }
    }

    if (showAll || sidebarFilter === "podcasts") {
      scrollList.append(
        el(
          "button",
          {
            type: "button",
            class: "nav-item",
            "aria-current": highlighted === "podcasts" ? "page" : null,
            onClick: () => router && router.navigate("podcasts"),
          },
          el(
            "span",
            { class: "sidebar-entry-thumb" },
            createIcon("podcasts", { className: "ui-icon ui-icon-sm" }),
          ),
          el(
            "span",
            { class: "sidebar-entry-text" },
            el("span", { class: "sidebar-entry-title", text: t("navPodcasts") }),
            el("span", { class: "sidebar-entry-sub", text: t("podcastsSubscriptions") }),
          ),
        ),
      );
    }

    if (showAll || sidebarFilter === "books") {
      scrollList.append(
        el(
          "button",
          {
            type: "button",
            class: "nav-item",
            "aria-current": highlighted === "books" ? "page" : null,
            onClick: () => router && router.navigate("books"),
          },
          el(
            "span",
            { class: "sidebar-entry-thumb" },
            createIcon("books", { className: "ui-icon ui-icon-sm" }),
          ),
          el(
            "span",
            { class: "sidebar-entry-text" },
            el("span", { class: "sidebar-entry-title", text: t("navBooks") }),
            el("span", { class: "sidebar-entry-sub", text: t("booksShelf") }),
          ),
        ),
      );
    }

    if (showAll || sidebarFilter === "ratings") {
      scrollList.append(
        el(
          "button",
          {
            type: "button",
            class: "nav-item",
            onClick: () => router && router.navigate("library", { tab: "ratings" }),
          },
          el(
            "span",
            { class: "sidebar-entry-thumb" },
            createIcon("star", { className: "ui-icon ui-icon-sm" }),
          ),
          el(
            "span",
            { class: "sidebar-entry-text" },
            el("span", { class: "sidebar-entry-title", text: t("libraryRatings") }),
            el("span", { class: "sidebar-entry-sub", text: t("libraryHistory") }),
          ),
        ),
      );
      scrollList.append(
        el(
          "button",
          {
            type: "button",
            class: "nav-item",
            onClick: () => router && router.navigate("library", { tab: "history" }),
          },
          el(
            "span",
            { class: "sidebar-entry-thumb" },
            createIcon("clock", { className: "ui-icon ui-icon-sm" }),
          ),
          el(
            "span",
            { class: "sidebar-entry-text" },
            el("span", { class: "sidebar-entry-title", text: t("libraryHistory") }),
          ),
        ),
      );
    }

    sidebarEl.append(header, pills, scrollList);
  }

  function renderNav(activeRoute) {
    activeRouteState = activeRoute || "home";
    const highlighted = NAV_PARENT[activeRouteState] || activeRouteState;
    renderTopBar(activeRouteState);
    renderSidebar(activeRouteState);
    if (tabBarEl) {
      clear(tabBarEl);
      for (const item of MOBILE_TAB_ITEMS) {
        const isActive = item.id === highlighted;
        tabBarEl.append(
          el(
            "button",
            {
              type: "button",
              class: "tab-item",
              "aria-current": isActive ? "page" : null,
              onClick: () => router && router.navigate(item.id),
            },
            createIcon(isActive ? item.activeIcon : item.icon, { className: "ui-icon" }),
            el("span", { text: t(item.label) }),
          ),
        );
      }
    }
    syncLayoutPanels();
  }

  function resetToAuth(messageKey = null) {
    if (handlingAuthReset) return;
    handlingAuthReset = true;
    sessionActive = false;
    try {
      cancelBlacklistLoad();
      cancelSidebarLoad();
      cancelTopSuggest();
      sidebarPlaylists = [];
      sidebarFilter = "all";
      if (topSearchInputEl) topSearchInputEl.value = "";
      if (player && typeof player.setDislikedTracks === "function") {
        player.setDislikedTracks([]);
      }
      if (player) player.clearQueue();
      clearLoadedImages(outletEl);
      clearLoadedImages(barEl);
      clearLoadedImages(drawerEl);
      clearLoadedImages(sidebarEl);
      clearLoadedImages(topBarEl);
      if (sidebarEl) clear(sidebarEl);
      if (topBarEl) clear(topBarEl);
      if (chrome) chrome.reset();
      drawerEl.hidden = true;
      setAuthLayout(false);
      if (router) {
        router.navigate("auth", {}, { skipHash: true });
      } else {
        clear(outletEl);
      }
      if (messageKey && chrome) {
        chrome.showAlertKey(messageKey);
      }
    } finally {
      handlingAuthReset = false;
    }
  }

  api = createApiClient({
    onUnauthorized: () => {
      if (!sessionActive) return;
      resetToAuth("authSessionExpired");
    },
    onAccountChanged: () => {
      if (!sessionActive) return;
      resetToAuth("authAccountChanged");
    },
  });

  sessionActive = api.isAuthenticated();
  player = createPlayer(api);

  function performLogout() {
    sessionActive = false;
    cancelBlacklistLoad();
    cancelSidebarLoad();
    cancelTopSuggest();
    if (player && typeof player.setDislikedTracks === "function") {
      player.setDislikedTracks([]);
    }
    const logoutPromise = Promise.resolve(api.logout())
      .then((res) => {
        if (!disposed && !sessionActive && res && res.confirmed === false && chrome) {
          chrome.showAlertKey("authLogoutPending");
        }
        return res;
      })
      .catch(() => {
        if (!disposed && !sessionActive && chrome) {
          chrome.showAlertKey("authLogoutPending");
        }
        return { confirmed: false };
      });
    resetToAuth(null);
    return logoutPromise;
  }

  function applyInitialDrawerState() {
    if (!chrome) return;
    const width = currentViewportWidth();
    if (width >= 1100 && layoutPrefs.rightOpen) {
      chrome.openDrawerTab("now");
    } else {
      chrome.closeDrawer();
    }
    syncLayoutPanels();
  }

  function onAuthenticated() {
    sessionActive = true;
    setAuthLayout(true);
    loadDislikedBlacklist();
    loadSidebarLibrary();
    const parsed =
      typeof window !== "undefined" && window.location && window.location.hash
        ? parseHashRoute(window.location.hash)
        : { route: "home", params: {} };
    renderNav(parsed.route);
    applyInitialDrawerState();
    if (chrome) chrome.refresh();
    if (router) router.navigate(parsed.route, parsed.params);
  }

  const ctx = {
    api,
    player,
    toastEl,
    getLang,
    t,
    isAuthenticated: isSessionAuthenticated,
    isErrorReportsEnabled: () => errorReportsEnabled,
    setErrorReportsEnabled: (next) => {
      errorReportsEnabled = Boolean(next);
      writeErrorReportsConsent(errorReportsEnabled);
      return errorReportsEnabled;
    },
    logout: performLogout,
    onAuthenticated,
    onDislikeChange: handleDislikeChange,
    onDrawerToggle: (isOpen) => {
      if (currentViewportWidth() >= 1100) {
        layoutPrefs = { ...layoutPrefs, rightOpen: Boolean(isOpen) };
        writeLayoutPrefs(layoutPrefs);
      }
      syncLayoutPanels();
    },
    refreshSidebar: () => loadSidebarLibrary(),
    navigate: (route, params) => {
      if (!isSessionAuthenticated() && route !== "auth") {
        resetToAuth();
        return;
      }
      if (router) router.navigate(route, params);
    },
    onRouteChange: (route) => renderNav(route),
  };

  const routes = {
    auth: mountAuthView,
    home: mountHomeView,
    browse: mountBrowseView,
    search: mountSearchView,
    artist: mountArtistView,
    album: mountAlbumView,
    library: mountLibraryView,
    podcasts: mountPodcastsView,
    books: mountBooksView,
    settings: mountSettingsView,
  };

  router = createRouter(routes, outletEl, ctx);
  chrome = mountPlayerChrome(barEl, drawerEl, ctx);

  function activateBootRoute() {
    sessionActive = true;
    setAuthLayout(true);
    loadDislikedBlacklist();
    loadSidebarLibrary();
    const rawHash =
      typeof window !== "undefined" && window.location && window.location.hash
        ? window.location.hash
        : "";
    const parsed =
      rawHash && !rawHash.startsWith("#/auth")
        ? parseHashRoute(rawHash)
        : { route: "home", params: {} };
    renderNav(parsed.route);
    applyInitialDrawerState();
    if (chrome) chrome.refresh();
    router.navigate(parsed.route, parsed.params);
  }

  function redirectToBootAuth() {
    setAuthLayout(false);
    renderNav("auth");
    if (typeof window !== "undefined" && window.location && window.location.hash !== "#/auth") {
      window.location.hash = "#/auth";
    }
    router.navigate("auth", {}, { skipHash: true });
  }

  if (api.isAuthenticated()) {
    activateBootRoute();
  } else {
    setAuthLayout(false);
    Promise.resolve(api.restoreSession())
      .then((restored) => {
        if (disposed || sessionActive) return;
        if (restored && api.isAuthenticated()) {
          activateBootRoute();
        } else {
          redirectToBootAuth();
          if (typeof api.hasPendingLogout === "function" && api.hasPendingLogout() && chrome) {
            chrome.showAlertKey("authLogoutPending");
          }
        }
      })
      .catch(() => {
        if (disposed || sessionActive) return;
        redirectToBootAuth();
        if (typeof api.hasPendingLogout === "function" && api.hasPendingLogout() && chrome) {
          chrome.showAlertKey("authLogoutPending");
        }
      });
  }

  const offLang = onLangChange(() => {
    const cur = router.current();
    const nextRoute = isSessionAuthenticated() ? cur.route || "home" : "auth";
    renderNav(nextRoute);
    if (chrome) chrome.refresh();
    router.navigate(nextRoute, cur.params, { skipHash: nextRoute === "auth" });
  });

  function onKeyDown(ev) {
    if (!isSessionAuthenticated() || !ev) return;
    if (ev.ctrlKey || ev.metaKey || ev.altKey || isTypingTarget(ev.target)) return;
    if (ev.code === "Space") {
      ev.preventDefault();
      player.togglePlay();
    } else if (ev.code === "ArrowLeft" || ev.key === "ArrowLeft") {
      ev.preventDefault();
      player.skipBy(-10);
    } else if (ev.code === "ArrowRight" || ev.key === "ArrowRight") {
      ev.preventDefault();
      player.skipBy(10);
    } else if (ev.key === "m" || ev.key === "M") {
      ev.preventDefault();
      player.toggleMute();
    }
  }

  let lastViewportWidth = currentViewportWidth();

  function onResize() {
    const nextWidth = currentViewportWidth();
    if (chrome && isSessionAuthenticated()) {
      if (lastViewportWidth >= 1100 && nextWidth < 1100) {
        chrome.closeDrawer();
      } else if (lastViewportWidth < 1100 && nextWidth >= 1100 && layoutPrefs.rightOpen) {
        chrome.openDrawerTab("now");
      }
    }
    lastViewportWidth = nextWidth;
    syncLayoutPanels();
  }

  function onPageShow(ev) {
    if (ev && ev.persisted && !isSessionAuthenticated()) {
      resetToAuth(null);
    }
  }

  const disposeErrorReporter = installClientErrorReporter(
    () => api,
    () => (router && typeof router.current === "function" ? router.current().route : "home"),
    () => errorReportsEnabled,
  );
  document.addEventListener("keydown", onKeyDown);
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("resize", onResize);
    window.addEventListener("pageshow", onPageShow);
  }
  window.addEventListener("pagehide", (ev) => {
    if (ev && ev.persisted) return;
    disposed = true;
    cancelBlacklistLoad();
    cancelSidebarLoad();
    cancelTopSuggest();
    cancelPendingCovers();
    disposeErrorReporter();
    document.removeEventListener("keydown", onKeyDown);
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("resize", onResize);
      window.removeEventListener("pageshow", onPageShow);
    }
    offLang();
    if (chrome) chrome.dispose();
    if (router) router.dispose();
    player.dispose();
    api.dispose();
  });

  registerServiceWorker();
}

bootstrap();
