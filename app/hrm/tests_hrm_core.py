"""HR module phase 0 — schema, process definitions, workflow engine, pages.

    python -m app.hrm.tests_hrm_core

Runs on a throw-away SQLite DB. Demo data only (generic names, no real staff).
"""
import os
import re
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []
ROOT = Path(__file__).resolve().parents[2]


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
                                 ("HT-5", None, None),
                                 # Excel-style whitespace: tab / NBSP / double space must still link
                                 ("HT-6", "Demo Sewing\t", "Line A"), ("HT-7", "Demo  Cutting ", "Table 1")):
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
                ("ht.it", "it_onboarding", None, None), ("ht.trn", "hr_training", None, None),
                # ht.hrm2: an HR manager who is also employee HT-4; ht.typo typed HT-3 at signup (unverified)
                ("ht.hrm2", "hr_manager", "HT-4", None), ("ht.typo", "normal_user", "HT-3", None),
                ("ht.ta", "hr_ta_officer", None, None), ("ht.itsm", "itsm_user", "HT-5", None)):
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
        d_of = {r["employee_code"]: r["dept_id"] for r in rows}
        check("backfill: tab / NBSP / double-space text links to the same department",
              d_of["HT-6"] == d_of["HT-1"] and d_of["HT-7"] == d_of["HT-3"], d_of)
        # HR renames a backfilled department; a reboot must not bring the old name back
        c.execute("UPDATE hrm_departments SET name_en='Demo Sewing Hall' WHERE id=?", (d_of["HT-1"],))
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted) "
                  "VALUES ('HT-8', 'Demo HT-8', ' demo SEWING', 1, 0)")
        c.commit()
        n_dept = c.execute("SELECT COUNT(*) AS n FROM hrm_departments").fetchone()["n"]
        schema.create_and_seed(c)
        check("backfill after an HR rename: no resurrected department",
              c.execute("SELECT COUNT(*) AS n FROM hrm_departments").fetchone()["n"] == n_dept)
        check("backfill after an HR rename: new text still links to the renamed department",
              c.execute("SELECT dept_id FROM prob_employees WHERE employee_code='HT-8'").fetchone()["dept_id"]
              == d_of["HT-1"])
        # HT-1's manager is HT-2 (ht.mgr); HT-5 has no manager at all
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["HT-2"], emp["HT-1"]))
        c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["HT-2"], emp["HT-3"]))
        c.commit()

        # ---- identity: only an HR-verified link counts -----------------------
        from app.hrm import services as hsvc

        def U(name):
            return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())

        check("a plain user cannot set an employee link",
              hsvc.link_user(emp["HT-1"], uid["ht.req"], U("ht.plain")) == (False, "forbidden"))
        check("a typed employee_id alone links nobody (no hrm_self, no resolution)",
              wf._user_of_employee(c, emp["HT-3"]) is None and not sec.user_has_permission(U("ht.typo"), "hrm_self"))
        for code, un in (("HT-1", "ht.req"), ("HT-2", "ht.mgr"), ("HT-4", "ht.hrm2"), ("HT-5", "ht.itsm")):
            ok = hsvc.link_user(emp[code], uid[un], U("ht.admin"))
            check(f"HR admin links {code} -> {un}", ok == (True, None), ok)
        check("the verified link resolves", wf._user_of_employee(c, emp["HT-1"]) == uid["ht.req"])
        check("nobody links their own account",
              hsvc.link_user(emp["HT-3"], uid["ht.admin"], U("ht.admin")) == (False, "self_link"))
        check("a scope-locked itsm_user gets no hrm_self even when linked",
              not sec.user_has_permission(U("ht.itsm"), "hrm_self"))

        # ---- 2. definitions ----------------------------------------------------
        v = validate_all()
        check("validator passes for all 9 processes", len(v) >= 9 and not any(v.values()), v)   # lane B adds p22_request, lane C p23a
        bad = {"version": 1, "start": "a", "steps": [
            {"key": "a", "assignee": "role:x", "kind": "task", "on_approve": "b", "on_reject": "goto:zz"},
            {"key": "b", "assignee": "role:x", "kind": "task", "on_approve": "b", "on_reject": None}]}
        from app.hrm.processes import validate
        errs = validate(bad)
        check("validator catches a missing goto target", any("zz" in e for e in errs), errs)
        bad["steps"][0]["on_reject"] = None
        check("validator catches a loop that never reaches end",
              any("cannot reach end" in e for e in validate(bad)), validate(bad))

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
        check("P2.4 notify_end rings the manager only (deck R8), never the employee",
              {b["target_user"] for b in bell} == {"ht.mgr"}, [dict(b) for b in bell])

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
        check("manager_of:subject resolves through manager_employee_id -> verified link",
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
        i8b = wf.start("p24_job_change", "employee", emp["HT-3"], U("ht.mgr"), promo)["id"]
        act(i8b, "eligibility", "ht.pers")
        check("a delegate without approve rights gets nothing", wf.pending_for(U("ht.deleg")) == [])
        c.execute("UPDATE users SET extra_perms='[\"hrm_changes_approve\"]' WHERE username='ht.deleg'")
        c.commit()
        mine = [t["instance_id"] for t in wf.pending_for(U("ht.deleg"))]
        check("pending_for includes tasks delegated to me", i8b in mine, mine)
        check("... but not the delegator's own request", i8 not in mine, mine)
        r = act(i8, "hr_manager", "ht.deleg")
        check("a delegate cannot approve the delegator's own request", r == {"ok": False, "error": "self_approval"}, r)
        tid = task(i8b, "hr_manager")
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
        check("pending_for(factory manager) = the instances at the FM step", fm_pending == {i8b}, fm_pending)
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

        # subject self-approval: HR manager ht.hrm2 is employee HT-4; his own promotion
        i10 = wf.start("p24_job_change", "employee", emp["HT-4"], U("ht.mgr"), {"kind": "promotion", "change_pct": 5})["id"]
        act(i10, "eligibility", "ht.pers")
        r = act(i10, "hr_manager", "ht.hrm2")
        check("the subject employee cannot approve his own promotion", r == {"ok": False, "error": "self_approval"}, r)
        check("... and it is not in his inbox", i10 not in {t["instance_id"] for t in wf.pending_for(U("ht.hrm2"))})
        check("another HR manager can", act(i10, "hr_manager", "ht.hrm")["ok"])
        # a role 'task' step of a case about me (ER case, own selection) never reaches my inbox / counts
        i10e = wf.start("p8_er_case", "er_case", 999001, U("ht.hrm"), {"employee_id": emp["HT-4"]})["id"]
        check("the subject never sees his own ER case step through his role",
              i10e not in {t["instance_id"] for t in wf.pending_for(U("ht.hrm2"))}
              and i10e in {t["instance_id"] for t in wf.pending_for(U("ht.hrm"))})
        t10e = c.execute("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", (i10e,)).fetchone()["id"]
        check("... nor can he act on it (act() keeps the same rule)",
              wf.act(t10e, U("ht.hrm2"), "approve") == {"ok": False, "error": "self_approval"})
        c.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=?", (i10e,))
        c.execute("UPDATE hrm_wf_instances SET status='cancelled' WHERE id=?", (i10e,))
        c.commit()
        i10b = wf.start("p24_job_change", "employee", emp["HT-3"], U("ht.mgr"), {"kind": "promotion", "change_pct": 5})["id"]
        inst10b = c.execute("SELECT * FROM hrm_wf_instances WHERE id=?", (i10b,)).fetchone()
        check("an unverified typed claim on the subject still blocks that user",
              uid["ht.typo"] in wf._blocked(c, inst10b, {}))

        # a person-resolved decision that lands on the requester routes to role:hr_manager
        i11 = wf.start("p22_attendance", "employee", emp["HT-1"], U("ht.mgr"), {})["id"]
        r = act(i11, "capture", "ht.ta", data={"exception": "1", "change_pct": 99})
        ctx11 = wf.state(i11)["context"]
        check("act() data: only the step's own flags are taken",
              ctx11.get("exception") is True and "change_pct" not in ctx11, ctx11)
        act(i11, "justification", "ht.req")
        t = wf.state(i11)["open_tasks"][0]
        check("manager_review on the requester's own team falls back to role:hr_manager (no dead lock)",
              t["step_key"] == "manager_review" and t["assignee_user_id"] is None
              and t["assignee_role"] == "hr_manager", t)
        check("... and the reroute is logged", any(h["action"] == "assignee_fallback" and "requester" in (h["reason"] or "")
                                                   for h in wf.history(i11)))
        act(i11, "manager_review", "ht.hrm", "reject", "not justified")
        bell = {b["target_user"] for b in c.execute("SELECT target_user FROM notifications WHERE ext_key LIKE ?",
                                                     (f"hrm:end:{i11}:%",)).fetchall()}
        check("P2.2 reject rings the employee (deck: notify employee)", "ht.req" in bell, bell)

        # P2.4 threshold rules (owner decision 2026-11-29)
        th = {"p24_fm_threshold_pct": "10"}
        cases = [({"kind": "transfer"}, False), ({"kind": "transfer", "change_pct": 0}, False),
                 ({"kind": "transfer", "change_pct": 30}, True), ({"change_pct": 30}, True), ({}, True),
                 ({"kind": "other", "change_pct": 1}, True), ({"kind": "promotion", "change_pct": 5}, False),
                 ({"kind": "salary", "change_pct": 25}, True), ({"kind": "promotion", "change_pct": "x"}, True),
                 ({"kind": "promotion"}, True), ({"kind": "salary", "change_pct": ""}, True)]
        bad_th = [cx for cx, want in cases if wf._above_threshold(cx, th) != want]
        check("above_threshold: unpaid transfer stops at HR, missing/unknown kind goes to the FM", not bad_th, bad_th)
        check("notice_served unset runs the notice deduction (stricter side)",
              wf.CONDITIONS["not_notice_served"]({}, {}))
        check("a definition with a bad notify is caught",
              any("bad notify" in e for e in validate({"version": 1, "start": "a", "steps": [
                  {"key": "a", "assignee": "role:x", "kind": "task", "on_approve": "end",
                   "on_reject": "notify_end", "notify": ["boss"]}]})))

        # _settings never touches the caller's transaction
        c.execute("INSERT INTO hrm_locations (name_en, active) VALUES ('Demo pending row', 1)")
        st_before = wf._settings()
        c.commit()
        check("_settings reads on its own connection and leaves the caller's write in place",
              st_before.get("p24_fm_threshold_pct") == "10" and c.execute(
                  "SELECT COUNT(*) AS n FROM hrm_locations WHERE name_en='Demo pending row'").fetchone()["n"] == 1)
        c.execute("DELETE FROM hrm_locations")
        c.commit()

        # parallel group: the last two members completed at the same moment -> exactly one advance
        import threading
        i13 = wf.start("p14_onboarding", "employee", emp["HT-1"], U("ht.rec"), {})["id"]
        for stp in ("welcome_email", "email_transport", "email_hiring_manager", "doc_review"):
            act(i13, stp, "ht.rec")
        act(i13, "orientation", "ht.trn")
        pair = [(task(i13, "equipment"), U("ht.it")), (task(i13, "contract_fingerprint"), U("ht.pers"))]
        res = []

        def _go(tid_, who_):
            with app.app_context():
                res.append(wf.act(tid_, who_, "approve"))

        ths = [threading.Thread(target=_go, args=p) for p in pair]
        for th_ in ths:
            th_.start()
        for th_ in ths:
            th_.join()
        check("parallel double-complete: both acts succeed", all(x["ok"] for x in res), res)
        check("parallel double-complete: the group advances exactly once", open_steps(i13) == ["buddy_plan"],
              open_steps(i13))
        check("parallel double-complete: a repeat on a done member is refused",
              wf.act(pair[0][0], pair[0][1], "approve") == {"ok": False, "error": "closed"})

        # ---- 4. RBAC -----------------------------------------------------------
        R = sec.ROLES
        check("factory_manager / ceo reused, still procurement signers",
              "proc_approve" in R["factory_manager"]["perms"] and "hrm_changes_approve" in R["factory_manager"]["perms"]
              and "proc_approve" in R["ceo"]["perms"])
        check("new HR roles exist", all(k in R for k in ("hr_manager", "payroll_maker", "hr_admin", "hr_auditor")))
        widened = {r: [p for p in R[r]["perms"] if p.startswith("ppl_")] for r in
                   ("section_head", "department_manager", "production_manager", "hr_officer", "hr_probation_admin")}
        check("existing line-manager / probation roles gained no /people access",
              not any(widened.values()), widened)
        from app.hrm.constants import HRM_ROLE_LABELS
        old_with_hrm = {k for k, v in R.items() if k not in HRM_ROLE_LABELS
                        and any(p.startswith("hrm_") for p in v["perms"])}
        check("only factory_manager / ceo among existing roles hold hrm_* (their HR approvals)",
              old_with_hrm == {"factory_manager", "ceo"}, old_with_hrm)
        import json as _json
        _dicts = [_json.loads((Path(__file__).resolve().parents[1] / "static" / "i18n" / f"{l}.json").read_text(encoding="utf-8"))
                  for l in ("en", "ar", "tr")]
        _miss = [k for k in PROCESSES for d in _dicts if f"hrm.proc.{k}" not in d]
        check("every process has an hrm.proc title in en/ar/tr (inbox, /hr/me, matrix)", not _miss, _miss)
        _miss = [s["key"] for s in PROCESSES["p21_employee_file"]["steps"] for d in _dicts
                 if f"hrm.core.step.help.{s['key']}" not in d]
        check("every employee-file step has its help line in en/ar/tr (QA crawl: open_file)", not _miss, _miss)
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
        # lanes E-J made every remaining area live, so no card is left "coming in phase N" for HR
        check("hub links live areas", "/hr/approvals" in html and "/hr/perf" in html and "/hr/reports" in html)
        check("a live hub card carries no 'Phase N' tag", 'data-i18n="hrm.hub.phase"' not in html)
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
        # the bell shows HR rows in the reader's language (stored English, translated on the way out)
        with app.app_context():
            from app.approvals.notif_text import localise_rows
            rows = [n for n in bell_scope.bell_rows(get_db(), U2(app, "ht.mgr")) if n["title"] == "HR request rejected"]
            ar, tr, en = localise_rows(rows, "ar")[0], localise_rows(rows, "tr")[0], localise_rows(rows, "en")[0]
            import json as _j
            proc_ar = [v for k, v in _j.load(open(ROOT / "app/static/i18n/ar.json", encoding="utf-8")).items()
                       if k.startswith("hrm.proc.")]
        check("HR bell row in Arabic: title and the process name translated",
              ar["title"] == "تم رفض طلب الموارد البشرية" and any(ar["message"] == f"تم رفض {p} HT-1: not justified" for p in proc_ar), ar)
        check("the rejection bell carries the number, the typed reason and a link to the record (j1-12)",
              en["message"].endswith("HT-1 was rejected: not justified") and en["link"], en)
        check("HR bell row in Turkish", tr["title"] == "İK talebi reddedildi" and "reddedildi" in tr["message"], tr)
        check("HR bell row in English is shown as stored", en["title"] == "HR request rejected")
        import ast as _ast
        from app.hrm.bell_text import TITLES as _BT, _BODIES as _BB
        _calls = {"bell", "to_users", "to_perm", "_bell_employee", "_bell_handlers", "_bell_emp", "_bell_user",
                  "_bell_perm", "bell_role"}
        _miss = []
        for _p in sorted((ROOT / "app" / "hrm").rglob("*.py")):
            if _p.name.startswith("tests_"):
                continue
            for _n in _ast.walk(_ast.parse(_p.read_text(encoding="utf-8"))):
                if isinstance(_n, _ast.Call) and (getattr(_n.func, "attr", None) or getattr(_n.func, "id", None)) in _calls:
                    for _a in _n.args:
                        for _s in ([_a.body, _a.orelse] if isinstance(_a, _ast.IfExp) else [_a]):
                            v = getattr(_s, "value", None)
                            if (isinstance(_s, _ast.Constant) and isinstance(v, str) and v[:1].isupper()
                                    and not v.startswith(("hrm", "/")) and v not in _BT
                                    and not any(rx.fullmatch(v) for rx, *_ in _BB)):
                                _miss.append(f"{_p.name}:{_n.lineno} {v}")
        check("every literal HR bell title / text has an Arabic and Turkish form (app/hrm/bell_text.py)",
              not _miss, _miss[:8])
        r = client("ht.fm").get("/hr/approvals")
        check("/hr/approvals lists my tasks", r.status_code == 200 and "hrm.proc.p24_job_change" in r.get_data(as_text=True))
        tid = next(t["id"] for t in wf.pending_for(U2(app, "ht.fm")) if t["instance_id"] == i8b)
        r = client("ht.fm").post(f"/hr/approvals/{tid}", data={"_csrf": "tok", "decision": "approve",
                                                               "change_pct": "0"})
        check("approve via the inbox (POST + CSRF)", r.status_code == 302
              and wf.state(i8b)["open_tasks"][0]["step_key"] == "update_record")
        check("the inbox cannot write context outside the step's flags",
              wf.state(i8b)["context"]["change_pct"] == 25, wf.state(i8b)["context"])
        # HR lane D: P1.1-P1.4 steps are acted on their record page (their gates), so the inbox
        # flags are exercised on P2.2 'exception', and P1.1 is checked to be refused here
        i12 = wf.start("p22_attendance", "employee", emp["HT-1"], U2(app, "ht.mgr"), {})["id"]
        tid = wf.state(i12)["open_tasks"][0]["id"]
        r = client("ht.ta").get("/hr/approvals")
        check("the inbox shows the step's yes/no flag", 'data-i18n="hrm.flag.exception"' in r.get_data(as_text=True))
        client("ht.ta").post(f"/hr/approvals/{tid}", data={"_csrf": "tok", "decision": "approve",
                                                           "sets": "exception", "exception": "1"})
        check("a ticked flag from the inbox reaches the engine (P2.2 exception -> justification)",
              wf.state(i12)["context"].get("exception") is True
              and wf.state(i12)["current_step"] == "justification", wf.state(i12))
        i13 = wf.start("p11_requisition", "requisition", 3, U2(app, "ht.mgr"), {})["id"]
        t13 = wf.state(i13)["open_tasks"][0]["id"]
        r = client("ht.rec").post(f"/hr/approvals/{t13}", data={"_csrf": "tok", "decision": "approve",
                                                                "sets": "match", "match": "1"})
        check("the inbox refuses P1.1 (acted on the requisition page)", r.status_code == 302
              and wf.state(i13)["status"] == "open", wf.state(i13))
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

    _contracts(app, emp["HT-1"], emp["HT-2"])
    print("\n%s — %d failure(s)" % ("PASS" if not FAIL else "FAIL", len(FAIL)))
    return 0 if not FAIL else 1


def _contracts(app, e1, e2):
    """Shared lane contracts (app/hrm/contracts.py)."""
    from decimal import Decimal as D
    from app.db import get_db
    from app.hrm import contracts as k
    with app.app_context():
        c = get_db()
        k.set_salary(c, e1, "basic", "5000", "2026-01-01", source="import")
        k.set_salary(c, e1, "allow_transport", 300, "2026-01-01", source="import")
        k.set_salary(c, e1, "basic", "5500.005", "2026-07-01", change_id=7, source="change")
        c.commit()
        from decimal import InvalidOperation
        for junk in ("3 years", "NaN", "Infinity"):
            try:
                k.days(junk)
                bad = None
            except Exception as e:  # noqa: BLE001
                bad = e
            check(f"days({junk!r}) raises a ValueError that is still an InvalidOperation (QA crawl)",
                  isinstance(bad, ValueError) and isinstance(bad, InvalidOperation), repr(bad))
        check("money() still parses a plain amount", k.money("12.345") == D("12.35"))
        check("salary_on before the raise", k.salary_on(c, e1, "2026-06-30")["basic"]["amount"] == D("5000.00"))
        s = k.salary_on(c, e1, date(2026, 7, 1))
        check("salary_on after the raise, ROUND_HALF_UP", s["basic"]["amount"] == D("5500.01"), s)
        check("salary_on keeps untouched components", s["allow_transport"]["amount"] == D("300.00"))
        check("salary_on before hire is empty", k.salary_on(c, e1, "2025-12-31") == {})
        check("set_salary closed the old row the day before",
              c.execute("SELECT valid_to FROM hrm_salaries WHERE employee_id=? AND component='basic' "
                        "AND valid_from='2026-01-01'", (e1,)).fetchone()["valid_to"] == "2026-06-30")
        try:
            k.set_salary(c, e1, "basic", 1.1, "2026-08-01")
            check("money refuses float", False)
        except TypeError:
            check("money refuses float", True)

        c.execute("INSERT INTO hrm_att_periods (period, status) VALUES ('2026-07', 'open')")
        c.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, "
                  "unpaid_leave_days, penalties_days, late_minutes, ot_minutes_json) "
                  "VALUES (?, '2026-07', '24.5', '1', '0', '0.5', 35, '{\"ot_normal\": 120}')", (e1,))
        c.commit()
        check("closed_totals is None while the period is open", k.closed_totals(c, "2026-07") is None)
        check("closed_totals is None for an unknown period", k.closed_totals(c, "2026-08") is None)
        c.execute("UPDATE hrm_att_periods SET status='closed', closed_by='ht.ta' WHERE period='2026-07'")
        c.commit()
        t = k.closed_totals(c, "2026-07")
        check("closed_totals after close", t and t[e1]["worked_days"] == D("24.5")
              and t[e1]["ot_minutes"] == {"ot_normal": 120} and t[e1]["late_minutes"] == 35, t)

        k.leave_entry(c, e1, "annual", "accrual", "21", "2026-01-01")
        k.leave_entry(c, e1, "annual", "taken", "3", "2026-03-10", ref="leave:1")
        k.leave_entry(c, e1, "annual", "adjust", "-1.5", "2026-05-01")
        k.leave_entry(c, e2, "annual", "accrual", "15", "2026-01-01")
        c.commit()
        check("leave_balance: accrual - taken + adjust", k.leave_balance(c, e1, "annual", "2026-12-31") == D("16.5"))
        check("leave_balance honours on_date", k.leave_balance(c, e1, "annual", "2026-02-01") == D("21"))
        check("leave_balance: other employee / type isolated",
              k.leave_balance(c, e2, "annual", "2026-12-31") == D("15")
              and k.leave_balance(c, e1, "sick", "2026-12-31") == 0)
        k.leave_entry(c, e1, "annual", "payout", "16.5", "2026-12-31", ref="exit:1")
        check("payout is stored negative", k.leave_balance(c, e1, "annual", "2026-12-31") == 0)

        k.add_event(c, e1, "hired", "2026-01-01", ref="import")
        k.add_event(c, e1, "exited", "2026-12-31", ref="exit:1")
        k.add_event(c, e2, "changed", "2026-07-01", ref="change:7")
        c.commit()
        check("events by employee", [e["kind"] for e in k.events(c, employee_id=e1)] == ["hired", "exited"])
        check("events by kind + date range",
              len(k.events(c, kind="exited", date_from="2026-12-01", date_to="2026-12-31")) == 1
              and k.events(c, kind="exited", date_to="2026-11-30") == [])
        try:
            k.add_event(c, e1, "promoted", "2026-07-01")
            check("unknown event kind refused", False)
        except ValueError:
            check("unknown event kind refused", True)
        c.close()


def U2(app, name):
    from app.db import get_db
    c = get_db()
    try:
        return dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(run())
