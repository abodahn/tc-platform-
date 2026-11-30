# -*- coding: utf-8 -*-
"""
Reports from day one + technician time without a phone — executable proof, throwaway database.

Run:  python -m app.maintenance.tests_history_time

  1. history: parts issued to old tickets and straight to a machine, old tickets with no
     fault code (by old category, marked old), estimated time for old tickets with no
     mnt_labour (capped at 12 h, matched by full name or username, unknown name kept).
  2. no double counting: a ticket with BOTH labour rows and repair timestamps counts only
     the labour; a movement with ticket + machine counts once.
  3. manual time on the machine screen: managers only (worker / technician 403), inputs
     checked server-side, minutes land in labour_min and tech_time, only the adder deletes;
     its labour cost is charged exactly once (typed after a finish: at once; before: by the
     finish) and reversed on delete; closed tickets refuse new time.
  4. insights page + CSV show the history note, the old-category mark and the estimate.
  5. every new mf.* key in en/ar/tr, Arabic script, files CRLF.
All names and data are made up.
"""
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mhist_"))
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
from app.maintenance import machine_screen as ms                # noqa: E402

app = create_app()
app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
PASS, FAIL = [], []
ROOT = Path(__file__).resolve().parents[2]
FETCH = {"X-Requested-With": "fetch"}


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


def mkuser(username, role):
    from werkzeug.security import generate_password_hash
    x("INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, lang_pref, "
      "created_at) VALUES (?,?,?,?,1,'en','2026-01-01')",
      (username, generate_password_hash("x"), "T " + username, role))
    return dict(one("SELECT * FROM users WHERE username=?", (username,)))


def client(user):
    cl = app.test_client()
    with cl.session_transaction() as s:
        s["uid"] = user["id"]
        s["ep"] = 0
    cl.get("/maintenance/insights")
    with cl.session_transaction() as s:
        cl.tok = s.get("_csrf_token")
    return cl


def machine(code):
    return x("INSERT INTO mnt_machines (code,name,type,department,area,line_no,status,qr_token,is_active,"
             "created_at) VALUES (?,?,'Lockstitch','Production','Hall H','L9','running',?,1,'2026-01-01')",
             (code, "Test " + code, "MQR" + code.replace("-", "")))


def ticket(mid, status="closed", cat="mechanical", fc=None, who=None, start=None, done=None,
           created="2026-10-01 07:00:00"):
    n = one("SELECT COUNT(*) n FROM mnt_tickets")["n"] + 1
    return x("INSERT INTO mnt_tickets (ticket_no, machine_id, machine_code, area, line_no, issue_category, "
             "description, status, fault_code_id, assigned_to, repair_started_at, repair_done_at, is_active, "
             "created_at) VALUES (?,?,?,'Hall H','L9',?,'old fault',?,?,?,?,?,1,?)",
             ("HX-%04d" % n, mid, "HX", cat, status, fc, who, start, done, created))


def issue(sid, qty, tid=None, mid=None, when="2026-10-02 08:00:00"):
    x("INSERT INTO mnt_stock_movements (type,spare_id,qty,ticket_id,machine_id,created_at) "
      "VALUES ('issue',?,?,?,?,?)", (sid, -qty, tid, mid, when))


def by(rows, key, val):
    return next((r for r in rows if r.get(key) == val), None)


def run(fn, *a, **kw):
    c = get_db()
    try:
        return fn(c, *a, **kw)
    finally:
        c.close()


