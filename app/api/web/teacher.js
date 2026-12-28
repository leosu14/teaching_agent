/* Teaching Agent teacher dashboard (MVP item 7): a single page over the authenticated JSON API (same origin, no
dependencies), next to the student app and with the same rules: everything shown comes from the API, text is always set
with textContent, never parsed as HTML, and identity comes from the deployment (behind the auth gateway the browser's
session is enough; in local development a token is pasted and kept for this tab only, in sessionStorage).

The page reads learners' data: the class dashboard and UNCERTAIN grades (GET /classes/{id}/dashboard and
/uncertain-grades) and the learner routes a teacher may read (profile, progress, goals, curricula, cycle history). The
changes it sends are the teacher's own (creating a class, rotating its join code, the lesson-approval setting) and the
teacher reviews of Important item 2, all on class routes: approving or rejecting a lesson after previewing it, and
deciding an answer the grader could not (an override of an UNCERTAIN grade). Class assignments (Important item 3) are
the teacher's too: a goal or course topics with a deadline for the whole class, its deadline changed or the assignment
cancelled, and each learner's progress on it read.

Pages (design system v2, PR 2, issue #90). The Overview (`#/`, PR #83) is the landing page. Classes, Assignments,
Lessons and Review (`#/classes`, `#/assignments`, `#/lessons`, `#/review`) cover every class of the teacher: they make
the Overview's own per-class reads (at most four classes at a time) and act through the same class routes. Inside a
class each section is its own view under one class header: Learners (`#/class/{id}`), Assignments, Lessons, Review and
Settings (`#/class/{id}/{section}`); a learner and an assignment have their own pages below the class. */
"use strict";

const TOKEN_KEY = "ta.token";
const NOTE_KEY = "ta.note."; // + a lesson's task id: a rejection note typed but not sent, kept for this tab only
const SOURCE_LABELS = { api: "Assessment", teaching_session: "Practice session", evaluation: "Check" };
// A learning session's state as a teacher reads it: what the learner is doing, not what the system is doing.
const STATUS_LABELS = {
  RUNNING: "in a session", WAITING: "in a session", BLOCKED: "stopped mid-session",
  COMPLETED: "finished a session", FAILED: "session failed", CANCELLED: "ended a session",
};
const NOTE_MAX = 500; // a lesson decision's note (app/schemas/review.py NOTE_MAX)
const ERROR_MESSAGES = {
  401: "Your sign-in has expired. Reload the page to sign in again.",
  403: "This needs a teacher account.",
  404: "That could not be found, or it is not one of your classes.",
  422: "That was not accepted. Check what you entered and try again.",
};

// painted: the route whose view is on screen (a link to it then only brings its heading back into view); classNames
// and lessonsOn: what the pages already read, for the sidebar (it never asks the API for anything of its own); counts:
// the open lessons and answers across every class, as the last cross-class read found them (null once a change makes
// them stale); routes: how many routes this load has painted (the first one leaves focus where the browser put it).
const app = {
  me: null, view: 0, painted: null, classNames: {}, lessonsOn: {}, counts: null, joinCode: null, routes: 0,
  focusNewClass: false, roster: { sort: "name", attention: false },
  undecided: new Map(), // by lesson, kept across repaints: its decision in flight, last failure and rejection note
};

// A class's sections: `#/class/{id}/{section}`. The value is the id of the section's heading in its view.
const SECTIONS = { assignments: "assignments", lessons: "lessons", review: "review", settings: "settings" };
const isSection = (name) => typeof name === "string" && Object.hasOwn(SECTIONS, name);
// The pages over every class: `#/{page}`.
const ALL_PAGES = new Set(["classes", "assignments", "lessons", "review"]);
const DESKTOP = "(min-width: 1024px)"; // the sidebar is always shown from here up (app.css, "Teacher shell")

// --- small DOM helpers ---------------------------------------------------------------------------------------------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "on") for (const [ev, fn] of Object.entries(v)) el.addEventListener(ev, fn);
    else if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

// An icon from teacher.html's <template id="icons"> (inline SVG: no icon font or image under the CSP). Decorative.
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
  document.getElementById("main").replaceChildren(...nodes.flat(Infinity).filter(Boolean));
  window.scrollTo(0, 0);
}

// A repaint after a change (`again`) is for the view the change was made on: if the teacher has moved on to another
// route meanwhile (a slow POST, the Back button while a dialog was open), it paints nothing.
function onThisView(fn) {
  const gen = app.view;
  return (...args) => {
    if (gen === app.view) fn(...args);
  };
}

// A page paints through `painter()`: once the teacher has moved on (a newer route), a slow response paints nothing.
// It answers whether it painted.
function painter() {
  const gen = app.view;
  return (...nodes) => {
    if (gen !== app.view) return false;
    show(...nodes);
    return true;
  };
}

function busy(text) {
  return h("p", { class: "muted", "data-testid": "busy" }, h("span", { class: "spinner" }), text);
}

// Placeholder blocks while a page over every class loads (decorative: the busy line says what is happening).
function skeleton(blocks = 3) {
  return h("div", { class: "skeleton-page", "aria-hidden": "true" },
    h("span", { class: "skeleton title" }),
    h("div", { class: "skeleton-row" }, Array.from({ length: blocks }, () => h("span", { class: "skeleton block" }))));
}

function errorBox(err) {
  const status = err && err.status;
  const raw = err && err.body && (status === 409 || status === 422) ? err.body.detail : null;
  // the API's reason, when it gives one: a sentence, or the first validation message
  const detail = typeof raw === "string" ? raw
    : Array.isArray(raw) && raw[0] && typeof raw[0].msg === "string" ? raw[0].msg.replace(/^Value error, /, "") : null;
  const text = detail || ERROR_MESSAGES[status] || (status ? `Something went wrong (${status}).` : "The service could not be reached.");
  return h("div", { class: "error", role: "alert", "data-testid": "error" }, text);
}

function percent(x) {
  return `${Math.round((Number(x) || 0) * 100)}%`;
}

function meter(fraction, good) {
  const pct = Math.max(0, Math.min(100, Math.round((Number(fraction) || 0) * 100)));
  const bar = h("span");
  bar.style.width = `${pct}%`; // through the CSSOM: the page's CSP allows no inline style attribute
  return h("div", { class: good ? "meter good" : "meter", role: "img", "aria-label": `${pct}%` }, bar);
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : word.endsWith("s") ? "es" : "s"}`;
}

function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d) ? "" : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

const RTF = typeof Intl === "object" && Intl.RelativeTimeFormat ? new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }) : null;

// "2 hours ago", "in 3 days": faster to scan than a full date. The full date is the <time>'s tooltip.
function relative(iso) {
  const d = new Date(iso);
  if (!iso || isNaN(d)) return "";
  if (!RTF) return fmtDate(iso);
  const s = (d.getTime() - Date.now()) / 1000;
  const a = Math.abs(s);
  if (a < 45) return "just now";
  const [n, unit] = a < 3600 ? [s / 60, "minute"] : a < 86400 ? [s / 3600, "hour"] : a < 86400 * 30 ? [s / 86400, "day"]
    : a < 86400 * 365 ? [s / (86400 * 30), "month"] : [s / (86400 * 365), "year"];
  return RTF.format(Math.round(n), unit);
}

function when(iso, prefix = "") {
  if (!iso) return "";
  return h("time", { datetime: iso, title: fmtDate(iso) }, `${prefix}${relative(iso)}`);
}

function store(key, value) {
  try {
    if (value === undefined) return window.sessionStorage.getItem(key);
    if (value === null) window.sessionStorage.removeItem(key);
    else window.sessionStorage.setItem(key, value);
  } catch (_) { /* storage can be unavailable: the page still works for this load */ }
  return null;
}

function forgetNotes() {
  try {
    for (const key of Object.keys(window.sessionStorage)) if (key.startsWith(NOTE_KEY)) store(key, null);
  } catch (_) { /* no storage: nothing was kept */ }
}

function statusBadge(status) {
  if (!status) return h("span", { class: "muted small" }, "no sessions yet");
  const cls = status === "COMPLETED" ? "badge good" : status === "FAILED" ? "badge bad"
    : status === "BLOCKED" ? "badge warn" : status === "RUNNING" || status === "WAITING" ? "badge info" : "badge neutral";
  return h("span", { class: cls }, STATUS_LABELS[status] || status.toLowerCase().replace(/_/g, " "));
}

// A page's title row: an eyebrow, the title and a line under it, beside the page's actions.
function pageHeader(eyebrow, title, line, ...actions) {
  return h("div", { class: "page-header" },
    h("div", {}, eyebrow ? h("span", { class: "eyebrow" }, eyebrow) : null, h("h1", { text: title }),
      line ? h("p", { class: "small" }, line) : null),
    actions.filter(Boolean).length ? h("div", { class: "row page-actions" }, actions) : null);
}

// Where the page sits: links up to the class list (and the class), then the page itself.
function crumbs(links, current) {
  return h("nav", { class: "crumbs", "aria-label": "Breadcrumb", "data-testid": "crumbs" }, h("ol", {},
    links.map(([text, href]) => h("li", {}, h("a", { href }, text))),
    h("li", { "aria-current": "page" }, current)));
}

function emptyState(title, text, action, testid) {
  return h("div", { class: "empty-state", "data-testid": testid || null }, h("strong", {}, title), text ? h("p", {}, text) : null, action);
}

// A styled confirmation (no window.confirm or window.prompt): a modal <dialog> that traps focus, closes on Escape and
// gives focus back to the control that opened it. Resolves with { note } when confirmed, null when cancelled.
// `draft` ({ note, keep(text) }): what the note starts with, told of each change, however the dialog closes.
function confirmDialog({ title, text, confirm, danger = false, note = null, draft = null }) {
  return new Promise((resolve) => {
    const opener = document.activeElement;
    const field = note ? h("textarea", { id: "dialog-note", maxlength: NOTE_MAX, rows: 3, "data-testid": "dialog-note" }) : null;
    if (field && draft) {
      field.value = draft.note;
      field.addEventListener("input", () => draft.keep(field.value));
    }
    const dialog = h("dialog", { class: "dialog", "aria-labelledby": "dialog-title", "aria-describedby": "dialog-text", "data-testid": "dialog" });
    dialog.append(h("form", { method: "dialog" },
      h("h2", { id: "dialog-title", text: title }),
      h("p", { id: "dialog-text", text }),
      field ? [h("label", { for: "dialog-note", text: note }), field,
        h("span", { class: "hint" }, `Up to ${NOTE_MAX} characters.`)] : null,
      h("div", { class: "row dialog-actions" },
        h("button", { type: "button", class: "secondary", "data-testid": "dialog-cancel", on: { click: () => dialog.close("cancel") } }, "Cancel"),
        h("button", { type: "submit", value: "ok", class: danger ? "danger" : null, "data-testid": "dialog-confirm" }, confirm))));
    dialog.addEventListener("close", () => {
      const ok = dialog.returnValue === "ok";
      const typed = field ? field.value.trim() : null;
      dialog.remove();
      if (opener && opener.isConnected && typeof opener.focus === "function") opener.focus();
      resolve(ok ? { note: typed } : null);
    });
    document.body.append(dialog);
    dialog.showModal();
  });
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
  const token = store(TOKEN_KEY);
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
  if (method !== "GET") staleCounts(); // a change: the sidebar's counts are no longer known
  return { status: response.status, data };
}

const get = (path) => api("GET", path).then((r) => r.data);
// `whole`: the status too, for a create that answers 201 for a new thing and 200 for one that already existed
const post = (path, body, { whole } = {}) => api("POST", path, body).then((r) => (whole ? r : r.data));
const patch = (path, body) => api("PATCH", path, body).then((r) => r.data);
const enc = encodeURIComponent;

// --- start: who is this ----------------------------------------------------------------------------------------------

async function boot() {
  document.getElementById("sign-out").addEventListener("click", () => {
    store(TOKEN_KEY, null);
    forgetNotes();
    location.hash = "#/";
    location.reload();
  });
  for (const a of document.querySelectorAll("#nav a[data-icon]")) a.prepend(icon(a.dataset.icon) || "");
  wireShell();
  window.addEventListener("hashchange", () => route());
  let me;
  try {
    me = await api("GET", "/me", undefined, { allow: [401] });
  } catch (err) {
    return show(h("h1", { text: "Teaching Agent" }), errorBox(err));
  }
  if (me.status === 401) return renderSignIn(false);
  app.me = me.data;
  if (!(app.me.roles || []).includes("teacher")) return renderNotTeacher();
  document.getElementById("nav").hidden = false;
  document.getElementById("menu-toggle").hidden = false;
  route();
}

function renderSignIn(expired) {
  app.view += 1; // a page still loading (the Overview's classes) stops and paints nothing over the sign-in
  app.painted = null;
  // already on screen: a later 401 of a read still in flight must not clear what the teacher is typing
  if (expired && document.querySelector('[data-testid="sign-in"]')) return;
  setMenu(false);
  document.getElementById("nav").hidden = true;
  document.getElementById("menu-toggle").hidden = true;
  const input = h("input", { type: "password", id: "token", autocomplete: "off", "data-testid": "token" });
  const form = h("form", {
    on: {
      submit: (e) => {
        e.preventDefault();
        if (!input.value.trim()) return;
        store(TOKEN_KEY, input.value.trim());
        location.reload();
      },
    },
  }, h("label", { for: "token", text: "Development access token" }), input,
  h("p", { class: "muted small" }, "Kept for this browser tab only."),
  h("button", { type: "submit", "data-testid": "sign-in" }, "Sign in"));
  show(
    h("h1", { text: "Sign in" }),
    expired ? h("div", { class: "error", role: "alert" }, ERROR_MESSAGES[401]) : null,
    h("div", { class: "card" },
      h("p", {}, "This dashboard signs you in through your school's sign-in page. If you reached this screen there, reload the page."),
      h("p", { class: "muted small" }, "Running the app locally? Paste a token from the development token file."),
      form));
}

function renderNotTeacher() {
  show(h("h1", { text: "Not a teacher account" }), h("div", { class: "card", "data-testid": "not-teacher" },
    h("p", {}, "This dashboard is for teachers. Your account does not have the teacher role."),
    (app.me.learner_ids || []).length ? h("p", {}, h("a", { href: "/app/" }, "Go to the student app")) : null));
}

// --- the shell: sidebar, menu, skip link ----------------------------------------------------------------------------

// On a desktop the sidebar is always there; narrower, the header's Menu button opens it as a panel above the page.
function setMenu(open, focusToggle) {
  const toggle = document.getElementById("menu-toggle");
  document.getElementById("nav").classList.toggle("open", open);
  toggle.setAttribute("aria-expanded", open ? "true" : "false");
  if (focusToggle) toggle.focus();
}

function menuOpen() {
  return document.getElementById("nav").classList.contains("open");
}

function routeKey() {
  return decodeURIComponent(location.hash.replace(/^#\/?/, ""));
}

function wireShell() {
  const nav = document.getElementById("nav");
  document.getElementById("menu-toggle").addEventListener("click", () => setMenu(!menuOpen()));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && menuOpen() && !document.querySelector("dialog[open]")) setMenu(false, !window.matchMedia(DESKTOP).matches);
  });
  // Focus landing anywhere outside the open menu and its button (Tab past its last link, back past the button, a
  // click in the page and then Tab, a screen reader moving on) closes it: the panel stays pinned under the header
  // and would otherwise cover the control that has focus.
  const toggle = document.getElementById("menu-toggle");
  document.addEventListener("focusin", (e) => {
    if (menuOpen() && !nav.contains(e.target) && e.target !== toggle) setMenu(false);
  });
  // A link in the open menu closes it; focus goes to the page, not to the link that is no longer shown.
  nav.addEventListener("click", (e) => {
    if (!e.target.closest("a") || !menuOpen()) return;
    setMenu(false);
    if (!window.matchMedia(DESKTOP).matches) document.getElementById("main").focus({ preventScroll: true });
  });
  // A link to where the teacher already is changes no hash, so no route: on the painted view it still brings the
  // view's heading back into view (the sidebar's links, the "N to review" badge), after the teacher scrolled away.
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest('a[href^="#/"]');
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (app.painted === null || decodeURIComponent(a.hash) !== decodeURIComponent(location.hash)) return;
    e.preventDefault();
    route();
  });
  // The skip link moves focus without touching the hash: the hash is the page's route.
  document.getElementById("skip-link").addEventListener("click", (e) => {
    e.preventDefault();
    document.getElementById("main").focus();
  });
}

function navLink(href, text, testid, current, iconName) {
  return h("li", {}, h("a", {
    href, "data-testid": testid, class: current ? "active" : null, "aria-current": current || null,
  }, icon(iconName), h("span", { class: "nav-text" }, text)));
}

function mark(a, current) {
  a.classList.toggle("active", Boolean(current));
  if (current) a.setAttribute("aria-current", current);
  else a.removeAttribute("aria-current");
}

// The open lessons and answers across every class, beside their links: known after a read of every class (the
// Overview, Lessons, Review...), hidden again once a change makes them stale.
function setCounts(counts) {
  app.counts = counts;
  for (const key of ["lessons", "review"]) {
    const badge = document.querySelector(`#nav [data-count="${key}"]`);
    if (!badge) continue;
    const n = counts ? counts[key] : 0;
    badge.hidden = !n;
    badge.firstChild.textContent = n ? String(n) : "";
  }
}

