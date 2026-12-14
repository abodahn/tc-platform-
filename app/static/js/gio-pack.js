/* Garments IO / pack — the packing station.
   Scan a carton label -> its planned contents; scan pieces (size code or SKU/EAN)
   or tap +1 per size; over-pack / wrong size are refused with the error buzz;
   close when complete (or short, with a reason). Every action carries a client_uid
   so a double tap or a retry is counted once. Needs gio-scan.js. */
(function () {
  "use strict";
  var root = document.getElementById("pkStation");
  if (!root || !window.GioScan) return;
  var G = window.GioScan;
  var URL_SCAN = root.getAttribute("data-scan");
  var URL_CLOSE = root.getAttribute("data-close");
  var box = root.querySelector("[data-gio-scan]");
  var panel = document.getElementById("pkCarton");
  var current = null;
  try { current = JSON.parse(root.getAttribute("data-carton") || "null"); } catch (e) { current = null; }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function t(k, en) { return G.tr(k, en); }

  var scanner = G.attach(box, { onCode: onCode });

  function say(res) {
    var key = res.ok ? res.msg_key : (res.error_key || res.error);
    scanner.say(t(key, res.text || key), res.ok ? "ok" : "crit");
  }

  function apply(res) {
    if (res && res.carton) { current = res.carton; render(); }
    if (res) say(res);
    return !!(res && res.ok);
  }

  function onCode(code) {
    return G.post(URL_SCAN, { code: code, carton_id: current ? current.id : null, client_uid: G.uid() })
      .then(apply);
  }

  function tap(size, delta, btn) {
    if (!current) return;
    if (btn) btn.disabled = true;
    G.post(URL_SCAN, { size: size, delta: delta, carton_id: current.id, client_uid: G.uid() })
      .then(function (res) { G.feedback(apply(res)); })
      .then(function () { if (btn) btn.disabled = false; scanner.focus(); });
  }

  function render() {
    if (!panel) return;
    panel.hidden = !current;
    if (!current) return;
    var c = current, open = c.status === "planned" || c.status === "packing";
    panel.querySelector("[data-k=bc]").textContent = c.barcode;
    panel.querySelector("[data-k=order]").textContent = (c.order_no || "") + (c.po_no ? " · " + c.po_no : "") +
      (c.color ? " · " + c.color : "");
    panel.querySelector("[data-k=no]").textContent = c.carton_no + " / " + c.of;
    var st = panel.querySelector("[data-k=status]");
    st.textContent = t("gio.pack.st." + c.status, c.status);
    st.className = "gio-chip " + (c.status === "closed" || c.status === "shipped" ? "ok" :
      (c.status === "packing" ? "info" : (c.status === "void" ? "crit" : "")));
    panel.querySelector("[data-k=total]").textContent = c.pcs_packed + " / " + c.pcs_planned;
    var bar = panel.querySelector("[data-k=bar]");
    var pct = c.pcs_planned ? Math.min(100, Math.round(100 * c.pcs_packed / c.pcs_planned)) : 0;
    bar.className = "gio-bar " + (c.complete ? "ok" : "");
    bar.firstElementChild.style.width = pct + "%";
    bar.setAttribute("aria-valuenow", String(pct));
    var rows = panel.querySelector("[data-k=rows]");
    rows.textContent = "";
    c.items.forEach(function (it) {
      var r = el("div", "pk-row" + (it.packed >= it.planned ? " full" : ""));
      r.appendChild(el("div", "sz", it.size));
      var cnt = el("div", "cnt");
      cnt.appendChild(el("b", null, String(it.packed)));
      cnt.appendChild(document.createTextNode(" / " + it.planned));
      r.appendChild(cnt);
      var minus = el("button", "minus", "−1");
      minus.type = "button";
      minus.disabled = !open || it.packed <= 0;
      minus.setAttribute("aria-label", t("gio.pack.st.take_out", "Take one out") + " " + it.size);
      minus.addEventListener("click", function () { tap(it.size, -1, minus); });
      var plus = el("button", "plus", "+1 " + it.size);
      plus.type = "button";
      plus.disabled = !open || it.packed >= it.planned;
      plus.addEventListener("click", function () { tap(it.size, 1, plus); });
      r.appendChild(minus);
      r.appendChild(plus);
      rows.appendChild(r);
    });
    var form = panel.querySelector("[data-k=close]");
    form.hidden = !open;
    var reason = form.querySelector("[name=reason]").closest(".field");
    reason.hidden = c.complete;
    var btn = form.querySelector("button[type=submit]");
    btn.querySelector("span").textContent = c.complete ? t("gio.pack.st.close", "Close carton")
      : t("gio.pack.st.close_short", "Close short");
    btn.disabled = c.pcs_packed <= 0;
    var re = panel.querySelector("[data-k=reopen]");
    if (re) {
      re.hidden = c.status !== "closed";
      re.setAttribute("action", re.getAttribute("data-base").replace("/0/", "/" + c.id + "/"));
    }
    var lbl = panel.querySelector("[data-k=label]");
    if (lbl) lbl.href = lbl.getAttribute("data-base").replace("/0/", "/" + c.order_id + "/") + "?carton=" + c.id;
    if (history.replaceState) history.replaceState(null, "", "?carton=" + c.id);
  }

  var closeForm = panel && panel.querySelector("[data-k=close]");
  if (closeForm) {
    closeForm.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!current) return;
      var f = closeForm;
      G.post(URL_CLOSE, {
        carton_id: current.id, gross_kg: f.gross_kg.value, net_kg: f.net_kg.value, reason: f.reason.value
      }).then(function (res) {
        var ok = apply(res);
        G.feedback(ok);
        if (ok) { f.reason.value = ""; f.gross_kg.value = ""; f.net_kg.value = ""; }
        scanner.focus();
      });
    });
  }
  render();
})();
