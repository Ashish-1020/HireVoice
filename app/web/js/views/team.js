import { api } from "../api.js";
import { fmtDateTime, h, humanize, toast } from "../dom.js";
import { go } from "../main.js";

export async function renderTeam() {
  const users = await api("/auth/users");
  const f = {
    name: h("input", { id: "tm-name", required: true }),
    email: h("input", { id: "tm-email", type: "email", required: true }),
    password: h("input", { id: "tm-pass", type: "password", required: true, minlength: 10, autocomplete: "new-password" }),
    role: h("select", { id: "tm-role", value: "recruiter" },
      h("option", { value: "recruiter" }, "Recruiter – runs campaigns and calls"),
      h("option", { value: "viewer" }, "Viewer – read-only"),
      h("option", { value: "admin" }, "Admin – everything, including team and data deletion")),
  };
  const err = h("div", { class: "errorbox", hidden: true });
  const field = (id, label, input, help) => h("div", { class: "field" }, h("label", { for: id }, label), input, help ? h("div", { class: "help" }, help) : null);
  const form = h("form", { onSubmit: async (e) => {
    e.preventDefault();
    err.hidden = true;
    try {
      await api("/auth/users", { method: "POST", body: { full_name: f.name.value, email: f.email.value, password: f.password.value, role: f.role.value } });
      toast(`${f.name.value} can now sign in.`, "ok");
      go("#team");
    } catch (ex) { err.textContent = ex.message; err.hidden = false; }
  } }, err,
  h("div", { class: "row" }, field("tm-name", "Full name", f.name), field("tm-email", "Work email", f.email)),
  h("div", { class: "row" }, field("tm-pass", "Temporary password", f.password, "At least 10 characters. Share it securely."), field("tm-role", "Role", f.role)),
  h("button", { class: "btn primary", type: "submit" }, "Add team member"));

  return h("div", {},
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Team"), h("div", { class: "sub" }, "People in your organization who can use HireVoice."))),
    h("div", { class: "card flush" }, h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Name", "Email", "Role", "Added"].map((t) => h("th", {}, t)))),
      h("tbody", {}, users.map((u) => h("tr", {}, h("td", {}, h("strong", {}, u.full_name)), h("td", {}, u.email),
        h("td", {}, humanize(u.role)), h("td", { class: "small muted" }, u.created_at ? fmtDateTime(u.created_at) : "—"))))))),
    h("div", { class: "card" }, h("h2", {}, "Add a team member"), form));
}
