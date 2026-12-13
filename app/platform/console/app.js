"use strict";
// CRI Control Centre. Every figure on screen comes from the platform API;
// nothing is computed or invented client-side beyond formatting.

const S = { key: null, who: null, tenant: null, tab: "loans", account: null, loan: null, market: "NGX" };
const COLORS = ["#4f8cff", "#2fb47c", "#e0a526", "#e5484d", "#b07cff", "#3cc7d6", "#ff6a3d"];

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $ = (id) => document.getElementById(id);
const fmt = (x, d = 0) => (x === null || x === undefined || Number.isNaN(x)) ? "—" :
  Number(x).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
const pct = (x, d = 1) => (x === null || x === undefined) ? "—" : (100 * x).toFixed(d) + "%";
const ago = (iso) => { if (!iso) return "—"; const s = (Date.now() - new Date(iso).getTime()) / 1000;
  return s < 90 ? `${Math.round(s)}s ago` : s < 5400 ? `${Math.round(s / 60)}m ago` : s < 172800 ? `${Math.round(s / 3600)}h ago` : `${Math.round(s / 86400)}d ago`; };
const pill = (v) => h("span", { class: `pill s-${String(v || "").toLowerCase()}` }, v ?? "—");
const uuid = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random());

async function api(path, opts = {}) {
  // API key (integration testing) or the HttpOnly Google sign-in session cookie.
  const headers = S.key ? { Authorization: `Bearer ${S.key}` } : { "X-CRI-Console": "1" };
  if (S.tenant && S.who && S.who.role === "admin" && !path.startsWith("/admin")) headers["X-CRI-Tenant"] = S.tenant;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (opts.method && opts.method !== "GET") headers["Idempotency-Key"] = opts.idem || uuid();
  const r = await fetch(path, { method: opts.method || "GET", headers, credentials: "same-origin",
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined });
  const text = await r.text();
  let data; try { data = JSON.parse(text); } catch { data = text; }
  if (!r.ok) throw new Error((data && data.detail) ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `HTTP ${r.status}`);
  return data;
}

function table(cols, rows, onClick) {
  return h("table", {},
    h("thead", {}, h("tr", {}, cols.map((c) => h("th", { class: c.n ? "n" : "" }, c.t)))),
    h("tbody", {}, rows.map((r) => h("tr", { class: onClick ? "click" : "", onclick: onClick ? () => onClick(r) : null },
      cols.map((c) => h("td", { class: c.n ? "n" : "" }, c.f ? c.f(r) : r[c.k]))))));
}
const card = (...kids) => h("div", { class: "card" }, ...kids);
const kpi = (label, value) => h("div", { class: "card kpi" }, h("div", { class: "v" }, value), h("div", { class: "l" }, label));
function errorBox(e) { return h("div", { class: "notice" }, `Could not load: ${e.message}`); }

