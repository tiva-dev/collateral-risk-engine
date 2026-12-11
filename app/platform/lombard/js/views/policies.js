import { h, icon, pct, toast, chip, stagger, emptyState, dateFmt, field, toggle, modal, reasonModal, segmented, marketName } from "../ui.js";
import { api, session } from "../api.js";
import { withData } from "../main.js";
import { pageHead, panelHead, btn, setPeople, personName } from "./common.js";

let selected = null, tab = "overview";
const TABS = [["overview", "Overview"], ["notices", "Notices & margin calls"], ["approvals", "Approvals & automation"], ["markets", "Markets & currencies"], ["notifications", "Notifications"]];
const MODES = [
  [2, "Two approvers", "Two different people confirm in Lombard before the sale orders are released."],
  [1, "One approver", "Any one approver can release the sale orders."],
  [0, "Automatic", "Your system receives the sale advisory with its orders and acts on it; nobody clicks in Lombard. Lombard never places orders itself."],
  [3, "Three approvers", "Three different people confirm before the sale orders are released."],
];
const EVENTS = [
  ["loan.margin_call_warning", "Advance notice", "A margin call is likely within 5 sessions; the borrower can top up now."],
  ["loan.recommendation", "Recommendation", "Lombard advises an action: a notice, a margin call, a sale or cancelling a call."],
  ["loan.call_issued", "Margin call issued", "The call was approved; the grace period starts."],
  ["loan.recovery_order_approved", "Sale orders released", "The exact orders to place, after the approvals your policy requires."],
  ["loan.stage_changed", "Risk stage changed", "A loan moved between healthy, notice, margin call and sale."],
  ["loan.stress_test_completed", "Stress test completed", "A stress test finished, with whether it agrees with day-to-day monitoring."],
  ["loan.booked", "Loan booked", "A loan was booked and monitoring started."],
];

export async function mount(root, [pid, t], ctx) {
  if (pid) selected = pid;
  tab = TABS.some(([k]) => k === t) ? t : "overview";
  const paths = ["/policies", "/policy-guide", "/members", "/scope", "!/webhooks/endpoints"];
  const w = await withData(root, ctx, paths, (p, g, m, sc, wh) => { setPeople(m?.members); return render(p.policies || [], g || {}, ctx, () => w && w.refresh(), { members: m?.members || [], scope: sc, hooks: wh?.endpoints || [] }); },
    { layout: "side", optional: paths.slice(1) });
}

