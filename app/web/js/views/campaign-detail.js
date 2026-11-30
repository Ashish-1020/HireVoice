import { api } from "../api.js";
import {
  addDays, clear, fmtDateTime, fmtDay, fmtDuration, fmtTime, h, humanize, modal, pill, slugify, statePill, todayIn, toast,
  zonedToUtcIso,
} from "../dom.js";
import { can, go, onLeave } from "../main.js";
import { describeRule, ruleEditor } from "./rules.js";

const TABS = [["overview", "Overview"], ["candidates", "Candidates"], ["calls", "Calls"], ["interviews", "Interview slots"],
  ["questions", "Questions"], ["settings", "Settings"]];
const ACTIVE_CALL = new Set(["queued", "initiated", "ringing", "in_progress"]);
const CALLABLE = new Set(["pending", "callback_requested"]);

export async function renderCampaignDetail(id, tab) {
  const campaign = await api(`/campaigns/${id}`);
  const root = h("div", {});
  const body = h("div", {});
  const refreshHeader = async () => {
    const fresh = await api(`/campaigns/${id}`);
    Object.assign(campaign, fresh);
    const old = root.querySelector(".page-head");
    if (old) old.replaceWith(header(campaign, refreshAll));
  };
  const refreshAll = async () => { await refreshHeader(); await renderTab(); };

  async function renderTab() {
    clear(body).append(h("p", { class: "loading" }, "Loading…"));
    const view = await ({
      overview: overviewTab, candidates: candidatesTab, calls: callsTab, interviews: interviewsTab,
      questions: questionsTab, settings: settingsTab,
    }[tab] || overviewTab)(campaign, refreshAll);
    clear(body).append(view);
  }

  root.append(
    h("div", { class: "crumb" }, h("a", { href: "#campaigns" }, "Campaigns"), ` / ${campaign.name}`),
    header(campaign, refreshAll),
    h("nav", { class: "tabs", "aria-label": "Campaign sections" },
      TABS.map(([key, label]) => h("a", { href: `#campaign/${id}/${key}`, "aria-current": key === tab ? "page" : null }, label))),
    body);
  await renderTab();
  return root;
}

// ======================================================================= header + status actions
function header(c, refresh) {
  const setStatus = async (status, msg) => {
    try { await api(`/campaigns/${c.id}`, { method: "PATCH", body: { status } }); toast(msg, "ok"); await refresh(); }
    catch (e) { toast(e.message, "bad"); }
  };
  const buttons = [];
  if (can.write()) {
    if (c.status === "draft") buttons.push(h("button", { class: "btn primary", onClick: () => setStatus("active", "Campaign launched.") }, "Launch campaign"));
    if (c.status === "active") {
      buttons.push(h("button", { class: "btn primary", onClick: () => startCalling(c, null, refresh) }, "Start calling"));
      buttons.push(h("button", { class: "btn", onClick: () => setStatus("paused", "Campaign paused. No new calls will start.") }, "Pause"));
    }
    if (c.status === "paused") buttons.push(h("button", { class: "btn primary", onClick: () => setStatus("active", "Campaign resumed.") }, "Resume"));
    if (c.status === "active" || c.status === "paused") {
      buttons.push(h("button", { class: "btn ghost", onClick: async () => {
        const ok = await modal({ title: "Mark campaign as completed?", body: h("p", {}, "No further calls can be started. Results stay available."),
          actions: [{ label: "Cancel", value: false }, { label: "Mark completed", kind: "primary", value: true }] });
        if (ok) await setStatus("completed", "Campaign completed.");
      } }, "Complete"));
    }
  }
  return h("div", { class: "page-head" },
    h("div", {}, h("h1", {}, c.name, " ", pill(c.status)),
      h("div", { class: "sub" }, `${c.job_title} · ${c.company_name}${c.job_location ? " · " + c.job_location : ""}`)),
    h("div", { class: "actions" }, buttons));
}

