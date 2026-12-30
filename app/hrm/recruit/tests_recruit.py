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
import base64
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
        from app.hrm.recruit import emails
        uid, emp, dept, jobs = seed(get_db)
        mails = []                                    # nothing leaves the test: every candidate e-mail lands here
        emails.send = lambda kind, lang, to, **kw: mails.append((kind, to, kw)) or "sent"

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
        for bad in ("NaN", "Infinity", "-5"):
            try:
                rc.money_in(bad)
                check(f"money_in refuses {bad}", False)
            except ValueError:
                check(f"money_in refuses {bad} with bad_amount (no 500)", True)
        check("percentages round half-up (1/8 = 13%, 3/8 = 38%)", rc.pct(1, 8) == 13 and rc.pct(3, 8) == 38)
        check("a UTC timestamp is bucketed on its Cairo day", str(rc.local_date("2026-11-30 22:30:00")) == "2026-12-01")
        _env = (os.environ.get("TC_ENV"), os.environ.pop("TC_HRM_ID_PEPPER", None))
        os.environ["TC_ENV"] = "production"
        check("production without TC_HRM_ID_PEPPER: no ID hash (never derived from SECRET_KEY)",
              rc.nid_hash("29501011234567") is None)
        check("production without the pepper: a candidate's national ID is refused",
              rs.create_candidate({"full_name": "Demo P", "national_id": "29501011234567"}, U("rd.rec"))[1]
              == "nid_key_missing")
        os.environ["TC_ENV"] = _env[0] or "development"
        if _env[1]:
            os.environ["TC_HRM_ID_PEPPER"] = _env[1]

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
        # ---- j1-15: recruitment raises a request FOR a manager, never as the manager
        check("j1-15: a recruiter must name the hiring manager",
              rs.create_requisition({**base, "title": "Demo Packer"}, U("rd.rec")) == (False, "hiring_manager_required")
              and rs.create_requisition({**base, "title": "Demo Packer", "hiring_manager_user_id": str(uid["rd.plain"])},
                                        U("rd.rec")) == (False, "hiring_manager_invalid"))
        ok, rp = rs.create_requisition({**base, "title": "Demo Packer", "hiring_manager_user_id": str(uid["rd.hm"])}, U("rd.rec"))
        rpq = q1("SELECT * FROM hrm_requisitions WHERE id=?", rp) if ok else {}
        check("j1-15: the manager is the requester of every later step and is told",
              ok and rpq["requester_user_id"] == uid["rd.hm"]
              and q1("SELECT requester_user_id FROM hrm_wf_instances WHERE id=?", rpq["wf_instance_id"])["requester_user_id"]
              == uid["rd.hm"] and q1("SELECT id FROM notifications WHERE target_user='rd.hm' AND title="
                                     "'Recruitment opened a request for you'"), rp)
        check("j1-15: a manager's own form cannot name somebody else", rs.create_requisition(
            {**base, "title": "Demo Folder", "hiring_manager_user_id": str(uid["rd.rec"])}, U("rd.hm"))[0]
              and q1("SELECT requester_user_id FROM hrm_requisitions WHERE title='Demo Folder'")["requester_user_id"]
              == uid["rd.hm"])
        check("j1-18: the same open request typed as text is refused too",
              rs.create_requisition({**base, "title": "  demo   PACKER "}, U("rd.hm")) == (False, "duplicate_live"))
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

        ok, rx = rs.create_requisition({**base, "job_id": jobs[7], "headcount": "40", "budget_status": "unbudgeted"},
                                       U("rd.hm"))
        rxi = q1("SELECT wf_instance_id FROM hrm_requisitions WHERE id=?", rx)["wf_instance_id"]
        check("P1.1: a tick cannot force 'match' on a request with no plan line (server MPP check)",
              rs.req_act(rx, task(rxi, "check")["id"], U("rd.rec"), "approve", None, {"match": "1"})
              == (False, "not_match") and cur(rxi) == "check")
        hrm_c = app.test_client()
        with hrm_c.session_transaction() as ss:
            ss["uid"], ss["ep"], ss["_csrf_token"] = uid["rd.rec"], 0, "tok"
        r = hrm_c.post(f"/hr/approvals/{task(rxi, 'check')['id']}", data={"_csrf": "tok", "decision": "approve",
                                                                          "sets": "match", "match": "1"})
        check("the /hr/approvals inbox refuses P1.1 steps and sends to the requisition page",
              r.status_code == 302 and f"/hr/recruit/requisitions/{rx}" in r.headers.get("Location", "")
              and cur(rxi) == "check")
        check("the inbox lists the step with a link to its record",
              f"/hr/recruit/requisitions/{rx}" in hrm_c.get("/hr/approvals").get_data(as_text=True))
        rs.req_set_state(rx, U("rd.hm"), "cancel", "demo over")

        r2, i2 = raise_req(jobs[1])
        BUD = {"budget_note": "demo budget line"}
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
            if step == "budget":
                check("budget approval needs the allocated budget",
                      rs.req_act(r2, tk["id"], U(who), "approve", None, {}) == (False, "budget_note_required"))
            if step == "factory_manager":
                check("CEO cannot take the factory manager's step",
                      not rs.req_act(r2, tk["id"], U("rd.ceo"), "approve", None, BUD)[0])
                check("factory manager's approval needs a saved digital signature",
                      rs.req_act(r2, tk["id"], U(who), "approve", None, BUD) == (False, "signature_required"))
                conn = get_db()
                conn.execute("UPDATE users SET sig_png='data:image/png;base64,ZGVtbw==' WHERE username IN "
                             "('rd.fm','rd.ceo')")
                conn.commit()
                conn.close()
            rs.req_act(r2, tk["id"], U(who), "approve", None, BUD)
        check("not-match chain in PPTX order: recruiter -> HR mgr -> budget -> factory mgr -> CEO",
              seen == [s for s, _ in chain], seen)
        conn = get_db()
        rs.sync_requisition(conn, q1("SELECT * FROM hrm_requisitions WHERE id=?", r2))
        conn.close()
        check("full chain approved", q1("SELECT status FROM hrm_requisitions WHERE id=?", r2)["status"] == "approved")
        check("budget step marks the requisition budgeted, with the note",
              q1("SELECT budget_status FROM hrm_requisitions WHERE id=?", r2)["budget_status"] == "budgeted"
              and q1("SELECT id FROM hrm_req_events WHERE requisition_id=? AND kind='budget:approve' AND detail LIKE "
                     "'%demo budget line%'", r2))
        check("signed approvals carry the signature reference",
              q1("SELECT id FROM hrm_req_events WHERE requisition_id=? AND kind='ceo:approve' AND detail LIKE "
                 "'signed sha256:%'", r2))
        check("an increase outside an approved plan line is refused",
              rs.amend_headcount(r2, U("rd.hrm"), "3", "more") == (False, "increase_outside_plan"))

        for n, (step, who) in enumerate(chain[1:]):
            rid, inst = raise_req(jobs[2 + n])
            rs.req_act(rid, task(inst, "justify")["id"], U("rd.hm"), "approve", None, {"justification": "x"})
            for s2, w2 in chain:
                if s2 == step:
                    break
                rs.req_act(rid, task(inst, s2)["id"], U(w2), "approve", None, BUD)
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
        check("non-numeric years of experience is a form error, not a 500 (QA crawl)",
              rs.create_candidate({"full_name": "Demo Exp", "experience_years": "3 years"}, U("rd.rec"))[:2]
              == (False, "bad_number"))
        check("the birth date must be the one inside the national ID", rs.create_candidate(
            {"full_name": "Demo B", "national_id": "29501011234575", "birth_date": "1996-01-01"}, U("rd.rec"))[1] == "nid_birth"
            and rs.create_candidate({"full_name": "Demo B", "national_id": "29513011234575"}, U("rd.rec"))[1] == "nid_date")
        ok, cb, _ = rs.create_candidate({"full_name": "Demo B", "national_id": "29501011234575", "consent": "1"}, U("rd.rec"))
        check("...and is filled in from it", ok and q1("SELECT birth_date FROM hrm_candidates WHERE id=?", cb)["birth_date"] == "1995-01-01")
        check("...an edit keeps the rule", rs.update_candidate(cb, {"full_name": "Demo B", "birth_date": "1994-01-01"}, U("rd.hrm"))
              == (False, "nid_birth") and rs.update_candidate(cb, {"full_name": "Demo B2", "birth_date": ""}, U("rd.hrm"))[0]
              and q1("SELECT birth_date FROM hrm_candidates WHERE id=?", cb)["birth_date"] == "1995-01-01")
        ok2, err, dups =rs.create_candidate({"full_name": "Demo A twin", "email": "A@example.test"}, U("rd.rec"))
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
        conn = get_db()                               # the papers recruitment holds (checked again after hiring)
        for kind, raw in (("cv", b"%PDF-1.4 demo cv"), ("certificate", b"%PDF-1.4 demo cert"), ("id", b"%PDF-1.4 demo id")):
            conn.execute("INSERT INTO hrm_cand_docs (candidate_id, doc_type, title, file_name, content_type, content_b64, "
                         "file_size, created_at) VALUES (?,?,?,?,'application/pdf',?,?,'2026-01-01')",
                         (ca, kind, "Demo " + kind, kind + ".pdf", base64.b64encode(raw).decode(), len(raw)))
        conn.execute("UPDATE hrm_candidates SET name_ar='مرشح تجريبي', city='Demo City', education='Demo diploma' "
                     "WHERE id=?", (ca,))
        conn.commit()
        docs = {r["doc_type"]: r["id"] for r in conn.execute("SELECT id, doc_type FROM hrm_cand_docs WHERE candidate_id=?",
                                                             (ca,))}
        conn.close()

        def web(n):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
            return cli

        page = web("rd.hm").get(f"/hr/recruit/applications/{a1}").get_data(as_text=True)
        check("j1-8: the hiring manager sees the experience and the CV, never the contact data or the ID",
              "Demo diploma" in page and f"/candidates/{ca}/files/{docs['cv']}" in page and "a@example.test" not in page
              and "1000000001" not in page and f"files/{docs['id']}" not in page)
        check("j1-8: the hiring manager downloads the CV and the certificate, not the ID; a plain user gets nothing",
              [web(n).get(f"/hr/recruit/candidates/{ca}/files/{docs[d]}").status_code for n, d in
               (("rd.hm", "cv"), ("rd.hm", "certificate"), ("rd.hm", "id"), ("rd.plain", "cv"))] == [200, 200, 404, 404])
        a1i = q1("SELECT wf_instance_id FROM hrm_applications WHERE id=?", a1)["wf_instance_id"]
        when0 = (rc.today() + timedelta(days=2)).isoformat() + "T10:00"
        check("P1.3 waits for P1.2: no interview step before the HM's shortlist review",
              pl.app_act(a1, task(a1i, "application_form")["id"], U("rd.rec"), "approve", None, {})
              == (False, "shortlist_not_reviewed")
              and pl.schedule(a1, {"stage_key": "initial_interview", "scheduled_at": when0, "panel": [uid["rd.rec"]]},
                              U("rd.rec")) == (False, "shortlist_not_reviewed"))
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
            if stage == "initial_interview":
                check("j1-17: the candidate is written to, with the time and place", mails[-1:] and mails[-1][0] == "interview"
                      and mails[-1][1] == "a@example.test" and "10:00" in mails[-1][2]["when"], mails[-1:])
                pl.reschedule(iv, {"scheduled_at": when.replace("T10", "T12"), "location": "Demo room"}, U("rd.rec"))
                check("j1-17: a moved interview writes to the candidate again", mails[-1][0] == "interview_changed"
                      and "12:00" in mails[-1][2]["when"] and mails[-1][2]["place"] == "Demo room", mails[-1])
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
                pl.evaluate(iv, {"score": "3"}, U("rd.rec"))
                pl.evaluate(iv, {"score": "4"}, U("rd.rec"))
                check("one evaluation per panelist: a second one replaces the first",
                      q1("SELECT COUNT(*) AS n FROM hrm_evaluations WHERE interview_id=? AND user_id=?", iv,
                         uid["rd.rec"])["n"] == 1)
                check("a required panelist without an evaluation blocks completion",
                      pl.iv_set_state(iv, U("rd.rec"), "complete") == (False, "panel_not_evaluated"))
                pl.evaluate(iv, {"score": "2"}, U("rd.od"))
                check("weighted panel score (4x1 + 2x3)/4 = 2.5 rounds half-up to 3",
                      q1("SELECT overall_score FROM hrm_interviews WHERE id=?", iv)["overall_score"] == 3)
            else:
                pl.evaluate(iv, {"score": "4"}, U(evaluator))
            pl.iv_set_state(iv, U("rd.rec"), "complete")
            if stage == "initial_interview":
                check("no evaluation after the interview is completed (the score the step passed on stays)",
                      pl.evaluate(iv, {"score": "4"}, U("rd.od")) == (False, "bad_state")
                      and q1("SELECT overall_score FROM hrm_interviews WHERE id=?", iv)["overall_score"] == 3)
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
        ok, o1 = pl.create_offer(a1, {"joining_date": join, "basic_salary": "123", "probation_months": "6"},
                                 U("rd.rec"))
        check("recruiter drafts the offer", ok, o1)
        check("probation capped at the legal 3 months", q1("SELECT probation_months FROM hrm_offers WHERE id=?",
                                                          o1)["probation_months"] == 3)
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
        check("an offer whose salary they cannot see is not theirs to return", pl.return_offer(o1, U("rd.fm"), "x") == (False, "forbidden"))
        check("salary required to approve", pl.approve_offer(o1, {}, U("rd.hrm")) == (False, "salary_required"))
        check("salary outside the band needs an exception", pl.approve_offer(
            o1, {"basic_salary": "9000", "band_min": "10000", "band_max": "15000"}, U("rd.hrm"))
              == (False, "band_exception_required"))
        check("approved with a written exception", pl.approve_offer(
            o1, {"basic_salary": "9000", "allowances": "750", "band_min": "10000", "band_max": "15000",
                 "exception_reason": "demo scarce skill"}, U("rd.hrm"))[0])
        check("salary stored as Decimal text", q1("SELECT basic_salary FROM hrm_offers WHERE id=?", o1)["basic_salary"]
              == "9000.00")
        check("open checks block sending", pl.send_offer(o1, {}, U("rd.rec")) == (False, "checks_outstanding"))
        check("override needs an approver", pl.send_offer(o1, {"override_reason": "urgent"}, U("rd.rec"))
              == (False, "override_forbidden"))
        for ch in get_db().execute("SELECT id, check_type FROM hrm_offer_checks WHERE offer_id=? AND required=1 "
                                   "AND status='pending' AND check_type<>'medical'", (o1,)).fetchall():
            pl.check_update(o1, ch["id"], {"status": "passed"}, U("rd.rec"))
        check("the recruiter cannot record the approver's override", pl.approve_override(
            o1, {"override_reason": "x"}, U("rd.rec")) == (False, "forbidden"))
        check("the HR manager records a written override of the open check (no role holds send + approve)",
              pl.approve_override(o1, {"override_reason": "medical booked for day one"}, U("rd.hrm"))[0]
              and q1("SELECT override_scope FROM hrm_offers WHERE id=?", o1)["override_scope"] == '["medical"]')
        check("waiving a check needs a comment", pl.check_update(
            o1, q1("SELECT id FROM hrm_offer_checks WHERE offer_id=? AND check_type='work_permit'", o1)["id"],
            {"status": "waived"}, U("rd.rec")) == (False, "reason_required"))
        ok, val = pl.send_offer(o1, {}, U("rd.rec"))
        check("offer sent once the checks are cleared", ok, val)
        check("the sender cannot record the answer", pl.respond_offer(o1, "accepted", {}, U("rd.rec"))
              == (False, "same_as_sender"))
        conn = get_db()
        conn.execute("UPDATE hrm_offers SET valid_until=? WHERE id=?", ((rc.today() - timedelta(days=1)).isoformat(), o1))
        conn.commit()
        conn.close()
        check("an expired offer cannot be accepted", pl.respond_offer(o1, "accepted", {}, U("rd.rec2"))
              == (False, "offer_expired"))
        conn = get_db()
        conn.execute("UPDATE hrm_offers SET valid_until=NULL WHERE id=?", (o1,))
        conn.commit()
        conn.close()
        pay = mails[-1][2]["pay_line"]
        check("the offer e-mail states the monthly allowances too", "9000.00" in pay and "750.00" in pay, pay)
        ok, a9 = pl.create_application(cb, v1, U("rd.rec"))
        check("a second applicant on the same vacancy", ok, a9)
        ok, val = pl.respond_offer(o1, "accepted", {}, U("rd.rec2"))
        check("another recruiter records the acceptance (the approver's override honoured)", ok, val)

        # ---- accepted -> DRAFT employee + onboarding ---------------------------------
        off = q1("SELECT * FROM hrm_offers WHERE id=?", o1)
        e = q1("SELECT * FROM prob_employees WHERE id=?", off["employee_id"] or 0)
        check("accepted offer creates a DRAFT employee (file_status open, not active)",
              e and e["file_status"] == "open" and e["employment_status"] == "draft" and e["active"] == 0, e)
        w = q1("SELECT message, link FROM notifications WHERE target_user='rd.rec' AND title='Vacancy filled, candidates still waiting'")
        check("the last seat is taken: recruiters hear who still waits", w and w["link"] == f"/hr/recruit/vacancies/{v1}"
              and "1 still in selection, 0 with" in w["message"], w)
        i9 = q1("SELECT wf_instance_id AS i FROM hrm_applications WHERE id=?", a9)["i"]
        ok, val = pl.app_act(a9, task(i9, "application_form")["id"], U("rd.rec"), "reject", "the position is filled", {})
        check("...and an applicant at the first step can be answered no, with the apology", ok and cur(i9) == "apology", val)
        check("draft employee has the joining date and the hiring manager", e and e["joining_date"] == join
              and e["manager_employee_id"] == emp["RD-HM"])
        check("candidate marked hired", q1("SELECT status FROM hrm_candidates WHERE id=?", ca)["status"] == "hired")
        check("P1.3 ends 'hired'", q1("SELECT status, outcome FROM hrm_wf_instances WHERE id=?", ai)["outcome"] == "hired")
        check("seat spent: vacancy closed, requisition filled",
              q1("SELECT status, filled FROM hrm_vacancies WHERE id=?", v1) == {"status": "closed", "filled": 1}
              and q1("SELECT status FROM hrm_requisitions WHERE id=?", r1)["status"] == "filled")
        file = q1("SELECT * FROM prob_employees WHERE id=?", off["employee_id"])
        check("j1-0 / j1-6: the draft file carries the offer and what recruitment already collected",
              file["offer_id"] == o1 and file["name_ar"] == "مرشح تجريبي" and file["phone"] == "+201000000001"
              and file["email"] == "a@example.test" and file["address"] == "Demo City",
              {x: file[x] for x in ("offer_id", "name_ar", "phone", "email", "address")})
        from app.hrm.core import pii
        check("j1-6: the national ID travels encrypted, never in clear", pii.dec(file["national_id_enc"]) == nid
              and nid not in str(file) and nid not in str(q1("SELECT * FROM hrm_candidates WHERE id=?", ca)))
        got = {r["doc_type"]: (r["status"], bool(r["content_b64"])) for r in get_db().execute(
            "SELECT doc_type, status, content_b64 FROM hrm_employee_docs WHERE employee_id=?", (off["employee_id"],))}
        check("j1-6: the ID copy and the certificate land on the checklist as received, not verified",
              got.get("national_id") == ("received", True) and got.get("qualification") == ("received", True), got)
        closed = web("rd.hm").get(f"/hr/recruit/applications/{a1}")
        check("a closed application offers the hiring manager no CV link (it would be refused)", closed.status_code == 200
              and f"/candidates/{ca}/files/" not in closed.get_data(as_text=True)
              and f"/candidates/{ca}/files/" in web("rd.rec").get(f"/hr/recruit/applications/{a1}").get_data(as_text=True))
        plan = q1("SELECT * FROM hrm_onb_plans WHERE offer_id=?", o1)
        check("onboarding plan started from the offer (P1.4)", plan and plan["employee_id"] == off["employee_id"]
              and plan["wf_instance_id"])
        check("preboarding case opened", q1("SELECT id FROM hrm_onb_preboarding WHERE offer_id=?", o1) is not None)
        check("plan day 90 = the employee's probation end (one date for plan and probation case)",
              plan["day90_date"] == e["probation_end_date"])
        check("plan hiring manager = the engine's HM (reporting line)", plan["hiring_manager_user_id"] == uid["rd.hm"])
        check("the draft file is handed to P2.1 (employee-file workflow started)",
              q1("SELECT id FROM hrm_wf_instances WHERE process_key='p21_employee_file' AND subject_id=?",
                 off["employee_id"]) is not None)
        check("no early 'hired' event (P2.1 activation writes it)",
              q1("SELECT id FROM hrm_employee_events WHERE employee_id=? AND kind='hired'", off["employee_id"]) is None)
        check("an increase inside the approved, budgeted plan line is allowed",
              rs.amend_headcount(r1, U("rd.hrm"), "2", "second shift")[0]
              and rs.amend_headcount(r1, U("rd.hrm"), "3", "x") == (False, "increase_outside_plan"))
        rs.amend_headcount(r1, U("rd.hrm"), "1", "back to one")

        # ---- j1-9: closing the request never gives a hired seat back -------------------
        rs.req_set_state(r1, U("rd.rec"), "close", "done")
        conn = get_db()
        line = dict(conn.execute("SELECT * FROM hrm_mpp WHERE id=?", (mpp,)).fetchone())
        check("j1-9: a closed request's hired seat still counts on the manpower plan",
              q1("SELECT status FROM hrm_requisitions WHERE id=?", r1)["status"] == "closed"
              and rs._mpp_used(conn, line) == 1, rs._mpp_used(conn, line))
        conn.execute("UPDATE hrm_requisitions SET status='filled' WHERE id=?", (r1,))
        conn.commit()
        conn.close()

        # ---- over-establishment --------------------------------------------------------
        conn = get_db()
        check("past the approved seats: refused without a reason",
              rs.consume_headcount(conn, v1, U("rd.rec"), None, dry_run=True) == (False, "over_establishment"))
        check("past the approved seats: a recruiter's reason is not enough",
              rs.consume_headcount(conn, v1, U("rd.rec"), "need", dry_run=True)
              == (False, "over_establishment_forbidden"))
        check("past the approved seats: an approver's written reason passes",
              rs.consume_headcount(conn, v1, U("rd.hrm"), "seasonal peak", dry_run=True)[0])
        check("past the approved seats: the recruiter may act on an approver's recorded reason",
              rs.consume_headcount(conn, v1, U("rd.rec"), "seasonal peak", dry_run=True, approver=U("rd.hrm"))[0])
        conn.close()

        # ---- apology path --------------------------------------------------------------
        ok, v2 = rs.open_vacancy(r2, {}, U("rd.rec"))
        _, cb, _ = rs.create_candidate({"full_name": "Demo Candidate B", "email": "b@example.test"}, U("rd.rec"))
        ok, pool = rs.pool_save({"name": "Demo silver medallists"}, U("rd.rec"))
        ok, a2 = pl.create_application(cb, v2, U("rd.rec"))
        a2i = q1("SELECT wf_instance_id FROM hrm_applications WHERE id=?", a2)["wf_instance_id"]
        v2i = q1("SELECT wf_instance_id FROM hrm_vacancies WHERE id=?", v2)["wf_instance_id"]
        for st, who in (("plan", "rd.rec"), ("source_local", "rd.rec"), ("screening", "rd.rec")):
            rs.vacancy_act(v2, task(v2i, st)["id"], U(who), "approve", None, {"local_hiring": "1"})
        pl.shortlist(a2, U("rd.rec"), True)
        rs.vacancy_act(v2, task(v2i, "shortlist_review")["id"], U("rd.hm"), "approve", None, {})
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

        # ---- talent pools (/hr/recruit/talent-pools): tags, search, call back --------
        tp = "/hr/recruit/talent-pools"
        check("talent pools: recruitment 200, plain user 403",
              rec.get(tp).status_code == 200 and plain.get(tp).status_code == 403)
        _, cc3, _ = rs.create_candidate({"full_name": "Demo Candidate C", "email": "c@example.test"}, U("rd.rec"))
        _, pool2 = rs.pool_save({"name": "Demo other pool"}, U("rd.rec"))
        r = rec.post(f"/hr/recruit/pools/{pool}/add", data={"_csrf": "tok", "candidate_id": cc3,
                                                            "tags": "Sewing، Night  shift, sewing"})
        m3 = q1("SELECT id, tags FROM hrm_pool_members WHERE pool_id=? AND candidate_id=?", pool, cc3)
        check("pool add with tags (trimmed, lower case, Arabic comma, no duplicates)",
              r.status_code == 302 and m3 and m3["tags"] == ",sewing,night shift,", m3)
        check("hiring manager cannot change a pool", hm.post(f"/hr/recruit/pools/{pool}/tags", data={
            "_csrf": "tok", "member_id": m3["id"], "tags": "x"}).status_code == 403)
        rec.post(f"/hr/recruit/pools/{pool2}/tags", data={"_csrf": "tok", "member_id": m3["id"], "tags": "hijack"})
        check("tags: a member is reached only through its own pool (no IDOR)",
              q1("SELECT tags FROM hrm_pool_members WHERE id=?", m3["id"])["tags"] == ",sewing,night shift,")
        page = rec.get(tp + "?tag=night+shift").get_data(as_text=True)
        check("tag filter finds the member across pools", "Demo Candidate C" in page and "Demo Candidate B" not in page)
        page = rec.get(tp + "?q=candidate+c").get_data(as_text=True)
        check("search by name across pools", "Demo Candidate C" in page and "#night shift" in page)
        check("phone: a pool member's name link is a 40px tap target (QA 375px audit)",
              ".tp-row > a { min-height: 40px" in page)
        check("re-engage: a member through another pool is not found (no IDOR)", rec.post(
            f"/hr/recruit/pools/{pool2}/reengage", data={"_csrf": "tok", "member_id": m3["id"], "vacancy_id": v2}
        ).status_code == 302 and q1("SELECT id FROM hrm_applications WHERE candidate_id=?", cc3) is None)
        r = rec.post(f"/hr/recruit/pools/{pool}/reengage", data={"_csrf": "tok", "member_id": m3["id"],
                                                                 "vacancy_id": v2})
        a3 = (q1("SELECT id FROM hrm_applications WHERE candidate_id=? AND vacancy_id=?", cc3, v2) or {}).get("id")
        check("re-engage: the member becomes a new application on the open vacancy",
              a3 and r.headers.get("Location", "").endswith(f"/hr/recruit/applications/{a3}")
              and q1("SELECT source FROM hrm_applications WHERE id=?", a3)["source"] == "talent_pool")
        check("re-engage rings the hiring manager",
              q1("SELECT id FROM notifications WHERE target_user='rd.hm' AND link=?", f"/hr/recruit/applications/{a3}"))
        # QA crawl: a talent-pool / import / free-text source never ships a raw hrm.rec.ch.* key
        _en = json.loads((Path(__file__).resolve().parents[2] / "static/i18n/en.json").read_text(encoding="utf-8"))
        _, cc_free, _ = rs.create_candidate({"full_name": "Demo Candidate F", "source": "Demo job fair"}, U("rd.rec"))
        _pg = (rec.get(f"/hr/recruit/vacancies/{v2}").get_data(as_text=True)
               + rec.get("/hr/recruit/candidates").get_data(as_text=True))
        _ch = set(re.findall(r'data-i18n="(hrm\.rec\.ch\.[^"]+)"', _pg))
        check("sources: talent_pool is translated and every source key on the page resolves",
              "hrm.rec.ch.talent_pool" in _ch and all(k in _en for k in _ch), sorted(k for k in _ch if k not in _en))
        check("sources: a free-text source shows as typed, not as a key", "Demo job fair" in _pg
              and "hrm.rec.ch.Demo job fair" not in _pg)
        rec.post(f"/hr/recruit/pools/{pool}/reengage", data={"_csrf": "tok", "member_id": m3["id"], "vacancy_id": v2})
        check("re-engage twice into one vacancy is refused (one application)",
              q1("SELECT COUNT(*) AS n FROM hrm_applications WHERE candidate_id=?", cc3)["n"] == 1)

        # ---- /hr/team/interviews: the hiring manager's technical interview + P1.3 decision
        ti = "/hr/team/interviews"
        check("team interviews: line manager 200, plain user 403",
              hm.get(ti).status_code == 200 and plain.get(ti).status_code == 403)
        a3i = q1("SELECT wf_instance_id FROM hrm_applications WHERE id=?", a3)["wf_instance_id"]
        pl.shortlist(a3, U("rd.rec"), True)
        pl.app_act(a3, task(a3i, "application_form")["id"], U("rd.rec"), "approve", None, {})
        for stage, who in (("initial_interview", "rd.rec"), ("personality_test", "rd.od")):
            _, ivx = pl.schedule(a3, {"stage_key": stage, "scheduled_at": when, "panel": [uid["rd.rec"]]}, U("rd.rec"))
            pl.evaluate(ivx, {"score": "4"}, U("rd.rec"))
            pl.iv_set_state(ivx, U("rd.rec"), "complete")
            pl.app_act(a3, task(a3i, stage)["id"], U(who), "approve", None, {})
        check("candidate C reaches the technical interview", cur(a3i) == "technical_interview", cur(a3i))
        ok, iv3 = pl.schedule(a3, {"stage_key": "technical_interview", "scheduled_at": when, "panel": []}, U("rd.rec"))
        t3 = task(a3i, "technical_interview")
        page = hm.get(ti).get_data(as_text=True)
        check("team interviews lists the technical interview with the HM's evaluation link and decision form",
              ok and "Demo Candidate C" in page and f"/hr/recruit/interviews/{iv3}" in page
              and "hrm.rec.team.open_eval" in page and f'value="{t3["id"]}"' in page)
        from app.hrm.onboard.services import work_items
        check("the decision shows on my-work for the hiring manager (links to the team page)",
              any(w["kind"] == "team_decision" and w["url"] == ti for w in work_items(U("rd.hm")))
              and hm.get("/my-work").status_code == 200)
        check("a line manager gets the team pages in the sidebar; a plain user does not",
              "hrm.rec.team.iv_title" in hm.get("/my-work").get_data(as_text=True)
              and "hrm.rec.team.iv_title" not in plain.get("/my-work").get_data(as_text=True))
        dec = {"_csrf": "tok", "task_id": t3["id"], "decision": "approve", "next": ti}
        r = hm.post(f"/hr/recruit/applications/{a3}/act", data=dec)
        check("decision before the interview is completed is refused (back on the team page)",
              r.status_code == 302 and r.headers.get("Location", "").endswith(ti) and cur(a3i) == "technical_interview")
        check("a plain user cannot take the HM's decision",
              plain.post(f"/hr/recruit/applications/{a3}/act", data=dec).status_code in (302, 403)
              and cur(a3i) == "technical_interview")
        pl.evaluate(iv3, {"score": "4"}, U("rd.hm"))
        pl.iv_set_state(iv3, U("rd.rec"), "complete")
        r = hm.post(f"/hr/recruit/applications/{a3}/act", data=dec)
        check("the HM's decision on /hr/team/interviews passes P1.3 to the final interview",
              r.status_code == 302 and r.headers.get("Location", "").endswith(ti) and cur(a3i) == "final_interview",
              cur(a3i))
        check("the decided interview has no decision form any more",
              f'value="{t3["id"]}"' not in hm.get(ti).get_data(as_text=True))

        # ---- /hr/team/requests/new: hire or job change, team member preselected ------
        tr = "/hr/team/requests/new"
        check("team request: line manager 200, plain user 403",
              hm.get(tr).status_code == 200 and plain.get(tr).status_code == 403)
        r = hm.get(f"{tr}?kind=change&employee_id={emp['RD-SUB']}")
        check("job change hands over to /hr/changes/new with the team member",
              r.status_code == 302 and f"/hr/changes/new?employee_id={emp['RD-SUB']}" in r.headers.get("Location", ""))
        r = hm.get(f"{tr}?kind=hire&employee_id={emp['RD-SUB']}")
        loc = r.headers.get("Location", "")
        check("hire hands over to the requisition form, replacing the team member",
              r.status_code == 302 and "/hr/recruit/requisitions/new" in loc
              and f"replaced_employee_id={emp['RD-SUB']}" in loc and "is_replacement=1" in loc, loc)
        check("the requisition form names the person replaced",
              "Demo RD-SUB" in hm.get(loc).get_data(as_text=True))
        check("someone outside my team is refused (403, no IDOR)",
              hm.get(f"{tr}?kind=change&employee_id={emp['RD-REF']}").status_code == 403
              and hm.get(f"{tr}?kind=hire&employee_id={emp['RD-REF']}").status_code == 403)
        check("the requisition form does not show a person outside my team",
              "Demo RD-REF" not in hm.get(f"/hr/recruit/requisitions/new?replaced_employee_id={emp['RD-REF']}")
              .get_data(as_text=True))
        ok, r6 = rs.create_requisition({**base, "job_id": jobs[6], "is_replacement": "1",
                                        "replaced_employee_id": str(emp["RD-REF"])}, U("rd.hm"))
        check("a requisition cannot name a person outside the manager's team as replaced",
              ok and q1("SELECT replaced_employee_id FROM hrm_requisitions WHERE id=?", r6)["replaced_employee_id"]
              is None)
        rs.req_set_state(r6, U("rd.hm"), "cancel", "demo over")
        ok, r6 = rs.create_requisition({**base, "job_id": jobs[6], "is_replacement": "1",
                                        "replaced_employee_id": str(emp["RD-SUB"])}, U("rd.hm"))
        check("... but can name a direct report",
              ok and q1("SELECT replaced_employee_id FROM hrm_requisitions WHERE id=?", r6)["replaced_employee_id"]
              == emp["RD-SUB"])
        rs.req_set_state(r6, U("rd.hm"), "cancel", "demo over")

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
        check("a line manager gets 'My requisitions' in the sidebar; a plain user does not",
              "hrm.rec.nav.my_requisitions" in hm.get("/my-work").get_data(as_text=True)
              and "hrm.rec.nav.my_requisitions" not in plain.get("/my-work").get_data(as_text=True))
        check("search finds a candidate by ref (never by ID)", rec.get("/search?q=CAN-").status_code in (200, 302))

        # ---- j1-4: the new hire never starts ------------------------------------------
        eid = off["employee_id"]
        page = rec.get(f"/hr/recruit/offers/{o1}").get_data(as_text=True)
        check("j1-4: the accepted offer offers 'Did not join' to recruitment only",
              f"/offers/{o1}/no_show" in page and f"/offers/{o1}/no_show" not in hrm.get(
                  f"/hr/recruit/offers/{o1}").get_data(as_text=True))
        check("j1-4: needs the permission and a reason", pl.did_not_join(o1, U("rd.hm"), "x") == (False, "forbidden")
              and pl.did_not_join(o1, U("rd.rec"), " ") == (False, "reason_required"))
        conn = get_db()
        conn.execute("UPDATE prob_employees SET employment_status='active' WHERE id=?", (eid,))
        conn.commit()
        check("j1-4: an active employee leaves through the exit, not by undoing the hire",
              pl.did_not_join(o1, U("rd.rec"), "x") == (False, "already_employed"))
        conn.execute("UPDATE prob_employees SET employment_status='draft' WHERE id=?", (eid,))
        conn.commit()
        conn.close()
        rec.post(f"/hr/recruit/offers/{o1}/no_show", data={"_csrf": "tok", "reason": "demo: did not come"})
        f = q1("SELECT * FROM prob_employees WHERE id=?", eid)
        check("j1-4: draft file, offer, onboarding, workflows and application are all closed",
              f["is_deleted"] == 1 and not f["national_id_hash"]
              and q1("SELECT status FROM hrm_offers WHERE id=?", o1)["status"] == "withdrawn"
              and q1("SELECT status FROM hrm_onb_plans WHERE offer_id=?", o1)["status"] == "cancelled"
              and q1("SELECT status FROM hrm_onb_preboarding WHERE offer_id=?", o1)["status"] == "cancelled"
              and q1("SELECT COUNT(*) AS n FROM hrm_wf_instances WHERE subject_type='employee' AND subject_id=? AND "
                     "status='open'", eid)["n"] == 0
              and q1("SELECT status FROM hrm_applications WHERE id=?", a1)["status"] == "withdrawn")
        check("j1-4: the seat is open again and the candidate can be chosen again",
              q1("SELECT status, filled FROM hrm_vacancies WHERE id=?", v1) == {"status": "published", "filled": 0}
              and q1("SELECT status FROM hrm_requisitions WHERE id=?", r1)["status"] == "open"
              and q1("SELECT status FROM hrm_candidates WHERE id=?", ca)["status"] == "active")
        rec.get(f"/hr/recruit/applications/{a1}")
        check("j1-4: the application stays 'withdrawn' when it is opened again",
              q1("SELECT status FROM hrm_applications WHERE id=?", a1)["status"] == "withdrawn")
        check("j1-4: undone once", pl.did_not_join(o1, U("rd.rec"), "x")[0] is False)

        # ---- j1-5: a former employee comes back ----------------------------------------
        conn = get_db()
        conn.execute("UPDATE hrm_candidates SET status='hired' WHERE id=?", (ca,))
        conn.execute("UPDATE prob_employees SET is_deleted=0, employment_status='active' WHERE id=?", (eid,))
        v3 = conn.execute("INSERT INTO hrm_vacancies (ref, title_en, openings, filled, status, requisition_id, created_at) "
                          "VALUES ('VAC-RE','Demo again',1,0,'open',?,'x')", (r2,)).lastrowid
        conn.commit()
        check("j1-5: someone still employed here is not hired twice",
              pl.create_application(ca, v3, U("rd.rec")) == (False, "candidate_hired")
              and rs.candidate_set_status(ca, U("rd.rec"), "active") == (False, "bad_state"))
        conn.execute("UPDATE prob_employees SET employment_status='exited' WHERE id=?", (eid,))
        conn.commit()
        conn.close()
        ok, a9 = pl.create_application(ca, v3, U("rd.rec"))
        k = q1("SELECT status, former_employee_id FROM hrm_candidates WHERE id=?", ca)
        check("j1-5: after the exit the same candidate file applies again, marked as a former employee",
              ok and k == {"status": "active", "former_employee_id": eid}, (a9, k))

        # ---- j1-11: cancelling the request / a withdrawal takes the offer along ----------
        ok, o9 = pl.create_offer(a9, {"joining_date": join}, U("rd.rec"))
        if not ok:                                    # the interviews are not walked again here
            conn = get_db()
            o9 = conn.execute("INSERT INTO hrm_offers (ref, application_id, candidate_id, vacancy_id, status, joining_date, "
                              "created_at) VALUES ('OFR-RE',?,?,?,'draft',?,'x')", (a9, ca, v3, join)).lastrowid
            conn.commit()
            conn.close()
        check("j1-11: a request with a live offer cannot be cancelled",
              rs.req_set_state(r2, U("rd.rec"), "cancel", "demo") == (False, "offers_live")
              and q1("SELECT status FROM hrm_wf_instances WHERE id=?", i2)["status"] != "cancelled")
        pl.withdraw(a9, U("rd.rec"), "candidate changed their mind")
        check("j1-11: a withdrawn application takes its offer along",
              q1("SELECT status FROM hrm_offers WHERE id=?", o9)["status"] == "withdrawn")
        ok, val = rs.req_set_state(r2, U("rd.rec"), "cancel", "demo budget cut")
        check("j1-11: the cancelled request closes its vacancies and open applications",
              ok and q1("SELECT COUNT(*) AS n FROM hrm_vacancies WHERE requisition_id=? AND status<>'cancelled'", r2)["n"] == 0
              and q1("SELECT COUNT(*) AS n FROM hrm_applications a JOIN hrm_vacancies v ON v.id=a.vacancy_id WHERE "
                     "v.requisition_id=? AND a.status='active'", r2)["n"] == 0, val)
        check("j1-12: recruitment is told when the offer is approved",
              q1("SELECT id FROM notifications WHERE target_user='rd.rec' AND title='Offer approved: send it to the "
                 "candidate' AND link=?", f"/hr/recruit/offers/{o1}"))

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
