// Lombard Markets for institutions: the Trade Zone (borrow requests that match your offers) and
// your offers (a lending policy deployed to a market with the liquidity behind it).
// Preview on test networks: sample data until the on-chain contracts and their API are live.
import { h, icon, money, pct, chip, modal, toast, stagger, segmented } from "../ui.js";
import { pageHead, panelHead, btn } from "./common.js";

export const MARKETS = [
  { id: "BTC/USDC", collateral: "BTC", loan: "USDC", kind: "Crypto", liq: 0.86 },
  { id: "ETH/USDT", collateral: "ETH", loan: "USDT", kind: "Crypto", liq: 0.85 },
  { id: "TSLAx/USDC", collateral: "TSLAx", loan: "USDC", kind: "Tokenized stock", liq: 0.78 },
  { id: "NVDAon/USDC", collateral: "NVDAon", loan: "USDC", kind: "Tokenized stock", liq: 0.78 },
  { id: "BTC/cNGN", collateral: "BTC", loan: "cNGN", kind: "Crypto, naira loan", liq: 0.82 },
];

const S = {
  offers: [
    { id: "OF-104", market: "BTC/USDC", policy: "Crypto standard", ltv: 0.65, rate: 0.11, term: 90, mode: "automatic", liquidity: 2_500_000, lent: 1_180_000 },
    { id: "OF-105", market: "TSLAx/USDC", policy: "Tokenized US shares", ltv: 0.55, rate: 0.12, term: 180, mode: "approval", liquidity: 1_000_000, lent: 240_000 },
    { id: "OF-108", market: "BTC/cNGN", policy: "Naira on crypto", ltv: 0.5, rate: 0.27, term: 90, mode: "approval", liquidity: 750_000_000, lent: 0 },
  ],
  requests: [
    { id: "RQ-2201", market: "BTC/USDC", wallet: "0x7a3f…91c2", kyc: true, collateral: 4.2, value: 395_640, amount: 240_000, ltv: 0.607, lombard: 0.66, offer: "OF-104", age: 3, status: "open" },
    { id: "RQ-2203", market: "TSLAx/USDC", wallet: "0x19be…0d4a", kyc: true, collateral: 1800, value: 619_920, amount: 300_000, ltv: 0.484, lombard: 0.58, offer: "OF-105", age: 41, status: "awaiting your approval" },
    { id: "RQ-2207", market: "BTC/cNGN", wallet: "0xc0de…77a1", kyc: true, collateral: 1.5, value: 196_220_000, amount: 90_000_000, ltv: 0.459, lombard: 0.55, offer: "OF-108", age: 12, status: "awaiting your approval" },
    { id: "RQ-2209", market: "ETH/USDT", wallet: "0x55aa…3e10", kyc: false, collateral: 120, value: 402_000, amount: 260_000, ltv: 0.647, lombard: 0.6, offer: null, age: 7, status: "no matching offer" },
  ],
};

const ccy = (m) => (m.endsWith("cNGN") ? "NGN" : "USD");
const fmt = (v, m) => (ccy(m) === "NGN" ? `${money(v, "NGN")}` : money(v, "USD"));

/** Lombard^MARKETS: the Lombard lockup with MARKETS in the blue accent. */
export function marketsLockup() {
  return h("div", { class: "lockup markets" }, h("div", { class: "mark" }, "L"),
    h("div", { class: "wordmark" }, "Lombard", h("sup", { class: "mk" }, "MARKETS")));
}

export async function mount(root, params, ctx) {
  const sup = document.querySelector(".lockup .wordmark");
  if (sup && !sup.querySelector(".mk")) {
    const mk = h("sup", { class: "mk" }, "MARKETS");
    sup.append(mk);
    ctx.onLeave(() => mk.remove());
  }
  let tab = (params[0] === "offers") ? "offers" : "trade";
  const body = h("div");
  const draw = () => body.replaceChildren(tab === "trade" ? tradeZone(draw) : offersView(draw));
  const seg = segmented([{ value: "trade", label: "Trade Zone" }, { value: "offers", label: "Your offers" }], tab, (v) => { tab = v; draw(); });
  root.append(stagger(h("div", null,
    pageHead("Markets", [chip("info", "Test networks · sample data"), h("span", { class: "muted" }, "On-chain lending: borrowers opt in to your offers with collateral in Lombard's vault")],
      [btn("Deploy an offer", { kind: "primary", icon: "plus", onclick: () => offerModal(draw) })]),
    h("div", { class: "mt16" }, seg), body)));
  draw();
}

