// Shared view pieces and readings of API payloads.
import { h, icon, money, pct, ccyOf, tone, chip, instrumentName } from "../ui.js";

export function pageHead(title, meta = [], actions = [], back) {
  return h("div", { class: "pagehead" },
    back ? h("button", { class: "back", "aria-label": "Back", onclick: () => (typeof back === "function" ? back() : (location.hash = back)) }, icon("back", 18)) : null,
    h("div", { class: "titles" }, h("h1", null, title),
      meta.length ? h("div", { class: "meta" }, meta.filter(Boolean).flatMap((m, i) => (i ? [h("span", { class: "sep" }, "·"), m] : [m]))) : null),
    actions.length ? h("div", { class: "actions" }, actions) : null);
}
export const panelHead = (label, right) => h("div", { class: "panel-head" }, h("div", { class: "overline" }, label), right ? h("div", { class: "right" }, right) : null);
export const stat = (label, valueNode, sub, cls = "figure-m") => h("div", { class: "stat" }, h("div", { class: "overline" }, label), h("div", { class: cls }, valueNode), sub ? h("div", { class: "sub" }, sub) : null);
export function btn(label, opts = {}) {
  const b = h("button", { class: `btn ${opts.kind || ""} ${opts.size || ""}`, onclick: opts.onclick, disabled: opts.disabled, title: opts.title }, opts.icon ? icon(opts.icon, 16) : null, h("span", null, label));
  return b;
}
// Run an async action on a button with a busy state; returns the result or undefined.
export async function busy(b, fn) {
  b.classList.add("busy");
  try { return await fn(); } finally { b.classList.remove("busy"); }
}

// A list row from GET /loans (with its summary) as a view model.
export function loanRow(l) {
  const s = l.summary || {};
  const t = tone(l);
  return {
    id: l.loan_id, borrower: l.borrower_ref || l.portfolio_id, market: l.market, ccy: ccyOf(l.market), state: l.state, stage: l.stage || 0, tone: t,
    debt: s.debt ?? l.principal ?? null, value: s.collateral_value, ltv: s.ltv, call: s.call_ltv, fall: s.fall_to_call,
    p5: s.p_call_within?.["5"], p21: s.p_call_within?.["21"], pTerm: s.p_call_during_term, safe: s.safe_waiting_sessions, action: s.recommended_action,
    maturity: s.maturity_on, opened: l.opened_on, principal: l.principal, recommended: l.recommended_amount, requested: l.requested_amount, starting: s.starting_ltv,
    href: l.state === "evaluated" ? `#/decision/${encodeURIComponent(l.loan_id)}` : `#/loans/${encodeURIComponent(l.loan_id)}`,
  };
}
// People: institution members by identity key and email, to show names instead of key ids.
const PEOPLE = { byKey: {}, byEmail: {} };
export function setPeople(members) {
  for (const m of members || []) { if (m.key_id) PEOPLE.byKey[m.key_id] = m.display_name; PEOPLE.byEmail[m.email] = m.display_name; }
}
export function personName(x) {
  if (!x) return "—";
  const s = String(x);
  if (s.startsWith("google:")) return PEOPLE.byEmail[s.slice(7)] || s.slice(7);
  const k = s.includes(":") ? s.split(":").pop() : s;
  return PEOPLE.byKey[k] || PEOPLE.byEmail[s] || s;
}
export const isLive = (l) => ["active", "in_recovery", "settling"].includes(l.state);

// Levels on the LTV ladder from the latest monitoring pass.
export function levels(mon) {
  if (!mon) return null;
  const v = mon.collateral_value, co = mon.call_outlook || {};
  const sellOb = mon.recoverable_by_action_delay?.call_and_grace?.recoverable_obligation;
  return { now: v ? mon.debt / v : null, call: co.call_ltv, notice: mon.warning_level && v ? mon.warning_level / v : null, sell: sellOb && v ? sellOb / v : null };
}

