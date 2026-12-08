import { h, icon, toast, chip, stagger, emptyState, ago, dateFmt, timeFmt, field, modal, popMenu } from "../ui.js";
import { api } from "../api.js";
import { withData } from "../main.js";
import { pageHead, panelHead, btn } from "./common.js";

const TYPES = [["*", "Everything"], ["loan.margin_call_warning", "Advance notices"], ["loan.recommendation", "Recommendations"], ["loan.call_issued", "Margin calls issued"],
  ["loan.recovery_order_approved", "Released sale orders"], ["loan.stage_changed", "Risk stage changes"], ["loan.stress_test_completed", "Stress tests"], ["loan.booked", "Loans booked"]];
const MARKETS = [["NGX", "NGX · Nigerian Exchange", "Bid/ask quotes · ±10% daily limits · T+2"], ["US", "US · NYSE & Nasdaq", "Live bid/ask · T+1"], ["CRYPTO", "Crypto", "Bid/ask every 5 min · 24/7 · T+0"]];

export async function mount(root, params, ctx) {
  const paths = ["!/webhooks/endpoints", "!/webhooks/deliveries?limit=30", "/keys", ...MARKETS.map(([m]) => `/market-data/status?market=${m}`), "/scope"];
  const w = await withData(root, ctx, paths, (eps, dels, keys, a, b, c, scope) => render(eps?.endpoints || [], dels?.deliveries || [], keys?.keys || [], [a, b, c], scope, () => w && w.refresh()),
    { layout: "main", optional: paths, poll: 30000 });
}

function render(endpoints, deliveries, keys, feeds, scope, refresh) {
  const active = endpoints.filter((e) => e.active);
  const ok = deliveries.filter((d) => ["delivered", "succeeded"].includes(d.status)).length;
  const failing = deliveries.length - ok;
  const enabled = Object.keys(scope?.scope?.markets || { NGX: 1, US: 1, CRYPTO: 1 });

  const keyRows = keys.filter((k) => !k.revoked_at);
  const keysP = h("div", { class: "panel" }, panelHead("API keys", h("span", { class: "xs" }, `${keyRows.length} active`)),
    keyRows.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ...["Name", "Key", "Access", "Last used"].map((t) => h("th", null, t)))),
      h("tbody", null, keyRows.map((k) => h("tr", null, h("td", null, k.label || "Key"), h("td", { class: "mono small faint" }, `${k.key_id.slice(0, 8)}····${k.key_id.slice(-4)}`),
        h("td", { class: "small" }, { client: "Read + decide", readonly: "Read only", admin: "Administrator" }[k.role] || k.role),
        h("td", { class: "mono small faint" }, k.last_used_at ? ago(k.last_used_at) : "never")))))
      : h("div", { class: "small muted" }, "No keys yet."),
    h("div", { class: "xs mt16", style: "line-height:1.6" }, "Keys connect your core banking or risk systems. Your Lombard administrator issues and rotates them; the secret is shown once, when issued."));

  const hooks = h("div", { class: "panel" }, panelHead("Webhooks", active.length ? chip(failing ? "notice" : "ok", failing ? `${failing} retrying` : "Delivering") : chip("neutral", "Not set up")),
    endpoints.length ? h("div", { class: "cardlist" }, endpoints.map((e) => {
      const more = h("button", { class: "iconbtn", style: "width:32px;height:32px", "aria-label": "More" }, icon("more", 16));
      more.addEventListener("click", () => popMenu(more, [{ label: "Deactivate", icon: "x", run: () => removeHook(e, refresh) }]));
      return h("div", { class: "optcard", style: "align-items:flex-start" }, h("div", { class: "grow" }, h("div", { class: "mono", style: "font-size:13.5px;word-break:break-all" }, e.url),
        h("div", { class: "xs mt8" }, `${e.active ? "Signed · retries for 24h" : "Inactive"} · added ${dateFmt(e.created_at)}`),
        h("div", { class: "row wrap mt12", style: "gap:6px" }, (e.event_types || ["*"]).map((t) => h("span", { class: "evchip" }, t === "*" ? "all events" : t)))), e.active ? more : chip("neutral", "Inactive"));
    })) : emptyState("plug", "No endpoint yet", "Add the HTTPS address where your systems receive Lombard's advisories."),
    deliveries.length ? h("div", { class: "mt16" }, h("div", { class: "overline", style: "margin-bottom:6px;color:var(--t3)" }, "Recent deliveries"),
      h("div", { class: "feed" }, deliveries.slice(0, 5).map((d) => h("div", { class: "ev", style: "grid-template-columns:10px 1fr auto auto;gap:12px" },
        h("i", { style: { background: ["delivered", "succeeded"].includes(d.status) ? "var(--ok)" : d.status === "failed" ? "var(--sale)" : "var(--notice)" } }),
        h("span", { class: "mono small" }, (d.event_id || "").slice(0, 22)), h("span", { class: `mono small ${String(d.last_status_code || "").startsWith("2") ? "c-ok" : "faint"}` }, d.last_status_code ?? "—"),
        h("span", { class: "xs" }, timeFmt(d.delivered_at || d.created_at)))))) : null,
    h("div", { class: "row mt16" }, btn("Add endpoint", { icon: "plus", size: "s", onclick: () => addHook(refresh) })));

  const exec = h("div", { class: "panel" }, panelHead("Execution & custody", h("span", { class: "xs" }, "where sale orders go")),
    h("div", { class: "optcard" }, h("div", { class: "row", style: "gap:14px" }, h("div", { class: "logo" }, icon("send", 18)),
      h("div", null, h("div", null, "Your systems, by webhook"), h("div", { class: "small faint mt8" }, "Released sale orders arrive as signed events; your integration places them with your broker or custodian")),
    ), active.length ? chip("ok", "Connected") : chip("neutral", "Not connected")),
    h("div", { class: "optcard mt12" }, h("div", { class: "row", style: "gap:14px" }, h("div", { class: "logo" }, icon("layers", 18)),
      h("div", null, h("div", null, "Direct broker or CSCS connection"), h("div", { class: "small faint mt8" }, "Lombard can hand orders straight to a broker API or confirm holdings with the custodian"))), chip("neutral", "Ask us")),
    h("div", { class: "xs mt16", style: "line-height:1.6" }, "Lombard never places orders itself: it advises, and your systems or people act."));

  const data = h("div", { class: "panel" }, panelHead("Market data", chip("ok", `${MARKETS.filter(([m], i) => enabled.includes(m) && feeds[i]).length} feeds live`)),
    h("div", { class: "cardlist" }, MARKETS.map(([m, name, sub], i) => {
      const f = feeds[i], syms = Object.values(f?.symbols || {}), fresh = syms.filter((x) => x.fresh).length;
      const last = syms.map((x) => x.last_ingested_at).filter(Boolean).sort().pop();
      const on = enabled.includes(m) && f;
      return h("div", { class: "optcard" }, h("div", { class: "row", style: "gap:12px" }, h("span", { class: "live-dot", style: on && fresh === syms.length ? "" : "background:var(--notice);animation:none" }),
        h("div", null, h("div", null, name), h("div", { class: "small faint mt8" }, on ? `${sub} · ${fresh}/${syms.length} instruments current` : "Not enabled for your institution"))),
      h("div", { style: "text-align:right" }, h("div", { class: "xs" }, "updated"), h("div", { class: "mono small mt8" }, last ? ago(last) : "—")));
    })));

  return h("div", null, pageHead("Integrations", ["Connect Lombard to your core banking, brokers, custodians and data"], [h("a", { class: "btn", href: "/docs", target: "_blank", rel: "noopener" }, h("span", null, "API reference"))]),
    h("div", { class: "grid g-half" }, stagger(h("div", { class: "col" }, keysP, exec)), stagger(h("div", { class: "col" }, hooks, data))));
}

