import { h, icon, money, price, pct, int, ccyOf, SYM, field, toggle, toast, chip, stagger, emptyState, initials } from "../ui.js";
import { api } from "../api.js";
import { go } from "../main.js";
import { pageHead, panelHead, btn, busy } from "./common.js";

// One assessment draft per tab session, so navigating away and back keeps the work.
const draft = (globalThis.__lombardDraft ||= { borrower: "", market: "NGX", policy: "", holdings: [{ symbol: "", quantity: "" }], amount: "", purpose: "", portfolio: null, valued: null });
const MARKET_LABEL = { ALL: "All markets · USD loan", "ALL@NGN": "All markets · naira loan", NGX: "NGX", US: "US", CRYPTO: "Crypto", "US+CRYPTO": "US + Crypto", "US@NGN": "US · naira loan", "CRYPTO@NGN": "Crypto · naira loan", "US+CRYPTO@NGN": "US + Crypto · naira loan" };
const newId = (p) => `${p}-${Date.now().toString(36).toUpperCase()}${Math.random().toString(36).slice(2, 5).toUpperCase()}`;

export async function mount(root, params, ctx) {
  const [polR, ...feeds] = await Promise.all([api.get("/policies"), ...["NGX", "US", "CRYPTO"].map((m) => api.get(`/market-data/status?market=${m}`).catch(() => null))]);
  if (!ctx.alive()) return;
  const policies = (polR.policies || []).filter((p) => p.status === "approved");
  const symbols = Object.fromEntries(["NGX", "US", "CRYPTO"].map((m, i) => [m, Object.keys(feeds[i]?.symbols || {}).sort()]));
  const names = Object.fromEntries(["NGX", "US", "CRYPTO"].map((m, i) => [m, Object.fromEntries(Object.entries(feeds[i]?.quotes || {}).map(([s, q]) => [s, q.name]))]));
  // Multi-market collateral: US shares and crypto in one USD loan.
  symbols["US+CRYPTO"] = [...symbols.US, ...symbols.CRYPTO].sort();
  names["US+CRYPTO"] = { ...names.US, ...names.CRYPTO };
  // Naira loans on dollar collateral: the collateral market's instruments.
  symbols.ALL = [...symbols.NGX, ...symbols.US, ...symbols.CRYPTO].sort();
  names.ALL = { ...names.US, ...names.NGX, ...names.CRYPTO };
  for (const m of ["US", "CRYPTO", "US+CRYPTO", "ALL"]) { symbols[`${m}@NGN`] = symbols[m]; names[`${m}@NGN`] = names[m]; }
  const marketsWithPolicy = [...new Set(policies.map((p) => p.body?.market))].filter(Boolean);
  if (!marketsWithPolicy.length) {
    root.replaceChildren(h("div", null, pageHead("New assessment", ["needs an approved lending policy"], [], "#/overview"),
      h("div", { class: "panel" }, emptyState("shield", "Approve a lending policy first", "An assessment applies one of your institution's approved lending policies. Draft one and have a second person approve it.", btn("Go to policies", { kind: "primary", onclick: () => go("#/policies") })))));
    return;
  }
  if (!marketsWithPolicy.includes(draft.market)) draft.market = marketsWithPolicy[0];
  const polFor = (m) => policies.filter((p) => p.body?.market === m);
  if (!polFor(draft.market).some((p) => p.policy_id === draft.policy)) draft.policy = polFor(draft.market)[0]?.policy_id || "";

  const steps = h("div", { class: "steps" });
  const right = h("div", { class: "col", style: "position:sticky;top:96px" });
  const left = h("div", { class: "col" });
  const dl = h("datalist", { id: "sym-list" });
  root.replaceChildren(h("div", null, pageHead("New assessment", [`Draft ${draft.portfolio?.portfolio_id || "unsaved"}`, "advisory · your institution decides"], [steps], "#/overview"),
    h("div", { class: "grid g-main" }, left, right), dl));

  const policy = () => policies.find((p) => p.policy_id === draft.policy && p.body?.market === draft.market);
  const cap = () => { const lp = policy()?.body?.lender_policy || {}; const mk = String(draft.market).split("@")[0]; return mk === "CRYPTO" ? lp.crypto_ltv : mk === "US+CRYPTO" || mk === "ALL" ? Math.min(lp.listed_equity_ltv ?? 1, lp.crypto_ltv ?? 1) : lp.listed_equity_ltv; };
  const ccy = () => ccyOf(draft.market);

  // ---------------- borrower
  const nameIn = h("input", { value: draft.borrower, placeholder: "Borrower name or your customer reference", maxLength: 120 });
  const marketSel = h("select", null, marketsWithPolicy.map((m) => h("option", { value: m, selected: m === draft.market }, MARKET_LABEL[m] || m)));
  const policySel = h("select");
  const fillPolicies = () => policySel.replaceChildren(...polFor(draft.market).map((p) => h("option", { value: p.policy_id, selected: p.policy_id === draft.policy }, `${p.body?.label || p.policy_id} · v${p.version}`)));
  fillPolicies();
  const borrowerCard = h("div", { class: "panel" }, panelHead("Borrower & policy"),
    h("div", { class: "grid", style: "grid-template-columns:1.3fr 1fr 1fr;gap:16px" }, field("Borrower", nameIn), field("Market", marketSel), field("Lending policy", policySel)));
  nameIn.addEventListener("input", () => { draft.borrower = nameIn.value; sync(); });
  marketSel.addEventListener("change", () => {
    draft.market = marketSel.value; draft.policy = polFor(draft.market)[0]?.policy_id || ""; fillPolicies();
    draft.holdings = [{ symbol: "", quantity: "" }]; draft.portfolio = null; draft.valued = null; drawHoldings(); sync();
  });
  policySel.addEventListener("change", () => { draft.policy = policySel.value; sync(); });

  // ---------------- collateral
  const tbody = h("tbody");
  const valueBtn = btn("Value collateral", { icon: "refresh", size: "s" });
  const addBtn = btn("Add holding", { icon: "plus", size: "s", onclick: () => { draft.holdings.push({ symbol: "", quantity: "" }); drawHoldings(true); } });
  const totalEl = h("div", { class: "figure-m num" }, "—");
  const collErr = h("div", { class: "err hide mt12" });
  const collateral = h("div", { class: "panel" }, panelHead("Collateral", [addBtn, valueBtn]),
    h("table", { class: "table" }, h("thead", null, h("tr", null, h("th", null, "Instrument"), h("th", { class: "r" }, "Quantity"), h("th", { class: "r" }, "Value"), h("th", null, "Eligibility"), h("th", null, ""))), tbody),
    collErr,
    h("div", { class: "row between mt16" }, String(draft.market) === "ALL" ? h("div", { class: "row small faint", style: "gap:8px" }, icon("info", 15), "Dollar loan: NGX shares need a naira loan.") : h("div"),
      h("div", { class: "row", style: "gap:14px;align-items:baseline" }, h("span", { class: "overline" }, "Total collateral"), totalEl)));
  function drawHoldings(focusLast) {
    dl.replaceChildren(...(symbols[draft.market] || []).map((s) => h("option", { value: s }, names[draft.market]?.[s] || "")));
    const val = draft.valued;
    tbody.replaceChildren(...draft.holdings.map((hd, i) => {
      const sym = h("input", { value: hd.symbol, placeholder: { CRYPTO: "BTC", NGX: "GTCO", US: "AAPL", NGN: "AAPL" }[String(draft.market).split("@")[0]] || "Any symbol: AAPL, GTCO, BTC", "aria-label": "Instrument" });
      const qty = h("input", { value: hd.quantity, placeholder: "0", inputMode: "decimal", style: "text-align:right", "aria-label": "Quantity" });
      sym.setAttribute("list", "sym-list");
      sym.addEventListener("input", () => { hd.symbol = sym.value.toUpperCase().trim(); hd.market = found[hd.symbol] || hd.market; stale(); search(hd.symbol); });
      qty.addEventListener("input", () => { hd.quantity = qty.value.replace(/[^0-9.]/g, ""); stale(); });
      qty.addEventListener("blur", () => { const n = Number(hd.quantity); if (n) qty.value = n.toLocaleString("en-US", { maximumFractionDigits: 8 }); });
      qty.addEventListener("focus", () => (qty.value = hd.quantity));
      if (Number(hd.quantity)) qty.value = Number(hd.quantity).toLocaleString("en-US", { maximumFractionDigits: 8 });
      const v = val?.by?.[hd.symbol];
      const el = val?.eligibility?.find((e) => e.instrument === hd.symbol);
      const row = h("tr", null,
        h("td", { style: "width:32%" }, h("div", { class: "input", style: "height:42px" }, sym), names[draft.market]?.[hd.symbol] ? h("div", { class: "sub" }, names[draft.market][hd.symbol]) : null),
        h("td", { style: "width:24%" }, h("div", { class: "input", style: "height:42px" }, qty)),
        h("td", { class: "r mono val" }, v != null ? h("div", null, money(v, ccy()), Number(hd.quantity) ? h("div", { class: "sub" }, `@ ${price(v / Number(hd.quantity), ccy())}`) : null) : h("span", { class: "faint" }, "—")),
        h("td", null, el ? chip(el.eligible ? "ok" : "sale", el.eligible ? "Eligible" : (el.reasons || [])[0] || "Not eligible") : h("span", { class: "xs" }, val ? "" : "not valued")),
        h("td", { class: "r" }, draft.holdings.length > 1 ? h("button", { class: "iconbtn", style: "width:30px;height:30px", "aria-label": "Remove", onclick: () => { draft.holdings.splice(i, 1); stale(); drawHoldings(); } }, icon("x", 14)) : null));
      return row;
    }));
    if (focusLast) tbody.lastElementChild?.querySelector("input")?.focus();
    totalEl.textContent = val ? money(val.total, ccy()) : "—";
  }
  // Every instrument Lombard covers in the policy's markets, as you type (11 Dec 2026).
  const found = {};
  let searchT = null;
  function search(q) {
    clearTimeout(searchT);
    if (!q) return;
    searchT = setTimeout(async () => {
      const r = await api.get(`/instruments?q=${encodeURIComponent(q)}&market=${encodeURIComponent(String(draft.market).split("@")[0])}&limit=12`).catch(() => null);
      if (!r) return;
      dl.replaceChildren(...r.instruments.map((x) => { found[x.symbol] ||= x.market; return h("option", { value: x.symbol }, `${x.name || x.symbol} · ${x.market === "CRYPTO" ? "Crypto" : x.market}`); }));
    }, 180);
  }
  function stale() { if (draft.valued) { draft.valued = null; totalEl.textContent = "—"; tbody.querySelectorAll("td.val").forEach((td) => (td.innerHTML = '<span class="faint">—</span>')); } sync(); }
  valueBtn.addEventListener("click", () => valueCollateral());
  async function valueCollateral() {
    collErr.classList.add("hide");
    const multi = String(draft.market).startsWith("ALL") || String(draft.market).startsWith("US+CRYPTO");
    const hs = draft.holdings.filter((x) => x.symbol && Number(x.quantity) > 0)
      .map((x) => ({ symbol: x.symbol, quantity: Number(x.quantity), ...(multi && (found[x.symbol] || x.market) ? { market: found[x.symbol] || x.market } : {}) }));
    if (!draft.borrower.trim()) { nameIn.parentElement.classList.add("invalid"); nameIn.focus(); toast("Add the borrower first", "notice"); return; }
    if (!hs.length) { toast("Add at least one holding with a quantity", "notice"); return; }
    // Lombard checks each instrument when it values the collateral (prices for a stock nobody has
    // pledged yet are fetched then); nothing is refused here for lacking a live price.
    await busy(valueBtn, async () => {
      try {
        let pf;
        if (draft.portfolio && draft.portfolio.market === draft.market && draft.portfolio.borrower === draft.borrower.trim() && !draft.portfolio.loan) {
          pf = await api.put(`/portfolios/${encodeURIComponent(draft.portfolio.portfolio_id)}`, { holdings: hs, cash: 0 });
        } else {
          const id = newId("PF");
          pf = await api.post("/portfolios", { portfolio_id: id, borrower_ref: draft.borrower.trim(), market: draft.market, holdings: hs, cash: 0 });
          draft.portfolio = { portfolio_id: id, market: draft.market, borrower: draft.borrower.trim() };
        }
        const v = pf.valuation || {};
        draft.valued = { total: v.total ?? v.securities_value, by: v.by_instrument || {}, eligibility: pf.eligibility || [], as_of: v.as_of, simulated: v.simulated_prices };
        drawHoldings(); sync(); indicate(true);
        tbody.querySelectorAll("tr").forEach((tr, i) => { tr.style.animation = `rise .6s var(--ease) ${i * 60}ms both`; });
      } catch (e) { collErr.textContent = e.message; collErr.classList.remove("hide"); }
    });
  }

  // ---------------- terms
  const amountIn = h("input", { value: draft.amount ? Number(draft.amount).toLocaleString("en-US") : "", placeholder: "Leave blank for the maximum", inputMode: "decimal" });
  amountIn.addEventListener("input", () => { draft.amount = amountIn.value.replace(/[^0-9.]/g, ""); indicate(); });
  amountIn.addEventListener("blur", () => { if (Number(draft.amount)) amountIn.value = Number(draft.amount).toLocaleString("en-US"); });
  amountIn.addEventListener("focus", () => (amountIn.value = draft.amount));
  const amountField = field("Amount requested", amountIn, ccy());
  const termsGrid = h("div", { class: "grid", style: "grid-template-columns:1.4fr 1fr 1fr 1fr;gap:16px" });
  const terms = h("div", { class: "panel" }, panelHead("Loan terms", h("span", { class: "xs" }, "from your policy · fixed per policy version")), termsGrid);
  function drawTerms() {
    const c = policy()?.body?.contract || {}, r = policy()?.body?.recovery || {};
    const ro = (label, v, unit) => h("div", { class: "field" }, h("label", null, label), h("div", { class: "input", style: "background:transparent" }, h("span", { style: "font-size:15px" }, v), h("span", { class: "unit", style: "margin-left:auto" }, unit)));
    termsGrid.replaceChildren(amountField, ro("Tenor", c.tenor_days ?? "—", "days"), ro("Interest", c.annual_rate != null ? (c.annual_rate * 100).toFixed(2) : "—", "% p.a."), ro("Grace after a call", c.margin_call_grace_sessions ?? "—", "sessions"));
    amountField.querySelector(".unit").textContent = ccy();
    terms.querySelector(".policy-note")?.remove();
    terms.append(h("div", { class: "row small mt16 policy-note", style: "gap:12px" }, h("span", { class: "c-ok" }, icon("shield", 16)),
      h("div", null, h("div", null, "A sale is advised the moment waiting would be unsafe"), h("div", { class: "faint" }, `Sales need ${r.approvals_required || 2} approvers · grace and terms from your policy`))));
  }

  // ---------------- live indication
  const indicator = h("div", { class: "panel" });
  const submit = btn("Get decision", { kind: "primary", onclick: () => decide() });
  submit.style.flex = "1";
  function indicate(animate) {
    const val = draft.valued, c = cap();
    if (!val) {
      indicator.replaceChildren(panelHead("Live indication", chip("neutral", "Waiting for collateral")),
        h("div", { class: "empty", style: "padding:36px 8px" }, h("div", { class: "ico" }, icon("layers", 22)), h("h4", null, "Value the collateral"), h("div", { class: "small" }, "Add the borrower's holdings and value them at current prices to see what your policy allows.")),
        h("div", { class: "row mt8" }, submit));
      submit.disabled = true; return;
    }
    const maxPol = c != null ? Math.floor((val.total * c) / 1000) * 1000 : null;
    const req = Number(draft.amount) || null;
    const share = req && maxPol ? req / maxPol : 1;
    const largest = Math.max(...Object.values(val.by)) / val.total;
    const elig = val.eligibility.filter((e) => e.eligible).length;
    const fig = h("span", { class: "num" }, money(maxPol, ccy()).replace(SYM[ccy()], ""));
    indicator.replaceChildren(panelHead("Live indication", chip("info", "Policy ceiling")),
      h("div", { class: "muted small" }, "Your policy allows up to"),
      h("div", { class: "figure-xl mt12", style: "font-size:48px" }, h("span", { class: "ccy", style: "font-size:24px" }, SYM[ccy()]), fig),
      h("div", { class: "meter mt20" }, h("i", { style: { width: animate ? "0%" : `${Math.min(100, share * 100)}%` }, ref: (i) => animate && requestAnimationFrame(() => requestAnimationFrame(() => (i.style.width = `${Math.min(100, share * 100)}%`))) })),
      h("div", { class: "row between xs mt8" }, h("span", null, req ? `Requested ${money(req, ccy(), { compact: true })} · ${pct(share, 0)} of the ceiling` : "Requesting the maximum the risk check supports"), h("span", { class: "c-champ" }, req ? `${pct(req / val.total)} LTV` : `${pct(c, 0)} cap`)),
      h("div", { class: "divider" }),
      h("div", { class: "checks" },
        check(elig === val.eligibility.length, `${elig} of ${val.eligibility.length} holding${val.eligibility.length === 1 ? "" : "s"} eligible on ${draft.market}`),
        check(true, `Valued ${val.simulated ? "at sandbox prices" : "at current market prices"} · ${val.as_of || "today"}`),
        check(true, `Same-currency loan (${ccy()})`),
        check(largest <= 0.6, `Largest holding ${pct(largest, 0)} of value`, largest > 0.6 ? "notice" : null),
        req && maxPol && req > maxPol ? check(false, "Requested amount is above the policy ceiling", "sale") : null),
      h("div", { class: "row mt24" }, btn("Save draft", { onclick: () => toast("Draft kept for this session", "ok", "Come back to New assessment to continue.") }), submit));
    submit.disabled = !draft.policy || (req && maxPol && req > maxPol);
  }
  const check = (ok, text, tone) => h("div", { class: "ck" }, ok == null ? h("span", { class: "c-info" }, icon("info", 16)) : h("span", { class: ok ? "c-ok" : tone ? `c-${tone}` : "c-sale" }, icon(ok ? "check" : "alert", 16)), h("span", { class: ok == null ? "muted" : "" }, text));

  function sync() {
    const s1 = !!(draft.borrower.trim() && draft.policy), s2 = !!draft.valued;
    const st = [["Borrower", s1], ["Collateral", s2], ["Terms", s1 && s2], ["Decision", false]];
    const active = !s1 ? 0 : !s2 ? 1 : 2;
    steps.replaceChildren(...st.flatMap(([label, done], i) => [i ? h("span", { class: "step-line" }) : null, h("div", { class: `step ${i === active ? "on" : done && i < active ? "done" : ""}` }, h("span", { class: "n" }, done && i < active ? icon("check", 13, 2.2) : String(i + 1)), label)]).filter(Boolean));
    drawTerms(); indicate();
  }

  async function decide() {
    const req = Number(draft.amount) || null;
    const id = newId("LN");
    const phases = ["Checking eligibility and data freshness", "Measuring time to cash for each holding", "Simulating the bad case until the cash arrives", "Confirming with an independent rerun"];
    const ph = phases.map((p) => h("div", { class: "ph" }, h("span", { class: "c" }), p));
    const meter = h("i", { style: { width: "4%" } });
    const statusLine = h("div", { class: "xs" }, "Queued");
    const comp = h("div", { class: "panel compute swap", style: "min-height:520px" }, h("div", { class: "orbit" }, h("i"), h("i")),
      h("div", null, h("div", { class: "figure-m" }, `Assessing ${draft.borrower.trim()}`), h("div", { class: "muted small mt8" }, `${money(draft.valued.total, ccy())} of ${draft.market} collateral · ${policy()?.body?.label || draft.policy}`)),
      h("div", { class: "phases" }, ph), h("div", { style: "width:320px" }, h("div", { class: "meter" }, meter), h("div", { class: "row between mt8" }, statusLine, h("span", { class: "xs" }, "usually under a minute"))));
    const prev = [...root.firstElementChild.children];
    root.firstElementChild.replaceChildren(pageHead("Getting a decision", [draft.borrower.trim(), id], [steps]), comp);
    steps.querySelectorAll(".step").forEach((s, i) => { s.className = `step ${i === 3 ? "on" : "done"}`; if (i < 3) s.querySelector(".n").replaceChildren(icon("check", 13, 2.2)); });
    let k = 0; const tick = setInterval(() => { if (k < phases.length) { ph[k - 1]?.classList.replace("on", "done"); ph[k]?.classList.add("on"); meter.style.width = `${10 + k * 22}%`; k++; } }, 1100);
    ph[0].classList.add("on");
    try {
      const out = await api.post("/loans", { loan_id: id, portfolio_id: draft.portfolio.portfolio_id, policy_id: draft.policy, requested_amount: req || undefined });
      let jobId = out.job?.job_id || out.evaluation_job_id;
      for (let hop = 0; jobId && hop < 4; hop++) {
        const j = await api.job(jobId, (j) => { statusLine.textContent = j.status === "running" ? "Computing" : j.status === "queued" ? "Queued" : j.status; });
        if (j.status === "failed") throw new Error(j.error || "The assessment failed. Nothing was booked.");
        if (j.status !== "superseded") break;
        const lv = await api.get(`/loans/${encodeURIComponent(id)}`); jobId = lv.evaluation_job_id !== jobId ? lv.evaluation_job_id : null;
      }
      clearInterval(tick); ph.forEach((p) => { p.classList.remove("on"); p.classList.add("done"); }); meter.style.width = "100%"; statusLine.textContent = "Done";
      draft.portfolio.loan = id;
      await new Promise((r) => setTimeout(r, 520));
      Object.assign(draft, { borrower: "", holdings: [{ symbol: "", quantity: "" }], amount: "", portfolio: null, valued: null });
      ctx.refreshBadges();
      go(`#/decision/${encodeURIComponent(id)}`);
    } catch (e) {
      clearInterval(tick);
      toast("The assessment didn't complete", "sale", e.message);
      root.firstElementChild.replaceChildren(...prev); sync();
    }
  }

  left.append(borrowerCard, collateral, terms);
  right.append(indicator);
  stagger(left); stagger(right);
  drawHoldings(); sync();
  if (draft.valued) indicate();
}
