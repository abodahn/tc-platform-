/* Procurement Analytics workspace (approvals/analytics*.html).
   Draws every chart card from the JSON specs the server put in #an-data,
   gives each a Chart / Table toggle, sends a click on a bar, slice or table row
   to the request list filtered to it, runs the report builder live, and turns
   the filter bar into a bottom sheet on phones, loads the All requests table
   when it nears the screen, and adds motion that only enhances what is already
   drawn (count-up, rise-in, charts drawn on first sight) — none at all under
   prefers-reduced-motion, and every animation ends on its final value. No
   network libraries: Chart.js is the vendored copy (works offline). */
(function () {
  "use strict";
  var el = document.getElementById("an-data");
  if (!el || !window.Chart) return;
  var DATA = JSON.parse(el.textContent || "{}");
  var L = DATA.L || {};
  var lang = DATA.lang || document.documentElement.lang || "en";
  var NL = lang === "ar" ? "ar-u-nu-latn" : lang;
  var RTL = document.documentElement.dir === "rtl";
  var REDUCE = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var MOTION = !REDUCE && !!(Element.prototype.animate && window.requestAnimationFrame);
  var EASE = "cubic-bezier(.22, 1, .36, 1)";
  var charts = {};

  function css(name, fallback) {
    var v = getComputedStyle(document.body).getPropertyValue(name);
    return (v && v.trim()) || fallback;
  }
  function palette() {
    var out = [];
    for (var i = 1; i <= 8; i++) out.push(css("--an-" + i, "#3366cc"));
    return out;
  }
  var ROLE = { base: "--an-1", hot: "--tc-red", muted: "--an-muted", good: "--ok" };

  function num(v, unit) {
    if (v === null || v === undefined || isNaN(v)) return "—";
    var d = unit === "EGP" ? 0 : (unit === "" ? 2 : 1);
    var s = new Intl.NumberFormat(NL, { maximumFractionDigits: d }).format(v);
    if (unit === "%") return s + "%";
    if (unit === "h") return s + " " + (L.h || "h");
    if (unit === "days") return s + " " + (L.days || "days");
    return s;
  }
  function compact(v) {
    return new Intl.NumberFormat(NL, { notation: "compact", maximumFractionDigits: 1 }).format(v);
  }
  function short(s) { s = String(s == null ? "" : s); return s.length > 20 ? s.slice(0, 19) + "…" : s; }

  /* ---------- drill-down ---------- */
  function drillUrl(spec, i, j) {
    if (!spec.dp || !DATA.list) return null;
    var a = spec.dp[i], b = spec.sp ? spec.sp[j] : null;
    if (!a) return null;
    var p = {}, k;
    for (k in (spec.base || {})) p[k] = spec.base[k];
    [a, b].forEach(function (x) {
      if (!x) return;
      for (var key in x) {
        if (key === "from" && p.from) p.from = x.from > p.from ? x.from : p.from;
        else if (key === "to" && p.to) p.to = x.to < p.to ? x.to : p.to;
        else p[key] = x[key];
      }
    });
    return DATA.list + "?" + new URLSearchParams(p).toString();
  }

  /* ---------- table fallback (DOM methods only: labels are user data) ---------- */
  function buildTable(box, spec) {
    box.textContent = "";
    var multi = spec.series.length > 1;
    var head = multi ? [(spec.cols && spec.cols[0]) || ""].concat(spec.series.map(function (s) { return s.label; }))
                     : (spec.cols || ["", spec.series[0] ? spec.series[0].label : ""]);
    var t = document.createElement("table"); t.className = "tbl an-tbl";
    var tr = document.createElement("tr");
    head.forEach(function (h, i) {
      var th = document.createElement("th"); th.scope = "col"; th.textContent = h;
      if (i) th.className = "num"; tr.appendChild(th);
    });
    var thead = document.createElement("thead"); thead.appendChild(tr); t.appendChild(thead);
    var tb = document.createElement("tbody");
    spec.labels.forEach(function (lab, i) {
      var row = document.createElement("tr");
      var th = document.createElement("th"); th.scope = "row";
      var url = drillUrl(spec, i, 0);
      if (url) { var a = document.createElement("a"); a.href = url; a.textContent = lab; th.appendChild(a); }
      else th.textContent = lab;
      row.appendChild(th);
      var vals = multi ? spec.series.map(function (s) { return num(s.data[i], spec.unit); })
                       : [num(spec.series[0].data[i], spec.unit)].concat(spec.n ? [num(spec.n[i], "")] : []);
      vals.forEach(function (v) { var td = document.createElement("td"); td.className = "num"; td.textContent = v; row.appendChild(td); });
      tb.appendChild(row);
    });
    t.appendChild(tb); box.appendChild(t);
  }

  /* ---------- one chart ---------- */
  // anim: the first draw of a card on screen (900 ms, each point a little after
  // the one before); redraws (theme, builder, toggles) are instant.
  function draw(card, spec, anim) {
    card._anDrawn = true;
    var key = card.getAttribute("data-spec");
    if (charts[key]) { charts[key].destroy(); delete charts[key]; }
    var canvasBox = card.querySelector(".an-canvas"), empty = card.querySelector(".an-empty"),
        tableBox = card.querySelector(".an-table"), toggle = card.querySelector(".an-toggle");
    var has = spec && spec.labels && spec.labels.length &&
              spec.series.some(function (s) { return s.data.some(function (v) { return v !== null && v !== 0; }); });
    empty.hidden = !!has;
    if (!has) { canvasBox.hidden = true; tableBox.hidden = true; if (toggle) toggle.hidden = true; return; }
    if (toggle) toggle.hidden = false;
    if (!tableBox.hasAttribute("data-server")) buildTable(tableBox, spec);
    var view = card.getAttribute("data-view") || card.getAttribute("data-default-view") ||
               (spec.chart === "table" ? "table" : "chart");
    setView(card, view);
    if (spec.chart === "table") { if (toggle) toggle.hidden = true; return; }

    var hbar = spec.chart === "hbar", round = spec.chart === "pie" || spec.chart === "doughnut",
        line = spec.chart === "line";
    var pal = palette(), muted = css("--an-muted", "#94a3b8"), grid = css("--an-grid", "rgba(148,163,184,.18)");
    var panel = css("--panel", "#fff");
    canvasBox.style.height = hbar ? Math.max(220, spec.labels.length * 30 + 56) + "px" : "";
    var perLabel = spec.colors && spec.series.length === 1;
    var datasets = spec.series.map(function (s, j) {
      var c = spec.colors && !perLabel ? css(ROLE[spec.colors[j]] || "--an-1", pal[j % 8]) : pal[j % 8];
      var bg = round ? spec.labels.map(function (lab, i) { return lab === L.others ? muted : pal[i % 8]; })
             : perLabel ? spec.labels.map(function (lab, i) { return css(ROLE[spec.colors[i]] || "--an-1", pal[0]); })
             : spec.series.length === 1 ? spec.labels.map(function (lab) { return lab === L.others ? muted : c; }) : c;
      return {
        label: s.label, data: s.data, backgroundColor: line ? c + "22" : bg, borderColor: round ? panel : c,
        borderWidth: round ? 2 : (line ? 2.5 : 0), borderRadius: round ? 0 : 6, maxBarThickness: 44,
        fill: line && spec.series.length === 1, tension: 0.3, cubicInterpolationMode: "monotone", pointRadius: line ? 3 : 0, pointHoverRadius: 5,
        spanGaps: false
      };
    });
    var drillable = !!spec.dp;
    var narrow = window.matchMedia("(max-width: 767.98px)").matches;
    var valueAxis = hbar ? "x" : "y", catAxis = hbar ? "y" : "x";
    var scales = {};
    if (!round) {
      scales[valueAxis] = { beginAtZero: true, grid: { color: grid }, border: { display: false },
        ticks: { callback: function (v) { return spec.unit === "%" ? v + "%" : compact(v); } },
        reverse: hbar && RTL, max: spec.unit === "%" ? 100 : undefined,
        position: hbar ? undefined : (RTL ? "right" : "left") };
      scales[catAxis] = { grid: { display: false }, reverse: !hbar && RTL,
        position: hbar ? (RTL ? "right" : "left") : undefined,
        ticks: { autoSkip: hbar || line, maxRotation: hbar || line ? 0 : 45,
          callback: function (v) { return short(this.getLabelForValue(v)); } } };
    }
    Chart.defaults.color = css("--muted", "#667085");
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    charts[key] = new Chart(card.querySelector("canvas"), {
      type: round ? spec.chart : (line ? "line" : "bar"),
      data: { labels: spec.labels, datasets: datasets },
      options: {
        responsive: true, maintainAspectRatio: false,
        animation: anim && MOTION && !document.hidden ? { duration: 900, easing: "easeOutQuart",
          delay: function (c) { return c.type === "data" && c.mode === "default" ? Math.min(c.dataIndex, 20) * 45 + c.datasetIndex * 90 : 0; } } : false,
        indexAxis: hbar ? "y" : "x", locale: NL, cutout: spec.chart === "doughnut" ? "60%" : undefined,
        interaction: { mode: round ? "point" : "nearest", intersect: round || !line },
        onClick: function (e, els) {
          if (!els.length) return;
          var url = drillUrl(spec, els[0].index, els[0].datasetIndex);
          if (url) location.href = url;
        },
        onHover: function (e, els) {
          e.native.target.style.cursor = drillable && els.length && drillUrl(spec, els[0].index, els[0].datasetIndex) ? "pointer" : "default";
        },
        plugins: {
          legend: { display: round || spec.series.length > 1, rtl: RTL, textDirection: RTL ? "rtl" : "ltr",
                    position: round ? (narrow ? "bottom" : (RTL ? "left" : "right")) : "top",
                    labels: { boxWidth: 12, usePointStyle: true, padding: 14,
                              generateLabels: round ? function (ch) {
                                var base = Chart.overrides[ch.config.type].plugins.legend.labels.generateLabels(ch);
                                base.forEach(function (it) { it.text = short(it.text); }); return base;
                              } : undefined } },
          tooltip: { rtl: RTL, textDirection: RTL ? "rtl" : "ltr",
                     callbacks: { label: function (ctx) {
                       var v = ctx.raw, n = spec.n && spec.series.length === 1 ? spec.n[ctx.dataIndex] : null;
                       return (spec.series.length > 1 || round ? ctx.dataset.label + ": " : "") + num(v, spec.unit)
                         + (n != null ? "  ·  " + num(n, "") + " " + (L.n || "") : "");
                     } } }
        },
        scales: scales
      }
    });
  }

  function setView(card, view) {
    card.setAttribute("data-view", view);
    card.querySelector(".an-canvas").hidden = view !== "chart";
    card.querySelector(".an-table").hidden = view !== "table";
    card.querySelectorAll(".an-toggle [data-view]").forEach(function (b) {
      var on = b.getAttribute("data-view") === view;
      b.classList.toggle("on", on); b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function drawCard(card, anim) {
    var spec = (DATA.specs || {})[card.getAttribute("data-spec")];
    if (spec) draw(card, spec, anim);
  }
  function drawAll() {      // theme switch: redraw what is already drawn, at once
    document.querySelectorAll("[data-spec]").forEach(function (card) { if (card._anDrawn) drawCard(card, false); });
  }

  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest(".an-toggle [data-view]");
    if (!b) return;
    var card = b.closest("[data-spec]");
    if (!card._anDrawn) drawCard(card, false);
    setView(card, b.getAttribute("data-view"));
    if (b.getAttribute("data-view") === "table") card.querySelectorAll(".eff .fill").forEach(grow);
    var c = charts[card.getAttribute("data-spec")];
    if (c) c.resize();
  });

  /* ---------- filter bar: bottom sheet on phones, auto-apply on desktop ---------- */
  var bar = document.querySelector("[data-an-filterbar]");
  var sheet = bar && bar.querySelector(".an-sheet"), opener = bar && bar.querySelector("[data-an-sheet-open]");
  var backdrop = bar && bar.querySelector(".an-sheet-backdrop");
  function isPhone() { return window.matchMedia("(max-width: 767.98px)").matches; }
  function openSheet(on) {
    if (!sheet) return;
    sheet.classList.toggle("open", on); backdrop.hidden = !on;
    opener.setAttribute("aria-expanded", on ? "true" : "false");
    document.body.classList.toggle("an-lock", on);
    if (on) { var f = sheet.querySelector("input,select"); if (f) f.focus(); } else opener.focus();
  }
  if (bar) {
    opener.addEventListener("click", function () { openSheet(true); });
    bar.querySelectorAll("[data-an-sheet-close]").forEach(function (b) { b.addEventListener("click", function () { openSheet(false); }); });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && sheet.classList.contains("open")) openSheet(false); });
    bar.querySelectorAll('input[name="period"]').forEach(function (r) {
      r.addEventListener("change", function () {
        bar.querySelectorAll(".an-custom").forEach(function (c) { c.hidden = r.value !== "custom"; });
      });
    });
  }
  var filters = document.querySelector("[data-an-filters]:not([data-an-builder])");
  if (filters) {
    filters.addEventListener("change", function (e) {
      var t = e.target;
      if (!t.hasAttribute || !t.hasAttribute("data-an-auto") || isPhone()) return;
      if (t.name === "period" && t.value === "custom") return;
      filters.requestSubmit ? filters.requestSubmit() : filters.submit();
    });
  }
  // A clean, shareable URL: empty fields are not sent.
  document.querySelectorAll("form.an-filters").forEach(function (f) {
    f.addEventListener("submit", function () {
      f.querySelectorAll("input[name],select[name]").forEach(function (i) { if (i.value === "" && !i.disabled) i.disabled = true; });
      setTimeout(function () { f.querySelectorAll("[disabled]").forEach(function (i) { i.disabled = false; }); }, 0);
    });
  });

  /* ---------- report builder: live result ---------- */
  var bform = document.querySelector("[data-an-builder]");
  if (bform) {
    var errBox = bform.querySelector("[data-an-error]"), timer = null, seq = 0;
    var resultCard = document.querySelector('[data-spec="result"]');
    var qsInput = document.querySelector("[data-an-qs]");
    var aggSel = bform.querySelector("#b-agg");
    function qs(withRid) {
      var p = new URLSearchParams();
      new FormData(bform).forEach(function (v, k) { if (v !== "" && (withRid || k !== "rid")) p.append(k, v); });
      return p;
    }
    function showErr(msg) { errBox.textContent = msg || ""; errBox.hidden = !msg; }
    function syncAgg() {
      var m = bform.querySelector("#b-m").value, cur = aggSel.value, list = (DATA.aggs || {})[m] || [];
      aggSel.textContent = "";
      list.forEach(function (a) {
        var o = document.createElement("option"); o.value = a; o.textContent = (DATA.aggLabels || {})[a] || a;
        if (a === cur) o.selected = true; aggSel.appendChild(o);
      });
    }
    function run() {
      var m = bform.querySelector("#b-m").value;
      var dims = [bform.querySelector("#b-d1").value, bform.querySelector("#b-d2").value];
      if ((DATA.shareOnly || []).indexOf(m) >= 0 && dims.some(function (d) { return (DATA.lineDims || []).indexOf(d) >= 0; })) {
        showErr(DATA.errLine); return;
      }
      var p = qs(false), mine = ++seq;
      resultCard.classList.add("an-busy");
      fetch(bform.getAttribute("data-run") + "?" + p.toString(), { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (res) {
          if (mine !== seq) return;
          resultCard.classList.remove("an-busy");
          if (!res.ok) { showErr(res.j.error || DATA.errRun); return; }
          showErr("");
          res.j.key = "result"; res.j.title = (DATA.specs.result || {}).title;
          DATA.specs.result = res.j;
          resultCard.setAttribute("data-view", res.j.chart === "table" ? "table" : "chart");
          draw(resultCard, res.j);
          var dls = resultCard.querySelectorAll(".an-dl");
          if (dls[0]) dls[0].href = bform.getAttribute("data-xlsx") + "?" + p.toString();
          if (dls[1]) dls[1].href = bform.getAttribute("data-csv") + "?" + p.toString();
          if (qsInput) qsInput.value = p.toString();
          history.replaceState(null, "", location.pathname + "?" + qs(true).toString());
          var act = document.querySelector(".an-active"); if (act) act.hidden = true;
        })
        .catch(function () { if (mine === seq) { resultCard.classList.remove("an-busy"); showErr(DATA.errRun); } });
    }
    bform.addEventListener("change", function (e) {
      if (e.target.id === "b-m") syncAgg();
      if (e.target.name === "period" && e.target.value === "custom") return;
      clearTimeout(timer); timer = setTimeout(run, 120);
    });
    bform.addEventListener("input", function (e) {
      if (e.target.type !== "number") return;
      clearTimeout(timer); timer = setTimeout(run, 400);
    });
    bform.addEventListener("submit", function (e) { e.preventDefault(); openSheet(false); run(); });
    // Save what the form shows NOW, not the last successful live run (which may
    // be pending or refused); the server re-validates it (parse_config).
    document.querySelectorAll("[data-an-save]").forEach(function (sf) {
      sf.addEventListener("submit", function () { var q = sf.querySelector("[data-an-qs]"); if (q) q.value = qs(false).toString(); });
    });
  }

  document.querySelectorAll("[data-an-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) { if (!window.confirm(f.getAttribute("data-an-confirm"))) e.preventDefault(); });
  });

  /* ---------- numbers: formatted the way app.js formats [data-num] ---------- */
  function fmtNum(v, dec) {
    var l = document.documentElement.lang || lang;       // app.js's language, which may differ from DATA.lang
    return Number(v).toLocaleString(l === "ar" ? "ar-u-nu-latn" : l, { minimumFractionDigits: dec, maximumFractionDigits: dec });
  }
  // Every element animates once: an IntersectionObserver batch can list a box twice.
  function once(el, tag) { if (el["_an" + tag]) return false; el["_an" + tag] = 1; return true; }

  // Count-up to the TARGET attribute (never the current text, which app.js may
  // be rewriting); the last frame — or a timer, when a background tab pauses
  // requestAnimationFrame — always writes the final, formatted value.
  function countUp(el) {
    if (!once(el, "cnt")) return;
    var to = parseFloat(el.getAttribute("data-an-count"));
    if (isNaN(to)) return;
    var dec = +el.getAttribute("data-dec") || 0, suf = el.getAttribute("data-suf") || "", done = false, t0 = null, ms = 900;
    function end() { done = true; el.textContent = fmtNum(to, dec) + suf; }
    if (!MOTION || document.hidden || !to) { end(); return; }
    function step(ts) {
      if (done) return;
      if (t0 === null) t0 = ts;
      var p = Math.min(1, (ts - t0) / ms);
      if (p >= 1) { end(); return; }
      el.textContent = fmtNum(to * (1 - Math.pow(1 - p, 4)), dec) + suf;
      requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
    setTimeout(function () { if (!done) end(); }, ms + 400);
  }

  // WAAPI with fill "backwards": the element is in its normal, visible state
  // before and after; only the delay and the run are drawn from the keyframes.
  function play(el, frames, delay, ms) {
    if (!MOTION || document.hidden) return;
    try { el.animate(frames, { duration: ms || 480, delay: delay || 0, easing: EASE, fill: "backwards" }); } catch (e) { /* old engine */ }
  }
  function rise(el, i) {
    if (once(el, "rise")) play(el, [{ opacity: 0, transform: "translateY(14px)" }, { opacity: 1, transform: "none" }], Math.min(i, 8) * 70);
  }
  function grow(el, i) {       // a bar grows from inline-start (width runs that way in RTL too)
    var w = el.style.width;
    if (el.closest(".an-table[hidden]")) return;      // a hidden table: grown when it is shown
    if (w && once(el, "grow")) play(el, [{ width: "0%" }, { width: w }], 160 + Math.min(i, 12) * 60, 800);
  }
  function slideRows(box) {
    var dx = (RTL ? 16 : -16) + "px";
    box.querySelectorAll(".an-dec-row").forEach(function (r, i) {
      if (once(r, "slide")) play(r, [{ opacity: 0, transform: "translateX(" + dx + ")" }, { opacity: 1, transform: "none" }], 120 + Math.min(i, 10) * 70, 420);
    });
  }

  function reveal(el, i) {
    rise(el, i);
    if (el.hasAttribute("data-an-count")) countUp(el);
    el.querySelectorAll("[data-an-count]").forEach(countUp);
    if (el.hasAttribute("data-spec") && !el._anDrawn) drawCard(el, true);
    el.querySelectorAll(".eff .fill, .an-dec-bar > i").forEach(grow);
    if (el.classList.contains("an-dec")) slideRows(el);
  }

  /* ---------- All requests: lazy table with search, status, sort, paging ---------- */
  function loadReqs(box) {
    if (!once(box, "load")) return;
    var holder = box.querySelector("[data-an-req-box]");
    function fail() {
      holder.textContent = "";
      var p = document.createElement("p"); p.className = "an-empty"; p.textContent = L.req_error || "";
      holder.appendChild(p);
    }
    fetch(box.getAttribute("data-src"), { credentials: "same-origin", headers: { "Accept": "text/html" } })
      .then(function (r) { if (!r.ok || r.redirected) throw new Error(r.status); return r.text(); })
      .then(function (html) { holder.innerHTML = html; initReqs(box, holder); })   // our own server-rendered, escaped fragment
      .catch(fail);
  }

  function initReqs(box, holder) {
    var table = holder.querySelector("[data-an-req-table]"), none = box.querySelector("[data-an-req-none]");
    var count = box.querySelector("[data-an-req-count]"), more = box.querySelector("[data-an-more]"),
        all = box.querySelector("[data-an-all]"), qIn = box.querySelector("#an-req-q"), stIn = box.querySelector("#an-req-st");
    if (!table) { none.hidden = false; count.textContent = ""; return; }
    var tbody = table.tBodies[0], rows = Array.prototype.slice.call(tbody.rows), PAGE = 50, limit = PAGE, q = "", st = "";
    rows.forEach(function (r) { r._t = r.textContent.toLowerCase(); });
    function apply() {
      var shown = 0, n = 0;
      rows.forEach(function (r) {
        var ok = (!st || r.getAttribute("data-st") === st) && (!q || r._t.indexOf(q) >= 0);
        if (ok) n++;
        r.hidden = !ok || n > limit;
        if (!r.hidden) shown++;
      });
      count.textContent = (L.req_count || "{shown} / {n}").replace("{shown}", fmtNum(shown, 0)).replace("{n}", fmtNum(n, 0));
      more.hidden = all.hidden = n <= limit;
      none.hidden = n > 0;
    }
    var timer = null;
    qIn.disabled = stIn.disabled = false;
    qIn.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(function () { q = qIn.value.trim().toLowerCase(); limit = PAGE; apply(); }, 120);
    });
    stIn.addEventListener("change", function () { st = stIn.value; limit = PAGE; apply(); });
    function page(btn, next) {
      var old = limit;
      limit = next; apply();
      if (!btn.hidden) return;
      var vis = rows.filter(function (r) { return !r.hidden; }), r = vis[old] || vis[vis.length - 1];
      var a = r && r.querySelector("a");
      if (a) a.focus();                 // the button is gone: focus the first row it revealed
    }
    more.addEventListener("click", function () { page(more, limit + PAGE); });
    all.addEventListener("click", function () { page(all, Infinity); });
    var heads = Array.prototype.slice.call(table.tHead.rows[0].cells);
    heads.forEach(function (th, col) {
      var btn = th.querySelector(".an-sort");
      if (!btn) return;
      btn.addEventListener("click", function () {
        var asc = th.getAttribute("aria-sort") !== "ascending", numeric = th.getAttribute("data-sort") === "num";
        heads.forEach(function (h) { h.removeAttribute("aria-sort"); });
        th.setAttribute("aria-sort", asc ? "ascending" : "descending");
        function key(r) {
          var c = r.cells[col], v = c.getAttribute("data-sv");
          if (v === null) v = numeric ? null : c.textContent.trim().toLowerCase();
          return numeric && v !== null ? parseFloat(v) : v;
        }
        rows.sort(function (a, b) {
          var x = key(a), y = key(b);
          if (x === y) return 0;
          if (x === null) return 1;             // no value (hidden amount): always last
          if (y === null) return -1;
          return (numeric ? x - y : String(x).localeCompare(String(y), NL)) * (asc ? 1 : -1);
        });
        rows.forEach(function (r) { tbody.appendChild(r); });
        apply();
      });
    });
    apply();
    if (MOTION && !document.hidden) {
      rows.slice(0, PAGE).forEach(function (r, i) {
        if (!r.hidden) play(r, [{ opacity: 0 }, { opacity: 1 }], Math.min(i, 30) * 18, 320);
      });
    }
  }

  /* ---------- reveal on first sight (IntersectionObserver; fallback: at once) ---------- */
  var watched = document.querySelectorAll(".content.proc .an-kpi, .an-dec, [data-spec], [data-an-reqs], .an-related, .an-price > .an-card");
  // All requests: folded by default; the table is fetched the first time it is opened.
  document.querySelectorAll("[data-an-reqs]").forEach(function (box) {
    var btn = box.querySelector("[data-an-fold]"), body = box.querySelector("#an-req-body");
    if (!btn || !body) return;
    btn.addEventListener("click", function () {
      var open = btn.getAttribute("aria-expanded") !== "true";
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      body.hidden = !open;
      if (!open) return;
      loadReqs(box);
      if (MOTION) play(body, [{ opacity: 0, transform: "translateY(-6px)" }, { opacity: 1, transform: "none" }], 0, 260);
    });
  });
  if ("IntersectionObserver" in window) {
    var io = new IntersectionObserver(function (entries) {
      var i = 0;
      entries.forEach(function (e) {
        if (!e.isIntersecting) return;
        io.unobserve(e.target);
        reveal(e.target, i++);
      });
    });
    watched.forEach(function (el) { io.observe(el); });
  } else {
    watched.forEach(function (el) { reveal(el, 0); });
  }
  // Theme switch: the palette is read from CSS variables, so redraw.
  new MutationObserver(function (m) {
    var now = document.documentElement.getAttribute("data-theme");
    if (m.some(function (r) { return r.oldValue !== now; })) drawAll();
  }).observe(document.documentElement, { attributes: true, attributeOldValue: true, attributeFilter: ["data-theme"] });
})();
