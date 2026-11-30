// Thin client for the HireVoice REST API (same origin, JWT bearer auth).

const BASE = "/api/v1";
const TOKEN_KEY = "hirevoice.token";

export class ApiError extends Error {
  constructor(message, status, code) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function readToken() {
  try { return localStorage.getItem(TOKEN_KEY); } catch { return null; }
}

let token = readToken();
let onUnauthorized = () => {};

export const session = {
  get token() { return token; },
  set(t) { token = t; try { localStorage.setItem(TOKEN_KEY, t); } catch { /* private mode */ } },
  clear() { token = null; try { localStorage.removeItem(TOKEN_KEY); } catch { /* ignore */ } },
  onUnauthorized(fn) { onUnauthorized = fn; },
};

function messageFrom(data, status) {
  if (!data) return `Request failed (HTTP ${status})`;
  const d = data.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) {
    // FastAPI validation errors: [{loc: [...], msg: "..."}]
    return d.map((e) => {
      const loc = (e.loc || []).filter((p) => p !== "body").join(" → ");
      return loc ? `${loc}: ${e.msg}` : e.msg;
    }).join("\n");
  }
  return `Request failed (HTTP ${status})`;
}

export async function api(path, { method = "GET", body, form, urlencoded, headers = {} } = {}) {
  const opts = { method, headers: { ...headers } };
  if (token) opts.headers.Authorization = `Bearer ${token}`;
  if (form) opts.body = form;
  else if (urlencoded) opts.body = new URLSearchParams(urlencoded);
  else if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(BASE + path, opts);
  } catch {
    throw new ApiError("Can't reach the HireVoice server. Check that it is running.", 0);
  }
  if (res.status === 401 && path !== "/auth/token") {
    session.clear();
    onUnauthorized();
    throw new ApiError("Your session has expired. Please sign in again.", 401);
  }
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(messageFrom(data, res.status), res.status, data && data.code);
  return data;
}
