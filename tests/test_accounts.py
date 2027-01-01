"""
Authentication & Account Management — integration tests.

Self-contained: builds the app on a throwaway SQLite DB, stubs SMTP (captures the
verification / reset URLs instead of sending), and exercises the full lifecycle,
security controls and a regression that existing username logins keep working.

Run:  pytest tests/test_accounts.py -q
(No real emails are sent; no network; the platform DB is never touched.)
"""
import os
import re
import tempfile
from pathlib import Path

import pytest

from config import Config

# The super-admin password is whatever config resolved at import time (env var
# TC_ADMIN_PASSWORD if set, else the packaged default). Do NOT try to force it
# from here with os.environ: config.Config reads the environment at CLASS-BODY
# time and conftest.py has already imported it, so a setdefault here is a no-op
# and every admin login silently comes back 200 (re-rendered /login) instead of
# 302. Read the real value instead of guessing one.
ADMIN_PW = Config.ADMIN_PASSWORD

CAP = {}


@pytest.fixture(scope="module")
def app():
    # per-run dir: a fixed filename in %TEMP% collides with a concurrent run.
    # Must be a Path, not a str: /health does Config.DB_PATH.exists(), so a str
    # here 500s that page for every suite that runs after this module.
    tmp = Path(tempfile.mkdtemp(prefix="acc_pytest_")) / "platform.db"
    import config as cfg
    cfg.Config.DB_PATH = tmp
    from app import create_app
    application = create_app()
    import app.accounts.emails as E
    _v, _r = E.verify_email, E.reset_request
    E.verify_email = lambda u, url, lang="en": (CAP.__setitem__("v", url), _v(u, url, lang))[1]
    E.reset_request = lambda u, url, ttl, lang="en": (CAP.__setitem__("r", url), _r(u, url, ttl, lang))[1]
    E.send = lambda to, built: True
    return application


def _tok(c, path="/login"):
    m = re.search(r'name="csrf-token" content="([^"]+)"', c.get(path).get_data(as_text=True))
    return m.group(1) if m else ""


def _login(c, u, p):
    return c.post("/login", data={"username": u, "password": p, "_csrf": _tok(c), "next": "/"})


def _signup(c, **over):
    f = {"first_name": "Test", "last_name": "User", "email": "t.user@tcgarments.com",
         "employee_id": "E-1001", "mobile": "+201110002200", "company": "T&C Garments S.A.E.",
         "department": "Finance", "job_title": "Analyst", "password": "Str0ng!Passw0rd#7",
         "confirm_password": "Str0ng!Passw0rd#7", "accept_terms": "1", "accept_privacy": "1",
         "preferred_language": "en"}
    f.update(over)
    f["_csrf"] = _tok(c, "/signup")
    return c.post("/signup", data=f)


# ------------------------------------------------------------------ sign up
def test_signup_page_renders(app):
    r = app.test_client().get("/signup")
    assert r.status_code == 200 and "Create your account" in r.get_data(as_text=True)


def test_signup_success_then_verify_then_approve_then_login(app):
    c = app.test_client()
    r = _signup(c, email="nour.sami@tcgarments.com", employee_id="E-7001")
    assert "Registration received" in r.get_data(as_text=True)
    r = c.get("/verify-email?token=" + CAP["v"].split("token=")[1])
    assert "Email verified" in r.get_data(as_text=True)
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        row = cc.execute("SELECT id,account_status,is_active FROM users WHERE email='nour.sami@tcgarments.com'").fetchone()
        cc.close()
    assert row["account_status"] == "pending_approval"
    # admin approves
    ac = app.test_client()
    assert _login(ac, Config.ADMIN_USER, ADMIN_PW).status_code == 302, "admin login must succeed"
    ac.post("/admin/registrations/%d/approve" % row["id"],
            data={"role": "normal_user", "_csrf": _tok(ac, "/admin/registrations")})
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        st = cc.execute("SELECT account_status,is_active FROM users WHERE id=?", (row["id"],)).fetchone()
        cc.close()
    assert st["account_status"] == "active" and st["is_active"] == 1
    nc = app.test_client()
    r = nc.post("/login", data={"username": "nour.sami@tcgarments.com",
                                "password": "Str0ng!Passw0rd#7", "_csrf": _tok(nc), "next": "/"})
    # a normal_user is procurement-only: "/" lands on /procurement (app/proc_scope.py)
    assert r.status_code == 302 and nc.get("/", follow_redirects=True).status_code == 200


