// markets.<domain>: the borrower side of Lombard Markets (preview on test networks, sample data).
// Connect a wallet, lock collateral in Lombard's vault, ask for an amount and opt in to an offer.
import { h, icon, money, pct, chip, toast, stagger } from "./ui.js";
import { MARKETS, marketsLockup } from "./views/markets.js";

const PRICES = { BTC: 94_200, ETH: 3_350, TSLAx: 344.4, NVDAon: 182.1 };
const NGN = 1395.29;
const OFFERS = [
  { lender: "Institution A", market: "BTC/USDC", ltv: 0.65, rate: 0.11, term: 90, mode: "automatic", left: 1_320_000 },
  { lender: "Institution B", market: "BTC/USDC", ltv: 0.6, rate: 0.095, term: 30, mode: "approval", left: 800_000 },
  { lender: "Institution A", market: "TSLAx/USDC", ltv: 0.55, rate: 0.12, term: 180, mode: "approval", left: 760_000 },
  { lender: "Institution C", market: "ETH/USDT", ltv: 0.6, rate: 0.1, term: 60, mode: "automatic", left: 2_000_000 },
  { lender: "Institution D", market: "BTC/cNGN", ltv: 0.5, rate: 0.27, term: 90, mode: "approval", left: 750_000_000 },
];

const app = document.getElementById("app");
let wallet = null;

function render() {
  const market = h("select", null, MARKETS.map((m) => h("option", { value: m.id }, `${m.id} · ${m.kind}`)));
  const qty = h("input", { type: "number", min: 0, step: "any", value: 1 });
  const want = h("input", { type: "number", min: 0, step: "any", value: 30000 });
  const out = h("div");
  const update = () => {
    const m = MARKETS.find((x) => x.id === market.value);
    const ccy = m.loan === "cNGN" ? "NGN" : "USD";
    const value = (PRICES[m.collateral] || 0) * Number(qty.value || 0) * (ccy === "NGN" ? NGN : 1);
    const amount = Number(want.value || 0);
    const offers = OFFERS.filter((o) => o.market === m.id);
    out.replaceChildren(
      h("div", { class: "stats mt16", style: "grid-template-columns:repeat(3,1fr)" },
        ...[["Collateral value", money(value, ccy)], ["You ask", money(amount, ccy)], ["Loan-to-value", value ? pct(amount / value) : "—"]]
          .map(([a, b]) => h("div", null, h("div", { class: "overline" }, a), h("div", { class: "num", style: "font-size:20px" }, b)))),
      h("div", { class: "divider" }),
      h("div", { class: "overline", style: "margin-bottom:10px" }, `Offers on ${m.id}`),
      offers.length ? h("table", { class: "table" }, h("tbody", null, offers.map((o) => {
        const ok = value && amount / value <= o.ltv && amount <= o.left;
        return h("tr", null, h("td", null, o.lender, h("div", { class: "xs" }, o.mode === "automatic" ? "Paid at once" : "Lender approves within 24 h")),
          h("td", { class: "r num" }, `up to ${pct(o.ltv, 0)}`), h("td", { class: "r num" }, `${pct(o.rate, 1)} a year`), h("td", { class: "r num" }, `${o.term} days`),
          h("td", { class: "r" }, h("button", { class: `btn ${ok ? "primary" : ""}`, disabled: !ok || !wallet,
            title: !wallet ? "Connect a wallet first" : ok ? "" : "Over this offer's limit",
            onclick: () => toast(o.mode === "automatic" ? "Loan opened (sample): paid to your wallet" : "Request sent (sample): collateral locked until the lender answers", "ok") },
            h("span", null, "Opt in"))));
      }))) : h("div", { class: "muted small" }, "No offers on this market yet."),
      h("div", { class: "xs mt16", style: "line-height:1.6" }, "Your collateral stays in Lombard's vault contract. Lombard can sell it only if your loan passes the liquidation level agreed when you opt in, and only as much as you owe; the rest stays yours. Loans are paid straight to your wallet."));
  };
  [market, qty, want].forEach((el) => el.addEventListener("input", update));
  const connect = h("button", { class: "btn primary", onclick: () => { wallet = "0x7a3f…91c2"; connect.replaceChildren(h("span", null, `${wallet} · KYC verified (sample)`)); update(); } }, icon("key", 16), h("span", null, "Connect wallet"));
  app.replaceChildren(stagger(h("div", { style: "max-width:1080px;margin:0 auto;padding:40px 24px" },
    h("div", { class: "row", style: "justify-content:space-between;align-items:center" }, marketsLockup(), connect),
    h("div", { class: "mt24" }, chip("info", "Test networks · sample data")),
    h("h2", { style: "font:500 40px/1.15 var(--serif);margin:24px 0 8px" }, "Borrow against what you hold."),
    h("p", { class: "muted", style: "max-width:640px" }, "Crypto, stablecoins and tokenized stocks. Institutions publish offers; Lombard checks every loan and watches it as prices move."),
    h("div", { class: "panel mt24" },
      h("div", { class: "grid", style: "grid-template-columns:2fr 1fr 1fr;gap:16px" },
        h("div", { class: "field" }, h("label", null, "Market"), h("div", { class: "input" }, market)),
        h("div", { class: "field" }, h("label", null, "Collateral"), h("div", { class: "input" }, qty)),
        h("div", { class: "field" }, h("label", null, "Amount you need"), h("div", { class: "input" }, want))),
      out))));
  update();
}
render();
