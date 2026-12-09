import { h, icon, chip, stagger, dateFmt, timeFmt, initials, emptyState, int, counter, segmented, modal, field, toast, popMenu, ago } from "../ui.js";
import { api } from "../api.js";
import { withData, go } from "../main.js";
import { panelHead, btn, setPeople, personName } from "./common.js";

const TABS = [["team", "Team & access"], ["audit", "Audit log"], ["credits", "Plan & billing"], ["institution", "Institution"]];
const ACCESS = {
  viewer: ["Viewer", "neutral", "Reads everything and exports the audit log; changes nothing."],
  operator: ["Operator", "info", "Assesses borrowers, books loans, records top-ups, issues margin calls and runs stress tests."],
  approver: ["Approver", "brand", "Everything an operator does, plus approving sales, policy versions and new people."],
};

export async function mount(root, [tab = "team"], ctx) {
  if (!TABS.some(([k]) => k === tab)) tab = "team";
  const paths = { team: ["/whoami", "/members", "/members/invitations"], audit: ["/whoami", "/members", "!/platform/audit?limit=200"],
    credits: ["/whoami", "/credits", "/billing"], institution: ["/whoami", "/scope", "/members"] }[tab];
  const w = await withData(root, ctx, paths, (who, a, b) => shell(tab, who, a, b, () => w && w.refresh()), { layout: "main", optional: paths.slice(1) });
}

function shell(tab, who, a, b, refresh) {
  const isApprover = (who.product_roles || []).includes("approver");
  const tabs = segmented(TABS.map(([value, label]) => ({ value, label })), tab, (v) => go(`#/settings/${v}`));
  const actions = [btn("Single sign-on", { onclick: () => ssoInfo(who) }),
    btn("Invite people", { kind: "primary", disabled: !isApprover, title: isApprover ? "" : "Approvers can invite people", onclick: () => invite(refresh) })];
  const head = h("div", { class: "pagehead" }, h("div", { class: "titles" }, h("h1", null, "Settings"), h("div", { class: "mt8" }, tabs)), h("div", { class: "actions" }, actions));
  let body;
  if (tab === "team") { setPeople(a?.members); body = team(who, a?.members || [], b?.invitations || [], isApprover, refresh); }
  else if (tab === "audit") { setPeople(a?.members); body = audit(b?.records || []); }
  else if (tab === "credits") body = billing(b, a);
  else { setPeople(b?.members); body = institution(who, a, b?.members || []); }
  return h("div", null, head, body);
}

