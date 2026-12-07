import { h, icon, money, price, pct, int, odds, ccyOf, SYM, counter, ladder, toast, chip, tone, stagger, emptyState, dateFmt, ago, sk, modal } from "../ui.js";
import { api } from "../api.js";
import { withData, go } from "../main.js";
import { pageHead, panelHead, stat, btn, busy, levels, eventInfo, recKind } from "./common.js";

export async function mount(root, [loanId], ctx) {
  const id = encodeURIComponent(loanId);
  const w = await withData(root, ctx, [`/loans/${id}`, `/loans/${id}/events`, `/loans/${id}/ledger`], (loan, ev, led) => {
    if (["evaluated", "evaluating", "proposed"].includes(loan.state)) { setTimeout(() => go(`#/decision/${id}`)); return h("div"); }
    return render(loan, ev?.events || [], led?.entries || [], ctx, () => w && w.refresh());
  }, { layout: "main", optional: [`/loans/${id}/events`, `/loans/${id}/ledger`], poll: 20000 });
}

function render(loan, events, ledger, ctx, refresh) {
  const ccy = ccyOf(loan.market), mon = loan.latest_monitoring, lv = levels(mon) || {};
  const t = tone(loan);
  const title = h("h1", null, loan.loan_id);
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
  const c = api.cached(pfPath); if (c) fill(c); else api.get(pfPath).then(fill).catch(() => holdings.replaceChildren(h("div", { class: "muted small" }, "Holdings unavailable.")));

  const live = ["active", "in_recovery", "settling"].includes(loan.state);
  const stressBtn = btn("Run stress test", { icon: "flask", disabled: !live || !mon, onclick: () => stress() });
  const monBtn = btn("Check now", { icon: "refresh", disabled: !live, onclick: () => busy(monBtn, async () => {
    try { await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/monitor`); toast("Monitoring pass complete", "ok"); await refresh(); } catch (e) { toast("Couldn't run the check", "sale", e.message); }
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

  const st = loan.stress_test, cr = loan.conditional_risk;
  const stressPanel = h("div", { class: "panel" }, panelHead("Stress test", stressBtn),
    st || cr ? h("div", null, st?.comparison ? h("div", { class: "banner " + (st.disagreement ? "notice" : "brand") }, icon(st.disagreement ? "alert" : "check", 18), cap(st.comparison)) : null,
      h("div", { class: "stats mt16", style: "grid-template-columns:repeat(2,1fr)" }, stat("Expected loss from now", money(cr?.expected_loss_from_now, ccy)), stat("Run", dateFmt(cr?.as_of || st?.as_of))))
      : h("div", { class: "muted small" }, "The full lifecycle simulation, on request. Costs credits; it never changes the loan's terms."));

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
    h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, position, h("div", { class: "panel" }, panelHead("Collateral"), holdings), ledgerPanel)), stagger(h("div", { class: "col" }, outlook, stressPanel, activity))));

  async function stress() {
    const n = (cr || st) ? "Run it again?" : "Run a stress test?";
    modal({ title: n, body: h("p", { class: "muted", style: "margin:0;line-height:1.6" }, "The full lifecycle simulation from today's position, compared with time-to-cash. It costs credits (more holdings and longer remaining terms cost more) and doesn't change the loan."),
      actions: [{ label: "Cancel", kind: "ghost" }, { label: "Run stress test", kind: "primary", run: async () => {
        const r = await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/conditional-risk`, {});
        toast(r.status === "queued" ? `Stress test running · ${r.credits ?? "?"} credits` : cap(r.status), "info", r.credit_balance != null ? `${int(r.credit_balance)} credits left` : undefined);
        const jid = r.job?.job_id || r.job_id;
        if (jid) api.job(jid).then(() => { toast("Stress test complete", "ok", loan.loan_id); if (ctx.alive()) refresh(); }).catch(() => {});
      } }] });
  }
  return el;
}
const actionText = (s) => cap((s || "").replace(/^none;\s*/i, "No action needed — ").replace(/\(s\)/g, "s"));
const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : "");
