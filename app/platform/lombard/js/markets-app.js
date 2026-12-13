// markets.<domain>: the borrower side of Lombard Markets, on test networks (redesigned 13 Dec 2026).
// One page, three layers: what you can borrow (offers), where you stand (your vault and loan, with
// Lombard's levels on one meter), and how Lombard compares with Aave and Morpho. Every action opens
// a side panel that shows Lombard's terms before your wallet signs anything.
import { h, icon, money, pct, chip, toast, segmented, drawer } from "./ui.js";
import { marketsLockup } from "./views/markets.js";

const NETS = {
  evm: { key: "robinhood-testnet-v2", label: "Robinhood Chain", icon: "robinhood", chainIdNum: 46630,
    chain: { chainId: "0xb626", chainName: "Robinhood Chain Testnet", nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
      rpcUrls: ["https://rpc.testnet.chain.robinhood.com"], blockExplorerUrls: ["https://explorer.testnet.chain.robinhood.com"] } },
  solana: { key: "solana-devnet", label: "Solana", icon: "solana" },
};
const app = document.getElementById("app");
const eth = window.ethereum || null;
const phantom = () => window.phantom?.solana || (window.solana?.isPhantom ? window.solana : null) || window.solana || null;
const S = { net: "evm", account: null, vault: null, offers: [], sol: null, solVault: null, solOffers: [], defi: null,
  defiSort: "relevant", offerFilter: "all", busy: false };

const short = (a) => (a ? `${a.slice(0, 6)}…${a.slice(-4)}` : "");
const usd = (v) => money(v, "USD");
const bps = (b) => pct(b / 10_000, b % 100 ? 1 : 0);
const amt = (v, d = 2) => Number(v || 0).toLocaleString("en-US", { maximumFractionDigits: d });
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------- marks (served by Lombard)

const CHAIN_KEY = (name) => {
  const n = String(name || "").toLowerCase();
  return ["ethereum", "base", "arbitrum", "optimism", "polygon", "avalanche", "solana", "robinhood", "unichain"].find((k) => n.includes(k))
    || (n.startsWith("op") ? "optimism" : n.includes("bnb") || n.includes("bsc") ? "bsc" : null);
};
function mark(src, label, size = 20, round = true) {
  const fallback = h("span", { class: "mk-mark fb", style: { width: `${size}px`, height: `${size}px`, fontSize: `${Math.round(size * 0.48)}px` } }, (label || "?").slice(0, 1));
  if (!src) return fallback;
  const img = h("img", { class: `mk-mark${round ? "" : " sq"}`, src, alt: "", width: size, height: size, loading: "lazy" });
  img.onerror = () => img.replaceWith(fallback);
  return img;
}
const protocolMark = (p, s) => mark(`/markets/v1/icons/protocol/${String(p).toLowerCase()}`, p, s);
const chainMark = (c, s) => { const k = CHAIN_KEY(c); return mark(k ? `/markets/v1/icons/chain/${k}` : null, c, s); };
const tokenMark = (sym, chainId, address, s) => mark(chainId && address ? `/markets/v1/icons/token/${chainId}/${address}` : null, sym, s);

// ---------------------------------------------------------------- plumbing

