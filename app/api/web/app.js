/* Teaching Agent student app: a single page over the authenticated JSON API (same origin, no dependencies).

Everything shown comes from the API; text is always set with textContent, never parsed as HTML. Identity comes from
the deployment: behind the auth gateway the browser's session is enough, and the gateway signs each request; in local
development (TA_AUTH_MODE=static) the learner pastes a development token, kept for this tab only (sessionStorage).

Pages (hash routes): Today (#/), My Learning (#/learning), Progress (#/progress), History (#/history), a new goal
(#/goal/new), a learning session (#/cycle/{id}) and a lesson's reading (#/lesson/{id}). Only what the API serves to
learners is shown: lessons as learner-safe readings, never narration, slides or video (not served to learners).

Every word of the interface comes from the dictionaries (i18n.js: `tr`, `label`), never from this file; what people and
courses wrote is shown as it is. */
"use strict";

const { tr, label, subjectLabel, join, list, percent, server, rich } = I18N;

const TOKEN_KEY = "ta.token";
const LEARNER_KEY = "ta.learner";
const ACTIVE = new Set(["RUNNING", "WAITING", "BLOCKED"]);
const CEFR = { framework: "cefr", levels: ["A1", "A2", "B1", "B2", "C1", "C2"] };
const KNOWN_ERRORS = new Set([401, 404, 409, 422, 429, 503]); // the statuses with a sentence of their own (`error.*`)
const DUE_SOON_DAYS = 7; // an assignment due within this many days is on Today's list

const app = {
  me: null, learnerId: null, profile: null, urls: [], pending: {}, polling: null, view: 0,
  follow: null, // the progress stream the page follows (one at a time)
  seen: {}, cursors: {}, // per cycle: the event ids already shown, and the last stream cursor received
  routes: 0, focusHeading: false, refocus: null,
};
const STREAM_RETRIES = 3; // consecutive stream failures before the page falls back to polling
const POLL_ONLY_MS = 60000; // after a fallback, how long the tab polls before it tries the stream again

// --- small DOM helpers ---------------------------------------------------------------------------------------------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "on") for (const [ev, fn] of Object.entries(v)) el.addEventListener(ev, fn);
    else if (k === "class") el.className = v;
    else if (k === "text") I18N.text(el, v);
    else I18N.attribute(el, k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : I18N.textNode(c));
  }
  return el;
}

// An icon from index.html's <template id="icons"> (inline SVG: no icon font or image under the CSP). Decorative.
function icon(name) {
  const tpl = document.getElementById("icons");
  const src = tpl && tpl.content.querySelector(`[data-icon="${name}"]`);
  if (!src) return null;
  const svg = src.cloneNode(true);
  svg.removeAttribute("data-icon");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("class", "icon");
  return svg;
}

function show(...nodes) {
  stopPolling();
  for (const url of app.urls) URL.revokeObjectURL(url);
  app.urls = [];
  const main = document.getElementById("main");
  main.replaceChildren(...nodes.flat(Infinity).filter(Boolean));
  I18N.painted(main);
  window.scrollTo(0, 0);
  // After the learner moved to another page: focus its heading once it is painted (not a loading line), so a screen
  // reader announces where they are. Not on the first load, nor on a repaint of the same page.
  // A repaint after a change on the page (repaintFocus, for that route only): focus goes back to the control instead.
  if (app.repaintFocus && app.repaintFocus.view === app.view && main.querySelector("h1")) { // not its loading line
    const control = main.querySelector(app.repaintFocus.selector);
    app.repaintFocus = null;
    app.focusHeading = !control; // the control is gone (an error page): the heading, as after a move
    if (control) {
      control.focus(); // and scrolled back into view
      return;
    }
  }
  const heading = app.focusHeading && main.querySelector("h1");
  if (heading) {
    app.focusHeading = false;
    heading.setAttribute("tabindex", "-1");
    heading.focus({ preventScroll: true });
  }
}

// A page's renderer paints through `painter()`: once the learner has moved to another page (a newer route), a slow
// response of the old page paints nothing.
function painter() {
  const gen = app.view;
  return (...nodes) => { if (gen === app.view) show(...nodes); };
}

function go(hash) {
  if (location.hash === hash) route();
  else location.hash = hash; // hashchange routes
}

function busy(text) {
  return h("p", { class: "muted", "data-testid": "busy" }, h("span", { class: "spinner" }), text);
}

// Placeholder blocks while a page loads (decorative: the busy line says what is happening).
function loading(text) {
  return [busy(text || tr("common.loading")), h("div", { class: "skeleton-page", "aria-hidden": "true" },
    h("span", { class: "skeleton title" }),
    h("div", { class: "skeleton-row" }, [1, 2, 3].map(() => h("span", { class: "skeleton block" }))))];
}

// What ran out when it is not the learner's own allowance: the class's, which the teacher's workspace holds, or the
// learner's share of it. Nothing is said about the teacher's plan or its numbers.
function sharedOut(source) {
  return source === "workspace" ? tr("plans.class_out") : source === "student_limit" ? tr("plans.limit_out") : null;
}

// What the API says when this month's allowance is used up, or the plan lacks something: what still works, and when it
// starts again. A learner is never sent to buy a plan. Null for any other error.
function planRefusal(body) {
  const kind = body && body.error;
  if (kind !== "PlanAllowanceExhausted" && kind !== "PlanFeatureUnavailable") return null;
  const used = kind === "PlanAllowanceExhausted";
  const shared = used && sharedOut(body.source); // neither shared nor with a `plan`: someone else's own allowance
  return h("div", { class: "notice", role: "alert", "data-testid": "plan-refusal" },
    h("strong", {}, used ? shared || (body.plan ? label("allowance_out", body.allowance) : tr("plans.payer_out")) : tr("plans.locked", { feature: label("feature", body.feature) })),
    used ? h("p", {}, shared ? tr("plans.own_apart") : label("learner_still", body.allowance), " ", tr("plans.again", { date: fmtDate(body.resets_at) }),
      shared && body.allowance === "lessons" ? [" ", label("class_still", "lessons")] : null) : null);
}

function errorBox(err) {
  const refused = planRefusal(err && err.body);
  if (refused) return refused;
  if (err && err.body && err.body.error === "AccountDisabled") return h("div", { class: "error", role: "alert", "data-testid": "error" }, tr("error.disabled"));
  const status = err && err.status;
  const text = KNOWN_ERRORS.has(status) ? tr(`error.${status}`)
    : status ? tr("error.unexpected", { status: String(status) }) : tr("error.unreachable");
  return h("div", { class: "error", role: "alert", "data-testid": "error" }, text);
}

// A page's title row: an eyebrow, the title and a line under it, beside the page's actions.
function pageHeader(eyebrow, title, line, ...actions) {
  return h("div", { class: "page-header" },
    h("div", {}, eyebrow ? h("span", { class: "eyebrow" }, eyebrow) : null, h("h1", { text: title }),
      line ? h("p", {}, line) : null),
    actions.filter(Boolean).length ? h("div", { class: "row page-actions" }, actions) : null);
}

// A section's title row inside a page, with an optional link or control beside it.
function sectionHead(title, id, ...extra) {
  return h("div", { class: "row spread section-head" }, h("h2", { id, text: title }), extra);
}

function emptyState(title, text, action, testid) {
  return h("div", { class: "empty-state", "data-testid": testid || null }, h("strong", {}, title), text ? h("p", {}, text) : null, action);
}

function meter(fraction, good, name) {
  const pct = Math.max(0, Math.min(100, Math.round((Number(fraction) || 0) * 100)));
  const bar = h("span");
  bar.style.width = `${pct}%`; // through the CSSOM: the page's CSP allows no inline style attribute
  return h("div", { class: good ? "meter good" : "meter", role: "img", "aria-label": name ? tr("meter.label", { name, percent: percent(pct / 100) }) : percent(pct / 100) }, bar);
}

// The learner's own teaching language: what their goals are taught in, unless an assignment names another. A lesson and
// a cycle say which language theirs is; it is the `lang` of their text (<html lang> is the interface's), so a screen
// reader reads each in its own.
const taught = () => (app.profile && app.profile.preferences && app.profile.preferences.language_of_instruction) || "en";

const fmtDate = I18N.dateTime;
const fmtDay = (iso) => I18N.date(iso, { dateStyle: "medium" });
// A course's subject ("spanish") as a name on its own: the capital is for the languages that have one.
const subjectName = (id) => I18N.live(() => {
  const name = String(subjectLabel(id));
  return name.charAt(0).toUpperCase() + name.slice(1);
});

// How long ago, or in how long; inside the sentence `key` ("due {when}") when there is one. The full date is the
// <time>'s tooltip.
function when(iso, key) {
  if (!iso) return "";
  const text = I18N.relative(iso);
  return h("time", { datetime: iso, title: fmtDate(iso) }, key ? tr(key, { when: text }) : text);
}

function cycleBadge(status) {
  const cls = status === "COMPLETED" ? "badge good" : status === "FAILED" ? "badge bad"
    : status === "BLOCKED" ? "badge warn" : status === "CANCELLED" ? "badge neutral" : "badge info";
  return h("span", { class: cls, "data-testid": "status" }, label("cycle", status));
}

function objectiveBadge(status) {
  const cls = status === "MASTERED" ? "badge good" : status === "IN_PROGRESS" ? "badge info"
    : status === "BLOCKED" ? "badge warn" : "badge neutral";
  return h("span", { class: cls }, label("objective", status));
}

function conceptName(id, profile) {
  const concepts = ((profile || app.profile) && (profile || app.profile).concepts) || {};
  return (concepts[id] && concepts[id].name) || id;
}

// A styled confirmation (no window.confirm): a modal <dialog> that traps focus, closes on Escape and gives focus back
// to the control that opened it. Resolves true when confirmed.
function confirmDialog({ title, text, confirm, cancel = tr("common.cancel"), danger = false }) {
  return new Promise((resolve) => {
    const opener = document.activeElement;
    const dialog = h("dialog", { class: "dialog", "aria-labelledby": "dialog-title", "aria-describedby": "dialog-text", "data-testid": "dialog" });
    dialog.append(h("form", { method: "dialog" },
      h("h2", { id: "dialog-title", text: title }),
      h("p", { id: "dialog-text", text }),
      h("div", { class: "row dialog-actions" },
        // focus starts on the safe choice; Tab moves to the confirmation, Escape cancels
        h("button", { type: "button", class: "secondary", autofocus: true, "data-testid": "dialog-cancel", on: { click: () => dialog.close("cancel") } }, cancel),
        h("button", { type: "submit", value: "ok", class: danger ? "danger" : null, "data-testid": "dialog-confirm" }, confirm))));
    dialog.addEventListener("close", () => {
      const ok = dialog.returnValue === "ok";
      dialog.remove();
      if (opener && opener.isConnected && typeof opener.focus === "function") opener.focus();
      resolve(ok);
    });
    document.body.append(dialog);
    dialog.showModal();
  });
}

function newId(prefix) {
  const raw = (window.crypto && crypto.randomUUID) ? crypto.randomUUID()
    : `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`;
  return `${prefix}-${raw}`;
}

function store(kind, key, value) {
  try {
    if (value === undefined) return window[kind].getItem(key);
    if (value === null) window[kind].removeItem(key);
    else window[kind].setItem(key, value);
  } catch (_) { /* storage can be unavailable: the app still works for this page load */ }
  return null;
}

function stopPolling() {
  if (app.polling) clearTimeout(app.polling);
  app.polling = null;
  app.cyclePage = null;
  stopFollowing();
}

// --- API -----------------------------------------------------------------------------------------------------------

class ApiError extends Error {
  constructor(status, body) {
    super(`HTTP ${status}`);
    this.status = status;
    this.body = body;
  }
}

