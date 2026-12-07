import { h, icon, money, pct, odds, dateFmt, segmented, emptyState, chip, stagger } from "../ui.js";
import { withData, go } from "../main.js";
import { pageHead, loanRow, isLive, ltvCell, btn } from "./common.js";

const state = { tab: "active", q: "", sort: "risk" };
const TABS = { all: () => true, active: (l) => isLive(l.raw), attention: (l) => isLive(l.raw) && (l.stage >= 1 || l.state !== "active"), offers: (l) => ["evaluated", "evaluating", "proposed"].includes(l.state), closed: (l) => ["closed", "declined"].includes(l.state) };

export async function mount(root, params, ctx) {
  await withData(root, ctx, ["/loans"], (r) => render(r.loans || []), { layout: "list", poll: 30000 });
}

function render(raw) {
  const all = raw.map((l) => ({ raw: l, ...loanRow(l) }));
  const counts = Object.fromEntries(Object.entries(TABS).map(([k, f]) => [k, all.filter(f).length]));
  const body = h("div", { class: "panel" });
  const search = h("input", { placeholder: "Search borrower or loan", value: state.q, "aria-label": "Search loans" });
  search.addEventListener("input", () => { state.q = search.value; paint(); });
  const tabs = segmented([["active", "Active"], ["attention", "Needs attention"], ["offers", "Offers"], ["closed", "Closed"], ["all", "All"]].map(([value, label]) => ({ value, label: `${label} · ${counts[value]}` })), state.tab, (v) => { state.tab = v; paint(); });
  const el = h("div", null, pageHead("Loans", [`${counts.active} active`, `${counts.attention} need attention`, `${counts.offers} open offers`], [btn("New assessment", { kind: "primary", onclick: () => go("#/originate") })]),
    h("div", { class: "row wrap", style: "margin-bottom:20px;gap:14px" }, tabs, h("div", { class: "input", style: "height:44px;width:320px;margin-left:auto" }, icon("search", 16), search)), body);
  const cols = [["Borrower · Loan", null], ["Stage", "risk"], ["Outstanding", "debt"], ["Collateral", null], ["LTV now / call", "ltv"], ["Chance of a call", "p"], ["Maturity", "maturity"], ["", null]];
  function paint() {
    const q = state.q.trim().toLowerCase();
    let rows = all.filter(TABS[state.tab]).filter((l) => !q || l.id.toLowerCase().includes(q) || (l.borrower || "").toLowerCase().includes(q));
    const key = { risk: (l) => -(l.stage * 10 + (l.state === "in_recovery" ? 50 : 0) + (l.ltv || 0)), debt: (l) => -(l.debt || 0), ltv: (l) => -(l.ltv || 0), p: (l) => -(l.pTerm || 0), maturity: (l) => l.maturity || "9" }[state.sort];
    rows = rows.sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0));
    if (!rows.length) {
      body.replaceChildren(all.length ? emptyState("search", "No loans match", q ? `Nothing matches “${state.q}” here.` : "No loans in this view.") :
        emptyState("layers", "No loans yet", "Start with an assessment of a borrower's portfolio.", btn("New assessment", { kind: "primary", onclick: () => go("#/originate") })));
      return;
    }
    const tbl = h("table", { class: "table" },
      h("thead", null, h("tr", null, cols.map(([t, k]) => h("th", { class: t && t !== "Borrower · Loan" && t !== "Stage" ? "r" : "", style: k ? "cursor:pointer" : "", onclick: k ? () => { state.sort = k; paint(); } : null }, t, k === state.sort ? " ↓" : "")))),
      h("tbody", null, rows.map((l, i) => h("tr", { class: "click", style: i < 14 ? `animation:rise .5s var(--ease) ${i * 25}ms both` : "", onclick: () => go(l.href) },
        h("td", null, h("div", null, l.borrower), h("div", { class: "sub" }, `${l.id} · ${l.market}`)),
        h("td", null, chip(l.tone.t, l.tone.label)),
        h("td", { class: "r mono" }, money(l.debt ?? l.recommended, l.ccy, { compact: true })),
        h("td", { class: "r mono" }, money(l.value, l.ccy, { compact: true })),
        h("td", { class: "r" }, l.ltv != null ? ltvCell(l.ltv, l.call, l.tone.t) : h("span", { class: "faint mono" }, l.starting != null ? `offer ${pct(l.starting)}` : "—")),
        h("td", { class: "r small" }, l.pTerm != null ? odds(l.pTerm) : "—"),
        h("td", { class: "r mono small" }, dateFmt(l.maturity, { day: "2-digit", month: "short", year: "2-digit" })),
        h("td", { class: "r" }, h("span", { class: "rowgo" }, icon("arrow", 14)))))));
    body.replaceChildren(h("div", { class: "scroll-x swap" }, tbl));
  }
  paint();
  return el;
}
