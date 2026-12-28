/* btcterm app: single-page UI over the local JSON API. */
(function () {
  "use strict";
  const C = window.Charts;
  const $ = sel => document.querySelector(sel);
  let S = null;            // /api/state payload
  let loading = false;
  const ui = { moveKind: "all", optSym: null, optExp: null, scrType: "put", dismissed: new Set() };

  // ---------- DOM + format helpers ----------
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    if (props) for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "style") el.setAttribute("style", v);
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false) continue;
      el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }
  const ok = v => v != null && isFinite(v);
  const px = v => !ok(v) ? "—" : Math.abs(v) >= 10000 ? v.toLocaleString(undefined, { maximumFractionDigits: 0 })
    : Math.abs(v) >= 1 ? v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : v.toLocaleString(undefined, { maximumFractionDigits: 4 });
  function usd(v, d = 0) {
    if (!ok(v)) return "—";
    const a = Math.abs(v), sg = v < 0 ? "-" : "";
    if (a >= 1e12) return `${sg}$${(a / 1e12).toFixed(2)}T`;
    if (a >= 1e9) return `${sg}$${(a / 1e9).toFixed(2)}B`;
    if (a >= 1e6) return `${sg}$${(a / 1e6).toFixed(2)}M`;
    return `${sg}$${a.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d })}`;
  }
  const pct = (v, d = 1) => ok(v) ? `${(v * 100).toFixed(d)}%` : "—";
  const spct = (v, d = 1) => ok(v) ? `${v > 0 ? "+" : ""}${(v * 100).toFixed(d)}%` : "—";
  const num = (v, d = 2) => ok(v) ? v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }) : "—";
  const cls = v => !ok(v) || v === 0 ? "" : v > 0 ? "pos" : "neg";
  const signed = (v, d = 1) => h("span", { class: cls(v) }, spct(v, d));

  function card(title, sub, ...body) {
    return h("section", { class: "card" },
      (title || sub) ? h("div", { class: "card-h" }, h("h2", null, title || ""), sub ? (sub instanceof Node ? sub : h("span", { class: "muted" }, sub)) : null) : null,
      ...body);
  }
  function tile(label, value, delta, extra) {
    return h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value),
      delta != null ? h("div", { class: "delta" }, delta) : null, extra || null);
  }
  function table(cols, rows, opts = {}) {
    // cols: [{k, label, l(left), f(row)->node|string}]
    return h("div", { class: "tbl-wrap", style: opts.maxH ? `max-height:${opts.maxH}px;overflow:auto` : null },
      h("table", null,
        h("thead", null, h("tr", null, cols.map(c => h("th", { class: c.l ? "l" : null }, c.label)))),
        h("tbody", null, rows.map((r, i) => h("tr", { class: opts.rowClass ? opts.rowClass(r, i) : null },
          cols.map(c => { const v = c.f ? c.f(r) : r[c.k]; return h("td", { class: c.l ? "l" : c.cls || null }, v instanceof Node ? v : (v ?? "—")); }))))));
  }
  function chartBox(height, draw) {
    const el = h("div", { class: "chart", style: `min-height:${height}px` });
    requestAnimationFrame(() => draw(el));
    return el;
  }
  const SERIES = { MSTR: "var(--series-1)", BTC: "var(--series-2)", ASST: "var(--series-3)" };

  // ---------- data ----------
  async function api(path, opts) {
    const r = await fetch(path, opts);
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = (await r.json()).detail || msg; } catch (_) { }
      throw new Error(msg);
    }
    return r.json();
  }
  async function load(refresh = false) {
    if (loading) return;
    loading = true;
    $("#page").classList.add("loading");
    $("#refresh").disabled = true;
    try {
      S = await api(`/api/state${refresh ? "?refresh=1" : ""}`);
      renderChrome();
      route();
    } catch (e) {
      $("#banner").replaceChildren(h("div", { class: "notice err" }, `Couldn't load market data: ${e.message}`));
      if (!S) $("#page").replaceChildren(h("div", { class: "skeleton" }, "No data yet. Check your connection and press Refresh."));
    } finally {
      loading = false;
      $("#page").classList.remove("loading");
      $("#refresh").disabled = false;
    }
  }

  function renderChrome() {
    const t = $("#ticker");
    t.replaceChildren(...["BTC", "MSTR", "STRC", "STRF", "STRK", "STRD", "ASST", "SATA", "SATS"].filter(s => S.quotes[s]).map(s => {
      const q = S.quotes[s];
      return h("span", { class: "tk" }, h("b", null, s), h("span", null, px(q.price)), signed(q.change_pct, 2));
    }));
    const pill = $("#source-pill");
    pill.textContent = S.source === "demo" ? "Demo data" : "Live";
    pill.className = "pill " + (S.source === "demo" ? "demo" : "live");
    $("#asof").textContent = "as of " + new Date(S.asof).toLocaleTimeString();
    const n = S.moves.filter(m => m.conviction >= 60 && m.kind !== "hold").length;
    $("#moves-badge").textContent = n ? String(n) : "";

    const notes = [];
    if (S.source === "demo") notes.push(["warn", "demo", "You're viewing synthetic demo data. Restart without --demo for live prices."]);
    if (S.stale.length) notes.push(["warn", "stale", `Inputs may be out of date: ${S.stale.map(x => x.age == null ? `${x.symbol.replace(/_/g, " ")} (missing)` : `${x.symbol.replace(/_/g, " ")} (${x.age}d)`).join(", ")}. Refresh treasury data on the Markets page, or add a manual value in Settings.`]);
    if (S.fundamentals?.live && !S.fundamentals.user_agent_set)
      notes.push(["warn", "sec-ua", "Treasury data (BTC held, debt, preferreds, cash) refreshes daily from SEC filings once you add your SEC contact (name and email) in Settings → General. The SEC requires it."]);
    S.errors.slice(0, 4).forEach((e, i) => notes.push(["err", "e" + i + e, e]));
    $("#banner").replaceChildren(...notes.filter(n => !ui.dismissed.has(n[1])).map(([k, id, msg]) =>
      h("div", { class: "notice" + (k === "err" ? " err" : "") }, h("span", null, k === "err" ? "✕" : "⚠"), h("span", null, msg),
        h("button", { class: "x", "aria-label": "Dismiss", onclick: () => { ui.dismissed.add(id); renderChrome(); } }, "×"))));
  }

  // ---------- moves ----------
  const ACT_ICO = { accumulate: "▲", income: "$", options: "∿", rebalance: "⇄", hedge: "◈", hold: "■" };
  const KIND_LABEL = { accumulate: "Accumulate", income: "Income", options: "Options", rebalance: "Rebalance", hedge: "Hedge", hold: "Hold" };
  const strength = c => c >= 70 ? "Strong" : c >= 50 ? "Moderate" : c >= 30 ? "Weak" : "Low";

  function moveCard(m, i, compact) {
    const meter = h("div", null,
      h("div", { class: "meter-label" }, h("span", null, "Conviction"), h("b", null, String(m.conviction))),
      h("div", { class: "meter" + (m.kind === "hold" ? " hold" : ""), role: "meter", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": m.conviction, "aria-label": "Conviction" },
        h("i", { style: `width:${m.conviction}%` })),
      h("div", { class: "strength" }, strength(m.conviction) + (i === 0 ? " · best move now" : "")));
    const head = h("div", { class: "head" },
      h("span", { class: "act", "data-ico": ACT_ICO[m.kind] || "•" }, m.action),
      h("span", { class: "inst" }, m.instrument),
      h("span", { class: "kind" }, "· " + (KIND_LABEL[m.kind] || m.kind)));
    const facts = h("div", { class: "facts" },
      h("span", null, "Size ", h("b", null, m.size)),
      m.horizon ? h("span", null, "Horizon ", h("b", null, m.horizon)) : null);
    const body = [head, h("div", { class: "title" }, m.title), facts];
    if (m.payoff) body.push(h("div", { class: "facts", style: "margin-top:4px" }, h("span", null, "Payoff ", h("b", null, m.payoff))));
    if (!compact) {
      body.push(h("details", i === 0 ? { open: true } : null, h("summary", null, "Why · risks · what would change this"),
        h("div", { class: "cols" },
          h("div", null, h("b", null, "Why"), h("ul", null, m.why.map(w => h("li", null, w)))),
          h("div", null, h("b", null, "Risks"), h("ul", null, m.risks.map(w => h("li", null, w))))),
        m.invalidation ? h("div", { class: "inval" }, "Wrong move if: ", m.invalidation) : null,
        h("button", { class: "ghost small", type: "button", style: "margin-top:10px",
          onclick: () => window.AIPanel && (window.AIPanel.open(true), window.AIPanel.ask(
            `Walk me through the suggested move "${m.title}" (conviction ${m.conviction}). Is it right for my portfolio and cash flow, how would I execute it, and what are the alternatives?`)) },
          "✦ Ask the analyst about this")));
    }
    return h("article", { class: "move" + (compact ? " move-compact" : "") + (i === 0 ? " top" : "") },
      h("div", { class: "rank" }, String(i + 1)), h("div", null, ...body), meter);
  }

  function pageMoves() {
    const kinds = ["all", ...new Set(S.moves.map(m => m.kind))];
    const list = S.moves.filter(m => ui.moveKind === "all" || m.kind === ui.moveKind);
    return h("div", null,
      h("h1", null, "Suggested moves"),
      goalBanner(),
      h("p", { class: "sub" }, "Ranked actions built from valuation, volatility, income and your portfolio. ",
        h("b", null, "Keep cash"), " and ", h("b", null, "Do nothing"), " always compete; they win when nothing else has an edge."),
      h("div", { class: "toolbar" }, h("div", { class: "chips" }, kinds.map(k =>
        h("button", { class: "chip" + (ui.moveKind === k ? " on" : ""), type: "button", "aria-pressed": ui.moveKind === k,
          onclick: () => { ui.moveKind = k; route(); } }, k === "all" ? "All" : KIND_LABEL[k] || k)))),
      !S.portfolio ? h("div", { class: "notice", style: "margin:0 0 14px" }, "⚠ ",
        h("span", null, "Sizes are generic until you add your holdings. "), h("a", { href: "#/portfolio" }, "Set up your portfolio →")) : null,
      h("div", { class: "moves" }, list.map((m, i) => moveCard(m, S.moves.indexOf(m), false))),
      h("p", { class: "fine" }, "Conviction is a 0–100 heuristic from the signals, not a probability. Sizes are computed independently, so don't stack every buy on the same cash. Not investment advice."));
  }

  const GOAL_NAMES = { income: "Maximum income", growth: "Growth", btc: "Accumulate bitcoin exposure", balanced: "Balanced" };
  function goalBanner() {
    const G = S.goals || {};
    const edit = h("a", { href: "#/portfolio", onclick: () => setTimeout(() => document.querySelector("#edit-holdings")?.click(), 400) }, G.objective ? "Edit goals" : "Set your goals");
    if (!G.objective) return h("div", { class: "notice", style: "margin:0 0 14px" }, "◎ ",
      h("span", null, "Tell the app what you're optimizing for (e.g. maximum income) and the moves re-rank around it. "), edit,
      h("span", null, " · or "), h("a", { href: "#", onclick: e => { e.preventDefault(); window.AIPanel?.open(true); window.AIPanel?.ask("Help me set my investment goals for this portfolio."); } }, "tell the analyst"));
    return h("div", { class: "goal-banner" }, h("span", { class: "muted small" }, "Optimizing for"),
      h("b", null, GOAL_NAMES[G.objective] || G.objective),
      G.income_target_monthly ? h("span", { class: "pill" }, `${usd(G.income_target_monthly)}/mo target`) : null,
      G.risk ? h("span", { class: "pill" }, `${G.risk} risk`) : null,
      G.notes ? h("span", { class: "muted small trunc-line", title: G.notes }, "“" + G.notes + "”") : null, edit);
  }

  // ---------- overview ----------
  function pageOverview() {
    const q = S.quotes, t = S.treasury.MSTR, strc = S.prefs.find(p => p.symbol === "STRC");
    const bt = S.tech.BTC, mt = S.tech.MSTR;
    const sparkOf = sym => S.history.raw && S.history.raw[sym] ? C.sparkline(S.history.raw[sym].slice(-90)) : null;
    const tiles = h("div", { class: "tiles" },
      tile("Bitcoin", "$" + px(q.BTC?.price), h("span", null, signed(q.BTC?.change_pct, 2), h("span", { class: "muted" }, " today")), sparkOf("BTC")),
      tile("MSTR", "$" + px(q.MSTR?.price), h("span", null, signed(q.MSTR?.change_pct, 2), h("span", { class: "muted" }, " today")), sparkOf("MSTR")),
      tile("MSTR mNAV", ok(t?.mnav) ? t.mnav.toFixed(2) + "×" : "—", h("span", { class: "muted" }, t ? (t.mnav < 1 ? "Below BTC NAV" : "Premium to BTC NAV") : "")),
      tile("STRC yield", pct(strc?.current_yield, 2), h("span", { class: "muted" }, strc ? `${spct(strc.discount_to_par)} vs par` : "")),
      S.portfolio ? tile("Portfolio NAV", usd(S.portfolio.nav), h("span", null, h("span", { class: cls(S.portfolio.totals.pnl) }, usd(S.portfolio.totals.pnl)), h("span", { class: "muted" }, " total P&L")))
        : tile("Portfolio", "Not set up", h("a", { href: "#/portfolio" }, "Add holdings →")),
      S.portfolio ? tile("BTC exposure", ok(S.portfolio.btc_equiv_coins) ? S.portfolio.btc_equiv_coins.toFixed(3) + " ₿" : "—",
        h("span", { class: "muted" }, `${num(S.portfolio.btc_equiv_usd / S.portfolio.nav, 2)}× NAV, beta-adjusted`)) : null,
      S.era && ok(S.era.bank_cash) ? tile("Bank cash · Era", usd(S.era.bank_cash),
        h("span", { class: "muted" }, ok(S.era.months_covered) ? `${num(S.era.months_covered, 1)} months of spending` : "")) : null,
      S.era && ok(S.era.monthly_surplus) ? tile("Monthly surplus · Era", h("span", { class: cls(S.era.monthly_surplus) }, usd(S.era.monthly_surplus)),
        h("span", { class: "muted" }, "avg. last 90 days")) : null);

    const top = S.moves.slice(0, 3);
    const hist = S.history;
    const perf = card("1-year performance", "Indexed to 100",
      chartBox(280, el => C.lineChart(el, {
        x: hist.dates, xType: "date", height: 280, endLabels: true, endValue: true, label: "Indexed performance",
        series: Object.keys(hist.series).map(k => ({ name: k, values: hist.series[k], color: SERIES[k] || "var(--text-2)" })),
        refY: [{ y: 100, label: "Start = 100" }], yFmt: v => v.toFixed(0)
      })),
      h("div", { class: "legend", style: "margin-top:8px" }, Object.keys(hist.series).map(k => h("span", null, h("i", { class: "line", style: `background:${SERIES[k]}` }), k))));

    const sigs = card("Signals", h("a", { href: "#/moves" }, "See moves →"),
      h("ul", { class: "list-plain" }, S.signals.slice(0, 7).map(s => h("li", { class: "sig" },
        h("div", { class: "sc " + cls(s.score) }, (s.score > 0 ? "+" : "") + s.score),
        h("div", null, h("div", null, s.headline), h("div", { class: "d" }, s.asset + " · " + s.category))))));

    const regime = [];
    if (bt) regime.push(["BTC trend", ok(bt.sma200) ? (bt.price > bt.sma200 ? "Above 200-day" : "Below 200-day") : "—"],
      ["BTC RSI (14)", num(bt.rsi14, 0)], ["BTC 20-day vol", pct(bt.rv20, 0)], ["Off 1y high", pct(bt.drawdown, 0)]);
    if (mt) regime.push(["MSTR β to BTC", num(mt.beta_btc)], ["MSTR IV vs RV", S.vol.MSTR ? `${pct(S.vol.MSTR.atm_iv, 0)} / ${pct(S.vol.MSTR.rv20, 0)}` : "—"]);

    return h("div", null,
      h("h1", null, "Overview"), h("p", { class: "sub" }, "Where the market is, and what the desk would do about it."),
      tiles,
      h("div", { class: "grid g-main" },
        h("div", { class: "stack" },
          card("Top moves right now", h("a", { href: "#/moves" }, "All moves →"),
            h("div", { class: "moves" }, top.map((m, i) => moveCard(m, i, true)))),
          perf),
        h("div", { class: "stack" },
          card("Market regime", null, h("dl", { class: "kv" }, regime.map(([k, v]) => [h("dt", null, k), h("dd", null, v)]))),
          eraCard(),
          sigs)));
  }

  // ---------- treasury fundamentals ----------
  const FIELD_LABEL = { btc_holdings: "BTC held", shares_outstanding: "Shares outstanding", debt_usd: "Debt",
    cash_usd: "Cash", reserve_usd: "Dividend / USD reserve", preferred_notional_usd: "Preferred notional",
    annual_preferred_dividends_usd: "Preferred dividends / yr" };
  const LIMITS = { btc_holdings: 7 };
  function provCell(f, key) {
    // value + where it came from + how old; stale and manual values are labelled, missing is never shown as 0
    if (!f || f.value == null) return h("span", { class: "neg small" }, "missing");
    const limit = LIMITS[key] ?? 100;
    const stale = f.source !== "price feed (Yahoo)" && (f.age_days == null || f.age_days > limit);
    const v = key === "btc_holdings" ? Math.round(f.value).toLocaleString() + " ₿" : key === "shares_outstanding" ? Math.round(f.value).toLocaleString() : usd(f.value);
    return h("span", { title: [f.source, f.note, f.url].filter(Boolean).join("\n") },
      v, h("span", { class: "muted small" }, ` · ${f.as_of || "date?"}`),
      stale ? h("span", { class: "era-badge", style: "color:var(--warning)" }, f.age_days == null ? "no date" : `${f.age_days}d old`) : null,
      f.manual ? h("span", { class: "era-badge" }, "manual") : null);
  }
  const covTxt = v => ok(v) ? v.toFixed(2) + "×" : "—";
  const covCls = v => !ok(v) ? "" : v < 1 ? "neg" : v < 2 ? "" : "pos";

  function treasuryCard(t) {
    const P = t.provenance || {};
    const stressRows = (t.stress || []).filter(r => ok(r.btc_coverage) || ok(r.pref_coverage_after_debt));
    const refresh = h("button", { class: "ghost small", type: "button", onclick: async () => {
      refresh.disabled = true; refresh.textContent = "Fetching from SEC…";
      try { const r = await api("/api/fundamentals/refresh", { method: "POST" });
        if (r.errors?.length) alert("Refreshed with warnings:\n\n" + r.errors.slice(0, 8).join("\n"));
        await load(true);
      } catch (e) { alert(e.message); refresh.disabled = false; refresh.textContent = "Refresh data"; }
    } }, "Refresh data");
    return card(t.symbol + " treasury", refresh,
      h("div", { class: "big" }, ok(t.mnav) ? t.mnav.toFixed(2) + "×" : "—", h("span", { class: "muted small" }, "  mNAV"),
        h("span", { class: "muted small" }, ok(t.ev_mnav) ? `   EV-mNAV ${t.ev_mnav.toFixed(2)}×` : "")),
      h("p", { class: "muted small", style: "margin:2px 0 12px" }, ok(t.mnav) ? (t.mnav < 1
        ? `Market cap is ${pct(1 - t.mnav, 0)} below the BTC it holds.`
        : `Investors pay a ${pct(t.mnav - 1, 0)} premium over its BTC.`) : "Share count unknown."),
      h("dl", { class: "kv" },
        h("dt", null, "BTC ÷ (debt + preferred)"), h("dd", { class: covCls(t.btc_coverage) }, covTxt(t.btc_coverage)),
        h("dt", null, "Preferreds covered after debt"), h("dd", { class: covCls(t.pref_coverage_after_debt) }, covTxt(t.pref_coverage_after_debt)),
        h("dt", null, "Dividends covered by cash + reserve"), h("dd", null, ok(t.dividend_coverage_years) ? `${t.dividend_coverage_years.toFixed(1)} years` : "—"),
        h("dt", null, "BTC NAV"), h("dd", null, usd(t.btc_nav)),
        h("dt", null, "Market cap"), h("dd", null, usd(t.market_cap)),
        h("dt", null, "Sats per share"), h("dd", null, ok(t.sats_per_share) ? Math.round(t.sats_per_share).toLocaleString() : "—"),
        h("dt", null, "BTC price where mNAV = 1"), h("dd", null, "$" + px(t.implied_btc_price))),
      stressRows.length ? h("div", { style: "margin-top:12px" },
        h("div", { class: "muted small", style: "margin-bottom:4px" }, "If BTC falls" + (t.stress_flag ? "  ⚠ coverage drops below 1.0×" : "")),
        table([{ label: "BTC", l: true, f: r => `${spct(r.btc_move, 0)} ($${px(r.btc_price)})` },
               { label: "BTC ÷ (debt + pref)", f: r => h("span", { class: covCls(r.btc_coverage) }, covTxt(r.btc_coverage)) },
               { label: "Pref after debt", f: r => h("span", { class: covCls(r.pref_coverage_after_debt) }, covTxt(r.pref_coverage_after_debt)) }], stressRows)) : null,
      h("details", { style: "margin-top:12px" }, h("summary", null, "Data sources & dates"),
        h("dl", { class: "kv", style: "margin-top:8px" },
          Object.keys(FIELD_LABEL).map(k => [h("dt", null, FIELD_LABEL[k]), h("dd", null, provCell(P[k], k))]),
          Object.entries(P.series || {}).map(([sname, v]) => [
            h("dt", null, `${sname} shares · rate`),
            h("dd", null, provCell(v.shares, "shares_outstanding"), "  ", v.rate?.value != null ? h("span", { title: v.rate.source }, pct(v.rate.value, 2) + (v.rate.as_of ? ` (from ${v.rate.as_of})` : "")) : h("span", { class: "neg small" }, "rate missing"))])),
        (t.notes || []).map(n => h("p", { class: "muted small", style: "margin:8px 0 0" }, n))));
  }

  // ---------- markets ----------
  function pageMarkets() {
    const syms = Object.keys(S.instruments);
    const rows = syms.map(s => ({ s, q: S.quotes[s] || {}, t: S.tech[s] || {}, i: S.instruments[s] }));
    const tbl = table([
      { label: "Symbol", l: true, f: r => h("span", null, h("span", { class: "sym" }, r.s), h("span", { class: "nm" }, r.i.name)) },
      { label: "Last", f: r => px(r.q.price) },
      { label: "Day", f: r => signed(r.q.change_pct, 2) },
      { label: "1W", f: r => signed(r.t.ret_1w) }, { label: "1M", f: r => signed(r.t.ret_1m) }, { label: "3M", f: r => signed(r.t.ret_3m) },
      { label: "90-day", f: r => S.history.raw?.[r.s] ? C.sparkline(S.history.raw[r.s].slice(-90), { w: 90, h: 22 }) : "" },
      { label: "20d vol", f: r => pct(r.t.rv20, 0) }, { label: "β to BTC", f: r => num(r.t.beta_btc) },
      { label: "vs 200d", f: r => signed(ok(r.t.sma200) ? r.t.price / r.t.sma200 - 1 : null) },
      { label: "RSI", f: r => num(r.t.rsi14, 0) }, { label: "Off high", f: r => signed(r.t.drawdown, 0) },
    ], rows);

    const tcards = Object.values(S.treasury).map(treasuryCard);
    const volRows = Object.entries(S.vol).map(([s, v]) => ({ s, ...v }));
    const vt = table([
      { label: "Underlying", l: true, f: r => h("span", { class: "sym" }, r.s) }, { label: "Expiry", k: "expiry" }, { label: "DTE", k: "dte" },
      { label: "ATM IV", f: r => pct(r.atm_iv, 0) }, { label: "20d RV", f: r => pct(r.rv20, 0) },
      { label: "IV − RV", f: r => signed(ok(r.atm_iv) && ok(r.rv20) ? r.atm_iv - r.rv20 : null, 0) },
      { label: "1σ move", f: r => `±${px(r.expected_move)} (${pct(r.expected_move_pct)})` },
      { label: "25Δ skew", f: r => spct(r.skew_25d) }, { label: "P/C OI", f: r => num(r.put_call_oi) },
      { label: "Max pain", f: r => px(r.max_pain) }, { label: "Put wall", f: r => px(r.put_wall) }, { label: "Call wall", f: r => px(r.call_wall) },
    ], volRows);

    return h("div", null, h("h1", null, "Markets"), h("p", { class: "sub" }, "Prices, trend, volatility and how each name moves with BTC."),
      h("div", { class: "stack" }, card("Watchlist", null, tbl), h("div", { class: "grid g2" }, tcards), card("Options positioning (~30 days)", null, vt)));
  }

  // ---------- income ----------
  function pageIncome() {
    const P = S.prefs;
    const sorted = [...P].filter(p => ok(p.current_yield)).sort((a, b) => b.current_yield - a.current_yield);
    const chart = card("Current yield", `vs ${pct(S.risk_free, 1)} risk-free`,
      chartBox(sorted.length * 30 + 24, el => C.hbarChart(el, {
        labels: sorted.map(p => p.symbol), values: sorted.map(p => p.current_yield * 100), fmt: v => v.toFixed(2) + "%",
        color: () => "var(--series-1)", label: "Current yield by preferred",
        tip: i => { const p = sorted[i]; return [{ label: "Yield", value: pct(p.current_yield, 2) }, { label: "vs par", value: spct(p.discount_to_par) },
          { label: "Type", value: `${p.rate_type}, ${p.cumulative ? "cumulative" : "non-cumulative"}` }, { label: "Rank", value: `${p.issuer} #${p.seniority}` }]; }
      })));
    const tbl = card("Perpetual preferreds", "Sorted by issuer, then seniority (1 = most senior)", table([
      { label: "Symbol", l: true, f: p => h("span", null, h("span", { class: "sym" }, p.symbol), p.warnings.length ? h("span", { class: "warn-ico", title: p.warnings.join("\n") }, " ⚠") : null) },
      { label: "Issuer", l: true, k: "issuer" }, { label: "Rank", k: "seniority" },
      { label: "Price", f: p => px(p.price) }, { label: "vs par", f: p => signed(p.discount_to_par) },
      { label: "Rate", f: p => pct(p.rate, 2) }, { label: "Type", l: true, k: "rate_type" },
      { label: "Cumulative", f: p => p.cumulative ? "Yes" : h("span", { class: "neg" }, "No") },
      { label: "Current yield", f: p => h("b", null, pct(p.current_yield, 2)) }, { label: "Compounded", f: p => pct(p.effective_yield, 2) },
      { label: "Spread", f: p => ok(p.spread_bps) ? Math.round(p.spread_bps).toLocaleString() + "bp" : "—" },
      { label: "1y return if back to par", f: p => signed(p.total_return_to_par_1y) },
      { label: "Conv. premium", f: p => ok(p.conversion_premium) ? pct(p.conversion_premium, 0) : "" },
      { label: "Issuer BTC cover", f: p => h("span", { class: covCls(p.issuer_btc_coverage), title: "Issuer's BTC ÷ (debt + preferreds)" },
          covTxt(p.issuer_btc_coverage), p.issuer_stress_flag ? h("span", { class: "warn-ico", title: "Below 1.0× if BTC falls 20-50%" }, " ⚠") : null) },
      { label: "After debt", f: p => h("span", { class: covCls(p.issuer_pref_coverage_after_debt) }, covTxt(p.issuer_pref_coverage_after_debt)) },
      { label: "Div. cover", f: p => ok(p.issuer_dividend_coverage_years) ? p.issuer_dividend_coverage_years.toFixed(1) + " yrs" : "—" },
      { label: "Notional", f: p => ok(p.notional_usd) ? usd(p.notional_usd) : "—" },
    ], P));
    const warn = P.flatMap(p => p.warnings.map(w => h("div", { class: "notice", style: "margin:0 0 10px" }, "⚠ ", h("span", null, `${p.symbol}: ${w}`))));
    const incomeMoves = S.moves.filter(m => m.kind === "income" || (m.kind === "rebalance" && m.instrument.includes("→")));
    return h("div", null, h("h1", null, "Income"), h("p", { class: "sub" }, "Strategy (STRF, STRC, STRK, STRD) and Strive (SATA, SATS) perpetual preferreds."),
      warn, h("div", { class: "stack" }, tbl,
        h("div", { class: "grid g2" }, chart,
          card("Income ideas", null, incomeMoves.length ? h("div", { class: "moves" }, incomeMoves.map(m => moveCard(m, S.moves.indexOf(m), true)))
            : h("p", { class: "muted" }, "No income moves right now.")))));
  }

  // ---------- options ----------
  async function pageOptions() {
    const root = h("div", null, h("h1", null, "Options"), h("p", { class: "sub" }, "Chains, volatility surface, premium screener and unusual activity."));
    ui.optSym = ui.optSym || "MSTR";
    const symSel = h("select", { "aria-label": "Underlying", onchange: e => { ui.optSym = e.target.value; ui.optExp = null; route(); } },
      S.options_underlyings.map(s => h("option", { value: s, selected: s === ui.optSym }, s)));
    const expSel = h("select", { "aria-label": "Expiry", disabled: true }, h("option", null, "Loading…"));
    root.append(h("div", { class: "toolbar" }, h("label", null, "Underlying", symSel), h("label", null, "Expiry", expSel)));
    const body = h("div", { class: "skeleton" }, `Loading ${ui.optSym} options…`);
    root.append(body);
    $("#page").replaceChildren(root);

    let D;
    try {
      D = await api(`/api/options?sym=${encodeURIComponent(ui.optSym)}${ui.optExp ? "&expiry=" + ui.optExp : ""}`);
    } catch (e) { body.replaceWith(h("div", { class: "notice err" }, e.message)); return; }
    if (!D.expiries || !D.expiries.length) { body.replaceWith(h("div", { class: "empty" }, h("h2", null, `No listed options for ${ui.optSym}`), "Many preferreds have no options market.")); return; }
    expSel.replaceChildren(...D.expiries.map(e => h("option", { value: e, selected: e === D.expiry }, e)));
    expSel.disabled = false;
    expSel.onchange = e => { ui.optExp = e.target.value; route(); };

    const sm = D.summary, rv = S.tech[ui.optSym]?.rv20;
    const closed = ok(sm.quoted_share) && sm.quoted_share < 0.5;
    const tiles = h("div", { class: "tiles" },
      tile("Spot" + (D.proxy ? ` (${D.proxy})` : ""), px(D.spot), h("span", { class: "muted" }, `${sm.dte} days to ${D.expiry}`)),
      tile("ATM implied vol", pct(sm.atm_iv, 0), h("span", { class: "muted" }, `20-day realized ${pct(rv, 0)}`)),
      tile("IV − RV", ok(rv) ? spct(sm.atm_iv - rv, 0) : "—", h("span", { class: "muted" }, ok(rv) ? (sm.atm_iv > rv + 0.1 ? "Rich: favors selling" : sm.atm_iv < rv - 0.05 ? "Cheap: favors buying" : "Fair") : "")),
      tile("Expected move (1σ)", "±" + px(sm.expected_move), h("span", { class: "muted" }, pct(sm.expected_move_pct) + " by expiry")),
      tile("25Δ skew", spct(sm.skew_25d), h("span", { class: "muted" }, ok(sm.skew_25d) ? (sm.skew_25d > 0 ? "Puts bid over calls" : "Calls bid over puts") : "")),
      tile("Put / call OI", num(sm.put_call_oi), h("span", { class: "muted" }, `Max pain ${px(sm.max_pain)}`)));

    const calls = D.chain.filter(r => r.type === "call"), puts = D.chain.filter(r => r.type === "put");
    const strikes = [...new Set(D.chain.map(r => r.strike))].sort((a, b) => a - b);
    const ivOf = (arr, k) => { const r = arr.find(x => x.strike === k); return r && ok(r.iv) ? +(r.iv * 100).toFixed(1) : null; };
    const smile = card("Volatility smile", `${D.expiry} · out-of-the-money options`, chartBox(260, el => C.lineChart(el, {
      x: strikes, xType: "num", height: 260, label: "Implied vol by strike", xLabel: "Strike ",
      // out-of-the-money side of each strike: puts below spot, calls above (where the liquidity is)
      series: [{ name: "Calls", values: strikes.map(k => k >= D.spot ? ivOf(calls, k) : null), color: "var(--series-1)" },
               { name: "Puts", values: strikes.map(k => k <= D.spot ? ivOf(puts, k) : null), color: "var(--series-2)" }],
      refX: [{ x: D.spot, label: "Spot" }], yFmt: v => v.toFixed(0) + "%", xFmt: v => px(v)
    })), h("div", { class: "legend", style: "margin-top:6px" },
      h("span", null, h("i", { class: "line", style: "background:var(--series-1)" }), "Calls"),
      h("span", null, h("i", { class: "line", style: "background:var(--series-2)" }), "Puts")));
    const term = card("Term structure", "ATM implied vol by expiry", chartBox(260, el => C.lineChart(el, {
      x: D.term.map(t => t.dte), xType: "num", height: 260, label: "ATM IV term structure", xLabel: "Days: ",
      series: [{ name: "ATM IV", values: D.term.map(t => ok(t.atm_iv) ? +(t.atm_iv * 100).toFixed(1) : null), color: "var(--series-1)" }],
      refY: ok(rv) ? [{ y: +(rv * 100).toFixed(1), label: `20d realized ${pct(rv, 0)}` }] : [],
      yFmt: v => v.toFixed(0) + "%", xFmt: v => Math.round(v) + "d"
    })));

    const atmK = strikes.reduce((a, b) => Math.abs(b - D.spot) < Math.abs(a - D.spot) ? b : a, strikes[0]);
    const byK = (arr, k) => arr.find(r => r.strike === k) || {};
    const chainRows = strikes.map(k => ({ k, c: byK(calls, k), p: byK(puts, k) }));
    const chain = card("Chain", `${D.expiry} · calls left, puts right · contract = ${D.multiplier === 1 ? "1 BTC" : "100 shares"}`, table([
      { label: "OI", f: r => num(r.c.open_interest, 0) }, { label: "Vol", f: r => num(r.c.volume, 0) },
      { label: "IV", f: r => pct(r.c.iv, 0) }, { label: "Δ", f: r => num(r.c.delta) },
      { label: "Bid", f: r => px(r.c.bid) }, { label: "Ask", f: r => px(r.c.ask) },
      { label: "Strike", cls: "strike", f: r => px(r.k) + (r.k === sm.max_pain ? " ·mp" : "") },
      { label: "Bid", f: r => px(r.p.bid) }, { label: "Ask", f: r => px(r.p.ask) },
      { label: "Δ", f: r => num(r.p.delta) }, { label: "IV", f: r => pct(r.p.iv, 0) },
      { label: "Vol", f: r => num(r.p.volume, 0) }, { label: "OI", f: r => num(r.p.open_interest, 0) },
    ], chainRows, { maxH: 520, rowClass: r => r.k === atmK ? "atm" : null }));

    const scr = D.screen.filter(r => r.type === ui.scrType);
    const screenCard = card("Premium screener", h("div", { class: "chips" }, ["put", "call"].map(t =>
      h("button", { class: "chip" + (ui.scrType === t ? " on" : ""), type: "button", onclick: () => { ui.scrType = t; route(); } },
        t === "put" ? "Cash-secured puts" : "Covered calls"))),
      scr.length ? table([
        { label: "Expiry", l: true, k: "expiry" }, { label: "DTE", k: "dte" }, { label: "Strike", f: r => px(r.strike) },
        { label: "Δ", f: r => num(r.delta) }, { label: "IV", f: r => pct(r.iv, 0) },
        { label: "Premium", f: r => r.price_basis === "bid" ? px(r.premium) : h("span", { title: "Last trade: no live bid" }, px(r.premium) + " ·last") },
        { label: "Yield", f: r => pct(r.period_yield, 2) }, { label: "Annualized", f: r => h("b", null, pct(r.ann_yield, 1)) },
        { label: "Breakeven", f: r => px(r.breakeven) }, { label: "Cushion", f: r => pct(r.cushion, 1) },
        { label: "P(keep premium)", f: r => pct(r.p_profit, 0) }, { label: "OI", f: r => num(r.open_interest, 0) },
      ], scr.slice(0, 15)) : h("p", { class: "muted" }, "Nothing passes the filters (delta 0.10–0.35, 5+ days, open interest ≥ 10)."),
      h("p", { class: "fine" }, "Premium is the bid (what you'd likely get filled at), or the last trade, marked ·last, when the market is closed. Puts are cash-secured at the strike; calls are covered by stock at spot."));

    const unusual = card("Unusual activity", "Today's volume ≫ open interest", D.unusual.length ? table([
      { label: "Expiry", l: true, k: "expiry" }, { label: "Type", l: true, f: r => r.type },
      { label: "Strike", f: r => px(r.strike) }, { label: "Volume", f: r => num(r.volume, 0) }, { label: "OI", f: r => num(r.open_interest, 0) },
      { label: "Vol/OI", f: r => num(r.vol_oi, 1) }, { label: "Mid", f: r => px(r.mid) }, { label: "IV", f: r => pct(r.iv, 0) },
      { label: "Δ", f: r => num(r.delta) }, { label: "Premium", f: r => usd(r.notional) },
    ], D.unusual.slice(0, 12)) : h("p", { class: "muted" }, "Nothing unusual."));

    body.replaceWith(h("div", { class: "stack" },
      closed ? h("div", { class: "notice" }, "⚠ ", h("span", null, `Only ${pct(sm.quoted_share, 0)} of these contracts have a live bid and ask, so the market is probably closed. Prices, implied vol and the screener use last trades, which can be stale; check them again when the market opens.`)) : null,
      tiles, h("div", { class: "grid g2" }, smile, term), screenCard, chain, unusual));
  }

  // ---------- portfolio ----------
  function pagePortfolio() {
    const root = h("div", null, h("h1", null, "Portfolio"), h("p", { class: "sub" }, "Your positions marked to market, risk, income and what-if scenarios."));
    const P = S.portfolio;
    if (!P) {
      root.append(h("div", { class: "card empty" }, h("h2", null, "No portfolio yet"),
        h("p", null, "Add your holdings to get position sizing, BTC exposure, income and scenario analysis. Every suggested move gets tailored to you."),
        h("button", { class: "primary", type: "button", onclick: () => openEditor(root) }, "Add holdings")));
      return root;
    }
    const nEra = P.holdings.filter(x => x.source === "era").length;
    root.append(h("div", { class: "toolbar" }, h("button", { class: "primary small", type: "button", id: "edit-holdings", onclick: () => openEditor(root) }, "Edit holdings & goals"),
      nEra ? h("span", { class: "muted small" }, `${nEra} position${nEra > 1 ? "s come" : " comes"} from your brokerage via Era (tagged Era) and update on their own; they aren't edited here.`) : null,
      S.era?.has_key ? h("span", { class: "muted small" }, S.era.last_push ? `Shared to Era ${new Date(S.era.last_push).toLocaleString()}` : "Not yet shared to Era") : null));
    const tt = P.totals;
    root.append(h("div", { class: "tiles" },
      tile("Net asset value", usd(P.nav), h("span", null, h("span", { class: cls(tt.day_pnl) }, (tt.day_pnl > 0 ? "+" : "") + usd(tt.day_pnl)), h("span", { class: "muted" }, " today"))),
      tile("Unrealized P&L", h("span", { class: cls(tt.pnl) }, usd(tt.pnl)), h("span", { class: "muted" }, tt.cost ? `${spct(tt.pnl / tt.cost)} on ${usd(tt.cost)} cost` : "Add cost basis to see P&L")),
      tile("BTC exposure", ok(P.btc_equiv_coins) ? P.btc_equiv_coins.toFixed(3) + " ₿" : "—", h("span", { class: "muted" }, `${num(P.btc_equiv_usd / P.nav)}× NAV beta-adjusted`)),
      tile("Dividend income", usd(P.annual_income / 12) + "/mo", h("span", { class: "muted" },
        S.goals?.income_target_monthly ? `${pct(P.annual_income / 12 / S.goals.income_target_monthly, 0)} of your ${usd(S.goals.income_target_monthly)}/mo target` : `${usd(P.annual_income)}/yr · ${pct(P.annual_income / P.nav)} of NAV`)),
      tile("Cash", usd(P.cash), h("span", { class: "muted" }, pct(P.cash / P.nav, 0) + " of NAV")),
      tile("Theta", usd(tt.theta_usd) + "/day", h("span", { class: "muted" }, `Vega ${usd(tt.vega_usd)} per vol pt`))));

    const bucketName = b => b === "income" ? "Preferreds" : b === "cash" ? "Cash" : b;
    P.weights.forEach(w => { w.bucket = bucketName(w.bucket); });
    const W = P.weights.filter(w => w.exposure > 0);
    const palette = [1, 2, 3, 4, 5, 6, 7].map(i => `var(--series-${i})`);
    const colorOf = b => b === "Cash" ? "var(--axis)" : palette[W.filter(w => w.bucket !== "Cash").findIndex(w => w.bucket === b) % palette.length];
    const total = W.reduce((a, w) => a + w.exposure, 0) || 1;
    const alloc = card("Allocation", "Options counted at delta",
      h("div", { class: "segbar", role: "img", "aria-label": "Allocation" }, W.map(w => {
        const share = w.exposure / total;
        const el = h("div", { style: `flex:${share};background:${colorOf(w.bucket)}`, tabindex: 0 }, share > 0.09 ? pct(share, 0) : "");
        const show = e => C.showTip(e, w.bucket, [{ label: "Exposure", value: usd(w.exposure) }, { label: "Weight", value: pct(w.weight) }, { label: "Target", value: pct(w.target) }]);
        el.addEventListener("pointermove", show); el.addEventListener("pointerleave", C.hideTip);
        return el;
      })),
      h("div", { class: "legend" }, W.map(w => h("span", null, h("i", { style: `background:${colorOf(w.bucket)}` }), w.bucket))),
      table([{ label: "Bucket", l: true, k: "bucket" }, { label: "Exposure", f: r => usd(r.exposure) }, { label: "Weight", f: r => pct(r.weight) },
        { label: "Target", f: r => pct(r.target) }, { label: "Drift", f: r => signed(r.drift) }], P.weights));

    const sc = P.scenario;
    const scen = card("If BTC moves…", "Each holding moves by its beta to BTC; options repriced", chartBox(230, el => {
      const vals = sc.map(r => r.pnl);
      const iMin = vals.indexOf(Math.min(...vals)), iMax = vals.indexOf(Math.max(...vals));
      C.columnChart(el, { labels: sc.map(r => spct(r.btc_move, 0)), values: vals, height: 230, label: "Portfolio P&L by BTC move",
        color: v => v >= 0 ? "var(--div-pos)" : "var(--div-neg)", fmt: v => usd(v), labelIdx: [iMin, iMax], seriesName: "P&L",
        tip: i => [{ label: "P&L", value: usd(sc[i].pnl) }, { label: "% of NAV", value: spct(sc[i].pnl_pct) }] });
    }), h("details", null, h("summary", { class: "tbl-toggle" }, "Show as table"),
      table([{ label: "BTC move", l: true, f: r => spct(r.btc_move, 0) }, { label: "P&L", f: r => usd(r.pnl) }, { label: "% of NAV", f: r => signed(r.pnl_pct) }], sc)));

    const holdings = card("Holdings", null, table([
      { label: "Position", l: true, f: r => h("span", null, h("span", { class: "sym" }, r.label), r.source === "era" ? h("span", { class: "era-badge", title: "Imported from your brokerage via Era" }, "Era") : null, r.kind !== "option" && r.name && r.name !== r.label ? h("span", { class: "nm trunc", title: r.name }, r.name.replace(" [demo]", "")) : null) },
      { label: "Qty", f: r => num(r.qty, Math.abs(r.qty) < 10 ? 4 : 0) }, { label: "Cost", f: r => px(r.cost) }, { label: "Mark", f: r => px(r.price) },
      { label: "Value", f: r => usd(r.value) }, { label: "Today", f: r => h("span", { class: cls(r.day_pnl) }, usd(r.day_pnl)) },
      { label: "P&L", f: r => h("span", { class: cls(r.pnl) }, usd(r.pnl)) },
      { label: "P&L %", f: r => signed(r.pnl_pct) }, { label: "Delta $", f: r => usd(r.delta_usd) }, { label: "β", f: r => num(r.btc_beta) },
      { label: "BTC-equiv $", f: r => usd(r.btc_equiv_usd) }, { label: "Income/yr", f: r => r.annual_income ? usd(r.annual_income) : "" },
      { label: "Theta/day", f: r => r.theta_usd ? usd(r.theta_usd) : "" },
    ], P.holdings));

    const notes = card("Positioning notes", null,
      P.alerts.length ? h("div", null, P.alerts.map(a => h("div", { class: "notice err", style: "margin:0 0 8px" }, "✕ ", h("span", null, a)))) : null,
      h("ul", { class: "list-plain" }, P.guidance.map(g => h("li", null, g))));
    root.append(h("div", { class: "stack" }, h("div", { class: "grid g2" }, alloc, scen), holdings, notes));
    return root;
  }

  // ---------- holdings editor (live market prices) ----------
  const markCache = new Map();
  async function getMark(sym, type, expiry, strike) {
    const key = [sym, type || "", expiry || "", strike || ""].join("|");
    if (!markCache.has(key)) {
      const qs = new URLSearchParams({ sym });
      if (type) qs.set("type", type);
      if (expiry) qs.set("expiry", expiry);
      if (strike) qs.set("strike", strike);
      markCache.set(key, api("/api/mark?" + qs).catch(e => { markCache.delete(key); throw e; }));
    }
    return markCache.get(key);
  }

  async function openEditor(root) {
    let D;
    try { D = await api("/api/portfolio"); } catch (e) { alert(e.message); return; }
    const pf = D.portfolio;
    const known = Object.keys(S.instruments);
    const rows = [];       // {tr, el:{...}, mark, mult}
    const rowsEl = h("tbody");
    const totals = { value: h("b", null, "—"), nav: h("b", null, "—"), pnl: h("b", null, "—"), cost: h("b", null, "—") };
    const cash = h("input", { type: "number", step: "any", value: pf.cash ?? 0, "aria-label": "Cash", oninput: recalc });
    const datalist = h("datalist", { id: "sym-list" }, known.map(s => h("option", { value: s }, S.instruments[s].name)));

    function recalc() {
      let value = 0, pnl = 0, cost = 0, anyCost = false;
      for (const r of rows) {
        const qty = parseFloat(r.el.qty.value), c = parseFloat(r.el.cost.value);
        const isOpt = !!r.el.type.value;
        const px_ = isOpt ? r.optMid : r.mark?.price;
        const mult = isOpt ? (r.mult || 100) : 1;
        if (ok(px_) && ok(qty)) {
          const v = px_ * qty * mult;
          value += v;
          r.out.value.textContent = usd(v);
          if (ok(c)) {
            const p = (px_ - c) * qty * mult; pnl += p; cost += c * qty * mult; anyCost = true;
            r.out.pnl.replaceChildren(h("span", { class: cls(p) }, usd(p)), h("span", { class: "muted small" }, " " + spct(c ? (px_ / c - 1) * Math.sign(qty) : null)));
          } else r.out.pnl.replaceChildren(h("span", { class: "muted small" }, "add cost"));
        } else { r.out.value.textContent = "—"; r.out.pnl.textContent = ""; }
      }
      const cv = parseFloat(cash.value) || 0;
      totals.value.textContent = usd(value);
      totals.nav.textContent = usd(value + cv);
      totals.pnl.replaceChildren(anyCost ? h("span", { class: cls(pnl) }, usd(pnl)) : document.createTextNode("—"));
      totals.cost.textContent = anyCost ? usd(cost) : "—";
    }

    async function refreshMark(r) {
      const sym = r.el.sym.value.trim().toUpperCase();
      const type = r.el.type.value;
      r.el.strike.disabled = r.el.expiry.disabled = !type;
      r.out.price.replaceChildren(h("span", { class: "muted small" }, sym ? "…" : ""));
      r.out.name.textContent = "";
      r.mark = null; r.optMid = null;
      if (!sym) { recalc(); return; }
      const token = (r.token = (r.token || 0) + 1);
      try {
        const m = await getMark(sym, type, r.el.expiry.value || null, type && r.el.strike.value ? r.el.strike.value : null);
        if (token !== r.token) return;  // a newer edit superseded this lookup
        r.mark = m; r.mult = m.multiplier || 100;
        r.out.name.textContent = m.name || "";
        if (type) {
          // expiry dropdown from the live chain
          const cur = r.el.expiry.value;
          r.el.expiry.replaceChildren(h("option", { value: "" }, m.expiries?.length ? "Choose expiry" : "No options listed"),
            ...(m.expiries || []).map(e => h("option", { value: e, selected: e === cur }, e)));
          r.el.strikeList.replaceChildren(...(m.strikes || []).map(k => h("option", { value: k })));
          if (m.option) {
            r.optMid = ok(m.option.mid) && m.option.mid > 0 ? m.option.mid : m.option.last;
            r.out.price.replaceChildren(h("b", null, px(r.optMid)),
              h("div", { class: "muted small" }, `${px(m.option.bid)} × ${px(m.option.ask)} · IV ${pct(m.option.iv, 0)} · Δ ${num(m.option.delta)}`));
          } else {
            r.out.price.replaceChildren(h("span", { class: "muted small" }, r.el.expiry.value ? (r.el.strike.value ? "Strike not listed" : "Pick a strike")
              : `Underlying $${px(m.price)}`));
          }
        } else {
          r.out.price.replaceChildren(h("b", null, "$" + px(m.price)), " ", signed(m.change_pct, 2));
          r.el.cost.placeholder = px(m.price) + " (market)";
        }
      } catch (e) {
        if (token !== r.token) return;
        r.out.price.replaceChildren(h("span", { class: "neg small" }, "No price: check ticker"));
      }
      recalc();
    }

    function addRow(p = {}) {
      const el = {
        sym: h("input", { type: "text", list: "sym-list", value: p.symbol || "", placeholder: "MSTR", "aria-label": "Symbol", style: "width:90px;text-transform:uppercase" }),
        type: h("select", { "aria-label": "Type", style: "width:88px" }, [["", "Shares"], ["call", "Call"], ["put", "Put"]].map(([v, l]) => h("option", { value: v, selected: (p.type || "") === v }, l))),
        qty: h("input", { type: "number", step: "any", value: p.qty ?? "", placeholder: "Shares", "aria-label": "Quantity", style: "width:92px" }),
        cost: h("input", { type: "number", step: "any", value: p.cost ?? "", placeholder: "Cost / share", "aria-label": "Cost per share", style: "width:100px" }),
        expiry: h("select", { "aria-label": "Expiry", disabled: !p.type, style: "width:128px" }, h("option", { value: p.expiry || "" }, p.expiry || "—")),
        strike: h("input", { type: "number", step: "any", value: p.strike ?? "", placeholder: "Strike", "aria-label": "Strike", disabled: !p.type, style: "width:84px" }),
        strikeList: h("datalist"),
      };
      el.strikeList.id = "strikes-" + Math.random().toString(36).slice(2);
      el.strike.setAttribute("list", el.strikeList.id);
      const out = { price: h("div"), value: h("span"), pnl: h("span"), name: h("div", { class: "muted small", style: "max-width:150px;overflow:hidden;text-overflow:ellipsis" }) };
      const r = { el, out };
      let deb;
      const later = () => { clearTimeout(deb); deb = setTimeout(() => refreshMark(r), 350); };
      el.sym.addEventListener("input", later);
      el.type.addEventListener("change", () => {
        el.qty.placeholder = el.type.value ? "Contracts (−2 = short)" : "Shares";
        el.cost.placeholder = el.type.value ? "Premium / share" : "Cost / share";
        refreshMark(r);
      });
      el.expiry.addEventListener("change", () => refreshMark(r));
      el.strike.addEventListener("change", () => refreshMark(r));
      el.qty.addEventListener("input", recalc);
      el.cost.addEventListener("input", recalc);
      const tr = h("tr", null,
        h("td", null, el.sym, out.name), h("td", null, el.type), h("td", null, el.qty), h("td", null, el.cost),
        h("td", null, el.expiry), h("td", null, el.strike, el.strikeList),
        h("td", { class: "num", style: "text-align:right" }, out.price), h("td", { class: "num", style: "text-align:right" }, out.value),
        h("td", { class: "num", style: "text-align:right" }, out.pnl),
        h("td", null, h("button", { class: "ghost small", type: "button", "aria-label": "Remove position",
          onclick: () => { tr.remove(); rows.splice(rows.indexOf(r), 1); recalc(); } }, "✕")));
      r.tr = tr;
      rows.push(r);
      rowsEl.appendChild(tr);
      if (p.symbol) refreshMark(r); else el.sym.focus();
      return r;
    }

    // quick add: ticker + shares, priced as you type
    const qa = { sym: h("input", { type: "text", list: "sym-list", placeholder: "Ticker, e.g. MSTR", "aria-label": "Ticker", style: "width:150px;text-transform:uppercase" }),
      qty: h("input", { type: "number", step: "any", placeholder: "Shares", "aria-label": "Shares", style: "width:110px" }),
      cost: h("input", { type: "number", step: "any", placeholder: "Cost / share (optional)", "aria-label": "Cost per share", style: "width:180px" }),
      preview: h("span", { class: "muted small" }) };
    let qd;
    qa.sym.addEventListener("input", () => {
      clearTimeout(qd);
      const sym = qa.sym.value.trim().toUpperCase();
      qa.preview.textContent = sym ? "…" : "";
      qd = setTimeout(async () => {
        if (!sym) return;
        try {
          const m = await getMark(sym);
          if (qa.sym.value.trim().toUpperCase() !== sym) return;
          qa.preview.replaceChildren(h("b", null, `${sym} $${px(m.price)}`), " ", signed(m.change_pct, 2), h("span", { class: "muted" }, " · " + (m.name || "")));
        } catch (e) { qa.preview.replaceChildren(h("span", { class: "neg" }, `No market price for ${sym}`)); }
      }, 350);
    });
    const quickAdd = () => {
      const sym = qa.sym.value.trim().toUpperCase();
      if (!sym || !qa.qty.value) { (sym ? qa.qty : qa.sym).focus(); return; }
      const existing = rows.find(r => r.el.sym.value.trim().toUpperCase() === sym && !r.el.type.value);
      if (existing) {
        // merge into the existing line, averaging the cost basis when both are known
        const q0 = parseFloat(existing.el.qty.value) || 0, q1 = parseFloat(qa.qty.value);
        const c0 = parseFloat(existing.el.cost.value), c1 = parseFloat(qa.cost.value);
        existing.el.qty.value = q0 + q1;
        if (ok(c0) && ok(c1)) existing.el.cost.value = +((c0 * q0 + c1 * q1) / (q0 + q1)).toFixed(4);
        recalc();
      } else addRow({ symbol: sym, qty: qa.qty.value, cost: qa.cost.value || undefined });
      qa.sym.value = qa.qty.value = qa.cost.value = ""; qa.preview.textContent = ""; qa.sym.focus();
    };
    [qa.sym, qa.qty, qa.cost].forEach(i => i.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); quickAdd(); } }));

    const tg = pf.targets || {}, lim = pf.limits || {};
    const G = pf.goals || {};
    const gObj = h("select", null, [["", "Not set"], ["income", "Maximum income"], ["growth", "Growth"], ["btc", "Accumulate bitcoin exposure"], ["balanced", "Balanced"]]
      .map(([v, l]) => h("option", { value: v, selected: (G.objective || "") === v }, l)));
    const gInc = h("input", { type: "number", step: "any", min: 0, value: G.income_target_monthly ?? "", placeholder: "e.g. 5000" });
    const gRisk = h("select", null, [["", "Not set"], ["low", "Low"], ["medium", "Medium"], ["high", "High"]]
      .map(([v, l]) => h("option", { value: v, selected: (G.risk || "") === v }, l)));
    const gNotes = h("textarea", { rows: 2, placeholder: "Anything else, in your words: e.g. \"Live off the dividends, keep 6 months cash, don't sell my BTC\"", style: "width:100%;resize:vertical;background:var(--surface-2);border:1px solid var(--border);border-radius:8px;padding:8px;font:inherit;color:inherit" }, G.notes || "");
    const goalsBox = h("div", { class: "goals-box" },
      h("h2", { style: "margin:0 0 4px" }, "Your goals"),
      h("p", { class: "muted small", style: "margin:0 0 10px" }, "These steer the suggested moves and the AI analyst. You can also just tell the analyst your goals in the chat."),
      h("div", { class: "form-grid" }, h("label", null, "Main goal", gObj), h("label", null, "Monthly income target ($)", gInc), h("label", null, "Risk tolerance", gRisk)),
      h("label", { style: "display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--text-2);margin-top:10px" }, "Notes", gNotes));
    // Targets and limits are optional. Blank = not set (null): never rebalanced against.
    // Stored values are a number, null, or {value: 0, explicit_zero: true} for a deliberate 0.
    const allocVal = v => v == null ? null : (typeof v === "object" ? (v.explicit_zero ? 0 : null) : +v);
    const allocField = (group, k, scale, placeholder) => {
      const v = allocVal(group === "t" ? tg[k] : lim[k]);
      const input = h("input", { type: "number", step: "any", min: 0, value: v == null ? "" : +(v * scale).toFixed(2),
        placeholder, "data-group": group, "data-k": k, "data-s": scale, "data-zero": v === 0 ? "1" : "", style: "flex:1;min-width:0" });
      input.addEventListener("input", () => { input.dataset.zero = ""; });
      const clear = h("button", { class: "ghost small", type: "button", title: "Clear: no " + (group === "t" ? "target" : "limit"),
        "aria-label": "Clear", onclick: () => { input.value = ""; input.dataset.zero = ""; input.focus(); } }, "×");
      return h("span", { style: "display:flex;gap:4px" }, input, clear);
    };
    const tIn = k => allocField("t", k, 100, "No target");
    const lIn = (k, scale = 1) => allocField("l", k, scale, "No limit");
    const ZERO_MSG = {
      t: "0% means the terminal will suggest selling everything in this sleeve. Continue?",
      max_single_name: "A 0% single-name limit means every position will be flagged as too big. Continue?",
      max_btc_beta_exposure: "A 0× BTC-beta limit means the terminal will treat any bitcoin exposure as too much. Continue?",
    };
    function readAlloc() {  // -> {targets, limits} or null if the user backed out of a 0
      const out = { targets: {}, limits: {} };
      for (const i of editor.querySelectorAll("[data-group]")) {
        const bucket = i.dataset.group === "t" ? out.targets : out.limits, k = i.dataset.k;
        if (i.value.trim() === "") { bucket[k] = null; continue; }
        const v = +i.value / +i.dataset.s;
        if (!isFinite(v) || v < 0) { bucket[k] = null; continue; }
        if (v === 0) {
          if (k === "min_cash_pct") { bucket[k] = null; continue; }  // a 0% reserve is the same as no reserve
          if (i.dataset.zero !== "1" && !confirm(ZERO_MSG[i.dataset.group === "t" ? "t" : k] || ZERO_MSG.t)) { i.focus(); return null; }
          i.dataset.zero = "1";
          bucket[k] = { value: 0, explicit_zero: true };
          continue;
        }
        bucket[k] = v;
      }
      return out;
    }
    const msg = h("span", { class: "muted small" });

    const save = async () => {
      const positions = rows.map(r => ({
        symbol: r.el.sym.value.trim().toUpperCase(), type: r.el.type.value || undefined, qty: r.el.qty.value,
        cost: r.el.cost.value || undefined, strike: r.el.type.value ? r.el.strike.value : undefined, expiry: r.el.type.value ? r.el.expiry.value : undefined,
      })).filter(p => p.symbol && p.qty);
      const missing = positions.find(p => p.type && (!p.strike || !p.expiry));
      if (missing) { msg.textContent = `${missing.symbol} ${missing.type}: pick an expiry and strike.`; msg.className = "neg small"; return; }
      const alloc = readAlloc();
      if (!alloc) { msg.className = "muted small"; msg.textContent = "Not saved. Change or clear the 0 and save again."; return; }
      const { targets, limits } = alloc;
      try {
        await api("/api/portfolio", { method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ portfolio: { cash: +cash.value || 0, positions, targets, limits,
            goals: { objective: gObj.value, income_target_monthly: gInc.value, risk: gRisk.value, notes: gNotes.value.trim() } } }) });
        msg.className = "muted small"; msg.textContent = "Saved. Recalculating…" + (S.era?.has_key && S.era?.enabled ? " Updating Era in the background." : "");
        await load(false);
        location.hash = "#/portfolio"; route();
      } catch (e) { msg.textContent = "Error: " + e.message; msg.className = "neg small"; }
    };

    const editor = card(D.exists ? "Edit holdings" : "Add your holdings",
      D.example ? "Pre-filled with an example: replace it with yours" : "Prices update live as you type",
      datalist,
      goalsBox,
      h("div", { class: "quickadd" }, h("b", null, "Quick add"), qa.sym, qa.qty, qa.cost,
        h("button", { class: "primary small", type: "button", onclick: quickAdd }, "+ Add"), qa.preview),
      h("div", { class: "tbl-wrap" }, h("table", { class: "edit-table" },
        h("thead", null, h("tr", null, ["Ticker", "Type", "Quantity", "Cost basis", "Expiry", "Strike"].map(t => h("th", { class: "l" }, t)),
          h("th", null, "Market price"), h("th", null, "Market value"), h("th", null, "P&L"), h("th", null, ""))), rowsEl)),
      h("div", { class: "row-actions" },
        h("button", { class: "ghost small", type: "button", onclick: () => addRow() }, "+ Add a line"),
        h("button", { class: "ghost small", type: "button", onclick: () => { const r = addRow(); r.el.type.value = "call"; r.el.type.dispatchEvent(new Event("change")); } }, "+ Add an option"),
        h("button", { class: "ghost small", type: "button", onclick: () => { rows.slice().forEach(r => r.tr.remove()); rows.length = 0; recalc(); } }, "Clear all")),
      h("div", { class: "editor-totals" },
        h("label", null, "Cash ($)", cash),
        h("div", null, h("span", { class: "muted" }, "Positions"), totals.value),
        h("div", null, h("span", { class: "muted" }, "Total value"), totals.nav),
        h("div", null, h("span", { class: "muted" }, "Cost basis"), totals.cost),
        h("div", null, h("span", { class: "muted" }, "Unrealized P&L"), totals.pnl)),
      h("details", { style: "margin-top:16px" }, h("summary", null, "Targets & risk limits (optional)"),
        h("p", { class: "muted small", style: "margin:8px 0" }, "All optional. Targets are % of your portfolio; 'Income' covers all preferreds. Leave a field blank for no target: that sleeve is never rebalanced, and buy ideas are sized from your goals and cash instead."),
        h("div", { class: "form-grid" },
          h("label", null, "MSTR target %", tIn("MSTR")), h("label", null, "BTC target %", tIn("BTC")), h("label", null, "ASST target %", tIn("ASST")),
          h("label", null, "Income target %", tIn("income")), h("label", null, "Max single name %", lIn("max_single_name", 100)),
          h("label", null, "Max BTC-beta exposure (× NAV)", lIn("max_btc_beta_exposure")), h("label", null, "Min cash reserve %", lIn("min_cash_pct", 100)))),
      h("div", { class: "row-actions" }, h("button", { class: "primary", type: "button", onclick: save }, "Save portfolio"),
        h("button", { class: "ghost", type: "button", onclick: () => route() }, "Cancel"), msg));

    (pf.positions || []).forEach(p => addRow(p));
    recalc();
    root.replaceChildren(h("h1", null, "Portfolio"),
      h("p", { class: "sub" }, "Enter a ticker and how many shares you own; the market price is attached automatically. Cost basis is optional and adds P&L. Any ticker your data feed knows works."),
      editor);
    qa.sym.focus();
  }

  // ---------- settings ----------
  async function pageSettings() {
    const root = h("div", null, h("h1", null, "Settings"), h("p", { class: "sub" }, "Company inputs a price feed can't provide. Update them when new 8-Ks come out."));
    $("#page").replaceChildren(root);
    let D;
    try { D = await api("/api/settings"); } catch (e) { root.append(h("div", { class: "notice err" }, e.message)); return; }
    const LABEL = { btc_holdings: "BTC held", shares_outstanding: "Shares outstanding (blank = from feed)", debt_usd: "Debt ($)",
      preferred_notional_usd: "Preferred notional ($)", cash_usd: "Cash ($)", as_of: "As of", rate: "Dividend rate (%)", yahoo: "Feed ticker" };
    const rf = h("input", { type: "number", step: "any", value: +(D.risk_free_rate * 100).toFixed(3) });
    const ua = h("input", { type: "text", value: D.sec_user_agent || "", placeholder: "Your name and email, e.g. Jane Doe jane@example.com" });
    const src = h("select", null, [["deribit", "Deribit (BTC options)"], ["ibit", "IBIT ETF options (proxy)"]].map(([v, l]) => h("option", { value: v, selected: D.btc_options_source === v }, l)));
    const cards = D.instruments.map(it => card(it.symbol, it.name, h("div", { class: "form-grid" }, Object.entries(it.values).map(([k, v]) =>
      h("label", null, LABEL[k] || k, h("input", {
        type: k === "as_of" ? "date" : k === "yahoo" ? "text" : "number", step: "any", "data-sym": it.symbol, "data-k": k,
        value: v == null ? "" : k === "rate" ? +(v * 100).toFixed(4) : v
      }))))));
    const msg = h("span", { class: "muted small" });
    const save = async () => {
      const by = {};
      root.querySelectorAll("[data-sym]").forEach(i => {
        let v = i.value;
        if (i.dataset.k === "rate" && v !== "") v = +v / 100;
        (by[i.dataset.sym] = by[i.dataset.sym] || {})[i.dataset.k] = v;
      });
      try {
        const r = await api("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ risk_free_rate: +rf.value / 100, btc_options_source: src.value, sec_user_agent: ua.value.trim(),
            instruments: Object.entries(by).map(([symbol, values]) => ({ symbol, values })) }) });
        msg.textContent = "Saved to " + r.path + ". Reloading data…";
        await load(true);
      } catch (e) { msg.textContent = "Error: " + e.message; }
    };
    root.append(h("div", { class: "stack" },
      await updateCard(),
      await aiSettingsCard(),
      await eraSettingsCard(),
      card("General", D.path, h("div", { class: "form-grid" }, h("label", null, "Risk-free rate (%)", rf), h("label", null, "BTC options source", src)),
        h("div", { class: "form-grid", style: "grid-template-columns:1fr;margin-top:12px" },
          h("label", null, "SEC contact for treasury data (required by the SEC: your name and email; sent only to sec.gov)", ua))),
      h("div", { class: "grid g2" }, cards),
      h("div", { class: "row-actions" }, h("button", { class: "primary", type: "button", onclick: save }, "Save settings"), msg)));
  }

  // ---------- Era link ----------
  function eraCard() {
    const E = S.era || {};
    if (!E.has_key) return card("Era", null,
      h("p", { class: "muted small", style: "margin:0 0 10px" }, "Link Era to bring in your bank cash, monthly cash flow and brokerage holdings, and to share this portfolio with your Era chats."),
      h("a", { href: "#/settings" }, "Connect Era →"));
    return card("Era", E.error ? h("span", { class: "neg small" }, "Last sync failed") : (E.fetched_at ? "synced " + new Date(E.fetched_at).toLocaleTimeString() : ""),
      h("dl", { class: "kv" },
        h("dt", null, "Bank cash"), h("dd", null, usd(E.bank_cash)),
        h("dt", null, "Card balances"), h("dd", null, usd(E.card_debt)),
        h("dt", null, "Spending / month"), h("dd", null, usd(E.monthly_expense)),
        h("dt", null, "Surplus / month"), h("dd", { class: cls(E.monthly_surplus) }, usd(E.monthly_surplus)),
        h("dt", null, "Reserve covered"), h("dd", null, ok(E.months_covered) ? `${num(E.months_covered, 1)} of ${num(E.reserve_months, 0)} months` : "—"),
        h("dt", null, "Holdings from Era"), h("dd", null, String(E.holdings_count ?? 0)),
        h("dt", null, "Shared to Era"), h("dd", null, E.last_push ? new Date(E.last_push).toLocaleString() : "not yet")),
      (E.warnings || []).slice(0, 2).map(w => h("p", { class: "small", style: "margin:10px 0 0;color:var(--text-2)" }, "⚠ " + w)),
      E.holdings_note ? h("p", { class: "muted small", style: "margin:10px 0 0" }, E.holdings_note) : null,
      E.error ? h("p", { class: "neg small", style: "margin:10px 0 0" }, E.error) : null);
  }

  async function updateCard() {
    const msg = h("span", { class: "muted small" }, "Checking for updates…");
    const btn = h("button", { class: "primary", type: "button", disabled: true }, "Update now");
    const box = card("App updates", null, h("div", { class: "row-actions", style: "margin-top:0" }, btn, msg));
    api("/api/update/check").then(c => {
      if (c.error) { msg.textContent = `You're on ${c.current}. ${c.error}`; return; }
      if (c.available) { msg.textContent = `Version ${c.latest} is available (you have ${c.current}).`; btn.disabled = !c.can_update; }
      else msg.textContent = `You're on the latest version (${c.current}).`;
    }).catch(e => { msg.textContent = e.message; });
    btn.onclick = () => runUpdate(btn, msg);
    return box;
  }

  async function runUpdate(btn, msg) {
    btn.disabled = true;
    msg.className = "muted small"; msg.textContent = "Downloading and installing… (about a minute)";
    try {
      const r = await api("/api/update/apply", { method: "POST" });
      msg.textContent = `Installed ${r.version}. Restarting…`;
      for (let i = 0; i < 60; i++) {
        await new Promise(res => setTimeout(res, 1000));
        try { const v = await (await fetch("/api/version", { cache: "no-store" })).json(); if (v.version === r.version) { location.reload(); return; } } catch (_) { }
      }
      msg.textContent = "Installed. Close the app and open it again from the taskbar.";
    } catch (e) { msg.className = "neg small"; msg.textContent = e.message; btn.disabled = false; }
  }

  async function checkUpdateBanner() {
    if (sessionStorage.getItem("btcterm-upd-checked")) return;
    sessionStorage.setItem("btcterm-upd-checked", "1");
    try {
      const c = await api("/api/update/check");
      if (!c.available || !c.can_update) return;
      const btn = h("button", { class: "primary small", type: "button" }, "Update now");
      const msg = h("span", null, `A new version (${c.latest}) is available.`);
      const n = h("div", { class: "notice" }, "⬆ ", msg, btn);
      btn.onclick = () => runUpdate(btn, msg);
      $("#banner").prepend(n);
    } catch (_) { }
  }

  async function aiSettingsCard() {
    let D;
    try { D = await api("/api/ai"); } catch (e) { return card("AI analyst", null, h("div", { class: "notice err" }, e.message)); }
    const key = h("input", { type: "password", autocomplete: "off", style: "width:100%",
      placeholder: D.source === "saved key" ? "Key saved. Paste a new one to replace" : "sk-ant-…  (optional if you've run ant auth login)" });
    const msg = h("span", { class: "muted small" });
    const put = async body => {
      const r = await api("/api/ai", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      key.value = ""; msg.textContent = r.configured ? `Ready (${r.source}).` : "No credentials found.";
    };
    return card("AI analyst", D.configured ? `Ready · ${D.source}` : "Not set up",
      h("p", { class: "muted small", style: "margin:0 0 12px" },
        `The ✦ Ask AI panel runs on ${D.model} through the Anthropic API. It reads the market data, your portfolio, the suggested moves and (if linked) your Era accounts, and it can't trade or change anything. `,
        "Usage is billed to your Anthropic API account, separate from a Claude.ai subscription. Easiest setup: run ", h("code", null, "ant auth login"),
        " once on this computer. Or paste an API key from console.anthropic.com; it's stored only on this computer."),
      h("div", { class: "form-grid", style: "grid-template-columns:1fr" }, h("label", null, "Anthropic API key", key)),
      h("div", { class: "row-actions" },
        h("button", { class: "primary", type: "button", onclick: () => key.value.trim() && put({ api_key: key.value.trim() }) }, "Save key"),
        D.source === "saved key" ? h("button", { class: "ghost", type: "button", onclick: () => put({ clear_key: true }) }, "Remove key") : null,
        h("button", { class: "ghost", type: "button", onclick: async () => { msg.textContent = "Testing…"; const t = await api("/api/ai/test", { method: "POST" }); msg.textContent = t.message; msg.className = t.ok ? "pos small" : "neg small"; } }, "Test"),
        h("button", { class: "ghost", type: "button", onclick: () => window.AIPanel && window.AIPanel.open(true) }, "Open the analyst"), msg));
  }

  async function eraSettingsCard() {
    let D;
    try { D = await api("/api/era"); } catch (e) { return card("Era", null, h("div", { class: "notice err" }, e.message)); }
    const st = D.settings;
    const key = h("input", { type: "password", autocomplete: "off", placeholder: D.has_key ? `Saved (${D.key_hint}). Paste a new key to replace` : "Paste your Era API key", style: "width:100%" });
    const url = h("input", { type: "text", value: st.url || "", style: "width:100%" });
    const reserve = h("input", { type: "number", step: "any", min: 0, value: st.reserve_months ?? 6 });
    const chk = (k, label, hint) => { const i = h("input", { type: "checkbox", checked: !!st[k], "data-era": k }); return h("label", { class: "check" }, i, h("span", null, h("b", null, label), h("br"), h("span", { class: "muted small" }, hint))); };
    const msg = h("span", { class: "muted small" });
    const box = h("div");
    const body = () => {
      const o = { url: url.value, reserve_months: reserve.value };
      box.querySelectorAll("[data-era]").forEach(i => { o[i.dataset.era] = i.checked; });
      if (key.value.trim()) o.api_key = key.value.trim();
      return o;
    };
    const run = async (label, fn) => {
      msg.className = "muted small"; msg.textContent = label + "…";
      try { msg.textContent = await fn(); msg.className = "pos small"; }
      catch (e) { msg.textContent = e.message; msg.className = "neg small"; }
    };
    const save = () => run("Saving", async () => {
      await api("/api/era", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body()) });
      key.value = ""; return "Saved.";
    });
    const test = () => run("Testing connection", async () => {
      await api("/api/era", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body()) });
      key.value = "";
      const r = await api("/api/era/test", { method: "POST" });
      return r.ok ? `Connected to ${r.endpoint} (${r.tool_count} tools).` : `Connected, but missing tools: ${r.missing.join(", ")}`;
    });
    const sync = () => run("Syncing with Era", async () => {
      const r = await api("/api/era/sync", { method: "POST" });
      await load(false);
      return `Synced. Pulled ${usd(r.pulled.bank_cash)} bank cash and ${r.pulled.holdings_count ?? 0} holdings; shared your portfolio to Era.`;
    });
    const remove = () => run("Removing key", async () => {
      await api("/api/era", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clear_key: true }) });
      await load(false); return "Key removed.";
    });
    box.append(...[
      h("p", { class: "muted small", style: "margin:0 0 12px" },
        "Brings in bank cash, card balances, 90-day cash flow and any brokerage holdings you connect in Era. Shares back a manual Era account, \"Investment terminal (btcterm)\", plus a note with your positions and top moves, so your Era chat in Claude can see this portfolio. ",
        "Create an API key in the Era dashboard (era.app). It's stored on this computer only, in ~/.btcterm/secrets.json."),
      h("div", { class: "form-grid", style: "grid-template-columns:2fr 2fr 1fr" },
        h("label", null, "API key", key), h("label", null, "Era server", url), h("label", null, "Reserve (months of spending)", reserve)),
      h("div", { class: "checks" },
        chk("enabled", "Use Era", "Turn the whole link on or off"),
        chk("import_holdings", "Import brokerage holdings", "Positions Era sees are added to your portfolio, tagged Era"),
        chk("use_bank_cash", "Count spare bank cash", "Cash above your reserve can fund suggested moves"),
        chk("push_on_save", "Share portfolio to Era on save", "Updates the Era account and note whenever you save holdings")),
      h("div", { class: "row-actions" },
        h("button", { class: "primary", type: "button", onclick: save }, "Save"),
        h("button", { class: "ghost", type: "button", onclick: test }, "Test connection"),
        h("button", { class: "ghost", type: "button", onclick: sync, disabled: !D.has_key }, "Sync now"),
        D.has_key ? h("button", { class: "ghost", type: "button", onclick: remove }, "Remove key") : null,
        msg),
      D.last_push ? h("p", { class: "muted small", style: "margin:10px 0 0" }, "Last shared to Era: " + new Date(D.last_push).toLocaleString()) : null,
      D.error ? h("p", { class: "neg small", style: "margin:6px 0 0" }, "Last pull error: " + D.error) : null,
      D.push_error ? h("p", { class: "neg small", style: "margin:6px 0 0" }, "Last share error: " + D.push_error) : null,
      h("p", { class: "muted small", style: "margin:12px 0 0" }, "No brokerage in Era yet? ",
        h("a", { href: "https://era.app/app?autoconnect=true&kind=investments", target: "_blank", rel: "noopener" }, "Connect one in Era →"))
    ].filter(Boolean));
    return card("Era link", D.has_key ? "Key saved" : "Not connected", box);
  }

  // ---------- router ----------
  const PAGES = { overview: pageOverview, moves: pageMoves, markets: pageMarkets, income: pageIncome, options: pageOptions, portfolio: pagePortfolio, settings: pageSettings };
  async function route() {
    const name = (location.hash.replace(/^#\//, "") || "overview").split("?")[0];
    const fn = PAGES[name] || pageOverview;
    document.querySelectorAll("#nav a").forEach(a => a.classList.toggle("active", a.dataset.page === name));
    C.hideTip();
    if (!S && name !== "settings") { $("#page").replaceChildren(h("div", { class: "skeleton" }, "Loading market data…")); return; }
    const out = await fn();
    if (out) $("#page").replaceChildren(out);
  }

  // ---------- theme ----------
  function setTheme(t) {
    document.documentElement.dataset.theme = t;
    localStorage.setItem("btcterm-theme", t);
    $("#theme-toggle").textContent = t === "dark" ? "Light mode" : "Dark mode";
  }
  window.BTC = { get state() { return S; } };
  let shownErr = false;
  const showErr = msg => {
    if (shownErr) return; shownErr = true;
    const n = h("div", { class: "notice err" }, "✕ ", h("span", null, "Something went wrong on this page: " + msg + ". Press Refresh, or reopen the app. If it keeps happening, send a screenshot of this."),
      h("button", { class: "x", "aria-label": "Dismiss", onclick: () => { n.remove(); shownErr = false; } }, "×"));
    $("#banner").prepend(n);
  };
  addEventListener("error", e => showErr(e.message || "script error"));
  addEventListener("unhandledrejection", e => showErr(String(e.reason?.message || e.reason)));
  setTimeout(checkUpdateBanner, 4000);
  api("/api/version").then(v => { const f = document.querySelector(".sidebar-foot .fine"); if (f) f.textContent = `v${v.version} · Analytics only, not investment advice.`; }).catch(() => { });
  setTheme(localStorage.getItem("btcterm-theme") || "dark");
  $("#theme-toggle").addEventListener("click", () => { setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"); route(); });
  $("#refresh").addEventListener("click", () => load(true));
  $("#quit-app").addEventListener("click", async () => {
    if (!confirm("Quit BTC Treasury Desk? This stops it running in the background.")) return;
    try { await fetch("/api/quit", { method: "POST" }); } catch (_) { }
    document.body.replaceChildren(h("div", { class: "empty", style: "padding-top:20vh" }, h("h2", null, "BTC Treasury Desk has stopped"), "You can close this window. Start it again from the taskbar."));
    setTimeout(() => window.close(), 400);
  });
  addEventListener("hashchange", route);
  let rz; addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(route, 200); });
  route();
  load(false);
  setInterval(() => { if (!document.hidden) load(false); }, 5 * 60 * 1000);
})();