with app.app_context():
    MGR = mkuser("hx_mgr", "maintenance_manager")
    MGR2 = mkuser("hx_mgr2", "maintenance_manager")
    TECH = mkuser("hx_tech", "maintenance_technician")
    TECH2 = mkuser("hx_tech2", "maintenance_technician")
    WORKER = mkuser("hx_worker", "maintenance_requester")
    x("DELETE FROM mnt_tickets")          # the demo seed's tickets would blur the counts below
    x("DELETE FROM mnt_stock_movements WHERE type IN ('issue','return')")

    print("\n(1) history counted from day one")
    M1 = machine("HX-001")
    SP = x("INSERT INTO mnt_spare_parts (code,name,uom,stock_qty,avg_cost,is_active,created_at) "
           "VALUES ('HX-SP1','Fake belt','pcs',50,4,1,'2026-01-01')")
    sym = one("SELECT id FROM mnt_fault_codes WHERE code='sew_needle'")["id"]
    T1 = ticket(M1, cat="electrical", who="T hx_tech", start="2026-10-01 08:00:00", done="2026-10-01 09:30:00",
                created="2026-09-15 06:00:00")
    T2 = ticket(M1, cat="electrical", who="hx_tech2", start="2026-10-02 08:00:00", done="2026-10-03 14:00:00")
    T3 = ticket(M1, cat="motor", who="Old Fitter", start="2026-10-04 08:00:00", done="2026-10-04 08:45:00")
    ticket(M1, status="repair", who="hx_tech", start="2026-10-05 08:00:00", done="2026-10-05 09:00:00")  # still open
    issue(SP, 2, tid=T1, mid=M1)
    issue(SP, 3, mid=M1)                  # booked to the machine, no ticket

    parts = run(ms.top_parts, {}, money=False)
    p = by(parts, "spare_id", SP)
    ck("parts: ticket issue + machine-only issue both counted", p and p["qty"] == 5 and p["tickets"] == 1
       and p["machines"] == 1, p)
    ck("parts: no value without money", p and "value" not in p)
    ck("parts: value for money roles", by(run(ms.top_parts, {}, money=True), "spare_id", SP)["value"] == 20)
    ck("parts: machine filter", by(run(ms.top_parts, {"machine_id": M1}), "spare_id", SP)["qty"] == 5)
    ck("parts: area filter uses the machine for a no-ticket issue",
       by(run(ms.top_parts, {"area": "Hall H"}), "spare_id", SP)["qty"] == 5)
    ck("parts: date filter", not run(ms.top_parts, {"date_from": "2026-10-03"}))

    faults = run(ms.top_faults, {})
    el = by(faults, "category", "electrical")
    ck("faults: old tickets grouped by old category and marked old", el and el["n"] == 2 and el["old"] == 1
       and el["fault_code_id"] is None, el)

    tt = run(ms.tech_time, {})
    t1, t2, t3 = by(tt, "user_id", TECH["id"]), by(tt, "user_id", TECH2["id"]), by(tt, "name", "Old Fitter")
    ck("time: estimate matched by full name (90 min)", t1 and t1["minutes"] == 90 and t1["est_min"] == 90
       and t1["est_tickets"] == 1 and t1["tickets"] == 1, t1)
    ck("time: estimate matched by username, capped at 12 h", t2 and t2["minutes"] == 720 and t2["est_min"] == 720, t2)
    ck("time: unknown name kept as its own row", t3 and t3["user_id"] is None and t3["minutes"] == 45, t3)
    ck("time: open ticket not estimated", sum(r["est_tickets"] for r in tt) == 3, tt)
    ck("time: date filter on repair start", not by(run(ms.tech_time, {"date_from": "2026-10-02"}), "user_id", TECH["id"]))
    ck("history_since = the oldest ticket", run(ms.history_since) == "2026-09-15 06:00:00")

    print("\n(2) no double counting")
    T4 = ticket(M1, fc=sym, who="T hx_tech", start="2026-10-06 08:00:00", done="2026-10-06 14:00:00")
    x("INSERT INTO mnt_labour (ticket_id,user_id,username,started_at,ended_at,minutes,created_at) "
      "VALUES (?,?,?,'2026-10-06 08:00:00','2026-10-06 08:40:00',40,'2026-10-06')", (T4, TECH["id"], "hx_tech"))
    issue(SP, 1, tid=T4, mid=M1)
    t1 = by(run(ms.tech_time, {}), "user_id", TECH["id"])
    ck("time: a ticket with labour rows is not estimated too", t1["minutes"] == 130 and t1["est_min"] == 90
       and t1["tickets"] == 2, t1)
    p = by(run(ms.top_parts, {}), "spare_id", SP)
    ck("parts: ticket + machine on one movement counted once", p["qty"] == 6 and p["tickets"] == 2
       and p["machines"] == 1, p)
    nd = by(run(ms.top_faults, {}), "fault_code_id", sym)
    ck("faults: coded ticket not marked old", nd and nd["old"] == 0 and nd["n"] == 1, nd)

    print("\n(3) manual technician time")
    M2 = machine("HX-002")
    T5 = ticket(M2, status="repair", who="hx_tech", start="2026-10-07 08:00:00", done="2026-10-07 18:00:00")
    cm, cm2, ct, cw = client(MGR), client(MGR2), client(TECH), client(WORKER)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def post(cl, **form):
        return cl.post("/maintenance/m/HX-002/time", headers=FETCH,
                       data=dict({"_csrf": cl.tok, "ticket_id": T5, "action": "add", "tech_id": TECH["id"],
                                  "minutes": "50", "day": today, "note": "fixed belt"}, **form))

    html = cm.get("/maintenance/m/HX-002").get_data(as_text=True)
    ck("manager sees the 'record technician time' sheet", 'data-i18n="mf.log_time"' in html
       and 'value="%d">T hx_tech<' % TECH["id"] in html)
    ck("technician list has no plain worker", 'value="%d">' % WORKER["id"] not in html)
    ck("technician does not see it", 'mf.log_time' not in ct.get("/maintenance/m/HX-002").get_data(as_text=True))
    ck("plain worker: 403", post(cw).status_code == 403)
    ck("technician: 403", post(ct).status_code == 403)
    ck("no CSRF: 400", cm.post("/maintenance/m/HX-002/time", headers=FETCH,
                              data={"ticket_id": T5, "tech_id": TECH["id"], "minutes": "5", "day": today}).status_code == 400)
    for label, form, err in (("0 minutes", {"minutes": "0"}, "bad_minutes"),
                             ("721 minutes", {"minutes": "721"}, "bad_minutes"),
                             ("text minutes", {"minutes": "ten"}, "bad_minutes"),
                             ("future day", {"day": (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%d")}, "bad_date"),
                             ("bad day", {"day": "31/12/2026"}, "bad_date"),
                             ("two years ago", {"day": "2024-01-01"}, "bad_date"),
                             ("not a technician", {"tech_id": WORKER["id"]}, "bad_technician"),
                             ("no technician", {"tech_id": ""}, "bad_technician")):
        r = post(cm, **form)
        ck("refused: " + label, r.status_code == 400 and r.get_json()["error"] == err, (r.status_code, r.get_data(as_text=True)[:120]))
    ck("nothing written by refusals", not q("SELECT id FROM mnt_labour WHERE ticket_id=?", (T5,)))
    T6 = ticket(M1, status="repair")
    ck("ticket of another machine: 404", post(cm, ticket_id=T6).status_code == 404)

    r = post(cm)
    row = one("SELECT * FROM mnt_labour WHERE ticket_id=?", (T5,))
    ck("manual entry saved", r.status_code == 200 and r.get_json()["ok"] and row and row["source"] == "manual"
       and row["minutes"] == 50 and row["user_id"] == TECH["id"] and row["added_by"] == MGR["id"]
       and row["ended_at"] and row["note"] == "fixed belt", dict(row) if row else r.get_data(as_text=True))
    ck("manual minutes in the ticket's labour_min",
       one("SELECT labour_min FROM mnt_tickets WHERE id=?", (T5,))["labour_min"] == 50)
    post(cm, minutes="15", tech_id=TECH2["id"])
    ck("second entry adds up", one("SELECT labour_min FROM mnt_tickets WHERE id=?", (T5,))["labour_min"] == 65)
    ck("audited", one("SELECT COUNT(*) n FROM mnt_audit WHERE action='labour_manual_add' AND entity_id=?", (T5,))["n"] == 2)
    html = cm.get("/maintenance/m/HX-002").get_data(as_text=True)
    ck("entries listed with a delete button for the adder", 'mf.time_added' in html and html.count('value="delete"') == 2)
    ck("another manager sees no delete button", 'value="delete"' not in cm2.get("/maintenance/m/HX-002").get_data(as_text=True))

    x("UPDATE mnt_tickets SET status='closed' WHERE id=?", (T5,))
    t1 = by(run(ms.tech_time, {}), "user_id", TECH["id"])
    ck("manual minutes in tech_time, the ticket not estimated as well",
       t1["minutes"] == 180 and t1["est_min"] == 90 and t1["tickets"] == 3, t1)

    lid = row["id"]
    r = cm2.post("/maintenance/m/HX-002/time", headers=FETCH,
                 data={"_csrf": cm2.tok, "ticket_id": T5, "action": "delete", "labour_id": lid})
    ck("another manager cannot delete it (403)", r.status_code == 403 and r.get_json()["error"] == "not_yours"
       and one("SELECT id FROM mnt_labour WHERE id=?", (lid,)))
    r = cm.post("/maintenance/m/HX-002/time", headers=FETCH,
                data={"_csrf": cm.tok, "ticket_id": T5, "action": "delete", "labour_id": 999999})
    ck("unknown entry: 404", r.status_code == 404)
    r = cm.post("/maintenance/m/HX-002/time", headers=FETCH,
                data={"_csrf": cm.tok, "ticket_id": T5, "action": "delete", "labour_id": lid})
    ck("the adder deletes it", r.status_code == 200 and not one("SELECT id FROM mnt_labour WHERE id=?", (lid,)))
    ck("labour_min follows the delete", one("SELECT labour_min FROM mnt_tickets WHERE id=?", (T5,))["labour_min"] == 15)
    ck("delete audited", one("SELECT COUNT(*) n FROM mnt_audit WHERE action='labour_manual_delete'")["n"] == 1)
    tap = one("SELECT id FROM mnt_labour WHERE ticket_id=? AND source IS NULL", (T4,))["id"]
    r = cm.post("/maintenance/m/HX-001/time", headers=FETCH,
                data={"_csrf": cm.tok, "ticket_id": T4, "action": "delete", "labour_id": tap})
    ck("a screen-tap session cannot be deleted here", r.status_code == 404 and one("SELECT id FROM mnt_labour WHERE id=?", (tap,)))

    x("INSERT INTO mnt_settings (key,value) VALUES ('labour_rate_per_hour','60')")   # 1 per minute
    now_ = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def cost(tid):
        return one("SELECT COALESCE(cost,0) c FROM mnt_tickets WHERE id=?", (tid,))["c"]

    def add(tid, mins):
        return ms.add_manual_time(tid, TECH["id"], mins, today, "", MGR)

    TT = ticket(M2, status="testing", start=now_, done=now_)
    lid, err = add(TT, 120)
    ck("time typed while testing: cost posted at once", lid and cost(TT) == 120, (err, cost(TT)))
    TR = ticket(M2, status="repair", start=now_, done=now_)
    lid2, err = add(TR, 45)
    ck("time typed for today on a second repair round (before the last finish): cost posted at once",
       lid2 and cost(TR) == 45, (err, cost(TR)))
    cause = one("SELECT id FROM mnt_fault_codes WHERE kind='cause' ORDER BY id")["id"]
    ok, err = ms.finish_work(TR, cause, True, "", TECH)
    ck("... and the next finish does not charge it again", ok and cost(TR) == 45, (err, cost(TR)))
    ok, err = ms.delete_manual_time(lid, TT, MGR)
    ck("deleting time whose cost was posted reverses it", ok and cost(TT) == 0, (err, cost(TT)))
    TF = ticket(M2, status="repair", start=now_)
    lid3, err = add(TF, 30)
    ck("time typed before the first finish: no cost yet", lid3 and cost(TF) == 0, (err, cost(TF)))
    ok, err = ms.finish_work(TF, cause, True, "", TECH)
    ck("... the finish charges it once", ok and cost(TF) == 30, (err, cost(TF)))
    ok, err = ms.delete_manual_time(lid3, TF, MGR)
    ck("... deleting it after the finish reverses it", ok and cost(TF) == 0, (err, cost(TF)))
    TC = ticket(M2, status="closed")
    ck("closed ticket: no new time", add(TC, 10) == (None, "wrong_status"))
    x("DELETE FROM mnt_settings WHERE key='labour_rate_per_hour'")

    print("\n(4) insights page + CSV")
    html = cm.get("/maintenance/insights?tab=faults").get_data(as_text=True)
    ck("history note with the first date", 'mf.ins_since' in html and "2026-09-15" in html)
    ck("old category marked", 'data-i18n="mf.old_cat"' in html)
    html = cm.get("/maintenance/insights?tab=tech").get_data(as_text=True)
    ck("estimate marked on the tech tab", 'data-i18n="mf.est"' in html and 'mf.tech_est_note' in html)
    csv_ = cm.get("/maintenance/insights?tab=tech&export=csv").data.decode("utf-8-sig").splitlines()
    ck("tech CSV has est columns", csv_[0] == "name,username,tickets,minutes,est_min,est_tickets,avg_min"
       and any(l.startswith("Old Fitter,,1,45,45,1,") for l in csv_), csv_[:4])
    csv_ = cm.get("/maintenance/insights?tab=faults&export=csv").data.decode("utf-8-sig").splitlines()
    ck("faults CSV has the old column", csv_[0].split(",")[3] == "old")
    csv_ = ct.get("/maintenance/insights?tab=parts&export=csv").data.decode("utf-8-sig").splitlines()
    ck("parts CSV: no value column for a technician", "value" not in csv_[0] and any("HX-SP1" in l for l in csv_))

    print("\n(5) i18n")
    I18N = ROOT / "app" / "static" / "i18n"
    raw = {lg: (I18N / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
    dicts = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
    used = set()
    for t in ("machine_screen.html", "insights.html"):
        used |= set(re.findall(r"\bmf\.[a-z_]+", (ROOT / "app/templates/maintenance" / t).read_text("utf-8")))
    used |= {"mf.err_" + e for e in ("bad_minutes", "bad_date", "bad_technician", "not_yours", "bad_ticket_id",
                                      "ticket_not_found", "not_found")}
    used.discard("mf.stage_")
    used = {k for k in used if not k.endswith("_")}
    missing = sorted(k for k in used for lg in dicts if k not in dicts[lg])
    ck("every key in en, ar and tr", not missing, missing[:8])
    new = ("mf.log_time", "mf.minutes", "mf.day", "mf.save_time", "mf.time_added", "mf.delete", "mf.old_cat",
           "mf.est", "mf.ins_since", "mf.tech_est_note", "mf.err_bad_minutes", "mf.err_not_yours")
    ck("Arabic keys are Arabic script", all(re.search(r"[؀-ۿ]", dicts["ar"][k]) for k in new))
    ck("i18n files still CRLF", all(b.count(b"\n") == b.count(b"\r\n") for b in raw.values()))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
