// Lombard Markets, lenders (rebuilt 13 Dec 2026): how lending works, what borrowers pay elsewhere,
// every open offer on Lombard, and, with a wallet (or Lombard's demo desk, read-only), your offers,
// the requests waiting on you, your loans, your liquidity vault and your screening choice. Every
// action is a ready-made transaction your wallet signs (/markets/v1/tx).
import { h, icon, pct, chip, toast, segmented, drawer } from "../ui.js";
import {
  W, EVM, EVM_NETS, SOL, DOLLARS, UNIVERSE, api, sendAll, solSend, button, short, usd, compact, bps, amt, norm, chainMark, sourceMark, lombardMark,
  connectEvm, connectSol, startDemo, labelled, readOnly, eth,
} from "./core.js";

const L = { view: null, solOffers: [], allEvm: [], allSol: [], assets: [], defi: null, screen: {}, tab: "offers", loading: true, net: null };
const NET = () => L.net || EVM_NETS[0];
let redraw = () => {};
const when = (t) => (t ? new Date(t * 1000).toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "—");

export async function load(r) {
  redraw = r;
  L.loading = true; redraw();
  const n = NET();
  const [oe, os, as, lv] = await Promise.all([
    Promise.all(EVM_NETS.map((x) => api("GET", `/offers/${x.key}`).then((y) => y.offers.map((o) => ({ ...o, _net: x }))).catch(() => []))).then((xs) => xs.flat()),
    api("GET", `/offers/${SOL.key}`).then((x) => x.offers).catch(() => []),
    api("GET", `/assets/${n.key}`).then((x) => x.assets).catch(() => []),
    W.evm ? api("GET", `/lenders/${n.key}/${W.evm}`).catch((e) => { toast(e.message, "sale"); return null; }) : null]);
  L.allEvm = oe; L.allSol = os; L.assets = as; L.view = lv;
  L.solOffers = W.sol ? os.filter((o) => o.lender === W.sol) : [];
  if (lv) {
    const who = [lv.lender, lv.liquidity_vault?.exists ? lv.liquidity_vault.vault : null].filter(Boolean);
    L.screen = Object.fromEntries(await Promise.all(who.map(async (a) => [a.toLowerCase(), await api("GET", `/lenders/${n.key}/${a}/settings`).catch(() => null)])));
  }
  L.loading = false; redraw();
  if (!L.defi) {
    L.defi = await api("GET", `/defi/markets?limit=500&collateral=${encodeURIComponent(UNIVERSE.join(","))}`).then((x) => x.markets || []).catch(() => []);
    redraw();
  }
}

async function act(action, params) {
  readOnly();
  const r = await api("POST", `/tx/${NET().key}`, { action, params });
  await sendAll(r.transactions, NET());
}

// ---------------------------------------------------------------- page

export function view() {
  const mine = !!(W.evm || W.sol);
  return h("div", null, hero(), mine ? desk() : start(), marketOffers());
}

// What dollar borrowers pay on Aave and Morpho against the same assets: a guide for pricing offers.
function elsewhere() {
  const rates = (L.defi || []).filter((r) => DOLLARS.has(String(r.loan).toUpperCase()) && r.borrow_apy != null && (r.available_usd == null || r.available_usd > 100_000))
    .map((r) => ({ p: r.protocol, a: r.borrow_apy, s: norm(r.collateral) }));
  const stocks = rates.filter((r) => !["BTC", "ETH", "SOL"].includes(r.s));
  const q = (xs, k) => { const v = xs.map((x) => x.a).sort((a, b) => a - b); return v.length ? v[Math.floor((v.length - 1) * k)] : null; };
  return { all: rates, stocks, lo: q(rates, 0.25), hi: q(rates, 0.75), med: q(rates, 0.5), stockMed: q(stocks, 0.5) };
}

