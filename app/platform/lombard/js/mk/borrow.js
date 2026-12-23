// Lombard Markets, borrowers (rebuilt 13 Dec 2026). One vault with two addresses (every EVM network,
// and Solana); every offer in one list, Lombard's lenders beside Aave's and Morpho's, each with its
// source's mark; offers ranked by how much of your vault they take; a suggested set of offers that
// covers the whole vault; and every screen reachable without a wallet (plan a vault, or walk through
// Lombard's demo vault read-only). Nothing moves until your wallet signs.
import { h, icon, pct, chip, toast, segmented, drawer } from "../ui.js";
import {
  W, EVM, EVM_NETS, SOL, netByKey, netByChain, DOLLARS, UNIVERSE, api, poll, send, sendAll, solSend, button, guard, short, usd, compact, bps, amt, norm,
  mark, chainMark, tokenMark, sourceMark, lombardMark, connectEvm, connectSol, startDemo, addressBlock, labelled, readOnly,
} from "./core.js";

const B = { assets: {}, vaults: {}, lombard: [], defiRows: null, defiError: null,
  plan: null, asset: "all", source: "all", sort: "fit", shown: 20, loading: true };
let redraw = () => {};

// ---------------------------------------------------------------- data

export async function load(r) {
  redraw = r;
  B.loading = true; redraw();
  const vault = (net, who) => (who ? api("GET", `/vaults/${net}/${who}`).catch((e) => { toast(e.message, "sale"); return null; }) : null);
  const nets = [...EVM_NETS, SOL];
  const per = await Promise.all(nets.map(async (n) => {
    const who = n === SOL ? W.sol : W.evm;
    const [a, o, v] = await Promise.all([
      api("GET", `/assets/${n.key}`).then((x) => x.assets).catch(() => []),
      api("GET", `/offers/${n.key}`).then((x) => x.offers).catch(() => []),
      vault(n.key, who)]);
    return { n, a, o, v };
  }));
  B.assets = Object.fromEntries(per.map((x) => [x.n.key, x.a]));
  B.vaults = Object.fromEntries(per.map((x) => [x.n.key, x.v]));
  B.lombard = per.flatMap((x) => x.o.map((o) => lombardOffer(o, x.n)));
  B.loading = false;
  redraw();
  if (!B.defiRows) {
    const syms = [...new Set([...UNIVERSE, ...holdings().map((x) => x.symbol)])].join(",");
    try { B.defiRows = (await api("GET", `/defi/markets?limit=500&collateral=${encodeURIComponent(syms)}`)).markets || []; }
    catch (e) { B.defiRows = []; B.defiError = e.message; }
    redraw();
  }
}

const evmVaults = () => EVM_NETS.map((n) => [n, B.vaults[n.key]]).filter(([, v]) => v);
const solVault = () => B.vaults[SOL.key];

function lombardOffer(o, net) {
  const family = net === SOL ? "sol" : "evm";
  const listed = (B.assets[net.key] || []).map((a) => a.symbol);
  const p = o.lender_profile || {};
  return { id: `L-${net.key}-${o.offer_id ?? o.offer}`, source: "lombard", family, net, chainId: net === SOL ? "solana" : net.chainIdNum,
    chain: net.label, chainKey: net.mark,
    lender: p.name || short(o.lender), verified: p.verified, accepts: (o.accepts || listed).map(norm), anyListed: o.all_assets,
    rate: o.rate_bps / 10_000, fixed: true, term: o.term_days, available: o.available, availableUsd: o.available, currency: o.currency,
    automatic: o.automatic, test: true, raw: o };
}

// Aave lends from a pool (one offer, many collaterals); Morpho market by market (one collateral each).
function defiOffers() {
  const by = new Map();
  for (const r of B.defiRows || []) {
    if (!DOLLARS.has(String(r.loan).toUpperCase())) continue;
    const key = r.protocol === "Morpho" ? `M-${r.market}` : r.spoke ? `A4-${r.spoke}-${r.loan_address}` : `A3-${r.pool}-${r.loan_address}`;
    let o = by.get(key);
    if (!o) {
      o = { id: key, source: String(r.protocol).toLowerCase(), family: "evm", chain: r.chain, chainKey: r.chain, chainId: r.chain_id,
        lender: r.protocol === "Morpho" ? (r.opened_by_lombard ? "Morpho market (opened by Lombard)" : "Morpho market") : r.spoke ? `Aave ${r.market || "V4"}` : `Aave ${String(r.market || "").replace(/^AaveV3/, "") || "V3"}`,
        protocol: r.protocol, accepts: [], per: {}, rate: r.borrow_apy, fixed: false, term: null, available: r.available_usd,
        availableUsd: r.available_usd, currency: r.loan, automatic: true, test: false, rows: [], v4: !!r.spoke };
      by.set(key, o);
    }
    const s = norm(r.collateral);
    if (!o.per[s]) { o.accepts.push(s); o.per[s] = r; }
    o.rows.push(r);
  }
  // Only offers with money to lend (or whose pool doesn't report it).
  return [...by.values()].filter((o) => o.availableUsd == null || o.availableUsd >= 10_000);
}

const allOffers = () => [...B.lombard, ...defiOffers()];

// What the person holds (their vaults), or what they plan to hold.
function holdings() {
  if (B.plan && !W.evm && !W.sol) return B.plan.map((p) => ({ symbol: p.symbol, label: p.symbol, family: "any", value: p.usd, plan: true }));
  const out = [];
  for (const [n, v] of evmVaults()) {
    for (const x of v.holdings || []) if (x.amount > 0) out.push({ symbol: norm(x.symbol), label: x.native ? `${x.symbol} (coin)` : x.symbol, family: "evm", net: n, chainId: n.chainIdNum, value: x.value || 0, amount: x.amount, token: x.token, decimals: x.decimals });
  }
  for (const x of solVault()?.holdings || []) if (x.amount > 0 && x.listed) out.push({ symbol: norm(x.symbol), label: x.symbol, family: "sol", net: SOL, chainId: "solana", value: x.value || 0, amount: x.amount, mint: x.mint, decimals: x.decimals });
  return out;
}

// An asset fits an offer when the offer takes it and it sits on the offer's network (a plan has no
// network yet). "Elsewhere" means the offer takes it but on another network: move it there first.
const chainOfHolding = (x) => x.chainId;
const chainOfOffer = (o) => o.chainId;
const fits = (o, x) => o.accepts.includes(x.symbol) && (x.family === "any" || chainOfHolding(x) === chainOfOffer(o));
function fitOf(o, hs = holdings()) {
  const inn = hs.filter((x) => fits(o, x));
  const elsewhere = hs.filter((x) => !fits(o, x) && o.accepts.includes(x.symbol) && o.family === x.family);
  const value = inn.reduce((s, x) => s + (x.value || 0), 0);
  const total = hs.reduce((s, x) => s + (x.value || 0), 0);
  return { inn, elsewhere, value, share: total ? value / total : 0, n: inn.length, of: hs.length };
}

