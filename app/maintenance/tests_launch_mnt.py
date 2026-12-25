# -*- coding: utf-8 -*-
"""
Launch fixes, maintenance lane -- executable proof on a throwaway SQLite database.

Run:  python -m app.maintenance.tests_launch_mnt

The two-connection races are in tests_launch_mnt_pg.py (SQLite hides them).
"""
import os
import re
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="launch_mnt_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DATABASE_URL = ""      # python -m has already read the environment: never a real database
config.Config.DB_PATH = TMP / "platform.db"
config.Config.UPLOAD_DIR = TMP / "uploads"
config.Config.PUBLIC_URL = ""

from flask import g                                             # noqa: E402
from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402
from app.maintenance import services as svc                     # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def one(sql, a=()):
    c = get_db()
    try:
        return c.execute(sql, a).fetchone()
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


def mkuser(username, role):
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,'x',?,?,1,'en','2026-01-01')", (username, "T " + username, role))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"], s["ep"] = user["id"], 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def machine(code):
    return x("INSERT INTO mnt_machines (code,name,type,department,line_no,criticality,status,is_active,created_at) "
             "VALUES (?,?,'Lockstitch','Production','L9','medium','running',1,'2026-01-01')", (code, code))


def spare(code, stock):
    return x("INSERT INTO mnt_spare_parts (code,name,stock_qty,avg_cost,created_at) VALUES (?,?,?,10,'2026-01-01')",
             (code, code, stock))


def ticket(mid=None, status="submitted", **data):
    tid, err = svc.create_ticket(dict({"machine_id": mid, "description": "fault"}, **data), REQ)
    assert tid, err
    x("UPDATE mnt_tickets SET status=? WHERE id=?", (status, tid))
    return tid


def status(tid):
    return one("SELECT status FROM mnt_tickets WHERE id=?", (tid,))["status"]


def request(tid, sid, st, qty=2):
    rid = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) VALUES (?,?,?,'2026-01-01')",
            ("L-%s-%s" % (tid, sid), tid, st))
    x("INSERT INTO mnt_request_items (request_id,spare_id,part_code,part_name,qty_requested,qty_approved) "
      "VALUES (?,?,'p','p',?,?)", (rid, sid, qty, qty))
    return rid


REQ = mkuser("lm_req", "production_supervisor")
MGR = mkuser("lm_mgr", "maintenance_manager")
STORE = mkuser("lm_store", "storekeeper")

