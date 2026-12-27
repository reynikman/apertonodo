/**
 * Podcasts and Audiobooks views.
 */

import { clear, coverImg, el, fmtTime, once } from "./dom.js";
import { t as defaultT } from "./i18n.js";

const HTTPS_PREFIX = "https:" + "/" + "/";
const PODCAST_COVER_PROXY = "/v1/covers/podcast/image?u=";
const SPEED_OPTIONS = [0.75, 1, 1.25, 1.5, 1.75, 2];

export function isHttpsAudioUrl(url) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.slice(0, HTTPS_PREFIX.length).toLowerCase() !== HTTPS_PREFIX) {
    return false;
  }
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function podcastCoverUrl(imageUrl) {
  if (typeof imageUrl !== "string" || !imageUrl.startsWith(HTTPS_PREFIX)) {
    return null;
  }
  if (!isHttpsAudioUrl(imageUrl)) return null;
  return `${PODCAST_COVER_PROXY}${encodeURIComponent(imageUrl)}`;
}

function translate(ctx, key, vars = null) {
  if (ctx && typeof ctx.t === "function") return ctx.t(key, vars);
  return defaultT(key, vars);
}

function formatError(ctx, err) {
  if (!err) return translate(ctx, "errorUnknown");
  const status = Number(err.status || 0);
  if (status === 401) return translate(ctx, "errorUnauthorized");
  if (status === 403) return translate(ctx, "errorForbidden");
  if (status === 404) return translate(ctx, "errorNotFound");
  if (status === 429) {
    const retry = Number(err.retryAfter);
    if (Number.isFinite(retry) && retry > 0) {
      return translate(ctx, "errorRateLimitedSeconds", { seconds: retry });
    }
    return translate(ctx, "errorRateLimited");
  }
  if (status >= 500) return translate(ctx, "errorServiceUnavailable");
  if (status === 0) return translate(ctx, "errorNetwork");
  return translate(ctx, "stateError");
}

function createAbortScope() {
  let controller = null;
  return {
    next() {
      if (controller) controller.abort();
      controller = new AbortController();
      return controller.signal;
    },
    abort() {
      if (controller) {
        controller.abort();
        controller = null;
      }
    },
  };
}

function renderPlaybackToolbar(ctx, onCleanup) {
  const player = ctx && ctx.player;
  const backBtn = el(
    "button",
    {
      type: "button",
      class: "media-btn-control",
      onClick: () => player && player.skipBy(-15),
    },
    translate(ctx, "playerSkipBack"),
  );
  const fwdBtn = el(
    "button",
    {
      type: "button",
      class: "media-btn-control",
      onClick: () => player && player.skipBy(30),
    },
    translate(ctx, "playerSkipForward"),
  );
  const select = el(
    "select",
    {
      class: "media-speed-select",
      "aria-label": translate(ctx, "playerSpeed"),
      onChange: () => player && player.setRate(Number(select.value) || 1),
    },
    SPEED_OPTIONS.map((spd) =>
      el(
        "option",
        { value: String(spd) },
        translate(ctx, "playerSpeedValue", { speed: spd }),
      ),
    ),
  );
  const syncRate = (state) => {
    const cur = state && Number.isFinite(Number(state.rate)) ? Number(state.rate) : 1;
    const match = SPEED_OPTIONS.find((s) => Math.abs(s - cur) < 0.01) || 1;
    select.value = String(match);
  };
  if (player && typeof player.getState === "function") {
    syncRate(player.getState());
  }
  if (player && typeof player.subscribe === "function") {
    const off = player.subscribe("state", syncRate);
    if (typeof off === "function") onCleanup(off);
  }
  return el(
    "div",
    { class: "media-controls-bar", role: "group", "aria-label": translate(ctx, "playerSpeed") },
    backBtn,
    fwdBtn,
    el(
      "label",
      { class: "media-speed-label" },
      el("span", { class: "media-speed-text", text: translate(ctx, "playerSpeed") }),
      select,
    ),
  );
}

function renderTabBar(tabs, activeTab, onSelect) {
  return el(
    "div",
    { class: "media-tabs", role: "tablist" },
    tabs.map((tab) =>
      el(
        "button",
        {
          type: "button",
          class: "media-tab",
          role: "tab",
          "aria-selected": tab.id === activeTab ? "true" : "false",
          onClick: () => onSelect(tab.id),
        },
        tab.label,
      ),
    ),
  );
}

function renderStatus(message, isError = false) {
  return el(
    "p",
    {
      class: isError ? "media-warning" : "media-status",
      role: isError ? "alert" : "status",
      text: message,
    },
  );
}

function renderErrorState(ctx, err, onRetry) {
  return el(
    "div",
    { class: "media-card media-error-box", role: "alert" },
    el("p", { class: "media-warning", text: formatError(ctx, err) }),
    el(
      "button",
      { type: "button", class: "media-btn", onClick: onRetry },
      translate(ctx, "stateRetry"),
    ),
  );
}

