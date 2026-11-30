/* On the way dashboard (/procurement/on-the-way).
   The page is complete without this file: every number and row is rendered by
   the server. Here: count-up on the counters, a staggered reveal of the order
   cards, the two charts, and a 60-second refresh of the counters while the tab
   is visible. Reduced motion: final values at once, no reveal. */
(function () {
  "use strict";
  var root = document.querySelector("[data-otw]");
  if (!root) return;
  var reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

  function countUp(el, to, dec) {
    if (reduce || !window.requestAnimationFrame) { el.textContent = to.toFixed(dec); return; }
    var from = 0, t0 = null, ms = 700;
    function step(ts) {
      if (t0 === null) t0 = ts;
      var p = Math.min(1, (ts - t0) / ms);
      p = 1 - Math.pow(1 - p, 3);                       // ease-out
      el.textContent = (from + (to - from) * p).toFixed(dec);
      if (p < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  root.querySelectorAll("[data-otw-count]").forEach(function (el) {
    countUp(el, parseInt(el.textContent, 10) || 0, 0);
  });
  root.querySelectorAll("[data-otw-num]").forEach(function (el) {
    countUp(el, parseFloat(el.getAttribute("data-otw-num")) || 0, +el.getAttribute("data-dec") || 0);
  });

  // A phone shows only part of each journey: bring the step the order is at into view.
  var rtlDoc = document.documentElement.dir === "rtl";
  root.querySelectorAll(".otw-tlw").forEach(function (w) {
    var cur = w.querySelector(".otw-st.is-current");
    if (!cur || w.scrollWidth <= w.clientWidth) return;
    var wr = w.getBoundingClientRect(), cr = cur.getBoundingClientRect();
    var d = rtlDoc ? cr.left - wr.left : cr.right - wr.right;   // RTL scrollLeft runs 0..-max
    if (rtlDoc ? d < 0 : d > 0) w.scrollLeft += d;
  });

  // Staggered reveal: the cards are visible by default; only a browser that
  // runs this hides them for a moment and fades them in.
  if (!reduce && "IntersectionObserver" in window) {
    var cards = root.querySelectorAll("[data-otw-card]");
    cards.forEach(function (c, i) { c.style.setProperty("--d", Math.min(i, 8) * 45 + "ms"); });
    root.classList.add("otw-anim");
    void root.offsetWidth;                              // commit the hidden state first
    requestAnimationFrame(function () { root.classList.add("otw-in"); });
  }

  // Charts (vendored Chart.js, offline). Colours from the theme tokens.
  var data = {};
  try { data = JSON.parse(document.getElementById("otw-data").textContent); } catch (e) {}
  var L = data.L || ["On the way", "Ordered, not shipped yet", "Partly received", "Late"];
  var charts = [];
  if (window.Chart && data.stages) {
    var rtl = document.documentElement.dir === "rtl";
    var lang = (data.lang || document.documentElement.lang || "en").slice(0, 2);
    var loc = { ar: "ar-EG-u-nu-latn", tr: "tr-TR" }[lang] || "en-GB";
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    var base = function () {
      return { responsive: true, maintainAspectRatio: false,
               animation: reduce ? false : { duration: 500 },
               plugins: { legend: { display: false }, tooltip: { rtl: rtl } },
               scales: { x: { reverse: rtl, grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true } },
                         y: { position: rtl ? "right" : "left", beginAtZero: true,
                              ticks: { precision: 0 }, grid: {} } } };
    };
    var stage = document.getElementById("otwStage");
    // Horizontal: three long stage names (Arabic too) never fit under vertical bars.
    var so = base();
    so.indexAxis = "y";
    so.scales = { x: { reverse: rtl, beginAtZero: true, ticks: { precision: 0 }, grid: {} },
                  y: { position: rtl ? "right" : "left", grid: { display: false }, ticks: { autoSkip: false } } };
    if (stage) charts.push(new Chart(stage, { type: "bar", options: so, data: {
      labels: L.slice(0, 3),
      datasets: [{ data: data.stages, borderRadius: 4, maxBarThickness: 44 }] } }));
    var arr = document.getElementById("otwArr");
    if (arr) {
      var labels = [L[3]].concat(data.days.map(function (d) {
        try { return new Intl.DateTimeFormat(loc, { day: "numeric", month: "short", timeZone: "UTC" })
                .format(new Date(d + "T12:00:00Z")); } catch (e) { return d.slice(5); }
      }));
      charts.push(new Chart(arr, { type: "bar", options: base(), data: {
        labels: labels, datasets: [{ data: data.arrivals, borderRadius: 4, maxBarThickness: 28 }] } }));
    }
    var paint = function () {
      var cs = getComputedStyle(document.documentElement);
      var css = function (k, f) { return (cs.getPropertyValue(k) || "").trim() || f; };
      var ink = css("--muted", "#667085"), info = css("--info", "#1d4ed8"), crit = css("--crit", "#be123c");
      charts.forEach(function (c, i) {
        var n = c.data.labels.length;
        c.data.datasets[0].backgroundColor = i === 1
          ? Array.apply(null, Array(n)).map(function (_, j) { return j === 0 ? crit : info; })
          : info;
        c.options.scales.x.ticks.color = c.options.scales.y.ticks.color = ink;
        c.options.scales[c.options.indexAxis === "y" ? "x" : "y"].grid.color = css("--line-2", "#e6e8ec");
        c.update("none");
      });
    };
    paint();
    new MutationObserver(paint).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  }

  // Refresh the counters every minute while the tab is visible.
  var url = root.getAttribute("data-json"), last = Date.now(), EVERY = 60000;
  function refresh() {
    last = Date.now();
    fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) {
        if (!j || !j.counts) return;
        root.querySelectorAll("[data-otw-count]").forEach(function (el) {
          var k = el.getAttribute("data-otw-count"), n = j.counts[k];
          if (typeof n === "number" && String(n) !== el.textContent) countUp(el, n, 0);
          var tile = el.closest(".otw-tile");
          if (tile && k === "late") tile.classList.toggle("is-crit", n > 0);
        });
      })
      .catch(function () {});
  }
  setInterval(function () {
    if (document.visibilityState === "visible" && Date.now() - last >= EVERY) refresh();
  }, 5000);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && Date.now() - last >= EVERY) refresh();
  });
})();
