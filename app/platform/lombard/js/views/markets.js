// Lombard Markets for institutions, live on a test network (12 Dec 2026): your wallet, your offers,
// the borrow requests waiting on them, your loans, your liquidity vault, and DeFi borrowers. Every
// action is a ready-made transaction from the API (/markets/v1/tx); your wallet signs and sends.
// Funding: automatic (pre-funded, lends at once) or approval (you pay as you approve each loan).
import { h, money, pct, chip, modal, toast, stagger, segmented, drawer, icon } from "../ui.js";
import { pageHead, panelHead, btn, stat } from "./common.js";

const NETWORK = "robinhood-testnet-v2";
const CHAIN = {
  chainId: "0xb626", chainName: "Robinhood Chain Testnet", nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
  rpcUrls: ["https://rpc.testnet.chain.robinhood.com"], blockExplorerUrls: ["https://explorer.testnet.chain.robinhood.com"],
};
const eth = () => window.ethereum || null;
const W = { account: null, view: null, assets: {}, busy: false };
const short = (a) => (a ? `${a.slice(0, 6)}…${a.slice(-4)}` : "");
const usd = (v) => money(v, "USD");
const bps = (b) => (b == null ? "—" : pct(b / 10_000, 1));
const when = (t) => (t ? new Date(t * 1000).toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "—");

