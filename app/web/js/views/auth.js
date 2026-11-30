import { api } from "../api.js";
import { h, slugify } from "../dom.js";
import { signedIn, state } from "../main.js";

function brand() {
  const mark = h("span", { class: "brand-mark" });
  mark.innerHTML = '<svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M5 9v6M9 6v12M13 9v6M17 11v2" stroke="white" stroke-width="2.2" stroke-linecap="round"/></svg>';
  return h("div", { class: "brand" }, mark, "HireVoice");
}

function field(label, input, help) {
  return h("div", { class: "field" }, h("label", { for: input.id }, label), input, help ? h("div", { class: "help" }, help) : null);
}

export async function renderLogin() {
  const err = h("div", { class: "errorbox", hidden: true });
  const email = h("input", { id: "login-email", type: "email", autocomplete: "username", required: true });
  const password = h("input", { id: "login-password", type: "password", autocomplete: "current-password", required: true });
  const btn = h("button", { class: "btn primary lg block", type: "submit" }, "Sign in");
  const form = h("form", {
    class: "stack",
    onSubmit: async (e) => {
      e.preventDefault();
      err.hidden = true;
      btn.disabled = true;
      try {
        const tok = await api("/auth/token", { method: "POST", urlencoded: { username: email.value, password: password.value } });
        await signedIn(tok);
      } catch (ex) {
        err.textContent = ex.status === 429 ? "Too many attempts. Wait a minute and try again." : ex.message;
        err.hidden = false;
      } finally { btn.disabled = false; }
    },
  }, err, field("Work email", email), field("Password", password), btn);

  return h("div", { class: "auth" },
    h("div", { class: "card" }, brand(),
      h("h1", { class: "center" }, "Sign in"),
      h("p", { class: "muted center mt0" }, "Run AI screening calls for your open roles."),
      form),
    state.config && state.config.self_registration
      ? h("p", { class: "switch" }, "New to HireVoice? ", h("a", { href: "#register" }, "Create your organization"))
      : h("p", { class: "switch small" }, "Ask your HireVoice admin for an account."));
}

export async function renderRegister() {
  if (!(state.config && state.config.self_registration)) {
    return h("div", { class: "auth" }, h("div", { class: "card" }, brand(),
      h("p", {}, "Registration is turned off on this server. Ask your admin to create an account for you."),
      h("a", { href: "#login", class: "btn" }, "Back to sign in")));
  }
  const err = h("div", { class: "errorbox", hidden: true });
  const org = h("input", { id: "reg-org", required: true, placeholder: "Acme Talent" });
  const slug = h("input", { id: "reg-slug", required: true, pattern: "[a-z0-9][a-z0-9\\-]*", placeholder: "acme-talent" });
  let slugTouched = false;
  slug.addEventListener("input", () => { slugTouched = true; });
  org.addEventListener("input", () => { if (!slugTouched) slug.value = slugify(org.value, 60).replace(/_/g, "-").replace(/^q-/, ""); });
  const name = h("input", { id: "reg-name", required: true, autocomplete: "name" });
  const email = h("input", { id: "reg-email", type: "email", required: true, autocomplete: "email" });
  const password = h("input", { id: "reg-password", type: "password", required: true, minlength: 10, autocomplete: "new-password" });
  const btn = h("button", { class: "btn primary lg block", type: "submit" }, "Create organization");
  const form = h("form", {
    onSubmit: async (e) => {
      e.preventDefault();
      err.hidden = true;
      btn.disabled = true;
      try {
        const tok = await api("/auth/register", { method: "POST", body: {
          organization_name: org.value, organization_slug: slug.value, full_name: name.value,
          email: email.value, password: password.value } });
        await signedIn(tok);
      } catch (ex) { err.textContent = ex.message; err.hidden = false; } finally { btn.disabled = false; }
    },
  }, err,
  h("div", { class: "row" }, field("Organization name", org)),
  h("div", { class: "row" }, field("Short ID", slug, "Lowercase letters, numbers and dashes.")),
  h("div", { class: "row" }, field("Your name", name)),
  h("div", { class: "row" }, field("Work email", email)),
  h("div", { class: "row" }, field("Password", password, "At least 10 characters.")),
  btn);
  return h("div", { class: "auth" },
    h("div", { class: "card" }, brand(), h("h1", { class: "center" }, "Create your organization"),
      h("p", { class: "muted center mt0" }, "You'll be the admin and can invite recruiters later."),
      form),
    h("p", { class: "switch" }, "Already have an account? ", h("a", { href: "#login" }, "Sign in")));
}
