// Preview mode: a sample book for Tiva Finance (sample loans and borrowers) answering the same
// requests as the product API, in the same shapes, entirely in the browser. Nothing here is
// real market data or a real assessment; the interface labels preview mode on every screen.

const today = new Date();
const iso = (d) => d.toISOString().slice(0, 10);
const addDays = (n) => { const d = new Date(today); d.setUTCDate(d.getUTCDate() + n); return iso(d); };
const at = (minsAgo) => new Date(Date.now() - minsAgo * 60000).toISOString();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const rid = (p) => `${p}_${Math.random().toString(16).slice(2, 14)}`;

// instrument: price, bid, daily volatility, shares per session (typical volume), name
const INSTR = {
  NGX: {
    ZENITHBANK: [70.15, 70.10, 0.021, 9.0e6, "Zenith Bank"], MTNN: [248.10, 247.95, 0.018, 1.1e6, "MTN Nigeria"],
    DANGCEM: [512.40, 511.90, 0.016, 2.1e5, "Dangote Cement"], GTCO: [61.20, 61.15, 0.022, 7.5e6, "Guaranty Trust Holding"],
    ACCESSCORP: [24.85, 24.80, 0.026, 1.6e7, "Access Holdings"], AIRTELAFRI: [2210, 2205, 0.015, 4.0e4, "Airtel Africa"],
    SEPLAT: [5650, 5640, 0.019, 2.5e4, "Seplat Energy"], BUACEMENT: [98.5, 98.3, 0.017, 6.0e5, "BUA Cement"],
    NESTLE: [1480, 1476, 0.014, 3.0e4, "Nestlé Nigeria"], FBNH: [31.4, 31.35, 0.028, 1.2e7, "FBN Holdings"],
  },
  US: {
    AAPL: [238.4, 238.38, 0.016, 5.5e7, "Apple"], MSFT: [468.2, 468.17, 0.014, 2.1e7, "Microsoft"], NVDA: [182.5, 182.48, 0.029, 2.2e8, "NVIDIA"],
    JPM: [262.1, 262.07, 0.015, 9.0e6, "JPMorgan Chase"], SPY: [641.3, 641.29, 0.010, 6.5e7, "SPDR S&P 500 ETF"], KO: [70.2, 70.19, 0.010, 1.4e7, "Coca-Cola"],
  },
  CRYPTO: {
    BTC: [92450, 92438, 0.032, 2.4e4, "Bitcoin"], ETH: [3380, 3379.2, 0.041, 3.1e5, "Ether"], SOL: [168.2, 168.15, 0.055, 3.2e6, "Solana"],
    USDT: [0.9997, 0.99965, 0.0006, 5.2e7, "Tether USD (stablecoin)"],
    USDC: [0.9999, 0.99985, 0.0005, 8.0e6, "USD Coin (stablecoin)"], USDG: [1.0, 0.99995, 0.0004, 1.5e6, "Global Dollar (stablecoin)"],
  },
};
const MKT = { NGX: { ccy: "NGN", call: 0.776, notice: 0.74, sell: 0.85, cap: 0.6 }, US: { ccy: "USD", call: 0.77, notice: 0.735, sell: 0.84, cap: 0.6 }, CRYPTO: { ccy: "USD", call: 0.70, notice: 0.66, sell: 0.78, cap: 0.4 },
  // Multi-market collateral and naira loans on dollar collateral (9 Dec 2026).
  "US+CRYPTO": { ccy: "USD", call: 0.74, notice: 0.705, sell: 0.815, cap: 0.5 }, ALL: { ccy: "USD", call: 0.74, notice: 0.705, sell: 0.815, cap: 0.5 }, "ALL@NGN": { ccy: "NGN", call: 0.74, notice: 0.705, sell: 0.815, cap: 0.5 }, "US@NGN": { ccy: "NGN", call: 0.75, notice: 0.715, sell: 0.82, cap: 0.55 },
  "CRYPTO@NGN": { ccy: "NGN", call: 0.68, notice: 0.64, sell: 0.76, cap: 0.35 }, "US+CRYPTO@NGN": { ccy: "NGN", call: 0.72, notice: 0.685, sell: 0.795, cap: 0.45 } };
const SPY = { NGX: 252, US: 252, CRYPTO: 365, "US+CRYPTO": 252, ALL: 252, "ALL@NGN": 252, "US@NGN": 252, "CRYPTO@NGN": 365, "US+CRYPTO@NGN": 252 };
const USD_NGN = 1393.67;   // sample official rate for preview runs
const baseOf = (m) => String(m).split("@")[0];
const partsOf = (m) => (baseOf(m) === "ALL" ? ["CRYPTO", "NGX", "US"] : baseOf(m).split("+"));
const symMarket = (m, sym) => partsOf(m).find((x) => INSTR[x]?.[sym]) || partsOf(m)[0];
// An instrument as the loan sees it: prices in the loan's currency (naira loans convert dollars).
function ins(m, sym) {
  const i = INSTR[symMarket(m, sym)]?.[sym]; if (!i) return undefined;
  const k = String(m).endsWith("@NGN") ? USD_NGN : 1;
  return k === 1 ? i : [i[0] * k, i[1] * k, i[2], i[3], i[4]];
}

// ---------------------------------------------------------------- sample figures (illustrative only; not Lombard's method)
const erf = (x) => { const t = 1 / (1 + 0.3275911 * Math.abs(x)); const y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-x * x); return x >= 0 ? y : -y; };
const Phi = (x) => 0.5 * (1 + erf(x / Math.SQRT2));
function pHit(fall, sigma, n) { if (fall <= 0) return 1; if (n <= 0) return 0; const z = Math.log(1 - Math.min(fall, 0.999)) / (sigma * Math.sqrt(n)); return Math.min(1, 2 * Phi(z)); }
function portfolioSigma(hs, market) {
  let v = 0, tot = 0;
  for (const [sym, q] of hs) { const i = ins(market, sym); const w = q * i[0]; v += w * i[2]; tot += w; }
  return tot ? (v / tot) * 0.85 : 0.02; // diversification haircut
}
function holdingsView(hs, market) {
  return hs.map(([sym, q]) => {
    const i = ins(market, sym); const mv = q * i[0]; const sm = symMarket(market, sym);
    const sessions = Math.max(0.1, q / (i[3] * 0.10));
    return { holding: `${sm}:${sym}:${MKT[market].ccy}:${sm === "CRYPTO" ? "CRYPTO" : "LISTED_EQUITY"}`, market_value: mv, sessions_to_sell: +sessions.toFixed(1),
      _days: Math.ceil(sessions) + 2, _cost: 0.0025 + 0.002 * Math.min(3, sessions) };
  });
}
const value = (hs, market) => hs.reduce((s, [sym, q]) => s + q * ins(market, sym)[0], 0);

function outlook(ltv, call, sigma, sessions) {
  const fall = 1 - ltv / call;
  const p = (n) => pHit(fall, sigma, n);
  return { call_ltv: call, ltv_now: ltv, fall_to_call: fall, sessions, p_call_within: { 5: p(5), 21: p(21), 63: p(63) }, p_call_during_term: p(sessions),
    when_called: { earliest_likely_sessions: Math.max(1, Math.round(sessions * 0.2)), median_sessions: Math.round(sessions * 0.5) },
    plain: [`At an LTV of ${(ltv * 100).toFixed(0)}%, a margin call happens if the collateral falls ${(fall * 100).toFixed(0)}% from today's value.`] };
}

