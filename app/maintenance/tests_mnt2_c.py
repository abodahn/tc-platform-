# -*- coding: utf-8 -*-
"""
Lane C (maintenance notifications) — executable proof, throwaway database.

Run:  python -m app.maintenance.tests_mnt2_c

  1. role bells pick people by PERMISSION (maint_manage / maint_technician / maint_store,
     incl. users.extra_perms); spare-request notices stay by exact role; super_admin fallback.
  2. the requester hears: on it / waiting for a part / please try (machine-screen link) /
     not accepted + reason / cancelled / closed - in his language, once, never as the actor.
  3. managers hear: waiting for a technician / ready to close / test failed; the technician
     hears: reopened. Nothing the services already send is repeated.
  4. every path flushes: reject, diagnosis, repair, reopen, kanban move, TC Terminal walk.
  5. a QR reporter (no account): managers are asked to try the machine.
  6. comments from the ticket page tell the other side; machine-screen comments do not;
     an empty comment / a user without maint_view adds and tells nothing.
  7. background sweep: SLA breach + PM due, idempotent, grouped; registered in the scheduler.
  8. a failing notice never breaks a status move; every new bell string has ar + tr.
  9. review fixes: no stale reject reason, no re-ring inside 'New', parts flush, progress
     notices and comments are bell-only (no SMTP in the request), DB error -> savepoint.
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mnt2c_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g                                             # noqa: E402
from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def q(sql, a=()):
    c = get_db()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def x(sql, a=()):
    c = get_db()
    try:
        cur = c.execute(sql, a)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def mkuser(username, role, lang="en", extra=None):
    x("INSERT INTO users (username, password_hash, full_name, role, is_active, lang_pref, extra_perms, "
      "created_at) VALUES (?,?,?,?,1,?,?,'2026-01-01')",
      (username, "x", "T " + username, role, lang, extra))
    return dict(q("SELECT * FROM users WHERE username=?", (username,))[0])


def bells(user, title=None):
    sql, a = "SELECT * FROM notifications WHERE target_user=? AND module='maintenance'", [user["username"]]
    if title:
        sql += " AND title=?"
        a.append(title)
    return [dict(r) for r in q(sql + " ORDER BY id", tuple(a))]


def n(user, title=None):
    return len(bells(user, title))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


with app.app_context():
    from app.maintenance import services as svc, notify_flow as nf, people
    from app.maintenance.messages import translate, MESSAGES

    x("DELETE FROM notifications")
    # every maint_manage / maint_technician holder the seed may have made: keep the counts ours
    x("UPDATE users SET is_active=0 WHERE role<>'super_admin'")
    req = mkuser("c_req", "maintenance_requester", "ar")
    tech = mkuser("c_tech", "maintenance_technician")
    mgr = mkuser("c_mgr", "maintenance_manager")
    fm = mkuser("c_fm", "factory_manager", "tr")
    xp = mkuser("c_xp", "maintenance_requester", extra='["maint_manage"]')
    store = mkuser("c_store", "storekeeper")
    outsider = mkuser("c_out", "normal_user")
    MGRS = (mgr, fm, xp)
    mid = x("INSERT INTO mnt_machines (code,name,type,status,is_active,created_at) "
            "VALUES ('C-M 1','Test machine','Lockstitch','running',1,'2026-01-01')")

    def ticket(by=req, desc="C test fault", **kw):
        d = {"description": desc, "machine_id": mid, "machine_code": "C-M 1", "allow_duplicate": True}
        d.update(kw)
        tid, err = svc.create_ticket(d, by)
        assert tid, err
        return tid

    def move(tid, status, actor=mgr):
        c = get_db()
        try:
            ok, _ = svc.set_ticket_status(c, tid, status, actor, force=True)
            c.commit()
            svc._flush_notes(c)
            return ok
        finally:
            c.close()

    # ---- 1. who a role bell reaches -----------------------------------------------------
    print("1. role bells by permission")
    tid = ticket()
    for u in MGRS:
        ck("new ticket rings %s (holds maint_manage)" % u["username"], n(u, translate("New maintenance ticket", u["lang_pref"])) == 1)
    ck("new ticket does not ring the technician / requester", n(tech) == 0 and n(req) == 0)
    c = get_db()
    try:
        ck("technician bells = maint_technician holders (manager has it too)",
           set(svc._bell_usernames(c, "maintenance_technician")) == {"c_tech", "c_mgr"})
        ck("storekeeper bells = maint_store holders", svc._bell_usernames(c, "storekeeper") == ["c_store"])
        ck("unknown role still by role name", svc._bell_usernames(c, "normal_user") == ["c_out"])
        svc.notify(c, "maintenance_manager", "C req notice", "m", "request", 1, "warning")
        c.commit(); svc._flush_notes(c)
        ck("spare-request notice stays by exact role (rung = one role)",
           {r["target_user"] for r in q("SELECT target_user FROM notifications WHERE title='C req notice'")} == {"c_mgr"})
        x("UPDATE users SET is_active=0 WHERE username IN ('c_mgr','c_fm','c_xp')")
        svc.notify(c, "maintenance_manager", "C nobody", "m", "ticket", 1, "warning")
        c.commit(); svc._flush_notes(c)
        ck("nobody holds the permission -> super_admin",
           {r["target_user"] for r in q("SELECT target_user FROM notifications WHERE title='C nobody'")}
           == set(svc._role_usernames(c, "super_admin")) != set())
        x("UPDATE users SET is_active=1 WHERE username IN ('c_mgr','c_fm','c_xp')")
    finally:
        c.close()

    # ---- 2/3. the full ticket life ------------------------------------------------------
    print("2. requester / managers / technician through the life of a ticket")
    UPD = translate(nf.T_UPDATE, "ar")
    ok, _ = svc.review_assign(tid, tech["full_name"], None, None, None, mgr)
    ck("assign: requester told in Arabic that a technician is on it",
       n(req, UPD) == 1 and "فني" in bells(req, UPD)[-1]["message"] and bells(req, UPD)[-1]["link"].endswith("/%d" % tid))
    ck("assign: technician gets the service's notice once, nothing extra", n(tech) == 1)
    ck("assign: no 'waiting for a technician' to managers", n(fm, translate(nf.T_NEED, "tr")) == 0)
    svc.add_diagnosis(tid, {"fault_found": "belt"}, tech)
    ck("diagnosis -> repair: requester not told twice", n(req, UPD) == 1)
    svc.repair_proof(tid, {"action_performed": "new belt"}, tech)
    TRY = translate(nf.T_TRY, "ar")
    b = bells(req, TRY)
    ck("repair done: requester asked to try the machine (flushed right away)", len(b) == 1, b)
    ck("... linking to the machine screen", b and b[0]["link"] == "/maintenance/m/C-M%201", b and b[0]["link"])
    ck("... in simple Arabic", b and "جرّب" in b[0]["message"])
    ck("managers not asked to try when the requester has an account", n(mgr, nf.T_TRY) == 0)
    before_tech = n(tech, "Repair test failed")
    ok, _ = svc.record_test(tid, {"test_result": "fail", "reason": "still skips"}, req)
    ck("test failed: managers told", n(mgr, nf.T_FAILED) == 1 and n(xp, nf.T_FAILED) == 1
       and n(fm, translate(nf.T_FAILED, "tr")) == 1)
    ck("test failed: technician gets the service's one notice only", n(tech, "Repair test failed") == before_tech + 1)
    svc.repair_proof(tid, {"action_performed": "tightened"}, tech)
    ck("second repair: requester asked again", n(req, TRY) == 2)
    svc.record_test(tid, {"test_result": "pass"}, req)
    ck("test passed: managers asked to close", all(n(u, translate(nf.T_CLOSE, u["lang_pref"])) == 1 for u in MGRS))
    ck("test passed by the requester: he is not told about his own action", n(req, translate(nf.T_CLOSE, "ar")) == 0)
    svc.close_ticket(tid, mgr)
    ck("close: requester told exactly once", n(req, translate("Ticket closed", "ar")) == 1)
    svc.reopen_ticket(tid, mgr)
    ck("reopen: technician told", n(tech, nf.T_REOPEN) == 1)
    ck("reopen with a technician: managers not told 'no technician'", n(fm, translate(nf.T_NEED, "tr")) == 0)
    ck("the manager is never told about his own actions", n(mgr, nf.T_REOPEN) == 0 and n(mgr, nf.T_CLOSE) == 1)

    print("3. reject / parts / cancel / unassigned")
    t2 = ticket(desc="C reject me")
    ok, _ = svc.reject_ticket(t2, "operator error, not a fault", mgr)
    rb = [r for r in bells(req, UPD) if "operator error" in r["message"]]
    ck("reject: requester told with the reason", ok and len(rb) == 1, bells(req, UPD))
    ck("reject: Arabic wording", rb and "اترفض" in rb[0]["message"])
    move(t2, "submitted", req)
    ck("resubmitted, nobody assigned: managers told", all(n(u, translate(nf.T_NEED, u["lang_pref"])) == 1 for u in MGRS))
    k = n(req, UPD)
    move(t2, "rejected")     # e.g. kanban 'Resolved / Closed' drop: no reason given
    lb = bells(req, UPD)[-1]["message"]
    ck("rejected without a reason: told, without the OLD reason",
       n(req, UPD) == k + 1 and "اترفض" in lb and "operator error" not in lb and ":" not in lb.split(")", 1)[1], lb)
    t3 = ticket(desc="C parts")
    svc.review_assign(t3, tech["full_name"], None, None, None, mgr)
    k = n(req, UPD)
    svc.add_diagnosis(t3, {"fault_found": "motor", "spare_needed": True}, tech)
    ck("spare needed: requester told 'waiting for a spare part'",
       n(req, UPD) == k + 1 and "قطعة" in bells(req, UPD)[-1]["message"])
    move(t3, "waiting_stock", tech)
    ck("moving inside the parts stages: no repeat", n(req, UPD) == k + 1)
    t4 = ticket(desc="C cancel")
    move(t4, "cancelled", mgr)
    ck("cancel: requester told", "اتلغى" in bells(req, UPD)[-1]["message"])
    t5 = ticket(desc="C closed by kanban")
    move(t5, "resolved"); k = n(req, translate("Ticket closed", "ar")); move(t5, "closed")
    ck("closed through set_ticket_status: requester told", n(req, translate("Ticket closed", "ar")) == k + 1)
    t6 = ticket(desc="C reopen unassigned")
    move(t6, "resolved"); k = n(fm, translate(nf.T_NEED, "tr")); move(t6, "reopened")
    ck("reopened with nobody assigned: managers told", n(fm, translate(nf.T_NEED, "tr")) == k + 1)

    print("4. kanban + TC Terminal paths flush")
    t7 = ticket(desc="C kanban")
    k = n(fm, translate(nf.T_NEED, "tr"))
    cm = client(mgr)
    r = cm.post("/maintenance/tickets/%d/move" % t7, json={"target": "under_review"},
                headers={"X-CSRF-Token": cm.tok})
    # the board only makes data-free moves (lane B): submitted -> under_review is refused, card rolls back
    ck("kanban illegal move answered and refused", r.status_code == 200 and not r.get_json()["ok"], r.status_code)
    move(t7, "assigned")
    r = cm.post("/maintenance/tickets/%d/move" % t7, json={"target": "diagnosis"},
                headers={"X-CSRF-Token": cm.tok})
    ck("kanban legal move (assigned -> diagnosis) answered", r.status_code == 200 and r.get_json()["ok"],
       r.status_code)
    ck("kanban submitted -> under review: managers NOT rung again (they got 'new ticket')",
       n(fm, translate(nf.T_NEED, "tr")) == k)
    from app.maintenance import machine_events as mev
    t8 = ticket(desc="C terminal")
    k = n(req, UPD)
    mev._walk(t8, ["assigned", "diagnosis"], mgr, "terminal")
    ck("TC Terminal walk: requester told once", n(req, UPD) == k + 1)

    print("5. QR reporter without an account")
    t9 = ticket(desc="C qr")
    x("UPDATE mnt_tickets SET requester='QR: Ali', requester_user_id=NULL WHERE id=?", (t9,))
    move(t9, "repair", tech); move(t9, "testing", tech)
    ck("no account to tell: managers asked to try the machine", n(mgr, nf.T_TRY) == 1 and n(xp, nf.T_TRY) == 1)
    ck("... the actor (technician) is not", n(tech, nf.T_TRY) == 0)

    print("6. comments")
    t10 = ticket(desc="C comments")
    svc.review_assign(t10, tech["full_name"], None, None, None, mgr)
    COM = translate(nf.T_COMMENT, "ar")
    k_req, k_tech = n(req, COM), n(tech, nf.T_COMMENT)
    ct = client(tech)
    r = ct.post("/maintenance/tickets/%d/comment" % t10, data={"body": "need forklift   to move it", "_csrf": ct.tok})
    ck("comment saved", r.status_code in (302, 303) and q("SELECT COUNT(*) c FROM mnt_comments WHERE ticket_id=?", (t10,))[0]["c"] == 1)
    ck("technician's comment reaches the requester, with the text",
       n(req, COM) == k_req + 1 and "need forklift to move it" in bells(req, COM)[-1]["message"])
    ck("the author is not told about his own comment", n(tech, nf.T_COMMENT) == k_tech)
    ck("managers not spammed by comments", n(fm, translate(nf.T_COMMENT, "tr")) == 0)
    cr = client(req)
    cr.post("/maintenance/tickets/%d/comment" % t10, data={"body": "x" * 300, "_csrf": cr.tok})
    tb = bells(tech, nf.T_COMMENT)
    ck("requester's comment reaches the technician, cut to 140 chars",
       len(tb) == k_tech + 1 and tb[-1]["message"].endswith("x" * 140 + "..."))
    cr.post("/maintenance/tickets/%d/comment" % t10, data={"body": "   ", "_csrf": cr.tok})
    ck("empty comment: nothing saved, nobody told",
       q("SELECT COUNT(*) c FROM mnt_comments WHERE ticket_id=?", (t10,))[0]["c"] == 2 and n(tech, nf.T_COMMENT) == k_tech + 1)
    co = client(outsider)
    r = co.post("/maintenance/tickets/%d/comment" % t10, data={"body": "hi", "_csrf": co.tok})
    ck("user without maint_view: refused, nobody told",
       r.status_code in (302, 403) and q("SELECT COUNT(*) c FROM mnt_comments WHERE ticket_id=?", (t10,))[0]["c"] == 2
       and n(req, COM) == k_req + 1)
    svc.add_comment(t10, mgr, "machine screen note")
    ck("service comment without notify=True (machine screen / terminal): nobody told",
       n(req, COM) == k_req + 1 and n(tech, nf.T_COMMENT) == k_tech + 1)

    print("7. background sweep: SLA + PM")
    t11 = ticket(desc="C sla")
    past = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime(TS)
    x("UPDATE mnt_tickets SET resolution_due=? WHERE id=?", (past, t11))
    k = n(mgr, "SLA breached")
    res = nf.sweep()
    ck("sweep flags the SLA breach", q("SELECT sla_breach FROM mnt_tickets WHERE id=?", (t11,))[0]["sla_breach"] == 1, res)
    ck("SLA bell to the managers (by permission: factory manager too)",
       n(mgr, "SLA breached") == k + 1 and n(fm, translate("SLA breached", "tr")) >= 1)
    nf.sweep()
    ck("second sweep: no repeat SLA bell", n(mgr, "SLA breached") == k + 1)
    yday = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
    future = (datetime.now(timezone.utc) + timedelta(days=20)).date().isoformat()
    x("INSERT INTO mnt_pm_plans (machine_id,title,assigned_to,next_due,active,created_at) VALUES (?,?,?,?,1,'x')",
      (mid, "Oil the head", tech["full_name"], yday))
    x("INSERT INTO mnt_pm_plans (machine_id,title,assigned_to,next_due,active,created_at) VALUES (?,?,?,?,1,'x')",
      (mid, "Clean filter", "Someone Unknown", yday))
    x("INSERT INTO mnt_pm_plans (machine_id,title,assigned_to,next_due,active,created_at) VALUES (?,?,?,?,1,'x')",
      (mid, "Check belts", "", yday))
    x("INSERT INTO mnt_pm_plans (machine_id,title,assigned_to,next_due,active,created_at) VALUES (?,?,?,?,1,'x')",
      (mid, "Future job", tech["full_name"], future))
    x("INSERT INTO mnt_pm_plans (machine_id,title,assigned_to,next_due,active,created_at) VALUES (?,?,?,?,0,'x')",
      (mid, "Inactive job", tech["full_name"], yday))
    res = nf.sweep()
    ck("PM: 3 due active plans counted", res.get("pm") == 3, res)
    tb = bells(tech, nf.T_PM)
    ck("PM: the assigned technician told about his plan only", len(tb) == 1 and "Oil the head" in tb[0]["message"]
       and "Future" not in tb[0]["message"] and "Inactive" not in tb[0]["message"], tb)
    mb = bells(mgr, nf.T_PM)
    ck("PM: unmatched/blank assignees -> managers, ONE grouped bell",
       len(mb) == 1 and "Clean filter" in mb[0]["message"] and "Check belts" in mb[0]["message"], mb)
    nf.sweep()
    ck("PM: second sweep tells nobody again", n(tech, nf.T_PM) == 1 and n(mgr, nf.T_PM) == 1)
    x("UPDATE mnt_pm_plans SET next_due=? WHERE title='Oil the head'",
      ((datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat(),))
    nf.sweep()
    ck("PM: a new due date is a new notice", n(tech, nf.T_PM) == 2)
    from app.approvals import scheduler
    ck("sweep registered in the background pass (thread + /api/cron/tick)",
       "maintenance_alerts" in dict(scheduler._sweeps()))

    print("7b. parts flush, email only where it matters")
    t13 = ticket(desc="C receive")
    x("UPDATE mnt_tickets SET assigned_to=?, status='parts_issued' WHERE id=?", (tech["full_name"], t13))
    rq = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) VALUES ('C-RQ-1',?,'issued','2026-01-01')", (t13,))
    k = n(req, UPD)
    ok, _ = svc.confirm_receiving(rq, store)
    ck("confirm_receiving: parts_issued -> repair, the requester already knew the work began",
       ok and n(req, UPD) == k and q("SELECT status FROM mnt_tickets WHERE id=?", (t13,))[0]["status"] == "repair")
    ck("confirm_receiving leaves nothing queued", not any(svc._PENDING_NOTES.values()))
    ok, why = svc.confirm_receiving(rq, store)
    ck("confirm_receiving twice: refused, nothing queued", not ok and why == "not_issued" and not any(svc._PENDING_NOTES.values()))
    k = n(req, UPD)
    move(t13, "parts_issued", store)
    ck("parts issued (from outside the parts stages): no 'waiting for a spare part'", n(req, UPD) == k)
    ok, why = svc.issue_parts(999999, "x", store)
    ck("issue_parts on a missing request: refused, nothing queued", not ok and not any(svc._PENDING_NOTES.values()))

    import app.approvals.services as asvc
    sent, orig_nu = [], asvc.notify_users
    asvc.notify_users = lambda c, users, sev, title, msg, **kw: (sent.append((title, kw.get("email", True))),
                                                                  orig_nu(c, users, sev, title, msg, **kw))[1]
    try:
        t14 = ticket(desc="C email")
        svc.review_assign(t14, tech["full_name"], None, None, None, mgr)
        move(t14, "repair", tech); move(t14, "testing", tech)
        svc.add_comment(t14, tech, "C mail comment", notify=True)
    finally:
        asvc.notify_users = orig_nu
    mails = {t: e for t, e in sent}
    ck("'a technician is on it' is bell only (no email)", mails.get(UPD) is False, sent)
    ck("comment notice is bell only (no email)", mails.get(COM) is False, sent)
    ck("'please try the machine' is still emailed", mails.get(translate(nf.T_TRY, "ar")) is True, sent)
    ck("'assigned to you' (service notice) still emailed", any(e for t, e in sent if t not in (UPD, COM)), sent)

    print("8. robustness + language")
    orig = people.managers
    people.managers = lambda *a, **k: 1 / 0
    try:
        t12 = ticket(desc="C robust")
        ok = move(t12, "resolved")    # 'ready to close' asks people.managers
        ck("a failing notice never breaks the status move",
           ok and q("SELECT status FROM mnt_tickets WHERE id=?", (t12,))[0]["status"] == "resolved")
    finally:
        people.managers = orig
    people.managers = lambda conn, *a, **k: conn.execute("SELECT no_such_column FROM mnt_tickets").fetchall()
    try:
        t15 = ticket(desc="C robust db")
        ok = move(t15, "resolved")
        ck("a DATABASE error inside the notice (savepoint) never breaks the status move",
           ok and q("SELECT status FROM mnt_tickets WHERE id=?", (t15,))[0]["status"] == "resolved")
    finally:
        people.managers = orig
    ck("every bell string has ar + tr", all(MESSAGES.get(k, {}).get("ar") and MESSAGES.get(k, {}).get("tr") for k in nf.TEXT))
    ck("Arabic bell strings are Arabic script", all(re.search(r"[؀-ۿ]", v["ar"]) for v in nf.TEXT.values()))
    ck("templates keep their %s count in ar and tr",
       all(v["ar"].count("%s") == k.count("%s") == v["tr"].count("%s") for k, v in nf.TEXT.items()))
    ck("no stale queued notices left behind", not any(svc._PENDING_NOTES.values()))

print(f"\nPASS {len(PASS)} FAIL {len(FAIL)}")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
