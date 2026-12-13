// Lombard UI kit: DOM helper, formatting, icons, motion, overlays, charts.

export function h(tag, attrs, ...kids) {
  const svgTags = h.svg || /^(svg|path|g|circle|rect|line|polyline|polygon|text|defs|linearGradient|stop|clipPath|mask)$/.test(tag);
  const el = svgTags ? document.createElementNS("http://www.w3.org/2000/svg", tag) : document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === "class") el.setAttribute("class", v);
      else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
      else if (k === "style") el.style.cssText = v;
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (k === "html") el.innerHTML = v; // only for trusted, static markup (icons)
      else if (k === "ref") v(el);
      else if (k in el && !svgTags && k !== "list") { try { el[k] = v; } catch { el.setAttribute(k, v); } }
      else el.setAttribute(k, v === true ? "" : v);
    }
  }
  append(el, kids);
  return el;
}
function append(el, kids) {
  for (const k of kids) {
    if (k == null || k === false) continue;
    if (Array.isArray(k)) append(el, k);
    else el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
}
export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
export function stagger(el) { el.classList.add("stagger"); [...el.children].forEach((c, i) => c.style.setProperty("--i", i)); return el; }

// ---------------------------------------------------------------- icons (static, trusted SVG)
const P = {
  search: '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/>',
  bell: '<path d="M6 16V11a6 6 0 1 1 12 0v5l1.5 2h-15z"/><path d="M10 20.5a2 2 0 0 0 4 0"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.6 1.6 0 0 0-1-1.5 1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.6 1.6 0 0 0 1.5-1 1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3H9a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8V9a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.6 1.6 0 0 0-1.5 1z"/>',
  chevron: '<path d="m6 9 6 6 6-6"/>', back: '<path d="M19 12H5m6-6-6 6 6 6"/>', arrow: '<path d="M7 17 17 7M8 7h9v9"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>', x: '<path d="M6 6l12 12M18 6 6 18"/>', plus: '<path d="M12 5v14M5 12h14"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.6v.4"/>', alert: '<path d="M12 3 2.5 20h19z"/><path d="M12 10v4.5M12 17.4v.3"/>',
  doc: '<path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5"/>', key: '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M17 6l3 3"/>',
  out: '<path d="M15 4h4v16h-4M10 8l-4 4 4 4M6 12h10"/>', spark: '<path d="M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M6 18l2.5-2.5M15.5 8.5 18 6"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5z"/><path d="m3 13 9 5 9-5"/>', shield: '<path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/>',
  bolt: '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>', clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  plug: '<path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4"/>', users: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0M16 4.5a3.5 3.5 0 0 1 0 7M18 14a6 6 0 0 1 3.5 6"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4H4v12h4"/>', refresh: '<path d="M20 11a8 8 0 0 0-14.8-4M4 13a8 8 0 0 0 14.8 4"/><path d="M4 4v4h4M20 20v-4h-4"/>',
  play: '<path d="M7 5v14l12-7z"/>',
  sliders: '<path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/>',
  send: '<path d="M21 3 10 14"/><path d="m21 3-7 18-4-7-7-4z"/>',
  lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
  more: '<circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/>',
  download: '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>', flask: '<path d="M9 3h6M10 3v6L4.5 19a1.5 1.5 0 0 0 1.3 2h12.4a1.5 1.5 0 0 0 1.3-2L14 9V3"/>',
};
export function icon(name, size = 18, sw = 1.6) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("width", size); s.setAttribute("height", size);
  s.setAttribute("fill", "none"); s.setAttribute("stroke", "currentColor"); s.setAttribute("stroke-width", sw);
  s.setAttribute("stroke-linecap", "round"); s.setAttribute("stroke-linejoin", "round");
  s.innerHTML = P[name] || ""; return s;
}

