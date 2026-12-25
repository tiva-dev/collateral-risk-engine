// Lombard Markets: what the borrower and lender pages share (13 Dec 2026). Wallets (one EVM wallet
// for every EVM network, one Solana wallet), the API, marks for what comes from elsewhere, and the
// ready-made transactions the wallet signs. Lombard never holds anyone's keys.
import { h, icon, money, pct, toast } from "../ui.js";

// Where Lombard's contracts run today (test networks), from /markets/v1/networks. One EVM address
// works on every EVM network Lombard is deployed to (the same vault factory address everywhere);
// Solana has its own address.
const evmNet = (n) => ({ ...n, chainIdNum: n.chain_id, live: true,
  chain: { chainId: `0x${Number(n.chain_id).toString(16)}`, chainName: n.label,
    nativeCurrency: { name: n.gas || "ETH", symbol: n.gas || "ETH", decimals: 18 }, rpcUrls: [n.rpc], blockExplorerUrls: n.explorer ? [n.explorer] : [] } });
export const EVM_NETS = [evmNet({ key: "robinhood-testnet-v3", label: "Robinhood Chain testnet", mark: "robinhood", chain_id: 46630, gas: "ETH",
  rpc: "https://rpc.testnet.chain.robinhood.com", explorer: "https://explorer.testnet.chain.robinhood.com" })];
export let EVM = EVM_NETS[0];
export async function loadNetworks() {
  try {
    const r = await api("GET", "/networks");
    const evm = (r.networks || []).filter((n) => n.family === "evm").map(evmNet);
    if (evm.length) { EVM_NETS.splice(0, EVM_NETS.length, ...evm); EVM = EVM_NETS[0]; }
  } catch { /* keep the default */ }
}
export const netByKey = (k) => (k === SOL.key ? SOL : EVM_NETS.find((n) => n.key === k));
export const netByChain = (id) => EVM_NETS.find((n) => n.chainIdNum === id);
export const SOL = { key: "solana-devnet", label: "Solana devnet", mark: "solana", family: "sol" };
// Read-only walkthrough: Lombard's own test desk, which holds a vault on each network.
export const DEMO = { evm: "0x85f2b87F17F8a9c911200E6364a1dd3dF229861F", sol: "HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf" };
// Dollar loans only: what the totals and offers count.
export const DOLLARS = new Set(["USDC", "USDT", "USDT0", "DAI", "USDS", "PYUSD", "USDE", "GHO", "RLUSD", "FDUSD", "USDC.E", "USDBC", "FRAX", "LUSD", "CRVUSD", "USD1", "TUSD"]);
// The assets people bring (tokenized stocks and the main coins): what the DeFi listing is asked about.
export const UNIVERSE = ["TSLA", "NVDA", "AAPL", "AMZN", "MSFT", "GOOGL", "META", "PLTR", "NFLX", "AMD", "COIN", "HOOD", "MSTR", "SPY", "QQQ", "BTC", "ETH", "SOL"];

export const W = { evm: null, sol: null, demo: false, busy: false };
export const eth = () => window.ethereum || null;
export const phantom = () => window.phantom?.solana || (window.solana?.isPhantom ? window.solana : null) || window.solana || null;

export const short = (a) => (a ? `${String(a).slice(0, 6)}…${String(a).slice(-4)}` : "");
export const usd = (v) => money(v, "USD");
export const compact = (v) => money(v, "USD", { compact: true });
export const bps = (b) => (b == null ? "—" : pct(b / 10_000, b % 100 ? 1 : 0));
export const amt = (v, d = 2) => Number(v || 0).toLocaleString("en-US", { maximumFractionDigits: d });
export const wait = (ms) => new Promise((r) => setTimeout(r, ms));
// Coinbase's "c", xStocks' "x" and Ondo's "on" versions of a stock count as the stock.
export const norm = (s) => {
  let x = String(s || "").toUpperCase().replace(/^W(BTC|ETH)$/, "$1").replace(/^CB(BTC)$/, "$1");
  for (const suf of ["ON", "X", "C"]) if (x.length > suf.length + 1 && x.endsWith(suf) && UNIVERSE.includes(x.slice(0, -suf.length))) x = x.slice(0, -suf.length);
  return x;
};

// ---------------------------------------------------------------- marks (served by Lombard)