async function api(method, path, body) {
  let r;
  try {
    r = await fetch(`/markets/v1${path}`, { method, headers: { Accept: "application/json", ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
  } catch { throw new Error("Can't reach Lombard. Check your connection and try again."); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${r.status})`);
  return data;
}

async function poll(path, done = (r) => r.status === "succeeded" || r.status === "failed") {
  let r;
  for (let i = 0; i < 120; i++) {
    await wait(3000);
    r = await api("GET", path.replace("/markets/v1", ""));
    if (done(r)) return r;
  }
  throw new Error("Lombard is taking longer than usual. Try again in a minute.");
}

async function onChain() {
  const c = NETS.evm.chain;
  try { await eth.request({ method: "wallet_switchEthereumChain", params: [{ chainId: c.chainId }] }); }
  catch (e) {
    if (e && (e.code === 4902 || /Unrecognized|not been added/i.test(e.message || ""))) await eth.request({ method: "wallet_addEthereumChain", params: [c] });
    else throw e;
  }
}

async function send(tx) {
  await onChain();
  const hash = await eth.request({ method: "eth_sendTransaction", params: [{ from: S.account, to: tx.to, data: tx.data, value: tx.value || "0x0" }] });
  toast(`${tx.label}: sent`, "info", short(hash));
  for (let i = 0; i < 90; i++) {
    const rc = await eth.request({ method: "eth_getTransactionReceipt", params: [hash] }).catch(() => null);
    if (rc) {
      if (rc.status !== "0x1") throw new Error(`${tx.label} failed on-chain (${short(hash)})`);
      toast(`${tx.label}: done`, "ok", short(hash));
      return hash;
    }
    await wait(2000);
  }
  throw new Error(`${tx.label} is not confirmed yet. Check ${NETS.evm.chain.blockExplorerUrls[0]}/tx/${hash}`);
}

async function solSend(tx, label) {
  const p = phantom();
  if (!p) throw new Error("No Solana wallet found. Install Phantom, then reload.");
  const r = await p.request({ method: "signAndSendTransaction", params: { message: tx.message_base58 } });
  toast(`${label}: sent`, "ok", short(r?.signature || ""));
  await wait(4000);
  return r?.signature;
}

async function guard(btn, fn) {
  if (S.busy) return;
  S.busy = true; btn?.classList.add("busy");
  try { await fn(); } catch (e) { toast(e?.message || String(e), "sale"); } finally { S.busy = false; btn?.classList.remove("busy"); }
}

const button = (label, kind, run, extra = {}) => {
  const b = h("button", { class: `btn ${kind || ""}`, ...extra }, h("span", null, label));
  b.onclick = () => guard(b, () => run(b));
  return b;
};

// ---------------------------------------------------------------- wallets and data

async function connect() {
  if (S.net === "solana") return connectSolana();
  if (!eth) { toast("No browser wallet found", "sale", "Install a wallet such as MetaMask or Rabby, then reload."); return; }
  const [a] = await eth.request({ method: "eth_requestAccounts" });
  S.account = a;
  await onChain().catch(() => toast("Switch your wallet to Robinhood Chain testnet", "notice"));
  eth.on?.("accountsChanged", (xs) => { S.account = xs[0] || null; load(); });
  await load();
}

async function connectSolana() {
  const p = phantom();
  if (!p) { toast("No Solana wallet found", "sale", "Install a Solana wallet such as Phantom, then reload."); return; }
  const r = await p.connect();
  S.sol = (r?.publicKey || p.publicKey).toString();
  await load();
}

async function load() {
  draw();
  const n = NETS[S.net].key;
  if (S.net === "evm") {
    const [offers, vault] = await Promise.all([
      api("GET", `/offers/${n}`).then((r) => r.offers).catch((e) => { toast(e.message, "sale"); return []; }),
      S.account ? api("GET", `/vaults/${n}/${S.account}`).catch((e) => { toast(e.message, "sale"); return null; }) : null]);
    S.offers = offers; S.vault = vault;
  } else {
    const [offers, vault] = await Promise.all([
      api("GET", `/offers/${n}`).then((r) => r.offers).catch((e) => { toast(e.message, "sale"); return []; }),
      S.sol ? api("GET", `/vaults/${n}/${S.sol}`).catch((e) => { toast(e.message, "sale"); return null; }) : null]);
    S.solOffers = offers; S.solVault = vault;
  }
  draw();
  const held = (current().vault?.holdings || []).map((x) => x.symbol).filter(Boolean).join(",");
  S.defi = await api("GET", `/defi/markets?limit=12&sort=${S.defiSort}&collateral=${encodeURIComponent(held || "TSLA,NVDA,AAPL,BTC,ETH")}`)
    .catch((e) => ({ error: e.message }));
  draw();
}

const current = () => (S.net === "evm"
  ? { who: S.account, vault: S.vault, offers: S.offers, loan: S.vault?.loan, ccy: "tUSD" }
  : { who: S.sol, vault: S.solVault, offers: S.solOffers, loan: S.solVault?.loan, ccy: "tUSD" });

// On a phone each row becomes a card: every cell carries its column's name.
function labelled(table) {
  const names = [...table.querySelectorAll("thead th")].map((th) => th.textContent);
  table.querySelectorAll("tbody tr").forEach((tr) => [...tr.children].forEach((td, i) => { if (names[i]) td.dataset.l = names[i]; }));
  return table;
}

// ---------------------------------------------------------------- the meter (the one thing to remember)

// Where a loan sits against Lombard's levels: the fill is the loan-to-value, the ticks are the
// margin call and the sale. Used for an open loan and to preview a borrow before you sign.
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

// ---------------------------------------------------------------- your position

function position() {
  const c = current();
  if (!c.who) {
    return h("section", { class: "mk-position empty" },
      h("div", null, h("h3", null, "Your vault"),
        h("p", null, "Connect a wallet to open your vault. Your shares stay in it, under your control. Lombard can only sell from it if a loan goes past its sale level.")),
      button(S.net === "solana" ? "Connect Solana wallet" : "Connect wallet", "primary", connect));
  }
  const v = c.vault;
  if (!v) return h("section", { class: "mk-position" }, h("div", { class: "sk line", style: "width:40%" }));
  const l = c.loan;
  const holdings = (v.holdings || []).filter((x) => x.amount > 0);
  const value = v.value ?? holdings.reduce((s, x) => s + (x.value || 0), 0);
  const left = h("div", { class: "pos-block" }, h("div", { class: "pos-label" }, "In your vault"),
    h("div", { class: "pos-figure" }, usd(value)),
    h("div", { class: "pos-assets" }, holdings.length
      ? holdings.slice(0, 5).map((x) => h("span", { class: "asset" }, tokenMark(x.symbol, S.net === "evm" ? NETS.evm.chainIdNum : null, x.token, 16), `${amt(x.amount, 4)} ${x.symbol || short(x.mint)}`))
      : h("span", { class: "muted" }, v.exists === false ? "Vault not created yet" : "Nothing yet")));
  const actions = h("div", { class: "pos-actions" },
    button("Deposit", "", () => vaultDrawer()),
    l ? button("Repay", "primary", () => repayDrawer()) : null,
    l && holdings.length ? button("Take back", "", () => takeBackDrawer()) : null);
  if (!l) {
    return h("section", { class: "mk-position" }, left,
      h("div", { class: "pos-block grow" }, h("div", { class: "pos-label" }, "Loan"),
        h("div", { class: "pos-quiet" }, holdings.length ? "No loan open. Pick an offer below to see what Lombard will lend." : "Deposit shares into your vault, then pick an offer.")),
      actions);
  }
  const lv = l.levels || {};
  const ltv = l.ltv_bps ?? (value ? Math.round((l.debt / value) * 10_000) : 0);
  return h("section", { class: `mk-position ${l.margin_call_deadline ? "alert" : ""}` }, left,
    h("div", { class: "pos-block" }, h("div", { class: "pos-label" }, "You owe"), h("div", { class: "pos-figure" }, usd(l.debt)),
      h("div", { class: "muted small" }, l.margin_call_deadline ? chip("sale", "Margin call") : chip("ok", "Healthy"))),
    h("div", { class: "pos-block grow" }, h("div", { class: "pos-label" }, "Loan-to-value"), meter(ltv, lv),
      l.margin_call_deadline
        ? h("div", { class: "pos-warn" }, `Add shares to your vault or repay part of the loan by ${new Date(l.margin_call_deadline * 1000).toLocaleString()}.`)
        : h("div", { class: "muted small" }, `If it passes the sale level, Lombard sells only enough to bring it back to ${bps(lv.target_bps)}. Levels move with the market.`)),
    actions);
}

// ---------------------------------------------------------------- offers

function lenderCell(o) {
  const p = o.lender_profile || {};
  return h("div", { class: "who" }, h("span", { class: `avatar ${p.name ? "known" : ""}` }, p.name ? "L" : o.lender.slice(2, 4)),
    h("div", null, h("div", null, p.name || short(o.lender), p.verified ? h("span", { class: "verified", title: `Verified by Lombard on ${p.verified}` }, icon("check", 12)) : null),
      h("div", { class: "sub" }, p.name ? short(o.lender) : "Not verified by Lombard")));
}

function offersSection() {
  const c = current();
  const filters = segmented([{ value: "all", label: "All" }, { value: "auto", label: "Pays at once" }, { value: "approve", label: "Lender approves" }],
    S.offerFilter, (v) => { S.offerFilter = v; draw(); });
  const rows = c.offers.filter((o) => S.offerFilter === "all" || (S.offerFilter === "auto" ? o.automatic : !o.automatic))
    .sort((a, b) => a.rate_bps - b.rate_bps);
  const table = rows.length ? labelled(h("table", { class: "table mk-table" },
    h("thead", null, h("tr", null, ...["Lender", "Accepts", "Rate", "Term", "Available", "Funding", ""].map((t, i) => h("th", { class: i >= 2 && i <= 4 ? "r" : "" }, t)))),
    h("tbody", null, rows.map((o) => h("tr", { class: "click", onclick: () => borrowDrawer(o) },
      h("td", null, lenderCell(o)),
      h("td", null, o.all_assets ? "Any listed share" : "Chosen shares"),
      h("td", { class: "r num strong" }, `${(o.rate_bps / 100).toFixed(2)}%`),
      h("td", { class: "r num" }, `${o.term_days} days`),
      h("td", { class: "r num" }, `${amt(o.available, 0)} ${o.currency}`),
      h("td", null, o.automatic ? "Pays at once" : "Lender approves"),
      h("td", { class: "r" }, h("span", { class: "rowgo" }, icon("arrow", 14))))))))
    : h("div", { class: "mk-empty" }, S.offerFilter === "all" ? "No open offers on this network right now." : "No offers of this kind right now.");
  return h("section", { class: "mk-section" },
    h("div", { class: "mk-sechead" }, h("h2", null, "Offers"), filters), table);
}

// ---------------------------------------------------------------- borrow (side panel)

function borrowDrawer(o) {
  const c = current();
  const evm = S.net === "evm";
  const v = c.vault;
  const value = v?.value ?? (v?.holdings || []).reduce((s, x) => s + (x.value || 0), 0);
  const blocked = !c.who ? "Connect a wallet first." : evm && !v?.exists ? "Create your vault first (Deposit, then Create vault)."
    : !(v?.holdings || []).some((x) => x.amount > 0) ? "Your vault holds nothing yet." : c.loan ? "Your vault already has a loan open." : "";
  const input = h("input", { type: "number", min: 0, step: "any", placeholder: "0", inputmode: "decimal" });
  const to = h("input", { type: "text", placeholder: c.who || "", spellcheck: false });
  const preview = h("div");
  const result = h("div");
  const paint = () => { const a = Number(input.value); preview.replaceChildren(value && a > 0 ? meter(Math.round((a / value) * 10_000), null, { preview: true }) : h("div")); };
  input.addEventListener("input", paint);
  const p = o.lender_profile || {};
  const check = button(o.automatic ? "Check Lombard's terms" : "Check terms and send a request", "primary", async () => {
    const a = Number(input.value);
    if (!(a > 0)) throw new Error("Enter how much you want to borrow");
    result.replaceChildren(h("div", { class: "mk-pending" }, "Lombard is pricing your vault…"));
    let r;
    if (evm) {
      const q = await api("POST", `/terms/${NETS.evm.key}`, { borrower: S.account, offer_id: o.offer_id, assets: v.holdings.map((x) => x.token), amount: String(Math.round(a * 1e6)) });
      r = await poll(`${q.poll}?receiver=${encodeURIComponent(to.value.trim() || S.account)}`);
    } else {
      const mints = v.holdings.filter((x) => x.listed && x.amount > 0).map((x) => x.mint);
      const q = await api("POST", `/terms/${NETS.solana.key}`, { borrower: S.sol, offer: o.offer, assets: mints, amount: String(Math.round(a * 1e6)) });
      r = await poll(q.poll);
    }
    if (r.status !== "succeeded") throw new Error(r.error || "Lombard did not finish pricing. Try again.");
    const res = r.result || {};
    const lv = res.levels || {};
    const signed = res.outcome === "SIGNED";
    const tx = evm ? r.borrow_tx : r.transaction;
    const interest = a * (o.rate_bps / 10_000) * (o.term_days / 365);
    const go = signed && tx ? button(o.automatic ? `Borrow ${amt(a)} ${o.currency}` : `Send request for ${amt(a)} ${o.currency}`, "primary", async () => {
      if (evm) await send(tx); else await solSend(tx, "Borrow");
      d.close(); await load();
    }) : null;
    result.replaceChildren(h("div", { class: `mk-terms ${signed ? "ok" : "no"}` },
      h("div", { class: "row between" }, h("strong", null, signed ? "Lombard approves" : "Lombard can't approve this amount"), chip(signed ? "ok" : "notice", signed ? "Signed" : "Not signed")),
      h("dl", null,
        h("dt", null, "Vault value"), h("dd", null, usd(res.collateral_value)),
        h("dt", null, "Lombard will lend up to"), h("dd", null, `${usd(res.approved_amount)} (${bps(res.max_ltv_bps || 0)})`),
        lv.call_bps ? [h("dt", null, "Margin call at"), h("dd", null, bps(lv.call_bps)), h("dt", null, "Sale at"), h("dd", null, `${bps(lv.liquidation_bps)}, back to ${bps(lv.target_bps)}`)] : null,
        signed ? [h("dt", null, "Interest over the term"), h("dd", null, `about ${amt(interest)} ${o.currency}`)] : null),
      lv.call_bps && value ? meter(Math.round((a / value) * 10_000), lv, { preview: true }) : null,
      res.reason ? h("p", { class: "small" }, res.reason) : null, go));
  }, { disabled: !!blocked });
  const d = drawer(h("div", { class: "mk-drawer" },
    h("div", { class: "dhead" }, h("div", { class: "who big" }, h("span", { class: `avatar ${p.name ? "known" : ""}` }, p.name ? "L" : o.lender.slice(2, 4)),
      h("div", null, h("h3", null, `Borrow ${o.currency}`), h("div", { class: "sub" }, `from ${p.name || short(o.lender)}`)))),
    h("div", { class: "facts" },
      h("div", null, h("span", null, "Rate"), h("strong", null, `${(o.rate_bps / 100).toFixed(2)}% a year`)),
      h("div", null, h("span", null, "Term"), h("strong", null, `${o.term_days} days`)),
      h("div", null, h("span", null, "Available"), h("strong", null, `${amt(o.available, 0)} ${o.currency}`)),
      h("div", null, h("span", null, "Funding"), h("strong", null, o.automatic ? "Pays at once" : "Lender approves"))),
    blocked ? h("div", { class: "mk-block" }, blocked) : null,
    h("label", { class: "mk-label" }, "Amount"),
    h("div", { class: "input big" }, input, h("span", { class: "unit" }, o.currency)),
    value ? h("div", { class: "hint" }, `Your vault is worth ${usd(value)} at Lombard's prices.`) : null,
    preview,
    evm ? h("details", { class: "mk-more" }, h("summary", null, "Send the money to another address"), h("div", { class: "input" }, to),
      h("div", { class: "hint" }, "Leave empty to receive it in the wallet you connected.")) : null,
    h("div", { class: "mt16" }, check), result,
    h("p", { class: "mk-note" }, "Lombard prices what your vault holds and signs the terms; the market contract checks them. Nothing moves until your wallet signs.")));
  setTimeout(() => input.focus(), 80);
}

// ---------------------------------------------------------------- vault, repay, take back (side panels)

function addressBlock(label, address, warn) {
  return h("div", { class: "mk-addr" }, h("div", { class: "mk-label" }, label),
    h("div", { class: "row", style: "gap:8px;align-items:center" }, h("code", null, address),
      h("button", { class: "iconbtn", "aria-label": "Copy address", onclick: () => { navigator.clipboard?.writeText(address); toast("Address copied", "ok"); } }, icon("copy", 14))),
    h("div", { class: "hint" }, warn));
}

function vaultDrawer() {
  const c = current();
  const v = c.vault;
  const evm = S.net === "evm";
  const body = h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Deposit into your vault")));
  if (!v) { body.append(h("p", { class: "muted" }, "Connect a wallet first.")); drawer(body); return; }
  body.append(
    h("p", { class: "small muted" }, "Send tokenized shares from any exchange or wallet to this address. They stay yours: Lombard's keys can't move them, except to sell past a loan's sale level."),
    addressBlock(evm ? "Your vault on Robinhood Chain testnet" : "Your vault on Solana devnet", v.vault,
      evm ? "Send on Robinhood Chain testnet only. Tokens sent on another network won't arrive." : "Send on Solana devnet only, to this address (wallets create its token accounts)."),
    evm && !v.exists ? h("div", { class: "mk-block" }, "You can send shares before the vault exists. Create it to borrow.",
      h("div", { class: "mt8" }, button("Create vault", "primary", async () => { await send(v.create_tx); await load(); }))) : null,
    h("div", { class: "mk-label mt16" }, "Holdings"),
    (v.holdings || []).length ? h("table", { class: "table" }, h("tbody", null, v.holdings.map((x) => h("tr", null,
      h("td", null, h("span", { class: "asset" }, tokenMark(x.symbol, evm ? NETS.evm.chainIdNum : null, x.token, 18), x.symbol || short(x.mint))),
      h("td", { class: "r num" }, amt(x.amount, 6)),
      h("td", { class: "r num" }, x.value != null ? usd(x.value) : x.listed === false ? "not listed" : "")))))
      : h("div", { class: "muted small" }, "Nothing here yet."));
  drawer(body);
}

function repayDrawer() {
  const c = current();
  const l = c.loan;
  const input = h("input", { type: "number", min: 0, step: "any", value: Math.ceil(l.debt * 100) / 100 });
  const d = drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Repay")),
    h("div", { class: "facts" }, h("div", null, h("span", null, "You owe"), h("strong", null, usd(l.debt))),
      h("div", null, h("span", null, "Loan-to-value"), h("strong", null, bps(l.ltv_bps ?? 0)))),
    h("label", { class: "mk-label" }, "Amount"), h("div", { class: "input big" }, input, h("span", { class: "unit" }, c.ccy)),
    h("div", { class: "hint" }, "Repaying in full closes the loan and frees everything in your vault."),
    h("div", { class: "mt16" }, button("Repay", "primary", async () => {
      const a = Number(input.value);
      if (!(a > 0)) throw new Error("Enter an amount");
      if (S.net === "evm") {
        const r = await api("POST", `/repay/${NETS.evm.key}`, { loan_id: l.loan_id, amount: a });
        for (const tx of r.transactions) await send(tx);
      } else {
        const r = await api("POST", `/solana/repay/${NETS.solana.key}`, { owner: S.sol, amount: a });
        await solSend(r.transaction, "Repay");
      }
      d.close(); await load();
    }))));
}