// Whether an offer can be taken from here now, and if not, why.
function liveness(o) {
  if (o.source === "lombard") return { ok: true };
  if (netByChain(o.chainId)) return { ok: true };
  return { ok: false, why: `Taking this offer from your Lombard vault needs the vault on ${o.chain}. Lombard's contracts run on test networks until the security audit and the legal review are done; on main networks this offer opens then.` };
}

// ---------------------------------------------------------------- page

export function view() {
  const hs = holdings();
  return h("div", null,
    hero(),
    vaultSection(hs),
    hs.length ? coverSection(hs) : null,
    offersSection(hs));
}

function hero() {
  const lombardUsd = B.lombard.reduce((s, o) => s + (o.available || 0), 0);
  const d = defiOffers();
  const sum = (src) => d.filter((o) => o.source === src && o.availableUsd != null).reduce((s, o) => s + o.availableUsd, 0);
  const aave = sum("aave"), morpho = sum("morpho");
  const unreported = d.filter((o) => o.availableUsd == null).length;
  const total = lombardUsd + aave + morpho;
  const row = (m, name, v, note) => h("div", { class: "lq-row" }, m, h("span", { class: "nm" }, name), h("span", { class: "nt" }, note), h("span", { class: "v num" }, v));
  return h("div", { class: "mk-hero" },
    h("div", null, h("h1", null, "Borrow against your portfolio."),
      h("p", null, "Your assets stay in a vault you control. Every lender in one place: Lombard's lenders, Aave and Morpho. Lombard sets a safe limit, watches the loan around the clock, and sells only what's needed if it must.")),
    h("div", { class: "mk-liq" },
      h("div", { class: "lq-label" }, "Available to borrow now"),
      h("div", { class: "lq-fig num" }, B.defiRows ? compact(total) : h("span", { class: "sk line", style: "width:140px;display:inline-block" })),
      h("div", { class: "lq-rows" },
        row(lombardMark(18), "Lombard lenders", `${amt(lombardUsd, 0)} tUSD`, "test networks"),
        row(sourceMark("aave", 18), "Aave", B.defiRows ? compact(aave) : "…", "live"),
        row(sourceMark("morpho", 18), "Morpho", B.defiRows ? compact(morpho) : "…", "live")),
      h("div", { class: "lq-note" }, `Dollar loans against the assets Lombard covers. Aave and Morpho figures are their live main-network money, from their public APIs${unreported ? `; ${unreported} Aave pool${unreported === 1 ? " doesn't" : "s don't"} report it and ${unreported === 1 ? "isn't" : "aren't"} counted` : ""}.`)));
}

// ---------------------------------------------------------------- your vault

function steps(hs) {
  const connected = !!(W.evm || W.sol);
  const created = evmVaults().some(([, v]) => v.exists) || !!solVault();
  const funded = hs.some((x) => !x.plan);
  const borrowing = evmVaults().some(([, v]) => v.loan) || !!solVault()?.loan;
  const items = [["Connect a wallet", connected], ["Create your vault", created], ["Add assets", funded], ["Pick an offer", borrowing]];
  const cur = items.findIndex(([, d]) => !d);
  return h("ol", { class: "mk-steps" }, items.map(([t, d], i) => h("li", { class: d ? "done" : i === cur ? "now" : "" },
    h("span", { class: "n" }, d ? icon("check", 12, 2.2) : String(i + 1)), t)));
}

function vaultSection(hs) {
  const head = h("div", { class: "mk-sechead" }, h("div", null, h("h2", null, "Your vault"),
    h("p", { class: "muted small" }, "One vault, two addresses: one for every EVM network Lombard runs on, one for Solana. What's in it stays yours; Lombard can only sell from it if a loan passes its sale level.")),
    steps(hs));
  if (!W.evm && !W.sol) return h("section", { class: "mk-section" }, head, noWallet());
  return h("section", { class: "mk-section" }, head, vaultCard(hs));
}

function noWallet() {
  const planner = B.plan ? planPanel() : null;
  return h("div", { class: "mk-vault preview" },
    h("div", { class: "mk-vgrid" },
      h("div", { class: "mk-vaddr" },
        addrRow(chainMark("ethereum", 18), "EVM networks", null, "Connect an EVM wallet to see your vault's address."),
        addrRow(chainMark("solana", 18), "Solana", null, "Connect a Solana wallet to see your vault's address.")),
      h("div", { class: "mk-vstart" },
        h("h3", null, "Start with a wallet, or look around first."),
        h("p", { class: "muted small" }, "Connect the wallet that holds your tokenized shares or coins. No wallet yet? Walk through Lombard's demo vault, or tell us what you'd bring and see which offers fit."),
        h("div", { class: "mk-actions" },
          button("Connect EVM wallet", "primary", () => connectEvm(() => load(redraw))),
          button("Connect Solana wallet", "", () => connectSol(() => load(redraw))),
          button("Explore the demo vault", "", () => startDemo(() => load(redraw))),
          B.plan ? null : button("Plan without a wallet", "", () => { B.plan = []; redraw(); })))),
    planner);
}

function addrRow(m, title, address, empty, extra) {
  return h("div", { class: "mk-arow" }, h("div", { class: "row", style: "gap:8px;align-items:center" }, m, h("strong", null, title)),
    address ? h("div", { class: "row", style: "gap:6px;align-items:center" }, h("code", null, short(address)),
      h("button", { class: "iconbtn", "aria-label": "Copy address", onclick: () => { navigator.clipboard?.writeText(address); toast("Address copied", "ok"); } }, icon("copy", 13)))
      : h("div", { class: "muted small" }, empty), extra || null);
}

// Plan a vault without a wallet: what you'd bring, in dollars, drives the offers below.
function planPanel() {
  const chips = h("div", { class: "mk-chips" }, UNIVERSE.map((s) => {
    const on = B.plan.some((p) => p.symbol === s);
    return h("button", { class: `mk-chip ${on ? "on" : ""}`, onclick: () => {
      B.plan = on ? B.plan.filter((p) => p.symbol !== s) : [...B.plan, { symbol: s, usd: 10_000 }]; redraw();
    } }, s);
  }));
  const rows = B.plan.map((p) => {
    const input = h("input", { type: "number", min: 0, step: 1000, value: p.usd, "aria-label": `${p.symbol} in dollars` });
    input.addEventListener("change", () => { p.usd = Math.max(0, Number(input.value) || 0); redraw(); });
    return h("div", { class: "mk-prow" }, h("span", { class: "asset" }, p.symbol), h("div", { class: "input" }, h("span", { class: "unit" }, "$"), input),
      h("button", { class: "iconbtn", "aria-label": `Remove ${p.symbol}`, onclick: () => { B.plan = B.plan.filter((q) => q !== p); redraw(); } }, icon("x", 13)));
  });
  return h("div", { class: "mk-plan" },
    h("div", { class: "row between" }, h("strong", null, "Plan a vault"), h("button", { class: "linkbtn", onclick: () => { B.plan = null; redraw(); } }, "Close")),
    h("p", { class: "muted small" }, "Pick what you'd bring and roughly how much. Offers below rank by how much of it they take, and Lombard suggests a set that covers all of it."),
    chips, rows.length ? h("div", { class: "mk-prows" }, rows) : null);
}