function hero() {
  const offered = [...L.allEvm, ...L.allSol].reduce((s, o) => s + (o.available || 0), 0);
  const lenders = new Set([...L.allEvm, ...L.allSol].map((o) => o.lender)).size;
  const e = elsewhere();
  return h("div", { class: "mk-hero" },
    h("div", null, h("h1", null, "Lend against tokenized shares."),
      h("p", null, "Set your rate, term and the assets you'll take. Lombard prices every borrower's vault, sets a safe limit, watches each loan around the clock, and sells only what's needed if it must; the money comes straight back to you.")),
    h("div", { class: "mk-liq" },
      h("div", { class: "lq-label" }, "Offered by Lombard's lenders"),
      h("div", { class: "lq-fig num" }, `${amt(offered, 0)}`, h("span", { class: "u" }, " tUSD")),
      h("div", { class: "lq-rows" },
        h("div", { class: "lq-row" }, lombardMark(18), h("span", { class: "nm" }, `${lenders} lender${lenders === 1 ? "" : "s"}`), h("span", { class: "nt" }, "test networks"), h("span", { class: "v" }, "")),
        h("div", { class: "lq-row" }, h("span", { class: "pair" }, sourceMark("aave", 18), sourceMark("morpho", 18)), h("span", { class: "nm" }, "Borrowers pay elsewhere"),
          h("span", { class: "nt" }, "live"), h("span", { class: "v num" }, L.defi ? (e.lo != null ? `${pct(e.lo, 1)}–${pct(e.hi, 1)}` : "—") : "…"))),
      h("div", { class: "lq-note" }, L.defi ? `Middle half of the variable rates dollar borrowers pay on Aave and Morpho against the assets Lombard covers (${e.all.length} markets${e.stockMed != null ? `; against tokenized stocks, ${pct(e.stockMed, 1)} typical` : ""}).` : "Reading Aave and Morpho…")));
}

function start() {
  const step = (n, t, p) => h("li", null, h("span", { class: "n" }, String(n)), h("div", null, h("strong", null, t), h("p", { class: "muted small" }, p)));
  return h("section", { class: "mk-section" },
    h("div", { class: "mk-sechead" }, h("div", null, h("h2", null, "How lending works"))),
    h("div", { class: "mk-vault" }, h("div", { class: "mk-vgrid" },
      h("ol", { class: "mk-how" },
        step(1, "Connect your lending wallet", "Your offers and loans live on-chain under your wallet. Lombard never holds your keys."),
        step(2, "Post an offer", "Rate, term, the assets you'll take (or any Lombard lists). Fund it now so it lends at once, approve each loan yourself, or lend from a liquidity vault."),
        step(3, "Borrowers take it", "Lombard prices each borrower's vault and signs the limit, margin-call and sale levels; the market contract checks them."),
        step(4, "Lombard watches every loan", "Levels move with the market. Margin calls go out early; past the sale level Lombard sells only what's needed and the proceeds come to you.")),
      h("div", { class: "mk-vstart" },
        h("h3", null, "Start lending, or look around first."),
        h("p", { class: "muted small" }, "Connect the wallet you lend from. To see the screens first, open Lombard's own test desk, read-only."),
        h("div", { class: "mk-actions" },
          button("Connect EVM wallet", "primary", () => connectEvm(() => load(redraw))),
          button("Connect Solana wallet", "", () => connectSol(() => load(redraw))),
          button("See the demo lender", "", () => startDemo(() => load(redraw))))))));
}

// ---------------------------------------------------------------- your desk

