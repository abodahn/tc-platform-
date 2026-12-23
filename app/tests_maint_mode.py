# -*- coding: utf-8 -*-
"""Maintenance mode: everybody but a super admin is shut out, and nobody is locked out for good.

    python -m app.tests_maint_mode
"""
import sys
import threading
import time

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    app = _app()
    from app import maint_mode
    from app.db import get_db
    from werkzeug.security import generate_password_hash
    HTML = {"Accept": "text/html,application/xhtml+xml"}
    with app.app_context():
        c = get_db()
        ids = {}
        for u, role, lang in (("mm_super", "super_admin", "en"), ("mm_admin", "admin", "en"),
                              ("mm_user", "normal_user", "ar")):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, email, lang_pref, "
                      "created_at) VALUES (?,?,?,?,1,?,?,'2026-01-01')",
                      (u, generate_password_hash("mm-test-pass"), u, role, u + "@example.test", lang))
            ids[u] = c.execute("SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]
        c.commit()
        c.close()

    def client(who=None):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["_csrf_token"] = "tok"
            if who:
                s["uid"], s["ep"] = ids[who], 0
        return cl

    boss, admin, user, out = client("mm_super"), client("mm_admin"), client("mm_user"), client()

    def switch(cl, on, note=""):
        return cl.post("/admin/maintenance-mode", data={"_csrf": "tok", "on": on, "note": note}, headers=HTML)

    ok("off: a user works as usual", user.get("/my-work", headers=HTML).status_code == 200)
    ok("off: the health check says so", out.get("/api/health").get_json()["maintenance"] is False)
    page = boss.get("/admin/", headers=HTML).get_data(as_text=True)
    ok("the super admin has the switch", 'id="maintMode"' in page and 'id="maintBar"' not in page)
    ok("another admin does not see it", 'id="maintMode"' not in admin.get("/admin/", headers=HTML).get_data(as_text=True))
    switch(admin, "1")
    switch(user, "1")
    ok("...and cannot turn it on", maint_mode.state() is None, maint_mode.state())

    r = switch(boss, "1", "back at 5 <b>pm</b>")
    ok("the super admin turns it on", r.status_code == 302 and maint_mode.state()["by"] == "mm_super", r.status_code)
    r = user.get("/procurement/", headers=HTML)
    body = r.get_data(as_text=True)
    ok("a user gets the maintenance page in their language",
       r.status_code == 503 and 'dir="rtl"' in body and maint_mode.TEXT["ar"]["h"] in body, r.status_code)
    ok("...with the message, escaped", "back at 5 &lt;b&gt;pm&lt;/b&gt;" in body)
    ok("...never cached", r.headers["Cache-Control"] == "no-store")
    ok("a non-super admin is shut out too", admin.get("/admin/", headers=HTML).status_code == 503)
    ok("...and cannot turn it off", switch(admin, "0").status_code == 503 and maint_mode.state())
    ok("a signed-out visitor too", out.get("/", headers=HTML).status_code == 503)
    r = user.post("/chat/send", data={"_csrf": "tok"})
    ok("a background call gets JSON", r.status_code == 503 and r.get_json()["error"] == "maintenance", r.status_code)
    r = out.get("/api/health")
    ok("the host still sees a healthy service", r.status_code == 200 and r.get_json()["maintenance"] is True)
    ok("cron and device endpoints are not shut", out.post("/api/cron/tick").status_code == 404
       and (out.post("/hr/api/punches", json={}).get_json() or {}).get("error") == "disabled")

    r = user.post("/gio/capture/api/scan", data={"_csrf": "tok"}, headers={"Accept": "application/json"})
    ok("a scan station gets no JSON, so it keeps its queued scans", r.status_code == 503 and not r.is_json)
    r = user.post("/procurement/pr/1/warehouse", data={"_csrf": "tok"}, headers=HTML)
    body = r.get_data(as_text=True)
    ok("a refused save says so and reopens on the home page",
       maint_mode.TEXT["ar"]["lost"] in body and "location.replace('/')" in body)
    maint_mode._cache.update(at=None, state=None)
    real, slow = maint_mode.get_db, []
    maint_mode.get_db = lambda: (slow.append(1), time.sleep(0.5), real())[2]
    codes = []
    ts = [threading.Thread(target=lambda: codes.append(client("mm_user").get("/my-work", headers=HTML).status_code))
          for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    ok("a restarted server lets nobody through while it reads the switch", codes == [503] * 4 and len(slow) == 1, (codes, slow))
    maint_mode.get_db = lambda: slow.append(1) or 1 / 0
    maint_mode._cache["at"], n = 1.0, len(slow)
    ok("the host's health check never touches the database for it",
       out.get("/api/health").get_json()["maintenance"] is True and len(slow) == n)
    ok("database down: the last known answer stands", out.get("/api/health?maintenance=1").get_json()["maintenance"] is True
       and len(slow) == n + 1)
    maint_mode.get_db = real

    ok("the sign-in page still opens", out.get("/login", headers=HTML).status_code == 200)
    ok("...and the forgotten-password pages, not sign-up", [out.get(u, headers=HTML).status_code for u in
       ("/forgot-password", "/reset-password?token=x", "/signup")] == [200, 200, 503])
    fresh = client()
    fresh.post("/login", data={"_csrf": "tok", "username": "mm_super", "password": "mm-test-pass"}, headers=HTML)
    page = fresh.get("/", headers=HTML)
    ok("a super admin can sign in and work", page.status_code == 200, page.status_code)
    ok("...with the reminder and the off button on the page", 'id="maintBar"' in page.get_data(as_text=True))

    r = switch(boss, "0")
    ok("turned off: everybody is back", r.status_code == 302 and maint_mode.state() is None
       and user.get("/my-work", headers=HTML).status_code == 200)
    maint_mode._cache["at"] = None
    ok("...and it is off in the database, not only in memory", maint_mode.state() is None)
    with app.app_context():
        c = get_db()
        log = [r["action"] for r in c.execute("SELECT action FROM audit_logs WHERE action LIKE 'maintenance_%' ORDER BY id")]
        c.close()
    ok("both switches are in the audit log", log == ["maintenance_on", "maintenance_off"], log)
    print("\n%s  (%d/%d)" % ("ALL PASS" if all(PASS) else "FAILURES", sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