function vaultCard(hs) {
  const ev = evmVaults(), vs = solVault();
  const evAddr = ev.find(([, v]) => v.vault)?.[1]?.vault;
  const total = hs.reduce((s, x) => s + (x.value || 0), 0);
  // Every EVM network: the same address, created or not on each (creating is one transaction there).
  const netList = h("div", { class: "mk-netlist" }, ev.map(([n, v]) => h("div", { class: "nl-row" },
    h("span", { class: "netchip" }, chainMark(n.mark, 13), n.label),
    v.exists ? chip("ok", "Created") : button("Create", "", async () => { await send(v.create_tx, n); await load(redraw); }))));
  const evmRow = W.evm ? addrRow(chainMark("ethereum", 18), "EVM networks", evAddr, "Loading…", netList)
    : addrRow(chainMark("ethereum", 18), "EVM networks", null, "", button("Connect EVM wallet", "", () => connectEvm(() => load(redraw))));
  const solRow = W.sol ? addrRow(chainMark("solana", 18), "Solana", vs?.vault, "Loading…",
    h("span", { class: "netchip" }, chainMark("solana", 13), SOL.label, chip("ok", "Ready")))
    : addrRow(chainMark("solana", 18), "Solana", null, "", button("Connect Solana wallet", "", () => connectSol(() => load(redraw))));
  const table = hs.length ? labelled(h("table", { class: "table mk-table mk-hold" },
    h("thead", null, h("tr", null, ...["Asset", "Network", "Amount", "Value", "In a loan"].map((t, i) => h("th", { class: i >= 2 && i <= 3 ? "r" : "" }, t)))),
    h("tbody", null, hs.map((x) => {
      const loan = B.vaults[x.net.key]?.loan;
      return h("tr", null,
        h("td", null, h("span", { class: "asset" }, tokenMark(x.label, x.family === "evm" ? x.chainId : null, x.token, 18), x.label)),
        h("td", null, h("span", { class: "asset" }, chainMark(x.net.mark, 14), x.net.label)),
        h("td", { class: "r num" }, amt(x.amount, 6)),
        h("td", { class: "r num" }, x.value ? usd(x.value) : "—"),
        h("td", null, loan ? chip("info", "Pledged") : h("span", { class: "muted" }, "Free")));
    }))))
    : h("div", { class: "mk-empty small" }, ev.length && !ev.some(([, v]) => v.exists) ? "Create your vault on a network, then add assets. You can send assets to its address even before you create it." : "Nothing in your vault yet. Add assets to borrow against them.");
  const loans = [...ev.map(([n, v]) => [n, v]), [SOL, vs]].filter(([, v]) => v?.loan).map(([n, v]) => loanBlock(n, v.loan, v));
  return h("div", { class: "mk-vault" },
    h("div", { class: "mk-vgrid" },
      h("div", { class: "mk-vaddr" }, evmRow, solRow),
      h("div", { class: "mk-vbody" },
        h("div", { class: "row between", style: "align-items:flex-end" },
          h("div", null, h("div", { class: "pos-label" }, "In your vault"), h("div", { class: "pos-figure num" }, usd(total))),
          h("div", { class: "mk-actions" }, button("Add assets", "", () => depositDrawer()),
            hs.length ? button("Take back", "", () => takeBackDrawer()) : null,
            ev.some(([n, v]) => n.cctp && v.exists) ? button("Send to another network", "", () => sendNetworkDrawer()) : null,
            ev.some(([n, v]) => n.card && v.exists) ? button("Card", "", () => cardDrawer()) : null)),
        table)),
    loans);
}

// ---------------------------------------------------------------- loans

function meter(ltvBps, lv, { preview = false } = {}) {
  const scale = Math.max(10_000 * 0.9, (lv?.liquidation_bps || 0) + 1000);
  const at = (b) => `${Math.min(100, (b / scale) * 100)}%`;
  const tone = !lv ? "ok" : ltvBps >= lv.liquidation_bps ? "sale" : ltvBps >= lv.call_bps ? "call" : "ok";
  return h("div", { class: `mk-meter ${preview ? "preview" : ""}` },
    h("div", { class: "track" },
      h("div", { class: `fill ${tone}`, style: { width: at(ltvBps) } }),
      lv ? h("div", { class: "tick call", style: { left: at(lv.call_bps) } }, h("span", null, `Margin call ${bps(lv.call_bps)}`)) : null,
      lv ? h("div", { class: "tick sale", style: { left: at(lv.liquidation_bps) } }, h("span", null, `Sale ${bps(lv.liquidation_bps)}`)) : null),
    h("div", { class: "now", style: { left: at(ltvBps) } }, bps(ltvBps)));
}

function loanBlock(net, l, v) {
  const lv = l.levels || {};
  const value = v?.value || 0;
  const ltv = l.ltv_bps ?? (value ? Math.round((l.debt / value) * 10_000) : 0);
  return h("div", { class: `mk-loan ${l.margin_call_deadline ? "alert" : ""}` },
    h("div", { class: "pos-block" }, h("div", { class: "pos-label" }, h("span", { class: "asset" }, chainMark(net.mark, 14), `Loan on ${net.label}`)),
      h("div", { class: "pos-figure num" }, usd(l.debt)), l.margin_call_deadline ? chip("sale", "Margin call") : chip("ok", "Healthy")),
    h("div", { class: "pos-block grow" }, h("div", { class: "pos-label" }, "Loan-to-value"), meter(ltv, lv),
      l.margin_call_deadline
        ? h("div", { class: "pos-warn" }, `Add assets or repay part of the loan by ${new Date(l.margin_call_deadline * 1000).toLocaleString()}.`)
        : h("div", { class: "muted small" }, `If it passes the sale level, Lombard sells only enough to bring it back to ${bps(lv.target_bps)}. The levels move with the market.`)),
    h("div", { class: "mk-actions" }, button("Repay", "primary", () => repayDrawer(net, l))));
}

// ---------------------------------------------------------------- covering the whole vault

// A suggested set of offers that together take everything in the vault: at most one Lombard loan per
// network (a vault holds one Lombard loan at a time there), then the cheapest Aave or Morpho offer for
// whatever is left, asset by asset.
function coverPlan(hs) {
  let left = hs.filter((x) => (x.value || 0) > 0);
  const lines = [];
  for (const net of [...EVM_NETS, SOL]) {
    const cands = B.lombard.filter((o) => o.net === net && o.available > 0)
      .map((o) => ({ o, f: fitOf(o, left) })).filter((c) => c.f.n).sort((a, b) => b.f.value - a.f.value || a.o.rate - b.o.rate);
    if (cands.length) { lines.push({ o: cands[0].o, assets: cands[0].f.inn }); left = left.filter((x) => !cands[0].f.inn.includes(x)); }
  }
  const defi = defiOffers().filter((o) => o.rate != null);
  const by = new Map();
  for (const x of left) {
    const best = defi.filter((o) => fits(o, x) && (o.availableUsd == null || o.availableUsd >= Math.max(50_000, x.value || 0)))
      .sort((a, b) => a.rate - b.rate)[0];
    if (!best) continue;
    if (!by.has(best.id)) by.set(best.id, { o: best, assets: [] });
    by.get(best.id).assets.push(x);
  }
  lines.push(...by.values());
  const covered = new Set(lines.flatMap((l) => l.assets));
  return { lines, uncovered: hs.filter((x) => !covered.has(x)) };
}

