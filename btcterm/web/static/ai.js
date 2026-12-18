/* AI analyst panel: streams answers from /api/chat (server-sent events). */
(function () {
  "use strict";
  const $ = s => document.querySelector(s);
  const panel = $("#ai-panel"), log = $("#ai-log"), form = $("#ai-form"), text = $("#ai-text"), send = $("#ai-send");
  let convo = sessionStorage.getItem("btcterm-ai-convo") || null;
  let busy = false;
  let status = null;

  const SUGGESTIONS = [
    "My goal is maximum income from this portfolio. Set that up and show me the plan.",
    "What should I do this week, given my portfolio and cash flow?",
    "Is MSTR cheap or expensive right now? Walk me through mNAV and the MSTR/BTC ratio.",
    "Which preferred gives the best risk-adjusted income right now?",
    "Find me the best covered call or cash-secured put on MSTR for next month.",
    "How much could I invest monthly without touching my emergency reserve?",
    "What happens to my portfolio if BTC drops 40%?",
  ];

  function el(tag, cls, txt) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (txt != null) e.textContent = txt;
    return e;
  }

  // --- minimal, safe markdown: builds DOM nodes, never injects HTML ---------
  function inline(parent, s) {
    const re = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g;
    let last = 0, m;
    while ((m = re.exec(s))) {
      if (m.index > last) parent.appendChild(document.createTextNode(s.slice(last, m.index)));
      const t = m[0];
      if (t.startsWith("**")) parent.appendChild(el("b", null, t.slice(2, -2)));
      else if (t.startsWith("`")) parent.appendChild(el("code", null, t.slice(1, -1)));
      else parent.appendChild(el("i", null, t.slice(1, -1)));
      last = m.index + t.length;
    }
    if (last < s.length) parent.appendChild(document.createTextNode(s.slice(last)));
  }
  function render(md) {
    const frag = document.createDocumentFragment();
    const lines = md.replace(/\r/g, "").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
        const cells = r => r.trim().replace(/^\||\|$/g, "").split("|").map(c => c.trim());
        const wrap = el("div", "tbl-wrap"), tbl = el("table"), thead = el("thead"), tb = el("tbody"), hr = el("tr");
        cells(line).forEach(c => { const th = el("th"); inline(th, c); hr.appendChild(th); });
        thead.appendChild(hr); tbl.append(thead, tb);
        i += 2;
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
          const tr = el("tr");
          cells(lines[i]).forEach(c => { const td = el("td"); inline(td, c); tr.appendChild(td); });
          tb.appendChild(tr); i++;
        }
        wrap.appendChild(tbl); frag.appendChild(wrap); continue;
      }
      const h = line.match(/^(#{1,4})\s+(.*)/);
      if (h) { const e = el(h[1].length <= 2 ? "h3" : "h4"); inline(e, h[2]); frag.appendChild(e); i++; continue; }
      if (/^\s*([-*•]|\d+[.)])\s+/.test(line)) {
        const ordered = /^\s*\d+[.)]\s+/.test(line);
        const list = el(ordered ? "ol" : "ul");
        while (i < lines.length && /^\s*([-*•]|\d+[.)])\s+/.test(lines[i])) {
          const li = el("li"); inline(li, lines[i].replace(/^\s*([-*•]|\d+[.)])\s+/, "")); list.appendChild(li); i++;
        }
        frag.appendChild(list); continue;
      }
      const p = el("p");
      const para = [];
      while (i < lines.length && lines[i].trim() && !/^\s*([-*•]|\d+[.)])\s+|^#{1,4}\s|^\s*\|/.test(lines[i])) para.push(lines[i++]);
      inline(p, para.join(" "));
      frag.appendChild(p);
    }
    return frag;
  }

  function scroll() { log.scrollTop = log.scrollHeight; }

  function empty() {
    log.replaceChildren();
    if (status && !status.configured) return setup();
    const box = el("div", "ai-suggest");
    box.appendChild(el("p", "muted small", "Ask anything. The analyst reads live market data, your portfolio, the suggested moves and your Era accounts before answering."));
    SUGGESTIONS.forEach(q => {
      const b = el("button", null, q);
      b.type = "button";
      b.onclick = () => ask(q);
      box.appendChild(b);
    });
    log.appendChild(box);
  }

  function setup() {
    const box = el("div", "ai-setup");
    box.appendChild(el("b", null, "Connect the AI"));
    const p = el("p", "muted small");
    p.textContent = "The analyst runs on Claude through the Anthropic API, billed to your Anthropic account (separate from a Claude.ai plan). " +
      "Easiest: run  ant auth login  once in a terminal on this computer. Or paste an API key from console.anthropic.com:";
    box.appendChild(p);
    const input = el("input"); input.type = "password"; input.placeholder = "sk-ant-…"; input.autocomplete = "off";
    const save = el("button", "primary small", "Save key"); save.type = "button";
    const msg = el("span", "muted small");
    save.onclick = async () => {
      if (!input.value.trim()) return;
      const r = await fetch("/api/ai", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ api_key: input.value.trim() }) });
      status = await r.json(); input.value = "";
      if (status.configured) empty(); else msg.textContent = "Couldn't save the key.";
    };
    box.append(input, save, " ", msg);
    log.appendChild(box);
  }

  async function ask(q) {
    if (busy || !q.trim()) return;
    if (log.querySelector(".ai-suggest, .ai-setup")) log.replaceChildren();
    busy = true; send.disabled = true; text.value = "";
    log.appendChild(el("div", "ai-msg user", q));
    const bot = el("div", "ai-msg bot");
    const steps = el("div", "ai-steps");
    const body = el("div", "ai-cursor");
    bot.append(steps, body);
    log.appendChild(bot); scroll();
    let md = "", pending = null;
    const paint = () => { pending = null; body.replaceChildren(render(md)); scroll(); };
    const stepEls = {};
    const page = (location.hash.replace(/^#\//, "") || "overview").split("?")[0];
    try {
      const res = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: q, conversation_id: convo, page }) });
      if (!res.ok || !res.body) throw new Error((await res.text()) || res.statusText);
      const reader = res.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
          const data = chunk.split("\n").filter(l => l.startsWith("data:")).map(l => l.slice(5).trim()).join("\n");
          if (!data) continue;
          const ev = JSON.parse(data);
          if (ev.type === "start") { convo = ev.conversation_id; sessionStorage.setItem("btcterm-ai-convo", convo); }
          else if (ev.type === "thinking") { if (!md) body.replaceChildren(el("span", "muted small", "Thinking…")); }
          else if (ev.type === "tool") {
            const s = el("span", "ai-step run", ev.label); steps.appendChild(s);
            (stepEls[ev.name] = stepEls[ev.name] || []).push(s); scroll();
          } else if (ev.type === "tool_done") {
            const s = (stepEls[ev.name] || []).find(x => x.classList.contains("run"));
            if (s) { s.classList.remove("run"); s.classList.add("ok"); }
          } else if (ev.type === "text") {
            md += ev.text;
            if (!pending) pending = requestAnimationFrame(paint);
          } else if (ev.type === "error") {
            bot.appendChild(el("div", "ai-msg err", ev.message));
          } else if (ev.type === "done") {
            if (ev.usage) bot.appendChild(el("div", "ai-usage",
              `${(ev.usage.input || 0).toLocaleString()} in · ${(ev.usage.output || 0).toLocaleString()} out` +
              (ev.usage.cache_read ? ` · ${ev.usage.cache_read.toLocaleString()} cached` : "")));
          }
        }
      }
    } catch (e) {
      bot.appendChild(el("div", "ai-msg err", "Connection problem: " + e.message));
    } finally {
      if (pending) cancelAnimationFrame(pending);
      paint();
      body.classList.remove("ai-cursor");
      if (!md && !bot.querySelector(".err")) body.textContent = "";
      busy = false; send.disabled = false; text.focus();
    }
  }

  async function open(show) {
    const on = show ?? panel.hidden;
    panel.hidden = !on;
    document.body.classList.toggle("ai-open", on);
    $("#ai-toggle").setAttribute("aria-expanded", String(on));
    localStorage.setItem("btcterm-ai-open", on ? "1" : "");
    if (on) {
      if (!status) { try { status = await (await fetch("/api/ai")).json(); } catch (_) { status = { configured: false }; } }
      if (!log.children.length) empty();
      text.focus();
    }
  }

  $("#ai-toggle").addEventListener("click", () => open());
  $("#ai-fab").addEventListener("click", () => open(true));
  $("#ai-close").addEventListener("click", () => open(false));
  $("#ai-new").addEventListener("click", async () => {
    if (busy) return;
    if (convo) fetch("/api/chat/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ conversation_id: convo }) });
    convo = null; sessionStorage.removeItem("btcterm-ai-convo"); empty();
  });
  form.addEventListener("submit", e => { e.preventDefault(); ask(text.value); });
  text.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(text.value); } });
  text.addEventListener("input", () => { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight, 160) + "px"; });
  document.addEventListener("keydown", e => {
    if (e.key === "/" && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) { e.preventDefault(); open(true); }
    if (e.key === "Escape" && !panel.hidden) open(false);
  });
  // conversation history lives on the server for this app session; a page reload starts fresh in the UI
  convo = null; sessionStorage.removeItem("btcterm-ai-convo");
  if (localStorage.getItem("btcterm-ai-open")) open(true);
  window.AIPanel = { open, ask };
})();
