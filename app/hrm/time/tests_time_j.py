"""HR lane J — time & leave options, early OT / undertime, weekly cap, web punch, payroll inputs,
leave rules by employment type / first year / age 50 / pro rata / casual-from-annual.

Runs as a section of `python -m app.hrm.core.tests_lane_j` (shared synthetic Env); every value
below is a made-up test number, not a statutory one.
"""
from datetime import date, datetime
from decimal import Decimal


def section(E, check):
    from app.hrm.time import engine as EN, ledger as L, options as OPT
    c, emp = E.c, E.emp

    # ---- options: BLOCKED by default, nothing applies ----
    o = OPT.load(c)
    check("J5 time options ship BLOCKED and empty", o["time.opt_status"] == "blocked"
          and all(o[x] == "" for x in OPT.OPT_KEYS), o)
    check("J5 nothing is active while BLOCKED", OPT.active(c) == {})
    check("J5 a plain user cannot open the options", E.client("tj.plain").get("/hr/time/options").status_code == 403)
    check("J5 HR opens the options page", E.client("tj.hrm").get("/hr/time/options").status_code == 200)
    r = E.client("tj.pers").post("/hr/time/options", data={"_csrf": "tok", "time.opt.early_ot": "yes"})
    check("J5 view-only HR cannot save options", r.status_code == 403, r.status_code)
    r = E.client("tj.ta").post("/hr/time/options", data={"_csrf": "tok", "time.opt.undertime_minutes": "abc"})
    check("J5 a non-number is refused", OPT.load(c)["time.opt.undertime_minutes"] == "", r.status_code)
    r = E.client("tj.ta").post("/hr/time/options", data={"time.opt.early_ot": "yes"})
    check("J5 options POST without CSRF is refused", r.status_code in (400, 403) and OPT.load(c)["time.opt.early_ot"] == "")
    form = {"_csrf": "tok", "time.opt.early_ot": "yes", "time.opt.undertime_minutes": "5",
            "time.opt.ot_weekly_cap_minutes": "600", "time.opt.web_punch": "yes",
            "time.opt.web_punch_roles": "normal_user", "time.opt.web_punch_ips": "",
            "time.opt.leave_first_year_months": "6", "time.opt.leave_first_year_days": "",
            "time.opt.leave_age50_days": "30", "time.opt.leave_prorate": "yes", "time.opt.casual_from_annual": "yes"}
    E.client("tj.ta").post("/hr/time/options", data=form)
    check("J5 TA saves the options (still BLOCKED)", OPT.load(c)["time.opt.early_ot"] == "yes"
          and OPT.load(c)["time.opt_status"] == "blocked")
    r = E.client("tj.ta").post("/hr/time/options", data={"_csrf": "tok", "confirm": "1"})
    check("J5 the maker cannot confirm (needs hrm_time_approve)", r.status_code == 403
          and OPT.load(c)["time.opt_status"] == "blocked", r.status_code)
    st = EN.settings(c)
    sh = {"id": 1, "start_time": "08:00", "end_time": "16:00", "break_minutes": 0, "grace_late": 5,
          "grace_early": 5, "is_night": 0}
    d = date(2026, 10, 5)
    now = datetime(2026, 10, 6, 9, 0)
    early = [datetime(2026, 10, 5, 7, 0), datetime(2026, 10, 5, 16, 0)]
    check("J5 early arrival is not OT while BLOCKED",
          EN.evaluate(d, "planned", sh, early, st, now=now)["ot"] == {}, EN.evaluate(d, "planned", sh, early, st, now=now))
    E.client("tj.hrm").post("/hr/time/options", data={"_csrf": "tok", "confirm": "1"})
    check("J5 the HR manager confirms", OPT.load(c)["time.opt_status"] == "confirmed")

    # ---- early-arrival OT + undertime ----
    st = EN.settings(c)
    st["time.ot_min_minutes"] = "0"
    res = EN.evaluate(d, "planned", sh, early, st, now=now)
    check("J5 confirmed: 60 min before the shift = ordinary OT", res["ot"].get("ordinary") == 60, res)
    short = [datetime(2026, 10, 5, 8, 4), datetime(2026, 10, 5, 15, 56)]
    res = EN.evaluate(d, "planned", sh, short, st, now=now)
    check("J5 short day inside the graces -> undertime 8 min", res["exceptions"].get("undertime") == 8
          and "late" not in res["exceptions"], res)
    res = EN.evaluate(d, "planned", sh, [datetime(2026, 10, 5, 8, 0), datetime(2026, 10, 5, 15, 0)], st, now=now)
    check("J5 an early leave is not double-counted as undertime", "undertime" not in res["exceptions"]
          and res["exceptions"].get("early_leave") == 60, res)

    # ---- weekly OT ceiling ----
    hr = EN.ot_headroom(c, emp["TJ-1"], d)
    check("J5 weekly OT window appears once confirmed", hr["windows"].get("weekly", {}).get("cap") == 600, hr["windows"])
    E.setting("time.opt_status", "blocked")
    check("J5 no weekly window while BLOCKED", "weekly" not in EN.ot_headroom(c, emp["TJ-1"], d)["windows"])
    E.setting("time.opt_status", "confirmed")

    # ---- leave entitlement adjustments ----
    o = OPT.active(c)
    rules = [{"id": 1, "status": "confirmed", "effective_from": "2020-01-01", "effective_to": None,
              "min_service_months": 0, "max_service_months": None, "days": "21", "employment_type": None},
             {"id": 2, "status": "confirmed", "effective_from": "2020-01-01", "effective_to": None,
              "min_service_months": 0, "max_service_months": None, "days": "15", "employment_type": "probationary"}]
    base = {"hire_date": "2018-03-01", "birth_date": "1991-05-05", "contract_type": "indefinite"}
    check("J5 general band for an indefinite contract", L.entitlement(rules, base, 2026)[0] == Decimal("21"))
    check("J5 a type-specific band wins for its contract type",
          L.entitlement(rules, dict(base, contract_type="probationary"), 2026)[1]["id"] == 2)
    check("J5 a fixed-term contract never gets the probationary band",
          L.entitlement(rules, dict(base, contract_type="fixed_term"), 2026)[1]["id"] == 1)
    new = dict(base, hire_date="2026-07-02")
    check("J5 first year: nothing before 6 months of service",
          L.entitlement(rules, new, 2026, o, as_of=date(2026, 10, 1))[0] == 0)
    may = dict(base, hire_date="2026-05-02")      # 7 months by 31 Dec; 244 days left in the year
    from app.hrm import contracts as k
    want = k.days(Decimal("21") * Decimal(244) / Decimal(365))
    got = L.entitlement(rules, may, 2026, o, as_of=date(2026, 12, 31))[0]
    check("J5 first year after 6 months: pro rata from the hire date", got == want, (got, want))
    check("J5 age 50 band (30 > 21)", L.entitlement(rules, dict(base, birth_date="1975-01-01"), 2026, o)[0]
          == Decimal("30"))
    check("J5 without options the band is unchanged", L.entitlement(rules, new, 2026, None)[0] == Decimal("21"))
    late = dict(base, hire_date="2026-10-01")    # the first service year spans 2026 and 2027
    check("J5 first service year spans the next leave year: 1 Jan 2027 (3 months) -> 0",
          L.entitlement(rules, late, 2027, o, as_of=date(2027, 1, 1))[0] == 0)
    check("J5 ... topped up to the band once the 6 months are served",
          L.entitlement(rules, late, 2027, o, as_of=date(2027, 4, 1))[0] == Decimal("21"))

    # ---- casual from annual ----
    check("J5 casual draws on annual when confirmed", OPT.casual_source(c, "casual") == "annual")
    check("J5 other types keep their own balance", OPT.casual_source(c, "sick") == "sick")
    L.reserve(c, emp["TJ-2"], "annual", Decimal("1"), "2026-11-02", "treq:990001", "test")
    check("J5 revoke/shorten release the balance that was really held",
          L.held_type(c, 990001, "casual") == "annual" and L.held_type(c, 990002, "casual") == "casual")
    c.rollback()
    # the casual band stays the cap while casual is drawn from annual
    from app.hrm.time import requests as RQ
    nxt = EN.today() + __import__("datetime").timedelta(days=40)
    nxt = nxt.replace(day=min(nxt.day, 27)) if nxt.month == 12 else nxt      # five days inside one year
    yr = nxt.year
    c.execute("UPDATE hrm_leave_types SET status='confirmed', active=1, balance_tracked=1, max_days_per_request=NULL "
              "WHERE code IN ('casual','annual')")
    L.entry(c, emp["TJ-4"], "annual", "accrual", Decimal("21"), f"{yr}-01-01", f"accrual:{yr}", "test")
    L.entry(c, emp["TJ-4"], "casual", "accrual", Decimal("6"), f"{yr}-01-01", f"accrual:{yr}", "test")
    rid = c.execute("INSERT INTO hrm_time_requests (ref, employee_id, kind, leave_type, from_date, to_date, days, status, "
                    "created_at, updated_at) VALUES ('TR-J', ?, 'leave', 'casual', ?, ?, '5', 'approved', 'x', 'x')",
                    (emp["TJ-4"], f"{yr}-01-05", f"{yr}-01-09")).lastrowid
    L.reserve(c, emp["TJ-4"], "annual", Decimal("5"), f"{yr}-01-05", f"treq:{rid}", "test")
    c.commit()
    check("J5 casual days held on annual are counted against the casual band",
          RQ.drawn_from(c, emp["TJ-4"], "casual", "annual", yr) == Decimal("5"))
    f = {"kind": "leave", "leave_type": "casual", "from_date": nxt.isoformat(), "to_date": nxt.isoformat(), "reason": "x"}
    v, err = RQ.validate(c, {"id": emp["TJ-4"]}, dict(f, to_date=(nxt + __import__("datetime").timedelta(days=4)).isoformat()))
    check("J5 a casual request past the casual band is refused even with annual left", err == "insufficient_balance", (v, err))
    c.rollback()

    # ---- web punch ----
    r = E.client("tj.e1").get("/hr/me/attendance")
    check("J5 web punch button shown to an allowed role", r.status_code == 200 and "hrt-punch" in r.get_data(as_text=True))
    n0 = E.one("SELECT COUNT(*) AS n FROM hrm_punches WHERE employee_id=? AND source='web'", (emp["TJ-1"],))["n"]
    r = E.client("tj.e1").post("/hr/me/punch", data={"_csrf": "tok", "lat": "30.1", "lng": "31.2"})
    p = E.one("SELECT * FROM hrm_punches WHERE employee_id=? AND source='web' ORDER BY id DESC LIMIT 1", (emp["TJ-1"],))
    check("J5 a web punch is recorded with IP + location", r.status_code == 302 and p
          and p["ref"].startswith("ip=") and "geo=30.10000,31.20000" in p["ref"], (r.status_code, p))
    E.client("tj.e1").post("/hr/me/punch", data={"_csrf": "tok"})
    n1 = E.one("SELECT COUNT(*) AS n FROM hrm_punches WHERE employee_id=? AND source='web'", (emp["TJ-1"],))["n"]
    check("J5 a second punch inside 60 s is refused", n1 == n0 + 1, (n0, n1))
    check("J5 the web punch is audited",
          E.one("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_time_web_punch'")["n"] >= 1)
    r = E.client("tj.pers").post("/hr/me/punch", data={"_csrf": "tok"})
    check("J5 a user with no employee record cannot punch", r.status_code in (403, 404), r.status_code)
    r = E.client("tj.e2").post("/hr/me/punch", data={"lat": "1"})
    check("J5 web punch without CSRF is refused", r.status_code in (400, 403), r.status_code)
    E.setting("time.opt.web_punch_ips", "10.99.")
    r = E.client("tj.e2").post("/hr/me/punch", data={"_csrf": "tok"})
    check("J5 IP allow-list: another network is refused", r.status_code == 403, r.status_code)
    E.setting("time.opt.web_punch_ips", "")
    E.setting("time.opt.web_punch_roles", "hr_manager")
    r = E.client("tj.e2").post("/hr/me/punch", data={"_csrf": "tok"})
    check("J5 a role not on the list is refused", r.status_code == 403, r.status_code)
    E.setting("time.opt.web_punch", "")
    check("J5 web punch off -> no button", "hrt-punch" not in E.client("tj.e1").get("/hr/me/attendance")
          .get_data(as_text=True))

    # ---- payroll-inputs export of a CLOSED period ----
    c.execute("INSERT INTO hrm_att_periods (period, status, closed_by, closed_at) VALUES ('2026-09','closed','t','2026-10-01')")
    c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, unpaid_leave_days, "
              "penalties_days, late_minutes, ot_minutes_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
              (emp["TJ-1"], "2026-09", "22", "0", "0", "0", 0, '{"ordinary": 90, "night": 30}', "2026-10-01"))
    c.execute("INSERT INTO ppl_leave (employee_id, leave_type, from_date, to_date, days, status, created_at) "
              "VALUES (?, 'sick', '2026-09-29', '2026-10-02', 4, 'approved', '2026-09-28')", (emp["TJ-1"],))
    c.commit()
    r = E.client("tj.pers").get("/hr/time/periods/2026-09/payroll-inputs.csv")
    check("J5 payroll inputs need hrm_data_export", r.status_code == 403, r.status_code)
    r = E.client("tj.pm").get("/hr/time/periods/2026-10/payroll-inputs.csv")
    check("J5 an open period has no payroll input file", r.status_code == 404, r.status_code)
    r = E.client("tj.pm").get("/hr/time/periods/2026-09/payroll-inputs.csv")
    body = r.get_data(as_text=True)
    check("J5 closed period -> OT hours per bucket + sick days clipped to the month",
          r.status_code == 200 and "TJ-1,1.50,0.50,0.00,2" in body, body[:300])
    from app.hrm.payroll import inputs as PIN
    check("J5 the reference file is not the payroll upload format (no double OT)",
          "att_ot_day_hours" in body.splitlines()[0] and not any(x in PIN.INPUT_CODES for x in body.splitlines()[0].split(",")))
    check("J5 the payroll-inputs export is audited", E.one("SELECT COUNT(*) AS n FROM audit_logs WHERE "
                                                          "action='hrm_data_export' AND detail LIKE 'payroll inputs 2026-09%'")["n"] == 1)
    # ---- two people on the options: the saver cannot confirm ----
    E.client("tj.hrm").post("/hr/time/options", data={"_csrf": "tok", "time.opt.undertime_minutes": "7"})
    E.client("tj.hrm").post("/hr/time/options", data={"_csrf": "tok", "confirm": "1"})
    check("J5 whoever saved the options cannot confirm them", OPT.load(c)["time.opt_status"] == "blocked")
    # ---- undertime: minutes an approved permission excuses are not undertime ----
    st = dict(EN.settings(c), **{"time.opt_status": "confirmed", "time.opt.undertime_minutes": "60"})
    perm = [(datetime(2026, 10, 5, 8, 0), datetime(2026, 10, 5, 10, 0))]
    res = EN.evaluate(d, "planned", sh, [datetime(2026, 10, 5, 10, 0), datetime(2026, 10, 5, 16, 0)], st, perms=perm, now=now)
    check("J5 a 2-hour approved permission is neither late nor undertime", "undertime" not in res["exceptions"]
          and "late" not in res["exceptions"], res)
    # ---- web punch IP: behind the platform proxy the proxy's own entry counts, not the client-typed one ----
    import os
    from types import SimpleNamespace as NS
    req = NS(access_route=["6.6.6.6", "41.33.1.2"], remote_addr="10.0.0.5", headers={"X-Forwarded-For": "6.6.6.6, 41.33.1.2"})
    os.environ["TC_PROXY_HOPS"] = "1"
    check("J5 client IP = the entry the trusted proxy appended", OPT.client_ip(req) == "41.33.1.2")
    os.environ["TC_PROXY_HOPS"] = "0"
    check("J5 no proxy configured -> remote_addr (a forged header is ignored)", OPT.client_ip(req) == "10.0.0.5")
    os.environ.pop("TC_PROXY_HOPS", None)
    # leave the options BLOCKED for the sections that follow
    E.setting("time.opt_status", "blocked")
