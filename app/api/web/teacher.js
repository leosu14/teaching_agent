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
cancelled, and each learner's progress on it read. The Overview (`#/`, PR #83) is the landing page: the same class
reads for every class of the teacher (no route of its own), totalled, with links to the class pages' sections. */
"use strict";

const TOKEN_KEY = "ta.token";
const SOURCE_LABELS = { api: "Assessment", teaching_session: "Practice session", evaluation: "Check" };
const STATUS_LABELS = {
  RUNNING: "working", WAITING: "waiting for the learner", BLOCKED: "stopped, can resume",
  COMPLETED: "completed", FAILED: "failed", CANCELLED: "cancelled",
};
const ERROR_MESSAGES = {
  401: "Your sign-in has expired. Reload the page to sign in again.",
  403: "This needs a teacher account.",
  404: "That could not be found, or it is not one of your classes.",
  422: "That was not accepted. Check what you entered and try again.",
};

// classOnScreen: the class whose page is painted (a sidebar section link then only scrolls); classNames and lessonsOn:
// what the class pages already read, for the sidebar (it never asks the API for anything of its own).
const app = { me: null, view: 0, classOnScreen: null, classNames: {}, lessonsOn: {} };

// The class page's sections the sidebar (and the "N to review" badge) link to: `#/class/{id}/{section}`. The value is
// the id of the section's heading on the class page.
const SECTIONS = { assignments: "assignments", lessons: "lessons", review: "review" };
const isSection = (name) => typeof name === "string" && Object.hasOwn(SECTIONS, name);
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
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function show(...nodes) {
  document.getElementById("main").replaceChildren(...nodes.flat().filter(Boolean));
  window.scrollTo(0, 0);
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
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d) ? "" : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function store(key, value) {
  try {
    if (value === undefined) return window.sessionStorage.getItem(key);
    if (value === null) window.sessionStorage.removeItem(key);
    else window.sessionStorage.setItem(key, value);
  } catch (_) { /* storage can be unavailable: the page still works for this load */ }
  return null;
}

function statusBadge(status) {
  if (!status) return h("span", { class: "muted small" }, "no sessions yet");
  const cls = status === "COMPLETED" ? "badge good" : status === "FAILED" ? "badge bad"
    : status === "BLOCKED" ? "badge warn" : "badge";
  return h("span", { class: cls }, STATUS_LABELS[status] || status.toLowerCase());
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
  return { status: response.status, data };
}

const get = (path) => api("GET", path).then((r) => r.data);
const post = (path, body) => api("POST", path, body).then((r) => r.data);
const patch = (path, body) => api("PATCH", path, body).then((r) => r.data);
const enc = encodeURIComponent;

// --- start: who is this ----------------------------------------------------------------------------------------------

async function boot() {
  document.getElementById("sign-out").addEventListener("click", () => {
    store(TOKEN_KEY, null);
    location.hash = "#/";
    location.reload();
  });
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

function wireShell() {
  const nav = document.getElementById("nav");
  document.getElementById("menu-toggle").addEventListener("click", () => setMenu(!menuOpen()));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && menuOpen()) setMenu(false, !window.matchMedia(DESKTOP).matches);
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
  // A link to where the teacher already is changes no hash, so no route: on the painted class page it still moves
  // to its section (the sidebar's links, the "N to review" badge), after the teacher scrolled away.
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest('a[href^="#/"]');
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (!app.classOnScreen || decodeURIComponent(a.hash) !== decodeURIComponent(location.hash)) return;
    e.preventDefault();
    route();
  });
  // The skip link moves focus without touching the hash: the hash is the page's route.
  document.getElementById("skip-link").addEventListener("click", (e) => {
    e.preventDefault();
    document.getElementById("main").focus();
  });
}

function navLink(href, text, testid, current) {
  return h("li", {}, h("a", {
    href, "data-testid": testid, class: current ? "active" : null, "aria-current": current || null,
  }, text));
}

// The sidebar follows the route: "Overview" on the Overview; inside a class (its page, a learner, an assignment) the class's
// own links, the one for where the teacher is marked `aria-current` ("page" for that page, "true" for its parent).
function renderNav(page, classId, sub, section) {
  const classes = document.querySelector('#nav a[data-nav="classes"]');
  const onList = page !== "class" || !classId;
  classes.classList.toggle("active", onList);
  if (onList) classes.setAttribute("aria-current", "page");
  else classes.removeAttribute("aria-current");
  const group = document.getElementById("nav-class");
  if (onList) {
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
      navLink(base, "Roster", "nav-roster", !sub && !section ? "page" : sub === "learner" ? "true" : null),
      navLink(`${base}/assignments`, "Assignments", "nav-assignments", at("assignments") || (sub === "assignment" ? "true" : null)),
      app.lessonsOn[classId] ? navLink(`${base}/lessons`, "Lessons to approve", "nav-lessons", at("lessons")) : null,
      navLink(`${base}/review`, "Answers to review", "nav-review", at("review"))));
  group.hidden = false;
}

