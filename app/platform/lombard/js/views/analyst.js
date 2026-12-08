// Ask Lombard: the read-only Analyst over the institution's book, in a side panel.
import { h, icon, drawer } from "../ui.js";
import { api } from "../api.js";

const SUGGEST = [
  "Which loans are closest to a margin call, and what would clear them?",
  "Summarise the book: how many loans, how much is outstanding, and how many are on notice or worse?",
  "Which open margin calls or sale advisories need a decision today?",
  "What is the chance of a margin call this month across the book?",
];
const TOOLS = {
  list_loans: "Loan book", loan_origination: "Assessment", loan_monitoring: "Monitoring", loan_recovery: "Recovery",
  loan_events: "Activity", loan_transactions: "Transactions", book_risk: "Book risk", assumption_drift: "Market data",
  hypothetical_stress: "What-if", request_conditional_risk: "Stress test", analysis_status: "Stress test", scope_and_outcomes: "Scope",
};
const thread = []; // kept for the session

// Minimal, safe rendering of the answer: paragraphs, bullet lists, **bold**, and pipe tables.
function render(text) {
  const out = h("div", { class: "ans" });
  const inline = (s) => {
    const parts = String(s).split(/(\*\*[^*]+\*\*)/g);
    return parts.map((p) => (/^\*\*[^*]+\*\*$/.test(p) ? h("b", null, p.slice(2, -2)) : p));
  };
  const lines = String(text || "").replace(/\r/g, "").split("\n");
  let list = null, table = null;
  const flush = () => { if (list) out.append(list); if (table) out.append(h("div", { class: "scroll-x" }, table)); list = table = null; };
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) { flush(); continue; }
    if (/^\|.*\|$/.test(line)) {
      if (/^\|[\s:|-]+\|$/.test(line)) continue;
      const cells = line.slice(1, -1).split("|").map((c) => c.trim());
      if (!table) { if (list) { out.append(list); list = null; } table = h("table", { class: "table" }, h("thead", null, h("tr", null, cells.map((c) => h("th", null, inline(c)))))); table.append(h("tbody")); }
      else table.lastChild.append(h("tr", null, cells.map((c) => h("td", { class: "small" }, inline(c)))));
      continue;
    }
    const m = line.match(/^(?:[-*•]|\d+[.)])\s+(.*)$/);
    if (m) { if (table) { out.append(h("div", { class: "scroll-x" }, table)); table = null; } list ||= h("ul", { class: "bullets" }); list.append(h("li", null, h("span", null, inline(m[1])))); continue; }
    flush();
    const hd = line.match(/^#{1,4}\s+(.*)$/);
    out.append(hd ? h("div", { class: "overline", style: "margin:6px 0 2px" }, hd[1]) : h("p", null, inline(line)));
  }
  flush();
  return out;
}