// ======================================================================= start calling
async function startCalling(c, candidateIds, refresh) {
  let preview = null;
  if (!candidateIds) {
    const list = await api(`/campaigns/${c.id}/candidates?limit=500`);
    const items = list.items;
    preview = {
      ready: items.filter((i) => CALLABLE.has(i.status) && i.calling_consent && !i.candidate.opted_out).length,
      noConsent: items.filter((i) => CALLABLE.has(i.status) && !i.calling_consent).length,
      total: items.length,
    };
  }
  const limitSel = h("select", { id: "batch-limit", value: "25" }, [5, 10, 25, 50].map((n) => h("option", { value: String(n) }, `${n} candidates`)));
  const body = candidateIds
    ? h("p", {}, "HireVoice will call this candidate now, if consent, calling hours and the retry policy allow it.")
    : h("div", { class: "stack" },
      preview.total === 0
        ? h("div", { class: "notice warn" }, "No candidates in this campaign yet. Upload a CSV on the Candidates tab first.")
        : h("dl", { class: "facts" },
          h("dt", {}, "Ready to call"), h("dd", {}, h("strong", {}, String(preview.ready))),
          h("dt", {}, "Skipped: no calling consent"), h("dd", {}, String(preview.noConsent)),
          h("dt", {}, "Calling hours"), h("dd", {}, `${c.calling_window_start.slice(0, 5)}–${c.calling_window_end.slice(0, 5)} ${c.timezone}`)),
      h("div", { class: "field" }, h("label", { for: "batch-limit" }, "Call at most"), limitSel),
      h("p", { class: "small muted" },
        "Each candidate is called once per click (clicking again never double-dials). Candidates who asked for a callback "
        + "are called only when it's due. Opted-out candidates are never called."));
  const go_ = await modal({ title: candidateIds ? "Call this candidate?" : `Start calling for “${c.name}”`, body,
    actions: [{ label: "Cancel", value: false }, { label: candidateIds ? "Call now" : "Start calling", kind: "primary", value: true }] });
  if (!go_) return;
  try {
    const res = await api(`/campaigns/${c.id}/start-calls`, { method: "POST",
      body: candidateIds ? { candidate_ids: candidateIds, limit: 1 } : { limit: Number(limitSel.value) } });
    await showResults(res);
    if (refresh) await refresh();
  } catch (e) {
    await modal({ title: "Calls not started", body: h("div", { class: "errorbox" }, e.message), actions: [{ label: "OK", kind: "primary" }] });
  }
}

const NOT_CALLABLE_TEXT = {
  queued: "already being dialed", in_progress: "have a call in progress right now", completed: "already completed screening",
  opted_out: "opted out", failed: "used all their attempts", no_answer: "didn't answer and used all their attempts",
};

async function showResults(res) {
  const others = Object.entries(res.not_callable || {}).filter(([, n]) => n > 0);
  const nothing = !res.started.length;
  const body = h("div", {},
    nothing
      ? h("div", { class: "notice warn" }, "No one was called. The reasons are below.")
      : h("p", {}, h("strong", {}, `${res.started.length} call${res.started.length === 1 ? "" : "s"} started`),
        res.remaining ? ` · ${res.remaining} more ready (click Start calling again for the next batch)` : ""),
    res.started.length ? h("ul", { class: "results" }, res.started.map((s) => h("li", {}, h("a", { href: `#call/${s.call_id}` }, s.name), ` · ${humanize(s.status)}`))) : null,
    res.skipped.length ? h("div", {}, h("h3", {}, `Skipped (${res.skipped.length})`),
      h("ul", { class: "results" }, res.skipped.map((s) => h("li", {}, h("strong", {}, s.name || "Candidate"), ` · ${s.reason}`)))) : null,
    others.length ? h("div", {}, h("h3", {}, "Not called"),
      h("ul", { class: "results" }, others.map(([st, n]) => h("li", {},
        `${n} candidate${n === 1 ? "" : "s"} ${NOT_CALLABLE_TEXT[st] || humanize(st).toLowerCase()}`)))) : null,
    nothing && !res.skipped.length && !others.length ? h("p", { class: "muted" }, "This campaign has no candidates yet.") : null);
  await modal({ title: nothing ? "No calls started" : "Calling started", body, actions: [{ label: "Done", kind: "primary" }] });
}

