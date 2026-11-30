/* TC Platform — calls, on every page for a signed-in user (loaded by base.html
   when calls_on): the "new call" picker and the incoming-call ring.

   window.tcCalls.pick(opts)  opens the people picker (also used by the room's
                              "add person", with opts.invite).
   window.tcCalls.start(...)  starts a call and goes to its room.
   [data-call-start]          any button: opens the picker, preset from
                              data-call-people / data-call-ctx (JSON).
   [data-call-now]            same data, but calls at once in data-call-mode.

   Ringing: GET /calls/ring every 15 s while the tab is visible, at once when it
   becomes visible, and when the service worker relays a call push. No sockets:
   production runs one worker, so everything is a short request. */
(function () {
  "use strict";
  if (window.tcCalls) return;
  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var MAX = 4;                      // people in one call, me included
  var RING_MS = 45000;              // the server's RING_SECONDS
  var LS_MODE = "tc-call-mode";

  function tt(k, f) { var v = window.tcT ? window.tcT(k) : k; return v === k ? f : v; }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function tx(tag, cls, key, fallback) {   // translated text that re-translates on a language switch
    var n = el(tag, cls, tt(key, fallback));
    n.setAttribute("data-i18n", key);
    return n;
  }
  function icon(name, cls) {
    var s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    s.setAttribute("class", "ico" + (cls ? " " + cls : ""));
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
  function parseJSON(s, dflt) { try { return s ? JSON.parse(s) : dflt; } catch (e) { return dflt; } }
  function getMode() { try { return localStorage.getItem(LS_MODE) === "audio" ? "audio" : "video"; } catch (e) { return "video"; } }
  function setMode(m) { try { localStorage.setItem(LS_MODE, m); } catch (e) { /* private mode */ } }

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
      case "too_many": case "full": return tt("calls.err.full", "A call holds 4 people at most.");
      case "no_one": case "unknown_user": return tt("calls.err.no_one", "Choose who to call first.");
      case "ended": return tt("calls.err.ended", "This call has already ended.");
      case "network": return tt("calls.err.network", "No connection. Check the Wi-Fi and try again.");
      case "slow_down": return tt("calls.err.slow", "Too many calls in a short time. Wait a minute and try again.");
      default: return tt("calls.err.generic", "That did not work. Please try again.");
    }
  }

  function start(people, mode, ctx) {
    var body = { to: people.map(function (p) { return p.username; }), mode: mode === "audio" ? "audio" : "video" };
    if (ctx && ctx.kind) { body.context_kind = ctx.kind; body.context_ref = ctx.ref || ""; }   // the server names it
    return api("POST", "/calls/start", body).then(function (j) {
      if (j.ok && j.url) { location.href = j.url; return true; }
      toast(errText(j.error), "error");
      return false;
    });
  }

  /* ------------------------------------------------------------ picker */
  var pk = null;   // the one picker dialog, built on first use

  function buildPicker() {
    var d = el("dialog", "tc-dialog call-pick");
    d.setAttribute("aria-labelledby", "callPickT");
    var head = el("div", "cp-head");
    var h = tx("h3", "", "calls.new", "New call"); h.id = "callPickT";
    var x = el("button", "icon-btn cp-x"); x.type = "button";
    x.appendChild(icon("x")); x.appendChild(tx("span", "sr-only", "calls.close", "Close"));
    head.appendChild(h); head.appendChild(x);
    var ctx = el("div", "cp-ctx"); ctx.hidden = true;
    var chips = el("div", "chips cp-chips"); chips.setAttribute("aria-live", "polite");
    var wrap = el("div", "cp-search");
    wrap.appendChild(icon("search"));
    var inp = el("input"); inp.type = "search"; inp.autocomplete = "off"; inp.spellcheck = false;
    inp.setAttribute("data-i18n-ph", "calls.search_ph");
    inp.placeholder = tt("calls.search_ph", "Type a name…");
    inp.setAttribute("aria-label", tt("calls.search_ph", "Type a name…"));
    wrap.appendChild(inp);
    var cap = el("p", "cp-cap muted");
    var list = el("div", "cp-list"); list.setAttribute("role", "group");
    list.setAttribute("aria-label", tt("calls.people", "People"));
    var modeRow = el("div", "cp-modes"); modeRow.setAttribute("role", "radiogroup");
    modeRow.setAttribute("aria-label", tt("calls.kind", "Kind of call"));
    function modeBtn(m, ic, key, fb) {
      var b = el("button", "cp-mode"); b.type = "button"; b.setAttribute("role", "radio");
      b.dataset.mode = m; b.appendChild(icon(ic)); b.appendChild(tx("span", "", key, fb));
      modeRow.appendChild(b); return b;
    }
    modeBtn("video", "video", "calls.video", "Video");
    modeBtn("audio", "phone", "calls.voice", "Voice only");
    var foot = el("div", "cp-foot");
    var go = el("button", "btn btn-primary btn-block cp-go"); go.type = "button";
    go.appendChild(icon("phone")); var goT = el("span"); go.appendChild(goT);
    foot.appendChild(go);
    [head, ctx, chips, wrap, cap, list, modeRow, foot].forEach(function (n) { d.appendChild(n); });
    document.body.appendChild(d);

    var st = { d: d, inp: inp, list: list, chips: chips, cap: cap, ctx: ctx, go: go, goT: goT,
               modeRow: modeRow, sel: [], suggest: [], results: null, opts: {}, mode: "video", seq: 0, timer: 0 };

    x.addEventListener("click", function () { d.close(); });
    d.addEventListener("click", function (e) { if (e.target === d) d.close(); });   // tap on the backdrop
    inp.addEventListener("input", function () {
      clearTimeout(st.timer);
      st.timer = setTimeout(search, 220);
    });
    inp.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); var f = list.querySelector(".cp-person"); if (f) f.click(); }
    });
    modeRow.addEventListener("click", function (e) {
      var b = e.target.closest(".cp-mode"); if (b) { st.mode = b.dataset.mode; setMode(st.mode); paint(); }
    });
    modeRow.addEventListener("keydown", function (e) {
      if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].indexOf(e.key) < 0) return;
      e.preventDefault();
      st.mode = st.mode === "video" ? "audio" : "video"; setMode(st.mode); paint();
      modeRow.querySelector('[data-mode="' + st.mode + '"]').focus();
    });
    go.addEventListener("click", function () {
      if (!st.sel.length || go.disabled) return;
      go.disabled = true; go.classList.add("is-loading");
      var done = function () { go.disabled = false; go.classList.remove("is-loading"); };
      if (st.opts.invite) {
        Promise.resolve(st.opts.invite(st.sel.slice())).then(function (ok) { done(); if (ok !== false) d.close(); });
      } else {
        start(st.sel, st.mode, st.opts.ctx).then(function (ok) { if (!ok) done(); });
      }
    });
    function search() {
      var q = inp.value.trim();
      var my = ++st.seq;
      if (!q) { st.results = null; paint(); return; }
      api("GET", "/calls/people?q=" + encodeURIComponent(q)).then(function (j) {
        if (my !== st.seq) return;           // a newer search is on its way
        st.results = j.ok ? j.people || [] : [];
        paint();
      });
    }
    function cap_() { return st.opts.room ? st.opts.room : MAX - 1; }
    function isSel(u) { return st.sel.some(function (p) { return p.username === u; }); }
    function toggle(p) {
      if (isSel(p.username)) st.sel = st.sel.filter(function (s) { return s.username !== p.username; });
      else if (st.sel.length < cap_()) st.sel.push(p);
      else { toast(errText("full"), "error"); return; }
      paint();
    }
    function paint() {
      // chips: who is chosen
      st.chips.textContent = "";
      st.sel.forEach(function (p) {
        var c = el("span", "chip", p.name);
        var rm = el("button", "chip-x"); rm.type = "button";
        rm.setAttribute("aria-label", tt("calls.remove", "Remove") + " " + p.name);
        rm.appendChild(icon("x"));
        rm.addEventListener("click", function () { toggle(p); st.inp.focus(); });
        c.appendChild(rm); st.chips.appendChild(c);
      });
      // list: search results, or the suggested people before anything is typed
      var rows = st.results || st.suggest;
      var ex = st.opts.exclude || [];
      rows = rows.filter(function (p) { return ex.indexOf(p.username) < 0; });
      st.list.textContent = "";
      if (st.results && !rows.length) {
        st.list.appendChild(tx("p", "cp-empty muted", "calls.no_people", "Nobody found with that name."));
      } else if (!st.results && !rows.length) {
        st.list.appendChild(tx("p", "cp-empty muted", "calls.search_hint", "Search by name or username."));
      } else {
        if (!st.results) st.list.appendChild(tx("p", "cp-label muted", "calls.suggested", "Suggested"));
        rows.forEach(function (p) {
          var on = isSel(p.username);
          var b = el("button", "cp-person" + (on ? " on" : "")); b.type = "button";
          b.setAttribute("aria-pressed", on ? "true" : "false");
          var av = el("span", "cp-av", initials(p.name)); av.setAttribute("aria-hidden", "true");
          var who = el("span", "cp-who");
          who.appendChild(el("b", "", p.name));
          if (p.name !== p.username) who.appendChild(el("small", "muted", p.username));
          if (p.note) who.appendChild(el("small", "muted", p.note));
          var tick = el("span", "cp-tick"); tick.appendChild(icon("check"));
          b.appendChild(av); b.appendChild(who); b.appendChild(tick);
          b.addEventListener("click", function () { toggle(p); });
          st.list.appendChild(b);
        });
      }
      st.cap.textContent = tt("calls.pick_cap", "Choose up to {n} people.").replace("{n}", cap_());
      // mode
      st.modeRow.hidden = !!st.opts.invite;
      st.modeRow.querySelectorAll(".cp-mode").forEach(function (b) {
        var on = b.dataset.mode === st.mode;
        b.classList.toggle("on", on); b.setAttribute("aria-checked", on ? "true" : "false");
        b.tabIndex = on ? 0 : -1;
      });
      st.go.disabled = !st.sel.length;
      st.go.querySelector("use").setAttribute("href", "#i-" + (st.opts.invite ? "user-plus" : (st.mode === "audio" ? "phone" : "video")));
      st.goT.textContent = st.opts.invite ? tt("calls.add_go", "Add to the call")
        : (st.mode === "audio" ? tt("calls.go_voice", "Voice call") : tt("calls.go_video", "Video call"));
    }
    st.paint = paint;
    return st;
  }

  // opts: {people:[{username,name,note?}], ctx:{kind,ref,label}, mode, invite:fn(list)->Promise,
  //        exclude:[usernames], room: seats left (invite)}
  function pick(opts) {
    opts = opts || {};
    if (!pk) pk = buildPicker();
    pk.opts = opts;
    var people = (opts.people || []).slice(0, 12);
    pk.suggest = people;
    pk.sel = people.length === 1 ? people.slice() : [];
    pk.results = null;
    pk.inp.value = "";
    pk.mode = opts.mode || getMode();
    pk.ctx.hidden = !(opts.ctx && opts.ctx.label);
    pk.ctx.textContent = "";
    if (!pk.ctx.hidden) { pk.ctx.appendChild(icon("report")); pk.ctx.appendChild(el("span", "", opts.ctx.label)); }
    pk.d.querySelector("h3").textContent = opts.invite ? tt("calls.add", "Add a person") : tt("calls.new", "New call");
    pk.d.querySelector("h3").setAttribute("data-i18n", opts.invite ? "calls.add" : "calls.new");
    pk.paint();
    if (!pk.d.open) pk.d.showModal();
    // phones: focusing the field pops the keyboard over suggested people, so only on wide screens
    if (!people.length || window.matchMedia("(min-width: 768px)").matches) pk.inp.focus();
    else pk.go.focus();
  }

  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-call-start],[data-call-now]");
    if (!b) return;
    e.preventDefault();
    var people = parseJSON(b.getAttribute("data-call-people"), []);
    var ctx = parseJSON(b.getAttribute("data-call-ctx"), null);
    if (b.hasAttribute("data-call-now") && people.length) {
      if (b.disabled) return;
      b.disabled = true;
      start(people, b.getAttribute("data-call-mode") || getMode(), ctx).then(function (ok) { if (!ok) b.disabled = false; });
      return;
    }
    pick({ people: people, ctx: ctx });
  });

  /* ------------------------------------------------------------ ringing */
  var ringing = null;        // {call, dlg, until}
  var dismissed = {};        // codes silenced on this page
  var audio = null;          // {ctx, timer}

  function ringtone(on) {
    if (!on) {
      if (audio) { clearInterval(audio.timer); try { audio.ctx.close(); } catch (e) { /* closed */ } audio = null; }
      if (navigator.vibrate) navigator.vibrate(0);
      return;
    }
    if (audio) return;
    var AC = window.AudioContext || window.webkitAudioContext;
    var buzz = function () { if (navigator.vibrate) navigator.vibrate([300, 150, 300]); };
    if (!AC) { buzz(); audio = { ctx: { close: function () {} }, timer: setInterval(buzz, 3000) }; return; }
    var ctx = new AC();
    var burst = function () {
      // a two-tone phone ring: 440 + 480 Hz, twice, synthesised (no audio file)
      if (ctx.state === "suspended") ctx.resume().catch(function () {});
      var t0 = ctx.currentTime;
      [0, 0.5].forEach(function (off) {
        var g = ctx.createGain();
        g.gain.setValueAtTime(0.0001, t0 + off);
        g.gain.exponentialRampToValueAtTime(0.18, t0 + off + 0.03);
        g.gain.setValueAtTime(0.18, t0 + off + 0.36);
        g.gain.exponentialRampToValueAtTime(0.0001, t0 + off + 0.42);
        g.connect(ctx.destination);
        [440, 480].forEach(function (f) {
          var o = ctx.createOscillator(); o.frequency.value = f; o.connect(g);
          o.start(t0 + off); o.stop(t0 + off + 0.44);
        });
      });
      buzz();
    };
    burst();
    audio = { ctx: ctx, timer: setInterval(burst, 3000) };
  }

  function buildRing(call) {
    var d = el("dialog", "call-ring");
    d.setAttribute("aria-labelledby", "callRingName");
    d.setAttribute("aria-describedby", "callRingWhat");
    var box = el("div", "crg-box");
    var av = el("div", "crg-av", initials(call.from_name)); av.setAttribute("aria-hidden", "true");
    var name = el("h2", "crg-name", call.from_name || call.from); name.id = "callRingName";
    var what = el("p", "crg-what"); what.id = "callRingWhat";
    what.appendChild(icon(call.mode === "audio" ? "phone" : "video"));
    what.appendChild(call.mode === "audio" ? tx("span", "", "calls.incoming_voice", "Voice call")
                                           : tx("span", "", "calls.incoming_video", "Video call"));
    box.appendChild(av); box.appendChild(name); box.appendChild(what);
    if (call.others && call.others.length) {
      var o = el("p", "crg-others muted");
      o.appendChild(tx("span", "", "calls.with", "With"));
      o.appendChild(document.createTextNode(" " + call.others.join(", ")));
      box.appendChild(o);
    }
    var c = call.context || {};
    if (c.label) {
      var cx = el("p", "crg-ctx"); cx.appendChild(icon("report")); cx.appendChild(el("span", "", c.label));
      box.appendChild(cx);
    }
    var acts = el("div", "crg-acts");
    function act(cls, ic, key, fb, fn) {
      var w = el("div", "crg-act");
      var b = el("button", "crg-btn " + cls); b.type = "button";
      b.appendChild(icon(ic));
      var lbl = tx("span", "", key, fb);
      w.appendChild(b); w.appendChild(lbl);
      b.setAttribute("aria-label", lbl.textContent);
      b.addEventListener("click", fn);
      acts.appendChild(w);
      return b;
    }
    act("crg-decline", "phone-off", "calls.decline", "Decline", function () { answer(false); });
    var first = act("crg-answer", "phone", call.mode === "video" ? "calls.answer_voice" : "calls.answer",
                    call.mode === "video" ? "Answer by voice" : "Answer", function () { answer("audio"); });
    if (call.mode === "video") first = act("crg-answer", "video", "calls.answer_video", "Answer with video", function () { answer("video"); });
    box.appendChild(acts);
    d.appendChild(box);
    d.addEventListener("cancel", function (e) { e.preventDefault(); silence(); });   // Esc: stop ringing, do not decline
    document.body.appendChild(d);
    return { d: d, focus: first };
  }

  function stopRing() {
    ringtone(false);
    if (ringing) { clearTimeout(ringing.timer); if (ringing.dlg.d.open) ringing.dlg.d.close(); ringing.dlg.d.remove(); }
    ringing = null;
  }
  function silence() { if (ringing) dismissed[ringing.call.code] = 1; stopRing(); }

  // the OS "incoming call" notification stays (requireInteraction) until closed
  function closeRing(code, keep) {
    if (!navigator.serviceWorker || !navigator.serviceWorker.ready) return;
    navigator.serviceWorker.ready.then(function (r) {
      return r.getNotifications ? r.getNotifications() : [];
    }).then(function (ns) {
      ns.forEach(function (n) {
        var t = n.tag || "";
        if (t.indexOf("tc-call-") !== 0) return;
        if (code ? t === "tc-call-" + code : !keep[t.slice(8)]) n.close();
      });
    }).catch(function () {});
  }

  function answer(how) {
    if (!ringing) return;
    var call = ringing.call;
    dismissed[call.code] = 1;
    stopRing();
    closeRing(call.code);
    if (how) { location.href = call.url + (how === "audio" ? "?a=audio" : ""); return; }
    api("POST", "/calls/r/" + encodeURIComponent(call.code) + "/decline", {});
  }

  function showRing(call) {
    if (ringing && ringing.call.code === call.code) return;
    if (ringing) stopRing();
    var dlg = buildRing(call);
    var left = RING_MS;
    var at = Date.parse(String(call.invited_at || "").replace(" ", "T") + "Z");
    if (!isNaN(at)) left = Math.max(5000, Math.min(RING_MS, at + RING_MS - Date.now()));
    ringing = { call: call, dlg: dlg, timer: setTimeout(silence, left) };
    dlg.d.showModal();
    dlg.focus.focus();
    ringtone(true);
  }

  var busy = false, lastCheck = 0;
  function checkRing() {
    if (busy || document.visibilityState === "hidden") return;
    busy = true; lastCheck = Date.now();
    api("GET", "/calls/ring").then(function (j) {
      busy = false;
      if (!j.ok) return;
      var here = location.pathname;
      var keep = {};
      (j.calls || []).forEach(function (c) { keep[c.code] = 1; });
      closeRing(null, keep);   // missed / ended / answered elsewhere
      var live = (j.calls || []).filter(function (c) { return !dismissed[c.code] && c.url !== here; });
      if (ringing && !live.some(function (c) { return c.code === ringing.call.code; })) stopRing();   // answered elsewhere / ended
      if (live.length) showRing(live[0]);
    });
  }

  // first unlock of WebAudio needs a gesture: resume on the first tap anywhere
  document.addEventListener("pointerdown", function () {
    if (audio && audio.ctx && audio.ctx.state === "suspended") audio.ctx.resume().catch(function () {});
  }, true);
  document.addEventListener("visibilitychange", function () { if (document.visibilityState === "visible") checkRing(); });
  if (navigator.serviceWorker) {
    navigator.serviceWorker.addEventListener("message", function (e) {
      if (e.data && e.data.type === "tc-call") { lastCheck = 0; busy = false; checkRing(); }
    });
  }
  setInterval(function () { if (Date.now() - lastCheck >= 14000) checkRing(); }, 5000);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { setTimeout(checkRing, 800); });
  else setTimeout(checkRing, 800);

  window.tcCalls = { pick: pick, start: start, api: api, tt: tt, initials: initials, icon: icon, errText: errText, closeRing: closeRing };
})();