function desk() {
  const v = L.view;
  const open = (v?.loans || []).filter((l) => l.open);
  const lent = open.reduce((a, l) => a + (l.debt || 0), 0);
  const ready = (v?.offers || []).filter((o) => o.open).reduce((a, o) => a + (o.available || 0), 0) + L.solOffers.reduce((a, o) => a + (o.available || 0), 0);
  const waiting = (v?.requests || []).filter((r) => r.live);
  const lv = v?.liquidity_vault?.exists ? v.liquidity_vault : null;
  const stat = (k, val, sub) => h("div", { class: "dk-stat" }, h("div", { class: "pos-label" }, k), h("div", { class: "pos-figure num" }, val), h("div", { class: "sub" }, sub));
  const netPick = h("div", { class: "input sm" }, h("select", { "aria-label": "Network", onchange: (e) => { L.net = EVM_NETS.find((x) => x.key === e.target.value); load(redraw); } },
    EVM_NETS.map((x) => h("option", { value: x.key, selected: x === NET() }, x.label))));
  const tabs = segmented([{ value: "offers", label: "Your offers" }, { value: "requests", label: `Requests${waiting.length ? ` (${waiting.length})` : ""}` },
    { value: "loans", label: "Loans" }, { value: "vault", label: "Liquidity vault" }, { value: "settings", label: "Screening" }], L.tab, (x) => { L.tab = x; redraw(); });
  const body = L.tab === "requests" ? requests() : L.tab === "loans" ? loans() : L.tab === "vault" ? liquidity() : L.tab === "settings" ? screening() : offers();
  return h("section", { class: "mk-section" },
    h("div", { class: "mk-sechead" }, h("div", null, h("h2", null, "Your lending desk"),
      h("p", { class: "muted small" }, W.demo ? "Lombard's own test desk, read-only." : [W.evm ? `EVM wallet ${short(W.evm)}` : null, W.sol ? `Solana wallet ${short(W.sol)}` : null].filter(Boolean).join(" · "))),
      button("New offer", "primary", () => offerForm())),
    h("div", { class: "dk-stats" },
      stat("Lent out", usd(lent), `${open.length} open loan${open.length === 1 ? "" : "s"}${open.some((l) => l.call_deadline) ? ", some on margin call" : ""}`),
      stat("Ready to lend", `${amt(ready, 0)} tUSD`, `${(v?.offers || []).filter((o) => o.open).length + L.solOffers.length} open offers`),
      stat("Waiting for you", String(waiting.length), waiting.length ? "requests to approve" : "no requests"),
      stat("Liquidity vault", lv ? usd((lv.idle || 0) + (lv.in_defi || 0)) : "—", lv ? `${usd(lv.in_defi || 0)} earning in DeFi` : "not created")),
    h("div", { class: "row mt16", style: "gap:10px;flex-wrap:wrap;align-items:center" }, EVM_NETS.length > 1 ? netPick : null, tabs), h("div", { class: "mt16" }, body));
}

const needEvm = (what) => h("div", { class: "mk-empty" }, `${what} need an EVM wallet. `,
  button("Connect EVM wallet", "", () => connectEvm(() => load(redraw))));

function offers() {
  const v = L.view;
  const lvVault = v?.liquidity_vault?.vault?.toLowerCase();
  const rows = [...(v?.offers || []).map((o) => ({ o, fam: "evm", fromVault: o.lender.toLowerCase() === lvVault })), ...L.solOffers.map((o) => ({ o, fam: "sol" }))];
  if (!rows.length) return h("div", { class: "mk-empty" }, "No offers yet. Post one with New offer: it shows up for every borrower straight away.");
  return labelled(h("table", { class: "table mk-table" },
    h("thead", null, h("tr", null, ...["Offer", "Accepts", "Rate", "Term", "Available", "Funding", ""].map((t, i) => h("th", { class: i >= 2 && i <= 4 ? "r" : "" }, t)))),
    h("tbody", null, rows.map(({ o, fam, fromVault }) => h("tr", { class: o.open ? "click" : "", onclick: o.open ? () => offerPanel(o, fam, fromVault) : null },
      h("td", null, h("div", { class: "who" }, chainMark(fam === "evm" ? NET().mark : "solana", 22),
        h("div", null, h("div", null, fam === "evm" ? `Offer ${o.offer_id}` : `Offer ${short(o.offer)}`), h("div", { class: "sub" }, fromVault ? "From your liquidity vault" : fam === "evm" ? NET().label : SOL.label)))),
      h("td", null, o.all_assets ? "Any listed asset" : (o.accepts || []).join(", ") || "Chosen assets"),
      h("td", { class: "r num strong" }, pct(o.rate_bps / 10_000, 2)),
      h("td", { class: "r num" }, `${o.term_days} days`),
      h("td", { class: "r num" }, `${amt(o.available, 0)} ${o.currency}`),
      h("td", null, chip(o.open ? (o.automatic ? "ok" : "notice") : "info", o.open ? (o.automatic ? "Lends at once" : "You approve") : "Closed")),
      h("td", { class: "r" }, o.open ? h("span", { class: "rowgo" }, icon("arrow", 14)) : null))))));
}

