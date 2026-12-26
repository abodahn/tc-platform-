/* Live monitor (/admin/live). Asks /admin/live/poll every 3 s while the page is
   visible and plays what came back DELAY ms late, at the moment each thing really
   happened, so beats, feed lines and people moving are not bunched every 3 s.
   Every name and message is set with textContent, never as HTML. */
(function () {
  "use strict";
  var root = document.getElementById("live");
  if (!root) return;
  var POLL = 3000, DELAY = 3600, SPAN = 12000, SLOW = 1500, FEED_ROWS = 120, FIRST_ROWS = window.innerWidth < 768 ? 8 : 12;
  var calm = window.matchMedia("(prefers-reduced-motion: reduce)");
  var EASE = "cubic-bezier(.22,1,.36,1)";
  var $ = function (id) { return document.getElementById(id); };
  var rtl = function () { return document.documentElement.dir === "rtl"; };
  var lang = function () { return document.documentElement.lang || "en"; };

  function tt(k, v) {
    var s = window.tcT ? window.tcT(k) : k;
    return s.replace(/\{(\w+)\}/g, function (m, n) { return v && v[n] != null ? v[n] : m; });
  }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function icon(name) {
    var s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    s.setAttribute("class", "ico");
    s.setAttribute("aria-hidden", "true");
    var u = document.createElementNS("http://www.w3.org/2000/svg", "use");
    u.setAttribute("href", "#i-" + name);
    s.appendChild(u);
    return s;
  }
  function initials(name) {
    var p = String(name || "?").trim().split(/\s+/);
    return ((p[0] || "?").charAt(0) + (p.length > 1 ? p[p.length - 1].charAt(0) : "")).toUpperCase();
  }
  function avatar(name) { var a = el("span", "lv-av", initials(name)); a.setAttribute("aria-hidden", "true"); return a; }
  function ago(sec) {
    if (sec < 10) return tt("live.t.now");
    if (sec < 60) return tt("live.t.s", { n: Math.floor(sec) });
    if (sec < 3600) return tt("live.t.m", { n: Math.floor(sec / 60) });
    if (sec < 86400) return tt("live.t.h", { n: Math.floor(sec / 3600) });
    return tt("live.t.d", { n: Math.floor(sec / 86400) });
  }
  function mins(m) { return m < 60 ? tt("live.t.m", { n: m }) : tt("live.t.h", { n: Math.floor(m / 60) }) + (m % 60 ? " " + tt("live.t.m", { n: m % 60 }) : ""); }
  function when(t, o) {
    o.timeZone = root.dataset.tz;
    o.numberingSystem = "latn";
    return new Intl.DateTimeFormat(lang() === "ar" ? "ar-EG" : lang() === "tr" ? "tr-TR" : "en-GB", o).format(new Date(t * 1000));
  }
  function clock(t) { return when(t, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }); }
  function dayName(iso, o) { return when(Date.parse(iso + "T10:00:00Z") / 1000, o || { weekday: "short", day: "numeric" }); }
  function roll(node, to) {                                  // a number that counts to its new value
    var from = parseInt(node.textContent, 10) || 0, t0 = performance.now();
    if (from === to || calm.matches) { node.textContent = to; return; }
    var run = node._run = {};
    (function step(now) {
      if (node._run !== run) return;
      var p = Math.min(1, (now - t0) / 500);
      node.textContent = Math.round(from + (to - from) * (1 - Math.pow(1 - p, 3)));
      if (p < 1) requestAnimationFrame(step);
    })(t0);
  }
  function get(url, wait) {                                  // a server that hangs is a server that is away
    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" },
                        signal: AbortSignal.timeout ? AbortSignal.timeout(wait || 30000) : undefined }).then(function (r) {
      if (r.redirected || r.status === 401 || r.status === 403) location.reload();      // signed out: the page asks to sign in
      if (!r.ok || r.redirected) throw new Error("http " + r.status);
      return r.json();
    });
  }

  /* what a page or record is called, and where it opens */
  var names = {};
  var PLACE = { pr: "/procurement/pr/", tk: "/maintenance/tickets/", mc: "/maintenance/machines/" };
  function pageText(p, r) { return r ? names[r] || r : tt(p || "live.do.in"); }      // signed in, no page yet
  function pageNode(p, r) {
    if (!r) return el("bdi", "", pageText(p, r));
    var a = el("a", "", pageText(p, r)), i = r.indexOf(":");
    a.href = PLACE[r.slice(0, i)] + r.slice(i + 1);
    a.dir = "ltr";
    return a;
  }

  /* ------------------------------------------------------------ the pulse */
  var cv = $("lvEcg"), cx = cv.getContext("2d"), heart = $("lvHeart");
  var beats = [], lost = false, lastThump = 0;               // beats: {t (when it plays), h, c}
  var COLOR = { ok: "#34d399", slow: "#fbbf24", bad: "#ff5a6e", off: "#5b6374" };

  function addBeat(t, ms, bad) {
    // log scale: 30 ms and 3 s must both be readable
    var h = Math.min(1, Math.max(.28, Math.log10(Math.max(ms, 10) / 10) / 2.6));
    beats.push({ t: t, h: bad ? 1 : h, c: bad ? "bad" : ms >= SLOW ? "slow" : "ok", big: true });
  }
  function wave(dt, b) {                                     // one heartbeat around its moment, dt in ms
    if (!b.big) return Math.abs(dt) < 130 ? .07 * Math.cos(dt / 130 * Math.PI / 2) : 0;   // the server is there
    var x = dt / 62, g = function (c, w) { return Math.exp(-(x - c) * (x - c) / w); };
    return b.h * (g(0, .12) - .26 * g(-.75, .1) - .38 * g(.8, .16) + .14 * g(3, .9) + .08 * g(-2.6, .5));
  }
  function size() {
    var d = Math.min(2, window.devicePixelRatio || 1), r = cv.getBoundingClientRect();
    var w = Math.round(r.width * d), h = Math.round(r.height * d);
    if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
    cx.setTransform(d, 0, 0, d, 0, 0);
    return { w: r.width, h: r.height };
  }
  function draw() {
    var s = size(), now = Date.now(), pad = 14, W = s.w - pad, base = s.h * .68, amp = s.h * .56;
    if (W < 20) return;
    cx.clearRect(0, 0, s.w, s.h);
    if (rtl()) { cx.translate(s.w, 0); cx.scale(-1, 1); }    // time runs with the text
    beats = beats.filter(function (b) { return b.t > now - SPAN - 400; });
    var on = beats.filter(function (b) { return b.t < now + 400; }), px = SPAN / W, n = Math.ceil(W / 1.5) + 1;
    var ys = new Float32Array(n), col = new Array(n);
    on.forEach(function (b) {
      var mid = (W - (now - b.t) / px) / 1.5, r = 300 / px / 1.5;
      for (var i = Math.max(0, Math.floor(mid - r)); i < Math.min(n, mid + r); i++) {
        ys[i] += wave((i - mid) * 1.5 * px, b);
        if (b.c !== "ok" && Math.abs(i - mid) < r * .5) col[i] = b.c;
      }
    });
    cx.lineWidth = 2; cx.lineJoin = "round"; cx.lineCap = "round";
    var i = 0, y = function (k) { return base - Math.max(-.45, Math.min(1.15, ys[k])) * amp; };
    while (i < n - 1) {                                      // one path per stretch of one colour, fading into the past
      var c = col[i], j = i;
      cx.beginPath(); cx.moveTo(i * 1.5, y(i));
      while (j < n - 1 && col[j] === c && j - i < 60) { j++; cx.lineTo(j * 1.5, y(j)); }
      cx.strokeStyle = COLOR[lost ? "off" : c || "ok"];
      cx.globalAlpha = .12 + .88 * Math.pow(j / n, 1.4);
      cx.stroke();
      i = j;
    }
    cx.globalAlpha = 1;
    cx.fillStyle = COLOR[lost ? "off" : col[n - 1] || "ok"];
    cx.beginPath(); cx.arc(W, y(n - 1), 4, 0, 7); cx.fill();
    cx.globalAlpha = .25;
    cx.beginPath(); cx.arc(W, y(n - 1), 9, 0, 7); cx.fill();
    cx.globalAlpha = 1;
    on.forEach(function (b) {
      if (b.big && !b.done && b.t <= now) {
        b.done = true;
        if (now - lastThump > 260 && now - b.t < 400 && !calm.matches) {
          lastThump = now;
          heart.animate([{ transform: "scale(1)" }, { transform: "scale(1.2)", offset: .25 }, { transform: "scale(1)" }],
                        { duration: 340, easing: EASE });
        }
      }
    });
  }
  function loop() {
    if (document.visibilityState === "visible" && !calm.matches) draw();
    requestAnimationFrame(loop);
  }

  function vitals(d) {
    var s = d.sys, set = function (id, text, state) { var n = $(id); n.textContent = text; n.className = state || ""; };
    var ms = function (v) { return v == null ? "–" : v < 1000 ? Math.round(v) + " ms" : (v / 1000).toFixed(1) + " s"; };
    set("rRpm", s.rpm);
    set("rMs", ms(s.ms), s.ms >= SLOW ? "warn" : "");
    set("rSlow", ms(s.slowest), s.slowest >= 5000 ? "warn" : "");
    set("rDb", s.db == null ? "✕" : ms(s.db), s.db == null ? "bad" : s.db >= 300 ? "warn" : "");
    set("rErr", s.errors, s.errors ? "bad" : "");
    set("rUp", ago(d.now - d.boot));
    $("rMemBox").hidden = s.mem == null;
    set("rMem", s.mem + " MB");
    ["rMs", "rSlow", "rDb", "rMem"].forEach(function (id) { $(id).dir = "ltr"; $(id).style.textAlign = "start"; });
    var v = s.db == null ? ["bad", "live.st.db"] : s.errors ? [s.errors >= 5 ? "bad" : "warn", "live.st.err"]
      : s.ms >= SLOW ? ["warn", "live.st.slow"] : s.maint ? ["warn", "live.st.maint"] : ["ok", "live.st.ok"];
    $("lvPulse").dataset.state = v[0];
    say($("lvVerdict"), tt(v[1], { n: s.errors }));
  }
  function say(node, text) { if (node.textContent !== text) node.textContent = text; }   // role=status speaks only on change

  /* ------------------------------------------------- rooms and the people in them */
  var folk = {}, first = true, online = "";                               // username -> {node, room, x (last data)}
  var roomEl = {};
  root.querySelectorAll(".lv-room").forEach(function (r) { roomEl[r.dataset.room] = r; });

  function chip(p) {
    var b = el("button", "lv-p");
    b.type = "button";
    b.appendChild(avatar(p.name));
    b.appendChild(el("b", "", p.name));
    b.appendChild(el("small"));
    b.addEventListener("click", function () { openPerson(p.u); });
    return b;
  }
  function paintChip(f) {
    var p = f.x, place = pageText(p.p, p.r);
    f.node.classList.toggle("idle", p.idle);
    if (!f.saying) f.node.lastChild.textContent = p.idle ? tt("live.idle") : place;
    f.node.title = p.name + " · " + p.role + "\n" + place + " · " + ago(Date.now() / 1000 - p.at) + "\n" + tt("live.dv." + p.d);
  }
  function fly(node, from, walk) {                           // walking to the next room, or making space for somebody
    var to = node.getBoundingClientRect(), dx = from.left - to.left, dy = from.top - to.top;
    if (calm.matches || (!dx && !dy)) return;
    if (!walk) { node.animate([{ transform: "translate(" + dx + "px," + dy + "px)" }, { transform: "none" }], { duration: 320, easing: EASE }); return; }
    var up = Math.min(46, Math.hypot(dx, dy) * .16);
    node.style.zIndex = 5; node.style.position = "relative";
    node.animate([
      { transform: "translate(" + dx + "px," + dy + "px) scale(1)" },
      { transform: "translate(" + dx * .45 + "px," + (dy * .45 - up) + "px) scale(1.1)", offset: .45 },
      { transform: "none" }], { duration: 900, easing: EASE }).onfinish = function () { node.style.zIndex = ""; node.style.position = ""; };
  }
  function heat(room) {
    var r = roomEl[room];
    if (first || !r) return;
    r.classList.add("hot");
    setTimeout(function () { r.classList.remove("hot"); }, 350);
  }
  function people(list) {
    var seen = {}, boxes = {};
    // measure everybody before anything moves
    Object.keys(folk).forEach(function (u) { boxes[u] = folk[u].node.getBoundingClientRect(); });
    list.forEach(function (p) {
      seen[p.u] = true;
      var f = folk[p.u], room = roomEl[p.room] ? p.room : "home";
      if (!f) f = folk[p.u] = { node: chip(p) };
      if (f.room !== room) {
        var came = f.room;
        f.room = room;
        roomEl[room].querySelector(".lv-folk").appendChild(f.node);
        heat(room);
        if (!came && !first && !calm.matches) f.node.animate([{ opacity: 0, transform: "scale(.6)" }, { opacity: 1, transform: "none" }], { duration: 420, easing: EASE });
        f.moved = !!came;
      }
      f.x = p;
      paintChip(f);
    });
    Object.keys(folk).forEach(function (u) {
      if (seen[u]) return;
      var node = folk[u].node;
      delete folk[u];
      if (calm.matches) { node.remove(); return; }
      node.animate([{ opacity: 1 }, { opacity: 0, transform: "scale(.7)" }], { duration: 260, easing: EASE, fill: "forwards" })
        .onfinish = function () { node.remove(); counts(); };
    });
    counts();
    Object.keys(folk).forEach(function (u) {
      if (boxes[u]) fly(folk[u].node, boxes[u], folk[u].moved);
      folk[u].moved = false;
    });
    var idle = list.filter(function (p) { return p.idle; }).length;
    var who = list.map(function (p) { return p.u + p.idle; }).join();
    if (who !== online) { online = who; rows(); }              // who is on changed: the table's order too
    roll($("lvOnline"), list.length);
    $("lvSplit").textContent = list.length ? tt("live.online_split", { a: list.length - idle, i: idle }) : "";
    first = false;
  }
  function counts() {
    Object.keys(roomEl).forEach(function (k) {
      var n = Object.keys(folk).filter(function (u) { return folk[u].room === k; }).length, b = roomEl[k].querySelector(".lv-n");
      roomEl[k].classList.toggle("has", n > 0);
      b.hidden = !n;
      b.textContent = n;
    });
  }
  function speak(e) {                                        // the action shows on the person for a moment
    var f = folk[e.u];
    if (!f || e.k === "view" || e.k === "in" || e.k === "out") return;
    clearTimeout(f.saying);
    f.node.lastChild.textContent = did(e);
    f.node.classList.remove("say", "bad");
    void f.node.offsetWidth;                                 // restart the ring
    f.node.classList.add("say");
    f.node.classList.toggle("bad", e.k !== "do");
    f.saying = setTimeout(function () { f.saying = 0; f.node.classList.remove("say", "bad"); paintChip(f); }, 4500);
    heat(f.room);
  }

  /* -------------------------------------------------------------- the feed */
  var ICON = { view: "eye", "do": "check", no: "x", err: "alert", "in": "user", out: "logout", fail: "shield", lock: "shield" };
  var feed = $("lvFeed"), lines = [];

  function did(e) { return (e.k === "no" && e.a !== "live.do.denied" ? tt("live.k.no") + ": " : "") + tt(e.a); }
  function what(e) {
    var w = el("div", "lv-what");
    w.appendChild(document.createTextNode((e.k === "view" ? tt("live.k.view") : did(e)) + " "));
    if (e.p && !(e.k !== "view" && !e.r && e.p.indexOf("live.room.") === 0)) {
      if (e.k !== "view" && !e.r) w.appendChild(document.createTextNode("· "));
      w.appendChild(pageNode(e.p, e.r));
    }
    if (e.k === "err" && e.n) {
      var a = el("a", "", e.n);
      a.href = "/admin/errors?code=" + encodeURIComponent(e.n);
      w.appendChild(document.createTextNode(" "));
      w.appendChild(a);
    } else if (e.n) {
      var q = el("q", "", tt(e.n));
      q.dir = "auto";
      w.appendChild(q);
    }
    return w;
  }
  function line(e) {
    var li = el("li", "k-" + e.k), k = el("span", "lv-k");
    k.appendChild(icon(ICON[e.k] || "pulse"));
    li.appendChild(k);
    var who = el(e.u ? "button" : "span", "lv-name");
    who.appendChild(el("bdi", "", e.name || tt("live.unknown")));
    if (e.u) { who.type = "button"; who.addEventListener("click", function () { openPerson(e.u); }); }
    li.appendChild(who);
    var t = el("time", "", clock(e.t));
    t.title = when(e.t, { dateStyle: "medium", timeStyle: "medium" });
    li.appendChild(t);
    li.appendChild(what(e));
    return li;
  }
  function fits(e) {
    var f = feed.dataset.show;
    return f === "all" || (f === "do" ? e.k === "do" : f === "in" ? e.k === "in" || e.k === "out" : /^(no|err|fail|lock)$/.test(e.k));
  }
  function push(e, quiet) {
    lines.push(e);
    if (lines.length > FEED_ROWS) lines.shift();
    var li = line(e), box = feed.parentNode, read = box.scrollTop > 30;
    feed.insertBefore(li, feed.firstChild);
    while (feed.children.length > FEED_ROWS) feed.lastChild.remove();
    noneLine();
    if (quiet || !fits(e)) return;
    var h = li.offsetHeight;
    if (read) { box.scrollTop += h; return; }                // somebody is reading further down: do not move the text
    if (calm.matches) return;
    feed.animate([{ transform: "translateY(" + -h + "px)" }, { transform: "none" }], { duration: 380, easing: EASE });
    li.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 380 });
  }
  function noneLine() {
    var any = lines.some(fits), n = $("lvFeedNone");
    n.hidden = any;
    n.setAttribute("data-i18n", lines.length ? "live.feed_none" : "live.feed_empty");
    n.textContent = tt(n.getAttribute("data-i18n"));
  }
  function choose(box, btn) {
    box.querySelectorAll("button").forEach(function (b) {
      b.classList.toggle("on", b === btn);
      b.setAttribute("aria-pressed", String(b === btn));
    });
  }
  $("lvFilter").addEventListener("click", function (ev) {
    var b = ev.target.closest("button");
    if (!b) return;
    choose(this, b);
    feed.dataset.show = b.dataset.f;
    feed.parentNode.scrollTop = 0;
    noneLine();
  });

  /* -------------------------------------------------------------- polling */
  var seq = 0, beat = 0, boot = 0, busy = false, now = [], due = [];

  function link(ok) {
    var n = $("lvLink");
    lost = !ok;
    n.classList.toggle("off", !ok);
    say(n.lastElementChild, tt(ok ? "live.on" : "live.off"));
    n.lastElementChild.setAttribute("data-i18n", ok ? "live.on" : "live.off");
    if (!ok) { $("lvPulse").dataset.state = "off"; say($("lvVerdict"), tt("live.off")); }
  }
  function later(fn, at) { due.push({ at: at, fn: fn }); }
  setInterval(function () {                                  // plays the queue; a timer per item would pile up in a hidden tab
    var t = Date.now(), run = due.filter(function (d) { return d.at <= t; });
    due = due.filter(function (d) { return d.at > t; });
    run.forEach(function (d) { d.fn(); });
  }, 100);

  function tick() {
    if (busy || !started || document.visibilityState === "hidden") return;
    busy = true;
    get(root.dataset.poll + "?since=" + seq + "&beat=" + beat, 10000).then(function (d) {
      var t = Date.now(), start = !boot, skew = t / 1000 - d.now;
      if (boot && boot !== d.boot) {                         // the server restarted: its numbers start again
        boot = d.boot; seq = beat = 0; busy = false;
        return tick();
      }
      boot = d.boot; seq = d.seq; beat = d.beat;
      Object.assign(names, d.names);
      link(true);
      d.beats.forEach(function (b) { addBeat(t - b[0] + DELAY, b[1], b[2]); });
      beats.push({ t: t + DELAY, h: 0, c: "ok" });
      vitals(d);
      if (start) {
        d.feed.forEach(function (e) { push(e, true); });
        now = d.people; people(now); cells();
      } else {
        d.feed.forEach(function (e) {
          if (!e.id) return;                                 // history, wanted on the first load only
          later(function () { push(e); speak(e); }, Math.max(t, (e.t + skew) * 1000 + DELAY));
        });
        // the move plays with the line that caused it
        later(function () { now = d.people; people(now); cells(); }, t + DELAY - POLL);
      }
      if (calm.matches) draw();
      busy = false;
    }).catch(function () { busy = false; link(false); });
  }
  setInterval(tick, POLL);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") { due.splice(0).forEach(function (d) { d.fn(); }); tick(); if (started && Date.now() - loadedAt > 60000) load(); }
  });

  /* ------------------------------------------------------------- the table */
  var COLS = [["name", ""], ["now", ""], ["logins", 1], ["visits", 1], ["minutes", 1], ["views", 1], ["actions", 1], ["refused", 1], ["last", 1]];
  var data = null, days = 1, sort = { k: "now", up: false }, more = false, only = "", loadedAt = 0;

  function heads() {
    var tr = $("lvCols"), sel = $("lvSort");
    tr.textContent = ""; sel.textContent = "";
    COLS.forEach(function (c) {
      var th = el("th", c[1] ? "num" : ""), b = el("button", "", tt("live.c." + c[0]));
      th.scope = "col";
      b.type = "button";
      if (sort.k === c[0]) th.setAttribute("aria-sort", sort.up ? "ascending" : "descending");
      b.addEventListener("click", function () {
        sort = { k: c[0], up: sort.k === c[0] ? !sort.up : c[0] === "name" };
        heads(); rows();
        $("lvCols").querySelector("[aria-sort] button").focus();
      });
      th.appendChild(b); tr.appendChild(th);
      var o = el("option", "", tt("live.sort") + ": " + tt("live.c." + c[0]));
      o.value = c[0]; o.selected = sort.k === c[0];
      sel.appendChild(o);
    });
    sel.setAttribute("aria-label", tt("live.sort"));
    $("lvFind").setAttribute("aria-label", tt("live.find"));
  }
  $("lvSort").addEventListener("change", function () { sort = { k: this.value, up: this.value === "name" }; heads(); rows(); });
  $("lvFind").addEventListener("input", function () { more = false; rows(); });
  $("lvDays").addEventListener("click", function (ev) {
    var b = ev.target.closest("button");
    if (!b) return;
    choose(this, b);
    days = +b.dataset.d;
    data = null; $("lvRows").textContent = "";               // never one period's numbers under another's name
    $("lvXlsx").href = root.dataset.xlsx + "?days=" + days;
    load();
  });
  $("lvMore").addEventListener("click", function () { more = !more; rows(); });
  $("lvUnfilter").addEventListener("click", function () { only = ""; rows(); });

  function liveOf(u) { return now.find(function (p) { return p.u === u; }); }
  function rank(r) { var p = liveOf(r.u); return p ? (p.idle ? 2e12 : 3e12) + p.active : r.last || 0; }
  function rows() {
    if (!data) return;
    var q = $("lvFind").value.trim().toLowerCase(), t = Date.now() / 1000;
    var list = data.rows.filter(function (r) {
      if (only === "never" && r.last) return false;
      if (only === "gone" && !(r.last && t - r.last > 30 * 86400)) return false;
      return !q || (r.name + " " + r.u + " " + r.role).toLowerCase().indexOf(q) >= 0;
    });
    list.sort(function (a, b) {
      var x = sort.k === "name" ? a.name.localeCompare(b.name, lang()) : sort.k === "now" ? rank(a) - rank(b) : (a[sort.k] || 0) - (b[sort.k] || 0);
      return (sort.up ? x : -x) || a.name.localeCompare(b.name, lang());
    });
    var body = $("lvRows");
    body.textContent = "";
    list.slice(0, more ? list.length : FIRST_ROWS).forEach(function (r) {
      var tr = el("tr"), td = el("td"), who = el("div", "lv-who"), box = el("span"), b = el("button", "lv-name");
      tr.dataset.u = r.u;
      b.type = "button";
      b.appendChild(el("bdi", "", r.name));
      b.addEventListener("click", function () { openPerson(r.u); });
      box.appendChild(b); box.appendChild(el("small", "", r.role));
      who.appendChild(avatar(r.name)); who.appendChild(box);
      td.appendChild(who); tr.appendChild(td);
      tr.appendChild(el("td", "lv-nowcell"));
      ["logins", "visits", "minutes", "views", "actions", "refused", "last"].forEach(function (k) {
        var v = k === "last" ? (r.last ? "" : tt("live.never")) : k === "minutes" && r[k] ? mins(r[k]) : r[k];
        if (!r[k] && data.partial && /^(minutes|views|refused)$/.test(k)) v = "–";      // not known, which is not none
        var c = el("td", "num" + (r[k] ? "" : " zero"), v);
        c.dataset.l = tt("live.c." + k);
        if (k === "last") c.dataset.last = r.last || "";
        tr.appendChild(c);
      });
      body.appendChild(tr);
    });
    $("lvRowsNone").hidden = list.length > 0;
    $("lvRowsNone").textContent = tt("live.none");
    $("lvMore").hidden = list.length <= FIRST_ROWS;
    $("lvMore").textContent = more ? tt("live.less") : tt("live.more", { n: list.length });
    $("lvUnfilter").hidden = !only;
    if (only) $("lvUnfilter").textContent = tt("live.flt." + only) + " ✕";
    $("lvUnfilter").title = tt("live.flt.clear");
    cells();
  }
  function trail(list) {
    var t = el("div", "lv-trail"), top = Math.max.apply(null, list.concat(4));
    t.setAttribute("aria-hidden", "true");
    list.forEach(function (n) { var i = el("i", n ? "" : "z"); i.style.height = Math.round(n / top * 16) + "px"; t.appendChild(i); });
    return t;
  }
  function cells() {                                         // the live parts of the table, without rebuilding it
    var t = Date.now() / 1000;
    $("lvRows").querySelectorAll("tr").forEach(function (tr) {
      var p = liveOf(tr.dataset.u), c = tr.children[1], last = tr.lastChild;
      tr.className = p ? (p.idle ? "idle" : "") : "off";
      var shows = p ? [p.p, p.r, p.idle].join("|") : "";
      if (p && c.dataset.shows === shows) c.replaceChild(trail(p.trail), c.lastChild);      // keeps focus on the link
      else {
        c.textContent = "";
        c.dataset.shows = shows;
      }
      if (p && !c.firstChild) {
        if (p.idle) c.appendChild(el("span", "idle", tt("live.idle") + " · "));
        c.appendChild(pageNode(p.p, p.r));
        c.appendChild(trail(p.trail));
      }
      if (p) last.textContent = tt("live.t.now");
      else if (last.dataset.last) last.textContent = ago(t - last.dataset.last);
    });
  }

  /* ------------------------------------------------------ week and alerts */
  function week() {
    var box = $("lvWeek"), top = 1, best = null, k, sayBox = $("lvWeekSay");
    var held = box.querySelector('[aria-pressed="true"]'), fresh = !box.firstChild;
    held = held && held.dataset.k;
    box.textContent = "";
    for (k in data.week) if (data.week[k][0] > top || !best) { top = Math.max(top, data.week[k][0]); best = k; }
    var label = function (key) { return dayName(key.slice(0, 10), { weekday: "long" }) + " " + key.slice(11) + ":00"; };
    var peak = best ? tt("live.week_peak", { x: label(best), n: data.week[best][0] }) : tt("live.week_empty");
    sayBox.textContent = peak;
    data.week_days.forEach(function (d) {
      box.appendChild(el("span", "d", dayName(d)));
      for (var h = 0; h < 24; h++) {
        var key = d + " " + (h < 10 ? "0" : "") + h, v = data.week[key] || [0, 0], b = el("button", "lv-cell");
        b.type = "button";
        b.style.setProperty("--v", v[0] ? .15 + .85 * v[0] / top : 0);
        b.title = tt("live.week_cell", { x: label(key), n: v[0], m: v[1] });
        b.setAttribute("aria-label", b.title);
        b.dataset.k = key;
        b.setAttribute("aria-pressed", String(key === held));
        if (key === held) sayBox.textContent = b.title;
        b.tabIndex = v[0] ? 0 : -1;
        box.appendChild(b);
      }
    });
    box.appendChild(el("span"));
    for (var i = 0; i < 24; i += 3) box.appendChild(el("span", "h", (i < 10 ? "0" : "") + i));
    if (fresh) box.scrollLeft = (rtl() ? -1 : 1) * 6 * 28;    // phones: open on the working hours
    box.onclick = function (ev) {
      var b = ev.target.closest(".lv-cell"), was = b && b.getAttribute("aria-pressed") === "true";
      if (!b) return;
      box.querySelectorAll('[aria-pressed="true"]').forEach(function (x) { x.setAttribute("aria-pressed", "false"); });
      if (!was) b.setAttribute("aria-pressed", "true");
      sayBox.textContent = was ? peak : b.title;
    };
  }
  function alerts() {
    var ul = $("lvAlerts");
    ul.textContent = "";
    (data.alerts.length ? data.alerts : [{ sev: "good", key: "live.al.none" }]).forEach(function (a) {
      var li = el("li", a.sev), b = el(a.href ? "a" : a.u || a.filter ? "button" : "div");
      b.appendChild(icon(a.sev === "good" ? "check" : a.sev === "info" ? "clock" : "alert"));
      b.appendChild(el("span", "", tt(a.key, Object.assign({ p: a.page ? tt(a.page) : "" }, a.v))));
      if (a.href) b.href = a.href;
      else if (a.u) b.addEventListener("click", function () { openPerson(a.u); });
      else if (a.filter) b.addEventListener("click", function () {
        only = a.filter; more = false; $("lvFind").value = ""; rows();
        $("lvPeopleT").scrollIntoView({ behavior: calm.matches ? "auto" : "smooth", block: "start" });
      });
      li.appendChild(b); ul.appendChild(li);
    });
  }
  function overview() {
    if (!data) return;
    rows(); week(); alerts();
    var today = when(Date.now() / 1000, { dateStyle: "short" });
    var d = data.since && dayName(data.since, { day: "numeric", month: "long" });
    $("lvSince").textContent = !d || dayName(data.since, { dateStyle: "short" }) === today ? tt("live.since_new") : tt("live.since", { d: d });
    $("lvWeekOld").textContent = d && data.week_days[0] < data.since ? tt("live.week_old", { d: d }) : "";
  }
  function load() {
    var want = days;
    loadedAt = Date.now();
    get(root.dataset.overview + "?days=" + days).then(function (d) {
      if (want !== days) return;
      data = d; overview();
    }).catch(function () { if (!data) { $("lvRowsNone").hidden = false; $("lvRowsNone").textContent = tt("live.load_err"); } });
  }
  setInterval(function () { if (document.visibilityState === "visible") load(); }, 60000);

  /* ---------------------------------------------------------- one person */
  var dlg = $("lvPerson");
  dlg.addEventListener("click", function (ev) { if (ev.target === dlg) dlg.close(); });

  function part(title) { var s = el("section"); if (title) s.appendChild(el("h3", "", tt(title))); dlg.appendChild(s); return s; }
  function top(name, sub) {
    dlg.textContent = "";
    var h = el("header"), d = el("div"), t = el("h2"), x = el("button", "icon-btn");
    t.id = "lvPersonT";
    t.appendChild(el("bdi", "", name));
    d.appendChild(t); d.appendChild(el("p", "", sub));
    x.type = "button"; x.setAttribute("aria-label", tt("live.close"));
    x.appendChild(icon("x"));
    x.addEventListener("click", function () { dlg.close(); });
    h.appendChild(avatar(name)); h.appendChild(d); h.appendChild(x);
    dlg.appendChild(h);
    return h;
  }
  function openPerson(u) {
    var known = liveOf(u) || (data && data.rows.find(function (r) { return r.u === u; })) || { name: u, role: "" };
    top(known.name, known.role);
    for (var i = 0; i < 5; i++) dlg.appendChild(el("div", "lv-skel"));
    dlg.dataset.u = u;
    if (!dlg.open) dlg.showModal();
    get(root.dataset.person.replace("_U_", encodeURIComponent(u))).then(function (d) {
      if (dlg.dataset.u === u && dlg.open) paintPerson(d);
    }).catch(function () {
      if (dlg.dataset.u !== u) return;
      top(known.name, known.role);
      var s = part(), b = el("button", "btn btn-ghost btn-sm", tt("live.retry"));
      b.type = "button";
      b.addEventListener("click", function () { openPerson(u); });
      s.appendChild(el("p", "muted", tt("live.load_err"))); s.appendChild(b);
    });
  }
  function paintPerson(d) {
    Object.assign(names, d.names);
    var p = liveOf(d.u), t = d.days[13], sub = d.role;
    var h = top(d.name, sub);
    h.className = p ? (p.idle ? "idle" : "") : "off";
    if (p) {
      var line2 = el("p");
      line2.appendChild(document.createTextNode((p.idle ? tt("live.idle") + " · " : "")));
      line2.appendChild(pageNode(p.p, p.r));
      line2.appendChild(document.createTextNode(" · " + tt("live.dv." + p.d) + " · " + tt("live.pn.here") + " " + ago(Date.now() / 1000 - p.since)));
      h.children[1].appendChild(line2);
    }
    var s = part("live.pn.today"), dl = el("dl", "lv-facts");
    [["live.c.logins", d.logins_today], ["live.c.visits", t.visits], ["live.c.minutes", mins(t.minutes)], ["live.c.views", t.views],
     ["live.c.actions", t.actions], ["live.c.refused", t.refused], ["live.pn.first", t.first ? clock(t.first) : "–"]].forEach(function (f) {
      var x = el("div"); x.appendChild(el("dt", "", tt(f[0]))); x.appendChild(el("dd", "", f[1])); dl.appendChild(x);
    });
    s.appendChild(dl);
    s = part("live.pn.days");
    var old = function (x) { return !d.since || x.day < d.since; };      // from the records: actions, no time
    var most = function (list, k, least) { return Math.max.apply(null, list.map(function (x) { return x[k]; }).concat(least)); };
    var g = el("div", "lv-days"), max = most(d.days, "minutes", 30), maxOld = most(d.days.filter(old), "actions", 5);
    d.days.forEach(function (x) {
      var c = el("div", old(x) ? "old" : ""), i = el("i");
      i.style.setProperty("--v", old(x) ? x.actions / maxOld : x.minutes / max);
      c.title = dayName(x.day, { weekday: "long", day: "numeric", month: "long" }) + ": "
        + (old(x) ? tt("live.pn.acts", { n: x.actions }) : mins(x.minutes));
      c.appendChild(i); c.appendChild(el("span", "", +x.day.slice(8)));
      g.appendChild(c);
    });
    s.appendChild(g);
    if (d.since && old(d.days[0])) s.appendChild(el("p", "muted lv-oldnote", tt("live.pn.old", { d: dayName(d.since, { day: "numeric", month: "long" }) })));
    s = part("live.pn.logins");
    var ul = el("ul", "lv-ins");
    d.logins.forEach(function (l) {
      var li = el("li"); li.appendChild(el("span", "", when(l.t, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })));
      var ip = el("span", "muted", l.ip); ip.dir = "ltr"; ip.title = tt("live.pn.ip"); li.appendChild(ip); ul.appendChild(li);
    });
    s.appendChild(d.logins.length ? ul : el("p", "muted", tt("live.never")));
    s = part("live.pn.story");
    var ol = el("ol", "lv-story"), day = "";
    d.events.slice().reverse().forEach(function (e) {
      var dd = when(e.t, { weekday: "long", day: "numeric", month: "long" });
      if (dd !== day) { ol.appendChild(el("li", "day", day = dd)); }
      var li = el("li", "k-" + e.k); li.appendChild(el("time", "", clock(e.t))); li.appendChild(el("i")); li.appendChild(what(e)); ol.appendChild(li);
    });
    s.appendChild(d.events.length ? ol : el("p", "muted", tt("live.pn.none")));
    dlg.scrollTop = 0;
  }

  /* ----------------------------------------------------------------- start */
  $("lvFull").addEventListener("click", function () {
    if (document.fullscreenElement) document.exitFullscreen(); else root.requestFullscreen();
  });
  if (!root.requestFullscreen) $("lvFull").hidden = true;    // iPhone has none
  function start() { if (!started) { started = true; heads(); tick(); load(); } }
  var started = false;
  document.addEventListener("tc:i18n", function () {
    if (!started) return start();
    feed.textContent = "";
    lines.forEach(function (e) { feed.insertBefore(line(e), feed.firstChild); });
    noneLine();
    Object.keys(folk).forEach(function (u) { paintChip(folk[u]); });
    heads(); overview();
  });
  if (tt("live.on") !== "live.on") start(); else setTimeout(start, 4000);      // the texts first, or without them
  loop();
})();
