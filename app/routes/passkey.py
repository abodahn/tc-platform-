"""
TC Platform — /passkey: fingerprint / face sign-in (see app/services/passkey.py).

Enrolment and removal need a signed-in user; enrolment also needs a sign-in in
the last REAUTH_SECONDS, so a stolen or borrowed session cannot add its own device.
The two login routes are public.
Every POST goes through the app-wide CSRF check (X-CSRF-Token header, as /push).
A failed passkey login counts toward the same lockout as a wrong password.
"""
import time

from flask import Blueprint, g, jsonify, request, session

from app.auth import login_required, current_user
from app.db import get_db, log_audit
from app.accounts import services as svc
from app.routes import auth as A
from app.services import passkey as pk

bp = Blueprint("passkey", __name__, url_prefix="/passkey")

MAX_BODY = 16384
REAUTH_SECONDS = 600


def _body():
    if request.content_length and request.content_length > MAX_BODY:
        return None
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _err(code, status=400):
    return jsonify(ok=False, error=code), status


@bp.route("/register/options", methods=["POST"])
@login_required
def register_options():
    user = current_user()
    if time.time() - (session.get("auth_at") or 0) > REAUTH_SECONDS:
        return _err("reauth", 403)
    return jsonify(ok=True, publicKey={
        "challenge": pk.new_challenge("reg"),
        "rp": {"name": "TC Platform", "id": pk.rp_id()},
        "user": {"id": pk.b64u(str(user["id"]).encode()), "name": user["username"],
                 "displayName": user.get("full_name") or user["username"]},
        "pubKeyCredParams": [{"type": "public-key", "alg": pk.ES256},
                             {"type": "public-key", "alg": pk.RS256}],
        "authenticatorSelection": {"authenticatorAttachment": "platform", "residentKey": "required",
                                   "requireResidentKey": True, "userVerification": "required"},
        "excludeCredentials": [{"type": "public-key", "id": r["cred_id"]}
                               for r in pk.list_for_user(user["id"])],
        "attestation": "none",
        "timeout": 60000,
    })


@bp.route("/register", methods=["POST"])
@login_required
def register():
    user = current_user()
    challenge = pk.take_challenge("reg")
    body = _body()
    if body is None:
        return _err("invalid")
    try:
        cred = pk.verify_registration(body, challenge, pk.rp_id(), pk.expected_origin())
        pk.add(user["id"], cred, request.headers.get("User-Agent", ""))
    except pk.PasskeyError as exc:
        log_audit(user["username"], "passkey_register_failed", str(exc), request.remote_addr or "")
        return _err(exc.code)
    log_audit(user["username"], "passkey_register", pk.device_label(request.headers.get("User-Agent", "")),
              request.remote_addr or "")
    return jsonify(ok=True)


@bp.route("/<int:pk_id>/delete", methods=["POST"])
@login_required
def delete(pk_id):
    user = current_user()
    removed = pk.delete_own(user["id"], pk_id)
    if removed:
        # end the sessions that device made (passkey sign-ins can last REMEMBER_DAYS);
        # this one stays signed in, as on a password change
        conn = get_db()
        try:
            conn.execute("UPDATE users SET session_epoch=COALESCE(session_epoch,0)+1 WHERE id=?", (user["id"],))
            conn.commit()
            session["ep"] = conn.execute("SELECT session_epoch FROM users WHERE id=?",
                                         (user["id"],)).fetchone()["session_epoch"]
        finally:
            conn.close()
        g.pop("user", None)
        log_audit(user["username"], "passkey_delete", str(pk_id), request.remote_addr or "")
    return jsonify(ok=True, removed=removed)


@bp.route("/login/options", methods=["POST"])
def login_options():
    # discoverable credentials: the phone offers its own passkey, no username asked
    return jsonify(ok=True, publicKey={"challenge": pk.new_challenge("login"), "rpId": pk.rp_id(),
                                       "allowCredentials": [], "userVerification": "required",
                                       "timeout": 60000})


@bp.route("/login", methods=["POST"])
def login():
    ip = request.remote_addr or ""
    challenge = pk.take_challenge("login")     # single use, even when this attempt fails
    body = _body()
    if body is None:
        return _err("invalid")
    cred_id = body.get("id") if isinstance(body.get("id"), str) else ""
    row = pk.find(cred_id) if cred_id else None
    user = pk.owner(row) if row else None
    ident = user["username"] if user else "(passkey)"
    key = "%s|%s" % (ident.lower(), ip)        # the password login's lockout key

    def fail(code, detail, status=400):
        A._record_fail(key)
        log_audit(ident, "login_failed", "Passkey: " + detail, ip)
        return _err(code, status)

    if A._is_locked(key):
        log_audit(ident, "login_locked", "Too many failed attempts (passkey)", ip)
        return _err("too_many_attempts", 429)
    if not row or not user or not user["is_active"]:
        return fail("not_recognised", "unknown credential")
    try:
        if pk.unb64u(body.get("userHandle") or "") != str(user["id"]).encode():
            return fail("not_recognised", "userHandle mismatch")
        count = pk.verify_assertion(row, body, challenge, pk.rp_id(), pk.expected_origin())
    except pk.PasskeyError as exc:
        return fail(exc.code, str(exc))
    reason = svc.login_block_reason(user)
    if reason:
        log_audit(ident, "login_blocked", reason + " (passkey)", ip)
        try:
            svc.audit("login_blocked", target_id=user["id"], target_ref=ident, result=reason)
        except Exception:  # noqa: BLE001
            pass
        return jsonify(ok=False, error="blocked", reason=reason), 403
    A._clear(key)
    pk.mark_used(row["id"], max(count, int(row["sign_count"] or 0)))   # never lower the stored counter
    A.start_session(user, remember=body.get("remember") is True, method="passkey")
    return jsonify(ok=True, next=A.safe_next(body.get("next") if isinstance(body.get("next"), str) else ""))
