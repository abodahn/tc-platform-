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
    ck("approve still works", svc.decide_approval(A1, "approve", "", MGR) == (True, "") and untouched() == ("approved", 2))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
