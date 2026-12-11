// Lombard Markets for institutions: borrow requests (portfolios that match your offers) and your
// offers. An offer covers all markets or chosen assets, with your LTV or Lombard's.
// Preview on a test network: sample data until the contracts and their API are live.
import { h, money, pct, chip, modal, toast, stagger, segmented } from "../ui.js";
import { pageHead, panelHead, btn } from "./common.js";

export const ASSETS = {
  BTC: { kind: "Crypto", px: 94_200 }, ETH: { kind: "Crypto", px: 3_350 }, SOL: { kind: "Crypto", px: 182 },
  USDC: { kind: "Stablecoin", px: 1 }, USDT: { kind: "Stablecoin", px: 1 },
  TSLAx: { kind: "Tokenized stock", px: 354.4 }, AAPLx: { kind: "Tokenized stock", px: 279.6 }, NVDAx: { kind: "Tokenized stock", px: 182.1 },
};
export const NGN = 1395.29;

// Lombard's sample limit for a portfolio (the real one comes from Lombard's risk engine).
export function lombardLimit(holdings) {
  const w = { Crypto: 0.6, Stablecoin: 0.9, "Tokenized stock": 0.5 };
  let v = 0, cap = 0;
  for (const [a, q] of Object.entries(holdings)) { const x = ASSETS[a]; if (!x || !(q > 0)) continue; const val = x.px * q; v += val; cap += val * w[x.kind]; }
  return { value: v, ltv: v ? cap / v : 0 };
}

export const OFFERS = [
  { id: "OF-104", lender: "Institution A", scope: "all", ltv: null, rate: 0.11, term: 90, mode: "automatic", currency: "USDC", liquidity: 2_500_000, lent: 1_180_000 },
  { id: "OF-105", lender: "Institution B", scope: ["BTC", "ETH"], ltv: 0.5, rate: 0.095, term: 30, mode: "approval", currency: "USDC", liquidity: 800_000, lent: 0 },
  { id: "OF-106", lender: "Institution C", scope: ["TSLAx", "AAPLx", "NVDAx"], ltv: 0.45, rate: 0.12, term: 180, mode: "approval", currency: "USDT", liquidity: 760_000, lent: 120_000 },
  { id: "OF-108", lender: "Institution D", scope: "all", ltv: 0.5, rate: 0.27, term: 90, mode: "approval", currency: "cNGN", liquidity: 750_000_000, lent: 0 },
];

/** The part of a portfolio an offer lends against, and what it would lend. */
export function match(offer, holdings) {
  const ok = {}, left = [];
  for (const [a, q] of Object.entries(holdings)) (offer.scope === "all" || offer.scope.includes(a) ? (ok[a] = q) : left.push(a));
  const lim = lombardLimit(ok);
  const ltv = offer.ltv == null ? lim.ltv : Math.min(offer.ltv, lim.ltv);
  const fx = offer.currency === "cNGN" ? NGN : 1;
  return { value: lim.value * fx, ltv, max: lim.value * ltv * fx, excluded: left, any: Object.keys(ok).length > 0 };
}

const S = {
  requests: [
    { id: "RQ-2201", wallet: "0x7a3f…91c2", holdings: { BTC: 2.5, TSLAx: 300, USDC: 40_000 }, amount: 120_000, currency: "USDC", offer: "OF-104", status: "funded on opt-in" },
    { id: "RQ-2203", wallet: "0x19be…0d4a", holdings: { BTC: 1.2, ETH: 20, TSLAx: 50 }, amount: 70_000, currency: "USDC", offer: "OF-105", status: "awaiting your approval" },
    { id: "RQ-2207", wallet: "0xc0de…77a1", holdings: { ETH: 30, NVDAx: 400 }, amount: 90_000_000, currency: "cNGN", offer: "OF-108", status: "awaiting your approval" },
  ],
};

const fmt = (v, c) => (c === "cNGN" ? money(v, "NGN") : money(v, "USD"));
const scopeText = (s) => (s === "all" ? "All markets" : s.join(", "));
const holdText = (hs) => Object.entries(hs).map(([a, q]) => `${q.toLocaleString("en-US")} ${a}`).join(" · ");