function takeBackDrawer() {
  const c = current();
  const l = c.loan;
  const evm = S.net === "evm";
  const hs = (c.vault?.holdings || []).filter((x) => x.amount > 0 && (evm || x.listed));
  const asset = h("select", null, hs.map((x) => h("option", { value: evm ? x.token : x.mint }, `${x.symbol} (${amt(x.amount, 6)} in vault)`)));
  const qty = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const to = h("input", { type: "text", placeholder: c.who, spellcheck: false });
  const out = h("div");
  const d = drawer(h("div", { class: "mk-drawer" }, h("div", { class: "dhead" }, h("h3", null, "Take shares back")),
    h("p", { class: "small muted" }, "You can take part of your shares back while the loan is open, as long as what remains still covers it. Lombard checks, signs, and the contract checks again."),
    h("label", { class: "mk-label" }, "Share"), h("div", { class: "input" }, asset),
    h("label", { class: "mk-label" }, "How many"), h("div", { class: "input big" }, qty),
    evm ? h("details", { class: "mk-more" }, h("summary", null, "Send to an address you saved"), h("div", { class: "input" }, to),
      h("div", { class: "hint" }, "Only your wallet or an address you saved can receive shares. Saving an address is a transaction from your wallet."),
      h("div", { class: "mt8" }, button("Save this address", "", async () => {
        const a = to.value.trim();
        if (!/^0x[0-9a-fA-F]{40}$/.test(a)) throw new Error("Enter an address to save");
        const r = await api("POST", `/vaults/${NETS.evm.key}/${S.account}/saved-address`, { address: a, allowed: true });
        for (const tx of r.transactions) await send(tx);
      }))) : null,
    h("div", { class: "mt16" }, button("Ask Lombard", "primary", async () => {
      const x = hs.find((y) => (evm ? y.token : y.mint) === asset.value);
      const q = Number(qty.value);
      if (!(q > 0)) throw new Error("Enter how many");
      out.replaceChildren(h("div", { class: "mk-pending" }, "Lombard is checking what would remain…"));
      let r;
      if (evm) {
        const raw = BigInt(Math.round(q * 1e6)) * 10n ** BigInt(Math.max(0, x.decimals - 6));
        const job = await api("POST", `/withdrawals/${NETS.evm.key}`, { loan_id: l.loan_id, asset: x.token, amount: raw.toString() });
        r = await poll(`${job.poll}?to=${encodeURIComponent(to.value.trim() || S.account)}`);
      } else {
        const job = await api("POST", `/withdrawals/${NETS.solana.key}`, { owner: S.sol, asset: x.mint, amount: String(Math.round(q * 10 ** x.decimals)) });
        r = await poll(job.poll);
      }
      const res = r.result || {};
      const ok = res.outcome === "SIGNED";
      const tx = evm ? r.withdraw_tx : r.transaction;
      out.replaceChildren(h("div", { class: `mk-terms ${ok ? "ok" : "no"}` },
        h("strong", null, ok ? `Approved: loan-to-value after ${pct(res.ltv_after || 0, 1)}` : "Not approved"),
        h("p", { class: "small" }, ok ? `Lombard's limit is ${bps(res.max_ltv_bps || 0)}.` : (res.reason || r.error || "")),
        ok && tx ? button(`Take back ${amt(q, 6)} ${x.symbol}`, "primary", async () => {
          if (evm) await send(tx); else await solSend(tx, "Take back");
          d.close(); await load();
        }) : null));
    })), out));
}