function offerPanel(o, fam, fromVault) {
  const amount = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const val = () => { const a = Number(amount.value); if (!(a > 0)) throw new Error("Enter an amount"); return a; };
  const done = async () => { d.close(); await load(redraw); };
  const solAct = async (action, params) => { readOnly(); const r = await api("POST", `/tx/${SOL.key}`, { action, params: { lender: W.sol, ...params } }); await solSend(r.transaction, "Offer"); };
  const d = drawer(h("div", { class: "mk-drawer" },
    h("div", { class: "dhead" }, h("h3", null, fam === "evm" ? `Offer ${o.offer_id}` : `Offer ${short(o.offer)}`),
      h("div", { class: "sub" }, fromVault ? "Funded from your liquidity vault" : `Funded from your wallet on ${fam === "evm" ? NET().label : SOL.label}`)),
    h("div", { class: "facts" },
      h("div", null, h("span", null, "Rate"), h("strong", null, pct(o.rate_bps / 10_000, 2))),
      h("div", null, h("span", null, "Term"), h("strong", null, `${o.term_days} days`)),
      h("div", null, h("span", null, o.automatic ? "Available" : "Committed"), h("strong", null, `${amt(o.available, 0)} ${o.currency}`)),
      h("div", null, h("span", null, "Margin-call cure"), h("strong", null, `${o.cure_hours} hours`))),
    fromVault ? h("p", { class: "small muted" }, "Lombard's allocator keeps this offer topped up from your vault's idle money, within the vault's rules.")
      : h("div", null, h("label", { class: "mk-label" }, "Amount"), h("div", { class: "input big" }, amount, h("span", { class: "unit" }, o.currency)),
        h("div", { class: "row mt16", style: "gap:8px" },
          fam === "evm" ? button("Add to offer", "primary", async () => { await act("fund_offer", { offer_id: o.offer_id, amount: val() }); await done(); }) : null,
          button("Take back", "", async () => { if (fam === "evm") await act("withdraw_offer", { offer_id: o.offer_id, amount: val() }); else await solAct("withdraw_offer", { offer: o.offer, amount: val() }); await done(); }))),
    fam === "evm" ? h("div", { class: "mk-split" }, h("h4", null, "Close this offer"),
      h("p", { class: "small muted" }, "No new loans. Loans already open keep running, and what's left comes back to you."),
      button("Close offer", "", async () => { await act("close_offer", { offer_id: o.offer_id }); await done(); })) : null));
}

