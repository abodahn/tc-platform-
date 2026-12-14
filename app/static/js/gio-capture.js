/* Garments IO — scan station (/gio/capture/scan).
   Flow: badge (scan or tap) -> bundle scan -> operation suggested, qty pre-filled ->
   one tap Good / Rework / Reject. A failed POST (no network) is queued in
   localStorage with its own uid + time and re-sent; the server applies each uid once. */
(function () {
  "use strict";
  var app = document.getElementById("gcApp");
  if (!app || !window.GioScan) return;
  var GS = window.GioScan;

  function json(id, dflt) {
    try { return JSON.parse((document.getElementById(id) || {}).textContent || ""); } catch (e) { return dflt; }
  }
  var M = json("gcMsgs", {});
  function t(k, en) { return GS.tr(k, M[k] || en || k); }

  var line = parseInt(app.getAttribute("data-line"), 10);
  var QKEY = "gio.capture.queue";
  var st = { emp: null, badge: null, name: "", bundle: null, code: null, ops: [], op: null, max: 0 };

  var $ = function (sel, root) { return (root || app).querySelector(sel); };
  var who = $("#gcWho"), pad = $("#gcOpPad"), bpanel = $("#gcBundle"), opsBox = $("[data-ops]", bpanel);
  var qtyIn = $("[data-qty]", bpanel), left = $("[data-left]", bpanel), queuedChip = $("#gcQueued");
  var box = $("[data-gio-scan]");
  var scanner = GS.attach(box, { onCode: onCode });

  /* ------------------------------------------------------------ operator */
  function setOperator(id, name, badge) {
    st.emp = id || null; st.badge = id ? null : badge; st.name = name || badge || "";
    $("[data-who-name]", who).textContent = st.name;
    $("[data-who-badge]", who).textContent = badge || "";
    who.hidden = false; pad.hidden = true;
    [].forEach.call(pad.querySelectorAll("button[data-emp]"), function (b) {
      b.setAttribute("aria-pressed", String(+b.getAttribute("data-emp") === +id));
    });
    scanner.say(t("gio.capture.js.op_set", "Operator set. Now scan the bundle."), "ok");
    scanner.focus();
  }
  function clearOperator() {
    st.emp = null; st.badge = null; st.name = "";
    who.hidden = true; pad.hidden = false;
    clearBundle();
  }
  pad.addEventListener("click", function (e) {
    var b = e.target.closest("button[data-emp]");
    if (b) setOperator(+b.getAttribute("data-emp"), b.getAttribute("data-name"), b.getAttribute("data-badge"));
  });

  /* -------------------------------------------------------------- bundle */
  function clearBundle() {
    st.bundle = null; st.code = null; st.ops = []; st.op = null; st.max = 0;
    bpanel.hidden = true;
  }
  function setQty(n) {
    var max = st.max || 0;
    n = Math.round(+n || 0);
    if (max && n > max) n = max;
    if (n < 1) n = max ? 1 : 0;
    qtyIn.value = n || "";
    qtyIn.max = max || "";
    left.textContent = max ? t("gio.capture.js.left", "left") + ": " + max : "";
  }
  function pickOp(id) {
    st.op = id;
    var op = st.ops.filter(function (o) { return o.id === id; })[0];
    st.max = op ? op.remaining : 0;
    [].forEach.call(opsBox.querySelectorAll("button"), function (b) {
      b.setAttribute("aria-pressed", String(+b.getAttribute("data-op") === id));
    });
    setQty(st.max);
  }
  function setBundle(d) {
    st.bundle = d.bundle; st.code = null; st.ops = d.ops || [];
    $("[data-b-no]", bpanel).textContent = d.bundle.bundle_no;
    $("[data-b-meta]", bpanel).textContent = [d.bundle.order_no, d.bundle.size, d.bundle.color,
      d.bundle.qty + " " + t("gio.pcs", "pcs")].filter(Boolean).join(" · ");
    $("[data-b-offline]", bpanel).hidden = true;
    opsBox.textContent = "";
    st.ops.forEach(function (o) {
      var b = document.createElement("button");
      b.type = "button"; b.setAttribute("data-op", o.id);
      b.disabled = o.remaining <= 0;
      var s = document.createElement("span"); s.textContent = o.seq + " " + o.name;
      var sm = document.createElement("small");
      sm.textContent = o.remaining > 0 ? o.remaining + " " + t("gio.pcs", "pcs") : t("gio.capture.js.done", "done");
      s.appendChild(sm); b.appendChild(s); opsBox.appendChild(b);
    });
    bpanel.hidden = false;
    if (d.no_bulletin) { scanner.say(t("gio.capture.err.no_bulletin", "This order has no operation bulletin yet."), "crit"); return false; }
    if (d.done) { pickOp(null); scanner.say(t("gio.capture.err.bundle_done", "Every operation on this bundle is done."), "warn"); return false; }
    pickOp(d.suggested_op_id);
    scanner.say(t("gio.capture.js.bundle_set", "Check the operation and quantity, then tap the result."), "ok");
    return true;
  }
  function setBundleOffline(code) {
    st.bundle = null; st.code = code; st.ops = []; st.op = null; st.max = 0;
    $("[data-b-no]", bpanel).textContent = code;
    $("[data-b-meta]", bpanel).textContent = "";
    $("[data-b-offline]", bpanel).hidden = false;
    opsBox.textContent = ""; qtyIn.value = ""; left.textContent = "";
    bpanel.hidden = false;
  }
  opsBox.addEventListener("click", function (e) {
    var b = e.target.closest("button[data-op]");
    if (b && !b.disabled) pickOp(+b.getAttribute("data-op"));
  });
  bpanel.addEventListener("click", function (e) {
    var a = e.target.closest("[data-act]");
    if (a) setQty((+qtyIn.value || 0) + (a.getAttribute("data-act") === "plus" ? 1 : -1));
    var r = e.target.closest("[data-result]");
    if (r) save(r.getAttribute("data-result"));
  });
  qtyIn.addEventListener("change", function () { setQty(qtyIn.value); });
  who.addEventListener("click", function (e) { if (e.target.closest("[data-act='change-op']")) clearOperator(); });

  /* ------------------------------------------------------------- scanning */
  function onCode(code) {
    var url = app.getAttribute("data-lookup") + "?code=" + encodeURIComponent(code) +
      (st.emp ? "&employee_id=" + st.emp : "");
    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) {
        // signed out (shift change, expired session): show the sign-in page, not a fake "offline"
        if (r.redirected && /\/login/.test(r.url)) { location.reload(); return { ok: false }; }
        return r.json();
      })
      .then(function (d) {
        if (!d.ok) { scanner.say(t(d.error_key, "This code is not a known badge or bundle."), "crit"); return false; }
        if (d.kind === "operator") { setOperator(d.operator.employee_id, d.operator.name || d.operator.code, d.operator.badge); return true; }
        if (!st.emp && !st.badge) { scanner.say(t("gio.capture.js.need_op", "Scan or pick the operator first."), "warn"); return false; }
        return setBundle(d);
      }, function () {
        // offline: the first code is the badge, the next one the bundle; the server sorts it out
        if (!st.emp && !st.badge) { setOperator(null, code, code); }
        else { setBundleOffline(code); }
        scanner.say(t("gio.capture.js.offline", "No connection — scans are kept on this device and sent when it is back."), "warn");
        return true;
      });
  }

  /* ---------------------------------------------------------------- save */
  var busy = false;
  function save(result) {
    if (busy) return;
    if (!st.emp && !st.badge) { scanner.say(t("gio.capture.js.need_op", "Scan or pick the operator first."), "warn"); return; }
    if (!st.bundle && !st.code) { scanner.say(t("gio.capture.js.need_bundle", "Scan the bundle ticket."), "warn"); return; }
    var body = { uid: GS.uid(), line_id: line, result: result, source: "manual", at: Date.now() };
    if (st.emp) body.employee_id = st.emp; else body.badge = st.badge;
    if (st.bundle) {
      body.bundle_id = st.bundle.id;
      if (!st.op) { scanner.say(t("gio.capture.js.need_op_pick", "Pick the operation."), "warn"); return; }
      body.op_id = st.op;
      var q = Math.round(+qtyIn.value || 0);
      if (q < 1 || (st.max && q > st.max)) { scanner.say(t("gio.capture.err.qty_over", "That quantity is more than the bundle still needs here."), "crit"); return; }
      body.qty = q;
    } else {
      body.bundle = st.code;
    }
    busy = true;
    GS.post(app.getAttribute("data-scan"), body).then(function (d) {
      busy = false;
      if (d.ok) {
        GS.feedback(true);
        var s = d.scan || {};
        scanner.say(t("gio.capture.js.saved", "Saved") + ": " + (s.bundle_no || "") + " · " + (s.op_name || "") +
          " · " + (s.qty || "") + " " + t("gio.pcs", "pcs"), "ok");
        renderRecent(d.recent || []);
        clearBundle();
      } else if (d.error === "gio.err.auth") {   // keep it on the phone; sent after sign-in
        enqueue(body);
        GS.feedback(false);
        scanner.say(t("gio.err.auth", "Your session expired — reload the page and sign in again."), "crit");
      } else if (retryable(d)) {
        enqueue(body);
        scanner.say(t("gio.capture.js.queued", "No connection — saved on this device, will send automatically."), "warn");
        clearBundle();
      } else {
        GS.feedback(false);
        scanner.say(t(d.error_key, "Not saved."), "crit");
      }
      scanner.focus();
    });
  }
  function retryable(d) { return d.error === "gio.err.network" || d.error_key === "gio.capture.err.server"; }

  /* ---------------------------------------------------------- offline queue */
  function queue() { try { return JSON.parse(localStorage.getItem(QKEY) || "[]"); } catch (e) { return []; } }
  function store(q) {
    try { localStorage.setItem(QKEY, JSON.stringify(q.slice(-500))); } catch (e) { /* storage full: keep in memory */ }
    queuedChip.hidden = !q.length;
    $("[data-q]", queuedChip).textContent = q.length;
  }
  // queued: the server keeps the tap time ("at") only for scans that waited on the device
  function enqueue(body) { var q = queue(); body.queued = 1; q.push(body); store(q); }
  var flushing = false;
  function flush() {
    var q = queue();
    store(q);
    if (flushing || !q.length || (navigator.onLine === false)) return;
    flushing = true;
    var dropped = 0;
    (function next() {
      if (!q.length) { flushing = false; store(q); if (dropped) scanner.say(t("gio.capture.js.dropped", "Some queued scans were refused — check the last scans list."), "warn"); return; }
      GS.post(app.getAttribute("data-scan"), q[0]).then(function (d) {
        if (d.error === "gio.err.network") { flushing = false; store(q); return; }
        if (d.error === "gio.err.auth") {   // never drop queued scans for an expired session
          flushing = false; store(q);
          scanner.say(t("gio.err.auth", "Your session expired — reload the page and sign in again."), "crit");
          return;
        }
        if (retryable(d)) {   // server error: to the back of the queue (one bad scan never blocks the rest), retry next round
          var it = q.shift(); it.tries = (it.tries || 0) + 1;
          if (it.tries < 30) q.push(it); else dropped++;
          flushing = false; store(q); return;
        }
        if (!d.ok) dropped++;
        if (d.ok && d.recent && +q[0].line_id === line) renderRecent(d.recent);
        q.shift(); store(q); next();
      });
    })();
  }
  window.addEventListener("online", flush);
  setInterval(flush, 20000);

  /* --------------------------------------------------------------- recent */
  var list = $("#gcRecentList"), empty = $("#gcRecentEmpty");
  function renderRecent(rows) {
    list.textContent = "";
    empty.hidden = rows.length > 0;
    rows.forEach(function (r) {
      var li = document.createElement("li");
      if (r.voided) li.className = "gc-void";
      var main = document.createElement("span"); main.className = "gc-rmain";
      var top = document.createElement("b"); top.textContent = r.bundle_no + " · " + r.op;
      var sub = document.createElement("small"); sub.textContent = r.at + " · " + (r.operator || "");
      main.appendChild(top); main.appendChild(sub);
      var qty = document.createElement("span"); qty.className = "gio-num gc-rqty"; qty.textContent = r.qty;
      var chip = document.createElement("span");
      chip.className = "gio-chip " + (r.voided ? "" : ({ good: "ok", rework: "warn", reject: "crit" }[r.result] || ""));
      chip.textContent = r.voided ? t("gio.capture.js.undone", "Undone") : t("gio.capture.res." + r.result, r.result);
      li.appendChild(main); li.appendChild(qty); li.appendChild(chip);
      if (r.can_undo) {
        var u = document.createElement("button");
        u.type = "button"; u.className = "btn btn-ghost btn-sm gc-tap"; u.setAttribute("data-undo", r.id);
        u.textContent = t("gio.capture.js.undo", "Undo");
        li.appendChild(u);
      }
      list.appendChild(li);
    });
  }
  list.addEventListener("click", function (e) {
    var b = e.target.closest("[data-undo]");
    if (!b || b.disabled) return;
    b.disabled = true;
    var url = app.getAttribute("data-void").replace(/\/0$/, "/" + b.getAttribute("data-undo"));
    GS.post(url, { line_id: line }).then(function (d) {
      if (d.ok) {
        renderRecent(d.recent || []);
        scanner.say(t(d.msg_key, "Scan undone."), d.msg_key === "gio.capture.msg.voided_flag" ? "warn" : "ok");
      } else {
        b.disabled = false;
        scanner.say(t(d.error_key || d.error, "Could not undo."), "crit");
      }
    });
  });

  renderRecent(json("gcRecent", []));
  flush();
})();