// ======================================================================= overview
async function overviewTab(c) {
  const a = await api(`/campaigns/${c.id}/analytics`);
  const pct = (x) => (x === null || x === undefined ? "—" : `${Math.round(x * 100)}%`);
  const questionText = Object.fromEntries((c.screening_questions || []).map((q) => [q.question_key, q.question_text]));
  const tile = (label, value, hint) => h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value),
    hint ? h("div", { class: "hint" }, hint) : null);
  const bars = (obj) => {
    const entries = Object.entries(obj || {}).sort((x, y) => y[1] - x[1]);
    if (!entries.length) return h("p", { class: "muted" }, "Nothing yet.");
    const max = Math.max(...entries.map((e) => e[1]));
    return h("div", { class: "bars" }, entries.map(([k, v]) => {
      const fill = h("div", { class: "bar-fill" });
      fill.style.width = `${(v / max) * 100}%`;
      return h("div", { class: "bar-row" }, h("span", {}, humanize(k)), h("div", { class: "bar-track" }, fill), h("span", { class: "n" }, String(v)));
    }));
  };
  const next = [];
  if (c.status === "draft") next.push("Launch the campaign when the details look right.");
  if (!a.candidates.total) next.push("Upload candidates on the Candidates tab.");
  if (!a.interviews.slots_total) next.push("Add interview slots so the AI can book interviews during the call.");
  if (c.status === "active" && a.candidates.total) next.push("Click “Start calling” to call everyone who is ready.");

  return h("div", {},
    next.length ? h("div", { class: "notice" }, h("strong", {}, "Next steps: "), next.join(" ")) : null,
    h("div", { class: "tiles" },
      tile("Candidates", String(a.candidates.total)),
      tile("Calls made", String(a.calls.total), `${a.calls.answered} answered`),
      tile("Answer rate", pct(a.calls.answer_rate)),
      tile("Interviews booked", String(a.interviews.booked), `${a.interviews.seats_booked}/${a.interviews.seats_total} seats`),
      tile("Avg reply time", a.calls.avg_response_latency_ms ? `${(a.calls.avg_response_latency_ms / 1000).toFixed(1)}s` : "—", "AI response latency")),
    h("div", { class: "grid cols-2" },
      h("div", { class: "card" }, h("h2", {}, "Call outcomes"), bars(a.calls.by_outcome)),
      h("div", { class: "card" }, h("h2", {}, "Candidate progress"), bars(a.candidates.by_status))),
    h("div", { class: "grid cols-2" },
      h("div", { class: "card" }, h("h2", {}, "Role"), h("dl", { class: "facts" },
        h("dt", {}, "Company"), h("dd", {}, c.company_name),
        h("dt", {}, "Title"), h("dd", {}, c.job_title),
        h("dt", {}, "Location"), h("dd", {}, c.job_location || "Not provided"),
        h("dt", {}, "Salary"), h("dd", {}, c.compensation_info || "Not disclosed"),
        h("dt", {}, "Skills"), h("dd", {}, (c.required_skills || []).join(", ") || "—"))),
      h("div", { class: "card" }, h("h2", {}, "Calling rules"), h("dl", { class: "facts" },
        h("dt", {}, "Hours"), h("dd", {}, `${c.calling_window_start.slice(0, 5)}–${c.calling_window_end.slice(0, 5)} (${c.timezone})`),
        h("dt", {}, "Max call length"), h("dd", {}, `${Math.round(c.max_call_duration_seconds / 60)} min`),
        h("dt", {}, "Attempts"), h("dd", {}, `${c.max_attempts_per_candidate}, ${c.retry_interval_minutes} min apart`),
        h("dt", {}, "Recording"), h("dd", {}, c.recording_enabled ? "On (with consent only)" : "Off"),
        h("dt", {}, "AI recruiter"), h("dd", {}, c.agent_configuration ? `${c.agent_configuration.agent_name} (${c.agent_configuration.voice || "default voice"})` : "—")))),
    h("div", { class: "card" }, h("h2", {}, "Answers collected per question"),
      a.screening.answers_by_question.length
        ? h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Question"), h("th", {}, "Answers"), h("th", {}, "Confirmed"))),
          h("tbody", {}, a.screening.answers_by_question.map((q) => h("tr", {},
            h("td", {}, questionText[q.question_key] || q.question_key),
            h("td", { class: "num" }, String(q.answers)), h("td", { class: "num" }, String(q.confirmed)))))))
        : h("p", { class: "muted" }, "No questions configured.")));
}

// ======================================================================= candidates
async function candidatesTab(c, refresh) {
  const wrap = h("div", {});
  const filter = h("select", { id: "cand-filter" },
    [["", "All statuses"], ["pending", "Pending"], ["in_progress", "In progress"], ["callback_requested", "Callback requested"],
      ["completed", "Completed"], ["no_answer", "No answer"], ["failed", "Failed"], ["opted_out", "Opted out"]]
      .map(([v, l]) => h("option", { value: v }, l)));
  const tableBox = h("div", {});

  const load = async () => {
    const q = filter.value ? `&status=${filter.value}` : "";
    const data = await api(`/campaigns/${c.id}/candidates?limit=500${q}`);
    clear(tableBox).append(candidateTable(c, data, refresh));
    return data;
  };
  filter.addEventListener("change", load);

  // Auto-refresh while calls are running.
  const timer = setInterval(async () => {
    if (document.hidden) return;
    if (tableBox.querySelector("[data-live]")) { try { await load(); } catch { /* ignore */ } }
  }, 5000);
  onLeave(() => clearInterval(timer));

  wrap.append(
    // Refresh only the table: re-rendering the whole tab would wipe the upload report.
    can.write() ? uploadCard(c, load) : null,
    h("div", { class: "card flush" },
      h("div", { class: "card-head" }, h("h2", {}, "Candidates"),
        h("div", { class: "actions" }, filter,
          can.write() ? h("button", { class: "btn", onClick: () => addCandidate(c, load) }, "+ Add one") : null)),
      tableBox));
  await load();
  return wrap;
}

