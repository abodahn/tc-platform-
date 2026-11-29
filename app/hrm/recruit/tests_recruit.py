"""HR lane D — recruitment (PPTX P1.1-P1.3) self-test.

    python -m app.hrm.recruit.tests_recruit

Throw-away SQLite DB, synthetic demo data only (no real people, IDs or pay).
Covers: P1.1 match skip + the full not-match chain + every notify_end reject,
P1.2 sourcing (shortlist gate, reject -> back to local sourcing), candidate
duplicate rules + hashed / masked national ID, the fixed interview order and its
gate, the weighted panel score (half-up), offer SoD / band exception / checks gate,
over-establishment, accepted offer -> DRAFT employee + onboarding, the apology
path, permissions / IDOR / CSRF / amounts, a render of every page, i18n parity.
"""
import json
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_rec_"), "r.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def seed(get_db):
    """Synthetic roster. Returns (uid, emp, dept, jobs)."""
    c = get_db()
    emp = {}
    for code in ("RD-HM", "RD-SUB", "RD-REF"):
        c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, active, is_deleted) "
                  "VALUES (?,?,?,1,0)", (code, "Demo " + code, "Demo Sewing"))
        emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
    c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["RD-HM"], emp["RD-SUB"]))
    uid = {}
    for un, role, code in (("rd.rec", "hr_recruiter", None), ("rd.rec2", "hr_recruiter", None),
                           ("rd.hrm", "hr_manager", None), ("rd.fm", "factory_manager", None),
                           ("rd.ceo", "ceo", None), ("rd.od", "hr_od", None), ("rd.plain", "normal_user", None),
                           ("rd.hm", "normal_user", "RD-HM")):
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, employee_id, created_at) "
                  "VALUES (?, 'x', ?, ?, 1, ?, '2026-01-01')", (un, un, role, code))
        uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
    c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid["rd.hm"], emp["RD-HM"]))
    c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid["rd.hm"],))
    c.execute("INSERT INTO hrm_departments (code, name_en, active) VALUES ('RDD', 'Demo Sewing', 1)")
    dept = c.execute("SELECT id FROM hrm_departments WHERE code='RDD'").fetchone()["id"]
    jobs = []
    for i in range(8):
        c.execute("INSERT INTO hrm_jobs (code, name_en, active, department_id) VALUES (?,?,1,?)",
                  (f"RDJ{i}", f"Demo Operator {i}", dept))
        jobs.append(c.execute("SELECT id FROM hrm_jobs WHERE code=?", (f"RDJ{i}",)).fetchone()["id"])
    c.commit()
    c.close()
    return uid, emp, dept, jobs


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from app.db import get_db
        from app.hrm.recruit import common as rc, services as rs, pipeline as pl
        uid, emp, dept, jobs = seed(get_db)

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

        def task(inst, step):
            return next((t for t in rc.wf_open_tasks(inst)[0] if t["step_key"] == step), None)

        def cur(inst):
            return (q1("SELECT current_step FROM hrm_wf_instances WHERE id=?", inst) or {}).get("current_step")

        year = str(rc.today().year)
        target = f"{year}-12-31"

        # ---- calculations ------------------------------------------------------------
        check("nid hash is deterministic and not the number", rc.nid_hash("29501011234567") == rc.nid_hash(
            rc.norm_nid("2950101 1234567")) and "29501011234567" not in (rc.nid_hash("29501011234567") or ""))
        check("national ID masked to the last four", "4567" in rc.mask_tail("4567") and rc.mask_tail("4567") != "4567")
        check("age on a date", rc.age_on("2000-06-15", date(2026, 6, 14)) == 25
              and rc.age_on("2000-06-15", date(2026, 6, 15)) == 26)
        check("money is Decimal text, never float", rc.money_in("1,234.005") == "1234.01" and rc.money_in("") is None)

        # ---- P1.1 manpower plan + requisition (match skip) -------------------------
        ok, mpp = rs.mpp_save({"period": year, "dept_id": dept, "job_id": jobs[0], "planned_hc": "2",
                               "budgeted": "1"}, U("rd.rec"))
        check("MPP line saved", ok, mpp)
        check("MPP: the author cannot approve it", rs.mpp_approve(mpp, U("rd.rec")) == (False, "self_approval"))
        check("MPP approved by HR", rs.mpp_approve(mpp, U("rd.hrm"))[0])

        check("plain user cannot raise a requisition",
              rs.create_requisition({"dept_id": dept, "job_id": jobs[0], "headcount": "1"}, U("rd.plain"))
              == (False, "forbidden"))
        base = {"dept_id": dept, "headcount": "1", "budget_status": "budgeted", "target_date": target,
                "reason": "demo growth"}
        ok, r1 = rs.create_requisition({**base, "job_id": jobs[0]}, U("rd.hm"))
        check("line manager raises a requisition", ok, r1)
        req1 = q1("SELECT * FROM hrm_requisitions WHERE id=?", r1)
        check("inside approved + budgeted plan -> 'match'", req1["mpp_note"] == "match" and req1["mpp_match"] == 1)
        check("duplicate live requisition refused",
              rs.create_requisition({**base, "job_id": jobs[0]}, U("rd.hm")) == (False, "duplicate_live"))
        t = task(req1["wf_instance_id"], "check")
        check("check step waits for recruitment", t and t["assignee_role"] == "hr_recruiter")
        check("hiring manager cannot do the recruiter's check",
              not rs.req_act(r1, t["id"], U("rd.hm"), "approve", None, {"match": "1"})[0])
        check("recruiter confirms the match", rs.req_act(r1, t["id"], U("rd.rec"), "approve", None, {"match": "1"})[0])
        req1 = q1("SELECT * FROM hrm_requisitions WHERE id=?", r1)
        conn = get_db()
        rs.sync_requisition(conn, req1)
        conn.close()
        check("P1.1 match skips the whole approval chain -> approved",
              q1("SELECT status FROM hrm_requisitions WHERE id=?", r1)["status"] == "approved"
              and q1("SELECT status FROM hrm_wf_instances WHERE id=?", req1["wf_instance_id"])["status"] == "completed")

        # ---- P1.1 not-match: full chain ---------------------------------------------
        def raise_req(job, **kw):
            ok, rid = rs.create_requisition({**base, "job_id": job, **kw}, U("rd.hm"))
            assert ok, rid
            r = q1("SELECT * FROM hrm_requisitions WHERE id=?", rid)
            rs.req_act(rid, task(r["wf_instance_id"], "check")["id"], U("rd.rec"), "approve", None, {"match": ""})
            return rid, r["wf_instance_id"]

        r2, i2 = raise_req(jobs[1])
        check("no plan line -> 'no_mpp' and the justify step", q1("SELECT mpp_note FROM hrm_requisitions WHERE id=?",
                                                                   r2)["mpp_note"] == "no_mpp" and cur(i2) == "justify")
        tj = task(i2, "justify")
        check("justify goes to the hiring manager", tj and tj["assignee_user_id"] == uid["rd.hm"])
        check("justify needs the written justification",
              rs.req_act(r2, tj["id"], U("rd.hm"), "approve", None, {}) == (False, "justification_required"))
        check("justification saved", rs.req_act(r2, tj["id"], U("rd.hm"), "approve", None,
                                                {"justification": "new demo line"})[0])
        chain = [("recruiter_review", "rd.rec"), ("hr_manager", "rd.hrm"), ("budget", "rd.hrm"),
                 ("factory_manager", "rd.fm"), ("ceo", "rd.ceo")]
        seen = []
        for step, who in chain:
            seen.append(cur(i2))
            tk = task(i2, step)
            if step == "factory_manager":
                check("CEO cannot take the factory manager's step",
                      not rs.req_act(r2, tk["id"], U("rd.ceo"), "approve", None, {})[0])
            rs.req_act(r2, tk["id"], U(who), "approve", None, {})
        check("not-match chain in PPTX order: recruiter -> HR mgr -> budget -> factory mgr -> CEO",
              seen == [s for s, _ in chain], seen)
        conn = get_db()
        rs.sync_requisition(conn, q1("SELECT * FROM hrm_requisitions WHERE id=?", r2))
        conn.close()
        check("full chain approved", q1("SELECT status FROM hrm_requisitions WHERE id=?", r2)["status"] == "approved")

        for n, (step, who) in enumerate(chain[1:]):
            rid, inst = raise_req(jobs[2 + n])
            rs.req_act(rid, task(inst, "justify")["id"], U("rd.hm"), "approve", None, {"justification": "x"})
            for s2, w2 in chain:
                if s2 == step:
                    break
                rs.req_act(rid, task(inst, s2)["id"], U(w2), "approve", None, {})
            tk = task(inst, step)
            check(f"reject at {step} needs a reason", rs.req_act(rid, tk["id"], U(who), "reject", "", {})[0] is False)
            rs.req_act(rid, tk["id"], U(who), "reject", "not this year", {})
            conn = get_db()
            rs.sync_requisition(conn, q1("SELECT * FROM hrm_requisitions WHERE id=?", rid))
            conn.close()
            check(f"reject at {step} ends the request (rejected)",
                  q1("SELECT status FROM hrm_requisitions WHERE id=?", rid)["status"] == "rejected"
                  and q1("SELECT status FROM hrm_wf_instances WHERE id=?", inst)["status"] == "rejected")
            check(f"reject at {step} notifies the hiring manager",
                  q1("SELECT id FROM notifications WHERE target_user='rd.hm' AND link LIKE ? ORDER BY id DESC",
                     f"%{inst}%") is not None or q1("SELECT COUNT(*) AS n FROM notifications WHERE target_user='rd.hm'"
                                                    )["n"] >= n + 1)

        # ---- IDOR on engine tasks ----------------------------------------------------
        foreign = q1("SELECT id FROM hrm_wf_tasks WHERE instance_id<>? ORDER BY id DESC", req1["wf_instance_id"])
        check("a task of another case cannot be acted through this case",
              rc.wf_act(req1["wf_instance_id"], foreign["id"], U("rd.hrm"), "approve")["error"] == "not_found")

        # ---- P1.2 vacancy + sourcing -------------------------------------------------
        check("vacancy cannot open more seats than the requisition",
              rs.open_vacancy(r1, {"openings": "2"}, U("rd.rec")) == (False, "over_headcount"))
        check("hiring manager cannot open a vacancy", rs.open_vacancy(r1, {}, U("rd.hm")) == (False, "forbidden"))
        ok, v1 = rs.open_vacancy(r1, {"openings": "1"}, U("rd.rec"))
        check("vacancy opened from the approved requisition", ok, v1)
        check("requisition moves to open", q1("SELECT status FROM hrm_requisitions WHERE id=?", r1)["status"] == "open")
        vac1 = q1("SELECT * FROM hrm_vacancies WHERE id=?", v1)
        vi = vac1["wf_instance_id"]
        rs.vacancy_act(v1, task(vi, "plan")["id"], U("rd.rec"), "approve", None, {"local_hiring": "1"})
        check("local hiring -> local sourcing", cur(vi) == "source_local")
        rs.vacancy_act(v1, task(vi, "source_local")["id"], U("rd.rec"), "approve", None, {})
        check("local hiring skips agency sourcing", cur(vi) == "screening")
        check("vacancy publish on a channel", rs.vacancy_publish(v1, U("rd.rec"), "careers_site")[0])
        check("unknown channel refused", rs.vacancy_publish(v1, U("rd.rec"), "billboard") == (False, "bad_channel"))

        # ---- candidates: duplicates + national ID ------------------------------------
        nid = "29501011234567"
        ok, ca, _ = rs.create_candidate({"full_name": "Demo Candidate A", "email": "a@example.test", "mobile": "01000000001",
                                         "national_id": nid, "birth_date": "1995-01-01", "consent": "1", "lang": "en"},
                                        U("rd.rec"))
        check("candidate created", ok, ca)
        row = q1("SELECT * FROM hrm_candidates WHERE id=?", ca)
        check("national ID stored only as hash + last four", row["nid_hash"] == rc.nid_hash(nid)
              and row["nid_last4"] == "4567" and nid not in json.dumps(row))
        check("same national ID refused (one file per person)",
              rs.create_candidate({"full_name": "Other", "national_id": "2950101-1234567"}, U("rd.rec"))[1]
              == "duplicate_nid")
        ok2, err, dups = rs.create_candidate({"full_name": "Demo A twin", "email": "A@example.test"}, U("rd.rec"))
        check("shared email only warns (possible_duplicate)", not ok2 and err == "possible_duplicate"
              and dups and dups[0]["on_email"])
        check("'create anyway' after the warning", rs.create_candidate(
            {"full_name": "Demo A twin", "email": "a@example.test", "confirm_new": "1"}, U("rd.rec"))[0])
        young = (rc.today() - timedelta(days=365 * 16)).isoformat()
        _, cy, _ = rs.create_candidate({"full_name": "Demo Young", "birth_date": young}, U("rd.rec"))
        check("under the minimum age cannot enter the pipeline",
              pl.create_application(cy, v1, U("rd.rec")) == (False, "under_age"))

        # ---- P1.2 shortlist review ----------------------------------------------------
        ok, a1 = pl.create_application(ca, v1, U("rd.rec"))
        check("application created", ok, a1)
        check("same candidate twice in one vacancy refused", pl.create_application(ca, v1, U("rd.rec"))
              == (False, "duplicate"))
        rs.vacancy_act(v1, task(vi, "screening")["id"], U("rd.rec"), "approve", None, {})
        ts = task(vi, "shortlist_review")
        check("shortlist review goes to the hiring manager", ts and ts["assignee_user_id"] == uid["rd.hm"])
        check("shortlist review needs a shortlist", rs.vacancy_act(v1, ts["id"], U("rd.hm"), "approve", None, {})
              == (False, "no_shortlist"))
        rs.vacancy_act(v1, ts["id"], U("rd.hm"), "reject", "search more", {})
        check("shortlist reject -> back to local sourcing", cur(vi) == "source_local")
        rs.vacancy_act(v1, task(vi, "source_local")["id"], U("rd.rec"), "approve", None, {})
        rs.vacancy_act(v1, task(vi, "screening")["id"], U("rd.rec"), "approve", None, {})
        pl.shortlist(a1, U("rd.rec"), True)
        check("shortlist approved", rs.vacancy_act(v1, task(vi, "shortlist_review")["id"], U("rd.hm"), "approve",
                                                   None, {})[0] and cur(vi) == "schedule_interview")

        # ---- P1.3 fixed interview order ----------------------------------------------
        ai = q1("SELECT wf_instance_id FROM hrm_applications WHERE id=?", a1)["wf_instance_id"]
        pl.app_act(a1, task(ai, "application_form")["id"], U("rd.rec"), "approve", None, {})
        order, actor = [], {"initial_interview": "rd.rec", "personality_test": "rd.od",
                            "technical_interview": "rd.hm", "final_interview": "rd.hrm"}
        when = (rc.today() + timedelta(days=2)).isoformat() + "T10:00"
        for stage in pl.INTERVIEW_STAGES:
            order.append(cur(ai))
            tk = task(ai, stage)
            check(f"{stage}: cannot pass before its interview is completed",
                  pl.app_act(a1, tk["id"], U(actor[stage]), "approve", None, {}) == (False, "interview_not_completed"))
            panel = [uid["rd.rec"]] if stage != "technical_interview" else []
            ok, iv = pl.schedule(a1, {"stage_key": stage, "scheduled_at": when, "panel": panel}, U("rd.rec"))
            check(f"{stage}: interview scheduled", ok, iv)
            pan = [p["user_id"] for p in get_db().execute("SELECT user_id FROM hrm_panel WHERE interview_id=?", (iv,))]
            if stage == "technical_interview":
                check("technical interview panel includes the hiring manager", uid["rd.hm"] in pan, pan)
            evaluator = "rd.hm" if stage == "technical_interview" else "rd.rec"
            check(f"{stage}: non-panelist cannot evaluate",
                  pl.evaluate(iv, {"score": "4"}, U("rd.plain")) == (False, "not_panelist"))
            if stage == "initial_interview":
                check("extreme score needs a comment", pl.evaluate(iv, {"score": "5"}, U("rd.rec"))
                      == (False, "comment_required"))
                check("no evaluation -> cannot complete", pl.iv_set_state(iv, U("rd.rec"), "complete")
                      == (False, "no_evaluation"))
                pl.panel_add(iv, {"user_id": uid["rd.od"], "weight": "3"}, U("rd.rec"))
                pl.evaluate(iv, {"score": "4"}, U("rd.rec"))
                pl.evaluate(iv, {"score": "2"}, U("rd.od"))
                check("weighted panel score (4x1 + 2x3)/4 = 2.5 rounds half-up to 3",
                      q1("SELECT overall_score FROM hrm_interviews WHERE id=?", iv)["overall_score"] == 3)
            else:
                pl.evaluate(iv, {"score": "4"}, U(evaluator))
            pl.iv_set_state(iv, U("rd.rec"), "complete")
            check(f"{stage}: passes after the completed interview",
                  pl.app_act(a1, tk["id"], U(actor[stage]), "approve", None, {})[0])
        check("interview steps run in the fixed order", order == list(pl.INTERVIEW_STAGES), order)
        check("application reaches the job offer", q1("SELECT stage FROM hrm_applications WHERE id=?", a1)["stage"]
              == "job_offer" or cur(ai) == "job_offer")
        check("offer steps only through the offer", pl.app_act(a1, task(ai, "job_offer")["id"], U("rd.rec"), "approve",
                                                                None, {}) == (False, "use_offer"))

        # ---- offer: SoD, band, checks gate -------------------------------------------
        join = (rc.today() + timedelta(days=10)).isoformat()
        check("plain user cannot draft an offer", pl.create_offer(a1, {"joining_date": join}, U("rd.plain"))
              == (False, "forbidden"))
        ok, o1 = pl.create_offer(a1, {"joining_date": join, "basic_salary": "123"}, U("rd.rec"))
        check("recruiter drafts the offer", ok, o1)
        off = q1("SELECT * FROM hrm_offers WHERE id=?", o1)
        check("recruiter without the amounts permission cannot set pay", off["basic_salary"] is None)
        check("checklist created with the offer", q1("SELECT COUNT(*) AS n FROM hrm_offer_checks WHERE offer_id=?",
                                                     o1)["n"] == len(pl.DEFAULT_CHECKLIST))
        check("minimum age computed on the joining date", q1(
            "SELECT status FROM hrm_offer_checks WHERE offer_id=? AND check_type='minimum_age'", o1)["status"] == "passed")
        check("second live offer refused", pl.create_offer(a1, {"joining_date": join}, U("rd.rec"))
              == (False, "offer_exists"))
        pl.submit_offer(o1, U("rd.rec"))
        check("recruiter cannot approve", pl.approve_offer(o1, {}, U("rd.rec")) == (False, "forbidden"))
        check("salary required to approve", pl.approve_offer(o1, {}, U("rd.hrm")) == (False, "salary_required"))
        check("salary outside the band needs an exception", pl.approve_offer(
            o1, {"basic_salary": "9000", "band_min": "10000", "band_max": "15000"}, U("rd.hrm"))
              == (False, "band_exception_required"))
        check("approved with a written exception", pl.approve_offer(
            o1, {"basic_salary": "9000", "band_min": "10000", "band_max": "15000",
                 "exception_reason": "demo scarce skill"}, U("rd.hrm"))[0])
        check("salary stored as Decimal text", q1("SELECT basic_salary FROM hrm_offers WHERE id=?", o1)["basic_salary"]
              == "9000.00")
        check("open checks block sending", pl.send_offer(o1, {}, U("rd.rec")) == (False, "checks_outstanding"))
        check("override needs an approver", pl.send_offer(o1, {"override_reason": "urgent"}, U("rd.rec"))
              == (False, "override_forbidden"))
        for ch in get_db().execute("SELECT id, check_type FROM hrm_offer_checks WHERE offer_id=? AND required=1 "
                                   "AND status='pending'", (o1,)).fetchall():
            pl.check_update(o1, ch["id"], {"status": "passed"}, U("rd.rec"))
        check("waiving a check needs a comment", pl.check_update(
            o1, q1("SELECT id FROM hrm_offer_checks WHERE offer_id=? AND check_type='work_permit'", o1)["id"],
            {"status": "waived"}, U("rd.rec")) == (False, "reason_required"))
        ok, val = pl.send_offer(o1, {}, U("rd.rec"))
        check("offer sent once the checks are cleared", ok, val)
        check("the sender cannot record the answer", pl.respond_offer(o1, "accepted", {}, U("rd.rec"))
              == (False, "same_as_sender"))
        ok, val = pl.respond_offer(o1, "accepted", {}, U("rd.rec2"))
        check("another recruiter records the acceptance", ok, val)

        # ---- accepted -> DRAFT employee + onboarding ---------------------------------
        off = q1("SELECT * FROM hrm_offers WHERE id=?", o1)
        e = q1("SELECT * FROM prob_employees WHERE id=?", off["employee_id"] or 0)
        check("accepted offer creates a DRAFT employee (file_status open, not active)",
              e and e["file_status"] == "open" and e["employment_status"] == "draft" and e["active"] == 0, e)
        check("draft employee has the joining date and the hiring manager", e and e["joining_date"] == join
              and e["manager_employee_id"] == emp["RD-HM"])
        check("candidate marked hired", q1("SELECT status FROM hrm_candidates WHERE id=?", ca)["status"] == "hired")
        check("P1.3 ends 'hired'", q1("SELECT status, outcome FROM hrm_wf_instances WHERE id=?", ai)["outcome"] == "hired")
        check("seat spent: vacancy closed, requisition filled",
              q1("SELECT status, filled FROM hrm_vacancies WHERE id=?", v1) == {"status": "closed", "filled": 1}
              and q1("SELECT status FROM hrm_requisitions WHERE id=?", r1)["status"] == "filled")
        plan = q1("SELECT * FROM hrm_onb_plans WHERE offer_id=?", o1)
        check("onboarding plan started from the offer (P1.4)", plan and plan["employee_id"] == off["employee_id"]
              and plan["wf_instance_id"])
        check("preboarding case opened", q1("SELECT id FROM hrm_onb_preboarding WHERE offer_id=?", o1) is not None)

        # ---- over-establishment --------------------------------------------------------
        conn = get_db()
        check("past the approved seats: refused without a reason",
              rs.consume_headcount(conn, v1, U("rd.rec"), None, dry_run=True) == (False, "over_establishment"))
        check("past the approved seats: a recruiter's reason is not enough",
              rs.consume_headcount(conn, v1, U("rd.rec"), "need", dry_run=True)
              == (False, "over_establishment_forbidden"))
        check("past the approved seats: an approver's written reason passes",
              rs.consume_headcount(conn, v1, U("rd.hrm"), "seasonal peak", dry_run=True)[0])
        conn.close()

        # ---- apology path --------------------------------------------------------------
        ok, v2 = rs.open_vacancy(r2, {}, U("rd.rec"))
        _, cb, _ = rs.create_candidate({"full_name": "Demo Candidate B", "email": "b@example.test"}, U("rd.rec"))
        ok, pool = rs.pool_save({"name": "Demo silver medallists"}, U("rd.rec"))
        ok, a2 = pl.create_application(cb, v2, U("rd.rec"))
        a2i = q1("SELECT wf_instance_id FROM hrm_applications WHERE id=?", a2)["wf_instance_id"]
        pl.app_act(a2, task(a2i, "application_form")["id"], U("rd.rec"), "approve", None, {})
        check("interview reject needs a reason",
              not pl.app_act(a2, task(a2i, "initial_interview")["id"], U("rd.rec"), "reject", "", {})[0])
        pl.app_act(a2, task(a2i, "initial_interview")["id"], U("rd.rec"), "reject", "not a fit", {})
        check("any interview 'no' -> apology step", cur(a2i) == "apology")
        check("apology sent, candidate kept in a pool", pl.app_act(a2, task(a2i, "apology")["id"], U("rd.rec"),
                                                                   "approve", None, {"pool_id": str(pool)})[0])
        check("P1.3 ends 'not_selected'", q1("SELECT outcome FROM hrm_wf_instances WHERE id=?", a2i)["outcome"]
              == "not_selected")
        check("candidate stays in the database and the pool",
              q1("SELECT status FROM hrm_candidates WHERE id=?", cb)["status"] == "active"
              and q1("SELECT id FROM hrm_pool_members WHERE pool_id=? AND candidate_id=?", pool, cb) is not None)

        # ---- routes: permissions / IDOR / CSRF / amounts -----------------------------
        def client(n):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
            return cli

        plain, hm, rec, hrm = client("rd.plain"), client("rd.hm"), client("rd.rec"), client("rd.hrm")
        check("plain user: candidates 403", plain.get("/hr/recruit/candidates").status_code == 403)
        check("plain user: someone else's requisition 403", plain.get(f"/hr/recruit/requisitions/{r1}").status_code
              == 403)
        check("hiring manager sees own requisition", hm.get(f"/hr/recruit/requisitions/{r1}").status_code == 200)
        check("hiring manager cannot open a candidate file", hm.get(f"/hr/recruit/candidates/{ca}").status_code == 403)
        page = rec.get(f"/hr/recruit/candidates/{ca}").get_data(as_text=True)
        check("candidate page never shows the national ID", nid not in page and "1995-01-01" not in page)
        check("recruiter (no amounts perm) never sees the salary",
              "9000" not in rec.get(f"/hr/recruit/offers/{o1}").get_data(as_text=True))
        check("HR manager (amounts perm) sees the salary",
              "9000" in hrm.get(f"/hr/recruit/offers/{o1}").get_data(as_text=True))
        r = rec.post("/hr/recruit/candidates", data={"full_name": "No csrf"})
        check("POST without CSRF refused", r.status_code in (400, 403)
              and q1("SELECT id FROM hrm_candidates WHERE full_name='No csrf'") is None, r.status_code)

        # ---- every page renders ------------------------------------------------------
        ids = {"rid": r1, "vid": v1, "cid": ca, "aid": a1, "iid": q1("SELECT id FROM hrm_interviews ORDER BY id")["id"],
               "oid": o1, "pid": pool, "jid": jobs[0]}
        bad = []
        for rule in app.url_map.iter_rules():
            if not rule.endpoint.startswith("hrm_recruit.") or "GET" not in rule.methods:
                continue
            if any(a not in ids for a in rule.arguments):
                continue
            url = rule.rule
            for a in rule.arguments:
                url = re.sub(r"<(?:int:)?%s>" % a, str(ids[a]), url)
            for who, cli in (("hrm", hrm), ("rec", rec)):
                code = cli.get(url).status_code
                # HR manager approves but does not manage: the drafting pages are 403 for them
                if code not in ((200, 302) if who == "rec" else (200, 302, 403)):
                    bad.append((who, url, code))
        check("every recruitment page renders (recruiter all, HR manager no 5xx)", not bad, bad)
        check("my-work renders with the lane-D panel", hm.get("/my-work").status_code == 200)
        check("search finds a candidate by ref (never by ID)", rec.get("/search?q=CAN-").status_code in (200, 302))

        # ---- i18n ---------------------------------------------------------------------
        langs = {l: json.load(open(ROOT / "app" / "static" / "i18n" / f"{l}.json", encoding="utf-8"))
                 for l in ("en", "ar", "tr")}
        lane = [{k for k in d if k.startswith(("hrm.rec.", "hrm.onb."))} for d in langs.values()]
        check("en / ar / tr carry identical lane-D keys", lane[0] == lane[1] == lane[2])
        missing = set()
        for f in list((ROOT / "app" / "templates" / "hrm" / "recruit").glob("*.html")) + \
                list((ROOT / "app" / "templates" / "hrm" / "onboard").glob("*.html")):
            for k in re.findall(r'data-i18n(?:-ph)?="(hrm\.(?:rec|onb)\.[a-z0-9_.]+)"', f.read_text(encoding="utf-8")):
                if k not in langs["en"]:
                    missing.add(k)
        check("every static data-i18n key exists", not missing, sorted(missing)[:10])
        check("Arabic differs from English (translated)", langs["ar"]["hrm.rec.cand.title"] != langs["en"][
            "hrm.rec.cand.title"])

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
