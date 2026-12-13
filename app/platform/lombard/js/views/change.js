// "What if I trade or convert?" (9 Dec 2026): test a change to a loan's collateral before it
// happens. Lombard re-checks the loan with the new holdings; an unsafe change is declined, and a
// custodian or broker that checks with Lombard before moving pledged units is told to block it.
import { h, money, pct, int, odds, toast, chip, field, modal, segmented, ago, ccyOf } from "../ui.js";
import { api, session } from "../api.js";
import { panelHead, btn, busy } from "./common.js";

const COLLATERAL_KINDS = ["portfolio_trade", "substitution", "collateral_addition", "collateral_withdrawal", "transfer"];
const STATUS = {
  assessing: ["brand", "Checking"], authorized: ["ok", "Allowed"], declined: ["sale", "Declined"],
  executed: ["ok plain", "Applied"], stale: ["notice", "Out of date"], failed: ["sale plain", "Couldn't check"],
};
const qty = (q) => (q == null ? "—" : Math.abs(q) >= 100 ? int(q) : Number(q).toLocaleString("en-US", { maximumFractionDigits: 6 }));

export function describe(tx) {
  const p = tx.params || {};
  const list = (xs) => (xs || []).map((x) => `${qty(x.quantity)} ${x.symbol}`).join(", ");
  if (p.convert) {
    const got = (p.buy || [])[0];
    return `Convert ${qty(p.convert.quantity)} ${p.convert.from} into ${got ? `${qty(got.quantity)} ` : ""}${p.convert.to}`;
  }
  switch (tx.kind) {
    case "portfolio_trade": return [p.sell?.length ? `Sell ${list(p.sell)}` : null, p.buy?.length ? `buy ${list(p.buy)}` : null].filter(Boolean).join(", ") + (p.sell?.length && !p.buy?.length ? " for cash" : "");
    case "substitution": return `Swap ${list(p.remove)} for ${list(p.add)}`;
    case "collateral_addition": return `Add ${list(p.add)}`;
    case "collateral_withdrawal": return `Withdraw ${list(p.remove)}`;
    case "transfer": return `Move ${list(p.remove)} to ${p.to_portfolio_id}`;
    default: return tx.kind;
  }
}