function candidateTable(c, data, refresh) {
  if (!data.items.length) {
    return h("div", { class: "empty" }, h("strong", {}, "No candidates yet"), "Upload a CSV above or add someone manually.");
  }
  const rows = data.items.map((i) => {
    const cand = i.candidate;
    const lc = i.last_call;
    const live = lc && ACTIVE_CALL.has(lc.status) && !["COMPLETED", "FAILED", "OPTED_OUT", "CALLBACK_REQUESTED"].includes(lc.conversation_state);
    let reason = null;
    if (c.status !== "active") reason = "Launch or resume the campaign first";
    else if (cand.opted_out) reason = "Opted out";
    else if (!i.calling_consent) reason = "No calling consent";
    else if (!CALLABLE.has(i.status)) reason = `Status: ${humanize(i.status)}`;
    return h("tr", {},
      h("td", {}, h("strong", {}, cand.full_name), h("div", { class: "small muted" }, cand.email || "")),
      h("td", { class: "mono" }, cand.phone_number),
      h("td", {}, i.calling_consent ? h("span", { class: "pill ok" }, "Yes") : h("span", { class: "pill bad" }, "No")),
      h("td", {}, pill(i.status), i.callback_time ? h("div", { class: "small muted" }, `Callback ${fmtDateTime(i.callback_time, c.timezone)}`) : null),
      h("td", { class: "num" }, String(i.attempt_count)),
      h("td", {}, lc ? h("a", { href: `#call/${lc.id}`, "data-live": live ? "1" : null },
        live ? statePill(lc.conversation_state) : pill(lc.outcome || lc.status)) : h("span", { class: "muted" }, "—")),
      h("td", {}, can.write() ? h("button", { class: "btn sm", disabled: Boolean(reason), title: reason || "Call now",
        onClick: () => startCalling(c, [cand.id], refresh) }, "Call") : null));
  });
  return h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, ["Name", "Phone", "Consent", "Status", "Attempts", "Last call", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, rows)),
  h("p", { class: "small muted center" }, `${data.total} candidate${data.total === 1 ? "" : "s"}`));
}

function uploadCard(c, after) {
  const input = h("input", { type: "file", accept: ".csv,text/csv", hidden: true, id: "csv-file" });
  const result = h("div", {});
  const drop = h("div", { class: "drop", tabindex: "0", role: "button", "aria-label": "Upload candidate CSV" },
    h("strong", {}, "Drop a CSV file here"), " or click to choose one. ",
    h("span", { class: "small" }, "Columns: full_name, phone_number, email, … consent_calling (yes/no)."));
  const upload = async (file) => {
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    fd.append("campaign_id", c.id);
    clear(result).append(h("p", { class: "muted" }, `Uploading ${file.name}…`));
    try {
      const r = await api("/candidates/upload", { method: "POST", form: fd });
      clear(result).append(
        h("div", { class: r.errors.length ? "notice warn" : "notice" },
          `${r.total_rows} rows read · ${r.created} new · ${r.existing} already known · ${r.enrolled} added to this campaign · `
          + `${r.consents_recorded} consents recorded · ${r.errors.length} rows skipped`),
        r.errors.length ? h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, h("th", {}, "Line"), h("th", {}, "Problem"))),
          h("tbody", {}, r.errors.map((e) => h("tr", {}, h("td", { class: "num" }, String(e.row)), h("td", {}, e.error)))))) : null);
      toast(`${r.enrolled} candidates added.`, "ok");
      await after();
    } catch (e) {
      clear(result).append(h("div", { class: "errorbox" }, e.message));
    } finally { input.value = ""; }
  };
  drop.addEventListener("click", () => input.click());
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); } });
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); upload(e.dataTransfer.files[0]); });
  input.addEventListener("change", () => upload(input.files[0]));
  return h("div", { class: "card" },
    h("div", { class: "card-head flat" }, h("h2", {}, "Upload candidates"),
      h("a", { class: "btn sm", href: "/ui/candidates-template.csv", download: "hirevoice-candidates-template.csv" }, "Download CSV template")),
    h("p", { class: "small muted" }, "Only mark consent_calling = yes for people who actually agreed to be called (e.g. on your application form). Re-uploading the same file creates no duplicates."),
    drop, input, result);
}

