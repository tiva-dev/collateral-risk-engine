// markets.<domain>: the borrower side of Lombard Markets, live on a test network (11 Dec 2026).
// Connect a wallet -> your vault (send tokenized stocks to it from any exchange or wallet) ->
// borrow from an open offer with terms Lombard signs -> watch the loan, repay. The wallet signs
// and sends every transaction; the API hands it ready-made ones (/markets/v1).
import { h, icon, money, pct, chip, toast, stagger } from "./ui.js";
import { marketsLockup } from "./views/markets.js";

const NETWORK = "robinhood-testnet-v2";
const CHAIN = {
  chainId: "0xb626", chainName: "Robinhood Chain Testnet", nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
  rpcUrls: ["https://rpc.testnet.chain.robinhood.com"], blockExplorerUrls: ["https://explorer.testnet.chain.robinhood.com"],
};
const EXPLORER = CHAIN.blockExplorerUrls[0];
const app = document.getElementById("app");
const eth = window.ethereum || null;
const S = { account: null, vault: null, offers: [], defi: null, sol: null, solVault: null, busy: false };
const SOLANA_NETWORK = "solana-devnet";
const phantom = () => window.phantom?.solana || (window.solana?.isPhantom ? window.solana : null) || window.solana || null;

const short = (a) => (a ? `${a.slice(0, 6)}…${a.slice(-4)}` : "");
const usd = (v) => money(v, "USD");
const bps = (b) => pct(b / 10_000, 1);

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

async function onChain() {
  try {
    await eth.request({ method: "wallet_switchEthereumChain", params: [{ chainId: CHAIN.chainId }] });
  } catch (e) {
    if (e && (e.code === 4902 || /Unrecognized|not been added/i.test(e.message || ""))) {
      await eth.request({ method: "wallet_addEthereumChain", params: [CHAIN] });
    } else throw e;
  }
}

async function send(tx) {
  await onChain();
  const hash = await eth.request({ method: "eth_sendTransaction", params: [{ from: S.account, to: tx.to, data: tx.data, value: tx.value || "0x0" }] });
  toast(`${tx.label}: sent`, "info", short(hash));
  for (let i = 0; i < 90; i++) {                       // wait up to ~3 minutes for it to be mined
    const rc = await eth.request({ method: "eth_getTransactionReceipt", params: [hash] }).catch(() => null);
    if (rc) {
      if (rc.status !== "0x1") throw new Error(`${tx.label} failed on-chain (${short(hash)})`);
      toast(`${tx.label}: done`, "ok", short(hash));
      return hash;
    }
    await new Promise((res) => setTimeout(res, 2000));
  }
  throw new Error(`${tx.label} not mined yet; check ${EXPLORER}/tx/${hash}`);
}

async function guard(btn, fn) {
  if (S.busy) return;
  S.busy = true; btn?.classList.add("busy");
  try { await fn(); } catch (e) { toast(e?.message || String(e), "sale"); } finally { S.busy = false; btn?.classList.remove("busy"); }
}

async function connect() {
  if (!eth) { toast("No browser wallet found", "sale", "Install a wallet such as MetaMask or Rabby, then reload."); return; }
  const [a] = await eth.request({ method: "eth_requestAccounts" });
  S.account = a;
  await onChain().catch(() => toast("Switch your wallet to Robinhood Chain testnet", "notice"));
  eth.on?.("accountsChanged", (xs) => { S.account = xs[0] || null; load(); });
  await load();
}

async function load() {
  draw();
  const [offers, vault] = await Promise.all([
    api("GET", `/offers/${NETWORK}`).then((r) => r.offers).catch((e) => { toast(e.message, "sale"); return []; }),
    S.account ? api("GET", `/vaults/${NETWORK}/${S.account}`).catch((e) => { toast(e.message, "sale"); return null; }) : null,
  ]);
  S.offers = offers; S.vault = vault;
  draw();
  const syms = (vault?.holdings || []).map((x) => x.symbol).join(",");
  S.defi = await api("GET", `/defi/markets?limit=8${syms ? `&collateral=${encodeURIComponent(syms)}` : "&collateral=TSLA,NVDA,AAPL,BTC,ETH"}`).catch((e) => ({ error: e.message }));
  draw();
}

