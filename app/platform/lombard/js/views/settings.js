import { h, icon, chip, stagger, ago, dateFmt, timeFmt, initials, emptyState } from "../ui.js";
import { api, session } from "../api.js";
import { withData, go } from "../main.js";
import { pageHead, panelHead, btn, eventInfo } from "./common.js";

const ROLES = {
  operator: ["Operator", "Assess borrowers, book loans, run stress tests, approve notices and margin calls."],
  approver: ["Approver", "Approve policy versions and sales. Every sale needs distinct people (four-eyes)."],
  admin: ["Administrator", "Issues keys and credits for the institution."],
  integration: ["Integration", "A system credential that can only submit external events."],
};
let q = "";

export async function mount(root, params, ctx) {
  await withData(root, ctx, ["/whoami", "/events?limit=200"], (who, ev) => render(who, ev?.events || []), { layout: "main", optional: ["/events?limit=200"] });
}

function render(who, events) {
  const s = session.current();
  const roles = who.product_roles || [];
  const name = s?.who?.person || (s?.mode === "preview" ? "Preview user" : "Access key");
  const me = h("div", { class: "panel" }, panelHead("Your access", chip(s?.mode === "preview" ? "brand" : "ok", s?.mode === "preview" ? "Preview" : "Signed in")),
    h("div", { class: "row" }, h("div", { class: "avatar", style: "width:52px;height:52px;font-size:16px" }, initials(name)), h("div", null, h("div", { style: "font-size:18px" }, name), h("div", { class: "xs mt8" }, `${who.tenant_id} · key ${who.key_id}`))),
    h("div", { class: "feed mt16" }, (roles.length ? roles : ["—"]).map((r) => h("div", { class: "ev", style: "grid-template-columns:10px 1fr" }, h("i", { style: { background: "var(--champ)" } }),
      h("div", null, h("div", { class: "t" }, ROLES[r]?.[0] || r), h("div", { class: "d", style: "font-family:var(--sans);font-size:12.5px" }, ROLES[r]?.[1] || ""))))),
    h("div", { class: "row mt20" }, btn(s?.mode === "preview" ? "Leave preview" : "Sign out", { icon: "out", onclick: () => { api.signOut(); go("#/signin"); } })));

  const team = h("div", { class: "panel" }, panelHead("Team & sign-in"),
    h("div", { class: "banner brand" }, icon("users", 18), h("div", null, h("div", null, "Personal accounts with single sign-on are coming next"), h("div", { class: "small muted mt8" }, "Today each person signs in with an access key bound to them, issued by your Lombard administrator. Approvals are recorded against that person."))),
    h("ul", { class: "bullets mt20" }, h("li", null, "Keys are held for this browser tab only and cleared when you sign out."), h("li", null, "A policy version can't be approved by its author."), h("li", null, "A sale needs approvals from distinct people, as your policy sets.")));

  const list = h("div", { class: "feed" });
  const search = h("input", { placeholder: "Filter by loan or event", value: q });
  const paint = () => {
    const rows = events.filter((e) => !q || `${e.loan_id || ""} ${e.type}`.toLowerCase().includes(q.toLowerCase()));
    list.replaceChildren(...(rows.length ? rows.slice(0, 60).map((e) => { const i = eventInfo(e); return h("div", { class: "ev", style: e.loan_id ? "cursor:pointer" : "", onclick: () => e.loan_id && go(`#/loans/${encodeURIComponent(e.loan_id)}`) },
      h("i", { style: { background: i.color } }), h("div", null, h("div", { class: "t" }, i.title), h("div", { class: "d" }, [e.loan_id, i.detail, e.engine].filter(Boolean).join(" · "))), h("div", { class: "w" }, `${dateFmt(e.created_at)} ${timeFmt(e.created_at)}`)); })
      : [emptyState("doc", "No events match", "")]));
  };
  search.addEventListener("input", () => { q = search.value; paint(); });
  paint();
  const audit = h("div", { class: "panel" }, panelHead("Activity & audit trail", h("div", { class: "input", style: "height:38px;width:260px" }, icon("search", 15), search)), list);

  return h("div", null, pageHead("Settings & team", [who.tenant_id, `${events.length} recent events`]),
    h("div", { class: "grid g-main" }, stagger(h("div", { class: "col" }, audit)), stagger(h("div", { class: "col" }, me, team))));
}
