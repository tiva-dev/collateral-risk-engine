import { h, icon, money, price, pct, int, ccyOf, toast, chip, stagger, emptyState, timeFmt, dateFmt, ago, initials, reasonModal, segmented, sk } from "../ui.js";
import { api } from "../api.js";
import { withData } from "../main.js";
import { pageHead, panelHead, stat, loanRow, recKind, isRecovery, planOrders, levels, setPeople, personName } from "./common.js";

const state = { tab: "open", sel: null };
const approverName = (a) => (a.person ? personName(a.person) : personName(a.actor || a.key_id));

export async function mount(root, [recId], ctx) {
  const w = await withData(root, ctx, ["/recommendations", "/loans", "/members"], (r, l, m) => {
    setPeople(m?.members);
    return render(r.recommendations || [], l.loans || [], recId, ctx, () => w && w.refresh());
  }, { layout: "side", poll: 15000, optional: ["/members"] });
}

function render(recs, loans, recId, ctx, refresh) {
  const byLoan = Object.fromEntries(loans.map((l) => [l.loan_id, loanRow(l)]));
  const open = recs.filter((r) => r.status === "open");
  const today = new Date().toISOString().slice(0, 10);
  const decidedToday = recs.filter((r) => r.status !== "open" && (r.decided_at || "").slice(0, 10) === today);
  const lists = { open, decided: recs.filter((r) => r.status !== "open"), all: recs };
  if (recId && !recs.some((r) => r.rec_id === recId)) recId = null;
  const kept = state.sel && recs.some((r) => r.rec_id === state.sel) ? state.sel : null;
  let sel = recId || kept || lists[state.tab][0]?.rec_id || null;
  state.sel = sel;
  const sales = open.filter((r) => isRecovery(r.kind)).length;
  const listEl = h("div", { class: "cardlist" });
  const detail = h("div", { class: "col" });
  const tabs = segmented([{ value: "open", label: `Open · ${open.length}` }, { value: "decided", label: `Decided · ${lists.decided.length}` }, { value: "all", label: "All" }], state.tab, (v) => { state.tab = v; drawList(); });
  const el = h("div", null, pageHead("Margin calls", [`${open.length} open`, `${sales} sale advisor${sales === 1 ? "y" : "ies"}`, `${decidedToday.length} decided today`, "advisory · your systems execute"], [tabs]),
    h("div", { class: "grid g-side" }, listEl, detail));

  function drawList() {
    const rows = lists[state.tab];
    listEl.replaceChildren(...(rows.length ? rows.map((r) => {
      const l = byLoan[r.loan_id] || { borrower: r.loan_id, market: "", ccy: "NGN" }, k = recKind(r.kind);
      const card = h("div", { class: `callcard ${r.rec_id === sel ? "on" : ""}`, tabindex: 0, onclick: () => select(r.rec_id) },
        h("div", { class: "top" }, h("div", null, h("div", null, l.borrower), h("div", { class: "xs mt8" }, `${r.loan_id} · ${l.market}`)), r.status === "open" ? chip(k.tone, k.label) : chip("neutral", r.status)),
        h("div", { class: "bot" }, l.ltv != null ? h("span", { class: "mono" }, h("span", { class: `c-${k.tone === "ok" ? "ok" : k.tone}` }, pct(l.ltv)), h("span", { class: "xs" }, `  call ${pct(l.call)}`)) : h("span"),
          h("span", { class: "small muted" }, r.status === "open" ? `${timeFmt(r.created_at)} · ${r.approvals.length} of ${r.approvals_required} approvals` : `${r.status} ${ago(r.decided_at || r.created_at)}`)));
      return card;
    }) : [h("div", { class: "panel" }, emptyState("check", state.tab === "open" ? "No open margin calls" : "Nothing here yet", state.tab === "open" ? "When a loan needs a call or a sale, the advisory appears here with its orders and approvals." : ""))]));
    stagger(listEl);
  }
  function select(id) {
    if (id === sel) return;
    sel = id; state.sel = id; history.replaceState(null, "", `#/calls/${encodeURIComponent(id)}`);
    listEl.querySelectorAll(".callcard").forEach((c, i) => c.classList.toggle("on", lists[state.tab][i]?.rec_id === id));
    drawSel(true);
  }
  function drawSel(animate) {
    const r = recs.find((x) => x.rec_id === sel);
    detail.replaceChildren();
    if (!r) detail.append(h("div", { class: "panel" }, emptyState("shield", "Every loan is within its limits", "Nothing to decide right now.")));
    else drawDetail(r, byLoan[r.loan_id], detail, ctx, refresh);
    if (animate) { detail.classList.remove("swap"); void detail.offsetWidth; detail.classList.add("swap"); }
  }
  drawList();
  drawSel(false);
  return el;
}