function assess(pf, policy, requested) {
  const m = pf.market, hs = pf.holdings.map((h) => [h.symbol, h.quantity]);
  const v = value(hs, m), sigma = portfolioSigma(hs, m), H = holdingsView(hs, m);
  const tar = Math.max(...H.map((x) => x._days));
  const bad = 2.33 * sigma * Math.sqrt(tar), cost = H.reduce((s, x) => s + x._cost * x.market_value, 0) / v;
  const call = Math.min(0.95, 1 / (1 + bad + cost + 0.008));
  const cushion = 1.28 * sigma * Math.sqrt(21);
  const cri_ltv = call * (1 - cushion);
  const lp = policy.body.lender_policy || {};
  const cap = (baseOf(m) === "CRYPTO" ? lp.crypto_ltv : (baseOf(m) === "US+CRYPTO" || baseOf(m) === "ALL") ? Math.min(lp.listed_equity_ltv ?? 1, lp.crypto_ltv ?? 1) : lp.listed_equity_ltv) ?? MKT[m].cap;
  const cri = Math.floor((v * cri_ltv) / 1000) * 1000, inst = Math.floor((v * cap) / 1000) * 1000;
  const rec = Math.min(cri, inst);
  const sessions = Math.round((policy.body.contract?.tenor_days || 91) * (SPY[m] / 365));
  const by = []; for (let l = 0.1; l <= 0.901; l += 0.05) by.push({ ltv: +l.toFixed(2), p_call_during_term: pHit(1 - l / call, sigma, sessions) });
  const at_req = requested ? outlook(requested / v, call, sigma, sessions) : null;
  const binding = rec === inst ? "institutional maximum" : "time-to-cash capacity";
  const ok = !requested || requested <= rec;
  return {
    outcome: "EVALUATED", method: "time_to_cash", decision_status: "CONFIRMED", status_text: "time-to-cash decision; confirmed by an independent resampling",
    assessment_outcome: { code: "CAPACITY_SUPPORTED", meaning: "a positive exposure is supported and independently verified", reason: `binding: ${binding}` },
    collateral_value: v, collateral_market_value: v, requested_amount: requested || null, recommended_amount: rec, recommended_ltv: rec / v,
    approved_amount: rec, approved_ltv: rec / v, cri_amount: cri, cri_ltv: cri / v, risk_capacity: cri, risk_capacity_ltv: cri / v,
    institutional_maximum: inst, institutional_maximum_ltv: inst / v, institutional_ceiling: inst, binding_constraint: binding,
    requested_within_recommendation: ok, qualification: "qualified",
    cri_capacity_verification: { confirmed: true, method: "independent resampling", difference: 0.0011, tolerance: 0.01 },
    monitoring_reference: { call_ltv: call, call_amount: v * call },
    call_outlook: { at_approved: { ...outlook(rec / v, call, sigma, sessions), by_starting_ltv: by }, at_requested: at_req },
    time_to_cash: { call_ltv: call, holdings: H },
    explanation: ["Sample assessment for preview mode."],
    seconds: 2.4,
  };
}

function monitoring(loan) {
  const pf = S.portfolios[loan.portfolio_id], m = loan.market;
  const hs = pf.holdings.map((h) => [h.symbol, h.quantity]);
  const v = value(hs, m) + (pf.cash || 0), sigma = portfolioSigma(hs, m), mk = MKT[m];
  const debt = loan._debt, ltv = debt / v;
  const sessions = Math.max(1, Math.round((Date.parse(loan._maturity) - Date.now()) / 86400000 * (SPY[m] / 365)));
  const stage = ltv >= mk.sell ? 4 : ltv >= mk.call ? 3 : ltv >= mk.notice ? 1 : 0;
  const labels = ["performing", "warning: restrict new borrowing", "escalated advisory", "formal margin call", "urgent recovery"];
  const fallToNotice = 1 - ltv / mk.notice;
  const safe = stage ? 0 : Math.max(1, Math.round(Math.pow(fallToNotice / (2.33 * sigma), 2)));
  const actions = ["none; safe to wait " + safe + " session(s) before a call would be required", "restrict new borrowing; advise the borrower", "advise the borrower", "issue a formal margin call", "urgent recovery now (remaining grace unsafe)"];
  return {
    loan_id: loan.loan_id, as_of: iso(today), status: "MONITORED", stage, stage_label: labels[stage], recommended_action: actions[stage], debt, collateral_value: v,
    safe_waiting_sessions: safe, warning_level: v * mk.notice, restoration_level: v * (mk.notice - 0.02),
    recoverable_by_action_delay: { call_and_grace: { delay_sessions: 2, recoverable_obligation: v * mk.sell } },
    call_outlook: outlook(ltv, mk.call, sigma, sessions), term_outlook: { p_margin_call_during_term: pHit(1 - ltv / mk.call, sigma, sessions) },
    margin_call_warning: { active: stage >= 1 || pHit(1 - ltv / mk.call, sigma, 5) > 0.2, horizon_sessions: 5, bad_week_fall: 2.33 * sigma * Math.sqrt(5),
      reading: stage ? "a margin call is likely within 5 trading days after a bad week" : `no margin call expected within 5 trading days even after a bad week (a ${(2.33 * sigma * Math.sqrt(5) * 100).toFixed(1)}% fall)` },
    freshness: { data_as_of: iso(today), data_frequency: m === "CRYPTO" ? "bid/ask every 5 minutes (preview)" : "live quotes (preview)", calculated_at: at(3), calculation_interval_minutes: 5, trigger: "schedule" },
  };
}

