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
  await withData(root, ctx, ["/whoami", "/events?limit=200", "/members"], (who, ev, mem) => render(who, ev?.events || [], mem?.members || null), { layout: "main", optional: ["/events?limit=200", "/members"] });
}

const ACCESS = { viewer: ["Viewer", "neutral"], operator: ["Operator", "info"], approver: ["Approver", "brand"] };
function render(who, events, members) {
  const s = session.current();
  const roles = who.product_roles || [];
  const name = who.person || s?.who?.person || (s?.mode === "preview" ? "Preview user" : "Access key");
  const me = h("div", { class: "panel" }, panelHead("Your access", chip(s?.mode === "preview" ? "brand" : "ok", s?.mode === "preview" ? "Preview" : "Signed in")),
    h("div", { class: "row" }, h("div", { class: "avatar", style: "width:52px;height:52px;font-size:16px" }, initials(name)), h("div", null, h("div", { style: "font-size:18px" }, name), h("div", { class: "xs mt8" }, who.email ? `${who.email} · signed in with Google` : `${who.tenant_id} · key ${who.key_id}`))),
    h("div", { class: "feed mt16" }, (roles.length ? roles : ["—"]).map((r) => h("div", { class: "ev", style: "grid-template-columns:10px 1fr" }, h("i", { style: { background: "var(--champ)" } }),
      h("div", null, h("div", { class: "t" }, ROLES[r]?.[0] || r), h("div", { class: "d", style: "font-family:var(--sans);font-size:12.5px" }, ROLES[r]?.[1] || ""))))),
    h("div", { class: "row mt20" }, btn(s?.mode === "preview" ? "Leave preview" : "Sign out", { icon: "out", onclick: () => { api.signOut(); go("#/signin"); } })));

  const active = (members || []).filter((m) => m.status === "active");
  const team = h("div", { class: "panel" }, panelHead("Team", h("span", { class: "xs" }, `${active.length} member${active.length === 1 ? "" : "s"} · Google sign-in`)),
    active.length ? h("div", { class: "feed" }, active.map((m) => h("div", { class: "ev", style: "grid-template-columns:36px 1fr auto;align-items:center" },
      h("div", { class: "avatar", style: "width:32px;height:32px" }, initials(m.display_name)),
      h("div", null, h("div", { class: "t" }, m.display_name), h("div", { class: "d" }, `${m.email}${m.last_signin_at ? ` · last in ${dateFmt(m.last_signin_at)}` : " · not signed in yet"}`)),
      chip(ACCESS[m.access]?.[1] || "neutral", ACCESS[m.access]?.[0] || m.access))))
      : h("div", { class: "muted small" }, "No members yet. Your Lombard administrator adds the people who sign in with Google."),
    h("ul", { class: "bullets mt20" }, h("li", null, "Viewers read; operators assess, book and raise decisions; approvers also approve policies and sales."),
      h("li", null, "A policy version can't be approved by its author, and a sale needs approvals from distinct people."),
      h("li", null, "To add or remove someone, ask your Lombard administrator.")));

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
