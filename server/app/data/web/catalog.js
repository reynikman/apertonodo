/**
 * Catalog views: Home, Search, Artist, and Album.
 */

import { clear, coverImg, el, fmtTime, once } from "./dom.js";
import { getLang as defaultGetLang, t as defaultT } from "./i18n.js";
import { createIcon } from "./icons.js";

const GENRE_PHOTO_SLUGS = new Set([
  "alternative",
  "classical",
  "electronic",
  "hip-hop",
  "jazz",
  "metal",
  "pop",
  "reggae",
  "rnb",
  "rock",
]);

function genrePhotoUrl(slug) {
  const clean = String(slug || "").trim().toLowerCase();
  return GENRE_PHOTO_SLUGS.has(clean) ? `/app/genres/${clean}-v1.jpg` : null;
}

function genreSlugOf(genre) {
  return String((genre && (genre.id || genre.slug || genre.name)) || "").trim().toLowerCase();
}

function genreLabelOf(genre, ctx) {
  const lang = ctx && typeof ctx.getLang === "function" ? ctx.getLang() : defaultGetLang();
  if (lang === "ru" && genre && genre.name_ru) return String(genre.name_ru);
  return String((genre && (genre.name || genre.id || genre.slug)) || "");
}

function genreCountOf(genre) {
  if (!genre || typeof genre !== "object") return "";
  const raw = genre.artists !== undefined ? genre.artists : genre.count;
  return raw !== undefined && raw !== null && Number(raw) > 0 ? String(raw) : "";
}

function buildGenreCard(genre, { active = false, ctx, onClick }) {
  const slug = genreSlugOf(genre);
  const name = genreLabelOf(genre, ctx);
  const count = genreCountOf(genre);
  const photo = genrePhotoUrl(slug);
  return el(
    "button",
    {
      type: "button",
      class: active
        ? `genre-card${photo ? " has-photo" : ""} is-active`
        : `genre-card${photo ? " has-photo" : ""}`,
      dataset: { genre: slug },
      "aria-pressed": String(Boolean(active)),
      onClick,
    },
    photo
      ? el("img", {
          class: "genre-card-photo",
          src: photo,
          alt: "",
          loading: "lazy",
          decoding: "async",
        })
      : createIcon("musicNote", { className: "ui-icon genre-card-icon" }),
    photo ? el("span", { class: "genre-card-scrim media-scrim", "aria-hidden": "true" }) : null,
    el("span", { class: "genre-card-name", text: name }),
    count ? el("span", { class: "mono-time genre-card-count", text: count }) : null,
  );
}

const SEARCH_DEBOUNCE_MS = 250;
const ARTISTS_PAGE_LIMIT = 40;
const SEARCH_LIMIT = 30;
const LETTERS = [
  "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M",
  "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z",
];
let availableLetters = [...LETTERS];
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function translate(ctx, key, vars = null) {
  if (ctx && typeof ctx.t === "function") return ctx.t(key, vars);
  return defaultT(key, vars);
}

function formatCatalogError(err, ctx) {
  const status = err && typeof err.status === "number" ? err.status : 0;
  if (status === 429) {
    const retryAfter = err && Number(err.retryAfter);
    if (Number.isFinite(retryAfter) && retryAfter > 0) {
      return translate(ctx, "errorRateLimitedSeconds", { seconds: Math.ceil(retryAfter) });
    }
    return translate(ctx, "errorRateLimited");
  }
  if (status === 503) return translate(ctx, "errorServiceUnavailable");
  if (status === 404) return translate(ctx, "errorNotFound");
  if (status === 0) return translate(ctx, "errorNetwork");
  return translate(ctx, "stateError");
}

function isAbortError(err) {
  return Boolean(err && (err.name === "AbortError" || err.code === "ABORT_ERR"));
}

function isDirectUrl(value) {
  if (typeof value !== "string") return false;
  const trimmed = value.trim();
  return trimmed.startsWith("/") || trimmed.startsWith("https://") || trimmed.startsWith("blob:") || trimmed.startsWith("data:image/");
}

function artistPhotoUrl(artist) {
  if (!artist || typeof artist !== "object") return null;
  if (isDirectUrl(artist.photo_url)) return artist.photo_url.trim();
  if (isDirectUrl(artist.photo)) return artist.photo.trim();
  if (artist.photo && artist.id) return `/v1/photos/${encodeURIComponent(String(artist.id))}`;
  if (typeof artist.photo === "string" && artist.photo.trim()) {
    return `/v1/photos/${encodeURIComponent(artist.photo.trim())}`;
  }
  return null;
}

function albumCoverUrl(album, fallbackId = "") {
  if (album && typeof album === "object") {
    if (isDirectUrl(album.cover_url)) return album.cover_url.trim();
    if (isDirectUrl(album.cover)) return album.cover.trim();
  }
  const id = (album && album.id) || fallbackId;
  return id ? `/v1/covers/${encodeURIComponent(String(id))}` : null;
}

function trackToQueueItem(track, fallbackArtist = "", fallbackArtwork = null) {
  return {
    kind: "track",
    id: String(track.id),
    title: String(track.title || ""),
    subtitle: String(track.artist || fallbackArtist || ""),
    artworkUrl: isDirectUrl(track.artwork_url) ? track.artwork_url.trim() : fallbackArtwork,
    durationMs: Number(track.duration_ms || 0),
  };
}

function isPlayable(track) {
  return !(track && track.playable === false);
}

function extractAlbumId(track) {
  if (!track || typeof track !== "object") return "";
  if (track.album_id) return String(track.album_id);
  if (track.albumId) return String(track.albumId);
  if (track.album && typeof track.album === "object" && track.album.id) {
    return String(track.album.id);
  }
  return "";
}

function extractAlbumTitle(track) {
  if (!track || typeof track !== "object") return "";
  if (typeof track.album === "string") return track.album;
  if (track.album && typeof track.album === "object" && track.album.title) {
    return String(track.album.title);
  }
  return "";
}

function createGuard() {
  let disposed = false;
  let seq = 0;
  let controller = null;

  function abortActive() {
    if (controller) {
      controller.abort();
      controller = null;
    }
  }

  return {
    isDisposed: () => disposed,
    next: () => {
      abortActive();
      seq += 1;
      const token = seq;
      controller = typeof AbortController === "function" ? new AbortController() : null;
      return {
        token,
        signal: controller ? controller.signal : undefined,
        isCurrent: () => !disposed && seq === token,
      };
    },
    cancel: () => {
      seq += 1;
      abortActive();
    },
    dispose: () => {
      disposed = true;
      seq += 1;
      abortActive();
    },
  };
}

function navigateArtist(ctx, artist) {
  if (!ctx || typeof ctx.navigate !== "function") return;
  if (typeof artist === "string") {
    ctx.navigate("artist", { name: artist });
    return;
  }
  const params = {};
  if (artist && artist.name) params.name = String(artist.name);
  if (artist && artist.artist_key) params.key = String(artist.artist_key);
  else if (artist && artist.id) params.key = String(artist.id);
  ctx.navigate("artist", params);
}

function navigateAlbum(ctx, albumId) {
  if (!ctx || typeof ctx.navigate !== "function" || !albumId) return;
  ctx.navigate("album", { albumId: String(albumId) });
}