function render(all, guide, ctx, refresh, extra) {
  const ids = [...new Set(all.map((p) => p.policy_id))];
  const canEdit = (session.current()?.who?.product_roles || []).some((r) => r === "operator" || r === "approver");
  const newBtn = () => btn("New policy", { kind: "primary", icon: "plus", disabled: !canEdit, title: canEdit ? "" : "Viewers can't create policies", onclick: () => edit(null) });
  if (!ids.length) return h("div", null, pageHead("Policies", ["four-eyes on every change"], [newBtn()]), h("div", { class: "panel" }, emptyState("shield", "No lending policies yet", "A lending policy sets your maximum LTV, terms and how sales are approved. Draft one; a second person approves it.", newBtn())));
  if (!ids.includes(selected)) selected = ids[0];
  const versions = (id) => all.filter((p) => p.policy_id === id).sort((a, b) => b.version - a.version);
  const list = h("div", { class: "cardlist" });
  const detail = h("div", { class: "col" });
  const drafts = all.filter((p) => p.status === "draft").length;
  function drawList() {
    list.replaceChildren(...ids.map((id) => {
      const vs = versions(id), cur = vs.find((v) => v.status === "approved") || vs[0], draft = vs.find((v) => v.status === "draft");
      return h("div", { class: `callcard ${id === selected ? "on" : ""}`, onclick: () => { selected = id; history.replaceState(null, "", `#/policies/${encodeURIComponent(id)}/${tab}`); drawList(); drawDetail(true); } },
        h("div", { class: "top" }, h("div", null, h("div", null, cur.body?.label || id), h("div", { class: "xs mt8" }, `${id} · ${cur.body?.market || ""} · v${cur.version}`)), draft ? chip("notice", "Draft pending") : chip("ok", "Approved")),
        h("div", { class: "bot" }, h("span", { class: "mono small" }, capOf(cur) != null ? `LTV cap ${pct(capOf(cur), 0)}` : ""), h("span", { class: "small muted" }, cur.approved_at ? `approved ${dateFmt(cur.approved_at)}` : "")));
    }));
    stagger(list);
  }
  const tabs = segmented(TABS.map(([value, label]) => ({ value, label })), tab, (v) => { tab = v; history.replaceState(null, "", `#/policies/${encodeURIComponent(selected)}/${v}`); drawDetail(true); });
  function drawDetail(animate) {
    const vs = versions(selected), cur = vs.find((v) => v.status === "approved"), draft = vs.find((v) => v.status === "draft");
    const pages = { notices: noticesPage, approvals: approvalsPage, markets: marketsPage, notifications: notificationsPage };
    const content = tab === "overview" ? [draft ? card(draft, cur, true) : null, cur ? card(cur, null, false) : null, versionHistory(vs)]
      : [draft ? pendingNote(draft) : null, pages[tab](cur || draft, cur ? null : null)];
    detail.replaceChildren(h("div", { class: "scroll-x" }, tabs), ...content.filter(Boolean));
    if (animate) { detail.classList.remove("swap"); void detail.offsetWidth; detail.classList.add("swap"); }
    stagger(detail);
  }
  function card(p, base, isDraft) {
    const b = p.body || {}, c = b.contract || {}, r = b.recovery || {};
    const target = (guide.recovery_target?.options || []).find((o) => o.value === (b.recovery_target || "notice"));
    const diff = (path, v) => { if (!base) return null; const old = path.split(".").reduce((o, k) => o?.[k], base.body); return JSON.stringify(old) !== JSON.stringify(v) ? h("span", { class: "chip notice plain", style: "height:22px;font-size:11.5px;margin-left:8px" }, `was ${fmtVal(path, old)}`) : null; };
    const row = (label, path, v, help) => h("div", { class: "ev", style: "grid-template-columns:1fr auto;padding:16px 0" }, h("div", null, h("div", { class: "t" }, label), help ? h("div", { class: "d", style: "font-family:var(--sans);font-size:12.5px;line-height:1.5" }, help) : null),
      h("div", { class: "row", style: "gap:0;justify-content:flex-end" }, h("span", { class: "mono" }, fmtVal(path, v)), diff(path, v)));
    const capKey = String(b.market).split("@")[0] === "CRYPTO" ? "crypto_ltv" : "listed_equity_ltv";   // multi-market: shares' cap (crypto's shown with it)
    const approveBtn = isDraft ? btn("Approve version", { kind: "primary", onclick: () => reasonModal({ title: `Approve ${b.label || p.policy_id} v${p.version}?`, lead: "Approval applies this version to new assessments. Existing loans keep the version they were booked under. The author of a version can't approve it.", confirm: "Approve",
      run: async (reason) => { await api.post(`/policies/${encodeURIComponent(p.policy_id)}/${p.version}/approve`, { reason }); toast(`v${p.version} approved`, "ok", b.label || p.policy_id); await refresh(); } }) }) : null;
    const editBtn = !isDraft ? btn("New version", { icon: "plus", onclick: () => edit(p) }) : null;
    return h("div", { class: "panel" }, panelHead(isDraft ? `Draft · v${p.version}` : `In force · v${p.version}`, [isDraft ? chip("notice", "Needs a second approver") : chip("ok", "Approved"), approveBtn, editBtn]),
      h("div", { style: "font:300 26px/1.2 var(--sans);letter-spacing:-.015em" }, b.label || p.policy_id),
      h("div", { class: "meta mt12" }, [`${b.market} market`, `by ${personName(p.created_by)}`, isDraft ? `drafted ${dateFmt(p.created_at)}` : `approved by ${personName(p.approved_by)} · ${dateFmt(p.approved_at)}`].flatMap((m, i) => (i ? [h("span", { class: "sep" }, "·"), m] : [m]))),
      h("div", { class: "feed mt16" },
        row("Maximum loan-to-value", `lender_policy.${capKey}`, b.lender_policy?.[capKey], "Your ceiling. The CRI's own amount can be lower; the lower of the two applies."),
        row("Tenor", "contract.tenor_days", c.tenor_days), row("Interest", "contract.annual_rate", c.annual_rate),
        row("Grace after a margin call", "contract.margin_call_grace_sessions", c.margin_call_grace_sessions, "Sessions the borrower has to top up or repay before a sale."),
        row("Sell as soon as waiting is unsafe", "fixed", "Always", "The CRI advises a sale the moment waiting out the grace would put the loan at risk, never on a fixed timer."),
        row("Approvals for a sale", "recovery.approvals_required", r.approvals_required, "Distinct people confirm in Lombard, or automatic release to your systems. Lombard never places orders."),
        row("Stop selling when", "recovery_target", b.recovery_target || "notice", target?.meaning),
        row("First-month margin calls", "time_to_cash.first_month_call_share", b.time_to_cash?.first_month_call_share ?? 0.1, guide["time_to_cash.first_month_call_share"]?.meaning),
        row("Scheduled stress tests", "stress_test", b.stress_test, "Daily for loans with a warning or worse, and optionally every N sessions for every loan. Paid in credits."),
        String(b.market).includes("@") ? row("Currency conversion after a sale", "currency_conversion", b.currency_conversion || {},
          "What converting sale proceeds into the loan currency costs you and how long it takes. Zero if your treasury takes the dollars or the loan is settled in dollars.") : null));
  }
  // ---------------------------------------------------------------- sub-pages
  function pendingNote(draft) {
    return h("div", { class: "banner notice" }, icon("clock", 18), h("div", { class: "grow" }, `Version ${draft.version} is waiting for a second approver. The values below are the version in force.`),
      h("button", { class: "btn s", onclick: () => { tab = "overview"; drawDetail(true); } }, h("span", null, "Review")));
  }
  const pageCard = (p, title, lead, ...kids) => h("div", { class: "panel" }, panelHead(title, canEdit && p.status === "approved" ? btn("New version", { icon: "plus", size: "s", onclick: () => edit(p) }) : null),
    lead ? h("p", { class: "small muted", style: "margin:0 0 6px;line-height:1.6" }, lead) : null, ...kids);
  const prow = (title, sub, value) => h("div", { class: "prow" }, h("div", null, h("div", null, title), sub ? h("div", { class: "small faint mt8" }, sub) : null), value);
  const fixedTag = (t) => h("span", { class: "fixedtag", title: "Part of how Lombard works; not a setting" }, icon("lock", 12), t);
  const val = (t) => h("span", { class: "mono" }, t);
  function noticesPage(p) {
    const b = p.body || {}, c = b.contract || {};
    const grace = c.margin_call_grace_sessions ?? 1, every = b.monitoring_cadence?.interval_minutes ?? 5;
    const steps = [["Advance notice", "var(--notice)", "A call is likely within 5 sessions. The borrower is warned and can top up early."],
      ["Margin call", "var(--call)", `The loan reached its call level. The borrower has ${grace} session${grace === 1 ? "" : "s"} to restore it.`],
      ["Sale advisory", "var(--sale)", "Only if the borrower doesn't restore in time, or if waiting becomes unsafe, then at once."],
      ["Back to normal", "var(--ok)", "A top-up, repayment or sale restores the loan; the call is cancelled."]];
    return h("div", { class: "col" },
      pageCard(p, "Notices & margin calls", "When Lombard warns, when it calls, and how long the borrower has.",
        prow("Advance notice", "Sent when a margin call is likely within 5 sessions", fixedTag("Always on")),
        prow("Grace after a margin call", "Time the borrower has to top up or repay before a sale", val(`${grace} session${grace === 1 ? "" : "s"}`)),
        prow("Sell as soon as waiting is unsafe", "The grace is skipped only when the loan couldn't survive it", fixedTag("Always on")),
        prow("Re-check every", "Each loan is recalculated at live prices", val(`${every} min`)),
        prow("Margin calls in the first month", "Lower gives a more cautious starting LTV", val(pct(b.time_to_cash?.first_month_call_share ?? 0.1, 0)))),
      h("div", { class: "panel" }, panelHead("How a margin call unfolds"),
        h("div", { class: "flow" }, steps.map(([t, col, d], i) => h("div", { class: "flow-step", style: { animationDelay: `${i * 80}ms` } },
          h("div", { class: "row", style: "gap:10px" }, h("span", { class: "flow-n", style: { borderColor: col, color: col } }, String(i + 1)), h("span", null, t)), h("div", { class: "small faint mt8", style: "line-height:1.55" }, d))))));
  }
  function approvalsPage(p) {
    const mode = p.body?.recovery?.approvals_required ?? 2;
    const approvers = extra.members.filter((m) => m.status === "active" && m.access === "approver").length;
    return h("div", { class: "col" },
      pageCard(p, "Approvals & automation", "Lombard advises and sends the exact sale orders. It never places them: who acts on a sale advisory is your institution's choice.",
        h("div", { class: "radios mt12" }, MODES.map(([v, t, d]) => h("div", { class: `radio ${v === mode ? "on" : ""}`, style: "cursor:default" }, h("i"),
          h("div", null, h("div", { class: "row", style: "gap:10px" }, t, v === mode ? chip("ok", "Current") : null), h("div", { class: "small faint mt8" }, d)))))),
      h("div", { class: "panel" }, panelHead("Who can approve"),
        prow("People with approver access", "Add or change people in Settings", h("button", { class: "link", onclick: () => ctx.go("#/settings/team") }, `${approvers} approver${approvers === 1 ? "" : "s"}`)),
        prow("Two people for policy changes", "The author of a version can't approve it", fixedTag("Always on")),
        prow("Released orders reach your systems", "As signed events; your integration places them", h("button", { class: "link", onclick: () => ctx.go("#/integrations") }, "Integrations"))));
  }
  function marketsPage(p) {
    const b = p.body || {}, m = b.market, ms = extra.scope?.scope?.markets?.[m] || {};
    const r = b.institutional_restrictions || {}, ex = Object.entries(r.excluded_instruments || {});
    const types = (ms.asset_types || []).map((t) => ({ listed_equity: "Listed shares", etf: "Exchange-traded funds", crypto: "Crypto" }[t] || t)).join(", ");
    const bm = String(m).split("@")[0], cross = String(m).includes("@");
    const ccy = ms.currency || (m === "NGX" || cross ? "NGN" : "USD");
    return h("div", { class: "col" },
      pageCard(p, "Markets & currencies", null,
        prow("Collateral market", bm === "CRYPTO" ? "Spot crypto, trading 24/7" : bm === "US" ? "NYSE and Nasdaq" : bm === "US+CRYPTO" ? "NYSE and Nasdaq with spot crypto" : bm === "ALL" ? "Every market Lombard covers" : "Nigerian Exchange", val(marketName(b.market))),
        prow("Eligible collateral", null, h("span", null, types || (bm === "CRYPTO" ? "Crypto" : bm === "US" ? "Listed shares, exchange-traded funds" : bm === "US+CRYPTO" || bm === "ALL" ? "Listed shares, exchange-traded funds, crypto" : "Listed shares"))),
        prow("Loan currency", cross ? "Collateral is valued in naira at the CBN official rate of each day" : "Loans and collateral share a currency", val(ccy)),
        prow("Settlement of sales", null, val(`T+${b.contract?.settlement_days ?? (bm === "CRYPTO" ? 0 : bm === "NGX" ? 2 : 1)}`)),
        cross ? prow("Currency conversion after a sale", "Your cost and delay in turning dollar proceeds into naira. Zero if your treasury takes dollars or the loan is settled in dollars.", val(fmtVal("currency_conversion", b.currency_conversion || {})))
          : prow("Cross-currency lending", "Naira loans on US shares and crypto are offered as separate markets", fixedTag("Same currency"))),
      h("div", { class: "panel" }, panelHead("Your restrictions"),
        prow("Largest collateral per borrower", null, val(r.max_collateral_value ? `${Number(r.max_collateral_value).toLocaleString("en-US")} ${ccy}` : "No limit")),
        h("div", { class: "overline mt16", style: "margin-bottom:10px;color:var(--t3)" }, "Instruments you don't lend against"),
        ex.length ? h("div", { class: "feed" }, ex.map(([s2, why]) => h("div", { class: "ev", style: "grid-template-columns:auto 1fr" }, h("span", { class: "mono" }, s2), h("span", { class: "small muted" }, why))))
          : h("div", { class: "small faint" }, "None")));
  }
  function notificationsPage(p) {
    const active = extra.hooks.filter((e) => e.active);
    const covered = (t) => active.some((e) => (e.event_types || ["*"]).some((x) => x === "*" || x === t));
    return h("div", { class: "col" },
      h("div", { class: "panel" }, panelHead("Notifications", h("button", { class: "link", onclick: () => ctx.go("#/integrations") }, "Manage delivery")),
        h("p", { class: "small muted", style: "margin:0 0 6px;line-height:1.6" }, active.length ? `Sent to ${active.length} endpoint${active.length === 1 ? "" : "s"} of your systems as signed events, retried for 24 hours.` : "No endpoint is set up yet: add one in Integrations to receive these events in your systems."),
        EVENTS.map(([t, name, d]) => prow(name, d, active.length ? (covered(t) ? chip("ok", "Delivered") : chip("neutral", "Not subscribed")) : h("span", { class: "evchip" }, t)))),
      h("div", { class: "panel" }, panelHead("In Lombard"),
        prow("Notifications panel", "Every event, newest first, from the bell at the top", fixedTag("Always on")),
        prow("Margin calls badge", "Open recommendations waiting for a decision", fixedTag("Always on"))));
  }

  function versionHistory(vs) {
    return h("div", { class: "panel" }, panelHead("Version history"), h("div", { class: "feed" }, vs.map((v) => h("div", { class: "ev" }, h("i", { style: { background: v.status === "approved" ? "var(--ok)" : v.status === "draft" ? "var(--notice)" : "var(--t3)" } }),
      h("div", null, h("div", { class: "t" }, `v${v.version} · ${v.status}`), h("div", { class: "d" }, `${personName(v.created_by)} · ${dateFmt(v.created_at)}${v.approved_by ? ` · approved by ${personName(v.approved_by)}` : ""}`)), h("div", { class: "w mono" }, (v.body_sha256 || "").slice(0, 8))))));
  }
  // Create a new policy (p = null) or a new version of an existing one. The body sets what the
  // form shows and keeps every other field of the existing version unchanged.
  function edit(p) {
    const isNew = !p;
    const b = structuredClone(p?.body || { market: "NGX", monitoring: { monitoring: "cri", restore_to: "escalation_clear" } });
    const num = (v, step) => h("input", { type: "number", value: v ?? "", step: step || "any" });
    const defaults = { NGX: [50, 24.5], US: [50, 9.5], CRYPTO: [20, 12], ALL: [50, 9.5], "US+CRYPTO": [50, 9.5], "US@NGN": [45, 24.5], "CRYPTO@NGN": [20, 25], "US+CRYPTO@NGN": [45, 24.5], "ALL@NGN": [45, 24.5] };
    // Market and loan currency are two choices (11 Dec 2026); the policy's market string joins them.
    const baseOf = (m) => { const x = String(m || "NGX").split("@")[0]; return x === "US+CRYPTO" ? "ALL" : x; };
    const loanCcyOf = (m) => (String(m || "").includes("@") ? String(m).split("@")[1] : baseOf(m) === "NGX" ? "NGN" : "USD");
    const joinMarket = (base, c) => (base === "NGX" ? "NGX" : c === "NGN" ? `${base}@NGN` : base);
    const capKeyOf = (m) => (String(m).split("@")[0] === "CRYPTO" ? "crypto_ltv" : "listed_equity_ltv");
    const capNow = b.lender_policy?.[capKeyOf(b.market)];
    const f = { label: h("input", { value: b.label || "", placeholder: "e.g. NGX margin lending" }),
      id: h("input", { value: p?.policy_id || "", placeholder: "ngx-margin", pattern: "[A-Za-z0-9._-]{1,80}" }),
      market: h("select", null, [["ALL", "All markets"], ["NGX", "NGX"], ["US", "US"], ["CRYPTO", "Crypto"]].map(([v, t]) => h("option", { value: v, selected: baseOf(b.market) === v }, t))),
      loanCcy: h("select", null, ["USD", "NGN"].map((c) => h("option", { value: c, selected: loanCcyOf(b.market) === c }, c))),
      capCrypto: num(b.lender_policy?.crypto_ltv != null ? +(b.lender_policy.crypto_ltv * 100).toFixed(2) : 20, 0.5),
      cap: num(capNow != null ? +(capNow * 100).toFixed(2) : defaults[b.market]?.[0], 0.5), tenor: num(b.contract?.tenor_days ?? 91, 1),
      rate: num(b.contract?.annual_rate != null ? +(b.contract.annual_rate * 100).toFixed(3) : defaults[b.market]?.[1], 0.05),
      grace: num(b.contract?.margin_call_grace_sessions ?? 1, 1), approvals: h("select", null, MODES.map(([n, t]) => h("option", { value: n, selected: (b.recovery?.approvals_required ?? 2) === n }, t))),
      cadence: h("select", null, [1, 5, 15].map((n) => h("option", { value: n, selected: (b.monitoring_cadence?.interval_minutes ?? 5) === n }, `Every ${n} min`))),
      target: h("select", null, ["notice", "notice_1in10", "escalation"].map((o) => h("option", { value: o, selected: (b.recovery_target || "notice") === o }, (guide.recovery_target?.options || []).find((x) => x.value === o)?.label || fmtVal("recovery_target", o)))),
      share: num(((b.time_to_cash?.first_month_call_share ?? 0.1) * 100).toFixed(1), 0.5), rotation: num(b.stress_test?.rotation_sessions ?? "", 1),
      convCost: num(+((b.currency_conversion?.cost ?? 0) * 100).toFixed(3), 0.05), convDays: num(b.currency_conversion?.settlement_days ?? 0, 1) };
    let trouble = b.stress_test?.loans_in_trouble !== false, idTouched = !isNew;
    const slug = (t) => t.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 60);
    f.label.addEventListener("input", () => { if (!idTouched) f.id.value = slug(f.label.value); });
    f.id.addEventListener("input", () => (idTouched = true));
    const cryptoCapField = field("Maximum LTV, crypto", f.capCrypto, "%", "Crypto holdings");
    const convFields = [field("Conversion cost", f.convCost, "%", "Turning sale proceeds into naira; 0 if your treasury takes dollars"), field("Conversion delay", f.convDays, "days", "Extra days before naira is in hand; 0 for same-day")];
    const chosen = () => (isNew ? joinMarket(f.market.value, f.loanCcy.value) : b.market);
    const showCrypto = () => { const m = String(chosen());
      if (isNew) { const ngx = f.market.value === "NGX"; f.loanCcy.value = ngx ? "NGN" : f.loanCcy.value; f.loanCcy.disabled = ngx; }
      cryptoCapField.classList.toggle("hide", !(m.startsWith("US+CRYPTO") || m.startsWith("ALL"))); convFields.forEach((x) => x.classList.toggle("hide", !m.includes("@"))); };
    const onMarket = () => { const d = defaults[chosen()]; if (d) { f.cap.value = d[0]; f.rate.value = d[1]; } showCrypto(); };
    f.market.addEventListener("change", onMarket); f.loanCcy.addEventListener("change", onMarket);
    const err = h("div", { class: "banner sale hide mt16" });
    const body = h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:14px;max-height:62vh;overflow:auto;padding-right:4px" },
      h("div", { style: "grid-column:1/-1" }, field("Name", f.label)),
      isNew ? field("Policy ID", f.id, null, "Letters, numbers, dots, dashes") : null, isNew ? field("Market", f.market) : null,
      isNew ? field("Loan currency", f.loanCcy, null, f.market.value === "NGX" ? "NGX loans are in naira" : null) : null,
      field("Maximum LTV", f.cap, "%"), cryptoCapField, field("Tenor", f.tenor, "days"), field("Interest", f.rate, "% p.a."), field("Grace after a call", f.grace, "sessions"),
      field("Approvals for a sale", f.approvals), field("Re-check loans", f.cadence), field("First-month calls", f.share, "% of loans"), h("div", { style: "grid-column:1/-1" }, field("Stop selling when", f.target)),
      ...convFields, field("Rotation stress test", f.rotation, "sessions", "Blank: only loans in trouble"),
      h("div", { class: "field" }, h("label", null, "Daily stress tests"), h("div", { class: "row small", style: "gap:10px;height:48px" }, toggle(trouble, (v) => (trouble = v)), "For loans with a warning or worse")));
    showCrypto();
    modal({ title: isNew ? "New lending policy" : `New version of ${b.label || p.policy_id}`, width: "640px",
      body: h("div", null, h("p", { class: "muted", style: "margin:0 0 18px" }, `${isNew ? "The policy" : "The new version"} is a draft until a second person approves it. The CRI always advises a sale the moment waiting would be unsafe.`), body, err),
      actions: [{ label: "Cancel", kind: "ghost" }, { label: "Submit for approval", kind: "primary", run: async () => {
        err.classList.add("hide");
        const n = (el, k = 1) => (el.value === "" ? undefined : Number(el.value) / k);
        const market = chosen();
        const id = isNew ? f.id.value.trim() : p.policy_id;
        if (!f.label.value.trim()) { err.textContent = "Give the policy a name."; err.classList.remove("hide"); return false; }
        if (!/^[A-Za-z0-9._-]{1,80}$/.test(id)) { err.textContent = "The policy ID may use letters, numbers, dots and dashes."; err.classList.remove("hide"); return false; }
        if (isNew && ids.includes(id)) { err.textContent = "A policy with this ID exists; add a new version to it instead."; err.classList.remove("hide"); return false; }
        b.label = f.label.value.trim(); b.market = market;
        b.lender_policy = { ...(isNew ? {} : b.lender_policy || {}), [capKeyOf(market)]: n(f.cap, 100),
          ...(String(market).startsWith("US+CRYPTO") || String(market).startsWith("ALL") ? { etf_ltv: n(f.cap, 100), crypto_ltv: n(f.capCrypto, 100) } : {}) };
        const c = { ...(b.contract || {}), tenor_days: n(f.tenor), annual_rate: n(f.rate, 100), margin_call_grace_sessions: n(f.grace) };
        delete c.immediate_recovery_allowed;
        b.contract = c;
        b.recovery = { ...(b.recovery || {}), approvals_required: Number(f.approvals.value) };
        b.recovery_target = f.target.value;
        b.monitoring_cadence = { interval_minutes: Number(f.cadence.value) };
        b.time_to_cash = { ...(b.time_to_cash || {}), first_month_call_share: n(f.share, 100) };
        b.stress_test = { loans_in_trouble: trouble, ...(n(f.rotation) ? { rotation_sessions: n(f.rotation) } : {}) };
        b.monitoring ||= { monitoring: "cri", restore_to: "escalation_clear" };
        if (String(market).includes("@")) {
          const cc = n(f.convCost, 100) ?? 0, cd = n(f.convDays) ?? 0;
          if (cc < 0 || cc > 0.05 || cd < 0 || cd > 5 || !Number.isInteger(cd)) { err.textContent = "Conversion cost is 0–5% and the delay 0–5 whole days."; err.classList.remove("hide"); return false; }
          b.currency_conversion = { cost: cc, settlement_days: cd };
        } else delete b.currency_conversion;
        delete b.schema;
        try {
          const out = await api.post("/policies", { policy_id: id, body: b });
          selected = id;
          toast(isNew ? "Policy drafted" : `Draft v${out.version} submitted`, "ok", "A second person must approve it.");
          await refresh();
        } catch (e) { err.textContent = e.message; err.classList.remove("hide"); return false; }
      } }] });
  }

  drawList(); drawDetail(false);
  const who = session.current()?.who;
  return h("div", null, pageHead("Policies", [`${ids.length} polic${ids.length === 1 ? "y" : "ies"}`, `${drafts} draft${drafts === 1 ? "" : "s"} awaiting approval`, "four-eyes on every change", who?.product_roles?.includes("approver") ? "you can approve" : null], [newBtn()]),
    h("div", { class: "grid g-side" }, list, detail));
}
const capOf = (p) => (p.body?.market === "CRYPTO" ? p.body?.lender_policy?.crypto_ltv : p.body?.lender_policy?.listed_equity_ltv);
function fmtVal(path, v) {
  if (v == null) return "—";
  if (path.endsWith("_ltv") || path.endsWith("annual_rate") || path.endsWith("call_share")) return pct(v, path.endsWith("annual_rate") ? 2 : 0);
  if (path.endsWith("tenor_days")) return `${v} days`;
  if (path === "recovery.approvals_required") return v === 0 ? "Automatic" : `${v} approver${v === 1 ? "" : "s"}`;
  if (path.endsWith("grace_sessions")) return `${v} session${v === 1 ? "" : "s"}`;
  if (typeof v === "boolean") return v ? "Yes" : "No";
  if (path === "recovery_target") return { notice: "Safe for a very bad week", notice_1in10: "Safe for a bad week", escalation: "Just below warning" }[v] || v;
  if (path === "currency_conversion") { const c = +(v.cost || 0), d = +(v.settlement_days || 0); return c || d ? `${(c * 100).toFixed(2)}% · ${d} day${d === 1 ? "" : "s"}` : "None"; }
  if (path === "stress_test") return [v.loans_in_trouble !== false ? "loans in trouble daily" : null, v.rotation_sessions ? `all every ${v.rotation_sessions}` : null].filter(Boolean).join(" · ") || "on request";
  return String(v);
}
