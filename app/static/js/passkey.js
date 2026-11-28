/* Fingerprint / face sign-in (WebAuthn platform passkeys) — login page button
   and the profile "Fingerprint sign-in" panel. No library; the server
   (app/routes/passkey.py) verifies everything. */
(function () {
  "use strict";
  var FLAG = "tc_pk";          // this device has enrolled a passkey -> button is prominent
  var meta = document.querySelector('meta[name="csrf-token"]');
  var CSRF = meta ? meta.content : "";
  var T = function (k, fb) { var v = window.tcT ? window.tcT(k) : k; return v === k ? fb : v; };
  var FALLBACK = {
    cancelled: "Cancelled. Try again, or sign in with your password.",
    not_supported: "Fingerprint sign-in is not available on this device or browser.",
    not_recognised: "This fingerprint sign-in was not recognised. Sign in with your password, then enable it again.",
    blocked: "This account cannot sign in right now. Contact your administrator.",
    too_many_attempts: "Too many attempts. Please wait a few minutes.",
    expired: "That took too long. Please try again.",
    already: "This device already has fingerprint sign-in.",
    failed: "Something went wrong. Please try again."
  };

  function b64u(buf) {
    var s = "", b = new Uint8Array(buf);
    for (var i = 0; i < b.length; i++) s += String.fromCharCode(b[i]);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function unb64u(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    return Uint8Array.from(atob(s + "===".slice((s.length + 3) % 4)), function (c) { return c.charCodeAt(0); });
  }
  function post(url, body) {
    return fetch(url, { method: "POST", credentials: "same-origin",
      headers: { "X-CSRF-Token": CSRF, "Content-Type": "application/json" }, body: JSON.stringify(body || {}) })
      .then(function (r) { return r.json().catch(function () { return {}; }); });
  }
  function capable() {
    if (!window.PublicKeyCredential || !window.isSecureContext ||
        !PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable) return Promise.resolve(false);
    return PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable().catch(function () { return false; });
  }
  function code(e) {   // a browser exception or a server {error} -> pk.err.<code>
    if (e && (e.name === "NotAllowedError" || e.name === "AbortError")) return "cancelled";
    if (e && (e.name === "NotSupportedError" || e.name === "SecurityError")) return "not_supported";
    if (e && e.name === "InvalidStateError") return "already";
    var c = e && e.code;
    return FALLBACK[c] ? c : "failed";
  }
  function fail(j) { var e = new Error(j.error || "failed"); e.code = j.error === "invalid" ? "not_recognised" : j.error; throw e; }
  function setFlag(v) { try { v ? localStorage.setItem(FLAG, "1") : localStorage.removeItem(FLAG); } catch (e) {} }
  function hasFlag() { try { return localStorage.getItem(FLAG) === "1"; } catch (e) { return false; } }
  function say(el, k, bad) {
    if (!el) return;
    el.setAttribute("data-i18n", "pk.err." + k);
    el.textContent = k ? T("pk.err." + k, FALLBACK[k] || "") : "";
    el.style.color = bad ? "var(--crit)" : "";
  }

  function enrol() {
    return post("/passkey/register/options").then(function (j) {
      if (!j.ok) fail(j);
      var o = j.publicKey;
      o.challenge = unb64u(o.challenge);
      o.user.id = unb64u(o.user.id);
      o.excludeCredentials = (o.excludeCredentials || []).map(function (c) { return { type: c.type, id: unb64u(c.id) }; });
      return navigator.credentials.create({ publicKey: o });
    }).then(function (cred) {
      var r = cred.response;
      if (!r.getPublicKey || !r.getAuthenticatorData || !r.getPublicKey()) { var e = new Error(); e.code = "not_supported"; throw e; }
      return post("/passkey/register", {
        id: b64u(cred.rawId), clientDataJSON: b64u(r.clientDataJSON),
        authenticatorData: b64u(r.getAuthenticatorData()), publicKey: b64u(r.getPublicKey()),
        publicKeyAlgorithm: r.getPublicKeyAlgorithm()
      });
    }).then(function (j) { if (!j.ok) fail(j); setFlag(true); return j; });
  }

  function signIn(next) {
    return post("/passkey/login/options").then(function (j) {
      if (!j.ok) fail(j);
      var o = j.publicKey;
      o.challenge = unb64u(o.challenge);
      return navigator.credentials.get({ publicKey: o });
    }).then(function (cred) {
      var r = cred.response;
      return post("/passkey/login", {
        id: b64u(cred.rawId), clientDataJSON: b64u(r.clientDataJSON),
        authenticatorData: b64u(r.authenticatorData), signature: b64u(r.signature),
        userHandle: r.userHandle ? b64u(r.userHandle) : "", next: next || ""
      });
    }).then(function (j) { if (!j.ok) fail(j); return j; });
  }

  // ---- login page ----
  var btn = document.getElementById("pkLogin");
  if (btn) {
    var msg = document.getElementById("pkMsg");
    capable().then(function (ok) {
      if (!ok) return;
      btn.style.display = "";
      if (hasFlag()) { btn.classList.remove("btn-ghost"); btn.classList.add("btn-primary"); }
    });
    btn.addEventListener("click", function () {
      btn.disabled = true; say(msg, "");
      signIn(btn.getAttribute("data-next")).then(function (j) { location.href = j.next || "/"; })
        .catch(function (e) {
          var c = code(e);
          if (c === "not_recognised") setFlag(false);
          say(msg, c, c !== "cancelled"); btn.disabled = false;
        });
    });
  }

  // ---- profile panel ----
  var on = document.getElementById("pkEnable");
  if (on) {
    var pmsg = document.getElementById("pkPanelMsg");
    capable().then(function (ok) {
      if (ok) on.style.display = "";
      else document.getElementById("pkUnsupported").style.display = "";
    });
    on.addEventListener("click", function () {
      on.disabled = true; say(pmsg, "");
      enrol().then(function () { location.reload(); })
        .catch(function (e) { say(pmsg, code(e), code(e) !== "cancelled"); on.disabled = false; });
    });
    document.querySelectorAll("[data-pk-remove]").forEach(function (b) {
      b.addEventListener("click", function () {
        if (!confirm(T("pk.remove_confirm", "Remove fingerprint sign-in for this device?"))) return;
        b.disabled = true;
        post("/passkey/" + b.getAttribute("data-pk-remove") + "/delete").then(function (j) {
          if (j.ok) { var row = b.closest("[data-pk-row]"); if (row) row.remove(); }
          if (!document.querySelector("[data-pk-row]")) setFlag(false);
          b.disabled = false;
        }).catch(function () { b.disabled = false; say(pmsg, "failed", true); });
      });
    });
  }
})();
