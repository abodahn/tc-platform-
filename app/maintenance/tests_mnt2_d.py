# -*- coding: utf-8 -*-
"""
Maintenance fix lane D (parts, store, approvals, PM) — executable proof, throwaway database.

Run:  python -m app.maintenance.tests_mnt2_d

  1. ladder: a rung whose role nobody holds (no factory_manager) goes to the fallback
     approver; an old orphan rung can be signed by it; a storekeeper still cannot.
  2. approvals center: next rung only, only rungs the viewer may sign; reason, ticket link,
     value hidden from price-blind roles.
  3. technician notices: approved / not in stock / issued / returned / rejected reach the
     technician by name, not the worker who reported the fault; return needs a question
     and moves the ticket to spare_required.
  4. cancel a request: who may, what it releases, ticket status; double cancel; 403.
  5. close / reject cancels leftover requests (reservations released, rungs cancelled);
     a closed ticket takes no new request; the most blocking request decides the status.
  6. unused parts back after close: technician may, within 7 days, machine cost corrected,
     the store gets a bell; after the window refused.
  7. requests center: tabs, receiver required, linked PR shown.
  8. PM: double generate makes one order (id-based number, audit, assignee bell);
     pm_generate_due idempotent; completion needs notes, writes the checklist results.
  9. stalled-parts reminder once; scheduler runs the sweep.
 10. the ticket-page include renders status / PR / cancel by permission.
 11. every mt2d.* key in en/ar/tr (Arabic script, CRLF), every new notice translated.
 12. review round: the ticket page shows the include; approve / issue / receive keep the
     ticket on its most blocking request (an out-of-stock one resumes on receipt); a cancel
     that lands mid-approval wins; only the ticket's own technician returns parts; the
     requests list works out "may cancel" without per-row queries; no backlog burst on the
     first tick; PR links only with proc_view; system timeline lines in ar/tr.
"""
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mnt2d_"))
os.chdir(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                                   # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from flask import g, render_template_string                     # noqa: E402
from app import create_app                                      # noqa: E402
from app.db import get_db                                       # noqa: E402
from app.maintenance import services as svc                     # noqa: E402
from app.maintenance import parts_flow as pf                    # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"
ROOT = Path(__file__).resolve().parents[2]


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def ago(hours=0, days=0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours, days=days)).strftime(TS)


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


def mkuser(username, role, full=None, extra=None):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "extra_perms, created_at) VALUES (?,?,?,?,1,'en',?,'2026-01-01')",
      (username, generate_password_hash("x"), full or ("T " + username), role, extra))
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


def post(cl, url, data=None):
    d = dict(data or {})
    d["_csrf"] = cl.tok
    return cl.post(url, data=d)


def bells(user, title):
    return q("SELECT * FROM notifications WHERE target_user=? AND title=? ORDER BY id",
             (user["username"], title))


def spare(code, stock, crit="medium", cost=10.0):
    return x("INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,reorder_level,avg_cost,"
             "criticality,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
             (code, "Part " + code, "other", "pcs", stock, 0, cost, crit, ago()))


def machine(code):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,"
             "is_active,created_at,cost_to_date,breakdowns,total_downtime_min) "
             "VALUES (?,?,?,?,?,?,?,?,1,?,0,0,0)",
             (code, "Test " + code, "Lockstitch", "Production", "Hall D", "L4", "medium", "running", ago()))


def ticket(mid, code, requester, tech):
    tid, err = svc.create_ticket({"machine_id": mid, "machine_code": code, "description": "broken",
                                  "allow_duplicate": True}, requester)
    svc.review_assign(tid, tech["full_name"], None, None, None, MGR)
    svc.add_diagnosis(tid, {"fault_found": "worn", "spare_needed": True}, tech)
    return tid


def status(tid):
    return one("SELECT status FROM mnt_tickets WHERE id=?", (tid,))["status"]


def rstatus(rid):
    return one("SELECT status FROM mnt_requests WHERE id=?", (rid,))["status"]


def rungs(rid):
    return q("SELECT * FROM mnt_approvals WHERE request_id=? ORDER BY level", (rid,))


def reserved(sid):
    return one("SELECT reserved_qty FROM mnt_spare_parts WHERE id=?", (sid,))["reserved_qty"] or 0