function lineChart(series, { yfmt = (v) => fmt(v), title = "" } = {}) {
  // series: [{name, points:[{x: Date|string, y: number}]}]
  const W = 900, H = 220, P = { l: 70, r: 12, t: 16, b: 26 };
  const all = series.flatMap((s) => s.points.filter((p) => p.y !== null && p.y !== undefined && isFinite(p.y)));
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("class", "chart");
  if (!all.length) return h("div", { class: "muted" }, "No data yet.");
  const xs = all.map((p) => new Date(p.x).getTime()), ys = all.map((p) => p.y);
  let [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  if (x0 === x1) x1 = x0 + 1; if (y0 === y1) { y0 -= 1; y1 += 1; }
  const X = (t) => P.l + (t - x0) / (x1 - x0) * (W - P.l - P.r), Y = (v) => H - P.b - (v - y0) / (y1 - y0) * (H - P.t - P.b);
  const NS = "http://www.w3.org/2000/svg";
  for (let i = 0; i <= 4; i++) {
    const v = y0 + (y1 - y0) * i / 4, y = Y(v);
    const ln = document.createElementNS(NS, "line"); ln.setAttribute("x1", P.l); ln.setAttribute("x2", W - P.r);
    ln.setAttribute("y1", y); ln.setAttribute("y2", y); ln.setAttribute("stroke", "#2a313b"); svg.append(ln);
    const tx = document.createElementNS(NS, "text"); tx.setAttribute("x", P.l - 6); tx.setAttribute("y", y + 4);
    tx.setAttribute("text-anchor", "end"); tx.setAttribute("fill", "#8b95a3"); tx.setAttribute("font-size", "11"); tx.textContent = yfmt(v); svg.append(tx);
  }
  [x0, x1].forEach((t, i) => { const tx = document.createElementNS(NS, "text"); tx.setAttribute("x", i ? W - P.r : P.l);
    tx.setAttribute("y", H - 6); tx.setAttribute("text-anchor", i ? "end" : "start"); tx.setAttribute("fill", "#8b95a3");
    tx.setAttribute("font-size", "11"); tx.textContent = new Date(t).toISOString().slice(0, 10); svg.append(tx); });
  series.forEach((s, i) => {
    const pts = s.points.filter((p) => p.y !== null && p.y !== undefined && isFinite(p.y))
      .sort((a, b) => new Date(a.x) - new Date(b.x));
    if (!pts.length) return;
    const pl = document.createElementNS(NS, "polyline");
    pl.setAttribute("points", pts.map((p) => `${X(new Date(p.x).getTime())},${Y(p.y)}`).join(" "));
    pl.setAttribute("fill", "none"); pl.setAttribute("stroke", COLORS[i % COLORS.length]); pl.setAttribute("stroke-width", "2");
    svg.append(pl);
  });
  return h("div", {}, title ? h("div", { class: "small muted" }, title) : null, svg,
    h("div", { class: "legend" }, series.map((s, i) => h("span", {}, h("i", { style: `background:${COLORS[i % COLORS.length]}` }), s.name))));
}

// ---------------------------------------------------------------- tabs
const TABS = [
  ["loans", "Loans (RC2)", renderLoans],
  ["recs", "Recommendations", renderRecs],
  ["analyst", "Analyst", renderAnalyst],
  ["sandbox", "Sandbox", renderSandbox],
  ["intelligence", "Intelligence governance", renderIntelligence, true],
  ["overview", "Portfolios", renderOverview],
  ["account", "Account analysis", renderAccount],
  ["alerts", "Margin calls & advisories", renderAlerts],
  ["market", "Market data", renderMarket],
  ["models", "Model comparison", renderModels],
  ["candidate", "Candidate engine", renderCandidate],
  ["lab", "Lending Lab", renderLab, true],
  ["backtests", "Backtests", renderBacktests],
  ["policies", "Policies", renderPolicies],
  ["admin", "Tenants & access", renderAdmin, true],
  ["audit", "Audit trail", renderAudit],
  ["infra", "Infrastructure", renderInfra, true],
];

function renderNav() {
  const nav = $("nav"); nav.replaceChildren();
  for (const [id, label, , adminOnly] of TABS) {
    if (adminOnly && S.who.role !== "admin") continue;
    nav.append(h("button", { class: S.tab === id ? "active" : "", onclick: () => go(id) }, label));
  }
}
async function go(tab, account) {
  S.tab = tab; if (account) S.account = account; renderNav();
  const main = $("main"); main.replaceChildren(h("div", { class: "muted" }, "Loading…"));
  const fn = TABS.find((t) => t[0] === tab)[2];
  try { main.replaceChildren(await fn()); } catch (e) { main.replaceChildren(errorBox(e)); }
}

async function renderOverview() {
  const [accts, controls] = await Promise.all([api("/monitoring/accounts"), api("/platform/controls")]);
  const list = accts.accounts || [];
  const byState = {}; list.forEach((a) => { byState[a.last_margin_state || "unknown"] = (byState[a.last_margin_state || "unknown"] || 0) + 1; });
  const rows = await Promise.all(list.map(async (a) => {
    try { const full = await api(`/monitoring/accounts/${encodeURIComponent(a.account_ref)}`); return full.account || full; }
    catch { return a; }
  }));
  return h("div", {},
    h("h2", {}, `Portfolios — tenant ${S.tenant || S.who.tenant_id}`),
    h("div", { class: "grid" }, kpi("Monitored accounts", list.length),
      ...Object.entries(byState).map(([k, v]) => kpi(`State: ${k}`, v)),
      kpi("Lending", controls.controls.lending_enabled ? "ENABLED" : "disabled"),
      kpi("Liquidation execution", controls.controls.liquidation_execution_enabled ? "ENABLED" : "advisory only")),
    h("h3", {}, "Accounts"),
    table([
      { t: "Account", f: (r) => r.account_ref },
      { t: "State", f: (r) => pill(r.last_margin_state) },
      { t: "Collateral value", n: 1, f: (r) => fmt(r.last_evaluation?.portfolio_market_value) },
      { t: "Loan balance", n: 1, f: (r) => `${fmt(r.loan?.principal + (r.loan?.accrued_interest || 0) + (r.loan?.fees || 0), 2)} ${r.loan_currency || ""}` },
      { t: "Approved limit", n: 1, f: (r) => fmt(r.last_evaluation?.approved_credit_limit) },
      { t: "Available credit", n: 1, f: (r) => fmt(r.last_available_credit, 2) },
      { t: "LTV", n: 1, f: (r) => { const e = r.last_evaluation; return e && e.portfolio_market_value ? pct(e.current_outstanding_balance / e.portfolio_market_value) : "—"; } },
      { t: "Last checked", f: (r) => ago(r.last_checked_at) },
    ], rows, (r) => go("account", r.account_ref)));
}

async function renderAccount() {
  const list = (await api("/monitoring/accounts")).accounts || [];
  if (!S.account && list.length) S.account = list[0].account_ref;
  const pick = h("select", { onchange: (e) => go("account", e.target.value) },
    list.map((a) => h("option", { value: a.account_ref, selected: a.account_ref === S.account }, a.account_ref)));
  if (!S.account) return h("div", {}, h("h2", {}, "Account analysis"), h("p", { class: "muted" }, "No accounts."));
  const ref = encodeURIComponent(S.account);
  const [ex, sh, ev, hist] = await Promise.all([
    api(`/explain/accounts/${ref}`), api(`/shadow/accounts/${ref}`),
    api(`/monitoring/events?account_ref=${ref}&limit=30`), api(`/shadow/history/${ref}?limit=2000`)]);
  const x = ex.explanation;
  const histBy = {};
  (hist.history || []).forEach((r) => { if (!r.error) (histBy[r.model_id] = histBy[r.model_id] || []).push({ x: r.evaluated_at, y: r.approved_ltv ?? r.capacity_ltv }); });
  return h("div", {},
    h("div", { class: "row" }, h("h2", {}, "Account analysis"), pick, h("button", { class: "ghost", onclick: () => go("account") }, "Refresh")),
    h("div", { class: "grid" },
      kpi("Risk state (live)", pill(ex.risk_state)), kpi("Collateral value", fmt(ex.collateral_value, 2)),
      kpi("Loan balance", fmt(ex.loan_balance, 2)), kpi("Approved credit limit", fmt(ex.approved_credit, 2)),
      kpi("Available credit", fmt(ex.available_credit, 2)), kpi("Stressed recovery value", fmt(ex.estimated_recovery, 2)),
      kpi("Current / approved LTV", `${pct(x.current_ltv)} / ${pct(x.approved_ltv)}`),
      kpi("Recovery coverage", x.recovery_coverage_ratio === null ? "—" : `${fmt(x.recovery_coverage_ratio, 2)}×`)),
    h("h3", {}, `Why this limit and state (${ex.model_version})`),
    card(h("ul", { class: "reasons" }, (x.reasons || []).map((r) => h("li", {}, r))),
      h("div", { class: "small muted" }, ex.note)),
    h("h3", {}, "Asset risk and its drivers"),
    table([
      { t: "Asset", f: (r) => r.asset_id }, { t: "Value", n: 1, f: (r) => fmt(r.market_value, 2) },
      { t: "Base LTV", n: 1, f: (r) => pct(r.base_ltv, 0) }, { t: "Effective LTV", n: 1, f: (r) => pct(r.effective_ltv, 1) },
      { t: "Credit reduction", n: 1, f: (r) => fmt(r.credit_reduction_vs_base, 2) },
      { t: "Liquidation days", n: 1, f: (r) => fmt(r.liquidation_horizon_days, 1) },
      { t: "Slippage", n: 1, f: (r) => pct(r.estimated_slippage_rate, 2) },
      { t: "Drivers", f: (r) => [r.eligible ? "" : h("span", { class: "pill s-bad" }, `ineligible${r.data_unavailable_reason ? ": " + r.data_unavailable_reason : ""}`), (r.risk_drivers || []).join("; ")] },
      { t: "Adjustments", f: (r) => h("span", { class: "mono" }, Object.entries(r.adjustments || {}).filter(([, v]) => typeof v === "number" && Math.abs(v) > 1e-9).map(([k, v]) => `${k}=${Number(v).toFixed(4)}`).join("  ")) },
    ], x.assets || []),
    ex.proposed_liquidation && ex.proposed_liquidation.length ? h("div", {},
      h("h3", {}, "Liquidation advisory (not executed)"),
      table([{ t: "Instrument", k: "instrument" }, { t: "Quantity", n: 1, f: (r) => fmt(r.quantity, 2) },
        { t: "Expected net proceeds", n: 1, f: (r) => fmt(r.expected_net_proceeds, 2) }], ex.proposed_liquidation)) : null,
    h("h3", {}, "Shadow models on this account (latest run)"),
    table([
      { t: "Model", f: (r) => `${r.model_id}${r.role === "baseline" ? " (baseline)" : ""}` },
      { t: "Version", f: (r) => h("span", { class: "small mono" }, r.model_version) },
      { t: "State", f: (r) => r.error ? h("span", { class: "pill s-bad", title: r.error }, "error") : pill(r.risk_state) },
      { t: "Approved LTV", n: 1, f: (r) => pct(r.approved_ltv ?? (r.collateral_value ? r.approved_credit / r.collateral_value : null)) },
      { t: "Risk capacity LTV (uncapped)", n: 1, f: (r) => pct(r.uncapped_capacity_ltv) },
      { t: "Approved credit", n: 1, f: (r) => fmt(r.approved_credit, 0) },
      { t: "Est. recovery", n: 1, f: (r) => fmt(r.estimated_recovery, 0) },
      { t: "Proposed sale qty", n: 1, f: (r) => r.liquidation && r.liquidation.length ? r.liquidation.map((o) => `${fmt(o.quantity, 1)} ${String(o.instrument).split(":")[1] || o.instrument}`).join(", ") : "—" },
      { t: "Why", f: (r) => h("span", { class: "small" }, r.error || ((r.explanation && r.explanation.reasons) || []).slice(0, 2).join(" · ")) },
    ], sh.evaluations || []),
    (sh.disagreements || []).length ? card(h("div", { class: "small" }, h("b", {}, "Disagreements with baseline: "),
      sh.disagreements.map((d) => h("div", {}, `${d.model_id}: ${d.differences.join("; ")}`)))) : null,
    h("h3", {}, "Capacity LTV over time by model"),
    lineChart(Object.entries(histBy).map(([name, points]) => ({ name, points })), { yfmt: (v) => pct(v, 0) }),
    h("h3", {}, "Recent events"),
    table([{ t: "Time", f: (r) => ago(r.created_at) }, { t: "Type", f: (r) => r.event_type }, { t: "Severity", f: (r) => pill(r.severity) },
      { t: "Detail", f: (r) => h("span", { class: "small" }, r.reason || "") }], ev.events || []));
}

async function renderAlerts() {
  const [mc, lq, dl, rc] = await Promise.all([
    api("/monitoring/events?event_type=margin_call_triggered&limit=100"),
    api("/monitoring/events?event_type=liquidation_triggered&limit=100"),
    api("/webhooks/deliveries?limit=100"), api("/sandbox/webhook-receipts?limit=100").catch(() => ({ receipts: [] }))]);
  const evs = [...(mc.events || []), ...(lq.events || [])].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const st = {}; (dl.deliveries || []).forEach((d) => { st[d.status] = (st[d.status] || 0) + 1; });
  return h("div", {}, h("h2", {}, "Margin calls and liquidation advisories"),
    h("div", { class: "notice" }, "Liquidation is advisory only on this platform: webhooks carry advisory_only=true and execution_authorised=false; CRI places no orders."),
    h("div", { class: "grid" }, kpi("Margin-call events", (mc.events || []).length), kpi("Liquidation advisories", (lq.events || []).length),
      ...Object.entries(st).map(([k, v]) => kpi(`Webhooks ${k}`, v)), kpi("Receipts with valid signature", (rc.receipts || []).filter((r) => r.signature_valid).length)),
    h("h3", {}, "Events"),
    table([{ t: "Time", f: (r) => new Date(r.created_at).toISOString().replace("T", " ").slice(0, 19) }, { t: "Account", f: (r) => r.account_ref },
      { t: "Type", f: (r) => r.event_type }, { t: "Severity", f: (r) => pill(r.severity) },
      { t: "Detail", f: (r) => h("span", { class: "small" }, `${r.previous_margin_state || "—"} → ${r.new_margin_state || "—"}. ${r.reason || ""}`) }], evs,
      (r) => go("account", r.account_ref)),
    h("h3", {}, "Webhook deliveries"),
    table([{ t: "Created", f: (r) => ago(r.created_at) }, { t: "Event", f: (r) => h("span", { class: "mono" }, r.event_id) },
      { t: "Status", f: (r) => pill(r.status) }, { t: "Attempts", n: 1, k: "attempts" }, { t: "HTTP", n: 1, k: "last_status_code" },
      { t: "Error", f: (r) => r.last_error || "" }], dl.deliveries || []));
}

async function renderMarket() {
  const m = await api("/platform/market-data/status");
  let onb = null;
  if (S.who.role === "admin") { try { onb = await api("/admin/markets/onboarding"); } catch { onb = null; } }
  const stale = (m.quotes || []).filter((q) => q.age_hours > 30).length;
  return h("div", {}, h("h2", {}, "Market data freshness, coverage and provider health"),
    h("div", { class: "grid" }, kpi("Instruments", (m.quotes || []).length), kpi("Older than 30h", stale),
      kpi("Ingestion runs (last 48)", m.runs_last_48), kpi("Last run", ago(m.ingestion_runs?.[0]?.finished_at))),
    h("h3", {}, "Latest quotes"),
    table([{ t: "Instrument", f: (r) => r.stable_key }, { t: "Provider", k: "provider" }, { t: "Price", n: 1, f: (r) => fmt(r.price, 2) },
      { t: "Observed", f: (r) => r.observed_at?.slice(0, 19) }, { t: "Age (h)", n: 1, f: (r) => fmt(r.age_hours, 1) },
      { t: "Quality", n: 1, f: (r) => fmt(r.quality, 2) }, { t: "Vol 30d", n: 1, f: (r) => pct(r.volatility_30d) },
      { t: "ADV", n: 1, f: (r) => fmt(r.average_daily_volume) }, { t: "Warnings", f: (r) => h("span", { class: "small" }, (r.warnings || []).join(", ")) }], m.quotes || []),
    h("h3", {}, "Stored history (daily bars)"),
    table([{ t: "Instrument", k: "stable_key" }, { t: "Sessions", n: 1, k: "sessions" }, { t: "First", k: "first_bar" }, { t: "Last", k: "last_bar" },
      { t: "High/low reported", n: 1, f: (r) => `${fmt(r.ranges_reported)} / ${fmt(r.sessions)}` },
      { t: "Volume reported", n: 1, f: (r) => `${fmt(r.volumes_reported)} / ${fmt(r.sessions)}` }], m.coverage || []),
    onb ? h("div", {}, h("h3", {}, "Market onboarding validation (universal estimators; no market-specific model)"),
      ...Object.values(onb.markets || {}).map((mk) => card(
        h("div", { class: "row" }, h("b", {}, mk.market), pill(mk.decision === "usable" ? "ok" : mk.decision === "blocked" ? "bad" : "warning"),
          h("span", { class: "small muted" }, `${mk.decision} · ${mk.instruments_with_history}/${mk.instruments} instruments with history`)),
        table([{ t: "Check", k: "check" }, { t: "Result", f: (r) => pill(r.result === "recorded_only" ? "ok" : "warning") }, { t: "Detail", f: (r) => h("span", { class: "small" }, r.detail) }], mk.findings || [])))) : null,
    h("h3", {}, "Ingestion runs"),
    table([{ t: "Started", f: (r) => String(r.started_at).slice(0, 19) }, { t: "Instruments", n: 1, k: "instruments" }, { t: "Quotes", n: 1, k: "quotes_written" },
      { t: "Errors", f: (r) => { const e = JSON.parse(r.errors || "[]"); return e.length ? h("span", { class: "small" }, e.map((x) => `${x.instrument}: ${x.error}`).join("; ")) : pill("ok"); } }], m.ingestion_runs || []));
}

async function renderModels() {
  const [models, sum, dis] = await Promise.all([api("/shadow/models"), api("/shadow/summary?hours=168"), api("/shadow/disagreements")]);
  let findings = null;
  if (S.who.role === "admin") { try { findings = await api("/admin/research/findings"); } catch { findings = null; } }
  return h("div", {}, h("h2", {}, "Side-by-side model comparison (shadow mode)"),
    h("div", { class: "notice" }, `Baseline drives monitoring; candidates run in shadow and ${models.lending_effect}.`),
    table([{ t: "Model", f: (r) => r.model_id }, { t: "Description", f: (r) => h("span", { class: "small" }, models.descriptions[r.model_id] || "") }],
      models.models.map((m) => ({ model_id: m }))),
    h("h3", {}, `Last 7 days (${sum.runs} shadow runs)`),
    table([{ t: "Model", f: (r) => `${r.model_id}${r.role === "baseline" ? " (baseline)" : ""}` },
      { t: "Version", f: (r) => h("span", { class: "small mono" }, r.model_version) },
      { t: "Evaluations", n: 1, k: "evaluations" }, { t: "Errors", n: 1, k: "errors" },
      { t: "Margin-call frequency", n: 1, f: (r) => pct(r.margin_call_frequency) },
      { t: "Avg approved LTV", n: 1, f: (r) => pct(r.avg_approved_ltv) },
      { t: "Avg risk capacity LTV (uncapped)", n: 1, f: (r) => pct(r.avg_uncapped_capacity_ltv) },
      { t: "Avg recovery / collateral", n: 1, f: (r) => pct(r.avg_recovery_ratio) },
      { t: "Accounts disagreeing now", n: 1, k: "accounts_disagreeing_with_baseline_now" }], sum.models || []),
    h("h3", {}, "Current disagreements and their explanations"),
    table([{ t: "Account", k: "account_ref" }, { t: "Model", k: "model_id" },
      { t: "Differences", f: (r) => r.differences.join("; ") },
      { t: "Candidate says", f: (r) => h("span", { class: "small" }, (r.candidate_reasons || []).join(" · ")) },
      { t: "Baseline says", f: (r) => h("span", { class: "small" }, (r.baseline_reasons || []).slice(0, 2).join(" · ")) }],
      dis.disagreements || [], (r) => go("account", r.account_ref)),
    findings ? h("div", {}, h("h3", {}, "Historical research findings (repository: REAL_DATA_FINDINGS.md)"), h("pre", { class: "md" }, findings)) : null);
}


async function renderCandidate() {
  const accts = (await api("/monitoring/accounts")).accounts || [];
  if (!accts.length) return h("div", { class: "muted" }, "No monitored accounts.");
  const ref = S.account && accts.some((a) => a.account_ref === S.account) ? S.account : accts[0].account_ref;
  const sel = h("select", { onchange: (e) => { S.account = e.target.value; go("candidate"); } },
    accts.map((a) => h("option", { value: a.account_ref, selected: a.account_ref === ref }, a.account_ref)));
  const rows = (await api(`/shadow/accounts/${encodeURIComponent(ref)}`)).evaluations || [];
  const c = rows.find((r) => r.model_id === "candidate");
  const base = rows.find((r) => r.model_id === "baseline");
  const head = h("div", {}, h("h2", {}, "Candidate engine (shadow only — no lending effect)"),
    h("div", { class: "row" }, "Account", sel),
    h("div", { class: "notice" }, "Research defaults authorised for experimental use: margin call 99%, forced recovery 95%, origination headroom 95% over 5 sessions (first passage), early warning 90%, restoration to initial risk capacity. Client LTV ceilings apply independently. Not approved for customer lending."));
  if (!c || c.error) return h("div", {}, head, h("div", { class: "notice" }, c ? `Candidate error: ${c.error}` : "No candidate evaluation yet."));
  const x = c.explanation || {};
  const th = x.thresholds || {}, lt = x.threshold_ltv || {}, why = x.threshold_reasoning || {};
  const levels = [["initial_capacity", "Initial lending capacity"], ["early_warning", "Early warning"], ["margin_call", "Margin call"],
    ["forced_recovery", "Forced recovery"], ["restoration_target", "Restoration target"]];
  const p = x.parameters || {};
  return h("div", {}, head,
    h("div", { class: "row" },
      card(h("div", { class: "small muted" }, "Collateral"), h("div", {}, fmt(c.collateral_value))),
      card(h("div", { class: "small muted" }, "Balance"), h("div", {}, `${fmt(c.loan_balance)} (${pct(lt.current)})`)),
      card(h("div", { class: "small muted" }, "Candidate state"), pill(c.risk_state)),
      card(h("div", { class: "small muted" }, "Baseline state"), base ? pill(base.risk_state) : "—"),
      card(h("div", { class: "small muted" }, "Data"), h("div", {}, `${x.data_status || "—"}${x.deterioration ? ` · ${x.deterioration} deterioration` : ""}`)),
      card(h("div", { class: "small muted" }, "Evaluated"), h("div", { class: "small" }, `${ago(c.evaluated_at)} · ${c.model_version}`))),
    h("h3", {}, "Thresholds and their financial reasoning"),
    table([{ t: "Level", k: "label" }, { t: "Balance", n: 1, f: (r) => fmt(r.v) }, { t: "LTV", n: 1, f: (r) => pct(r.l) },
      { t: "Why", f: (r) => h("span", { class: "small" }, r.why || "") }],
      levels.map(([k, label]) => ({ label, v: th[k], l: lt[k], why: why[k] }))),
    h("div", { class: "small muted" }, `Client ceiling ${fmt(th.client_ceiling)} · uncapped risk capacity ${fmt(th.initial_capacity_uncapped)} · grace ${p.grace_sessions} · settlement ${p.settlement_sessions} sessions · obligation growth over the margin-call horizon ×${(p.interest?.growth_over_mc_horizon || 1).toFixed(5)}`),
    h("h3", {}, "Asset risk estimates and execution costs"),
    table([{ t: "Instrument", k: "key" }, { t: "Sessions", n: 1, k: "sessions" }, { t: "Eff. obs.", n: 1, k: "effective_observations" },
      { t: "Annual vol used", n: 1, f: (r) => pct(r.annual_vol_used) }, { t: "Own weight", n: 1, f: (r) => pct(r.pooling_weight_own, 0) },
      { t: "Tail weight", n: 1, f: (r) => pct(r.empirical_tail_weight, 0) }, { t: "Var. ratio", n: 1, f: (r) => (r.variance_ratio || 0).toFixed(2) },
      { t: "Spread", n: 1, f: (r) => pct(r.spread, 2) }, { t: "ADV (shares)", n: 1, f: (r) => fmt(r.adv_shares) },
      { t: "Data quality", n: 1, f: (r) => (r.data_quality || 0).toFixed(2) }, { t: "Lending value", f: (r) => pill(r.eligible_for_lending_value ? "ok" : "bad") },
      { t: "Notes", f: (r) => h("span", { class: "small" }, (r.reasons || []).slice(0, 3).join(" · ")) }], x.instruments || []),
    table([{ t: "Holding", k: "asset_id" }, { t: "Value", n: 1, f: (r) => fmt(r.market_value) },
      { t: "Participation", n: 1, f: (r) => pct(r.participation_rate) }, { t: "Spread + fee cost", n: 1, f: (r) => pct(r.execution_cost_rate, 2) },
      { t: "Sellable", f: (r) => pill(r.sellable ? "ok" : "bad") }, { t: "Data", k: "data_status" }], x.assets || []),
    h("div", { class: "small muted" }, `Scenario liquidity: ${JSON.stringify(p.scenario_liquidity || {})}. Provenance: ${JSON.stringify(p.provenance || {})}`),
    x.recovery_plan ? h("div", {}, h("h3", {}, "Advisory recovery plan (never executed)"),
      table([{ t: "Instrument", k: "instrument_key" }, { t: "Quantity", n: 1, f: (r) => fmt(r.quantity) },
        { t: "Sessions", n: 1, k: "execution_observations" }, { t: "Expected net", n: 1, f: (r) => fmt(r.expected_net_proceeds) },
        { t: "Costs", n: 1, f: (r) => fmt(r.expected_execution_costs) }], x.recovery_plan.orders || []),
      h("div", { class: "small muted" }, `Cure amount ${fmt(x.cure_amount)} · residual after plan ${fmt(x.recovery_plan.projected_residual_obligation)} · restores: ${x.recovery_plan.restores_safety_standard}`)) : null,
    h("h3", {}, "Reasons"), h("ul", {}, (x.reasons || []).map((r) => h("li", { class: "small" }, r))));
}

async function renderBacktests() {
  const [accts, list, models] = await Promise.all([api("/monitoring/accounts"), api("/backtests"), api("/shadow/models")]);
  const acct = h("select", {}, (accts.accounts || []).map((a) => h("option", { value: a.account_ref }, a.account_ref)));
  const boxes = models.models.map((m) => h("label", { class: "small" }, h("input", { type: "checkbox", value: m, checked: m !== "C_balanced" }), ` ${m}`));
  const step = h("input", { type: "number", min: 1, max: 21, value: 5, style: "width:70px" });
  const msg = h("span", { class: "small muted" });
  const start = async () => {
    msg.textContent = "Submitting…";
    try {
      const r = await api("/backtests", { method: "POST", body: { account_ref: acct.value, step: Number(step.value),
        models: boxes.map((b) => b.querySelector("input")).filter((i) => i.checked).map((i) => i.value) } });
      msg.textContent = `Queued ${r.run_id}${r.execution ? " (Cloud Run job started)" : ""}`; setTimeout(() => go("backtests"), 1500);
    } catch (e) { msg.textContent = e.message; }
  };
  const detail = h("div");
  const show = async (r) => {
    const b = await api(`/backtests/${r.run_id}`);
    if (r.kind === "lifecycle") {
      const v = b.summary?.variants || {};
      detail.replaceChildren(h("h3", {}, `Lifecycle validation ${b.run_id} — ${b.account_ref}`),
        r.excluded ? h("div", { class: "notice" }, `Excluded from summaries: ${r.excluded_reason}`) : null,
        b.error ? h("div", { class: "notice" }, b.error) : null,
        h("div", { class: "small muted" }, `${b.summary?.cohorts ?? 0} matched cohorts (${(b.summary?.effective_independent_cohorts ?? 0).toFixed(1)} effectively independent), window ${(b.summary?.window || []).join(" → ")}. Observed bars; common random numbers across variants.`),
        table([{ t: "Variant", k: "n" }, { t: "Loans", n: 1, k: "loans" },
          { t: "P(loss)", n: 1, f: (x) => pct(x.loss_probability ?? (x.loans_with_loss / x.loans), 1) },
          { t: "Expected loss", n: 1, f: (x) => pct(x.expected_loss ?? x.loss_rate, 3) },
          { t: "Margin calls / loan", n: 1, f: (x) => (x.margin_calls_per_loan || 0).toFixed(2) },
          { t: "Liquidation freq.", n: 1, f: (x) => pct(x.liquidation_frequency) },
          { t: "Unnecessary", n: 1, f: (x) => pct(x.unnecessary_liquidation_share) },
          { t: "Exec. cost", n: 1, f: (x) => pct(x.borrower_execution_cost_share, 2) },
          { t: "Time restricted", n: 1, f: (x) => pct(x.time_restricted) }], Object.keys(v).map((n) => ({ n, ...v[n] }))));
      return;
    }
    const series = b.series || [];
    const ms = Object.keys(b.summary?.models || {});
    detail.replaceChildren(h("h3", {}, `Backtest ${b.run_id} — ${b.account_ref}`),
      b.error ? h("div", { class: "notice" }, b.error) : null,
      b.summary ? table([{ t: "Model", k: "m" }, { t: "Evaluations", n: 1, k: "evaluations" },
        { t: "Margin-call share", n: 1, f: (x) => pct(x.margin_call_share) }, { t: "First margin call", f: (x) => x.first_margin_call || "—" },
        { t: "State changes", n: 1, k: "state_changes" }, { t: "Mean capacity LTV", n: 1, f: (x) => pct(x.mean_capacity_ltv) },
        { t: "Min available credit", n: 1, f: (x) => fmt(x.min_available_credit) }],
        ms.map((m) => ({ m, ...b.summary.models[m] }))) : null,
      b.summary ? h("div", { class: "small muted" }, `Window ${b.summary.window?.join(" → ")}, every ${b.summary.step} sessions, ${b.summary.sessions} stored sessions.`) : null,
      lineChart(ms.map((m) => ({ name: m, points: series.map((p) => ({ x: p.date, y: p[m]?.capacity_ltv })) })), { yfmt: (v) => pct(v, 0), title: "Capacity LTV by model" }),
      lineChart([{ name: "LTV (loan / collateral)", points: series.map((p) => { const q = p[ms[0]]; return { x: p.date, y: q && q.collateral_value ? q.loan / q.collateral_value : null }; }) }],
        { yfmt: (v) => pct(v, 0), title: "Portfolio LTV over the window" }));
  };
  return h("div", {}, h("h2", {}, "Historical backtesting"),
    card(h("div", { class: "row" }, "Account", acct, "Every", step, "sessions", ...boxes, h("button", { onclick: start }, "Run backtest"), msg),
      h("div", { class: "small muted" }, "Replays stored daily bars; each decision uses only bars up to its date. Runs as the cri-backtest Cloud Run job.")),
    ...[["decision", "Historical decision replay", "What each model would have decided on past dates for a fixed loan. Not a loan outcome."],
      ["lifecycle", "Loan lifecycle validation", "Matched loans run to maturity with interest, interventions, execution, settlement and recovery."]].map(([k, title, note]) =>
      h("div", {}, h("h3", {}, title), h("div", { class: "small muted" }, note),
        table([{ t: "Created", f: (r) => ago(r.created_at) }, { t: "Account", k: "account_ref" }, { t: "Models", f: (r) => r.models.join(", ") },
          { t: "Status", f: (r) => pill(r.excluded ? "excluded" : r.status) }, { t: "Requested by", f: (r) => h("span", { class: "small mono" }, r.requested_by) },
          { t: "Note", f: (r) => h("span", { class: "small" }, r.excluded ? `excluded: ${r.excluded_reason}` : (r.error || "").slice(0, 120)) }],
          (list.backtests || []).filter((r) => (r.kind || "decision") === k), show))),
    detail);
}

async function renderPolicies() {
  const p = await api("/policies");
  const id = h("input", { placeholder: "policy id", value: "standard" });
  const body = h("textarea", {}, JSON.stringify({ base_ltv: { listed_equity: 0.5, etf: 0.6 }, max_participation_rate: 0.1 }, null, 2));
  const msg = h("span", { class: "small muted" });
  const create = async () => { try { const b = JSON.parse(body.value);
    const r = await api("/policies", { method: "POST", body: { policy_id: id.value, body: b } });
    msg.textContent = `Created ${r.policy_id} v${r.version} (draft)`; setTimeout(() => go("policies"), 800); } catch (e) { msg.textContent = e.message; } };
  const approve = async (r) => {
    if (S.who.role !== "admin") return;
    const reason = window.prompt(`Approve ${r.policy_id} v${r.version}? Reason (min 10 characters):`); if (!reason) return;
    try { await api(`/admin/policies/${encodeURIComponent(S.tenant || S.who.tenant_id)}/${encodeURIComponent(r.policy_id)}/${r.version}/approve`, { method: "POST", body: { value: true, reason } }); go("policies"); }
    catch (e) { window.alert(e.message); }
  };
  let guide = null; try { guide = await api("/product/policy-guide"); } catch { guide = null; }
  const rec = guide && guide.recovery_target;
  const recBox = rec ? h("div", { "data-panel": "recovery-choice" }, h("h3", {}, rec.question),
    ...rec.options.map((o) => h("label", { class: "card small" },
      h("input", { type: "radio", name: "recovery_target", value: o.value, checked: o.value === rec.default,
        onchange: () => { try { const b = JSON.parse(body.value); b.recovery_target = o.value; body.value = JSON.stringify(b, null, 2); } catch { /* keep text */ } } }),
      h("b", {}, " " + o.label), h("div", {}, o.meaning), h("div", { class: "muted" }, "On real crashes: " + o.on_real_crashes),
      h("div", { class: "muted" }, "Choose this if: " + o.choose_if)))) : null;
  return h("div", {}, h("h2", {}, "Lending policy versions"),
    h("div", { class: "notice" }, "Policies are client ceilings and controls. Versions are immutable; approval requires a Tiva administrator who did not author the version."),
    recBox,
    table([{ t: "Policy", k: "policy_id" }, { t: "Version", n: 1, k: "version" }, { t: "Status", f: (r) => pill(r.status) },
      { t: "Created by", f: (r) => h("span", { class: "small mono" }, r.created_by) }, { t: "Approved by", f: (r) => r.approved_by || "—" },
      { t: "Body", f: (r) => h("span", { class: "mono" }, JSON.stringify(r.body)) },
      { t: "", f: (r) => S.who.role === "admin" && r.status === "draft" ? h("button", { class: "ghost", onclick: (e) => { e.stopPropagation(); approve(r); } }, "Approve…") : "" }],
      p.policies || []),
    h("h3", {}, "New version"), card(h("div", { class: "row" }, id, h("button", { onclick: create }, "Create draft version"), msg), body));
}

async function renderAdmin() {
  const [t, c] = await Promise.all([api("/admin/tenants"), api("/platform/controls")]);
  const out = h("div", { class: "small mono" });
  const tid = h("input", { placeholder: "tenant-id" }), tname = h("input", { placeholder: "Name" });
  const kind = h("select", {}, h("option", { value: "sandbox" }, "sandbox"), h("option", { value: "client" }, "client"));
  const create = async () => { try { const r = await api("/admin/tenants", { method: "POST", body: { tenant_id: tid.value, name: tname.value, kind: kind.value } });
    out.textContent = `Created ${r.tenant_id}. Initial client key (shown once): ${r.api_key}`; } catch (e) { out.textContent = e.message; } };
  const issue = async (r) => { const role = window.prompt("Role for new key (client | readonly | admin):", "readonly"); if (!role) return;
    try { const k = await api(`/admin/tenants/${encodeURIComponent(r.tenant_id)}/keys`, { method: "POST", body: { role, label: "control-centre" } });
      out.textContent = `New ${k.role} key for ${r.tenant_id} (shown once): ${k.api_key}  [${k.key_id}]`; } catch (e) { out.textContent = e.message; } };
  const revokeId = h("input", { placeholder: "key_..." });
  const revoke = async () => { try { await api(`/admin/keys/${encodeURIComponent(revokeId.value)}`, { method: "DELETE" }); out.textContent = `Revoked ${revokeId.value}`; } catch (e) { out.textContent = e.message; } };
  const toggle = async (key, value) => { const reason = window.prompt(`Set ${key} = ${value}. Reason (min 10 characters):`); if (!reason) return;
    try { await api(`/admin/controls/${key}`, { method: "PUT", body: { value, reason } }); go("admin"); } catch (e) { window.alert(e.message); } };
  // Lombard members: institution staff who sign in to Lombard with Google.
  const inst = (t.tenants || []).filter((x) => x.kind !== "internal");
  const mTenant = h("select", {}, ...inst.map((x) => h("option", { value: x.tenant_id }, `${x.tenant_id} (${x.kind})`)));
  const mEmail = h("input", { placeholder: "person@institution.com", type: "email" }), mName = h("input", { placeholder: "Full name" });
  const mAccess = h("select", {}, h("option", { value: "operator" }, "operator"), h("option", { value: "approver" }, "approver"), h("option", { value: "viewer" }, "viewer"));
  const mOut = h("div", { class: "small mono" }), mList = h("div");
  const loadMembers = async () => {
    if (!mTenant.value) { mList.replaceChildren(h("div", { class: "small muted" }, "Create an institution tenant first.")); return; }
    try {
      const r = await api(`/admin/tenants/${encodeURIComponent(mTenant.value)}/members`);
      mList.replaceChildren(table([{ t: "Name", k: "display_name" }, { t: "Email", k: "email" }, { t: "Access", k: "access" }, { t: "Status", f: (m) => pill(m.status === "active" ? "ok" : "bad") },
        { t: "Last sign-in", f: (m) => m.last_signin_at ? String(m.last_signin_at).slice(0, 16).replace("T", " ") : "—" },
        { t: "", f: (m) => m.status === "active" ? h("button", { class: "ghost", onclick: async () => {
          if (!window.confirm(`Remove ${m.email} from ${mTenant.value}? Their Lombard access ends at once.`)) return;
          try { await api(`/admin/tenants/${encodeURIComponent(mTenant.value)}/members/${encodeURIComponent(m.email)}`, { method: "DELETE" }); loadMembers(); } catch (e) { mOut.textContent = e.message; } } }, "Remove") : "" }],
        r.members || []));
    } catch (e) { mList.replaceChildren(h("div", { class: "small" }, e.message)); }
  };
  const addMember = async () => {
    try { await api(`/admin/tenants/${encodeURIComponent(mTenant.value)}/members`, { method: "POST", body: { email: mEmail.value, display_name: mName.value, access: mAccess.value } });
      mOut.textContent = `${mEmail.value} can now sign in to Lombard with Google.`; mEmail.value = ""; mName.value = ""; loadMembers(); } catch (e) { mOut.textContent = e.message; } };
  mTenant.addEventListener("change", loadMembers);
  setTimeout(loadMembers);
  const membersSection = [h("h3", {}, "Lombard members (Google sign-in)"),
    card(h("div", { class: "row" }, mTenant, mEmail, mName, mAccess, h("button", { onclick: addMember }, "Add member")), mOut, mList),
    h("div", { class: "small muted" }, "Members sign in at /lombard with their Google account. Operators assess and book; approvers also approve policies and sales; viewers read. Changing access applies at once; removal ends every session.")];
  return h("div", {}, h("h2", {}, "Tenants, access and controls"),
    h("h3", {}, "Platform controls"),
    table([{ t: "Control", k: "k" }, { t: "Effective", f: (r) => pill(String(r.v)) },
      { t: "", f: (r) => typeof r.v === "boolean" ? h("button", { class: "ghost", onclick: () => toggle(r.k, !r.v) }, r.v ? "Turn off…" : "Turn on…") : "" }],
      Object.entries(c.controls).map(([k, v]) => ({ k, v }))),
    h("div", { class: "small muted" }, `Deployment permits: lending=${c.deployment_permits.lending}, liquidation execution=${c.deployment_permits.liquidation_execution}. Enabling either control needs the permit, which only an approved infrastructure change can set.`),
    h("h3", {}, "Tenants"),
    table([{ t: "Tenant", k: "tenant_id" }, { t: "Name", k: "name" }, { t: "Kind", k: "kind" }, { t: "Status", f: (r) => pill(r.status === "active" ? "ok" : "bad") },
      { t: "Created", f: (r) => String(r.created_at).slice(0, 10) }, { t: "", f: (r) => h("button", { class: "ghost", onclick: () => issue(r) }, "Issue key…") }], t.tenants || []),
    h("h3", {}, "Create tenant"), card(h("div", { class: "row" }, tid, tname, kind, h("button", { onclick: create }, "Create")),
      h("div", { class: "row" }, revokeId, h("button", { class: "ghost", onclick: revoke }, "Revoke key")), out),
    ...membersSection);
}

async function renderAudit() {
  const admin = S.who.role === "admin";
  const [tenantAudit, verify, opAudit, opVerify] = await Promise.all([
    api("/platform/audit?limit=100"), api("/platform/audit/verify"),
    admin ? api("/admin/audit?tenant_id=*&limit=100") : Promise.resolve(null),
    admin ? api("/admin/audit/verify?tenant_id=*") : Promise.resolve(null)]);
  const rows = (x) => table([{ t: "Time", f: (r) => String(r.created_at).slice(0, 19) }, { t: "Actor", f: (r) => h("span", { class: "small mono" }, r.actor) },
    { t: "Action", k: "action" }, { t: "Payload", f: (r) => h("span", { class: "mono" }, JSON.stringify(r.payload).slice(0, 220)) },
    { t: "Hash", f: (r) => h("span", { class: "mono small" }, String(r.record_hash).slice(0, 12)) }], x.records || []);
  return h("div", {}, h("h2", {}, "Audit trail"),
    h("div", { class: "grid" }, kpi(`Tenant chain (${verify.records} records)`, verify.valid ? "valid" : "BROKEN"),
      opVerify ? kpi(`Operator chain (${opVerify.records} records)`, opVerify.valid ? "valid" : "BROKEN") : null),
    h("h3", {}, "Tenant records"), rows(tenantAudit), opAudit ? h("div", {}, h("h3", {}, "Operator records"), rows(opAudit)) : null);
}

async function renderInfra() {
  const [inf, ops, drills] = await Promise.all([api("/admin/infrastructure"), api("/admin/operations"), api("/admin/drills")]);
  if (!inf.available) return h("div", {}, h("h2", {}, "Infrastructure"), h("p", {}, inf.reason));
  return h("div", {}, h("h2", {}, `Infrastructure — ${inf.project} (${inf.region})`),
    h("div", { class: "grid" }, kpi("Open alerts", (inf.open_alerts || []).length), kpi("Alert policies", (inf.alert_policies || []).length),
      kpi("Webhook backlog", (ops.webhook_backlog || []).filter((b) => b.status === "pending").reduce((a, b) => a + b.n, 0))),
    ["services_error", "jobs_error", "schedules_error", "monitoring_error"].filter((k) => inf[k]).map((k) => h("div", { class: "notice" }, `${k}: ${inf[k]}`)),
    h("h3", {}, "Cloud Run services"),
    table([{ t: "Service", k: "name" }, { t: "Serving", f: (r) => r.traffic.map((t) => `${t.revision} ${t.percent ?? ""}%${t.tag ? " [" + t.tag + "]" : ""}`).join(", ") },
      { t: "Conditions", f: (r) => r.conditions.map((c) => `${c.type}:${c.state}`).join(" ") }, { t: "Updated", f: (r) => ago(r.update_time) }], inf.services || []),
    h("h3", {}, "Scheduled operations"),
    table([{ t: "Job", k: "name" }, { t: "Schedule", k: "schedule" }, { t: "State", k: "state" }, { t: "Last attempt", f: (r) => ago(r.last_attempt) },
      { t: "Last status", f: (r) => pill(r.status_code ? "failed" : "ok") }], inf.schedules || []),
    h("h3", {}, "Cloud Run jobs"),
    table([{ t: "Job", k: "name" }, { t: "Latest execution", f: (r) => h("span", { class: "mono small" }, r.latest_execution) },
      { t: "Completed", f: (r) => ago(r.latest_completion) }, { t: "Status", f: (r) => r.latest_status || "—" }], inf.jobs || []),
    h("h3", {}, "Operational drills (recorded evidence)"),
    table([{ t: "Recorded", f: (r) => String(r.recorded_at).slice(0, 19) }, { t: "Drill", k: "kind" },
      { t: "Result", f: (r) => pill(r.passed === null ? "—" : r.passed ? "ok" : "bad") }, { t: "Source", f: (r) => h("span", { class: "small" }, r.source) },
      { t: "Detail", f: (r) => h("span", { class: "mono" }, JSON.stringify(r.result).slice(0, 260)) }], drills.drills || []),
    h("h3", {}, "Alert policies"),
    table([{ t: "Policy", k: "name" }, { t: "Enabled", f: (r) => pill(r.enabled ? "ok" : "bad") }], inf.alert_policies || []),
    (inf.open_alerts || []).length ? h("div", {}, h("h3", {}, "Open alerts"), table([{ t: "Policy", k: "policy" }, { t: "Opened", f: (r) => ago(r.opened) }], inf.open_alerts)) : null);
}

// ---------------------------------------------------------------- Lending Lab
// Advisory research workspace on the actual engines (/admin/lab/*). Every figure is
// returned by the engine; the console only formats it.
const L = { meta: null, inst: {}, market: "NGX", positions: [{ symbol: "GTCO", market_value: 50000000 }],
  as_of: "2026-07-07", volume: "observed_only", methods: ["rc1", "rc2", "fixed_regT_50"], paths: 1000, seed: "",
  contract: { template: "one_year_capitalised" }, policy: {}, out: null, att: null, sens: null, busy: false, err: null };

const LAB_CONTRACT = [
  ["annual_rate", "Annual interest rate (0.25 = 25%)"], ["tenor_days", "Loan duration (days)"],
  ["interest_treatment", "Interest treatment"], ["accrual_period_days", "Accrual / servicing period (days)"],
  ["servicing_reliability", "Share of scheduled payments made (0–1)"], ["upfront_fee_rate", "Up-front fee (0.01 = 1%)"],
  ["fee_financed", "Fee financed into the loan"], ["periodic_fee_rate", "Periodic fee, annual"],
  ["amortisation", "Principal repayment"], ["margin_call_grace_sessions", "Margin-call grace (sessions)"],
  ["liquidation_delay_sessions", "Execution delay (sessions)"], ["settlement_days", "Settlement (sessions)"],
  ["cure_probability", "Borrower cure probability (lifecycle only)"], ["refinancing_allowed", "Refinancing allowed (lifecycle only)"]];
const LAB_POLICY = [["listed_equity_ltv", "Institutional ceiling, listed equity"], ["etf_ltv", "Institutional ceiling, ETFs"], ["crypto_ltv", "Institutional ceiling, crypto"],
  ["portfolio_cap", "Portfolio LTV cap"], ["max_participation_rate", "Max participation in daily volume"],
  ["capacity_utilisation", "Capacity utilisation buffer"],
  ["lifetime_el_budget", "Lifetime expected-loss budget (share of obligation)"],
  ["max_intervention_probability_term", "Max probability of a margin call within the term (blank: none)"]];
const METHOD_LABEL = { rc1: "RC1 (frozen)", rc2: "RC2 candidate", rc2_no_liquidity_rescale: "RC2, no liquidity rescale (diagnostic)",
  fixed_regT_50: "Reg T 50%", fixed_tims_80: "TIMS 80%", fixed_basel_main: "Basel main index", fixed_basel_other: "Basel other listed" };

function labRequest(extra = {}) {
  const contract = Object.fromEntries(Object.entries(L.contract).filter(([, v]) => v !== "" && v !== null && v !== undefined));
  const policy = Object.fromEntries(Object.entries(L.policy).filter(([, v]) => v !== "" && v !== null && v !== undefined));
  return { market: L.market, as_of: L.as_of || "latest", volume_assumption: L.volume, n_paths: Number(L.paths),
    seed: L.seed === "" ? null : Number(L.seed), methods: L.methods,
    positions: L.positions.filter((p) => p.symbol).map((p) => p.quantity ? { symbol: p.symbol, quantity: Number(p.quantity) }
      : { symbol: p.symbol, market_value: Number(p.market_value) }), contract, policy, ...extra };
}

async function labRun(kind, extra) {
  L.busy = kind; L.err = null; go("lab");
  try {
    const r = await api(`/admin/lab/${kind}`, { method: "POST", body: labRequest(extra) });
    if (kind === "evaluate") { L.out = r; L.att = null; L.sens = null; }
    if (kind === "attribution") L.att = r;
    if (kind === "sensitivity") L.sens = r;
  } catch (e) { L.err = e.message; }
  L.busy = false; go("lab");
}

function field(label, input) { return h("label", { class: "lab-field" }, h("span", { class: "small muted" }, label), input); }
function numIn(obj, k, step = "any") {
  return h("input", { type: "number", step, value: obj[k] ?? "", onchange: (e) => { obj[k] = e.target.value === "" ? "" : Number(e.target.value); } });
}

async function renderLab() {
  if (!L.meta) L.meta = await api("/admin/lab/meta");
  if (!L.inst[L.market]) L.inst[L.market] = (await api(`/admin/lab/instruments/${L.market}`)).instruments || [];
  const M = L.meta, mk = M.markets[L.market], syms = L.inst[L.market].map((i) => i.symbol);
  const defaults = M.contract_defaults, pdef = M.lender_policy_defaults;
  const setMarket = (m) => { L.market = m; L.positions = [{ symbol: M.markets[m].presets.single[0], market_value: M.markets[m].sizes[2] }];
    L.out = L.att = L.sens = null; go("lab"); };
  const posRows = L.positions.map((p, i) => h("div", { class: "row" },
    h("select", { onchange: (e) => { p.symbol = e.target.value; } }, syms.map((s) => h("option", { value: s, selected: s === p.symbol }, s))),
    h("input", { type: "number", step: "any", placeholder: `market value (${mk.currency})`, value: p.market_value ?? "",
      onchange: (e) => { p.market_value = e.target.value; p.quantity = ""; } }),
    h("span", { class: "small muted" }, "or"),
    h("input", { type: "number", step: "any", placeholder: "quantity", value: p.quantity ?? "",
      onchange: (e) => { p.quantity = e.target.value; } }),
    h("button", { class: "ghost", onclick: () => { L.positions.splice(i, 1); go("lab"); } }, "Remove")));
  const presets = h("div", { class: "row small" }, "Presets:",
    mk.presets.single.map((s) => h("button", { class: "ghost", onclick: () => { L.positions = [{ symbol: s, market_value: (L.positions[0] || {}).market_value || mk.sizes[2] }]; go("lab"); } }, s)),
    Object.entries(mk.presets.portfolios).map(([n, w]) => h("button", { class: "ghost", onclick: () => {
      const tot = L.positions.reduce((a, p) => a + Number(p.market_value || 0), 0) || mk.sizes[2];
      L.positions = Object.entries(w).map(([s, x]) => ({ symbol: s, market_value: tot * x })); go("lab"); } }, `portfolio: ${n}`)));
  const sizes = h("div", { class: "row small" }, "Total size:", mk.sizes.map((v) => h("button", { class: "ghost", onclick: () => {
    const tot = L.positions.reduce((a, p) => a + Number(p.market_value || 0), 0) || 1;
    L.positions = L.positions.map((p) => ({ symbol: p.symbol, market_value: Number(p.market_value || 0) / tot * v })); go("lab"); } }, fmt(v))));
  const cFields = LAB_CONTRACT.map(([k, label]) => {
    if (k === "interest_treatment") return field(label, h("select", { onchange: (e) => { L.contract[k] = e.target.value; } },
      h("option", { value: "" }, `(template / default: ${defaults[k]})`), M.interest_treatments.map((t) => h("option", { value: t, selected: L.contract[k] === t }, t))));
    if (k === "amortisation") return field(label, h("select", { onchange: (e) => { L.contract[k] = e.target.value; } },
      ["", "bullet", "linear"].map((t) => h("option", { value: t, selected: (L.contract[k] || "") === t }, t || `(default: ${defaults[k]})`))));
    if (k === "fee_financed" || k === "refinancing_allowed") return field(label, h("select", { onchange: (e) => { L.contract[k] = e.target.value === "" ? "" : e.target.value === "true"; } },
      ["", "true", "false"].map((t) => h("option", { value: t, selected: String(L.contract[k] ?? "") === t }, t || `(default: ${defaults[k]})`))));
    const inp = numIn(L.contract, k); inp.placeholder = `default ${defaults[k]}`; return field(label, inp);
  });
  const pFields = LAB_POLICY.map(([k, label]) => { const inp = numIn(L.policy, k); inp.placeholder = `default ${pdef[k]}`; return field(label, inp); });
  const methods = h("div", { class: "row" }, M.methods.map((m) => h("label", { class: "small" },
    h("input", { type: "checkbox", checked: L.methods.includes(m), onchange: (e) => {
      L.methods = e.target.checked ? [...L.methods, m] : L.methods.filter((x) => x !== m); } }), " ", METHOD_LABEL[m] || m)));
  const form = card(
    h("div", { class: "row" }, field("Market", h("select", { onchange: (e) => setMarket(e.target.value) },
      Object.keys(M.markets).map((m) => h("option", { value: m, selected: m === L.market }, m)))),
      field("Decision date (point in time)", h("input", { type: "text", value: L.as_of, placeholder: "YYYY-MM-DD or latest", onchange: (e) => { L.as_of = e.target.value.trim(); } })),
      field("Missing-volume treatment", h("select", { onchange: (e) => { L.volume = e.target.value; } },
        [["observed_only", "Observed volume only (evidence)"], ["assume_10d", "Scenario: missing volume sells in 10 sessions at 10%"],
          ["assume_20d", "Scenario: missing volume sells in 20 sessions at 10%"], ["assume_60d", "Scenario: missing volume sells in 60 sessions at 10%"]].map(([v, t]) => h("option", { value: v, selected: v === L.volume }, t)))),
      field("Scenario paths", numIn(L, "paths", 100)), field("Seed (blank: derived from inputs)", h("input", { type: "number", value: L.seed, onchange: (e) => { L.seed = e.target.value; } }))),
    h("h3", {}, "Collateral"), posRows, h("div", { class: "row" }, h("button", { class: "ghost", onclick: () => { L.positions.push({ symbol: syms[0], market_value: mk.sizes[2] }); go("lab"); } }, "Add security")),
    presets, sizes,
    h("h3", {}, "Lending contract"),
    h("div", { class: "row" }, field("Template", h("select", { onchange: (e) => { L.contract = e.target.value ? { template: e.target.value } : {}; go("lab"); } },
      h("option", { value: "" }, "(none)"), Object.keys(M.contract_templates).map((t) => h("option", { value: t, selected: L.contract.template === t }, t))))),
    h("div", { class: "lab-grid" }, cFields),
    h("h3", {}, "Institutional policy (lender limits, independent of risk capacity)"), h("div", { class: "lab-grid" }, pFields),
    h("h3", {}, "Methodologies"), methods,
    h("div", { class: "row" },
      h("button", { disabled: !!L.busy, onclick: () => labRun("evaluate") }, L.busy === "evaluate" ? "Evaluating…" : "Run assessment"),
      h("span", { class: "small muted" }, "Typical run: a few seconds per methodology at 1,000 paths.")));
  const effects = h("details", {}, h("summary", { class: "small" }, "Which inputs affect which result"),
    h("ul", {}, M.input_effects.map((x) => h("li", { class: "small" }, h("b", {}, x.input), ": ", x.effect))));
  return h("div", {}, h("h2", {}, "Lending Lab"),
    h("div", { class: "notice" }, `${M.status}. RC1 is frozen; RC2 is an unapproved research candidate. Data: ${L.market} examined dataset ${mk.dataset}.`),
    form, effects, L.err ? h("div", { class: "notice" }, `Error: ${L.err}`) : null,
    v3Panel(),
    L.out ? labResults(L.out) : null, L.out ? labTools() : null,
    L.att ? labAttribution(L.att) : null, L.sens ? labSensitivity(L.sens) : null);
}

function labResults(out) {
  const R = out.results || [], ok = R.filter((r) => !r.error);
  const P = out.position || {};
  const pm = (r, h_) => { const x = r.intervention || {}; const p = x.p_margin_call_within || x.p_rule_maintenance_call_within || {}; return pct(p[h_]); };
  const rows = [
    ["Evidence basis", (r) => r.evidence_basis || "—"],
    ["Near-term capacity (first passage, before utilisation)", (r) => pct(r.near_term_capacity_ltv, 2)],
    ["Lifetime capacity (term risk limits)", (r) => r.lifetime ? pct(r.lifetime.capacity_share, 2) : "—"],
    ["Risk-supported LTV", (r) => pct(r.risk_supported_ltv, 2)], ["Institutional ceiling", (r) => pct(r.institutional_ceiling_ltv, 1)],
    ["Approved LTV", (r) => h("b", {}, pct(r.approved_ltv, 2))], ["Binding", (r) => r.binding],
    ["Lending amount (obligation)", (r) => fmt(r.lending_amount)], ["Cash disbursed", (r) => fmt((r.disbursement || {}).cash_disbursed)],
    ["Early warning LTV", (r) => pct((r.thresholds_ltv || {}).early_warning, 1)], ["Margin call LTV", (r) => pct((r.thresholds_ltv || {}).margin_call, 1)],
    ["Forced recovery LTV", (r) => pct((r.thresholds_ltv || {}).forced_recovery, 1)],
    ["P(margin call) ≤ 5 sessions", (r) => pm(r, "5")], ["P(margin call) ≤ 21 sessions", (r) => pm(r, "21")], ["P(margin call) ≤ 63 sessions", (r) => pm(r, "63")],
    ["Lifetime: P(margin call within term) at approved", (r) => r.lifetime && r.lifetime.at_approved ? pct(r.lifetime.at_approved.p_intervention_term) : "—"],
    ["Lifetime: expected loss at approved", (r) => r.lifetime && r.lifetime.at_approved ? pct(r.lifetime.at_approved.expected_loss_share, 3) : "—"],
    ["Lifetime: intervention rule", (r) => r.lifetime ? r.lifetime.intervention_rule : "—"],
    ["Sessions to margin call on obligation growth alone", (r) => (r.intervention || {}).sessions_to_margin_call_on_obligation_growth_alone ?? "never within term"],
    ["Obligation growth over term", (r) => `×${((r.intervention || {}).obligation_growth_over_term || 1).toFixed(4)}`],
    ["Exit sessions at margin call, median / p95", (r) => `${fmt((r.execution || {}).sessions_median_at_margin_call)} / ${fmt((r.execution || {}).sessions_p95_at_margin_call)}`],
    ["Executable recovery value (forced, ES)", (r) => pct((r.execution || {}).executable_recovery_value_share, 1)],
    ["First passage: horizon, confidence", (r) => r.first_passage && r.first_passage.confidence ? `${fmt(r.first_passage.horizon_sessions)} sessions, ${pct(r.first_passage.confidence, 0)}` : "—"]];
  const cmp = h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, ""), R.map((r) => h("th", { class: "n" }, METHOD_LABEL[r.method] || r.method)))),
    h("tbody", {}, rows.map(([label, f]) => h("tr", {}, h("td", {}, label), R.map((r) => h("td", { class: "n" }, r.error ? (label === "Approved LTV" ? r.error : "") : f(r)))))));
  const inst = Object.entries(P.instruments || {}).map(([s, x]) => ({ s, ...x }));
  return h("div", {},
    out.legacy_surface ? h("div", { class: "notice" }, out.legacy_surface) : null,
    h("h3", {}, `Results · decision date ${P.decision_date} · ${P.source}`),
    h("div", { class: "card lab-scroll" }, cmp),
    h("h3", {}, "Observed and assumed market data (last 60 sessions)"),
    table([{ t: "Security", k: "s" }, { t: "Price", n: 1, f: (r) => fmt(r.price, 2) }, { t: "Value", n: 1, f: (r) => fmt(r.market_value) },
      { t: "Observed volume", n: 1, k: "observed_volume_sessions_last60" }, { t: "Observed: no trade", n: 1, k: "observed_no_trade_sessions_last60" },
      { t: "Missing", n: 1, k: "missing_volume_sessions_last60" }, { t: "Assumed (scenario)", n: 1, k: "assumed_volume_sessions_last60" },
      { t: "Evidence", f: (r) => r.evidence_basis }, { t: "Median observed volume", n: 1, f: (r) => fmt(r.median_observed_volume_last60) },
      { t: "Unchanged-close sessions", n: 1, k: "unchanged_close_sessions_last60" }], inst),
    ok.map((r) => labDetail(r)));
}