async function addCandidate(c, reload) {
  const f = {
    name: h("input", { id: "ac-name", required: true }), phone: h("input", { id: "ac-phone", required: true, placeholder: "98765 43210" }),
    email: h("input", { id: "ac-email", type: "email" }), consent: h("input", { id: "ac-consent", type: "checkbox" }),
    evidence: h("input", { id: "ac-evidence", placeholder: "e.g. Applied via careers page on 12 Nov" }),
  };
  const err = h("div", { class: "errorbox", hidden: true });
  const body = h("div", { class: "stack" }, err,
    h("div", { class: "field" }, h("label", { for: "ac-name" }, "Full name"), f.name),
    h("div", { class: "field" }, h("label", { for: "ac-phone" }, "Phone"), f.phone),
    h("div", { class: "field" }, h("label", { for: "ac-email" }, "Email (optional)"), f.email),
    h("label", { class: "check" }, f.consent, "This person agreed to be called about this role"),
    h("div", { class: "field" }, h("label", { for: "ac-evidence" }, "How was consent given?"), f.evidence));
  await modal({ title: "Add candidate", body, actions: [
    { label: "Cancel" },
    { label: "Add", kind: "primary", onClick: async () => {
      try {
        await api("/candidates", { method: "POST", body: { full_name: f.name.value, phone_number: f.phone.value,
          email: f.email.value || null, campaign_id: c.id, calling_consent: f.consent.checked,
          consent_source: "manual", consent_evidence: f.evidence.value || null } });
        toast("Candidate added.", "ok");
        await reload();
        return false;
      } catch (e) { err.textContent = e.message; err.hidden = false; return true; }
    } }] });
}

// ======================================================================= calls
async function callsTab(c) {
  const box = h("div", {});
  const load = async () => {
    const data = await api(`/campaigns/${c.id}/calls?limit=200`);
    if (!data.items.length) {
      clear(box).append(h("div", { class: "card" }, h("div", { class: "empty" }, h("strong", {}, "No calls yet"),
        c.status === "active" ? "Click “Start calling” at the top to begin." : "Launch the campaign, then start calling.")));
      return;
    }
    clear(box).append(h("div", { class: "card flush" }, h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Candidate", "Started", "Phone status", "Conversation", "Outcome", "Length"].map((t) => h("th", {}, t)))),
      h("tbody", {}, data.items.map((x) => h("tr", { class: "link", tabindex: "0", onClick: () => go(`#call/${x.id}`),
        onKeydown: (e) => { if (e.key === "Enter") go(`#call/${x.id}`); } },
      h("td", {}, h("strong", {}, x.candidate_name), h("div", { class: "small muted" }, `Attempt ${x.attempt_number}`)),
      h("td", { class: "small" }, fmtDateTime(x.created_at, c.timezone)),
      h("td", {}, pill(x.status)), h("td", {}, statePill(x.conversation_state)),
      h("td", {}, x.outcome ? pill(x.outcome) : h("span", { class: "muted" }, "In progress")),
      h("td", { class: "num" }, fmtDuration(x.duration_seconds)))))))));
  };
  await load();
  const timer = setInterval(() => { if (!document.hidden) load().catch(() => {}); }, 6000);
  onLeave(() => clearInterval(timer));
  return box;
}

// ======================================================================= interview slots
async function interviewsTab(c) {
  const tz = c.timezone;
  const today = todayIn(tz);
  const listBox = h("div", {});
  const load = async () => {
    const [slots, bookings] = await Promise.all([
      api(`/campaigns/${c.id}/interview-slots?available_only=false&start_date=${today}&end_date=${addDays(today, 60)}`),
      api(`/campaigns/${c.id}/bookings`),
    ]);
    const byDay = {};
    slots.forEach((s) => { (byDay[fmtDay(s.start_time, tz)] ||= []).push(s); });
    clear(listBox).append(
      h("div", { class: "card flush" },
        h("div", { class: "card-head" }, h("h2", {}, "Upcoming slots"), h("span", { class: "small muted" }, `Times in ${tz}`)),
        slots.length ? h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ["Day", "Time", "Interviewer", "Booked", "Status"].map((t) => h("th", {}, t)))),
          h("tbody", {}, Object.entries(byDay).flatMap(([day, list]) => list.map((s, i) => h("tr", {},
            h("td", {}, i === 0 ? h("strong", {}, day) : ""),
            h("td", {}, `${fmtTime(s.start_time, tz)} – ${fmtTime(s.end_time, tz)}`),
            h("td", {}, s.interviewer_name || "—"),
            h("td", { class: "num" }, `${s.booked_count}/${s.capacity}`),
            h("td", {}, pill(s.status === "open" ? "active" : s.status === "full" ? "completed" : "draft", humanize(s.status)))))))))
          : h("div", { class: "empty" }, h("strong", {}, "No upcoming slots"),
            "Add some above. Without slots the AI will say a recruiter will follow up with interview times.")),
      h("div", { class: "card flush" },
        h("div", { class: "card-head" }, h("h2", {}, "Booked interviews"),
          h("span", { class: "small muted" }, "Candidate and interviewer get an email with a calendar invite")),
        bookings.length ? h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ["Candidate", "When", "Interviewer", "Status", "Emails", ""].map((t) => h("th", {}, t)))),
          h("tbody", {}, bookings.map((b) => h("tr", {},
            h("td", {}, h("strong", {}, b.candidate_name), h("div", { class: "small muted" }, b.candidate_email || "no email")),
            h("td", {}, fmtDateTime(b.start_time, tz)),
            h("td", {}, b.interviewer_name || "—", h("div", { class: "small muted" }, b.interviewer_email || "no email")),
            h("td", {}, pill(b.status === "confirmed" ? "active" : "draft", humanize(b.status))),
            h("td", {}, emailBadges(b)),
            h("td", {}, h("div", { class: "actions" },
              b.call_id ? h("a", { class: "btn sm ghost", href: `#call/${b.call_id}` }, "View call") : null,
              can.write() ? h("button", { class: "btn sm", onClick: () => resendEmails(b, load) }, "Resend emails") : null,
              can.write() && b.status === "confirmed"
                ? h("button", { class: "btn sm danger", onClick: () => cancelBooking(b, tz, load) }, "Cancel") : null)))))))
          : h("div", { class: "empty" }, "No interviews booked yet.")));
  };
  const view = h("div", {}, can.write() ? slotGenerator(c, load) : null, listBox);
  await load();
  return view;
}

