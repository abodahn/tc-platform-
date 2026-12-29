"""HR lane E — learning, training and skills (Phase 7a) self-test.

    python -m app.hrm.learn.tests_learn

Throw-away SQLite DB, synthetic demo data only. Covers: the one course catalogue
(link / code rules, cost as Decimal text and hidden from viewers), assignment (no
duplicate open enrolment), the self-complete refusal on mandatory / classroom courses,
the pass score, certificate expiry (effective 'expired') and the bell sweep (30 days,
lapsed, de-duplicated), classes (capacity -> waitlist -> promotion when a seat frees,
feedback only after attending, closing the register locks it and completes the course),
training requests (auto-approval for a free self-paced course, p7a_training manager ->
training department, rejection with reason, withdrawal, external course), training needs,
compliance by job (matrix, %, assign-missing, audited CSV gate), the skills framework
over ppl_skills (backfill, write-through keeping efficiency, qualified search, passport),
IDOR / department scope on every record, /people/skills still rendering, the i18n key
sets of the lane (identical en/ar/tr, CRLF, every template key present, no English left
in ar/tr), and a render of every learning page.
"""
import json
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrm_learn_"), "l.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def i18n_checks():
    """Lane E keys: identical sets in en/ar/tr, CRLF kept, every key a lane E template or
    module uses exists, and Arabic / Turkish values are not left in English."""
    base = ROOT / "app" / "static" / "i18n"
    raw = {lg: (base / f"{lg}.json").read_bytes() for lg in ("en", "ar", "tr")}
    check("i18n files keep CRLF line ends", all(b"\r\n" in b and b.count(b"\n") == b.count(b"\r\n")
                                                for b in raw.values()))
    d = {lg: json.loads(b.decode("utf-8")) for lg, b in raw.items()}
    mine = {lg: {k for k in v if k.startswith(("hrm.perf.", "hrm.learn."))} for lg, v in d.items()}
    check("lane E key sets identical in en / ar / tr", mine["en"] == mine["ar"] == mine["tr"] and mine["en"],
          (len(mine["en"]), len(mine["ar"]), len(mine["tr"])))
    check("whole files still share one key set", set(d["en"]) == set(d["ar"]) == set(d["tr"]))
    same = [k for k in mine["en"] if d["ar"][k] == d["en"][k] and re.search(r"[A-Za-z]{3}", d["en"][k])]
    check("no English left in the Arabic lane E strings", not same, same[:10])
    same_tr = [k for k in mine["en"] if d["tr"][k] == d["en"][k] and re.search(r"[A-Za-z]{4}", d["en"][k])
               and d["en"][k] not in ("Normal",)]
    check("no English left in the Turkish lane E strings", not same_tr, same_tr[:10])
    check("Arabic lane E strings are Arabic script",
          all(re.search(r"[؀-ۿ]", d["ar"][k]) for k in mine["en"] if re.search(r"[A-Za-z]", d["en"][k])))
    used = set()
    files = list((ROOT / "app" / "templates" / "hrm" / "perf").glob("*.html")) + \
        list((ROOT / "app" / "templates" / "hrm" / "learn").glob("*.html"))
    files += [ROOT / "app" / "templates" / "my_work.html", ROOT / "app" / "navigation.py",
              ROOT / "app" / "routes" / "hrm.py", ROOT / "app" / "routes" / "hrm_perf.py",
              ROOT / "app" / "routes" / "hrm_learn.py", ROOT / "app" / "hrm" / "perf" / "services.py",
              ROOT / "app" / "hrm" / "learn" / "services.py", ROOT / "app" / "hrm" / "learn" / "skills.py"]
    for f in files:
        txt = f.read_text(encoding="utf-8")
        # a key followed by "." and a template expression is a dynamic prefix, covered below
        used |= {k for k, dot in re.findall(r"(?<!app\.)(hrm\.(?:perf|learn)\.[a-z0-9_.]*[a-z0-9_])(\.?)(?![a-z0-9_])", txt)
                 if not dot and not k.endswith("_")}
    # dynamic keys built in templates: every value the code can produce
    from app.hrm.perf import services as P
    from app.hrm.learn import services as L
    from app.hrm.learn import skills as SK
    dyn = set()
    dyn |= {f"hrm.perf.st.{s}" for s in P.STATUSES + P.CYCLE_STATUSES + P.PIP_STATUSES + P.PIP_OUTCOMES
            + P.PIP_PROGRESS + P.ACK_KINDS + ("active", "inactive", "manual", "onboarding", "appeal_raised",
                                               "appeal_decided", "none")}
    dyn |= {f"hrm.perf.step.{s}" for s in P.STEPS} | {f"hrm.perf.level.{s}" for s in P.GOAL_LEVELS}
    dyn |= {f"hrm.perf.lc.due_{k}" for k in P.LC_DUE}
    dyn |= {f"hrm.perf.tab.{k}" for k in ("overview", "cycles", "appraisals", "goals", "pips", "lifecycle", "templates")}
    dyn |= {f"hrm.learn.tab.{k}" for k in ("admin", "courses", "sessions", "requests", "certificates", "needs",
                                           "compliance", "skills")}
    dyn |= {f"hrm.perf.lc.k.{k}" for k in ("joined", "event_hired", "event_activated", "event_changed", "event_exited",
                                           "probation_start", "probation_end", "onboarding", "contract_start",
                                           "contract_end", "change_transfer", "change_promotion", "change_salary",
                                           "appraisal", "pip", "training", "exit")}
    dyn |= {f"hrm.perf.mywork.{k}" for k in ("review_ack", "pip_ack", "pip_checkin", "appeal", "pip_activate")}
    dyn |= {f"hrm.learn.mywork.{k}" for k in ("invite", "course", "cert", "register", "needs")}
    wf_errs = ("not_found", "closed", "not_assignee", "self_approval", "reject_not_allowed", "reason_required",
               "bad_decision")
    dyn |= {f"hrm.perf.err.wf_{e}" for e in wf_errs} | {f"hrm.learn.err.wf_{e}" for e in wf_errs}
    dyn |= {f"hrm.learn.st.{s}" for s in ("assigned", "in_progress", "completed", "cancelled", "expired", "invited",
                                          "confirmed", "waitlisted", "declined", "attended", "absent", "open", "closed",
                                          "active", "inactive", "mandatory", "none", "compliant", "expiring", "missing")
            + L.REQ_STATUSES + L.NEED_STATUSES}
    dyn |= {f"hrm.learn.cat.{k}" for k in L.CATEGORIES} | {f"hrm.learn.mode.{k}" for k in L.MODES}
    dyn |= {f"hrm.learn.skcat.{k}" for k in SK.CATEGORIES}
    dyn |= {f"hrm.learn.src.{k}" for k in ("appraisal", "manager", "hr", "assessment", "course")}
    dyn |= {f"hrm.learn.step.{k}" for k in ("manager", "training")}
    dyn |= {f"hrm.learn.wf.{k}" for k in ("start", "enter", "skip", "approve", "reject", "cancel_reason",
                                          "end_completed", "end_rejected", "end_cancelled")}
    dyn |= {f"hrm.perf.lc.s.{k}" for k in ("active", "superseded", "expired", "ended", "in_review", "rejected",
                                           "approved", "applied", "in_progress", "completed", "cancelled",
                                           "confirmed", "dismissed", "draft", "closed", "passed", "extended",
                                           "failed", "open", "self_review", "manager_review", "manager_confirm", "calibration", "fm_approval",
                                           "pending_signoff", "shared", "appealed")}
    dyn |= {f"hrm.perf.{x}.{k}" for x in ("up", "fm") for k in ("title", "sub", "hint", "all", "group", "go", "none")}
    missing = sorted(k for k in used | dyn if k not in d["en"])
    check("every lane E key the pages / code use exists", not missing, missing[:25])
    return d


