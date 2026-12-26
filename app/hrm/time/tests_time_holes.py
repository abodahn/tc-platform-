"""HR time & leave — the holes a full walk of the HR cycle found (holiday vs roster, leave after a
refused explanation, days nobody has a shift for, reopening a month, leave over the new year ...).

    python -m app.hrm.time.tests_time_holes

Runs on a throw-away SQLite DB; run(app) takes any other empty test app (used on PostgreSQL too).
Synthetic demo data only (no real staff). The clock stands on 10 September 2026.
"""
import io
import json
import re
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.hrm.time import tests_time as TT

check, FAIL = TT.check, TT.FAIL
NOW, P = date(2026, 9, 10), "2026-08"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def pure():
    from app.hrm.time import engine as E
    sh = {"id": 1, "start_time": "08:00", "end_time": "16:00", "break_minutes": 30, "grace_late": None, "grace_early": None}
    night = dict(sh, id=2, start_time="23:00", end_time="07:00")
    d, now = date(2026, 8, 3), datetime(2026, 8, 9)
    st = {"time.late_grace_minutes": "10", "time.ot_min_minutes": "0"}

    def at(h, m=0, day=d):
        return datetime(day.year, day.month, day.day, h, m)

    def ev(ps, status="planned", s=sh, **kw):
        return E.evaluate(kw.pop("d", d), status, s, ps, st, now=now, **kw)

    # a deliberate shift on a holiday: the hours are holiday overtime, and nobody is absent
    r = ev([at(8), at(16)], "holiday")
    check("work on a holiday is holiday overtime", r["ot"] == {"public_holiday": 450} and not r["exceptions"], r)
    check("not coming on a holiday is no absence", ev([], "holiday")["exceptions"] == {})
    # half-day leave
    r = ev([at(12), at(16)], on_leave="annual", half=True)
    check("half-day leave: the worked half is clean", r["status"] == "present" and not r["exceptions"] and not r["ot"], r)
    r = ev([at(8), at(11)], on_leave="annual", half=True)
    check("half-day leave: leaving the other half early is seen", r["exceptions"] == {"early_leave": 60}, r)
    r = ev([], on_leave="annual", half=True)
    check("half-day leave: missing the other half is an absence of half a shift",
          r["status"] == "absent" and r["exceptions"] == {"absence": 225}, r)
    check("full-day leave still clears the day", ev([], on_leave="annual")["status"] == "leave")
    # an approved permission: only the minutes outside it are late or early
    P1 = [(at(8), at(10))]
    check("permission until 10:00, arrival 09:50: not late", ev([at(9, 50), at(16)], perms=P1)["exceptions"] == {})
    check("... arrival 10:15: 15 minutes late, not 135", ev([at(10, 15), at(16)], perms=P1)["exceptions"] == {"late": 15})
    check("... arrival 10:05: inside the grace", ev([at(10, 5), at(16)], perms=P1)["exceptions"] == {})
    check("no permission: late from the start of the shift", ev([at(10, 15), at(16)])["exceptions"] == {"late": 135})
    P2 = [(at(14), at(16))]
    check("permission from 14:00, left 14:05: not early", ev([at(8), at(14, 5)], perms=P2)["exceptions"] == {})
    check("... left 13:30: 30 minutes early, not 150", ev([at(8), at(13, 30)], perms=P2)["exceptions"] == {"early_leave": 30})
    check("a permission in the middle of the day excuses only its own minutes",
          ev([at(11), at(16)], perms=[(at(9), at(10))])["exceptions"] == {"late": 120})
    check("two permissions that overlap count once",
          ev([at(11, 30), at(16)], perms=[(at(9), at(11)), (at(8), at(10))])["exceptions"] == {"late": 30})
    dn = d + timedelta(days=1)
    check("night shift: permission 23:00-01:00, arrival 01:20 is 20 minutes late",
          ev([at(1, 20, dn), at(7, 0, dn)], s=night, perms=[(at(23), at(1, 0, dn))])["exceptions"] == {"late": 20})
    check("night shift: permission from 05:00, left 04:30 is 30 minutes early",
          ev([at(23), at(4, 30, dn)], s=night, perms=[(at(5, 0, dn), at(7, 0, dn))])["exceptions"] == {"early_leave": 30})
    # reduced hours
    check("reduced hours: an hour late inside the entitlement", ev([at(9), at(16)], reduced=60)["exceptions"] == {})
    r = ev([at(8, 40), at(15)], reduced=60)
    check("reduced hours are used once a day (40 late + 60 early - 60)", r["exceptions"] == {"early_leave": 40}, r)
    r = ev([at(9, 30), at(16)], reduced=60)
    check("reduced hours: only the rest is late", r["exceptions"] == {"late": 30}, r)
    # back-to-back shifts: night 3 Aug 23:00-07:00, then day 4 Aug 08:00-16:00
    d2 = d + timedelta(days=1)
    ps = [at(22, 55), at(7, 5, d2), at(7, 55, d2), at(16, 1, d2)]
    nw, dw = E.shift_window(night, d), E.shift_window(sh, d2)
    r = ev(ps, s=night, next_start=dw[0])
    check("a night shift does not take the next day shift's punches",
          (r["check_in"], r["check_out"], r["ot"], r["exceptions"]) == ("22:55", "07:05", {}, {}), r)
    r = ev(ps, s=sh, d=d2, prev_end=nw[1])
    check("the day shift after it does not take the night's check-out",
          (r["check_in"], r["check_out"], r["ot"], r["exceptions"]) == ("07:55", "16:01", {}, {}), r)
    check("shifts far apart keep their full window", E.punch_cut(datetime(2026, 8, 3, 16), datetime(2026, 8, 4, 8)) is None)


