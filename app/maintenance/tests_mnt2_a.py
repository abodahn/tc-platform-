# -*- coding: utf-8 -*-
"""
Lane A (ticket lifecycle + ticket page) - executable proof on a throwaway database.

Run:  python -m app.maintenance.tests_mnt2_a

  1. assign is a select of real technicians (by permission); free text / fake names refused
  2. stale or Back-button posts cannot move a ticket backwards (closed stays closed)
  3. reassign / hand over in any open status keeps the status, tells both technicians
  4. 'Take this job' for an unassigned ticket; a second taker is refused
  5. cancel: manager any open status, requester only while submitted; reason, duplicate-of,
     machine back to running only when no other open ticket, reservations released
  6. reject: reason to the requester, machine back to running, only from early statuses
  7. one test rule: the fixer cannot pass his own repair (page, POST, machine hand-back);
     the requester can confirm on the ticket page; 'pass and close' for managers
  8. close + reopen: reason required, only resolved/closed, previous assignee told and
     preselected, requester within reopen_window_days only
  9. Next-step banner, steps + times panel, Start/Pause from the page, spare_required way out
 10. parts selects limited, no hard-coded English, every mt2a.* key in en/ar/tr, CRLF
"""
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mnt2a_"))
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
from app.maintenance import services as svc                     # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"
ROOT = Path(__file__).resolve().parents[2]


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def q(sql, a=()):
    c = get_db()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def one(sql, a=()):
    rows = q(sql, a)
    return rows[0] if rows else None


def x(sql, a=()):
    c = get_db()
    try:
        cur = c.execute(sql, a)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def mkuser(username, role, full=None, lang="en"):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,?,?,?,1,?,'2026-01-01')",
      (username, generate_password_hash("x"), full if full is not None else "T " + username, role, lang))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def post(cl, path, data=None):
    d = dict(data or {})
    d["_csrf"] = cl.tok
    return cl.post(path, data=d)


def page(cl, tid):
    return cl.get("/maintenance/tickets/%d" % tid).get_data(as_text=True)


def st(tid):
    return one("SELECT status FROM mnt_tickets WHERE id=?", (tid,))["status"]


def tk(tid):
    return one("SELECT * FROM mnt_tickets WHERE id=?", (tid,))


def mstatus(mid):
    return one("SELECT status FROM mnt_machines WHERE id=?", (mid,))["status"]


def bells(user):
    return [r["message"] for r in q("SELECT message FROM notifications WHERE target_user=? ORDER BY id",
                                    (user["username"],))]


def machine(code):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,"
             "is_active,created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
             (code, "Test " + code, "Lockstitch", "Production", "Hall A", "L1", "medium", "running",
              datetime.now(timezone.utc).strftime(TS)))


def report(mid, user, stopped=True, dup=False):
    tid, err = svc.create_ticket({"machine_id": mid, "machine_code": "X", "description": "needle breaks",
                                  "production_stopped": stopped, "allow_duplicate": dup}, user)
    assert tid, err
    return tid