// ---------------------------------------------------------------- Aave and Morpho

function compareSection() {
  const dd = S.defi;
  const sort = segmented([{ value: "relevant", label: "Best match" }, { value: "cheapest", label: "Lowest rate" }], S.defiSort,
    (v) => { S.defiSort = v; S.defi = null; draw(); load(); });
  const rows = (dd?.markets || []);
  const body = !dd ? h("div", { class: "sk line", style: "width:60%" })
    : rows.length ? labelled(h("table", { class: "table mk-table" },
      h("thead", null, h("tr", null, ...["Market", "Protocol", "Their liquidation", "Borrow rate", "Available", "Lombard would lend", ""].map((t, i) => h("th", { class: i >= 2 && i <= 4 ? "r" : "" }, t)))),
      h("tbody", null, rows.map((m) => {
        const here = S.net === "evm" && S.vault?.exists && m.chain_id === NETS.evm.chainIdNum && (m.morpho || m.pool);
        const lv = m.lombard_view && m.lombard_view.max_ltv != null ? m.lombard_view : null;
        return h("tr", { class: here ? "click" : "", onclick: here ? () => defiDrawer(m) : null },
          h("td", null, h("span", { class: "pair" }, tokenMark(m.collateral, m.chain_id, m.collateral_address, 20), tokenMark(m.loan, m.chain_id, m.loan_address, 20)),
            h("span", { class: "pairname" }, `${m.collateral} / ${m.loan}`)),
          h("td", null, h("span", { class: "asset" }, protocolMark(m.protocol, 18), m.protocol, h("span", { class: "on" }, chainMark(m.chain, 14), m.chain || ""))),
          h("td", { class: "r num" }, m.max_ltv != null ? pct(m.max_ltv, 0) : "—"),
          h("td", { class: "r num" }, m.borrow_apy != null ? pct(m.borrow_apy, 2) : "—"),
          h("td", { class: "r num" }, m.available_usd != null ? money(m.available_usd, "USD", { compact: true }) : "—"),
          h("td", null, lv ? h("span", null, h("strong", null, pct(lv.max_ltv, 0)), h("span", { class: "sub" }, ` margin call ${pct(lv.call_ltv, 0)}`))
            : h("span", { class: "sub" }, "Not covered by Lombard")),
          h("td", { class: "r" }, here ? h("span", { class: "rowgo" }, icon("arrow", 14)) : null));
      }))))
    : h("div", { class: "mk-empty" }, dd.error || "No Aave or Morpho market lends against these shares.");
  return h("section", { class: "mk-section" },
    h("div", { class: "mk-sechead" }, h("div", null, h("h2", null, "Compare with Aave and Morpho"),
      h("p", { class: "muted small" }, "Live from both protocols. Their markets have a fixed liquidation level and a variable rate; Lombard's limit is shown beside theirs where Lombard covers the asset.")), sort),
    body);
}