// ---------------------------------------------------------------- sample institution
let S;
function seed() {
  S = { portfolios: {}, loans: {}, recs: {}, events: [], jobs: {}, credits: 1240, creditEntries: [], policies: [], seq: 20520,
    invites: [], members: [
    { email: "gilchrist.e@tivafinance.com", display_name: "Gilchrist Emeremgini", access: "approver", status: "active", last_signin_at: at(5) },
    { email: "tunde.bakare@example.com", display_name: "Tunde Bakare", access: "approver", status: "active", last_signin_at: at(90) },
    { email: "kemi.ade@example.com", display_name: "Kemi Adeyemi", access: "operator", status: "active", last_signin_at: at(60 * 26) },
    { email: "audit@example.com", display_name: "Internal Audit", access: "viewer", status: "active", last_signin_at: null }],
    hooks: [{ endpoint_id: "whe_preview01", url: "https://risk-events.example.com/lombard/events", event_types: ["*"], active: true, created_at: at(60 * 24 * 60) }] };
  const pol = (id, v, status, market, label, ltvKey, ltv, extra = {}) => S.policies.push({ policy_id: id, version: v, status, created_by: "Tunde Bakare", created_at: at(60 * 24 * (status === "approved" ? 40 : 1)),
    approved_by: status === "approved" ? "Gilchrist Emeremgini" : null, approved_at: status === "approved" ? at(60 * 24 * 39) : null,
    body: { label, market, lender_policy: { [ltvKey]: ltv }, contract: { tenor_days: 91, annual_rate: MKT[market].ccy === "NGN" ? 0.245 : 0.095, margin_call_grace_sessions: 1, settlement_days: market === "CRYPTO" ? 0 : market === "NGX" ? 2 : 1, amortisation: "bullet", interest_treatment: "capitalised" },
      recovery: { approvals_required: 2, borrower_at_maturity: "repay", borrower_cures_calls: true }, monitoring: { monitoring: "cri", restore_to: "escalation_clear" }, recovery_target: "notice",
      time_to_cash: { first_month_call_share: 0.1 }, stress_test: { loans_in_trouble: true, rotation_sessions: 21 }, ...extra } });
  pol("ngx-margin", 3, "approved", "NGX", "NGX margin lending", "listed_equity_ltv", 0.6);
  pol("us-margin", 2, "approved", "US", "US securities-backed lending", "listed_equity_ltv", 0.6);
  pol("crypto-lombard", 1, "approved", "CRYPTO", "Crypto-backed lending", "crypto_ltv", 0.4);
  pol("us-crypto", 1, "approved", "ALL", "All markets, dollar loans", "listed_equity_ltv", 0.6, { lender_policy: { listed_equity_ltv: 0.6, etf_ltv: 0.6, crypto_ltv: 0.4 } });
  pol("naira-on-dollar", 1, "approved", "US+CRYPTO@NGN", "Naira loans on US shares and crypto", "listed_equity_ltv", 0.55,
    { lender_policy: { listed_equity_ltv: 0.55, etf_ltv: 0.55, crypto_ltv: 0.35 }, currency_conversion: { cost: 0, settlement_days: 0 } });
  pol("ngx-margin", 4, "draft", "NGX", "NGX margin lending", "listed_equity_ltv", 0.55, { recovery_target: "notice_1in10" });

  const L = [
    ["LN-20412", "Kestrel Foods Ltd", "NGX", [["ZENITHBANK", 840000], ["MTNN", 80000], ["DANGCEM", 30000]], 0.869, 41, "ngx-margin"],
    ["LN-20388", "O. Balogun", "CRYPTO", [["BTC", 4.2], ["ETH", 38]], 0.792, 52, "crypto-lombard"],
    ["LN-20481", "Adebayo Holdings Ltd", "NGX", [["MTNN", 520000], ["ZENITHBANK", 2600000]], 0.794, 18, "ngx-margin"],
    ["LN-20455", "Harbor Lane LLC", "US", [["NVDA", 21000], ["MSFT", 3200]], 0.786, 27, "us-margin"],
    ["LN-20433", "Tobi Adeyemi", "NGX", [["SEPLAT", 21000], ["GTCO", 900000]], 0.781, 33, "ngx-margin"],
    ["LN-20502", "Ifeoma Nwosu", "NGX", [["AIRTELAFRI", 36000], ["FBNH", 1500000]], 0.745, 12, "ngx-margin"],
    ["LN-20517", "Sterling Bay Partners", "US", [["AAPL", 60000], ["SPY", 22000], ["JPM", 18000]], 0.52, 6, "us-margin"],
    ["LN-20509", "Okafor & Sons", "NGX", [["DANGCEM", 140000], ["BUACEMENT", 900000]], 0.51, 9, "ngx-margin"],
    ["LN-20496", "Lagos Atlantic Fund", "NGX", [["ZENITHBANK", 5200000], ["GTCO", 4400000], ["NESTLE", 60000]], 0.57, 14, "ngx-margin"],
    ["LN-20470", "Halden Ridge Trust", "US", [["SPY", 46000], ["KO", 80000]], 0.55, 21, "us-margin"],
    ["LN-20462", "Chiamaka Eze", "CRYPTO", [["BTC", 1.6], ["SOL", 2400]], 0.33, 24, "crypto-lombard"],
    ["LN-20447", "Ridgeway Capital", "NGX", [["MTNN", 1300000], ["AIRTELAFRI", 52000]], 0.6, 30, "ngx-margin"],
    ["LN-20429", "Femi Adebanjo", "NGX", [["ACCESSCORP", 6200000], ["FBNH", 2900000]], 0.49, 37, "ngx-margin"],
    ["LN-20418", "Northwind Holdings", "US", [["MSFT", 26000], ["AAPL", 31000]], 0.48, 44, "us-margin"],
    ["LN-20401", "Kaduna Agro Ltd", "NGX", [["SEPLAT", 42000], ["BUACEMENT", 2100000]], 0.53, 58, "ngx-margin"],
    ["LN-20395", "Alder & Finch", "CRYPTO", [["ETH", 140]], 0.36, 63, "crypto-lombard"],
    ["LN-20380", "Aisha Bello", "NGX", [["DANGCEM", 210000]], 0.46, 71, "ngx-margin"],
    ["LN-20366", "Westmere Group", "US", [["JPM", 52000], ["KO", 140000], ["SPY", 9000]], 0.5, 84, "us-margin"],
    ["LN-20521", "Meridian Ventures LLC", "ALL", [["AAPL", 9000], ["SPY", 2500], ["BTC", 14]], 0.47, 5, "us-crypto"],
    ["LN-20526", "Chukwuma Okoro", "US+CRYPTO@NGN", [["MSFT", 2400], ["ETH", 260]], 0.42, 3, "naira-on-dollar"],
  ];
  for (const [id, borrower, market, hs, ltv, daysAgo, policyId] of L) {
    const pid = `PF-${id.slice(3)}`;
    S.portfolios[pid] = { portfolio_id: pid, borrower_ref: borrower, market, holdings: hs.map(([symbol, quantity]) => ({ symbol, quantity })), cash: 0, status: "pledged", created_at: at(daysAgo * 1440), version: 1 };
    const v = value(hs, market), principal = Math.floor((v * Math.min(ltv, 0.62) * 0.97) / 1000) * 1000;
    const loan = { loan_id: id, portfolio_id: pid, policy_id: policyId, policy_version: S.policies.find((p) => p.policy_id === policyId && p.status === "approved").version, market, state: "active",
      requested_amount: principal, recommended_amount: principal, decision_status: "CONFIRMED", principal, opened_on: addDays(-daysAgo), _maturity: addDays(91 - daysAgo), _debt: v * ltv, call_open: 0 };
    S.loans[id] = loan;
    const pfv = S.portfolios[pid];
    loan._assessment = assess(pfv, S.policies.find((p) => p.policy_id === policyId && p.version === loan.policy_version), principal);
    loan._mon = monitoring(loan); loan.stage = loan._mon.stage; loan.call_open = loan.stage >= 3 ? 1 : 0;
    ev("loan.booked", id, { amount: principal, maturity_on: loan._maturity }, "info", daysAgo * 1440 + 30);
  }
  // open and decided recommendations
  rec("LN-20412", "urgent_recovery", 2, [{ actor: "Tunde Bakare", person: "google:tunde.bakare@example.com", at: at(25), reason: "LTV through the sell level; selling now" }], "LTV 86.9% passed the sell level of 85.0%: waiting is unsafe and the contract grants immediate authority", 28);
  rec("LN-20388", "urgent_recovery", 2, [], "LTV 79.2% passed the sell level of 78.0% overnight: restore before the next leg down", 52);
  rec("LN-20481", "issue_formal_call", 1, [], "obligation above the call level: issue a formal call with 1 session of grace", 70);
  rec("LN-20455", "issue_formal_call", 1, [], "obligation above the call level: issue a formal call; grace ends at the next US close", 90);
  rec("LN-20433", "issue_formal_call", 1, [], "obligation above the call level: borrower has promised a top-up by 13:00", 130);
  rec("LN-20502", "restrict_new_borrowing", 1, [], "stage 1 (warning): restrict new borrowing; advise the borrower a call is likely within ~4 sessions", 160);
  const done = rec("LN-20496", "cancel_call", 1, [{ actor: "Gilchrist Emeremgini", person: "google:gilchrist.e@tivafinance.com", at: at(200), reason: "borrower topped up with 400,000 GTCO" }], "the obligation is back within the restoration level: cancel the open call", 230);
  S.recs[done].status = "executed"; S.recs[done].decided_at = at(200);
  ev("loan.stage_changed", "LN-20412", { from: 3, to: 4 }, "critical", 29);
  ev("loan.stage_changed", "LN-20388", { from: 2, to: 4 }, "critical", 53);
  ev("loan.call_issued", "LN-20481", { grace_sessions: 1 }, "warning", 300);
  ev("market.quotes_ingested", null, { market: "CRYPTO", symbols: 3 }, "info", 4);
  ev("loan.stress_test_completed", "LN-20447", { comparison: "the stress test confirms time-to-cash within the tolerance" }, "info", 400);
  S.creditEntries = [
    { entry_id: rid("crd"), kind: "purchase", credits: 1500, reason: "Quarterly credit pack", reference: "INV-2026-114", actor: "Tunde Bakare", created_at: at(60 * 24 * 30) },
    { entry_id: rid("crd"), kind: "usage", credits: -2, loan_id: "LN-20447", reason: "stress test on request", actor: "Gilchrist Emeremgini", created_at: at(400) },
    { entry_id: rid("crd"), kind: "usage", credits: -258, reason: "scheduled stress tests (loans on notice or worse)", actor: "schedule", created_at: at(60 * 18) },
  ];
}
function ev(type, loan_id, data, severity, minsAgo) {
  S.events.push({ id: rid("pev"), type, loan_id, data, severity, created_at: at(minsAgo), as_of: iso(today), advisory_only: true, simulated: true });
}
function planFor(loan) {
  const pf = S.portfolios[loan.portfolio_id], m = loan.market, mk = MKT[m];
  const v = value(pf.holdings.map((h) => [h.symbol, h.quantity]), m);
  const target = mk.notice - 0.002, debt = loan._debt;
  const need = (debt - target * v) / (1 - target); // sell X: (debt-X)/(v-X) = target
  const order = {}, params = {}; let left = need; const sched = [];
  const sorted = [...pf.holdings].sort((a, b) => holdingsView([[a.symbol, a.quantity]], m)[0].sessions_to_sell - holdingsView([[b.symbol, b.quantity]], m)[0].sessions_to_sell);
  for (const hd of sorted) {
    if (left <= 0) break;
    const lot = symMarket(m, hd.symbol) === "CRYPTO" ? 0.01 : 1000;
    const i = ins(m, hd.symbol), bid = i[1], q = Math.min(hd.quantity, Math.ceil(left / bid / lot) * lot);
    order[hd.symbol] = +q.toFixed(m === "CRYPTO" ? 2 : 0); left -= q * bid;
    params[hd.symbol] = { price: bid, limit_price: +(bid * 0.998).toFixed(m === "CRYPTO" ? 2 : 2), spread: (i[0] - bid) * 2 / i[0], participation: 0.1, shares_per_session: i[3] * 0.1, settlement_sessions: m === "CRYPTO" ? 0 : m === "US" ? 1 : 2, selling_cost: 0.004 };
  }
  const proceeds = Object.entries(order).reduce((s, [k, q]) => s + q * params[k].price * 0.996, 0);
  sched.push({ session_offset: 0, fills: order, net_proceeds: proceeds, settles_after_sessions: params[Object.keys(order)[0]]?.settlement_sessions ?? 1 });
  return { advisory_only: true, as_of: iso(today), kind: "restore", method: "time_to_cash", order_needed: true, order_mode: "restore to the notice level", order_quantity: order, execution_parameters: params,
    strategy: "fastest to sell first", expected_net_proceeds_central_path: proceeds, expected_obligation_after: debt - proceeds, market_value_sold: proceeds / 0.996,
    restoration_level_now: v * target, expected_schedule_central_path: sched, basis: "least collateral sold that brings the obligation back to the level where the 5-day margin-call notice clears" };
}
function rec(loanId, kind, need, approvals, summary, minsAgo) {
  const id = rid("rec"), loan = S.loans[loanId];
  const body = { summary };
  if (kind.includes("recovery")) { body.plan = planFor(loan); body.plan_status = "ready"; }
  S.recs[id] = { rec_id: id, loan_id: loanId, kind, status: "open", approvals_required: need, approvals: approvals.map((a) => ({ key_id: a.person, ...a })), as_of: iso(today), body, created_at: at(minsAgo), decided_at: null };
  ev("loan.recommendation", loanId, { rec_id: id, kind, approvals_required: need, summary }, kind.includes("recovery") ? "critical" : "warning", minsAgo);
  return id;
}