const EV = {
  "loan.booked": ["Loan booked", "info"], "loan.evaluated": ["Assessment ready", "info"], "loan.stage_changed": ["Risk stage changed", "warning"],
  "loan.recommendation": ["New recommendation", "warning"], "loan.call_issued": ["Margin call issued", "warning"], "loan.call_cancelled": ["Margin call cancelled", "ok"],
  "loan.recovery_order_approved": ["Sale orders released", "critical"], "loan.recommendation_rejected": ["Recommendation rejected", "warning"],
  "loan.recovery_replanned": ["Sale re-planned", "warning"], "loan.stress_test_completed": ["Stress test completed", "info"], "loan.stress_test_disagreement": ["Stress test below time-to-cash", "warning"],
  "loan.withdrawn": ["Offer withdrawn", "info"], "loan.borrower_payment": ["Borrower payment", "ok"], "loan.closed": ["Loan closed", "ok"], "loan.capacity_refreshed": ["Capacity refreshed", "info"],
  "policy.created": ["Policy version drafted", "info"], "policy.approved": ["Policy approved", "ok"], "model.review_recommended": ["Model review recommended", "warning"],
  "market.quotes_ingested": ["Live quotes updated", "info"],
};
const SEVC = { critical: "var(--sale)", warning: "var(--notice)", ok: "var(--ok)", info: "var(--info)" };
export function eventInfo(e) {
  const [title, sev0] = EV[e.type] || [e.type.replace(/^[a-z]+\./, "").replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()), "info"];
  let sev = e.severity || sev0;
  if (e.type === "loan.stage_changed" && (e.data?.to ?? 0) >= 4) sev = "critical";
  if (e.type === "loan.recommendation" && /recovery/.test(e.data?.kind || "")) sev = "critical";
  const d = e.data || {};
  const detail = d.summary || d.comparison || (d.amount ? `amount ${Math.round(d.amount).toLocaleString()}` : d.kind ? recKind(d.kind).label : d.to != null ? `stage ${d.from ?? "?"} → ${d.to}` : "");
  return { title, sev, color: SEVC[sev] || SEVC.info, detail };
}

export function recKind(kind) {
  return ({
    urgent_recovery: { label: "Sell now", tone: "sale", title: "Sale advisory" }, recovery_at_grace_end: { label: "Sell at grace end", tone: "sale", title: "Sale advisory" },
    maturity_recovery: { label: "Maturity sale", tone: "sale", title: "Sale advisory" }, recovery_top_up: { label: "Larger sale", tone: "sale", title: "Revised sale advisory" },
    issue_formal_call: { label: "Margin call", tone: "call", title: "Margin call" }, cancel_call: { label: "Cancel call", tone: "ok", title: "Cancel margin call" },
    restrict_new_borrowing: { label: "Notice", tone: "notice", title: "Restrict new borrowing" }, data_review: { label: "Data review", tone: "info", title: "Data review" },
  })[kind] || { label: kind, tone: "neutral", title: kind };
}
export const isRecovery = (k) => /recovery/.test(k);

// Orders to place from a recovery plan.
export function planOrders(plan) {
  if (!plan) return [];
  const p = plan.execution_parameters || {};
  return Object.entries(plan.order_quantity || {}).filter(([, q]) => q > 0).map(([sym, q]) => {
    const e = p[sym] || {};
    const price = e.limit_price ?? e.price;
    const sessions = e.shares_per_session ? q / e.shares_per_session : null;
    return { sym: instrumentName(sym) || sym, qty: q, price, proceeds: price ? q * price * (1 - (e.selling_cost || 0)) : null, sessions, settle: e.settlement_sessions };
  });
}

export function ltvCell(ltv, call, t) {
  const c = { sale: "c-sale", call: "c-call", notice: "c-notice" }[t] || "";
  return h("span", { class: "mono" }, h("span", { class: c }, pct(ltv)), h("span", { class: "faint" }, "  /  "), h("span", { class: c || "faint" }, pct(call, 0)));
}
export const moneyCell = (v, ccy, compact) => h("span", { class: "mono" }, money(v, ccy, { compact }));
export { chip, tone };