function offerForm() {
  if (!W.evm && !W.sol) { toast("Connect a wallet first", "notice"); return; }
  let fam = W.evm ? "evm" : "sol";
  const lv = L.view?.liquidity_vault;
  const picked = new Set();
  const rate = h("input", { type: "number", min: 0, step: 0.1, value: 11 });
  const term = h("input", { type: "number", min: 1, step: 1, value: 90 });
  const cure = h("input", { type: "number", min: 1, step: 1, value: 24 });
  const amount = h("input", { type: "number", min: 0, value: 50_000 });
  const ltv = h("input", { type: "number", min: 0, max: 95, step: 1, placeholder: "Lombard's limit" });
  let mode = "automatic";
  const assets = h("div", { class: "mk-chips" }, L.assets.map((a) => {
    const b = h("button", { class: "mk-chip", onclick: () => { if (picked.has(a.token)) picked.delete(a.token); else picked.add(a.token); b.classList.toggle("on", picked.has(a.token)); } }, a.symbol);
    return b;
  }));
  const e = elsewhere();
  const f = (l, el, hint) => h("div", null, h("label", { class: "mk-label" }, l), h("div", { class: "input" }, el), hint ? h("div", { class: "hint" }, hint) : null);
  const evmOnly = h("div", null,
    h("label", { class: "mk-label" }, "Assets you'll take"), assets, h("div", { class: "hint" }, "None picked: any asset Lombard lists here."),
    f("Most you'll lend against them (%)", ltv, "Blank: Lombard's limit for each borrower's vault."),
    h("label", { class: "mk-label" }, "Funding"),
    segmented([{ value: "automatic", label: "Fund now" }, { value: "approval", label: "Approve each loan" },
      ...(lv?.exists ? [{ value: "vault", label: "Liquidity vault" }] : [])], mode, (x) => { mode = x; }),
    h("div", { class: "hint" }, "Fund now: your wallet pre-funds the offer and it lends at once. Approve each loan: you keep the cash and pay as you approve. Liquidity vault: lends at once from it."));
  const famSeg = segmented([{ value: "evm", label: h("span", { class: "asset" }, chainMark(NET().mark, 14), NET().label) },
    { value: "sol", label: h("span", { class: "asset" }, chainMark("solana", 14), SOL.label) }], fam, (x) => { fam = x; evmOnly.style.display = x === "evm" ? "" : "none"; });
  drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "New offer"),
    h("div", { class: "sub" }, L.defi && e.med != null ? `For reference: dollar borrowers pay about ${pct(e.med, 1)} on Aave and Morpho against these assets, at a variable rate.` : "")),
    famSeg,
    f("Rate (% a year, fixed)", rate), f("Term (days)", term), f("Margin-call cure window (hours)", cure, "How long a borrower has to add assets or repay after a margin call."),
    f("Amount (tUSD)", amount), evmOnly,
    h("div", { class: "mt16" }, button("Post the offer", "primary", async () => {
      readOnly();
      const p = { rate_bps: Math.round(Number(rate.value) * 100), term_days: Number(term.value), cure_hours: Number(cure.value), amount: Number(amount.value) };
      if (fam === "sol") {
        if (!W.sol) throw new Error("Connect your Solana wallet");
        const r = await api("POST", `/tx/${SOL.key}`, { action: "post_offer", params: { lender: W.sol, ...p } });
        await solSend(r.transaction, "Post the offer");
      } else {
        if (!W.evm) throw new Error("Connect your EVM wallet");
        const q = { ...p, assets: [...picked], max_ltv_bps: ltv.value === "" ? 0 : Math.round(Number(ltv.value) * 100) };
        if (mode === "vault") await act("vault_post_offer", { ...q, vault: lv.vault });
        else await act("post_offer", { ...q, automatic: mode === "automatic" });
      }
      document.querySelector(".scrim")?.click();
      await load(redraw);
    })),
    h("p", { class: "mk-note" }, "Your wallet signs each step: allow the market to take the amount (funded offers), then post. The offer shows up for every borrower straight away.")));
}

function requests() {
  const v = L.view;
  if (!v) return needEvm("Borrow requests");
  const live = v.requests.filter((r) => r.live);
  if (!live.length) return h("div", { class: "mk-empty" }, "No requests waiting. Requests come in on your \"I approve each loan\" offers; funded offers lend at once.");
  const sym = (a) => L.assets.find((x) => x.token.toLowerCase() === a.toLowerCase())?.symbol || short(a);
  return labelled(h("table", { class: "table mk-table" },
    h("thead", null, h("tr", null, ...["Request", "Collateral", "Amount", "Margin call", "Expires", ""].map((t, i) => h("th", { class: i === 2 || i === 3 ? "r" : "" }, t)))),
    h("tbody", null, live.map((r) => h("tr", null,
      h("td", null, h("div", null, `Request ${r.request_id}`), h("div", { class: "sub" }, `Vault ${short(r.vault)}, offer ${r.offer_id}`)),
      h("td", null, r.assets.map(sym).join(", "), h("div", { class: "sub" }, `Worth ${usd(r.vault_value_now)} now`)),
      h("td", { class: "r num" }, usd(r.amount), h("div", { class: "sub" }, `LTV now ${bps(r.ltv_now_bps)}`)),
      h("td", { class: "r num" }, bps(r.levels.call_bps), h("div", { class: "sub" }, `sale ${bps(r.levels.liquidation_bps)}`)),
      h("td", null, when(r.expires_at)),
      h("td", { class: "r" }, h("div", { class: "row", style: "gap:8px;justify-content:flex-end" },
        button("Decline", "", async () => { await act("cancel_request", { request_id: r.request_id }); await load(redraw); }),
        button("Approve and pay", "primary", async () => { await act("approve_request", { request_id: r.request_id, amount: r.amount }); await load(redraw); }))))))));
}

