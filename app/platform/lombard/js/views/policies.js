import { h, icon, pct, toast, chip, stagger, emptyState, dateFmt, field, toggle, modal, reasonModal, segmented } from "../ui.js";
import { api, session } from "../api.js";
import { withData, go } from "../main.js";
import { btn, setPeople, personName } from "./common.js";

const SECTIONS = [
  ["limits", "Lending limits", "sliders"], ["notices", "Notices & margin calls", "bell"], ["recovery", "Recovery", "refresh"],
  ["approvals", "Approvals & automation", "shield"], ["stress", "Stress tests", "flask"], ["markets", "Markets & currencies", "layers"],
  ["notifications", "Notifications", "send"],
];
const DEFAULTS = { NGX: { cap: 0.5, rate: 0.245 }, US: { cap: 0.5, rate: 0.095 }, CRYPTO: { cap: 0.2, rate: 0.12 } };
const TARGETS = [
  ["notice", "Back to safety for a very bad week", "One sale that holds: the loan would survive a 1-in-100 week without another call.", true],
  ["notice_1in10", "Back to safety for a bad week", "Sells a little less; a second call is somewhat more likely.", false],
  ["escalation", "Just below the warning level", "Sells the least now, but more often has to sell again.", false],
];
const APPROVALS = [
  [2, "Two approvers", "Two different people confirm in Lombard before the orders are released."],
  [1, "One approver", "Any one approver can release the orders."],
  [0, "Automatic", "Your system receives the sale advisory with its orders and acts on it — nobody clicks in Lombard. Lombard never places orders itself."],
  [3, "Three approvers", "Three different people confirm before the orders are released."],
];
const st = { id: null, edits: null, base: null };
const EVENTS = ["loan.margin_call_warning", "loan.recommendation", "loan.call_issued", "loan.recovery_order_approved", "loan.stage_changed", "loan.stress_test_completed"];

export async function mount(root, params, ctx) {
  if (params[0] && params[0] !== st.id) { st.id = params[0]; st.edits = null; }
  const w = await withData(root, ctx, ["/policies", "/policy-guide", "/members"], (p, g, m) => { setPeople(m?.members); return render(p.policies || [], g || {}, ctx, () => w && w.refresh()); },
    { layout: "side", optional: ["/policy-guide", "/members"] });
}

const clone = (x) => JSON.parse(JSON.stringify(x ?? null));
const get = (o, path) => path.split(".").reduce((a, k) => (a == null ? undefined : a[k]), o);
function set(o, path, v) {
  const ks = path.split("."); let a = o;
  ks.slice(0, -1).forEach((k) => { a[k] = a[k] && typeof a[k] === "object" ? a[k] : {}; a = a[k]; });
  if (v === undefined) delete a[ks[ks.length - 1]]; else a[ks[ks.length - 1]] = v;
}
function diff(a, b, path = "", out = []) {
  if (JSON.stringify(a ?? null) === JSON.stringify(b ?? null)) return out;
  if (a && b && typeof a === "object" && typeof b === "object" && !Array.isArray(a) && !(path === "institutional_restrictions.excluded_instruments")) {
    for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) if (k !== "schema") diff(a[k], b[k], path ? `${path}.${k}` : k, out);
  } else if (path !== "schema") out.push(path);
  return out;
}
const capKey = (m) => (m === "CRYPTO" ? "crypto_ltv" : "listed_equity_ltv");