// ---------------------------------------------------------------- borrow

async function borrow(offer, amount, receiver, btn, out) {
  await guard(btn, async () => {
    const v = S.vault;
    if (!v?.holdings?.length) throw new Error("Your vault holds nothing yet");
    out.replaceChildren(h("div", { class: "muted small" }, "Lombard is pricing your vault…"));
    const q = await api("POST", `/terms/${NETWORK}`, { borrower: S.account, offer_id: offer.offer_id, assets: v.holdings.map((x) => x.token),
      amount: String(Math.round(amount * 1e6)) });
    let r;
    for (let i = 0; i < 120; i++) {
      await new Promise((res) => setTimeout(res, 3000));
      r = await api("GET", `${q.poll}?receiver=${encodeURIComponent(receiver || S.account)}`.replace("/markets/v1", ""));
      if (r.status === "succeeded" || r.status === "failed") break;
    }
    const res = r?.result || {};
    if (r?.status !== "succeeded") throw new Error(r?.error || "Lombard did not finish pricing; try again");
    const lv = res.levels || {};
    out.replaceChildren(h("div", { class: "panel inset" },
      h("div", { class: "row", style: "justify-content:space-between" }, h("div", null, "Lombard's view"), chip(res.outcome === "SIGNED" ? "ok" : "notice", res.outcome === "SIGNED" ? "Approved" : "Not approved")),
      h("div", { class: "small mt8" }, `Vault value ${usd(res.collateral_value)} · up to ${usd(res.approved_amount)} (${bps(res.max_ltv_bps)})`),
      lv.call_bps ? h("div", { class: "xs muted mt4" }, `Margin call past ${bps(lv.call_bps)} LTV · sale past ${bps(lv.liquidation_bps)} · a sale brings it back to ${bps(lv.target_bps)}`) : null,
      res.reason ? h("div", { class: "xs mt8" }, res.reason) : null));
    if (res.outcome !== "SIGNED" || !r.borrow_tx) return;
    await send(r.borrow_tx);
    await load();
  });
}

// ---------------------------------------------------------------- views

function vaultPanel() {
  const v = S.vault;
  if (!S.account) return h("div", { class: "panel" }, h("div", { class: "overline" }, "Your vault"),
    h("p", { class: "muted small mt12" }, "Connect a wallet to see your vault. Your vault is yours: Lombard's keys can't move what's in it. Lombard can only sell collateral from it if the loan goes past its sale level."),
    solanaBlock());
  if (!v) return h("div", { class: "panel" }, h("div", { class: "overline" }, "Your vault"), h("div", { class: "sk line mt12" }));
  const copy = h("button", { class: "iconbtn", "aria-label": "Copy address", onclick: () => { navigator.clipboard?.writeText(v.vault); toast("Vault address copied", "ok"); } }, icon("copy", 14));
  const create = h("button", { class: "btn" }, h("span", null, "Create vault"));
  create.onclick = () => guard(create, async () => { await send(v.create_tx); await load(); });
  return h("div", { class: "panel" },
    h("div", { class: "row", style: "justify-content:space-between;align-items:center" }, h("div", { class: "overline" }, "Your vault"),
      v.exists ? chip("ok", "Active") : chip("info", "Not created yet")),
    h("div", { class: "mt12 xs muted" }, "EVM address (Robinhood Chain testnet)"),
    h("div", { class: "row mono", style: "gap:8px;align-items:center;word-break:break-all" }, h("span", null, v.vault), copy),

    h("div", { class: "banner notice mt12 xs" }, "Send tokens to this address on Robinhood Chain testnet only. Tokens sent on another network won't arrive in this vault."),
    v.exists ? null : h("div", { class: "mt12 small" }, "You can send tokens before the vault exists; create it to borrow. ", create),
    h("div", { class: "mt16" }, v.holdings.length ? h("table", { class: "table" }, h("tbody", null, v.holdings.map((x) => h("tr", null,
      h("td", null, x.symbol), h("td", { class: "r num" }, x.amount.toLocaleString("en-US", { maximumFractionDigits: 6 })), h("td", { class: "r num" }, usd(x.value))))))
      : h("div", { class: "muted small" }, "Nothing here yet. Withdraw tokenized stocks to this address from your exchange or wallet.")),
    v.holdings.length ? h("div", { class: "row mt8", style: "justify-content:space-between" }, h("span", { class: "muted small" }, "Value at Lombard's prices"), h("span", { class: "num" }, usd(v.value))) : null,
    solanaBlock());
}

