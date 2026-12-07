import { h, icon, money, price, pct, int, odds, ccyOf, SYM, counter, ladder, toast, chip, tone, stagger, emptyState, dateFmt, timeFmt, modal, field, segmented, areaChart } from "../ui.js";
import { api } from "../api.js";
import { withData, go } from "../main.js";
import { panelHead, btn, levels, eventInfo, recKind, isRecovery, runStress, stressResult, setPeople, personName } from "./common.js";

const CLOSE = { NGX: [14, 30], US: [21, 0], CRYPTO: [23, 59] }; // market close, WAT

export async function mount(root, [loanId], ctx) {
  const id = encodeURIComponent(loanId);
  const paths = [`/loans/${id}`, `/loans/${id}/events`, `/loans/${id}/history`, `/loans/${id}/collateral`, "/members"];
  const w = await withData(root, ctx, paths, (loan, ev, hist, col, mem) => {
    if (["evaluated", "evaluating", "proposed"].includes(loan.state)) { setTimeout(() => go(`#/decision/${id}`)); return h("div"); }
    setPeople(mem?.members);
    return render(loan, ev?.events || [], hist?.points || [], col, ctx, () => w && w.refresh());
  }, { layout: "main", optional: paths.slice(1), poll: 20000 });
}

function render(loan, events, hist, col, ctx, refresh) {
  const ccy = ccyOf(loan.market), mon = loan.latest_monitoring, lv = levels(mon) || {};
  const t = tone(loan), live = ["active", "in_recovery", "settling"].includes(loan.state);
  const title = h("h1", { style: "margin:0" }, loan.borrower_ref || loan.loan_id);
  const pfPath = `/portfolios/${encodeURIComponent(loan.portfolio_id)}`;
  const fillName = (pf) => { title.textContent = pf.borrower_ref || loan.loan_id; };
  const cp = api.cached(pfPath); if (cp) fillName(cp); else api.get(pfPath).then(fillName).catch(() => {});
  const openRec = (loan.recommendations || []).find((r) => r.status === "open");
  const recoveryRec = (loan.recommendations || []).find((r) => isRecovery(r.kind) && ["open", "approved"].includes(r.status));
  const startLtv = loan.assessment?.recommended_ltv ?? hist[0]?.ltv;
  const days = loan.opened_on && loan.maturity_on ? Math.round((Date.parse(loan.maturity_on) - Date.parse(loan.opened_on)) / 864e5) : null;

  const head = h("div", { class: "pagehead", style: "align-items:center" },
    h("button", { class: "back", style: "margin-bottom:0", "aria-label": "Back", onclick: () => go("#/loans") }, icon("back", 18)),
    h("div", { class: "titles" }, h("div", { class: "row", style: "gap:16px;align-items:center" }, title, chip(t.t, t.label)),
      h("div", { class: "meta mt8" }, [loan.loan_id, loan.market === "CRYPTO" ? "Crypto" : loan.market,
        loan.opened_on ? `booked ${dateFmt(loan.opened_on, { day: "2-digit", month: "short", year: "numeric" })}` : null, days ? `${days} days${loan.terms?.annual_rate != null ? ` at ${pct(loan.terms.annual_rate, 1)}` : ""}` : null,
        loan.maturity_on ? `matures ${dateFmt(loan.maturity_on, { day: "2-digit", month: "short", year: "numeric" })}` : null, loan.simulated ? "sandbox" : null]
        .filter(Boolean).flatMap((m, i) => (i ? [h("span", { class: "sep" }, "·"), m] : [m])))),
    h("div", { class: "actions" },
      btn("Record top-up", { disabled: !live, onclick: () => topUp(loan, ccy, refresh) }),
      btn("Stress test", { icon: "flask", disabled: !live || !mon, onclick: () => runStress(loan.loan_id, title.textContent, () => ctx.alive() && refresh()) }),
      recoveryRec ? btn("Recovery plan", { kind: "primary", onclick: () => go(`#/calls/${encodeURIComponent(recoveryRec.rec_id)}`) })
        : openRec ? btn(`Review ${recKind(openRec.kind).title.toLowerCase()}`, { kind: "primary", onclick: () => go(`#/calls/${encodeURIComponent(openRec.rec_id)}`) }) : null));

  // ---------------- live LTV
  const prevLtv = hist.length > 1 ? hist[hist.length - 2].ltv : null;
  const delta = lv.now != null && prevLtv != null ? lv.now - prevLtv : null;
  const ltvColor = { sale: "var(--sale)", call: "var(--call)", notice: "var(--notice)" }[t.t] || "var(--t1)";
  const fresh = mon?.freshness || {};
  const pts = hist.filter((p) => p.ltv != null);
  const liveP = h("div", { class: "panel" },
    h("div", { class: "panel-head" }, h("div", { class: "overline" }, "Live LTV"),
      h("div", { class: "right xs" }, h("span", { class: "live-dot" }), ` ${fresh.data_frequency || "latest prices"}${fresh.calculated_at ? ` · ${timeFmt(fresh.calculated_at)}` : ""}`)),
    h("div", { class: "row between", style: "align-items:flex-end;gap:24px;flex-wrap:wrap" },
      h("div", { class: "row", style: "align-items:baseline;gap:14px" },
        h("div", { class: "figure-xl num", style: { color: ltvColor } }, counter((lv.now ?? 0) * 100, (v) => `${v.toFixed(1)}%`)),
        delta != null && Math.abs(delta) > 0.0005 ? h("span", { class: `mono small ${delta > 0 ? "c-call" : "c-ok"}` }, `${delta > 0 ? "▲" : "▼"} ${Math.abs(delta * 100).toFixed(1)} pts since last session`) : null),
      h("div", { class: "row", style: "gap:28px" },
        h("div", { style: "text-align:right" }, h("div", { class: "overline", style: "color:var(--t3)" }, "Outstanding"), h("div", { class: "figure-m mt8 num" }, money(loan.debt ?? mon?.debt, ccy))),
        h("div", { style: "text-align:right" }, h("div", { class: "overline", style: "color:var(--t3)" }, "Collateral"), h("div", { class: "figure-m mt8 num" }, money(mon?.collateral_value, ccy))))),
    lv.call ? h("div", { class: "mt16" }, ladder({ now: lv.now, notice: lv.notice, call: lv.call, sell: lv.sell, startAt: startLtv })) : null,
    h("div", { class: "mt8" }, pts.length > 1 ? ltvChart(pts, lv) : h("div", { class: "small muted", style: "padding:20px 0" }, "The LTV history builds up with each monitoring pass.")),
    callBanner(loan, mon, lv));

  // ---------------- to clear / headroom
  const value = mon?.collateral_value, debt = loan.debt ?? mon?.debt, restore = mon?.restoration_level;
  let clear;
  if (mon && loan.stage >= 1 && restore && debt > restore) {
    const pay = debt - restore, add = value * (debt / restore - 1);
    clear = h("div", { class: "panel" }, panelHead(loan.stage >= 3 ? "To clear the call" : "To clear the notice"),
      h("div", { class: "small muted", style: "margin-bottom:14px" }, `Bring the LTV back to ${pct(restore / value)} with either:`),
      h("div", { class: "optcard" }, h("div", null, h("div", null, "Pay down"), h("div", { class: "small faint mt8" }, "cash to the loan account")), h("div", { class: "figure-m num" }, money(pay, ccy))),
      h("div", { class: "optcard mt12" }, h("div", null, h("div", null, "Add collateral"), h("div", { class: "small faint mt8" }, `of eligible ${loan.market === "CRYPTO" ? "crypto" : loan.market} holdings`)), h("div", { class: "figure-m num" }, money(add, ccy))),
      h("div", { class: "row small muted mt16", style: "gap:8px;align-items:flex-start" }, icon("info", 15),
        recoveryRec ? "A sale advisory is open: it sells the least collateral that restores the loan, easiest to sell first." : "If neither arrives in time, Lombard advises selling the least collateral that restores the loan — and nothing more."));
  } else if (mon) {
    const fallNotice = lv.notice && lv.now ? 1 - lv.now / lv.notice : null;
    clear = h("div", { class: "panel" }, panelHead("Headroom"),
      h("div", { class: "optcard" }, h("div", null, h("div", null, "Before an advance notice"), h("div", { class: "small faint mt8" }, "fall the collateral can take")), h("div", { class: "figure-m num" }, pct(fallNotice, 0))),
      h("div", { class: "optcard mt12" }, h("div", null, h("div", null, "Before a margin call"), h("div", { class: "small faint mt8" }, "fall the collateral can take")), h("div", { class: "figure-m num" }, pct(mon.call_outlook?.fall_to_call, 0))),
      h("div", { class: "row small muted mt16", style: "gap:8px" }, icon("shield", 15), mon.safe_waiting_sessions ? `Safe to wait ${mon.safe_waiting_sessions} sessions before a call would be needed.` : "Re-checked with every price update."));
  } else clear = h("div", { class: "panel" }, panelHead("Position"), emptyState("clock", "Waiting for the first check", "Monitoring starts after booking."));

  // ---------------- outlook
  const co = mon?.call_outlook || {};
  const row = (label, v, cls = "") => h("div", { class: "row between", style: "padding:7px 0" }, h("span", { class: "small" }, label), h("span", { class: `mono small ${cls}` }, v));
  const sr = stressResult(loan, ccy);
  const outlook = h("div", { class: "panel" }, panelHead("Outlook from here"),
    mon ? h("div", null,
      loan.stage >= 3 ? row("Margin-call level", "reached", "c-call") : row("Margin call within 5 sessions", pct(co.p_call_within?.["5"], 0), (co.p_call_within?.["5"] || 0) > 0.2 ? "c-call" : ""),
      loan.stage < 3 ? row("Margin call within a month", pct(co.p_call_within?.["21"], 0)) : null,
      loan.stage < 3 ? row("Margin call before maturity", odds(co.p_call_during_term)) : null,
      row("Advance notice before a likely call", "5 sessions", "c-ok"),
      sr ? h("div", { class: "divider", style: "margin:12px 0" }) : null,
      sr || h("div", { class: "xs mt12", style: "line-height:1.6" }, "Run a stress test for the chance of a loss and of a forced sale to maturity."))
      : h("div", { class: "small muted" }, "Appears after the first monitoring pass."));

  // ---------------- collateral live
  const hs = col?.holdings || [];
  const colP = h("div", { class: "panel" }, panelHead("Collateral · live", h("span", { class: "xs" }, `${hs.length} holding${hs.length === 1 ? "" : "s"}${col?.simulated_prices ? " · sandbox prices" : ""}`)),
    hs.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Instrument", "Quantity", "Bid / ask", "Spread", "Value", "Today"].map((x, i) => h("th", { class: i ? "r" : "" }, x)))),
      h("tbody", null, hs.map((x) => h("tr", null, h("td", null, x.symbol), h("td", { class: "r mono" }, int(x.quantity)),
        h("td", { class: "r mono" }, x.bid != null ? `${price(x.bid, ccy)} / ${price(x.ask, ccy).replace(SYM[ccy], "")}` : h("span", { class: "faint" }, `${price(x.price, ccy)} close`)),
        h("td", { class: "r mono faint" }, x.spread != null ? pct(x.spread, 2) : "—"),
        h("td", { class: "r mono" }, money(x.value_at_bid ?? x.value, ccy)),
        h("td", { class: `r mono ${x.change == null ? "faint" : x.change < 0 ? "c-sale" : "c-ok"}` }, x.change == null ? "—" : `${x.change > 0 ? "+" : ""}${(x.change * 100).toFixed(1)}%`)))))
      : h("div", { class: "small muted" }, "Holdings unavailable."));

  // ---------------- timeline
  const tl = [...events].reverse().slice(-8);
  const ge = loan.call_open && loan.call_opened_on ? graceEnd(loan) : null;
  if (ge && ge > Date.now()) tl.push({ type: "_grace", created_at: ge.toISOString(), upcoming: true });
  const timeline = h("div", { class: "panel" }, panelHead("Timeline"),
    tl.length ? h("div", { class: "tline" }, tl.map((e) => {
      const i = e.type === "_grace" ? { title: "Grace ends", color: "var(--t3)" } : eventInfo(e);
      const who = e.data?.actor ? personName(e.data.actor) : null;
      return h("div", { class: `tl ${e.upcoming ? "up" : ""}` }, h("i", { style: { background: i.color } }), h("span", { class: "small" }, i.title),
        h("span", { class: "xs", style: "text-align:right" }, [sameDay(e.created_at) ? `Today ${timeFmt(e.created_at)}` : `${dateFmt(e.created_at)} ${timeFmt(e.created_at)}`, who, e.upcoming ? "upcoming" : null].filter(Boolean).join(" · ")));
    })) : h("div", { class: "small muted" }, "Nothing yet."));

  return h("div", null, head,
    h("div", { class: "grid", style: "grid-template-columns:minmax(0,1.6fr) minmax(0,1fr)" },
      stagger(h("div", { class: "col" }, liveP, colP)), stagger(h("div", { class: "col" }, clear, outlook, timeline))));
}

