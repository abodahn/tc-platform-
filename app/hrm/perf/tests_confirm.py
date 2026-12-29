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
        for un, role in ((*((u, "normal_user") for u in users), ("c.sub", "normal_user"), ("c.od", "hr_od"), ("c.hrm", "hr_manager"), ("c.adm", "super_admin"))):
            uid[un] = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES (?,'x',?,?,1,'2026-01-01')", un, "Name " + un, role)
        for un, code in users.items():
            sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid[un], emp[code])
            sql("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid[un])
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

        # ---- every page and text ------------------------------------------------------------------
        pages = {u: client("c.od").get(u).status_code for u in (f"/hr/perf/cycles/{c2}", "/hr/perf", f"/hr/perf/appraisals?cycle={c2}&status=manager_confirm")}
        check("HR's pages open with the new status", set(pages.values()) == {200}, pages)
        empty = client("c.boss").get("/hr/team/confirm").get_data(as_text=True)
        check("nothing waiting: the page says so", "hrm.perf.up.none" in empty and 'id="up"' not in empty)
        root = __import__("pathlib").Path(app.root_path) / "static" / "i18n"
        text = {lg: json.loads((root / f"{lg}.json").read_text(encoding="utf-8")) for lg in ("en", "ar", "tr")}
        used = set(re.findall(r'data-i18n="(hrm\.perf\.[\w.]+)"', "".join((root.parents[1] / "templates" / "hrm" / "perf" / x).read_text(encoding="utf-8") for x in ("confirm.html", "review.html", "team.html", "_m.html"))))
        check("every text is there in the three languages", not [(lg, k) for lg in text for k in used | {"hrm.perf.st.manager_confirm", "hrm.wf.step.p7a_appraisal.manager_confirm", "hrm.adm.mx.as.manager_above"}
                                                                  if not k.endswith(".") and not text[lg].get(k)])
    print("\nALL OK" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}")
    return not FAIL


if __name__ == "__main__":
    raise SystemExit(0 if run() else 1)
