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

Plan and usage (`#/plan`) shows the account's plan, what is left of its monthly allowances and the past months
(GET /me/plan, /me/usage/history); `#/plans` compares the plans (GET /plans). The server alone decides the plan and its
limits: these pages only show them and change nothing. Where plans are switched off (404) they have no link.

Pages (design system v2, PR 2, issue #90). The Overview (`#/`, PR #83) is the landing page. Classes, Assignments,
Lessons and Review (`#/classes`, `#/assignments`, `#/lessons`, `#/review`) cover every class of the teacher: they make
the Overview's own per-class reads (at most four classes at a time) and act through the same class routes. Inside a
class each section is its own view under one class header: Learners (`#/class/{id}`), Assignments, Lessons, Review and
Settings (`#/class/{id}/{section}`); a learner and an assignment have their own pages below the class.

Every word of the interface comes from the dictionaries (i18n.js: `tr`, `label`), never from this file; what people and
courses wrote is shown as it is. */
"use strict";

const { tr, label, subjectLabel, join, list, percent, server, rich } = I18N;

const TOKEN_KEY = "ta.token";
const NOTE_KEY = "ta.note."; // + a lesson's task id: a rejection note typed but not sent, kept for this tab only
const NOTE_MAX = 500; // a lesson decision's note (app/schemas/review.py NOTE_MAX)
const KNOWN_ERRORS = new Set([401, 403, 404, 422]); // the statuses with a sentence of their own (`error.*`, `terror.*`)

// painted: the route whose view is on screen (a link to it then only brings its heading back into view); classNames
// and lessonsOn: what the pages already read, for the sidebar (it never asks the API for anything of its own); counts:
// the open lessons and answers across every class, as the last cross-class read found them (null once a change makes
// them stale); routes: how many routes this load has painted (the first one leaves focus where the browser put it).
const app = {
  me: null, view: 0, painted: null, classNames: {}, lessonsOn: {}, counts: null, joinCode: null, routes: 0,
  focusNewClass: false, roster: { sort: "name", attention: false },
  plans: { off: false, reading: null }, // plans switched off here (404), and the read of GET /me/plan in flight
  undecided: new Map(), // by lesson, kept across repaints: its decision in flight, last failure and rejection note
};

// A class's sections: `#/class/{id}/{section}`. The value is the id of the section's heading in its view.
const SECTIONS = { assignments: "assignments", lessons: "lessons", review: "review", settings: "settings" };
const isSection = (name) => typeof name === "string" && Object.hasOwn(SECTIONS, name);
// The pages over every class: `#/{page}`.
const ALL_PAGES = new Set(["classes", "assignments", "lessons", "review"]);
const PLAN_PAGES = new Set(["plan", "plans"]); // the account's plan and usage, and the plans side by side
const DESKTOP = "(min-width: 1024px)"; // the sidebar is always shown from here up (app.css, "Teacher shell")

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
  const main = document.getElementById("main");
  main.replaceChildren(...nodes.flat(Infinity).filter(Boolean));
  I18N.painted(main);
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
  const refused = planRefusal(err && err.body);
  if (refused) return refused;
  if (err && err.body && err.body.error === "AccountDisabled") return h("div", { class: "error", role: "alert", "data-testid": "error" }, tr("error.disabled"));
  const status = err && err.status;
  const raw = err && err.body && (status === 409 || status === 422) ? err.body.detail : null;
  // the API's reason, when it gives one: a sentence, or the first validation message
  const detail = typeof raw === "string" ? raw
    : Array.isArray(raw) && raw[0] && typeof raw[0].msg === "string" ? raw[0].msg.replace(/^Value error, /, "") : null;
  const text = detail ? server(detail) : KNOWN_ERRORS.has(status) ? tr(I18N.has(`terror.${status}`) ? `terror.${status}` : `error.${status}`)
    : status ? tr("error.unexpected", { status: String(status) }) : tr("error.unreachable");
  return h("div", { class: "error", role: "alert", "data-testid": "error" }, text);
}

function meter(fraction, good) {
  const pct = Math.max(0, Math.min(100, Math.round((Number(fraction) || 0) * 100)));
  const bar = h("span");
  bar.style.width = `${pct}%`; // through the CSSOM: the page's CSP allows no inline style attribute
  return h("div", { class: good ? "meter good" : "meter", role: "img", "aria-label": percent(pct / 100) }, bar);
}

const fmtDate = I18N.dateTime;

// How long ago, or in how long; inside the sentence `key` ("Due {when}") when there is one. The full date is the
// <time>'s tooltip.
function when(iso, key) {
  if (!iso) return "";
  const text = I18N.relative(iso);
  return h("time", { datetime: iso, title: fmtDate(iso) }, key ? tr(key, { when: text }) : text);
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
  if (!status) return h("span", { class: "muted small" }, tr("tstatus.none"));
  const cls = status === "COMPLETED" ? "badge good" : status === "FAILED" ? "badge bad"
    : status === "BLOCKED" ? "badge warn" : status === "RUNNING" || status === "WAITING" ? "badge info" : "badge neutral";
  return h("span", { class: cls }, label("tstatus", status));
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
  return h("nav", { class: "crumbs", "aria-label": tr("crumbs.label"), "data-testid": "crumbs" }, h("ol", {},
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
        h("span", { class: "hint" }, tr("dialog.note_max", { n: NOTE_MAX }))] : null,
      h("div", { class: "row dialog-actions" },
        h("button", { type: "button", class: "secondary", "data-testid": "dialog-cancel", on: { click: () => dialog.close("cancel") } }, tr("common.cancel")),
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
    return show(h("h1", { text: tr("app.name") }), errorBox(err));
  }
  if (me.status === 401) return renderSignIn(false);
  app.me = me.data;
  if (!(app.me.roles || []).includes("teacher")) return renderNotTeacher();
  document.getElementById("nav").hidden = false;
  document.getElementById("menu-toggle").hidden = false;
  route();
  readPlan().catch(() => null); // the sidebar's link; the pages that show the plan say what went wrong themselves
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
  }, h("label", { for: "token", text: tr("signin.token") }), input,
  h("p", { class: "muted small" }, tr("signin.token_hint")),
  h("button", { type: "submit", "data-testid": "sign-in" }, tr("signin.title")));
  show(
    h("h1", { text: tr("signin.title") }),
    expired ? h("div", { class: "error", role: "alert" }, tr("error.401")) : null,
    h("div", { class: "card" },
      h("p", {}, tr("signin.dashboard")),
      h("p", { class: "muted small" }, tr("signin.local")),
      form));
}

function renderNotTeacher() {
  show(h("h1", { text: tr("notteacher.title") }), h("div", { class: "card", "data-testid": "not-teacher" },
    h("p", {}, tr("notteacher.text")),
    (app.me.learner_ids || []).length ? h("p", {}, h("a", { href: "/app/" }, tr("notteacher.link"))) : null));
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
  const top = !page ? "overview" : inClass ? "classes" : PLAN_PAGES.has(page) ? "plan" : ALL_PAGES.has(page) ? page : "overview";
  const parent = inClass || page === "plans";
  for (const a of document.querySelectorAll("#nav a[data-nav]")) {
    mark(a, a.dataset.nav === top ? (parent ? "true" : "page") : null);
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
    h("p", { class: "side-title", id: "nav-class-title", "data-testid": "nav-class-name" }, name || tr("nav.this_class")),
    h("ul", { class: "side-list", "aria-labelledby": "nav-class-title" },
      navLink(base, tr("nav.learners"), "nav-roster", !sub && !section ? "page" : sub === "learner" ? "true" : null, "learners"),
      navLink(`${base}/assignments`, tr("nav.assignments"), "nav-assignments", at("assignments") || (sub === "assignment" ? "true" : null), "assignments"),
      app.lessonsOn[classId] ? navLink(`${base}/lessons`, tr("nav.lessons"), "nav-lessons", at("lessons"), "lessons") : null,
      navLink(`${base}/review`, tr("nav.review"), "nav-review", at("review"), "review"),
      navLink(`${base}/settings`, tr("nav.settings"), "nav-settings", at("settings"), "settings")));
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
  if (page === "plan") return renderPlan(opts);
  if (page === "plans") return renderPlans(opts);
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
    rich("partial.classes", { classes: h("span", {}, failed.map((r, i) =>
      [i ? tr("list.separator") : null, h("a", { href: `#/class/${enc(r.c.class_id)}` }, r.c.name)])) }, { n: failed.length }));
}

// --- the Overview (#/): what needs the teacher first, then every class at a glance ---------------------------------

function tile(testid, value, name, note, href, iconName) {
  const body = [
    iconName ? h("span", { class: "tile-icon" }, icon(iconName)) : null,
    h("span", { class: "tile-value", "data-testid": "tile-value" }, value),
    h("span", { class: "tile-label" }, name),
    note ? h("span", { class: "tile-note muted" }, note) : null];
  return h("li", { class: href ? "tile action" : "tile", "data-testid": testid },
    href ? h("a", { href, class: "tile-link" }, body) : body);
}

function overviewTiles(t, failed) {
  const due = t.overdue + t.soon;
  return h("section", { "aria-labelledby": "glance" },
    h("h2", { id: "glance", class: "visually-hidden", text: tr("overview.glance") }),
    h("ul", { class: "tiles primary", "data-testid": "tiles" },
      tile("tile-lessons", t.lessons, tr("overview.tile_lessons", { n: t.lessons }), null, "#/lessons", "lessons"),
      tile("tile-review", t.review, tr("overview.tile_answers", { n: t.review }), null, "#/review", "review"),
      tile("tile-assignments", due, tr("overview.tile_assignments", { n: due }),
        join(" · ", tr("count.overdue", { n: t.overdue }), tr("count.due_within", { n: t.soon, days: DUE_SOON_DAYS })), "#/assignments", "clock")),
    h("ul", { class: "tiles secondary", "data-testid": "tiles-secondary" },
      tile("tile-classes", t.classes, tr("overview.tile_classes", { n: t.classes })),
      tile("tile-learners", t.learners, tr("overview.tile_learners", { n: t.learners }), tr("overview.counted_once")),
      tile("tile-mastery", t.mastery === null ? "–" : percent(t.mastery), tr("overview.tile_mastery"), t.mastery === null ? tr("overview.no_learners") : null)),
    failed ? h("p", { class: "muted small", role: "status", "data-testid": "tiles-partial" },
      tr("overview.partial", { n: failed })) : null);
}

