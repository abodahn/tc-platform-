/* TC Platform — one conversation (/chat/t/<id>): render, send, poll, page back,
   photos and files, seen ticks, reply to a message.

   Data comes from #chatData (JSON). New messages arrive by polling
   /chat/t/<id>/poll?after=<last id> every 2 s while the tab is visible (10 s
   while hidden); a visible poll also marks the thread read. Each poll brings the
   other members' [last_read_id, from_id] ("reads"): my messages show one tick
   (sent) or two (read by everyone who was in the chat when it was sent).
   Photos are shrunk on the device before upload (1600 px JPEG; the server makes
   the thumbnail); each file is its own message, uploaded one after the other with
   a progress bubble. Phones: a long press on a bubble (a photo too) opens Reply /
   Delete, a swipe replies. Every piece of user text goes into the page with
   textContent; only http(s) links become <a>.
   Reactions: the action row starts with the six emoji the server allows
   (data.emoji); chips under a bubble toggle mine, a long press on a chip shows
   who. The poll's rx cursor brings reaction changes for messages already shown.
   Mute: the bell in the header. @mentions (groups): typing @ lists the active
   members; the picked usernames go with the message, the server checks them.
   Voice messages: the mic stands in for Send while the text box is empty; tap it
   to record (MediaRecorder, at most 2 min), trash or send; the recording goes up
   the photo/file queue as voice=1 + its length. One voice note plays at a time
   (one Audio object, kept across re-renders). Typing: while I type (or record)
   the page tells the server at most every 3 s; the poll's "typing" list shows
   under the title and fades after 6 s. */