function drawDetail(r, l, detail, ctx, refresh) {
  l = l || { borrower: r.loan_id, market: "", ccy: "NGN" };
  const k = recKind(r.kind), ccy = l.ccy || ccyOf(l.market), body = r.body || {}, plan = body.plan;
  const recovery = isRecovery(r.kind);
  const tilesEl = h("div", { class: "stats", style: "padding:20px;border:1px solid var(--hair);border-radius:var(--r-md);background:rgba(0,0,0,.18)" }, sk("line"), sk("line"), sk("line"), sk("line"));
  const main = h("div", { class: "panel" }, panelHead(k.title, r.status === "open" ? chip(k.tone, k.label) : chip("neutral", r.status)),
    h("div", { style: "font:400 26px/1.2 var(--sans);letter-spacing:-.015em" }, `${l.borrower} · ${r.loan_id}`),
    h("div", { class: "meta mt12" }, [`Issued ${timeFmt(r.created_at)} ${dateFmt(r.created_at)}`, body.summary].filter(Boolean).flatMap((m, i) => (i ? [h("span", { class: "sep" }, "·"), m] : [m]))),
    h("div", { class: "mt20" }, tilesEl));

  // loan figures for the tiles
  api.get(`/loans/${encodeURIComponent(r.loan_id)}`).then((loan) => {
    const mon = loan.latest_monitoring || {}, lv = levels(mon) || {};
    if (recovery && plan) {
      const sold = plan.market_value_sold || plan.expected_net_proceeds_central_path || 0, value = mon.collateral_value || l.value || 0;
      const after = plan.expected_obligation_after, left = value - sold;
      const exhausted = left <= value * 0.01;
      const ltvAfter = after != null && !exhausted ? after / left : null;
      const settle = Math.max(0, ...Object.values(plan.execution_parameters || {}).map((p) => p.settlement_sessions || 0));
      tilesEl.replaceChildren(stat("Sell", money(sold, ccy, { compact: true }), value ? `${pct(sold / value, 0)} of collateral` : ""), exhausted ? stat("LTV after sale", "No collateral left", "all holdings sold") : stat("LTV after sale", pct(ltvAfter), "back below the notice level"),
        stat(exhausted && after > 0 ? "Shortfall" : "Debt after sale", h("span", { class: exhausted && after > 0 ? "c-sale" : "" }, money(after, ccy, { compact: true })), exhausted && after > 0 ? "proceeds don't cover the debt" : `from ${money(mon.debt ?? loan.debt, ccy, { compact: true })}`), stat("Settles", settle ? `T+${settle}` : "Same day", l.market));
    } else {
      const toRestore = mon.restoration_level != null && mon.debt != null ? Math.max(0, mon.debt - mon.restoration_level) : null;
      tilesEl.replaceChildren(stat("LTV now", pct(lv.now)), stat("Call level", pct(lv.call)), stat("To restore", money(toRestore, ccy, { compact: true }), "top-up or repayment"), stat("Safe to wait", mon.safe_waiting_sessions != null ? `${mon.safe_waiting_sessions} sessions` : "—"));
    }
    tilesEl.classList.add("swap");
  }).catch(() => tilesEl.replaceChildren(h("div", { class: "muted small" }, "Loan figures unavailable.")));

  if (recovery) {
    const orders = planOrders(plan);
    main.append(orders.length ? h("table", { class: "table mt20" }, h("thead", null, h("tr", null, ...["Orders to place", "Side", "Quantity", "Limit / bid", "Est. proceeds", "Time to fill"].map((t, i) => h("th", { class: i > 1 ? "r" : "" }, t)))),
      h("tbody", null, orders.map((o) => h("tr", null, h("td", null, o.sym), h("td", { class: "c-sale" }, "Sell"), h("td", { class: "r mono" }, int(o.qty)), h("td", { class: "r mono" }, price(o.price, ccy)),
        h("td", { class: "r mono" }, money(o.proceeds, ccy)), h("td", { class: "r mono c-ok" }, o.sessions != null ? `≈ ${o.sessions.toFixed(1)} sessions` : "—")))))
      : h("div", { class: "banner mt20" }, icon("clock", 18), body.plan_status === "pending" ? "The sale plan is being computed; approval opens when it's ready." : "No order is needed on the current plan."),
    orders.length ? h("div", { class: "row small muted mt16", style: "gap:8px" }, icon("info", 15), "The least collateral that brings the loan back to safety, easiest-to-sell holdings first.") : null);
  }

  // approvals
  const need = r.approvals_required, got = r.approvals || [];
  const people = [...got.map((a) => ({ name: approverName(a), done: true, at: a.at })), ...Array.from({ length: Math.max(0, need - got.length) }, (_, i) => ({ name: i === 0 && r.status === "open" ? "Next approver" : "Approver", done: false }))];
  const approve = h("button", { class: `btn ${recovery ? "danger" : "primary"}`, style: "flex:1", disabled: r.status !== "open" || (recovery && body.plan_status !== "ready") },
    h("span", null, recovery ? (need - got.length <= 1 ? "Approve & release orders" : "Approve sale") : r.kind === "issue_formal_call" ? "Approve & issue call" : "Approve"));
  const reject = h("button", { class: "btn ghost", disabled: r.status !== "open" }, h("span", null, "Reject"));
  approve.addEventListener("click", () => reasonModal({
    title: recovery ? "Approve this sale?" : `Approve: ${k.title.toLowerCase()}?`,
    lead: recovery ? (need - got.length <= 1 ? "This is the final approval. The orders are released to your systems for execution." : `Your approval is recorded; ${need - got.length - 1} more needed before orders are released.`) : "Your approval is recorded with your reason.",
    confirm: recovery ? "Approve" : "Approve", kind: recovery ? "danger" : "primary",
    run: async (reason) => {
      const out = await api.post(`/recommendations/${encodeURIComponent(r.rec_id)}/decision`, { approve: true, reason });
      toast(out.status === "open" ? `Approved · ${out.approvals} of ${out.approvals_required}` : recovery ? "Orders released" : "Approved", recovery && out.status !== "open" ? "call" : "ok", out.status === "open" ? "Waiting for the next approver." : `${l.borrower} · ${r.loan_id}`);
      ctx.refreshBadges(); await refresh();
    } }));
  reject.addEventListener("click", () => reasonModal({ title: "Reject this recommendation?", lead: "The loan stays monitored; a new advisory is raised if the position worsens.", confirm: "Reject", kind: "primary",
    run: async (reason) => { await api.post(`/recommendations/${encodeURIComponent(r.rec_id)}/decision`, { approve: false, reason }); toast("Rejected", "notice", r.loan_id); ctx.refreshBadges(); await refresh(); } }));
  const approvals = h("div", { class: "panel" }, panelHead(`Approval · ${got.length} of ${need} ${need === 1 ? "required" : "required"}`),
    h("div", null, people.map((p) => h("div", { class: "person row between" }, h("div", { class: "row" }, h("div", { class: "avatar", style: "width:36px;height:36px" }, p.done ? initials(p.name) : "?"), h("div", null, h("div", null, p.name), h("div", { class: "xs mt8" }, p.done ? `approved ${timeFmt(p.at)}` : "four-eyes: a different person"))),
      p.done ? chip("ok", "Approved") : chip("notice", "Waiting")))),
    h("div", { class: "row mt20" }, reject, approve));

  // progress
  const steps = recovery ? [
    ["Advisory delivered", true, timeFmt(r.created_at)],
    ...Array.from({ length: need }, (_, i) => [`${["First", "Second", "Third"][i] || "An"} approval`, got.length > i, got[i] ? timeFmt(got[i].at) : ""]),
    ["Orders released to your systems", ["approved", "executed"].includes(r.status), "webhook · your integration"],
    ["Filled and LTV restored", r.status === "executed", "live prices"],
  ] : [["Recommendation raised", true, timeFmt(r.created_at)], ["Approved", ["approved", "executed"].includes(r.status), r.decided_at ? timeFmt(r.decided_at) : ""], ["Applied to the loan", r.status === "executed", ""]];
  const firstOpen = steps.findIndex((s) => !s[1]);
  const progress = h("div", { class: "panel" }, panelHead("Progress"), h("div", { class: "progress" }, steps.map(([label, done, note], i) =>
    h("div", { class: `p ${done ? "done" : i === firstOpen && r.status === "open" ? "now" : ""}` }, h("span", { class: "c" }, done ? icon("check", 12, 2.4) : null), h("span", { class: done ? "" : "muted" }, label), h("span", { class: "xs" }, note)))),
    r.status === "rejected" ? h("div", { class: "banner notice mt16" }, icon("x", 16), "Rejected. The loan stays monitored.") : null);

  detail.append(main, h("div", { class: "grid g-half" }, approvals, progress));
  stagger(detail);
}
const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : "");