// The link's name is its visible text and the class's name (WCAG 2.5.3: the name starts with what is shown).
function attentionLink(href, text, className, testid, iconName) {
  return h("li", {}, h("a", { href, class: "badge warn", "aria-label": tr("overview.in_class", { what: text, name: className }), "data-testid": testid },
    icon(iconName), text));
}

function needsAttention(loaded) {
  const rows = loaded.filter((r) => !r.error && (r.lessons || r.review || r.overdue || r.soon))
    .sort((a, b) => (b.lessons + b.review + b.overdue + b.soon) - (a.lessons + a.review + a.overdue + a.soon)
      || a.c.name.localeCompare(b.c.name));
  const heading = h("h2", { id: "attention", text: tr("overview.attention") });
  if (!rows.length) {
    return [heading, h("div", { class: "card", "data-testid": "attention-empty" },
      h("p", {}, h("span", { class: "badge good" }, tr("overview.caught_up")), " ", tr("overview.caught_up_text"))) ];
  }
  return [heading, h("div", { class: "card", "data-testid": "attention" }, h("ul", { class: "attention-list" }, rows.map((r) => {
    const base = `#/class/${enc(r.c.class_id)}`;
    const name = r.c.name;
    const parts = [];
    if (r.lessons) parts.push(attentionLink(`${base}/lessons`, tr("count.lessons_to_approve", { n: r.lessons }), name, "attention-lessons", "lessons"));
    if (r.review) parts.push(attentionLink(`${base}/review`, tr("count.answers_to_review", { n: r.review }), name, "attention-review", "review"));
    if (r.overdue || r.soon) {
      const counts = list([r.overdue ? tr("count.overdue", { n: r.overdue }) : null, r.soon ? tr("count.due_soon", { n: r.soon }) : null]);
      parts.push(attentionLink(`${base}/assignments`, tr("overview.attention_assignments", { counts }), name, "attention-assignments", r.overdue ? "alert" : "clock"));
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
        tr("classcard.failed")));
  }
  const learners = r.board.learners;
  if (!learners.length) {
    return h("li", { class: "card class-card", "data-testid": "class-card", "data-class": r.c.class_id },
      title, h("p", { class: "muted small", "data-testid": "class-card-empty" },
        rich("classcard.empty", {
          link: h("a", { href: `${base}/settings` }, tr("classcard.empty_link")) })));
  }
  const avg = learners.reduce((s, o) => s + (Number(o.average_mastery) || 0), 0) / learners.length;
  const now = learners.filter((o) => LEARNING_NOW.has(o.current_cycle_status)).length;
  const stuck = learners.filter((o) => o.current_cycle_status === "BLOCKED").length;
  const weak = learners.filter((o) => o.weak > 0).length;
  const open = (r.lessons || 0) + (r.review || 0);
  return h("li", { class: "card class-card", "data-testid": "class-card", "data-class": r.c.class_id },
    h("div", { class: "row spread class-card-head" }, title,
      open ? h("a", { href: `${base}/${r.lessons ? "lessons" : "review"}`, class: "badge warn", "aria-label": tr("overview.in_class", { what: tr("count.open_items", { n: open }), name: r.c.name }) },
        tr("count.open_items", { n: open })) : h("span", { class: "badge good" }, tr("classcard.up_to_date"))),
    h("p", { class: "small" }, tr("count.learners", { n: learners.length })),
    h("div", { class: "row spread small" }, h("span", {}, tr("stat.mastery")), h("span", { "data-testid": "class-card-mastery" }, percent(avg))),
    meter(avg),
    h("p", { class: "muted small" }, join(" · ", tr("classcard.now", { n: now }), stuck ? tr("classcard.stopped", { n: stuck }) : null,
      weak ? tr("classcard.weak", { n: weak }) : null)));
}

function classTable(classes) {
  const rows = classes.map((c) => h("tr", { "data-testid": "class-row" },
    h("td", { "data-label": tr("col.class") }, h("a", { href: `#/class/${enc(c.class_id)}` }, c.name)),
    h("td", { class: "small muted", "data-label": tr("col.learners") }, tr("count.learners", { n: c.learners.length })),
    h("td", { class: "small muted", "data-label": tr("col.created") }, fmtDate(c.created_at)),
    h("td", { class: "small", "data-label": tr("approval.title") }, c.lesson_approval
      ? h("span", { class: "badge info" }, tr("approval.on")) : h("span", { class: "badge neutral" }, tr("approval.off")))));
  return h("div", { class: "card", "data-testid": "classes" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, tr("classes.caption")),
    h("thead", {}, h("tr", {}, [tr("col.class"), tr("col.learners"), tr("col.created"), tr("approval.title")].map((t) => h("th", { class: "small", scope: "col" }, t)))),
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
  const heading = h("h2", { id: "recent", text: tr("recent.title") });
  if (!items.length) {
    return [heading, h("div", { class: "card", "data-testid": "recent-empty" },
      h("p", { class: "muted" }, tr("recent.none")))];
  }
  return [heading, h("div", { class: "card", "data-testid": "recent" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, tr("recent.caption")),
    h("thead", {}, h("tr", {}, [tr("col.learner"), tr("col.class"), tr("col.now"), tr("col.last_active")].map((t) => h("th", { class: "small", scope: "col" }, t)))),
    h("tbody", {}, items.map(({ o, c }) => h("tr", { "data-testid": "recent-learner", "data-learner": o.learner_id },
      h("td", { "data-label": tr("col.learner") }, h("a", { href: `#/class/${enc(c.class_id)}/learner/${enc(o.learner_id)}` }, o.display_name)),
      h("td", { class: "small", "data-label": tr("col.class") }, c.name),
      h("td", { "data-label": tr("col.now") }, statusBadge(o.current_cycle_status || o.last_cycle_status)),
      h("td", { class: "small muted", "data-label": tr("col.last_active") }, when(o.last_active_at))))))))];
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
  }, tr("newclass.title"));
  const busiest = loaded.filter((r) => !r.error && (r.lessons || r.review))
    .sort((a, b) => (b.lessons + b.review) - (a.lessons + a.review))[0];
  const go = busiest ? h("a", {
    class: "button", "data-testid": "quick-busiest",
    href: `#/class/${enc(busiest.c.class_id)}/${busiest.lessons ? "lessons" : "review"}`,
  }, tr(busiest.lessons ? "quick.approve" : "quick.review", { name: busiest.c.name })) : null;
  return h("div", { class: "row quick-actions", role: "group", "aria-label": tr("quick.label"), "data-testid": "quick-actions" }, go, newClass);
}

function welcome() {
  return h("div", { class: "card highlight", "data-testid": "classes" },
    h("h2", { id: "classes", text: tr("overview.classes") }),
    h("p", {}, tr("welcome.text")),
    h("ol", { class: "welcome-steps", "data-testid": "welcome-steps" },
      h("li", {}, tr("welcome.step_create")),
      h("li", {}, tr("welcome.step_join")),
      h("li", {}, tr("welcome.step_assign"))));
}

async function renderOverview(opts) {
  const show = painter();
  const gen = app.view;
  show(busy(tr("common.loading")), skeleton(3));
  const notice = h("div", {}); // filled when the plan is read: the Overview never waits for it, nor fails with it
  readPlan().then((plan) => notice.replaceChildren(usedUpNotice(plan, true) || "")).catch(() => null);
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return; // the sign-in is on screen
    return show(h("h1", { text: tr("nav.overview") }), errorBox(err));
  }
  if (!all) return;
  if (!all.classes.length) {
    if (show(pageHeader(null, tr("nav.overview")), notice, welcome(), newClassForm())) painted(opts);
    return;
  }
  const { loaded, totals, failed } = all;
  if (!show(
    pageHeader(tr("overview.eyebrow"), tr("nav.overview"), null, quickActions(loaded)),
    notice,
    overviewTiles(totals, failed.length),
    needsAttention(loaded),
    recentLearners(loaded),
    h("div", { class: "row spread" }, h("h2", { id: "classes", text: tr("overview.classes") }), h("a", { href: "#/classes" }, tr("nav.all_classes"))),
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
  }, feedback, h("label", { for: "class-name", text: tr("newclass.name") }), name,
  h("span", { class: "hint" }, tr("newclass.hint")),
  h("p", {}),
  h("button", { type: "submit", "data-testid": "create-class" }, tr("newclass.create")));
  return h("div", { class: "card", "data-testid": "new-class" }, h("h2", { text: tr("newclass.title") }), form);
}

