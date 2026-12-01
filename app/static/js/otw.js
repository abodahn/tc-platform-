/* On the way dashboard (/procurement/on-the-way).
   The page is complete without this file: every number and row is rendered by
   the server, and every row shows its full journey. Here: count-up on the
   numbers, a staggered reveal of the rows, folding each row to its one-line
   summary (toggle with aria-expanded), and a 60-second refresh of the
   counters while the tab is visible. The pipeline dots move in CSS.
   Reduced motion: final values at once, no reveal. */
(function () {
  "use strict";
  var root = document.querySelector("[data-otw]");
  if (!root) return;
  var reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

  function fmt(v, dec, sep) {
    var s = v.toFixed(dec);
    return sep ? Number(s).toLocaleString("en-US", { maximumFractionDigits: dec }) : s;
  }
  function countUp(el, to, dec, sep) {
    if (reduce || !window.requestAnimationFrame) { el.textContent = fmt(to, dec, sep); return; }
    var t0 = null, ms = 700;
    function step(ts) {
      if (t0 === null) t0 = ts;
      var p = Math.min(1, (ts - t0) / ms);
      p = 1 - Math.pow(1 - p, 3);                       // ease-out
      el.textContent = fmt(to * p, dec, sep);
      if (p < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  root.querySelectorAll("[data-otw-count]").forEach(function (el) {
    countUp(el, parseInt(el.textContent, 10) || 0, 0);
  });
  root.querySelectorAll("[data-otw-num]").forEach(function (el) {
    countUp(el, parseFloat(el.getAttribute("data-otw-num")) || 0, +el.getAttribute("data-dec") || 0,
            el.hasAttribute("data-sep"));
  });

  // Fold every row to its summary; the toggle opens the full journey.
  var rtlDoc = document.documentElement.dir === "rtl";
  function showCurrent(w) {   // a narrow journey scrolls: bring the step it is at into view
    var cur = w.querySelector(".otw-st.is-current");
    if (!cur || w.scrollWidth <= w.clientWidth) return;
    var wr = w.getBoundingClientRect(), cr = cur.getBoundingClientRect();
    var d = rtlDoc ? cr.left - wr.left : cr.right - wr.right;   // RTL scrollLeft runs 0..-max
    if (rtlDoc ? d < 0 : d > 0) w.scrollLeft += d;
  }
  root.querySelectorAll(".otw-tog").forEach(function (b) {
    var panel = document.getElementById(b.getAttribute("aria-controls"));
    if (!panel) return;
    panel.hidden = true;
    b.setAttribute("aria-expanded", "false");
    b.hidden = false;
    b.addEventListener("click", function () {
      var open = b.getAttribute("aria-expanded") !== "true";
      b.setAttribute("aria-expanded", String(open));
      panel.hidden = !open;
      if (open) { var w = panel.querySelector(".otw-tlw"); if (w) showCurrent(w); }
    });
  });

  // Mini journey dots: the tooltip is the step and its date in the page's
  // current language (the visually hidden labels), read when pointed at.
  root.addEventListener("mouseover", function (e) {
    var li = e.target.closest && e.target.closest(".otw-mini li");
    if (li) li.title = li.textContent.replace(/\s+/g, " ").trim();
  });

  // Staggered reveal: the rows are visible by default; only a browser that
  // runs this hides them for a moment and fades them in.
  if (!reduce && "IntersectionObserver" in window) {
    var cards = root.querySelectorAll("[data-otw-card]");
    cards.forEach(function (c, i) { c.style.setProperty("--d", Math.min(i, 10) * 40 + "ms"); });
    root.classList.add("otw-anim");
    void root.offsetWidth;                              // commit the hidden state first
    requestAnimationFrame(function () { root.classList.add("otw-in"); });
  }

  // Trends: the charts are server-drawn. Here only a draw-in once they scroll
  // into view (rides on otw-anim, so never under reduced motion) and a tooltip
  // whose text the server already wrote in the page language (data-tip).
  var trends = root.querySelector(".otw-trends");
  if (trends && root.classList.contains("otw-anim")) {
    var io = new IntersectionObserver(function (es) {
      if (es.some(function (e) { return e.isIntersecting; })) { trends.classList.add("is-in"); io.disconnect(); }
    }, { threshold: 0.15 });
    io.observe(trends);
  }
  var tip = document.createElement("div");
  tip.className = "otw-tip";
  tip.hidden = true;
  tip.setAttribute("aria-hidden", "true");     // the same numbers are in each chart's table
  document.body.appendChild(tip);
  function show(e) {
    var el = e.target.closest && e.target.closest("[data-tip]");
    if (!el || !root.contains(el)) { tip.hidden = true; return; }
    tip.textContent = el.getAttribute("data-tip");
    tip.dir = document.documentElement.dir || "ltr";
    tip.hidden = false;
    var r = el.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight;
    var x = Math.max(8, Math.min(innerWidth - w - 8, r.left + r.width / 2 - w / 2));
    var y = r.top - h - 8;
    tip.style.left = x + "px";
    tip.style.top = (y < 8 ? r.bottom + 8 : y) + "px";
  }
  // A mouse shows the tip on hover; a tap shows it until the next tap elsewhere
  // or a scroll (a touch fires pointerout/leave right after the tap).
  root.addEventListener("pointerover", function (e) { if (e.pointerType !== "touch") show(e); });
  root.addEventListener("pointerleave", function (e) { if (e.pointerType !== "touch") tip.hidden = true; });
  document.addEventListener("click", show);
  addEventListener("scroll", function () { tip.hidden = true; }, { passive: true });

  // Refresh the counters every minute while the tab is visible (the charts are
  // history by the day and are not redrawn; a reload brings them up to date).
  var url = root.getAttribute("data-json"), last = Date.now(), EVERY = 60000;
  function refresh() {
    last = Date.now();
    fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) {
        if (!j || !j.counts) return;
        root.querySelectorAll("[data-otw-count]").forEach(function (el) {
          var k = el.getAttribute("data-otw-count"), n = j.counts[k];
          if (typeof n !== "number") return;
          if (String(n) !== el.textContent) countUp(el, n, 0);
          var kpi = el.closest(".otw-kpi");
          if (kpi && k === "late") {
            kpi.classList.toggle("is-crit", n > 0);
            var note = kpi.querySelector("[data-otw-late-note]");
            if (note) {
              note.children[0].hidden = !(n > 0);
              note.children[1].hidden = n > 0;
            }
          }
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
