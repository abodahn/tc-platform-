/* Web Push on every signed-in page (owner 2026-12-04: notifications on for everyone,
   app open or closed). Before this only the Profile "Enable" button subscribed a
   device, so almost nobody got a push and alerts showed only while a tab was open.

   - permission granted: this device is subscribed and bound to whoever is signed in
     (re-posted at most once a day; at once after a new sign-in or a VAPID key change)
   - not asked yet: a bar asks; the tap requests permission AND subscribes in the
     same gesture (browsers refuse a prompt that no tap started)
   - blocked, or iPhone outside the Home-Screen app: the bar says how to fix it
   window.tcPush = {enable, sync, state} is shared with the bell and /profile. */
(function () {
  "use strict";
  var me = document.currentScript;
  var UID = (me && me.getAttribute("data-u")) || "0";
  // 0 = this sign-in has not registered the device yet (new session, or the device was
  // unbound by a sign-out): re-post once even inside the daily window
  var BOUND = (me && me.getAttribute("data-bound")) === "1";
  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var DAY = 864e5;
  var supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  var ua = navigator.userAgent || "";
  var ios = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  var standalone = (window.matchMedia && matchMedia("(display-mode: standalone)").matches) || navigator.standalone === true;

  function lsGet(k) { try { return localStorage.getItem(k); } catch (_) { return null; } }
  function lsSet(k, v) { try { localStorage.setItem(k, String(v)); } catch (_) { /* private mode */ } }
  function keyBytes(b64) {
    var s = (b64 + "===".slice((b64.length + 3) % 4)).replace(/-/g, "+").replace(/_/g, "/");
    return Uint8Array.from(atob(s), function (c) { return c.charCodeAt(0); });
  }
  function reg() { return navigator.serviceWorker.register("/sw.js").then(function () { return navigator.serviceWorker.ready; }); }

  /* 'on' | 'ask' | 'blocked' | 'ios' | 'unsupported' — without prompting */
  function state() {
    if (!supported) return Promise.resolve(ios && !standalone ? "ios" : "unsupported");
    if (Notification.permission === "denied") return Promise.resolve("blocked");
    if (Notification.permission !== "granted") return Promise.resolve("ask");
    return sync(false);
  }

  /* permission is granted: make sure the server holds this device for this user */
  function sync(force) {
    var SK = "tcPushSync:" + UID;
    return reg().then(function (r) {
      return r.pushManager.getSubscription().then(function (sub) {
        if (sub && !force && BOUND && Date.now() - (+lsGet(SK) || 0) < DAY && lsGet(SK + ":ep") === sub.endpoint) return "on";
        return fetch("/push/key", { credentials: "same-origin" }).then(function (x) {
          if (!x.ok) throw new Error("key");
          return x.json();
        }).then(function (k) {
          var want = keyBytes(k.key);
          var have = sub ? new Uint8Array(sub.options.applicationServerKey || []).join() : "";
          // the server's VAPID key changed (e.g. set in env): the old subscription can never deliver
          var stale = sub && have && have !== want.join() ? sub.unsubscribe() : Promise.resolve(false);
          return stale.then(function (dropped) {
            return sub && !dropped ? sub : r.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: want });
          });
        }).then(function (s) {
          return fetch("/push/subscribe", {
            method: "POST", credentials: "same-origin",
            headers: { "X-CSRF-Token": CSRF, "Content-Type": "application/json" },
            body: JSON.stringify(s.toJSON())
          }).then(function (x) { return x.json().catch(function () { return {}; }); }).then(function (j) {
            if (!j.ok) throw new Error("subscribe");
            lsSet(SK, Date.now()); lsSet(SK + ":ep", s.endpoint);
            BOUND = true;
            return "on";
          });
        });
      });
    });
  }

  /* call straight from a tap: the permission prompt needs the user's gesture */
  function enable() {
    if (!supported) return Promise.resolve(ios && !standalone ? "ios" : "unsupported");
    var asked;
    try { asked = Notification.requestPermission(); } catch (_) { asked = null; }
    return Promise.resolve(asked).then(function (p) {
      p = p || Notification.permission;
      if (p === "granted") return sync(true);
      return p === "denied" ? "blocked" : "ask";
    }).then(function (s) { paint(s); return s; }, function (e) { paint("failed"); throw e; });
  }

  // ---- the bar --------------------------------------------------------------
  var TEXT = {
    ask: ["push.bar.ask", "Turn on notifications so approvals, messages and alerts reach you even when the app is closed."],
    blocked: ["push.bar.blocked", "Notifications are blocked on this device. Allow them for this site in the browser settings, then reload."],
    ios: ["push.bar.ios", "On iPhone: tap Share, choose \"Add to Home Screen\", then open the app from the Home Screen to get notifications."],
    failed: ["push.failed", "Could not change notifications on this device. Please retry."]
  };
  var bar = null;
  function snoozed() { return Date.now() - (+lsGet("tcPushLater:" + UID) || 0) < DAY; }
  function paint(s) {
    if (bar) { bar.remove(); bar = null; }
    var main = document.querySelector("main.content");
    if (!TEXT[s] || snoozed() || !main || document.getElementById("push")) return;   // /profile has its own panel
    bar = document.createElement("div");
    bar.className = "push-bar";
    bar.setAttribute("role", "status");
    bar.innerHTML = '<svg class="ico" aria-hidden="true"><use href="#i-bell"></use></svg><p></p><div class="push-bar-act"></div>';
    var p = bar.querySelector("p");
    p.setAttribute("data-i18n", TEXT[s][0]); p.textContent = TEXT[s][1];
    var act = bar.querySelector(".push-bar-act");
    if (s === "ask" || s === "failed") {
      var on = document.createElement("button");
      on.type = "button"; on.className = "btn btn-primary btn-sm";
      on.innerHTML = '<span data-i18n="push.bar.turn_on">Turn on</span>';
      on.addEventListener("click", function () {
        on.disabled = true;
        enable().catch(function () { on.disabled = false; });
      });
      act.appendChild(on);
    }
    var later = document.createElement("button");
    later.type = "button"; later.className = "btn btn-ghost btn-sm";
    later.innerHTML = '<span data-i18n="push.bar.later">Later</span>';
    later.addEventListener("click", function () { lsSet("tcPushLater:" + UID, Date.now()); paint(""); });
    act.appendChild(later);
    main.insertBefore(bar, main.firstChild);
    if (window.tcApplyI18n) window.tcApplyI18n();
  }

  window.tcPush = { enable: enable, sync: sync, state: state };
  state().then(paint, function () { /* offline / server busy: try again on the next page */ });
})();