const sameDay = (iso) => iso && new Date(iso).toDateString() === new Date().toDateString();
function graceEnd(loan) {
  const grace = Number(loan.terms?.margin_call_grace_sessions ?? 1);
  const d = new Date(`${loan.call_opened_on}T00:00:00`);
  let k = 0; while (k < grace) { d.setDate(d.getDate() + 1); if (loan.market === "CRYPTO" || d.getDay() % 6) k++; }
  const [hh, mm] = CLOSE[loan.market] || [17, 0];
  d.setHours(hh, mm, 0, 0);
  return d;
}
const fmtLeft = (ms) => { const m = Math.floor(ms / 60000), hh = Math.floor(m / 60); return hh >= 24 ? `${Math.floor(hh / 24)}d ${hh % 24}h` : `${hh}h ${String(m % 60).padStart(2, "0")}m`; };
function callBanner(loan, mon, lv) {
  if (!mon) return null;
  if (loan.state === "in_recovery") return h("div", { class: "banner sale mt16" }, icon("alert", 18), h("div", null, h("div", null, "Sale orders released to your systems"), h("div", { class: "small muted mt8" }, "The loan returns to normal monitoring once the sale settles.")));
  if (!loan.call_open) return loan.stage >= 1 ? h("div", { class: "banner notice mt16" }, icon("bell", 18), h("div", null, h("div", null, "Advance notice: a margin call is likely within 5 sessions"), h("div", { class: "small muted mt8" }, "The borrower can top up now to avoid it."))) : null;
  const end = graceEnd(loan), left = end - Date.now();
  const cd = h("div", { class: "figure-m c-call num" }, left > 0 ? fmtLeft(left) : "ended");
  if (left > 0) { const id = setInterval(() => { if (!cd.isConnected) return clearInterval(id); const l = end - Date.now(); cd.textContent = l > 0 ? fmtLeft(l) : "ended"; }, 30000); }
  return h("div", { class: "banner mt16", style: "--c:var(--call);justify-content:space-between" },
    h("div", { class: "row", style: "gap:12px" }, icon("clock", 18), h("div", null,
      h("div", null, `Margin call issued ${dateFmt(loan.call_opened_on)} — the borrower has until ${end.toLocaleString("en-GB", { weekday: "short", hour: "2-digit", minute: "2-digit" })} to restore.`),
      h("div", { class: "small muted mt8" }, lv.sell ? `If LTV reaches ${pct(lv.sell)} first, Lombard advises selling at once.` : "If waiting becomes unsafe first, Lombard advises selling at once."))), cd);
}