function loans() {
  const v = L.view;
  if (!v) return needEvm("Loans on EVM offers");
  const open = v.loans.filter((l) => l.open);
  if (!open.length) return h("div", { class: "mk-empty" }, "No open loans on your offers yet.");
  return h("div", null, labelled(h("table", { class: "table mk-table" },
    h("thead", null, h("tr", null, ...["Loan", "Owed to you", "Loan-to-value", "Margin call", ""].map((t, i) => h("th", { class: i && i < 4 ? "r" : "" }, t)))),
    h("tbody", null, open.map((l) => h("tr", null,
      h("td", null, `Loan ${l.loan_id}`, h("div", { class: "sub" }, `Offer ${l.offer_id}, vault ${short(l.vault)}`)),
      h("td", { class: "r num" }, usd(l.debt)), h("td", { class: "r num" }, bps(l.ltv_bps)),
      h("td", { class: "r num" }, bps(l.levels.call_bps), h("div", { class: "sub" }, `sale ${bps(l.levels.liquidation_bps)}`)),
      h("td", null, l.call_deadline ? chip("sale", `Margin call to ${when(l.call_deadline)}`) : chip("ok", "Healthy"))))))),
  h("p", { class: "mk-note" }, "Lombard moves the levels as the market moves, sends margin calls and sells past the sale level; the proceeds come straight to you."));
}

function liquidity() {
  const v = L.view;
  if (!v) return needEvm("Liquidity vaults");
  const lv = v.liquidity_vault;
  if (!lv) return h("div", { class: "mk-empty" }, "Liquidity vaults aren't on this network yet.");
  if (!lv.exists) {
    return h("div", { class: "mk-vault" }, h("h3", { class: "mk-h4" }, "Your liquidity vault"),
      h("p", { class: "small" }, `Its address will be ${lv.vault}.`),
      h("p", { class: "muted small" }, "Pre-fund it and Lombard lends from it at once within rules you set. Only your wallet can take money out; Lombard's allocator can only move money between the vault and the places you allow, such as Aave or Morpho while it waits."),
      button("Create my liquidity vault", "primary", async () => { await sendAll([lv.create_tx]); await load(redraw); }));
  }
  const a = h("input", { type: "number", min: 0, step: "any", placeholder: "Amount" });
  const val = () => { const x = Number(a.value); if (!(x > 0)) throw new Error("Enter an amount"); return x; };
  const cap = h("input", { type: "number", min: 0, step: "any", value: lv.defi_cap });
  const lltv = h("input", { type: "number", min: 0, max: 100, step: 0.5, value: Math.round(lv.max_lltv * 1000) / 10 });
  const mterm = h("input", { type: "number", min: 0, step: 1, value: Math.round(lv.max_term_days) });
  const f = (l, el) => h("div", null, h("label", { class: "mk-label" }, l), h("div", { class: "input" }, el));
  return h("div", { class: "dk-two" },
    h("div", { class: "mk-vault" }, h("div", { class: "row between" }, h("strong", null, "Your liquidity vault"), chip("ok", "Active")),
      h("code", { class: "small" }, lv.vault),
      h("div", { class: "dk-stats three mt16" }, ...[["Idle", usd(lv.idle)], ["In DeFi", usd(lv.in_defi)], ["Allocator", /^0x0+$/.test(String(lv.allocator || "0x0")) ? "None" : short(lv.allocator)]]
        .map(([k, x]) => h("div", { class: "dk-stat" }, h("div", { class: "pos-label" }, k), h("div", { class: "num" }, x)))),
      h("div", { class: "row mt16", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, a),
        button("Send in", "", async () => { await act("vault_deposit", { vault: lv.vault, amount: val() }); await load(redraw); }),
        button("Take out", "", async () => { await act("vault_withdraw", { vault: lv.vault, amount: val(), to: W.evm }); await load(redraw); })),
      h("div", { class: "hint mt8" }, "Taking out sends to your wallet. Only you can take money out.")),
    h("div", { class: "mk-vault" }, h("div", { class: "row between" }, h("strong", null, "Rules"), lv.lombard_market_allowed ? chip("ok", "Lends through Lombard") : chip("notice", "Not lending yet")),
      f("Most that may sit in DeFi (Aave, Morpho)", cap), f("Riskiest DeFi market allowed (max LLTV, %)", lltv), f("Longest fixed term (days)", mterm),
      h("div", { class: "mt16" }, button("Save rules", "primary", async () => {
        await act("vault_rules", { vault: lv.vault, defi_cap: Number(cap.value), max_lltv: Number(lltv.value) / 100, max_term_days: Number(mterm.value) });
        await load(redraw);
      })),
      h("div", { class: "hint mt8" }, "Then post an offer from the vault with New offer. DeFi venues need your approval too; Lombard never adds them for you.")));
}