export function openAnalyst(seed) {
  const list = h("div", { class: "thread" });
  const input = h("textarea", { rows: 1, placeholder: "Ask about your book…", maxLength: 2000, "aria-label": "Question" });
  const send = h("button", { class: "iconbtn send", "aria-label": "Ask", disabled: true }, icon("send", 16));
  const chips = h("div", { class: "suggest" }, SUGGEST.map((q) => h("button", { class: "fchip", onclick: () => ask(q) }, q)));
  const empty = h("div", { class: "ask-empty" },
    h("div", { class: "ask-mark" }, icon("spark", 20)),
    h("div", { class: "figure-m", style: "margin-top:14px" }, "Ask Lombard"),
    h("p", { class: "small muted", style: "margin:8px 0 18px;line-height:1.6;max-width:340px" }, "Questions about your loans, margin calls and risk, answered from your own records. Every figure is checked before you see it."),
    chips);
  const credLine = h("div", { class: "xs", style: "text-align:center;margin-top:4px" }, "Each answered question uses credits: usually 1, up to 3 for questions about the whole book.");
  const setBalance = (b) => { credLine.textContent = `Each answered question uses credits: usually 1, up to 3 for the whole book. Balance: ${Math.round(b).toLocaleString("en-US")}.`; };
  api.get("/credits").then((c) => c && c.balance != null && setBalance(c.balance)).catch(() => {});
  const body = h("div", { class: "ask" },
    h("div", { class: "row between", style: "margin-bottom:14px" }, h("div", { class: "row", style: "gap:10px" }, h("span", { class: "ask-dot" }), h("span", { style: "font-weight:500" }, "Ask Lombard")),
      h("button", { class: "iconbtn", style: "width:34px;height:34px", "aria-label": "Close", onclick: () => d.close() }, icon("x", 15))),
    list,
    h("div", { class: "composer" }, input, send),
    h("div", { class: "xs mt8", style: "text-align:center" }, "Read-only: Lombard's assistant can't approve, book, call or sell."),
    credLine);
  const d = drawer(body);
  d.el.classList.add("ask-drawer");
  const paint = () => {
    list.replaceChildren(...(thread.length ? thread.map(bubble) : [empty]));
    list.scrollTop = list.scrollHeight;
  };
  input.addEventListener("input", () => { send.disabled = !input.value.trim(); input.style.height = "auto"; input.style.height = `${Math.min(140, input.scrollHeight)}px`; });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); if (input.value.trim()) ask(input.value); } });
  send.addEventListener("click", () => input.value.trim() && ask(input.value));
  let busy = false;
  async function ask(q) {
    if (busy) return;
    q = q.trim(); busy = true; input.value = ""; send.disabled = true; input.style.height = "auto";
    const item = { q, state: "thinking", t0: Date.now() };
    thread.push(item); paint();
    try {
      const r = await api.post("/analyst/ask", { question: q });
      Object.assign(item, { state: r.status, answer: r.answer, used: r.credits_used, tools: [...new Set((r.tool_calls || []).map((c) => TOOLS[c.tool] || c.tool))] });
      if (r.credit_balance != null) setBalance(r.credit_balance);
    } catch (e) {
      const noCredits = e.status === 409 && /credits/i.test(e.message || "");
      Object.assign(item, { state: noCredits ? "credits" : "error", answer: e.status === 429 ? "You've reached today's limit for questions. Try again tomorrow." : e.message });
    }
    busy = false; paint(); input.focus();
  }
  function bubble(it) {
    const q = h("div", { class: "q-bubble" }, it.q);
    let a;
    if (it.state === "thinking") {
      const steps = ["Reading your loan book", "Checking monitoring and margin calls", "Verifying every figure"];
      const st = h("div", { class: "think" }, steps.map((s, i) => h("div", { class: "ph", style: { animationDelay: `${i * 2.2}s` } }, h("span", { class: "c" }), s)));
      a = h("div", { class: "a-bubble" }, h("div", { class: "row", style: "gap:10px" }, h("div", { class: "orbit sm" }, h("i"), h("i")), h("span", { class: "small muted" }, "Investigating…")), st);
    } else if (it.state === "answered") {
      a = h("div", { class: "a-bubble swap" }, render(it.answer),
        it.tools?.length || it.used ? h("div", { class: "row wrap mt12", style: "gap:6px" },
          it.tools?.length ? [h("span", { class: "xs" }, "From:"), it.tools.map((t) => h("span", { class: "evchip" }, t))] : null,
          it.used ? h("span", { class: "xs", style: "margin-left:auto" }, `${it.used} credit${it.used === 1 ? "" : "s"}`) : null) : null);
    } else if (it.state === "needs_review") {
      a = h("div", { class: "a-bubble swap" }, h("div", { class: "banner notice" }, icon("shield", 18), h("div", null, h("div", null, "Answer held back"),
        h("div", { class: "small muted mt8" }, "Some figures in the draft couldn't be matched to your records, so it wasn't shown, and no credits were used. Try asking about a specific loan or a narrower question."))));
    } else if (it.state === "credits") {
      a = h("div", { class: "a-bubble swap" }, h("div", { class: "banner notice" }, icon("alert", 18), h("div", null, h("div", null, "Out of credits"),
        h("div", { class: "small muted mt8" }, "Each question uses credits. Add credits in Settings, then ask again."),
        h("a", { class: "small", href: "#/settings/credits", style: "display:inline-block;margin-top:8px;text-decoration:underline", onclick: () => d.close() }, "Go to credits"))));
    } else {
      a = h("div", { class: "a-bubble swap" }, h("div", { class: "banner sale" }, icon("alert", 18), it.answer || "The assistant is unavailable right now."));
    }
    return h("div", { class: "turn" }, q, a);
  }
  paint();
  setTimeout(() => input.focus(), 200);
  if (seed) ask(seed);
  return d;
}
