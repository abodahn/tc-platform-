/* ============================================================
   table-views.js — ONE "View" switcher for every table:
   Table (default) / Board / Grouped / List + preview.

   The three other views are built in the browser from the rows the server
   ALREADY rendered. No new query and no new data: whatever a row shows this
   viewer is all any view can show, so visibility and money rules stay exactly
   those of the table. With JavaScript off, the table is the page.

   ---------------------------------------------------------------
   DATA-ATTRIBUTE CONTRACT (apply to any server-rendered <table>)
   ---------------------------------------------------------------
   Page:   {% from "_views.html" import lv_head, lv_bar %}
           {% block head %}{{ lv_head('my-key') }}{% endblock %}  css + this file + no-flash snippet
           {{ lv_bar('my-key') }}                                directly above the table
   <table data-lv-key="my-key"                 REQUIRED, unique per page (storage + bar)
          data-lv-groups="name|Label|i18n.key,…"  Grouped choices; the first is the default
          data-lv-order="k1,k2,…"              key order for board columns and groups;
                                               unlisted keys follow, sorted by label
          data-lv-open="k1,k2,…"               groups that need action: open by default,
                                               the rest collapsed (a grouping with none
                                               of these keys opens every group)
          data-lv-shut                         every group starts collapsed; the viewer
                                               opens the ones they want (wins over -open)
          data-lv-collapsed="k1,…"             board columns drawn collapsed (click opens)
          data-lv-cards="own"                  the table has its own phone-card CSS;
                                               otherwise generic cards (cell + data-label)
          data-lv-total="Label|i18n.key">      what the header total adds up (e.g. "Used")
     <th data-lv-col="name"                    optional stable column id (else its index)
         data-lv-label="Actions">              optional name when the head shows no text;
                                               a head with no visible text is no card label
                                               and no Columns entry
     <tr data-lv-board="key|Label|i18n.key"    the Board column of this row
         data-lv-group-<name>="key|Label|i18n.key"   one per data-lv-groups name
         data-lv-amount="1234.5" data-lv-ccy="EGP"   ONLY when this viewer may see the
                                               amount — never render it otherwise
         data-lv-href="/x/1"                   the row's own page
         data-lv-preview="/x/1/preview">       optional HTML fragment for the preview
                                               pane (else the row's own cells)
       <td data-lv-primary>                    the title cell: card title, never hidden
       <td data-lv-card>                       more cells to show on board/list cards
   data-lv-tableonly="my-key"                  on a cell / <th>: left out of every other view
                                               (e.g. a bulk-select tick box inside a form);
                                               on any element outside the table: shown only
                                               while the Table view is on (e.g. its submit bar),
                                               so nothing hidden can be submitted from a view
   "key|Label|i18n.key": Label is the server's text (shown until app.js swaps the
   i18n key, which is optional). Keys and labels may not contain "|" or ",".
   A view with no data (no data-lv-board / no data-lv-groups) is not offered.

   Money in headers: summed PER CURRENCY (never EGP + USD as one number), and
   shown only when EVERY row of that group carries data-lv-amount — else the
   count alone, so a total can never reveal an amount hidden from the row.

   State (all storage in try/catch; the page works without it):
     lv:<key>:view   remembered view   (?view= in the URL wins)
     lv:<key>:group  Grouped field     (?group= wins)
     lv:<key>:cols   hidden column ids
     lv:<key>:saved  [{name, qs}] saved views (a query string each)
   Links and GET forms that point back at this page carry ?view, so sorting,
   filtering and paging keep the chosen view.
   ============================================================ */
