import { api } from "../api.js";
import { h, slugify, toast } from "../dom.js";
import { go } from "../main.js";
import { ruleEditor } from "./rules.js";

const TIMEZONES = ["Asia/Kolkata", "Asia/Dubai", "Asia/Singapore", "Europe/London", "America/New_York", "UTC"];
const LANGUAGES = [["en-IN", "English (India)"], ["hi-IN", "Hindi"], ["ta-IN", "Tamil"], ["te-IN", "Telugu"],
  ["kn-IN", "Kannada"], ["mr-IN", "Marathi"], ["bn-IN", "Bengali"]];
const VOICES = ["marin", "cedar", "alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse"];
const ANSWER_TYPES = [["text", "Free text"], ["number", "Number"], ["boolean", "Yes / No"], ["choice", "Pick one option"], ["date", "Date"]];

const STARTER_QUESTIONS = [
  { question_text: "How many years of relevant experience do you have?", answer_type: "number" },
  { question_text: "What is your notice period?", answer_type: "text" },
  { question_text: "Are you comfortable with the job location?", answer_type: "boolean" },
];

function field(id, label, input, help) {
  input.id = id;
  return h("div", { class: "field" }, h("label", { for: id }, label), input, help ? h("div", { class: "help" }, help) : null);
}
const opt = (value, label) => h("option", { value }, label ?? value);