async function renderClasses(opts) {
  const show = painter();
  const gen = app.view;
  show(busy(tr("classes.loading")), skeleton(3));
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: tr("nav.classes") }), errorBox(err));
  }
  if (!all) return;
  const toForm = () => {
    const input = document.getElementById("class-name");
    input.scrollIntoView({ block: "center" });
    input.focus({ preventScroll: true });
  };
  const header = pageHeader(tr("nav.all_classes"), tr("nav.classes"), all.classes.length
    ? join(" · ", tr("count.classes", { n: all.classes.length }), tr("count.learners", { n: all.totals.learners })) : null,
    all.classes.length ? h("button", { type: "button", class: "secondary", "data-testid": "classes-new", on: { click: toForm } }, tr("newclass.title")) : null);
  const ok = all.classes.length
    ? show(header, h("ul", { class: "class-cards", "data-testid": "class-cards" }, all.loaded.map(classCard)),
      h("h2", { text: tr("classes.list") }), classTable(all.classes), newClassForm())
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
  show(busy(tr("assignments.loading")), skeleton(2));
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: tr("nav.assignments") }), errorBox(err));
  }
  if (!all) return;
  const groups = all.loaded.filter((r) => !r.error);
  const count = groups.reduce((n, r) => n + r.assignments.length, 0);
  const header = pageHeader(tr("nav.all_classes"), tr("nav.assignments"), join(" · ", tr("count.assignments", { n: count }),
    tr("count.overdue", { n: all.totals.overdue }), tr("count.due_within", { n: all.totals.soon, days: DUE_SOON_DAYS })));
  const body = !all.classes.length
    ? emptyState(tr("classes.none_yet"), tr("classes.none_yet_text"), h("a", { class: "button", href: "#/classes" }, tr("classes.go")))
    : groups.map((r) => h("section", { class: "group", "aria-labelledby": `group-${r.c.class_id}`, "data-testid": "assignment-group", "data-class": r.c.class_id },
      h("div", { class: "row spread" }, h("h2", { id: `group-${r.c.class_id}` }, r.c.name),
        h("a", { href: `#/class/${enc(r.c.class_id)}/assignments/new`, "aria-label": tr("assign.new_in", { name: r.c.name }) }, tr("assign.new"))),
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
  return h("div", { class: "row segmented", role: "group", "aria-label": tr("lessons.which") },
    button(!decided, pendingCount === null ? tr("lessons.waiting") : tr("lessons.waiting_count", { n: pendingCount }), "lessons-pending"),
    button(decided, tr("lessons.decided"), "lessons-decided"));
}

async function renderAllLessons(opts) {
  const show = painter();
  const gen = app.view;
  const decided = Boolean(opts.decided);
  show(busy(tr("lessons.loading")), skeleton(2));
  let all;
  try {
    all = await readEveryClass(gen);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: tr("nav.lessons") }), errorBox(err));
  }
  if (!all) return;
  const again = onThisView((more) => renderAllLessons({ ...opts, focus: null, ...more }));
  const ok = all.loaded.filter((r) => !r.error);
  const approvalOn = ok.filter((r) => r.c.lesson_approval || r.pending.length);
  // a class that could not be read may hold lessons: with none found elsewhere, neither "0" nor "off" is known
  const unknown = Boolean(all.failed.length) && !all.totals.lessons;
  const filter = lessonFilter(decided, unknown ? null : all.totals.lessons, (d) => again({ decided: d }));
  const header = pageHeader(tr("nav.all_classes"), tr("nav.lessons"), tr("lessons.text"), filter);
  let body;
  if (unknown && !decided) {
    body = emptyState(tr("lessons.unknown"), ok.length ? tr("lessons.unknown_some") : tr("lessons.unknown_all"), null, "lessons-unknown");
  } else if (!approvalOn.length && !decided) {
    body = emptyState(tr("lessons.off"), tr("lessons.off_everywhere"),
      ok.length ? h("a", { class: "button secondary", href: `#/class/${enc(ok[0].c.class_id)}/settings` }, tr("lessons.settings_of", { name: ok[0].c.name })) : null, "lessons-off");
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
  show(busy(tr("review.loading")), skeleton(2));
  let all;
  try {
    all = await readEveryClass(gen, settled);
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: tr("nav.review") }), errorBox(err));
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
  const header = pageHeader(tr("nav.all_classes"), tr("nav.review"), tr("count.answers_to_review", { n: all.totals.review }), settledToggle(settled, (s) => again({ settled: s })));
  const body = groups.length ? groups.map(({ r, items }) => h("section", { class: "group", "aria-labelledby": `group-${r.c.class_id}`, "data-testid": "review-group", "data-class": r.c.class_id },
    h("div", { class: "row spread" }, h("h2", { id: `group-${r.c.class_id}` }, r.c.name), h("a", { href: `#/class/${enc(r.c.class_id)}/review` }, tr("review.open_class"))),
    uncertainList(items, settled, true, r.c.class_id, () => again({}), (u) => (where.get(u.attempt_id) || []).filter((n) => n !== r.c.name))))
    : uncertainList([], settled, true, null, null);
  if (show(header, reviewIntro(), partialNote(all.failed, "review-partial"), body)) painted(opts);
}

// --- Plan and usage (#/plan) and the plans side by side (#/plans) ---------------------------------------------------

const USAGE_MONTHS = 6;
const UNHEARD = "speech_characters"; // narration is made and counted, but neither app plays it yet: marked as planned
const LOW = 0.2; // an allowance with at most this share left is running low

// The account's plan, or null where plans are switched off. Reads at the same time share one request.
function readPlan() {
  if (app.plans.off) return Promise.resolve(null);
  if (!app.plans.reading) {
    app.plans.reading = api("GET", "/me/plan", undefined, { allow: [404] }).then(({ status, data }) => {
      app.plans.off = status === 404;
      document.getElementById("nav-plan").hidden = app.plans.off;
      return app.plans.off ? null : data;
    }).finally(() => { app.plans.reading = null; });
  }
  return app.plans.reading;
}

// A date of the plan's calendar: its months start and end in UTC, wherever the teacher is.
const planMonth = (iso) => I18N.date(iso, { month: "long", year: "numeric", timeZone: "UTC" });

// What an API refusal because of the plan says: what is used up or locked, until when, and where to read more.
// Null for any other error.
function planRefusal(body) {
  const kind = body && body.error;
  if (kind !== "PlanAllowanceExhausted" && kind !== "PlanFeatureUnavailable") return null;
  const used = kind === "PlanAllowanceExhausted"; // `plan` null: another person's allowance
  return h("div", { class: "notice", role: "alert", "data-testid": "plan-refusal" },
    h("strong", {}, used ? (body.plan ? label("allowance_out", body.allowance) : body.source === "own" ? tr("plans.payer_out") : tr("plans.class_out")) : tr("plans.locked", { feature: label("feature", body.feature) })),
    h("p", {}, used ? [label("allowance_still", body.allowance), " ", tr("plans.again", { date: fmtDate(body.resets_at) })]
      : label("feature_note", body.feature)),
    h("p", {}, h("a", { href: "#/plan" }, tr("plans.see_usage")),
      body.upgrade_available ? [" · ", h("a", { href: "#/plans", "data-testid": "see-plans" }, tr("plans.see_pro"))] : null));
}

// The allowances that are used up, what still works without them and when they start again. On the Overview it links
// to the plan's page; there it offers the comparison, to an account on Free only.
function usedUpNotice(plan, onOverview) {
  const out = plan ? plan.allowances.filter((a) => a.key !== UNHEARD && a.limit !== null && a.remaining <= 0) : [];
  if (!out.length) return null;
  return h("div", { class: "notice plan-notice", role: "status", "data-testid": "used-up" },
    out.map((a) => h("p", { "data-allowance": a.key }, h("strong", {}, label("allowance_out", a.key)), " ", label("allowance_still", a.key))),
    h("p", {}, tr("plans.again", { date: fmtDate(plan.period.end) }), " ",
      onOverview ? h("a", { href: "#/plan", "data-testid": "see-usage" }, tr("plans.see_usage"))
        : plan.plan === "free" ? h("a", { href: "#/plans", "data-testid": "see-plans" }, tr("plans.see_pro")) : null));
}

// One allowance: how much is left, the bar of what is used, and the numbers. Work in progress counts as used. Without
// a limit (null) there is only what was used.
function allowanceCard(a) {
  if (a.limit === null) {
    return h("li", { class: "card allowance", "data-testid": "allowance", "data-allowance": a.key, "data-state": "ok" },
      h("h3", {}, label("allowance", a.key)), h("p", { class: "allowance-left" }, h("span", { class: "tile-value" }, tr("plans.unlimited"))),
      h("p", { class: "muted small" }, tr("plans.used_only", { used: a.used })), h("p", { class: "small" }, label("allowance_about", a.key)));
  }
  const taken = a.used + a.reserved; // more than the limit after a move to a smaller plan
  const share = a.limit ? taken / a.limit : 1;
  const state = a.remaining <= 0 ? "out" : a.remaining <= a.limit * LOW ? "low" : "ok";
  const bar = h("span");
  bar.style.width = `${Math.min(100, Math.round(share * 100))}%`;
  return h("li", { class: "card allowance", "data-testid": "allowance", "data-allowance": a.key, "data-state": state },
    h("div", { class: "row spread" }, h("h3", {}, label("allowance", a.key)),
      a.key === UNHEARD ? h("span", { class: "badge neutral" }, tr("plans.planned"))
        : state === "ok" ? null : h("span", { class: "badge warn" }, state === "out" ? tr("plans.out") : tr("plans.low"))),
    h("p", { class: "allowance-left" }, rich("plans.left", { n: h("span", { class: "tile-value", "data-testid": "remaining" }, I18N.number(a.remaining)) })),
    h("div", { class: state === "ok" ? "meter" : "meter warn", role: "progressbar", "aria-label": label("allowance", a.key),
      "aria-valuemin": 0, "aria-valuemax": a.limit, "aria-valuenow": Math.min(taken, a.limit),
      "aria-valuetext": tr("plans.used", { used: taken, limit: a.limit }) }, bar),
    h("p", { class: "muted small" }, tr("plans.used", { used: taken, limit: a.limit }),
      a.reserved > 0 ? [" · ", h("span", { "data-testid": "reserved" }, tr("plans.reserved", { n: a.reserved }))] : null),
    h("p", { class: "small" }, label("allowance_about", a.key)));
}

// The features as two lists: what this plan has now, and what only Pro has, each with a line that says what it is for.
function featureLists(plan, plans) {
  const mine = plans.find((p) => p.plan === plan.plan);
  const pro = plans.find((p) => p.plan === "pro");
  if (!mine) return null;
  const has = mine.features.filter((f) => f.included && f.status === "available");
  const locked = plan.plan === "free" && pro ? pro.features.filter((f) => f.included && !(mine.features.find((m) => m.key === f.key) || {}).included) : [];
  const item = (f, included) => h("li", { "data-testid": included ? "included" : "locked", "data-feature": f.key },
    included ? icon("check") : null,
    h("div", {}, h("strong", {}, label("feature", f.key)), f.status === "planned" ? [" ", h("span", { class: "badge neutral" }, tr("plans.planned"))] : null,
      h("p", { class: "muted small" }, label("feature_note", f.key))));
  return h("div", { class: "plan-features" },
    h("section", { class: "card", "aria-labelledby": "included-title" }, h("h3", { id: "included-title" }, tr("plans.included")),
      h("ul", { class: "feature-list" }, has.map((f) => item(f, true)))),
    locked.length ? h("section", { class: "card", "aria-labelledby": "locked-title", "data-testid": "locked-features" },
      h("h3", { id: "locked-title" }, tr("plans.only_pro")), h("p", { class: "muted small" }, tr("plans.only_pro_text")),
      h("ul", { class: "feature-list" }, locked.map((f) => item(f, false))),
      h("a", { class: "button secondary", href: "#/plans" }, tr("plans.compare"))) : null);
}

