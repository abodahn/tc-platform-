/* Garments IO floor TV player. One page, N screens: each screen fetches its JSON
   (data.json?screen=...) on show and every 30 s; screens rotate every `rotate` s;
   no answer for `stale` s -> a red STALE badge (numbers on the wall must never
   pretend to be live). Strings come pre-translated in conf.T. No framework. */
(function () {
  "use strict";
  var conf = JSON.parse(document.getElementById("tvConf").textContent);
  var T = conf.T || {};
  var main = document.getElementById("tvMain");
  var dots = [].slice.call(document.querySelectorAll("#tvDots i"));
  var screens = conf.screens || [];
  var REFRESH = 30, rotate = Math.max(5, conf.rotate || 20), stale = conf.stale || 120;
  var idx = 0, shownAt = 0, fetchedAt = 0, lastOk = Date.now(), busy = false;

  function t(k, en) { return T["gio.floor.tv." + k] || en; }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function n(v) { return v == null ? "—" : String(v); }
  function tone(rag) { return { green: "ok", amber: "warn", red: "crit" }[rag] || ""; }
  function cols(count) { return count <= 1 ? 1 : count <= 2 ? 2 : count <= 4 ? 4 : count <= 6 ? 6 : 8; }
  function empty(k, en, sub) {
    return '<div class="tv-empty"><div>' + esc(t(k, en)) + (sub ? "<small>" + esc(sub) + "</small>" : "") + "</div></div>";
  }

  /* ---------------------------------------------------------------- screens */
  var R = {};
  R.line = function (d) {
    var ls = (d.lines || []).slice(0, 8);
    if (!ls.length) return empty("no_lines", "No line is running yet today.");
    var c = cols(ls.length);
    return '<div class="tv-grid n' + c + '">' + ls.map(function (l) {
      var max = 1;
      l.hours.forEach(function (h) { max = Math.max(max, h.actual, h.target); });
      var bars = l.hours.map(function (h) {
        return '<div class="' + (h.now ? "now" : "") + '">' +
          (h.target ? '<b class="tgt" style="bottom:calc(' + (h.target / max * 100) + '% - 0px)"></b>' : "") +
          '<i class="' + esc(h.rag) + '" style="height:' + (h.actual / max * 100) + '%"></i>' +
          "<span>" + esc(h.slot.slice(0, 2)) + "</span></div>";
      }).join("");
      var sub = [l.order_no, l.style].filter(Boolean).join(" · ");
      return '<section class="tv-card ' + tone(l.rag) + (l.down ? " crit" : "") + '">' +
        "<h2>" + esc(l.name) + (sub ? " <small>" + esc(sub) + "</small>" : "") + "</h2>" +
        '<div class="tv-big"><span class="v">' + n(l.output) + '</span><span class="of">/ ' + n(l.target || null) +
        '</span><span class="p">' + (l.pct == null ? "" : l.pct + "%") + "</span></div>" +
        '<div class="tv-hours">' + bars + "</div>" +
        '<div class="tv-row"><span>' + esc(t("eff", "Efficiency")) + " <b>" + (l.efficiency == null ? "—" : l.efficiency + "%") + "</b></span>" +
        "<span>" + esc(t("present", "Present")) + " <b>" + n(l.present) + "/" + n(l.operators) + "</b></span>" +
        "<span>" + esc(t("down", "Machines down")) + ' <b class="' + (l.down ? "t-crit" : "") + '">' + n(l.down) + "</b></span></div>" +
        "</section>";
    }).join("") + "</div>";
  };
  R.bottleneck = function (d) {
    var ls = (d.lines || []).slice(0, 4);
    if (!ls.length) return empty("no_wip", "No scanned work on the lines yet.", t("no_wip_d", "Bundles scanned operation by operation show where work piles up."));
    return '<div class="tv-rows">' + ls.map(function (l) {
      var max = 1, worst = l.bottleneck;
      l.ops.forEach(function (o) { max = Math.max(max, o.wip); });
      var strip = l.ops.map(function (o) {
        var w = worst && o.seq === worst.seq && o.name === worst.name;
        return '<div class="' + (w ? "worst" + (l.flagged ? " crit" : "") : "") + '"><b>' + n(o.wip) + "</b>" +
          '<i style="height:' + (o.wip / max * 100) + '%"></i><span>' + esc(o.seq) + ". " + esc(o.name) + "</span></div>";
      }).join("");
      return '<section class="tv-card ' + (l.flagged ? "crit" : (worst ? "warn" : "ok")) + '">' +
        "<h2>" + esc(l.name) + (l.order_no ? " <small>" + esc(l.order_no) + "</small>" : "") + "</h2>" +
        '<div class="tv-call">' + (worst ? esc(t("bneck", "Bottleneck")) + ": " + esc(worst.name) + " · " + n(worst.wip) + " " +
          esc(t("pcs", "pcs")) : esc(t("flowing", "Work is flowing"))) + "</div>" +
        '<div class="tv-strip" style="--n:' + l.ops.length + '">' + strip + "</div></section>";
    }).join("") + "</div>";
  };
  R.quality = function (d) {
    var ls = (d.lines || []).filter(function (l) { return l.hour || l.day; }).slice(0, 8);
    if (!ls.length) return empty("no_quality", "No quality checks recorded today.");
    var c = cols(ls.length);
    return '<div class="tv-grid n' + c + '">' + ls.map(function (l) {
      var cur = l.cur || l.hour || l.day, hr = l.cur ? l.basis === "hour" : !!l.hour;  // the figure the alert judged
      return '<section class="tv-card ' + (l.alert ? "crit" : "ok") + '"><h2>' + esc(l.name) + " <small>" +
        esc(hr ? t("this_hour", "This hour") : t("today", "Today")) + "</small></h2>" +
        '<div class="tv-big"><span class="v ' + (l.alert ? "t-crit" : "") + '">' + n(cur.dhu) + '</span><span class="of">' +
        esc(t("dhu", "DHU")) + '</span><span class="p ' + (l.alert ? "t-crit" : "t-ok") + '">' + n(cur.rft) + "% " +
        esc(t("rft", "RFT")) + "</span></div>" +
        '<div class="tv-row"><span>' + esc(t("checked", "Checked")) + " <b>" + n(cur.checked) + "</b></span>" +
        (l.day && hr ? "<span>" + esc(t("today", "Today")) + " <b>" + n(l.day.dhu) + "</b></span>" : "") +
        "<span>" + esc(t("limit", "Limit")) + " <b>" + n(d.limit) + "</b></span></div></section>";
    }).join("") + "</div>";
  };
  R.machines = function (d) {
    var head = '<div class="tv-counts"><div class="' + (d.count ? "crit" : "ok") + '"><div class="v">' + n(d.count) +
      '</div><div class="l">' + esc(t("down", "Machines down")) +
      (d.old ? "<br><small>+" + n(d.old) + " " + esc(t("old_open", "old open tickets")) + " (" + n(d.old_days) + "+ " +
        esc(t("days", "days")) + ")</small>" : "") + "</div></div>" +
      '<div class="' + (d.waiting ? "crit" : "ok") + '"><div class="v">' + n(d.waiting) + '</div><div class="l">' +
      esc(t("st_waiting", "Waiting for technician")) + "</div></div>" +
      '<div class="' + (d.over_sla ? "crit" : "ok") + '"><div class="v">' + n(d.over_sla) + '</div><div class="l">' +
      esc(t("over_sla", "Over response target")) + " (" + n(d.sla) + " " + esc(t("min", "min")) + ")</div></div></div>";
    if (!(d.down || []).length) return head + empty("no_down", "All machines running.");
    return head + '<ul class="tv-list">' + d.down.map(function (m) {
      var st = m.over_sla ? "crit" : (m.state === "waiting" ? "warn" : "info");
      return '<li class="' + (m.over_sla ? "crit" : "") + '"><span class="code">' + esc(m.code) + '</span><span class="muted">' +
        esc(m.name || "") + '</span><span class="muted">' + esc(m.line_name || m.line_code || "") + '</span><span class="tv-chip ' +
        st + '">' + esc(t("st_" + m.state, m.state)) + '</span><span class="m">' + (m.minutes == null ? "—" : m.minutes + " " +
        esc(t("min", "min"))) + "</span></li>";
    }).join("") + "</ul>";
  };
  R.packing = function (d) {
    var os = d.orders || [];
    if (!os.length) return empty("no_packing", "No open orders to pack.");
    return '<ul class="tv-list tv-pack">' + os.map(function (o) {
      var p = o.pct == null ? 0 : o.pct;
      return "<li><span class=\"code\">" + esc(o.order_no) + '</span><span class="muted">' + esc(o.style || "") +
        '</span><span class="tv-bar ' + (p >= 100 ? "ok" : "") + '"><i style="width:' + Math.min(100, p) + '%"></i></span>' +
        '<span class="m">' + (o.pct == null ? "—" : o.pct + "%") + '</span><span class="muted">' + n(o.packed) + "/" + n(o.qty) +
        (o.ship_date ? " · " + esc(o.ship_date) : "") + "</span></li>";
    }).join("") + "</ul>";
  };

  /* --------------------------------------------------------------- the loop */
  function hhmm(d) { return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2); }

  function load() {
    if (busy || !screens.length) return;
    busy = true;
    fetchedAt = Date.now();
    var s = screens[idx];
    var url = conf.data + (conf.data.indexOf("?") < 0 ? "?" : "&") + "screen=" + encodeURIComponent(s);
    fetch(url, { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j || !j.ok) throw new Error((j && j.error_key) || "bad");
        if (screens[idx] !== s) return;
        main.innerHTML = (R[s] || function () { return ""; })(j.data || {});
        lastOk = Date.now();
        document.getElementById("tvUpd").textContent = hhmm(new Date());
      })
      .catch(function () { /* keep the last picture; the stale badge tells the truth */ })
      .then(function () {
        busy = false;
        // rotated while this fetch was in flight: the new screen was never asked for
        if (screens[idx] !== s) load();
      });
  }

  function show(i) {
    idx = i;
    shownAt = Date.now();
    document.getElementById("tvScreen").textContent = t("s_" + screens[idx], screens[idx]);
    dots.forEach(function (d, k) { d.classList.toggle("on", k === idx); });
    load();
  }

  function tick() {
    var now = Date.now();
    document.getElementById("tvClock").textContent = hhmm(new Date());
    document.getElementById("tvStale").hidden = now - lastOk < stale * 1000;
    if (screens.length > 1 && now - shownAt >= rotate * 1000) show((idx + 1) % screens.length);
    else if (now - fetchedAt >= REFRESH * 1000) load();
  }

  // keep the TV awake where the browser allows it
  try { if (navigator.wakeLock) navigator.wakeLock.request("screen").catch(function () {}); } catch (e) {}
  show(0);
  tick();
  setInterval(tick, 1000);
})();