// ---------------------------------------------------------------- formatting
export const CCY = { NGX: "NGN", US: "USD", CRYPTO: "USD", "US+CRYPTO": "USD", "US@NGN": "NGN", "CRYPTO@NGN": "NGN", "US+CRYPTO@NGN": "NGN", ALL: "USD", "ALL@NGN": "NGN" };
// Market names for people (multi-market collateral, 9 Dec 2026).
export const marketName = (m) => ({ CRYPTO: "Crypto", ALL: "All markets", "ALL@NGN": "All markets, naira loan", "US+CRYPTO": "US + Crypto", "US@NGN": "US, naira loan", "CRYPTO@NGN": "Crypto, naira loan", "US+CRYPTO@NGN": "US + Crypto, naira loan" }[m] || m);
// Markets that trade every day (weekends count), alone or as part of a multi-market loan.
export const tradesDaily = (m) => m === "CRYPTO";
export const SYM = { NGN: "₦", USD: "$" };
export const ccyOf = (market) => CCY[market] || "NGN";
export function money(v, ccy = "NGN", opts = {}) {
  if (v == null || !isFinite(v)) return "—";
  const s = SYM[ccy] || "";
  if (opts.compact) {
    const a = Math.abs(v);
    if (a >= 1e9) return `${s}${(v / 1e9).toFixed(2)}bn`;
    if (a >= 1e6) return `${s}${(v / 1e6).toFixed(a >= 1e8 ? 0 : 1)}m`;
    if (a >= 1e3) return `${s}${(v / 1e3).toFixed(0)}k`;
  }
  return s + Math.round(v).toLocaleString("en-US");
}
export function price(v, ccy = "NGN") {
  if (v == null || !isFinite(v)) return "—";
  return (SYM[ccy] || "") + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: v < 1 ? 6 : 2 });
}
export const int = (v) => (v == null ? "—" : Math.round(v).toLocaleString("en-US"));
export const pct = (v, d = 1) => (v == null || !isFinite(v) ? "—" : `${(v * 100).toFixed(d)}%`);
export function odds(p) {
  if (p == null) return "—";
  if (p < 0.001) return "under 1 in 1,000";
  if (p >= 0.5) return `${Math.round(p * 100)}%`;
  return `1 in ${Math.max(2, Math.round(1 / p)).toLocaleString("en-US")}`;
}
export function dateFmt(iso, opts = { day: "2-digit", month: "short" }) {
  if (!iso) return "—";
  const d = new Date(iso.length === 10 ? iso + "T12:00:00Z" : iso);
  return isNaN(d) ? iso : d.toLocaleDateString("en-GB", opts);
}
export function timeFmt(iso) { const d = new Date(iso); return isNaN(d) ? "" : d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }); }
export function ago(iso) {
  const t = new Date(iso).getTime(); if (!t) return "";
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 60) return "just now"; if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`; return dateFmt(iso);
}
export const initials = (s) => (s || "?").split(/[\s._-]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("");
export const instrumentName = (key) => (key || "").split(":")[1] || key;

// stages: engine stage 0..4 + loan state
export function tone(loan) {
  const st = loan.state;
  if (st === "in_recovery" || st === "settling") return { t: "sale", label: "Selling" };
  if (st === "closed" || st === "repaid") return { t: "neutral", label: "Closed" };
  if (st === "declined") return { t: "neutral", label: loan.decision_status === "WITHDRAWN" ? "Withdrawn" : "Declined" };
  if (st === "evaluated" || st === "proposed" || st === "evaluating") return { t: "info", label: st === "evaluated" ? "Offer" : "Assessing" };
  const s = loan.stage || 0;
  if (s >= 4) return { t: "sale", label: "Sell now" };
  if (s === 3) return { t: "call", label: "Margin call" };
  if (s >= 1) return { t: "notice", label: "Notice" };
  return { t: "ok", label: "Healthy" };
}
export const chip = (t, label, extra = "") => h("span", { class: `chip ${t} ${extra}` }, label);

// ---------------------------------------------------------------- motion
export function countUp(el, to, fmt, ms = 1100) {
  if (to == null || !isFinite(to)) { el.textContent = fmt(to); return; }
  const from = Number(el.dataset.v || 0); el.dataset.v = to;
  if (matchMedia("(prefers-reduced-motion: reduce)").matches || from === to) { el.textContent = fmt(to); return; }
  const t0 = performance.now();
  const step = (t) => {
    const k = Math.min(1, (t - t0) / ms), e = 1 - Math.pow(1 - k, 4);
    el.textContent = fmt(from + (to - from) * e);
    if (k < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
export function counter(to, fmt, cls = "") { const el = h("span", { class: cls }); el.textContent = fmt(0); queueMicrotask(() => countUp(el, to, fmt)); return el; }
export function ripple(btn, busy) { btn.classList.toggle("busy", !!busy); }

// ---------------------------------------------------------------- overlays
const layer = () => document.getElementById("layer");
export function closeOverlay(nodes, after) {
  nodes.forEach((n) => n && n.classList.add("out"));
  setTimeout(() => { nodes.forEach((n) => n && n.remove()); after && after(); }, 210);
}
export function modal({ title, body, actions = [], onClose, width }) {
  const scrim = h("div", { class: "scrim" });
  const box = h("div", { class: "modal", role: "dialog", "aria-modal": "true", style: width ? { width } : null });
  const close = (v) => { document.removeEventListener("keydown", esc); closeOverlay([scrim, box]); onClose && onClose(v); };
  const esc = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", esc);
  scrim.addEventListener("click", () => close());
  box.append(h("h3", null, title), body || "", h("div", { class: "foot" }, actions.map((a) => {
    const b = h("button", { class: `btn ${a.kind || ""}` }, h("span", null, a.label));
    b.addEventListener("click", async () => {
      if (!a.run) return close(a.value);
      b.classList.add("busy");
      try { const r = await a.run(); if (r !== false) close(r); } catch (e) { toast(e.message || String(e), "sale"); }
      finally { b.classList.remove("busy"); }
    });
    if (a.disabledUntil) a.disabledUntil(b);
    return b;
  })));
  layer().append(scrim, box);
  setTimeout(() => { const f = box.querySelector("textarea, input"); f && f.focus(); }, 60);
  return { close, box };
}
// A decision that needs a recorded reason (the API requires at least 10 characters).
export function reasonModal({ title, lead, confirm, kind = "primary", placeholder, run, extra }) {
  const ta = h("textarea", { placeholder: placeholder || "Reason (recorded in the audit trail)", maxLength: 1000 });
  const count = h("span", { class: "xs" }, "0 / 10 min");
  const body = h("div", null, lead ? h("p", { class: "muted", style: "margin:0 0 18px;font-size:14px;line-height:1.55" }, lead) : null,
    extra || null, h("div", { class: "input area" }, ta), h("div", { class: "row between mt8" }, h("span", { class: "hint" }, "Recorded with your name and time."), count));
  let btn;
  const sync = () => { const n = ta.value.trim().length; count.textContent = n >= 10 ? `${n} characters` : `${n} / 10 min`; btn && (btn.disabled = n < 10); };
  ta.addEventListener("input", sync);
  return modal({ title, body, actions: [{ label: "Cancel", kind: "ghost" }, { label: confirm, kind, run: () => run(ta.value.trim()), disabledUntil: (b) => { btn = b; b.disabled = true; } }] });
}
let toastBox;
export function toast(title, t = "ok", sub) {
  if (!toastBox || !toastBox.isConnected) { toastBox = h("div", { class: "toasts" }); document.body.append(toastBox); }
  const colors = { ok: "var(--ok)", sale: "var(--sale)", notice: "var(--notice)", info: "var(--info)", brand: "var(--champ)", call: "var(--call)" };
  const el = h("div", { class: "toast", role: "status" }, h("i", { style: { background: colors[t] || colors.ok } }), h("div", null, h("div", null, title), sub ? h("div", { class: "sub" }, sub) : null));
  toastBox.append(el);
  setTimeout(() => closeOverlay([el]), t === "sale" ? 7000 : 4200);
}
export function drawer(content, onClose) {
  const scrim = h("div", { class: "scrim", style: "background:rgba(4,5,5,.35)" });
  const d = h("aside", { class: "drawer" }, content);
  const close = () => { document.removeEventListener("keydown", esc); closeOverlay([scrim, d]); onClose && onClose(); };
  const esc = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", esc); scrim.addEventListener("click", close);
  layer().append(scrim, d); return { close, el: d };
}
export function popMenu(anchor, items, header) {
  const r = anchor.getBoundingClientRect();
  const m = h("div", { class: "menu", style: { top: `${r.bottom + 8}px`, right: `${Math.max(12, innerWidth - r.right)}px` } }, header ? h("div", { class: "hd" }, header) : null,
    items.map((it) => h("div", { class: "it", onclick: () => { close(); it.run(); } }, it.icon ? icon(it.icon, 16) : null, it.label)));
  const close = () => { document.removeEventListener("mousedown", out, true); closeOverlay([m]); };
  const out = (e) => { if (!m.contains(e.target)) close(); };
  setTimeout(() => document.addEventListener("mousedown", out, true));
  layer().append(m);
}

// ---------------------------------------------------------------- components
export function segmented(options, value, onChange) {
  const wrap = h("div", { class: "seg", role: "tablist" });
  const thumb = h("span", { class: "thumb" });
  wrap.append(thumb);
  const btns = options.map((o) => h("button", { class: o.value === value ? "on" : "", role: "tab", onclick: () => set(o.value, true) }, o.label));
  wrap.append(...btns);
  const place = () => { const b = btns[options.findIndex((o) => o.value === value)]; if (!b) return; thumb.style.width = `${b.offsetWidth}px`; thumb.style.transform = `translateX(${b.offsetLeft - 4}px)`; };
  function set(v, fire) { value = v; btns.forEach((b, i) => b.classList.toggle("on", options[i].value === v)); place(); fire && onChange(v); }
  requestAnimationFrame(() => requestAnimationFrame(place));
  new ResizeObserver(place).observe(wrap);
  wrap.set = set; return wrap;
}
export function toggle(on, onChange) {
  const t = h("button", { class: `toggle ${on ? "on" : ""}`, role: "switch", "aria-checked": String(!!on) });
  t.addEventListener("click", () => { on = !on; t.classList.toggle("on", on); t.setAttribute("aria-checked", String(on)); onChange && onChange(on); });
  return t;
}
export function field(label, input, unit, hint) {
  return h("div", { class: "field" }, label ? h("label", null, label) : null, h("div", { class: "input" }, input, unit ? h("span", { class: "unit" }, unit) : null), hint ? h("div", { class: "hint" }, hint) : null);
}
export function emptyState(ic, title, text, action) {
  return h("div", { class: "empty swap" }, h("div", { class: "ico" }, icon(ic, 22)), h("h4", null, title), text ? h("div", { class: "small", style: "max-width:420px" }, text) : null, action || null);
}
export function errorState(err, retry) {
  return h("div", { class: "empty swap" }, h("div", { class: "ico", style: "color:var(--sale)" }, icon("alert", 22)), h("h4", null, "This didn't load"),
    h("div", { class: "small", style: "max-width:460px" }, err?.message || String(err)), retry ? h("button", { class: "btn s mt8", onclick: retry }, icon("refresh", 15), h("span", null, "Try again")) : null);
}
export const sk = (cls, style) => h("div", { class: `sk ${cls || "line"}`, style });
export function skPanel(lines = 4, opts = {}) {
  return h("div", { class: "panel", style: opts.style }, sk("line", "width:140px;margin-bottom:24px"), opts.fig ? sk("fig", "margin-bottom:22px") : null,
    Array.from({ length: lines }, (_, i) => sk("line", `width:${92 - (i % 3) * 14}%;margin-top:${i ? 16 : 0}px`)));
}
export function skPage(layout = "main") {
  const head = h("div", { class: "pagehead" }, h("div", { class: "titles" }, sk("title"), sk("line", "width:260px;margin-top:14px")));
  const body = layout === "main"
    ? h("div", { class: "grid g-main" }, h("div", { class: "col" }, skPanel(5, { fig: true, style: "min-height:410px" }), skPanel(6)), h("div", { class: "col" }, skPanel(3, { style: "min-height:170px" }), skPanel(4), skPanel(3)))
    : layout === "side"
      ? h("div", { class: "grid g-side" }, h("div", { class: "col" }, skPanel(2), skPanel(2), skPanel(2)), h("div", { class: "col" }, skPanel(6, { fig: true, style: "min-height:360px" }), skPanel(4)))
      : h("div", { class: "col" }, skPanel(2, { style: "min-height:100px" }), skPanel(9));
  return h("div", null, head, body);
}

// ---------------------------------------------------------------- charts
function pathThrough(pts) {
  if (pts.length < 2) return "";
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[i - 1] || pts[i], p1 = pts[i], p2 = pts[i + 1], p3 = pts[i + 2] || p2;
    const c1 = [p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6], c2 = [p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6];
    d += ` C${c1[0].toFixed(1)},${c1[1].toFixed(1)} ${c2[0].toFixed(1)},${c2[1].toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }
  return d;
}
let gid = 0;
// Area/line chart with draw-in animation and hover read-out.
export function areaChart(values, { width = 720, height = 150, labels = [], fmt = (v) => v, knots = [], color = "var(--champ)", min, max, yPad = 0.12 } = {}) {
  const wrap = h("div", { style: "position:relative" });
  if (!values.length) return wrap;
  const lo = min ?? Math.min(...values), hi = max ?? Math.max(...values), span = hi - lo || 1;
  const X = (i) => (values.length === 1 ? width : (i / (values.length - 1)) * width);
  const Y = (v) => height - 8 - ((v - lo) / span) * (height * (1 - yPad) - 8);
  const pts = values.map((v, i) => [X(i), Y(v)]);
  const id = `g${++gid}`;
  const d = pathThrough(pts);
  const svg = h("svg", { class: "chart", viewBox: `0 0 ${width} ${height + 26}`, preserveAspectRatio: "none", height: height + 26 });
  svg.append(h("defs", null, h("linearGradient", { id, x1: 0, y1: 0, x2: 0, y2: 1 }, h("stop", { offset: "0%", "stop-color": "#D9DDE2", "stop-opacity": ".28" }), h("stop", { offset: "100%", "stop-color": "#D9DDE2", "stop-opacity": "0" }))));
  svg.append(h("path", { class: "area", d: `${d} L${width},${height} L0,${height} Z`, fill: `url(#${id})` }));
  const line = h("path", { class: "line draw", d, style: `stroke:${color}` });
  svg.append(line);
  knots.forEach((i) => svg.append(h("circle", { class: "knot", cx: pts[i][0], cy: pts[i][1], r: 3.5 })));
  if (labels.length) {
    const idx = labels.length === values.length ? [0, Math.floor(values.length / 3), Math.floor((2 * values.length) / 3), values.length - 1] : [];
    idx.forEach((i, k) => svg.append(h("text", { class: "axis", x: X(i), y: height + 20, "text-anchor": k === 0 ? "start" : k === idx.length - 1 ? "end" : "middle" }, labels[i])));
  }
  const hl = h("line", { class: "hover-l", x1: 0, x2: 0, y1: 0, y2: height, style: "opacity:0" });
  const dot = h("circle", { r: 4, fill: "#EDEBE6", style: "opacity:0" });
  svg.append(hl, dot);
  const tip = h("div", { class: "tip", style: "opacity:0" });
  wrap.append(svg, tip);
  requestAnimationFrame(() => { try { line.style.setProperty("--len", Math.ceil(line.getTotalLength())); } catch { /* no layout */ } });
  svg.addEventListener("mousemove", (e) => {
    const r = svg.getBoundingClientRect(); const x = ((e.clientX - r.left) / r.width) * width;
    const i = Math.max(0, Math.min(values.length - 1, Math.round((x / width) * (values.length - 1))));
    const [px, py] = pts[i];
    hl.setAttribute("x1", px); hl.setAttribute("x2", px); hl.style.opacity = 1;
    dot.setAttribute("cx", px); dot.setAttribute("cy", py); dot.style.opacity = 1;
    tip.style.opacity = 1; tip.style.left = `${(px / width) * r.width}px`; tip.style.top = `${(py / (height + 26)) * r.height}px`;
    tip.textContent = `${labels[i] ? labels[i] + "  ·  " : ""}${fmt(values[i])}`;
  });
  svg.addEventListener("mouseleave", () => { hl.style.opacity = 0; dot.style.opacity = 0; tip.style.opacity = 0; });
  return wrap;
}
export function barChart(values, { hot = -1, titles = [], height = 80 } = {}) {
  const mx = Math.max(...values, 1e-9);
  return h("div", { class: "bars", style: { height: `${height}px` } }, values.map((v, i) =>
    h("i", { class: i === hot ? "hot" : "", title: titles[i] || "", style: { height: `${Math.max(5, (v / mx) * 100)}%`, animationDelay: `${i * 22}ms` } })));
}