// The vault's Solana address (one vault, two addresses: EVM and Solana). Solana devnet, read-only
// on this page for now; Solana borrowing from the page comes next.
async function connectSolana() {
  const p = phantom();
  if (!p) { toast("No Solana wallet found", "sale", "Install a Solana wallet such as Phantom, then reload."); return; }
  const r = await p.connect();
  S.sol = (r?.publicKey || p.publicKey).toString();
  S.solVault = await api("GET", `/vaults/${SOLANA_NETWORK}/${S.sol}`).catch((e) => { toast(e.message, "sale"); return null; });
  draw();
}

async function solSend(tx, label) {
  const p = phantom();
  if (!p) throw new Error("No Solana wallet found");
  const r = await p.request({ method: "signAndSendTransaction", params: { message: tx.message_base58 } });
  toast(`${label}: sent`, "ok", short(r?.signature || ""));
  return r?.signature;
}

async function solBorrow(amount, btn, out) {
  await guard(btn, async () => {
    const v = S.solVault;
    const mints = (v?.holdings || []).filter((x) => x.listed && x.amount > 0).map((x) => x.mint);
    if (!mints.length) throw new Error("Your Solana vault holds no listed token yet");
    out.replaceChildren(h("div", { class: "muted small" }, "Lombard is pricing your Solana vault…"));
    const q = await api("POST", `/terms/${SOLANA_NETWORK}`, { borrower: S.sol, assets: mints, amount: String(Math.round(amount * 1e6)) });
    let r;
    for (let i = 0; i < 120; i++) {
      await new Promise((res) => setTimeout(res, 3000));
      r = await api("GET", q.poll.replace("/markets/v1", ""));
      if (r.status === "succeeded" || r.status === "failed") break;
    }
    const res = r?.result || {};
    if (r?.status !== "succeeded") throw new Error(r?.error || "Lombard did not finish pricing; try again");
    const lv = res.levels || {};
    out.replaceChildren(h("div", { class: "small" }, `Vault value ${usd(res.collateral_value)} · up to ${usd(res.approved_amount)}`),
      lv.call_bps ? h("div", { class: "xs muted mt4" }, `Margin call past ${bps(lv.call_bps)} · sale past ${bps(lv.liquidation_bps)} · a sale brings it back to ${bps(lv.target_bps)}`) : null,
      res.reason ? h("div", { class: "xs mt4" }, res.reason) : null);
    if (res.outcome !== "SIGNED" || !r.transaction) return;
    await solSend(r.transaction, "Borrow");
    await new Promise((res) => setTimeout(res, 4000));
    S.solVault = await api("GET", `/vaults/${SOLANA_NETWORK}/${S.sol}`).catch(() => S.solVault);
    draw();
  });
}

async function solRepay(amount, btn) {
  await guard(btn, async () => {
    const r = await api("POST", `/solana/repay/${SOLANA_NETWORK}`, { owner: S.sol, amount });
    await solSend(r.transaction, "Repay");
    await new Promise((res) => setTimeout(res, 4000));
    S.solVault = await api("GET", `/vaults/${SOLANA_NETWORK}/${S.sol}`).catch(() => S.solVault);
    draw();
  });
}