async function api(method, path, body, { allow = [] } = {}) {
  const headers = { Accept: "application/json" };
  const token = store("sessionStorage", TOKEN_KEY);
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, {
      method, headers, credentials: "same-origin", cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (_) {
    throw new ApiError(0, null);
  }
  let data = null;
  const type = response.headers.get("content-type") || "";
  if (type.includes("application/json")) data = await response.json().catch(() => null);
  if (response.status === 401 && path !== "/me") {
    renderSignIn(true);
    throw new ApiError(401, data);
  }
  if (!response.ok && !allow.includes(response.status)) throw new ApiError(response.status, data);
  return { status: response.status, data };
}

const get = (path, opts) => api("GET", path, undefined, opts).then((r) => (opts ? r : r.data));
const post = (path, body, opts) => api("POST", path, body, opts).then((r) => (opts ? r : r.data));
const patch = (path, body) => api("PATCH", path, body).then((r) => r.data);

async function blobUrl(path) {
  const headers = {};
  const token = store("sessionStorage", TOKEN_KEY);
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(path, { headers, credentials: "same-origin", cache: "no-store" });
  if (!response.ok) throw new ApiError(response.status, null);
  const url = URL.createObjectURL(await response.blob());
  app.urls.push(url);
  return url;
}

const L = () => `/learners/${encodeURIComponent(app.learnerId)}`;

// --- progress stream -----------------------------------------------------------------------------------------------
// GET /learning-cycles/{id}/stream (server-sent events) read with fetch(): EventSource cannot send the Authorization
// header, and a token never goes into a URL. Frames: `status` (the cycle view), `progress` (one learner event),
// `end`, `reconnect`. Delivery is at least once: a reconnect may repeat an event, so the page keeps the ids it has
// shown and shows each event once. A stream that closes without `end` or `reconnect` is lost: the page reads the
// cycle again through GET, which says whether it is still there (404 otherwise), before it reconnects.

function streamSupported() {
  return !!(window.fetch && window.ReadableStream && window.TextDecoder && window.AbortController);
}

function parseFrame(block) {
  const frame = {};
  for (const line of block.split("\n")) {
    if (!line || line.startsWith(":")) continue; // a heartbeat comment
    const at = line.indexOf(":");
    const key = at < 0 ? line : line.slice(0, at);
    let value = at < 0 ? "" : line.slice(at + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    frame[key] = key === "data" && frame.data !== undefined ? `${frame.data}\n${value}` : value;
  }
  if (!frame.event) return null;
  try { frame.data = frame.data ? JSON.parse(frame.data) : null; } catch (_) { return null; }
  return frame;
}

// One request. `on`: frame(frame), lost() (404), failed() (refused: 429, 5xx, no body), interrupted() (the
// connection dropped, or the stream closed without `end`/`reconnect`), ended(kind) ("end" or "reconnect").
function openStream(path, cursor, on) {
  const controller = new AbortController();
  const handle = { closed: false, close() { this.closed = true; controller.abort(); } };
  (async () => {
    const headers = { Accept: "text/event-stream" };
    const token = store("sessionStorage", TOKEN_KEY);
    if (token) headers.Authorization = `Bearer ${token}`;
    if (cursor) headers["Last-Event-ID"] = cursor;
    let response;
    try {
      response = await fetch(path, { headers, credentials: "same-origin", cache: "no-store", signal: controller.signal });
    } catch (_) {
      if (!handle.closed) on.interrupted();
      return;
    }
    if (handle.closed) return;
    if (response.status === 401) { renderSignIn(true); return; }
    if (response.status === 404) { on.lost(); return; }
    if (!response.ok || !response.body) { on.failed(); return; }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let last = null;
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done || handle.closed) break;
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
        let at;
        while ((at = buffer.indexOf("\n\n")) >= 0) {
          const frame = parseFrame(buffer.slice(0, at));
          buffer = buffer.slice(at + 2);
          if (!frame || handle.closed) continue;
          on.frame(frame);
          if (frame.event === "end" || frame.event === "reconnect") last = frame.event;
        }
      }
    } catch (_) {
      if (!handle.closed) on.interrupted();
      return;
    }
    if (handle.closed) return;
    if (last) on.ended(last);
    else on.interrupted();
  })();
  return handle;
}

// Follow a cycle's stream until it ends, reconnecting after `reconnect` or a drop (with the last cursor), and
// falling back to `opts.fallback()` after STREAM_RETRIES failures in a row. `opts`: status(view), progress(data),
// end(view), lost(), fallback(); `afterVersion` while a POST is in flight (the view's version when it was sent).
// A connection counts as a success only once it moved the cursor (a new event) or ended with `end` or
// `reconnect`: a stream that opens, sends `status` and drops each time still falls back, with backoff meanwhile.
// Returns the follow; its `stop()` closes that follow only (never another page's).
function followCycle(cycleId, opts) {
  stopFollowing();
  const id = encodeURIComponent(cycleId);
  const query = opts.afterVersion === undefined || opts.afterVersion === null ? "" : `?after_version=${opts.afterVersion}`;
  const seen = app.seen[cycleId] = app.seen[cycleId] || new Set();
  const state = { stopped: false, failures: 0, handle: null };
  app.follow = state;
  const stop = () => { state.stopped = true; if (app.follow === state) app.follow = null; };
  state.stop = () => { stop(); if (state.handle) state.handle.close(); };
  const retry = () => {
    if (state.stopped) return;
    state.failures += 1;
    if (state.failures >= STREAM_RETRIES) {
      stop();
      app.pollOnlyUntil = Date.now() + POLL_ONLY_MS;
      opts.fallback();
      return;
    }
    setTimeout(connect, Math.min(8000, 500 * 2 ** (state.failures - 1)));
  };
  const connect = () => {
    if (state.stopped) return;
    state.handle = openStream(`/learning-cycles/${id}/stream${query}`, app.cursors[cycleId], {
      frame(f) {
        if (state.stopped) return;
        if (f.id && f.id !== app.cursors[cycleId]) state.failures = 0; // the stream moved on: it works
        if (f.event === "progress" && f.data && f.data.event) {
          if (!seen.has(f.data.event.event_id)) {
            seen.add(f.data.event.event_id);
            opts.progress(f.data);
          }
        } else if (f.event === "status" && f.data) {
          opts.status(f.data);
        }
        if (f.id) app.cursors[cycleId] = f.id; // after the frame is shown: a replay is deduplicated, never lost
        if (f.event === "end" && f.data) { stop(); opts.end(f.data); }
      },
      ended(kind) { state.failures = 0; if (kind === "reconnect") connect(); },
      lost() { if (!state.stopped) { stop(); opts.lost(); } },
      failed: retry,
      interrupted() {
        if (state.stopped) return;
        get(`/learning-cycles/${id}`, { allow: [404] }).then((r) => {
          if (state.stopped) return;
          if (r.status === 404) { stop(); opts.lost(); } else retry();
        }).catch(retry);
      },
    });
  };
  if (!streamSupported()) { stop(); opts.fallback(); return state; }
  connect();
  return state;
}

function stopFollowing() {
  const state = app.follow;
  app.follow = null;
  if (!state) return;
  state.stopped = true;
  if (state.handle) state.handle.close();
}

// The progress shown while work runs: fixed text per event (its learner-safe message) and the step it belongs to.
function progressPanel(cycle, title) {
  const lines = h("ol", { class: "progress-lines plain small", "data-testid": "progress-lines" });
  const panel = h("div", { class: "card", "data-testid": "progress" },
    h("p", { class: "muted", "data-testid": "busy" }, h("span", { class: "spinner" }), title || tr("progress.working")), lines);
  let steps = (cycle && cycle.steps) || [];
  return {
    node: panel,
    status(view) { steps = view.steps || steps; },
    add(data) {
      const childId = data.source.startsWith("task:") ? data.source.slice(5) : null;
      const step = childId ? steps.find((s) => s.child_id === childId) : null;
      const where = step ? label("step", step.kind) : tr("progress.your_session");
      lines.append(h("li", { "data-testid": "progress-line", "data-event-id": data.event.event_id }, tr("progress.line", { where, message: server(data.event.message) })));
      lines.scrollTop = lines.scrollHeight; // the newest line in view (the list scrolls; CSS caps its height)
    },
  };
}

// While a POST that drives the cycle is in flight: show its progress in `slot`. The POST's own response renders
// the result; the stream only shows what happens meanwhile, and is closed when the POST returns (`stop()`).
function watchWhile(cycle, slot, title) {
  const panel = progressPanel(cycle, title);
  slot.replaceChildren(panel.node);
  const follow = followCycle(cycle.cycle_id, {
    afterVersion: cycle.version,
    status: (v) => panel.status(v),
    progress: (d) => panel.add(d),
    end: () => {}, // the POST's response follows
    lost: () => show(h("h1", { text: tr("cycle.title") }), errorBox({ status: 404 })),
    fallback: () => {}, // the spinner stays until the POST returns
  });
  return { stop: () => follow.stop() };
}

// --- start: who is this, and for which learner ---------------------------------------------------------------------

// The tab bar and Sign out: shown once the page acts for a learner, hidden when signed out or after a deletion.
function setShell(on) {
  document.getElementById("nav").hidden = !on;
  document.getElementById("sign-out").hidden = !on;
  document.body.classList.toggle("with-tabs", on);
}

function wireShell() {
  for (const a of document.querySelectorAll("#nav a[data-icon]")) a.prepend(icon(a.dataset.icon));
  document.getElementById("sign-out").addEventListener("click", () => {
    store("sessionStorage", TOKEN_KEY, null);
    store("sessionStorage", LEARNER_KEY, null);
    location.hash = "#/";
    location.reload();
  });
  // The skip link moves focus without touching the hash: the hash is the page's route.
  document.getElementById("skip-link").addEventListener("click", (e) => {
    e.preventDefault();
    document.getElementById("main").focus();
  });
  window.addEventListener("hashchange", () => route());
}

async function boot() {
  wireShell();
  let me;
  try {
    me = await api("GET", "/me", undefined, { allow: [401] });
  } catch (err) {
    return show(h("h1", { text: tr("app.name") }), errorBox(err));
  }
  if (me.status === 401) return renderSignIn(false);
  app.me = me.data;
  const ids = app.me.learner_ids;
  const remembered = store("sessionStorage", LEARNER_KEY);
  if (ids.length === 0) return renderNoLearner();
  if (ids.length > 1 && !ids.includes(remembered)) return renderLearnerPicker(ids);
  await useLearner(ids.includes(remembered) ? remembered : ids[0]);
}

async function useLearner(learnerId) {
  app.learnerId = learnerId;
  store("sessionStorage", LEARNER_KEY, learnerId);
  const found = await api("GET", L(), undefined, { allow: [404] }).catch((err) => ({ error: err }));
  if (found.error) return show(errorBox(found.error));
  setShell(true);
  if (found.status === 404) return renderOnboarding();
  app.profile = found.data;
  route();
}

function renderSignIn(expired) {
  setShell(false);
  const input = h("input", { type: "password", id: "token", autocomplete: "off", "data-testid": "token" });
  const form = h("form", {
    on: {
      submit: (e) => {
        e.preventDefault();
        if (!input.value.trim()) return;
        store("sessionStorage", TOKEN_KEY, input.value.trim());
        location.reload();
      },
    },
  }, h("label", { for: "token", text: tr("signin.token") }), input,
  h("p", { class: "hint" }, tr("signin.token_hint")),
  h("button", { type: "submit", "data-testid": "sign-in" }, tr("signin.title")));
  show(h("div", { class: "auth" },
    pageHeader(tr("signin.eyebrow"), tr("signin.title")),
    expired ? h("div", { class: "error", role: "alert" }, tr("error.401")) : null,
    h("div", { class: "card" },
      h("p", {}, tr("signin.app")),
      h("p", { class: "muted small" }, tr("signin.local")),
      form)));
}

function renderNoLearner() {
  show(pageHeader(null, tr("nolearner.title")), h("div", { class: "card" },
    h("p", {}, tr("nolearner.text")),
    (app.me.roles || []).includes("teacher")
      ? h("p", {}, tr("nolearner.teacher"), " ", h("a", { href: "/app/teacher.html", "data-testid": "teacher-link" },
        tr("nolearner.teacher_link"))) : null));
}

function renderLearnerPicker(ids) {
  show(pageHeader(null, tr("picker.title")), h("div", { class: "card" },
    h("ul", { class: "pick-list" }, ids.map((id) => h("li", {},
      h("button", { type: "button", class: "secondary", on: { click: () => useLearner(id) } }, id))))));
}