def test_duplicate_and_weak_and_mismatch(app):
    c = app.test_client()
    _signup(c, email="dup@tcgarments.com", employee_id="E-DUP")
    with app.app_context():
        from app.db import get_db
        cc = get_db(); before = cc.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]; cc.close()
    _signup(c, email="dup@tcgarments.com", employee_id="E-DUP")   # neutral, no new row
    with app.app_context():
        from app.db import get_db
        cc = get_db(); after = cc.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]; cc.close()
    assert after == before
    r = _signup(c, email="weak@tcgarments.com", employee_id="E-W", password="password123", confirm_password="password123")
    assert r.status_code == 200 and "acc.err" in r.get_data(as_text=True)   # error keys present in attrs
    r = _signup(c, email="mm@tcgarments.com", employee_id="E-M", confirm_password="Different#123456")
    assert "acc.err.pw_mismatch" in r.get_data(as_text=True)


# --------------------------------------------------------------- verify token
def test_verify_invalid_and_reused(app):
    c = app.test_client()
    _signup(c, email="vt@tcgarments.com", employee_id="E-VT")
    t = CAP["v"].split("token=")[1]
    assert c.get("/verify-email?token=deadbeef").status_code == 200
    assert "Verification problem" in c.get("/verify-email?token=deadbeef").get_data(as_text=True)
    c.get("/verify-email?token=" + t)                       # first use ok
    r = c.get("/verify-email?token=" + t)                   # reuse
    assert "already been used" in r.get_data(as_text=True) or "Already verified" in r.get_data(as_text=True)


# ------------------------------------------------------- forgot / reset / sec
def test_forgot_is_enumeration_safe(app):
    c = app.test_client()
    a = c.post("/forgot-password", data={"identifier": "nobody@nowhere.com", "_csrf": _tok(c, "/forgot-password")})
    assert a.status_code == 200 and "Check your email" in a.get_data(as_text=True)


def test_reset_flow_and_single_use(app):
    c = app.test_client()
    _signup(c, email="rst@tcgarments.com", employee_id="E-RST")
    c.get("/verify-email?token=" + CAP["v"].split("token=")[1])
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        cc.execute("UPDATE users SET account_status='active', is_active=1 WHERE email='rst@tcgarments.com'"); cc.commit(); cc.close()
    c.post("/forgot-password", data={"identifier": "rst@tcgarments.com", "_csrf": _tok(c, "/forgot-password")})
    t = CAP["r"].split("token=")[1]
    r = c.post("/reset-password", data={"token": t, "password": "Rotated!Pass#2026",
                                        "confirm_password": "Rotated!Pass#2026", "_csrf": _tok(c, "/reset-password?token=" + t)})
    assert "Password updated" in r.get_data(as_text=True)
    # single-use: token can't be reused
    r = c.post("/reset-password", data={"token": t, "password": "Another!Pass#2026",
                                        "confirm_password": "Another!Pass#2026", "_csrf": _tok(c, "/reset-password")})
    assert "can" in r.get_data(as_text=True).lower()   # invalid-link state


def test_csrf_and_open_redirect(app):
    c = app.test_client()
    assert c.post("/signup", data={"first_name": "x"}).status_code in (400, 403)
    oc = app.test_client()
    r = oc.post("/login", data={"username": Config.ADMIN_USER, "password": ADMIN_PW,
                                "_csrf": _tok(oc), "next": "https://evil.example.com"})
    assert r.status_code == 302 and "evil.example.com" not in (r.headers.get("Location") or "")


def test_permission_enforced_on_admin(app):
    # a non-privileged user cannot reach registration management
    with app.app_context():
        from app.db import get_db
        from werkzeug.security import generate_password_hash
        cc = get_db()
        cc.execute("INSERT INTO users (username,password_hash,full_name,role,is_active,account_status,created_at) "
                   "VALUES (?,?,?,?,?,?,datetime('now'))",
                   ("plain", generate_password_hash("Plain@1234"), "Plain", "project_manager", 1, "active"))
        cc.commit(); cc.close()
    c = app.test_client(); _login(c, "plain", "Plain@1234")
    # project_manager, not normal_user: a procurement-only user bounces before the
    # admin check runs (app/proc_scope.py), which would not prove the check
    assert c.get("/admin/registrations").status_code == 403


# --------------------------------------------------------------- regression
def test_existing_username_login_unbroken(app):
    c = app.test_client()
    r = _login(c, Config.ADMIN_USER, ADMIN_PW)
    assert r.status_code == 302 and c.get("/").status_code == 200


