/* Receive-by-scan on the PR receive form (approvals/detail.html).
   A scanned or typed code that matches a line's code highlights that line and
   adds one to its "Accept now" quantity. The codes per line come from the
   server (app/approvals/rcvscan.py line_codes); rcvNorm mirrors its norm().
   The delivery-note photo is shrunk to <= 1600px JPEG before it is posted
   with the receipt. */
(function (root) {
  "use strict";

  var GAP = /[\x00-\x20\x7f ​﻿]+/g;

  function rcvNorm(code) {
    return String(code == null ? "" : code)
      .replace(/[٠-٩]/g, function (d) { return String(d.charCodeAt(0) - 0x0660); })
      .replace(/[۰-۹]/g, function (d) { return String(d.charCodeAt(0) - 0x06f0); })
      .replace(GAP, "").toUpperCase();
  }

  /* A spare's printed QR label holds its profile URL; any host, same path.
     Mirrors rcvscan.spare_key on the server. */
  var SPARE_URL = /\/MAINTENANCE\/SPARES\/(\d+)(?:[\/?#]|$)/;

  /* rows: [{codes: [...normalised], left: qty still to accept, locked: bool}].
     Returns {index} of the line to bump, {locked: true} when only a cancelled
     line carries the code, {ambiguous: true} when two lines still to receive
     both carry it (guessing would book the wrong line), or null when no line
     does. A fully received line only wins when no other line is outstanding. */
  function rcvPick(rows, value) {
    var v = rcvNorm(value), hits = [];
    if (!v) return null;
    var spare = SPARE_URL.exec(v);
    if (spare) v = "SPARE#" + spare[1];
    rows.forEach(function (r, i) { if (r.codes.indexOf(v) !== -1) hits.push(i); });
    if (!hits.length) return null;
    var open = hits.filter(function (i) { return !rows[i].locked; });
    if (!open.length) return { locked: true };
    var todo = open.filter(function (i) { return rows[i].left > 0; });
    if (todo.length > 1 || (!todo.length && open.length > 1)) return { ambiguous: true };
    return { index: (todo.length ? todo : open)[0] };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { rcvNorm: rcvNorm, rcvPick: rcvPick };
    return;
  }

  var FORMATS = ["code_128", "ean_13", "ean_8", "qr_code", "code_39", "upc_a"];
  var MAX_SIDE = 1600, MAX_BYTES = 3 * 1024 * 1024;

  // Photo -> JPEG blob, longest side <= MAX_SIDE. Also used by the request form's item photos.
  function shrink(f) {
    return new Promise(function (ok, bad) {
      var url = URL.createObjectURL(f), img = new Image();
      img.onload = function () {
        var k = Math.min(1, MAX_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
        var c = document.createElement("canvas");
        c.width = Math.round(img.naturalWidth * k);
        c.height = Math.round(img.naturalHeight * k);
        c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
        URL.revokeObjectURL(url);
        c.toBlob(function (b) { b ? ok(b) : bad(); }, "image/jpeg", 0.82);
      };
      img.onerror = function () { URL.revokeObjectURL(url); bad(); };
      img.src = url;
    });
  }
  root.tcShrinkPhoto = shrink;

  function tr(k, fb, vars) {
    var s = root.tcT ? root.tcT(k) : k;
    if (!s || s === k) s = fb;
    // FSI..PDI: a Latin code inside an Arabic sentence keeps its own direction
    Object.keys(vars || {}).forEach(function (n) { s = s.split("{" + n + "}").join("⁨" + vars[n] + "⁩"); });
    return s;
  }

  function init(box) {
    var stream = null;
    var form = box.closest("form");
    var trs = Array.prototype.slice.call(form.querySelectorAll("tr[data-rcv-codes]"));
    var msg = box.querySelector("[data-rcv-msg]");
    var btn = box.querySelector("[data-rcv-scan]");
    var video = box.querySelector("[data-rcv-video]");
    var manual = box.querySelector("[data-rcv-code]");

    function say(text, tone) {
      msg.textContent = text;
      msg.className = "rcv-msg" + (tone ? " rcv-" + tone : "");
    }

    function rows() {
      return trs.map(function (r) {
        var q = r.querySelector('input[name="recv_qty[]"]');
        return {
          codes: (r.getAttribute("data-rcv-codes") || "").split(" ").filter(Boolean),
          left: parseFloat(r.getAttribute("data-rcv-left") || "0") - (parseFloat(q.value) || 0),
          locked: q.readOnly
        };
      });
    }

    function match(value) {
      var code = rcvNorm(value);
      if (!code) return;
      var hit = rcvPick(rows(), code);
      if (!hit) { say(tr("rcvscan.unknown", "No line on this order has the code {code}.", { code: code }), "crit"); return; }
      if (hit.locked) { say(tr("rcvscan.cancelled", "{code} is on a cancelled line, so it cannot be received.", { code: code }), "warn"); return; }
      if (hit.ambiguous) { trs.forEach(function (t) { t.classList.remove("rcv-hit"); }); say(tr("rcvscan.ambiguous", "{code} is on more than one line. Enter the quantity on the right line by hand.", { code: code }), "warn"); return; }
      var row = trs[hit.index], q = row.querySelector('input[name="recv_qty[]"]');
      q.value = String((parseFloat(q.value) || 0) + 1);
      trs.forEach(function (t) { t.classList.toggle("rcv-hit", t === row); });
      // the input, not the row: on a phone the table scrolls sideways to it
      q.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
      // Focus only after a typed code: on a live scan the keyboard would cover the camera.
      if (!stream) q.focus({ preventScroll: true });
      say(tr("rcvscan.hit", "{item}: accept now {qty}.", {
        item: ((row.cells[0].querySelector("[data-rcv-name]") || row.cells[0]).textContent || "").trim(), qty: q.value }), "ok");
    }

    manual.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); match(manual.value); manual.select(); }
    });
    box.querySelector("[data-rcv-find]").addEventListener("click", function () { match(manual.value); });

    // ---- live scan ---------------------------------------------------------
    var detector = null, last = "", lastAt = 0;
    var canScan = "BarcodeDetector" in root && navigator.mediaDevices && navigator.mediaDevices.getUserMedia;
    if (canScan) {
      btn.hidden = false;
    } else {
      // static, data-i18n hint: app.js translates it once its dictionary loads
      box.querySelector("[data-rcv-manual]").hidden = false;
    }

    function stop() {
      if (stream) stream.getTracks().forEach(function (t) { t.stop(); });
      stream = null;
      video.hidden = true;
      btn.setAttribute("aria-pressed", "false");
      btn.querySelector("span").textContent = tr("rcvscan.scan", "Scan");
    }

    function tick() {
      if (!stream) return;
      detector.detect(video).then(function (codes) {
        var v = codes && codes.length ? codes[0].rawValue || "" : "";
        var now = Date.now();
        // one frame sees a code many times: count it once per 1.5 s
        if (v && (v !== last || now - lastAt > 1500)) { last = v; match(v); }
        if (v) lastAt = now;
      }).catch(function () {}).then(function () { if (stream) setTimeout(tick, 120); });
    }

    btn.addEventListener("click", function () {
      if (stream) { stop(); return; }
      say(tr("rcvscan.starting", "Starting camera…"), "");
      var want = BarcodeDetector.getSupportedFormats
        ? BarcodeDetector.getSupportedFormats() : Promise.resolve(FORMATS);
      want.then(function (have) {
        var f = FORMATS.filter(function (x) { return have.indexOf(x) !== -1; });
        detector = new BarcodeDetector({ formats: f.length ? f : FORMATS });
        return navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" } });
      }).then(function (s) {
        stream = s;
        video.srcObject = s;
        video.hidden = false;
        video.play();
        btn.setAttribute("aria-pressed", "true");
        btn.querySelector("span").textContent = tr("rcvscan.stop", "Stop");
        say(tr("rcvscan.scanning", "Point the camera at the item's barcode."), "");
        tick();
      }).catch(function (e) {
        stop();
        var denied = e && (e.name === "NotAllowedError" || e.name === "SecurityError");
        say(denied
          ? tr("rcvscan.denied", "Camera access is blocked. Allow the camera for this site in your browser settings, or type the code below.")
          : tr("rcvscan.no_camera", "No camera could be opened. Type the code below."), "warn");
        manual.focus();
      });
    });
    form.addEventListener("submit", stop);
    document.addEventListener("visibilitychange", function () { if (document.hidden) stop(); });

    // ---- delivery-note photo ----------------------------------------------
    var file = box.querySelector("[data-rcv-photo]");
    var pmsg = box.querySelector("[data-rcv-photo-msg]");
    var thumb = box.querySelector("[data-rcv-thumb]");
    var clear = box.querySelector("[data-rcv-photo-clear]");

    function pSay(text, tone) {
      pmsg.textContent = text;
      pmsg.className = "rcv-msg" + (tone ? " rcv-" + tone : "");
    }

    var submits = Array.prototype.slice.call(form.querySelectorAll('button[type="submit"], input[type="submit"], button:not([type])'));
    // While the photo shrinks the input still holds the full-size original: no submit.
    function busy(on) { submits.forEach(function (b) { b.disabled = on; }); }

    function reset() {
      file.value = "";
      thumb.hidden = true;
      thumb.removeAttribute("src");
      clear.hidden = true;
      pSay("", "");
    }
    clear.addEventListener("click", reset);

    function ready(f) {
      thumb.src = URL.createObjectURL(f);
      thumb.hidden = false;
      clear.hidden = false;
      pSay(tr("rcvscan.photo_ready", "Photo ready ({size}). It is attached when you record the receipt.",
        { size: Math.max(1, Math.round(f.size / 1024)) + " KB" }), "ok");
    }

    file.addEventListener("change", function () {
      var f = file.files && file.files[0];
      if (!f) { reset(); return; }
      if (!/^image\//.test(f.type)) { reset(); pSay(tr("rcvscan.photo_bad", "That file is not a photo. Choose a JPEG, PNG or WebP image."), "crit"); return; }
      pSay(tr("rcvscan.photo_busy", "Preparing the photo…"), "");
      busy(true);
      shrink(f).then(function (b) {
        busy(false);
        var out = new File([b], "delivery-note.jpg", { type: "image/jpeg" });
        var dt = new DataTransfer();
        dt.items.add(out);
        file.files = dt.files;
        ready(out);
      }).catch(function () {
        busy(false);
        // Could not re-encode (old browser): send the original if it fits the limit.
        if (f.size <= MAX_BYTES && /^image\/(jpeg|png|webp)$/.test(f.type)) { ready(f); return; }
        reset();
        pSay(tr("rcvscan.photo_big", "This photo could not be reduced below 3 MB. Take it again, or attach a smaller image."), "crit");
      });
    });
  }

  function boot() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-rcv-box]"), init);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})(typeof window !== "undefined" ? window : globalThis);