const estimate = (o, assets) => (o.source === "lombard" ? null
  : assets.reduce((s, x) => s + (x.value || 0) * ((o.per[x.symbol]?.max_ltv) || 0), 0));

function coverSection(hs) {
  if (!B.defiRows && !B.lombard.length) return null;
  const { lines, uncovered } = coverPlan(hs);
  if (!lines.length) return null;
  const sel = new Set(lines.map((l) => l.o.id));
  const rows = lines.map((l) => {
    const live = liveness(l.o);
    const box = h("input", { type: "checkbox", checked: true, "aria-label": `Include ${l.o.lender}` });
    box.addEventListener("change", () => { if (box.checked) sel.add(l.o.id); else sel.delete(l.o.id); });
    const est = estimate(l.o, l.assets);
    return h("div", { class: "cv-row" }, box,
      h("div", { class: "who" }, sourceMark(l.o.source, 26), h("div", null, h("div", null, l.o.lender), h("div", { class: "sub" }, h("span", { class: "asset" }, chainMark(l.o.chainKey, 12), l.o.chain)))),
      h("div", { class: "cv-assets" }, l.assets.map((x) => h("span", { class: "tag" }, x.label))),
      h("div", { class: "r num" }, l.o.rate != null ? pct(l.o.rate, 2) : "—", h("div", { class: "sub" }, l.o.fixed ? `fixed, ${l.o.term} days` : "variable")),
      h("div", { class: "r num" }, est != null ? `up to ${compact(est)}` : "Lombard prices it", h("div", { class: "sub" }, live.ok ? "" : "opens at main-network launch")),
      h("button", { class: "iconbtn", "aria-label": "Open offer", onclick: () => offerDrawer(l.o, { preselect: l.assets }) }, icon("arrow", 14)));
  });
  const accept = button("Accept selected", "primary", async () => {
    const queue = lines.filter((l) => sel.has(l.o.id));
    if (!queue.length) throw new Error("Select at least one offer");
    const next = () => { const l = queue.shift(); if (l) offerDrawer(l.o, { preselect: l.assets, onClose: next, step: `${lines.length - queue.length} of ${lines.length}` }); };
    next();
  });
  return h("section", { class: "mk-section" },
    h("div", { class: "mk-sechead" }, h("div", null, h("h2", null, B.plan && !W.evm && !W.sol ? "Offers that cover your plan" : "Offers that cover your vault"),
      h("p", { class: "muted small" }, "No single lender takes everything, so here is a set that does: Lombard's best fit first (one Lombard loan per network), then the cheapest Aave or Morpho offer for each asset left. Untick any you don't want; each one opens for you to check and sign.")),
      accept),
    h("div", { class: "mk-cover" }, rows,
      uncovered.length ? h("div", { class: "cv-none small muted" }, `No offer takes ${uncovered.map((x) => x.label).join(", ")} yet.`) : null));
}

// ---------------------------------------------------------------- the offer list

function offersSection(hs) {
  let list = allOffers();
  const assetsHere = [...new Set(list.flatMap((o) => o.accepts))].filter((s) => UNIVERSE.includes(s) || Object.values(B.assets).flat().some((a) => norm(a.symbol) === s));
  if (B.asset !== "all") list = list.filter((o) => o.accepts.includes(B.asset));
  if (B.source !== "all") list = list.filter((o) => o.source === B.source);
  const f = new Map(list.map((o) => [o.id, fitOf(o, hs)]));
  const byRate = (a, b) => (a.rate ?? 9) - (b.rate ?? 9);
  list.sort(B.sort === "rate" ? byRate : B.sort === "available" ? (a, b) => (b.availableUsd ?? -1) - (a.availableUsd ?? -1)
    : (a, b) => (f.get(b.id).value - f.get(a.id).value) || (b.source === "lombard") - (a.source === "lombard") || byRate(a, b));
  const total = list.length;
  list = list.slice(0, B.shown);
  const assetSel = h("select", { "aria-label": "Accepts", onchange: (e) => { B.asset = e.target.value; B.shown = 20; redraw(); } },
    h("option", { value: "all" }, "Any asset"), assetsHere.sort().map((s) => h("option", { value: s, selected: B.asset === s }, s)));
  const src = segmented([{ value: "all", label: "All" }, { value: "lombard", label: h("span", { class: "asset" }, lombardMark(14), "Lombard") },
    { value: "aave", label: h("span", { class: "asset" }, sourceMark("aave", 14), "Aave") }, { value: "morpho", label: h("span", { class: "asset" }, sourceMark("morpho", 14), "Morpho") }],
  B.source, (v) => { B.source = v; B.shown = 20; redraw(); });
  const sortSel = h("select", { "aria-label": "Sort", onchange: (e) => { B.sort = e.target.value; redraw(); } },
    [["fit", hs.length ? "Best fit for your vault" : "Lombard first"], ["rate", "Lowest rate"], ["available", "Most available"]]
      .map(([v, l]) => h("option", { value: v, selected: B.sort === v }, l)));
  const table = list.length ? labelled(h("table", { class: "table mk-table mk-offers" },
    h("thead", null, h("tr", null, ...["Lender", "Accepts", "Rate", "Term", "Available", hs.length ? "Fits" : "Lombard's view", ""].map((t, i) => h("th", { class: i >= 2 && i <= 4 ? "r" : "" }, t)))),
    h("tbody", null, list.map((o) => offerRow(o, f.get(o.id), hs)))))
    : h("div", { class: "mk-empty" }, B.loading || !B.defiRows ? "Loading offers…" : "No offers match. Try another asset or source.");
  return h("section", { class: "mk-section" },
    h("div", { class: "mk-sechead" }, h("div", null, h("h2", null, "Offers"),
      h("p", { class: "muted small" }, `${total} offer${total === 1 ? "" : "s"}. Lombard's lenders lend at a fixed rate for a fixed term with Lombard's limits and monitoring; Aave and Morpho lend at a variable rate with their own liquidation level, and Lombard shows its own view beside theirs.`)),
      h("div", { class: "mk-filters" }, h("div", { class: "input sm" }, assetSel), src, h("div", { class: "input sm" }, sortSel))),
    table,
    total > list.length ? h("div", { class: "mk-more-row" }, h("button", { class: "btn", onclick: () => { B.shown += 20; redraw(); } }, `Show more (${total - list.length})`)) : null,
    B.defiError ? h("div", { class: "muted small mt8" }, `Aave and Morpho couldn't be read just now: ${B.defiError}`) : null);
}

function acceptsCell(o, hs) {
  const mine = new Set(hs.map((x) => x.symbol));
  const shown = [...o.accepts].sort((a, b) => mine.has(b) - mine.has(a)).slice(0, 5);
  return h("div", { class: "acc" }, shown.map((s) => h("span", { class: `tag ${mine.has(s) ? "mine" : ""}` }, s)),
    o.accepts.length > 5 ? h("span", { class: "sub" }, `+${o.accepts.length - 5}`) : null);
}

