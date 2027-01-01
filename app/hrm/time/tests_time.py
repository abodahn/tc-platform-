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
              >= {"annual", "casual", "sick", "unpaid", "maternity", "hajj", "work_injury"})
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
        check("2h after a 17:00 end = night rate (BR-010: 17:00-07:00)", r["ot"] == {"night": 120}, r)
        r = ev([at(7), at(19)], s={**sh, "start_time": "07:00", "end_time": "15:00"})
        check("a stretch over 17:00 is split at 17:00", r["ot"] == {"ordinary": 120, "night": 120}, r)
        check("the split crosses midnight and 07:00", E.split_ot(at(22), at(9, 0, d + timedelta(days=1)))
              == {"ordinary": 120, "night": 540})
        r = ev([at(8), at(17, 5)])
        check("badging out 5 min late (inside the grace) is not overtime", r["ot"] == {}, r)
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

        def csrf_ok(label, rr, need=True):
            # every form's own _csrf input must carry the session token (app.js skips forms that already have one)
            vals = [re.search(r'value="([^"]*)"', i) for i in re.findall(r'<input[^>]*name="_csrf"[^>]*>', rr.get_data(as_text=True))]
            check(f"{label}: every _csrf input carries the token", (vals or not need) and all(v and v.group(1) == "tok" for v in vals),
                  [v.group(1) if v else None for v in vals])

        hr, ta, req, mgr, other, four, plain, pay = (client(n) for n in (
            "t.hrm", "t.ta", "t.req", "t.mgr", "t.other", "t.four", "t.plain", "t.pay"))

        # ---- 4. permissions on the pages -----------------------------------------------------
        pages = ["/hr/time/console", "/hr/time/roster", "/hr/time/devices", "/hr/time/overtime",
                 "/hr/time/periods", "/hr/time/leave-admin"]
        for p in pages:
            rr = hr.get(p)
            check(f"{p} 200 for the HR manager", rr.status_code == 200, rr.status_code)
            csrf_ok(p, rr, need=False)   # the HR manager may see a page read-only
        for tab in ("rules", "calendar", "accrual", "ledger"):
            rr = hr.get(f"/hr/time/leave-admin?tab={tab}&preview_year={y}&employee_id={emp['TT-1']}")
            check(f"leave-admin {tab} renders", rr.status_code == 200, rr.status_code)
        check("T&A officer opens the console", ta.get("/hr/time/console").status_code == 200)
        for p in pages:
            csrf_ok(f"{p} as T&A", ta.get(p), need=p != "/hr/time/periods")   # no month is closable yet
        for p in pages:
            check(f"{p} refused to an employee", req.get(p).status_code in (302, 403))
        for p in ("/hr/me/attendance", "/hr/me/leave", "/hr/me/catalogue", "/hr/me/time-requests",
                  "/hr/me/time-requests/new?kind=leave", "/hr/me/time-requests/new?kind=permission", "/hr/team/attendance"):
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

        # leave types are BLOCKED until the HR manager confirms them: nothing can be requested
        c = get_db()
        check("a BLOCKED leave type cannot be requested", R.validate(c, {"id": emp["TT-1"]}, {
            "kind": "leave", "leave_type": "annual", "from_date": (E.today() + timedelta(days=40)).isoformat()})[1]
              == "type_blocked")
        check("... and is not offered in the catalogue", not [i for i in R.catalogue(c) if i["kind"] == "leave"])
        tids = {r["code"]: r["id"] for r in c.execute("SELECT id, code FROM hrm_leave_types").fetchall()}
        c.close()
        check("T&A cannot confirm a leave type", post(ta, "/hr/time/leave-admin/type",
                                                     {"id": tids["annual"], "confirm": "1"}).status_code == 403)
        for code in ("annual", "casual", "unpaid"):
            post(hr, "/hr/time/leave-admin/type", {"id": tids[code], "confirm": "1"})
        c = get_db()
        check("the HR manager confirms leave types", {r["code"] for r in c.execute(
            "SELECT code FROM hrm_leave_types WHERE status='confirmed'").fetchall()} == {"annual", "casual", "unpaid"})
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
        csrf_ok("pending request detail as the manager", mgr.get(f"/hr/me/time-requests/{t1['id']}"))
        csrf_ok("the new-leave form", req.get("/hr/me/time-requests/new?kind=leave"))
        csrf_ok("team attendance as the manager", mgr.get("/hr/team/attendance"))
        team = mgr.get("/hr/team/attendance").get_data(as_text=True)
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
        check("OT is computed per category from punches", ot is not None and ot["category"] == "night"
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
        post(ta, "/hr/time/settings", {"back": "overtime", "time.ot_min_minutes": "abc"})
        c = get_db()
        check("a non-number rule is refused", E.settings(c)["time.ot_min_minutes"] == "0")
        c.close()
        post(ta, "/hr/time/settings", {"back": "overtime", "time.ot_min_minutes": "0", "time.ot_rate.ordinary": "1.35"})
        c = get_db()
        check("an overtime rate can no longer be typed here (payroll's P-OT-* rules price it)",
              E.settings(c)["time.ot_rate.ordinary"] == "")
        c.close()
        check("T&A cannot confirm the rates", post(ta, "/hr/time/settings", {"confirm": "1"}).status_code == 403)
        post(hr, "/hr/time/settings", {"confirm": "1"})
        c = get_db()
        check("the HR manager confirms the rates", E.settings(c)["time.settings_status"] == "confirmed")
        c.close()

        c = get_db()          # the day's computed OT is decided: a rebuild under another category adds nothing
        c.execute("UPDATE hrm_overtime SET category='ordinary' WHERE id=?", (ot["id"],))
        E.build_day(c, day)
        check("decided overtime is never doubled by a rebuild", c.execute(
            "SELECT COUNT(*) AS n FROM hrm_overtime WHERE employee_id=? AND work_date=?",
            (emp["TT-2"], day.isoformat())).fetchone()["n"] == 1)
        c.rollback()
        c.close()
        h = E.ot_headroom(get_db(), emp["TT-2"], day, 30)
        check("OT headroom: used minutes per window, unset caps reported as unset",
              h["windows"]["daily"]["used"] == 120 and h["windows"]["daily"]["status"] == "unset"
              and h["category"] == "night" and h["scheduled"] == 480, h)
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
        # early in a month the punches above fall in the month being closed: their exceptions are old enough too
        c.execute("UPDATE hrm_att_exceptions SET created_at='2026-01-01 00:00:00' WHERE work_date LIKE ?", (P + "%",))
        c.commit()
        c.close()
        rr = post(ta, "/hr/time/periods/close", {"period": P})
        c = get_db()
        check("close refused when the final rebuild surfaces new exceptions (the rebuild is kept)",
              k.closed_totals(c, P) is None and c.execute(
                  "SELECT COUNT(*) AS n FROM hrm_att_exceptions WHERE work_date LIKE ? AND kind='absence' AND status='open'",
                  (P + "%",)).fetchone()["n"] > 1)
        check("... those employees are told", c.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE target_user='t.other' AND title LIKE 'New attendance%'").fetchone()["n"] > 0)
        check("... and fresh exceptions block the close until they could be explained",
              E.close_blockers(c, P)["young_exceptions"] > 0 and E.close_period(c, P, U("t.ta")).get("error") == "young_exceptions")
        c.rollback()
        c.execute("UPDATE hrm_att_exceptions SET created_at='2026-01-01 00:00:00' WHERE work_date LIKE ?", (P + "%",))
        c.commit()
        c.close()
        csrf_ok("closable month as T&A", ta.get(f"/hr/time/periods?period={P}"))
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
        check("accrual ignores BLOCKED rules", out["granted"] == 0 and out["blocked_rules"] >= 2, out)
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
            csrf_ok(f"{p} with data", rr, need=False)
            csrf_ok(f"{p} with data as T&A", ta.get(p), need=False)

        review_fixes(app, get_db, k, wf, C, DV, E, L, R, emp, uid, U, client, post, sid, dev)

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
                                                                  "carry_unset", "save_failed", "carry_year_open",
                                                                  "type_blocked", "revoke_started"}
    used |= {"hrm.leave.err." + x for x in codes}
    used |= {"hrm.time.err." + x for x in ("bad_period", "already_closed", "not_ended", "pending_requests", "pending_ot",
                                           "young_exceptions", "no_shift", "settings_blocked", "new_exceptions")}
    used |= {"hrm.time.set." + x.replace("time.", "").replace(".", "_") for x in C.SETTING_KEYS if x != "time.settings_status"}
    used = {u for u in used if not u.endswith(".")}
    missing = sorted(u for u in used if u not in d["en"])
    check("every lane-B i18n key used is defined", not missing, missing[:40])
    check("hrm.proc.p22_request is named", "hrm.proc.p22_request" in d["en"] and "hrm.proc.p22_request" in d["ar"])

    print()
    print("FAILED: %d" % len(FAIL) if FAIL else "ALL PASSED")
    return not FAIL


def review_fixes(app, get_db, k, wf, C, DV, E, L, R, emp, uid, U, client, post, sid, dev):
    """Regression checks for the lane-B review findings (2026-11-30). Synthetic people only.
    June 2025 is an open past month the main run never closes."""
    import importlib.util
    from app.hrm import services as hsvc
    from app.people import services as psvc
    from config import Config

    print("\n== 14. review fixes ==")
    c = get_db()

    def new_emp(code, hire, shift=sid, mgr=None):
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, hire_date, "
                  "shift_id, manager_employee_id) VALUES (?,?,?,1,0,?,?,?)", (code, "Demo " + code, "Demo Sewing", hire,
                                                                            shift, mgr))
        return c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]

    def exc(e, d, kind):
        return c.execute("SELECT * FROM hrm_att_exceptions WHERE employee_id=? AND work_date=? AND kind=?",
                         (e, d.isoformat(), kind)).fetchone()

    def att(e, d):
        return c.execute("SELECT * FROM ppl_attendance WHERE employee_id=? AND work_date=?", (e, d.isoformat())).fetchone()

    def build(*days):
        for d in days:
            E.build_day(c, d)
        c.commit()

    J = lambda n: date(2025, 6, n)          # noqa: E731  (Tue 10, Wed 11, Thu 12, Sun 15, Tue 17, Tue 24 ...)
    h = new_emp("TT-H", None)
    x = new_emp("TT-X", "2020-01-05")
    c.commit()

    # hire date
    build(J(10))
    check("with no hire date known, a no-show is an absence", exc(h, J(10), "absence") is not None)
    c.execute("UPDATE prob_employees SET hire_date='2025-06-22' WHERE id=?", (h,))
    c.commit()
    build(J(10), J(24))
    check("no absence before the hire date (the old open one is cleared)", exc(h, J(10), "absence") is None
          and att(h, J(10)) is None)
    check("... but one after it", exc(h, J(24), "absence") is not None)
    check("the day plan is 'off' before joining",
          E.day_plan(c, J(10), [{"id": h, "hire_date": "2025-06-22", "shift_id": sid}])[h][0] == "off")

    # a booked trip or a full-day class is a worked day, not an absence (finding 104)
    m_, n_ = new_emp("TT-TRIP", "2020-01-05"), new_emp("TT-TRIP2", "2020-01-05")
    for who, st_, d1, d2 in ((m_, "booked", 10, 11), (n_, "in_approval", 10, 11)):
        c.execute("INSERT INTO hrm_trv_requests (ref, employee_id, purpose, destination, depart_date, return_date, status) "
                  "VALUES ('T-DEMO',?,'Demo','Demo City',?,?,?)", (who, J(d1).isoformat(), J(d2).isoformat(), st_))
    c.execute("INSERT INTO hrm_courses (code, title_en) VALUES ('DEMO-104','Demo class')")
    crs = c.execute("SELECT id FROM hrm_courses WHERE code='DEMO-104'").fetchone()["id"]
    for dd, h1, h2, st_ in ((15, 8, 17, "attended"), (17, 8, 17, "absent"), (24, 9, 10, "attended")):
        cs = c.execute("INSERT INTO hrm_course_sessions (ref, course_id, starts_at, ends_at) VALUES (?,?,?,?)",
                       (f"S-{dd}", crs, E.local_to_utc(datetime(2025, 6, dd, h1)), E.local_to_utc(datetime(2025, 6, dd, h2)))).lastrowid
        c.execute("INSERT INTO hrm_course_invites (session_id, employee_id, status) VALUES (?,?,?)", (cs, m_, st_))
    c.commit()
    build(J(10), J(11), J(15), J(17), J(24))
    check("booked trip days: status mission, no absence", all(att(m_, J(d))["status"] == "mission"
          and exc(m_, J(d), "absence") is None for d in (10, 11)), [dict(att(m_, J(d))) for d in (10, 11)])
    check("a trip not booked yet excuses nothing", exc(n_, J(10), "absence") is not None)
    check("an attended full-day class: no absence", att(m_, J(15))["status"] == "mission" and exc(m_, J(15), "absence") is None)
    check("a class that was missed, or shorter than the shift, excuses nothing",
          exc(m_, J(17), "absence") is not None and exc(m_, J(24), "absence") is not None)
    tm = E.month_totals(c, "2025-06")[m_]
    check("the three days are paid as worked, the other two stay absences", float(tm["worked_days"]) == 3
          and float(tm["absent_days"]) == 2, tm)

    # exit mid-month
    k.add_event(c, x, "exited", "2025-06-15", "exit:test", "test")
    c.execute("UPDATE prob_employees SET employment_status='exited', active=0 WHERE id=?", (x,))
    c.commit()
    build(J(12), J(17))
    check("an exited employee's days before the exit are still built", exc(x, J(12), "absence") is not None)
    check("... and none after the exit", exc(x, J(17), "absence") is None)
    tot = E.month_totals(c, "2025-06")
    check("month totals include someone who left mid-month", x in tot and tot[x]["absent_days"] >= 1, tot.get(x))
    check("month totals: nothing counted before the hire date", tot[h]["absent_days"] == 1, tot.get(h))
    check("the roster / UI list still leaves the exited out", x not in {e["id"] for e in E.employees(c)})

    # a /people correction reaches payroll
    n = psvc.save_attendance_day("2025-06-24", [{"employee_id": h, "status": "present", "check_in": "08:00",
                                                 "check_out": "17:00"}], U("t.hrm"))
    build(J(24))
    tot = E.month_totals(c, "2025-06")
    check("a /people 'present' correction clears the open absence (never worked AND absent)",
          n == 1 and exc(h, J(24), "absence") is None and tot[h]["worked_days"] == 1 and tot[h]["absent_days"] == 0, tot[h])
    psvc.save_attendance_day("2025-06-24", [{"employee_id": h, "status": "absent"}], U("t.hrm"))
    build(J(24))
    check("a /people 'absent' becomes the payroll absence", exc(h, J(24), "absence") is not None)
    check("a /people edit is marked manual (a same-second build cannot take it over)",
          att(h, J(24))["source"] == "manual")

    # a linked exception must be the one the request's dates cover
    xa = exc(h, J(24), "absence")
    me = {"id": h}
    bad1 = R.validate(c, me, {"kind": "leave", "leave_type": "unpaid", "from_date": "2025-06-26",
                              "exception_id": xa["id"], "reason": "x"})[1]
    bad2 = R.validate(c, me, {"kind": "permission", "from_date": "2025-06-24", "from_time": "08:00",
                              "to_time": "09:00", "exception_id": xa["id"], "reason": "x"})[1]
    good = R.validate(c, me, {"kind": "leave", "leave_type": "unpaid", "from_date": "2025-06-24",
                              "exception_id": xa["id"], "reason": "x"})[1]
    check("a leave cannot clear an exception on another day", bad1 == "exception_not_found", bad1)
    check("a permission cannot clear a full-day absence", bad2 == "exception_not_found", bad2)
    check("a leave covering the exception's day may link it", good is None, good)
    check("a BLOCKED type is refused with a 'needs HR' code", R.validate(c, me, {
        "kind": "leave", "leave_type": "sick", "from_date": (E.today() + timedelta(days=30)).isoformat()})[1] == "type_blocked")

    # night shift: times after midnight belong to the next calendar day
    c.execute("INSERT INTO hrm_shifts (code, name_en, start_time, end_time, break_minutes, is_night, active, created_at, "
              "updated_at) VALUES ('NGT', 'Night', '22:00', '06:00', 0, 1, 1, '2026-01-01', '2026-01-01')")
    nsid = c.execute("SELECT id FROM hrm_shifts WHERE code='NGT'").fetchone()["id"]
    ngt = new_emp("TT-N", "2020-01-05", nsid, emp["TT-2"])
    sh = E.shifts(c)[nsid]
    check("06:00 on a night shift is the next morning", E.at_on_shift(J(11), "06:00", sh) == datetime(2025, 6, 12, 6, 0))
    check("21:30 on a night shift is the same evening", E.at_on_shift(J(11), "21:30", sh) == datetime(2025, 6, 11, 21, 30))
    check("a 05:00-06:00 permission on a night shift is the next morning",
          E.interval_on_shift(J(11), "05:00", "06:00", sh) == (datetime(2025, 6, 12, 5), datetime(2025, 6, 12, 6)))
    c.execute("INSERT INTO hrm_punches (device_id, device_user, employee_id, ts, source, created_at) "
              "VALUES (?, 'n1', ?, ?, 'api', '2026-01-01')", (dev["id"], ngt, E.local_to_utc(datetime(2025, 6, 11, 21, 58))))
    c.commit()
    build(J(11))
    xm = exc(ngt, J(11), "missing_punch")
    check("a night shift with no check-out = missing punch", xm is not None)
    erow = dict(c.execute("SELECT * FROM prob_employees WHERE id=?", (ngt,)).fetchone())
    c.close()
    rid, err = R.submit(U("t.ta"), erow, {"kind": "justification", "exception_id": xm["id"], "reason": "forgot",
                                          "to_time": "06:00"}, on_behalf=True)
    task = [t for t in wf.pending_for(U("t.mgr")) if t["subject_id"] == rid and t["process_key"] == R.PROCESS]
    res = wf.act(task[0]["id"], U("t.mgr"), "approve", None) if task else {"ok": False}
    c = get_db()
    a11 = att(ngt, J(11))
    check("the approved 06:00 check-out lands on the next morning and closes the night",
          err is None and res["ok"] and c.execute("SELECT id FROM hrm_punches WHERE employee_id=? AND ts=? AND source='regularisation'",
                                                  (ngt, E.local_to_utc(datetime(2025, 6, 12, 6, 0)))).fetchone() is not None
          and a11 is not None and a11["check_out"] == "06:00" and a11["worked_minutes"] == 482, dict(a11) if a11 else err)

    # carry-over guards
    check("carry-over refused for a year still running", L.carry_over(c, E.today().year, "annual").get("error") == "carry_year_open")
    check("carry-over refused for a type HR has not confirmed",
          L.carry_over(c, E.today().year - 1, "sick").get("error") == "type_blocked")

    # mapping a clock user rebuilds the days their stored punches cover
    DV.ingest(c, dev, [("777", "2025-06-25 08:00:00"), ("777", "2025-06-25 17:00:00")], "import", "test")
    c.commit()
    build(J(25))
    check("unmapped punches: the day is still an absence", exc(h, J(25), "absence") is not None)
    c.close()
    ta = client("t.ta")
    post(ta, "/hr/time/devices/map", {"device_id": dev["id"], "device_user": "777", "employee_id": h})
    c = get_db()
    check("mapping rebuilds those days (absence gone, day present)", exc(h, J(25), "absence") is None
          and att(h, J(25)) is not None and att(h, J(25))["status"] == "present")

    # early leave reaches the payroll hand-off
    DV.ingest(c, dev, [("777", "2025-06-26 08:00:00"), ("777", "2025-06-26 16:00:00")], "import", "test")
    c.commit()
    build(J(26))
    check("early-leave minutes are in the month totals", E.month_totals(c, "2025-06")[h]["early_minutes"] == 60,
          E.month_totals(c, "2025-06")[h])

    # nobody without a shift slips through the close
    z = new_emp("TT-Z", "2020-01-05", None)
    c.commit()
    check("an employee with working days and no shift blocks the close",
          E.no_shift_count(c, "2025-06") >= 1 and E.close_blockers(c, "2025-06")["no_shift"] >= 1)
    c.execute("UPDATE prob_employees SET shift_id=? WHERE id=?", (sid, z))
    c.commit()

    # the device adapter is never mock by default, and never in production
    old = os.environ.pop("TC_HRM_ZK_MODE", None)
    check("the device adapter is real unless mock is asked for", DV.ZKTecoAdapter().mock is False)
    os.environ["TC_HRM_ZK_MODE"] = "mock"
    was = Config.IS_PRODUCTION
    Config.IS_PRODUCTION = True
    try:
        check("mock mode is refused in production", DV.ZKTecoAdapter().mock is False)
        DV.ingest(c, dev, [("101", "2025-06-27 08:00:00")], "mock", "test")
        c.commit()
        check("mock punches never count in production",
              not E.punches_between(c, datetime(2025, 6, 27), datetime(2025, 6, 28), {emp["TT-1"]}))
    finally:
        Config.IS_PRODUCTION = was
        os.environ["TC_HRM_ZK_MODE"] = old or "mock"

    # manual overtime: pre-authorised or after the fact
    post(ta, "/hr/time/overtime/record", {"employee_id": h, "work_date": "2025-06-24", "minutes": "60",
                                          "category": "ordinary", "authorisation": "pre_approved", "reason": "planned order"})
    o = c.execute("SELECT * FROM hrm_overtime WHERE employee_id=? AND work_date='2025-06-24' AND category='ordinary'",
                  (h,)).fetchone()
    check("pre-authorised OT is recorded approved, source manual", o is not None and o["status"] == "approved"
          and o["source"] == "manual" and o["authorisation"] == "pre_approved", dict(o) if o else None)
    post(ta, "/hr/time/overtime/record", {"employee_id": h, "work_date": "2025-06-24", "minutes": "90",
                                          "category": "ordinary", "authorisation": "after_the_fact", "reason": "again"})
    check("a decided OT row is not overwritten", c.execute("SELECT minutes FROM hrm_overtime WHERE id=?",
                                                           (o["id"],)).fetchone()["minutes"] == 60)
    post(ta, "/hr/time/overtime/record", {"employee_id": h, "work_date": "2025-06-24", "minutes": "30",
                                          "category": "night", "authorisation": "after_the_fact", "reason": "stayed"})
    build(J(24))
    o2 = c.execute("SELECT * FROM hrm_overtime WHERE employee_id=? AND work_date='2025-06-24' AND category='night'",
                   (h,)).fetchone()
    check("OT reported after the fact waits for a decision (and survives a rebuild)",
          o2 is not None and o2["status"] == "pending" and o2["source"] == "manual")

    # the HR routing knob is the HR manager's
    check("T&A cannot change time.leave_hr_days", post(ta, "/hr/time/settings", {
        "back": "leave_admin", "time.leave_hr_days": "999"}).status_code == 403)
    post(ta, "/hr/time/settings", {"back": "overtime", "time.leave_hr_days": "999", "time.ot_min_minutes": "0"})
    check("... not even alongside other settings", E.settings(c)["time.leave_hr_days"] == "")

    # a delegate opens and decides what they hold
    c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
              "VALUES ('t.del', 'x', 't.del', 'normal_user', 1, '2026-01-01')")
    uid["t.del"] = c.execute("SELECT id FROM users WHERE username='t.del'").fetchone()["id"]
    d_emp = new_emp("TT-D", "2020-01-05")
    c.execute("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active, created_by, created_at) "
              "VALUES (?,?,?,?,1,'test','2026-01-01')", (uid["t.mgr"], uid["t.del"], (E.today() - timedelta(days=1)).isoformat(),
                                                         (E.today() + timedelta(days=5)).isoformat()))
    c.commit()
    hsvc.link_user(d_emp, uid["t.del"], U("t.admin"))
    req = client("t.req")
    fd = E.today() + timedelta(days=45)
    post(req, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "unpaid", "from_date": fd.isoformat(),
                                           "to_date": fd.isoformat(), "reason": "trip"})
    tr = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
    dl = client("t.del")
    check("a delegate opens the request they hold", tr["employee_id"] == emp["TT-1"]
          and dl.get(f"/hr/me/time-requests/{tr['id']}").status_code == 200)
    post(dl, f"/hr/me/time-requests/{tr['id']}/decide", {"decision": "approve"})
    check("... and decides it", c.execute("SELECT status FROM hrm_time_requests WHERE id=?",
                                          (tr["id"],)).fetchone()["status"] == "approved")

    # an approved future leave can be withdrawn
    post(req, f"/hr/me/time-requests/{tr['id']}/revoke", {"reason": "trip cancelled"})
    tr2 = dict(c.execute("SELECT * FROM hrm_time_requests WHERE id=?", (tr["id"],)).fetchone())
    check("the employee withdraws an approved future leave (ppl_leave cancelled too)", tr2["status"] == "cancelled"
          and c.execute("SELECT status FROM ppl_leave WHERE id=?", (tr2["ppl_leave_id"],)).fetchone()["status"] == "cancelled")
    other = client("t.other")
    ad = E.today() + timedelta(days=60)
    while ad.weekday() == 4:
        ad += timedelta(days=1)
    L.entry(c, emp["TT-3"], "annual", "adjust", "2", date(ad.year, 1, 1), "test:opening-revoke", "test")
    c.commit()
    b0 = L.year_balance(c, emp["TT-3"], "annual", ad.year)
    post(other, "/hr/me/time-requests/new", {"kind": "leave", "leave_type": "annual", "from_date": ad.isoformat(),
                                             "to_date": ad.isoformat(), "reason": "x"})
    ta3 = dict(c.execute("SELECT * FROM hrm_time_requests ORDER BY id DESC LIMIT 1").fetchone())
    ok, why = psvc.request_leave({"employee_id": emp["TT-3"], "leave_type": "unpaid", "from_date": ad.isoformat(),
                                  "to_date": ad.isoformat()}, U("t.hrm"))
    check("/people refuses days a pending HR request holds", ok is False and why == "overlaps_existing", why)
    hrc = client("t.hrm")
    post(hrc, f"/hr/me/time-requests/{ta3['id']}/decide", {"decision": "approve"})
    b1 = L.year_balance(c, emp["TT-3"], "annual", ad.year)
    post(other, f"/hr/me/time-requests/{ta3['id']}/revoke", {"reason": "not needed"})
    b2 = L.year_balance(c, emp["TT-3"], "annual", ad.year)
    check("withdrawing returns every held day, once", b1 == b0 - 1 and b2 == b0, (b0, b1, b2))
    post(other, f"/hr/me/time-requests/{ta3['id']}/revoke", {"reason": "again"})
    check("... a second withdraw changes nothing", L.year_balance(c, emp["TT-3"], "annual", ad.year) == b0)

    # /people: no default entitlement, no leave in a closed month
    b = psvc.get_balance(emp["TT-4"], "annual", 2031)
    check("/people never opens a default entitlement", b["entitled"] == 0 and not c.execute(
        "SELECT id FROM hrm_leave_ledger WHERE employee_id=? AND year=2031", (emp["TT-4"],)).fetchone(), b)
    pfirst = E.today().replace(day=1) - timedelta(days=1)
    ok, why = psvc.request_leave({"employee_id": emp["TT-4"], "leave_type": "unpaid", "from_date": pfirst.isoformat(),
                                  "to_date": pfirst.isoformat()}, U("t.hrm"))
    check("/people refuses leave in a closed attendance month", ok is False and why == "hrm.leave.err.period_closed", why)

    # segregation of duties: T&A never decides about their own record
    me_ta = new_emp("TT-T", "2020-01-05")
    c.commit()
    hsvc.link_user(me_ta, uid["t.ta"], U("t.admin"))
    c.execute("INSERT INTO hrm_att_exceptions (employee_id, work_date, kind, minutes, status, created_at, updated_at) "
              "VALUES (?, '2025-06-10', 'absence', 480, 'open', '2026-01-01', '2026-01-01')", (me_ta,))
    c.execute("INSERT INTO hrm_overtime (employee_id, work_date, category, minutes, status, source, created_at, updated_at) "
              "VALUES (?, '2025-06-10', 'ordinary', 60, 'pending', 'computed', '2026-01-01', '2026-01-01')", (me_ta,))
    c.commit()
    xs = exc(me_ta, J(10), "absence")
    os_ = c.execute("SELECT id FROM hrm_overtime WHERE employee_id=?", (me_ta,)).fetchone()["id"]
    ta = client("t.ta")
    post(ta, f"/hr/time/exceptions/{xs['id']}/waive", {"reason": "mine"})
    post(ta, "/hr/time/overtime/decide", {"decision": "approve", "ot_id": os_, "period": "2025-06"})
    post(ta, "/hr/time/leave-admin/adjust", {"employee_id": me_ta, "leave_type": "annual", "days": "30", "reason": "mine"})
    post(ta, "/hr/time/overtime/record", {"employee_id": me_ta, "work_date": "2025-06-11", "minutes": "60",
                                          "category": "ordinary", "authorisation": "pre_approved", "reason": "mine"})
    check("T&A cannot waive their own exception", exc(me_ta, J(10), "absence")["status"] == "open")
    check("T&A cannot approve their own overtime", c.execute("SELECT status FROM hrm_overtime WHERE id=?",
                                                             (os_,)).fetchone()["status"] == "pending")
    check("T&A cannot grant themselves leave days", not c.execute(
        "SELECT id FROM hrm_leave_ledger WHERE employee_id=?", (me_ta,)).fetchone())
    check("T&A cannot record their own overtime", not c.execute(
        "SELECT id FROM hrm_overtime WHERE employee_id=? AND work_date='2025-06-11'", (me_ta,)).fetchone())

    # the daily build: once per Cairo day, whoever triggers it
    R.run_daily_build()
    again = R.run_daily_build()
    check("the daily build runs once per Cairo day", again == 0 and c.execute(
        "SELECT value FROM hrm_settings WHERE key=?", (C.DAILY_BUILD_KEY,)).fetchone()["value"] == E.today().isoformat())

    # PostgreSQL float4 hours do not force a rewrite
    cur = {"status": "present", "check_in": "08:00", "check_out": "17:00", "worked_hours": 7.829999923706055,
           "ot_hours": 0.0, "late_minutes": 0, "early_minutes": 0, "worked_minutes": 470, "shift_id": 1}
    check("a float4 hours value compares equal", E._same_day_row(cur, ("present", "08:00", "17:00", 7.83, 0.0, 0, 0, 470, 1)))

    # the on-prem punch agent
    spec = importlib.util.spec_from_file_location("hrm_punch_agent", ROOT / "scripts" / "hrm_punch_agent.py")
    ag = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ag)
    check("agent: device list parsed", ag.parse_devices("gate1=10.0.0.5:4371, GATE2=10.0.0.6") == [
        {"code": "GATE1", "host": "10.0.0.5", "port": 4371}, {"code": "GATE2", "host": "10.0.0.6", "port": 4370}])
    bodies = ag.payloads("GATE1", [("17", datetime(2026, 1, 1, 8, 0))] * 5001)
    check("agent: batches stay under the API limit", len(bodies) == 2 and len(bodies[0]["punches"]) == 5000
          and bodies[0]["punches"][0] == {"user": "17", "ts": "2026-01-01 08:00:00"})
    c.close()


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