/** Lombard^MARKETS: the Lombard lockup with MARKETS in the blue accent. */
export function marketsLockup() {
  return h("div", { class: "lockup markets" }, h("div", { class: "mark" }, "L"),
    h("div", { class: "wordmark" }, "Lombard", h("sup", { class: "mk" }, "MARKETS")));
}

export async function mount(root, params, ctx) {
  const wm = document.querySelector(".lockup .wordmark");
  if (wm && !wm.querySelector(".mk")) { const mk = h("sup", { class: "mk" }, "MARKETS"); wm.append(mk); ctx.onLeave(() => mk.remove()); }
  let tab = params[0] === "offers" ? "offers" : "requests";
  const body = h("div");
  if (params[0] === "defi") tab = "defi";
  const draw = () => body.replaceChildren(tab === "requests" ? requests(draw) : tab === "defi" ? defiBorrowers() : offers());
  const seg = segmented([{ value: "requests", label: "Borrow requests" }, { value: "defi", label: "DeFi borrowers" }, { value: "offers", label: "Your offers" }], tab, (v) => { tab = v; draw(); });
  root.append(stagger(h("div", null,
    pageHead("Markets", [chip("info", "Test network · sample data")], [btn("New offer", { kind: "primary", icon: "plus", onclick: () => offerModal(draw) })]),
    h("div", { class: "mt16" }, seg), body)));
  draw();
}

function requests(redraw) {
  const rows = S.requests.map((r) => {
    const o = OFFERS.find((x) => x.id === r.offer);
    const m = match(o, r.holdings);
    return h("tr", null,
      h("td", null, h("div", null, r.id), h("div", { class: "xs" }, r.wallet)),
      h("td", null, holdText(r.holdings), m.excluded.length ? h("div", { class: "xs" }, `Not counted: ${m.excluded.join(", ")}`) : null),
      h("td", { class: "r num" }, fmt(r.amount, r.currency), h("div", { class: "xs" }, `${pct(r.amount / m.value)} of ${fmt(m.value, r.currency)}`)),
      h("td", { class: "r num" }, pct(m.ltv, 0)),
      h("td", null, h("div", null, o.id), h("div", { class: "xs" }, scopeText(o.scope))),
      h("td", { class: "r" }, r.status === "awaiting your approval" ? btn("Approve", { kind: "primary", onclick: () => approve(r, redraw) }) : chip("ok", r.status)));
  });
  return h("div", { class: "panel mt24" }, panelHead("Borrow requests"),
    h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Request", "Portfolio", "Amount", "Max LTV", "Offer", ""].map((t, i) => h("th", { class: i === 2 || i === 3 ? "r" : "" }, t)))), h("tbody", null, rows)));
}

// DeFi borrowers' open requests, live from Morpho Midnight's public order books (11 Dec 2026).
function defiBorrowers() {
  const box = h("div", { class: "panel mt24" }, panelHead("DeFi borrowers", chip("info", "Live · Morpho Midnight")), h("div", { class: "sk line mt12" }));
  const short = (a) => (typeof a === "string" && a.startsWith("0x") ? `${a.slice(0, 6)}…${a.slice(-4)}` : String(a ?? "—"));
  const terms = (o) => Object.entries(o || {}).filter(([, v]) => v != null && typeof v !== "object").slice(0, 4).map(([k, v]) => `${k.replace(/_/g, " ")} ${short(v)}`).join(" · ");
  fetch("/markets/v1/defi/borrow-requests", { headers: { Accept: "application/json" }, cache: "no-store" })
    .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`Request failed (${r.status})`))))
    .then((d) => {
      const rows = (d.requests || []).map((q) => h("tr", null,
        h("td", null, h("div", null, "DeFi borrower"), h("div", { class: "xs" }, `${q.protocol} · ${q.chain}`)),
        h("td", null, (q.collaterals || []).map(short).join(", ") || "—"),
        h("td", null, short(q.loan_token)),
        h("td", null, q.maturity ? new Date(Number(q.maturity) * 1000).toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" }) : "—"),
        h("td", { class: "xs" }, terms(q.offer)),
        h("td", { class: "xs" }, "Lombard's view: not assessed yet")));
      box.replaceChildren(panelHead("DeFi borrowers", chip("info", "Live · Morpho Midnight")),
        rows.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Borrower", "Collateral", "Loan token", "Maturity", "Their terms", ""].map((t) => h("th", null, t)))), h("tbody", null, rows))
          : h("div", { class: "muted small mt12" }, d.error ? `Couldn't read Morpho right now: ${d.error}` : "No open DeFi borrow requests right now."),
        h("div", { class: "xs muted mt12" }, "Borrowers' open requests on Morpho Midnight (fixed rate, fixed maturity). Filling one from your liquidity vault comes next; Lombard prices these assets as its coverage grows."));
    })
    .catch((e) => box.replaceChildren(panelHead("DeFi borrowers"), h("div", { class: "muted small mt12" }, e.message)));
  return box;
}

