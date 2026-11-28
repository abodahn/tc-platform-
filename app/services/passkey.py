"""
TC Platform — fingerprint / face sign-in (WebAuthn platform passkeys).

No library: the browser hands us the credential public key as SPKI DER
(AuthenticatorAttestationResponse.getPublicKey()), so no CBOR/COSE parsing is
needed, and `cryptography` checks the ES256 (-7) / RS256 (-257) signatures.
Attestation is "none": we trust the device the user enrols, not its maker.

Challenges live in the (signed) session for 5 minutes and are burnt in
passkey_challenges when used: the old cookie still carries a used challenge, and
synced phone passkeys keep their counter at 0, so the server must remember it.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from flask import request, session

from config import Config
from app.db import get_db, utcnow

CHALLENGE_TTL = 300
ES256, RS256 = -7, -257
FLAG_UP, FLAG_UV, FLAG_AT = 0x01, 0x04, 0x40
MAX_PER_USER = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS passkey_credentials (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    cred_id      TEXT NOT NULL UNIQUE,      -- base64url credential id
    public_key   TEXT NOT NULL,             -- base64 SPKI DER
    alg          INTEGER NOT NULL,
    sign_count   INTEGER DEFAULT 0,
    label        TEXT,
    user_agent   TEXT,
    created_at   TEXT,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_passkey_user ON passkey_credentials(user_id);
CREATE TABLE IF NOT EXISTS passkey_challenges (
    challenge  TEXT PRIMARY KEY,           -- a used challenge; a replay hits the key
    expires_at INTEGER NOT NULL
);
"""


class PasskeyError(Exception):
    """`code` is the client-facing error (an i18n suffix: pk.err.<code>)."""
    def __init__(self, code, detail=""):
        super().__init__(detail or code)
        self.code = code


def ensure_schema(conn):
    """Additive + idempotent (SQLite and PostgreSQL). Called from init_db."""
    conn.executescript(SCHEMA)
    conn.commit()


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text):
    if not isinstance(text, str) or len(text) > 8192:
        raise PasskeyError("invalid")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception:  # noqa: BLE001
        raise PasskeyError("invalid")


# --- relying party ------------------------------------------------------------
def rp_id():
    return (os.getenv("TC_WEBAUTHN_RP_ID", "") or "").strip().lower() or \
        (urlsplit("//" + request.host).hostname or "").lower()


def expected_origin():
    rp = rp_id()
    pub = urlsplit(Config.PUBLIC_URL or "")
    if pub.hostname and pub.hostname.lower() == rp:
        return "%s://%s" % (pub.scheme, pub.netloc)
    host = urlsplit("//" + request.host).hostname or ""
    if host in ("localhost", "127.0.0.1"):      # browsers allow WebAuthn on http://localhost
        return "%s://%s" % (request.scheme, request.host)
    # never request.scheme here: behind Render's proxy it says http
    return "https://" + request.host


# --- challenges ---------------------------------------------------------------
def new_challenge(kind):
    ch = b64u(secrets.token_bytes(32))
    session["pk_" + kind] = {"c": ch, "t": int(time.time())}
    return ch


def take_challenge(kind):
    """The pending challenge for `kind`, removed from the session and burnt
    server side (single use across workers, even from a copied cookie), or None."""
    rec = session.pop("pk_" + kind, None)
    if not isinstance(rec, dict) or time.time() - rec.get("t", 0) > CHALLENGE_TTL:
        return None
    ch = rec.get("c")
    if not isinstance(ch, str) or not ch:
        return None
    now = int(time.time())
    conn = get_db()
    try:
        conn.execute("DELETE FROM passkey_challenges WHERE expires_at<?", (now,))
        conn.execute("INSERT INTO passkey_challenges (challenge, expires_at) VALUES (?,?)",
                     (ch, now + CHALLENGE_TTL))
        conn.commit()
    except Exception:  # noqa: BLE001 — already used (UNIQUE) or unreadable: refuse, never allow
        conn.rollback()
        return None
    finally:
        conn.close()
    return ch


# --- verification ---------------------------------------------------------------
def _client_data(raw, kind, challenge, origin):
    try:
        cd = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise PasskeyError("invalid", "clientDataJSON")
    if not isinstance(cd, dict) or cd.get("type") != kind:
        raise PasskeyError("invalid", "type")
    if not challenge or not hmac.compare_digest(str(cd.get("challenge", "")), challenge):
        raise PasskeyError("expired", "challenge")
    if cd.get("origin") != origin:
        raise PasskeyError("invalid", "origin")
    return cd


def _auth_data(raw, rp):
    if len(raw) < 37:
        raise PasskeyError("invalid", "authData")
    if not hmac.compare_digest(raw[:32], hashlib.sha256(rp.encode()).digest()):
        raise PasskeyError("invalid", "rpIdHash")
    flags = raw[32]
    if not flags & FLAG_UP or not flags & FLAG_UV:
        raise PasskeyError("invalid", "flags")
    return flags, int.from_bytes(raw[33:37], "big")


def _load_key(spki_der, alg):
    try:
        key = serialization.load_der_public_key(spki_der)
    except Exception:  # noqa: BLE001
        raise PasskeyError("not_supported", "public key")
    if alg == ES256 and isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        return key
    if alg == RS256 and isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048:
        return key
    raise PasskeyError("not_supported", "alg")