// ---------------------------------------------------------------- team
function team(who, members, invitations, isApprover, refresh) {
  const active = members.filter((m) => m.status === "active");
  const me = who.email;
  const people = h("div", { class: "panel" }, panelHead(`People · ${active.length}`, h("span", { class: "xs" }, "Google sign-in · MFA from your Google account")),
    invitations.length ? h("div", { class: "invites" }, h("div", { class: "overline", style: "margin-bottom:10px;color:var(--notice)" }, `Waiting for a second approver · ${invitations.length}`),
      invitations.map((i) => h("div", { class: "invite" }, h("div", { class: "avatar" }, initials(i.display_name)),
        h("div", { class: "grow" }, h("div", null, i.display_name), h("div", { class: "xs mt8" }, `${i.email} · ${ACCESS[i.access][0]} · invited by ${personName(i.invited_by_person || i.invited_by)} ${ago(i.created_at)}`)),
        isApprover ? h("div", { class: "row", style: "gap:8px" },
          h("button", { class: "btn ghost s", onclick: () => decideInv(i, false, refresh) }, h("span", null, "Cancel")),
          h("button", { class: "btn primary s", onclick: () => decideInv(i, true, refresh) }, h("span", null, "Confirm"))) : null))) : null,
    active.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Person", "Access", "Can approve sales", "Last active", ""].map((t) => h("th", null, t)))),
      h("tbody", null, active.map((m) => h("tr", null,
        h("td", null, h("div", { class: "row" }, h("div", { class: "avatar", style: "width:34px;height:34px" }, initials(m.display_name)),
          h("div", null, h("div", null, m.display_name, m.email === me ? h("span", { class: "xs" }, "  you") : null), h("div", { class: "sub" }, m.email)))),
        h("td", null, h("span", { class: "chip plain neutral" }, ACCESS[m.access]?.[0] || m.access)),
        h("td", null, m.access === "approver" ? chip("brand", "Approver") : h("span", { class: "faint" }, "—")),
        h("td", { class: "mono small faint" }, m.last_signin_at ? (new Date(m.last_signin_at).toDateString() === new Date().toDateString() ? timeFmt(m.last_signin_at) : dateFmt(m.last_signin_at)) : "not yet"),
        h("td", { class: "r" }, isApprover && m.email !== me ? (() => {
          const b = h("button", { class: "iconbtn", style: "width:32px;height:32px", "aria-label": "More" }, icon("more", 16));
          b.addEventListener("click", () => popMenu(b, [{ label: "Change access", icon: "shield", run: () => invite(refresh, m) }, { label: "Remove", icon: "x", run: () => remove(m, refresh) }]));
          return b;
        })() : null)))))
      : emptyState("users", "No members yet", "Invite the people who will use Lombard."));
  const roles = h("div", { class: "panel" }, panelHead("Roles"),
    h("div", { class: "radios" }, Object.values(ACCESS).map(([t, , d]) => h("div", { class: "radio", style: "grid-template-columns:1fr;cursor:default" }, h("div", null, h("div", null, t), h("div", { class: "small faint mt8" }, d))))),
    h("div", { class: "prow mt12" }, h("div", null, h("div", null, "Two people for policy changes"), h("div", { class: "small faint mt8" }, "The author of a version can't approve it")), h("span", { class: "fixedtag" }, icon("lock", 12), "Always on")),
    h("div", { class: "prow" }, h("div", null, h("div", null, "Two people to add someone"), h("div", { class: "small faint mt8" }, "An invitation takes effect when a different approver confirms it")), h("span", { class: "fixedtag" }, icon("lock", 12), "Always on")));
  return h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, people)), stagger(h("div", { class: "col" }, roles)));
}
function invite(refresh, existing) {
  const email = h("input", { type: "email", placeholder: "name@institution.com", value: existing?.email || "", disabled: !!existing });
  const name = h("input", { placeholder: "Full name", value: existing?.display_name || "" });
  let access = existing ? (existing.access === "approver" ? "operator" : "approver") : "operator";
  const desc = h("div", { class: "small muted mt8" }, ACCESS[access][2]);
  const seg = segmented(Object.entries(ACCESS).map(([value, [label]]) => ({ value, label })), access, (v) => { access = v; desc.textContent = ACCESS[v][2]; });
  const err = h("div", { class: "err mt12 hide" });
  modal({ title: existing ? `Change ${existing.display_name}'s access` : "Invite someone", width: "560px",
    body: h("div", { class: "grid", style: "gap:14px" }, field("Work email (Google account)", email), field("Name", name),
      h("div", null, h("div", { class: "overline", style: "margin-bottom:8px;color:var(--t3)" }, "Access"), seg, desc),
      h("div", { class: "banner brand" }, icon("users", 18), "A different approver confirms before this takes effect. The person then signs in with Google."), err),
    actions: [{ label: "Cancel", kind: "ghost" }, { label: existing ? "Request change" : "Send for confirmation", kind: "primary", run: async () => {
      try { await api.post("/members/invitations", { email: email.value.trim(), display_name: name.value.trim(), access }); }
      catch (e) { err.textContent = e.message; err.classList.remove("hide"); return false; }
      toast("Waiting for a second approver", "ok", email.value.trim()); refresh();
    } }] });
}
async function decideInv(i, confirm, refresh) {
  try { await api.post(`/members/invitations/${encodeURIComponent(i.invitation_id)}/decision`, { confirm }); toast(confirm ? `${i.display_name} can now sign in` : "Invitation cancelled", "ok"); refresh(); }
  catch (e) { toast(confirm ? "Not confirmed" : "Not cancelled", "sale", e.message); }
}
function remove(m, refresh) {
  modal({ title: `Remove ${m.display_name}?`, body: h("p", { class: "muted", style: "margin:0;line-height:1.6" }, "Their access ends at once and every open session is signed out. Their past approvals stay in the audit log."),
    actions: [{ label: "Cancel", kind: "ghost" }, { label: "Remove", kind: "danger", run: async () => { await api.del(`/members/${encodeURIComponent(m.email)}`); toast(`${m.display_name} removed`, "ok"); refresh(); } }] });
}
function ssoInfo(who) {
  modal({ title: "Single sign-on", body: h("div", null,
    h("div", { class: "prow" }, h("div", null, h("div", null, "Google Workspace"), h("div", { class: "small faint mt8" }, "People sign in with their work Google account")), chip("ok", "On")),
    h("div", { class: "prow" }, h("div", null, h("div", null, "Multi-factor authentication"), h("div", { class: "small faint mt8" }, "Enforced by your Google Workspace policy")), chip("neutral", "Google")),
    h("div", { class: "prow" }, h("div", null, h("div", null, "Microsoft Entra ID"), h("div", { class: "small faint mt8" }, "Ask your Lombard contact to enable it")), chip("neutral", "Not set up")),
    h("div", { class: "xs mt12" }, `Signed in as ${who.email || who.key_id}`)), actions: [{ label: "Close", kind: "primary" }] });
}