with app.app_context():
    # no stray factory managers / approvers from the seed: the fallback must be provable
    x("UPDATE users SET is_active=0 WHERE role IN ('factory_manager','maintenance_manager','storekeeper',"
      "'production_manager') AND username NOT LIKE 'd_%'")
    MGR = mkuser("d_mgr", "maintenance_manager", "Dina Manager")
    TECH = mkuser("d_tech", "maintenance_technician", "Tarek Tech")
    TECH2 = mkuser("d_tech2", "maintenance_technician", "Omar Other")
    STORE = mkuser("d_store", "storekeeper", "Sara Store")
    VIEW = mkuser("d_view", "finance_user", "Vera View")
    REQ = mkuser("d_req", "production_supervisor", "Rami Requester")
    SKADM = mkuser("d_skadm", "storekeeper", "Sami Storeadmin", extra='["maint_admin"]')
    M1 = machine("D-001")
    NORMAL = spare("D-SP-N", 50)
    CRIT = spare("D-SP-C", 50, crit="critical", cost=500)
    SHORT = spare("D-SP-S", 0)

    print("\n(1) ladder fallback")
    t1 = ticket(M1, "D-001", REQ, TECH)
    r1, err = svc.create_request(t1, [{"spare_id": CRIT, "qty": 1}], "bearing seized", "urgent", TECH)
    ck("critical request created", r1 and not err, err)
    ck("no factory_manager user -> one rung for the maintenance manager, not a dead rung",
       [a["approver_role"] for a in rungs(r1)] == ["maintenance_manager"], [a["approver_role"] for a in rungs(r1)])
    FACT = mkuser("d_fact", "factory_manager", "Fady Factory")
    t1b = ticket(M1, "D-001", REQ, TECH)
    r1b, _ = svc.create_request(t1b, [{"spare_id": CRIT, "qty": 1}], "second", "normal", TECH)
    ck("with a factory_manager user the critical ladder keeps both rungs",
       [a["approver_role"] for a in rungs(r1b)] == ["maintenance_manager", "factory_manager"])
    x("UPDATE users SET is_active=0 WHERE username='d_fact'")
    # an old orphan rung (made before the fallback existed)
    a1, a2 = rungs(r1b)
    ok1 = svc.decide_approval(a1["id"], "approve", "ok", MGR)
    ck("L1 signed by its role", ok1 == (True, ""), ok1)
    ck("storekeeper cannot sign the orphan factory rung", svc.decide_approval(a2["id"], "approve", "", STORE)
       == (False, "wrong_role"))
    ck("the fallback approver (maintenance manager) signs the orphan rung",
       svc.decide_approval(a2["id"], "approve", "", MGR) == (True, ""))
    ck("fully approved -> approved_issue", rstatus(r1b) == "approved" and status(t1b) == "approved_issue")

    print("\n(2) approvals center")
    FACT2 = mkuser("d_fact2", "factory_manager", "Fatma Factory")
    t2 = ticket(M1, "D-001", REQ, TECH)
    r2, _ = svc.create_request(t2, [{"spare_id": CRIT, "qty": 2}], "REASON-XYZ", "urgent", TECH)
    a21, a22 = rungs(r2)
    cm, cf, cs, csa = client(MGR), client(FACT2), client(STORE), client(SKADM)
    page = cm.get("/maintenance/approvals").get_data(as_text=True)
    ck("manager sees L1 with reason, ticket link and value",
       'id="ap-%d"' % a21["id"] in page and "REASON-XYZ" in page
       and "/maintenance/tickets/%d" % t2 in page and "1000.00" in page)
    ck("manager does not see L2 (not his role, not his turn)", 'id="ap-%d"' % a22["id"] not in page)
    pf_ = cf.get("/maintenance/approvals").get_data(as_text=True)
    ck("factory manager sees nothing before L1 is signed", 'id="ap-%d"' % a22["id"] not in pf_)
    ck("storekeeper (approve perm, no rung) sees no cards",
       'id="ap-' not in cs.get("/maintenance/approvals").get_data(as_text=True))
    svc.decide_approval(a21["id"], "approve", "", MGR)
    ck("factory manager sees L2 after L1", 'id="ap-%d"' % a22["id"] in cf.get("/maintenance/approvals").get_data(as_text=True))
    pa = csa.get("/maintenance/approvals").get_data(as_text=True)
    ck("maint_admin sees every next rung", 'id="ap-%d"' % a22["id"] in pa)
    ck("price-blind role sees no value / unit cost", "mt2d.est_value" not in pa and "mt2d.unit_cost" not in pa
       and "1000.00" not in pa)
    ck("viewer without maint_approve -> 403", client(VIEW).get("/maintenance/approvals").status_code == 403)
    svc.decide_approval(a22["id"], "approve", "", FACT2)

    print("\n(3) technician notices")
    t3 = ticket(M1, "D-001", REQ, TECH2)          # assigned to TECH2, TECH raises the request
    r3, _ = svc.create_request(t3, [{"spare_id": NORMAL, "qty": 1}], "belt", "normal", TECH)
    ck("return without a question refused", svc.decide_approval(rungs(r3)[0]["id"], "return", "  ", MGR)
       == (False, "reason_required"))
    ck("return ok", svc.decide_approval(rungs(r3)[0]["id"], "return", "which size?", MGR) == (True, ""))
    ck("returned -> ticket waits on the technician (spare_required)", status(t3) == "spare_required")
    ck("technician who raised it told, with the question",
       any("which size?" in n["message"] for n in bells(TECH, "Spare request returned")))
    ck("assigned technician told too", bells(TECH2, "Spare request returned"))
    ck("the worker who reported it is NOT told about the return", not bells(REQ, "Spare request returned"))
    ok = svc.resubmit_request(r3, [{"spare_id": NORMAL, "qty": 1}], "size 5", TECH)
    ck("resubmit -> waiting_approval again", ok == (True, "") and status(t3) == "waiting_approval")
    svc.decide_approval([a for a in rungs(r3) if a["status"] == "pending"][0]["id"], "approve", "", MGR)
    ck("approved -> technician told", bells(TECH, "Spare request approved") and bells(TECH2, "Spare request approved"))
    ck("approved -> requester not told (it was the line leader before)", not bells(REQ, "Spare request approved"))
    ok = svc.issue_parts(r3, "Tarek Tech", STORE)
    ck("issued", ok == (True, "") and status(t3) == "parts_issued")
    iss = bells(TECH2, "Spare parts issued")
    ck("issued -> assigned technician bell links to the ticket",
       iss and iss[-1]["link"] == "/maintenance/tickets/%d" % t3, [dict(i) for i in iss])
    t3b = ticket(M1, "D-001", REQ, TECH2)
    r3b, _ = svc.create_request(t3b, [{"spare_id": SHORT, "qty": 1}], "none", "normal", TECH)
    ck("not in stock -> technician told", rstatus(r3b) == "out_of_stock" and bells(TECH2, "Spare part not in stock"))
    t3c = ticket(M1, "D-001", REQ, TECH2)
    r3c, _ = svc.create_request(t3c, [{"spare_id": NORMAL, "qty": 1}], "x", "normal", TECH)
    svc.decide_approval(rungs(r3c)[0]["id"], "reject", "not needed", MGR)
    ck("rejected -> assigned technician told", bells(TECH2, "Spare request rejected"))

    print("\n(4) cancel a spare request")
    t4 = ticket(M1, "D-001", REQ, TECH)
    r4, _ = svc.create_request(t4, [{"spare_id": NORMAL, "qty": 2}], "x", "normal", TECH)
    ct, ct2, cv = client(TECH), client(TECH2), client(VIEW)
    ck("viewer cannot cancel (403)", post(cv, "/maintenance/requests/%d/cancel" % r4).status_code == 403)
    post(ct2, "/maintenance/requests/%d/cancel" % r4)
    ck("another technician cannot cancel someone else's request", rstatus(r4) == "waiting_approval")
    r = post(ct, "/maintenance/requests/%d/cancel" % r4, {"next": "/maintenance/tickets/%d" % t4})
    ck("own technician cancels; back to the ticket", rstatus(r4) == "cancelled"
       and r.headers.get("Location", "").endswith("/maintenance/tickets/%d" % t4))
    ck("its pending rung cancelled", all(a["status"] == "cancelled" for a in rungs(r4)))
    ck("nothing else open -> the ticket goes back to repair", status(t4) == "repair")
    ck("cancel twice refused", pf.cancel_request(r4, TECH) == (False, "mt2d.err_cannot_cancel"))
    ck("audit written", one("SELECT 1 FROM mnt_audit WHERE action='request_cancel' AND entity_id=?", (r4,)))
    ck("cancel of an unknown request -> 404", post(ct, "/maintenance/requests/999999/cancel").status_code == 404)
    t4b = ticket(M1, "D-001", REQ, TECH)
    r4b, _ = svc.create_request(t4b, [{"spare_id": NORMAL, "qty": 3}], "x", "normal", TECH)
    svc.decide_approval(rungs(r4b)[0]["id"], "approve", "", MGR)
    before = reserved(NORMAL)
    ok = pf.cancel_request(r4b, MGR, manager=True)
    ck("manager cancels an approved request and frees its reservation",
       ok == (True, "") and reserved(NORMAL) == before - 3, (ok, before, reserved(NORMAL)))
    ck("the store is told not to issue it", bells(STORE, "Spare request cancelled"))
    ck("open-redirect refused", not post(ct, "/maintenance/requests/%d/cancel" % r4,
                                         {"next": "//evil.example/x"}).headers.get("Location", "").startswith("//"))

    print("\n(5) leftovers on close / reject, most blocking request")
    t5 = ticket(M1, "D-001", REQ, TECH)
    r5a, _ = svc.create_request(t5, [{"spare_id": SHORT, "qty": 1}], "a", "normal", TECH)
    r5b, _ = svc.create_request(t5, [{"spare_id": NORMAL, "qty": 1}], "b", "normal", TECH)
    ck("out-of-stock request still decides the ticket status after a second, in-stock one",
       status(t5) == "waiting_stock", status(t5))
    x("UPDATE mnt_tickets SET status='resolved' WHERE id=?", (t5,))
    ck("close ok", svc.close_ticket(t5, MGR) == (True, ""))
    ck("close cancels the out-of-stock and the waiting request",
       rstatus(r5a) == "cancelled" and rstatus(r5b) == "cancelled")
    ck("and their pending rungs", not q("SELECT 1 FROM mnt_approvals WHERE request_id=? AND status='pending'", (r5b,)))
    ck("a closed ticket takes no new request",
       svc.create_request(t5, [{"spare_id": NORMAL, "qty": 1}], "late", "normal", TECH) == (None, "ticket_closed"))
    t5r = ticket(M1, "D-001", REQ, TECH)
    r5r, _ = svc.create_request(t5r, [{"spare_id": NORMAL, "qty": 4}], "x", "normal", TECH)
    svc.decide_approval(rungs(r5r)[0]["id"], "approve", "", MGR)
    before = reserved(NORMAL)
    svc.reject_ticket(t5r, "duplicate", MGR)
    ck("reject frees the approved request's reservation", rstatus(r5r) == "cancelled" and reserved(NORMAL) == before - 4)

    print("\n(6) unused parts back after close")
    t6 = ticket(M1, "D-001", REQ, TECH)
    r6, _ = svc.create_request(t6, [{"spare_id": NORMAL, "qty": 2}], "x", "normal", TECH)
    svc.decide_approval(rungs(r6)[0]["id"], "approve", "", MGR)
    svc.issue_parts(r6, "Tarek Tech", STORE)
    svc.confirm_receiving(r6, TECH)
    x("UPDATE mnt_tickets SET status='resolved' WHERE id=?", (t6,))
    svc.close_ticket(t6, MGR)
    m_before = one("SELECT cost_to_date FROM mnt_machines WHERE id=?", (M1,))["cost_to_date"]
    stock_before = one("SELECT stock_qty FROM mnt_spare_parts WHERE id=?", (NORMAL,))["stock_qty"]
    r = post(ct, "/maintenance/tickets/%d/return-parts" % t6, {"spare_id": NORMAL, "qty": 1, "reason": "unused"})
    ck("technician returns 1 after the close", one("SELECT stock_qty FROM mnt_spare_parts WHERE id=?", (NORMAL,))
       ["stock_qty"] == stock_before + 1)
    ck("machine cost corrected by the returned value",
       abs(one("SELECT cost_to_date FROM mnt_machines WHERE id=?", (M1,))["cost_to_date"] - (m_before - 10)) < 0.01)
    ck("ticket cost_rolled follows the cost", one("SELECT cost, cost_rolled FROM mnt_tickets WHERE id=?", (t6,))[0]
       == one("SELECT cost, cost_rolled FROM mnt_tickets WHERE id=?", (t6,))[1])
    ck("the store gets a bell to check the shelf", bells(STORE, "Parts returned to store"))
    ck("viewer cannot return (403)", post(cv, "/maintenance/tickets/%d/return-parts" % t6,
                                         {"spare_id": NORMAL, "qty": 1, "reason": "x"}).status_code == 403)
    x("UPDATE mnt_tickets SET closed_at=? WHERE id=?", (ago(days=8), t6))
    ck("after the 7-day window refused", svc.return_parts(t6, NORMAL, 1, "late", TECH) == (False, "ticket_closed"))

    print("\n(7) requests center")
    page = cs.get("/maintenance/requests").get_data(as_text=True)
    ck("default tab hides cancelled / received requests", 'id="req-%d"' % r4 not in page and 'id="req-%d"' % r6 not in page)
    ck("tab=all shows them", 'id="req-%d"' % r4 in cs.get("/maintenance/requests?s=all").get_data(as_text=True))
    t7 = ticket(M1, "D-001", REQ, TECH)
    r7, _ = svc.create_request(t7, [{"spare_id": NORMAL, "qty": 1}], "x", "normal", TECH)
    svc.decide_approval(rungs(r7)[0]["id"], "approve", "", MGR)
    todo = cs.get("/maintenance/requests?s=todo").get_data(as_text=True)
    ck("To issue tab lists the approved one with a receiver picker defaulting to the technician",
       'id="req-%d"' % r7 in todo and 'value="Tarek Tech" selected' in todo and 'id="req-%d"' % r3b not in todo)
    r = post(cs, "/maintenance/requests/%d/issue" % r7, {"received_by": "", "s": "todo"})
    ck("issue without a receiver refused", rstatus(r7) == "approved" and "s=todo" in r.headers.get("Location", ""))
    post(cs, "/maintenance/requests/%d/issue" % r7, {"received_by": "Tarek Tech"})
    ck("issue with a receiver ok", rstatus(r7) == "issued"
       and one("SELECT received_by FROM mnt_vouchers WHERE request_id=?", (r7,))["received_by"] == "Tarek Tech")
    stock_page = cs.get("/maintenance/requests?s=stock").get_data(as_text=True)
    prs = pf.linked_prs(get_db(), [SHORT])
    ck("out-of-stock tab shows the linked PR, or says there is none",
       'id="req-%d"' % r3b in stock_page and ((prs and prs[0]["pr_no"] in stock_page) or "mt2d.no_pr_yet" in stock_page))
    ck("unknown tab falls back to open", cs.get("/maintenance/requests?s=bogus").status_code == 200)

    print("\n(8) preventive maintenance")
    plan = x("INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,assigned_to,next_due,active,created_at) "
             "VALUES (?,?,?,?,?,?,1,?)", (M1, "D oil", "monthly", 30, "Tarek Tech",
                                         (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat(), ago()))
    x("INSERT INTO mnt_pm_checklist (plan_id,item,required,photo_required,sort) VALUES (?,?,1,0,0)", (plan, "Oil level"))
    x("INSERT INTO mnt_pm_checklist (plan_id,item,required,photo_required,sort) VALUES (?,?,1,1,1)", (plan, "Belt"))
    post(cm, "/maintenance/pm/%d/generate" % plan)
    post(cm, "/maintenance/pm/%d/generate" % plan)
    wos = q("SELECT * FROM mnt_pm_work_orders WHERE plan_id=?", (plan,))
    ck("double tap -> one work order", len(wos) == 1, len(wos))
    ck("numbered from its row id", wos[0]["pm_no"] == svc.doc_no("PM", wos[0]["id"]))
    ck("audited", one("SELECT 1 FROM mnt_audit WHERE action='pm_generate' AND entity_id=?", (wos[0]["id"],)))
    ck("assignee told by name", bells(TECH, "Preventive maintenance due"))
    ck("technician cannot generate (403)", post(ct, "/maintenance/pm/%d/generate" % plan).status_code == 403)
    plan2 = x("INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,assigned_to,next_due,active,created_at) "
              "VALUES (?,?,?,?,?,?,1,?)", (M1, "D grease", "weekly", 7, "Omar Other",
                                          (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat(), ago()))
    plan_old = x("INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,assigned_to,next_due,active,created_at) "
                 "VALUES (?,?,?,?,?,?,1,?)", (M1, "D backlog", "weekly", 7, "Omar Other", "2000-01-01", ago()))
    plan3 = x("INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,assigned_to,next_due,active,created_at) "
              "VALUES (?,?,?,?,?,?,1,?)", (M1, "D future", "weekly", 7, None, "2999-01-01", ago()))
    c = get_db()
    try:
        made = pf.pm_generate_due(c)
        again = pf.pm_generate_due(c)
    finally:
        c.close()
    ck("tick makes the due plan's order (not the future one, not the years-old backlog, nor a second for the open plan)",
       len(q("SELECT 1 FROM mnt_pm_work_orders WHERE plan_id=?", (plan2,))) == 1
       and not q("SELECT 1 FROM mnt_pm_work_orders WHERE plan_id=?", (plan3,))
       and not q("SELECT 1 FROM mnt_pm_work_orders WHERE plan_id=?", (plan_old,))
       and len(q("SELECT 1 FROM mnt_pm_work_orders WHERE plan_id=?", (plan,))) == 1, made)
    ck("second tick adds nothing", again == 0, again)
    wid = wos[0]["id"]
    checks = q("SELECT id FROM mnt_pm_checklist WHERE plan_id=? ORDER BY sort", (plan,))
    pmpage = ct.get("/maintenance/pm").get_data(as_text=True)
    ck("completion sheet lists the checklist and a required note",
       'name="res_%d"' % checks[0]["id"] in pmpage and 'name="notes" required' in pmpage)
    post(ct, "/maintenance/pm/wo/%d/complete" % wid, {"notes": "   "})
    ck("completion without notes refused", one("SELECT status FROM mnt_pm_work_orders WHERE id=?", (wid,))["status"] != "completed")
    post(ct, "/maintenance/pm/wo/%d/complete" % wid, {"notes": "oil topped up",
                                                     "res_%d" % checks[0]["id"]: "pass",
                                                     "res_%d" % checks[1]["id"]: "fail"})
    ck("completed with notes", one("SELECT status, notes FROM mnt_pm_work_orders WHERE id=?", (wid,))["notes"] == "oil topped up")
    ck("checklist results stored", sorted((r["item"], r["result"]) for r in
                                          q("SELECT item, result FROM mnt_pm_results WHERE pm_wo_id=?", (wid,)))
       == [("Belt", "fail"), ("Oil level", "pass")])
    ck("viewer cannot complete (403)", post(cv, "/maintenance/pm/wo/%d/complete" % wid, {"notes": "x"}).status_code == 403)
    ck("PM page has no fixed English buttons left", ">Generate work order<" not in cm.get("/maintenance/pm").get_data(as_text=True)
       .replace('data-i18n="mt2d.pm_generate">Generate work order<', ""))

    print("\n(9) stalled parts")
    t9 = ticket(M1, "D-001", REQ, TECH)
    r9, _ = svc.create_request(t9, [{"spare_id": NORMAL, "qty": 1}], "x", "normal", TECH)
    x("UPDATE mnt_approvals SET created_at=? WHERE request_id=?", (ago(hours=30), r9))
    c = get_db()
    try:
        n1 = pf.stall_sweep(c)
        n2 = pf.stall_sweep(c)
    finally:
        c.close()
    ck("a rung older than the escalation hours reminds the approver once",
       n1 >= 1 and n2 == 0 and bells(MGR, "Spare request still waiting"), (n1, n2))
    from app.approvals import scheduler as S
    ck("the background tick runs the lane sweep", "mnt_parts_pm" in [n for n, _ in S._sweeps()])
    ck("sweep() runs end to end", isinstance(pf.sweep(), dict))

    print("\n(10) ticket-page include")
    tpl = '{% include "maintenance/_ticket_parts_status.html" %}'

    def render_as(user, tid):
        with app.test_request_context("/maintenance/tickets/%d" % tid):
            g.user = dict(one("SELECT * FROM users WHERE id=?", (user["id"],)))
            return render_template_string(tpl, t={"id": tid})
    h = render_as(TECH2, t3b)
    ck("include shows status and 'waiting for purchase'", "mt2d.parts_status" in h and "mt2d.wait_purchase" in h)
    ck("technician on the job can cancel from the ticket", "request_cancel" in h or "/cancel" in h)
    hv = render_as(VIEW, t3b)
    ck("viewer sees the status but no cancel button", "mt2d.parts_status" in hv and "/cancel" not in hv)
    h2 = render_as(MGR, t9)
    ck("signer sees 'waiting for <role> since' and a link to sign",
       "mt2d.waiting_for" in h2 and "mt2d.go_sign" in h2)
    ck("no part requests -> nothing rendered", render_as(TECH, ticket(M1, "D-001", REQ, TECH)).strip() == "")

    print("\n(12) review round")
    # the ticket page itself: lane A adds the include line to ticket_detail.html
    detail_src = (ROOT / "app" / "templates" / "maintenance" / "ticket_detail.html").read_text(encoding="utf-8")
    if "_ticket_parts_status.html" in detail_src:
        ck("GET ticket page shows the part status panel",
           "mt2d.parts_status" in client(TECH2).get("/maintenance/tickets/%d" % t3b).get_data(as_text=True))
    else:
        print("  skip ticket page GET: the include line is lane A's (mnt2-A), not in this branch yet")

    # approve / issue / receive follow the most blocking request
    SHORT2 = spare("D-SP-S2", 0)
    t12 = ticket(M1, "D-001", REQ, TECH)
    ra, _ = svc.create_request(t12, [{"spare_id": SHORT2, "qty": 1}], "a", "normal", TECH)
    rb, _ = svc.create_request(t12, [{"spare_id": NORMAL, "qty": 1}], "b", "normal", TECH)
    svc.decide_approval(rungs(rb)[0]["id"], "approve", "", MGR)
    ck("approve B: ticket stays waiting_stock while A is out of stock", status(t12) == "waiting_stock", status(t12))
    svc.issue_parts(rb, "Tarek Tech", STORE)
    ck("issue B: still waiting_stock", status(t12) == "waiting_stock", status(t12))
    svc.confirm_receiving(rb, TECH)
    ck("receive B: still waiting_stock, not repair", status(t12) == "waiting_stock", status(t12))
    svc.receive_stock(SHORT2, 5, 10, STORE)
    ck("stock arrives: A resumes into its ladder and the ticket follows it",
       rstatus(ra) == "waiting_approval" and status(t12) == "waiting_approval", (rstatus(ra), status(t12)))
    svc.decide_approval(rungs(ra)[0]["id"], "approve", "", MGR)
    svc.issue_parts(ra, "Tarek Tech", STORE)
    svc.confirm_receiving(ra, TECH)
    ck("last request received -> repair", status(t12) == "repair", status(t12))

    # a cancel (or close) that commits between the checks and the update wins
    t13 = ticket(M1, "D-001", REQ, TECH)
    r13, _ = svc.create_request(t13, [{"spare_id": NORMAL, "qty": 2}], "x", "normal", TECH)
    a13 = rungs(r13)[0]["id"]
    before = reserved(NORMAL)
    real_ok = svc._rung_signer_ok
    try:
        svc._rung_signer_ok = lambda c, u, role: (x("UPDATE mnt_requests SET status='cancelled' WHERE id=?",
                                                    (r13,)), True)[1]
        res = svc.decide_approval(a13, "approve", "", MGR)
        ck("request cancelled mid-approval -> refused, nothing reserved, rung untouched",
           res == (False, "request_closed") and rstatus(r13) == "cancelled" and reserved(NORMAL) == before
           and rungs(r13)[0]["status"] == "pending" and status(t13) != "approved_issue", (res, reserved(NORMAL)))
        x("UPDATE mnt_requests SET status='waiting_approval' WHERE id=?", (r13,))
        svc._rung_signer_ok = lambda c, u, role: (x("UPDATE mnt_approvals SET status='approved' WHERE id=?",
                                                    (a13,)), True)[1]
        res = svc.decide_approval(a13, "approve", "", MGR)
        ck("rung signed by someone else mid-approval -> already_decided, request untouched",
           res == (False, "already_decided") and rstatus(r13) == "waiting_approval" and reserved(NORMAL) == before, res)
        x("UPDATE mnt_approvals SET status='pending' WHERE id=?", (a13,))
        svc._rung_signer_ok = lambda c, u, role: (x("UPDATE mnt_requests SET status='cancelled' WHERE id=?",
                                                    (r13,)), True)[1]
        ck("return of a request cancelled mid-way refused",
           svc.decide_approval(a13, "return", "why?", MGR) == (False, "request_closed") and rstatus(r13) == "cancelled")
    finally:
        svc._rung_signer_ok = real_ok

    # returns: the store, or a technician of THIS ticket
    t14 = ticket(M1, "D-001", REQ, TECH)
    r14, _ = svc.create_request(t14, [{"spare_id": NORMAL, "qty": 2}], "x", "normal", TECH)
    svc.decide_approval(rungs(r14)[0]["id"], "approve", "", MGR)
    svc.issue_parts(r14, "Tarek Tech", STORE)
    stock0 = one("SELECT stock_qty FROM mnt_spare_parts WHERE id=?", (NORMAL,))["stock_qty"]
    rr = post(ct2, "/maintenance/tickets/%d/return-parts" % t14, {"spare_id": NORMAL, "qty": 1, "reason": "x"})
    ck("a technician not on the ticket cannot return its parts (403, stock unchanged)",
       rr.status_code == 403 and one("SELECT stock_qty FROM mnt_spare_parts WHERE id=?", (NORMAL,))["stock_qty"] == stock0)
    ck("... and gets no return form on the ticket", "return-parts" not in render_as(TECH2, t14))
    ck("the ticket's technician gets the form", "return-parts" in render_as(TECH, t14))
    post(ct, "/maintenance/tickets/%d/return-parts" % t14, {"spare_id": NORMAL, "qty": 1, "reason": "spare left"})
    ck("the ticket's technician returns", one("SELECT stock_qty FROM mnt_spare_parts WHERE id=?", (NORMAL,))
       ["stock_qty"] == stock0 + 1)
    post(cs, "/maintenance/tickets/%d/return-parts" % t14, {"spare_id": NORMAL, "qty": 1, "reason": "store"})
    ck("the store still returns on any ticket", one("SELECT stock_qty FROM mnt_spare_parts WHERE id=?", (NORMAL,))
       ["stock_qty"] == stock0 + 2)

    # requests list: may-cancel without per-row queries, same answer as may_cancel()
    t15 = ticket(M1, "D-001", REQ, TECH)
    r15, _ = svc.create_request(t15, [{"spare_id": NORMAL, "qty": 1}], "x", "normal", TECH)
    cancel_url = "/maintenance/requests/%d/cancel" % r15
    ck("list: own technician sees Cancel", cancel_url in ct.get("/maintenance/requests").get_data(as_text=True))
    ck("list: another technician does not", cancel_url not in ct2.get("/maintenance/requests").get_data(as_text=True))
    ck("list: manager does", cancel_url in cm.get("/maintenance/requests").get_data(as_text=True))
    c = get_db()
    try:
        ck("viewer_names: username + unique full name", pf.viewer_names(c, TECH) == {"d_tech", "Tarek Tech"})
        mkuser("d_twin", "maintenance_technician", "Tarek Tech")
        ck("viewer_names: a shared full name is not his (as _usernames_for)",
           pf.viewer_names(c, TECH) == {"d_tech"} and "d_tech" not in svc._usernames_for(c, ["Tarek Tech"]))
    finally:
        c.close()
    x("UPDATE users SET is_active=0 WHERE username='d_twin'")

    # no burst on the first tick: old stalls are backlog, not reminders
    t16 = ticket(M1, "D-001", REQ, TECH)
    r16, _ = svc.create_request(t16, [{"spare_id": NORMAL, "qty": 1}], "x", "normal", TECH)
    x("UPDATE mnt_approvals SET created_at=? WHERE request_id=?", (ago(days=30), r16))
    c = get_db()
    try:
        pf.stall_sweep(c)
    finally:
        c.close()
    ck("a 30-day-old stalled rung sends no reminder",
       not q("SELECT 1 FROM mnt_notifications WHERE entity_type='stall_approval' AND entity_id=?", (rungs(r16)[0]["id"],)))

    # PR links only for people who may open them
    PROC = mkuser("d_proc", "maintenance_technician", "Pia Proc", extra='["proc_view"]')
    real_prs = pf.linked_prs
    try:
        pf.linked_prs = lambda c, ids: [{"id": 4242, "pr_no": "PR-T-4242", "status": "submitted", "po_no": None,
                                         "spare_id": s} for s in ids]
        with app.test_request_context("/"):
            from flask import url_for
            pr_url = url_for("approvals.detail", pr_id=4242)
        hn, hp = render_as(TECH2, t3b), render_as(PROC, t3b)
        ck("no proc_view: PR shown as text, no link", "PR-T-4242" in hn and pr_url not in hn)
        ck("proc_view: PR is a link", 'href="%s"' % pr_url in hp)
        listing = ct2.get("/maintenance/requests?s=stock").get_data(as_text=True)
        ck("requests list: PR text without a link for a technician", "PR-T-4242" in listing and pr_url not in listing)
    finally:
        pf.linked_prs = real_prs

    # system lines on the ticket timeline reach ar / tr readers
    from app.ut.core import _hash
    req4 = one("SELECT request_no FROM mnt_requests WHERE id=?", (r4,))["request_no"]
    ar = one("SELECT text FROM ut_cache WHERE src_hash=? AND lang='ar'", (_hash("%s cancelled" % req4),))
    tr = one("SELECT text FROM ut_cache WHERE src_hash=? AND lang='tr'", (_hash("%s cancelled" % req4),))
    ck("'SPR-x cancelled' has its Arabic and Turkish in the |ut cache",
       ar and req4 in ar["text"] and re.search(r"[؀-ۿ]", ar["text"]) and tr and "iptal" in tr["text"])
    c = get_db()
    try:
        txt = svc._system_text(c, "Purchase request still open: %s. Cancel it in Procurement if the part "
                                  "is no longer needed.", "PR-T-1")
        c.commit()
    finally:
        c.close()
    ar = one("SELECT text FROM ut_cache WHERE src_hash=? AND lang='ar'", (_hash(txt),))
    ck("open-PR note: English stored, Arabic cached", txt.startswith("Purchase request still open: PR-T-1")
       and ar and "PR-T-1" in ar["text"])
    with app.test_request_context("/"):
        from app.ut.core import ut_filter
        g.user = dict(one("SELECT * FROM users WHERE id=?", (TECH["id"],)), lang_pref="ar")
        shown = str(ut_filter(txt))
    ck("|ut shows the Arabic to an Arabic reader without a model call", "PR-T-1" in shown and re.search(r"[؀-ۿ]", shown))

I18N = ROOT / "app" / "static" / "i18n"
raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
dicts = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
used = set()
for p in ("templates/maintenance/requests.html", "templates/maintenance/approvals.html",
          "templates/maintenance/pm.html", "templates/maintenance/stock.html", "templates/maintenance/spares.html",
          "templates/maintenance/_ticket_parts_status.html", "routes/maintenance.py", "maintenance/parts_flow.py"):
    used |= set(re.findall(r"\bmt2d\.[a-z_]+", (ROOT / "app" / p).read_text(encoding="utf-8")))
missing = sorted(k for k in used for lg in dicts if k not in dicts[lg])
ck("every mt2d.* key used is in en, ar and tr", used and not missing, missing[:8])
ck("Arabic mt2d.* are Arabic script", all(re.search(r"[؀-ۿ]", v) for k, v in dicts["ar"].items() if k.startswith("mt2d.")))
ck("i18n files still CRLF", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))
from app.maintenance.messages import MESSAGES  # noqa: E402
src = (ROOT / "app" / "maintenance" / "services.py").read_text(encoding="utf-8") + \
    (ROOT / "app" / "maintenance" / "parts_flow.py").read_text(encoding="utf-8")
notes = set(re.findall(r'_notify_people\([^"]*?"([^"]+)",\s*\n?\s*"([^"]+)"', src))
untranslated = sorted({s for pair in notes for s in pair
                       if s not in MESSAGES and re.search(r"[A-Za-z]{2}", s)})   # "%s: %s" has no words
ck("every personal notice title/message has ar+tr", not untranslated, untranslated[:5])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
