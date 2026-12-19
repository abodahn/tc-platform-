# -*- coding: utf-8 -*-
"""
Maintenance fix12 review round 2 -- executable proof on a throwaway database.

Run:  python -m app.maintenance.tests_fix12_r2

  1. Ticket page parts request in 'repair' stops every technician's labour timer.
  2. Reopen from 'resolved' before the first close banks the outage; close counts only the new window.
  3. Public QR hand-back: a signed-in fixer cannot pass his own test; anonymous still works.
  4. Machine page with a compatible spare whose stock_qty is NULL renders (no 500).
  5. New-ticket form + its lookup hide decommissioned / inactive machines.
  6. Parts request with only unknown / inactive spares: refused, no diagnosis, no empty request.
  7. Spare adjust with a blank qty is refused; a receipt that would store inf is refused.
  8. PM dates stored non-ISO are normalised once at boot; unreadable values untouched.
  9. Report CSVs: deleted tickets out; downtime ignores cancelled / rejected.
 10. Spare page: the unit sits outside the translated 'Physical stock' span.
 11. Settings matrix shows the translated built-in rule names; spares units translated.
 12. Global search finds SPR / EJR / PM numbers; own-number tickets rank above description mentions.
Review round 3:
 R1. Boot banks tickets reopened from 'resolved' by the old code before their first close (once).
 R2. Public QR page: a signed-in fixer sees the refusal, not the hand-back buttons.
 R3. Search: 'number holds the digits' hits stay behind machines; 'pr-20' is not an SPR hit.
 R4. Settings matrix: a rule with no name shows blank, not 'None'.
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="fix12r2_"))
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


def machine(code, name="Test", status="running", token=None):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,criticality,status,"
             "is_active,report_token,created_at) VALUES (?,?,?,?,?,?,?,?,1,?,?)",
             (code, name, "Lockstitch", "Production", "Hall R", "L9", "medium", status, token, ago(0)))


def spare(code, stock=10, active=1):
    return x("INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,min_level,reorder_level,"
             "is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
             (code, "Part " + code, "mechanical", "pcs", stock, 1, 2, active, ago(0)))


def ticket(mid, stopped=1, **cols):
    tid, err = svc.create_ticket({"machine_id": mid, "machine_code": "x", "description": "broken",
                                  "production_stopped": stopped, "allow_duplicate": True}, MGR)
    assert not err, err
    for k, v in cols.items():
        x(f"UPDATE mnt_tickets SET {k}=? WHERE id=?", (v, tid))
    return tid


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


def post(cl, url, data):
    return cl.post(url, data=dict(data, _csrf=cl.tok), content_type="multipart/form-data",
                   environ_base={"REMOTE_ADDR": getattr(cl, "ip", "127.0.0.1")})


def done(r):
    m_ = re.search(r"done=([a-z]+)", r.headers.get("Location", ""))
    return m_.group(1) if m_ else None


def open_sessions(tid):
    return one("SELECT COUNT(*) n FROM mnt_labour WHERE ticket_id=? AND ended_at IS NULL", (tid,))["n"]


with app.app_context():
    MGR = mkuser("r2_mgr", "maintenance_manager")
    TECH = mkuser("r2_tech", "maintenance_technician")
    TECH2 = mkuser("r2_tech2", "maintenance_technician")
    STORE = mkuser("r2_store", "storekeeper")
    ITM = mkuser("r2_itm", "it_manager")              # maint_admin
    ct, cm, cs, ca = client(TECH), client(MGR), client(STORE), client(ITM)

    # ------------------------------------------------------------------
    print("\n(1) parts request from the ticket page pauses the labour timer")
    M1 = machine("R2-001")
    S1 = spare("R2S-001", 10)
    T1 = ticket(M1, status="repair", assigned_to=TECH["full_name"])
    for u in (TECH, TECH2):
        x("INSERT INTO mnt_labour (ticket_id,user_id,username,started_at,created_at) VALUES (?,?,?,?,?)",
          (T1, u["id"], u["username"], ago(30), ago(30)))
    r = post(ct, f"/maintenance/tickets/{T1}/request-parts",
             {"spare_id": str(S1), "qty": "1", "reason": "worn", "urgency": "normal"})
    ck("request created", r.status_code == 302 and one("SELECT COUNT(*) n FROM mnt_requests WHERE ticket_id=?", (T1,))["n"] == 1,
       r.status_code)
    ck("every technician's timer on the ticket stopped (reason parts)",
       open_sessions(T1) == 0 and one("SELECT COUNT(*) n FROM mnt_labour WHERE ticket_id=? AND end_reason='parts'",
                                      (T1,))["n"] == 2,
       [dict(z) for z in q("SELECT ended_at,end_reason FROM mnt_labour WHERE ticket_id=?", (T1,))])

    # ------------------------------------------------------------------
    print("\n(2) reopen from resolved before the first close")
    M2 = machine("R2-002")
    T2 = ticket(M2, created_at=ago(7200), status="resolved", testing_done_at=ago(7200 - 120), machine_running="Yes")
    ok, _ = svc.reopen_ticket(T2, MGR, reason="broke again")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(60), ago(0), T2))
    svc.close_ticket(T2, MGR)
    t2 = one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (T2,))["d"]
    m2 = one("SELECT total_downtime_min d, breakdowns b FROM mnt_machines WHERE id=?", (M2,))
    ck("repro: 120 + 60 = 180, not 7200", ok and t2 == 180, t2)
    ck("machine meter equals the ticket, one breakdown", m2["d"] == 180 and m2["b"] == 1, dict(m2))

    M3 = machine("R2-003")
    T3 = ticket(M3, created_at=ago(3000), status="resolved", testing_done_at=ago(2900))
    svc.reopen_ticket(T3, MGR, reason="again")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(2000), ago(1950), T3))
    svc.reopen_ticket(T3, MGR, reason="and again")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(1000), ago(990), T3))
    svc.close_ticket(T3, MGR)
    t3 = one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (T3,))["d"]
    m3 = one("SELECT total_downtime_min d FROM mnt_machines WHERE id=?", (M3,))["d"]
    ck("two reopens before the first close: 100 + 50 + 10 = 160 on ticket and machine", t3 == 160 and m3 == 160, (t3, m3))

    M4 = machine("R2-004")
    T4 = ticket(M4, stopped=0, created_at=ago(3000), status="resolved", testing_done_at=ago(2940))
    svc.reopen_ticket(T4, MGR, reason="noise")
    x("UPDATE mnt_tickets SET reopened_at=?, status='resolved', testing_done_at=? WHERE id=?", (ago(100), ago(50), T4))
    svc.close_ticket(T4, MGR)
    ck("production not stopped: first window 60 kept, reopen window not counted, machine 0",
       one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (T4,))["d"] == 60
       and one("SELECT total_downtime_min d FROM mnt_machines WHERE id=?", (M4,))["d"] == 0)

    # ------------------------------------------------------------------
    print("\n(3) public QR hand-back: the fixer, signed in, cannot pass his own test")
    tok = "R2TOKEN0001"
    M5 = machine("R2-005", token=tok)
    T5 = ticket(M5, status="testing", assigned_to=TECH["full_name"], repair_done_at=ago(5))
    r = post(ct, f"/maintenance/q/{tok}/handback", {"ok": "1", "tester": "me", "lang": "en"})
    ck("signed-in fixer -> done=fixer, ticket still testing",
       done(r) == "fixer" and one("SELECT status FROM mnt_tickets WHERE id=?", (T5,))["status"] == "testing",
       (r.status_code, r.headers.get("Location")))
    page = anon("10.9.0.1").get(f"/maintenance/q/{tok}?done=fixer&lang=en").get_data(as_text=True)
    ck("the refusal is shown in words", "You did this repair" in page, page[-500:])
    r = post(anon("10.9.0.2"), f"/maintenance/q/{tok}/handback", {"ok": "1", "tester": "Ali", "lang": "en"})
    ck("anonymous worker still passes it", done(r) == "tested"
       and one("SELECT status FROM mnt_tickets WHERE id=?", (T5,))["status"] == "resolved", done(r))

    # ------------------------------------------------------------------
    print("\n(4) machine page with a NULL-stock compatible spare")
    M6 = machine("R2-006")
    S6 = spare("R2S-006", None)
    x("UPDATE mnt_spare_parts SET reorder_level=NULL WHERE id=?", (S6,))
    x("INSERT INTO mnt_spare_compat (spare_id,machine_id) VALUES (?,?)", (S6, M6))
    r = cm.get(f"/maintenance/machines/{M6}")
    ck("machine page 200", r.status_code == 200 and "R2S-006" in r.get_data(as_text=True), r.status_code)
    ck("spares list 200 with a NULL reorder level", cm.get("/maintenance/spares").status_code == 200)
    ck("dashboard 200", cm.get("/maintenance/").status_code == 200)

    # ------------------------------------------------------------------
    print("\n(5) new-ticket form hides decommissioned / inactive machines")
    MD = machine("AA-DECOM", status="decommissioned")
    MI = machine("AA-INACT")
    x("UPDATE mnt_machines SET is_active=0 WHERE id=?", (MI,))
    MOK = machine("AA-LIVE")
    page = cm.get("/maintenance/tickets/new").get_data(as_text=True)
    ck("form lists the live machine, not the decommissioned / inactive ones",
       "AA-LIVE" in page and "AA-DECOM" not in page and "AA-INACT" not in page)
    page = cm.get(f"/maintenance/tickets/new?machine={MD}").get_data(as_text=True)
    ck("?machine=<decommissioned> does not put it back", "AA-DECOM" not in page)
    ck("the form's picker uses the service_machines lookup", 'data-src="/api/lookup/service_machines"' in page)
    j = cm.get("/api/lookup/service_machines?q=AA-").get_json() or {}
    labels = " ".join(r_["label"] for r_ in j.get("results", []))
    ck("lookup: live yes, decommissioned / inactive no", "AA-LIVE" in labels and "AA-DECOM" not in labels
       and "AA-INACT" not in labels, labels)
    j = cm.get("/api/lookup/machines?q=AA-").get_json() or {}
    ck("the shared machines lookup is unchanged (EJR form)", "AA-DECOM" in " ".join(r_["label"] for r_ in j.get("results", [])))

    # ------------------------------------------------------------------
    print("\n(6) parts request with no valid spare")
    M7 = machine("R2-007")
    SX = spare("R2S-007X", 5, active=0)
    T7 = ticket(M7, status="repair", assigned_to=TECH["full_name"])
    for sid in ("999999", str(SX)):
        r = post(ct, f"/maintenance/tickets/{T7}/request-parts", {"spare_id": sid, "qty": "1", "reason": "x"})
    ck("no request, no diagnosis, still in repair",
       one("SELECT COUNT(*) n FROM mnt_requests WHERE ticket_id=?", (T7,))["n"] == 0
       and one("SELECT COUNT(*) n FROM mnt_diagnosis WHERE ticket_id=?", (T7,))["n"] == 0
       and one("SELECT status FROM mnt_tickets WHERE id=?", (T7,))["status"] == "repair")
    with ct.session_transaction() as s:
        fl = [m_ for _c, m_ in s.get("_flashes", [])]
    ck("refused with the translated no_items key", "no_items" in fl, fl)
    S7 = spare("R2S-007", 5)
    post(ct, f"/maintenance/tickets/{T7}/request-parts",
         {"spare_id": ["999999", str(S7)], "qty": ["1", "2"], "reason": "x"})
    items = q("SELECT spare_id FROM mnt_request_items WHERE request_id=(SELECT MAX(id) FROM mnt_requests WHERE ticket_id=?)", (T7,))
    ck("a mixed request keeps only the valid line", [z["spare_id"] for z in items] == [S7], [dict(z) for z in items])

    # ------------------------------------------------------------------
    print("\n(7) blank adjust, inf receipt")
    S8 = spare("R2S-008", 7)
    post(cs, f"/maintenance/spares/{S8}/adjust", {"new_qty": "", "reason": "count"})
    ck("blank new_qty refused, stock still 7", one("SELECT stock_qty s FROM mnt_spare_parts WHERE id=?", (S8,))["s"] == 7)
    ck("blank -> bad_number", svc.adjust_stock(S8, "", "count", STORE) == (False, "bad_number"))
    ok1, _ = svc.receive_stock(S8, 1e308, "", STORE)
    ok2, msg2 = svc.receive_stock(S8, 1e308, "", STORE)
    st = one("SELECT stock_qty s FROM mnt_spare_parts WHERE id=?", (S8,))["s"]
    ck("a receipt that would make stock inf is refused", ok1 and not ok2 and msg2 == "bad_qty" and st == 1e308 + 7, (ok1, ok2, msg2, st))
    S9 = spare("R2S-009", 1)
    ok3, msg3 = svc.receive_stock(S9, 1e308, "1e308", STORE)
    ck("an average cost that would be inf is refused, nothing stored",
       not ok3 and msg3 == "bad_number" and one("SELECT stock_qty s FROM mnt_spare_parts WHERE id=?", (S9,))["s"] == 1,
       (ok3, msg3))

    # ------------------------------------------------------------------
    print("\n(8) PM date normalisation at boot")
    from app.maintenance import schema                          # noqa: E402
    ck("boot set the once-flag", one("SELECT value FROM mnt_settings WHERE key='pm_dates_iso'") is not None)
    P1 = x("INSERT INTO mnt_pm_plans (machine_id,title,last_done,next_due,active,created_at) VALUES (?,?,?,?,1,?)",
           (M1, "p1", "2026-12-15 00:00:00", "14/12/2026", ago(0)))
    P2 = x("INSERT INTO mnt_pm_plans (machine_id,title,last_done,next_due,active,created_at) VALUES (?,?,?,?,1,?)",
           (M1, "p2", "2026-12-01", "soon", ago(0)))
    W1 = x("INSERT INTO mnt_pm_work_orders (pm_no,plan_id,machine_id,scheduled_date,status,created_at) "
           "VALUES (?,?,?,?,?,?)", ("PM-R2-0001", P1, M1, "01.02.2027", "scheduled", ago(0)))
    c_ = get_db()
    try:
        schema._normalise_pm_dates(c_)
        ck("flag set: nothing rewritten", one("SELECT next_due d FROM mnt_pm_plans WHERE id=?", (P1,))["d"] == "14/12/2026")
        c_.execute("DELETE FROM mnt_settings WHERE key='pm_dates_iso'")
        c_.commit()
        schema._normalise_pm_dates(c_)
    finally:
        c_.close()
    p1 = one("SELECT last_done l, next_due d FROM mnt_pm_plans WHERE id=?", (P1,))
    ck("day-first and datetime -> YYYY-MM-DD", p1["d"] == "2026-12-14" and p1["l"] == "2026-12-15", dict(p1))
    ck("unreadable value left as it was, ISO untouched",
       dict(one("SELECT last_done l, next_due d FROM mnt_pm_plans WHERE id=?", (P2,))) == {"l": "2026-12-01", "d": "soon"})
    ck("work order scheduled_date normalised",
       one("SELECT scheduled_date d FROM mnt_pm_work_orders WHERE id=?", (W1,))["d"] == "2027-02-01")
    ck("flag set again", one("SELECT value FROM mnt_settings WHERE key='pm_dates_iso'") is not None)

    # ------------------------------------------------------------------
    print("\n(9) report CSVs")
    M10 = machine("R2-DT10")
    TA = ticket(M10, status="closed", total_downtime_min=50)
    TB = ticket(M10, status="cancelled", total_downtime_min=500)
    TC = ticket(M10, status="rejected", total_downtime_min=700)
    TD = ticket(M10, status="closed", total_downtime_min=900)
    for t_ in (TA, TB, TC, TD):
        x("UPDATE mnt_tickets SET machine_code='R2-DT10' WHERE id=?", (t_,))
    x("UPDATE mnt_tickets SET is_active=0 WHERE id=?", (TD,))
    dno = one("SELECT ticket_no n FROM mnt_tickets WHERE id=?", (TD,))["n"]
    csv_t = cm.get("/maintenance/reports/export/tickets.csv").get_data(as_text=True)
    ck("tickets.csv leaves out a deleted ticket", dno not in csv_t and
       one("SELECT ticket_no n FROM mnt_tickets WHERE id=?", (TA,))["n"] in csv_t)
    csv_d = cm.get("/maintenance/reports/export/downtime.csv").get_data(as_text=True)
    row = [ln for ln in csv_d.splitlines() if ln.startswith("R2-DT10")]
    ck("downtime.csv: only the closed live ticket counts (1 ticket, 50 min)", row == ["R2-DT10,1,50"], row)

    # ------------------------------------------------------------------
    print("\n(10) spare page unit outside the translated span")
    page = cm.get(f"/maintenance/spares/{S1}").get_data(as_text=True)
    ck("'Physical stock' span carries no unit; the unit follows translated",
       '<span data-i18n="m.stock">Physical stock</span> (<span data-i18n="mx.pcs">' in page
       and 'data-i18n="m.stock">Physical stock (' not in page)

    # ------------------------------------------------------------------
    print("\n(11) translated matrix names and units")
    page = ca.get("/maintenance/settings").get_data(as_text=True)
    ck("built-in matrix rule carries its Arabic / Turkish name",
       'data-loc-ar="صرف قطع غيار عادي"' in page and 'data-loc-tr="Standart yedek parça çıkışı"' in page)
    x("INSERT INTO mnt_approval_matrix (name,request_type,levels,active,created_at) VALUES (?,?,?,1,?)",
      ("My own rule", "spare_issue", "maintenance_manager", ago(0)))
    page = ca.get("/maintenance/settings").get_data(as_text=True)
    ck("a user-made rule name stays as typed", 'data-loc-ar="My own rule"' in page)
    page = cm.get("/maintenance/spares").get_data(as_text=True)
    ck("unit select options translated, value stays the code", '<option value="pcs" data-i18n="mx.pcs">pcs</option>' in page)
    ck("table units translated", '<span data-i18n="mx.pcs">' in page)

    # ------------------------------------------------------------------
    print("\n(12) global search")
    RQ = one("SELECT request_no n FROM mnt_requests WHERE ticket_id=?", (T1,))["n"]
    x("INSERT INTO mnt_eng_justifications (ejr_no,machine_id,status,is_active,created_at) VALUES (?,?,?,1,?)",
      ("T&C-PUF-09-2026-07777", M1, "draft", ago(0)))
    x("INSERT INTO mnt_eng_justifications (ejr_no,machine_id,status,is_active,created_at) VALUES (?,?,?,0,?)",
      ("T&C-PUF-09-2026-07778", M1, "draft", ago(0)))

    def search(cl, term):
        return (cl.get("/search?q=" + term).get_json() or {}).get("results", [])

    res = search(cm, RQ.lower())
    ck("spare-request number found, links to its ticket",
       any(r_["type"] == "spare_request" and r_["name"] == RQ and r_["url"].endswith(f"/maintenance/tickets/{T1}")
           for r_ in res), res[:3])
    res = search(cm, "07777")
    ck("EJR number found by its digits", any(r_["type"] == "justification" for r_ in res), res[:3])
    ck("a deleted EJR is not", not any("07778" in r_["name"] for r_ in search(cm, "0777")))
    res = search(cm, "pm-r2-0001")
    ck("PM work-order number found", any(r_["type"] == "pm_work_order" and r_["name"] == "PM-R2-0001" for r_ in res), res[:3])
    from app.security import user_has_permission              # noqa: E402
    NOV = mkuser("r2_nov", "itsm_user")
    ck("a user without maint_view finds no maintenance documents",
       not user_has_permission(NOV, "maint_view")
       and all(r_["type"] not in ("spare_request", "justification", "pm_work_order")
               for r_ in search(client(NOV), "pm-r2")))
    # partial number: a newer ticket that only mentions it in the description must come second
    TN = ticket(M1)
    tno = one("SELECT ticket_no n FROM mnt_tickets WHERE id=?", (TN,))["n"]
    digits = tno.split("-")[-1]
    TM = ticket(M1)
    x("UPDATE mnt_tickets SET description=? WHERE id=?", ("see ticket " + digits + " again", TM))
    res = [r_ for r_ in search(cm, digits[-4:]) if r_["type"] == "ticket"]
    urls = [r_["url"] for r_ in res]
    own, men = f"/maintenance/tickets/{TN}", f"/maintenance/tickets/{TM}"
    pos = [next((i for i, u in enumerate(urls) if u.endswith(s)), None) for s in (own, men)]
    ck("own-number ticket ranks above a description mention", None not in pos and pos[0] < pos[1], urls[:6])

    # ------------------------------------------------------------------
    print("\n(R1) legacy reopen-before-first-close banked at boot")
    MR = machine("R2-R1")
    TL = ticket(MR, status="testing", created_at=ago(5 * 1440), reopened_at=ago(60), total_downtime_min=0,
                repair_done_at=ago(5))
    for at in (ago(5 * 1440 - 120), ago(10)):    # the pass before the reopen, and one after it
        x("INSERT INTO mnt_audit (username,action,entity_type,entity_id,new_value,created_at) "
          "VALUES ('x','test_record','ticket',?,'resolved',?)", (TL, at))
    TL2 = ticket(MR, status="reopened", created_at=ago(300), reopened_at=ago(100), total_downtime_min=0)
    TL3 = ticket(MR, status="reopened", created_at=ago(300), reopened_at=ago(100), total_downtime_min=40)
    ck("boot set the once-flag", one("SELECT value FROM mnt_settings WHERE key='reopen_banked'") is not None)
    c_ = get_db()
    try:
        schema._bank_legacy_reopens(c_)
        ck("flag set: nothing banked", one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (TL,))["d"] == 0)
        c_.execute("DELETE FROM mnt_settings WHERE key='reopen_banked'")
        c_.commit()
        schema._bank_legacy_reopens(c_)
        schema._bank_legacy_reopens(c_)
    finally:
        c_.close()
    dts = [one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (t_,))["d"] for t_ in (TL, TL2, TL3)]
    ck("created -> last test before the reopen (120), no test -> reopen (200), already banked untouched",
       dts == [120, 200, 40], dts)
    x("UPDATE mnt_tickets SET status='resolved', testing_done_at=? WHERE id=?", (ago(0), TL))
    svc.close_ticket(TL, MGR)
    d1 = one("SELECT total_downtime_min d FROM mnt_tickets WHERE id=?", (TL,))["d"]
    d2 = one("SELECT total_downtime_min d FROM mnt_machines WHERE id=?", (MR,))["d"]
    ck("close: 120 + reopen window 60 = 180, machine meter equals the ticket", d1 == 180 and d2 == 180, (d1, d2))

    print("\n(R2) public QR page: the signed-in fixer sees the refusal up front")
    OUT = mkuser("r2_out", "itsm_user")                  # no maint_view: not redirected to the screen
    tok3 = "R2TOKEN0003"
    MQ = machine("R2-QR3", token=tok3)
    TQ = ticket(MQ, status="testing", assigned_to=OUT["full_name"], repair_done_at=ago(5))
    page = client(OUT).get(f"/maintenance/q/{tok3}?lang=en").get_data(as_text=True)
    ck("fixer: refusal shown, no hand-back form",
       "You did this repair" in page and "/handback" not in page, page[-600:])
    page = anon("10.9.0.3").get(f"/maintenance/q/{tok3}?lang=en").get_data(as_text=True)
    ck("anonymous worker still gets the hand-back form", "/handback" in page and "You did this repair" not in page)

    print("\n(R3) search ranking")
    digits4 = digits[-4:]
    machine("SW-" + digits4, name="Ranker")
    res = search(cm, digits4)
    types = [r_["type"] for r_ in res]
    mpos = next((i for i, r_ in enumerate(res) if r_["type"] == "machine" and ("SW-" + digits4) in r_["name"]), None)
    tpos = next((i for i, r_ in enumerate(res) if r_["url"].endswith(own)), None)
    ck("a machine whose code holds the digits comes before a ticket whose number only holds them",
       None not in (mpos, tpos) and mpos < tpos, types[:10])
    ck("'pr-20' is not a spare-request hit (every SPR-2026-.. holds it)",
       not any(r_["type"] == "spare_request" for r_ in search(cm, "pr-20")))
    ck("an SPR is still found by its digits alone",
       any(r_["type"] == "spare_request" and r_["name"] == RQ for r_ in search(cm, RQ.split("-")[-1])))

    print("\n(R4) settings matrix, rule with no name")
    x("INSERT INTO mnt_approval_matrix (name,request_type,levels,active,created_at) VALUES (NULL,?,?,1,?)",
      ("spare_issue", "maintenance_manager", ago(0)))
    page = ca.get("/maintenance/settings").get_data(as_text=True)
    ck("no 'None' in the name column", 'data-loc-en="None"' not in page and "<b data-loc-en=\"\" " in page)

# ----------------------------------------------------------------------
print("\n(i18n) new keys")
I18N = ROOT / "app" / "static" / "i18n"
raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
dicts = {lg: json.loads(b_.decode("utf-8")) for lg, b_ in raw.items()}
k = "mf.pub_done_fixer"
ck("mf.pub_done_fixer in en / ar (Arabic) / tr (not English)",
   all(k in d for d in dicts.values()) and re.search(r"[\u0600-\u06ff]", dicts["ar"][k]) and dicts["tr"][k] != dicts["en"][k])
ck("three key sets identical", set(dicts["en"]) == set(dicts["ar"]) == set(dicts["tr"]))
ck("i18n files CRLF", all(b_.count(b"\n") == b_.count(b"\r\n") for b_ in raw.values()))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
print(f"PASS {len(PASS)} FAIL {len(FAIL)}")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