async function api(method, path, body) {
  const r = await fetch(`/markets/v1${path}`, { method, headers: { Accept: "application/json", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : `Request failed (${r.status})`);
  return d;
}

async function onChain() {
  try { await eth().request({ method: "wallet_switchEthereumChain", params: [{ chainId: CHAIN.chainId }] }); }
  catch (e) { if (e && (e.code === 4902 || /Unrecognized|not been added/i.test(e.message || ""))) await eth().request({ method: "wallet_addEthereumChain", params: [CHAIN] }); else throw e; }
}

async function sendAll(txs) {
  await onChain();
  for (const tx of txs) {
    const hash = await eth().request({ method: "eth_sendTransaction", params: [{ from: W.account, to: tx.to, data: tx.data, value: tx.value || "0x0" }] });
    toast(`${tx.label}: sent`, "info", short(hash));
    let ok = false;
    for (let i = 0; i < 90 && !ok; i++) {
      const rc = await eth().request({ method: "eth_getTransactionReceipt", params: [hash] }).catch(() => null);
      if (rc) { if (rc.status !== "0x1") throw new Error(`${tx.label} failed on-chain`); ok = true; break; }
      await new Promise((r) => setTimeout(r, 2000));
    }
    if (!ok) throw new Error(`${tx.label} not mined yet`);
    toast(`${tx.label}: done`, "ok");
  }
}

async function act(action, params) {
  const r = await api("POST", `/tx/${NETWORK}`, { action, params });
  await sendAll(r.transactions);
}

async function connect(redraw) {
  if (!eth()) { toast("No browser wallet found", "sale", "Install a wallet such as MetaMask or Rabby, then reload."); return; }
  const [a] = await eth().request({ method: "eth_requestAccounts" });
  W.account = a;
  await onChain().catch(() => toast("Switch your wallet to Robinhood Chain testnet", "notice"));
  await refresh(redraw);
}

async function refresh(redraw) {
  const dep = await api("GET", "/deployments").catch(() => null);
  W.assets = dep?.deployments?.[NETWORK]?.assets || {};
  if (W.account) W.view = await api("GET", `/lenders/${NETWORK}/${W.account}`).catch((e) => { toast(e.message, "sale"); return W.view; });
  if (W.view) {
    const who = [W.view.lender, W.view.liquidity_vault?.exists ? W.view.liquidity_vault.vault : null].filter(Boolean);
    W.screen = Object.fromEntries(await Promise.all(who.map(async (a) => [a.toLowerCase(), await api("GET", `/lenders/${NETWORK}/${a}/settings`).catch(() => null)])));
  }
  redraw();
}

const sym = (a) => W.assets[a]?.symbol || short(a);

// Official marks (served by Lombard from an allow-list), with the name's initial if one is missing.
function mark(src, label, size = 18) {
  const fb = h("span", { class: "mk-mark fb", style: { width: `${size}px`, height: `${size}px`, fontSize: `${Math.round(size * 0.48)}px` } }, (label || "?").slice(0, 1));
  const img = h("img", { class: "mk-mark", src, alt: "", width: size, height: size, loading: "lazy" });
  img.onerror = () => img.replaceWith(fb);
  return img;
}
const CHAINS = { 1: "ethereum", 8453: "base", 42161: "arbitrum", 10: "optimism", 137: "polygon", 56: "bsc", 130: "unichain" };

// Where your lending stands, in one line of figures.
function summary() {
  const v = W.view;
  if (!v) return null;
  const open = v.loans.filter((l) => l.open);
  const lent = open.reduce((a, l) => a + (l.debt || 0), 0);
  const committed = v.offers.filter((o) => o.open).reduce((a, o) => a + (o.available || 0), 0);
  const waiting = v.requests.filter((r) => r.live);
  const calls = open.filter((l) => l.call_deadline).length;
  const lv = v.liquidity_vault?.exists ? v.liquidity_vault : null;
  return h("div", { class: "panel mt24" }, h("div", { class: "stats", style: "grid-template-columns:repeat(4,1fr)" },
    stat("Lent out", usd(lent), `${open.length} open loan${open.length === 1 ? "" : "s"}${calls ? ` · ${calls} on margin call` : ""}`),
    stat("Ready to lend", usd(committed), `${v.offers.filter((o) => o.open).length} open offers`),
    stat("Waiting for you", String(waiting.length), waiting.length ? "borrow requests to approve" : "no requests"),
    stat("Liquidity vault", lv ? usd((lv.idle || 0) + (lv.in_defi || 0)) : "—", lv ? `${usd(lv.in_defi || 0)} earning in DeFi` : "not created")));
}

function needWallet(redraw) {
  return h("div", { class: "panel mt24" }, panelHead("Connect your lending wallet"),
    h("p", { class: "muted small mt12" }, "Your offers, the requests on them, your loans and your liquidity vault live on-chain under your wallet. Lombard never holds your keys."),
    h("div", { class: "mt16" }, btn("Connect wallet", { kind: "primary", icon: "key", onclick: (e) => run(e.currentTarget, () => connect(redraw)) })));
}

async function run(b, fn) {
  if (W.busy) return;
  W.busy = true; b?.classList.add("busy");
  try { await fn(); } catch (e) { toast(e?.message || String(e), "sale"); } finally { W.busy = false; b?.classList.remove("busy"); }
}

// ---------------------------------------------------------------- borrow requests

function requests(redraw) {
  const v = W.view;
  if (!v) return needWallet(redraw);
  const live = v.requests.filter((r) => r.live);
  const rows = live.map((r) => h("tr", null,
    h("td", null, h("div", null, `Request ${r.request_id}`), h("div", { class: "xs" }, `Vault ${short(r.vault)}`)),
    h("td", null, r.assets.map(sym).join(", "), h("div", { class: "xs" }, `Worth ${usd(r.vault_value_now)} now`)),
    h("td", { class: "r num" }, usd(r.amount), h("div", { class: "xs" }, `LTV now ${bps(r.ltv_now_bps)}`)),
    h("td", { class: "r num" }, bps(r.levels.call_bps), h("div", { class: "xs" }, `sale ${bps(r.levels.liquidation_bps)}`)),
    h("td", null, `Offer ${r.offer_id}`, h("div", { class: "xs" }, `Expires ${when(r.expires_at)}`)),
    h("td", { class: "r" }, h("div", { class: "row", style: "gap:8px;justify-content:flex-end" },
      btn("Decline", { onclick: (e) => run(e.currentTarget, async () => { await act("cancel_request", { request_id: r.request_id }); await refresh(redraw); }) }),
      btn("Approve and pay", { kind: "primary", onclick: () => approveModal(r, redraw) })))));
  return h("div", { class: "panel mt24" }, panelHead("Borrow requests", chip("info", `${live.length} waiting`)),
    rows.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Request", "Collateral", "Amount", "Margin call", "Offer", ""].map((t, i) => h("th", { class: i === 2 || i === 3 ? "r" : "" }, t)))), h("tbody", null, rows))
      : h("div", { class: "muted small mt12" }, "No requests waiting. Requests come in on your approval offers; automatic offers lend at once."),
    h("div", { class: "xs muted mt12" }, "Lombard priced each vault and signed its levels. Approving pays from your wallet; the market checks the loan is still within its margin-call level."));
}

function approveModal(r, redraw) {
  modal({ title: `Approve request ${r.request_id}`,
    body: h("div", null, h("p", null, `Your wallet pays ${usd(r.amount)} to the borrower's chosen address and the loan opens against vault ${short(r.vault)} (worth ${usd(r.vault_value_now)} now).`),
      h("p", { class: "xs muted" }, "Two transactions: allow the market to take the amount, then approve.")),
    actions: [{ label: "Cancel" }, { label: "Approve and pay", kind: "primary", run: async () => { await act("approve_request", { request_id: r.request_id, amount: r.amount }); await refresh(redraw); } }] });
}

// ---------------------------------------------------------------- sanctions screening (per lender)

// Your wallet signs a short message (no transaction, no gas). For your liquidity vault, the vault's
// owner signs. When screening is on, Lombard checks each borrower against the Chainalysis sanctions
// oracle before signing terms on your offers, and signs nothing if the check can't be made.
async function setScreening(lender, on, redraw) {
  const t = Math.floor(Date.now() / 1000);
  const msg = `Lombard Markets lender settings\nNetwork: ${NETWORK}\nLender: ${lender.toLowerCase()}\nSanctions screening: ${on ? "on" : "off"}\nIssued at: ${t}`;
  const hex = "0x" + Array.from(new TextEncoder().encode(msg), (b) => b.toString(16).padStart(2, "0")).join("");
  const signature = await eth().request({ method: "personal_sign", params: [hex, W.account] });
  await api("POST", `/lenders/${NETWORK}/${lender}/settings`, { sanctions_screening: on, issued_at: t, signature });
  toast(`Sanctions screening ${on ? "on" : "off"}`, "ok");
  await refresh(redraw);
}

function screeningPanel(redraw) {
  const rows = Object.entries(W.screen || {}).map(([a, st]) => {
    const on = !!st?.sanctions_screening;
    const isVault = a !== W.view.lender.toLowerCase();
    return h("tr", null, h("td", null, isVault ? "Liquidity vault" : "Wallet", h("div", { class: "xs" }, short(a))),
      h("td", null, chip(on ? "ok" : "info", on ? "Screening on" : "Off")),
      h("td", { class: "r" }, btn(on ? "Turn off" : "Turn on", { onclick: (e) => run(e.currentTarget, () => setScreening(a, !on, redraw)) })));
  });
  return h("div", { class: "panel mt24" }, panelHead("Sanctions screening"),
    rows.length ? h("table", { class: "table" }, h("tbody", null, rows)) : null,
    h("div", { class: "xs muted mt12" }, "Your choice, per lending address. When it is on, Lombard checks each borrower against the Chainalysis sanctions oracle before signing terms on your offers, and signs nothing if the check can't be made (Solana borrowers can't be screened on-chain yet). It is one control, not a full screening programme. Changing it takes a signature from your wallet, not a transaction."));
}

// ---------------------------------------------------------------- offers and loans

function offers(redraw) {
  const v = W.view;
  if (!v) return needWallet(redraw);
  const lvVault = v.liquidity_vault?.vault?.toLowerCase();
  const offerRows = v.offers.map((o) => {
    const fromVault = o.lender.toLowerCase() === lvVault;
    return h("tr", { class: o.open ? "click" : "", onclick: o.open ? () => offerPanel(o, fromVault, redraw) : null },
      h("td", null, h("div", null, `Offer ${o.offer_id}`), h("div", { class: "sub" }, fromVault ? "From your liquidity vault" : "From your wallet")),
      h("td", null, o.all_assets ? "Any listed share" : "Chosen shares"),
      h("td", { class: "r num" }, pct(o.rate_bps / 10_000, 2)),
      h("td", { class: "r num" }, `${o.term_days} days`),
      h("td", { class: "r num" }, o.max_ltv_bps ? bps(o.max_ltv_bps) : "Lombard's limit"),
      h("td", { class: "r num" }, `${o.available.toLocaleString("en-US")} ${o.currency}`),
      h("td", null, chip(o.open ? (o.automatic ? "ok" : "notice") : "info", o.open ? (o.automatic ? "Lends at once" : "You approve") : "Closed")),
      h("td", { class: "r" }, o.open ? h("span", { class: "rowgo" }, icon("arrow", 14)) : null));
  });
  const loanRows = v.loans.filter((l) => l.open).map((l) => h("tr", null,
    h("td", null, `Loan ${l.loan_id}`, h("div", { class: "xs" }, `Offer ${l.offer_id} · vault ${short(l.vault)}`)),
    h("td", { class: "r num" }, usd(l.debt)), h("td", { class: "r num" }, bps(l.ltv_bps)),
    h("td", { class: "r num" }, bps(l.levels.call_bps), h("div", { class: "xs" }, `sale ${bps(l.levels.liquidation_bps)}`)),
    h("td", null, l.call_deadline ? chip("sale", `Margin call to ${when(l.call_deadline)}`) : chip("ok", "Healthy"))));
  return h("div", null,
    h("div", { class: "small mt24" }, `Wallet ${short(v.lender)} · ${v.wallet_balance.toLocaleString("en-US")} ${v.currency}`),
    h("div", { class: "panel mt16" }, panelHead("Your offers", chip("info", `${v.offers.filter((o) => o.open).length} open`)),
      offerRows.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Offer", "Accepts", "Rate", "Term", "Max LTV", "Available", "Funding", ""]
        .map((t, i) => h("th", { class: i >= 2 && i <= 5 ? "r" : "" }, t)))), h("tbody", null, offerRows))
        : h("div", { class: "muted small mt12" }, "No offers yet. Post one with New offer.")),
    h("div", { class: "panel mt24" }, panelHead("Your loans", chip("info", `${loanRows.length} open`)),
      loanRows.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Loan", "Owed", "LTV", "Margin call", ""].map((t, i) => h("th", { class: i && i < 4 ? "r" : "" }, t)))), h("tbody", null, loanRows))
        : h("div", { class: "muted small mt12" }, "No open loans on your offers."),
      h("div", { class: "xs muted mt12" }, "Lombard watches every loan: it moves the levels as the market moves, sends margin calls and sells collateral past the sale level; the proceeds come straight to you.")),
    screeningPanel(redraw));
}

