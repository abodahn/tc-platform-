"""HR lane E: the appraisal reports (who is evaluated, the bell curve, the criteria).

    python -m app.hrm.perf.tests_reports

Throw-away SQLite DB; made-up people only.
"""
import html
import io

from app.hrm.perf.tests_perf import FAIL, _app, check


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from openpyxl import load_workbook
        from werkzeug.datastructures import MultiDict
        from app.db import get_db
        from app.hrm.perf import reports as R
        from app.hrm.perf import services as P

        def sql(q, *a):
            conn = get_db()
            try:
                cur = conn.execute(q, a)
                rows = [dict(r) for r in cur.fetchall()] if q.lstrip().upper().startswith("SELECT") else cur.lastrowid
                conn.commit()
                return rows
            finally:
                conn.close()

        dept = {n: sql("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES (?,?,?,?,1)", n, f"Demo {n}", f"قسم {n}", f"Bölüm {n}") for n in ("RA", "RB")}
        emp, uid = {}, {}
        for code, d, up in (("S-1", None, None), ("S-2", None, None), ("OUT", None, None), *((f"A-{i}", "RA", "S-1") for i in range(1, 6)), *((f"B-{i}", "RB", "S-2") for i in range(1, 4))):
            emp[code] = sql("INSERT INTO prob_employees (employee_code, employee_name, name_ar, department, dept_id, active, is_deleted, hire_date, manager_employee_id) "
                            "VALUES (?,?,?,?,?,1,0,'2024-01-05',?)", code, "Demo " + code, "تجربة " + code, d and "Demo " + d, dept.get(d), emp.get(up))
        for un, role, scope in (("p.s1", "normal_user", None), ("p.s2", "normal_user", None), ("p.od", "hr_od", None), ("p.hrm", "hr_manager", None),
                                ("p.far", "hr_od", "Demo RA"), ("p.adm", "super_admin", None)):
            uid[un] = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, created_at) VALUES (?,'x',?,?,1,?,'2026-01-01')", un, un, role, scope)
        for un, code in (("p.s1", "S-1"), ("p.s2", "S-2")):
            sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid[un], emp[code])
            sql("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid[un])
        U = lambda un: sql("SELECT * FROM users WHERE id=?", uid[un])[0]

        def client(un):
            cl = app.test_client()
            with cl.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[un], 0, "tok"
            return cl

        pages = ("/hr/perf/reports", "/hr/perf/reports?show=done", "/hr/perf/reports/curve", "/hr/perf/reports/criteria")
        codes = lambda un, *more: [client(un).get(u).status_code for u in pages + more]
        check("before any cycle: the pages open, there is nothing to download", codes("p.adm", "/hr/perf/reports.xlsx") == [200] * 4 + [404])

        tpl = sql("SELECT id FROM hrm_appr_templates WHERE goals_weight='0' ORDER BY id")[0]["id"]
        crit = [r["id"] for r in sql("SELECT id FROM hrm_appr_criteria WHERE template_id=? ORDER BY sort", tpl)]
        ok, cid = P.cycle_save(MultiDict([("name", "Workers"), ("template_id", str(tpl)), ("scale_max", "5"), ("dept_id", str(dept["RA"])), ("dept_id", str(dept["RB"]))]), U("p.od"))
        check("the cycle is launched", ok and P.launch(cid, U("p.od")) == (True, 8))
        check("nobody evaluated: every page still opens", codes("p.adm") == [200] * 4)
        rid = {r["employee_code"]: r["id"] for r in sql("SELECT r.id, e.employee_code FROM hrm_appr_reviews r JOIN prob_employees e ON e.id=r.employee_id")}
        rate = lambda un, code, mark, **kw: client(un).post(f"/hr/rate/{code}", data=dict({f"c_{c}": str(mark) for c in crit}, _csrf="tok", sign="1", facts="1", rid=str(rid[code]), **kw))
        for un, code, mark, kw in (("p.s1", "A-1", 5, {}), ("p.s1", "A-2", 4, {}), ("p.s1", "A-3", 3, {}), ("p.s1", "A-4", 1, {"op": "save"}), ("p.s2", "B-1", 2, {}), ("p.s2", "B-2", 1, {})):
            rate(un, code, mark, **kw)
        sql("UPDATE hrm_appr_reviews SET status='manager_review' WHERE id=?", rid["B-2"])        # sent back to who gave the marks
        sql("UPDATE hrm_appr_reviews SET status='cancelled' WHERE id=?", rid["B-3"])

        # ---- who is evaluated -------------------------------------------------------------
        d = R.load(U("p.adm"), {})
        st = R.stats(d["rows"], d["top"])
        check("evaluated = sent; saved, sent back and untouched are not; a cancelled one is nowhere",
              [st[k] for k in ("total", "done", "left", "saved", "back", "share")] == [7, 4, 3, 1, 1, 57.1], st)
        check("people in no open cycle are counted, the cancelled one with them", d["outside"] == sql("SELECT COUNT(*) AS n FROM prob_employees")[0]["n"] - 7, d["outside"])
        by = {k: {x[n]: (x["total"], x["done"]) for x in R.groups(d["rows"], k, 5)} for k, n in (("dept_id", "dept_en"), ("mgr_id", "mgr_code"))}
        check("by department and by who rates", by == {"dept_id": {"Demo RA": (5, 3), "Demo RB": (2, 1)}, "mgr_id": {"S-1": (5, 3), "S-2": (2, 1)}}, by)
        of = lambda un, **f: sorted(r["employee_code"] for r in R.load(U(un), f)["rows"])
        check("filters: a department, one manager", (of("p.adm", dept=str(dept["RB"])), of("p.adm", mgr=str(emp["S-2"]))) == (["B-1", "B-2"],) * 2)
        check("HR of one department sees that department only, whatever it asks for", of("p.far") == of("p.far", dept=str(dept["RB"])) == of("p.far", mgr=str(emp["S-2"])) == [f"A-{i}" for i in range(1, 6)])
        both = R.load(U("p.adm"), {"dept": str(dept["RB"])}), R.load(U("p.adm"), {"dept": "99999", "mgr": "99999"})
        check("the average of everybody stays that under a filter; a filter with nobody in this cycle is dropped", [(x["mean"], len(x["rows"]), x["dept"], x["mgr"]) for x in both] ==
              [(70.0, 2, dept["RB"], None), (70.0, 7, None, None)], both[1]["dept"])
        page, sent = (client("p.adm").get(u).get_data(as_text=True).split('id="people"')[1] for u in pages[:2])
        check("the two lists", [c for c in rid if f">{c}<" in page] == ["A-4", "A-5", "B-2"] and [c for c in rid if f">{c}<" in sent] == ["A-1", "A-2", "A-3", "B-1"])
        check("a link on the list of the evaluated stays on that list", f"dept={dept['RA']}&amp;show=done" in client("p.adm").get(pages[1]).get_data(as_text=True))
        check("one person left never shows as 100%", R.stats([dict(d["rows"][0], done=i > 0) for i in range(5000)], 5)["share"] == 99.9)

        # ---- the curve --------------------------------------------------------------------
        bars = R.curve(d["rows"], st, 5)
        check("average and spread of 100, 80, 60 and 40%", (st["n"], st["mean"], round(st["sd"], 2)) == (4, 70.0, 22.36), st)
        check("each person stands in one bar, 100% in the last one", {b["from"]: b["n"] for b in bars if b["n"]} == {40: 1, 60: 1, 80: 1, 95: 1} and (bars[0]["from"], bars[-1]["to"]) == (20, 100), bars)
        check("the normal curve is highest at the average and never more than the people", max(bars, key=lambda b: b["bell"])["from"] in (65, 70) and 3 < sum(b["bell"] for b in bars) <= 4)
        check("ratings worked out from the %", st["counts"] == {1: 0, 2: 1, 3: 1, 4: 1, 5: 1} and st["final"] == 0, st["counts"])
        sql("UPDATE hrm_appr_reviews SET final_rating=5 WHERE id=?", rid["A-2"])
        st = R.stats(R.load(U("p.adm"), {})["rows"], 5)
        check("HR's final rating wins over it", st["counts"] == {1: 0, 2: 1, 3: 1, 4: 0, 5: 2} and st["final"] == 1, st["counts"])
        one = [r for r in d["rows"] if r["employee_code"] == "A-1"]
        check("one person alone: no spread, no curve, no error", R.curve(one, R.stats(one, 5), 5)[-1] == {"from": 95, "to": 100, "n": 1, "bell": None})

        # ---- the criteria -----------------------------------------------------------------
        c = R.criteria(U("p.adm"), d)
        check("every criterion of the form with its marks; what is not sent does not count",
              len(c["items"]) == len(crit) and all((x["n"], x["mean"], x["counts"]) == (4, 3.5, {1: 0, 2: 1, 3: 1, 4: 1, 5: 1}) for x in c["items"]), c["items"][0])
        about = sql("SELECT description, description_ar FROM hrm_appr_criteria WHERE id=?", crit[0])[0]
        page = client("p.adm").get(pages[3]).get_data(as_text=True)
        check("an English reader gets the English explanation of a criterion", html.escape(about["description"], quote=False)[:40] in page and about["description_ar"][:40] not in page)
        check("and by department", {x["dept_en"]: set(x["means"]) for x in c["depts"]} == {"Demo RA": {4.0}, "Demo RB": {2.0}}, c["depts"])
        far = R.criteria(U("p.far"), R.load(U("p.far"), {}))
        check("inside the user's department only", [x["dept_en"] for x in far["depts"]] == ["Demo RA"] and far["items"][0]["n"] == 3)

        # ---- who may open them ------------------------------------------------------------
        check("the admin and HR open every page", codes("p.adm", "/hr/perf/reports.xlsx") == [200] * 5 and codes("p.od") == [200] * 4)
        check("a manager does not", codes("p.s1", "/hr/perf/reports.xlsx") == [403] * 5)
        from app.routes.main import visible_nav_for
        menu = lambda un: {it[0] for sec in visible_nav_for(U(un)) for it in sec["items"]}
        check("the menu has it for the admin, not for a manager", ("hrm_perf_reports" in menu("p.adm"), "hrm_perf_reports" in menu("p.s1")) == (True, False))
        check("the download needs the right to export", client("p.od").get("/hr/perf/reports.xlsx").status_code == 403)
        r = client("p.hrm").get(f"/hr/perf/reports.xlsx?dept={dept['RA']}")
        rows = list(load_workbook(io.BytesIO(r.data)).active.iter_rows(values_only=True))
        check("Excel: a head and the people of the filter, evaluated or not", [(x[0], x[6], x[9]) for x in rows[1:]] ==
              [("A-1", "Yes", 100), ("A-2", "Yes", 80), ("A-3", "Yes", 60), ("A-4", "No", None), ("A-5", "No", None)], rows)
        check("and it is written down", sql("SELECT detail FROM audit_logs WHERE action='hrm_data_export' ORDER BY id DESC")[0]["detail"].endswith("rows=5"))

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    import sys
    sys.exit(0 if run() else 1)