// The LTV ladder: start, notice, call, sell with a pin at the current LTV.
export function ladder({ now, notice, call, sell, start, startAt, max = 1 }) {
  const pos = (v) => `${Math.min(100, Math.max(0, (v / max) * 100))}%`;
  const seg = (a, b, c, delay) => h("i", { style: { width: `${Math.max(0, ((b - a) / max) * 100)}%`, background: c, animationDelay: `${delay}ms` } });
  const n = notice ?? call * 0.95;
  const s = sell == null ? max : Math.min(max, sell);
  const el = h("div", { class: "ladder" },
    h("div", { class: "track" }, seg(0, n, "rgba(134,191,160,.65)", 0), seg(n, call, "rgba(227,184,98,.75)", 120), seg(call, s, "rgba(236,138,94,.8)", 220), seg(s, max, "rgba(238,90,82,.75)", 320)),
    h("div", { class: "pin", style: { left: "0%" } }),
    h("div", { class: "lbl now", style: { left: pos(now), top: "-22px" } }, `${start ? "Start" : "Now"} ${pct(now)}`),
    h("div", { class: "lbl c-notice", style: { left: pos(n), top: "36px" } }, `Notice ${pct(n, 0)}`),
    h("div", { class: "lbl c-call", style: { left: pos(call), top: "52px" } }, `Call ${pct(call)}`),
    s < max ? h("div", { class: "lbl c-sale", style: { left: pos(s), top: "36px" } }, `Sell ${pct(s, 0)}`) : null,
    startAt != null && !start ? h("div", { class: "tick", style: { left: pos(startAt) } }) : null,
    startAt != null && !start ? h("div", { class: "lbl faint", style: { left: pos(startAt), top: "36px" } }, `Start ${pct(startAt)}`) : null);
  requestAnimationFrame(() => requestAnimationFrame(() => { el.querySelector(".pin").style.left = pos(now); }));
  return el;
}

