# -*- coding: utf-8 -*-
"""
Fix lane 12-A (maintenance) -- executable proof on a throwaway database.

Run:  python -m app.maintenance.tests_fix12_A

  1. Ticket page: after "Start work" (assigned -> repair, no diagnosis) the technician can
     request spare parts; a minimal diagnosis is added, as on the machine screen.
  2. Closing a ticket sets the machine running only by record_test's rule (last test said it
     runs, no other open ticket, never a decommissioned / archived machine). A decommissioned
     machine takes no new fault reports (form, Easy Report, QR sticker, machine screen) and
     nothing flips it back to running / stopped.
  3. Reopen -> close again adds only the new outage (reopened -> new test) to the ticket and
     to the machine meter, never the days the machine ran in between.
  4. est_downtime_min / est_repair_min like '1.5' or 'abc' no longer answer HTTP 500.
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="fix12a_"))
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
from app.maintenance import machine_screen as ms                # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
TS = "%Y-%m-%d %H:%M:%S"
ROOT = Path(__file__).resolve().parents[2]


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime(TS)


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


def mkuser(username, role):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,?,?,?,1,'en','2026-01-01')",
      (username, generate_password_hash("x"), "T " + username, role))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def machine(code, name="Test", line="L9", area="Hall Q"):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,"
             "is_active,created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
             (code, name, "Lockstitch", "Production", area, line, "medium", "running", ago(0)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def anon(ip):
    cl = app.test_client()
    cl.ip = ip
    cl.get("/maintenance/floor")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def post(cl, url, data, files=None, headers=None):
    d = dict(data, _csrf=cl.tok)
    if files:
        d.update(files)
    return cl.post(url, data=d, content_type="multipart/form-data", headers=headers or {},
                   environ_base={"REMOTE_ADDR": getattr(cl, "ip", "127.0.0.1")})


def photo(name="p.jpg"):
    return (io.BytesIO(b"\xff\xd8\xff\xe0fake-jpeg"), name)


def bells(username, like="%"):
    return one("SELECT COUNT(*) n FROM notifications WHERE target_user=? AND title LIKE ?", (username, like))["n"]


def fc(code):
    return one("SELECT id FROM mnt_fault_codes WHERE code=?", (code,))["id"]


def done(r):
    m_ = re.search(r"done=([a-z]+)", r.headers.get("Location", ""))
    return m_.group(1) if m_ else None



from app.maintenance import services as svc                     # noqa: E402
from app.maintenance import machine_events as mev               # noqa: E402


def ticket(mid, stopped=1, **cols):
    tid, err = svc.create_ticket({"machine_id": mid, "machine_code": "x", "description": "broken",
                                  "production_stopped": stopped, "allow_duplicate": True}, MGR)
    assert not err, err
    for k, v in cols.items():
        x(f"UPDATE mnt_tickets SET {k}=? WHERE id=?", (v, tid))
    return tid


def mstatus(mid):
    return one("SELECT status FROM mnt_machines WHERE id=?", (mid,))["status"]


with app.app_context():
    MGR = mkuser("a_mgr", "maintenance_manager")
    TECH = mkuser("a_tech", "maintenance_technician")
    SUP = mkuser("a_sup", "production_supervisor")
    cm, ct, cs = client(MGR), client(TECH), client(SUP)

    # ------------------------------------------------------------------
    print("\n(1) parts from the ticket page after Start work")
    M = machine("A-001")
    SP = x("INSERT INTO mnt_spare_parts (code,name,stock_qty,avg_cost,is_active,created_at) "
           "VALUES ('A-SP1','Needle',50,1,1,?)", (ago(0),))
    T = ticket(M)
    svc.review_assign(T, TECH["full_name"], None, None, None, MGR)
    ok, err = ms.start_work(T, TECH)
    ck("start work: assigned -> repair, no diagnosis yet",
       ok and one("SELECT status FROM mnt_tickets WHERE id=?", (T,))["status"] == "repair"
       and not one("SELECT id FROM mnt_diagnosis WHERE ticket_id=?", (T,)), (ok, err))
    r = post(ct, f"/maintenance/tickets/{T}/request-parts",
             {"spare_id": str(SP), "qty": "2", "reason": "needle broke", "urgency": "normal"})
    ck("request parts from repair -> a spare request is created",
       r.status_code == 302 and one("SELECT COUNT(*) n FROM mnt_requests WHERE ticket_id=?", (T,))["n"] == 1,
       r.status_code)
    d = one("SELECT root_cause, spare_needed FROM mnt_diagnosis WHERE ticket_id=?", (T,))
    ck("a minimal diagnosis was added (cause unknown, spare needed)",
       d and d["root_cause"] == "unknown" and d["spare_needed"] == 1, d and dict(d))
    ck("the ticket left repair for the parts flow",
       one("SELECT status FROM mnt_tickets WHERE id=?", (T,))["status"] != "repair")
    r = post(ct, f"/maintenance/tickets/{T}/request-parts", {"spare_id": "", "qty": ""})
    ck("an empty parts form adds nothing", one("SELECT COUNT(*) n FROM mnt_diagnosis WHERE ticket_id=?", (T,))["n"] == 1)

    # ------------------------------------------------------------------
    print("\n(2) close_ticket machine status + decommissioned machines")
    M2 = machine("A-002")
    T2 = ticket(M2, status="resolved", testing_done_at=ago(1), machine_running="No")
    ck("ticket raised as production stopped -> machine stopped", mstatus(M2) == "stopped")
    ok, err = svc.close_ticket(T2, MGR)
    ck("close after a test that said 'not running' keeps the machine down", ok and mstatus(M2) == "stopped",
       (ok, err, mstatus(M2)))

    M3 = machine("A-003")
    T3a = ticket(M3, status="resolved", testing_done_at=ago(1), machine_running="Yes")
    ticket(M3)                       # another fault on the same machine, still open
    svc.close_ticket(T3a, MGR)
    ck("close while another ticket is open on the machine: not running", mstatus(M3) == "stopped", mstatus(M3))

    M4 = machine("A-004")
    T4 = ticket(M4, status="resolved", testing_done_at=ago(1), machine_running="Yes")
    svc.close_ticket(T4, MGR)
    ck("normal close: the machine runs", mstatus(M4) == "running", mstatus(M4))

    M5 = machine("A-005")
    T5 = ticket(M5, status="resolved", testing_done_at=ago(1), machine_running="Yes")
    x("UPDATE mnt_machines SET status='decommissioned' WHERE id=?", (M5,))
    svc.close_ticket(T5, MGR)
    ck("close never revives a decommissioned machine", mstatus(M5) == "decommissioned", mstatus(M5))
    svc.reopen_ticket(T5, MGR, reason="again")
    ck("reopen leaves a decommissioned machine alone", mstatus(M5) == "decommissioned", mstatus(M5))
    mev._machine_status({"id": M5}, "running", T5)
    ck("TC Terminal status change leaves it alone too", mstatus(M5) == "decommissioned", mstatus(M5))

    M6 = machine("A-006")
    T6 = ticket(M6, status="resolved", testing_done_at=ago(1), machine_running="Yes")
    x("UPDATE mnt_machines SET is_active=0 WHERE id=?", (M6,))
    svc.close_ticket(T6, MGR)
    ck("close never sets an archived (inactive) machine running", mstatus(M6) == "stopped", mstatus(M6))

    n5 = lambda: one("SELECT COUNT(*) n FROM mnt_tickets WHERE machine_id=?", (M5,))["n"]
    before = n5()
    x("UPDATE mnt_tickets SET status='closed' WHERE machine_id=?", (M5,))   # nothing open on it
    tid, err = svc.create_ticket({"machine_id": M5, "description": "x", "production_stopped": 1}, MGR)
    ck("service refuses a ticket on a decommissioned machine", tid is None and err == "machine_decommissioned", err)
    tid, err = svc.create_ticket({"machine_id": M6, "description": "x"}, MGR)
    ck("... and on an archived one", tid is None and err == "machine_decommissioned", err)
    r = post(cs, "/maintenance/tickets/new", {"machine_id": str(M5), "description": "form report",
                                              "production_stopped": "on"})
    ck("ticket form: refused, page re-rendered, no ticket", r.status_code == 200 and n5() == before, r.status_code)
    with cs.session_transaction() as s_:
        fl = [m for _c, m in s_.get("_flashes", [])]
    ck("... with the translated out-of-service message", "mf.err_machine_decommissioned" in fl
       or "mf.err_machine_decommissioned" in r.get_data(as_text=True), fl)
    r = post(cs, "/maintenance/tickets/new", {"machine_id": str(M5), "description": "[Easy] x", "source": "easy"})
    ck("Easy Report: 422 machine_decommissioned (not the 409 duplicate screen)",
       r.status_code == 422 and (r.get_json() or {}).get("error") == "machine_decommissioned" and n5() == before,
       r.status_code)
    code = one("SELECT code FROM mnt_machines WHERE id=?", (M5,))["code"]
    r = post(cs, f"/maintenance/m/{code}/report", {"fault_code_id": str(fc("sew_needle")), "stopped": "1"},
             headers={"X-Requested-With": "fetch"})
    ck("machine screen report: refused with machine_decommissioned",
       r.status_code == 400 and (r.get_json() or {}).get("error") == "machine_decommissioned" and n5() == before,
       (r.status_code, r.get_data(as_text=True)[:200]))
    _tid, res = ms.public_report(M5, fc("sew_needle"), True, "Ali", "", "10.0.0.9")
    ck("QR sticker report: refused", res == "machine_decommissioned" and n5() == before, res)
    c_ = get_db()
    try:
        tok = ms.ensure_qr_token(c_, M5)
    finally:
        c_.close()
    page = anon("10.0.0.8").get(f"/maintenance/q/{tok}").get_data(as_text=True)
    # the key is folded into the i18n files now (2e6ce608): the page shows its Arabic text, not the key
    _ar = json.loads((ROOT / "app/static/i18n/ar.json").read_text(encoding="utf-8"))
    ck("QR page shows the out-of-service message",
       _ar["mf.err_machine_decommissioned"] in page or "out of service" in page.lower(), page[:300])
    ck("QR page: no report form", f"/maintenance/q/{tok}/report" not in page)
    ck("the machine is still decommissioned", mstatus(M5) == "decommissioned")
    # an open ticket waiting for the worker's try: the sticker still shows the hand-back
    M5b = machine("A-005B")
    ticket(M5b, status="testing")
    x("UPDATE mnt_machines SET status='decommissioned' WHERE id=?", (M5b,))
    c_ = get_db()
    try:
        tok5b = ms.ensure_qr_token(c_, M5b)
    finally:
        c_.close()
    page = anon("10.0.0.7").get(f"/maintenance/q/{tok5b}").get_data(as_text=True)
    ck("QR page, decommissioned + ticket at 'done': hand-back form still there",
       f"/maintenance/q/{tok5b}/handback" in page and f"/maintenance/q/{tok5b}/report" not in page, page[-600:])
    new_keys = {"mf.err_machine_decommissioned": {lg: json.loads((ROOT / f"app/static/i18n/{lg}.json").read_text(
        encoding="utf-8")).get("mf.err_machine_decommissioned") for lg in ("en", "ar", "tr")}}   # folded in 2e6ce608
    k = new_keys.get("mf.err_machine_decommissioned", {})
    ck("new message key in en / ar / tr", k.get("en") and re.search(r"[\u0600-\u06ff]", k.get("ar", ""))
       and k.get("tr") and k["tr"] != k["en"])

    # ------------------------------------------------------------------
    print("\n(3) downtime after reopen")
    M7 = machine("A-007")
    T7 = ticket(M7, created_at=ago(600), status="resolved", testing_done_at=ago(540), machine_running="Yes")
    svc.close_ticket(T7, MGR)
    m7 = lambda: one("SELECT total_downtime_min d, breakdowns b FROM mnt_machines WHERE id=?", (M7,))
    t7 = lambda: one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (T7,))["d"]
    ck("first close: 60 min on the ticket and the machine", t7() == 60 and m7()["d"] == 60, (t7(), dict(m7())))
    svc.reopen_ticket(T7, MGR, reason="broke again")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(120), ago(90), T7))
    svc.close_ticket(T7, MGR)
    ck("re-close adds only reopened -> new test (30 min): ticket 90", t7() == 90, t7())
    ck("machine meter 90 too, still ONE breakdown", m7()["d"] == 90 and m7()["b"] == 1, dict(m7()))
    svc.reopen_ticket(T7, MGR, reason="third time")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(50), ago(40), T7))
    svc.close_ticket(T7, MGR)
    ck("a second reopen adds its own 10 min", t7() == 100 and m7()["d"] == 100, (t7(), dict(m7())))

    M8 = machine("A-008")
    T8 = ticket(M8, stopped=0, created_at=ago(600), status="resolved", testing_done_at=ago(540))
    svc.close_ticket(T8, MGR)
    svc.reopen_ticket(T8, MGR, reason="noise")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(120), ago(90), T8))
    svc.close_ticket(T8, MGR)
    ck("production not stopped: the reopen adds nothing; machine meter untouched",
       one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (T8,))["d"] == 60
       and one("SELECT total_downtime_min d FROM mnt_machines WHERE id=?", (M8,))["d"] == 0)

    # reviewer repro: closed, reopened, resolved, reopened AGAIN from resolved, resolved, closed
    M10 = machine("A-0R2")
    T10 = ticket(M10, created_at=ago(1000), status="resolved", testing_done_at=ago(900), machine_running="Yes")
    svc.close_ticket(T10, MGR)
    svc.reopen_ticket(T10, MGR, reason="again")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(600), ago(500), T10))
    svc.reopen_ticket(T10, MGR, reason="again from resolved")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(400), ago(300), T10))
    svc.close_ticket(T10, MGR)
    t10 = one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (T10,))["d"]
    m10 = one("SELECT total_downtime_min d, breakdowns b FROM mnt_machines WHERE id=?", (M10,))
    ck("two reopens before the re-close: 100+100+100 = 300 on ticket and machine, one breakdown",
       t10 == 300 and m10["d"] == 300 and m10["b"] == 1, (t10, dict(m10)))

    # ------------------------------------------------------------------
    print("\n(4) bad numbers in the ticket forms")
    for i, (raw, want) in enumerate((("1.5", 2), ("abc", 0), ("-5", 0), ("1e12", 43200), ("nan", 0),
                                     ("", 0), (" 45 ", 45))):
        M9 = machine("A-9%02d" % i)
        r = post(cs, "/maintenance/tickets/new", {"machine_id": str(M9), "description": "x " + raw,
                                                  "est_downtime_min": raw})
        row = one("SELECT est_downtime_min e FROM mnt_tickets WHERE machine_id=?", (M9,))
        ck(f"est_downtime_min {raw!r} -> {want}, no 500", r.status_code == 302 and row and row["e"] == want,
           (r.status_code, row and row["e"]))
    T10 = ticket(machine("A-010"))
    svc.review_assign(T10, TECH["full_name"], None, None, None, MGR)
    r = post(ct, f"/maintenance/tickets/{T10}/diagnosis", {"fault_found": "f", "root_cause": "wear",
                                                          "est_repair_min": "2.5x"})
    ck("diagnosis est_repair_min '2.5x' -> saved as 0, no 500",
       r.status_code == 302 and one("SELECT est_repair_min e FROM mnt_diagnosis WHERE ticket_id=?", (T10,))["e"] == 0,
       r.status_code)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
print(f"PASS {len(PASS)} FAIL {len(FAIL)}")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
