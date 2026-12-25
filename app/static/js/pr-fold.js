/* The folding sections of the request page (details.fold in detail.html).
   They work without this file; it adds: a link or a form error inside a closed
   section opens it, "Expand all", what the reader opened stays open on the next
   request, and paper prints everything. */
(function () {
  var KEY = 'tc.prfold', all = document.querySelectorAll('details.fold'), mine = {};
  if (!all.length) return;
  try { mine = JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) {}

  // Only "open" is remembered: a section shut on one request may be the one to read on the next.
  all.forEach(function (d) {
    var k = d.dataset.fold;
    if (!k) return;
    if (mine[k]) d.open = true;
    d.firstElementChild.addEventListener('click', function (e) {
      if (e.target.closest('a, button')) return;
      if (d.open) delete mine[k]; else mine[k] = 1;      // the click comes before the toggle
      try { localStorage.setItem(KEY, JSON.stringify(mine)); } catch (err) {}
    });
  });

  // Everything around an element, and what it holds: the form a link names (#qtAdd,
  // #qtEdit<id>), the fold right inside a section (#qtItems, #porev).
  function reveal(el) {
    if (!el) return false;
    var was = false, d = el.matches('details') ? el : el.querySelector(el.matches('tr') ? 'details' : ':scope > details.fold') || el;
    for (d = d.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) {
      if (!d.open) { d.open = true; was = true; }
    }
    return was;
  }
  function byHash(h) {
    try { return h && h.length > 1 ? document.getElementById(decodeURIComponent(h.slice(1))) : null; } catch (e) { return null; }
  }
  function land() { var el = byHash(location.hash); if (reveal(el)) el.scrollIntoView(); }
  land();
  window.addEventListener('hashchange', land);
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest("a[href^='#']");
    if (a) reveal(byHash(a.getAttribute('href')));
  });
  document.addEventListener('invalid', function (e) { if (e.target.closest('.content')) reveal(e.target); }, true);

  // Tables measured while shut have no width: let them measure again.
  document.addEventListener('toggle', function (e) {
    if (e.target.open && e.target.matches('details.fold')) window.dispatchEvent(new Event('resize'));
    label();
  }, true);

  var btn = document.querySelector('[data-fold-all]');
  function anyShut() { return Array.prototype.some.call(all, function (d) { return !d.open; }); }
  function label() { if (btn) btn.classList.toggle('is-all', !anyShut()); }
  if (btn) {
    btn.hidden = false; label();
    btn.addEventListener('click', function () {
      var open = anyShut();
      all.forEach(function (d) { d.open = open; });
    });
  }

  var shut = [];
  window.addEventListener('beforeprint', function () {
    shut = Array.prototype.filter.call(all, function (d) { return d.dataset.fold && !d.open; });
    shut.forEach(function (d) { d.open = true; });
  });
  window.addEventListener('afterprint', function () { shut.forEach(function (d) { d.open = false; }); shut = []; });
})();