function solanaLoan(v) {
  if (v.loan) {
    const l = v.loan, lv = l.levels;
    const amt = h("input", { type: "number", min: 0, step: "any", value: Math.ceil(l.debt * 100) / 100 });
    const pay = h("button", { class: "btn primary" }, h("span", null, "Repay"));
    pay.onclick = () => solRepay(Number(amt.value), pay);
    return h("div", { class: "mt12" },
      h("div", { class: "row", style: "justify-content:space-between" }, h("span", { class: "small" }, "Solana loan · owed"), h("span", { class: "num" }, usd(l.debt))),
      h("div", { class: "xs muted mt4" }, `Margin call past ${bps(lv.call_bps)} · sale past ${bps(lv.liquidation_bps)} · a sale brings it back to ${bps(lv.target_bps)}`),
      l.margin_call_deadline ? h("div", { class: "banner sale mt8 small" }, `Margin call: add to your Solana vault or repay by ${new Date(l.margin_call_deadline * 1000).toLocaleString()}.`) : null,
      h("div", { class: "row mt8", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, amt), pay),
      solTakeBack(v));
  }
  const amount = h("input", { type: "number", min: 0, step: "any", placeholder: "Amount (tUSD)" });
  const out = h("div", { class: "mt8" });
  const go = h("button", { class: "btn primary" }, h("span", null, "Borrow on Solana"));
  go.onclick = () => { const a = Number(amount.value); if (!(a > 0)) { toast("Enter an amount", "notice"); return; } solBorrow(a, go, out); };
  return h("div", { class: "mt12" }, h("div", { class: "row", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, amount), go), out,
    h("div", { class: "xs muted mt4" }, "Set your Solana wallet to devnet. Lombard prices the Solana vault and signs the terms; your wallet signs and sends."));
}

function solTakeBack(v) {
  const hs = (v.holdings || []).filter((x) => x.listed && x.amount > 0);
  if (!hs.length) return null;
  const asset = h("select", null, hs.map((x) => h("option", { value: x.mint }, `${x.symbol} (${x.amount})`)));
  const qty = h("input", { type: "number", min: 0, step: "any", placeholder: "Shares" });
  const out = h("div", { class: "xs mt8" });
  const go = h("button", { class: "btn" }, h("span", null, "Take back"));
  go.onclick = () => guard(go, async () => {
    const x = hs.find((y) => y.mint === asset.value);
    const q = Number(qty.value);
    if (!(q > 0)) throw new Error("Enter how many");
    const job = await api("POST", `/withdrawals/${SOLANA_NETWORK}`, { owner: S.sol, asset: x.mint, amount: String(Math.round(q * 10 ** x.decimals)) });
    out.textContent = "Lombard is checking what would remain…";
    let r;
    for (let i = 0; i < 120; i++) {
      await new Promise((res) => setTimeout(res, 3000));
      r = await api("GET", job.poll.replace("/markets/v1", ""));
      if (r.status === "succeeded" || r.status === "failed") break;
    }
    const res = r?.result || {};
    out.textContent = res.outcome === "SIGNED" ? `Approved: LTV after ${pct(res.ltv_after || 0, 1)}.` : (res.reason || r?.error || "Not approved");
    if (res.outcome === "SIGNED" && r.transaction) {
      await solSend(r.transaction, "Take back");
      await new Promise((res2) => setTimeout(res2, 4000));
      S.solVault = await api("GET", `/vaults/${SOLANA_NETWORK}/${S.sol}`).catch(() => S.solVault);
      draw();
    }
  });
  return h("div", { class: "field mt12" }, h("label", null, "Take part back (to your Solana wallet)"),
    h("div", { class: "row", style: "gap:8px" }, h("div", { class: "input", style: "flex:2" }, asset), h("div", { class: "input", style: "flex:1" }, qty), go), out);
}

