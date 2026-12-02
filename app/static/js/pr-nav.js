/* ============================================================
   TC Platform — Previous / Next on a purchase request page.
   1. Any page: opening a request (link, clickable row, board card) remembers
      the requests listed beside it, in the order on screen — this tab only.
   2. The request page: Previous / Next step through that list ("3 / 12").
      Opened with no list (bell, email, a link), Next keeps the server's
      fallback: the next request waiting for this user's signature.
   Steps REPLACE the history entry, so Back still returns to the list.
   ============================================================ */
(function () {
  "use strict";

  var KEY = "tc_prnav";
  var RX = /\/procurement\/pr\/(\d+)(?=$|[?#'"])/;
  var t = function (k, f) { var v = window.tcT ? window.tcT(k) : k; return v === k ? f : v; };

  function idOf(el) {
    var s = el.getAttribute("href") || el.getAttribute("data-lv-href") ||
            el.getAttribute("data-href") || el.getAttribute("onclick") || "";
    var m = RX.exec(s);
    return m ? +m[1] : 0;
  }
  var SEL = "a[href],[data-lv-href],[data-href],tr[onclick]";

  function remember(e) {
    if (e.type === "keydown" && e.key !== "Enter") return;
    var hit = e.target.closest && e.target.closest(SEL);
    if (!hit || !idOf(hit) || hit.closest("[data-pr-nav]")) return;
    // The list it sits in: its own table, else every request link on the page.
    var scope = hit.closest("table") || document, ids = [];
    scope.querySelectorAll(SEL).forEach(function (n) {
      var id = idOf(n);
      if (id && ids.indexOf(id) < 0) ids.push(id);
    });
    try {
      if (ids.length > 1) sessionStorage.setItem(KEY, JSON.stringify(ids.slice(0, 2000)));
      else sessionStorage.removeItem(KEY);
    } catch (err) { /* private mode: the server fallback still works */ }
  }
  // Capture: runs before a row's own onclick navigates away.
  document.addEventListener("click", remember, true);
  document.addEventListener("keydown", remember, true);

  var nav = document.querySelector("[data-pr-nav]");
  if (!nav) return;
  nav.setAttribute("aria-label", t("proc.nav.label", "Move between requests"));
  var cur = +nav.getAttribute("data-pr-nav"), ids = [];
  try { ids = JSON.parse(sessionStorage.getItem(KEY) || "[]") || []; } catch (err) { ids = []; }
  var i = ids.indexOf(cur), url = function (id) { return nav.getAttribute("data-pr-url").replace(/0$/, id); };
  var prev = nav.querySelector("[data-pr-prev]"), next = nav.querySelector("[data-pr-next]"),
      pos = nav.querySelector("[data-pr-pos]");
  if (i >= 0) {
    pos.textContent = (i + 1) + " / " + ids.length;
    pos.hidden = false;
    if (i > 0) { prev.href = url(ids[i - 1]); prev.hidden = false; }
    if (i < ids.length - 1) {
      next.href = url(ids[i + 1]);
      var lab = next.querySelector("[data-i18n]");
      lab.setAttribute("data-i18n", "proc.nav.next");
      lab.textContent = t("proc.nav.next", "Next");
    } else next.hidden = true;     // end of the list
  }
  nav.addEventListener("click", function (e) {
    var a = e.target.closest("a[href]");
    if (!a || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    location.replace(a.href);
  });
})();