function staleCounts() {
  if (app.counts) setCounts(null);
}

// The sidebar follows the route: the page over every class that is open; inside a class (a section, a learner, an
// assignment) "Classes" as its parent and the class's own links, the one for where the teacher is marked
// `aria-current` ("page" for that view, "true" for its parent).
function renderNav({ page, classId, sub, section }) {
  const inClass = page === "class" && Boolean(classId);
  const top = !page ? "overview" : inClass ? "classes" : ALL_PAGES.has(page) ? page : "overview";
  for (const a of document.querySelectorAll("#nav a[data-nav]")) {
    mark(a, a.dataset.nav === top ? (inClass ? "true" : "page") : null);
  }
  const group = document.getElementById("nav-class");
  if (!inClass) {
    group.hidden = true;
    group.replaceChildren();
    return;
  }
  const base = `#/class/${enc(classId)}`;
  const at = (key) => (section === key ? "page" : null);
  const name = app.classNames[classId];
  group.replaceChildren(
    h("p", { class: "side-title", id: "nav-class-title", "data-testid": "nav-class-name" }, name || "This class"),
    h("ul", { class: "side-list", "aria-labelledby": "nav-class-title" },
      navLink(base, "Learners", "nav-roster", !sub && !section ? "page" : sub === "learner" ? "true" : null, "learners"),
      navLink(`${base}/assignments`, "Assignments", "nav-assignments", at("assignments") || (sub === "assignment" ? "true" : null), "assignments"),
      app.lessonsOn[classId] ? navLink(`${base}/lessons`, "Lessons", "nav-lessons", at("lessons"), "lessons") : null,
      navLink(`${base}/review`, "Review", "nav-review", at("review"), "review"),
      navLink(`${base}/settings`, "Settings", "nav-settings", at("settings"), "settings")));
  group.hidden = false;
}

// Move focus to a view's heading (a section's, or the page's h1), and bring it into view if it is not.
function focusHeading(id) {
  const target = (id && document.getElementById(id)) || document.querySelector("main h1");
  if (!target) return;
  target.setAttribute("tabindex", "-1");
  if (!id) window.scrollTo(0, 0);
  target.focus({ preventScroll: true });
  const r = target.getBoundingClientRect();
  if (r.top < 0 || r.bottom > window.innerHeight) target.scrollIntoView({ block: "start" });
}

// --- routing -------------------------------------------------------------------------------------------------------