// ---------------------------------------------------------------- audit
const WHAT = {
  product_recommendation_approval: (p) => `Approved ${String(p.kind || "").replace(/_/g, " ")} (${p.approvals} of ${p.required})`,
  product_recommendation_rejected: () => "Rejected a recommendation", product_recommendation_created: (p) => `Lombard advised: ${String(p.kind || "").replace(/_/g, " ")}`,
  product_recommendation_auto_released: () => "Sale orders released automatically under the policy",
  member_added: (p) => `Added ${p.email} as ${p.access}`, member_removed: (p) => `Removed ${p.email}`, member_invited: (p) => `Invited ${p.email} as ${p.access}`,
  member_invitation_confirmed: (p) => `Confirmed the invitation for ${p.email}`, member_invitation_cancelled: (p) => `Cancelled the invitation for ${p.email}`,
  lombard_signin: (p) => `Signed in (${p.email})`, webhook_endpoint_registered: (p) => `Added webhook ${p.url}`, webhook_endpoint_deactivated: () => "Deactivated a webhook",
};
function audit(records) {
  let q = "";
  const list = h("tbody");
  const what = (r) => (WHAT[r.action] ? WHAT[r.action](r.payload || {}) : r.action.replace(/^product_/, "").replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()));
  const obj = (p) => p?.loan_id || p?.policy_id || p?.rec_id || p?.email || "—";
  const who = (a) => (/^system|product-monitor|schedule/.test(a || "") ? "Lombard" : personName(a));
  const paint = () => list.replaceChildren(...records.filter((r) => !q || `${r.action} ${JSON.stringify(r.payload)} ${r.actor}`.toLowerCase().includes(q)).slice(0, 150).map((r) => h("tr", null,
    h("td", { class: "mono small" }, new Date(r.created_at).toDateString() === new Date().toDateString() ? timeFmt(r.created_at) : `${dateFmt(r.created_at)} ${timeFmt(r.created_at)}`),
    h("td", { class: "small" }, who(r.actor)), h("td", { class: "small" }, what(r)), h("td", { class: "mono small faint" }, obj(r.payload)),
    h("td", { class: "r mono small faint" }, r.record_hash ? `${r.record_hash.slice(0, 4)}…${r.record_hash.slice(-4)}` : "—"))));
  const search = h("input", { placeholder: "Filter", "aria-label": "Filter the audit log" });
  search.addEventListener("input", () => { q = search.value.toLowerCase(); paint(); });
  const verify = h("button", { class: "btn s", onclick: async () => {
    verify.classList.add("busy");
    try { const r = await api.get("!/platform/audit/verify"); toast(r.valid ? "Audit chain intact" : "Audit chain broken", r.valid ? "ok" : "sale", r.records != null ? `${int(r.records)} records` : undefined); }
    catch (e) { toast("Couldn't verify", "sale", e.message); }
    verify.classList.remove("busy");
  } }, icon("shield", 14), h("span", null, "Verify chain"));
  const exp = h("button", { class: "btn s", onclick: () => {
    const csv = ["when,who,what,object,hash", ...records.map((r) => [r.created_at, who(r.actor), what(r), obj(r.payload), r.record_hash].map((v) => `"${String(v ?? "").replace(/"/g, '""')}"`).join(","))].join("\n");
    const a = h("a", { href: URL.createObjectURL(new Blob([csv], { type: "text/csv" })), download: `lombard-audit-${new Date().toISOString().slice(0, 10)}.csv` }); document.body.append(a); a.click(); a.remove();
  } }, icon("download", 14), h("span", null, "Export"));
  paint();
  return h("div", { class: "panel swap" }, panelHead("Audit log · every action, hash-chained", h("div", { class: "row", style: "gap:8px" }, h("div", { class: "input", style: "height:36px;width:220px" }, icon("search", 14), search), verify, exp)),
    records.length ? h("div", { class: "scroll-x" }, h("table", { class: "table" }, h("thead", null, h("tr", null, ...["When", "Who", "What", "Object", "Hash"].map((t, i) => h("th", { class: i === 4 ? "r" : "" }, t)))), list))
      : emptyState("doc", "Nothing recorded yet", ""));
}

