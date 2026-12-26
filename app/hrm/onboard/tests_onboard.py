"""HR lane D — onboarding to day 90 (PPTX P1.4) self-test.

    python -m app.hrm.onboard.tests_onboard

Throw-away SQLite DB, synthetic demo data only. Covers: the deck's five phases in
the default template (and the phase/step guard), the before-day-one and day-one
parallel groups, every step's evidence gate, the checklist owners, the induction
witness rules, the probation form opening a /hr/probation case, the day-90
reminder, the not-match path (HM no -> 360 -> appeal -> decision -> written
termination) and the confirm path, IDOR on plans and /hr/me/onboarding, the
`next` redirect guard, and a render of every onboarding page.
"""
import os
import re
import sys
import tempfile
from datetime import timedelta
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_onb_"), "o.db")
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
        from app.hrm.recruit import common as rc
        from app.hrm.onboard import services as ob
        from app.hrm.onboard.schema import PHASES

        c = get_db()
        emp = {}
        for code in ("ON-HM", "ON-NEW", "ON-NEW2", "ON-NEW3"):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted) "
                      "VALUES (?,?,'Demo Cutting',1,0)", (code, "Demo " + code))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        for code in ("ON-NEW", "ON-NEW2", "ON-NEW3"):
            c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["ON-HM"], emp[code]))
        uid = {}
        for un, role, code in (("on.rec", "hr_recruiter", None), ("on.it", "it_onboarding", None),
                               ("on.pers", "hr_personnel", None), ("on.trn", "hr_training", None),
                               ("on.od", "hr_od", None), ("on.hrm", "hr_manager", None),
                               ("on.plain", "normal_user", None), ("on.buddy", "normal_user", None),
                               ("on.hm", "normal_user", "ON-HM"), ("on.emp", "normal_user", "ON-NEW")):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, employee_id, created_at) "
                      "VALUES (?, 'x', ?, ?, 1, ?, '2026-01-01')", (un, un, role, code))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
        for un, code in (("on.hm", "ON-HM"), ("on.emp", "ON-NEW")):
            c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[code]))
            c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
        c.commit()
        c.close()
        by_uid = {v: k for k, v in uid.items()}
        role_user = {"hr_recruiter": "on.rec", "it_onboarding": "on.it", "hr_personnel": "on.pers",
                     "hr_training": "on.trn", "hr_od": "on.od", "hr_manager": "on.hrm"}

        def U(n):
            conn = get_db()
            try:
                return dict(conn.execute("SELECT * FROM users WHERE id=?", (uid[n],)).fetchone())
            finally:
                conn.close()

        def q1(sql, *a):
            conn = get_db()
            try:
                r = conn.execute(sql, a).fetchone()
                return dict(r) if r else None
            finally:
                conn.close()

        def plan(pid):
            conn = get_db()
            try:
                return ob.get_plan(conn, pid)
            finally:
                conn.close()

        def open_steps(pid):
            return sorted(t["step_key"] for t in rc.wf_open_tasks(plan(pid)["wf_instance_id"])[0])

        def task(pid, step):
            return next((t for t in rc.wf_open_tasks(plan(pid)["wf_instance_id"])[0] if t["step_key"] == step), None)

        def actor(t):
            return by_uid.get(t["assignee_user_id"]) or role_user.get(t["assignee_role"])

        def act(pid, step, decision="approve", reason=None, who=None, form=None):
            t = task(pid, step)
            if not t:
                return False, "no_task"
            return ob.plan_act(pid, t["id"], U(who or actor(t)), decision, reason, form or {})

        def tick(pid, step, who=None):
            """Each open line by its own owner (the deck's split); `who` is ignored on purpose."""
            conn = get_db()
            rows = [dict(r) for r in conn.execute("SELECT id, owner FROM hrm_onb_tasks WHERE plan_id=? AND step_key=? "
                                                  "AND status='open'", (pid, step))]
            conn.close()
            pp = plan(pid)
            person = {"hiring_manager": next(iter(pp["hm_ids"]), None), "buddy": pp["buddy_user_id"],
                      "employee": pp["employee_user_id"]}
            for r in rows:
                w = role_user.get(r["owner"]) or by_uid.get(person.get(r["owner"])) or "on.rec"
                ob.task_set(pid, r["id"], U(w), True)

        real_today = rc.today

        def at(d):                      # the deck's timeline: move the Cairo 'today'
            rc.today = (lambda: d) if d else real_today

        def contract(code):
            """The signed contract on the file, and the file active (P2.1 did both)."""
            conn = get_db()
            conn.execute("INSERT INTO hrm_contracts (employee_id, contract_type, start_date, status) VALUES (?, "
                         "'fixed_term', '2026-01-01', 'active')", (emp[code],))
            conn.execute("UPDATE prob_employees SET employment_status='active', hire_date='2026-01-01' WHERE id=?", (emp[code],))
            conn.commit()
            conn.close()

        def decide_case(pid, confirm):  # HR decides the 8-criterion case in /hr/probation
            conn = get_db()
            conn.execute("UPDATE prob_cases SET status=?, final_outcome=? WHERE id=?",
                         ("approved" if confirm else "rejected", "confirm" if confirm else "not_confirm",
                          plan(pid)["probation_case_id"]))
            conn.commit()
            conn.close()

        # ---- template: exactly the deck's phases -------------------------------------
        conn = get_db()
        tpl = conn.execute("SELECT id FROM hrm_onb_templates WHERE is_default=1").fetchone()
        items = [dict(r) for r in conn.execute("SELECT * FROM hrm_onb_template_tasks WHERE template_id=?", (tpl["id"],))]
        conn.close()
        check("default template seeded", bool(items))
        check("template phases are exactly the deck's five",
              {i["phase"] for i in items} == set(PHASES) and all(i["step_key"] in ob.PHASE_STEPS[i["phase"]]
                                                                 for i in items))
        check("before day one: welcome/documents, hiring-manager and transport emails",
              {i["step_key"] for i in items if i["phase"] == "before_day1"}
              == {"welcome_email", "email_hiring_manager", "email_transport"})
        check("a line in the wrong phase is refused", ob.template_add_task(
            tpl["id"], {"phase": "day1", "step_key": "kpis", "owner": "hr_od", "title_en": "x"}, U("on.rec"))
              == (False, "bad_phase_step"))

        # ---- plan -------------------------------------------------------------------
        start = (rc.today() + timedelta(days=3)).isoformat()
        ok, pid = ob.plan_create_manual({"employee_id": emp["ON-NEW"], "start_date": start}, U("on.rec"))
        check("plan started for the new joiner", ok, pid)
        p = plan(pid)
        check("day 90 = first day + 89", p["day90_date"] == (rc.as_date(start) + timedelta(days=89)).isoformat())
        check("hiring manager taken from the reporting line", p["hiring_manager_user_id"] == uid["on.hm"])
        check("one active plan per employee", ob.plan_create_manual(
            {"employee_id": emp["ON-NEW"], "start_date": start}, U("on.rec")) == (False, "plan_exists"))
        check("before day one runs in parallel (3 emails)", open_steps(pid)
              == ["email_hiring_manager", "email_transport", "welcome_email"], open_steps(pid))

        # ---- before day one -----------------------------------------------------------
        check("email without a relay/address is not sent and ticks nothing",
              ob.send_plan_email(pid, "welcome", U("on.rec")) == (True, "skipped")
              and q1("SELECT status FROM hrm_onb_tasks WHERE plan_id=? AND step_key='welcome_email' AND "
                     "owner='hr_recruiter'", pid)["status"] == "open")
        check("step blocked while its checklist lines are open", act(pid, "welcome_email") == (False, "tasks_open"))
        rec_line = q1("SELECT id FROM hrm_onb_tasks WHERE plan_id=? AND step_key='welcome_email' AND "
                      "owner='hr_recruiter'", pid)["id"]
        emp_line = q1("SELECT id FROM hrm_onb_tasks WHERE plan_id=? AND step_key='welcome_email' AND owner='employee'",
                      pid)["id"]
        check("a plain user cannot tick the recruiter's line", ob.task_set(pid, rec_line, U("on.plain"), True)
              == (False, "forbidden"))
        check("'not applicable' needs a note", ob.task_set(pid, rec_line, U("on.rec"), "na") == (False, "reason_required"))
        check("the new joiner ticks their own line", ob.task_set(pid, emp_line, U("on.emp"), True)[0])
        check("the new joiner cannot tick the recruiter's line", ob.task_set(pid, rec_line, U("on.emp"), True)
              == (False, "forbidden"))
        ob.task_set(pid, emp_line, U("on.emp"), False)
        check("onboarding staff cannot tick a linked employee's own line (owner rule)",
              ob.task_set(pid, emp_line, U("on.it"), True) == (False, "forbidden"))
        check("the HR manager may override any line", ob.task_set(pid, emp_line, U("on.hrm"), True)[0])
        for s in ("welcome_email", "email_hiring_manager", "email_transport"):
            tick(pid, s)
        check("first email closed, the group still waits", act(pid, "welcome_email")[0] and "doc_review"
              not in open_steps(pid))
        act(pid, "email_hiring_manager")
        act(pid, "email_transport")
        check("after all three -> documents review", open_steps(pid) == ["doc_review"])

        # ---- day one -------------------------------------------------------------------
        tick(pid, "doc_review")
        act(pid, "doc_review")
        check("day one: IT/admin, contract + fingerprint, training induction in parallel",
              open_steps(pid) == ["contract_fingerprint", "equipment", "orientation"], open_steps(pid))
        hm_line = q1("SELECT id FROM hrm_onb_tasks WHERE plan_id=? AND step_key='equipment' AND owner='hiring_manager'",
                     pid)["id"]
        check("the hiring manager ticks their line", ob.task_set(pid, hm_line, U("on.hm"), True)[0])
        tick(pid, "equipment", "on.it")
        check("IT closes the equipment step", act(pid, "equipment")[0])
        tick(pid, "contract_fingerprint", "on.pers")
        check("j1-14: 'contract signed' cannot close without an active contract on the employee's file",
              act(pid, "contract_fingerprint") == (False, "contract_missing"))
        contract("ON-NEW")
        check("Personnel closes contract + fingerprint", act(pid, "contract_fingerprint")[0])
        tick(pid, "orientation", "on.trn")
        check("induction step needs a recorded induction", act(pid, "orientation") == (False, "induction_missing"))
        ob.policy_save({"effective_from": "2000-01-01", "validity_months": "12", "pass_score": "70"}, U("on.trn"))
        today = rc.today()
        base = {"employee_id": emp["ON-NEW"], "trainer": "Demo Trainer", "delivered_on": today.isoformat(),
                "language": "ar"}
        check("induction cannot be in the future", ob.record_induction(
            {**base, "delivered_on": (today + timedelta(days=1)).isoformat(), "acknowledgement": "signed"},
            U("on.trn")) == (False, "future_date"))
        check("refusal to sign needs a witness", ob.record_induction(
            {**base, "acknowledgement": "refused_to_sign"}, U("on.trn")) == (False, "witness_required"))
        check("the witness cannot be the trainer", ob.record_induction(
            {**base, "acknowledgement": "refused_to_sign", "witness": " demo  trainer "}, U("on.trn"))
              == (False, "witness_is_party"))
        check("the witness cannot be the employee", ob.record_induction(
            {**base, "acknowledgement": "unable_to_sign", "witness": "Demo ON-NEW"}, U("on.trn"))
              == (False, "witness_is_party"))
        ob.record_induction({**base, "acknowledgement": "signed", "check_score": "40"}, U("on.trn"))
        check("a failed knowledge check is no induction", act(pid, "orientation") == (False, "induction_missing"))
        conn = get_db()
        due = ob.induction_due(conn)
        conn.close()
        check("a failed induction keeps the joiner on the 'waiting for induction' list",
              any(d["employee_id"] == emp["ON-NEW"] for d in due))
        check("signed induction recorded", ob.record_induction({**base, "acknowledgement": "signed",
                                                                 "check_score": "90"}, U("on.trn"))[0])
        check("Training closes the induction step", act(pid, "orientation")[0])
        check("day one done -> buddy and 3-month plan", open_steps(pid) == ["buddy_plan"])

        # ---- week one ----------------------------------------------------------------
        tick(pid, "buddy_plan", "on.hm")
        check("buddy step needs the buddy and the plan", act(pid, "buddy_plan") == (False, "buddy_plan_missing"))
        check("plain user cannot set the buddy", ob.plan_save(pid, {"buddy_user_id": uid["on.buddy"],
                                                                   "three_month_plan": "x"}, U("on.plain"))
              == (False, "forbidden"))
        check("the employee cannot be their own buddy", ob.plan_save(
            pid, {"buddy_user_id": uid["on.emp"], "three_month_plan": "x"}, U("on.hm")) == (False, "bad_buddy"))
        check("hiring manager sets buddy + 3-month plan", ob.plan_save(
            pid, {"buddy_user_id": uid["on.buddy"], "three_month_plan": "Month 1: demo line basics"}, U("on.hm"))[0])
        check("buddy is told in the bell", q1("SELECT id FROM notifications WHERE target_user='on.buddy' AND "
                                              "module='hrm'") is not None)
        check("hiring manager closes the buddy step", act(pid, "buddy_plan")[0] and open_steps(pid) == ["kpis"])
        tick(pid, "kpis")
        check("KPIs step needs the KPIs", act(pid, "kpis") == (False, "kpis_missing"))
        check("only OD (or onboarding managers) write the KPIs", ob.plan_save(pid, {"kpis": "x"}, U("on.hm"))
              == (False, "forbidden"))
        check("IT onboarding cannot write the KPIs (narrow override)", ob.plan_save(pid, {"kpis": "x"}, U("on.it"))
              == (False, "forbidden"))
        ob.plan_save(pid, {"kpis": "Demo KPI: 90% line efficiency"}, U("on.od"))
        check("OD turns the plan into KPIs", act(pid, "kpis")[0])
        tick(pid, "training_plan")
        check("training step needs the plan", act(pid, "training_plan") == (False, "training_plan_missing"))
        ob.plan_save(pid, {"training_plan": "Demo sewing basics"}, U("on.trn"))
        act(pid, "training_plan")
        check("months 1-2: OD and HM follow-ups in parallel", open_steps(pid) == ["followup_hm", "followup_od"])
        check("the new joiner's own month-1/2 meeting lines are tracked", q1(
            "SELECT COUNT(*) AS n FROM hrm_onb_tasks WHERE plan_id=? AND phase='month1_2' AND owner='employee'",
            pid)["n"] == 2)
        tick(pid, "followup_od")
        tick(pid, "followup_hm")
        check("follow-ups cannot close before the month-2 meeting date", act(pid, "followup_od") == (False, "too_early"))
        sd = rc.as_date(start)
        at(sd + timedelta(days=60))
        act(pid, "followup_od")
        act(pid, "followup_hm")
        check("last week before day 90 -> probation form", open_steps(pid) == ["probation_form"])

        # ---- day 90 -------------------------------------------------------------------
        conn = get_db()
        n = ob.remind_day90(conn, rc.as_date(plan(pid)["day90_date"]) - timedelta(days=3))
        conn.close()
        check("day-90 reminder rings recruitment", n >= 1 and q1(
            "SELECT id FROM notifications WHERE target_user='on.rec' AND ext_key LIKE ?", f"hrm:onb:d90:{pid}:%"))
        tick(pid, "probation_form")
        check("the probation form is not sent before the last week before day 90",
              act(pid, "probation_form") == (False, "too_early"))
        at(rc.as_date(plan(pid)["day90_date"]) - timedelta(days=ob.DAY90_LEAD))
        check("someone who is not the step's assignee opens no probation case",
              ob.plan_act(pid, task(pid, "probation_form")["id"], U("on.buddy"), "approve", None, {})
              == (False, "not_assignee") and not plan(pid)["probation_case_id"])
        check("probation form step closes", act(pid, "probation_form")[0])
        p = plan(pid)
        check("the probation form is a /hr/probation case", p["probation_case_id"] and q1(
            "SELECT id FROM prob_cases WHERE id=? AND employee_id=?", p["probation_case_id"], emp["ON-NEW"]))
        th = task(pid, "hm_decision")
        check("HM decision goes to the hiring manager", th and th["assignee_user_id"] == uid["on.hm"])
        check("the employee cannot decide their own probation", act(pid, "hm_decision", who="on.emp")[0] is False)
        check("the HM decides only after HR decided the probation case",
              act(pid, "hm_decision", "reject", "targets not met") == (False, "probation_case_open"))
        decide_case(pid, confirm=False)
        check("the HM decision must agree with the case outcome",
              act(pid, "hm_decision") == (False, "case_outcome_mismatch"))
        check("HM 'no' needs a reason", act(pid, "hm_decision", "reject", "")[0] is False)
        act(pid, "hm_decision", "reject", "targets not met")
        check("HM 'no' -> 360 review", open_steps(pid) == ["eval_360"])
        check("360 step needs a rating", act(pid, "eval_360", "reject", "low") == (False, "no_360"))
        check("plain user cannot rate", ob.add_360(pid, {"relation": "peer", "score": "2"}, U("on.plain"))
              == (False, "forbidden"))
        check("recruitment cannot record 360 ratings (OD's evidence)",
              ob.add_360(pid, {"relation": "peer", "score": "2"}, U("on.rec")) == (False, "forbidden"))
        check("OD records a 360 rating", ob.add_360(pid, {"relation": "manager", "score": "2", "rater_user_id":
                                                          uid["on.hm"], "strengths": "Demo strength text"},
                                                    U("on.od"))[0])
        conn = get_db()                               # an onboarding role on the new hire's own account changes nothing
        check("the employee never sees their own confidential part, whatever onboarding role they hold",
              not ob.can_see_confidential({**U("on.emp"), "role": "hr_recruiter"}, ob.get_plan(conn, pid)))
        conn.close()
        act(pid, "eval_360", "reject", "360 confirms")
        check("360 'no' -> the employee's appeal", open_steps(pid) == ["appeal"])
        check("appeal step needs the appeal text", act(pid, "appeal", who="on.emp") == (False, "no_appeal"))

        # routes: IDOR + appeal + next guard
        def client(n):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
            return cli

        plain, me, buddy, hm, rec, hrm = (client(n) for n in ("on.plain", "on.emp", "on.buddy", "on.hm", "on.rec",
                                                               "on.hrm"))
        check("plain user: someone's plan 403", plain.get(f"/hr/onboarding/plans/{pid}").status_code == 403)
        check("buddy sees the plan they are named on", buddy.get(f"/hr/onboarding/plans/{pid}").status_code == 200)
        check("the HR manager, who may save the plan, gets the buddy list with the present one chosen",
              f'<option value="{uid["on.buddy"]}" selected' in hrm.get(f"/hr/onboarding/plans/{pid}").get_data(as_text=True))
        check("the buddy never sees the 360 ratings / comments",
              "Demo strength text" not in buddy.get(f"/hr/onboarding/plans/{pid}").get_data(as_text=True))
        check("the employee never sees the 360 ratings / comments",
              "Demo strength text" not in me.get(f"/hr/onboarding/plans/{pid}").get_data(as_text=True))
        check("onboarding HR and the hiring manager see the 360",
              "Demo strength text" in rec.get(f"/hr/onboarding/plans/{pid}").get_data(as_text=True)
              and "Demo strength text" in hm.get(f"/hr/onboarding/plans/{pid}").get_data(as_text=True))
        check("recruitment cannot write the appeal of an employee who has an account",
              ob.submit_appeal(pid, {"appeal_text": "x"}, U("on.rec")) == (False, "forbidden"))
        r = plain.post(f"/hr/onboarding/plans/{pid}/appeal", data={"_csrf": "tok", "appeal_text": "not mine"})
        check("plain user cannot appeal for someone (IDOR)", r.status_code == 403 and q1(
            "SELECT id FROM prob_appeals WHERE plan_id=?", pid) is None)
        mine = me.get("/hr/me/onboarding").get_data(as_text=True)
        check("/hr/me/onboarding shows my own plan", "Demo KPI: 90% line efficiency" in mine)
        check("/hr/me/onboarding shows nothing for someone without a plan", "Demo KPI" not in plain.get(
            "/hr/me/onboarding").get_data(as_text=True))
        r = me.post(f"/hr/onboarding/plans/{pid}/appeal", data={"_csrf": "tok", "appeal_text": "Please reconsider",
                                                                "next": "https://example.invalid/x"})
        check("the employee appeals from self-service", q1("SELECT id FROM prob_appeals WHERE plan_id=?", pid))
        check("`next` cannot redirect off-site", "example.invalid" not in (r.headers.get("Location") or ""))
        check("the employee closes the appeal step", act(pid, "appeal", who="on.emp")[0])
        ta = task(pid, "appeal_decision")
        check("the appeal is not heard by the manager who took the decision: it goes to the HR manager",
              ta["assignee_role"] == "hr_manager" and ta["assignee_user_id"] is None, ta)
        act(pid, "appeal_decision", "reject", "appeal not upheld")
        check("appeal decision recorded", q1("SELECT decision FROM prob_appeals WHERE plan_id=?", pid)["decision"]
              == "rejected")
        check("appeal 'no' -> written termination", open_steps(pid) == ["dismissal"])
        check("termination needs the letter", act(pid, "dismissal") == (False, "letter_missing"))
        check("only Personnel (or onboarding managers) write the letter",
              ob.plan_save(pid, {"letter_text": "x"}, U("on.hm")) == (False, "forbidden"))
        ob.plan_save(pid, {"letter_text": "Demo termination letter"}, U("on.pers"))
        check("j1-1: the dismissal asks for the last working day", act(pid, "dismissal") == (False, "lwd_required")
              and open_steps(pid) == ["dismissal"])
        last = (rc.today() + timedelta(days=5)).isoformat()
        check("Personnel issues the written termination", act(pid, "dismissal", form={"lwd": last})[0])
        ex = q1("SELECT * FROM hrm_exits WHERE employee_id=?", emp["ON-NEW"])
        check("j1-1: the dismissal opened the P2.5 exit (termination, that last day, linked from the plan)",
              ex and ex["kind"] == "termination" and ex["lwd"] == last and ex["status"] == "in_progress"
              and plan(pid)["exit_id"] == ex["id"] and "probation" in (ex["reason"] or ""), ex)
        check("j1-1: HR Personnel is belled about the exit", q1("SELECT id FROM notifications WHERE target_user='on.pers' "
              "AND title='Exit opened after a failed probation' AND link=?", f"/hr/exits/{(ex or {}).get('id')}"))
        p = plan(pid)
        check("plan ends dismissed", p["status"] == "completed" and p["outcome"] == "dismissed", (p["status"],
                                                                                                    p["outcome"]))

        # ---- confirm path (second joiner, no linked account) -------------------------
        def prepare(pid, code):
            ob.record_induction({**base, "employee_id": emp[code], "acknowledgement": "signed", "check_score": "90"},
                                U("on.trn"))
            check(f"{code}: onboarding staff cannot fill the HM's buddy + plan",
                  ob.plan_save(pid, {"buddy_user_id": uid["on.buddy"], "three_month_plan": "p"}, U("on.rec"))
                  == (False, "forbidden"))
            ob.plan_save(pid, {"buddy_user_id": uid["on.buddy"], "three_month_plan": "p"}, U("on.hm"))
            ob.plan_save(pid, {"kpis": "k"}, U("on.od"))
            ob.plan_save(pid, {"training_plan": "t"}, U("on.trn"))

        def walk(pid, until):
            guard = 0
            while open_steps(pid) and until not in open_steps(pid) and guard < 30:
                for s in open_steps(pid):
                    tick(pid, s)
                    act(pid, s)
                guard += 1

        at(None)
        ok, p2 = ob.plan_create_manual({"employee_id": emp["ON-NEW2"], "start_date": start}, U("on.rec"))
        prepare(p2, "ON-NEW2")
        contract("ON-NEW2")
        at(rc.as_date(plan(p2)["day90_date"]) - timedelta(days=ob.DAY90_LEAD))
        walk(p2, "hm_decision")
        check("second plan reaches the HM decision", open_steps(p2) == ["hm_decision"], open_steps(p2))
        decide_case(p2, confirm=True)
        check("the HM cannot dismiss when the case confirmed", act(p2, "hm_decision", "reject", "x")
              == (False, "case_outcome_mismatch"))
        act(p2, "hm_decision")
        check("HM 'yes' -> inform the employee", open_steps(p2) == ["inform_employee"])
        act(p2, "inform_employee")
        p = plan(p2)
        check("plan ends confirmed", p["status"] == "completed" and p["outcome"] == "confirmed")
        plan(p2)
        check("j1-13: the confirmation is on the employee's file once (date + one history line)",
              q1("SELECT confirmed_on FROM prob_employees WHERE id=?", emp["ON-NEW2"])["confirmed_on"]
              and q1("SELECT COUNT(*) AS n FROM hrm_employee_events WHERE employee_id=? AND kind='confirmed'",
                     emp["ON-NEW2"])["n"] == 1)

        # ---- not-match path with no appeal made (third joiner, no account) -------------
        at(None)
        ok, p4 = ob.plan_create_manual({"employee_id": emp["ON-NEW3"], "start_date": start,
                                        "hiring_manager_user_id": uid["on.buddy"]}, U("on.rec"))
        check("the plan's hiring manager is the reporting line, never a free pick",
              plan(p4)["hiring_manager_user_id"] == uid["on.hm"])
        prepare(p4, "ON-NEW3")
        contract("ON-NEW3")
        at(rc.as_date(plan(p4)["day90_date"]) - timedelta(days=ob.DAY90_LEAD))
        walk(p4, "hm_decision")
        decide_case(p4, confirm=False)
        act(p4, "hm_decision", "reject", "targets not met")
        ob.add_360(p4, {"relation": "manager", "score": "2", "rater_user_id": uid["on.hm"]}, U("on.od"))
        act(p4, "eval_360", "reject", "360 supports the result")
        check("no appeal made: recorded in writing by onboarding HR",
              ob.submit_appeal(p4, {"appeal_text": "Declined to appeal (demo)", "waived": "1"}, U("on.rec"))[0]
              and q1("SELECT waived FROM prob_appeals WHERE plan_id=?", p4)["waived"] == 1)
        check("the flow goes on after 'no appeal'", act(p4, "appeal")[0] and open_steps(p4) == ["appeal_decision"])
        act(p4, "appeal_decision", "reject", "no appeal; not confirmed")
        ob.plan_save(p4, {"letter_text": "Demo termination letter"}, U("on.pers"))
        conn = get_db()                               # Personnel had already opened the exit by hand
        conn.execute("INSERT INTO hrm_exits (reference, employee_id, kind, status, lwd, created_at) VALUES "
                     "('EX-ON3', ?, 'termination', 'in_progress', '2026-12-31', 'x')", (emp["ON-NEW3"],))
        conn.commit()
        conn.close()
        act(p4, "dismissal", form={"lwd": (rc.today() + timedelta(days=5)).isoformat()})
        check("j1-1: an exit opened by hand is linked, never doubled", q1("SELECT COUNT(*) AS n FROM hrm_exits WHERE "
              "employee_id=?", emp["ON-NEW3"])["n"] == 1 and q1("SELECT reference FROM hrm_exits WHERE id=?",
                                                               plan(p4)["exit_id"] or 0))
        check("plan ends dismissed with the 'no appeal' on file", plan(p4)["outcome"] == "dismissed")
        at(None)

        # ---- day-90 reminder runs from the platform scheduler -------------------------
        from app.approvals import scheduler as S
        check("the day-90 reminder is a scheduler sweep", "hrm_day90" in [n for n, _ in S._sweeps()]
              and isinstance(ob.remind_day90_sweep(), int))

        # ---- one probation decision: the case, the plan and an extension -----------------
        conn = get_db()
        for code in ("ON-EXT", "ON-360"):
            conn.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted, "
                         "manager_employee_id, employment_status, hire_date, probation_start_date, probation_end_date) "
                         "VALUES (?,?,'Demo Cutting',1,0,?,'active',?,?,?)", (code, "Demo " + code, emp["ON-HM"], start, start,
                                                                              (sd + timedelta(days=89)).isoformat()))
            emp[code] = conn.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        conn.commit()
        conn.close()
        for code in ("ON-EXT", "ON-360"):
            contract(code)
            at(None)
            ok, px = ob.plan_create_manual({"employee_id": emp[code], "start_date": start}, U("on.rec"))
            prepare(px, code)
            at(rc.as_date(plan(px)["day90_date"]) - timedelta(days=ob.DAY90_LEAD))
            walk(px, "hm_decision")
            cid = plan(px)["probation_case_id"]
            if code == "ON-EXT":
                later = (sd + timedelta(days=130)).isoformat()
                r = hrm.post(f"/hr/probation/cases/{cid}/extend", data={"_csrf": "tok", "new_end_date": later,
                                                                        "reason": "demo: needs more time"})
                p = plan(px)
                check("j1-3: an extension moves the plan's day 90 and the plan waits for the new decision",
                      p["day90_date"] == later and p["status"] == "active" and open_steps(px) == ["hm_decision"]
                      and act(px, "hm_decision") == (False, "probation_case_open"), (r.status_code, p["day90_date"]))
                check("j1-3: the plan page tells the manager to wait and offers no approve / reject",
                      "hrm.onb.wf.case_wait" in hm.get(f"/hr/onboarding/plans/{px}").get_data(as_text=True)
                      and 'value="reject"' not in hm.get(f"/hr/onboarding/plans/{px}").get_data(as_text=True))
            else:
                decide_case(px, confirm=False)
                act(px, "hm_decision", "reject", "targets not met")
                ob.add_360(px, {"relation": "manager", "score": "4", "rater_user_id": uid["on.hm"]}, U("on.od"))
                act(px, "eval_360", "approve", "360 supports keeping")
                k = q1("SELECT status, final_outcome FROM prob_cases WHERE id=?", cid)
                check("HRC-08: keeping the employee after the 360 is written on the probation case",
                      k == {"status": "approved", "final_outcome": "confirm"} and open_steps(px) == ["inform_employee"], k)
        at(None)

        # ---- my tasks / my-work / pages -------------------------------------------------
        ok, p3 = ob.plan_create_manual({"employee_id": emp["ON-HM"], "start_date": start}, U("on.rec"))
        check("j1-10: IT, Training and OD cannot end a new hire's onboarding",
              all(ob.cancel_plan(p3, U(n), "x") == (False, "forbidden") for n in ("on.it", "on.trn", "on.od")))
        conn = get_db()
        it_rows = ob.my_tasks(conn, U("on.it"))
        conn.close()
        check("my tasks: IT sees its checklist lines only", it_rows and all(r["owner"] == "it_onboarding"
                                                                           for r in it_rows))
        check("/my-work rows for the role", any(w["kind"] == "onboarding_task" for w in ob.work_items(U("on.rec"))))
        r = plain.post("/hr/onboarding/plans/new", data={"_csrf": "tok", "employee_id": emp["ON-HM"],
                                                         "start_date": start})
        check("plain user cannot start a plan (route)", r.status_code == 403)
        check("plain user: onboarding console redirects or 403",
              plain.get("/hr/onboarding").status_code in (302, 403))
        ids = {"pid": pid, "tid": tpl["id"]}
        bad = []
        for rule in app.url_map.iter_rules():
            if not rule.endpoint.startswith("hrm_onboard.") or "GET" not in rule.methods:
                continue
            if any(a not in ids for a in rule.arguments):
                continue
            url = rule.rule
            for a in rule.arguments:
                url = re.sub(r"<(?:int:)?%s>" % a, str(ids[a]), url)
            for who, cli in (("rec", rec), ("hrm", hrm), ("emp", me)):
                code = cli.get(url).status_code
                ok_codes = (200, 302) if who == "rec" else (200, 302, 403)
                if code not in ok_codes:
                    bad.append((who, url, code))
        check("every onboarding page renders (recruiter all, others no 5xx)", not bad, bad)
        check("probation module untouched: its dashboard still renders", rec.get("/hr/probation/").status_code
              in (200, 302, 403))

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
