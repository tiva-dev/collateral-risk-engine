import { h, icon, int, pct, counter, chip, stagger, emptyState, dateFmt, timeFmt, modal, toggle } from "../ui.js";
import { withData, go } from "../main.js";
import { pageHead, panelHead, loanRow, isLive, btn, runStress, STRESS_WHAT, STRESS_GIVES, STRESS_WHEN, personName } from "./common.js";
import { weeklyUsage, buyCredits } from "./settings.js";

export async function mount(root, params, ctx) {
  const w = await withData(root, ctx, ["/credits", "/loans", "/policies"], (c, l, p) => render(c, l.loans || [], p.policies || [], ctx, () => w && w.refresh()), { layout: "main", poll: 30000 });
}

function render(credits, loans, policies, ctx, refresh) {
  const entries = credits.entries || [];
  const month = entries.filter((e) => e.credits < 0 && Date.now() - Date.parse(e.created_at) < 30 * 864e5);
  const used = month.reduce((s, e) => s - e.credits, 0);
  const weeks = used ? (credits.balance / used) * 30 / 7 : null;
  const rows = loans.map((l) => ({ raw: l, ...loanRow(l) }));
  const byId = Object.fromEntries(rows.map((l) => [l.id, l]));
  const live = rows.filter((l) => isLive(l.raw)).sort((a, b) => b.stage - a.stage || (b.ltv || 0) - (a.ltv || 0));
  const approved = policies.filter((p) => p.status === "approved");
  const wk = weeklyUsage(entries), mx = Math.max(...wk, 1);

  const balance = h("div", { class: "panel" }, panelHead("Credits"),
    h("div", { class: "figure-xl num" }, counter(credits.balance, (v) => int(v)), h("span", { class: "ccy", style: "font-size:20px" }, "credits")),
    h("div", { class: "muted mt12", style: "font-size:14px" }, weeks != null ? `About ${Math.max(1, Math.round(weeks))} weeks at this month's pace (≈ ${int(used / 4.3)} a week).` : "No credits used in the last 30 days."),
    h("div", { class: "bars mt20", style: "height:64px" }, wk.map((v, i) => h("i", { class: i === wk.length - 1 ? "now" : "", title: `${int(v)} credits`, style: { height: `${Math.max(4, (v / mx) * 100)}%`, animationDelay: `${i * 30}ms` } }))),
    h("div", { class: "row between xs mt8" }, h("span", null, "12 weeks ago"), h("span", null, "this week")),
    h("div", { class: "divider" }),
    h("div", { class: "small muted", style: "line-height:1.6" }, "Each run's cost is shown before you confirm it. A failed run is refunded."));

  const sched = h("div", { class: "panel" }, panelHead("Schedules", h("button", { class: "link", onclick: () => go("#/policies") }, "Change in policies")),
    approved.length ? h("div", null, approved.flatMap((p) => {
      const s = p.body?.stress_test || {};
      const head = approved.length > 1 ? h("div", { class: "overline", style: "margin:14px 0 4px;color:var(--t3)" }, p.body?.label || p.policy_id) : null;
      return [head,
        h("div", { class: "prow" }, h("div", { class: "row", style: "gap:14px" }, lockedToggle(s.loans_in_trouble !== false), h("div", null, h("div", null, "Loans on notice or worse"), h("div", { class: "small faint mt8" }, "Every loan from the advance notice onwards"))), h("span", { class: "mono small muted" }, "Daily")),
        h("div", { class: "prow" }, h("div", { class: "row", style: "gap:14px" }, lockedToggle(!!s.rotation_sessions), h("div", null, h("div", null, "Whole book"), h("div", { class: "small faint mt8" }, "Every active loan, in rotation"))), h("span", { class: "mono small muted" }, s.rotation_sessions ? `Every ${s.rotation_sessions} sessions` : "Off"))];
    })) : h("div", { class: "small muted" }, "No approved policy yet."),
    h("div", { class: "row small muted mt16", style: "gap:10px;align-items:flex-start" }, icon("shield", 16),
      "If a test finds more risk than day-to-day monitoring, new money to that borrower is held to the safer amount and you're told why. No margin call is made on the difference alone; repeated differences ask for a human review."));

  const explainer = h("div", { class: "panel" }, panelHead("What a stress test tells you"),
    h("p", { style: "margin:0;line-height:1.65;font-size:14px" }, STRESS_WHAT),
    h("ul", { class: "bullets mt16" }, STRESS_GIVES.map((t) => h("li", null, t))),
    h("div", { class: "xs mt16", style: "line-height:1.6" }, `When to run one: ${STRESS_WHEN}`));

  const runs = entries.filter((e) => e.credits < 0).slice(0, 12);
  const result = (e) => {
    const l = byId[e.loan_id];
    if (!l || !l.raw.summary?.stress_as_of) return h("span", { class: "faint" }, "—");
    return l.raw.summary.stress_disagreement ? chip("notice", "Found more risk") : chip("ok", "Agrees with monitoring");
  };
  const recent = h("div", { class: "panel" }, panelHead("Recent runs", h("span", { class: "xs" }, `used in the last 30 days: ${int(used)}`)),
    runs.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["When", "Scope", "Loan", "Credits", "Result"].map((t, i) => h("th", { class: i === 3 ? "r" : "" }, t)))),
      h("tbody", null, runs.map((e) => h("tr", { class: e.loan_id ? "click" : "", onclick: () => e.loan_id && go(`#/loans/${encodeURIComponent(e.loan_id)}`) },
        h("td", { class: "mono small" }, new Date(e.created_at).toDateString() === new Date().toDateString() ? `Today ${timeFmt(e.created_at)}` : `${dateFmt(e.created_at)} ${timeFmt(e.created_at)}`),
        h("td", { class: "small" }, /request/.test(e.reason || "") ? `On request${e.actor ? ` · ${personName(e.actor)}` : ""}` : /schedul|trouble|rotation/.test(e.reason || "") ? "Scheduled" : (e.reason || "").replace(/^stress test \(?|\)$/g, "")),
        h("td", { class: "small" }, e.loan_id ? `${byId[e.loan_id]?.borrower || ""} · ${e.loan_id}` : "—"),
        h("td", { class: "r mono" }, int(-e.credits)), h("td", null, result(e))))))
      : emptyState("flask", "No runs yet", "Run a stress test on any active loan, or let your policy schedule them."));

  return h("div", null, pageHead("Stress tests", ["The full simulation of a loan to maturity", "a paid add-on that checks the live figures"],
    [btn("Add credits", { onclick: buyCredits }), btn("Run a test now", { kind: "primary", disabled: !live.length, onclick: () => pick(live, ctx, refresh) })]),
  h("div", { class: "grid", style: "grid-template-columns:minmax(0,0.85fr) minmax(0,1.4fr)" }, stagger(h("div", { class: "col" }, balance)), stagger(h("div", { class: "col" }, sched, explainer))),
  h("div", { class: "mt24" }, recent));
}

const lockedToggle = (on) => { const t = toggle(on); t.disabled = true; t.style.pointerEvents = "none"; t.title = "Set in your lending policy"; return t; };
function pick(live, ctx, refresh) {
  const m = modal({ title: "Run a stress test", width: "600px", body: h("div", null, h("p", { class: "muted small", style: "margin:0 0 14px" }, "Choose a loan. You'll see the cost before it runs."),
    h("div", { class: "cardlist", style: "max-height:50vh;overflow:auto" }, live.slice(0, 30).map((l) => h("div", { class: "callcard", onclick: () => { m.close(); runStress(l.id, l.borrower, () => ctx.alive() && refresh()); } },
      h("div", { class: "top" }, h("div", null, h("div", null, l.borrower), h("div", { class: "xs mt8" }, `${l.id} · ${l.market} · LTV ${pct(l.ltv)}`)), chip(l.tone.t, l.tone.label)))))),
  actions: [{ label: "Cancel", kind: "ghost" }] });
}