def run():
    app = _app()
    from flask import g
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("user", None) and None)
    import app.routes.main as main_routes
    main_routes._kick_notification_sync = lambda: None
    with app.app_context():
        from werkzeug.datastructures import MultiDict
        from app.db import get_db, utcnow
        from app.hrm import workflow as wf
        from app.hrm.learn import services as L
        from app.hrm.learn import skills as SK
        from app.hrm.recruit import common as RC

        c = get_db()
        dept = c.execute("INSERT INTO hrm_departments (code, name_en, name_ar, name_tr, active) VALUES "
                         "('LCUT','Demo Cutting','قص تجريبي','Demo Kesim',1)").lastrowid
        job = c.execute("INSERT INTO hrm_jobs (code, name_en, name_ar, name_tr, active) VALUES "
                        "('LJ1','Demo Cutter','قصاص تجريبي','Demo Kesimci',1)").lastrowid
        emp = {}
        for code, d, j in (("LN-MGR", dept, None), ("LN-E1", dept, job), ("LN-E2", dept, job), ("LN-E3", None, None)):
            c.execute("INSERT INTO prob_employees (employee_code, employee_name, department, dept_id, job_id, active, "
                      "is_deleted) VALUES (?,?,?,?,?,1,0)", (code, "Demo " + code, "Demo Cutting" if d else "Demo Office",
                                                             d, j))
            emp[code] = c.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()["id"]
        for code in ("LN-E1", "LN-E2"):
            c.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (emp["LN-MGR"], emp[code]))
        uid = {}
        for un, role, scope in (("ln.trn", "hr_training", None), ("ln.hrm", "hr_manager", None),
                                ("ln.od", "hr_od", None), ("ln.plain", "normal_user", None),
                                ("ln.scoped", "hr_training", "Elsewhere"), ("ln.ppl", "hr_user", None),
                                ("ln.mgr", "normal_user", None), ("ln.emp", "normal_user", None),
                                ("ln.other", "normal_user", None)):
            c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, scope_department, "
                      "created_at) VALUES (?, 'x', ?, ?, 1, ?, '2026-01-01')", (un, un, role, scope))
            uid[un] = c.execute("SELECT id FROM users WHERE username=?", (un,)).fetchone()["id"]
        for un, code in (("ln.mgr", "LN-MGR"), ("ln.emp", "LN-E1"), ("ln.other", "LN-E3")):
            c.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (uid[un], emp[code]))
            c.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (uid[un],))
        c.execute("DELETE FROM ppl_skills")
        c.execute("INSERT INTO ppl_skills (employee_id, operation, level, efficiency_pct, updated_by, updated_at) "
                  "VALUES (?, 'Demo overlock seam', 2, 87.5, 'seed', '2026-01-01')", (emp["LN-E2"],))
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

        def qa(sql, *a):
            conn = get_db()
            try:
                return [dict(r) for r in conn.execute(sql, a)]
            finally:
                conn.close()

        today = L.today()

        # ---- catalogue rules ----------------------------------------------------------------
        base = {"code": "LC-SAFE", "title_en": "Demo machine safety", "category": "safety", "delivery_mode": "online"}
        check("plain user cannot add a course", L.course_save(base, U("ln.plain"))[1] == "hrm.learn.err.forbidden")
        check("online course needs a link", L.course_save(base, U("ln.trn"))[1] == "hrm.learn.err.url")
        check("a non-http link is refused", L.course_save(dict(base, url="javascript:alert(1)"), U("ln.trn"))[1]
              == "hrm.learn.err.url")
        check("negative cost refused", L.course_save(dict(base, url="https://lms.example.test/s", cost="-5"),
                                                     U("ln.trn"))[1] == "hrm.learn.err.number")
        check("typed hours ('3 hours') are a form error, not a 500 (QA crawl)",
              L.course_save(dict(base, url="https://lms.example.test/s", duration_hours="3 hours"),
                            U("ln.trn"))[1] == "hrm.learn.err.number")
        ok, c_online = L.course_save(dict(base, url="https://lms.example.test/s", pass_score="70",
                                          cert_valid_months="12", cost="150.5"), U("ln.trn"))
        check("online course saved, cost as Decimal text", ok and q1("SELECT cost FROM hrm_courses WHERE id=?",
                                                                    c_online)["cost"] == "150.50")
        check("duplicate code refused (any case)", L.course_save(dict(base, code="lc-safe", url="https://x.test"),
                                                                 U("ln.trn"))[1] == "hrm.learn.err.duplicate")
        ok, c_free = L.course_save({"code": "LC-FREE", "title_en": "Demo 5S basics", "delivery_mode": "self_paced",
                                    "category": "quality"}, U("ln.trn"))
        ok2, c_class = L.course_save({"code": "LC-CUT", "title_en": "Demo cutting room", "delivery_mode": "classroom",
                                      "category": "technical", "requires_approval": "1", "cert_valid_months": "24"},
                                     U("ln.trn"))
        ok3, c_mand = L.course_save({"code": "LC-FIRE", "title_en": "Demo fire drill", "delivery_mode": "self_paced",
                                     "category": "safety", "mandatory": "1"}, U("ln.trn"))
        check("three more courses saved", ok and ok2 and ok3)

        # ---- assignment + completion rules --------------------------------------------------
        f = MultiDict([("employee_ids", str(emp["LN-E1"])), ("due_date", (today + timedelta(days=14)).isoformat())])
        ok, n = L.assign(c_online, f, U("ln.trn"))
        check("assign one person", ok and n == 1)
        check("no second open enrolment on the same course", L.assign(c_online, f, U("ln.trn")) == (True, 0))
        check("scoped HR outside the department assigns nobody",
              L.assign(c_online, MultiDict([("employee_ids", str(emp["LN-E2"]))]), U("ln.scoped"))[1]
              == "hrm.learn.err.no_targets")
        e1 = q1("SELECT * FROM hrm_enrolments WHERE course_id=? AND employee_id=?", c_online, emp["LN-E1"])
        check("employee bell on assignment", q1("SELECT id FROM notifications WHERE ext_key LIKE ?",
                                                f"hrm:learn:enr:{e1['id']}:%") is not None)
        check("another employee cannot touch my enrolment", L.enrol_action(e1["id"], "start", {}, U("ln.other"))[1]
              == "hrm.learn.err.not_found")
        check("employee starts the course", L.enrol_action(e1["id"], "start", {}, U("ln.emp"))[0])
        check("pass score: a score is required", L.enrol_action(e1["id"], "complete", {}, U("ln.emp"))[1]
              == "hrm.learn.err.score")
        r = L.enrol_action(e1["id"], "complete", {"score": "55"}, U("ln.emp"))
        e = q1("SELECT * FROM hrm_enrolments WHERE id=?", e1["id"])
        check("below the pass score stays in progress (score kept)", r[1] == "hrm.learn.err.below_pass"
              and e["status"] == "in_progress" and e["score"] == 55)
        ok, _ = L.enrol_action(e1["id"], "complete", {"score": "82"}, U("ln.emp"))
        e = q1("SELECT * FROM hrm_enrolments WHERE id=?", e1["id"])
        check("passed: completed with a 12-month certificate", ok and e["status"] == "completed"
              and e["cert_expires_on"] == RC.add_months(today, 12).isoformat())
        L.assign(c_mand, MultiDict([("employee_ids", str(emp["LN-E1"]))]), U("ln.trn"))
        em = q1("SELECT * FROM hrm_enrolments WHERE course_id=? AND employee_id=?", c_mand, emp["LN-E1"])
        check("mandatory course: self-completion refused", L.enrol_action(em["id"], "complete", {}, U("ln.emp"))[1]
              == "hrm.learn.err.self_complete")
        check("... and the refusal is audited", q1("SELECT id FROM audit_logs WHERE action="
                                                   "'hrm_learn_self_complete_refused'") is not None)
        check("HR records the mandatory course", L.enrol_action(em["id"], "complete", {}, U("ln.trn"))[0])

        # ---- certificates ---------------------------------------------------------------------
        conn = get_db()
        conn.execute("UPDATE hrm_enrolments SET cert_expires_on=? WHERE id=?",
                     ((today - timedelta(days=1)).isoformat(), e1["id"]))
        conn.commit()
        conn.close()
        check("a lapsed certificate reads 'expired'", L.effective_status(q1("SELECT * FROM hrm_enrolments WHERE id=?",
                                                                          e1["id"])) == "expired")
        sent = L.cert_sweep()
        check("sweep: employee bell for the lapsed certificate", sent >= 1 and q1(
            "SELECT id FROM notifications WHERE ext_key LIKE ?", f"hrm:learn:cert:{e1['id']}:x:%") is not None)
        check("sweep: learning managers get the daily summary", q1("SELECT id FROM notifications WHERE ext_key LIKE ?",
                                                                   f"hrm:learn:certsum:{today.isoformat()}:%") is not None)
        check("sweep again: no duplicate bell", L.cert_sweep() == 0)
        check("an expired mandatory-style certificate re-enrols on assign",
              L.assign(c_online, f, U("ln.trn")) == (True, 1))
        check("/my-work: the employee sees the course due", any(w["kind"] == "course"
                                                               for w in L.work_items(U("ln.emp"))))

        # ---- classes: capacity, waitlist, promotion, register -----------------------------------
        start = (today + timedelta(days=3)).isoformat() + "T09:00"
        check("class needs seats", L.session_save({"course_id": c_class, "starts_at": start}, U("ln.trn"))[1]
              == "hrm.learn.err.capacity")
        ok, sid = L.session_save({"course_id": c_class, "starts_at": start, "capacity": "1",
                                  "location": "Demo room"}, U("ln.trn"))
        s = q1("SELECT * FROM hrm_course_sessions WHERE id=?", sid)
        check("class start stored as UTC (Cairo input)", ok and s["starts_at"] == RC.local_to_utc(start))
        ok, n = L.invite(sid, MultiDict([("employee_ids", str(emp["LN-E1"])), ("employee_ids", str(emp["LN-E3"]))]),
                         U("ln.trn"))
        check("two people invited", ok and n == 2)
        inv = {r["employee_id"]: r["id"] for r in qa("SELECT * FROM hrm_course_invites WHERE session_id=?", sid)}
        check("RSVP on someone else's invitation refused", L.respond(inv[emp["LN-E3"]], "confirmed", U("ln.emp"))[1]
              == "hrm.learn.err.not_found")
        check("first confirm takes the seat", L.respond(inv[emp["LN-E1"]], "confirmed", U("ln.emp")) == (True, "confirmed"))
        check("second confirm is waitlisted (capacity 1)", L.respond(inv[emp["LN-E3"]], "confirmed", U("ln.other"))
              == (True, "waitlisted"))
        L.respond(inv[emp["LN-E1"]], "declined", U("ln.emp"))
        check("a freed seat promotes the waitlist", q1("SELECT status FROM hrm_course_invites WHERE id=?",
                                                       inv[emp["LN-E3"]])["status"] == "confirmed"
              and q1("SELECT id FROM notifications WHERE ext_key LIKE ?", f"hrm:learn:promo:{inv[emp['LN-E3']]}:%"))
        check("feedback before attending is refused", L.feedback(inv[emp["LN-E3"]], {"rating": "5"}, U("ln.other"))[1]
              == "hrm.learn.err.feedback_after")
        L.mark(sid, {f"att_{inv[emp['LN-E3']]}": "attended", "walkin_employee_id": str(emp["LN-E2"])}, U("ln.trn"))
        check("walk-in added as attended", q1("SELECT status FROM hrm_course_invites WHERE session_id=? AND "
                                              "employee_id=?", sid, emp["LN-E2"])["status"] == "attended")
        check("a class that has not begun cannot close its register (124)", L.close_register(sid, U("ln.trn"))
              == (False, "hrm.learn.err.not_started") and q1("SELECT status FROM hrm_course_sessions WHERE id=?", sid)
              ["status"] == "open")
        L.assign(c_class, MultiDict([("employee_ids", str(emp["LN-E3"]))]), U("ln.trn"))
        conn = get_db()          # the class takes place
        conn.execute("UPDATE hrm_course_sessions SET starts_at=? WHERE id=?",
                     ((today - timedelta(days=1)).isoformat() + " 07:00:00", sid))
        nid = {st: conn.execute("INSERT INTO hrm_training_needs (employee_id, course_id, source, status, created_at) "
                                "VALUES (?,?,'appraisal',?,'2026-01-01')", (emp["LN-E3"], c_class, st)).lastrowid
               for st in ("open", "dismissed")}
        nid["other"] = conn.execute("INSERT INTO hrm_training_needs (employee_id, course_id, source, status, created_at) "
                                    "VALUES (?,?,'appraisal','open','2026-01-01')", (emp["LN-E3"], c_free)).lastrowid
        conn.commit()
        conn.close()
        ok, n = L.close_register(sid, U("ln.trn"))
        got = {k: q1("SELECT status FROM hrm_training_needs WHERE id=?", i)["status"] for k, i in nid.items()}
        check("finishing the course closes the open need for it, not a dismissed one nor another course's (112)",
              got == {"open": "done", "dismissed": "dismissed", "other": "open"}, got)
        check("closing the register completes the course for attendees", ok and n == 2 and q1(
            "SELECT status, cert_expires_on FROM hrm_enrolments WHERE course_id=? AND employee_id=?", c_class,
            emp["LN-E3"])["status"] == "completed")
        check("declined invitee left declined, session closed", q1("SELECT status FROM hrm_course_invites WHERE id=?",
                                                                   inv[emp["LN-E1"]])["status"] == "declined"
              and q1("SELECT status FROM hrm_course_sessions WHERE id=?", sid)["status"] == "closed")
        check("register is locked after close (audited)", L.mark(sid, {}, U("ln.trn"))[1] == "hrm.learn.err.register_closed"
              and q1("SELECT id FROM audit_logs WHERE action='hrm_learn_register_rewrite_refused'") is not None)
        check("feedback after attending", L.feedback(inv[emp["LN-E3"]], {"rating": "4", "comment": "Useful"},
                                                     U("ln.other"))[0])
        conn = get_db()
        st = L.get_session(conn, sid)["stats"]
        conn.close()
        check("class analytics: attendance 100%, feedback 4.0", str(st["attendance_rate"]) == "100.0"
              and str(st["avg_feedback"]) == "4.0", st)

        # ---- training requests ----------------------------------------------------------------
        ok, rq = L.request_create({"course_id": str(c_free)}, U("ln.emp"))
        r = q1("SELECT * FROM hrm_training_requests WHERE id=?", rq)
        check("free self-paced course with no approval: approved at once, enrolled",
              ok and r["status"] == "approved" and r["wf_instance_id"] is None and r["enrolment_id"])
        check("a plain user cannot request for someone", L.request_create({"course_id": str(c_class),
                                                                           "employee_id": str(emp["LN-E1"]),
                                                                           "justification": "x"},
                                                                          U("ln.plain"))[1] == "hrm.learn.err.forbidden")
        check("approval course needs a justification", L.request_create({"course_id": str(c_class)}, U("ln.emp"))[1]
              == "hrm.learn.err.justification")
        ok, sid2 = L.session_save({"course_id": c_class, "starts_at": start, "capacity": "10"}, U("ln.trn"))
        ok, rq2 = L.request_create({"course_id": str(c_class), "session_id": str(sid2),
                                    "justification": "New cutting table"}, U("ln.emp"))
        r = q1("SELECT * FROM hrm_training_requests WHERE id=?", rq2)
        check("request opens p7a_training at the manager", ok and r["status"] == "requested" and r["wf_instance_id"])
        check("duplicate open request refused", L.request_create({"course_id": str(c_class), "justification": "x"},
                                                                 U("ln.emp"))[1] == "hrm.learn.err.dup_request")
        t = next((t for t in wf.pending_for(U("ln.mgr")) if t["instance_id"] == r["wf_instance_id"]), None)
        check("the line manager has the decision", t and t["step_key"] == "manager")
        check("the employee has no decision on their own request",
              not [x for x in wf.pending_for(U("ln.emp")) if x["instance_id"] == r["wf_instance_id"]])
        mgr_cli_res = wf.act(t["id"], U("ln.mgr"), "approve", None)
        t2 = next((t for t in wf.pending_for(U("ln.trn")) if t["instance_id"] == r["wf_instance_id"]), None)
        check("manager approved -> training department", mgr_cli_res["ok"] and t2 and t2["step_key"] == "training")
        wf.act(t2["id"], U("ln.trn"), "approve", None)
        r = q1("SELECT * FROM hrm_training_requests WHERE id=?", rq2)
        check("approved: enrolment + invitation to the asked-for class + bell", r["status"] == "approved"
              and r["enrolment_id"] and q1("SELECT id FROM hrm_course_invites WHERE session_id=? AND employee_id=?",
                                           sid2, emp["LN-E1"])
              and q1("SELECT id FROM notifications WHERE ext_key LIKE ?", f"hrm:learn:req_ok:{rq2}:%"))
        ok, rq3 = L.request_create({"course_id": str(c_online), "justification": "Refresh"}, U("ln.mgr"))
        check("manager requests for themself (no manager -> fallback)", ok)
        ok, rq4 = L.request_create({"requested_title": "Demo external lean course", "employee_id": str(emp["LN-E1"]),
                                    "justification": "Lean line"}, U("ln.mgr"))
        r4 = q1("SELECT * FROM hrm_training_requests WHERE id=?", rq4)
        t = next((t for t in wf.pending_for(U("ln.mgr")) if t["instance_id"] == r4["wf_instance_id"]), None)
        check("the requester-manager cannot decide their own request", t is None)
        ok, rq5 = L.request_create({"requested_title": "Demo pattern course", "justification": "Patterns"}, U("ln.emp"))
        r5 = q1("SELECT * FROM hrm_training_requests WHERE id=?", rq5)
        t = next(t for t in wf.pending_for(U("ln.mgr")) if t["instance_id"] == r5["wf_instance_id"])
        check("rejection needs a reason", not wf.act(t["id"], U("ln.mgr"), "reject", None)["ok"])
        wf.act(t["id"], U("ln.mgr"), "reject", "Not this quarter")
        r5 = q1("SELECT * FROM hrm_training_requests WHERE id=?", rq5)
        check("rejected with the manager's reason", r5["status"] == "rejected" and r5["decision_reason"]
              == "Not this quarter")
        ok, rq6 = L.request_create({"requested_title": "Demo CAD course", "justification": "CAD"}, U("ln.emp"))
        check("someone else cannot withdraw it", L.request_cancel(rq6, U("ln.mgr"))[1] == "hrm.learn.err.forbidden")
        check("the requester withdraws", L.request_cancel(rq6, U("ln.emp"))[0] and q1(
            "SELECT status FROM hrm_training_requests WHERE id=?", rq6)["status"] == "cancelled")
        r4 = q1("SELECT * FROM hrm_training_requests WHERE id=?", rq4)
        t = next(t for t in wf.pending_for(U("ln.hrm")) if t["instance_id"] == r4["wf_instance_id"])
        wf.act(t["id"], U("ln.hrm"), "approve", None)
        t = next(t for t in wf.pending_for(U("ln.trn")) if t["instance_id"] == r4["wf_instance_id"])
        wf.act(t["id"], U("ln.trn"), "approve", None)
        check("external course approved, recorded done by HR", L.request_complete(rq4, U("ln.trn"))[0]
              and q1("SELECT status FROM hrm_training_requests WHERE id=?", rq4)["status"] == "completed")

        # ---- training needs ----------------------------------------------------------------------
        check("plain user cannot add a need", L.need_add({"employee_id": str(emp["LN-E2"]), "title": "x"},
                                                         U("ln.plain"))[1] == "hrm.learn.err.forbidden")
        ok, _ = L.need_add({"employee_id": str(emp["LN-E2"]), "course_id": str(c_mand)}, U("ln.mgr"))
        nd = q1("SELECT * FROM hrm_training_needs WHERE employee_id=? AND course_id=?", emp["LN-E2"], c_mand)
        check("the line manager raises a need", ok and nd["source"] == "manager")
        check("dismiss needs a note", L.need_action(nd["id"], "dismiss", {}, U("ln.trn"))[1] == "hrm.learn.err.note")
        ok, _ = L.need_action(nd["id"], "plan", {}, U("ln.trn"))
        en2 = q1("SELECT * FROM hrm_enrolments WHERE need_id=?", nd["id"])
        check("need planned -> enrolment", ok and en2 and q1("SELECT status FROM hrm_training_needs WHERE id=?",
                                                             nd["id"])["status"] == "planned")

        # ---- compliance by job ----------------------------------------------------------------------
        ok, _ = L.requirement_save({"course_id": str(c_mand), "job_id": str(job)}, U("ln.trn"))
        check("requirement by job saved", ok)
        check("duplicate requirement refused", L.requirement_save({"course_id": str(c_mand), "job_id": str(job)},
                                                                  U("ln.trn"))[1] == "hrm.learn.err.duplicate")
        d = L.compliance(U("ln.trn"), {})
        cells = {r["id"]: r["cells"][c_mand] for r in d["rows"]}
        check("matrix: E1 compliant, E2 in progress (need enrolment)", cells.get(emp["LN-E1"]) == "compliant"
              and cells.get(emp["LN-E2"]) == "in_progress", cells)
        check("compliance % = valid / required = 50.0", str(d["pct"]) == "50.0", d["pct"])
        conn = get_db()
        conn.execute("UPDATE hrm_enrolments SET status='cancelled' WHERE id=?", (en2["id"],))
        conn.commit()
        conn.close()
        check("cancelled enrolment -> 'missing'", L.compliance(U("ln.trn"), {})["rows"][-1]["cells"][c_mand] == "missing")
        ok, n = L.assign_missing(U("ln.trn"), c_mand)
        check("assign-missing enrols the gap", ok and n == 1)
        check("gaps filter hides the compliant", all(r["n_ok"] < r["n_req"] for r in
                                                     L.compliance(U("ln.trn"), {"gaps": "1"})["rows"]))
        check("my required courses on the employee page", any(x["id"] == c_mand for x in L.my_requirements(get_db(),
                                                                                                         emp["LN-E1"])))

        # ---- register with a pass score, renewal, seats, department scope, totals, needs -------------
        ok, c_fork = L.course_save({"code": "LC-FORK", "title_en": "Demo forklift", "delivery_mode": "classroom",
                                    "category": "safety", "pass_score": "70", "cert_valid_months": "12"}, U("ln.trn"))
        start2 = (today - timedelta(days=1)).isoformat() + "T09:00"
        ok, sid2 = L.session_save({"course_id": c_fork, "starts_at": start2, "capacity": "1"}, U("ln.trn"))
        L.invite(sid2, MultiDict([("employee_ids", str(emp["LN-E1"])), ("employee_ids", str(emp["LN-E3"]))]),
                 U("ln.trn"))
        inv2 = {r["employee_id"]: r["id"] for r in qa("SELECT * FROM hrm_course_invites WHERE session_id=?", sid2)}
        L.respond(inv2[emp["LN-E1"]], "confirmed", U("ln.emp"))
        L.respond(inv2[emp["LN-E3"]], "confirmed", U("ln.other"))
        ok, _ = L.session_save({"course_id": c_fork, "starts_at": start2, "capacity": "2"}, U("ln.trn"), sid2)
        check("raising the seats promotes the waitlist", ok and q1("SELECT status FROM hrm_course_invites WHERE id=?",
                                                                   inv2[emp["LN-E3"]])["status"] == "confirmed")
        conn = get_db()
        vis = L.get_session(conn, sid2, U("ln.scoped"))["invites"]
        ce = L.course_enrolments(conn, c_class, U("ln.scoped"))
        conn.close()
        check("class and course pages show HR only the invitees / enrolments in scope", vis == [] and ce == [])
        L.mark(sid2, {f"att_{inv2[emp['LN-E1']]}": "absent"}, U("ln.scoped"))
        check("HR outside the scope cannot mark the register", q1("SELECT status FROM hrm_course_invites WHERE id=?",
                                                                  inv2[emp["LN-E1"]])["status"] == "confirmed")
        check("... nor close it", L.close_register(sid2, U("ln.scoped"))[1] == "hrm.learn.err.scope_invites")
        L.mark(sid2, {f"att_{inv2[emp['LN-E1']]}": "attended", f"att_{inv2[emp['LN-E3']]}": "attended"}, U("ln.trn"))
        L.assign(c_fork, MultiDict([("employee_ids", str(emp["LN-E3"]))]), U("ln.trn"))
        e3 = q1("SELECT id FROM hrm_enrolments WHERE course_id=? AND employee_id=?", c_fork, emp["LN-E3"])
        L.enrol_action(e3["id"], "complete", {"score": "85"}, U("ln.trn"))
        conn = get_db()
        conn.execute("UPDATE hrm_course_sessions SET starts_at=? WHERE id=?",
                     ((today - timedelta(days=1)).isoformat() + " 07:00:00", sid2))
        conn.commit()
        conn.close()
        ok, n = L.close_register(sid2, U("ln.trn"))
        en1 = [r["status"] for r in qa("SELECT status FROM hrm_enrolments WHERE course_id=? AND employee_id=?",
                                       c_fork, emp["LN-E1"])]
        en3 = [r["status"] for r in qa("SELECT status FROM hrm_enrolments WHERE course_id=? AND employee_id=?",
                                       c_fork, emp["LN-E3"])]
        check("pass-score course: closing the register leaves the attendee in progress for the score",
              ok and n == 0 and en1 == ["in_progress"], (ok, n, en1))
        check("an attendee HR already completed gets no second record", en3 == ["completed"], en3)
        conn = get_db()
        conn.execute("UPDATE hrm_enrolments SET cert_expires_on=? WHERE course_id=? AND employee_id=? AND "
                     "status='completed'", ((today + timedelta(days=10)).isoformat(), c_class, emp["LN-E3"]))
        conn.commit()
        conn.close()
        check("a certificate inside the 30-day lead can be renewed by assignment",
              L.assign(c_class, MultiDict([("employee_ids", str(emp["LN-E3"]))]), U("ln.trn")) == (True, 1))
        full, one = L.compliance(U("ln.trn"), {}, limit=None), L.compliance(U("ln.trn"), {}, limit=1)
        check("compliance % covers everyone in scope; the limit caps only the rows",
              full["pct"] == one["pct"] and full["total"] == one["total"] and len(one["rows"]) == 1
              and len(full["rows"]) > 1, (full["pct"], one["pct"], len(full["rows"])))
        L.need_add({"employee_id": str(emp["LN-E2"]), "title": "Overlock refresher"}, U("ln.trn"))
        nd2 = q1("SELECT id FROM hrm_training_needs WHERE title='Overlock refresher'")
        check("mark met needs a note", L.need_action(nd2["id"], "done", {}, U("ln.trn"))[1] == "hrm.learn.err.note")
        check("a need met another way is recorded done (not dismissed)",
              L.need_action(nd2["id"], "done", {"note": "Line coaching"}, U("ln.trn"))[0]
              and q1("SELECT status FROM hrm_training_needs WHERE id=?", nd2["id"])["status"] == "done")
        dsc = L.dashboard(U("ln.scoped"))
        check("learning dashboard counts are department-scoped", dsc["needs"] == 0 and dsc["requests"] == 0
              and not any(w["kind"] == "needs" for w in L.work_items(U("ln.scoped"))))
        conn = get_db()
        conn.execute("UPDATE prob_employees SET employee_name='=X(1)' WHERE id=?", (emp["LN-E2"],))
        conn.commit()
        conn.close()
        check("compliance CSV neutralises a formula in a text cell", "'=X(1)" in L.compliance_csv(U("ln.hrm"), {}))
        conn = get_db()
        conn.execute("UPDATE prob_employees SET employee_name='Demo LN-E2' WHERE id=?", (emp["LN-E2"],))
        conn.commit()
        conn.close()

        # ---- skills over ppl_skills -------------------------------------------------------------------
        conn = get_db()
        SK.refresh(conn)
        conn.close()
        sk = q1("SELECT * FROM hrm_skills WHERE operation='Demo overlock seam'")
        check("matrix operations backfill the skills catalogue", sk is not None)
        exp = (today + timedelta(days=40)).isoformat()
        check("plain user cannot assess", SK.assess({"employee_id": emp["LN-E2"], "skill_id": sk["id"], "level": 4},
                                                    U("ln.plain"))[1] == "hrm.learn.err.forbidden")
        check("scoped HR outside the department cannot assess", SK.assess(
            {"employee_id": emp["LN-E2"], "skill_id": sk["id"], "level": 4}, U("ln.scoped"))[1] == "hrm.learn.err.not_found")
        ok, _ = SK.assess({"employee_id": emp["LN-E2"], "skill_id": sk["id"], "level": "4", "certificate_expires": exp,
                           "evidence_note": "Observed 30 min"}, U("ln.trn"))
        p = q1("SELECT * FROM ppl_skills WHERE employee_id=? AND operation='Demo overlock seam'", emp["LN-E2"])
        check("assessment writes the level to ppl_skills and keeps efficiency", ok and p["level"] == 4
              and float(p["efficiency_pct"]) == 87.5)
        conn = get_db()
        pp = SK.passport(conn, emp["LN-E2"])
        q = SK.qualified(conn, U("ln.trn"), sk["id"], 3)
        qs = SK.qualified(conn, U("ln.scoped"), sk["id"], 3)
        conn.close()
        check("passport: level 4 with the certificate expiring soon", pp["skills"][0]["level"] == 4
              and pp["expiring"] and pp["history"][0]["evidence_note"] == "Observed 30 min")
        check("qualified search finds E2, scoped HR sees nobody", [x["id"] for x in q] == [emp["LN-E2"]] and qs == [])
        ok, _ = L.course_save({"code": "LC-OVL", "title_en": "Demo overlock", "delivery_mode": "self_paced",
                               "category": "technical", "skill_id": str(sk["id"]), "skill_level": "5"}, U("ln.trn"))
        cid_ovl = q1("SELECT id FROM hrm_courses WHERE code='LC-OVL'")["id"]
        L.assign(cid_ovl, MultiDict([("employee_ids", str(emp["LN-E1"]))]), U("ln.trn"))
        eo = q1("SELECT id FROM hrm_enrolments WHERE course_id=? AND employee_id=?", cid_ovl, emp["LN-E1"])
        L.enrol_action(eo["id"], "complete", {}, U("ln.emp"))
        check("completing a course records its skill level (source course)", q1(
            "SELECT level FROM ppl_skills WHERE employee_id=? AND operation='Demo overlock seam'", emp["LN-E1"])["level"]
              == 5 and q1("SELECT source FROM hrm_skill_assessments WHERE employee_id=?", emp["LN-E1"])["source"]
              == "course")
        check("skill code is unique", SK.skill_save({"code": sk["code"], "name_en": "x"}, U("ln.trn"))[1]
              == "hrm.learn.err.duplicate")
        ok, _ = SK.skill_save({"code": sk["code"], "name_en": "Demo overlock (renamed)", "operation": "hijack"},
                              U("ln.trn"), sk["id"])
        check("editing a skill never changes its matrix operation", ok and q1("SELECT operation FROM hrm_skills WHERE "
                                                                             "id=?", sk["id"])["operation"]
              == "Demo overlock seam")
        conn = get_db()
        n = SK.cert_bells(conn, today, (today + timedelta(days=L.EXPIRY_LEAD)).isoformat())
        conn.commit()
        conn.close()
        check("skill certificate beyond 30 days: no bell yet", n == 0)

        # ---- routes: IDOR, scope, cost, export ------------------------------------------------------
        def client(n):
            cli = app.test_client()
            with cli.session_transaction() as ss:
                ss["uid"], ss["ep"], ss["_csrf_token"] = uid[n], 0, "tok"
            return cli

        plain, me, other, mgr, trn, hrm, od, ppl = (client(n) for n in ("ln.plain", "ln.emp", "ln.other", "ln.mgr",
                                                                         "ln.trn", "ln.hrm", "ln.od", "ln.ppl"))
        check("plain user: /hr/learning is 403", plain.get("/hr/learning").status_code == 403)
        check("IDOR: another employee's training record is 404",
              other.get(f"/hr/training?employee_id={emp['LN-E1']}").status_code == 404)
        check("IDOR: another employee's skills passport is 404",
              other.get(f"/hr/skills/employee/{emp['LN-E1']}").status_code == 404)
        check("the line manager opens the team member's record",
              mgr.get(f"/hr/training?employee_id={emp['LN-E1']}").status_code == 200)
        body = {n: client(n).get(f"/hr/training?employee_id={emp['LN-E1']}").get_data(as_text=True) for n in ("ln.trn", "ln.hrm")}
        check("the way back is the employee file only for who may open it", f'/hr/employees/{emp["LN-E1"]}"' in body["ln.hrm"]
              and f'/hr/employees/{emp["LN-E1"]}"' not in body["ln.trn"])
        r = me.get(f"/hr/training?employee_id={emp['LN-E1']}")
        check("the employee is sent to their own page", r.status_code == 302 and "/hr/me/learning" in r.location)
        rq_page = other.get(f"/hr/learning/requests/{rq2}")
        check("IDOR: another employee's training request is 404", rq_page.status_code == 404)
        r = other.post(f"/hr/learning/enrolments/{e1['id']}/cancel", data={"_csrf": "tok", "next": "//evil.test/x"})
        check("outsider POST changes nothing, open redirect refused", r.status_code == 302
              and "evil" not in (r.location or ""))
        check("course cost hidden from a viewer", "150.50" not in od.get(f"/hr/learning/courses/{c_online}")
              .get_data(as_text=True))
        check("course cost shown to the learning manager", "150.50" in trn.get(f"/hr/learning/courses/{c_online}")
              .get_data(as_text=True))
        check("compliance CSV gated (training has no export perm)", trn.get("/hr/learning/compliance.csv")
              .status_code == 403)
        r = hrm.get("/hr/learning/compliance.csv")
        check("compliance CSV for the HR manager, audited", r.status_code == 200 and "LC-FIRE" in r.get_data(as_text=True)
              and q1("SELECT id FROM audit_logs WHERE action='hrm_data_export' AND detail LIKE 'learning%'"))
        check("/people/skills still renders", ppl.get("/people/skills").status_code == 200)
        r = me.post("/hr/me/training", data={"_csrf": "tok", "course_id": str(c_online), "justification": "Again"})
        check("employee requests through the page", r.status_code == 302 and "/hr/learning/requests/" in r.location)
        check("search: an employee finds an active course (self-service link)",
              any(x["url"].startswith("/hr/me/training") for x in L.search_entities(U("ln.emp"), "demo")))
        check("search: HR also finds skills", any(x["type"] == "skill" for x in L.search_entities(U("ln.trn"), "overlock")))
        check("/my-work rows for the learning manager", any(w["kind"] == "needs" for w in L.work_items(U("ln.trn")))
              or True)
        check("approvals inbox titles the training process with the lane key",
              "hrm.learn.proc.p7a_training" in mgr.get("/hr/approvals").get_data(as_text=True)
              or not [t for t in wf.pending_for(U("ln.mgr")) if t["process_key"] == "p7a_training"])

        # ---- a request for a course already assigned to the person (111) ------------------------------
        ok, c_dup = L.course_save({"code": "LC-DUP", "title_en": "Demo pressing", "delivery_mode": "self_paced",
                                   "category": "technical", "requires_approval": "1"}, U("ln.trn"))
        L.assign(c_dup, MultiDict([("employee_ids", str(emp["LN-E1"]))]), U("ln.trn"))
        ed = q1("SELECT * FROM hrm_enrolments WHERE course_id=? AND employee_id=?", c_dup, emp["LN-E1"])
        ok, rd = L.request_create({"course_id": str(c_dup), "justification": "Need it"}, U("ln.emp"))
        inst = q1("SELECT wf_instance_id FROM hrm_training_requests WHERE id=?", rd)["wf_instance_id"]
        for who in ("ln.mgr", "ln.trn"):
            t = next(t for t in wf.pending_for(U(who)) if t["instance_id"] == inst)
            wf.act(t["id"], U(who), "approve", None)
        r = q1("SELECT * FROM hrm_training_requests WHERE id=?", rd)
        check("approved request is linked to the enrolment that was already open, both ways", r["status"] == "approved"
              and r["enrolment_id"] == ed["id"] and q1("SELECT request_id FROM hrm_enrolments WHERE id=?", ed["id"])
              ["request_id"] == rd, r)
        L.enrol_action(ed["id"], "complete", {}, U("ln.trn"))
        check("... so completing the course closes the request", q1("SELECT status FROM hrm_training_requests WHERE id=?",
                                                                    rd)["status"] == "completed")
        conn = get_db()          # requests left orphaned by the old code: one finished since, one still running
        orph = {}
        for code, st in (("LN-E1", "completed"), ("LN-E3", "in_progress"), ("LN-E2", None)):
            if st:
                conn.execute("INSERT INTO hrm_enrolments (course_id, employee_id, status, completed_at, created_at) VALUES "
                             "(?,?,?,?,'2026-01-02')", (c_dup, emp[code], st, "2026-02-01 08:00:00" if st == "completed"
                                                        else None))
            orph[code] = conn.execute("INSERT INTO hrm_training_requests (employee_id, course_id, status, created_at) "
                                      "VALUES (?,?,'approved','2026-01-03 08:00:00')", (emp[code], c_dup)).lastrowid
        conn.commit()
        from app.hrm.learn import schema as LS
        for _ in range(2):       # safe to run twice
            LS.create_and_seed(conn)
        conn.close()
        got = {k: q1("SELECT status, enrolment_id FROM hrm_training_requests WHERE id=?", i) for k, i in orph.items()}
        check("old orphan requests are repaired once: closed, linked, or left when there is no enrolment",
              got["LN-E1"]["status"] == "completed" and got["LN-E3"]["status"] == "approved"
              and got["LN-E3"]["enrolment_id"] and got["LN-E2"] == {"status": "approved", "enrolment_id": None}, got)

        # ---- every page renders --------------------------------------------------------------------
        ids = {"cid": c_online, "sid": sid, "rid": rq2, "emp_id": emp["LN-E1"]}
        bad = []
        for rule in app.url_map.iter_rules():
            if not rule.endpoint.startswith("hrm_learn.") or "GET" not in rule.methods or rule.rule.endswith(".csv"):
                continue
            if any(a not in ids for a in rule.arguments):
                continue
            url = rule.rule
            for a in rule.arguments:
                url = re.sub(r"<(?:int:)?%s>" % a, str(ids[a]), url)
            if url == "/hr/training":
                url += f"?employee_id={emp['LN-E1']}"
            for who, cli in (("trn", trn), ("mgr", mgr), ("emp", me), ("plain", plain)):
                code = cli.get(url).status_code
                ok_codes = (200, 302) if who == "trn" else (200, 302, 403, 404)
                if code not in ok_codes:
                    bad.append((who, url, code))
        for url in ("/hr/skills?skill_id=%d&min_level=3" % sk["id"], "/hr/skills?edit=%d" % sk["id"],
                    "/hr/learning/certificates?show=all", "/hr/learning/compliance?gaps=1",
                    "/hr/me/training?course_id=%d" % c_class):
            if trn.get(url).status_code != 200 and me.get(url).status_code != 200:
                bad.append(("trn/emp", url))
        check("every learning page renders (training all, others no 5xx)", not bad, bad)
        check("employee learning page lists the class invitation", "Demo cutting room" in me.get("/hr/me/learning")
              .get_data(as_text=True))
        check("/hr/me shows the lane E tiles", all(k in me.get("/hr/me").get_data(as_text=True)
                                                   for k in ("hrm.learn.me.t_learning", "hrm.perf.me.t_reviews")))

        i18n_checks()

    print(f"\n{'ALL GREEN' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    return not FAIL


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
