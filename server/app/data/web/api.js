/**
 * In-memory Bearer API client with media-ticket renewal and multi-tab sync.
 */

const COOKIE_PATHS = new Set([
  "/v1/auth/web-session",
  "/v1/auth/web-refresh",
  "/v1/auth/web-logout",
  "/v1/auth/media-cookie",
  "/v1/auth/logout",
]);
const AUTH_CHANNEL_NAME = "apertonodo-auth";
const PENDING_LOGOUT_STORAGE_KEY = "apertonodo:pending_logout";
const MEDIA_COOKIE_RENEW_MS = 20 * 60 * 1000;
const MEDIA_COOKIE_SKEW_MS = 60 * 1000;

function readPendingLogoutFlag() {
  try {
    if (typeof localStorage !== "undefined" && localStorage) {
      return localStorage.getItem(PENDING_LOGOUT_STORAGE_KEY) === "1";
    }
  } catch {
    // Storage unavailable in restricted browser contexts.
  }
  return false;
}

function writePendingLogoutFlag(pending) {
  try {
    if (typeof localStorage !== "undefined" && localStorage) {
      if (pending) {
        localStorage.setItem(PENDING_LOGOUT_STORAGE_KEY, "1");
      } else {
        localStorage.removeItem(PENDING_LOGOUT_STORAGE_KEY);
      }
    }
  } catch {
    // Ignore storage quota or private-mode restrictions.
  }
}

const PLAY_BOOK_PART_RE = /^\/v1\/books\/[^/]+\/play$/;

function isSafeRetryRequest(method, basePath) {
  const upper = String(method).toUpperCase();
  if (upper === "GET" || upper === "HEAD") return true;
  if (upper !== "POST") return false;
  return (
    basePath === "/v1/auth/media-cookie" ||
    basePath === "/v1/favorites/contains" ||
    basePath === "/v1/ratings/of" ||
    basePath === "/v1/playback" ||
    PLAY_BOOK_PART_RE.test(basePath)
  );
}

