import { h, icon, money, pct, int, odds, ccyOf, SYM, counter, areaChart, ladder, toast, chip, stagger, emptyState, reasonModal, instrumentName, field, sk } from "../ui.js";
import { api } from "../api.js";
import { go, withData } from "../main.js";
import { pageHead, panelHead, stat, btn } from "./common.js";

export async function mount(root, [loanId], ctx) {
  if (!loanId) return go("#/originate");
  const id = encodeURIComponent(loanId);
  await withData(root, ctx, [`/loans/${id}`], (loan) => {
    if (loan.state === "evaluating" || loan.state === "proposed" || (!loan.assessment && loan.evaluation_job_id)) return computing(loan, ctx, root);
    if (loan.state !== "evaluated" && loan.state !== "declined") { setTimeout(() => go(`#/loans/${id}`)); return h("div"); }
    return render(loan, ctx);
  }, { layout: "main" });
}

function computing(loan, ctx) {
  const el = h("div", null, pageHead("Decision", [loan.loan_id, "computing"], [], "#/loans"),
    h("div", { class: "panel compute" }, h("div", { class: "orbit" }, h("i"), h("i")), h("div", { class: "figure-m" }, "The assessment is still computing"), h("div", { class: "muted small" }, "This page updates by itself when it's ready.")));
  if (loan.evaluation_job_id) api.job(loan.evaluation_job_id).then(() => { if (ctx.alive()) { api.clearCache(); go(location.hash); } }).catch(() => {});
  return el;
}

