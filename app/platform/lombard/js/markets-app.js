// markets.<domain>: the borrower side of Lombard Markets (preview on a test network, sample data).
// Build a portfolio of any assets, see the offers it qualifies for, opt in.
import { h, icon, money, pct, chip, toast, stagger } from "./ui.js";
import { ASSETS, OFFERS, match, marketsLockup } from "./views/markets.js";

const app = document.getElementById("app");
const holdings = { BTC: 1, TSLAx: 100 };
let wallet = null;

function render() {
  const rows = h("div");
  const offersEl = h("div");
  const add = h("select", null, h("option", { value: "" }, "Add an asset"), ...Object.keys(ASSETS).map((a) => h("option", { value: a }, `${a} · ${ASSETS[a].kind}`)));
  const want = h("input", { type: "number", min: 0, value: 40000 });
  const drawRows = () => rows.replaceChildren(...Object.entries(holdings).map(([a, q]) => {
    const qty = h("input", { type: "number", min: 0, step: "any", value: q });
    qty.addEventListener("input", () => { holdings[a] = Number(qty.value) || 0; drawOffers(); });
    return h("div", { class: "row", style: "gap:12px;margin-bottom:10px;align-items:center" },
      h("div", { style: "width:120px" }, h("div", null, a), h("div", { class: "xs" }, ASSETS[a].kind)),
      h("div", { class: "input", style: "flex:1" }, qty),
      h("div", { class: "num", style: "width:140px;text-align:right" }, money(ASSETS[a].px * q, "USD")),
      h("button", { class: "iconbtn", "aria-label": "Remove", onclick: () => { delete holdings[a]; drawRows(); drawOffers(); } }, icon("x", 14)));
  }));
  add.addEventListener("change", () => { if (add.value && !(add.value in holdings)) holdings[add.value] = 1; add.value = ""; drawRows(); drawOffers(); });
  want.addEventListener("input", () => drawOffers());
  const drawOffers = () => {
    const amount = Number(want.value) || 0;
    const list = OFFERS.map((o) => ({ o, m: match(o, holdings) })).filter((x) => x.m.any).sort((a, b) => b.m.max - a.m.max);
    offersEl.replaceChildren(list.length ? h("table", { class: "table" }, h("tbody", null, list.map(({ o, m }) => {
      const need = o.currency === "cNGN" ? amount * 1395.29 : amount;
      const ok = need <= m.max && need <= o.liquidity - o.lent;
      return h("tr", null,
        h("td", null, o.lender, h("div", { class: "xs" }, o.scope === "all" ? "All markets" : o.scope.join(", ")), m.excluded.length ? h("div", { class: "xs" }, `Not counted: ${m.excluded.join(", ")}`) : null),
        h("td", { class: "r num" }, `up to ${money(m.max, o.currency === "cNGN" ? "NGN" : "USD")}`, h("div", { class: "xs" }, `${pct(m.ltv, 0)} LTV · ${o.currency}`)),
        h("td", { class: "r num" }, `${pct(o.rate, 1)} a year`, h("div", { class: "xs" }, `${o.term} days`)),
        h("td", { class: "r" }, h("button", { class: `btn ${ok ? "primary" : ""}`, disabled: !ok || !wallet, title: !wallet ? "Connect a wallet first" : ok ? "" : "Over this offer's limit",
          onclick: () => toast(o.mode === "automatic" ? "Loan opened (sample): paid to your wallet" : "Request sent (sample)", "ok") }, h("span", null, o.mode === "automatic" ? "Borrow" : "Request"))));
    }))) : h("div", { class: "muted small" }, "No offers cover these assets yet."));
  };
  const connect = h("button", { class: "btn primary", onclick: () => { wallet = "0x7a3f…91c2"; connect.replaceChildren(h("span", null, `${wallet} · verified`)); drawOffers(); } }, icon("key", 16), h("span", null, "Connect wallet"));
  app.replaceChildren(stagger(h("div", { style: "max-width:1080px;margin:0 auto;padding:40px 24px" },
    h("div", { class: "row", style: "justify-content:space-between;align-items:center" }, marketsLockup(), connect),
    h("div", { class: "mt24" }, chip("info", "Test network · sample data")),
    h("h2", { style: "font:500 40px/1.15 var(--serif);margin:24px 0 24px" }, "Borrow against your portfolio."),
    h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:24px;align-items:start" },
      h("div", { class: "panel" }, h("div", { class: "overline", style: "margin-bottom:12px" }, "Your portfolio"), rows, h("div", { class: "input mt12" }, add),
        h("div", { class: "field mt16" }, h("label", null, "Amount you need (USD)"), h("div", { class: "input" }, want))),
      h("div", { class: "panel" }, h("div", { class: "overline", style: "margin-bottom:12px" }, "Offers for this portfolio"), offersEl)))));
  drawRows();
  drawOffers();
}
render();