function buildEpisodeItem(ep, feedUrl, feedTitle, fallbackImage) {
  const guid = String(ep.guid || "");
  const art = podcastCoverUrl(ep.image || fallbackImage);
  return {
    kind: "episode",
    id: `${feedUrl}:${guid}`,
    title: String(ep.title || guid),
    subtitle: String(feedTitle || ""),
    artworkUrl: art,
    durationMs: Math.max(0, Number(ep.duration_ms) || 0),
    audioUrl: String(ep.audio_url || "").trim(),
    feedUrl: String(feedUrl || ""),
    guid,
  };
}

function buildChapterQueue(book, parts) {
  const bookId = String(book.id || "");
  const bookTitle = String(book.title || "");
  return parts.map((p) => {
    const partNum = Number(p.number);
    const startMs = Number(p.start_ms);
    const endMs = Number(p.end_ms);
    const durationMs =
      Number.isFinite(startMs) && Number.isFinite(endMs) && endMs > startMs
        ? endMs - startMs
        : 0;
    const rawTitle = typeof p.title === "string" ? p.title.trim() : "";
    const title = rawTitle || `${partNum}`;
    return {
      kind: "chapter",
      id: `${bookId}:${partNum}`,
      title,
      subtitle: bookTitle,
      artworkUrl: null,
      durationMs,
      bookId,
      part: partNum,
    };
  });
}

function progressKey(feedUrl, guid) {
  return `${String(feedUrl || "")}\0${String(guid || "")}`;
}

