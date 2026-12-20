/* AI analyst panel: streams answers from /api/chat (server-sent events). */
(function () {
  "use strict";
  const $ = s => document.querySelector(s);
  const panel = $("#ai-panel"), log = $("#ai-log"), form = $("#ai-form"), text = $("#ai-text"), send = $("#ai-send");
  const PRICE_IN = 4 / 1e6, PRICE_OUT = 20 / 1e6, PRICE_CACHE = 0.4 / 1e6;  // Claude Opus 5.5 list prices, $/token
  let convo = null, busy = false, status = null;

  const SUGGESTIONS = [
    ["💰", "My goal is maximum income, keeping my BTC. Set that up and show me the plan."],
    ["📅", "What should I do this week, given my portfolio and cash flow?"],
    ["⚖️", "Is MSTR cheap or expensive right now? Explain mNAV and the MSTR/BTC ratio."],
    ["🏦", "Which preferred gives the best risk-adjusted income right now?"],
    ["🎯", "Find the best covered call or cash-secured put on MSTR for next month."],
    ["📉", "What happens to my portfolio if BTC drops 40%?"],
  ];

  function el(tag, cls, txt) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (txt != null) e.textContent = txt;
    return e;
  }
  const money = v => v == null || !isFinite(v) ? "—" : (Math.abs(v) >= 1e6 ? "$" + (v / 1e6).toFixed(2) + "M" : "$" + Math.round(v).toLocaleString());

  // ---- safe markdown -> DOM (never injects HTML) --------------------------
  function inline(parent, s) {
    const re = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g;
    let last = 0, m;
    while ((m = re.exec(s))) {
      if (m.index > last) parent.appendChild(document.createTextNode(s.slice(last, m.index)));
      const t = m[0];
      parent.appendChild(t.startsWith("**") ? el("b", null, t.slice(2, -2)) : t.startsWith("`") ? el("code", null, t.slice(1, -1)) : el("i", null, t.slice(1, -1)));
      last = m.index + t.length;
    }
    if (last < s.length) parent.appendChild(document.createTextNode(s.slice(last)));
  }
  const isRow = l => /^\s*\|.*\|\s*$/.test(l), isList = l => /^\s*([-*•]|\d+[.)])\s+/.test(l);
  function render(md) {
    const frag = document.createDocumentFragment();
    const lines = md.replace(/\r/g, "").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      if (isRow(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
        const cells = r => r.trim().replace(/^\||\|$/g, "").split("|").map(c => c.trim());
        const wrap = el("div", "tbl-wrap"), tbl = el("table"), thead = el("thead"), tb = el("tbody"), hr = el("tr");
        cells(line).forEach(c => { const th = el("th"); inline(th, c); hr.appendChild(th); });
        thead.appendChild(hr); tbl.append(thead, tb); i += 2;
        while (i < lines.length && isRow(lines[i])) {
          const tr = el("tr"); cells(lines[i]).forEach(c => { const td = el("td"); inline(td, c); tr.appendChild(td); });
          tb.appendChild(tr); i++;
        }
        wrap.appendChild(tbl); frag.appendChild(wrap); continue;
      }
      const h = line.match(/^(#{1,4})\s+(.*)/);
      if (h) { const e = el(h[1].length <= 2 ? "h3" : "h4"); inline(e, h[2]); frag.appendChild(e); i++; continue; }
      if (isList(line)) {
        const list = el(/^\s*\d+[.)]\s+/.test(line) ? "ol" : "ul");
        while (i < lines.length && isList(lines[i])) { const li = el("li"); inline(li, lines[i].replace(/^\s*([-*•]|\d+[.)])\s+/, "")); list.appendChild(li); i++; }
        frag.appendChild(list); continue;
      }
      // Always consume at least one line: a table row whose separator hasn't streamed in yet
      // lands here, and must not stall the loop.
      const para = [lines[i++]];
      while (i < lines.length && lines[i].trim() && !isList(lines[i]) && !/^#{1,4}\s/.test(lines[i]) && !isRow(lines[i])) para.push(lines[i++]);
      const p = el("p"); inline(p, para.join(" ")); frag.appendChild(p);
    }
    return frag;
  }

  const scroll = () => { log.scrollTop = log.scrollHeight; };

  // ---- header status + context chips -------------------------------------
  function paintStatus() {
    const s = $("#ai-status");
    s.classList.toggle("on", !!status?.configured);
    s.lastElementChild.textContent = status?.configured ? `Connected · ${status.model === "claude-opus-5-5" ? "Claude Opus 5.5" : status.model}` : "Not connected";
  }
  function paintContext() {
    const S = window.BTC?.state, box = $("#ai-context");
    box.replaceChildren();
    if (!S) return;
    const chip = (label, val) => { const c = el("span", "ai-chip", label + " "); c.appendChild(el("b", null, val)); box.appendChild(c); };
    const G = S.goals || {};
    const names = { income: "Max income", growth: "Growth", btc: "BTC accumulation", balanced: "Balanced" };
    if (G.objective) chip("Goal", names[G.objective] + (G.income_target_monthly ? ` · ${money(G.income_target_monthly)}/mo` : ""));
    if (S.portfolio) chip("Portfolio", money(S.portfolio.nav));
    if (S.era?.has_key) chip("Era", S.era.error ? "error" : "linked");
    chip("Data", S.source === "demo" ? "demo" : "live");
  }

  // ---- views --------------------------------------------------------------
  function welcome() {
    log.replaceChildren();
    if (status && !status.configured) return setup();
    const w = el("div", "ai-welcome");
    w.append(el("div", "ai-avatar", "✦"), el("h3", null, "What would you like to know?"),
      el("p", null, "I read live prices, options, your portfolio, the suggested moves and your Era cash flow before answering. Conversations are saved on this computer: find them under 🕘."));
    const cards = el("div", "ai-cards");
    SUGGESTIONS.forEach(([icon, q]) => {
      const b = el("button", "ai-card"); b.type = "button";
      b.append(el("span", null, icon), document.createTextNode(q));
      b.onclick = () => ask(q);
      cards.appendChild(b);
    });
    w.appendChild(cards);
    log.appendChild(w);
  }

  function setup() {
    log.replaceChildren();
    const box = el("div", "ai-setup");
    box.append(el("h3", null, "Connect the analyst"),
      el("p", null, "The analyst runs on Claude through the Anthropic API. That's a separate account from your Claude.ai Pro plan, billed per use (roughly 5–25¢ per question)."));
    const steps = el("ol", "ai-stepper");
    const step = (n, title, desc, extra) => {
      const li = el("li"); const body = el("div");
      body.append(el("b", null, title), el("span", null, desc));
      if (extra) body.appendChild(extra);
      li.append(el("div", "n", String(n)), body); steps.appendChild(li);
    };
    const link = el("a", "btnlink", "Open console.anthropic.com ↗");
    link.href = "https://console.anthropic.com/settings/keys"; link.target = "_blank"; link.rel = "noopener";
    step(1, "Sign in to the Anthropic Console", "Use your email; you can sign in with the same login as Claude.ai, but billing is separate.", link);
    step(2, "Add credits", "Settings → Billing → add a payment method and buy credits. $10 is plenty to start.");
    const input = el("input"); input.type = "password"; input.placeholder = "sk-ant-api03-…"; input.autocomplete = "off";
    const show = el("button", "ghost small", "Show"); show.type = "button";
    show.onclick = () => { input.type = input.type === "password" ? "text" : "password"; show.textContent = input.type === "password" ? "Show" : "Hide"; };
    const save = el("button", "primary small", "Save & test"); save.type = "button";
    const row = el("div", "ai-keyrow"); row.append(input, show, save);
    const msg = el("div", "small");
    const keyBox = el("div"); keyBox.append(row, msg);
    step(3, "Create an API key and paste it here", "Settings → API keys → Create key. Copy the whole key (it starts with sk-ant-).", keyBox);
    save.onclick = async () => {
      const k = input.value.trim();
      if (!k) { input.focus(); return; }
      if (!k.startsWith("sk-ant-")) { msg.className = "small neg"; msg.textContent = "That doesn't look like an Anthropic key: it should start with sk-ant-."; return; }
      save.disabled = true; msg.className = "small muted"; msg.textContent = "Testing the key…";
      try {
        await fetch("/api/ai", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ api_key: k }) });
        const t = await (await fetch("/api/ai/test", { method: "POST" })).json();
        msg.className = "small " + (t.ok ? "pos" : "neg"); msg.textContent = t.message;
        if (t.ok) { input.value = ""; status = await (await fetch("/api/ai")).json(); paintStatus(); setTimeout(welcome, 900); }
      } catch (e) { msg.className = "small neg"; msg.textContent = "Couldn't save: " + e.message; }
      save.disabled = false;
    };
    box.append(steps, el("p", "fine", "Your key is stored only on this computer (~/.btcterm/secrets.json) and is only sent to Anthropic. Already use the ant CLI? Run  ant auth login  instead and reopen this panel."));
    log.appendChild(box);
    input.focus();
  }

  // ---- rows ---------------------------------------------------------------
  function userRow(q) {
    const urow = el("div", "ai-row user"); urow.appendChild(el("div", "ai-bubble-user", q)); log.appendChild(urow);
  }
  function metaRow(ans, md, usage) {
    if (!md && !usage) return;
    const meta = el("div", "ai-meta");
    if (md) {
      const copy = el("button", null, "Copy"); copy.type = "button";
      copy.onclick = () => navigator.clipboard?.writeText(md).then(() => { copy.textContent = "Copied"; setTimeout(() => copy.textContent = "Copy", 1200); });
      meta.appendChild(copy);
    }
    if (usage) {
      const cost = (usage.input || 0) * PRICE_IN + (usage.output || 0) * PRICE_OUT + (usage.cache_read || 0) * PRICE_CACHE
        + (usage.cache_write || 0) * PRICE_IN * 1.25;
      meta.appendChild(el("span", null, `≈ ${cost < 0.01 ? "<1¢" : "$" + cost.toFixed(2)} for this answer`));
    }
    ans.appendChild(meta);
  }
  function savedAnswer(t) {  // an answer loaded from history
    const row = el("div", "ai-row"), ans = el("div", "ai-answer"), steps = el("div", "ai-steps");
    (t.steps || []).forEach(label => { const s = el("div", "ai-step ok"); s.append(el("span", "dot"), document.createTextNode(label)); steps.appendChild(s); });
    const body = el("div"); if (t.text) body.appendChild(render(t.text));
    ans.append(steps, body);
    if (t.error) ans.appendChild(el("div", "ai-error", t.error));
    metaRow(ans, t.text, t.usage);
    row.append(el("div", "ai-avatar sm", "✦"), ans);
    log.appendChild(row);
  }
  function showTranscript(chat) {
    log.replaceChildren();
    const when = chat.updated ? new Date(chat.updated * 1000) : null;
    if (when) log.appendChild(el("div", "ai-divider", "Saved conversation · last active " + when.toLocaleString()));
    chat.transcript.forEach(t => t.role === "user" ? userRow(t.text) : savedAnswer(t));
    requestAnimationFrame(scroll);
  }
  async function loadChat(id) {
    try {
      const r = await fetch("/api/chats/" + id);
      if (!r.ok) throw new Error("gone");
      const chat = await r.json();
      convo = chat.id; localStorage.setItem("btcterm-ai-last", convo);
      showTranscript(chat);
      return true;
    } catch (_) { localStorage.removeItem("btcterm-ai-last"); return false; }
  }
  async function restoreLast() {
    const last = localStorage.getItem("btcterm-ai-last");
    if (last && await loadChat(last)) return true;
    try {
      const list = await (await fetch("/api/chats")).json();
      if (list.length) return loadChat(list[0].id);
    } catch (_) { }
    return false;
  }

  // ---- history list -----------------------------------------------------
  const histBox = $("#ai-history-list");
  async function toggleHistory(show) {
    const on = show ?? histBox.hidden;
    histBox.hidden = !on;
    $("#ai-history").setAttribute("aria-expanded", String(on));
    if (!on) return;
    histBox.replaceChildren(el("div", "hd", "Loading…"));
    let list = [];
    try { list = await (await fetch("/api/chats")).json(); } catch (_) { }
    const hd = el("div", "hd"); hd.append(el("span", null, list.length ? "Past conversations" : "No saved conversations yet"));
    histBox.replaceChildren(hd);
    list.forEach(c => {
      const item = el("div", "ai-hitem" + (c.id === convo ? " cur" : ""));
      const d = new Date(c.updated * 1000);
      const sameDay = d.toDateString() === new Date().toDateString();
      item.append(el("span", "t", c.title), el("span", "d", sameDay ? d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : d.toLocaleDateString()));
      const x = el("button", "ai-icon-btn x", "✕"); x.type = "button"; x.title = "Delete"; x.setAttribute("aria-label", "Delete conversation");
      x.onclick = async e => {
        e.stopPropagation();
        if (!confirm(`Delete "${c.title}"?`)) return;
        await fetch("/api/chats/" + c.id, { method: "DELETE" });
        if (c.id === convo) { convo = null; localStorage.removeItem("btcterm-ai-last"); welcome(); }
        toggleHistory(true);
      };
      item.appendChild(x);
      item.onclick = async () => { if (busy) return; await loadChat(c.id); toggleHistory(false); };
      histBox.appendChild(item);
    });
  }

  // ---- conversation ---------------------------------------------------------
  async function ask(q) {
    q = (q || "").trim();
    if (busy || !q) return;
    if (status && !status.configured) return setup();
    if (log.querySelector(".ai-welcome, .ai-setup")) log.replaceChildren();
    busy = true; send.disabled = true; text.value = ""; text.style.height = "auto";

    if (log.querySelector(".ai-divider")) log.querySelector(".ai-divider").textContent = "Continuing saved conversation";
    userRow(q);
    const row = el("div", "ai-row"), ans = el("div", "ai-answer"), steps = el("div", "ai-steps"), body = el("div");
    const typing = el("div", "ai-typing"); typing.append(el("i"), el("i"), el("i"));
    body.appendChild(typing);
    ans.append(steps, body);
    row.append(el("div", "ai-avatar sm", "✦"), ans);
    log.appendChild(row); scroll();

    let md = "", raf = null, usage = null;
    const paint = () => { raf = null; body.replaceChildren(render(md)); scroll(); };
    const running = {};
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
          if (ev.type === "start") { convo = ev.conversation_id; localStorage.setItem("btcterm-ai-last", convo); }
          else if (ev.type === "tool") {
            const s = el("div", "ai-step"); s.append(el("span", "dot"), document.createTextNode(ev.label + "…"));
            steps.appendChild(s); (running[ev.name] = running[ev.name] || []).push(s); scroll();
          } else if (ev.type === "tool_done") {
            const s = (running[ev.name] || []).shift();
            if (s) { s.classList.add("ok"); s.lastChild.textContent = s.lastChild.textContent.replace(/…$/, ""); }
          } else if (ev.type === "text") {
            md += ev.text;
            if (!raf) raf = requestAnimationFrame(paint);
          } else if (ev.type === "error") {
            ans.appendChild(el("div", "ai-error", ev.message));
            if (/credential|API key|Settings/.test(ev.message)) { status = { configured: false }; paintStatus(); }
          } else if (ev.type === "done") usage = ev.usage;
        }
      }
    } catch (e) {
      ans.appendChild(el("div", "ai-error", "Connection problem: " + e.message));
    } finally {
      if (raf) cancelAnimationFrame(raf);
      if (md) paint(); else typing.remove();
      metaRow(ans, md, usage);
      busy = false; send.disabled = false; text.focus(); scroll();
    }
  }

  async function open(show) {
    const on = show ?? panel.hidden;
    panel.hidden = !on;
    document.body.classList.toggle("ai-open", on);
    $("#ai-toggle").setAttribute("aria-expanded", String(on));
    localStorage.setItem("btcterm-ai-open", on ? "1" : "");
    if (!on) return;
    paintContext();
    if (!status) { try { status = await (await fetch("/api/ai")).json(); } catch (_) { status = { configured: false }; } paintStatus(); }
    if (!log.children.length) {
      if (!(status?.configured && await restoreLast())) welcome();
    }
    text.focus();
  }

  $("#ai-toggle").addEventListener("click", () => open());
  $("#ai-fab").addEventListener("click", () => open(true));
  $("#ai-close").addEventListener("click", () => open(false));
  $("#ai-new").addEventListener("click", () => {
    if (busy) return;
    convo = null; localStorage.removeItem("btcterm-ai-last"); toggleHistory(false); welcome();
  });
  $("#ai-history").addEventListener("click", () => toggleHistory());
  form.addEventListener("submit", e => { e.preventDefault(); ask(text.value); });
  text.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(text.value); } });
  text.addEventListener("input", () => { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight, 160) + "px"; });
  document.addEventListener("keydown", e => {
    if (e.key === "/" && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) { e.preventDefault(); open(true); }
    if (e.key === "Escape" && !panel.hidden) open(false);
  });
  setInterval(() => { if (!panel.hidden) paintContext(); }, 5000);
  if (localStorage.getItem("btcterm-ai-open")) open(true);
  window.AIPanel = { open, ask, render };
})();