// One offer's actions in a side panel: add money, take some back, or close it.
function offerPanel(o, fromVault, redraw) {
  const amount = h("input", { type: "number", min: 0, step: "any", placeholder: "0" });
  const val = () => { const a = Number(amount.value); if (!(a > 0)) throw new Error("Enter an amount"); return a; };
  const done = async () => { d.close(); await refresh(redraw); };
  const d = drawer(h("div", { class: "mk-drawer" },
    h("div", { class: "dhead" }, h("h3", null, `Offer ${o.offer_id}`), h("div", { class: "sub" }, fromVault ? "Funded from your liquidity vault" : "Funded from your wallet")),
    h("div", { class: "facts" },
      h("div", null, h("span", null, "Rate"), h("strong", null, pct(o.rate_bps / 10_000, 2))),
      h("div", null, h("span", null, "Term"), h("strong", null, `${o.term_days} days`)),
      h("div", null, h("span", null, o.automatic ? "Available" : "Committed"), h("strong", null, `${o.available.toLocaleString("en-US")} ${o.currency}`)),
      h("div", null, h("span", null, "Margin-call cure"), h("strong", null, `${o.cure_hours} hours`))),
    fromVault ? h("p", { class: "small muted" }, "Lombard's allocator keeps this offer topped up from your vault's idle money. Change how much it holds from the Liquidity vault tab.")
      : h("div", null,
        h("label", { class: "mk-label" }, "Amount"), h("div", { class: "input big" }, amount, h("span", { class: "unit" }, o.currency)),
        h("div", { class: "row mt16", style: "gap:8px" },
          btn("Add to offer", { kind: "primary", onclick: (e) => run(e.currentTarget, async () => { await act("fund_offer", { offer_id: o.offer_id, amount: val() }); await done(); }) }),
          btn("Take back", { onclick: (e) => run(e.currentTarget, async () => { await act("withdraw_offer", { offer_id: o.offer_id, amount: val() }); await done(); }) }))),
    h("div", { class: "mk-split" }, h("h4", null, "Close this offer"),
      h("p", { class: "small muted" }, "No new loans. Loans already open keep running, and what's left comes back to you."),
      btn("Close offer", { onclick: (e) => run(e.currentTarget, async () => { await act("close_offer", { offer_id: o.offer_id }); await done(); }) }))));
}

