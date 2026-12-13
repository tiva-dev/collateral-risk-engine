import { h, money, pct, int, counter, areaChart, expectedCallsByDay, segmented, stagger, chip, icon, emptyState, dateFmt, ago, SYM, marketName } from "../ui.js";
import { withData, go } from "../main.js";
import { pageHead, panelHead, stat, loanRow, isLive, ltvCell, btn } from "./common.js";
import { api } from "../api.js";

// Four groups, not one button per market combination: a loan shows under every market its
// collateral is in (US + crypto under US and On-chain; naira loans under their collateral's market).
const GROUPS = [{ value: "all", label: "All markets" }, { value: "NGX", label: "NGX" }, { value: "US", label: "US" }, { value: "CRYPTO", label: "On-chain" }];
const partsOf = (m) => { const b = String(m || "").split("@")[0]; return b === "ALL" ? ["NGX", "US", "CRYPTO"] : b.split("+"); };
const FEEDS = ["NGX", "US", "CRYPTO"];          // data feeds (a multi-market loan uses its markets' feeds)
let filter = "all";

export async function mount(root, params, ctx) {
  const paths = ["/loans", "/recommendations?status=open", "/credits", ...FEEDS.map((m) => `/market-data/status?market=${m}`)];
  await withData(root, ctx, paths, (loans, recs, credits, ...feeds) => render(loans, recs, credits, feeds, ctx), { optional: paths.slice(2), poll: 30000 });
}