async function setScreening(lender, on) {
  readOnly();
  const t = Math.floor(Date.now() / 1000);
  const msg = `Lombard Markets lender settings\nNetwork: ${NET().key}\nLender: ${lender.toLowerCase()}\nSanctions screening: ${on ? "on" : "off"}\nIssued at: ${t}`;
  const hex = "0x" + Array.from(new TextEncoder().encode(msg), (b) => b.toString(16).padStart(2, "0")).join("");
  const signature = await eth().request({ method: "personal_sign", params: [hex, W.evm] });
  await api("POST", `/lenders/${NET().key}/${lender}/settings`, { sanctions_screening: on, issued_at: t, signature });
  toast(`Sanctions screening ${on ? "on" : "off"}`, "ok");
  await load(redraw);
}

function screening() {
  if (!L.view) return needEvm("Screening settings");
  const rows = Object.entries(L.screen || {}).map(([a, st]) => {
    const on = !!st?.sanctions_screening;
    const isVault = a !== L.view.lender.toLowerCase();
    return h("tr", null, h("td", null, isVault ? "Liquidity vault" : "Wallet", h("div", { class: "sub" }, short(a))),
      h("td", null, chip(on ? "ok" : "info", on ? "Screening on" : "Off")),
      h("td", { class: "r" }, button(on ? "Turn off" : "Turn on", "", () => setScreening(a, !on))));
  });
  return h("div", null, rows.length ? h("table", { class: "table mk-table" }, h("tbody", null, rows)) : null,
    h("p", { class: "mk-note" }, "Your choice, per lending address. When it's on, Lombard checks each borrower against the Chainalysis sanctions oracle before signing terms on your offers, and signs nothing if the check can't be made (Solana borrowers can't be screened on-chain yet). It's one control, not a full screening programme. Changing it takes a signature, not a transaction."));
}

// ---------------------------------------------------------------- every open offer on Lombard

function marketOffers() {
  const rows = [...L.allEvm.map((o) => ({ o, fam: "evm", net: o._net })), ...L.allSol.map((o) => ({ o, fam: "sol", net: SOL }))].sort((a, b) => a.o.rate_bps - b.o.rate_bps);
  return h("section", { class: "mk-section" },
    h("div", { class: "mk-sechead" }, h("div", null, h("h2", null, "Open offers on Lombard"),
      h("p", { class: "muted small" }, "Every lender's open offer, as borrowers see it."))),
    rows.length ? labelled(h("table", { class: "table mk-table" },
      h("thead", null, h("tr", null, ...["Lender", "Accepts", "Rate", "Term", "Available", "Funding"].map((t, i) => h("th", { class: i >= 2 && i <= 4 ? "r" : "" }, t)))),
      h("tbody", null, rows.map(({ o, net }) => h("tr", null,
        h("td", null, h("div", { class: "who" }, lombardMark(26), h("div", null, h("div", null, o.lender_profile?.name || short(o.lender),
          o.lender_profile?.verified ? h("span", { class: "verified", title: `Verified by Lombard on ${o.lender_profile.verified}` }, icon("check", 12)) : null),
        h("div", { class: "sub" }, h("span", { class: "asset" }, chainMark(net.mark, 12), net.label))))),
        h("td", null, o.all_assets ? "Any listed asset" : (o.accepts || []).join(", ")),
        h("td", { class: "r num strong" }, pct(o.rate_bps / 10_000, 2)), h("td", { class: "r num" }, `${o.term_days} days`),
        h("td", { class: "r num" }, `${amt(o.available, 0)} ${o.currency}`),
        h("td", null, o.automatic ? "Pays at once" : "Lender approves"))))))
      : h("div", { class: "mk-empty" }, L.loading ? "Loading…" : "No open offers yet."));
}

export { compact };