// `#/class/{id}/{sub}/{item}`; a section is `#/class/{id}/{section}` with nothing after it, except that
// `#/class/{id}/assignments/new` is the Assignments section with its form open (`compose`); `#/{page}` a page over
// every class
function parseHash() {
  const [page, classId, sub, item] = (location.hash.replace(/^#\/?/, "") || "").split("/").map(decodeURIComponent);
  const compose = page === "class" && Boolean(classId) && sub === "assignments" && item === "new";
  const section = page === "class" && classId && isSection(sub) && (item === undefined || compose) ? sub : null;
  return { page, classId, sub: section ? undefined : sub, item, section, compose };
}

function route() {
  if (!app.me) return;
  const r = parseHash();
  const { page, classId, sub, item, section, compose } = r;
  setMenu(false);
  renderNav(r);
  // the view is already painted (a link to where the teacher is): only bring its heading back
  if (app.painted !== null && app.painted === routeKey()) {
    return focusHeading(section ? SECTIONS[section] : null);
  }
  // a decision asked for on the view being left (the Back button under an open dialog) is not taken on the next one
  const asking = document.querySelector("dialog[open]");
  if (asking) asking.close("cancel");
  app.view += 1;
  app.painted = null;
  app.routes += 1;
  // focus: "any" moves focus to the view's heading (the teacher navigated here); "section" only to a section's
  // heading (the page's first load: a deep link to a section); a repaint after a change leaves it where it is
  const opts = { focus: app.routes > 1 ? "any" : "section" };
  if (page === "class" && classId && sub === "learner" && item) return renderLearner(classId, item, opts);
  if (page === "class" && classId && sub === "assignment" && item) return renderAssignment(classId, item, opts);
  if (page === "class" && classId) return renderClass(classId, { ...opts, section, compose });
  if (page === "classes") return renderClasses(opts);
  if (page === "assignments") return renderAllAssignments(opts);
  if (page === "lessons") return renderAllLessons(opts);
  if (page === "review") return renderAllReview(opts);
  return renderOverview(opts);
}

// After a route's view painted: remember it, refresh the sidebar (a class's name and lessons link are known now) and
// move focus to the view's heading when the teacher navigated here (not on the page's first load).
function painted(opts = {}, headingId = null) {
  app.painted = routeKey();
  renderNav(parseHash());
  if (opts.focus === "any" || (opts.focus === "section" && headingId)) focusHeading(headingId);
}

// --- reads of every class (the Overview and the pages over every class) ---------------------------------------------

const OVERVIEW_PARALLEL = 4; // classes read at the same time
const DUE_SOON_DAYS = 7;
const RECENT_LEARNERS = 8;
const LEARNING_NOW = new Set(["RUNNING", "WAITING"]);

// `fn` over `items`, at most `limit` at a time, in order; it stops starting new ones once `stop()` says so.
async function mapLimit(items, limit, fn, stop) {
  const out = new Array(items.length);
  let next = 0;
  const worker = async () => {
    while (next < items.length && !stop()) {
      const k = next++;
      out[k] = await fn(items[k]);
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
  return out;
}

// One class's reads (the class page's own GETs); a failure is this class's alone. The open UNCERTAIN grades and the
// pending lessons are read as lists, not only counted, so that a learner in two of the teacher's classes counts once
// in the totals (one answer, one decision, wherever it is made).
async function overviewOf(c, settled) {
  const id = enc(c.class_id);
  try {
    const [board, pending, assignments, uncertain] = await Promise.all([
      get(`/classes/${id}/dashboard`), get(`/classes/${id}/lessons?status=PENDING`), get(`/classes/${id}/assignments`),
      get(`/classes/${id}/uncertain-grades${settled ? "?include_resolved=true" : ""}`)]);
    return { c, board, pending, assignments, uncertain };
  } catch (err) {
    return { c, error: err };
  }
}

// An assignment that still needs the teacher's eye: open, someone on the roster has not completed it, and past due or
// due soon. With nobody on the roster there is no one to chase.
function assignmentAttention(a, now) {
  const t = a.totals || {};
  if (a.status === "CANCELLED" || !t.learners || t.completed + (t.cancelled || 0) >= t.learners) return null;
  if (a.overdue) return "overdue";
  const due = new Date(a.due_at).getTime();
  return due > now && due - now <= DUE_SOON_DAYS * 86400000 ? "soon" : null;
}

// One loaded class's own counts: what Needs attention, the quick actions and the totals read.
function withCounts(r, now) {
  if (r.error) return r;
  const attention = r.assignments.map((a) => assignmentAttention(a, now));
  return { ...r, lessons: r.pending.length, review: r.uncertain.filter((u) => !u.resolved).length,
    overdue: attention.filter((x) => x === "overdue").length, soon: attention.filter((x) => x === "soon").length };
}

function overviewSummary(classes, loaded) {
  const learners = new Set();
  for (const c of classes) for (const m of c.learners) learners.add(m.learner_id);
  const lessons = new Set(), answers = new Set(), mastery = new Map();
  const t = { classes: classes.length, learners: learners.size, overdue: 0, soon: 0 };
  for (const r of loaded) {
    if (r.error) continue;
    for (const l of r.pending) lessons.add(l.task_id);
    for (const u of r.uncertain) if (!u.resolved) answers.add(u.attempt_id);
    for (const o of r.board.learners) mastery.set(o.learner_id, Number(o.average_mastery) || 0);
    t.overdue += r.overdue;
    t.soon += r.soon;
  }
  const avg = mastery.size ? [...mastery.values()].reduce((s, x) => s + x, 0) / mastery.size : null;
  return { ...t, lessons: lessons.size, review: answers.size, mastery: avg };
}

// Every class of the teacher and its reads, at most four classes at a time. Answers null when the page should paint
// nothing (the sign-in is on screen, or the teacher moved on); throws when the class list itself cannot be read.
async function readEveryClass(gen, settled) {
  const classes = await get("/classes");
  for (const c of classes) {
    app.classNames[c.class_id] = c.name;
    if (c.lesson_approval) app.lessonsOn[c.class_id] = true;
  }
  const now = Date.now();
  const loaded = (await mapLimit(classes, OVERVIEW_PARALLEL, (c) => overviewOf(c, settled), () => gen !== app.view))
    .map((r) => withCounts(r, now));
  if (gen !== app.view) return null;
  if (loaded.some((r) => r.error && r.error.status === 401)) return null; // the sign-in is on screen
  for (const r of loaded) if (!r.error) app.lessonsOn[r.c.class_id] = Boolean(r.c.lesson_approval || r.pending.length);
  const totals = overviewSummary(classes, loaded);
  if (!settled) setCounts({ lessons: totals.lessons, review: totals.review });
  return { classes, loaded, totals, failed: loaded.filter((r) => r.error) };
}

function partialNote(failed, testid) {
  if (!failed.length) return null;
  return h("p", { class: "notice small", role: "status", "data-testid": testid },
    `${plural(failed.length, "class")} could not be loaded and ${failed.length === 1 ? "is" : "are"} left out: `,
    failed.map((r, i) => [i ? ", " : "", h("a", { href: `#/class/${enc(r.c.class_id)}` }, r.c.name)]), ".");
}

// --- the Overview (#/): what needs the teacher first, then every class at a glance ---------------------------------

function tile(testid, value, label, note, href, iconName) {
  const body = [
    iconName ? h("span", { class: "tile-icon" }, icon(iconName)) : null,
    h("span", { class: "tile-value", "data-testid": "tile-value" }, String(value)),
    h("span", { class: "tile-label" }, label),
    note ? h("span", { class: "tile-note muted" }, note) : null];
  return h("li", { class: href ? "tile action" : "tile", "data-testid": testid },
    href ? h("a", { href, class: "tile-link" }, body) : body);
}

function overviewTiles(t, failed) {
  const due = t.overdue + t.soon;
  return h("section", { "aria-labelledby": "glance" },
    h("h2", { id: "glance", class: "visually-hidden", text: "At a glance" }),
    h("ul", { class: "tiles primary", "data-testid": "tiles" },
      tile("tile-lessons", t.lessons, t.lessons === 1 ? "lesson to approve" : "lessons to approve", null, "#/lessons", "lessons"),
      tile("tile-review", t.review, t.review === 1 ? "answer to review" : "answers to review", null, "#/review", "review"),
      tile("tile-assignments", due, `${due === 1 ? "assignment" : "assignments"} overdue or due soon`,
        `${t.overdue} overdue · ${t.soon} due in ${DUE_SOON_DAYS} days`, "#/assignments", "clock")),
    h("ul", { class: "tiles secondary", "data-testid": "tiles-secondary" },
      tile("tile-classes", t.classes, t.classes === 1 ? "class" : "classes"),
      tile("tile-learners", t.learners, t.learners === 1 ? "learner" : "learners", "each counted once"),
      tile("tile-mastery", t.mastery === null ? "–" : percent(t.mastery), "average mastery", t.mastery === null ? "no learners yet" : null)),
    failed ? h("p", { class: "muted small", role: "status", "data-testid": "tiles-partial" },
      `The lesson, answer and assignment counts leave out ${plural(failed, "class")} that could not be loaded.`) : null);
}

// The link's name is its visible text and the class's name (WCAG 2.5.3: the name starts with what is shown).
function attentionLink(href, text, className, testid, iconName) {
  return h("li", {}, h("a", { href, class: "badge warn", "aria-label": `${text} in ${className}`, "data-testid": testid },
    icon(iconName), text));
}

function needsAttention(loaded) {
  const rows = loaded.filter((r) => !r.error && (r.lessons || r.review || r.overdue || r.soon))
    .sort((a, b) => (b.lessons + b.review + b.overdue + b.soon) - (a.lessons + a.review + a.overdue + a.soon)
      || a.c.name.localeCompare(b.c.name));
  const heading = h("h2", { id: "attention", text: "Needs attention" });
  if (!rows.length) {
    return [heading, h("div", { class: "card", "data-testid": "attention-empty" },
      h("p", {}, h("span", { class: "badge good" }, "All caught up"), " No lessons to approve, answers to review or assignments due soon.")) ];
  }
  return [heading, h("div", { class: "card", "data-testid": "attention" }, h("ul", { class: "attention-list" }, rows.map((r) => {
    const base = `#/class/${enc(r.c.class_id)}`;
    const name = r.c.name;
    const parts = [];
    if (r.lessons) parts.push(attentionLink(`${base}/lessons`, `${plural(r.lessons, "lesson")} to approve`, name, "attention-lessons", "lessons"));
    if (r.review) parts.push(attentionLink(`${base}/review`, `${plural(r.review, "answer")} to review`, name, "attention-review", "review"));
    if (r.overdue || r.soon) {
      const text = [r.overdue ? `${r.overdue} overdue` : null, r.soon ? `${r.soon} due soon` : null].filter(Boolean).join(", ");
      parts.push(attentionLink(`${base}/assignments`, `Assignments: ${text}`, name, "attention-assignments", r.overdue ? "alert" : "clock"));
    }
    return h("li", { class: "attention-row", "data-testid": "attention-row", "data-class": r.c.class_id },
      h("a", { href: base, class: "attention-class" }, name),
      h("ul", { class: "attention-items" }, parts));
  })))];
}

function classCard(r) {
  const base = `#/class/${enc(r.c.class_id)}`;
  const title = h("h3", {}, h("a", { href: base, "data-testid": "class-card-link" }, r.c.name));
  if (r.error) {
    return h("li", { class: "card class-card", "data-testid": "class-card", "data-class": r.c.class_id },
      title, h("div", { class: "error", "data-testid": "class-card-error" },
        "This class could not be loaded. Open it to try again."));
  }
  const learners = r.board.learners;
  if (!learners.length) {
    return h("li", { class: "card class-card", "data-testid": "class-card", "data-class": r.c.class_id },
      title, h("p", { class: "muted small", "data-testid": "class-card-empty" },
        "No learners yet. Share the class's join code: they enter it in the student app. Lost the code? Make a new one in ",
        h("a", { href: `${base}/settings` }, "the class's settings"), "."));
  }
  const avg = learners.reduce((s, o) => s + (Number(o.average_mastery) || 0), 0) / learners.length;
  const now = learners.filter((o) => LEARNING_NOW.has(o.current_cycle_status)).length;
  const stuck = learners.filter((o) => o.current_cycle_status === "BLOCKED").length;
  const weak = learners.filter((o) => o.weak > 0).length;
  const open = (r.lessons || 0) + (r.review || 0);
  return h("li", { class: "card class-card", "data-testid": "class-card", "data-class": r.c.class_id },
    h("div", { class: "row spread class-card-head" }, title,
      open ? h("a", { href: `${base}/${r.lessons ? "lessons" : "review"}`, class: "badge warn", "aria-label": `${plural(open, "open item")} in ${r.c.name}` },
        plural(open, "open item")) : h("span", { class: "badge good" }, "up to date")),
    h("p", { class: "small" }, plural(learners.length, "learner")),
    h("div", { class: "row spread small" }, h("span", {}, "Average mastery"), h("span", { "data-testid": "class-card-mastery" }, percent(avg))),
    meter(avg),
    h("p", { class: "muted small" }, [`${now} learning now`, stuck ? `${stuck} stopped` : null,
      weak ? `${weak} with concepts that need work` : null].filter(Boolean).join(" · ")));
}

function classTable(classes) {
  const rows = classes.map((c) => h("tr", { "data-testid": "class-row" },
    h("td", { "data-label": "Class" }, h("a", { href: `#/class/${enc(c.class_id)}` }, c.name)),
    h("td", { class: "small muted", "data-label": "Learners" }, plural(c.learners.length, "learner")),
    h("td", { class: "small muted", "data-label": "Created" }, fmtDate(c.created_at)),
    h("td", { class: "small", "data-label": "Lesson approval" }, c.lesson_approval
      ? h("span", { class: "badge info" }, "on") : h("span", { class: "badge neutral" }, "off"))));
  return h("div", { class: "card", "data-testid": "classes" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, "Every class, with its learners, the date it was made and its lesson approval"),
    h("thead", {}, h("tr", {}, ["Class", "Learners", "Created", "Lesson approval"].map((t) => h("th", { class: "small", scope: "col" }, t)))),
    h("tbody", {}, rows))));
}

function recentLearners(loaded) {
  const latest = new Map();
  for (const r of loaded) {
    if (r.error) continue;
    for (const o of r.board.learners) {
      if (!o.last_active_at) continue;
      const seen = latest.get(o.learner_id);
      if (!seen || new Date(o.last_active_at) > new Date(seen.o.last_active_at)) latest.set(o.learner_id, { o, c: r.c });
    }
  }
  const items = [...latest.values()].sort((a, b) => new Date(b.o.last_active_at) - new Date(a.o.last_active_at))
    .slice(0, RECENT_LEARNERS);
  const heading = h("h2", { id: "recent", text: "Recently active learners" });
  if (!items.length) {
    return [heading, h("div", { class: "card", "data-testid": "recent-empty" },
      h("p", { class: "muted" }, "No learning activity yet. Learners show here once they join one of your classes."))];
  }
  return [heading, h("div", { class: "card", "data-testid": "recent" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, "Learners by their latest activity, newest first"),
    h("thead", {}, h("tr", {}, ["Learner", "Class", "Now", "Last active"].map((t) => h("th", { class: "small", scope: "col" }, t)))),
    h("tbody", {}, items.map(({ o, c }) => h("tr", { "data-testid": "recent-learner", "data-learner": o.learner_id },
      h("td", { "data-label": "Learner" }, h("a", { href: `#/class/${enc(c.class_id)}/learner/${enc(o.learner_id)}` }, o.display_name)),
      h("td", { class: "small", "data-label": "Class" }, c.name),
      h("td", { "data-label": "Now" }, statusBadge(o.current_cycle_status || o.last_cycle_status)),
      h("td", { class: "small muted", "data-label": "Last active" }, when(o.last_active_at))))))))];
}

// The quick actions: the class with the most waiting, when there is one, and a new class (on the Classes page).
function quickActions(loaded) {
  const newClass = h("button", {
    type: "button", class: "secondary", "data-testid": "quick-new-class",
    on: {
      click: () => {
        app.focusNewClass = true;
        location.hash = "#/classes";
      },
    },
  }, "New class");
  const busiest = loaded.filter((r) => !r.error && (r.lessons || r.review))
    .sort((a, b) => (b.lessons + b.review) - (a.lessons + a.review))[0];
  const go = busiest ? h("a", {
    class: "button", "data-testid": "quick-busiest",
    href: `#/class/${enc(busiest.c.class_id)}/${busiest.lessons ? "lessons" : "review"}`,
  }, busiest.lessons ? `Approve lessons in ${busiest.c.name}` : `Review answers in ${busiest.c.name}`) : null;
  return h("div", { class: "row quick-actions", role: "group", "aria-label": "Quick actions", "data-testid": "quick-actions" }, go, newClass);
}

function welcome() {
  return h("div", { class: "card highlight", "data-testid": "classes" },
    h("h2", { id: "classes", text: "Your classes" }),
    h("p", {}, "No classes yet. Create one below and share its join code with your learners."),
    h("ol", { class: "welcome-steps", "data-testid": "welcome-steps" },
      h("li", {}, "Create a class and copy its join code (it is shown once)."),
      h("li", {}, "Learners enter the code in the student app to join."),
      h("li", {}, "Assign course topics with a due date, and review what the grader could not decide.")));
}

async function renderOverview(opts) {
  const show = painter();
  const gen = app.view;
  show(busy("Loading…"), skeleton(3));
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return; // the sign-in is on screen
    return show(h("h1", { text: "Overview" }), errorBox(err));
  }
  if (!all) return;
  if (!all.classes.length) {
    if (show(pageHeader(null, "Overview"), welcome(), newClassForm())) painted(opts);
    return;
  }
  const { loaded, totals, failed } = all;
  if (!show(
    pageHeader("Your teaching today", "Overview", null, quickActions(loaded)),
    overviewTiles(totals, failed.length),
    needsAttention(loaded),
    recentLearners(loaded),
    h("div", { class: "row spread" }, h("h2", { id: "classes", text: "Your classes" }), h("a", { href: "#/classes" }, "All classes")),
    h("ul", { class: "class-cards", "data-testid": "class-cards" }, loaded.map(classCard)))) return;
  painted(opts);
}

// --- Classes (#/classes): every class, and a new one ---------------------------------------------------------------