function render(loan, ctx) {
  const a = loan.assessment || {};
  const ccy = ccyOf(loan.market), sym = SYM[ccy];
  const value = a.collateral_value;
  const rec = a.recommended_amount ?? loan.recommended_amount;
  const req = a.requested_amount ?? loan.requested_amount;
  const call = a.monitoring_reference?.call_ltv ?? a.time_to_cash?.call_ltv;
  const notice = a.cri_ltv ?? a.risk_capacity_ltv;
  const ttc = a.time_to_cash || {};
  const within = req ? req <= rec + 0.5 : true;
  const at = (req && a.call_outlook?.at_requested) || a.call_outlook?.at_approved || {};
  const startLtv = req && within ? req / value : rec / value;
  const borrower = h("span", null, "…");
  api.get(`/portfolios/${encodeURIComponent(loan.portfolio_id)}`).then((p) => (borrower.textContent = p.borrower_ref)).catch(() => (borrower.textContent = loan.portfolio_id));
  const status = a.decision_status === "CONFIRMED" ? "confirmed by an independent rerun" : (a.status_text || a.decision_status || "").toLowerCase();
  const none = !rec || rec <= 0;

  const bookBtn = btn("Book loan", { kind: "primary", disabled: loan.state !== "evaluated" || none, onclick: () => book() });
  const withdrawBtn = btn("Withdraw offer", { kind: "ghost", disabled: loan.state !== "evaluated", onclick: () => reasonModal({
    title: "Withdraw this offer?", lead: "The assessment stays on record; nothing is booked.", confirm: "Withdraw", kind: "danger",
    run: async (reason) => { await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/withdraw`, { reason }); toast("Offer withdrawn", "ok"); go("#/loans"); } }) });

  // ---------------- maximum loan
  const chipEl = none ? chip("sale", "No lending supported") : !req ? chip("brand", "Maximum") : within ? chip("ok", "Approved in full") : chip("notice", "Above the maximum");
  const left = h("div", { class: "panel" }, panelHead("Maximum loan", chipEl),
    h("div", { class: "figure-xl num" }, h("span", { class: "ccy" }, sym), counter(rec || 0, (v) => int(v))),
    h("p", { class: "muted", style: "font-size:14px;line-height:1.6;margin:16px 0 0" },
      none ? (a.assessment_outcome?.reason || "The collateral can't support a loan under this policy.") :
        req ? (within ? `You asked for ${money(req, ccy)} — within the maximum, with ${money(rec - req, ccy, { compact: true })} to spare.` : `You asked for ${money(req, ccy)}, ${money(req - rec, ccy, { compact: true })} above the maximum. You can book up to the maximum.`)
          : "The most this collateral supports under your policy.", " Amounts are rounded down to the nearest 1,000."),
    !none && call ? h("div", { class: "mt20" }, ladder({ now: startLtv, notice, call, sell: null, start: true })) : null,
    !none ? h("div", { class: "legend" },
      leg("var(--champ)", `Starts at ${pct(startLtv)} LTV`, `${money(req && within ? req : rec, ccy, { compact: true })} against ${money(value, ccy, { compact: true })} of collateral`),
      notice ? leg("var(--notice)", `Notice at ${pct(notice)}`, "Borrower warned when a call is likely within 5 sessions") : null,
      call ? leg("var(--call)", `Margin call at ${pct(call)}`, "The borrower is asked to top up or repay within the grace period") : null,
      leg("var(--sale)", "Sell if waiting is unsafe", "Re-checked at every pass, never on a fixed timer")) : null);

  // ---------------- outlook
  const curve = (a.call_outlook?.at_approved?.by_starting_ltv || []).filter((p) => !call || p.ltv < call);
  const pTerm = at.p_call_during_term;
  const whatIf = whatIfBlock(loan, a, ccy, value, call, rec, req);
  const right = h("div", { class: "panel" }, panelHead("Margin-call outlook", h("span", { class: "xs" }, `${at.sessions ?? "—"} sessions to maturity`)),
    h("div", { style: "font:400 22px/1.3 var(--sans);letter-spacing:-.01em" }, pTerm == null ? "—" : pTerm < 0.001 ? "A margin call during the term is very unlikely." : `About ${odds(pTerm)} chance of a margin call during the term.`),
    h("div", { class: "muted small mt8" }, at.when_called?.median_sessions ? `If one comes, most likely after about ${at.when_called.median_sessions} sessions — and the borrower is warned 5 sessions earlier.` : "The borrower is warned 5 sessions before a likely call."),
    curve.length > 2 ? h("div", { class: "mt20" }, areaChart(curve.map((p) => p.p_call_during_term), { labels: curve.map((p) => `${Math.round(p.ltv * 100)}% LTV`), height: 90, fmt: (v) => `${(v * 100).toFixed(1)}% chance of a call`, min: 0 })) : null,
    h("div", { class: "stats mt16" }, stat("Within 1 week", pct(at.p_call_within?.["5"])), stat("Within 1 month", pct(at.p_call_within?.["21"])), stat("Within the term", pct(pTerm)), stat("Fall to a call", pct(at.fall_to_call, 0))),
    h("div", { class: "divider" }), whatIf);

  // ---------------- time to cash
  const hs = ttc.holdings || [];
  const tot = hs.reduce((s, x) => s + x.market_value, 0) || 1;
  const sellLabel = (n) => (n <= 1 ? "Within a session" : n <= 3 ? `${Math.ceil(n)} sessions` : `${Math.ceil(n)} sessions · slow`);
  const table = h("div", { class: "panel" }, panelHead("Collateral · how quickly it sells"),
    hs.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Instrument", "Value", "Weight", "Time to sell"].map((t, i) => h("th", { class: i ? "r" : "" }, t)))),
      h("tbody", null, hs.map((x) => h("tr", null, h("td", null, instrumentName(x.holding)), h("td", { class: "r mono" }, money(x.market_value, ccy, { compact: true })),
        h("td", { class: "r mono" }, pct(x.market_value / tot, 0)), h("td", { class: `r mono ${x.sessions_to_sell > 3 ? "c-notice" : "c-ok"}` }, sellLabel(x.sessions_to_sell)))))) : h("div", { class: "muted small" }, "No per-holding detail for this assessment."));

  // Outcome-level reasons for the credit file; the method's workings stay out of the interface.
  const capLtv = a.institutional_maximum_ltv ?? (a.institutional_maximum && value ? a.institutional_maximum / value : null);
  const slowest = hs.slice().sort((x, y) => y.sessions_to_sell - x.sessions_to_sell)[0];
  const largest = hs.slice().sort((x, y) => y.market_value - x.market_value)[0];
  const reasons = none ? [a.assessment_outcome?.reason || "The collateral can't support a loan under this policy."] : [
    /institutional/i.test(a.binding_constraint || "") ? `Your policy's maximum LTV${capLtv ? ` of ${pct(capLtv, 0)}` : ""} sets the limit; the collateral's risk would allow more.`
      : `The collateral's risk sets the limit, below your policy's maximum${capLtv ? ` of ${pct(capLtv, 0)}` : ""}.`,
    req ? (within ? "The requested amount is within the maximum." : "The requested amount is above the maximum; you can book up to the maximum.") : null,
    slowest ? `${instrumentName(slowest.holding)} is the slowest holding to sell (${sellLabel(slowest.sessions_to_sell).toLowerCase()}).` : null,
    largest && hs.length > 1 ? `${instrumentName(largest.holding)} is ${pct(largest.market_value / tot, 0)} of the collateral.` : null,
    a.decision_status === "CONFIRMED" ? "The amount was confirmed by an independent re-check." : null,
  ].filter(Boolean);
  const why = h("div", { class: "panel" }, panelHead("Why this amount"),
    h("ul", { class: "bullets" }, reasons.map((t) => h("li", null, t))),
    h("div", { class: "xs mt16", style: "line-height:1.7" }, "Advisory — your institution decides. The full decision record is kept for your credit and model-risk teams."));

  const el = h("div", null,
    pageHead("Decision", [borrower, loan.loan_id, loan.state === "declined" ? (loan.decision_status === "WITHDRAWN" ? "withdrawn" : "declined") : status], [withdrawBtn, bookBtn], "#/originate"),
    stagger(h("div", { class: "grid", style: "grid-template-columns:minmax(0,1fr) minmax(0,1.1fr)" }, left, right)),
    stagger(h("div", { class: "grid mt24", style: "grid-template-columns:minmax(0,1.6fr) minmax(0,1fr)" }, table, why)));

  function book() {
    const amt = h("input", { value: Math.round(req && within ? req : rec).toLocaleString("en-US"), inputMode: "decimal" });
    const note = h("div", { class: "hint mt8" }, `Up to ${money(rec, ccy)}.`);
    amt.addEventListener("input", () => { const v = Number(amt.value.replace(/[^0-9.]/g, "")); note.className = v > rec ? "err mt8" : "hint mt8"; note.textContent = v > rec ? `Above the maximum of ${money(rec, ccy)}.` : `${pct(v / value)} starting LTV.`; });
    reasonModal({ title: "Book this loan", lead: "Booking records the drawdown and starts monitoring. The CRI advises; your systems disburse the funds.", confirm: "Book loan",
      extra: h("div", { style: "margin-bottom:16px" }, field("Amount", amt, ccy), note), placeholder: "Credit committee reference or reason",
      run: async (reason) => {
        const v = Number(amt.value.replace(/[^0-9.]/g, ""));
        if (!v || v > rec) { toast("Enter an amount up to the maximum", "notice"); return false; }
        await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/book`, { amount: v, reason });
        toast("Loan booked", "ok", "Monitoring has started."); ctx.refreshBadges();
        go(`#/loans/${encodeURIComponent(loan.loan_id)}`);
      } });
  }
  return el;
}
const leg = (c, a, b) => h("div", { class: "li" }, h("i", { style: { background: c } }), h("span", null, a), h("span", { class: "faint" }, b));