function buildTrackRow(track, { ctx, index = null, fallbackArtist = "", fallbackArtwork = null, queueItems = null, playableIndex = -1, favSet = null, onFavoriteToggle = null, showAlbumLink = false, showArtistLink = false } = {}) {
  const playable = isPlayable(track);
  const queueItem = trackToQueueItem(track, fallbackArtist, fallbackArtwork);
  const durationSec = Number(track.duration_ms || 0) / 1000;
  const artistName = String(track.artist || fallbackArtist || "");
  const albumId = extractAlbumId(track);
  const albumTitle = extractAlbumTitle(track);
  const trackId = String(track.id || "");
  const isFav = Boolean(favSet && favSet.has(trackId));

  const playAction = () => {
    if (!playable || !ctx || !ctx.player) return;
    if (Array.isArray(queueItems) && queueItems.length > 0 && playableIndex >= 0) {
      ctx.player.playQueue(queueItems, playableIndex);
    } else {
      ctx.player.playQueue([queueItem], 0);
    }
  };

  const playBtn = el(
    "button",
    {
      type: "button",
      class: "btn-icon btn-primary track-action-btn",
      disabled: !playable,
      "aria-label": translate(ctx, playable ? "trackPlay" : "trackUnavailable"),
      title: translate(ctx, playable ? "trackPlay" : "trackUnavailable"),
      onClick: (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        playAction();
      },
    },
    createIcon("play", { className: "ui-icon ui-icon-sm" }),
  );

  const enqueueBtn = el(
    "button",
    {
      type: "button",
      class: "btn-icon btn-ghost track-action-btn",
      disabled: !playable,
      "aria-label": translate(ctx, "trackEnqueue"),
      title: translate(ctx, "trackEnqueue"),
      onClick: (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        if (playable && ctx && ctx.player) {
          ctx.player.enqueue(queueItem);
          if (typeof ctx.showNotice === "function") {
            ctx.showNotice(translate(ctx, "trackAddedToQueue"));
          }
        }
      },
    },
    createIcon("plus", { className: "ui-icon ui-icon-sm" }),
  );

  const playNextBtn =
    ctx && ctx.player && typeof ctx.player.enqueueNext === "function"
      ? el(
          "button",
          {
            type: "button",
            class: "btn-icon btn-ghost track-action-btn track-next-btn",
            disabled: !playable,
            "aria-label": translate(ctx, "trackPlayNext"),
            title: translate(ctx, "trackPlayNext"),
            onClick: (ev) => {
              if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
              if (playable) {
                ctx.player.enqueueNext(queueItem);
                if (typeof ctx.showNotice === "function") {
                  ctx.showNotice(translate(ctx, "trackAddedNext"));
                }
              }
            },
          },
          createIcon("queue", { className: "ui-icon ui-icon-sm" }),
        )
      : null;

  const playlistBtn =
    ctx && typeof ctx.openAddToPlaylist === "function"
      ? el(
          "button",
          {
            type: "button",
            class: "btn-icon btn-ghost track-action-btn track-playlist-btn",
            "aria-label": translate(ctx, "libraryPlaylistAddTrack"),
            title: translate(ctx, "libraryPlaylistAddTrack"),
            onClick: (ev) => {
              if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
              ctx.openAddToPlaylist({ id: trackId, title: queueItem.title, artist: artistName });
            },
          },
          createIcon("playlist", { className: "ui-icon ui-icon-sm" }),
        )
      : null;

  const dislikeBtn =
    ctx && ctx.api && typeof ctx.api.setRating === "function"
      ? el(
          "button",
          {
            type: "button",
            class: "btn-icon btn-ghost track-action-btn track-dislike-btn",
            "aria-label": translate(ctx, "libraryDislike"),
            title: translate(ctx, "libraryDislike"),
            onClick: (ev) => {
              if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
              Promise.resolve(ctx.api.setRating(trackId, 0, true))
                .then(() => {
                  if (typeof ctx.onDislikeChange === "function") {
                    ctx.onDislikeChange({ id: trackId, title: queueItem.title, artist: artistName }, true);
                  }
                  if (typeof ctx.showNoticeKey === "function") ctx.showNoticeKey("stateSaved");
                })
                .catch((err) => {
                  if (typeof ctx.showAlert === "function") ctx.showAlert(formatCatalogError(err, ctx));
                });
            },
          },
          createIcon("thumbDown", { className: "ui-icon ui-icon-sm" }),
        )
      : null;

  let favBtn = null;
  if (ctx && ctx.api && typeof ctx.api.addFavorite === "function") {
    const updateFavState = (active) => {
      const label = translate(ctx, active ? "libraryRemoveFavorite" : "libraryAddFavorite");
      favBtn.setAttribute("aria-pressed", String(active));
      favBtn.setAttribute("aria-label", label);
      favBtn.setAttribute("title", label);
      clear(favBtn);
      favBtn.append(createIcon(active ? "heartFilled" : "heart", { className: "ui-icon ui-icon-sm" }));
    };
    const initFavLabel = translate(ctx, isFav ? "libraryRemoveFavorite" : "libraryAddFavorite");
    favBtn = el(
      "button",
      {
        type: "button",
        class: "btn-icon btn-ghost track-action-btn track-fav-btn",
        "aria-pressed": String(isFav),
        "aria-label": initFavLabel,
        title: initFavLabel,
      },
      createIcon(isFav ? "heartFilled" : "heart", { className: "ui-icon ui-icon-sm" }),
    );
    favBtn.addEventListener(
      "click",
      once(favBtn, async (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        const currentlyFav = favSet ? favSet.has(trackId) : favBtn.getAttribute("aria-pressed") === "true";
        try {
          if (currentlyFav) {
            await ctx.api.removeFavorite(trackId);
            if (favSet) favSet.delete(trackId);
            updateFavState(false);
          } else {
            await ctx.api.addFavorite(trackId);
            if (favSet) favSet.add(trackId);
            updateFavState(true);
          }
          if (onFavoriteToggle) onFavoriteToggle(trackId, !currentlyFav);
        } catch (err) {
          if (ctx && typeof ctx.showAlert === "function") {
            ctx.showAlert(formatCatalogError(err, ctx));
          } else if (ctx && typeof ctx.showAlertKey === "function") {
            ctx.showAlertKey("errorNetwork");
          }
        }
      }),
    );
  }

  const metaArtist =
    showArtistLink && artistName
      ? el(
          "button",
          {
            type: "button",
            class: "btn-link track-meta-link",
            onClick: (ev) => {
              if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
              navigateArtist(ctx, { name: artistName });
            },
          },
          artistName,
        )
      : artistName
        ? el("span", { class: "track-artist", text: artistName })
        : null;

  const metaAlbum =
    showAlbumLink && albumId
      ? el(
          "button",
          {
            type: "button",
            class: "btn-link track-meta-link",
            onClick: (ev) => {
              if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
              navigateAlbum(ctx, albumId);
            },
          },
          albumTitle || translate(ctx, "albumTitle"),
        )
      : null;

  const statusNode = !playable
    ? el("span", { class: "track-unavailable-badge", text: translate(ctx, "trackUnavailable") })
    : null;

  const hasExplicitIndex = index !== null && index !== undefined;

  return el(
    "div",
    {
      class: playable ? "surface-row track-row" : "surface-row track-row is-unavailable",
      dataset: { trackId, playable: String(playable) },
      onClick: (ev) => {
        if (!playable) return;
        const target = ev && ev.target;
        if (target && typeof target.closest === "function") {
          if (target.closest(".track-actions, .track-meta-link, button, a, input, select")) return;
        }
        playAction();
      },
    },
    hasExplicitIndex ? el("span", { class: "mono-time track-index", text: String(index) }) : null,
    showArtistLink || !hasExplicitIndex
      ? coverImg(queueItem.artworkUrl, queueItem.title, "cover track-cover")
      : null,
    el(
      "div",
      { class: "track-meta" },
      el("div", { class: "track-title track-ellipsis", text: queueItem.title }),
      metaArtist || metaAlbum || statusNode
        ? el("div", { class: "track-submeta" }, metaArtist, metaAlbum, statusNode)
        : null,
    ),
    el("span", { class: "mono-time track-duration", text: fmtTime(durationSec) }),
    el("div", { class: "track-actions" }, playBtn, playNextBtn, enqueueBtn, playlistBtn, favBtn, dislikeBtn),
  );
}