# ------------------------------------------------- approve guards (PLT-02)
def _mkuser(app, username, role, status, active):
    with app.app_context():
        from app.db import get_db
        from werkzeug.security import generate_password_hash
        cc = get_db()
        cc.execute("INSERT INTO users (username,password_hash,full_name,email,role,is_active,account_status,"
                   "created_at) VALUES (?,?,?,?,?,?,?,datetime('now'))",
                   (username, generate_password_hash("Itm!Pass#2026x"), username, username + "@example.com",
                    role, active, status))
        cc.commit()
        uid = cc.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()["id"]
        cc.close()
    return uid


def _state(app, uid):
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        r = cc.execute("SELECT account_status,role,is_active FROM users WHERE id=?", (uid,)).fetchone()
        cc.close()
    return r["account_status"], r["role"], r["is_active"]


def _approve(c, uid, **data):
    data["_csrf"] = _tok(c, "/admin/registrations")
    r = c.post("/admin/registrations/%d/approve" % uid, data=data, follow_redirects=True)
    return r.get_data(as_text=True)


@pytest.fixture(scope="module")
def itm(app):
    _mkuser(app, "itm_plt02", "it_manager", "active", 1)
    c = app.test_client()
    assert _login(c, "itm_plt02", "Itm!Pass#2026x").status_code == 302
    return c


def test_approve_refuses_non_pending_accounts(app, itm):
    for st, act in (("suspended", 0), ("active", 1), ("rejected", 0)):
        uid = _mkuser(app, "np_" + st, "normal_user", st, act)
        body = _approve(itm, uid, role="normal_user")
        assert "not_pending" in body
        assert _state(app, uid) == (st, "normal_user", act)


def test_it_manager_cannot_change_role_or_scope_on_approve(app, itm):
    uid = _mkuser(app, "pend_role", "normal_user", "pending_approval", 0)
    assert "forbidden_role" in _approve(itm, uid, role="cfo")
    assert "forbidden_role" in _approve(itm, uid, role="normal_user", scope_department="Finance")
    assert _state(app, uid) == ("pending_approval", "normal_user", 0)
    _approve(itm, uid, role="normal_user")              # unchanged role: allowed
    assert _state(app, uid) == ("active", "normal_user", 1)


def test_super_admin_may_assign_role_on_approve(app):
    uid = _mkuser(app, "pend_sa", "normal_user", "email_verified", 0)
    ac = app.test_client()
    assert _login(ac, Config.ADMIN_USER, ADMIN_PW).status_code == 302
    _approve(ac, uid, role="cfo")
    assert _state(app, uid) == ("active", "cfo", 1)
    assert "not_pending" in _approve(ac, uid, role="cfo")   # double approval refused


def test_it_manager_approve_keeps_existing_scope(app, itm):
    uid = _mkuser(app, "pend_scope", "normal_user", "pending_approval", 0)
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        cc.execute("UPDATE users SET scope_department='Finance' WHERE id=?", (uid,))
        cc.commit()
        _approve(itm, uid, role="normal_user")             # blank scope fields
        r = cc.execute("SELECT account_status,scope_department FROM users WHERE id=?", (uid,)).fetchone()
        cc.close()
    assert (r["account_status"], r["scope_department"]) == ("active", "Finance")


def test_old_verify_link_does_not_revive_rejected_signup(app):
    c = app.test_client()
    _signup(c, email="rej.link@tcgarments.com", employee_id="E-7302")
    t = CAP["v"].split("token=")[1]
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        uid = cc.execute("SELECT id FROM users WHERE email='rej.link@tcgarments.com'").fetchone()["id"]
        cc.execute("UPDATE users SET account_status='rejected' WHERE id=?", (uid,))
        cc.commit()
        cc.close()
    assert "Verification problem" in c.get("/verify-email?token=" + t).get_data(as_text=True)
    assert _state(app, uid)[0] == "rejected"


# ------------------------------------------------- reject guards (REJ-01)
def _reject(c, uid, reason="Not one of our staff"):
    r = c.post("/admin/registrations/%d/reject" % uid, follow_redirects=True,
               data={"reason": reason, "_csrf": _tok(c, "/admin/registrations")})
    return r.get_data(as_text=True)


def _reject_trace(app, uid):
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        u = cc.execute("SELECT rejected_by,rejected_at,rejection_reason FROM users WHERE id=?", (uid,)).fetchone()
        n = cc.execute("SELECT COUNT(*) c FROM auth_events WHERE target_user_id=? AND event='reject'",
                       (uid,)).fetchone()["c"]
        cc.close()
    return (u["rejected_by"], u["rejected_at"], u["rejection_reason"]), n


