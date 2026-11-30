import { api } from "../api.js";
import { clear, fmtDateTime, fmtDuration, h, humanize, pill, statePill } from "../dom.js";
import { onLeave } from "../main.js";

const TERMINAL = new Set(["COMPLETED", "FAILED", "OPTED_OUT", "CALLBACK_REQUESTED"]);

export async function renderCall(id) {
  const root = h("div", {});
  let campaignTz;
  const load = async () => {
    const [call, summary, transcript] = await Promise.all([
      api(`/calls/${id}`), api(`/calls/${id}/summary`), api(`/calls/${id}/transcript`)]);
    if (!campaignTz) {
      try { campaignTz = (await api(`/campaigns/${call.campaign_id}`)).timezone; } catch { campaignTz = undefined; }
    }
    clear(root).append(view(call, summary, transcript, campaignTz));
    return call;
  };
  const call = await load();
  if (!TERMINAL.has(call.conversation_state) || !call.outcome) {
    const timer = setInterval(async () => {
      if (document.hidden) return;
      try {
        const c = await load();
        if (TERMINAL.has(c.conversation_state) && c.outcome) clearInterval(timer);
      } catch { /* keep polling */ }
    }, 4000);
    onLeave(() => clearInterval(timer));
  }
  return root;
}

function answerList(items, empty) {
  if (!items || !items.length) return h("p", { class: "muted small" }, empty);
  return h("div", {}, items.map((a) => h("div", { class: "answer" },
    h("div", { class: "q" }, a.question_text),
    h("div", { class: "a" }, a.answer || "—",
      a.normalized_value !== null && a.normalized_value !== undefined && String(a.normalized_value) !== a.answer
        ? h("span", { class: "muted small" }, `  (${String(a.normalized_value)})`) : null))));
}

function qualificationCard(q) {
  return h("div", { class: "card" },
    h("h2", {}, "Screening criteria ", q.qualified
      ? h("span", { class: "pill ok" }, "Met all criteria")
      : h("span", { class: "pill warn" }, "Did not meet all criteria")),
    h("p", { class: "small muted" }, q.qualified
      ? "Checked against the qualifying answers you set for this campaign."
      : "No interview was offered on the call. The candidate was told the team will review their profile. "
        + "You can still book them yourself if you disagree."),
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Question", "Their answer", "Result"].map((t) => h("th", {}, t)))),
      h("tbody", {}, q.results.map((r) => h("tr", {},
        h("td", {}, r.question_text),
        h("td", {}, r.answer || h("span", { class: "muted" }, "—")),
        h("td", {}, h("span", { class: `pill ${r.met ? "ok" : "warn"}` }, r.met ? "Met" : "Not met"),
          h("div", { class: "small muted" }, r.reason))))))));
}

function view(call, summary, transcript, tz) {
  const s = summary.structured || {};
  const name = (s.candidate && s.candidate.name) || "Candidate";
  const live = !(TERMINAL.has(call.conversation_state) && call.outcome);
  return h("div", {},
    h("div", { class: "crumb" }, h("a", { href: "#campaigns" }, "Campaigns"), " / ",
      h("a", { href: `#campaign/${call.campaign_id}/calls` }, (s.campaign && s.campaign.job_title) || "Campaign"), " / Call"),
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, name),
        h("div", { class: "sub" }, `Attempt ${call.attempt_number} · started ${fmtDateTime(call.created_at, tz)}`,
          live ? " · updating live" : "")),
      h("div", { class: "actions" }, pill(call.status), statePill(call.conversation_state), call.outcome ? pill(call.outcome) : null)),

    live ? h("div", { class: "notice" }, call.conversation_state === "CALLING"
      ? "Dialing the candidate… this page refreshes automatically."
      : "The call is in progress. Answers and the transcript appear here as they are saved.") : null,
    call.failure_reason ? h("div", { class: "notice warn" }, call.failure_reason) : null,

    h("div", { class: "grid cols-2" },
      h("div", { class: "card" }, h("h2", {}, "Summary"),
        h("p", {}, summary.summary || (live ? "Written when the call ends." : "No summary.")),
        h("dl", { class: "facts" },
          h("dt", {}, "Outcome"), h("dd", {}, call.outcome ? humanize(call.outcome) : "—"),
          h("dt", {}, "Interview"), h("dd", {}, s.interview_booking
            ? `${fmtDateTime(s.interview_booking.start_time, tz)}${s.interview_booking.interviewer ? " with " + s.interview_booking.interviewer : ""}`
            : "Not booked"),
          s.callback_requested_for ? [h("dt", {}, "Callback"), h("dd", {}, fmtDateTime(s.callback_requested_for, tz))] : null,
          s.opted_out ? [h("dt", {}, "Opted out"), h("dd", {}, "Yes. HireVoice will not call this person again.")] : null,
          h("dt", {}, "Duration"), h("dd", {}, fmtDuration(call.duration_seconds)),
          h("dt", {}, "AI reply time"), h("dd", {}, call.avg_response_latency_ms
            ? `${(call.avg_response_latency_ms / 1000).toFixed(2)}s avg · ${(call.p95_response_latency_ms / 1000).toFixed(2)}s p95` : "—")),
        h("p", { class: "small muted" }, "For recruiter review. HireVoice does not make hiring decisions.")),
      h("div", { class: "card" }, h("h2", {}, "Screening answers"),
        h("h3", {}, "Confirmed by the candidate"), answerList(s.confirmed_answers, "None yet."),
        h("h3", {}, "Inferred by the AI (please verify)"), answerList(s.inferred_answers, "None."),
        h("h3", {}, "Not answered"),
        s.unanswered_questions && s.unanswered_questions.length
          ? h("ul", { class: "results" }, s.unanswered_questions.map((q) => h("li", {}, q.question_text, q.is_required ? h("span", { class: "pill warn" }, "required") : null)))
          : h("p", { class: "muted small" }, "All questions answered."))),

    s.qualification ? qualificationCard(s.qualification) : null,

    h("div", { class: "card" }, h("h2", {}, "Transcript"),
      transcript.lines.length
        ? h("div", { class: "transcript" }, transcript.lines.map((l) => h("div", { class: `bubble ${l.speaker}` },
          h("div", { class: "who" }, l.speaker === "agent" ? "AI recruiter" : l.speaker === "candidate" ? name : "System"),
          l.text, l.interrupted ? h("div", { class: "cut" }, "Interrupted by the candidate") : null)))
        : h("p", { class: "muted" }, live ? "The conversation will appear here." : "No transcript was recorded for this call.")));
}
