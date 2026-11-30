// DOM helpers. All data is inserted as text nodes (never innerHTML), so
// candidate names, transcripts etc. can't inject markup.

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  let deferredValue;
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === "value" && (tag === "input" || tag === "textarea" || tag === "select")) deferredValue = v;
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, String(v));
  }
  append(el, children);
  if (deferredValue !== undefined) el.value = deferredValue;  // after <option>s exist
  return el;
}

export function append(el, children) {
  for (const c of [children].flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function toast(message, kind = "") {
  const box = document.getElementById("toasts");
  const t = h("div", { class: `toast ${kind}`, role: "status" }, message);
  box.append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 7000 : 4000);
}

// In-page modal (the browser's confirm() is avoided on purpose).
export function modal({ title, body, actions = [] }) {
  return new Promise((resolve) => {
    const close = (value) => { overlay.remove(); document.removeEventListener("keydown", onKey); resolve(value); };
    const onKey = (e) => { if (e.key === "Escape") close(null); };
    const foot = h("div", { class: "modal-foot" },
      actions.map((a) => h("button", {
        type: "button", class: `btn ${a.kind || ""}`, onClick: async () => {
          if (a.onClick) {
            const keepOpen = await a.onClick();
            if (keepOpen === true) return;
          }
          close(a.value);
        },
      }, a.label)));
    const overlay = h("div", { class: "overlay", onClick: (e) => { if (e.target === overlay) close(null); } },
      h("div", { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": title },
        h("div", { class: "modal-head" }, title),
        h("div", { class: "modal-body" }, body),
        foot));
    document.body.append(overlay);
    document.addEventListener("keydown", onKey);
    const first = foot.querySelector(".btn.primary") || foot.querySelector(".btn");
    if (first) first.focus();
  });
}

// ---------- formatting ----------
export function fmtDateTime(iso, tz) {
  if (!iso) return "—";
  const d = new Date(iso);
  try {
    return d.toLocaleString("en-IN", { timeZone: tz || undefined, day: "numeric", month: "short", year: "numeric",
      hour: "numeric", minute: "2-digit" });
  } catch { return d.toLocaleString(); }
}

export function fmtDay(iso, tz) {
  if (!iso) return "—";
  return new Date(iso).toLocaleDateString("en-IN", { timeZone: tz || undefined, weekday: "short", day: "numeric", month: "short" });
}

export function fmtTime(iso, tz) {
  if (!iso) return "—";
  return new Date(iso).toLocaleTimeString("en-IN", { timeZone: tz || undefined, hour: "numeric", minute: "2-digit" });
}

export function fmtDuration(sec) {
  if (sec === null || sec === undefined) return "—";
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? `${m}m ${String(s).padStart(2, "0")}s` : `${s}s`;
}

export const humanize = (s) => (s ? String(s).replace(/_/g, " ").toLowerCase().replace(/^\w/, (c) => c.toUpperCase()) : "—");

const PILL = {
  // campaign
  draft: "", active: "ok", paused: "warn", completed: "info", archived: "",
  // candidate in campaign
  pending: "", queued: "info", in_progress: "info", callback_requested: "warn", no_answer: "warn", opted_out: "bad", failed: "bad",
  // call telephony
  initiated: "info", ringing: "info", busy: "warn", canceled: "",
  // outcomes
  interview_booked: "ok", screening_completed: "ok", not_interested: "", wrong_number: "", incomplete: "warn",
};
export function pill(value, labelOverride) {
  if (!value) return h("span", { class: "pill" }, "—");
  return h("span", { class: `pill ${PILL[value] ?? ""}` }, labelOverride || humanize(value));
}

export function statePill(state) {
  const cls = { COMPLETED: "ok", FAILED: "bad", OPTED_OUT: "bad", CALLBACK_REQUESTED: "warn", BOOKING_CONFIRMATION: "ok" }[state] || "info";
  return h("span", { class: `pill ${cls}` }, humanize(state));
}

const STOPWORDS = new Set(("a an the of to do does did you your yours is are was were be been am i we our "
  + "what which how many much when where who whom why with for in on at by from and or can could would will "
  + "have has had best describes describe tell me us about this that it any").split(" "));

// "How many years of relevant experience do you have?" -> "years_relevant_experience"
export function slugify(text, maxLen = 40) {
  const words = String(text || "").toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  const keep = words.filter((w) => !STOPWORDS.has(w));
  let s = "";
  for (const w of (keep.length ? keep : words).slice(0, 4)) {
    if ((s ? s.length + 1 : 0) + w.length > maxLen) break;
    s = s ? `${s}_${w}` : w;
  }
  return /^[a-z]/.test(s) ? s : `q_${s}`.replace(/_+$/, "");
}

// Local date + time in an IANA zone -> UTC ISO string (handles DST zones too).
export function zonedToUtcIso(dateStr, timeStr, tz) {
  const [y, mo, d] = dateStr.split("-").map(Number);
  const [hh, mm] = timeStr.split(":").map(Number);
  const guess = Date.UTC(y, mo - 1, d, hh, mm);
  const offset = (ms) => {
    const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: tz, hourCycle: "h23",
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
      .formatToParts(new Date(ms)).map((p) => [p.type, p.value]));
    const asUtc = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour % 24, +parts.minute, +parts.second);
    return asUtc - ms;
  };
  let ts = guess - offset(guess);
  ts = guess - offset(ts);
  return new Date(ts).toISOString();
}

export function todayIn(tz) {
  return new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
}

export function addDays(dateStr, n) {
  const [y, m, d] = dateStr.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + n));
  return dt.toISOString().slice(0, 10);
}