function defiDrawer(m) {
  const hs = S.vault?.holdings || [];
  const held = hs.find((x) => x.token.toLowerCase() === String(m.collateral_address).toLowerCase());
  const coll = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const borrowAmt = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const out = h("div");
  const raw = (q, dec) => (BigInt(Math.round(q * 1e6)) * 10n ** BigInt(Math.max(0, dec - 6)) / 10n ** BigInt(Math.max(0, 6 - dec))).toString();
  const call = async (action, params) => { const r = await api("POST", `/vaults/${NETS.evm.key}/${S.account}/defi`, { action, params }); for (const tx of r.transactions) await send(tx); };
  const base = m.morpho ? { morpho: m.morpho, params: m.params } : { pool: m.pool };
  const offer = h("select", null, S.offers.map((o) => h("option", { value: o.offer_id }, `${(o.rate_bps / 100).toFixed(2)}% for ${o.term_days} days, ${o.lender_profile?.name || short(o.lender)}`)));
  const d = drawer(h("div", { class: "mk-drawer" },
    h("div", { class: "dhead" }, h("div", { class: "who big" }, protocolMark(m.protocol, 34), h("div", null, h("h3", null, `${m.protocol}: ${m.collateral} / ${m.loan}`), h("div", { class: "sub" }, m.chain)))),
    h("p", { class: "small muted" }, `Borrow on ${m.protocol} from your own vault. The vault only uses protocols on Lombard's list, never collateral pledged to a Lombard loan, and only pays out to your wallet or an address you saved.`),
    h("label", { class: "mk-label" }, `Put in (${m.collateral})`), h("div", { class: "input big" }, coll, h("span", { class: "unit" }, m.collateral)),
    h("label", { class: "mk-label" }, `Borrow (${m.loan})`), h("div", { class: "input big" }, borrowAmt, h("span", { class: "unit" }, m.loan)),
    h("div", { class: "mt16" }, button(`Put in and borrow on ${m.protocol}`, "primary", async () => {
      const c = Number(coll.value), b = Number(borrowAmt.value);
      if (!held) throw new Error(`Your vault holds no ${m.collateral}`);
      if (c > 0) await call(m.morpho ? "morpho_supply" : "aave_supply", m.morpho ? { ...base, assets: raw(c, held.decimals) } : { ...base, asset: m.collateral_address, amount: raw(c, held.decimals) });
      if (b > 0) await call(m.morpho ? "morpho_borrow" : "aave_borrow", m.morpho ? { ...base, assets: raw(b, 6), receiver: S.account } : { ...base, asset: m.loan_address, amount: raw(b, 6), receiver: S.account });
      d.close(); await load();
    })),
    m.morpho && S.offers.length ? h("div", { class: "mk-split" }, h("h4", null, "Move a Morpho loan to Lombard"),
      h("p", { class: "small muted" }, "One transaction: a Morpho flash loan repays Morpho, your collateral comes back to the vault, and a Lombard loan opens on the terms Lombard signs."),
      h("label", { class: "mk-label" }, "Lombard offer"), h("div", { class: "input" }, offer),
      h("div", { class: "mt8" }, button("Move to Lombard", "", async () => {
        const pos = await api("POST", `/vaults/${NETS.evm.key}/${S.account}/morpho-position`, { action: "position", params: base });
        if (!pos.borrow_shares) throw new Error("Your vault has no loan in this Morpho market");
        out.replaceChildren(h("div", { class: "mk-pending" }, "Lombard is pricing your vault, counting the collateral that comes back from Morpho…"));
        const q = await api("POST", `/terms/${NETS.evm.key}`, { borrower: S.account, offer_id: Number(offer.value), amount: String(pos.debt_with_margin),
          assets: [...new Set([...hs.map((x) => x.token), m.collateral_address])], refinance_from: base });
        const r = await poll(`${q.poll}?receiver=${encodeURIComponent(S.vault.vault)}`);
        const res = r.result || {};
        if (res.outcome !== "SIGNED") throw new Error(res.reason || r.error || "Lombard did not approve");
        await call("refinance_to_lombard", { ...base, terms_job: q.job_id, debt: String(pos.debt_with_margin), collateral: String(pos.collateral) });
        out.replaceChildren(h("div", { class: "mk-terms ok" }, "Moved: Morpho is repaid and the loan is now with Lombard."));
        await load();
      }))) : null,
    out));
}

