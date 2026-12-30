"""HR lane E: the yearly worker form and the QR card a direct manager scans to fill it.

    python -m app.hrm.perf.tests_cards

Throw-away SQLite DB; made-up people only.
"""
import html
import io
import json
import re
import zipfile
from decimal import Decimal

import openpyxl

from app.hrm.perf.tests_perf import FAIL, _app, check
from app.hrm.time.ledger import REVERSE


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from werkzeug.datastructures import MultiDict
        from app.db import get_db
        from app.hrm import workflow as wf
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

        # ---- the form -------------------------------------------------------------------
        conn = get_db()
        tpl = next(t for t in P.templates(conn) if t["name_en"] == schema._WORKER_TEMPLATE[0])
        conn.close()
        check("the worker form: 11 criteria, 100%, no goals", len(tpl["criteria"]) == 11 and tpl["weight_total"] == 100
              and tpl["goals_weight"] == "0" and all(c["description"] and c["description_ar"] and c["description_tr"]
                                                     for c in tpl["criteria"]))
        check("the weights are the paper form's", [c["weight"] for c in tpl["criteria"]] == "20 15 15 10 5 5 10 5 5 5 5".split())
        sql("UPDATE hrm_appr_templates SET name_en='Renamed by HR' WHERE id=?", tpl["id"])
        conn = get_db()
        schema.create_and_seed(conn)
        conn.close()
        forms = "SELECT * FROM hrm_appr_templates WHERE goals_weight='0' ORDER BY id"
        check("a restart does not create the forms again", len(sql(forms)) == 2)
        staff = sql(forms)[1]["id"]
        for q in ("DELETE FROM hrm_appr_criteria WHERE template_id=?", "DELETE FROM hrm_appr_templates WHERE id=?"):
            sql(q, staff)
        sql("DELETE FROM hrm_settings WHERE key='perf.staff_template'")
        sql("ALTER TABLE hrm_appr_templates DROP COLUMN paper")
        conn = get_db()
        schema.create_and_seed(conn)
        staff = next(t for t in P.templates(conn) if t["paper"] == "staff")
        conn.close()
        check("a database that had only the worker form gets the employee form: 8 criteria, 100%, the paper's weights", len(sql(forms)) == 2 and
              [c["weight"] for c in staff["criteria"]] == "25 15 10 10 10 10 10 10".split() and [c["part"] for c in staff["criteria"]] == ["work"] * 5 + ["conduct"] * 3
              and all(c[k] for c in staff["criteria"] for k in ("name_ar", "name_tr", "description", "description_ar", "description_tr")))

        # ---- people ---------------------------------------------------------------------
        dept = sql("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES ('QC','Demo Line','خط','Hat',1)")
        emp, uid = {}, {}
        for code, d in (("QM-1", None), ("QM-2", None), ("QM-3", None), ("W 1/A", dept), ("W-2", dept), ("W-3", dept), ("W-4", dept), ("W-1x", None)):
            emp[code] = sql("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, active, is_deleted, "
                            "hire_date) VALUES (?,?,'Demo',?,1,0,'2024-01-05')", code, "Demo " + code, d)
        for un, role, scope in (("q.m1", "normal_user", None), ("q.m2", "normal_user", None), ("q.m3", "normal_user", None),
                                ("q.w4", "normal_user", None), ("q.od", "hr_od", None), ("q.far", "hr_od", "Elsewhere"),
                                ("q.hrm", "hr_manager", None), ("q.plain", "normal_user", None)):
            uid[un] = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, created_at) "
                          "VALUES (?,'x',?,?,1,?,'2026-01-01')", un, un, role, scope)

        sql("UPDATE users SET is_active=0 WHERE role='factory_manager'")      # nobody in that post: HR's review goes straight to the signature

        def link(un, code):
            sql("UPDATE prob_employees SET user_id=? WHERE id=?", uid[un], emp[code])
            sql("UPDATE users SET hrm_link_verified=1 WHERE id=?", uid[un])

        link("q.m1", "QM-1")
        link("q.w4", "W-4")
        for code, boss in (("W 1/A", "QM-1"), ("W-2", "QM-1"), ("W-3", "QM-2"), ("W-4", "QM-1")):    # QM-2 has no account yet
            sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp[boss], emp[code])

        def U(un):
            return sql("SELECT * FROM users WHERE id=?", uid[un])[0]

        def client(un):
            cl = app.test_client()
            if un:
                with cl.session_transaction() as ss:
                    ss["uid"], ss["ep"], ss["_csrf_token"] = uid[un], 0, "tok"
            return cl

        url = {"W 1/A": "/hr/rate/W%201/A"}

        def get(un, code):
            r = client(un).get(url.get(code, f"/hr/rate/{code}"))
            return r.status_code, r.get_data(as_text=True)

        ok, cid = P.cycle_save(MultiDict({"name": "Year 2026", "period_from": "2026-01-01", "period_to": "2026-12-31",
                                          "manager_due": "2027-01-15", "template_id": str(tpl["id"]), "self_review": "1",
                                          "scale_max": "5", "dept_id": str(dept)}), U("q.od"))

        # ---- the rating words, saved from the real page: its labels block is filled in and sent back untouched
        def cycle_form(page, **kw):
            f = page.split('name="template_id"')[1].split("</form>")[0]
            return dict({html.unescape(k): html.unescape(v) for k, v in re.findall(r'name="(scale_\d_\w\w)" value="([^"]*)"', f)}, _csrf="tok", scale_max="5", **kw)
        words = lambda c: [s["ar"] for s in json.loads(sql("SELECT scale_json FROM hrm_appr_cycles WHERE id=?", c)[0]["scale_json"])]
        own, plain = [s["ar"] for s in json.loads(tpl["scale_json"])], [s["ar"] for s in P.DEFAULT_SCALE]
        other = sql("SELECT id FROM hrm_appr_templates WHERE scale_json IS NULL AND active=1")[0]["id"]
        hr = client("q.od")
        f = cycle_form(hr.get("/hr/perf/cycles").get_data(as_text=True), name="Words", template_id=str(tpl["id"]))
        hr.post("/hr/perf/cycles", data=f)
        wc = sql("SELECT MAX(id) AS n FROM hrm_appr_cycles")[0]["n"]
        got = [words(wc)]
        for t, typed in ((tpl["id"], {}), (other, {}), (tpl["id"], {"scale_1_ar": "كلمة HR"}), (other, {})):
            f = cycle_form(hr.get(f"/hr/perf/cycles/{wc}").get_data(as_text=True), name="Words", template_id=str(t), **typed)
            P.cycle_save(MultiDict(f), U("q.od"), wc)
            got.append(words(wc))
        check("a cycle made on the page has the paper's rating words; another form has its own; a word HR types stays, with another form too",
              len(f) > 15 and own != plain and got == [own, own, plain, ["كلمة HR"] + own[1:], ["كلمة HR"] + plain[1:]], got)

        check("before the launch a card opens nothing", get("q.m1", "W-2")[0] == 404)
        check("launch with the worker form", P.launch(cid, U("q.od")) == (True, 4))
        rid = {r["employee_code"]: r["id"] for r in sql("SELECT r.id, e.employee_code FROM hrm_appr_reviews r JOIN prob_employees e "
                                                        "ON e.id=r.employee_id WHERE r.cycle_id=?", cid)}
        crit = [c["id"] for c in tpl["criteria"]]

        def form(*marks, **kw):
            return dict({"_csrf": "tok", "sign": "1", "facts": "1"}, **{f"c_{c}": str(m) for c, m in zip(crit, marks)}, **kw)

        def rv(code):
            conn = get_db()
            try:
                return P.get_review(conn, rid[code])
            finally:
                conn.close()

        # ---- who may open a card --------------------------------------------------------
        r = client(None).get(url["W 1/A"])
        check("not signed in: sign in first, then back to the card", r.status_code == 302 and "next=/hr/rate/W" in r.headers["Location"].replace(
            "%2F", "/"), r.headers.get("Location"))
        code, page = get("q.m1", "W 1/A")
        check("the direct manager gets the form, a code with a space and a slash too", code == 200 and page.count('type="radio"') == 55
              and "Demo W 1/A" in page, code)
        words = html.unescape(re.sub(r"<[^>]+>", " ", page))
        words = " ".join(words.split())
        order = ["نموذج تقييم الأداء الشامل للعامل (نهاية العام)", "البيانات الشخصية:", "كود الموظف", "بيانات المؤثرات خلال فترة العام الحالي", "غياب بدون اذن", "5= ممتاز (يفوق التوقعات)",
                 "( الوزن النسبي للتقييم 70% )", "إجمالي نقاط الأداء المهني", "( الوزن النسبي للتقييم 30% )", "إجمالي نقاط السلوك والانضباط", "التقييم الاجمالي للعامل", "نقاط القوة:", "الجوانب التي تحتاج إلى تحسين:",
                 "توقيع المشرف المباشر", "توقيع المدير المباشر", "توقيع مدير الموارد البشريه", "توقيع الموظف", "بالتوقيع على هذا النموذج"]
        at = [words.find(x) for x in order]
        check("it is the paper form: its parts in its order, 6 marks for the work and 5 for conduct", at == sorted(at) and at[0] > 0 and
              [x.count("<tr data-share") for x in page.split("<section data-sec")[1:]] == [6, 5], at)
        check("every criterion in Arabic and Turkish, word for word, whatever the reader's language", all(
              " ".join((c[k] or "").split()) in words for c in tpl["criteria"] for k in ("name_ar", "name_tr", "description_ar", "description_tr")))
        strangers = [get(un, c) for un, c in (("q.plain", "W-2"), ("q.far", "W-2"), ("q.m1", "W-3"), ("q.m1", "NO-SUCH"))]
        check("a stranger, HR of another department, another manager, a wrong code: one same answer, no name",
              {s for s, _ in strangers} == {404} and not any("Demo W" in p.split("hrm.perf.rate.left")[0] for _, p in strangers))
        r = client("q.w4").get("/hr/rate/W-4")
        check("the worker's own card opens their own review", r.status_code == 302 and "/hr/me/appraisal/" in r.headers["Location"])
        check("a worker with an account rates themself first", "hrm.perf.rate.wait" in get("q.m1", "W-4")[1])

        # ---- a manager whose account is locked to the IT desk (most office accounts are) ------------------------------
        sql("UPDATE users SET role='itsm_user' WHERE username IN ('q.m1','q.plain')")
        desk = client("q.m1")
        at = lambda u, cl=desk: (lambda r: (r.status_code, r.headers.get("Location", "")))(cl.get(u, headers={"Accept": "text/html"}))
        check("a locked account opens the form of its own people and the team list, nobody else's",
              (get("q.m1", "W-2")[0], get("q.m1", "W-3")[0], at("/hr/team/appraisals")[0], at(f"/hr/perf/appraisals/{rid['W-2']}/sheet")[0],
               at(f"/hr/perf/appraisals/{rid['W-3']}/sheet")[0]) == (200, 404, 200, 200, 404))
        check("and nothing else of HR", all(at(u)[0] == 302 and "/hr" not in at(u)[1] for u in ("/hr/employees", "/hr/perf/cycles", "/hr/perf/cards", "/hr/directory", "/hr/me")))
        from app.routes.main import visible_nav_for
        menu = lambda un: [it[0] for sec in visible_nav_for(U(un)) for it in sec["items"]]
        check("its menu gains the team's appraisals and nothing else", ("hrm_team_appraisals" in menu("q.m1"), "hrm_team_appraisals" in menu("q.plain"),
              set(menu("q.m1")) - set(menu("q.plain"))) == (True, False, {"hrm_team_appraisals"}), (menu("q.m1"), menu("q.plain")))
        side = lambda cl, u: cl.get(u).get_data(as_text=True).split('data-navkey="hrm_team_appraisals"')[0].rsplit("<a ", 1)[-1]
        check("the entry can be seen in the menu, and the home page is the team list while somebody waits for marks",
              ("nav-quiet" in side(desk, "/profile"), at("/")[1], at("/", client("q.plain"))[1]) == (False, "/hr/team/appraisals", "/module/itsm"),
              (side(desk, "/profile"), at("/"), at("/", client("q.plain"))))
        check("a locked account without a team opens nothing", (get("q.plain", "W-2")[0], at("/hr/team/appraisals", client("q.plain"))[0]) == (404, 403))
        desk.post("/hr/rate/W-2", data=form(*[3] * 11, rid=rid["W-2"], op="save"))
        check("and it can save marks", sql("SELECT COUNT(*) AS n FROM hrm_appr_scores WHERE review_id=? AND manager_rating=3", rid["W-2"])[0]["n"] == 11)
        sql("UPDATE hrm_appr_scores SET manager_rating=NULL WHERE review_id=?", rid["W-2"])

        # the first day: signs in with the employee code from the paper, chooses a password, is back on the card that was scanned
        from werkzeug.security import generate_password_hash
        from app.accounts.services import find_login_user
        sql("UPDATE users SET must_change_password=1, password_hash=? WHERE username='q.m1'", generate_password_hash("start-2345"))
        first = at("/hr/rate/W-2"), at("/profile")
        r = desk.post("/profile/password", data={"_csrf": "tok", "current_password": "start-2345", "new_password": "mine-2345", "confirm_password": "mine-2345"})
        check("after the forced password change the scanned card opens by itself",
              (first[0][1], first[1][0], r.headers["Location"], at("/hr/rate/W-2")[0]) == ("/profile", 200, "/hr/rate/W-2", 200), (first, r.headers))
        sql("UPDATE users SET must_change_password=1 WHERE username='q.m1'")
        change = lambda a, b: desk.post("/profile/password", data={"_csrf": "tok", "current_password": a, "new_password": b, "confirm_password": b}).headers["Location"]
        check("signed in without a card: on to the work the first time, back to the profile later",
              (change("mine-2345", "mine-3456"), change("mine-3456", "mine-4567")) == ("/", "/profile"))
        sql("UPDATE users SET username='90017' WHERE username='q.m1'")
        sql("UPDATE users SET employee_id='90017' WHERE username='q.od'")
        who = lambda x: (find_login_user(x) or {"id": None})["id"]
        check("a code signs in its own account though somebody typed it as theirs, in Arabic digits too; an empty name finds nobody",
              (who("90017"), who("٩٠٠١٧"), who(" ")) == (uid["q.m1"], uid["q.m1"], None))
        sql("UPDATE users SET username='q.m1', session_epoch=0 WHERE username='90017'")
        sql("UPDATE users SET role='normal_user' WHERE username IN ('q.m1','q.plain')")

        # ---- filling it -----------------------------------------------------------------
        sql("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, unpaid_leave_days, penalties_days, "
            "late_minutes) VALUES (?,?,'20','1.5','0','2',30)", emp["W-2"], "2026-03")
        sql("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, unpaid_leave_days, penalties_days, "
            "late_minutes) VALUES (?,?,'20','2','1','0',12)", emp["W-2"], "2026-04")
        sql("INSERT INTO hrm_att_month_totals (employee_id, period, absent_days, late_minutes) VALUES (?,'2025-12','9',99)", emp["W-2"])
        conn = get_db()
        facts = P._year_facts(conn, rv("W-2"))
        conn.close()
        check("the four boxes: attendance of the cycle's months only; nothing on record is a dash", facts == [
            ("warnings", "—"), ("absent", "3.5"), ("penalties", "—"), ("leave", ("0", "1"))], facts)
        conn = get_db()
        bare = dict(P._year_facts(conn, dict(rv("W-2"), period_from="2024-01-01", period_to="2024-12-31")))["leave"]
        conn.close()
        check("no attendance and no leave on record: leave is a dash, not 'took none'", bare == ("—", "—"), bare)
        for y, code, kind, day, st, appeal in (("ER-1", "written_warning", "x", "2026-05-02", "closed", None), ("ER-2", "written_warning", "x", "2025-05-02", "closed", None),
                                               ("ER-3", "written_warning", "x", "2026-05-03", "closed", "upheld"), ("ER-4", "written_warning", "x", "2026-05-04", "decided", None),
                                               ("ER-5", "suspension", "x", "2026-06-01", "closed", None), ("ER-6", "caution", "x", "2026-06-02", "closed", None)):
            sql("INSERT INTO hrm_er_cases (ref, case_type, employee_id, status, outcome_code, decided_at, appeal_outcome) VALUES (?,?,?,?,?,?,?)", y, kind, emp["W-2"], st, code, day + " 10:00:00", appeal)
        sql("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, status) VALUES (?,'2026-04','manual','2','approved'), (?,'2026-04','manual','1','rejected'), "
            "(?,'2026-04','executed','2','approved')", *[emp["W-2"]] * 3)
        for kind, days, day, ref in (("grant", "21", "2026-01-01", "g"), ("taken", "-3", "2026-03-02", "a"), ("taken", "-2", "2026-04-02", "b"), ("adjust", "2", "2026-04-02", "b" + REVERSE),
                                     ("taken", "-1", "2025-12-30", "c"), ("payout", "-4", "2026-05-01", "d")):
            sql("INSERT INTO hrm_leave_ledger (employee_id, leave_type, year, entry_kind, days, entry_date, ref) VALUES (?,'annual',2026,?,?,?,?)", emp["W-2"], kind, days, day, ref)
        # ER-5 also reached payroll: once by its number, typed there, once sent by HR for next January
        sql("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, status, doc_ref) VALUES (?,'2026-06','manual','1','approved','ER-5')", emp["W-2"])
        sent = sql("INSERT INTO hrm_penalty_ledger (employee_id, period, kind, days, status) VALUES (?,'2027-01','manual','1','approved')", emp["W-2"])
        sql("UPDATE hrm_er_cases SET penalty_id=? WHERE ref='ER-5'", sent)
        ask = sql("INSERT INTO hrm_time_requests (employee_id, kind, leave_type, status) VALUES (?,'leave','annual','pending')", emp["W-2"])
        sql("INSERT INTO hrm_leave_ledger (employee_id, leave_type, year, entry_kind, days, entry_date, ref) VALUES (?,'annual',2026,'taken','-4','2026-12-28',?)", emp["W-2"], f"treq:{ask}")
        conn = get_db()
        facts = dict(P._year_facts(conn, rv("W-2")))
        year = lambda a, b, on="2026-12-20 09:00:00": dict(P._year_facts(conn, dict(rv("W-2"), period_from=a, period_to=b, launched_at=on)))
        got = [year(a, b, *on)["absent"] for a, b, *on in ((None, None), (None, "2026-03-31"), ("2025-12-01", None), (None, None, "2026-11-30 09:00:00"))]
        late = year("2027-01-01", "2027-12-31")["penalties"]
        sql("UPDATE hrm_time_requests SET status='approved' WHERE id=?", ask)
        granted = dict(P._year_facts(conn, rv("W-2")))["leave"]
        sql("DELETE FROM hrm_leave_ledger WHERE ref=?", f"treq:{ask}")
        conn.close()
        check("a cycle without its dates covers 12 months, no more: up to its launch, up to its end, from its start", got == ["3.5", "10.5", "12.5", "12.5"], got)
        check("leave waiting for approval is not leave taken; approved it is", granted == ("7", "1"), granted)
        check("a sanction counts once, in the year it was decided, sent to payroll or not", late == "—", late)
        check("final warnings, penalties and leave taken of those months; not one overturned, still open, refused or cancelled",
              (facts["warnings"], facts["penalties"], facts["leave"]) == (1, 2, ("3", "1")), facts)
        check("and it is on the form", "<bdi>3.5</bdi>" in get("q.m1", "W-2")[1] and re.findall(r"<small>.*?<bdi>([^<]*)</bdi>", get("q.m1", "W-2")[1]) == ["3", "1"])
        m1 = client("q.m1")
        r = m1.post("/hr/rate/W-2", data=form(5, 4, rid=str(rid["W-2"]), op="save", **{f"cn_{crit[0]}": "Two machines"}))
        got = rv("W-2")
        check("a draft is kept and still opens", got["status"] == "manager_review" and got["scores"][0]["manager_rating"] == 5
              and got["scores"][0]["note"] == "Two machines" and ">Two machines</textarea>" in get("q.m1", "W-2")[1])
        # what the form offers instead of typing: ready words, the boxes nothing is on record for, one press to sign
        bare = get("q.m1", "W 1/A")[1]
        lists = [re.findall(r"<option>([^<]*)</option>", x.split("</select>")[0]) for x in bare.split("<select ")[1:] if "data-to=" in x.split(">")[0]]
        check("strengths and what to improve: 12 plain choices each, in the form's two languages, and a box to write in", [len(x) for x in lists] == [12, 12]
              and lists[0][5] == "التعاون مع الزملاء · İş arkadaşlarıyla iş birliği" and bare.count('placeholder="أو اكتب هنا · veya buraya yazın"') == 2, lists)
        # the four boxes are nobody's to type in: the system's records, or HR's file for the cycle
        boxes = lambda code="W 1/A": {f: typed or rec for _k, v in P.sheet(rv(code), U("q.m1"))["facts"] for f, rec, typed in v}
        m1.post(url["W 1/A"], data=form(5, rid=str(rid["W 1/A"]), op="save", f_warnings="2", f_absent="0"))
        check("the boxes are locked: no field on the page, and what is sent for one is not kept", 'name="f_' not in bare and rv("W 1/A")["facts_json"] == "{}" and set(boxes().values()) == {"—"}, boxes())
        sql("UPDATE hrm_appr_reviews SET facts_json=? WHERE id=?", '{"warnings": "2", "absent": "<b>5", "penalties": "8"}', rid["W 1/A"])
        m1.post(url["W 1/A"], data=form(5, rid=str(rid["W 1/A"]), op="save"))
        page = get("q.m1", "W 1/A")[1]
        check("what a rater typed before they were locked stays, as text, while nothing is on record", (boxes()["warnings"], boxes()["absent"]) == ("2", "<b>5") and "<bdi>&lt;b&gt;5</bdi>" in page, boxes())
        TITLES = ["Code", "Name", "انذارات\xa0 ", "غياب بدون اذن", "جزاءات", "اجازات سنويه / اجازات بالخصم"]

        def facts_file(rows, heads=TITLES, un="q.od", far=False):
            """HR's sheet sent on the cycle's page -> (what the next page says, codes left out)."""
            wb = openpyxl.Workbook()
            wb.active.append(heads)
            for r in rows:
                wb.active.append(r)
            if far:
                wb.active.cell(2, 16000).font = openpyxl.styles.Font(bold=True)
            b = io.BytesIO()
            wb.save(b)
            r = client(un).post(f"/hr/perf/cycles/{cid}/facts", data={"_csrf": "tok", "file": (io.BytesIO(b.getvalue()), "boxes.xlsx")}, content_type="multipart/form-data", follow_redirects=True)
            page = r.get_data(as_text=True)
            return r.status_code, re.findall(r'"(hrm\.perf\.(?:msg|err)\.[a-z_]+)"', page.split("TC_FLASH")[1].split("</script>")[0]), re.findall(r'boxes_left.*?<bdi>([^<]*)</bdi>', page)
        got = facts_file([["W 1/A", "x", 1, 3, 0, 7], ["W-2", "x", 0, 0, 2, 12.5000000001], ["NOBODY", "x", 1, 1, 1, 1], ["W-3", "x", "many", 1, 1, 1],
                          ["W-4", "x", 1, 1, 1, 1], ["W-4", "x", 0, 0, 0, 0], [None] * 6], far=True)
        check("HR's own file, as it is: on the forms, and the rows it could not take are named", got == (200, ["hrm.perf.msg.facts"], ["NOBODY, W-3, W-4"]) and "leave_annual" in boxes("W-4")
              and boxes() == {"warnings": "1", "absent": "3", "penalties": "0", "leave": "7"} and boxes("W-2") == {"warnings": "0", "absent": "0", "penalties": "2", "leave": "12.5"}, (got, boxes(), boxes("W-2")))
        page = get("q.m1", "W 1/A")[1]
        check("... in the supervisor's form as four plain numbers, over what was typed or recorded", re.findall(r"<bdi>([^<]*)</bdi>", page.split('class="sh-facts"')[1].split("</dl>")[0]) == ["1", "3", "0", "7"])
        sql("UPDATE hrm_appr_reviews SET signed_at='2026-12-30' WHERE id=?", rid["W-2"])
        got = facts_file([["W 1/A", "x", 1, 4, None, 7], ["W-2", "x", 9, 9, 9, 9]])
        sql("UPDATE hrm_appr_reviews SET signed_at=NULL WHERE id=?", rid["W-2"])
        check("sent again: the newest numbers, an empty cell is a dash whatever was typed, and a form HR signed keeps its own", boxes() == {"warnings": "1", "absent": "4", "penalties": "—", "leave": "7"} and boxes("W-2")["warnings"] == "0", (boxes(), boxes("W-2")))
        check("a file without one of the titles, or with one twice, a file that is no file, a supervisor: refused, nothing changed", facts_file([["W 1/A", "x", 5, 5, 5]], TITLES[:5])[1] == ["hrm.perf.err.facts_columns"]
              and all(facts_file([["W 1/A", "x", 5, 5, 5, 5, "W-2"]], TITLES + [x])[1] == ["hrm.perf.err.facts_columns"] for x in ("Code", "كود الموظف"))
              and P.load_facts(cid, "x.xlsx", b"no", U("q.od")) == (False, "hrm.perf.err.facts_file") and P.load_facts(cid, "x.xlsx", b"no", U("q.m1")) == (False, "hrm.perf.err.forbidden") and boxes()["absent"] == "4")
        sql("UPDATE users SET scope_department='Elsewhere' WHERE username='q.od'")
        check("HR limited to another department cannot change these people's numbers; a file nobody was taken from says so", facts_file([["W 1/A", "x", 5, 5, 5, 5]])[1] == ["hrm.perf.err.facts_none"] and boxes()["absent"] == "4")
        sql("UPDATE users SET scope_department=NULL WHERE username='q.od'")
        b, cut = io.BytesIO(), io.BytesIO()
        openpyxl.Workbook().save(b)
        with zipfile.ZipFile(b) as z, zipfile.ZipFile(cut, "w") as y:
            for n in z.namelist():
                y.writestr(n, z.read(n)[:-60] if n.endswith("sheet1.xml") else z.read(n))
        check("a damaged workbook is refused, not an error page", P.load_facts(cid, "x.xlsx", cut.getvalue(), U("q.od")) == (False, "hrm.perf.err.facts_file"))
        sql("DELETE FROM hrm_appr_facts")
        sql("UPDATE hrm_appr_scores SET manager_rating=NULL WHERE review_id=?", rid["W 1/A"])
        sql("UPDATE hrm_appr_reviews SET score=NULL, manager_user_id=NULL WHERE id=?", rid["W 1/A"])
        r = m1.post("/hr/rate/W-2", data=form(*[4] * 11, rid=str(rid["W-2"]), manager_comment="Kept", sign=""), follow_redirects=True)
        check("not signed: not sent, nothing lost, and the page says what to press", rv("W-2")["status"] == "manager_review" and rv("W-2")["manager_comment"] == "Kept"
              and rv("W-2")["scores"][10]["manager_rating"] == 4 and "hrm.perf.err.sign_first" in r.get_data(as_text=True))
        line = lambda page: page.split('class="sh-sign"')[1]
        page = line(get("q.m1", "W-2")[1])
        check("the sign button waits on the supervisor's line with their name and signature", page.count('name="sign"') == 1 and page.index("توقيع المشرف المباشر") < page.index('name="sign"')
              < page.index("data:image/png") < page.index("توقيع المدير المباشر"))
        sql("UPDATE hrm_appr_scores SET manager_rating=NULL WHERE review_id=?", rid["W-2"])
        m1.post("/hr/rate/W-2", data=form(5, 4, rid=str(rid["W-2"])))
        check("a form with marks missing is refused and keeps what was marked", rv("W-2")["status"] == "manager_review"
              and rv("W-2")["scores"][1]["manager_rating"] == 4)
        check("without the security token nothing is sent", m1.post("/hr/rate/W-2", data={"rid": rid["W-2"]}).status_code in (302, 400, 403)
              and rv("W-2")["scores"][0]["manager_rating"] == 5)
        marks = (4, 5, 3, 4, 4, 2, 3, 4, 4, 5, 5)
        r = m1.post("/hr/rate/W-2", data=form(*marks, rid=str(rid["W-2"]), manager_comment="Fast", improve="Safety"))
        got = rv("W-2")
        # 20x4 + 15x5 + 15x3 + 10x4 + 5x4 + 5x2 + 10x3 + 5x4 + 5x4 + 5x5 + 5x5 = 390 -> 3.90 of 5 = 78%
        check("sent: score by the form's weights, 3.90 = 78%", r.status_code == 302 and got["status"] == "calibration"
              and got["score"] == "3.90" and P.percent(got) == 78 and got["improve"] == "Safety" and not got["training_needs"], (got["status"], got["score"]))
        page = get("q.m1", "W-2")[1]
        check("the card then shows the result and who is left, not the form", "78%" in page and 'type="radio"' not in page
              and "Demo W 1/A" in page and "Demo W-3" not in page)
        m1.post("/hr/rate/W-2", data=form(*[1] * 11, rid=str(rid["W-2"])))
        check("a second send changes nothing", rv("W-2")["score"] == "3.90")
        some = lambda ws, ms, **kw: dict({"scale_json": None, "goals": [], "scores": [{"weight": w, "manager_rating": x} for w, x in zip(ws, ms)]}, **kw)
        got = [P.percent(some(("12.5", "37.5", "50"), (3, 4, 5), score="4.38")), P.percent(some(("50", "50"), (3, None), score="3.00")),
               P.percent(some(("100",), (4,), goals_weight="60", goals=[{"weight": "100", "manager_rating": 3}], score="3.40")), P.percent({"score": "3.90", "scale_json": None}),
               P.percent(some(("100",), (4,), goals_weight="60", goals=[{"weight": "50", "manager_rating": 4}], score="4.00"))]
        check("the % is the sum of the form's own totals; from the score where the marks are not all there, or a draft's goals are not 100% yet", [str(x) for x in got] == ["87.5", "60.0", "68.0", "78.0", "80.0"], got)
        for un, c in (("q.plain", "W 1/A"), ("q.m1", "W-3"), ("q.far", "W 1/A"), ("q.w4", "W-4")):
            client(un).post(url.get(c, f"/hr/rate/{c}"), data=form(*[5] * 11, rid=str(rid[c])))
            check(f"{un} cannot send {c}", rv(c)["score"] is None and not any(s["manager_rating"] for s in rv(c)["scores"]))
        conn = get_db()
        own = P.view_for(P.get_review(conn, rid["W-2"]), "self")
        conn.close()
        check("before HR signs, the worker sees no mark and no note", not any(s["note"] or s["manager_rating"] for s in own["scores"]))
        check("the manager's full page shows the note and the %", all(x in client("q.m1").get(
            f"/hr/perf/appraisals/{rid['W-2']}").get_data(as_text=True) for x in ("Two machines", "78%")))
        paper = lambda un, c="W-2": client(un).get(f"/hr/perf/appraisals/{rid[c]}/sheet")
        done = paper("q.m1").get_data(as_text=True)
        check("the filled paper form: 54% for the work, 24% for conduct, 78% in all, nothing to press but print", re.findall(r"<bdi data-(?:pts|all)>([^<]*)<", done) == ["54%", "24%", "78%"]
              and all(x in done for x in ("Two machines", "Fast", "Safety")) and 'type="radio"' not in done, re.findall(r"<bdi data-(?:pts|all)>([^<]*)<", done))
        check("nobody else opens it", [paper(un).status_code for un in ("q.plain", "q.far", "q.m2")] == [404] * 3)
        blank = paper("q.w4", "W-4").get_data(as_text=True)
        check("the worker opens their own; before HR signs it has no mark", re.findall(r"<bdi data-(?:pts|all)>([^<]*)<", blank) == ["—"] * 3, blank[:200])

        ok, _e = P.calibrate(rid["W-2"], {"calibration_note": "Look at quality again"}, U("q.od"), "reject")
        page = get("q.m1", "W-2")[1]
        check("HR's reason for sending it back is on the card, with the marks kept", ok and "Look at quality again" in page and page.count(" checked>") == 11
              and "Look at quality again" not in str(P.view_for(rv("W-2"), "self")))
        m1.post("/hr/rate/W-2", data=form(*marks, rid=str(rid["W-2"]), improve="Safety"))
        check("Enter in a note saves a draft: the first button of the form is the draft", page.index('value="save"') < page.index("hrm.perf.rate.submit"))
        check("an HR desk is told what is still waiting for it", P.to_rate(U("q.od"))[1] == 1 and "Demo W-3" in client("q.od").get("/hr/rate/W-2").get_data(as_text=True))

        # ---- the manager changed, or got an account, after the launch ------------------------
        check("no account at launch: the step waits at the HR desk", get("q.od", "W-3")[1].count('type="radio"') == 55)
        link("q.m2", "QM-2")
        check("once the manager has an account the card opens for them", get("q.m2", "W-3")[1].count('type="radio"') == 55
              and any(r["my_step"] for r in P.team_reviews(U("q.m2"))))
        link("q.m3", "QM-3")
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id IN (?,?)", emp["QM-3"], emp["W-3"], emp["W 1/A"])
        check("a new manager gets both: the desk's and the one of the manager before", all(
            get("q.m3", c)[1].count('type="radio"') == 55 for c in ("W-3", "W 1/A")))
        check("the manager before may no longer take the desk's one", get("q.m2", "W-3")[1].count('type="radio"') == 0)
        client("q.m3").post(url["W 1/A"], data=form(*[3] * 11, rid=str(rid["W 1/A"])))
        got = rv("W 1/A")
        check("sent by the new manager, in their name", got["status"] == "calibration" and got["manager_user_id"] == uid["q.m3"]
              and got["manager_employee_id"] == emp["QM-3"] and any(h["action"] == "reassign" for h in wf.history(got["wf_instance_id"])),
              (got["status"], got["manager_user_id"]))
        old = client("q.m1").get(url["W 1/A"])
        check("the manager before no longer opens the card or the review the new manager wrote", old.status_code == 404 and
              client("q.m1").get(f"/hr/perf/appraisals/{rid['W 1/A']}").status_code == 404)

        def step(code):
            return sql("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", rv(code)["wf_instance_id"])[0]
        from app.hrm.admin import services as AD
        err = AD.move_task(U("q.hrm"), step("W-3")["id"], "q.od", "HR rates this one")
        check("a review HR moved to somebody by name is not taken back", err is None and "hrm.perf.rate.other" in get("q.m3", "W-3")[1]
              and P.manager_submit(rid["W-3"], form(*[3] * 11), U("q.m3"))[1] == "hrm.perf.err.not_your_step", err)
        from app.hrm import schema as HS
        other = sql("SELECT id FROM hrm_wf_tasks WHERE status='open' AND id!=? AND assignee_user_id IS NOT NULL", step("W-3")["id"])[0]["id"]
        sql("INSERT INTO hrm_wf_log (instance_id, task_id, action, actor) SELECT instance_id, id, 'reassign', 'q.hrm' FROM hrm_wf_tasks WHERE id=?", other)
        done = sql("SELECT id FROM hrm_wf_tasks WHERE status='done' AND assignee_user_id=?", uid["q.m3"])[0]["id"]
        sql("INSERT INTO audit_logs (username, action, detail) VALUES ('q.hrm', 'hrm_adm_task_move', ?)", f"task {done} p7a_appraisal/manager_review: q.m1 -> q.m3: a relative -> of: q.m1")
        sql("ALTER TABLE hrm_wf_tasks DROP COLUMN named_by")
        conn = get_db()
        HS.create_and_seed(conn)
        conn.close()
        check("a step handed over before this version stays where it is after the update; one moved automatically does not", step("W-3")["named_by"] == "q.hrm" and
              "hrm.perf.rate.other" in get("q.m3", "W-3")[1] and not sql("SELECT named_by FROM hrm_wf_tasks WHERE id=?", other)[0]["named_by"])
        check("... nor is a finished one forgotten, for when it is sent back", sql("SELECT named_by FROM hrm_wf_tasks WHERE id=?", done)[0]["named_by"] == "q.hrm")
        sql("UPDATE hrm_wf_tasks SET named_by=NULL WHERE id=?", done)
        check("... and that person gets the form", get("q.od", "W-3")[1].count('type="radio"') == 55)
        conn = get_db()
        wf.reassign_tasks(conn, uid["q.od"], "account switched off", "system", to_user_id=uid["q.m2"])
        conn.commit()
        conn.close()
        check("when that person goes, the step follows the file again: the manager now, not whoever got it automatically",
              get("q.m3", "W-3")[1].count('type="radio"') == 55 and step("W-3")["assignee_user_id"] == uid["q.m3"] and
              get("q.m2", "W-3")[1].count('type="radio"') == 0)
        # HR changes the file: the next scheduler pass moves the step and tells the new manager; nobody has to open a page
        inbox = lambda un: [t for t in wf.pending_for(U(un)) if t["process_key"] == P.PROCESS and t["instance_id"] == rv("W-3")["wf_instance_id"]]
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-2"], emp["W-3"])
        sql("DELETE FROM notifications")
        P.follow_file()
        bells = [b["target_user"] for b in sql("SELECT target_user FROM notifications")]
        check("the file changed: the step and its bell reach the new manager without a scan", inbox("q.m2") and not inbox("q.m3") and bells == ["q.m2"], bells)
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-3"], emp["W-3"])
        moves = lambda: sql("SELECT COUNT(*) AS n FROM hrm_wf_log WHERE action='reassign'")[0]["n"]
        n = [moves(), P.follow_file(), moves(), P.follow_file(), moves()][::2]
        check("... once, and the review knows its manager", n == [n[0], n[0] + 1, n[0] + 1] and rv("W-3")["manager_employee_id"] == emp["QM-3"], n)
        read = lambda un: client(un).get(f"/hr/perf/appraisals/{rid['W-3']}").status_code
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["W-2"], emp["W-3"])
        P.follow_file()
        check("a new manager without an account: the step goes to HR, and the manager before is out", (step("W-3")["assignee_user_id"], step("W-3")["assignee_role"]) ==
              (None, "hr_od") and get("q.m3", "W-3")[0] == read("q.m3") == 404 and get("q.od", "W-3")[1].count('type="radio"') == 55, dict(step("W-3")))
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-3"], emp["W-3"])
        P.follow_file()
        check("... and back when the file names one with an account", step("W-3")["assignee_user_id"] == uid["q.m3"] and read("q.m3") == 200)
        conn = get_db()                     # the team moved to q.m2, and HR corrected the file before the next pass
        wf.reassign_tasks(conn, uid["q.m3"], "transfer", "q.hrm", to_user_id=uid["q.m2"], employee_id=emp["W-3"])
        conn.commit()
        conn.close()
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["W-2"], emp["W-3"])
        P.follow_file()
        check("a manager in between keeps nothing either", (step("W-3")["assignee_user_id"], step("W-3")["assignee_role"]) == (None, "hr_od") and
              get("q.m2", "W-3")[0] == 404)
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-3"], emp["W-3"])
        P.follow_file()
        day = "2020-01-01", "2099-01-01"
        sql("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active) VALUES (?,?,?,?,1)", uid["q.m3"], uid["q.plain"], *day)
        r = client("q.plain").post("/hr/rate/W-3", data=form(*[4] * 11, rid=str(rid["W-3"])))
        check("a substitute rates, and is not sent to a page that says the worker is not theirs", rv("W-3")["status"] == "calibration" and
              r.location.endswith("/hr/approvals"), (rv("W-3")["status"], r.location))
        # HR names somebody for the correction; then the worker changes manager; then HR sends it back again
        sql("UPDATE hrm_delegations SET active=0")
        P.calibrate(rid["W-3"], {"calibration_note": "again"}, U("q.od"), "reject")
        AD.move_task(U("q.hrm"), step("W-3")["id"], "q.m2", "knows the work")
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-1"], emp["W-3"])
        P.follow_file()
        page = client("q.m3").get(f"/hr/perf/appraisals/{rid['W-3']}").status_code
        check("a named step stays, and the manager before may not read it", step("W-3")["assignee_user_id"] == uid["q.m2"] and page == 404 and
              rv("W-3")["manager_employee_id"] == emp["QM-1"], page)
        act = P._act                            # a second person's marks land between this one's marks and closing the step
        P._act = lambda *a, **k: (sql("UPDATE hrm_appr_reviews SET manager_user_id=? WHERE id=?", uid["q.plain"], rid["W-3"]), act(*a, **k))[1]
        try:
            got = P.manager_submit(rid["W-3"], form(*[2] * 11), U("q.m2"))
        finally:
            P._act = act
        check("nobody signs for marks somebody else stored", got[1] == "hrm.perf.err.not_your_step" and rv("W-3")["status"] == "manager_review", got)
        ok, _e = P.manager_submit(rid["W-3"], form(*[2] * 11), U("q.m2"))
        sql("DELETE FROM notifications")
        P.calibrate(rid["W-3"], {"calibration_note": "attendance?"}, U("q.od"), "reject")
        bells = [b["target_user"] for b in sql("SELECT target_user FROM notifications WHERE ext_key LIKE 'hrm:task:%'")]
        check("sent back: to the person HR had named, not to the manager they were chosen over", ok and step("W-3")["assignee_user_id"] == uid["q.m2"] and
              step("W-3")["named_by"] == "q.hrm" and "attendance?" in get("q.m2", "W-3")[1] and "attendance?" not in get("q.m1", "W-3")[1] and bells == ["q.m2"], (_e, bells))
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-3"], emp["W-3"])
        real = P._task                          # somebody else's form lands between this one's check and its first write
        P._task = lambda u, v, s: (real(u, v, s), sql("UPDATE hrm_appr_reviews SET status='calibration', score='5.00' WHERE id=?", v["id"]))[0]
        sql("UPDATE hrm_appr_reviews SET status='manager_review' WHERE id=?", rid["W-4"])
        sql("UPDATE hrm_wf_tasks SET step_key='manager_review', assignee_user_id=? WHERE instance_id=? AND status='open'", uid["q.m1"],
            rv("W-4")["wf_instance_id"])
        try:
            got = P.manager_submit(rid["W-4"], form(*[1] * 11), U("q.m1"))
        finally:
            P._task = real
        check("a form sent a moment after somebody else's never overwrites theirs", got[1] == "hrm.perf.err.not_your_step" and
              rv("W-4")["score"] == "5.00" and not any(s["manager_rating"] for s in rv("W-4")["scores"]), got)

        # ---- next year's cycle beside the old one ----------------------------------------
        nxt = sql("INSERT INTO hrm_appr_cycles (ref, name, status, template_id, scale_json, manager_due, self_review) SELECT 'N', 'Year 2027', 'open', "
                  "template_id, scale_json, '2028-01-15', 1 FROM hrm_appr_cycles WHERE id=?", cid)
        for c, st in (("W-2", "manager_review"), ("W-4", "self_review")):
            sql("INSERT INTO hrm_appr_reviews (cycle_id, employee_id, manager_employee_id, status) VALUES (?,?,?,?)", nxt, emp[c], emp["QM-1"], st)
        check("with two cycles open, this year's waiting review is shown, not last year's result", "hrm.perf.rate.unstarted" in get("q.m1", "W-2")[1]
              and "78%" not in get("q.m1", "W-2")[1])
        mine = sql("SELECT id FROM hrm_appr_reviews WHERE cycle_id=? AND employee_id=?", nxt, emp["W-4"])[0]["id"]
        check("the worker's own card opens the one that waits for them", client("q.w4").get("/hr/rate/W-4").location.endswith(f"/appraisal/{mine}"))

        # ---- a new joiner's onboarding targets stay out of a form without goals ----------------
        sql("INSERT INTO hrm_onb_plans (employee_id, kpis, start_date, status) VALUES (?,'Learn the line\nNo absence','2026-05-01','active')", emp["W-1x"])
        cy = sql("SELECT * FROM hrm_appr_cycles WHERE id=?", cid)[0]
        conn = get_db()
        P._add_reviews(conn, cy, tpl["criteria"], sql("SELECT * FROM prob_employees WHERE id=?", emp["W-1x"]), "2026-06-01")
        conn.commit()
        conn.close()
        check("the worker form asks for its 11 marks only", not sql("SELECT 1 AS x FROM hrm_appr_goals") and
              len(sql("SELECT s.id FROM hrm_appr_scores s JOIN hrm_appr_reviews r ON r.id=s.review_id WHERE r.employee_id=?", emp["W-1x"])) == 11)

        # ---- the cards ------------------------------------------------------------------
        def sheet(un, qs=""):
            r = client(un).get("/hr/perf/cards" + qs)
            page = r.get_data(as_text=True)
            return r.status_code, page.count("<svg") - page.count('<svg class='), set(re.findall(r"<b><bdi>([^<]+)</bdi></b>", page))

        check("HR prints everybody in scope", sheet("q.od")[0] == 200 and set(rid) <= sheet("q.od")[2])
        check("one manager's people", sheet("q.od", "?manager=QM-3")[2] == {"W-3", "W 1/A"}, sheet("q.od", "?manager=QM-3"))
        check("a manager prints only their own team, whatever the address says",
              sheet("q.m1", f"?manager=QM-3&dept={dept}")[2] == set() and sheet("q.m1")[2] == {"W-2", "W-4"}, sheet("q.m1"))
        check("HR of another department: none of these", not sheet("q.far")[2] & set(rid))
        check("neither HR nor a manager: no page", sheet("q.plain")[0] == 404)
        seen = []
        import qrcode
        real = qrcode.make
        qrcode.make = lambda data, **kw: (seen.append(data), real(data, **kw))[1]
        try:
            client("q.od").get("/hr/perf/cards?q=W 1/A")
        finally:
            qrcode.make = real
        check("the code holds the full address of the card", seen == ["http://localhost/hr/rate/W%201/A"], seen)

        # ---- a factory-wide launch goes on by itself ---------------------------------------
        ok, big = P.cycle_save(MultiDict({"name": "All", "template_id": str(tpl["id"]), "scale_max": "5", "dept_id": str(dept)}), U("q.od"))
        P.START_BATCH, was, od = 2, P.START_BATCH, client("q.od")
        try:
            r = od.post(f"/hr/perf/cycles/{big}/launch", data={"_csrf": "tok"})
            page = od.get(r.location).get_data(as_text=True)
            check("after the launch the page starts the next batch itself", r.location.endswith("run=1") and 'getElementById("startRest").submit()' in page
                  and 'name="left" value="2"' in page, r.location)
            check("opened normally it does not", 'getElementById("startRest").submit()' not in od.get(f"/hr/perf/cycles/{big}").get_data(as_text=True))
            P.START_BATCH = 1
            r = od.post(f"/hr/perf/cycles/{big}/start_missing", data={"_csrf": "tok", "left": "2"})
            stuck = od.post(f"/hr/perf/cycles/{big}/start_missing", data={"_csrf": "tok", "left": "0"})
            check("it goes on while some are left, and stops when done or not moving", r.location.endswith("run=1") and "run" not in stuck.location,
                  (r.location, stuck.location))
        finally:
            P.START_BATCH = was

        # ---- the page reloaded while a batch runs, or two HR users at once ------------------
        import threading
        sql("INSERT INTO hrm_appr_reviews (cycle_id, employee_id, status) SELECT ?, id, 'self_review' FROM prob_employees WHERE id NOT IN "
            "(SELECT employee_id FROM hrm_appr_reviews WHERE cycle_id=?)", big, big)
        before = sql("SELECT COUNT(*) AS n FROM hrm_wf_instances")[0]["n"]
        todo = sql("SELECT COUNT(*) AS n FROM hrm_appr_reviews WHERE cycle_id=? AND wf_instance_id IS NULL", big)[0]["n"]
        who, gate = U("q.od"), threading.Barrier(2)

        def go():
            with app.app_context():
                gate.wait()
                P.start_missing(big, who)
        both = [threading.Thread(target=go) for _i in range(2)]
        [x.start() for x in both]
        [x.join() for x in both]
        after = sql("SELECT COUNT(*) AS n FROM hrm_wf_instances")[0]["n"]
        check("two starts at once open one case for each worker", todo >= 4 and after - before == todo and not sql(
            "SELECT 1 AS x FROM hrm_appr_reviews WHERE cycle_id=? AND wf_instance_id IS NULL", big), (todo, after - before))

        # ---- HR confirms, then signs, a whole department together ----------------------------
        d2 = sql("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES ('BK','Bulk Line','خط','Hat',1)")
        marks = {"B-1": [5] * 11, "B-2": [4] * 11, "B-3": [4] * 10 + [3], "B-4": [4] * 11, "B-5": [3] * 11, "B-6": [2] * 11, "B-7": [4] * 11}
        for code in ("HR-OD", *marks):
            emp[code] = sql("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, active, is_deleted, hire_date, manager_employee_id) "
                            "VALUES (?,?,'Bulk',?,1,0,'2024-01-05',?)", code, "Demo " + code, d2 if code in marks else None, emp["QM-1"])
        link("q.od", "HR-OD")
        ok, bc = P.cycle_save(MultiDict({"name": "Bulk", "template_id": str(tpl["id"]), "scale_max": "5", "dept_id": str(d2)}), U("q.od"))
        check("the department's cycle is launched", P.launch(bc, U("q.od")) == (True, 7))
        rid.update({r["employee_code"]: r["id"] for r in sql("SELECT r.id, e.employee_code FROM hrm_appr_reviews r JOIN prob_employees e "
                                                             "ON e.id=r.employee_id WHERE r.cycle_id=?", bc)})
        rate = lambda code: m1.post(f"/hr/rate/{code}", data=form(*marks[code], rid=str(rid[code]), op="submit"))
        for code in marks:
            if code != "B-7":
                rate(code)
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["HR-OD"], emp["B-4"])       # now in the HR officer's own team
        path = f"/hr/perf/appraisals?cycle={bc}&status="
        cal, sig = path + "calibration", path + "pending_signoff"

        def fields(page):
            f = page.split('id="bulkGo"')[1].split("</form>")[0]
            return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', f), _csrf="tok")

        def flashed(cl, r):
            return cl.get(r.location).get_data(as_text=True).split("TC_FLASH = [")[1].split("];")[0]

        see = lambda un="q.od", **f: P.bulk(U(un), {"cycle": bc, "status": "calibration", **f})
        to = lambda b: {c: b["to"].get(rid[c]) for c in marks if rid[c] in b["to"]}
        check("without a merit plan the score is rounded: 79% is a 4", to(see()) == {"B-1": 5, "B-2": 4, "B-3": 4, "B-5": 3, "B-6": 2}, to(see()))
        plan = lambda *x: sql("INSERT INTO hrm_merit_plans (name, as_of, rules_json, created_by, created_at) VALUES ('P','2026-12-31',?,'x','2026-01-01')",
                              json.dumps({"rating_from": list(x)}))
        plan("40", "50", "80", "90")
        b = see()
        check("with one, its own limits: 79% is a 3", to(b) == {"B-1": 5, "B-2": 4, "B-3": 3, "B-5": 3, "B-6": 2} and b["counts"] == {5: 1, 4: 1, 3: 2, 2: 1, 1: 0}, b)
        check("the HR officer's own team is left for somebody else", b["others"] == 1 and "B-4" in to(see("q.hrm")))
        check("limits typed on the page win; typed wrong gives no ratings", to(see(from2="10", from3="20", from4="30", from5="75"))["B-3"] == 5 and
              see(from2="50", from3="40", from4="80", from5="90")["limits"] is None and see(from2="50")["limits"] is None and see(from2="x", from3="50", from4="80", from5="101")["limits"] is None)
        check("nothing to decide: another department's HR, a manager, a list of all cycles or another status",
              not see("q.far") and not see("q.m1") and not see(cycle="") and not see(status="shared") and client("q.m1").get(cal).status_code in (403, 404) and
              client("q.plain").post(cal, data={"_csrf": "tok", "note": "x"}).status_code in (403, 404) and 'id="bulkGo"' not in client("q.far").get(cal).get_data(as_text=True))
        page = od.get(cal).get_data(as_text=True)
        go = fields(page)
        check("the page shows each person's rating before anything is saved", "→</span> 3" in page and "getElementById('bulkGo')" in page and rv("B-3")["final_rating"] is None and go["from4"] == "80", go)
        r = od.post(cal, data=dict(go, note="  "))
        check("a note is required", r.status_code == 302 and "calibration_note" in flashed(od, r) and rv("B-1")["status"] == "calibration")
        late = str(sql("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", rv("B-6")["wf_instance_id"])[0]["id"])
        go["tasks"] = " ".join(x for x in go["tasks"].split() if x != late)      # B-6 reached the list after the page was opened
        plan("1", "2", "3", "4")                                                                                 # and a new merit plan appears
        rings = lambda: sql("SELECT COUNT(*) AS n FROM notifications n JOIN hrm_wf_tasks t ON n.ext_key='hrm:task:' || t.id || ':q.hrm' WHERE t.step_key='hr_signoff'")[0]["n"]
        rung, P.BULK_SECONDS, was = rings(), -1, P.BULK_SECONDS             # one review per request
        try:
            r, n = od.post(cal, data=dict(go, note="Checked together", rung="999999")), 1       # somebody else was rung about it before
            check("a long list goes on by itself, with the same note and limits", r.status_code == 200 and 'g.submit()' in r.get_data(as_text=True)
                  and "Checked together" in r.get_data(as_text=True) and dict(fields(r.get_data(as_text=True)), rung="") == dict(go, did="1")
                  and set(fields(r.get_data(as_text=True))["rung"].split()) == {"999999", str(uid["q.hrm"])}, fields(r.get_data(as_text=True)))
            while r.status_code == 200 and n < 9:
                r, n = od.post(cal, data=dict(fields(r.get_data(as_text=True)), note="Checked together")), n + 1
        finally:
            P.BULK_SECONDS = was
        got = {c: (rv(c)["status"], rv(c)["final_rating"]) for c in marks if c != "B-7"}
        check("everybody on the page is confirmed as shown; the late one and the officer's team wait", n == 4 and "did=4" in r.location and got == {
            "B-1": ("pending_signoff", 5), "B-2": ("pending_signoff", 4), "B-3": ("pending_signoff", 3), "B-5": ("pending_signoff", 3),
            "B-4": ("calibration", None), "B-6": ("calibration", None)}, (n, r.location, got))
        check("opened normally the page does not submit itself", 'g.submit()' not in od.get(r.location).get_data(as_text=True))
        check("the signer hears once, not once for each person, whoever else was rung", rings() == rung + 1, rings() - rung)
        check("each one is audited and keeps the note", len(sql("SELECT id FROM audit_logs WHERE action='hrm_perf_calibrate' AND (" + " OR ".join(
            ["detail LIKE ?"] * 4) + ")", *[f"review {rid[c]}:%" for c in ("B-1", "B-2", "B-3", "B-5")])) == 4 and rv("B-5")["calibration_note"] == "Checked together")
        r = od.post(cal, data=dict(go, note="Again"))
        check("the old page sent again changes nothing and says so", "bulk_none" in flashed(od, r) and rv("B-1")["calibration_note"] == "Checked together")

        hrm = client("q.hrm")
        P.calibrate(rid["B-4"], {"final_rating": "4", "calibration_note": "Alone"}, U("q.hrm"), "approve")
        check("who confirmed cannot sign: that one is not in their list", {rid[c] for c in ("B-1", "B-2", "B-3", "B-5")} == set(see("q.hrm", status="pending_signoff")["to"])
              and see("q.hrm", status="pending_signoff")["others"] == 1 and not see(status="pending_signoff"))
        P.signoff(rid["B-5"], U("q.hrm"), "reject", "Look again")
        check("what the signer sent back is opened alone", rid["B-5"] not in see()["to"] and see()["others"] == 1, see())
        sql("UPDATE hrm_appr_reviews SET final_rating=2, calibrated_by=?, calibrated_at='2026-01-02' WHERE id=?", uid["q.od"], rid["B-6"])
        check("a run cut off between the rating and the step leaves the review on the list", see()["to"].get(rid["B-6"]) == 5, see())
        check("the only HR manager is told where the signature would go", see("q.hrm")["alone"] and not see()["alone"])
        go = fields(hrm.get(sig).get_data(as_text=True))
        sql("UPDATE users SET sig_png=NULL WHERE username='q.hrm'")
        r = hrm.post(sig, data=go)
        check("no saved signature: nothing is shared", "signature_required" in flashed(hrm, r) and rv("B-1")["status"] == "pending_signoff")
        sql("UPDATE users SET sig_png='data:image/png;base64,AAAA' WHERE username='q.hrm'")
        r = hrm.post(sig, data=go)
        check("signed together: each is shared with its own signature reference", "did=3" in r.location and all(rv(c)["status"] == "shared" and rv(c)["signed_by"] == uid["q.hrm"]
              for c in ("B-1", "B-2", "B-3")) and rv("B-4")["status"] == "pending_signoff" and len({x["sig_ref"] for x in sql(
                  "SELECT sig_ref FROM hrm_wf_tasks WHERE step_key='hr_signoff' AND sig_ref IS NOT NULL AND instance_id IN (?,?,?)", *[rv(c)["wf_instance_id"] for c in ("B-1", "B-2", "B-3")])}) == 3)

        page = lambda un: client(un).get(f"/hr/perf/appraisals/{rid['B-1']}").get_data(as_text=True).split('name="witness_employee_id"')[-1].split("</select>")[0]
        sql("UPDATE users SET role='itsm_user' WHERE username='q.m1'")
        mate, far = f'value="{emp["B-2"]}"', f'value="{emp["QM-3"]}"'
        d1 = sql("SELECT dept_id FROM prob_employees WHERE id=?", emp["B-1"])[0]["dept_id"]
        check("a manager picks a witness from the worker's own department only; HR from everybody", d1 and (mate in page("q.m1"), far in page("q.m1"), far in page("q.hrm")) == (True, False, True),
              (d1, page("q.m1")[:300]))

        # ---- workers without an account: their manager signs for them together, or HR records what they signed on paper ----
        rang = sql("SELECT target_user, link FROM notifications WHERE title='Appraisals ready for your workers to sign'")
        check("their manager is told once, not once for each worker", [tuple(r.values()) for r in rang] == [("q.m1", "/hr/team/appraisals?status=shared")], rang)
        from app.services import bell_scope

        def shown(un):
            conn = get_db()
            try:
                return sum(b["title"] == "Appraisals ready for your workers to sign" for b in bell_scope.bell_rows(conn, U(un)))
            finally:
                conn.close()

        check("... and sees it, also on an account locked to the IT desk; nobody else does", U("q.m1")["role"] == "itsm_user" and (shown("q.m1"), shown("q.m2"), shown("q.w4")) == (1, 0, 0),
              (shown("q.m1"), shown("q.m2"), shown("q.w4")))

        def rings(boss, read):
            """How many bells the sign-off of B-2 leaves for each manager; nothing is kept."""
            hrm_, conn = U("q.hrm"), get_db()          # read first: on PostgreSQL its commit would keep what is undone below
            try:
                conn.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp[boss], emp["B-2"]))
                conn.execute("UPDATE notifications SET is_read=?, ext_key=ext_key || ':1' WHERE ext_key LIKE 'hrm:perf:proxy:%'", (read,))
                P._post_hook(conn, {"status": "completed"}, {"review_id": rid["B-2"]}, "hr_signoff", "approve", hrm_, {})
                return [conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE target_user=? AND ext_key LIKE 'hrm:perf:proxy:%'", (u,)).fetchone()["n"] for u in ("q.m1", "q.m2")]
            finally:
                conn.rollback()
                conn.close()

        check("no second bell while one is unread, a new one after it; a worker who moved: their manager of today", [rings("QM-1", 0), rings("QM-1", 1), rings("QM-2", 0)] == [[1, 0], [2, 0], [1, 1]],
              [rings("QM-1", 0), rings("QM-1", 1), rings("QM-2", 0)])
        sql("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES ('q.b3','x','q.b3','normal_user',1,'2026-01-01')")
        uid["q.b3"] = sql("SELECT id FROM users WHERE username='q.b3'")[0]["id"]
        link("q.b3", "B-3")
        three = [str(rid[c]) for c in ("B-1", "B-2", "B-3")]
        listed = lambda un, url: re.findall(r'name="rid" value="(\d+)"', client(un).get(url).get_data(as_text=True))
        how = lambda: [rv(c)["ack_kind"] for c in ("B-1", "B-2", "B-3")]
        team, shared = "/hr/team/appraisals", path + "shared"
        check("the manager's list has those without an account; HR's has everybody the review was shared with; nobody else has one",
              (sorted(listed("q.m1", team)), sorted(listed("q.od", shared)), listed("q.far", shared), listed("q.od", path + "completed")) == (sorted(three[:2]), sorted(three), [], []),
              (listed("q.m1", team), listed("q.od", shared)))
        post = lambda un, url, *ids, **kw: client(un).post(url, data=dict({"_csrf": "tok", "signed": "1", "rid": list(ids)}, **kw)).status_code
        sql("UPDATE users SET is_active=0 WHERE username='q.b3'")
        check("an account that is switched off cannot sign: the manager can", sorted(listed("q.m1", team)) == sorted(three), listed("q.m1", team))
        sql("UPDATE users SET is_active=1 WHERE username='q.b3'")
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-2"], emp["B-2"])
        moved = (listed("q.m1", team), listed("q.m2", team))
        post("q.m1", team, three[1], agreed="1")
        post("q.m1", f"/hr/perf/appraisals/{rid['B-2']}/proxy", agreed="1")
        check("a worker who moved is signed for by their manager of today, not by the one before", moved == ([three[0]], [three[1]]) and how() == [None] * 3, (moved, how()))
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-1"], emp["B-2"])
        post("q.m1", team, *three)
        post("q.m2", team, *three, agreed="1")
        post("q.far", shared, *three)
        post("q.m1", f"/hr/perf/appraisals/{rid['B-1']}/paper")
        post("q.od", f"/hr/perf/appraisals/{rid['B-1']}/proxy", agreed="1")
        post("q.b3", f"/hr/perf/appraisals/{rid['B-1']}/proxy", agreed="1")
        check("not without saying they asked for it, not by another manager, another department's HR, a worker, nor in the other one's way", how() == [None] * 3, how())
        post("q.m1", team, *three, agreed="1")
        check("signed together by the manager, also from an account locked to the IT desk; who has an account signs themself", how() == ["signed_by_proxy", "signed_by_proxy", None]
              and rv("B-1")["status"] == "completed" and rv("B-1")["ack_recorded_by"] == uid["q.m1"]
              and len(sql("SELECT id FROM audit_logs WHERE action='hrm_perf_ack' AND detail LIKE ?", "%: signed_by_proxy")) == 2, how())
        last = lambda c: client("q.od").get(f"/hr/perf/appraisals/{rid[c]}/sheet").get_data(as_text=True).split("توقيع الموظف")[1].split("<p>")
        check("the form says it was signed for the worker and by whom, never as the worker's own", "Demo B-1" in last("B-1")[0] and "وقّع عنه بالتفويض:" in last("B-1")[1]
              and "q.m1" in last("B-1")[1] and "data:image/png" in last("B-1")[1], last("B-1")[:2])
        post("q.od", shared, three[2], three[0])
        check("HR records the printed form: no picture, it is on the paper; what was signed already stays as it was", how() == ["signed_by_proxy", "signed_by_proxy", "signed_on_paper"]
              and "وقّع على النموذج المطبوع" in last("B-3")[1] and "data:image" not in "".join(last("B-3")) and not listed("q.od", shared), (how(), last("B-3")))
        sql("UPDATE users SET role='normal_user' WHERE username='q.m1'")

        rate("B-7")
        from app.db import utcnow
        sql("UPDATE hrm_appr_reviews SET final_rating=1, calibrated_by=?, calibrated_at=? WHERE id=?", uid["q.hrm"], utcnow(), rid["B-7"])
        f7 = {"cycle": bc, "status": "calibration"}
        t7 = str(next(r["task"] for r in P.bulk(U("q.od"), f7)["rows"] if r["id"] == rid["B-7"]))
        check("a review another HR user is confirming this very moment is left to them", P.bulk_approve(U("q.od"), f7, {"note": "Mine", "tasks": t7}) == (False, "hrm.perf.err.bulk_none")
              and (rv("B-7")["final_rating"], rv("B-7")["status"]) == (1, "calibration"))
        sql("UPDATE hrm_appr_reviews SET final_rating=NULL, calibrated_by=NULL, calibrated_at=NULL WHERE id=?", rid["B-7"])
        who, gate, out = [U("q.od"), U("q.hrm")], threading.Barrier(2), []

        def both_go(u):
            with app.app_context():
                f = {"cycle": bc, "status": "calibration"}
                tasks = P.bulk(u, f)["tasks"]
                gate.wait()
                out.append(P.bulk_approve(u, f, {"note": "By " + u["username"], "tasks": tasks}))
        both = [threading.Thread(target=both_go, args=(u,)) for u in who]
        [x.start() for x in both]
        [x.join() for x in both]
        n = sum(v[0] for ok, v in out if ok)
        log = sql("SELECT detail FROM audit_logs WHERE action='hrm_perf_calibrate' AND (detail LIKE ? OR detail LIKE ?)", f"review {rid['B-6']}:%", f"review {rid['B-7']}:%")
        check("two HR users at the same moment: each review is confirmed once", n == 2 and len(log) == 2 and {rv("B-6")["status"], rv("B-7")["status"]} == {"pending_signoff"}, (out, log))

        # the same, one step apart: the first one's rating is overwritten before their step closes
        sql("UPDATE hrm_appr_reviews SET final_rating=5, calibration_note='First', calibrated_by=?, calibrated_at='x' WHERE id=?", uid["q.od"], rid["B-4"])
        sql("UPDATE hrm_appr_reviews SET status='calibration' WHERE id=?", rid["B-4"])
        step = sql("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND step_key='calibration'", rv("B-4")["wf_instance_id"])[-1]["id"]
        sql("UPDATE hrm_wf_tasks SET status='open', decision=NULL, acted_by=NULL WHERE id=?", step)
        sql("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND step_key='hr_signoff' AND status='open'", rv("B-4")["wf_instance_id"])
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-1"], emp["B-4"])
        got = [wf.act(step, U(un), "approve", "x") for un in ("q.hrm", "q.od")]
        check("only the one whose rating is stored closes the step", got[0].get("error") == "hrm.perf.err.not_your_step" and got[1]["ok"], got)

        # a page that goes on by itself, when somebody else has finished the rest
        r = od.post(cal, data={"_csrf": "tok", "note": "x", "tasks": "1", "did": "3", **{f"from{i}": str(i * 10) for i in range(2, 6)}})
        check("it ends with what it did, not with an error", r.status_code == 302 and "did=3" in r.location and "not_your_step" not in od.get(r.location).get_data(as_text=True).split("TC_FLASH")[-1][:400], r.location)

        # HR filled the form in for a manager without an account: the same person cannot confirm it, and leaves no rating behind
        away = sql("INSERT INTO prob_employees (employee_code, employee_name, active, is_deleted, hire_date) VALUES ('QM-9','Demo QM-9',1,0,'2024-01-05')")
        lone = sql("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, active, is_deleted, hire_date, manager_employee_id) "
                   "VALUES ('B-8','Demo B-8','Bulk',?,1,0,'2024-01-05',?)", d2, away)
        P.add_missing(bc, U("q.od"))
        rid["B-8"] = sql("SELECT id FROM hrm_appr_reviews WHERE employee_id=? AND cycle_id=?", lone, bc)[0]["id"]
        od.post("/hr/rate/B-8", data=form(*[3] * 11, rid=str(rid["B-8"]), op="submit"))
        got = P.calibrate(rid["B-8"], {"final_rating": "5", "calibration_note": "Mine"}, U("q.od"), "approve")
        check("who filled it in does not confirm it, and no rating is left on it", rv("B-8")["status"] == "calibration" and got == (False, "hrm.perf.err.not_your_step")
              and rv("B-8")["final_rating"] is None, (rv("B-8")["status"], got))
        sql("UPDATE hrm_appr_reviews SET final_rating=2 WHERE id=?", rid["B-8"])
        page = hrm.get(cal).get_data(as_text=True)
        check("the list shows the rating it will give, not one left from before", "→</span> 5" in page.split("Demo B-8")[1].split("</tr>")[0], page.split("Demo B-8")[1].split("</tr>")[0])
        two = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, created_at) VALUES ('q.hr2','x','x','hr_manager',1,'Elsewhere','2026-01-01')")
        check("another HR manager who may not touch this department does not count", see("q.hrm")["alone"])
        sql("UPDATE users SET scope_department=NULL WHERE id=?", two)
        check("one who may does", not see("q.hrm")["alone"])

        # ---- the form with nobody on it, from the templates page ---------------------------
        page = client("q.od").get("/hr/perf/templates").get_data(as_text=True)
        form_url = f"/hr/perf/templates/{tpl['id']}/form"
        std = sql("SELECT id FROM hrm_appr_templates WHERE id NOT IN (SELECT template_id FROM hrm_appr_criteria WHERE part IS NOT NULL) ORDER BY id LIMIT 1")[0]["id"]
        check("HR's forms have a button that shows them, the general template has not", f'href="{form_url}"' in page and f"/templates/{std}/form" not in page
              and client("q.od").get(f"/hr/perf/templates/{std}/form").location.endswith(f"/templates/{std}"))
        r = client("q.od").get(form_url)
        page = r.get_data(as_text=True)
        check("it is the whole form, empty, and can send nothing", r.status_code == 200 and all(c["name_ar"] in page for c in tpl["criteria"]) and
              page.count('type="radio"') == 5 * len(tpl["criteria"]) and " checked" not in page.split('<div class="sh ed"')[1].split("</section>")[0] and
              "<form" not in page.split('<div class="sh-wrap">')[1].split("<script>")[0])
        check("only for who may see the templates", client("q.plain").get(form_url).status_code == 403)

        # ---- the template page keeps the explanations --------------------------------------
        ok, new = P.template_copy(tpl["id"], U("q.od"))
        conn = get_db()
        c0 = P.criteria(conn, new)[0]
        conn.close()
        P.criterion_save(new, {"id": str(c0["id"]), "name_en": "Skill", "weight": "20"}, U("q.od"))
        conn = get_db()
        c1 = P.criteria(conn, new)[0]
        conn.close()
        check("a copy, and an edit of a weight or name, keep the explanations in three languages", ok and c1["name_en"] == "Skill" and c1["part"] == "work" and
              [c1[f"description{x}"] for x in ("", "_ar", "_tr")] == [tpl["criteria"][0][f"description{x}"] for x in ("", "_ar", "_tr")])
        page = client("q.od").get(f"/hr/perf/templates/{new}").get_data(as_text=True)
        client("q.od").post(f"/hr/perf/templates/{new}", data={"_csrf": "tok", "part": "criterion", "id": str(c0["id"]), "name_en": "Care", "name_ar": "العناية",
                            "weight": "20", "description": "", "description_ar": "شرح جديد"})
        c2 = sql("SELECT * FROM hrm_appr_criteria WHERE id=?", c0["id"])[0]
        check("HR sees and rewrites the explanation in each language", c0["description_ar"] in page and
              (c2["name_ar"], c2["description"], c2["description_ar"], c2["description_tr"]) == ("العناية", None, "شرح جديد", c0["description_tr"]))
        client("q.od").post(f"/hr/perf/templates/{new}", data={"_csrf": "tok", "part": "criterion", "name_en": "Keeps the line tidy", "weight": "0", "description": "Is it clean?", "sheet_part": "work"})
        conn = get_db()
        cs = P.criteria(conn, new)
        conn.close()
        check("a new criterion goes last", cs[-1]["name_en"] == "Keeps the line tidy", [c["name_en"] for c in cs])
        cs = [dict(c, criterion_id=c["id"], manager_rating=None, note=None, about_en=c["description"]) for c in reversed(cs)]
        with app.test_request_context("/"):
            from flask import render_template_string
            v = dict(rv("W-2"), template_id=new, scores=cs)
            sh = P.sheet(v, {"id": 1, "username": "x", "lang_pref": "ar"})
            page = render_template_string('{% import "hrm/perf/_sheet.html" as p with context %}{{ p.sheet(rv, sh) }}', rv=v, sh=sh, cu=None)
        check("the work table comes first, whatever order the criteria are in", [x["key"] for x in sh["sections"]] == ["work", "conduct"])
        check("a text HR wrote in English only is shown to an Arabic reader, in print too", '<span lang="en" dir="ltr">Keeps the line tidy</span>' in page and '<span lang="en" dir="ltr">Is it clean?</span>' in page)
        sql("UPDATE users SET lang_pref='ar' WHERE id=?", uid["q.od"])
        page = client("q.od").get(f"/hr/perf/templates/{tpl['id']}").get_data(as_text=True)
        check("the locked form shows an Arabic reader the Arabic explanation", tpl["criteria"][1]["description_ar"] in page and tpl["criteria"][1]["description"] not in page)

        # ---- one worker, two open cycles: each button opens its own form ------------------------
        d3 = sql("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES ('TW','Two','x','x',1)")
        both = sql("INSERT INTO prob_employees (employee_code, employee_name, dept_id, active, is_deleted, hire_date, manager_employee_id) "
                   "VALUES ('T-1','Demo T-1',?,1,0,'2024-01-05',?)", d3, emp["QM-1"])
        for name, due in (("Sooner", "2027-01-15"), ("Later", "2027-02-15")):
            c = P.cycle_save(MultiDict({"name": name, "manager_due": due, "template_id": str(tpl["id"]), "scale_max": "5", "dept_id": str(d3)}), U("q.od"))[1]
            P.launch(c, U("q.od"))
            rid[name] = sql("SELECT id FROM hrm_appr_reviews WHERE employee_id=? AND cycle_id=?", both, c)[0]["id"]
        m1, opens = client("q.m1"), lambda u: re.findall(r'name="rid" value="(\d+)"', m1.get(u).get_data(as_text=True))
        links = [html.unescape(x) for x in re.findall(r'href="(/hr/rate/T-1[^"]*)"', m1.get("/hr/team/appraisals").get_data(as_text=True))]
        check("the team's list and the review page open the cycle they stand for; the card alone the one due first", sorted(opens(u)[0] for u in links) ==
              sorted([str(rid["Sooner"]), str(rid["Later"])]) and f"/hr/rate/T-1?rid={rid['Later']}" in m1.get(f"/hr/perf/appraisals/{rid['Later']}").get_data(as_text=True)
              and opens("/hr/rate/T-1") == [str(rid["Sooner"])], links)
        note = "\r\n".join(["123456789"] * 50)          # 499 in the box, 548 as sent
        r = m1.post("/hr/rate/T-1", data=form(4, rid=str(rid["Later"]), op="save", **{f"cn_{crit[0]}": note}))
        check("a draft of the later one comes back to it, its note whole", opens(r.location) == [str(rid["Later"])] and rv("Later")["scores"][0]["note"] == note.replace("\r", "")
              and not rv("Sooner")["scores"][0]["note"], r.location)
        r = m1.post(f"/hr/rate/T-1?rid={rid['Later']}", data=form(*[4] * 11, rid=str(rid["Sooner"])))
        check("the form that was filled in is the one sent, whatever link opened it", (rv("Sooner")["status"], rv("Later")["status"]) == ("calibration", "manager_review"))
        check("after sending, that one is shown as sent and the other is still on the list", "80%" in m1.get(r.location).get_data(as_text=True) and
              f"/hr/rate/T-1?rid={rid['Later']}" in m1.get(r.location).get_data(as_text=True), r.location)
        page = client("q.hrm").get("/hr/admin/config").get_data(as_text=True)
        check("the seed's own markers are not on the settings page", "perf.worker_template" not in page and "perf.staff_template" not in page)

        # ---- the employee form: Arabic and English, its own criteria, counted by its printed weights ------
        d4 = sql("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES ('OF','Office','x','x',1)")
        clerk = sql("INSERT INTO prob_employees (employee_code, employee_name, dept_id, active, is_deleted, hire_date, manager_employee_id) "
                    "VALUES ('S-1','Demo S-1',?,1,0,'2024-01-05',?)", d4, emp["QM-1"])
        f = cycle_form(hr.get("/hr/perf/cycles").get_data(as_text=True), name="Office 2026", template_id=str(staff["id"]), dept_id=str(d4))
        hr.post("/hr/perf/cycles", data=f)
        sc = sql("SELECT MAX(id) AS n FROM hrm_appr_cycles")[0]["n"]
        P.cycle_save(MultiDict(cycle_form(hr.get(f"/hr/perf/cycles/{sc}").get_data(as_text=True), name="Office 2026", template_id=str(staff["id"]), dept_id=str(d4))), U("q.od"), sc)
        got = sql("SELECT scale_json FROM hrm_appr_cycles WHERE id=?", sc)[0]["scale_json"]
        check("its rating words come through the cycle page whole, the longest too", json.loads(got) == schema._FORM_SCALE, got)
        P.launch(sc, U("q.od"))
        rid["S-1"] = sql("SELECT id FROM hrm_appr_reviews WHERE employee_id=? AND cycle_id=?", clerk, sc)[0]["id"]
        seen = lambda page: " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page.split('<div class="sh', 1)[1])).split())
        texts = lambda *k: [" ".join(c[x].split()) for c in staff["criteria"] for x in k]
        page = {}
        for lang in ("ar", "en", "tr"):
            sql("UPDATE users SET lang_pref=? WHERE id=?", lang, uid["q.m1"])
            page[lang] = get("q.m1", "S-1")[1]
        words = seen(page["ar"])
        at = [words.find(x) for x in (
            "نموذج تقييم الأداء الشامل للموظف (نهاية العام) Employee Performance Evaluation Form (Year-End)", "البيانات الشخصية Personal Information:", "كود الموظف Employee Code:",
            "انذارات Warnings", "غياب بدون اذن Unauthorized Absences", "جزاءات Penalties", "اجازات سنويه / اجازات بالخصم Annual Leaves / Unpaid Leaves", "5= ممتاز (يفوق التوقعات)",
            "2 = Acceptable / Needs Improvement (Partially Meets Expectations) , 3 = Good", "الأداء المهني : ( الوزن النسبي للتقييم 70% ) Professional Performance: (Relative Evaluation Weight 70%)",
            "إجمالي نقاط الأداء المهني Total Professional Performance Score :", "السلوك والانضباط : ( الوزن النسبي للتقييم 30% ) Behavior and Discipline: (Relative Evaluation Weight 30%)",
            "إجمالي نقاط السلوك والانضباط Total Behavior and Discipline Score :", "التقييم الاجمالي للموظف Overall Employee Evaluation", "نقاط القوة: حدد هنا الجوانب التي يتميز بها الموظف Strengths:",
            "توقيع مدير الموارد البشريه Senior HR Manager's Signature :", "By signing this form, you acknowledge")]
        check("the employee form as on paper: its texts in its order, 5 marks for the work and 3 for conduct", at == sorted(at) and at[0] > -1 and
              [x.count("<tr data-share") for x in page["ar"].split("<section data-sec")[1:]] == [5, 3] and page["ar"].count('type="radio"') == 40, at)
        check("every criterion in Arabic and English, whatever the reader's language", all(x in seen(p) for p in page.values() for x in texts("name_ar", "name_en", "description_ar", "description")))
        check("Turkish only for a Turkish reader, small and not in print", all(x in seen(page["tr"]) for x in texts("name_tr", "description_tr")) and
              not any('lang="tr"' in page[x].split('<div class="sh', 1)[1].split("</form>")[0] for x in ("ar", "en"))
              and 'lang="tr" dir="ltr" class="more"' in page["tr"] and 'lang="en" dir="ltr" class="more"' not in page["tr"] + page["en"])
        marks = {f"c_{c['id']}": str(m) for c, m in zip(staff["criteria"], (3, 2, 1, 3, 3, 5, 5, 5))}
        m1.post("/hr/rate/S-1", data=dict(marks, _csrf="tok", sign="1", facts="1", rid=str(rid["S-1"])))
        page = m1.get(f"/hr/perf/appraisals/{rid['S-1']}/sheet").get_data(as_text=True)
        check("its total goes by the printed weights: 35% + 30% = 65%, not the equal split of HR's file (63.6%)", rv("S-1")["status"] == "calibration" and
              re.findall(r"<bdi data-(?:pts|all)>([^<]*)", page) == ["35%", "30%", "65%"], (rv("S-1")["status"], re.findall(r"<bdi data-(?:pts|all)>([^<]*)", page)))
        ok, new = P.template_copy(staff["id"], U("q.od"))
        check("a copy of it is still the employee form", ok and sql("SELECT paper FROM hrm_appr_templates WHERE id=?", new)[0]["paper"] == "staff")

        # ---- nobody is left with a step they may not take, and nobody keeps one that is not theirs -----
        d5 = sql("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES ('FX','Fix','x','x',1)")
        sql("UPDATE users SET is_active=0 WHERE username='q.hr2'")
        for un, role in (("q.fm", "factory_manager"), ("q.f3", "normal_user"), ("q.adm", "hr_admin")):
            uid[un] = sql("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES (?,'x',?,?,1,'2026-01-01')", un, un, role)
        for code, boss in (("HR-M", None), ("SUB", None), ("F-1", "HR-M"), ("F-2", "QM-1"), ("F-3", "QM-1")):
            emp[code] = sql("INSERT INTO prob_employees (employee_code, employee_name, dept_id, active, is_deleted, hire_date, manager_employee_id) "
                            "VALUES (?,?,?,1,0,'2024-01-05',?)", code, "Demo " + code, d5 if boss else None, boss and emp[boss])
        link("q.hrm", "HR-M")
        link("q.f3", "F-3")
        link("q.plain", "SUB")

        def started(name, template):
            c = P.cycle_save(MultiDict({"name": name, "template_id": str(template), "scale_max": "5", "self_review": "1", "dept_id": str(d5)}), U("q.od"))[1]
            P.launch(c, U("q.od"))
            return {r["employee_code"]: r["id"] for r in sql("SELECT r.id, e.employee_code FROM hrm_appr_reviews r JOIN prob_employees e ON e.id=r.employee_id WHERE r.cycle_id=?", c)}
        rid.update(started("Fix", tpl["id"]))
        held = lambda code: sql("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", rv(code)["wf_instance_id"])[0]
        has = lambda un, code: any(t["instance_id"] == rv(code)["wf_instance_id"] for t in wf.pending_for(U(un)))
        client("q.hrm").post("/hr/rate/F-1", data=form(*[4] * 11, rid=str(rid["F-1"])))
        sql("UPDATE users SET sig_png='data:image/png;base64,AAAA' WHERE username='q.fm'")
        err = P.calibrate(rid["F-1"], {"final_rating": "4", "calibration_note": "ok"}, U("q.od"), "approve")
        P.confirm(rid["F-1"], U("q.fm"), "approve", None, str(held("F-1")["id"]))
        got = rv("F-1")["status"], has("q.hrm", "F-1"), "Demo F-1" in client("q.fm").get("/hr/approvals").get_data(as_text=True)
        page = client("q.fm").get(f"/hr/perf/appraisals/{rid['F-1']}").get_data(as_text=True)
        check("... it is on their approvals page, opens, and its Back button leads there", "Demo F-1" in page and 'href="/hr/perf/appraisals"' not in page and
              f'action="/hr/perf/appraisals/{rid["F-1"]}/signoff"' in page)
        form_of = f"/hr/perf/appraisals/{rid['F-1']}/sheet"
        press_it = lambda un, action: client(un).post(f"/hr/perf/appraisals/{rid['F-1']}/{action}", data={"_csrf": "tok", "page": "sheet", "decision": "approve"}).headers.get("Location", "")

        def signs(un):
            """The lines of the form (supervisor, manager, HR, employee) as (picture, button)."""
            lines = client(un).get(form_of).get_data(as_text=True).split('class="sh-sign"')[1].split("</form>\n</div>")[0].split("hrm.perf.sheet.confirm")[0].split("<div>")[1:]
            return [("data:image/png" in x, "<button" in x) for x in lines]
        sql("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES ('q.f1','x','Demo F-1','normal_user',1,'2026-01-01')")
        uid["q.f1"] = sql("SELECT id FROM users WHERE username='q.f1'")[0]["id"]
        link("q.f1", "F-1")
        no, ink, press = (False, False), (True, False), (False, True)
        kept = rv("F-1")["facts_json"]
        sql("UPDATE hrm_appr_reviews SET facts_json=NULL WHERE id=?", rid["F-1"])
        check("sent before there was a sign button: the name, no signature they never gave", signs("q.od")[0] == no and U("q.hrm")["full_name"] in client("q.od").get(form_of).get_data(as_text=True))
        sql("UPDATE hrm_appr_reviews SET facts_json=? WHERE id=?", kept, rid["F-1"])
        was = signs("q.f1"), signs("q.fm"), signs("q.od")
        check("each line of the form: who signed has their signature on it, whose turn it is has the button, nobody else", was == ([ink, no, no, no], [ink, no, press, no], [ink, no, no, no]), was)
        check("the HR manager's own worker: another desk signs, not the one who rated", got == ("pending_signoff", False, True) and
              press_it("q.fm", "signoff").endswith("/hr/approvals") and rv("F-1")["status"] == "shared", (err, got))
        was = signs("q.f1"), signs("q.od"), press_it("q.f1", "ack"), signs("q.f1")
        check("then the worker signs on the form too, and is back on it", was == ([ink, no, ink, press], [ink, no, ink, no], form_of, [ink, no, ink, ink]) and rv("F-1")["status"] == "completed", was)

        sql("UPDATE hrm_wf_instances SET requester_user_id=? WHERE id=?", uid["q.m1"], rv("F-2")["wf_instance_id"])
        got = [AD.move_task(U("q.hrm"), held("F-2")["id"], to, "demo reason") for to in ("q.od", "q.m1")]
        check("HR hands a step back to the direct manager, also when the case is in their name; it follows the file again", got == [None, None] and
              (held("F-2")["assignee_user_id"], held("F-2")["named_by"]) == (uid["q.m1"], None), (got, dict(held("F-2"))))

        sql("UPDATE hrm_wf_tasks SET assignee_user_id=NULL, assignee_role='hr_od' WHERE id=?", held("F-2")["id"])
        got = AD.move_task(U("q.hrm"), held("F-2")["id"], "q.m1", "has an account now")
        check("... also straight from an HR desk", got is None and held("F-2")["assignee_user_id"] == uid["q.m1"], got)

        look = lambda un, code: client(un).get(f"/hr/perf/appraisals/{rid[code]}").status_code
        sql("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", emp["QM-3"], emp["F-3"])
        P.follow_file()
        check("while the worker rates themself, only the right to read it goes to the new manager", (rv("F-3")["status"], held("F-3")["assignee_user_id"]) ==
              ("self_review", uid["q.f3"]) and (look("q.m1", "F-3"), look("q.m3", "F-3")) == (404, 200), (look("q.m1", "F-3"), look("q.m3", "F-3")))

        # two people on one form: the one who opened it before the other saved does not wipe it
        sql("UPDATE hrm_delegations SET active=0")
        sql("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active) VALUES (?,?,?,?,1)", uid["q.m1"], uid["q.plain"], *day)
        opened = lambda un: html.unescape(re.search(r'name="seen" value="([^"]*)"', get(un, "F-2")[1]).group(1))
        first = opened("q.m1")
        client("q.plain").post("/hr/rate/F-2", data=form(*[4] * 11, rid=str(rid["F-2"]), op="save", seen=first, manager_comment="Stand-in"))
        sql("UPDATE hrm_appr_reviews SET updated_at='2026-12-01 10:00:00' WHERE id=?", rid["F-2"])
        m1.post("/hr/rate/F-2", data=form(1, rid=str(rid["F-2"]), op="save", seen=first))
        got = rv("F-2")["manager_comment"], rv("F-2")["scores"][0]["manager_rating"]
        m1.post("/hr/rate/F-2", data=form(5, rid=str(rid["F-2"]), op="save", seen=opened("q.m1"), manager_comment="Mine"))
        check("an older page does not wipe what somebody else saved since; a fresh one saves", got == ("Stand-in", 4) and
              (rv("F-2")["manager_comment"], rv("F-2")["scores"][0]["manager_rating"]) == ("Mine", 5), got)

        fresh, real = opened("q.plain"), P._task            # both pages are up to date; the other one saves in between
        P._task = lambda u, v, s: (real(u, v, s), sql("UPDATE hrm_appr_reviews SET manager_comment='First', manager_user_id=?, updated_at='2026-12-01 11:00:00' WHERE id=?",
                                                      uid["q.m1"], v["id"]))[0]
        try:
            got = P.manager_submit(rid["F-2"], form(1, seen=fresh), U("q.plain"), False)
        finally:
            P._task = real
        check("... nor when both press save at the same moment", got == (False, "hrm.perf.err.changed") and (rv("F-2")["manager_comment"], rv("F-2")["scores"][0]["manager_rating"]) == ("First", 5), got)

        # the paper carries the words as written, whatever language the one who prints it reads
        from app.ut import core as ut
        conn = get_db()
        for a, b in (("أحسنت", "Aferin"), ("التزم بالسلامة", "Güvenliğe uy")):
            conn.execute("INSERT INTO ut_cache (src_hash, lang, text, created_at) VALUES (?,'tr',?,'x')", (ut._hash(a), b))
        conn.commit()
        conn.close()
        sql("UPDATE hrm_appr_reviews SET manager_comment='أحسنت', improve='التزم بالسلامة' WHERE id=?", rid["F-2"])
        sql("UPDATE users SET lang_pref='tr' WHERE id=?", uid["q.od"])
        page = client("q.od").get(f"/hr/perf/appraisals/{rid['F-2']}/sheet").get_data(as_text=True).split('<div class="sh', 1)[1]
        check("comments are printed as they were written, not translated", "أحسنت" in page and "التزم بالسلامة" in page and "Aferin" not in page and "Güvenliğe uy" not in page)
        with app.test_request_context("/"):
            v = dict(rv("W-2"), scores=[dict(cs[0], name_ar="العناية", name_tr=None, name_en="Care")])
            page = {x: render_template_string('{% import "hrm/perf/_sheet.html" as p with context %}{{ p.sheet(rv, sh) }}', rv=v, sh=P.sheet(v, {"id": 1, "username": "x", "lang_pref": x}), cu=None)
                    for x in ("tr", "ar")}
        check("a criterion HR gave no Turkish text shows a Turkish reader its English, small", '<span lang="en" dir="ltr" class="more">Care</span>' in page["tr"] and ">Care<" not in page["ar"])

        # a cycle on HR's older template keeps its full page: goals, training needs, the self rating
        full = started("Older form", sql("SELECT id FROM hrm_appr_templates WHERE scale_json IS NULL AND active=1")[0]["id"])
        m1.get("/hr/team/appraisals")
        r = m1.get(f"/hr/rate/F-2?rid={full['F-2']}")
        check("the card and the button open the full page for a template that is not one of the two paper forms", r.location.endswith(f"/hr/perf/appraisals/{full['F-2']}"), r.location)
        page = client("q.plain").get(r.location).get_data(as_text=True)
        r = client("q.plain").post(f"{r.location}/manager", data=dict({"_csrf": "tok", "op": "submit"}, **{x: "4" for x in re.findall(r'name="([cg]_\d+)"', page)}))
        check("a substitute who sends from it lands on a page they may open", r.location.endswith("/hr/approvals") and client("q.plain").get(r.location).status_code == 200, r.location)

        from app.hrm.services import link_user
        got = held("F-2")["assignee_user_id"], link_user(emp["QM-1"], None, U("q.adm")), held("F-2")["assignee_user_id"], held("F-2")["assignee_role"]
        check("a wrong link taken off: its steps go back to the HR desk", got[0] == uid["q.m1"] and got[1][0] and got[2:] == (None, "hr_manager"), got)
        got = [link_user(emp["QM-1"], uid["q.m1"], U("q.adm"))[0], held("F-2")["assignee_user_id"]]
        for u in (None, uid["q.f3"]):
            got += [link_user(emp["F-3"], u, U("q.adm"))[0], held("F-3")["assignee_user_id"]]
        check("... and come back when it, or the right account, is linked: the manager's and the worker's own", got == [True, uid["q.m1"], True, None, True, uid["q.f3"]], got)
    print("\nALL OK" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}")
    return not FAIL


if __name__ == "__main__":
    raise SystemExit(0 if run() else 1)