const CHAIN_KEY = (name) => {
  const n = String(name || "").toLowerCase();
  return ["ethereum", "base", "arbitrum", "optimism", "polygon", "avalanche", "solana", "robinhood", "unichain", "ink", "monad", "plasma", "xlayer", "arc", "stable", "tempo"].find((k) => n.includes(k))
    || (n.startsWith("op") ? "optimism" : n.includes("bnb") || n.includes("bsc") ? "bsc" : null);
};
export function mark(src, label, size = 20, round = true) {
  const fallback = h("span", { class: "mk-mark fb", style: { width: `${size}px`, height: `${size}px`, fontSize: `${Math.round(size * 0.46)}px` } }, (label || "?").slice(0, 1));
  if (!src) return fallback;
  const img = h("img", { class: `mk-mark${round ? "" : " sq"}`, src, alt: "", width: size, height: size, loading: "lazy" });
  img.onerror = () => img.replaceWith(fallback);
  return img;
}
export const protocolMark = (p, s) => mark(`/markets/v1/icons/protocol/${String(p).toLowerCase()}`, p, s);
export const chainMark = (c, s) => { const k = CHAIN_KEY(c); return mark(k ? `/markets/v1/icons/chain/${k}` : null, c, s); };
export const tokenMark = (sym, chainId, address, s) => mark(chainId && address ? `/markets/v1/icons/token/${chainId}/${address}` : null, sym, s);
export const lombardMark = (s = 20) => h("span", { class: "mk-mark lmb", style: { width: `${s}px`, height: `${s}px`, fontSize: `${Math.round(s * 0.56)}px` } }, "L");
// A source's mark: Lombard's own lenders, Aave, Morpho.
export const sourceMark = (src, s = 20) => (src === "lombard" ? lombardMark(s) : protocolMark(src, s));

// ---------------------------------------------------------------- plumbing