function buildPlayableQueue(tracks, fallbackArtist = "", fallbackArtwork = null) {
  const queueItems = [];
  const indexMap = new Map();
  tracks.forEach((track, i) => {
    if (isPlayable(track)) {
      indexMap.set(i, queueItems.length);
      queueItems.push(trackToQueueItem(track, fallbackArtist, fallbackArtwork));
    }
  });
  return { queueItems, indexMap };
}

function buildArtistCard(artist, ctx) {
  const name = String(artist.name || artist.artist_key || "");
  return el(
    "button",
    {
      type: "button",
      class: "card artist-card",
      onClick: () => navigateArtist(ctx, artist),
    },
    coverImg(artistPhotoUrl(artist), name, "cover artist-avatar"),
    el("span", { class: "artist-name artist-card-name", text: name }),
  );
}

function buildAlbumCard(album, ctx) {
  const id = String(album.id || "");
  const title = String(album.title || "");
  const year = album.year ? String(album.year) : "";
  const playable = album.playable !== false;
  return el(
    "button",
    {
      type: "button",
      class: playable ? "card album-card" : "card album-card is-unavailable",
      onClick: () => navigateAlbum(ctx, id),
    },
    coverImg(albumCoverUrl(album, id), title, "cover album-card-cover"),
    el("span", { class: "track-title album-card-title", text: title }),
    year ? el("span", { class: "mono-time album-card-year", text: year }) : null,
  );
}

export function mountBrowseView(root, ctx, params = {}) {
  const guard = createGuard();
  const artistsGuard = createGuard();
  const lettersGuard = createGuard();
  let selectedGenre = String((params && params.genre) || "");
  let selectedLetter = String((params && params.letter) || "");
  let offset = 0;
  let total = 0;
  let artistsList = [];
  let cachedGenres = [];

  const spotlightGrid = el(
    "div",
    { class: "browse-spotlight-grid" },
    el(
      "button",
      {
        type: "button",
        class: "genre-card has-photo",
        onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("podcasts"),
      },
      el("img", {
        class: "genre-card-photo",
        src: "/app/genres/podcasts-v1.jpg",
        alt: "",
        loading: "lazy",
        decoding: "async",
      }),
      el("span", { class: "genre-card-scrim media-scrim", "aria-hidden": "true" }),
      el("span", { class: "genre-card-name", text: translate(ctx, "navPodcasts") }),
    ),
    el(
      "button",
      {
        type: "button",
        class: "genre-card has-photo",
        onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("books"),
      },
      el("img", {
        class: "genre-card-photo",
        src: "/app/genres/books-v1.jpg",
        alt: "",
        loading: "lazy",
        decoding: "async",
      }),
      el("span", { class: "genre-card-scrim media-scrim", "aria-hidden": "true" }),
      el("span", { class: "genre-card-name", text: translate(ctx, "navBooks") }),
    ),
  );

  const genreSection = el("section", { class: "catalog-section" });
  const genreGrid = el("div", { class: "genre-grid" });
  const genreStatus = el("p", { class: "note", hidden: true });
  const letterRow = el("div", { class: "chip-row", role: "group", "aria-label": translate(ctx, "homeArtists") });
  const artistGrid = el("div", { class: "catalog-grid artist-grid" });
  const artistStatus = el("p", { class: "note", hidden: true });
  const loadMoreBtn = el(
    "button",
    {
      type: "button",
      class: "btn-ghost catalog-load-more",
      hidden: true,
      onClick: () => fetchArtists({ append: true }),
    },
    translate(ctx, "homeLoadMore"),
  );

  function renderGenreButtons(genres) {
    clear(genreGrid);
    const allBtn = el(
      "button",
      {
        type: "button",
        class: selectedGenre === "" && selectedLetter === "" ? "genre-card is-active" : "genre-card",
        "aria-pressed": String(selectedGenre === "" && selectedLetter === ""),
        onClick: () => {
          selectedGenre = "";
          selectedLetter = "";
          updateActiveFilters();
          fetchArtists({ append: false });
        },
      },
      createIcon("browse", { className: "ui-icon genre-card-icon" }),
      el("span", { class: "genre-card-name", text: translate(ctx, "homeAllGenres") }),
    );
    genreGrid.append(allBtn);
    for (const genre of genres) {
      const slug = genreSlugOf(genre);
      genreGrid.append(
        buildGenreCard(genre, {
          active: selectedGenre === slug,
          ctx,
          onClick: () => {
            selectedGenre = slug;
            selectedLetter = "";
            updateActiveFilters();
            fetchArtists({ append: false });
          },
        }),
      );
    }
  }

  function renderLetterChips() {
    clear(letterRow);
    const allChip = el(
      "button",
      {
        type: "button",
        class: selectedLetter === "" && selectedGenre === "" ? "chip is-active" : "chip",
        "aria-pressed": String(selectedLetter === "" && selectedGenre === ""),
        onClick: () => {
          selectedLetter = "";
          selectedGenre = "";
          updateActiveFilters();
          fetchArtists({ append: false });
        },
      },
      translate(ctx, "homeAllLetters"),
    );
    letterRow.append(allChip);
    for (const letter of availableLetters) {
      letterRow.append(
        el(
          "button",
          {
            type: "button",
            class: selectedLetter === letter ? "chip is-active" : "chip",
            dataset: { letter },
            "aria-pressed": String(selectedLetter === letter),
            onClick: () => {
              selectedLetter = letter;
              selectedGenre = "";
              updateActiveFilters();
              fetchArtists({ append: false });
            },
          },
          letter,
        ),
      );
    }
  }

  function updateActiveFilters() {
    renderGenreButtons(cachedGenres);
    renderLetterChips();
  }

  function renderArtists() {
    clear(artistGrid);
    if (artistsList.length === 0) {
      artistStatus.textContent = translate(ctx, "homeNoArtists");
      artistStatus.className = "note";
      artistStatus.hidden = false;
      loadMoreBtn.hidden = true;
      return;
    }
    artistStatus.hidden = true;
    for (const artist of artistsList) {
      artistGrid.append(buildArtistCard(artist, ctx));
    }
    loadMoreBtn.hidden = total > 0 ? artistsList.length >= total : true;
  }

  async function fetchLetters() {
    if (!ctx || !ctx.api || typeof ctx.api.getLetters !== "function") return;
    const req = lettersGuard.next();
    try {
      const data = await ctx.api.getLetters({ signal: req.signal });
      if (!req.isCurrent()) return;
      const raw = data && Array.isArray(data.letters) ? data.letters : Array.isArray(data) ? data : [];
      const extracted = raw
        .map((entry) => (typeof entry === "string" ? entry : entry && (entry.letter || entry.key || entry.id)))
        .filter((ch) => typeof ch === "string" && ch.trim().length > 0);
      if (extracted.length > 0) {
        availableLetters = extracted;
        renderLetterChips();
      }
    } catch {
      // Fallback to default Latin alphabet chips when /v1/letters is unavailable.
    }
  }

  async function fetchGenres() {
    const req = guard.next();
    genreStatus.textContent = translate(ctx, "stateLoading");
    genreStatus.className = "note";
    genreStatus.hidden = false;
    try {
      const data = await ctx.api.getGenres({ signal: req.signal });
      if (!req.isCurrent()) return;
      cachedGenres = data && Array.isArray(data.genres) ? data.genres : [];
      genreStatus.hidden = true;
      renderGenreButtons(cachedGenres);
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      genreStatus.textContent = formatCatalogError(err, ctx);
      genreStatus.className = "note error";
      genreStatus.hidden = false;
    }
  }

  async function fetchArtists({ append = false } = {}) {
    const req = artistsGuard.next();
    const nextOffset = append ? offset : 0;
    if (!append) {
      artistsList = [];
      clear(artistGrid);
      artistStatus.textContent = translate(ctx, "stateLoading");
      artistStatus.className = "note";
      artistStatus.hidden = false;
      loadMoreBtn.hidden = true;
    }
    const queryParams = { limit: ARTISTS_PAGE_LIMIT, offset: nextOffset };
    if (selectedGenre) queryParams.genre = selectedGenre;
    else if (selectedLetter) queryParams.letter = selectedLetter;
    try {
      const data = await ctx.api.getArtists(queryParams, { signal: req.signal });
      if (!req.isCurrent()) return;
      const items = data && Array.isArray(data.artists) ? data.artists : [];
      total = data && Number.isFinite(Number(data.total)) ? Number(data.total) : 0;
      artistsList = append ? artistsList.concat(items) : items;
      offset = nextOffset + items.length;
      renderArtists();
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      artistStatus.textContent = formatCatalogError(err, ctx);
      artistStatus.className = "note error";
      artistStatus.hidden = false;
      loadMoreBtn.hidden = true;
    }
  }

  genreSection.append(
    el("h2", { class: "section-title", text: translate(ctx, "homeGenres") }),
    genreStatus,
    genreGrid,
  );

  const artistsSection = el(
    "section",
    { class: "catalog-section" },
    el("h2", { class: "section-title", text: translate(ctx, "homeArtists") }),
    letterRow,
    artistStatus,
    artistGrid,
    loadMoreBtn,
  );

  clear(root);
  root.append(
    el("h1", { class: "screen-title", text: translate(ctx, "navBrowse") }),
    spotlightGrid,
    genreSection,
    artistsSection,
  );

  renderLetterChips();
  renderGenreButtons([]);
  if (ctx && ctx.api) {
    fetchGenres();
    fetchLetters();
    fetchArtists({ append: false });
  }

  return {
    dispose: () => {
      guard.dispose();
      artistsGuard.dispose();
      lettersGuard.dispose();
      clear(root);
    },
  };
}

