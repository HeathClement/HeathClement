/* Small dependency-free SVG charts: line (with crosshair), columns, sparkline.
   Colors are CSS custom properties so light/dark themes swap in one place. */
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const tip = () => document.getElementById("tooltip");

  function s(tag, attrs = {}, parent) {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "style") el.setAttribute("style", v);
      else if (k === "text") el.textContent = v;
      else el.setAttribute(k, v);
    }
    if (parent) parent.appendChild(el);
    return el;
  }

  function niceTicks(min, max, n = 5) {
    if (!isFinite(min) || !isFinite(max)) return [0, 1];
    if (min === max) { min -= 1; max += 1; }
    const span = max - min;
    const step0 = span / n;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(st => span / st <= n) || 10 * mag;
    const lo = Math.floor(min / step) * step, hi = Math.ceil(max / step) * step;
    const out = [];
    for (let v = lo; v <= hi + step / 2; v += step) out.push(+v.toFixed(10));
    return out;
  }

  function showTip(evt, header, rows) {
    const t = tip();
    t.replaceChildren();
    const h = document.createElement("div"); h.className = "tt-h"; h.textContent = header; t.appendChild(h);
    for (const r of rows) {
      const row = document.createElement("div"); row.className = "tt-r";
      const lab = document.createElement("span");
      if (r.color) { const i = document.createElement("i"); i.style.background = r.color; lab.appendChild(i); }
      lab.appendChild(document.createTextNode(r.label));
      const val = document.createElement("b"); val.textContent = r.value;
      row.append(lab, val); t.appendChild(row);
    }
    t.hidden = false;
    const pad = 14, w = t.offsetWidth, hgt = t.offsetHeight;
    let x = evt.clientX + pad, y = evt.clientY + pad;
    if (x + w > innerWidth - 8) x = evt.clientX - w - pad;
    if (y + hgt > innerHeight - 8) y = evt.clientY - hgt - pad;
    t.style.left = x + "px"; t.style.top = y + "px";
  }
  function hideTip() { tip().hidden = true; }

  /**
   * lineChart(el, {x, series:[{name, values, color}], height, yFmt, xFmt, xType:'date'|'num',
   *                refX:[{x,label}], refY:[{y,label}], endLabels, yZero})
   */
  function lineChart(el, o) {
    el.replaceChildren();
    el.classList.add("chart");
    const W = Math.max(el.clientWidth || 600, 280), H = o.height || 260;
    const m = { t: 12, r: o.endLabels ? 64 : 16, b: 26, l: 52 };
    const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-label": o.label || "line chart" }, el);
    const xs = o.x;
    const n = xs.length;
    if (!n) return;
    const xNum = o.xType === "date" ? xs.map(d => new Date(d).getTime()) : xs.map(Number);
    const all = o.series.flatMap(sr => sr.values.filter(v => v != null && isFinite(v)));
    if (o.refY) o.refY.forEach(r => all.push(r.y));
    let yMin = Math.min(...all), yMax = Math.max(...all);
    if (o.yZero) yMin = Math.min(0, yMin);
    const pad = (yMax - yMin) * 0.06 || 1;
    const ticks = niceTicks(yMin - pad, yMax + pad, 5);
    const y0 = ticks[0], y1 = ticks[ticks.length - 1];
    const x0 = Math.min(...xNum), x1 = Math.max(...xNum);
    const X = v => m.l + (x1 === x0 ? 0.5 : (v - x0) / (x1 - x0)) * (W - m.l - m.r);
    const Y = v => m.t + (1 - (v - y0) / (y1 - y0)) * (H - m.t - m.b);
    const yFmt = o.yFmt || (v => v.toLocaleString());
    const xFmt = o.xFmt || (v => o.xType === "date" ? new Date(v).toLocaleDateString(undefined, { month: "short", year: "2-digit" }) : v.toLocaleString());

    for (const t of ticks) {
      s("line", { x1: m.l, x2: W - m.r, y1: Y(t), y2: Y(t), class: t === y0 ? "axisline" : "gridline" }, svg);
      s("text", { x: m.l - 8, y: Y(t) + 4, "text-anchor": "end", class: "tick", text: yFmt(t) }, svg);
    }
    const nx = Math.min(6, n);
    for (let i = 0; i < nx; i++) {
      const v = x0 + (x1 - x0) * (i / Math.max(nx - 1, 1));
      s("text", { x: X(v), y: H - 6, "text-anchor": i === 0 ? "start" : i === nx - 1 ? "end" : "middle", class: "tick", text: xFmt(v) }, svg);
    }
    (o.refY || []).forEach(r => {
      s("line", { x1: m.l, x2: W - m.r, y1: Y(r.y), y2: Y(r.y), class: "ref" }, svg);
      s("text", { x: m.l + 4, y: Y(r.y) - 5, "text-anchor": "start", class: "ref-label", text: r.label }, svg);
    });
    (o.refX || []).forEach(r => {
      const xv = o.xType === "date" ? new Date(r.x).getTime() : r.x;
      if (xv < x0 || xv > x1) return;
      s("line", { x1: X(xv), x2: X(xv), y1: m.t, y2: H - m.b, class: "ref" }, svg);
      s("text", { x: X(xv) + 5, y: m.t + 10, class: "ref-label", text: r.label }, svg);
    });

    const ends = [];
    o.series.forEach(sr => {
      let d = "", pen = false;
      sr.values.forEach((v, i) => {
        if (v == null || !isFinite(v)) { pen = false; return; }
        d += (pen ? "L" : "M") + X(xNum[i]).toFixed(1) + "," + Y(v).toFixed(1);
        pen = true;
      });
      s("path", { d, fill: "none", style: `stroke:${sr.color};stroke-width:2;stroke-linejoin:round;stroke-linecap:round` }, svg);
      let li = sr.values.length - 1;
      while (li >= 0 && (sr.values[li] == null || !isFinite(sr.values[li]))) li--;
      if (li >= 0) {
        const cx = X(xNum[li]), cy = Y(sr.values[li]);
        s("circle", { cx, cy, r: 4, style: `fill:${sr.color};stroke:var(--surface);stroke-width:2` }, svg);
        ends.push({ y: cy, x: cx, text: sr.name + (o.endValue ? " " + yFmt(sr.values[li]) : "") });
      }
    });
    if (o.endLabels) {
      ends.sort((a, b) => a.y - b.y);
      for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 14) ends[i].y = ends[i - 1].y + 14;
      ends.forEach(e => s("text", { x: e.x + 9, y: e.y + 4, class: "endlabel", text: e.text }, svg));
    }

    // crosshair + one tooltip listing every series
    const ch = s("line", { y1: m.t, y2: H - m.b, class: "crosshair", visibility: "hidden" }, svg);
    const dots = o.series.map(sr => s("circle", { r: 4, visibility: "hidden", style: `fill:${sr.color};stroke:var(--surface);stroke-width:2` }, svg));
    const hit = s("rect", { x: m.l, y: m.t, width: W - m.l - m.r, height: H - m.t - m.b, fill: "transparent", tabindex: 0 }, svg);
    function at(i, evt) {
      const xv = xNum[i];
      ch.setAttribute("x1", X(xv)); ch.setAttribute("x2", X(xv)); ch.setAttribute("visibility", "visible");
      o.series.forEach((sr, k) => {
        const v = sr.values[i];
        if (v == null || !isFinite(v)) { dots[k].setAttribute("visibility", "hidden"); return; }
        dots[k].setAttribute("cx", X(xv)); dots[k].setAttribute("cy", Y(v)); dots[k].setAttribute("visibility", "visible");
      });
      const head = o.xType === "date" ? new Date(xs[i]).toLocaleDateString(undefined, { dateStyle: "medium" }) : (o.xLabel || "") + xFmt(xv);
      showTip(evt, head, o.series.map(sr => ({ label: sr.name, color: sr.color, value: sr.values[i] == null ? "—" : (o.tipFmt || yFmt)(sr.values[i]) })));
    }
    let cur = n - 1;
    hit.addEventListener("pointermove", evt => {
      const rect = svg.getBoundingClientRect();
      const px = (evt.clientX - rect.left) * (W / rect.width);
      let best = 0, bd = Infinity;
      xNum.forEach((v, i) => { const d = Math.abs(X(v) - px); if (d < bd) { bd = d; best = i; } });
      cur = best; at(best, evt);
    });
    hit.addEventListener("pointerleave", () => { hideTip(); ch.setAttribute("visibility", "hidden"); dots.forEach(d => d.setAttribute("visibility", "hidden")); });
    hit.addEventListener("keydown", evt => {
      if (evt.key !== "ArrowLeft" && evt.key !== "ArrowRight") return;
      cur = Math.max(0, Math.min(n - 1, cur + (evt.key === "ArrowRight" ? 1 : -1)));
      const r = svg.getBoundingClientRect();
      at(cur, { clientX: r.left + X(xNum[cur]) * r.width / W, clientY: r.top + 20 });
      evt.preventDefault();
    });
    hit.addEventListener("blur", hideTip);
  }

  /** columnChart(el, {labels, values, color(v,i), fmt, height, labelIdx:[i...], tip(i)}) */
  function columnChart(el, o) {
    el.replaceChildren();
    el.classList.add("chart");
    const W = Math.max(el.clientWidth || 500, 260), H = o.height || 220;
    const m = { t: 18, r: 10, b: 26, l: 56 };
    const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-label": o.label || "column chart" }, el);
    const vals = o.values;
    const ticks = niceTicks(Math.min(0, ...vals), Math.max(0, ...vals), 4);
    const y0 = ticks[0], y1 = ticks[ticks.length - 1];
    const Y = v => m.t + (1 - (v - y0) / (y1 - y0)) * (H - m.t - m.b);
    const fmt = o.fmt || (v => v.toLocaleString());
    ticks.forEach(t => {
      s("line", { x1: m.l, x2: W - m.r, y1: Y(t), y2: Y(t), class: t === 0 ? "axisline" : "gridline" }, svg);
      s("text", { x: m.l - 8, y: Y(t) + 4, "text-anchor": "end", class: "tick", text: fmt(t) }, svg);
    });
    const band = (W - m.l - m.r) / vals.length;
    const bw = Math.min(24, band * 0.6);
    const labelSet = new Set(o.labelIdx || []);
    vals.forEach((v, i) => {
      const cx = m.l + band * (i + 0.5);
      const top = Y(Math.max(v, 0)), bot = Y(Math.min(v, 0));
      const h = Math.max(bot - top, 1), r = Math.min(4, h);
      const x = cx - bw / 2;
      // rounded data-end, square at the baseline
      const d = v >= 0
        ? `M${x},${bot}V${top + r}Q${x},${top} ${x + r},${top}H${x + bw - r}Q${x + bw},${top} ${x + bw},${top + r}V${bot}Z`
        : `M${x},${top}V${bot - r}Q${x},${bot} ${x + r},${bot}H${x + bw - r}Q${x + bw},${bot} ${x + bw},${bot - r}V${top}Z`;
      s("path", { d, class: "bar", style: `fill:${o.color ? o.color(v, i) : "var(--series-1)"}` }, svg);
      s("text", { x: cx, y: H - 8, "text-anchor": "middle", class: "tick", text: o.labels[i] }, svg);
      if (labelSet.has(i)) {
        s("text", { x: cx, y: v >= 0 ? top - 5 : bot + 13, "text-anchor": "middle", class: "endlabel", text: fmt(v) }, svg);
      }
      const hit = s("rect", { x: m.l + band * i, y: m.t, width: band, height: H - m.t - m.b, fill: "transparent", tabindex: 0 }, svg);
      const show = evt => showTip(evt, o.labels[i], o.tip ? o.tip(i) : [{ label: o.seriesName || "Value", value: fmt(v) }]);
      hit.addEventListener("pointermove", show);
      hit.addEventListener("pointerleave", hideTip);
      hit.addEventListener("focus", () => { const r = hit.getBoundingClientRect(); show({ clientX: r.left + r.width / 2, clientY: r.top }); });
      hit.addEventListener("blur", hideTip);
    });
  }

  /** horizontal bars, one series: hbarChart(el, {labels, values, fmt, color, sub:[text]}) */
  function hbarChart(el, o) {
    el.replaceChildren();
    el.classList.add("chart");
    const row = 30, W = Math.max(el.clientWidth || 500, 260), H = o.labels.length * row + 24;
    const m = { l: 64, r: 70 };
    const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-label": o.label || "bar chart" }, el);
    const max = Math.max(...o.values, 0) || 1;
    const X = v => m.l + (v / max) * (W - m.l - m.r);
    s("line", { x1: m.l, x2: m.l, y1: 0, y2: H - 20, class: "axisline" }, svg);
    o.values.forEach((v, i) => {
      const y = i * row + 6, bh = 18, x2 = X(v), r = Math.min(4, x2 - m.l);
      s("path", { d: `M${m.l},${y}H${x2 - r}Q${x2},${y} ${x2},${y + r}V${y + bh - r}Q${x2},${y + bh} ${x2 - r},${y + bh}H${m.l}Z`,
                  class: "bar", style: `fill:${o.color ? o.color(i) : "var(--series-1)"}` }, svg);
      s("text", { x: m.l - 8, y: y + 13, "text-anchor": "end", class: "endlabel", text: o.labels[i] }, svg);
      s("text", { x: x2 + 6, y: y + 13, class: "tick", text: (o.fmt || String)(v) }, svg);
      const hit = s("rect", { x: 0, y: y - 4, width: W, height: row, fill: "transparent", tabindex: 0 }, svg);
      const show = evt => showTip(evt, o.labels[i], o.tip ? o.tip(i) : [{ label: "Value", value: (o.fmt || String)(v) }]);
      hit.addEventListener("pointermove", show);
      hit.addEventListener("pointerleave", hideTip);
    });
  }

  function sparkline(values, { w = 110, h = 28, color = "var(--text-2)", accent = "var(--series-1)" } = {}) {
    const svg = s("svg", { viewBox: `0 0 ${w} ${h}`, width: w, height: h, class: "spark", "aria-hidden": "true" });
    const v = values.filter(x => x != null && isFinite(x));
    if (v.length < 2) return svg;
    const lo = Math.min(...v), hi = Math.max(...v);
    const X = i => 2 + i / (v.length - 1) * (w - 6), Y = x => 3 + (1 - (x - lo) / (hi - lo || 1)) * (h - 6);
    s("path", { d: v.map((x, i) => (i ? "L" : "M") + X(i).toFixed(1) + "," + Y(x).toFixed(1)).join(""), fill: "none",
                style: `stroke:${color};stroke-width:1.5;stroke-linejoin:round` }, svg);
    s("circle", { cx: X(v.length - 1), cy: Y(v[v.length - 1]), r: 2.5, style: `fill:${accent}` }, svg);
    return svg;
  }

  window.Charts = { lineChart, columnChart, hbarChart, sparkline, showTip, hideTip };
})();