export class ApiError extends Error {
  constructor(message, { status = 0, code = "error", retryAfter = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

function buildQuery(params) {
  if (!params || typeof params !== "object") return "";
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== null && v !== undefined && v !== "") sp.set(k, String(v));
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : "";
}

function parseContentDispositionFilename(headerValue, fallback) {
  if (!headerValue) return fallback;
  const raw = String(headerValue);
  let extracted = "";
  const extMatch = raw.match(/filename\*\s*=\s*UTF-8''([^;]+)/i);
  if (extMatch && extMatch[1]) {
    try {
      extracted = decodeURIComponent(extMatch[1].trim().replace(/^["']|["']$/g, ""));
    } catch {
      extracted = extMatch[1].trim().replace(/^["']|["']$/g, "");
    }
  } else {
    const basicMatch = raw.match(/filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\s]+)/i);
    if (basicMatch) {
      extracted = (basicMatch[1] || basicMatch[2] || "").trim();
    }
  }
  const safe = extracted
    .replace(/[/\\]/g, "")
    .replace(/[\u0000-\u001f\u007f]/g, "")
    .trim();
  return safe || fallback;
}

function splitParamsAndOpts(paramsOrOpts, maybeOpts) {
  if (maybeOpts !== undefined) {
    return { params: paramsOrOpts, opts: maybeOpts };
  }
  if (
    paramsOrOpts &&
    typeof paramsOrOpts === "object" &&
    ("signal" in paramsOrOpts ||
      "headers" in paramsOrOpts ||
      "keepalive" in paramsOrOpts ||
      "skipAuth" in paramsOrOpts)
  ) {
    return { params: undefined, opts: paramsOrOpts };
  }
  return { params: paramsOrOpts, opts: undefined };
}

const DISLIKED_PAGE_LIMIT = 500;
const DISLIKED_MAX_PAGES = 100;

function parseRetryAfter(headerValue) {
  if (!headerValue) return null;
  const trimmed = String(headerValue).trim();
  if (!trimmed) return null;
  const num = Number(trimmed);
  if (Number.isFinite(num) && num >= 0) return num;
  const ts = Date.parse(trimmed);
  if (Number.isFinite(ts)) {
    return Math.max(0, Math.ceil((ts - Date.now()) / 1000));
  }
  return null;
}

function isCookieRequest(method, basePath) {
  return String(method).toUpperCase() === "POST" && COOKIE_PATHS.has(basePath);
}

let senderCounter = 0;

function makeSenderId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  senderCounter += 1;
  return `tab-${Date.now()}-${senderCounter}-${Math.random().toString(36).slice(2)}`;
}

export function createApiClient({ onUnauthorized = null, onAccountChanged = null } = {}) {
  let token = null;
  let user = null;
  let mediaCookieExpiresAt = 0;
  let renewTimer = null;
  let disposed = false;
  let authEpoch = 0;
  let pendingLogoutMem = readPendingLogoutFlag();
  let refreshPromise = null;
  let mediaCookiePromise = null;
  let pendingLogoutRetryPromise = null;
  const senderId = makeSenderId();

  function currentUserId() {
    if (!user || user.id === undefined || user.id === null || user.id === "") return null;
    return String(user.id);
  }

  function hasPendingLogout() {
    return pendingLogoutMem || readPendingLogoutFlag();
  }

  function setPendingLogout(pending) {
    pendingLogoutMem = Boolean(pending);
    writePendingLogoutFlag(pendingLogoutMem);
  }

  const channel =
    typeof BroadcastChannel === "function"
      ? new BroadcastChannel(AUTH_CHANNEL_NAME)
      : null;

  function stopRenewTimer() {
    if (renewTimer !== null) {
      clearInterval(renewTimer);
      renewTimer = null;
    }
  }

  function startRenewTimer() {
    stopRenewTimer();
    if (disposed || !token) return;
    renewTimer = setInterval(() => {
      if (!disposed && token) {
        ensureMediaCookie(true).catch(() => null);
      }
    }, MEDIA_COOKIE_RENEW_MS);
    if (renewTimer && typeof renewTimer.unref === "function") {
      renewTimer.unref();
    }
  }

  function broadcast(payload) {
    if (!channel || disposed) return;
    try {
      channel.postMessage({ ...payload, senderId });
    } catch {
      // Closed or unavailable BroadcastChannel must not break auth flow.
    }
  }

  function clearMemorySession() {
    authEpoch += 1;
    stopRenewTimer();
    token = null;
    user = null;
    mediaCookieExpiresAt = 0;
  }

  function setSession(nextToken, nextUser, { notify = true } = {}) {
    authEpoch += 1;
    const prevId = user && user.id !== undefined ? user.id : null;
    token = nextToken || null;
    user = nextUser || null;
    mediaCookieExpiresAt = 0;
    if (token) {
      startRenewTimer();
    } else {
      stopRenewTimer();
    }
    const nextId = user && user.id !== undefined ? user.id : null;
    if (notify && onAccountChanged && prevId !== nextId) {
      onAccountChanged(user);
    }
  }

  function onVisibilityChange() {
    if (disposed || !token) return;
    if (typeof document !== "undefined" && document.visibilityState === "visible") {
      ensureMediaCookie(false).catch(() => null);
    }
  }

  function onChannelMessage(ev) {
    if (disposed) return;
    const msg = ev && ev.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.senderId && msg.senderId === senderId) return;
    if (msg.type === "logout") {
      if (msg.pending === true) {
        setPendingLogout(true);
      } else if (msg.pending === false) {
        setPendingLogout(false);
      }
      clearMemorySession();
      if (onUnauthorized) onUnauthorized();
    } else if (msg.type === "account_changed" || msg.type === "account-changed") {
      setPendingLogout(false);
      clearMemorySession();
      if (onAccountChanged) onAccountChanged(null);
    }
  }

  function onOnline() {
    if (disposed) return;
    if (hasPendingLogout() && !token) {
      completePendingLogout().catch(() => false);
    }
  }

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", onVisibilityChange);
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("online", onOnline);
  }
  if (channel && typeof channel.addEventListener === "function") {
    channel.addEventListener("message", onChannelMessage);
  }

  async function refreshAccessToken() {
    if (disposed || hasPendingLogout()) return { ok: false, reason: "unauthorized" };
    if (refreshPromise) return refreshPromise;
    const startEpoch = authEpoch;
    const prevToken = token;
    const prevUserId = currentUserId();
    refreshPromise = (async () => {
      try {
        const res = await request("POST", "/v1/auth/web-refresh", undefined, {
          skipAuth: true,
          skipRefresh: true,
          headers: { "X-Requested-With": "Apertono-Web" },
        });
        if (
          disposed ||
          hasPendingLogout() ||
          authEpoch !== startEpoch ||
          token !== prevToken
        ) {
          return { ok: false, reason: "stale" };
        }
        if (!res || !res.token) {
          return { ok: false, reason: "unauthorized" };
        }
        const nextId =
          res.user_id !== undefined && res.user_id !== null
            ? String(res.user_id)
            : res.user && res.user.id !== undefined && res.user.id !== null
              ? String(res.user.id)
              : prevUserId;
        if (prevUserId !== null && nextId !== null && nextId !== prevUserId) {
          clearMemorySession();
          if (onAccountChanged) onAccountChanged(null);
          return { ok: false, reason: "account_changed" };
        }
        const nextUser = {
          id: nextId,
          username: res.username || (res.user && res.user.username) || (user && user.username) || "",
        };
        setSession(res.token, nextUser, { notify: false });
        const refreshedEpoch = authEpoch;
        const refreshedToken = res.token;
        await ensureMediaCookie(true, { skipRefresh: true }).catch(() => null);
        const active = !disposed && authEpoch === refreshedEpoch && token === refreshedToken;
        return active
          ? { ok: true, userId: currentUserId() }
          : { ok: false, reason: "stale" };
      } catch (err) {
        const status = err && typeof err.status === "number" ? err.status : 0;
        if (status === 0 || status >= 500) {
          return { ok: false, reason: "transient", error: err };
        }
        return { ok: false, reason: "unauthorized" };
      } finally {
        refreshPromise = null;
      }
    })();
    return refreshPromise;
  }

  async function completePendingLogout() {
    if (disposed) return false;
    if (!hasPendingLogout()) return true;
    if (pendingLogoutRetryPromise) return pendingLogoutRetryPromise;
    const startEpoch = authEpoch;
    pendingLogoutRetryPromise = (async () => {
      try {
        await request("POST", "/v1/auth/web-logout", undefined, {
          skipAuth: true,
          skipRefresh: true,
          keepalive: true,
          headers: { "X-Requested-With": "Apertono-Web" },
        });
        if (!disposed && authEpoch === startEpoch) {
          setPendingLogout(false);
          broadcast({ type: "logout", pending: false });
        }
        return true;
      } catch {
        return false;
      } finally {
        pendingLogoutRetryPromise = null;
      }
    })();
    return pendingLogoutRetryPromise;
  }

  async function request(method, path, body = undefined, opts = {}) {
    if (disposed) throw new ApiError("Client disposed", { status: 0, code: "disposed" });
    const basePath = String(path).split("?")[0];
    const includeCookies = isCookieRequest(method, basePath);
    const headers = { Accept: "application/json", ...(opts.headers || {}) };
    const sentToken = !opts.skipAuth ? token : null;
    const sentUserId = !opts.skipAuth ? currentUserId() : null;
    if (sentToken) {
      headers.Authorization = `Bearer ${sentToken}`;
    }
    const init = {
      method,
      headers,
      credentials: includeCookies ? "same-origin" : "omit",
      signal: opts.signal,
      keepalive: Boolean(opts.keepalive),
    };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }

    const resp = await fetch(path, init);
    if (resp.status === 401 && sentToken && !opts.skipAuth) {
      const sameToken = token === sentToken;
      const samePrincipal =
        sentUserId === null || currentUserId() === null || sentUserId === currentUserId();
      if (!sameToken) {
        if (
          token &&
          samePrincipal &&
          !opts.skipRefresh &&
          !opts._retried &&
          !hasPendingLogout() &&
          isSafeRetryRequest(method, basePath)
        ) {
          return request(method, path, body, { ...opts, _retried: true });
        }
      } else if (!opts.skipRefresh && !opts._retried && !hasPendingLogout()) {
        const refreshed = await refreshAccessToken();
        const afterUserId = currentUserId();
        const principalMatches =
          sentUserId === null || afterUserId === null || sentUserId === afterUserId;
        if (refreshed && refreshed.ok && token && principalMatches) {
          if (isSafeRetryRequest(method, basePath)) {
            return request(method, path, body, { ...opts, _retried: true });
          }
          // Do not automatically retry mutating requests; leave refreshed session active.
        } else if (refreshed && refreshed.reason === "transient") {
          // Temporary 5xx/network failure on web-refresh: preserve in-memory session.
          if (refreshed.error instanceof ApiError) throw refreshed.error;
          throw new ApiError("Service temporarily unavailable", {
            status: 503,
            code: "service_unavailable",
          });
        } else if (
          (!refreshed || refreshed.reason === "unauthorized") &&
          token === sentToken
        ) {
          clearMemorySession();
          if (onUnauthorized) onUnauthorized();
        }
      } else if (!opts.skipRefresh) {
        clearMemorySession();
        if (onUnauthorized) onUnauthorized();
      }
    }

    if (resp.status === 204) return null;
    const ct = resp.headers && typeof resp.headers.get === "function"
      ? (resp.headers.get("content-type") || "")
      : "";
    const isJson = ct.includes("application/json");
    const payload = isJson ? await resp.json().catch(() => null) : null;

    if (!resp.ok) {
      const code =
        (payload && (payload.code || payload.status || payload.error)) || `http_${resp.status}`;
      const msg = (payload && (payload.detail || payload.message)) || String(code);
      const retryHeader =
        resp.headers && typeof resp.headers.get === "function"
          ? resp.headers.get("retry-after")
          : null;
      throw new ApiError(msg, {
        status: resp.status,
        code: String(code),
        retryAfter: parseRetryAfter(retryHeader),
      });
    }
    return payload;
  }

  async function ensureMediaCookie(force = false, opts = {}) {
    if (!token) return null;
    const now = Date.now();
    if (!force && mediaCookieExpiresAt > now + MEDIA_COOKIE_SKEW_MS) {
      return { status: "ok", cached: true };
    }
    if (mediaCookiePromise && !force) return mediaCookiePromise;
    const reqOpts = opts && opts.skipRefresh ? { skipRefresh: true } : {};
    const promise = (async () => {
      try {
        const res = await request("POST", "/v1/auth/media-cookie", undefined, reqOpts);
        const ttl = res && Number(res.expires_in) > 0 ? Number(res.expires_in) : 1800;
        mediaCookieExpiresAt = Date.now() + ttl * 1000;
        return res;
      } finally {
        if (mediaCookiePromise === promise) mediaCookiePromise = null;
      }
    })();
    mediaCookiePromise = promise;
    return promise;
  }

  async function ensureWebSession() {
    if (!token) return null;
    try {
      return await request("POST", "/v1/auth/web-session", undefined, { skipRefresh: true });
    } catch {
      // Best-effort refresh cookie issuance; login still succeeds if unavailable.
      return null;
    }
  }

  async function restoreSession() {
    if (disposed) return false;
    if (hasPendingLogout()) {
      await completePendingLogout().catch(() => false);
      return false;
    }
    const startEpoch = authEpoch;
    try {
      const res = await request("POST", "/v1/auth/web-refresh", undefined, {
        skipAuth: true,
        skipRefresh: true,
        headers: { "X-Requested-With": "Apertono-Web" },
      });
      if (disposed || hasPendingLogout() || startEpoch !== authEpoch || !res || !res.token) {
        return false;
      }
      const nextUser = {
        id:
          res.user_id !== undefined && res.user_id !== null
            ? String(res.user_id)
            : res.user && res.user.id !== undefined && res.user.id !== null
              ? String(res.user.id)
              : null,
        username: res.username || (res.user && res.user.username) || "",
      };
      setSession(res.token, nextUser, { notify: false });
      const sessionEpoch = authEpoch;
      const sessionToken = res.token;
      await ensureMediaCookie(true, { skipRefresh: true }).catch(() => null);
      return !disposed && authEpoch === sessionEpoch && token === sessionToken;
    } catch {
      return false;
    }
  }

  async function finishAuth(res, fallbackUsername) {
    const nextToken = res && res.token ? res.token : null;
    const rawUser = res && res.user && typeof res.user === "object" ? res.user : null;
    const rawId =
      rawUser && rawUser.id !== undefined && rawUser.id !== null
        ? rawUser.id
        : res && res.user_id !== undefined && res.user_id !== null
          ? res.user_id
          : null;
    const nextUser = {
      ...(rawUser || {}),
      id: rawId !== null ? String(rawId) : null,
      username:
        (rawUser && rawUser.username) || (res && res.username) || fallbackUsername || "",
    };
    const nextId = nextUser.id;
    if (nextToken) {
      setPendingLogout(false);
    }
    setSession(nextToken, nextUser);
    if (token && token === nextToken) {
      await ensureWebSession();
      if (!disposed && token === nextToken) {
        broadcast({ type: "account_changed", userId: nextId });
        await ensureMediaCookie(true, { skipRefresh: true }).catch(() => null);
      }
    }
    return res;
  }

  async function login(username, password, deviceName = "Web Player") {
    const res = await request(
      "POST",
      "/v1/auth/login",
      { username, password, device_name: deviceName },
      { skipAuth: true },
    );
    return finishAuth(res, username);
  }

  async function claim(username, code, password, deviceName = "Web Player") {
    const res = await request(
      "POST",
      "/v1/auth/claim",
      { username, code, password, device_name: deviceName },
      { skipAuth: true },
    );
    return finishAuth(res, username);
  }

  async function logout() {
    const sentToken = token;
    const hadToken = Boolean(sentToken);
    setPendingLogout(true);
    setSession(null, null);
    const logoutEpoch = authEpoch;
    let confirmed = !hadToken;
    let lastError = null;
    if (hadToken) {
      try {
        await request("POST", "/v1/auth/logout", undefined, {
          skipAuth: true,
          skipRefresh: true,
          keepalive: true,
          headers: { Authorization: `Bearer ${sentToken}` },
        });
        confirmed = true;
      } catch (err) {
        lastError = err;
        if (err && err.status === 401) {
          try {
            await request("POST", "/v1/auth/web-logout", undefined, {
              skipAuth: true,
              skipRefresh: true,
              keepalive: true,
              headers: { "X-Requested-With": "Apertono-Web" },
            });
            confirmed = true;
            lastError = null;
          } catch (fallbackErr) {
            lastError = fallbackErr;
          }
        }
      }
    }
    if (authEpoch === logoutEpoch) {
      if (confirmed) {
        setPendingLogout(false);
        broadcast({ type: "logout", pending: false });
      } else {
        setPendingLogout(true);
        broadcast({ type: "logout", pending: true });
      }
    }
    return { confirmed, error: lastError };
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    clearMemorySession();
    if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
      document.removeEventListener("visibilitychange", onVisibilityChange);
    }
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("online", onOnline);
    }
    if (channel) {
      if (typeof channel.removeEventListener === "function") {
        channel.removeEventListener("message", onChannelMessage);
      }
      if (typeof channel.close === "function") {
        channel.close();
      }
    }
  }

  async function exportPlaylist(id, format = "m3u", _retried = false) {
    if (disposed) throw new ApiError("Client disposed", { status: 0, code: "disposed" });
    const fmt = format === "xspf" ? "xspf" : "m3u";
    const fallbackName = `playlist.${fmt === "xspf" ? "xspf" : "m3u8"}`;
    const headers = {};
    const sentToken = token ? token : null;
    if (sentToken) {
      headers.Authorization = `Bearer ${sentToken}`;
    }
    const resp = await fetch(`/v1/playlists/${enc(id)}/export${buildQuery({ format: fmt })}`, {
      method: "GET",
      headers,
      credentials: "omit",
    });
    if (resp.status === 401 && sentToken && token === sentToken) {
      const sentUserId = currentUserId();
      if (!_retried && !hasPendingLogout()) {
        const refreshed = await refreshAccessToken();
        const afterUserId = currentUserId();
        const samePrincipal =
          sentUserId === null || afterUserId === null || sentUserId === afterUserId;
        if (refreshed && refreshed.ok && token && samePrincipal) {
          return exportPlaylist(id, format, true);
        }
        if (refreshed && refreshed.reason === "transient") {
          if (refreshed.error instanceof ApiError) throw refreshed.error;
          throw new ApiError("Service temporarily unavailable", {
            status: 503,
            code: "service_unavailable",
          });
        }
      }
      if (token === sentToken) {
        clearMemorySession();
        if (onUnauthorized) onUnauthorized();
      }
    }
    if (!resp.ok) {
      const retryHeader =
        resp.headers && typeof resp.headers.get === "function"
          ? resp.headers.get("retry-after")
          : null;
      throw new ApiError(`http_${resp.status}`, {
        status: resp.status,
        code: `http_${resp.status}`,
        retryAfter: parseRetryAfter(retryHeader),
      });
    }
    let blob;
    if (typeof resp.blob === "function") {
      blob = await resp.blob();
    } else {
      const text = typeof resp.text === "function" ? await resp.text() : "";
      blob = typeof Blob === "function" ? new Blob([text]) : text;
    }
    const cd =
      resp.headers && typeof resp.headers.get === "function"
        ? resp.headers.get("content-disposition")
        : null;
    return {
      blob,
      filename: parseContentDispositionFilename(cd, fallbackName),
    };
  }

  function enc(id) {
    return encodeURIComponent(String(id));
  }

  function getFavorites(paramsOrOpts, maybeOpts) {
    const { params, opts } = splitParamsAndOpts(paramsOrOpts, maybeOpts);
    return request("GET", `/v1/favorites${buildQuery(params)}`, undefined, opts);
  }

  function getRatings(paramsOrOpts, maybeOpts) {
    const { params, opts } = splitParamsAndOpts(paramsOrOpts, maybeOpts);
    return request("GET", `/v1/ratings${buildQuery(params)}`, undefined, opts);
  }

  function getHistory(paramsOrOpts, maybeOpts) {
    const { params, opts } = splitParamsAndOpts(paramsOrOpts, maybeOpts);
    return request("GET", `/v1/history${buildQuery(params)}`, undefined, opts);
  }

  async function getAllDislikedTracks(opts) {
    const all = [];
    let offset = 0;
    for (let page = 0; page < DISLIKED_MAX_PAGES; page += 1) {
      const res = await getRatings(
        { disliked: true, limit: DISLIKED_PAGE_LIMIT, offset },
        opts,
      );
      const tracks = res && Array.isArray(res.tracks) ? res.tracks : [];
      if (!tracks.length) break;
      for (const tr of tracks) all.push(tr);
      offset += tracks.length;
      const total = res && res.total !== undefined ? Number(res.total) : NaN;
      if (Number.isFinite(total)) {
        if (offset >= total) break;
      } else if (tracks.length < DISLIKED_PAGE_LIMIT) {
        break;
      }
    }
    return all;
  }

  return {
    getToken: () => token,
    isAuthenticated: () => Boolean(token),
    getUser: () => user,
    hasPendingLogout,
    completePendingLogout,
    login,
    claim,
    logout,
    restoreSession,
    ensureMediaCookie,
    dispose,
    request,

    // Catalog & search
    search: (q, limit = 30, opts) =>
      request("GET", `/v1/search${buildQuery({ q, limit })}`, undefined, opts),
    suggest: (q, opts) => request("GET", `/v1/suggest${buildQuery({ q })}`, undefined, opts),
    getGenres: (opts) => request("GET", "/v1/genres", undefined, opts),
    getLetters: (opts) => request("GET", "/v1/letters", undefined, opts),
    getArtists: (params, opts) =>
      request("GET", `/v1/artists${buildQuery(params)}`, undefined, opts),
    getArtist: (params, opts) =>
      request("GET", `/v1/artist${buildQuery(params)}`, undefined, opts),
    getAlbum: (albumId, opts) => request("GET", `/v1/albums/${enc(albumId)}`, undefined, opts),

    // Playback & lyrics
    startPlayback: (trackId, opts = {}) =>
      request(
        "POST",
        "/v1/playback",
        {
          track_id: trackId,
          prepare: Boolean(opts.prepare),
          ...(opts.prefer ? { prefer: opts.prefer } : {}),
        },
        opts,
      ),
    playbackStatus: (playToken, opts) =>
      request("GET", `/v1/playback/${enc(playToken)}/status`, undefined, opts),
    reportPlaybackFailed: (playToken) =>
      request("POST", "/v1/playback/failed", { token: playToken }),
    getLyrics: (trackId, opts) => request("GET", `/v1/lyrics/${enc(trackId)}`, undefined, opts),

    // Home summary
    getWebHome: (opts) => request("GET", "/v1/web/home", undefined, opts),

    // Favorites
    getFavorites,
    addFavorite: (trackId) => request("POST", "/v1/favorites", { track_id: trackId }),
    removeFavorite: (trackId) => request("POST", "/v1/favorites/remove", { track_id: trackId }),
    favoritesContains: (trackIds, opts) =>
      request("POST", "/v1/favorites/contains", { track_ids: trackIds }, opts),

    // Playlists
    getPlaylists: (opts) => request("GET", "/v1/playlists", undefined, opts),
    createPlaylist: (name) => request("POST", "/v1/playlists", { name }),
    getPlaylist: (id, opts) => request("GET", `/v1/playlists/${enc(id)}`, undefined, opts),
    exportPlaylist,
    renamePlaylist: (id, name) => request("POST", `/v1/playlists/${enc(id)}/rename`, { name }),
    deletePlaylist: (id) => request("POST", `/v1/playlists/${enc(id)}/delete`),
    addPlaylistTrack: (id, trackId) =>
      request("POST", `/v1/playlists/${enc(id)}/tracks`, { track_id: trackId }),
    removePlaylistTrack: (id, trackId) =>
      request("POST", `/v1/playlists/${enc(id)}/tracks/remove`, { track_id: trackId }),
    reorderPlaylist: (id, trackIds) =>
      request("POST", `/v1/playlists/${enc(id)}/order`, { track_ids: trackIds }),

    // Ratings
    getRatings,
    getAllDislikedTracks,
    setRating: (trackId, stars, disliked = false) =>
      request("POST", "/v1/ratings", { track_id: trackId, stars, disliked }),
    ratingsOf: (trackIds, opts) =>
      request("POST", "/v1/ratings/of", { track_ids: trackIds }, opts),

    // History
    getHistory,
    recordHistory: (trackId, listenedMs = 0, listenId = undefined) =>
      request("POST", "/v1/history", {
        track_id: trackId,
        listened_ms: Math.max(0, Math.round(Number(listenedMs) || 0)),
        ...(listenId ? { listen_id: String(listenId) } : {}),
      }),
    removeHistory: (trackId, playedAt) =>
      request("POST", "/v1/history/remove", { track_id: trackId, played_at: playedAt }),
    clearHistory: () => request("POST", "/v1/history/clear"),
    getHistoryPause: (opts) => request("GET", "/v1/history/pause", undefined, opts),
    setHistoryPause: (paused, hours = undefined) => {
      if (!paused) {
        return request("POST", "/v1/history/pause", { paused: false });
      }
      const h = Number(hours);
      if (Number.isFinite(h) && h > 0) {
        const until = new Date(Date.now() + h * 3600 * 1000).toISOString();
        return request("POST", "/v1/history/pause", { paused: true, until });
      }
      return request("POST", "/v1/history/pause", { paused: true });
    },

    // OpenSubsonic API keys & Account security
    getSubsonicKeys: (opts) => request("GET", "/v1/auth/subsonic-keys", undefined, opts),
    createSubsonicKey: (label) => request("POST", "/v1/auth/subsonic-keys", { label }),
    revokeSubsonicKey: (keyId) => request("POST", `/v1/auth/subsonic-keys/${enc(keyId)}/revoke`),
    changePassword: (oldPassword, newPassword) =>
      request("POST", "/v1/auth/password", {
        old_password: oldPassword,
        new_password: newPassword,
      }),
    getDevices: (opts) => request("GET", "/v1/auth/devices", undefined, opts),

    // Imports (Spotify CSV/ZIP, Apple Music XML, M3U8, XSPF, PLS)
    createImport: (name, base64Data, opts) =>
      request("POST", "/v1/imports", { name, data: base64Data }, opts),
    getImport: (reportId, opts) => request("GET", `/v1/imports/${enc(reportId)}`, undefined, opts),
    saveImport: (reportId, payload, opts) =>
      request("POST", `/v1/imports/${enc(reportId)}/save`, payload, opts),

    // Podcasts
    getPodcasts: (opts) => request("GET", "/v1/podcasts", undefined, opts),
    searchPodcasts: (q, opts) =>
      request("GET", `/v1/podcasts/search${buildQuery({ q })}`, undefined, opts),
    previewPodcast: (feedUrl, opts) =>
      request("GET", `/v1/podcasts/preview${buildQuery({ feed_url: feedUrl })}`, undefined, opts),
    subscribePodcast: (payload) => request("POST", "/v1/podcasts/subscribe", payload),
    unsubscribePodcast: (payload) => request("POST", "/v1/podcasts/unsubscribe", payload),
    getPodcastEpisodes: (feedUrl, opts) =>
      request("GET", `/v1/podcasts/episodes${buildQuery({ feed_url: feedUrl })}`, undefined, opts),
    getPodcastNew: (opts) => request("GET", "/v1/podcasts/new", undefined, opts),
    getPodcastContinue: (opts) => request("GET", "/v1/podcasts/continue", undefined, opts),
    getPodcastProgress: (params, opts) =>
      request("GET", `/v1/podcasts/progress${buildQuery(params)}`, undefined, opts),
    savePodcastProgress: (payload) => request("POST", "/v1/podcasts/progress", payload),

    // Audiobooks
    getBookShelf: (opts) => request("GET", "/v1/books/shelf", undefined, opts),
    searchBooks: (q, opts) =>
      request("GET", `/v1/books/search${buildQuery({ q })}`, undefined, opts),
    addBookToShelf: (payload) => request("POST", "/v1/books/shelf", payload),
    removeBookFromShelf: (id) => request("POST", `/v1/books/shelf/${enc(id)}/remove`),
    getBook: (id, opts) => request("GET", `/v1/books/${enc(id)}`, undefined, opts),
    playBookPart: (id, part, opts) =>
      request("POST", `/v1/books/${enc(id)}/play`, { part }, opts),
    getBookPositions: (opts) => request("GET", "/v1/books/positions", undefined, opts),
    saveBookPositions: (payload) => request("POST", "/v1/books/positions", payload),

    // Client error diagnostics (privacy-safe, fail-silent -> GlitchTip)
    sendReport: (payload) => {
      if (!token) return Promise.resolve(null);
      return request("POST", "/v1/reports", payload, { keepalive: true, skipRefresh: true }).catch(
        () => null,
      );
    },
  };
}
