// Data layer. Live mode calls the CRI product API (/product) with the institution's access
// key; preview mode answers the same requests from labelled sample data in the browser.
import { preview } from "./preview.js";

const store = (() => { try { return window.sessionStorage; } catch { return null; } })();
const KEY = "lombard.session";

export const session = {
  get() { try { return JSON.parse(store?.getItem(KEY) || "null"); } catch { return null; } },
  set(v) { try { store?.setItem(KEY, JSON.stringify(v)); } catch { /* storage unavailable: session lasts for this page */ } this._mem = v; },
  clear() { try { store?.removeItem(KEY); } catch { /* ignore */ } this._mem = null; },
  current() { return this.get() || this._mem || null; },
};

export class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map((d) => d.msg || JSON.stringify(d)).join("; ") : JSON.stringify(detail));
    this.status = status; this.detail = detail;
  }
}

const uuid = () => (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`);

// key: an access key (Bearer), or null for a Google sign-in session (HttpOnly cookie; the
// X-Lombard header tells the platform to use the Lombard session and cannot be set cross-site).
async function live(method, path, body, key) {
  const headers = { Accept: "application/json" };
  if (key) headers.Authorization = `Bearer ${key}`; else headers["X-Lombard"] = "1";
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") headers["Idempotency-Key"] = uuid();
  let r;
  try {
    // "!/path" addresses a platform endpoint outside /product (webhooks).
    const url = path.startsWith("!") ? path.slice(1) : `/product${path}`;
    r = await fetch(url, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), credentials: key ? "omit" : "same-origin", cache: "no-store" });
  } catch (e) { throw new ApiError(0, "Can't reach the service. Check your connection and try again."); }
  const text = await r.text();
  let data = null; try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
  if (!r.ok) {
    if (r.status === 401 && path !== "/whoami") { session.clear(); location.hash = "#/signin?error=expired"; }
    throw new ApiError(r.status, data?.detail ?? r.statusText);
  }
  return data;
}

// GET cache for stale-while-revalidate rendering (instant back-navigation).
const cache = new Map();
export const api = {
  mode() { return session.current()?.mode || null; },
  async req(method, path, body) {
    const s = session.current();
    if (!s) throw new ApiError(401, "Signed out");
    const out = s.mode === "preview" ? await preview.request(method, path, body) : await live(method, path, body, s.mode === "sso" ? null : s.key);
    if (method === "GET") cache.set(path, out); else cache.clear();
    return out;
  },
  get: (p) => api.req("GET", p),
  post: (p, b = {}) => api.req("POST", p, b),
  put: (p, b = {}) => api.req("PUT", p, b),
  del: (p) => api.req("DELETE", p),
  cached: (p) => cache.get(p),
  clearCache: () => cache.clear(),
  // Poll a computation job until it finishes; onTick receives the job.
  async job(jobId, onTick, { interval = 900, timeout = 300000 } = {}) {
    const t0 = Date.now();
    for (;;) {
      const j = await api.get(`/jobs/${encodeURIComponent(jobId)}`);
      onTick && onTick(j, Date.now() - t0);
      if (["done", "completed", "succeeded", "failed", "error", "cancelled"].includes(j.status)) return j;
      if (Date.now() - t0 > timeout) throw new ApiError(504, "The computation is taking longer than expected; it continues in the background.");
      await new Promise((r) => setTimeout(r, interval));
    }
  },
  async signInWithKey(key) {
    const who = await live("GET", "/whoami", undefined, key);
    session.set({ mode: "live", key, who });
    return who;
  },
  signInPreview() { session.set({ mode: "preview", who: preview.who }); preview.reset(); },
  // Resume a Google sign-in session (after the redirect back from Google, or in a new tab).
  async resume() {
    try { const who = await live("GET", "/whoami", undefined, null); session.set({ mode: "sso", who }); return who; }
    catch { return null; }
  },
  async googleAvailable() {
    try { const r = await fetch("/console/auth/config", { credentials: "omit" }); return !!(await r.json()).lombard; } catch { return false; }
  },
  startGoogle() { location.href = "/console/auth/start?app=lombard"; },
  async signOut() {
    const s = session.current();
    session.clear(); cache.clear();
    if (s?.mode === "sso") { try { await fetch("/console/auth/logout?app=lombard", { method: "POST", credentials: "same-origin" }); } catch { /* the session expires anyway */ } }
  },
};

// Run several GETs in parallel; failures of optional ones resolve to null.
export async function load(paths, optional = []) {
  const out = await Promise.all(paths.map((p) => api.get(p).catch((e) => { if (optional.includes(p)) return null; throw e; })));
  return Object.fromEntries(paths.map((p, i) => [p, out[i]]));
}
