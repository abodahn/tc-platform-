"""Fingerprint sign-in (WebAuthn passkeys) + "Keep me signed in" — throwaway DB.

    python -m app.accounts.tests_passkey

A fake authenticator built with `cryptography` (EC P-256 / ES256 and RSA-2048 /
RS256) drives the whole flow through the real routes: register options ->
clientDataJSON + authenticatorData (rpIdHash, UP|UV, counter) -> register ->
login options -> sign -> login -> session has uid + rm.

Negative: wrong origin / rpId / challenge, a replayed challenge, UV missing, a
bad signature, a counter regression, a userHandle for another account, a
suspended or deactivated user, failures feeding the password lockout, deleting
another user's device, missing CSRF, an unsafe next.
Session: rm -> cookie ~REMEMBER_DAYS; no rm -> ~SESSION_MINUTES and a non-rm
cookie older than that is refused SERVER side; a password change ends the
account's other sessions but keeps this one.
"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="passkey_"))
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ.pop("TC_WEBAUTHN_RP_ID", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import config                                               # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"
config.Config.PUBLIC_URL = ""

from cryptography.hazmat.primitives import hashes, serialization       # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa  # noqa: E402
from werkzeug.security import generate_password_hash        # noqa: E402

from app import create_app                                  # noqa: E402
from app.db import get_db, utcnow                           # noqa: E402
from app.routes import auth as A                            # noqa: E402

app = create_app()
app.testing = True
PASS, FAIL = [], []
H = {"X-CSRF-Token": "tok"}
RP, ORIGIN = "localhost", "http://localhost"


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" | " + str(extra)) if extra else ""))


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class FakeAuthenticator:
    def __init__(self, kind="ec"):
        self.kind = kind
        self.key = (ec.generate_private_key(ec.SECP256R1()) if kind == "ec"
                    else rsa.generate_private_key(public_exponent=65537, key_size=2048))
        self.alg = -7 if kind == "ec" else -257
        self.cred_id = os.urandom(16)
        self.counter = 0

    def spki(self):
        return self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)

    def auth_data(self, rp=RP, flags=0x05, counter=None, attested=False):
        ad = hashlib.sha256(rp.encode()).digest() + bytes([flags | (0x40 if attested else 0)]) \
            + (self.counter if counter is None else counter).to_bytes(4, "big")
        if attested:   # aaguid + credIdLen + credId + (COSE key, unused by the server)
            ad += b"\0" * 16 + len(self.cred_id).to_bytes(2, "big") + self.cred_id + b"\xa0"
        return ad

    def sign(self, data):
        if self.kind == "ec":
            return self.key.sign(data, ec.ECDSA(hashes.SHA256()))
        return self.key.sign(data, padding.PKCS1v15(), hashes.SHA256())


def client(uid=None):
    c = app.test_client()
    arm(c, uid)
    return c


def arm(c, uid=None):
    with c.session_transaction() as s:
        if uid:
            s["uid"], s["ep"], s["auth_at"] = uid, ep_of(uid), int(time.time())
        s["_csrf_token"] = "tok"


def ep_of(uid):
    conn = get_db()
    try:
        return conn.execute("SELECT session_epoch FROM users WHERE id=?", (uid,)).fetchone()["session_epoch"] or 0
    finally:
        conn.close()


def sess(c):
    with c.session_transaction() as s:
        return dict(s)


def cd(kind, challenge, origin=ORIGIN):
    return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()


def register(c, fa, origin=ORIGIN, rp=RP, flags=0x05, challenge=None, drop_pk=False):
    o = c.post("/passkey/register/options", headers=H).get_json()["publicKey"]
    body = {"id": b64u(fa.cred_id), "clientDataJSON": b64u(cd("webauthn.create", challenge or o["challenge"], origin)),
            "authenticatorData": b64u(fa.auth_data(rp, flags, attested=True)),
            "publicKey": "" if drop_pk else b64u(fa.spki()), "publicKeyAlgorithm": fa.alg}
    r = c.post("/passkey/register", json=body, headers=H)
    return r.status_code, r.get_json(), o


def login(c, fa, uid, origin=ORIGIN, rp=RP, flags=0x05, challenge=None, counter=None,
          bad_sig=False, user_handle=None, nxt="/profile", body_only=False, remember=True):
    arm(c)
    o = c.post("/passkey/login/options", headers=H).get_json()["publicKey"]
    if counter is None:
        fa.counter += 1
        counter = fa.counter
    cdj = cd("webauthn.get", challenge or o["challenge"], origin)
    ad = fa.auth_data(rp, flags, counter)
    sig = fa.sign(ad + hashlib.sha256(cdj).digest())
    if bad_sig:
        sig = sig[:-1] + bytes([sig[-1] ^ 1])
    body = {"id": b64u(fa.cred_id), "clientDataJSON": b64u(cdj), "authenticatorData": b64u(ad),
            "signature": b64u(sig), "userHandle": b64u((user_handle or str(uid)).encode()), "next": nxt,
            "remember": remember}
    if body_only:
        return body
    r = c.post("/passkey/login", json=body, headers=H)
    return r.status_code, r.get_json() or {}


def pk_rows(uid):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM passkey_credentials WHERE user_id=?", (uid,))]
    finally:
        conn.close()


def cookie_expiry(resp):
    for h in resp.headers.getlist("Set-Cookie"):
        if h.startswith(app.config.get("SESSION_COOKIE_NAME", "session") + "="):
            for part in h.split(";"):
                if part.strip().lower().startswith("expires="):
                    return parsedate_to_datetime(part.split("=", 1)[1].strip())
    return None


def main():
    conn = get_db()
    for name in ("alice", "bob", "carol", "dave"):
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, created_at) "
                     "VALUES (?,?,?,?,?,?)", (name, generate_password_hash("Old-Passw0rd!x9"), name.title(),
                                              "normal_user", "en", utcnow()))
    conn.commit()
    ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
    conn.close()
    alice, bob, carol, dave = (ids[n] for n in ("alice", "bob", "carol", "dave"))

    print("\n--- 1. enrolment ---------------------------------------------------")
    anon = client()
    from app import db as _dbmod
    ok("Postgres: passkey_challenges never gets RETURNING id (its PK is the challenge)",
       "passkey_challenges" in _dbmod._NO_ID_TABLES)
    ok("register options need a login", anon.post("/passkey/register/options", headers=H).status_code == 302)
    ca = client(alice)
    ok("register options without CSRF -> 400", ca.post("/passkey/register/options").status_code == 400)
    stale = client(alice)
    with stale.session_transaction() as s:
        s["auth_at"] = int(time.time()) - 3600
    r = stale.post("/passkey/register/options", headers=H)
    ok("enrolment needs a recent sign-in (stale session -> 403 reauth)",
       r.status_code == 403 and r.get_json()["error"] == "reauth", r.status_code)
    o = ca.post("/passkey/register/options", headers=H).get_json()["publicKey"]
    ok("options: rp localhost, platform, UV + resident key required",
       o["rp"]["id"] == RP and o["authenticatorSelection"]["authenticatorAttachment"] == "platform"
       and o["authenticatorSelection"]["userVerification"] == "required"
       and o["authenticatorSelection"]["residentKey"] == "required"
       and base64.urlsafe_b64decode(o["user"]["id"] + "==") == str(alice).encode())
    ec_fa = FakeAuthenticator("ec")
    for label, kw in (("wrong origin", {"origin": "https://evil.test"}), ("wrong rpId", {"rp": "evil.test"}),
                      ("wrong challenge", {"challenge": b64u(os.urandom(32))}), ("UV flag missing", {"flags": 0x01}),
                      ("no getPublicKey()", {"drop_pk": True})):
        st, j, _ = register(ca, ec_fa, **kw)
        ok("register rejects " + label, st == 400 and not j["ok"], (st, j))
    ok("nothing stored by the rejected enrolments", pk_rows(alice) == [])
    st, j, _ = register(ca, ec_fa)
    ok("ES256 enrolment accepted", st == 200 and j["ok"], j)
    rows = pk_rows(alice)
    ok("one credential stored with alg -7 and SPKI key",
       len(rows) == 1 and rows[0]["alg"] == -7 and rows[0]["cred_id"] == b64u(ec_fa.cred_id))
    ok("register without CSRF -> 400", ca.post("/passkey/register", json={}).status_code == 400)
    o2 = ca.post("/passkey/register/options", headers=H).get_json()["publicKey"]
    ok("excludeCredentials lists the enrolled device", [c["id"] for c in o2["excludeCredentials"]]
       == [b64u(ec_fa.cred_id)])
    rsa_fa = FakeAuthenticator("rsa")
    cb = client(bob)
    st, j, _ = register(cb, rsa_fa)
    ok("RS256 enrolment accepted (bob)", st == 200 and j["ok"], j)
    r = ca.get("/profile")
    ok("profile lists the device with a Remove button", r.status_code == 200
       and b'data-pk-remove="%d"' % rows[0]["id"] in r.data and b'id="pkEnable"' in r.data)

    print("\n--- 2. sign in ---------------------------------------------------")
    c = client()
    ok("login options without CSRF -> 400", c.post("/passkey/login/options").status_code == 400)
    o = c.post("/passkey/login/options", headers=H).get_json()["publicKey"]
    ok("login options: discoverable (empty allowCredentials), UV required",
       o["allowCredentials"] == [] and o["userVerification"] == "required" and o["rpId"] == RP)
    st, j = login(c, ec_fa, alice)
    s = sess(c)
    ok("ES256 login -> ok, next=/profile", st == 200 and j.get("ok") and j.get("next") == "/profile", (st, j))
    ok("session: uid alice, rm set, ep matches", s.get("uid") == alice and s.get("rm") == 1 and s.get("ep") == ep_of(alice), s)
    ok("sign count + last used recorded", pk_rows(alice)[0]["sign_count"] == ec_fa.counter
       and pk_rows(alice)[0]["last_used_at"])
    ok("the signed-in session opens /profile", c.get("/profile").status_code == 200)
    c2 = client()
    st, j = login(c2, rsa_fa, bob)
    ok("RS256 login -> ok (bob)", st == 200 and j.get("ok") and sess(c2).get("uid") == bob, (st, j))
    c5 = client()
    st, j = login(c5, ec_fa, alice, remember=False)
    ok("fingerprint login with 'Keep me signed in' unticked -> no rm", st == 200 and "rm" not in sess(c5), sess(c5))

    def neg(label, uid=alice, fa=ec_fa, want=400, **kw):
        A._fails.clear()
        cc = client()
        st, j = login(cc, fa, uid, **kw)
        ok(label, st == want and not j.get("ok") and "uid" not in sess(cc), (st, j))

    neg("wrong origin refused", origin="https://evil.test")
    neg("wrong rpId refused", rp="evil.test")
    neg("wrong challenge refused", challenge=b64u(os.urandom(32)))
    neg("UV flag missing refused", flags=0x01)
    neg("bad signature refused", bad_sig=True)
    neg("counter regression refused", counter=1)
    neg("counter reset to 0 after a stored non-zero counter refused", counter=0)
    neg("userHandle of another account refused", user_handle=str(bob))
    A._fails.clear()
    c3 = client()
    body = login(c3, ec_fa, alice, body_only=True)
    st1 = c3.post("/passkey/login", json=body, headers=H).status_code
    arm(c3)
    st2 = c3.post("/passkey/login", json=body, headers=H).status_code
    ok("a replayed assertion (challenge already used) is refused", st1 == 200 and st2 == 400, (st1, st2))
    A._fails.clear()
    victim = client()
    body = login(victim, ec_fa, alice, body_only=True)
    cname = app.config.get("SESSION_COOKIE_NAME", "session")
    copied = victim.get_cookie(cname).value              # the pre-login cookie, with the challenge
    st1 = victim.post("/passkey/login", json=body, headers=H).status_code
    thief = app.test_client()
    thief.set_cookie(cname, copied)
    st2 = thief.post("/passkey/login", json=body, headers=H).status_code
    ok("a copied pre-login cookie + assertion cannot be replayed by another client",
       st1 == 200 and st2 == 400 and "uid" not in sess(thief), (st1, st2))
    c4 = client()
    st, j = login(c4, ec_fa, alice, nxt="//evil.example/x")
    with app.test_request_context():
        dash = A.safe_next("//evil.example/x")
    ok("unsafe next -> the dashboard, same rule as password login",
       st == 200 and j.get("next") == dash and not j["next"].startswith("//"), j)

    print("\n--- 3. blocked accounts + lockout ---------------------------------")
    conn = get_db()
    conn.execute("UPDATE users SET account_status='suspended', session_epoch=COALESCE(session_epoch,0)+1 WHERE id=?",
                 (bob,))
    conn.commit()
    conn.close()
    ok("bob's live session ended by the suspension", c2.get("/profile").status_code == 302)
    neg("suspended user refused (403 blocked)", uid=bob, fa=rsa_fa, want=403)
    conn = get_db()
    conn.execute("UPDATE users SET account_status='active', is_active=0 WHERE id=?", (bob,))
    conn.commit()
    conn.close()
    neg("deactivated user refused", uid=bob, fa=rsa_fa)
    A._fails.clear()
    for _ in range(A.MAX_FAILS):
        login(client(), ec_fa, alice, bad_sig=True)
    st, j = login(client(), ec_fa, alice)
    ok("MAX_FAILS failed passkey attempts lock the account like wrong passwords (429)",
       st == 429 and j.get("error") == "too_many_attempts", (st, j))
    r = client().post("/login", data={"username": "alice", "password": "Old-Passw0rd!x9", "_csrf": "tok"})
    ok("...and the password login shares that lockout", r.status_code == 200 and b"name=\"password\"" in r.data)
    A._fails.clear()
    conn = get_db()
    nfail = conn.execute("SELECT COUNT(*) n FROM audit_logs WHERE action='login_failed' AND detail LIKE 'Passkey:%'"
                         ).fetchone()["n"]
    conn.close()
    ok("passkey failures are audited", nfail >= A.MAX_FAILS, nfail)

    print("\n--- 4. removing a device ------------------------------------------")
    pid = pk_rows(alice)[0]["id"]
    cd_ = client(dave)
    r = cd_.post("/passkey/%d/delete" % pid, headers=H)
    ok("another user cannot remove alice's device", r.get_json()["removed"] is False and len(pk_rows(alice)) == 1)
    ok("delete without CSRF -> 400", ca.post("/passkey/%d/delete" % pid).status_code == 400)
    arm(ca, alice)
    ok("alice's passkey session is signed in before the removal", c.get("/profile").status_code == 200)
    r = ca.post("/passkey/%d/delete" % pid, headers=H)
    ok("alice removes her own device", r.get_json()["removed"] is True and pk_rows(alice) == [])
    ok("removing the device ends the session it made", c.get("/profile").status_code == 302)
    ok("...but the session that removed it stays signed in", ca.get("/profile").status_code == 200)
    neg("a removed device can no longer sign in")

    print("\n--- 5. keep me signed in / idle timeout ---------------------------")
    days, mins = config.Config.REMEMBER_DAYS, config.Config.SESSION_MINUTES
    now = datetime.now(timezone.utc)
    r = client().post("/login", data={"username": "carol", "password": "Old-Passw0rd!x9", "_csrf": "tok",
                                      "remember": "1"})
    exp = cookie_expiry(r)
    ok("remember: cookie lives ~%d days" % days, r.status_code == 302 and exp
       and abs((exp - now).total_seconds() - days * 86400) < 120, exp)
    cp = client()
    r = cp.post("/login", data={"username": "carol", "password": "Old-Passw0rd!x9", "_csrf": "tok"})
    exp = cookie_expiry(r)
    ok("no remember: cookie lives ~%d minutes (as before)" % mins, r.status_code == 302 and exp
       and abs((exp - now).total_seconds() - mins * 60) < 120, exp)
    ok("no remember: session has no rm", "rm" not in sess(cp) and sess(cp).get("uid") == carol)
    r = client().post("/login", data={"username": "carol", "password": "wrong", "_csrf": "tok", "remember": "1"})
    ok("a wrong password keeps the 'Keep me signed in' tick", r.status_code == 200
       and b'id="rememberMe" checked' in r.data)
    A._fails.clear()

    import itsdangerous.timed as _timed
    ser = app.session_interface.get_signing_serializer(app)

    def old_cookie(data, age):
        real = _timed.TimestampSigner.get_timestamp
        _timed.TimestampSigner.get_timestamp = lambda self: int(time.time() - age)
        try:
            return ser.dumps(data)
        finally:
            _timed.TimestampSigner.get_timestamp = real

    def opens(data, age):
        cc = app.test_client()
        cc.set_cookie(app.config.get("SESSION_COOKIE_NAME", "session"), old_cookie(data, age))
        return cc.get("/profile").status_code == 200

    base = {"uid": carol, "ep": ep_of(carol)}
    ok("a fresh non-rm cookie opens the profile", opens(base, 60))
    ok("a non-rm cookie idle > %d min is refused server side" % mins, not opens(base, (mins + 1) * 60))
    ok("an rm cookie idle > %d min still works" % mins, opens(dict(base, rm=1), (mins + 1) * 60))
    ok("an rm cookie older than %d days is refused" % days, not opens(dict(base, rm=1), (days + 1) * 86400))

    print("\n--- 6. password change ends the other sessions --------------------")
    c_other = client(carol)
    c_me = client(carol)
    st, j, _ = register(c_me, FakeAuthenticator("ec"))
    ok("carol enrols a device before changing her password", st == 200 and len(pk_rows(carol)) == 1, j)
    ep0 = ep_of(carol)
    r = c_me.post("/profile/password", data={"_csrf": "tok", "current_password": "Old-Passw0rd!x9",
                                             "new_password": "N3w-Passw0rd!2026x", "confirm_password": "N3w-Passw0rd!2026x"})
    ok("password changed", r.status_code == 302 and ep_of(carol) == ep0 + 1, (r.status_code, ep_of(carol)))
    ok("this session stays signed in", c_me.get("/profile").status_code == 200)
    ok("the other session is signed out", c_other.get("/profile").status_code == 302)
    ok("a new password removes the account's fingerprint sign-ins", pk_rows(carol) == [])

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    for f in FAIL:
        print("  FAILED:", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