function labDetail(r) {
  const tr = r.trace, qp = tr && tr.quantile_path;
  const ins = r.instruments || [];
  return h("details", { class: "card" }, h("summary", {}, h("b", {}, METHOD_LABEL[r.method] || r.method), ` — approved ${pct(r.approved_ltv, 2)} · binding: ${r.binding}`),
    h("h3", {}, "Constraint contributions"),
    table([{ t: "Constraint", k: "constraint" }, { t: "LTV", n: 1, f: (x) => pct(x.ltv, 2) }, { t: "Class", k: "class" }], r.constraints || []),
    tr ? h("div", {}, h("h3", {}, "Why capacity is what it is: the binding scenario path (first-passage quantile)"),
      h("div", { class: "small muted" }, `Margin-call level ${pct(tr.margin_call_level, 2)} of value → recovery haircut H0 ${pct(tr.h0, 2)}. Paths with a session without a fill in the horizon: ${pct(tr.shares.paths_with_a_no_fill_session)}; at the 0.99 haircut ceiling: ${pct(tr.shares.paths_at_haircut_ceiling)}. Same scenarios, capacity by liquidity state: instantaneous (RC1) ${pct(tr.capacity.instantaneous, 2)}, persistent (RC2) ${pct(tr.capacity.persistent, 2)}, none ${pct(tr.capacity.none, 2)}.`),
      table([{ t: "Session", k: "t" }, { t: "Price ×", n: 1, f: (x) => x.m.toFixed(4) }, { t: "Volatility ratio", n: 1, f: (x) => x.v.toFixed(3) },
        { t: "Filled", f: (x) => pill(x.f ? "ok" : "bad") }, { t: "Persistent liquidity", n: 1, f: (x) => x.pl === null ? "—" : x.pl.toFixed(3) },
        { t: "Liquidity factor used", n: 1, f: (x) => x.l.toFixed(3) }, { t: "Haircut H(t)", n: 1, f: (x) => pct(x.hc, 1) },
        { t: "Admissible obligation", n: 1, f: (x) => pct(x.a, 2) }],
        qp.price_multiplier.map((m, i) => ({ t: i + 1, m, v: qp.volatility_ratio[i], f: qp.filled[i].every(Boolean), l: qp.liquidity_factor[i],
          pl: qp.persistent_liquidity ? qp.persistent_liquidity[i] : null, hc: qp.haircut[i], a: qp.admissible_level_share[i] }))),
      h("div", { class: "small muted" }, `Binding session ${qp.binding_session}; path index ${qp.path_index}.`)) : null,
    ins.length ? h("div", {}, h("h3", {}, "Instrument estimates"),
      table([{ t: "Instrument", k: "key" }, { t: "Annual vol used", n: 1, f: (x) => pct(x.annual_vol_used) }, { t: "Unchanged-close share", n: 1, f: (x) => pct(x.stale_share) },
        { t: "Missing share", n: 1, f: (x) => pct(x.missing_share) }, { t: "Volume reported", n: 1, f: (x) => pct(x.volume_reported_share) },
        { t: "ADV (shares)", n: 1, f: (x) => fmt(x.adv_shares) }, { t: "Spread", n: 1, f: (x) => pct(x.spread, 2) }, { t: "Lending value", f: (x) => pill(x.eligible_for_lending_value ? "ok" : "bad") }], ins)) : null,
    r.no_fill ? h("div", {}, h("h3", {}, "No-fill probability per session (execution evidence)"),
      table([{ t: "Instrument", k: "k" }, { t: "Basis", k: "basis" }, { t: "Observed sessions", n: 1, k: "observed_sessions" },
        { t: "No-trade", n: 1, k: "no_trade_sessions" }, { t: "Thin or no trade", n: 1, k: "thin_or_no_trade_sessions" },
        { t: "Used", n: 1, f: (x) => pct(x.p_used, 1) }, { t: "RC1 equivalent", n: 1, f: (x) => pct(x.rc1_stale_equivalent, 1) }, { t: "Source", k: "used" }],
        Object.entries(r.no_fill).map(([k, x]) => ({ k, ...x })))) : null,
    r.lifetime && r.lifetime.at_approved ? h("div", {}, h("h3", {}, "Lifetime profile at the approved amount"),
      h("div", { class: "small" }, `Term ${r.lifetime.term_sessions} sessions · P(margin call) within ${Object.entries(r.lifetime.at_approved.p_intervention_within || {}).map(([k, v]) => `${k}: ${pct(v)}`).join(", ")} · P(loss) ${pct(r.lifetime.at_approved.p_loss, 2)} · mean loss given loss ${pct(r.lifetime.at_approved.loss_given_loss_mean_share, 1)} · budget ${pct(r.lifetime.budget_expected_loss_share, 2)} · cure ${pct(r.lifetime.cure_probability, 0)} · binding: ${r.lifetime.binding}`)) : null,
    h("h3", {}, "Reproducibility"), h("pre", { class: "md" }, JSON.stringify(r.reproducibility, null, 2)),
    h("div", { class: "small muted" }, `Disbursement: ${JSON.stringify(r.disbursement)}`));
}