function solanaBlock() {
  const btn = h("button", { class: "btn" }, h("span", null, S.sol ? `Solana ${short(S.sol)}` : "Connect a Solana wallet"));
  btn.onclick = () => guard(btn, connectSolana);
  const v = S.solVault;
  return h("div", { class: "mt16", style: "border-top:1px solid var(--line);padding-top:16px" },
    h("div", { class: "row", style: "justify-content:space-between;align-items:center" }, h("div", { class: "xs muted" }, "Solana address (Solana devnet)"), btn),
    v ? h("div", null,
      h("div", { class: "row mono mt8", style: "gap:8px;align-items:center;word-break:break-all" }, h("span", null, v.vault),
        h("button", { class: "iconbtn", "aria-label": "Copy Solana address", onclick: () => { navigator.clipboard?.writeText(v.vault); toast("Solana vault address copied", "ok"); } }, icon("copy", 14))),
      h("div", { class: "banner notice mt8 xs" }, "Send tokens to this address on Solana devnet only. Wallets that ask for the owner should use this address; the tokens land in its token accounts."),
      v.holdings.length ? h("table", { class: "table mt8" }, h("tbody", null, v.holdings.map((x) => h("tr", null,
        h("td", null, x.symbol || short(x.mint)), h("td", { class: "r num" }, x.amount.toLocaleString("en-US", { maximumFractionDigits: 6 })),
        h("td", { class: "r xs muted" }, x.listed ? "listed" : "not listed")))))
        : h("div", { class: "muted small mt8" }, "Nothing on the Solana side yet."),
      solanaLoan(v))
      : h("div", { class: "muted small mt8" }, "Connect a Solana wallet to see this vault's Solana address."));
}

function loanPanel() {
  const l = S.vault?.loan;
  if (!l) return null;
  const amt = h("input", { type: "number", min: 0, step: "any", value: Math.ceil(l.debt * 100) / 100 });
  const pay = h("button", { class: "btn primary" }, h("span", null, "Repay"));
  pay.onclick = () => guard(pay, async () => {
    const r = await api("POST", `/repay/${NETWORK}`, { loan_id: l.loan_id, amount: Number(amt.value) });
    for (const tx of r.transactions) await send(tx);
    await load();
  });
  const lv = l.levels, w = (b) => `${Math.min(100, b / 100)}%`;
  return h("div", { class: "panel" },
    h("div", { class: "row", style: "justify-content:space-between;align-items:center" }, h("div", { class: "overline" }, `Your loan #${l.loan_id}`),
      l.margin_call_deadline ? chip("sale", "Margin call") : chip("ok", "Healthy")),
    h("div", { class: "row mt12", style: "justify-content:space-between" }, h("span", { class: "muted small" }, "Owed"), h("span", { class: "num" }, usd(l.debt))),
    h("div", { class: "row mt4", style: "justify-content:space-between" }, h("span", { class: "muted small" }, "Loan-to-value"), h("span", { class: "num" }, bps(l.ltv_bps))),
    h("div", { class: "ltvbar mt12", style: "position:relative;height:8px;border-radius:4px;background:var(--line)" },
      h("div", { style: `position:absolute;left:0;top:0;bottom:0;width:${w(l.ltv_bps)};border-radius:4px;background:var(--champ)` }),
      h("div", { title: "Margin call", style: `position:absolute;left:${w(lv.call_bps)};top:-4px;bottom:-4px;width:2px;background:var(--call)` }),
      h("div", { title: "Sale", style: `position:absolute;left:${w(lv.liquidation_bps)};top:-4px;bottom:-4px;width:2px;background:var(--sale)` })),
    h("div", { class: "xs muted mt8" }, `Margin call past ${bps(lv.call_bps)} · sale past ${bps(lv.liquidation_bps)} · a sale brings it back to ${bps(lv.target_bps)}. Lombard moves these levels as the market moves.`),
    l.margin_call_deadline ? h("div", { class: "banner sale mt12 small" }, `Add collateral to your vault or repay part of the loan by ${new Date(l.margin_call_deadline * 1000).toLocaleString()}.`) : null,
    h("div", { class: "field mt16" }, h("label", null, "Repay (tUSD)"), h("div", { class: "row", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, amt), pay)),
    takeBack(l));
}