with app.app_context():
    MGR = mkuser("a2_mgr", "maintenance_manager", "Mona Manager")
    T1 = mkuser("a2_t1", "maintenance_technician", "Tarek One")
    T2 = mkuser("a2_t2", "maintenance_technician", "Tamer Two")
    FM = mkuser("a2_fm", "factory_manager", "Fady Factory")
    REQ = mkuser("a2_req", "maintenance_requester", "Rana Requester")
    SUP = mkuser("a2_sup", "production_supervisor", "Sami Super")
    VIEW = mkuser("a2_view", "finance_user", "Vera Viewer")
    AR = mkuser("a2_ar", "maintenance_technician", "Ahmed Arabic", lang="ar")
    cm, c1, c2, cf, cr, cs, cv = (client(u) for u in (MGR, T1, T2, FM, REQ, SUP, VIEW))
    M1, M2, M3 = machine("A2-001"), machine("A2-002"), machine("A2-003")

    print("\n(1) assign = a real technician from a select")
    A = report(M1, REQ)
    ck("report with production stopped -> machine stopped", mstatus(M1) == "stopped")
    b = page(cm, A)
    ck("assign field is a <select name=technician>", re.search(r'<select name="technician" required>', b) is not None)
    ck("technicians listed by permission (Tarek One, Tamer Two)", "Tarek One" in b and "Tamer Two" in b)
    ck("no free-text technician input, no 'Technician A'",
       '<input name="technician"' not in b and 'value="Technician A"' not in b)
    ck("non-technician (viewer) not offered", "Vera Viewer" not in b.split('name="technician"')[1].split("</select>")[0])
    post(cm, "/maintenance/tickets/%d/assign" % A, {"technician": "Nobody Real", "priority": "high"})
    ck("free-text name refused: still submitted, nobody assigned", st(A) == "submitted" and not tk(A)["assigned_to"])
    post(cm, "/maintenance/tickets/%d/assign" % A, {"technician": "Vera Viewer"})
    ck("a real user without maint_technician refused", st(A) == "submitted")
    ck("technician cannot assign (403)",
       post(c1, "/maintenance/tickets/%d/assign" % A, {"technician": "Tarek One"}).status_code == 403)
    post(cm, "/maintenance/tickets/%d/assign" % A, {"technician": "Tarek One", "priority": "high"})
    ck("valid pick -> assigned to Tarek One, work order no",
       st(A) == "assigned" and tk(A)["assigned_to"] == "Tarek One" and tk(A)["work_order_no"])
    ck("Tarek One got a bell", any(tk(A)["ticket_no"] in m for m in bells(T1)), bells(T1))

    print("\n(2) stale posts cannot move a ticket backwards")
    post(c1, "/maintenance/tickets/%d/repair" % A, {"action_performed": "x"})
    ck("repair from 'assigned' refused", st(A) == "assigned")
    post(cs, "/maintenance/tickets/%d/test" % A, {"test_result": "Pass"})
    ck("test from 'assigned' refused", st(A) == "assigned")
    post(cm, "/maintenance/tickets/%d/close" % A)
    ck("close from 'assigned' refused", st(A) == "assigned")
    post(c1, "/maintenance/tickets/%d/diagnosis" % A, {"fault_found": "needle bar", "root_cause": "mechanical"})
    ck("diagnosis -> repair", st(A) == "repair")
    post(c1, "/maintenance/tickets/%d/diagnosis" % A, {"fault_found": "again"})
    ck("second (stale) diagnosis does not move it", st(A) == "repair")
    post(cm, "/maintenance/tickets/%d/reject" % A, {"reason": "late reject"})
    ck("reject from 'repair' refused", st(A) == "repair")
    post(c1, "/maintenance/tickets/%d/repair" % A, {"action_performed": "replaced needle bar",
                                                   "final_notes": "oiled", "machine_running": "Yes"})
    ck("repair -> testing", st(A) == "testing")
    post(c1, "/maintenance/tickets/%d/repair" % A, {"action_performed": "double tap"})
    ck("double-tap repair keeps testing + first notes", st(A) == "testing" and tk(A)["action_performed"] == "replaced needle bar")

    print("\n(7) one test rule")
    b1 = page(c1, A)
    ck("the fixer sees no test form on the ticket page", "maintenance/tickets/%d/test" % A not in b1)
    ck("the fixer's POST /test -> 403", post(c1, "/maintenance/tickets/%d/test" % A, {"test_result": "Pass"}).status_code == 403)
    ck("still testing", st(A) == "testing")
    ck("the fixer is refused on the machine-screen hand-back (403)",
       post(c1, "/maintenance/m/A2-001/handback", {"ticket_id": A, "ok": "1"}).status_code == 403)
    br = page(cr, A)
    ck("the requester sees the two big buttons on the ticket page",
       'data-i18n="mt2a.works"' in br and 'data-i18n="mt2a.still_problem"' in br and 'data-i18n="m.view_only"' not in br)
    ck("banner: test step, the requester named, 'your turn' for him",
       'data-i18n="mt2a.next_test"' in br and "Rana Requester" in br and "mt2a.your_turn" in br)
    ck("viewer cannot test (403)", post(cv, "/maintenance/tickets/%d/test" % A, {"test_result": "Pass"}).status_code == 403)
    post(cr, "/maintenance/tickets/%d/test" % A, {"test_result": "Fail", "machine_running": "No"})
    ck("fail without a reason refused", st(A) == "testing")
    post(cr, "/maintenance/tickets/%d/test" % A, {"test_result": "Fail", "machine_running": "No", "test_reason": "still skips"})
    ck("requester 'still a problem' -> back to repair", st(A) == "repair")
    post(c1, "/maintenance/tickets/%d/repair" % A, {"action_performed": "timing fixed", "machine_running": "Yes"})
    b2 = page(c2, A)
    ck("another technician (not the fixer) may test", "maintenance/tickets/%d/test" % A in b2)
    post(cr, "/maintenance/tickets/%d/test" % A, {"test_result": "Pass", "safety_check": "OK", "machine_running": "Yes"})
    ck("requester 'works' -> resolved, machine shows running before the close", st(A) == "resolved" and mstatus(M1) == "running")
    post(cr, "/maintenance/tickets/%d/test" % A, {"test_result": "Fail", "test_reason": "stale"})
    ck("stale test post on resolved does nothing", st(A) == "resolved")
    bm = page(cm, A)
    ck("manager sees Close ticket + reopen; close hint translated",
       "maintenance/tickets/%d/close" % A in bm and 'data-i18n="mt2a.close_hint"' in bm and "mt2a.reopen_q" in bm)
    post(cm, "/maintenance/tickets/%d/close" % A)
    ck("close -> closed, machine running", st(A) == "closed" and mstatus(M1) == "running")
    closed_at = tk(A)["closed_at"]
    for path, data, who in (("repair", {"action_performed": "x"}, c1), ("test", {"test_result": "Pass"}, cs),
                            ("assign", {"technician": "Tamer Two"}, cm), ("diagnosis", {"fault_found": "x"}, c1),
                            ("reject", {"reason": "x"}, cm), ("close", {}, cm), ("cancel", {"reason": "x"}, cm),
                            ("request-parts", {"spare_id": "", "qty": ""}, c1)):
        post(who, "/maintenance/tickets/%d/%s" % (A, path), data)
    ck("every stale action on a CLOSED ticket left it closed (closed_at unchanged)",
       st(A) == "closed" and tk(A)["closed_at"] == closed_at and tk(A)["assigned_to"] == "Tarek One")
    ck("review_assign service refuses a closed ticket",
       svc.review_assign(A, "Tamer Two", None, None, None, MGR) == (False, "wrong_status"))
    ck("only one close in the audit", one("SELECT COUNT(*) n FROM mnt_audit WHERE entity_id=? AND entity_type='ticket' "
                                          "AND action='ticket_close'", (A,))["n"] == 1)

    print("\n(8) reopen")
    post(cm, "/maintenance/tickets/%d/reopen" % A, {"reason": ""})
    ck("reopen without a reason refused", st(A) == "closed")
    n1 = len(bells(T1))
    post(cm, "/maintenance/tickets/%d/reopen" % A, {"reason": "skips again after 1 hour"})
    ck("manager reopen with reason -> reopened", st(A) == "reopened")
    ck("previous technician told", len(bells(T1)) > n1 and "skips again" in bells(T1)[-1], bells(T1)[-1:])
    ck("reason kept in the audit", one("SELECT comment FROM mnt_audit WHERE entity_id=? AND action='ticket_reopen'",
                                       (A,))["comment"] == "skips again after 1 hour")
    bm = page(cm, A)
    ck("assign select preselects the previous technician",
       re.search(r'<option value="Tarek One" selected>', bm) is not None)
    ck("reopen reason shown on the page", "skips again after 1 hour" in bm)
    post(cm, "/maintenance/tickets/%d/reopen" % A, {"reason": "double"})
    ck("reopen of a reopened ticket refused", st(A) == "reopened" and
       one("SELECT COUNT(*) n FROM mnt_audit WHERE entity_id=? AND action='ticket_reopen'", (A,))["n"] == 1)
    ck("reopen service refuses a non-repaired ticket", svc.reopen_ticket(A, MGR, reason="x") == (False, "wrong_status"))

    print("\n(5) cancel")
    B = report(M2, REQ)
    ck("viewer (not requester) cannot cancel (403)",
       post(cv, "/maintenance/tickets/%d/cancel" % B, {"reason": "x"}).status_code == 403)
    br = page(cr, B)
    ck("requester sees 'Cancel my report' while submitted", "mt2a.cancel_mine" in br)
    post(cr, "/maintenance/tickets/%d/cancel" % B, {"reason": ""})
    ck("cancel without a reason refused", st(B) == "submitted")
    post(cr, "/maintenance/tickets/%d/cancel" % B, {"reason": "wrong machine"})
    ck("requester cancels own submitted report; machine back to running",
       st(B) == "cancelled" and mstatus(M2) == "running")
    ck("cancel reason on the page", "wrong machine" in page(cr, B) and "mt2a.next_cancelled" in page(cr, B))
    post(cm, "/maintenance/tickets/%d/reopen" % B, {"reason": "x"})
    ck("a cancelled ticket cannot be reopened", st(B) == "cancelled")
    C2 = report(M2, REQ)
    post(cm, "/maintenance/tickets/%d/assign" % C2, {"technician": "Tamer Two"})
    ck("requester cannot cancel once assigned (403)",
       post(cr, "/maintenance/tickets/%d/cancel" % C2, {"reason": "x"}).status_code in (302, 403) and st(C2) == "assigned")
    D2 = report(M2, REQ, dup=True)
    post(cm, "/maintenance/tickets/%d/cancel" % D2, {"reason": "same fault", "duplicate_of": "MNT-1999-999999"})
    ck("unknown duplicate-of refused", st(D2) == "submitted")
    post(cm, "/maintenance/tickets/%d/cancel" % D2, {"reason": "same fault", "duplicate_of": str(D2)})
    ck("duplicate of itself refused", st(D2) == "submitted")
    post(cm, "/maintenance/tickets/%d/cancel" % D2, {"reason": "same fault", "duplicate_of": tk(C2)["ticket_no"].lower()})
    ck("manager cancels a duplicate (ticket no., any case)", st(D2) == "cancelled" and
       one("SELECT old_value FROM mnt_audit WHERE entity_id=? AND action='ticket_cancel'", (D2,))["old_value"]
       == tk(C2)["ticket_no"])
    ck("machine stays stopped: the other ticket is still open", mstatus(M2) == "stopped")
    # reservations: an approved, unissued request keeps stock reserved until the ticket is cancelled
    sp = x("INSERT INTO mnt_spare_parts (code,name,stock_qty,reserved_qty,uom,is_active,created_at) "
           "VALUES ('A2-SP','belt',5,2,'pcs',1,'2026-01-01')")
    rq = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) VALUES ('SPR-A2',?, 'approved','2026-01-01')",
           (C2,))
    x("INSERT INTO mnt_request_items (request_id,spare_id,qty_requested,qty_approved) VALUES (?,?,2,2)", (rq, sp))
    x("UPDATE mnt_tickets SET status='repair' WHERE id=?", (C2,))
    n2 = len(bells(T2))
    post(cm, "/maintenance/tickets/%d/cancel" % C2, {"reason": "machine scrapped"})
    ck("manager cancels mid-repair", st(C2) == "cancelled")
    ck("reservation released + request cancelled",
       one("SELECT reserved_qty r FROM mnt_spare_parts WHERE id=?", (sp,))["r"] == 0
       and one("SELECT status FROM mnt_requests WHERE id=?", (rq,))["status"] == "cancelled")
    ck("machine back to running (no other open ticket)", mstatus(M2) == "running")
    ck("assignee + requester told", len(bells(T2)) > n2 and any("machine scrapped" in m for m in bells(REQ)))

    print("\n(6) reject")
    E = report(M3, REQ)
    post(cm, "/maintenance/tickets/%d/reject" % E, {"reason": ""})
    ck("reject without a reason refused", st(E) == "submitted")
    post(cm, "/maintenance/tickets/%d/reject" % E, {"reason": "not a fault, operator error"})
    ck("rejected, machine back to running", st(E) == "rejected" and mstatus(M3) == "running")
    ck("requester told with the reason", any("operator error" in m for m in bells(REQ)), bells(REQ)[-1:])
    be = page(cr, E)
    ck("reason + translated badge on the page", "operator error" in be and 'data-i18n="mx.rejected"' in be)

    print("\n(3)(4) reassign / take")
    F = report(M3, REQ)
    bt = page(c2, F)
    ck("technician sees 'Take this job' on an unassigned ticket", "mt2a.take" in bt)
    post(c2, "/maintenance/tickets/%d/take" % F)
    ck("take -> assigned to me", st(F) == "assigned" and tk(F)["assigned_to"] == "Tamer Two")
    post(c1, "/maintenance/tickets/%d/take" % F)
    ck("second taker refused", tk(F)["assigned_to"] == "Tamer Two")
    ck("viewer cannot take (403)", post(cv, "/maintenance/tickets/%d/take" % F).status_code == 403)
    post(c2, "/maintenance/tickets/%d/work" % F, {"action": "start"})
    ck("Start work from the page -> repair + labour session open", st(F) == "repair" and
       one("SELECT COUNT(*) n FROM mnt_labour WHERE ticket_id=? AND ended_at IS NULL", (F,))["n"] == 1)
    ck("page then offers Pause", "mt2a.pause" in page(c2, F))
    post(c2, "/maintenance/tickets/%d/work" % F, {"action": "pause"})
    ck("Pause ends the session", one("SELECT COUNT(*) n FROM mnt_labour WHERE ticket_id=? AND ended_at IS NULL",
                                     (F,))["n"] == 0)
    bf = page(cf, F)
    ck("factory manager (manage, no technician) gets reassign + cancel, not 'no action'",
       "mt2a.reassign" in bf and "mt2a.cancel_q" in bf and 'data-i18n="m.view_only"' not in bf)
    n1, n2 = len(bells(T1)), len(bells(T2))
    post(cf, "/maintenance/tickets/%d/assign" % F, {"technician": "Tarek One"})
    ck("reassign mid-repair keeps 'repair', changes the technician",
       st(F) == "repair" and tk(F)["assigned_to"] == "Tarek One")
    ck("audit ticket_reassign old -> new", one("SELECT old_value o, new_value n FROM mnt_audit WHERE entity_id=? AND "
                                               "action='ticket_reassign'", (F,)) is not None)
    ck("new and old technician both told", len(bells(T1)) > n1 and len(bells(T2)) > n2)
    ck("assignee shown as 'not yours' to another technician", "mt2a.not_yours" in page(c2, F))
    # spare_required way out
    x("UPDATE mnt_tickets SET status='spare_required' WHERE id=?", (F,))
    bs = page(c1, F)
    ck("spare_required: Start work + hint offered", "mt2a.no_parts_hint" in bs and "mt2a.start" in bs)
    post(c1, "/maintenance/tickets/%d/work" % F, {"action": "start"})
    ck("spare_required -> repair without parts", st(F) == "repair")
    post(c1, "/maintenance/tickets/%d/work" % F, {"action": "pause"})

    print("\n(7b) manager 'pass and close'")
    post(c1, "/maintenance/tickets/%d/work" % F, {"action": "start"})   # timer left running
    post(c1, "/maintenance/tickets/%d/repair" % F, {"action_performed": "belt", "machine_running": "Yes"})
    ck("Complete repair on the page stops the timer (as the machine screen does)",
       st(F) == "testing" and one("SELECT COUNT(*) n FROM mnt_labour WHERE ticket_id=? AND ended_at IS NULL",
                                  (F,))["n"] == 0)
    bm = page(cm, F)
    ck("manager sees 'Passed - record and close'", "mt2a.pass_close" in bm)
    post(cm, "/maintenance/tickets/%d/test" % F, {"test_result": "Pass", "safety_check": "OK",
                                                 "machine_running": "Yes", "close": "1"})
    ck("pass and close -> closed in one step", st(F) == "closed")
    T1F = tk(F)
    bt = page(cm, F)
    ck("steps panel: reported/assigned/repair/closed with times",
       all(k in bt for k in ("mt2a.st_reported", "mt2a.st_assigned", "mt2a.st_repaired", "mt2a.st_closed")))
    ck("repair notes + test result shown", "belt" in bt and 'data-i18n="mt2a.pass"' in bt)
    ck("times shown in Cairo time (CLT)", "CLT" in bt)

    print("\n(8b) requester reopen window")
    ck("requester sees reopen within the window", "mt2a.reopen_q" in page(cr, F))
    old = (datetime.now(timezone.utc) - timedelta(days=30)).strftime(TS)
    x("UPDATE mnt_tickets SET closed_at=? WHERE id=?", (old, F))
    ck("outside the window: no reopen offered", "mt2a.reopen_q" not in page(cr, F))
    ck("outside the window: POST 403",
       post(cr, "/maintenance/tickets/%d/reopen" % F, {"reason": "again"}).status_code == 403 and st(F) == "closed")
    x("UPDATE mnt_tickets SET closed_at=? WHERE id=?", (T1F["closed_at"], F))
    post(cr, "/maintenance/tickets/%d/reopen" % F, {"reason": "broke again"})
    ck("requester reopens inside the window", st(F) == "reopened")
    ck("viewer cannot reopen", post(cv, "/maintenance/tickets/%d/reopen" % F, {"reason": "x"}).status_code == 403)

    print("\n(9) banner")
    G = report(M3, REQ, dup=True)
    bg = page(cm, G)
    ck("banner at top: next step = manager must assign, manager named",
       'id="m2Next"' in bg and "mt2a.next_assign" in bg and "Mona Manager" in bg and "mt2a.your_turn" in bg)
    ck("machine screen link on the page", "/maintenance/m/" in bg and "mt2a.open_machine" in bg)
    post(cm, "/maintenance/tickets/%d/assign" % G, {"technician": "Tarek One"})
    bg = page(c1, G)
    ck("assigned: technician named, his turn", "mt2a.next_start" in bg and "Tarek One" in bg and "mt2a.your_turn" in bg)

    print("\n(10) page weight + language")
    for i in range(80):
        x("INSERT INTO mnt_spare_parts (code,name,stock_qty,uom,is_active,created_at) VALUES (?,?,1,'pcs',1,'2026-01-01')",
          ("ZZ%03d" % i, "part %d" % i))
    x("UPDATE mnt_tickets SET status='spare_required' WHERE id=?", (G,))
    bp_ = page(c1, G)
    n_opt = len(re.findall(r'<option value="\d+"[^>]*>[A-Z0-9-]+ · ', bp_))
    ck("parts selects render at most 25 parts each (4 selects)", 0 < n_opt <= 100, n_opt)
    ck("parts selects keep remote search", 'data-src="/api/lookup/spares"' in bp_)
    x("UPDATE mnt_tickets SET status='repair' WHERE id=?", (G,))
    br_ = page(c1, G)
    ck("repair form: option values kept, labels translated",
       '<option value="Yes" data-i18n="mt2a.yes">' in br_ and 'data-i18n="mt2a.old_part_returned"' in br_
       and 'data-i18n="mt2a.final_notes"' in br_)
    src = (ROOT / "app/templates/maintenance/ticket_detail.html").read_text(encoding="utf-8")
    for s_ in (">Old part returned</label>", "<label>Final notes</label>", "Confirm closure.", "Awaiting approval / storekeeper",
               "Parts issued — technician", "<option>Pass</option>", "<option>Yes</option>", "'Yes' if", "Technician A",
               'class="badge b-critical">Rejected'):
        ck("no hard-coded English: %s" % s_, s_ not in src)
    ca = client(AR)
    ck("Arabic user: page renders RTL", 'dir="rtl"' in ca.get("/maintenance/tickets/%d" % G).get_data(as_text=True))

    print("\n(11) review round: cancel side effects, test rule, times, hand-over timer")

    def flashes(cl):
        with cl.session_transaction() as s_:
            return [m for _, m in s_.pop("_flashes", [])]

    M4 = machine("A2-004")
    # cancel in waiting_approval: the pending request and its rungs are cancelled, approving later refused
    H = report(M4, REQ, dup=True)
    x("UPDATE mnt_tickets SET status='waiting_approval', assigned_to='Tarek One' WHERE id=?", (H,))
    rq2 = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) "
            "VALUES ('SPR-A2b',?,'waiting_approval','2026-01-01')", (H,))
    rq3 = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) "
            "VALUES ('SPR-A2c',?,'returned','2026-01-01')", (H,))
    ap2 = x("INSERT INTO mnt_approvals (request_id,level,approver_role,status,created_at) "
            "VALUES (?,1,'maintenance_manager','pending','2026-01-01')", (rq2,))
    post(cm, "/maintenance/tickets/%d/cancel" % H, {"reason": "wrong machine"})
    ck("manager cancels in waiting_approval", st(H) == "cancelled")
    ck("pending + returned requests cancelled with the ticket",
       one("SELECT status FROM mnt_requests WHERE id=?", (rq2,))["status"] == "cancelled"
       and one("SELECT status FROM mnt_requests WHERE id=?", (rq3,))["status"] == "cancelled")
    ck("its pending approval rung cancelled (leaves the approvers' queue)",
       one("SELECT status FROM mnt_approvals WHERE id=?", (ap2,))["status"] == "cancelled")
    ok_, msg_ = svc.decide_approval(ap2, "approve", "", MGR, is_admin=True)
    ck("approving it later is refused; the ticket stays cancelled",
       not ok_ and st(H) == "cancelled", (ok_, msg_, st(H)))
    # old data: a cancelled ticket whose request was left waiting before this fix
    rq4 = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) "
            "VALUES ('SPR-A2d',?,'waiting_approval','2026-01-01')", (H,))
    ap4 = x("INSERT INTO mnt_approvals (request_id,level,approver_role,status,created_at) "
            "VALUES (?,1,'maintenance_manager','pending','2026-01-01')", (rq4,))
    ok_, msg_ = svc.decide_approval(ap4, "approve", "", MGR, is_admin=True)
    ck("decide_approval refuses any request of a cancelled ticket (stale rows)",
       not ok_ and msg_ == "request_closed" and st(H) == "cancelled"
       and one("SELECT status FROM mnt_approvals WHERE id=?", (ap4,))["status"] == "pending", (ok_, msg_))

    # parts still with the technician: cancel refused until they are returned
    I = report(M4, REQ, dup=True)
    x("UPDATE mnt_tickets SET status='parts_issued', assigned_to='Tarek One' WHERE id=?", (I,))
    sp2 = x("INSERT INTO mnt_spare_parts (code,name,stock_qty,reserved_qty,uom,is_active,created_at) "
            "VALUES ('A2-SP2','bobbin',5,0,'pcs',1,'2026-01-01')")
    x("INSERT INTO mnt_stock_movements (spare_id,type,qty,ticket_id,created_at) VALUES (?,'issue',-2,?,'2026-01-01')",
      (sp2, I))
    flashes(cm)
    post(cm, "/maintenance/tickets/%d/cancel" % I, {"reason": "not needed"})
    ck("parts out: cancel refused, status kept, 'return the parts first' shown",
       st(I) == "parts_issued" and "mt2a.parts_out" in flashes(cm))
    x("INSERT INTO mnt_stock_movements (spare_id,type,qty,ticket_id,created_at) VALUES (?,'return',2,?,'2026-01-02')",
      (sp2, I))
    post(cm, "/maintenance/tickets/%d/cancel" % I, {"reason": "not needed"})
    ck("after the parts are returned the cancel goes through", st(I) == "cancelled")

    # duplicate-of: a long number is 'not found', never a crash
    J = report(M4, REQ, dup=True)
    ok_, msg_ = svc.cancel_ticket(J, "dup", "99999999999", MGR)
    ck("duplicate_of 99999999999 -> dup_not_found (no int overflow)", not ok_ and msg_ == "dup_not_found", msg_)
    r_ = post(cm, "/maintenance/tickets/%d/cancel" % J, {"reason": "dup", "duplicate_of": "99999999999"})
    ck("same via the page: redirect, not a 500", r_.status_code == 302 and st(J) != "cancelled", r_.status_code)
    flashes(cm)
    post(cm, "/maintenance/tickets/%d/cancel" % J, {"reason": "   "})
    ck("blank reason: translated key flashed, never the raw code",
       flashes(cm) == ["mt2a.reason_required"] and st(J) != "cancelled")

    # a technician who reported the fault himself and fixed it may not pass it
    K = report(M4, T2, dup=True)
    post(cm, "/maintenance/tickets/%d/assign" % K, {"technician": "Tamer Two"})
    post(c2, "/maintenance/tickets/%d/diagnosis" % K, {"fault_found": "loose belt"})
    post(c2, "/maintenance/tickets/%d/repair" % K, {"action_performed": "belt tightened", "machine_running": "Yes"})
    ck("self-reported job reached testing", st(K) == "testing")
    ck("reporter-fixer gets no test form", "maintenance/tickets/%d/test" % K not in page(c2, K))
    ck("reporter-fixer POST /test -> 403",
       post(c2, "/maintenance/tickets/%d/test" % K, {"test_result": "Pass"}).status_code == 403 and st(K) == "testing")
    ck("reporter-fixer refused on the machine-screen hand-back",
       post(c2, "/maintenance/m/A2-004/handback", {"ticket_id": K, "ok": "1"}).status_code == 403 and st(K) == "testing")
    ck("another technician may test it", "maintenance/tickets/%d/test" % K in page(c1, K))

    # reopened ticket: 'time since report' keeps running, not frozen at the old close
    L = report(M4, REQ, dup=True)
    three = (datetime.now(timezone.utc) - timedelta(days=3)).strftime(TS)
    two = (datetime.now(timezone.utc) - timedelta(days=2)).strftime(TS)
    x("UPDATE mnt_tickets SET status='reopened', created_at=?, closed_at=?, reopened_at=? WHERE id=?",
      (three, two, two, L))
    bl = page(cm, L)
    ck("reopened: elapsed counts to now (3 d), not to the old close (1 d)",
       re.search(r'mt2a.elapsed">Time since report</div><b>3 <span', bl) is not None)
    x("UPDATE mnt_tickets SET status='closed' WHERE id=?", (L,))
    ck("closed: elapsed stops at the close (1 d)",
       re.search(r'mt2a.elapsed">Time since report</div><b>1 <span', page(cm, L)) is not None)

    # hand-over mid-repair ends the old technician's timer
    N = report(M4, REQ, dup=True)
    post(cm, "/maintenance/tickets/%d/assign" % N, {"technician": "Tarek One"})
    post(c1, "/maintenance/tickets/%d/work" % N, {"action": "start"})
    ck("Tarek's session open", one("SELECT COUNT(*) n FROM mnt_labour WHERE ticket_id=? AND user_id=? "
                                   "AND ended_at IS NULL", (N, T1["id"]))["n"] == 1)
    post(cm, "/maintenance/tickets/%d/assign" % N, {"technician": "Tamer Two"})
    ck("hand-over ends the old technician's session (reason handover)",
       one("SELECT COUNT(*) n FROM mnt_labour WHERE ticket_id=? AND user_id=? AND ended_at IS NULL",
           (N, T1["id"]))["n"] == 0
       and one("SELECT end_reason FROM mnt_labour WHERE ticket_id=? AND user_id=?", (N, T1["id"]))["end_reason"]
       == "handover")
    post(cm, "/maintenance/tickets/%d/assign" % N, {"technician": "Tamer Two", "priority": "high"})
    ck("re-saving the same technician is not a hand-over", tk(N)["assigned_to"] == "Tamer Two")

I18N = ROOT / "app" / "static" / "i18n"
raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
dicts = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
used = set()
for p in ("templates/maintenance/ticket_detail.html", "routes/maintenance.py"):
    used |= set(re.findall(r"\bmt2a\.[a-z_]+", (ROOT / "app" / p).read_text(encoding="utf-8")))
used |= {"mt2a." + c for c in ("wrong_status", "ticket_not_found", "bad_ticket_id", "no_session", "dup_not_found",
                                  "parts_out", "reason_required")}
missing = sorted(k for k in used for lg in dicts if k not in dicts[lg])
ck("every mt2a.* key used is in en, ar and tr", not missing, missing[:8])
ck("Arabic mt2a.* are Arabic script",
   all(re.search(r"[؀-ۿ]", v) for k, v in dicts["ar"].items() if k.startswith("mt2a.")))
ck("i18n files still CRLF", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))

print(f"\nPASS {len(PASS)} FAIL {len(FAIL)}")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