def run(app=None):
    pure()
    own_app = app is None
    app = app or TT._app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    from app.hrm.time import engine as E
    real_today = E.today
    E.today = lambda: NOW
    try:
        with app.app_context():
            walk(app)
    finally:
        E.today = real_today
    if own_app:
        print("\n%d failed" % len(FAIL) if FAIL else "\nall ok")
    return not FAIL


def walk(app):
    from app.db import get_db
    from app.hrm import workflow as wf
    from app.hrm.time import engine as E, ledger as L, options as OPT, requests as R

    def q(sql, *a):
        cc = get_db()
        try:
            return [dict(r) for r in cc.execute(sql, a).fetchall()]
        finally:
            cc.close()

    def x(sql, *a):
        cc = get_db()
        cc.execute(sql, a)
        cc.commit()
        cc.close()

    x("INSERT INTO hrm_departments (name_en, active) VALUES ('Demo Sewing TH', 1)")
    x("INSERT INTO hrm_departments (name_en, active) VALUES ('Demo Cutting TH', 1)")
    sew, cut = (q("SELECT id FROM hrm_departments WHERE name_en=?", n)[0]["id"] for n in ("Demo Sewing TH", "Demo Cutting TH"))
    x("INSERT INTO hrm_sections (name_en, department_id, active) VALUES ('Demo Line TH', ?, 1)", sew)
    line = q("SELECT id FROM hrm_sections WHERE name_en='Demo Line TH'")[0]["id"]
    for code, a, b in (("THDAY", "08:00", "16:00"), ("THLATE", "10:00", "18:00")):
        x("INSERT INTO hrm_shifts (code, name_en, start_time, end_time, break_minutes, active) VALUES (?,?,?,?,30,1)",
          code, code, a, b)
    day_sh, late_sh = (q("SELECT id FROM hrm_shifts WHERE code=?", s)[0]["id"] for s in ("THDAY", "THLATE"))
    x("UPDATE prob_employees SET shift_id=? WHERE shift_id IS NULL", day_sh)      # whoever the DB already holds
    uid, emp = {}, {}
    for un, role, dept in (("th.mgr", "normal_user", None), ("th.ta", "hr_ta_officer", None), ("th.hrm", "hr_manager", None),
                           ("th.pers", "hr_personnel", None), ("th.pay", "payroll_maker", None),
                           ("th.self", "normal_user", None), ("th.scoped", "hr_ta_officer", "Demo Cutting TH")):
        x("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, hrm_link_verified, "
          "created_at) VALUES (?, 'x', ?, ?, 1, ?, ?, '2026-01-01')", un, un, role, dept, 1 if un in ("th.mgr", "th.ta", "th.self") else 0)
        uid[un] = q("SELECT id FROM users WHERE username=?", un)[0]["id"]

    def person(code, dept, dept_name, user=None, mgr=None, section=None):
        x("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, section_id, user_id, "
          "manager_employee_id, hire_date, active, is_deleted, employment_status) VALUES (?,?,?,?,?,?,?,'2020-01-01',1,0,'active')",
          code, "Demo " + code, dept_name, dept, section, uid.get(user), emp.get(mgr))
        emp[code] = q("SELECT id FROM prob_employees WHERE employee_code=?", code)[0]["id"]

    person("TH-M", sew, "Demo Sewing TH", "th.mgr")
    person("TH-T", sew, "Demo Sewing TH", "th.ta", "TH-M")
    person("TH-S", sew, "Demo Sewing TH", "th.self", "TH-M")
    person("TH-W", sew, "Demo Sewing TH", None, "TH-M", line)
    person("TH-X", cut, "Demo Cutting TH")

    def U(n):
        return q("SELECT * FROM users WHERE username=?", n)[0]

    def client(n):
        cli = app.test_client()
        with cli.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
        return cli
    ta, hr, mgr, pers, self_, scoped = (client(n) for n in ("th.ta", "th.hrm", "th.mgr", "th.pers", "th.self", "th.scoped"))

    def post(cli, url, data=None):
        return cli.post(url, data={"_csrf": "tok", **(data or {})})

    def page(cli, url):
        r = cli.get(url)
        return r.status_code, r.get_data(as_text=True)

    def flash_of(cli):
        with cli.session_transaction() as ss:
            return [m for _, m in ss.pop("_flashes", [])]

    def excs(code, day):
        return {r["kind"]: r["status"] for r in q("SELECT kind, status FROM hrm_att_exceptions WHERE employee_id=? AND "
                                                  "work_date=?", emp[code], day)}

    def punch(code, day, *times):
        for t in times:
            x("INSERT INTO hrm_punches (employee_id, device_user, ts, source, created_at) VALUES (?,?,?,'import','2026-08-01')",
              emp[code], "th", E.local_to_utc(datetime.fromisoformat(f"{day} {t}")))

    def build(a, b, *codes):
        cc = get_db()
        E.build_range(cc, a, b, [emp[i] for i in codes] or None, by="test")
        cc.commit()
        cc.close()

    def totals(code):
        cc = get_db()
        try:
            return E.month_totals(cc, P)[emp[code]]
        finally:
            cc.close()

    def plan(code, day):
        cc = get_db()
        try:
            e = E.employees(cc, [emp[code]])
            st, s = E.day_plan(cc, E.as_date(day), e)[emp[code]]
            return st, s and s["code"]
        finally:
            cc.close()

    # ---- a working day nobody can judge --------------------------------------------------------
    days = [d for d in (date(2026, 8, 1) + timedelta(days=i) for i in range(31)) if d.weekday() != 4]
    cc = get_db()
    gaps = E.no_shift_days(cc, P)
    cc.close()
    check("every working day with no roster and no default shift is listed by person and day",
          gaps.get(emp["TH-W"]) == days and set(gaps) == {emp[i] for i in emp}, {k: len(v) for k, v in gaps.items()})
    code, html = page(hr, f"/hr/time/periods?period={P}")
    check("the close page names the person and the days", code == 200 and "TH-W" in html and "02/08" in html, code)
    # one rostered day no longer hides the other 26
    post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": day_sh, "employee_id": emp["TH-X"], "from_date": "2026-08-03"})
    cc = get_db()
    check("a partly rostered month still lists the empty days", len(E.no_shift_days(cc, P)[emp["TH-X"]]) == len(days) - 1
          and E.close_blockers(cc, P)["no_shift"] == len(emp))
    cc.close()
    # the default shift: department < section < person
    post(ta, "/hr/time/default-shift", {"target": f"department:{sew}", "shift_id": day_sh})
    check("a department's default shift", plan("TH-S", "2026-08-03") == ("planned", "THDAY"), plan("TH-S", "2026-08-03"))
    post(ta, "/hr/time/default-shift", {"target": f"section:{line}", "shift_id": late_sh})
    check("the section's wins over the department's", plan("TH-W", "2026-08-03") == ("planned", "THLATE"))
    post(ta, "/hr/time/default-shift", {"target": f"person:{emp['TH-W']}", "shift_id": day_sh})
    check("the person's own wins over both", plan("TH-W", "2026-08-03") == ("planned", "THDAY")
          and plan("TH-W", "2026-08-07") == ("off", None))
    post(ta, "/hr/time/default-shift", {"target": f"person:{emp['TH-T']}", "shift_id": day_sh})
    check("nobody sets their own default shift", q("SELECT shift_id FROM prob_employees WHERE id=?", emp["TH-T"])[0]["shift_id"] is None)
    check("the change is audited old -> new", q("SELECT detail FROM audit_logs WHERE action='hrm_time_default_shift' "
                                                "ORDER BY id DESC LIMIT 1")[0]["detail"].endswith("- -> THDAY"))
    check("HR personnel cannot set shifts", post(pers, "/hr/time/default-shift", {"target": f"person:{emp['TH-W']}"}).status_code == 403)
    check("a scoped user cannot reach another department",
          post(scoped, "/hr/time/default-shift", {"target": f"department:{sew}", "shift_id": day_sh}).status_code == 404)
    post(scoped, "/hr/time/default-shift", {"target": f"department:{cut}", "shift_id": day_sh})
    cc = get_db()
    check("... but sets their own; the close is no longer blocked", E.close_blockers(cc, P)["no_shift"] == 0, E.no_shift_days(cc, P))
    cc.close()

    # ---- roster: rest days and holidays -------------------------------------------------------
    post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": day_sh, "employee_id": emp["TH-W"],
                                        "from_date": "2026-08-01", "to_date": "2026-08-31"})
    check("one shift for the month leaves Fridays off", plan("TH-W", "2026-08-14") == ("off", None)
          and plan("TH-W", "2026-08-15") == ("planned", "THDAY"))
    post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": day_sh, "employee_id": emp["TH-S"], "include_rest": "1",
                                        "from_date": "2026-08-14"})
    # the day stays a rest day with a shift on it: the hours are rest-day overtime, not a normal day
    check("the box puts them to work on the rest day", plan("TH-S", "2026-08-14") == ("off", "THDAY"))
    build("2026-08-19", "2026-08-19")
    check("before the holiday is confirmed the day is an absence", excs("TH-W", "2026-08-19") == {"absence": "open"})
    post(ta, "/hr/time/leave-admin/calendar", {"action": "holiday_add", "holiday_date": "2026-08-19", "name_en": "Demo day"})
    hid = q("SELECT id FROM hrm_holidays WHERE holiday_date='2026-08-19'")[0]["id"]
    x("UPDATE hrm_att_exceptions SET status='rejected' WHERE employee_id=? AND work_date='2026-08-19'", emp["TH-S"])
    post(hr, "/hr/time/leave-admin/calendar", {"action": "holiday_confirm", "holiday_id": hid})
    check("a confirmed holiday beats a roster made before it (nobody is absent)", plan("TH-W", "2026-08-19") == ("holiday", None)
          and excs("TH-W", "2026-08-19") == {} and q("SELECT status FROM ppl_attendance WHERE employee_id=? AND work_date="
                                                     "'2026-08-19'", emp["TH-W"])[0]["status"] == "holiday")
    check("... also after a refused explanation", excs("TH-S", "2026-08-19") == {})
    check("the roster page shows the holiday", "hrm.time.ros.holiday" in page(hr, "/hr/time/roster?week=2026-08-19")[1])
    post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": day_sh, "employee_id": emp["TH-S"], "holiday_work": "1",
                                        "from_date": "2026-08-19", "policy": "overwrite"})
    punch("TH-S", "2026-08-19", "08:00", "16:00")
    build("2026-08-19", "2026-08-19")
    ot = q("SELECT category, minutes FROM hrm_overtime WHERE employee_id=? AND work_date='2026-08-19'", emp["TH-S"])
    check("deliberate work on a holiday keeps the shift and is holiday overtime",
          plan("TH-S", "2026-08-19") == ("holiday", "THDAY") and ot == [{"category": "public_holiday", "minutes": 450}], ot)
    x("DELETE FROM hrm_overtime WHERE employee_id=?", emp["TH-S"])

    # ---- approved leave after a refused explanation --------------------------------------------
    for lt in ("annual", "unpaid", "sick"):
        x("UPDATE hrm_leave_types SET status='confirmed' WHERE code=?", lt)
    for code in ("TH-W", "TH-T", "TH-S"):
        cc = get_db()
        L.entry(cc, emp[code], "annual", "accrual", "10", "2026-01-01", "test")
        cc.commit()
        cc.close()
    build("2026-08-10", "2026-08-12", "TH-W")
    x("UPDATE hrm_att_exceptions SET status='rejected' WHERE employee_id=? AND work_date='2026-08-10'", emp["TH-W"])
    check("a refused absence is deducted", totals("TH-W")["absent_days"] == 3)

    # ---- entering leave for a worker with no account --------------------------------------------
    form = {"kind": "leave", "leave_type": "annual", "from_date": "2026-08-10", "to_date": "2026-08-10",
            "reason": "Demo paper form", "employee_id": emp["TH-W"]}
    check("a colleague cannot enter leave for a worker", post(self_, "/hr/me/time-requests/new", form).status_code == 403)
    check("HR personnel cannot for someone who signs in themselves",
          post(pers, "/hr/me/time-requests/new", dict(form, employee_id=emp["TH-S"])).status_code == 403)
    check("the buttons are there", f"employee_id={emp['TH-W']}" in page(mgr, "/hr/team/attendance")[1]
          and f'value="{emp["TH-W"]}"' in page(pers, "/hr/time/console?d=2026-08-12")[1])
    r = post(pers, "/hr/me/time-requests/new", form)
    rq = q("SELECT * FROM hrm_time_requests WHERE employee_id=? ORDER BY id DESC LIMIT 1", emp["TH-W"])
    check("HR personnel enters it", r.status_code == 302 and rq and rq[0]["requested_by"] == uid["th.pers"], flash_of(pers))
    rid = rq[0]["id"]
    post(pers, f"/hr/me/time-requests/{rid}/decide", {"decision": "approve"})
    check("whoever entered it cannot approve it", q("SELECT status FROM hrm_time_requests WHERE id=?", rid)[0]["status"] == "pending")
    post(mgr, f"/hr/me/time-requests/{rid}/decide", {"decision": "approve"})
    check("the direct manager approves; the refused absence is gone with it",
          q("SELECT status FROM hrm_time_requests WHERE id=?", rid)[0]["status"] == "approved"
          and excs("TH-W", "2026-08-10") == {} and totals("TH-W")["absent_days"] == 2, totals("TH-W"))
    r = post(mgr, "/hr/me/time-requests/new", dict(form, from_date="2026-08-11", to_date="2026-08-11"))
    rid2 = q("SELECT MAX(id) AS i FROM hrm_time_requests")[0]["i"]
    post(mgr, f"/hr/me/time-requests/{rid2}/decide", {"decision": "approve"})
    check("a manager enters leave for their own team, and HR decides it instead",
          r.status_code == 302 and q("SELECT status FROM hrm_time_requests WHERE id=?", rid2)[0]["status"] == "pending"
          and wf.pending_for(U("th.hrm")) != [])
    post(hr, f"/hr/me/time-requests/{rid2}/decide", {"decision": "approve"})
    check("... approved by HR", q("SELECT status FROM hrm_time_requests WHERE id=?", rid2)[0]["status"] == "approved")
    check("a manager cannot for another team", post(mgr, "/hr/me/time-requests/new", dict(form, employee_id=emp["TH-X"])).status_code == 403)

    # ---- half a day of leave --------------------------------------------------------------------
    post(ta, "/hr/me/time-requests/new", dict(form, from_date="2026-08-13", to_date="2026-08-13", half_day="1"))
    rid3 = q("SELECT MAX(id) AS i FROM hrm_time_requests")[0]["i"]
    before = totals("TH-W")
    post(mgr, f"/hr/me/time-requests/{rid3}/decide", {"decision": "approve"})
    after = totals("TH-W")
    check("missing the other half of a half-day leave costs half a day",
          after["absent_days"] - before["absent_days"] == Decimal("0.5"), (before, after))
    punch("TH-W", "2026-08-13", "08:00", "12:00")
    build("2026-08-13", "2026-08-13", "TH-W")
    after = totals("TH-W")
    check("working it is half a day worked", excs("TH-W", "2026-08-13") == {} and after["worked_days"] == Decimal("0.5"), after)

    # ---- documents ---------------------------------------------------------------------------------
    sick = {"kind": "leave", "leave_type": "sick", "from_date": "2026-09-14", "to_date": "2026-09-15"}
    post(self_, "/hr/me/time-requests/new", sick)
    check("sick leave without its document is refused", "hrm.leave.err.doc_required" in page(self_, "/hr/me/leave")[1]
          or not q("SELECT id FROM hrm_time_requests WHERE leave_type='sick'"))
    post(self_, "/hr/me/time-requests/new", dict(sick, doc=(io.BytesIO(b"<html>"), "a.pdf", "application/pdf")))
    check("a file that is not what it says is refused", not q("SELECT id FROM hrm_time_requests WHERE leave_type='sick'"))
    r = post(self_, "/hr/me/time-requests/new", dict(sick, doc=(io.BytesIO(PNG), "report.png", "image/png")))
    sid = q("SELECT MAX(id) AS i FROM hrm_time_requests WHERE leave_type='sick'")[0]["i"]
    check("with a photo it is sent", r.status_code == 302 and sid)
    url = f"/hr/me/time-requests/{sid}/document"
    check("the owner, the deciding manager and T&A open the document",
          all(c2.get(url).get_data() == PNG for c2 in (self_, mgr, ta)) and url in page(self_, f"/hr/me/time-requests/{sid}")[1])
    check("a viewer of attendance does not", client("th.pay").get(url).status_code == 404 and pers.get(url).status_code == 404)

    # ---- T&A and their own leave --------------------------------------------------------------------
    rid4, err = R.submit(U("th.ta"), q("SELECT * FROM prob_employees WHERE id=?", emp["TH-T"])[0],
                         {"kind": "leave", "leave_type": "annual", "from_date": "2026-09-10", "to_date": "2026-09-17"})
    post(mgr, f"/hr/me/time-requests/{rid4}/decide", {"decision": "approve"})
    E.today = lambda: date(2026, 9, 14)
    check("T&A cannot take back their own leave once it started", err is None
          and R.revoke(U("th.ta"), rid4, "demo") == "revoke_started"
          and R.shorten(U("th.ta"), rid4, "2026-09-12", "demo") == "shorten_past")
    check("... and is not offered the button", f"{rid4}/revoke" not in page(ta, f"/hr/me/time-requests/{rid4}")[1])
    E.today = lambda: NOW

    # ---- the new year ----------------------------------------------------------------------------------
    s_emp = q("SELECT * FROM prob_employees WHERE id=?", emp["TH-S"])[0]
    ny = {"kind": "leave", "leave_type": "annual", "from_date": "2026-12-29", "to_date": "2027-01-04"}
    check("a leave over the new year needs both balances", R.submit(U("th.self"), s_emp, ny)[1] == "next_year_balance")
    cc = get_db()
    L.entry(cc, emp["TH-S"], "annual", "accrual", "10", "2027-01-01", "test")
    cc.commit()

    def left(y):
        c3 = get_db()
        try:
            return L.year_balance(c3, emp["TH-S"], "annual", y)
        finally:
            c3.close()
    n27 = R.count_days(cc, {"count_basis": "working"}, date(2027, 1, 1), date(2027, 1, 4))
    cc.close()
    rid5, err = R.submit(U("th.self"), s_emp, ny)
    check("each year pays its own days", err is None and left(2026) == 7 and left(2027) == 10 - n27, (err, left(2026), left(2027)))
    check("a refusal gives both years back", R.cancel(U("th.self"), rid5) is None and left(2026) == 10 and left(2027) == 10)
    rid5, err = R.submit(U("th.self"), s_emp, ny)
    post(mgr, f"/hr/me/time-requests/{rid5}/decide", {"decision": "approve"})
    check("shortening back into December returns January's days and one of December",
          R.shorten(U("th.self"), rid5, "2026-12-30", "demo") is None and left(2026) == 8 and left(2027) == 10, (left(2026), left(2027)))
    check("withdrawing returns the rest", R.revoke(U("th.self"), rid5, "demo") is None and left(2026) == 10 and left(2027) == 10)
    check("a second withdrawal returns nothing", R.revoke(U("th.self"), rid5, "demo") == "not_approved" and left(2026) == 10)

    # ---- all or nothing ------------------------------------------------------------------------------
    n0, real = q("SELECT COUNT(*) AS n FROM hrm_time_requests")[0]["n"], wf._enter

    def boom(*a, **k):
        raise RuntimeError("demo failure")
    nov = {"kind": "leave", "leave_type": "annual", "from_date": "2026-11-02", "to_date": "2026-11-03"}
    wf._enter = boom
    try:
        rid6, err = R.submit(U("th.self"), s_emp, nov)
    finally:
        wf._enter = real
    check("a request whose workflow cannot start leaves nothing behind", err == "save_failed" and left(2026) == 10
          and q("SELECT COUNT(*) AS n FROM hrm_time_requests")[0]["n"] == n0
          and not q("SELECT id FROM hrm_wf_instances WHERE process_key='p22_request' AND status='open' AND "
                    "subject_id NOT IN (SELECT id FROM hrm_time_requests)"))
    rid6, err = R.submit(U("th.self"), s_emp, nov)
    check("... and the next try works", err is None and left(2026) == 8)
    R.cancel(U("th.self"), rid6)

    # ---- a new leave type ------------------------------------------------------------------------------
    post(ta, "/hr/time/leave-admin/type", {"name_en": "Demo Childcare", "name_ar": "رعاية طفل", "count_basis": "calendar",
                                           "max_days_per_request": "730"})
    t = q("SELECT * FROM hrm_leave_types WHERE code='demo_childcare'")
    check("T&A adds a leave type, blocked", t and t[0]["status"] == "blocked" and not t[0]["is_paid"], t)
    cc_form = {"kind": "leave", "leave_type": "demo_childcare", "from_date": "2027-01-10", "to_date": "2028-06-30"}
    check("a blocked type cannot be requested", R.submit(U("th.self"), s_emp, cc_form)[1] == "type_blocked")
    check("only the HR manager confirms it", post(ta, "/hr/time/leave-admin/type", {"id": t[0]["id"], "confirm": "1"}).status_code == 403)
    post(hr, "/hr/time/leave-admin/type", {"id": t[0]["id"], "confirm": "1"})
    rid7, err = R.submit(U("th.self"), s_emp, cc_form)
    check("confirmed, it covers more than a year (its own limit)", err is None, err)
    check("... and not more than its limit", R.submit(U("th.self"), s_emp, dict(cc_form, from_date="2029-01-01",
                                                                                to_date="2031-06-30"))[1] == "max_days")
    check("a type with no limit keeps the 365 days", R.submit(U("th.self"), s_emp, dict(
        cc_form, leave_type="unpaid", from_date="2029-01-01", to_date="2030-06-30"))[1] == "range_too_long")
    check("the form offers it", "demo_childcare" in page(self_, "/hr/me/time-requests/new")[1])
    R.cancel(U("th.self"), rid7)
    R.cancel(U("th.self"), sid)

    # ---- reduced hours -----------------------------------------------------------------------------------
    punch("TH-W", "2026-08-24", "09:00", "16:00")
    build("2026-08-24", "2026-08-24", "TH-W")
    check("an hour late is an exception", excs("TH-W", "2026-08-24") == {"late": "open"})
    post(ta, "/hr/time/reduced-hours", {"action": "add", "employee_id": emp["TH-W"], "minutes": "60",
                                        "from_date": "2026-08-20", "to_date": "2026-12-31", "reason": "demo"})
    h = q("SELECT * FROM hrm_reduced_hours WHERE employee_id=?", emp["TH-W"])[0]
    build("2026-08-24", "2026-08-24", "TH-W")
    check("a typed entitlement does nothing until confirmed", h["status"] == "blocked" and excs("TH-W", "2026-08-24") == {"late": "open"})
    check("T&A cannot confirm it", post(ta, "/hr/time/reduced-hours", {"action": "confirm", "id": h["id"]}).status_code == 403)
    post(hr, "/hr/time/reduced-hours", {"action": "confirm", "id": h["id"]})
    check("confirmed, the hour is hers and the day is clean at once", excs("TH-W", "2026-08-24") == {})
    post(hr, "/hr/time/reduced-hours", {"action": "end", "id": h["id"]})
    h = q("SELECT status, to_date FROM hrm_reduced_hours WHERE id=?", h["id"])[0]
    check("ending it keeps the days already used", (h["status"], h["to_date"]) == ("confirmed", "2026-09-09"), h)
    check("the pages open", all(page(c2, u)[0] == 200 for c2 in (ta, hr, pers) for u in (
        "/hr/time/roster?week=2026-08-19", "/hr/time/periods?period=" + P, "/hr/time/overtime", "/hr/time/console",
        "/hr/time/leave-admin", "/hr/time/options")))
    html = page(hr, "/hr/time/overtime")[1]
    check("the overtime page shows payroll's rates and types none of its own",
          "P-OT-DAY" in html and 'name="time.ot_rate.ordinary"' not in html)

    # ---- my team with someone clocked in today ---------------------------------------------------------
    punch("TH-W", NOW.isoformat(), "08:01")
    code, html = page(mgr, "/hr/team/attendance")
    check("My team opens when someone has clocked in", code == 200 and "08:01" in html, code)

    # ---- department scope ---------------------------------------------------------------------------------
    build("2026-08-24", "2026-08-24")
    for u in ("/hr/time/console?d=2026-08-24&status=all", "/hr/time/roster?week=2026-08-19", f"/hr/time/periods?period={P}",
              "/hr/time/overtime?status=all", "/hr/time/leave-admin?tab=ledger", "/hr/time/devices"):
        code, html = page(scoped, u)
        check(f"a department user sees only their department on {u.split('?')[0]}", code == 200 and "TH-W" not in html
              and "TH-S" not in html, code)
    check("... in the console they do see their own", "TH-X" in page(scoped, "/hr/time/console?d=2026-08-24&status=all")[1])
    exc = q("SELECT id FROM hrm_att_exceptions WHERE employee_id=? LIMIT 1", emp["TH-S"])[0]["id"]
    check("... and act on nobody else", scoped.get(f"/hr/me/time-requests/{rid}").status_code == 404
          and scoped.get(f"/hr/time/leave-admin?tab=ledger&employee_id={emp['TH-W']}").status_code == 404
          and post(scoped, f"/hr/time/exceptions/{exc}/waive", {"reason": "x"}).status_code == 404
          and post(scoped, "/hr/time/overtime/record", {"employee_id": emp["TH-W"], "work_date": "2026-08-20", "category": "ordinary",
                                                        "minutes": 30, "authorisation": "pre_approved", "reason": "x"}).status_code == 404
          and post(scoped, "/hr/time/periods/close", {"period": P}).status_code == 403
          and post(scoped, "/hr/me/time-requests/new", form).status_code == 403)

    x("UPDATE users SET scope_department='Demo Cutting TH' WHERE username='th.hrm'")
    code, body = page(hr, "/hr/time/attendance.csv?from_date=2026-08-01&to_date=2026-08-31")
    check("... nor in the exports", code == 200 and "TH-X" in body and "TH-W" not in body
          and "TH-W" not in page(hr, f"/hr/time/periods/{P}/totals.csv")[1], code)
    x("UPDATE users SET scope_department=NULL WHERE username='th.hrm'")

    # ---- close, reopen ---------------------------------------------------------------------------------------
    x("UPDATE hrm_settings SET value='confirmed' WHERE key='time.settings_status'")
    build("2026-08-01", "2026-08-31")
    x("UPDATE hrm_att_exceptions SET created_at='2026-08-31 00:00:00'")
    x("UPDATE hrm_overtime SET status='rejected' WHERE status='pending'")
    post(ta, "/hr/time/periods/close", {"period": P})
    cc = get_db()
    closed = E.is_closed(cc, P)
    cc.close()
    check("the month closes", closed, flash_of(ta))
    x("INSERT INTO hrm_pay_runs (period, status, totals_json, created_at) VALUES (?, 'approved', ?, '2026-09-01')",
      P, json.dumps({"inputs_fp": "abc", "net": "1"}))
    run_id = q("SELECT id FROM hrm_pay_runs WHERE period=?", P)[0]["id"]
    check("T&A cannot reopen it", post(ta, "/hr/time/periods/reopen", {"period": P, "reason": "x"}).status_code == 403)
    post(hr, "/hr/time/periods/reopen", {"period": P})
    cc = get_db()
    check("a reason is required", E.is_closed(cc, P))
    x("UPDATE hrm_pay_runs SET status='locked' WHERE id=?", run_id)
    check("a locked payroll month stays closed", E.reopen_period(cc, P, U("th.hrm"), "x") == {"error": "payroll_locked"})
    cc.rollback()
    cc.close()
    check("... and the page says why", "hrm.time.err.payroll_locked" in page(hr, f"/hr/time/periods?period={P}")[1])
    x("UPDATE hrm_pay_runs SET status='approved' WHERE id=?", run_id)
    post(hr, "/hr/time/periods/reopen", {"period": P, "reason": "Demo: one absence was wrong"})
    from app.hrm import contracts as k
    from app.hrm.payroll import runs as PR
    cc = get_db()
    run_row = cc.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (run_id,)).fetchone()
    check("the HR manager reopens it and payroll gets nothing from it", not E.is_closed(cc, P) and k.closed_totals(cc, P) is None)
    check("the payroll run on its way must be recalculated (it cannot lock)", "inputs_changed" in PR.lock_check(cc, run_row))
    cc.close()
    check("reopening is audited with its reason", "one absence was wrong" in q(
        "SELECT detail FROM audit_logs WHERE action='hrm_time_period_reopen' ORDER BY id DESC LIMIT 1")[0]["detail"])
    check("payroll is told", q("SELECT id FROM notifications WHERE title='Attendance month reopened' AND target_user='th.pay'"))
    post(ta, "/hr/time/periods/close", {"period": P})
    cc = get_db()
    check("it closes again", E.is_closed(cc, P))
    # ---- early leaving deducted like lateness: an option, off and blocked ----
    t0 = k.closed_totals(cc, P)[emp["TH-S"]]
    cc.execute("INSERT INTO hrm_att_exceptions (employee_id, work_date, kind, minutes, status, created_at) "
               "VALUES (?, '2026-08-25', 'early_leave', 45, 'open', '2026-08-31')", (emp["TH-S"],))
    cc.execute("UPDATE hrm_settings SET value='yes' WHERE key='time.opt.early_as_late'")
    blocked = E.month_totals(cc, P)[emp["TH-S"]]["late_minutes"]
    cc.execute("UPDATE hrm_settings SET value='confirmed' WHERE key='time.opt_status'")
    on = E.month_totals(cc, P)[emp["TH-S"]]["late_minutes"]
    check("early-leave minutes join the late minutes only once the option is confirmed",
          OPT.OPTIONS["time.opt.early_as_late"] == "" and blocked == t0["late_minutes"] and on == blocked + 45, (t0, blocked, on))
    cc.rollback()

    # ---- the yearly accrual in bulk --------------------------------------------------------------------------
    cc.execute("UPDATE hrm_leave_rules SET status='confirmed' WHERE leave_type='annual'")
    check("nobody is granted leave for a year before their hire", L.entitlement(
        [dict(r) for r in cc.execute("SELECT * FROM hrm_leave_rules").fetchall()], {"hire_date": "2027-03-01"}, 2026) == (None, None))
    out = L.accrual_run(cc, 2027, dry_run=False, by="test")
    again = L.accrual_run(cc, 2027, dry_run=False, by="test")
    want = {emp[i]: Decimal("21") for i in emp}
    check("the accrual posts everyone once and keeps the derived copy in step",
          out["granted"] >= len(emp) and again["granted"] == 0
          and {i: L.year_balance(cc, i, "annual", 2027) for i in want} == want
          and all(r["entitled"] == 21 for r in cc.execute("SELECT entitled FROM ppl_leave_balance WHERE leave_type='annual' "
                                                          "AND year=2027 AND employee_id=?", (emp["TH-W"],)).fetchall()),
          (out["granted"], again["granted"], {i: L.year_balance(cc, emp[i], "annual", 2027) for i in emp}))
    cc.rollback()
    cc.close()
    check("every form on the new panels carries the CSRF token", not [i for u in (
        "/hr/time/roster", "/hr/time/leave-admin", f"/hr/time/periods?period={P}") for i in re.findall(
        r'<input[^>]*name="_csrf"[^>]*>', page(ta, u)[1]) if 'value="tok"' not in i])


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