export function mountHomeView(root, ctx) {
  const hasWebHome = Boolean(ctx && ctx.api && typeof ctx.api.getWebHome === "function");
  if (!hasWebHome) {
    return mountBrowseView(root, ctx);
  }

  const guard = createGuard();
  const artistsGuard = createGuard();
  let selectedGenre = "";
  let selectedLetter = "";
  let offset = 0;
  let total = 0;
  let artistsList = [];
  let cachedGenres = [];

  const homeDynamicHost = el("div", { class: "home-dynamic" });
  const genreSection = el("section", { class: "catalog-section" });
  const genreGrid = el("div", { class: "genre-grid" });
  const genreStatus = el("p", { class: "note", hidden: true });
  const letterRow = el("div", { class: "chip-row", role: "group", "aria-label": translate(ctx, "homeArtists") });
  const artistGrid = el("div", { class: "catalog-grid artist-grid" });
  const artistStatus = el("p", { class: "note", hidden: true });
  const loadMoreBtn = el(
    "button",
    {
      type: "button",
      class: "btn-ghost catalog-load-more",
      hidden: true,
      onClick: () => fetchArtists({ append: true }),
    },
    translate(ctx, "homeLoadMore"),
  );

  function renderHomeSummary(data) {
    clear(homeDynamicHost);
    const fav = (data && data.favorites) || { count: 0, cover_urls: [] };
    const playlists = (data && Array.isArray(data.playlists) ? data.playlists : []);
    const recentTracks = (data && Array.isArray(data.recent_tracks) ? data.recent_tracks : []);
    const recentArtists = (data && Array.isArray(data.recent_artists) ? data.recent_artists : []);
    const podcasts = (data && data.podcasts) || { subscription_count: 0 };
    const books = (data && data.books) || { shelf_count: 0 };

    const hasPersonalData =
      Number(fav.count || 0) > 0 ||
      playlists.length > 0 ||
      recentTracks.length > 0 ||
      Number(podcasts.subscription_count || 0) > 0 ||
      Number(books.shelf_count || 0) > 0;

    if (!hasPersonalData) {
      homeDynamicHost.append(
        el(
          "section",
          { class: "home-welcome" },
          el("h2", { class: "promo-title", text: translate(ctx, "homeWelcomeTitle") }),
          el("p", { class: "note", text: translate(ctx, "homeWelcomeHint") }),
          el(
            "div",
            { class: "home-welcome-actions" },
            el(
              "button",
              {
                type: "button",
                class: "btn btn-primary",
                onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("browse"),
              },
              createIcon("browse", { className: "ui-icon ui-icon-sm" }),
              translate(ctx, "navBrowse"),
            ),
            el(
              "button",
              {
                type: "button",
                class: "btn",
                onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("search"),
              },
              createIcon("search", { className: "ui-icon ui-icon-sm" }),
              translate(ctx, "navSearch"),
            ),
          ),
        ),
      );
      return;
    }

    // 2x4 Spotify-style quick-access grid from real Apertonodo library data
    const quickTiles = [];
    quickTiles.push(
      el(
        "button",
        {
          type: "button",
          class: "quick-tile",
          onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("library", { tab: "favorites" }),
        },
        el(
          "span",
          { class: "quick-tile-art quick-tile-art-accent" },
          createIcon("heartFilled", { className: "ui-icon" }),
        ),
        el(
          "span",
          { class: "quick-tile-body" },
          el("span", { class: "quick-tile-title", text: translate(ctx, "libraryFavorites") }),
          el("span", {
            class: "quick-tile-sub",
            text: translate(ctx, "libraryPlaylistTracksCount", { count: Number(fav.count || 0) }),
          }),
        ),
      ),
    );

    for (const pl of playlists.slice(0, 5)) {
      const plCover = Array.isArray(pl.cover_urls) && pl.cover_urls.length > 0 ? pl.cover_urls[0] : null;
      quickTiles.push(
        el(
          "button",
          {
            type: "button",
            class: "quick-tile",
            onClick: () =>
              ctx && typeof ctx.navigate === "function" && ctx.navigate("library", { tab: "playlists", playlistId: pl.id }),
          },
          plCover
            ? coverImg(plCover, pl.name || "", "quick-tile-art")
            : el("span", { class: "quick-tile-art" }, createIcon("playlist", { className: "ui-icon" })),
          el(
            "span",
            { class: "quick-tile-body" },
            el("span", { class: "quick-tile-title", text: String(pl.name || "") }),
            el("span", {
              class: "quick-tile-sub",
              text: translate(ctx, "libraryPlaylistTracksCount", {
                count: Number(pl.track_count !== undefined ? pl.track_count : pl.tracks || 0),
              }),
            }),
          ),
        ),
      );
    }

    if (quickTiles.length < 8) {
      quickTiles.push(
        el(
          "button",
          {
            type: "button",
            class: "quick-tile",
            onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("podcasts"),
          },
          el("img", {
            class: "quick-tile-art",
            src: "/app/genres/podcasts-v1.jpg",
            alt: "",
            loading: "lazy",
            decoding: "async",
          }),
          el(
            "span",
            { class: "quick-tile-body" },
            el("span", { class: "quick-tile-title", text: translate(ctx, "navPodcasts") }),
          ),
        ),
      );
    }
    if (quickTiles.length < 8) {
      quickTiles.push(
        el(
          "button",
          {
            type: "button",
            class: "quick-tile",
            onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("books"),
          },
          el("img", {
            class: "quick-tile-art",
            src: "/app/genres/books-v1.jpg",
            alt: "",
            loading: "lazy",
            decoding: "async",
          }),
          el(
            "span",
            { class: "quick-tile-body" },
            el("span", { class: "quick-tile-title", text: translate(ctx, "navBooks") }),
          ),
        ),
      );
    }

    homeDynamicHost.append(el("section", { class: "quick-grid" }, ...quickTiles.slice(0, 8)));

    // Recently played shelf
    if (recentTracks.length > 0) {
      const { queueItems, indexMap } = buildPlayableQueue(recentTracks);
      const shelf = el("div", { class: "shelf-grid" });
      recentTracks.slice(0, 8).forEach((tr, idx) => {
        const title = String(tr.title || "");
        const artist = String(tr.artist || "");
        const art = tr.artwork_url || (tr.album_id ? `/v1/covers/${encodeURIComponent(String(tr.album_id))}` : null);
        const playableIdx = indexMap.has(idx) ? indexMap.get(idx) : -1;
        shelf.append(
          el(
            "button",
            {
              type: "button",
              class: "media-tile",
              onClick: () => {
                if (ctx && ctx.player && playableIdx >= 0 && queueItems.length > 0) {
                  ctx.player.playQueue(queueItems, playableIdx);
                }
              },
            },
            el(
              "div",
              { class: "media-tile-art-wrap" },
              coverImg(art, title, "media-tile-art"),
              el(
                "span",
                { class: "media-tile-play", "aria-hidden": "true" },
                createIcon("play", { className: "ui-icon ui-icon-sm" }),
              ),
            ),
            el("span", { class: "media-tile-title", text: title }),
            el("span", { class: "media-tile-sub", text: artist }),
          ),
        );
      });
      homeDynamicHost.append(
        el(
          "section",
          { class: "catalog-section" },
          el(
            "div",
            { class: "section-head" },
            el("h2", { class: "section-title", text: translate(ctx, "homeRecentTracks") }),
            el(
              "button",
              {
                type: "button",
                class: "section-link",
                text: translate(ctx, "homeBrowseAll"),
                onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("library", { tab: "history" }),
              },
            ),
          ),
          shelf,
        ),
      );
    }

    // Recent artists shelf
    if (recentArtists.length > 0) {
      const shelf = el("div", { class: "shelf-grid" });
      for (const artist of recentArtists.slice(0, 8)) {
        const name = String(artist.name || "");
        shelf.append(
          el(
            "button",
            {
              type: "button",
              class: "media-tile",
              onClick: () =>
                ctx && typeof ctx.navigate === "function" && ctx.navigate("artist", { name, id: artist.id || undefined }),
            },
            el(
              "div",
              { class: "media-tile-art-wrap" },
              coverImg(artistPhotoUrl(artist), name, "media-tile-art media-tile-art-round"),
            ),
            el("span", { class: "media-tile-title", text: name }),
            el("span", { class: "media-tile-sub", text: translate(ctx, "artistTitle") }),
          ),
        );
      }
      homeDynamicHost.append(
        el(
          "section",
          { class: "catalog-section" },
          el("div", { class: "section-head" }, el("h2", { class: "section-title", text: translate(ctx, "homeRecentArtists") })),
          shelf,
        ),
      );
    }
  }

  function renderGenreButtons(genres) {
    clear(genreGrid);
    const allBtn = el(
      "button",
      {
        type: "button",
        class: selectedGenre === "" && selectedLetter === "" ? "genre-card is-active" : "genre-card",
        "aria-pressed": String(selectedGenre === "" && selectedLetter === ""),
        onClick: () => {
          selectedGenre = "";
          selectedLetter = "";
          updateActiveFilters();
          fetchArtists({ append: false });
        },
      },
      createIcon("browse", { className: "ui-icon genre-card-icon" }),
      el("span", { class: "genre-card-name", text: translate(ctx, "homeAllGenres") }),
    );
    genreGrid.append(allBtn);
    for (const genre of genres) {
      const slug = genreSlugOf(genre);
      genreGrid.append(
        buildGenreCard(genre, {
          active: selectedGenre === slug,
          ctx,
          onClick: () => {
            selectedGenre = slug;
            selectedLetter = "";
            updateActiveFilters();
            fetchArtists({ append: false });
          },
        }),
      );
    }
  }

  function renderLetterChips() {
    clear(letterRow);
    const allChip = el(
      "button",
      {
        type: "button",
        class: selectedLetter === "" && selectedGenre === "" ? "chip is-active" : "chip",
        "aria-pressed": String(selectedLetter === "" && selectedGenre === ""),
        onClick: () => {
          selectedLetter = "";
          selectedGenre = "";
          updateActiveFilters();
          fetchArtists({ append: false });
        },
      },
      translate(ctx, "homeAllLetters"),
    );
    letterRow.append(allChip);
    for (const letter of availableLetters) {
      letterRow.append(
        el(
          "button",
          {
            type: "button",
            class: selectedLetter === letter ? "chip is-active" : "chip",
            dataset: { letter },
            "aria-pressed": String(selectedLetter === letter),
            onClick: () => {
              selectedLetter = letter;
              selectedGenre = "";
              updateActiveFilters();
              fetchArtists({ append: false });
            },
          },
          letter,
        ),
      );
    }
  }

  function updateActiveFilters() {
    renderGenreButtons(cachedGenres);
    renderLetterChips();
  }

  function renderArtists() {
    clear(artistGrid);
    if (artistsList.length === 0) {
      artistStatus.textContent = translate(ctx, "homeNoArtists");
      artistStatus.className = "note";
      artistStatus.hidden = false;
      loadMoreBtn.hidden = true;
      return;
    }
    artistStatus.hidden = true;
    for (const artist of artistsList) {
      artistGrid.append(buildArtistCard(artist, ctx));
    }
    loadMoreBtn.hidden = total > 0 ? artistsList.length >= total : true;
  }

  async function fetchHomeAndGenres() {
    const req = guard.next();
    genreStatus.textContent = translate(ctx, "stateLoading");
    genreStatus.className = "note";
    genreStatus.hidden = false;
    try {
      const data = await ctx.api.getWebHome({ signal: req.signal });
      if (!req.isCurrent()) return;
      renderHomeSummary(data || {});
      cachedGenres = data && Array.isArray(data.genres) ? data.genres : [];
      genreStatus.hidden = true;
      renderGenreButtons(cachedGenres);
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      // Fallback to /v1/genres if /v1/web/home is unavailable
      try {
        const gData = await ctx.api.getGenres({ signal: req.signal });
        if (!req.isCurrent()) return;
        cachedGenres = gData && Array.isArray(gData.genres) ? gData.genres : [];
        genreStatus.hidden = true;
        renderGenreButtons(cachedGenres);
      } catch (gErr) {
        if (!req.isCurrent() || isAbortError(gErr)) return;
        genreStatus.textContent = formatCatalogError(gErr, ctx);
        genreStatus.className = "note error";
        genreStatus.hidden = false;
      }
    }
  }

  async function fetchArtists({ append = false } = {}) {
    const req = artistsGuard.next();
    const nextOffset = append ? offset : 0;
    if (!append) {
      artistsList = [];
      clear(artistGrid);
      artistStatus.textContent = translate(ctx, "stateLoading");
      artistStatus.className = "note";
      artistStatus.hidden = false;
      loadMoreBtn.hidden = true;
    }
    const params = { limit: ARTISTS_PAGE_LIMIT, offset: nextOffset };
    if (selectedGenre) params.genre = selectedGenre;
    else if (selectedLetter) params.letter = selectedLetter;
    try {
      const data = await ctx.api.getArtists(params, { signal: req.signal });
      if (!req.isCurrent()) return;
      const items = data && Array.isArray(data.artists) ? data.artists : [];
      total = data && Number.isFinite(Number(data.total)) ? Number(data.total) : 0;
      artistsList = append ? artistsList.concat(items) : items;
      offset = nextOffset + items.length;
      renderArtists();
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      artistStatus.textContent = formatCatalogError(err, ctx);
      artistStatus.className = "note error";
      artistStatus.hidden = false;
      loadMoreBtn.hidden = true;
    }
  }

  genreSection.append(
    el(
      "div",
      { class: "section-head" },
      el("h2", { class: "section-title", text: translate(ctx, "homeGenres") }),
      el("button", {
        type: "button",
        class: "section-link",
        text: translate(ctx, "homeBrowseAll"),
        onClick: () => ctx && typeof ctx.navigate === "function" && ctx.navigate("browse"),
      }),
    ),
    genreStatus,
    genreGrid,
  );

  const artistsSection = el(
    "section",
    { class: "catalog-section" },
    el("h2", { class: "section-title", text: translate(ctx, "homeArtists") }),
    letterRow,
    artistStatus,
    artistGrid,
    loadMoreBtn,
  );

  clear(root);
  root.append(
    el("h1", { class: "screen-title", text: translate(ctx, "homeTitle") }),
    homeDynamicHost,
    genreSection,
    artistsSection,
  );

  renderLetterChips();
  renderGenreButtons([]);
  if (ctx && ctx.api) {
    fetchHomeAndGenres();
    fetchArtists({ append: false });
  }

  return {
    dispose: () => {
      guard.dispose();
      artistsGuard.dispose();
      clear(root);
    },
  };
}