// ---------------------------------------------------------------- views in API shape
function loanView(id) {
  const l = S.loans[id]; if (!l) throw err(404, "loan not found");
  const recs = Object.values(S.recs).filter((r) => r.loan_id === id).map(({ body, ...r }) => r);
  return { loan_id: l.loan_id, portfolio_id: l.portfolio_id, policy_id: l.policy_id, policy_version: l.policy_version, market: l.market, state: l.state,
    requested_amount: l.requested_amount, recommended_amount: l.recommended_amount, decision_status: l.decision_status, principal: l.state === "active" || l.state === "in_recovery" ? l.principal : null,
    opened_on: l.opened_on, maturity_on: l._maturity, closed_on: l.closed_on || null, stage: l.stage || 0, call_open: !!l.call_open,
    last_monitored_on: l._mon ? iso(today) : null, debt: l._mon ? l._debt : null, assessment: l._assessment || null, order: l._order || null,
    conditional_risk: l._cr || null, stress_test: l._st || null, latest_monitoring: l._mon || null, transactions: l._tx || [], liens: [],
    evaluation_job_id: l._job || null, monitoring_history: l._mon ? [{ as_of: iso(today), stage: l.stage, status: "MONITORED", recommended_action: l._mon.recommended_action }] : [],
    recommendations: recs, simulated: true, advisory_only: true, borrower_ref: S.portfolios[l.portfolio_id]?.borrower_ref,
    call_opened_on: l.call_open ? (l._callOn || addDays(0)) : null,
    terms: { tenor_days: 91, annual_rate: MKT[l.market].ccy === "NGN" ? 0.245 : 0.095, margin_call_grace_sessions: 1, settlement_days: l.market === "CRYPTO" ? 0 : l.market === "NGX" ? 2 : 1 } };
}
function summary(l) {
  const m = l._mon, a = l._assessment || {};
  return { maturity_on: l._maturity, as_of: m ? iso(today) : null, debt: m ? l._debt : null, collateral_value: m ? m.collateral_value : a.collateral_value,
    ltv: m ? l._debt / m.collateral_value : null, call_ltv: m ? m.call_outlook.call_ltv : a.monitoring_reference?.call_ltv, fall_to_call: m?.call_outlook.fall_to_call,
    p_call_within: m?.call_outlook.p_call_within, p_call_during_term: m?.call_outlook.p_call_during_term, safe_waiting_sessions: m?.safe_waiting_sessions,
    stage_label: m?.stage_label, recommended_action: m?.recommended_action, warning_active: m?.margin_call_warning.active, starting_ltv: a.recommended_ltv,
    stress_as_of: l._st?.as_of || null, stress_disagreement: l._st?.disagreement ?? null };
}
const err = (status, detail) => Object.assign(new Error(detail), { status, detail, name: "ApiError" });

function jobView(j) {
  const t = Date.now() - j.t0;
  const status = t < 500 ? "queued" : t < j.ms ? "running" : "succeeded";
  if (status === "succeeded" && !j.applied) { j.applied = true; j.apply(); }
  return { job_id: j.job_id, kind: j.kind, loan_id: j.loan_id, status, created_at: new Date(j.t0).toISOString(), attempts: status === "queued" ? 0 : 1 };
}

