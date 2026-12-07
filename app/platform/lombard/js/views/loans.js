import { h, icon, money, pct, odds, dateFmt, timeFmt, segmented, emptyState, chip } from "../ui.js";
import { withData, go } from "../main.js";
import { pageHead, loanRow, isLive, btn, eventInfo } from "./common.js";

const state = { stage: "all", market: "all", ccy: "all", q: "", page: 0, sort: "urgency" };
const PER = 12;
const STAGES = [
  ["all", "All", null, (l) => l.state !== "declined"],
  ["ok", "Healthy", "ok", (l) => isLive(l.raw) && l.tone.t === "ok"],
  ["notice", "Notice", "notice", (l) => isLive(l.raw) && l.tone.t === "notice"],
  ["call", "Margin call", "call", (l) => isLive(l.raw) && l.tone.t === "call"],
  ["sale", "Sell now", "sale", (l) => isLive(l.raw) && l.tone.t === "sale"],
  ["offers", "Offers", "info", (l) => ["evaluated", "evaluating", "proposed"].includes(l.state)],
  ["closed", "Closed", null, (l) => ["closed", "declined"].includes(l.state)],
];

export async function mount(root, params, ctx) {
  await withData(root, ctx, ["/loans", "/events?limit=400"], (r, ev) => render(r.loans || [], ev?.events || []), { layout: "list", poll: 30000, optional: ["/events?limit=400"] });
}

function urgency(l) { return (l.state === "in_recovery" ? 100 : 0) + l.stage * 10 + (l.ltv && l.call ? l.ltv / l.call : 0) + (l.state === "evaluated" ? 5 : 0); }

function render(raw, events) {
  const last = {};
  for (const e of events) if (e.loan_id && !last[e.loan_id]) last[e.loan_id] = e;
  const all = raw.map((l) => ({ raw: l, ...loanRow(l) }));
  const live = all.filter((l) => isLive(l.raw));
  const sumBy = (c) => live.filter((l) => l.ccy === c).reduce((s, l) => s + (l.debt || 0), 0);
  const body = h("div", { class: "panel", style: "padding-bottom:16px" });
  const chips = h("div", { class: "row wrap", style: "gap:8px" });
  const search = h("input", { placeholder: "Search borrower, loan or symbol", value: state.q, "aria-label": "Search loans" });
  search.addEventListener("input", () => { state.q = search.value; state.page = 0; paint(); });
  const mk = segmented([["all", "All markets"], ["NGX", "NGX"], ["US", "US"], ["CRYPTO", "Crypto"]].map(([value, label]) => ({ value, label })), state.market, (v) => { state.market = v; state.page = 0; paint(); });
  const cc = segmented([["all", "Any currency"], ["NGN", "NGN"], ["USD", "USD"]].map(([value, label]) => ({ value, label })), state.ccy, (v) => { state.ccy = v; state.page = 0; paint(); });
  const exportBtn = btn("Export CSV", { onclick: () => exportCsv(filtered()) });
  const el = h("div", null,
    pageHead("Loans", [h("span", { class: "row", style: "gap:8px" }, h("span", { class: "live-dot" }), `${live.length} active`),
      [sumBy("NGN") ? money(sumBy("NGN"), "NGN", { compact: true }) : null, sumBy("USD") ? money(sumBy("USD"), "USD", { compact: true }) : null].filter(Boolean).join(" + ") + " outstanding",
      "LTVs update with every price"],
    [h("div", { class: "input", style: "height:44px;width:300px" }, icon("search", 16), search), exportBtn, btn("New assessment", { kind: "primary", onclick: () => go("#/originate") })]),
    h("div", { class: "row wrap between", style: "margin-bottom:20px;gap:14px" }, chips, h("div", { class: "row", style: "gap:10px" }, mk, cc)), body);

  function filtered() {
    const q = state.q.trim().toLowerCase();
    const f = STAGES.find((x) => x[0] === state.stage)[3];
    return all.filter(f).filter((l) => (state.market === "all" || l.market === state.market) && (state.ccy === "all" || l.ccy === state.ccy))
      .filter((l) => !q || l.id.toLowerCase().includes(q) || (l.borrower || "").toLowerCase().includes(q))
      .sort((a, b) => urgency(b) - urgency(a));
  }
  function paint() {
    chips.replaceChildren(...STAGES.map(([k, label, tone, f]) => {
      const n = all.filter(f).filter((l) => (state.market === "all" || l.market === state.market) && (state.ccy === "all" || l.ccy === state.ccy)).length;
      return h("button", { class: `fchip ${state.stage === k ? "on" : ""}`, onclick: () => { state.stage = k; state.page = 0; paint(); } },
        tone ? h("i", { style: { background: `var(--${tone})` } }) : null, label, h("span", { class: "n" }, String(n)));
    }));
    const rows = filtered();
    const pages = Math.max(1, Math.ceil(rows.length / PER));
    state.page = Math.min(state.page, pages - 1);
    const view = rows.slice(state.page * PER, state.page * PER + PER);
    if (!rows.length) {
      body.replaceChildren(all.length ? emptyState("search", "No loans match", "Try another stage, market or search.") :
        emptyState("layers", "No loans yet", "Start with an assessment of a borrower's portfolio.", btn("New assessment", { kind: "primary", onclick: () => go("#/originate") })));
      return;
    }
    const tbl = h("table", { class: "table loans-table" },
      h("thead", null, h("tr", null, ...["Borrower · Loan", "Market", "Outstanding", "Collateral", "LTV now · call level", "Stage", "Chance of a call", "Last event"].map((t, i) => h("th", { class: i >= 2 && i <= 3 ? "r" : "" }, t)))),
      h("tbody", null, view.map((l, i) => {
        const e = last[l.id];
        return h("tr", { class: "click", style: `animation:rise .5s var(--ease) ${i * 22}ms both`, onclick: () => go(l.href) },
          h("td", null, h("div", null, l.borrower), h("div", { class: "sub" }, l.id)),
          h("td", { class: "small muted" }, l.market === "CRYPTO" ? "Crypto" : l.market),
          h("td", { class: "r mono" }, money(l.debt ?? l.recommended, l.ccy, { compact: true })),
          h("td", { class: "r mono" }, money(l.value, l.ccy, { compact: true })),
          h("td", null, ltvBar(l)),
          h("td", null, chip(l.tone.t, l.tone.label)),
          h("td", { class: "small" }, chance(l)),
          h("td", { class: "small muted" }, e ? `${eventInfo(e).title} ${sameDay(e.created_at) ? timeFmt(e.created_at) : dateFmt(e.created_at)}` : l.opened ? `Booked ${dateFmt(l.opened)}` : "—"));
      })));
    body.replaceChildren(h("div", { class: "scroll-x swap" }, tbl),
      h("div", { class: "row between mt16" }, h("span", { class: "xs" }, `Showing ${state.page * PER + 1}–${state.page * PER + view.length} of ${rows.length} · sorted by urgency`),
        pages > 1 ? h("div", { class: "pager" }, pageNums(pages).map((p) => p === "…" ? h("span", { class: "xs" }, "…") :
          h("button", { class: p === state.page ? "on" : "", onclick: () => { state.page = p; paint(); scrollTo({ top: 0, behavior: "smooth" }); } }, String(p + 1)))) : h("span")));
  }
  paint();
  return el;
}