function offerModal(redraw) {
  if (!W.view) { toast("Connect your wallet first", "notice"); return; }
  const lv = W.view.liquidity_vault;
  const assetSel = h("select", { multiple: true, size: Math.min(6, Object.keys(W.assets).length || 1) },
    Object.entries(W.assets).map(([a, x]) => h("option", { value: a }, x.symbol)));
  const ltv = h("input", { type: "number", min: 0, max: 95, step: 1, placeholder: "Lombard's" });
  const rate = h("input", { type: "number", min: 0, step: 0.1, value: 11 });
  const term = h("input", { type: "number", min: 1, step: 1, value: 90 });
  const cure = h("input", { type: "number", min: 1, step: 1, value: 24 });
  const amount = h("input", { type: "number", min: 0, value: 50000 });
  let mode = "automatic";
  const modes = [{ value: "automatic", label: "From my wallet now" }, { value: "approval", label: "I approve each loan" }];
  if (lv?.exists) modes.push({ value: "vault", label: "From my liquidity vault" });
  const seg = segmented(modes, mode, (v) => { mode = v; });
  const f = (l, el, hint) => h("div", { class: "field mt12" }, h("label", null, l), h("div", { class: "input" }, el), hint ? h("div", { class: "xs mt8" }, hint) : null);
  modal({ title: "New offer",
    body: h("div", null, f("Assets", assetSel, "None selected: all markets Lombard covers"), f("Max LTV (%)", ltv, "Blank: whatever Lombard allows"), f("Rate (% a year)", rate),
      f("Term (days)", term), f("Margin-call cure window (hours)", cure), f(`Amount (${W.view.currency})`, amount),
      h("div", { class: "field mt12" }, h("label", null, "Funding"), seg,
        h("div", { class: "xs mt8" }, "From your wallet: pre-funded, lends at once. Approve each loan: you keep your cash and pay as you approve. From your liquidity vault: lends at once from it."))),
    actions: [{ label: "Cancel" }, { label: "Post the offer", kind: "primary", run: async () => {
      const p = { assets: [...assetSel.selectedOptions].map((o) => o.value), max_ltv_bps: ltv.value === "" ? 0 : Math.round(Number(ltv.value) * 100),
        rate_bps: Math.round(Number(rate.value) * 100), term_days: Number(term.value), cure_hours: Number(cure.value), amount: Number(amount.value) };
      if (mode === "vault") await act("vault_post_offer", { ...p, vault: lv.vault });
      else await act("post_offer", { ...p, automatic: mode === "automatic" });
      await refresh(redraw);
    } }] });
}