export async function renderCampaignNew() {
  const err = h("div", { class: "errorbox", hidden: true });
  const el = {
    name: h("input", { required: true, maxlength: 200, placeholder: "Backend Engineer – Pune, Dec 2026" }),
    company_name: h("input", { required: true, maxlength: 200 }),
    company_introduction: h("textarea", { required: true, rows: 3, placeholder: "One or two sentences the AI can say about your company." }),
    job_title: h("input", { required: true, maxlength: 200 }),
    job_location: h("input", { maxlength: 300, placeholder: "Pune (hybrid, 3 days in office)" }),
    job_description: h("textarea", { required: true, rows: 4, placeholder: "Responsibilities and what the role involves." }),
    compensation_info: h("input", { maxlength: 2000, placeholder: "INR 12–18 LPA (leave blank to not disclose)" }),
    required_skills: h("input", { placeholder: "Python, PostgreSQL, REST APIs" }),
    eligibility_requirements: h("textarea", { rows: 2, placeholder: "One per line, e.g. 2+ years backend experience" }),
    min_experience_years: h("input", { type: "number", min: 0, max: 60, step: "0.5" }),
    language: h("select", { value: "en-IN" }, LANGUAGES.map(([v, l]) => opt(v, l))),
    timezone: h("select", { value: "Asia/Kolkata" }, TIMEZONES.map((t) => opt(t))),
    calling_window_start: h("input", { type: "time", value: "10:00", required: true }),
    calling_window_end: h("input", { type: "time", value: "19:00", required: true }),
    max_call_minutes: h("input", { type: "number", min: 1, max: 60, value: "8", required: true }),
    max_attempts_per_candidate: h("input", { type: "number", min: 1, max: 10, value: "2", required: true }),
    retry_interval_minutes: h("input", { type: "number", min: 15, max: 10080, value: "240", required: true }),
    recording_enabled: h("input", { type: "checkbox" }),
    book_only_if_qualified: h("input", { type: "checkbox", checked: true }),
    agent_name: h("input", { value: "Asha", maxlength: 100, required: true }),
    voice: h("select", { value: "marin" }, VOICES.map((v) => opt(v))),
    personality: h("textarea", { rows: 2, placeholder: "Friendly, professional and concise." }),
    speaking_instructions: h("textarea", { rows: 2, placeholder: "Use simple English. Confirm numbers back to the candidate." }),
  };

  // ---------- screening question builder ----------
  const qList = h("div", {});
  let qCounter = 0;
  const addQuestion = (q = {}) => {
    q = { ...q };
    const text = h("textarea", { rows: 2, required: true, maxlength: 2000, value: q.question_text || "" });
    const key = h("input", { required: true, maxlength: 100, pattern: "[a-z][a-z0-9_]*", value: q.question_key || "" });
    let keyTouched = Boolean(q.question_key);
    key.addEventListener("input", () => { keyTouched = true; });
    const syncKey = () => { if (!keyTouched) key.value = slugify(text.value); };
    text.addEventListener("input", syncKey);
    syncKey();
    const type = h("select", { value: q.answer_type || "text" }, ANSWER_TYPES.map(([v, l]) => opt(v, l)));
    const choices = h("input", { placeholder: "Immediate, 15 days, 30 days, 60+ days" });
    const choicesField = h("div", { class: "field" }, h("label", {}, "Options (comma separated)"), choices);
    const toggleChoices = () => { choicesField.hidden = type.value !== "choice"; choices.required = type.value === "choice"; };
    type.addEventListener("change", toggleChoices);
    const required = h("input", { type: "checkbox", checked: q.is_required !== false });
    const hint = h("input", { maxlength: 2000, placeholder: "e.g. If they answer in months, convert to days" });
    // HR's pass criterion for this question (screening round)
    const ruleBox = h("div", { class: "rulebox" });
    const ruleId = `q${(qCounter += 1)}`;
    let editor = null;
    const renderRule = () => {
      editor = ruleEditor(type.value, q.qualifying_rule, ruleId);
      ruleBox.replaceChildren(h("div", { class: "section-sub" }, "Qualifying answer (optional): candidates who don't meet it "
        + "aren't offered an interview; you review them instead."), editor.el);
    };
    type.addEventListener("change", () => { q.qualifying_rule = null; renderRule(); });
    renderRule();
    const row = h("div", { class: "qrow" },
      h("div", { class: "qrow-head" }, h("span", { class: "qnum" }, "Question"),
        h("button", { type: "button", class: "btn sm ghost", onClick: () => { row.remove(); renumber(); } }, "Remove")),
      h("div", { class: "row" }, h("div", { class: "field" }, h("label", {}, "What should the AI ask?"), text)),
      h("div", { class: "row" },
        h("div", { class: "field" }, h("label", {}, "Answer type"), type),
        h("div", { class: "field" }, h("label", {}, "Key (used in reports)"), key),
        h("label", { class: "check" }, required, "Required")),
      h("div", { class: "row" }, choicesField,
        h("div", { class: "field" }, h("label", {}, "Follow-up hint for the AI (optional)"), hint)),
      ruleBox);
    row.collect = () => ({
      question_text: text.value.trim(), question_key: key.value.trim(), answer_type: type.value,
      choices: type.value === "choice" ? choices.value.split(",").map((s) => s.trim()).filter(Boolean) : null,
      is_required: required.checked, follow_up_hint: hint.value.trim() || null,
      qualifying_rule: editor ? editor.collect() : null,
    });
    toggleChoices();
    qList.append(row);
    renumber();
  };
  const renumber = () => qList.querySelectorAll(".qnum").forEach((n, i) => { n.textContent = `Question ${i + 1}`; });
  STARTER_QUESTIONS.forEach(addQuestion);

  // ---------- submit ----------
  const lines = (s) => s.split("\n").map((x) => x.trim()).filter(Boolean);
  const buildPayload = (status) => ({
    name: el.name.value.trim(),
    status,
    company_name: el.company_name.value.trim(),
    company_introduction: el.company_introduction.value.trim(),
    job_title: el.job_title.value.trim(),
    job_description: el.job_description.value.trim(),
    job_location: el.job_location.value.trim() || null,
    compensation_info: el.compensation_info.value.trim() || null,
    required_skills: el.required_skills.value.split(",").map((s) => s.trim()).filter(Boolean),
    eligibility_requirements: lines(el.eligibility_requirements.value),
    min_experience_years: el.min_experience_years.value ? Number(el.min_experience_years.value) : null,
    language: el.language.value,
    timezone: el.timezone.value,
    calling_window_start: el.calling_window_start.value,
    calling_window_end: el.calling_window_end.value,
    max_call_duration_seconds: Math.round(Number(el.max_call_minutes.value) * 60),
    max_attempts_per_candidate: Number(el.max_attempts_per_candidate.value),
    retry_interval_minutes: Number(el.retry_interval_minutes.value),
    recording_enabled: el.recording_enabled.checked,
    book_only_if_qualified: el.book_only_if_qualified.checked,
    agent_configuration: {
      agent_name: el.agent_name.value.trim(), voice: el.voice.value,
      personality: el.personality.value.trim() || null, speaking_instructions: el.speaking_instructions.value.trim() || null,
    },
    screening_questions: uniqueKeys([...qList.children].map((r, i) => ({ ...r.collect(), position: i + 1 }))),
  });
  // Similar questions can produce the same key; the server requires unique keys.
  function uniqueKeys(questions) {
    const seen = new Set();
    return questions.map((q) => {
      let key = q.question_key || "question";
      for (let n = 2; seen.has(key); n += 1) key = `${q.question_key}_${n}`;
      seen.add(key);
      return { ...q, question_key: key };
    });
  }

  const saveDraft = h("button", { type: "submit", class: "btn", value: "draft" }, "Save as draft");
  const launch = h("button", { type: "submit", class: "btn primary", value: "active" }, "Save and launch");
  const form = h("form", {
    onSubmit: async (e) => {
      e.preventDefault();
      const status = (e.submitter && e.submitter.value) || "draft";
      err.hidden = true;
      saveDraft.disabled = launch.disabled = true;
      try {
        const created = await api("/campaigns", { method: "POST", body: buildPayload(status) });
        toast(status === "active" ? "Campaign launched. Next: add candidates." : "Draft saved.", "ok");
        go(`#campaign/${created.id}/candidates`);
      } catch (ex) {
        err.textContent = ex.message;
        err.hidden = false;
        err.scrollIntoView({ behavior: "smooth", block: "center" });
      } finally { saveDraft.disabled = launch.disabled = false; }
    },
  },
  err,
  h("div", { class: "card" },
    h("div", { class: "section-title" }, "Role and company"),
    h("p", { class: "section-sub" }, "The AI only shares what you write here. Anything left blank, it says a recruiter will follow up on."),
    h("div", { class: "row" }, field("f-name", "Campaign name", el.name), field("f-company", "Company name", el.company_name)),
    h("div", { class: "row" }, field("f-intro", "About the company", el.company_introduction)),
    h("div", { class: "row" }, field("f-title", "Job title", el.job_title), field("f-loc", "Location", el.job_location)),
    h("div", { class: "row" }, field("f-desc", "Job description", el.job_description)),
    h("div", { class: "row" }, field("f-comp", "Salary / stipend", el.compensation_info),
      field("f-minexp", "Minimum experience (years)", el.min_experience_years)),
    h("div", { class: "row" }, field("f-skills", "Required skills", el.required_skills, "Comma separated"),
      field("f-elig", "Eligibility requirements", el.eligibility_requirements, "One per line"))),
  h("div", { class: "card" },
    h("div", { class: "section-title" }, "Screening questions"),
    h("p", { class: "section-sub" }, "Asked in this order, conversationally. Answers are saved as confirmed, inferred or unanswered."),
    qList,
    h("button", { type: "button", class: "btn", onClick: () => addQuestion({}) }, "+ Add question"),
    h("label", { class: "check gate" }, el.book_only_if_qualified,
      "Screening round: only offer an interview when the candidate meets every qualifying answer above. "
      + "Others are thanked and left for your review (they are never told they were rejected).")),
  h("div", { class: "card" },
    h("div", { class: "section-title" }, "Calling rules"),
    h("p", { class: "section-sub" }, "Calls only start inside these hours (in the campaign's timezone) and only to candidates with calling consent."),
    h("div", { class: "row" }, field("f-tz", "Timezone", el.timezone), field("f-lang", "Conversation language", el.language)),
    h("div", { class: "row" }, field("f-start", "Call from", el.calling_window_start), field("f-end", "Call until", el.calling_window_end),
      field("f-maxmin", "Max call length (minutes)", el.max_call_minutes)),
    h("div", { class: "row" }, field("f-att", "Max attempts per candidate", el.max_attempts_per_candidate),
      field("f-retry", "Wait between attempts (minutes)", el.retry_interval_minutes),
      h("label", { class: "check" }, el.recording_enabled, "Record calls (only candidates who consented to recording)"))),
  h("div", { class: "card" },
    h("div", { class: "section-title" }, "AI recruiter"),
    h("p", { class: "section-sub" }, "The AI always introduces itself as an AI recruitment assistant."),
    h("div", { class: "row" }, field("f-agent", "Name", el.agent_name), field("f-voice", "Voice", el.voice)),
    h("div", { class: "row" }, field("f-pers", "Personality", el.personality),
      field("f-speak", "Speaking instructions", el.speaking_instructions))),
  h("div", { class: "form-actions" }, h("a", { href: "#campaigns", class: "btn ghost" }, "Cancel"), saveDraft, launch));

  return h("div", {},
    h("div", { class: "crumb" }, h("a", { href: "#campaigns" }, "Campaigns"), " / New"),
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "New campaign"),
      h("div", { class: "sub" }, "Describe the role, the questions to ask, and when the AI may call."))),
    form);
}