function renderOnboarding() {
  const name = h("input", { type: "text", id: "display-name", maxlength: 80, required: true, autocomplete: "given-name", "data-testid": "display-name" });
  const minutes = h("select", { id: "minutes" }, [15, 30, 45, 60].map((m) =>
    h("option", { value: m, selected: m === 30 }, tr("common.minutes", { n: m }))));
  const feedback = h("div");
  const form = h("form", {
    on: {
      submit: async (e) => {
        e.preventDefault();
        const button = form.querySelector("button");
        button.disabled = true;
        try {
          app.profile = await api("PUT", L(), {
            display_name: name.value.trim(),
            preferences: { session_minutes: Number(minutes.value) },
          }).then((r) => r.data);
          go("#/goal/new");
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
          button.disabled = false;
        }
      },
    },
  }, feedback, h("label", { for: "display-name", text: tr("onboarding.name") }), name,
  h("label", { for: "minutes", text: tr("onboarding.minutes") }), minutes,
  h("p", {}), h("button", { type: "submit", "data-testid": "save-profile" }, tr("common.continue")));
  show(h("div", { class: "auth" },
    pageHeader(tr("onboarding.step"), tr("onboarding.title"), tr("onboarding.text")),
    h("div", { class: "card" }, form),
    h("p", { class: "muted small" }, rich("onboarding.privacy", {
      link: h("a", { href: "privacy.html", "data-testid": "onboarding-privacy" }, tr("privacy.link")) }))));
}

// --- routing -------------------------------------------------------------------------------------------------------

const TAB_OF = { "": "today", learning: "learning", goal: "learning", progress: "progress", history: "history" };