// ---------------------------------------------------------------- Solana (devnet)

const SOL_NET = "solana-devnet";
const phantom = () => window.phantom?.solana || window.solana || null;
const SW = { key: null, offers: [] };

async function solConnect(redraw) {
  const p = phantom();
  if (!p) { toast("No Solana wallet found", "sale", "Install a Solana wallet such as Phantom, then reload."); return; }
  const r = await p.connect();
  SW.key = (r?.publicKey || p.publicKey).toString();
  await solRefresh(redraw);
}

async function solRefresh(redraw) {
  SW.offers = (await api("GET", `/offers/${SOL_NET}`).catch(() => ({ offers: [] }))).offers.filter((o) => !SW.key || o.lender === SW.key);
  redraw();
}

async function solAct(action, params, redraw) {
  const r = await api("POST", `/tx/${SOL_NET}`, { action, params: { lender: SW.key, ...params } });
  const res = await phantom().request({ method: "signAndSendTransaction", params: { message: r.transaction.message_base58 } });
  toast("Sent", "ok", short(res?.signature || ""));
  await new Promise((x) => setTimeout(x, 4000));
  await solRefresh(redraw);
}

function solana(redraw) {
  if (!SW.key) {
    return h("div", { class: "panel mt24" }, panelHead("Lend on Solana", chip("info", "Solana devnet")),
      h("p", { class: "muted small mt12" }, "Offers on Solana are funded into the market's escrow and lend at once; repayments and sale proceeds come straight to your wallet."),
      h("div", { class: "mt16" }, btn("Connect a Solana wallet", { kind: "primary", onclick: (e) => run(e.currentTarget, () => solConnect(redraw)) })));
  }
  const amount = h("input", { type: "number", min: 0, value: 10000 });
  const rate = h("input", { type: "number", min: 0, step: 0.1, value: 11 });
  const term = h("input", { type: "number", min: 1, value: 90 });
  const cure = h("input", { type: "number", min: 1, value: 24 });
  const f = (l, el) => h("div", { class: "field mt12" }, h("label", null, l), h("div", { class: "input" }, el));
  const cards = SW.offers.map((o) => {
    const amt = h("input", { type: "number", min: 0, step: "any", placeholder: "Amount" });
    return h("div", { class: "panel" }, panelHead(short(o.offer), chip(o.open ? "ok" : "info", o.open ? "Automatic" : "Closed")),
      h("div", { class: "small mt12" }, `${o.available.toLocaleString("en-US")} ${o.currency} available · ${pct(o.rate_bps / 10_000, 1)} · ${o.term_days} d · cure ${o.cure_hours} h`),
      h("div", { class: "row mt12", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, amt),
        btn("Take back", { onclick: (e) => run(e.currentTarget, () => solAct("withdraw_offer", { offer: o.offer, amount: Number(amt.value) }, redraw)) })));
  });
  return h("div", { class: "grid mt24", style: "grid-template-columns:1fr 1fr;gap:24px;align-items:start" },
    h("div", null, cards.length ? h("div", { style: "display:grid;gap:16px" }, cards) : h("div", { class: "panel muted small" }, "No Solana offers from this wallet yet.")),
    h("div", { class: "panel" }, panelHead("New Solana offer", chip("info", short(SW.key))),
      f("Amount (tUSD)", amount), f("Rate (% a year)", rate), f("Term (days)", term), f("Margin-call cure window (hours)", cure),
      h("div", { class: "mt16" }, btn("Post and fund", { kind: "primary", onclick: (e) => run(e.currentTarget, () => solAct("post_offer",
        { amount: Number(amount.value), rate_bps: Math.round(Number(rate.value) * 100), term_days: Number(term.value), cure_hours: Number(cure.value) }, redraw)) })),
      h("div", { class: "xs muted mt8" }, "Set your Solana wallet to devnet. Lombard prices each Solana vault and signs the terms; the program checks them.")));
}