function newClassForm() {
  const name = h("input", { type: "text", id: "class-name", maxlength: 200, required: true, "data-testid": "class-name" });
  const feedback = h("div");
  const form = h("form", {
    on: {
      submit: async (e) => {
        e.preventDefault();
        const button = form.querySelector("button");
        if (!name.value.trim()) return;
        button.disabled = true;
        try {
          const made = await post("/classes", { name: name.value.trim() });
          app.joinCode = made; // shown once on the class page: the code is not stored in a readable form
          location.hash = `#/class/${enc(made.class_id)}`;
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
          button.disabled = false;
        }
      },
    },
  }, feedback, h("label", { for: "class-name", text: "Class name" }), name,
  h("span", { class: "hint" }, "Learners see this name when they join."),
  h("p", {}),
  h("button", { type: "submit", "data-testid": "create-class" }, "Create class"));
  return h("div", { class: "card", "data-testid": "new-class" }, h("h2", { text: "New class" }), form);
}

async function renderClasses(opts) {
  const show = painter();
  const gen = app.view;
  show(busy("Loading your classes…"), skeleton(3));
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: "Classes" }), errorBox(err));
  }
  if (!all) return;
  const toForm = () => {
    const input = document.getElementById("class-name");
    input.scrollIntoView({ block: "center" });
    input.focus({ preventScroll: true });
  };
  const header = pageHeader("All classes", "Classes", all.classes.length ? `${plural(all.classes.length, "class")} · ${plural(all.totals.learners, "learner")}` : null,
    all.classes.length ? h("button", { type: "button", class: "secondary", "data-testid": "classes-new", on: { click: toForm } }, "New class") : null);
  const ok = all.classes.length
    ? show(header, h("ul", { class: "class-cards", "data-testid": "class-cards" }, all.loaded.map(classCard)),
      h("h2", { text: "Class list" }), classTable(all.classes), newClassForm())
    : show(header, welcome(), newClassForm());
  if (!ok) return;
  painted(opts);
  if (app.focusNewClass) {
    app.focusNewClass = false;
    toForm();
  }
}

// --- Assignments (#/assignments): every class's assignments ---------------------------------------------------------

async function renderAllAssignments(opts) {
  const show = painter();
  const gen = app.view;
  show(busy("Loading assignments…"), skeleton(2));
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: "Assignments" }), errorBox(err));
  }
  if (!all) return;
  const groups = all.loaded.filter((r) => !r.error);
  const count = groups.reduce((n, r) => n + r.assignments.length, 0);
  const header = pageHeader("All classes", "Assignments",
    `${plural(count, "assignment")} · ${all.totals.overdue} overdue · ${all.totals.soon} due in ${DUE_SOON_DAYS} days`);
  const body = !all.classes.length
    ? emptyState("No classes yet", "Create a class first, then assign it course topics with a due date.", h("a", { class: "button", href: "#/classes" }, "Go to Classes"))
    : groups.map((r) => h("section", { class: "group", "aria-labelledby": `group-${r.c.class_id}`, "data-testid": "assignment-group", "data-class": r.c.class_id },
      h("div", { class: "row spread" }, h("h2", { id: `group-${r.c.class_id}` }, r.c.name),
        h("a", { href: `#/class/${enc(r.c.class_id)}/assignments/new`, "aria-label": `New assignment in ${r.c.name}` }, "New assignment")),
      assignmentList(r.c.class_id, r.assignments)));
  if (show(header, partialNote(all.failed, "assignments-partial"), body)) painted(opts);
}

// --- Lessons (#/lessons): every class's lessons waiting for approval, and the decided ones --------------------------

async function decidedLessons(classId) {
  const [approved, rejected] = await Promise.all([
    get(`/classes/${enc(classId)}/lessons?status=APPROVED`), get(`/classes/${enc(classId)}/lessons?status=REJECTED`)]);
  return approved.concat(rejected).sort((a, b) => new Date(b.decided_at || 0) - new Date(a.decided_at || 0));
}

// Waiting / Decided: two buttons that switch the list (aria-pressed says which one is shown).
function lessonFilter(decided, pendingCount, choose) {
  const button = (on, text, testid) => h("button", {
    type: "button", class: on ? "sm" : "secondary sm", "aria-pressed": on ? "true" : "false", "data-testid": testid,
    on: { click: () => { if (!on) choose(!decided); } },
  }, text);
  return h("div", { class: "row segmented", role: "group", "aria-label": "Which lessons" },
    button(!decided, pendingCount === null ? "Waiting" : `Waiting (${pendingCount})`, "lessons-pending"),
    button(decided, "Decided", "lessons-decided"));
}

async function renderAllLessons(opts) {
  const show = painter();
  const gen = app.view;
  const decided = Boolean(opts.decided);
  show(busy("Loading lessons…"), skeleton(2));
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: "Lessons" }), errorBox(err));
  }
  if (!all) return;
  const again = onThisView((more) => renderAllLessons({ ...opts, focus: null, ...more }));
  const ok = all.loaded.filter((r) => !r.error);
  const approvalOn = ok.filter((r) => r.c.lesson_approval || r.pending.length);
  // a class that could not be read may hold lessons: with none found elsewhere, neither "0" nor "off" is known
  const unknown = Boolean(all.failed.length) && !all.totals.lessons;
  const filter = lessonFilter(decided, unknown ? null : all.totals.lessons, (d) => again({ decided: d }));
  const header = pageHeader("All classes", "Lessons", "Lessons for learners in classes where you approve lessons before learners see them.", filter);
  let body;
  if (unknown && !decided) {
    body = emptyState("Waiting lessons could not be checked", ok.length
      ? "No lesson is waiting in the classes that loaded. Reload the page to check the others."
      : "Reload the page to try again.", null, "lessons-unknown");
  } else if (!approvalOn.length && !decided) {
    body = emptyState("Lesson approval is off", "No class holds lessons for you. Turn approval on in a class's Settings to preview each new lesson before its learner sees it.",
      ok.length ? h("a", { class: "button secondary", href: `#/class/${enc(ok[0].c.class_id)}/settings` }, `Settings of ${ok[0].c.name}`) : null, "lessons-off");
  } else if (decided) {
    const lists = await mapLimit(ok, OVERVIEW_PARALLEL, (r) => decidedLessons(r.c.class_id).then((items) => ({ r, items }), (error) => ({ r, error })),
      () => gen !== app.view);
    if (gen !== app.view) return;
    body = decidedList(lists.filter((x) => x && (x.error || x.items.length)).map((x) => ({ classId: x.r.c.class_id, name: x.r.c.name, items: x.items || [], error: x.error })));
  } else {
    body = lessonQueue(approvalOn.filter((r) => r.pending.length).map((r) => ({ classId: r.c.class_id, name: r.c.name, items: r.pending })), () => again({}));
  }
  if (show(header, partialNote(all.failed, "lessons-partial"), body)) painted(opts);
}

// --- Review (#/review): every class's answers the grader could not decide -------------------------------------------

async function renderAllReview(opts) {
  const show = painter();
  const gen = app.view;
  const settled = Boolean(opts.settled);
  show(busy("Loading answers…"), skeleton(2));
  let all;
  try {
    all = await readEveryClass(gen, settled);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: "Review" }), errorBox(err));
  }
  if (!all) return;
  const again = onThisView((more) => renderAllReview({ ...opts, focus: null, ...more }));
  // a learner in two classes: their answer is listed once, under the first class, with where else it shows
  const where = new Map();
  for (const r of all.loaded) if (!r.error) for (const u of r.uncertain) where.set(u.attempt_id, [...(where.get(u.attempt_id) || []), r.c.name]);
  const seen = new Set();
  const groups = all.loaded.filter((r) => !r.error).map((r) => {
    const items = r.uncertain.filter((u) => !seen.has(u.attempt_id));
    items.forEach((u) => seen.add(u.attempt_id));
    return { r, items };
  }).filter((g) => g.items.length);
  const header = pageHeader("All classes", "Review", `${plural(all.totals.review, "answer")} to review`, settledToggle(settled, (s) => again({ settled: s })));
  const body = groups.length ? groups.map(({ r, items }) => h("section", { class: "group", "aria-labelledby": `group-${r.c.class_id}`, "data-testid": "review-group", "data-class": r.c.class_id },
    h("div", { class: "row spread" }, h("h2", { id: `group-${r.c.class_id}` }, r.c.name), h("a", { href: `#/class/${enc(r.c.class_id)}/review` }, "Open in the class")),
    uncertainList(items, settled, true, r.c.class_id, () => again({}), (u) => (where.get(u.attempt_id) || []).filter((n) => n !== r.c.name))))
    : uncertainList([], settled, true, null, null);
  if (show(header, reviewIntro(), partialNote(all.failed, "review-partial"), body)) painted(opts);
}

function reviewIntro() {
  return h("p", { class: "muted small intro" },
    "The grader could not decide these answers, so they did not count for or against the learner. Learners may answer again; " +
    "a later graded answer settles one.");
}

function settledToggle(settled, change) {
  return h("label", { class: "choice small" },
    h("input", { type: "checkbox", checked: settled, "data-testid": "show-settled", on: { change: (e) => change(e.target.checked) } }),
    "Also show answers a later attempt settled");
}

// --- one class: a header over its section views --------------------------------------------------------------------

// The class's name and lesson setting, for the sidebar and the breadcrumb of a learner's or an assignment's page
// opened directly. A failure here is not the page's: it only leaves the name unknown.
async function knowClass(classId) {
  if (app.classNames[classId]) return;
  try {
    const info = await get(`/classes/${enc(classId)}`);
    app.classNames[classId] = info.name;
    if (info.lesson_approval) app.lessonsOn[classId] = true;
  } catch (err) {
    if (err.status === 401) throw err;
  }
}

async function loadClass(classId, settled) {
  const id = enc(classId);
  const [board, uncertain, info, pending, assignments] = await Promise.all([
    get(`/classes/${id}/dashboard`),
    get(`/classes/${id}/uncertain-grades${settled ? "?include_resolved=true" : ""}`),
    get(`/classes/${id}`),
    get(`/classes/${id}/lessons?status=PENDING`),
    get(`/classes/${id}/assignments`)]);
  app.classNames[classId] = board.name;
  app.lessonsOn[classId] = Boolean(info.lesson_approval || pending.length);
  return { classId, board, uncertain, info, pending, assignments };
}

function kpi(label, value, extra, testid) {
  return h("li", { class: "kpi", "data-testid": testid || null },
    h("span", { class: "kpi-label" }, label), h("span", { class: "kpi-value" }, value), extra || null);
}

function classHeader(d, section) {
  const { classId, board, pending, assignments } = d;
  const base = `#/class/${enc(classId)}`;
  const learners = board.learners;
  const avg = learners.length ? learners.reduce((s, o) => s + (Number(o.average_mastery) || 0), 0) / learners.length : null;
  const now = Date.now();
  const overdue = assignments.filter((a) => assignmentAttention(a, now) === "overdue").length;
  const open = assignments.filter((a) => a.status !== "CANCELLED").length;
  const reviewBadge = board.uncertain_open
    ? h("a", { href: `${base}/review`, class: "badge warn", "data-testid": "review-count" }, `${board.uncertain_open} to review`)
    : h("span", { class: "badge good", "data-testid": "review-count" }, "nothing to review");
  const tab = (key, text, testid) => h("li", {}, h("a", {
    href: key ? `${base}/${key}` : base, "data-testid": testid, "aria-current": (section || null) === key ? "page" : null,
  }, text));
  return [
    crumbs([["Classes", "#/classes"]], board.name),
    pageHeader("Class", board.name, `${plural(learners.length, "learner")} · updated ${relative(board.as_of)}`),
    h("ul", { class: "kpis", "data-testid": "class-summary" },
      kpi("Learners", String(learners.length)),
      kpi("Average mastery", avg === null ? "–" : percent(avg)),
      kpi("Open assignments", String(open), overdue ? h("span", { class: "badge bad" }, `${overdue} overdue`) : null),
      app.lessonsOn[classId] ? kpi("Lessons waiting", String(pending.length)) : null,
      kpi("Answers", String(board.uncertain_open), reviewBadge)),
    h("nav", { class: "tabs", "aria-label": "Class sections", "data-testid": "class-tabs" }, h("ul", {},
      tab(null, "Learners", "tab-roster"), tab("assignments", "Assignments", "tab-assignments"),
      app.lessonsOn[classId] ? tab("lessons", "Lessons", "tab-lessons") : null,
      tab("review", "Review", "tab-review"), tab("settings", "Settings", "tab-settings")))];
}

