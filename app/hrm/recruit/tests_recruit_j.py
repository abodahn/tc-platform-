"""HR lane J — recruitment & onboarding: candidate import (staged), candidate files, self-referral,
internal careers, offer letter, offer expiry sweep, onboarding survey analytics, IT hand-off.

Runs as a section of `python -m app.hrm.core.tests_lane_j`; synthetic data only.
"""
import io
from datetime import timedelta


def section(E, check):
    from app.db import utcnow
    from app.hrm.onboard import services as ob
    from app.hrm.recruit import common as rc, extras_j as xj, services as rs
    c, emp, uid = E.c, E.emp, E.uid
    rec, plain = E.client("tj.rec"), E.client("tj.plain")
    today = rc.today()

    # ---- batch import: staged, checked, applied once ----
    ok, pre, _ = rs.create_candidate({"full_name": "Demo Existing J", "mobile": "01000000099"}, E.U("tj.rec"))
    csv = ("Full Name,Email,Phone,Experience,Salary\n"
           "Demo Imp A,impa@example.test,01000000011,3,999\n"
           "Demo Imp B,IMPA@example.test,,,\n"
           ",only-mail@example.test,,,\n"
           "Demo Imp C,,01000000012,abc,\n"
           "Demo Imp D,,01000000099,,\n").encode()
    r = plain.post("/hr/recruit/candidates/import", data={"_csrf": "tok", "file": (io.BytesIO(csv), "c.csv")},
                   content_type="multipart/form-data")
    check("J6 import: a plain user is refused", r.status_code == 403, r.status_code)
    r = rec.post("/hr/recruit/candidates/import", data={"_csrf": "tok", "file": (io.BytesIO(csv), "c.csv")},
                 content_type="multipart/form-data")
    imp = E.one("SELECT * FROM hrm_cand_imports ORDER BY id DESC LIMIT 1")
    check("J6 import: the file is staged, nothing created yet", r.status_code == 302 and imp and imp["status"] == "staged"
          and not E.one("SELECT id FROM hrm_candidates WHERE full_name='Demo Imp A'"), (r.status_code, imp))
    st = {x["row_no"]: (x["status"], x["error"]) for x in
          (dict(y) for y in c.execute("SELECT * FROM hrm_cand_import_rows WHERE import_id=?", (imp["id"],)).fetchall())}
    check("J6 import: per-row checks (ok / duplicate in file / no name / bad number / existing file)",
          st == {2: ("ok", None), 3: ("duplicate", "dup_in_file"), 4: ("error", "name_required"),
                 5: ("error", "bad_number"), 6: ("duplicate", "possible_duplicate")}, st)
    html = rec.get(f"/hr/recruit/candidates/import/{imp['id']}").get_data(as_text=True)
    check("J6 import: the preview lists the rows", "Demo Imp C" in html and "hrm.rec.imp.apply" in html)
    rec.post(f"/hr/recruit/candidates/import/{imp['id']}/apply", data={"_csrf": "tok"})
    a = E.one("SELECT * FROM hrm_candidates WHERE full_name='Demo Imp A'")
    check("J6 import: apply creates the ready rows only (no salary column taken)", a and a["source"] == "import"
          and a["salary_expectation"] is None and not E.one("SELECT id FROM hrm_candidates WHERE full_name='Demo Imp D'"), a)
    check("J6 import: applied once", xj.apply_import(imp["id"], E.U("tj.rec")) == (False, "bad_state"))

    # ---- candidate files ----
    cid = a["id"]
    pdf = b"%PDF-1.4\n% demo\n"
    r = rec.post(f"/hr/recruit/candidates/{cid}/files", data={"_csrf": "tok", "doc_type": "cv",
                                                             "file": (io.BytesIO(pdf), "cv.pdf")},
                 content_type="multipart/form-data")
    d = E.one("SELECT * FROM hrm_cand_docs WHERE candidate_id=? AND file_name='cv.pdf'", (cid,))
    check("J6 file: a PDF CV is stored", r.status_code == 302 and d and d["file_size"] == len(pdf), r.status_code)
    rec.post(f"/hr/recruit/candidates/{cid}/files", data={"_csrf": "tok", "doc_type": "cv",
                                                         "file": (io.BytesIO(b"MZ\x90\x00fake"), "cv.pdf")},
             content_type="multipart/form-data")
    check("J6 file: a program renamed .pdf is refused",
          E.one("SELECT COUNT(*) AS n FROM hrm_cand_docs WHERE candidate_id=? AND file_name='cv.pdf'", (cid,))["n"] == 1)
    big = b"%PDF-" + b"0" * (xj.DOC_MAX + 10)
    check("J6 file: over 5 MB is refused", xj.upload_doc(cid, {"doc_type": "cv"}, _Up(big, "big.pdf"), E.U("tj.rec"))
          == (False, "file_big"))
    r = rec.get(f"/hr/recruit/candidates/{cid}/files/{d['id']}")
    check("J6 file: recruitment downloads it (attachment, nosniff)", r.status_code == 200 and r.data == pdf
          and "attachment" in r.headers.get("Content-Disposition", "") and r.headers.get("X-Content-Type-Options") == "nosniff")
    check("J6 file: a plain user cannot download", plain.get(f"/hr/recruit/candidates/{cid}/files/{d['id']}").status_code == 403)
    check("J6 file: another candidate's path does not reach it",
          rec.get(f"/hr/recruit/candidates/{pre}/files/{d['id']}").status_code == 404)
    xj.upload_doc(cid, {"doc_type": "id"}, _Up(pdf, "id.pdf"), E.U("tj.rec"))
    did = E.one("SELECT id FROM hrm_cand_docs WHERE file_name='id.pdf'")["id"]
    check("J6 file: an ID scan needs hrm_sensitive_view", rec.get(f"/hr/recruit/candidates/{cid}/files/{did}").status_code == 404
          and E.client("tj.hrm").get(f"/hr/recruit/candidates/{cid}/files/{did}").status_code == 200)
    check("J6 file: downloads are audited",
          E.one("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_rec_doc_download'")["n"] >= 2)

    # ---- requisitions + vacancies (direct, synthetic) ----
    now = utcnow()
    rid = c.execute("INSERT INTO hrm_requisitions (ref, status, dept_id, job_id, title, headcount, requester_user_id, "
                    "created_at, updated_at) VALUES ('REQ-J1','open',?,?,'Demo Clerk J',2,?,?,?)",
                    (E.org["D1"], E.org["J2"], uid["tj.mgr"], now, now)).lastrowid
    v_int = c.execute("INSERT INTO hrm_vacancies (ref, requisition_id, job_id, title_en, dept_id, openings, filled, status, "
                      "is_internal, created_at, updated_at) VALUES ('VAC-J1',?,?,'Demo Clerk J',?,2,0,'open',1,?,?)",
                      (rid, E.org["J2"], E.org["D1"], now, now)).lastrowid
    v_ext = c.execute("INSERT INTO hrm_vacancies (ref, requisition_id, job_id, title_en, dept_id, openings, filled, status, "
                      "is_internal, created_at, updated_at) VALUES ('VAC-J2',?,?,'Demo External J',?,1,0,'open',0,?,?)",
                      (rid, E.org["J2"], E.org["D1"], now, now)).lastrowid
    c.commit()

    # ---- internal careers ----
    e1 = E.client("tj.e1")
    html = e1.get("/hr/careers").get_data(as_text=True)
    check("J6 careers: lists internal vacancies only", "VAC-J1" in html and "VAC-J2" not in html)
    check("J6 careers: needs an employee link", plain.get("/hr/careers").status_code == 403)
    e1.post(f"/hr/careers/{v_int}/apply", data={"_csrf": "tok"})
    k = E.one("SELECT * FROM hrm_candidates WHERE internal_employee_id=?", (emp["TJ-1"],))
    ap = E.one("SELECT * FROM hrm_applications WHERE candidate_id=? AND vacancy_id=?", (k["id"], v_int)) if k else None
    check("J6 careers: applying makes my internal candidate + application", k and k["is_internal"] == 1 and ap
          and ap["source"] == "internal" and ap["owner_user_id"] is None, (k, ap))
    check("J6 careers: a second application is refused", xj.careers_apply(v_int, E.U("tj.e1")) == (False, "duplicate"))
    check("J6 careers: a non-internal vacancy is refused", xj.careers_apply(v_ext, E.U("tj.e1")) == (False, "vacancy_closed"))
    check("J6 careers: the hiring manager cannot apply to their own requisition",
          xj.careers_apply(v_int, E.U("tj.mgr")) == (False, "internal_own_requisition"))
    check("J6 careers: my application shows on the page", "hrm.rec.car.applied" in e1.get("/hr/careers").get_data(as_text=True))
    r = e1.post(f"/hr/careers/{v_int}/apply")
    check("J6 careers: apply without CSRF is refused", r.status_code in (400, 403), r.status_code)
    # an internal applicant who is a recruiter never handles their own application
    from app.hrm import services as p0
    c.execute("INSERT INTO prob_employees (employee_code, employee_name, dept_id, employment_status, active, is_deleted) "
              "VALUES ('TJ-REC', 'Demo TJ-REC', ?, 'active', 1, 0)", (E.org["D2"],))
    c.commit()
    emp_rec = E.one("SELECT id FROM prob_employees WHERE employee_code='TJ-REC'")["id"]
    p0.link_user(emp_rec, uid["tj.rec"], E.U("tj.hrm"))
    ok, aid = xj.careers_apply(v_int, E.U("tj.rec"))
    ap = E.one("SELECT * FROM hrm_applications WHERE id=?", (aid,)) if ok else None
    check("J6 careers: a recruiter can apply internally", ok and ap, aid)
    mine = [t for t in E.wf.pending_for(E.U("tj.rec")) if ap and t["instance_id"] == ap["wf_instance_id"]]
    t_own = E.one("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status='open'", (ap["wf_instance_id"],)) if ap else None
    res = E.wf.act(t_own["id"], E.U("tj.rec"), "approve") if t_own else {"ok": False, "error": "no task"}
    check("J6 careers: the applicant cannot act on any step of their own selection, nor sees it in the inbox",
          not mine and not res["ok"] and res["error"] == "self_approval", (mine, res))
    check("J6 careers: ...nor open their own application", ap and rec.get(f"/hr/recruit/applications/{aid}").status_code == 403)
    kc = E.one("SELECT id FROM hrm_candidates WHERE internal_employee_id=?", (emp_rec,))
    check("J6 careers: the applicant cannot open their own candidate file",
          kc and rec.get(f"/hr/recruit/candidates/{kc['id']}").status_code == 404)
    check("J6 careers: ...but other recruitment staff can", kc and E.client("tj.hrm").get(
        f"/hr/recruit/candidates/{kc['id']}").status_code == 200)
    # a former employee flagged 'blacklisted' at exit is refused in the pipeline
    c.execute("INSERT INTO hrm_exits (reference, employee_id, kind, status, rehire_status, rehire_note, created_at) "
              "VALUES ('EX-J9', ?, 'termination', 'completed', 'blacklisted', 'Demo reason', 'x')", (emp["TJ-3"],))
    c.commit()
    ok, cid_bl, _ = rs.create_candidate({"full_name": "Demo Former J", "mobile": "01000000077"}, E.U("tj.rec"))
    c.execute("UPDATE hrm_candidates SET former_employee_id=? WHERE id=?", (emp["TJ-3"], cid_bl))
    c.commit()
    from app.hrm.recruit import pipeline as pl
    check("J6 rehire: a blacklisted former employee cannot enter a pipeline",
          pl.create_application(cid_bl, v_ext, E.U("tj.rec")) == (False, "candidate_blacklisted"))
    html = E.client("tj.hrm").get(f"/hr/recruit/candidates/{cid_bl}").get_data(as_text=True)
    check("J6 rehire: the flag shows on the candidate file (sensitive view)", "hrm.rec.cand.former_flag" in html, html[:200])

    # ---- self-referral ----
    r = e1.post("/hr/me/referral", data={"_csrf": "tok", "full_name": "Demo Friend J", "mobile": "01000000123",
                                         "vacancy_id": str(v_ext)})
    check("J6 referral: consent is required", not E.one("SELECT id FROM hrm_candidates WHERE full_name='Demo Friend J'"))
    e1.post("/hr/me/referral", data={"_csrf": "tok", "full_name": "Demo Friend J", "mobile": "01000000123",
                                     "vacancy_id": str(v_ext), "consent": "1", "employee_id": str(emp["TJ-2"])})
    f = E.one("SELECT f.*, k.source FROM hrm_referrals f JOIN hrm_candidates k ON k.id=f.candidate_id "
              "WHERE k.full_name='Demo Friend J'")
    check("J6 referral: recorded with ME as the referrer (a posted employee id is ignored)",
          f and f["referrer_employee_id"] == emp["TJ-1"] and f["source"] == "referral" and f["vacancy_id"] == v_ext, f)
    E.client("tj.e2").post("/hr/me/referral", data={"_csrf": "tok", "full_name": "Demo Other Ref J",
                                                    "email": "other@example.test", "consent": "1"})
    html = e1.get("/hr/me/referral").get_data(as_text=True)
    check("J6 referral: I see only my own referrals", "Demo Friend J" in html and "Demo Other Ref J" not in html)
    E.client("tj.e2").post("/hr/me/referral", data={"_csrf": "tok", "full_name": "Demo Dup J",
                                                    "mobile": "01000000123", "consent": "1"})
    fd = E.one("SELECT f.note FROM hrm_referrals f JOIN hrm_candidates k ON k.id=f.candidate_id WHERE k.full_name='Demo Dup J'")
    check("J6 referral: an existing file is flagged to HR, not shown to the employee",
          fd and "possible duplicate" in (fd["note"] or "")
          and "Demo Friend J" not in E.client("tj.e2").get("/hr/me/referral").get_data(as_text=True))
    check("J6 referral: recruiters get a bell", E.one("SELECT COUNT(*) AS n FROM notifications WHERE module='hrm' AND "
                                                      "target_user='tj.rec' AND title='New employee referral'")["n"] >= 1)

    # ---- offers: letter + expiry ----
    def offer(status, valid):
        oid = c.execute("INSERT INTO hrm_offers (ref, status, application_id, candidate_id, vacancy_id, position, dept_id, "
                        "basic_salary, currency, joining_date, valid_until, sent_by_user_id, created_by_user_id, "
                        "created_at, updated_at) VALUES (?,?,?,?,?,'Demo Clerk J',?,'4000.00','EGP',?,?,?,?,?,?)",
                        (f"OFF-J{status}", status, ap["id"], k["id"], v_int, E.org["D1"],
                         (today + timedelta(days=30)).isoformat(), valid.isoformat(), uid["tj.rec"], uid["tj.rec"],
                         now, now)).lastrowid
        c.commit()
        return oid
    o_old = offer("approved", today - timedelta(days=1))
    o_new = offer("sent", today + timedelta(days=5))
    o_draft = offer("draft", today + timedelta(days=5))
    r = rec.get(f"/hr/recruit/offers/{o_new}/letter.pdf")
    check("J6 offer letter: an Arabic PDF for a sent offer", r.status_code == 200 and r.data[:5] == b"%PDF-", r.status_code)
    check("J6 offer letter: not for a draft", rec.get(f"/hr/recruit/offers/{o_draft}/letter.pdf").status_code == 404)
    check("J6 offer letter: a plain user is refused", plain.get(f"/hr/recruit/offers/{o_new}/letter.pdf").status_code == 403)
    check("J6 offer letter: audited", E.one("SELECT COUNT(*) AS n FROM audit_logs WHERE action='hrm_rec_offer_letter'")["n"] == 1)
    res = xj.expire_offers_sweep()
    check("J6 offer expiry: past validity -> expired, a valid one is untouched",
          E.one("SELECT status FROM hrm_offers WHERE id=?", (o_old,))["status"] == "expired"
          and E.one("SELECT status FROM hrm_offers WHERE id=?", (o_new,))["status"] == "sent" and res["offers_expired"] == 1, res)
    check("J6 offer expiry: logged as an offer event",
          E.one("SELECT COUNT(*) AS n FROM hrm_offer_events WHERE offer_id=? AND kind='expired'", (o_old,))["n"] == 1)
    check("J6 offer expiry: runs again harmlessly", xj.expire_offers_sweep()["offers_expired"] == 0)
    from app.approvals import scheduler
    check("J6 offer expiry: wired into the scheduler pass", any(n == "hrm_offer_expiry" for n, _ in scheduler._sweeps()))

    # ---- onboarding survey + analytics ----
    ok, pid = ob.plan_create_manual({"employee_id": emp["TJ-4"], "start_date": today.isoformat()}, E.U("tj.rec"))
    check("J6 survey: plan for the test", ok, pid)
    e4 = E.client("tj.e4")
    e4.post(f"/hr/onboarding/plans/{pid}/survey", data={"_csrf": "tok", "respondent": "new_hire", "milestone": "day1",
                                                        "q_welcome": "5", "q_equipment": "4", "comment": "demo"})
    s = E.one("SELECT * FROM hrm_onb_surveys WHERE plan_id=? ORDER BY id DESC LIMIT 1", (pid,))
    check("J6 survey: milestone + answers stored, score = rounded mean", s and s["milestone"] == "day1"
          and s["score"] == 5 and '"equipment": 4' in (s["answers_json"] or ""), s)
    r = E.client("tj.e5").post(f"/hr/onboarding/plans/{pid}/survey", data={"_csrf": "tok", "respondent": "new_hire",
                                                                         "q_welcome": "1"})
    check("J6 survey: someone else cannot answer as the new hire",
          E.one("SELECT COUNT(*) AS n FROM hrm_onb_surveys WHERE plan_id=?", (pid,))["n"] == 1, r.status_code)
    a1 = xj.survey_analytics(c)
    check("J6 survey analytics: one answer is hidden", a1["grid"]["day1"]["welcome"]["avg"] is None
          and a1["grid"]["day1"]["welcome"]["n"] == 1)
    for v in ("4", "3"):
        ob.add_survey(pid, {"respondent": "new_hire", "milestone": "day1", "q_welcome": v}, E.U("tj.rec"))
    a3 = xj.survey_analytics(c)
    check("J6 survey analytics: three answers -> average 4.0", str(a3["grid"]["day1"]["welcome"]["avg"]) == "4.0", a3["grid"]["day1"])
    check("J6 survey analytics: no names, no comments", "tj." not in str(a3) and "demo" not in str(a3))
    check("J6 survey analytics page: onboarding view only",
          E.client("tj.rec").get("/hr/onboarding/surveys").status_code == 200 and e4.get("/hr/onboarding/surveys").status_code == 403)

    # ---- IT hand-off (soft link) ----
    r = e4.post("/hr/onboarding/it-handoffs", data={"_csrf": "tok", "plan_id": str(pid), "items": "Laptop"})
    check("J6 IT hand-off: the new hire cannot create one", r.status_code == 403, r.status_code)
    rec.post("/hr/onboarding/it-handoffs", data={"_csrf": "tok", "plan_id": str(pid), "items": "Laptop, email account"})
    h = E.one("SELECT * FROM hrm_it_handoffs WHERE plan_id=?", (pid,))
    check("J6 IT hand-off: recorded open, IT belled", h and h["status"] == "open" and E.one(
        "SELECT COUNT(*) AS n FROM notifications WHERE target_user='tj.it' AND title='IT equipment for a new joiner'")["n"] == 1, h)
    items = ob.work_items(E.U("tj.it"))
    check("J6 IT hand-off: on IT's /my-work", any(i["kind"] == "it_handoff" for i in items), items)
    check("J6 IT hand-off: not on a non-IT user's /my-work", not any(i["kind"] == "it_handoff" for i in ob.work_items(E.U("tj.rec"))))
    check("J6 IT hand-off: /my-work renders it", "hrm.rec.mywork.it_handoff" in E.client("tj.it").get("/my-work").get_data(as_text=True))
    E.client("tj.it").post(f"/hr/onboarding/it-handoffs/{h['id']}/done", data={"_csrf": "tok", "note": "TAG-J1"})
    check("J6 IT hand-off: IT marks it ready", E.one("SELECT status FROM hrm_it_handoffs WHERE id=?", (h["id"],))["status"] == "done")
    check("J6 IT hand-off: done once", xj.it_handoff_done(h["id"], {}, E.U("tj.it")) == (False, "bad_state"))
    check("J6 IT hand-off: plan page shows it", "Laptop, email account" in rec.get(
        f"/hr/onboarding/plans/{pid}").get_data(as_text=True))
    for p in ("/hr/onboarding/it-handoffs", "/hr/recruit/candidates/import", f"/hr/recruit/candidates/{cid}",
              f"/hr/recruit/offers/{o_new}", "/hr/recruit/candidates"):
        check(f"J6 page renders: {p}", rec.get(p).status_code == 200, rec.get(p).status_code)
    check("J6 page renders: /hr/me/onboarding with the survey form",
          "hrm.onb.sv.q_welcome" in e4.get("/hr/me/onboarding").get_data(as_text=True))


class _Up:
    """A minimal upload object (read + filename) for service-level calls."""
    def __init__(self, raw, name):
        self._b, self.filename = io.BytesIO(raw), name

    def read(self, n=-1):
        return self._b.read(n)
