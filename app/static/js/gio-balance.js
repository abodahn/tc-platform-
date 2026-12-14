/* Garments IO — line engineering: Yamazumi chart + live bottleneck refresh.
   Colour carries state only: neutral stacks, red = station over takt. */
(function (root) {
  "use strict";

  function css(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name);
    return (v || "").trim() || fallback;
  }
  /* the Yamazumi page does not load gio-scan.js: translate through the platform directly */
  function tr(k, en) { var v = root.tcT ? root.tcT(k) : k; return v && v !== k ? v : en; }
  var reduced = root.matchMedia && root.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function yamazumi(canvas, d) {
    if (!canvas || !root.Chart || !d || !d.labels || !d.labels.length) return null;
    var ink = css("--ink-2", "#344054"), muted = css("--muted", "#667085"), crit = css("--crit", "#d92d20");
    var line = css("--line", "#e4e7ec"), info = css("--info", "#2e90fa");
    var tones = [ink, muted];
    var sets = d.datasets.map(function (s) {
      return {
        type: "bar", label: s.label, data: s.data, stack: "w", borderWidth: 1, borderColor: css("--panel", "#fff"),
        backgroundColor: d.labels.map(function (_, i) { return d.over[i] ? crit : tones[s.tone]; })
      };
    });
    function flat(v, label, dash, color) {
      return { type: "line", label: label, data: d.labels.map(function () { return v; }), borderColor: color,
               borderWidth: 2, borderDash: dash, pointRadius: 0, fill: false, order: -1 };
    }
    if (d.pitch) sets.push(flat(d.pitch, tr("gio.balance.pitch", "Pitch"), [6, 4], info));
    if (d.takt) sets.push(flat(d.takt, tr("gio.balance.takt", "Takt"), [], crit));
    var rtl = document.documentElement.dir === "rtl";
    return new root.Chart(canvas, {
      data: { labels: d.labels, datasets: sets },
      options: {
        maintainAspectRatio: false, animation: reduced ? false : { duration: 250 },
        plugins: {
          legend: { display: false },
          tooltip: { rtl: rtl, filter: function (it) { return it.raw !== 0; },
                     callbacks: { label: function (c) { return c.dataset.label + ": " + c.raw + " min"; } } }
        },
        scales: {
          x: { stacked: true, reverse: rtl, grid: { display: false }, ticks: { color: muted, autoSkip: false, maxRotation: 60 } },
          y: { stacked: true, beginAtZero: true, grid: { color: line }, ticks: { color: muted },
               title: { display: true, text: tr("gio.balance.load_min", "Load (min / pc)"), color: muted } }
        }
      }
    });
  }

  /* Live page: re-render the flow strips from /gio/balance/live.json every 60 s. */
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function lineHtml(l) {
    var h = '<section class="panel gb-line" data-line="' + l.line_id + '"><div class="panel-head"><h3>' + esc(l.name) +
      "</h3><span>";
    if (l.order_no) h += '<span class="muted">' + esc(l.order_no) + " · " + esc(l.style || "") + "</span> ";
    if (l.alert) h += '<span class="gio-chip crit">' + esc(tr("gio.balance.bottleneck", "Bottleneck")) + ": " +
      esc(l.bottleneck.name) + " · " + l.bottleneck.wip + "</span>";
    else if (l.bottleneck) h += '<span class="gio-chip warn">' + esc(tr("gio.balance.slowest", "Slowest")) + ": " +
      esc(l.bottleneck.name) + "</span>";
    h += '</span></div><div class="panel-pad">';
    if (!l.flow.length) {
      h += '<div class="muted">' + esc(tr("gio.balance.live_no_bulletin", "No bulletin for the running order.")) + "</div>";
    } else if (!l.scans && !l.alert) {
      h += '<div class="muted">' + esc(tr("gio.balance.live_no_scans", "No operation scans yet today.")) + "</div>";
    } else {
      h += '<div class="gb-flow" role="list">';
      l.flow.forEach(function (f, i) {
        if (i > 0) {
          var t = f.wip >= l.threshold ? "crit" : (f.wip >= l.threshold / 2 ? "warn" : "");
          h += '<div class="gb-wip ' + t + '" aria-hidden="true"><b>' + f.wip + "</b></div>";
        }
        var cls = f.is_bottleneck ? (l.alert ? "crit" : "slow") : "";
        h += '<div class="gb-op ' + cls + '" role="listitem"><span class="nm">' + esc(f.seq) + ". " + esc(f.name) +
          '</span><span class="v">' + f.done + '</span><span class="r">' + f.rate_hr + " " +
          esc(tr("gio.balance.per_hr", "/ hr")) + (i > 0 ? " · WIP " + f.wip : "") + "</span></div>";
      });
      h += "</div>";
    }
    return h + "</div></section>";
  }
  function live(box, url, stamp) {
    if (!box) return;
    function tick() {
      if (document.hidden) return;
      fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d || !d.ok) return;
          box.innerHTML = d.lines.map(lineHtml).join("") ||
            '<div class="panel"><div class="gio-empty">' + esc(tr("gio.balance.no_lines", "No active lines")) + "</div></div>";
          if (stamp) stamp.textContent = new Date().toLocaleTimeString();
        }).catch(function () { /* keep the last picture; next tick retries */ });
    }
    setInterval(tick, 60000);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) tick(); });
  }

  root.GioBalance = { yamazumi: yamazumi, live: live };
})(window);