function labTools() {
  const attM = h("select", {}, L.methods.filter((m) => !m.startsWith("fixed_")).map((m) => h("option", { value: m }, METHOD_LABEL[m] || m)));
  const knob = h("select", {}, Object.entries(L.meta.sensitivity_knobs).map(([k, t]) => h("option", { value: k }, t)));
  const vals = h("input", { type: "text", placeholder: "comma-separated values, e.g. 500000,5000000,50000000,2000000000", size: 60 });
  return card(h("h3", {}, "Controlled experiments"),
    h("div", { class: "row" }, "Constraint attribution for", attM,
      h("button", { disabled: !!L.busy, onclick: () => labRun("attribution", { method: attM.value }) }, L.busy === "attribution" ? "Running…" : "Run attribution"),
      h("span", { class: "small muted" }, "About 20 engine runs: allow up to a minute.")),
    h("div", { class: "row" }, "Sensitivity of", knob, vals,
      h("button", { disabled: !!L.busy, onclick: () => labRun("sensitivity", { knob: knob.value,
        values: vals.value.split(",").map((x) => x.trim()).filter(Boolean).map(Number), methods: L.methods.slice(0, 3) }) }, L.busy === "sensitivity" ? "Running…" : "Run sensitivity")));
}

function labAttribution(a) {
  const x = a.attribution || {};
  if (x.error) return h("div", { class: "notice" }, x.error);
  return card(h("h3", {}, `Constraint attribution — ${METHOD_LABEL[x.method] || x.method}`),
    h("div", { class: "small muted" }, `Base ${pct(x.base_uncapped_ltv_after_utilisation, 2)} · all relaxed ${pct(x.all_relaxed, 2)}. ${x.note}`),
    table([{ t: "Relaxation", k: "relaxation" }, { t: "Alone", n: 1, f: (r) => pct(r.alone_ltv, 2) }, { t: "Uplift alone", n: 1, f: (r) => pct(r.uplift_alone, 2) },
      { t: "All relaxed except this", n: 1, f: (r) => pct(r.all_but_this_ltv, 2) }, { t: "Masked by the others", n: 1, f: (r) => pct(r.masked_by_others, 2) }], x.rows || []));
}

