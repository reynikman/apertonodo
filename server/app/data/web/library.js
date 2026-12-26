/**
 * Library view: Favorites, Playlists CRUD + reorder, Ratings (1-5 + dislike), History + pause/clear.
 */

import { clear, coverImg, el, fmtTime, once } from "./dom.js";
import { t } from "./i18n.js";

const TABS = ["favorites", "playlists", "ratings", "history"];
const DEFAULT_PAUSE_HOURS = 3;

function toQueueItem(track) {
  return {
    kind: "track",
    id: String(track.id),
    title: String(track.title || ""),
    subtitle: String(track.artist || ""),
    artworkUrl: track.artwork_url || track.artworkUrl || null,
    durationMs: Number(track.duration_ms || track.durationMs || 0),
  };
}

function formatDuration(track) {
  const ms = Number(track && (track.duration_ms ?? track.durationMs) ? (track.duration_ms ?? track.durationMs) : 0);
  if (!Number.isFinite(ms) || ms <= 0) return "";
  return fmtTime(ms / 1000);
}

function formatTimestamp(value) {
  if (!value) return "";
  const ts = Date.parse(String(value));
  if (!Number.isFinite(ts)) return String(value);
  return new Date(ts).toISOString().slice(0, 16).replace("T", " ");
}

function errorText(err) {
  const status = err && typeof err.status === "number" ? err.status : 0;
  if (status === 401) return t("errorUnauthorized");
  if (status === 403) return t("errorForbidden");
  if (status === 404) return t("errorNotFound");
  if (status === 429) {
    return err.retryAfter
      ? t("errorRateLimitedSeconds", { seconds: err.retryAfter })
      : t("errorRateLimited");
  }
  if (status === 503) return t("errorServiceUnavailable");
  if (status === 0 && err && err.code !== "aborted") return t("errorNetwork");
  return t("errorUnknown");
}

function playlistTrackCount(pl) {
  if (!pl) return 0;
  if (typeof pl.track_count === "number") return pl.track_count;
  if (typeof pl.tracks === "number") return pl.tracks;
  if (Array.isArray(pl.tracks)) return pl.tracks.length;
  return 0;
}

function extractTracks(res) {
  if (Array.isArray(res)) return res;
  if (res && Array.isArray(res.tracks)) return res.tracks;
  if (res && Array.isArray(res.items)) return res.items;
  if (res && Array.isArray(res.ratings)) return res.ratings;
  return [];
}

function extractPlaylists(res) {
  if (Array.isArray(res)) return res;
  if (res && Array.isArray(res.playlists)) return res.playlists;
  return [];
}

export function renderRatingControls({ track, stars = 0, disliked = false, onRate = null, disabled = false }) {
  const activeStars = disliked ? 0 : Math.max(0, Math.min(5, Number(stars) || 0));
  const isDisliked = Boolean(disliked);

  const starButtons = [1, 2, 3, 4, 5].map((value) => {
    const filled = !isDisliked && activeStars >= value;
    const btn = el(
      "button",
      {
        type: "button",
        class: `rating-star${filled ? " is-filled" : ""}`,
        disabled,
        dataset: { rateTrackId: track.id, rateStars: String(value) },
        "aria-label": t("libraryRateStars", { stars: value }),
        "aria-pressed": String(!isDisliked && activeStars === value),
      },
      filled ? "★" : "☆",
    );
    if (onRate) {
      btn.addEventListener("click", once(btn, () => onRate(value, false)));
    }
    return btn;
  });

  const dislikeBtn = el(
    "button",
    {
      type: "button",
      class: "rating-dislike",
      disabled,
      dataset: { dislikeTrackId: track.id },
      "aria-label": t(isDisliked ? "libraryUndislike" : "libraryDislike"),
      "aria-pressed": String(isDisliked),
    },
    t(isDisliked ? "libraryUndislike" : "libraryDislike"),
  );
  if (onRate) {
    dislikeBtn.addEventListener("click", once(dislikeBtn, () => onRate(0, !isDisliked)));
  }

  const clearBtn = el(
    "button",
    {
      type: "button",
      class: "btn-ghost rating-clear",
      disabled,
      dataset: { clearRatingTrackId: track.id },
      "aria-label": t("libraryClearRating"),
    },
    t("libraryClearRating"),
  );
  if (onRate) {
    clearBtn.addEventListener("click", once(clearBtn, () => onRate(0, false)));
  }

  return el("div", { class: "rating-controls", role: "group", "aria-label": String(track.title || "") }, ...starButtons, dislikeBtn, clearBtn);
}

export function openAddToPlaylistDialog({ root, api, track, onDone = null, onError = null }) {
  let closed = false;
  const backdrop = el("div", { class: "library-dialog-backdrop", role: "dialog", "aria-modal": "true" });

  function close() {
    if (closed) return;
    closed = true;
    if (typeof backdrop.remove === "function") {
      backdrop.remove();
    } else if (root && Array.isArray(root.children)) {
      root.children = root.children.filter((c) => c !== backdrop);
    }
  }

  const listWrap = el("div", { class: "playlist-picker-list" }, el("p", { class: "loading-state", text: t("stateLoading") }));
  const closeBtn = el("button", { type: "button", class: "btn-ghost", onClick: close }, t("stateClose"));
  const dialog = el(
    "div",
    { class: "library-dialog" },
    el(
      "div",
      { class: "library-dialog-header" },
      el("h2", { class: "section-title", text: t("libraryPlaylistAddTrack") }),
      closeBtn,
    ),
    el("div", { class: "track-artist", text: String(track.title || "") }),
    listWrap,
  );
  backdrop.append(dialog);
  root.append(backdrop);

  (async () => {
    try {
      const res = await api.getPlaylists();
      if (closed) return;
      const items = extractPlaylists(res);
      clear(listWrap);
      if (!items.length) {
        listWrap.append(el("p", { class: "empty-state", text: t("libraryPlaylistsEmpty") }));
        return;
      }
      for (const pl of items) {
        const pickBtn = el(
          "button",
          {
            type: "button",
            class: "playlist-picker-item",
            dataset: { pickPlaylistId: pl.id },
          },
          el("span", null, String(pl.name || "")),
          el("span", { class: "playlist-count", text: t("libraryPlaylistTracksCount", { count: playlistTrackCount(pl) }) }),
        );
        pickBtn.addEventListener(
          "click",
          once(pickBtn, async () => {
            try {
              await api.addPlaylistTrack(pl.id, track.id);
              close();
              if (onDone) onDone(pl);
            } catch (err) {
              close();
              if (onError) onError(err);
            }
          }),
        );
        listWrap.append(pickBtn);
      }
    } catch (err) {
      if (closed) return;
      clear(listWrap);
      listWrap.append(el("p", { class: "note error", text: errorText(err) }));
      if (onError) onError(err);
    }
  })();

  return { close };
}

