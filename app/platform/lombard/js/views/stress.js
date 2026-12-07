import { h, icon, int, pct, counter, toast, chip, stagger, emptyState, dateFmt, ago, modal } from "../ui.js";
import { api } from "../api.js";
import { withData, go } from "../main.js";
import { pageHead, panelHead, stat, loanRow, isLive, btn } from "./common.js";

export async function mount(root, params, ctx) {
  const w = await withData(root, ctx, ["/credits", "/loans", "/policies"], (c, l, p) => render(c, l.loans || [], p.policies || [], ctx, () => w && w.refresh()), { layout: "main", poll: 30000 });
}

function render(credits, loans, policies, ctx, refresh) {
  const entries = credits.entries || [];
  const month = entries.filter((e) => Date.now() - Date.parse(e.created_at) < 30 * 864e5);
  const used = month.filter((e) => e.credits < 0).reduce((s, e) => s - e.credits, 0);
  const runs = month.filter((e) => e.credits < 0).length;
  const weeks = used ? (credits.balance / used) * 30 / 7 : null;
  const live = loans.map((l) => ({ raw: l, ...loanRow(l) })).filter((l) => isLive(l.raw)).sort((a, b) => b.stage - a.stage || (b.ltv || 0) - (a.ltv || 0));
  const approved = policies.filter((p) => p.status === "approved");

  const balance = h("div", { class: "panel" }, panelHead("Credit balance", weeks != null ? chip(weeks < 4 ? "notice" : "ok", weeks < 4 ? "Top up soon" : "Healthy") : null),
    h("div", { class: "figure-xl num" }, counter(credits.balance, (v) => int(v)), h("span", { class: "ccy", style: "font-size:20px" }, "credits")),
    h("div", { class: "muted mt12", style: "font-size:14px" }, weeks != null ? `About ${Math.max(1, Math.round(weeks))} weeks at the last 30 days' use.` : "No credits used in the last 30 days."),
    h("div", { class: "divider" }),
    h("div", { class: "stats", style: "grid-template-columns:repeat(3,1fr)" }, stat("Used · 30 days", int(used)), stat("Runs · 30 days", int(runs)), stat("Average per run", runs ? (used / runs).toFixed(1) : "—")),
    h("div", { class: "banner brand mt20" }, icon("info", 18), h("div", null, h("div", null, "How runs are priced"), h("div", { class: "small muted mt8 mono" }, credits.pricing || ""))));

  const schedule = h("div", { class: "panel" }, panelHead("Schedule", h("button", { class: "link", onclick: () => go("#/policies") }, "Change in policies")),
    approved.length ? h("div", { class: "feed" }, approved.map((p) => {
      const st = p.body?.stress_test || {};
      const parts = [st.loans_in_trouble !== false ? "daily for loans on notice or worse" : null, st.rotation_sessions ? `every ${st.rotation_sessions} sessions for every loan` : null].filter(Boolean);
      return h("div", { class: "ev", style: "grid-template-columns:10px 1fr auto" }, h("i", { style: { background: "var(--champ)" } }), h("div", null, h("div", { class: "t" }, p.body?.label || p.policy_id), h("div", { class: "d" }, parts.join(" · ") || "on request only")), h("div", { class: "w" }, `v${p.version}`));
    })) : h("div", { class: "muted small" }, "No approved policies."));

  const runTable = h("div", { class: "panel" }, panelHead("Run on request", h("span", { class: "xs" }, "the full lifecycle simulation · compared with time-to-cash")),
    live.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, h("th", null, "Borrower · Loan"), h("th", null, "Stage"), h("th", { class: "r" }, "LTV now"), h("th", { class: "r" }, "Matures"), h("th", { class: "r" }, ""))),
      h("tbody", null, live.slice(0, 12).map((l) => {
        const b = btn("Run", { size: "s", icon: "flask" });
        b.addEventListener("click", (e) => { e.stopPropagation(); run(l, b); });
        return h("tr", { class: "click", onclick: () => go(`#/loans/${encodeURIComponent(l.id)}`) }, h("td", null, h("div", null, l.borrower), h("div", { class: "sub" }, `${l.id} · ${l.market}`)), h("td", null, chip(l.tone.t, l.tone.label)),
          h("td", { class: "r mono" }, pct(l.ltv)), h("td", { class: "r mono small" }, dateFmt(l.maturity)), h("td", { class: "r" }, b));
      }))) : emptyState("flask", "No active loans", "Stress tests run on booked loans."));

  const ledger = h("div", { class: "panel" }, panelHead("Credit ledger"),
    entries.length ? h("div", { class: "feed" }, entries.slice(0, 12).map((e) => h("div", { class: "ev" }, h("i", { style: { background: e.credits >= 0 ? "var(--ok)" : "var(--champ-dim)" } }),
      h("div", null, h("div", { class: "t" }, e.reason || e.kind), h("div", { class: "d" }, [e.loan_id, e.actor, e.reference].filter(Boolean).join(" · "))),
      h("div", { style: "text-align:right" }, h("div", { class: `mono ${e.credits >= 0 ? "c-ok" : ""}` }, `${e.credits >= 0 ? "+" : ""}${int(e.credits)}`), h("div", { class: "w mt8" }, ago(e.created_at))))))
      : h("div", { class: "muted small" }, "No entries yet."),
    h("div", { class: "xs mt16" }, "Credits are added by your Lombard administrator. A failed run is refunded."));

  function run(l, b) {
    modal({ title: `Stress test ${l.borrower}?`, body: h("p", { class: "muted", style: "margin:0;line-height:1.6" }, "The cost depends on the number of holdings and the remaining term, and is shown when the run starts. It doesn't change the loan."),
      actions: [{ label: "Cancel", kind: "ghost" }, { label: "Run stress test", kind: "primary", run: async () => {
        const r = await api.post(`/loans/${encodeURIComponent(l.id)}/conditional-risk`, {});
        toast(r.status === "queued" ? `Running · ${r.credits} credits` : r.status, "info", `${l.borrower} · ${l.id}`);
        refresh();
        const jid = r.job?.job_id || r.job_id;
        if (jid) api.job(jid).then(() => { toast("Stress test complete", "ok", l.id); if (ctx.alive()) refresh(); }).catch(() => {});
      } }] });
  }

  return h("div", null, pageHead("Stress tests & credits", [`${int(credits.balance)} credits`, `${runs} runs in 30 days`]),
    h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, balance, runTable)), stagger(h("div", { class: "col" }, schedule, ledger))));
}
