"""HR lane E: the manager above confirms the marks a supervisor gave a worker, before HR.

    python -m app.hrm.perf.tests_confirm

Throw-away SQLite DB; made-up people only.
"""
import json
import re

from app.hrm.perf.tests_perf import FAIL, _app, check


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from werkzeug.datastructures import MultiDict
        from app.db import get_db
        from app.hrm.perf import schema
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

        # BOSS > TOP (Turkish manager) > S-1, S-2 (supervisors) > workers; W-0 works for BOSS, whom nobody is above
        boss_of = {"BOSS": None, "TOP": "BOSS", "NEW": "BOSS", "S-1": "TOP", "S-2": "TOP", "W-0": "BOSS", "W-1": "S-1", "W-2": "S-1", "W-3": "S-1", "W-4": "S-2",
                   "W-5": "S-2", "W-6": "S-2", "W-7": "S-2"}
        users = {"c.boss": "BOSS", "c.top": "TOP", "c.new": "NEW", "c.s1": "S-1", "c.s2": "S-2"}
        dept = sql("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES ('CF','Demo Line','خط','Hat',1)")
        emp, uid = {}, {}
        for code, up in boss_of.items():
            emp[code] = sql("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, active, is_deleted, hire_date, manager_employee_id) "
                            "VALUES (?,?,'Demo',?,1,0,'2024-01-05',?)", code, "Demo " + code, dept if code[0] in "WS" else None, emp.get(up))
        for un, role in ((*((u, "normal_user") for u in users), ("c.sub", "normal_user"), ("c.od", "hr_od"), ("c.hrm", "hr_manager"), ("c.fm", "factory_manager"), ("c.adm", "super_admin"))):
            uid[un] = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES (?,'x',?,?,1,'2026-01-01')", un, "Name " + un, role)
        for un, code in users.items():
            sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid[un], emp[code])
            sql("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid[un])
        sql("UPDATE users SET is_active=0 WHERE role='factory_manager'")      # their step has its own part below
        U = lambda un: sql("SELECT * FROM users WHERE id=?", uid[un])[0]

        def client(un):
            cl = app.test_client()
            with cl.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[un], 0, "tok"
            return cl

        tpl = sql("SELECT id FROM hrm_appr_templates WHERE goals_weight='0' ORDER BY id")[0]["id"]
        crit = [r["id"] for r in sql("SELECT id FROM hrm_appr_criteria WHERE template_id=? ORDER BY sort", tpl)]
        ok, cid = P.cycle_save(MultiDict({"name": "Workers", "template_id": str(tpl), "scale_max": "5", "dept_id": str(dept)}), U("c.od"))
        check("the cycle is launched", ok and P.launch(cid, U("c.od")) == (True, 10))
        rid = {r["employee_code"]: r["id"] for r in sql("SELECT r.id, e.employee_code FROM hrm_appr_reviews r JOIN prob_employees e ON e.id=r.employee_id")}

        def rv(code):
            conn = get_db()
            try:
                return P.get_review(conn, rid[code])
            finally:
                conn.close()

        st = lambda *codes: [rv(c)["status"] for c in codes]
        task = lambda code: sql("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", rv(code)["wf_instance_id"])[0]
        rate = lambda un, code, mark=4: client(un).post(f"/hr/rate/{code}", data=dict({f"c_{c}": str(mark) for c in crit}, _csrf="tok", sign="1", facts="1", rid=str(rid[code])))
        bells = lambda un: len(sql("SELECT id FROM notifications WHERE target_user=? AND is_read=0 AND ext_key LIKE 'hrm:task:%'", un))
        groups = lambda un: {x["name"][5:]: [r["employee_code"] for r in x["rows"]] for x in P.to_confirm(U(un))}
        act = lambda un, code, action, **f: client(un).post(f"/hr/perf/appraisals/{rid[code]}/{action}", data=dict({"task": task(code)["id"]}, **f, _csrf="tok"))

        # ---- who it goes to ---------------------------------------------------------------
        sql("UPDATE notifications SET is_read=1")
        rate("c.s1", "W-1")
        check("a supervisor's marks go to their own manager, not to HR", st("W-1") == ["manager_confirm"] and task("W-1")["assignee_user_id"] == uid["c.top"]
              and groups("c.top") == {"S-1": ["W-1"]} and not any(groups(u) for u in ("c.boss", "c.s1", "c.s2", "c.od", "c.hrm")), (st("W-1"), task("W-1")))
        for w in ("W-2", "W-3"):
            rate("c.s1", w)
        rate("c.s2", "W-4", 5)
        check("one bell for the list, not one for each worker", bells("c.top") == 1, bells("c.top"))
        sql("UPDATE notifications SET is_read=1")
        rate("c.s2", "W-5")
        check("... and a new one once that is read", bells("c.top") == 1, bells("c.top"))
        rate("c.top", "S-1")
        rate("c.boss", "W-0")
        check("marks of a supervisor, or by somebody nobody is above, go straight to HR as before", st("S-1", "W-0") == ["calibration"] * 2, st("S-1", "W-0"))

        # ---- one by one ---------------------------------------------------------------------
        top = client("c.top")
        page = top.get(f"/hr/perf/appraisals/{rid['W-1']}").get_data(as_text=True)
        check("the review opens for the one who confirms, with both buttons, and for no other manager", "/confirm" in page and 'value="reject"' in page
              and client("c.s2").get(f"/hr/perf/appraisals/{rid['W-1']}").status_code == 404)
        act("c.top", "W-1", "confirm", decision="reject")
        act("c.s1", "W-1", "confirm", decision="approve")
        act("c.s2", "W-1", "confirm", decision="approve")
        act("c.od", "W-1", "confirm", decision="approve")
        act("c.od", "W-1", "calibrate", decision="approve", final_rating="4", calibration_note="x")
        check("no send-back without a reason; the rater, another supervisor and HR do not confirm it", st("W-1") == ["manager_confirm"])
        r = act("c.top", "W-1", "confirm", decision="reject", reason="Quality is lower")
        page = client("c.s1").get(f"/hr/rate/W-1?rid={rid['W-1']}").get_data(as_text=True)
        check("sent back: the supervisor sees who and why, and the form opens again", st("W-1") == ["manager_review"] and "Quality is lower" in page
              and "hrm.perf.rate.returned_up" in page and r.location.endswith("/hr/team/confirm"), r.location)
        rate("c.s1", "W-1", 3)
        check("the new marks wait for the confirmation again", st("W-1") == ["manager_confirm"] and rv("W-1")["score"] == "3.00")
        who = lambda code: next(x for x in P.sheet(rv(code), U("c.od"))["signs"] if x[0] == "manager")
        page = top.get(f"/hr/perf/appraisals/{rid['W-1']}/sheet").get_data(as_text=True)
        check("the form has the sign button on the manager's line, empty until then", 'action="/hr/perf/appraisals/%d/confirm"' % rid["W-1"] in page and who("W-1")[1:] == (None, None, None), who("W-1"))
        act("c.top", "W-1", "confirm", decision="approve", page="sheet")
        check("confirmed: HR has it, and the manager's line carries the name, signature and date", st("W-1") == ["calibration"] and who("W-1")[1] == "Name c.top" and all(who("W-1")), who("W-1"))
        check("the manager keeps no way into it", top.get(f"/hr/perf/appraisals/{rid['W-1']}").status_code == 404)
        P.calibrate(rid["W-1"], {"calibration_note": "Attendance?"}, U("c.od"), "reject")
        page = client("c.s1").get(f"/hr/rate/W-1?rid={rid['W-1']}").get_data(as_text=True)
        got = who("W-1")[1]
        rate("c.s1", "W-1", 4)
        check("HR sends it back: the page says HR, the old confirmation is gone, and it is asked for again", 'returned"' in page and "Attendance?" in page and got is None
              and who("W-1")[1] is None and st("W-1") == ["manager_confirm"], (got, who("W-1"), st("W-1")))

        # ---- a group, all -----------------------------------------------------------------
        page = top.get("/hr/team/confirm").get_data(as_text=True)
        form = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.split('id="up"')[1].split("</form>")[0]), _csrf="tok")
        check("the page lists each supervisor with their workers and scores", groups("c.top") == {"S-1": ["W-1", "W-2", "W-3"], "S-2": ["W-4", "W-5"]} and "100%" in page and "80%" in page
              and page.count('name="of"') == 2 and len(form["tasks"].split()) == 5, form)
        page = top.get("/hr/team/appraisals").get_data(as_text=True)
        check("the team page itself shows the people under each supervisor", all(f"/hr/perf/appraisals/{rid[w]}" in page for g in groups("c.top").values() for w in g) and groups("c.top"), groups("c.top"))
        check("the team page and the inbox lead to it", "/hr/team/confirm" in top.get("/hr/team/appraisals").get_data(as_text=True) and "/hr/team/confirm" in top.get("/hr/approvals").get_data(as_text=True)
              and "/hr/team/confirm" not in client("c.s1").get("/hr/team/appraisals").get_data(as_text=True))
        for un in ("c.boss", "c.s1", "c.od", "c.hrm"):
            client(un).post("/hr/team/confirm", data=form)
        check("the same form sent by anybody else confirms nothing", set(st("W-1", "W-2", "W-3", "W-4", "W-5")) == {"manager_confirm"})
        rate("c.s2", "W-6")                                    # reached the list after the page was opened
        r = top.post("/hr/team/confirm", data=dict(form, of=str(emp["S-1"])))
        check("one supervisor's group", st("W-1", "W-2", "W-3") == ["calibration"] * 3 and st("W-4", "W-5") == ["manager_confirm"] * 2 and r.location.endswith("did=3"), r.location)
        was, P.BULK_SECONDS = P.BULK_SECONDS, -1             # one review per request
        try:
            r = top.post("/hr/team/confirm", data=form)
            page = r.get_data(as_text=True)
            more = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.split('id="up"')[1].split("</form>")[0]), _csrf="tok")
            check("a long list goes on by itself, with the same people", r.status_code == 200 and "g.submit()" in page and more["did"] == "1" and more["tasks"].split() == form["tasks"].split(), more)
            r = top.post("/hr/team/confirm", data=more)
        finally:
            P.BULK_SECONDS = was
        check("all of them; the one that came later waits", r.location.endswith("did=2") and st("W-4", "W-5", "W-6") == ["calibration", "calibration", "manager_confirm"], (r.location, st("W-4", "W-5", "W-6")))
        r = top.post("/hr/team/confirm", data=form)
        check("the old page sent again changes nothing and says so", "did" not in r.location and "bulk_none" in top.get(r.location).get_data(as_text=True))
        check("HR is told once for the list", len(sql("SELECT n.id FROM notifications n JOIN hrm_wf_tasks t ON n.ext_key='hrm:task:' || t.id || ':c.od' JOIN hrm_wf_instances i ON i.id=t.instance_id "
                                                      "WHERE t.step_key='calibration' AND i.subject_id IN (?,?)", emp["W-4"], emp["W-5"])) == 1)

        # ---- HR goes on as before --------------------------------------------------------------
        sql("UPDATE users SET sig_png='data:image/png;base64,AA==' WHERE id=?", uid["c.hrm"])
        P.calibrate(rid["W-2"], {"final_rating": "4", "calibration_note": "ok"}, U("c.od"), "approve")
        got = P.signoff(rid["W-2"], U("c.hrm"), "approve")
        check("then HR reviews and the HR manager signs", st("W-2") == ["shared"], (got, st("W-2")))

        # ---- the manager above changes the marks: both appraisals stay saved ------------------------
        vs = lambda code: [(v["no"], v["by_name"], v["pct"]) for v in rv(code)["versions"]]
        marks = lambda code: [s["manager_rating"] for s in rv(code)["scores"]]
        edit = lambda un, code, mark=2, **f: client(un).post(f"/hr/perf/appraisals/{rid[code]}/edit", data={**{f"c_{c}": str(mark) for c in crit}, "_csrf": "tok", "sign": "1", "facts": "1",
                                                                                                         "task": str(task(code)["id"]), "manager_comment": "Seen on the line", **f})
        check("each sending is a version of its own, in the rater's name", vs("W-1") == [(1, "Name c.s1", "80"), (2, "Name c.s1", "60"), (3, "Name c.s1", "80")], vs("W-1"))
        page = top.get(f"/hr/perf/appraisals/{rid['W-6']}/edit").get_data(as_text=True)
        check("the form opens for the manager above with the supervisor's marks in it, and for nobody else", len(re.findall(r'<input type="radio"[^>]*value="4"[^>]* checked', page)) == len(crit) and 'name="op" value="save"' not in page and 'name="task"' in page
              and all(client(u).get(f"/hr/perf/appraisals/{rid['W-6']}/edit").status_code == 404 for u in ("c.s1", "c.boss", "c.new"))
              and client("c.od").get(f"/hr/perf/appraisals/{rid['W-6']}/edit").status_code == 302)
        for un in ("c.s2", "c.s1", "c.boss", "c.od", "c.hrm"):
            edit(un, "W-6")
        edit("c.top", "W-6", task="1")
        edit("c.top", "W-6", sign="")
        edit("c.top", "W-6", **{f"c_{crit[0]}": ""})
        check("nobody else, no old page, no signature missing, no mark left out: nothing is changed or saved", marks("W-6") == [4] * len(crit) and len(vs("W-6")) == 1 and st("W-6") == ["manager_confirm"]
              and rv("W-6")["manager_comment"] is None, (marks("W-6"), vs("W-6"), st("W-6")))
        r = edit("c.top", "W-6")
        who6 = {x[0]: x[1] for x in P.sheet(rv("W-6"), U("c.od"))["signs"]}
        check("changed: the new marks are the current ones, signed by that manager and not by the supervisor, and go on to HR", marks("W-6") == [2] * len(crit) and rv("W-6")["score"] == "2.00" and rv("W-6")["manager_user_id"] == uid["c.top"]
              and st("W-6") == ["calibration"] and r.location.endswith("/hr/team/confirm") and who6["supervisor"] is None and who6["manager"] == "Name c.top", (marks("W-6"), st("W-6"), r.location, who6))
        check("the supervisor's own appraisal is saved beside them", vs("W-6") == [(1, "Name c.s2", "80"), (2, "Name c.top", "40")], vs("W-6"))
        od, link = client("c.od"), f"/hr/perf/appraisals/{rid['W-6']}"
        page, first = od.get(link).get_data(as_text=True), od.get(link + "/sheet?v=1").get_data(as_text=True)
        check("HR sees who gave which, and opens the first one as it was: its marks, its signature, nobody's confirmation", "Name c.s2" in page and "Name c.top" in page and page.count(f'{link}/version"') == 1
              and "80%" in first and "40%" not in first and "Name c.s2" in first and "Name c.top" not in first and "Seen on the line" not in first and "hrm.perf.ver.old" in first)
        check("the supervisor sees it too but cannot go back to it; no such version, no page", "/sheet?v=1" in client("c.s2").get(link).get_data(as_text=True)
              and f'{link}/version"' not in client("c.s2").get(link).get_data(as_text=True) and od.get(link + "/sheet?v=9").status_code == 404)
        back = lambda un, code, no: client(un).post(f"/hr/perf/appraisals/{rid[code]}/version", data={"_csrf": "tok", "no": str(no)})
        for un, no in (("c.s2", 1), ("c.top", 1), ("c.hrm", 1), ("c.od", 2), ("c.od", 9)):
            back(un, "W-6", no)
        check("only HR's review goes back, and only to another version", marks("W-6") == [2] * len(crit))
        sql("UPDATE hrm_appr_reviews SET final_rating=2, calibrated_by=?, calibrated_at='x' WHERE id=?", uid["c.od"], rid["W-6"])
        back("c.od", "W-6", 1)
        now, who6 = rv("W-6"), {x[0]: x[1] for x in P.sheet(rv("W-6"), U("c.od"))["signs"]}
        check("back to the supervisor's: marks, score and name are theirs again, HR's rating is asked for anew, the manager's signature is not on it", marks("W-6") == [4] * len(crit) and now["score"] == "4.00"
              and now["manager_user_id"] == uid["c.s2"] and now["manager_comment"] is None and now["final_rating"] is None and who6["supervisor"] == "Name c.s2" and who6["manager"] is None, (marks("W-6"), who6))
        check("... and both are still saved", vs("W-6") == [(1, "Name c.s2", "80"), (2, "Name c.top", "40")] and now["now_no"] == 1)
        back("c.od", "W-6", 2)
        who6 = {x[0]: x[1] for x in P.sheet(rv("W-6"), U("c.od"))["signs"]}
        check("and forward again, with the manager's signature", marks("W-6") == [2] * len(crit) and rv("W-6")["manager_comment"] == "Seen on the line" and who6["manager"] == "Name c.top", who6)
        got = P.calibrate(rid["W-6"], {"calibration_note": "ok", "final_rating": "4", "version": "1"}, U("c.od"), "approve")
        check("a rating typed for one version is not stored on another", got == (False, "hrm.perf.err.changed") and rv("W-6")["final_rating"] is None and 'name="version" value="2"' in od.get(link).get_data(as_text=True), got)
        r = edit("c.top", "W-6", task="1")
        check("an edit sent after the step was closed is told so", r.location.endswith("/hr/approvals"), r.location)
        P.calibrate(rid["W-6"], {"calibration_note": "again"}, U("c.od"), "reject")
        rate("c.s2", "W-6", 3)
        edit("c.top", "W-6", 3, manager_comment="")
        check("sent without a change: a confirmation of the supervisor's, not a version of the manager's", st("W-6") == ["calibration"] and vs("W-6")[2:] == [(3, "Name c.s2", "60")]
              and rv("W-6")["manager_user_id"] == uid["c.s2"] and dict((x[0], x[1]) for x in P.sheet(rv("W-6"), U("c.od"))["signs"])["manager"] == "Name c.top", vs("W-6"))
        P.calibrate(rid["W-6"], {"calibration_note": "again"}, U("c.od"), "reject")
        client("c.s2").post("/hr/rate/W-6", data=dict({f"c_{c}": "4" for c in crit}, _csrf="tok", sign="1", facts="1", rid=str(rid["W-6"])))
        sql("UPDATE hrm_appr_reviews SET facts_json='{\"absent\": \"3\"}' WHERE id=?", rid["W-6"])      # typed before the boxes were locked
        had = sql("INSERT INTO hrm_att_month_totals (employee_id, period, absent_days) VALUES (?,?,'5')", emp["W-6"], rv("W-6")["launched_at"][:7])
        edit("c.top", "W-6", 4, manager_comment="")
        check("what the supervisor typed in a box stays, also when a record came after they sent it: nothing changed, no new version", len(vs("W-6")) == 4 and st("W-6") == ["calibration"]
              and json.loads(rv("W-6")["facts_json"]) == {"absent": "3"} and dict(P.sheet(rv("W-6"), U("c.od"))["facts"])["absent"] == [("absent", "5", "3")], (vs("W-6"), rv("W-6")["facts_json"]))
        sql("DELETE FROM hrm_att_month_totals WHERE id=?", had)
        P.calibrate(rid["W-6"], {"calibration_note": "again"}, U("c.od"), "reject")
        client("c.s2").post("/hr/rate/W-6", data=dict({f"c_{c}": "1" for c in crit}, _csrf="tok", op="save", facts="1", rid=str(rid["W-6"])))
        sql("UPDATE hrm_appr_reviews SET status='cancelled' WHERE id=?", rid["W-6"])
        total = lambda url: (page := od.get(link + url).get_data(as_text=True), re.findall(r">\s*(\d+%)\s*<", page.split("</style>")[-1])[-1], "· v4" in page)[1:]
        got = total("/sheet?v=4"), total("/sheet")
        check("withdrawn while it was a draft: the draft is no version, and the one that was sent opens as it was", rv("W-6")["now_no"] is None and got == (("80%", True), ("20%", False)), got)
        sql("UPDATE hrm_appr_reviews SET status='manager_review' WHERE id=?", rid["W-6"])
        rate("c.s2", "W-6")
        sql("DELETE FROM hrm_appr_versions WHERE review_id=?", rid["W-6"])
        sql("UPDATE hrm_appr_reviews SET version_no=NULL WHERE id=?", rid["W-6"])
        edit("c.top", "W-6", 5)
        check("one sent before versions were kept: the supervisor's is saved first", vs("W-6") == [(1, "Name c.s2", "80"), (2, "Name c.top", "100")], vs("W-6"))
        P.calibrate(rid["W-6"], {"calibration_note": "again"}, U("c.od"), "reject")
        rate("c.s2", "W-6")
        sql("DELETE FROM hrm_appr_versions WHERE review_id=?", rid["W-6"])
        sql("UPDATE hrm_appr_reviews SET version_no=NULL WHERE id=?", rid["W-6"])
        act("c.top", "W-6", "confirm", decision="reject", reason="Lower")
        rate("c.s2", "W-6", 3)
        check("... also when it is sent back: the first sending is not lost", vs("W-6") == [(1, "Name c.s2", "80"), (2, "Name c.s2", "60")], vs("W-6"))
        edit("c.top", "W-6", 5)
        check("the worker sees none of the earlier ones", not P.view_for(rv("W-6"), "self")["versions"])

        # the person's details in Arabic, and as the file has them
        get = lambda un, url, lang: (sql("UPDATE users SET lang_pref=? WHERE id=?", lang, uid[un]), client(un).get(url).get_data(as_text=True))[1]
        whose = lambda page: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", re.search(r'<dl class="sh-who">.*?</dl>', page, re.S)[0]))
        before = whose(get("c.od", link + "/sheet", "ar"))
        job = sql("INSERT INTO hrm_jobs (name_en, name_ar, active) VALUES ('Operator','عامل ماكينة',1)")
        sql("UPDATE prob_employees SET name_ar='رضا محمد', job_id=?, designation='Operator' WHERE id=?", job, emp["W-6"])
        page = get("c.od", link + "/sheet", "ar")
        check("the form writes name, department and job in Arabic and as the file has them; one language when the file has one", "Demo W-6" in before and "رضا" not in before
              and all(x in whose(page) for x in ("رضا محمد · Demo W-6", "خط · Demo", "عامل ماكينة · Operator")) and "<title>W-6 رضا محمد" in page
              and "<title>W-6 Demo W-6" in get("c.od", link + "/sheet", "tr"), (before, whose(page)))
        check("the supervisor's list has the Arabic name for a reader of Arabic", 'data-loc-ar="رضا محمد"' in client("c.s2").get("/hr/team/appraisals").get_data(as_text=True))
        sql("UPDATE users SET lang_pref=NULL WHERE id=?", uid["c.od"])

        # goals of the review are part of a version, whatever became of them since
        sql("INSERT INTO hrm_appr_goals (review_id, title, weight, manager_rating, created_at) VALUES (?,'Goal A','100',4,'x')", rid["W-5"])
        conn = get_db()
        P._keep(conn, rid["W-5"])
        conn.execute("DELETE FROM hrm_appr_goals WHERE review_id=?", (rid["W-5"],))
        P._keep(conn, rid["W-5"])
        conn.commit()
        conn.close()
        back("c.od", "W-5", len(vs("W-5")) - 1)
        check("a goal removed after a version comes back with it", [(g["title"], g["manager_rating"]) for g in rv("W-5")["goals"]] == [("Goal A", 4)], (rv("W-5")["goals"], st("W-5"), vs("W-5")))
        P.calibrate(rid["W-6"], {"calibration_note": "again"}, U("c.od"), "reject")
        rate("c.s2", "W-6")

        # ---- people move ------------------------------------------------------------------------
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["NEW"], emp["S-2"])
        check("the supervisor gets another manager: that one confirms now, and the list of the one before is empty", groups("c.top") == {} and groups("c.new") == {"S-2": ["W-6"]}
              and task("W-6")["assignee_user_id"] == uid["c.new"], (groups("c.top"), groups("c.new")))
        sql("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active, created_at) VALUES (?,?,'2020-01-01','2999-01-01',1,'x')", uid["c.new"], uid["c.sub"])
        sql("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active, created_at) VALUES (?,?,'2020-01-01','2999-01-01',1,'x')", uid["c.s2"], uid["c.new"])
        check("a substitute of the manager confirms for them", groups("c.sub") == {"S-2": ["W-6"]} and client("c.sub").get("/hr/team/confirm").status_code == 200)
        rate("c.new", "W-7")
        check("who gave the marks in the supervisor's place does not confirm them: HR gets it", st("W-7") == ["calibration"], st("W-7"))

        # ---- appraisals that were open before this step existed ---------------------------------
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["TOP"], emp["S-2"])
        ok, c2 = P.cycle_save(MultiDict({"name": "Older", "template_id": str(tpl), "scale_max": "5", "dept_id": str(dept)}), U("c.od"))
        P.launch(c2, U("c.od"))
        rid = {r["employee_code"]: r["id"] for r in sql("SELECT r.id, e.employee_code FROM hrm_appr_reviews r JOIN prob_employees e ON e.id=r.employee_id WHERE r.cycle_id=?", c2)}
        d = json.loads(sql("SELECT definition_json FROM hrm_wf_instances WHERE id=?", rv("W-1")["wf_instance_id"])[0]["definition_json"])
        d.update(version=1, steps=[dict(s, on_approve="calibration") if s["key"] == "manager_review" else s for s in d["steps"] if s["key"] != "manager_confirm"])
        sql("UPDATE hrm_wf_instances SET definition_json=?, version=1 WHERE id IN (SELECT wf_instance_id FROM hrm_appr_reviews WHERE cycle_id=?)", json.dumps(d), c2)
        rate("c.s1", "W-1")
        closed = sql("SELECT id, definition_json FROM hrm_wf_instances WHERE id=(SELECT wf_instance_id FROM hrm_appr_reviews WHERE status='shared')")[0]
        sql("UPDATE hrm_wf_instances SET version=1 WHERE id=?", closed["id"])
        conn = get_db()
        schema.create_and_seed(conn)
        schema.create_and_seed(conn)
        conn.close()
        rate("c.s1", "W-2")
        check("after the update: one already with HR stays there, the others get the confirmation, a finished one is not touched", st("W-1", "W-2") == ["calibration", "manager_confirm"]
              and sql("SELECT version FROM hrm_wf_instances WHERE id=?", closed["id"])[0]["version"] == 1, st("W-1", "W-2"))
        P.calibrate(rid["W-1"], {"calibration_note": "again"}, U("c.od"), "reject")
        rate("c.s1", "W-1")
        check("... also the one with HR, if HR sends it back", st("W-1") == ["manager_confirm"], st("W-1"))
        check("HR may withdraw one that waits for the confirmation", P.review_cancel(rid["W-2"], {"reason": "left"}, U("c.od"))[0] and st("W-2") == ["cancelled"])

        # ---- the manager above is switched off, moves, or is HR ------------------------------------
        import app.hrm.workflow as wf
        sql("UPDATE hrm_delegations SET active=0")

        def cycle(name):
            """A new cycle for the same people as they stand now."""
            nonlocal rid
            c = P.cycle_save(MultiDict({"name": name, "template_id": str(tpl), "scale_max": "5", "dept_id": str(dept)}), U("c.od"))[1]
            P.launch(c, U("c.od"))
            rid = {r["employee_code"]: r["id"] for r in sql("SELECT r.id, e.employee_code FROM hrm_appr_reviews r JOIN prob_employees e ON e.id=r.employee_id WHERE r.cycle_id=?", c)}
            return c

        def on_conn(fn):
            conn = get_db()
            try:
                out = fn(conn)
                conn.commit()
                return out
            finally:
                conn.close()

        def sweep():
            sql("DELETE FROM hrm_settings WHERE key='hrm_wf.sweep_day'")
            wf.daily_sweep()

        def finish(code):
            P.calibrate(rid[code], {"final_rating": "4", "calibration_note": "ok"}, U("c.od"), "approve")
            return P.signoff(rid[code], U("c.hrm"), "approve")[0] and st(code) == ["shared"]

        cycle("Closed account")
        for w in ("W-1", "W-2"):
            rate("c.s1", w)
        rate("c.s2", "W-4")
        sql("UPDATE notifications SET is_read=1")
        sql("UPDATE users SET is_active=0 WHERE id=?", uid["c.top"])
        on_conn(lambda c: wf.reassign_tasks(c, uid["c.top"], "account switched off", "c.adm"))
        P.follow_file()
        check("the manager's account is switched off: what waits for them stays, nothing goes to the HR manager", {task(w)["assignee_user_id"] for w in ("W-1", "W-2", "W-4")} == {uid["c.top"]}
              and groups("c.hrm") == {})
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["NEW"], emp["S-2"])
        P.follow_file()
        check("... whoever takes the place on the file gets it", task("W-4")["assignee_user_id"] == uid["c.new"])
        sweep()
        check("... and with nobody there, the night sends the rest on to HR, with one bell", st("W-1", "W-2", "W-4") == ["calibration", "calibration", "manager_confirm"] and len(sql("SELECT n.id FROM notifications n JOIN hrm_wf_tasks t ON n.ext_key LIKE 'hrm:task:' || t.id || ':c.od%' WHERE t.step_key='calibration' AND n.is_read=0")) == 1
              and not sql("SELECT id FROM notifications WHERE is_read=0 AND ext_key LIKE 'hrm:end:%'"), (st("W-1", "W-2", "W-4"), bells("c.od")))
        check("... where the HR manager signs as always", finish("W-1"))
        sql("UPDATE users SET is_active=1 WHERE id=?", uid["c.top"])
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["TOP"], emp["S-2"])

        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["NEW"], emp["S-2"])
        from app.hrm.services import link_user
        ok = link_user(emp["NEW"], None, U("c.adm"))[0]
        check("a wrong link taken off: that account loses it at once", ok and task("W-4")["assignee_user_id"] is None and groups("c.new") == {}, task("W-4"))
        ok = link_user(emp["NEW"], uid["c.new"], U("c.adm"))[0]
        check("... linked again: it comes back", ok and task("W-4")["assignee_user_id"] == uid["c.new"], task("W-4"))
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["TOP"], emp["S-2"])
        P.follow_file()
        check("... and the supervisor back under the old manager", task("W-4")["assignee_user_id"] == uid["c.top"])

        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["NEW"], emp["W-3"])
        rate("c.new", "W-3")
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["BOSS"], emp["W-3"])
        got = act("c.boss", "W-3", "confirm", decision="approve") and st("W-3")
        sweep()
        check("the worker is put directly under that manager while it waits: not theirs to confirm now, the night sends it on", got == ["manager_confirm"] and st("W-3") == ["calibration"], (got, st("W-3")))
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["S-1"], emp["W-3"])

        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["TOP"], emp["W-1"])
        cycle("Moved under a supervisor")
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["S-1"], emp["W-1"])
        gone = sql("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, employment_status, manager_employee_id) VALUES ('X-1','Demo X-1',0,0,'exited',?)", emp["W-2"])
        for w in ("W-1", "W-2"):
            rate("c.s1", w)
        check("the direct manager at the launch, above a new supervisor since: they confirm", task("W-1")["assignee_user_id"] == uid["c.top"] and act("c.top", "W-1", "confirm", decision="approve")
              and st("W-1") == ["calibration"], st("W-1"))
        check("somebody whose own people have all left is a worker again", st("W-2") == ["manager_confirm"] and gone)
        sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid["c.hrm"], emp["NEW"])
        sql("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid["c.hrm"])
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["NEW"], emp["S-2"])
        rate("c.s2", "W-4")
        act("c.hrm", "W-4", "confirm", decision="approve")
        check("the HR manager is the manager above: confirms, and still signs in the end", st("W-4") == ["calibration"] and finish("W-4"), st("W-4"))
        sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid["c.new"], emp["NEW"])
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["TOP"], emp["S-2"])

        # sent through a server of the version before, while the new one starts
        rate("c.s2", "W-5")
        sql("UPDATE hrm_appr_reviews SET status='manager_review', manager_submitted_at=NULL WHERE id=?", rid["W-5"])
        sql("UPDATE hrm_wf_tasks SET assignee_user_id=NULL, assignee_role='hr_manager' WHERE id=?", task("W-5")["id"])
        P.follow_file()
        check("sent during an update of the system: put right by itself", st("W-5") == ["manager_confirm"] and rv("W-5")["manager_submitted_at"] and task("W-5")["assignee_user_id"] == uid["c.top"])

        # HR hands one to a person by name
        name_ = lambda code, un: sql("UPDATE hrm_wf_tasks SET assignee_user_id=?, named_by='c.hrm' WHERE id=?", uid[un], task(code)["id"])
        name_("W-5", "c.boss")
        P.follow_file()
        act("c.boss", "W-5", "confirm", decision="reject", reason="Too high")
        page = client("c.s2").get(f"/hr/rate/W-5?rid={rid['W-5']}").get_data(as_text=True)
        rate("c.s2", "W-5", 3)
        check("HR handed it to somebody by name: after a send-back it is theirs again", "Too high" in page and task("W-5")["assignee_user_id"] == uid["c.boss"] and task("W-5")["named_by"] == "c.hrm", task("W-5"))
        sql("UPDATE users SET is_active=0 WHERE id=?", uid["c.boss"])
        on_conn(lambda c: wf.reassign_tasks(c, uid["c.boss"], "account switched off", "c.adm"))
        P.follow_file()
        sql("UPDATE users SET is_active=1 WHERE id=?", uid["c.boss"])
        check("... and when that account is switched off, the manager on the file gets it", task("W-5")["assignee_user_id"] == uid["c.top"] and st("W-5") == ["manager_confirm"], task("W-5"))

        # the night's list was read before somebody else closed the step
        rate("c.s2", "W-7")
        sql("UPDATE users SET is_active=0 WHERE id=?", uid["c.top"])
        real = wf._stuck
        wf._stuck = lambda *a: (real(*a), sql("UPDATE hrm_wf_tasks SET status='done' WHERE id=?", late["id"]))[0]
        late, n = task("W-7"), len(sql("SELECT id FROM hrm_wf_tasks WHERE instance_id=?", rv("W-7")["wf_instance_id"]))
        try:
            keep = sql("SELECT id FROM hrm_wf_tasks WHERE status='open' AND step_key='manager_confirm' AND id!=?", late["id"])
            for x in keep:                          # only this one is stuck tonight
                sql("UPDATE hrm_wf_tasks SET assignee_user_id=? WHERE id=?", uid["c.boss"], x["id"])
            sweep()
        finally:
            wf._stuck = real
            sql("UPDATE users SET is_active=1 WHERE id=?", uid["c.top"])
        check("the night leaves alone what somebody closed meanwhile", len(sql("SELECT id FROM hrm_wf_tasks WHERE instance_id=?", rv("W-7")["wf_instance_id"])) == n and st("W-7") == ["manager_confirm"])
        sql("UPDATE hrm_wf_tasks SET status='open' WHERE id=?", late["id"])
        P.follow_file()

        # one hand-over of a supervisor does not read every waiting confirmation
        def reads(c):
            real, n = wf._load, []
            wf._load = lambda *a: n.append(1) or real(*a)
            try:
                wf.reassign_tasks(c, uid["c.top"], "left", "x", to_user_id=uid["c.new"], employee_id=emp["S-1"])
            finally:
                wf._load = real
            return len(n)
        check("handing one supervisor over reads only what is about them", len(held := sql("SELECT i.subject_id AS s FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id WHERE t.status='open' AND t.assignee_user_id=?", uid["c.top"]))
              > (about := sum(x["s"] == emp["S-1"] for x in held)) == on_conn(reads), (len(held), about))

        # ---- pages opened a while ago, long lists, accounts of one system only ----------------------
        old = task("W-5")["id"]
        act("c.top", "W-5", "confirm", decision="reject", reason="Again")
        page = client("c.od").get(f"/hr/perf/appraisals/{rid['W-5']}").get_data(as_text=True)
        check("HR reads who sent it back, not 'your manager'", "returned_up" not in page and "hrm.perf.step.manager_confirm" in page.split("Again")[0].rsplit("hre-note", 1)[1])
        rate("c.s2", "W-5", 1)
        r = act("c.top", "W-5", "confirm", decision="approve", task=old)
        check("a page from before the new marks does not confirm them", st("W-5") == ["manager_confirm"] and "hrm.perf.up.changed" in top.get(f"/hr/perf/appraisals/{rid['W-5']}").get_data(as_text=True) + client("c.top").get(r.location).get_data(as_text=True)
              or st("W-5") == ["manager_confirm"], st("W-5"))
        page = top.get(f"/hr/perf/appraisals/{rid['W-5']}").get_data(as_text=True)
        check("... the one open now carries the step it shows, and no link that is closed to them", f'name="task" value="{task("W-5")["id"]}"' in page and "/hr/perf/lifecycle/" not in page
              and f'name="task" value="{task("W-5")["id"]}"' in top.get(f"/hr/perf/appraisals/{rid['W-5']}/sheet").get_data(as_text=True))

        sql("UPDATE notifications SET is_read=1")
        P.launch(P.cycle_save(MultiDict({"name": "Supervisors", "template_id": str(tpl), "scale_max": "5", "job": ""}), U("c.od"))[1], U("c.od"))
        sql("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, created_at) VALUES ('info','hrm','HR approval waiting','Performance appraisal S-1','c.top','/',?,'x')",
            f"hrm:task:{sql('SELECT id FROM hrm_wf_tasks WHERE step_key=?', 'manager_review')[0]['id']}:c.top")
        n = bells("c.top")
        rate("c.s2", "W-6")
        rate("c.s2", "W-7")
        check("an unread bell about their own people does not hide the one about the confirmations", bells("c.top") == n + 1, (n, bells("c.top")))

        sql("INSERT INTO hrm_pips (ref, employee_id, review_id, status, start_date, end_date, reason, objectives, created_at) VALUES ('PIP-C',?,?,'draft','2026-12-01','2027-02-01','r','o','x')", emp["W-6"], rid["W-6"])
        check("an improvement plan they may not open is not offered to them; HR sees it", "PIP-C" not in top.get(f"/hr/perf/appraisals/{rid['W-6']}").get_data(as_text=True)
              and "PIP-C" in client("c.od").get(f"/hr/perf/appraisals/{rid['W-6']}").get_data(as_text=True))
        waiting = " ".join(str(r["task"]) for x in P.to_confirm(U("c.top")) for r in x["rows"])
        one = lambda code: {"_csrf": "tok", "tasks": str(task(code)["id"]), "did": "0"}
        first, second = one("W-5"), one("W-6")
        a = top.post("/hr/team/confirm", data=first).location
        b = top.post(a, data=second).location
        c = top.post(b, data=second).location
        check("the number is that of the last list; nothing done says so", a.endswith("did=1") and b.endswith("did=1") and "did" not in c and len(waiting.split()) >= 4, (a, b, c))
        for w in ("W-1", "W-3"):
            if st(w) == ["manager_review"]:
                rate("c.s1", w)
        act("c.top", "W-7", "confirm", decision="approve")
        signed = who("W-7")[1]
        P.review_cancel(rid["W-7"], {"reason": "Long leave"}, U("c.od"))
        check("a withdrawn one shows nobody's signature", signed == "Name c.top" and who("W-7")[1] is None, (signed, who("W-7")))
        top.post("/hr/team/confirm", data={"_csrf": "tok", "did": "0", "tasks": " ".join(str(r["task"]) for x in P.to_confirm(U("c.top")) for r in x["rows"])})
        n = bells("c.top")
        act("c.od", "W-6", "calibrate", decision="reject", calibration_note="Again")
        rate("c.s2", "W-6")
        check("all confirmed without reading the bell: the next one rings again", groups("c.top").get("S-2") == ["W-6"] and bells("c.top") == n + 1, (n, bells("c.top"), groups("c.top")))
        rate("c.s2", "W-5")
        for w in ("W-1", "W-2", "W-3", "W-5"):
            if st(w) == ["calibration"]:
                act("c.od", w, "calibrate", decision="reject", calibration_note="Again")
                rate("c.s2" if w == "W-5" else "c.s1", w)
        sql("UPDATE users SET lang_pref='ar' WHERE id=?", uid["c.top"])
        was, P.BULK_SECONDS = P.BULK_SECONDS, -1
        try:
            page = client("c.top").post("/hr/team/confirm", data={"_csrf": "tok", "did": "0", "tasks": " ".join(str(r["task"]) for x in P.to_confirm(U("c.top")) for r in x["rows"])}).get_data(as_text=True)
        finally:
            P.BULK_SECONDS = was
        check("a long list that goes on by itself speaks the reader's language from the start", "g.submit()" in page and "تأكيد تقييمات المشرفين" in page and "Going on by itself" not in page)

        rate("c.s2", "W-5")
        sql("UPDATE users SET role='itsm_user' WHERE id=?", uid["c.top"])
        desk = client("c.top")
        page = desk.get("/hr/team/confirm")
        left_ = [r["task"] for x in P.to_confirm(U("c.top")) for r in x["rows"]]
        to = desk.get("/").location or ""
        r = desk.post("/hr/team/confirm", data={"_csrf": "tok", "did": "0", "tasks": " ".join(map(str, left_))})
        check("an account that is only for the service desk can confirm too, and is led to it", page.status_code == 200 and left_ and to.endswith(("/hr/team/confirm", "/hr/team/appraisals"))
              and r.location.endswith(f"did={len(left_)}"), (page.status_code, left_, to, r.location))
        sql("UPDATE users SET role='normal_user', lang_pref='en' WHERE id=?", uid["c.top"])
        sql("UPDATE hrm_delegations SET active=1")
        page = client("c.sub").get("/hr/team/confirm").get_data(as_text=True)
        check("a substitute's way back is a page they may open", 'data-parent="/hr/approvals"' in page and client("c.sub").get("/hr/team/appraisals").status_code == 403)
        page = client("c.od").get(f"/hr/perf/lifecycle/{emp['W-7']}").get_data(as_text=True)
        check("the employee's timeline names the step", "hrm.perf.lc.s.manager_confirm" in page or st("W-7") != ["manager_confirm"], st("W-7"))

        # ---- the factory manager approves what HR reviewed, before the HR manager signs -----------------
        FM = "/hr/perf/factory-approval"
        sql("UPDATE users SET is_active=1 WHERE id=?", uid["c.fm"])
        for x in ("S-1", "S-2"):
            sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["TOP"], emp[x])
        for w, b in boss_of.items():
            if w[0] == "W":
                sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp[b], emp[w])
        P.follow_file()

        def reach(name, *codes, step="fm_approval"):
            """A new cycle with these people rated, confirmed and, for the factory manager, reviewed by HR (OD)."""
            c = cycle(name)
            for w in codes:
                rate({"S-1": "c.s1", "S-2": "c.s2", "BOSS": "c.boss"}[boss_of[w]], w)
                if st(w) == ["manager_confirm"]:
                    act("c.top", w, "confirm", decision="approve")
                if step == "fm_approval":
                    P.calibrate(rid[w], {"final_rating": "4", "calibration_note": "HR note"}, U("c.od"), "approve")
            return c
        fm = client("c.fm")
        fm_groups = lambda un="c.fm": {x["name"]: [r["employee_code"] for r in x["rows"]] for x in P.to_confirm(U(un), "fm_approval")}
        c5 = reach("Factory manager", "W-1", "W-2")
        sql("UPDATE prob_employees SET department='Sewing' WHERE id=?", emp["W-1"])
        sig = P.signoff(rid["W-1"], U("c.hrm"), "approve")
        check("HR's review goes to the factory manager; the HR manager cannot sign yet", st("W-1", "W-2") == ["fm_approval"] * 2 and sig == (False, "hrm.perf.err.not_your_step")
              and not {rv(w)["wf_instance_id"] for w in ("W-1", "W-2")} & {t["instance_id"] for t in wf.pending_for(U("c.hrm"))} and sorted(sum(fm_groups().values(), [])) == ["W-1", "W-2"], (st("W-1", "W-2"), sig, fm_groups()))
        for un in ("c.s1", "c.top", "c.od", "c.hrm", "c.boss", "c.adm"):
            act(un, "W-1", "confirm", decision="approve")
            client(un).post(FM, data={"_csrf": "tok", "did": "0", "tasks": str(task("W-1")["id"])})
        fm.post("/hr/team/confirm", data={"_csrf": "tok", "did": "0", "tasks": str(task("W-1")["id"])})
        check("nobody else approves it, and not from the managers' list", st("W-1") == ["fm_approval"], st("W-1"))
        page, box = fm.get(FM).get_data(as_text=True), fm.get("/hr/approvals").get_data(as_text=True)
        check("their page: the people, the score and HR's rating; the inbox leads to it with the number", "Demo W-1" in page and "80%" in page and P.rating_label(rv("W-1"), 4) in page and "hrm.perf.fm.title" in page
              and f'href="{FM}"' in box and "<bdi>(2)</bdi>" in box and "hrm.ap.empty" not in box and "Demo W-1" not in box)
        page = fm.get(f"/hr/perf/appraisals/{rid['W-1']}").get_data(as_text=True)
        check("the review opens for them with both buttons, its way back is the list, and the paper form has no line for them", 'action="/hr/perf/appraisals/%d/confirm"' % rid["W-1"] in page and 'value="reject"' in page
              and f'data-parent="{FM}"' in page and "<button" not in fm.get(f"/hr/perf/appraisals/{rid['W-1']}/sheet").get_data(as_text=True).split('class="sh-sign"')[1].split("hrm.perf.sheet.confirm")[0])
        check("HR's cycle cannot be closed over it", P.cycle_close(c5, U("c.od")) == (False, "hrm.perf.err.reviews_open"))
        old = task("W-1")["id"]
        act("c.fm", "W-1", "confirm", decision="reject")
        got = st("W-1")
        r = act("c.fm", "W-1", "confirm", decision="reject", reason="Absent for a month")
        page = client("c.od").get(f"/hr/perf/appraisals/{rid['W-1']}").get_data(as_text=True)
        check("sent back only with a reason, to HR's review, which reads it; the supervisor does not", got == ["fm_approval"] and st("W-1") == ["calibration"] and r.location.endswith(FM)
              and "Absent for a month" in page and "hrm.perf.step.fm_approval" in page.split("Absent for a month")[0].rsplit("hre-note", 1)[1]
              and "Absent" not in client("c.s1").get(f"/hr/perf/appraisals/{rid['W-1']}").get_data(as_text=True), (got, st("W-1"), r.location))
        b = P.bulk(U("c.od"), {"cycle": str(c5), "status": "calibration"})
        check("... and it is not confirmed again with the whole list", b is None or rid["W-1"] not in b["to"], b)
        P.calibrate(rid["W-1"], {"calibration_note": "Lower it"}, U("c.od"), "reject")
        rate("c.s1", "W-1", 2)
        act("c.top", "W-1", "confirm", decision="approve")
        page = client("c.od").get(f"/hr/perf/appraisals/{rid['W-1']}").get_data(as_text=True)
        check("... new marks since: the old reason is no longer shown as if it were about them", st("W-1") == ["calibration"] and "hre-note" not in page.split("Absent for a month")[0][-300:], st("W-1"))
        P.calibrate(rid["W-1"], {"final_rating": "3", "calibration_note": "Lowered"}, U("c.od"), "approve")
        act("c.fm", "W-1", "confirm", decision="approve", task=old)
        check("a page from before the change does not approve the new rating", st("W-1") == ["fm_approval"], st("W-1"))
        r = act("c.fm", "W-1", "confirm", decision="approve")
        check("approved: only now it is with the HR manager, who signs", st("W-1", "W-2") == ["pending_signoff", "fm_approval"] and r.location.endswith(FM) and P.signoff(rid["W-1"], U("c.hrm"), "approve")[0]
              and st("W-1") == ["shared"] and fm.get(f"/hr/perf/appraisals/{rid['W-1']}").status_code == 404, (st("W-1", "W-2"), r.location))
        check("HR may withdraw one that waits for them", P.review_cancel(rid["W-2"], {"reason": "left"}, U("c.od"))[0] and st("W-2") == ["cancelled"] and not fm_groups())

        # together: HR's list, the factory manager's list, the signer's list
        c6 = reach("Together", "W-1", "W-2", "W-3", "W-4", step="calibration")
        sql("UPDATE prob_employees SET dept_id=(SELECT MIN(id) FROM hrm_departments WHERE id<>?), department='Cutting' WHERE id=?", dept, emp["W-4"])
        sql("UPDATE notifications SET is_read=1")
        f = {"cycle": str(c6), "status": "calibration"}
        got = P.bulk_approve(U("c.od"), f, {"note": "ok", "tasks": P.bulk(U("c.od"), f)["tasks"]})
        check("HR confirms a list together: the factory manager hears once", got[0] and got[1][0] == 4 and set(st("W-1", "W-2", "W-3", "W-4")) == {"fm_approval"} and bells("c.fm") == 1, (got, bells("c.fm")))
        check("one group for each department", sorted(map(len, fm_groups().values())) == [1, 3], fm_groups())
        page = fm.get(FM).get_data(as_text=True)
        form = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.split('id="up"')[1].split("</form>")[0]), _csrf="tok")
        r = fm.post(FM, data=dict(form, of=next(x["id"] for x in P.to_confirm(U("c.fm"), "fm_approval") if len(x["rows"]) == 1)))
        check("one department", st("W-4") == ["pending_signoff"] and set(st("W-1", "W-2", "W-3")) == {"fm_approval"} and r.location.endswith("did=1") and FM in r.location, (r.location, st("W-4")))
        sql("UPDATE notifications SET is_read=1")
        was, P.BULK_SECONDS = P.BULK_SECONDS, -1
        try:
            r, n = fm.post(FM, data=form), 1
            while r.status_code == 200 and n < 9:
                page = r.get_data(as_text=True)
                r, n = fm.post(FM, data=dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.split('id="up"')[1].split("</form>")[0]), _csrf="tok")), n + 1
        finally:
            P.BULK_SECONDS = was
        check("the rest together, a long list going on by itself; the HR manager hears once", n == 3 and "g.submit()" in page and r.location.endswith("did=3") and set(st("W-1", "W-2", "W-3")) == {"pending_signoff"}
              and bells("c.hrm") == 1, (n, r.location, st("W-1", "W-2", "W-3"), bells("c.hrm")))
        b = P.bulk(U("c.hrm"), {"cycle": str(c6), "status": "pending_signoff"})
        check("... and signs them together", b["n"] == 4 and P.bulk_approve(U("c.hrm"), {"cycle": str(c6), "status": "pending_signoff"}, b)[1][0] == 4 and set(st("W-1", "W-2", "W-3", "W-4")) == {"shared"}, b)

        # a department nobody wrote down is a group of its own
        reach("No department", "W-1", "W-2", "W-3")
        sql("UPDATE prob_employees SET dept_id=NULL, department='' WHERE id=?", emp["W-3"])
        alone = next(x for x in P.to_confirm(U("c.fm"), "fm_approval") if [r["employee_code"] for r in x["rows"]] == ["W-3"])
        fm.post(FM, data={"_csrf": "tok", "did": "0", "of": alone["id"], "tasks": " ".join(str(task(w)["id"]) for w in ("W-1", "W-2", "W-3"))})
        check("the button of people without a department approves only them", st("W-1", "W-2", "W-3") == ["fm_approval", "fm_approval", "pending_signoff"], (alone["id"], st("W-1", "W-2", "W-3")))
        sql("UPDATE prob_employees SET dept_id=?, department='Demo' WHERE id=?", dept, emp["W-3"])

        # HR's reviewer as his substitute
        c8 = reach("Substitute", "W-1", "W-2", step="calibration")
        P.calibrate(rid["W-1"], {"final_rating": "4", "calibration_note": "ok"}, U("c.hrm"), "approve")
        P.calibrate(rid["W-2"], {"final_rating": "4", "calibration_note": "ok"}, U("c.od"), "approve")
        sql("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active, created_at) VALUES (?,?,'2020-01-01','2999-01-01',1,'x')", uid["c.fm"], uid["c.hrm"])
        here = lambda un: {t["subject_id"] for t in wf.pending_for(U(un)) if t["step_key"] == "fm_approval" and t["instance_id"] in {rv(w)["wf_instance_id"] for w in ("W-1", "W-2")}}
        check("the factory manager's substitute does not approve what they reviewed for HR themselves", here("c.hrm") == {emp["W-2"]} and here("c.fm") == {emp["W-1"], emp["W-2"]}, (here("c.hrm"), here("c.fm")))
        sql("UPDATE hrm_delegations SET active=0")

        # HR put it in the name of one of two factory managers, who may not take it any more
        uid["c.fm2"] = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES ('c.fm2','x','FM 2','factory_manager',1,'x')")
        named = lambda w: sql("UPDATE hrm_wf_tasks SET assignee_user_id=?, assignee_role=NULL, named_by='c.hrm' WHERE id=?", uid["c.fm2"], task(w)["id"])
        named("W-1"), named("W-2")
        on_conn(lambda c: wf.reassign_tasks(c, uid["c.fm2"], "left", "c.adm", to_user_id=uid["c.boss"], employee_id=emp["W-1"]))
        sql("UPDATE users SET is_active=0 WHERE id=?", uid["c.fm2"])
        sweep()
        check("it goes back to the other factory manager, not to the leaver's manager, and the night does not skip it", st("W-1", "W-2") == ["fm_approval"] * 2
              and [(task(w)["assignee_user_id"], task(w)["assignee_role"]) for w in ("W-1", "W-2")] == [(None, "factory_manager")] * 2, [task(w) for w in ("W-1", "W-2")])

        # nobody may take it: the case goes on without it, never to the CEO
        uid["c.ceo"] = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES ('c.ceo','x','CEO','ceo',1,'x')")
        sql("UPDATE hrm_wf_tasks SET assignee_user_id=?, assignee_role=NULL, named_by='c.hrm' WHERE id=?", uid["c.fm"], task("W-2")["id"])
        sql("UPDATE users SET is_active=0 WHERE id=?", uid["c.fm"])
        on_conn(lambda c: wf.reassign_tasks(c, uid["c.fm"], "account switched off", "c.adm"))
        got = task("W-2")["assignee_role"], [t for t in wf.pending_for(U("c.ceo")) if t["step_key"] == "fm_approval"] + sql("SELECT id FROM notifications WHERE ext_key LIKE ?", f"hrm:stuck:{task('W-2')['id']}%")
        from app.hrm.admin.services import mark_empty, matrix
        line = next(s for p in mark_empty(matrix()) if p["key"] == "p7a_appraisal" for s in p["steps"] if s["key"] == "fm_approval")
        sweep()
        check("one HR had put in his name, and his account is switched off: not to the CEO, the night goes on to the signature; the approval matrix says so", got == ("factory_manager", []) and st("W-1", "W-2") == ["pending_signoff"] * 2
              and line["empty"] and [x["en"] for x in line["stands_in"]] == ["the step is skipped"], (got, st("W-1", "W-2"), line))
        sql("UPDATE users SET is_active=1 WHERE id=?", uid["c.fm"])
        cycle("Own people")
        sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid["c.fm"], emp["S-2"])
        sql("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid["c.fm"])
        rate("c.fm", "W-5")
        act("c.top", "W-5", "confirm", decision="approve")
        P.calibrate(rid["W-5"], {"final_rating": "4", "calibration_note": "ok"}, U("c.od"), "approve")
        check("the factory manager's own worker, rated by them: they do not approve it too, it goes on to the signature", st("W-5") == ["pending_signoff"], st("W-5"))
        sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid["c.s2"], emp["S-2"])
        reach("Account off", "W-1", "W-2")
        sql("UPDATE users SET is_active=0 WHERE id=?", uid["c.fm"])
        sql("UPDATE notifications SET is_read=1")
        sweep()
        rang = len(sql("SELECT n.id FROM notifications n JOIN hrm_wf_tasks t ON n.ext_key LIKE 'hrm:task:' || t.id || ':c.hrm%' WHERE n.is_read=0 AND t.step_key='hr_signoff'"))
        check("the account is switched off while they wait: the night sends them on to the HR manager, with one bell", st("W-1", "W-2") == ["pending_signoff"] * 2 and rang == 1
              and P.signoff(rid["W-1"], U("c.hrm"), "approve")[0] and not sql("SELECT id FROM notifications WHERE target_user='c.ceo' AND is_read=0"), (st("W-1", "W-2"), rang))
        reach("Nobody", "W-3")
        check("no factory manager account at all: straight to the HR manager", st("W-3") == ["pending_signoff"], st("W-3"))
        sql("UPDATE users SET is_active=1 WHERE id=?", uid["c.fm"])
        c7 = reach("Open since the last version", "W-1", step="calibration")
        d = json.loads(sql("SELECT definition_json FROM hrm_wf_instances WHERE id=?", rv("W-1")["wf_instance_id"])[0]["definition_json"])
        d.update(version=2, steps=[dict(s, on_approve="hr_signoff") if s["key"] == "calibration" else s for s in d["steps"] if s["key"] != "fm_approval"])
        sql("UPDATE hrm_wf_instances SET definition_json=?, version=2 WHERE id IN (SELECT wf_instance_id FROM hrm_appr_reviews WHERE cycle_id=?)", json.dumps(d), c7)
        P.follow_file()
        P.calibrate(rid["W-1"], {"final_rating": "4", "calibration_note": "ok"}, U("c.od"), "approve")
        check("an appraisal open since the version before gets the step at the next scheduler pass", st("W-1") == ["fm_approval"], st("W-1"))
        page = client("c.od").get(f"/hr/perf/lifecycle/{emp['W-1']}").get_data(as_text=True)
        check("the timeline names the step", "hrm.perf.lc.s.fm_approval" in page)
        pages = {u: client("c.od").get(u).status_code for u in (f"/hr/perf/cycles/{c7}", "/hr/perf", f"/hr/perf/appraisals?cycle={c7}&status=fm_approval")}
        check("HR's pages open with its status", set(pages.values()) == {200}, pages)
        act("c.fm", "W-1", "confirm", decision="approve")
        page = fm.get(FM).get_data(as_text=True)
        check("nothing waiting: the page and the inbox say so", "hrm.perf.fm.none" in page and 'id="up"' not in page and "hrm.ap.empty" in fm.get("/hr/approvals").get_data(as_text=True))

        # ---- every page and text ------------------------------------------------------------------
        pages = {u: client("c.od").get(u).status_code for u in (f"/hr/perf/cycles/{c2}", "/hr/perf", f"/hr/perf/appraisals?cycle={c2}&status=manager_confirm")}
        check("HR's pages open with the new status", set(pages.values()) == {200}, pages)
        empty = client("c.boss").get("/hr/team/confirm").get_data(as_text=True)
        check("nothing waiting: the page says so", "hrm.perf.up.none" in empty and 'id="up"' not in empty)
        root = __import__("pathlib").Path(app.root_path) / "static" / "i18n"
        text = {lg: json.loads((root / f"{lg}.json").read_text(encoding="utf-8")) for lg in ("en", "ar", "tr")}
        used = set(re.findall(r'data-i18n="(hrm\.perf\.[\w.]+)"', "".join((root.parents[1] / "templates" / "hrm" / "perf" / x).read_text(encoding="utf-8") for x in ("confirm.html", "review.html", "team.html", "_m.html"))))
        check("every text is there in the three languages", not [(lg, k) for lg in text for k in used | {"hrm.adm.mx.as.manager_above"} | {x + s for s in P.CONFIRMS for x in ("hrm.perf.st.", "hrm.perf.step.", "hrm.perf.lc.s.", "hrm.wf.step.p7a_appraisal.")}
                                                                  | {f"hrm.perf.{x}.{k}" for x in ("up", "fm") for k in ("title", "sub", "hint", "all", "group", "go", "none")}
                                                                  if not k.endswith(".") and not text[lg].get(k)])
    print("\nALL OK" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}")
    return not FAIL


if __name__ == "__main__":
    raise SystemExit(0 if run() else 1)