// Part of the collateral back while the loan stays open: Lombard checks what remains, signs, and
// the market re-checks after the tokens move. Only to your wallet or an address you saved.
function takeBack(l) {
  const hs = S.vault?.holdings || [];
  if (!hs.length) return null;
  const asset = h("select", null, hs.map((x) => h("option", { value: x.token }, `${x.symbol} (${x.amount.toLocaleString("en-US", { maximumFractionDigits: 6 })})`)));
  const qty = h("input", { type: "number", min: 0, step: "any", placeholder: "Shares" });
  const to = h("input", { type: "text", placeholder: "To (default: your wallet)", spellcheck: false });
  const out = h("div", { class: "xs mt8" });
  const go = h("button", { class: "btn" }, h("span", null, "Ask Lombard"));
  go.onclick = () => guard(go, async () => {
    const x = hs.find((y) => y.token === asset.value);
    const q = Number(qty.value);
    if (!(q > 0)) throw new Error("Enter how many");
    const raw = BigInt(Math.round(q * 1e6)) * 10n ** BigInt(Math.max(0, x.decimals - 6));
    const job = await api("POST", `/withdrawals/${NETWORK}`, { loan_id: l.loan_id, asset: x.token, amount: raw.toString() });
    out.textContent = "Lombard is checking what would remain…";
    const dest = to.value.trim() || S.account;
    let r;
    for (let i = 0; i < 120; i++) {
      await new Promise((res) => setTimeout(res, 3000));
      r = await api("GET", `${job.poll.replace("/markets/v1", "")}?to=${encodeURIComponent(dest)}`);
      if (r.status === "succeeded" || r.status === "failed") break;
    }
    const res = r?.result || {};
    out.textContent = res.outcome === "SIGNED" ? `Approved: LTV after ${pct(res.ltv_after || 0, 1)} (Lombard's limit ${bps(res.max_ltv_bps)}).` : (res.reason || r?.error || "Not approved");
    if (res.outcome === "SIGNED" && r.withdraw_tx) { await send(r.withdraw_tx); await load(); }
  });
  const save = h("button", { class: "btn" }, h("span", null, "Save address"));
  save.onclick = () => guard(save, async () => {
    const a = to.value.trim();
    if (!/^0x[0-9a-fA-F]{40}$/.test(a)) throw new Error("Enter an address to save");
    const r = await api("POST", `/vaults/${NETWORK}/${S.account}/saved-address`, { address: a, allowed: true });
    for (const tx of r.transactions) await send(tx);
  });
  return h("div", { class: "field mt16" }, h("label", null, "Take part of the collateral back"),
    h("div", { class: "row", style: "gap:8px" }, h("div", { class: "input", style: "flex:2" }, asset), h("div", { class: "input", style: "flex:1" }, qty)),
    h("div", { class: "row mt8", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, to), save, go), out);
}

