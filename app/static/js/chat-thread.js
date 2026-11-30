/* TC Platform — one conversation (/chat/t/<id>): render, send, poll, page back.

   Data comes from #chatData (JSON). New messages arrive by polling
   /chat/t/<id>/poll?after=<last id> every 2 s while the tab is visible (10 s
   while hidden); a visible poll also marks the thread read. Every piece of user
   text goes into the page with textContent; only http(s) links become <a>. */
(function () {
  "use strict";
  var root = document.getElementById("chatThread");
  var C = window.tcChat;
  if (!root || !C) return;
  var data;
  try { data = JSON.parse(document.getElementById("chatData").textContent); } catch (e) { return; }
  var tt = C.tt, el = C.el, tx = C.tx, icon = C.icon, api = C.api;
  var TID = data.id, BASE = "/chat/t/" + TID;
  var log = document.getElementById("chatLog");
  var box = document.getElementById("chatMsgs");
  var older = document.getElementById("chatOlder");
  var start = document.getElementById("chatStart");
  var form = document.getElementById("chatForm");
  var input = document.getElementById("chatInput");
  var sendBtn = document.getElementById("chatSend");
  var list = data.messages || [];
  var more = !!data.more;
  var lastId = list.length ? list[list.length - 1].id : 0;
  var desktop = window.matchMedia("(hover: hover) and (pointer: fine)").matches;

  /* ------------------------------------------------------------ rendering */
  var URL_RE = /(https?:\/\/[^\s<>"']+)/g;
  function linkify(parent, text) {
    String(text).split(URL_RE).forEach(function (part, i) {
      if (!part) return;
      if (i % 2) {   // a captured http(s) URL; trailing punctuation stays text
        var tail = (part.match(/[).,;:!?]+$/) || [""])[0];
        var url = tail ? part.slice(0, -tail.length) : part;
        var a = el("a", "", url);
        a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer nofollow";
        parent.appendChild(a);
        if (tail) parent.appendChild(document.createTextNode(tail));
      } else {
        parent.appendChild(document.createTextNode(part));
      }
    });
  }
  function dayNode(d) {   // data-i18n: the dictionary may load after this first render
    if (d === data.today) return tx("div", "chat-day", "chat.today", "Today");
    if (d === data.yesterday) return tx("div", "chat-day", "chat.yesterday", "Yesterday");
    return el("div", "chat-day", d);
  }
  function sysNode(m) {   // "<name> created the group" / "added <names>" / "left the group"
    var n = el("div", "chat-sys", m.name + " ");
    n.appendChild(tx("span", "", "chat.sys." + m.body, m.body));
    if (m.body === "added" && m.extra) n.appendChild(document.createTextNode(" " + m.extra));
    return n;
  }
  function card(ref) {
    var a = el("a", "chat-card");
    a.href = ref.url;
    var ic = el("span", "chat-card-ic"); ic.appendChild(icon(ref.kind === "ticket" ? "report" : "cart"));
    var t = el("span", "chat-card-t");
    t.appendChild(tx("small", "muted", "chat.ref." + ref.kind, ref.kind === "ticket" ? "Maintenance ticket" : "Purchase request"));
    // label = "PR-7 · Pending": number as stored, status in the reader's language
    var label = ref.label || "", parts = label.split(" · ");
    if (ref.kind === "pr" && parts.length === 2)
      label = parts[0] + " · " + tt("proc.status." + parts[1].toLowerCase().replace(/ /g, "_"), parts[1]);
    t.appendChild(el("b", "", label));
    a.appendChild(ic); a.appendChild(t);
    a.appendChild(tx("span", "chat-card-go", "chat.open", "Open"));
    return a;
  }
  function msgNode(m, prev) {
    if (m.kind === "system") return sysNode(m);
    var row = el("div", "chat-msg " + (m.mine ? "mine" : "theirs") + (m.deleted ? " is-deleted" : ""));
    row.setAttribute("data-id", m.id);
    var first = !prev || prev.kind === "system" || prev.sender !== m.sender || prev.at.slice(0, 10) !== m.at.slice(0, 10);
    if (first && !m.mine && data.kind === "group") row.appendChild(el("span", "chat-who", m.name));
    var b = el("div", "chat-bubble");
    if (m.deleted) {
      b.appendChild(tx("i", "muted", "chat.deleted", "Message deleted"));
    } else {
      if (m.body) { var p = el("p", "chat-text"); p.dir = "auto"; linkify(p, m.body); b.appendChild(p); }
      if (m.ref) b.appendChild(card(m.ref));
    }
    var meta = el("span", "chat-time");
    meta.appendChild(el("bdi", "", m.at.slice(11, 16)));
    b.appendChild(meta);
    row.appendChild(b);
    if (m.mine && !m.deleted) {
      var del = el("button", "chat-del"); del.type = "button";
      del.appendChild(tx("span", "", "chat.delete", "Delete"));
      del.addEventListener("click", function () { remove(m); });
      row.appendChild(del);
      b.addEventListener("click", function (e) {
        if (e.target.closest("a")) return;
        row.classList.toggle("acts-on");
      });
    }
    return row;
  }
  function render() {
    box.textContent = "";
    var day = null, prev = null;
    list.forEach(function (m) {
      var d = m.at.slice(0, 10);
      if (d !== day) { box.appendChild(dayNode(d)); day = d; prev = null; }
      box.appendChild(msgNode(m, prev));
      prev = m;
    });
    older.hidden = !more;
    start.hidden = !!list.length || more;
  }
  function nearBottom() { return log.scrollHeight - log.scrollTop - log.clientHeight < 140; }
  function toBottom() { log.scrollTop = log.scrollHeight; }

  /* ------------------------------------------------------------ polling */
  var timer = 0, polling = false, again = false;
  function schedule(ms) { clearTimeout(timer); timer = setTimeout(poll, ms); }
  function merge(msgs) {   // add the ones not shown yet, keep id order; true when something was added
    var have = {}, added = false;
    list.forEach(function (m) { have[m.id] = true; });
    msgs.forEach(function (m) { if (!have[m.id]) { list.push(m); have[m.id] = true; added = true; } });
    if (added) list.sort(function (a, b) { return a.id - b.id; });
    return added;
  }
  function poll() {
    if (polling) { again = true; return; }   // asked while one is in flight: run again right after it
    polling = true; again = false;
    var visible = document.visibilityState === "visible";
    api("GET", BASE + "/poll?after=" + lastId + "&v=" + (visible ? 1 : 0)).then(function (j) {
      polling = false;
      if (j._status === 404) { C.toast(C.errText("not_found"), "error"); return; }   // left / removed: stop
      if (j.ok) {
        var stick = nearBottom(), have = {};
        var changed = merge(j.messages || []);
        list.forEach(function (m) { have[m.id] = m; });
        (j.deleted || []).forEach(function (id) {
          var m = have[id];
          if (m && !m.deleted) { m.deleted = true; m.body = ""; m.ref = null; changed = true; }
        });
        if (j.last_id > lastId) lastId = j.last_id;
        if (changed) { render(); if (stick) toBottom(); }
        if (typeof j.unread === "number") C.paintBadge(j.unread);
      }
      schedule(again ? 0 : document.visibilityState === "visible" ? 2000 : 10000);
    });
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") schedule(50);
  });

  /* ------------------------------------------------------------ actions */
  function send() {
    var text = input.value.trim();
    if (!text || sendBtn.disabled) return;
    if (text.length > 4000) { C.toast(C.errText("too_long"), "error"); return; }
    sendBtn.disabled = true;
    input.value = ""; grow();
    api("POST", BASE + "/send", { body: text }).then(function (j) {
      sendBtn.disabled = false;
      if (!j.ok) {
        if (!input.value) { input.value = text; grow(); }   // give the text back
        C.toast(C.errText(j.error), "error");
        return;
      }
      // show it now; lastId stays, so the next poll still brings anything older from others
      if (j.message && merge([j.message])) render();
      toBottom();
      schedule(0);
    });
  }
  function remove(m) {
    if (!window.confirm(tt("chat.delete_q", "Delete this message for everyone?"))) return;
    api("POST", BASE + "/m/" + m.id + "/delete", {}).then(function (j) {
      if (!j.ok) { C.toast(C.errText(j.error), "error"); return; }
      m.deleted = true; m.body = ""; m.ref = null;
      render();
    });
  }
  function grow() {   // a taller composer shrinks the log: keep the newest line in view
    var stick = nearBottom();
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
    if (stick) toBottom();
  }
  // The on-screen keyboard shrinks only the visual viewport (100dvh ignores it): fit the
  // thread to what is visible so the header and the newest message stay on screen.
  // Measure where the thread really starts (the top bar can be taller than --topbar-h,
  // e.g. with a large phone font) instead of trusting the CSS number.
  var vv = window.visualViewport;
  function fit() {
    var stick = nearBottom();
    window.scrollTo(0, 0);
    var top = root.getBoundingClientRect().top;
    root.style.height = Math.max(240, Math.floor(vv.height - top)) + "px";
    if (stick) toBottom();
  }
  if (vv && !desktop) { vv.addEventListener("resize", fit); fit(); }
  form.addEventListener("submit", function (e) { e.preventDefault(); send(); input.focus(); });
  input.addEventListener("input", grow);
  input.addEventListener("keydown", function (e) {
    // desktop: Enter sends, Shift+Enter is a new line; phones keep Enter for new lines
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && desktop) { e.preventDefault(); send(); }
  });
  older.addEventListener("click", function () {
    if (older.disabled || !list.length) return;
    older.disabled = true;
    api("GET", BASE + "/older?before=" + list[0].id).then(function (j) {
      older.disabled = false;
      if (!j.ok) { C.toast(C.errText(j.error), "error"); return; }
      var fromBottom = log.scrollHeight - log.scrollTop;
      list = (j.messages || []).concat(list);
      more = !!j.more;
      render();
      log.scrollTop = log.scrollHeight - fromBottom;   // stay where the reader was
    });
  });
  var leaveBtn = document.getElementById("chatLeave");
  if (leaveBtn) leaveBtn.addEventListener("click", function () {
    if (!window.confirm(tt("chat.leave_q", "Leave this group? You will stop getting its messages."))) return;
    api("POST", BASE + "/leave", {}).then(function (j) {
      if (j.ok) location.href = "/chat"; else C.toast(C.errText(j.error), "error");
    });
  });
  var addBtn = document.getElementById("chatAdd");
  if (addBtn) addBtn.addEventListener("click", function () {
    C.pick({ exclude: data.members || [], room: Math.max(0, 20 - (data.members || []).length),
             add: function (users) {
               return api("POST", BASE + "/add", { to: users }).then(function (j) {
                 if (!j.ok) { C.toast(C.errText(j.error), "error"); return false; }
                 location.reload();
                 return true;
               });
             } });
  });

  render();
  toBottom();
  if (desktop) input.focus();
  schedule(2000);
})();