const routes = [
  ["GET", /^\/whoami$/, () => preview.who],
  ["GET", /^\/members$/, () => ({ members: S.members.filter((x) => x.status === "active").concat(S.invites.filter((i) => i.status === "confirmed").map((i) => ({ email: i.email, display_name: i.display_name, access: i.access, status: "active", last_signin_at: null }))) })],
  ["GET", /^\/scope$/, () => ({ scope: { version: "preview", markets: { NGX: { currency: "NGN" }, US: { currency: "USD" }, CRYPTO: { currency: "USD" }, ALL: { currency: "USD" }, "ALL@NGN": { currency: "NGN" }, "US+CRYPTO": { currency: "USD" }, "US@NGN": { currency: "NGN" }, "CRYPTO@NGN": { currency: "NGN" }, "US+CRYPTO@NGN": { currency: "NGN" } }, cross_currency: "naira loans on dollar collateral" }, engine: "rc2-v0.6.2 (preview)", product: "lombard-preview" })],
  ["GET", /^\/policies$/, () => ({ policies: S.policies })],
  ["GET", /^\/policy-guide$/, () => GUIDE],
  ["POST", /^\/policies$/, (m, b) => {
    const prev = S.policies.filter((p) => p.policy_id === b.policy_id);
    const v = prev.length ? Math.max(...prev.map((p) => p.version)) + 1 : 1;
    const p = { policy_id: b.policy_id, version: v, status: "draft", body: b.body, created_by: "Gilchrist Emeremgini", created_at: new Date().toISOString(), approved_by: null, approved_at: null };
    S.policies.push(p); ev("policy.created", null, { policy_id: b.policy_id, version: v }, "info", 0); return p;
  }],
  ["POST", /^\/policies\/([^/]+)\/(\d+)\/approve$/, (m) => {
    const p = S.policies.find((x) => x.policy_id === m[1] && x.version === +m[2]); if (!p) throw err(404, "policy not found");
    if (p.created_by === "Gilchrist Emeremgini") throw err(403, "four-eyes: the author of a policy version cannot approve it");
    S.policies.filter((x) => x.policy_id === p.policy_id && x.status === "approved").forEach((x) => (x.status = "retired"));
    p.status = "approved"; p.approved_by = "Gilchrist Emeremgini"; p.approved_at = new Date().toISOString(); ev("policy.approved", null, { policy_id: p.policy_id, version: p.version }, "info", 0); return p;
  }],
  ["GET", /^\/portfolios\/([^/]+)$/, (m) => { const p = S.portfolios[m[1]]; if (!p) throw err(404, "portfolio not found"); return pfView(p); }],
  ["POST", /^\/portfolios$/, (m, b) => {
    if (S.portfolios[b.portfolio_id]) throw err(409, "portfolio exists");
    for (const hd of b.holdings) if (!ins(b.market, hd.symbol)) throw err(422, `${hd.symbol} is not an eligible ${b.market} instrument`);
    S.portfolios[b.portfolio_id] = { ...b, status: "open", created_at: new Date().toISOString(), version: 1 }; return pfView(S.portfolios[b.portfolio_id]);
  }],
  ["PUT", /^\/portfolios\/([^/]+)$/, (m, b) => {
    const p = S.portfolios[m[1]]; if (!p) throw err(404, "portfolio not found");
    for (const hd of b.holdings) if (!ins(p.market, hd.symbol)) throw err(422, `${hd.symbol} is not an eligible ${p.market} instrument`);
    p.holdings = b.holdings; p.cash = b.cash || 0; p.version++; return pfView(p);
  }],
  ["GET", /^\/loans(\?state=(\w+))?$/, (m) => ({ loans: Object.values(S.loans).filter((l) => !m[2] || l.state === m[2]).sort((a, b) => (a.opened_on < b.opened_on ? -1 : 1)).map((l) => ({
    loan_id: l.loan_id, portfolio_id: l.portfolio_id, policy_id: l.policy_id, policy_version: l.policy_version, market: l.market, state: l.state, requested_amount: l.requested_amount,
    recommended_amount: l.recommended_amount, decision_status: l.decision_status, principal: l.state === "evaluated" ? null : l.principal, stage: l.stage || 0, call_open: l.call_open,
    opened_on: l.opened_on, closed_on: l.closed_on || null, last_monitored_on: l._mon ? iso(today) : null, borrower_ref: S.portfolios[l.portfolio_id]?.borrower_ref, summary: summary(l) })) })],
  ["POST", /^\/loans$/, (m, b) => {
    const pf = S.portfolios[b.portfolio_id]; if (!pf) throw err(404, "portfolio not found");
    const pol = latestApproved(b.policy_id); if (!pol) throw err(409, "no approved version of this policy");
    if (pol.body.market !== pf.market) throw err(422, "the policy and the collateral are in different markets");
    if (S.loans[b.loan_id]) throw err(409, "loan exists");
    const job = { job_id: rid("job"), kind: "evaluation", loan_id: b.loan_id, t0: Date.now(), ms: 3600 };
    const loan = { loan_id: b.loan_id, portfolio_id: pf.portfolio_id, policy_id: pol.policy_id, policy_version: pol.version, market: pf.market, state: "evaluating", requested_amount: b.requested_amount || null,
      recommended_amount: null, decision_status: null, principal: null, opened_on: null, _maturity: addDays(pol.body.contract?.tenor_days || 91), stage: 0, call_open: 0, _job: job.job_id };
    job.apply = () => { const a = assess(pf, pol, b.requested_amount); loan._assessment = a; loan.state = "evaluated"; loan.recommended_amount = a.recommended_amount; loan.decision_status = a.decision_status; ev("loan.evaluated", loan.loan_id, { recommended_amount: a.recommended_amount }, "info", 0); };
    S.loans[b.loan_id] = loan; S.jobs[job.job_id] = job;
    return { ...loanView(b.loan_id), job: { job_id: job.job_id, kind: "evaluation", status: "queued", loan_id: b.loan_id } };
  }],
  ["GET", /^\/loans\/([^/]+)$/, (m) => loanView(m[1])],
  ["GET", /^\/loans\/([^/]+)\/ledger$/, (m) => ({ loan_id: m[1], entries: ledger(m[1]) })],
  ["GET", /^\/loans\/([^/]+)\/events$/, (m) => ({ events: S.events.filter((e) => e.loan_id === m[1]).sort((a, b) => (a.created_at < b.created_at ? 1 : -1)) })],
  ["POST", /^\/loans\/([^/]+)\/what-if$/, (m, b) => {
    const l = S.loans[m[1]], a = l._assessment, v = a.collateral_value, call = a.monitoring_reference.call_ltv;
    const sigma = portfolioSigma(S.portfolios[l.portfolio_id].holdings.map((h) => [h.symbol, h.quantity]), l.market);
    return { loan_id: l.loan_id, collateral_value: v, call_ltv: call, rows: b.ltvs.map((ltv) => { const o = outlook(ltv, call, sigma, 63);
      return { ltv, amount: ltv * v, fall_to_call: o.fall_to_call, p_call_within: o.p_call_within, p_call_during_term: o.p_call_during_term, interest_over_term: ltv * v * 0.245 * 91 / 365, starts_with_warning: ltv > a.cri_ltv, above_margin_call_level: ltv >= call, plain: o.plain }; }), method: "time_to_cash" };
  }],
  ["POST", /^\/loans\/([^/]+)\/book$/, (m, b) => {
    const l = S.loans[m[1]]; if (l.state !== "evaluated") throw err(409, "the loan is not an evaluated offer");
    if (b.amount > l.recommended_amount + 1e-6) throw err(422, "amount must be positive and at most the recommendation");
    l.state = "active"; l.principal = b.amount; l._debt = b.amount; l.opened_on = iso(today); l._mon = monitoring(l); l.stage = l._mon.stage;
    ev("loan.booked", l.loan_id, { amount: b.amount, maturity_on: l._maturity }, "info", 0); return loanView(l.loan_id);
  }],
  // Collateral changes (sample check): the loan re-checked with the holdings after the change.
  ["POST", /^\/loans\/([^/]+)\/transactions$/, (m, b) => {
    const l = S.loans[m[1]]; if (!l) throw err(404, "loan not found");
    if (l.state !== "active") throw err(409, `a ${b.kind} needs a loan in state active (state ${l.state})`);
    if (!b.reason || b.reason.trim().length < 10) throw err(422, "a reason of at least 10 characters is required");
    const pf = S.portfolios[l.portfolio_id], mk = l.market, cost = 0.002;
    const q = Object.fromEntries(pf.holdings.map((x) => [x.symbol, x.quantity]));
    let cash = pf.cash || 0; const params = { ...(b.params || {}) };
    const need = (sym) => { if (!ins(mk, sym)) throw err(422, `invalid holding {'symbol': '${sym}'}: not eligible in ${mk}`); };
    const take = (sym, n) => { if ((q[sym] || 0) + 1e-9 < n) throw err(422, `cannot remove ${n} ${sym}: only ${q[sym] || 0} pledged`); q[sym] -= n; };
    if (params.convert) {
      const c = params.convert, from = String(c.from).toUpperCase(), to = String(c.to).toUpperCase(), n = Number(c.quantity);
      need(from); need(to); if (from === to) throw err(422, "params.convert names two different instruments");
      const got = n * ins(mk, from)[0] * (1 - cost) / (ins(mk, to)[0] * (1 + cost));
      take(from, n); q[to] = (q[to] || 0) + got;
      Object.assign(params, { convert: { from, to, quantity: n }, sell: [{ symbol: from, quantity: n }], buy: [{ symbol: to, quantity: got }] });
    } else {
      for (const x of params.sell || []) { need(x.symbol); take(x.symbol, x.quantity); cash += x.quantity * ins(mk, x.symbol)[0] * (1 - cost); }
      for (const x of params.add || []) { need(x.symbol); q[x.symbol] = (q[x.symbol] || 0) + x.quantity; }
      for (const x of params.remove || []) { need(x.symbol); take(x.symbol, x.quantity); }
    }
    const after = Object.entries(q).filter(([, n]) => n > 1e-9).map(([symbol, quantity]) => ({ symbol, quantity }));
    const tx = { tx_id: rid("tx"), kind: b.kind, params, reason: b.reason, status: "assessing", requested_at: new Date().toISOString(),
      holdings_after: after, cash_after: cash, obligation_after: l._debt, obligation_before: l._debt };
    (l._tx ||= []).push(tx);
    setTimeout(() => {
      const hs = after.map((x) => [x.symbol, x.quantity]), v1 = value(hs, mk) + cash, mkt = MKT[mk];
      const pol = S.policies.find((x) => x.policy_id === l.policy_id && x.version === l.policy_version);
      const a = hs.length ? assess({ market: mk, holdings: after }, pol, null) : { recommended_ltv: 0, collateral_value: 0 };
      const cap = a.recommended_amount != null ? a.recommended_amount + cash : cash;
      const ltv1 = l._debt / v1, sigma = hs.length ? portfolioSigma(hs, mk) : 0.0001;
      const sessions = Math.max(1, Math.round((Date.parse(l._maturity) - Date.now()) / 864e5 * (SPY[mk] / 365)));
      const co = outlook(ltv1, mkt.call, sigma, sessions);
      const reducing = b.kind === "collateral_addition";
      const ok = reducing || (l._debt <= cap + 1e-6 && ltv1 < mkt.notice);
      Object.assign(tx, { status: ok ? "authorized" : "declined", assessed_at: new Date().toISOString(), assessment: {
        authorized: ok, risk_increasing: !reducing, obligation_before: l._debt, obligation_after: l._debt, collateral_value_after: v1, ltv_after: ltv1,
        capacity_after: cap, call_ltv: mkt.call, call_outlook_after: { ltv_now: ltv1, fall_to_call: co.fall_to_call, p_call_during_term: co.p_call_during_term, p_call_within: co.p_call_within },
        reason: ok ? (reducing ? "risk-reducing transaction: processed; resulting state reported" : "within the time-to-cash starting amount of the resulting collateral; performing")
          : `the resulting obligation ${Math.round(l._debt).toLocaleString("en-US")} exceeds the time-to-cash starting amount ${Math.round(cap).toLocaleString("en-US")} of the resulting collateral` } });
      ev("loan.transaction_assessed", l.loan_id, { tx_id: tx.tx_id, kind: tx.kind, status: tx.status }, ok ? "info" : "warning", 0);
    }, 2200);
    return { tx_id: tx.tx_id, status: "assessing", holdings_after: after, obligation_after: l._debt, job: { job_id: rid("job"), status: "queued" } };
  }],
  ["POST", /^\/loans\/([^/]+)\/transactions\/([^/]+)\/execute$/, (m) => {
    const l = S.loans[m[1]]; const tx = (l?._tx || []).find((x) => x.tx_id === m[2]); if (!tx) throw err(404, "transaction not found");
    if (tx.status !== "authorized") throw err(409, `the transaction is ${tx.status}, not authorized`);
    const pf = S.portfolios[l.portfolio_id]; pf.holdings = tx.holdings_after.map((x) => ({ ...x })); pf.cash = tx.cash_after; pf.version += 1;
    tx.status = "executed"; tx.executed_at = new Date().toISOString();
    for (const o of l._tx) if (o !== tx && o.status === "authorized") o.status = "stale";
    l._mon = monitoring(l); l.stage = l._mon.stage;
    ev("loan.collateral_changed", l.loan_id, { tx_id: tx.tx_id, kind: tx.kind }, "info", 0);
    return loanView(l.loan_id);
  }],
  ["POST", /^\/loans\/([^/]+)\/withdraw$/, (m) => { const l = S.loans[m[1]]; l.state = "declined"; l.decision_status = "WITHDRAWN"; ev("loan.withdrawn", l.loan_id, {}, "info", 0); return loanView(l.loan_id); }],
  ["POST", /^\/loans\/([^/]+)\/conditional-risk$/, (m) => {
    const l = S.loans[m[1]]; if (!["active", "in_recovery"].includes(l.state)) throw err(409, "a conditional assessment applies to an active loan");
    const hs = S.portfolios[l.portfolio_id].holdings.length, rem = Math.max(1, Math.round((Date.parse(l._maturity) - Date.now()) / 86400000 * 252 / 365));
    const credits = sampleCost(hs, rem);
    if (S.credits < credits) throw err(402, "not enough stress-test credits");
    S.credits -= credits; S.creditEntries.unshift({ entry_id: rid("crd"), kind: "usage", credits: -credits, loan_id: l.loan_id, reason: "stress test on request", actor: "Gilchrist Emeremgini", created_at: new Date().toISOString() });
    const job = { job_id: rid("job"), kind: "conditional_risk", loan_id: l.loan_id, t0: Date.now(), ms: 4200 };
    job.apply = () => {
      const call = l._mon.call_outlook.call_ltv, ratio = 0.97 + Math.random() * 0.05;
      l._cr = { as_of: iso(today), computed_at: new Date().toISOString(), expected_loss_from_now: l._debt * 0.0004 * (1 + l.stage), conditional_from_now: { formal_call: Math.min(1, l._mon.call_outlook.p_call_during_term * 1.15), first_sale: Math.min(1, l._mon.call_outlook.p_call_during_term * 0.4), loss: 0.0006 * (1 + l.stage * 2) } };
      l._st = { as_of: iso(today), ratio, disagreement: ratio < 0.95, simulation_call_amount: l._mon.collateral_value * call * ratio, time_to_cash_call_amount: l._mon.collateral_value * call,
        comparison: "the stress test confirms time-to-cash within the tolerance" };
      ev("loan.stress_test_completed", l.loan_id, { comparison: l._st.comparison }, "info", 0);
    };
    S.jobs[job.job_id] = job;
    return { loan_id: l.loan_id, status: "queued", job_id: job.job_id, credits, credit_balance: S.credits, job: { job_id: job.job_id, status: "queued" } };
  }],
  ["GET", /^\/loans\/([^/]+)\/stress-test-cost$/, (m) => {
    const l = S.loans[m[1]]; if (!["active", "in_recovery"].includes(l.state)) throw err(409, "a stress test applies to an active loan");
    const hs = S.portfolios[l.portfolio_id].holdings.length, rem = Math.max(1, Math.round((Date.parse(l._maturity) - Date.now()) / 86400000 * 252 / 365));
    const credits = sampleCost(hs, rem);
    return { loan_id: l.loan_id, credits, credit_balance: S.credits, affordable: S.credits >= credits, already_running: false };
  }],
  ["GET", /^\/jobs\/([^/]+)$/, (m) => { const j = S.jobs[m[1]]; if (!j) throw err(404, "job not found"); return jobView(j); }],
  ["GET", /^\/book$/, () => {
    const by = {}; for (const l of Object.values(S.loans)) { if (!["active", "in_recovery"].includes(l.state)) continue; const b = (by[l.market] ||= { loans: 0, debt: 0, in_call_or_recovery: 0 }); b.loans++; b.debt += l._debt; if (l.stage >= 3) b.in_call_or_recovery++; }
    return { by_market: by, advisory_only: true };
  }],
  ["GET", /^\/credits$/, () => ({ tenant_id: "tiva-finance-preview", balance: S.credits, entries: S.creditEntries })],
  ["GET", /^\/billing(\?.*)?$/, () => previewBilling()],
  ["GET", /^\/events(\?limit=(\d+))?$/, (m) => ({ events: [...S.events].sort((a, b) => (a.created_at < b.created_at ? 1 : -1)).slice(0, +(m[2] || 200)) })],
  ["GET", /^\/recommendations(\?status=(\w+))?$/, (m) => ({ recommendations: Object.values(S.recs).filter((r) => !m[2] || r.status === m[2]).sort((a, b) => (a.created_at < b.created_at ? 1 : -1)) })],
  ["POST", /^\/recommendations\/([^/]+)\/decision$/, (m, b) => {
    const r = S.recs[m[1]]; if (!r) throw err(404, "recommendation not found"); if (r.status !== "open") throw err(409, `recommendation is ${r.status}`);
    const l = S.loans[r.loan_id];
    if (!b.approve) { r.status = "rejected"; r.decided_at = new Date().toISOString(); ev("loan.recommendation_rejected", l.loan_id, { rec_id: r.rec_id, reason: b.reason }, "warning", 0); return { rec_id: r.rec_id, status: "rejected" }; }
    if (r.approvals.some((a) => a.person === "google:gilchrist.e@tivafinance.com")) throw err(409, "four-eyes: this person has already approved; a different approver is required");
    r.approvals.push({ key_id: "preview", actor: "Gilchrist Emeremgini", person: "google:gilchrist.e@tivafinance.com", at: new Date().toISOString(), reason: b.reason });
    if (r.approvals.length < r.approvals_required) return { rec_id: r.rec_id, status: "open", approvals: r.approvals.length, approvals_required: r.approvals_required };
    r.decided_at = new Date().toISOString();
    if (r.kind.includes("recovery")) {
      r.status = "approved"; l.state = "in_recovery"; l._order = { rec_id: r.rec_id, remaining: r.body.plan.order_quantity, params: r.body.plan.execution_parameters, placed_on: iso(today), first_executable_on: iso(today) };
      ev("loan.recovery_order_approved", l.loan_id, { rec_id: r.rec_id, order: r.body.plan.order_quantity }, "critical", 0);
    } else { r.status = "executed"; if (r.kind === "issue_formal_call") { l.call_open = 1; ev("loan.call_issued", l.loan_id, { rec_id: r.rec_id, grace_sessions: 1 }, "warning", 0); } }
    return { rec_id: r.rec_id, status: r.status, approvals: r.approvals.length };
  }],
  ["GET", /^\/instruments\?q=([^&]*)&market=([^&]*)(?:&limit=\d+)?$/, (m) => {
    const q = decodeURIComponent(m[1]).toUpperCase(); const mk = decodeURIComponent(m[2]);
    const mkts = partsOf(mk);
    const out = [];
    for (const x of mkts) for (const [sym, i] of Object.entries(INSTR[x] || {})) if (sym.startsWith(q) || (q.length > 2 && String(i[4] || "").toUpperCase().includes(q))) out.push({ symbol: sym, market: x, name: i[4] || null });
    return { query: q, market: mk, instruments: out.slice(0, 12) };
  }],
  ["GET", /^\/market-data\/status\?market=(\w+)$/, (m) => ({ market: m[1], as_of: iso(today), source: "preview sample", symbols: Object.fromEntries(Object.keys(INSTR[m[1]] || {}).map((s) => [s, { last_session: iso(today), sessions_behind: 0, fresh: true, last_ingested_at: at(m[1] === "CRYPTO" ? 2 : 6) }])),
    quotes: Object.fromEntries(Object.entries(INSTR[m[1]] || {}).map(([s, i]) => [s, { bid: i[1], ask: +(2 * i[0] - i[1]).toFixed(4), price: i[0], name: i[4] }])) })],
];
routes.push(
  ["POST", /^\/loans\/([^/]+)\/monitor$/, (m) => { const l = S.loans[m[1]]; l._mon = monitoring(l); l.stage = l._mon.stage;
    S.credits -= 1; S.creditEntries.unshift({ entry_id: rid("crd"), kind: "usage", credits: -1, loan_id: l.loan_id, reason: "out-of-schedule check", actor: "Gilchrist Emeremgini", created_at: new Date().toISOString() });
    return { ...l._mon, credits_used: 1 }; }],
  ["GET", /^!\/webhooks\/endpoints$/, () => ({ endpoints: S.hooks })],
  ["POST", /^!\/webhooks\/endpoints$/, (m, b) => {
    if (!/^https:\/\//.test(b.url || "")) throw err(422, "the endpoint must be an https URL");
    const e = { endpoint_id: rid("whe"), url: b.url, event_types: b.event_types || ["*"], active: true, created_at: new Date().toISOString() };
    S.hooks.push(e); return { ...e, signing_secret: "whsec_preview_" + Math.random().toString(36).slice(2, 18) };
  }],
  ["DELETE", /^!\/webhooks\/endpoints\/([^/]+)$/, (m) => { const e = S.hooks.find((x) => x.endpoint_id === m[1]); if (!e) throw err(404, "endpoint not found"); e.active = false; return { endpoint_id: e.endpoint_id, active: false }; }],
  ["GET", /^!\/webhooks\/deliveries/, () => ({ deliveries: S.events.slice(-14).reverse().map((e, i) => ({ delivery_id: rid("whd"), endpoint_id: S.hooks[0]?.endpoint_id, event_id: e.id, status: "delivered", attempts: 1, last_status_code: 200, created_at: e.created_at, delivered_at: e.created_at })) })],
);
// Sample prices for preview runs only (not Lombard's price list).
function sampleCost(holdings, remaining) { return holdings > 2 ? 3 : remaining > 60 ? 3 : 2; }
// deterministic pseudo-random walk for sample history
function walk(seed, n) { let x = seed % 9973 || 7; const out = []; for (let i = 0; i < n; i++) { x = (x * 16807) % 2147483647; out.push((x / 2147483647) - 0.5); } return out; }
routes.push(
  ["GET", /^\/loans\/([^/]+)\/history$/, (m) => {
    const l = S.loans[m[1]]; if (!l) throw err(404, "loan not found");
    const days = Math.max(2, Math.round((Date.now() - Date.parse(l.opened_on)) / 864e5));
    const n = Math.min(days, 40), end = l._debt / l._mon.collateral_value, start = l._assessment?.recommended_ltv ?? end * 0.85;
    const noise = walk([...l.loan_id].reduce((a, c) => a + c.charCodeAt(0), 0), n);
    const pts = []; for (let i = 0; i < n; i++) { const t = i / (n - 1); const ltv = start + (end - start) * Math.pow(t, 1.6) + noise[i] * 0.012 * (1 - t); pts.push({ as_of: addDays(-(n - 1 - i)), ltv: i === n - 1 ? end : ltv, stage: 0 }); }
    return { loan_id: l.loan_id, points: pts };
  }],
  ["GET", /^\/loans\/([^/]+)\/collateral$/, (m) => {
    const l = S.loans[m[1]]; if (!l) throw err(404, "loan not found");
    const pf = S.portfolios[l.portfolio_id], mk = l.market;
    const noise = walk(l.loan_id.length * 131, pf.holdings.length);
    return { loan_id: l.loan_id, market: mk, as_of: iso(today), simulated_prices: true, holdings: pf.holdings.map((hd, i) => {
      const iv = ins(mk, hd.symbol), ask = +(2 * iv[0] - iv[1]).toFixed(4);
      return { symbol: hd.symbol, market: symMarket(mk, hd.symbol), quantity: hd.quantity, price: iv[0], value: hd.quantity * iv[0], change: (l.stage >= 3 ? -0.03 : 0) + noise[i] * 0.04,
        bid: iv[1], ask, spread: (ask - iv[1]) / iv[0], quoted_at: at(1), value_at_bid: hd.quantity * iv[1] }; }) };
  }],
  ["GET", /^\/members\/invitations$/, () => ({ invitations: S.invites.filter((i) => i.status === "pending") })],
  ["POST", /^\/members\/invitations$/, (m, b) => {
    if (!/@/.test(b.email || "") || !b.display_name) throw err(422, "a valid email address and a name are required");
    if (S.invites.some((i) => i.email === b.email && i.status === "pending")) throw err(422, "an invitation for this person is already waiting for confirmation");
    const i = { invitation_id: rid("inv"), email: b.email.toLowerCase(), display_name: b.display_name, access: b.access, status: "pending", invited_by: "client:preview", invited_by_person: "google:gilchrist.e@tivafinance.com", created_at: new Date().toISOString() };
    S.invites.push(i); return i;
  }],
  ["POST", /^\/members\/invitations\/([^/]+)\/decision$/, (m, b) => {
    const i = S.invites.find((x) => x.invitation_id === m[1] && x.status === "pending"); if (!i) throw err(422, "pending invitation not found");
    if (b.confirm && i.invited_by_person === "google:gilchrist.e@tivafinance.com") throw err(422, "four-eyes: the person who invited cannot confirm; a different approver is required");
    i.status = b.confirm ? "confirmed" : "cancelled"; return { invitation_id: i.invitation_id, status: i.status };
  }],
  ["DELETE", /^\/members\/([^/]+)$/, (m) => { const e = decodeURIComponent(m[1]); const mm = S.members.find((x) => x.email === e && x.status === "active"); if (!mm) throw err(404, "active member not found"); mm.status = "removed"; return { email: e, status: "removed" }; }],
  ["GET", /^\/keys$/, () => ({ keys: [
    { key_id: "key_7f3a91c2d04ea91f", role: "client", label: "Core banking", created_at: at(60 * 24 * 50), last_used_at: at(0.05), revoked_at: null },
    { key_id: "key_b21c6e0f9d8807c2", role: "readonly", label: "Risk warehouse", created_at: at(60 * 24 * 40), last_used_at: at(60 * 3), revoked_at: null },
    { key_id: "key_0c9e4471aa235d18", role: "client", label: "Sandbox", created_at: at(60 * 24 * 20), last_used_at: at(60 * 24 * 3), revoked_at: null }] })],
  ["GET", /^!\/platform\/audit\/verify$/, () => ({ valid: true, records: S.events.length + 40 })],
  ["GET", /^!\/platform\/audit/, () => ({ records: [...S.events].sort((a, b) => (a.created_at < b.created_at ? 1 : -1)).slice(0, 60).map((e, i) => ({
    audit_id: rid("aud"), actor: e.type === "loan.booked" ? "client:key_7f3a91c2d04ea91f" : /approved|issued/.test(e.type) ? "google:tunde.bakare@example.com" : "system",
    action: { "loan.booked": "product_loan_booked", "loan.recommendation": "product_recommendation_created", "loan.call_issued": "product_recommendation_approval", "loan.stage_changed": "product_loan_stage_changed" }[e.type] || e.type.replace(".", "_"),
    created_at: e.created_at, payload: { loan_id: e.loan_id, kind: e.data?.kind, approvals: 1, required: 1 }, record_hash: (Math.abs(Math.sin(i + 1)) * 1e17).toString(16).padStart(16, "0") })) })],
);
// Sample-data assistant: answers the suggested questions from the sample book (no AI model).
const fmtM = (v, ccy) => `${ccy === "USD" ? "$" : "₦"}${v >= 1e9 ? (v / 1e9).toFixed(2) + "bn" : v >= 1e6 ? (v / 1e6).toFixed(1) + "m" : Math.round(v).toLocaleString("en-US")}`;
const pc = (x, d = 1) => `${(x * 100).toFixed(d)}%`;
// Plans and billing (8 Dec): the sample institution on Growth, billed monthly, NGN at a reference rate.
const PLAN_GROWTH = { name: "Growth", monthly_commitment: 1000, annual_commitment: 10000, origination_rate: 0.001, origination_cap_usd: 25, monitoring_rate: 0.005,
  interval_minutes: 5, duration_days: null, included_credits: 250, fixed: false, markets: "NGX, US, crypto (NGN, USD); expansion subject to data availability" };
function previewBilling() {
  const fx = 1480, now = new Date(), day = now.getUTCDate();
  const usdOf = (l) => (l.market === "NGX" ? l._debt / fx : l._debt);
  const live = Object.values(S.loans).filter((l) => ["active", "in_recovery"].includes(l.state));
  const monUsd = live.reduce((s, l) => s + usdOf(l), 0) * PLAN_GROWTH.monitoring_rate * day / 365;
  const booked = live.filter((l) => Date.parse(l.opened_on) >= Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1));
  const origUsd = booked.reduce((s, l) => s + Math.min(PLAN_GROWTH.origination_cap_usd, (l.market === "NGX" ? l.principal / fx : l.principal) * PLAN_GROWTH.origination_rate), 0);
  const used = S.creditEntries.filter((e) => e.credits < 0 && Date.parse(e.created_at) >= Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1)).reduce((s, e) => s - e.credits, 0);
  const billable = Math.max(0, used - PLAN_GROWTH.included_credits);
  const usage = origUsd + monUsd + billable * 0.25;
  const start = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 4, 1)).toISOString().slice(0, 10);
  const month = now.toISOString().slice(0, 7);
  return { tenant_id: "tiva-finance-preview", plans: {}, credit_costs: { assessment: 1, check_now: 1, price_usd_beyond_allowance: 0.25 },
    subscription: { plan: "growth", billing_cycle: "monthly", started_on: start, ngn_per_usd: fx, terms: PLAN_GROWTH },
    statement: { month, plan: "Growth", plan_id: "growth", billing_cycle: "monthly", currency: "USD", in_progress: true, commitment_usd: 1000, invoice_usd: Math.max(1000, usage),
      rule: "the larger of the monthly commitment and usage",
      usage: { origination: { loans: booked.length, fee_usd: origUsd, included_in_contract: false }, monitoring: { loan_days: live.length * day, fee_usd: monUsd, included_in_contract: false },
        credits: { used, included: PLAN_GROWTH.included_credits, granted_or_purchased: 0, billable, price_usd: 0.25, fee_usd: billable * 0.25 }, usage_usd: usage, rate_missing: false } },
    history: [] };
}