function labSensitivity(s) {
  const ms = Object.keys(s.rows[0] || {}).filter((k) => k !== "value");
  return card(h("h3", {}, `Sensitivity — ${s.label}`), h("div", { class: "small muted" }, s.note),
    table([{ t: "Value", f: (r) => fmt(r.value, 4) }, ...ms.flatMap((m) => [
      { t: `${METHOD_LABEL[m] || m}: approved`, n: 1, f: (r) => r[m].error ? r[m].error : pct(r[m].approved_ltv, 2) },
      { t: "risk-supported", n: 1, f: (r) => pct(r[m].risk_supported_ltv, 2) },
      { t: "P(call) ≤ 21", n: 1, f: (r) => pct((r[m].p_margin_call_within || {})["21"]) }])], s.rows));
}

// ---------------------------------------------------------------- Lending decision (RC2 v0.3)
const V3 = { appetite: { expected_loss_lifetime: 0.001, p_first_call_5_sessions: 0.05, approved: false }, borrower: {},
  monitoring: { monitoring: "cri", recovery: "selective" }, economics: {}, liquidity: {}, cash: "", requested: "", mode: "admissible",
  out: null, busy: false, err: null, mon: { debt: "", remaining_days: "", origination_capacity: "", origination_recoverable: "" },
  monOut: null, monBusy: false, monErr: null };
const V3_APPETITE = [["expected_loss_lifetime", "Max lifetime expected loss (share of obligation)"],
  ["p_first_call_5_sessions", "Max P(first formal call within 5 sessions) — research reference 5%"], ["loss_es", "Max 99% tail loss (share)"],
  ["p_margin_call", "Max probability of any margin call in the term"], ["p_first_sale_5_sessions", "Max P(first sale within 5 sessions)"]];
const V3_BORROWER = [["p_miss_payment", "P(missed scheduled payment)"], ["p_cure_full", "P(full cure of a margin call)"], ["p_cure_partial", "P(partial cure)"],
  ["partial_fraction", "Share paid in a partial cure"], ["p_repay_maturity", "P(repay at maturity)"], ["p_refinance_maturity", "P(refinance at maturity)"],
  ["p_paydown_refinance", "P(partial paydown and refinance)"], ["paydown_fraction", "Paydown share"]];
const V3_POLICY = [["monitor_every", "Monitor every N sessions"], ["escalation_lead", "Escalation lead (sessions)"],
  ["warning_horizon", "Warning horizon without capacity (sessions)"], ["maintenance_ltv", "Maintenance LTV (conventional comparator only)"]];
const V3_ECON = [["funding_rate", "Funding rate (annual)"], ["servicing_rate", "Servicing cost (annual, on principal)"], ["recovery_cost_rate", "Recovery cost (on proceeds applied to the claim)"]];

async function v3Run() {
  V3.busy = true; V3.err = null; go("lab");
  const clean = (o) => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== "" && v !== null && v !== undefined));
  try {
    V3.out = await api("/admin/lab/v3/decision", { method: "POST", body: { ...labRequest(), methods: undefined, appetite: clean(V3.appetite),
      borrower: clean(V3.borrower), monitoring: clean(V3.monitoring), economics: clean(V3.economics), liquidity: clean(V3.liquidity),
      cash: V3.cash === "" ? 0 : Number(V3.cash), mode: V3.mode, requested_amount: V3.requested === "" ? null : Number(V3.requested) } });
    const ref = (V3.out || {}).monitoring_reference;
    if (ref) { V3.mon.origination_capacity = ref.origination_capacity; V3.mon.origination_recoverable = ref.origination_recoverable; }
    if (V3.out && V3.out.final_amount && V3.mon.debt === "") V3.mon.debt = V3.out.final_amount;
  } catch (e) { V3.err = e.message; }
  V3.busy = false; go("lab");
}