function offerRow(o, f, hs) {
  const lv = o.source !== "lombard" ? Object.values(o.per).map((r) => r.lombard_view).find((v) => v && v.max_ltv != null) : null;
  return h("tr", { class: "click", onclick: () => offerDrawer(o) },
    h("td", null, h("div", { class: "who" }, sourceMark(o.source, 28),
      h("div", null, h("div", null, o.lender, o.verified ? h("span", { class: "verified", title: `Verified by Lombard on ${o.verified}` }, icon("check", 12)) : null),
        h("div", { class: "sub" }, h("span", { class: "asset" }, chainMark(o.chainKey, 12), o.chain, o.test ? h("span", { class: "testtag" }, "test") : null))))),
    h("td", null, acceptsCell(o, hs)),
    h("td", { class: "r num strong" }, o.rate != null ? pct(o.rate, 2) : "—", h("div", { class: "sub" }, o.fixed ? "fixed" : "variable")),
    h("td", { class: "r num" }, o.term ? `${o.term} days` : "Open-ended"),
    h("td", { class: "r num" }, o.source === "lombard" ? `${amt(o.available, 0)} ${o.currency}` : o.availableUsd != null ? compact(o.availableUsd) : "—"),
    h("td", null, hs.length ? (f.n ? h("span", { class: `fit ${f.n === f.of ? "all" : ""}` }, f.n === f.of ? "Your whole vault" : `${f.n} of ${f.of} assets`, h("div", { class: "sub" }, `${pct(f.share, 0)} of its value`))
      : f.elsewhere.length ? h("span", { class: "small" }, `Takes your ${f.elsewhere.map((x) => x.label).join(", ")}`, h("div", { class: "sub" }, `on ${o.chain}: move it there to use it`))
        : h("span", { class: "muted small" }, "None of yours"))
      : o.source === "lombard" ? h("span", { class: "small" }, o.automatic ? "Pays at once" : "Lender approves")
        : lv ? h("span", { class: "small" }, `Lombard: up to ${pct(lv.max_ltv, 0)}`, h("div", { class: "sub" }, `theirs ${pct(Object.values(o.per)[0]?.max_ltv, 0)}`)) : h("span", { class: "sub" }, "Not covered by Lombard")),
    h("td", { class: "r" }, h("span", { class: "rowgo" }, icon("arrow", 14))));
}

// ---------------------------------------------------------------- one offer (side panel)

