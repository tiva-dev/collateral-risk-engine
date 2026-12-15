import { h, icon, toast } from "../ui.js";
import { api } from "../api.js";

const ERRORS = {
  not_member: "This Google account isn't a member of an institution on Lombard. Ask your Lombard administrator to add you.",
  refused: "Google sign-in didn't complete. Please try again.",
  expired: "Your session ended. Please sign in again.",
};
// markets.<domain> once the domain is set; until then the Markets page served with Lombard.
// The demo preview (demo.uselombard.io) links to the demo Markets site, the public site to its own.
const MARKETS_URL = window.LOMBARD_MARKETS_URL || (location.hostname === "demo.uselombard.io" ? "https://demo-markets.uselombard.io/"
  : location.hostname.endsWith("uselombard.io") ? "https://markets.uselombard.io/" : "markets.html");
const GOOGLE = '<svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true"><path fill="#FFC107" d="M43.6 20.5H42V20H24v8h11.3C33.7 32.7 29.2 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.2-.1-2.3-.4-3.5z"/><path fill="#FF3D00" d="m6.3 14.7 6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z"/><path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2C29.2 35.1 26.7 36 24 36c-5.2 0-9.6-3.3-11.3-7.9l-6.5 5C9.5 39.6 16.2 44 24 44z"/><path fill="#1976D2" d="M43.6 20.5H42V20H24v8h11.3c-.8 2.2-2.2 4.2-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.2-.1-2.3-.4-3.5z"/></svg>';

export function mount(root, params, ctx, query = {}) {
  const key = h("input", { type: "password", placeholder: "Access key", autocomplete: "off", spellcheck: false, "aria-label": "Access key" });
  const err = h("div", { class: `err ${query.error ? "" : "hide"}` }, ERRORS[query.error] || (query.error ? ERRORS.refused : ""));
  const keyBtn = h("button", { class: "btn block", type: "submit" }, h("span", null, "Sign in with access key"));
  const google = h("button", { class: "btn primary block", type: "button", disabled: true, onclick: () => { google.classList.add("busy"); api.startGoogle(); } },
    h("span", { html: GOOGLE, style: "display:inline-flex;background:#fff;border-radius:50%;padding:3px" }), h("span", null, "Continue with Google"));
  api.googleAvailable().then((ok) => { google.disabled = !ok; if (!ok) google.title = "Google sign-in isn't configured on this deployment"; });
  const keyForm = h("div", { class: "hide" },
    h("div", { class: "field mt16" }, h("div", { class: "input" }, icon("key", 16), key)), h("div", { class: "mt12" }, keyBtn),
    h("div", { class: "xs mt12", style: "line-height:1.6" }, "For integrations and testing. Keys are kept for this browser tab only."));
  const showKey = h("button", { class: "link mt16", type: "button", onclick: () => { keyForm.classList.toggle("hide"); showKey.classList.add("hide"); key.focus(); } }, "Use an access key instead");
  const form = h("form", { class: "card swap", onsubmit: async (e) => {
    e.preventDefault(); err.classList.add("hide");
    const k = key.value.trim(); if (!k) { key.parentElement.classList.add("invalid"); key.focus(); return; }
    keyBtn.classList.add("busy");
    try {
      await api.signInWithKey(k);
      toast("Signed in", "ok");
      ctx.go("#/overview");
    } catch (ex) {
      err.textContent = ex.status === 401 || ex.status === 403 ? "That access key wasn't accepted. Check it and try again." : ex.message;
      err.classList.remove("hide"); key.parentElement.classList.add("invalid");
    } finally { keyBtn.classList.remove("busy"); }
  } },
    h("div", { class: "row", style: "margin-bottom:36px;align-items:center" }, h("div", { class: "mark" }, "L"), h("div", { class: "wordmark" }, "Lombard")),
    h("h3", null, "Sign in to your institution"),
    h("p", { class: "muted", style: "margin:0 0 28px;font-size:14px" }, "Use your work Google account. Your Lombard administrator adds you to your institution."),
    google, h("div", { class: "mt12" }, err), showKey, keyForm,
    h("div", { class: "or" }, "or"),
    h("button", { class: "btn block", type: "button", onclick: () => { api.signInPreview(); ctx.go("#/overview"); } }, icon("spark", 16), h("span", null, "Explore with sample data")),
    h("a", { class: "btn block mt12 markets-cta", href: MARKETS_URL }, icon("spark", 16), h("span", null, "Access Markets")),
    h("p", { class: "xs", style: "margin-top:28px;line-height:1.7" }, "Advisory only: Lombard recommends; your institution decides and executes."));
  key.addEventListener("input", () => key.parentElement.classList.remove("invalid"));
  root.append(h("div", { class: "signin" },
    h("section", { class: "hero" },
      h("div", { class: "row" }, h("div", { class: "mark" }, "L"), h("div", { class: "wordmark" }, "Lombard")),
      h("div", { class: "stagger", ref: (el) => requestAnimationFrame(() => [...el.children].forEach((c, i) => c.style.setProperty("--i", i))) },
        h("h2", null, "Lend against securities ", h("em", null, "with certainty.")),
        h("p", null, "World’s most intelligent securities-backed lending operating system. Built for institutions that understand the value of capital and the importance of protecting it."),
        h("div", { class: "row mt24", style: "gap:28px" },
          ...[["Optimal LTV", "Determined in < 60 seconds"], ["Live monitoring", "real-time, 24/7"], ["Intelligent recovery", "precision liquidation"]].map(([a, b]) => h("div", null, h("div", { style: "font-size:15px" }, a), h("div", { class: "xs mt8" }, b))))),
      h("div", { class: "xs" }, "Lombard by Tiva Finance")),
    h("section", { class: "form-wrap" }, h("div", { class: "panel", style: "padding:40px;width:min(480px,100%)" }, form))));
}