export function mountLibraryView(root, ctx = {}, params = {}) {
  const api = ctx && ctx.api ? ctx.api : null;
  const player = ctx && ctx.player ? ctx.player : null;
  const onDislikeChange = ctx && typeof ctx.onDislikeChange === "function" ? ctx.onDislikeChange : null;
  let activeTab = TABS.includes(params && params.tab) ? params.tab : "favorites";
  let disposed = false;
  let controller = null;
  let openDialog = null;

  let loading = false;
  let noteText = "";
  let noteKind = "";

  let favorites = [];
  let favSort = "added_desc";
  let favExcludeDisliked = false;
  let favMinStars = null;
  let playlists = [];
  let activePlaylist = null;
  let playlistSeq = 0;
  const mutatingPlaylistIds = new Set();
  let confirmDeletePlaylist = false;
  let ratings = [];
  let ratingsDisliked = false;
  let ratingsMinStars = 1;
  let ratingsSort = "stars_desc";
  const ratingsByTrackId = new Map();
  const ratingSeqByTrackId = new Map();
  const ratingAppliedSeqByTrackId = new Map();
  let historyItems = [];
  let historyPause = { paused: false, until: null };
  let pauseTimer = null;
  let confirmClearHistory = false;

  const MAX_TIMEOUT_MS = 2147483647;

  function setNote(message, kind = "") {
    noteText = message || "";
    noteKind = kind || "";
  }

  function clearPauseTimer() {
    if (pauseTimer !== null) {
      clearTimeout(pauseTimer);
      pauseTimer = null;
    }
  }

  function isHistoryPauseActive(pauseState = historyPause, now = Date.now()) {
    if (!pauseState || !pauseState.paused) return false;
    if (!pauseState.until) return true;
    const ts = Date.parse(String(pauseState.until));
    if (!Number.isFinite(ts)) return true;
    return ts > now;
  }

  function schedulePauseExpiry() {
    clearPauseTimer();
    if (disposed || !historyPause.paused || !historyPause.until) return;
    const ts = Date.parse(String(historyPause.until));
    if (!Number.isFinite(ts)) return;
    const remaining = ts - Date.now();
    if (remaining <= 0) {
      historyPause = { paused: false, until: null };
      return;
    }
    const waitMs = Math.min(remaining, MAX_TIMEOUT_MS);
    pauseTimer = setTimeout(() => {
      pauseTimer = null;
      if (disposed) return;
      if (!isHistoryPauseActive()) {
        historyPause = { paused: false, until: null };
        if (activeTab === "history") render();
      } else {
        schedulePauseExpiry();
      }
    }, waitMs);
    if (pauseTimer && typeof pauseTimer.unref === "function") {
      pauseTimer.unref();
    }
  }

  function setHistoryPauseState(raw) {
    const next = {
      paused: Boolean(raw && raw.paused),
      until: raw && raw.until ? raw.until : null,
    };
    if (!isHistoryPauseActive(next)) {
      historyPause = { paused: false, until: null };
      clearPauseTimer();
      return;
    }
    historyPause = next;
    schedulePauseExpiry();
  }

  function getTrackRating(track) {
    const id = String(track.id);
    if (ratingsByTrackId.has(id)) return ratingsByTrackId.get(id);
    return {
      stars: Number(track.stars) || 0,
      disliked: Boolean(track.disliked),
    };
  }

  function notifyDislike(track, disliked) {
    if (onDislikeChange) {
      onDislikeChange(track, Boolean(disliked));
    } else if (player && typeof player.markDisliked === "function") {
      player.markDisliked(track, Boolean(disliked));
    }
  }

  function sortRatingsList(list) {
    const copy = [...list];
    const norm = (v) => String(v || "").toLowerCase();
    const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
    copy.sort((a, b) => {
      if (ratingsSort === "stars_desc") {
        const ds = (Number(b.stars) || 0) - (Number(a.stars) || 0);
        if (ds !== 0) return ds;
      } else if (ratingsSort === "title_asc") {
        const dt = cmp(norm(a.title), norm(b.title));
        if (dt !== 0) return dt;
      } else if (ratingsSort === "artist_asc") {
        const da = cmp(norm(a.artist), norm(b.artist));
        if (da !== 0) return da;
      }
      const ta = Date.parse(String(a.rated_at || "")) || 0;
      const tb = Date.parse(String(b.rated_at || "")) || 0;
      return tb - ta;
    });
    return copy;
  }

  function applyRatingState(track, stars, disliked) {
    const id = String(track.id);
    const isDisliked = Boolean(disliked);
    notifyDislike(track, isDisliked);
    if (stars === 0 && !isDisliked) {
      ratingsByTrackId.delete(id);
      ratings = ratings.filter((row) => String(row.id) !== id);
    } else {
      ratingsByTrackId.set(id, { stars, disliked: isDisliked });
      const removeFromRatings =
        (ratingsDisliked && !isDisliked) ||
        (!ratingsDisliked && (isDisliked || stars < ratingsMinStars));
      if (removeFromRatings) {
        ratings = ratings.filter((row) => String(row.id) !== id);
      } else {
        const idx = ratings.findIndex((row) => String(row.id) === id);
        if (idx >= 0) {
          ratings = sortRatingsList(
            ratings.map((row, i) => (i === idx ? { ...row, stars, disliked: isDisliked } : row)),
          );
        } else {
          ratings = sortRatingsList([...ratings, { ...track, stars, disliked: isDisliked }]);
        }
      }
    }
    const removeFromFavorites =
      (favExcludeDisliked && isDisliked) ||
      (favMinStars !== null && (isDisliked || stars < favMinStars));
    if (removeFromFavorites) {
      favorites = favorites.filter((row) => String(row.id) !== id);
    }
  }

  async function submitTrackRating(track, stars, disliked) {
    if (!api || typeof api.setRating !== "function") return;
    const id = String(track.id);
    const seq = (ratingSeqByTrackId.get(id) || 0) + 1;
    ratingSeqByTrackId.set(id, seq);
    try {
      await api.setRating(track.id, stars, disliked);
      if (disposed) return;
      const appliedSeq = ratingAppliedSeqByTrackId.get(id) || 0;
      if (seq <= appliedSeq) return;
      ratingAppliedSeqByTrackId.set(id, seq);
      applyRatingState(track, stars, disliked);
      if (ratingSeqByTrackId.get(id) === seq) setNote(t("stateSaved"), "ok");
      render();
    } catch (err) {
      if (disposed || ratingSeqByTrackId.get(id) !== seq) return;
      setNote(errorText(err), "error");
      render();
    }
  }

  function isViewingPlaylistId(playlistId) {
    return (
      !disposed &&
      activeTab === "playlists" &&
      !loading &&
      Boolean(activePlaylist) &&
      activePlaylist.id === playlistId
    );
  }

  function isViewingPlaylist(playlistId, seq) {
    return isViewingPlaylistId(playlistId) && playlistSeq === seq;
  }

  function reorderTracksByIds(tracks, orderedIds) {
    const byId = new Map();
    for (const row of tracks) {
      if (byId.has(row.id)) return null;
      byId.set(row.id, row);
    }
    if (byId.size !== orderedIds.length) return null;
    const reordered = [];
    for (const id of orderedIds) {
      if (!byId.has(id)) return null;
      reordered.push(byId.get(id));
    }
    return reordered;
  }

  function closeDialog() {
    if (openDialog) {
      openDialog.close();
      openDialog = null;
    }
  }

  function nextSignal() {
    if (controller) controller.abort();
    controller = typeof AbortController === "function" ? new AbortController() : null;
    return controller ? controller.signal : undefined;
  }

  function playTracks(tracks, startIndex = 0) {
    if (!player || typeof player.playQueue !== "function") return;
    const playable = tracks.filter((tr) => tr && tr.id && tr.playable !== false && !tr.missing);
    if (!playable.length) return;
    const target = tracks[startIndex];
    const idx = Math.max(0, playable.findIndex((tr) => target && tr.id === target.id));
    player.playQueue(playable.map(toQueueItem), idx);
  }

  function openPicker(track) {
    if (!api || !track || !track.id) return;
    closeDialog();
    openDialog = openAddToPlaylistDialog({
      root,
      api,
      track,
      onDone: () => {
        if (disposed) return;
        setNote(t("stateSaved"), "ok");
        render();
      },
      onError: (err) => {
        if (disposed) return;
        setNote(errorText(err), "error");
        render();
      },
    });
  }

  async function loadTab(tab = activeTab) {
    if (!api) {
      loading = false;
      render();
      return;
    }
    loading = true;
    setNote("");
    confirmDeletePlaylist = false;
    confirmClearHistory = false;
    if (tab !== "history") clearPauseTimer();
    if (tab === "playlists") playlistSeq += 1;
    render();
    const signal = nextSignal();
    try {
      if (tab === "favorites") {
        const favParams = { sort: favSort };
        if (favExcludeDisliked) favParams.exclude_disliked = true;
        if (favMinStars !== null) favParams.min_stars = favMinStars;
        const res = await api.getFavorites(favParams, { signal });
        if (disposed || activeTab !== "favorites") return;
        favorites = extractTracks(res);
        if (favorites.length && typeof api.ratingsOf === "function") {
          try {
            const ids = favorites.map((tr) => tr.id).filter(Boolean);
            const rRes = await api.ratingsOf(ids);
            if (disposed || activeTab !== "favorites") return;
            const map = rRes && rRes.ratings && typeof rRes.ratings === "object" ? rRes.ratings : {};
            for (const id of ids) {
              const sid = String(id);
              if (ratingSeqByTrackId.has(sid)) continue;
              const entry = map[sid];
              if (entry) {
                ratingsByTrackId.set(sid, {
                  stars: Number(entry.stars) || 0,
                  disliked: Boolean(entry.disliked),
                });
              }
            }
          } catch {
            // Optional enrichment; favorites still render without ratingsOf.
          }
        }
      } else if (tab === "playlists") {
        const reqSeq = playlistSeq;
        const res = await api.getPlaylists({ signal });
        if (disposed || activeTab !== "playlists" || playlistSeq !== reqSeq) return;
        playlists = extractPlaylists(res);
        activePlaylist = null;
      } else if (tab === "ratings") {
        const rParams = {
          disliked: ratingsDisliked,
          sort: ratingsSort,
        };
        if (!ratingsDisliked) {
          rParams.min_stars = ratingsMinStars;
        }
        const res = await api.getRatings(rParams, { signal });
        if (disposed || activeTab !== "ratings") return;
        ratings = extractTracks(res);
        for (const row of ratings) {
          const sid = String(row.id);
          if (ratingSeqByTrackId.has(sid)) continue;
          ratingsByTrackId.set(sid, {
            stars: Number(row.stars) || 0,
            disliked: Boolean(row.disliked),
          });
        }
      } else if (tab === "history") {
        const [histRes, pauseRes] = await Promise.all([
          api.getHistory({ signal }),
          typeof api.getHistoryPause === "function"
            ? api.getHistoryPause({ signal })
            : Promise.resolve({ paused: false, until: null }),
        ]);
        if (disposed || activeTab !== "history") return;
        historyItems = extractTracks(histRes);
        setHistoryPauseState(pauseRes);
      }
      loading = false;
      render();
    } catch (err) {
      if (disposed || (err && err.name === "AbortError")) return;
      loading = false;
      setNote(errorText(err), "error");
      render();
    }
  }

  async function openPlaylist(id) {
    if (!api || !id) return;
    loading = true;
    confirmDeletePlaylist = false;
    setNote("");
    const reqSeq = ++playlistSeq;
    render();
    const signal = nextSignal();
    try {
      const res = await api.getPlaylist(id, { signal });
      if (disposed || activeTab !== "playlists" || playlistSeq !== reqSeq) return;
      const meta = res && res.playlist ? res.playlist : res;
      activePlaylist = {
        id: String((meta && meta.id) || id),
        name: String((meta && meta.name) || ""),
        tracks: extractTracks(res),
      };
      loading = false;
      render();
    } catch (err) {
      if (disposed || playlistSeq !== reqSeq || (err && err.name === "AbortError")) return;
      loading = false;
      setNote(errorText(err), "error");
      render();
    }
  }

  async function movePlaylistTrack(fromIdx, toIdx) {
    if (!activePlaylist || !api || typeof api.reorderPlaylist !== "function") return;
    const targetId = activePlaylist.id;
    const reqSeq = playlistSeq;
    if (mutatingPlaylistIds.has(targetId)) return;
    const list = activePlaylist.tracks;
    if (toIdx < 0 || toIdx >= list.length || fromIdx === toIdx) return;
    const next = [...list];
    const [moved] = next.splice(fromIdx, 1);
    next.splice(toIdx, 0, moved);
    const nextIds = next.map((tr) => tr.id);
    mutatingPlaylistIds.add(targetId);
    render();
    try {
      await api.reorderPlaylist(targetId, nextIds);
      if (!isViewingPlaylistId(targetId)) return;
      const updated = playlistSeq === reqSeq ? next : reorderTracksByIds(activePlaylist.tracks, nextIds);
      if (updated) activePlaylist.tracks = updated;
      setNote(t("stateSaved"), "ok");
    } catch (err) {
      if (!isViewingPlaylistId(targetId)) return;
      setNote(errorText(err), "error");
    } finally {
      mutatingPlaylistIds.delete(targetId);
      if (isViewingPlaylistId(targetId)) render();
    }
  }

  function renderTabs() {
    const items = [
      { id: "favorites", key: "libraryFavorites" },
      { id: "playlists", key: "libraryPlaylists" },
      { id: "ratings", key: "libraryRatings" },
      { id: "history", key: "libraryHistory" },
    ];
    return el(
      "div",
      { class: "library-tabs", role: "tablist", "aria-label": t("libraryTitle") },
      ...items.map((item) =>
        el(
          "button",
          {
            type: "button",
            role: "tab",
            class: "library-tab",
            dataset: { tab: item.id },
            "aria-selected": String(activeTab === item.id),
            onClick: () => {
              if (activeTab === item.id && !activePlaylist) return;
              activeTab = item.id;
              activePlaylist = null;
              loadTab(item.id);
            },
          },
          t(item.key),
        ),
      ),
    );
  }

  function renderFavorites() {
    const sortSelect = el(
      "select",
      {
        class: "library-filter-select",
        dataset: { filter: "favorites-sort" },
        "aria-label": t("librarySortLabel"),
        onChange: (ev) => {
          favSort = String((ev && ev.target && ev.target.value) || "added_desc");
          loadTab("favorites");
        },
      },
      el("option", { value: "added_desc", selected: favSort === "added_desc" }, t("librarySortRecent")),
      el("option", { value: "added_asc", selected: favSort === "added_asc" }, t("librarySortOldest")),
      el("option", { value: "title_asc", selected: favSort === "title_asc" }, t("librarySortTitle")),
      el("option", { value: "artist_asc", selected: favSort === "artist_asc" }, t("librarySortArtist")),
    );
    sortSelect.value = favSort;

    const minStarsSelect = el(
      "select",
      {
        class: "library-filter-select",
        dataset: { filter: "favorites-min-stars" },
        "aria-label": t("libraryFilterAllStars"),
        onChange: (ev) => {
          const raw = ev && ev.target ? String(ev.target.value || "") : "";
          favMinStars = raw ? Number(raw) : null;
          loadTab("favorites");
        },
      },
      el("option", { value: "", selected: favMinStars === null }, t("libraryFilterAllStars")),
      el("option", { value: "4", selected: favMinStars === 4 }, t("libraryFilterStarsPlus", { stars: 4 })),
      el("option", { value: "5", selected: favMinStars === 5 }, t("libraryFilterStarsPlus", { stars: 5 })),
    );
    minStarsSelect.value = favMinStars !== null ? String(favMinStars) : "";

    const excludeCheck = el("input", {
      type: "checkbox",
      dataset: { filter: "favorites-exclude-disliked" },
      checked: favExcludeDisliked,
      onChange: (ev) => {
        favExcludeDisliked = Boolean(ev && ev.target ? ev.target.checked : !favExcludeDisliked);
        loadTab("favorites");
      },
    });
    excludeCheck.checked = favExcludeDisliked;

    const filtersBar = el(
      "div",
      { class: "library-filters" },
      sortSelect,
      minStarsSelect,
      el("label", { class: "library-filter-check" }, excludeCheck, el("span", null, t("libraryFilterExcludeDisliked"))),
    );

    if (!favorites.length) {
      return el(
        "div",
        null,
        el("div", { class: "library-toolbar" }, filtersBar),
        el("p", { class: "empty-state", text: t("libraryFavoritesEmpty") }),
      );
    }
    const playAllBtn = el(
      "button",
      {
        type: "button",
        class: "btn-primary",
        dataset: { action: "play-favorites" },
        onClick: () => playTracks(favorites, 0),
      },
      t("artistPlayAll"),
    );

    const rows = favorites.map((track, idx) => {
      const removeBtn = el(
        "button",
        {
          type: "button",
          class: "btn-ghost btn-danger",
          dataset: { removeFavoriteId: track.id },
          "aria-label": t("libraryRemoveFavorite"),
        },
        t("libraryRemoveFavorite"),
      );
      removeBtn.addEventListener(
        "click",
        once(removeBtn, async () => {
          if (!api || typeof api.removeFavorite !== "function") return;
          try {
            await api.removeFavorite(track.id);
            if (disposed) return;
            favorites = favorites.filter((row) => row.id !== track.id);
            setNote(t("stateSaved"), "ok");
            render();
          } catch (err) {
            if (disposed) return;
            setNote(errorText(err), "error");
            render();
          }
        }),
      );

      const dur = formatDuration(track);
      const trackRating = getTrackRating(track);
      return el(
        "div",
        { class: "library-row", dataset: { trackId: track.id } },
        coverImg(track.artwork_url || track.artworkUrl, track.title),
        el(
          "div",
          { class: "library-row-meta" },
          el("div", { class: "track-title library-row-title", text: String(track.title || "") }),
          el("div", { class: "track-artist library-row-subtitle", text: String(track.artist || "") }),
        ),
        dur ? el("span", { class: "mono-time", text: dur }) : null,
        renderRatingControls({
          track,
          stars: trackRating.stars,
          disliked: trackRating.disliked,
          onRate: (stars, disliked) => submitTrackRating(track, stars, disliked),
        }),
        el(
          "div",
          { class: "library-row-actions" },
          el(
            "button",
            {
              type: "button",
              class: "btn-primary",
              disabled: track.playable === false,
              "aria-label": t("trackPlay"),
              onClick: () => playTracks(favorites, idx),
            },
            "▶",
          ),
          el(
            "button",
            {
              type: "button",
              class: "btn-ghost",
              dataset: { addToPlaylistId: track.id },
              onClick: () => openPicker(track),
            },
            t("libraryPlaylistAddTrack"),
          ),
          removeBtn,
        ),
      );
    });

    return el(
      "div",
      null,
      el("div", { class: "library-toolbar" }, playAllBtn, filtersBar),
      el("div", { class: "library-list" }, ...rows),
    );
  }

  function renderPlaylistDetail() {
    const pl = activePlaylist;
    const plId = pl.id;
    const plSeq = playlistSeq;
    const isBusy = mutatingPlaylistIds.has(plId);
    const backBtn = el(
      "button",
      {
        type: "button",
        class: "btn-ghost",
        dataset: { action: "playlist-back" },
        onClick: () => {
          activePlaylist = null;
          confirmDeletePlaylist = false;
          loadTab("playlists");
        },
      },
      t("stateBack"),
    );

    const renameInput = el("input", {
      type: "text",
      name: "playlistName",
      value: pl.name,
      maxlength: "100",
      required: true,
      placeholder: t("libraryPlaylistName"),
      "aria-label": t("libraryPlaylistName"),
    });
    const renameBtn = el("button", { type: "submit" }, t("libraryPlaylistRename"));
    const renameForm = el(
      "form",
      {
        class: "library-form",
        dataset: { form: "rename-playlist" },
        onSubmit: async (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
          const nextName = String(renameInput.value || "").trim();
          if (!nextName || !api || typeof api.renamePlaylist !== "function") return;
          renameBtn.disabled = true;
          try {
            await api.renamePlaylist(plId, nextName);
            if (disposed) return;
            playlists = playlists.map((row) => (row.id === plId ? { ...row, name: nextName } : row));
            if (!isViewingPlaylist(plId, plSeq)) return;
            activePlaylist.name = nextName;
            setNote(t("stateSaved"), "ok");
            render();
          } catch (err) {
            if (!isViewingPlaylist(plId, plSeq)) return;
            setNote(errorText(err), "error");
            render();
          } finally {
            renameBtn.disabled = false;
          }
        },
      },
      renameInput,
      renameBtn,
    );

    const deleteTriggerBtn = el(
      "button",
      {
        type: "button",
        class: "btn-danger",
        dataset: { action: "delete-playlist" },
        onClick: () => {
          confirmDeletePlaylist = true;
          render();
        },
      },
      t("libraryPlaylistDelete"),
    );

    let confirmBar = null;
    if (confirmDeletePlaylist) {
      const confirmBtn = el(
        "button",
        {
          type: "button",
          class: "btn-danger",
          dataset: { action: "confirm-delete-playlist" },
        },
        t("stateConfirm"),
      );
      confirmBtn.addEventListener(
        "click",
        once(confirmBtn, async () => {
          if (!api || typeof api.deletePlaylist !== "function") return;
          try {
            await api.deletePlaylist(plId);
            if (disposed) return;
            playlists = playlists.filter((row) => row.id !== plId);
            if (isViewingPlaylist(plId, plSeq)) {
              activePlaylist = null;
              confirmDeletePlaylist = false;
              playlistSeq += 1;
              setNote(t("stateSaved"), "ok");
              render();
            } else if (!loading && activeTab === "playlists" && !activePlaylist) {
              render();
            }
          } catch (err) {
            if (!isViewingPlaylist(plId, plSeq)) return;
            setNote(errorText(err), "error");
            render();
          }
        }),
      );
      const cancelBtn = el(
        "button",
        {
          type: "button",
          class: "btn-ghost",
          onClick: () => {
            confirmDeletePlaylist = false;
            render();
          },
        },
        t("stateCancel"),
      );
      confirmBar = el(
        "div",
        { class: "library-confirm", role: "alertdialog" },
        el("span", { class: "library-confirm-text", text: `${t("libraryPlaylistDelete")}: ${pl.name}?` }),
        confirmBtn,
        cancelBtn,
      );
    }

    async function handleExport(format) {
      if (!api || typeof api.exportPlaylist !== "function") return;
      try {
        const result = await api.exportPlaylist(plId, format);
        if (disposed) return;
        const filename =
          (result && result.filename) || `playlist.${format === "xspf" ? "xspf" : "m3u8"}`;
        const blob = result ? result.blob : null;
        if (
          blob &&
          typeof URL !== "undefined" &&
          typeof URL.createObjectURL === "function" &&
          typeof document !== "undefined" &&
          typeof document.createElement === "function"
        ) {
          const url = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = url;
          link.download = filename;
          if (link.setAttribute) {
            link.setAttribute("href", url);
            link.setAttribute("download", filename);
          }
          if (document.body && typeof document.body.append === "function") {
            document.body.append(link);
          }
          if (typeof link.click === "function") link.click();
          if (typeof link.remove === "function") link.remove();
          if (typeof URL.revokeObjectURL === "function") URL.revokeObjectURL(url);
        }
        setNote(t("libraryPlaylistExported", { filename }), "ok");
        render();
      } catch (err) {
        if (disposed) return;
        setNote(errorText(err), "error");
        render();
      }
    }

    const exportM3uBtn = el(
      "button",
      {
        type: "button",
        class: "btn-ghost",
        dataset: { action: "export-m3u" },
        "aria-label": t("libraryPlaylistExportM3u"),
      },
      t("libraryPlaylistExportM3u"),
    );
    exportM3uBtn.addEventListener("click", once(exportM3uBtn, () => handleExport("m3u")));

    const exportXspfBtn = el(
      "button",
      {
        type: "button",
        class: "btn-ghost",
        dataset: { action: "export-xspf" },
        "aria-label": t("libraryPlaylistExportXspf"),
      },
      t("libraryPlaylistExportXspf"),
    );
    exportXspfBtn.addEventListener("click", once(exportXspfBtn, () => handleExport("xspf")));

    const exportGroup = el("div", { class: "playlist-export-group" }, exportM3uBtn, exportXspfBtn);

    const playAllBtn = pl.tracks.length
      ? el(
          "button",
          {
            type: "button",
            class: "btn-primary",
            onClick: () => playTracks(pl.tracks, 0),
          },
          t("artistPlayAll"),
        )
      : null;

    const listEl = pl.tracks.length
      ? el(
          "div",
          { class: "library-list" },
          ...pl.tracks.map((track, idx) => {
            const upBtn = el(
              "button",
              {
                type: "button",
                class: "btn-ghost",
                disabled: isBusy || idx === 0,
                dataset: { moveUpTrackId: track.id },
                "aria-label": t("libraryPlaylistMoveUp"),
              },
              "↑",
            );
            upBtn.addEventListener("click", once(upBtn, () => movePlaylistTrack(idx, idx - 1)));

            const downBtn = el(
              "button",
              {
                type: "button",
                class: "btn-ghost",
                disabled: isBusy || idx === pl.tracks.length - 1,
                dataset: { moveDownTrackId: track.id },
                "aria-label": t("libraryPlaylistMoveDown"),
              },
              "↓",
            );
            downBtn.addEventListener("click", once(downBtn, () => movePlaylistTrack(idx, idx + 1)));

            const removeBtn = el(
              "button",
              {
                type: "button",
                class: "btn-ghost btn-danger",
                disabled: isBusy,
                dataset: { removePlaylistTrackId: track.id },
                "aria-label": t("libraryPlaylistRemoveTrack"),
              },
              t("libraryPlaylistRemoveTrack"),
            );
            removeBtn.addEventListener(
              "click",
              once(removeBtn, async () => {
                if (!api || typeof api.removePlaylistTrack !== "function" || mutatingPlaylistIds.has(plId)) return;
                mutatingPlaylistIds.add(plId);
                render();
                try {
                  await api.removePlaylistTrack(plId, track.id);
                  if (!isViewingPlaylistId(plId)) return;
                  activePlaylist.tracks = activePlaylist.tracks.filter((row) => row.id !== track.id);
                  setNote(t("stateSaved"), "ok");
                } catch (err) {
                  if (!isViewingPlaylistId(plId)) return;
                  setNote(errorText(err), "error");
                } finally {
                  mutatingPlaylistIds.delete(plId);
                  if (isViewingPlaylistId(plId)) render();
                }
              }),
            );

            const dur = formatDuration(track);
            return el(
              "div",
              { class: "library-row", dataset: { playlistTrackId: track.id } },
              coverImg(track.artwork_url || track.artworkUrl, track.title),
              el(
                "div",
                { class: "library-row-meta" },
                el("div", { class: "track-title library-row-title", text: String(track.title || "") }),
                el("div", { class: "track-artist library-row-subtitle", text: String(track.artist || "") }),
              ),
              dur ? el("span", { class: "mono-time", text: dur }) : null,
              el(
                "div",
                { class: "library-row-actions" },
                el(
                  "button",
                  {
                    type: "button",
                    class: "btn-primary",
                    disabled: track.playable === false || Boolean(track.missing),
                    "aria-label": t("trackPlay"),
                    onClick: () => playTracks(pl.tracks, idx),
                  },
                  "▶",
                ),
                upBtn,
                downBtn,
                removeBtn,
              ),
            );
          }),
        )
      : el("p", { class: "empty-state", text: t("stateEmpty") });

    return el(
      "div",
      null,
      el(
        "div",
        { class: "playlist-header" },
        backBtn,
        el("h2", { class: "section-title", text: pl.name }),
        playAllBtn,
        exportGroup,
        deleteTriggerBtn,
      ),
      confirmBar,
      renameForm,
      listEl,
    );
  }

  function renderPlaylists() {
    if (activePlaylist) return renderPlaylistDetail();

    const nameInput = el("input", {
      type: "text",
      name: "playlistName",
      maxlength: "100",
      required: true,
      placeholder: t("libraryPlaylistName"),
      "aria-label": t("libraryPlaylistName"),
    });
    const createBtn = el("button", { type: "submit", class: "btn-primary" }, t("libraryPlaylistCreate"));
    const createForm = el(
      "form",
      {
        class: "library-form",
        dataset: { form: "create-playlist" },
        onSubmit: async (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
          const name = String(nameInput.value || "").trim();
          if (!name || !api || typeof api.createPlaylist !== "function") return;
          createBtn.disabled = true;
          try {
            const created = await api.createPlaylist(name);
            if (disposed) return;
            nameInput.value = "";
            if (created && created.id) {
              playlists = [...playlists, created];
            } else {
              await loadTab("playlists");
              return;
            }
            setNote(t("stateSaved"), "ok");
            render();
          } catch (err) {
            if (disposed) return;
            setNote(errorText(err), "error");
            render();
          } finally {
            createBtn.disabled = false;
          }
        },
      },
      nameInput,
      createBtn,
    );

    const grid = playlists.length
      ? el(
          "div",
          { class: "playlist-grid" },
          ...playlists.map((pl) =>
            el(
              "button",
              {
                type: "button",
                class: "playlist-card",
                dataset: { openPlaylistId: pl.id },
                onClick: () => openPlaylist(pl.id),
              },
              el("span", { class: "track-title", text: String(pl.name || "") }),
              el("span", {
                class: "playlist-count",
                text: t("libraryPlaylistTracksCount", { count: playlistTrackCount(pl) }),
              }),
            ),
          ),
        )
      : el("p", { class: "empty-state", text: t("libraryPlaylistsEmpty") });

    return el("div", null, createForm, grid);
  }

  function renderRatings() {
    const modeRatedBtn = el(
      "button",
      {
        type: "button",
        class: "library-mode-btn",
        dataset: { action: "ratings-mode-rated" },
        "aria-pressed": String(!ratingsDisliked),
        onClick: () => {
          if (!ratingsDisliked) return;
          ratingsDisliked = false;
          ratingsSort = "stars_desc";
          loadTab("ratings");
        },
      },
      t("libraryRatingsModeRated"),
    );
    const modeDislikedBtn = el(
      "button",
      {
        type: "button",
        class: "library-mode-btn",
        dataset: { action: "ratings-mode-disliked" },
        "aria-pressed": String(ratingsDisliked),
        onClick: () => {
          if (ratingsDisliked) return;
          ratingsDisliked = true;
          ratingsSort = "rated_desc";
          loadTab("ratings");
        },
      },
      t("libraryRatingsModeDisliked"),
    );

    const sortOptions = ratingsDisliked
      ? [
          { value: "rated_desc", label: t("librarySortRecent") },
          { value: "title_asc", label: t("librarySortTitle") },
          { value: "artist_asc", label: t("librarySortArtist") },
        ]
      : [
          { value: "stars_desc", label: t("librarySortStars") },
          { value: "rated_desc", label: t("librarySortRecent") },
          { value: "title_asc", label: t("librarySortTitle") },
          { value: "artist_asc", label: t("librarySortArtist") },
        ];
    const sortSelect = el(
      "select",
      {
        class: "library-filter-select",
        dataset: { filter: "ratings-sort" },
        "aria-label": t("librarySortLabel"),
        onChange: (ev) => {
          ratingsSort = String((ev && ev.target && ev.target.value) || (ratingsDisliked ? "rated_desc" : "stars_desc"));
          loadTab("ratings");
        },
      },
      ...sortOptions.map((opt) =>
        el("option", { value: opt.value, selected: ratingsSort === opt.value }, opt.label),
      ),
    );
    sortSelect.value = ratingsSort;

    const minStarsSelect = !ratingsDisliked
      ? el(
          "select",
          {
            class: "library-filter-select",
            dataset: { filter: "ratings-min-stars" },
            "aria-label": t("libraryFilterAllStars"),
            onChange: (ev) => {
              const val = Number(ev && ev.target ? ev.target.value : 1);
              ratingsMinStars = val === 4 || val === 5 ? val : 1;
              loadTab("ratings");
            },
          },
          el("option", { value: "1", selected: ratingsMinStars === 1 }, t("libraryFilterAllStars")),
          el("option", { value: "4", selected: ratingsMinStars === 4 }, t("libraryFilterStarsPlus", { stars: 4 })),
          el("option", { value: "5", selected: ratingsMinStars === 5 }, t("libraryFilterStarsPlus", { stars: 5 })),
        )
      : null;
    if (minStarsSelect) minStarsSelect.value = String(ratingsMinStars);

    const toolbar = el(
      "div",
      { class: "library-toolbar" },
      el("div", { class: "library-mode-toggle" }, modeRatedBtn, modeDislikedBtn),
      el("div", { class: "library-filters" }, minStarsSelect, sortSelect),
    );

    if (!ratings.length) {
      return el(
        "div",
        null,
        toolbar,
        el("p", {
          class: "empty-state",
          text: t(ratingsDisliked ? "libraryBlacklistEmpty" : "libraryRatingsEmpty"),
        }),
      );
    }
    const listEl = el(
      "div",
      { class: "library-list" },
      ...ratings.map((track, idx) =>
        el(
          "div",
          { class: "library-row", dataset: { ratedTrackId: track.id } },
          coverImg(track.artwork_url || track.artworkUrl, track.title),
          el(
            "div",
            { class: "library-row-meta" },
            el("div", { class: "track-title library-row-title", text: String(track.title || "") }),
            el("div", { class: "track-artist library-row-subtitle", text: String(track.artist || "") }),
          ),
          renderRatingControls({
            track,
            stars: track.stars,
            disliked: track.disliked,
            onRate: (stars, disliked) => submitTrackRating(track, stars, disliked),
          }),
          el(
            "button",
            {
              type: "button",
              class: "btn-primary",
              disabled: track.playable === false,
              "aria-label": t("trackPlay"),
              onClick: () => playTracks(ratings, idx),
            },
            "▶",
          ),
        ),
      ),
    );
    return el("div", null, toolbar, listEl);
  }

  function renderHistory() {
    const paused = isHistoryPauseActive();
    if (historyPause.paused && !paused) {
      historyPause = { paused: false, until: null };
      clearPauseTimer();
    }
    const pauseStatus = paused
      ? historyPause.until
        ? t("libraryHistoryPausedUntil", { until: formatTimestamp(historyPause.until) })
        : t("libraryHistoryPaused")
      : t("libraryHistory");

    const pauseBtn = el(
      "button",
      {
        type: "button",
        class: paused ? "btn-primary" : "",
        dataset: { action: "toggle-history-pause" },
      },
      t(paused ? "libraryHistoryResume" : "libraryHistoryPause"),
    );
    pauseBtn.addEventListener(
      "click",
      once(pauseBtn, async () => {
        if (!api || typeof api.setHistoryPause !== "function") return;
        const nextPaused = !isHistoryPauseActive();
        try {
          const res = nextPaused
            ? await api.setHistoryPause(true, DEFAULT_PAUSE_HOURS)
            : await api.setHistoryPause(false);
          if (disposed) return;
          setHistoryPauseState({
            paused: res && typeof res.paused === "boolean" ? res.paused : nextPaused,
            until: res && res.until ? res.until : null,
          });
          setNote(t("stateSaved"), "ok");
          render();
        } catch (err) {
          if (disposed) return;
          setNote(errorText(err), "error");
          render();
        }
      }),
    );

    const clearTriggerBtn = el(
      "button",
      {
        type: "button",
        class: "btn-danger",
        disabled: !historyItems.length,
        dataset: { action: "clear-history" },
        onClick: () => {
          confirmClearHistory = true;
          render();
        },
      },
      t("libraryHistoryClear"),
    );

    let confirmBar = null;
    if (confirmClearHistory) {
      const confirmBtn = el(
        "button",
        {
          type: "button",
          class: "btn-danger",
          dataset: { action: "confirm-clear-history" },
        },
        t("stateConfirm"),
      );
      confirmBtn.addEventListener(
        "click",
        once(confirmBtn, async () => {
          if (!api || typeof api.clearHistory !== "function") return;
          try {
            await api.clearHistory();
            if (disposed) return;
            historyItems = [];
            confirmClearHistory = false;
            setNote(t("stateSaved"), "ok");
            render();
          } catch (err) {
            if (disposed) return;
            setNote(errorText(err), "error");
            render();
          }
        }),
      );
      const cancelBtn = el(
        "button",
        {
          type: "button",
          class: "btn-ghost",
          onClick: () => {
            confirmClearHistory = false;
            render();
          },
        },
        t("stateCancel"),
      );
      confirmBar = el(
        "div",
        { class: "library-confirm", role: "alertdialog" },
        el("span", { class: "library-confirm-text", text: t("libraryHistoryClearConfirm") }),
        confirmBtn,
        cancelBtn,
      );
    }

    const pauseCard = el(
      "div",
      { class: "history-pause-card" },
      el("span", { class: `history-pause-status${historyPause.paused ? " is-paused" : ""}`, text: pauseStatus }),
      el("div", { class: "library-row-actions" }, pauseBtn, clearTriggerBtn),
    );

    const listEl = historyItems.length
      ? el(
          "div",
          { class: "library-list" },
          ...historyItems.map((item, idx) => {
            const removeBtn = el(
              "button",
              {
                type: "button",
                class: "btn-ghost btn-danger",
                dataset: { removeHistoryId: item.id },
                "aria-label": t("libraryHistoryRemove"),
              },
              t("libraryHistoryRemove"),
            );
            removeBtn.addEventListener(
              "click",
              once(removeBtn, async () => {
                if (!api || typeof api.removeHistory !== "function") return;
                try {
                  await api.removeHistory(item.id, item.played_at);
                  if (disposed) return;
                  historyItems = historyItems.filter((row) =>
                    item.played_at
                      ? !(row.id === item.id && row.played_at === item.played_at)
                      : row.id !== item.id,
                  );
                  setNote(t("stateSaved"), "ok");
                  render();
                } catch (err) {
                  if (disposed) return;
                  setNote(errorText(err), "error");
                  render();
                }
              }),
            );

            const dur = formatDuration(item);
            const played = item.played_at ? formatTimestamp(item.played_at) : "";
            return el(
              "div",
              { class: "library-row", dataset: { historyId: item.id } },
              coverImg(item.artwork_url || item.artworkUrl, item.title),
              el(
                "div",
                { class: "library-row-meta" },
                el("div", { class: "track-title library-row-title", text: String(item.title || "") }),
                el("div", { class: "track-artist library-row-subtitle", text: String(item.artist || "") }),
                played ? el("div", { class: "history-date", text: played }) : null,
              ),
              dur ? el("span", { class: "mono-time", text: dur }) : null,
              el(
                "div",
                { class: "library-row-actions" },
                el(
                  "button",
                  {
                    type: "button",
                    class: "btn-primary",
                    disabled: item.playable === false,
                    "aria-label": t("trackPlay"),
                    onClick: () => playTracks(historyItems, idx),
                  },
                  "▶",
                ),
                el(
                  "button",
                  {
                    type: "button",
                    class: "btn-ghost",
                    dataset: { addToPlaylistId: item.id },
                    onClick: () => openPicker(item),
                  },
                  t("libraryPlaylistAddTrack"),
                ),
                removeBtn,
              ),
            );
          }),
        )
      : el("p", { class: "empty-state", text: t("libraryHistoryEmpty") });

    return el("div", null, pauseCard, confirmBar, listEl);
  }

  function renderBody() {
    if (loading) return el("p", { class: "loading-state", text: t("stateLoading") });
    if (activeTab === "favorites") return renderFavorites();
    if (activeTab === "playlists") return renderPlaylists();
    if (activeTab === "ratings") return renderRatings();
    return renderHistory();
  }

  function render() {
    if (disposed) return;
    clear(root);
    const noteEl = noteText
      ? el("p", { class: `note${noteKind ? ` ${noteKind}` : ""}`, role: "status", text: noteText })
      : null;
    root.append(
      ...[
        el("h1", { class: "screen-title", text: t("libraryTitle") }),
        renderTabs(),
        noteEl,
        renderBody(),
      ].filter(Boolean),
    );
  }

  loadTab(activeTab);

  return {
    dispose() {
      if (disposed) return;
      disposed = true;
      clearPauseTimer();
      closeDialog();
      if (controller) {
        controller.abort();
        controller = null;
      }
      clear(root);
    },
  };
}