function offersPanel() {
  const v = S.vault;
  const rows = S.offers.map((o) => {
    const amount = h("input", { type: "number", min: 0, step: "any", placeholder: "Amount" });
    const to = h("input", { type: "text", placeholder: "Pay to (default: your wallet)", spellcheck: false });
    const out = h("div", { class: "mt8" });
    const go = h("button", { class: "btn primary" }, h("span", null, o.automatic ? "Borrow" : "Request"));
    const blocked = !S.account ? "Connect a wallet first" : !v?.exists ? "Create your vault first" : !v.holdings.length ? "Your vault holds nothing yet" : v.loan ? "Your vault already has a loan" : "";
    go.disabled = !!blocked; go.title = blocked;
    go.onclick = () => { const a = Number(amount.value); if (!(a > 0)) { toast("Enter an amount", "notice"); return; } borrow(o, a, to.value.trim() || null, go, out); };
    return h("div", { class: "offer mt16", style: "border-top:1px solid var(--line);padding-top:16px" },
      h("div", { class: "row", style: "justify-content:space-between" },
        h("div", null, h("div", null, `Lender ${short(o.lender)}`), h("div", { class: "xs muted" }, `${o.all_assets ? "All markets" : "Chosen assets"} · ${o.automatic ? "pays at once" : "lender approves"} · ${o.currency}`)),
        h("div", { class: "r" }, h("div", { class: "num" }, `${(o.rate_bps / 100).toFixed(2)}% a year`), h("div", { class: "xs muted" }, `${o.term_days} days · ${o.available.toLocaleString("en-US")} ${o.currency} available`))),
      h("div", { class: "row mt12", style: "gap:8px" }, h("div", { class: "input", style: "flex:1" }, amount), h("div", { class: "input", style: "flex:2" }, to), go), out);
  });
  return h("div", { class: "panel" }, h("div", { class: "overline" }, "Offers"),
    rows.length ? rows : h("div", { class: "muted small mt12" }, "No open offers right now."),
    h("div", { class: "xs muted mt16" }, "Lombard prices what your vault holds and signs the terms; the market contract checks them. On the test network, only invited wallets can borrow."));
}

// The vault's own position on a Morpho or Aave market on this chain: the vault checks the protocol
// is on Lombard's list, that the collateral is not pledged to a Lombard loan, and that borrowed money
// goes to a saved address. A Morpho loan can also move to Lombard in one transaction.
function vaultDefi(m) {
  const hs = S.vault?.holdings || [];
  const held = hs.find((x) => x.token.toLowerCase() === String(m.collateral_address).toLowerCase());
  const coll = h("input", { type: "number", min: 0, step: "any", placeholder: `${m.collateral} to put in` });
  const amt = h("input", { type: "number", min: 0, step: "any", placeholder: `${m.loan} to borrow` });
  const out = h("div", { class: "xs mt8" });
  const raw = (q, dec) => (BigInt(Math.round(q * 1e6)) * 10n ** BigInt(Math.max(0, dec - 6)) / 10n ** BigInt(Math.max(0, 6 - dec))).toString();
  const call = async (action, params) => { const r = await api("POST", `/vaults/${NETWORK}/${S.account}/defi`, { action, params }); for (const tx of r.transactions) await send(tx); };
  const base = m.morpho ? { morpho: m.morpho, params: m.params } : { pool: m.pool };
  const go = h("button", { class: "btn" }, h("span", null, "Put in and borrow"));
  go.onclick = () => guard(go, async () => {
    const c = Number(coll.value), b = Number(amt.value);
    if (!held) throw new Error(`Your vault holds no ${m.collateral}`);
    if (c > 0) await call(m.morpho ? "morpho_supply" : "aave_supply", m.morpho ? { ...base, assets: raw(c, held.decimals) } : { ...base, asset: m.collateral_address, amount: raw(c, held.decimals) });
    if (b > 0) await call(m.morpho ? "morpho_borrow" : "aave_borrow", m.morpho ? { ...base, assets: raw(b, 6), receiver: S.account } : { ...base, asset: m.loan_address, amount: raw(b, 6), receiver: S.account });
    out.textContent = "Done."; await load();
  });
  const parts = [h("div", { class: "row mt8", style: "gap:6px" }, h("div", { class: "input", style: "flex:1" }, coll), h("div", { class: "input", style: "flex:1" }, amt), go)];
  if (m.morpho && S.offers.length) {
    const offer = h("select", null, S.offers.map((o) => h("option", { value: o.offer_id }, `Offer ${o.offer_id}: ${(o.rate_bps / 100).toFixed(2)}% · ${o.term_days} days`)));
    const move = h("button", { class: "btn" }, h("span", null, "Move this loan to Lombard"));
    move.onclick = () => guard(move, async () => {
      const pos = await api("POST", `/vaults/${NETWORK}/${S.account}/morpho-position`, { action: "position", params: base });
      if (!pos.borrow_shares) throw new Error("Your vault has no loan in this Morpho market");
      out.textContent = "Lombard is pricing your vault, counting the collateral that comes back from Morpho…";
      const q = await api("POST", `/terms/${NETWORK}`, { borrower: S.account, offer_id: Number(offer.value), amount: String(pos.debt_with_margin),
        assets: [...new Set([...hs.map((x) => x.token), m.collateral_address])], refinance_from: base });
      let r;
      for (let i = 0; i < 120; i++) {
        await new Promise((res) => setTimeout(res, 3000));
        r = await api("GET", `${q.poll}?receiver=${encodeURIComponent(S.vault.vault)}`.replace("/markets/v1", ""));
        if (r.status === "succeeded" || r.status === "failed") break;
      }
      const res = r?.result || {};
      if (res.outcome !== "SIGNED") throw new Error(res.reason || r?.error || "Lombard did not approve");
      await call("refinance_to_lombard", { ...base, terms_job: q.job_id, debt: String(pos.debt_with_margin), collateral: String(pos.collateral) });
      out.textContent = "Moved: Morpho is repaid and the loan is now with Lombard."; await load();
    });
    parts.push(h("div", { class: "row mt8", style: "gap:6px" }, h("div", { class: "input", style: "flex:1" }, offer), move));
  }
  return h("div", { class: "mt8" }, ...parts, out);
}