function usageHistory(months) {
  if (!months.length) return emptyState(tr("usage.none"), tr("usage.none_text"), null, "usage-empty");
  const kinds = Object.keys(months[0].usage);
  const head = [tr("usage.month"), tr("usage.plan"), ...kinds.map((k) => label("usage_kind", k))];
  return h("div", { class: "card", "data-testid": "usage-history" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, tr("usage.caption")),
    h("thead", {}, h("tr", {}, head.map((t, i) => h("th", { class: i > 1 ? "small num" : "small", scope: "col" }, t)))),
    h("tbody", {}, months.map((m, i) => h("tr", { "data-testid": "usage-month" },
      h("td", { "data-label": head[0] }, planMonth(m.period.start), i === 0 && new Date(m.period.end) > new Date() ? h("span", { class: "muted small" }, " ", tr("usage.so_far")) : null),
      h("td", { "data-label": head[1] }, label("plan_name", m.plan)),
      kinds.map((k, j) => h("td", { class: "num", "data-label": head[j + 2] }, I18N.number(m.usage[k] || 0)))))))));
}

// The most one student can use of the workspace in a month (null: no limit). Nothing for an account without a workspace.
function studentLimits(limits) {
  if (!limits) return null;
  return [h("h2", {}, tr("plans.each_student")), h("p", { class: "muted intro" }, tr("plans.each_student_text")),
    h("dl", { class: "card student-limits", "data-testid": "student-limits" }, Object.keys(limits).map((k) => h("div", { "data-allowance": k },
      h("dt", {}, label("class_allowance", k)), h("dd", {}, limits[k] === null ? tr("plans.unlimited") : I18N.number(limits[k])))))];
}

// What each student used of the workspace this month. The rows add up to the shared allowance's tutoring: the teacher's
// own, and that of students who left, are rows too.
function usageByStudent(usage) {
  if (!usage.students.length && !usage.teacher_tutoring_actions && !usage.other_students_tutoring_actions) {
    return emptyState(tr("plans.no_students"), tr("plans.no_students_text"), null, "students-empty");
  }
  const kinds = ["tutoring_actions", "lessons"];
  const head = [tr("plans.student"), ...kinds.map((k) => label("class_allowance", k))];
  const row = (name, cells, id) => h("tr", { "data-testid": "student-usage", "data-row": id },
    h("td", { "data-label": head[0] }, name), cells.map((c, i) => h("td", { class: "num", "data-label": head[i + 1] }, c)));
  const cell = (a) => {
    if (!a) return "–";
    const taken = a.used + a.reserved;
    return [a.limit === null ? I18N.number(taken) : tr("plans.used", { used: taken, limit: a.limit }),
      a.limit !== null && a.remaining <= 0 ? [" ", h("span", { class: "badge warn" }, tr("plans.limit_reached"))] : null];
  };
  return h("div", { class: "card", "data-testid": "usage-by-student" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, tr("plans.by_student")),
    h("thead", {}, h("tr", {}, head.map((t, i) => h("th", { class: i ? "small num" : "small", scope: "col" }, t)))),
    h("tbody", {}, usage.students.map((s) => row(s.display_name, kinds.map((k) => cell(s.allowances.find((a) => a.key === k))), "student")),
      usage.teacher_tutoring_actions ? row(tr("plans.by_you"), [I18N.number(usage.teacher_tutoring_actions), "–"], "teacher") : null,
      usage.other_students_tutoring_actions ? row(tr("plans.by_others"), [I18N.number(usage.other_students_tutoring_actions), "–"], "left") : null))));
}

const plansOff = (title) => [pageHeader(null, title), emptyState(tr("plans.off"), tr("plans.off_text"), null, "plans-off")];

async function renderPlan(opts) {
  const show = painter();
  show(busy(tr("common.loading")), skeleton(3));
  let plan, plans, months, students;
  try {
    plan = await readPlan();
    if (plan) {
      // a part that cannot be read leaves the rest of the page: the allowances are what the teacher came for
      const part = (path) => get(path).catch((err) => ({ error: err }));
      [plans, months, students] = await Promise.all([part("/plans"), part(`/me/usage/history?months=${USAGE_MONTHS}`), part("/me/workspace/usage")]);
    }
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: tr("nav.plan") }), errorBox(err));
  }
  if (!plan) return show(plansOff(tr("nav.plan"))) && painted(opts);
  if (show(
    pageHeader(tr("plans.account"), tr("nav.plan"), null, h("a", { class: "button secondary", href: "#/plans", "data-testid": "compare" }, tr("plans.compare"))),
    usedUpNotice(plan, false),
    h("div", { class: "card plan-current", "data-testid": "current-plan" },
      h("div", {}, h("span", { class: "kpi-label" }, tr("plans.current")), h("h2", { "data-testid": "plan-name" }, label("plan_name", plan.plan)),
        h("p", { class: "muted" }, label("plan_text", plan.plan))),
      h("div", {}, h("span", { class: "kpi-label" }, tr("plans.renews")), h("p", { "data-testid": "renews" }, fmtDate(plan.period.end)),
        h("p", { class: "muted small" }, tr("plans.renews_text")))),
    h("h2", {}, tr("plans.this_month")),
    h("p", { class: "muted intro", "data-testid": "own-allowance" }, tr("plans.own")),
    h("ul", { class: "allowances", "data-testid": "allowances" }, plan.allowances.map(allowanceCard)),
    studentLimits(plan.student_limits),
    h("h2", {}, tr("plans.by_student")),
    h("p", { class: "muted intro" }, tr("plans.by_student_text")),
    students.error ? errorBox(students.error) : usageByStudent(students),
    h("h2", {}, tr("plans.features")),
    plans.error ? errorBox(plans.error) : featureLists(plan, plans),
    h("h2", {}, tr("usage.title")),
    months.error ? errorBox(months.error) : usageHistory(months))) painted(opts);
}

// A plan's cell: a tick, a dash or "planned", each with words for a screen reader.
function featureCell(f) {
  if (!f || !f.included) return [h("span", { class: "muted", "aria-hidden": "true" }, "–"), h("span", { class: "visually-hidden" }, tr("plans.no"))];
  if (f.status === "planned") return h("span", { class: "badge neutral" }, tr("plans.planned"));
  return [h("span", { class: "tick" }, icon("check")), h("span", { class: "visually-hidden" }, tr("plans.yes"))];
}

async function renderPlans(opts) {
  const show = painter();
  show(busy(tr("common.loading")), skeleton(2));
  let plan, plans;
  try {
    plan = await readPlan();
    plans = plan ? await get("/plans") : null;
  } catch (err) {
    if (err.status === 401) return;
    return show(h("h1", { text: tr("plans.title") }), errorBox(err));
  }
  if (!plan) return show(plansOff(tr("plans.title"))) && painted(opts);
  const open = plans.filter((p) => p.status === "available"); // a plan that is only planned (School) is not offered
  const keys = (pick) => [...new Set(open.flatMap(pick))];
  const allowances = keys((p) => Object.keys(p.limits));
  const shares = keys((p) => Object.keys(p.student_limits));
  const features = keys((p) => p.features.filter((f) => f.included).map((f) => f.key)); // the API lists School's too
  const group = (title) => h("tr", { class: "plan-group" }, h("th", { scope: "rowgroup", colspan: open.length + 1 }, title));
  if (show(
    crumbs([[tr("nav.plan"), "#/plan"]], tr("plans.title")),
    pageHeader(null, tr("plans.title"), tr("plans.text")),
    h("p", { class: "muted intro", "data-testid": "own-allowance" }, tr("plans.own")),
    h("div", { class: "card plan-table", "data-testid": "plan-table" }, h("table", {},
      h("caption", { class: "visually-hidden" }, tr("plans.title")),
      h("thead", {}, h("tr", {}, h("td", {}), open.map((p) => h("th", { scope: "col", "data-plan": p.plan },
        h("span", { class: "plan-name" }, label("plan_name", p.plan)),
        p.plan === plan.plan ? h("span", { class: "badge", "data-testid": "your-plan" }, tr("plans.yours")) : null)))),
      h("tbody", {}, group(tr("plans.each_month")), allowances.map((k) => h("tr", { "data-allowance": k },
        h("th", { scope: "row" }, label("allowance", k),
          k === UNHEARD ? [" ", h("span", { class: "badge neutral" }, tr("plans.planned")), h("span", { class: "muted small" }, label("allowance_about", k))] : null),
        open.map((p) => h("td", { class: "plan-limit" }, p.limits[k] === null ? tr("plans.unlimited") : I18N.number(p.limits[k] || 0)))))),
      h("tbody", {}, group(tr("plans.each_student")), shares.map((k) => h("tr", { "data-share": k },
        h("th", { scope: "row" }, label("class_allowance", k)),
        open.map((p) => h("td", { class: "plan-limit" }, p.student_limits[k] === null ? tr("plans.unlimited") : I18N.number(p.student_limits[k])))))),
      h("tbody", {}, group(tr("plans.features")), features.map((k) => h("tr", { "data-feature": k },
        h("th", { scope: "row" }, label("feature", k), h("span", { class: "muted small" }, label("feature_note", k))),
        open.map((p) => h("td", {}, featureCell(p.features.find((f) => f.key === k))))))))),
    plan.plan === "free" ? h("div", { class: "card", "data-testid": "pro-status" }, h("h2", {}, tr("plans.get_pro")), h("p", {}, tr("plans.get_pro_text"))) : null,
    h("p", { class: "muted small" }, tr("plans.keep")))) painted(opts);
}

function reviewIntro() {
  return h("p", { class: "muted small intro" }, tr("review.intro"));
}