// ---------------------------------------------------------------- margin-call outlook
// Expected new margin calls on each of the next calendar days: each loan's chance of a call
// within 5, 21 and 63 sessions (interpolated), counted on its market's trading days, summed
// across loans not yet called. Returns [{date, expected, byLoan}].
export function expectedCallsByDay(loans, days = 30) {
  const out = [];
  const F = (l, t) => {
    const pts = [[0, 0], [5, l.p5 ?? 0], [21, l.p21 ?? l.p5 ?? 0], [63, l.pTerm ?? l.p21 ?? 0]];
    for (let i = 1; i < pts.length; i++) if (t <= pts[i][0]) { const [a, fa] = pts[i - 1], [b, fb] = pts[i]; return fa + (fb - fa) * (t - a) / (b - a); }
    return pts[pts.length - 1][1];
  };
  const sessions = {};
  const d = new Date(); d.setHours(12, 0, 0, 0);
  for (let k = 1; k <= days; k++) {
    d.setDate(d.getDate() + 1);
    const day = { date: new Date(d), expected: 0, byLoan: [] };
    for (const l of loans) {
      const trading = l.market === "CRYPTO" || d.getDay() % 6 !== 0;
      const before = sessions[l.id] || 0, after = before + (trading ? 1 : 0);
      sessions[l.id] = after;
      const inc = after > before ? Math.max(0, F(l, after) - F(l, before)) : 0;
      if (inc > 0) { day.expected += inc; day.byLoan.push([l, inc]); }
    }
    out.push(day);
  }
  return out;
}
