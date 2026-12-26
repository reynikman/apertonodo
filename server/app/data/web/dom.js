/**
 * Safe DOM helpers: never injects HTML markup from strings.
 */

function isSafeImageUrl(url) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return true;
  const lower = trimmed.toLowerCase();
  if (lower.startsWith("blob:") || lower.startsWith("data:image/")) return true;
  if (lower.startsWith("https://")) {
    try {
      const parsed = new URL(trimmed);
      return parsed.protocol === "https:" && Boolean(parsed.hostname);
    } catch {
      return false;
    }
  }
  return false;
}

export function el(tag, attrs = null, ...children) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === "object") {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      const lowerKey = key.toLowerCase();
      if (lowerKey === "style") continue;
      if (lowerKey.startsWith("on")) {
        if (typeof value === "function") {
          node.addEventListener(lowerKey.slice(2), value);
        }
        continue;
      }
      if (key === "class" || key === "className") {
        node.className = String(value);
      } else if (key === "text") {
        node.textContent = String(value);
      } else if (key === "dataset" && typeof value === "object") {
        for (const [dk, dv] of Object.entries(value)) {
          if (dv !== null && dv !== undefined) node.dataset[dk] = String(dv);
        }
      } else if (value === true) {
        node.setAttribute(key, "");
      } else {
        node.setAttribute(key, String(value));
      }
    }
  }
  const hasNodeCtor = typeof Node !== "undefined";
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    const isDomNode = hasNodeCtor
      ? child instanceof Node
      : typeof child === "object" && "nodeType" in child;
    node.append(isDomNode ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function clear(node) {
  if (!node) return;
  cancelPendingCovers(node, { includeDetached: false });
  node.replaceChildren();
}

export function fmtTime(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n < 0) return "0:00";
  const total = Math.floor(n);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const ss = String(s).padStart(2, "0");
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${ss}`;
  return `${m}:${ss}`;
}

export function once(btn, fn) {
  let busy = false;
  return async (...args) => {
    if (busy) return undefined;
    busy = true;
    const prevDisabled = btn ? btn.disabled : false;
    if (btn) btn.disabled = true;
    try {
      return await fn(...args);
    } finally {
      busy = false;
      if (btn) btn.disabled = prevDisabled;
    }
  };
}

export const MAX_CONCURRENT_COVERS = 6;
export const MAX_PENDING_COVERS = 128;
const COVER_RETRY_DELAY_MS = 350;
const COVER_URL_RE = /^\/v1\/(?:covers|photos)\//;

let activeCoverLoads = 0;
const pendingCovers = [];
const coverTasksByImg = new Map();
let coverObserver = null;

function isQueuedCoverUrl(url) {
  return COVER_URL_RE.test(url);
}

function detachCoverListeners(task) {
  if (task.onLoad && typeof task.img.removeEventListener === "function") {
    task.img.removeEventListener("load", task.onLoad);
  }
  if (task.onError && typeof task.img.removeEventListener === "function") {
    task.img.removeEventListener("error", task.onError);
  }
  task.onLoad = null;
  task.onError = null;
}

function removeFromPending(task) {
  if (!task.enqueued) return;
  task.enqueued = false;
  const idx = pendingCovers.indexOf(task);
  if (idx >= 0) pendingCovers.splice(idx, 1);
}

function unobserveCover(img) {
  if (coverObserver && typeof coverObserver.unobserve === "function") {
    try {
      coverObserver.unobserve(img);
    } catch {
      // Ignore already-unobserved nodes.
    }
  }
}

function finalizeCoverTask(task, shouldDrain = true) {
  if (task.settled) return;
  task.settled = true;
  detachCoverListeners(task);
  if (task.retryTimer !== null) {
    clearTimeout(task.retryTimer);
    task.retryTimer = null;
  }
  unobserveCover(task.img);
  removeFromPending(task);
  if (task.active) {
    task.active = false;
    activeCoverLoads = Math.max(0, activeCoverLoads - 1);
  }
  coverTasksByImg.delete(task.img);
  if (shouldDrain) {
    drainCoverQueue();
  }
}

function evictPendingCoverIfFull() {
  while (pendingCovers.length >= MAX_PENDING_COVERS) {
    let evictIdx = pendingCovers.findIndex((t) => t.img.isConnected === false);
    if (evictIdx < 0) evictIdx = 0;
    const [victim] = pendingCovers.splice(evictIdx, 1);
    if (victim) {
      victim.enqueued = false;
      victim.cancelled = true;
      finalizeCoverTask(victim, false);
    }
  }
}

function enqueueCoverTask(task) {
  if (task.cancelled || task.settled || task.active || task.enqueued || task.inViewport === false) {
    return;
  }
  evictPendingCoverIfFull();
  task.enqueued = true;
  pendingCovers.push(task);
  drainCoverQueue();
}

function startCoverTask(task) {
  if (task.cancelled || task.settled) return;
  if (task.img.isConnected === false) {
    task.cancelled = true;
    finalizeCoverTask(task, false);
    return;
  }
  if (task.inViewport === false) return;
  unobserveCover(task.img);
  task.active = true;
  activeCoverLoads += 1;

  const onLoad = () => {
    finalizeCoverTask(task);
  };

  const onError = () => {
    if (task.settled) return;
    detachCoverListeners(task);
    if (task.active) {
      task.active = false;
      activeCoverLoads = Math.max(0, activeCoverLoads - 1);
    }
    if (!task.cancelled && !task.retried && task.img.isConnected !== false) {
      task.retried = true;
      if (typeof task.img.removeAttribute === "function") {
        task.img.removeAttribute("src");
      }
      task.retryTimer = setTimeout(() => {
        task.retryTimer = null;
        if (task.cancelled || task.settled || task.img.isConnected === false) {
          finalizeCoverTask(task);
          return;
        }
        if (task.inViewport === false) {
          if (coverObserver && typeof coverObserver.observe === "function") {
            coverObserver.observe(task.img);
          }
          return;
        }
        enqueueCoverTask(task);
      }, COVER_RETRY_DELAY_MS);
      if (task.retryTimer && typeof task.retryTimer.unref === "function") {
        task.retryTimer.unref();
      }
      drainCoverQueue();
      return;
    }
    finalizeCoverTask(task);
  };

  task.onLoad = onLoad;
  task.onError = onError;
  // Subscribe before assigning src so synchronous load/error events are captured.
  task.img.addEventListener("load", onLoad);
  task.img.addEventListener("error", onError);
  if (typeof task.img.setAttribute === "function") {
    task.img.setAttribute("src", task.url);
  } else {
    task.img.src = task.url;
  }
}

function drainCoverQueue() {
  while (activeCoverLoads < MAX_CONCURRENT_COVERS && pendingCovers.length > 0) {
    const task = pendingCovers.shift();
    if (!task) continue;
    task.enqueued = false;
    if (task.cancelled || task.settled || task.inViewport === false) continue;
    startCoverTask(task);
  }
}

function ensureCoverObserver() {
  if (coverObserver) return coverObserver;
  if (typeof IntersectionObserver !== "function") return null;
  coverObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry) continue;
        const task = coverTasksByImg.get(entry.target);
        if (!task || task.cancelled || task.settled || task.active) continue;
        if (!entry.isIntersecting) {
          task.inViewport = false;
          removeFromPending(task);
          if (entry.target.isConnected === false) {
            task.cancelled = true;
            finalizeCoverTask(task, false);
          }
          continue;
        }
        task.inViewport = true;
        if (task.enqueued || task.retryTimer !== null) continue;
        enqueueCoverTask(task);
      }
    },
    { rootMargin: "200px" },
  );
  return coverObserver;
}

export function cancelPendingCovers(container = null, opts = {}) {
  if (coverTasksByImg.size === 0) return;
  const includeDetached = opts.includeDetached !== false;
  let matchedSet = null;
  if (container && typeof container.querySelectorAll === "function") {
    matchedSet = new Set(container.querySelectorAll("img"));
  }
  const toCancel = [];
  for (const [img, task] of [...coverTasksByImg.entries()]) {
    let shouldCancel = !container;
    if (!shouldCancel && container) {
      shouldCancel =
        img === container ||
        (matchedSet !== null && matchedSet.has(img)) ||
        (typeof container.contains === "function" && container.contains(img)) ||
        (includeDetached && img.isConnected === false);
    }
    if (shouldCancel) {
      task.cancelled = true;
      toCancel.push(task);
    }
  }
  if (toCancel.length === 0) return;
  for (const task of toCancel) {
    finalizeCoverTask(task, false);
  }
  drainCoverQueue();
}

export function artistInitials(name) {
  const words = String(name || "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (words.length === 0) return "A";
  if (words.length === 1) return words[0].slice(0, 1).toUpperCase();
  return `${words[0].slice(0, 1)}${words[1].slice(0, 1)}`.toUpperCase();
}

export function avatarToneClass(name) {
  const str = String(name || "");
  let hash = 0;
  for (let i = 0; i < str.length; i += 1) {
    hash = (hash * 31 + str.charCodeAt(i)) % 360;
  }
  return `avatar-tone-${hash % 8}`;
}

export function coverFallback(alt = "", cls = "cover") {
  const label = String(alt || "").trim();
  return el(
    "div",
    {
      class: `${cls} cover-fallback ${avatarToneClass(label)}`,
      role: "img",
      "aria-label": label || "Artwork",
    },
    artistInitials(label),
  );
}

export function coverImg(url, alt = "", cls = "cover") {
  const label = String(alt || "").trim();
  if (isSafeImageUrl(url)) {
    const trimmed = url.trim();
    const observer = isQueuedCoverUrl(trimmed) ? ensureCoverObserver() : null;
    if (observer) {
      const img = el("img", {
        class: cls,
        alt: label,
        loading: "lazy",
        decoding: "async",
      });
      if (typeof img.addEventListener === "function") {
        const task = {
          img,
          url: trimmed,
          retried: false,
          active: false,
          settled: false,
          cancelled: false,
          enqueued: false,
          inViewport: false,
          retryTimer: null,
          onLoad: null,
          onError: null,
        };
        coverTasksByImg.set(img, task);
        observer.observe(img);
        return img;
      }
      img.setAttribute("src", trimmed);
      return img;
    }
    return el("img", {
      class: cls,
      src: trimmed,
      alt: label,
      loading: "lazy",
      decoding: "async",
    });
  }
  return coverFallback(label, cls);
}

export function coverWithGlow(url, alt = "", cls = "np-cover") {
  const wrap = el("div", { class: "np-cover-stage" });
  const main = coverImg(url, alt, cls);
  wrap.append(main);
  if (main && main.tagName === "IMG" && typeof main.addEventListener === "function") {
    const attachGlow = () => {
      const currentSrc = main.getAttribute("src") || "";
      if (!isSafeImageUrl(currentSrc)) return;
      if (wrap.querySelector(".np-cover-glow")) return;
      const glow = el("img", {
        class: "np-cover-glow",
        src: currentSrc,
        alt: "",
        "aria-hidden": "true",
        decoding: "async",
      });
      wrap.prepend(glow);
    };
    if (main.complete && main.naturalWidth > 0) {
      attachGlow();
    } else {
      main.addEventListener("load", attachGlow, { once: true });
    }
  }
  return wrap;
}