(function () {
  "use strict";
  var root = document.getElementById("chatThread");
  var C = window.tcChat;
  if (!root || !C) return;
  var data;
  try { data = JSON.parse(document.getElementById("chatData").textContent); } catch (e) { return; }
  var tt = C.tt, el = C.el, tx = C.tx, icon = C.icon, api = C.api;
  var TID = data.id, BASE = "/chat/t/" + TID;
  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var log = document.getElementById("chatLog");
  var box = document.getElementById("chatMsgs");
  var older = document.getElementById("chatOlder");
  var start = document.getElementById("chatStart");
  var form = document.getElementById("chatForm");
  var input = document.getElementById("chatInput");
  var sendBtn = document.getElementById("chatSend");
  var clip = document.getElementById("chatClip");
  var fileIn = document.getElementById("chatFile");
  var rBar = document.getElementById("chatReply");
  var list = data.messages || [];
  var more = !!data.more;
  var lastId = list.length ? list[list.length - 1].id : 0;
  var desktop = window.matchMedia("(hover: hover) and (pointer: fine)").matches;
  var reads = data.reads || {}, names = data.names || {};
  var byId = {};
  var pending = [];      // uploads not on the server yet: drawn after the list
  var replyTo = null;
  var rx = data.rx || 0;           // newest reaction change this page has
  var picked = {};                 // @mentions in the draft: username -> display name
  var LIST = (function () {   // "A, B and C" / "A وB وC" in the page's language
    try { return new Intl.ListFormat(document.documentElement.lang || "en"); } catch (e) { return null; }
  })();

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
  function reEsc(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
  function textNode(p, m) {   // the body, '@Name' of a stored mention highlighted (mine stronger)
    var who = {};
    (m.mentions || []).forEach(function (x) { if (x[1]) who["@" + x[1]] = x[0]; });
    var keys = Object.keys(who).sort(function (a, b) { return b.length - a.length; });
    if (!keys.length) { linkify(p, m.body); return; }
    String(m.body).split(new RegExp("(" + keys.map(reEsc).join("|") + ")")).forEach(function (part, i) {
      if (!part) return;
      if (i % 2) p.appendChild(el("span", "chat-ment-tag" + (who[part] === data.me ? " is-me" : ""), part));
      else linkify(p, part);
    });
  }
  // typed text for ut.js (reader's language): the whole body when it is plain text, else
  // each text run between @mentions / links on its own, so those keep working
  function utMark(p) {
    if (!p.firstElementChild) { p.setAttribute("data-ut", "1"); return; }
    Array.prototype.slice.call(p.childNodes).forEach(function (n) {
      if (n.nodeType !== 3 || !n.nodeValue.trim()) return;
      var s = el("span", "", n.nodeValue); s.setAttribute("data-ut", "1");
      p.replaceChild(s, n);
    });
  }
  function paintRx(row, m) {
    var wrap = row.querySelector(".chat-rx");
    if (!wrap) return;
    wrap.textContent = "";
    var mine = null;
    (m.reactions || []).forEach(function (r) {
      if (r.mine) mine = r.e;
      var c = el("button", "chat-rx-chip" + (r.mine ? " is-mine" : "")); c.type = "button";
      c.appendChild(el("span", "", r.e));
      c.appendChild(el("bdi", "", String(r.n)));
      c.title = joinNames(r.who || []);
      c.setAttribute("aria-pressed", r.mine ? "true" : "false");
      c.setAttribute("aria-label", r.e + " " + r.n + ": " + c.title);
      c.addEventListener("click", function () { react(m, r.e); });
      wrap.appendChild(c);
    });
    wrap.hidden = !wrap.firstChild;
    row.querySelectorAll(".chat-rx-opt").forEach(function (b) {
      var on = b.getAttribute("data-e") === mine;
      b.classList.toggle("is-on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }
  function setRx(id, list_) {   // a message not loaded yet brings its own reactions when it is
    var m = byId[id];
    if (!m || m.deleted) return;
    m.reactions = list_ || [];
    var row = box.querySelector('.chat-msg[data-id="' + Number(id) + '"]');
    if (row) paintRx(row, m);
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
  function fmtSize(n) {
    return n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round((n || 0) / 1024)) + " KB";
  }
  function fileNode(f) {
    var url = "/chat/f/" + f.id;
    if (f.kind === "audio") return voiceNode(f);
    if (f.kind === "image") {   // fixed-ratio box: no jump when the picture arrives
      var a = el("a", "chat-img");
      a.href = url + "?view=1";
      a.setAttribute("aria-label", tt("chat.photo", "Photo"));
      if (f.w && f.h) a.style.aspectRatio = f.w + " / " + f.h;
      var img = el("img");
      img.alt = ""; img.loading = "lazy"; img.decoding = "async";
      img.src = url + "/thumb";
      a.appendChild(img);
      return a;
    }
    var c = el("a", "chat-card chat-file");
    c.href = url + "?view=1";
    var ic = el("span", "chat-card-ic"); ic.appendChild(icon("report"));
    var t = el("span", "chat-card-t");
    var nm = el("b", "", f.name); nm.dir = "auto";
    t.appendChild(nm);
    var sz = el("small", "muted"), num = el("bdi", "", fmtSize(f.size));
    num.dir = "ltr";   // "1.2 MB", never "MB 1.2" in Arabic
    sz.appendChild(num); t.appendChild(sz);
    c.appendChild(ic); c.appendChild(t);
    var go = el("span", "chat-card-go"); go.appendChild(icon("download"));
    c.appendChild(go);
    return c;
  }
  function quoteOf(m) {   // the same shape the server sends in m.reply
    var f = m.file;
    return { id: m.id, name: m.mine ? tt("chat.you", "You") : m.name, deleted: !!m.deleted,
             file: f ? f.kind : null, typed: !!m.body && !f && !m.deleted,
             text: f ? (f.kind === "file" ? f.name : "") : String(m.body || (m.ref && m.ref.label) || "").slice(0, 120) };
  }
  function quoteText(q) {
    if (q.deleted) return tt("chat.unavailable", "Message not available");
    if (q.file === "image") return tt("chat.photo", "Photo");
    if (q.file === "audio") return tt("chat.voice", "Voice message");
    if (q.file === "file") return tt("chat.file_n", "File: {n}").replace("{n}", q.text);
    return q.text;
  }
  function quoteSpan(q) {   // typed text marked for ut.js; a file, a deleted one or a shared record's label is not
    var s = el("span", "", quoteText(q));
    s.dir = "auto";
    if (q.typed && !q.deleted) s.setAttribute("data-ut", "1");
    return s;
  }
  function quoteNode(q) {
    var b = el("button", "chat-quote"); b.type = "button";
    if (q.name) b.appendChild(el("b", "", q.id && byId[q.id] && byId[q.id].mine ? tt("chat.you", "You") : q.name));
    var s = quoteSpan(q);
    b.appendChild(s);
    b.addEventListener("click", function () { jump(q.id); });
    return b;
  }
  function seenBy(m) {   // the others who were here when m was sent, and who of them read it
    var all = [], seen = [];
    Object.keys(reads).forEach(function (u) {
      var r = reads[u];
      if (r[1] < m.id) { all.push(u); if (r[0] >= m.id) seen.push(u); }
    });
    return { all: all, seen: seen };
  }
  function joinNames(a) { return LIST ? LIST.format(a) : a.join(", "); }
  function paintTicks() {
    box.querySelectorAll(".chat-msg.mine[data-id]").forEach(function (row) {
      var m = byId[row.getAttribute("data-id")], tk = row.querySelector(".chat-tick");
      if (!m || !tk) return;
      var s = seenBy(m), on = s.all.length > 0 && s.seen.length === s.all.length;
      var label = on ? tt("chat.seen", "Seen") : tt("chat.sent", "Sent");
      tk.classList.toggle("is-seen", on);
      tk.querySelector("use").setAttribute("href", "#i-" + (on ? "checks" : "check"));
      tk.title = label;
      tk.lastChild.textContent = label;
      var sb = row.querySelector(".chat-seen");
      if (sb) sb.textContent = tt("chat.seen_by", "Seen by {n} of {m}").replace("{n}", s.seen.length).replace("{m}", s.all.length)
        + (s.seen.length ? ": " + joinNames(s.seen.map(function (u) { return (reads[u] && reads[u][2]) || names[u] || u; })) : "");
    });
  }
  document.addEventListener("tc:i18n", paintTicks);   // first paint may beat the dictionary: redo the seen line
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
      if (m.reply) b.appendChild(quoteNode(m.reply));
      if (m.file) { b.appendChild(fileNode(m.file)); if (m.file.kind === "image") b.classList.add("has-img"); }
      if (m.body) { var p = el("p", "chat-text"); p.dir = "auto"; textNode(p, m); utMark(p); b.appendChild(p); }
      if (m.ref) b.appendChild(card(m.ref));
    }
    var meta = el("span", "chat-time");
    meta.appendChild(el("bdi", "", m.at.slice(11, 16)));
    if (m.mine && !m.deleted) {
      var tk = el("span", "chat-tick");
      tk.appendChild(icon("check"));
      tk.appendChild(el("span", "sr-only", tt("chat.sent", "Sent")));
      meta.appendChild(tk);
    }
    b.appendChild(meta);
    row.appendChild(b);
    if (!m.deleted) {
      row.appendChild(el("div", "chat-rx"));
      var acts = el("div", "chat-acts");
      if ((data.emoji || []).length) {
        var pick = el("div", "chat-rx-pick");
        data.emoji.forEach(function (e) {
          var o = el("button", "chat-rx-opt", e); o.type = "button";
          o.setAttribute("data-e", e);
          o.addEventListener("click", function () { row.classList.remove("acts-on"); react(m, e); });
          pick.appendChild(o);
        });
        acts.appendChild(pick);
      }
      var rp = el("button", "chat-act"); rp.type = "button";
      rp.appendChild(icon("reply")); rp.appendChild(tx("span", "", "chat.reply", "Reply"));
      rp.addEventListener("click", function () { row.classList.remove("acts-on"); setReply(m); });
      acts.appendChild(rp);
      if (m.mine) {
        if (data.kind === "group") acts.appendChild(el("span", "chat-seen muted"));
        var del = el("button", "chat-act chat-del"); del.type = "button";
        del.appendChild(tx("span", "", "chat.delete", "Delete"));
        del.addEventListener("click", function () { remove(m); });
        acts.appendChild(del);
      }
      row.appendChild(acts);
      b.addEventListener("click", function (e) {
        if (e.target.closest("a,button,.chat-voice")) return;
        if (row.classList.toggle("acts-on")) openActs(row);
      });
      b.tabIndex = 0;   // keyboard: Tab to a bubble, Enter / Space opens its row, Escape closes it
      b.addEventListener("keydown", function (e) {
        if (e.target !== b || (e.key !== "Enter" && e.key !== " ")) return;
        e.preventDefault();
        openActs(row);
        var o = row.querySelector(".chat-rx-opt, .chat-act");
        if (o) o.focus();
      });
      paintRx(row, m);
    }
    return row;
  }
  function openActs(row) {   // the newest bubbles' row would open under the composer: bring it into view
    row.classList.add("acts-on");
    var a = row.querySelector(".chat-acts");
    if (a) a.scrollIntoView({ block: "nearest" });
  }
  function pendingNode(p) {
    var row = el("div", "chat-msg mine is-pending" + (p.state === "fail" ? " is-failed" : ""));
    var b = el("div", "chat-bubble");
    var nm = el("span", "chat-up-name", p.name); nm.dir = "auto";
    var bar = el("progress", "chat-up-bar"); bar.max = 100;
    var st = el("span", "chat-up-st");   // no live region: the percent lives in the bar, not read out
    var acts = el("div", "chat-up-acts");
    var retry = el("button", "", tt("chat.retry", "Try again")); retry.type = "button";
    var cancel = el("button", "", tt("chat.cancel", "Cancel")); cancel.type = "button";
    retry.addEventListener("click", function () { p.state = "wait"; p.error = null; queue.push(p); paintPending(p); pump(); });
    cancel.addEventListener("click", function () {
      p.state = "cancel";
      if (p.xhr) p.xhr.abort(); else { drop(p); render(); }
    });
    acts.appendChild(retry); acts.appendChild(cancel);
    [nm, bar, st, acts].forEach(function (n) { b.appendChild(n); });
    row.appendChild(b);
    p.node = row; p.bar = bar; p.st = st; p.retry = retry;
    paintPending(p);
    return row;
  }
  function paintPending(p) {
    if (!p.node) return;
    var failed = p.state === "fail";
    p.node.classList.toggle("is-failed", failed);
    p.bar.hidden = failed;
    p.bar.value = p.pct || 0;
    p.st.textContent = failed ? tt("chat.upload_failed", "Not sent") + ". " + C.errText(p.error)
                              : tt("chat.uploading", "Sending…");
    // a file the server refused for what it is will not pass on a second try
    p.retry.hidden = !failed || p.error === "too_large" || p.error === "bad_type" || p.error === "quota";
  }
  function render() {
    box.textContent = "";
    byId = {};
    var day = null, prev = null;
    list.forEach(function (m) {
      byId[m.id] = m;
      var d = m.at.slice(0, 10);
      if (d !== day) { box.appendChild(dayNode(d)); day = d; prev = null; }
      box.appendChild(msgNode(m, prev));
      prev = m;
    });
    pending.forEach(function (p) { box.appendChild(pendingNode(p)); });
    older.hidden = !more;
    start.hidden = !!list.length || more || !!pending.length;
    paintTicks();
  }
  function nearBottom() { return log.scrollHeight - log.scrollTop - log.clientHeight < 140; }
  function toBottom() { log.scrollTop = log.scrollHeight; }
  function jump(id) {   // a quote: scroll to the original and flash it, if it is loaded
    var n = box.querySelector('.chat-msg[data-id="' + Number(id) + '"]');
    if (!n) { C.toast(tt("chat.not_loaded", "That message is further up. Load older messages to find it."), ""); return; }
    var top = log.scrollTop + n.getBoundingClientRect().top - log.getBoundingClientRect().top;
    log.scrollTo({ top: Math.max(0, top - (log.clientHeight - n.offsetHeight) / 2), behavior: "smooth" });
    n.classList.remove("is-flash"); void n.offsetWidth; n.classList.add("is-flash");
    setTimeout(function () { n.classList.remove("is-flash"); }, 1700);
  }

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
  function gone(m) {
    if (player && m.file && player.f.id === m.file.id) { player.a.pause(); player = null; }
    m.deleted = true; m.body = ""; m.ref = null; m.file = null; m.reply = null; }
  function goneIds(ids) {   // their quotes in other bubbles and an open reply bar go too; true when changed
    var set = {}, changed = false;
    ids.forEach(function (id) { set[id] = true; });
    list.forEach(function (m) {
      if (m.reply && set[m.reply.id] && !m.reply.deleted) {
        m.reply = { id: m.reply.id, deleted: true, name: "", text: "", file: null }; changed = true;
      }
    });
    if (replyTo && set[replyTo.id]) { clearReply(); changed = true; }
    return changed;
  }
  function poll() {
    if (polling) { again = true; return; }   // asked while one is in flight: run again right after it
    polling = true; again = false;
    var visible = document.visibilityState === "visible";
    api("GET", BASE + "/poll?after=" + lastId + "&v=" + (visible ? 1 : 0) + "&rx=" + rx).then(function (j) {
      polling = false;
      if (j._status === 404) { C.toast(C.errText("not_found"), "error"); return; }   // left / removed: stop
      if (j.ok) {
        var stick = nearBottom(), have = {};
        var changed = merge(j.messages || []);
        list.forEach(function (m) { have[m.id] = m; });
        (j.deleted || []).forEach(function (id) {
          var m = have[id];
          if (m && !m.deleted) { gone(m); changed = true; }
        });
        if (goneIds(j.deleted || [])) changed = true;
        if (j.last_id > lastId) lastId = j.last_id;
        if (j.rx > rx) rx = j.rx;
        var rxIds = Object.keys(j.reactions || {});
        if (!changed) rxIds.forEach(function (id) { setRx(id, j.reactions[id]); });
        else rxIds.forEach(function (id) { if (have[id]) have[id].reactions = j.reactions[id]; });
        if (stick && !changed && rxIds.length) toBottom();   // new chips under the last bubble stay in view
        var ticks = j.reads && JSON.stringify(j.reads) !== JSON.stringify(reads);
        if (ticks) reads = j.reads;
        if (changed) { render(); if (stick) toBottom(); }
        else if (ticks) paintTicks();
        if (typeof j.unread === "number") C.paintBadge(j.unread);
        if (j.typing) paintTyping(j.typing);
      }
      schedule(again ? 0 : document.visibilityState === "visible" ? 2000 : 10000);
    });
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") schedule(50);
  });

  /* ------------------------------------------------------------ reply */
  function setReply(m) {
    if (!m || m.deleted) return;
    var stick = nearBottom(), q = quoteOf(m);
    replyTo = m;
    document.getElementById("chatReplyName").textContent = q.name;
    var rt = document.getElementById("chatReplyText");
    rt.textContent = "";            // a fresh span: ut.js marks what it scanned and would skip a reused one
    rt.appendChild(quoteSpan(q));
    rBar.hidden = false;
    if (stick) toBottom();
    input.focus();
  }
  function clearReply() { replyTo = null; rBar.hidden = true; }
  document.getElementById("chatReplyX").addEventListener("click", function () { clearReply(); input.focus(); });
  // touch: swipe a bubble toward the middle of the screen (right, or left in Arabic) to reply;
  // hold it still (a photo or file card too: a tap there opens it) for Reply / Delete
  var sw = null, lp = 0;
  box.addEventListener("touchstart", function (e) {
    sw = null; clearTimeout(lp);
    var row = e.target.closest(".chat-msg[data-id]");
    if (!row || row.classList.contains("is-deleted") || e.touches.length !== 1) return;
    var t = e.touches[0];
    sw = { row: row, b: row.querySelector(".chat-bubble"), x: t.clientX, y: t.clientY, dx: 0, on: false,
           rtl: getComputedStyle(root).direction === "rtl" };
    var chip = e.target.closest(".chat-rx-chip");
    lp = setTimeout(function () {
      if (!sw || sw.row !== row || sw.on) return;
      sw.held = true;
      if (chip) C.toast(chip.title, ""); else openActs(row);   // a chip: who reacted
    }, 450);
  }, { passive: true });
  box.addEventListener("contextmenu", function (e) {   // Android's link menu on a long press: ours instead
    var row = e.target.closest(".chat-msg[data-id]");
    if (desktop || !row || row.classList.contains("is-deleted") || !e.target.closest("a")) return;
    e.preventDefault(); openActs(row);
  });
  box.addEventListener("touchmove", function (e) {
    if (!sw) return;
    var t = e.touches[0], dx = (t.clientX - sw.x) * (sw.rtl ? -1 : 1), dy = t.clientY - sw.y;
    if (!sw.on) {
      if (Math.abs(dy) > 10) { sw = null; clearTimeout(lp); return; }   // a scroll, not a swipe
      if (dx < 14) return;
      sw.on = true;
    }
    sw.dx = Math.max(0, Math.min(dx, 80));
    sw.b.style.transform = "translateX(" + (sw.rtl ? -sw.dx : sw.dx) + "px)";
  }, { passive: true });
  function swipeEnd(e) {
    var s = sw; sw = null; clearTimeout(lp);
    if (s && s.held && e.cancelable) e.preventDefault();   // a long press ends here: no click on the photo link
    if (!s || !s.on) return;
    s.b.style.transform = "";
    if (s.dx >= 56) setReply(byId[s.row.getAttribute("data-id")]);
  }
  box.addEventListener("touchend", swipeEnd);
  document.addEventListener("keydown", function (e) {   // Escape closes an open action row
    if (e.key !== "Escape") return;
    var f = document.activeElement, row = f && f.closest && f.closest(".chat-msg[data-id]");
    box.querySelectorAll(".chat-msg.acts-on").forEach(function (r) { r.classList.remove("acts-on"); });
    if (row && f.closest(".chat-acts")) row.querySelector(".chat-bubble").focus();
  });
  box.addEventListener("touchcancel", swipeEnd);

  /* ------------------------------------------------------------ photos + files */
  var IMG_MAX = 2 * 1024 * 1024, FILE_MAX = 8 * 1024 * 1024, DOC = /\.(pdf|xlsx|xls|docx|doc|csv)$/i;
  var queue = [], busy = false, seq = 0;
  function decode(file) {   // EXIF orientation applied (a phone photo stays upright)
    function viaImg() {
      return new Promise(function (ok, no) {
        var u = URL.createObjectURL(file), im = new Image();
        im.onload = function () { URL.revokeObjectURL(u); ok(im); };
        im.onerror = function () { URL.revokeObjectURL(u); no(new Error("decode")); };
        im.src = u;
      });
    }
    if (!window.createImageBitmap) return viaImg();
    try { return createImageBitmap(file, { imageOrientation: "from-image" }).catch(viaImg); } catch (e) { return viaImg(); }
  }
  function draw(src, max, q) {
    var w = src.naturalWidth || src.width, h = src.naturalHeight || src.height;
    var k = Math.min(1, max / Math.max(w, h));
    var c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(w * k)); c.height = Math.max(1, Math.round(h * k));
    var g = c.getContext("2d");
    g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height);   // a transparent PNG turns white, not black
    g.drawImage(src, 0, 0, c.width, c.height);
    return new Promise(function (ok, no) {
      c.toBlob(function (bl) { if (bl) ok({ blob: bl, w: c.width, h: c.height }); else no(new Error("encode")); }, "image/jpeg", q);
    });
  }
  function prepare(p) {
    if (p.blob || p.error) return Promise.resolve();
    var f = p.file;
    if (!p.img) { p.blob = f; p.fname = f.name; return Promise.resolve(); }
    return decode(f).then(function (src) {
      return draw(src, 1600, 0.82).then(function (r) {
        if (src.close) src.close();
        var gif = /gif$/i.test(f.type) && f.size <= IMG_MAX;   // keep a small GIF moving
        p.blob = gif ? f : r.blob;
        p.fname = gif ? f.name : f.name.replace(/\.[^.]*$/, "") + ".jpg";
      });
    }).catch(function () {   // cannot draw it here: send it as it is when small enough
      if (f.size <= IMG_MAX) { p.blob = f; p.fname = f.name; } else p.error = "too_large";
    });
  }
  function drop(p) {
    pending = pending.filter(function (x) { return x !== p; });
    queue = queue.filter(function (x) { return x !== p; });
  }
  function fail(p, code) { p.state = "fail"; p.error = code || "generic"; p.xhr = null; paintPending(p); }
  function upload(p) {
    return new Promise(function (done) {
      if (p.state !== "wait") return done();      // cancelled while waiting
      if (p.error) { fail(p, p.error); return done(); }
      p.state = "up"; p.pct = 0; paintPending(p);
      var fd = new FormData();
      fd.append("file", p.blob, p.fname);
      if (p.caption) fd.append("caption", p.caption);
      if (p.voice) { fd.append("voice", "1"); fd.append("duration", String(p.dur)); }
      if (p.reply) fd.append("reply_to", p.reply);
      (p.mentions || []).forEach(function (u) { fd.append("mentions", u); });
      var x = new XMLHttpRequest();
      p.xhr = x;
      x.open("POST", BASE + "/upload");
      x.setRequestHeader("X-CSRF-Token", CSRF);
      x.setRequestHeader("Accept", "application/json");
      x.upload.onprogress = function (e) {
        if (e.lengthComputable) { p.pct = Math.min(99, Math.round(e.loaded * 100 / e.total)); paintPending(p); }
      };
      x.onload = function () {
        var j;
        try { j = JSON.parse(x.responseText) || {}; } catch (e) { j = {}; }
        if (x.status === 200 && j.ok) {
          var stick = nearBottom();
          drop(p);
          if (j.message) merge([j.message]);
          render();
          if (stick) toBottom();
          schedule(0);
        } else {
          fail(p, j.error || (x.status === 413 ? "too_large" : "generic"));
        }
        done();
      };
      x.onerror = function () { fail(p, "network"); done(); };
      x.onabort = function () { drop(p); render(); done(); };
      x.send(fd);
    });
  }
  function pump() {
    if (busy || !queue.length) return;
    var p = queue.shift();
    busy = true;
    prepare(p).then(function () { return upload(p); }).then(function () { busy = false; pump(); });
  }
  function addFiles(files) {
    if (!clip) return;   // TC_CHAT_FILES=0
    files = Array.prototype.slice.call(files || []);
    if (!files.length) return;
    if (files.length > 5) { C.toast(tt("chat.err.five", "Up to 5 files at a time."), "error"); files = files.slice(0, 5); }
    var ok = files.filter(function (f) {
      var img = /^image\//.test(f.type), why = null;
      if (!img && !DOC.test(f.name || "")) why = "bad_type";
      else if (f.size > FILE_MAX) why = "too_large";
      if (why) C.toast(C.errText(why), "error");
      return !why;
    });
    if (!ok.length) return;
    var caption = input.value.trim();
    if (caption.length > 4000) { C.toast(C.errText("too_long"), "error"); return; }
    var rep = replyTo ? replyTo.id : null, ments = mentionsIn(caption);
    input.value = ""; picked = {}; grow(); clearReply();
    ok.forEach(function (f, i) {   // the caption, its mentions and the reply go with the first file
      var p = { file: f, img: /^image\//.test(f.type), name: f.name || "file", key: ++seq, state: "wait",
                caption: i ? "" : caption, reply: i ? null : rep, mentions: i ? [] : ments };
      pending.push(p); queue.push(p);
    });
    render(); toBottom(); pump();
  }
  if (clip && fileIn) {
    clip.addEventListener("click", function () { fileIn.click(); });
    fileIn.addEventListener("change", function () { addFiles(fileIn.files); fileIn.value = ""; });
    input.addEventListener("paste", function (e) {   // desktop: paste a screenshot
      var fs = e.clipboardData && e.clipboardData.files;
      if (fs && fs.length) { e.preventDefault(); addFiles(fs); }
    });
    var hasFiles = function (e) { return e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], "Files") >= 0; };
    root.addEventListener("dragover", function (e) { if (hasFiles(e)) { e.preventDefault(); root.classList.add("is-drop"); } });
    root.addEventListener("dragleave", function (e) { if (!root.contains(e.relatedTarget)) root.classList.remove("is-drop"); });
    root.addEventListener("drop", function (e) {
      root.classList.remove("is-drop");
      if (!hasFiles(e)) return;
      e.preventDefault();
      addFiles(e.dataTransfer.files);
    });
  }

  /* ------------------------------------------------------------ voice messages */
  var mic = document.getElementById("chatMic"), recBar = document.getElementById("chatRec");
  var recT = document.getElementById("chatRecT");
  var VOICE_MAX = 120, rec = null, player = null;
  function fmtDur(s) { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + ("0" + s % 60).slice(-2); }
  function paintCompose() { form.classList.toggle("has-text", !!input.value.trim()); }
  function stopTracks(s) { if (s) s.getTracks().forEach(function (t) { t.stop(); }); }
  function noMic(denied) {
    C.toast(denied ? tt("chat.err.mic_denied", "Allow the microphone for this site to send voice messages.")
                   : tt("chat.err.no_mic", "This phone or browser cannot record voice. You can still type."), "error");
  }
  function recUi(on) {
    form.classList.toggle("is-rec", on);
    recBar.hidden = !on;
    recT.textContent = "0:00";
  }
  function startRec() {
    var md = navigator.mediaDevices;
    if (rec) return;
    if (!window.MediaRecorder || !md || !md.getUserMedia) { noMic(false); return; }
    var r = rec = { chunks: [] };
    md.getUserMedia({ audio: true }).then(function (stream) {
      r.stream = stream;
      if (rec !== r) { stopTracks(stream); return; }   // cancelled while the browser asked
      var mime = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"].filter(function (t) {
        return MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t);
      })[0];
      // 32 kbps Opus is clear speech; the browser default (~128 kbps) is music quality, 4x the DB bytes
      var opt = { audioBitsPerSecond: 32000 };
      if (mime) opt.mimeType = mime;
      try { r.mr = new MediaRecorder(stream, opt); r.mr.start(); }
      catch (e) { stopTracks(stream); rec = null; noMic(false); return; }
      r.mr.ondataavailable = function (e) { if (e.data && e.data.size) r.chunks.push(e.data); };
      r.mr.onstop = function () { recDone(r); };
      r.t0 = Date.now();
      recUi(true);
      ping("voice");
      r.tick = setInterval(function () {
        var s = (Date.now() - r.t0) / 1000;
        recT.textContent = fmtDur(Math.min(s, VOICE_MAX));
        ping("voice");
        if (s >= VOICE_MAX) stopRec(true);   // the limit: send what we have
      }, 250);
    }, function (err) {
      if (rec === r) rec = null;
      noMic(!!err && (err.name === "NotAllowedError" || err.name === "SecurityError"));
    });
  }
  function stopRec(send) {
    var r = rec;
    if (!r) return;
    rec = null; r.send = send;
    clearInterval(r.tick);
    if (!send) ping("off");   // before typed.s is cleared, or ping() thinks there is nothing to stop
    typed.s = "";
    if (!r.mr) return;   // still asking for the mic: the answer stops the tracks
    recUi(false);
    r.dur = (Date.now() - r.t0) / 1000;
    if (r.mr.state !== "inactive") r.mr.stop(); else recDone(r);
  }
  function recDone(r) {
    stopTracks(r.stream);
    if (!r.send || r.done) return;
    r.done = true;
    var type = (r.mr.mimeType || "audio/webm").split(";")[0];
    var blob = new Blob(r.chunks, { type: type });
    if (!blob.size) { C.toast(C.errText("generic"), "error"); return; }
    if (blob.size > FILE_MAX) { C.toast(C.errText("too_large"), "error"); return; }
    var p = { voice: true, blob: blob, fname: "voice." + (/ogg/.test(type) ? "ogg" : /mp4|aac/.test(type) ? "m4a" : "webm"),
              dur: Math.max(1, Math.min(VOICE_MAX, Math.round(r.dur))), name: tt("chat.voice", "Voice message"),
              key: ++seq, state: "wait", caption: "", reply: replyTo ? replyTo.id : null, mentions: [] };
    clearReply();
    pending.push(p); queue.push(p);
    render(); toBottom(); pump();
  }
  if (mic && recBar) {
    mic.hidden = false;
    form.classList.add("can-voice");
    mic.addEventListener("click", startRec);
    document.getElementById("chatRecX").addEventListener("click", function () { stopRec(false); });
    document.getElementById("chatRecSend").addEventListener("click", function () { stopRec(true); });
    window.addEventListener("pagehide", function () { stopRec(false); });
    // phones: another app or a locked screen: drop the recording, free the mic (no auto-send at 2 min)
    document.addEventListener("visibilitychange", function () { if (document.visibilityState === "hidden") stopRec(false); });
  }
  // the player in a bubble: one Audio at a time; a re-render hands the playing one its new node
  function voiceNode(f) {
    var w = el("div", "chat-voice");
    var b = el("button", "chat-voice-btn"); b.type = "button";
    b.appendChild(icon("play"));
    var bar = el("span", "chat-voice-bar"), fill = el("span", "chat-voice-fill");
    bar.appendChild(fill);
    bar.setAttribute("role", "slider"); bar.tabIndex = 0;
    bar.setAttribute("aria-label", tt("chat.voice", "Voice message"));
    bar.setAttribute("aria-valuemin", "0");
    var t = el("bdi", "chat-voice-t"); t.dir = "ltr";
    w.appendChild(b); w.appendChild(bar); w.appendChild(t);
    var ui = { b: b, bar: bar, fill: fill, t: t, f: f };
    b.addEventListener("click", function () { playVoice(ui); });
    bar.addEventListener("click", function (e) { seekVoice(ui, e); });
    bar.addEventListener("keydown", function (e) {   // arrows: 5 s back / on (left and right swap in Arabic)
      var d = { ArrowRight: 5, ArrowUp: 5, ArrowLeft: -5, ArrowDown: -5 }[e.key];
      if (!d) return;
      e.preventDefault();
      if ((e.key === "ArrowRight" || e.key === "ArrowLeft") && getComputedStyle(root).direction === "rtl") d = -d;
      if (!player || player.f.id !== f.id) { playVoice(ui); return; }
      var a = player.a, total = isFinite(a.duration) && a.duration > 0 ? a.duration : (f.dur || 0);
      a.currentTime = Math.max(0, Math.min(total, a.currentTime + d));
    });
    if (player && player.f.id === f.id) player.ui = ui;
    paintVoice(ui);
    return w;
  }
  function paintVoice(ui) {
    var on = player && player.f.id === ui.f.id ? player : null, a = on && on.a;
    var playing = !!a && !a.paused, label = playing ? tt("chat.pause", "Pause") : tt("chat.play", "Play");
    ui.b.querySelector("use").setAttribute("href", "#i-" + (playing ? "pause" : "play"));
    ui.b.title = label;
    ui.b.setAttribute("aria-label", label + ": " + tt("chat.voice", "Voice message") + " " + fmtDur(ui.f.dur));
    // a MediaRecorder WebM often reports no duration: the length the sender's page measured
    var total = a && isFinite(a.duration) && a.duration > 0 ? a.duration : (ui.f.dur || 0), cur = a ? a.currentTime : 0;
    ui.fill.style.width = total ? Math.min(100, cur * 100 / total) + "%" : "0";
    ui.t.textContent = fmtDur(cur > 0 ? cur : ui.f.dur);
    ui.bar.setAttribute("aria-valuemax", String(Math.round(total)));
    ui.bar.setAttribute("aria-valuenow", String(Math.floor(cur)));
    ui.bar.setAttribute("aria-valuetext", fmtDur(cur));
  }
  function playVoice(ui) {
    if (player && player.f.id === ui.f.id) {
      if (player.a.paused) player.a.play().catch(function () {}); else player.a.pause();
      return;
    }
    if (player) { var old = player; player = null; old.a.pause(); if (old.ui) paintVoice(old.ui); }
    var a = new Audio("/chat/f/" + ui.f.id + "?inline=1"), p = player = { a: a, f: ui.f, ui: ui };
    function paint() { if (p.ui) paintVoice(p.ui); }
    ["play", "pause", "timeupdate", "durationchange"].forEach(function (ev) { a.addEventListener(ev, paint); });
    a.addEventListener("ended", function () { if (player === p) player = null; paint(); });
    a.addEventListener("error", function () {
      if (player === p) { player = null; C.toast(C.errText("generic"), "error"); }
      paint();
    });
    a.play().catch(function (e) { if (e && e.name === "NotAllowedError" && player === p) { player = null; paint(); } });
    paint();
  }
  function seekVoice(ui, e) {
    if (!player || player.f.id !== ui.f.id) { playVoice(ui); return; }
    var a = player.a, r = e.currentTarget.getBoundingClientRect();
    if (!isFinite(a.duration) || !a.duration || !r.width) return;
    var k = (e.clientX - r.left) / r.width;
    if (getComputedStyle(root).direction === "rtl") k = 1 - k;
    a.currentTime = Math.max(0, Math.min(1, k)) * a.duration;
  }

  /* ------------------------------------------------------------ typing */
  var typed = { s: "", at: 0 }, typEl = document.getElementById("chatTyping"), typTimer = 0;
  function ping(state) {   // 'text' / 'voice' at most every 3 s; 'off' once
    var now = Date.now();
    if (state === "off" ? !typed.s : typed.s === state && now - typed.at < 3000) return;
    typed = { s: state === "off" ? "" : state, at: now };
    api("POST", BASE + "/typing", { state: state });
  }
  function paintTyping(who) {
    clearTimeout(typTimer);
    if (!typEl) return;
    var txt = "", one = who[0];
    if (who.length > 1) txt = tt("chat.typing_n", "{n} people are typing…").replace("{n}", who.length);
    else if (one) txt = (one.state === "voice" ? tt("chat.typing_voice", "{n} is recording voice…")
                                               : tt("chat.typing", "{n} is typing…")).replace("{n}", function () { return one.name; });
    if (typEl.textContent !== txt) typEl.textContent = txt;
    if (typEl.hidden !== !txt) typEl.hidden = !txt;
    typEl.parentNode.classList.toggle("is-typing", !!txt);
    if (txt) typTimer = setTimeout(function () { paintTyping([]); }, 6000);
  }

  /* ------------------------------------------------------------ actions */
  function send() {
    var text = input.value.trim();
    if (!text || sendBtn.disabled) return;
    if (text.length > 4000) { C.toast(C.errText("too_long"), "error"); return; }
    sendBtn.disabled = true;
    var ments = mentionsIn(text), keep = picked;
    input.value = ""; picked = {}; grow();
    typed.s = "";   // the server clears my 'typing' with the message
    api("POST", BASE + "/send", { body: text, reply_to: replyTo ? replyTo.id : null, mentions: ments }).then(function (j) {
      sendBtn.disabled = false;
      if (!j.ok) {
        if (!input.value) { input.value = text; picked = keep; grow(); }   // give the text back
        C.toast(C.errText(j.error), "error");
        return;
      }
      clearReply();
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
      gone(m);
      goneIds([m.id]);
      render();
    });
  }
  var rxBusy = {};
  function react(m, e) {
    if (rxBusy[m.id]) return;
    rxBusy[m.id] = true;
    api("POST", BASE + "/m/" + m.id + "/react", { emoji: e }).then(function (j) {
      rxBusy[m.id] = false;
      if (!j.ok) { C.toast(C.errText(j.error), "error"); return; }
      var stick = nearBottom();
      setRx(m.id, j.reactions);
      if (stick) toBottom();
    });
  }

  /* ------------------------------------------------------------ @mentions (groups) */
  var ment = document.getElementById("chatMent"), mentHits = [], mentAt = 0;
  var MENT_RE = /(^|\s)@([^@\n]{0,30})$/;   // '@' at the start or after a space, then what is typed so far
  function mentionsIn(text) {   // only names still in the text
    return Object.keys(picked).filter(function (u) { return text.indexOf("@" + picked[u]) >= 0; });
  }
  function paintMent() {
    if (!ment) return;
    var pos = input.selectionStart, hit = pos === input.selectionEnd && MENT_RE.exec(input.value.slice(0, pos));
    mentHits = [];
    if (hit) {
      var q = hit[2].toLowerCase();
      mentHits = Object.keys(reads).map(function (u) { return { u: u, n: (reads[u] && reads[u][2]) || names[u] || u }; })
        .filter(function (p) {
          var n = p.n.toLowerCase();
          return !q || n.indexOf(q) === 0 || n.indexOf(" " + q) >= 0 || p.u.toLowerCase().indexOf(q) === 0;
        })
        .sort(function (a, b) { return a.n.localeCompare(b.n); }).slice(0, 8);
    }
    ment.textContent = "";
    mentAt = 0;
    mentHits.forEach(function (p, i) {
      var b = el("button", "chat-ment-opt" + (i ? "" : " is-active")); b.type = "button";
      b.setAttribute("role", "option"); b.id = "chatMent-" + i; b.tabIndex = -1;
      b.setAttribute("aria-selected", i ? "false" : "true");
      var nm = el("b", "", p.n); nm.dir = "auto";
      var un = el("small", "muted", p.u); un.dir = "ltr";
      b.appendChild(nm); b.appendChild(un);
      b.addEventListener("mousedown", function (e) { e.preventDefault(); });   // the text box keeps focus (and the keyboard)
      b.addEventListener("click", function () { pickMent(p); });
      ment.appendChild(b);
    });
    var was = ment.hidden;
    // from the thread's real height (fit() sets it from the visual viewport): vh ignores the keyboard
    ment.style.maxHeight = Math.max(96, Math.min(220, Math.round(root.clientHeight * 0.3))) + "px";
    mentOpen(!!mentHits.length);
    if (was !== ment.hidden && nearBottom()) toBottom();
  }
  function mentOpen(on) {
    ment.hidden = !on;
    input.setAttribute("aria-expanded", on ? "true" : "false");
    if (on) input.setAttribute("aria-activedescendant", "chatMent-" + mentAt);
    else input.removeAttribute("aria-activedescendant");
  }
  function moveMent(d) {
    var opts = ment.children;
    mentAt = (mentAt + d + opts.length) % opts.length;
    Array.prototype.forEach.call(opts, function (o, i) {
      o.classList.toggle("is-active", i === mentAt);
      o.setAttribute("aria-selected", i === mentAt ? "true" : "false");
    });
    input.setAttribute("aria-activedescendant", opts[mentAt].id);
    opts[mentAt].scrollIntoView({ block: "nearest" });
  }
  function pickMent(p) {
    var pos = input.selectionStart, before = input.value.slice(0, pos), at = before.lastIndexOf("@");
    var ins = "@" + p.n + " ";
    input.value = before.slice(0, at) + ins + input.value.slice(pos);
    input.setSelectionRange(at + ins.length, at + ins.length);
    picked[p.u] = p.n;
    input.focus();
    grow(); paintMent();
  }
  if (ment) {
    input.addEventListener("click", paintMent);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", "chatMent");
    input.setAttribute("aria-expanded", "false");
  }

  /* ------------------------------------------------------------ mute */
  var muteBtn = document.getElementById("chatMute"), muteMenu = document.getElementById("chatMuteMenu");
  function paintMute(v) {
    var st = document.getElementById("chatMuteSt");
    muteBtn.querySelector("use").setAttribute("href", "#i-" + (v ? "bell-off" : "bell"));
    muteBtn.classList.toggle("is-muted", !!v);
    muteMenu.querySelector('[data-mute="off"]').hidden = !v;
    st.textContent = "";
    if (!v) { st.textContent = tt("chat.mute_none", "You get notifications for this chat."); return; }
    if (v === "always") { st.textContent = tt("chat.muted_always", "Muted"); return; }
    var parts = tt("chat.muted_until", "Muted until {t}").split("{t}");
    st.appendChild(document.createTextNode(parts[0]));
    var b = el("bdi", "", v); b.dir = "ltr";
    st.appendChild(b);
    st.appendChild(document.createTextNode(parts[1] || ""));
  }
  function closeMute() { muteMenu.hidden = true; muteBtn.setAttribute("aria-expanded", "false"); }
  if (muteBtn && muteMenu) {
    paintMute(data.muted || null);
    muteBtn.addEventListener("click", function () {
      if (!muteMenu.hidden) { closeMute(); return; }
      paintMute(data.muted || null);   // the dictionary may have loaded after the first paint
      muteMenu.hidden = false; muteBtn.setAttribute("aria-expanded", "true");
      var first = muteMenu.querySelector("button:not([hidden])");
      if (first && desktop) first.focus();
    });
    muteMenu.addEventListener("click", function (e) {
      if (e.target.closest("[data-go=leave]")) { closeMute(); if (leaveBtn) leaveBtn.click(); return; }
      var b = e.target.closest("[data-mute]");
      if (!b) return;
      api("POST", BASE + "/mute", { "for": b.getAttribute("data-mute") }).then(function (j) {
        if (!j.ok) { C.toast(C.errText(j.error), "error"); return; }
        data.muted = j.muted || null;
        paintMute(data.muted);
        closeMute();
        C.toast(data.muted ? tt("chat.muted_t", "Muted. You will still see a mention of you.")
                           : tt("chat.unmuted_t", "Notifications are on for this chat."), "");
      });
    });
    document.addEventListener("click", function (e) { if (!muteMenu.hidden && !e.target.closest(".chat-mute")) closeMute(); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !muteMenu.hidden) { closeMute(); muteBtn.focus(); }
    });
  }

  function grow() {   // a taller composer shrinks the log: keep the newest line in view
    var stick = nearBottom();
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
    input.dir = input.value.trim() ? "auto" : "";   // '@Bob Tester' stays '@Bob Tester' on an Arabic page
    paintCompose();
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
  input.addEventListener("input", function () { grow(); paintMent(); ping(input.value.trim() ? "text" : "off"); });
  input.addEventListener("keydown", function (e) {
    if (ment && !ment.hidden && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      e.preventDefault(); moveMent(e.key === "ArrowDown" ? 1 : -1); return;
    }
    if (ment && !ment.hidden && (e.key === "Escape" || (e.key === "Enter" && !e.shiftKey && !e.isComposing) || e.key === "Tab")) {
      e.preventDefault();
      if (e.key === "Escape") mentOpen(false); else pickMent(mentHits[mentAt]);
      return;
    }
    if (e.key === "Escape" && replyTo) { e.preventDefault(); clearReply(); return; }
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
