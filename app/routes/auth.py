"""
TC Platform — authentication routes (login / logout).

Includes an in-memory rate limiter / lockout to slow brute-force attempts.
"""
import time

from flask import (Blueprint, render_template, request, redirect, url_for,
                   session, flash, g)
from werkzeug.security import check_password_hash

from app.db import get_db, log_audit
from app.auth import current_user
from app.accounts import services as svc
from app.hrm.time.options import client_ip

bp = Blueprint("auth", __name__)

# --- Login throttling (in-memory; resets on restart) ---
MAX_FAILS = 4            # failures allowed within the window (owner, 2026-11-30)
WINDOW_SECONDS = 15 * 60  # rolling window
LOCKOUT_SECONDS = 10 * 60  # cooldown once tripped
_fails = {}             # key -> [timestamps]


def _key():
    uname = (request.form.get("username") or "").strip().lower()
    return f"{uname}|{request.remote_addr or '?'}"


def _is_locked(key):
    now = time.time()
    hits = [t for t in _fails.get(key, []) if now - t < WINDOW_SECONDS]
    if len(hits) >= MAX_FAILS:
        # locked until the oldest relevant hit ages past the lockout window
        if now - hits[-1] < LOCKOUT_SECONDS:
            return True
    return False


def _record_fail(key):
    now = time.time()
    for k, hits in list(_fails.items()):        # names never tried again would stay for ever
        if now - hits[-1] >= WINDOW_SECONDS:
            _fails.pop(k, None)
    _fails[key] = [t for t in _fails.get(key, []) if now - t < WINDOW_SECONDS] + [now]


def _clear(key):
    _fails.pop(key, None)


def safe_next(nxt):
    r"""Only allow internal redirects. "//evil.com" and "/\evil.com" both start
    with "/" and both leave the site, so a prefix test alone is not enough — the
    second character decides it. Control characters too: browsers drop
    tab/newline, so "/<TAB>/evil.com" is "//evil.com"."""
    if (not nxt or not nxt.startswith("/") or nxt[:2] in ("//", "/\\")
            or any(ord(c) < 32 for c in nxt)):
        return url_for("main.dashboard")
    return nxt


def start_session(row, remember=False, method="password"):
    """Sign `row` in (password and passkey logins). remember -> REMEMBER_DAYS
    instead of the SESSION_MINUTES idle timeout (see app/__init__.py)."""
    session.clear()
    session.permanent = True
    session["uid"] = row["id"]
    try:
        ep = row["session_epoch"]
    except Exception:  # noqa: BLE001
        ep = 0
    session["ep"] = ep if ep is not None else 0
    session["auth_at"] = int(time.time())     # fresh sign-in: passkey enrolment needs one
    if remember:
        session["rm"] = 1
    g.pop("user", None)
    svc.on_login_success(row["id"])
    log_audit(row["username"], "login",
              "Successful login" + ("" if method == "password" else " (%s)" % method)
              + (" (keep signed in)" if remember and method == "password" else ""),
              client_ip(request))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        nxt = request.form.get("next") or url_for("main.dashboard")
        # no such account, and it must not reach _fails or the database (PostgreSQL refuses a NUL)
        if len(username) > svc.MAX_IDENT or "\0" in username:
            log_audit("(refused name)", "login_failed", "Invalid credentials", client_ip(request))
            flash("invalid_credentials", "error")
            return render_template("login.html", next=request.values.get("next", ""),
                                   remember=request.form.get("remember"))

        key = _key()
        if _is_locked(key):
            log_audit(username or "(blank)", "login_locked",
                      "Too many failed attempts", client_ip(request))
            flash("too_many_attempts", "error")
            return render_template("login.html", next=request.values.get("next", ""),
                                   remember=request.form.get("remember"))

        # Accept email OR username OR employee id (existing username logins unchanged).
        row = svc.find_login_user(username)

        # A locked account answers the same whatever the password, so a guess made
        # while it is locked tells nothing (the lock is in the DB: survives restarts).
        if row and svc.is_login_locked(row):
            log_audit(username, "login_locked", "Account locked after failed attempts",
                      client_ip(request))
            flash("acc.login.locked_tries", "error")
            return render_template("login.html", next=request.values.get("next", ""),
                                   remember=request.form.get("remember"))

        if row and check_password_hash(row["password_hash"], password):
            # Correct password — but the account may not be allowed a session yet
            # (unverified / pending approval / suspended / locked). Guide, don't grant.
            reason = svc.login_block_reason(row)
            if reason:
                log_audit(username, "login_blocked", reason, client_ip(request))
                try:
                    svc.audit("login_blocked", target_id=row["id"], target_ref=username, result=reason)
                except Exception:  # noqa: BLE001
                    pass
                flash(reason, "error")
                return render_template("login.html", next=request.values.get("next", ""),
                                       blocked=reason, ident=username,
                                       remember=request.form.get("remember"))
            _clear(key)
            start_session(row, remember=request.form.get("remember") == "1")
            return redirect(safe_next(nxt))

        _record_fail(key)
        log_audit(username or "(blank)", "login_failed", "Invalid credentials",
                  client_ip(request))
        if row and svc.record_login_failure(row["id"]):
            log_audit(username, "login_locked",
                      "Locked for %d minutes after %d wrong passwords"
                      % (svc.LOCK_MINUTES, svc.LOCK_AFTER), client_ip(request))
            flash("acc.login.locked_tries", "error")
        else:
            flash("invalid_credentials", "error")

    return render_template("login.html", next=request.values.get("next", ""),
                           remember=request.form.get("remember"))


@bp.route("/logout")
def logout():
    user = current_user()
    if user:
        log_audit(user["username"], "logout", "User logged out", client_ip(request))
        if session.get("push_sid"):
            try:   # this device stops getting the signed-out user's notifications
                from app.services import push
                push.forget_device(session["push_sid"], user["username"])
            except Exception:  # noqa: BLE001 — never block a sign-out
                pass
    session.clear()
    g.pop("user", None)
    return redirect(url_for("auth.login"))