const EMAIL_STATE = { sent: ["ok", "Sent"], pending: ["info", "Sending…"], sending: ["info", "Sending…"],
  skipped: ["", "No email"], failed: ["bad", "Failed"] };

function emailBadges(b) {
  const kind = b.status === "cancelled" ? "interview_cancelled" : "interview_booked";
  const current = (b.emails || []).filter((e) => e.kind === kind);
  if (!current.length) return h("span", { class: "muted small" }, "—");
  return h("div", { class: "stack-sm" }, current.map((e) => {
    const [cls, label] = EMAIL_STATE[e.status] || ["", e.status];
    const who = e.recipient_role === "candidate" ? "Candidate" : "Interviewer";
    return h("div", { class: "small", title: e.last_error || e.recipient_email || "" },
      `${who}: `, h("span", { class: `pill ${cls}` }, label));
  }));
}

async function resendEmails(b, reload) {
  try {
    const r = await api(`/interviews/${b.id}/resend-emails`, { method: "POST" });
    toast(r.sent ? `${r.sent} email${r.sent === 1 ? "" : "s"} sent.` : r.queued ? "Emails queued; they will be retried shortly."
      : "No email addresses on file. Add them, then resend.", r.failed ? "bad" : "ok");
  } catch (e) { toast(e.message, "bad"); }
  await reload();
}

async function cancelBooking(b, tz, reload) {
  const ok = await modal({ title: `Cancel ${b.candidate_name}'s interview?`,
    body: h("p", {}, `${fmtDateTime(b.start_time, tz)}. The slot opens up again, and the candidate and interviewer `
      + "get a cancellation email that removes the calendar event."),
    actions: [{ label: "Keep it", value: false }, { label: "Cancel interview", kind: "primary", value: true }] });
  if (!ok) return;
  try { await api(`/interviews/${b.id}/cancel`, { method: "POST" }); toast("Interview cancelled.", "ok"); }
  catch (e) { toast(e.message, "bad"); }
  await reload();
}

function slotGenerator(c, reload) {
  const tz = c.timezone;
  const today = todayIn(tz);
  const f = {
    from: h("input", { id: "sg-from", type: "date", value: addDays(today, 1), min: today, required: true }),
    to: h("input", { id: "sg-to", type: "date", value: addDays(today, 5), min: today, required: true }),
    times: h("input", { id: "sg-times", value: "10:30, 12:00, 15:00, 16:30", required: true }),
    duration: h("input", { id: "sg-dur", type: "number", min: 10, max: 240, value: "45", required: true }),
    capacity: h("input", { id: "sg-cap", type: "number", min: 1, max: 100, value: "1", required: true }),
    interviewer: h("input", { id: "sg-int", placeholder: "Priya Raman" }),
    interviewerEmail: h("input", { id: "sg-int-email", type: "email", placeholder: "priya@company.com" }),
    link: h("input", { id: "sg-link", placeholder: "Meeting link or office address" }),
    weekends: h("input", { id: "sg-we", type: "checkbox" }),
  };
  const err = h("div", { class: "errorbox", hidden: true });
  const field = (id, label, input, help) => h("div", { class: "field" }, h("label", { for: id }, label), input, help ? h("div", { class: "help" }, help) : null);
  const form = h("form", { onSubmit: async (e) => {
    e.preventDefault();
    err.hidden = true;
    const times = f.times.value.split(",").map((t) => t.trim()).filter(Boolean);
    const bad = times.find((t) => !/^\d{1,2}:\d{2}$/.test(t));
    if (bad) { err.textContent = `“${bad}” is not a time like 10:30.`; err.hidden = false; return; }
    const slots = [];
    for (let d = f.from.value; d <= f.to.value; d = addDays(d, 1)) {
      const dow = new Date(`${d}T12:00:00Z`).getUTCDay();
      if (!f.weekends.checked && (dow === 0 || dow === 6)) continue;
      for (const t of times) {
        const start = zonedToUtcIso(d, t.padStart(5, "0"), tz);
        const end = new Date(new Date(start).getTime() + Number(f.duration.value) * 60000).toISOString();
        slots.push({ start_time: start, end_time: end, capacity: Number(f.capacity.value),
          interviewer_name: f.interviewer.value || null, interviewer_email: f.interviewerEmail.value || null,
          location_or_link: f.link.value || null });
      }
    }
    if (!slots.length) { err.textContent = "That date range has no days to schedule (weekends are skipped)."; err.hidden = false; return; }
    if (slots.length > 500) { err.textContent = `That would create ${slots.length} slots; the maximum is 500 at a time.`; err.hidden = false; return; }
    try {
      await api(`/campaigns/${c.id}/interview-slots`, { method: "POST", body: { slots } });
      toast(`${slots.length} interview slots added.`, "ok");
      await reload();
    } catch (ex) { err.textContent = ex.message; err.hidden = false; }
  } },
  err,
  h("div", { class: "row" }, field("sg-from", "From", f.from), field("sg-to", "To", f.to),
    field("sg-times", "Start times", f.times, `24-hour, comma separated (${tz})`)),
  h("div", { class: "row" }, field("sg-dur", "Length (minutes)", f.duration), field("sg-cap", "Candidates per slot", f.capacity),
    field("sg-int", "Interviewer", f.interviewer),
    field("sg-int-email", "Interviewer email", f.interviewerEmail, "Gets the booking email + calendar invite"),
    field("sg-link", "Where", f.link)),
  h("div", { class: "actions" }, h("label", { class: "check" }, f.weekends, "Include weekends"), h("span", { class: "spacer" }),
    h("button", { class: "btn primary", type: "submit" }, "Add slots")));
  return h("div", { class: "card" }, h("h2", {}, "Add interview slots"),
    h("p", { class: "small muted" }, "The AI offers open slots during the call and books the one the candidate picks. A slot is never double-booked."),
    form);
}