function settledToggle(settled, change) {
  return h("label", { class: "choice small" },
    h("input", { type: "checkbox", checked: settled, "data-testid": "show-settled", on: { change: (e) => change(e.target.checked) } }),
    tr("review.show_settled"));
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

function kpi(name, value, extra, testid) {
  return h("li", { class: "kpi", "data-testid": testid || null },
    h("span", { class: "kpi-label" }, name), h("span", { class: "kpi-value" }, value), extra || null);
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
    ? h("a", { href: `${base}/review`, class: "badge warn", "data-testid": "review-count" }, tr("count.to_review", { n: board.uncertain_open }))
    : h("span", { class: "badge good", "data-testid": "review-count" }, tr("class.nothing_to_review"));
  const tab = (key, text, testid) => h("li", {}, h("a", {
    href: key ? `${base}/${key}` : base, "data-testid": testid, "aria-current": (section || null) === key ? "page" : null,
  }, text));
  return [
    crumbs([[tr("nav.classes"), "#/classes"]], board.name),
    pageHeader(tr("col.class"), board.name, join(" · ", tr("count.learners", { n: learners.length }), tr("class.updated", { when: I18N.relative(board.as_of) }))),
    h("ul", { class: "kpis", "data-testid": "class-summary" },
      kpi(tr("nav.learners"), String(learners.length)),
      kpi(tr("stat.mastery"), avg === null ? "–" : percent(avg)),
      kpi(tr("class.open_assignments"), String(open), overdue ? h("span", { class: "badge bad" }, tr("count.overdue", { n: overdue })) : null),
      app.lessonsOn[classId] ? kpi(tr("class.lessons_waiting"), String(pending.length)) : null,
      kpi(tr("class.answers"), String(board.uncertain_open), reviewBadge)),
    h("nav", { class: "tabs", "aria-label": tr("class.sections"), "data-testid": "class-tabs" }, h("ul", {},
      tab(null, tr("nav.learners"), "tab-roster"), tab("assignments", tr("nav.assignments"), "tab-assignments"),
      app.lessonsOn[classId] ? tab("lessons", tr("nav.lessons"), "tab-lessons") : null,
      tab("review", tr("nav.review"), "tab-review"), tab("settings", tr("nav.settings"), "tab-settings")))];
}

async function renderClass(classId, opts = {}) {
  const show = painter();
  const section = opts.section || null;
  show(busy(tr("class.loading")));
  let d, courses = [], decided = [];
  try {
    d = await loadClass(classId, opts.settled);
    if (section === "assignments") courses = await get("/courses").catch(() => []);
    if (section === "lessons" && opts.decided) decided = await decidedLessons(classId);
  } catch (err) {
    if (err.status === 401) return;
    return show(crumbs([[tr("nav.classes"), "#/classes"]], tr("col.class")), h("h1", { text: tr("col.class") }),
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
  name: [tr("roster.sort_name"), (a, b) => a.display_name.localeCompare(b.display_name)],
  progress: [tr("col.goal_progress"), (a, b) => goalPercent(b) - goalPercent(a)],
  mastery: [tr("col.mastery"), (a, b) => (b.average_mastery || 0) - (a.average_mastery || 0)],
  weak: [tr("col.weak"), (a, b) => (b.weak || 0) - (a.weak || 0)],
  active: [tr("col.last_active"), (a, b) => new Date(b.last_active_at || 0) - new Date(a.last_active_at || 0)],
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
  const heading = h("h2", { id: "learners", text: tr("nav.learners") });
  if (!learners.length) {
    return [code ? joinCodeCard(code) : null, heading, h("div", { "data-testid": "roster" },
      emptyState(tr("roster.none"), tr("roster.none_text"),
        h("a", { class: "button secondary", href: `#/class/${enc(classId)}/settings` }, tr("roster.code_settings"))))];
  }
  const tbody = h("tbody");
  const count = h("p", { class: "muted small", role: "status", "data-testid": "roster-count" });
  const fill = () => {
    const [, cmp] = ROSTER_SORTS[app.roster.sort] || ROSTER_SORTS.name;
    const rows = learners.filter((o) => !app.roster.attention || needsLook(o)).sort(cmp);
    tbody.replaceChildren(...rows.map(learnerRow.bind(null, classId)));
    I18N.text(count, app.roster.attention ? tr("roster.need_look", { some: rows.length, n: learners.length }) : tr("count.learners", { n: learners.length }));
  };
  const sort = h("select", { id: "roster-sort", "data-testid": "roster-sort", on: { change: (e) => { app.roster.sort = e.target.value; fill(); } } },
    Object.entries(ROSTER_SORTS).map(([key, [name]]) => h("option", { value: key, selected: key === app.roster.sort }, name)));
  const filter = h("input", { type: "checkbox", checked: app.roster.attention, "data-testid": "roster-filter",
    on: { change: (e) => { app.roster.attention = e.target.checked; fill(); } } });
  fill();
  return [code ? joinCodeCard(code) : null,
    h("div", { class: "row spread section-head" }, heading,
      h("div", { class: "row toolbar" },
        h("label", { class: "choice small" }, filter, tr("roster.filter")),
        h("label", { class: "inline small", for: "roster-sort" }, tr("roster.sort")), sort)),
    count,
    h("div", { class: "card", "data-testid": "roster" }, h("div", { class: "table-wrap" },
      h("table", { class: "stack" },
        h("caption", { class: "visually-hidden" }, tr("roster.caption")),
        h("thead", {}, h("tr", {}, ["learner", "goal_progress", "mastery", "weak", "due_review", "now", "last_active", "review"].map((c) => tr(`col.${c}`))
          .map((t) => h("th", { class: "small", scope: "col" }, t)))),
        tbody)))];
}

function learnerRow(classId, o) {
  const goal = mainGoal(o);
  const goalCell = !goal ? h("span", { class: "muted small" }, tr("roster.no_goal"))
    : !goal.planned ? h("span", { class: "small" }, h("span", { text: goal.title }), h("br"), h("span", { class: "muted" }, tr("roster.no_path")))
      : h("div", { class: "small" }, h("span", { text: goal.title }), meter(goal.percent_complete / 100, goal.goal_complete),
        h("span", { class: "muted" }, tr("count.objectives", { done: goal.objectives_mastered, n: goal.objectives_required })));
  return h("tr", { "data-testid": "learner-row", "data-learner": o.learner_id },
    h("td", { "data-label": tr("col.learner") }, h("a", { href: `#/class/${enc(classId)}/learner/${enc(o.learner_id)}`, "data-testid": "learner-link" }, o.display_name)),
    h("td", { class: "goal-cell", "data-label": tr("col.goal_progress") }, goalCell),
    h("td", { "data-label": tr("col.mastery") }, percent(o.average_mastery)),
    h("td", { "data-label": tr("col.weak") }, o.weak ? h("span", { class: "badge bad" }, String(o.weak)) : "0"),
    h("td", { "data-label": tr("col.due_review") }, o.due_for_review ? h("span", { class: "badge warn" }, String(o.due_for_review)) : "0"),
    h("td", { "data-label": tr("col.now") }, statusBadge(o.current_cycle_status || o.last_cycle_status)),
    h("td", { class: "small muted", "data-label": tr("col.last_active") }, when(o.last_active_at) || tr("roster.never")),
    h("td", { "data-label": tr("col.review") }, o.uncertain_open ? h("span", { class: "badge warn", "data-testid": "learner-review" }, String(o.uncertain_open)) : "0"));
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
          title: tr("joincode.new_title"), confirm: tr("joincode.new_confirm"),
          text: tr("joincode.new_text") });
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
  }, tr("joincode.new"));
  return [h("h2", { id: "settings", text: tr("nav.settings") }),
    approvalCard(classId, info, again),
    code ? joinCodeCard(code) : null,
    h("div", { class: "card", "data-testid": "join-settings" },
      h("h3", { text: tr("joincode.title") }),
      h("p", { class: "muted small" }, tr("joincode.text")),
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
          I18N.text(status, tr("joincode.copied"));
        } catch (_) { // no clipboard here (an insecure origin, a refusal): select the code to copy by hand
          const range = document.createRange();
          range.selectNodeContents(code);
          window.getSelection().removeAllRanges();
          window.getSelection().addRange(range);
          I18N.text(status, tr("joincode.selected"));
        }
      },
    },
  }, icon("copy"), tr("joincode.copy"));
  return h("div", { class: "card highlight", "data-testid": "join-code-card" },
    h("span", { class: "eyebrow" }, tr("joincode.once")),
    h("h3", { text: tr("joincode.title") }),
    h("div", { class: "row" }, code, copy, status),
    h("p", { class: "muted small" }, tr("joincode.give")));
}

// --- class assignments (Important item 3) ------------------------------------------------------------------------

const ASSIGNMENT_BADGES = {
  COMPLETED: "badge good", IN_PROGRESS: "badge info", NOT_STARTED: "badge neutral", OVERDUE: "badge bad",
  NOT_ASSIGNED: "badge warn", CANCELLED: "badge neutral",
};

function assignmentBadge(status) {
  return h("span", { class: ASSIGNMENT_BADGES[status] || "badge", "data-testid": "assignment-status" }, label("tassignment", status));
}

function assignmentState(a) {
  return a.status === "CANCELLED" ? assignmentBadge("CANCELLED")
    : a.overdue ? h("span", { class: "badge bad" }, tr("assign.past_due")) : h("span", { class: "badge info" }, tr("assign.open"));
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
  return join(" · ", tr("assign.completed", { done: t.completed, n: t.learners }), t.overdue ? tr("dist.OVERDUE", { n: t.overdue }) : null,
    t.not_assigned ? tr("assign.not_assigned", { n: t.not_assigned }) : null);
}

// An assignment of a whole level: "spanish · level A2".
const levelTarget = (a) => join(" · ", subjectLabel(a.domain), tr("assign.level", { level: a.target_level }));

function assignmentList(classId, items) {
  if (!items.length) {
    return h("div", { class: "card", "data-testid": "assignments" }, h("p", { class: "muted" },
      tr("assign.none")));
  }
  return h("div", { class: "card", "data-testid": "assignments" }, h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", { class: "visually-hidden" }, tr("assign.caption")),
    h("thead", {}, h("tr", {}, [tr("col.assignment"), tr("col.due"), tr("col.status"), tr("col.completed")].map((t) => h("th", { class: "small", scope: "col" }, t)))),
    h("tbody", {}, items.map((a) => h("tr", { "data-testid": "assignment-row", "data-assignment": a.assignment_id },
      h("td", { "data-label": tr("col.assignment") }, h("a", { href: `#/class/${enc(classId)}/assignment/${enc(a.assignment_id)}`, "data-testid": "assignment-link" }, a.title),
        h("div", { class: "muted small" }, a.topics.length ? list(a.topics) : levelTarget(a))),
      h("td", { class: "small", "data-label": tr("col.due") }, h("span", { "data-testid": "assignment-due" }, when(a.due_at, "tdue.when"))),
      h("td", { "data-label": tr("col.status") }, assignmentState(a)),
      h("td", { class: "small", "data-label": tr("col.completed") },
        meter(a.totals.learners ? a.totals.completed / a.totals.learners : 0, a.totals.learners > 0 && a.totals.completed >= a.totals.learners),
        h("span", { class: "muted", "data-testid": "assignment-totals" }, assignmentTotals(a.totals)))))))));
}