export function mountPodcastsView(root, ctx) {
  const api = ctx && ctx.api;
  const player = ctx && ctx.player;
  const abortScope = createAbortScope();
  const cleanups = [];
  let disposed = false;
  let renderSeq = 0;
  let activeTab = "subscriptions";
  let searchQuery = "";
  let selectedPodcast = null;
  let subscribedUrls = new Set();
  let banner = null;

  const progressMap = new Map();

  function addCleanup(fn) {
    cleanups.push(fn);
  }

  function clearToolbarListeners() {
    while (cleanups.length > 0) {
      const fn = cleanups.pop();
      try {
        fn();
      } catch {
        // Cleanup errors must not block view teardown.
      }
    }
  }

  function isAlive(seq) {
    return !disposed && seq === renderSeq;
  }

  function setBanner(text, isError = false) {
    banner = text ? { text, isError } : null;
  }

  function updateProgressFromResponse(res) {
    const items = res && Array.isArray(res.items) ? res.items : [];
    for (const entry of items) {
      if (!entry || !entry.feed_url || !entry.guid) continue;
      progressMap.set(progressKey(entry.feed_url, entry.guid), {
        position_ms: Math.max(0, Number(entry.position_ms) || 0),
        done: Boolean(entry.done),
      });
    }
  }

  async function playEpisode(ep, feedUrl, feedTitle, fallbackImage, statusHost) {
    if (!isHttpsAudioUrl(ep.audio_url)) {
      const msg = translate(ctx, "errorInsecurePodcast");
      setBanner(msg, true);
      if (statusHost) {
        clear(statusHost);
        statusHost.append(renderStatus(msg, true));
      }
      return;
    }
    setBanner(null);
    if (statusHost) clear(statusHost);
    const item = buildEpisodeItem(ep, feedUrl, feedTitle, fallbackImage);
    const saved = progressMap.get(progressKey(feedUrl, ep.guid));
    const resumeMs =
      Number(ep.position_ms) > 0
        ? Number(ep.position_ms)
        : saved && !saved.done
          ? saved.position_ms
          : 0;
    if (resumeMs > 0) {
      item.startTimeSec = resumeMs / 1000;
    }
    if (player && typeof player.playQueue === "function") {
      await player.playQueue([item], 0);
    }
  }

  function renderShell(content, { statusHost } = {}) {
    clearToolbarListeners();
    clear(root);
    const tabs = [
      { id: "subscriptions", label: translate(ctx, "podcastsSubscriptions") },
      { id: "new", label: translate(ctx, "podcastsNew") },
      { id: "continue", label: translate(ctx, "podcastsContinue") },
      { id: "search", label: translate(ctx, "podcastsSearch") },
    ];
    const header = el(
      "div",
      { class: "media-header" },
      el("h1", { class: "screen-title", text: translate(ctx, "podcastsTitle") }),
    );
    const tabBar = renderTabBar(tabs, activeTab, (nextTab) => {
      selectedPodcast = null;
      setBanner(null);
      activeTab = nextTab;
      loadActiveTab();
    });
    const toolbar = renderPlaybackToolbar(ctx, addCleanup);
    const liveStatus = statusHost || el("div", { class: "media-banner-host" });
    if (banner) {
      liveStatus.append(renderStatus(banner.text, banner.isError));
    }
    root.append(
      el("section", { class: "media-section" }, header, tabBar, toolbar, liveStatus, content),
    );
  }

  function renderEpisodeRow(ep, feedUrl, feedTitle, fallbackImage, statusHost, showMarkPlayed = false) {
    const secure = isHttpsAudioUrl(ep.audio_url);
    const saved = progressMap.get(progressKey(feedUrl, ep.guid));
    const posMs = Number(ep.position_ms) > 0 ? Number(ep.position_ms) : (saved ? saved.position_ms : 0);
    const done = Boolean(saved && saved.done);
    const durSec = Math.max(0, Number(ep.duration_ms) || 0) / 1000;
    const metaParts = [];
    if (feedTitle) metaParts.push(feedTitle);
    if (durSec > 0) metaParts.push(fmtTime(durSec));
    if (posMs > 0 && !done) metaParts.push(fmtTime(posMs / 1000));

    const playLabel =
      posMs > 0 && !done
        ? translate(ctx, "podcastsResumeEpisode")
        : translate(ctx, "podcastsPlayEpisode");
    const playBtn = el(
      "button",
      {
        type: "button",
        class: secure ? "btn-primary media-btn" : "media-btn",
        dataset: { action: "play-episode" },
      },
      playLabel,
    );
    playBtn.addEventListener("click", () => {
      playEpisode(ep, feedUrl, feedTitle, fallbackImage, statusHost);
    });

    const actions = [playBtn];
    if (showMarkPlayed && api && typeof api.savePodcastProgress === "function") {
      const markBtn = el(
        "button",
        { type: "button", class: "media-btn btn-ghost", dataset: { action: "mark-played" } },
        translate(ctx, "podcastsMarkPlayed"),
      );
      markBtn.addEventListener(
        "click",
        once(markBtn, async () => {
          await api.savePodcastProgress({
            items: [
              {
                feed_url: feedUrl,
                guid: ep.guid,
                position_ms: Math.max(0, Number(ep.duration_ms) || posMs),
                done: true,
                updated_at: new Date().toISOString(),
              },
            ],
          });
          if (disposed) return;
          progressMap.set(progressKey(feedUrl, ep.guid), {
            position_ms: Math.max(0, Number(ep.duration_ms) || posMs),
            done: true,
          });
          setBanner(translate(ctx, "stateSaved"), false);
          loadActiveTab();
        }),
      );
      actions.push(markBtn);
    }

    const body = el(
      "div",
      { class: "media-row-main" },
      el(
        "div",
        { class: "track-title media-row-title" },
        String(ep.title || ep.guid || ""),
        done ? el("span", { class: "badge media-played-badge", text: translate(ctx, "podcastsPlayed") }) : null,
      ),
      metaParts.length > 0
        ? el("div", { class: "track-artist media-row-meta mono-time", text: metaParts.join(" · ") })
        : null,
      !secure
        ? el("p", {
            class: "media-warning media-inline-warning",
            role: "alert",
            text: translate(ctx, "podcastsInsecureUrl"),
          })
        : null,
    );

    return el(
      "article",
      { class: "media-card media-row" },
      coverImg(podcastCoverUrl(ep.image || fallbackImage), ep.title || feedTitle || "", "cover media-cover"),
      body,
      el("div", { class: "media-row-actions" }, actions),
    );
  }

  function renderPodcastRow(pod, { isSubscribed, allowOpen }) {
    const title = String(pod.title || pod.feed_url || "");
    const feedUrl = String(pod.feed_url || "");
    const meta = [];
    if (pod.author) meta.push(String(pod.author));
    if (Number(pod.episodes) > 0) {
      meta.push(`${translate(ctx, "podcastsEpisodes")}: ${Number(pod.episodes)}`);
    }

    const actions = [];
    if (allowOpen) {
      const openBtn = el(
        "button",
        {
          type: "button",
          class: "media-btn",
          dataset: { action: "open-podcast" },
          onClick: () => openPodcast(pod),
        },
        translate(ctx, "podcastsEpisodes"),
      );
      actions.push(openBtn);
    } else if (!isSubscribed && api && typeof api.previewPodcast === "function") {
      const previewBtn = el(
        "button",
        {
          type: "button",
          class: "media-btn btn-ghost",
          dataset: { action: "preview-podcast" },
          onClick: () => openPodcastPreview(pod),
        },
        translate(ctx, "podcastsPreview"),
      );
      actions.push(previewBtn);
    }

    if (isSubscribed) {
      const unsubBtn = el(
        "button",
        {
          type: "button",
          class: "media-btn btn-danger",
          dataset: { action: "unsubscribe" },
        },
        translate(ctx, "podcastsUnsubscribe"),
      );
      unsubBtn.addEventListener(
        "click",
        once(unsubBtn, async () => {
          await api.unsubscribePodcast({ feed_url: feedUrl });
          if (disposed) return;
          subscribedUrls.delete(feedUrl);
          if (selectedPodcast && selectedPodcast.feed_url === feedUrl) {
            selectedPodcast = null;
          }
          setBanner(translate(ctx, "stateSaved"), false);
          loadActiveTab();
        }),
      );
      actions.push(unsubBtn);
    } else {
      const subBtn = el(
        "button",
        {
          type: "button",
          class: "btn-primary media-btn",
          dataset: { action: "subscribe" },
        },
        translate(ctx, "podcastsSubscribe"),
      );
      subBtn.addEventListener(
        "click",
        once(subBtn, async () => {
          await api.subscribePodcast({ feed_url: feedUrl });
          if (disposed) return;
          subscribedUrls.add(feedUrl);
          setBanner(translate(ctx, "stateSaved"), false);
          if (activeTab === "search") {
            renderPodcastSearchResults([pod], true);
          } else {
            loadActiveTab();
          }
        }),
      );
      actions.push(subBtn);
    }

    return el(
      "article",
      { class: "media-card media-row" },
      coverImg(podcastCoverUrl(pod.image), title, "cover media-cover"),
      el(
        "div",
        { class: "media-row-main" },
        el("div", { class: "track-title media-row-title", text: title }),
        meta.length > 0
          ? el("div", { class: "track-artist media-row-meta", text: meta.join(" · ") })
          : null,
      ),
      el("div", { class: "media-row-actions" }, actions),
    );
  }

  let lastSearchResults = [];

  function renderPodcastSearchResults(updatedPods = null, patchOnly = false) {
    if (patchOnly && updatedPods && lastSearchResults.length > 0) {
      renderSearchView(lastSearchResults);
      return;
    }
    renderSearchView(updatedPods || lastSearchResults);
  }

  function renderSearchView(results = null) {
    const statusHost = el("div", { class: "media-banner-host" });
    const input = el("input", {
      type: "search",
      class: "media-search-input",
      value: searchQuery,
      placeholder: translate(ctx, "podcastsSearchPlaceholder"),
      "aria-label": translate(ctx, "podcastsSearch"),
    });
    const submitBtn = el(
      "button",
      { type: "submit", class: "btn-primary media-btn" },
      translate(ctx, "searchButton"),
    );
    const form = el(
      "form",
      {
        class: "media-search-form",
        onSubmit: (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
          searchQuery = String(input.value || "").trim();
          if (!searchQuery) return;
          runPodcastSearch(searchQuery);
        },
      },
      input,
      submitBtn,
    );
    const listWrap = el("div", { class: "media-list" });
    if (Array.isArray(results)) {
      if (results.length === 0) {
        listWrap.append(el("p", { class: "media-empty", text: translate(ctx, "searchNoResults") }));
      } else {
        for (const pod of results) {
          listWrap.append(
            renderPodcastRow(pod, {
              isSubscribed: subscribedUrls.has(String(pod.feed_url || "")),
              allowOpen: subscribedUrls.has(String(pod.feed_url || "")),
            }),
          );
        }
      }
    }
    renderShell(el("div", { class: "media-section" }, form, listWrap), { statusHost });
  }

  async function runPodcastSearch(q) {
    const seq = ++renderSeq;
    const signal = abortScope.next();
    renderShell(renderStatus(translate(ctx, "stateLoading")));
    try {
      const [searchRes, subsRes] = await Promise.all([
        api.searchPodcasts(q, { signal }),
        api.getPodcasts({ signal }).catch(() => null),
      ]);
      if (!isAlive(seq)) return;
      if (subsRes && Array.isArray(subsRes.podcasts)) {
        subscribedUrls = new Set(subsRes.podcasts.map((s) => String(s.feed_url || "")));
      }
      lastSearchResults = searchRes && Array.isArray(searchRes.podcasts) ? searchRes.podcasts : [];
      renderSearchView(lastSearchResults);
    } catch (err) {
      if (!isAlive(seq)) return;
      renderShell(renderErrorState(ctx, err, () => runPodcastSearch(q)));
    }
  }

  async function openPodcastPreview(pod) {
    const seq = ++renderSeq;
    const signal = abortScope.next();
    const statusHost = el("div", { class: "media-banner-host" });
    renderShell(renderStatus(translate(ctx, "stateLoading")), { statusHost });
    try {
      const epRes = await api.previewPodcast(pod.feed_url, { signal });
      if (!isAlive(seq)) return;
      const episodes = epRes && Array.isArray(epRes.episodes) ? epRes.episodes : [];
      const backBtn = el(
        "button",
        {
          type: "button",
          class: "media-btn",
          onClick: () => {
            setBanner(null);
            renderSearchView(lastSearchResults);
          },
        },
        translate(ctx, "stateBack"),
      );
      const subBtn = el(
        "button",
        { type: "button", class: "btn-primary media-btn", dataset: { action: "subscribe" } },
        translate(ctx, "podcastsSubscribe"),
      );
      subBtn.addEventListener(
        "click",
        once(subBtn, async () => {
          await api.subscribePodcast({ feed_url: pod.feed_url });
          if (disposed) return;
          subscribedUrls.add(String(pod.feed_url || ""));
          setBanner(translate(ctx, "stateSaved"), false);
          activeTab = "subscriptions";
          openPodcast(pod);
        }),
      );
      const detailHeader = el(
        "div",
        { class: "media-card media-detail-header" },
        coverImg(podcastCoverUrl(pod.image), pod.title || "", "cover media-cover-lg"),
        el(
          "div",
          { class: "media-row-main" },
          el("h2", { class: "section-title media-detail-title", text: String(pod.title || "") }),
          pod.author ? el("div", { class: "track-artist", text: String(pod.author) }) : null,
          el("div", { class: "media-row-actions" }, backBtn, subBtn),
        ),
      );
      const epList = el("div", { class: "media-list" });
      if (episodes.length === 0) {
        epList.append(el("p", { class: "media-empty", text: translate(ctx, "podcastsEpisodesEmpty") }));
      } else {
        for (const ep of episodes) {
          epList.append(
            renderEpisodeRow(ep, pod.feed_url, pod.title || "", pod.image || null, statusHost, false),
          );
        }
      }
      renderShell(el("div", { class: "media-section" }, detailHeader, epList), { statusHost });
    } catch (err) {
      if (!isAlive(seq)) return;
      renderShell(renderErrorState(ctx, err, () => openPodcastPreview(pod)), { statusHost });
    }
  }

  async function openPodcast(pod) {
    selectedPodcast = pod;
    const seq = ++renderSeq;
    const signal = abortScope.next();
    const statusHost = el("div", { class: "media-banner-host" });
    renderShell(renderStatus(translate(ctx, "stateLoading")), { statusHost });
    try {
      const [epRes, progRes] = await Promise.all([
        api.getPodcastEpisodes(pod.feed_url, { signal }),
        api.getPodcastProgress ? api.getPodcastProgress(null, { signal }).catch(() => null) : null,
      ]);
      if (!isAlive(seq)) return;
      updateProgressFromResponse(progRes);
      const episodes = epRes && Array.isArray(epRes.episodes) ? epRes.episodes : [];
      const backBtn = el(
        "button",
        {
          type: "button",
          class: "media-btn",
          onClick: () => {
            selectedPodcast = null;
            setBanner(null);
            loadActiveTab();
          },
        },
        translate(ctx, "stateBack"),
      );
      const unsubBtn = el(
        "button",
        { type: "button", class: "media-btn btn-danger", dataset: { action: "unsubscribe" } },
        translate(ctx, "podcastsUnsubscribe"),
      );
      unsubBtn.addEventListener(
        "click",
        once(unsubBtn, async () => {
          await api.unsubscribePodcast({ feed_url: pod.feed_url });
          if (disposed) return;
          subscribedUrls.delete(String(pod.feed_url || ""));
          if (!isAlive(seq)) return;
          selectedPodcast = null;
          setBanner(translate(ctx, "stateSaved"), false);
          loadActiveTab();
        }),
      );
      const detailHeader = el(
        "div",
        { class: "media-card media-detail-header" },
        coverImg(podcastCoverUrl(pod.image), pod.title || "", "cover media-cover-lg"),
        el(
          "div",
          { class: "media-row-main" },
          el("h2", { class: "section-title media-detail-title", text: String(pod.title || "") }),
          pod.author ? el("div", { class: "track-artist", text: String(pod.author) }) : null,
          el("div", { class: "media-row-actions" }, backBtn, unsubBtn),
        ),
      );
      const epList = el("div", { class: "media-list" });
      if (episodes.length === 0) {
        epList.append(el("p", { class: "media-empty", text: translate(ctx, "podcastsEpisodesEmpty") }));
      } else {
        for (const ep of episodes) {
          epList.append(
            renderEpisodeRow(ep, pod.feed_url, pod.title || "", pod.image || null, statusHost, true),
          );
        }
      }
      renderShell(el("div", { class: "media-section" }, detailHeader, epList), { statusHost });
    } catch (err) {
      if (!isAlive(seq)) return;
      renderShell(renderErrorState(ctx, err, () => openPodcast(pod)), { statusHost });
    }
  }

  async function loadActiveTab() {
    if (selectedPodcast && activeTab === "subscriptions") {
      await openPodcast(selectedPodcast);
      return;
    }
    if (activeTab === "search") {
      if (searchQuery) {
        await runPodcastSearch(searchQuery);
      } else {
        renderSeq += 1;
        abortScope.abort();
        renderSearchView(null);
      }
      return;
    }
    const seq = ++renderSeq;
    const signal = abortScope.next();
    const statusHost = el("div", { class: "media-banner-host" });
    renderShell(renderStatus(translate(ctx, "stateLoading")), { statusHost });
    try {
      if (activeTab === "subscriptions") {
        const res = await api.getPodcasts({ signal });
        if (!isAlive(seq)) return;
        const pods = res && Array.isArray(res.podcasts) ? res.podcasts : [];
        subscribedUrls = new Set(pods.map((p) => String(p.feed_url || "")));
        const list = el("div", { class: "media-list" });
        if (pods.length === 0) {
          list.append(el("p", { class: "media-empty", text: translate(ctx, "podcastsSubscriptionsEmpty") }));
        } else {
          for (const pod of pods) {
            list.append(renderPodcastRow(pod, { isSubscribed: true, allowOpen: true }));
          }
        }
        renderShell(list, { statusHost });
      } else if (activeTab === "new") {
        const [res, progRes] = await Promise.all([
          api.getPodcastNew({ signal }),
          api.getPodcastProgress ? api.getPodcastProgress(null, { signal }).catch(() => null) : null,
        ]);
        if (!isAlive(seq)) return;
        updateProgressFromResponse(progRes);
        const episodes = res && Array.isArray(res.episodes) ? res.episodes : [];
        const list = el("div", { class: "media-list" });
        if (episodes.length === 0) {
          list.append(el("p", { class: "media-empty", text: translate(ctx, "podcastsEpisodesEmpty") }));
        } else {
          for (const ep of episodes) {
            list.append(
              renderEpisodeRow(ep, ep.feed_url || "", ep.feed_title || "", ep.image || null, statusHost, true),
            );
          }
        }
        renderShell(list, { statusHost });
      } else if (activeTab === "continue") {
        const res = await api.getPodcastContinue({ signal });
        if (!isAlive(seq)) return;
        const episodes = res && Array.isArray(res.episodes) ? res.episodes : [];
        const list = el("div", { class: "media-list" });
        if (episodes.length === 0) {
          list.append(el("p", { class: "media-empty", text: translate(ctx, "podcastsEpisodesEmpty") }));
        } else {
          for (const ep of episodes) {
            list.append(
              renderEpisodeRow(ep, ep.feed_url || "", ep.feed_title || "", ep.image || null, statusHost, true),
            );
          }
        }
        renderShell(list, { statusHost });
      }
    } catch (err) {
      if (!isAlive(seq)) return;
      renderShell(renderErrorState(ctx, err, () => loadActiveTab()), { statusHost });
    }
  }

  loadActiveTab();

  return {
    dispose() {
      if (disposed) return;
      disposed = true;
      renderSeq += 1;
      abortScope.abort();
      clearToolbarListeners();
      clear(root);
    },
  };
}