export async function api(method, path, body) {
  let r;
  try {
    r = await fetch(`/markets/v1${path}`, { method, headers: { Accept: "application/json", ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
  } catch { throw new Error("Can't reach Lombard. Check your connection and try again."); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : `Request failed (${r.status})`), { status: r.status });
  return data;
}

/** The request with the owner's signature on it (app/onchain/asked.py has the same words). */
export async function signedByOwner(kind, network, body) {
  const t = Math.floor(Date.now() / 1000);
  const what = kind === "withdrawal" ? `Withdraw: ${body.amount} of ${body.asset.toLowerCase()} from loan ${body.loan_id}`
    : `Borrow: ${body.amount} from offer ${body.offer_id} against ${body.assets.map((a) => a.toLowerCase()).join(", ")}`;
  const msg = `Lombard Markets request\nNetwork: ${network}\n${what}\nIssued at: ${t}`;
  const hex = "0x" + Array.from(new TextEncoder().encode(msg), (b) => b.toString(16).padStart(2, "0")).join("");
  return { ...body, issued_at: t, signature: await eth().request({ method: "personal_sign", params: [hex, W.evm] }) };
}

export async function poll(path, done = (r) => r.status === "succeeded" || r.status === "failed") {
  for (let i = 0; i < 120; i++) {
    await wait(3000);
    const r = await api("GET", path.replace("/markets/v1", ""));
    if (done(r)) return r;
  }
  throw new Error("Lombard is taking longer than usual. Try again in a minute.");
}

export async function onChain(net) {
  net = net || EVM;
  const c = net.chain;
  try { await eth().request({ method: "wallet_switchEthereumChain", params: [{ chainId: c.chainId }] }); }
  catch (e) {
    if (e && (e.code === 4902 || /Unrecognized|not been added/i.test(e.message || ""))) await eth().request({ method: "wallet_addEthereumChain", params: [c] });
    else throw e;
  }
}

export function readOnly() {
  if (W.demo) throw new Error("This is Lombard's demo vault: look around freely. Connect your own wallet to act.");
}

export async function send(tx, net) {
  readOnly();
  net = net || EVM;
  await onChain(net);
  const hash = await eth().request({ method: "eth_sendTransaction", params: [{ from: W.evm, to: tx.to, data: tx.data, value: tx.value || "0x0" }] });
  toast(`${tx.label}: sent`, "info", short(hash));
  for (let i = 0; i < 90; i++) {
    const rc = await eth().request({ method: "eth_getTransactionReceipt", params: [hash] }).catch(() => null);
    if (rc) {
      if (rc.status !== "0x1") throw new Error(`${tx.label} failed on-chain (${short(hash)})`);
      toast(`${tx.label}: done`, "ok", short(hash));
      return hash;
    }
    await wait(2000);
  }
  throw new Error(`${tx.label} is not confirmed yet. Check ${net.chain.blockExplorerUrls[0]}/tx/${hash}`);
}

export async function sendAll(txs, net) { for (const tx of txs) await send(tx, net); }

export async function solSend(tx, label) {
  readOnly();
  const p = phantom();
  if (!p) throw new Error("No Solana wallet found. Install Phantom, then reload.");
  const r = await p.request({ method: "signAndSendTransaction", params: { message: tx.message_base58 } });
  toast(`${label}: sent`, "ok", short(r?.signature || ""));
  await wait(4000);
  return r?.signature;
}

export async function guard(btn, fn) {
  if (W.busy) return;
  W.busy = true; btn?.classList.add("busy");
  try { await fn(); } catch (e) { toast(e?.message || String(e), "sale"); } finally { W.busy = false; btn?.classList.remove("busy"); }
}

export const button = (label, kind, run, extra = {}) => {
  const b = h("button", { class: `btn ${kind || ""}`, ...extra }, h("span", null, label));
  b.onclick = () => guard(b, () => run(b));
  return b;
};

// ---------------------------------------------------------------- wallets

export async function connectEvm(after) {
  if (!eth()) { toast("No EVM wallet found", "sale", "Install a wallet such as MetaMask, Rabby or Coinbase Wallet, then reload."); return; }
  const [a] = await eth().request({ method: "eth_requestAccounts" });
  W.evm = a; W.demo = false;
  await onChain().catch(() => toast(`Switch your wallet to ${EVM.label}`, "notice"));
  eth().on?.("accountsChanged", (xs) => { W.evm = xs[0] || null; after(); });
  await after();
}

export async function connectSol(after) {
  const p = phantom();
  if (!p) { toast("No Solana wallet found", "sale", "Install a Solana wallet such as Phantom, then reload."); return; }
  const r = await p.connect();
  W.sol = (r?.publicKey || p.publicKey).toString(); W.demo = false;
  await after();
}

export function startDemo(after) { W.demo = true; W.evm = DEMO.evm; W.sol = DEMO.sol; return after(); }
export function endDemo(after) { W.demo = false; W.evm = null; W.sol = null; return after(); }

// Silently pick up wallets the browser already allowed (no prompt).
export async function quietConnect() {
  if (eth()) { const xs = await eth().request({ method: "eth_accounts" }).catch(() => []); if (xs?.[0]) W.evm = xs[0]; }
  const p = phantom();
  if (p?.isConnected && p.publicKey) W.sol = p.publicKey.toString();
}

// The header's wallet control: both wallets, or a demo badge.
export function walletBar(redraw) {
  if (W.demo) {
    return h("div", { class: "mk-wallets" }, h("span", { class: "mk-demo" }, icon("info", 14), "Demo, read-only"),
      button("Leave demo", "", () => endDemo(redraw)));
  }
  const pill = (label, m, who, connect) => {
    const b = h("button", { class: `mk-wpill ${who ? "on" : ""}` }, chainMark(m, 16), h("span", null, who ? short(who) : `Connect ${label}`),
      who ? h("span", { class: "dot" }) : null);
    b.onclick = () => guard(b, () => connect(redraw));
    return b;
  };
  return h("div", { class: "mk-wallets" }, pill("EVM wallet", "ethereum", W.evm, connectEvm), pill("Solana wallet", "solana", W.sol, connectSol));
}

export function addressBlock(label, address, warn, extra) {
  return h("div", { class: "mk-addr" }, h("div", { class: "mk-label" }, label),
    h("div", { class: "row", style: "gap:8px;align-items:center" }, h("code", null, address),
      h("button", { class: "iconbtn", "aria-label": "Copy address", onclick: () => { navigator.clipboard?.writeText(address); toast("Address copied", "ok"); } }, icon("copy", 14))),
    warn ? h("div", { class: "hint" }, warn) : null, extra || null);
}

// On a phone each row becomes a card: every cell carries its column's name.
export function labelled(table) {
  const names = [...table.querySelectorAll("thead th")].map((th) => th.textContent);
  table.querySelectorAll("tbody tr").forEach((tr) => [...tr.children].forEach((td, i) => { if (names[i]) td.dataset.l = names[i]; }));
  return table;
}

export function header(active, redraw, lockup) {
  return h("header", { class: "mk-top" },
    h("div", { class: "row", style: "gap:28px;align-items:center" }, lockup,
      h("nav", { class: "mk-nav" }, h("a", { class: active === "borrow" ? "on" : "", href: "#borrow" }, "Borrow"),
        h("a", { class: active === "lend" ? "on" : "", href: "#lend" }, "Lend"))),
    walletBar(redraw));
}
