/**
 * Authentication view: sign in and invite claim tabs.
 */

import { clear, el, once } from "./dom.js";
import { getLang, setLang, t as defaultT } from "./i18n.js";

const DEFAULT_DEVICE_NAME = "Apertono Web";

function translate(ctx, key, vars = null) {
  if (ctx && typeof ctx.t === "function") return ctx.t(key, vars);
  return defaultT(key, vars);
}

function formatAuthError(err, mode, ctx) {
  const status = err && typeof err.status === "number" ? err.status : 0;
  if (status === 429) {
    const retryAfter = err && Number(err.retryAfter);
    if (Number.isFinite(retryAfter) && retryAfter > 0) {
      return translate(ctx, "errorRateLimitedSeconds", { seconds: Math.ceil(retryAfter) });
    }
    return translate(ctx, "errorRateLimited");
  }
  if (status === 422) {
    const code = err && err.code ? String(err.code).toLowerCase() : "";
    if (code === "weak_password") return translate(ctx, "authWeakPassword");
    return translate(ctx, "authPasswordHint");
  }
  if (status === 503) return translate(ctx, "errorServiceUnavailable");
  if (status === 401 || status === 403 || status === 404) {
    return mode === "claim"
      ? translate(ctx, "authInvalidCode")
      : translate(ctx, "authInvalidCredentials");
  }
  if (status === 0) return translate(ctx, "errorNetwork");
  return translate(ctx, "errorUnknown");
}

function buildField({ id, name, type, label, autocomplete, required = true, value = "", hint = "", minLength = null }) {
  const inputAttrs = {
    id,
    name,
    type,
    class: "auth-input",
    autocomplete,
    required,
    value,
  };
  if (minLength !== null) inputAttrs.minlength = String(minLength);
  const input = el("input", inputAttrs);
  if (value) input.value = value;
  const group = el(
    "div",
    { class: "auth-field" },
    el("label", { class: "auth-label", for: id, text: label }),
    input,
    hint ? el("p", { class: "auth-hint", text: hint }) : null,
  );
  return { group, input };
}