export function mountBooksView(root, ctx) {
  const api = ctx && ctx.api;
  const player = ctx && ctx.player;
  const abortScope = createAbortScope();
  const cleanups = [];
  let disposed = false;
  let renderSeq = 0;
  let activeTab = "shelf";
  let searchQuery = "";
  let selectedBookId = null;
  let banner = null;

  const positionsMap = new Map();

  function addCleanup(fn) {
    cleanups.push(fn);
  }

  function clearToolbarListeners() {
    while (cleanups.length > 0) {
      const fn = cleanups.pop();
      try {
        fn();
      } catch {
        // Cleanup errors must not block view teardown.
      }
    }
  }

  function isAlive(seq) {
    return !disposed && seq === renderSeq;
  }

  function setBanner(text, isError = false) {
    banner = text ? { text, isError } : null;
  }

  function updatePositionsFromResponse(res) {
    const items = res && Array.isArray(res.items) ? res.items : [];
    for (const entry of items) {
      if (!entry || !entry.book_id) continue;
      positionsMap.set(String(entry.book_id), {
        part: Number(entry.part) || 1,
        position_ms: Math.max(0, Number(entry.position_ms) || 0),
        finished: Boolean(entry.finished),
      });
    }
  }

  async function playBookChapters(book, parts, startIdx) {
    const chapters = buildChapterQueue(book, parts);
    if (chapters.length === 0) return;
    const safeIdx = Math.max(0, Math.min(startIdx, chapters.length - 1));
    const chosen = chapters[safeIdx];
    const saved = positionsMap.get(String(book.id || ""));
    if (
      saved &&
      !saved.finished &&
      saved.part === chosen.part &&
      saved.position_ms > 0
    ) {
      chosen.startTimeSec = saved.position_ms / 1000;
    }
    if (player && typeof player.playQueue === "function") {
      await player.playQueue(chapters, safeIdx);
    }
  }

  function renderShell(content) {
    clearToolbarListeners();
    clear(root);
    const tabs = [
      { id: "shelf", label: translate(ctx, "booksShelf") },
      { id: "search", label: translate(ctx, "booksSearch") },
    ];
    const header = el(
      "div",
      { class: "media-header" },
      el("h1", { class: "screen-title", text: translate(ctx, "booksTitle") }),
    );
    const tabBar = renderTabBar(tabs, activeTab, (nextTab) => {
      selectedBookId = null;
      setBanner(null);
      activeTab = nextTab;
      loadActiveTab();
    });
    const toolbar = renderPlaybackToolbar(ctx, addCleanup);
    const statusNode = banner ? renderStatus(banner.text, banner.isError) : null;
    root.append(
      el("section", { class: "media-section" }, header, tabBar, toolbar, statusNode, content),
    );
  }

  function renderBookCard(book, { onShelf }) {
    const bookId = String(book.id || "");
    const title = String(book.title || "");
    const meta = [];
    if (book.author) meta.push(String(book.author));
    if (book.narrator) meta.push(String(book.narrator));
    if (Number(book.year) > 0) meta.push(String(book.year));
    if (Number(book.parts) > 0) {
      meta.push(`${translate(ctx, "booksParts")}: ${Number(book.parts)}`);
    }
    const saved = bookId ? positionsMap.get(bookId) : null;
    if (saved) {
      meta.push(
        `${translate(ctx, "booksProgress")}: ${translate(ctx, "booksPartNumber", { part: saved.part })} · ${fmtTime(saved.position_ms / 1000)}`,
      );
    }

    const actions = [];
    if (onShelf) {
      const openBtn = el(
        "button",
        {
          type: "button",
          class: "btn-primary media-btn",
          dataset: { action: "open-book" },
          onClick: () => openBook(bookId),
        },
        translate(ctx, "booksChapters"),
      );
      const removeBtn = el(
        "button",
        {
          type: "button",
          class: "media-btn btn-danger",
          dataset: { action: "remove-book" },
        },
        translate(ctx, "booksRemoveFromShelf"),
      );
      removeBtn.addEventListener(
        "click",
        once(removeBtn, async () => {
          await api.removeBookFromShelf(bookId);
          if (disposed) return;
          if (selectedBookId === bookId) selectedBookId = null;
          setBanner(translate(ctx, "stateSaved"), false);
          loadActiveTab();
        }),
      );
      actions.push(openBtn, removeBtn);
    } else {
      const addBtn = el(
        "button",
        {
          type: "button",
          class: "btn-primary media-btn",
          dataset: { action: "add-book" },
        },
        translate(ctx, "booksAddToShelf"),
      );
      addBtn.addEventListener(
        "click",
        once(addBtn, async () => {
          await api.addBookToShelf({ ref: book.ref });
          if (disposed) return;
          setBanner(translate(ctx, "stateSaved"), false);
          activeTab = "shelf";
          loadActiveTab();
        }),
      );
      actions.push(addBtn);
    }

    return el(
      "article",
      { class: "media-card media-row" },
      coverImg(null, title, "cover media-cover"),
      el(
        "div",
        { class: "media-row-main" },
        el("div", { class: "track-title media-row-title", text: title }),
        meta.length > 0
          ? el("div", { class: "track-artist media-row-meta", text: meta.join(" · ") })
          : null,
      ),
      el("div", { class: "media-row-actions" }, actions),
    );
  }

  function renderSearchView(results = null) {
    const input = el("input", {
      type: "search",
      class: "media-search-input",
      value: searchQuery,
      placeholder: translate(ctx, "booksSearchPlaceholder"),
      "aria-label": translate(ctx, "booksSearch"),
    });
    const submitBtn = el(
      "button",
      { type: "submit", class: "btn-primary media-btn" },
      translate(ctx, "searchButton"),
    );
    const form = el(
      "form",
      {
        class: "media-search-form",
        onSubmit: (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
          searchQuery = String(input.value || "").trim();
          if (!searchQuery) return;
          runBookSearch(searchQuery);
        },
      },
      input,
      submitBtn,
    );
    const listWrap = el("div", { class: "media-list" });
    if (Array.isArray(results)) {
      if (results.length === 0) {
        listWrap.append(el("p", { class: "media-empty", text: translate(ctx, "searchNoResults") }));
      } else {
        for (const book of results) {
          listWrap.append(renderBookCard(book, { onShelf: false }));
        }
      }
    }
    renderShell(el("div", { class: "media-section" }, form, listWrap));
  }

  async function runBookSearch(q) {
    const seq = ++renderSeq;
    const signal = abortScope.next();
    renderShell(renderStatus(translate(ctx, "stateLoading")));
    try {
      const res = await api.searchBooks(q, { signal });
      if (!isAlive(seq)) return;
      const books = res && Array.isArray(res.books) ? res.books : [];
      renderSearchView(books);
    } catch (err) {
      if (!isAlive(seq)) return;
      renderShell(renderErrorState(ctx, err, () => runBookSearch(q)));
    }
  }

  async function openBook(bookId) {
    selectedBookId = bookId;
    const seq = ++renderSeq;
    const signal = abortScope.next();
    renderShell(renderStatus(translate(ctx, "stateLoading")));
    try {
      const [detailRes, posRes] = await Promise.all([
        api.getBook(bookId, { signal }),
        api.getBookPositions ? api.getBookPositions({ signal }).catch(() => null) : null,
      ]);
      if (!isAlive(seq)) return;
      updatePositionsFromResponse(posRes);
      const book = (detailRes && detailRes.book) || { id: bookId, title: "" };
      const parts = detailRes && Array.isArray(detailRes.parts) ? detailRes.parts : [];
      const saved = positionsMap.get(String(book.id || bookId));

      const backBtn = el(
        "button",
        {
          type: "button",
          class: "media-btn",
          onClick: () => {
            selectedBookId = null;
            setBanner(null);
            loadActiveTab();
          },
        },
        translate(ctx, "stateBack"),
      );
      const removeBtn = el(
        "button",
        { type: "button", class: "media-btn btn-danger", dataset: { action: "remove-book" } },
        translate(ctx, "booksRemoveFromShelf"),
      );
      removeBtn.addEventListener(
        "click",
        once(removeBtn, async () => {
          await api.removeBookFromShelf(bookId);
          if (disposed) return;
          if (!isAlive(seq)) return;
          selectedBookId = null;
          setBanner(translate(ctx, "stateSaved"), false);
          loadActiveTab();
        }),
      );

      const headerActions = [backBtn];
      if (saved && parts.length > 0) {
        const resumeIdx = Math.max(
          0,
          parts.findIndex((p) => Number(p.number) === saved.part),
        );
        headerActions.push(
          el(
            "button",
            {
              type: "button",
              class: "btn-primary media-btn",
              dataset: { action: "resume-book" },
              onClick: () => playBookChapters(book, parts, resumeIdx),
            },
            `${translate(ctx, "booksResumePart")} · ${fmtTime(saved.position_ms / 1000)}`,
          ),
        );
      }
      headerActions.push(removeBtn);

      const detailHeader = el(
        "div",
        { class: "media-card media-detail-header media-book-detail" },
        coverImg(null, book.title || "", "cover media-cover-lg"),
        el(
          "div",
          { class: "media-row-main" },
          el("h2", { class: "section-title media-detail-title", text: String(book.title || "") }),
          book.author
            ? el("div", {
                class: "track-artist",
                text: `${translate(ctx, "booksAuthor")}: ${String(book.author)}`,
              })
            : null,
          el("div", { class: "media-row-actions" }, headerActions),
        ),
      );

      const chapterList = el("div", { class: "media-chapter-list" });
      if (parts.length === 0) {
        chapterList.append(el("p", { class: "media-empty", text: translate(ctx, "stateEmpty") }));
      } else {
        parts.forEach((part, idx) => {
          const partNum = Number(part.number);
          const isCurrentSaved = saved && saved.part === partNum;
          const label =
            typeof part.title === "string" && part.title.trim()
              ? part.title.trim()
              : translate(ctx, "booksPlayPart", { part: partNum });
          const startMs = Number(part.start_ms);
          const endMs = Number(part.end_ms);
          const durText =
            Number.isFinite(startMs) && Number.isFinite(endMs) && endMs > startMs
              ? fmtTime((endMs - startMs) / 1000)
              : "";
          const playBtn = el(
            "button",
            {
              type: "button",
              class: isCurrentSaved ? "btn-primary media-btn" : "media-btn",
              dataset: { action: "play-chapter", part: String(partNum) },
              onClick: () => playBookChapters(book, parts, idx),
            },
            isCurrentSaved
              ? translate(ctx, "booksResumePart")
              : translate(ctx, "booksPlayPart", { part: partNum }),
          );
          chapterList.append(
            el(
              "article",
              { class: "media-card media-chapter-row" },
              el(
                "div",
                { class: "media-row-main" },
                el("div", { class: "track-title", text: label }),
                durText || isCurrentSaved
                  ? el("div", {
                      class: "track-artist mono-time",
                      text: [
                        durText,
                        isCurrentSaved ? fmtTime(saved.position_ms / 1000) : "",
                      ]
                        .filter(Boolean)
                        .join(" · "),
                    })
                  : null,
              ),
              playBtn,
            ),
          );
        });
      }

      renderShell(el("div", { class: "media-section" }, detailHeader, chapterList));
    } catch (err) {
      if (!isAlive(seq)) return;
      renderShell(renderErrorState(ctx, err, () => openBook(bookId)));
    }
  }

  async function loadActiveTab() {
    if (selectedBookId && activeTab === "shelf") {
      await openBook(selectedBookId);
      return;
    }
    if (activeTab === "search") {
      if (searchQuery) {
        await runBookSearch(searchQuery);
      } else {
        renderSeq += 1;
        abortScope.abort();
        renderSearchView(null);
      }
      return;
    }
    const seq = ++renderSeq;
    const signal = abortScope.next();
    renderShell(renderStatus(translate(ctx, "stateLoading")));
    try {
      const [shelfRes, posRes] = await Promise.all([
        api.getBookShelf({ signal }),
        api.getBookPositions ? api.getBookPositions({ signal }).catch(() => null) : null,
      ]);
      if (!isAlive(seq)) return;
      updatePositionsFromResponse(posRes);
      const books = shelfRes && Array.isArray(shelfRes.books) ? shelfRes.books : [];
      const list = el("div", { class: "media-list" });
      if (books.length === 0) {
        list.append(el("p", { class: "media-empty", text: translate(ctx, "booksShelfEmpty") }));
      } else {
        for (const book of books) {
          list.append(renderBookCard(book, { onShelf: true }));
        }
      }
      renderShell(list);
    } catch (err) {
      if (!isAlive(seq)) return;
      renderShell(renderErrorState(ctx, err, () => loadActiveTab()));
    }
  }

  loadActiveTab();

  return {
    dispose() {
      if (disposed) return;
      disposed = true;
      renderSeq += 1;
      abortScope.abort();
      clearToolbarListeners();
      clear(root);
    },
  };
}
