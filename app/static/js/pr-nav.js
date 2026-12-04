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

  function save(to, ids) {
    try {
      if (ids && ids.length > 1) sessionStorage.setItem(KEY, JSON.stringify({ to: to, ids: ids }));
      else sessionStorage.removeItem(KEY);
    } catch (err) { /* private mode: the server fallback still works */ }
  }
  function remember(e) {
    if (e.type === "keydown" && e.key !== "Enter") return;
    var hit = e.target.closest && e.target.closest(SEL);
    var to = hit && idOf(hit);
    if (!to || hit.closest("[data-pr-nav]")) return;
    // The page's own content only: the bell, search and menus are not a list
    // (Next then means "next waiting for me").
    var main = document.querySelector("main.content");
    if (!main || !main.contains(hit)) { save(to, null); return; }
    // The list it sits in: its own table, its own board column, else the page.
    // (A board keeps its original table hidden: scoping to the column skips it.)
    var scope = hit.closest("table") || hit.closest(".lv-col") || main, ids = [];
    scope.querySelectorAll(SEL).forEach(function (n) {
      if (n.closest("[hidden]") && !hit.closest("[hidden]")) return;
      var id = idOf(n);
      if (id && ids.indexOf(id) < 0) ids.push(id);
    });
    save(to, ids.slice(0, 2000));
  }
  // Capture: runs before a row's own onclick navigates away.
  document.addEventListener("click", remember, true);
  document.addEventListener("keydown", remember, true);

  var nav = document.querySelector("[data-pr-nav]");
  if (!nav) return;
  nav.setAttribute("aria-label", t("proc.nav.label", "Move between requests"));
  // The list belongs to the click that opened THIS request, then to this history
  // entry (reload / Back / Forward keep it). A request reached any other way —
  // a push notification, a typed link — finds no list and falls back to the server.
  var cur = +nav.getAttribute("data-pr-nav"), st = history.state, ids = (st && st.prnav) || null;
  if (!ids) {
    try {
      var saved = JSON.parse(sessionStorage.getItem(KEY) || "null");
      sessionStorage.removeItem(KEY);
      if (saved && saved.to === cur && Array.isArray(saved.ids)) {
        ids = saved.ids;
        history.replaceState(Object.assign({}, st && typeof st === "object" ? st : {}, { prnav: ids }), "");
      }
    } catch (err) { /* storage blocked: no list */ }
  }
  ids = ids || [];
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
    var m = RX.exec(a.getAttribute("href"));
    if (m) save(+m[1], ids);     // the next request keeps the same list
    location.replace(a.href);
  });

  // The request page's More menu (<details class="pr-more">): shut it on a click
  // outside, on Escape, and once one of its items is chosen.
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details.pr-more[open]").forEach(function (d) {
      if (!d.contains(e.target) || e.target.closest(".pr-more-pop [role=menuitem], .pr-more-pop a")) d.open = false;
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    document.querySelectorAll("details.pr-more[open]").forEach(function (d) {
      d.open = false;
      var s = d.querySelector("summary");
      if (s) s.focus();
    });
  });
})();
