/* Garments IO · Ask the floor. The form works without JS (GET ?q=); with JS the
   answer lands on the page without a reload and chips ask in one tap.
   Every value from the server goes in with textContent, never as markup. */
(function () {
  "use strict";
  var form = document.getElementById("gaForm");
  if (!form || !window.GioScan) return;
  var input = document.getElementById("gaQ");
  var go = document.getElementById("gaGo");
  var list = document.getElementById("gaList");
  var tpl = document.getElementById("gaTpl");
  var err = document.getElementById("gaErr");
  var busy = false;
  var KEEP = 6;
  var ERR = { "gio.assist.err.empty": "gaErrEmpty", "gio.assist.err.too_long": "gaErrLong",
              "gio.assist.err.failed": "gaErrFail", "gio.assist.err.network": "gaErrNet", "gio.err.network": "gaErrNet" };

  function txt(id) { var el = document.getElementById(id); return el ? el.textContent : ""; }
  function lang() {
    try { return localStorage.getItem("tc_lang") || document.documentElement.lang || "en"; }
    catch (e) { return document.documentElement.lang || "en"; }
  }

  function render(q, d) {
    var node = tpl.content.firstElementChild.cloneNode(true);
    node.querySelector(".ga-q").textContent = q;
    node.querySelector(".ga-text").textContent = d.text || "";
    if (d.table && d.table.rows && d.table.rows.length) {
      var wrap = node.querySelector(".tbl-scroll"), hr = wrap.querySelector("thead tr"), tb = wrap.querySelector("tbody");
      d.table.cols.forEach(function (c) { var th = document.createElement("th"); th.textContent = c; hr.appendChild(th); });
      d.table.rows.forEach(function (r) {
        var tr = document.createElement("tr");
        r.forEach(function (v, i) {
          var td = document.createElement("td");
          td.textContent = v == null ? "—" : String(v);
          var k = (d.table.kinds || [])[i];
          if (k === "int" || k === "num") td.className = "gio-num";
          tr.appendChild(td);
        });
        tb.appendChild(tr);
      });
      wrap.hidden = false;
    }
    if (d.source) {
      var s = node.querySelector(".ga-src"); s.hidden = false; s.lastElementChild.textContent = d.source;
    }
    node.querySelector(".ga-asof").textContent = d.asof || "";
    node.querySelector(d.mode === "ai" ? ".ga-mode-ai" : ".ga-mode-off").hidden = false;
    var links = node.querySelector(".ga-links");
    (d.links || []).forEach(function (l) {
      if (!/^\/(?![\/\\])/.test(l.url || "")) return;    // same-site paths only ("//host" is another site)
      var a = document.createElement("a");
      a.className = "btn btn-ghost btn-sm ga-link"; a.href = l.url; a.textContent = l.label;
      links.appendChild(a);
    });
    // labels in the template follow the page language
    Array.prototype.forEach.call(node.querySelectorAll("[data-i18n]"), function (el) {
      el.textContent = window.GioScan.tr(el.getAttribute("data-i18n"), el.textContent);
    });
    var empty = document.getElementById("gaEmpty");
    if (empty) empty.remove();
    list.insertBefore(node, list.firstChild);
    while (list.children.length > KEEP) list.removeChild(list.lastChild);
  }

  function ask(q) {
    q = (q || "").trim();
    err.textContent = "";
    if (!q) { err.textContent = txt("gaErrEmpty"); input.focus(); return; }
    if (q.length > 300) { err.textContent = txt("gaErrLong"); return; }
    if (busy) return;
    busy = true;
    var label = go.firstElementChild.textContent;
    go.disabled = true; go.firstElementChild.textContent = txt("gaBusy"); form.classList.add("ga-busy");
    window.GioScan.post(form.getAttribute("action") + ".json", { q: q, lang: lang() }).then(function (d) {
      if (d && d.ok) {
        render(q, d);
        input.value = "";
        try { history.replaceState(null, "", form.getAttribute("action") + "?q=" + encodeURIComponent(q)); } catch (e) {}
      } else {
        err.textContent = txt(ERR[(d && (d.error_key || d.error)) || ""] || "gaErrFail");
      }
    }).then(function () {
      busy = false; go.disabled = false; go.firstElementChild.textContent = label; form.classList.remove("ga-busy");
    });
  }

  form.addEventListener("submit", function (e) { e.preventDefault(); ask(input.value); });
  Array.prototype.forEach.call(document.querySelectorAll("[data-ga-chip]"), function (b) {
    b.addEventListener("click", function () {
      var q = b.textContent.replace(/\s+/g, " ").trim();
      input.value = q;
      ask(q);
    });
  });
})();