// Bring a section of the painted class page into view and move focus to its heading (no section: the page's top).
function goToSection(section) {
  // with lesson approval off and nothing waiting there is no lessons section: its setting is the place
  const target = section ? document.getElementById(SECTIONS[section])
    || (section === "lessons" ? document.querySelector('[data-testid="approval-setting"]') : null)
    : document.querySelector("main h1");
  if (!target) return;
  if (!section) window.scrollTo(0, 0);
  target.setAttribute("tabindex", "-1");
  target.focus({ preventScroll: Boolean(!section) });
  if (section) target.scrollIntoView({ block: "start" });
}

// --- routing -------------------------------------------------------------------------------------------------------

// `#/class/{id}/{sub}/{item}`; a section is `#/class/{id}/{section}` with nothing after it
function parseHash() {
  const [page, classId, sub, item] = (location.hash.replace(/^#\/?/, "") || "").split("/").map(decodeURIComponent);
  const section = page === "class" && classId && isSection(sub) && item === undefined ? sub : null;
  return { page, classId, sub: section ? undefined : sub, item, section };
}

function route() {
  if (!app.me) return;
  const { page, classId, sub, item: learnerId, section } = parseHash();
  setMenu(false);
  renderNav(page, classId, sub, section);
  // the class's page is already painted: a section link (or "Roster") only moves within it
  if (page === "class" && classId && app.classOnScreen === classId && (section || sub === undefined)) {
    return goToSection(section);
  }
  app.view += 1;
  app.classOnScreen = null;
  if (page === "class" && classId && sub === "learner" && learnerId) return renderLearner(classId, learnerId);
  if (page === "class" && classId && sub === "assignment" && learnerId) return renderAssignment(classId, learnerId);
  if (page === "class" && classId) return renderClass(classId, { section });
  return renderOverview();
}

// --- the Overview (#/): every class at a glance, what is waiting, recent learners, the class list and a new class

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

// One class's reads for the Overview (the class page's own GETs); a failure is this class's alone. The open
// UNCERTAIN grades and the pending lessons are read as lists, not only counted, so that a learner in two of the
// teacher's classes counts once in the totals (one answer, one decision, wherever it is made).
async function overviewOf(c) {
  const id = enc(c.class_id);
  try {
    const [board, pending, assignments, uncertain] = await Promise.all([
      get(`/classes/${id}/dashboard`), get(`/classes/${id}/lessons?status=PENDING`), get(`/classes/${id}/assignments`),
      get(`/classes/${id}/uncertain-grades`)]);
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
  const lessons = new Set(), answers = new Set();
  const t = { classes: classes.length, learners: learners.size, overdue: 0, soon: 0 };
  for (const r of loaded) {
    if (r.error) continue;
    for (const l of r.pending) lessons.add(l.task_id);
    for (const u of r.uncertain) if (!u.resolved) answers.add(u.attempt_id);
    t.overdue += r.overdue;
    t.soon += r.soon;
  }
  return { ...t, lessons: lessons.size, review: answers.size };
}

function tile(testid, value, label, note) {
  return h("li", { class: "tile", "data-testid": testid },
    h("span", { class: "tile-value", "data-testid": "tile-value" }, String(value)),
    h("span", { class: "tile-label" }, label),
    note ? h("span", { class: "tile-note muted small" }, note) : null);
}

function overviewTiles(t, failed) {
  return h("section", { "aria-labelledby": "glance" },
    h("h2", { id: "glance", class: "visually-hidden", text: "At a glance" }),
    h("ul", { class: "tiles", "data-testid": "tiles" },
      tile("tile-classes", t.classes, t.classes === 1 ? "class" : "classes"),
      tile("tile-learners", t.learners, t.learners === 1 ? "learner" : "learners", "each counted once"),
      tile("tile-lessons", t.lessons, t.lessons === 1 ? "lesson to approve" : "lessons to approve"),
      tile("tile-review", t.review, t.review === 1 ? "answer to review" : "answers to review"),
      tile("tile-assignments", t.overdue + t.soon,
        `${t.overdue + t.soon === 1 ? "assignment" : "assignments"} overdue or due soon`,
        `${t.overdue} overdue · ${t.soon} due in ${DUE_SOON_DAYS} days`)),
    failed ? h("p", { class: "muted small", role: "status", "data-testid": "tiles-partial" },
      `The lesson, answer and assignment counts leave out ${plural(failed, "class")} that could not be loaded.`) : null);
}

// The link's name is its visible text and the class's name (WCAG 2.5.3: the name starts with what is shown).
function attentionLink(href, text, className, testid) {
  return h("li", {}, h("a", { href, class: "badge warn", "aria-label": `${text} in ${className}`, "data-testid": testid }, text));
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
    if (r.lessons) parts.push(attentionLink(`${base}/lessons`, `${plural(r.lessons, "lesson")} to approve`, name, "attention-lessons"));
    if (r.review) parts.push(attentionLink(`${base}/review`, `${plural(r.review, "answer")} to review`, name, "attention-review"));
    if (r.overdue || r.soon) {
      const text = [r.overdue ? `${r.overdue} overdue` : null, r.soon ? `${r.soon} due soon` : null].filter(Boolean).join(", ");
      parts.push(attentionLink(`${base}/assignments`, `Assignments: ${text}`, name, "attention-assignments"));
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
        "No learners yet. Share the class's join code: they enter it in the student app. Lost the code? Make a new one on ",
        h("a", { href: base }, "the class page"), "."));
  }
  const avg = learners.reduce((s, o) => s + (Number(o.average_mastery) || 0), 0) / learners.length;
  const now = learners.filter((o) => LEARNING_NOW.has(o.current_cycle_status)).length;
  const stuck = learners.filter((o) => o.current_cycle_status === "BLOCKED").length;
  const weak = learners.filter((o) => o.weak > 0).length;
  return h("li", { class: "card class-card", "data-testid": "class-card", "data-class": r.c.class_id },
    title,
    h("p", { class: "small" }, plural(learners.length, "learner")),
    h("div", { class: "row spread small" }, h("span", {}, "Average mastery"), h("span", { "data-testid": "class-card-mastery" }, percent(avg))),
    meter(avg),
    h("p", { class: "muted small" }, [`${now} learning now`, stuck ? `${stuck} stopped` : null,
      weak ? `${weak} with concepts that need work` : null].filter(Boolean).join(" · ")));
}

function classTable(classes) {
  const rows = classes.map((c) => h("tr", { "data-testid": "class-row" },
    h("td", {}, h("a", { href: `#/class/${enc(c.class_id)}` }, c.name)),
    h("td", { class: "small muted" }, plural(c.learners.length, "learner")),
    h("td", { class: "small muted" }, fmtDate(c.created_at))));
  return h("div", { class: "card", "data-testid": "classes" }, h("div", { class: "table-wrap" }, h("table", {},
    h("caption", { class: "visually-hidden" }, "Every class, with its learners and the date it was made"),
    h("thead", {}, h("tr", {}, ["Class", "Learners", "Created"].map((t) => h("th", { class: "small", scope: "col" }, t)))),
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
  return [heading, h("div", { class: "card", "data-testid": "recent" }, h("div", { class: "table-wrap" }, h("table", {},
    h("caption", { class: "visually-hidden" }, "Learners by their latest activity, newest first"),
    h("thead", {}, h("tr", {}, ["Learner", "Class", "Now", "Last active"].map((t) => h("th", { class: "small", scope: "col" }, t)))),
    h("tbody", {}, items.map(({ o, c }) => h("tr", { "data-testid": "recent-learner", "data-learner": o.learner_id },
      h("td", {}, h("a", { href: `#/class/${enc(c.class_id)}/learner/${enc(o.learner_id)}` }, o.display_name)),
      h("td", { class: "small" }, c.name),
      h("td", {}, statusBadge(o.current_cycle_status || o.last_cycle_status)),
      h("td", { class: "small muted" }, fmtDate(o.last_active_at))))))))];
}

// The quick actions: a new class (the form below), and the class with the most waiting, when there is one.
function quickActions(loaded) {
  const newClass = h("button", {
    type: "button", class: "secondary", "data-testid": "quick-new-class",
    on: {
      click: () => {
        const input = document.getElementById("class-name");
        input.scrollIntoView({ block: "center" });
        input.focus({ preventScroll: true });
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

async function renderOverview() {
  const show = painter();
  const gen = app.view;
  show(busy("Loading…"));
  let classes;
  try {
    classes = await get("/classes");
  } catch (err) {
    if (err.status === 401) return; // the sign-in is on screen
    return show(h("h1", { text: "Overview" }), errorBox(err));
  }
  for (const c of classes) {
    app.classNames[c.class_id] = c.name;
    if (c.lesson_approval) app.lessonsOn[c.class_id] = true;
  }
  if (!classes.length) {
    return show(h("h1", { text: "Overview" }), welcome(), newClassForm());
  }
  const now = Date.now();
  const loaded = (await mapLimit(classes, OVERVIEW_PARALLEL, overviewOf, () => gen !== app.view))
    .map((r) => withCounts(r, now));
  if (gen !== app.view) return;
  if (loaded.some((r) => r.error && r.error.status === 401)) return; // the sign-in is on screen
  for (const r of loaded) if (!r.error) app.lessonsOn[r.c.class_id] = Boolean(r.c.lesson_approval || r.pending.length);
  const totals = overviewSummary(classes, loaded);
  const failed = loaded.filter((r) => r.error).length;
  show(
    h("div", { class: "row spread" }, h("h1", { text: "Overview" }), quickActions(loaded)),
    overviewTiles(totals, failed),
    needsAttention(loaded),
    recentLearners(loaded),
    h("h2", { id: "classes", text: "Your classes" }),
    h("ul", { class: "class-cards", "data-testid": "class-cards" }, loaded.map(classCard)),
    classTable(classes),
    newClassForm());
}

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
  }, feedback, h("label", { for: "class-name", text: "Class name" }), name, h("p", {}),
  h("button", { type: "submit", "data-testid": "create-class" }, "Create class"));
  return h("div", { class: "card" }, h("h2", { text: "New class" }), form);
}

function joinCodeCard(made) {
  return h("div", { class: "card highlight", "data-testid": "join-code-card" },
    h("h3", { text: "Join code" }),
    h("p", { class: "code", "data-testid": "join-code" }, made.join_code),
    h("p", { class: "muted small" },
      "Give this code to your learners: they enter it in the student app to join, which lets you see their progress. " +
      "It is shown only now. If you lose it, make a new one (the old one stops working)."));
}

// --- one class: the roster at a glance and the grades to review ----------------------------------------------------

async function renderClass(classId, opts = {}) {
  const show = painter();
  app.classOnScreen = null; // until this paint: a section link meanwhile loads the page again
  show(busy("Loading the class…"));
  // a section is where this route lands; a repaint after a change (the callbacks below) stays where the teacher is
  const section = opts.section;
  opts = { settled: Boolean(opts.settled) };
  const settled = opts.settled;
  let board, uncertain, info, pending, assignments, courses;
  try {
    [board, uncertain, info, pending, assignments, courses] = await Promise.all([
      get(`/classes/${enc(classId)}/dashboard`),
      get(`/classes/${enc(classId)}/uncertain-grades${settled ? "?include_resolved=true" : ""}`),
      get(`/classes/${enc(classId)}`),
      get(`/classes/${enc(classId)}/lessons?status=PENDING`),
      get(`/classes/${enc(classId)}/assignments`),
      get("/courses").catch(() => [])]);
  } catch (err) {
    return show(h("p", {}, h("a", { href: "#/" }, "← Overview")), h("h1", { text: "Class" }), errorBox(err));
  }
  const code = app.joinCode && app.joinCode.class_id === classId ? app.joinCode : null;
  app.joinCode = null;
  const rotate = h("button", {
    type: "button", class: "secondary", "data-testid": "rotate-code",
    on: {
      click: async () => {
        if (!window.confirm("Make a new join code? The current code stops working; learners already in the class stay.")) return;
        rotate.disabled = true;
        try {
          app.joinCode = await post(`/classes/${enc(classId)}/join-code`);
          renderClass(classId, opts);
        } catch (err) {
          rotate.disabled = false;
          rotate.after(errorBox(err));
        }
      },
    },
  }, "New join code");
  const learners = board.learners;
  const summary = h("div", { class: "card", "data-testid": "class-summary" },
    h("div", { class: "row spread" },
      h("span", {}, plural(learners.length, "learner")),
      h("span", {}, board.uncertain_open
        ? h("a", { href: `#/class/${enc(classId)}/review`, class: "badge warn", "data-testid": "review-count" }, `${board.uncertain_open} to review`)
        : h("span", { class: "badge good", "data-testid": "review-count" }, "nothing to review"))),
    h("p", { class: "muted small" }, `As of ${fmtDate(board.as_of)}`));
  const roster = learners.length ? h("div", { class: "card", "data-testid": "roster" }, h("div", { class: "table-wrap" },
    h("table", {},
      h("thead", {}, h("tr", {}, ["Learner", "Goal progress", "Mastery", "Needs work", "Due", "Now", "Last active", "Review"]
        .map((t) => h("th", { class: "small" }, t)))),
      h("tbody", {}, learners.map(learnerRow.bind(null, classId))))))
    : h("div", { class: "card", "data-testid": "roster" }, h("p", { class: "muted" },
      "No learners yet. They join with the class's join code in the student app."));
  const toggle = h("label", { class: "choice small" },
    h("input", { type: "checkbox", checked: settled, "data-testid": "show-settled",
      on: { change: (e) => renderClass(classId, { settled: e.target.checked }) } }),
    "Also show answers a later attempt settled");
  app.classNames[classId] = board.name;
  app.lessonsOn[classId] = Boolean(info.lesson_approval || pending.length);
  const painted = show(h("p", {}, h("a", { href: "#/" }, "← Overview")),
    h("div", { class: "row spread" }, h("h1", { text: board.name }), rotate),
    code ? joinCodeCard(code) : null,
    summary, roster,
    h("h2", { id: "assignments", text: "Assignments" }),
    assignmentList(classId, assignments),
    newAssignmentForm(classId, courses, () => renderClass(classId, opts)),
    approvalCard(classId, info, opts),
    info.lesson_approval || pending.length ? h("h2", { id: "lessons", text: "Lessons to approve" }) : null,
    info.lesson_approval || pending.length ? pendingLessons(classId, pending, opts) : null,
    h("h2", { id: "review", text: "Answers to review" }),
    h("p", { class: "muted small" },
      "The grader could not decide these answers, so they did not count for or against the learner. Learners may answer again; " +
      "a later graded answer settles one."),
    toggle,
    uncertainList(uncertain, settled, true, classId, () => renderClass(classId, opts)));
  if (!painted) return;
  app.classOnScreen = classId;
  const now = parseHash();
  renderNav(now.page, now.classId, now.sub, now.section); // now with the class's name and, if on, its lessons link
  if (section) goToSection(section);
}

// --- class assignments (Important item 3) ------------------------------------------------------------------------

const ASSIGNMENT_STATUS = {
  COMPLETED: ["badge good", "completed"], IN_PROGRESS: ["badge", "in progress"], NOT_STARTED: ["badge", "not started"],
  OVERDUE: ["badge bad", "overdue"], NOT_ASSIGNED: ["badge warn", "not assigned"], CANCELLED: ["badge", "cancelled"],
};

function assignmentBadge(status) {
  const [cls, label] = ASSIGNMENT_STATUS[status] || ["badge", String(status).toLowerCase()];
  return h("span", { class: cls, "data-testid": "assignment-status" }, label);
}

// A deadline the teacher picks in their own time zone; the API is sent the instant, in UTC.
function localInput(iso) {
  const d = iso ? new Date(iso) : new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function defaultDue() {
  const d = new Date();
  d.setDate(d.getDate() + 7);
  d.setHours(23, 59, 0, 0);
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
      "No assignments yet. Assign course topics or a level, with a due date, to the whole class below."));
  }
  return h("div", { class: "card", "data-testid": "assignments" }, h("div", { class: "table-wrap" }, h("table", {},
    h("tbody", {}, items.map((a) => h("tr", { "data-testid": "assignment-row", "data-assignment": a.assignment_id },
      h("td", {}, h("a", { href: `#/class/${enc(classId)}/assignment/${enc(a.assignment_id)}`, "data-testid": "assignment-link" }, a.title),
        h("div", { class: "muted small" }, a.topics.length ? a.topics.join(", ") : `${a.domain} · level ${a.target_level}`)),
      h("td", { class: "small" }, h("span", { "data-testid": "assignment-due" }, `Due ${fmtDate(a.due_at)}`)),
      h("td", {}, a.status === "CANCELLED" ? assignmentBadge("CANCELLED")
        : a.overdue ? h("span", { class: "badge bad" }, "past due") : h("span", { class: "badge" }, "open")),
      h("td", { class: "small muted", "data-testid": "assignment-totals" }, assignmentTotals(a.totals))))))));
}

function newAssignmentForm(classId, courses, done) {
  const feedback = h("div");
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
      targets.replaceChildren(h("label", { for: "assignment-level", text: "Level" }), c
        ? h("select", { id: "assignment-level", "data-testid": "assignment-level" }, c.levels.map((l) => h("option", { value: l }, l)))
        : h("input", { type: "text", id: "assignment-level", maxlength: 32, "data-testid": "assignment-level" }));
    } else if (c) {
      targets.replaceChildren(h("p", { class: "small" }, "Topics"),
        c.topics.map((t) => h("label", { class: "choice" }, h("input", { type: "checkbox", value: t, "data-testid": "assignment-topic" }), t)));
    } else {
      targets.replaceChildren(h("label", { for: "assignment-topics", text: "Topics (separated by commas)" }),
        h("input", { type: "text", id: "assignment-topics", maxlength: 2000, "data-testid": "assignment-topics" }));
    }
  };
  kind.addEventListener("change", fillTargets);
  if (courses.length) subject.addEventListener("change", fillTargets); // a course's own topics and levels
  fillTargets();
  const form = h("form", {
    on: {
      submit: async (e) => {
        e.preventDefault();
        const button = form.querySelector("button[type=submit]");
        const when = new Date(due.value); // read in the teacher's own time zone
        if (!title.value.trim() || isNaN(when)) return;
        const body = { title: title.value.trim(), description: description.value.trim(), domain: subject.value.trim(),
          due_at: when.toISOString() };
        if (kind.value === "level") {
          body.target_level = targets.querySelector("#assignment-level").value.trim();
          if (course()) body.framework_id = course().framework;
        } else {
          const boxes = [...targets.querySelectorAll("input[type=checkbox]:checked")].map((b) => b.value);
          const typed = targets.querySelector("#assignment-topics");
          body.topics = typed ? typed.value.split(",").map((t) => t.trim()).filter(Boolean) : boxes;
        }
        button.disabled = true;
        try {
          await post(`/classes/${enc(classId)}/assignments`, body);
          done();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
          button.disabled = false;
        }
      },
    },
  }, feedback,
  h("label", { for: "assignment-title", text: "Title" }), title,
  h("label", { for: "assignment-description", text: "Instructions (optional)" }), description,
  h("label", { for: "assignment-subject", text: "Course" }), subject,
  h("label", { for: "assignment-kind", text: "Assign" }), kind, targets,
  h("label", { for: "assignment-due", text: "Due (your time)" }), due,
  h("p", { class: "muted small" }, "Every learner in the class gets it as a goal, and so does anyone who joins later, with this due date. " +
    "Past the due date it shows as overdue; nothing is locked or cancelled."),
  h("button", { type: "submit", "data-testid": "create-assignment" }, "Assign to the class"));
  return h("div", { class: "card", "data-testid": "new-assignment" }, h("h3", { text: "New assignment" }), form);
}

async function renderAssignment(classId, assignmentId) {
  const show = painter();
  show(busy("Loading…"));
  const back = h("p", {}, h("a", { href: `#/class/${enc(classId)}` }, "← Class"));
  let detail;
  try {
    detail = await get(`/classes/${enc(classId)}/assignments/${enc(assignmentId)}`);
  } catch (err) {
    return show(back, h("h1", { text: "Assignment" }), errorBox(err));
  }
  const a = detail.assignment;
  const open = a.status === "ACTIVE";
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
          renderAssignment(classId, assignmentId);
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, h("label", { for: "change-due", text: "Due (your time)" }), due,
  h("p", { class: "muted small" }, "Every learner's goal gets the new date. Their plans stay as they are."),
  h("button", { type: "submit", class: "secondary", "data-testid": "change-due" }, "Change due date"));
  const cancel = h("button", {
    type: "button", class: "secondary", "data-testid": "cancel-assignment",
    on: {
      click: async () => {
        if (!window.confirm("Cancel this assignment? Learners' goals for it that are not completed are cancelled. This cannot be undone.")) return;
        try {
          await post(`/classes/${enc(classId)}/assignments/${enc(assignmentId)}/cancel`);
          renderAssignment(classId, assignmentId);
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, "Cancel assignment");
  const rows = detail.learners.map((l) => h("tr", { "data-testid": "assignment-learner", "data-learner": l.learner_id },
    h("td", {}, h("a", { href: `#/class/${enc(classId)}/learner/${enc(l.learner_id)}` }, l.display_name),
      l.source === "joined" ? h("div", { class: "muted small" }, "joined later") : null),
    h("td", {}, assignmentBadge(l.status), l.paused ? h("span", { class: "badge", "data-testid": "paused" }, "paused") : null,
      l.completed_late ? h("span", { class: "badge warn", "data-testid": "completed-late" }, "completed late") : null),
    h("td", { class: "small" }, l.planned ? [meter(l.percent_complete / 100, l.status === "COMPLETED"),
      h("span", { class: "muted" }, `${l.objectives_mastered} of ${l.objectives_required} objectives`)]
      : h("span", { class: "muted" }, l.status === "NOT_ASSIGNED" ? "the course no longer has these topics" : "no path planned yet")),
    h("td", { class: "small muted" }, l.topics.map((t) => `${t.topic}: ${t.mastered}/${t.total}`).join(" · ")),
    h("td", { class: "small muted" }, l.completed_at ? `Completed ${fmtDate(l.completed_at)}` : "")));
  show(back,
    h("div", { class: "row spread" }, h("h1", { text: a.title }), !open ? assignmentBadge("CANCELLED")
      : a.overdue ? h("span", { class: "badge bad" }, "past due") : h("span", { class: "badge" }, "open")),
    h("div", { class: "card", "data-testid": "assignment-summary" },
      a.description ? h("p", { text: a.description }) : null,
      h("p", { class: "small" }, a.topics.length ? `Topics: ${a.topics.join(", ")}` : `${a.domain} · level ${a.target_level}`),
      h("p", { class: "small", "data-testid": "assignment-due" }, `Due ${fmtDate(a.due_at)}`),
      h("p", { class: "muted small", "data-testid": "assignment-totals" }, assignmentTotals(a.totals))),
    feedback,
    open ? h("div", { class: "card" }, change, h("p", {}), cancel) : null,
    h("h2", { text: "Learners" }),
    h("div", { class: "card", "data-testid": "assignment-learners" }, rows.length
      ? h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Learner", "Status", "Progress", "Topics", "Completed"].map((t) => h("th", { class: "small" }, t)))),
        h("tbody", {}, rows)))
      : h("p", { class: "muted" }, "No learners in the class.")));
}

// --- lesson approval (Important item 2) ----------------------------------------------------------------------------

function approvalCard(classId, info, opts) {
  const feedback = h("div");
  const box = h("input", {
    type: "checkbox", checked: info.lesson_approval, "data-testid": "lesson-approval",
    on: {
      change: async (e) => {
        box.disabled = true;
        try {
          await patch(`/classes/${enc(classId)}`, { lesson_approval: e.target.checked });
          renderClass(classId, opts);
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
          box.disabled = false;
        }
      },
    },
  });
  return h("div", { class: "card", "data-testid": "approval-setting" },
    h("label", { class: "choice" }, box, "Approve lessons before learners see them"),
    h("p", { class: "muted small" },
      "New lessons for this class's learners wait for you: you preview each one and release it or not. " +
      "Lessons requested before you turn this on are not affected."), feedback);
}

function pendingLessons(classId, items, opts) {
  if (!items.length) {
    return h("div", { class: "card", "data-testid": "pending-lessons" }, h("p", { class: "muted" }, "No lesson is waiting for you."));
  }
  return h("div", { "data-testid": "pending-lessons" }, items.map((l) => {
    const feedback = h("div");
    const preview = h("div", { "data-testid": "lesson-preview" });
    const ready = l.task_status === "COMPLETED";
    const decide = (verb) => async () => {
      let note = null;
      if (verb === "reject") {
        note = window.prompt("Reject this lesson? It is not shown to the learner, and their session stops. Optional note:", "");
        if (note === null) return;
      }
      try {
        await post(`/classes/${enc(classId)}/lessons/${enc(l.task_id)}/${verb}`, { note: note || null });
        renderClass(classId, opts);
      } catch (err) {
        feedback.replaceChildren(errorBox(err));
      }
    };
    const show = async () => {
      preview.replaceChildren(busy("Loading the lesson…"));
      try {
        preview.replaceChildren(readingNode(await get(`/classes/${enc(classId)}/lessons/${enc(l.task_id)}/preview`)));
      } catch (err) {
        preview.replaceChildren(errorBox(err));
      }
    };
    return h("div", { class: "card", "data-testid": "pending-lesson", "data-task": l.task_id },
      h("div", { class: "row spread" }, h("strong", { text: l.topic }), h("span", { class: "badge warn" }, "waiting for you")),
      h("p", { class: "muted small" }, [l.display_name, l.subject, fmtDate(l.requested_at)].filter(Boolean).join(" · ")),
      ready ? null : h("p", { class: "muted small" }, "Still being prepared. You can preview it once it is ready."),
      h("div", { class: "row" },
        h("button", { type: "button", class: "secondary", disabled: !ready, "data-testid": "preview", on: { click: show } }, "Preview"),
        h("button", { type: "button", disabled: !ready, "data-testid": "approve", on: { click: decide("approve") } }, "Approve"),
        h("button", { type: "button", class: "secondary", disabled: !ready, "data-testid": "reject", on: { click: decide("reject") } }, "Reject")),
      feedback, preview);
  }));
}

function readingNode(r) {
  const parts = [h("h3", { text: r.title || "Lesson" })];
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

const OVERRIDE_LABELS = { CORRECT: "Correct", PARTIAL: "Partly correct", INCORRECT: "Incorrect" };

function overrideButtons(classId, u, done) {
  const feedback = h("div");
  const buttons = Object.entries(OVERRIDE_LABELS).map(([outcome, label]) => h("button", {
    type: "button", class: "secondary", "data-testid": `override-${outcome.toLowerCase()}`,
    on: {
      click: async () => {
        if (!window.confirm(`Mark this answer as "${label}"? It then counts for the learner's progress, once.`)) return;
        try {
          await post(`/classes/${enc(classId)}/attempts/${enc(u.attempt_id)}/override`, { outcome });
          done();
        } catch (err) {
          feedback.replaceChildren(errorBox(err));
        }
      },
    },
  }, label));
  return h("div", {}, h("div", { class: "row" }, buttons), feedback);
}

function learnerRow(classId, o) {
  const goal = o.goals.find((g) => g.status === "ACTIVE" && g.planned) || o.goals.find((g) => g.planned) || o.goals[0];
  const goalCell = !goal ? h("span", { class: "muted small" }, "no goal yet")
    : !goal.planned ? h("span", { class: "small" }, h("span", { text: goal.title }), h("br"), h("span", { class: "muted" }, "no path planned"))
      : h("div", { class: "small" }, h("span", { text: goal.title }), meter(goal.percent_complete / 100, goal.goal_complete),
        h("span", { class: "muted" }, `${goal.objectives_mastered} of ${goal.objectives_required} objectives`));
  return h("tr", { "data-testid": "learner-row", "data-learner": o.learner_id },
    h("td", {}, h("a", { href: `#/class/${enc(classId)}/learner/${enc(o.learner_id)}`, "data-testid": "learner-link" }, o.display_name)),
    h("td", { class: "goal-cell" }, goalCell),
    h("td", {}, percent(o.average_mastery)),
    h("td", {}, o.weak ? h("span", { class: "badge bad" }, String(o.weak)) : "0"),
    h("td", {}, o.due_for_review ? h("span", { class: "badge warn" }, String(o.due_for_review)) : "0"),
    h("td", {}, statusBadge(o.current_cycle_status || o.last_cycle_status)),
    h("td", { class: "small muted" }, fmtDate(o.last_active_at)),
    h("td", {}, o.uncertain_open ? h("span", { class: "badge warn", "data-testid": "learner-review" }, String(o.uncertain_open)) : "0"));
}

function uncertainList(items, settled, withLearner, classId, done) {
  if (!items.length) {
    return h("div", { class: "card", "data-testid": "uncertain" }, h("p", { class: "muted" },
      settled ? "No answer of these learners was left undecided." : "Nothing to review. Every answer was graded."));
  }
  return h("div", { "data-testid": "uncertain" }, items.map((u) => h("div", { class: "card", "data-testid": "uncertain-item" },
    h("div", { class: "row spread" },
      h("strong", { text: withLearner ? u.display_name : u.concept_name }),
      u.override ? h("span", { class: "badge good", "data-testid": "overridden" }, `marked ${OVERRIDE_LABELS[u.override.outcome] || u.override.outcome}`)
        : u.resolved ? h("span", { class: "badge good" }, "settled by a later attempt") : h("span", { class: "badge warn" }, "to review")),
    h("p", { class: "muted small" }, [withLearner ? u.concept_name : null, SOURCE_LABELS[u.source] || u.source,
      `attempt ${u.attempt_number}`, fmtDate(u.submitted_at)].filter(Boolean).join(" · ")),
    h("p", { class: "question-text", text: u.prompt }),
    u.choices.length ? h("ul", { class: "plain small" }, u.choices.map((c) => h("li", { text: c }))) : null,
    h("div", { class: "answer" }, h("span", { class: "who" }, "Learner's answer"), h("span", { "data-testid": "learner-answer", text: u.learner_answer })),
    u.later_attempts && !u.resolved ? h("p", { class: "muted small" }, `${plural(u.later_attempts, "later attempt")}, none graded yet.`) : null,
    !u.resolved && classId ? overrideButtons(classId, u, done) : null)));
}

// --- one learner of the class --------------------------------------------------------------------------------------

async function renderLearner(classId, learnerId) {
  const show = painter();
  show(busy("Loading…"));
  const L = `/learners/${enc(learnerId)}`;
  const back = h("p", {}, h("a", { href: `#/class/${enc(classId)}` }, "← Class"));
  let profile, progress, goals, cycles, uncertain;
  try {
    [profile, progress, goals, cycles, uncertain] = await Promise.all([get(L), get(`${L}/progress`), get(`${L}/goals`),
      get(`${L}/learning-cycles`), get(`/classes/${enc(classId)}/uncertain-grades?include_resolved=true`)]);
  } catch (err) {
    return show(back, h("h1", { text: "Learner" }), errorBox(err));
  }
  const curricula = await Promise.all(goals.filter((g) => g.status !== "CANCELLED").map((g) =>
    api("GET", `/goals/${enc(g.goal_id)}/curriculum`, undefined, { allow: [404] })
      .then((r) => [g, r.status === 404 ? null : r.data]).catch(() => [g, null])));
  const mastered = new Set(progress.mastered), weak = new Set(progress.weak), due = new Set(progress.due_for_review);
  const concepts = Object.values(profile.concepts).sort((a, b) => a.mastery - b.mastery || a.name.localeCompare(b.name));
  const label = (id) => (mastered.has(id) ? h("span", { class: "badge good" }, "mastered")
    : weak.has(id) ? h("span", { class: "badge bad" }, "needs work") : h("span", { class: "badge" }, "developing"));
  const nodes = [back, h("h1", { text: profile.display_name || learnerId }),
    h("div", { class: "card", "data-testid": "learner-summary" },
      h("div", { class: "row spread" }, h("strong", {}, "Average mastery"), h("span", {}, percent(progress.average_mastery))),
      meter(progress.average_mastery),
      h("p", { class: "muted small" }, `${plural(progress.lessons_completed, "lesson")} completed · ${plural(progress.assessments_taken, "check")} taken · ` +
        `${progress.mastered.length} mastered · ${progress.weak.length} need work · ${progress.due_for_review.length} due for review`)),
    h("h2", { text: "Mastery by concept" }),
    h("div", { class: "card", "data-testid": "concepts" }, concepts.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("tbody", {}, concepts.map((c) => h("tr", {},
        h("td", {}, h("div", { text: c.name }), meter(c.mastery, mastered.has(c.concept_id))),
        h("td", { class: "small" }, label(c.concept_id), due.has(c.concept_id) ? h("span", { class: "badge warn" }, "due") : null),
        h("td", { class: "small muted" }, plural(c.evidence_count, "answer")))))))
      : h("p", { class: "muted" }, "No evidence yet."))];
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
  const recent = cycles.slice().sort((a, b) => (a.created_at < b.created_at ? 1 : -1)).slice(0, 10);
  nodes.push(h("h2", { text: "Recent learning sessions" }), h("div", { class: "card", "data-testid": "learner-cycles" }, recent.length
    ? h("div", { class: "table-wrap" }, h("table", {}, h("tbody", {}, recent.map((c) => h("tr", {},
      h("td", { class: "small muted", text: fmtDate(c.created_at) }),
      h("td", { text: c.action.objective_description || c.action.action }),
      h("td", {}, statusBadge(c.status)))))))
    : h("p", { class: "muted" }, "No learning sessions yet.")));
  nodes.push(h("h2", { text: "Answers to review" }), uncertainList(uncertain.filter((u) => u.learner_id === learnerId), true, false, classId,
    () => renderLearner(classId, learnerId)));
  show(nodes);
}

document.addEventListener("DOMContentLoaded", boot);