function addHook(refresh) {
  const url = h("input", { placeholder: "https://your-system.example/lombard/events", type: "url" });
  const chosen = new Set(["*"]);
  const boxes = h("div", { class: "row wrap", style: "gap:8px;margin-top:14px" }, TYPES.map(([v, label]) => {
    const b = h("button", { class: `fchip ${chosen.has(v) ? "on" : ""}`, onclick: () => { if (chosen.has(v)) chosen.delete(v); else chosen.add(v); b.classList.toggle("on"); } }, label);
    return b;
  }));
  modal({ title: "Add a webhook endpoint", width: "600px", body: h("div", null, field("Endpoint URL", url), boxes),
    actions: [{ label: "Cancel", kind: "ghost" }, { label: "Add endpoint", kind: "primary", run: async () => {
      const out = await api.post("!/webhooks/endpoints", { url: url.value.trim(), event_types: chosen.size ? [...chosen] : ["*"] });
      await refresh(); showSecret(out);
    } }] });
}
function showSecret(out) {
  const copy = h("button", { class: "iconbtn", style: "width:32px;height:32px", title: "Copy", onclick: async () => { try { await navigator.clipboard.writeText(out.signing_secret || ""); toast("Signing secret copied", "ok"); } catch { toast("Copy isn't available here", "notice"); } } }, icon("copy", 14));
  modal({ title: "Endpoint added", body: h("div", null, h("p", { class: "muted", style: "margin:0 0 16px;line-height:1.6" }, "Store this signing secret in your system now, as it verifies each delivery and won't be shown again."),
    h("div", { class: "input", style: "font-family:var(--mono);font-size:13px" }, h("span", { style: "flex:1;overflow:hidden;text-overflow:ellipsis" }, out.signing_secret || ""), copy)), actions: [{ label: "I've stored it", kind: "primary" }] });
}
function removeHook(e, refresh) {
  modal({ title: "Deactivate this endpoint?", body: h("p", { class: "muted", style: "margin:0;line-height:1.6;word-break:break-all" }, `${e.url} will stop receiving events.`),
    actions: [{ label: "Cancel", kind: "ghost" }, { label: "Deactivate", kind: "danger", run: async () => { await api.del(`!/webhooks/endpoints/${encodeURIComponent(e.endpoint_id)}`); toast("Endpoint deactivated", "ok"); await refresh(); } }] });
}