// ---------------------------------------------------------------- liquidity vault

function liquidity(redraw) {
  const v = W.view;
  if (!v) return needWallet(redraw);
  const lv = v.liquidity_vault;
  if (!lv) return h("div", { class: "panel mt24 muted small" }, "Liquidity vaults are not on this network yet.");
  if (!lv.exists) {
    return h("div", { class: "panel mt24" }, panelHead("Your liquidity vault", chip("info", "Not created yet")),
      h("p", { class: "small mt12" }, `Its address will be ${lv.vault}.`),
      h("p", { class: "muted small" }, "Pre-fund it and Lombard lends from it at once within the rules you set. Only your wallet can take money out; Lombard's allocator can only move money between the vault and the places you allow."),
      h("div", { class: "mt16" }, btn("Create my liquidity vault", { kind: "primary", onclick: (e) => run(e.currentTarget, async () => { await sendAll([lv.create_tx]); await refresh(redraw); }) })));
  }
  const amt = h("input", { type: "number", min: 0, step: "any", placeholder: "Amount" });
  const val = () => { const a = Number(amt.value); if (!(a > 0)) throw new Error("Enter an amount"); return a; };
  const cap = h("input", { type: "number", min: 0, step: "any", value: lv.defi_cap });
  const lltv = h("input", { type: "number", min: 0, max: 100, step: 0.5, value: Math.round(lv.max_lltv * 1000) / 10 });
  const mterm = h("input", { type: "number", min: 0, step: 1, value: Math.round(lv.max_term_days) });
  const f = (l, el) => h("div", { class: "field mt12" }, h("label", null, l), h("div", { class: "input" }, el));
  return h("div", { class: "grid mt24", style: "grid-template-columns:1fr 1fr;gap:24px;align-items:start" },
    h("div", { class: "panel" }, panelHead("Your liquidity vault", chip("ok", "Active")),
      h("div", { class: "mono small mt12", style: "word-break:break-all" }, lv.vault),
      h("div", { class: "stats mt16", style: "grid-template-columns:repeat(3,1fr)" },
        ...[["Idle", usd(lv.idle)], ["In DeFi", usd(lv.in_defi)], ["Allocator", lv.allocator === "0x0000000000000000000000000000000000000000" ? "None" : short(lv.allocator)]]
          .map(([a, b]) => h("div", null, h("div", { class: "overline" }, a), h("div", { class: "num", style: "font-size:18px" }, b)))),
      h("div", { class: "row mt16", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, amt),
        btn("Send in", { onclick: (e) => run(e.currentTarget, async () => { await act("vault_deposit", { vault: lv.vault, amount: val() }); await refresh(redraw); }) }),
        btn("Take out", { onclick: (e) => run(e.currentTarget, async () => { await act("vault_withdraw", { vault: lv.vault, amount: val(), to: W.account }); await refresh(redraw); }) })),
      h("div", { class: "xs muted mt8" }, "Taking out sends to your wallet. Only you can take money out.")),
    h("div", { class: "panel" }, panelHead("Rules", lv.lombard_market_allowed ? chip("ok", "Lends through Lombard") : chip("notice", "Not lending yet")),
      f("Most that may sit in DeFi (Aave, Morpho)", cap), f("Riskiest DeFi market allowed (max LLTV, %)", lltv), f("Longest fixed term allowed (days)", mterm),
      h("div", { class: "mt16" }, btn("Save rules", { kind: "primary", onclick: (e) => run(e.currentTarget, async () => {
        await act("vault_rules", { vault: lv.vault, defi_cap: Number(cap.value), max_lltv: Number(lltv.value) / 100, max_term_days: Number(mterm.value) });
        await refresh(redraw);
      }) })),
      h("div", { class: "xs muted mt8" }, "Then post an offer from the vault with New offer. DeFi venues and collateral need your approval too; Lombard never adds them for you.")));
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
        h("td", null, h("div", { class: "row", style: "gap:10px;align-items:center" }, mark("/markets/v1/icons/protocol/morpho", "Morpho", 26),
          h("div", null, h("div", null, "DeFi borrower"), h("div", { class: "sub row", style: "gap:5px;align-items:center" },
            CHAINS[q.chain_id] ? mark(`/markets/v1/icons/chain/${CHAINS[q.chain_id]}`, q.chain, 13) : null, `${q.protocol} on ${q.chain}`)))),
        h("td", null, (q.collaterals || []).map(short).join(", ") || "—"),
        h("td", null, short(q.loan_token)),
        h("td", null, q.maturity ? new Date(Number(q.maturity) * 1000).toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" }) : "—"),
        h("td", { class: "xs" }, terms(q.offer)),
        h("td", { class: "xs" }, "Lombard's view: not assessed yet")));
      box.replaceChildren(panelHead("DeFi borrowers", h("span", { class: "row", style: "gap:8px;align-items:center" }, mark("/markets/v1/icons/protocol/morpho", "Morpho", 18), chip("info", "Live from Morpho Midnight"))),
        rows.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Borrower", "Collateral", "Loan token", "Maturity", "Their terms", ""].map((t) => h("th", null, t)))), h("tbody", null, rows))
          : h("div", { class: "muted small mt12" }, d.error ? `Couldn't read Morpho right now: ${d.error}` : "No open DeFi borrow requests right now."),
        h("div", { class: "xs muted mt12" }, "Borrowers' open requests on Morpho Midnight (fixed rate, fixed maturity). Filling one from your liquidity vault comes next; Lombard prices these assets as its coverage grows."));
    })
    .catch((e) => box.replaceChildren(panelHead("DeFi borrowers"), h("div", { class: "muted small mt12" }, e.message)));
  return box;
}

