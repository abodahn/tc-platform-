/* Typed text in the reader's language (app/ut). Every [data-ut] span holds text a
   person typed; it is shown translated into this page's language, with a small
   "Original" toggle. Cached translations arrive already rendered (class is-tx);
   the rest are fetched here in one batch and cached server-side for everyone.
   Dynamic content (chat bubbles) is picked up by a MutationObserver. */
(function () {
  "use strict";
  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var memo = new Map();          // lang|text -> translation ("" = same, nothing to show)
  var LBL = {
    tx: { en: "Translated", ar: "مترجم", tr: "Çevrildi" },
    orig: { en: "Original", ar: "الأصل", tr: "Orijinal" },
    show_orig: { en: "Translated — tap to show the original", ar: "مترجم — اضغط لعرض الأصل", tr: "Çevrildi — orijinali göstermek için dokunun" },
    show_tx: { en: "Original — tap to show the translation", ar: "الأصل — اضغط لعرض الترجمة", tr: "Orijinal — çeviriyi göstermek için dokunun" }
  };
  var GLOBE = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.7 3.8 5.7 3.8 9s-1.3 6.3-3.8 9c-2.5-2.7-3.8-5.7-3.8-9S9.5 5.7 12 3z"/></svg>';
  var AR = /[؀-ۿ]/g, LETTER = /\p{L}/gu, TR_ONLY = /[ğĞışŞİ]/, CODE = /\S*\d\S*/g;

  function lang() {
    var l = document.documentElement.lang || "en";
    return l === "ar" || l === "tr" ? l : "en";
  }
  function label(k) {
    var key = "ut." + { tx: "translated", orig: "original", show_orig: "show_original", show_tx: "show_translation" }[k];
    var v = window.tcT ? window.tcT(key) : "";
    return v && v !== key ? v : LBL[k][lang()];
  }
  // mirror of app/ut/core.needs(): skip what is plainly already this language
  function needs(t, l) {
    t = (t || "").trim();
    if (!t || t.length > 2000) return false;
    var letters = (t.replace(CODE, " ").match(LETTER) || []).length;
    if (!letters) return false;
    var ar = (t.match(AR) || []).length / letters;
    if (l === "ar") return ar < 0.5;
    if (ar >= 0.2) return true;
    if (l === "tr") return !TR_ONLY.test(t);
    return true;
  }

  // The chip says what the reader is looking at (Translated / Original); a tap flips it.
  function paint(b, translated) {
    b.classList.toggle("is-orig", !translated);
    b.innerHTML = GLOBE;
    var t = document.createElement("span");
    t.textContent = label(translated ? "tx" : "orig");
    b.appendChild(t);
    b.title = label(translated ? "show_orig" : "show_tx");
    b.setAttribute("aria-label", b.title);
  }
  function addToggle(el) {
    var n = el.nextElementSibling;
    if (n && n.classList.contains("ut-tg")) return;
    var b = document.createElement("button");
    b.type = "button";
    b.className = "ut-tg";
    paint(b, true);
    el.after(b);
  }
  // one delegated handler: also works on rows the table views clone (board / grouped / preview)
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest(".ut-tg");
    if (!b) return;
    e.preventDefault(); e.stopPropagation();       // inside links / clickable rows: do not navigate
    var el = b.previousElementSibling;
    if (!el || !el.hasAttribute("data-ut") || !el.hasAttribute("data-ut-alt")) return;
    var showingTx = el.classList.contains("is-tx");
    var other = el.getAttribute("data-ut-alt");
    el.setAttribute("data-ut-alt", el.textContent);
    el.textContent = other;
    el.classList.toggle("is-tx", !showingTx);
    paint(b, !showingTx);
  }, true);

  function apply(el, tx) {
    el.setAttribute("data-ut-alt", el.textContent);     // the original
    el.textContent = tx;
    el.classList.add("is-tx");
    addToggle(el);
  }

  var queue = [], timer = null;
  function scan(root) {
    var l = lang();
    (root.querySelectorAll ? root : document).querySelectorAll("[data-ut]:not([data-ut-seen])").forEach(function (el) {
      el.setAttribute("data-ut-seen", "1");
      if (!el.hasAttribute("dir")) el.setAttribute("dir", "auto");   // the original may be the other script
      if (el.classList.contains("is-tx")) {               // server already translated it
        el.setAttribute("data-ut-alt", el.getAttribute("data-ut-orig") || "");
        addToggle(el);
        return;
      }
      var t = el.textContent;
      if (!needs(t, l)) return;
      var k = l + "|" + t;
      if (memo.has(k)) { if (memo.get(k)) apply(el, memo.get(k)); return; }
      queue.push(el);
    });
    if (queue.length && !timer) timer = setTimeout(flush, 30);
  }

  function flush() {
    timer = null;
    var l = lang(), batch = [], texts = [], chars = 0;
    while (queue.length && texts.length < 40) {
      var el = queue[0], t = el.textContent;
      if (texts.indexOf(t) < 0) {
        if (chars + t.length > 16000 && texts.length) break;
        texts.push(t); chars += t.length;
      }
      batch.push(queue.shift());
    }
    if (!texts.length) return;
    batch.forEach(function (el) { el.classList.add("is-pending"); });
    fetch("/api/ut", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
      body: JSON.stringify({ lang: l, texts: texts })
    }).then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; })
      .then(function (res) {
        var out = (res && res.ok && res.out) || [];
        texts.forEach(function (t, i) { if (res && res.ok) memo.set(l + "|" + t, out[i] || ""); });
        batch.forEach(function (el) {
          el.classList.remove("is-pending");
          var i = texts.indexOf(el.textContent);
          if (i >= 0 && out[i]) apply(el, out[i]);
        });
        if (queue.length) flush();
      });
  }

  function start() {
    scan(document);
    new MutationObserver(function (muts) {
      for (var i = 0; i < muts.length; i++) {
        if (muts[i].addedNodes.length) { scan(document); return; }
      }
    }).observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
