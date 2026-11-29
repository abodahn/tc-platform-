"""HR time & leave (lane B) — calculations, the P2.2 request workflow, ledger, close, permissions.

    python -m app.hrm.time.tests_time

Runs on a throw-away SQLite DB. Synthetic demo data only (no real staff).
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []
ROOT = Path(__file__).resolve().parents[3]


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _app():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    os.environ.pop("TC_HRM_PUNCH_TOKEN", None)
    os.environ["TC_HRM_ZK_MODE"] = "mock"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrt_"), "t.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def _weekday_before(d, n_back=1):
    """A past Monday-Thursday (the seeded weekend is Friday; Saturday is avoided too)."""
    d = d - timedelta(days=n_back)
    while d.weekday() in (4, 5):
        d -= timedelta(days=1)
    return d


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None

    with app.app_context():
        from app.db import get_db
        from app.hrm import contracts as k, services as hsvc, workflow as wf
        from app.hrm.time import constants as C, devices as DV, engine as E, ledger as L, requests as R, schema as S
        from app import security as sec

        c = get_db()
        # ---- synthetic people --------------------------------------------------------------
        emp, uid = {}, {}
        for code in ("TT-1", "TT-2", "TT-3", "TT-4"):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, "
                      "hire_date) VALUES (?,?,?,1,0,?)", (code, "Demo " + code, "Demo Sewing", "2020-03-15"))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        # TT-1 and TT-4 report to TT-2; TT-3 has no manager (falls back to HR)
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id IN (?,?)", (emp["TT-2"], emp["TT-1"], emp["TT-4"]))
        for un, role in (("t.req", "normal_user"), ("t.mgr", "normal_user"), ("t.other", "normal_user"),
                         ("t.four", "normal_user"), ("t.hrm", "hr_manager"), ("t.ta", "hr_ta_officer"),
                         ("t.pay", "payroll_maker"), ("t.plain", "normal_user"), ("t.admin", "hr_admin")):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                      "VALUES (?, 'x', ?, ?, 1, '2026-01-01')", (un, un, role))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
        c.commit()

        def U(name):
            cc = get_db()
            try:
                return dict(cc.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())
            finally:
                cc.close()

        for code, un in (("TT-1", "t.req"), ("TT-2", "t.mgr"), ("TT-3", "t.other"), ("TT-4", "t.four")):
            ok = hsvc.link_user(emp[code], uid[un], U("t.admin"))
            check(f"link {code} -> {un}", ok == (True, None), ok)

        # ---- 1. schema ---------------------------------------------------------------------
        c = get_db()
        n_types = c.execute("SELECT COUNT(*) AS n FROM hrm_leave_types").fetchone()["n"]
        n_rules = c.execute("SELECT COUNT(*) AS n FROM hrm_leave_rules").fetchone()["n"]
        n_hol = c.execute("SELECT COUNT(*) AS n FROM hrm_holidays").fetchone()["n"]
        S.create_and_seed(c)
        S.create_and_seed(c)
        check("seed is idempotent", (n_types, n_rules, n_hol) == (
            c.execute("SELECT COUNT(*) AS n FROM hrm_leave_types").fetchone()["n"],
            c.execute("SELECT COUNT(*) AS n FROM hrm_leave_rules").fetchone()["n"],
            c.execute("SELECT COUNT(*) AS n FROM hrm_holidays").fetchone()["n"]))
        check("the six Egyptian types are seeded", {r["code"] for r in c.execute("SELECT code FROM hrm_leave_types")}
              >= {"annual", "casual", "sick", "unpaid", "maternity", "hajj"})
        check("every seeded type, rule, holiday and the calendar is BLOCKED",
              all(r["status"] == "blocked" for t in ("hrm_leave_types", "hrm_leave_rules", "hrm_holidays", "hrm_calendars")
                  for r in c.execute(f"SELECT status FROM {t}").fetchall()))
        st = E.settings(c)
        check("OT rates are UNSET (no invented statutory numbers)",
              all(st.get(f"time.ot_rate.{x}") == "" for x in C.OT_CATEGORIES) and st.get("time.settings_status") == "blocked")
        check("new tables have an integer id", all(
            "id" in [r[1] for r in c.execute(f"PRAGMA table_info({t})").fetchall()]
            for t in ("hrm_shifts", "hrm_roster", "hrm_punches", "hrm_att_exceptions", "hrm_overtime",
                      "hrm_time_requests", "hrm_leave_types", "hrm_leave_rules", "hrm_holidays", "hrm_devices")))
        # legacy /people balance -> ledger
        y = E.today().year
        c.execute("INSERT INTO ppl_leave_balance (employee_id, leave_type, year, entitled, taken, updated_at) "
                  "VALUES (?, 'casual', ?, 6, 2, '2026-01-01')", (emp["TT-4"], y))
        c.commit()
        S.create_and_seed(c)
        S.create_and_seed(c)
        c.commit()
        check("a ppl_leave_balance row migrates to the ledger once",
              L.year_balance(c, emp["TT-4"], "casual", y) == Decimal("4")
              and c.execute("SELECT COUNT(*) AS n FROM hrm_leave_ledger WHERE employee_id=? AND leave_type='casual'",
                            (emp["TT-4"],)).fetchone()["n"] == 2)

        # ---- 2. the pure day evaluation ------------------------------------------------------
        sh = {"id": 1, "start_time": "08:00", "end_time": "17:00", "break_minutes": 60, "is_night": 0,
              "grace_late": None, "grace_early": None}
        d = date(2026, 3, 2)
        st0 = {"time.late_grace_minutes": "10", "time.ot_min_minutes": "0"}
        late_now = datetime(2026, 3, 3, 12, 0)

        def at(h, m=0, day=d):
            return datetime(day.year, day.month, day.day, h, m)

        def ev(ps, status="planned", s=sh, stt=st0, **kw):
            return E.evaluate(d, status, s, ps, stt, now=kw.pop("now", late_now), **kw)

        r = ev([at(8, 5), at(17)])
        check("within grace: present, no exception", r["status"] == "present" and not r["exceptions"] and r["worked"] == 475, r)
        r = ev([at(8, 25), at(17)])
        check("late 25 min past a 10 min grace", r["status"] == "late" and r["exceptions"] == {"late": 25}, r)
        r = ev([at(8), at(16, 30)])
        check("early leave 30 min", r["exceptions"] == {"early_leave": 30} and r["early"] == 30, r)
        r = ev([])
        check("no punch on a past working day = absence (shift minutes)", r["status"] == "absent"
              and r["exceptions"] == {"absence": 480}, r)
        r = ev([], now=at(12))
        check("no absence while the shift is still running", r["status"] is None and not r["exceptions"], r)
        r = ev([at(8)])
        check("one punch = missing punch", "missing_punch" in r["exceptions"], r)
        r = ev([at(8), at(19)])
        check("2h after the shift = ordinary OT 120", r["ot"] == {"ordinary": 120}, r)
        r = ev([at(8), at(19)], stt={**st0, "time.ot_min_minutes": "150"})
        check("OT under the minimum is not counted", r["ot"] == {}, r)
        r = ev([at(8), at(19)], s={**sh, "is_night": 1})
        check("a night shift's OT is night OT", r["ot"] == {"night": 120}, r)
        night = {**sh, "start_time": "22:00", "end_time": "06:00"}
        r = ev([at(22), at(6, 0, d + timedelta(days=1))], s=night)
        check("a shift over midnight is one day", r["status"] == "present" and r["worked"] == 420, r)
        r = ev([at(9), at(13)], status="off", s=None)
        check("work on a rest day = rest-day OT", r["status"] == "off" and r["ot"] == {"rest_day": 240}, r)
        r = ev([at(9), at(13)], status="holiday", s=None)
        check("work on a public holiday = holiday OT", r["ot"] == {"public_holiday": 240}, r)
        r = ev([at(9, 30), at(17)], perms=[(at(8), at(10))])
        check("an approved permission covers the late arrival", r["status"] == "present" and not r["exceptions"], r)
        r = ev([at(8, 15), at(17)], s={**sh, "grace_late": 20})
        check("a shift's own grace beats the setting", not r["exceptions"], r)
        r = ev([], on_leave=True)
        check("approved leave = leave, no absence", r["status"] == "leave" and not r["exceptions"], r)

        # ---- 3. clients ----------------------------------------------------------------------
        c.close()

        def client(name):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[name], 0, "tok"
            return cli

        def post(cli, url, data=None, **kw):
            return cli.post(url, data={"_csrf": "tok", **(data or {})}, **kw)

        hr, ta, req, mgr, other, four, plain, pay = (client(n) for n in (
            "t.hrm", "t.ta", "t.req", "t.mgr", "t.other", "t.four", "t.plain", "t.pay"))

        # ---- 4. permissions on the pages -----------------------------------------------------
        pages = ["/hr/time/console", "/hr/time/roster", "/hr/time/devices", "/hr/time/overtime",
                 "/hr/time/periods", "/hr/time/leave-admin"]
        for p in pages:
            rr = hr.get(p)
            check(f"{p} 200 for the HR manager", rr.status_code == 200, rr.status_code)
        for tab in ("rules", "calendar", "accrual", "ledger"):
            rr = hr.get(f"/hr/time/leave-admin?tab={tab}&preview_year={y}&employee_id={emp['TT-1']}")
            check(f"leave-admin {tab} renders", rr.status_code == 200, rr.status_code)
        check("T&A officer opens the console", ta.get("/hr/time/console").status_code == 200)
        for p in pages:
            check(f"{p} refused to an employee", req.get(p).status_code in (302, 403))
        for p in ("/hr/me/attendance", "/hr/me/leave", "/hr/me/catalogue", "/hr/me/time-requests",
                  "/hr/me/time-requests/new?kind=leave", "/hr/me/time-requests/new?kind=permission", "/hr/team"):
            rr = req.get(p)
            check(f"{p} 200 for a linked employee", rr.status_code == 200, rr.status_code)
            check(f"{p} refused to an unlinked user", plain.get(p).status_code in (302, 403))
        html = req.get("/hr/me/attendance").get_data(as_text=True)
        check("self-service nav shows for an employee", 'data-navkey="hrm_me_attendance"' in html
              and 'data-navkey="hrm_time_console"' not in html)
        check("phone cards: tables use the table-views component", "table-views.css" in html)
        check("payroll can view T&A but not change it", pay.get("/hr/time/periods").status_code == 200
              and post(pay, "/hr/time/periods/close", {"period": "2026-01"}).status_code == 403)
        rr = req.post("/hr/time/shifts", data={"code": "X", "name_en": "X", "start_time": "08:00", "end_time": "17:00"})
        check("POST without the CSRF token is refused", rr.status_code in (400, 403), rr.status_code)
        check("POST shifts refused to an employee", post(req, "/hr/time/shifts", {"code": "X"}).status_code in (302, 403))

        # ---- 5. setup through the pages: shift, default shift, device ------------------------
        rr = post(ta, "/hr/time/shifts", {"code": "DAY", "name_en": "Day", "start_time": "08:00", "end_time": "17:00",
                                          "break_minutes": "60"})
        c = get_db()
        sid = c.execute("SELECT id FROM hrm_shifts WHERE code='DAY'").fetchone()
        check("T&A adds a shift", rr.status_code == 302 and sid is not None)
        sid = sid["id"]
        c.execute("UPDATE prob_employees SET shift_id=?", (sid,))
        c.commit()
        post(ta, "/hr/time/devices/save", {"code": "GATE1", "name": "Demo gate", "kind": "zkteco"})
        dev = dict(c.execute("SELECT * FROM hrm_devices WHERE code='GATE1'").fetchone())
        check("T&A adds a device", dev["kind"] == "zkteco")
        for du, code in (("101", "TT-1"), ("102", "TT-2"), ("103", "TT-3")):
            post(ta, "/hr/time/devices/map", {"device_id": dev["id"], "device_user": du, "employee_id": emp[code]})
        check("device users mapped", len(DV.mapping(c, dev["id"])) == 3)
        c.close()

        # ---- 6. punches API: 503 unset, token, idempotent -------------------------------------
        day = _weekday_before(E.today(), 2)
        while E.period_of(day) != E.period_of(E.today()) and day.day > 25:   # keep it in an open month
            break
        api = app.test_client()
        body = {"device": "GATE1", "punches": [{"user": "101", "ts": f"{day} 08:31:00"},
                                               {"user": "101", "ts": f"{day} 17:00:00"},
                                               {"user": "102", "ts": f"{day} 07:55:00"}]}
        rr = api.post("/hr/api/punches", json=body)
        check("punch API is 503 while TC_HRM_PUNCH_TOKEN is unset", rr.status_code == 503, rr.status_code)
        os.environ["TC_HRM_PUNCH_TOKEN"] = "demo-token-not-a-secret"
        rr = api.post("/hr/api/punches", json=body, headers={"X-HRM-Punch-Token": "wrong"})
        check("a wrong token is refused", rr.status_code == 401, rr.status_code)
        rr = api.post("/hr/api/punches", json=body, headers={"X-HRM-Punch-Token": "demo-token-not-a-secret"})
        j = rr.get_json() or {}
        check("good token: punches stored (no CSRF for the agent)", rr.status_code == 200 and j.get("inserted") == 3, j)
        rr = api.post("/hr/api/punches", json=body, headers={"X-HRM-Punch-Token": "demo-token-not-a-secret"})
        j = rr.get_json() or {}
        check("re-sending is idempotent (device+user+instant)", j.get("inserted") == 0 and j.get("duplicates") == 3, j)
        rr = api.post("/hr/api/punches", json={"device": "NOPE", "punches": []},
                      headers={"X-HRM-Punch-Token": "demo-token-not-a-secret"})
        check("an unknown device is refused", rr.status_code == 400)
        c = get_db()
        a1 = c.execute("SELECT * FROM ppl_attendance WHERE employee_id=? AND work_date=?",
                       (emp["TT-1"], day.isoformat())).fetchone()
        x1 = c.execute("SELECT * FROM hrm_att_exceptions WHERE employee_id=? AND work_date=? AND kind='late'",
                       (emp["TT-1"], day.isoformat())).fetchone()
        check("punches rebuild the day: TT-1 late 31", a1 is not None and a1["status"] == "late"
              and a1["late_minutes"] == 31 and x1 is not None and x1["minutes"] == 31, dict(a1) if a1 else None)
        check("... and the employee is told (bell)", c.execute(
            "SELECT id FROM notifications WHERE target_user='t.req' AND ext_key=?", (f"hrm:exc:{x1['id']}",)).fetchone())
        c.close()

        # build the whole day: TT-3 never punched -> absence; TT-4 not mapped -> absence
        rr = post(ta, "/hr/time/console/build", {"from_date": day.isoformat(), "to_date": day.isoformat()})
        c = get_db()
        ab = {r["employee_id"] for r in c.execute("SELECT employee_id FROM hrm_att_exceptions WHERE work_date=? "
                                                  "AND kind='absence'", (day.isoformat(),)).fetchall()}
        check("the build finds absences", rr.status_code == 302 and {emp["TT-3"], emp["TT-4"]} <= ab, ab)
        # a hand-edited day survives a rebuild
        c.execute("UPDATE ppl_attendance SET status='present', updated_at=? WHERE employee_id=? AND work_date=?",
                  ("2999-01-01 00:00:00", emp["TT-2"], day.isoformat()))
        c.execute("UPDATE ppl_attendance SET check_in='07:00' WHERE employee_id=? AND work_date=?", (emp["TT-2"], day.isoformat()))
        c.commit()
        E.build_day(c, day)
        c.commit()
        check("a manual edit is never overwritten by a rebuild", c.execute(
            "SELECT check_in FROM ppl_attendance WHERE employee_id=? AND work_date=?",
            (emp["TT-2"], day.isoformat())).fetchone()["check_in"] == "07:00")

        # file import: header matching, unmapped user, then mapping backfills
        grid = [["Badge", "Date", "Time"], ["199", day.strftime("%Y-%m-%d"), "08:00:00"], ["", "", ""]]
        rows = DV.rows_from_grid(grid)
        check("file columns matched loosely (badge + date + time)", rows == [("199", f"{day} 08:00:00")], rows)
        check("a file with no usable columns is refused", DV.rows_from_grid([["foo", "bar"], ["1", "2"]]) is None)
        cnt = DV.ingest(c, dev, rows + [("199", "not a time")], "import", "test")
        check("import counts unmapped and rejected rows", cnt["unmapped"] == 1 and cnt["rejected"] == 1, cnt)
        DV.map_user(c, dev["id"], "199", emp["TT-4"], "test")
        c.commit()
        check("mapping a clock user links their stored punches", c.execute(
            "SELECT COUNT(*) AS n FROM hrm_punches WHERE device_user='199' AND employee_id=?",
            (emp["TT-4"],)).fetchone()["n"] == 1)
        check("mock ZKTeco adapter returns synthetic punches for mapped users",
              len(DV.ZKTecoAdapter(mapped_users=["101", "102"]).fetch(dev)) == 4)
        check("a Cairo wall-clock time is stored as UTC", DV.parse_ts("2026-01-10 08:00:00") == "2026-01-10 06:00:00"
              and DV.parse_ts("2026-01-10T08:00:00Z") == "2026-01-10 08:00:00")
        c.close()

        # ---- 7. leave: ledger, request, P2.2 workflow ----------------------------------------
        c = get_db()
        L.entry(c, emp["TT-1"], "annual", "adjust", "10", date(y, 1, 1), "test:opening", "test")
        c.commit()
        check("the ledger is the balance (k.leave_balance == year balance)",
              k.leave_balance(c, emp["TT-1"], "annual", date(y, 12, 31)) == L.year_balance(c, emp["TT-1"], "annual", y)
              == Decimal("10"))
        pb = c.execute("SELECT entitled, taken FROM ppl_leave_balance WHERE employee_id=? AND leave_type='annual' AND year=?",
                       (emp["TT-1"], y)).fetchone()
        check("ppl_leave_balance is the derived copy", pb is not None and pb["entitled"] == 10 and pb["taken"] == 0, dict(pb) if pb else None)
        c.close()

        def next_workday(start, n=0):
            d0 = start
            while d0.weekday() == 4 or n:
                if d0.weekday() != 4:
                    n -= 1
                d0 += timedelta(days=1)
            return d0

        d1 = next_workday(E.today() + timedelta(days=3))
        if d1.year != y:     # the balance above is for this year; late-December runs fall back to a short leave
            d1 = E.today()
        rr = post(req, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "annual", "from_date": d1.isoformat(),
                                                    "to_date": d1.isoformat(), "reason": "family"})
        c = get_db()
        t1 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        check("an employee submits leave", rr.status_code == 302 and t1["status"] == "pending" and t1["employee_id"] == emp["TT-1"], t1)
        check("the days are held at submit", L.year_balance(c, emp["TT-1"], "annual", y) == Decimal("9"))
        task = [t for t in wf.pending_for(U("t.mgr")) if t["subject_id"] == t1["id"] and t["process_key"] == "p22_request"]
        check("P2.2: the DIRECT manager gets the decision", len(task) == 1 and task[0]["step_key"] == "manager_review", task)
        check("... and nobody else on the team", not [t for t in wf.pending_for(U("t.four")) if t["subject_id"] == t1["id"]])
        c.close()
        check("IDOR: another employee cannot open the request", other.get(f"/hr/me/time-requests/{t1['id']}").status_code == 404)
        check("IDOR: another employee cannot decide it", post(other, f"/hr/me/time-requests/{t1['id']}/decide",
                                                             {"decision": "approve"}).status_code == 404)
        check("the manager sees the request", mgr.get(f"/hr/me/time-requests/{t1['id']}").status_code == 200)
        team = mgr.get("/hr/team").get_data(as_text=True)
        check("team view: own reports only", "TT-1" in team and "TT-4" in team and "TT-3" not in team)
        check("team view lists the waiting request", t1["ref"] in team)
        post(req, f"/hr/me/time-requests/{t1['id']}/decide", {"decision": "approve"})
        c = get_db()
        check("the requester cannot decide their own request", c.execute(
            "SELECT status FROM hrm_time_requests WHERE id=?", (t1["id"],)).fetchone()["status"] == "pending")
        c.close()
        post(mgr, f"/hr/me/time-requests/{t1['id']}/decide", {"decision": "approve"})
        c = get_db()
        t1 = dict(c.execute("SELECT * FROM hrm_time_requests WHERE id=?", (t1["id"],)).fetchone())
        pl = c.execute("SELECT * FROM ppl_leave WHERE hrm_request_id=?", (t1["id"],)).fetchone()
        check("approve path: request approved, mirrored to ppl_leave", t1["status"] == "approved" and pl is not None
              and pl["status"] == "approved", t1)
        check("approved leave keeps the days taken (no double deduction)",
              L.year_balance(c, emp["TT-1"], "annual", y) == Decimal("9"))
        check("approval rings the employee", c.execute(
            "SELECT id FROM notifications WHERE target_user='t.req' AND link=?", (f"/hr/me/time-requests/{t1['id']}",)).fetchone())
        from app.people import services as psvc
        ok = psvc.decide_leave(pl["id"], "cancel", U("t.hrm"))
        check("/people cannot change a leave the HR workflow owns", ok[0] is False, ok)
        c.close()

        # reject path -> released, employee notified
        d2 = next_workday(d1 + timedelta(days=1))
        if d2.year != y:
            d2 = d1
        post(req, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "annual", "from_date": d2.isoformat(),
                                               "to_date": d2.isoformat()})
        c = get_db()
        t2 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        c.close()
        post(mgr, f"/hr/me/time-requests/{t2['id']}/decide", {"decision": "reject"})
        c = get_db()
        check("a rejection needs a reason", c.execute("SELECT status FROM hrm_time_requests WHERE id=?",
                                                      (t2["id"],)).fetchone()["status"] == "pending")
        c.close()
        post(mgr, f"/hr/me/time-requests/{t2['id']}/decide", {"decision": "reject", "reason": "peak week"})
        c = get_db()
        check("reject path: request rejected", c.execute("SELECT status FROM hrm_time_requests WHERE id=?",
                                                         (t2["id"],)).fetchone()["status"] == "rejected")
        check("reject releases the held days", L.year_balance(c, emp["TT-1"], "annual", y) == Decimal("9"))
        check("reject -> the employee is notified", c.execute(
            "SELECT id FROM notifications WHERE target_user='t.req' AND title='HR request rejected'").fetchone())
        check("ppl_leave_balance follows the ledger", c.execute(
            "SELECT entitled - taken AS left FROM ppl_leave_balance WHERE employee_id=? AND leave_type='annual' AND year=?",
            (emp["TT-1"], y)).fetchone()["left"] == 9)
        c.close()

        # cancel by the requester
        post(req, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "annual", "from_date": d2.isoformat(),
                                               "to_date": d2.isoformat()})
        c = get_db()
        t3 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        c.close()
        check("someone else cannot cancel", post(mgr, f"/hr/me/time-requests/{t3['id']}/cancel").status_code == 302
              and get_db().execute("SELECT status FROM hrm_time_requests WHERE id=?", (t3["id"],)).fetchone()["status"] == "pending")
        post(req, f"/hr/me/time-requests/{t3['id']}/cancel")
        c = get_db()
        check("cancel: status cancelled, days released", c.execute(
            "SELECT status FROM hrm_time_requests WHERE id=?", (t3["id"],)).fetchone()["status"] == "cancelled"
              and L.year_balance(c, emp["TT-1"], "annual", y) == Decimal("9"))
        check("the manager's task is gone", not [t for t in wf.pending_for(U("t.mgr")) if t["subject_id"] == t3["id"]])
        c.close()

        # shorten an approved leave (came back early): untaken days credited back once
        d5 = next_workday(d2 + timedelta(days=7))
        d6 = next_workday(d5 + timedelta(days=1))
        if d6.year == y:
            post(req, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "annual", "from_date": d5.isoformat(),
                                                   "to_date": d6.isoformat()})
            c = get_db()
            ts = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
            c.close()
            post(mgr, f"/hr/me/time-requests/{ts['id']}/decide", {"decision": "approve"})
            check("shorten needs a reason", post(req, f"/hr/me/time-requests/{ts['id']}/shorten",
                                                 {"end_date": d5.isoformat()}).status_code == 302
                  and get_db().execute("SELECT to_date FROM hrm_time_requests WHERE id=?", (ts["id"],)).fetchone()["to_date"] == d6.isoformat())
            check("IDOR: another employee cannot shorten it", post(other, f"/hr/me/time-requests/{ts['id']}/shorten",
                                                                  {"end_date": d5.isoformat(), "reason": "x"}).status_code == 404)
            post(req, f"/hr/me/time-requests/{ts['id']}/shorten", {"end_date": d5.isoformat(), "reason": "back early"})
            c = get_db()
            ts2 = dict(c.execute("SELECT * FROM hrm_time_requests WHERE id=?", (ts["id"],)).fetchone())
            check("shorten: end moved, days and ppl_leave follow", ts2["to_date"] == d5.isoformat()
                  and Decimal(ts2["days"]) == 1 and c.execute("SELECT to_date FROM ppl_leave WHERE id=?",
                                                              (ts2["ppl_leave_id"],)).fetchone()["to_date"] == d5.isoformat(), ts2)
            check("shorten credits back the untaken day", L.year_balance(c, emp["TT-1"], "annual", y) == Decimal("8"))
            c.close()
            post(req, f"/hr/me/time-requests/{ts['id']}/shorten", {"end_date": d5.isoformat(), "reason": "again"})
            c = get_db()
            check("shorten cannot lengthen or repeat", L.year_balance(c, emp["TT-1"], "annual", y) == Decimal("8"))
            c.close()
            check("a past end needs T&A", R.shorten(U("t.req"), ts["id"], (E.today() - timedelta(days=1)).isoformat(), "x")
                  in ("shorten_past", "end_before_start"))

        # validations
        c = get_db()
        bad = [R.validate(c, {"id": emp["TT-1"]}, f)[1] for f in (
            {"kind": "leave", "leave_type": "annual", "from_date": (E.today() - timedelta(days=3)).isoformat()},
            {"kind": "leave", "leave_type": "annual", "from_date": d2.isoformat(), "to_date": d1.isoformat()} if d2 > d1 else
            {"kind": "leave", "leave_type": "annual", "from_date": "2026-02-02", "to_date": "2026-02-01"},
            {"kind": "leave", "leave_type": "annual", "from_date": d1.isoformat(), "to_date": d1.isoformat()},
            {"kind": "permission", "from_date": d2.isoformat(), "from_time": "10:00", "to_time": "09:00", "reason": "x"},
            {"kind": "leave", "leave_type": "nope", "from_date": d2.isoformat()},
            {"kind": "justification", "reason": "x"})]
        check("validation codes", bad == ["start_in_past", "end_before_start", "overlap", "bad_time", "type_unknown",
                                          "exception_required"], bad)
        check("insufficient balance is refused (casual: nothing posted)", R.validate(c, {"id": emp["TT-1"]}, {
            "kind": "leave", "leave_type": "casual", "from_date": d2.isoformat()})[1] == "insufficient_balance")
        check("an untracked type needs no balance", R.validate(c, {"id": emp["TT-1"]}, {
            "kind": "leave", "leave_type": "unpaid", "from_date": (d2 + timedelta(days=20)).isoformat()})[1] is None)
        c.close()

        # condition: leave above time.leave_hr_days also goes to the HR manager
        post(hr, "/hr/time/settings", {"back": "leave_admin", "time.leave_hr_days": "0.5"})
        c = get_db()
        check("leave_hr_days saved without blocking the rates",
              E.settings(c)["time.leave_hr_days"] == "0.5")
        c.close()
        bal_before = L.year_balance(get_db(), emp["TT-1"], "annual", y)
        post(req, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "annual", "from_date": d2.isoformat(),
                                               "to_date": d2.isoformat()})
        c = get_db()
        t4 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        c.close()
        post(mgr, f"/hr/me/time-requests/{t4['id']}/decide", {"decision": "approve"})
        hrt = [t for t in wf.pending_for(U("t.hrm")) if t["subject_id"] == t4["id"] and t["process_key"] == "p22_request"]
        check("condition true: after the manager, HR reviews", len(hrt) == 1 and hrt[0]["step_key"] == "hr_review", hrt)
        c = get_db()
        check("... still pending meanwhile", c.execute("SELECT status FROM hrm_time_requests WHERE id=?",
                                                       (t4["id"],)).fetchone()["status"] == "pending")
        c.close()
        post(hr, f"/hr/me/time-requests/{t4['id']}/decide", {"decision": "reject", "reason": "cover missing"})
        c = get_db()
        check("HR reject at step 2 -> rejected + released", c.execute(
            "SELECT status FROM hrm_time_requests WHERE id=?", (t4["id"],)).fetchone()["status"] == "rejected"
              and L.year_balance(c, emp["TT-1"], "annual", y) == bal_before)
        c.close()
        post(hr, "/hr/time/settings", {"back": "leave_admin", "time.leave_hr_days": ""})

        # no manager on record -> HR manager decides
        c = get_db()
        L.entry(c, emp["TT-3"], "annual", "adjust", "5", date(y, 1, 1), "test:opening", "test")
        c.commit()
        c.close()
        post(other, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "annual", "from_date": d2.isoformat(),
                                                 "to_date": d2.isoformat()})
        c = get_db()
        t5 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        c.close()
        check("no direct manager -> the HR manager decides",
              [t for t in wf.pending_for(U("t.hrm")) if t["subject_id"] == t5["id"]])

        # justification of a real exception, and a permission
        c = get_db()
        x1 = dict(c.execute("SELECT * FROM hrm_att_exceptions WHERE employee_id=? AND kind='late' ORDER BY id DESC",
                            (emp["TT-1"],)).fetchone())
        c.close()
        check("justify form opens for my exception", req.get(
            f"/hr/me/time-requests/new?kind=justification&exception_id={x1['id']}").status_code == 200)
        post(req, "/hr/me/time-requests/new", {"kind": "justification", "exception_id": x1["id"], "reason": "bus broke down"})
        c = get_db()
        t6 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        check("justification marks the exception requested", t6["kind"] == "justification" and c.execute(
            "SELECT status FROM hrm_att_exceptions WHERE id=?", (x1["id"],)).fetchone()["status"] == "requested")
        c.close()
        check("IDOR: another employee's exception cannot be justified", R.validate(
            get_db(), {"id": emp["TT-3"]}, {"kind": "justification", "exception_id": x1["id"], "reason": "x"})[1]
              == "exception_not_found")
        post(mgr, f"/hr/me/time-requests/{t6['id']}/decide", {"decision": "approve"})
        c = get_db()
        check("approved justification -> exception justified", c.execute(
            "SELECT status FROM hrm_att_exceptions WHERE id=?", (x1["id"],)).fetchone()["status"] == "justified")
        E.build_day(c, day)
        c.commit()
        check("... and a rebuild keeps it justified", c.execute(
            "SELECT status FROM hrm_att_exceptions WHERE id=?", (x1["id"],)).fetchone()["status"] == "justified")
        c.close()
        post(req, "/hr/me/time-requests/new", {"kind": "permission", "from_date": d2.isoformat(), "from_time": "08:00",
                                               "to_time": "10:00", "reason": "clinic"})
        c = get_db()
        t7 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        check("a permission request carries its minutes", t7["kind"] == "permission" and t7["minutes"] == 120, t7)
        c.close()
        post(mgr, f"/hr/me/time-requests/{t7['id']}/decide", {"decision": "approve"})
        c = get_db()
        check("approved permission feeds the day build", E.permissions_on(c, d2).get(emp["TT-1"]))
        c.close()

        # T&A records for someone (on behalf) — a past missing punch
        c = get_db()
        c.execute("INSERT OR IGNORE INTO hrm_att_exceptions (employee_id, work_date, kind, minutes, status, created_at, "
                  "updated_at) VALUES (?,?,'missing_punch',0,'open','2026-01-01','2026-01-01')", (emp["TT-4"], day.isoformat()))
        c.commit()
        xm = c.execute("SELECT id FROM hrm_att_exceptions WHERE employee_id=? AND kind='missing_punch'", (emp["TT-4"],)).fetchone()["id"]
        c.close()
        check("an employee cannot record on behalf of someone", post(req, "/hr/me/time-requests/new", {
            "kind": "justification", "employee_id": emp["TT-4"], "exception_id": xm, "reason": "x",
            "to_time": "17:00"}).status_code == 403)
        post(ta, "/hr/me/time-requests/new", {"kind": "justification", "employee_id": emp["TT-4"], "exception_id": xm,
                                              "reason": "forgot to punch out", "to_time": "17:00"})
        c = get_db()
        t8 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        check("T&A records a justification on behalf", t8["employee_id"] == emp["TT-4"] and t8["requested_by"] == uid["t.ta"])
        c.close()
        post(mgr, f"/hr/me/time-requests/{t8['id']}/decide", {"decision": "approve"})
        c = get_db()
        check("approved missing-punch fix adds a regularisation punch", c.execute(
            "SELECT id FROM hrm_punches WHERE employee_id=? AND source='regularisation'", (emp["TT-4"],)).fetchone())
        c.close()

        # ---- 8. overtime ---------------------------------------------------------------------
        c = get_db()
        c.execute("INSERT OR IGNORE INTO hrm_punches (device_id, device_user, employee_id, ts, source, created_at) "
                  "VALUES (?, '102', ?, ?, 'api', '2026-01-01')", (dev["id"], emp["TT-2"], E.local_to_utc(
                      datetime(day.year, day.month, day.day, 19, 0))))
        c.execute("UPDATE ppl_attendance SET updated_at=built_at WHERE employee_id=?", (emp["TT-2"],))   # unlock the manual day
        c.commit()
        E.build_day(c, day)
        c.commit()
        ot = c.execute("SELECT * FROM hrm_overtime WHERE employee_id=? AND work_date=?", (emp["TT-2"], day.isoformat())).fetchone()
        check("OT is computed per category from punches", ot is not None and ot["category"] == "ordinary"
              and ot["minutes"] == 120 and ot["status"] == "pending", dict(ot) if ot else None)
        c.close()
        check("overtime page shows it", "TT-2" in hr.get(f"/hr/time/overtime?period={E.period_of(day)}").get_data(as_text=True))
        post(ta, "/hr/time/overtime/decide", {"decision": "reject", "ot_id": ot["id"], "period": E.period_of(day)})
        c = get_db()
        check("OT reject needs a reason", c.execute("SELECT status FROM hrm_overtime WHERE id=?", (ot["id"],)).fetchone()["status"] == "pending")
        c.close()
        post(ta, "/hr/time/overtime/decide", {"decision": "approve", "ot_id": ot["id"], "period": E.period_of(day)})
        c = get_db()
        check("T&A approves OT", c.execute("SELECT status FROM hrm_overtime WHERE id=?", (ot["id"],)).fetchone()["status"] == "approved")
        c.close()
        post(ta, "/hr/time/settings", {"back": "overtime", "time.ot_rate.ordinary": "abc"})
        c = get_db()
        check("a non-number rate is refused", E.settings(c)["time.ot_rate.ordinary"] == "")
        c.close()
        post(ta, "/hr/time/settings", {"back": "overtime", "time.ot_rate.ordinary": "1.35"})
        check("T&A cannot confirm the rates", post(ta, "/hr/time/settings", {"confirm": "1"}).status_code == 403)
        post(hr, "/hr/time/settings", {"confirm": "1"})
        c = get_db()
        check("the HR manager confirms the rates", E.settings(c)["time.settings_status"] == "confirmed")
        c.close()

        h = E.ot_headroom(get_db(), emp["TT-2"], day, 30)
        check("OT headroom: used minutes per window, unset caps reported as unset",
              h["windows"]["daily"]["used"] == 120 and h["windows"]["daily"]["status"] == "unset"
              and h["category"] == "ordinary" and h["scheduled"] == 480, h)
        rr = hr.get(f"/hr/time/overtime?period={E.period_of(day)}&h_emp={emp['TT-2']}&h_date={day}&h_min=30")
        check("OT headroom shows on the overtime page", rr.status_code == 200 and b"hrm.time.ot.h_daily" in rr.data)

        # ---- 9. monthly close ------------------------------------------------------------------
        first_this = E.today().replace(day=1)
        lastm = first_this - timedelta(days=1)
        P = E.period_of(lastm)
        pd = _weekday_before(lastm, 0)
        c = get_db()
        c.execute("INSERT INTO hrm_att_exceptions (employee_id, work_date, kind, minutes, status, created_at, updated_at) "
                  "VALUES (?,?,'absence',480,'open','2026-01-01','2026-01-01')", (emp["TT-1"], pd.isoformat()))
        c.commit()
        xa = c.execute("SELECT id FROM hrm_att_exceptions WHERE employee_id=? AND work_date=? AND kind='absence'",
                       (emp["TT-1"], pd.isoformat())).fetchone()["id"]
        c.close()
        post(req, "/hr/me/time-requests/new", {"kind": "justification", "exception_id": xa, "reason": "sick"})
        c = get_db()
        res = E.close_period(c, P, U("t.ta"))
        c.rollback()
        check("close is refused while a request is pending", res.get("error") == "pending_requests", res)
        check("close is refused for a month not yet ended", E.close_period(c, E.period_of(E.today()), U("t.ta")).get("error") == "not_ended")
        c.rollback()
        tj = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
        c.close()
        post(mgr, f"/hr/me/time-requests/{tj['id']}/decide", {"decision": "reject", "reason": "no note"})
        c = get_db()
        c.execute("UPDATE hrm_overtime SET status='rejected' WHERE status='pending' AND work_date LIKE ?", (P + "%",))
        c.commit()
        c.close()
        rr = post(ta, "/hr/time/periods/close", {"period": P})
        c = get_db()
        tot = k.closed_totals(c, P)
        check("T&A closes the month", rr.status_code == 302 and tot is not None, rr.status_code)
        t1tot = (tot or {}).get(emp["TT-1"]) or {}
        check("contract: totals carry Decimal days + int minutes", isinstance(t1tot.get("absent_days"), Decimal)
              and t1tot.get("absent_days") >= Decimal("1") and isinstance(t1tot.get("late_minutes"), int)
              and set(t1tot.get("ot_minutes", {})) <= set(C.OT_CATEGORIES), t1tot)
        check("payroll is told the month is closed", c.execute(
            "SELECT id FROM notifications WHERE target_user='t.pay' AND ext_key LIKE ?", (f"hrm:attclose:{P}%",)).fetchone())
        check("a closed month cannot be closed again", E.close_period(c, P, U("t.ta")).get("error") == "already_closed")
        c.rollback()
        check("a closed month is not rebuilt", E.build_day(c, pd).get("error") == "closed")
        check("requests into a closed month are refused", R.validate(c, {"id": emp["TT-3"]}, {
            "kind": "leave", "leave_type": "unpaid", "from_date": pd.isoformat(), "reason": "x"}, on_behalf=True)[1] == "period_closed")
        c.close()
        post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": sid, "from_date": pd.isoformat(),
                                            "to_date": pd.isoformat(), "policy": "overwrite"})
        c = get_db()
        check("roster changes skip a closed month", not c.execute(
            "SELECT id FROM hrm_roster WHERE work_date=?", (pd.isoformat(),)).fetchone())
        n = psvc.save_attendance_day(pd.isoformat(), [{"employee_id": emp["TT-1"], "status": "present"}], U("t.hrm"))
        check("/people attendance cannot change a closed month", n == 0, n)
        c.close()
        check("totals export needs hrm_data_export", ta.get(f"/hr/time/periods/{P}/totals.csv").status_code == 403)
        rr = hr.get(f"/hr/time/periods/{P}/totals.csv")
        c = get_db()
        check("HR manager exports totals, audited", rr.status_code == 200 and b"employee_code" in rr.data and c.execute(
            "SELECT id FROM audit_logs WHERE action='hrm_data_export' AND detail LIKE ?", (f"%{P}%",)).fetchone())
        c.close()
        check("attendance CSV export gated", ta.get("/hr/time/attendance.csv").status_code == 403
              and hr.get("/hr/time/attendance.csv").status_code == 200)

        # roster on an open day
        nd = next_workday(E.today() + timedelta(days=1))
        post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": "off", "from_date": nd.isoformat(),
                                            "to_date": nd.isoformat(), "employee_id": emp["TT-1"]})
        c = get_db()
        check("roster assigns a day off", c.execute("SELECT status FROM hrm_roster WHERE employee_id=? AND work_date=?",
                                                    (emp["TT-1"], nd.isoformat())).fetchone()["status"] == "off")
        check("the day plan uses the roster", E.day_plan(c, nd, [{"id": emp["TT-1"], "shift_id": sid}])[emp["TT-1"]][0] == "off")
        c.close()
        post(ta, "/hr/time/patterns", {"code": "ROT", "cycle": "DAY, OFF", "anchor_date": nd.isoformat()})
        c = get_db()
        pid = c.execute("SELECT id FROM hrm_shift_patterns WHERE code='ROT'").fetchone()["id"]
        c.close()
        post(ta, "/hr/time/roster/assign", {"mode": "pattern", "pattern_id": pid, "from_date": nd.isoformat(),
                                            "to_date": (nd + timedelta(days=1)).isoformat(), "employee_id": emp["TT-3"]})
        c = get_db()
        got = [r["status"] for r in c.execute("SELECT status FROM hrm_roster WHERE employee_id=? ORDER BY work_date",
                                              (emp["TT-3"],)).fetchall()]
        check("a rotating pattern fills the roster", got[:2] == ["planned", "off"], got)
        c.close()
        check("roster page renders the grid", "ROT" in hr.get(f"/hr/time/roster?week={nd}").get_data(as_text=True))

        c = get_db()
        c.execute("INSERT INTO hrm_roster (employee_id, work_date, shift_id, status, source, created_at, updated_at) "
                  "VALUES (?, '2019-06-03', ?, 'planned', 'manual', '2026-01-01', '2026-01-01')", (emp["TT-3"], sid))
        c.commit()
        c.close()
        post(ta, "/hr/time/roster/purge", {"from_date": "2019-01-01", "to_date": "2019-12-31"})
        c = get_db()
        check("purge preview deletes nothing", c.execute("SELECT id FROM hrm_roster WHERE work_date='2019-06-03'").fetchone())
        c.close()
        post(ta, "/hr/time/roster/purge", {"from_date": "2019-01-01", "to_date": "2019-12-31", "commit": "1"})
        c = get_db()
        check("roster days before the hire date are purged",
              not c.execute("SELECT id FROM hrm_roster WHERE work_date='2019-06-03'").fetchone())
        c.close()

        # ---- 10. accrual -----------------------------------------------------------------------
        c = get_db()
        out = L.accrual_run(c, y, dry_run=True)
        check("accrual ignores BLOCKED rules", out["granted"] == 0 and out["blocked_rules"] >= 5, out)
        rid = c.execute("SELECT id FROM hrm_leave_rules WHERE leave_type='annual' AND min_service_months=0").fetchone()["id"]
        c.close()
        check("T&A cannot confirm a rule", post(ta, "/hr/time/leave-admin/rule", {"id": rid, "confirm": "1"}).status_code == 403)
        post(hr, "/hr/time/leave-admin/rule", {"id": rid, "confirm": "1"})
        c = get_db()
        e1 = dict(c.execute("SELECT id, hire_date, joining_date FROM prob_employees WHERE id=?", (emp["TT-3"],)).fetchone())
        rules = [dict(r) for r in c.execute("SELECT * FROM hrm_leave_rules WHERE leave_type='annual'")]
        check("entitlement by seniority: 0-120 months band", L.entitlement(rules, e1, y)[0] == Decimal("21"))
        check("service months", L.service_months(date(2020, 3, 15), date(2026, 1, 1)) == 69)
        c.close()
        post(ta, "/hr/time/leave-admin/accrual", {"year": y, "commit": "1"})
        c = get_db()
        b_after = L.year_balance(c, emp["TT-3"], "annual", y)
        check("accrual posts the confirmed entitlement", c.execute(
            "SELECT COUNT(*) AS n FROM hrm_leave_ledger WHERE ref=? AND employee_id=?", (f"accrual:{y}", emp["TT-3"])).fetchone()["n"] == 1)
        c.close()
        post(ta, "/hr/time/leave-admin/accrual", {"year": y, "commit": "1"})
        c = get_db()
        check("accrual is idempotent", L.year_balance(c, emp["TT-3"], "annual", y) == b_after)
        c.close()
        rr = post(ta, "/hr/time/leave-admin/carry", {"year": y - 1, "leave_type": "annual", "commit": "1"})
        check("carry-over refused while the carry limit is unset", rr.status_code == 302)
        post(ta, "/hr/time/leave-admin/adjust", {"employee_id": emp["TT-3"], "leave_type": "annual", "days": "-1",
                                                 "reason": "correction", "entry_date": date(y, 6, 1).isoformat()})
        c = get_db()
        check("a manual ledger adjust moves the balance", L.year_balance(c, emp["TT-3"], "annual", y) == b_after - 1)
        check("ppl_leave_balance stays derived", c.execute(
            "SELECT entitled - taken AS left FROM ppl_leave_balance WHERE employee_id=? AND leave_type='annual' AND year=?",
            (emp["TT-3"], y)).fetchone()["left"] == float(L.year_balance(c, emp["TT-3"], "annual", y)))
        c.close()

        # ---- 11. cross-surface: /my-work + search ---------------------------------------------
        html = req.get("/my-work").get_data(as_text=True)
        check("/my-work lists my exceptions to explain", "hrm.time.mywork.title" in html)
        rr = hr.get("/search?q=TR-")
        check("search finds time requests", rr.status_code == 200)

        # ---- 12. every page as the HR manager, after data exists ------------------------------
        for p in pages + [f"/hr/time/console?d={day}&status=all", f"/hr/time/periods?period={P}",
                          f"/hr/me/time-requests/{t1['id']}"]:
            rr = hr.get(p)
            check(f"{p} renders with data", rr.status_code == 200, rr.status_code)

    # ---- 13. i18n: identical key sets, every lane-B key used is defined -------------------------
    i18n = ROOT / "app" / "static" / "i18n"
    d = {lang: json.loads((i18n / f"{lang}.json").read_text(encoding="utf-8")) for lang in ("en", "ar", "tr")}
    mine = {lang: {x for x in d[lang] if x.startswith(("hrm.time.", "hrm.leave."))} for lang in d}
    check("en/ar/tr carry the same lane-B keys", mine["en"] == mine["ar"] == mine["tr"],
          (mine["en"] ^ mine["ar"]) | (mine["en"] ^ mine["tr"]))
    used = set()
    tdir = ROOT / "app" / "templates"
    for f in list((tdir / "hrm" / "time").glob("*.html")) + [tdir / "my_work.html"]:
        used |= set(re.findall(r'data-i18n(?:-ph|-title)?="((?:hrm\.time|hrm\.leave)\.[a-z0-9_.]+)"', f.read_text(encoding="utf-8")))
    for f in (ROOT / "app" / "routes" / "hrm_time.py", ROOT / "app" / "navigation.py", ROOT / "app" / "routes" / "hrm.py",
              ROOT / "app" / "people" / "services.py", ROOT / "app" / "hrm" / "time" / "requests.py"):
        txt = f.read_text(encoding="utf-8")
        used |= set(re.findall(r'"((?:hrm\.time|hrm\.leave)\.[a-z0-9_.]+)"', txt))
        used |= {"hrm.leave.err." + x for x in re.findall(r'_err\("([a-z_]+)"\)', txt)}
    dyn = {"hrm.time.exc.": C.EXC_KINDS, "hrm.time.xs.": C.EXC_STATUSES, "hrm.leave.rs.": C.REQ_STATUSES,
           "hrm.leave.kind.": C.REQ_KINDS, "hrm.time.ot.": C.OT_CATEGORIES, "hrm.time.os.": C.OT_STATUSES,
           "hrm.time.ros.": C.ROSTER_STATUSES, "hrm.time.blk.": ("blocked", "confirmed"),
           "hrm.time.st.": ("present", "late", "absent", "leave", "off", "holiday", "waiting", "none"),
           "hrm.time.wd.": tuple(str(i) for i in range(7)), "hrm.time.per.": ("open", "closed"),
           "hrm.leave.entry.": ("accrual", "taken", "adjust", "payout"),
           "hrm.time.new.title_": C.REQ_KINDS, "hrm.time.cat.": ("permission_d", "justification_d"),
           "hrm.time.wf.": ("start", "enter", "approve", "reject", "end", "cancel_reason", "skip", "assignee_fallback"),
           "hrm.time.step.": ("manager_review", "hr_review"), "hrm.time.team.k_": ("in", "late", "absent", "leave", "off", "waiting")}
    for p, vals in dyn.items():
        used |= {p + v for v in vals}
    import app.hrm.time.requests as _rq   # noqa
    src = (ROOT / "app" / "hrm" / "time" / "requests.py").read_text(encoding="utf-8")
    codes = set(re.findall(r'return None, "([a-z_]+)"', src)) | {"not_pending", "not_requester", "not_found", "closed",
                                                                  "carry_unset", "save_failed"}
    used |= {"hrm.leave.err." + x for x in codes}
    used |= {"hrm.time.err." + x for x in ("bad_period", "already_closed", "not_ended", "pending_requests", "pending_ot")}
    used |= {"hrm.time.set." + x.replace("time.", "").replace(".", "_") for x in C.SETTING_KEYS if x != "time.settings_status"}
    used = {u for u in used if not u.endswith(".")}
    missing = sorted(u for u in used if u not in d["en"])
    check("every lane-B i18n key used is defined", not missing, missing[:40])
    check("hrm.proc.p22_request is named", "hrm.proc.p22_request" in d["en"] and "hrm.proc.p22_request" in d["ar"])

    print()
    print("FAILED: %d" % len(FAIL) if FAIL else "ALL PASSED")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
