// Lombard shell: navigation, routing with transitions, command palette, notifications.
import { h, $, icon, initials, segmented, drawer, popMenu, toast, closeOverlay, ago, errorState, skPage } from "./ui.js";
import { api, session } from "./api.js";
import { eventInfo } from "./views/common.js";

const NAV = [
  ["overview", "Overview"], ["originate", "Originate"], ["loans", "Loans"], ["calls", "Margin calls"],
  ["stress", "Stress tests"], ["policies", "Policies"], ["markets", "Markets"], ["integrations", "Integrations"],
];
const VIEWS = {
  signin: () => import("./views/signin.js"), overview: () => import("./views/overview.js"), originate: () => import("./views/originate.js"),
  decision: () => import("./views/decision.js"), loans: () => import("./views/loans.js"), loan: () => import("./views/loan.js"),
  calls: () => import("./views/calls.js"), stress: () => import("./views/stress.js"), policies: () => import("./views/policies.js"),
  integrations: () => import("./views/integrations.js"), settings: () => import("./views/settings.js"),
  markets: () => import("./views/markets.js"),
};
// #/loans/LN-1 -> view "loan"; #/decision/LN-1; #/calls/rec_x; #/policies/id
function parse(hash) {
  const [pathPart, qs] = hash.replace(/^#\/?/, "").split("?");
  const query = Object.fromEntries(new URLSearchParams(qs || ""));
  const parts = (pathPart || "overview").split("/").map(decodeURIComponent);
  let [name, ...rest] = parts;
  if (name === "loans" && rest[0]) { name = "loan"; }
  if (!VIEWS[name]) name = "overview";
  const navKey = { loan: "loans", decision: "originate", settings: null, signin: null }[name] ?? name;
  return { name, params: rest, navKey, query };
}

const app = document.getElementById("app");
let shell = null, current = null, cleanups = [], navToken = 0;

function backdrop() {
  const W = 1600, H = 1000, lines = [];
  for (let k = 0; k < 26; k++) {
    const y0 = 380 + k * 26, amp = 18 + k * 2.2, pts = [];
    for (let x = -20; x <= W + 20; x += 20) {
      const y = y0 - amp * (Math.sin(x / 210 + k * 0.33) * 0.6 + Math.sin(x / 97 + k * 0.7) * 0.25 + Math.sin(x / 470 - k * 0.2) * 0.9) - Math.max(0, 120 - Math.abs(x - 1100) / 3) * (k / 26);
      pts.push(`${x},${y.toFixed(1)}`);
    }
    lines.push(`<path d="M${pts.join(" L")}" style="stroke-opacity:${(0.25 + k / 40).toFixed(2)}"/>`);
  }
  const el = document.getElementById("backdrop");
  el.innerHTML = `<div class="glow-b"></div><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid slice">${lines.join("")}</svg>`;
}

function buildShell() {
  const s = session.current();
  const who = s?.who || {};
  const person = who.person || (s?.mode === "preview" ? "Preview user" : "Access key");
  const inst = who.institution || who.tenant_id || "Tiva Finance";
  const links = NAV.map(([k, label]) => h("a", { href: `#/${k}`, "data-k": k }, label, k === "calls" ? h("span", { class: "badge hide", id: "calls-badge" }) : null));
  const pill = h("span", { class: "navpill", style: "opacity:0" });
  const bell = h("button", { class: "iconbtn", title: "Notifications", "aria-label": "Notifications", onclick: () => openNotifications() }, icon("bell"), h("span", { class: "dot hide", id: "bell-dot" }));
  const acct = h("div", { class: "account", tabindex: 0 }, h("div", { class: "avatar" }, initials(person)), h("div", { class: "who" }, h("b", null, inst), h("span", null, `${person} · ${(who.product_roles || []).join(", ") || "—"}`)), icon("chevron", 14));
  acct.addEventListener("click", () => popMenu(acct, [
    { label: "Settings & team", icon: "gear", run: () => go("#/settings") },
    { label: "Integrations", icon: "plug", run: () => go("#/integrations") },
    { label: s?.mode === "preview" ? "Leave preview" : "Sign out", icon: "out", run: signOut },
  ], h("div", null, h("div", { style: "font-weight:500" }, inst), h("div", { class: "xs mt8" }, s?.mode === "preview" ? "Preview · sample data" : s?.mode === "sso" ? `Signed in with Google · ${who.email || ""}` : `Access key · ${who.key_id || ""}`))));
  const nav = h("header", { class: "topnav" },
    h("div", { class: "lockup", onclick: () => go("#/overview"), title: "Lombard by Tiva Finance" }, h("div", { class: "mark" }, "L"), h("div", { class: "wordmark" }, "Lombard")),
    h("nav", { class: "navlinks" }, pill, links),
    h("div", { class: "navright" },
      h("button", { class: "askbtn", title: "Ask Lombard  ⌘J", onclick: () => ask() }, icon("spark", 16), h("span", null, "Ask")),
      h("button", { class: "iconbtn", title: "Search  ⌘K", "aria-label": "Search", onclick: () => openPalette() }, icon("search")), bell,
      h("button", { class: "iconbtn", title: "Settings", "aria-label": "Settings", onclick: () => go("#/settings") }, icon("gear")), acct));
  const main = h("main", { class: "page", id: "main" });
  const tag = s?.mode === "preview" ? h("div", { class: "previewtag" }, h("span", { class: "chip brand plain", style: "height:22px;font-size:11.5px" }, "Preview"),
    h("span", { class: "muted" }, "Sample institution and data, not real assessments"), h("button", { class: "btn s", onclick: signOut }, h("span", null, "Use your access key"))) : null;
  app.replaceChildren(nav, main, tag || "");
  addEventListener("scroll", () => nav.classList.toggle("scrolled", scrollY > 8), { passive: true });
  const ro = new ResizeObserver(() => placePill(false));
  ro.observe(nav); links.forEach((l) => ro.observe(l));
  document.fonts?.ready.then(() => placePill(false));
  shell = { nav, main, pill, links };
  refreshBadges();
}
function placePill(animate = true) {
  if (!shell) return;
  const a = shell.links.find((l) => l.classList.contains("active"));
  if (!a) { shell.pill.style.opacity = 0; return; }
  if (!animate) shell.pill.style.transition = "none";
  shell.pill.style.opacity = 1; shell.pill.style.width = `${a.offsetWidth}px`; shell.pill.style.transform = `translateX(${a.offsetLeft}px)`;
  if (!animate) requestAnimationFrame(() => (shell.pill.style.transition = ""));
}

export function go(hash) { if (location.hash === hash) route(); else location.hash = hash; }
async function signOut() { await api.signOut(); shell = null; go("#/signin"); }

async function route() {
  const token = ++navToken;
  const { name, params, navKey, query } = parse(location.hash);
  let s = session.current();
  if (!s && name !== "signin") {
    // Back from Google, or a new tab: a Lombard session cookie may already be there.
    if (await api.resume()) s = session.current();
    if (token !== navToken) return;
    if (!s) { location.replace("#/signin"); return; }
  }
  cleanups.forEach((f) => { try { f(); } catch { /* ignore */ } }); cleanups = [];
  if (name === "signin") { shell = null; const m = await VIEWS.signin(); if (token !== navToken) return; app.replaceChildren(); m.mount(app, params, ctx(token), query); return; }
  if (!shell) buildShell();
  const first = !shell.pill.style.width;
  shell.links.forEach((l) => l.classList.toggle("active", l.dataset.k === navKey));
  placePill(!first);
  const main = shell.main;
  const old = main.firstElementChild;
  if (old && current) { old.classList.add("out"); await new Promise((r) => setTimeout(r, 140)); }
  if (token !== navToken) return;
  scrollTo({ top: 0, behavior: old ? "instant" : "auto" });
  const root = h("div", { class: "view" });
  main.replaceChildren(root);
  current = name;
  try {
    const m = await VIEWS[name]();
    if (token !== navToken) return;
    await m.mount(root, params, ctx(token));
  } catch (e) {
    if (token !== navToken) return;
    console.error(e);
    root.replaceChildren(errorState(e, () => route()));
  }
}
function ctx(token) {
  return {
    go, alive: () => token === navToken,
    onLeave: (f) => cleanups.push(f),
    poll(fn, ms) { const id = setInterval(() => { if (document.visibilityState === "visible" && token === navToken) fn(); }, ms); cleanups.push(() => clearInterval(id)); },
    refreshBadges,
  };
}

// Stale-while-revalidate: cached data renders at once; otherwise a skeleton until loaded.
export async function withData(root, c, paths, render, { layout = "main", optional = [], poll = 0 } = {}) {
  const fetchAll = () => Promise.all(paths.map((p) => api.get(p).catch((e) => { if (optional.includes(p)) return null; throw e; })));
  const cached = paths.map((p) => api.cached(p));
  let shown = null;
  const paint = (vals, fresh) => {
    const node = render(...vals);
    if (fresh) node.classList.add("swap");
    root.replaceChildren(node);
    shown = JSON.stringify(vals);
  };
  if (cached.every((v, i) => v !== undefined || optional.includes(paths[i]))) paint(cached, false);
  else root.replaceChildren(skPage(layout));
  const refresh = async (quiet) => {
    try {
      const vals = await fetchAll();
      if (!c.alive()) return;
      if (JSON.stringify(vals) !== shown) paint(vals, !!shown || quiet);
    } catch (e) {
      if (!c.alive()) return;
      if (!shown) root.replaceChildren(errorState(e, () => refresh(false)));
      else if (!quiet) toast("Couldn't refresh", "sale", e.message);
    }
  };
  await refresh(false);
  if (poll) c.poll(() => refresh(true), poll);
  return { refresh: () => { api.clearCache(); return refresh(true); } };
}

async function refreshBadges() {
  if (!session.current()) return;
  try {
    const [r, ev] = await Promise.all([api.get("/recommendations?status=open"), api.get("/events?limit=30")]);
    const n = (r.recommendations || []).length;
    const b = $("#calls-badge"); if (b) { const was = b.textContent; b.textContent = n; b.classList.toggle("hide", !n); if (was !== String(n)) placePill(); }
    const seen = (() => { try { return localStorage.getItem("lombard.seen") || ""; } catch { return ""; } })();
    const newest = (ev.events || [])[0]?.created_at || "";
    $("#bell-dot")?.classList.toggle("hide", !newest || newest <= seen);
  } catch { /* badges are best-effort */ }
}

// ---------------------------------------------------------------- Ask Lombard
let askOpen = false;
async function ask(seed) {
  if (askOpen || !session.current()) return;
  askOpen = true;
  try { const m = await import("./views/analyst.js"); const d = m.openAnalyst(seed); const close = d.close; d.close = () => { askOpen = false; close(); }; d.el.addEventListener("remove", () => (askOpen = false)); }
  catch (e) { askOpen = false; toast("Couldn't open the assistant", "sale", e.message); }
  setTimeout(() => { if (!document.querySelector(".ask-drawer")) askOpen = false; }, 400);
}
setInterval(() => { if (askOpen && !document.querySelector(".ask-drawer")) askOpen = false; }, 1000);

// ---------------------------------------------------------------- notifications drawer
async function openNotifications() {
  const list = h("div", { class: "feed" }, h("div", { class: "sk line", style: "width:80%;margin:14px 0" }), h("div", { class: "sk line", style: "width:60%;margin:14px 0" }), h("div", { class: "sk line", style: "width:70%;margin:14px 0" }));
  const filter = segmented([{ value: "all", label: "All" }, { value: "action", label: "Needs action" }], "all", (v) => paint(v));
  const d = drawer(h("div", null, h("div", { class: "row between", style: "margin-bottom:18px" }, h("div", { class: "figure-m" }, "Notifications"), filter), list));
  let events = [];
  const paint = (mode) => {
    const rows = events.filter((e) => mode === "all" || ["critical", "warning"].includes(eventInfo(e).sev));
    list.replaceChildren(...(rows.length ? rows.map((e) => {
      const info = eventInfo(e);
      return h("div", { class: "ev", style: "cursor:pointer", onclick: () => { d.close(); go(e.loan_id ? `#/loans/${encodeURIComponent(e.loan_id)}` : "#/overview"); } },
        h("i", { style: { background: info.color } }), h("div", null, h("div", { class: "t" }, info.title), h("div", { class: "d" }, [e.loan_id, info.detail].filter(Boolean).join(" · "))), h("div", { class: "w" }, ago(e.created_at)));
    }) : [h("div", { class: "empty" }, h("h4", null, "You're all caught up"))]));
  };
  try {
    events = (await api.get("/events?limit=60")).events || [];
    paint("all");
    try { localStorage.setItem("lombard.seen", events[0]?.created_at || ""); } catch { /* ignore */ }
    $("#bell-dot")?.classList.add("hide");
  } catch (e) { list.replaceChildren(errorState(e)); }
}

// ---------------------------------------------------------------- command palette
let paletteOpen = false;
async function openPalette() {
  if (paletteOpen || !session.current()) return; paletteOpen = true;
  const input = h("input", { placeholder: "Search loans, borrowers, pages…", "aria-label": "Search" });
  const res = h("div", { class: "res" });
  const scrim = h("div", { class: "scrim", style: "background:rgba(4,5,5,.4)" });
  const box = h("div", { class: "palette" }, h("div", { class: "q" }, icon("search", 18), input, h("span", { class: "kbd" }, "esc")), res);
  const close = () => { paletteOpen = false; document.removeEventListener("keydown", keys, true); closeOverlay([scrim, box]); };
  scrim.addEventListener("click", close);
  document.getElementById("layer").append(scrim, box);
  input.focus();
  const pages = [...NAV.map(([k, l]) => ({ g: "Go to", label: l, run: () => go(`#/${k}`) })), { g: "Go to", label: "Settings & team", run: () => go("#/settings") },
    { g: "Actions", label: "Ask Lombard about your book", k: "⌘J", run: () => ask(input.value.trim().length > 12 ? input.value.trim() : undefined) },
    { g: "Actions", label: "New assessment", k: "N", run: () => go("#/originate") }, { g: "Actions", label: "Review open margin calls", run: () => go("#/calls") }];
  let loans = [];
  api.get("/loans").then((r) => { loans = r.loans || []; draw(); }).catch(() => {});
  let items = [], sel = 0;
  function draw() {
    const q = input.value.trim().toLowerCase();
    const lmatch = loans.filter((l) => !q || l.loan_id.toLowerCase().includes(q) || (l.borrower_ref || "").toLowerCase().includes(q)).slice(0, 7)
      .map((l) => ({ g: "Loans", label: `${l.borrower_ref || l.portfolio_id} · ${l.loan_id}`, k: l.market, run: () => go(l.state === "evaluated" ? `#/decision/${encodeURIComponent(l.loan_id)}` : `#/loans/${encodeURIComponent(l.loan_id)}`) }));
    items = [...pages.filter((p) => !q || p.label.toLowerCase().includes(q)), ...lmatch];
    sel = Math.min(sel, Math.max(0, items.length - 1));
    let g = null; const nodes = [];
    items.forEach((it, i) => {
      if (it.g !== g) { g = it.g; nodes.push(h("div", { class: "grp" }, g)); }
      nodes.push(h("div", { class: `it ${i === sel ? "on" : ""}`, onmouseenter: () => { sel = i; draw(); }, onclick: () => { close(); it.run(); } }, it.label, it.k ? h("span", { class: "k" }, it.k) : null));
    });
    res.replaceChildren(...(nodes.length ? nodes : [h("div", { class: "empty", style: "padding:28px" }, h("div", { class: "small" }, "Nothing matches"))]));
  }
  const keys = (e) => {
    if (e.key === "Escape") { e.preventDefault(); close(); }
    else if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(items.length - 1, sel + 1); draw(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(0, sel - 1); draw(); }
    else if (e.key === "Enter" && items[sel]) { e.preventDefault(); const it = items[sel]; close(); it.run(); }
  };
  document.addEventListener("keydown", keys, true);
  input.addEventListener("input", () => { sel = 0; draw(); });
  draw();
}
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "j") { e.preventDefault(); ask(); }
});

backdrop();
addEventListener("hashchange", route);
route();
setInterval(() => document.visibilityState === "visible" && refreshBadges(), 30000);