function render(loansR, recsR, credits, feeds, ctx) {
  const all = (loansR?.loans || []).map((l) => ({ raw: l, ...loanRow(l) }));
  const wrap = h("div");
  const body = h("div");
  const markets = [...new Set(all.map((l) => l.market))];
  if (!GROUPS.some((g) => g.value === filter)) filter = "all";
  const seg = segmented(GROUPS, filter, (v) => { filter = v; paint(); });
  const now = new Date();
  wrap.append(pageHead("Book overview", [
    h("span", { class: "row", style: "gap:8px" }, h("span", { class: "live-dot" }), api.mode() === "preview" ? "Preview" : "Live"),
    now.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }), now.toLocaleDateString("en-GB", { weekday: "short", day: "2-digit", month: "short", year: "numeric" }),
    `${all.filter(isLive).length} active loans`,
  ], [seg, btn("New assessment", { kind: "primary", onclick: () => go("#/originate") })]), body);

  function paint() {
    const rows = all.filter((l) => filter === "all" || partsOf(l.market).includes(filter));
    const live = rows.filter((l) => isLive(l.raw));
    if (!all.length) {
      body.replaceChildren(h("div", { class: "panel" }, emptyState("layers", "No loans yet", "Assess a borrower's portfolio to see how much you can lend against it. Booked loans are monitored here around the clock.",
        btn("Start an assessment", { kind: "primary", onclick: () => go("#/originate") }))));
      return;
    }
    const ccys = [...new Set(live.map((l) => l.ccy))];
    const main = ccys.includes("NGN") ? "NGN" : ccys[0] || "NGN";
    const inMain = live.filter((l) => l.ccy === main), other = live.filter((l) => l.ccy !== main);
    const sum = (xs, f) => xs.reduce((s, x) => s + (f(x) || 0), 0);
    const debt = sum(inMain, (l) => l.debt), value = sum(inMain, (l) => l.value);
    const otherDebt = sum(other, (l) => l.debt);
    const wl = (f) => { const d = sum(inMain.filter((l) => f(l) != null), (l) => l.debt); return d ? sum(inMain, (l) => (f(l) != null ? f(l) * l.debt : 0)) / d : null; };
    const startLtv = wl((l) => l.starting);

    // lending booked over time (principal at opening, less closed loans)
    const evts = [];
    for (const l of rows.filter((x) => x.ccy === main && x.opened)) { evts.push([l.opened, l.principal || 0]); if (l.raw.closed_on) evts.push([l.raw.closed_on, -(l.principal || 0)]); }
    evts.sort((a, b) => (a[0] < b[0] ? -1 : 1));
    const start = new Date(); start.setDate(start.getDate() - 90);
    const series = [], labels = [];
    for (let d = new Date(start); d <= new Date(); d.setDate(d.getDate() + 3)) {
      const k = d.toISOString().slice(0, 10);
      series.push(evts.filter((e) => e[0] <= k).reduce((s, e) => s + e[1], 0)); labels.push(dateFmt(k));
    }
    const grew = series[0] ? series[series.length - 1] / series[0] - 1 : null;

    const outstanding = h("div", { class: "panel" },
      panelHead("Outstanding lending", grew != null && isFinite(grew) ? chip(grew >= 0 ? "ok" : "notice", `${grew >= 0 ? "+" : ""}${pct(grew)} in 90 days`) : null),
      h("div", { class: "figure-xl num" }, h("span", { class: "ccy" }, SYM[main]), counter(debt, (v) => int(v))),
      h("div", { class: "muted mt12", style: "font-size:14px" }, `${live.length} active loan${live.length === 1 ? "" : "s"}${markets.length > 1 && filter === "all" ? ` across ${[...new Set(markets.flatMap(partsOf))].map((m) => (m === "CRYPTO" ? "on-chain" : m)).join(", ")} collateral` : ""}`,
        other.length ? h("span", { class: "faint" }, `  ·  plus ${money(otherDebt, other[0].ccy, { compact: true })} in ${other[0].ccy} loans (not converted)`) : null),
      h("div", { class: "mt20" }, areaChart(series, { labels, height: 120, fmt: (v) => money(v, main, { compact: true }), knots: [series.length - 1] })),
      h("div", { class: "divider" }),
      h("div", { class: "stats" },
        stat("Collateral value", counter(value, (v) => money(v, main, { compact: true })), "latest monitoring"),
        stat("Weighted LTV", counter(wl((l) => l.ltv) ?? 0, (v) => pct(v)), startLtv != null ? `at start ${pct(startLtv)}` : "debt-weighted"),
        stat("Average call level", counter(wl((l) => l.call) ?? 0, (v) => pct(v)), "across book"),
        stat("Cushion to call", counter((wl((l) => l.fall) ?? 0) * 100, (v) => `${v.toFixed(1)} pts`), "fall before a call")));

    const attention = rows.filter((l) => (isLive(l.raw) && (l.stage >= 1 || l.state !== "active")) || l.state === "evaluated")
      .sort((a, b) => (b.state === "in_recovery") - (a.state === "in_recovery") || b.stage - a.stage || (b.ltv || 0) - (a.ltv || 0)).slice(0, 6);
    const needs = h("div", { class: "panel" }, panelHead("Needs attention", h("button", { class: "link", onclick: () => go("#/calls") }, "All margin calls")),
      attention.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, h("th", null, "Stage"), h("th", null, "Borrower · Loan"), h("th", null, "LTV now / call"), h("th", null, "Next"), h("th", null, ""))),
        h("tbody", null, attention.map((l) => h("tr", { class: "click", onclick: () => go(l.href) },
          h("td", null, chip(l.tone.t, l.tone.label)), h("td", null, h("div", null, l.borrower), h("div", { class: "sub" }, `${l.id} · ${marketName(l.market)}`)),
          h("td", null, l.ltv != null ? ltvCell(l.ltv, l.call, l.tone.t) : h("span", { class: "faint mono" }, "offer")),
          h("td", { class: "small" }, nextStep(l)), h("td", { class: "r" }, h("span", { class: "rowgo" }, icon("arrow", 14)))))))
        : emptyState("check", "Nothing needs you right now", "Every loan is above its notice level. You'll be told the moment one needs a decision."));

    // health
    const g = { ok: [], notice: [], call: [], sale: [] };
    live.forEach((l) => (g[l.tone.t] || g.ok).push(l));
    const segs = [["ok", "Healthy", "var(--ok)"], ["notice", "Notice", "var(--notice)"], ["call", "Margin call", "var(--call)"], ["sale", "Sell now", "var(--sale)"]];
    const health = h("div", { class: "panel" }, panelHead("Loan health", h("span", { class: "xs" }, `${live.length} loans`)),
      h("div", { class: "healthbar" }, segs.map(([k, , c], i) => (g[k].length ? h("i", { style: { flex: g[k].length, background: c, animationDelay: `${i * 90}ms` } }) : null))),
      h("div", { class: "stats" }, segs.map(([k, label, c]) => h("div", { class: "stat" }, h("div", { class: "row small", style: "gap:7px" }, h("span", { style: { width: "6px", height: "6px", borderRadius: "50%", background: c } }), label),
        h("div", { class: "figure-m mt8" }, counter(g[k].length, (v) => int(v))), h("div", { class: "sub" }, money(g[k].reduce((s, l) => s + (l.debt || 0) * (l.ccy === main ? 1 : 0), 0), main, { compact: true }))))));

    // Margin-call outlook (as designed): expected new calls on each of the next 30 days, the
    // most likely five-day window highlighted, and one plain sentence.
    const calledNow = (l) => l.stage >= 3 || l.state !== "active" || (l.fall != null && l.fall <= 0);
    const notCalled = live.filter((l) => !calledNow(l));
    const days = expectedCallsByDay(notCalled, 30);
    const total = days.reduce((a, d) => a + d.expected, 0);
    let wStart = 0, wBest = -1;
    for (let k = 0; k + 5 <= days.length; k++) { const w = days.slice(k, k + 5).reduce((a, d) => a + d.expected, 0); if (w > wBest) { wBest = w; wStart = k; } }
    const win = days.slice(wStart, wStart + 5);
    const contrib = {};
    win.forEach((d) => d.byLoan.forEach(([l, v]) => { contrib[l.id] = contrib[l.id] || [l, 0]; contrib[l.id][1] += v; }));
    const top = Object.values(contrib).sort((a, b) => b[1] - a[1]).filter(([, v]) => v >= 0.05).slice(0, 2).map(([l]) => l.borrower);
    const onNotice = notCalled.filter((l) => l.tone.t === "notice").length;
    const fmtD = (d) => d.toLocaleDateString("en-GB", { day: "2-digit", month: "short" });
    const mxD = Math.max(...days.map((d) => d.expected), 1e-9);
    const tip = h("div", { class: "tip", style: "opacity:0" });
    const bars = h("div", { class: "outlook-bars" }, days.map((d, i) => {
      const bar = h("i", { class: i >= wStart && i < wStart + 5 && wBest > 0.05 ? "peak" : "", style: { height: `${Math.max(7, (d.expected / mxD) * 100)}%`, animationDelay: `${i * 18}ms` } });
      bar.addEventListener("mouseenter", () => { tip.textContent = `${fmtD(d.date)} · ${d.expected < 0.01 ? "no calls expected" : `${d.expected.toFixed(2)} expected`}`; tip.style.left = `${bar.offsetLeft + bar.offsetWidth / 2}px`; tip.style.top = `${bar.offsetTop}px`; tip.style.opacity = 1; });
      bar.addEventListener("mouseleave", () => { tip.style.opacity = 0; });
      return bar;
    }));
    const sentence = total < 0.05
      ? "No margin calls are expected in the next 30 days. Borrowers get advance notice 5 sessions ahead."
      : `Most likely calls: around ${fmtD(win[0].date)} to ${fmtD(win[win.length - 1].date)}${top.length ? `, mostly ${top.join(" and ")}` : ""}${onNotice ? ` (${onNotice} loan${onNotice === 1 ? "" : "s"} on notice)` : ""}. Borrowers get advance notice 5 sessions ahead.`;
    const outlook = h("div", { class: "panel" }, panelHead("Margin-call outlook · next 30 days", h("span", { class: "xs c-champ" }, `${total < 0.05 ? "none" : total.toFixed(1)} expected`)),
      h("div", { style: "position:relative" }, bars, tip),
      h("div", { class: "row between xs mt8" }, h("span", null, "tomorrow"), h("span", null, fmtD(days[days.length - 1].date))),
      h("p", { class: "small", style: "margin:16px 0 0;line-height:1.6" }, sentence));

    const feedRows = FEEDS.map((m, i) => [m, feeds[i]]).filter(([m, f]) => f && (markets.some((x) => x.split("@")[0].split("+").includes(m)) || Object.keys(f.symbols || {}).length));
    const feedsPanel = h("div", { class: "panel" }, panelHead("Markets & data", (() => {
      const stale = feedRows.some(([, f]) => Object.values(f.symbols || {}).some((s) => !s.fresh));
      return chip(stale ? "notice" : "ok", stale ? "Some data delayed" : "All feeds current");
    })()),
      feedRows.length ? h("div", { class: "feed" }, feedRows.map(([m, f]) => {
        const syms = Object.values(f.symbols || {}), fresh = syms.filter((s) => s.fresh).length;
        const last = syms.map((s) => s.last_ingested_at).filter(Boolean).sort().pop();
        return h("div", { class: "ev", style: "grid-template-columns:10px 1fr auto" }, h("i", { style: { background: fresh === syms.length ? "var(--ok)" : "var(--notice)" } }),
          h("div", null, h("div", { class: "t" }, m === "CRYPTO" ? "On-chain (crypto)" : m), h("div", { class: "d" }, `${fresh}/${syms.length} instruments current · as of ${dateFmt(f.as_of)}`)),
          h("div", { class: "w" }, last ? `updated ${ago(last)}` : f.source || ""));
      })) : h("div", { class: "small muted" }, "Market data status appears here once your markets are configured."));

    const used = (credits?.entries || []).filter((e) => e.credits < 0 && Date.now() - Date.parse(e.created_at) < 30 * 864e5).reduce((s, e) => s - e.credits, 0);
    const creditsPanel = credits ? h("div", { class: "panel" }, panelHead("Stress-test credits", h("button", { class: "link", onclick: () => go("#/stress") }, "Manage")),
      h("div", { class: "row between", style: "align-items:flex-end" }, h("div", null, h("div", { class: "figure-l" }, counter(credits.balance, (v) => int(v))),
        h("div", { class: "small muted mt8" }, `credits${used ? ` · ~${Math.max(1, Math.round((credits.balance / used) * 30 / 7))} weeks at current use` : ""}`)),
        h("div", { style: "text-align:right" }, h("div", { class: "xs" }, "Used in 30 days"), h("div", { class: "mono mt8" }, int(used))))) : null;

    body.replaceChildren(h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, outstanding, needs)), stagger(h("div", { class: "col" }, health, outlook, feedsPanel, creditsPanel))));
  }
  paint();
  return wrap;
}

function nextStep(l) {
  if (l.state === "evaluated") return "Offer ready to book";
  if (l.state === "in_recovery") return "Sale in progress";
  if (l.stage >= 4) return "Sale advisory open";
  if (l.stage === 3) return "Margin call · awaiting cure";
  if (l.stage >= 1) return l.p5 != null ? `Call chance this week ${pct(l.p5, 0)}` : "Notice issued";
  return l.action || "";
}