(function () {
  "use strict";
  if (window.__tcTableViews) return;
  window.__tcTableViews = true;

  var VIEWS = ["table", "board", "grouped", "preview"];
  var PHONE = window.matchMedia("(max-width: 767.98px)");

  var store = {
    get: function (k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) {
      try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) { /* private mode */ }
    },
    json: function (k, d) { try { var v = JSON.parse(this.get(k)); return v == null ? d : v; } catch (e) { return d; } }
  };
  function tr(k, fallback) {
    var v = window.tcT ? window.tcT(k) : k;
    return v && v !== k ? v : fallback;
  }
  function relocalize() { try { if (window.tcApplyI18n) window.tcApplyI18n(); } catch (e) { /* dict not loaded yet: app.js swaps on load */ } }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function parse(v) {
    if (!v) return { key: "", label: "—", i18n: "" };
    var p = v.split("|");
    return { key: p[0], label: p[1] ? p[1] : (p[0] || "—"), i18n: p[2] || "" };
  }
  function list(v) { return (v || "").split(",").map(function (s) { return s.trim(); }).filter(Boolean); }
  function label(o, tag, cls) {
    var n = el(tag || "span", cls, o.label);
    if (o.i18n) n.setAttribute("data-i18n", o.i18n);
    return n;
  }
  function lang() { return document.documentElement.lang || "en"; }
  // A copied row keeps its forms; its ids (and the labels / descriptions that point at
  // them) get a suffix so they never clash with the hidden table's originals.
  function unid(root, sfx) {
    var ids = {};
    root.querySelectorAll("[id]").forEach(function (n) { ids[n.id] = 1; n.id += sfx; });
    root.querySelectorAll("label[for]").forEach(function (l) { if (ids[l.htmlFor]) l.htmlFor += sfx; });
    root.querySelectorAll("[aria-describedby]").forEach(function (n) {
      n.setAttribute("aria-describedby", n.getAttribute("aria-describedby").split(/\s+/)
        .map(function (x) { return ids[x] ? x + sfx : x; }).join(" "));
    });
    return root;
  }
  function fmt(n) {
    var l = lang() === "ar" ? "ar-u-nu-latn" : lang();
    try { return n.toLocaleString(l, { maximumFractionDigits: 0 }); } catch (e) { return String(Math.round(n)); }
  }

  /* ---------- grouping + header figures ---------- */
  function groupRows(rows, attr, order) {
    var map = new Map();
    rows.forEach(function (r) {
      var o = parse(r.getAttribute(attr));
      if (!map.has(o.key)) map.set(o.key, { key: o.key, label: o.label, i18n: o.i18n, rows: [] });
      map.get(o.key).rows.push(r);
    });
    var BIG = 1e6;
    var idx = function (k) { var i = order.indexOf(k); return i < 0 ? BIG : i; };
    return Array.from(map.values()).sort(function (a, b) {
      return (idx(a.key) - idx(b.key)) || (idx(a.key) === BIG ? a.label.localeCompare(b.label) : 0);
    });
  }
  // A total only when every row of the group shows its amount; one sum per currency.
  function totals(rows) {
    if (!rows.length) return null;
    var by = {};
    for (var i = 0; i < rows.length; i++) {
      var a = rows[i].getAttribute("data-lv-amount");
      if (a == null || a === "" || isNaN(Number(a))) return null;
      var c = rows[i].getAttribute("data-lv-ccy") || "";
      by[c] = (by[c] || 0) + Number(a);
    }
    return Object.keys(by).sort().map(function (c) { return fmt(by[c]) + (c ? " " + c : ""); }).join(" + ");
  }
  function stats(T, rows, cls) {
    var s = el("span", "lv-stat" + (cls ? " " + cls : ""));
    s.append(el("span", "lv-count", String(rows.length)));
    var t = totals(rows);
    if (t) {
      var w = el("span", "lv-total");
      if (T.totalLabel) w.append(label(T.totalLabel, "span", "lv-total-k"), " ");
      var b = el("bdi", null, t); b.dir = "ltr";
      w.append(b);
      s.append(w);
    }
    return s;
  }
  // A head's visible name: sr-only text ("Select all" over a tick box) is no label.
  function headKey(th) {      // the words of a sortable head are on the link inside it
    var a = th && (th.hasAttribute("data-i18n") ? th : th.querySelector("a[data-i18n]"));
    return a ? a.getAttribute("data-i18n") : "";
  }

  function headText(th) {
    if (!th) return "";
    if (th.hasAttribute("data-lv-label")) return th.getAttribute("data-lv-label");
    var c = th.cloneNode(true);
    c.querySelectorAll(".sr-only,.visually-hidden").forEach(function (n) { n.remove(); });
    return c.textContent.replace(/\s+/g, " ").trim();
  }
  function setLabel(td, text) {
    var t = td.hasAttribute("data-lv-tableonly") || td.colSpan > 1 ? "" : text;   // a full-width "nothing here" row has no column
    if (t) td.setAttribute("data-label", t); else td.removeAttribute("data-label");
  }

  /* ---------- cards (board + list) ---------- */
  function go(href) { if (href) location.href = href; }
  function card(T, r) {
    var c = el("article", "lv-card");
    var href = r.getAttribute("data-lv-href") || "";
    c.dataset.href = href;
    var prim = r.querySelector("[data-lv-primary]");
    var main = el("div", "lv-card-main");
    main.innerHTML = prim ? prim.innerHTML : (r.cells[0] ? r.cells[0].innerHTML : "");
    c.append(main);
    var cells = r.querySelectorAll("[data-lv-card]");
    if (cells.length) {
      var meta = el("div", "lv-card-meta");
      cells.forEach(function (td) {
        if (!td.textContent.trim() || td.textContent.trim() === "—") return;
        var s = el("span", "lv-card-f " + (td.className || ""));
        s.innerHTML = td.innerHTML;
        meta.append(s);
      });
      c.append(meta);
    }
    if (href && !main.querySelector("a[href]")) {   // keyboard reach for rows with no link of their own
      c.tabIndex = 0;
      c.setAttribute("role", "link");
    }
    return c;
  }
  document.addEventListener("click", function (e) {
    var c = e.target.closest(".lv-card");
    if (!c || e.target.closest("a,button,summary,input,select,label")) return;
    if (c.closest(".lv-plist") && !PHONE.matches) return;   // the list selects; Enter opens
    go(c.dataset.href);
  });
  document.addEventListener("keydown", function (e) {
    var c = e.target.closest && e.target.closest(".lv-card[role=link]");
    if (c && e.key === "Enter") go(c.dataset.href);
  });

  /* ---------- Board ---------- */
  function buildBoard(T) {
    var groups = groupRows(T.rows, "data-lv-board", T.order);
    var collapsed = list(T.table.getAttribute("data-lv-collapsed"));
    var wrap = el("div", "lv-board");
    var chips = el("div", "lv-bchips");
    chips.setAttribute("role", "tablist");
    var cols = el("div", "lv-cols");
    var first = groups.findIndex(function (g) { return collapsed.indexOf(g.key) < 0; });
    function show(i) {
      Array.from(cols.children).forEach(function (c, j) { c.classList.toggle("is-on", i === j); });
      Array.from(chips.children).forEach(function (b, j) {
        b.classList.toggle("on", i === j);
        b.setAttribute("aria-selected", i === j ? "true" : "false");
      });
    }
    groups.forEach(function (g, i) {
      var col = el("section", "lv-col");
      col.dataset.key = g.key;
      var shut = collapsed.indexOf(g.key) > -1;
      if (shut) col.classList.add("is-collapsed");
      var h = el("header", "lv-col-h");
      var name = label(g, "h3", "lv-col-l");
      if (shut) {
        var btn = el("button", "lv-col-toggle");
        btn.type = "button";
        btn.setAttribute("aria-expanded", "false");
        btn.append(name, stats(T, g.rows));
        btn.addEventListener("click", function () {
          var open = col.classList.toggle("is-collapsed") === false;
          btn.setAttribute("aria-expanded", open ? "true" : "false");
        });
        h.append(btn);
      } else {
        h.append(name, stats(T, g.rows));
      }
      var body = el("div", "lv-col-b");
      g.rows.forEach(function (r) { body.append(card(T, r)); });
      col.append(h, body);
      cols.append(col);
      var chip = el("button", "lv-bchip");
      chip.type = "button";
      chip.setAttribute("role", "tab");
      chip.append(label(g), el("span", "lv-count", String(g.rows.length)));
      chip.addEventListener("click", function () { show(i); chip.scrollIntoView({ block: "nearest", inline: "nearest" }); });
      chips.append(chip);
    });
    show(first < 0 ? 0 : first);
    if (!groups.length) cols.append(el("p", "muted", ""));
    wrap.append(chips, cols);
    return wrap;
  }

  /* ---------- Grouped ---------- */
  function buildGrouped(T, name) {
    var groups = groupRows(T.rows, "data-lv-group-" + name, T.order);
    var open = T.open;
    var any = groups.some(function (g) { return open.indexOf(g.key) > -1; });
    var wrap = el("div", "lv-groups");
    wrap.setAttribute("data-lv-for", T.key);
    groups.forEach(function (g) {
      var d = el("details", "lv-grp");
      d.open = !T.shut && (!any || open.indexOf(g.key) > -1);
      var s = el("summary", "lv-grp-h");
      s.append(el("span", "lv-grp-chev"), label(g, "span", "lv-grp-l"), stats(T, g.rows, "lv-grp-s"));
      var tbl = T.table.cloneNode(false);
      tbl.removeAttribute("data-lv-key");
      tbl.removeAttribute("id");
      tbl.hidden = false;
      tbl.append(T.thead.cloneNode(true));
      var tb = document.createElement("tbody");
      g.rows.forEach(function (r) { tb.append(r.cloneNode(true)); });
      tbl.append(tb);
      tbl.querySelectorAll("[data-lv-tableonly]").forEach(function (n) { n.remove(); });
      unid(tb, "-g-" + name);
      var box = el("div", "lv-grp-b");
      box.append(tbl);
      d.append(s, box);
      wrap.append(d);
    });
    return wrap;
  }

  /* ---------- List + preview ---------- */
  function buildPreview(T) {
    var wrap = el("div", "lv-split");
    var lst = el("div", "lv-plist");
    lst.setAttribute("role", "listbox");
    lst.tabIndex = 0;
    lst.setAttribute("aria-label", tr("lv.v.preview", "List + preview"));
    var pane = el("div", "lv-pane");
    pane.setAttribute("aria-live", "polite");
    var cache = {}, cur = -1, token = 0;
    var items = T.rows.map(function (r, i) {
      var c = card(T, r);
      c.classList.add("lv-pitem");
      c.id = "lv-" + T.key + "-o" + i;
      c.setAttribute("role", "option");
      c.removeAttribute("tabindex");
      c.addEventListener("click", function (e) {
        if (e.target.closest("a,button,summary,input,select,textarea,label,form,.lv-pv")) return;
        if (PHONE.matches) {   // phone: the card opens the row; a row with no page of its own unfolds in place
          if (r.getAttribute("data-lv-href")) return;
          var open = c.querySelector(".lv-pv");
          if (open) open.remove(); else { c.append(own(r)); relocalize(); }
          c.setAttribute("aria-expanded", open ? "false" : "true");
          return;
        }
        select(i, true);
      });
      lst.append(c);
      return c;
    });
    function own(r) {   // the row's own cells — every column, hidden ones too
      var art = el("article", "lv-pv");
      var head = el("div", "lv-pv-title");
      var prim = r.querySelector("[data-lv-primary]") || r.cells[0];
      if (prim) head.innerHTML = prim.innerHTML;
      art.append(head);
      var dl = el("dl", "lv-pv-facts");
      Array.from(r.cells).forEach(function (td, j) {
        if (td === prim || td.hasAttribute("data-lv-tableonly") || !td.innerHTML.trim()) return;   // an empty cell is no fact
        var th = T.heads[j];
        var row = el("div");
        var dt = el("dt");
        dt.append(label({ label: headText(th), i18n: headKey(th) }));
        var dd = el("dd");
        dd.innerHTML = td.innerHTML;
        row.append(dt, dd);
        dl.append(row);
      });
      art.append(dl);
      unid(art, "-pv");
      var href = r.getAttribute("data-lv-href");
      if (href) {
        var a = el("a", "btn btn-primary btn-sm lv-pv-open");
        a.href = href;
        a.append(label({ label: "Open", i18n: "lv.pv.open" }));
        art.append(a);
      }
      return art;
    }
    function render(i) {
      var r = T.rows[i], url = r.getAttribute("data-lv-preview"), my = ++token;
      if (!url) { pane.replaceChildren(own(r)); relocalize(); return; }
      if (cache[url]) { pane.innerHTML = cache[url]; relocalize(); return; }
      pane.classList.add("is-loading");
      fetch(url, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
        .then(function (res) { if (!res.ok) throw new Error(res.status); return res.text(); })
        .then(function (html) { cache[url] = html; if (my === token) { pane.innerHTML = html; relocalize(); } })
        .catch(function () { if (my === token) { pane.replaceChildren(own(r)); relocalize(); } })
        .then(function () { if (my === token) pane.classList.remove("is-loading"); });
    }
    function select(i, focus) {
      if (i < 0 || i >= items.length) return;
      if (cur > -1) items[cur].setAttribute("aria-selected", "false");
      cur = i;
      items[i].setAttribute("aria-selected", "true");
      lst.setAttribute("aria-activedescendant", items[i].id);
      items[i].scrollIntoView({ block: "nearest" });
      if (focus) lst.focus({ preventScroll: true });
      if (!PHONE.matches) render(i);
    }
    lst.addEventListener("keydown", function (e) {
      var k = e.key, n = items.length;
      if (k === "ArrowDown" || k === "ArrowUp" || k === "Home" || k === "End") {
        e.preventDefault();
        select(k === "Home" ? 0 : k === "End" ? n - 1 : Math.max(0, Math.min(n - 1, cur + (k === "ArrowDown" ? 1 : -1))));
      } else if (k === "Enter" && cur > -1) {
        e.preventDefault();
        go(T.rows[cur].getAttribute("data-lv-href"));
      }
    });
    var empty = el("p", "lv-pane-empty muted");
    empty.append(label({ label: "Select a row to preview it", i18n: "lv.pv.pick" }));
    pane.append(empty);
    wrap.append(lst, pane);
    if (items.length && !PHONE.matches) select(0, false);
    return wrap;
  }

  /* ---------- Table tools: columns + saved views ---------- */
  function applyCols(T) {
    var hidden = T.hidden;
    T.style.textContent = hidden.map(function (id) {
      var i = T.colIds.indexOf(id);
      return i < 0 || i === T.primary ? "" :
        '[data-lv-for="' + T.key + '"] [data-lv-ci="' + i + '"]{display:none!important}';
    }).join("\n");
    var n = T.bar.querySelector("[data-lv-hidden-n]");
    var count = hidden.filter(function (id) { return T.colIds.indexOf(id) > -1; }).length;
    if (n) { n.hidden = !count; n.textContent = count ? String(count) : ""; }
  }
  function buildColPicker(T) {
    var box = T.bar.querySelector("[data-lv-colpick]");
    if (!box) return;
    box.replaceChildren();
    T.heads.forEach(function (th, i) {
      if (i === T.primary || th.hasAttribute("data-lv-tableonly") || !headText(th)) return;   // action columns stay
      var id = T.colIds[i];
      var lab = el("label", "lv-check");
      var cb = el("input");
      cb.type = "checkbox";
      cb.checked = T.hidden.indexOf(id) < 0;
      cb.addEventListener("change", function () {
        T.hidden = T.hidden.filter(function (x) { return x !== id; });
        if (!cb.checked) T.hidden.push(id);
        store.set("lv:" + T.key + ":cols", JSON.stringify(T.hidden));
        applyCols(T);
      });
      lab.append(cb, label({ label: headText(th), i18n: headKey(th) }));
      box.append(lab);
    });
    var all = T.bar.querySelector("[data-lv-showall]");
    if (all) all.onclick = function () {
      T.hidden = [];
      store.set("lv:" + T.key + ":cols", null);
      applyCols(T);
      buildColPicker(T);
    };
  }
  function savedKey(T) { return "lv:" + T.key + ":saved"; }
  function buildSaved(T) {
    var box = T.bar.querySelector("[data-lv-saved]");
    if (!box) return;
    var saved = store.json(savedKey(T), []);
    if (!Array.isArray(saved)) saved = [];
    var emptyMsg = box.querySelector(".lv-empty");
    Array.from(box.querySelectorAll(".lv-saved-row")).forEach(function (n) { n.remove(); });
    if (emptyMsg) emptyMsg.hidden = saved.length > 0;
    saved.forEach(function (s, i) {
      if (!s || typeof s.name !== "string" || typeof s.qs !== "string") return;
      var row = el("div", "lv-saved-row");
      var a = el("a", "lv-saved-a", s.name);
      a.href = location.pathname + (s.qs ? "?" + s.qs.replace(/^\?/, "") : "");
      var x = el("button", "chip-x", "×");
      x.type = "button";
      x.setAttribute("aria-label", tr("lv.delete", "Delete") + " " + s.name);
      x.addEventListener("click", function () {
        saved.splice(i, 1);
        store.set(savedKey(T), JSON.stringify(saved));
        buildSaved(T);
      });
      row.append(a, x);
      box.insertBefore(row, emptyMsg || null);
    });
    var form = T.bar.querySelector("[data-lv-saveform]");
    if (form && !form.__lv) {
      form.__lv = true;
      form.addEventListener("submit", function (e) {
        e.preventDefault();
        var inp = form.querySelector("input");
        var name = (inp.value || "").trim().slice(0, 40);
        if (!name) return;
        var list2 = store.json(savedKey(T), []);
        if (!Array.isArray(list2)) list2 = [];
        list2 = list2.filter(function (s) { return s && s.name !== name; });
        list2.unshift({ name: name, qs: location.search.replace(/^\?/, "") });
        store.set(savedKey(T), JSON.stringify(list2.slice(0, 20)));
        inp.value = "";
        buildSaved(T);
      });
    }
  }

  /* ---------- keep ?view on links and GET forms back to this page ---------- */
  function syncUrl(T) {
    var g0 = T.groups.length ? T.groups[0].key : "";
    var set = function (u) {
      if (T.view === "table") u.searchParams.delete("view"); else u.searchParams.set("view", T.view);
      if (T.view === "grouped" && T.group !== g0) u.searchParams.set("group", T.group);
      else u.searchParams.delete("group");
    };
    try {
      var here = new URL(location.href);
      set(here);
      history.replaceState(history.state, "", here.pathname + here.search + here.hash);
      document.querySelectorAll(".content a[href]").forEach(function (a) {
        if (a.closest(".lv-bar,.lv-host") || a.hasAttribute("data-file-download")) return;
        var u = new URL(a.getAttribute("href"), location.href);
        if (u.origin !== location.origin || u.pathname !== location.pathname) return;
        set(u);
        a.setAttribute("href", u.pathname + u.search + u.hash);
      });
      document.querySelectorAll(".content form").forEach(function (f) {
        if ((f.method || "get").toLowerCase() !== "get" || f.closest(".lv-bar")) return;
        var u = new URL(f.getAttribute("action") || location.href, location.href);
        if (u.pathname !== location.pathname) return;
        ["view", "group"].forEach(function (k) {
          var v = k === "view" ? (T.view !== "table" ? T.view : "") :
            (T.view === "grouped" && T.group !== g0 ? T.group : "");
          var inp = f.querySelector('input[type=hidden][name="' + k + '"]');
          if (!v) { if (inp) inp.remove(); return; }
          if (!inp) { inp = el("input"); inp.type = "hidden"; inp.name = k; f.append(inp); }
          inp.value = v;
        });
      });
    } catch (e) { /* a malformed href never blocks the view */ }
  }

  /* ---------- switching ---------- */
  function setView(T, v, remember) {
    if (T.offered.indexOf(v) < 0) v = "table";
    T.view = v;
    if (remember) store.set("lv:" + T.key + ":view", v === "table" ? null : v);
    T.bar.querySelectorAll("[data-lv-view]").forEach(function (a) {
      a.setAttribute("aria-checked", a.dataset.lvView === v ? "true" : "false");
    });
    var cur = T.bar.querySelector(".lv-cur");
    if (cur) { cur.setAttribute("data-i18n", "lv.v." + v); cur.textContent = tr("lv.v." + v, T.names[v]); }
    T.bar.querySelectorAll("[data-lv-tools]").forEach(function (n) { n.hidden = n.getAttribute("data-lv-tools") !== v; });
    T.table.hidden = v !== "table";
    document.querySelectorAll('[data-lv-tableonly="' + T.key + '"]').forEach(function (n) {
      if (!T.table.contains(n)) n.hidden = v !== "table";
    });
    var node = null;
    if (v === "board") node = T.built.board || (T.built.board = buildBoard(T));
    else if (v === "grouped") node = T.built["g:" + T.group] || (T.built["g:" + T.group] = buildGrouped(T, T.group));
    else if (v === "preview") node = T.built.preview || (T.built.preview = buildPreview(T));
    T.host.replaceChildren();
    if (node) T.host.append(node);
    relabel(T);
    T.host.hidden = !node;
    T.host.setAttribute("data-view", v);
    if (T.seg) Array.from(T.seg.children).forEach(function (b) {
      var on = b.dataset.g === T.group;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    syncUrl(T);
    relocalize();
  }

  // Grouped views clone rows; their phone-card labels follow the heads once app.js translates them
  function relabel(T) {
    if (!T.host) return;
    var hs = T.heads.map(headText);
    T.host.querySelectorAll("td[data-lv-ci]").forEach(function (td) {
      setLabel(td, hs[td.getAttribute("data-lv-ci")] || "");
    });
  }

  function init(table) {
    var key = table.getAttribute("data-lv-key");
    var bar = document.querySelector('[data-lv-bar="' + key + '"]');
    var tbody = table.tBodies[0];
    if (!bar || !tbody || !table.tHead) return;
    var T = {
      key: key, table: table, bar: bar, thead: table.tHead,
      rows: Array.from(tbody.rows),
      heads: Array.from(table.tHead.rows[0].cells),
      order: list(table.getAttribute("data-lv-order")),
      open: list(table.getAttribute("data-lv-open")),
      shut: table.hasAttribute("data-lv-shut"),
      groups: list(table.getAttribute("data-lv-groups")).map(parse),
      totalLabel: table.getAttribute("data-lv-total") ? parse("|" + table.getAttribute("data-lv-total")) : null,
      built: {}, names: { table: "Table", board: "Board", grouped: "Grouped", preview: "List + preview" }
    };
    T.colIds = T.heads.map(function (th, i) { return th.getAttribute("data-lv-col") || String(i); });
    T.primary = Math.max(0, T.heads.findIndex(function (th, i) {
      return T.rows[0] && T.rows[0].cells[i] && T.rows[0].cells[i].hasAttribute("data-lv-primary");
    }));
    table.setAttribute("data-lv-for", key);
    // column ids on every cell (column picker), labels on every cell (generic phone cards)
    var labelCells = function () {
      T.heads.forEach(function (th, i) { th.setAttribute("data-lv-ci", i); });
      var hs = T.heads.map(headText);
      T.rows.forEach(function (r) {
        Array.from(r.cells).forEach(function (td, i) {
          td.setAttribute("data-lv-ci", i);
          setLabel(td, hs[i] || "");
        });
      });
      relabel(T);
    };
    labelCells();
    if (window.MutationObserver) new MutationObserver(labelCells).observe(T.thead, { subtree: true, childList: true, characterData: true });
    if (table.getAttribute("data-lv-cards") !== "own" && !table.classList.contains("tbl-stack")) table.classList.add("lv-cards");

    T.offered = ["table"];
    if (T.rows.some(function (r) { return r.hasAttribute("data-lv-board"); })) T.offered.push("board");
    if (T.groups.length) T.offered.push("grouped");
    T.offered.push("preview");
    bar.querySelectorAll("[data-lv-view]").forEach(function (a) {
      if (T.offered.indexOf(a.dataset.lvView) < 0) a.hidden = true;
    });

    T.style = el("style");
    T.style.setAttribute("data-lv-style", key);
    document.head.append(T.style);
    T.hidden = store.json("lv:" + key + ":cols", []);
    if (!Array.isArray(T.hidden)) T.hidden = [];
    applyCols(T);
    buildColPicker(T);
    buildSaved(T);

    T.host = el("div", "lv-host");
    T.host.hidden = true;
    T.host.setAttribute("data-lv-for", key);
    table.after(T.host);

    var q = new URLSearchParams(location.search);
    var gnames = T.groups.map(function (g) { return g.key; });
    var g = q.get("group") || store.get("lv:" + key + ":group");
    T.group = gnames.indexOf(g) > -1 ? g : (gnames[0] || "");
    T.seg = bar.querySelector("[data-lv-groupseg]");
    if (T.seg) {
      T.seg.setAttribute("aria-label", tr("lv.group_by", "Group by"));
      T.groups.forEach(function (gr) {
        var b = el("button");
        b.type = "button";
        b.dataset.g = gr.key;
        b.append(label(gr));
        b.addEventListener("click", function () {
          T.group = gr.key;
          store.set("lv:" + key + ":group", gr.key === gnames[0] ? null : gr.key);
          setView(T, "grouped", false);
        });
        T.seg.append(b);
      });
    }

    bar.addEventListener("click", function (e) {
      var a = e.target.closest("[data-lv-view]");
      if (!a) return;
      e.preventDefault();
      var m = a.closest("details");
      if (m) m.open = false;
      setView(T, a.dataset.lvView, true);
      var s = bar.querySelector(".lv-menu-btn");
      if (s) s.focus();
    });
    bar.hidden = false;
    var v = q.get("view");
    var fromUrl = VIEWS.indexOf(v) > -1;
    setView(T, fromUrl ? v : (store.get("lv:" + key + ":view") || "table"), fromUrl);
  }

  // menus: one open at a time; Escape and an outside click close them
  document.addEventListener("click", function (e) {
    document.querySelectorAll(".lv-menu[open]").forEach(function (d) { if (!d.contains(e.target)) d.open = false; });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    document.querySelectorAll(".lv-menu[open]").forEach(function (d) {
      d.open = false;
      var s = d.querySelector("summary");
      if (s) s.focus();
    });
  });

  function boot() {
    document.querySelectorAll("table[data-lv-key]").forEach(function (t) {
      try { init(t); } catch (e) { t.hidden = false; if (window.console) console.error("table-views", e); }
    });
    document.documentElement.classList.remove("lv-boot");
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