function v3Panel() {
  const grid = (obj, spec) => h("div", { class: "lab-grid" }, spec.map(([k, t]) => field(t, numIn(obj, k))));
  const sel = (obj, k, opts) => h("select", { onchange: (e) => { obj[k] = e.target.value; } }, opts.map((o) => h("option", { value: o, selected: obj[k] === o }, o)));
  const liq = h("input", { type: "text", size: 50, placeholder: "e.g. DANGCEM=350000 (median executable units per session)",
    value: Object.entries(V3.liquidity).map(([k, v]) => `${k}=${v}`).join(", "),
    onchange: (e) => { V3.liquidity = Object.fromEntries(e.target.value.split(",").map((x) => x.split("=").map((y) => y.trim())).filter((p) => p[0] && p[1]).map(([k, v]) => [k.toUpperCase(), Number(v)])); } });
  return card(h("h3", {}, "Lending decision: RC2 v0.3 (recoverability and full lifecycle)"),
    h("div", { class: "small muted" }, "Uses the collateral, date, contract and institutional policy above. The decision is the largest amount within the ceiling whose complete lifecycle meets the appetite, verified at the final rounded amount."),
    h("h3", {}, "Risk appetite"), grid(V3.appetite, V3_APPETITE),
    h("label", { class: "small" }, h("input", { type: "checkbox", checked: !!V3.appetite.approved, onchange: (e) => { V3.appetite.approved = e.target.checked; } }),
      " This appetite has been approved by the institution (otherwise results are conditional research assessments)"),
    h("h3", {}, "Borrower scenario (conditional: no borrower data)"), grid(V3.borrower, V3_BORROWER),
    h("div", { class: "row" }, field("Mode", sel(V3, "mode", ["admissible", "hypothetical_stress"])),
      field("Requested amount (optional)", h("input", { type: "number", value: V3.requested, onchange: (e) => { V3.requested = e.target.value; } }))),
    h("div", { class: "small muted" }, "Admissible mode enforces the data eligibility contract (gate #69): unsupported data returns UNSUPPORTED_DATA with reasons, never a number. Liquidity overrides and assumed volume run only in hypothetical stress mode, whose results are not lending decisions."),
    h("h3", {}, "Monitoring and recovery"), h("div", { class: "row" }, field("Monitoring (cri = approved five-stage policy; others are comparators)", sel(V3.monitoring, "monitoring", ["cri", "cri_fixed_grace", "conventional", "none"])),
      field("Recovery", sel(V3.monitoring, "recovery", ["selective", "sell_all"]))), grid(V3.monitoring, V3_POLICY),
    h("h3", {}, "Profitability inputs (illustrative unless supplied)"), grid(V3.economics, V3_ECON),
    h("div", { class: "row" }, field("Cash collateral", h("input", { type: "number", value: V3.cash, onchange: (e) => { V3.cash = e.target.value; } })),
      field("Liquidity scenario for securities without volume evidence", liq)),
    h("div", { class: "row" }, h("button", { disabled: V3.busy, onclick: v3Run }, V3.busy ? "Running (about a minute)…" : "Run lending decision")),
    V3.err ? h("div", { class: "notice" }, `Error: ${V3.err}`) : null, V3.out ? v3Results(V3.out) : null, v3MonitorPanel());
}

async function v3Monitor() {
  V3.monBusy = true; V3.monErr = null; go("lab");
  const clean = (o) => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== "" && v !== null && v !== undefined).map(([k, v]) => [k, Number(v)]));
  try {
    V3.monOut = await api("/admin/lab/v3/monitor", { method: "POST", body: { ...labRequest(), methods: undefined, borrower: clean(V3.borrower),
      monitoring: { monitoring: "cri", recovery: "selective" }, economics: clean(V3.economics), cash: V3.cash === "" ? 0 : Number(V3.cash), ...clean(V3.mon) } });
  } catch (e) { V3.monErr = e.message; }
  V3.monBusy = false; go("lab");
}

function v3MonitorPanel() {
  const o = V3.monOut;
  const kv = (rows) => h("table", {}, h("tbody", {}, rows.map(([k, v]) => h("tr", {}, h("td", {}, k), h("td", { class: "n" }, v)))));
  const inc = (o && o.conditional_from_now) || {};
  return card(h("h3", {}, "Advisory monitoring of an existing loan (approved CRI policy)"),
    h("div", { class: "small muted" }, "Uses the collateral and date above as the current holdings. Advisory only: no order is placed. The origination capacity and recoverable value fill in from the last decision."),
    h("div", { class: "lab-grid" }, [["debt", "Current debt"], ["remaining_days", "Remaining term (days)"], ["origination_capacity", "Origination capacity"],
      ["origination_recoverable", "Recoverable at origination"]].map(([k, t]) => field(t, numIn(V3.mon, k)))),
    h("div", { class: "row" }, h("button", { disabled: V3.monBusy, onclick: v3Monitor }, V3.monBusy ? "Running…" : "Assess current loan")),
    V3.monErr ? h("div", { class: "notice" }, `Error: ${V3.monErr}`) : null,
    o ? (o.status === "DATA_REVIEW" ? h("div", { class: "notice" }, `DATA REVIEW: ${(o.actions || []).join("; ")}`) :
      h("div", {}, kv([["Stage", `${o.stage} — ${o.stage_label}`], ["Recommended action", o.recommended_action],
        ["Safe waiting (sessions, grid)", o.safe_waiting_sessions], ["Warning level", `${fmt(o.warning_level)} (${o.warning_basis})`]]),
        table([{ t: "Action delay", k: "k" }, { t: "Sessions", n: 1, f: (r) => r.delay_sessions }, { t: "Recoverable obligation", n: 1, f: (r) => fmt(r.recoverable_obligation) }],
          Object.entries(o.recoverable_by_action_delay || {}).map(([k, v]) => ({ k, ...v }))),
        table([{ t: "From now", k: "k" }, { t: "≤ 5 sessions", n: 1, f: (r) => pct(r["5_sessions"]) }, { t: "≤ 1 month", n: 1, f: (r) => pct(r["1_month"]) },
          { t: "Ever (term)", n: 1, f: (r) => pct(r.ever) }, { t: "Median session if any", n: 1, f: (r) => (r.conditional_session_quantiles || {}).p50 ?? "—" }],
          Object.entries(inc).map(([k, v]) => ({ k, ...v }))))) : null);
}

// Margin calls over the term (6 Dec): the chance at the approved (and requested) amount, when
// a call is likely, and the chance at other starting LTVs.
function outlookPanel(co) {
  const block = (o, label) => o ? h("div", {}, h("b", {}, label), h("ul", {}, (o.plain || []).map((x) => h("li", {}, x)))) : null;
  const grid = (co.at_approved && co.at_approved.by_starting_ltv) || [];
  return h("div", { "data-panel": "call-outlook" },
    h("h3", {}, "Margin calls over the loan"),
    block(co.at_approved, "At the approved amount"), block(co.at_requested, "At the requested amount"),
    grid.length ? table([{ t: "Starting LTV", n: 1, f: (r) => pct(r.ltv, 0) }, { t: "Chance of a margin call during the loan", n: 1, f: (r) => pct(r.p_call_during_term, 0) }], grid) : null);
}

// What if the LTV were different? (6 Dec): the lender types LTVs and sees what changes.
function whatIfBox(loanId) {
  const inp = h("input", { placeholder: "LTVs in %, e.g. 40, 50, 60", value: "40, 50, 60" });
  const out = h("div", {});
  const run = async () => {
    out.textContent = "Calculating…";
    try {
      const ltvs = inp.value.split(/[,\s]+/).filter(Boolean).map((x) => Number(x) / 100);
      const r = await api(`/product/loans/${encodeURIComponent(loanId)}/what-if`, { method: "POST", body: { ltvs } });
      out.replaceChildren(table([{ t: "LTV", n: 1, f: (x) => pct(x.ltv, 0) }, { t: "Loan amount", n: 1, f: (x) => fmt(x.amount) },
        { t: "Fall that triggers a margin call", n: 1, f: (x) => pct(x.fall_to_call, 0) },
        { t: "Chance of a call: 1 week / 1 month / whole loan", n: 1, f: (x) => `${pct((x.p_call_within || {})["5"], 0)} / ${pct((x.p_call_within || {})["21"], 0)} / ${pct(x.p_call_during_term, 0)}` },
        { t: "Interest over the loan", n: 1, f: (x) => fmt(x.interest_over_term) },
        { t: "Room for new borrowing", n: 1, f: (x) => fmt(x.room_for_new_borrowing) },
        { t: "Starts", f: (x) => x.above_margin_call_level ? pill("bad") : x.starts_with_warning ? pill("warning") : pill("ok") }], r.rows),
      h("div", { class: "small muted" }, `CRI's starting LTV for this collateral: ${pct(r.cri_starting_ltv, 1)}; margin call at ${pct(r.call_ltv, 1)}.`));
    } catch (e) { out.textContent = e.message; }
  };
  return h("div", { "data-panel": "what-if" }, h("h3", {}, "What if the LTV were different?"), h("div", { class: "row" }, inp, h("button", { onclick: run }, "Show")), out);
}

// Time-to-cash (CRI's LTV method since 6 Dec 2026): the five numbers behind each decision.
function ttcPanel(t) {
  const kv = (rows) => h("table", {}, h("tbody", {}, rows.map(([k, v]) => h("tr", {}, h("td", {}, k), h("td", { class: "n" }, v)))));
  const rr = t.independent_rerun || {};
  return h("div", { "data-panel": "time-to-cash" },
    h("h3", {}, "Why this LTV (time-to-cash)"),
    kv([["Starting LTV", h("span", { "data-field": "ttc_starting_ltv" }, `${fmt(t.starting_amount)} (${pct(t.starting_ltv, 1)})`)],
      ["Margin call at", h("span", { "data-field": "ttc_call_ltv" }, `${fmt(t.call_amount)} (${pct(t.call_ltv, 1)})`)],
      [`Bad-case fall before the cash arrives (${pct(t.confidence, 0)} confidence)`, pct(t.bad_case_fall, 1)],
      ["Interest until the cash arrives", pct(t.interest_to_cash, 2)],
      [`Room before a first-month margin call (about ${pct(t.first_month_call_share, 0)} of borrowers)`, pct(t.first_month_cushion_fall, 1)],
      ["Chance of a margin call during the term", pct(t.p_call_during_term, 0)],
      ["Holdings move together on", t.joint_movement || "—"],
      ["Independent resampling", h("span", {}, pill(rr.confirmed ? "ok" : "bad"), ` difference ${pct(rr.difference, 2)} (tolerance ${pct(rr.tolerance, 1)})`)]]),
    table([{ t: "Holding", k: "holding" },
      { t: "Days to sell", n: 1, f: (r) => (r.sessions_to_sell == null ? "cannot be sold" : r.sessions_to_sell < 1 ? "under 1" : Math.round(r.sessions_to_sell).toLocaleString()) },
      { t: "Sellable in 120 days", n: 1, f: (r) => pct(r.sellable_share, 0) },
      { t: "Days at risk", n: 1, f: (r) => r.time_at_risk_sessions },
      { t: "Selling cost", n: 1, f: (r) => pct(r.selling_cost, 2) },
      { t: "Volatility now / long run (a year)", n: 1, f: (r) => `${pct(r.annual_volatility_now, 0)} / ${pct(r.annual_volatility_long_run, 0)}` }],
      t.holdings || []));
}