// The panel on the loan screen: recent changes and their results, and "Test a change".
export function changePanel(loan, ctx, refresh, symbolsFor) {
  const ccy = ccyOf(loan.market);
  const mon = loan.latest_monitoring || {};
  const ltvNow = mon.collateral_value ? (loan.debt ?? mon.debt) / mon.collateral_value : null;
  const live = ["active"].includes(loan.state);
  const txs = (loan.transactions || []).filter((t) => COLLATERAL_KINDS.includes(t.kind))
    .sort((a, b) => String(b.requested_at).localeCompare(String(a.requested_at))).slice(0, 5);
  const sandbox = session.current()?.who?.tenant_kind === "sandbox";
  const testBtn = btn("Test a change", { icon: "plus", size: "s", disabled: !live, title: live ? "" : "Only a live loan's collateral can change",
    onclick: () => openForm(loan, ccy, symbolsFor, refresh) });
  const row = (t) => {
    const a = t.assessment || {};
    const [tn, label] = STATUS[t.status] || ["plain", t.status];
    const co = a.call_outlook_after || {};
    const figures = a.ltv_after != null ? h("div", { class: "row small mt8", style: "gap:18px;flex-wrap:wrap" },
      h("span", null, "LTV ", h("span", { class: "mono" }, `${pct(ltvNow, 1)} → ${pct(a.ltv_after, 1)}`)),
      co.fall_to_call != null ? h("span", null, "Fall to a margin call ", h("span", { class: "mono" }, pct(co.fall_to_call, 0))) : null,
      co.p_call_during_term != null ? h("span", null, "Chance of a call this term ", h("span", { class: "mono" }, odds(co.p_call_during_term))) : null,
      a.capacity_after != null ? h("span", null, "Most it could lend after ", h("span", { class: "mono" }, money(a.capacity_after, ccy, { compact: true }))) : null) : null;
    const apply = t.status === "authorized" && sandbox ? btn("Apply (sandbox)", { size: "s", kind: "primary", onclick: (e) => busy(e.currentTarget, async () => {
      try { await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/transactions/${encodeURIComponent(t.tx_id)}/execute`, { reason: `apply the change Lombard allowed: ${describe(t)}`.slice(0, 300) });
        toast("Change applied", "ok", describe(t)); await refresh(); }
      catch (e2) { toast("Couldn't apply the change", "sale", e2.message); await refresh(); }
    }) }) : null;
    const note = t.status === "authorized" && !sandbox ? "Allowed for today's session while the loan stays as it is. Your custodian or broker can go ahead; when it checks with Lombard, this change passes."
      : t.status === "declined" ? sentence(a.reason || "") : t.status === "failed" ? (a.error || "") : t.status === "stale" ? "The loan changed after this check. Test the change again." : "";
    return h("div", { class: "ev", style: "grid-template-columns:1fr auto;padding:14px 0" },
      h("div", null, h("div", { class: "t" }, describe(t)), figures, note ? h("div", { class: "d mt8", style: "font-family:var(--sans);font-size:12.5px;line-height:1.5" }, note) : null),
      h("div", { class: "col", style: "align-items:flex-end;gap:8px" }, chip(tn, label), h("span", { class: "xs" }, t.assessed_at ? ago(t.assessed_at) : t.requested_at ? ago(t.requested_at) : ""), apply));
  };
  return h("div", { class: "panel" }, panelHead("Change the collateral", testBtn),
    h("p", { class: "small muted", style: "margin:0 0 6px;line-height:1.6" },
      "Test a sale, a conversion (ETH into USDT, one share into another), a top-up or a withdrawal before it happens. Lombard re-checks the loan with the new holdings and declines a change that would make it unsafe; a custodian or broker that checks with Lombard first is told to block it."),
    txs.length ? h("div", { class: "feed" }, txs.map(row)) : h("div", { class: "small faint mt12" }, "No changes tested yet."));
}

function sentence(s) { s = String(s).replace(/_/g, " "); return s ? s.charAt(0).toUpperCase() + s.slice(1) + (/[.!?]$/.test(s) ? "" : ".") : ""; }

async function openForm(loan, ccy, symbolsFor, refresh) {
  const pf = await api.get(`/portfolios/${encodeURIComponent(loan.portfolio_id)}`).catch(() => null);
  const held = (pf?.holdings || []).map((x) => ({ symbol: x.symbol, quantity: Number(x.quantity) }));
  const by = pf?.valuation?.by_instrument || {};
  const unit = (s) => (by[s] != null && held.find((x) => x.symbol === s)?.quantity ? by[s] / held.find((x) => x.symbol === s).quantity : null);
  const eligible = await symbolsFor(loan.market);
  let kind = "convert";
  const heldSel = () => h("select", null, held.map((x) => h("option", { value: x.symbol }, `${x.symbol} · ${qty(x.quantity)} pledged`)));
  const dlId = `chg-syms-${Math.random().toString(16).slice(2, 8)}`;
  const anySym = () => h("input", { list: dlId, placeholder: "e.g. USDT", autocomplete: "off", style: "text-transform:uppercase" });
  const f = { from: heldSel(), to: anySym(), qty: h("input", { type: "number", min: "0", step: "any" }), reason: h("textarea", { rows: 2, placeholder: "Why, in a sentence (kept with the record)" }) };
  const allBtn = h("button", { class: "btn s ghost", type: "button", onclick: () => { const x = held.find((y) => y.symbol === f.from.value); if (x) { f.qty.value = x.quantity; est(); } } }, h("span", null, "All"));
  const estimate = h("div", { class: "small muted mt8" });
  function est() {
    const s = f.from.value, q = Number(f.qty.value), u = unit(s);
    if (kind === "add") { estimate.textContent = ""; return; }
    estimate.textContent = u && q > 0 ? `About ${money(q * u, ccy)} at the latest price${kind === "convert" && f.to.value ? `, converted into ${f.to.value.toUpperCase()}` : kind === "sell" ? ", kept as cash in the pledged account" : ""}.` : "";
  }
  [f.from, f.qty, f.to].forEach((x) => x.addEventListener("input", est));
  const body = h("div");
  const err = h("div", { class: "banner sale hide mt16" });
  function draw() {
    const qtyField = field("Quantity", f.qty, null, null);
    qtyField.querySelector(".input").append(allBtn);
    allBtn.classList.toggle("hide", kind === "add");
    body.replaceChildren(
      kind === "convert" ? h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:14px" }, field("Convert", f.from), field("Into", f.to)) : null,
      kind === "sell" ? field("Sell", f.from, null, "The proceeds stay in the pledged account as cash") : null,
      kind === "withdraw" ? field("Withdraw", f.from, null, "Leaves the pledged account") : null,
      kind === "add" ? field("Add", f.to, null, "Must be eligible in this loan's market") : null,
      h("div", { class: "mt12" }, qtyField), estimate,
      h("div", { class: "mt12" }, field("Reason", f.reason)));
    if (kind === "add") f.to.placeholder = "Instrument"; else f.to.placeholder = "e.g. USDT";
    est();
  }
  const seg = segmented([{ value: "convert", label: "Convert" }, { value: "sell", label: "Sell for cash" }, { value: "add", label: "Add" }, { value: "withdraw", label: "Withdraw" }], kind, (v) => { kind = v; draw(); });
  draw();
  modal({ title: "Test a change to the collateral", width: "560px",
    body: h("div", null, h("p", { class: "muted", style: "margin:0 0 16px;line-height:1.6" }, `Lombard checks ${loan.borrower_ref || loan.loan_id}'s loan with the collateral as it would be after the change. Nothing moves until the change is allowed and applied.`),
      seg, h("div", { class: "mt16" }, body), h("datalist", { id: dlId }, eligible.map((s) => h("option", { value: s }))), err),
    actions: [{ label: "Cancel", kind: "ghost" }, { label: "Check the change", kind: "primary", run: async () => {
      err.classList.add("hide");
      const fail = (m) => { err.textContent = m; err.classList.remove("hide"); return false; };
      const q = Number(f.qty.value), from = f.from.value, to = (f.to.value || "").trim().toUpperCase();
      if (!(q > 0)) return fail("Enter a quantity above zero.");
      const have = held.find((x) => x.symbol === from)?.quantity || 0;
      if (kind !== "add" && q > have + 1e-9) return fail(`Only ${qty(have)} ${from} is pledged.`);
      if ((kind === "convert" || kind === "add") && !to) return fail(kind === "add" ? "Name the instrument to add." : "Name the instrument to convert into.");
      if (kind === "convert" && to === from) return fail("Choose a different instrument to convert into.");
      if ((kind === "convert" || kind === "add") && eligible.length && !eligible.includes(to)) return fail(`${to} is not eligible collateral in this loan's market.`);
      const reason = (f.reason.value || "").trim() || {
        convert: `borrower asked to convert ${qty(q)} ${from} into ${to}`, sell: `borrower asked to sell ${qty(q)} ${from} for cash`,
        add: `borrower offered to add ${qty(q)} ${to}`, withdraw: `borrower asked to withdraw ${qty(q)} ${from}` }[kind];
      if (reason.length < 10) return fail("Give a reason of at least 10 characters.");
      const req = kind === "convert" ? { kind: "portfolio_trade", params: { convert: { from, to, quantity: q } } }
        : kind === "sell" ? { kind: "portfolio_trade", params: { sell: [{ symbol: from, quantity: q }] } }
        : kind === "add" ? { kind: "collateral_addition", params: { add: [{ symbol: to, quantity: q }] } }
        : { kind: "collateral_withdrawal", params: { remove: [{ symbol: from, quantity: q }] } };
      try {
        const out = await api.post(`/loans/${encodeURIComponent(loan.loan_id)}/transactions`, { ...req, reason });
        toast("Checking the change", "ok", "The result appears on the loan in a few seconds.");
        waitFor(loan.loan_id, out.tx_id, refresh);
      } catch (e) { return fail(e.message); }
    } }] });
}

async function waitFor(loanId, txId, refresh) {
  for (let i = 0; i < 40; i++) {
    await new Promise((r) => setTimeout(r, i < 5 ? 1500 : 3000));
    try {
      const l = await api.get(`/loans/${encodeURIComponent(loanId)}`);
      const t = (l.transactions || []).find((x) => x.tx_id === txId);
      if (t && t.status !== "assessing") {
        toast(t.status === "authorized" ? "Change allowed" : t.status === "declined" ? "Change declined" : "Check finished", t.status === "authorized" ? "ok" : "sale", describe(t));
        await refresh(); return;
      }
    } catch { /* keep waiting */ }
  }
  await refresh();
}