async function renderClass(classId, opts = {}) {
  const show = painter();
  const section = opts.section || null;
  show(busy("Loading the class…"));
  let d, courses = [], decided = [];
  try {
    d = await loadClass(classId, opts.settled);
    if (section === "assignments") courses = await get("/courses").catch(() => []);
    if (section === "lessons" && opts.decided) decided = await decidedLessons(classId);
  } catch (err) {
    if (err.status === 401) return;
    return show(crumbs([["Classes", "#/classes"]], "Class"), h("h1", { text: "Class" }),
      opts.created ? createdNotice(classId, opts.created) : null, errorBox(err)); // created, though the page cannot reload
  }
  // a repaint after a change stays on the view, without moving focus to its heading
  const again = onThisView((more) => renderClass(classId, { ...opts, focus: null, ...more }));
  const body = section === "assignments" ? assignmentsView(d, courses, again, opts)
    : section === "lessons" ? lessonsView(d, opts, decided, again)
      : section === "review" ? reviewView(d, opts, again)
        : section === "settings" ? settingsView(d, again)
          : learnersView(d, again);
  if (!show(classHeader(d, section), body)) return;
  painted(opts.compose ? { ...opts, focus: null } : opts, section ? SECTIONS[section] : null);
  if (opts.compose) { // "New assignment" elsewhere: straight to the form's first field
    const title = document.getElementById("assignment-title");
    title.focus({ preventScroll: true });
    title.scrollIntoView({ block: "center" });
  }
  const confirmation = document.getElementById("assignment-created");
  if (confirmation) confirmation.focus(); // the form it answers has gone: say what happened, from here
}

// Learners: the roster, sorted and filtered here (no new read).
const ROSTER_SORTS = {
  name: ["Name", (a, b) => a.display_name.localeCompare(b.display_name)],
  progress: ["Goal progress", (a, b) => goalPercent(b) - goalPercent(a)],
  mastery: ["Mastery", (a, b) => (b.average_mastery || 0) - (a.average_mastery || 0)],
  weak: ["Needs work", (a, b) => (b.weak || 0) - (a.weak || 0)],
  active: ["Last active", (a, b) => new Date(b.last_active_at || 0) - new Date(a.last_active_at || 0)],
};

function mainGoal(o) {
  return o.goals.find((g) => g.status === "ACTIVE" && g.planned) || o.goals.find((g) => g.planned) || o.goals[0];
}

function goalPercent(o) {
  const g = mainGoal(o);
  return g && g.planned ? Number(g.percent_complete) || 0 : -1;
}

function needsLook(o) {
  return o.weak > 0 || o.due_for_review > 0 || o.uncertain_open > 0 || o.current_cycle_status === "BLOCKED";
}

function learnersView(d, again) {
  const { classId, board } = d;
  const learners = board.learners;
  const code = app.joinCode && app.joinCode.class_id === classId ? app.joinCode : null;
  app.joinCode = null;
  const heading = h("h2", { id: "learners", text: "Learners" });
  if (!learners.length) {
    return [code ? joinCodeCard(code) : null, heading, h("div", { "data-testid": "roster" },
      emptyState("No learners yet", "They join with the class's join code in the student app.",
        h("a", { class: "button secondary", href: `#/class/${enc(classId)}/settings` }, "Join code settings")))];
  }
  const tbody = h("tbody");
  const count = h("p", { class: "muted small", role: "status", "data-testid": "roster-count" });
  const fill = () => {
    const [, cmp] = ROSTER_SORTS[app.roster.sort] || ROSTER_SORTS.name;
    const rows = learners.filter((o) => !app.roster.attention || needsLook(o)).sort(cmp);
    tbody.replaceChildren(...rows.map(learnerRow.bind(null, classId)));
    count.textContent = app.roster.attention ? `${rows.length} of ${plural(learners.length, "learner")} need a look` : plural(learners.length, "learner");
  };
  const sort = h("select", { id: "roster-sort", "data-testid": "roster-sort", on: { change: (e) => { app.roster.sort = e.target.value; fill(); } } },
    Object.entries(ROSTER_SORTS).map(([key, [label]]) => h("option", { value: key, selected: key === app.roster.sort }, label)));
  const filter = h("input", { type: "checkbox", checked: app.roster.attention, "data-testid": "roster-filter",
    on: { change: (e) => { app.roster.attention = e.target.checked; fill(); } } });
  fill();
  return [code ? joinCodeCard(code) : null,
    h("div", { class: "row spread section-head" }, heading,
      h("div", { class: "row toolbar" },
        h("label", { class: "choice small" }, filter, "Needs a look"),
        h("label", { class: "inline small", for: "roster-sort" }, "Sort by"), sort)),
    count,
    h("div", { class: "card", "data-testid": "roster" }, h("div", { class: "table-wrap" },
      h("table", { class: "stack" },
        h("caption", { class: "visually-hidden" }, "The class's learners and their progress"),
        h("thead", {}, h("tr", {}, ["Learner", "Goal progress", "Mastery", "Needs work", "Due", "Now", "Last active", "Review"]
          .map((t) => h("th", { class: "small", scope: "col" }, t)))),
        tbody)))];
}

function learnerRow(classId, o) {
  const goal = mainGoal(o);
  const goalCell = !goal ? h("span", { class: "muted small" }, "no goal yet")
    : !goal.planned ? h("span", { class: "small" }, h("span", { text: goal.title }), h("br"), h("span", { class: "muted" }, "no path planned"))
      : h("div", { class: "small" }, h("span", { text: goal.title }), meter(goal.percent_complete / 100, goal.goal_complete),
        h("span", { class: "muted" }, `${goal.objectives_mastered} of ${goal.objectives_required} objectives`));
  return h("tr", { "data-testid": "learner-row", "data-learner": o.learner_id },
    h("td", { "data-label": "Learner" }, h("a", { href: `#/class/${enc(classId)}/learner/${enc(o.learner_id)}`, "data-testid": "learner-link" }, o.display_name)),
    h("td", { class: "goal-cell", "data-label": "Goal progress" }, goalCell),
    h("td", { "data-label": "Mastery" }, percent(o.average_mastery)),
    h("td", { "data-label": "Needs work" }, o.weak ? h("span", { class: "badge bad" }, String(o.weak)) : "0"),
    h("td", { "data-label": "Due" }, o.due_for_review ? h("span", { class: "badge warn" }, String(o.due_for_review)) : "0"),
    h("td", { "data-label": "Now" }, statusBadge(o.current_cycle_status || o.last_cycle_status)),
    h("td", { class: "small muted", "data-label": "Last active" }, when(o.last_active_at) || "never"),
    h("td", { "data-label": "Review" }, o.uncertain_open ? h("span", { class: "badge warn", "data-testid": "learner-review" }, String(o.uncertain_open)) : "0"));
}