// ======================================================================= questions
async function editCriteria(c, q, refresh) {
  const text = h("textarea", { id: "eq-text", rows: 2, value: q.question_text });
  const editor = ruleEditor(q.answer_type, q.qualifying_rule, "eq");
  const err = h("div", { class: "errorbox", hidden: true });
  await modal({ title: "Edit question and criterion", body: h("div", { class: "stack" }, err,
    h("div", { class: "field" }, h("label", { for: "eq-text" }, "Question the AI asks"), text),
    h("div", { class: "section-sub" }, "Qualifying answer: candidates who don't meet it aren't offered an interview "
      + "(if the campaign's screening-round switch is on). Leave empty for no criterion."),
    editor.el),
  actions: [{ label: "Cancel" }, { label: "Save", kind: "primary", onClick: async () => {
    try {
      await api(`/campaigns/${c.id}/screening-questions/${q.id}`, { method: "PATCH",
        body: { question_text: text.value.trim(), qualifying_rule: editor.collect() } });
      toast("Question updated. It applies to future calls.", "ok");
      await refresh();
      return false;
    } catch (e) { err.textContent = e.message; err.hidden = false; return true; }
  } }] });
}

async function questionsTab(c, refresh) {
  const list = c.screening_questions || [];
  const gateOn = c.book_only_if_qualified;
  const hasRules = list.some((q) => q.qualifying_rule);
  const card = h("div", { class: "card flush" },
    h("div", { class: "card-head" }, h("h2", {}, "Screening questions"),
      h("span", { class: "small muted" }, gateOn
        ? (hasRules ? "Screening round on: interviews only for candidates who meet every criterion"
          : "Screening round on, but no criteria set yet: everyone who finishes is offered an interview")
        : "Screening round off: everyone who finishes is offered an interview")),
    list.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["#", "Question", "Type", "Qualifying answer", "Required", ""].map((t) => h("th", {}, t)))),
      h("tbody", {}, list.map((q) => h("tr", {},
        h("td", { class: "num" }, String(q.position)),
        h("td", {}, q.question_text, q.follow_up_hint ? h("div", { class: "small muted" }, `Follow-up: ${q.follow_up_hint}`) : null,
          q.choices ? h("div", { class: "small muted" }, `Options: ${q.choices.join(", ")}`) : null),
        h("td", {}, humanize(q.answer_type)),
        h("td", {}, q.qualifying_rule ? h("span", { class: "pill accent" }, describeRule(q.answer_type, q.qualifying_rule))
          : h("span", { class: "muted small" }, "None")),
        h("td", {}, q.is_required ? "Yes" : "No"),
        h("td", {}, can.write() ? h("button", { class: "btn sm", onClick: () => editCriteria(c, q, refresh) }, "Edit criteria") : null)))))) : h("div", { class: "empty" }, "No questions yet."));
  if (!can.write()) return card;
  const text = h("textarea", { id: "nq-text", rows: 2, required: true });
  const key = h("input", { id: "nq-key", required: true, pattern: "[a-z][a-z0-9_]*" });
  text.addEventListener("input", () => { key.value = slugify(text.value); });
  const type = h("select", { id: "nq-type" }, [["text", "Free text"], ["number", "Number"], ["boolean", "Yes / No"], ["date", "Date"]].map(([v, l]) => h("option", { value: v }, l)));
  const err = h("div", { class: "errorbox", hidden: true });
  const form = h("form", { onSubmit: async (e) => {
    e.preventDefault();
    err.hidden = true;
    try {
      await api(`/campaigns/${c.id}/screening-questions`, { method: "POST", body: { question_text: text.value, question_key: key.value, answer_type: type.value } });
      toast("Question added.", "ok");
      await refresh();
    } catch (ex) { err.textContent = ex.message; err.hidden = false; }
  } }, err,
  h("div", { class: "row" }, h("div", { class: "field" }, h("label", { for: "nq-text" }, "Question"), text)),
  h("div", { class: "row" }, h("div", { class: "field" }, h("label", { for: "nq-type" }, "Answer type"), type),
    h("div", { class: "field" }, h("label", { for: "nq-key" }, "Key"), key)),
  h("button", { class: "btn primary", type: "submit" }, "Add question"));
  return h("div", {}, card, h("div", { class: "card" }, h("h2", {}, "Add a question"),
    h("p", { class: "small muted" }, "New questions are asked on future calls. Candidates already screened won't be re-asked automatically."), form));
}

