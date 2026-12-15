/* Garments IO — shared motion layer. Loaded (defer) on every gio.* page by base.html
   and by the floor TV shell. It never changes a number, a request or a page's logic:
   it watches what the page's own scripts already do (text, class and style changes)
   and animates on top. Reduced motion: no tweens, no ripples, no shakes. */
(function () {
  "use strict";
  var doc = document, html = doc.documentElement;
  var mq = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  function still() { return !!(mq && mq.matches); }
  function $$(sel, root) { return [].slice.call((root || doc).querySelectorAll(sel)); }
  function restart(el, cls, ms) {   // re-trigger a CSS animation class
    if (!el) return;
    el.classList.remove(cls); void el.offsetWidth; el.classList.add(cls);
    clearTimeout(el["__gmoT" + cls]);
    el["__gmoT" + cls] = setTimeout(function () { el.classList.remove(cls); }, ms || 900);
  }

  /* background tab: the CSS pauses every loop under .gmo-hidden */
  function vis() { html.classList.toggle("gmo-hidden", !!doc.hidden); }
  doc.addEventListener("visibilitychange", vis); vis();

  /* ------------------------------------------------------------ numbers count up */
  var AR = "٠١٢٣٤٥٦٧٨٩";
  // a pure figure: optional sign, digits (Latin or Arabic-Indic) with grouping/decimals,
  // then %, x or a short unit after a space ("34 min"). Dates, codes, "3 / 5" never match.
  var RX = /^(\s*[+\-−]?)([0-9٠-٩][0-9٠-٩,٬]*(?:[.٫][0-9٠-٩]+)?)(\s*(?:[%٪×]|\s[^\d\s٠-٩]{1,6})?\s*)$/;
  function parse(s) {
    var m = RX.exec(s || "");
    if (!m) return null;
    var raw = m[2], ar = /[٠-٩]/.test(raw);
    var n = raw.replace(/[٠-٩]/g, function (d) { return AR.indexOf(d); });
    var g = (n.match(/[,٬]/) || [""])[0], d = (n.match(/[.٫]/) || ["."])[0];
    n = n.replace(/[,٬]/g, "").replace("٫", ".");
    var v = parseFloat(n);
    if (!isFinite(v)) return null;
    return { pre: m[1], suf: m[3], v: v, dec: (n.split(".")[1] || "").length, g: g, d: d, ar: ar };
  }
  function fmt(p, x) {
    var parts = Math.abs(x).toFixed(p.dec).split(".");
    if (p.g) parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, p.g);
    var s = parts[0] + (parts[1] ? p.d + parts[1] : "");
    if (p.ar) s = s.replace(/\d/g, function (c) { return AR[+c]; });
    return p.pre + s + p.suf;
  }
  function nums(el) {
    var out = [], w = doc.createTreeWalker(el, NodeFilter.SHOW_TEXT, null), n, p;
    while ((n = w.nextNode())) { p = parse(n.nodeValue); if (p) out.push({ node: n, p: p, fin: n.nodeValue }); }
    return out;
  }
  function easeExpo(t) { return t >= 1 ? 1 : 1 - Math.pow(2, -10 * t); }
  /* aria-busy on the enclosing live region while any tween in it runs, so screen
     readers announce the final figure, not the in-between frames (counted per region;
     the region is kept on el because the TV detaches nodes mid-tween) */
  function busy(el, on) {
    var r = on ? (el.__gmoLr = el.closest("[aria-live]")) : el.__gmoLr;
    if (!r) return;
    r.__gmoN = Math.max(0, (r.__gmoN || 0) + (on ? 1 : -1));
    if (r.__gmoN) r.setAttribute("aria-busy", "true"); else r.removeAttribute("aria-busy");
  }
  function stop(el) { if (el.__gmoRaf) { cancelAnimationFrame(el.__gmoRaf); el.__gmoRaf = 0; busy(el, false); } }
  function tween(el, items, froms, dur, delay) {
    stop(el);
    busy(el, true);
    var t0 = null;
    function put(it, s) { it.node.__gmo = s; if (it.node.nodeValue !== s) it.node.nodeValue = s; }
    function step(ts) {
      if (t0 === null) t0 = ts + (delay || 0);
      var k = Math.max(0, Math.min(1, (ts - t0) / dur)), e = easeExpo(k);
      items.forEach(function (it, i) { put(it, k >= 1 ? it.fin : fmt(it.p, froms[i] + (it.p.v - froms[i]) * e)); });
      if (k < 1) el.__gmoRaf = requestAnimationFrame(step); else { el.__gmoRaf = 0; busy(el, false); }
    }
    el.__gmoRaf = requestAnimationFrame(step);
  }
  function countUp(el, delay) {
    var items = nums(el);
    if (items.length && !still()) tween(el, items, items.map(function () { return 0; }), 1000, delay);
  }
  /* live refreshers set textContent on these elements: tween old -> new, ignore our own writes */
  function watch(el) {
    el.__gmoTo = nums(el).map(function (it) { return it.p.v; });
    new MutationObserver(function () {
      var items = nums(el);
      if (items.length && items.every(function (it) { return it.node.__gmo === it.node.nodeValue; })) return;
      stop(el);
      var prev = el.__gmoTo || [];
      el.__gmoTo = items.map(function (it) { return it.p.v; });
      var froms = items.map(function (it, i) { return prev[i] != null ? prev[i] : 0; });
      if (!items.some(function (it, i) { return froms[i] !== it.p.v; })) return;
      if (still()) return;
      tween(el, items, froms, 700, 0);
      restart(el.closest(".gio-kpi"), "gmo-tick", 950);
    }).observe(el, { childList: true, characterData: true, subtree: true });
  }
  // .gb-wip b is left out: a content-sized pill in a flex row, growing digits would shove
  // the operations after it sideways (refreshes still slide old -> new through carry())
  var NUM_SEL = ".gio-kpi .v, .gio-kpi [data-k], .gp-score, .gb-op .v";
  function initNumbers() {
    // a reload (gmo-done set at once) or late JS: the real figures are already on screen,
    // so do not drop them to 0 and count up again (downtime board reloads every 60 s)
    var fresh = !html.classList.contains("gmo-done"), fold = window.innerHeight || 0;
    var els = $$(NUM_SEL).filter(function (el) {   // outermost only: never tween one node twice
      var up = el.parentElement && el.parentElement.closest(NUM_SEL);
      return !up;
    });
    els.forEach(function (el) {
      var card = el.closest(".gio-kpis > *"), i = 0;
      if (card) i = Math.min(11, [].indexOf.call(card.parentNode.children, card));
      // below the fold (long scorecards): nobody sees it, so no rAF loop for it
      if (fresh && el.getBoundingClientRect().top < fold) countUp(el, card ? 120 + i * 45 : 200);
      watch(el);
    });
  }

  /* containers whose script swaps innerHTML (balance live, floor TV): carry numbers across */
  function collect(nodes, sel) {
    var out = [];
    nodes.forEach(function (n) {
      if (n.nodeType !== 1) return;
      if (n.matches(sel)) out.push(n);
      out.push.apply(out, $$(sel, n));
    });
    return out;
  }
  function firstNum(el) { var x = nums(el); return x.length ? x[0].p.v : null; }
  function carry(olds, box, sel, fromZero) {
    if (still()) return;
    var news = collect([].slice.call(box.children).filter(function (n) { return !n.classList.contains("gmo-tv-old"); }), sel);
    var same = olds.length === news.length;
    news.forEach(function (el, i) {
      var items = nums(el);
      if (!items.length) return;
      if (same && olds[i] != null) {
        if (olds[i] !== items[0].p.v) tween(el, items.slice(0, 1), [olds[i]], 700, 0);
      } else if (fromZero) {
        tween(el, items, items.map(function () { return 0; }), 900, 150);
      }
    });
  }
  function swapWatch(box, sel, onSwap) {
    new MutationObserver(function (recs) {
      var gone = [], added = false;
      recs.forEach(function (r) {
        [].forEach.call(r.removedNodes, function (n) { if (!(n.classList && n.classList.contains("gmo-tv-old"))) gone.push(n); });
        [].forEach.call(r.addedNodes, function (n) { if (!(n.classList && n.classList.contains("gmo-tv-old"))) added = true; });
      });
      if (added) onSwap(gone, collect(gone, sel).map(firstNum));
    }).observe(box, { childList: true });
  }

  /* ------------------------------------------------------------- page surfaces */
  function initSurfaces() {
    var head = doc.querySelector(".content > .gio-head");
    if (head && !head.querySelector(".gmo-mesh")) {
      var mesh = doc.createElement("span");
      mesh.className = "gmo-mesh"; mesh.setAttribute("aria-hidden", "true");
      mesh.appendChild(doc.createElement("i"));
      head.insertBefore(mesh, head.firstChild);
    }
    var h1 = head && head.querySelector("h1");
    if (h1 && doc.querySelector("#gioKpis, #gbLive, [data-gio-live]") && !h1.querySelector(".gmo-live")) {
      var dot = doc.createElement("span");
      dot.className = "gmo-live"; dot.setAttribute("aria-hidden", "true");
      h1.appendChild(dot);
      // the h1 carries data-i18n: app.js rewrites its textContent on boot and on every
      // language switch, which drops the dot; put it back each time
      new MutationObserver(function () { if (!dot.parentNode) h1.appendChild(dot); }).observe(h1, { childList: true });
    }
    if (!still()) $$(".gq-spark polyline").forEach(function (p) { p.setAttribute("pathLength", "1"); p.classList.add("gmo-draw"); });
    // progress bars a script resizes (packing station): FLIP the width change with a transform
    $$(".gio-bar > i").forEach(function (bar) {
      new MutationObserver(function (recs) {
        if (still() || !bar.animate) return;
        var was = parseFloat(((recs[0].oldValue || "").match(/width:\s*([\d.]+)%/) || [])[1]);
        var now = parseFloat(bar.style.width);
        if (!(was >= 0) || !(now > 0) || was === now) return;
        bar.animate([{ transform: "scaleX(" + (was / now) + ")" }, { transform: "none" }],
                    { duration: 450, easing: "cubic-bezier(.22,1,.36,1)" });
      }).observe(bar, { attributes: true, attributeFilter: ["style"], attributeOldValue: true });
    });
    var live = doc.getElementById("gbLive");
    if (live) swapWatch(live, ".gb-op .v, .gb-wip b", function (gone, olds) { carry(olds, live, ".gb-op .v, .gb-wip b", false); });
  }

  /* ------------------------------------------- scan / pack / quality tap feedback */
  var lastTap = null, lastRes = null, lastFb = null;
  doc.addEventListener("pointerdown", function (e) { lastTap = { x: e.clientX, y: e.clientY, t: Date.now() }; }, true);
  doc.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-result]");
    if (b) lastRes = { r: b.getAttribute("data-result"), t: Date.now() };
  }, true);
  var TONE = { ok: "var(--ok)", warn: "var(--warn)", crit: "var(--crit)" };
  function fx(cls, tone, x, y) {
    var n = doc.createElement("div");
    n.className = cls; n.setAttribute("aria-hidden", "true");
    n.style.setProperty("--gmo-c", TONE[tone]);
    if (x != null) { n.style.left = x + "px"; n.style.top = y + "px"; }
    doc.body.appendChild(n);
    var done = function () { if (n.parentNode) n.parentNode.removeChild(n); };
    n.addEventListener("animationend", done);
    setTimeout(done, 1200);
  }
  function feedback(msg, tone, error) {
    fx("gmo-fx-edge", tone);
    if (still()) return;
    var now = Date.now(), r = msg.getBoundingClientRect();
    if (lastTap && now - lastTap.t < 2500) fx("gmo-fx-ripple", tone, lastTap.x, lastTap.y);
    else fx("gmo-fx-ripple", tone, r.left + r.width / 2, r.top + r.height / 2);
    if (msg.animate) msg.animate([{ opacity: .35, transform: "scale(.96)" }, { opacity: 1, transform: "none" }],
                                 { duration: 320, easing: "cubic-bezier(.22,1,.36,1)" });
    if (error) restart(msg.closest(".panel") || msg.parentNode, "gmo-shake", 450);
  }
  function watchMsg(msg) {
    // one callback per say() (text + class land in the same task); the pop runs through
    // the Web Animations API so it never touches the class list this observer watches
    new MutationObserver(function () {
      var m = /\bgs-(ok|warn|crit)\b/.exec(msg.className), text = (msg.textContent || "").trim();
      if (!m || !text) return;
      var tone = m[1], now = Date.now(), saved = false, res = lastRes;
      lastRes = null;
      // capture: "Saved" is green text for every result -> tint by the result button tapped
      if (tone === "ok" && res && now - res.t < 15000) {
        tone = { good: "ok", rework: "warn", reject: "crit" }[res.r] || "ok"; saved = true;
      }
      // a saved scrap is red but not an error (feedback(true) just fired): no shake
      if (lastFb && lastFb.ok && now - lastFb.t < 400) saved = true;
      feedback(msg, tone, tone === "crit" && !saved);
    }).observe(msg, { attributes: true, attributeFilter: ["class"], childList: true, characterData: true, subtree: true });
  }
  function initStations() {
    var GS = window.GioScan;
    if (GS && typeof GS.feedback === "function" && !GS.feedback.__gmo) {
      var orig = GS.feedback;
      GS.feedback = function (ok) { lastFb = { ok: ok !== false, t: Date.now() }; return orig.apply(this, arguments); };
      GS.feedback.__gmo = true;
    }
    $$(".gs-msg[data-gs-msg], .gq-status").forEach(watchMsg);
  }

  /* ---------------------------------------------------------------- floor TV */
  function initTv() {
    var main = doc.getElementById("tvMain");
    if (!main) return;
    var SEL = ".tv-big .v, .tv-counts .v, .tv-row b, .tv-list .m, .tv-strip b";
    var screen = doc.getElementById("tvScreen"), lastScreen = null, enterT = 0;
    swapWatch(main, SEL, function (gone, olds) {
      var name = screen ? screen.textContent : "", changed = name !== lastScreen;
      lastScreen = name;
      if (!changed) { carry(olds, main, SEL, false); return; }
      if (still()) return;
      // crossfade: the old screen's nodes fade out on top while the new one slides in
      var real = gone.filter(function (n) { return n.nodeType === 1; });
      if (real.length) {
        var old = doc.createElement("div");
        old.className = "gmo-tv-old"; old.setAttribute("aria-hidden", "true");
        real.forEach(function (n) { old.appendChild(n); });
        main.appendChild(old);
        setTimeout(function () { if (old.parentNode) old.parentNode.removeChild(old); }, 800);
      }
      main.classList.add("tv-enter");
      clearTimeout(enterT);
      enterT = setTimeout(function () { main.classList.remove("tv-enter"); }, 1600);
      carry([], main, SEL, true);
    });
    // clock: a seconds ring beside it, and a soft roll when the minute turns
    var clock = doc.getElementById("tvClock");
    if (!clock) return;
    var ring = doc.createElementNS("http://www.w3.org/2000/svg", "svg");
    ring.setAttribute("class", "gmo-sec"); ring.setAttribute("viewBox", "0 0 20 20"); ring.setAttribute("aria-hidden", "true");
    ring.innerHTML = '<circle cx="10" cy="10" r="8" pathLength="60"></circle><circle class="hand" cx="10" cy="10" r="8" pathLength="60"></circle>';
    clock.parentNode.insertBefore(ring, clock.nextSibling);
    var hand = ring.querySelector(".hand");
    function sync() {
      var d = new Date();
      hand.style.animation = "none"; void ring.getBoundingClientRect();
      hand.style.animation = "";
      hand.style.animationDelay = -(d.getSeconds() + d.getMilliseconds() / 1000) + "s";
    }
    sync();
    var shown = clock.textContent;
    new MutationObserver(function () {
      if (clock.textContent === shown) return;
      shown = clock.textContent;
      sync();
      if (!still()) restart(clock, "tv-tick", 600);
    }).observe(clock, { childList: true, characterData: true, subtree: true });
  }

  function init() {
    try { initSurfaces(); } catch (e) { /* motion is a courtesy */ }
    try { initNumbers(); } catch (e) {}
    try { initStations(); } catch (e) {}
    try { initTv(); } catch (e) {}
  }
  if (doc.readyState === "loading") doc.addEventListener("DOMContentLoaded", init); else init();
})();