export function mountSearchView(root, ctx, params = {}) {
  const searchGuard = createGuard();
  const suggestGuard = createGuard();
  let debounceTimer = null;
  let favSet = new Set();

  const input = el("input", {
    type: "search",
    class: "search-field",
    placeholder: translate(ctx, "searchPlaceholder"),
    "aria-label": translate(ctx, "searchTitle"),
    autocomplete: "off",
  });

  const clearBtn = el(
    "button",
    {
      type: "button",
      class: "btn-icon btn-ghost",
      "aria-label": translate(ctx, "searchClear"),
      hidden: true,
      onClick: () => {
        cancelDebounce();
        searchGuard.cancel();
        suggestGuard.cancel();
        input.value = "";
        clearBtn.hidden = true;
        clear(suggestBox);
        suggestBox.hidden = true;
        clear(resultsBox);
        statusEl.hidden = true;
      },
    },
    "✕",
  );

  const submitBtn = el(
    "button",
    {
      type: "submit",
      class: "btn-primary search-submit",
    },
    translate(ctx, "searchButton"),
  );

  const suggestBox = el("div", {
    class: "search-suggestions",
    role: "listbox",
    "aria-label": translate(ctx, "searchSuggestions"),
    hidden: true,
  });

  const statusEl = el("p", { class: "note", hidden: true });
  const resultsBox = el("div", { class: "search-results" });

  function cancelDebounce() {
    if (debounceTimer !== null) {
      clearTimeout(debounceTimer);
      debounceTimer = null;
    }
  }

  function suggestionText(item) {
    if (typeof item === "string") return item;
    if (item && typeof item === "object") {
      return String(item.text || item.title || item.name || item.query || "");
    }
    return "";
  }

  function renderSuggestions(items) {
    clear(suggestBox);
    const list = items.map(suggestionText).filter(Boolean);
    if (list.length === 0) {
      suggestBox.hidden = true;
      return;
    }
    for (const label of list) {
      suggestBox.append(
        el(
          "button",
          {
            type: "button",
            class: "suggestion-item",
            role: "option",
            onClick: () => {
              cancelDebounce();
              suggestGuard.cancel();
              input.value = label;
              clearBtn.hidden = false;
              suggestBox.hidden = true;
              runSearch(label);
            },
          },
          label,
        ),
      );
    }
    suggestBox.hidden = false;
  }

  function renderResults(artists, tracks) {
    clear(resultsBox);
    if (artists.length === 0 && tracks.length === 0) {
      statusEl.textContent = translate(ctx, "searchNoResults");
      statusEl.className = "note";
      statusEl.hidden = false;
      return;
    }
    statusEl.hidden = true;

    if (artists.length > 0) {
      const grid = el("div", { class: "catalog-grid artist-grid" });
      for (const artist of artists) grid.append(buildArtistCard(artist, ctx));
      resultsBox.append(
        el(
          "section",
          { class: "catalog-section" },
          el("h2", { class: "section-title", text: translate(ctx, "searchArtists") }),
          grid,
        ),
      );
    }

    if (tracks.length > 0) {
      const { queueItems, indexMap } = buildPlayableQueue(tracks);
      const list = el("div", { class: "track-list" });
      tracks.forEach((track, i) => {
        list.append(
          buildTrackRow(track, {
            ctx,
            queueItems,
            playableIndex: indexMap.has(i) ? indexMap.get(i) : -1,
            favSet,
            showArtistLink: true,
            showAlbumLink: true,
          }),
        );
      });
      resultsBox.append(
        el(
          "section",
          { class: "catalog-section" },
          el("h2", { class: "section-title", text: translate(ctx, "searchTracks") }),
          list,
        ),
      );
    }
  }

  async function loadFavorites(tracks, req) {
    if (!ctx || !ctx.api || typeof ctx.api.favoritesContains !== "function") return;
    const ids = tracks.map((t) => String(t.id || "")).filter(Boolean);
    if (ids.length === 0) return;
    try {
      const res = await ctx.api.favoritesContains(ids, { signal: req.signal });
      if (!req.isCurrent()) return;
      const found =
        res && Array.isArray(res.track_ids)
          ? res.track_ids
          : res && Array.isArray(res.favorites)
            ? res.favorites
            : [];
      favSet = new Set(found.map((id) => String(id)));
    } catch {
      // Non-fatal: favorite state simply starts unmarked.
    }
  }

  async function runSuggest(q) {
    const req = suggestGuard.next();
    try {
      const data = await ctx.api.suggest(q, { signal: req.signal });
      if (!req.isCurrent()) return;
      const items = data && Array.isArray(data.suggestions) ? data.suggestions : [];
      renderSuggestions(items);
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      suggestBox.hidden = true;
    }
  }

  async function runSearch(rawQuery) {
    const q = String(rawQuery || "").trim();
    if (
      typeof window !== "undefined" &&
      window.history &&
      typeof window.history.replaceState === "function" &&
      window.location &&
      String(window.location.hash || "").startsWith("#/search")
    ) {
      const nextHash = q ? `#/search?q=${encodeURIComponent(q)}` : "#/search";
      if (window.location.hash !== nextHash) {
        try {
          window.history.replaceState(null, "", nextHash);
        } catch {
          // Ignore restricted history API errors.
        }
      }
    }
    if (!q || !ctx || !ctx.api) {
      searchGuard.cancel();
      clear(resultsBox);
      statusEl.hidden = true;
      return;
    }
    const req = searchGuard.next();
    statusEl.textContent = translate(ctx, "stateLoading");
    statusEl.className = "note";
    statusEl.hidden = false;
    clear(resultsBox);
    resultsBox.append(
      el(
        "div",
        { class: "quick-grid", "aria-hidden": "true" },
        el("div", { class: "skeleton-tile" }),
        el("div", { class: "skeleton-tile" }),
      ),
      el(
        "div",
        { class: "catalog-grid", "aria-hidden": "true" },
        el("div", { class: "skeleton-card" }),
        el("div", { class: "skeleton-card" }),
      ),
    );
    try {
      const data = await ctx.api.search(q, SEARCH_LIMIT, { signal: req.signal });
      if (!req.isCurrent()) return;
      const artists = data && Array.isArray(data.artists) ? data.artists : [];
      const tracks = data && Array.isArray(data.tracks) ? data.tracks : [];
      await loadFavorites(tracks, req);
      if (!req.isCurrent()) return;
      renderResults(artists, tracks);
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      clear(resultsBox);
      statusEl.textContent = formatCatalogError(err, ctx);
      statusEl.className = "note error";
      statusEl.hidden = false;
      resultsBox.append(
        el(
          "button",
          {
            type: "button",
            class: "btn-ghost",
            dataset: { action: "search-retry" },
            onClick: () => runSearch(q),
          },
          translate(ctx, "stateRetry"),
        ),
      );
    }
  }

  function scheduleQuery() {
    cancelDebounce();
    searchGuard.cancel();
    suggestGuard.cancel();
    const q = String(input.value || "").trim();
    clearBtn.hidden = !q;
    if (!q) {
      clear(suggestBox);
      suggestBox.hidden = true;
      clear(resultsBox);
      statusEl.hidden = true;
      return;
    }
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      if (searchGuard.isDisposed()) return;
      runSuggest(q);
      runSearch(q);
    }, SEARCH_DEBOUNCE_MS);
  }

  input.addEventListener("input", scheduleQuery);

  const form = el(
    "form",
    {
      class: "search-form",
      onSubmit: (ev) => {
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        cancelDebounce();
        suggestGuard.cancel();
        suggestBox.hidden = true;
        runSearch(input.value);
      },
    },
    input,
    clearBtn,
    submitBtn,
  );

  clear(root);
  root.append(
    el("h1", { class: "screen-title", text: translate(ctx, "searchTitle") }),
    form,
    suggestBox,
    statusEl,
    resultsBox,
  );

  const initialQuery = params && typeof params.q === "string" ? params.q.trim() : "";
  if (initialQuery) {
    input.value = initialQuery;
    clearBtn.hidden = false;
    runSearch(initialQuery);
  }

  return {
    dispose: () => {
      cancelDebounce();
      searchGuard.dispose();
      suggestGuard.dispose();
      clear(root);
    },
  };
}