function offerDrawer(o, { preselect = null, onClose = null, step = null } = {}) {
  const hs = holdings();
  const live = liveness(o);
  const key = (x) => `${x.net?.key || x.family}:${x.symbol}`;
  const chosen = new Set((preselect || hs.filter((x) => fits(o, x))).map(key));
  const est = h("div");
  const paintEst = () => {
    const pick = hs.filter((x) => chosen.has(key(x)));
    const value = pick.reduce((s, x) => s + (x.value || 0), 0);
    const theirs = estimate(o, pick);
    const lv = o.source === "lombard" ? null : pick.map((x) => o.per[x.symbol]?.lombard_view).filter((v) => v && v.max_ltv != null);
    const lombardMax = lv && lv.length === pick.length && pick.length ? pick.reduce((s, x) => s + (x.value || 0) * o.per[x.symbol].lombard_view.max_ltv, 0) : null;
    est.replaceChildren(h("dl", { class: "mk-est" },
      h("dt", null, "Collateral selected"), h("dd", null, value ? usd(value) : "—"),
      theirs != null ? [h("dt", null, `${o.protocol} would lend up to`), h("dd", null, usd(theirs))] : null,
      lombardMax != null ? [h("dt", null, "Lombard would lend up to"), h("dd", null, usd(lombardMax))] : null,
      o.source === "lombard" ? [h("dt", null, "Lombard's limit"), h("dd", null, "priced when you check the terms")] : null));
  };
  const toggles = hs.length ? h("div", { class: "mk-toggles" }, hs.map((x) => {
    const ok = fits(o, x);
    const why = ok ? "" : !o.accepts.includes(x.symbol) ? "Not accepted by this offer"
      : x.family === o.family ? `In your vault on ${x.net.label}; this offer lends on ${o.chain}. Your vault has the same address there: move the asset across to use it.`
        : `In your vault on ${x.net?.label || ""}; this offer lends on ${o.chain}.`;
    const box = h("input", { type: "checkbox", checked: ok && chosen.has(key(x)), disabled: !ok });
    box.addEventListener("change", () => { if (box.checked) chosen.add(key(x)); else chosen.delete(key(x)); paintEst(); });
    return h("label", { class: `tg ${ok ? "" : "off"}` }, box, h("span", { class: "asset" }, tokenMark(x.label, x.family === "evm" ? x.chainId : null, x.token, 18), x.label),
      h("span", { class: "num" }, x.value ? usd(x.value) : ""), why ? h("span", { class: "why" }, why) : null);
  })) : h("div", { class: "muted small" }, "Connect a wallet, explore the demo vault or plan a vault to choose what goes in.");
  paintEst();
  const facts = h("div", { class: "facts" },
    h("div", null, h("span", null, "Rate"), h("strong", null, o.rate != null ? `${pct(o.rate, 2)} a year, ${o.fixed ? "fixed" : "variable"}` : "—")),
    h("div", null, h("span", null, "Term"), h("strong", null, o.term ? `${o.term} days` : "Open-ended")),
    h("div", null, h("span", null, "Available"), h("strong", null, o.source === "lombard" ? `${amt(o.available, 0)} ${o.currency}` : o.availableUsd != null ? usd(o.availableUsd) : "Not reported")),
    h("div", null, h("span", null, o.source === "lombard" ? "Funding" : "If the loan goes bad"), h("strong", null, o.source === "lombard" ? (o.automatic ? "Pays at once" : "Lender approves")
      : `${o.protocol} liquidates at its own level`)));
  const accepts = h("div", { class: "acc wrap" }, o.accepts.map((s) => {
    const r = o.per?.[s];
    return h("span", { class: "tag" }, s, r?.max_ltv != null ? h("span", { class: "sub" }, ` ${pct(r.max_ltv, 0)}`) : null);
  }));
  const act = h("div");
  const d = drawer(h("div", { class: "mk-drawer" },
    step ? h("div", { class: "sub" }, `Offer ${step}`) : null,
    h("div", { class: "dhead" }, h("div", { class: "who big" }, sourceMark(o.source, 36),
      h("div", null, h("h3", null, o.lender), h("div", { class: "sub" }, h("span", { class: "asset" }, chainMark(o.chainKey, 13), o.chain, o.test ? " (test tokens)" : ""))))),
    facts,
    h("div", { class: "mk-label" }, `Accepts${o.source !== "lombard" ? ` (${o.protocol}'s borrowing limit)` : ""}`), accepts,
    h("div", { class: "mk-label mt16" }, "Use from your vault"), toggles, est,
    live.ok ? null : h("div", { class: "mk-block mt8" }, live.why),
    act), onClose);
  act.append(o.source === "lombard" ? lombardAction(o, hs, chosen, d) : defiAction(o, hs, chosen, live, d));
}

function lombardAction(o, hs, chosen, d) {
  const isMine = (o.family === "evm" ? W.evm : W.sol) && !W.demo;
  const v = B.vaults[o.net.key];
  const blocked = W.demo ? "This is the demo vault. Connect your own wallet to borrow."
    : !isMine ? `Connect your ${o.family === "evm" ? "EVM" : "Solana"} wallet to borrow from this offer.`
      : o.family === "evm" && !v?.exists ? `Create your vault on ${o.chain} first (Your vault, Create).`
        : !hs.some((x) => x.net === o.net && !x.plan) ? `Add assets to your vault on ${o.chain} first.` : v?.loan ? "Your vault already has a loan on this network." : "";
  const input = h("input", { type: "number", min: 0, step: "any", placeholder: "0", inputmode: "decimal" });
  const to = h("input", { type: "text", placeholder: W.evm || "", spellcheck: false });
  const result = h("div");
  const check = button(o.automatic ? "Check Lombard's terms" : "Check terms and send a request", "primary", async () => {
    readOnly();
    const a = Number(input.value);
    if (!(a > 0)) throw new Error("Enter how much you want to borrow");
    const pick = hs.filter((x) => chosen.has(`${x.net?.key || x.family}:${x.symbol}`) && x.net === o.net);
    if (!pick.length) throw new Error("Choose at least one asset");
    result.replaceChildren(h("div", { class: "mk-pending" }, "Lombard is pricing what you chose…"));
    let r;
    if (o.family === "evm") {
      const q = await api("POST", `/terms/${o.net.key}`, { borrower: W.evm, offer_id: o.raw.offer_id, assets: pick.map((x) => x.token), amount: String(Math.round(a * 1e6)) });
      r = await poll(`${q.poll}?receiver=${encodeURIComponent(to.value.trim() || W.evm)}`);
    } else {
      const q = await api("POST", `/terms/${SOL.key}`, { borrower: W.sol, offer: o.raw.offer, assets: pick.map((x) => x.mint), amount: String(Math.round(a * 1e6)) });
      r = await poll(q.poll);
    }
    if (r.status !== "succeeded") throw new Error(r.error || "Lombard did not finish pricing. Try again.");
    const res = r.result || {};
    const lv = res.levels || {};
    const signed = res.outcome === "SIGNED";
    const tx = o.family === "evm" ? r.borrow_tx : r.transaction;
    const value = pick.reduce((s, x) => s + (x.value || 0), 0);
    const go = signed && tx ? button(o.automatic ? `Borrow ${amt(a)} ${o.currency}` : `Send request for ${amt(a)} ${o.currency}`, "primary", async () => {
      if (o.family === "evm") await send(tx, o.net); else await solSend(tx, "Borrow");
      d.close(); await load(redraw);
    }) : null;
    result.replaceChildren(h("div", { class: `mk-terms ${signed ? "ok" : "no"}` },
      h("div", { class: "row between" }, h("strong", null, signed ? "Lombard approves" : "Lombard can't approve this amount"), chip(signed ? "ok" : "notice", signed ? "Signed" : "Not signed")),
      h("dl", null,
        h("dt", null, "Collateral value"), h("dd", null, usd(res.collateral_value)),
        h("dt", null, "Lombard will lend up to"), h("dd", null, `${usd(res.approved_amount)} (${bps(res.max_ltv_bps || 0)})`),
        lv.call_bps ? [h("dt", null, "Margin call at"), h("dd", null, bps(lv.call_bps)), h("dt", null, "Sale at"), h("dd", null, `${bps(lv.liquidation_bps)}, back to ${bps(lv.target_bps)}`)] : null,
        signed ? [h("dt", null, "Interest over the term"), h("dd", null, `about ${amt(a * o.rate * (o.term / 365))} ${o.currency}`)] : null),
      lv.call_bps && value ? meter(Math.round((a / value) * 10_000), lv, { preview: true }) : null,
      res.reason ? h("p", { class: "small" }, res.reason) : null, go));
  }, { disabled: !!blocked });
  return h("div", null,
    blocked ? h("div", { class: "mk-block mt8" }, blocked,
      !isMine && !W.demo ? h("div", { class: "mt8" }, button(`Connect ${o.family === "evm" ? "EVM" : "Solana"} wallet`, "", async () => {
        d.close(); await (o.family === "evm" ? connectEvm : connectSol)(() => load(redraw));
      })) : null) : null,
    h("label", { class: "mk-label" }, "Amount"), h("div", { class: "input big" }, input, h("span", { class: "unit" }, o.currency)),
    o.family === "evm" ? h("details", { class: "mk-more" }, h("summary", null, "Send the money to another address"), h("div", { class: "input" }, to),
      h("div", { class: "hint" }, "Leave empty to receive it in the wallet you connected.")) : null,
    h("div", { class: "mt16" }, check), result,
    h("p", { class: "mk-note" }, "Lombard prices only the assets you chose and signs the terms; the market contract checks them. Nothing moves until your wallet signs."));
}

function defiAction(o, hs, chosen, live, d) {
  const label = `Borrow on ${o.protocol}`;
  if (!live.ok) {
    return h("div", null, h("div", { class: "mt16" }, h("button", { class: "btn primary", disabled: true }, h("span", null, label))),
      h("p", { class: "mk-note" }, `When it opens: your vault puts the chosen assets into ${o.protocol} and borrows to your wallet in one signature per step. Lombard watches the position with its own levels beside ${o.protocol}'s, and can move it to a Lombard loan in one transaction.`));
  }
  // Test network: the vault borrows on Aave or Morpho directly.
  const r = o.rows[0];
  const net = netByChain(o.chainId);
  const held = (B.vaults[net.key]?.holdings || []).find((x) => x.token.toLowerCase() === String(r.collateral_address).toLowerCase());
  const coll = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const borrowAmt = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const raw = (q, dec) => (BigInt(Math.round(q * 1e6)) * 10n ** BigInt(Math.max(0, dec - 6)) / 10n ** BigInt(Math.max(0, 6 - dec))).toString();
  const call = async (action, params) => { readOnly(); const x = await api("POST", `/vaults/${net.key}/${W.evm}/defi`, { action, params }); for (const tx of x.transactions) await send(tx, net); };
  const base = r.morpho ? { morpho: r.morpho, params: r.params } : { pool: r.pool };
  return h("div", null,
    h("label", { class: "mk-label" }, `Put in (${r.collateral})`), h("div", { class: "input big" }, coll, h("span", { class: "unit" }, r.collateral)),
    h("label", { class: "mk-label" }, `Borrow (${r.loan})`), h("div", { class: "input big" }, borrowAmt, h("span", { class: "unit" }, r.loan)),
    h("div", { class: "mt16" }, button(label, "primary", async () => {
      const c = Number(coll.value), b = Number(borrowAmt.value);
      if (!held) throw new Error(`Your vault holds no ${r.collateral}`);
      if (c > 0) await call(r.morpho ? "morpho_supply" : "aave_supply", r.morpho ? { ...base, assets: raw(c, held.decimals) } : { ...base, asset: r.collateral_address, amount: raw(c, held.decimals) });
      if (b > 0) await call(r.morpho ? "morpho_borrow" : "aave_borrow", r.morpho ? { ...base, assets: raw(b, 6), receiver: W.evm } : { ...base, asset: r.loan_address, amount: raw(b, 6), receiver: W.evm });
      d.close(); await load(redraw);
    })),
    h("p", { class: "mk-note" }, `Your vault borrows on ${o.protocol} from what it holds. It only uses protocols on Lombard's list, never collateral pledged to a Lombard loan, and only pays out to your wallet or an address you saved.`));
}

// ---------------------------------------------------------------- add assets, take back, repay

function depositDrawer() {
  let net = W.evm ? EVM_NETS[0] : SOL;
  const body = h("div");
  const paint = () => {
    const v = B.vaults[net.key];
    const evm = net !== SOL;
    const who = evm ? W.evm : W.sol;
    if (!who) {
      body.replaceChildren(h("div", { class: "mk-block" }, `Connect your ${evm ? "EVM" : "Solana"} wallet to see this address.`));
      return;
    }
    const fromWallet = h("div", null, h("div", { class: "muted small" }, "Looking at your wallet…"));
    body.replaceChildren(h("div", null,
      h("h4", { class: "mk-h4" }, "Move from your connected wallet"),
      h("p", { class: "small muted" }, `Assets Lombard lists on ${net.label} that your wallet ${short(who)} holds. One signature each.`),
      fromWallet,
      h("h4", { class: "mk-h4", style: "margin-top:26px" }, "Send from another wallet or an exchange"),
      addressBlock(evm ? "Your vault's EVM address" : "Your vault's Solana address", v?.vault || "…",
        evm ? `The same address on every EVM network Lombard runs on. Send on ${net.label} to use it there; tokens sent on a network Lombard isn't on won't count.${net.native_counts ? ` ${net.gas} sent as ${net.gas} counts too.` : ""}`
          : `Send on ${SOL.label} only. Wallets create the vault's token accounts as they send.`),
      evm && v && !v.exists ? h("div", { class: "mk-block mt8" }, `You can send to this address before the vault exists on ${net.label}. Create it there to borrow.`,
        h("div", { class: "mt8" }, button(`Create vault on ${net.label}`, "primary", async () => { await send(v.create_tx, net); await load(redraw); paint(); }))) : null,
      h("div", { class: "small muted mt16" }, "Listed here: ", (B.assets[net.key] || []).map((a) => a.symbol).join(", "), ".")));
    api("GET", `/wallet/${net.key}/${who}`).then((r) => {
      const rows = (r.holdings || []).map((x) => {
        const q = h("input", { type: "number", min: 0, step: "any", value: x.amount, "aria-label": `${x.symbol} amount` });
        return h("div", { class: "mv-row" }, h("span", { class: "asset" }, tokenMark(x.symbol, evm ? net.chainIdNum : null, x.token, 18), x.symbol),
          h("span", { class: "sub num" }, `${amt(x.amount, 6)} in wallet`), h("div", { class: "input sm" }, q),
          button("Move", "", async () => {
            const n = Number(q.value);
            if (!(n > 0) || n > x.amount) throw new Error(`Enter up to ${amt(x.amount, 6)}`);
            const rawAmt = (BigInt(Math.round(n * 1e6)) * 10n ** BigInt(Math.max(0, x.decimals - 6)) / 10n ** BigInt(Math.max(0, 6 - x.decimals))).toString();
            const m = await api("POST", `/move/${net.key}`, { owner: who, asset: x.token || x.mint, amount_raw: rawAmt });
            if (evm) await send(m.transaction, net); else await solSend(m.transaction, `Move ${x.symbol}`);
            await load(redraw); paint();
          }));
      });
      fromWallet.replaceChildren(rows.length ? h("div", { class: "mv-list" }, rows)
        : h("div", { class: "muted small" }, `Your wallet holds none of the assets Lombard lists on ${net.label}.`));
    }).catch((e) => fromWallet.replaceChildren(h("div", { class: "muted small" }, e.message)));
  };
  const pick = h("select", { "aria-label": "Network", onchange: (e) => { net = [...EVM_NETS, SOL].find((n) => n.key === e.target.value); paint(); } },
    [...EVM_NETS, SOL].map((n) => h("option", { value: n.key, selected: n === net }, n.label)));
  drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Add assets to your vault"),
    h("div", { class: "sub" }, "They stay yours. Lombard's keys can't move them, except to sell past a loan's sale level.")),
    h("label", { class: "mk-label" }, "Network"), h("div", { class: "input" }, pick), h("div", { class: "mt16" }, body)));
  paint();
}

