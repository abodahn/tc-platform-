/* Garments IO — one scanner for every floor screen (bundles, badges, cartons,
   operations). Three ways in, same callback:
     1. phone/tablet camera (BarcodeDetector: Chrome/Edge/Android; QR + 1D codes)
     2. a USB / Bluetooth "keyboard wedge" scanner typing into the box + Enter
     3. a person typing the code + Enter (always works, iOS included)

   Markup (any container):
     <div data-gio-scan>
       <video data-gs-video hidden playsinline muted></video>
       <button type="button" data-gs-cam hidden><span>Camera</span></button>
       <input data-gs-input autocomplete="off" inputmode="text">
       <output data-gs-msg></output>
     </div>
   JS:
     GioScan.attach(box, { onCode: function (code) { ... return true|false; } });
   onCode returning false marks the read as not accepted (error buzz). */
(function (root) {
  "use strict";

  var GAP = /[\x00-\x20\x7f ​﻿]+/g;
  var FORMATS = ["qr_code", "code_128", "code_39", "ean_13", "ean_8", "upc_a", "itf", "data_matrix"];

  function norm(code) {
    return String(code == null ? "" : code)
      .replace(/[٠-٩]/g, function (d) { return String(d.charCodeAt(0) - 0x0660); })
      .replace(/[۰-۹]/g, function (d) { return String(d.charCodeAt(0) - 0x06f0); })
      .replace(GAP, "").toUpperCase();
  }

  function tr(k, en) {
    var v = root.tcT ? root.tcT(k) : k;
    return v && v !== k ? v : en;
  }

  var actx = null;
  function feedback(ok) {
    try {
      if (navigator.vibrate) navigator.vibrate(ok ? 40 : [80, 60, 80]);
      actx = actx || new (root.AudioContext || root.webkitAudioContext)();
      var o = actx.createOscillator(), g = actx.createGain();
      o.frequency.value = ok ? 1320 : 220;
      g.gain.value = 0.06;
      o.connect(g); g.connect(actx.destination);
      o.start(); o.stop(actx.currentTime + (ok ? 0.07 : 0.22));
    } catch (e) { /* sound is a courtesy */ }
  }

  function attach(box, opts) {
    opts = opts || {};
    var video = box.querySelector("[data-gs-video]");
    var cam = box.querySelector("[data-gs-cam]");
    var input = box.querySelector("[data-gs-input]");
    var msg = box.querySelector("[data-gs-msg]");
    var stream = null, detector = null, last = "", lastAt = 0;

    function say(text, tone) {
      if (!msg) return;
      msg.textContent = text || "";
      msg.className = "gs-msg" + (tone ? " gs-" + tone : "");
    }

    function handle(raw) {
      var code = norm(raw);
      if (!code) return;
      var res = opts.onCode ? opts.onCode(code, raw) : true;
      if (res && typeof res.then === "function") {
        res.then(function (ok) { feedback(ok !== false); }, function () { feedback(false); });
      } else {
        feedback(res !== false);
      }
    }

    if (input) {
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter") { e.preventDefault(); handle(input.value); input.value = ""; }
      });
      if (opts.autofocus !== false) setTimeout(function () { input.focus(); }, 50);
    }

    var canScan = cam && video && "BarcodeDetector" in root && navigator.mediaDevices
      && navigator.mediaDevices.getUserMedia;
    if (canScan) cam.hidden = false;

    function stop() {
      if (stream) stream.getTracks().forEach(function (t) { t.stop(); });
      stream = null;
      if (video) video.hidden = true;
      if (cam) {
        cam.setAttribute("aria-pressed", "false");
        var s = cam.querySelector("span");
        if (s) s.textContent = tr("gio.scan.camera", "Camera");
      }
    }

    function tick() {
      if (!stream) return;
      detector.detect(video).then(function (codes) {
        var v = codes && codes.length ? codes[0].rawValue || "" : "";
        var now = Date.now();
        if (v && (v !== last || now - lastAt > 1800)) { last = v; handle(v); }
        if (v) lastAt = now;
      }).catch(function () {}).then(function () { if (stream) setTimeout(tick, 120); });
    }

    if (canScan) {
      cam.addEventListener("click", function () {
        if (stream) { stop(); return; }
        say(tr("gio.scan.starting", "Starting camera…"), "");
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
          cam.setAttribute("aria-pressed", "true");
          var sp = cam.querySelector("span");
          if (sp) sp.textContent = tr("gio.scan.stop", "Stop camera");
          say(tr("gio.scan.point", "Point the camera at the code."), "");
          tick();
        }).catch(function (e) {
          stop();
          var denied = e && (e.name === "NotAllowedError" || e.name === "SecurityError");
          say(denied
            ? tr("gio.scan.denied", "Camera is blocked. Allow it for this site, or type / scan the code into the box.")
            : tr("gio.scan.no_camera", "No camera found. Type or scan the code into the box."), "warn");
          if (input) input.focus();
        });
      });
      document.addEventListener("visibilitychange", function () { if (document.hidden) stop(); });
    }

    return { say: say, stop: stop, handle: handle, focus: function () { if (input) input.focus(); } };
  }

  /* POST JSON with the page's CSRF token; resolves to the parsed body. */
  function post(url, body) {
    var tok = (document.querySelector('meta[name="csrf-token"]') || {}).content
      || (document.querySelector('input[name="_csrf"]') || {}).value || "";
    return fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": tok, "Accept": "application/json" },
      body: JSON.stringify(body || {})
    }).then(function (r) {
      // Signed out (bounced to /login) or a stale CSRF token (an HTML 400/403 page):
      // retrying with this page cannot help, the user must reload / sign in.
      // A JSON 400/403 is a real answer from the route and is passed through.
      if (r.redirected && /\/login/.test(r.url)) return { ok: false, error: "gio.err.auth" };
      var auth = r.status === 400 || r.status === 401 || r.status === 403;
      return r.json().catch(function () { return { ok: false, error: auth ? "gio.err.auth" : "gio.err.network" }; });
    }, function () { return { ok: false, error: "gio.err.network" }; });
  }

  /* A stable id per user action so a double tap / retry is applied once. */
  function uid() {
    return Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  root.GioScan = { attach: attach, norm: norm, post: post, uid: uid, tr: tr, feedback: feedback };
})(window);