export function mountArtistView(root, ctx, params = {}) {
  const guard = createGuard();
  const statusEl = el("p", { class: "note", text: translate(ctx, "stateLoading") });
  const contentEl = el("div", { class: "artist-view" });

  function renderArtist(data, req) {
    clear(contentEl);
    const artist = (data && data.artist) || {};
    const artistName = String(artist.name || params.name || params.key || translate(ctx, "artistTitle"));
    const photoUrl = artistPhotoUrl(artist);
    const topTracks = data && Array.isArray(data.top_tracks)
      ? data.top_tracks
      : data && Array.isArray(data.tracks)
        ? data.tracks
        : [];
    const albums = data && Array.isArray(data.albums) ? data.albums : [];
    const { queueItems, indexMap } = buildPlayableQueue(topTracks, artistName, photoUrl);

    const playAllBtn = el(
      "button",
      {
        type: "button",
        class: "btn btn-primary artist-play-btn",
        disabled: queueItems.length === 0,
        onClick: () => {
          if (ctx && ctx.player && queueItems.length > 0) {
            ctx.player.playQueue(queueItems, 0);
          }
        },
      },
      createIcon("play", { className: "ui-icon ui-icon-sm" }),
      translate(ctx, "artistPlayAll"),
    );

    const photoCredit = typeof artist.photo_credit === "string" ? artist.photo_credit.trim() : "";
    const effectivePhoto = photoUrl && (!Object.prototype.hasOwnProperty.call(artist, "photo_credit") || photoCredit)
      ? photoUrl
      : null;

    const hero = el(
      "header",
      { class: "artist-hero card" },
      coverImg(effectivePhoto, artistName, "avatar artist-hero-photo"),
      el(
        "div",
        { class: "artist-hero-meta" },
        el("h1", { class: "screen-title artist-hero-title", text: artistName }),
        photoCredit ? el("p", { class: "artist-photo-credit", text: photoCredit }) : null,
        playAllBtn,
      ),
    );

    contentEl.append(hero);

    if (topTracks.length > 0) {
      const favSet = new Set();
      const trackList = el("div", { class: "track-list" });
      const rowFavButtons = new Map();
      topTracks.forEach((track, i) => {
        const row = buildTrackRow(track, {
          ctx,
          index: i + 1,
          fallbackArtist: artistName,
          fallbackArtwork: photoUrl,
          queueItems,
          playableIndex: indexMap.has(i) ? indexMap.get(i) : -1,
          favSet,
          showAlbumLink: true,
        });
        const tid = String(track.id || "");
        if (tid && typeof row.querySelector === "function") {
          const btn = row.querySelector(".track-fav-btn");
          if (btn) rowFavButtons.set(tid, btn);
        }
        trackList.append(row);
      });
      contentEl.append(
        el(
          "section",
          { class: "catalog-section" },
          el("h2", { class: "section-title", text: translate(ctx, "artistTopTracks") }),
          trackList,
        ),
      );
      if (ctx && ctx.api && typeof ctx.api.favoritesContains === "function") {
        const ids = topTracks.map((t) => String(t.id || "")).filter(Boolean);
        if (ids.length > 0) {
          const favReq = req;
          Promise.resolve(ctx.api.favoritesContains(ids, { signal: favReq.signal }))
            .then((res) => {
              if (!favReq.isCurrent()) return;
              const found =
                res && Array.isArray(res.track_ids)
                  ? res.track_ids
                  : res && Array.isArray(res.favorites)
                    ? res.favorites
                    : [];
              for (const rawId of found) {
                const sid = String(rawId);
                favSet.add(sid);
                const btn = rowFavButtons.get(sid);
                if (btn) {
                  const label = translate(ctx, "libraryRemoveFavorite");
                  btn.setAttribute("aria-pressed", "true");
                  btn.setAttribute("aria-label", label);
                  btn.setAttribute("title", label);
                  clear(btn);
                  btn.append(createIcon("heartFilled", { className: "ui-icon ui-icon-sm" }));
                }
              }
            })
            .catch(() => {
              // Non-fatal: favorite indicators remain unmarked.
            });
        }
      }
    }

    const bioText =
      typeof artist.bio === "string" && artist.bio.trim()
        ? artist.bio.trim()
        : data && typeof data.bio === "string" && data.bio.trim()
          ? data.bio.trim()
          : "";
    const similarList =
      data && Array.isArray(data.similar)
        ? data.similar
        : Array.isArray(artist.similar)
          ? artist.similar
          : [];

    if (bioText) {
      contentEl.append(el("p", { class: "note artist-bio", text: bioText }));
    }

    if (albums.length > 0) {
      const buckets = {
        album: [],
        single: [],
        compilation: [],
      };
      for (const album of albums) {
        const kind = String((album && album.kind) || "album").toLowerCase();
        if (kind === "single" || kind === "ep" || kind === "singles") {
          buckets.single.push(album);
        } else if (kind === "compilation" || kind === "live") {
          buckets.compilation.push(album);
        } else {
          buckets.album.push(album);
        }
      }
      const sections = [
        { list: buckets.album, title: translate(ctx, "artistAlbums") },
        { list: buckets.single, title: translate(ctx, "artistSingles") },
        { list: buckets.compilation, title: translate(ctx, "artistCompilations") },
      ];
      for (const sec of sections) {
        if (sec.list.length === 0) continue;
        const grid = el("div", { class: "catalog-grid album-grid" });
        for (const album of sec.list) grid.append(buildAlbumCard(album, ctx));
        contentEl.append(
          el(
            "section",
            { class: "catalog-section" },
            el("h2", { class: "section-title", text: sec.title }),
            grid,
          ),
        );
      }
    }

    if (similarList.length > 0) {
      const simRow = el("div", { class: "artist-similar-row" });
      for (const sim of similarList) {
        const simName = typeof sim === "string" ? sim : String((sim && sim.name) || "");
        if (!simName) continue;
        simRow.append(
          el(
            "button",
            {
              type: "button",
              class: "chip",
              onClick: () =>
                navigateArtist(ctx, typeof sim === "object" && sim ? sim : { name: simName }),
            },
            simName,
          ),
        );
      }
      if (simRow.children.length > 0) {
        contentEl.append(
          el(
            "section",
            { class: "catalog-section" },
            el("h2", { class: "section-title", text: translate(ctx, "artistSimilar") }),
            simRow,
          ),
        );
      }
    }
  }

  async function load() {
    if (!ctx || !ctx.api) {
      statusEl.textContent = translate(ctx, "errorUnknown");
      statusEl.className = "note error";
      return;
    }
    const req = guard.next();
    const query = {};
    if (params && params.name) query.name = String(params.name);
    else if (params && params.id) query.id = String(params.id);
    else if (params && params.key) {
      const key = String(params.key);
      if (UUID_RE.test(key)) query.id = key;
      else query.name = key;
    }
    try {
      const data = await ctx.api.getArtist(query, { signal: req.signal });
      if (!req.isCurrent()) return;
      statusEl.hidden = true;
      renderArtist(data, req);
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      statusEl.textContent = formatCatalogError(err, ctx);
      statusEl.className = "note error";
      statusEl.hidden = false;
    }
  }

  const backBtn = el(
    "button",
    {
      type: "button",
      class: "btn-ghost catalog-back-btn",
      onClick: () => {
        if (typeof window !== "undefined" && window.history && window.history.length > 1) {
          window.history.back();
          return;
        }
        if (ctx && typeof ctx.navigate === "function") ctx.navigate("home");
      },
    },
    `← ${translate(ctx, "stateBack")}`,
  );

  clear(root);
  root.append(backBtn, statusEl, contentEl);
  load();

  return {
    dispose: () => {
      guard.dispose();
      clear(root);
    },
  };
}