// LTV over time with the notice, call and sell levels as dashed lines.
function ltvChart(points, lv) {
  const vals = points.map((p) => p.ltv);
  const top = Math.max(...vals, lv.sell || 0, lv.call || 0) * 1.04, bottom = Math.max(0, Math.min(...vals) * 0.9);
  const wrap = areaChart(vals, { labels: points.map((p) => dateFmt(p.as_of)), height: 140, fmt: (v) => `LTV ${pct(v)}`, min: bottom, max: top, yPad: 0, knots: [vals.length - 1], color: "var(--call)" });
  const svg = wrap.querySelector("svg");
  const Y = (v) => 140 - 8 - ((v - bottom) / (top - bottom || 1)) * (140 - 8);
  [[lv.notice, "#E3B862"], [lv.call, "#EC8A5E"], [lv.sell, "#EE5A52"]].forEach(([v, c]) => {
    if (v == null || v > top || v < bottom) return;
    const ln = h("line", { x1: 0, x2: 720, y1: Y(v), y2: Y(v), stroke: c, "stroke-opacity": ".55", "stroke-dasharray": "3 4" });
    svg.insertBefore(ln, svg.children[1] || null);
  });
  return wrap;
}

// Record a top-up: cash paid to the loan account, or more holdings pledged (assessed first).
function topUp(loan, ccy, refresh) {
  let mode = "cash";
  const amount = h("input", { inputMode: "decimal", placeholder: "0" });
  const sym = h("input", { placeholder: "Symbol", style: "text-transform:uppercase" });
  const qty = h("input", { inputMode: "decimal", placeholder: "Quantity" });
  const cashBox = h("div", null, field("Amount received", amount, ccy));
  const pledgeBox = h("div", { class: "hide grid", style: "grid-template-columns:1fr 1fr;gap:12px" }, field("Instrument", sym), field("Quantity", qty));
  const status = h("div", { class: "small muted mt12" });
  const seg = segmented([{ value: "cash", label: "Cash payment" }, { value: "pledge", label: "Pledge more holdings" }], mode, (v) => { mode = v; cashBox.classList.toggle("hide", v !== "cash"); pledgeBox.classList.toggle("hide", v !== "pledge"); });
  const reason = h("textarea", { placeholder: "Reference (bank transfer or custody confirmation)" });
  const fail = (m) => { status.className = "err mt12"; status.textContent = m; return false; };
  modal({ title: "Record a top-up", width: "560px", body: h("div", null, h("div", { style: "margin-bottom:16px" }, seg), cashBox, pledgeBox, h("div", { class: "input area mt12" }, reason), status),
    actions: [{ label: "Cancel", kind: "ghost" }, { label: "Record", kind: "primary", run: async () => {
      const ref = reason.value.trim();
      if (ref.length < 10) return fail("Add a reference of at least 10 characters.");
      const L = encodeURIComponent(loan.loan_id);
      if (mode === "cash") {
        const v = Number(amount.value.replace(/[^0-9.]/g, ""));
        if (!v) return fail("Enter the amount received.");
        await api.post(`/loans/${L}/borrower-payment`, { amount: v, reason: ref });
        toast("Payment recorded", "ok", `${money(v, ccy)} · ${loan.loan_id}`);
      } else {
        const q = Number(qty.value.replace(/[^0-9.]/g, "")), s = sym.value.trim().toUpperCase();
        if (!s || !q) return fail("Enter the instrument and quantity.");
        status.className = "small muted mt12"; status.textContent = "Checking the new collateral…";
        const out = await api.post(`/loans/${L}/transactions`, { kind: "collateral_addition", params: { add: [{ symbol: s, quantity: q }] }, reason: ref });
        const jid = out.job?.job_id; if (jid) await api.job(jid);
        const lv = await api.get(`/loans/${L}`);
        const tx = (lv.transactions || []).find((x) => x.tx_id === out.tx_id) || {};
        if (tx.status !== "authorized") return fail(`Not accepted: ${tx.reason || tx.status || "the check did not authorise it"}`);
        await api.post(`/loans/${L}/transactions/${encodeURIComponent(out.tx_id)}/execute`, { reason: ref });
        toast("Collateral added", "ok", `${int(q)} ${s} · ${loan.loan_id}`);
      }
      refresh();
    } }] });
}