// ---------------------------------------------------------------- vault v2: other networks, cards

// While a card is on, anything leaving the vault waits the card's hold: the first transaction starts
// the hold, the rest run once it has passed.
async function runHeld(r, net, out, after) {
  await sendAll(r.transactions, net);
  if (!r.after_hold) return after ? after() : null;
  const mins = Math.ceil((r.hold_seconds || 0) / 60);
  out.replaceChildren(h("div", { class: "mk-block" }, `Your card is on, so this waits ${mins} minute${mins === 1 ? "" : "s"}. Come back then to finish.`,
    h("div", { class: "mt8" }, button("Finish", "primary", async () => { await sendAll(r.after_hold, net); if (after) await after(); }))));
  return null;
}

function sendNetworkDrawer() {
  const srcs = EVM_NETS.filter((n) => n.cctp && B.vaults[n.key]?.exists);
  let src = srcs[0];
  const dstSel = h("select", { "aria-label": "To network" });
  const paintDst = () => dstSel.replaceChildren(...EVM_NETS.filter((n) => n.cctp && n.vault_v2 && n !== src).map((n) => h("option", { value: n.key }, n.label)));
  const srcSel = h("select", { "aria-label": "From network", onchange: (e) => { src = netByKey(e.target.value); paintDst(); } },
    srcs.map((n) => h("option", { value: n.key }, n.label)));
  paintDst();
  const qty = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const fast = h("input", { type: "checkbox" });
  const out = h("div");
  drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Send to another network"),
    h("div", { class: "sub" }, "USDC moves with Circle's CCTP to your vault's own address on the other network: the same address, still only yours.")),
    h("label", { class: "mk-label" }, "From"), h("div", { class: "input" }, srcSel),
    h("label", { class: "mk-label" }, "To"), h("div", { class: "input" }, dstSel),
    h("label", { class: "mk-label" }, "USDC"), h("div", { class: "input big" }, qty),
    h("label", { class: "row", style: "gap:8px;margin-top:12px" }, fast, h("span", { class: "small" }, "Fast (Circle charges a small fee; standard waits for finality and is free)")),
    h("div", { class: "mt16" }, button("Send", "primary", async () => {
      readOnly();
      const q = Number(qty.value);
      if (!(q > 0)) throw new Error("Enter an amount");
      const to = netByKey(dstSel.value);
      const r = await api("POST", `/vaults/${src.key}/${W.evm}/send`, { to_network: to.key, amount_raw: String(Math.round(q * 1e6)), fast: fast.checked });
      const finish = async () => {
        out.replaceChildren(h("div", { class: "mk-pending" }, "Sent. Circle attests the burn, then the USDC is minted to your vault on ", to.label, "."));
      };
      await runHeld(r, src, out, finish);
    })), out));
}

