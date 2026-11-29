"""HR module phase 0 — schema, process definitions, workflow engine, pages.

    python -m app.hrm.tests_hrm_core

Runs on a throw-away SQLite DB. Demo data only (generic names, no real staff).
"""
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_"), "h.db")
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
        from app.hrm import schema, workflow as wf
        from app.hrm.processes import PROCESSES, validate_all
        from app import security as sec

        c = get_db()
        # ---- demo roster: employees + users ---------------------------------
        emp = {}
        for code, dept, sect in (("HT-1", "Demo Sewing", "Line A"), ("HT-2", "demo sewing ", "Line A"),
                                 ("HT-3", "Demo Cutting", None), ("HT-4", "Demo Cutting", "Table 1"),
                                 ("HT-5", None, None)):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, section, "
                      "active, is_deleted) VALUES (?,?,?,?,1,0)", (code, "Demo " + code, dept, sect))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        c.commit()
        uid = {}
        for un, role, emp_code, dept in (
                ("ht.req", "normal_user", "HT-1", None), ("ht.mgr", "normal_user", "HT-2", "Demo QA Lab"),
                ("ht.hrm", "hr_manager", None, None), ("ht.fm", "factory_manager", None, None),
                ("ht.ceo", "ceo", None, None), ("ht.pers", "hr_personnel", None, None),
                ("ht.rec", "hr_recruiter", None, None), ("ht.deleg", "normal_user", None, None),
                ("ht.plain", "normal_user", None, None), ("ht.admin", "hr_admin", None, None),
                ("ht.it", "it_onboarding", None, None), ("ht.trn", "hr_training", None, None)):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, employee_id, "
                      "department, created_at) VALUES (?, 'x', ?, ?, 1, ?, ?, '2026-01-01')",
                      (un, un, role, emp_code, dept))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
        c.commit()

        # ---- 1. schema ---------------------------------------------------------
        schema.create_and_seed(c)
        schema.create_and_seed(c)
        names = [r["name_en"].strip().lower() for r in c.execute("SELECT name_en FROM hrm_departments")]
        check("schema init twice: no duplicate departments", len(names) == len(set(names)), names)
        check("backfill: 'Demo Sewing' / 'demo sewing ' became one department",
              names.count("demo sewing") == 1)
        check("backfill: users.department imported", "demo qa lab" in names)
        rows = c.execute("SELECT employee_code, dept_id, section_id, department, section FROM prob_employees "
                         "WHERE employee_code LIKE 'HT-%'").fetchall()
        check("backfill: dept_id set wherever a department exists",
              all((r["dept_id"] is not None) == bool(r["department"]) for r in rows))
        check("backfill: section_id set wherever a section exists",
              all((r["section_id"] is not None) == bool(r["section"]) for r in rows))
        n_sect = c.execute("SELECT COUNT(*) AS n FROM hrm_sections").fetchone()["n"]
        schema.create_and_seed(c)
        check("schema init again: sections unchanged",
              c.execute("SELECT COUNT(*) AS n FROM hrm_sections").fetchone()["n"] == n_sect)
        cols = {d[0] for d in c.execute("SELECT * FROM prob_employees WHERE 1=0").description}
        check("prob_employees gained the plan 5.3 columns",
              all(col in cols for col, _ in schema.EMPLOYEE_COLUMNS))
        # HT-1's manager is HT-2 (ht.mgr); HT-5 has no manager at all
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["HT-2"], emp["HT-1"]))
        c.commit()

        # ---- 2. definitions ----------------------------------------------------
        v = validate_all()
        check("validator passes for all 9 processes", len(v) == 9 and not any(v.values()), v)
        bad = {"version": 1, "start": "a", "steps": [
            {"key": "a", "assignee": "role:x", "kind": "task", "on_approve": "b", "on_reject": "goto:zz"},
            {"key": "b", "assignee": "role:x", "kind": "task", "on_approve": "b", "on_reject": None}]}
        from app.hrm.processes import validate
        errs = validate(bad)
        check("validator catches a missing goto target", any("zz" in e for e in errs), errs)
        bad["steps"][0]["on_reject"] = None
        check("validator catches a loop that never reaches end",
              any("cannot reach end" in e for e in validate(bad)), validate(bad))

        def U(name):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

        def open_steps(inst_id):
            return sorted(t["step_key"] for t in wf.state(inst_id)["open_tasks"])

        def task(inst_id, step):
            return next(t for t in wf.state(inst_id)["open_tasks"] if t["step_key"] == step)["id"]

        def act(inst_id, step, who, decision="approve", reason=None, data=None):
            return wf.act(task(inst_id, step), U(who), decision, reason, data)

        # ---- 3. engine ----------------------------------------------------------
        promo = {"kind": "promotion", "change_pct": 25}
        i1 = wf.start("p24_job_change", "employee", emp["HT-1"], U("ht.mgr"), promo)["id"]
        check("P2.4 starts at eligibility", open_steps(i1) == ["eligibility"])
        inst = c.execute("SELECT version, definition_json FROM hrm_wf_instances WHERE id=?", (i1,)).fetchone()
        check("instance pins the definition version", inst["version"] == PROCESSES["p24_job_change"]["version"]
              and '"eligibility"' in inst["definition_json"])
        for step, who in (("eligibility", "ht.pers"), ("hr_manager", "ht.hrm"),
                          ("factory_manager", "ht.fm"), ("update_record", "ht.pers")):
            r = act(i1, step, who)
            check(f"P2.4 approve path: {step} by {who}", r["ok"], r)
        s = wf.state(i1)
        check("P2.4 approve path reaches end", s["status"] == "completed" and s["outcome"] == "changed", s)

        i2 = wf.start("p24_job_change", "employee", emp["HT-1"], U("ht.mgr"), promo)["id"]
        act(i2, "eligibility", "ht.pers")
        act(i2, "hr_manager", "ht.hrm")
        r = act(i2, "factory_manager", "ht.fm", "reject", "over budget")
        check("P2.4 factory_manager reject goes back to hr_manager",
              r["ok"] and open_steps(i2) == ["hr_manager"], (r, open_steps(i2)))
        r = act(i2, "hr_manager", "ht.hrm", "reject", "")
        check("reject without a reason is refused", r == {"ok": False, "error": "reason_required"}, r)
        r = act(i2, "hr_manager", "ht.hrm", "reject", "recheck policy")
        check("P2.4 hr_manager reject goes back to eligibility", open_steps(i2) == ["eligibility"])

        i3 = wf.start("p24_job_change", "employee", emp["HT-1"], U("ht.mgr"), {"kind": "transfer"})["id"]
        act(i3, "eligibility", "ht.pers")
        act(i3, "hr_manager", "ht.hrm")
        check("P2.4 transfer (not above threshold) skips the Factory Manager",
              open_steps(i3) == ["update_record"], open_steps(i3))

        i4 = wf.start("p24_job_change", "employee", emp["HT-1"], U("ht.mgr"), promo)["id"]
        r = act(i4, "eligibility", "ht.pers", "reject", "not in policy")
        s = wf.state(i4)
        check("reject with notify_end closes the request", r["ok"] and s["status"] == "rejected", s)
        bell = c.execute("SELECT target_user FROM notifications WHERE ext_key LIKE ?",
                         (f"hrm:end:{i4}:%",)).fetchall()
        check("notify_end rings the requester and the employee",
              {b["target_user"] for b in bell} == {"ht.mgr", "ht.req"}, [dict(b) for b in bell])

        # parallel group: before_day1 has three recruiter tasks
        i5 = wf.start("p14_onboarding", "employee", emp["HT-1"], U("ht.rec"), {})["id"]
        check("parallel group opens all members",
              open_steps(i5) == ["email_hiring_manager", "email_transport", "welcome_email"], open_steps(i5))
        act(i5, "welcome_email", "ht.rec")
        act(i5, "email_transport", "ht.rec")
        check("parallel group waits for every member",
              open_steps(i5) == ["email_hiring_manager"], open_steps(i5))
        act(i5, "email_hiring_manager", "ht.rec")
        check("parallel group moves on once all are done", open_steps(i5) == ["doc_review"], open_steps(i5))
        act(i5, "doc_review", "ht.rec")
        check("next parallel group (day 1) opens three owners",
              open_steps(i5) == ["contract_fingerprint", "equipment", "orientation"], open_steps(i5))
        for step, who in (("equipment", "ht.it"), ("contract_fingerprint", "ht.pers"), ("orientation", "ht.trn")):
            act(i5, step, who)
        t = wf.state(i5)["open_tasks"][0]
        check("manager_of:subject resolves through manager_employee_id -> users.employee_id",
              t["step_key"] == "buddy_plan" and t["assignee_user_id"] == uid["ht.mgr"], t)

        # condition skip: P1.1 'match' skips the whole approval chain
        i6 = wf.start("p11_requisition", "requisition", 1, U("ht.mgr"), {})["id"]
        r = act(i6, "check", "ht.rec", data={"match": True})
        s = wf.state(i6)
        check("P1.1 match skips the approval chain to end", s["status"] == "completed" and not s["open_tasks"], s)
        skipped = [h["from_step"] for h in wf.history(i6) if h["action"] == "skip"]
        check("the skipped steps are logged", skipped == ["justify", "recruiter_review", "hr_manager",
                                                           "budget", "factory_manager", "ceo"], skipped)
        i7 = wf.start("p11_requisition", "requisition", 2, U("ht.mgr"), {})["id"]
        act(i7, "check", "ht.rec", data={"match": False})
        t = wf.state(i7)["open_tasks"][0]
        check("P1.1 no match asks the requester for a justification",
              t["step_key"] == "justify" and t["assignee_user_id"] == uid["ht.mgr"], t)

        # self approval: HR manager raising a change cannot approve it at the HR step
        i8 = wf.start("p24_job_change", "employee", emp["HT-3"], U("ht.hrm"), promo)["id"]
        act(i8, "eligibility", "ht.pers")
        r = act(i8, "hr_manager", "ht.hrm")
        check("self-approval is refused", r == {"ok": False, "error": "self_approval"}, r)
        r = act(i8, "hr_manager", "ht.plain")
        check("a non-assignee is refused", r == {"ok": False, "error": "not_assignee"}, r)
        r = act(i8, "hr_manager", "ht.fm")
        check("a holder of another role is refused", r == {"ok": False, "error": "not_assignee"}, r)

        # delegation
        today = date.today()
        c.execute("INSERT INTO hrm_delegations (from_user_id, to_user_id, start_date, end_date, active, "
                  "created_at) VALUES (?,?,?,?,1,'2026-01-01')",
                  (uid["ht.hrm"], uid["ht.deleg"], str(today - timedelta(days=1)), str(today + timedelta(days=1))))
        c.commit()
        mine = [t["instance_id"] for t in wf.pending_for(U("ht.deleg"))]
        check("pending_for includes tasks delegated to me", i8 in mine, mine)
        tid = task(i8, "hr_manager")
        r = wf.act(tid, U("ht.deleg"), "approve")
        check("an active delegate may act", r["ok"], r)
        row = c.execute("SELECT delegated_from, acted_by FROM hrm_wf_tasks WHERE id=?", (tid,)).fetchone()
        check("the delegation is recorded on the task",
              row["delegated_from"] == uid["ht.hrm"] and row["acted_by"] == uid["ht.deleg"], dict(row))
        r = wf.act(tid, U("ht.deleg"), "approve")
        check("acting twice on the same task is refused", r == {"ok": False, "error": "closed"}, r)
        c.execute("UPDATE hrm_delegations SET end_date=?", (str(today - timedelta(days=1)),))
        c.commit()
        check("an expired delegation gives nothing",
              not [t for t in wf.pending_for(U("ht.deleg")) if t["assignee_role"] == "hr_manager"])

        # pending_for + history + bell
        fm_pending = {t["instance_id"] for t in wf.pending_for(U("ht.fm"))}
        check("pending_for(factory manager) = the instances at the FM step", fm_pending == {i8}, fm_pending)
        acts = [h["action"] for h in wf.history(i2)]
        check("history records every transition in order",
              acts[:2] == ["start", "enter"] and acts.count("reject") == 2, acts)
        b = c.execute("SELECT COUNT(*) AS n, COUNT(DISTINCT ext_key) AS d FROM notifications "
                      "WHERE module='hrm' AND target_user='ht.fm'").fetchone()
        check("the next assignee is rung, once per task", b["n"] >= 1 and b["n"] == b["d"], dict(b))

        # fallback when nobody can be found
        i9 = wf.start("p25_exit", "employee", emp["HT-5"], U("ht.hrm"), {})["id"]
        t = wf.state(i9)["open_tasks"][0]
        check("manager_of with no link falls back to role:hr_manager",
              t["assignee_role"] == "hr_manager" and t["assignee_user_id"] is None, t)
        check("the fallback is logged", any(h["action"] == "assignee_fallback" for h in wf.history(i9)))
        check("overdue() lists nothing before the SLA", i9 not in {t["instance_id"] for t in wf.overdue()})
        check("overdue() lists it after the SLA",
              i9 in {t["instance_id"] for t in wf.overdue("2999-01-01 00:00:00")})

        # ---- 4. RBAC -----------------------------------------------------------
        R = sec.ROLES
        check("factory_manager / ceo reused, still procurement signers",
              "proc_approve" in R["factory_manager"]["perms"] and "hrm_changes_approve" in R["factory_manager"]["perms"]
              and "proc_approve" in R["ceo"]["perms"])
        check("new HR roles exist", all(k in R for k in ("hr_manager", "payroll_maker", "hr_admin", "hr_auditor")))
        check("PPL_ROLE_PERMS merged (hr_officer gets ppl_approve)", "ppl_approve" in R["hr_officer"]["perms"])
        check("PPL merge did not widen production_manager past ppl_manage",
              "ppl_manage" in R["production_manager"]["perms"] and "ppl_approve" not in R["production_manager"]["perms"])
        check("every hrm permission is registered", all(p in sec.PERMISSIONS for p in
                                                        sum((v["perms"] for v in R.values()), []) if p != "*"))
        check("an employee link grants hrm_self", sec.user_has_permission(U("ht.req"), "hrm_self")
              and not sec.user_has_permission(U("ht.plain"), "hrm_self"))

        # ---- 5. pages ----------------------------------------------------------
        c.close()

        def client(name):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[name], 0, "tok"
            return cli

        hr, plain, staff = client("ht.hrm"), client("ht.plain"), client("ht.req")
        r = hr.get("/hr/")
        check("/hr renders 200 for an HR user", r.status_code == 200, r.status_code)
        html = r.get_data(as_text=True)
        check("hub links live areas and marks the rest", 'hrm.hub.coming' in html and "/hr/approvals" in html)
        check("nav shows HR for an HR user", 'data-i18n="nav.hrm_hub"' in html)
        r = plain.get("/hr/")
        # a plain account is procurement-only (proc_scope), so it is bounced rather than shown a 403
        check("/hr is refused to a plain user", r.status_code in (302, 403), r.status_code)
        check("/hr/approvals is refused to a plain user", plain.get("/hr/approvals").status_code in (302, 403))
        r = staff.get("/hr/")
        check("/hr opens for an employee-linked user (self-service)", r.status_code == 200, r.status_code)
        from app.proc_scope import is_procurement_only
        check("hrm_self does not pull a plain employee out of procurement-only scope",
              is_procurement_only(U2(app, "ht.req")) and is_procurement_only(U2(app, "ht.plain")))
        r = client("ht.mgr").get("/hr/approvals")
        check("a procurement-only direct manager still reaches their HR inbox", r.status_code == 200, r.status_code)
        with app.app_context():
            from app.services import bell_scope
            mine = [n["title"] for n in bell_scope.bell_rows(get_db(), U2(app, "ht.mgr"))]
        check("... and their HR bell rows", "HR request rejected" in mine, mine)
        r = client("ht.fm").get("/hr/approvals")
        check("/hr/approvals lists my tasks", r.status_code == 200 and "hrm.proc.p24_job_change" in r.get_data(as_text=True))
        tid = next(t["id"] for t in wf.pending_for(U2(app, "ht.fm")) if t["instance_id"] == i8)
        r = client("ht.fm").post(f"/hr/approvals/{tid}", data={"_csrf": "tok", "decision": "approve"})
        check("approve via the inbox (POST + CSRF)", r.status_code == 302
              and wf.state(i8)["open_tasks"][0]["step_key"] == "update_record")
        r = client("ht.fm").post(f"/hr/approvals/{tid}", data={"decision": "approve"})
        check("POST without CSRF is refused", r.status_code in (400, 403), r.status_code)
        check("/my-work lists HR tasks", "hrm.mywork.tasks" in client("ht.pers").get("/my-work").get_data(as_text=True))
        check("/hr/settings/org forbidden to non-admin HR personnel",
              client("ht.pers").get("/hr/settings/org").status_code == 403)
        check("/hr/settings/org refused to a plain user", plain.get("/hr/settings/org").status_code in (302, 403))
        adm = client("ht.admin")
        check("/hr/settings/org opens for hr_admin", adm.get("/hr/settings/org?kind=grades").status_code == 200)
        adm.post("/hr/settings/org", data={"_csrf": "tok", "kind": "locations", "name_en": "Demo Plant 1"})
        adm.post("/hr/settings/org", data={"_csrf": "tok", "kind": "locations", "name_en": "demo plant 1"})
        with app.app_context():
            n = get_db().execute("SELECT COUNT(*) AS n FROM hrm_locations").fetchone()["n"]
        check("org add works and refuses a duplicate name", n == 1, n)
        r = hr.get("/search?q=Demo%20Cutting")
        check("global search finds a department", '"department"' in r.get_data(as_text=True), r.status_code)
        r = staff.get("/search?q=Demo%20Cutting")
        check("department search is perm-gated", '"department"' not in r.get_data(as_text=True))

    print("\n%s — %d failure(s)" % ("PASS" if not FAIL else "FAIL", len(FAIL)))
    return 0 if not FAIL else 1


def U2(app, name):
    from app.db import get_db
    c = get_db()
    try:
        return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(run())
