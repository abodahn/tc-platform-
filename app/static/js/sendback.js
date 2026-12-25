/* Send-backs over the approval ladder: one arc per route, drawn from the list
   under it (_sendbacks.html), then played in order, a small document travelling
   from the sender back to whoever it went to. Drawn complete first, so nothing
   depends on the animation running. */
(function () {
  var box = document.querySelector('[data-sbk]'), log = document.getElementById('prSendBacks');
  if (!box || !log) return;
  var inner = box.querySelector('.sbk-in'), steps = inner.querySelectorAll('.stepper > .step');
  var NS = 'http://www.w3.org/2000/svg', LANE = 26, FIRST = 34;
  var still = window.matchMedia('(prefers-reduced-motion: reduce)');
  var play = log.querySelector('[data-sbk-play]'), run = 0, playing = false, arcs = [], plays = [], doc, svg;

  function el(tag, cls, parent) {
    var e = document.createElementNS(NS, tag);
    if (cls) e.setAttribute('class', cls);
    return parent.appendChild(e);
  }

  // One arc per route (1 and 4 both CFO -> Procurement share it); shorter routes sit lower.
  var byRoute = {};
  log.querySelectorAll('li[data-from]').forEach(function (li) {
    var f = +li.dataset.from, t = +li.dataset.to, key = f + '>' + t;
    if (!steps[f] || !steps[t]) return;
    var a = byRoute[key];
    if (!a) arcs.push(a = byRoute[key] = { from: f, to: t, nums: [], live: false });
    a.nums.push(li.dataset.n);
    a.live = a.live || li.classList.contains('is-live');
    plays.push(a);
  });
  if (!arcs.length) return;
  var lanes = [];
  arcs.slice().sort(function (a, b) { return (a.from - a.to) - (b.from - b.to); }).forEach(function (a) {
    var n = 0;
    while ((lanes[n] || []).some(function (o) { return a.to < o.from && o.to < a.from; })) n++;
    (lanes[n] = lanes[n] || []).push(a);
    a.lane = n;
  });
  var height = FIRST + LANE * (lanes.length - 1) + 22;

  function draw() {
    var column = window.matchMedia('(max-width: 640px)').matches;
    inner.style.setProperty('--sbk-h', (column ? height - 12 : height) + 'px');
    if (svg) svg.remove();
    svg = el('svg', 'sbk-svg', inner);
    svg.setAttribute('aria-hidden', 'true');
    var o = inner.getBoundingClientRect(), rtl = getComputedStyle(inner).direction === 'rtl';
    function dot(i) {
      var r = steps[i].querySelector('.dot').getBoundingClientRect();
      return { x: r.left - o.left + r.width / 2, y: r.top - o.top + r.height / 2, r: r.width / 2 };
    }
    arcs.forEach(function (a) {
      var p = dot(a.from), q = dot(a.to), h = FIRST + LANE * a.lane, d, bx, by, tip;
      if (column) {
        var s = rtl ? 1 : -1, x1 = p.x + s * (p.r + 3), x2 = q.x + s * (q.r + 7), c = s * (h - 10) * 4 / 3;
        d = 'M' + x1 + ' ' + p.y + ' C' + (x1 + c) + ' ' + p.y + ' ' + (x2 + c) + ' ' + q.y + ' ' + x2 + ' ' + q.y;
        bx = (x1 + x2) / 2 + s * (h - 10); by = (p.y + q.y) / 2;
        tip = 'M' + (x2 - s * 5) + ' ' + q.y + ' l' + s * 8 + ' -5 v10 z';
      } else {
        var y1 = p.y - p.r - 3, y2 = q.y - q.r - 7;
        d = 'M' + p.x + ' ' + y1 + ' C' + p.x + ' ' + (y1 - h * 4 / 3) + ' ' + q.x + ' ' + (y2 - h * 4 / 3) + ' ' + q.x + ' ' + y2;
        bx = (p.x + q.x) / 2; by = (y1 + y2) / 2 - h;
        tip = 'M' + q.x + ' ' + (y2 + 5) + ' l-5 -8 h10 z';
      }
      var g = a.g = el('g', 'sbk-arc' + (a.live ? ' is-live' : ''), svg);
      a.line = el('path', 'sbk-line', g); a.line.setAttribute('d', d);
      a.len = a.line.getTotalLength();
      el('path', 'sbk-tip', g).setAttribute('d', tip);
      a.d = [bx, by];
    });
    // numbers in a layer of their own: no other arc runs across them
    arcs.forEach(function (a) {
      var bx = a.d[0], by = a.d[1];
      a.b = el('g', a.g.getAttribute('class'), svg);
      // beside a column the numbers stack, or a long list runs off the phone
      var b = el('g', 'sbk-badge', a.b), rows = column ? a.nums : [a.nums.join(' · ')];
      var w = Math.max(22, Math.max.apply(null, rows.map(function (s) { return s.length; })) * 7 + 12);
      var hh = 22 + 15 * (rows.length - 1), rc = el('rect', '', b);
      rc.setAttribute('x', bx - w / 2); rc.setAttribute('y', by - hh / 2);
      rc.setAttribute('width', w); rc.setAttribute('height', hh); rc.setAttribute('rx', 11);
      rows.forEach(function (s, i) {
        var t = el('text', '', b); t.setAttribute('x', bx); t.setAttribute('y', by - hh / 2 + 11 + 15 * i); t.textContent = s;
      });
    });
    doc = el('g', 'sbk-doc', svg);
    var r = el('rect', '', doc);
    r.setAttribute('x', -8); r.setAttribute('y', -10); r.setAttribute('width', 16); r.setAttribute('height', 20); r.setAttribute('rx', 3);
    el('path', '', doc).setAttribute('d', 'M-4 -4h8M-4 0h8M-4 4h5');
  }

  function mark(a, on) { [a.g, a.b].forEach(function (g) { g.classList.remove('is-wait', 'is-run'); if (on) g.classList.add(on); }); }

  function rest() { arcs.forEach(function (a) { mark(a); a.line.style.strokeDasharray = ''; }); }

  function go() {
    var me = ++run, i = 0, seen = [];
    rest(); doc.classList.remove('is-on');
    if (still.matches) return;
    playing = true;
    arcs.forEach(function (a) { mark(a, 'is-wait'); });
    (function next() {
      if (me !== run) return;
      if (i >= plays.length) { doc.classList.remove('is-on'); playing = false; return; }
      var a = plays[i++], first = seen.indexOf(a) < 0, t0 = null, ms = 900 + 90 * (a.from - a.to);
      if (first) { seen.push(a); mark(a, 'is-run'); }
      requestAnimationFrame(function frame(now) {
        if (me !== run) return;
        t0 = t0 === null ? now : t0;
        var k = Math.min(1, (now - t0) / ms), e = k < .5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2;
        var p = a.line.getPointAtLength(a.len * e);
        if (first) a.line.style.strokeDasharray = (a.len * e) + ' ' + a.len;
        doc.setAttribute('transform', 'translate(' + p.x + ' ' + p.y + ')');
        doc.classList.add('is-on');
        if (k < 1) return requestAnimationFrame(frame);
        a.line.style.strokeDasharray = '';
        mark(a);
        var hit = steps[a.to];
        hit.classList.remove('sbk-hit'); void hit.offsetWidth; hit.classList.add('sbk-hit');
        setTimeout(next, 420);
      });
    })();
  }

  draw();
  if (!still.matches) { play.hidden = false; play.addEventListener('click', function () {
    box.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); go(); }); }
  // a resize, a language change or a late font moves the dots: redraw, and start over if it was playing
  var redraw = function () { var on = playing; run++; draw(); if (on) go(); }, w = -1;
  if ('ResizeObserver' in window) new ResizeObserver(function () {
    if (Math.abs(steps[0].parentNode.offsetWidth + steps[0].parentNode.offsetHeight - w) < 1) return;
    if (w >= 0) redraw();
    w = steps[0].parentNode.offsetWidth + steps[0].parentNode.offsetHeight;
  }).observe(steps[0].parentNode);
  document.addEventListener('tc:i18n', function () { requestAnimationFrame(redraw); });
  if ('IntersectionObserver' in window) {
    var io = new IntersectionObserver(function (es) {
      if (es[0].isIntersecting) { io.disconnect(); go(); }
    }, { threshold: .6 });
    io.observe(box);
  }
})();