def _check_signature(key, alg, signed, sig):
    try:
        if alg == ES256:
            key.verify(sig, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(sig, signed, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError):
        raise PasskeyError("not_recognised", "signature")


def verify_registration(body, challenge, rp, origin):
    """-> dict(cred_id, public_key, alg, sign_count) or raises PasskeyError."""
    if not isinstance(body, dict) or not body.get("publicKey"):
        raise PasskeyError("not_supported", "no getPublicKey()")
    cred = unb64u(body.get("id"))
    _client_data(unb64u(body.get("clientDataJSON")), "webauthn.create", challenge, origin)
    ad = unb64u(body.get("authenticatorData"))
    flags, count = _auth_data(ad, rp)
    # the credential id the authenticator attested must be the one we store
    if not flags & FLAG_AT or len(ad) < 55:
        raise PasskeyError("invalid", "attested data")
    n = int.from_bytes(ad[53:55], "big")
    if not cred or ad[55:55 + n] != cred:
        raise PasskeyError("invalid", "credential id")
    try:
        alg = int(body.get("publicKeyAlgorithm"))
    except (TypeError, ValueError):
        raise PasskeyError("not_supported", "alg")
    spki = unb64u(body["publicKey"])
    _load_key(spki, alg)
    return {"cred_id": b64u(cred), "public_key": base64.b64encode(spki).decode("ascii"),
            "alg": alg, "sign_count": count}


def verify_assertion(row, body, challenge, rp, origin):
    """-> the new sign count, or raises PasskeyError."""
    cdj = unb64u(body.get("clientDataJSON"))
    _client_data(cdj, "webauthn.get", challenge, origin)
    ad = unb64u(body.get("authenticatorData"))
    _flags, count = _auth_data(ad, rp)
    key = _load_key(base64.b64decode(row["public_key"]), int(row["alg"]))
    _check_signature(key, int(row["alg"]), ad + hashlib.sha256(cdj).digest(),
                     unb64u(body.get("signature")))
    stored = int(row["sign_count"] or 0)
    if (count or stored) and count <= stored:     # a cloned authenticator (WebAuthn 7.2 step 21)
        raise PasskeyError("not_recognised", "counter regression")
    return count


# --- storage --------------------------------------------------------------------
def device_label(ua):
    ua = ua or ""
    device = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                                  ("Windows", "Windows"), ("Macintosh", "Mac"), ("Linux", "Linux"))
                   if k in ua), "")
    browser = next((n for k, n in (("Edg/", "Edge"), ("SamsungBrowser", "Samsung Internet"),
                                   ("Firefox", "Firefox"), ("Chrome", "Chrome"), ("Safari", "Safari"))
                    if k in ua), "")
    return " · ".join(x for x in (device, browser) if x) or "Device"


def list_for_user(uid):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, cred_id, label, created_at, last_used_at FROM passkey_credentials "
            "WHERE user_id=? ORDER BY id DESC", (uid,)).fetchall()]
    finally:
        conn.close()


def add(uid, cred, user_agent):
    conn = get_db()
    try:
        n = conn.execute("SELECT COUNT(*) AS n FROM passkey_credentials WHERE user_id=?",
                         (uid,)).fetchone()["n"]
        if n >= MAX_PER_USER:
            raise PasskeyError("too_many")
        if conn.execute("SELECT 1 FROM passkey_credentials WHERE cred_id=?", (cred["cred_id"],)).fetchone():
            raise PasskeyError("invalid", "duplicate credential")
        ua = (user_agent or "")[:300]
        conn.execute("INSERT INTO passkey_credentials (user_id, cred_id, public_key, alg, sign_count, "
                     "label, user_agent, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (uid, cred["cred_id"], cred["public_key"], cred["alg"], cred["sign_count"],
                      device_label(ua), ua, utcnow()))
        conn.commit()
    finally:
        conn.close()


def find(cred_id):
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM passkey_credentials WHERE cred_id=?", (cred_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def owner(row):
    """The full users row for a credential (login_block_reason needs every column)."""
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone()
    finally:
        conn.close()


def mark_used(pk_id, count):
    conn = get_db()
    try:
        conn.execute("UPDATE passkey_credentials SET sign_count=?, last_used_at=? WHERE id=?",
                     (count, utcnow(), pk_id))
        conn.commit()
    finally:
        conn.close()


def revoke_all(uid):
    """Remove every passkey of `uid` (password change / reset: recovery must lock a
    stolen or attacker-enrolled device out). Never raises: the reset already happened."""
    conn = get_db()
    try:
        cur = conn.execute("DELETE FROM passkey_credentials WHERE user_id=?", (uid,))
        conn.commit()
        return cur.rowcount or 0
    except Exception:  # noqa: BLE001
        conn.rollback()
        return 0
    finally:
        conn.close()


def delete_own(uid, pk_id):
    conn = get_db()
    try:
        cur = conn.execute("DELETE FROM passkey_credentials WHERE id=? AND user_id=?", (pk_id, uid))
        conn.commit()
        return (cur.rowcount or 0) > 0
    finally:
        conn.close()
