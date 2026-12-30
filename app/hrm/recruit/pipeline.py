"""
Recruitment pipeline (P1.3) — applications on the engine's fixed interview order,
interview scheduling + panel evaluations, offers with approval, pre-employment
checklist gate, offer / apology emails, and the hand-over of an accepted offer to
a DRAFT employee file (P2.1, lane A) and onboarding (P1.4, app.hrm.onboard).
Ported from the HR package's recruit_applications / recruit_interviews / recruit_offers.
"""
import json
from decimal import ROUND_HALF_UP, Decimal

from app.db import get_db, utcnow

from app.hrm.core import pii
from app.timefmt import local

from . import common as c
from . import emails
from . import services as rs

# p13_selection, in the deck's fixed order (the engine enforces it)
STAGES = ("application_form", "initial_interview", "personality_test", "technical_interview",
          "final_interview", "job_offer", "offer_answer", "apology")
INTERVIEW_STAGES = ("initial_interview", "personality_test", "technical_interview", "final_interview")
OUTCOMES = ("hired", "not_selected", "withdrawn")
MODES = ("onsite", "online", "phone")
MIN_SCORE, MAX_SCORE = 1, 5
OFFER_LIVE = ("draft", "hr_review", "approved", "sent")
CHECK_STATUSES = ("pending", "passed", "failed", "waived")
CLEARED = ("passed", "waived")
DEFAULT_CHECKLIST = (("minimum_age", 1), ("identity", 1), ("education", 1), ("employment", 1), ("reference", 1),
                     ("medical", 1), ("work_permit", 0), ("social_insurance", 1), ("bank", 1), ("signed_offer", 1))
REF_STATUSES = ("pending", "in_progress", "completed", "unreachable")


def _stage_event(conn, app_id, kind, frm, to, detail, user):
    conn.execute("INSERT INTO hrm_app_stages (application_id, kind, from_stage, to_stage, detail, actor, at) "
                 "VALUES (?,?,?,?,?,?,?)", (app_id, kind, frm, to, c.text(detail, 1000),
                                            (user or {}).get("username") or "system", utcnow()))


# ===================================================================== applications
def _app_sql():
    return ("SELECT a.*, k.full_name, k.name_ar, k.ref AS cand_ref, k.email AS cand_email, k.lang AS cand_lang, "
            "k.status AS cand_status, v.title_en, v.title_ar, v.title_tr, v.ref AS vac_ref, v.requisition_id, "
            "r.requester_user_id FROM hrm_applications a JOIN hrm_candidates k ON k.id=a.candidate_id "
            "JOIN hrm_vacancies v ON v.id=a.vacancy_id LEFT JOIN hrm_requisitions r ON r.id=v.requisition_id ")