function previewAnswer(q) {
  const live = Object.values(S.loans).filter((l) => ["active", "in_recovery"].includes(l.state));
  const name = (l) => `${S.portfolios[l.portfolio_id].borrower_ref} (${l.loan_id})`;
  const ccy = (l) => MKT[l.market].ccy;
  const t = q.toLowerCase();
  const id = (q.match(/LN-\d+/i) || [])[0];
  if (id && S.loans[id.toUpperCase()]) {
    const l = S.loans[id.toUpperCase()], m = l._mon, ltv = l._debt / m.collateral_value;
    return { tools: ["loan_monitoring", "loan_recovery"], text: `**${name(l)}** is at an LTV of **${pc(ltv)}** against a margin-call level of ${pc(m.call_outlook.call_ltv)}.\n\n- Outstanding: ${fmtM(l._debt, ccy(l))}\n- Collateral: ${fmtM(m.collateral_value, ccy(l))}\n- Stage: ${m.stage_label}\n- Chance of a margin call within 5 sessions: ${pc(m.call_outlook.p_call_within[5], 0)}` };
  }
  if (/closest|clear|nearest|riskiest/.test(t)) {
    const rows = live.map((l) => ({ l, r: (l._debt / l._mon.collateral_value) / l._mon.call_outlook.call_ltv })).sort((a, b) => b.r - a.r).slice(0, 3);
    return { tools: ["list_loans", "loan_monitoring"], text: "The three loans closest to their margin-call level:\n\n" + rows.map(({ l }) => {
      const m = l._mon, v = m.collateral_value, ltv = l._debt / v, pay = Math.max(0, l._debt - m.restoration_level);
      return `- **${name(l)}**: LTV ${pc(ltv)} against a call level of ${pc(m.call_outlook.call_ltv)}. ${pay > 0 ? `A payment of ${fmtM(pay, ccy(l))} would restore it.` : "It is still inside its limits."}`;
    }).join("\n") + "\n\nPay-down amounts bring each loan back below its notice level; adding eligible collateral works too." };
  }
  if (/decision|today|advisor|waiting|approve/.test(t)) {
    const open = Object.values(S.recs).filter((r) => r.status === "open");
    return { tools: ["list_loans", "loan_recovery"], text: `${open.length} recommendations are open:\n\n` + open.map((r) => `- **${name(S.loans[r.loan_id])}**: ${r.kind.replace(/_/g, " ")}, ${r.approvals.length} of ${r.approvals_required} approvals`).join("\n") };
  }
  if (/chance|month|expect|likely/.test(t)) {
    const nc = live.filter((l) => l.stage < 3), e5 = nc.reduce((a, l) => a + l._mon.call_outlook.p_call_within[5], 0), e21 = nc.reduce((a, l) => a + l._mon.call_outlook.p_call_within[21], 0);
    const top = nc.sort((a, b) => b._mon.call_outlook.p_call_within[21] - a._mon.call_outlook.p_call_within[21])[0];
    return { tools: ["list_loans"], text: `Across the ${nc.length} loans without an open call, about **${e21.toFixed(1)}** new margin calls are expected this month and ${e5.toFixed(1)} this week.\n\nThe most likely is **${name(top)}**, with a ${pc(top._mon.call_outlook.p_call_within[21], 0)} chance within a month.` };
  }
  if (/summar|book|outstanding|how many/.test(t)) {
    const by = {}; live.forEach((l) => { const c = ccy(l); by[c] = (by[c] || 0) + l._debt; });
    const worse = live.filter((l) => l.stage >= 1).length;
    return { tools: ["list_loans", "book_risk"], text: `The book has **${live.length} active loans**: ${Object.entries(by).map(([c, v]) => `${fmtM(v, c)} outstanding in ${c}`).join(" and ")}.\n\n${worse} loans are on notice or worse, and ${Object.values(S.recs).filter((r) => r.status === "open").length} recommendations are waiting for a decision.` };
  }
  return { tools: [], text: "In sample-data mode I answer the suggested questions, or questions about a specific loan (for example LN-20481). With your institution's data, ask anything about your book." };
}
routes.push(["POST", /^\/analyst\/ask$/, (m, b) => {
  const r = previewAnswer(b.question || "");
  const used = r.tools.includes("book_risk") || r.tools.length > 2 ? 3 : 1;
  S.credits -= used; S.creditEntries.unshift({ entry_id: rid("crd"), kind: "usage", credits: -used, reason: "Ask Lombard question", actor: "Gilchrist Emeremgini", created_at: new Date().toISOString() });
  return { status: "answered", answer: r.text, tool_calls: r.tools.map((t) => ({ tool: t, ok: true })), read_only: true, credits_used: used, credit_balance: S.credits };
}]);