// ---------------------------------------------------------------- page

function draw() {
  const c = current();
  const wallet = h("button", { class: "btn primary" }, icon("key", 16), h("span", null, c.who ? short(c.who) : S.net === "solana" ? "Connect Solana wallet" : "Connect wallet"));
  wallet.onclick = () => guard(wallet, connect);
  const nets = segmented([{ value: "evm", label: h("span", { class: "asset" }, chainMark("robinhood", 14), "Robinhood Chain") },
    { value: "solana", label: h("span", { class: "asset" }, chainMark("solana", 14), "Solana") }], S.net, (v) => { S.net = v; S.defi = null; load(); });
  const total = c.offers.filter((o) => o.automatic).reduce((s, o) => s + (o.available || 0), 0);
  app.replaceChildren(h("div", { class: "mk-page" },
    h("header", { class: "mk-top" }, h("div", { class: "row", style: "gap:28px;align-items:center" }, marketsLockup(),
      h("nav", { class: "mk-nav" }, h("a", { class: "on", href: "#" }, "Borrow"), h("a", { href: "/lombard/#/markets" }, "For lenders"))),
      h("div", { class: "row", style: "gap:10px;align-items:center" }, nets, wallet)),
    h("div", { class: "mk-testnote" }, "Test networks: test tokens only, no real money."),
    h("div", { class: "mk-hero" },
      h("div", null, h("h1", null, "Borrow against your portfolio."),
        h("p", null, "Your shares stay in a vault you control. Lombard sets the limit, watches the loan around the clock, and sells only what's needed if it must.")),
      h("div", { class: "mk-avail" }, h("div", { class: "fig" }, `${amt(total, 0)}`, h("span", null, " tUSD")), h("div", { class: "muted small" }, `ready to lend now on ${NETS[S.net].label}`))),
    position(),
    offersSection(),
    compareSection()));
}

load();
