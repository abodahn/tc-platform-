/* TC Platform — the call room (/calls/r/<code>).

   WebRTC full mesh: one RTCPeerConnection per pair of people (max 4 people, so
   at most 3 per phone). The server only relays small signals through short
   HTTP requests (POST /signal, GET /poll every second): no sockets, because
   production runs one worker.

   Negotiation is MDN's "perfect negotiation": the peer with the greater
   username is polite (gives way on an offer collision); the other one
   (the initiator) creates the connection. Every page load has its own session
   id (sid) carried inside each signal, so a reloaded page is told apart from
   the old one and stale signals for the old page are dropped.

   Signal kinds: offer / answer (an RTCSessionDescription), ice (a batch of
   candidates), restart ('hello' on load, 'rebuild' after a failed link),
   bye ('left' on hang-up, 'away' when the page goes away: maybe a reload). */
(function () {
  "use strict";
  var root = document.getElementById("callRoom");
  if (!root) return;
  var C = window.tcCalls || {};
  var tt = C.tt || function (k, f) { return f; };
  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var CODE = root.dataset.code, ME = root.dataset.me, MODE = root.dataset.mode;
  var MAX = parseInt(root.dataset.max, 10) || 4;
  var BASE = "/calls/r/" + encodeURIComponent(CODE);
  var SID = Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
  var $ = function (id) { return document.getElementById(id); };
  var room = {};
  try { room = JSON.parse($("callRoomData").textContent) || {}; } catch (e) { room = {}; }

  var ui = {
    title: $("crTitle"), status: $("crStatus"), timer: $("crTimer"), grid: $("crGrid"),
    alone: $("crAlone"), self: $("crSelf"), selfVideo: $("crSelfVideo"), notice: $("crNotice"),
    sound: $("crSound"), bar: $("crBar"), mic: $("crMic"), cam: $("crCam"), flip: $("crFlip"),
    share: $("crShare"), add: $("crAdd"), hang: $("crHang"), over: $("crOver"), back: $("crBack"),
  };
  ui.bar.setAttribute("aria-label", tt("calls.controls", "Call controls"));
  document.documentElement.classList.add("in-call");

  var iceServers = [{ urls: ["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"] }];
  var local = { stream: new MediaStream(), audio: null, video: null, screen: null, facing: "user", micOn: true };
  var peers = {};          // username -> peer
  var tiles = {};          // username -> {el, video, av, name, mute, net}
  var known = {};          // username -> last member state seen (for "X left" toasts)
  var away = {};           // username -> time of a 'bye away' (do not redial at once)
  var lastId = 0, joined = false, ended = false, skew = 0, wake = null, startedAt = null;

  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
  function initials(n) { return C.initials ? C.initials(n) : String(n || "?").charAt(0).toUpperCase(); }
  function toast(m, t) { if (window.tcToast) window.tcToast(m, t || ""); }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function member(u) { return (room.members || []).filter(function (m) { return m.username === u; })[0]; }
  function nameOf(u) { var m = member(u); return (m && m.name) || u; }
  function initiator(u) { return ME < u; }          // the impolite peer dials
  function setText(node, key, fb) { node.setAttribute("data-i18n", key); node.textContent = tt(key, fb); }
  function setIcon(btn, name) { var u = btn.querySelector("use"); if (u) u.setAttribute("href", "#i-" + name); }

  function req(method, url, body, keepalive) {
    var o = { method: method, credentials: "same-origin", headers: { "Accept": "application/json" } };
    if (keepalive) o.keepalive = true;
    if (method !== "GET") {
      o.headers["Content-Type"] = "application/json";
      o.headers["X-CSRF-Token"] = CSRF;
      o.body = JSON.stringify(body || {});
    }
    return fetch(url, o).then(function (r) {
      var d = Date.parse(r.headers.get("Date") || "");
      if (!isNaN(d)) skew = Date.now() - d;          // server clock vs mine, for the call timer
      return r.json().catch(function () { return {}; }).then(function (j) { j = j || {}; j._status = r.status; return j; });
    }, function () { return { ok: false, error: "network", _status: 0 }; });
  }

  /* ---------------------------------------------------------- signalling */
  var chain = Promise.resolve();
  function send(to, kind, data, keepalive) {
    var p = peers[to];
    var body = { to: to, kind: kind, payload: JSON.stringify({ sid: SID, to: p ? p.rsid : null, d: data }) };
    if (keepalive) return req("POST", BASE + "/signal", body, true);
    // one at a time: the receiver must see an offer before its ICE candidates
    chain = chain.then(function () { return req("POST", BASE + "/signal", body); })
      .then(function (j) { if (j && j.error === "ended") onEnded(); }, function () {});
    return chain;
  }

  async function onSignal(s) {
    var u = s.from, msg;
    try { msg = JSON.parse(s.payload); } catch (e) { return; }
    if (!msg || (msg.to && msg.to !== SID)) return;          // meant for an older page of mine
    var p = peers[u];
    if (p && p.rsid && msg.sid && p.rsid !== msg.sid) { closePeer(u); p = null; }   // they reloaded
    if (p && !p.rsid) p.rsid = msg.sid;
    var d = msg.d;
    if (s.kind === "bye") {
      if (p) closePeer(u);
      if (d === "away") away[u] = Date.now();
      paintTile(u);
      return;
    }
    if (s.kind === "restart") {
      delete away[u];
      if (d === "rebuild" && p) { closePeer(u); p = null; }
      if (!p && initiator(u) && isLive(u)) ensurePeer(u, msg.sid);
      return;
    }
    if (s.kind === "offer" || s.kind === "answer") {
      if (!p) { if (s.kind !== "offer") return; p = ensurePeer(u, msg.sid); }
      try { await onDescription(p, d); } catch (e) { if (window.console) console.warn("call: description", e); }
      return;
    }
    if (s.kind === "ice" && p && Array.isArray(d)) {
      for (var i = 0; i < d.length; i++) {
        try { await p.pc.addIceCandidate(d[i]); } catch (e) { if (!p.ignoreOffer && window.console) console.warn("call: ice", e); }
      }
    }
  }

  async function setLocal(pc) {
    try { await pc.setLocalDescription(); }
    catch (e) {   // older Safari: no implicit description
      var desc = pc.signalingState === "have-remote-offer" ? await pc.createAnswer() : await pc.createOffer();
      await pc.setLocalDescription(desc);
    }
  }

  async function onDescription(p, desc) {
    var pc = p.pc;
    var collision = desc.type === "offer" && (p.makingOffer || pc.signalingState !== "stable");
    p.ignoreOffer = !p.polite && collision;
    if (p.ignoreOffer) return;
    if (collision && pc.signalingState === "have-local-offer") {
      try { await pc.setLocalDescription({ type: "rollback" }); } catch (e) { /* implicit rollback */ }
    }
    await pc.setRemoteDescription(desc);
    if (desc.type === "offer") {
      await setLocal(pc);
      send(p.u, "answer", { type: pc.localDescription.type, sdp: pc.localDescription.sdp });
    }
  }

  /* ---------------------------------------------------------- peers */
  function isLive(u) { var m = member(u); return !!(m && m.state === "joined" && m.online); }

  function videoTrack() { return local.screen || local.video; }

  function ensurePeer(u, rsid) {
    if (peers[u]) return peers[u];
    var pc = new RTCPeerConnection({ iceServers: iceServers, bundlePolicy: "max-bundle" });
    var p = { u: u, pc: pc, rsid: rsid || null, polite: ME > u, makingOffer: false, ignoreOffer: false,
              stream: new MediaStream(), remote: { mic: true, cam: true, screen: false },
              iceQ: [], iceTimer: 0, failTimer: 0, dialTimer: 0, net: "connecting", weak: false, stats: null,
              audioSender: null, videoSender: null, an: null };
    peers[u] = p;
    if (initiator(u)) p.dialTimer = setTimeout(function () { rebuild(p); }, 15000);
    if (local.audio) p.audioSender = pc.addTrack(local.audio, local.stream);
    var v = videoTrack();
    if (v) p.videoSender = pc.addTrack(v, local.stream);
    // tiny control channel for mic / camera state (negotiated: no signalling of its own)
    try {
      p.dc = pc.createDataChannel("ctl", { negotiated: true, id: 0 });
      p.dc.onopen = function () { sendCtl(p); };
      p.dc.onmessage = function (e) {
        try { var m = JSON.parse(e.data); p.remote = { mic: m.mic !== false, cam: m.cam !== false, screen: !!m.screen }; } catch (x) { /* ignore */ }
        paintTile(u);
      };
    } catch (e) { p.dc = null; }
    pc.ontrack = function (e) {
      // a new stream object per added track: some browsers ignore tracks added to a playing one
      var have = p.stream.getTracks();
      if (have.indexOf(e.track) < 0) p.stream = new MediaStream(have.concat([e.track]));
      e.track.onmute = e.track.onunmute = e.track.onended = function () { paintTile(u); };
      var t = ensureTile(u);
      t.video.srcObject = p.stream;
      play(t.video);
      if (e.track.kind === "audio") listen(p);
      paintTile(u);
    };
    pc.onnegotiationneeded = async function () {
      try {
        p.makingOffer = true;
        await setLocal(pc);
        var ld = pc.localDescription;
        send(u, ld.type === "answer" ? "answer" : "offer", { type: ld.type, sdp: ld.sdp });
      } catch (e) { if (window.console) console.warn("call: negotiation", e); }
      finally { p.makingOffer = false; }
    };
    pc.onicecandidate = function (e) {
      if (!e.candidate) return;
      p.iceQ.push(e.candidate.toJSON ? e.candidate.toJSON() : e.candidate);
      if (!p.iceTimer) p.iceTimer = setTimeout(function () {     // batch: fewer requests
        p.iceTimer = 0;
        var q = p.iceQ.splice(0);
        if (q.length && peers[u] === p) send(u, "ice", q);
      }, 150);
    };
    var onState = function () { onConn(p); };
    pc.onconnectionstatechange = onState;
    pc.oniceconnectionstatechange = onState;
    var t = ensureTile(u);
    t.video.srcObject = p.stream;
    paintTile(u);
    bitrates();
    return p;
  }

  function closePeer(u) {
    var p = peers[u];
    if (!p) return;
    delete peers[u];
    clearTimeout(p.iceTimer); clearTimeout(p.failTimer); clearTimeout(p.dialTimer);
    if (p.an) { try { p.an.src.disconnect(); } catch (e) { /* gone */ } }
    try { p.pc.close(); } catch (e) { /* closed */ }
    var t = tiles[u];
    if (t) t.video.srcObject = null;
    bitrates();
  }

  function onConn(p) {
    if (peers[p.u] !== p) return;
    var s = p.pc.connectionState || p.pc.iceConnectionState;
    if (s === "connected" || s === "completed") {
      p.net = "ok";
      clearTimeout(p.failTimer); p.failTimer = 0;
      clearTimeout(p.dialTimer); p.dialTimer = 0;
      bitrates();
      if (!startedAt) startedAt = Date.now();
    } else if (s === "disconnected") {
      p.net = "reconnecting";
    } else if (s === "failed") {
      p.net = "reconnecting";
      try { if (p.pc.restartIce) p.pc.restartIce(); } catch (e) { /* old browser */ }
      // still down after an ICE restart: the initiator builds a fresh connection
      if (!p.failTimer && initiator(p.u)) p.failTimer = setTimeout(function () { rebuild(p); }, 12000);
    } else if (s !== "closed") {
      p.net = "connecting";
    }
    paintTile(p.u);
    paintStatus();
  }

  // initiator only: drop a link that is not up and dial a fresh one
  function rebuild(p) {
    if (peers[p.u] !== p || p.net === "ok") return;
    var rs = p.rsid;
    send(p.u, "restart", "rebuild");
    closePeer(p.u);
    if (isLive(p.u)) ensurePeer(p.u, rs);
  }

  function sendCtl(p) {
    if (!p.dc || p.dc.readyState !== "open") return;
    try { p.dc.send(JSON.stringify({ mic: !!(local.audio && local.audio.enabled), cam: !!videoTrack(), screen: !!local.screen })); } catch (e) { /* closed */ }
  }
  function ctlAll() { Object.keys(peers).forEach(function (u) { sendCtl(peers[u]); }); }

  // A 4-way mesh sends the same video up to 3 times: one-to-one gets HD, more people
  // share the upload (smaller picture, lower rate) so factory Wi-Fi and phones hold.
  function bitrates() {
    var n = Object.keys(peers).length;
    var screen = !!local.screen;
    var cap = n <= 1 ? 1800000 : (n === 2 ? 900000 : 550000);
    var scale = screen ? 1 : (n <= 1 ? 1 : (n === 2 ? 1.5 : 2));
    Object.keys(peers).forEach(function (u) {
      var s = peers[u].videoSender;
      if (!s || !s.getParameters || !s.track) return;
      try {
        var prm = s.getParameters();
        if (!prm.encodings || !prm.encodings.length) return;   // not negotiated yet: done again on 'connected'
        var e = prm.encodings[0];
        if (e.maxBitrate === cap && (e.scaleResolutionDownBy || 1) === scale) return;
        e.maxBitrate = cap;
        e.scaleResolutionDownBy = scale;
        s.setParameters(prm).catch(function () {});
      } catch (e) { /* unsupported */ }
    });
  }

  // replace the outgoing video on every connection (camera <-> screen <-> nothing)
  function setOutgoingVideo(track) {
    if (track && "contentHint" in track) track.contentHint = track === local.screen ? "detail" : "motion";
    Object.keys(peers).forEach(function (u) {
      var p = peers[u];
      if (p.videoSender) p.videoSender.replaceTrack(track).catch(function () {});
      else if (track) p.videoSender = p.pc.addTrack(track, local.stream);   // renegotiates
    });
    local.stream.getVideoTracks().forEach(function (t) { local.stream.removeTrack(t); });
    if (track) local.stream.addTrack(track);
    setTimeout(bitrates, 500);
    ctlAll();
    paintSelf();
  }

  /* ---------------------------------------------------------- media */
  function audioC() { return { echoCancellation: true, noiseSuppression: true, autoGainControl: true }; }
  function videoC() {
    // HD asked for; the browser lowers it on its own when the network or the phone cannot keep up
    return { facingMode: { ideal: local.facing }, width: { ideal: 1280 }, height: { ideal: 720 },
             frameRate: { ideal: 30, max: 30 } };
  }

  async function getMedia(wantVideo) {
    var md = navigator.mediaDevices, s = null, note = null;
    try { s = await md.getUserMedia({ audio: audioC(), video: wantVideo ? videoC() : false }); }
    catch (e) {
      if (wantVideo) {
        note = e && e.name === "NotAllowedError" ? ["calls.note.cam_blocked", "The camera is blocked, so you are on voice only. You can allow it in the browser settings."]
                                                 : ["calls.note.no_cam", "No camera found, so you are on voice only."];
        try { s = await md.getUserMedia({ audio: audioC(), video: false }); }
        catch (e2) { note = ["calls.note.no_media", "The microphone and camera are blocked. The others cannot hear or see you. Allow them in the browser settings, then reload."]; }
      } else {
        note = ["calls.note.mic_blocked", "The microphone is blocked. The others cannot hear you. Allow it in the browser settings, then reload."];
      }
    }
    if (s) {
      local.audio = s.getAudioTracks()[0] || null;
      local.video = s.getVideoTracks()[0] || null;
      s.getTracks().forEach(function (t) { local.stream.addTrack(t); });
      if (local.video) local.video.onended = function () { if (local.video && local.video.readyState === "ended") camOff(); };
    }
    if (note) notice(note[0], note[1]);
  }

  function notice(key, fb) {
    if (!key) { ui.notice.hidden = true; return; }
    setText(ui.notice, key, fb);
    ui.notice.hidden = false;
    clearTimeout(notice.t);
    notice.t = setTimeout(function () { ui.notice.hidden = true; }, 9000);
  }

  function play(v) {
    var pr = v.play && v.play();
    if (pr && pr.catch) pr.catch(function (e) { if (e && e.name === "NotAllowedError") ui.sound.hidden = false; });   // autoplay refused: ask for a tap
  }
  ui.sound.addEventListener("click", function () {
    ui.sound.hidden = true;
    Object.keys(tiles).forEach(function (u) { play(tiles[u].video); });
    if (an.ctx && an.ctx.state === "suspended") an.ctx.resume().catch(function () {});
  });

  async function camOn() {
    if (local.video) return;
    try {
      var s = await navigator.mediaDevices.getUserMedia({ video: videoC() });
      local.video = s.getVideoTracks()[0];
      local.video.onended = function () { if (local.video && local.video.readyState === "ended") camOff(); };
      if (!local.screen) setOutgoingVideo(local.video);
      checkCameras();
    } catch (e) {
      notice(e && e.name === "NotAllowedError" ? "calls.note.cam_blocked_short" : "calls.note.no_cam_short",
             e && e.name === "NotAllowedError" ? "The camera is blocked in the browser settings." : "No camera found.");
    }
    paintControls();
  }
  function camOff() {
    if (local.video) { local.video.onended = null; local.video.stop(); }
    local.video = null;
    if (!local.screen) setOutgoingVideo(null);
    paintControls();
  }

  async function flip() {
    if (!local.video || flip.busy) return;
    flip.busy = true;
    var was = local.facing;
    local.facing = was === "user" ? "environment" : "user";
    // many phones cannot open two cameras at once: let go of the old one first
    local.video.onended = null; local.video.stop();
    try {
      var s = await navigator.mediaDevices.getUserMedia({ video: videoC() });
      local.video = s.getVideoTracks()[0];
    } catch (e) {
      local.facing = was;
      try { local.video = (await navigator.mediaDevices.getUserMedia({ video: videoC() })).getVideoTracks()[0]; }
      catch (e2) { local.video = null; }
    }
    if (local.video) local.video.onended = function () { if (local.video && local.video.readyState === "ended") camOff(); };
    if (!local.screen) setOutgoingVideo(local.video);
    flip.busy = false;
    paintControls();
  }

  async function shareOn() {
    try {
      var s = await navigator.mediaDevices.getDisplayMedia({ video: { frameRate: { ideal: 15, max: 15 } }, audio: false });
      local.screen = s.getVideoTracks()[0];
      local.screen.onended = shareOff;
      setOutgoingVideo(local.screen);
    } catch (e) { /* cancelled */ }
    paintControls();
  }
  function shareOff() {
    if (local.screen) { local.screen.onended = null; local.screen.stop(); }
    local.screen = null;
    setOutgoingVideo(local.video);
    paintControls();
  }

  function checkCameras() {
    if (!ui.flip || !navigator.mediaDevices.enumerateDevices) return;
    navigator.mediaDevices.enumerateDevices().then(function (ds) {
      var n = ds.filter(function (d) { return d.kind === "videoinput"; }).length;
      ui.flip.hidden = n < 2;
    }).catch(function () {});
  }

  /* ---------------------------------------------------------- speaking rings */
  var an = { ctx: null, timer: 0 };
  function analyser(stream) {
    var AC = window.AudioContext || window.webkitAudioContext;
    if (!AC || !stream.getAudioTracks().length) return null;
    if (!an.ctx) {
      try { an.ctx = new AC(); } catch (e) { return null; }
      an.timer = setInterval(speakTick, 150);
    }
    if (an.ctx.state === "suspended") an.ctx.resume().catch(function () {});
    try {
      var src = an.ctx.createMediaStreamSource(new MediaStream([stream.getAudioTracks()[0]]));
      var node = an.ctx.createAnalyser(); node.fftSize = 512;
      src.connect(node);
      return { src: src, node: node, buf: new Uint8Array(node.fftSize), level: 0 };
    } catch (e) { return null; }
  }
  function level(a) {
    a.node.getByteTimeDomainData(a.buf);
    var sum = 0;
    for (var i = 0; i < a.buf.length; i++) { var x = (a.buf[i] - 128) / 128; sum += x * x; }
    a.level = a.level * 0.6 + Math.sqrt(sum / a.buf.length) * 0.4;   // smoothed, so the ring does not flicker
    return a.level > 0.03;
  }
  function listen(p) { if (!p.an) p.an = analyser(p.stream); }
  var selfAn = null;
  function speakTick() {
    Object.keys(peers).forEach(function (u) {
      var p = peers[u], t = tiles[u];
      if (p.an && t) t.el.classList.toggle("speaking", p.remote.mic && level(p.an));
    });
    if (selfAn) ui.self.classList.toggle("speaking", !!(local.audio && local.audio.enabled) && level(selfAn));
  }
  document.addEventListener("pointerdown", function () {
    if (an.ctx && an.ctx.state === "suspended") an.ctx.resume().catch(function () {});
    if (rb.ctx && rb.ctx.state === "suspended") rb.ctx.resume().catch(function () {});
  }, true);

  /* ---------------------------------------------------------- network quality */
  // Every 3 s: mark weak links on the tiles. Every ~15 s: send the numbers that explain
  // a bad call (route, round trip, bitrate, picture, loss) to the server log.
  var statsSent = 0;
  function readStats(p, rep) {
    var now = Date.now(), lost = 0, got = 0, inB = 0, outB = 0, pair = null, byId = {};
    var o = { peer: p.u };
    rep.forEach(function (r) { byId[r.id] = r; });
    rep.forEach(function (r) {
      if (r.type === "inbound-rtp" && !r.isRemote) {
        lost += r.packetsLost || 0; got += r.packetsReceived || 0; inB += r.bytesReceived || 0;
        if (r.kind === "video") {
          if (r.frameWidth) o.recv = r.frameWidth + "x" + r.frameHeight;
          if (r.framesPerSecond != null) o.fps_in = Math.round(r.framesPerSecond);
          var c = byId[r.codecId];
          if (c && c.mimeType) o.codec = c.mimeType;
        } else if (r.kind === "audio" && r.jitter != null) {
          o.jitter = Math.round(r.jitter * 1000);
        }
      } else if (r.type === "outbound-rtp" && !r.isRemote) {
        outB += r.bytesSent || 0;
        if (r.kind === "video") {
          if (r.frameWidth) o.send = r.frameWidth + "x" + r.frameHeight;
          if (r.framesPerSecond != null) o.fps_out = Math.round(r.framesPerSecond);
          if (r.qualityLimitationReason) o.limit = r.qualityLimitationReason;
        }
      } else if (r.type === "transport" && r.selectedCandidatePairId) {
        pair = byId[r.selectedCandidatePairId] || pair;
      }
    });
    if (!pair) rep.forEach(function (r) { if (!pair && r.type === "candidate-pair" && r.nominated && r.state === "succeeded") pair = r; });
    var rtt = 0;
    if (pair) {
      rtt = pair.currentRoundTripTime || 0;
      o.rtt = Math.round(rtt * 1000);
      var l = byId[pair.localCandidateId], rm = byId[pair.remoteCandidateId];
      if (l) { o.local = l.candidateType; o.proto = l.protocol; if (l.relayProtocol) o.relay = l.relayProtocol; }
      if (rm) o.remote = rm.candidateType;
    }
    var prev = p.stats || { lost: lost, got: got, inB: inB, outB: outB, t: now - 3000 };
    var dl = Math.max(0, lost - prev.lost), dg = Math.max(0, got - prev.got), dt = Math.max(1, now - prev.t) / 1000;
    o.in_kbps = Math.round(Math.max(0, inB - prev.inB) * 8 / 1000 / dt);
    o.out_kbps = Math.round(Math.max(0, outB - prev.outB) * 8 / 1000 / dt);
    o.loss = dl + dg ? Math.round(1000 * dl / (dl + dg)) / 10 : 0;
    p.stats = { lost: lost, got: got, inB: inB, outB: outB, t: now };
    var weak = (dl + dg > 20 && dl / (dl + dg) > 0.05) || rtt > 0.6;
    if (weak !== p.weak) { p.weak = weak; paintTile(p.u); }
    return o;
  }
  setInterval(function () {
    var list = Object.keys(peers).map(function (u) { return peers[u]; })
      .filter(function (p) { return p.net === "ok" && p.pc.getStats; });
    if (!list.length) return;
    Promise.all(list.map(function (p) {
      return p.pc.getStats().then(function (rep) { return peers[p.u] === p ? readStats(p, rep) : null; },
                                  function () { return null; });
    })).then(function (rows) {
      rows = rows.filter(Boolean);
      if (!rows.length || ended || Date.now() - statsSent < 15000) return;
      statsSent = Date.now();
      req("POST", BASE + "/stats", { at: (navigator.connection && navigator.connection.effectiveType) || "", peers: rows });
    });
  }, 3000);

  /* ---------------------------------------------------------- tiles */
  function ensureTile(u) {
    if (tiles[u]) return tiles[u];
    var n = $("crTileTpl").content.firstElementChild.cloneNode(true);
    var t = { el: n, video: n.querySelector("video"), av: n.querySelector(".cr-av"), name: n.querySelector(".cr-name"),
              mute: n.querySelector(".cr-tile-mute"), net: n.querySelector(".cr-net") };
    t.av.textContent = initials(nameOf(u));
    t.name.textContent = nameOf(u);
    n.setAttribute("role", "group");
    n.setAttribute("aria-label", nameOf(u));
    // tap a picture to see all of it (a machine shot) or fill the tile again
    n.addEventListener("click", function () { n.classList.toggle("fit"); });
    tiles[u] = t;
    ui.grid.appendChild(n);
    layout();
    return t;
  }
  function dropTile(u) {
    var t = tiles[u];
    if (!t) return;
    t.video.srcObject = null;
    t.el.remove();
    delete tiles[u];
    layout();
  }
  function layout() {
    var n = Object.keys(tiles).length;
    ui.grid.setAttribute("data-n", String(n));
    ui.alone.hidden = n > 0 || ended || !joined;
  }

  function paintTile(u) {
    var t = tiles[u];
    if (!t) return;
    var m = member(u) || {}, p = peers[u];
    var state;
    if (m.state === "invited") state = m.reach === "none" ? "unreachable" : "ringing";
    else if (m.state === "joined" && !m.online && !(p && p.net === "ok")) state = "offline";
    else if (!p) state = away[u] ? "reconnecting" : "connecting";
    else state = p.net === "ok" ? (p.weak ? "weak" : "ok") : p.net;
    t.el.setAttribute("data-state", state);
    var vt = p && p.stream.getVideoTracks()[0];
    var showVideo = !!(p && vt && vt.readyState === "live" && !vt.muted && p.remote.cam
      && state !== "ringing" && state !== "unreachable");
    t.el.classList.toggle("has-video", showVideo);
    t.el.classList.toggle("is-screen", !!(p && p.remote.screen));
    t.mute.hidden = !(p && !p.remote.mic);
    var nets = {
      ringing: ["calls.status.ringing", "Ringing…"],
      unreachable: ["calls.status.unreachable", "Won't hear it ring"],
      connecting: ["calls.status.connecting", "Connecting…"],
      reconnecting: ["calls.status.reconnecting", "Reconnecting…"], offline: ["calls.status.lost", "Connection lost"],
      weak: ["calls.status.weak", "Weak connection"],
    };
    if (nets[state]) setText(t.net, nets[state][0], nets[state][1]); else { t.net.textContent = ""; t.net.removeAttribute("data-i18n"); }
    var lbl = nameOf(u) + (t.mute.hidden ? "" : " · " + tt("calls.muted", "Muted")) + (t.net.textContent ? " · " + t.net.textContent : "");
    t.el.setAttribute("aria-label", lbl);
  }

  function paintSelf() {
    var v = videoTrack();
    ui.self.classList.toggle("has-video", !!v);
    ui.self.classList.toggle("mirror", !!(v && v === local.video && local.facing === "user"));
    if (v) {
      if (ui.selfVideo.srcObject !== local.stream) ui.selfVideo.srcObject = local.stream;
      var pr = ui.selfVideo.play && ui.selfVideo.play(); if (pr && pr.catch) pr.catch(function () {});
    }
    ui.self.querySelector(".cr-self-mute").hidden = !(local.audio && !local.audio.enabled) && !!local.audio;
  }

  function paintControls() {
    var micOn = !!(local.audio && local.audio.enabled);
    ui.mic.disabled = !local.audio;
    ui.mic.setAttribute("aria-pressed", micOn ? "false" : "true");
    ui.mic.classList.toggle("off", !micOn);
    setIcon(ui.mic, micOn ? "mic" : "mic-off");
    setText(ui.mic.querySelector(".cr-lbl"), micOn ? "calls.mute" : "calls.unmute", micOn ? "Mute" : "Unmute");
    if (ui.cam) {
      var camOnNow = !!local.video;
      ui.cam.disabled = !navigator.mediaDevices || !joined;
      ui.cam.setAttribute("aria-pressed", camOnNow ? "false" : "true");
      ui.cam.classList.toggle("off", !camOnNow);
      setIcon(ui.cam, camOnNow ? "video" : "video-off");
      setText(ui.cam.querySelector(".cr-lbl"), camOnNow ? "calls.cam_off" : "calls.cam_on", camOnNow ? "Camera off" : "Camera on");
      if (ui.flip && !local.video) ui.flip.hidden = true;
    }
    if (ui.share) {
      ui.share.hidden = !(navigator.mediaDevices && navigator.mediaDevices.getDisplayMedia) || window.matchMedia("(pointer: coarse)").matches;
      ui.share.setAttribute("aria-pressed", local.screen ? "true" : "false");
      ui.share.classList.toggle("on", !!local.screen);
      setText(ui.share.querySelector(".cr-lbl"), local.screen ? "calls.share_stop" : "calls.share", local.screen ? "Stop sharing" : "Share screen");
    }
    var live = (room.members || []).filter(function (m) { return m.state === "invited" || m.state === "joined"; }).length;
    ui.add.disabled = !joined || ended || live >= MAX;
    paintSelf();
  }

  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec));
    var h = Math.floor(sec / 3600), m = Math.floor(sec / 60) % 60, s = sec % 60;
    return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }
  function serverStart() {
    var t = Date.parse(String(room.started_at || "").replace(" ", "T") + "Z");
    return isNaN(t) ? null : t + skew;
  }

  function paintStatus() {
    var others = (room.members || []).filter(function (m) { return m.username !== ME; });
    var live = others.filter(function (m) { return m.state === "joined" || m.state === "invited"; });
    ui.title.textContent = (live.length ? live : others).map(function (m) { return m.name; }).join(", ") || tt("calls.title", "Calls");
    if (ended) return;
    var anyOk = Object.keys(peers).some(function (u) { return peers[u].net === "ok"; });
    var ringing = others.some(function (m) { return m.state === "invited"; });
    var key, fb;
    if (!joined) { key = "calls.status.starting"; fb = "Starting…"; }
    else if (anyOk) { key = null; }
    else if (others.some(function (m) { return m.state === "joined"; })) { key = "calls.status.connecting"; fb = "Connecting…"; }
    else if (ringing) { key = "calls.status.ringing"; fb = "Ringing…"; }
    else { key = "calls.waiting"; fb = "Waiting for the others…"; }
    ui.timer.hidden = !!key;
    ui.status.hidden = !key;
    if (key) setText(ui.status, key, fb);
    // the caller hears a ring-back tone while the others are still being rung
    ringback(joined && !anyOk && ringing && !others.some(function (m) { return m.state === "joined"; }));
    var deaf = others.filter(function (m) { return m.state === "invited" && m.reach === "none" && !warned[m.username]; });
    if (deaf.length) {
      deaf.forEach(function (m) { warned[m.username] = 1; });
      notice("calls.note.unreachable", "They won't hear it ring: the app is closed on their side and notifications are off. They'll get a missed call.");
    }
  }
  var warned = {};

  /* ---------------------------------------------------------- ring-back tone */
  // 425 Hz, 1 s on / 3 s off (synthesised; no audio file). Browsers may hold audio
  // until the first tap: the shared pointerdown handler below resumes it.
  var rb = { ctx: null, timer: 0 };
  function ringback(on) {
    if (!on) {
      if (rb.ctx) { clearInterval(rb.timer); try { rb.ctx.close(); } catch (e) { /* closed */ } rb.ctx = null; }
      return;
    }
    if (rb.ctx) return;
    var AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    try { rb.ctx = new AC(); } catch (e) { rb.ctx = null; return; }
    var beep = function () {
      var c = rb.ctx;
      if (!c) return;
      if (c.state === "suspended") c.resume().catch(function () {});
      var t = c.currentTime + 0.05, o = c.createOscillator(), g = c.createGain();
      o.frequency.value = 425;
      g.gain.setValueAtTime(0, t);
      g.gain.linearRampToValueAtTime(0.18, t + 0.04);
      g.gain.setValueAtTime(0.18, t + 0.96);
      g.gain.linearRampToValueAtTime(0, t + 1);
      o.connect(g); g.connect(c.destination);
      o.start(t); o.stop(t + 1.05);
    };
    beep();
    rb.timer = setInterval(beep, 4000);
  }
  setInterval(function () {
    if (ended || ui.timer.hidden) return;
    var s = serverStart() || startedAt;
    if (s) ui.timer.textContent = fmt((Date.now() - s) / 1000);
  }, 1000);

  /* ---------------------------------------------------------- room state */
  function applyRoom(view) {
    room = view;
    if (view.status === "ended") { onEnded(); return; }
    var now = Date.now();
    (view.members || []).forEach(function (m) {
      var u = m.username;
      if (u === ME) return;
      var prev = known[u];
      known[u] = m.state;
      if (m.state === "invited" || m.state === "joined") {
        ensureTile(u);
        // stopped polling (page frozen?) and no working link: drop it, redial when back.
        // A link that still works is kept: the media may be flowing fine.
        if (m.state === "joined" && !m.online && peers[u] && peers[u].net !== "ok") closePeer(u);
        if (m.state === "joined" && m.online && !peers[u] && initiator(u)
            && !(away[u] && now - away[u] < 25000)) { send(u, "restart", "rebuild"); ensurePeer(u, null); }
        paintTile(u);
      } else {
        if (peers[u]) closePeer(u);
        if (tiles[u]) {
          dropTile(u);
          if (prev === "joined" && m.state === "left") toast(m.name + " " + tt("calls.left", "left the call"));
          else if (prev === "invited" && m.state === "declined") toast(m.name + " " + tt("calls.declined", "declined"));
          else if (prev === "invited" && m.state === "missed") toast(m.name + " " + tt("calls.no_answer", "did not answer"));
        }
      }
    });
    paintStatus();
    paintControls();
  }

  async function loop() {
    var fails = 0;
    while (joined && !ended) {
      var j = await req("GET", BASE + "/poll?after=" + lastId);
      if (ended) return;
      if (j.ok) {
        fails = 0;
        if (typeof j.last_id === "number" && j.last_id > lastId) lastId = j.last_id;
        applyRoom(j);
        var sigs = j.signals || [];
        for (var i = 0; i < sigs.length && !ended; i++) await onSignal(sigs[i]);
      } else if (j._status === 404) {
        onEnded(); return;
      } else if (++fails >= 3) {
        setText(ui.status, "calls.status.offline", "No connection… trying again");
        ui.status.hidden = false; ui.timer.hidden = true;
      }
      // while someone is still connecting every signalling round trip counts: ask often
      var setup = (room.members || []).some(function (m) {
        return m.username !== ME && m.state === "joined" && !(peers[m.username] && peers[m.username].net === "ok");
      });
      var more = j.ok && (j.signals || []).length;
      await sleep(document.visibilityState === "hidden" ? 3000 : (more ? 100 : (setup ? 300 : 1000)));
    }
  }

  /* ---------------------------------------------------------- wake lock */
  async function keepAwake() {
    if (!("wakeLock" in navigator) || ended || document.visibilityState !== "visible") return;
    try { wake = await navigator.wakeLock.request("screen"); } catch (e) { wake = null; }
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && joined && !ended && !wake) keepAwake();
    if (wake && document.visibilityState === "hidden") wake = null;   // the browser drops it; ask again on return
  });

  /* ---------------------------------------------------------- overlays */
  function over(icon, tKey, tFb, pKey, pFb, actions) {
    ui.over.hidden = false;
    setIcon(ui.over.querySelector(".cr-over-ico"), icon);
    setText($("crOverT"), tKey, tFb);
    var p = $("crOverP");
    if (pKey) setText(p, pKey, pFb); else if (pFb) { p.removeAttribute("data-i18n"); p.textContent = pFb; } else p.textContent = "";
    var box = $("crOverActs");
    box.textContent = "";
    (actions || []).forEach(function (a) { box.appendChild(a); });
    var f = box.querySelector("button, a");
    if (f) f.focus();
  }
  function backLink() {
    var a = el("a", "btn btn-ghost cr-ghost");
    a.href = "/calls";
    a.appendChild(el("span", "", tt("calls.back", "Back to calls")));
    a.firstChild.setAttribute("data-i18n", "calls.back");
    return a;
  }
  function againBtn() {
    var ppl = (room.members || []).filter(function (m) { return m.username !== ME; })
      .map(function (m) { return { username: m.username, name: m.name }; }).slice(0, MAX - 1);
    if (!ppl.length) return null;
    var b = el("button", "btn btn-primary cr-again");
    b.type = "button";
    b.setAttribute("data-call-now", "");
    b.setAttribute("data-call-mode", MODE);
    b.setAttribute("data-call-people", JSON.stringify(ppl));
    var c = room.context || {};
    if (c.kind) b.setAttribute("data-call-ctx", JSON.stringify(c));
    var ic = C.icon ? C.icon(MODE === "audio" ? "phone" : "video") : null;
    if (ic) b.appendChild(ic);
    var s = el("span", "", tt("calls.again", "Call again")); s.setAttribute("data-i18n", "calls.again");
    b.appendChild(s);
    return b;
  }

  function stopAll() {
    Object.keys(peers).forEach(closePeer);
    [local.audio, local.video, local.screen].forEach(function (t) { if (t) { t.onended = null; t.stop(); } });
    local.audio = local.video = local.screen = null;
    ui.selfVideo.srcObject = null;
    ringback(false);
    if (an.ctx) { clearInterval(an.timer); try { an.ctx.close(); } catch (e) { /* closed */ } an.ctx = null; }
    if (wake) { try { wake.release(); } catch (e) { /* released */ } wake = null; }
  }

  function onEnded(byMe) {
    if (ended) return;
    ended = true;
    var dur = (serverStart() || startedAt) ? fmt((Date.now() - (serverStart() || startedAt)) / 1000) : "";
    stopAll();
    Object.keys(tiles).forEach(dropTile);
    ui.bar.hidden = true; ui.self.hidden = true; ui.alone.hidden = true; ui.timer.hidden = true;
    ui.back.hidden = false;
    setText(ui.status, "calls.status.ended", "Call ended"); ui.status.hidden = false;
    document.documentElement.classList.remove("in-call");
    var acts = [againBtn(), backLink()].filter(Boolean);
    if (byMe) over("phone-off", "calls.you_left", "You left the call", null, dur, acts);
    else over("phone-off", "calls.ended", "Call ended", null, dur, acts);
  }

  function hangUp() {
    if (ended) return;
    Object.keys(peers).forEach(function (u) { send(u, "bye", "left"); });
    var done = chain.then(function () { return req("POST", BASE + "/leave", {}); });
    joined = false;
    onEnded(true);
    return done;
  }

  // The page is going away (closed, reloaded, the app sent to the back on some
  // phones): tell the others so they show "reconnecting" at once. No /leave here —
  // a reload must be able to rejoin; the server's 20 s online window ends it otherwise.
  window.addEventListener("pagehide", function () {
    if (!joined || ended) return;
    Object.keys(peers).forEach(function (u) { send(u, "bye", "away", true); });
  });

  /* ---------------------------------------------------------- controls */
  ui.mic.addEventListener("click", function () {
    if (!local.audio) return;
    local.audio.enabled = !local.audio.enabled;
    ctlAll(); paintControls();
  });
  if (ui.cam) ui.cam.addEventListener("click", function () { if (local.video) camOff(); else camOn(); });
  if (ui.flip) ui.flip.addEventListener("click", flip);
  if (ui.share) ui.share.addEventListener("click", function () { if (local.screen) shareOff(); else shareOn(); });
  ui.hang.addEventListener("click", hangUp);
  ui.add.addEventListener("click", function () {
    if (!C.pick) return;
    var live = (room.members || []).filter(function (m) { return m.state === "invited" || m.state === "joined"; });
    C.pick({
      room: MAX - live.length,
      exclude: live.map(function (m) { return m.username; }),
      invite: function (list) {
        return req("POST", BASE + "/invite", { to: list.map(function (p) { return p.username; }) }).then(function (j) {
          if (!j.ok) { toast(C.errText ? C.errText(j.error) : "Error", "error"); return false; }
          if (j.invited && j.invited.length) toast(tt("calls.ringing_now", "Ringing:") + " " + list.filter(function (p) {
            return j.invited.indexOf(p.username) >= 0; }).map(function (p) { return p.name; }).join(", "));
          return true;
        });
      },
    });
  });

  // keyboard: M mutes, V toggles the camera (not while typing in the picker)
  document.addEventListener("keydown", function (e) {
    if (ended || e.ctrlKey || e.metaKey || e.altKey || (e.target && /INPUT|TEXTAREA|SELECT/.test(e.target.tagName))) return;
    if (document.querySelector("dialog[open]")) return;
    if (e.key === "m" || e.key === "M") ui.mic.click();
    else if ((e.key === "v" || e.key === "V") && ui.cam && !ui.cam.disabled) ui.cam.click();
  });

  /* ---------------------------------------------------------- self view drag */
  (function () {
    var s = ui.self, drag = null;
    s.addEventListener("pointerdown", function (e) {
      drag = { x: e.clientX, y: e.clientY, moved: false };
      try { s.setPointerCapture(e.pointerId); } catch (x) { /* old browser */ }
    });
    s.addEventListener("pointermove", function (e) {
      if (!drag) return;
      var dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 6) return;
      drag.moved = true;
      s.classList.add("dragging");
      s.style.transform = "translate(" + dx + "px," + dy + "px)";
    });
    function end(e) {
      if (!drag) return;
      if (drag.moved) {
        var r = s.getBoundingClientRect(), st = $("crStage").getBoundingClientRect();
        var cx = r.left + r.width / 2, cy = r.top + r.height / 2;
        s.setAttribute("data-corner", (cy < st.top + st.height / 2 ? "t" : "b") + (cx < st.left + st.width / 2 ? "l" : "r"));
      }
      s.style.transform = "";
      s.classList.remove("dragging");
      drag = null;
    }
    s.addEventListener("pointerup", end);
    s.addEventListener("pointercancel", end);
  })();

  /* ---------------------------------------------------------- start */
  async function boot() {
    if (room.status === "ended") { onEnded(); return; }
    var hasRTC = !!(window.RTCPeerConnection && navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
    if (!hasRTC) {
      ui.bar.hidden = true; ui.self.hidden = true; ui.back.hidden = false;
      document.documentElement.classList.remove("in-call");
      if (!window.isSecureContext) over("alert", "calls.insecure_t", "Calls need a secure link",
        "calls.insecure", "This page was opened over a plain http:// address. Open the platform with its https:// address to make calls.", [backLink()]);
      else over("alert", "calls.unsupported_t", "This browser cannot make calls",
        "calls.unsupported", "Open the platform in an up-to-date Chrome, Edge or Safari to make calls.", [backLink()]);
      ended = true;
      return;
    }
    var mine = root.dataset.myState;
    if (mine !== "invited" && mine !== "joined") {
      // I left / declined / missed it earlier: ask before going back in
      await new Promise(function (resolve) {
        var b = el("button", "btn btn-primary");
        b.type = "button";
        var ic = C.icon ? C.icon(MODE === "audio" ? "phone" : "video") : null; if (ic) b.appendChild(ic);
        var sp = el("span", "", tt("calls.rejoin", "Join the call")); sp.setAttribute("data-i18n", "calls.rejoin"); b.appendChild(sp);
        b.addEventListener("click", function () { ui.over.hidden = true; resolve(); });
        over(MODE === "audio" ? "phone" : "video", "calls.not_in_t", "You are not in this call", "calls.not_in",
             "The call is still going. Join it again?", [b, backLink()]);
      });
    }
    paintStatus();
    var ice = await req("GET", "/calls/ice");
    if (ice.ok && Array.isArray(ice.iceServers) && ice.iceServers.length) iceServers = ice.iceServers;
    var wantVideo = MODE === "video" && !/[?&]a=audio\b/.test(location.search);
    await getMedia(wantVideo);
    if (local.audio) selfAn = analyser(local.stream);
    var j = await req("POST", BASE + "/join", {});
    if (!j.ok) {
      stopAll();
      if (j.error === "ended" || j._status === 404) onEnded();
      else { ended = true; over("alert", "calls.join_failed", "Could not join the call", null, C.errText ? C.errText(j.error) : "", [backLink()]); }
      return;
    }
    joined = true;
    if (C.closeRing) C.closeRing(CODE);
    if (/[?&]a=/.test(location.search) && history.replaceState) history.replaceState(null, "", location.pathname);
    room = j.room || room;
    // a fresh page: tell everyone already in the call to drop any old link to me
    (room.members || []).forEach(function (m) {
      if (m.username !== ME && m.state === "joined") send(m.username, "restart", "hello");
    });
    keepAwake();
    checkCameras();
    applyRoom(room);
    layout();
    loop();
  }
  boot();
})();