// What a create did, above the list: who has the assignment now, and what they do next. `not_assigned`: on the
// roster, but the course no longer has the topics (D12). An empty class has nobody.
function createdNotice(classId, a) {
  const { learners, not_assigned: without } = a.totals;
  const given = learners - without;
  return h("div", { class: "notice info assign-next", id: "assignment-created", role: "status", tabindex: "-1", "data-testid": "assignment-created" },
    h("strong", {}, rich("created.title", {
      assignment: h("a", { href: `#/class/${enc(classId)}/assignment/${enc(a.assignment_id)}` }, a.title) })),
    without ? h("p", { "data-testid": "created-without" }, tr("created.without", { n: without })) : null,
    given ? [h("p", { "data-testid": "created-count" }, tr("created.count", { n: given, date: fmtDate(a.due_at) })),
        h("p", {}, tr("created.next"), " ", PLAN_FIRST)]
      : learners ? null : [h("p", { "data-testid": "created-count" }, tr("created.empty")),
        h("p", {}, tr("created.empty_next", { date: fmtDate(a.due_at) }))]);
}

// It names the student app's own page and buttons, through their keys.
const PLAN_FIRST = tr("assign.plan_first", { today: tr("nav.today"), plan: tr("plan.button"), start: tr("next.start") });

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
  }, tr("assign.new"));
  return [h("div", { class: "row spread section-head" }, h("h2", { id: "assignments", text: tr("nav.assignments") }), toggle),
    notice, form, list];
}

// What assigning `level` of course `c` covers: every skill of the subject up to it, as the API resolves it (so other
// courses of the subject count too). No number when another course has levels that this one cannot put in order.
function levelScope(courses, c, level) {
  const upTo = c.levels.slice(0, c.levels.indexOf(level) + 1);
  const lower = upTo.slice(0, -1);
  const same = courses.filter((o) => o.subject === c.subject);
  if (same.some((o) => o.framework === c.framework && o.levels.some((l) => !c.levels.includes(l)))) {
    return tr("scope.every", { level, subject: subjectLabel(c.subject) });
  }
  const skills = same.reduce((n, o) => n + upTo.reduce((m, l) => m + (o.concepts_per_level[l] || 0), 0), 0);
  const levels = lower.length > 1 ? tr("list.and", { items: list(lower.slice(0, -1)), last: lower[lower.length - 1] }) : lower[0];
  return lower.length ? tr("scope.includes", { level, levels, n: skills }) : tr("scope.lowest", { level, n: skills });
}

// The languages an assignment can be taught in (the API's TeachingLanguage): not the interface's, which offers more.
const TEACHING_LANGUAGES = ["en", "es"];

// `done(view)` after a new assignment was created; `sending()` when one is about to be submitted;
// `refresh()` when the class turned out to have an assignment that the list may not show yet.
function newAssignmentForm(classId, courses, done, sending, refresh) {
  const feedback = h("div", { id: "assignment-feedback", class: "form-feedback" }); // next to the button, so it is seen on a phone too
  const title = h("input", { type: "text", id: "assignment-title", maxlength: 200, required: true, "data-testid": "assignment-title" });
  const description = h("textarea", { id: "assignment-description", maxlength: 2000, rows: 2, "data-testid": "assignment-description" });
  const due = h("input", { type: "datetime-local", id: "assignment-due", required: true, value: defaultDue(), "data-testid": "assignment-due-input" });
  const targets = h("div", { "data-testid": "assignment-targets" });
  const kind = h("select", { id: "assignment-kind", "data-testid": "assignment-kind" },
    h("option", { value: "topics" }, tr("form.kind_topics")), h("option", { value: "level" }, tr("form.kind_level")));
  let subject;
  if (courses.length) {
    subject = h("select", { id: "assignment-subject", "data-testid": "assignment-subject" },
      courses.map((c) => h("option", { value: c.subject }, tr("form.course_option", { title: c.title, subject: subjectLabel(c.subject) }))));
  } else {
    subject = h("input", { type: "text", id: "assignment-subject", maxlength: 128, required: true, "data-testid": "assignment-subject" });
  }
  const language = h("select", { id: "assignment-language", "aria-describedby": "assignment-language-hint", "data-testid": "assignment-language" },
    TEACHING_LANGUAGES.map((code) => h("option", { value: code }, I18N.languageName(code))));
  const course = () => courses.find((c) => c.subject === subject.value) || null;
  const fillTargets = () => {
    const c = course();
    if (kind.value === "level") {
      const caption = h("label", { for: "assignment-level", text: tr("form.level") });
      if (!c) {
        return targets.replaceChildren(caption, h("input", { type: "text", id: "assignment-level", maxlength: 32, "data-testid": "assignment-level" }));
      }
      const scope = h("span", { class: "hint", id: "assignment-level-scope", "aria-live": "polite", "data-testid": "assignment-level-scope" });
      const level = h("select", {
        id: "assignment-level", "aria-describedby": scope.id, "data-testid": "assignment-level",
        on: { change: () => { I18N.text(scope, levelScope(courses, c, level.value)); } },
      }, c.levels.map((l) => h("option", { value: l }, l)));
      I18N.text(scope, levelScope(courses, c, level.value));
      targets.replaceChildren(caption, level, scope);
    } else if (c) {
      const boxes = c.topics.map((t) => h("label", { class: "choice" }, h("input", { type: "checkbox", value: t, "data-testid": "assignment-topic" }), t));
      const all = h("input", {
        type: "checkbox", "data-testid": "assignment-topics-all",
        on: { change: (e) => boxes.forEach((b) => { b.querySelector("input").checked = e.target.checked; }) },
      });
      targets.replaceChildren(h("fieldset", { class: "topics" }, h("legend", { class: "small" }, tr("col.topics")),
        h("label", { class: "choice small select-all" }, all, tr("form.select_all")), h("div", { class: "topic-grid" }, boxes)));
    } else {
      targets.replaceChildren(h("label", { for: "assignment-topics", text: tr("form.topics_typed") }),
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
    check(title, Boolean(body.title), tr("form.need_title"));
    check(subject, Boolean(body.domain), tr("form.need_course"));
    check(targets.querySelector("fieldset, select, input"), Boolean(body.target_level || (body.topics && body.topics.length)),
      tr(kind.value === "level" ? "form.need_level" : "form.need_topic"));
    check(due, when > Date.now(), tr(isNaN(when) ? "form.need_due" : "server.due_passed"));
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
          teaching_language: language.value,
          due_at: isNaN(when) ? null : when.toISOString() };
        if (kind.value === "level") {
          body.target_level = targets.querySelector("#assignment-level").value.trim();
          if (course()) body.framework_id = course().framework;
        } else {
          const boxes = [...targets.querySelectorAll("input[data-testid=assignment-topic]:checked")].map((b) => b.value);
          const typed = targets.querySelector("#assignment-topics");
          body.topics = typed ? typed.value.split(/[,，]/).map((t) => t.trim()).filter(Boolean) : boxes;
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
            rich("form.duplicate", { assignment: h("a", { href: `#/class/${enc(classId)}/assignment/${enc(data.assignment_id)}` }, data.title) },
              { date: fmtDate(data.due_at) })));
          button.disabled = false;
          refresh().catch(() => {}); // made in another tab, or by an earlier try whose answer was lost
        } catch (err) {
          say(errorBox(err));
          button.disabled = false;
        }
      },
    },
  }, h("label", { for: "assignment-title", text: tr("form.title") }), title,
  h("label", { for: "assignment-description", text: tr("form.instructions") }), description,
  h("div", { class: "form-grid" },
    h("div", {}, h("label", { for: "assignment-subject", text: tr("goalform.course") }), subject),
    h("div", {}, h("label", { for: "assignment-kind", text: tr("form.kind") }), kind)),
  targets,
  h("label", { for: "assignment-language", text: tr("form.language") }), language,
  h("span", { class: "hint", id: "assignment-language-hint" }, tr("form.language_hint")),
  h("label", { for: "assignment-due", text: tr("form.due") }), due,
  h("span", { class: "hint" }, tr("form.due_hint")),
  h("section", { class: "notice info small assign-next", "aria-labelledby": "assignment-after", "data-testid": "assignment-explained" },
    h("h4", { id: "assignment-after" }, tr("after.title")),
    h("ul", {},
      h("li", {}, tr("after.notify")),
      h("li", {}, PLAN_FIRST),
      h("li", {}, tr("after.completed")),
      h("li", {}, tr("after.approval")),
      h("li", {}, tr("after.fixed")))),
  feedback,
  h("button", { type: "submit", "data-testid": "create-assignment" }, tr("form.assign")));
  return h("div", { class: "card", "data-testid": "new-assignment" }, h("h3", { text: tr("assign.new") }), form);
}

// How the learners stand on an assignment: one bar split by status, and its legend.
function distribution(learners) {
  const order = ["COMPLETED", "IN_PROGRESS", "NOT_STARTED", "OVERDUE", "NOT_ASSIGNED", "CANCELLED"];
  const counts = order.map((s) => [s, learners.filter((l) => l.status === s).length]).filter(([, n]) => n);
  if (!learners.length) return null;
  const bar = h("div", { class: "dist", role: "img", "aria-label": list(counts.map(([s, n]) => tr(`dist.${s}`, { n }))) },
    counts.map(([s, n]) => {
      const seg = h("span", { class: `dist-${s.toLowerCase()}` });
      seg.style.width = `${(n / learners.length) * 100}%`;
      return seg;
    }));
  return h("div", { "data-testid": "assignment-distribution" }, bar,
    h("ul", { class: "dist-legend small" }, counts.map(([s, n]) => h("li", {}, h("span", { class: `dot dist-${s.toLowerCase()}` }), tr(`dist.${s}`, { n })))));
}

