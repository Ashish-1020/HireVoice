// HireVoice dashboard: app shell + hash router.
import { api, session } from "./api.js";
import { append, clear, h } from "./dom.js";
import { renderLogin, renderRegister } from "./views/auth.js";
import { renderCampaigns } from "./views/campaigns.js";
import { renderCampaignNew } from "./views/campaign-new.js";
import { renderCampaignDetail } from "./views/campaign-detail.js";
import { renderCall } from "./views/call.js";
import { renderTeam } from "./views/team.js";

export const state = { me: null, config: null };

// Views register timers/cleanup here; they are cleared on every navigation.
const cleanups = [];
export function onLeave(fn) { cleanups.push(fn); }

export const can = {
  write: () => state.me && state.me.role !== "viewer",
  admin: () => state.me && state.me.role === "admin",
};

export function go(hash) {
  if (location.hash === hash) route();
  else location.hash = hash;
}

const mark = h("span", { class: "brand-mark" });
mark.innerHTML = '<svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M5 9v6M9 6v12M13 9v6M17 11v2" stroke="white" stroke-width="2.2" stroke-linecap="round"/></svg>';

function renderShell(active) {
  const bar = document.getElementById("topbar");
  clear(bar);
  if (!state.me) { bar.hidden = true; return; }
  bar.hidden = false;
  const link = (href, label, key) => h("a", { href, "aria-current": active === key ? "page" : null }, label);
  append(bar, h("div", { class: "topbar-inner" },
    h("a", { class: "brand", href: "#campaigns" }, mark.cloneNode(true), "HireVoice"),
    h("nav", { class: "nav", "aria-label": "Main" },
      link("#campaigns", "Campaigns", "campaigns"),
      can.admin() ? link("#team", "Team", "team") : null),
    h("div", { class: "user" },
      h("span", { class: "email" }, h("strong", {}, state.me.full_name), ` · ${state.me.role}`),
      h("button", { class: "btn sm ghost", type: "button", onClick: logout }, "Sign out"))));
}

function renderBanner() {
  const b = document.getElementById("banner");
  const c = state.config;
  if (c && c.telephony_provider === "mock") {
    b.textContent = "Demo mode: calls are recorded in HireVoice but no phone actually rings (TELEPHONY_PROVIDER=mock).";
    b.hidden = false;
  } else if (c && c.telephony_provider === "exotel" && c.environment !== "production") {
    b.textContent = `Test mode (${c.environment}): real calls go only to numbers in TEST_PHONE_ALLOWLIST.`;
    b.hidden = false;
  } else b.hidden = true;
}

function logout() {
  session.clear();
  state.me = null;
  go("#login");
}

session.onUnauthorized(() => { state.me = null; if (!location.hash.startsWith("#login")) location.hash = "#login"; });

async function ensureMe() {
  if (state.me || !session.token) return state.me;
  try { state.me = await api("/auth/me"); } catch { state.me = null; }
  return state.me;
}

async function route() {
  while (cleanups.length) { try { cleanups.pop()(); } catch { /* ignore */ } }
  const app = document.getElementById("app");
  const parts = (location.hash.replace(/^#/, "") || "campaigns").split("/");
  const [page, id, tab] = parts;

  if (!state.config) {
    try { state.config = await api("/auth/config"); } catch { state.config = { self_registration: false }; }
    renderBanner();
  }
  const me = await ensureMe();
  if (!me && page !== "login" && page !== "register") { location.hash = "#login"; return; }
  if (me && (page === "login" || page === "register")) { location.hash = "#campaigns"; return; }

  renderShell(page === "campaign" || page === "call" ? "campaigns" : page);
  clear(app);
  app.append(h("p", { class: "loading" }, "Loading…"));
  try {
    let view;
    if (page === "login") view = await renderLogin();
    else if (page === "register") view = await renderRegister();
    else if (page === "campaigns" && id === "new") view = await renderCampaignNew();
    else if (page === "campaigns") view = await renderCampaigns();
    else if (page === "campaign" && id) view = await renderCampaignDetail(id, tab || "overview");
    else if (page === "call" && id) view = await renderCall(id);
    else if (page === "team" && can.admin()) view = await renderTeam();
    else view = h("div", { class: "empty" }, h("strong", {}, "Page not found"), h("a", { href: "#campaigns" }, "Back to campaigns"));
    clear(app);
    app.append(view);
    app.focus({ preventScroll: true });
  } catch (err) {
    clear(app);
    app.append(h("div", { class: "card" }, h("div", { class: "errorbox" }, err.message || String(err)),
      h("a", { href: "#campaigns", class: "btn" }, "Back to campaigns")));
  }
}

export async function signedIn(tokenResponse) {
  session.set(tokenResponse.access_token);
  state.me = null;
  await ensureMe();
  go("#campaigns");
}

window.addEventListener("hashchange", route);
route();