function whatIfBlock(loan, a, ccy, value, call, rec, req) {
  const maxL = Math.min(0.9, (call || 0.9) - 0.01), recL = rec / value, reqL = req ? req / value : null;
  const range = h("input", { type: "range", class: "range", min: 0.05, max: maxL.toFixed(3), step: 0.005, value: Math.min(maxL, reqL || recL).toFixed(3) });
  const tiles = h("div", { class: "tiles mt16" });
  let t;
  // The amount follows the thumb while dragging; the chances arrive when the slider rests.
  const bubble = h("div", { class: "slider-bubble" });
  const setP = () => {
    const pos = ((range.value - 0.05) / (maxL - 0.05)) * 100, v = Number(range.value);
    range.style.setProperty("--p", `${pos}%`);
    bubble.style.left = `calc(${pos}% + ${10 - pos * 0.2}px)`;
    bubble.replaceChildren(h("b", null, money(v * value, ccy, { compact: true })), h("span", null, ` · ${pct(v)} LTV`));
    bubble.classList.toggle("over", v > recL + 0.0005);
    const first = tiles.querySelector(".tile.sel");
    if (first) { first.querySelector(".figure-m").textContent = money(v * value, ccy, { compact: true }); first.querySelector(".xs").textContent = `${pct(v)} · your pick`; first.querySelector(".small").textContent = "…"; }
  };
  const run = () => {
    setP();
    clearTimeout(t);
    t = setTimeout(async () => {
      const pick = Number(range.value);
      const ltvs = [pick];
      for (const c of [reqL, recL, Math.max(0.1, recL - 0.1), Math.max(0.05, recL - 0.2)]) if (c != null && ltvs.every((x) => Math.abs(x - c) > 0.004) && ltvs.length < 3) ltvs.push(c);
      tiles.style.opacity = 0.55;
      try {
        const r = await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/what-if`, { ltvs });
        tiles.replaceChildren(...r.rows.map((row, i) => h("div", { class: `tile swap ${i === 0 ? "sel" : ""}` },
          h("div", { class: "xs" }, `${pct(row.ltv)}${i === 0 ? " · your pick" : Math.abs(row.ltv - recL) < 0.002 ? " · maximum" : reqL && Math.abs(row.ltv - reqL) < 0.002 ? " · requested" : ""}`),
          h("div", { class: "figure-m mt8" }, money(row.amount, ccy, { compact: true })),
          h("div", { class: "small muted mt8" }, row.above_margin_call_level ? "Above the call level" : `${odds(row.p_call_during_term)} chance of a call`))));
      } catch (e) { tiles.replaceChildren(h("div", { class: "err" }, e.message)); }
      tiles.style.opacity = 1;
    }, 260);
  };
  range.addEventListener("input", run);
  tiles.append(...[0, 1, 2].map(() => h("div", { class: "tile" }, sk("line", "width:60%"), sk("line", "width:80%;height:22px;margin-top:12px"), sk("line", "width:70%;margin-top:12px"))));
  tiles.style.transition = "opacity .25s";
  queueMicrotask(() => { setP(); run(); });
  return h("div", null, h("div", { class: "row between" }, h("div", { style: "font-weight:500" }, "What if you lend a different amount?"), h("span", { class: "xs" }, "compare only · nothing is booked")), h("div", { class: "slider-wrap" }, bubble, range), tiles);
}
