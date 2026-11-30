/* TC Platform — messages, on every page for a signed-in user (loaded by base.html
   when chat_on): the unread badge, the inbox filter, the "new chat" / "add people"
   picker and the Share sheet.

   [data-chat-new]                    opens the picker; one person -> direct chat,
                                      several -> a group (optional name).
   [data-chat-share]                  opens a small menu: send in chat (the Share
                                      sheet for data-share-kind / data-share-id,
                                      label: data-share-label), share outside (the
                                      phone's own share sheet: WhatsApp, email...) and
                                      copy the page link.
   window.tcChat.pick({add: fn})      the picker in "add people" mode (thread page).

   Unread: GET /chat/unread every 20 s while the tab is visible, at once when it
   becomes visible, and when the service worker relays a chat push. User text is
   always set with textContent, never as HTML. */
(function () {
  "use strict";
  if (window.tcChat) return;
  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var GROUP_MAX = 20;

  function tt(k, f) { var v = window.tcT ? window.tcT(k) : k; return v === k ? f : v; }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function tx(tag, cls, key, fallback) {
    var n = el(tag, cls, tt(key, fallback));
    n.setAttribute("data-i18n", key);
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
  function toast(msg, type) { if (window.tcToast) window.tcToast(msg, type || ""); }

  function api(method, url, body) {
    var o = { method: method, credentials: "same-origin", headers: { "Accept": "application/json" } };
    if (method !== "GET") {
      o.headers["Content-Type"] = "application/json";
      o.headers["X-CSRF-Token"] = CSRF;
      o.body = JSON.stringify(body || {});
    }
    return fetch(url, o).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: "http_" + r.status }; })
        .then(function (j) { j = j || {}; j._status = r.status; return j; });
    }, function () { return { ok: false, error: "network" }; });
  }

  function errText(code) {
    switch (code) {
      case "too_many": return tt("chat.err.too_many", "A group holds 20 people at most.");
      case "no_one": case "unknown_user": return tt("chat.err.no_one", "Choose someone first.");
      case "too_long": return tt("chat.err.too_long", "That message is too long.");
      case "too_large": return tt("chat.err.too_large", "That file is too big. Photos up to 2 MB, files up to 8 MB.");
      case "bad_type": return tt("chat.err.bad_type", "This file cannot be sent. Send a photo, PDF, Excel, Word or CSV file.");
      case "slow_down": return tt("chat.err.slow", "You are sending too fast. Wait a minute and try again.");
      case "quota": return tt("chat.err.quota", "You sent a lot of files today. Try again later.");
      case "network": return tt("chat.err.network", "No connection. Check the Wi-Fi and try again.");
      case "not_found": return tt("chat.err.gone", "This chat is not available any more.");
      default: return tt("chat.err.generic", "That did not work. Please try again.");
    }
  }

  /* ------------------------------------------------------------ unread badge */
  var busy = false, lastCheck = 0;
  function paintBadge(n) {
    var b = document.getElementById("chatBadge");
    if (!b) return;
    b.hidden = !n;
    b.textContent = n > 99 ? "99+" : String(n || "");
    var btn = document.getElementById("chatBtn");
    if (btn) btn.setAttribute("aria-label", tt("chat.title", "Messages") + (n ? " (" + n + ")" : ""));
  }
  function checkUnread() {
    if (busy || document.visibilityState === "hidden") return;
    busy = true; lastCheck = Date.now();
    api("GET", "/chat/unread").then(function (j) { busy = false; if (j.ok) paintBadge(j.n || 0); });
  }
  document.addEventListener("visibilitychange", function () { if (document.visibilityState === "visible") checkUnread(); });
  if (navigator.serviceWorker) {
    navigator.serviceWorker.addEventListener("message", function (e) {
      if (e.data && e.data.type === "tc-chat") { lastCheck = 0; busy = false; checkUnread(); }
    });
  }
  setInterval(function () { if (Date.now() - lastCheck >= 19000) checkUnread(); }, 5000);

  /* ------------------------------------------------------------ inbox filter */
  function initInbox() {
    var f = document.getElementById("chatFind");
    if (!f) return;
    var rows = document.querySelectorAll("#chatInbox .chat-item");
    var none = document.getElementById("chatFindNone");
    f.addEventListener("input", function () {
      var q = f.value.trim().toLowerCase(), shown = 0;
      rows.forEach(function (r) {
        var on = !q || (r.getAttribute("data-find") || "").indexOf(q) >= 0;
        r.hidden = !on; if (on) shown++;
      });
      if (none) none.hidden = shown > 0;
    });
  }

  /* ------------------------------------------------------------ picker / share sheet */
  var pk = null;

  function buildPicker() {
    var d = el("dialog", "tc-dialog call-pick chat-pick");
    d.setAttribute("aria-labelledby", "chatPickT");
    var head = el("div", "cp-head");
    var h = el("h3"); h.id = "chatPickT";
    var x = el("button", "icon-btn cp-x"); x.type = "button";
    x.appendChild(icon("x")); x.appendChild(tx("span", "sr-only", "chat.close", "Close"));
    head.appendChild(h); head.appendChild(x);
    var ctx = el("div", "cp-ctx"); ctx.hidden = true;
    var chips = el("div", "chips cp-chips"); chips.setAttribute("aria-live", "polite");
    var wrap = el("div", "cp-search");
    wrap.appendChild(icon("search"));
    var inp = el("input"); inp.type = "search"; inp.autocomplete = "off"; inp.spellcheck = false;
    inp.setAttribute("data-i18n-ph", "chat.search_ph");
    inp.placeholder = tt("chat.search_ph", "Type a name…");
    inp.setAttribute("aria-label", tt("chat.search_ph", "Type a name…"));
    wrap.appendChild(inp);
    var list = el("div", "cp-list"); list.setAttribute("role", "group");
    var title = el("input", "chat-pick-title"); title.type = "text"; title.maxLength = 80;
    title.setAttribute("data-i18n-ph", "chat.group_name_ph");
    title.placeholder = tt("chat.group_name_ph", "Group name (optional)");
    title.setAttribute("aria-label", title.placeholder);
    var note = el("textarea", "chat-pick-note"); note.rows = 2; note.maxLength = 1000;
    note.setAttribute("data-i18n-ph", "chat.note_ph");
    note.placeholder = tt("chat.note_ph", "Add a note (optional)");
    note.setAttribute("aria-label", note.placeholder);
    var warn = el("div", "chat-pick-warn"); warn.hidden = true; warn.setAttribute("role", "status");
    var warnT = el("p");
    var forceL = el("label", "chat-pick-force");
    var force = el("input"); force.type = "checkbox";
    forceL.appendChild(force); forceL.appendChild(tx("span", "", "chat.share_force", "Send to them anyway (they still cannot open it)"));
    warn.appendChild(warnT); warn.appendChild(forceL);
    var foot = el("div", "cp-foot");
    var go = el("button", "btn btn-primary btn-block cp-go"); go.type = "button";
    var goI = icon("chat"); go.appendChild(goI); var goT = el("span"); go.appendChild(goT);
    foot.appendChild(go);
    [head, ctx, chips, wrap, list, title, note, warn, foot].forEach(function (n) { d.appendChild(n); });
    document.body.appendChild(d);

    var st = { d: d, h: h, inp: inp, list: list, chips: chips, ctx: ctx, title: title, note: note, warn: warn,
               warnT: warnT, force: force, go: go, goI: goI, goT: goT, sel: [], chats: [], selChats: [],
               results: null, opts: {}, seq: 0, timer: 0, checkSeq: 0, checkTimer: 0, check: {} };

    x.addEventListener("click", function () { d.close(); });
    d.addEventListener("click", function (e) { if (e.target === d) d.close(); });
    inp.addEventListener("input", function () { clearTimeout(st.timer); st.timer = setTimeout(search, 220); });
    inp.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); var f = list.querySelector(".cp-person"); if (f) f.click(); }
    });
    force.addEventListener("change", paint);
    go.addEventListener("click", function () {
      if (go.disabled) return;
      go.disabled = true; go.classList.add("is-loading");
      var done = function () { go.disabled = false; go.classList.remove("is-loading"); };
      var o = st.opts, users = st.sel.map(function (p) { return p.username; });
      var p;
      if (o.share) {
        p = api("POST", "/chat/share", { kind: o.share.kind, id: o.share.id, to: users,
                                         threads: st.selChats.slice(), note: note.value, force: force.checked })
          .then(function (j) {
            if (!j.ok) { toast(errText(j.error), "error"); return false; }
            var msg = tt("chat.share_sent", "Sent to {n}.").replace("{n}", (j.sent || []).join(", "));
            if (j.skipped && j.skipped.length) msg += " " + tt("chat.share_skipped", "Not sent to: {n}.").replace("{n}", j.skipped.join(", "));
            toast(j.sent && j.sent.length ? msg : tt("chat.share_none", "Nothing was sent."), j.sent && j.sent.length ? "success" : "error");
            return true;
          });
      } else if (o.add) {
        p = Promise.resolve(o.add(users));
      } else {
        p = api("POST", "/chat/start", { to: users, title: title.value }).then(function (j) {
          if (j.ok && j.url) { location.href = j.url; return "nav"; }
          toast(errText(j.error), "error"); return false;
        });
      }
      p.then(function (ok) { if (ok !== "nav") done(); if (ok && ok !== "nav") d.close(); });
    });

    function search() {
      var q = inp.value.trim(), my = ++st.seq;
      if (!q) { st.results = null; paint(); return; }
      api("GET", "/chat/people?q=" + encodeURIComponent(q)).then(function (j) {
        if (my !== st.seq) return;
        st.results = j.ok ? j.people || [] : [];
        paint();
      });
    }
    function cap() { return st.opts.share ? 20 : (st.opts.add ? st.opts.room || 0 : GROUP_MAX - 1); }
    function isSel(u) { return st.sel.some(function (p) { return p.username === u; }); }
    function toggle(p) {
      if (isSel(p.username)) st.sel = st.sel.filter(function (s) { return s.username !== p.username; });
      else if (st.sel.length + st.selChats.length < cap()) st.sel.push(p);
      else { toast(errText("too_many"), "error"); return; }
      changed();
    }
    function toggleChat(c) {
      var i = st.selChats.indexOf(c.id);
      if (i >= 0) st.selChats.splice(i, 1);
      else if (st.sel.length + st.selChats.length < cap()) st.selChats.push(c.id);
      changed();
    }
    function changed() { paint(); if (st.opts.share) { clearTimeout(st.checkTimer); st.checkTimer = setTimeout(recheck, 250); } }
    // Share: ask the server who can open the record (the same check the page makes)
    function recheck() {
      var my = ++st.checkSeq, users = st.sel.map(function (p) { return p.username; });
      if (!users.length && !st.selChats.length) { st.check = {}; paint(); return; }
      api("POST", "/chat/share/check", { kind: st.opts.share.kind, id: st.opts.share.id, to: users, threads: st.selChats })
        .then(function (j) {
          if (my !== st.checkSeq) return;
          st.check = {};
          (j.targets || []).forEach(function (t) { st.check[t.key] = t; });
          paint();
        });
    }
    function row(label, sub, on, blocked, av, fn, ic) {
      var b = el("button", "cp-person" + (on ? " on" : "") + (blocked ? " is-blocked" : "")); b.type = "button";
      b.setAttribute("aria-pressed", on ? "true" : "false");
      var a = el("span", "cp-av"); a.setAttribute("aria-hidden", "true");
      if (av) a.textContent = av; else a.appendChild(icon(ic || "chat"));
      var who = el("span", "cp-who");
      who.appendChild(el("b", "", label));
      if (sub) who.appendChild(el("small", "muted", sub));
      if (blocked) who.appendChild(el("small", "chat-blocked", blocked));
      var tick = el("span", "cp-tick"); tick.appendChild(icon("check"));
      b.appendChild(a); b.appendChild(who); b.appendChild(tick);
      b.addEventListener("click", fn);
      st.list.appendChild(b);
    }
    function blockedText(t) {
      if (!t || t.ok) return "";
      return tt("chat.cannot_open", "Cannot open it") + (t.blocked && t.blocked.length > 1 ? ": " + t.blocked.join(", ") : "");
    }
    function paint() {
      var o = st.opts;
      st.chips.textContent = "";
      st.sel.forEach(function (p) {
        var c = el("span", "chip", p.name);
        var rm = el("button", "chip-x"); rm.type = "button";
        rm.setAttribute("aria-label", tt("chat.remove", "Remove") + " " + p.name);
        rm.appendChild(icon("x"));
        rm.addEventListener("click", function () { toggle(p); st.inp.focus(); });
        c.appendChild(rm); st.chips.appendChild(c);
      });
      st.list.textContent = "";
      var ex = o.exclude || [];
      var ppl = (st.results || []).filter(function (p) { return ex.indexOf(p.username) < 0; });
      // chosen people stay visible (with their marker) while searching for more
      st.sel.forEach(function (p) { if (!ppl.some(function (q) { return q.username === p.username; })) ppl.unshift(p); });
      if (o.share && !st.results && st.chats.length) {
        st.list.appendChild(tx("p", "cp-label muted", "chat.recent", "Recent chats"));
        st.chats.forEach(function (c) {
          row(c.title, c.kind === "group" ? tt("chat.group", "Group") : "", st.selChats.indexOf(c.id) >= 0,
              blockedText(st.check["t:" + c.id]), c.kind === "group" ? "" : initials(c.title), function () { toggleChat(c); }, "users");
        });
      }
      if (st.results && !st.results.length) st.list.appendChild(tx("p", "cp-empty muted", "chat.no_people", "Nobody found with that name."));
      else if (!ppl.length && !(o.share && st.chats.length)) st.list.appendChild(tx("p", "cp-empty muted", "chat.search_hint", "Search by name or username."));
      if (ppl.length && st.results) st.list.appendChild(tx("p", "cp-label muted", "chat.people", "People"));
      ppl.forEach(function (p) {
        row(p.name, p.name !== p.username ? p.username : "", isSel(p.username),
            blockedText(st.check["u:" + p.username]), initials(p.name), function () { toggle(p); });
      });
      var n = st.sel.length + st.selChats.length;
      st.title.hidden = !!(o.share || o.add) || st.sel.length < 2;
      st.note.hidden = !o.share;
      var keys = st.sel.map(function (p) { return "u:" + p.username; })
        .concat(st.selChats.map(function (id) { return "t:" + id; }));
      var blocked = keys.filter(function (k) { return st.check[k] && !st.check[k].ok; });
      st.warn.hidden = !(o.share && blocked.length);
      if (!st.warn.hidden) {
        st.warnT.textContent = tt("chat.share_warn", "Some people cannot open this record. They will be skipped unless you tick the box.");
      }
      if (!blocked.length) st.force.checked = false;
      var sendable = n - (st.force.checked ? 0 : blocked.length);
      st.go.disabled = o.share ? sendable < 1 : !n;
      st.goI.querySelector("use").setAttribute("href", "#i-" + (o.share ? "send" : (o.add ? "user-plus" : "chat")));
      st.goT.textContent = o.share ? tt("chat.share_go", "Send")
        : (o.add ? tt("chat.add_go", "Add to the group")
           : (st.sel.length > 1 ? tt("chat.go_group", "Start group chat") : tt("chat.go", "Start chat")));
    }
    st.paint = paint;
    return st;
  }

  // opts: {add: fn(usernames)->Promise, exclude: [usernames], room: places left}
  //    or {share: {kind, id, label}}
  function pick(opts) {
    opts = opts || {};
    if (!pk) pk = buildPicker();
    pk.opts = opts;
    pk.sel = []; pk.selChats = []; pk.results = null; pk.check = {}; pk.chats = [];
    pk.inp.value = ""; pk.title.value = ""; pk.note.value = ""; pk.force.checked = false;
    var key = opts.share ? "chat.share_title" : (opts.add ? "chat.add" : "chat.new");
    pk.h.setAttribute("data-i18n", key);
    pk.h.textContent = opts.share ? tt(key, "Share") : (opts.add ? tt(key, "Add people") : tt(key, "New chat"));
    pk.ctx.hidden = !opts.share;
    pk.ctx.textContent = "";
    if (opts.share) {
      pk.ctx.appendChild(icon("report"));
      pk.ctx.appendChild(el("span", "", (opts.share.kind === "ticket" ? tt("chat.ref.ticket", "Maintenance ticket")
                                                                       : tt("chat.ref.pr", "Purchase request")) + " " + (opts.share.label || "")));
      api("GET", "/chat/recent").then(function (j) { if (pk.opts === opts && j.ok) { pk.chats = j.chats || []; pk.paint(); } });
    }
    pk.paint();
    if (!pk.d.open) pk.d.showModal();
    if (window.matchMedia("(min-width: 768px)").matches) pk.inp.focus();
  }

  /* ------------------------------------------------------------ share menu */
  // The button sits on the record's own page, so that page (no query / hash) is the link.
  // Whoever opens it still has to sign in and pass the record's own access check.
  var sm = null;
  function shareLink() { return location.origin + location.pathname; }
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (ok, no) {   // plain-http LAN (beta): the old way
      var ta = el("textarea"); ta.value = text; ta.setAttribute("readonly", "");
      ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
      document.body.appendChild(ta); ta.select();
      var done = false; try { done = document.execCommand("copy"); } catch (e) {}
      ta.remove(); if (done) ok(); else no(new Error("copy"));
    });
  }
  function copyLink() {
    copyText(shareLink()).then(function () { toast(tt("chat.link_copied", "Link copied."), "success"); },
                               function () { toast(tt("chat.copy_failed", "Could not copy the link."), "error"); });
  }
  function closeShare(back) {
    if (!sm || sm.m.hidden) return;
    sm.m.hidden = true; sm.btn.setAttribute("aria-expanded", "false");
    if (back) sm.btn.focus();
  }
  function shareMenu(b) {
    if (!sm) {
      var m = el("div", "chat-share-menu"); m.setAttribute("role", "menu"); m.hidden = true;
      var item = function (key, fallback, ic, act) {
        var x = el("button", "", null); x.type = "button"; x.setAttribute("role", "menuitem"); x.setAttribute("data-act", act);
        x.appendChild(icon(ic)); x.appendChild(tx("span", "", key, fallback)); m.appendChild(x); return x;
      };
      item("chat.share_in_chat", "Send in chat", "chat", "chat");
      var out = item("chat.share_out", "Share outside (WhatsApp, email…)", "share", "out");
      item("chat.copy_link", "Copy link", "link", "copy");
      sm = { m: m, btn: null, out: out };
      m.addEventListener("click", function (e) {
        var x = e.target.closest("[data-act]"); if (!x) return;
        var btn = sm.btn, act = x.getAttribute("data-act"), label = btn.getAttribute("data-share-label") || document.title;
        closeShare(false);
        if (act === "chat") {
          pick({ share: { kind: btn.getAttribute("data-share-kind"), id: Number(btn.getAttribute("data-share-id")),
                          label: btn.getAttribute("data-share-label") || "" } });
        } else if (act === "out") {
          navigator.share({ title: label, text: label, url: shareLink() }).catch(function (err) {
            if (!err || err.name !== "AbortError") copyLink();   // AbortError: they closed the sheet
          });
        } else {
          copyLink();
        }
      });
      m.addEventListener("keydown", function (e) {
        if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
        var items = [].slice.call(m.querySelectorAll("button:not([hidden])")), i = items.indexOf(document.activeElement);
        e.preventDefault(); items[(i + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus();
      });
      document.body.appendChild(m);
      document.addEventListener("click", function (e) {
        if (sm.m.hidden || sm.m.contains(e.target)) return;
        if (e.target.closest && e.target.closest("[data-chat-share]") === sm.btn) return;
        closeShare(false);
      });
      document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeShare(true); });
      window.addEventListener("resize", function () { closeShare(false); });
      window.addEventListener("scroll", function (e) { if (!sm.m.contains(e.target)) closeShare(false); }, true);
    }
    if (!sm.m.hidden && sm.btn === b) { closeShare(false); return; }
    if (sm.btn && sm.btn !== b) sm.btn.setAttribute("aria-expanded", "false");
    sm.btn = b; b.setAttribute("aria-haspopup", "menu"); b.setAttribute("aria-expanded", "true");
    sm.out.hidden = !navigator.share;   // desktops without a share sheet: Copy link covers it
    var mm = sm.m; mm.hidden = false;
    // fixed, under the button (above it when there is no room), kept inside the screen
    var r = b.getBoundingClientRect(), w = mm.offsetWidth, h = mm.offsetHeight, vw = document.documentElement.clientWidth;
    var left = document.documentElement.dir === "rtl" ? r.right - w : r.left;
    mm.style.left = Math.max(8, Math.min(left, vw - w - 8)) + "px";
    mm.style.top = (r.bottom + 6 + h > innerHeight && r.top - 6 - h > 0 ? r.top - 6 - h : r.bottom + 6) + "px";
    var first = mm.querySelector("button:not([hidden])"); if (first) first.focus({ preventScroll: true });
  }

  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-chat-new],[data-chat-share]");
    if (!b) return;
    e.preventDefault();
    if (b.hasAttribute("data-chat-share")) shareMenu(b);
    else pick({});
  });

  function boot() { initInbox(); setTimeout(checkUnread, 600); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();

  window.tcChat = { pick: pick, api: api, tt: tt, el: el, tx: tx, icon: icon, initials: initials,
                    errText: errText, toast: toast, refresh: function () { lastCheck = 0; busy = false; checkUnread(); },
                    paintBadge: paintBadge };
})();
