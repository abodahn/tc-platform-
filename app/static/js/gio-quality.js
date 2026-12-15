/* Garments IO — Quality: the one-piece-at-a-time tally (inline / end-line).
   Pass = one tap. Defect = tap the zone, tap the defect (2 taps). Every save carries a
   client uid, so a double tap or a retry is applied once. */
(function () {
  "use strict";
  var dataEl = document.getElementById("gqData");
  if (!dataEl || !window.GioScan) return;
  var D = JSON.parse(dataEl.textContent);
  var CODES = JSON.parse(document.getElementById("gqCodesData").textContent || "[]");
  var T = GioScan.tr;
  var S = { order_id: D.order_id || null, bundle_id: null, op_id: null, employee_id: null,
            last: null, append: false, scrap: false, zone: null, busy: false };

  var $ = function (id) { return document.getElementById(id); };
  var statusEl = $("gqStatus"), afterEl = $("gqAfter"), sheet = $("gqSheet");

  function lang() {
    var l = (document.documentElement.lang || "en").slice(0, 2);
    return l === "ar" || l === "tr" ? l : "en";
  }
  function codeName(c) { return c["name_" + lang()] || c.name_en || c.code; }
  function zoneName(z) {
    if (!z) return T("gio.quality.check.whole", "Whole garment");
    return T("gio.quality.zone." + z, D.zone_en[z] || z);
  }
  function say(text, tone) {
    statusEl.textContent = text || "";
    statusEl.className = "gq-status" + (tone ? " gs-" + tone : "");
  }
  function paint(c) {
    if (!c) return;
    var box = $("gqCounters");
    ["checked", "defective", "dhu", "slot"].forEach(function (k) {
      var el = box.querySelector('[data-c="' + k + '"]');
      if (el) el.textContent = c[k];
    });
    var r = box.querySelector('[data-c="rft"]');
    if (r) r.textContent = c.rft + "%";
  }
  function errKey(d) {
    var k = d && (d.error_key || d.error);
    return (!k || k === "gio.err.network") ? "gio.quality.err.network" : k;
  }
  function lock(on) {
    S.busy = on;
    document.querySelectorAll("#gqPass, #gqCodes button, .gq-nozone").forEach(function (b) { b.disabled = on; });
  }

  /* --- setup: line, order, operation, operator ----------------------------------- */
  var lineSel = $("gqLine");
  if (lineSel) lineSel.addEventListener("change", function () {
    location.href = D.api.check + "?line=" + encodeURIComponent(lineSel.value) + "&stage=" + D.stage;
  });
  var orderSel = $("gqOrder");
  function reloadFor(orderId) {   /* the operation list is the order's bulletin: reload it */
    location.href = D.api.check + "?line=" + D.line_id + "&stage=" + D.stage + (orderId ? "&order=" + orderId : "");
  }
  if (orderSel) orderSel.addEventListener("change", function () {
    S.order_id = orderSel.value ? Number(orderSel.value) : null;
    S.bundle_id = null;
    if (D.stage === "inline") reloadFor(S.order_id);
  });
  var opSel = $("gqOp");
  if (opSel) opSel.addEventListener("change", function () { S.op_id = opSel.value ? Number(opSel.value) : null; });

  function pickOperator(eid, opId) {
    S.employee_id = eid || null;
    document.querySelectorAll(".gq-ops [data-emp]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(Number(b.getAttribute("data-emp")) === eid));
    });
    if (opId && opSel) { opSel.value = String(opId); S.op_id = opId; }
  }
  document.querySelectorAll(".gq-ops [data-emp]").forEach(function (b) {
    b.addEventListener("click", function () {
      var eid = Number(b.getAttribute("data-emp"));
      if (S.employee_id === eid) { pickOperator(null); return; }
      pickOperator(eid, Number(b.getAttribute("data-op")) || null);
    });
  });

  var scanBox = document.querySelector("[data-gio-scan]");
  var scanner = scanBox ? GioScan.attach(scanBox, {
    autofocus: false,
    onCode: function (code) {
      return fetch(D.api.lookup + "?line=" + D.line_id + "&code=" + encodeURIComponent(code), { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d || !d.ok) {
            scanner.say(T("gio.quality.err.unknown_code", "Not a bundle or operator we know.") + " " + code, "warn");
            return false;
          }
          if (d.kind === "bundle") {
            if (D.stage === "inline" && d.order_id && d.order_id !== S.order_id) { reloadFor(d.order_id); return true; }
            S.bundle_id = d.bundle_id;
            if (d.order_id) {
              S.order_id = d.order_id;
              if (orderSel && orderSel.querySelector('option[value="' + d.order_id + '"]')) orderSel.value = String(d.order_id);
            }
            scanner.say(T("gio.quality.check.bundle_set", "Bundle") + " " + d.bundle_no +
                        (d.order_no ? " · " + d.order_no : "") + (d.size ? " · " + d.size : ""), "ok");
          } else {
            pickOperator(d.employee_id, d.op_id);
            scanner.say(T("gio.quality.check.operator_set", "Operator") + " " + (d.code || "") + " " + (d.name || ""), "ok");
          }
          return true;
        }, function () { scanner.say(T("gio.quality.err.network", "No connection — try again."), "crit"); return false; });
    }
  }) : null;

  /* --- views (front / back) -------------------------------------------------------- */
  var viewBtns = document.querySelectorAll("[data-show-view]");
  function showView(v) {
    document.querySelectorAll(".gq-sil").forEach(function (f) {
      f.classList.toggle("gq-hide-sm", f.getAttribute("data-view") !== v);
    });
    viewBtns.forEach(function (b) {
      var on = b.getAttribute("data-show-view") === v;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
    });
  }
  viewBtns.forEach(function (b) { b.addEventListener("click", function () { showView(b.getAttribute("data-show-view")); }); });
  if (viewBtns.length) showView(viewBtns[0].getAttribute("data-show-view"));

  /* --- saving ---------------------------------------------------------------------- */
  function send(result, defects) {
    if (S.busy) return;
    /* inline needs an op or an operator — unless the line has neither to pick from */
    var canPick = (opSel && opSel.options.length > 1) || document.querySelector(".gq-ops [data-emp]");
    if (D.stage === "inline" && canPick && !S.op_id && !S.employee_id) {
      say(T("gio.quality.check.need_op", "Pick the operation or the operator first."), "warn");
      if (opSel) opSel.focus();
      return;
    }
    lock(true);
    var body = { line_id: D.line_id, stage: D.stage, order_id: S.order_id, bundle_id: S.bundle_id,
                 op_id: S.op_id, employee_id: S.employee_id, result: result, defects: defects || [],
                 client_uid: GioScan.uid() };
    if (S.append && S.last) body.piece_id = S.last;
    GioScan.post(D.api.piece, body).then(function (d) {
      lock(false);
      if (!d || !d.ok) {
        GioScan.feedback(false);
        say(T(errKey(d), "Not saved — try again."), "crit");
        return;
      }
      GioScan.feedback(true);
      S.last = d.piece_id;
      paint(d.counters);
      afterEl.hidden = false;   /* Undo stays reachable after a mis-tapped Pass */
      $("gqMore").hidden = result === "pass";
      if (result === "pass") {
        say(T("gio.quality.check.saved_pass", "Pass saved."), "ok");
      } else {
        var c = CODES.filter(function (x) { return x.code === defects[0].code; })[0] || { code: defects[0].code };
        say((result === "reject" ? T("gio.quality.check.saved_scrap", "Scrap saved") : T("gio.quality.check.saved_defect", "Defect saved")) +
            ": " + codeName(c) + " · " + zoneName(defects[0].zone), result === "reject" ? "crit" : "warn");
      }
      setAppend(false);
    });
  }
  function setAppend(on) {
    S.append = on;
    var m = $("gqMore");
    if (m) { m.setAttribute("aria-pressed", String(on)); m.classList.toggle("on", on); }
    if (on) say(T("gio.quality.check.append_hint", "Tap the next defect on the same piece."), "");
  }

  $("gqPass").addEventListener("click", function () { S.append = false; send("pass"); });
  $("gqMore").addEventListener("click", function () { setAppend(!S.append); });
  $("gqUndo").addEventListener("click", function () {
    if (!S.last || S.busy) return;
    lock(true);
    GioScan.post(D.api.void, { piece_id: S.last }).then(function (d) {
      lock(false);
      if (!d || !d.ok) { say(T(errKey(d), "Could not undo."), "crit"); return; }
      paint(d.counters);
      S.last = null;
      afterEl.hidden = true;
      say(T("gio.quality.check.undone", "Last piece taken back."), "");
    });
  });

  /* --- defect sheet ---------------------------------------------------------------- */
  var lastFocus = null;
  function openSheet(zone) {
    S.zone = zone || null;
    S.scrap = false;
    $("gqScrap").setAttribute("aria-pressed", "false");
    $("gqSheetH").textContent = zoneName(S.zone);
    var f = D.freq[S.zone || ""] || {};
    var list = CODES.slice().sort(function (a, b) {
      return ((f[b.code] || 0) - (f[a.code] || 0)) ||
             ((b.default_zone === S.zone ? 1 : 0) - (a.default_zone === S.zone ? 1 : 0)) ||
             ((a.sort || 0) - (b.sort || 0));
    });
    var box = $("gqCodes");
    box.textContent = "";
    list.forEach(function (c) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "gq-code sev-" + c.severity;
      var n = document.createElement("span");
      n.textContent = codeName(c);
      var m = document.createElement("small");
      m.textContent = c.code + (f[c.code] ? " · " + f[c.code] + "×" : "");
      b.appendChild(n); b.appendChild(m);
      b.addEventListener("click", function () {
        closeSheet();
        send(S.scrap ? "reject" : "defect", [{ code: c.code, zone: S.zone }]);
      });
      box.appendChild(b);
    });
    lastFocus = document.activeElement;
    sheet.hidden = false;
    var first = box.querySelector("button");
    if (first) first.focus();
  }
  function closeSheet() {
    sheet.hidden = true;
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }
  $("gqSheetX").addEventListener("click", closeSheet);
  sheet.addEventListener("click", function (e) { if (e.target === sheet) closeSheet(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !sheet.hidden) closeSheet(); });
  $("gqScrap").addEventListener("click", function () {
    S.scrap = !S.scrap;
    this.setAttribute("aria-pressed", String(S.scrap));
  });
  document.querySelectorAll(".gq-tap .gq-z").forEach(function (p) {
    p.addEventListener("click", function () { openSheet(p.getAttribute("data-zone")); });
    p.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openSheet(p.getAttribute("data-zone")); }
    });
  });
  document.querySelectorAll(".gq-nozone").forEach(function (b) {
    b.addEventListener("click", function () { openSheet(null); });
  });

  /* --- other inspectors on the same line: refresh the hour every minute ---------------- */
  setInterval(function () {
    if (document.hidden || S.busy) return;
    fetch(D.api.counters + "?line=" + D.line_id + "&stage=" + D.stage, { credentials: "same-origin" })
      .then(function (r) { return r.json(); }).then(function (d) { if (d && d.ok) paint(d.counters); })
      .catch(function () {});
  }, 60000);
})();