function approve(r, redraw) {
  modal({ title: `Approve ${r.id}`, body: h("p", null, `Your wallet sends ${fmt(r.amount, r.currency)} to the borrower and the loan opens.`),
    actions: [{ label: "Cancel" }, { label: "Approve and fund", kind: "primary", run: () => { r.status = "funded"; toast("Loan opened (sample)", "ok", r.id); redraw(); } }] });
}

function offers() {
  return h("div", { class: "grid mt24", style: "grid-template-columns:repeat(auto-fill,minmax(340px,1fr))" }, OFFERS.map((o) =>
    h("div", { class: "panel" }, panelHead(scopeText(o.scope), chip(o.mode === "automatic" ? "ok" : "notice", o.mode === "automatic" ? "Automatic" : "Approval")),
      h("div", { class: "stats mt16", style: "grid-template-columns:repeat(4,1fr)" },
        ...[["Max LTV", o.ltv == null ? "Lombard's" : pct(o.ltv, 0)], ["Rate", pct(o.rate, 1)], ["Term", `${o.term} d`], ["Lent", pct(o.liquidity ? o.lent / o.liquidity : 0, 0)]]
          .map(([a, b]) => h("div", null, h("div", { class: "overline" }, a), h("div", { class: "num", style: "font-size:20px" }, b)))),
      h("div", { class: "divider" }),
      h("div", { class: "small muted" }, `${fmt(o.liquidity - o.lent, o.currency)} available of ${fmt(o.liquidity, o.currency)} · ${o.currency}`))));
}

function offerModal(redraw) {
  const scope = h("select", null, [["all", "All markets"], ["crypto", "Crypto"], ["tokenized", "Tokenized stocks"], ["stable", "Stablecoins"]].map(([v, t]) => h("option", { value: v }, t)));
  const currency = h("select", null, ["USDC", "USDT", "cNGN"].map((c) => h("option", null, c)));
  const ltv = h("input", { type: "number", min: 0, max: 95, step: 1, placeholder: "Lombard's" });
  const rate = h("input", { type: "number", min: 0, step: 0.1, value: 11 });
  const amount = h("input", { type: "number", min: 0, value: 500000 });
  let mode = "automatic";
  const modeSeg = segmented([{ value: "automatic", label: "Automatic" }, { value: "approval", label: "Approval" }], mode, (v) => { mode = v; });
  const f = (l, el, hint) => h("div", { class: "field mt12" }, h("label", null, l), h("div", { class: "input" }, el), hint ? h("div", { class: "xs mt8" }, hint) : null);
  const kinds = { crypto: ["BTC", "ETH", "SOL"], tokenized: ["TSLAx", "AAPLx", "NVDAx"], stable: ["USDC", "USDT"] };
  modal({ title: "New offer",
    body: h("div", null, f("Assets", scope), f("Loan currency", currency), f("Max LTV (%)", ltv, "Blank: whatever Lombard allows"), f("Rate (% a year)", rate), f("Liquidity", amount),
      h("div", { class: "field mt12" }, h("label", null, "Funding"), modeSeg, h("div", { class: "xs mt8" }, "Automatic: pre-funded, paid at once. Approval: you approve each loan."))),
    actions: [{ label: "Cancel" }, { label: "Publish (sample)", kind: "primary", run: () => {
      const id = `OF-${110 + OFFERS.length}`;
      OFFERS.push({ id, lender: "Institution A", scope: scope.value === "all" ? "all" : kinds[scope.value], ltv: ltv.value === "" ? null : Number(ltv.value) / 100,
        rate: Number(rate.value) / 100, term: 90, mode, currency: currency.value, liquidity: Number(amount.value) || 0, lent: 0 });
      toast("Offer published (sample)", "ok", id); redraw();
    } }] });
}
