// Screening criteria editor: the HR-defined "qualifying answer" for one question.
import { h } from "../dom.js";

const csv = (s) => s.split(",").map((x) => x.trim()).filter(Boolean);

// Human-readable description of a rule (for tables and summaries).
export function describeRule(type, rule) {
  if (!rule) return "No criterion";
  if (type === "number") {
    if (rule.min != null && rule.max != null) return `Between ${rule.min} and ${rule.max}`;
    if (rule.min != null) return `At least ${rule.min}`;
    if (rule.max != null) return `At most ${rule.max}`;
  }
  if (type === "boolean" && rule.equals != null) return `Must answer ${rule.equals ? "Yes" : "No"}`;
  if (type === "choice" && rule.one_of) return `One of: ${rule.one_of.join(", ")}`;
  if (rule.must_mention) {
    const terms = rule.must_mention.map((t) => t.split("|").join(" / "));
    return `Must mention ${rule.match === "any" ? "any of" : "all of"}: ${terms.join(", ")}`;
  }
  return "No criterion";
}

// Returns { el, collect() } where collect() gives the rule object or null.
export function ruleEditor(type, rule = null, idPrefix = "rule") {
  const id = (s) => `${idPrefix}-${s}`;
  const field = (fid, label, input, help) => h("div", { class: "field" }, h("label", { for: fid }, label), input,
    help ? h("div", { class: "help" }, help) : null);
  rule = rule || {};

  if (type === "number") {
    const min = h("input", { id: id("min"), type: "number", step: "any", value: rule.min ?? "" });
    const max = h("input", { id: id("max"), type: "number", step: "any", value: rule.max ?? "" });
    return {
      el: h("div", { class: "row" }, field(id("min"), "Minimum to qualify", min, "Leave blank for no minimum"),
        field(id("max"), "Maximum to qualify", max)),
      collect: () => {
        const r = {};
        if (min.value !== "") r.min = Number(min.value);
        if (max.value !== "") r.max = Number(max.value);
        return Object.keys(r).length ? r : null;
      },
    };
  }
  if (type === "boolean") {
    const sel = h("select", { id: id("eq"), value: rule.equals === true ? "yes" : rule.equals === false ? "no" : "" },
      h("option", { value: "" }, "No criterion"), h("option", { value: "yes" }, "Must answer Yes"),
      h("option", { value: "no" }, "Must answer No"));
    return { el: h("div", { class: "row" }, field(id("eq"), "To qualify", sel)),
      collect: () => (sel.value ? { equals: sel.value === "yes" } : null) };
  }
  if (type === "choice") {
    const inp = h("input", { id: id("oneof"), value: (rule.one_of || []).join(", "), placeholder: "Intermediate, Advanced" });
    return { el: h("div", { class: "row" }, field(id("oneof"), "Acceptable options", inp, "Comma separated, exactly as in the options list")),
      collect: () => (csv(inp.value).length ? { one_of: csv(inp.value) } : null) };
  }
  if (type === "text") {
    const inp = h("input", { id: id("mention"), value: (rule.must_mention || []).join(", "),
      placeholder: "kotlin, jetpack compose|compose" });
    const match = h("select", { id: id("match"), value: rule.match || "all" },
      h("option", { value: "all" }, "All of them"), h("option", { value: "any" }, "At least one"));
    return {
      el: h("div", { class: "row" },
        field(id("mention"), "Must mention", inp, "Comma separated skills/keywords. Use | for alternatives, e.g. jetpack compose|compose"),
        field(id("match"), "Required", match)),
      collect: () => (csv(inp.value).length ? { must_mention: csv(inp.value), match: match.value } : null),
    };
  }
  return { el: h("p", { class: "small muted" }, "Date questions have no qualifying criterion."), collect: () => null };
}