function latestApproved(id) { return S.policies.filter((p) => p.policy_id === id && p.status === "approved").sort((a, b) => b.version - a.version)[0]; }
function pfView(p) {
  const m = p.market, hs = p.holdings.map((h) => [h.symbol, h.quantity]);
  const by = Object.fromEntries(hs.map(([s, q]) => [s, q * ins(m, s)[0]]));
  return { ...p, valuation: { as_of: iso(today), by_instrument: by, securities_value: value(hs, m), cash: p.cash || 0, total: value(hs, m) + (p.cash || 0) },
    eligibility: hs.map(([s]) => ({ instrument: s, market: m, eligible: true, reasons: [] })), loans: Object.values(S.loans).filter((l) => l.portfolio_id === p.portfolio_id).map((l) => l.loan_id) };
}
function ledger(id) {
  const l = S.loans[id]; if (!l || !l.opened_on) return [];
  const out = [{ entry_id: rid("led"), kind: "disbursement", amount: l.principal, value_date: l.opened_on, settled: 1, ref: "drawdown (cash advanced)" }];
  const days = Math.round((Date.now() - Date.parse(l.opened_on)) / 86400000);
  for (let d = 30; d <= days; d += 30) out.push({ entry_id: rid("led"), kind: "interest", amount: l.principal * 0.245 * 30 / 365, value_date: addDays(-(days - d)), settled: 1, ref: "interest capitalised" });
  return out;
}