with app.app_context():
    # ------------------------------------------------------------------
    print("\n(MNT-04) a missing decision is never an approval")
    S1 = spare("LM-S1", 10)
    T1 = ticket(status="waiting_approval")
    R1 = request(T1, S1, "waiting_approval")
    A1 = x("INSERT INTO mnt_approvals (request_id,level,approver_role,status,created_at) "
           "VALUES (?,1,'maintenance_manager','pending','2026-01-01')", (R1,))
    untouched = lambda: (one("SELECT status FROM mnt_approvals WHERE id=?", (A1,))["status"],          # noqa: E731
                         one("SELECT COALESCE(reserved_qty,0) r FROM mnt_spare_parts WHERE id=?", (S1,))["r"])
    for bad in (None, "", "go"):
        got = svc.decide_approval(A1, bad, "x", MGR)
        ck("decision %r refused, nothing changed" % (bad,),
           got == (False, "bad_decision") and untouched() == ("pending", 0), (got, untouched()))
    cm = client(MGR)
    html = cm.get("/maintenance/approvals").get_data(as_text=True)
    ck("the comment is a textarea (Enter does not press Approve)",
       "ap-%d" % A1 in html and re.search(r'<textarea[^>]*name="comment"', html)
       and not re.search(r'<input[^>]*name="comment"', html))
    r = cm.post("/maintenance/approvals/%d/decide" % A1, data={"comment": "x", "_csrf": cm.tok}, follow_redirects=True)
    ck("a post without a decision explains itself", "Choose Approve, Return or Reject." in r.get_data(as_text=True)
       and untouched() == ("pending", 0), untouched())
    cj = client(MGR)      # its own session: its messages stay out of the checks below
    J1 = x("INSERT INTO mnt_eng_justifications (ejr_no, status, created_by, created_at, is_active) "
           "VALUES ('LM-EJR','submitted','someone','2026-01-01',1)")
    ejr = lambda: one("SELECT status FROM mnt_eng_justifications WHERE id=?", (J1,))["status"]         # noqa: E731
    cj.post("/maintenance/justifications/%d/decide" % J1, data={"note": "x", "_csrf": cj.tok})
    ck("an engineering report posted without a decision is not rejected", ejr() == "submitted", ejr())
    cj.post("/maintenance/justifications/%d/decide" % J1, data={"decision": "reject", "_csrf": cj.tok})
    ck("...and Reject still rejects", ejr() == "rejected", ejr())
    ck("approve still works", svc.decide_approval(A1, "approve", "", MGR) == (True, "") and untouched() == ("approved", 2))

    # ------------------------------------------------------------------
    print("\n(MNT-07) a second close or a late test changes nothing")
    M7 = machine("LM-7")
    T7 = ticket(M7, "resolved", production_stopped=1)
    x("UPDATE mnt_tickets SET cost=50 WHERE id=?", (T7,))
    meter = lambda: tuple(one("SELECT breakdowns, cost_to_date FROM mnt_machines WHERE id=?", (M7,)))      # noqa: E731
    first, second = svc.close_ticket(T7, MGR), svc.close_ticket(T7, MGR)
    ck("the machine is charged once", first == (True, "") and second == (False, "must_be_resolved")
       and meter() == (1, 50), (first, second, meter()))
    T7n = ticket(machine("LM-7N"), "testing")
    for bad in (None, "", "unknown"):
        got = svc.record_test(T7n, {"test_result": bad, "safety_check": "OK"}, MGR)
        ck("test result %r is refused, the ticket stays in testing" % (bad,), got == (False, "bad_test_result")
           and one("SELECT status FROM mnt_tickets WHERE id=?", (T7n,))["status"] == "testing", got)
    got = svc.record_test(T7, {"test_result": "Pass"}, MGR)
    ck("a late pass on a closed ticket is refused", got == (False, "wrong_status") and status(T7) == "closed",
       (got, status(T7)))
    T7b = ticket(machine("LM-7B"), "testing")
    x("UPDATE mnt_machines SET status='stopped' WHERE code='LM-7B'")
    from app.maintenance import machine_events as me
    real = svc.record_test
    svc.record_test = lambda *a, **k: (x("UPDATE mnt_tickets SET status='repair' WHERE id=?", (T7b,)), real(*a, **k))[1]
    try:
        got = me._resolve(T7b, MGR, {"id": one("SELECT id FROM mnt_machines WHERE code='LM-7B'")["id"]},
                          {"test_result": "Pass", "machine_running": "Yes"})
    finally:
        svc.record_test = real
    ck("Terminal: a ticket moved meanwhile gets a comment, the machine is not set running",
       got == (T7b, "comment") and status(T7b) == "repair"
       and one("SELECT status FROM mnt_machines WHERE code='LM-7B'")["status"] == "stopped"
       and one("SELECT COUNT(*) n FROM mnt_comments WHERE ticket_id=?", (T7b,))["n"] == 1, (got, status(T7b)))
    from app.routes import maintenance as rt
    real, rt._stale = rt._stale, lambda *a: None      # the ticket moves right after the route's own check
    try:
        cm.post("/maintenance/tickets/%d/test" % T7, data={"test_result": "Pass", "_csrf": cm.tok})
    finally:
        rt._stale = real
    with cm.session_transaction() as s:
        said = [m for _, m in s.pop("_flashes", [])]
    ck("the page says the ticket moved on", said == ["mt2a.wrong_status"] and status(T7) == "closed", said)

    # ------------------------------------------------------------------
    print("\n(MNT-08) confirming receipt never revives a finished ticket")
    S8 = spare("LM-S8", 10)
    received = lambda t: one("SELECT received_at FROM mnt_tickets WHERE id=?", (t,))["received_at"]        # noqa: E731
    T8 = ticket(status="parts_issued")
    R8 = request(T8, S8, "issued")
    ck("parts_issued -> repair", svc.confirm_receiving(R8, MGR) == (True, "") and status(T8) == "repair"
       and received(T8), status(T8))
    ck("a second confirm is refused", svc.confirm_receiving(R8, MGR) == (False, "not_issued"))
    for st in ("cancelled", "closed", "rejected", "resolved", "testing"):
        t = ticket(status=st)
        r = request(t, S8, "issued")
        got = svc.confirm_receiving(r, MGR)
        ck("a %s ticket stays %s, the receipt is still recorded" % (st, st),
           got == (True, "") and status(t) == st
           and one("SELECT status FROM mnt_requests WHERE id=?", (r,))["status"] == "received"
           and bool(received(t)) == (st in ("resolved", "testing")), (got, status(t), received(t)))
    t = ticket(status="parts_issued")
    r = request(t, S8, "issued")
    request(t, spare("LM-S8B", 1), "waiting_approval")
    svc.confirm_receiving(r, MGR)
    ck("another request still waits: the ticket waits with it", status(t) == "waiting_approval", status(t))

    # ------------------------------------------------------------------
    print("\n(MNT-02) a safety report is critical and rings as critical")
    from app.maintenance import machine_screen as ms
    code = x("INSERT INTO mnt_fault_codes (code,kind,grp,name_en,name_ar,name_tr,is_active) "
             "VALUES ('LM_SAFE','symptom','safety','Guard missing','x','x',1)")

    def seen(tid):
        t_ = one("SELECT * FROM mnt_tickets WHERE id=?", (tid,))
        hours = (svc._parse_dt(t_["resolution_due"]) - svc._parse_dt(t_["created_at"])).total_seconds() / 3600
        inbox = one("SELECT severity FROM mnt_notifications WHERE entity_type='ticket' AND entity_id=? "
                    "AND target_role='maintenance_manager'", (tid,))["severity"]
        bell = one("SELECT severity, title FROM notifications WHERE target_user='lm_mgr' AND link=?",
                   ("/maintenance/tickets/%d" % tid,))
        return t_["priority"], t_["severity"], t_["safety_impact"], round(hours), inbox, tuple(bell)

    urgent = ("critical", "critical", 1, 6, "critical", ("critical", "Safety fault - act now"))
    tid, err = ms.report_fault(machine("LM-2A"), code, False, "", [], REQ)
    ck("machine screen / sticker, machine still running", seen(tid) == urgent, (err, seen(tid)))
    cr = client(REQ)
    M2 = machine("LM-2B")
    r = cr.post("/maintenance/tickets/new", data={
        "machine_id": M2, "issue_category": "safety", "priority": "medium", "severity": "moderate",
        "description": "[Easy] Safety", "source": "easy", "_csrf": cr.tok})
    row = one("SELECT id FROM mnt_tickets WHERE machine_id=?", (M2,))
    ck("Easy Report's Safety tile", row and seen(row["id"]) == urgent, (r.status_code, row and seen(row["id"])))
    calm = ("medium", "moderate", 0, 24, "warning", ("warning", "New maintenance ticket"))
    tid = ticket(machine("LM-2C"), issue_category="mechanical")
    ck("a mechanical report stays medium", seen(tid) == calm, seen(tid))
    tid = ticket(machine("LM-2D"), issue_category="mechanical", safety_impact=True, priority="low")
    ck("a ticked safety box keeps the chosen priority but rings as critical",
       seen(tid)[0] == "low" and seen(tid)[4:] == urgent[4:], seen(tid))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