export function mountAuthView(root, ctx) {
  let disposed = false;
  let mode = "login";
  let formVersion = 0;

  const formHost = el("div", { class: "auth-form-host" });

  const loginTab = el(
    "button",
    {
      type: "button",
      role: "tab",
      class: "auth-tab",
      "aria-selected": "true",
      onClick: () => switchMode("login"),
    },
    translate(ctx, "authSignInTab"),
  );

  const claimTab = el(
    "button",
    {
      type: "button",
      role: "tab",
      class: "auth-tab",
      "aria-selected": "false",
      onClick: () => switchMode("claim"),
    },
    translate(ctx, "authClaimTab"),
  );

  function finishAuth() {
    if (disposed) return;
    if (ctx && typeof ctx.onAuthenticated === "function") {
      ctx.onAuthenticated();
    } else if (ctx && typeof ctx.navigate === "function") {
      ctx.navigate("home");
    }
  }

  function renderForm() {
    clear(formHost);
    const submitMode = mode;
    const reqVersion = formVersion;
    const isClaim = submitMode === "claim";

    const alertEl = el("p", {
      class: "note error auth-alert",
      role: "alert",
      "aria-live": "assertive",
      hidden: true,
    });

    function clearAlert() {
      alertEl.textContent = "";
      alertEl.hidden = true;
    }

    function showAlert(message) {
      if (disposed || reqVersion !== formVersion) return;
      alertEl.textContent = message;
      alertEl.hidden = false;
    }

    const usernameField = buildField({
      id: "auth-username",
      name: "username",
      type: "text",
      label: translate(ctx, "authUsername"),
      autocomplete: "username",
    });

    const codeField = isClaim
      ? buildField({
          id: "auth-code",
          name: "code",
          type: "text",
          label: translate(ctx, "authCode"),
          autocomplete: "one-time-code",
        })
      : null;

    const passwordField = buildField({
      id: "auth-password",
      name: "password",
      type: "password",
      label: translate(ctx, "authPassword"),
      autocomplete: isClaim ? "new-password" : "current-password",
      hint: isClaim ? translate(ctx, "authPasswordHint") : "",
      minLength: isClaim ? 8 : null,
    });

    let pwVisible = false;
    const togglePwBtn = el(
      "button",
      {
        type: "button",
        class: "btn-ghost auth-pw-toggle",
        dataset: { action: "toggle-password" },
        "aria-pressed": "false",
        onClick: () => {
          pwVisible = !pwVisible;
          passwordField.input.type = pwVisible ? "text" : "password";
          passwordField.input.setAttribute("type", pwVisible ? "text" : "password");
          const lbl = translate(ctx, pwVisible ? "authHidePassword" : "authShowPassword");
          togglePwBtn.textContent = lbl;
          togglePwBtn.setAttribute("aria-pressed", String(pwVisible));
        },
      },
      translate(ctx, "authShowPassword"),
    );
    const passwordWrap = el(
      "div",
      { class: "auth-field" },
      el(
        "div",
        { class: "auth-pw-head" },
        el("label", { class: "auth-label", for: "auth-password", text: translate(ctx, "authPassword") }),
        togglePwBtn,
      ),
      passwordField.input,
      isClaim ? el("p", { class: "auth-hint", text: translate(ctx, "authPasswordHint") }) : null,
    );

    const deviceField = buildField({
      id: "auth-device",
      name: "device_name",
      type: "text",
      label: translate(ctx, "authDevice"),
      autocomplete: "off",
      required: false,
      value: DEFAULT_DEVICE_NAME,
    });
    const deviceDetails = el(
      "details",
      { class: "auth-device-details" },
      el("summary", { class: "auth-device-summary", text: translate(ctx, "authDeviceOptions") }),
      deviceField.group,
    );

    const submitBtn = el(
      "button",
      {
        type: "submit",
        class: "btn-primary auth-submit",
      },
      translate(ctx, isClaim ? "authSubmitClaim" : "authSubmitSignIn"),
    );

    const runSubmit = once(submitBtn, async () => {
      if (disposed) return;
      clearAlert();
      const api = ctx && ctx.api ? ctx.api : null;
      if (!api) {
        showAlert(translate(ctx, "errorUnknown"));
        return;
      }
      const username = String(usernameField.input.value || "").trim();
      const password = String(passwordField.input.value || "");
      const code = codeField ? String(codeField.input.value || "").trim() : "";
      const deviceName = String(deviceField.input.value || "").trim() || DEFAULT_DEVICE_NAME;

      if (!username || !password || (isClaim && !code)) {
        showAlert(
          isClaim
            ? translate(ctx, "authInvalidCode")
            : translate(ctx, "authInvalidCredentials"),
        );
        return;
      }

      try {
        if (isClaim) {
          await api.claim(username, code, password, deviceName);
        } else {
          await api.login(username, password, deviceName);
        }
        finishAuth();
      } catch (err) {
        showAlert(formatAuthError(err, submitMode, ctx));
      }
    });

    const form = el(
      "form",
      {
        class: "auth-form",
        onSubmit: (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
          runSubmit();
        },
      },
      usernameField.group,
      codeField ? codeField.group : null,
      passwordWrap,
      deviceDetails,
      alertEl,
      submitBtn,
    );

    formHost.append(form);
  }

  const headingEl = el("h1", { class: "screen-title", text: translate(ctx, "authSignIn") });

  function switchMode(nextMode) {
    if (disposed || mode === nextMode) return;
    mode = nextMode === "claim" ? "claim" : "login";
    formVersion += 1;
    loginTab.setAttribute("aria-selected", String(mode === "login"));
    claimTab.setAttribute("aria-selected", String(mode === "claim"));
    const isClaimMode = mode === "claim";
    headingEl.textContent = translate(ctx, isClaimMode ? "authClaimTab" : "authSignIn");
    renderForm();
  }

  const activeLang = getLang();
  const langBar = el(
    "div",
    { class: "auth-lang-bar", role: "group", "aria-label": translate(ctx, "settingsLanguage") },
    ...["en", "ru"].map((code) =>
      el(
        "button",
        {
          type: "button",
          class: activeLang === code ? "chip is-active" : "chip",
          dataset: { authLang: code },
          "aria-pressed": String(activeLang === code),
          onClick: () => setLang(code),
        },
        code.toUpperCase(),
      ),
    ),
  );

  const card = el(
    "section",
    { class: "surface-card auth-card" },
    el(
      "div",
      { class: "auth-brand" },
      el("img", {
        class: "auth-brand-logo",
        src: "/app/icon.svg",
        alt: translate(ctx, "appName"),
      }),
      el(
        "div",
        { class: "auth-brand-text" },
        headingEl,
        el("p", { class: "note auth-subtitle", text: translate(ctx, "authRequired") }),
      ),
      langBar,
    ),
    el("div", { class: "auth-tabs", role: "tablist" }, loginTab, claimTab),
    formHost,
  );

  clear(root);
  root.append(card);
  renderForm();

  return {
    dispose: () => {
      disposed = true;
      formVersion += 1;
      clear(root);
    },
  };
}