function v3Results(o) {
  const a = o.at_final || {}, cs = o.constraint_satisfaction || {};
  const kv = (rows) => h("table", {}, h("tbody", {}, rows.map(([k, v]) => h("tr", {}, h("td", {}, k), h("td", { class: "n" }, v)))));
  const bp = (x) => (x === null || x === undefined ? "—" : `${(1e4 * x).toFixed(1)} bp`);
  const fr = o.frontier || [];
  const cmp = o.comparison || {};
  const ev = Object.entries(o.evidence || {});
  return h("div", {},
    h("div", { class: "notice" }, `${o.status}. ${o.advisory}.`),
    kv([["Decision status", h("span", {}, pill(o.decision_status),
        String(o.decision_status || "").startsWith("CONFIRMED") ? "" : " — not a lending recommendation: independent paths did not confirm it")],
      ["Collateral market value", fmt(o.collateral_value)],
      ["CRI capacity (independently verified)", o.cri_capacity_verified_amount != null
        ? `${fmt(o.cri_capacity_verified_amount)} (${pct(o.cri_capacity_verified_ltv, 2)})` : "not independently confirmed"],
      ["CRI search result (in-sample)", `${fmt(o.cri_amount)} (${pct(o.cri_ltv, 2)})`
        + (o.cri_capacity_verified_amount != null && Math.abs(o.cri_capacity_verified_amount - o.cri_amount) < 0.5 ? " — confirmed" : " — estimate, not confirmed on independent paths")],
      ["Institutional maximum", `${fmt(o.institutional_maximum)} (${pct(o.institutional_maximum_ltv, 2)})`],
      ["Approved = MIN(CRI, institutional maximum)", `${fmt(o.approved_amount)} (${pct(o.approved_ltv, 2)})`],
      [h("b", {}, "Final lending amount"), h("b", {}, `${fmt(o.final_amount)} (${pct(o.final_ltv, 2)})`)], ["Binding", o.binding],
      ["Appetite satisfied at the final amount", pill(cs.all_satisfied ? "ok" : "bad")]]),
    table([{ t: "Constraint", k: "k" }, { t: "Limit", n: 1, f: (r) => pct(r.limit, 3) }, { t: "Value at final", n: 1, f: (r) => pct(r.value, 3) }, { t: "OK", f: (r) => pill(r.ok ? "ok" : "bad") }],
      Object.entries(cs.constraints || {}).map(([k, v]) => ({ k, ...v }))),
    o.status === "UNSUPPORTED_DATA" ? h("div", { class: "notice" }, `UNSUPPORTED_DATA: ${o.message}`) : null,
    (o.excluded_collateral || []).length ? h("div", { class: "notice" }, `Excluded collateral (unsupported data): ${o.excluded_collateral.map((e) => e.instrument).join(", ")}`) : null,
    o.comparator_capacity ? h("div", {}, h("h3", {}, "Comparators under the same appetite (labelled research references, never the decision)"),
      table([{ t: "Comparator", k: "k" }, { t: "LTV", n: 1, f: (r) => pct(r.ltv, 1) }, { t: "Verified", f: (r) => pill(r.verified ? "ok" : "bad") }],
        Object.entries(o.comparator_capacity).map(([k, v]) => ({ k, ...v })))) : null,
    o.profiles ? h("div", {}, h("h3", {}, "Lender risk profile on common paths (recommended, requested, ceiling)"),
      table([{ t: "Amount", k: "a" }, { t: "Policy", k: "p" }, { t: "LTV", n: 1, f: (r) => pct(r.ltv, 1) }, { t: "EL life", n: 1, f: (r) => bp(r.expected_loss_lifetime) },
        { t: "P(call ≤5s)", n: 1, f: (r) => pct(r.p_first_call_5_sessions) }, { t: "P(sale ≤5s)", n: 1, f: (r) => pct(r.p_first_sale_5_sessions) },
        { t: "P(call, term)", n: 1, f: (r) => pct(r.p_margin_call) }, { t: "P(sale)", n: 1, f: (r) => pct(r.p_sale) }, { t: "P(full recovery)", n: 1, f: (r) => pct(r.p_full_recovery) },
        { t: "P(loss)", n: 1, f: (r) => pct(r.p_loss, 2) }, { t: "Severity | loss", n: 1, f: (r) => pct(r.loss_severity_given_loss, 1) }, { t: "Borrower cost", n: 1, f: (r) => fmt(r.borrower_execution_cost) }],
        Object.entries(o.profiles).flatMap(([a, v]) => Object.entries(v.policies || {}).filter(([, x]) => x).map(([p, x]) => ({ a: `${a} (${pct(v.ltv, 1)})`, p, ltv: v.ltv, ...x }))))) : null,
    o.independent_verification && o.independent_verification.pooled ? h("div", {}, h("h3", {}, "Independent-path verification of the chosen amount"),
      table([{ t: "Constraint", k: "k" }, { t: "Limit", n: 1, f: (r) => pct(r.limit, 3) }, { t: "Estimate", n: 1, f: (r) => pct(r.estimate, 3) }, { t: "SE", n: 1, f: (r) => pct(r.se, 3) },
        { t: "Margin z", n: 1, f: (r) => (r.margin_z ?? 0).toFixed(2) }, { t: "OK", f: (r) => pill(r.ok ? "ok" : "bad") }],
        Object.entries(o.independent_verification.pooled).map(([k, v]) => ({ k, ...v }))), h("div", { class: "small muted" }, o.independent_verification.reading)) : null,
    h("h3", {}, "Lifecycle at the final amount"),
    kv([["Cash disbursed", fmt(a.cash_disbursed)], ["Expected loss: lifetime / annualised", `${bp(a.expected_loss_lifetime)} / ${bp(a.expected_loss_annualised)}`],
      ["99% tail loss (ES)", pct(a.loss_es, 2)], ["P(loss)", pct(a.p_loss, 2)], ["Interest + fee income received", fmt((a.interest_income || 0) + (a.fee_income || 0))],
      ["Funding / servicing / recovery cost", `${fmt(a.funding_cost)} / ${fmt(a.servicing_cost)} / ${fmt(a.recovery_cost)}`], ["Net income", fmt(a.net_income)],
      ["Unexpected-loss capital (ES − EL, standalone)", fmt(a.unexpected_loss_capital)], ["Return on capital (annualised)", pct(a.return_on_capital_annualised, 1)],
      ["P(first formal call ≤ 5 sessions) / P(first sale ≤ 5 sessions)", `${pct(a.p_first_call_5_sessions)} / ${pct(a.p_first_sale_5_sessions)}`],
      ["P(warning) / P(escalation)", `${pct(a.p_warning)} / ${pct(a.p_escalation)}`],
      ["P(margin call) / mean calls / repeated", `${pct(a.p_margin_call)} / ${(a.mean_calls || 0).toFixed(2)} / ${pct(a.p_repeated_call)}`],
      ["Interventions: necessary / avoidable (retrospective counterfactual: no monitoring, same paths)", `${pct(a.p_necessary_intervention)} / ${pct(a.p_avoidable_intervention)}`],
      ["Borrower execution cost / excess collateral sold", `${fmt(a.borrower_execution_cost)} / ${fmt(a.excess_collateral_sold)}`],
      ["Sessions restricted (mean) / retained collateral value", `${(a.restricted_sessions_mean || 0).toFixed(1)} / ${fmt(a.retained_collateral_value)}`],
      ["Maturity outcomes", Object.entries(a.maturity || {}).map(([k, v]) => `${k} ${pct(v)}`).join(", ")],
      ["Unresolved paths / reconciliation error", `${a.unresolved_paths ?? "—"} / ${a.reconciliation_max_error ?? "—"}`]]),
    fr.length ? h("div", {}, h("h3", {}, "Risk-capacity and profitability frontier (each row verified at its amount)"),
      table([{ t: "Appetite (lifetime EL)", f: (r) => bp(r.appetite_expected_loss_lifetime) }, { t: "LTV", n: 1, f: (r) => pct(r.ltv, 1) },
        { t: "Cash", n: 1, f: (r) => fmt(r.cash_disbursed) }, { t: "EL life", n: 1, f: (r) => bp(r.expected_loss_lifetime) }, { t: "ES99", n: 1, f: (r) => pct(r.loss_es, 1) },
        { t: "Net income", n: 1, f: (r) => fmt(r.net_income) }, { t: "RoC p.a.", n: 1, f: (r) => pct(r.return_on_capital_annualised, 0) },
        { t: "P(call)", n: 1, f: (r) => pct(r.p_margin_call) }, { t: "P(avoidable)", n: 1, f: (r) => pct(r.p_avoidable_intervention) },
        { t: "Retained", n: 1, f: (r) => fmt(r.retained_collateral_value) }], fr)) : null,
    cmp.matched_exposure ? h("div", {}, h("h3", {}, "Controlled comparison (identical paths, contract, borrower draws, ceilings)"),
      table([{ t: "Reference", k: "ref" }, { t: "Policy", k: "pol" }, { t: "LTV", n: 1, f: (r) => pct(r.ltv, 1) }, { t: "EL life", n: 1, f: (r) => bp(r.expected_loss_lifetime) },
        { t: "ES99", n: 1, f: (r) => pct(r.loss_es, 1) }, { t: "Net income", n: 1, f: (r) => fmt(r.net_income) }, { t: "P(call)", n: 1, f: (r) => pct(r.p_margin_call) },
        { t: "Avoidable share", n: 1, f: (r) => pct(r.share_of_calls_avoidable) }, { t: "Borrower cost", n: 1, f: (r) => fmt(r.borrower_execution_cost) }],
        [...Object.entries(cmp.matched_exposure).flatMap(([ref, v]) => Object.entries(v.policies).map(([pol, x]) => ({
          ref: v.capped_at_ceiling ? `${ref} (capped at the ceiling: ${pct(v.evaluated_ltv, 1)})` : ref, pol, ltv: v.evaluated_ltv, ...x }))),
          ...(cmp.own_amounts && cmp.own_amounts.selected_policy_decision ? [{ ref: "decision", pol: "selected policy", ...cmp.own_amounts.selected_policy_decision }] : [])])) : null,
    h("h3", {}, "Evidence"), table([{ t: "Security", k: "s" }, { t: "Volume basis", f: (r) => r.volume_model.basis }, { t: "Evidence sessions", n: 1, f: (r) => r.volume_model.evidence_sessions },
      { t: "ρ", n: 1, f: (r) => (r.volume_model.rho ?? 0).toFixed(2) }, { t: "β |z|", n: 1, f: (r) => (r.volume_model.beta_abs_return ?? 0).toFixed(2) },
      { t: "Zero-volume share", n: 1, f: (r) => pct(r.volume_model.zero_volume_share, 1) },
      { t: "Return basis", f: (r) => (r.return_model || {}).basis || "—" }, { t: "Daily σ used (all-sessions estimator)", n: 1,
        f: (r) => `${pct((r.return_model || {}).sigma_used, 2)} (${pct(((r.return_model || {}).all_sessions_estimator || {}).sigma_used, 2)})` }, { t: "Session audit", f: (r) => JSON.stringify(r.sessions) }], ev.map(([s, x]) => ({ s, ...x }))),
    o.recovery_validation ? h("div", {}, h("h3", {}, "Recovery validation: surface vs direct nested recovery at heterogeneous mid-path states"),
      table([{ t: "Surface", k: "k" }, { t: "Delay", n: 1, f: (r) => r.delay_sessions }, { t: "States", n: 1, f: (r) => r.states },
        { t: "Bias", n: 1, f: (r) => pct((r.error || {}).mean, 2) }, { t: "Mean |error|", n: 1, f: (r) => pct((r.error || {}).mean_abs, 2) },
        { t: "Max |error|", n: 1, f: (r) => pct((r.error || {}).max_abs, 2) }, { t: "Misclassified near threshold", n: 1, f: (r) => pct(r.near_threshold_misclassification, 0) }],
        ["call", "urgent"].filter((k) => o.recovery_validation[k]).map((k) => ({ k, ...o.recovery_validation[k] })))) : null,
    h("details", {}, h("summary", { class: "small" }, "Search, inputs and reproducibility"), h("pre", { class: "md" }, JSON.stringify({ search: o.search, reproducibility: o.reproducibility,
      appetite: o.appetite, borrower: o.borrower_scenario, policy: o.policy, economics: o.economics, contract: o.contract, liquidity: o.liquidity_scenario }, null, 2))));
}

// ---------------------------------------------------------------- RC2 product (SRC-1)
const STAGES = ["performing", "warning", "escalated", "formal call", "urgent recovery"];
const stagePill = (st) => st === null || st === undefined ? pill("—") : h("span", { class: `pill s-${["ok", "warn", "warn", "bad", "bad"][st] || ""}` }, `${st} · ${STAGES[st] || ""}`);
const ask = (msg) => { const r = window.prompt(msg); return r && r.trim().length >= 10 ? r.trim() : null; };

async function renderLoans() {
  const [loans, book] = await Promise.all([api("/product/loans"), api("/product/book")]);
  const list = loans.loans || [];
  if (S.loan && !list.find((l) => l.loan_id === S.loan)) S.loan = null;
  const detail = S.loan ? await renderLoanDetail(S.loan) : h("div", { class: "muted" }, "Select a loan.");
  return h("div", {}, h("h2", {}, "Loans — origination, monitoring and recovery (RC2 v0.4.0, advisory)"),
    h("div", { class: "notice" }, "Sandbox loans, ledger and execution are simulated. Nothing here lends, places an order or moves money."),
    h("div", { class: "grid" }, ...Object.entries(book.by_market || {}).map(([m, v]) => kpi(`${m}: active loans · debt`, `${v.loans} · ${fmt(v.debt)}`))),
    table([{ t: "Loan", k: "loan_id" }, { t: "Portfolio", k: "portfolio_id" }, { t: "Policy", f: (r) => `${r.policy_id} v${r.policy_version}` },
      { t: "State", f: (r) => pill(r.state) }, { t: "Decision", f: (r) => pill(r.decision_status) },
      { t: "Recommended", n: 1, f: (r) => fmt(r.recommended_amount) }, { t: "Principal", n: 1, f: (r) => fmt(r.principal) },
      { t: "Stage", f: (r) => stagePill(r.stage) }, { t: "Call", f: (r) => r.call_open ? pill("open") : "—" },
      { t: "Monitored", f: (r) => r.last_monitored_on || "—" }],
      list, (r) => { S.loan = r.loan_id; go("loans"); }), detail);
}

async function renderLoanDetail(id) {
  const [v, led] = await Promise.all([api(`/product/loans/${encodeURIComponent(id)}`), api(`/product/loans/${encodeURIComponent(id)}/ledger`)]);
  const a = v.assessment || {}, mon = v.latest_monitoring || {};
  const kv = (rows) => h("table", {}, h("tbody", {}, rows.map(([k, x]) => h("tr", {}, h("td", {}, k), h("td", { class: "n" }, x)))));
  const prof = (p) => p ? `EL ${pct(p.expected_loss_lifetime, 3)} · call within 5 sessions ${pct(p.p_first_call_5_sessions, 1)} · sale ${pct(p.p_sale, 1)} · loss ${pct(p.p_loss, 2)}` : "—";
  const act = async (path, body) => { try { await api(path, { method: "POST", body }); go("loans"); } catch (e) { window.alert(e.message); } };
  const book = async () => { const amt = window.prompt(`Simulated drawdown amount (at most ${fmt(v.recommended_amount)}):`, String(v.recommended_amount || ""));
    if (!amt) return; const reason = ask("Reason (min 10 characters):"); if (!reason) return; act(`/product/loans/${encodeURIComponent(id)}/book`, { amount: Number(amt), reason }); };
  return h("div", {}, h("h3", {}, `Loan ${id} — ${v.state}${v.simulated ? " (simulated)" : ""}`),
    h("div", { class: "row" },
      v.state === "evaluated" ? h("button", { onclick: book }, "Book (simulated)…") : null,
      ["evaluated", "declined"].includes(v.state) ? h("button", { class: "ghost", onclick: () => act(`/product/loans/${encodeURIComponent(id)}/evaluate`) }, "Re-evaluate") : null,
      ["active", "in_recovery"].includes(v.state) ? h("button", { class: "ghost", onclick: () => act(`/product/loans/${encodeURIComponent(id)}/monitor`) }, "Monitor now") : null,
      ["active", "in_recovery"].includes(v.state) ? h("button", { class: "ghost", onclick: () => act(`/product/loans/${encodeURIComponent(id)}/refresh-capacity`) }, "Refresh capacity") : null),
    h("h3", {}, "Assessment"),
    a.decision_status ? kv([["Decision status", h("span", {}, pill(a.decision_status),
        String(a.decision_status).startsWith("CONFIRMED") ? "" : " — not a lending recommendation: independent paths did not confirm it")],
      ["Assessment outcome", h("span", { "data-field": "assessment_outcome" },
        a.assessment_outcome && a.assessment_outcome.code ? `${a.assessment_outcome.code}${a.assessment_outcome.reason ? " — " + a.assessment_outcome.reason : ""}` : "—")],
      ["Collateral value", fmt(a.collateral_value)],
      // The CRI capacity shown as a capacity is the independently verified one; the in-sample
      // search result is labelled as such when independent paths did not confirm it.
      ["CRI capacity (independently verified)", h("span", { "data-field": "cri_capacity_verified_amount" },
        a.cri_capacity_verified_amount != null ? `${fmt(a.cri_capacity_verified_amount)} (${pct(a.cri_capacity_verified_amount / Math.max(a.collateral_value || 0, 1e-12), 2)})`
          : "not independently confirmed")],
      ["CRI search result (in-sample)", h("span", { "data-field": "cri_amount" }, `${fmt(a.cri_amount)} (${pct(a.cri_ltv, 2)})`
        + (a.cri_capacity_verified_amount != null && Math.abs(a.cri_capacity_verified_amount - a.cri_amount) < 0.5 ? " — confirmed" : " — estimate, not confirmed on independent paths"))],
      ["Institutional maximum", h("span", { "data-field": "institutional_maximum" }, `${fmt(a.institutional_maximum)} (${pct(a.institutional_maximum_ltv, 2)})`)],
      [h("b", {}, "Approved = MIN(CRI, institutional maximum)"), h("b", { "data-field": "approved_amount" }, `${fmt(a.approved_amount)} (${pct(a.approved_ltv, 2)})`)],
      ["Binding constraint", h("span", { "data-field": "binding_constraint" }, a.binding_constraint || "—")],
      ["Requested", a.requested_amount ? `${fmt(a.requested_amount)} — ${a.requested_within_recommendation ? "within" : "ABOVE"} the recommendation` : "—"],
      ["Profile at CRI amount", prof(a.profile_at_cri_capacity)], ["Profile at approved", prof(a.profile_at_approved)],
      ["Profile at requested", (a.profile_at_requested && a.profile_at_requested.hypothetical ? "HYPOTHETICAL (outside approved limits): " : "") + prof(a.profile_at_requested)],
      ["Profile at institutional maximum", (a.profile_at_institutional_maximum && a.profile_at_institutional_maximum.hypothetical ? "HYPOTHETICAL: " : "") + prof(a.profile_at_institutional_maximum)]]) : h("div", { class: "muted" }, `No assessment yet (job ${v.evaluation_job_id || "—"}).`),
    a.qualification && a.qualification !== "qualified" ? h("div", { class: "notice", "data-field": "qualification" }, `Provisional: ${a.qualification}`) : null,
    a.time_to_cash ? ttcPanel(a.time_to_cash) : null,
    a.call_outlook ? outlookPanel(a.call_outlook) : null,
    whatIfBox(id),
    (a.explanation || []).length ? h("ul", { class: "small" }, a.explanation.map((x) => h("li", {}, x))) : null,
    h("h3", {}, "Monitoring"),
    mon.as_of ? kv([["As of", mon.as_of + (mon.simulated_prices ? " (simulated prices)" : "")], ["Stage", stagePill(mon.stage)],
      ["Recommended action", mon.recommended_action || "—"],
      ["Margin call possible within 5 trading days", h("span", { "data-field": "margin_call_warning" }, mon.margin_call_warning
        ? h("span", {}, pill(mon.margin_call_warning.active ? "warning" : "ok"), " ", mon.margin_call_warning.reading) : "—")],
      ["Chance of a margin call during the rest of the loan", mon.term_outlook ? pct(mon.term_outlook.p_margin_call_during_term, 0) : "—"],
      ["Margin calls (current data)", mon.call_outlook ? h("ul", {}, (mon.call_outlook.plain || []).map((x) => h("li", {}, x))) : "—"],
      ["Latest stress test (add-on, credits)", h("span", { "data-field": "stress_test" }, v.stress_test
        ? h("span", {}, pill(v.stress_test.disagreement ? "warning" : "ok"), ` ${v.stress_test.as_of}: ${v.stress_test.comparison || ""}`)
        : (v.stress_test_last_queued ? `queued ${v.stress_test_last_queued.as_of} (${v.stress_test_last_queued.trigger}, ${v.stress_test_last_queued.credits} credits)` : "none"))],
      ["Obligation", fmt(mon.debt)], ["Pending sale proceeds", fmt(mon.pending_proceeds)],
      ["Collateral value", fmt(mon.collateral_value)], ["Safe waiting (sessions)", mon.safe_waiting_sessions ?? "—"],
      ["Warning level", `${fmt(mon.warning_level)} — ${mon.warning_basis || ""}`], ["Restoration level", fmt(mon.restoration_level)],
      ["Capacity used for Stage 1", h("span", { "data-field": "capacity_freshness" }, mon.capacity_freshness ? (mon.capacity_freshness.fresh
        ? `${fmt(mon.capacity_freshness.current_capacity)} as of ${mon.capacity_freshness.as_of} (${mon.capacity_freshness.age_sessions} sessions old)`
        : `STALE or missing — refresh ${mon.capacity_freshness.refresh_job_queued ? "queued (" + mon.capacity_freshness.refresh_job_queued + ")" : "pending"}`) : "—")],
      ["Forward conditional risk (cached)", h("span", { "data-field": "conditional_risk" }, mon.conditional_risk ? `EL from now ${pct(mon.conditional_risk.expected_loss_from_now, 3)} · as of ${mon.conditional_risk.as_of} · ${mon.conditional_risk.label}` : "computing asynchronously…")]]) : h("div", { class: "muted" }, "Not monitored yet."),
    mon.recoverable_by_action_delay ? table([{ t: "Action", k: "k" }, { t: "Delay (sessions)", n: 1, f: (r) => r.delay_sessions }, { t: "Recoverable obligation", n: 1, f: (r) => fmt(r.recoverable_obligation) }],
      Object.entries(mon.recoverable_by_action_delay).map(([k, x]) => ({ k, ...x })).sort((p, q) => p.delay_sessions - q.delay_sessions)) : null,
    h("h3", {}, "Monitoring history"),
    table([{ t: "As of", k: "as_of" }, { t: "Status", f: (r) => pill(r.status) }, { t: "Stage", f: (r) => stagePill(r.stage) }, { t: "Action", k: "recommended_action" }, { t: "Seconds", n: 1, f: (r) => fmt(r.seconds, 1) }], v.monitoring_history || []),
    h("h3", {}, "Recommendations"),
    table([{ t: "Kind", k: "kind" }, { t: "Status", f: (r) => pill(r.status) }, { t: "Approvals", f: (r) => `${(r.approvals || []).length}/${r.approvals_required}` }, { t: "As of", k: "as_of" }], v.recommendations || []),
    h("h3", {}, "Simulated ledger"),
    table([{ t: "Date", k: "value_date" }, { t: "Kind", f: (r) => pill(r.kind) }, { t: "Amount", n: 1, f: (r) => fmt(r.amount, 2) }, { t: "Instrument", f: (r) => r.instrument || "" },
      { t: "Quantity", n: 1, f: (r) => r.quantity ? fmt(r.quantity, 2) : "" }, { t: "Price", n: 1, f: (r) => r.price ? fmt(r.price, 4) : "" },
      { t: "Settles", f: (r) => r.settles_on ? `${r.settles_on}${r.settled ? " ✓" : ""}` : "" }, { t: "Note", f: (r) => h("span", { class: "small" }, r.ref || "") }], led.entries || []));
}