async function renderAssignment(classId, assignmentId, opts = {}) {
  const show = painter();
  show(busy(tr("common.loading")));
  const up = () => [[tr("nav.classes"), "#/classes"], [app.classNames[classId] || tr("col.class"), `#/class/${enc(classId)}`],
    [tr("nav.assignments"), `#/class/${enc(classId)}/assignments`]];
  let detail;
  try {
    [detail] = await Promise.all([get(`/classes/${enc(classId)}/assignments/${enc(assignmentId)}`), knowClass(classId)]);
  } catch (err) {
    if (err.status === 401) return;
    return show(crumbs(up(), tr("col.assignment")), h("h1", { text: tr("col.assignment") }), errorBox(err));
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
  }, h("label", { for: "change-due", text: tr("form.due") }), due,
  h("span", { class: "hint" }, tr("assign.due_hint")),
  h("p", {}),
  h("button", { type: "submit", class: "secondary", "data-testid": "change-due" }, tr("assign.change_due")));
  const cancel = h("button", {
    type: "button", class: "danger", "data-testid": "cancel-assignment",
    on: {
      click: async () => {
        const ok = await confirmDialog({
          title: tr("assign.cancel_title"), confirm: tr("assign.cancel"), danger: true,
          text: tr("assign.cancel_text") });
        if (!ok) return;
        try {
          await post(`/classes/${enc(classId)}/assignments/${enc(assignmentId)}/cancel`);
          again();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, tr("assign.cancel"));
  const rows = detail.learners.map((l) => h("tr", { "data-testid": "assignment-learner", "data-learner": l.learner_id },
    h("td", { "data-label": tr("col.learner") }, h("a", { href: `#/class/${enc(classId)}/learner/${enc(l.learner_id)}` }, l.display_name),
      l.source === "joined" ? h("div", { class: "muted small" }, tr("assign.joined")) : null),
    h("td", { "data-label": tr("col.status") }, assignmentBadge(l.status), l.paused ? h("span", { class: "badge neutral", "data-testid": "paused" }, tr("tgoal.PAUSED")) : null,
      l.completed_late ? h("span", { class: "badge warn", "data-testid": "completed-late" }, tr("assign.late")) : null),
    h("td", { class: "small", "data-label": tr("col.progress") }, l.planned ? [meter(l.percent_complete / 100, l.status === "COMPLETED"),
      h("span", { class: "muted" }, tr("count.objectives", { done: l.objectives_mastered, n: l.objectives_required }))]
      : h("span", { class: "muted" }, tr(l.status === "NOT_ASSIGNED" ? "assign.topics_gone" : "assign.no_path"))),
    h("td", { class: "small muted", "data-label": tr("col.topics") }, l.topics.map((t) => `${t.topic}: ${t.mastered}/${t.total}`).join(" · ")),
    h("td", { class: "small muted", "data-label": tr("col.completed") }, l.completed_at ? when(l.completed_at, "assign.completed_when") : "")));
  if (!show(crumbs(up(), a.title),
    pageHeader(tr("col.assignment"), a.title, null, !open ? assignmentBadge("CANCELLED") : assignmentState(a)),
    h("div", { class: "card", "data-testid": "assignment-summary" },
      a.description ? h("p", { text: a.description }) : null,
      h("p", { class: "small" }, a.topics.length ? tr("assign.topics", { topics: list(a.topics) }) : levelTarget(a)),
      h("p", { class: "small", "data-testid": "assignment-language" }, a.teaching_language
        ? tr("assign.language", { language: I18N.languageName(a.teaching_language) }) : tr("assign.language_own")),
      h("p", { class: "small", "data-testid": "assignment-due" }, when(a.due_at, "tdue.when"), h("span", { class: "muted" }, " · ", fmtDate(a.due_at))),
      h("p", { class: "muted small", "data-testid": "assignment-totals" }, assignmentTotals(a.totals)),
      distribution(detail.learners)),
    feedback,
    open ? h("div", { class: "card split" }, change, h("div", { class: "danger-zone" },
      h("h3", { text: tr("common.cancel") }), h("p", { class: "muted small" }, tr("assign.cancel_hint")), cancel)) : null,
    h("h2", { text: tr("nav.learners") }),
    h("div", { class: "card", "data-testid": "assignment-learners" }, rows.length
      ? h("div", { class: "table-wrap" }, h("table", { class: "stack" },
        h("thead", {}, h("tr", {}, ["learner", "status", "progress", "topics", "completed"].map((c) => tr(`col.${c}`)).map((t) => h("th", { class: "small", scope: "col" }, t)))),
        h("tbody", {}, rows)))
      : h("p", { class: "muted" }, tr("assign.no_learners"))))) return;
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
    h("h3", { text: tr("approval.title") }),
    h("label", { class: "choice" }, box, tr("approval.label")),
    h("p", { class: "muted small" }, tr("approval.text")), feedback);
}

function lessonsView(d, opts, decided, again) {
  const { classId, info, pending } = d;
  const heading = h("h2", { id: "lessons", text: tr("nav.lessons") });
  const filter = lessonFilter(Boolean(opts.decided), pending.length, (v) => again({ decided: v }));
  const head = h("div", { class: "row spread section-head" }, heading, filter);
  if (opts.decided) return [head, decidedList([{ classId, name: null, items: decided }])];
  if (!info.lesson_approval && !pending.length) {
    return [head, emptyState(tr("lessons.off"), tr("lessons.off_text"),
      h("a", { class: "button secondary", href: `#/class/${enc(classId)}/settings` }, tr("lessons.open_settings")), "lessons-off")];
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
    return h("div", { class: "card", "data-testid": "pending-lessons" }, h("p", { class: "muted" }, tr("lessons.none")));
  }
  const desktop = window.matchMedia(DESKTOP);
  const pane = h("div", { class: "lesson-pane idle", "data-testid": "lesson-preview", "aria-live": "polite" },
    h("p", { class: "muted small" }, tr("lessons.choose", { preview: tr("lessons.preview") })));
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
    pane.replaceChildren(busy(tr("lesson.loading")));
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

// The states of a lesson that is not ready, each with a badge (`unready.*`) and why it cannot be decided
// (`unready_why.*`). Any other is a task still on its way: "being prepared" (a failed or cancelled one stays listed:
// issue #60).
const NOT_READY = new Set(["FAILED", "CANCELLED", "PAUSED", "WAITING"]);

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
  const unready = NOT_READY.has(l.task_status) ? l.task_status : "PREPARING";
  const title = h("strong", { "data-testid": "decision-lesson", text: l.topic });
  const decide = (verb) => async () => {
    const wide = window.matchMedia(DESKTOP).matches;
    const which = { lesson: title.textContent, name: l.display_name };
    let note = null;
    if (verb === "reject") {
      const answer = await confirmDialog({
        title: wide ? tr("reject.title") : tr("reject.title_named", which), confirm: tr("reject.confirm"), danger: true,
        note: tr("reject.note"), draft: kept, text: tr("reject.text") });
      if (!answer) return;
      note = answer.note;
    } else if (!wide) {
      const answer = await confirmDialog({
        title: tr("approve.title_named", which), confirm: tr("approve.confirm"),
        text: tr("approve.text", { date: fmtDate(l.requested_at), name: l.display_name }) });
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
      kept.feedback.replaceChildren(h("p", { class: "hint", role: "status" }, verb === "approve" ? tr("lessons.you_approved") : tr("lessons.you_rejected")));
      done();
    } catch (err) { // the note is kept for the next try
      kept.error = err;
      kept.sending = false;
      kept.show();
      if (document.activeElement === document.body && pressed.isConnected) pressed.focus({ preventScroll: true });
    }
  };
  const approve = h("button", { type: "button", class: "sm", disabled: !ready, "data-testid": "approve", on: { click: decide("approve") } }, tr("lessons.approve"));
  const reject = h("button", { type: "button", class: "secondary sm", disabled: !ready, "data-testid": "reject", on: { click: decide("reject") } }, tr("lessons.reject"));
  const buttons = h("div", { class: "row" },
    h("button", { type: "button", class: "secondary sm", disabled: !ready, "data-testid": "preview", on: { click: open } }, tr("lessons.preview")));
  const item = h("div", { class: "card pending-lesson", "data-testid": "pending-lesson", "data-task": l.task_id },
    h("div", { class: "row spread" }, h("strong", { text: l.topic }), ready ? h("span", { class: "badge warn" }, tr("lessons.waiting_you"))
      : h("span", { class: unready === "FAILED" ? "badge bad" : "badge neutral" }, tr(`unready.${unready}`))),
    h("p", { class: "muted small" }, join(" · ", l.display_name, l.subject ? subjectLabel(l.subject) : null), " · ", when(l.requested_at, "lessons.requested")),
    ready ? null : h("p", { class: "hint" }, tr(`unready_why.${unready}`)),
    buttons, feedback);
  if (ready) {
    kept.feedback = feedback;
    kept.buttons = [approve, reject];
    kept.show();
  }
  const first = h("p", { class: "hint" }, tr("lessons.open_first"));
  const names = `decision-${l.task_id}`;
  const row = h("div", { class: "row" });
  const decision = h("div", { class: "decide", role: "group", "aria-labelledby": names, "data-testid": "lesson-decision", "data-task": l.task_id },
    h("p", { id: names }, h("span", { class: "small decide-label" }, tr("decision.label")),
      rich("decision.which", { lesson: title, name: h("strong", { "data-testid": "decision-learner", text: l.display_name }) })),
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
    for (const el of [item, decision]) I18N.painted(el); // the language may have changed while a part was off the page
  };
  return { item, place, name: (text) => { title.textContent = text || l.topic; } };
}

// Decided lessons (approved or rejected), newest decision first, with the teacher's note.
function decidedList(groups) {
  const shown = groups.filter((g) => g.error || g.items.length);
  if (!shown.length) {
    return h("div", { "data-testid": "decided-lessons" }, emptyState(tr("decided.none"), tr("decided.none_text")));
  }
  return h("div", { "data-testid": "decided-lessons" }, shown.map((g) => [
    g.name ? h("h2", { class: "group-title" }, h("a", { href: `#/class/${enc(g.classId)}/lessons` }, g.name)) : null,
    g.error ? errorBox(g.error) : h("ul", { class: "card decided" }, g.items.map((l) => h("li", { "data-testid": "decided-lesson", "data-task": l.task_id },
      h("div", { class: "row spread" }, h("strong", { text: l.topic }),
        l.status === "APPROVED" ? h("span", { class: "badge good" }, tr("decided.approved")) : h("span", { class: "badge bad" }, tr("decided.rejected"))),
      h("p", { class: "muted small" }, join(" · ", l.display_name, l.subject ? subjectLabel(l.subject) : null), " · ", when(l.decided_at, "decided.when")),
      l.note ? h("p", { class: "note small", "data-testid": "decided-note" }, h("span", { class: "who" }, tr("decided.note")), h("span", { text: l.note })) : null)))]));
}

// What a course or a person wrote, under a page in the interface's language: where the API does not say which language
// it is in, `lang=""` says just that to a screen reader, instead of claiming the interface's.
const UNKNOWN = "";

function readingNode(r) {
  const lang = r.language || UNKNOWN;
  const parts = [h("span", { class: "eyebrow" }, tr("lessons.preview")), r.title ? h("h3", { lang, text: r.title }) : h("h3", { text: tr("step.LESSON") })];
  (r.introduction || []).forEach((p) => parts.push(h("p", { lang, text: p })));
  (r.sections || []).forEach((s) => {
    if (s.heading) parts.push(h("h4", { lang, text: s.heading }));
    (s.paragraphs || []).forEach((p) => parts.push(h("p", { lang, text: p })));
    if (s.examples && s.examples.length) parts.push(h("ul", { class: "plain small", lang }, s.examples.map((e) => h("li", { text: e }))));
    if (s.analogy) parts.push(h("p", { class: "muted", lang, text: s.analogy }));
  });
  (r.summary || []).forEach((p) => parts.push(h("p", { class: "muted", lang, text: p })));
  if (r.withheld) parts.push(h("p", { class: "muted small" }, tr("reading.withheld", { n: r.withheld })));
  return h("div", { class: "reading" }, parts);
}

// --- answers the grader could not decide ---------------------------------------------------------------------------

const OVERRIDES = ["CORRECT", "PARTIAL", "INCORRECT"];

function overrideButtons(classId, u, done) {
  const feedback = h("div");
  const buttons = OVERRIDES.map((outcome) => h("button", {
    type: "button", class: "secondary sm", "data-testid": `override-${outcome.toLowerCase()}`,
    on: {
      click: async () => {
        const ok = await confirmDialog({
          title: tr("override.title", { outcome: label("outcome", outcome) }), confirm: label("override.confirm", outcome),
          text: tr("override.text") });
        if (!ok) return;
        try {
          await post(`/classes/${enc(classId)}/attempts/${enc(u.attempt_id)}/override`, { outcome });
          done();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, label("outcome", outcome)));
  return h("div", { class: "decide" }, h("span", { class: "small decide-label" }, tr("override.yours")),
    h("div", { class: "row decide-buttons", role: "group", "aria-label": tr("override.group") }, buttons), feedback);
}

function reviewView(d, opts, again) {
  return [h("div", { class: "row spread section-head" }, h("h2", { id: "review", text: tr("review.title") }),
    settledToggle(Boolean(opts.settled), (s) => again({ settled: s }))),
  reviewIntro(),
  uncertainList(d.uncertain, Boolean(opts.settled), true, d.classId, () => again({}))];
}

function uncertainList(items, settled, withLearner, classId, done, alsoIn) {
  if (!items.length) {
    return h("div", { class: "card", "data-testid": "uncertain" }, h("p", { class: "muted" },
      tr(settled ? "review.none_ever" : "review.none")));
  }
  return h("div", { class: "review-list", "data-testid": "uncertain" }, items.map((u) => {
    const also = alsoIn ? alsoIn(u) : [];
    return h("div", { class: "card review-card", "data-testid": "uncertain-item" },
      h("div", { class: "row spread" },
        h("strong", { text: withLearner ? u.display_name : u.concept_name }),
        u.override ? h("span", { class: "badge good", "data-testid": "overridden" }, tr("review.marked", { outcome: label("outcome", u.override.outcome) }))
          : u.resolved ? h("span", { class: "badge good" }, tr("review.settled")) : h("span", { class: "badge warn" }, tr("review.open"))),
      h("p", { class: "muted small" }, join(" · ", withLearner ? u.concept_name : null, label("source", u.source),
        tr("review.attempt", { number: u.attempt_number })), " · ", when(u.submitted_at),
      also.length ? [" · ", tr("review.also_in", { names: list(also) })] : null),
      h("p", { class: "question-text", lang: UNKNOWN, text: u.prompt }),
      u.choices.length ? h("ul", { class: "plain small", lang: UNKNOWN }, u.choices.map((c) => h("li", { text: c }))) : null,
      h("div", { class: "answer" }, h("span", { class: "who" }, tr("review.answer")), h("span", { "data-testid": "learner-answer", lang: UNKNOWN, text: u.learner_answer })),
      u.later_attempts && !u.resolved ? h("p", { class: "muted small" }, tr("review.later", { n: u.later_attempts })) : null,
      !u.resolved && classId ? overrideButtons(classId, u, done) : null);
  }));
}

// --- one learner of the class --------------------------------------------------------------------------------------

async function renderLearner(classId, learnerId, opts = {}) {
  const show = painter();
  show(busy(tr("common.loading")));
  const L = `/learners/${enc(learnerId)}`;
  const up = () => [[tr("nav.classes"), "#/classes"], [app.classNames[classId] || tr("col.class"), `#/class/${enc(classId)}`]];
  let profile, progress, goals, cycles, uncertain;
  try {
    [profile, progress, goals, cycles, uncertain] = await Promise.all([get(L), get(`${L}/progress`), get(`${L}/goals`),
      get(`${L}/learning-cycles`), get(`/classes/${enc(classId)}/uncertain-grades?include_resolved=true`), knowClass(classId)]);
  } catch (err) {
    if (err.status === 401) return;
    return show(crumbs(up(), tr("col.learner")), h("h1", { text: tr("col.learner") }), errorBox(err));
  }
  const curricula = await Promise.all(goals.filter((g) => g.status !== "CANCELLED").map((g) =>
    api("GET", `/goals/${enc(g.goal_id)}/curriculum`, undefined, { allow: [404] })
      .then((r) => [g, r.status === 404 ? null : r.data]).catch(() => [g, null])));
  const mastered = new Set(progress.mastered), weak = new Set(progress.weak), due = new Set(progress.due_for_review);
  const concepts = Object.values(profile.concepts).sort((a, b) => a.mastery - b.mastery || a.name.localeCompare(b.name));
  const standing = (id) => (mastered.has(id) ? h("span", { class: "badge good" }, tr("tobjective.MASTERED"))
    : weak.has(id) ? h("span", { class: "badge bad" }, tr("learner.weak")) : h("span", { class: "badge neutral" }, tr("learner.developing")));
  const mine = uncertain.filter((u) => u.learner_id === learnerId);
  const open = mine.filter((u) => !u.resolved).length;
  const recent = cycles.slice().sort((a, b) => (a.created_at < b.created_at ? 1 : -1)).slice(0, 10);
  const name = profile.display_name || learnerId;
  const nodes = [crumbs(up(), name),
    pageHeader(tr("col.learner"), name, recent.length ? when(recent[0].created_at, "learner.last_session") : tr("learner.no_sessions")),
    h("div", { class: "card", "data-testid": "learner-summary" },
      h("ul", { class: "kpis flat" },
        kpi(tr("stat.mastery"), percent(progress.average_mastery), meter(progress.average_mastery)),
        kpi(tr("learner.lessons"), String(progress.lessons_completed)),
        kpi(tr("learner.checks"), String(progress.assessments_taken)),
        kpi(tr("learner.to_review"), String(open), open ? h("span", { class: "badge warn" }, tr("learner.listed")) : null)),
      h("p", { class: "muted small" }, join(" · ", tr("learner.count_mastered", { n: progress.mastered.length }),
        tr("learner.count_weak", { n: progress.weak.length }), tr("learner.count_due", { n: progress.due_for_review.length })))),
    h("h2", { text: tr("learner.concepts") }),
    h("div", { class: "card", "data-testid": "concepts" }, concepts.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("caption", { class: "visually-hidden" }, tr("learner.concepts_caption")),
      h("tbody", {}, concepts.map((c) => h("tr", {},
        h("td", {}, h("div", { text: c.name }), meter(c.mastery, mastered.has(c.concept_id))),
        h("td", { class: "small" }, standing(c.concept_id), due.has(c.concept_id) ? h("span", { class: "badge warn" }, tr("learner.due")) : null),
        h("td", { class: "small muted" }, tr("count.answers", { n: c.evidence_count })))))))
      : h("p", { class: "muted" }, tr("learner.no_evidence"))),
    h("h2", { text: tr("learning.goals") })];
  for (const [g, cur] of curricula) {
    const card = h("div", { class: "card", "data-testid": "learner-goal" },
      h("div", { class: "row spread" }, h("h3", { text: g.title }), h("span", { class: g.status === "COMPLETED" ? "badge good" : "badge" }, label("tgoal", g.status))),
      h("p", { class: "muted small" }, join(" · ", g.domain ? subjectLabel(g.domain) : null, g.target_level,
        g.target_date ? tr("goals.by", { date: fmtDate(g.target_date) }) : null)));
    if (!cur) card.append(h("p", { class: "muted small" }, tr("learner.no_path")));
    else {
      const p = cur.progress;
      card.append(meter(p.percent_complete / 100, p.goal_complete), h("p", { class: "small muted" }, tr("learner.objectives_mastered", { done: p.mastered, n: p.required })),
        h("div", { class: "table-wrap" }, h("table", {}, h("tbody", {}, cur.objectives.map((o) => h("tr", {},
          h("td", {}, h("div", { text: o.name }), meter(o.current_mastery / (o.target_mastery || 1), o.status === "MASTERED")),
          h("td", { class: "small" }, label("tobjective", o.status))))))));
    }
    nodes.push(card);
  }
  if (!curricula.length) nodes.push(h("div", { class: "card" }, h("p", { class: "muted" }, tr("learner.no_goal"))));
  nodes.push(h("h2", { text: tr("learner.sessions") }), h("div", { class: "card", "data-testid": "learner-cycles" }, recent.length
    ? h("div", { class: "table-wrap" }, h("table", {}, h("tbody", {}, recent.map((c) => h("tr", {},
      h("td", { class: "small muted" }, when(c.created_at)),
      h("td", { text: c.action.objective_description || label("taction", c.action.action) }),
      h("td", {}, statusBadge(c.status)))))))
    : h("p", { class: "muted" }, tr("learner.no_sessions_yet"))));
  nodes.push(h("h2", { id: "learner-review", text: tr("review.title") }), uncertainList(mine, true, false, classId,
    onThisView(() => renderLearner(classId, learnerId, { focus: null }))));
  if (show(nodes)) painted(opts);
}

document.addEventListener("DOMContentLoaded", boot);
