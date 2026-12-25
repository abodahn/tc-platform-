"""HR time & leave — round two: whole punch files, clock numbers from the employee file, days nobody
should pay for (after leaving, suspended, medical reasons), the rest day worked, and the long lists.

    python -m app.hrm.time.tests_time_g5

Runs on a throw-away SQLite DB; run(app) takes any other test app (used on PostgreSQL too).
Synthetic demo data only (no real staff). The clock stands on 10 September 2026.
"""
import io
import json
import re
import sys
from datetime import date, datetime, timedelta

from app.hrm.time import tests_time as TT

check, FAIL = TT.check, TT.FAIL
NOW = date(2026, 9, 10)


def run(app=None):
    own_app = app is None
    app = app or TT._app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    from app.hrm.er import services as ER
    from app.hrm.time import engine as E
    real = E.today, ER.today
    E.today = ER.today = lambda: NOW
    try:
        with app.app_context():
            walk(app)
    finally:
        E.today, ER.today = real
    if own_app:
        print("\n%d failed" % len(FAIL) if FAIL else "\nall ok")
    return not FAIL


def walk(app):
    from app.db import get_db
    from app.hrm.er import services as ER
    from app.hrm.time import devices as DV, engine as E, requests as R, schema as S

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

    x("INSERT INTO hrm_departments (name_en, active) VALUES ('Demo Knit G5', 1)")
    dep = q("SELECT id FROM hrm_departments WHERE name_en='Demo Knit G5'")[0]["id"]
    for s in ("Demo Row A G5", "Demo Row B G5"):
        x("INSERT INTO hrm_sections (name_en, department_id, active) VALUES (?, ?, 1)", s, dep)
    sec_a, sec_b = (q("SELECT id FROM hrm_sections WHERE name_en=?", s)[0]["id"] for s in ("Demo Row A G5", "Demo Row B G5"))
    x("INSERT INTO hrm_shifts (code, name_en, start_time, end_time, break_minutes, active) VALUES ('G5DAY','G5DAY','08:00','16:00',30,1)")
    sh = q("SELECT id FROM hrm_shifts WHERE code='G5DAY'")[0]["id"]
    uid, emp = {}, {}
    for un, role, dept in (("g5.ta", "hr_ta_officer", None), ("g5.hrm", "hr_manager", None), ("g5.spec", "hr_er_specialist", None),
                           ("g5.pers", "hr_personnel", None), ("g5.self", "normal_user", None),
                           ("g5.other", "hr_ta_officer", "Demo Other G5")):
        x("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, hrm_link_verified, "
          "created_at) VALUES (?, 'x', ?, ?, 1, ?, 1, '2026-01-01')", un, un, role, dept)
        uid[un] = q("SELECT id FROM users WHERE username=?", un)[0]["id"]

    def person(code, fp=None, user=None, section=None, dept="Demo Knit G5"):
        x("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, section_id, user_id, shift_id, "
          "fingerprint_id, hire_date, active, is_deleted, employment_status) VALUES (?,?,?,?,?,?,?,?,'2020-01-01',1,0,'active')",
          code, "Demo " + code, dept, dep, section, uid.get(user), sh, fp)
        emp[code] = q("SELECT id FROM prob_employees WHERE employee_code=?", code)[0]["id"]
    person("G5-A", "95001", section=sec_a)
    person("G5-B", "95002", section=sec_a)
    person("G5-C", "95003", section=sec_b)
    person("G5-D", "95003", section=sec_b)            # the same number typed on two files
    person("G5-S", None, "g5.self", sec_b)
    person("G5-T", None, "g5.ta", sec_b)
    person("G5-Z", "95009", dept="Demo Other G5")

    def U(n):
        return q("SELECT * FROM users WHERE username=?", n)[0]

    def client(n):
        cli = app.test_client()
        with cli.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
        return cli
    ta, hr, spec, pers, self_, other = (client(n) for n in ("g5.ta", "g5.hrm", "g5.spec", "g5.pers", "g5.self", "g5.other"))

    def post(cli, url, data=None):
        return cli.post(url, data={"_csrf": "tok", **(data or {})})

    def page(cli, url):
        r = cli.get(url)
        return r.status_code, r.get_data(as_text=True)

    def flash_of(cli):
        with cli.session_transaction() as ss:
            return [m for _, m in ss.pop("_flashes", [])]

    def day_of(code, day):
        r = q("SELECT * FROM ppl_attendance WHERE employee_id=? AND work_date=?", emp[code], day)
        return r[0] if r else None

    def excs(code, day):
        return {r["kind"]: r["status"] for r in q("SELECT kind, status FROM hrm_att_exceptions WHERE employee_id=? AND "
                                                  "work_date=?", emp[code], day)}

    def build(a, b, *codes):
        cc = get_db()
        E.build_range(cc, a, b, [emp[i] for i in codes], by="test")
        cc.commit()
        cc.close()

    # ---- 54: a file longer than 20,000 rows keeps its end -------------------------------------
    for code in ("G5GATE1", "G5GATE2"):
        post(ta, "/hr/time/devices/save", {"code": code, "name": code, "kind": "zkteco"})
    d1, d2 = (q("SELECT * FROM hrm_devices WHERE code=?", i)[0]["id"] for i in ("G5GATE1", "G5GATE2"))
    base = datetime(2026, 8, 1, 6, 0)
    rows = [f"9{i % 700:04d}x,{(base + timedelta(minutes=i)).strftime('%Y-%m-%d %H:%M:%S')}" for i in range(20050)]
    rows += ["95001,2026-09-08 08:00:00", "95001,2026-09-08 16:00:00"]
    flash_of(ta)
    r = ta.post("/hr/time/devices/import", data={"_csrf": "tok", "device_id": d1, "file": (
        io.BytesIO(("user,time\n" + "\n".join(rows)).encode()), "month.csv")}, content_type="multipart/form-data")
    b = q("SELECT * FROM hrm_punch_batches WHERE device_id=? ORDER BY id DESC", d1)[0]
    check("a punch file of 20,052 rows is stored to the last row",
          r.status_code == 302 and (b["rows_total"], b["inserted"], b["rejected"]) == (20052, 20052, 0), b)
    a = day_of("G5-A", "2026-09-08")
    # ---- 55: the number on the employee file is enough ------------------------------------------
    check("... and its last two rows pay the day of the person whose file has the clock number",
          a and (a["status"], a["check_in"], a["check_out"]) == ("present", "08:00", "16:00"), a)
    check("rows of unknown numbers are said, not a plain 'received'", flash_of(ta) == ["hrm.time.msg.imported_check"])

    def imp(dev, *rr):
        ta.post("/hr/time/devices/import", data={"_csrf": "tok", "device_id": dev, "file": (
            io.BytesIO(("user,time\n" + "\n".join(rr)).encode()), "p.csv")}, content_type="multipart/form-data")
    imp(d1, "95003,2026-09-08 08:00:00", "95003,2026-09-08 16:00:00")
    check("a number two active people share matches nobody",
          {p["employee_id"] for p in q("SELECT employee_id FROM hrm_punches WHERE device_user='95003'")} == {None})
    post(ta, "/hr/time/devices/map", {"device_id": d2, "device_user": "95001", "employee_code": "G5-B"})
    imp(d2, "95001,2026-09-08 08:05:00", "95001,2026-09-08 16:00:00")
    cc = get_db()
    check("on another clock the same number is somebody else, by hand",
          DV.mapping(cc, d1)["95001"] == emp["G5-A"] and DV.mapping(cc, d2)["95001"] == emp["G5-B"])
    cc.close()
    check("... each has their own punches", day_of("G5-B", "2026-09-08")["check_in"] == "08:05"
          and day_of("G5-A", "2026-09-08")["check_in"] == "08:00")
    # the double number is corrected on the file: the waiting punches find their owner
    x("UPDATE prob_employees SET fingerprint_id='95004' WHERE id=?", emp["G5-D"])
    check("personnel cannot link punches", post(pers, "/hr/time/devices/link").status_code == 403)
    post(ta, "/hr/time/devices/link")
    check("waiting punches are linked by the corrected number and the day is built",
          (day_of("G5-C", "2026-09-08") or {}).get("status") == "present"
          and q("SELECT 1 AS x FROM audit_logs WHERE action='hrm_time_punch_link'"), day_of("G5-C", "2026-09-08"))
    # a wrong mapping corrected: the day leaves the wrong person too
    post(ta, "/hr/time/devices/map", {"device_id": d2, "device_user": "95001", "employee_code": "G5-S"})
    check("re-mapping rebuilds the day of both people",
          day_of("G5-S", "2026-09-08")["status"] == "present" and day_of("G5-B", "2026-09-08")["status"] == "absent",
          (day_of("G5-S", "2026-09-08"), day_of("G5-B", "2026-09-08")))
    code, html = page(ta, "/hr/time/devices")
    check("the devices page counts every unknown number, page by page",
          code == 200 and "/ 700</bdi>" in html and page(ta, "/hr/time/devices?up=2")[0] == 200
          and html.count('<option value="G5-A"') == 1, html.count("<option"))

    # ---- 13: nothing after the last day, even before the exit is completed ----------------------
    x("INSERT INTO hrm_exits (employee_id, status, kind, lwd, notice_date, created_at, updated_at) "
      "VALUES (?, 'in_progress', 'resignation', '2026-09-05', '2026-09-01', '2026-09-01', '2026-09-01')", emp["G5-D"])
    build("2026-09-03", "2026-09-09", "G5-D")
    got = {r["work_date"]: r["status"] for r in q("SELECT work_date, status FROM ppl_attendance WHERE employee_id=?", emp["G5-D"])}
    check("days after the last working day of an open exit are no absences",
          got.get("2026-09-05") == "absent" and not any(d > "2026-09-05" for d in got) and excs("G5-D", "2026-09-07") == {}, got)

    # ---- 14: the weekly rest day worked on purpose is rest-day overtime ---------------------------
    fri = "2026-09-04"
    post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": sh, "employee_id": emp["G5-B"], "include_rest": "1",
                                        "from_date": fri, "to_date": "2026-09-05", "policy": "overwrite"})
    for t in ("08:00", "16:00"):
        x("INSERT INTO hrm_punches (employee_id, device_user, ts, source, created_at) VALUES (?,'g5',?,'import','2026-09-01')",
          emp["G5-B"], E.local_to_utc(datetime.fromisoformat(f"{fri} {t}")))
    build(fri, "2026-09-05", "G5-B")
    ot = {(o["work_date"], o["category"]): o["minutes"] for o in q("SELECT * FROM hrm_overtime WHERE employee_id=?", emp["G5-B"])}
    check("a rest day worked from the roster is rest-day overtime, all of it", ot.get((fri, "rest_day")) == 450, ot)
    check("... and the plain Saturday of the same assignment is a normal day", q(
        "SELECT rest_work FROM hrm_roster WHERE employee_id=? AND work_date='2026-09-05'", emp["G5-B"])[0]["rest_work"] == 0)
    code, html = page(ta, f"/hr/time/roster?week={fri}&sec={sec_a}")
    check("the roster page shows the shift on the rest day", code == 200 and "hrm.time.ros.rest_work" in html)
    post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": sh, "employee_id": emp["G5-B"], "from_date": fri,
                                        "to_date": "2026-09-05", "policy": "overwrite"})
    check("assigned again without the box, it is a plain rest day",
          (lambda r_: (r_["status"], r_["rest_work"]))(q("SELECT status, rest_work FROM hrm_roster WHERE employee_id=? AND "
                                                       "work_date=?", emp["G5-B"], fri)[0]) == ("off", 0))

    # ---- 44 / 46: a department of any size, a section, a name --------------------------------------
    cc = get_db()
    for i in range(320):
        cc.execute("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, section_id, hire_date, "
                   "active, is_deleted, employment_status) VALUES (?,?,'Demo Big G5',?,?,'2020-01-01',1,0,'active')",
                   (f"G5B{i:03d}", f"Demo big {i}", dep, sec_b))
    cc.commit()
    cc.close()
    code, html = page(ta, "/hr/time/roster?week=2026-09-07&dept=Demo%20Big%20G5")
    check("the roster says 300 of 320 and offers the next page; the picker has all 320",
          code == 200 and "1–300 / 320" in html and "p=2" in html and "G5B319" in html, code)
    code, html = page(ta, "/hr/time/roster?week=2026-09-07&dept=Demo%20Big%20G5&p=2")
    check("... the last 20 are on page 2", "301–320 / 320" in html)
    code, html = page(ta, "/hr/time/roster?week=2026-09-07&q=g5b31")
    check("a name or a code finds the people", "<td>G5B319" in html and "<td>G5B119" not in html)
    post(ta, "/hr/time/roster/assign", {"mode": "shift", "shift_id": sh, "sec": sec_a, "from_date": "2026-09-14",
                                        "to_date": "2026-09-14"})
    check("a shift is given to one section only", {r_["employee_id"] for r_ in q(
        "SELECT employee_id FROM hrm_roster WHERE work_date='2026-09-14'")} == {emp["G5-A"], emp["G5-B"]})

    # ---- 59 / 61: the console finds people; one reason clears a dead clock's day --------------------
    cc = get_db()
    big = {r_["id"] for r_ in cc.execute("SELECT id FROM prob_employees WHERE department='Demo Big G5'").fetchall()}
    cc.execute("UPDATE prob_employees SET shift_id=? WHERE department='Demo Big G5'", (sh,))
    E.build_range(cc, "2026-09-07", "2026-09-08", big, by="test")
    cc.commit()
    cc.close()
    url = "/hr/time/console?d=2026-09-08&kind=absence&dept=Demo%20Big%20G5"
    code, html = page(ta, url)
    check("the console shows the first 500 of 640 and says so", code == 200 and "1–500 / 640" in html and "G5B000" in html, code)
    check("... and the rest on the next page", "501–640 / 640" in page(ta, url + "&xp=2")[1])
    code, html = page(ta, "/hr/time/console?d=2026-09-08&q=g5b007")
    check("search by code: one person's day and exceptions", "primary>G5B007" in html and "primary>G5B008" not in html)
    build("2026-09-08", "2026-09-08", "G5-T")
    ids = [r_["id"] for r_ in q("SELECT x.id FROM hrm_att_exceptions x JOIN prob_employees e ON e.id=x.employee_id WHERE "
                               "e.department='Demo Big G5' AND x.work_date='2026-09-08' AND x.status='open'")]
    own = q("SELECT id FROM hrm_att_exceptions WHERE employee_id=? AND work_date='2026-09-08'", emp["G5-T"])[0]["id"]
    flash_of(ta)
    post(ta, "/hr/time/exceptions/waive", {"xid": ids[:3]})
    check("no reason, nothing waived", flash_of(ta) == ["hrm.leave.err.reason_required"] and q(
        "SELECT status FROM hrm_att_exceptions WHERE id=?", ids[0])[0]["status"] == "open")
    post(other, "/hr/time/exceptions/waive", {"xid": ids[:3], "reason": "x"})
    check("another department's officer waives none of them", flash_of(other) == ["hrm.time.msg.waived_some"] and q(
        "SELECT status FROM hrm_att_exceptions WHERE id=?", ids[0])[0]["status"] == "open")
    check("personnel cannot waive", post(pers, "/hr/time/exceptions/waive", {"xid": ids[:1], "reason": "x"}).status_code == 403)
    post(ta, "/hr/time/exceptions/waive", {"xid": ids + [own], "reason": "The clock was down (demo)"})
    left = {r_["status"] for r_ in q("SELECT status FROM hrm_att_exceptions WHERE work_date='2026-09-08' AND employee_id IN "
                                    "(SELECT id FROM prob_employees WHERE department='Demo Big G5')")}
    check("320 people cleared with one reason, except the officer's own row", left == {"waived"}
          and q("SELECT status FROM hrm_att_exceptions WHERE id=?", own)[0]["status"] == "open"
          and flash_of(ta) == ["hrm.time.msg.waived_some"], left)
    log = q("SELECT detail FROM audit_logs WHERE action='hrm_time_exception_waive' ORDER BY id DESC")[0]["detail"]
    check("... audited old -> new with the reason", "open 320" in log and "-> waived: The clock was down (demo)" in log, log[:160])
    E.is_closed, real = (lambda conn, p: True), E.is_closed
    try:
        more = [r_["id"] for r_ in q("SELECT x.id FROM hrm_att_exceptions x JOIN prob_employees e ON e.id=x.employee_id WHERE "
                                    "e.department='Demo Big G5' AND x.work_date='2026-09-07' AND x.status='open'")]
        post(ta, "/hr/time/exceptions/waive", {"xid": more, "reason": "late (demo)"})
    finally:
        E.is_closed = real
    check("a closed month is not touched", more and q("SELECT status FROM hrm_att_exceptions WHERE id=?", more[0])[0]["status"] == "open")

    # ---- 60: absent in a row -----------------------------------------------------------------------
    build("2026-09-01", "2026-09-09", "G5-A", "G5-C", "G5-S")
    got = {r_["employee_code"]: (r_["first_day"], r_["n"]) for r_ in (lambda cc: (R.absent_in_row(cc, U("g5.spec")), cc.close())[0])(get_db())}
    check("absent in a row counts the working days since the last day worked",
          "G5-A" not in got and got.get("G5-D", (None,))[0] is not None and got["G5-D"][1] == 2, (got.get("G5-A"), got.get("G5-D")))
    code, html = page(spec, "/hr/time/absent")
    check("employee relations sees the list and opens a case from it", code == 200 and "G5-D" in html
          and f"employee_id={emp['G5-D']}" in html and "hrm.time.abs.no_rule" in html and "hrm.time.abs.warn" not in html, code)
    check("the ER queue counts them", "/hr/time/absent" in page(spec, "/hr/er")[1] or "/hr/time/absent" in page(spec, "/hr/er/queue")[1])
    check("an ordinary employee cannot open it", self_.get("/hr/time/absent").status_code == 403)
    check("another department's officer does not see them", "G5-D" not in page(other, "/hr/time/absent")[1])
    from app.hrm.time import options as OPT
    keep, OPT.active = OPT.active, lambda conn: dict(keep(conn), **{"time.opt.absent_warn_days": "2", "time.opt.absent_final_days": "9"})
    try:
        html = page(ta, "/hr/time/absent")[1]
    finally:
        OPT.active = keep
    check("with Legal's numbers it says which warning is due", "hrm.time.abs.warn" in html and "hrm.time.abs.no_rule" not in html)

    # ---- 34: the reason of a leave stays in HR ------------------------------------------------------
    x("INSERT INTO hrm_time_requests (ref, employee_id, kind, leave_type, from_date, to_date, days, reason, status, created_at) "
      "VALUES ('TR-G5-1', ?, 'leave', 'sick', '2026-08-10', '2026-08-10', '1', 'demo diagnosis', 'approved', '2026-08-10')", emp["G5-A"])
    rid = q("SELECT id FROM hrm_time_requests WHERE ref='TR-G5-1'")[0]["id"]
    x("INSERT INTO ppl_leave (employee_id, leave_type, from_date, to_date, days, reason, status, hrm_request_id, created_at) "
      "VALUES (?, 'sick', '2026-08-10', '2026-08-10', 1, 'demo diagnosis', 'approved', ?, '2026-08-10')", emp["G5-A"], rid)
    x("INSERT INTO ppl_leave (employee_id, leave_type, from_date, to_date, days, reason, status, created_at) "
      "VALUES (?, 'annual', '2026-07-01', '2026-07-01', 1, 'typed on the People page', 'approved', '2026-07-01')", emp["G5-A"])
    for _ in range(2):
        cc = get_db()
        S.create_and_seed(cc)
        cc.commit()
        cc.close()
    check("old copies of a reason become the request number, twice over, and nothing else is touched",
          [r_["reason"] for r_ in q("SELECT reason FROM ppl_leave WHERE employee_id=? ORDER BY id", emp["G5-A"])]
          == ["HR request TR-G5-1", "typed on the People page"])

    # ---- 62: collective leave --------------------------------------------------------------------------
    x("UPDATE hrm_leave_types SET status='confirmed' WHERE code='annual'")
    cc = get_db()
    from app.hrm import contracts as k
    for code, n in (("G5-A", "5"), ("G5-B", "5"), ("G5-C", "1"), ("G5-S", "5"), ("G5-Z", "5")):
        k.leave_entry(cc, emp[code], "annual", "accrual", k.days(n), "2026-01-01", "g5", "test")
    cc.commit()
    cc.close()
    F = {"leave_type": "annual", "from_date": "2026-09-14", "to_date": "2026-09-15", "dept": "Demo Knit G5"}
    qs = "&".join(f"{a_}={b_.replace(' ', '%20')}" for a_, b_ in F.items())
    code, html = page(hr, "/hr/time/leave-admin?tab=collective&" + qs)
    check("the preview names who gets it and who is left out and why", code == 200
          and all(i in html for i in ("G5-A", "G5-B", "G5-S", "G5-C", "hrm.leave.col.why_balance", "hrm.leave.col.why_not_employed"))
          and not q("SELECT 1 AS x FROM hrm_time_requests WHERE from_date='2026-09-14'"), code)
    check("a T&A officer cannot book it", post(ta, "/hr/time/leave-admin/collective", dict(F, reason="x")).status_code == 403
          and "collective_leave" not in page(ta, "/hr/time/leave-admin?tab=collective&" + qs)[1])
    flash_of(hr)
    post(hr, "/hr/time/leave-admin/collective", F)
    check("a reason is required", flash_of(hr) == ["hrm.leave.err.reason_required"]
          and not q("SELECT 1 AS x FROM hrm_time_requests WHERE from_date='2026-09-14'"))
    post(hr, "/hr/time/leave-admin/collective", dict(F, reason="Power maintenance (demo)"))
    post(hr, "/hr/time/leave-admin/collective", dict(F, reason="Power maintenance (demo)"))       # pressed twice
    got = q("SELECT * FROM hrm_time_requests WHERE from_date='2026-09-14' ORDER BY employee_id")
    check("booked once for the three who can pay for it", {g_["employee_id"] for g_ in got} == {emp["G5-A"], emp["G5-B"], emp["G5-S"]}
          and len(got) == 3 and all(g_["status"] == "approved" and str(g_["days"]) in ("2", "2.000") and g_["ppl_leave_id"] for g_ in got), got)
    cc = get_db()
    from app.hrm.time import ledger as L
    bal = {i: str(L.year_balance(cc, emp[i], "annual", 2026)).split(".")[0] for i in ("G5-A", "G5-B", "G5-C", "G5-S", "G5-Z")}
    lv = E.approved_leave(cc, date(2026, 9, 14), date(2026, 9, 15), {emp["G5-A"]})
    cc.close()
    check("two days leave each balance once, nobody goes below zero", bal == {"G5-A": "3", "G5-B": "3", "G5-C": "1", "G5-S": "3", "G5-Z": "5"}, bal)
    check("the days count as approved leave", (emp["G5-A"], "2026-09-14") in lv, list(lv)[:3])
    check("the employee is told, once", len(q("SELECT 1 AS x FROM notifications WHERE target_user='g5.self' AND title=?",
                                             "Collective leave booked for you")) == 1)
    rid = next(g_["id"] for g_ in got if g_["employee_id"] == emp["G5-S"])
    code, html = page(self_, f"/hr/me/time-requests/{rid}")
    check("the employee sees it but cannot take it back", code == 200 and "Power maintenance" in html
          and R.revoke(U("g5.self"), rid, "no") is not None, code)
    check("T&A can withdraw it for one person and the days come back", R.revoke(U("g5.ta"), rid, "needed at work (demo)") is None
          and (lambda cc: (str(L.year_balance(cc, emp["G5-S"], "annual", 2026)).split(".")[0], cc.close())[0])(get_db()) == "5")

    # ---- 45 / 46: one read for a whole team, one write for a whole month ------------------------------------
    me = q("SELECT * FROM prob_employees WHERE id=?", emp["G5-S"])[0]
    has, none = ({"id": 0, "user_id": u_, "manager_employee_id": me["id"]} for u_ in (uid["g5.ta"], None))
    check("the team page asks nothing per person once it has the accounts and the manager's file",      # no connection to ask
          [R.can_enter_for(None, U("g5.self"), m, me, {uid["g5.ta"]}) for m in (has, none)] == [False, True])
    cc = get_db()
    new = [({"user_id": uid["g5.self"]}, "absence", 990000001), ({"user_id": uid["g5.ta"]}, "late", 990000002),
           ({"user_id": None}, "late", 990000003)]
    R.bell_new_exceptions(cc, new)
    R.bell_new_exceptions(cc, new)
    cc.commit()
    cc.close()
    check("a month's attendance notices are written together, one per person, never twice",
          [r_["target_user"] for r_ in q("SELECT target_user FROM notifications WHERE ext_key LIKE 'hrm:exc:99000000%' "
                                         "ORDER BY ext_key")] == ["g5.self", "g5.ta"])

    # ---- the other pages of the lane open -----------------------------------------------------------------
    for u_ in ("/hr/time/overtime?status=all&period=2026-09", "/hr/time/periods?period=2026-09", "/hr/time/options", "/hr/time/console?q=%25&dept=x", "/hr/me/attendance"):
        c_ = (hr if "/hr/me/" not in u_ else self_).get(u_).status_code
        check("page opens: " + u_, c_ == 200, c_)

    # ---- 15: a suspension takes the penalty only, not the absence as well -----------------------------------
    x("INSERT INTO hrm_er_cases (ref, employee_id, case_type, title, status, outcome_code, sanction_days, suspend_dates, "
      "created_at) VALUES ('ER-G5-1', ?, 'disciplinary', 'Demo suspension', 'closed', 'suspension', '2', '2026-09-07,2026-09-08', "
      "'2026-09-01')", emp["G5-C"])
    c = q("SELECT * FROM hrm_er_cases WHERE ref='ER-G5-1'")[0]
    x("DELETE FROM hrm_punches WHERE employee_id=?", emp["G5-C"])
    build("2026-09-07", "2026-09-09", "G5-C")
    check("before the case is final the days are absences", excs("G5-C", "2026-09-07") == {"absence": "open"})
    cc = get_db()
    days, err = ER._suspension_days(cc, emp["G5-B"], "2026-09-10", 2)
    check("the dates are the working days from the first one", (days, err) == ("2026-09-10,2026-09-12", None), (days, err))
    check("a start in the past, no start or half a day is refused",
          ER._suspension_days(cc, emp["G5-B"], "2026-09-01", 2)[1] == "hrm.er.err.suspend_from"
          and ER._suspension_days(cc, emp["G5-B"], "", 2)[1] == "hrm.er.err.suspend_from"
          and ER._suspension_days(cc, emp["G5-B"], "2026-09-10", 1.5)[1] == "hrm.er.err.suspend_whole")
    check("served: nothing was deducted before, so the whole penalty stands", ER._serve_suspension(cc, c, "test") == 0)
    cc.commit()
    cc.close()
    check("the suspended days are days off, with no absence left to deduct or explain",
          day_of("G5-C", "2026-09-07")["status"] in ("off", "rest", "weekend") and excs("G5-C", "2026-09-07") == {}
          and excs("G5-C", "2026-09-08") == {} and excs("G5-C", "2026-09-09") == {"absence": "open"}, day_of("G5-C", "2026-09-07"))
    build("2026-09-07", "2026-09-08", "G5-B")
    x("UPDATE hrm_er_cases SET employee_id=?, suspend_dates='2026-09-07,2026-09-09' WHERE id=?", emp["G5-B"], c["id"])
    build("2026-09-07", "2026-09-09", "G5-B")
    E.is_closed, real = (lambda conn, p: True), E.is_closed
    try:
        cc = get_db()
        n = ER._serve_suspension(cc, q("SELECT * FROM hrm_er_cases WHERE id=?", c["id"])[0], "test")
        cc.rollback()
        cc.close()
    finally:
        E.is_closed = real
    check("days a closed month already took as absence are not charged a second time", n == 2, n)
    code, html = page(hr, f"/hr/er/cases/{c['id']}")
    check("the case page opens", code == 200, code)

    # ---- the last round: 13 one button takes a collective leave back ---------------------------------------------
    B = {"leave_type": "annual", "from_date": "2026-09-14"}
    code, html = page(hr, "/hr/time/leave-admin?tab=collective")
    bid = min(g_["id"] for g_ in q("SELECT id FROM hrm_time_requests WHERE from_date=? AND status='approved'", B["from_date"]))
    check("the tab lists the booking with its button", code == 200 and "collective/withdraw" in html and f'name="id" value="{bid}"' in html, code)
    W = "/hr/time/leave-admin/collective/withdraw"
    flash_of(hr)
    check("a T&A officer cannot take it back for everybody", post(ta, W, {"id": bid, "reason": "x"}).status_code == 403)
    post(hr, W, {"id": bid})
    check("... and a reason is required", flash_of(hr) == ["hrm.leave.err.reason_required"])
    x("UPDATE users SET scope_department='Demo Other G5' WHERE username='g5.hrm'")
    post(hr, W, {"id": bid, "reason": "not mine"})
    check("a manager of another department cannot reach it", flash_of(hr) == ["hrm.leave.err.not_found"]
          and "collective/withdraw" not in page(hr, "/hr/time/leave-admin?tab=collective")[1])
    x("UPDATE users SET scope_department=NULL WHERE username='g5.hrm'")
    x("UPDATE prob_employees SET user_id=? WHERE id=?", uid["g5.hrm"], emp["G5-B"])
    r = post(hr, W, {"id": bid, "reason": "The shutdown moved (demo)"})
    post(hr, W, {"id": bid, "reason": "pressed twice"})
    st = {r_["employee_id"]: r_["status"] for r_ in q("SELECT employee_id, status FROM hrm_time_requests WHERE from_date=?", B["from_date"])}

    def left(i):
        c_ = get_db()
        try:
            return str(L.year_balance(c_, emp[i], "annual", 2026)).split(".")[0]
        finally:
            c_.close()
    check("everybody gets the days back once, except the manager's own leave",
          "back=1" in r.headers["Location"] and "kept=1" in r.headers["Location"]
          and st == {emp["G5-A"]: "cancelled", emp["G5-S"]: "cancelled", emp["G5-B"]: "approved"}
          and [left(i) for i in ("G5-A", "G5-B", "G5-S")] == ["5", "3", "5"], (st, r.headers["Location"], [left(i) for i in ("G5-A", "G5-B", "G5-S")]))
    check("... the leave days are gone from the People copy and the balance shows it",
          q("SELECT status FROM ppl_leave WHERE employee_id=? AND from_date='2026-09-14'", emp["G5-A"])[0]["status"] == "cancelled"
          and q("SELECT taken FROM ppl_leave_balance WHERE employee_id=? AND leave_type='annual' AND year=2026", emp["G5-A"])[0]["taken"] == 0)
    x("UPDATE prob_employees SET user_id=NULL WHERE id=?", emp["G5-B"])
    # a booking of a closed month stays; one for days already past is judged by the clock again
    past = dict(leave_type="annual", from_date="2026-09-06", to_date="2026-09-06", dept="Demo Knit G5", reason="Past demo")
    x("DELETE FROM hrm_punches WHERE employee_id=? AND ts LIKE '2026-09-06%'", emp["G5-A"])
    post(hr, "/hr/time/leave-admin/collective", past)
    bid = q("SELECT MIN(id) AS i FROM hrm_time_requests WHERE from_date='2026-09-06' AND status='approved'")[0]["i"]
    check("booked over a past day: no absence there", bid and excs("G5-A", "2026-09-06") == {})
    x("INSERT INTO hrm_att_periods (period, status) VALUES ('2026-09', 'closed')")
    flash_of(hr)
    post(hr, W, {"id": bid, "reason": "late"})
    check("a closed month is left as it is", flash_of(hr) == ["hrm.leave.err.period_closed"]
          and q("SELECT status FROM hrm_time_requests WHERE id=?", bid)[0]["status"] == "approved")
    x("DELETE FROM hrm_att_periods WHERE period='2026-09'")
    post(hr, W, {"id": bid, "reason": "Nobody was off (demo)"})
    check("withdrawn over a past day: whoever did not come is absent again", excs("G5-A", "2026-09-06") == {"absence": "open"}, excs("G5-A", "2026-09-06"))

    # ---- 12: somebody on a booked trip is at work, not on the shutdown --------------------------------------------
    x("INSERT INTO hrm_trv_requests (employee_id, purpose, destination, depart_date, return_date, status) VALUES (?, 'Demo', 'Demo', '2026-09-20', '2026-09-22', 'booked')", emp["G5-A"])
    x("INSERT INTO hrm_trv_requests (employee_id, purpose, destination, depart_date, return_date, status) VALUES (?, 'Demo', 'Demo', '2026-09-20', '2026-09-22', 'cancelled')", emp["G5-S"])
    T_ = {"leave_type": "annual", "from_date": "2026-09-22", "to_date": "2026-09-22", "dept": "Demo Knit G5"}
    cc = get_db()
    plan, _ = R.collective_plan(cc, U("g5.hrm"), T_)
    cc.close()
    check("a booked trip leaves the person out, a cancelled one does not",
          {s["e"]["id"]: s["why"] for s in plan["skip"]}.get(emp["G5-A"]) == "trip" and emp["G5-S"] in {e_["id"] for e_ in plan["people"]})
    html = page(hr, "/hr/time/leave-admin?tab=collective&leave_type=annual&from_date=2026-09-22&to_date=2026-09-22")[1]
    check("... and the preview says why", "hrm.leave.col.why_trip" in html)

    # ---- 16: a roster for nobody, and two sections with one name --------------------------------------------------
    x("INSERT INTO hrm_departments (name_en, name_ar, active) VALUES ('Demo Pack G5', 'تعبئة', 1)")
    dep2 = q("SELECT id FROM hrm_departments WHERE name_en='Demo Pack G5'")[0]["id"]
    x("INSERT INTO hrm_sections (name_en, department_id, active) VALUES ('Demo Row A G5', ?, 1)", dep2)
    sec2 = q("SELECT id FROM hrm_sections WHERE department_id=?", dep2)[0]["id"]
    html = page(ta, "/hr/time/roster")[1]
    check("a section is shown with its department", "Demo Knit G5 · Demo Row A G5" in html and "Demo Pack G5 · Demo Row A G5" in html
          and "تعبئة · Demo Row A G5" in html)
    RA = {"mode": "shift", "shift_id": sh, "from_date": "2026-09-28", "to_date": "2026-09-28", "dept": "Demo Knit G5"}
    flash_of(ta)
    post(ta, "/hr/time/roster/assign", dict(RA, sec=sec2))
    check("nobody in that department and section: an error, not 'saved'", flash_of(ta) == ["hrm.leave.err.roster_nobody"])
    post(ta, "/hr/time/roster/assign", dict(RA, sec=sec_a))
    check("somebody there: saved", flash_of(ta) == ["hrm.time.msg.roster_saved"])
    post(ta, "/hr/time/roster/assign", dict(RA, sec=sec_a))
    check("the same days again, kept as they are: said", flash_of(ta) == ["hrm.leave.err.roster_planned"])

    # ---- 7: a limited officer cannot take a number away from another department ------------------------------------
    MAP = "/hr/time/devices/map"
    x("INSERT INTO hrm_punches (device_id, device_user, employee_id, ts, source, created_at) VALUES (?, '96001', ?, '2026-09-07 05:00:00', 'file', 'x')", d1, emp["G5-B"])
    flash_of(other)
    x("UPDATE prob_employees SET dept_id=NULL WHERE id=?", emp["G5-Z"])
    for no in ("95002", "96001"):                        # the number on a file; the number of stored punches
        post(other, MAP, {"device_id": d1, "device_user": no, "employee_code": "G5-Z"})
        check(f"number {no} stays with its holder in the other department", flash_of(other) == ["hrm.leave.err.map_other_dept"]
              and not q("SELECT 1 AS x FROM hrm_device_users WHERE device_id=? AND device_user=?", d1, no))
    check("... with its punches", q("SELECT employee_id FROM hrm_punches WHERE device_user='96001'")[0]["employee_id"] == emp["G5-B"])
    post(other, MAP, {"device_id": d1, "device_user": "96009", "employee_code": "G5-Z"})
    check("a number nobody has is still theirs to give", flash_of(other) == ["hrm.time.msg.mapped"])
    post(ta, MAP, {"device_id": d1, "device_user": "96001", "employee_code": "G5-S"})
    check("an officer for the whole company still moves it, and the audit keeps both", flash_of(ta) == ["hrm.time.msg.mapped"]
          and q("SELECT detail FROM audit_logs WHERE action='hrm_time_device_map' ORDER BY id DESC LIMIT 1")[0]["detail"].endswith(
              f"employee {emp['G5-B']} -> {emp['G5-S']}"))

    # ---- 15: the file of the last days arrives after the exit -----------------------------------------------------
    def leaver(code, no, lwd, seen=True, keep=False):
        person(code, no if keep else None, section=sec_a)
        x("UPDATE prob_employees SET active=0, employment_status='exited' WHERE id=?", emp[code])
        cc_ = get_db()
        k.add_event(cc_, emp[code], "exited", lwd, by="test")
        cc_.commit()
        cc_.close()
        if seen:
            x("INSERT INTO hrm_punches (device_id, device_user, employee_id, ts, source, created_at) VALUES (?,?,?,'2026-09-01 05:00:00','file','x')",
              d1, no, emp[code])

    def whose(no, ts):
        return q("SELECT employee_id AS e FROM hrm_punches WHERE device_id=? AND device_user=? AND ts=?", d1, no, ts)[0]["e"]

    def send(*rs):
        cc_ = get_db()
        o = DV.ingest(cc_, {"id": d1}, rs, "file", "test")
        cc_.commit()
        cc_.close()
        return o
    leaver("G5-L1", "97001", "2026-09-05")                                   # the exit took the number off the file
    leaver("G5-L2", "97002", "2026-09-05", seen=False, keep=True)            # the number is still on the file
    leaver("G5-L3", "97003", "2026-06-01")                                   # left too long ago
    leaver("G5-L4", "95001", "2026-09-05", seen=False, keep=True)            # somebody at work has the number now
    o = send(*[(no, f"2026-09-{d_} 08:00:00") for no in ("97001", "97002", "97003", "95001") for d_ in ("05", "09")])
    check("a leaver's last working day finds its owner by the number they had",
          (whose("97001", "2026-09-05 05:00:00"), whose("97002", "2026-09-05 05:00:00")) == (emp["G5-L1"], emp["G5-L2"]))
    check("... a punch after the last day does not", whose("97001", "2026-09-09 05:00:00") is None and whose("97002", "2026-09-09 05:00:00") is None)
    check("... nor after two months, nor when somebody at work has the number",
          whose("97003", "2026-09-05 05:00:00") is None and whose("95001", "2026-09-05 05:00:00") == emp["G5-A"])
    check("... and what found nobody is counted", o["unmapped"] == 4, o)
    cc = get_db()
    R._withdraw(cc, [], "test")
    E.build_range(cc, "2026-09-05", "2026-09-05", {emp["G5-L1"]}, "test")
    cc.commit()
    cc.close()
    check("the last day is built from it", (day_of("G5-L1", "2026-09-05") or {}).get("check_in") == "08:00", day_of("G5-L1", "2026-09-05"))
    x("UPDATE hrm_punches SET employee_id=NULL WHERE device_user='97001' AND ts>='2026-09-05'")
    cc = get_db()
    R.link_waiting_punches(cc, "test")
    cc.commit()
    cc.close()
    check("punches that were already waiting are linked the same way", whose("97001", "2026-09-05 05:00:00") == emp["G5-L1"]
          and whose("97001", "2026-09-09 05:00:00") is None)

    # ---- 19 / 23 --------------------------------------------------------------------------------------------------
    html = open("app/templates/hrm/time/absent.html", encoding="utf-8").read()
    check("the action column of the absence list has a translated name", 'data-lv-label="Action"' not in html)
    check("the fortnight on the attendance page is read once", (lambda real_: (setattr(E, "day_plan", None), self_.get(
        "/hr/me/attendance").status_code, setattr(E, "day_plan", real_))[1])(E.day_plan) == 200)

    # ---- the words ------------------------------------------------------------------------------------------------
    for lang in ("en", "ar", "tr"):
        d = json.load(open(f"app/static/i18n/{lang}.json", encoding="utf-8"))
        used = set()
        for t in ("console", "roster", "devices", "leave_admin", "absent", "options", "overtime", "periods", "_m"):
            used |= set(re.findall(r'data-i18n(?:-ph)?="(hrm\.[a-z0-9_.]+)"', open(
                f"app/templates/hrm/time/{t}.html", encoding="utf-8").read()))
        miss = [i for i in used if i not in d and not i.endswith((".", "_"))]
        miss += [i for i in ("hrm.er.err.suspend_from", "hrm.er.err.suspend_whole", "hrm.er.err.suspend_paid", "hrm.leave.col.why_own", "hrm.leave.col.why_trip",
                             "hrm.leave.err.map_other_dept", "hrm.leave.err.roster_nobody", "hrm.leave.err.roster_planned", "hrm.leave.msg.collective_off",
                             "hrm.leave.col.why_overlap", "hrm.time.msg.waived_many", "hrm.time.msg.waived_some",
                             "hrm.time.msg.imported_check", "hrm.time.msg.linked", "hrm.time.msg.linked_none") if i not in d]
        check(f"every word of these pages exists in {lang}", not miss, miss)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