async function renderAnalyst() {
  const q = h("textarea", { rows: 3, style: "width:100%", placeholder: "e.g. Which loans are closest to a formal call, and why?" });
  const out = h("div", {});
  const audit = await api("/product/analyst/audit?limit=20");
  const askIt = async () => {
    out.replaceChildren(h("div", { class: "muted" }, "Investigating…"));
    try {
      const r = await api("/product/analyst/ask", { method: "POST", body: { question: q.value } });
      out.replaceChildren(card(h("div", {}, pill(r.status), " ", h("span", { class: "small muted" }, `engine ${r.provenance.engine || "—"} · read-only`)),
        h("p", { "data-field": "analyst_answer" }, r.answer),
        h("div", { class: "small" }, "Tools used: ", (r.tool_calls || []).map((t) => `${t.tool}${t.ok ? "" : " (refused)"}`).join(", ") || "none"),
        r.ungrounded && r.ungrounded.length ? h("div", { class: "small" }, "Withheld figures: " + r.ungrounded.join("; ")) : null,
        h("div", { class: "small muted" }, `Usage: ${(r.usage || {}).input_tokens || 0} in / ${(r.usage || {}).output_tokens || 0} out tokens; audit head ${(r.audit || {}).head ? r.audit.head.slice(0, 12) : "—"}`)));
    } catch (e) { out.replaceChildren(errorBox(e)); }
  };
  return h("div", {}, h("h2", {}, "CRI Analyst (successor engine, read-only)"),
    h("div", { class: "notice" }, "The Analyst reads this tenant's sandbox book through read-only tools. Every figure is checked against tool results; it cannot approve, book, call or sell."),
    card(q, h("div", { class: "row" }, h("button", { onclick: askIt }, "Ask"))), out,
    h("h3", {}, `Audit (${audit.length} records, chain ${audit.integrity})`),
    table([{ t: "At", k: "at" }, { t: "Kind", k: "kind" }, { t: "Tool / status", f: (r) => r.tool || r.status || "" }, { t: "Outcome", f: (r) => r.outcome || "" }],
      (audit.records || []).slice().reverse()));
}

async function renderIntelligence() {
  const st = await api("/admin/intelligence/status");
  return h("div", {}, h("h2", {}, "Intelligence governance"),
    h("div", { class: "notice" }, `Approvers configured: ${st.approvers_configured ? "yes" : "no (approvals and rollbacks are disabled)"}. No pipeline, agent, federation participant or Analyst can approve a model. Lending-parameter fingerprint ${st.lending_parameter_fingerprint.slice(0, 16)}.`),
    table([{ t: "Stream", k: "stream" }, { t: "Records", n: 1, k: "length" }, { t: "Integrity", f: (r) => pill(r.integrity === "verified" ? "verified" : "FAILED") }, { t: "Head", f: (r) => h("span", { class: "mono small" }, (r.head || "").slice(0, 16)) }],
      Object.values(st.streams)),
    h("h3", {}, "Models"),
    table([{ t: "Model", k: "key" }, { t: "Stage", f: (r) => pill(r.stage) }, { t: "Origin", k: "origin" }, { t: "Data through", k: "data_through" }, { t: "Approvals", n: 1, k: "approvals" }], st.models || []),
    h("h3", {}, "Scheduled workflow runs"),
    table([{ t: "Day", k: "day" }, { t: "Attempt", n: 1, k: "attempt" }, { t: "Status", f: (r) => pill(r.status) }, { t: "Lending unchanged", f: (r) => String(r.lending_parameters_unchanged ?? "—") }, { t: "Error", f: (r) => r.error || "" }], st.workflows || []));
}

async function renderRecs() {
  const recs = (await api("/product/recommendations?status=open")).recommendations || [];
  const decide = async (r, approve) => { const reason = ask(`${approve ? "Approve" : "Reject"} ${r.kind} for ${r.loan_id}? Reason (min 10 characters):`); if (!reason) return;
    try { const o = await api(`/product/recommendations/${encodeURIComponent(r.rec_id)}/decision`, { method: "POST", body: { approve, reason } });
      if (o.status === "open") window.alert(`Approval recorded (${o.approvals}/${o.approvals_required}); a different approver must also approve.`); go("recs"); } catch (e) { window.alert(e.message); } };
  return h("div", {}, h("h2", {}, "Open recommendations"),
    h("div", { class: "notice" }, "Recovery orders need two different approvers (four-eyes). Execution is simulated in the sandbox."),
    table([{ t: "Loan", k: "loan_id" }, { t: "Kind", f: (r) => pill(r.kind) }, { t: "As of", k: "as_of" }, { t: "Summary", f: (r) => h("span", { class: "small" }, r.body.summary || "") },
      { t: "Plan", f: (r) => r.body.plan ? h("span", { class: "small mono" }, JSON.stringify(r.body.plan.order_quantity || r.body.plan.reason || {})) : (r.body.plan_status || "—") },
      { t: "Approvals", f: (r) => `${(r.approvals || []).length}/${r.approvals_required}` },
      { t: "", f: (r) => h("span", {}, h("button", { onclick: (e) => { e.stopPropagation(); decide(r, true); } }, "Approve…"), " ",
        h("button", { class: "ghost", onclick: (e) => { e.stopPropagation(); decide(r, false); } }, "Reject…")) }], recs));
}

async function renderSandbox() {
  const who = await api("/product/whoami");
  const market = h("select", {}, ["NGX", "US", "CRYPTO"].map((m) => h("option", { value: m, selected: m === (S.market || "NGX") }, m)));
  market.onchange = () => { S.market = market.value; go("sandbox"); };
  const mk = S.market || "NGX";
  const [clk, ovs, pfs] = await Promise.all([api(`/product/sandbox/clock?market=${mk}`), api("/product/sandbox/market-overlays"), api("/product/portfolios")]);
  const msg = h("span", { class: "small muted" });
  const run = async (fn) => { try { await fn(); go("sandbox"); } catch (e) { msg.textContent = e.message; } };
  const adv = h("input", { type: "number", value: "1", min: "1", max: "63", style: "width:5em" });
  const sym = h("input", { placeholder: "symbol" }), mult = h("input", { type: "number", step: "0.01", value: "0.8", style: "width:6em" });
  return h("div", {}, h("h2", {}, "Sandbox controls"),
    h("div", { class: "notice" }, `Tenant kind: ${who.tenant_kind}. Product roles: ${who.product_roles.join(", ")}. Simulated clock and overlays exist only for sandbox tenants; overlaid prices are hypothetical and never evidence.`),
    card(h("div", { class: "row" }, market, h("b", {}, `As of ${clk.as_of}`), h("span", { class: "small muted" }, `history ${clk.history_starts} – ${clk.history_ends}`),
      adv, h("button", { onclick: () => run(() => api("/product/sandbox/clock/advance", { method: "POST", body: { market: mk, sessions: Number(adv.value) } })) }, "Advance sessions"),
      h("button", { class: "ghost", onclick: () => run(() => api("/product/monitoring/run", { method: "POST", body: {} })) }, "Run monitoring pass"), msg)),
    h("h3", {}, "Market overlays"),
    card(h("div", { class: "row" }, sym, mult, h("button", { onclick: () => { const reason = ask("Reason for the overlay (min 10 characters):"); if (!reason) return;
      run(() => api("/product/sandbox/market-overlays", { method: "POST", body: { market: mk, symbol: sym.value, effective_on: clk.as_of, multiplier: Number(mult.value), reason } })); } }, "Add overlay from today"))),
    table([{ t: "Symbol", k: "symbol" }, { t: "From", k: "effective_on" }, { t: "Multiplier", n: 1, k: "multiplier" }, { t: "Active", f: (r) => r.active ? "yes" : "no" }, { t: "Reason", k: "reason" },
      { t: "", f: (r) => r.active ? h("button", { class: "ghost", onclick: () => run(() => api(`/product/sandbox/market-overlays/${r.overlay_id}`, { method: "DELETE" })) }, "Remove") : "" }], ovs.overlays || []),
    h("h3", {}, "Registered collateral portfolios"),
    table([{ t: "Portfolio", k: "portfolio_id" }, { t: "Borrower", k: "borrower_ref" }, { t: "Market", k: "market" },
      { t: "Holdings", f: (r) => h("span", { class: "mono small" }, r.holdings.map((x) => `${x.symbol} ${fmt(x.quantity, 2)}`).join(", ")) }, { t: "Status", f: (r) => pill(r.status) }], pfs.portfolios || []));
}

// ---------------------------------------------------------------- session
function showLogin(message) {
  $("shell").hidden = true; $("login").hidden = false;
  $("main").replaceChildren();
  $("login-error").textContent = message || "";
  $("login-key").value = ""; $("login-key").focus();
  window.scrollTo(0, 0);
}

function showApp() {
  $("login").hidden = true; $("shell").hidden = false;
  $("login-key").value = ""; $("login-error").textContent = "";
  window.scrollTo(0, 0);
}

async function start() {
  // Authenticate and load the session before revealing the application, so a
  // failure leaves the login screen in place and nothing renders underneath it.
  const who = await api("/platform/whoami");
  const c = await api("/platform/controls");
  let tenants = null;
  if (who.role === "admin") tenants = (await api("/admin/tenants")).tenants || [];
  S.who = who;
  $("env").textContent = S.who.environment;
  $("who").textContent = `${S.who.role} · ${S.who.tenant_id}`;
  $("safety").textContent = (!c.controls.lending_enabled && !c.controls.liquidation_execution_enabled)
    ? "Lending disabled · liquidation advisory only" : "Warning: lending or execution enabled";
  const sel = $("tenant-select");
  if (tenants) {
    sel.hidden = false;
    sel.replaceChildren(...tenants.filter((x) => x.kind !== "internal").map((x) => h("option", { value: x.tenant_id }, x.tenant_id)));
    S.tenant = sessionStorage.getItem("cri_tenant") || (tenants.find((x) => x.kind === "sandbox") || tenants[0] || {}).tenant_id;
    sel.value = S.tenant; sel.onchange = () => { S.tenant = sel.value; sessionStorage.setItem("cri_tenant", S.tenant); S.account = null; go(S.tab); };
  } else { sel.hidden = true; S.tenant = null; }
  showApp();
  go("loans");
}

document.addEventListener("DOMContentLoaded", () => {
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault(); S.key = $("login-key").value.trim(); $("login-error").textContent = "";
    if (!S.key) { showLogin("Enter an API key, or sign in with Google."); return; }
    try { await start(); sessionStorage.setItem("cri_key", S.key); }
    catch (err) { S.key = null; S.who = null; showLogin(err.message || "Sign-in failed"); }
  });
  $("logout").addEventListener("click", async () => {
    if (!S.key) { try { await fetch("/console/auth/logout", { method: "POST", credentials: "same-origin" }); } catch { /* signed out locally */ } }
    sessionStorage.clear(); S.key = null; S.who = null; S.tenant = null; S.account = null;
    showLogin("Signed out.");
  });
  fetch("/console/auth/config").then((r) => r.json()).then((c) => { $("google-signin").hidden = !c.google; }).catch(() => {});
  if (new URLSearchParams(location.search).get("signin") === "failed") showLogin("Google sign-in was refused for this account.");
  const saved = sessionStorage.getItem("cri_key");
  if (saved) {
    S.key = saved;
    start().catch(() => { sessionStorage.clear(); S.key = null; showLogin("Session expired. Sign in again."); });
  } else {
    start().catch(() => { /* no staff session: stay on the sign-in screen */ });
  }
});