function tradeZone(redraw) {
  const rows = S.requests.map((r) => h("tr", null,
    h("td", null, h("div", null, r.id), h("div", { class: "xs" }, `${r.wallet} · ${r.kyc ? "KYC verified" : "KYC pending"}`)),
    h("td", null, r.market),
    h("td", { class: "r num" }, fmt(r.amount, r.market)),
    h("td", { class: "r num" }, `${r.collateral.toLocaleString("en-US")} ${MARKETS.find((m) => m.id === r.market).collateral}`, h("div", { class: "xs" }, fmt(r.value, r.market))),
    h("td", { class: "r num" }, pct(r.ltv), h("div", { class: "xs" }, `Lombard allows ${pct(r.lombard, 0)}`)),
    h("td", null, r.offer ? chip(r.status === "open" ? "info" : "notice", r.status) : chip("", r.status)),
    h("td", { class: "r" }, r.status === "awaiting your approval"
      ? btn("Approve", { kind: "primary", onclick: () => approve(r, redraw) })
      : r.offer ? h("span", { class: "xs" }, "Funded at once on opt-in") : h("span", { class: "xs" }, `${r.age} min ago`))));
  return h("div", { class: "panel mt24" }, panelHead("Borrow requests", h("span", { class: "xs" }, "Borrowers who opted in, or are asking, with collateral locked in the vault")),
    h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Request", "Market", "Amount", "Collateral", "LTV", "Status", ""].map((t, i) => h("th", { class: i >= 2 && i <= 4 ? "r" : "" }, t)))), h("tbody", null, rows)),
    h("div", { class: "xs mt16", style: "line-height:1.6" }, "Every request carries Lombard's signed terms: the most it may start at and the level past which Lombard may liquidate. You can be stricter, never looser. Unanswered requests release the borrower's collateral after 24 hours."));
}

function approve(r, redraw) {
  modal({
    title: `Approve ${r.id}`,
    body: h("div", null,
      h("p", null, `Your wallet sends ${fmt(r.amount, r.market)} to the borrower's wallet and the loan opens on ${r.market}.`),
      h("ul", { class: "bullets" }, h("li", null, `LTV at opening ${pct(r.ltv)}; Lombard allows ${pct(r.lombard, 0)}.`),
        h("li", null, "Lombard monitors the loan and liquidates through the vault only past the agreed level, only as much as the debt needs."))),
    actions: [{ label: "Cancel" }, { label: "Approve and fund", kind: "primary", run: () => { r.status = "funded"; toast("Loan opened (sample)", "ok", r.id); redraw(); } }],
  });
}

function offersView(redraw) {
  const cards = S.offers.map((o) => {
    const m = MARKETS.find((x) => x.id === o.market);
    const used = o.liquidity ? o.lent / o.liquidity : 0;
    return h("div", { class: "panel" }, panelHead(`${o.market}`, chip(o.mode === "automatic" ? "ok" : "notice", o.mode === "automatic" ? "Automatic" : "Approval")),
      h("div", { class: "xs" }, `${m.kind} · policy "${o.policy}" · ${o.id}`),
      h("div", { class: "stats mt16", style: "grid-template-columns:repeat(4,1fr)" },
        ...[["Max LTV", pct(o.ltv, 0)], ["Rate", pct(o.rate, 0)], ["Term", `${o.term} days`], ["Lent", pct(used, 0)]].map(([a, b]) => h("div", null, h("div", { class: "overline" }, a), h("div", { class: "num", style: "font-size:20px" }, b)))),
      h("div", { class: "divider" }),
      h("div", { class: "small muted" }, o.mode === "automatic"
        ? `${fmt(o.liquidity - o.lent, o.market)} pre-funded in the vault and not lent, of ${fmt(o.liquidity, o.market)}. Withdraw any time.`
        : `Up to ${fmt(o.liquidity, o.market)}; you approve each loan and your wallet pays on approval.`));
  });
  return h("div", { class: "grid mt24", style: "grid-template-columns:repeat(auto-fill,minmax(360px,1fr))" }, cards);
}

function offerModal(redraw) {
  const market = h("select", null, MARKETS.map((m) => h("option", { value: m.id }, `${m.id} · ${m.kind}`)));
  const policy = h("select", null, ["Crypto standard", "Tokenized US shares", "Naira on crypto"].map((p) => h("option", null, p)));
  const amount = h("input", { type: "number", min: 0, value: 500000 });
  let mode = "automatic";
  const modeSeg = segmented([{ value: "automatic", label: "Automatic" }, { value: "approval", label: "Approval" }], mode, (v) => { mode = v; note.textContent = NOTE[v]; });
  const NOTE = {
    automatic: "You pre-fund the offer in the loan's stablecoin. A borrower who opts in and passes Lombard's check is paid at once.",
    approval: "You approve each loan; your wallet pays the borrower when you approve. Requests you don't answer release after 24 hours.",
  };
  const note = h("div", { class: "xs mt8", style: "line-height:1.6" }, NOTE[mode]);
  modal({
    title: "Deploy an offer",
    body: h("div", null,
      h("div", { class: "field" }, h("label", null, "Market"), h("div", { class: "input" }, market)),
      h("div", { class: "field mt12" }, h("label", null, "Lending policy"), h("div", { class: "input" }, policy)),
      h("div", { class: "field mt12" }, h("label", null, "Liquidity you will deploy"), h("div", { class: "input" }, amount)),
      h("div", { class: "field mt12" }, h("label", null, "Mode"), modeSeg, note)),
    actions: [{ label: "Cancel" }, { label: "Deploy (sample)", kind: "primary", run: () => {
      const id = `OF-${110 + S.offers.length}`;
      S.offers.push({ id, market: market.value, policy: policy.value, ltv: 0.55, rate: 0.12, term: 90, mode, liquidity: Number(amount.value) || 0, lent: 0 });
      toast("Offer deployed (sample)", "ok", id); redraw();
    } }],
  });
}