def match_score(conn, cand_id, job_id):
    """Transparent match: share of the active JD's skill weight the candidate meets
    at the required level (None when the JD lists no skills)."""
    jd = conn.execute("SELECT id FROM hrm_jobs_jd WHERE job_id=? AND status='active'", (job_id,)).fetchone() \
        if job_id else None
    if not jd:
        return None
    req = conn.execute("SELECT competency_id, min_level, weight FROM hrm_jd_skills WHERE jd_id=?", (jd["id"],)).fetchall()
    if not req:
        return None
    have = {r["competency_id"]: r["level"] for r in conn.execute(
        "SELECT competency_id, level FROM hrm_cand_skills WHERE candidate_id=?", (cand_id,))}
    tot = sum(r["weight"] or 1 for r in req)
    met = sum(r["weight"] or 1 for r in req if (have.get(r["competency_id"]) or 0) >= (r["min_level"] or 1))
    return int((Decimal(met) * 100 / Decimal(tot)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def create_application(cand_id, vac_id, user, source=None, internal=False):
    """Pipeline entry guard (HR package): the vacancy must be receiving, the candidate
    not blacklisted / hired, not under the minimum age, and not already in this
    vacancy's pipeline. Starts p13_selection (requester = the hiring manager).
    lane J: internal=True is the employee's own application from /hr/careers (the caller,
    extras_j.careers_apply, has checked the vacancy is internal and the candidate is theirs)."""
    if not (internal or c.can(user, c.RM)):
        return False, "forbidden"
    conn = get_db()
    try:
        v = rs.get_vacancy(conn, vac_id)
        k = rs.get_candidate(conn, cand_id)
        if not v or not k:
            return False, "not_found"
        if v["status"] not in rs.VAC_LIVE:
            return False, "vacancy_closed"
        former = rs.left_company(conn, cand_id) if k["status"] == "hired" else None
        if k["status"] == "blacklisted" or k["status"] == "hired" and not former:
            return False, "candidate_" + k["status"]
        k["former_employee_id"] = former or k["former_employee_id"]
        # lane J: a former employee flagged 'blacklisted' at exit is refused (not_eligible is shown on the file)
        from app.hrm.recruit.extras_j import rehire_flag
        if (rehire_flag(conn, k) or {}).get("rehire_status") == "blacklisted":
            return False, "candidate_blacklisted"
        el = rs.eligibility(conn, k)
        if el["meets_min_age"] is False:
            return False, "under_age"
        if conn.execute("SELECT id FROM hrm_applications WHERE candidate_id=? AND vacancy_id=? AND status='active'",
                        (cand_id, vac_id)).fetchone():
            return False, "duplicate"
        now = utcnow()
        aid = conn.execute("INSERT INTO hrm_applications (candidate_id, vacancy_id, source, stage, status, shortlisted, "
                           "match_score, owner_user_id, applied_at, created_at, updated_at) "
                           "VALUES (?,?,?,'application_form','active',0,?,?,?,?,?)",
                           (cand_id, vac_id, source or k["source"], match_score(conn, cand_id, v["job_id"]),
                            None if internal else user["id"], now, now, now)).lastrowid
        rs._ref(conn, "hrm_applications", "APP", aid)
        if k["status"] in ("archived", "hired"):       # hired = a former employee coming back (left_company above)
            conn.execute("UPDATE hrm_candidates SET status='active', former_employee_id=?, updated_at=? WHERE id=?",
                         (k["former_employee_id"], now, cand_id))
        _stage_event(conn, aid, "created", None, "application_form",
                     "age not verified" if el["age"] is None else None, user)
        conn.commit()
        hm = c.user_row(conn, v["requester_user_id"]) or user
    finally:
        conn.close()
    # lane J: an employee's own application names them, so the workflow keeps them off every step of it
    ctx = {"vacancy_id": vac_id}
    if k.get("internal_employee_id"):
        ctx["employee_id"] = k["internal_employee_id"]
    inst = c.wf.start("p13_selection", "application", aid, hm, ctx)
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_applications SET wf_instance_id=? WHERE id=?", (inst["id"], aid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_application_create", f"application {aid}")
    return True, aid


def sync_application(conn, a):
    if not a or not a.get("wf_instance_id"):
        return a
    i = conn.execute("SELECT status, outcome, current_step FROM hrm_wf_instances WHERE id=?",
                     (a["wf_instance_id"],)).fetchone()
    if not i:
        return a
    if i["status"] == "open":
        stage, status = i["current_step"], "active"
    elif i["status"] == "completed":
        stage = i["outcome"] if i["outcome"] in OUTCOMES else "not_selected"
        status = stage if stage in ("hired", "withdrawn") else "rejected"
    else:
        stage, status = "withdrawn", "withdrawn"
    if (stage, status) != (a["stage"], a["status"]):
        conn.execute("UPDATE hrm_applications SET stage=?, status=?, updated_at=? WHERE id=?",
                     (stage, status, utcnow(), a["id"]))
        _stage_event(conn, a["id"], "stage", a["stage"], stage, None, None)
        conn.commit()
        a["stage"], a["status"] = stage, status
    return a


def get_application(conn, aid):
    r = conn.execute(_app_sql() + "WHERE a.id=?", (aid,)).fetchone()
    return sync_application(conn, dict(r)) if r else None


def can_see_app(conn, user, a):
    """Recruitment sees all; the hiring manager sees their own requisition's
    applicants; an interviewer sees the applications they are on a panel for."""
    if not a:
        return False
    # lane J: an internal applicant never opens (or acts on) their own application
    me = c.employee_of(conn, user)
    if me and conn.execute("SELECT 1 FROM hrm_candidates WHERE id=? AND internal_employee_id=?",
                           (a["candidate_id"], me)).fetchone():
        return False
    if c.can(user, c.RV) or a["requester_user_id"] == user["id"]:
        return True
    return bool(conn.execute("SELECT 1 FROM hrm_panel p JOIN hrm_interviews i ON i.id=p.interview_id "
                             "WHERE i.application_id=? AND p.user_id=?", (a["id"], user["id"])).fetchone())


def list_applications(conn, user, vacancy_id=None, stage=None, status=None, mine=False):
    # never my own internal application (the can_see_app rule), whoever lists
    sql, p = _app_sql() + "WHERE COALESCE(k.internal_employee_id, -1)!=? ", [c.employee_of(conn, user) or -2]
    if not c.can(user, c.RV):
        sql, p = sql + "AND r.requester_user_id=? ", p + [user["id"]]
    if mine:
        sql, p = sql + "AND a.owner_user_id=? ", p + [user["id"]]
    if vacancy_id:
        sql, p = sql + "AND a.vacancy_id=? ", p + [vacancy_id]
    if status:
        sql, p = sql + "AND a.status=? ", p + [status]
    rows = [sync_application(conn, dict(r)) for r in conn.execute(sql + "ORDER BY a.id DESC LIMIT 1000", p)]
    return [r for r in rows if not stage or r["stage"] == stage]


def app_timeline(conn, aid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_app_stages WHERE application_id=? ORDER BY id", (aid,))]


def screening(conn, aid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_screening WHERE application_id=? ORDER BY id", (aid,))]


def screening_add(aid, form, user):
    q = c.text(form.get("question"), 300)
    if not q:
        return False, "question_required"
    ko = 1 if form.get("is_knockout") else 0
    passed = 1 if form.get("passed") else 0
    conn = get_db()
    try:
        conn.execute("INSERT INTO hrm_screening (application_id, question, answer, is_knockout, passed) "
                     "VALUES (?,?,?,?,?)", (aid, q, c.text(form.get("answer"), 1000), ko, passed))
        if ko and not passed:
            _stage_event(conn, aid, "knockout", None, None, q, user)
        conn.commit()
    finally:
        conn.close()
    return True, aid


def shortlist(aid, user, on):
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_applications SET shortlisted=?, updated_at=? WHERE id=? AND status='active'",
                     (1 if on else 0, utcnow(), aid))
        _stage_event(conn, aid, "shortlist", None, None, "on" if on else "off", user)
        conn.commit()
    finally:
        conn.close()
    return True, aid


def end_application(conn, a, user, reason):
    """Withdrawn: the workflow, the application and any offer still alive on it. Does not commit."""
    c.wf_cancel(conn, a["wf_instance_id"], user.get("username"), reason)
    conn.execute("UPDATE hrm_applications SET status='withdrawn', stage='withdrawn', updated_at=? WHERE id=?",
                 (utcnow(), a["id"]))
    _stage_event(conn, a["id"], "withdrawn", a["stage"], "withdrawn", reason, user)
    for o in conn.execute("SELECT id FROM hrm_offers WHERE application_id=? AND status IN (%s)"
                          % ",".join("?" * len(OFFER_LIVE)), (a["id"], *OFFER_LIVE)).fetchall():
        conn.execute("UPDATE hrm_offers SET status='withdrawn', updated_at=? WHERE id=?", (utcnow(), o["id"]))
        _oevent(conn, o["id"], "withdrawn", reason, user)


def withdraw(aid, user, reason):
    if not c.text(reason):
        return False, "reason_required"
    conn = get_db()
    try:
        a = get_application(conn, aid)
        if not a or a["status"] != "active":
            return False, "bad_state"
        end_application(conn, a, user, reason)
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_application_withdraw", f"application {aid}")
    return True, aid


def send_apology(conn, a, user):
    """P1.3 'any no': the apology email. The candidate stays in the database with
    every interview, evaluation and stage note of this application."""
    lang = a.get("cand_lang") or "ar"
    title = (a.get("title_ar") if lang == "ar" else None) or a["title_en"]
    res = emails.send("apology", lang, a.get("cand_email"), name=a["full_name"], position=title)
    _stage_event(conn, a["id"], "email", None, None, f"apology: {res}", user)
    return res


def _shortlist_cleared(conn, a):
    """P1.2 gates P1.3: interviews start only for a shortlisted applicant once the hiring
    manager has passed the vacancy's shortlist review (sourcing at 'schedule_interview' or done)."""
    if not a.get("shortlisted"):
        return False
    v = conn.execute("SELECT wf_instance_id FROM hrm_vacancies WHERE id=?", (a["vacancy_id"],)).fetchone()
    i = conn.execute("SELECT status, current_step FROM hrm_wf_instances WHERE id=?",
                     (v["wf_instance_id"],)).fetchone() if v and v["wf_instance_id"] else None
    return bool(i and (i["status"] == "completed" or i["current_step"] == "schedule_interview"))


def app_act(aid, task_id, user, decision, reason, form):
    """One P1.3 step on this application. Interview steps need a completed
    interview to pass; the offer steps move only through the offer itself; the
    apology step sends the apology email (optionally adding the candidate to a pool)."""
    conn = get_db()
    try:
        a = get_application(conn, aid)
        if not a or a["status"] != "active":
            return False, "bad_state"
        t = next((t for t in c.wf_open_tasks(a["wf_instance_id"])[0] if t["id"] == task_id), None)
        if not t:
            return False, "not_found"
        step = t["step_key"]
        if step in ("job_offer", "offer_answer"):
            return False, "use_offer"
        if step == "application_form" and decision == "approve" and not _shortlist_cleared(conn, a):
            return False, "shortlist_not_reviewed"
        if step in INTERVIEW_STAGES and decision == "approve" and not conn.execute(
                "SELECT 1 FROM hrm_interviews WHERE application_id=? AND stage_key=? AND status='completed'",
                (aid, step)).fetchone():
            return False, "interview_not_completed"
    finally:
        conn.close()
    res = c.wf_act(a["wf_instance_id"], task_id, user, decision, reason)
    if not res["ok"]:
        return False, res["error"]
    conn = get_db()
    try:
        _stage_event(conn, aid, "decision", step, None, f"{decision}: {reason or ''}", user)
        if step == "apology":
            send_apology(conn, a, user)
        conn.commit()
        sync_application(conn, a)
    finally:
        conn.close()
    pool = c.int_in(form.get("pool_id")) if step == "apology" else None
    if pool:
        rs.pool_add(pool, a["candidate_id"], user)
    c.audit(user, "hrm_rec_application_act", f"application {aid} {step} {decision}")
    return True, aid


def board(conn, user, vacancy_id=None):
    cols = {s: [] for s in STAGES[:-1]}
    for a in list_applications(conn, user, vacancy_id=vacancy_id, status="active"):
        cols.setdefault(a["stage"], []).append(a)
    return cols


# ======================================================================= interviews
def _iv_sql():
    return ("SELECT i.*, a.ref AS app_ref, a.candidate_id, a.vacancy_id, a.wf_instance_id, k.full_name, "
            "v.title_en, v.ref AS vac_ref FROM hrm_interviews i JOIN hrm_applications a ON a.id=i.application_id "
            "JOIN hrm_candidates k ON k.id=a.candidate_id JOIN hrm_vacancies v ON v.id=a.vacancy_id ")


def get_interview(conn, iid):
    r = conn.execute(_iv_sql() + "WHERE i.id=?", (iid,)).fetchone()
    if not r:
        return None
    iv = dict(r)
    iv["panel"] = [dict(p) for p in conn.execute(
        "SELECT p.*, u.full_name, u.username FROM hrm_panel p JOIN users u ON u.id=p.user_id WHERE p.interview_id=? "
        "ORDER BY p.id", (iid,))]
    iv["evaluations"] = [dict(e) for e in conn.execute(
        "SELECT e.*, u.full_name, u.username FROM hrm_evaluations e JOIN users u ON u.id=e.user_id "
        "WHERE e.interview_id=? ORDER BY e.id", (iid,))]
    return iv


def is_panelist(iv, user):
    return any(p["user_id"] == user["id"] for p in iv["panel"])


def list_interviews(conn, user, status=None, mine=False):
    sql, p = _iv_sql() + "WHERE 1=1 ", []
    if mine or not c.can(user, c.RV):
        sql, p = sql + "AND i.id IN (SELECT interview_id FROM hrm_panel WHERE user_id=?) ", [user["id"]]
    if status:
        sql, p = sql + "AND i.status=? ", p + [status]
    rows = [dict(r) for r in conn.execute(sql + "ORDER BY i.scheduled_at DESC LIMIT 500", p)]
    done = {(r["interview_id"]) for r in conn.execute("SELECT interview_id FROM hrm_evaluations WHERE user_id=?",
                                                      (user["id"],))}
    for r in rows:
        r["i_evaluated"] = r["id"] in done
    return rows


def team_interviews(conn, user):
    """HR product /my-interviews for a line manager (/hr/team/interviews): the interviews I sit on, and
    the technical interviews of the applicants on my requisitions (P1.3: the hiring manager runs it),
    each with my open P1.3 step on it, if any. Never my own internal application (can_see_app rule)."""
    me = c.employee_of(conn, user)
    rows = [dict(r) for r in conn.execute(
        _iv_sql() + "LEFT JOIN hrm_requisitions r ON r.id=v.requisition_id "
        "WHERE (i.id IN (SELECT interview_id FROM hrm_panel WHERE user_id=?) "
        "OR (i.stage_key='technical_interview' AND r.requester_user_id=?)) "
        "AND NOT (k.internal_employee_id IS NOT NULL AND k.internal_employee_id=?) "
        "ORDER BY i.scheduled_at DESC LIMIT 200", (user["id"], user["id"], me or -1))]
    mine = {(t["instance_id"], t["step_key"]): t for t in c.wf.pending_for(user) if t["process_key"] == "p13_selection"}
    panel = {r["interview_id"] for r in conn.execute("SELECT interview_id FROM hrm_panel WHERE user_id=?", (user["id"],))}
    done = {r["interview_id"] for r in conn.execute("SELECT interview_id FROM hrm_evaluations WHERE user_id=?",
                                                    (user["id"],))}
    for r in rows:
        r["panelist"], r["i_evaluated"] = r["id"] in panel, r["id"] in done
        r["task"] = mine.get((r["wf_instance_id"], r["stage_key"]))
        if r["task"]:
            r["task"]["can_reject"] = True       # every P1.3 interview step may say no (-> apology)
    return rows


def team_sourcing_tasks(user):
    """My open P1.2 steps (shortlist review, schedule interview) — decided on the vacancy page."""
    return [t for t in c.wf.pending_for(user) if t["process_key"] == "p12_sourcing" and t["subject_type"] == "vacancy"]


def _panel_ids(form):
    out = []
    for v in form.getlist("panel") if hasattr(form, "getlist") else form.get("panel", []):
        n = c.int_in(v)
        if n and n not in out:
            out.append(n)
    return out


def _tell_candidate(iid, kind, user, reason=None):
    """The candidate's e-mail about their interview; the result goes on the application's timeline."""
    conn = get_db()
    try:
        r = conn.execute("SELECT i.application_id, i.scheduled_at, i.mode, i.location, i.meeting_link, k.full_name, "
                         "k.email, k.lang, v.title_en, v.title_ar FROM hrm_interviews i JOIN hrm_applications a ON "
                         "a.id=i.application_id JOIN hrm_candidates k ON k.id=a.candidate_id JOIN hrm_vacancies v ON "
                         "v.id=a.vacancy_id WHERE i.id=?", (iid,)).fetchone()
        lang = r["lang"] or "ar"
        res = emails.send(kind, lang, r["email"], name=r["full_name"],
                          position=(r["title_ar"] if lang == "ar" else None) or r["title_en"],
                          when=local(r["scheduled_at"], 16, clt=False), mode=emails.MODE[r["mode"]][lang != "ar"],
                          place=r["meeting_link"] if r["mode"] == "online" else r["location"], reason=reason)
        _stage_event(conn, r["application_id"], "email", None, None, f"{kind}: {res}", user)
        conn.commit()
    finally:
        conn.close()
    return res


def schedule(aid, form, user):
    """Schedule one of the four interview steps. The technical interview's panel
    always includes the hiring manager (the deck: the HM runs it)."""
    if not c.can(user, c.RM):
        return False, "forbidden"
    stage = form.get("stage_key")
    if stage not in INTERVIEW_STAGES:
        return False, "bad_stage"
    at = c.local_to_utc(form.get("scheduled_at"))
    if not at:
        return False, "bad_datetime"
    conn = get_db()
    try:
        a = get_application(conn, aid)
        if not a or a["status"] != "active":
            return False, "bad_state"
        if not _shortlist_cleared(conn, a):
            return False, "shortlist_not_reviewed"
        panel = _panel_ids(form)
        if stage == "technical_interview" and a["requester_user_id"] and a["requester_user_id"] not in panel:
            panel.insert(0, a["requester_user_id"])
        if not panel:
            return False, "panel_required"
        now = utcnow()
        iid = conn.execute("INSERT INTO hrm_interviews (application_id, stage_key, mode, status, scheduled_at, location, "
                           "meeting_link, created_by, created_at, updated_at) VALUES (?,?,?,'scheduled',?,?,?,?,?,?)",
                           (aid, stage, form.get("mode") if form.get("mode") in MODES else "onsite", at,
                            c.text(form.get("location"), 160), c.text(form.get("meeting_link"), 300),
                            user.get("username"), now, now)).lastrowid
        rs._ref(conn, "hrm_interviews", "INT", iid)
        names = []
        for uid in panel:
            u = c.user_row(conn, uid)
            if not u or not u.get("is_active"):
                conn.rollback()
                return False, "bad_panelist"
            conn.execute("INSERT INTO hrm_panel (interview_id, user_id, role, weight, is_required) VALUES (?,?,?,1,1)",
                         (iid, uid, "hiring_manager" if uid == a["requester_user_id"] else None))
            names.append(u["username"])
        _stage_event(conn, aid, "interview", None, stage, f"INT-{iid:05d} {at}", user)
        c.bell(conn, names, "Interview scheduled", f"{a['full_name']} · {a['title_en']}",
               f"/hr/recruit/interviews/{iid}", ext_key=f"hrm:rec:iv:{iid}")
        conn.commit()
    finally:
        conn.close()
    _tell_candidate(iid, "interview", user)
    c.audit(user, "hrm_rec_interview_schedule", f"interview {iid} app {aid}")
    return True, iid


def reschedule(iid, form, user):
    at = c.local_to_utc(form.get("scheduled_at"))
    if not at:
        return False, "bad_datetime"
    conn = get_db()
    try:
        iv = get_interview(conn, iid)
        n = conn.execute("UPDATE hrm_interviews SET scheduled_at=?, location=COALESCE(?, location), updated_at=? "
                         "WHERE id=? AND status='scheduled'", (at, c.text(form.get("location"), 160), utcnow(), iid)).rowcount
        if n:
            _stage_event(conn, iv["application_id"], "interview", None, iv["stage_key"], f"{iv['scheduled_at']} -> {at}", user)
            c.bell(conn, [p["username"] for p in iv["panel"] if p["user_id"] != user["id"]], "Interview moved",
                   f"{iv['full_name']} · {iv['title_en']}", f"/hr/recruit/interviews/{iid}")
        conn.commit()
    finally:
        conn.close()
    if not n:
        return False, "bad_state"
    _tell_candidate(iid, "interview_changed", user)
    c.audit(user, "hrm_rec_interview_reschedule", f"interview {iid}: {iv['scheduled_at']} -> {at}")
    return True, iid


def panel_add(iid, form, user):
    uid, w = c.int_in(form.get("user_id")), c.int_in(form.get("weight"), 1, 10, 1)
    conn = get_db()
    try:
        iv = get_interview(conn, iid)
        u = c.user_row(conn, uid)
        if not iv or not u:
            return False, "not_found"
        if iv["status"] != "scheduled":
            return False, "bad_state"
        if any(p["user_id"] == uid for p in iv["panel"]):
            return False, "duplicate"
        conn.execute("INSERT INTO hrm_panel (interview_id, user_id, role, weight, is_required) VALUES (?,?,?,?,1)",
                     (iid, uid, c.text(form.get("role"), 40), w))
        c.bell(conn, [u["username"]], "Interview scheduled", f"{iv['full_name']} · {iv['title_en']}",
               f"/hr/recruit/interviews/{iid}", ext_key=f"hrm:rec:iv:{iid}")
        conn.commit()
    finally:
        conn.close()
    return True, iid


def panel_remove(iid, pid, user):
    conn = get_db()
    try:
        if conn.execute("SELECT 1 FROM hrm_evaluations e JOIN hrm_panel p ON p.user_id=e.user_id AND "
                        "p.interview_id=e.interview_id WHERE p.id=?", (pid,)).fetchone():
            return False, "has_evaluation"
        conn.execute("DELETE FROM hrm_panel WHERE id=? AND interview_id=?", (pid, iid))
        conn.commit()
    finally:
        conn.close()
    return True, iid


def overall(conn, iid):
    """Weighted panel score: each interviewer's mean, weighted by panel weight,
    rounded half-up to a whole 1..5 score."""
    w = {p["user_id"]: max(1, p["weight"] or 1) for p in conn.execute(
        "SELECT user_id, weight FROM hrm_panel WHERE interview_id=?", (iid,))}
    by = {}
    for e in conn.execute("SELECT user_id, score FROM hrm_evaluations WHERE interview_id=?", (iid,)):
        by.setdefault(e["user_id"], []).append(e["score"])
    if not by:
        return None
    num = sum(Decimal(sum(s)) / len(s) * w.get(u, 1) for u, s in by.items())
    den = sum(w.get(u, 1) for u in by)
    return int((num / den).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def evaluate(iid, form, user):
    score = c.int_in(form.get("score"), MIN_SCORE, MAX_SCORE)
    if score is None:
        return False, "bad_score"
    comment = c.text(form.get("comment"), 2000)
    if score in (MIN_SCORE, MAX_SCORE) and not comment:
        return False, "comment_required"
    conn = get_db()
    try:
        iv = get_interview(conn, iid)
        if not iv:
            return False, "not_found"
        if not is_panelist(iv, user):
            return False, "not_panelist"
        if iv["status"] != "scheduled":       # a completed interview's score is what the step was passed on
            return False, "bad_state"
        section = c.text(form.get("section"), 80) or "overall"
        vals = (score, c.text(form.get("evidence"), 2000), comment, utcnow())
        # one evaluation per panelist and section: a second one replaces the first
        if not (conn.execute("UPDATE hrm_evaluations SET score=?, evidence=?, comment=?, submitted_at=? WHERE "
                             "interview_id=? AND user_id=? AND section=?", vals + (iid, user["id"], section)).rowcount
                or 0):
            conn.execute("INSERT INTO hrm_evaluations (interview_id, user_id, section, score, evidence, comment, "
                         "submitted_at) VALUES (?,?,?,?,?,?,?)", (iid, user["id"], section) + vals)
        conn.execute("UPDATE hrm_interviews SET overall_score=?, updated_at=? WHERE id=?",
                     (overall(conn, iid), utcnow(), iid))
        conn.commit()
    finally:
        conn.close()
    return True, iid


def iv_set_state(iid, user, action, reason=None):
    conn = get_db()
    try:
        iv = get_interview(conn, iid)
        if not iv:
            return False, "not_found"
        if iv["status"] != "scheduled":
            return False, "bad_state"
        if action == "complete":
            if not (c.can(user, c.RM) or is_panelist(iv, user)):
                return False, "forbidden"
            if not iv["evaluations"]:
                return False, "no_evaluation"
            done = {e["user_id"] for e in iv["evaluations"]}
            if any(p["is_required"] and p["user_id"] not in done for p in iv["panel"]):
                return False, "panel_not_evaluated"
            new = "completed"
        elif action in ("cancel", "no_show"):
            if not c.can(user, c.RM):
                return False, "forbidden"
            new = "cancelled" if action == "cancel" else "no_show"
        else:
            return False, "bad_state"
        conn.execute("UPDATE hrm_interviews SET status=?, updated_at=? WHERE id=?", (new, utcnow(), iid))
        _stage_event(conn, iv["application_id"], "interview_" + new, iv["stage_key"], None, reason, user)
        if new == "cancelled":
            c.bell(conn, [p["username"] for p in iv["panel"] if p["user_id"] != user["id"]], "Interview cancelled",
                   f"{iv['full_name']} · {iv['title_en']}", f"/hr/recruit/interviews/{iid}")
        conn.commit()
    finally:
        conn.close()
    if new == "cancelled":
        _tell_candidate(iid, "interview_cancelled", user)
    c.audit(user, "hrm_rec_interview_" + action, f"interview {iid}")
    return True, iid


# =========================================================================== offers
def _offer_sql():
    return ("SELECT o.*, k.full_name, k.email AS cand_email, k.lang AS cand_lang, k.birth_date AS cand_birth, "
            "a.ref AS app_ref, a.wf_instance_id, v.ref AS vac_ref, v.title_en FROM hrm_offers o "
            "JOIN hrm_applications a ON a.id=o.application_id JOIN hrm_candidates k ON k.id=o.candidate_id "
            "LEFT JOIN hrm_vacancies v ON v.id=o.vacancy_id ")


def get_offer(conn, oid):
    r = conn.execute(_offer_sql() + "WHERE o.id=?", (oid,)).fetchone()
    if not r:
        return None
    o = dict(r)
    o["checks"] = [dict(x) for x in conn.execute("SELECT * FROM hrm_offer_checks WHERE offer_id=? ORDER BY id", (oid,))]
    o["refs"] = [dict(x) for x in conn.execute("SELECT * FROM hrm_ref_checks WHERE offer_id=? ORDER BY id", (oid,))]
    o["events"] = [dict(x) for x in conn.execute("SELECT * FROM hrm_offer_events WHERE offer_id=? ORDER BY id", (oid,))]
    return o


def list_offers(conn, status=None):
    sql, p = _offer_sql() + "WHERE 1=1 ", []
    if status:
        sql, p = sql + "AND o.status=? ", [status]
    return [dict(r) for r in conn.execute(sql + "ORDER BY o.id DESC LIMIT 500", p)]


def _oevent(conn, oid, kind, detail, user):
    conn.execute("INSERT INTO hrm_offer_events (offer_id, kind, detail, actor, at) VALUES (?,?,?,?,?)",
                 (oid, kind, c.text(detail, 1000), (user or {}).get("username"), utcnow()))


def _pay(form, user, o=None):
    """Pay fields only from someone allowed to see amounts; others keep what is there."""
    keys = ("basic_salary", "allowances", "band_min", "band_max")
    if not c.can(user, c.AMOUNTS):
        return {k: (o or {}).get(k) for k in keys}
    out = {k: c.money_in(form.get(k)) for k in keys}         # ValueError -> caller
    if out["band_min"] and out["band_max"] and c.k.money(out["band_min"]) > c.k.money(out["band_max"]):
        raise ValueError("band_range")
    return out


def _terms(form, vac=None, o=None):
    jd = form.get("joining_date") or (o or {}).get("joining_date")
    if not c.as_date(jd):
        raise ValueError("joining_required")
    vu = form.get("valid_until") or None
    if vu and not c.as_date(vu):
        raise ValueError("bad_date")
    return {"position": c.text(form.get("position"), 160) or (o or {}).get("position") or (vac or {}).get("title_en"),
            "grade_id": c.int_in(form.get("grade_id")),
            "employment_type": form.get("employment_type") if form.get("employment_type") in rs.EMPLOYMENT_TYPES
            else "full_time",
            # Egyptian labour law: probation at most 3 months (shared by the plan's day 90 and the probation case)
            "probation_months": c.int_in(form.get("probation_months"), 1, 3, 3), "joining_date": jd,
            "valid_until": vu, "conditions": c.text(form.get("conditions"), 2000)}


def _request_stopped(conn, v):
    """No offer goes out on a request that is on hold, cancelled or closed."""
    r = conn.execute("SELECT status FROM hrm_requisitions WHERE id=?", ((v or {}).get("requisition_id"),)).fetchone()
    return bool(r) and r["status"] in ("on_hold", "cancelled", "closed")


def create_offer(aid, form, user):
    if not c.can(user, c.RM):
        return False, "forbidden"
    conn = get_db()
    try:
        a = get_application(conn, aid)
        if not a or a["status"] != "active" or a["stage"] != "job_offer":
            return False, "not_at_offer"
        if conn.execute("SELECT id FROM hrm_offers WHERE application_id=? AND status IN (%s)"
                        % ",".join("?" * len(OFFER_LIVE)), (aid, *OFFER_LIVE)).fetchone():
            return False, "offer_exists"
        v = rs.get_vacancy(conn, a["vacancy_id"])
        if _request_stopped(conn, v):
            return False, "request_stopped"
        try:
            vals = {**_terms(form, v), **_pay(form, user)}
        except ValueError as e:
            return False, str(e)
        now = utcnow()
        vals.update({"status": "draft", "version": 1, "application_id": aid, "candidate_id": a["candidate_id"],
                     "vacancy_id": a["vacancy_id"], "dept_id": v["dept_id"], "currency": "EGP",
                     "created_by_user_id": user["id"], "created_at": now, "updated_at": now})
        oid = conn.execute(f"INSERT INTO hrm_offers ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                           tuple(vals.values())).lastrowid
        rs._ref(conn, "hrm_offers", "OFR", oid)
        for t, req in DEFAULT_CHECKLIST:
            conn.execute("INSERT INTO hrm_offer_checks (offer_id, check_type, required, status) VALUES (?,?,?,'pending')",
                         (oid, t, req))
        _apply_age_check(conn, oid, a["candidate_id"], vals["joining_date"])
        _oevent(conn, oid, "created", None, user)
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_offer_create", f"offer {oid}")
    return True, oid


def _apply_age_check(conn, oid, cand_id, joining):
    """minimum_age is computed on the joining date and fails by itself when under
    age; only the verdict and the age are stored, never the birth date."""
    k = rs.get_candidate(conn, cand_id)
    el = rs.eligibility(conn, k, c.as_date(joining) or c.today())
    if el["age"] is None:
        return
    st = "passed" if el["meets_min_age"] else "failed"
    conn.execute("UPDATE hrm_offer_checks SET status=?, result=?, completed_at=?, reviewer='system' "
                 "WHERE offer_id=? AND check_type='minimum_age'", (st, f"age {el['age']} / min {el['min_age']}",
                                                                   utcnow(), oid))


def update_offer(oid, form, user):
    if not c.can(user, c.RM):
        return False, "forbidden"
    conn = get_db()
    try:
        o = get_offer(conn, oid)
        if not o:
            return False, "not_found"
        if o["status"] != "draft":
            return False, "bad_state"
        try:
            vals = {**_terms(form, None, o), **_pay(form, user, o)}
        except ValueError as e:
            return False, str(e)
        sets = ", ".join(f"{k}=?" for k in vals)
        conn.execute(f"UPDATE hrm_offers SET {sets}, version=version+1, updated_at=? WHERE id=?",
                     tuple(vals.values()) + (utcnow(), oid))
        _apply_age_check(conn, oid, o["candidate_id"], vals["joining_date"])
        _oevent(conn, oid, "updated", None, user)
        conn.commit()
    finally:
        conn.close()
    return True, oid


def submit_offer(oid, user):
    if not c.can(user, c.RM):
        return False, "forbidden"
    conn = get_db()
    try:
        n = conn.execute("UPDATE hrm_offers SET status='hr_review', updated_at=? WHERE id=? AND status='draft'",
                         (utcnow(), oid)).rowcount
        if not n:
            return False, "bad_state"
        _oevent(conn, oid, "submitted", None, user)
        c.bell(conn, [u["username"] for u in c.users_with_perm(conn, c.RA) if u["id"] != user["id"] and c.can(u, c.AMOUNTS)],
               "Offer waiting for approval", f"OFR-{oid:05d}", f"/hr/recruit/offers/{oid}", ext_key=f"hrm:rec:ofr:{oid}:v")
        conn.commit()
    finally:
        conn.close()
    return True, oid


def _out_of_band(o):
    if not o.get("basic_salary"):
        return False
    s = c.k.money(o["basic_salary"])
    return bool((o.get("band_min") and s < c.k.money(o["band_min"])) or (o.get("band_max") and s > c.k.money(o["band_max"])))


def _bell_offer(conn, o, user, title):
    """The drafter and the recruiters hear what the approver did with their offer."""
    who = [(c.user_row(conn, o["created_by_user_id"]) or {}).get("username")]
    who += [u["username"] for u in c.users_with_role(conn, "hr_recruiter")]
    c.bell(conn, [u for u in who if u != user.get("username")], title, f"{o['ref']} · {o['full_name']}",
           f"/hr/recruit/offers/{o['id']}")


def approve_offer(oid, form, user):
    """HR approval: never the drafter (segregation of duties); the salary must be
    set; a salary outside the grade band needs a written exception."""
    if not c.can(user, c.RA) or not c.can(user, c.AMOUNTS):          # nobody approves a salary they cannot see
        return False, "forbidden"
    conn = get_db()
    try:
        o = get_offer(conn, oid)
        if not o:
            return False, "not_found"
        if o["status"] != "hr_review":
            return False, "bad_state"
        if o["created_by_user_id"] == user["id"]:
            return False, "self_approval"
        if any(form.get(k) for k in ("basic_salary", "allowances", "band_min", "band_max")):
            try:
                pay = _pay(form, user, o)
            except ValueError as e:
                return False, str(e)
            conn.execute("UPDATE hrm_offers SET basic_salary=?, allowances=?, band_min=?, band_max=? WHERE id=?",
                         (pay["basic_salary"], pay["allowances"], pay["band_min"], pay["band_max"], oid))
            o.update(pay)
        if not o.get("basic_salary"):
            return False, "salary_required"
        exc = c.text(form.get("exception_reason"), 1000) or o.get("exception_reason")
        if _out_of_band(o) and not exc:
            return False, "band_exception_required"
        conn.execute("UPDATE hrm_offers SET status='approved', exception_reason=?, approved_by_user_id=?, approved_at=?, "
                     "updated_at=? WHERE id=?", (exc, user["id"], utcnow(), utcnow(), oid))
        _oevent(conn, oid, "approved", ("exception: " + exc) if exc else None, user)
        _bell_offer(conn, o, user, "Offer approved: send it to the candidate")
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_offer_approve", f"offer {oid}")
    return True, oid


def return_offer(oid, user, reason):
    if not c.can(user, c.RA) or not c.can(user, c.AMOUNTS):
        return False, "forbidden"
    if not c.text(reason):
        return False, "reason_required"
    conn = get_db()
    try:
        n = conn.execute("UPDATE hrm_offers SET status='draft', updated_at=? WHERE id=? AND status='hr_review'",
                         (utcnow(), oid)).rowcount
        if n:
            _oevent(conn, oid, "returned", reason, user)
            _bell_offer(conn, get_offer(conn, oid), user, "Offer returned for correction")
        conn.commit()
    finally:
        conn.close()
    return (True, oid) if n else (False, "bad_state")


def _outstanding(o):
    return [f"{x['check_type']} ({x['status']})" for x in o["checks"] if x["required"] and x["status"] not in CLEARED]


def _gate(conn, o, user, form, action):
    """The checklist is a gate: send / accept are refused while a required check is
    pending or failed, unless an offer approver gives a written override (logged)."""
    out = _outstanding(o)
    if not out:
        return None
    still = {x["check_type"] for x in o["checks"] if x["required"] and x["status"] not in CLEARED}
    if o.get("override_by_user_id") and still <= set(json.loads(o.get("override_scope") or "[]")):
        _oevent(conn, o["id"], "override", "%s over [%s] — approver's override: %s"
                % (action, ", ".join(out), o["override_reason"]), user)
        return None
    reason = c.text(form.get("override_reason"), 500)
    if not reason:
        return "checks_outstanding"
    if not c.can(user, c.RA):
        return "override_forbidden"
    _oevent(conn, o["id"], "override", f"{action} over [{', '.join(out)}] — {reason}", user)
    c.audit(user, "hrm_rec_offer_checks_override", f"offer {o['id']} {action}: {', '.join(out)}")
    return None


def send_offer(oid, form, user):
    """P1.3 'send a job offer email' (recruiter): closes the engine's job_offer step."""
    if not c.can(user, c.RM):
        return False, "forbidden"
    conn = get_db()
    try:
        o = get_offer(conn, oid)
        if not o:
            return False, "not_found"
        if o["status"] != "approved":
            return False, "bad_state"
        err = _gate(conn, o, user, form, "sent")
        if err:
            conn.rollback()
            return False, err
        t = c.wf_task_for(o["wf_instance_id"], "job_offer")
        if not t:
            conn.rollback()
            return False, "not_at_offer"
        conn.commit()          # the override note, before the engine's own connection
    finally:
        conn.close()
    res = c.wf_act(o["wf_instance_id"], t["id"], user, "approve", "offer sent")
    if not res["ok"]:
        return False, res["error"]
    lang = o.get("cand_lang") or "ar"
    pay = ""
    if o.get("basic_salary"):
        pay = (f"الراتب الأساسي: {o['basic_salary']} {o['currency']}\n" if lang == "ar"
               else f"Basic salary: {o['basic_salary']} {o['currency']}\n")
    if o.get("allowances"):
        pay += (f"البدلات الشهرية: {o['allowances']} {o['currency']}\n" if lang == "ar"
                else f"Monthly allowances: {o['allowances']} {o['currency']}\n")
    mail = emails.send("offer", lang, o.get("cand_email"), name=o["full_name"], position=o["position"],
                       joining_date=o["joining_date"], probation_months=o["probation_months"],
                       valid_until=o["valid_until"], pay_line=pay)
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_offers SET status='sent', sent_by_user_id=?, sent_at=?, updated_at=? WHERE id=?",
                     (user["id"], utcnow(), utcnow(), oid))
        _oevent(conn, oid, "sent", f"email: {mail}", user)
        _stage_event(conn, o["application_id"], "email", None, None, f"offer: {mail}", user)
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_offer_send", f"offer {oid} email={mail}")
    return True, oid


def _tell_filled(conn, vid, oid):
    """The last seat was just taken: the recruiters hear how many people on this vacancy still wait for an answer."""
    v = rs.get_vacancy(conn, vid)
    n = conn.execute("SELECT COUNT(*) AS n FROM hrm_applications WHERE vacancy_id=? AND status='active'", (vid,)).fetchone()["n"]
    if v["status"] != "closed" or not n:
        return
    sent = conn.execute("SELECT COUNT(*) AS n FROM hrm_offers o JOIN hrm_applications a ON a.id=o.application_id "
                        "WHERE a.vacancy_id=? AND a.status='active' AND o.status='sent'", (vid,)).fetchone()["n"]
    c.bell(conn, [u["username"] for u in c.users_with_role(conn, "hr_recruiter")], "Vacancy filled, candidates still waiting",
           f"{v['ref']} · {n} still in selection, {sent} with an offer sent", f"/hr/recruit/vacancies/{vid}", f"hrm:vacfull:{oid}")


def respond_offer(oid, outcome, form, user):
    """The candidate's answer. Accepted: never recorded by the sender; not after the
    offer's valid-until date; checklist gate; one approved seat spent (refused past the
    establishment without an approver's written reason) together with the DRAFT employee
    file in ONE transaction; only then does the engine end 'hired' (undone if it cannot).
    Rejected: the engine goes to the apology step."""
    if not c.can(user, c.RM):
        return False, "forbidden"
    if outcome not in ("accepted", "rejected"):
        return False, "bad_state"
    over_reason, approver = form.get("over_reason"), None
    conn = get_db()
    try:
        o = get_offer(conn, oid)
        if not o:
            return False, "not_found"
        if o["status"] != "sent":
            return False, "bad_state"
        t = c.wf_task_for(o["wf_instance_id"], "offer_answer")
        if not t:
            return False, "not_at_offer"
        reason = c.text(form.get("reason"), 500)
        if outcome == "accepted":
            if o["sent_by_user_id"] == user["id"]:
                return False, "same_as_sender"
            vu = c.as_date(o.get("valid_until"))
            if vu and vu < c.today():
                return False, "offer_expired"          # withdraw it as 'expired' and send a new one
            err = _gate(conn, o, user, form, "accepted")
            if err:
                conn.rollback()
                return False, err
            if "establishment" in json.loads(o.get("override_scope") or "[]"):
                over_reason, approver = o["override_reason"], c.user_row(conn, o["override_by_user_id"])
            ok, err = rs.consume_headcount(conn, o["vacancy_id"], user, over_reason, dry_run=True, approver=approver)
            if not ok:
                conn.rollback()
                return False, err
        elif not reason:
            return False, "reason_required"
        conn.commit()
    finally:
        conn.close()
    if outcome == "rejected":
        res = c.wf_act(o["wf_instance_id"], t["id"], user, "reject", reason)
        if not res["ok"]:
            return False, res["error"]
        conn = get_db()
        try:
            now = utcnow()
            conn.execute("UPDATE hrm_offers SET status='rejected', response='rejected', responded_by_user_id=?, "
                         "responded_at=?, updated_at=? WHERE id=?", (user["id"], now, now, oid))
            _oevent(conn, oid, "rejected", reason, user)
            conn.commit()
            sync_application(conn, get_application(conn, o["application_id"]))
        finally:
            conn.close()
        c.audit(user, "hrm_rec_offer_rejected", f"offer {oid}")
        return True, oid
    # accepted: seat + draft employee + answer, all or nothing, BEFORE the engine moves
    conn = get_db()
    try:
        now = utcnow()
        v0 = rs.get_vacancy(conn, o["vacancy_id"])
        r0 = conn.execute("SELECT status FROM hrm_requisitions WHERE id=?", (v0["requisition_id"],)).fetchone() \
            if v0 and v0["requisition_id"] else None
        if not (conn.execute("UPDATE hrm_offers SET status='accepted', response='accepted', responded_by_user_id=?, "
                             "responded_at=?, updated_at=? WHERE id=? AND status='sent'",
                             (user["id"], now, now, oid)).rowcount or 0):
            conn.rollback()
            return False, "bad_state"                  # answered by someone else meanwhile
        ok, err = rs.consume_headcount(conn, o["vacancy_id"], user, over_reason, approver=approver)
        if not ok:                                     # e.g. the last seat went to another offer meanwhile
            conn.rollback()
            return False, err
        emp_id = create_draft_employee(conn, o, user)
        conn.execute("UPDATE hrm_offers SET employee_id=? WHERE id=?", (emp_id, oid))
        _oevent(conn, oid, "accepted", reason, user)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    res = c.wf_act(o["wf_instance_id"], t["id"], user, "approve", reason or "offer accepted")
    if not res["ok"]:
        conn = get_db()
        try:       # undo the seat, the draft file and the answer: the offer can be answered again
            conn.execute("UPDATE hrm_vacancies SET filled=?, status=? WHERE id=?",
                         (v0["filled"], v0["status"], v0["id"]))
            if r0:
                conn.execute("UPDATE hrm_requisitions SET status=? WHERE id=?", (r0["status"], v0["requisition_id"]))
            conn.execute("DELETE FROM prob_employees WHERE id=? AND employment_status='draft'", (emp_id,))
            conn.execute("UPDATE hrm_offers SET status='sent', response=NULL, responded_by_user_id=NULL, "
                         "responded_at=NULL, employee_id=NULL WHERE id=?", (oid,))
            _oevent(conn, oid, "accept_undone", res["error"], user)
            conn.commit()
        finally:
            conn.close()
        return False, res["error"]
    conn = get_db()
    try:
        now = utcnow()
        conn.execute("UPDATE hrm_candidates SET status='hired', updated_at=? WHERE id=?", (now, o["candidate_id"]))
        conn.execute("UPDATE hrm_referrals SET status='hired', updated_at=? WHERE candidate_id=? AND status IN "
                     "('submitted','under_review')", (now, o["candidate_id"]))
        conn.commit()
        sync_application(conn, get_application(conn, o["application_id"]))
        if v0 and v0["status"] in rs.VAC_LIVE:
            _tell_filled(conn, v0["id"], oid)
            conn.commit()
    finally:
        conn.close()
    open_employee_file(emp_id, user)
    from app.hrm.onboard import services as onb
    onb.start_from_offer(oid, emp_id, user)
    c.audit(user, "hrm_rec_offer_accepted", f"offer {oid} employee={emp_id}")
    return True, oid


def approve_override(oid, form, user):
    """An offer approver (hrm_recruit_approve) overrides IN WRITING what is still open on
    this offer: required pre-employment checks and / or hiring past the approved
    establishment. The recruiter's send / accept then honour it (recruiters hold
    hrm_recruit_manage, approvers hrm_recruit_approve: no shipped role holds both)."""
    if not c.can(user, c.RA):
        return False, "forbidden"
    reason = c.text(form.get("override_reason"), 500)
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        o = get_offer(conn, oid)
        if not o or o["status"] not in ("approved", "sent"):
            return False, "bad_state"
        if o["created_by_user_id"] == user["id"]:
            return False, "self_approval"
        scope = sorted({x["check_type"] for x in o["checks"] if x["required"] and x["status"] not in CLEARED})
        ok, breaches = rs.consume_headcount(conn, o["vacancy_id"], user, reason, dry_run=True)
        if ok and breaches:
            scope.append("establishment")
        if not scope:
            return False, "nothing_to_override"
        now = utcnow()
        conn.execute("UPDATE hrm_offers SET override_reason=?, override_scope=?, override_by_user_id=?, override_at=?, "
                     "updated_at=? WHERE id=?", (reason, c.jdump(scope), user["id"], now, now, oid))
        _oevent(conn, oid, "override_approved", "[" + ", ".join(scope) + "] — " + reason, user)
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_offer_override", "offer %s: %s" % (oid, ", ".join(scope)))
    return True, oid


def withdraw_offer(oid, form, user, kind="withdrawn"):
    """Withdraw / expire. A sent offer can no longer be answered, so the engine's
    offer_answer step closes as a 'no' (-> apology); before sending, the
    application stays at the offer step and a new offer can be drafted."""
    if not c.can(user, c.RM) or kind not in ("withdrawn", "expired"):
        return False, "forbidden"
    reason = c.text(form.get("reason"), 500)
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        o = get_offer(conn, oid)
        if not o or o["status"] not in OFFER_LIVE:
            return False, "bad_state"
    finally:
        conn.close()
    if o["status"] == "sent":
        t = c.wf_task_for(o["wf_instance_id"], "offer_answer")
        if t:
            res = c.wf_act(o["wf_instance_id"], t["id"], user, "reject", f"{kind}: {reason}")
            if not res["ok"]:
                return False, res["error"]
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_offers SET status=?, updated_at=? WHERE id=?", (kind, utcnow(), oid))
        _oevent(conn, oid, kind, reason, user)
        conn.commit()
    finally:
        conn.close()
    return True, oid


def check_add(oid, form, user):
    t = c.text(form.get("check_type"), 40)
    if not t:
        return False, "bad_check"
    conn = get_db()
    try:
        o = get_offer(conn, oid)
        if not o or o["status"] not in OFFER_LIVE:
            return False, "bad_state"
        conn.execute("INSERT INTO hrm_offer_checks (offer_id, check_type, required, status) VALUES (?,?,?,'pending')",
                     (oid, t, 1 if form.get("required") else 0))
        conn.commit()
    finally:
        conn.close()
    return True, oid


def check_update(oid, chk_id, form, user):
    st = form.get("status")
    if st not in CHECK_STATUSES:
        return False, "bad_check"
    comment = c.text(form.get("comment"), 500)
    if st == "waived" and not comment:
        return False, "reason_required"
    conn = get_db()
    try:
        ch = conn.execute("SELECT * FROM hrm_offer_checks WHERE id=? AND offer_id=?", (chk_id, oid)).fetchone()
        if not ch:
            return False, "not_found"
        if ch["check_type"] == "minimum_age" and ch["reviewer"] == "system" and st != ch["status"] \
                and not c.can(user, c.RA):
            return False, "override_forbidden"      # a computed age verdict is changed by an approver only
        conn.execute("UPDATE hrm_offer_checks SET status=?, comment=?, result=COALESCE(?, result), reviewer=?, "
                     "completed_at=? WHERE id=?", (st, comment, c.text(form.get("result"), 300), user.get("username"),
                                                   utcnow() if st != "pending" else None, chk_id))
        _oevent(conn, oid, "check", f"{ch['check_type']} -> {st}", user)
        conn.commit()
    finally:
        conn.close()
    return True, oid


def ref_add(oid, form, user):
    name = c.text(form.get("ref_name"), 160)
    if not name:
        return False, "name_required"
    conn = get_db()
    try:
        conn.execute("INSERT INTO hrm_ref_checks (offer_id, ref_name, company, position, relationship, status, created_at) "
                     "VALUES (?,?,?,?,?,'pending',?)", (oid, name, c.text(form.get("company"), 160),
                                                        c.text(form.get("position"), 160),
                                                        c.text(form.get("relationship"), 80), utcnow()))
        conn.commit()
    finally:
        conn.close()
    return True, oid


def ref_update(oid, ref_id, form, user):
    st = form.get("status") if form.get("status") in REF_STATUSES else "in_progress"
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_ref_checks SET status=?, contacted_at=COALESCE(contacted_at, ?), employment_confirmed=?, "
                     "feedback=?, rehire_eligible=?, concerns=? WHERE id=? AND offer_id=?",
                     (st, utcnow(), 1 if form.get("employment_confirmed") else 0, c.text(form.get("feedback"), 2000),
                      1 if form.get("rehire_eligible") else 0, c.text(form.get("concerns"), 1000), ref_id, oid))
        conn.commit()
    finally:
        conn.close()
    return True, oid


# ======================================================= accepted offer -> P2.1 draft
def create_draft_employee(conn, o, user):
    """The accepted offer opens a DRAFT employee file for lane A's P2.1 (file_status
    'open', employment_status 'draft', not active until P2.1 activates it), carrying what
    recruitment already collected (the national ID stays encrypted) and the offer it came
    from, so nobody types it twice. Does not commit."""
    k = rs.get_candidate(conn, o["candidate_id"])
    v = rs.get_vacancy(conn, o["vacancy_id"]) or {}
    nid = pii.dec(k.get("national_id_enc")) or None
    nid_hash = pii.keyed_hash(nid)
    if nid and conn.execute("SELECT 1 FROM prob_employees WHERE national_id_hash=? AND COALESCE(is_deleted,0)=0 AND "
                            "COALESCE(employment_status,'')<>'exited'", (nid_hash,)).fetchone():
        nid = nid_hash = None              # another live file holds it: Personnel sorts that out, nothing is copied
    birth = k.get("birth_date") or pii.nid_birth(nid) or None          # an older candidate file may lack it
    hm = c.user_row(conn, v.get("requester_user_id"))
    hm_emp = c.employee_of(conn, hm) if hm else None
    dept = conn.execute("SELECT name_en FROM hrm_departments WHERE id=?", (o["dept_id"],)).fetchone() \
        if o.get("dept_id") else None
    jd = c.as_date(o["joining_date"])
    code = f"NEW-{o['id']:05d}"
    now = utcnow()
    emp_id = conn.execute(
        "INSERT INTO prob_employees (employee_code, employee_name, department, designation, direct_manager, "
        "employment_type, joining_date, probation_start_date, probation_end_date, active, is_deleted, dept_id, job_id, "
        "grade_id, manager_employee_id, hire_date, employment_status, contract_type, birth_date, nationality, "
        "file_status, created_at, updated_at, offer_id, name_ar, phone, email, address, national_id_enc, "
        "national_id_hash) VALUES (?,?,?,?,?,?,?,?,?,0,0,?,?,?,?,?,'draft',?,?,?,'open',?,?,?,?,?,?,?,?,?)",
        (code, k["full_name"], dept["name_en"] if dept else None, o["position"],
         (hm or {}).get("full_name") or (hm or {}).get("username"), o["employment_type"], jd.isoformat(),
         jd.isoformat(), (c.add_months(jd, o["probation_months"] or 3) - c.timedelta(days=1)).isoformat(),
         o.get("dept_id"), v.get("job_id"), o.get("grade_id"), hm_emp, jd.isoformat(), None,
         birth, k.get("nationality"), now, now, o["id"], k.get("name_ar"), k.get("mobile"),
         k.get("email"), k.get("city"), pii.enc(nid), nid_hash)).lastrowid
    # no 'hired' lifecycle event here: P2.1 activation (lane A) writes it once the file is activated
    return emp_id


_PAPER = {"id": "national_id", "certificate": "qualification"}     # candidate paper -> P2.1 checklist line


def _hand_over_papers(conn, emp_id, user):
    """The ID copy and the certificate the candidate already gave land on the P2.1 checklist as
    received; Personnel still verifies each one. A file the checklist cannot hold (a Word file, over
    its size limit) stays on the candidate."""
    from app.hrm.core import services as core
    for d in conn.execute("SELECT d.doc_type, d.file_name, d.content_type, d.content_b64, d.file_size FROM hrm_cand_docs d "
                          "JOIN hrm_offers o ON o.candidate_id=d.candidate_id JOIN prob_employees e ON e.offer_id=o.id "
                          "WHERE e.id=? AND d.content_b64 IS NOT NULL ORDER BY d.id DESC", (emp_id,)).fetchall():
        if d["doc_type"] in _PAPER and d["content_type"] in {m for _, m in core.DOC_MAGIC} \
                and (d["file_size"] or 0) <= core.DOC_MAX_BYTES:
            conn.execute("UPDATE hrm_employee_docs SET status='received', note=?, file_name=?, content_type=?, content_b64=?, "
                         "file_size=?, updated_by=?, updated_at=? WHERE employee_id=? AND doc_type=? AND status='missing'",
                         ("from recruitment, not verified", d["file_name"], d["content_type"], d["content_b64"],
                          d["file_size"], user.get("username"), utcnow(), emp_id, _PAPER[d["doc_type"]]))


def did_not_join(oid, user, reason):
    """No-show on day 1, or a candidate who changes their mind after accepting. While the employee file is
    still a draft, everything the acceptance opened is undone in one transaction: the file, its workflows,
    the onboarding, the offer, the application and the seat. An activated employee leaves through P2.5."""
    if not c.can(user, c.RM):
        return False, "forbidden"
    reason = c.text(reason, 500)
    if not reason:
        return False, "reason_required"
    conn = get_db()
    try:
        o, now, by = get_offer(conn, oid), utcnow(), user.get("username")
        e = conn.execute("SELECT id, employment_status, employee_name FROM prob_employees WHERE id=?",
                         ((o or {}).get("employee_id"),)).fetchone()
        if not o or not e:
            return False, "not_found"
        if e["employment_status"] != "draft":
            return False, "already_employed"
        if not (conn.execute("UPDATE hrm_offers SET status='withdrawn', updated_at=? WHERE id=? AND status='accepted'",
                             (now, oid)).rowcount or 0):
            return False, "bad_state"
        _oevent(conn, oid, "did_not_join", reason, user)
        for i in conn.execute("SELECT id FROM hrm_wf_instances WHERE subject_type='employee' AND subject_id=? AND "
                              "status='open'", (e["id"],)).fetchall():
            c.wf_cancel(conn, i["id"], by, reason)
        conn.execute("UPDATE hrm_onb_plans SET status='cancelled', updated_at=? WHERE employee_id=? AND status='active'",
                     (now, e["id"]))
        conn.execute("UPDATE hrm_onb_preboarding SET status='cancelled', note=?, updated_at=? WHERE offer_id=?",
                     (reason, now, oid))
        conn.execute("UPDATE hrm_it_handoffs SET status='cancelled', done_note=? WHERE employee_id=? AND status='open'",
                     (reason, e["id"]))
        conn.execute("UPDATE hrm_contracts SET status='ended', updated_at=? WHERE employee_id=? AND status='active'",
                     (now, e["id"]))
        conn.execute("UPDATE prob_cases SET status='cancelled', updated_at=? WHERE employee_id=? AND status NOT IN "
                     "('approved','rejected','closed','cancelled')", (now, e["id"]))
        # the ID leaves the dead file, so the same person can be hired again
        conn.execute("UPDATE prob_employees SET is_deleted=1, active=0, user_id=NULL, national_id_enc=NULL, "
                     "national_id_hash=NULL, updated_at=? WHERE id=?", (now, e["id"]))
        rs.release_headcount(conn, o["vacancy_id"], user, f"{o['ref']} did not join")
        # the finished selection now ends 'withdrawn', so the application's status keeps following it
        conn.execute("UPDATE hrm_wf_instances SET outcome='withdrawn', updated_at=? WHERE id=?", (now, o["wf_instance_id"]))
        conn.execute("INSERT INTO hrm_wf_log (instance_id, from_step, to_step, action, actor, reason, at) "
                     "VALUES (?,'end','end','did_not_join',?,?,?)", (o["wf_instance_id"], by, reason, now))
        conn.execute("UPDATE hrm_applications SET status='withdrawn', stage='withdrawn', updated_at=? WHERE id=?",
                     (now, o["application_id"]))
        _stage_event(conn, o["application_id"], "withdrawn", "hired", "withdrawn", reason, user)
        conn.execute("UPDATE hrm_candidates SET status='active', updated_at=? WHERE id=? AND status='hired'",
                     (now, o["candidate_id"]))
        conn.execute("UPDATE hrm_referrals SET status='not_hired', updated_at=? WHERE candidate_id=? AND status='hired' "
                     "AND payment_status<>'paid'", (now, o["candidate_id"]))
        hm = c.user_row(conn, (rs.get_vacancy(conn, o["vacancy_id"]) or {}).get("requester_user_id")) or {}
        c.bell(conn, [hm.get("username")] + [u["username"] for u in c.users_with_role(conn, "hr_personnel", "it_onboarding")],
               "New hire did not join", f"{e['employee_name']} · {o['joining_date']}", "/hr/onboarding/preboarding")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    c.audit(user, "hrm_rec_did_not_join", f"offer {oid} employee {e['id']}: accepted -> withdrawn, draft file removed")
    return True, oid


def open_employee_file(emp_id, user):
    """Hand the DRAFT employee to P2.1: the document checklist (lane A's ensure_docs when
    present) and one p21_employee_file instance, so Personnel can take it to activation."""
    conn = get_db()
    try:
        try:
            from app.hrm.core import services as core
            if hasattr(core, "ensure_docs"):
                core.ensure_docs(conn, emp_id)
                _hand_over_papers(conn, emp_id, user)
                conn.commit()
        except ImportError:
            pass
        have = conn.execute("SELECT id FROM hrm_wf_instances WHERE process_key='p21_employee_file' AND "
                            "subject_type='employee' AND subject_id=? AND status='open'", (emp_id,)).fetchone()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if not have:
        c.wf.start("p21_employee_file", "employee", emp_id, user, {"employee_id": emp_id})


# ======================================================================= analytics
def analytics(conn):
    """Recruitment + onboarding KPIs (HR package recruit_analytics): aggregates only,
    never a salary or an ID."""
    def one(sql, p=()):
        try:
            r = conn.execute(sql, p).fetchone()
            return (r[0] if r else 0) or 0
        except Exception:
            conn.rollback()
            return 0
    month = c.today().isoformat()[:7]
    sent = one("SELECT COUNT(*) FROM hrm_offers WHERE status IN ('accepted','rejected')")
    acc = one("SELECT COUNT(*) FROM hrm_offers WHERE status='accepted'")
    fills = []
    for r in conn.execute("SELECT r.created_at, o.responded_at FROM hrm_offers o JOIN hrm_vacancies v ON v.id=o.vacancy_id "
                          "JOIN hrm_requisitions r ON r.id=v.requisition_id WHERE o.status='accepted'").fetchall():
        a, b = c.local_date(r["created_at"]), c.local_date(r["responded_at"])     # Cairo days, not UTC
        if a and b:
            fills.append((b - a).days)
    hires = sum(1 for r in conn.execute("SELECT responded_at FROM hrm_offers WHERE status='accepted'").fetchall()
                if str(c.local_date(r["responded_at"]))[:7] == month)
    by_stage = {s: 0 for s in STAGES[:-1]}
    for r in conn.execute("SELECT a.*, a.id AS aid FROM hrm_applications a WHERE status='active'").fetchall():
        by_stage[r["stage"]] = by_stage.get(r["stage"], 0) + 1
    offers = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM hrm_offers GROUP BY status")}
    return {
        "open_requisitions": one("SELECT COUNT(*) FROM hrm_requisitions WHERE status IN ('approved','open','partially_filled')"),
        "pending_requisitions": one("SELECT COUNT(*) FROM hrm_requisitions WHERE status IN "
                                    "('submitted','needs_justification','in_approval')"),
        "open_vacancies": one("SELECT COUNT(*) FROM hrm_vacancies WHERE status IN ('open','published')"),
        "candidates": one("SELECT COUNT(*) FROM hrm_candidates"),
        "hires_this_month": hires,
        "time_to_fill_days": c.half_up(Decimal(sum(fills)) / len(fills)) if fills else None,
        "offer_acceptance_pct": c.pct(acc, sent),
        "by_stage": by_stage, "offers_by_status": offers,
        "upcoming_joiners": [dict(r) for r in conn.execute(
            "SELECT o.ref, o.joining_date, o.position, k.full_name FROM hrm_offers o JOIN hrm_candidates k "
            "ON k.id=o.candidate_id WHERE o.status='accepted' AND o.joining_date>=? ORDER BY o.joining_date LIMIT 10",
            (c.today().isoformat(),))],
        "active_onboarding": one("SELECT COUNT(*) FROM hrm_onb_plans WHERE status='active'"),
        "overdue_onboarding_tasks": one("SELECT COUNT(*) FROM hrm_onb_tasks t JOIN hrm_onb_plans p ON p.id=t.plan_id "
                                        "WHERE p.status='active' AND t.status='open' AND t.due_date<?",
                                        (c.today().isoformat(),)),
        "probation_outcomes": {r["outcome"]: r["n"] for r in conn.execute(
            "SELECT outcome, COUNT(*) AS n FROM hrm_onb_plans WHERE outcome IS NOT NULL GROUP BY outcome")},
        "sources": {r["source"] or "direct": r["n"] for r in conn.execute(
            "SELECT source, COUNT(*) AS n FROM hrm_applications GROUP BY source")},
    }