export function mountAlbumView(root, ctx, params = {}) {
  const guard = createGuard();
  const albumId = params && (params.albumId || params.id) ? String(params.albumId || params.id) : "";
  const statusEl = el("p", { class: "note", text: translate(ctx, "stateLoading") });
  const contentEl = el("div", { class: "album-view" });

  function renderAlbum(data, req) {
    clear(contentEl);
    const album = (data && data.album) || data || {};
    const id = String(album.id || albumId);
    const title = String(album.title || translate(ctx, "albumTitle"));
    const artistName = String(album.artist || (data && data.artist) || "");
    const year = album.year ? String(album.year) : "";
    const coverUrl = albumCoverUrl(album, id);
    const tracks = Array.isArray(album.tracks)
      ? album.tracks
      : data && Array.isArray(data.tracks)
        ? data.tracks
        : [];
    const { queueItems, indexMap } = buildPlayableQueue(tracks, artistName, coverUrl);

    const playAlbumBtn = el(
      "button",
      {
        type: "button",
        class: "btn-primary album-play-btn",
        disabled: queueItems.length === 0,
        onClick: () => {
          if (ctx && ctx.player && queueItems.length > 0) {
            ctx.player.playQueue(queueItems, 0);
          }
        },
      },
      translate(ctx, "albumPlayAll"),
    );

    const artistBtn = artistName
      ? el(
          "button",
          {
            type: "button",
            class: "btn-link album-artist-link",
            onClick: () => navigateArtist(ctx, { name: artistName }),
          },
          artistName,
        )
      : null;

    const header = el(
      "header",
      { class: "album-hero card" },
      coverImg(coverUrl, title, "cover cover-album"),
      el(
        "div",
        { class: "album-hero-meta" },
        el("h1", { class: "screen-title album-hero-title", text: title }),
        artistBtn,
        year ? el("p", { class: "mono-time album-year", text: `${translate(ctx, "albumYear")}: ${year}` }) : null,
        playAlbumBtn,
      ),
    );

    contentEl.append(header);

    const favSet = new Set();
    const rowFavButtons = new Map();
    const trackList = el("div", { class: "track-list" });
    tracks.forEach((track, i) => {
      const num = track.position !== undefined && track.position !== null ? track.position : i + 1;
      const row = buildTrackRow(track, {
        ctx,
        index: num,
        fallbackArtist: artistName,
        fallbackArtwork: coverUrl,
        queueItems,
        playableIndex: indexMap.has(i) ? indexMap.get(i) : -1,
        favSet,
      });
      const tid = String(track.id || "");
      if (tid && typeof row.querySelector === "function") {
        const btn = row.querySelector(".track-fav-btn");
        if (btn) rowFavButtons.set(tid, btn);
      }
      trackList.append(row);
    });

    contentEl.append(
      el(
        "section",
        { class: "catalog-section" },
        el("h2", { class: "section-title", text: translate(ctx, "albumTracks") }),
        trackList,
      ),
    );

    if (ctx && ctx.api && typeof ctx.api.favoritesContains === "function") {
      const ids = tracks.map((t) => String(t.id || "")).filter(Boolean);
      if (ids.length > 0) {
        Promise.resolve(ctx.api.favoritesContains(ids, { signal: req.signal }))
          .then((res) => {
            if (!req.isCurrent()) return;
            const found =
              res && Array.isArray(res.track_ids)
                ? res.track_ids
                : res && Array.isArray(res.favorites)
                  ? res.favorites
                  : [];
            for (const rawId of found) {
              const sid = String(rawId);
              favSet.add(sid);
              const btn = rowFavButtons.get(sid);
              if (btn) {
                const label = translate(ctx, "libraryRemoveFavorite");
                btn.setAttribute("aria-pressed", "true");
                btn.setAttribute("aria-label", label);
                btn.setAttribute("title", label);
                clear(btn);
                btn.append(createIcon("heartFilled", { className: "ui-icon ui-icon-sm" }));
              }
            }
          })
          .catch(() => {
            // Non-fatal: favorite indicators remain unmarked.
          });
      }
    }
  }

  async function load() {
    if (!albumId || !ctx || !ctx.api) {
      statusEl.textContent = translate(ctx, "errorNotFound");
      statusEl.className = "note error";
      return;
    }
    const req = guard.next();
    try {
      const data = await ctx.api.getAlbum(albumId, { signal: req.signal });
      if (!req.isCurrent()) return;
      statusEl.hidden = true;
      renderAlbum(data, req);
    } catch (err) {
      if (!req.isCurrent() || isAbortError(err)) return;
      statusEl.textContent = formatCatalogError(err, ctx);
      statusEl.className = "note error";
      statusEl.hidden = false;
    }
  }

  const backBtn = el(
    "button",
    {
      type: "button",
      class: "btn-ghost catalog-back-btn",
      onClick: () => {
        if (typeof window !== "undefined" && window.history && window.history.length > 1) {
          window.history.back();
          return;
        }
        if (ctx && typeof ctx.navigate === "function") ctx.navigate("home");
      },
    },
    `← ${translate(ctx, "stateBack")}`,
  );

  clear(root);
  root.append(backBtn, statusEl, contentEl);
  load();

  return {
    dispose: () => {
      guard.dispose();
      clear(root);
    },
  };
}
