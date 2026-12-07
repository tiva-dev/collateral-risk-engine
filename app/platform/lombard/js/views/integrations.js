import { h, icon, toast, chip, stagger, emptyState, ago, dateFmt, field, modal } from "../ui.js";
import { api, session } from "../api.js";
import { withData } from "../main.js";
import { pageHead, panelHead, btn } from "./common.js";

const TYPES = [["*", "Everything"], ["loan.recommendation", "Recommendations (calls and sales)"], ["loan.recovery_order_approved", "Released sale orders"], ["loan.call_issued", "Margin calls issued"], ["loan.stage_changed", "Risk stage changes"], ["loan.booked", "Loans booked"]];

export async function mount(root, params, ctx) {
  const paths = ["!/webhooks/endpoints", "!/webhooks/deliveries?limit=20", "/whoami", ...["NGX", "US", "CRYPTO"].map((m) => `/market-data/status?market=${m}`)];
  const w = await withData(root, ctx, paths, (eps, dels, who, ...feeds) => render(eps?.endpoints || [], dels?.deliveries || [], who, feeds, () => w && w.refresh()), { layout: "main", optional: paths.filter((p) => p !== "/whoami"), poll: 30000 });
}

function render(endpoints, deliveries, who, feeds, refresh) {
  const active = endpoints.filter((e) => e.active);
  const failing = deliveries.filter((d) => d.status !== "delivered" && d.status !== "succeeded").length;
  const hooks = h("div", { class: "panel" }, panelHead("Event delivery · webhooks", btn("Add endpoint", { icon: "plus", size: "s", onclick: () => add() })),
    h("p", { class: "muted small", style: "margin:0 0 16px;line-height:1.6" }, "Lombard posts every advisory to your systems, signed so you can verify it came from us. After the required approvals, released sale orders arrive here too — your integration can place them through your broker or CSCS automatically, or route them to a person first."),
    endpoints.length ? h("div", { class: "feed" }, endpoints.map((e) => h("div", { class: "ev", style: "grid-template-columns:10px 1fr auto" }, h("i", { style: { background: e.active ? "var(--ok)" : "var(--t3)" } }),
      h("div", null, h("div", { class: "t mono", style: "font-size:13px;word-break:break-all" }, e.url), h("div", { class: "d" }, `${(e.event_types || []).join(", ") || "*"} · added ${dateFmt(e.created_at)}`)),
      e.active ? h("button", { class: "btn ghost s", onclick: () => remove(e) }, h("span", null, "Deactivate")) : chip("neutral", "Inactive"))))
      : emptyState("plug", "No endpoints yet", "Add the HTTPS address where your systems receive Lombard's advisories."));

  const delivered = h("div", { class: "panel" }, panelHead("Recent deliveries", failing ? chip("notice", `${failing} retrying`) : deliveries.length ? chip("ok", "All delivered") : null),
    deliveries.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, h("th", null, "Event"), h("th", null, "Status"), h("th", { class: "r" }, "Response"), h("th", { class: "r" }, "Attempts"), h("th", { class: "r" }, "When"))),
      h("tbody", null, deliveries.slice(0, 10).map((d) => h("tr", null, h("td", { class: "mono small" }, (d.event_id || "").slice(0, 18)), h("td", null, chip(d.status === "delivered" || d.status === "succeeded" ? "ok" : d.status === "failed" ? "sale" : "notice", d.status)),
        h("td", { class: "r mono small" }, d.last_status_code ?? "—"), h("td", { class: "r mono small" }, d.attempts), h("td", { class: "r small muted" }, ago(d.delivered_at || d.created_at))))))
      : h("div", { class: "muted small" }, "Deliveries appear here once an endpoint is active."));

  const s = session.current();
  const base = `${location.origin}/product`;
  const copy = (text, what) => h("button", { class: "iconbtn", style: "width:32px;height:32px", title: `Copy ${what}`, onclick: async () => { try { await navigator.clipboard.writeText(text); toast(`${what} copied`, "ok"); } catch { toast("Copy isn't available here", "notice"); } } }, icon("copy", 14));
  const access = h("div", { class: "panel" }, panelHead("API access", chip(s?.mode === "preview" ? "brand" : "ok", s?.mode === "preview" ? "Preview" : "Live")),
    h("dl", { class: "kv" },
      h("dt", null, "Base URL"), h("dd", { class: "row", style: "justify-content:flex-end;gap:8px" }, h("span", { class: "mono small" }, base), copy(base, "Base URL")),
      h("dt", null, "Institution"), h("dd", { class: "mono small" }, who?.tenant_id || "—"),
      h("dt", null, "This key"), h("dd", { class: "mono small" }, who?.key_id || "—"),
      h("dt", null, "Roles"), h("dd", { class: "small" }, (who?.product_roles || []).join(", ") || "—")),
    h("div", { class: "row mt20", style: "gap:10px" }, h("a", { class: "btn s", href: "/docs", target: "_blank", rel: "noopener" }, icon("doc", 15), h("span", null, "API reference"))),
    h("div", { class: "xs mt16", style: "line-height:1.7" }, "Keys are issued and rotated by your Lombard administrator. Lombard never shows a key after it's issued."));

  const names = { NGX: "NGX", US: "US", CRYPTO: "Crypto" };
  const data = h("div", { class: "panel" }, panelHead("Market data"), h("div", { class: "feed" }, ["NGX", "US", "CRYPTO"].map((m, i) => {
    const f = feeds[i]; const syms = Object.values(f?.symbols || {}); const fresh = syms.filter((x) => x.fresh).length;
    return h("div", { class: "ev", style: "grid-template-columns:10px 1fr auto" }, h("i", { style: { background: !f ? "var(--t3)" : fresh === syms.length && syms.length ? "var(--ok)" : "var(--notice)" } }),
      h("div", null, h("div", { class: "t" }, names[m]), h("div", { class: "d" }, f ? `${fresh}/${syms.length} instruments current · ${f.source || ""}` : "not enabled for your institution")),
      h("div", { class: "w" }, f ? `as of ${dateFmt(f.as_of)}` : ""));
  })));

  function add() {
    const url = h("input", { placeholder: "https://your-system.example/lombard/events", type: "url" });
    const chosen = new Set(["*"]);
    const boxes = h("div", { class: "grid", style: "grid-template-columns:1fr 1fr;gap:8px;margin-top:14px" }, TYPES.map(([v, label]) => {
      const c = h("input", { type: "checkbox", checked: chosen.has(v) });
      c.addEventListener("change", () => { if (c.checked) chosen.add(v); else chosen.delete(v); });
      return h("label", { class: "row small", style: "gap:8px;cursor:pointer" }, c, label);
    }));
    modal({ title: "Add a webhook endpoint", body: h("div", null, field("Endpoint URL", url), boxes),
      actions: [{ label: "Cancel", kind: "ghost" }, { label: "Add endpoint", kind: "primary", run: async () => {
        const out = await api.post("!/webhooks/endpoints", { url: url.value.trim(), event_types: chosen.size ? [...chosen] : ["*"] });
        await refresh();
        showSecret(out);
      } }] });
  }
  function showSecret(out) {
    const sec = h("div", { class: "input", style: "font-family:var(--mono);font-size:13px" }, h("span", { style: "flex:1;overflow:hidden;text-overflow:ellipsis" }, out.signing_secret || ""), copy(out.signing_secret || "", "Signing secret"));
    modal({ title: "Endpoint added", body: h("div", null, h("p", { class: "muted", style: "margin:0 0 16px;line-height:1.6" }, "Store this signing secret in your system now — it's used to verify each delivery and won't be shown again."), sec),
      actions: [{ label: "I've stored it", kind: "primary" }] });
  }
  function remove(e) {
    modal({ title: "Deactivate this endpoint?", body: h("p", { class: "muted", style: "margin:0;line-height:1.6;word-break:break-all" }, `${e.url} will stop receiving events. Undelivered events are not resent elsewhere.`),
      actions: [{ label: "Cancel", kind: "ghost" }, { label: "Deactivate", kind: "danger", run: async () => { await api.del(`!/webhooks/endpoints/${encodeURIComponent(e.endpoint_id)}`); toast("Endpoint deactivated", "ok"); await refresh(); } }] });
  }

  return h("div", null, pageHead("Integrations", [`${active.length} active endpoint${active.length === 1 ? "" : "s"}`, failing ? `${failing} deliveries retrying` : "deliveries healthy", "signed webhooks"]),
    h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, hooks, delivered)), stagger(h("div", { class: "col" }, access, data))));
}