// ---------------------------------------------------------------- credits
export function weeklyUsage(entries, weeks = 12) {
  const out = Array(weeks).fill(0), now = Date.now();
  for (const e of entries) if (e.credits < 0) { const w = Math.floor((now - Date.parse(e.created_at)) / (7 * 864e5)); if (w >= 0 && w < weeks) out[weeks - 1 - w] += -e.credits; }
  return out;
}
export function buyCredits() {
  modal({ title: "Add credits", body: h("p", { class: "muted", style: "margin:0;line-height:1.6" }, "Credits are added to your balance when you buy a pack from Lombard. Tell your Lombard account manager how many you need; they appear here as soon as they're added, with the invoice reference."),
    actions: [{ label: "Close", kind: "primary" }] });
}
// ---------------------------------------------------------------- plan & billing
const usd = (v) => (v == null ? "—" : `$${Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
const rate = (v) => `${(v * 100).toFixed(v < 0.01 ? 2 : 1).replace(/\.0$/, "")}%`;

function changePlan() {
  modal({ title: "Change plan", body: h("p", { class: "muted", style: "margin:0;line-height:1.6" }, "Plans are set by Tiva Finance. Tell your Lombard account manager which plan and billing cycle you want; the change appears here with its start date, and this month's statement follows it."),
    actions: [{ label: "Close", kind: "primary" }] });
}

function planCard(bv) {
  const sub = bv.subscription;
  const row = (a, b) => h("div", { class: "prow" }, h("span", { class: "muted" }, a), h("span", null, b));
  if (!sub) return h("div", { class: "panel" }, panelHead("Plan"), h("div", { class: "muted", style: "font-size:14px;line-height:1.6" }, "No plan yet: credits are prepaid and nothing is invoiced. Ask your Lombard account manager to start the Newcomer evaluation or a plan."),
    h("div", { class: "mt16" }, btn("Choose a plan", { size: "s", onclick: changePlan })));
  const t = sub.terms;
  const left = sub.ends_on ? Math.ceil((Date.parse(sub.ends_on) - Date.now()) / 864e5) : null;
  return h("div", { class: "panel" }, panelHead("Plan", btn("Change plan", { size: "s", onclick: changePlan })),
    h("div", { class: "row", style: "gap:10px;align-items:baseline" }, h("div", { class: "figure-m" }, t.name), chip("info", sub.billing_cycle === "annual" ? "Billed annually" : "Billed monthly")),
    left != null ? h("div", { class: `small mt8 ${left <= 14 ? "c-notice" : "muted"}` }, left > 0 ? `Evaluation ends ${dateFmt(sub.ends_on)} (${left} day${left === 1 ? "" : "s"} left). New assessments then pause until a plan is chosen; your loans stay monitored.` : `Evaluation ended ${dateFmt(sub.ends_on)}: choose a plan to make new assessments.`) : null,
    h("div", { class: "mt16" },
      row("Commitment", t.fixed ? `${usd(t.monthly_commitment)} a month, fixed` : sub.billing_cycle === "annual" ? `${usd(t.annual_commitment)} a year, upfront` : `${usd(t.monthly_commitment)} a month`),
      row("Origination", t.fixed ? "Included" : `${rate(t.origination_rate)} per loan, capped at ${usd(t.origination_cap_usd)}`),
      row("Monitoring", t.fixed ? "Included" : `${rate(t.monitoring_rate)} a year on the outstanding book`),
      row("Scheduled recalculation", `Every ${t.interval_minutes} minute${t.interval_minutes === 1 ? "" : "s"}`),
      row("Credits included", `${t.included_credits} a month, then ${usd(bv.credit_costs.price_usd_beyond_allowance)} each`),
      row("Markets", t.markets)));
}

function statementPanel(bv) {
  const st = bv.statement || {};
  if (!st.plan) return null;
  const u = st.usage;
  const line = (a, sub, v) => h("div", { class: "prow" }, h("div", null, h("div", null, a), sub ? h("div", { class: "xs mt8" }, sub) : null), h("span", { class: "mono" }, v));
  const month = new Date(`${st.month}-01T00:00:00Z`).toLocaleString("en-GB", { month: "long", year: "numeric", timeZone: "UTC" });
  const annual = st.billing_cycle === "annual" && st.upfront_usd != null;
  return h("div", { class: "panel" }, panelHead(`${month}${st.in_progress ? " so far" : ""}`, h("span", { class: "xs" }, "USD · excluding tax")),
    u.rate_missing ? h("div", { class: "banner notice mb16" }, icon("alert", 18), h("div", null, "Some naira amounts are not converted: the reference NGN/USD rate is not set on your plan. Your account manager sets it each month.")) : null,
    line("Origination", u.origination.included_in_contract ? "included in your contract" : `${u.origination.loans} loan${u.origination.loans === 1 ? "" : "s"} booked`, u.origination.included_in_contract ? "Included" : usd(u.origination.fee_usd)),
    line("Monitoring", u.monitoring.included_in_contract ? "included in your contract" : `${int(u.monitoring.loan_days)} loan-days on the outstanding book`, u.monitoring.included_in_contract ? "Included" : usd(u.monitoring.fee_usd)),
    line("Credits beyond the allowance", `${int(u.credits.used)} used, ${int(u.credits.included)} included${u.credits.granted_or_purchased ? `, ${int(u.credits.granted_or_purchased)} added` : ""}`, usd(u.credits.fee_usd)),
    h("div", { class: "prow", style: "border-top:1px solid var(--hair-strong)" }, h("span", { class: "muted" }, "Usage"), h("span", { class: "mono" }, usd(u.usage_usd))),
    annual ? [line("Annual commitment", `year from ${dateFmt(st.year_started_on)}; ${usd(st.year_usage_through_month_usd)} used so far this year`, st.upfront_usd ? usd(st.upfront_usd) : "Paid"),
      line("Above the commitment", null, usd(st.overage_usd))]
      : line("Commitment", st.rule, usd(st.commitment_usd)),
    h("div", { class: "row between mt16" }, h("span", { style: "font-weight:500" }, st.in_progress ? "To invoice so far" : "To invoice"), h("span", { class: "figure-m num" }, usd(st.invoice_usd))),
    h("div", { class: "xs mt12", style: "line-height:1.7" }, "Tiva Finance invoices your institution; no payment is taken in Lombard. Credits: an assessment 1, an out-of-schedule check 1, a stress test 1 to 8, an Ask Lombard question usually 1."));
}

function billing(bv, c) {
  if (!bv || !bv.subscription) return credits(c, bv);
  return h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, statementPanel(bv), creditsLedger(c))), stagger(h("div", { class: "col" }, planCard(bv), creditsUse(bv))));
}

function creditsUse(bv) {
  const cr = bv.statement?.usage?.credits;
  if (!cr) return null;
  const pct = Math.min(100, (cr.used / Math.max(1, cr.included + cr.granted_or_purchased)) * 100);
  return h("div", { class: "panel" }, panelHead("Credits this month"),
    h("div", { class: "figure-xl num" }, counter(cr.used, (v) => int(v)), h("span", { class: "ccy", style: "font-size:20px" }, `of ${int(cr.included + cr.granted_or_purchased)}`)),
    h("div", { class: "meter mt12" }, h("i", { style: { width: `${pct}%` } })),
    h("div", { class: "small muted mt12", style: "line-height:1.6" }, cr.billable ? `${int(cr.billable)} beyond the allowance, billed at ${usd(cr.price_usd)} each.` : "Within the month's allowance. Credits beyond it are billed after use, so nothing is ever blocked."));
}

function creditsLedger(c) {
  const entries = c?.entries || [];
  return h("div", { class: "panel" }, panelHead("Credit ledger"),
    entries.length ? h("div", { class: "feed" }, entries.slice(0, 20).map((e) => h("div", { class: "ev" }, h("i", { style: { background: e.credits >= 0 ? "var(--ok)" : "var(--champ-dim)" } }),
      h("div", null, h("div", { class: "t" }, e.reason || e.kind), h("div", { class: "d" }, [e.loan_id, e.actor ? personName(e.actor) : null, e.reference].filter(Boolean).join(" · "))),
      h("div", { style: "text-align:right" }, h("div", { class: `mono ${e.credits >= 0 ? "c-ok" : ""}` }, `${e.credits >= 0 ? "+" : ""}${int(e.credits)}`), h("div", { class: "w mt8" }, ago(e.created_at))))))
      : h("div", { class: "small muted" }, "No entries yet."));
}

function credits(c, bv) {
  if (!c) return h("div", { class: "panel" }, emptyState("flask", "Credits unavailable", ""));
  const entries = c.entries || [];
  const wk = weeklyUsage(entries), mx = Math.max(...wk, 1);
  const month = entries.filter((e) => e.credits < 0 && Date.now() - Date.parse(e.created_at) < 30 * 864e5).reduce((s, e) => s - e.credits, 0);
  const left = h("div", { class: "panel" }, panelHead("Balance", btn("Add credits", { size: "s", onclick: buyCredits })),
    h("div", { class: "figure-xl num" }, counter(c.balance, (v) => int(v)), h("span", { class: "ccy", style: "font-size:20px" }, "credits")),
    h("div", { class: "small muted mt8" }, "Used by stress tests and Ask Lombard questions."),
    h("div", { class: "muted mt12", style: "font-size:14px" }, month ? `About ${Math.max(1, Math.round((c.balance / month) * 30 / 7))} weeks at this month's pace.` : "No credits used in the last 30 days."),
    h("div", { class: "bars mt20", style: "height:64px" }, wk.map((v, i) => h("i", { class: i === wk.length - 1 ? "now" : "", title: `${int(v)} credits`, style: { height: `${Math.max(4, (v / mx) * 100)}%`, animationDelay: `${i * 30}ms` } }))),
    h("div", { class: "row between xs mt8" }, h("span", null, "12 weeks ago"), h("span", null, "this week")));
  const ledger = h("div", { class: "panel" }, panelHead("Ledger"),
    entries.length ? h("div", { class: "feed" }, entries.slice(0, 20).map((e) => h("div", { class: "ev" }, h("i", { style: { background: e.credits >= 0 ? "var(--ok)" : "var(--champ-dim)" } }),
      h("div", null, h("div", { class: "t" }, e.reason || e.kind), h("div", { class: "d" }, [e.loan_id, e.actor ? personName(e.actor) : null, e.reference].filter(Boolean).join(" · "))),
      h("div", { style: "text-align:right" }, h("div", { class: `mono ${e.credits >= 0 ? "c-ok" : ""}` }, `${e.credits >= 0 ? "+" : ""}${int(e.credits)}`), h("div", { class: "w mt8" }, ago(e.created_at))))))
      : h("div", { class: "small muted" }, "No entries yet."));
  return h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, ledger)), stagger(h("div", { class: "col" }, bv ? planCard(bv) : null, left)));
}