function defiPanel() {
  const d = S.defi;
  if (!d) return null;
  const rows = (d.markets || []).map((m) => h("tr", null,
    h("td", null, m.protocol, h("div", { class: "xs muted" }, m.chain || "")),
    h("td", null, `${m.collateral} → ${m.loan}`),
    h("td", { class: "r num" }, m.max_ltv != null ? pct(m.max_ltv, 0) : "—", h("div", { class: "xs muted" }, "max LTV")),
    h("td", { class: "r num" }, m.borrow_apy != null ? pct(m.borrow_apy, 2) : "—", h("div", { class: "xs muted" }, "a year, variable")),
    h("td", { class: "xs muted" }, m.lombard_note || "Lombard's view: not assessed yet",
      S.vault?.exists && m.chain_id === parseInt(CHAIN.chainId, 16) && (m.morpho || m.pool) ? vaultDefi(m) : null)));
  return h("div", { class: "panel" }, h("div", { class: "row", style: "justify-content:space-between;align-items:center" },
      h("div", { class: "overline" }, "Also on Aave and Morpho"), chip("info", "Live")),
    rows.length ? h("table", { class: "table mt12" }, h("tbody", null, rows)) : h("div", { class: "muted small mt12" }, d.error || "No Aave or Morpho market lends against these assets."),
    h("div", { class: "xs muted mt12" }, "Their markets, their rules: a fixed liquidation LTV and a variable rate. Where Lombard covers the collateral, its own limit is shown beside theirs. Borrowing there from your vault works where Lombard is deployed on that chain."));
}

function draw() {
  const btn = h("button", { class: "btn primary" }, icon("key", 16), h("span", null, S.account ? short(S.account) : "Connect wallet"));
  btn.onclick = () => guard(btn, connect);
  const refresh = h("button", { class: "iconbtn", "aria-label": "Refresh", onclick: () => load() }, icon("refresh", 16));
  app.replaceChildren(stagger(h("div", { style: "max-width:1080px;margin:0 auto;padding:40px 24px" },
    h("div", { class: "row", style: "justify-content:space-between;align-items:center" }, marketsLockup(), h("div", { class: "row", style: "gap:8px" }, refresh, btn)),
    h("div", { class: "mt24" }, chip("info", "Robinhood Chain testnet · test tokens, no real money")),
    h("h2", { style: "font:500 40px/1.15 var(--serif);margin:24px 0 24px" }, "Borrow against your portfolio."),
    h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:24px;align-items:start" },
      h("div", { class: "col", style: "display:grid;gap:24px" }, vaultPanel(), loanPanel()),
      h("div", { class: "col", style: "display:grid;gap:24px" }, offersPanel(), defiPanel())))));
}

load();
