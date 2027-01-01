"""HR lane E — performance (Phase 7a) self-test.

    python -m app.hrm.perf.tests_perf

Throw-away SQLite DB, synthetic demo data only. Covers: cycle draft -> launch to a
department population (one review each, the onboarding 3-month KPIs as goals, the
self-review step skipped for an employee with no account), the weighted score
(goals x criteria blend), the evidence gates (all rated, goal weights 100, calibration
note), calibration send-back, sign-off SoD (calibrator / manager), what the employee
may read before and after sharing (never the calibration note), acknowledgement, the
refusal-with-witness rules, appeal + its SoD, training needs filed from the review,
PIPs (activation SoD, one open plan, extend / close), the lifecycle timeline, the
approvals inbox hand-off, IDOR / department scope on the routes, the audited CSV
export gate, cross-surface rows, and a render of every performance page.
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_perf_"), "p.db")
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
        from werkzeug.datastructures import MultiDict
        from app.db import get_db
        from app.hrm import workflow as wf
        from app.hrm.perf import services as P
        from app.hrm.learn import services as L
        from app.hrm.recruit import common as RC

        c = get_db()
        dept = c.execute("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES "
                         "('PSEW','Demo Sewing','خياطة تجريبية','Demo Dikiş',1)").lastrowid
        emp = {}
        for code, d in (("PF-MGR", None), ("PF-E1", dept), ("PF-E2", dept), ("PF-W", None)):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, active, "
                      "is_deleted, hire_date) VALUES (?,?,?,?,1,0,'2026-01-05')",
                      (code, "Demo " + code, "Demo Sewing" if d else "Demo Office", d))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        for code in ("PF-E1", "PF-E2"):
            c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["PF-MGR"], emp[code]))
        uid = {}
        for un, role, scope in (("pf.od", "hr_od", None), ("pf.hrm", "hr_manager", None),
                                ("pf.hrm2", "hr_manager", None), ("pf.plain", "normal_user", None),
                                ("pf.scoped", "hr_od", "Elsewhere"), ("pf.mgr", "normal_user", None),
                                ("pf.fm", "factory_manager", None), ("pf.fms", "factory_manager", "Elsewhere"),
                                ("pf.emp", "normal_user", None), ("pf.w", "normal_user", None)):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, "
                      "created_at) VALUES (?, 'x', ?, ?, 1, ?, '2026-01-01')", (un, un, role, scope))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
        for un, code in (("pf.mgr", "PF-MGR"), ("pf.emp", "PF-E1"), ("pf.w", "PF-W")):
            c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[code]))
            c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
        c.execute("INSERT INTO hrm_onb_plans (ref, employee_id, kpis, status, created_at) VALUES "
                  "('ONB-T-1', ?, ?, 'active', '2026-01-05')", (emp["PF-E1"], "- Reach 85% line efficiency\n- Zero safety incidents\n"))
        c.commit()
        c.close()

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

        def rv(rid, who=None):
            conn = get_db()
            try:
                return P.get_review(conn, rid)
            finally:
                conn.close()

        def rate(r, v_goal, v_crit, who="g"):
            f = {f"g_{x['id']}": v_goal(i) for i, x in enumerate(r["goals"])}
            f.update({f"c_{s['criterion_id']}": v_crit(i) for i, s in enumerate(r["scores"])})
            return f

        # ---- scoring maths (no DB) ------------------------------------------------------
        gs, cr, ov = P.compute([{"weight": "50", "manager_rating": 4}, {"weight": "50", "manager_rating": 5}],
                              [{"weight": "20", "manager_rating": v} for v in (3, 3, 4, 4, 5)], "60")
        check("score: goals 4.50, criteria 3.80, blend 60/40 = 4.22",
              (str(gs), str(cr), str(ov)) == ("4.50", "3.80", "4.22"), (gs, cr, ov))
        check("score: only criteria rated -> overall is the criteria score",
              str(P.compute([], [{"weight": "100", "manager_rating": 3}], "60")[2]) == "3.00")
        check("even weights sum to exactly 100", sum(map(float, P._even_weights(3))) == 100.0
              and P._even_weights(3)[-1] == "33.34")

        # ---- cycle + launch -------------------------------------------------------------
        tpl = next(t for t in P.templates(get_db(), active_only=True) if t["name_en"] == "Standard appraisal")
        form = MultiDict({"name": "Demo 2026 H1", "period_from": "2026-01-01", "period_to": "2026-06-30",
                          "self_due": "2026-07-10", "manager_due": "2026-07-20", "template_id": str(tpl["id"]),
                          "self_review": "1", "scale_max": "5", "dept_id": str(dept)})
        check("plain user cannot create a cycle", P.cycle_save(form, U("pf.plain")) == (False, "hrm.perf.err.forbidden"))
        bad = MultiDict(form)
        bad["period_to"] = "2025-01-01"
        check("period end before start refused", P.cycle_save(bad, U("pf.od"))[1] == "hrm.perf.err.period")
        ok, cid = P.cycle_save(form, U("pf.od"))
        check("HR OD creates a draft cycle", ok and q1("SELECT status FROM hrm_appr_cycles WHERE id=?", cid)["status"]
              == "draft")
        conn = get_db()
        cy = P.get_cycle(conn, cid)
        pop = P.population(conn, cy)
        conn.close()
        check("population = the department filter (2 people)", sorted(p["id"] for p in pop)
              == sorted([emp["PF-E1"], emp["PF-E2"]]))
        conn = get_db()
        conn.execute("UPDATE hrm_appr_criteria SET weight='25' WHERE id=?", (tpl["criteria"][0]["id"],))
        conn.commit()
        conn.close()
        check("launch refused while criteria weights != 100", P.launch(cid, U("pf.od"))[1]
              == "hrm.perf.err.criteria_weights")
        conn = get_db()
        conn.execute("UPDATE hrm_appr_criteria SET weight='20' WHERE id=?", (tpl["criteria"][0]["id"],))
        conn.commit()
        conn.close()
        conn = get_db()                                 # a form with no criteria and a goals weight of "0" rates nothing
        empty = conn.execute("INSERT INTO hrm_appr_templates (name_en, goals_weight, active) VALUES ('Empty','0',1)").lastrowid
        conn.execute("UPDATE hrm_appr_cycles SET template_id=? WHERE id=?", (empty, cid))
        conn.commit()
        got = P.launch(cid, U("pf.od"))
        conn.execute("UPDATE hrm_appr_cycles SET template_id=? WHERE id=?", (tpl["id"], cid))
        conn.execute("DELETE FROM hrm_appr_templates WHERE id=?", (empty,))
        conn.commit()
        conn.close()
        check("launch refused when the form has nothing to rate", got == (False, "hrm.perf.err.template"), got)
        ok, n = P.launch(cid, U("pf.od"))
        check("launch creates one review per person", ok and n == 2, (ok, n))
        check("launched cycle is open and no longer editable",
              q1("SELECT status FROM hrm_appr_cycles WHERE id=?", cid)["status"] == "open"
              and P.cycle_save(form, U("pf.od"), cid)[1] == "hrm.perf.err.not_draft")
        r1 = q1("SELECT id FROM hrm_appr_reviews WHERE cycle_id=? AND employee_id=?", cid, emp["PF-E1"])["id"]
        r2 = q1("SELECT id FROM hrm_appr_reviews WHERE cycle_id=? AND employee_id=?", cid, emp["PF-E2"])["id"]
        R1 = rv(r1)
        check("linked employee starts at the self review", R1["status"] == "self_review")
        check("employee with no account skips straight to the manager", rv(r2)["status"] == "manager_review")
        check("onboarding 3-month KPIs became 2 goals at 50/50",
              [(x["title"], x["weight"], x["source"]) for x in R1["goals"]]
              == [("Reach 85% line efficiency", "50.00", "onboarding"), ("Zero safety incidents", "50.00", "onboarding")],
              R1["goals"])
        check("one score row per template criterion", len(R1["scores"]) == 5)
        check("cycle close refused while reviews are open", P.cycle_close(cid, U("pf.od"))[1]
              == "hrm.perf.err.reviews_open")
        check("template in use: criteria locked", P.criterion_save(tpl["id"], {"name_en": "X", "weight": "5"},
                                                                   U("pf.od"))[1] == "hrm.perf.err.template_in_use")
        check("template in use: goals weight locked, the name still editable",
              P.template_save({"name_en": tpl["name_en"], "goals_weight": "40"}, U("pf.od"), tpl["id"])[1]
              == "hrm.perf.err.template_in_use"
              and P.template_save({"name_en": tpl["name_en"], "goals_weight": tpl["goals_weight"]}, U("pf.od"),
                                  tpl["id"])[0])
        ok, tcopy = P.template_copy(tpl["id"], U("pf.od"))
        check("a copy of the template in use is editable", ok and tcopy != tpl["id"] and P.criterion_save(
            tcopy, {"name_en": "Extra", "weight": "0"}, U("pf.od"))[0])
        t1 = q1("SELECT due_at FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", R1["wf_instance_id"])
        check("the cycle's self-review deadline drives the task due date (Cairo end of day)",
              t1["due_at"] == RC.local_to_utc("2026-07-10 23:59"), t1)

        # ---- self review ----------------------------------------------------------------
        check("manager cannot submit the self review", P.self_submit(r1, {}, U("pf.mgr"))[1] == "hrm.perf.err.forbidden")
        check("self review with ratings missing is refused (gate)", P.self_submit(r1, {}, U("pf.emp"))
              == (False, "hrm.perf.err.incomplete"))
        ok, _ = P.self_submit(r1, dict(rate(R1, lambda i: "4", lambda i: "4"), self_comment="Good half"), U("pf.emp"),
                              submit=False)
        check("draft save keeps the self-review step", ok and rv(r1)["status"] == "self_review"
              and rv(r1)["goals"][0]["self_rating"] == 4)
        ok, _ = P.self_submit(r1, rate(R1, lambda i: "4", lambda i: "4"), U("pf.emp"))
        check("self review submitted -> manager review", ok and rv(r1)["status"] == "manager_review")
        check("self review locked once submitted", P.self_submit(r1, {}, U("pf.emp"))[1] == "hrm.perf.err.locked")

        # ---- goals + manager review -----------------------------------------------------
        check("employee cannot add goals", P.goal_save(r1, {"title": "x", "weight": "10"}, U("pf.emp"))[1]
              == "hrm.perf.err.forbidden")
        P.goal_save(r1, {"title": "Coach a new operator", "weight": "20", "level": "team"}, U("pf.mgr"))
        R1 = rv(r1)
        check("manager added a team goal (total weight 120)", len(R1["goals"]) == 3 and R1["goal_weight_total"] == 120)
        lrn_ok, course = L.course_save({"code": "PF-QC1", "title_en": "Quality basics", "category": "quality",
                                        "delivery_mode": "classroom", "requires_approval": "1"}, U("pf.hrm"))
        mform = MultiDict(rate(R1, lambda i: str((4, 5, 3)[i]), lambda i: str((3, 3, 4, 4, 5)[i])))
        mform.update({"manager_comment": "Solid", "training_needs": "Needs QC refresher", "needs_course_ids": str(course)})
        check("manager submit refused while goal weights != 100", P.manager_submit(r1, mform, U("pf.mgr"))
              == (False, "hrm.perf.err.goal_weights"))
        P.goal_save(r1, {"goal_id": str(R1["goals"][2]["id"]), "delete": "1"}, U("pf.mgr"))
        R1 = rv(r1)
        mform = MultiDict(rate(R1, lambda i: str((4, 5)[i]), lambda i: str((3, 3, 4, 4, 5)[i])))
        mform.update({"manager_comment": "Solid", "training_needs": "Needs QC refresher", "needs_course_ids": str(course)})
        check("HR OD (not the manager's task) cannot submit the manager review",
              P.manager_submit(r1, mform, U("pf.od"))[1] == "hrm.perf.err.not_your_step")
        ok, _ = P.manager_submit(r1, mform, U("pf.mgr"))
        R1 = rv(r1)
        check("manager review -> calibration, stored score 4.22", ok and R1["status"] == "calibration"
              and R1["score"] == "4.22", (ok, R1["status"], R1["score"]))
        conn = get_db()
        v = P.view_for(P.get_review(conn, r1), "self")
        conn.close()
        check("before sharing the employee sees no manager rating / score",
              v["score"] is None and all(x["manager_rating"] is None for x in v["goals"] + v["scores"]))

        # ---- calibration ----------------------------------------------------------------
        hr_od = app.test_client()
        with hr_od.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid["pf.od"], 0, "tok"
        for bad in ({}, {"decision": "aprove"}, {"decision": "done"}):
            hr_od.post(f"/hr/perf/appraisals/{r1}/calibrate", data=dict(
                bad, _csrf="tok", final_rating="4", calibration_note="No button pressed"))
            check(f"calibration posted with {bad} is refused, nothing saved", rv(r1)["status"] == "calibration"
                  and not rv(r1)["calibration_note"], rv(r1)["status"])
        check("the Confirm rating button says what it does", re.search(
            r'name="decision" value="approve"[^>]*hrm\.perf\.rv\.calibrate',
            hr_od.get(f"/hr/perf/appraisals/{r1}").get_data(as_text=True)) is not None)
        check("calibration without a note refused", P.calibrate(r1, {"final_rating": "4"}, U("pf.od"), "approve")[1]
              == "hrm.perf.err.calibration_note")
        ok, _ = P.calibrate(r1, {"calibration_note": "Rework weights"}, U("pf.od"), "reject")
        check("calibration send-back -> manager review again", ok and rv(r1)["status"] == "manager_review")
        ok, _ = P.manager_submit(r1, mform, U("pf.mgr"))
        check("manager resubmits -> calibration", ok and rv(r1)["status"] == "calibration")
        def fm_ok(rid):
            """The factory manager approves what HR reviewed (its own tests: tests_confirm)."""
            t = q1("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND step_key='fm_approval' AND status='open'", rv(rid)["wf_instance_id"])
            return bool(t) and P.confirm(rid, U("pf.fm"), "approve", None, str(t["id"])) == (True, "fm_approval")

        ok, _ = P.calibrate(r1, {"final_rating": "4", "calibration_note": "In line with the line"}, U("pf.od"), "approve")
        check("calibrated -> the factory manager", ok and rv(r1)["status"] == "fm_approval" and fm_ok(r1))
        check("calibrated -> pending sign-off", ok and rv(r1)["status"] == "pending_signoff" and rv(r1)["final_rating"] == 4)
        check("HR OD cannot sign off (role)", P.signoff(r1, U("pf.od"), "approve")[1] == "hrm.perf.err.not_your_step")

        # E2: the HR manager calibrates, then may not sign the same review
        R2 = rv(r2)
        P.manager_submit(r2, MultiDict(rate(R2, lambda i: "3", lambda i: "3")), U("pf.mgr"))
        P.calibrate(r2, {"final_rating": "3", "calibration_note": "Meets"}, U("pf.hrm"), "approve")
        fm_ok(r2)
        check("SoD: the calibrator cannot sign off (the step is not even theirs: two decisions, two people)",
              P.signoff(r2, U("pf.hrm"), "approve") == (False, "hrm.perf.err.not_your_step"))
        check("sign-off refused without a saved digital signature",
              P.signoff(r2, U("pf.hrm2"), "approve") == (False, "hrm.perf.err.signature_required")
              and rv(r2)["status"] == "pending_signoff")
        conn = get_db()
        conn.execute("UPDATE users SET sig_png='data:image/png;base64,AAAA' WHERE username IN ('pf.hrm','pf.hrm2')")
        conn.commit()
        conn.close()
        check("second HR manager signs E2", P.signoff(r2, U("pf.hrm2"), "approve")[0] and rv(r2)["status"] == "shared")
        check("the sign-off task carries a signature reference", (q1(
            "SELECT sig_ref FROM hrm_wf_tasks WHERE instance_id=? AND step_key='hr_signoff' AND status='done'",
            rv(r2)["wf_instance_id"])["sig_ref"] or "").startswith("SIG-"))
        ok, _ = P.signoff(r1, U("pf.hrm"), "approve")
        R1 = rv(r1)
        check("sign-off shares the review", ok and R1["status"] == "shared" and R1["signed_by"] == uid["pf.hrm"])
        conn = get_db()
        v = P.view_for(P.get_review(conn, r1), "self")
        conn.close()
        check("after sharing: final rating visible, calibration note never", v["final_rating"] == 4
              and v["score"] == "4.22" and v["calibration_note"] is None)
        needs = [dict(x) for x in get_db().execute("SELECT * FROM hrm_training_needs WHERE review_id=?", (r1,))]
        check("training needs filed from the review (course + free text)", len(needs) == 2
              and {x["source"] for x in needs} == {"appraisal"} and any(x["course_id"] == course for x in needs))
        check("employee bell on sharing", q1("SELECT id FROM notifications WHERE ext_key LIKE ?",
                                             f"hrm:perf:shared:{r1}:%") is not None)
        check("no appeal before the acknowledgement", P.appeal(r1, {"grounds": "x"}, U("pf.emp"))[1]
              == "hrm.perf.err.no_appeal")
        check("/my-work: the employee has a review to acknowledge",
              any(w["kind"] == "review_ack" for w in P.work_items(U("pf.emp"))))

        # ---- acknowledgement, refusal, appeal -------------------------------------------
        check("the manager cannot acknowledge for the employee",
              P.acknowledge(r1, {"kind": "acknowledged"}, U("pf.mgr"))[1] == "hrm.perf.err.forbidden")
        ok, _ = P.acknowledge(r1, {"kind": "acknowledged", "comment": "Read"}, U("pf.emp"))
        check("employee acknowledges -> completed", ok and rv(r1)["status"] == "completed")
        check("refusal: an account under 20 characters refused",
              P.acknowledge(r2, {"kind": "refused_to_sign", "comment": "no", "witness_employee_id": str(emp["PF-W"])},
                            U("pf.mgr"))[1] == "hrm.perf.err.refusal_account")
        long_txt = "Employee read the review in the office and declined to sign it."
        check("refusal: the worker cannot be their own witness",
              P.acknowledge(r2, {"kind": "refused_to_sign", "comment": long_txt,
                                 "witness_employee_id": str(emp["PF-E2"])}, U("pf.mgr"))[1] == "hrm.perf.err.witness_self")
        check("refusal: the recorder cannot be the witness",
              P.acknowledge(r2, {"kind": "refused_to_sign", "comment": long_txt,
                                 "witness_employee_id": str(emp["PF-MGR"])}, U("pf.mgr"))[1] == "hrm.perf.err.witness_self")
        ok, _ = P.acknowledge(r2, {"kind": "refused_to_sign", "comment": long_txt,
                                   "witness_employee_id": str(emp["PF-W"])}, U("pf.mgr"))
        R2 = rv(r2)
        check("refusal recorded with a witness -> completed", ok and R2["status"] == "completed"
              and R2["ack_kind"] == "refused_to_sign" and R2["ack_witness_employee_id"] == emp["PF-W"])
        check("appeal needs grounds", P.appeal(r1, {}, U("pf.emp"))[1] == "hrm.perf.err.grounds")
        ok, _ = P.appeal(r1, {"grounds": "The safety goal was met"}, U("pf.emp"))
        check("employee appeals -> appealed", ok and rv(r1)["status"] == "appealed")
        check("/my-work: the appeal for the HR manager", any(w["kind"] == "appeal" for w in P.work_items(U("pf.hrm2"))))
        check("SoD: the signer cannot decide the appeal", P.appeal_decide(r1, {"outcome": "x"}, U("pf.hrm"))[1]
              == "hrm.perf.err.sod_appeal")
        check("HR OD (no approve perm) cannot decide", P.appeal_decide(r1, {"outcome": "x"}, U("pf.od"))[1]
              == "hrm.perf.err.forbidden")
        check("an out-of-scale rating in the decision is refused, the rating kept",
              P.appeal_decide(r1, {"outcome": "o", "final_rating": "9"}, U("pf.hrm2"))
              == (False, "hrm.perf.err.final_rating") and rv(r1)["final_rating"] == 4)
        ok, _ = P.appeal_decide(r1, {"outcome": "Upheld: rating raised", "final_rating": "5"}, U("pf.hrm2"))
        check("appeal decided by another HR manager -> completed, rating 5", ok and rv(r1)["status"] == "completed"
              and rv(r1)["final_rating"] == 5)
        check("a second appeal is refused", P.appeal(r1, {"grounds": "again"}, U("pf.emp"))[1] == "hrm.perf.err.no_appeal")

        # ---- PIPs -------------------------------------------------------------------------
        pf = {"employee_id": str(emp["PF-E1"]), "start_date": "2026-08-01", "end_date": "2026-10-31",
              "reason": "Line efficiency below target", "objectives": "Reach 85% for 4 weeks", "review_id": str(r1)}
        check("employee cannot open a PIP on themself", P.pip_create(pf, U("pf.emp"))[1] == "hrm.perf.err.forbidden")
        check("plain user cannot open a PIP", P.pip_create(pf, U("pf.plain"))[1] == "hrm.perf.err.forbidden")
        ok, pid = P.pip_create(pf, U("pf.mgr"))
        check("manager drafts a PIP", ok and q1("SELECT status FROM hrm_pips WHERE id=?", pid)["status"] == "draft")
        check("only one open PIP per employee", P.pip_create(pf, U("pf.mgr"))[1] == "hrm.perf.err.pip_open")
        conn = get_db()
        check("a draft PIP is hidden from the employee", P.pip_access(conn, U("pf.emp"), P.get_pip(conn, pid)) is None)
        conn.close()
        check("PIP bell and /my-work only for HR in the department scope",
              q1("SELECT id FROM notifications WHERE ext_key=?", f"hrm:perf:pip:{pid}:pf.scoped") is None
              and q1("SELECT id FROM notifications WHERE ext_key=?", f"hrm:perf:pip:{pid}:pf.hrm") is not None
              and not any(w["kind"] == "pip_activate" for w in P.work_items(U("pf.scoped"))))
        check("the manager cannot activate", P.pip_action(pid, "activate", {}, U("pf.mgr"))[1] == "hrm.perf.err.forbidden")
        check("/my-work: HR has a PIP to activate", any(w["kind"] == "pip_activate" for w in P.work_items(U("pf.hrm"))))
        ok, _ = P.pip_action(pid, "activate", {}, U("pf.hrm"))
        check("HR activates the PIP", ok and q1("SELECT status FROM hrm_pips WHERE id=?", pid)["status"] == "active")
        ok, _ = P.pip_action(pid, "ack", {}, U("pf.emp"))
        check("employee acknowledges the PIP", ok and q1("SELECT employee_ack_at FROM hrm_pips WHERE id=?", pid)
              ["employee_ack_at"])
        check("check-in needs progress + note", P.pip_action(pid, "checkin", {"progress": "x"}, U("pf.mgr"))[1]
              == "hrm.perf.err.checkin")
        check("manager checks in", P.pip_action(pid, "checkin", {"progress": "at_risk", "note": "Week 2 at 78%"},
                                                U("pf.mgr"))[0])
        check("extend needs a later end date", P.pip_action(pid, "close", {"outcome": "extended", "outcome_note": "more",
                                                                           "new_end_date": "2026-09-01"},
                                                            U("pf.mgr"))[1] == "hrm.perf.err.period")
        ok, _ = P.pip_action(pid, "close", {"outcome": "extended", "outcome_note": "Two more weeks",
                                            "new_end_date": "2026-11-15"}, U("pf.mgr"))
        p = q1("SELECT * FROM hrm_pips WHERE id=?", pid)
        check("extended: still active with the new end date", ok and p["status"] == "active" and p["end_date"]
              == "2026-11-15")
        ok, _ = P.pip_action(pid, "close", {"outcome": "passed", "outcome_note": "Target met"}, U("pf.mgr"))
        check("closed as passed", ok and q1("SELECT outcome FROM hrm_pips WHERE id=?", pid)["outcome"] == "passed")
        ok, pid2 = P.pip_create(dict(pf, employee_id=str(emp["PF-E2"])), U("pf.hrm"))
        check("SoD: the HR author cannot activate their own PIP", ok and P.pip_action(pid2, "activate", {}, U("pf.hrm"))[1]
              == "hrm.perf.err.sod_pip")

        P.pip_action(pid2, "cancel", {"outcome_note": "x"}, U("pf.hrm"))
        ok, pid3 = P.pip_create(dict(pf, employee_id=str(emp["PF-E1"])), U("pf.mgr"))
        P.pip_action(pid3, "activate", {}, U("pf.hrm"))
        ok, _ = P.pip_action(pid3, "close", {"outcome": "failed", "outcome_note": "Target missed"}, U("pf.mgr"))
        nf = q1("SELECT * FROM notifications WHERE target_user='pf.hrm' AND ext_key LIKE ?", f"hrm:perf:pipfail:{pid3}:%")
        check("a failed plan tells HR to decide what follows; nothing is decided by itself", ok and nf
              and nf["link"].endswith(f"/hr/perf/pips/{pid3}")
              and not q1("SELECT 1 AS x FROM notifications WHERE target_user='pf.emp' AND ext_key LIKE ?", f"hrm:perf:pipfail:{pid3}:%"), nf)

        # ---- one HR manager: the factory manager hears the appeal (114); the time to appeal (115); 102; 123 ------
        def put(sql, *a):
            conn = get_db()
            conn.execute(sql, a)
            conn.commit()
            conn.close()
        ro = rv(r1)
        check("the factory manager cannot open a review that is not appealed", P.review_access(get_db(), U("pf.fm"), ro)
              is None)
        put("UPDATE hrm_appr_reviews SET appeal_status=NULL, appeal_decided_by=NULL, final_rating=4 WHERE id=?", r1)
        put("UPDATE users SET is_active=0 WHERE username='pf.hrm2'")
        put("DELETE FROM notifications WHERE ext_key LIKE 'hrm:perf:appeal:%'")
        ok, _ = P.appeal(r1, {"grounds": "Only one HR manager"}, U("pf.emp"))
        rung = {k["target_user"] for k in get_db().execute("SELECT target_user FROM notifications WHERE ext_key LIKE ?",
                                                           (f"hrm:perf:appeal:{r1}:%",))}
        check("the appeal rings the factory manager, not the HR manager who signed it", ok and "pf.fm" in rung
              and not rung & {"pf.hrm", "pf.fms", "pf.od"}, rung)
        kinds = lambda u: [w["kind"] for w in P.work_items(U(u))]                         # noqa: E731
        check("/my-work follows the same rule", "appeal" in kinds("pf.fm") and "appeal" not in kinds("pf.hrm")
              and "appeal" not in kinds("pf.fms"), (kinds("pf.fm"), kinds("pf.hrm")))
        check("a factory manager of another department has no way in", P.appeal_decide(r1, {"outcome": "x"}, U("pf.fms"))[1]
              == "hrm.perf.err.forbidden")
        check("he gets the appeal only: no goals, no refusal, no withdrawal",
              P.goal_save(r1, {"title": "x", "weight": "1"}, U("pf.fm"))[1] == "hrm.perf.err.forbidden"
              and P.review_cancel(r1, {"reason": "x"}, U("pf.fm"))[1] == "hrm.perf.err.forbidden")
        fm = app.test_client()
        with fm.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid["pf.fm"], 0, "tok"
        page = fm.get(f"/hr/perf/appraisals/{r1}")
        body = page.get_data(as_text=True)
        check("his page has the decision form, without improvement plans or the timeline", page.status_code == 200
              and "appeal_decide" in body and "/perf/lifecycle/" not in body and "/perf/pips/new" not in body)
        put("UPDATE hrm_appr_reviews SET signed_by=? WHERE id=?", uid["pf.od"], r1)
        check("no HR manager involved: the appeal is not his", P.appeal_decide(r1, {"outcome": "x"}, U("pf.fm"))[1]
              == "hrm.perf.err.forbidden")
        put("UPDATE hrm_appr_reviews SET signed_by=? WHERE id=?", uid["pf.hrm"], r1)
        r = fm.post(f"/hr/perf/appraisals/{r1}/appeal_decide", data={"_csrf": "tok", "outcome": "Upheld: rating raised", "final_rating": "5"})
        got = rv(r1)
        check("the factory manager decides it, and may still read what he decided", r.status_code == 302
              and got["appeal_status"] == "decided" and got["appeal_decided_by"] == uid["pf.fm"] and got["final_rating"] == 5
              and fm.get(f"/hr/perf/appraisals/{r1}").status_code == 200)
        put("UPDATE users SET is_active=1 WHERE username='pf.hrm2'")

        # ---- two people at once: the second one read the state before the first one wrote -------
        def late(loader, stale, call):
            real = getattr(P, loader)
            setattr(P, loader, lambda *a: stale)
            try:
                return call()
            finally:
                setattr(P, loader, real)
        row = lambda t, i: q1(f"SELECT * FROM {t} WHERE id=?", i)                 # noqa: E731
        was, done = row("hrm_appr_reviews", r1), rv(r1)
        got = [late("_load_for", (dict(done, status="shared", ack_kind=None), "self"),
                    lambda: P.acknowledge(r1, {"comment": "second"}, U("pf.emp"))),
               late("_load_for", (dict(done, appeal_status=None), "self"), lambda: P.appeal(r1, {"grounds": "second"}, U("pf.emp"))),
               late("_load_for", (dict(done, status="appealed"), "hr"),
                    lambda: P.appeal_decide(r1, {"outcome": "second", "final_rating": "1"}, U("pf.hrm2")))]
        check("two at once on a review: the second write is refused and changes nothing",
              got == [(False, "hrm.perf.err.not_shared")] + [(False, "hrm.perf.err.no_appeal")] * 2
              and row("hrm_appr_reviews", r1) == was, got)
        conn = get_db()
        plan = P.get_pip(conn, pid3)
        conn.close()
        was, n_in = row("hrm_pips", pid3), q1("SELECT COUNT(*) AS n FROM hrm_pip_checkins WHERE pip_id=?", pid3)
        got = [late("get_pip", dict(plan, status=st, employee_ack_at=None), lambda: P.pip_action(pid3, act, f, U(who)))
               for st, act, f, who in (("draft", "activate", {}, "pf.hrm"), ("active", "ack", {}, "pf.emp"),
                                       ("active", "close", {"outcome": "passed", "outcome_note": "second"}, "pf.mgr"),
                                       ("active", "close", {"outcome": "extended", "outcome_note": "second",
                                                            "new_end_date": "2027-12-31"}, "pf.mgr"),
                                       ("active", "cancel", {}, "pf.hrm"))]
        check("two at once on an improvement plan: the same", got == [(False, "hrm.perf.err.forbidden")] * 5
              and row("hrm_pips", pid3) == was
              and q1("SELECT COUNT(*) AS n FROM hrm_pip_checkins WHERE pip_id=?", pid3) == n_in, got)

        put("UPDATE hrm_appr_reviews SET manager_submitted_at='2026-08-04 22:30:00' WHERE id=?", r1)      # 01:30 on the 5th in Cairo
        hc = app.test_client()
        with hc.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid["pf.hrm"], 0, "tok"
        page = hc.get(f"/hr/perf/reports/people?cycle={cid}").get_data(as_text=True)
        import io
        from openpyxl import load_workbook
        cells = [str(x) for r in load_workbook(io.BytesIO(hc.get(f"/hr/perf/reports.xlsx?cycle={cid}").data)).active.iter_rows(
            values_only=True) for x in r]
        check("the day it was sent is the Cairo day, on the page and in Excel", "2026-08-05" in page and "2026-08-04" not in page
              and any(x.startswith("2026-08-05") for x in cells) and not any(x.startswith("2026-08-04") for x in cells))

        conn = get_db()
        last = P.last_shared_rating(conn, [emp["PF-E1"], emp["PF-E2"], emp["PF-W"], None])
        conn.close()
        check("last shared rating: newest result with its label, nobody without one", set(last) == {emp["PF-E1"], emp["PF-E2"]}
              and last[emp["PF-E1"]]["rating"] == 5 and last[emp["PF-E1"]]["label"]["en"] == "Outstanding"
              and last[emp["PF-E1"]]["review_id"] == r1, last)
        mg = app.test_client()
        with mg.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid["pf.mgr"], 0, "tok"
        page = mg.get(f"/hr/changes/new?employee_id={emp['PF-E1']}").get_data(as_text=True)
        check("job-change form shows it to the line manager, with a link to the review",
              "hrm.perf.last_rating" in page and f"/hr/perf/appraisals/{r1}" in page)

        put("UPDATE hrm_appr_reviews SET appeal_status=NULL WHERE id=?", r1)
        W = lambda: P.appeal_window(rv(r1))                                       # noqa: E731
        put("UPDATE hrm_appr_cycles SET status='closed' WHERE id=?", cid)
        check("appeal days not set: a closed cycle still shuts the appeal (today's rule)", P.appeal_days() is None
              and W() == "hrm.perf.err.cycle_closed")
        put("UPDATE hrm_settings SET value='7' WHERE key='perf.appeal_days'")
        check("7 days set: the right to appeal outlives the cycle", W() is None)
        put("UPDATE hrm_appr_reviews SET ack_at=? WHERE id=?", (P.S.today() - timedelta(days=8)).isoformat() + " 09:00:00", r1)
        put("UPDATE hrm_appr_cycles SET status='open' WHERE id=?", cid)
        check("... and ends on its day even while the cycle is open", W() == "hrm.perf.err.appeal_late"
              and P.appeal(r1, {"grounds": "late"}, U("pf.emp"))[1] == "hrm.perf.err.appeal_late")
        put("UPDATE hrm_appr_reviews SET ack_at=? WHERE id=?", (P.S.today() - timedelta(days=7)).isoformat() + " 09:00:00", r1)
        check("... the last day itself is still in time", W() is None)
        put("UPDATE hrm_settings SET value='' WHERE key='perf.appeal_days'")
        put("UPDATE hrm_appr_reviews SET appeal_status='decided' WHERE id=?", r1)
        put("UPDATE hrm_appr_reviews SET status='shared' WHERE id=?", r2)
        check("a cycle with a review nobody acknowledged cannot close", P.cycle_close(cid, U("pf.od"))[1]
              == "hrm.perf.err.reviews_unread")
        put("UPDATE hrm_appr_reviews SET status='completed' WHERE id=?", r2)

        put("UPDATE prob_employees SET employment_status='exited', active=0 WHERE id=?", emp["PF-E2"])
        put("UPDATE hrm_pips SET status='cancelled' WHERE employee_id=?", emp["PF-E2"])
        check("no improvement plan for somebody who left, and the manager's list leaves them out",
              P.pip_create(dict(pf, employee_id=str(emp["PF-E2"])), U("pf.mgr"))[1] == "hrm.perf.err.not_active"
              and f'value="{emp["PF-E2"]}"' not in mg.get("/hr/perf/pips/new").get_data(as_text=True))
        put("UPDATE prob_employees SET employment_status=NULL, active=1 WHERE id=?", emp["PF-E2"])

        # ---- lifecycle --------------------------------------------------------------------
        e, ev = P.timeline(U("pf.hrm"), emp["PF-E1"])
        kinds = [x["kind"] for x in ev]
        check("timeline: joined, onboarding, appraisal and PIP in date order",
              e and {"joined", "appraisal", "pip"} <= set(kinds) and kinds[0] == "joined"
              and [x["date"] for x in ev] == sorted(x["date"] for x in ev), kinds)
        check("timeline: the manager may open the team member's", P.timeline(U("pf.mgr"), emp["PF-E1"])[0] is not None)
        check("timeline: a plain user may not", P.timeline(U("pf.plain"), emp["PF-E1"])[0] is None)
        check("timeline: department-scoped HR outside the scope may not", P.timeline(U("pf.scoped"), emp["PF-E1"])[0]
              is None)
        put("INSERT INTO prob_cases (case_no, employee_id, probation_start_date, status) VALUES ('PC-DEMO', ?, '2026-01-01', 'draft')",
            emp["PF-E1"])
        put("INSERT INTO hrm_exits (reference, employee_id, kind, status, lwd) VALUES ('EX-DEMO', ?, 'resignation', 'cancelled', "
            "'2026-02-01')", emp["PF-E1"])

        def links(un):
            return {x["kind"]: x["url"] for x in P.timeline(U(un), emp["PF-E1"])[1] if x["kind"] in ("probation_start", "exit")}
        a, b, m = links("pf.hrm"), links("pf.od"), links("pf.mgr")
        check("timeline: a link only where its page opens for the reader", a["probation_start"] and a["exit"]
              and b == {"probation_start": None, "exit": None} and m["probation_start"] and m["exit"], (a, b, m))
        put("UPDATE users SET scope_department='Demo Sewing', role='hr_manager' WHERE username='pf.scoped'")
        check("timeline: HR limited to the employee's own department opens it, probation case included",
              links("pf.scoped")["probation_start"])
        put("UPDATE users SET scope_department='Elsewhere', role='hr_od' WHERE username='pf.scoped'")
        put("DELETE FROM hrm_exits WHERE reference='EX-DEMO'")
        put("DELETE FROM prob_cases WHERE case_no='PC-DEMO'")
        lc = P.lifecycle_list(U("pf.hrm"), {"q": "PF-E"})
        check("lifecycle list shows the last rating", any(r["id"] == emp["PF-E1"] and r["last_rating"] == 5 for r in lc))

        # ---- batched launch, HR withdraw / skip, new joiners, SoD + scope on the HR steps --------
        c = get_db()
        for code in ("PF-E4", "PF-OD"):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, active, "
                      "is_deleted, hire_date) VALUES (?,?,'Demo Sewing',?,1,0,'2026-01-05')", (code, "Demo " + code, dept))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) VALUES "
                  "('pf.odself', 'x', 'pf.odself', 'hr_od', 1, '2026-01-01')")
        uid["pf.odself"] = c.execute("SELECT id FROM users WHERE username='pf.odself'").fetchone()["id"]
        c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid["pf.odself"], emp["PF-OD"]))
        c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid["pf.odself"],))
        c.commit()
        c.close()
        ok, cid3 = P.cycle_save(MultiDict(dict(form, name="Demo 2027 H1", period_from="2027-01-01",
                                               period_to="2027-06-30")), U("pf.od"))
        P.START_BATCH = 1
        ok, n3 = P.launch(cid3, U("pf.od"))
        conn = get_db()
        un = P.get_cycle(conn, cid3)["unstarted"]
        conn.close()
        P.START_BATCH = 150
        check("launch starts the engine in batches; the rest wait", ok and n3 == 4 and un == 3, (ok, n3, un))
        check("plain user cannot start reviews", P.start_missing(cid3, U("pf.plain"))[1] == "hrm.perf.err.forbidden")
        check("HR starts the remaining reviews", P.start_missing(cid3, U("pf.od")) == (True, 0))

        def rid3(code):
            return q1("SELECT id FROM hrm_appr_reviews WHERE cycle_id=? AND employee_id=?", cid3, emp[code])["id"]

        r4, rod, r31, r32 = rid3("PF-E4"), rid3("PF-OD"), rid3("PF-E1"), rid3("PF-E2")
        check("onboarding KPIs are not imported again by a later cycle", rv(r31)["goals"] == [])
        inst4 = q1("SELECT * FROM hrm_wf_instances WHERE id=?", rv(r4)["wf_instance_id"])
        conn = get_db()
        blocked = wf._blocked(conn, inst4, {})
        conn.close()
        check("no account for employee or manager: a system requester, the launching HR user is not blocked",
              inst4["requester_user_id"] == 0 and uid["pf.od"] not in blocked, (inst4["requester_user_id"], blocked))
        check("skip self review needs a reason", P.skip_self(r31, {}, U("pf.od"))[1] == "hrm.perf.err.reason")
        check("the manager cannot skip the self review", P.skip_self(r31, {"reason": "x"}, U("pf.mgr"))[1]
              == "hrm.perf.err.forbidden")
        ok, _ = P.skip_self(r31, {"reason": "On long sick leave"}, U("pf.od"))
        check("HR skips the self review -> the manager has the step", ok and rv(r31)["status"] == "manager_review"
              and any(t["instance_id"] == rv(r31)["wf_instance_id"] and t["step_key"] == "manager_review"
                      for t in wf.pending_for(U("pf.mgr"))))
        check("withdraw needs a reason", P.review_cancel(r32, {}, U("pf.od"))[1] == "hrm.perf.err.reason")
        ok, _ = P.review_cancel(r32, {"reason": "Resigned"}, U("pf.od"))
        i32 = rv(r32)["wf_instance_id"]
        check("HR withdraws a review: cancelled, engine closed, no open task", ok and rv(r32)["status"] == "cancelled"
              and q1("SELECT status FROM hrm_wf_instances WHERE id=?", i32)["status"] == "cancelled"
              and q1("SELECT COUNT(*) AS n FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", i32)["n"] == 0)
        check("a withdrawn review cannot be withdrawn again", P.review_cancel(r32, {"reason": "x"}, U("pf.od"))[1]
              == "hrm.perf.err.locked")
        c = get_db()
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, active, is_deleted, "
                  "hire_date) VALUES ('PF-E5', 'Demo PF-E5', 'Demo Sewing', ?, 1, 0, '2026-09-01')", (dept,))
        c.commit()
        c.close()
        emp["PF-E5"] = q1("SELECT id FROM prob_employees WHERE employee_code='PF-E5'")["id"]
        ok, n = P.add_missing(cid3, U("pf.od"))
        r35 = rid3("PF-E5")
        check("a new joiner is added to the open cycle and started", ok and n == 1 and rv(r35)["wf_instance_id"]
              and rv(r35)["status"] == "manager_review")
        R = rv(rod)
        P.self_submit(rod, rate(R, lambda i: "4", lambda i: "4"), U("pf.odself"))
        R = rv(rod)
        seen = next((t for t in wf.pending_for(U("pf.odself")) if t["instance_id"] == R["wf_instance_id"]), None)
        t_od = q1("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", R["wf_instance_id"])
        check("own review at the manager step (HR OD fallback): the employee cannot assess it, nor sees it",
              R["status"] == "manager_review" and seen is None and t_od is not None
              and P.manager_submit(rod, MultiDict(rate(R, lambda i: "5", lambda i: "5")), U("pf.odself"))
              == (False, "hrm.perf.err.sod_self")
              and wf.act(t_od["id"], U("pf.odself"), "approve")["error"] in ("self_approval", "hrm.perf.err.sod_self"))
        check("... another HR OD can", P.manager_submit(rod, MultiDict(rate(R, lambda i: "3", lambda i: "3")),
                                                        U("pf.od"))[0] and rv(rod)["status"] == "calibration")
        check("calibration task hidden from HR outside the department",
              [any(t["instance_id"] == R["wf_instance_id"] for t in wf.pending_for(U(x))) for x in ("pf.hrm", "pf.scoped", "pf.od")]
              == [True, False, False])                    # pf.od gave the ratings, so somebody else confirms them
        check("HR outside the department cannot calibrate by POST",
              P.calibrate(rod, {"final_rating": "1", "calibration_note": "x"}, U("pf.scoped"), "approve")[1]
              == "hrm.perf.err.forbidden" and rv(rod)["final_rating"] is None)
        check("overview overdue count is department-scoped", P.overview(U("pf.od"))["overdue"] >= 1
              and P.overview(U("pf.scoped"))["overdue"] == 0)
        check("search finds an employee's appraisal (scoped)",
              any(x["type"] == "appraisal" and x["url"] == f"/hr/perf/appraisals/{r1}"
                  for x in P.search_entities(U("pf.hrm"), "pf-e1"))
              and not any(x["type"] == "appraisal" for x in P.search_entities(U("pf.scoped"), "pf-e1")))

        # ---- lifecycle milestone cases ----------------------------------------------------------
        today = P.S.today()
        c = get_db()
        c.execute("UPDATE prob_employees SET probation_end_date=? WHERE id=?",
                  ((today + timedelta(days=10)).isoformat(), emp["PF-E1"]))
        c.execute("INSERT INTO hrm_contracts (employee_id, contract_no, contract_type, start_date, end_date, status, seq, "
                  "created_at) VALUES (?, 'K-T1', 'fixed_term', '2026-01-05', ?, 'active', 1, '2026-01-05')",
                  (emp["PF-E2"], (today + timedelta(days=40)).isoformat()))
        c.execute("INSERT INTO hrm_lc_cases (ref, case_type, employee_id, milestone_date, status, created_at, updated_at) "
                  "VALUES ('LC-OLD', 'probation', ?, '2026-01-01', 'open', '2026-01-01', '2026-01-01')", (emp["PF-W"],))
        c.commit()
        c.close()
        res = P.lc_sweep()
        mine = {(r["employee_id"], r["case_type"], r["status"]) for r in
                get_db().execute("SELECT employee_id, case_type, status FROM hrm_lc_cases")}
        check("lifecycle sweep: probation + contract cases opened, an overdue one escalated",
              res["escalated"] == 1 and res["opened"] >= 2 and {(emp["PF-E1"], "probation", "open"),
                                                               (emp["PF-E2"], "contract", "open"),
                                                               (emp["PF-W"], "probation", "escalated")} <= mine,
              (res, mine))
        check("sweep again opens nothing new", P.lc_sweep() == {"opened": 0, "escalated": 0})
        case = q1("SELECT * FROM hrm_lc_cases WHERE employee_id=? AND case_type='probation'", emp["PF-E1"])
        kase = q1("SELECT * FROM hrm_lc_cases WHERE employee_id=? AND case_type='contract'", emp["PF-E2"])
        check("the line manager is belled for the case", q1("SELECT id FROM notifications WHERE ext_key=?",
                                                            f"hrm:perf:lc:{case['id']}:pf.mgr") is not None)
        check("the manager's bell opens a page the manager may open", q1(
            "SELECT link FROM notifications WHERE target_user='pf.mgr' AND title='Lifecycle decision due' ORDER BY id LIMIT 1")["link"]
            in ("/hr/probation/mine", "/hr/team"))
        check("/my-work: HR has the lifecycle decision", any(w["kind"] == "lc_case" for w in P.work_items(U("pf.od"))))
        check("a decision outside the case type is refused", P.lc_decide(kase["id"], {"decision": "confirm"},
                                                                         U("pf.od"))[1] == "hrm.perf.err.decision")
        check("HR outside the scope cannot decide", P.lc_decide(kase["id"], {"decision": "renew"}, U("pf.scoped"))[1]
              == "hrm.perf.err.not_found")
        ok, _ = P.lc_decide(kase["id"], {"decision": "renew", "note": "Good fit"}, U("pf.od"))
        check("HR records the decision", ok and q1("SELECT status, decision FROM hrm_lc_cases WHERE id=?", kase["id"])
              == {"status": "decided", "decision": "renew"})
        check("a probation milestone is not decided here but on the probation case (HRC-08)",
              P.lc_decide(case["id"], {"decision": "confirm"}, U("pf.od"))[1] == "hrm.perf.err.probation_case"
              and q1("SELECT status FROM hrm_lc_cases WHERE id=?", case["id"])["status"] == "open")

        # ---- routes: IDOR, scope, export, inbox hand-off ---------------------------------
        def client(n):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
            return cli

        plain, me, w, mgr, od, hrm, scoped = (client(n) for n in ("pf.plain", "pf.emp", "pf.w", "pf.mgr", "pf.od",
                                                                   "pf.hrm", "pf.scoped"))
        check("plain user: /hr/perf is 403", plain.get("/hr/perf").status_code == 403)
        check("IDOR: another employee cannot open my appraisal", w.get(f"/hr/me/appraisal/{r1}").status_code == 404)
        check("IDOR: a plain user cannot open a review", plain.get(f"/hr/perf/appraisals/{r1}").status_code == 404)
        check("scope: HR outside the department gets 404", scoped.get(f"/hr/perf/appraisals/{r1}").status_code == 404)
        r = me.get(f"/hr/perf/appraisals/{r1}")
        check("the employee is sent to their own view", r.status_code == 302 and f"/hr/me/appraisal/{r1}" in r.location)
        page = me.get(f"/hr/me/appraisal/{r1}").get_data(as_text=True)
        check("employee page never shows the calibration note", "In line with the line" not in page
              and "Rework weights" not in page)
        check("HR page shows the calibration note", "In line with the line" in hrm.get(f"/hr/perf/appraisals/{r1}")
              .get_data(as_text=True))
        r = plain.post(f"/hr/perf/appraisals/{r1}/appeal_decide", data={"_csrf": "tok", "outcome": "x"})
        check("POST by an outsider changes nothing", r.status_code == 302 and rv(r1)["appeal_outcome"]
              == "Upheld: rating raised")
        r = mgr.post(f"/hr/perf/appraisals/{r1}/goal", data={"title": "x", "weight": "1"})
        check("POST without the CSRF token is refused", r.status_code in (400, 403))
        check("CSV export gated (HR OD has no export perm)", od.get("/hr/perf/appraisals.csv").status_code == 403)
        c = get_db()
        c.execute("UPDATE prob_employees SET employee_name='=HYPERLINK(1)' WHERE id=?", (emp["PF-E2"],))
        c.commit()
        c.close()
        check("CSV export neutralises a formula in a text cell", "'=HYPERLINK(1)" in
              hrm.get("/hr/perf/appraisals.csv").get_data(as_text=True))
        r = hrm.get("/hr/perf/appraisals.csv")
        check("CSV export for the HR manager, audited", r.status_code == 200 and "PF-E1" in r.get_data(as_text=True)
              and q1("SELECT id FROM audit_logs WHERE action='hrm_data_export' AND detail LIKE 'perf%'") is not None)
        # inbox hand-off: a fresh cycle so a manager-review task is open
        ok, cid2 = P.cycle_save(MultiDict(dict(form, name="Demo 2026 H2", self_review="0")), U("pf.od"))
        P.launch(cid2, U("pf.od"))
        r3 = q1("SELECT id, wf_instance_id FROM hrm_appr_reviews WHERE cycle_id=? AND employee_id=?", cid2, emp["PF-E1"])
        check("self review off for the cycle -> manager review first", rv(r3["id"])["status"] == "manager_review")
        t = next(t for t in wf.pending_for(U("pf.mgr")) if t["instance_id"] == r3["wf_instance_id"])
        page = mgr.get("/hr/approvals").get_data(as_text=True)
        check("HR inbox links the appraisal step to its review page", f"/hr/perf/appraisals/{r3['id']}" in page
              and "hrm.perf.proc.p7a_appraisal" in page)
        r = mgr.post(f"/hr/approvals/{t['id']}", data={"_csrf": "tok", "decision": "approve"})
        check("approving from the inbox is redirected to the review (gates kept)",
              r.status_code == 302 and f"/hr/perf/appraisals/{r3['id']}" in r.location
              and rv(r3["id"])["status"] == "manager_review")
        check("team page: the manager's step is a button to the rating form", 'data-i18n="hrm.perf.rate.go"' in
              mgr.get("/hr/team/appraisals").get_data(as_text=True))

        # ---- cross-surface --------------------------------------------------------------------
        check("nav: 'Team appraisals' hidden for a non-manager", "hrm_team_appraisals" in P.nav_hidden(U("pf.emp")))
        check("nav: shown for the line manager", "hrm_team_appraisals" not in P.nav_hidden(U("pf.mgr")))
        check("search finds the cycle by ref for HR", any(x["type"] == "appraisal cycle"
                                                          for x in P.search_entities(U("pf.hrm"), "apr-")))
        check("search gives a plain user nothing", P.search_entities(U("pf.plain"), "apr-") == [])
        r = hrm.get("/search?q=Demo%202026")
        check("platform search returns lane E hits", r.status_code == 200 and "appraisal cycle" in r.get_data(as_text=True))
        check("/my-work renders with lane E rows", me.get("/my-work").status_code == 200)

        # ---- every page renders -----------------------------------------------------------------
        ids = {"cid": cid, "tid": tpl["id"], "rid": r1, "pid": pid, "emp_id": emp["PF-E1"]}
        bad = []
        for rule in app.url_map.iter_rules():
            if not rule.endpoint.startswith("hrm_perf.") or "GET" not in rule.methods:
                continue
            if any(a not in ids for a in rule.arguments):
                continue
            url = rule.rule
            for a in rule.arguments:
                url = re.sub(r"<(?:int:)?%s>" % a, str(ids[a]), url)
            for who, cli in (("hrm", hrm), ("mgr", mgr), ("emp", me), ("plain", plain)):
                code = cli.get(url).status_code
                ok_codes = (200, 302) if who == "hrm" else (200, 302, 403, 404)
                if code not in ok_codes:
                    bad.append((who, url, code))
        check("every performance page renders (HR all, others no 5xx)", not bad, bad)
        check("pip_new for the manager lists the team", "PF-E1" in mgr.get("/hr/perf/pips/new").get_data(as_text=True))
        check("cycle close once nothing is open", P.cycle_close(cid, U("pf.od"))[0])

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