function render(all, guide, ctx, refresh) {
  const ids = [...new Set(all.map((p) => p.policy_id))];
  const roles = session.current()?.who?.product_roles || [];
  const canEdit = roles.includes("operator") || roles.includes("approver");
  if (!ids.length) {
    return h("div", null, titleBlock(), h("div", { class: "panel" }, emptyState("shield", "No lending policies yet", "A lending policy sets your maximum LTV, terms, notices and how sales are approved. Draft one; a second person approves it.",
      btn("New policy", { kind: "primary", icon: "plus", disabled: !canEdit, onclick: () => createPolicy(ids, refresh) }))));
  }
  if (!ids.includes(st.id)) { st.id = ids[0]; st.edits = null; }
  const versions = all.filter((p) => p.policy_id === st.id).sort((a, b) => b.version - a.version);
  const live = versions.find((v) => v.status === "approved");
  const pending = versions.find((v) => v.status === "draft");
  const base = live || versions[0];
  const baseKey = `${base.policy_id}:${base.version}`;
  if (!st.edits || st.base !== baseKey) { st.edits = clone(base.body); delete st.edits.schema; st.base = baseKey; }
  const E = st.edits, m = E.market;
  let page;
  const rerender = () => { const y = scrollY; const n = render(all, guide, ctx, refresh); page.replaceWith(n); scrollTo(0, y); };
  const bar = h("div", { class: "savebar hide" });
  const onChange = () => {
    const n = diff(base.body, E).length;
    bar.classList.toggle("hide", !n);
    bar.replaceChildren(h("span", { class: "small" }, `${n} unsaved change${n === 1 ? "" : "s"} · ${base.body.label || base.policy_id}`), h("span", { class: "grow" }),
      h("button", { class: "btn ghost", onclick: () => { st.edits = null; rerender(); } }, h("span", null, "Discard")),
      btn("Submit for approval", { kind: "primary", disabled: !canEdit, onclick: (e) => submit(e.currentTarget) }));
  };
  const upd = (path, v) => { set(E, path, v); onChange(); };

  const card = (id, label, right, ...kids) => h("div", { class: "panel pcard", id: `sec-${id}` }, h("div", { class: "panel-head" }, h("div", { class: "overline" }, label), right ? h("div", { class: "right" }, right) : null), ...kids);
  const slider = (label, sub, path, min = 0.05, max = 0.9, dflt = DEFAULTS[m]?.cap ?? 0.5) => {
    const v0 = get(E, path) ?? dflt;
    const out = h("div", { class: "figure-m num" }, pct(v0, 0));
    const r = h("input", { type: "range", class: "range", min, max, step: 0.01, value: v0, "aria-label": label });
    const paint = () => { r.style.setProperty("--p", `${((r.value - min) / (max - min)) * 100}%`); out.textContent = pct(Number(r.value), 0); };
    r.addEventListener("input", () => { paint(); upd(path, Number(Number(r.value).toFixed(2))); });
    requestAnimationFrame(paint);
    return h("div", { class: "pslider" }, h("div", { class: "row between", style: "align-items:flex-end" }, h("div", null, h("div", null, label), h("div", { class: "xs mt8" }, sub)), out), r);
  };
  const stepper = (path, min, max, unit) => {
    let v = Number(get(E, path) ?? min);
    const lbl = () => `${v} ${unit}${v === 1 ? "" : "s"}`;
    const val = h("span", { class: "mono" }, lbl());
    const step = (d) => { v = Math.min(max, Math.max(min, v + d)); val.textContent = lbl(); upd(path, v); };
    return h("div", { class: "stepper" }, h("button", { onclick: () => step(-1), "aria-label": "Less" }, "−"), val, h("button", { onclick: () => step(1), "aria-label": "More" }, "+"));
  };
  const lineRow = (title, sub, control) => h("div", { class: "prow" }, h("div", null, h("div", null, title), sub ? h("div", { class: "small faint mt8" }, sub) : null), control);
  const fixed = (t) => h("span", { class: "fixedtag", title: "Part of how Lombard works; not a setting" }, icon("lock", 12), t);
  const num = (path, k = 1, ph = "") => {
    const i = h("input", { type: "number", step: "any", value: get(E, path) != null ? +(get(E, path) * k).toFixed(4) : "", placeholder: ph });
    i.addEventListener("input", () => upd(path, i.value === "" ? undefined : Number(i.value) / k));
    return i;
  };

  const limits = card("limits", "Your maximum LTV", null,
    h("p", { class: "small muted", style: "margin:0 0 18px;line-height:1.55" }, "Lombard lends the lower of its own figure and yours — it never goes above these."),
    m === "CRYPTO" ? slider("Crypto", "USD loans only · provisional", "lender_policy.crypto_ltv", 0.05, 0.6, 0.2)
      : [slider("Listed shares", m === "US" ? "NYSE and Nasdaq" : "Nigerian Exchange", "lender_policy.listed_equity_ltv"), m === "US" ? slider("Exchange-traded funds", "US", "lender_policy.etf_ltv") : null]);
  const terms = card("terms", "Loan terms", null, h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:14px" },
    field("Tenor", num("contract.tenor_days"), "days"), field("Interest", num("contract.annual_rate", 100), "% p.a.")));
  const excl = get(E, "institutional_restrictions.excluded_instruments") || {};
  const exSym = h("input", { placeholder: "Symbol", style: "text-transform:uppercase" }), exWhy = h("input", { placeholder: "Reason (recorded)" });
  const concentration = card("size", "Concentration & size", null,
    field("Largest collateral per borrower", num("institutional_restrictions.max_collateral_value", 1, "No limit"), m === "NGX" ? "NGN" : "USD"),
    h("div", { class: "overline mt20", style: "margin-bottom:10px;color:var(--t3)" }, "Instruments you don't lend against"),
    h("div", { class: "row wrap", style: "gap:8px" }, Object.keys(excl).length ? Object.entries(excl).map(([s, why]) => h("span", { class: "chip neutral plain", title: why }, s,
      h("button", { class: "chipx", "aria-label": `Remove ${s}`, onclick: () => { const x = { ...excl }; delete x[s]; upd("institutional_restrictions.excluded_instruments", x); rerender(); } }, "×"))) : h("span", { class: "small faint" }, "None")),
    h("div", { class: "row mt12", style: "gap:8px" }, h("div", { class: "input", style: "height:38px;width:110px" }, exSym), h("div", { class: "input", style: "height:38px;flex:1" }, exWhy),
      h("button", { class: "btn s", onclick: () => { const s = exSym.value.trim().toUpperCase(), w = exWhy.value.trim(); if (!s || !w) return toast("Add the symbol and a reason", "notice"); upd("institutional_restrictions.excluded_instruments", { ...excl, [s]: w }); rerender(); } }, h("span", null, "Exclude"))));

  const cadence = segmented([1, 5, 15].map((x) => ({ value: x, label: `${x} min` })), get(E, "monitoring_cadence.interval_minutes") ?? 5, (v) => upd("monitoring_cadence.interval_minutes", v));
  const notices = card("notices", "Notices & margin calls", null,
    lineRow("Advance notice", "Warn when a call is likely within 5 sessions", fixed("Always on")),
    lineRow("Sell at once when waiting is unsafe", "Skips the grace only when the loan can't survive it", fixed("Always on")),
    lineRow("Grace after a margin call", "Time the borrower has to restore", stepper("contract.margin_call_grace_sessions", 0, 5, "session")),
    lineRow("Re-check every", "Each loan is recalculated at live prices", cadence),
    h("div", { class: "mt16" }, slider("Margin calls in the first month", "Lower gives a more cautious starting LTV", "time_to_cash.first_month_call_share", 0.01, 0.5, 0.1)));

  const radios = (path, opts, cur) => h("div", { class: "radios" }, opts.map(([v, t, d, rec]) => h("button", { class: `radio ${cur === v ? "on" : ""}`, onclick: (e) => {
    upd(path, v); e.currentTarget.parentElement.querySelectorAll(".radio").forEach((r) => r.classList.remove("on")); e.currentTarget.classList.add("on");
  } }, h("i"), h("div", null, h("div", { class: "row", style: "gap:10px" }, t, rec ? chip("brand", "Recommended") : null), h("div", { class: "small faint mt8" }, d)))));
  const recovery = card("recovery", "Recovery target", null, h("p", { class: "small muted", style: "margin:0 0 14px" }, "When a sale is needed, how far should it bring the loan back?"),
    radios("recovery_target", TARGETS, get(E, "recovery_target") || "notice"));
  const approvals = card("approvals", "Approvals & automation", null, h("p", { class: "small muted", style: "margin:0 0 14px;line-height:1.55" }, "Lombard advises and sends the exact orders. It never places them — who acts on a sale advisory is your choice."),
    radios("recovery.approvals_required", APPROVALS, get(E, "recovery.approvals_required") ?? 2),
    h("div", { class: "xs mt12" }, "Any change here needs a second person to approve the new policy version."));
  const rot = get(E, "stress_test.rotation_sessions");
  const stress = card("stress", "Stress tests", h("button", { class: "link", onclick: () => go("#/stress") }, "Credits"),
    lineRow("Loans on notice or worse", "Every day, from the advance notice onwards", toggle(get(E, "stress_test.loans_in_trouble") !== false, (v) => upd("stress_test.loans_in_trouble", v))),
    lineRow("Whole book", rot ? `Every active loan, every ${rot} sessions` : "Every active loan, on a rotation", h("div", { class: "row", style: "gap:10px" },
      rot ? stepper("stress_test.rotation_sessions", 1, 63, "session") : null, toggle(!!rot, (v) => { upd("stress_test.rotation_sessions", v ? 21 : undefined); rerender(); }))));
  const markets = card("markets", "Markets & currencies", null,
    lineRow("Collateral market", m === "CRYPTO" ? "Crypto (spot, 24/7)" : m === "US" ? "US equities and ETFs" : "Nigerian Exchange", h("span", { class: "mono" }, m)),
    lineRow("Loan currency", "Loans and collateral share a currency", h("span", { class: "mono" }, m === "NGX" ? "NGN" : "USD")),
    lineRow("Settlement of sales", null, h("span", { class: "mono" }, `T+${get(E, "contract.settlement_days") ?? (m === "CRYPTO" ? 0 : m === "US" ? 1 : 2)}`)),
    lineRow("Cross-currency lending", "Not offered until independently validated", fixed("Off")));
  const notifications = card("notifications", "Notifications", h("button", { class: "link", onclick: () => go("#/integrations") }, "Manage delivery"),
    h("p", { class: "small muted", style: "margin:0 0 14px" }, "Every advisory reaches your systems as a signed event:"),
    h("div", { class: "row wrap", style: "gap:8px" }, EVENTS.map((e) => h("span", { class: "evchip" }, e))));

  const nav = h("nav", { class: "subnav" }, SECTIONS.map(([id, label, ic]) => h("a", { href: `#sec-${id}`, "data-s": id, onclick: (e) => {
    e.preventDefault(); const t = document.getElementById(`sec-${id}`); t && scrollTo({ top: t.getBoundingClientRect().top + scrollY - 100, behavior: "smooth" });
  } }, icon(ic, 17), label)));
  const picker = ids.length > 1 ? h("div", { class: "input", style: "height:44px;margin:0 0 16px" }, (() => {
    const s = h("select", { "aria-label": "Policy" }, ids.map((id) => h("option", { value: id, selected: id === st.id }, (all.find((p) => p.policy_id === id && p.status === "approved") || all.find((p) => p.policy_id === id)).body?.label || id)));
    s.addEventListener("change", () => go(`#/policies/${encodeURIComponent(s.value)}`)); return s;
  })()) : null;
  const nPending = pending ? diff(live?.body || {}, pending.body).length : 0;
  const ver = h("div", { class: "panel tight mt20" },
    h("div", { style: "font-weight:500" }, live ? `Policy v${live.version} · live` : `Policy v${base.version} · awaiting approval`),
    h("div", { class: "xs mt8" }, live ? `Approved by ${personName(live.approved_by)} · ${dateFmt(live.approved_at)}` : `Drafted by ${personName(base.created_by)} · ${dateFmt(base.created_at)}`),
    h("p", { class: "small muted", style: "margin:12px 0 14px;line-height:1.55" }, "Changes take effect after a second person approves them. Every version is kept in the audit log."),
    pending ? btn(live ? `Review ${nPending} pending change${nPending === 1 ? "" : "s"}` : "Review and approve", { size: "s", onclick: () => review(pending, live, refresh) }) : null,
    h("div", { class: "row between mt12" }, h("button", { class: "link", onclick: () => history(versions) }, "Version history"),
      h("button", { class: "link", disabled: !canEdit, onclick: () => createPolicy(ids, refresh) }, "+ New policy")));
  const left = h("div", { class: "polleft" }, titleBlock(), picker, nav, ver);
  page = h("div", { class: "polgrid" }, left,
    h("div", { class: "polmain" }, stagger(h("div", { class: "col" }, limits, terms, concentration, notices, stress)), stagger(h("div", { class: "col" }, recovery, approvals, markets, notifications))), bar);

  const spy = () => {
    if (!nav.isConnected) return removeEventListener("scroll", spy);
    let cur = SECTIONS[0][0], best = -Infinity;
    for (const [id] of SECTIONS) { const el = document.getElementById(`sec-${id}`); const t = el ? el.getBoundingClientRect().top : Infinity; if (t < 240 && t > best + 1) { best = t; cur = id; } }
    nav.querySelectorAll("a").forEach((a) => a.classList.toggle("on", a.dataset.s === cur));
  };
  addEventListener("scroll", spy, { passive: true }); ctx.onLeave(() => removeEventListener("scroll", spy));
  requestAnimationFrame(spy);
  onChange();

  async function submit(b) {
    b.classList.add("busy");
    try {
      const out = await api.post("/policies", { policy_id: st.id, body: E });
      toast(`Version ${out.version} submitted`, "ok", "A second person must approve it before it applies.");
      st.edits = null; refresh();
    } catch (e) { toast("Not submitted", "sale", e.message); } finally { b.classList.remove("busy"); }
  }
  return page;
}