// ======================================================================= settings
async function settingsTab(c, refresh) {
  if (!can.write()) return h("div", { class: "card" }, h("p", { class: "muted" }, "Only admins and recruiters can change campaign settings."));
  const f = {
    name: h("input", { id: "st-name", value: c.name, required: true }),
    job_location: h("input", { id: "st-loc", value: c.job_location || "" }),
    compensation_info: h("input", { id: "st-comp", value: c.compensation_info || "" }),
    company_introduction: h("textarea", { id: "st-intro", rows: 3, value: c.company_introduction }),
    job_description: h("textarea", { id: "st-desc", rows: 4, value: c.job_description }),
    start: h("input", { id: "st-start", type: "time", value: c.calling_window_start.slice(0, 5) }),
    end: h("input", { id: "st-end", type: "time", value: c.calling_window_end.slice(0, 5) }),
    minutes: h("input", { id: "st-min", type: "number", min: 1, max: 60, value: String(Math.round(c.max_call_duration_seconds / 60)) }),
    attempts: h("input", { id: "st-att", type: "number", min: 1, max: 10, value: String(c.max_attempts_per_candidate) }),
    recording: h("input", { id: "st-rec", type: "checkbox", checked: c.recording_enabled }),
    gate: h("input", { id: "st-gate", type: "checkbox", checked: c.book_only_if_qualified }),
  };
  const field = (id, label, input) => h("div", { class: "field" }, h("label", { for: id }, label), input);
  const err = h("div", { class: "errorbox", hidden: true });
  const form = h("form", { onSubmit: async (e) => {
    e.preventDefault();
    err.hidden = true;
    try {
      await api(`/campaigns/${c.id}`, { method: "PATCH", body: {
        name: f.name.value, job_location: f.job_location.value || null, compensation_info: f.compensation_info.value || null,
        company_introduction: f.company_introduction.value, job_description: f.job_description.value,
        calling_window_start: f.start.value, calling_window_end: f.end.value,
        max_call_duration_seconds: Number(f.minutes.value) * 60, max_attempts_per_candidate: Number(f.attempts.value),
        recording_enabled: f.recording.checked, book_only_if_qualified: f.gate.checked } });
      toast("Settings saved. They apply to new calls.", "ok");
      await refresh();
    } catch (ex) { err.textContent = ex.message; err.hidden = false; }
  } }, err,
  h("div", { class: "row" }, field("st-name", "Campaign name", f.name), field("st-loc", "Location", f.job_location), field("st-comp", "Salary / stipend", f.compensation_info)),
  h("div", { class: "row" }, field("st-intro", "About the company", f.company_introduction)),
  h("div", { class: "row" }, field("st-desc", "Job description", f.job_description)),
  h("div", { class: "row" }, field("st-start", "Call from", f.start), field("st-end", "Call until", f.end),
    field("st-min", "Max call length (min)", f.minutes), field("st-att", "Max attempts", f.attempts)),
  h("label", { class: "check" }, f.recording, "Record calls (only candidates who consented to recording)"),
  h("label", { class: "check" }, f.gate, "Screening round: only offer interviews to candidates who meet every qualifying answer (set on the Questions tab)"),
  h("div", { class: "form-actions" }, h("button", { class: "btn primary", type: "submit" }, "Save settings")));
  return h("div", { class: "card" }, h("h2", {}, "Campaign settings"), form);
}
