// markets.<domain>: Lombard Markets on test networks (rebuilt 13 Dec 2026). Two pages: Borrow
// (#borrow) and Lend (#lend). Both work without a wallet: look around, plan a vault, or walk through
// Lombard's demo desk read-only. One EVM wallet covers every EVM network; Solana has its own.
import { h } from "./ui.js";
import { marketsLockup } from "./views/markets.js";
import { header, quietConnect, loadNetworks } from "./mk/core.js";
import * as borrow from "./mk/borrow.js";
import * as lend from "./mk/lend.js";

const app = document.getElementById("app");
const page = () => (location.hash.replace(/^#\/?/, "") === "lend" ? "lend" : "borrow");
const mod = () => (page() === "lend" ? lend : borrow);

function draw() {
  app.replaceChildren(h("div", { class: "mk-page" },
    header(page(), () => mod().load(draw), marketsLockup()),
    h("div", { class: "mk-testnote" }, "Test networks: test tokens only, no real money. Aave and Morpho figures are live."),
    mod().view()));
}

window.addEventListener("hashchange", () => { window.scrollTo(0, 0); mod().load(draw); });
Promise.all([quietConnect().catch(() => {}), loadNetworks()]).finally(() => mod().load(draw));
