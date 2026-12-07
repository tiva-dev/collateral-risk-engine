import { h, icon, toast } from "../ui.js";
import { api } from "../api.js";

export function mount(root, params, ctx) {
  const key = h("input", { type: "password", placeholder: "cri_live_…", autocomplete: "off", spellcheck: false, "aria-label": "Access key" });
  const err = h("div", { class: "err hide" });
  const go = h("button", { class: "btn primary block", type: "submit" }, h("span", null, "Sign in"));
  const form = h("form", { class: "card swap", onsubmit: async (e) => {
    e.preventDefault(); err.classList.add("hide");
    const k = key.value.trim(); if (!k) { key.parentElement.classList.add("invalid"); key.focus(); return; }
    go.classList.add("busy");
    try {
      await api.signInWithKey(k);
      toast("Signed in", "ok");
      ctx.go("#/overview");
    } catch (ex) {
      err.textContent = ex.status === 401 || ex.status === 403 ? "That access key wasn't accepted. Check it and try again." : ex.message;
      err.classList.remove("hide"); key.parentElement.classList.add("invalid");
    } finally { go.classList.remove("busy"); }
  } },
    h("div", { class: "row", style: "margin-bottom:36px" }, h("div", { class: "mark" }, "L"), h("div", { class: "wordmark" }, "Lombard")),
    h("h3", null, "Sign in to your institution"),
    h("p", { class: "muted", style: "margin:0 0 28px;font-size:14px" }, "Use the access key issued to you by your Lombard administrator."),
    h("div", { class: "field" }, h("label", null, "Access key"), h("div", { class: "input" }, icon("key", 16), key)),
    h("div", { class: "mt12" }, err),
    h("div", { class: "mt20" }, go),
    h("div", { class: "or" }, "or"),
    h("button", { class: "btn block", type: "button", onclick: () => { api.signInPreview(); ctx.go("#/overview"); } }, icon("spark", 16), h("span", null, "Explore with sample data")),
    h("p", { class: "xs", style: "margin-top:28px;line-height:1.7" }, "Advisory only: Lombard recommends; your institution decides and executes. Keys are kept for this browser tab only."));
  key.addEventListener("input", () => key.parentElement.classList.remove("invalid"));
  root.append(h("div", { class: "signin" },
    h("section", { class: "hero" },
      h("div", { class: "row" }, h("div", { class: "mark" }, "L"), h("div", { class: "wordmark" }, "Lombard")),
      h("div", { class: "stagger", ref: (el) => requestAnimationFrame(() => [...el.children].forEach((c, i) => c.style.setProperty("--i", i))) },
        h("h2", null, "Lend against securities ", h("em", null, "with certainty.")),
        h("p", null, "How much you can lend against a portfolio, the moment a margin call becomes necessary, and exactly what to sell when it does — across NGX, US equities and crypto."),
        h("div", { class: "row mt24", style: "gap:28px" },
          ...[["Time to cash", "per holding, at live bids"], ["Early notice", "5 sessions ahead"], ["Four-eyes", "on every sale"]].map(([a, b]) => h("div", null, h("div", { style: "font-size:15px" }, a), h("div", { class: "xs mt8" }, b))))),
      h("div", { class: "xs" }, "© Lombard · Powered by the Collateral Risk Engine")),
    h("section", { class: "form-wrap" }, h("div", { class: "panel", style: "padding:40px;width:min(480px,100%)" }, form))));
  setTimeout(() => key.focus(), 300);
}
