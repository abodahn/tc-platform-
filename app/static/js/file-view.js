/* In-app file viewer (templates/file_view.html): sheet tabs, image zoom and the
   PDF renderer. PDFs are drawn page by page with pdf.js onto canvases because
   iPhone Safari and Android Chrome show nothing useful for a PDF in an iframe.
   pdf.js comes from cdnjs at an exact version; offline (LAN without internet) the
   page falls back to an iframe of the same file plus the Download button.
   shortcut: no SRI hash and not vendored (no offline copy to hash); vendor pdf.js into
   app/static when it is next upgraded. */
(function () {
  "use strict";
  var PDFJS = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/";

  /* ---- spreadsheet tabs (WAI-ARIA tabs pattern) ---- */
  var tabs = Array.prototype.slice.call(document.querySelectorAll(".fv-tab"));
  function pick(tab, focus) {
    tabs.forEach(function (t) {
      var on = t === tab;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      var panel = document.getElementById(t.getAttribute("aria-controls"));
      if (panel) panel.hidden = !on;
    });
    if (focus) tab.focus();
  }
  tabs.forEach(function (t, i) {
    t.addEventListener("click", function () { pick(t); });
    t.addEventListener("keydown", function (e) {
      var rtl = document.documentElement.dir === "rtl";
      var step = { ArrowRight: rtl ? -1 : 1, ArrowLeft: rtl ? 1 : -1 }[e.key];
      if (e.key === "Home") step = -i;
      if (e.key === "End") step = tabs.length - 1 - i;
      if (step === undefined) return;
      e.preventDefault();
      pick(tabs[(i + step + tabs.length) % tabs.length], true);
    });
  });

  /* ---- image: tap toggles fit-to-screen / actual size ---- */
  var imgBtn = document.querySelector(".fv-img-btn");
  if (imgBtn) imgBtn.addEventListener("click", function () {
    imgBtn.parentNode.classList.toggle("zoomed");
  });

  /* ---- Print: the PDF's own pages at full resolution. Desktop prints it from a
     hidden same-origin frame; phones can't print a PDF from a frame (blank page on
     iOS), so they get the file in a new tab, whose own viewer has Print / Share. ---- */
  var printBtn = document.getElementById("fvPrint");
  if (printBtn) printBtn.addEventListener("click", function () {
    var url = printBtn.getAttribute("data-src");
    if (window.matchMedia("(pointer: coarse)").matches) { window.open(url, "_blank", "noopener"); return; }
    var old = document.getElementById("fvPrintFrame");
    if (old) old.remove();
    var f = document.createElement("iframe");
    f.id = "fvPrintFrame";
    f.setAttribute("aria-hidden", "true");
    f.tabIndex = -1;
    f.style.cssText = "position:fixed;width:0;height:0;border:0;inset-inline-end:0;bottom:0";
    f.onload = function () {
      try { f.contentWindow.focus(); f.contentWindow.print(); }
      catch (e) { window.open(url, "_blank", "noopener"); }
    };
    f.src = url;
    document.body.appendChild(f);
  });

  /* ---- PDF ---- */
  var box = document.getElementById("fvPdf");
  if (!box) return;
  var src = box.getAttribute("data-src");
  var status = box.querySelector(".fv-status");
  var pagesEl = box.querySelector(".fv-pages");
  var done = false;

  function fallback() {
    if (done) return;
    done = true;
    status.hidden = true;
    pagesEl.innerHTML = "";
    var fb = box.querySelector(".fv-fallback");
    var frame = fb.querySelector("iframe");
    frame.src = frame.getAttribute("data-src");
    fb.hidden = false;
  }

  function loadScript(url) {
    return new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = url;
      s.crossOrigin = "anonymous";
      s.referrerPolicy = "no-referrer";
      s.onload = resolve;
      s.onerror = reject;
      document.head.appendChild(s);
      setTimeout(reject, 30000);   // a blocked CDN can hang instead of failing; phones on slow links need time
    });
  }

  function start(lib) {
    lib.GlobalWorkerOptions.workerSrc = PDFJS + "pdf.worker.min.js";
    return lib.getDocument({
      url: src, withCredentials: true,
      // SECURITY: keep isEvalSupported false. pdf.js < 4.2.67 runs a crafted font as
      // script on our origin otherwise (CVE-2024-4367); uploads come from any user.
      isEvalSupported: false,
      // one plain fetch: every chunk request would re-run the route (DB read / PDF build)
      disableRange: true, disableStream: true, disableAutoFetch: true
    }).promise.then(function (doc) {
      return doc.getPage(1).then(function (first) {
        var vp1 = first.getViewport({ scale: 1 });
        if (done) return;
        done = true;
        status.hidden = true;
        var count = document.querySelector(".fv-count");
        if (count) { count.querySelector("b").textContent = doc.numPages; count.hidden = false; }
        // shortcut: lower pixel density on long files to stay inside iOS canvas memory; page-unloading would allow more.
        var pageWord = (document.getElementById("fvPageLbl") || {}).textContent || "Page";
        var dpr = Math.min(window.devicePixelRatio || 1, doc.numPages > 30 ? 1.25 : 2);
        var slots = [];
        for (var n = 1; n <= doc.numPages; n++) {
          var slot = document.createElement("div");
          slot.className = "fv-page";
          slot.style.aspectRatio = vp1.width + " / " + vp1.height;
          slot.setAttribute("data-page", n);
          var no = document.createElement("span");
          no.className = "fv-page-no";
          no.textContent = n + " / " + doc.numPages;
          slot.appendChild(no);
          pagesEl.appendChild(slot);
          slots.push(slot);
        }
        zoomer(pagesEl, slots, function () { return io; }, draw);
        function draw(slot) {
          if (slot.getAttribute("data-drawn")) return;
          slot.setAttribute("data-drawn", "1");
          // A zoom redraws a page that is already showing: render the sharper copy
          // off-screen and swap it in, so the page never flashes blank. A newer
          // draw (another zoom step) cancels this one.
          var gen = slot._gen = (slot._gen || 0) + 1, canvas = null;
          if (slot._task) { try { slot._task.cancel(); } catch (e) { /* already done */ } }
          doc.getPage(+slot.getAttribute("data-page")).then(function (page) {
            if (gen !== slot._gen) return;
            var base = page.getViewport({ scale: 1 });
            // iOS refuses a canvas over ~16.7M pixels and runs out of canvas memory
            // well before that across pages: past ~6M pixels a zoomed page is drawn
            // at that size and stretched (slightly soft at the highest zoom).
            var cap = Math.min(4096 / base.width, 4096 / base.height, Math.sqrt(6e6 / (base.width * base.height)));
            var vp = page.getViewport({ scale: Math.min((slot.clientWidth / base.width) * dpr, cap) });
            canvas = document.createElement("canvas");
            canvas.width = Math.floor(vp.width);
            canvas.height = Math.floor(vp.height);
            canvas.setAttribute("role", "img");
            canvas.setAttribute("aria-label", pageWord + " " + slot.getAttribute("data-page") + " / " + doc.numPages);
            slot.style.aspectRatio = base.width + " / " + base.height;
            var task = slot._task = page.render({ canvasContext: canvas.getContext("2d"), viewport: vp });
            return task.promise.then(function () {
              if (gen !== slot._gen) { free(canvas); return; }
              slot._task = null;
              var old = slot.querySelector("canvas");
              if (old) { slot.replaceChild(canvas, old); free(old); }
              else slot.insertBefore(canvas, slot.firstChild);
            });
          }).catch(function () {
            free(canvas);
            if (gen !== slot._gen) return;   // cancelled by a newer zoom: not a failure
            // e.g. iOS out of canvas memory: try again a little later (memory is
            // given back in between) while the page is in view, 3 tries; any
            // later zoom tries again too. A copy already showing stays.
            slot._task = null;
            slot.removeAttribute("data-drawn");
            var tries = +(slot.getAttribute("data-tries") || 0) + 1;
            slot.setAttribute("data-tries", tries);
            if (io && tries < 3) setTimeout(function () { io.observe(slot); }, 1000 * tries);
          });
        }
        // A dropped canvas keeps its bitmap until it is collected — iOS counts it
        // against the page's canvas memory. Zero it to hand the memory back now.
        function free(c) { if (c) c.width = c.height = 0; }
        var io = null;
        if ("IntersectionObserver" in window) {
          io = new IntersectionObserver(function (entries) {
            entries.forEach(function (e) { if (e.isIntersecting) { io.unobserve(e.target); draw(e.target); } });
          }, { rootMargin: "800px 0px" });
          slots.forEach(function (s) { io.observe(s); });
          // Zoomed in, every page is a big canvas: free the ones far off screen
          // (redrawn when they come back) so a long file cannot exhaust a phone.
          var far = new IntersectionObserver(function (entries) {
            entries.forEach(function (e) {
              var s = e.target, c = s.querySelector("canvas");
              // Only past fit width: at 100% pages stay drawn, so Ctrl+P prints them all.
              if (e.isIntersecting || !c || s.clientWidth <= Math.min(pagesEl.clientWidth, 900) + 1) return;
              s._gen = (s._gen || 0) + 1;
              if (s._task) { try { s._task.cancel(); } catch (x) { /* done */ } s._task = null; }
              free(c);
              c.remove();
              s.removeAttribute("data-drawn");
              io.observe(s);
            });
          }, { rootMargin: "2400px 0px" });
          slots.forEach(function (s) { far.observe(s); });
        } else {
          slots.forEach(draw);
        }
      });
    });
  }

  /* ---- PDF zoom: - / % / + / Fit width, two-finger pinch on the pages (the
     file zooms, not the page around it) and Ctrl/trackpad-pinch + wheel on a
     computer. Zoom is relative to "fit width"; the point under the fingers (or
     the middle of the view, for the buttons) stays put. Pages are re-drawn sharp
     once the zoom settles. ---- */
  function zoomer(pages, slots, getIo, draw) {
    var bar = box.querySelector(".fv-zoom");
    if (!bar) return;
    var val = bar.querySelector(".fv-z-val"), fit = bar.querySelector('[data-fv-zoom="fit"]');
    var btnIn = bar.querySelector('[data-fv-zoom="in"]'), btnOut = bar.querySelector('[data-fv-zoom="out"]');
    var STEPS = [0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3, 4], MIN = 0.5, MAX = 4;
    var z = 1, timer = 0, pinch = null, raf = 0, lastFit = 0;
    function fitW() { return Math.min(pages.clientWidth, 900); }
    function clamp(v) { return Math.min(MAX, Math.max(MIN, v)); }
    function width() { return Math.round(fitW() * z); }
    function show() {
      val.textContent = Math.round(z * 100) + "%";
      fit.setAttribute("aria-pressed", Math.abs(z - 1) < 0.005 ? "true" : "false");
      btnOut.disabled = z <= MIN + 0.001;
      btnIn.disabled = z >= MAX - 0.001;
    }
    // ax/ay: the screen point that must stay under the finger / cursor.
    function set(nz, ax, ay) {
      nz = clamp(nz);
      var r = pages.getBoundingClientRect();
      if (ax == null) {
        ax = r.left + pages.clientWidth / 2;
        ay = (Math.max(r.top, 0) + Math.min(r.bottom, window.innerHeight)) / 2;
      }
      var oldW = width(), x = pages.scrollLeft + ax - r.left, y = ay - r.top;
      z = nz;
      var k = width() / oldW;
      pages.style.setProperty("--fv-w", width() + "px");
      pages.scrollLeft = x * k - (ax - r.left);
      window.scrollBy(0, pages.getBoundingClientRect().top + y * k - ay);
      show();
    }
    function settle() {   // re-draw at the new size once the zoom stops moving
      clearTimeout(timer);
      timer = setTimeout(function () {
        var io = getIo();
        slots.forEach(function (s) {
          // drawn pages, and pages that gave up drawing (a zoom is a fresh try)
          if (!s.getAttribute("data-drawn") && !s.getAttribute("data-tries")) return;
          s.removeAttribute("data-drawn");
          s.removeAttribute("data-tries");
          if (io) io.observe(s); else draw(s);
        });
      }, 250);
    }
    bar.addEventListener("click", function (e) {
      var b = e.target.closest("[data-fv-zoom]");
      if (!b || b.disabled) return;
      var how = b.getAttribute("data-fv-zoom");
      var nz = how === "fit" ? 1
        : how === "in" ? (STEPS.filter(function (s) { return s > z + 0.01; })[0] || MAX)
        : (STEPS.filter(function (s) { return s < z - 0.01; }).pop() || MIN);
      set(nz);
      settle();
    });
    function dist(t) { return Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY) || 1; }
    pages.addEventListener("touchstart", function (e) {
      if (e.touches.length === 2) pinch = { d: dist(e.touches), z: z };
    }, { passive: true });
    pages.addEventListener("touchmove", function (e) {
      if (!pinch || e.touches.length !== 2) return;
      e.preventDefault();
      var t = e.touches, nz = pinch.z * dist(t) / pinch.d;
      var mx = (t[0].clientX + t[1].clientX) / 2, my = (t[0].clientY + t[1].clientY) / 2;
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(function () { set(nz, mx, my); });
    }, { passive: false });
    function endPinch(e) { if (pinch && (!e.touches || e.touches.length < 2)) { pinch = null; settle(); } }
    pages.addEventListener("touchend", endPinch);
    pages.addEventListener("touchcancel", endPinch);
    // Safari's own zoom gesture (its proprietary events), on the pages only. On a
    // Mac trackpad it is the pinch itself, so it zooms the file; on an iPhone the
    // touch handlers above already do (`pinch` is set first), so it is ignored.
    var gz = 1;
    pages.addEventListener("gesturestart", function (e) { e.preventDefault(); gz = z; });
    pages.addEventListener("gesturechange", function (e) {
      e.preventDefault();
      if (!pinch && e.scale) set(gz * e.scale, e.clientX, e.clientY);
    });
    pages.addEventListener("gestureend", function (e) { e.preventDefault(); if (!pinch) settle(); });
    pages.addEventListener("wheel", function (e) {
      if (!e.ctrlKey) return;              // a trackpad pinch arrives as Ctrl + wheel
      e.preventDefault();
      set(z * Math.exp(-e.deltaY * (e.deltaMode ? 0.05 : 0.002)), e.clientX, e.clientY);
      settle();
    }, { passive: false });
    // Hand tool (owner 2026-12-08): with a mouse, drag the pages to move around a
    // zoomed file instead of zooming out and in again. A finger already does this
    // natively (touch-action pan-x pan-y), so touch and pen are left alone.
    var drag = null;
    pages.addEventListener("pointerdown", function (e) {
      if (e.pointerType !== "mouse" || e.button !== 0) return;
      drag = { x: e.clientX, y: e.clientY };
      pages.classList.add("fv-grabbing");
      e.preventDefault();                  // no text/image selection while dragging
    });
    window.addEventListener("pointermove", function (e) {
      if (!drag) return;
      pages.scrollLeft -= e.clientX - drag.x;
      window.scrollBy(0, drag.y - e.clientY);
      drag.x = e.clientX;
      drag.y = e.clientY;
    });
    function endDrag() { if (drag) { drag = null; pages.classList.remove("fv-grabbing"); } }
    window.addEventListener("pointerup", endDrag);
    window.addEventListener("pointercancel", endDrag);
    window.addEventListener("blur", endDrag);
    // The column changed width (phone turned, a scrollbar appeared once the
    // pages were laid out): keep the same zoom of the new width.
    function refit() {
      if (fitW() === lastFit) return;
      lastFit = fitW();
      pages.style.setProperty("--fv-w", width() + "px");
      settle();
    }
    if ("ResizeObserver" in window) new ResizeObserver(refit).observe(pages);
    else window.addEventListener("resize", refit);
    lastFit = fitW();
    pages.style.setProperty("--fv-w", width() + "px");
    show();
    bar.hidden = false;
  }

  loadScript(PDFJS + "pdf.min.js").then(function () {
    var lib = window.pdfjsLib || window["pdfjs-dist/build/pdf"];
    if (!lib) throw new Error("pdf.js missing");
    return start(lib);
  }).catch(fallback);
})();