const GUIDE = {
  recovery_target: { question: "When a borrower cannot top up and collateral must be sold, when should the selling stop?", default: "notice", options: [
    { value: "notice", label: "Sell until the loan is safe for a very bad week (recommended)", meaning: "Stop selling once the remaining loan would survive a 1-in-100 week without another call.", choose_if: "You want a recovery to be over in one go and to keep losses lowest." },
    { value: "notice_1in10", label: "Sell until the loan is safe for a bad week", meaning: "Stop selling once the remaining loan would survive a 1-in-10 week.", choose_if: "Borrowers keep more collateral; more follow-up sales." },
    { value: "escalation", label: "Sell only until just below the warning level", meaning: "Stop as soon as the loan is back under the warning level.", choose_if: "Selling as little as possible matters more than repeat sales." }] },
  "time_to_cash.first_month_call_share": { question: "How many borrowers may get a margin call in their first month?", default: 0.1, meaning: "A lower share gives a lower starting LTV; a higher share gives a higher LTV and more early calls." },
  stress_test: { question: "When should the full stress test (paid in credits) run?", meaning: "loans_in_trouble: every day for loans with a warning or worse. rotation_sessions: every N trading days for every loan." },
};

export const preview = {
  who: { tenant_id: "tiva-finance-preview", tenant_kind: "sandbox", key_id: "preview", product_roles: ["approver", "operator"], person: "Gilchrist Emeremgini", email: "gilchrist.e@tivafinance.com", institution: "Tiva Finance", signed_in_with: "preview" },
  reset() { seed(); },
  instruments: INSTR,
  async request(method, path, body) {
    if (!S) seed();
    await sleep(path === "/analyst/ask" ? 2600 + Math.random() * 1400 : method === "GET" ? 180 + Math.random() * 260 : 420 + Math.random() * 380);
    for (const [m, re, fn] of routes) {
      if (m !== method) continue;
      const hit = path.match(re);
      if (hit) {
        try { return structuredClone(fn(hit, body)); }
        catch (e) { const { ApiError } = await import("./api.js"); throw new ApiError(e.status || 500, e.detail || e.message); }
      }
    }
    const { ApiError } = await import("./api.js");
    throw new ApiError(404, `preview: ${method} ${path} is not available in preview mode`);
  },
};