/** Lombard^MARKETS: the Lombard lockup with MARKETS in the blue accent. */
export function marketsLockup() {
  return h("div", { class: "lockup markets" }, h("div", { class: "mark" }, "L"),
    h("div", { class: "wordmark" }, "Lombard", h("sup", { class: "mk" }, "MARKETS")));
}

export async function mount(root, params, ctx) {
  const wm = document.querySelector(".lockup .wordmark");
  if (wm && !wm.querySelector(".mk")) { const mk = h("sup", { class: "mk" }, "MARKETS"); wm.append(mk); ctx.onLeave(() => mk.remove()); }
  let tab = ["offers", "defi", "vault", "solana"].includes(params[0]) ? params[0] : "requests";
  const body = h("div");
  const draw = () => body.replaceChildren(summary() || "", tab === "requests" ? requests(draw) : tab === "defi" ? defiBorrowers() : tab === "vault" ? liquidity(draw)
    : tab === "solana" ? solana(draw) : offers(draw));
  const seg = segmented([{ value: "requests", label: "Borrow requests" }, { value: "offers", label: "Your offers" }, { value: "vault", label: "Liquidity vault" },
    { value: "defi", label: "DeFi borrowers" }, { value: "solana", label: "Solana" }], tab, (v) => { tab = v; draw(); });
  const walletBtn = btn("Connect wallet", { icon: "key", onclick: (e) => run(e.currentTarget, () => connect(draw)) });
  root.append(stagger(h("div", null,
    pageHead("Markets", [chip("info", "Robinhood Chain testnet · test tokens")], [walletBtn, btn("New offer", { kind: "primary", icon: "plus", onclick: () => offerModal(draw) })]),
    h("div", { class: "mt16" }, seg), body)));
  if (eth()) {
    const accts = await eth().request({ method: "eth_accounts" }).catch(() => []);
    if (accts?.[0]) { W.account = accts[0]; walletBtn.querySelector("span").textContent = short(W.account); }
  }
  await refresh(draw).catch(() => draw());
}
