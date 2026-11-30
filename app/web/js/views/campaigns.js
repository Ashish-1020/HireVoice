import { api } from "../api.js";
import { fmtDateTime, h, pill } from "../dom.js";
import { can, go } from "../main.js";

export async function renderCampaigns() {
  const data = await api("/campaigns?limit=200");
  const newBtn = can.write() ? h("a", { class: "btn primary", href: "#campaigns/new" }, "+ New campaign") : null;

  const head = h("div", { class: "page-head" },
    h("div", {}, h("h1", {}, "Campaigns"),
      h("div", { class: "sub" }, "Each campaign is one open role: the job details, the screening questions and who to call.")),
    h("div", { class: "actions" }, newBtn));

  if (!data.items.length) {
    return h("div", {}, head, h("div", { class: "card" }, h("div", { class: "empty" },
      h("strong", {}, "No campaigns yet"),
      h("p", {}, "Create a campaign for a role, upload candidates, then start calling."),
      newBtn)));
  }

  const rows = data.items.map((c) => h("tr", { class: "link", tabindex: "0",
    onClick: () => go(`#campaign/${c.id}`), onKeydown: (e) => { if (e.key === "Enter") go(`#campaign/${c.id}`); } },
    h("td", {}, h("strong", {}, c.name), h("div", { class: "small muted" }, c.company_name)),
    h("td", {}, c.job_title, h("div", { class: "small muted" }, c.job_location || "")),
    h("td", {}, pill(c.status)),
    h("td", { class: "small muted" }, `${c.calling_window_start.slice(0, 5)}–${c.calling_window_end.slice(0, 5)} · ${c.timezone}`),
    h("td", { class: "small muted" }, fmtDateTime(c.created_at))));

  return h("div", {}, head,
    h("div", { class: "card flush" }, h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Campaign"), h("th", {}, "Role"), h("th", {}, "Status"),
        h("th", {}, "Calling hours"), h("th", {}, "Created"))),
      h("tbody", {}, rows)))));
}
