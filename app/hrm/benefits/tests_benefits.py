"""HR lane F: benefits (plan catalogue, eligibility, enrolment, dependents, self-service).

    python -m app.hrm.benefits.tests_benefits

Throw-away SQLite DB, synthetic demo data only (no real people, IDs or amounts).
"""
import sys
from decimal import Decimal

from app.hrm.comp.tests_comp import clients, make_app, roster

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def run():
    app = make_app("hrmben_")
    with app.app_context():
        from app.db import get_db
        from app.hrm.benefits import services as B
        from werkzeug.datastructures import MultiDict

        c = get_db()
        c.execute("INSERT INTO hrm_grades (code, name_en, level, active) VALUES ('BG1','Grade one',1,1)")
        c.execute("INSERT INTO hrm_grades (code, name_en, level, active) VALUES ('BG2','Grade two',2,1)")
        g1, g2 = [r["id"] for r in c.execute("SELECT id FROM hrm_grades WHERE code IN ('BG1','BG2') ORDER BY code")]
        emp, uid = roster(c, {
            "BN-0": (g2, "9000", None, "2020-01-01", True),
            "BN-1": (g1, "5000", "BN-0", "2024-01-01", True),
            "BN-2": (g1, "4000", "BN-0", "2026-10-01", True),     # too new for a 6-month plan
            "BN-3": (g2, "6000", None, "2024-01-01", True),
            "BN-4": (g1, "3000", None, "2024-01-01", False),      # left
            "BN-5": (g1, "3000", None, "2024-01-01", True),       # the HR officer's own file
        }, {"bn.hr": ("hr_personnel", "BN-5"), "bn.hrm": ("hr_manager", None), "bn.aud": ("hr_auditor", None),
            "bn.plain": ("normal_user", None), "bn.e1": ("normal_user", "BN-1"), "bn.e2": ("normal_user", "BN-2"),
            "bn.e3": ("normal_user", "BN-3"), "bn.mgr": ("normal_user", "BN-0")})
        c.execute("UPDATE prob_employees SET contract_type='fixed_term' WHERE id=?", (emp["BN-3"],))
        c.commit()
        cl = clients(app, uid)

        def U(name):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

        # ---- plan catalogue -------------------------------------------------------------
        med = MultiDict([("code", "med"), ("name_en", "Medical cover"), ("name_ar", "تأمين طبي"),
                         ("plan_type", "medical"), ("active", "1"), ("min_service_months", "6"),
                         ("contract_types", "permanent"), ("max_dependents", "2"),
                         ("employee_contribution", "150"), ("employer_contribution", "450"),
                         ("effective_from", "2025-01-01")])
        check("plan: auditor (view) cannot create", B.save_plan(U("bn.aud"), med)[1] == "hrm.ben.err.forbidden")
        pid, err = B.save_plan(U("bn.hr"), med)
        check("plan: HR officer creates a plan (code upper-cased)", err is None
              and B._plan(c, pid)["code"] == "MED", err)
        check("plan: contributions stored as TEXT decimals", B._plan(c, pid)["employee_contribution"] == "150.00")
        check("plan: duplicate code refused", B.save_plan(U("bn.hr"), med)[1] == "hrm.ben.err.duplicate")
        check("plan: unknown type refused", B.save_plan(U("bn.hr"), MultiDict([("code", "X"), ("name_en", "X"),
                                                                              ("plan_type", "yacht")]))[1]
              == "hrm.ben.err.type")
        check("plan: a bad number refused", B.save_plan(U("bn.hr"), MultiDict([("code", "Y"), ("name_en", "Y"),
                                                                               ("plan_type", "life"),
                                                                               ("min_service_months", "-3")]))[1]
              == "hrm.ben.err.number")
        g2plan, _ = B.save_plan(U("bn.hr"), MultiDict([("code", "CAR"), ("name_en", "Car allowance plan"),
                                                       ("plan_type", "transport"), ("active", "1"),
                                                       ("grade_ids", str(g2))]))
        off, _ = B.save_plan(U("bn.hr"), MultiDict([("code", "OLD"), ("name_en", "Closed plan"), ("plan_type", "other")]))
        later, _ = B.save_plan(U("bn.hr"), MultiDict([("code", "NEXT"), ("name_en", "Next year plan"),
                                                      ("plan_type", "meal"), ("active", "1"),
                                                      ("effective_from", "2099-01-01")]))

        # ---- eligibility rules ----------------------------------------------------------
        P = B._plan
        on = "2026-11-30"
        check("eligible: long-serving permanent employee", B.eligibility(c, P(c, pid), emp["BN-1"], on) is None)
        check("rule: minimum service", B.eligibility(c, P(c, pid), emp["BN-2"], on) == "hrm.ben.elig.service")
        check("rule: contract type", B.eligibility(c, P(c, pid), emp["BN-3"], on) == "hrm.ben.elig.contract")
        check("rule: employee not in service", B.eligibility(c, P(c, pid), emp["BN-4"], on) == "hrm.ben.elig.not_active")
        check("rule: grade list", B.eligibility(c, P(c, g2plan), emp["BN-1"], on) == "hrm.ben.elig.grade"
              and B.eligibility(c, P(c, g2plan), emp["BN-3"], on) is None)
        check("rule: inactive plan", B.eligibility(c, P(c, off), emp["BN-1"], on) == "hrm.ben.elig.inactive")
        check("rule: plan not available yet", B.eligibility(c, P(c, later), emp["BN-1"], on) == "hrm.ben.elig.not_yet")
        check("service months: day-of-month aware", B._service_months("2026-05-31", "2026-11-30") == 5
              and B._service_months("2026-05-30", "2026-11-30") == 6)

        # ---- HR enrolment + dependents ---------------------------------------------------
        form = {"employee_id": emp["BN-1"], "plan_id": pid, "start_date": "2026-12-01"}
        check("enrol: auditor cannot enrol", B.enrol(U("bn.aud"), form)[1] == "hrm.ben.err.not_found")
        check("enrol: HR cannot enrol themself", B.enrol(U("bn.hr"), dict(form, employee_id=emp["BN-5"]))[1]
              == "hrm.ben.err.self")
        check("enrol: an ineligible employee refused with the rule",
              B.enrol(U("bn.hr"), dict(form, employee_id=emp["BN-3"]))[1] == "hrm.ben.elig.contract")
        eid, err = B.enrol(U("bn.hr"), form)
        check("enrol: HR enrols an eligible employee", err is None and B._enr(c, eid)["status"] == "enrolled", err)
        check("enrol: the plan's contributions copied", B._enr(c, eid)["employee_contribution"] == "150.00")
        check("enrol: a second active enrolment refused", B.enrol(U("bn.hr"), form)[1] == "hrm.ben.err.duplicate_enrol")
        check("bell: the employee is told", c.execute("SELECT COUNT(*) AS n FROM notifications WHERE target_user='bn.e1' "
                                                     "AND module='hrm'").fetchone()["n"] == 1)
        dep = {"name": "Demo spouse", "relationship": "spouse", "birth_date": "1990-05-05"}
        check("dependent: added", B.add_dependent(U("bn.hr"), eid, dep)[1] is None)
        check("dependent: a future birth date refused",
              B.add_dependent(U("bn.hr"), eid, dict(dep, name="Demo child", relationship="child",
                                                   birth_date="2999-01-01"))[1] == "hrm.ben.err.date")
        check("dependent: unknown relationship refused",
              B.add_dependent(U("bn.hr"), eid, dict(dep, relationship="neighbour"))[1] == "hrm.ben.err.required")
        check("dependent: second added", B.add_dependent(U("bn.hr"), eid, dict(dep, name="Demo child",
                                                                             relationship="child"))[1] is None)
        check("dependent: the plan's maximum (2) enforced",
              B.add_dependent(U("bn.hr"), eid, dict(dep, name="Demo third", relationship="child"))[1]
              == "hrm.ben.err.max_dependents")
        d1 = c.execute("SELECT id FROM hrm_ben_dependents WHERE enrolment_id=? ORDER BY id LIMIT 1", (eid,)).fetchone()["id"]
        check("dependent: removed", B.remove_dependent(U("bn.hr"), eid, d1)[1] is None)
        check("dependent: removing it again -> not found", B.remove_dependent(U("bn.hr"), eid, d1)[1]
              == "hrm.ben.err.not_found")
        check("dependent: the employee cannot add one", B.add_dependent(U("bn.e1"), eid, dep)[1] == "hrm.ben.err.not_found")
        check("terminate: end before start refused", B.change_status(U("bn.hr"), eid, "terminate",
                                                                     {"end_date": "2026-01-01"})[1] == "hrm.ben.err.date")
        check("confirm: an enrolled one cannot be confirmed again",
              B.change_status(U("bn.hr"), eid, "confirm", {})[1] == "hrm.ben.err.state")

        # ---- self-service: request -> HR confirm / waive ------------------------------------
        linked, rows, offer = B.mine(U("bn.e1"))
        check("me: my enrolment with its dependent", linked and len(rows) == 1 and len(rows[0]["dependents"]) == 1)
        why = {p["code"]: w for p, w in offer}
        check("me: other plans listed with the failing rule", why.get("CAR") == "hrm.ben.elig.grade"
              and "MED" not in why and "OLD" not in why, why)
        check("me: not linked -> not linked", B.mine(U("bn.plain"))[0] is False)
        check("request: ineligible refused", B.request_enrolment(U("bn.e2"), pid)[1] == "hrm.ben.elig.service")
        rid, err = B.request_enrolment(U("bn.e3"), g2plan, "please")
        check("request: an eligible employee asks to join (pending)", err is None and B._enr(c, rid)["status"] == "pending")
        check("request: twice refused", B.request_enrolment(U("bn.e3"), g2plan)[1] == "hrm.ben.err.duplicate_enrol")
        check("bell: benefits HR is told of the request", c.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE target_user='bn.hr' AND link=?",
            (f"/hr/benefits-admin/enrolments/{rid}",)).fetchone()["n"] == 1)
        mw = B.my_work_items(U("bn.hr"))
        check("my-work: HR sees 1 request to confirm", mw and mw[0][2] == 1, mw)
        check("confirm: HR confirms the request", B.change_status(U("bn.hr"), rid, "confirm",
                                                                  {"start_date": "2026-12-01"})[1] is None
              and B._enr(c, rid)["status"] == "enrolled")
        rid2, _ = B.request_enrolment(U("bn.mgr"), g2plan)
        check("waive: needs a reason", B.change_status(U("bn.hr"), rid2, "waive", {})[1] == "hrm.msg.reason_required")
        check("waive: waived with a reason", B.change_status(U("bn.hr"), rid2, "waive", {"note": "Has own cover"})[1]
              is None and B._enr(c, rid2)["status"] == "waived")
        check("terminate: HR ends an enrolment", B.change_status(U("bn.hr"), rid, "terminate",
                                                                 {"end_date": "2027-06-30"})[1] is None
              and B._enr(c, rid)["end_date"] == "2027-06-30")

        # ---- IDOR / pages / masking ---------------------------------------------------------
        check("IDOR: an employee cannot open the admin enrolment page",
              cl["bn.e1"].get(f"/hr/benefits-admin/enrolments/{eid}").status_code == 403)
        check("IDOR: the line manager cannot change a report's enrolment",
              B.change_status(U("bn.mgr"), eid, "terminate", {})[1] == "hrm.ben.err.not_found")
        check("IDOR: enrolment detail is None for a colleague", B.enrolment_detail(U("bn.e3"), eid) is None)
        check("IDOR: the employee's own detail is 'self'", (B.enrolment_detail(U("bn.e1"), eid) or {}).get("level")
              == "self")
        r = cl["bn.e1"].get("/hr/me/benefits")
        check("page: my benefits renders with my plan", r.status_code == 200 and b"Medical cover" in r.data
              and b"Demo child" in r.data)
        check("page: my benefits never shows another person's dependents", b"Demo spouse" not in r.data)
        r = cl["bn.e1"].post("/hr/me/benefits", data={"plan_id": later})
        check("POST: no CSRF token refused", r.status_code in (400, 403))
        r = cl["bn.plain"].get("/hr/me/benefits")
        check("page: not linked -> 403 (no self-service grant)", r.status_code == 403)
        r = cl["bn.aud"].get("/hr/benefits-admin?tab=enrolments")
        check("page: auditor sees the list, contributions masked", r.status_code == 200
              and b"150.00" not in r.data and "•••".encode() in r.data)
        r = cl["bn.hrm"].get(f"/hr/benefits-admin/enrolments/{eid}")
        check("page: HR manager sees contributions", r.status_code == 200 and b"150.00" in r.data)
        check("route: a POST with CSRF from benefits HR works",
              cl["bn.hr"].post(f"/hr/benefits-admin/enrolments/{eid}/dependents",
                               data={"_csrf": "tok", "name": "Demo again", "relationship": "child"}).status_code == 302)
        for path in ("/hr/benefits-admin", "/hr/benefits-admin?tab=enrolments", "/hr/benefits-admin?tab=summary",
                     f"/hr/benefits-admin?tab=plans&edit={pid}", f"/hr/benefits-admin/enrolments/{eid}"):
            r = cl["bn.hr"].get(path)
            check(f"render (benefits HR): {path}", r.status_code == 200, r.status_code)
        from app.security import user_has_permission
        r = cl["bn.hr"].get(f"/hr/benefits-admin?tab=plans&edit={pid}")
        check("masking: the plan edit form hides contributions without the pay-amounts grant",
              not user_has_permission(U("bn.hr"), "hrm_pay_amounts_view") and r.status_code == 200
              and b'value="150.00"' not in r.data and b'value="450.00"' not in r.data)
        blank = MultiDict([(k2, "" if k2.endswith("_contribution") else v) for k2, v in med.items(multi=True)])
        check("masking: saving with the masked contributions blank keeps them", B.save_plan(U("bn.hr"), blank, pid)[1]
              is None and (B._plan(c, pid)["employee_contribution"], B._plan(c, pid)["employer_contribution"])
              == ("150.00", "450.00"))
        check("enrol: malformed ids are a validation error, not a 500",
              B.enrol(U("bn.hr"), {"employee_id": "x", "plan_id": "y"})[1] == "hrm.ben.err.not_found")
        # ---- the employee's share for payroll ------------------------------------------------
        code2 = B._plan(c, g2plan)["code"]
        c.execute("UPDATE hrm_ben_enrolments SET employee_contribution='80' WHERE id IN (?,?)", (rid, rid2))
        c.commit()

        def share(p):
            return B.monthly_deductions(c, p)
        check("payroll: nothing before the start month", share("2026-11") == {}, share("2026-11"))
        check("payroll: the confirmed enrolments of the month, a waived one never",
              {e: [(x[0], x[2]) for x in v] for e, v in share("2026-12").items()}
              == {emp["BN-1"]: [("MED", Decimal("150.00"))], emp["BN-3"]: [(code2, Decimal("80.00"))]}, share("2026-12"))
        check("payroll: an ended enrolment is taken to its last month, not after",
              emp["BN-3"] in share("2027-06") and set(share("2027-07")) == {emp["BN-1"]})
        # ---- a whole department at once, and the list for the insurer --------------------------
        c.execute("INSERT INTO hrm_departments (code, name_en) VALUES ('BND','Demo benefits department')")
        dep = c.execute("SELECT id FROM hrm_departments WHERE code='BND'").fetchone()["id"]
        c.execute("UPDATE prob_employees SET dept_id=? WHERE id IN (?,?,?,?,?)",
                  (dep, emp["BN-0"], emp["BN-1"], emp["BN-2"], emp["BN-4"], emp["BN-5"]))
        c.commit()
        many = {"plan_id": pid, "dept_id": str(dep), "start_date": "2027-02-01"}

        def n_enr():
            return c.execute("SELECT COUNT(*) AS n FROM hrm_ben_enrolments").fetchone()["n"]
        n0 = n_enr()
        res, err = B.enrol_many(U("bn.hr"), many)
        c.execute("UPDATE prob_employees SET contract_type='permanent' WHERE id=?", (emp["BN-2"],))
        c.commit()
        why = {k2: v for k2, v in (res or {}).get("refused", {}).items()}
        check("many: the check enrols nobody and says who is refused and why", err is None and n_enr() == n0
              and why.get("hrm.ben.err.duplicate_enrol") == ["BN-1"] and why.get("hrm.ben.err.self") == ["BN-5"]
              and "BN-4" not in str(why), (res, err))
        check("many: needs hrm_ben_manage, a department and a date",
              B.enrol_many(U("bn.aud"), many, True)[1] == "hrm.ben.err.forbidden"
              and B.enrol_many(U("bn.hr"), dict(many, dept_id=""), True)[1] == "hrm.ben.err.dept"
              and B.enrol_many(U("bn.hr"), dict(many, start_date=""), True)[1] == "hrm.ben.err.date")
        r = cl["bn.hr"].get(f"/hr/benefits-admin?tab=enrolments&many=1&plan_id={pid}&dept_id={dep}&start_date=2027-02-01")
        check("many: the page shows the count and the refusals", r.status_code == 200 and b"BN-1" in r.data
              and b'data-i18n="hrm.ben.err.duplicate_enrol"' in r.data)
        check("many: a plain user is refused, no CSRF token is refused",
              cl["bn.plain"].post("/hr/benefits-admin/enrol-many", data=dict(many, _csrf="tok")).status_code == 403
              and cl["bn.hr"].post("/hr/benefits-admin/enrol-many", data=many).status_code in (400, 403) and n_enr() == n0)
        # an exit still open: its last working day is before the start of the cover
        ex = c.execute("INSERT INTO hrm_exits (employee_id, kind, lwd, status) VALUES (?,'resignation','2027-01-31','in_progress')",
                       (emp["BN-2"],)).lastrowid
        c.commit()
        leaving = "hrm.ben.elig.leaving"
        check("leaver: not enrolled with the department, nor alone, once the last day has passed",
              B.enrol_many(U("bn.hr"), many)[0]["refused"].get(leaving) == ["BN-2"]
              and B.enrol(U("bn.hr"), {"employee_id": emp["BN-2"], "plan_id": pid, "start_date": "2027-02-01"})[1] == leaving)
        check("leaver: covered up to the last day", leaving not in B.enrol_many(U("bn.hr"), dict(many, start_date="2027-01-31"))[0]["refused"])
        c.execute("UPDATE hrm_exits SET status='cancelled' WHERE id=?", (ex,))
        c.commit()
        before = B.enrol_many(U("bn.hr"), many)[0]["ok"]
        cl["bn.hr"].post("/hr/benefits-admin/enrol-many", data=dict(many, _csrf="tok"))
        new = [dict(x) for x in c.execute("SELECT * FROM hrm_ben_enrolments ORDER BY id").fetchall()][n0:]
        check("many: exactly the people of the check are enrolled, at the plan's contributions", before >= 1
              and len(new) == before and {x["employee_id"] for x in new} <= {emp["BN-0"], emp["BN-2"]}
              and {(x["status"], x["employee_contribution"], x["created_by"]) for x in new}
              == {("enrolled", "150.00", "bn.hr")}, (before, new))
        check("many: each one with an account gets the bell once", all(c.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE ext_key LIKE ?", (f"hrm:ben:enrolled:{x['id']}:%",)).fetchone()["n"]
            == 1 for x in new))
        check("many: one audit line with the counts", c.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_ben_enrol_many'").fetchone()["n"] == 1)
        check("many: a second press enrols nobody", B.enrol_many(U("bn.hr"), many, True)[1] == "hrm.ben.err.nobody"
              and n_enr() == n0 + before)
        c.execute("UPDATE users SET scope_department='Somewhere else' WHERE username='bn.hr'")
        c.commit()
        check("many: an officer scoped to another department reaches nobody",
              B.enrol_many(U("bn.hr"), dict(many, dept_id="all"), True)[1] == "hrm.ben.err.nobody")
        c.execute("UPDATE users SET scope_department=NULL WHERE username='bn.hr'")
        c.commit()
        r = cl["bn.hrm"].get(f"/hr/benefits-admin/enrolments.csv?plan_id={pid}&status=enrolled")
        lines = r.get_data(as_text=True).strip().splitlines()
        check("csv: the filtered enrolments, audited", r.status_code == 200 and len(lines) == 1 + c.execute(
            "SELECT COUNT(*) AS n FROM hrm_ben_enrolments WHERE plan_id=? AND status='enrolled'", (pid,)).fetchone()["n"]
              and c.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_data_export' AND detail LIKE "
                            "'benefit enrolments:%'").fetchone()["n"] == 1, lines)
        check("csv: refused without hrm_data_export", not user_has_permission(U("bn.hr"), "hrm_data_export")
              and cl["bn.hr"].get("/hr/benefits-admin/enrolments.csv").status_code == 403)
        check("csv: no contributions without the pay-amounts grant",
              "employee_contribution" not in B.export_rows(U("bn.hr"), {})[0])
        c.execute("DELETE FROM hrm_ben_enrolments WHERE plan_id=? AND start_date='2027-02-01'", (pid,))
        c.commit()
        s = B.summary(U("bn.hr"))
        check("summary: counts by status", s["by_status"]["enrolled"] == 1 and s["by_status"]["waived"] == 1
              and s["by_status"]["terminated"] == 1, s)
        check("search: HR finds a plan", any("MED" in x["name"] for x in B.search(U("bn.hr"), "med")))
        check("search: a plain user finds nothing", B.search(U("bn.plain"), "med") == [])

    print()
    print("ALL GREEN" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