function route() {
  if (!app.learnerId) return;
  // A confirmation open on the page the learner left (the Back button while it was open) is cancelled: it belongs to
  // that page and must not act on the next one.
  for (const d of document.querySelectorAll("dialog[open]")) d.close("cancel");
  app.view += 1;
  app.routes += 1;
  if (app.repaintFocus && app.repaintFocus.view !== app.view) app.repaintFocus = null; // meant for an earlier route
  // the first page of the load keeps focus where the browser put it; a repaint after a change keeps it on the control
  app.focusHeading = app.routes > 1 && !app.repaintFocus;
  const parts = (location.hash.replace(/^#\/?/, "") || "").split("/").map(decodeURIComponent);
  const [page, id] = parts;
  const tab = TAB_OF[page || ""] || null;
  for (const a of document.querySelectorAll("#nav a[data-nav]")) {
    const current = a.dataset.nav === tab;
    a.classList.toggle("active", current);
    if (current) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  const pages = {
    "": renderToday, learning: renderLearning, progress: renderProgress, history: renderHistory,
    goal: renderGoalForm, cycle: () => renderCycle(id), lesson: () => renderLesson(id),
  };
  (pages[page] || renderToday)();
}

// --- reads shared by the pages -------------------------------------------------------------------------------------

function curriculumOf(goal) {
  return get(`/goals/${encodeURIComponent(goal.goal_id)}/curriculum`, { allow: [404] })
    .then((r) => (r.status === 404 ? null : r.data)).catch(() => null);
}

function activeCycles(cycles) {
  return cycles.filter((c) => ACTIVE.has(c.status)).sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
}

function dueSoon(assignments, now = Date.now()) {
  return assignments.filter((a) => a.assignment_status === "ACTIVE" && a.progress.status !== "COMPLETED"
    && a.progress.status !== "NOT_ASSIGNED" && new Date(a.due_at).getTime() - now <= DUE_SOON_DAYS * 86400000)
    .sort((a, b) => Date.parse(a.due_at) - Date.parse(b.due_at));
}

// --- today: the next thing to do, what waits, the goals at a glance -------------------------------------------------

async function renderToday() {
  const show = painter();
  show(loading(tr("today.loading")));
  let goals, cycles, next, assignments, progress;
  try {
    [goals, cycles, next, assignments, progress] = await Promise.all([get(`${L()}/goals`), get(`${L()}/learning-cycles`),
      get(`${L()}/next-action`), get(`${L()}/assignments`).catch(() => []), get(`${L()}/progress`).catch(() => null)]);
  } catch (err) {
    return show(pageHeader(null, tr("nav.today")), errorBox(err));
  }
  const name = app.profile && app.profile.display_name;
  const today = I18N.date(new Date().toISOString(), { weekday: "long", month: "long", day: "numeric" });
  const activeGoals = goals.filter((g) => g.status === "ACTIVE");
  if (goals.length === 0) {
    return show(pageHeader(today, name ? tr("today.hello", { name }) : tr("nav.today"), tr("today.setup")),
      h("div", { class: "card highlight hero", "data-testid": "no-goal" },
        h("span", { class: "eyebrow" }, tr("today.get_started")),
        h("h2", { text: tr("today.first_goal") }),
        h("p", {}, tr("today.first_goal_text")),
        h("a", { class: "button", href: "#/goal/new" }, tr("goals.set"))));
  }
  const curricula = await Promise.all(activeGoals.map(curriculumOf));
  const active = activeCycles(cycles);
  // Pending exercises first: a session waiting for the learner's answers. The newest is the hero card and any others
  // are listed right under it, before anything else on the page. Sessions being prepared or paused are not exercises
  // to do: they take the hero card only when nothing waits, and are otherwise listed among today's tasks.
  const pending = active.filter((c) => c.status === "WAITING");
  const first = pending[0] || active[0] || null;
  const hero = first ? activeCard(first) : nextActionCard(next, activeGoals, curricula);
  const line = pending.length ? tr("today.line_pending", { n: pending.length })
    : first ? tr("today.line_active") : tr("today.line_plan");
  show(pageHeader(today, name ? tr("today.hello", { name }) : tr("nav.today"), line),
    hero,
    pending.length > 1 ? pendingList(pending.slice(1)) : null,
    progress ? todayStats(progress) : null,
    h("div", { class: "dash-grid" },
      h("section", { "aria-labelledby": "tasks-title" }, sectionHead(tr("today.tasks"), "tasks-title"),
        todayTasks(active.filter((c) => c !== first && c.status !== "WAITING"), progress, dueSoon(assignments))),
      h("section", { "aria-labelledby": "goals-title" },
        sectionHead(tr("today.goals"), "goals-title", h("a", { href: "#/learning", "data-testid": "manage-goals" }, tr("today.manage_goals"))),
        todayGoals(goals, activeGoals, curricula))));
}

function todayStats(p) {
  const tile = (value, text, testid, iconName) => h("div", { class: "tile stat", "data-testid": testid },
    h("span", { class: "tile-icon" }, icon(iconName)), h("span", { class: "tile-value" }, value), h("span", { class: "tile-label" }, text));
  return h("div", { class: "tiles stats", "data-testid": "today-stats" },
    tile(percent(p.average_mastery), tr("stat.mastery"), "stat-mastery", "progress"),
    tile(String(p.lessons_completed), tr("stat.lessons", { n: p.lessons_completed }), "stat-lessons", "book"),
    tile(String(p.mastered.length), tr("stat.mastered", { n: p.mastered.length }), "stat-mastered", "check"),
    tile(String(p.assessments_taken), tr("stat.checks", { n: p.assessments_taken }), "stat-checks", "pencil"));
}

// What else waits today: sessions waiting for the learner beyond the one in the hero card, reviews that are due and
// assignments due within a week. Each with its link when there is a page to go to; none is a button that does nothing.
// The other sessions in progress, each with its own Continue: shown right under the hero card.
function pendingList(cycles) {
  return h("section", { class: "card pending", "aria-labelledby": "pending-title", "data-testid": "pending" },
    h("div", { class: "row spread" }, h("h2", { id: "pending-title" }, tr("today.more_pending")),
      h("span", { class: "badge pending-badge", "data-testid": "pending-count" }, String(cycles.length))),
    h("ul", { class: "task-list" }, cycles.map((c) => h("li", { class: "task", "data-testid": "task-session" },
      h("span", { class: "task-icon" }, icon("pencil")),
      h("div", { class: "task-body" }, h("strong", { text: c.action.objective_description || label("action", c.action.action) }),
        h("span", { class: "muted small" }, c.waiting && I18N.has(`waiting.${c.waiting.kind}`) ? tr(`waiting.${c.waiting.kind}`) : label("cycle", c.status))),
      h("a", { class: "button secondary", href: `#/cycle/${encodeURIComponent(c.cycle_id)}` }, tr("common.continue"))))));
}

// What else is on today's list: other sessions in progress, assignments due within a week and reviews that are due. Each with its link when there
// is a page to go to; none is a button that does nothing.
function todayTasks(otherActive, progress, assignments) {
  const items = [];
  for (const c of otherActive) { // being prepared, or paused: shown, but not as an exercise to do
    items.push(h("li", { class: "task", "data-testid": "task-active" },
      h("span", { class: "task-icon" }, icon(c.status === "BLOCKED" ? "clock" : "play")),
      h("div", { class: "task-body" }, h("a", { href: `#/cycle/${encodeURIComponent(c.cycle_id)}` },
        c.action.objective_description || label("action", c.action.action)),
      h("span", { class: "muted small" }, c.status === "BLOCKED" ? tr(awaitingTeacher(c) ? "state.teacher" : "state.problem")
        : tr("state.preparing")))));
  }
  for (const a of assignments) {
    const overdue = a.progress.status === "OVERDUE";
    items.push(h("li", { class: "task", "data-testid": "task-assignment" },
      h("span", { class: "task-icon" }, icon("flag")),
      h("div", { class: "task-body" }, h("a", { href: "#/learning" }, a.title),
        h("span", { class: "muted small" }, `${a.class_name} · `, when(a.due_at, overdue ? "due.was" : "due.when"))),
      overdue ? h("span", { class: "badge bad" }, tr("assignment.OVERDUE")) : null));
  }
  const due = (progress && progress.due_for_review) || [];
  if (due.length) {
    const names = list(due.slice(0, 3).map((id) => conceptName(id)));
    items.push(h("li", { class: "task", "data-testid": "task-review" },
      h("span", { class: "task-icon" }, icon("review")),
      h("div", { class: "task-body" }, h("strong", {}, tr("today.reviews", { n: due.length })),
        h("span", { class: "muted small" }, tr(due.length > 3 ? "today.reviews_text_more" : "today.reviews_text", { names })))));
  }
  if (!items.length) {
    return h("div", { "data-testid": "today-tasks" },
      emptyState(tr("today.caught_up"), tr("today.caught_up_text"), null, "caught-up"));
  }
  return h("div", { class: "card", "data-testid": "today-tasks" }, h("ul", { class: "task-list" }, items));
}

function todayGoals(goals, activeGoals, curricula) {
  const shown = goals.filter((g) => g.status === "ACTIVE" || g.status === "PAUSED").slice(0, 4);
  if (!shown.length) {
    return h("div", {}, emptyState(tr("today.no_active"), tr("today.no_active_text"),
      h("a", { class: "button secondary", href: "#/goal/new" }, tr("goals.add"))));
  }
  return h("div", { class: "card" }, h("ul", { class: "goal-list" }, shown.map((g) => {
    const cur = curricula[activeGoals.indexOf(g)] || null;
    const p = cur && cur.progress;
    return h("li", { "data-testid": "today-goal" },
      h("div", { class: "row spread" }, h("strong", { text: g.title }),
        g.status === "PAUSED" ? h("span", { class: "badge neutral" }, tr("goal.PAUSED")) : g.target_level ? h("span", { class: "badge" }, g.target_level) : null),
      p ? [meter(p.percent_complete / 100, p.goal_complete, g.title),
        h("span", { class: "muted small" }, tr("goals.skills_mastered", { done: p.mastered, n: p.required }))]
        : h("span", { class: "muted small" }, g.status === "PAUSED" ? tr("goal.PAUSED") : tr("goals.no_path")));
  })));
}

function awaitingTeacher(cycle) {
  return Boolean(cycle.failure && cycle.failure.kind === "APPROVAL");
}

function activeCard(cycle) {
  const what = cycle.action.objective_description || label("action", cycle.action.action);
  const status = cycle.status === "BLOCKED" ? tr(awaitingTeacher(cycle) ? "state.teacher" : "state.problem")
    : tr(cycle.status === "RUNNING" ? "state.preparing" : "state.pending");
  const line = cycle.status === "WAITING" && cycle.waiting
    ? (I18N.has(`waiting.${cycle.waiting.kind}`) ? tr(`waiting.${cycle.waiting.kind}`) : null)
    : cycle.status === "RUNNING" ? tr("today.preparing")
      : awaitingTeacher(cycle) ? tr("today.teacher_reviews") : null;
  return h("div", { class: "card highlight hero", "data-testid": "active-cycle" },
    h("div", { class: "row" }, h("span", { class: cycle.status === "BLOCKED" ? "badge warn" : cycle.status === "WAITING" ? "badge pending-badge" : "badge", "data-testid": "active-status" }, status),
      h("span", { class: "muted small" }, label("action", cycle.action.action))),
    h("h2", { text: what }),
    line ? h("p", { class: "muted" }, line) : null,
    stepper(cycle, true),
    h("div", { class: "row" }, h("a", { class: "button", href: `#/cycle/${encodeURIComponent(cycle.cycle_id)}`, "data-testid": "continue" },
      icon("play"), tr("common.continue"))));
}

function nextActionCard(next, goals, curricula) {
  const card = h("div", { class: "card highlight hero", "data-testid": "next-action" });
  const unplanned = goals.filter((_, i) => !curricula[i]);
  if (next.action === "WAIT" && unplanned.length) {
    const g = unplanned[0];
    const feedback = h("div");
    const button = h("button", {
      type: "button", "data-testid": "plan",
      on: {
        click: async () => {
          button.disabled = true;
          feedback.replaceChildren(busy(tr("plan.busy")));
          try {
            await planCurriculum(g.goal_id);
            renderToday();
          } catch (err) {
            feedback.replaceChildren(errorBox(err));
            button.disabled = false;
          }
        },
      },
    }, tr("plan.button"));
    card.append(h("span", { class: "eyebrow" }, tr("plan.eyebrow")), h("h2", { text: tr("plan.title", { title: g.title }) }),
      h("p", {}, tr("plan.text")), feedback, button);
    return card;
  }
  const minutes = app.profile && app.profile.preferences && app.profile.preferences.session_minutes;
  card.append(h("div", { class: "row" }, h("span", { class: next.action === "COMPLETE" ? "badge good" : "badge" },
    next.action === "COMPLETE" ? tr("common.done") : tr("next.up")),
  minutes && next.action !== "WAIT" && next.action !== "COMPLETE"
    ? h("span", { class: "chip", "data-testid": "session-length" }, icon("clock"), tr("next.session", { n: minutes })) : null),
  h("h2", { text: label("action", next.action) }));
  if (next.objective_description) card.append(h("p", { class: "lead", "data-testid": "objective", text: next.objective_description }));
  if (next.action === "WAIT") {
    card.append(h("p", { class: "muted" }, next.next_review_at
      ? tr("next.review_due", { date: fmtDate(next.next_review_at) }) : tr("next.come_back")));
  } else if (next.action === "COMPLETE") {
    card.append(h("p", {}, tr("next.complete")));
  } else {
    const feedback = h("div");
    const button = h("button", { type: "button", "data-testid": "start", on: { click: () => startCycle(button, feedback) } }, icon("play"), tr("next.start"));
    card.append(feedback, h("div", { class: "row" }, button));
  }
  card.append(h("details", {}, h("summary", {}, tr("next.why")), h("p", { class: "muted small", text: server(next.reason) })));
  return card;
}

async function startCycle(button, feedback) {
  button.disabled = true;
  app.pending.start = app.pending.start || newId("web");
  const key = app.pending.start;
  feedback.replaceChildren(busy(tr("next.preparing")));
  // The cycle's id comes with the POST's response: find it by its key meanwhile, then show its progress. Only
  // while this page is shown: once the learner moved on, nothing here touches the page they are on.
  const gen = app.view;
  let finding = true;
  let follow = null;
  const here = () => finding && gen === app.view;
  const find = async () => {
    if (!here()) return;
    try {
      const mine = (await get(`${L()}/learning-cycles`)).find((c) => c.idempotency_key === key);
      if (mine && here()) {
        const panel = progressPanel(mine, tr("next.preparing"));
        feedback.replaceChildren(panel.node);
        follow = followCycle(mine.cycle_id, { status: (v) => panel.status(v), progress: (d) => panel.add(d),
          end: () => {}, lost: () => {}, fallback: () => {} });
        return;
      }
    } catch (_) { /* the POST's own result decides */ }
    if (here()) setTimeout(find, 1000);
  };
  setTimeout(find, 500);
  try {
    const cycle = await post(`${L()}/learning-cycles`, { idempotency_key: key })
      .finally(() => { finding = false; if (follow) follow.stop(); });
    app.pending.start = null;
    go(`#/cycle/${encodeURIComponent(cycle.cycle_id)}`);
  } catch (err) {
    if (err.status === 409) app.pending.start = null;
    feedback.replaceChildren(errorBox(err));
    button.disabled = false;
  }
}

// --- my learning: goals, assignments, vocabulary and grammar, courses, classes ---------------------------------------

async function renderLearning() {
  const show = painter();
  show(loading());
  let goals, assignments, courses;
  try {
    [goals, assignments, courses] = await Promise.all([get(`${L()}/goals`), get(`${L()}/assignments`).catch(() => []),
      get("/courses").catch(() => [])]);
  } catch (err) {
    return show(pageHeader(null, tr("nav.learning")), errorBox(err));
  }
  const live = goals.filter((g) => g.status !== "CANCELLED");
  const curricula = await Promise.all(live.map(curriculumOf));
  const ordered = goals.slice().sort((a, b) => goalRank(a) - goalRank(b));
  show(pageHeader(tr("learning.eyebrow"), tr("nav.learning"), tr("learning.text"),
    h("a", { class: "button", href: "#/goal/new", "data-testid": "add-goal" }, tr("goals.add"))),
  h("section", { "aria-labelledby": "goals-title" }, sectionHead(tr("learning.goals"), "goals-title"),
    ordered.length ? h("div", { class: "card-grid" }, ordered.map((g) => {
      const i = live.indexOf(g);
      const assigned = assignments.find((a) => a.progress.goal_id === g.goal_id) || null;
      return goalCard(g, i >= 0 ? curricula[i] : null, assigned);
    })) : h("div", {}, emptyState(tr("goals.none"), tr("goals.none_text"),
      h("a", { class: "button", href: "#/goal/new" }, tr("goals.set"))))),
  h("section", { "aria-labelledby": "assignments-title" }, sectionHead(tr("learning.assignments"), "assignments-title"), assignmentsCard(assignments)),
  h("section", { "aria-labelledby": "skills-title" }, sectionHead(tr("learning.skills"), "skills-title"),
    skillsCard(live, curricula)),
  courses.length ? h("section", { "aria-labelledby": "courses-title" }, sectionHead(tr("learning.courses"), "courses-title"),
    h("div", { class: "card-grid" }, courses.map((c) => courseCard(c, live)))) : null,
  h("section", { "aria-labelledby": "classes-title" }, sectionHead(tr("learning.classes"), "classes-title"), classesCard()));
}

function goalRank(g) {
  return { ACTIVE: 0, PAUSED: 1, COMPLETED: 2, CANCELLED: 3 }[g.status] ?? 4;
}

// A goal the learner's teacher assigned to their class (Important item 3): the class and the due date are shown, and
// the learner may change only its priority, or pause and resume it.
function taughtIn(assigned) {
  return tr("goals.language", { language: I18N.languageName(assigned.teaching_language || taught()) });
}

function assignmentBadges(assigned) {
  const p = assigned.progress;
  if (p.status === "OVERDUE") return h("span", { class: "badge bad", "data-testid": "overdue" }, tr("assignment.OVERDUE"));
  if (p.status === "COMPLETED" && p.completed_late) return h("span", { class: "badge warn", "data-testid": "completed-late" }, tr("assignment.late"));
  return null;
}

function goalCard(goal, curriculum, assigned) {
  const statusClass = goal.status === "COMPLETED" ? "badge good" : goal.status === "ACTIVE" ? "badge" : "badge neutral";
  const card = h("div", { class: `card goal-card${goal.status === "ACTIVE" ? "" : " quiet"}`, "data-testid": "goal", "data-goal": goal.goal_id },
    h("div", { class: "row spread goal-head" }, h("h3", { text: goal.title }),
      h("span", { class: "row badges" }, assigned ? assignmentBadges(assigned) : null,
        h("span", { class: statusClass, "data-testid": "goal-status" }, label("goal", goal.status)))),
    h("p", { class: "muted small" }, join(" · ", goal.domain ? subjectName(goal.domain) : null,
      goal.target_level ? tr("goals.target", { level: goal.target_level }) : null,
      goal.target_date ? tr("goals.by", { date: fmtDay(goal.target_date) }) : null)));
  if (assigned) {
    card.append(h("p", { class: "small assigned", "data-testid": "assigned-by" },
      tr("goals.assigned", { name: assigned.class_name, date: fmtDate(assigned.due_at) })));
    card.append(h("p", { class: "small muted", "data-testid": "teaching-language" }, taughtIn(assigned)));
    if (assigned.description) card.append(h("p", { class: "small", text: assigned.description }));
    if (assigned.assignment_status === "ACTIVE" && (goal.status === "ACTIVE" || goal.status === "PAUSED")) {
      card.append(assignedControls(goal));
    }
  }
  if (curriculum) {
    const p = curriculum.progress;
    card.append(meter(p.percent_complete / 100, p.goal_complete, goal.title),
      h("p", { class: "small muted" }, tr("goals.skills_mastered", { done: p.mastered, n: p.required })));
  } else if (goal.status === "ACTIVE") {
    card.append(h("p", { class: "small muted" }, tr("goals.no_path_today")));
  }
  return card;
}

function assignedControls(goal) {
  const feedback = h("div");
  const change = (body) => async () => {
    // a repaint of the same page, not a move: focus goes back to the control in the same goal's card (read before the
    // request: by its end focus may be elsewhere). Only if the learner is still on this page when it returns.
    const gen = app.view;
    const control = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.testid : null;
    try {
      await patch(`/goals/${encodeURIComponent(goal.goal_id)}`, body);
      if (gen !== app.view) return;
      const next = control === "pause-goal" ? "resume-goal" : control === "resume-goal" ? "pause-goal" : control;
      app.repaintFocus = next ? { view: app.view + 1, selector: `[data-goal="${CSS.escape(goal.goal_id)}"] [data-testid="${next}"]` } : null;
      route();
    } catch (err) {
      feedback.replaceChildren(errorBox(err));
    }
  };
  const priority = h("select", { "aria-label": tr("goals.priority"), "data-testid": "goal-priority" },
    [1, 2, 3, 4, 5].map((n) => h("option", { value: n, selected: n === goal.priority }, n === 1 ? tr("goals.priority_highest", { n }) : n === 5 ? tr("goals.priority_lowest", { n }) : String(n))));
  priority.addEventListener("change", () => change({ priority: Number(priority.value) })());
  const paused = goal.status === "PAUSED";
  return h("div", {}, h("div", { class: "row" },
    h("button", { type: "button", class: "secondary", "data-testid": paused ? "resume-goal" : "pause-goal",
      on: { click: change({ status: paused ? "ACTIVE" : "PAUSED" }) } }, tr(paused ? "goals.resume" : "goals.pause")),
    h("label", { class: "choice small" }, tr("goals.priority"), priority)), feedback);
}

async function planCurriculum(goalId) {
  const r = await api("POST", `/goals/${encodeURIComponent(goalId)}/curriculum`, undefined, { allow: [422] });
  if (r.status === 422) throw new ApiError(422, r.data);
  return r.data;
}

function assignmentsCard(items) {
  if (!items.length) {
    return h("div", { "data-testid": "assignments" },
      emptyState(tr("assignments.none"), tr("assignments.none_text")));
  }
  const sorted = items.slice().sort((a, b) => Date.parse(a.due_at) - Date.parse(b.due_at));
  return h("div", { class: "card", "data-testid": "assignments" }, h("ul", { class: "item-list" }, sorted.map((a) => {
    const p = a.progress;
    const status = label("assignment", a.assignment_status === "CANCELLED" ? "CANCELLED" : p.status);
    return h("li", { "data-testid": "assignment" },
      h("div", { class: "row spread" }, h("strong", { text: a.title }),
        h("span", { class: "row badges" }, assignmentBadges(a),
          p.status === "OVERDUE" ? null : h("span", { class: p.status === "COMPLETED" ? "badge good" : a.assignment_status === "CANCELLED" ? "badge neutral" : "badge" }, status))),
      h("p", { class: "muted small" }, join(" · ", a.class_name, tr("due.on", { date: fmtDate(a.due_at) }),
        taughtIn(a), p.planned ? tr("goals.skills", { done: p.objectives_mastered, n: p.objectives_required }) : null)),
      p.planned && p.objectives_required ? meter(p.objectives_mastered / p.objectives_required, p.status === "COMPLETED", a.title) : null);
  })));
}

// The vocabulary and grammar points of the learner's paths: each goal's objectives with their status and mastery.
// The API does not tell a word list from a grammar point, so they are listed together under the path's own names.
function skillsCard(goals, curricula) {
  const planned = goals.map((g, i) => [g, curricula[i]]).filter(([, c]) => c && c.objectives.length);
  if (!planned.length) {
    return h("div", { "data-testid": "skills" },
      emptyState(tr("skills.none"), tr("skills.none_text")));
  }
  const groups = ["IN_PROGRESS", "NOT_STARTED", "BLOCKED", "MASTERED"];
  return h("div", { class: "card", "data-testid": "skills" }, planned.map(([g, cur]) => {
    const byStatus = {};
    for (const o of cur.objectives) (byStatus[o.status] = byStatus[o.status] || []).push(o);
    return h("div", { class: "skill-goal" },
      planned.length > 1 ? h("h3", { text: g.title }) : null,
      groups.filter((s) => byStatus[s]).map((s) => h("div", { class: "skill-group" },
        h("p", { class: "group-label" }, join(" · ", label("skills", s), String(byStatus[s].length))),
        h("ul", { class: "skill-list" }, byStatus[s].sort((a, b) => a.order - b.order).map((o) => h("li", { "data-testid": "skill" },
          h("div", { class: "skill-text" }, h("strong", { text: o.name }), h("span", { class: "muted small", text: o.description })),
          h("div", { class: "skill-meter" }, meter(o.current_mastery / (o.target_mastery || 1), o.status === "MASTERED", o.name),
            h("span", { class: "muted small" }, percent(o.current_mastery)))))))));
  }));
}

function courseCard(course, goals) {
  const mine = goals.filter((g) => g.domain === course.subject);
  const levels = course.levels.length > 1 ? `${course.levels[0]}–${course.levels[course.levels.length - 1]}` : course.levels.join("");
  const topics = course.topics.slice(0, 6);
  return h("div", { class: "card course-card", "data-testid": "course" },
    h("div", { class: "row spread" }, h("h3", { text: course.title }), mine.length ? h("span", { class: "badge good" }, tr("courses.yours")) : null),
    h("p", { class: "muted small" }, join(" · ", tr("courses.levels", { levels }), tr("courses.units", { n: course.units }), tr("courses.skills", { n: course.concepts }))),
    topics.length ? h("ul", { class: "chips", "aria-label": tr("courses.topics") }, topics.map((t) => h("li", { class: "chip" }, t)),
      course.topics.length > topics.length ? h("li", { class: "chip more" }, tr("courses.more", { n: course.topics.length - topics.length })) : null) : null,
    mine.length ? h("p", { class: "small" }, tr("courses.your_goal", { titles: list(mine.map((g) => g.title)) })) : null);
}

// A teacher's class: the learner joins with the code the teacher gave them, which lets that teacher see (never change)
// their progress on the teacher dashboard.
function classesCard() {
  const card = h("div", { class: "card", "data-testid": "classes" }, busy(tr("common.loading")));
  const code = h("input", { type: "text", id: "join-code", maxlength: 64, autocomplete: "off", "data-testid": "join-code" });
  const feedback = h("div");
  const fill = async () => {
    let classes;
    try {
      classes = await get(`${L()}/classes`);
    } catch (err) {
      return card.replaceChildren(errorBox(err));
    }
    const form = h("form", {
      class: "join-form",
      on: {
        submit: async (e) => {
          e.preventDefault();
          if (!code.value.trim()) return;
          const button = form.querySelector("button");
          button.disabled = true;
          try {
            await post(`${L()}/classes`, { join_code: code.value.trim() });
            code.value = "";
            feedback.replaceChildren();
            fill();
          } catch (err) {
            feedback.replaceChildren(err.status === 404
              ? h("div", { class: "error", role: "alert", "data-testid": "error" }, tr("classes.bad_code"))
              : errorBox(err));
            button.disabled = false;
          }
        },
      },
    }, feedback, h("label", { for: "join-code", text: tr("classes.join_label") }),
    h("div", { class: "inline-field" }, code, h("button", { type: "submit", class: "secondary", "data-testid": "join-class" }, tr("classes.join"))),
    h("p", { class: "hint" }, tr("classes.join_hint")));
    card.replaceChildren(
      classes.length ? h("ul", { class: "class-list" }, classes.map((c) => h("li", { "data-testid": "enrollment", text: c.name })))
        : h("p", { class: "muted small" }, tr("classes.none")),
      form);
  };
  fill();
  return card;
}

// --- goal form -----------------------------------------------------------------------------------------------------

async function renderGoalForm() {
  const show = painter();
  show(busy(tr("common.loading")));
  let courses;
  try {
    courses = await get("/courses");
  } catch (err) {
    return show(pageHeader(null, tr("goalform.title")), errorBox(err));
  }
  const subject = courses.length
    ? h("select", { id: "subject", "data-testid": "subject" }, courses.map((c) => h("option", { value: c.course_id }, c.title)))
    : h("input", { type: "text", id: "subject", value: "spanish", required: true, "data-testid": "subject" });
  const level = h("select", { id: "level", "data-testid": "level" });
  const title = h("input", { type: "text", id: "title", maxlength: 200, "data-testid": "goal-title" });
  const date = h("input", { type: "date", id: "date" });
  // Without courses (the fixture knowledge base) a goal is a language goal on the CEFR scale.
  const course = () => courses.find((c) => c.course_id === subject.value) || CEFR;
  const fillLevels = () => {
    const c = course();
    level.replaceChildren(...c.levels.map((lv, i, all) => h("option", { value: lv, selected: i === all.length - 1 }, lv)));
    suggest();
  };
  const levelValue = () => level.value;
  const domain = () => (courses.length ? course().subject : subject.value.trim().toLowerCase());
  let typed = false;
  // The title is content: it is saved, planned from and shown to teachers. So its suggestion is in the language the
  // learner is taught in, not in the interface's.
  const suggest = () => {
    if (typed) return;
    const s = domain();
    title.value = levelValue() && s
      ? I18N.content(taught(), "goalform.suggestion", { level: levelValue(), subject: subjectLabel(s), Subject: subjectName(s) }) : "";
  };
  title.addEventListener("input", () => { typed = true; });
  subject.addEventListener("change", fillLevels);
  subject.addEventListener("input", suggest);
  level.addEventListener("change", suggest);
  fillLevels();
  const feedback = h("div");
  app.pending.goal = app.pending.goal || newId("goal");
  const form = h("form", {
    on: {
      submit: async (e) => {
        e.preventDefault();
        const button = form.querySelector("button");
        if (!levelValue() || !domain() || !title.value.trim()) {
          feedback.replaceChildren(h("div", { class: "error", role: "alert" }, tr("goalform.missing")));
          return;
        }
        button.disabled = true;
        feedback.replaceChildren(busy(tr("goalform.saving")));
        const body = {
          title: title.value.trim(), domain: domain(), target_level: levelValue(), idempotency_key: app.pending.goal,
          metadata: { framework_id: course().framework },
        };
        if (date.value) body.target_date = new Date(`${date.value}T23:59:00`).toISOString();
        try {
          const goal = await post(`${L()}/goals`, body);
          app.pending.goal = null;
          // A failed plan leaves the goal saved: today's page offers "Plan my path" again.
          await planCurriculum(goal.goal_id).catch(() => null);
          go("#/");
        } catch (err) {
          if (err.status) app.pending.goal = newId("goal"); // refused: a corrected goal is a new request
          feedback.replaceChildren(errorBox(err));
          button.disabled = false;
        }
      },
    },
  }, feedback,
  h("div", { class: "form-grid" },
    h("div", {}, h("label", { for: "subject", text: tr(courses.length ? "goalform.course" : "goalform.subject") }), subject),
    h("div", {}, h("label", { for: "level", text: tr("goalform.level") }), level)),
  h("label", { for: "title", text: tr("goalform.goal") }), title,
  h("label", { for: "date", text: tr("goalform.date") }), date,
  h("p", {}), h("button", { type: "submit", "data-testid": "save-goal" }, tr("goalform.save")));
  show(h("div", { class: "auth" }, pageHeader(tr("nav.learning"), tr("goalform.title"), tr("goalform.text")),
    h("div", { class: "card" }, form)));
}

// --- a learning cycle: lesson, diagnostic, session, evaluation -----------------------------------------------------

async function renderCycle(cycleId, view) {
  if (!location.hash.startsWith(`#/cycle/${encodeURIComponent(cycleId)}`)) { app.refocus = null; return; } // the learner moved on
  const generation = app.view;
  const show = painter();
  if (!view) show(busy(tr("common.loading")));
  let cycle = view;
  try {
    cycle = cycle || await get(`/learning-cycles/${encodeURIComponent(cycleId)}`);
  } catch (err) {
    return show(h("div", { class: "reader" }, h("h1", { text: tr("cycle.title") }), errorBox(err)));
  }
  const header = h("div", { class: "session-head" },
    h("a", { class: "back-link", href: "#/", "data-testid": "back-today" }, tr("cycle.back")),
    h("span", { class: "eyebrow" }, label("action", cycle.action.action)),
    h("h1", { text: cycle.action.objective_description || tr("cycle.title") }),
    stepper(cycle));
  const lesson = cycle.steps.find((s) => s.kind === "LESSON" && s.status === "COMPLETED" && s.child_id);
  const lessonLink = lesson
    ? h("a", { class: "button secondary", href: `#/lesson/${encodeURIComponent(lesson.child_id)}`, "data-testid": "read-lesson" }, icon("book"), tr("cycle.read_lesson"))
    : null;
  const body = await cycleBody(cycle, lessonLink);
  const footer = ACTIVE.has(cycle.status) ? h("p", { class: "session-foot" }, h("button", {
    type: "button", class: "link", "data-testid": "cancel",
    on: {
      click: async () => {
        const gen = app.view;
        const ok = await confirmDialog({ title: tr("cycle.stop_title"), text: tr("cycle.stop_text"),
          confirm: tr("cycle.stop_confirm"), cancel: tr("cycle.stop_cancel"), danger: true });
        if (!ok || gen !== app.view) return;
        try { renderCycle(cycleId, await post(`/learning-cycles/${encodeURIComponent(cycleId)}/cancel`)); } catch (err) { show(h("div", { class: "reader" }, header, errorBox(err))); }
      },
    },
  }, tr("cycle.stop"))) : null;
  show(h("div", { class: "reader" }, header, body, footer));
  const refocus = app.refocus;
  app.refocus = null; // for this rendering only, painted or not
  if (refocus && generation === app.view) {
    const target = document.querySelector(refocus);
    if (target) target.focus({ preventScroll: true });
  }
  // A newer rendering (two routes in a row, e.g. the start's own and a hash change) owns the page and its stream:
  // this one painted nothing, so it must not take the stream over (its progress would go to a panel never shown).
  if (generation !== app.view) return;
  if (cycle.status !== "RUNNING") return;
  // A RUNNING cycle is followed through its progress stream until the stream ends. When nobody drives it (between
  // two requests) the page resumes it, as before, and keeps showing the progress while that request runs. Without
  // the stream (not available, or failing) the page polls as before: every 2 s while another request drives it.
  const panel = body.panel;
  const page = {}; // this rendering: a resume that returns after a newer rendering paints nothing
  app.cyclePage = page;
  let resuming = false;
  let scheduled = false;
  const resume = () => {
    if (resuming || app.cyclePage !== page) return;
    resuming = true;
    post(`/learning-cycles/${encodeURIComponent(cycleId)}/resume`)
      .then((v) => { if (app.cyclePage === page) renderCycle(cycleId, v); })
      .catch((err) => { if (app.cyclePage === page) show(h("div", { class: "reader" }, header, errorBox(err))); });
  };
  const poll = () => {
    app.polling = setTimeout(() => (cycle.busy_until ? renderCycle(cycleId) : resume()), cycle.busy_until ? 2000 : 300);
  };
  if (app.pollOnlyUntil && Date.now() < app.pollOnlyUntil) return poll();
  followCycle(cycleId, {
    status: (v) => {
      panel.status(v);
      if (v.status === "RUNNING" && !v.busy_until && !resuming && !scheduled) {
        scheduled = true;
        app.polling = setTimeout(resume, 300);
      }
    },
    progress: (d) => panel.add(d),
    end: (v) => renderCycle(cycleId, v),
    lost: () => show(h("div", { class: "reader" }, header, errorBox({ status: 404 }))),
    fallback: () => { if (!resuming) poll(); },
  });
}

function stepper(cycle, compact) {
  const current = cycle.steps.find((s) => s.status !== "COMPLETED");
  return h("ol", { class: compact ? "steps compact" : "steps", "aria-label": tr("cycle.steps") }, cycle.steps.map((s) => {
    const state = s.status === "COMPLETED" ? "done" : s === current ? "current" : "";
    return h("li", { class: state, "aria-current": state === "current" ? "step" : null },
      label("step", s.kind), state === "done" ? h("span", { class: "visually-hidden" }, " ", tr("cycle.step_done")) : null);
  }));
}

// What a session paused by an allowance says. The pause outlasts the month, a larger plan and the class itself, so the
// plan as it is now decides, not the pause: what is used up and until when, or to try again.
async function pausedTexts(cycle) {
  const { source, at } = cycle.failure;
  const plan = await get("/me/plan");
  const again = tr("plans.again", { date: fmtDate(plan.period.end) });
  const isOut = (a) => a.limit !== null && a.remaining <= 0;
  if (!sharedOut(source)) {
    const out = plan.allowances.filter((a) => a.key !== "speech_characters" && isOut(a));
    return out.length ? [...out.map((a) => label("allowance_out", a.key)), again] : [tr("plans.go_on")];
  }
  if (new Date(at) < new Date(plan.period.start)) return [tr("plans.new_month")];
  const goal = (await get(`${L()}/goals`)).find((g) => g.goal_id === cycle.action.goal_id);
  const room = plan.classes.find((c) => c.learner_id === app.learnerId && goal && c.class_id === goal.metadata.class_id);
  if (!room) return [tr("plans.maybe_room")]; // no longer in the class: not its work any more
  if (source === "student_limit") {
    const out = room.allowances.filter(isOut).map((a) => a.key);
    if (!out.length) return [tr("plans.maybe_room")];
    return [sharedOut(source), again, tr("plans.own_apart"), ...(out.includes("lessons") ? [label("class_still", "lessons")] : [])];
  }
  // `available` is the class's tutoring only: when that has room, its lessons may still be what ran out
  return [...(room.available ? [tr("plans.class_was_out"), tr("plans.maybe_room")] : [sharedOut(source)]), again, tr("plans.own_apart")];
}

async function cycleBody(cycle, lessonLink) {
  const id = cycle.cycle_id;
  if (cycle.status === "RUNNING") {
    const panel = progressPanel(cycle);
    return Object.assign(panel.node, { panel });
  }
  if (cycle.status === "BLOCKED") {
    // A lesson waiting for the teacher's release (failure kind APPROVAL): nothing is wrong, and the page does not
    // resume it by itself; "Check again" asks once.
    const teacher = awaitingTeacher(cycle);
    const feedback = h("div");
    const button = h("button", {
      type: "button", "data-testid": "retry",
      on: {
        click: async () => {
          button.disabled = true;
          const watch = watchWhile(cycle, feedback, tr(teacher ? "cycle.checking" : "cycle.retrying"));
          try { renderCycle(id, await post(`/learning-cycles/${encodeURIComponent(id)}/resume`).finally(watch.stop)); } catch (err) { feedback.replaceChildren(errorBox(err)); button.disabled = false; }
        },
      },
    }, tr(teacher ? "cycle.check_again" : "cycle.try_again"));
    const usedUp = !teacher && cycle.failure && cycle.failure.category === "PlanAllowanceExhausted";
    const which = h("p", { class: "muted small" }); // once the plan is read: what is used up and until when, or that it is not any more
    if (usedUp) {
      pausedTexts(cycle).then((texts) => which.replaceChildren(I18N.textNode(join(" ", ...texts)))).catch(() => null);
    }
    const message = teacher ? tr("cycle.teacher_text")
      : usedUp ? tr("plans.paused")
      : cycle.failure && cycle.failure.message ? server(cycle.failure.message) : tr("cycle.problem");
    return h("div", { class: "card state-card", "data-testid": teacher ? "awaiting-teacher" : "blocked" },
      h("span", { class: "state-icon" }, icon(teacher ? "clock" : "alert")),
      h("h2", { text: tr(teacher ? "state.teacher" : "cycle.paused") }),
      h("p", { class: teacher ? "notice info" : "notice", text: message }),
      teacher ? h("p", { class: "muted small" }, tr("cycle.meanwhile")) : usedUp ? which : null,
      feedback, h("div", { class: "row" }, button, teacher ? h("a", { class: "button secondary", href: "#/history" }, tr("cycle.open_history")) : null));
  }
  if (cycle.status === "FAILED") {
    return h("div", { class: "card state-card" }, h("div", { class: "error", text: cycle.failure && cycle.failure.message ? server(cycle.failure.message) : tr("cycle.failed") }),
      h("a", { class: "button", href: "#/" }, tr("cycle.home")));
  }
  if (cycle.status === "CANCELLED") {
    return h("div", { class: "card state-card", "data-testid": "cancelled" }, h("h2", { text: tr("cycle.stopped") }),
      h("p", {}, tr("cycle.stopped_text")), h("a", { class: "button", href: "#/" }, tr("cycle.home")));
  }
  if (cycle.status === "COMPLETED") return outcomeCard(cycle, lessonLink);
  const prompt = cycle.prompt;
  if (!prompt) return h("div", { class: "card" }, busy(tr("cycle.waiting")));
  if (prompt.kind === "SESSION_QUESTION") return sessionView(cycle, lessonLink);
  return sheetForm(cycle, prompt, lessonLink);
}

function respondKey(cycle) {
  const ref = cycle.waiting ? cycle.waiting.ref : cycle.cycle_id;
  app.pending[ref] = app.pending[ref] || newId("resp");
  return ref;
}

async function respond(cycle, payload, feedback, controls, refocus) {
  const ref = respondKey(cycle);
  controls.forEach((c) => { c.disabled = true; });
  feedback.replaceChildren(busy(tr("cycle.sending")));
  const watch = watchWhile(cycle, feedback, tr("cycle.sending_next"));
  try {
    const view = await post(`/learning-cycles/${encodeURIComponent(cycle.cycle_id)}/responses`,
      { client_response_id: app.pending[ref], ...payload }).finally(watch.stop); // a refused POST closes it too
    delete app.pending[ref];
    app.refocus = refocus || null;
    renderCycle(cycle.cycle_id, view);
  } catch (err) {
    if (err.status === 409) { delete app.pending[ref]; return renderCycle(cycle.cycle_id); }
    if (err.status === 422) delete app.pending[ref];
    feedback.replaceChildren(errorBox(err));
    controls.forEach((c) => { c.disabled = false; });
  }
}

function sheetForm(cycle, prompt, lessonLink) {
  const lang = cycle.language || taught();
  const diagnostic = prompt.kind === "DIAGNOSTIC_QUESTIONS";
  const fields = [];
  const total = prompt.questions.length;
  const counter = h("span", { class: "sheet-count", "data-testid": "answered", "aria-live": "polite" });
  const bar = h("span");
  const track = h("div", { class: "meter", "aria-hidden": "true" }, bar);
  const recount = () => {
    const done = fields.filter((f) => f.read()).length;
    I18N.text(counter, tr("sheet.answered", { done, n: total }));
    bar.style.width = `${total ? Math.round((done / total) * 100) : 0}%`;
  };
  const questions = prompt.questions.map((q, i) => {
    const name = `q${i}`;
    let input;
    if (Array.isArray(q.choices) && q.choices.length) {
      input = h("div", { role: "radiogroup", "aria-labelledby": `${name}-label` }, q.choices.map((choice, j) =>
        h("label", { class: "choice" }, h("input", { type: "radio", name, value: choice, id: `${name}-${j}` }), h("span", { lang }, choice))));
      fields.push({ q, read: () => (input.querySelector("input:checked") || {}).value || "" });
    } else {
      input = h("input", { type: "text", id: name, autocomplete: "off", "aria-labelledby": `${name}-label`, "data-testid": "sheet-answer" });
      fields.push({ q, read: () => input.value.trim() });
    }
    input.addEventListener("input", recount);
    input.addEventListener("change", recount);
    return h("div", { class: "question" }, h("p", { id: `${name}-label` }, h("span", { class: "q-num" }, `${i + 1}. `), h("span", { lang }, q.prompt)), input);
  });
  recount();
  const feedback = h("div");
  const submit = h("button", { type: "submit", "data-testid": "submit-sheet" }, tr("sheet.send"));
  const form = h("form", {
    on: {
      submit: (e) => {
        e.preventDefault();
        const answers = fields.map(({ q, read }) => ({ question_id: q.question_id, answer: read() }));
        if (answers.some((a) => !a.answer)) {
          feedback.replaceChildren(h("div", { class: "error", role: "alert" }, tr("sheet.missing")));
          return;
        }
        respond(cycle, { answers }, feedback, [submit]);
      },
    },
  }, questions, feedback, h("div", { class: "row sheet-submit" }, submit));
  return h("div", { class: "card exercise", "data-testid": diagnostic ? "diagnostic" : "evaluation" },
    h("div", { class: "row spread exercise-head" },
      h("div", {}, h("span", { class: "eyebrow" }, label("check", diagnostic ? "diagnostic" : "evaluation")),
        h("h2", { text: tr(diagnostic ? "sheet.diagnostic_title" : "sheet.evaluation_title") })),
      counter),
    track,
    h("p", { class: "muted" }, tr(diagnostic ? "sheet.diagnostic_text" : "sheet.evaluation_text")),
    !diagnostic && lessonLink ? h("p", { class: "muted small" }, tr("sheet.lesson_hidden")) : null,
    form,
    !diagnostic && lessonLink ? h("div", { class: "row exercise-aside" }, lessonLink) : null);
}

async function sessionView(cycle, lessonLink) {
  const prompt = cycle.prompt;
  const lang = cycle.language || taught();
  const step = cycle.steps.find((s) => s.kind === "TEACHING_SESSION");
  let turns = prompt.teacher_turns;
  if (step && step.child_id) {
    try { turns = (await get(`/teaching-sessions/${encodeURIComponent(step.child_id)}`)).turns; } catch (_) { /* the prompt's turns are enough */ }
  }
  const chat = h("div", { class: "chat", "data-testid": "chat", role: "log", "aria-label": tr("chat.label") }, turns.map((t) =>
    h("div", { class: t.speaker === "LEARNER" ? "bubble learner" : "bubble teacher" },
      h("span", { class: "who" }, tr(t.speaker === "LEARNER" ? "chat.you" : "chat.teacher")), h("span", { lang }, t.content))));
  const q = prompt.question;
  const feedback = h("div");
  const text = h("input", { type: "text", id: "reply", autocomplete: "off", maxlength: 2000, "data-testid": "reply" });
  const send = h("button", { type: "submit", "data-testid": "send" }, tr("chat.send"));
  const ask = h("button", { type: "button", class: "secondary", "data-testid": "ask" }, tr("chat.ask"));
  const stop = h("button", { type: "button", class: "link", "data-testid": "stop" }, tr("chat.stop"));
  const choices = q && q.choices && q.choices.length ? h("div", { class: "row choice-row", role: "group", "aria-label": tr("chat.choices") }, q.choices.map((c) =>
    h("button", { type: "button", class: "secondary", lang, "data-testid": "choice", on: { click: () => respond(cycle, { answer: c, kind: "answer" }, feedback, controls, "#reply") } }, c))) : null;
  const controls = [send, ask, stop, ...(choices ? [...choices.children] : [])];
  const hint = h("p", { class: "hint", id: "reply-hint", "data-testid": "reply-hint" }, tr("chat.hint", { ask: tr("chat.ask") }));
  text.setAttribute("aria-describedby", "reply-hint");
  ask.addEventListener("click", () => {
    if (!text.value.trim()) {
      I18N.text(hint, tr("chat.hint_question", { ask: tr("chat.ask") }));
      hint.classList.add("attention");
      text.focus();
      return;
    }
    respond(cycle, { answer: text.value.trim(), kind: "question" }, feedback, controls, "#reply");
  });
  stop.addEventListener("click", async () => {
    const gen = app.view;
    const ok = await confirmDialog({ title: tr("chat.end_title"), text: tr("chat.end_text"),
      confirm: tr("chat.end_confirm"), cancel: tr("chat.end_cancel") });
    if (ok && gen === app.view && stop.isConnected) respond(cycle, { answer: "stop", kind: "stop" }, feedback, controls);
  });
  const form = h("form", {
    class: "composer",
    on: {
      submit: (e) => {
        e.preventDefault();
        if (!text.value.trim()) { text.focus(); return; }
        respond(cycle, { answer: text.value.trim(), kind: "answer" }, feedback, controls, "#reply");
      },
    },
  }, choices, h("label", { for: "reply", text: tr(choices ? "chat.reply_or" : "chat.reply") }), text, hint,
  h("div", { class: "row composer-actions" }, send, ask, h("span", { class: "spacer" }), stop));
  return h("div", { class: "practice" },
    h("div", { class: "card practice-card" },
      h("div", { class: "row spread exercise-head" }, h("div", {}, h("span", { class: "eyebrow" }, tr("chat.eyebrow")),
        h("h2", { text: tr("chat.title") })),
      q && q.hint_level ? h("span", { class: "badge info", "data-testid": "question" }, tr("chat.hinted")) : null),
      chat, feedback, form),
    lessonLink ? h("p", { class: "row exercise-aside" }, lessonLink) : null);
}

function outcomeCard(cycle, lessonLink) {
  const outcome = cycle.outcome || {};
  const changes = (outcome.mastery_changes || []).map((c) => {
    const up = c.after >= c.before;
    return h("li", { class: "change" },
      h("div", { class: "row spread" }, h("span", { class: "change-name" }, conceptName(c.concept_id)),
        h("span", { class: up ? "change-delta up" : "change-delta" }, join(" → ", percent(c.before), percent(c.after)))),
      meter(c.after, false, conceptName(c.concept_id)));
  });
  const next = outcome.next_action;
  return h("div", { class: "card highlight hero outcome", "data-testid": "outcome" },
    h("span", { class: "badge good" }, icon("check"), tr("common.done")),
    h("h2", { text: I18N.has(`result.${outcome.result}`) ? tr(`result.${outcome.result}`) : tr("result.finished") }),
    changes.length ? [h("h3", { text: tr("outcome.mastery") }), h("ul", { class: "change-list" }, changes)] : null,
    next ? h("p", { class: "muted" }, tr("outcome.next", { what: next.objective_description || label("action", next.action) })) : null,
    h("div", { class: "row" }, h("a", { class: "button", href: "#/", "data-testid": "home" }, tr("cycle.home")), lessonLink));
}

// --- the lesson (learner-safe reading) -----------------------------------------------------------------------------

async function renderLesson(lessonId) {
  const show = painter();
  show(busy(tr("lesson.loading")));
  const r = await api("GET", `/lessons/${encodeURIComponent(lessonId)}/reading`, undefined, { allow: [409] }).catch((err) => ({ error: err }));
  const back = h("p", { class: "back-row" }, h("button", { type: "button", class: "link back-link", "data-testid": "back", on: { click: () => history.back() } }, tr("lesson.back")));
  if (r.error) return show(back, h("h1", { text: tr("step.LESSON") }), errorBox(r.error));
  if (r.status === 409) return show(back, h("h1", { text: tr("step.LESSON") }), h("p", { class: "notice info" }, tr("lesson.preparing")));
  const d = r.data;
  const lang = d.language || taught();
  const titled = d.sections.filter((s) => s.heading);
  const sectionId = (i) => `lesson-section-${i}`;
  // A table of contents for longer lessons: buttons that scroll to the section (an in-page link would change the
  // hash, which is the page's route).
  const toc = titled.length >= 3 ? h("nav", { class: "lesson-toc", "aria-label": tr("lesson.toc"), "data-testid": "lesson-toc" },
    h("p", { class: "group-label" }, tr("lesson.toc")),
    h("ol", {}, d.sections.map((s, i) => (s.heading ? h("li", {}, h("button", {
      type: "button", class: "link", lang,
      on: { click: () => { const el = document.getElementById(sectionId(i)); if (el) { el.scrollIntoView({ block: "start" }); el.focus({ preventScroll: true }); } } },
    }, s.heading)) : null)))) : null;
  const article = h("article", { class: "lesson", "data-testid": "lesson" },
    h("header", { class: "lesson-head" },
      h("div", { class: "row" }, d.level ? h("span", { class: "badge", "data-testid": "lesson-level" }, tr("lesson.level", { level: d.level })) : null,
        h("span", { class: "muted small" }, tr("lesson.sections", { n: d.sections.length }))),
      d.title ? h("h1", { lang, text: d.title }) : h("h1", { text: tr("step.LESSON") })),
    d.withheld ? h("p", { class: "notice small", "data-testid": "withheld" }, tr(d.question_open ? "lesson.withheld_open" : "lesson.withheld")) : null,
    d.objectives.length ? h("div", { class: "lesson-goals" }, h("h2", { text: tr("lesson.objectives") }),
      h("ul", { class: "check-list" }, d.objectives.map((o) => h("li", {}, icon("check"), h("span", { lang, text: o }))))) : null,
    d.introduction.length ? h("p", { class: "lesson-intro", lang, text: d.introduction.join(" ") }) : null,
    toc);
  d.sections.forEach((s, i) => {
    const section = h("section", { "data-testid": "section", id: sectionId(i), tabindex: "-1" }, s.heading ? h("h2", { lang, text: s.heading }) : null,
      s.paragraphs.length ? h("p", { lang, text: s.paragraphs.join(" ") }) : null,
      s.examples.length ? h("div", { class: "examples" }, h("h3", { text: tr("lesson.examples") }),
        h("ul", { class: "example-list", lang }, s.examples.map((x) => h("li", { text: x })))) : null,
      s.analogy ? h("aside", { class: "analogy", "aria-label": tr("lesson.analogy") }, h("strong", {}, tr("lesson.analogy")), h("p", { lang, text: s.analogy })) : null);
    for (const img of s.images) {
      const el = h("img", { lang, alt: img.description || "", "data-testid": "image" });
      section.append(h("figure", {}, el, img.description ? h("figcaption", { class: "muted small", lang, text: img.description }) : null));
      blobUrl(`/artifacts/${encodeURIComponent(img.artifact_id)}/content`).then((url) => { el.src = url; }).catch(() => el.closest("figure").remove());
    }
    article.append(section);
  });
  if (d.summary.length) article.append(h("section", { class: "lesson-summary", "data-testid": "lesson-summary" }, h("h2", { text: tr("lesson.summary") }), h("p", { lang, text: d.summary.join(" ") })));
  if (d.references.length) {
    article.append(h("h2", { text: tr("lesson.sources") }), h("ul", { class: "plain small" }, d.references.map((ref) => h("li", {},
      ref.url ? h("a", { href: ref.url, target: "_blank", rel: "noopener noreferrer" }, ref.title) : ref.title,
      ref.publisher ? ` · ${ref.publisher}` : ""))));
  }
  show(h("div", { class: "reader" }, back, h("div", { class: "card lesson-card" }, article)));
}

// --- progress ------------------------------------------------------------------------------------------------------

async function renderProgress() {
  const show = painter();
  show(loading());
  const usage = h("div", {}); // filled when the plan is read: the page never waits for it (404: no plans here)
  get("/me/plan", { allow: [404] }).then((r) => {
    if (r.status !== 404) usage.replaceChildren(h("section", { "aria-labelledby": "usage-title" }, sectionHead(tr("plans.this_month"), "usage-title"), usageCard(r.data)));
  }).catch(() => null);
  let progress, profile, goals;
  try {
    [progress, profile, goals] = await Promise.all([get(`${L()}/progress`), get(L()), get(`${L()}/goals`)]);
  } catch (err) {
    return show(pageHeader(null, tr("nav.progress")), errorBox(err));
  }
  app.profile = profile;
  const name = (id) => conceptName(id, profile);
  const concepts = (title, ids, testid, empty, iconName) => h("div", { class: "card concept-card", "data-testid": testid },
    h("h3", {}, icon(iconName), h("span", {}, title), h("span", { class: "count" }, String(ids.length))),
    ids.length ? h("ul", { class: "plain" }, ids.map((id) => h("li", { text: name(id) }))) : h("p", { class: "muted small" }, empty));
  const curricula = await Promise.all(goals.filter((g) => g.status !== "CANCELLED").map((g) => curriculumOf(g).then((c) => [g, c])));
  const subjects = (progress.subjects || []).filter((s) => s.estimated_level || s.target_level);
  show(pageHeader(tr("progress.eyebrow"), tr("nav.progress"), tr("progress.text")),
    h("div", { class: "card summary", "data-testid": "summary" },
      h("div", { class: "summary-main" },
        h("span", { class: "group-label" }, tr("stat.mastery")),
        h("span", { class: "summary-value" }, percent(progress.average_mastery)),
        meter(progress.average_mastery, false, tr("stat.mastery")),
        h("p", { class: "muted small" }, join(" · ", tr("progress.lessons", { n: progress.lessons_completed }), tr("progress.checks", { n: progress.assessments_taken })))),
      subjects.length ? h("div", { class: "levels", "data-testid": "levels" }, subjects.map((s) => h("div", { class: "level" },
        h("span", { class: "group-label" }, subjectName(s.subject)),
        h("span", { class: "level-pair" }, h("span", { class: "muted small" }, tr("progress.now")),
          h("span", { class: "badge", "data-testid": "level-now" }, s.estimated_level || tr("progress.not_placed")),
          s.target_level ? [h("span", { class: "muted", "aria-hidden": "true" }, "→"), h("span", { class: "muted small" }, tr("progress.target")),
            h("span", { class: "badge violet", "data-testid": "level-target" }, s.target_level)] : null)))) : null),
    h("div", { class: "concept-grid" },
      concepts(tr("skills.MASTERED"), progress.mastered, "mastered", tr("progress.mastered_none"), "check"),
      concepts(tr("progress.weak"), progress.weak, "weak", tr("progress.weak_none"), "alert"),
      concepts(tr("progress.due"), progress.due_for_review, "due", tr("progress.due_none"), "review")),
    curricula.filter(([, c]) => c).map(([g, cur]) => h("section", { "aria-label": g.title }, sectionHead(g.title, null), pathCard(cur))),
    h("section", { "aria-labelledby": "feedback-title" }, sectionHead(tr("progress.checks_title"), "feedback-title"), checksCard(profile)),
    usage,
    h("section", { "aria-labelledby": "data-title" }, sectionHead(tr("data.title"), "data-title"), dataCard()));
}

// One allowance or limit as a line: what is used of it, and when nothing is left, what still works.
function allowanceItem(a, name, outBadge, still) {
  const taken = a.used + a.reserved;
  const out = a.limit !== null && a.remaining <= 0;
  return h("li", { "data-testid": "usage-allowance", "data-allowance": a.key },
    h("div", { class: "row spread" }, h("strong", {}, name), out ? h("span", { class: "badge warn" }, outBadge) : null),
    a.limit ? meter(taken / a.limit, false, name) : null,
    h("span", { class: "muted small" }, a.limit === null ? tr("plans.used_only", { used: taken }) : tr("plans.used", { used: taken, limit: a.limit })),
    out ? h("p", { class: "small" }, still) : null);
}

// What is left this month (GET /me/plan), and when it starts again: the learner's own allowance, for practice they
// start themselves, and for each class their own share of the teacher's workspace. Of the workspace itself only whether
// it has run out is said: its plan and its numbers are the teacher's. Lessons are read, not heard, in this app, so
// narration is left out; searches are made for a lesson, so they show only when they are what is missing.
function usageCard(plan) {
  const shown = plan.allowances.filter((a) => a.key !== "speech_characters" && (a.key !== "searches" || (a.limit !== null && a.remaining <= 0)));
  const classes = plan.classes.filter((c) => c.learner_id === app.learnerId);
  return h("div", { class: "card", "data-testid": "usage" },
    classes.map((c) => h("section", { class: "usage-part", "aria-label": c.name, "data-testid": "usage-class" },
      h("h3", {}, tr("plans.class_work", { name: c.name })),
      c.available ? null : h("p", { class: "notice small", "data-testid": "class-out" }, tr("plans.class_out")),
      h("ul", { class: "item-list" }, c.allowances.map((a) => allowanceItem(a, label("class_allowance", a.key), tr("plans.limit_reached"), label("class_still", a.key)))))),
    classes.length > 1 ? h("p", { class: "muted small", "data-testid": "same-teacher" }, tr("plans.same_teacher")) : null,
    h("section", { class: "usage-part", "data-testid": "usage-own" }, classes.length ? h("h3", {}, tr("plans.own_practice")) : null,
      h("ul", { class: "item-list" }, shown.map((a) => allowanceItem(a, label("allowance", a.key), tr("plans.out"), label("learner_still", a.key))))),
    h("p", { class: "muted small" }, tr("plans.again", { date: fmtDate(plan.period.end) })));
}

// A goal's path: its objectives in order, as steps done, current and still to come.
function pathCard(cur) {
  const p = cur.progress;
  return h("div", { class: "card", "data-testid": "curriculum" },
    h("div", { class: "row spread" }, h("span", { class: "muted small" }, tr("goals.skills_mastered", { done: p.mastered, n: p.required })),
      p.goal_complete ? h("span", { class: "badge good" }, tr("action.COMPLETE")) : h("span", { class: "badge" }, percent(p.percent_complete / 100))),
    meter(p.percent_complete / 100, p.goal_complete, tr("progress.goal")),
    h("ol", { class: "path" }, cur.objectives.slice().sort((a, b) => a.order - b.order).map((o) =>
      h("li", { class: `path-step ${o.status.toLowerCase()}`, "data-testid": "objective-step" },
        h("span", { class: "path-dot", "aria-hidden": "true" }),
        h("div", { class: "path-body" },
          h("div", { class: "row spread" }, h("strong", { text: o.name }), objectiveBadge(o.status)),
          meter(o.current_mastery / (o.target_mastery || 1), o.status === "MASTERED", o.name))))));
}

// Past checks as the learner may see them (AnswerOutcomeView: right or wrong, never the expected answer).
function checksCard(profile) {
  const checks = (profile.assessments || []).filter((a) => a.evaluations.length).slice().sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
  if (!checks.length) {
    return h("div", { "data-testid": "checks" }, emptyState(tr("checks.none"), tr("checks.none_text")));
  }
  return h("div", { class: "card", "data-testid": "checks" }, h("ul", { class: "item-list" }, checks.slice(0, 8).map((a) => {
    const right = a.evaluations.filter((e) => e.correct).length;
    const total = a.evaluations.length;
    const up = a.mastery_changes.filter((c) => c.after > c.before).length;
    return h("li", { "data-testid": "check-result" },
      h("div", { class: "row spread" }, h("strong", {}, label("check", a.kind)),
        h("span", { class: right === total ? "badge good" : right * 2 >= total ? "badge" : "badge warn", "data-testid": "score" }, tr("checks.correct", { done: right, n: total }))),
      meter(total ? right / total : 0, right === total, tr("checks.score")),
      h("p", { class: "muted small" }, when(a.at), a.estimated_level ? [" · ", tr("checks.level", { level: a.estimated_level })] : null,
        up ? [" · ", tr("checks.improved", { n: up })] : null));
  })));
}

const DELETE_WORD = "DELETE"; // what the learner types to confirm: the same in every language, like a key on the keyboard

// MVP item 9: the learner deletes everything stored about them. Two steps (open, then type DELETE), because it cannot
// be undone. Afterwards the page keeps nothing of the learner: the tab forgets which learner it was acting for.
function dataCard() {
  const feedback = h("div");
  const confirm = h("input", { type: "text", id: "confirm-delete", autocomplete: "off", "data-testid": "confirm-delete" });
  const form = h("form", {
    hidden: true,
    on: {
      submit: async (e) => {
        e.preventDefault();
        if (confirm.value.trim().toUpperCase() !== DELETE_WORD) {
          feedback.replaceChildren(h("div", { class: "error", role: "alert", "data-testid": "error" }, tr("data.confirm_missing", { word: DELETE_WORD })));
          return;
        }
        const button = form.querySelector("button[type=submit]");
        button.disabled = true;
        try {
          await api("DELETE", L());
          renderDeleted();
        } catch (err) {
          const text = err.status === 409
            ? tr("data.busy") : null;
          feedback.replaceChildren(text ? h("div", { class: "error", role: "alert", "data-testid": "error" }, text) : errorBox(err));
          button.disabled = false;
        }
      },
    },
  }, h("p", {}, tr("data.warning")),
  feedback, h("label", { for: "confirm-delete", text: tr("data.confirm", { word: DELETE_WORD }) }), confirm, h("p", {}),
  h("div", { class: "row" },
    h("button", { type: "submit", class: "danger", "data-testid": "delete-data" }, tr("data.delete")),
    h("button", { type: "button", class: "secondary", on: { click: () => { form.hidden = true; open.hidden = false; open.focus(); } } }, tr("data.keep"))));
  const open = h("button", {
    type: "button", class: "secondary", "data-testid": "open-delete",
    on: { click: () => { form.hidden = false; open.hidden = true; confirm.focus(); } },
  }, tr("data.open"));
  return h("div", { class: "card danger", "data-testid": "your-data" },
    h("p", {}, rich("data.privacy", { link: h("a", { href: "privacy.html", "data-testid": "privacy-notice" }, tr("privacy.link")) })),
    open, form);
}

function renderDeleted() {
  store("sessionStorage", LEARNER_KEY, null);
  app.learnerId = null;
  app.profile = null;
  setShell(false);
  show(pageHeader(null, tr("data.deleted")), h("div", { class: "card", "data-testid": "deleted" },
    h("p", {}, tr("data.deleted_text")),
    h("button", { type: "button", on: { click: () => { location.hash = "#/"; location.reload(); } } }, tr("data.start_again"))));
}

// --- history: one timeline of sessions, lessons and checks ----------------------------------------------------------

const HISTORY_FILTERS = ["all", "session", "lesson", "check"];

async function renderHistory() {
  const show = painter();
  show(loading());
  let cycles, profile;
  try {
    [cycles, profile] = await Promise.all([get(`${L()}/learning-cycles`), get(L())]);
  } catch (err) {
    return show(pageHeader(null, tr("nav.history")), errorBox(err));
  }
  app.profile = profile;
  const entries = [
    ...cycles.map((c) => ({ kind: "session", at: c.created_at, cycle: c })),
    ...(profile.lessons || []).map((l) => ({ kind: "lesson", at: l.at, lesson: l })),
    ...(profile.assessments || []).filter((a) => a.evaluations.length).map((a) => ({ kind: "check", at: a.at, check: a })),
  ].sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
  const list = h("ol", { class: "timeline", "data-testid": "history" });
  const empty = h("div", { hidden: true });
  let filter = "all";
  const buttons = HISTORY_FILTERS.map((key) => h("button", {
    type: "button", class: key === filter ? null : "secondary", "aria-pressed": key === filter ? "true" : "false",
    "data-testid": `filter-${key}`, on: { click: () => { filter = key; paint(); } },
  }, label("history.filter", key)));
  const paint = () => {
    buttons.forEach((b, i) => {
      const on = HISTORY_FILTERS[i] === filter;
      b.className = on ? "" : "secondary";
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    const shown = entries.filter((e) => filter === "all" || e.kind === filter);
    list.replaceChildren(...groupByDay(shown).map(([day, items]) => h("li", { class: "timeline-day" },
      h("h2", { class: "day-label" }, day),
      h("ol", { class: "timeline-items" }, items.map(timelineItem)))));
    list.hidden = !shown.length;
    empty.hidden = shown.length > 0;
    if (shown.length) return empty.replaceChildren();
    empty.replaceChildren(emptyState(tr(`history.none.${filter}`), tr(`history.none_text.${filter}`), filter !== "all"
      ? h("button", { type: "button", class: "secondary", "data-testid": "clear-filter",
        on: { click: () => { filter = "all"; paint(); buttons[0].focus(); } } }, tr("history.show_all"))
      : h("a", { class: "button", href: "#/" }, tr("history.go_today")), "history-empty"));
  };
  paint();
  show(pageHeader(tr("history.eyebrow"), tr("nav.history"), tr("history.text")),
    entries.length ? h("div", { class: "segmented", role: "group", "aria-label": tr("history.show"), "data-testid": "history-filter" }, buttons) : null,
    list, empty);
}

function groupByDay(entries) {
  const groups = [];
  const todayKey = new Date().toDateString();
  const yesterdayKey = new Date(Date.now() - 86400000).toDateString();
  for (const e of entries) {
    const d = new Date(e.at);
    const key = d.toDateString();
    const text = key === todayKey ? tr("nav.today") : key === yesterdayKey ? tr("time.yesterday")
      : I18N.date(e.at, { weekday: "long", month: "long", day: "numeric", year: "numeric" });
    const last = groups[groups.length - 1];
    if (last && last[2] === key) last[1].push(e);
    else groups.push([text, [e], key]);
  }
  return groups.map(([text, items]) => [text, items]);
}

function timelineItem(e) {
  const time = h("time", { datetime: e.at, class: "muted small", title: fmtDate(e.at) },
    I18N.date(e.at, { hour: "numeric", minute: "2-digit" }));
  if (e.kind === "session") {
    const c = e.cycle;
    return h("li", { class: "timeline-item", "data-testid": "history-session", "data-kind": "session" },
      h("span", { class: "timeline-icon" }, icon("play")),
      h("div", { class: "timeline-body" },
        h("div", { class: "row spread" }, h("a", { href: `#/cycle/${encodeURIComponent(c.cycle_id)}` },
          c.action.objective_description || label("action", c.action.action)), cycleBadge(c.status)),
        h("span", { class: "muted small" }, label("action", c.action.action), " · ", time)));
  }
  if (e.kind === "lesson") {
    const l = e.lesson;
    return h("li", { class: "timeline-item", "data-testid": "history-lesson", "data-kind": "lesson" },
      h("span", { class: "timeline-icon" }, icon("book")),
      h("div", { class: "timeline-body" },
        h("div", { class: "row spread" }, h("strong", { text: l.title || l.topic || tr("step.LESSON") }),
          h("a", { class: "button secondary", href: `#/lesson/${encodeURIComponent(l.task_id)}`, "data-testid": "read-again" }, tr("history.read_again"))),
        h("span", { class: "muted small" }, tr("step.LESSON"), l.topic ? ` · ${l.topic}` : null, " · ", time)));
  }
  const a = e.check;
  const right = a.evaluations.filter((x) => x.correct).length;
  return h("li", { class: "timeline-item", "data-testid": "history-check", "data-kind": "check" },
    h("span", { class: "timeline-icon" }, icon("pencil")),
    h("div", { class: "timeline-body" },
      h("div", { class: "row spread" }, h("strong", {}, label("check", a.kind)),
        h("span", { class: right === a.evaluations.length ? "badge good" : "badge" }, tr("checks.correct", { done: right, n: a.evaluations.length }))),
      h("span", { class: "muted small" }, a.estimated_level ? [tr("lesson.level", { level: a.estimated_level }), " · "] : null, time)));
}

document.addEventListener("DOMContentLoaded", boot);
