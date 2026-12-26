/**
 * Settings view: language switcher (EN/RU), OpenSubsonic API keys (issue once / revoke), logout.
 */

import { clear, el, once } from "./dom.js";
import { getLang, setLang, t } from "./i18n.js";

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

async function copyText(text) {
  const value = String(text || "");
  if (!value) return false;
  if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // Fall through to legacy selection copy.
    }
  }
  if (typeof document !== "undefined" && typeof document.createElement === "function" && document.body) {
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "");
    area.setAttribute("aria-hidden", "true");
    area.className = "sr-copy-buffer";
    document.body.append(area);
    try {
      if (typeof area.select === "function") area.select();
      if (typeof document.execCommand === "function") {
        return Boolean(document.execCommand("copy"));
      }
    } catch {
      return false;
    } finally {
      if (typeof area.remove === "function") area.remove();
    }
  }
  return false;
}

export function mountSettingsView(root, ctx = {}) {
  const api = ctx && ctx.api ? ctx.api : null;
  let disposed = false;
  let controller = null;
  let loading = true;
  let loadSeq = 0;
  let keys = [];
  const createdDuringLoad = new Map();
  const revokedKeyIds = new Set();
  let createdKey = null;
  let noteText = "";
  let noteKind = "";

  function setNote(message, kind = "") {
    noteText = message || "";
    noteKind = kind || "";
  }

  function nextSignal() {
    if (controller) controller.abort();
    controller = typeof AbortController === "function" ? new AbortController() : null;
    return controller ? controller.signal : undefined;
  }

  async function doLogout() {
    if (typeof ctx.logout === "function") {
      await ctx.logout();
      return;
    }
    if (api && typeof api.logout === "function") {
      await api.logout();
    }
    if (ctx.player && typeof ctx.player.clearQueue === "function") {
      ctx.player.clearQueue();
    }
    if (typeof ctx.navigate === "function") {
      ctx.navigate("auth");
    }
  }

  function mergeKeysWithPending(serverList) {
    const byId = new Map();
    for (const row of serverList) {
      if (!row || row.id === undefined || row.id === null) continue;
      const sid = String(row.id);
      if (revokedKeyIds.has(sid)) continue;
      byId.set(sid, row);
    }
    for (const [sid, row] of createdDuringLoad.entries()) {
      if (revokedKeyIds.has(sid)) continue;
      if (!byId.has(sid)) byId.set(sid, row);
    }
    return [...byId.values()];
  }

  async function loadKeys() {
    if (!api || typeof api.getSubsonicKeys !== "function") {
      loading = false;
      keys = [];
      render();
      return;
    }
    const seq = ++loadSeq;
    loading = true;
    render();
    const signal = nextSignal();
    try {
      const res = await api.getSubsonicKeys({ signal });
      if (disposed || seq !== loadSeq) return;
      const list = Array.isArray(res) ? res : (res && Array.isArray(res.keys) ? res.keys : []);
      keys = mergeKeysWithPending(list);
      createdDuringLoad.clear();
      loading = false;
      render();
    } catch (err) {
      if (disposed || seq !== loadSeq || (err && err.name === "AbortError")) return;
      loading = false;
      setNote(errorText(err), "error");
      render();
    }
  }

  function renderLanguageCard() {
    const active = getLang();
    const mkLangBtn = (code, labelKey) =>
      el(
        "button",
        {
          type: "button",
          class: "settings-lang-btn",
          dataset: { lang: code },
          "aria-pressed": String(active === code),
          onClick: () => {
            setLang(code);
            if (!disposed) render();
          },
        },
        t(labelKey),
      );

    return el(
      "section",
      { class: "settings-card" },
      el("h2", { class: "section-title", text: t("settingsLanguage") }),
      el(
        "div",
        { class: "settings-lang-group", role: "group", "aria-label": t("settingsLanguage") },
        mkLangBtn("en", "settingsLanguageEn"),
        mkLangBtn("ru", "settingsLanguageRu"),
      ),
    );
  }

  function renderCreatedBanner() {
    if (!createdKey || !createdKey.key) return null;
    const copyBtn = el("button", { type: "button", class: "btn-primary" }, t("settingsSubsonicKeyCopy"));
    copyBtn.addEventListener(
      "click",
      once(copyBtn, async () => {
        const ok = await copyText(createdKey.key);
        if (disposed) return;
        setNote(ok ? t("settingsSubsonicKeyCopied") : t("errorUnknown"), ok ? "ok" : "error");
        render();
      }),
    );

    const closeBtn = el(
      "button",
      {
        type: "button",
        class: "btn-ghost",
        dataset: { action: "close-key-once" },
        onClick: () => {
          createdKey = null;
          render();
        },
      },
      t("stateClose"),
    );

    return el(
      "div",
      { class: "key-once-banner", role: "status", "aria-live": "polite" },
      el("p", { class: "key-once-warning", text: t("settingsSubsonicKeyCreatedOnce") }),
      el("code", { class: "key-once-value", dataset: { keyOnce: "true" }, text: String(createdKey.key) }),
      el("div", { class: "key-once-actions" }, copyBtn, closeBtn),
    );
  }

  function renderKeysTable() {
    if (loading && !keys.length) {
      return el("p", { class: "loading-state", text: t("stateLoading") });
    }
    if (!keys.length) {
      return el("p", { class: "empty-state", text: t("settingsSubsonicKeyEmpty") });
    }

    const rows = keys.map((item) => {
      const revokeBtn = el(
        "button",
        {
          type: "button",
          class: "btn-danger btn-ghost",
          dataset: { revokeKeyId: item.id },
        },
        t("settingsSubsonicKeyRevoke"),
      );
      revokeBtn.addEventListener(
        "click",
        once(revokeBtn, async () => {
          if (!api || typeof api.revokeSubsonicKey !== "function") return;
          try {
            await api.revokeSubsonicKey(item.id);
            if (disposed) return;
            const sid = String(item.id);
            revokedKeyIds.add(sid);
            createdDuringLoad.delete(sid);
            keys = keys.filter((row) => String(row.id) !== sid);
            if (createdKey && String(createdKey.id) === sid) {
              createdKey = null;
            }
            setNote(t("stateSaved"), "ok");
            render();
          } catch (err) {
            if (disposed) return;
            setNote(errorText(err), "error");
            render();
          }
        }),
      );

      const lastUsed = item.last_used_at
        ? t("settingsSubsonicKeyLastUsed", { date: formatTimestamp(item.last_used_at) })
        : t("settingsSubsonicKeyNeverUsed");

      return el(
        "tr",
        { dataset: { keyRow: item.id } },
        el("td", null, String(item.label || "")),
        el("td", { class: "key-prefix" }, String(item.prefix || "—")),
        el("td", { class: "key-date" }, formatTimestamp(item.created_at) || "—"),
        el("td", { class: "key-date" }, lastUsed),
        el("td", null, revokeBtn),
      );
    });

    return el(
      "div",
      { class: "key-table-wrap" },
      el(
        "table",
        { class: "key-table" },
        el(
          "tbody",
          null,
          ...rows,
        ),
      ),
    );
  }

  function renderKeysCard() {
    const labelInput = el("input", {
      type: "text",
      name: "keyLabel",
      maxlength: "64",
      required: true,
      placeholder: t("settingsSubsonicKeyLabel"),
      "aria-label": t("settingsSubsonicKeyLabel"),
    });
    const submitBtn = el("button", { type: "submit", class: "btn-primary" }, t("settingsSubsonicKeyCreate"));

    const form = el(
      "form",
      {
        class: "library-form",
        onSubmit: async (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
          const label = String(labelInput.value || "").trim();
          if (!label || !api || typeof api.createSubsonicKey !== "function") return;
          submitBtn.disabled = true;
          try {
            const res = await api.createSubsonicKey(label);
            if (disposed) return;
            createdKey = res && res.key ? { id: res.id, key: res.key, label: res.label } : null;
            labelInput.value = "";
            setNote(t("settingsSubsonicKeyCreatedOnce"), "ok");
            if (res && res.id) {
              const sid = String(res.id);
              const row = {
                id: res.id,
                label: res.label || label,
                prefix: res.prefix || "",
                created_at: res.created_at || null,
                last_used_at: res.last_used_at || null,
              };
              revokedKeyIds.delete(sid);
              if (loading) createdDuringLoad.set(sid, row);
              if (!keys.some((k) => String(k.id) === sid)) {
                keys = [...keys, row];
              }
            }
            render();
          } catch (err) {
            if (disposed) return;
            setNote(errorText(err), "error");
            render();
          } finally {
            submitBtn.disabled = false;
          }
        },
      },
      labelInput,
      submitBtn,
    );

    const noteEl = noteText
      ? el("p", { class: `note${noteKind ? ` ${noteKind}` : ""}`, role: "status", text: noteText })
      : null;

    return el(
      "section",
      { class: "settings-card" },
      el("h2", { class: "section-title", text: t("settingsSubsonicKeys") }),
      el("p", { class: "settings-hint", text: t("settingsSubsonicKeysHint") }),
      form,
      noteEl,
      renderCreatedBanner(),
      renderKeysTable(),
    );
  }

  function renderDiagnosticsCard() {
    const enabled =
      typeof ctx.isErrorReportsEnabled === "function"
        ? Boolean(ctx.isErrorReportsEnabled())
        : false;
    const toggle = el("input", {
      type: "checkbox",
      checked: enabled ? true : null,
      dataset: { action: "toggle-error-reports" },
      "aria-label": t("settingsDiagnosticsToggle"),
    });
    toggle.checked = enabled;
    toggle.addEventListener("change", () => {
      if (typeof ctx.setErrorReportsEnabled === "function") {
        ctx.setErrorReportsEnabled(Boolean(toggle.checked));
      }
      render();
    });

    return el(
      "section",
      { class: "settings-card" },
      el("h2", { class: "section-title", text: t("settingsDiagnostics") }),
      el("p", { class: "settings-hint", text: t("settingsDiagnosticsHint") }),
      el(
        "div",
        { class: "settings-account-row" },
        el(
          "label",
          { class: "settings-user-label" },
          toggle,
          " ",
          t("settingsDiagnosticsToggle"),
        ),
        el("span", {
          class: "settings-hint",
          text: enabled ? t("settingsDiagnosticsOn") : t("settingsDiagnosticsOff"),
        }),
      ),
    );
  }

  function renderAccountCard() {
    const user = api && typeof api.getUser === "function" ? api.getUser() : null;
    const username = user && user.username ? String(user.username) : "";
    const logoutBtn = el(
      "button",
      {
        type: "button",
        class: "btn-danger",
        dataset: { action: "logout" },
      },
      t("settingsLogout"),
    );
    logoutBtn.addEventListener(
      "click",
      once(logoutBtn, async () => {
        try {
          await doLogout();
        } catch (err) {
          if (disposed) return;
          setNote(errorText(err), "error");
          render();
        }
      }),
    );

    return el(
      "section",
      { class: "settings-card" },
      el("h2", { class: "section-title", text: t("settingsAccount") }),
      el(
        "div",
        { class: "settings-account-row" },
        username
          ? el("span", { class: "settings-user-label", text: t("settingsSignedInAs", { user: username }) })
          : el("span", { class: "settings-user-label", text: t("settingsAccount") }),
        logoutBtn,
      ),
    );
  }

  function render() {
    if (disposed) return;
    clear(root);
    root.append(
      el("h1", { class: "screen-title", text: t("settingsTitle") }),
      el(
        "div",
        { class: "settings-sections" },
        renderLanguageCard(),
        renderKeysCard(),
        renderDiagnosticsCard(),
        renderAccountCard(),
      ),
    );
  }

  loadKeys();

  return {
    dispose() {
      if (disposed) return;
      disposed = true;
      createdKey = null;
      if (controller) {
        controller.abort();
        controller = null;
      }
      clear(root);
    },
  };
}