function cardDrawer() {
  const nets = EVM_NETS.filter((n) => n.card && B.vaults[n.key]?.exists);
  let net = nets[0];
  const body = h("div");
  const paint = () => {
    const v = B.vaults[net.key];
    const c = v?.card || { on: false };
    const limit = h("input", { type: "number", min: 0, step: "any", value: 500 });
    const out = h("div");
    body.replaceChildren(
      h("p", { class: "small muted" }, c.on ? `On. Anything leaving the vault waits ${Math.ceil((c.hold_seconds || 0) / 60)} minutes, so a card payment that was approved can't be emptied out from under it.`
        : "A card spends from your vault: Tiva's card program may take up to the daily limit you set, never pledged collateral, and only for card payments."),
      c.on ? h("div", { class: "mk-block" }, Object.entries(c.available || {}).map(([s, a]) => h("div", null, `${s}: ${amt(Number(a.available_raw) / 1e6, 2)} left today`))) : null,
      h("label", { class: "mk-label" }, "Daily limit (test dollars)"), h("div", { class: "input big" }, limit),
      h("div", { class: "mk-actions mt16" },
        button(c.on ? "Change the limit" : "Turn the card on", "primary", async () => {
          readOnly();
          const raw = String(Math.round(Math.max(0, Number(limit.value) || 0) * 1e6));
          const r = c.on ? await api("POST", `/vaults/${net.key}/${W.evm}/action`, { action: "card_allowance", params: { token: v.loan_token, per_period_raw: raw } })
            : await api("POST", `/vaults/${net.key}/${W.evm}/action`, { action: "card_on", params: { period: 86400, hold: 600, allowances: [{ token: v.loan_token, per_period_raw: raw }] } });
          await runHeld(r, net, out, async () => { await load(redraw); paint(); });
        }),
        c.on ? button("Turn the card off", "", async () => {
          readOnly();
          const r = await api("POST", `/vaults/${net.key}/${W.evm}/action`, { action: "card_off" });
          await runHeld(r, net, out, async () => { await load(redraw); paint(); });
        }) : null),
      out);
  };
  const pick = h("select", { "aria-label": "Network", onchange: (e) => { net = netByKey(e.target.value); paint(); } },
    nets.map((n) => h("option", { value: n.key }, n.label)));
  drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Card"),
    h("div", { class: "sub" }, "Your vault, spent by card. You set the limit; you can turn it off.")),
    h("label", { class: "mk-label" }, "Network"), h("div", { class: "input" }, pick), h("div", { class: "mt16" }, body)));
  paint();
}

function takeBackDrawer() {
  const hs = holdings().filter((x) => !x.plan);
  const sel = h("select", null, hs.map((x, i) => h("option", { value: String(i) }, `${x.label} on ${x.net.label} (${amt(x.amount, 6)})`)));
  const qty = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const to = h("input", { type: "text", placeholder: W.evm || W.sol || "", spellcheck: false });
  const out = h("div");
  const d = drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Take back")),
    h("p", { class: "small muted" }, "With a loan open, Lombard checks what would remain still covers it, and signs the withdrawal if it does."),
    h("label", { class: "mk-label" }, "Asset"), h("div", { class: "input" }, sel),
    h("label", { class: "mk-label" }, "Amount"), h("div", { class: "input big" }, qty),
    h("details", { class: "mk-more" }, h("summary", null, "Send to a saved address"), h("div", { class: "input" }, to),
      h("div", { class: "hint" }, "EVM: only addresses you saved on the vault. Leave empty for your wallet.")),
    h("div", { class: "mt16" }, button("Check with Lombard", "primary", async () => {
      readOnly();
      const x = hs[Number(sel.value)];
      const q = Number(qty.value);
      if (!x || !(q > 0) || q > x.amount) throw new Error(`Enter up to ${amt(x?.amount, 6)}`);
      out.replaceChildren(h("div", { class: "mk-pending" }, "Lombard is checking what would remain…"));
      let r;
      if (x.family === "evm") {
        const l = B.vaults[x.net.key]?.loan;
        if (!l) throw new Error("No loan is open: move it out from your vault's page in your wallet, or repay first.");
        const rawAmt = BigInt(Math.round(q * 1e6)) * 10n ** BigInt(Math.max(0, x.decimals - 6));
        const job = await api("POST", `/withdrawals/${x.net.key}`, { loan_id: l.loan_id, asset: x.token, amount: rawAmt.toString() });
        r = await poll(`${job.poll}?to=${encodeURIComponent(to.value.trim() || W.evm)}`);
      } else {
        const job = await api("POST", `/withdrawals/${SOL.key}`, { owner: W.sol, asset: x.mint, amount: String(Math.round(q * 10 ** x.decimals)) });
        r = await poll(job.poll);
      }
      const res = r.result || {};
      const ok = res.outcome === "SIGNED";
      const tx = x.family === "evm" ? r.withdraw_tx : r.transaction;
      out.replaceChildren(h("div", { class: `mk-terms ${ok ? "ok" : "no"}` },
        h("strong", null, ok ? `Approved: loan-to-value after ${pct(res.ltv_after || 0, 1)}` : "Not approved"),
        h("p", { class: "small" }, ok ? `Lombard's limit is ${bps(res.max_ltv_bps || 0)}.` : (res.reason || r.error || "")),
        ok && tx ? button(`Take back ${amt(q, 6)} ${x.label}`, "primary", async () => {
          if (x.family === "evm") await send(tx, x.net); else await solSend(tx, "Take back");
          d.close(); await load(redraw);
        }) : null));
    })), out));
}

function repayDrawer(net, l) {
  const input = h("input", { type: "number", min: 0, step: "any", value: Math.ceil(l.debt * 100) / 100 });
  const d = drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Repay")),
    h("div", { class: "facts" }, h("div", null, h("span", null, "You owe"), h("strong", null, usd(l.debt))),
      h("div", null, h("span", null, "Loan-to-value"), h("strong", null, bps(l.ltv_bps ?? 0)))),
    h("label", { class: "mk-label" }, "Amount"), h("div", { class: "input big" }, input, h("span", { class: "unit" }, "tUSD")),
    h("div", { class: "hint" }, "Repaying in full closes the loan and frees everything pledged to it."),
    h("div", { class: "mt16" }, button("Repay", "primary", async () => {
      readOnly();
      const a = Number(input.value);
      if (!(a > 0)) throw new Error("Enter an amount");
      if (net !== SOL) {
        const r = await api("POST", `/repay/${net.key}`, { loan_id: l.loan_id, amount: a });
        for (const tx of r.transactions) await send(tx, net);
      } else {
        const r = await api("POST", `/solana/repay/${SOL.key}`, { owner: W.sol, amount: a });
        await solSend(r.transaction, "Repay");
      }
      d.close(); await load(redraw);
    }))));
}

export { guard };