// Settings: lesson approval and the join code.
function settingsView(d, again) {
  const { classId, info } = d;
  const code = app.joinCode && app.joinCode.class_id === classId ? app.joinCode : null;
  app.joinCode = null;
  const feedback = h("div");
  const rotate = h("button", {
    type: "button", class: "secondary", "data-testid": "rotate-code",
    on: {
      click: async () => {
        const ok = await confirmDialog({
          title: "Make a new join code?", confirm: "Make a new code",
          text: "The current code stops working. Learners already in the class stay." });
        if (!ok) return;
        rotate.disabled = true;
        try {
          app.joinCode = await post(`/classes/${enc(classId)}/join-code`);
          again();
        } catch (err) {
          rotate.disabled = false;
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, "New join code");
  return [h("h2", { id: "settings", text: "Settings" }),
    approvalCard(classId, info, again),
    code ? joinCodeCard(code) : null,
    h("div", { class: "card", "data-testid": "join-settings" },
      h("h3", { text: "Join code" }),
      h("p", { class: "muted small" }, "Learners join with the class's join code in the student app. It is shown only when it is made: " +
        "if it is lost, make a new one (the old one stops working)."),
      feedback, rotate)];
}

function joinCodeCard(made) {
  const code = h("p", { class: "code", "data-testid": "join-code" }, made.join_code);
  const status = h("span", { class: "muted small", role: "status", "data-testid": "copy-status" });
  const copy = h("button", {
    type: "button", class: "secondary sm", "data-testid": "copy-join-code",
    on: {
      click: async () => {
        try {
          await navigator.clipboard.writeText(made.join_code);
          status.textContent = "Copied.";
        } catch (_) { // no clipboard here (an insecure origin, a refusal): select the code to copy by hand
          const range = document.createRange();
          range.selectNodeContents(code);
          window.getSelection().removeAllRanges();
          window.getSelection().addRange(range);
          status.textContent = "Selected: copy it with Ctrl+C or ⌘C.";
        }
      },
    },
  }, icon("copy"), "Copy");
  return h("div", { class: "card highlight", "data-testid": "join-code-card" },
    h("span", { class: "eyebrow" }, "Shown once: save it now"),
    h("h3", { text: "Join code" }),
    h("div", { class: "row" }, code, copy, status),
    h("p", { class: "muted small" },
      "Give this code to your learners: they enter it in the student app to join, which lets you see their progress. " +
      "It is shown only now. If you lose it, make a new one in Settings (the old one stops working)."));
}

// --- class assignments (Important item 3) ------------------------------------------------------------------------

const ASSIGNMENT_STATUS = {
  COMPLETED: ["badge good", "completed"], IN_PROGRESS: ["badge info", "in progress"], NOT_STARTED: ["badge neutral", "not started"],
  OVERDUE: ["badge bad", "overdue"], NOT_ASSIGNED: ["badge warn", "not assigned"], CANCELLED: ["badge neutral", "cancelled"],
};

function assignmentBadge(status) {
  const [cls, label] = ASSIGNMENT_STATUS[status] || ["badge", String(status).toLowerCase()];
  return h("span", { class: cls, "data-testid": "assignment-status" }, label);
}

function assignmentState(a) {
  return a.status === "CANCELLED" ? assignmentBadge("CANCELLED")
    : a.overdue ? h("span", { class: "badge bad" }, "past due") : h("span", { class: "badge info" }, "open");
}

// A deadline the teacher picks in their own time zone; the API is sent the instant, in UTC.
function localInput(iso) {
  const d = iso ? new Date(iso) : new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// The end of the last day that is still within "due soon" (DUE_SOON_DAYS x 24 hours, as this dashboard and the
// student's Today count it), so a new assignment with the default date is counted there at once.
function defaultDue(now = new Date()) {
  const d = new Date(now);
  d.setDate(d.getDate() + DUE_SOON_DAYS);
  d.setHours(23, 59, 0, 0);
  while (d.getTime() - now.getTime() > DUE_SOON_DAYS * 86400000) d.setDate(d.getDate() - 1); // twice when the clocks go back
  return localInput(d.toISOString());
}

function assignmentTotals(t) {
  const parts = [`${t.completed} of ${plural(t.learners, "learner")} completed`];
  if (t.overdue) parts.push(`${t.overdue} overdue`);
  if (t.not_assigned) parts.push(`${t.not_assigned} not assigned`);
  return parts.join(" · ");
}

function assignmentList(classId, items) {
  if (!items.length) {
    return h("div", { class: "card", "data-testid": "assignments" }, h("p", { class: "muted" },
      "No assignments yet. Assign course topics or a level, with a due date, to the whole class."));
  }
  return h("div", { class: "card", "data-testid": "assignments" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, "Assignments, with their due dates and how many learners completed them"),
    h("thead", {}, h("tr", {}, ["Assignment", "Due", "Status", "Completed"].map((t) => h("th", { class: "small", scope: "col" }, t)))),
    h("tbody", {}, items.map((a) => h("tr", { "data-testid": "assignment-row", "data-assignment": a.assignment_id },
      h("td", { "data-label": "Assignment" }, h("a", { href: `#/class/${enc(classId)}/assignment/${enc(a.assignment_id)}`, "data-testid": "assignment-link" }, a.title),
        h("div", { class: "muted small" }, a.topics.length ? a.topics.join(", ") : `${a.domain} · level ${a.target_level}`)),
      h("td", { class: "small", "data-label": "Due" }, h("span", { "data-testid": "assignment-due" }, when(a.due_at, "Due "))),
      h("td", { "data-label": "Status" }, assignmentState(a)),
      h("td", { class: "small", "data-label": "Completed" },
        meter(a.totals.learners ? a.totals.completed / a.totals.learners : 0, a.totals.learners > 0 && a.totals.completed >= a.totals.learners),
        h("span", { class: "muted", "data-testid": "assignment-totals" }, assignmentTotals(a.totals)))))))));
}

// What a create did, above the list: who has the assignment now, and what they do next. `not_assigned`: on the
// roster, but the course no longer has the topics (D12). An empty class has nobody.
function createdNotice(classId, a) {
  const { learners, not_assigned: without } = a.totals;
  const given = learners - without;
  return h("div", { class: "notice info assign-next", id: "assignment-created", role: "status", tabindex: "-1", "data-testid": "assignment-created" },
    h("strong", {}, "Assignment created: ", h("a", { href: `#/class/${enc(classId)}/assignment/${enc(a.assignment_id)}` }, a.title)),
    without ? h("p", { "data-testid": "created-without" }, `${plural(without, "learner")} could not get it: the course no longer has its topics.`) : null,
    given ? [h("p", { "data-testid": "created-count" }, `Assigned to ${plural(given, "current learner")}, due ${fmtDate(a.due_at)}.`),
        h("p", {}, "Next, let them know: they are not notified. ", PLAN_FIRST)]
      : learners ? null : [h("p", { "data-testid": "created-count" }, "No learner has it yet, because this class is empty."),
        h("p", {}, `Learners who join get it then, due ${fmtDate(a.due_at)}. Share the class's join code to add them.`)]);
}

const PLAN_FIRST = "Each learner opens Today and presses \"Plan my path\", then \"Start\": no lesson is generated before that. " +
  "Learners who already have a path only press \"Start\".";

function assignmentsView(d, courses, again, { created, compose }) {
  const { classId, assignments } = d;
  const formId = "new-assignment-form";
  const notice = created ? createdNotice(classId, created) : null;
  // the next submit takes the last confirmation away: only what was just created is ever confirmed
  const done = onThisView((view) => { // a late answer must not rewrite the address of where the teacher went
    // the form's own address has served: a reload, or Back to here, shows the list and not an empty form
    if (compose) history.replaceState(null, "", `#/class/${enc(classId)}/assignments`);
    again({ created: view, compose: false });
  });
  const form = newAssignmentForm(classId, courses, done, () => { if (notice) notice.remove(); },
    async () => {
      const now = assignmentList(classId, await get(`/classes/${enc(classId)}/assignments`));
      list.replaceWith(now);
      list = now;
    });
  let list = assignmentList(classId, assignments);
  form.id = formId;
  const open = compose || !assignments.length; // asked for, or nothing assigned yet: the form is the next step
  form.hidden = !open;
  const toggle = h("button", {
    type: "button", class: open ? "secondary" : null, "aria-expanded": open ? "true" : "false", "aria-controls": formId,
    "data-testid": "new-assignment-toggle",
    on: {
      click: () => {
        form.hidden = !form.hidden;
        toggle.setAttribute("aria-expanded", form.hidden ? "false" : "true");
        toggle.className = form.hidden ? "" : "secondary";
        if (!form.hidden) document.getElementById("assignment-title").focus();
      },
    },
  }, "New assignment");
  return [h("div", { class: "row spread section-head" }, h("h2", { id: "assignments", text: "Assignments" }), toggle),
    notice, form, list];
}

// What assigning `level` of course `c` covers: every skill of the subject up to it, as the API resolves it (so other
// courses of the subject count too). No number when another course has levels that this one cannot put in order.
function levelScope(courses, c, level) {
  const upTo = c.levels.slice(0, c.levels.indexOf(level) + 1);
  const lower = upTo.slice(0, -1);
  const same = courses.filter((o) => o.subject === c.subject);
  if (same.some((o) => o.framework === c.framework && o.levels.some((l) => !c.levels.includes(l)))) {
    return `${level} includes every ${c.subject} skill up to that level.`;
  }
  const skills = same.reduce((n, o) => n + upTo.reduce((m, l) => m + (o.concepts_per_level[l] || 0), 0), 0);
  const names = lower.length > 1 ? `${lower.slice(0, -1).join(", ")} and ${lower[lower.length - 1]}` : lower[0];
  return lower.length ? `${level} includes ${names}: ${plural(skills, "skill")}.`
    : `${level} is the lowest level: ${plural(skills, "skill")}.`;
}

// `done(view)` after a new assignment was created; `sending()` when one is about to be submitted;
// `refresh()` when the class turned out to have an assignment that the list may not show yet.
function newAssignmentForm(classId, courses, done, sending, refresh) {
  const feedback = h("div", { id: "assignment-feedback", class: "form-feedback" }); // next to the button, so it is seen on a phone too
  const title = h("input", { type: "text", id: "assignment-title", maxlength: 200, required: true, "data-testid": "assignment-title" });
  const description = h("textarea", { id: "assignment-description", maxlength: 2000, rows: 2, "data-testid": "assignment-description" });
  const due = h("input", { type: "datetime-local", id: "assignment-due", required: true, value: defaultDue(), "data-testid": "assignment-due-input" });
  const targets = h("div", { "data-testid": "assignment-targets" });
  const kind = h("select", { id: "assignment-kind", "data-testid": "assignment-kind" },
    h("option", { value: "topics" }, "Course topics"), h("option", { value: "level" }, "A level"));
  let subject;
  if (courses.length) {
    subject = h("select", { id: "assignment-subject", "data-testid": "assignment-subject" },
      courses.map((c) => h("option", { value: c.subject }, `${c.title} (${c.subject})`)));
  } else {
    subject = h("input", { type: "text", id: "assignment-subject", maxlength: 128, required: true, "data-testid": "assignment-subject" });
  }
  const course = () => courses.find((c) => c.subject === subject.value) || null;
  const fillTargets = () => {
    const c = course();
    if (kind.value === "level") {
      const label = h("label", { for: "assignment-level", text: "Level" });
      if (!c) {
        return targets.replaceChildren(label, h("input", { type: "text", id: "assignment-level", maxlength: 32, "data-testid": "assignment-level" }));
      }
      const scope = h("span", { class: "hint", id: "assignment-level-scope", "aria-live": "polite", "data-testid": "assignment-level-scope" });
      const level = h("select", {
        id: "assignment-level", "aria-describedby": scope.id, "data-testid": "assignment-level",
        on: { change: () => { scope.textContent = levelScope(courses, c, level.value); } },
      }, c.levels.map((l) => h("option", { value: l }, l)));
      scope.textContent = levelScope(courses, c, level.value);
      targets.replaceChildren(label, level, scope);
    } else if (c) {
      const boxes = c.topics.map((t) => h("label", { class: "choice" }, h("input", { type: "checkbox", value: t, "data-testid": "assignment-topic" }), t));
      const all = h("input", {
        type: "checkbox", "data-testid": "assignment-topics-all",
        on: { change: (e) => boxes.forEach((b) => { b.querySelector("input").checked = e.target.checked; }) },
      });
      targets.replaceChildren(h("fieldset", { class: "topics" }, h("legend", { class: "small" }, "Topics"),
        h("label", { class: "choice small select-all" }, all, "Select all"), h("div", { class: "topic-grid" }, boxes)));
    } else {
      targets.replaceChildren(h("label", { for: "assignment-topics", text: "Topics (separated by commas)" }),
        h("input", { type: "text", id: "assignment-topics", maxlength: 2000, "data-testid": "assignment-topics" }));
    }
  };
  kind.addEventListener("change", fillTargets);
  if (courses.length) subject.addEventListener("change", fillTargets); // a course's own topics and levels
  fillTargets();
  // Beside the button, and into view: Enter in the title field submits from far above it.
  const say = (node) => {
    feedback.replaceChildren(node);
    feedback.scrollIntoView({ block: "nearest" });
  };
  // What is missing, in the form's order, each field marked. Focus stays where it is.
  const problems = (body, when) => {
    const found = [];
    const check = (field, ok, text) => {
      if (field) { // a fieldset is only described: aria-invalid is not for groups
        if (ok) {
          field.removeAttribute("aria-invalid");
          if (field.getAttribute("aria-describedby") === "assignment-feedback") field.removeAttribute("aria-describedby");
        }
        else { if (field.tagName !== "FIELDSET") field.setAttribute("aria-invalid", "true"); field.setAttribute("aria-describedby", "assignment-feedback"); }
      }
      if (!ok) found.push(text);
    };
    check(title, Boolean(body.title), "Give the assignment a title.");
    check(subject, Boolean(body.domain), "Choose a course.");
    check(targets.querySelector("fieldset, select, input"), Boolean(body.target_level || (body.topics && body.topics.length)),
      kind.value === "level" ? "Choose a level." : "Choose at least one topic.");
    check(due, when > Date.now(), isNaN(when) ? "Choose a due date and time."
      : "The due date has already passed. Choose a later date and time.");
    return found;
  };
  const form = h("form", {
    novalidate: true, // the checks below, said beside the button
    on: {
      submit: async (e) => {
        e.preventDefault();
        const button = form.querySelector("button[type=submit]");
        const when = new Date(due.value); // read in the teacher's own time zone
        sending();
        feedback.replaceChildren();
        const body = { title: title.value.trim(), description: description.value.trim(), domain: subject.value.trim(),
          due_at: isNaN(when) ? null : when.toISOString() };
        if (kind.value === "level") {
          body.target_level = targets.querySelector("#assignment-level").value.trim();
          if (course()) body.framework_id = course().framework;
        } else {
          const boxes = [...targets.querySelectorAll("input[data-testid=assignment-topic]:checked")].map((b) => b.value);
          const typed = targets.querySelector("#assignment-topics");
          body.topics = typed ? typed.value.split(",").map((t) => t.trim()).filter(Boolean) : boxes;
        }
        const missing = problems(body, when);
        if (missing.length) {
          say(h("div", { class: "error", role: "alert", "data-testid": "error" },
            missing.length === 1 ? missing[0] : h("ul", {}, missing.map((t) => h("li", {}, t)))));
          return;
        }
        button.disabled = true;
        try {
          const { status, data } = await post(`/classes/${enc(classId)}/assignments`, body, { whole: true });
          if (status === 201) return done(data);
          // 200: the same assignment was already there. Nothing new was made, so nothing is confirmed.
          say(h("div", { class: "notice", role: "alert", "data-testid": "assignment-duplicate" },
            "No new assignment was created. This class already has this one: ",
            h("a", { href: `#/class/${enc(classId)}/assignment/${enc(data.assignment_id)}` }, data.title),
            `, due ${fmtDate(data.due_at)}. To assign it again, change the title, instructions, topics or level, or due date.`));
          button.disabled = false;
          refresh().catch(() => {}); // made in another tab, or by an earlier try whose answer was lost
        } catch (err) {
          say(errorBox(err));
          button.disabled = false;
        }
      },
    },
  }, h("label", { for: "assignment-title", text: "Title" }), title,
  h("label", { for: "assignment-description", text: "Instructions (optional)" }), description,
  h("div", { class: "form-grid" },
    h("div", {}, h("label", { for: "assignment-subject", text: "Course" }), subject),
    h("div", {}, h("label", { for: "assignment-kind", text: "Assign" }), kind)),
  targets,
  h("label", { for: "assignment-due", text: "Due (your time)" }), due,
  h("span", { class: "hint" }, "Every learner in the class gets it as a goal, and so does anyone who joins later, with this due date. " +
    "Past the due date it shows as overdue; nothing is locked or cancelled."),
  h("section", { class: "notice info small assign-next", "aria-labelledby": "assignment-after", "data-testid": "assignment-explained" },
    h("h4", { id: "assignment-after" }, "What happens after you assign"),
    h("ul", {},
      h("li", {}, "Learners are not notified. Tell them it is there."),
      h("li", {}, PLAN_FIRST),
      h("li", {}, "It is completed when a learner has mastered the assigned skills, not when they finish a lesson."),
      h("li", {}, "If lesson approval is on for this class, lessons may wait for your approval before learners see them."),
      h("li", {}, "Topics and levels cannot be changed afterwards. To change them, cancel the assignment and assign again."))),
  feedback,
  h("button", { type: "submit", "data-testid": "create-assignment" }, "Assign to the class"));
  return h("div", { class: "card", "data-testid": "new-assignment" }, h("h3", { text: "New assignment" }), form);
}

// How the learners stand on an assignment: one bar split by status, and its legend.
function distribution(learners) {
  const order = ["COMPLETED", "IN_PROGRESS", "NOT_STARTED", "OVERDUE", "NOT_ASSIGNED", "CANCELLED"];
  const counts = order.map((s) => [s, learners.filter((l) => l.status === s).length]).filter(([, n]) => n);
  if (!learners.length) return null;
  const bar = h("div", { class: "dist", role: "img", "aria-label": counts.map(([s, n]) => `${n} ${ASSIGNMENT_STATUS[s][1]}`).join(", ") },
    counts.map(([s, n]) => {
      const seg = h("span", { class: `dist-${s.toLowerCase()}` });
      seg.style.width = `${(n / learners.length) * 100}%`;
      return seg;
    }));
  return h("div", { "data-testid": "assignment-distribution" }, bar,
    h("ul", { class: "dist-legend small" }, counts.map(([s, n]) => h("li", {}, h("span", { class: `dot dist-${s.toLowerCase()}` }), `${n} ${ASSIGNMENT_STATUS[s][1]}`))));
}

async function renderAssignment(classId, assignmentId, opts = {}) {
  const show = painter();
  show(busy("Loading…"));
  const up = () => [["Classes", "#/classes"], [app.classNames[classId] || "Class", `#/class/${enc(classId)}`],
    ["Assignments", `#/class/${enc(classId)}/assignments`]];
  let detail;
  try {
    [detail] = await Promise.all([get(`/classes/${enc(classId)}/assignments/${enc(assignmentId)}`), knowClass(classId)]);
  } catch (err) {
    if (err.status === 401) return;
    return show(crumbs(up(), "Assignment"), h("h1", { text: "Assignment" }), errorBox(err));
  }
  const a = detail.assignment;
  const open = a.status === "ACTIVE";
  const again = onThisView(() => renderAssignment(classId, assignmentId, { focus: null }));
  const feedback = h("div");
  const due = h("input", { type: "datetime-local", id: "change-due", value: localInput(a.due_at), "data-testid": "change-due-input" });
  const change = h("form", {
    on: {
      submit: async (e) => {
        e.preventDefault();
        const when = new Date(due.value);
        if (isNaN(when)) return;
        try {
          await patch(`/classes/${enc(classId)}/assignments/${enc(assignmentId)}`, { due_at: when.toISOString() });
          again();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, h("label", { for: "change-due", text: "Due (your time)" }), due,
  h("span", { class: "hint" }, "Every learner's goal gets the new date. Their plans stay as they are."),
  h("p", {}),
  h("button", { type: "submit", class: "secondary", "data-testid": "change-due" }, "Change due date"));
  const cancel = h("button", {
    type: "button", class: "danger", "data-testid": "cancel-assignment",
    on: {
      click: async () => {
        const ok = await confirmDialog({
          title: "Cancel this assignment?", confirm: "Cancel assignment", danger: true,
          text: "Learners' goals for it that are not completed are cancelled. This cannot be undone." });
        if (!ok) return;
        try {
          await post(`/classes/${enc(classId)}/assignments/${enc(assignmentId)}/cancel`);
          again();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, "Cancel assignment");
  const rows = detail.learners.map((l) => h("tr", { "data-testid": "assignment-learner", "data-learner": l.learner_id },
    h("td", { "data-label": "Learner" }, h("a", { href: `#/class/${enc(classId)}/learner/${enc(l.learner_id)}` }, l.display_name),
      l.source === "joined" ? h("div", { class: "muted small" }, "joined later") : null),
    h("td", { "data-label": "Status" }, assignmentBadge(l.status), l.paused ? h("span", { class: "badge neutral", "data-testid": "paused" }, "paused") : null,
      l.completed_late ? h("span", { class: "badge warn", "data-testid": "completed-late" }, "completed late") : null),
    h("td", { class: "small", "data-label": "Progress" }, l.planned ? [meter(l.percent_complete / 100, l.status === "COMPLETED"),
      h("span", { class: "muted" }, `${l.objectives_mastered} of ${l.objectives_required} objectives`)]
      : h("span", { class: "muted" }, l.status === "NOT_ASSIGNED" ? "the course no longer has these topics" : "no path planned yet")),
    h("td", { class: "small muted", "data-label": "Topics" }, l.topics.map((t) => `${t.topic}: ${t.mastered}/${t.total}`).join(" · ")),
    h("td", { class: "small muted", "data-label": "Completed" }, l.completed_at ? when(l.completed_at, "Completed ") : "")));
  if (!show(crumbs(up(), a.title),
    pageHeader("Assignment", a.title, null, !open ? assignmentBadge("CANCELLED") : assignmentState(a)),
    h("div", { class: "card", "data-testid": "assignment-summary" },
      a.description ? h("p", { text: a.description }) : null,
      h("p", { class: "small" }, a.topics.length ? `Topics: ${a.topics.join(", ")}` : `${a.domain} · level ${a.target_level}`),
      h("p", { class: "small", "data-testid": "assignment-due" }, when(a.due_at, "Due "), h("span", { class: "muted" }, ` · ${fmtDate(a.due_at)}`)),
      h("p", { class: "muted small", "data-testid": "assignment-totals" }, assignmentTotals(a.totals)),
      distribution(detail.learners)),
    feedback,
    open ? h("div", { class: "card split" }, change, h("div", { class: "danger-zone" },
      h("h3", { text: "Cancel" }), h("p", { class: "muted small" }, "Ends the assignment for every learner."), cancel)) : null,
    h("h2", { text: "Learners" }),
    h("div", { class: "card", "data-testid": "assignment-learners" }, rows.length
      ? h("div", { class: "table-wrap" }, h("table", { class: "stack" },
        h("thead", {}, h("tr", {}, ["Learner", "Status", "Progress", "Topics", "Completed"].map((t) => h("th", { class: "small", scope: "col" }, t)))),
        h("tbody", {}, rows)))
      : h("p", { class: "muted" }, "No learners in the class.")))) return;
  painted(opts);
}

// --- lesson approval (Important item 2) ----------------------------------------------------------------------------

function approvalCard(classId, info, done) {
  const feedback = h("div");
  const box = h("input", {
    type: "checkbox", checked: info.lesson_approval, "data-testid": "lesson-approval",
    on: {
      change: async (e) => {
        box.disabled = true;
        try {
          await patch(`/classes/${enc(classId)}`, { lesson_approval: e.target.checked });
          done();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
          box.disabled = false;
        }
      },
    },
  });
  return h("div", { class: "card", "data-testid": "approval-setting" },
    h("h3", { text: "Lesson approval" }),
    h("label", { class: "choice" }, box, "Approve lessons before learners see them"),
    h("p", { class: "muted small" },
      "New lessons for this class's learners wait for you: you preview each one and release it or not. " +
      "Lessons requested before you turn this on are not affected."), feedback);
}

function lessonsView(d, opts, decided, again) {
  const { classId, info, pending } = d;
  const heading = h("h2", { id: "lessons", text: "Lessons" });
  const filter = lessonFilter(Boolean(opts.decided), pending.length, (v) => again({ decided: v }));
  const head = h("div", { class: "row spread section-head" }, heading, filter);
  if (opts.decided) return [head, decidedList([{ classId, name: null, items: decided }])];
  if (!info.lesson_approval && !pending.length) {
    return [head, emptyState("Lesson approval is off", "New lessons go straight to this class's learners. Turn approval on to preview each one first.",
      h("a", { class: "button secondary", href: `#/class/${enc(classId)}/settings` }, "Open Settings"), "lessons-off")];
  }
  return [head, lessonQueue([{ classId, name: null, items: pending }], () => again({}))];
}

// The lessons waiting for the teacher, in groups (one per class), with one preview pane: beside the list from 1024 px
// up, and under the lesson being read below that. There the pane would stand between a lesson's buttons and the next
// lesson's, so the end of one lesson would meet the next one's Approve. So below 1024 px a lesson is decided only at
// the end of its own preview, under its title and learner, and no other lesson shows a decision.
function lessonQueue(groups, done) {
  const total = groups.reduce((n, g) => n + g.items.length, 0);
  if (!total) {
    return h("div", { class: "card", "data-testid": "pending-lessons" }, h("p", { class: "muted" }, "No lesson is waiting for you."));
  }
  const desktop = window.matchMedia(DESKTOP);
  const pane = h("div", { class: "lesson-pane idle", "data-testid": "lesson-preview", "aria-live": "polite" },
    h("p", { class: "muted small" }, "Choose Preview on a lesson to read it here."));
  const queue = h("div", { class: "lesson-queue" });
  const cards = [];
  let showing = null; // the card the pane is for: a slower answer for another one is dropped
  let read = null; // the card whose lesson is in the pane, once it is there
  const placePane = () => {
    if (desktop.matches || !showing) queue.append(pane);
    else showing.item.after(pane);
  };
  const placeDecisions = () => { for (const card of cards) card.place(desktop.matches, card === read ? pane : null); };
  const open = async (card, classId, l) => {
    showing = card;
    read = null;
    for (const other of queue.querySelectorAll(".pending-lesson.selected")) other.classList.remove("selected");
    card.item.classList.add("selected");
    placePane();
    pane.classList.remove("idle");
    pane.replaceChildren(busy("Loading the lesson…"));
    placeDecisions();
    let reading = null, node;
    try {
      reading = await get(`/classes/${enc(classId)}/lessons/${enc(l.task_id)}/preview`);
      node = readingNode(reading);
    } catch (err) {
      node = errorBox(err);
    }
    if (showing !== card) return;
    pane.dataset.task = l.task_id;
    pane.replaceChildren(node);
    read = reading ? card : null;
    if (reading) card.name(reading.title);
    placeDecisions();
  };
  const list = h("div", { class: "lesson-list", "data-testid": "pending-lessons" }, groups.filter((g) => g.items.length).map((g) => [
    g.name ? h("h2", { class: "group-title" }, h("a", { href: `#/class/${enc(g.classId)}/lessons` }, g.name)) : null,
    g.items.map((l) => {
      const card = pendingLesson(g.classId, l, () => open(card, g.classId, l), done);
      cards.push(card);
      return card.item;
    })]));
  queue.append(list, pane);
  placeDecisions();
  const resized = () => { // a tablet turned, or a window resized, across 1024 px
    if (!queue.isConnected) return desktop.removeEventListener("change", resized);
    placePane();
    placeDecisions();
  };
  desktop.addEventListener("change", resized);
  return queue;
}

// Why a lesson that is not ready cannot be decided: its badge and one line. Only a task still on its way is "being
// prepared" (a failed or cancelled one stays listed: issue #60).
const NOT_READY = {
  FAILED: ["badge bad", "failed", "This lesson could not be prepared, so there is nothing to approve."],
  CANCELLED: ["badge neutral", "cancelled", "This lesson was cancelled before it was ready, so there is nothing to approve."],
  PAUSED: ["badge neutral", "paused", "Its preparation is paused. You can preview it once it is resumed and ready."],
  WAITING: ["badge neutral", "on hold", "Its preparation is waiting, usually for the learner's answers. You can preview it once it is ready."],
};
const PREPARING = ["badge neutral", "being prepared", "Still being prepared. You can preview it once it is ready."];

// What is kept of a lesson's decision until it is taken. `feedback` and `buttons` are its newest card's: a request that
// ends after a repaint reports there.
function undecided(taskId) {
  let kept = app.undecided.get(taskId);
  if (!kept) {
    const key = NOTE_KEY + taskId;
    kept = {
      note: store(key) || "", error: null, sending: false, feedback: null, buttons: [],
      keep(text) {
        kept.note = text;
        store(key, text || null);
      },
      show() {
        kept.feedback.replaceChildren(...(kept.error ? [errorBox(kept.error)] : []));
        for (const b of kept.buttons) b.disabled = kept.sending;
      },
    };
    app.undecided.set(taskId, kept);
  }
  return kept;
}

// One waiting lesson: its card (`item`), and where its decision is (`place`): in the card on a desktop, else at the
// end of the pane that shows this lesson, else nowhere. `name`: the title its preview shows.
function pendingLesson(classId, l, open, done) {
  const kept = undecided(l.task_id);
  const feedback = h("div");
  const ready = l.task_status === "COMPLETED";
  const [badge, status, why] = ready ? ["badge warn", "waiting for you", null] : NOT_READY[l.task_status] || PREPARING;
  const title = h("strong", { "data-testid": "decision-lesson", text: l.topic });
  const decide = (verb) => async () => {
    const wide = window.matchMedia(DESKTOP).matches;
    const which = `"${title.textContent}" for ${l.display_name}`;
    let note = null;
    if (verb === "reject") {
      const answer = await confirmDialog({
        title: wide ? "Reject this lesson?" : `Reject ${which}?`, confirm: "Reject lesson", danger: true,
        note: "Note (optional, for your records)", draft: kept,
        text: "It is not shown to the learner, and their session stops." });
      if (!answer) return;
      note = answer.note;
    } else if (!wide) {
      const answer = await confirmDialog({
        title: `Approve ${which}?`, confirm: "Approve lesson",
        text: `Requested ${fmtDate(l.requested_at)}. ${l.display_name} can then see this lesson. You cannot undo this.` });
      if (!answer) return;
    }
    const pressed = document.activeElement; // a disabled button loses focus: given back if this fails
    kept.error = null;
    kept.sending = true; // one decision at a time: the other button could only be refused
    kept.show();
    try {
      await post(`/classes/${enc(classId)}/lessons/${enc(l.task_id)}/${verb}`, { note: note || null });
      kept.keep("");
      app.undecided.delete(l.task_id);
      // for a card made meanwhile (the teacher left and came back), which `done` does not repaint
      kept.feedback.replaceChildren(h("p", { class: "hint", role: "status" }, `You ${verb === "approve" ? "approved" : "rejected"} this lesson.`));
      done();
    } catch (err) { // the note is kept for the next try
      kept.error = err;
      kept.sending = false;
      kept.show();
      if (document.activeElement === document.body && pressed.isConnected) pressed.focus({ preventScroll: true });
    }
  };
  const approve = h("button", { type: "button", class: "sm", disabled: !ready, "data-testid": "approve", on: { click: decide("approve") } }, "Approve");
  const reject = h("button", { type: "button", class: "secondary sm", disabled: !ready, "data-testid": "reject", on: { click: decide("reject") } }, "Reject");
  const buttons = h("div", { class: "row" },
    h("button", { type: "button", class: "secondary sm", disabled: !ready, "data-testid": "preview", on: { click: open } }, "Preview"));
  const item = h("div", { class: "card pending-lesson", "data-testid": "pending-lesson", "data-task": l.task_id },
    h("div", { class: "row spread" }, h("strong", { text: l.topic }), h("span", { class: badge }, status)),
    h("p", { class: "muted small" }, [l.display_name, l.subject].filter(Boolean).join(" · "), " · ", when(l.requested_at, "requested ")),
    why ? h("p", { class: "hint" }, why) : null,
    buttons, feedback);
  if (ready) {
    kept.feedback = feedback;
    kept.buttons = [approve, reject];
    kept.show();
  }
  const first = h("p", { class: "hint" }, "Open the preview to approve or reject this lesson.");
  const names = `decision-${l.task_id}`;
  const row = h("div", { class: "row" });
  const decision = h("div", { class: "decide", role: "group", "aria-labelledby": names, "data-testid": "lesson-decision", "data-task": l.task_id },
    h("p", { id: names }, h("span", { class: "small decide-label" }, "Your decision on"), title, " for ",
      h("strong", { "data-testid": "decision-learner", text: l.display_name })),
    row);
  const place = (wide, pane) => {
    decision.remove();
    first.remove();
    if (ready && !wide && !pane) buttons.after(first);
    if (wide) buttons.append(approve, reject);
    else row.append(approve, reject);
    if (wide || !pane) item.append(feedback);
    else {
      decision.append(feedback);
      pane.append(decision);
    }
  };
  return { item, place, name: (text) => { title.textContent = text || l.topic; } };
}

// Decided lessons (approved or rejected), newest decision first, with the teacher's note.
function decidedList(groups) {
  const shown = groups.filter((g) => g.error || g.items.length);
  if (!shown.length) {
    return h("div", { "data-testid": "decided-lessons" }, emptyState("No decisions yet", "Lessons you approve or reject show here, with your note."));
  }
  return h("div", { "data-testid": "decided-lessons" }, shown.map((g) => [
    g.name ? h("h2", { class: "group-title" }, h("a", { href: `#/class/${enc(g.classId)}/lessons` }, g.name)) : null,
    g.error ? errorBox(g.error) : h("ul", { class: "card decided" }, g.items.map((l) => h("li", { "data-testid": "decided-lesson", "data-task": l.task_id },
      h("div", { class: "row spread" }, h("strong", { text: l.topic }),
        l.status === "APPROVED" ? h("span", { class: "badge good" }, "approved") : h("span", { class: "badge bad" }, "rejected")),
      h("p", { class: "muted small" }, [l.display_name, l.subject].filter(Boolean).join(" · "), " · ", when(l.decided_at, "decided ")),
      l.note ? h("p", { class: "note small", "data-testid": "decided-note" }, h("span", { class: "who" }, "Your note"), h("span", { text: l.note })) : null)))]));
}

function readingNode(r) {
  const parts = [h("span", { class: "eyebrow" }, "Preview"), h("h3", { text: r.title || "Lesson" })];
  (r.introduction || []).forEach((p) => parts.push(h("p", { text: p })));
  (r.sections || []).forEach((s) => {
    if (s.heading) parts.push(h("h4", { text: s.heading }));
    (s.paragraphs || []).forEach((p) => parts.push(h("p", { text: p })));
    if (s.examples && s.examples.length) parts.push(h("ul", { class: "plain small" }, s.examples.map((e) => h("li", { text: e }))));
    if (s.analogy) parts.push(h("p", { class: "muted", text: s.analogy }));
  });
  (r.summary || []).forEach((p) => parts.push(h("p", { class: "muted", text: p })));
  if (r.withheld) parts.push(h("p", { class: "muted small" }, `${plural(r.withheld, "passage")} held back because it states an answer.`));
  return h("div", { class: "reading" }, parts);
}

// --- answers the grader could not decide ---------------------------------------------------------------------------

const OVERRIDE_LABELS = { CORRECT: "Correct", PARTIAL: "Partly correct", INCORRECT: "Incorrect" };

function overrideButtons(classId, u, done) {
  const feedback = h("div");
  const buttons = Object.entries(OVERRIDE_LABELS).map(([outcome, label]) => h("button", {
    type: "button", class: "secondary sm", "data-testid": `override-${outcome.toLowerCase()}`,
    on: {
      click: async () => {
        const ok = await confirmDialog({
          title: `Mark this answer as "${label}"?`, confirm: `Mark as ${label.toLowerCase()}`,
          text: "It then counts for the learner's progress, once." });
        if (!ok) return;
        try {
          await post(`/classes/${enc(classId)}/attempts/${enc(u.attempt_id)}/override`, { outcome });
          done();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, label));
  return h("div", { class: "decide" }, h("span", { class: "small decide-label" }, "Your decision"),
    h("div", { class: "row decide-buttons", role: "group", "aria-label": "Decide this answer" }, buttons), feedback);
}

function reviewView(d, opts, again) {
  return [h("div", { class: "row spread section-head" }, h("h2", { id: "review", text: "Answers to review" }),
    settledToggle(Boolean(opts.settled), (s) => again({ settled: s }))),
  reviewIntro(),
  uncertainList(d.uncertain, Boolean(opts.settled), true, d.classId, () => again({}))];
}

function uncertainList(items, settled, withLearner, classId, done, alsoIn) {
  if (!items.length) {
    return h("div", { class: "card", "data-testid": "uncertain" }, h("p", { class: "muted" },
      settled ? "No answer of these learners was left undecided." : "Nothing to review. Every answer was graded."));
  }
  return h("div", { class: "review-list", "data-testid": "uncertain" }, items.map((u) => {
    const also = alsoIn ? alsoIn(u) : [];
    return h("div", { class: "card review-card", "data-testid": "uncertain-item" },
      h("div", { class: "row spread" },
        h("strong", { text: withLearner ? u.display_name : u.concept_name }),
        u.override ? h("span", { class: "badge good", "data-testid": "overridden" }, `marked ${OVERRIDE_LABELS[u.override.outcome] || u.override.outcome}`)
          : u.resolved ? h("span", { class: "badge good" }, "settled by a later attempt") : h("span", { class: "badge warn" }, "to review")),
      h("p", { class: "muted small" }, [withLearner ? u.concept_name : null, SOURCE_LABELS[u.source] || u.source,
        `attempt ${u.attempt_number}`].filter(Boolean).join(" · "), " · ", when(u.submitted_at),
      also.length ? ` · also in ${also.join(", ")}` : ""),
      h("p", { class: "question-text", text: u.prompt }),
      u.choices.length ? h("ul", { class: "plain small" }, u.choices.map((c) => h("li", { text: c }))) : null,
      h("div", { class: "answer" }, h("span", { class: "who" }, "Learner's answer"), h("span", { "data-testid": "learner-answer", text: u.learner_answer })),
      u.later_attempts && !u.resolved ? h("p", { class: "muted small" }, `${plural(u.later_attempts, "later attempt")}, none graded yet.`) : null,
      !u.resolved && classId ? overrideButtons(classId, u, done) : null);
  }));
}

// --- one learner of the class --------------------------------------------------------------------------------------

async function renderLearner(classId, learnerId, opts = {}) {
  const show = painter();
  show(busy("Loading…"));
  const L = `/learners/${enc(learnerId)}`;
  const up = () => [["Classes", "#/classes"], [app.classNames[classId] || "Class", `#/class/${enc(classId)}`]];
  let profile, progress, goals, cycles, uncertain;
  try {
    [profile, progress, goals, cycles, uncertain] = await Promise.all([get(L), get(`${L}/progress`), get(`${L}/goals`),
      get(`${L}/learning-cycles`), get(`/classes/${enc(classId)}/uncertain-grades?include_resolved=true`), knowClass(classId)]);
  } catch (err) {
    if (err.status === 401) return;
    return show(crumbs(up(), "Learner"), h("h1", { text: "Learner" }), errorBox(err));
  }
  const curricula = await Promise.all(goals.filter((g) => g.status !== "CANCELLED").map((g) =>
    api("GET", `/goals/${enc(g.goal_id)}/curriculum`, undefined, { allow: [404] })
      .then((r) => [g, r.status === 404 ? null : r.data]).catch(() => [g, null])));
  const mastered = new Set(progress.mastered), weak = new Set(progress.weak), due = new Set(progress.due_for_review);
  const concepts = Object.values(profile.concepts).sort((a, b) => a.mastery - b.mastery || a.name.localeCompare(b.name));
  const label = (id) => (mastered.has(id) ? h("span", { class: "badge good" }, "mastered")
    : weak.has(id) ? h("span", { class: "badge bad" }, "needs work") : h("span", { class: "badge neutral" }, "developing"));
  const mine = uncertain.filter((u) => u.learner_id === learnerId);
  const open = mine.filter((u) => !u.resolved).length;
  const recent = cycles.slice().sort((a, b) => (a.created_at < b.created_at ? 1 : -1)).slice(0, 10);
  const name = profile.display_name || learnerId;
  const nodes = [crumbs(up(), name),
    pageHeader("Learner", name, recent.length ? ["Last session ", when(recent[0].created_at)] : "No learning sessions yet"),
    h("div", { class: "card", "data-testid": "learner-summary" },
      h("ul", { class: "kpis flat" },
        kpi("Average mastery", percent(progress.average_mastery), meter(progress.average_mastery)),
        kpi("Lessons completed", String(progress.lessons_completed)),
        kpi("Checks taken", String(progress.assessments_taken)),
        kpi("To review", String(open), open ? h("span", { class: "badge warn" }, "listed below") : null)),
      h("p", { class: "muted small" }, `${progress.mastered.length} mastered · ${progress.weak.length} need work · ${progress.due_for_review.length} due for review`)),
    h("h2", { text: "Mastery by concept" }),
    h("div", { class: "card", "data-testid": "concepts" }, concepts.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("caption", { class: "visually-hidden" }, "Mastery by concept, weakest first"),
      h("tbody", {}, concepts.map((c) => h("tr", {},
        h("td", {}, h("div", { text: c.name }), meter(c.mastery, mastered.has(c.concept_id))),
        h("td", { class: "small" }, label(c.concept_id), due.has(c.concept_id) ? h("span", { class: "badge warn" }, "due") : null),
        h("td", { class: "small muted" }, plural(c.evidence_count, "answer")))))))
      : h("p", { class: "muted" }, "No evidence yet.")),
    h("h2", { text: "Goals" })];
  for (const [g, cur] of curricula) {
    const card = h("div", { class: "card", "data-testid": "learner-goal" },
      h("div", { class: "row spread" }, h("h3", { text: g.title }), h("span", { class: g.status === "COMPLETED" ? "badge good" : "badge" }, g.status.toLowerCase())),
      h("p", { class: "muted small" }, [g.domain, g.target_level, g.target_date ? `by ${fmtDate(g.target_date)}` : null].filter(Boolean).join(" · ")));
    if (!cur) card.append(h("p", { class: "muted small" }, "No path planned yet."));
    else {
      const p = cur.progress;
      card.append(meter(p.percent_complete / 100, p.goal_complete), h("p", { class: "small muted" }, `${p.mastered} of ${p.required} objectives mastered`),
        h("div", { class: "table-wrap" }, h("table", {}, h("tbody", {}, cur.objectives.map((o) => h("tr", {},
          h("td", {}, h("div", { text: o.name }), meter(o.current_mastery / (o.target_mastery || 1), o.status === "MASTERED")),
          h("td", { class: "small" }, o.status.replace(/_/g, " ").toLowerCase())))))));
    }
    nodes.push(card);
  }
  if (!curricula.length) nodes.push(h("div", { class: "card" }, h("p", { class: "muted" }, "No goal set yet.")));
  nodes.push(h("h2", { text: "Recent learning sessions" }), h("div", { class: "card", "data-testid": "learner-cycles" }, recent.length
    ? h("div", { class: "table-wrap" }, h("table", {}, h("tbody", {}, recent.map((c) => h("tr", {},
      h("td", { class: "small muted" }, when(c.created_at)),
      h("td", { text: c.action.objective_description || c.action.action }),
      h("td", {}, statusBadge(c.status)))))))
    : h("p", { class: "muted" }, "No learning sessions yet.")));
  nodes.push(h("h2", { id: "learner-review", text: "Answers to review" }), uncertainList(mine, true, false, classId,
    onThisView(() => renderLearner(classId, learnerId, { focus: null }))));
  if (show(nodes)) painted(opts);
}

document.addEventListener("DOMContentLoaded", boot);
