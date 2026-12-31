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

        pages = ("/hr/perf/reports", "/hr/perf/reports/people", "/hr/perf/reports/curve", "/hr/perf/reports/criteria")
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
              ([st[k] for k in ("total", "done", "left", "share")], [st["states"].get(k) for k in ("new", "saved", "back")]) == ([7, 4, 3, 57.1], [1, 1, 1]) and sum(st["states"].values()) == 7, st)
        check("people in no open cycle are counted, the cancelled one with them", d["outside"] == sql("SELECT COUNT(*) AS n FROM prob_employees")[0]["n"] - 7, d["outside"])
        by = {k: {x[n]: (x["total"], x["done"]) for x in R.groups(d["rows"], k, 5)} for k, n in (("dept_id", "dept_en"), ("mgr_id", "mgr_code"))}
        check("by department and by who rates", by == {"dept_id": {"Demo RA": (5, 3), "Demo RB": (2, 1)}, "mgr_id": {"S-1": (5, 3), "S-2": (2, 1)}}, by)
        of = lambda un, **f: sorted(r["employee_code"] for r in R.load(U(un), f)["rows"])
        check("filters: a department, one manager", (of("p.adm", dept=str(dept["RB"])), of("p.adm", mgr=str(emp["S-2"]))) == (["B-1", "B-2"],) * 2)
        check("HR of one department sees that department only, whatever it asks for", of("p.far") == of("p.far", dept=str(dept["RB"])) == of("p.far", mgr=str(emp["S-2"])) == [f"A-{i}" for i in range(1, 6)])
        both = R.load(U("p.adm"), {"dept": str(dept["RB"])}), R.load(U("p.adm"), {"dept": "99999", "mgr": "99999"})
        check("the average of everybody stays that under a filter; a filter with nobody in this cycle is dropped", [(x["mean"], len(x["rows"]), x["dept"], x["mgr"]) for x in both] ==
              [(70.0, 2, dept["RB"], None), (70.0, 7, None, None)], both[1]["dept"])
        check("one person left never shows as 100%", R.stats([dict(d["rows"][0], done=i > 0) for i in range(5000)], 5)["share"] == 99.9)

        # ---- the curve --------------------------------------------------------------------
        bars = R.curve(d["rows"], st, 5)
        check("average and spread of 100, 80, 60 and 40%", (st["n"], st["mean"], round(st["sd"], 2)) == (4, 70.0, 22.36), st)
        check("each person stands in one bar, 100% in the last one", {b["from"]: b["n"] for b in bars if b["n"]} == {40: 1, 60: 1, 80: 1, 95: 1} and (bars[0]["from"], bars[-1]["to"]) == (20, 100), bars)
        check("the normal curve is highest at the average and never more than the people", max(bars, key=lambda b: b["bell"])["from"] in (65, 70) and 3 < sum(b["bell"] for b in bars) <= 4)
        check("ratings worked out from the %", st["counts"] == {1: 0, 2: 1, 3: 1, 4: 1, 5: 1} and st["final"] == 0, st["counts"])
        sql("UPDATE hrm_appr_reviews SET final_rating=5 WHERE id=?", rid["A-2"])
        check("a rating sent back to HR is not final until they confirm it again", R.stats(R.load(U("p.adm"), {})["rows"], 5)["final"] == 0)
        sql("UPDATE hrm_appr_reviews SET status='pending_signoff' WHERE id=?", rid["A-2"])
        st = R.stats(R.load(U("p.adm"), {})["rows"], 5)
        check("HR's final rating wins over it", st["counts"] == {1: 0, 2: 1, 3: 1, 4: 0, 5: 2} and st["final"] == 1, st["counts"])
        one = [r for r in d["rows"] if r["employee_code"] == "A-1"]
        check("one person alone: no spread, no curve, no error", R.curve(one, R.stats(one, 5), 5)[-1] == {"from": 95, "to": 100, "n": 1, "bell": None})

        # ---- the criteria -----------------------------------------------------------------
        c = R.criteria(U("p.adm"), d)
        check("every criterion of the form with its marks; what is not sent does not count",
              len(c["items"]) == len(crit) and all((x["n"], x["mean"], x["every"], x["counts"]) == (4, 3.5, 3.5, {1: 0, 2: 1, 3: 1, 4: 1, 5: 1}) for x in c["items"]), c["items"][0])
        about = sql("SELECT description, description_ar FROM hrm_appr_criteria WHERE id=?", crit[0])[0]
        page = client("p.adm").get(pages[3]).get_data(as_text=True)
        check("an English reader gets the English explanation of a criterion", html.escape(about["description"], quote=False)[:40] in page and about["description_ar"][:40] not in page)
        check("and by department", [x["dept_en"] for x in c["groups"]] == ["Demo RA", "Demo RB"] and all(x["means"] == [4.0, 2.0] for x in c["items"]), c["groups"])
        one_rater = R.criteria(U("p.adm"), R.load(U("p.adm"), {"mgr": str(emp["S-2"])}))["items"][0]
        check("under a filter the average of everybody stays beside it", (one_rater["n"], one_rater["mean"], one_rater["every"]) == (1, 2.0, 3.5), one_rater)
        far = R.criteria(U("p.far"), R.load(U("p.far"), {}))
        check("inside the user's department only", [x["dept_en"] for x in far["groups"]] == ["Demo RA"] and far["items"][0]["n"] == 3)

        # ---- the names behind the numbers --------------------------------------------------
        def who(un="p.adm", **f):
            return [x["employee_code"] for x in R.people(U(un), {k: str(v) for k, v in f.items()})["people"]]
        check("evaluated, not yet, and why not", (who(show="done"), who(show="left"), who(show="new"), who(show="saved"), who(show="back")) ==
              (["A-1", "A-2", "A-3", "B-1"], ["A-4", "A-5", "B-2"], ["A-5"], ["A-4"], ["B-2"]))
        d = R.load(U("p.adm"), {})
        st = R.stats(d["rows"], 5)
        check("every number of the reports opens exactly the people it counts",
              all(len(who(show=k)) == n for k, n in st["states"].items()) and all(len(who(rating=v)) == n for v, n in st["counts"].items())
              and all(len(who(at=b["from"])) == b["n"] for b in R.curve(d["rows"], st, 5)) and all(len(who(crit=c["id"], mark=v)) == n for c in R.criteria(U("p.adm"), d)["items"] for v, n in c["counts"].items())
              and all(len(who(**{k: g[i]}, show=s)) == g[s] for k, i in (("dept", "dept_id"), ("mgr", "mgr_id")) for g in R.groups(d["rows"], i, 5) for s in ("done", "left")))
        check("the ratings HR confirmed and those it did not", (len(who(final=1)), len(who(final=0))) == (st["final"], st["done"] - st["final"]) and st["final"] == 1)
        out = R.load(U("p.adm"), {})["outside"]
        check("people in no open cycle open too, though they have no appraisal; HR of one department gets its own only", len(who(show="outside")) == out > 0 and "B-3" in who(show="outside")
              and who("p.far", show="outside") == [] and who(show="outside", dept=dept["RB"]) == ["B-3"] and who(show="outside", done=1, rating=5) == [])
        page = client("p.adm").get(f"{pages[1]}?show=outside&sort=state_asc").get_data(as_text=True)
        check("their page opens, with names and no link to an appraisal", ">B-3<" in page and "/hr/perf/appraisals/" not in page and client("p.hrm").get("/hr/perf/reports.xlsx?show=outside").status_code == 200)
        page = client("p.adm").get(f"{pages[1]}?show=shared").get_data(as_text=True)
        check("a state nobody is in stays chosen in the list", who(show="shared") == [] and '<option value="shared" selected' in page)
        offered = lambda **f: R.people(U("p.adm"), {k: str(v) for k, v in f.items()})["states"]
        check("the way back from those in no open cycle, and to them from one department", offered(show="outside") == offered() and {"new", "saved", "back", "outside"} <= set(offered())
              and "outside" in offered(dept=dept["RB"]), offered())
        sql("UPDATE users SET scope_department='Demo RB' WHERE id=?", uid["p.far"])
        sql("UPDATE hrm_appr_reviews SET status='cancelled' WHERE id IN (?,?)", rid["B-1"], rid["B-2"])
        page = client("p.far").get(pages[0]).get_data(as_text=True)
        check("HR with nobody in the cycle still sees who is in none", 'data-i18n="hrm.perf.rep.nopeople"' in page and "show=outside" in page)
        sql("UPDATE hrm_appr_reviews SET status=? WHERE id=?", next(r["status"] for r in d["rows"] if r["id"] == rid["B-1"]), rid["B-1"])
        sql("UPDATE hrm_appr_reviews SET status='manager_review' WHERE id=?", rid["B-2"])
        sql("UPDATE users SET scope_department='Demo RA' WHERE id=?", uid["p.far"])
        check("the marks of one criterion: of evaluated people only, never those of a draft", who(crit=crit[0]) == ["A-1", "A-2", "A-3", "B-1"] and who(crit=crit[0], mark=1) == [])
        check("in the order asked for, the empty ones last both ways", (who(sort="pct_desc")[:4], who(sort="pct_asc")[:4], who(crit=crit[0], sort="mark_asc")) ==
              (["A-1", "A-2", "A-3", "B-1"], ["B-1", "A-3", "A-2", "A-1"], ["B-1", "A-3", "A-2", "A-1"]))
        check("by name or code, every word of it", (who(q="demo a-1"), who(q="تجربة B-2"), who(q="nobody")) == (["A-1"], ["B-2"], []))
        check("what means nothing narrows nothing", who(show="x", rating="9", at="7", crit="99999", mark="1", sort="mark_asc") == who())
        check("HR of one department gets no name of another", who("p.far") == who("p.far", dept=dept["RB"]) == [f"A-{i}" for i in range(1, 6)] and who("p.far", crit=crit[0], mark=2) == [])
        sql("UPDATE hrm_appr_reviews SET manager_employee_id=NULL WHERE id=?", rid["A-5"])
        check("somebody with no manager on the file is a group of its own that opens", who(mgr=-1) == ["A-5"] and "mgr=-1" in client("p.adm").get(pages[0]).get_data(as_text=True) and client("p.adm").get(pages[1] + "?mgr=-1").status_code == 200)
        sql("UPDATE prob_employees SET dept_id=NULL, department=NULL WHERE id=?", emp["A-5"])
        texts = [client("p.adm").get(u).get_data(as_text=True) for u in (pages[0], pages[1] + "?dept=-1", pages[2], pages[3])]
        check("no department on the file has words of its own too, in the tables and in the filters", who(dept=-1) == ["A-5"] and not any(">None" in x for x in texts)
              and all('data-i18n="mrep.no_dept"' in x and 'data-i18n="hrm.perf.rep.no_rater"' in x for x in texts), [x.count(">None") for x in texts])
        check("in the order of the departments they come last, both ways", who(sort="dept_asc")[-1] == who(sort="dept_desc")[-1] == "A-5")
        sql("UPDATE prob_employees SET dept_id=?, department='Demo RA' WHERE id=?", dept["RA"], emp["A-5"])
        sql("UPDATE hrm_appr_reviews SET manager_employee_id=? WHERE id=?", emp["S-1"], rid["A-5"])

        # ---- the lines of a department -----------------------------------------------------
        line = {n: sql("INSERT INTO hrm_sections (name_en, name_ar, department_id, active) VALUES (?,?,?,1)", n, f"خط {n}", dept[d]) for n, d in (("3.10- Line 10", "RA"), ("3.2- Line 2", "RA"), ("4- Wash", "RB"))}
        for code, n in (("A-1", "3.2- Line 2"), ("A-2", "3.2- Line 2"), ("A-3", "3.10- Line 10"), ("A-4", "3.10- Line 10"), ("B-1", "4- Wash"), ("B-3", "4- Wash")):
            sql("UPDATE prob_employees SET section_id=? WHERE id=?", line[n], emp[code])
        ra, l2, l10 = dept["RA"], line["3.2- Line 2"], line["3.10- Line 10"]
        d = R.load(U("p.adm"), {"dept": str(ra)})
        gs = R.groups(d["rows"], "sec_id", 5)
        check("a department opens its own lines, line 2 before line 10, and those with none on the file", [x["sec_id"] for x in d["secs"]] == [-1, l2, l10]
              and {g["sec_id"]: (g["total"], g["done"]) for g in gs} == {l2: (2, 2), l10: (2, 1), -1: (1, 0)} and [x["mgr_code"] for x in gs[0]["raters"]] == ["S-1"], d["secs"])
        check("every number of a line opens exactly the people it counts", (who(dept=ra, sec=l2), who(dept=ra, sec=l10, show="left"), who(dept=ra, sec=-1)) == (["A-1", "A-2"], ["A-4"], ["A-5"])
              and all(len(who(dept=ra, sec=g["sec_id"], rating=v)) == n for g in gs for v, n in g["counts"].items()) and who(dept=ra, sec=l10, mgr=emp["S-1"]) == ["A-3", "A-4"])
        check("a line of another department, or with no department, narrows nothing", who(dept=dept["RB"], sec=l2) == ["B-1", "B-2"] and who(sec=l2) == who() and R.load(U("p.adm"), {"sec": str(l2)})["secs"] == [])
        check("HR of one department opens no line of another", who("p.far", dept=dept["RB"], sec=line["4- Wash"]) == who("p.far"))
        c = R.criteria(U("p.adm"), d)
        check("the criteria of each line", (c["by"], [g["sec_id"] for g in c["groups"]], c["items"][0]["means"]) == ("sec", [l2, l10], [4.5, 3.0]), c["groups"])
        check("those in no open cycle, by line", who(show="outside", dept=dept["RB"], sec=line["4- Wash"]) == ["B-3"])
        far_line = sql("INSERT INTO hrm_sections (name_en, department_id, active) VALUES ('5- Dry',?,1)", dept["RB"])
        sql("UPDATE prob_employees SET section_id=? WHERE id=?", far_line, emp["B-3"])
        d = R.people(U("p.adm"), {"show": "outside", "dept": str(dept["RB"])})
        check("and their own lines are the ones offered, though nobody of the cycle is in them", [x["sec_id"] for x in d["secs"]] == [far_line] and who(show="outside", dept=dept["RB"], sec=far_line) == ["B-3"]
              and "saved" not in d["states"] and "back" in d["states"], (d["secs"], d["states"]))
        d = R.load(U("p.adm"), {"dept": str(ra)})
        check("in the order of the lines, the ones with none last", who(dept=ra, sort="sec_asc") == ["A-1", "A-2", "A-3", "A-4", "A-5"] and who(dept=ra, sort="sec_desc") == ["A-3", "A-4", "A-1", "A-2", "A-5"])
        of_dept = [client("p.adm").get(f"{u}?dept={ra}").get_data(as_text=True) for u in (pages[0], pages[2], pages[3])]
        check("the three reports list the lines, each opening the same report for it alone", all(f"sec={l2}" in x and f"sec={l10}" in x and x.index("3.2- Line 2") < x.index("3.10- Line 10") for x in of_dept)
              and all(client("p.adm").get(f"{u}?dept={ra}&sec={l2}").status_code == 200 for u in pages), [f"sec={l2}" in x for x in of_dept])
        check("without a department there is no list of lines", not any('name="sec"' in client("p.adm").get(u).get_data(as_text=True) for u in pages))
        book = [list(r) for r in load_workbook(io.BytesIO(client("p.adm").get(f"/hr/perf/reports.xlsx?dept={ra}&sec={l2}").data)).active.iter_rows(values_only=True)]
        check("the Excel says the line of each", [r for r in book if "3.2- Line 2" in r] and sum("3.2- Line 2" in r for r in book) == 2, book[:3])

        # HR reads their own appraisal as an employee: its result is nowhere until it is shared with them
        sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid["p.far"], emp["A-1"])
        sql("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid["p.far"])
        mine = lambda: next(r for r in R.people(U("p.far"), {"q": "A-1"})["people"])
        d = R.load(U("p.far"), {})
        st = R.stats(d["rows"], 5)
        check("one's own result waits until it is shared", (mine()["pct"], mine()["rating"]) == (None, None) and who("p.far", show="done") == ["A-1", "A-2", "A-3"]
              and who("p.far", crit=crit[0]) == ["A-2", "A-3"], who("p.far", crit=crit[0]))
        check("and no number gives it away: each still opens the people it counts", (st["done"], st["n"], st["counts"][5]) == (3, 2, 1) and R.criteria(U("p.far"), d)["items"][0]["counts"] == {1: 0, 2: 0, 3: 1, 4: 1, 5: 0}
              and all(len(who("p.far", rating=v)) == n for v, n in st["counts"].items()) and who("p.adm", crit=crit[0], mark=5) == ["A-1"], st)
        check("the pages open for them, with no result beside their name", codes("p.far", f"{pages[1]}?crit={crit[0]}") == [200] * 5 and ">100.0%<" not in client("p.far").get(pages[1]).get_data(as_text=True))
        was = sql("SELECT status FROM hrm_appr_reviews WHERE id=?", rid["A-1"])[0]["status"]
        sql("UPDATE hrm_appr_reviews SET status='shared' WHERE id=?", rid["A-1"])
        check("once shared, they see it like the others", mine()["pct"] == 100 and who("p.far", crit=crit[0], mark=5) == ["A-1"])
        sql("UPDATE hrm_appr_reviews SET status=? WHERE id=?", was, rid["A-1"])
        sql("UPDATE prob_employees SET user_id=NULL WHERE id=?", emp["A-1"])
        page = client("p.adm").get(f"{pages[1]}?crit={crit[0]}&mark=5&sort=pct_desc").get_data(as_text=True)
        with app.test_request_context():
            from flask import url_for
            link, off = url_for("hrm_perf.review", rid=rid["A-1"]), html.escape(url_for("hrm_perf.report_people", cycle=cid, crit=crit[0], sort="pct_desc"))
        check("the page: the names, the way to their appraisal, and the filter to take off", [c for c in rid if f">{c}<" in page] == ["A-1"] and f'href="{link}"' in page
              and f'name="crit" value="{crit[0]}"' in page and f'class="tag rep-chip" href="{off}"' in page, off)
        page = client("p.adm").get(pages[2]).get_data(as_text=True)
        check("a column of the chart opens the people in it", f'"/hr/perf/reports/people?cycle={cid}\\u0026at=60"' in page and page.count("\\u0026at=") == 4)
        size, R.PAGE = R.PAGE, 3
        two = [client("p.adm").get(f"{pages[1]}?page={n}").get_data(as_text=True) for n in (1, 2, 99)]
        R.PAGE = size
        check("page by page, nobody twice and nobody missing", [[c for c in rid if f">{c}<" in x] for x in two] == [["A-1", "A-2", "A-3"], ["A-4", "A-5", "B-1"], ["B-2"]])

        # ---- who may open them ------------------------------------------------------------
        check("the admin and HR open every page", codes("p.adm", "/hr/perf/reports.xlsx") == [200] * 5 and codes("p.od") == [200] * 4)
        check("a manager does not", codes("p.s1", "/hr/perf/reports.xlsx") == [403] * 5)
        from app.routes.main import visible_nav_for
        menu = lambda un: {it[0] for sec in visible_nav_for(U(un)) for it in sec["items"]}
        check("the menu has it for the admin, not for a manager", ("hrm_perf_reports" in menu("p.adm"), "hrm_perf_reports" in menu("p.s1")) == (True, False))
        check("the download needs the right to export", client("p.od").get("/hr/perf/reports.xlsx").status_code == 403)
        r = client("p.hrm").get(f"/hr/perf/reports.xlsx?dept={dept['RA']}")
        rows = list(load_workbook(io.BytesIO(r.data)).active.iter_rows(values_only=True))
        check("Excel: a head and the people of the filter, evaluated or not", [(x[0], x[7], x[10]) for x in rows[1:]] ==
              [("A-1", "Yes", 100), ("A-2", "Yes", 80), ("A-3", "Yes", 60), ("A-4", "No", None), ("A-5", "No", None)], rows)
        rows = list(load_workbook(io.BytesIO(client("p.hrm").get(f"/hr/perf/reports.xlsx?crit={crit[0]}&mark=2").data)).active.iter_rows(values_only=True))
        check("the Excel of a list of names has those names and their mark", [(x[0], x[-1]) for x in rows[1:]] == [("B-1", 2)] and rows[0][-1] == R.people(U("p.adm"), {"crit": crit[0]})["crit"]["name_en"], rows)
        check("and it is written down", sql("SELECT detail FROM audit_logs WHERE action='hrm_data_export' ORDER BY id DESC")[0]["detail"].endswith("rows=1"))

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    import sys
    sys.exit(0 if run() else 1)