def test_reject_refuses_non_pending_accounts(app, itm, monkeypatch):
    import app.accounts.emails as E
    sent = []
    monkeypatch.setattr(E, "send", lambda to, built: sent.append(to) or True)
    for st, role, act in (("active", "normal_user", 1), ("active", "super_admin", 1),
                          ("suspended", "normal_user", 0), ("locked", "normal_user", 1),
                          ("rejected", "normal_user", 0)):
        uid = _mkuser(app, "rj_%s_%s" % (st, role), role, st, act)
        assert "not waiting for approval" in _reject(itm, uid)
        assert _state(app, uid) == (st, role, act)
        assert _reject_trace(app, uid) == ((None, None, None), 0)     # nothing stamped, no audit row
    assert sent == []


def test_reject_not_pending_message_in_arabic_and_turkish(app, itm):
    uid = _mkuser(app, "rj_lang", "normal_user", "active", 1)
    from app.db import get_db
    try:
        for lang, part in (("ar", "مش مستني موافقة"), ("tr", "onay beklemiyor")):
            with app.app_context():
                cc = get_db()
                cc.execute("UPDATE users SET lang_pref=? WHERE username='itm_plt02'", (lang,))
                cc.commit(); cc.close()
            assert part in _reject(itm, uid)
    finally:
        with app.app_context():
            cc = get_db()
            cc.execute("UPDATE users SET lang_pref='en' WHERE username='itm_plt02'")
            cc.commit(); cc.close()


def test_reject_still_works_for_each_pending_status(app, itm, monkeypatch):
    import app.accounts.emails as E
    sent = []
    monkeypatch.setattr(E, "send", lambda to, built: sent.append(to) or True)
    for st in ("pending_verification", "email_verified", "pending_approval"):
        uid = _mkuser(app, "rjp_" + st, "normal_user", st, 0)
        assert "A reason is required" in _reject(itm, uid, " ")
        assert "Registration rejected." in _reject(itm, uid)
        assert _state(app, uid) == ("rejected", "normal_user", 0)
        assert _reject_trace(app, uid)[1] == 1
        assert "not waiting for approval" in _reject(itm, uid)        # double reject refused
        assert _reject_trace(app, uid)[1] == 1
    assert len(sent) == 3


# --------------------------------------------------- size limits (SEC-02)
def _stored(app):
    with app.app_context():
        from app.db import get_db
        cc = get_db()
        try:
            return [cc.execute("SELECT COALESCE(MAX(LENGTH(%s)),0) AS n FROM %s" % (col, t)).fetchone()["n"]
                    for t, col in (("audit_logs", "username"), ("auth_events", "target_ref"),
                                   ("auth_ratelimit", "bucket"), ("users", "full_name"))]
        finally:
            cc.close()


def test_over_long_names_are_refused_and_never_stored(app):
    from app.routes import auth as A
    A._fails.clear()
    c = app.test_client()
    long = "a" * 300 + "@example.com"
    assert _login(c, long, "x").status_code == 200 and not A._fails
    assert _login(c, "a\0b", "x").status_code == 200 and not A._fails
    for path in ("/forgot-password", "/resend-verification"):
        assert c.post(path, data={"identifier": long, "_csrf": _tok(c)}).status_code == 200
    r = _signup(c, first_name="b" * 300, email="long.name@tcgarments.com", employee_id="E-9001")
    assert 'class="acc-err" data-i18n="acc.err.fix_below"' in r.get_data(as_text=True)
    assert max(_stored(app)) < 300
    _login(c, "c" * 254, "x")                           # the longest valid email still gets a normal answer
    assert len(A._fails) == 1
    A._fails.clear()


def test_signed_out_forms_refuse_big_bodies(app):
    c = app.test_client()
    for path in ("/login", "/signup", "/forgot-password", "/resend-verification", "/reset-password"):
        big = {"username": "x", "pad": "p" * 70000, "_csrf": _tok(c)}
        assert c.post(path, data=big).status_code == 413, path
    assert c.post("/login", headers={"Transfer-Encoding": "chunked"}).status_code == 411


def test_expired_login_failures_are_dropped():
    from app.routes import auth as A
    A._fails.clear()
    A._fails["old|1"] = [A.time.time() - A.WINDOW_SECONDS - 1]
    assert not A._is_locked("never|1")
    A._record_fail("new|1")
    assert list(A._fails) == ["new|1"]
    A._fails.clear()