function titleBlock() {
  return h("div", { style: "margin:6px 0 22px" }, h("h1", { style: "font:300 44px/1.05 var(--sans);letter-spacing:-.025em;margin:0 0 10px" }, "Policies"), h("div", { class: "meta" }, "How Lombard advises on your loans"));
}

const LABEL = { "lender_policy.listed_equity_ltv": "Maximum LTV · listed shares", "lender_policy.etf_ltv": "Maximum LTV · ETFs", "lender_policy.crypto_ltv": "Maximum LTV · crypto",
  "contract.tenor_days": "Tenor", "contract.annual_rate": "Interest", "contract.margin_call_grace_sessions": "Grace after a margin call", "recovery.approvals_required": "Approvals for a sale",
  recovery_target: "Recovery target", "time_to_cash.first_month_call_share": "First-month margin calls", "stress_test.loans_in_trouble": "Stress tests · loans in trouble",
  "stress_test.rotation_sessions": "Stress tests · whole book", "monitoring_cadence.interval_minutes": "Re-check every", "institutional_restrictions.max_collateral_value": "Largest collateral per borrower",
  "institutional_restrictions.excluded_instruments": "Excluded instruments", label: "Name" };
function fmt(path, v) {
  if (v == null) return "—";
  if (/ltv|annual_rate|call_share/.test(path)) return pct(v, /annual_rate/.test(path) ? 2 : 0);
  if (path === "recovery.approvals_required") return v === 0 ? "Automatic" : `${v} approver${v === 1 ? "" : "s"}`;
  if (path === "recovery_target") return { notice: "Very bad week", notice_1in10: "Bad week", escalation: "Below warning" }[v] || v;
  if (typeof v === "boolean") return v ? "On" : "Off";
  if (typeof v === "object") return Object.keys(v).join(", ") || "none";
  if (/sessions|tenor/.test(path)) return `${v} ${/tenor/.test(path) ? "days" : "sessions"}`;
  if (/interval/.test(path)) return `${v} min`;
  return typeof v === "number" ? v.toLocaleString("en-US") : String(v);
}
function review(pending, live, refresh) {
  const paths = diff(live?.body || {}, pending.body);
  const list = h("div", { class: "feed" }, (live ? paths : []).map((p) => h("div", { class: "ev", style: "grid-template-columns:1fr auto auto;gap:14px" }, h("span", { class: "small" }, LABEL[p] || p),
    h("span", { class: "mono small faint", style: "text-decoration:line-through" }, fmt(p, get(live?.body || {}, p))), h("span", { class: "mono small c-champ" }, fmt(p, get(pending.body, p))))));
  reasonModal({ title: `Approve v${pending.version}?`, lead: `Drafted by ${personName(pending.created_by)} · ${dateFmt(pending.created_at)}. The author can't approve their own version. Existing loans keep the version they were booked under.`,
    extra: live ? h("div", { style: "margin-bottom:16px;max-height:40vh;overflow:auto" }, list) : null, confirm: "Approve version", placeholder: "Reason for approving (recorded)",
    run: async (reason) => { await api.post(`/policies/${encodeURIComponent(pending.policy_id)}/${pending.version}/approve`, { reason }); toast(`v${pending.version} approved`, "ok"); refresh(); } });
}
function history(versions) {
  modal({ title: "Version history", body: h("div", { class: "feed" }, versions.map((v) => h("div", { class: "ev" }, h("i", { style: { background: v.status === "approved" ? "var(--ok)" : v.status === "draft" ? "var(--notice)" : "var(--t3)" } }),
    h("div", null, h("div", { class: "t" }, `v${v.version} · ${v.status === "retired" ? "replaced" : v.status}`), h("div", { class: "d" }, `${personName(v.created_by)} · ${dateFmt(v.created_at)}${v.approved_by ? ` · approved by ${personName(v.approved_by)}` : ""}`)),
    h("div", { class: "w mono" }, (v.body_sha256 || "").slice(0, 8))))), actions: [{ label: "Close", kind: "primary" }] });
}
function createPolicy(ids, refresh) {
  const name = h("input", { placeholder: "e.g. US securities-backed lending" });
  const idIn = h("input", { placeholder: "us-sbl" });
  const market = h("select", null, ["NGX", "US", "CRYPTO"].map((m) => h("option", { value: m }, m === "CRYPTO" ? "Crypto" : m)));
  let touched = false;
  name.addEventListener("input", () => { if (!touched) idIn.value = name.value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 60); });
  idIn.addEventListener("input", () => (touched = true));
  const err = h("div", { class: "err mt12 hide" });
  modal({ title: "New lending policy", body: h("div", { class: "grid", style: "gap:14px" }, field("Name", name), h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:14px" }, field("Policy ID", idIn), field("Collateral market", market)),
    h("div", { class: "small muted" }, "It starts from Lombard's recommended settings. Adjust it on this page; a second person approves it."), err),
  actions: [{ label: "Cancel", kind: "ghost" }, { label: "Create draft", kind: "primary", run: async () => {
    const id = idIn.value.trim(), m = market.value, d = DEFAULTS[m];
    if (!name.value.trim() || !/^[A-Za-z0-9._-]{1,80}$/.test(id)) { err.textContent = "Add a name and an ID (letters, numbers, dots, dashes)."; err.classList.remove("hide"); return false; }
    if (ids.includes(id)) { err.textContent = "That ID exists; edit that policy instead."; err.classList.remove("hide"); return false; }
    const body = { label: name.value.trim(), market: m, lender_policy: { [capKey(m)]: d.cap }, contract: { tenor_days: 91, annual_rate: d.rate, margin_call_grace_sessions: 1 },
      monitoring: { monitoring: "cri", restore_to: "escalation_clear" }, recovery: { approvals_required: 2 }, recovery_target: "notice", time_to_cash: { first_month_call_share: 0.1 }, stress_test: { loans_in_trouble: true } };
    try { await api.post("/policies", { policy_id: id, body }); } catch (e) { err.textContent = e.message; err.classList.remove("hide"); return false; }
    st.id = id; st.edits = null; toast("Policy drafted", "ok", "A second person must approve it."); go(`#/policies/${encodeURIComponent(id)}`); refresh();
  } }] });
}
