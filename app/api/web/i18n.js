/* The interface's languages, for the student app and the teacher dashboard (same origin, no dependencies).

The words live in one dictionary per language (i18n-en.js, i18n-es.js, i18n-zh.js), each a map of stable keys to
templates; this file holds no words. English is the fallback: a key that a language does not have is shown in English.

`tr(key, params)` does not return a string but a `Live` text, evaluated when it is shown. The pages' h() (and `text`,
`rich`, `bind` here) remember where each live text is shown, so a change of language rewrites those texts in place:
nothing is fetched or rendered again, and the route, what was typed, an open dialog and a running lesson all stay.
A live text put into a template string becomes a plain string in the language of that moment: use a key with params, or
`join`, instead.

Only the interface is translated. Lessons, exercises, answers, titles, names and whatever else people or courses wrote
are passed as params or shown as they are. The API's own sentences (errors, reasons) come in English and are matched
against the `server.*` templates (`server` below).

To add a language: a dictionary file that calls I18N.register, listed in FILES (app/api/routes/web.py) and in both
pages. The choice is kept in localStorage under `ta.lang`: a language code and nothing else. */
"use strict";

const I18N = (() => {
  const STORAGE_KEY = "ta.lang";
  const FALLBACK = "en";
  const languages = new Map(); // code -> { code, name, short, locale, messages }, in the order of the menu
  const bindings = new WeakMap(); // node -> Map(what is bound on it -> the function that writes it again)
  let current = FALLBACK;
  const own = (object, key) => Object.prototype.hasOwnProperty.call(object, key); // older browsers have no Object.hasOwn
  let changed = false; // whether the language changed since the page loaded

  // "es-MX" is Spanish, "zh-TW" Chinese: only a tag's primary part counts.
  const primaryOf = (tag) => String(tag || "").toLowerCase().split("-")[0];

  class Live {
    constructor(read) { this.read = read; }
    toString() { return String(this.read()); }
  }
  const live = (read) => new Live(read);

  // --- the dictionary ---------------------------------------------------------------------------------------------

  function register(language) {
    languages.set(language.code, language);
  }

  function lookup(code, key) {
    const language = languages.get(code);
    return language && own(language.messages, key) ? language.messages[key] : undefined;
  }

  const has = (key) => lookup(current, key) !== undefined || lookup(FALLBACK, key) !== undefined;
  const locale = () => (languages.get(current) || { locale: FALLBACK }).locale;

  // A key's template in the current language, or in English, or the key itself. A template that depends on a count is
  // an object of plural forms (Intl.PluralRules' names, `other` at least), chosen by the param `n`.
  function template(key, params) {
    const code = lookup(current, key) !== undefined ? current : FALLBACK;
    const found = lookup(code, key);
    if (found === undefined) return key;
    if (typeof found === "string") return found;
    const form = new Intl.PluralRules((languages.get(code)).locale).select(Number(params.n));
    return found[form] !== undefined ? found[form] : found.other;
  }

  const shown = (value) => (typeof value === "number" ? new Intl.NumberFormat(locale()).format(value) : String(value));

  const number = (n) => live(() => shown(Number(n)));

  // In one pass, so that braces inside a value (a title, an answer) are left alone.
  const fill = (text, params) => text.replace(/\{(\w+)\}/g, (all, name) => (own(params, name) ? shown(params[name]) : all));

  const tr = (key, params = {}) => live(() => fill(template(key, params), params));

  // A text that becomes content (a suggested title, saved as shown): a plain string in the language `code`, or in English
  // when the interface does not speak it, whatever language the interface is in.
  function content(code, key, params) {
    const shownIn = current;
    const primary = primaryOf(code);
    current = languages.has(primary) ? primary : FALLBACK;
    try {
      return String(tr(key, params));
    } finally {
      current = shownIn;
    }
  }

  // `group.value` as a label, for the API's statuses and kinds: a value without a label is shown in plain words.
  const label = (group, value) => live(() => (has(`${group}.${value}`) ? tr(`${group}.${value}`)
    : String(value || "").replace(/_/g, " ").toLowerCase()));

  // A course's subject. Its id is whatever the course says ("IELTS"): one without a label is shown as it is.
  const subjectLabel = (id) => live(() => (has(`subject.${id}`) ? tr(`subject.${id}`) : String(id || "")));

  // A language's own name ("es": Spanish, español, 西班牙语); a code the browser does not know is shown as it is.
  const languageName = (code) => live(() => {
    try { return new Intl.DisplayNames(locale(), { type: "language" }).of(code); } catch (_) { return String(code); }
  });

  const join = (separator, ...parts) => live(() => parts.flat().filter(Boolean).join(String(separator)));
  const list = (items) => join(tr("list.separator"), items);

  // --- numbers and dates ------------------------------------------------------------------------------------------

  const percent = (fraction) => live(() => new Intl.NumberFormat(locale(), { "style": "percent", maximumFractionDigits: 0 })
    .format(Math.round((Number(fraction) || 0) * 100) / 100));

  // `iso` in the interface's locale; "" (falsy) when there is no date.
  function date(iso, options) {
    const d = new Date(iso);
    return !iso || isNaN(d) ? "" : live(() => new Intl.DateTimeFormat(locale(), options).format(d));
  }

  const dateTime = (iso) => date(iso, { dateStyle: "medium", timeStyle: "short" });

  // "2 hours ago", "in 3 days": faster to scan than a full date.
  function relative(iso) {
    const d = new Date(iso);
    if (!iso || isNaN(d)) return "";
    return live(() => {
      const s = (d.getTime() - Date.now()) / 1000;
      const a = Math.abs(s);
      if (a < 45) return tr("time.just_now");
      const [n, unit] = a < 3600 ? [s / 60, "minute"] : a < 86400 ? [s / 3600, "hour"] : a < 86400 * 30 ? [s / 86400, "day"]
        : a < 86400 * 365 ? [s / (86400 * 30), "month"] : [s / (86400 * 365), "year"];
      return new Intl.RelativeTimeFormat(locale(), { numeric: "auto" }).format(Math.round(n), unit);
    });
  }

  // --- the API's own sentences --------------------------------------------------------------------------------------

  // The English `server.*` templates are the API's sentences word for word: one that matches is shown through its key,
  // and one that matches none stays as the API wrote it. A param's name says what it is: `x_text` is itself such a
  // sentence, `x_at` a date, `subject` a subject's id and `goal` a title in quotes (any
  // punctuation may be inside them); any other is shown as it came.
  const param = (name, value) => (name.endsWith("_text") ? server(value) : name.endsWith("_at") ? dateTime(value) || value
    : name === "subject" ? subjectLabel(value) : value);
  const QUOTED = "('(?:[^'\\\\]|\\\\.)*'|\"(?:[^\"\\\\]|\\\\.)*\")";
  let sentences = null;
  function server(raw) {
    const text = String(raw);
    return live(() => {
      if (current === FALLBACK) return text;
      sentences = sentences || Object.entries(languages.get(FALLBACK).messages).filter(([key]) => key.startsWith("server."))
        .map(([key, sentence]) => {
          const names = [];
          const pattern = sentence.split(/\{(\w+)\}/).map((part, i) => (i % 2 ? (names.push(part), part === "goal" ? QUOTED : "([^]+?)")
            : part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))).join("");
          return { key, names, pattern: new RegExp(`^${pattern}$`) };
        });
      for (const { key, names, pattern } of sentences) {
        const found = pattern.exec(text);
        if (!found) continue;
        return tr(key, Object.fromEntries(names.map((name, i) => [name, param(name, found[i + 1])])));
      }
      return text;
    });
  }

  // --- where texts are shown ----------------------------------------------------------------------------------------

  // Run `write` now, and again whenever the language changes while `node` is on the page. `what` names the thing written.
  function bind(node, what, write) {
    if (!bindings.has(node)) bindings.set(node, new Map());
    bindings.get(node).set(what, write);
    write();
    return node;
  }

  function textNode(value) {
    const node = document.createTextNode("");
    if (!(value instanceof Live)) {
      node.data = String(value);
      return node;
    }
    return bind(node, "text", () => {
      const next = String(value);
      if (node.data !== next) node.data = next;
    });
  }

  const text = (el, value) => el.replaceChildren(textNode(value));

  function attribute(el, name, value) {
    if (value instanceof Live) bind(el, name, () => el.setAttribute(name, String(value)));
    else el.setAttribute(name, String(value));
  }

  // A sentence with elements inside it (a link): each `{name}` of the template that `nodes` has becomes that node,
  // wherever the language puts it.
  function rich(key, nodes, params = {}) {
    const el = document.createElement("span");
    return bind(el, "rich", () => el.replaceChildren(...template(key, params).split(/\{(\w+)\}/).map((part, i) =>
      (i % 2 === 0 ? part : nodes[part] || (own(params, part) ? shown(params[part]) : `{${part}}`)))));
  }

  function refresh(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    const nodes = [root];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) for (const write of (bindings.get(node) || new Map()).values()) write();
  }

  // For a page that was built before a change of language and is painted after it (a slow read in between).
  const painted = (root) => { if (changed) refresh(root); };

  // --- the choice ---------------------------------------------------------------------------------------------------

  let unsaved = null; // a choice that could not be stored: it lasts for this page load, whatever older one is stored

  function stored() {
    try {
      return window.localStorage.getItem(STORAGE_KEY);
    } catch (_) { // storage can be unavailable: the choice then lasts for this page load
      return null;
    }
  }

  // The browser's first language, or English.
  function detected() {
    const code = primaryOf(navigator.language);
    return languages.has(code) ? code : FALLBACK;
  }

  const preferred = () => unsaved || (languages.has(stored()) ? stored() : detected());

  function apply(code) {
    if (code === current || !languages.has(code)) return;
    current = code;
    changed = true;
    refresh(document);
  }

  function choose(code) {
    if (!languages.has(code)) return;
    try {
      window.localStorage.setItem(STORAGE_KEY, code);
      unsaved = null;
    } catch (_) {
      unsaved = code;
    }
    apply(code);
  }

  // The header's language menu (#language): a native select, so the keyboard, a phone's own picker and screen readers
  // work as everywhere else, under a face drawn in the header's style.
  function menu() {
    const holder = document.getElementById("language");
    if (!holder) return;
    const select = document.createElement("select");
    select.id = "language-select";
    select.dataset.testid = "language-select";
    for (const { code, name, locale: tag } of languages.values()) {
      const option = document.createElement("option");
      option.value = code;
      option.lang = tag;
      option.textContent = name;
      select.append(option);
    }
    attribute(select, "aria-label", tr("language.label"));
    bind(select, "value", () => { select.value = current; });
    select.addEventListener("change", () => choose(select.value));
    const face = holder.querySelector(".lang-face");
    for (const [cls, field] of [["lang-name", "name"], ["lang-code", "short"]]) {
      const part = document.createElement("span");
      part.className = cls;
      text(part, live(() => languages.get(current)[field]));
      face.append(part);
    }
    holder.append(select);
    holder.hidden = false;
  }

  // The page's own markup: data-i18n names the key of an element's text, data-i18n-label of its aria-label.
  function markup() {
    for (const el of document.querySelectorAll("[data-i18n]")) text(el, tr(el.dataset.i18n));
    for (const el of document.querySelectorAll("[data-i18n-label]")) attribute(el, "aria-label", tr(el.dataset.i18nLabel));
    bind(document.documentElement, "lang", () => { document.documentElement.lang = locale(); });
  }

  // The browser words its own "fill out this field" in its own language: say it in the interface's.
  function requiredFields() {
    document.addEventListener("invalid", (e) => {
      if (e.target.validity.valueMissing) e.target.setCustomValidity(String(tr("form.required")));
    }, true);
    document.addEventListener("input", (e) => { if (e.target.setCustomValidity) e.target.setCustomValidity(""); }, true);
  }

  document.addEventListener("DOMContentLoaded", () => { // before the page's own: this script comes first
    current = preferred();
    markup();
    menu();
    requiredFields();
    // the other app, or another tab, changed it
    window.addEventListener("storage", (e) => {
      if (e.key !== STORAGE_KEY && e.key !== null) return;
      unsaved = null; // a newer choice
      apply(preferred());
    });
    // or did while this page was kept aside for the Back button, when it hears of nothing
    window.addEventListener("pageshow", (e) => { if (e.persisted) apply(preferred()); });
  });

  return { Live, live, register, has, tr, content, label, subjectLabel, languageName, join, list, number, percent, date, dateTime, relative, server, bind, textNode, text,
    attribute, rich, painted, choose, language: () => current, languages: () => [...languages.keys()] };
})();
