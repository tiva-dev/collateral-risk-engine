import { h, icon, pct, toast, chip, stagger, emptyState, dateFmt, field, toggle, modal, reasonModal } from "../ui.js";
import { api, session } from "../api.js";
import { withData } from "../main.js";
import { pageHead, panelHead, btn } from "./common.js";

let selected = null;

export async function mount(root, [pid], ctx) {
  if (pid) selected = pid;
  const w = await withData(root, ctx, ["/policies", "/policy-guide"], (p, g) => render(p.policies || [], g || {}, ctx, () => w && w.refresh()), { layout: "side", optional: ["/policy-guide"] });
}

function render(all, guide, ctx, refresh) {
  const ids = [...new Set(all.map((p) => p.policy_id))];
  if (!ids.length) return h("div", null, pageHead("Policies", []), h("div", { class: "panel" }, emptyState("shield", "No lending policies yet", "Policies are created by your administrator through the API for now; once one exists you can revise it here.")));
  if (!ids.includes(selected)) selected = ids[0];
  const versions = (id) => all.filter((p) => p.policy_id === id).sort((a, b) => b.version - a.version);
  const list = h("div", { class: "cardlist" });
  const detail = h("div", { class: "col" });
  const drafts = all.filter((p) => p.status === "draft").length;
  function drawList() {
    list.replaceChildren(...ids.map((id) => {
      const vs = versions(id), cur = vs.find((v) => v.status === "approved") || vs[0], draft = vs.find((v) => v.status === "draft");
      return h("div", { class: `callcard ${id === selected ? "on" : ""}`, onclick: () => { selected = id; history.replaceState(null, "", `#/policies/${encodeURIComponent(id)}`); drawList(); drawDetail(true); } },
        h("div", { class: "top" }, h("div", null, h("div", null, cur.body?.label || id), h("div", { class: "xs mt8" }, `${id} · ${cur.body?.market || ""} · v${cur.version}`)), draft ? chip("notice", "Draft pending") : chip("ok", "Approved")),
        h("div", { class: "bot" }, h("span", { class: "mono small" }, capOf(cur) != null ? `LTV cap ${pct(capOf(cur), 0)}` : ""), h("span", { class: "small muted" }, cur.approved_at ? `approved ${dateFmt(cur.approved_at)}` : "")));
    }));
    stagger(list);
  }
  function drawDetail(animate) {
    const vs = versions(selected), cur = vs.find((v) => v.status === "approved"), draft = vs.find((v) => v.status === "draft");
    detail.replaceChildren(...[draft ? card(draft, cur, true) : null, cur ? card(cur, null, false) : null, versionHistory(vs)].filter(Boolean));
    if (animate) { detail.classList.remove("swap"); void detail.offsetWidth; detail.classList.add("swap"); }
    stagger(detail);
  }
  function card(p, base, isDraft) {
    const b = p.body || {}, c = b.contract || {}, r = b.recovery || {};
    const target = (guide.recovery_target?.options || []).find((o) => o.value === (b.recovery_target || "notice"));
    const diff = (path, v) => { if (!base) return null; const old = path.split(".").reduce((o, k) => o?.[k], base.body); return JSON.stringify(old) !== JSON.stringify(v) ? h("span", { class: "chip notice plain", style: "height:22px;font-size:11.5px;margin-left:8px" }, `was ${fmtVal(path, old)}`) : null; };
    const row = (label, path, v, help) => h("div", { class: "ev", style: "grid-template-columns:1fr auto;padding:16px 0" }, h("div", null, h("div", { class: "t" }, label), help ? h("div", { class: "d", style: "font-family:var(--sans);font-size:12.5px;line-height:1.5" }, help) : null),
      h("div", { class: "row", style: "gap:0;justify-content:flex-end" }, h("span", { class: "mono" }, fmtVal(path, v)), diff(path, v)));
    const capKey = b.market === "CRYPTO" ? "crypto_ltv" : "listed_equity_ltv";
    const approveBtn = isDraft ? btn("Approve version", { kind: "primary", onclick: () => reasonModal({ title: `Approve ${b.label || p.policy_id} v${p.version}?`, lead: "Approval applies this version to new assessments. Existing loans keep the version they were booked under. The author of a version can't approve it.", confirm: "Approve",
      run: async (reason) => { await api.post(`/policies/${encodeURIComponent(p.policy_id)}/${p.version}/approve`, { reason }); toast(`v${p.version} approved`, "ok", b.label || p.policy_id); await refresh(); } }) }) : null;
    const editBtn = !isDraft ? btn("New version", { icon: "plus", onclick: () => edit(p) }) : null;
    return h("div", { class: "panel" }, panelHead(isDraft ? `Draft · v${p.version}` : `In force · v${p.version}`, [isDraft ? chip("notice", "Needs a second approver") : chip("ok", "Approved"), approveBtn, editBtn]),
      h("div", { style: "font:300 26px/1.2 var(--sans);letter-spacing:-.015em" }, b.label || p.policy_id),
      h("div", { class: "meta mt12" }, [`${b.market} market`, `by ${p.created_by}`, isDraft ? `drafted ${dateFmt(p.created_at)}` : `approved by ${p.approved_by || "—"} · ${dateFmt(p.approved_at)}`].flatMap((m, i) => (i ? [h("span", { class: "sep" }, "·"), m] : [m]))),
      h("div", { class: "feed mt16" },
        row("Maximum loan-to-value", `lender_policy.${capKey}`, b.lender_policy?.[capKey], "Your ceiling. The CRI's own amount can be lower; the lower of the two applies."),
        row("Tenor", "contract.tenor_days", c.tenor_days), row("Interest", "contract.annual_rate", c.annual_rate),
        row("Grace after a margin call", "contract.margin_call_grace_sessions", c.margin_call_grace_sessions, "Sessions the borrower has to top up or repay before a sale."),
        row("Sell immediately when waiting is unsafe", "contract.immediate_recovery_allowed", c.immediate_recovery_allowed, "The CRI advises a sale the moment waiting the grace would put the loan at risk."),
        row("Approvals for a sale", "recovery.approvals_required", r.approvals_required, "Four-eyes: distinct people. Your systems can then execute the released orders automatically."),
        row("Stop selling when", "recovery_target", b.recovery_target || "notice", target?.meaning),
        row("First-month margin calls", "time_to_cash.first_month_call_share", b.time_to_cash?.first_month_call_share ?? 0.1, guide["time_to_cash.first_month_call_share"]?.meaning),
        row("Scheduled stress tests", "stress_test", b.stress_test, "Daily for loans with a warning or worse, and optionally every N sessions for every loan. Paid in credits.")));
  }
  function versionHistory(vs) {
    return h("div", { class: "panel" }, panelHead("Version history"), h("div", { class: "feed" }, vs.map((v) => h("div", { class: "ev" }, h("i", { style: { background: v.status === "approved" ? "var(--ok)" : v.status === "draft" ? "var(--notice)" : "var(--t3)" } }),
      h("div", null, h("div", { class: "t" }, `v${v.version} · ${v.status}`), h("div", { class: "d" }, `${v.created_by} · ${dateFmt(v.created_at)}${v.approved_by ? ` · approved by ${v.approved_by}` : ""}`)), h("div", { class: "w mono" }, (v.body_sha256 || "").slice(0, 8))))));
  }
  function edit(p) {
    const b = structuredClone(p.body || {});
    const capKey = b.market === "CRYPTO" ? "crypto_ltv" : "listed_equity_ltv";
    const num = (v, step) => h("input", { type: "number", value: v ?? "", step: step || "any" });
    const f = { label: h("input", { value: b.label || "" }), cap: num(b.lender_policy?.[capKey] != null ? +(b.lender_policy[capKey] * 100).toFixed(2) : "", 0.5), tenor: num(b.contract?.tenor_days, 1), rate: num(b.contract?.annual_rate != null ? +(b.contract.annual_rate * 100).toFixed(3) : "", 0.05),
      grace: num(b.contract?.margin_call_grace_sessions, 1), approvals: h("select", null, [2, 3].map((n) => h("option", { value: n, selected: (b.recovery?.approvals_required || 2) === n }, `${n} approvers`))),
      target: h("select", null, ["notice", "notice_1in10", "escalation"].map((o) => h("option", { value: o, selected: (b.recovery_target || "notice") === o }, (guide.recovery_target?.options || []).find((x) => x.value === o)?.label || o))),
      share: num(((b.time_to_cash?.first_month_call_share ?? 0.1) * 100).toFixed(1), 0.5), rotation: num(b.stress_test?.rotation_sessions ?? "", 1) };
    let immediate = !!b.contract?.immediate_recovery_allowed, trouble = b.stress_test?.loans_in_trouble !== false;
    const body = h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:14px;max-height:60vh;overflow:auto;padding-right:4px" },
      h("div", { style: "grid-column:1/-1" }, field("Label", f.label)), field("Maximum LTV", f.cap, "%"), field("Tenor", f.tenor, "days"), field("Interest", f.rate, "% p.a."), field("Grace after a call", f.grace, "sessions"),
      field("Approvals for a sale", f.approvals), field("First-month calls", f.share, "% of loans"), h("div", { style: "grid-column:1/-1" }, field("Stop selling when", f.target)),
      field("Rotation stress test", f.rotation, "sessions", "Blank: only loans in trouble"),
      h("div", { class: "field" }, h("label", null, "Switches"), h("div", { class: "row small", style: "gap:10px;height:48px" }, toggle(immediate, (v) => (immediate = v)), "Sell at once if unsafe"), h("div", { class: "row small", style: "gap:10px" }, toggle(trouble, (v) => (trouble = v)), "Daily stress tests for loans in trouble")));
    modal({ title: `New version of ${b.label || p.policy_id}`, width: "640px", body: h("div", null, h("p", { class: "muted", style: "margin:0 0 18px" }, "The new version is a draft until a second person approves it."), body),
      actions: [{ label: "Cancel", kind: "ghost" }, { label: "Submit for approval", kind: "primary", run: async () => {
        const n = (el, k = 1) => (el.value === "" ? undefined : Number(el.value) / k);
        b.label = f.label.value.trim() || b.label;
        b.lender_policy = { ...(b.lender_policy || {}), [capKey]: n(f.cap, 100) };
        b.contract = { ...(b.contract || {}), tenor_days: n(f.tenor), annual_rate: n(f.rate, 100), margin_call_grace_sessions: n(f.grace), immediate_recovery_allowed: immediate };
        b.recovery = { ...(b.recovery || {}), approvals_required: Number(f.approvals.value) };
        b.recovery_target = f.target.value;
        b.time_to_cash = { ...(b.time_to_cash || {}), first_month_call_share: n(f.share, 100) };
        b.stress_test = { loans_in_trouble: trouble, ...(n(f.rotation) ? { rotation_sessions: n(f.rotation) } : {}) };
        const out = await api.post("/policies", { policy_id: p.policy_id, body: b });
        toast(`Draft v${out.version} submitted`, "ok", "A second person must approve it."); await refresh();
      } }] });
  }
  drawList(); drawDetail(false);
  const who = session.current()?.who;
  return h("div", null, pageHead("Policies", [`${ids.length} polic${ids.length === 1 ? "y" : "ies"}`, `${drafts} draft${drafts === 1 ? "" : "s"} awaiting approval`, "four-eyes on every change", who?.product_roles?.includes("approver") ? "you can approve" : null]),
    h("div", { class: "grid g-side" }, list, detail));
}
const capOf = (p) => (p.body?.market === "CRYPTO" ? p.body?.lender_policy?.crypto_ltv : p.body?.lender_policy?.listed_equity_ltv);
function fmtVal(path, v) {
  if (v == null) return "—";
  if (path.endsWith("_ltv") || path.endsWith("annual_rate") || path.endsWith("call_share")) return pct(v, path.endsWith("annual_rate") ? 2 : 0);
  if (path.endsWith("tenor_days")) return `${v} days`;
  if (path.endsWith("grace_sessions")) return `${v} session${v === 1 ? "" : "s"}`;
  if (typeof v === "boolean") return v ? "Yes" : "No";
  if (path === "recovery_target") return { notice: "Safe for a very bad week", notice_1in10: "Safe for a bad week", escalation: "Just below warning" }[v] || v;
  if (path === "stress_test") return [v.loans_in_trouble !== false ? "loans in trouble daily" : null, v.rotation_sessions ? `all every ${v.rotation_sessions}` : null].filter(Boolean).join(" · ") || "on request";
  return String(v);
}