// ---------------------------------------------------------------- institution
function institution(who, scope, members) {
  const mk = Object.keys(scope?.scope?.markets || {});
  const row = (a, b) => h("div", { class: "prow" }, h("span", { class: "muted" }, a), h("span", null, b));
  return h("div", { class: "grid g-half" }, stagger(h("div", { class: "col" }, h("div", { class: "panel" }, panelHead("Institution"),
    row("Name", who.institution || who.tenant_id), row("Institution ID", h("span", { class: "mono small" }, who.tenant_id)),
    row("Environment", who.tenant_kind === "sandbox" ? chip("info", "Sandbox · simulated loans") : chip("ok", "Live")),
    row("Members", `${members.filter((m) => m.status === "active").length}`), row("Sign-in", "Google Workspace")))),
  stagger(h("div", { class: "col" }, h("div", { class: "panel" }, panelHead("Markets & data"),
    row("Markets", mk.length ? mk.map((m) => (m === "CRYPTO" ? "Crypto" : m === "US+CRYPTO" ? "US + Crypto" : m)).join(" · ") : "—"),
    row("Loan currencies", [...new Set(mk.map((m) => scope.scope.markets[m].currency || (m === "NGX" ? "NGN" : "USD")))].join(" · ") || "—"),
    row("Cross-currency lending", "Not offered"), row("Role of Lombard", "Advises; your institution decides and executes")))));
}
