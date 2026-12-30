"""HR lane I — reports, workforce analytics and executive summary self-test.

    python -m app.hrm.analytics.tests_analytics

Throw-away SQLite DB, synthetic demo people only (no real names, salaries or IDs). Covers the
calculations (headcount, joiners/leavers, turnover, absence rate, overtime hours and payroll
cost, leave balances, payroll summary, probation outcomes), the payroll-amount gate, department
scope (users.scope_department and the ?dept filter), the anonymity rule (groups under
an.min_cell hidden, ER case counts never with names), the Excel export (hrm_data_export only,
audited, translated headers), the hub registrations, the executive page gate, search, and a
render of every page in all three languages.
"""
import io
import os
import sys
import tempfile
from datetime import date, timedelta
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
    for k in ("TC_SMTP_HOST", "SMTP_HOST", "MAIL_SERVER"):
        os.environ.pop(k, None)
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_an_"), "a.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from app.db import get_db
        from app.hrm.analytics import services as A

        t = A.today()
        y0 = date(t.year, 1, 1)
        # fixed points inside this year so the numbers do not depend on the day the test runs
        d_in = lambda n: (y0 + timedelta(days=n)).isoformat()          # noqa: E731
        f_ytd = {"from": y0.isoformat(), "to": t.isoformat()}
        c = get_db()
        c.execute("UPDATE prob_employees SET is_deleted=1")        # the app's own demo seed is not part of this test
        c.execute("DELETE FROM hrm_departments")
        dep = {}
        for code, name in (("DSW", "Demo Sewing"), ("DCT", "Demo Cutting")):
            dep[code] = c.execute("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) "
                                  "VALUES (?,?,?,?,1)", (code, name, name + " ع", name + " t")).lastrowid
        emp = {}

        def E(code, d, gender, hire, exit_=None, birth="1990-06-01", mgr=None):
            emp[code] = c.execute(
                "INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, gender, birth_date, "
                "hire_date, exit_date, employment_status, active, is_deleted, manager_employee_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,0,?)",
                (code, "Demo " + code, "Demo Sewing" if d == "DSW" else "Demo Cutting", dep[d], gender, birth, hire,
                 exit_, "exited" if exit_ else "active", 0 if exit_ else 1, emp.get(mgr))).lastrowid
        # Sewing: manager + 5 staff; 2 joined this year, 1 left this year. Cutting: 3 staff, 1 left.
        E("SW-M", "DSW", "m", "2015-01-01", birth="1975-01-01")
        for i, (gnd, hire) in enumerate((("f", "2018-03-01"), ("f", "2019-03-01"), ("m", "2020-03-01"),
                                         ("f", d_in(10)), ("f", d_in(20)))):
            E(f"SW-{i}", "DSW", gnd, hire, mgr="SW-M")
        E("SW-X", "DSW", "m", "2017-01-01", exit_=d_in(5), mgr="SW-M")
        E("CT-0", "DCT", "m", "2016-01-01")
        E("CT-1", "DCT", "m", "2016-01-01")
        E("CT-X", "DCT", "f", "2016-01-01", exit_=d_in(6))
        c.execute("INSERT INTO hrm_exits (employee_id, kind, status, created_at) VALUES (?,?,?,?)",
                  (emp["SW-X"], "resignation", "completed", "2026-01-01")) if _has(c, "hrm_exits") else None
        uid = {}
        for un, role, scope in (("an.hrm", "hr_manager", None), ("an.od", "hr_od", None),
                                ("an.scoped", "hr_manager", "Demo Cutting"), ("an.fm", "factory_manager", None),
                                ("an.emp", "normal_user", None)):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, "
                      "created_at) VALUES (?, 'x', ?, ?, 1, ?, '2026-01-01')", (un, un, role, scope))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
        c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid["an.emp"], emp["SW-0"]))
        c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid["an.emp"],))
        # attendance totals (closed months) for absence: Sewing 38 worked / 2 absent
        p = y0.isoformat()[:7]
        for code, w, a in (("SW-0", "18", "2"), ("SW-1", "20", "0")):
            c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, "
                      "unpaid_leave_days) VALUES (?,?,?,?, '0')", (emp[code], p, w, a))
        # approved overtime: 90 + 30 min Sewing; a pending row must not count
        for code, day, mins, st in (("SW-0", d_in(2), 90, "approved"), ("SW-1", d_in(2), 30, "approved"),
                                    ("SW-2", d_in(2), 600, "pending")):
            c.execute("INSERT INTO hrm_overtime (employee_id, work_date, category, minutes, status) "
                      "VALUES (?,?,'ordinary',?,?)", (emp[code], day, mins, st))
        # payroll: one approved run for this month's first period with an OT line
        rid = c.execute("INSERT INTO hrm_pay_runs (period, version, status) VALUES (?, 1, 'approved')", (p,)).lastrowid
        draft = c.execute("INSERT INTO hrm_pay_runs (period, version, status) VALUES (?, 2, 'cancelled')", (p,)).lastrowid
        for code, gross, ded, net in (("SW-0", "5000.00", "700.50", "4299.50"), ("SW-1", "6000.00", "800.00", "5200.00")):
            c.execute("INSERT INTO hrm_pay_run_emps (run_id, employee_id, gross, deductions, net) VALUES (?,?,?,?,?)",
                      (rid, emp[code], gross, ded, net))
            c.execute("INSERT INTO hrm_pay_run_emps (run_id, employee_id, gross, deductions, net) VALUES (?,?,?,?,?)",
                      (draft, emp[code], "1", "0", "1"))
        c.execute("INSERT INTO hrm_pay_lines (run_id, employee_id, code, amount) VALUES (?,?,'OVERTIME','123.45')",
                  (rid, emp["SW-0"]))
        # review fixes: a draft file (not activated) is no joiner; a revoked leave is given back, not accrued;
        # a probation case closed at 00:30 Cairo on 1 Jan is stored as 31 Dec 22:30 UTC
        E("SW-D", "DSW", "f", d_in(15))
        c.execute("UPDATE prob_employees SET employment_status='draft' WHERE id=?", (emp["SW-D"],))
        for kind, days, ref in (("accrual", "21", None), ("taken", "-5", "LV-9"), ("adjust", "5", "LV-9:reverse")):
            c.execute("INSERT INTO hrm_leave_ledger (employee_id, leave_type, entry_kind, days, entry_date, ref) "
                      "VALUES (?, 'ANNUAL', ?, ?, ?, ?)", (emp["SW-1"], kind, days, d_in(1), ref))
        c.execute("INSERT INTO prob_cases (employee_id, department, status, final_outcome, closed_at, is_deleted) "
                  "VALUES (?, 'Demo Cutting', 'approved', 'confirm', ?, 0)", (emp["CT-0"], f"{t.year - 1}-12-31 22:30:00"))
        # leave ledger: 21 accrued, 4.5 taken
        for kind, days in (("accrual", "21"), ("taken", "-4.5")):
            c.execute("INSERT INTO hrm_leave_ledger (employee_id, leave_type, entry_kind, days, entry_date) "
                      "VALUES (?, 'ANNUAL', ?, ?, ?)", (emp["SW-0"], kind, days, d_in(1)))
        # a lane E-J table that does not exist yet in this worktree: ER cases (2 grievances, 3 warnings)
        c.execute("CREATE TABLE IF NOT EXISTS hrm_cases (id INTEGER PRIMARY KEY AUTOINCREMENT, employee_id INTEGER, "
                  "category TEXT, status TEXT, created_at TEXT)")
        for code, cat in (("SW-0", "grievance"), ("SW-1", "grievance"), ("SW-2", "warning"), ("SW-3", "warning"),
                          ("CT-0", "warning")):
            c.execute("INSERT INTO hrm_cases (employee_id, category, status, created_at) VALUES (?,?,'open',?)",
                      (emp[code], cat, d_in(3)))
        # lane E learning: one course required for Sewing; SW-0 completed it, SW-1 only assigned
        crs = c.execute("INSERT INTO hrm_courses (code, title_en, mandatory, active) VALUES ('DEMO-FIRE', "
                        "'Demo fire safety', 1, 1)").lastrowid
        c.execute("INSERT INTO hrm_course_requirements (course_id, dept_id) VALUES (?,?)", (crs, dep["DSW"]))
        for code, st in (("SW-0", "completed"), ("SW-1", "assigned")):
            c.execute("INSERT INTO hrm_enrolments (course_id, employee_id, status) VALUES (?,?,?)", (crs, emp[code], st))
        c.commit()
        c.close()

        def U(n):
            conn = get_db()
            try:
                return dict(conn.execute("SELECT * FROM users WHERE id=?", (uid[n],)).fetchone())
            finally:
                conn.close()

        def kp(r, key):
            return next((v for k, _, v, _ in r["kpis"] if k == key), "missing")

        H = U("an.hrm")

        # ---- calculations ----
        r = A.run(H, "headcount", f_ytd)
        rows = {x["dept"]: x for x in r["rows"]}
        check("headcount today: Sewing 6, Cutting 2", rows["Demo Sewing"]["headcount"] == 6
              and rows["Demo Cutting"]["headcount"] == 2, rows)
        check("gender split", rows["Demo Sewing"]["female"] == 4 and rows["Demo Sewing"]["male"] == 2)
        check("joined / left YTD", kp(r, "hrm.an.k.joined") == 2 and kp(r, "hrm.an.k.left") == 2, r["kpis"])
        r = A.run(H, "joiners_leavers", f_ytd)
        check("joiners/leavers lists 4 movements", len(r["rows"]) == 4 and kp(r, "hrm.an.k.net") == 0, r["rows"])
        r = A.run(H, "turnover", f_ytd)
        sw = next(x for x in r["rows"] if x["dept"] == "Demo Sewing")
        # Sewing at Jan 1: M + 3 staff + SW-X = 5; today 6; average 5.5; 1 leaver -> 18.2 %
        check("turnover = leavers / average headcount", sw["start"] == 5 and sw["end"] == 6
              and sw["average"] == Decimal("5.5") and sw["rate"] == Decimal("18.2"), sw)
        r = A.run(H, "absence", f_ytd)
        check("absence rate = absent / (worked + absent)", kp(r, "hrm.an.k.absence") == Decimal("5.00"), r["kpis"])
        r = A.run(H, "overtime", f_ytd)
        check("approved overtime hours only (2.00 h)", kp(r, "hrm.an.k.ot_hours") == Decimal("2.00"), r["kpis"])
        check("overtime cost from the approved run only", kp(r, "hrm.an.k.ot_cost") == Decimal("123.45"), r["kpis"])
        check("money is Decimal", isinstance(kp(r, "hrm.an.k.ot_cost"), Decimal))
        r = A.run(H, "leave_balances", f_ytd)
        check("leave balance 21 - 4.5 = 16.5", r["rows"] and r["rows"][0]["balance"] == Decimal("16.5")
              and r["rows"][0]["taken"] == Decimal("4.5"), r["rows"])
        rv = next((x for x in r["rows"] if x["code"] == "SW-1"), None)
        check("a revoked leave nets out of taken (lane B rule), not into accrued",
              rv and rv["accrued"] == Decimal("21") and rv["taken"] == Decimal("0") and rv["balance"] == Decimal("21"), rv)
        # ---- leave in money (120): only for amount holders, only once the exit daily-rate rule is confirmed
        def leave():
            return A.run(H, "leave_balances", f_ytd)
        cols = lambda x: [k[0] for k in x["columns"]]                       # noqa: E731
        check("leave value: no column while the daily-rate rule is not confirmed, and the note says so",
              "value" not in cols(r) and r["note"][0] == "hrm.an.note.leave_unvalued", (cols(r), r["note"]))
        c = get_db()

        def st(**kw):
            for k_, v_ in kw.items():
                c.execute("INSERT OR IGNORE INTO hrm_settings (key, value) VALUES (?, '')", (k_,))
                c.execute("UPDATE hrm_settings SET value=? WHERE key=?", (v_, k_))
            c.commit()
        old = {x["key"]: x["value"] for x in c.execute("SELECT key, value FROM hrm_settings WHERE key LIKE 'p25_%'")}
        for comp, amt in (("basic", "3000"), ("housing", "600"), ("insurance_wage", "9999")):
            c.execute("INSERT INTO hrm_salaries (employee_id, component, amount, valid_from) VALUES (?,?,?,'2015-01-01')",
                      (emp["SW-0"], comp, amt))
        st(p25_rules_status="confirmed", p25_daily_divisor="30", p25_rate_base="basic")
        r = leave()
        v = {x["code"]: x["value"] for x in r["rows"]}
        check("leave value on the basic: 16.5 days x 3000/30 = 1650.00; no salary = not valued, and counted",
              v == {"SW-0": Decimal("1650.00"), "SW-1": None} and kp(r, "hrm.an.k.leave_value") == Decimal("1650.00")
              and kp(r, "hrm.an.k.no_salary") == 1, (v, r["kpis"]))
        st(p25_rate_base="gross")
        r = leave()
        check("... on the gross: 16.5 x 3600/30 = 1980.00, the insurance wage is never pay",
              kp(r, "hrm.an.k.leave_value") == Decimal("1980.00"), r["kpis"])
        check("... never for somebody without the amounts permission", "value" not in cols(
            A.run(U("an.od"), "leave_balances", f_ytd) or {"columns": []}))
        st(p25_daily_divisor="")
        check("... nor with the divisor missing", "value" not in cols(leave()))
        st(**{"p25_daily_divisor": "", "p25_rate_base": "", "p25_rules_status": "blocked", **old})
        c.execute("DELETE FROM hrm_salaries WHERE employee_id=?", (emp["SW-0"],))
        c.commit()
        c.close()
        r = A.run(H, "probation", f_ytd)
        check("a case closed just after Cairo midnight on 1 Jan counts in the new year",
              kp(r, "hrm.an.k.decided") == 1, r["rows"])
        check("draft file is not a joiner", "SW-D" not in [x["code"] for x in A.run(H, "joiners_leavers", f_ytd)["rows"]])
        jl = A.run(U("an.od"), "joiners_leavers", f_ytd)
        check("exit type hidden without hrm_exit_view", all(x["exit_kind"] == "" for x in jl["rows"]), jl["rows"])
        check("last three months = three full months before this one",
              A.last_three_months(date(2026, 11, 30)) == (date(2026, 8, 1), date(2026, 10, 31))
              and A.last_three_months(date(2026, 2, 10)) == (date(2025, 11, 1), date(2026, 1, 31)))
        check("complementary suppression", A.suppress([12, 2, 0], 3) == [None, None, 0]
              and A.suppress([5, 4, 1], 3) == [5, None, None] and A.suppress([3, 4], 3) == [3, 4])
        r = A.run(H, "payroll", f_ytd)
        check("payroll summary: approved run, not the cancelled one", r["rows"] and r["rows"][0]["net"] == Decimal("9499.50")
              and r["rows"][0]["employees"] == 2, r["rows"])

        # ---- payroll-amount gate ----
        od = U("an.od")
        check("payroll report hidden without amounts", A.run(od, "payroll", f_ytd) is None
              and "payroll" not in dict(A.catalog(od)))
        r = A.run(od, "overtime", f_ytd)
        check("overtime cost column hidden without amounts", "cost" not in [x[0] for x in r["columns"]]
              and kp(r, "hrm.an.k.ot_cost") == "missing")
        an = A.analytics(od, {"months": 6})
        check("analytics OT cost series hidden without amounts", an["series"]["ot_cost"] is None and not an["amounts"])
        check("employee cannot run reports", A.run(U("an.emp"), "headcount", {}) is None)

        # ---- department scope ----
        sc = A.run(U("an.scoped"), "headcount", f_ytd)
        check("scoped user sees only their department", [x["dept"] for x in sc["rows"]] == ["Demo Cutting"], sc["rows"])
        check("scoped user cannot widen with ?dept", A.run(U("an.scoped"), "headcount", dict(f_ytd, dept=str(dep["DSW"])))
              ["rows"] == [])
        check("scoped user's department list", [d for d, _ in A.departments(U("an.scoped"))] == [dep["DCT"]])
        fl = A.run(H, "headcount", dict(f_ytd, dept=str(dep["DCT"])))
        check("?dept filter narrows", [x["dept"] for x in fl["rows"]] == ["Demo Cutting"])

        # ---- anonymity ----
        r = A.run(H, "er_cases", f_ytd)
        cells = {(x["category"], x["status"]): x["cases"] for x in r["rows"]}
        # grievance/open = 2 is under the minimum; warning/open = 3 would give it away (total 5 - 3), so
        # both fold into one 'small groups' row and no row names the category
        check("ER small cell not listed, complementary cell folded with it",
              cells == {("small_groups", "—"): 5}, cells)
        check("ER open total hidden once cells are folded", kp(r, "hrm.an.k.open_cases") is None
              and kp(r, "hrm.an.k.cases") == 5, r["kpis"])
        check("ER rows carry no names", all(set(x) == {"category", "status", "cases"} for x in r["rows"]))
        an = A.analytics(H, {"months": 12})
        gen = dict(zip(an["gender"]["labels"], an["gender"]["vals"]))
        check("gender counts >= min cell shown, zero stays 0", gen["f"] == 4 and gen["m"] == 4 and gen["unknown"] == 0, gen)
        check("span of control: one manager with 5", an["span"]["managers"] == 1 and an["span"]["max"] == 5)
        check("span distribution hides a band of 1", an["span"]["dist"]["vals"] == [0, None, 0, 0], an["span"]["dist"])
        check("12 monthly points", len(an["series"]["labels"]) == 12 and len(an["series"]["headcount"]) == 12)
        # Sewing on the books today: SW-M + SW-0..4 = 6 required pairs, 1 met -> 16.7 %
        check("training compliance chart reads lane E's tables (required course x people, completed)",
              an["training"]["labels"] == ["Demo Sewing"] and an["training"]["vals"] == [16.7]
              and an["training"]["pct"] == Decimal("16.7") and not an["training"]["missing"], an["training"])

        # ---- pages, export, audit ----
        cli = app.test_client()

        def login(n, lang="en"):
            conn = get_db()
            conn.execute("UPDATE users SET lang_pref=? WHERE id=?", (lang, uid[n]))
            conn.commit()
            conn.close()
            A._i18n.cache_clear()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"

        for lang in ("en", "ar", "tr"):
            login("an.hrm", lang)
            bad = [k for k in list(A.REPORTS) if cli.get(f"/hr/reports/{k}").status_code != 200]
            check(f"[{lang}] every report renders", not bad, bad)
            for u in ("/hr/reports", "/hr/analytics?months=24", "/hr/exec"):
                s = cli.get(u).status_code
                check(f"[{lang}] {u} renders", s == 200, s)
        login("an.hrm", "ar")
        body = cli.get("/hr/analytics").get_data(as_text=True)
        check("chart labels translated server-side (ar)", "عدد العاملين" in body)
        login("an.hrm")
        r = cli.get(f"/hr/reports/headcount.xlsx?from={y0.isoformat()}&to={t.isoformat()}")
        ok = r.status_code == 200 and "spreadsheet" in (r.mimetype or "")
        check("Excel export for hrm_data_export", ok, (r.status_code, r.mimetype))
        if ok:
            import openpyxl
            ws = openpyxl.load_workbook(io.BytesIO(r.data)).active
            flat = [str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None]
            check("export has translated headers and the data", "Headcount" in flat and "Demo Sewing" in flat, flat[:12])
        conn = get_db()
        a = conn.execute("SELECT detail FROM audit_logs WHERE action='hrm_an_export' ORDER BY id DESC").fetchone()
        conn.close()
        check("export audited", a is not None and "headcount.xlsx" in a["detail"])
        login("an.od")
        check("export refused without hrm_data_export", cli.get("/hr/reports/headcount.xlsx").status_code in (302, 403))
        check("no export button without hrm_data_export", "headcount.xlsx" not in cli.get("/hr/reports/headcount")
              .get_data(as_text=True))
        check("payroll report URL 404 without amounts", cli.get("/hr/reports/payroll").status_code == 404)
        check("exec refused for HR OD", cli.get("/hr/exec").status_code in (302, 403))
        check("unknown report 404", cli.get("/hr/reports/nope").status_code == 404)
        login("an.fm")
        body = cli.get("/hr/exec").get_data(as_text=True)
        check("factory manager sees the executive summary, without pay", "hrm.an.k.headcount" in body and "hrm.an.k.net" not in body)
        login("an.emp")
        check("employee refused reports", cli.get("/hr/reports").status_code in (302, 403))
        check("employee refused analytics", cli.get("/hr/analytics").status_code in (302, 403))

        x = A.executive(H)
        ks = {k: v for k, _, v, _, _ in x["kpis"]}
        check("exec net payroll has its own label", "hrm.an.k.net" not in ks)
        check("exec KPIs come from the reports", ks.get("hrm.an.k.headcount") == 8 and "hrm.an.k.open_tasks" in ks, ks)
        check("exec hidden from HR OD", A.executive(od) is None)

        from app.services import reporting as R
        keys = {k for k in ("hrm_an_joiners", "hrm_an_overtime", "hrm_an_leave_balance", "hrm_an_recruit_funnel",
                            "hrm_an_probation", "hrm_an_travel", "hrm_an_headcount", "hrm_an_absence")}
        reg = getattr(R, "REGISTRY", None) or getattr(R, "_REGISTRY", None) or {}
        for k in sorted(keys & set(reg)):
            res = R.run(reg[k], {"period": "year"})
            check(f"hub report {k} runs", not res.get("error") and isinstance(res.get("rows"), list), res.get("error"))
        check("hub leave balance is a balance (no date range)", reg["hrm_an_leave_balance"]["date_col"] is None)
        hc = R.run(reg["hrm_an_headcount"], {})
        check("hub headcount = on the books (draft excluded)",
              sum(r["headcount"] for r in hc["rows"] if r["department"] in ("Demo Sewing", "Demo Cutting")) == 8,
              hc["rows"])
        found = {k for k in keys if k in reg}
        check("hub reports registered", found == keys, sorted(keys - found))
        check("hub reports gated by hrm_data_export", all(getattr(reg[k], "perm", None) == "hrm_data_export"
                                                          or (isinstance(reg[k], dict) and reg[k].get("perm") ==
                                                              "hrm_data_export") for k in found))
        check("search finds a report", any(x["url"] == "/hr/reports/turnover" for x in A.search_entities(H, "turn")))
        check("search gives an employee nothing", A.search_entities(U("an.emp"), "turn") == [])

    print("\n%d failure(s)" % len(FAIL) if FAIL else "\nALL GREEN")
    return not FAIL


def _has(conn, table):
    from app.hrm.schema import _columns
    return _columns(conn, table) is not None


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
