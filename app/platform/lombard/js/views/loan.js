import { h, icon, money, price, pct, int, odds, ccyOf, SYM, counter, ladder, toast, chip, tone, stagger, emptyState, dateFmt, ago, sk, modal } from "../ui.js";
import { api } from "../api.js";
import { withData, go } from "../main.js";
import { pageHead, panelHead, stat, btn, busy, levels, eventInfo, recKind, runStress, stressResult, STRESS_WHAT } from "./common.js";
import { changePanel } from "./change.js";

export async function mount(root, [loanId], ctx) {
  const id = encodeURIComponent(loanId);
  const paths = [`/loans/${id}`, `/loans/${id}/events`, `/loans/${id}/ledger`, `/loans/${id}/collateral`];
  const w = await withData(root, ctx, paths, (loan, ev, led, col) => {
    if (["evaluated", "evaluating", "proposed"].includes(loan.state)) { setTimeout(() => go(`#/decision/${id}`)); return h("div"); }
    return render(loan, ev?.events || [], led?.entries || [], col, ctx, () => w && w.refresh());
  }, { layout: "main", optional: paths.slice(1), poll: 20000 });
}

function render(loan, events, ledger, col, ctx, refresh) {
  const ccy = ccyOf(loan.market), mon = loan.latest_monitoring, lv = levels(mon) || {};
  const t = tone(loan);
  const title = h("h1", null, loan.borrower_ref || loan.loan_id);
  const holdings = h("div", null, sk("line", "width:70%"), sk("line", "width:55%;margin-top:16px"));
  const pfPath = `/portfolios/${encodeURIComponent(loan.portfolio_id)}`;
  const fill = (pf) => {
    title.textContent = pf.borrower_ref || loan.loan_id;
    const v = pf.valuation || {}, by = v.by_instrument || {};
    holdings.replaceChildren(h("table", { class: "table swap" }, h("thead", null, h("tr", null, h("th", null, "Instrument"), h("th", { class: "r" }, "Quantity"), h("th", { class: "r" }, "Price"), h("th", { class: "r" }, "Value"), h("th", { class: "r" }, "Weight"))),
      h("tbody", null, (pf.holdings || []).map((x) => h("tr", null, h("td", null, x.symbol), h("td", { class: "r mono" }, int(x.quantity)),
        h("td", { class: "r mono" }, by[x.symbol] != null ? price(by[x.symbol] / x.quantity, ccy) : "—"), h("td", { class: "r mono" }, money(by[x.symbol], ccy, { compact: true })),
        h("td", { class: "r mono" }, v.securities_value ? pct((by[x.symbol] || 0) / v.securities_value, 0) : "—"))))),
      h("div", { class: "xs mt12" }, `Valued ${v.as_of ? `as of ${dateFmt(v.as_of)}` : ""}${v.simulated_prices ? " · sandbox prices" : ""}`));
  };
  const liveHs = col?.holdings || [];
  if (liveHs.length) {
    // Live collateral: bid/ask, spread, value at the bid and today's change, per holding.
    holdings.replaceChildren(h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Instrument", "Quantity", "Bid / ask", "Spread", "Value at bid", "Today"].map((x, i) => h("th", { class: i ? "r" : "" }, x)))),
      h("tbody", null, liveHs.map((x) => h("tr", null, h("td", null, x.symbol), h("td", { class: "r mono" }, int(x.quantity)),
        h("td", { class: "r mono" }, x.bid != null ? `${price(x.bid, ccy)} / ${price(x.ask, ccy).replace(SYM[ccy], "")}` : h("span", { class: "faint" }, `${price(x.price, ccy)} close`)),
        h("td", { class: "r mono faint" }, x.spread != null ? pct(x.spread, 2) : "—"),
        h("td", { class: "r mono" }, money(x.value_at_bid ?? x.value, ccy)),
        h("td", { class: `r mono ${x.change == null ? "faint" : x.change < 0 ? "c-sale" : "c-ok"}` }, x.change == null ? "—" : `${x.change > 0 ? "+" : ""}${(x.change * 100).toFixed(1)}%`))))),
    h("div", { class: "xs mt12" }, `${liveHs.some((x) => x.bid != null) ? "Live quotes" : "Last close; live quotes appear when your feed has a fresh quote"}${col.simulated_prices ? " · sandbox prices" : ""}`));
  }
  const c = api.cached(pfPath);
  if (c) { if (liveHs.length) title.textContent = c.borrower_ref || loan.loan_id; else fill(c); }
  else api.get(pfPath).then((pf) => { if (liveHs.length) title.textContent = pf.borrower_ref || loan.loan_id; else fill(pf); }).catch(() => { if (!liveHs.length) holdings.replaceChildren(h("div", { class: "muted small" }, "Holdings unavailable.")); });

  const live = ["active", "in_recovery", "settling"].includes(loan.state);
  const stressBtn = btn("Run stress test", { icon: "flask", disabled: !live || !mon, onclick: () => stress() });
  const monBtn = btn("Check now", { icon: "refresh", disabled: !live, title: "An out-of-schedule check: uses 1 credit on a plan", onclick: () => busy(monBtn, async () => {
    try {
      const r = await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/monitor`);
      toast("Monitoring pass complete", "ok", r && r.credits_used ? `${r.credits_used} credit used` : undefined); await refresh();
    } catch (e) { toast("Couldn't run the check", "sale", e.message); }
  }) });

  const openRecs = (loan.recommendations || []).filter((r) => r.status === "open");
  const position = h("div", { class: "panel" }, panelHead("Position", chip(t.t, t.label)),
    h("div", { class: "overline", style: "margin-bottom:10px;color:var(--t3)" }, "Outstanding"),
    h("div", { class: "figure-xl num" }, h("span", { class: "ccy" }, SYM[ccy]), counter(loan.debt ?? loan.principal ?? 0, (v) => int(v))),
    h("div", { class: "muted mt12", style: "font-size:14px" }, `Against ${money(mon?.collateral_value, ccy)} of collateral · principal ${money(loan.principal, ccy, { compact: true })} · ${loan.call_open ? "margin call open" : "no open call"}`),
    lv.call ? h("div", { class: "mt20" }, ladder({ now: lv.now, notice: lv.notice, call: lv.call, sell: lv.sell })) : null,
    mon ? h("div", { class: "banner mt16 " + (t.t === "sale" ? "sale" : t.t === "call" || t.t === "notice" ? "notice" : "brand") }, icon(t.t === "ok" ? "shield" : "alert", 18),
      h("div", null, h("div", null, actionText(mon.recommended_action)), h("div", { class: "small muted mt8" }, mon.margin_call_warning?.reading || ""))) : h("div", { class: "muted small mt16" }, "No monitoring pass yet."),
    openRecs.length ? h("div", { class: "row mt16", style: "gap:10px" }, ...openRecs.map((r) => btn(`Review: ${recKind(r.kind).title}`, { kind: recKind(r.kind).tone === "sale" ? "danger" : "primary", size: "s", onclick: () => go(`#/calls/${encodeURIComponent(r.rec_id)}`) }))) : null);

  const co = mon?.call_outlook || {};
  const outlook = h("div", { class: "panel" }, panelHead("Margin-call outlook", h("span", { class: "xs" }, mon ? `checked ${mon.freshness?.calculated_at ? ago(mon.freshness.calculated_at) : dateFmt(mon.as_of)}` : "")),
    mon ? h("div", null,
      h("div", { style: "font:400 20px/1.35 var(--sans)" }, loan.stage >= 3 ? "The margin call level has been reached." : co.fall_to_call != null ? `A ${pct(co.fall_to_call, 0)} fall in the collateral would trigger a margin call.` : "—"),
      h("div", { class: "stats mt20", style: "grid-template-columns:repeat(2,1fr);gap:20px" },
        stat("Within 1 week", pct(co.p_call_within?.["5"])), stat("Within 1 month", pct(co.p_call_within?.["21"])),
        stat("Rest of the term", odds(co.p_call_during_term)), stat("Safe to wait", mon.safe_waiting_sessions != null ? `${mon.safe_waiting_sessions} sessions` : "—")),
      h("div", { class: "xs mt16", style: "line-height:1.7" }, `${mon.freshness?.data_frequency || ""}${mon.freshness?.calculation_interval_minutes ? ` · recalculated every ${mon.freshness.calculation_interval_minutes} min` : ""}`))
      : emptyState("clock", "Waiting for the first check", "Monitoring runs on a schedule after booking."));

  const called = loan.call_open || loan.stage >= 3 || loan.state === "in_recovery";
  const right1 = called && mon ? clearCall(loan, mon, ccy) : outlook;

  const stressPanel = h("div", { class: "panel" }, panelHead("Stress test", stressBtn),
    stressResult(loan, ccy) || h("div", null, h("p", { class: "muted small", style: "margin:0;line-height:1.6" }, STRESS_WHAT),
      h("div", { class: "small mt12" }, "Tells you the chance of a loss, the expected loss, and the chance of a margin call or forced sale before maturity. It never changes the loan.")));

  const ledgerPanel = h("div", { class: "panel" }, panelHead("Ledger", h("span", { class: "xs" }, loan.simulated ? "simulated" : "")),
    ledger.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, h("th", null, "Date"), h("th", null, "Entry"), h("th", { class: "r" }, "Amount"))),
      h("tbody", null, ledger.slice(-12).reverse().map((e) => h("tr", null, h("td", { class: "mono small" }, dateFmt(e.value_date)), h("td", null, h("div", null, cap(e.kind.replace(/_/g, " "))), h("div", { class: "sub" }, e.ref || "")),
        h("td", { class: "r mono" }, e.instrument ? `${int(e.quantity)} ${e.instrument}` : money(e.amount, ccy)))))) : h("div", { class: "muted small" }, "No entries yet."));

  const activity = h("div", { class: "panel" }, panelHead("Activity"),
    events.length ? h("div", { class: "feed" }, events.slice(0, 10).map((e) => { const i = eventInfo(e); return h("div", { class: "ev" }, h("i", { style: { background: i.color } }), h("div", null, h("div", { class: "t" }, i.title), h("div", { class: "d" }, i.detail || dateFmt(e.as_of))), h("div", { class: "w" }, ago(e.created_at))); }))
      : h("div", { class: "muted small" }, "Nothing yet."));

  const el = h("div", null,
    h("div", { class: "pagehead" }, h("button", { class: "back", "aria-label": "Back", onclick: () => go("#/loans") }, icon("back", 18)),
      h("div", { class: "titles" }, title, h("div", { class: "meta" }, [loan.loan_id, loan.market, `${loan.policy_id} v${loan.policy_version}`, `opened ${dateFmt(loan.opened_on)}`, `matures ${dateFmt(loan.maturity_on)}`].flatMap((m, i) => (i ? [h("span", { class: "sep" }, "·"), m] : [m])))),
      h("div", { class: "actions" }, monBtn)),
    h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, position, h("div", { class: "panel" }, panelHead("Collateral"), holdings),
      changePanel(loan, ctx, refresh, symbolsFor), ledgerPanel)), stagger(h("div", { class: "col" }, right1, stressPanel, activity))));

  function stress() { runStress(loan.loan_id, title.textContent || loan.loan_id, () => ctx.alive() && refresh()); }
  return el;
}
// Eligible instruments for a loan's market: the collateral markets' instruments (a naira loan on
// dollar collateral uses its collateral market's list).
async function symbolsFor(market) {
  const parts = String(market).split("@")[0].split("+");
  const feeds = await Promise.all(parts.map((m) => api.get(`/market-data/status?market=${m}`).catch(() => null)));
  return [...new Set(feeds.flatMap((f) => Object.keys(f?.symbols || {})))].sort();
}
// For a margin-called loan: what clears the call (cash or more collateral) and the deadline.
function clearCall(loan, mon, ccy) {
  const value = mon.collateral_value, debt = loan.debt ?? mon.debt, restore = mon.restoration_level;
  const recovery = (loan.recommendations || []).find((r) => /recovery/.test(r.kind) && ["open", "approved"].includes(r.status));
  const grace = Number(loan.terms?.margin_call_grace_sessions ?? 1);
  let end = null;
  if (loan.call_opened_on) {
    end = new Date(`${loan.call_opened_on}T00:00:00`);
    let k = 0; while (k < grace) { end.setDate(end.getDate() + 1); if (loan.market === "CRYPTO" || end.getDay() % 6) k++; }
    const [hh, mm] = { NGX: [14, 30], US: [21, 0], CRYPTO: [23, 59], "US+CRYPTO": [21, 0] }[loan.market] || [17, 0];
    end.setHours(hh, mm, 0, 0);
  }
  const need = restore && debt > restore;
  const opt = (title, sub, amount) => h("div", { class: "optcard mt12" }, h("div", null, h("div", null, title), h("div", { class: "small faint mt8" }, sub)), h("div", { class: "figure-m num" }, money(amount, ccy)));
  return h("div", { class: "panel" }, panelHead("To clear the call", end ? h("span", { class: "xs c-call" }, end > Date.now() ? `grace ends ${end.toLocaleString("en-GB", { weekday: "short", hour: "2-digit", minute: "2-digit" })}` : "grace ended") : null),
    need ? h("div", null,
      h("div", { class: "small muted" }, `Bring the LTV back to ${pct(restore / value)} with either:`),
      opt("Pay down", "cash to the loan account", debt - restore),
      opt("Add collateral", `of eligible ${loan.market === "CRYPTO" ? "crypto" : loan.market === "US+CRYPTO" ? "US or crypto" : loan.market} holdings`, value * (debt / restore - 1)))
      : h("div", { class: "small muted" }, "The loan is back within its limits; the call can be cancelled."),
    h("div", { class: "row small muted mt16", style: "gap:8px;align-items:flex-start" }, icon("info", 15),
      recovery ? "A sale advisory is open: it sells the least collateral that restores the loan, easiest to sell first." : "If neither arrives in time, or waiting becomes unsafe, Lombard advises selling the least collateral that restores the loan, and nothing more."));
}
const actionText = (s) => cap((s || "").replace(/^none;\s*/i, "No action needed, ").replace(/\(s\)/g, "s"));
const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : "");