const sameDay = (iso) => new Date(iso).toDateString() === new Date().toDateString();
function pageNums(n) {
  const c = state.page, out = [];
  for (let i = 0; i < n; i++) if (i < 3 || i === n - 1 || Math.abs(i - c) <= 1) out.push(i); else if (out[out.length - 1] !== "…") out.push("…");
  return out;
}
function ltvBar(l) {
  if (l.ltv == null) return h("span", { class: "faint mono small" }, l.starting != null ? `offer ${pct(l.starting)}` : "—");
  const scale = Math.max(1, (l.call || 0.8) * 1.15);
  const c = { sale: "var(--sale)", call: "var(--call)", notice: "var(--notice)" }[l.tone.t] || "var(--ok)";
  return h("div", { class: "ltvcell" },
    h("div", { class: "mono small" }, h("span", { style: { color: c === "var(--ok)" ? "var(--t1)" : c } }, pct(l.ltv)), h("span", { class: "faint" }, `  call ${pct(l.call, l.call && (l.call * 100) % 1 ? 1 : 0)}`)),
    h("div", { class: "ltvbar" }, h("i", { style: { width: `${Math.min(100, (l.ltv / scale) * 100)}%`, background: c } }), l.call ? h("b", { style: { left: `${(l.call / scale) * 100}%` } }) : null));
}
function chance(l) {
  if (!isLive(l.raw)) return h("span", { class: "faint" }, "—");
  if (l.stage >= 3 || l.state !== "active") return h("span", { class: "faint" }, "—");
  if (l.tone.t === "notice" && l.p5 != null) return `${pct(l.p5, 0)} in 5 sessions`;
  return l.pTerm != null ? `${odds(l.pTerm)} over term` : "—";
}
function exportCsv(rows) {
  const head = ["loan_id", "borrower", "market", "currency", "state", "stage", "outstanding", "collateral_value", "ltv", "call_ltv", "chance_of_call_term"];
  const esc = (v) => (v == null ? "" : /[",\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v));
  const csv = [head.join(","), ...rows.map((l) => [l.id, l.borrower, l.market, l.ccy, l.state, l.tone.label, l.debt, l.value, l.ltv, l.call, l.pTerm].map(esc).join(","))].join("\n");
  const a = h("a", { href: URL.createObjectURL(new Blob([csv], { type: "text/csv" })), download: `lombard-loans-${new Date().toISOString().slice(0, 10)}.csv` });
  document.body.append(a); a.click(); a.remove();
}
