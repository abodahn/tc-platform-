"""
HR lane E — learning: ONE course catalogue, classes with capacity / waitlist / register,
enrolments with certificates, training requests (p7a_training), training needs from
appraisals, mandatory courses by job (compliance), and the certificate-expiry bell.

Ported from the HR package's learning + training services (two catalogues there, one here):
  * an online course needs an http(s) link; a free self-paced course that needs no approval
    is approved on request (no workflow);
  * a mandatory course is never self-completed (HR records it); a pass score is enforced;
  * RSVP confirms while seats are left, else waitlists; a freed seat promotes the oldest
    waitlisted invitee (the package had no promotion); closing the register marks the
    unmarked absent and locks it; feedback only after attending;
  * the certificate expires cert_valid_months after completion (effective status 'expired').
Visibility: own records (hrm_self), the team (reporting line), HR with hrm_learn_view (department
scope). Course cost is shown to hrm_learn_manage only.
"""
import csv
import io
import json
from datetime import timedelta
from decimal import Decimal

from app.db import get_db, utcnow
from app.hrm import contracts as K
from app.hrm import workflow as wf
from app.hrm.core import services as S
from app.hrm.recruit import common as RC
from app.security import user_has_permission
from app.services.reports import _cell

LV, LM, LA = "hrm_learn_view", "hrm_learn_manage", "hrm_learn_approve"
PROCESS = "p7a_training"
CATEGORIES = ("safety", "compliance", "technical", "onboarding", "leadership", "quality", "other")
MODES = ("classroom", "online", "self_paced")
OPEN_ENR = ("assigned", "in_progress")
INV_ANSWERS = ("confirmed", "declined")
SEATED = ("confirmed", "attended")
REQ_STATUSES = ("requested", "approved", "rejected", "cancelled", "completed")
NEED_STATUSES = ("open", "planned", "done", "dismissed")
EXPIRY_LEAD = 30          # bell days before a certificate lapses
ADMIN_EXPIRY_DAYS = 60    # the learning-admin "expiring soon" list (HR package)


def can(user, perm):
    return bool(user) and user_has_permission(user, perm)


def _lang(user):
    return (user or {}).get("lang_pref") or "en"


def _int(v, lo=None, hi=None):
    return RC.int_in(v, lo, hi)


def _txt(v, n=2000):
    return (str(v or "").strip()[:n]) or None


def _iso(v):
    try:
        return S.iso(v)
    except S.Err:
        return False


def today():
    return S.today()


def my_emp(conn, user):
    return wf._employee_of_user(conn, user["id"]) if user else None


def is_manager_of(conn, user, emp_id):
    me = my_emp(conn, user)
    r = me and emp_id and conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return bool(r and r["manager_employee_id"] == me)


def hr_scope(conn, user, emp_id, perm=LV):
    if not can(user, perm):
        return False
    sql, params = S.dept_scope_sql(user, "e")
    return bool(conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + params).fetchone())


def access(conn, user, emp_id):
    """'self' / 'manager' / 'hr' / None for one employee's learning record."""
    me = my_emp(conn, user)
    if me and me == emp_id:
        return "self"
    if is_manager_of(conn, user, emp_id):
        return "manager"
    if hr_scope(conn, user, emp_id):
        return "hr"
    return None


def _emp(conn, emp_id):
    r = emp_id and conn.execute("SELECT id, employee_code, employee_name, dept_id, job_id, manager_employee_id, "
                                "user_id FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0",
                                (emp_id,)).fetchone()
    return dict(r) if r else None


def _ids(form, key):
    vals = form.getlist(key) if hasattr(form, "getlist") else (form.get(key) or [])
    return sorted({n for n in (_int(v) for v in vals) if n})


def _targets(conn, form):
    """Employee ids from a form: picked ids plus everyone active in a picked department."""
    ids = set(_ids(form, "employee_ids"))
    dept = _int(form.get("dept_id"))
    if dept:
        ids |= {r["id"] for r in conn.execute(f"SELECT e.id FROM prob_employees e WHERE e.dept_id=? AND {S.ACTIVE_SQL} "
                                              "AND COALESCE(e.is_deleted,0)=0", (dept,))}
    return sorted(i for i in ids if _emp(conn, i))


def _bell_emp(conn, emp_id, title, msg, link, key):
    uid = wf._user_of_employee(conn, emp_id)
    r = uid and conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
    if r:
        S.bell(conn, title, msg, link, ext_key=f"{key}:{r['username']}", target_user=r["username"])


def _bell_perm(conn, perm, title, msg, link, key, skip=None):
    for r in conn.execute("SELECT * FROM users WHERE is_active=1"):
        u = dict(r)
        try:
            if u["id"] != skip and user_has_permission(u, perm):
                S.bell(conn, title, msg, link, ext_key=f"{key}:{u['username']}", target_user=u["username"])
        except Exception:
            continue


def _ref(conn, table, prefix):
    n = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"] + 1
    return f"{prefix}-{today().year}-{n:04d}"


def title_of(c, lang="en"):
    return (c or {}).get(f"title_{lang}") or (c or {}).get("title_en")


# ---- courses ------------------------------------------------------------------------
def courses(conn, active_only=False, q="", category=None):
    where, args = ["1=1"], []
    if active_only:
        where.append("c.active=1")
    if category in CATEGORIES:
        where.append("c.category=?")
        args.append(category)
    q = (q or "").strip().lower()
    if q:
        where.append("(LOWER(c.code) LIKE ? OR LOWER(c.title_en) LIKE ? OR LOWER(COALESCE(c.title_ar,'')) LIKE ? "
                     "OR LOWER(COALESCE(c.title_tr,'')) LIKE ?)")
        args += [f"%{q}%"] * 4
    return [dict(r) for r in conn.execute(
        "SELECT c.*, s.name_en AS skill_name, (SELECT COUNT(*) FROM hrm_enrolments n WHERE n.course_id=c.id AND "
        "n.status='completed') AS n_done, (SELECT COUNT(*) FROM hrm_enrolments n WHERE n.course_id=c.id AND "
        "n.status IN ('assigned','in_progress')) AS n_open FROM hrm_courses c LEFT JOIN hrm_skills s ON s.id=c.skill_id "
        "WHERE " + " AND ".join(where) + " ORDER BY c.active DESC, c.code", args)]


def get_course(conn, cid):
    r = conn.execute("SELECT c.*, s.name_en AS skill_name FROM hrm_courses c LEFT JOIN hrm_skills s ON s.id=c.skill_id "
                     "WHERE c.id=?", (cid,)).fetchone()
    return dict(r) if r else None


def course_save(form, user, cid=None):
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    code = _txt(form.get("code"), 30)
    title = _txt(form.get("title_en"), 200)
    if not code or not title:
        return False, "hrm.learn.err.code_title"
    cat = form.get("category") if form.get("category") in CATEGORIES else "other"
    mode = form.get("delivery_mode") if form.get("delivery_mode") in MODES else "classroom"
    url = _txt(form.get("url"), 500)
    if url and not url.lower().startswith(("http://", "https://")):
        return False, "hrm.learn.err.url"
    if mode == "online" and not url:
        return False, "hrm.learn.err.url"
    pass_score = _int(form.get("pass_score"), 0, 100) if str(form.get("pass_score") or "").strip() else None
    months = _int(form.get("cert_valid_months"), 0, 240) if str(form.get("cert_valid_months") or "").strip() else None
    if (str(form.get("pass_score") or "").strip() and pass_score is None) or \
            (str(form.get("cert_valid_months") or "").strip() and months is None):
        return False, "hrm.learn.err.number"
    try:
        hours = K.days(form.get("duration_hours")) if str(form.get("duration_hours") or "").strip() else None
        cost = RC.money_in(form.get("cost"))
    except ValueError:
        return False, "hrm.learn.err.number"
    skill_id = _int(form.get("skill_id"))
    skill_level = _int(form.get("skill_level"), 1, 5) if skill_id else None
    conn = get_db()
    try:
        dup = conn.execute("SELECT id FROM hrm_courses WHERE LOWER(code)=LOWER(?)", (code,)).fetchone()
        if dup and dup["id"] != cid:
            return False, "hrm.learn.err.duplicate"
        if skill_id and not conn.execute("SELECT id FROM hrm_skills WHERE id=?", (skill_id,)).fetchone():
            skill_id = skill_level = None
        now = utcnow()
        vals = (code, title, _txt(form.get("title_ar"), 200), _txt(form.get("title_tr"), 200),
                _txt(form.get("description"), 4000), cat, mode, _txt(form.get("provider"), 200), url,
                hours and str(hours), _txt(form.get("language"), 20), pass_score, months,
                1 if form.get("mandatory") else 0, 1 if form.get("requires_approval") else 0, cost,
                _txt(form.get("currency"), 3) or "EGP", skill_id, skill_level, 0 if form.get("active") == "0" else 1)
        cols = ("code, title_en, title_ar, title_tr, description, category, delivery_mode, provider, url, "
                "duration_hours, language, pass_score, cert_valid_months, mandatory, requires_approval, cost, currency, "
                "skill_id, skill_level, active")
        if cid:
            if not get_course(conn, cid):
                return False, "hrm.learn.err.not_found"
            conn.execute(f"UPDATE hrm_courses SET {', '.join(c.strip() + '=?' for c in cols.split(','))}, "
                         "updated_at=? WHERE id=?", vals + (now, cid))
        else:
            cid = conn.execute(f"INSERT INTO hrm_courses ({cols}, created_by, created_at, updated_at) VALUES "
                               f"({','.join('?' * len(vals))},?,?,?)", vals + (user["username"], now, now)).lastrowid
        S.audit(conn, user, "hrm_learn_course_save", f"course {cid}: {code}")
        conn.commit()
        return True, cid
    finally:
        conn.close()


# ---- enrolments ----------------------------------------------------------------------
def effective_status(e, on=None):
    if e.get("status") == "completed" and e.get("cert_expires_on") and e["cert_expires_on"] < (on or today()).isoformat():
        return "expired"
    return e.get("status")


def _valid_cert(conn, course_id, emp_id, lead=0):
    """A completed enrolment whose certificate is still valid `lead` days from today."""
    t = (today() + timedelta(days=lead)).isoformat()
    return conn.execute("SELECT id FROM hrm_enrolments WHERE course_id=? AND employee_id=? AND status='completed' "
                        "AND (cert_expires_on IS NULL OR cert_expires_on>=?)", (course_id, emp_id, t)).fetchone()


def _enrol(conn, course, emp_id, by, source, due=None, **kw):
    """One open enrolment per employee and course; None when one is open or a valid certificate exists."""
    if conn.execute("SELECT id FROM hrm_enrolments WHERE course_id=? AND employee_id=? AND status IN "
                    "('assigned','in_progress')", (course["id"], emp_id)).fetchone():
        return None
    if _valid_cert(conn, course["id"], emp_id, EXPIRY_LEAD) and source != "request":
        return None        # valid beyond the expiry lead: a certificate about to lapse can be renewed
    now = utcnow()
    eid = conn.execute("INSERT INTO hrm_enrolments (course_id, employee_id, status, due_date, source, session_id, "
                       "request_id, need_id, assigned_by, created_at, updated_at) VALUES (?,?,'assigned',?,?,?,?,?,?,?,?)",
                       (course["id"], emp_id, due, source, kw.get("session_id"), kw.get("request_id"),
                        kw.get("need_id"), by, now, now)).lastrowid
    _bell_emp(conn, emp_id, "Training assigned", f"{course['code']} · {course['title_en']}", "/hr/me/learning",
              f"hrm:learn:enr:{eid}")
    return eid


def _link_request(conn, course_id, emp_id, rid):
    """The enrolment a request ends up on when _enrol made none (one was already open): both point at each
    other, so completing the course closes the request too. -> enrolment id or None."""
    e = conn.execute("SELECT id FROM hrm_enrolments WHERE course_id=? AND employee_id=? AND status IN "
                     "('assigned','in_progress') ORDER BY id LIMIT 1", (course_id, emp_id)).fetchone()
    if not e:
        return None
    conn.execute("UPDATE hrm_enrolments SET request_id=COALESCE(request_id, ?), updated_at=? WHERE id=?",
                 (rid, utcnow(), e["id"]))
    return e["id"]


def assign(cid, form, user):
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    due = _iso(form.get("due_date"))
    if due is False:
        return False, "hrm.learn.err.date"
    conn = get_db()
    try:
        c = get_course(conn, cid)
        if not c or not c["active"]:
            return False, "hrm.learn.err.not_found"
        targets = [e for e in _targets(conn, form) if hr_scope(conn, user, e)]
        if not targets:
            return False, "hrm.learn.err.no_targets"
        n = sum(1 for e in targets if _enrol(conn, c, e, user["username"], "assign", due))
        S.audit(conn, user, "hrm_learn_assign", f"course {cid}: {n} enrolments")
        conn.commit()
        return True, n
    finally:
        conn.close()


def _complete(conn, e, course, score, by):
    """Mark completed with the certificate date; record the course's skill; close linked need / request."""
    now, d = utcnow(), today()
    exp = RC.add_months(d, int(course["cert_valid_months"])).isoformat() if course.get("cert_valid_months") else None
    conn.execute("UPDATE hrm_enrolments SET status='completed', score=?, completed_at=?, cert_expires_on=?, "
                 "completed_by=?, started_at=COALESCE(started_at, ?), updated_at=? WHERE id=?",
                 (score, now, exp, by, now, now, e["id"]))
    # the course is done however it was reached: the need behind it and any open need for the same course close
    conn.execute("UPDATE hrm_training_needs SET status='done', enrolment_id=COALESCE(enrolment_id, ?), updated_at=? "
                 "WHERE id=? OR (employee_id=? AND course_id=? AND status IN ('open','planned'))",
                 (e["id"], now, e.get("need_id"), e["employee_id"], e["course_id"]))
    conn.execute("UPDATE hrm_training_requests SET status='completed', completed_at=?, updated_at=? WHERE "
                 "(id=? OR enrolment_id=?) AND status='approved'", (now, now, e.get("request_id"), e["id"]))
    if course.get("skill_id") and course.get("skill_level"):
        from app.hrm.learn import skills as SK
        SK.record(conn, e["employee_id"], course["skill_id"], course["skill_level"], by, d.isoformat(),
                  f"course {course['code']}", exp, source="course", only_up=True)


def enrol_action(eid, action, form, user):
    """start (employee) / complete (employee for a non-mandatory course, or HR) / cancel (HR)."""
    conn = get_db()
    try:
        e = conn.execute("SELECT * FROM hrm_enrolments WHERE id=?", (eid,)).fetchone()
        if not e:
            return False, "hrm.learn.err.not_found"
        e = dict(e)
        level = access(conn, user, e["employee_id"])
        if not level:
            return False, "hrm.learn.err.not_found"
        c = get_course(conn, e["course_id"])
        hr = level == "hr" and can(user, LM)
        now = utcnow()
        if action == "start":
            if level != "self" or e["status"] != "assigned":
                return False, "hrm.learn.err.forbidden"
            conn.execute("UPDATE hrm_enrolments SET status='in_progress', started_at=?, updated_at=? WHERE id=?",
                         (now, now, eid))
        elif action == "complete":
            if e["status"] not in OPEN_ENR:
                return False, "hrm.learn.err.closed"
            if not hr:
                if level != "self":
                    return False, "hrm.learn.err.forbidden"
                if c["mandatory"] or c["delivery_mode"] == "classroom":
                    S.audit(conn, user, "hrm_learn_self_complete_refused", f"enrolment {eid}")
                    conn.commit()
                    return False, "hrm.learn.err.self_complete"
            score = _int(form.get("score"), 0, 100) if str(form.get("score") or "").strip() else None
            if c.get("pass_score") is not None:
                if score is None:
                    return False, "hrm.learn.err.score"
                if score < c["pass_score"]:
                    conn.execute("UPDATE hrm_enrolments SET score=?, status='in_progress', updated_at=? WHERE id=?",
                                 (score, now, eid))
                    conn.commit()
                    return False, "hrm.learn.err.below_pass"
            _complete(conn, e, c, score, user["username"])
        elif action == "cancel":
            if not hr or e["status"] not in OPEN_ENR:
                return False, "hrm.learn.err.forbidden"
            conn.execute("UPDATE hrm_enrolments SET status='cancelled', updated_at=? WHERE id=?", (now, eid))
        else:
            return False, "hrm.learn.err.forbidden"
        S.audit(conn, user, "hrm_learn_enrol_" + action, f"enrolment {eid}")
        conn.commit()
        return True, eid
    finally:
        conn.close()


def enrolments_of(conn, emp_id, lang="en"):
    rows = [dict(r) for r in conn.execute(
        "SELECT n.*, c.code, c.title_en, c.title_ar, c.title_tr, c.mandatory, c.delivery_mode, c.url, c.pass_score, "
        "c.category FROM hrm_enrolments n JOIN hrm_courses c ON c.id=n.course_id WHERE n.employee_id=? "
        "AND n.status!='cancelled' ORDER BY CASE WHEN n.status IN ('assigned','in_progress') THEN 0 ELSE 1 END, "
        "n.id DESC", (emp_id,))]
    for r in rows:
        r["eff"] = effective_status(r)
        r["title"] = title_of(r, lang)
    return rows


def course_enrolments(conn, cid, user):
    sql, params = S.dept_scope_sql(user, "e")
    rows = [dict(r) for r in conn.execute(
        "SELECT n.*, e.employee_code, e.employee_name FROM hrm_enrolments n JOIN prob_employees e ON e.id=n.employee_id "
        f"WHERE n.course_id=? AND {sql} ORDER BY n.id DESC LIMIT 500", [cid] + params)]
    for r in rows:
        r["eff"] = effective_status(r)
    return rows


# ---- sessions --------------------------------------------------------------------------
def sessions(conn, upcoming_only=False, course_id=None):
    where, args = ["1=1"], []
    if upcoming_only:
        where.append("s.status='open' AND s.starts_at>=?")
        args.append(utcnow())
    if course_id:
        where.append("s.course_id=?")
        args.append(course_id)
    return [dict(r) for r in conn.execute(
        "SELECT s.*, c.code, c.title_en, c.title_ar, c.title_tr, (SELECT COUNT(*) FROM hrm_course_invites i WHERE "
        "i.session_id=s.id AND i.status IN ('confirmed','attended')) AS seated, (SELECT COUNT(*) FROM "
        "hrm_course_invites i WHERE i.session_id=s.id) AS invited FROM hrm_course_sessions s JOIN hrm_courses c "
        "ON c.id=s.course_id WHERE " + " AND ".join(where) + " ORDER BY s.starts_at DESC LIMIT 300", args)]


def get_session(conn, sid, user=None):
    """The class; with `user`, only the invitees in that user's department scope."""
    r = conn.execute("SELECT s.*, c.code, c.title_en, c.title_ar, c.title_tr, c.id AS course_id FROM hrm_course_sessions s "
                     "JOIN hrm_courses c ON c.id=s.course_id WHERE s.id=?", (sid,)).fetchone()
    if not r:
        return None
    s = dict(r)
    sql, params = S.dept_scope_sql(user, "e") if user else ("1=1", [])
    s["invites"] = [dict(i) for i in conn.execute(
        "SELECT i.*, e.employee_code, e.employee_name FROM hrm_course_invites i JOIN prob_employees e ON "
        f"e.id=i.employee_id WHERE i.session_id=? AND {sql} ORDER BY e.employee_code", [sid] + params)]
    st = [i["status"] for i in s["invites"]]
    fb = [i["feedback_rating"] for i in s["invites"] if i["feedback_rating"]]
    att, ab = st.count("attended"), st.count("absent")
    s["stats"] = {"invited": len(st), "confirmed": st.count("confirmed"), "waitlisted": st.count("waitlisted"),
                  "declined": st.count("declined"), "attended": att, "absent": ab,
                  "unmarked": sum(1 for x in st if x in ("invited", "confirmed", "waitlisted")),
                  "attendance_rate": (Decimal(att * 100) / Decimal(att + ab)).quantize(Decimal("0.1")) if att + ab else None,
                  "avg_feedback": (Decimal(sum(fb)) / Decimal(len(fb))).quantize(Decimal("0.1")) if fb else None}
    s["seated"] = conn.execute("SELECT COUNT(*) AS n FROM hrm_course_invites WHERE session_id=? AND status IN "
                               "('confirmed','attended')", (sid,)).fetchone()["n"]
    return s


def session_save(form, user, sid=None):
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    starts, ends = RC.local_to_utc(form.get("starts_at")), RC.local_to_utc(form.get("ends_at"))
    if not starts or (form.get("ends_at") and not ends) or (ends and ends <= starts):
        return False, "hrm.learn.err.date"
    cap = _int(form.get("capacity"), 1, 2000)
    if not cap:
        return False, "hrm.learn.err.capacity"
    conn = get_db()
    try:
        cid = _int(form.get("course_id"))
        c = cid and get_course(conn, cid)
        if not c or not c["active"]:
            return False, "hrm.learn.err.not_found"
        now = utcnow()
        vals = (cid, starts, ends, _txt(form.get("location"), 200), _txt(form.get("trainer"), 200), cap)
        if sid:
            s = conn.execute("SELECT status FROM hrm_course_sessions WHERE id=?", (sid,)).fetchone()
            if not s or s["status"] != "open":
                return False, "hrm.learn.err.closed"
            conn.execute("UPDATE hrm_course_sessions SET course_id=?, starts_at=?, ends_at=?, location=?, trainer=?, "
                         "capacity=?, updated_at=? WHERE id=?", vals + (now, sid))
            _promote(conn, sid, cap)          # more seats: the waitlist moves up
        else:
            sid = conn.execute("INSERT INTO hrm_course_sessions (course_id, starts_at, ends_at, location, trainer, capacity, "
                               "ref, status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,'open',?,?,?)",
                               vals + (_ref(conn, "hrm_course_sessions", "CLS"), user["username"], now, now)).lastrowid
        S.audit(conn, user, "hrm_learn_session_save", f"session {sid}")
        conn.commit()
        return True, sid
    finally:
        conn.close()


def invite(sid, form, user, conn=None):
    own = conn is None
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    conn = conn or get_db()
    try:
        s = get_session(conn, sid)
        if not s or s["status"] != "open":
            return False, "hrm.learn.err.closed"
        targets = [e for e in _targets(conn, form) if hr_scope(conn, user, e)]
        if not targets:
            return False, "hrm.learn.err.no_targets"
        n = 0
        for e in targets:
            if conn.execute("SELECT id FROM hrm_course_invites WHERE session_id=? AND employee_id=?", (sid, e)).fetchone():
                continue
            conn.execute("INSERT INTO hrm_course_invites (session_id, employee_id, status, invited_by, created_at) "
                         "VALUES (?,?,'invited',?,?)", (sid, e, user["username"], utcnow()))
            _bell_emp(conn, e, "Training invitation", f"{s['code']} · {s['title_en']}", "/hr/me/learning",
                      f"hrm:learn:inv:{sid}:{e}")
            n += 1
        if own:
            S.audit(conn, user, "hrm_learn_invite", f"session {sid}: {n}")
            conn.commit()
        return True, n
    finally:
        if own:
            conn.close()


def _promote(conn, sid, cap):
    seated = conn.execute("SELECT COUNT(*) AS n FROM hrm_course_invites WHERE session_id=? AND status IN "
                          "('confirmed','attended')", (sid,)).fetchone()["n"]
    while seated < cap:
        w = conn.execute("SELECT id, employee_id FROM hrm_course_invites WHERE session_id=? AND status='waitlisted' "
                         "ORDER BY responded_at, id LIMIT 1", (sid,)).fetchone()
        if not w:
            return
        conn.execute("UPDATE hrm_course_invites SET status='confirmed', responded_at=? WHERE id=?", (utcnow(), w["id"]))
        _bell_emp(conn, w["employee_id"], "Training seat confirmed", "A seat opened: you are confirmed",
                  "/hr/me/learning", f"hrm:learn:promo:{w['id']}")
        seated += 1


def respond(inv_id, answer, user):
    if answer not in INV_ANSWERS:
        return False, "hrm.learn.err.forbidden"
    conn = get_db()
    try:
        i = conn.execute("SELECT i.*, s.status AS s_status, s.capacity, s.starts_at FROM hrm_course_invites i JOIN "
                         "hrm_course_sessions s ON s.id=i.session_id WHERE i.id=?", (inv_id,)).fetchone()
        if not i or my_emp(conn, user) != i["employee_id"]:
            return False, "hrm.learn.err.not_found"
        if i["s_status"] != "open" or i["status"] in ("attended", "absent"):
            return False, "hrm.learn.err.closed"
        now = utcnow()
        if answer == "confirmed":
            if i["status"] in ("confirmed", "waitlisted"):
                return True, i["status"]
            seated = conn.execute("SELECT COUNT(*) AS n FROM hrm_course_invites WHERE session_id=? AND status IN "
                                  "('confirmed','attended')", (i["session_id"],)).fetchone()["n"]
            new = "confirmed" if seated < (i["capacity"] or 0) else "waitlisted"
        else:
            new = "declined"
        conn.execute("UPDATE hrm_course_invites SET status=?, responded_at=? WHERE id=?", (new, now, inv_id))
        if i["status"] == "confirmed" and new == "declined":
            _promote(conn, i["session_id"], i["capacity"] or 0)
        conn.commit()
        return True, new
    finally:
        conn.close()


def mark(sid, form, user):
    """HR marks attended / absent per invitee, and may add a walk-in as attended."""
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    conn = get_db()
    try:
        s = get_session(conn, sid, user)
        if not s:
            return False, "hrm.learn.err.not_found"
        if s["status"] != "open":
            S.audit(conn, user, "hrm_learn_register_rewrite_refused", f"session {sid}")
            conn.commit()
            return False, "hrm.learn.err.register_closed"
        now = utcnow()
        for inv in s["invites"]:
            v = form.get(f"att_{inv['id']}")
            if v in ("attended", "absent") and v != inv["status"]:
                conn.execute("UPDATE hrm_course_invites SET status=?, marked_by=?, marked_at=? WHERE id=?",
                             (v, user["username"], now, inv["id"]))
        walk = _int(form.get("walkin_employee_id"))
        if walk and _emp(conn, walk) and hr_scope(conn, user, walk):
            if not conn.execute("SELECT id FROM hrm_course_invites WHERE session_id=? AND employee_id=?",
                                (sid, walk)).fetchone():
                conn.execute("INSERT INTO hrm_course_invites (session_id, employee_id, status, marked_by, marked_at, "
                             "invited_by, created_at) VALUES (?,?,'attended',?,?,?,?)",
                             (sid, walk, user["username"], now, user["username"], now))
        conn.commit()
        return True, sid
    finally:
        conn.close()


def close_register(sid, user):
    """Unmarked -> absent, register locked; every attendee completes the course, except: one who
    already completed it since the class started (no second record), and, on a course with a pass
    score, every attendee stays in progress until HR records the score. Only a user whose scope
    covers every invitee may close (it marks and completes them all). Returns (True, completed)."""
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    conn = get_db()
    try:
        s = get_session(conn, sid)
        if not s:
            return False, "hrm.learn.err.not_found"
        if s["status"] != "open":
            return False, "hrm.learn.err.register_closed"
        if len(get_session(conn, sid, user)["invites"]) != len(s["invites"]):
            return False, "hrm.learn.err.scope_invites"
        now = utcnow()
        if s["starts_at"] > now:             # both naive UTC: nobody attended a class that has not begun
            return False, "hrm.learn.err.not_started"
        conn.execute("UPDATE hrm_course_invites SET status='absent', marked_by=?, marked_at=? WHERE session_id=? AND "
                     "status IN ('invited','confirmed','waitlisted')", (user["username"], now, sid))
        conn.execute("UPDATE hrm_course_sessions SET status='closed', register_closed_at=?, register_closed_by=?, "
                     "updated_at=? WHERE id=?", (now, user["username"], now, sid))
        c = get_course(conn, s["course_id"])
        n = 0
        for i in conn.execute("SELECT employee_id FROM hrm_course_invites WHERE session_id=? AND status='attended'",
                              (sid,)).fetchall():
            if conn.execute("SELECT id FROM hrm_enrolments WHERE course_id=? AND employee_id=? AND status='completed' "
                            "AND (session_id=? OR completed_at>=?)", (c["id"], i["employee_id"], sid,
                                                                       s["starts_at"])).fetchone():
                continue
            e = conn.execute("SELECT * FROM hrm_enrolments WHERE course_id=? AND employee_id=? AND status IN "
                             "('assigned','in_progress') ORDER BY id LIMIT 1", (c["id"], i["employee_id"])).fetchone()
            if not e:
                eid = conn.execute("INSERT INTO hrm_enrolments (course_id, employee_id, status, source, session_id, "
                                   "assigned_by, created_at, updated_at) VALUES (?,?,'assigned','session',?,?,?,?)",
                                   (c["id"], i["employee_id"], sid, user["username"], now, now)).lastrowid
                e = conn.execute("SELECT * FROM hrm_enrolments WHERE id=?", (eid,)).fetchone()
            if c.get("pass_score") is not None:      # the score decides: HR completes it on the course page
                conn.execute("UPDATE hrm_enrolments SET status='in_progress', session_id=COALESCE(session_id, ?), "
                             "started_at=COALESCE(started_at, ?), updated_at=? WHERE id=?", (sid, now, now, e["id"]))
                continue
            _complete(conn, dict(e), c, None, user["username"])
            n += 1
        S.audit(conn, user, "hrm_learn_register_close", f"session {sid}: {n} completed")
        conn.commit()
        return True, n
    finally:
        conn.close()


def session_cancel(sid, user):
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    conn = get_db()
    try:
        s = get_session(conn, sid)
        if not s or s["status"] != "open":
            return False, "hrm.learn.err.closed"
        conn.execute("UPDATE hrm_course_sessions SET status='cancelled', updated_at=? WHERE id=?", (utcnow(), sid))
        for i in s["invites"]:
            if i["status"] in ("invited", "confirmed", "waitlisted"):
                _bell_emp(conn, i["employee_id"], "Training class cancelled", f"{s['code']} · {s['title_en']}",
                          "/hr/me/learning", f"hrm:learn:cancel:{sid}:{i['employee_id']}")
        S.audit(conn, user, "hrm_learn_session_cancel", f"session {sid}")
        conn.commit()
        return True, sid
    finally:
        conn.close()


def feedback(inv_id, form, user):
    rating = _int(form.get("rating"), 1, 5)
    if not rating:
        return False, "hrm.learn.err.rating"
    conn = get_db()
    try:
        i = conn.execute("SELECT * FROM hrm_course_invites WHERE id=?", (inv_id,)).fetchone()
        if not i or my_emp(conn, user) != i["employee_id"]:
            return False, "hrm.learn.err.not_found"
        if i["status"] != "attended":
            return False, "hrm.learn.err.feedback_after"
        conn.execute("UPDATE hrm_course_invites SET feedback_rating=?, feedback_comment=? WHERE id=?",
                     (rating, _txt(form.get("comment"), 1000), inv_id))
        conn.commit()
        return True, inv_id
    finally:
        conn.close()


def invites_of(conn, emp_id):
    return [dict(r) for r in conn.execute(
        "SELECT i.*, s.ref, s.starts_at, s.ends_at, s.location, s.status AS s_status, c.code, c.title_en, c.title_ar, "
        "c.title_tr FROM hrm_course_invites i JOIN hrm_course_sessions s ON s.id=i.session_id JOIN hrm_courses c ON "
        "c.id=s.course_id WHERE i.employee_id=? AND s.status!='cancelled' ORDER BY s.starts_at DESC LIMIT 100",
        (emp_id,))]


# ---- training requests -----------------------------------------------------------------
def request_create(form, user):
    """The employee (or their manager, or HR) asks for a catalogue course or an external one."""
    cid = _int(form.get("course_id"))
    title, url = _txt(form.get("requested_title"), 200), _txt(form.get("requested_url"), 500)
    just = _txt(form.get("justification"), 2000)
    if url and not url.lower().startswith(("http://", "https://")):
        return False, "hrm.learn.err.url"
    conn = get_db()
    try:
        me = my_emp(conn, user)
        emp = _int(form.get("employee_id")) or me
        if not emp or not _emp(conn, emp):
            return False, "hrm.learn.err.not_linked"
        if emp != me and not (is_manager_of(conn, user, emp) or hr_scope(conn, user, emp, LM)):
            return False, "hrm.learn.err.forbidden"
        c = cid and get_course(conn, cid)
        if cid and (not c or not c["active"]):
            return False, "hrm.learn.err.not_found"
        if not c and not title:
            return False, "hrm.learn.err.code_title"
        if not just and not (c and not c["requires_approval"]):
            return False, "hrm.learn.err.justification"
        if c and conn.execute("SELECT id FROM hrm_training_requests WHERE employee_id=? AND course_id=? AND status "
                              "IN ('requested','approved')", (emp, cid)).fetchone():
            return False, "hrm.learn.err.dup_request"
        sess = _int(form.get("session_id"))
        if sess and not (c and conn.execute("SELECT id FROM hrm_course_sessions WHERE id=? AND course_id=? AND "
                                            "status='open'", (sess, cid)).fetchone()):
            sess = None
        now = utcnow()
        auto = bool(c and not c["requires_approval"] and not (c["cost"] and Decimal(c["cost"]) > 0)
                    and c["delivery_mode"] != "classroom")
        rid = conn.execute("INSERT INTO hrm_training_requests (ref, employee_id, course_id, requested_title, requested_url, "
                           "justification, session_id, status, requested_by, created_at, updated_at) VALUES "
                           "(?,?,?,?,?,?,?,?,?,?,?)", (_ref(conn, "hrm_training_requests", "TRQ"), emp, cid or None,
                                                      title, url, just, sess, "approved" if auto else "requested",
                                                      user["id"], now, now)).lastrowid
        if auto:
            eid = _enrol(conn, c, emp, user["username"], "request", request_id=rid) or \
                _link_request(conn, cid, emp, rid)
            conn.execute("UPDATE hrm_training_requests SET enrolment_id=?, decided_at=?, decision_reason='auto' "
                         "WHERE id=?", (eid, now, rid))
        S.audit(conn, user, "hrm_learn_request", f"request {rid} for employee {emp}")
        conn.commit()
    finally:
        conn.close()
    if not auto:
        st = wf.start(PROCESS, "hrm_training_request", rid, user, {"employee_id": emp, "request_id": rid})
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_training_requests SET wf_instance_id=? WHERE id=?", (st["id"], rid))
            conn.commit()
        finally:
            conn.close()
    return True, rid


def _on_close(conn, inst, status, outcome):
    """p7a_training closes: approved -> enrolment (and the asked-for class), else the request ends."""
    ctx = json.loads(inst["context_json"] or "{}")
    rid = ctx.get("request_id")
    r = conn.execute("SELECT * FROM hrm_training_requests WHERE id=?", (rid,)).fetchone()
    if not r:
        return
    now = utcnow()
    if status == "completed":
        eid = None
        c = r["course_id"] and get_course(conn, r["course_id"])
        if c:
            eid = _enrol(conn, c, r["employee_id"], "workflow", "request", request_id=rid, session_id=r["session_id"]) \
                or _link_request(conn, c["id"], r["employee_id"], rid)
            if r["session_id"] and not conn.execute("SELECT id FROM hrm_course_invites WHERE session_id=? AND "
                                                    "employee_id=?", (r["session_id"], r["employee_id"])).fetchone():
                s = conn.execute("SELECT status FROM hrm_course_sessions WHERE id=?", (r["session_id"],)).fetchone()
                if s and s["status"] == "open":
                    conn.execute("INSERT INTO hrm_course_invites (session_id, employee_id, status, invited_by, "
                                 "created_at) VALUES (?,?,'invited','workflow',?)",
                                 (r["session_id"], r["employee_id"], now))
        conn.execute("UPDATE hrm_training_requests SET status='approved', enrolment_id=?, decided_at=?, updated_at=? "
                     "WHERE id=?", (eid, now, now, rid))
        _bell_emp(conn, r["employee_id"], "Training request approved", r["ref"] or "", "/hr/me/training",
                  f"hrm:learn:req_ok:{rid}")
    else:
        why = conn.execute("SELECT reason FROM hrm_wf_tasks WHERE instance_id=? AND status='rejected' ORDER BY id DESC "
                           "LIMIT 1", (inst["id"],)).fetchone()
        conn.execute("UPDATE hrm_training_requests SET status=?, decision_reason=?, decided_at=?, updated_at=? WHERE id=?",
                     ("rejected" if status == "rejected" else "cancelled", why and why["reason"], now, now, rid))


wf.ON_CLOSE[PROCESS] = _on_close


def exit_learning(conn, emp_id, lwd, user, reason):
    """A leaver's open learning (called by exit/people_close, the caller commits): requests, enrolments, needs, and
    the seats in classes held after the last working day (each goes to the next on the waitlist). A class up to
    that day keeps its register. -> what was closed."""
    from app.timefmt import local
    out, now, by = [], utcnow(), (user or {}).get("username") or "system"
    for r in conn.execute("SELECT id, status, wf_instance_id FROM hrm_training_requests WHERE employee_id=? AND "
                          "status IN ('requested','approved') ORDER BY id", (emp_id,)).fetchall():
        inst = r["status"] == "requested" and r["wf_instance_id"] and wf._load(conn, r["wf_instance_id"])
        if inst and inst["status"] == "open":
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'",
                         (inst["id"],))
            wf._close(conn, inst, "cancelled", "cancelled", by, inst["current_step"])
            wf._log(conn, inst["id"], "cancel_reason", by, None, None, reason)
        conn.execute("UPDATE hrm_training_requests SET status='cancelled', decision_reason=?, updated_at=? WHERE id=?",
                     (reason, now, r["id"]))
        out.append(f"training request {r['id']}: {r['status']} -> cancelled")
    for r in conn.execute("SELECT id, status FROM hrm_enrolments WHERE employee_id=? AND status IN "
                          "('assigned','in_progress') ORDER BY id", (emp_id,)).fetchall():
        conn.execute("UPDATE hrm_enrolments SET status='cancelled', updated_at=? WHERE id=?", (now, r["id"]))
        out.append(f"enrolment {r['id']}: {r['status']} -> cancelled")
    n = conn.execute("UPDATE hrm_training_needs SET status='dismissed', updated_at=? WHERE employee_id=? AND status IN "
                     "('open','planned')", (now, emp_id)).rowcount or 0
    if n:
        out.append(f"training needs dismissed: {n}")
    for i in conn.execute("SELECT i.id, i.status, i.session_id, s.starts_at, s.capacity FROM hrm_course_invites i JOIN "
                          "hrm_course_sessions s ON s.id=i.session_id WHERE i.employee_id=? AND s.status='open' AND "
                          "i.status IN ('invited','confirmed','waitlisted') ORDER BY i.id", (emp_id,)).fetchall():
        if local(i["starts_at"], 10, clt=False) <= str(lwd)[:10]:
            continue
        conn.execute("UPDATE hrm_course_invites SET status='declined', responded_at=? WHERE id=?", (now, i["id"]))
        if i["status"] == "confirmed":
            _promote(conn, i["session_id"], i["capacity"] or 0)
        out.append(f"class seat {i['id']}: {i['status']} -> declined")
    return out


def get_request(conn, rid):
    r = conn.execute("SELECT r.*, e.employee_code, e.employee_name, c.code, c.title_en, c.title_ar, c.title_tr, "
                     "c.cost, c.currency, u.full_name AS requested_by_name FROM hrm_training_requests r JOIN "
                     "prob_employees e ON e.id=r.employee_id LEFT JOIN hrm_courses c ON c.id=r.course_id LEFT JOIN "
                     "users u ON u.id=r.requested_by WHERE r.id=?", (rid,)).fetchone()
    return dict(r) if r else None


def request_cancel(rid, user):
    conn = get_db()
    try:
        r = get_request(conn, rid)
    finally:
        conn.close()
    if not r or r["requested_by"] != user["id"] or r["status"] != "requested":
        return False, "hrm.learn.err.forbidden"
    res = wf.cancel(r["wf_instance_id"], user, "withdrawn")
    return (True, rid) if res["ok"] else (False, "hrm.learn.err.forbidden")


def request_complete(rid, user):
    """HR records an approved external course (not in the catalogue) as done."""
    conn = get_db()
    try:
        r = get_request(conn, rid)
        if not r or r["status"] != "approved" or r["course_id"] or not hr_scope(conn, user, r["employee_id"], LM):
            return False, "hrm.learn.err.forbidden"
        conn.execute("UPDATE hrm_training_requests SET status='completed', completed_at=?, updated_at=? WHERE id=?",
                     (utcnow(), utcnow(), rid))
        S.audit(conn, user, "hrm_learn_request_complete", f"request {rid}")
        conn.commit()
        return True, rid
    finally:
        conn.close()


def requests_list(user, f):
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        where, args = [sql], list(params)
        if f.get("status") in REQ_STATUSES:
            where.append("r.status=?")
            args.append(f["status"])
        return [dict(r) for r in conn.execute(
            "SELECT r.*, e.employee_code, e.employee_name, c.code, c.title_en FROM hrm_training_requests r JOIN "
            "prob_employees e ON e.id=r.employee_id LEFT JOIN hrm_courses c ON c.id=r.course_id WHERE "
            + " AND ".join(where) + " ORDER BY r.id DESC LIMIT 500", args)]
    finally:
        conn.close()


def requests_of(conn, emp_id):
    return [dict(r) for r in conn.execute(
        "SELECT r.*, c.code, c.title_en, c.title_ar, c.title_tr, (SELECT t.step_key FROM hrm_wf_tasks t WHERE "
        "t.instance_id=r.wf_instance_id AND t.status='open' LIMIT 1) AS open_step FROM hrm_training_requests r "
        "LEFT JOIN hrm_courses c ON c.id=r.course_id WHERE r.employee_id=? ORDER BY r.id DESC", (emp_id,))]


# ---- training needs ---------------------------------------------------------------------
def needs_list(user, f):
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        where, args = [sql], list(params)
        st = f.get("status") if f.get("status") in NEED_STATUSES else ("open" if not f.get("status") else None)
        if st:
            where.append("n.status=?")
            args.append(st)
        return [dict(r) for r in conn.execute(
            "SELECT n.*, e.employee_code, e.employee_name, c.code, c.title_en FROM hrm_training_needs n JOIN "
            "prob_employees e ON e.id=n.employee_id LEFT JOIN hrm_courses c ON c.id=n.course_id WHERE "
            + " AND ".join(where) + " ORDER BY n.id DESC LIMIT 500", args)]
    finally:
        conn.close()


def need_add(form, user):
    conn = get_db()
    try:
        emp = _int(form.get("employee_id"))
        if not _emp(conn, emp) or not (is_manager_of(conn, user, emp) or hr_scope(conn, user, emp, LM)):
            return False, "hrm.learn.err.forbidden"
        cid = _int(form.get("course_id"))
        title = _txt(form.get("title"), 500)
        if cid and not get_course(conn, cid):
            cid = None
        if not cid and not title:
            return False, "hrm.learn.err.code_title"
        conn.execute("INSERT INTO hrm_training_needs (employee_id, course_id, title, source, status, note, created_by, "
                     "created_at) VALUES (?,?,?,?,'open',?,?,?)",
                     (emp, cid, title, "hr" if can(user, LM) else "manager", _txt(form.get("note"), 1000),
                      user["username"], utcnow()))
        conn.commit()
        return True, emp
    finally:
        conn.close()


def need_action(nid, action, form, user):
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    conn = get_db()
    try:
        n = conn.execute("SELECT * FROM hrm_training_needs WHERE id=?", (nid,)).fetchone()
        if not n or not hr_scope(conn, user, n["employee_id"], LM):
            return False, "hrm.learn.err.not_found"
        if n["status"] not in ("open", "planned"):
            return False, "hrm.learn.err.closed"
        now = utcnow()
        if action == "plan":
            c = get_course(conn, _int(form.get("course_id")) or n["course_id"])
            if not c or not c["active"]:
                return False, "hrm.learn.err.not_found"
            eid = _enrol(conn, c, n["employee_id"], user["username"], "need", need_id=nid)
            if not eid:
                return False, "hrm.learn.err.already"
            conn.execute("UPDATE hrm_training_needs SET status='planned', course_id=?, enrolment_id=?, updated_at=? "
                         "WHERE id=?", (c["id"], eid, now, nid))
        elif action in ("dismiss", "done"):        # done = met another way (coaching, external course)
            note = _txt(form.get("note"), 1000)
            if not note:
                return False, "hrm.learn.err.note"
            conn.execute("UPDATE hrm_training_needs SET status=?, note=?, updated_at=? WHERE id=?",
                         ("dismissed" if action == "dismiss" else "done", note, now, nid))
        else:
            return False, "hrm.learn.err.forbidden"
        S.audit(conn, user, "hrm_learn_need_" + action, f"need {nid}")
        conn.commit()
        return True, nid
    finally:
        conn.close()


# ---- compliance: mandatory courses by job / department / everyone -----------------------
def requirements(conn, lang="en"):
    return [dict(r) for r in conn.execute(
        "SELECT q.*, c.code, c.title_en, c.title_ar, c.title_tr, j.name_en AS job_name, d.name_en AS dept_name "
        "FROM hrm_course_requirements q JOIN hrm_courses c ON c.id=q.course_id LEFT JOIN hrm_jobs j ON j.id=q.job_id "
        "LEFT JOIN hrm_departments d ON d.id=q.dept_id ORDER BY c.code")]


def requirement_save(form, user):
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    conn = get_db()
    try:
        rid = _int(form.get("id"))
        if rid and form.get("delete") == "1":
            conn.execute("DELETE FROM hrm_course_requirements WHERE id=?", (rid,))
            S.audit(conn, user, "hrm_learn_requirement_delete", f"requirement {rid}")
            conn.commit()
            return True, rid
        cid, job, dept = _int(form.get("course_id")), _int(form.get("job_id")), _int(form.get("dept_id"))
        if not cid or not get_course(conn, cid):
            return False, "hrm.learn.err.not_found"
        if conn.execute("SELECT id FROM hrm_course_requirements WHERE course_id=? AND COALESCE(job_id,0)=? AND "
                        "COALESCE(dept_id,0)=?", (cid, job or 0, dept or 0)).fetchone():
            return False, "hrm.learn.err.duplicate"
        conn.execute("INSERT INTO hrm_course_requirements (course_id, job_id, dept_id, created_by, created_at) "
                     "VALUES (?,?,?,?,?)", (cid, job, dept, user["username"], utcnow()))
        conn.execute("UPDATE hrm_courses SET mandatory=1 WHERE id=?", (cid,))   # required = never self-completed
        S.audit(conn, user, "hrm_learn_requirement_add", f"course {cid} job {job} dept {dept}")
        conn.commit()
        return True, cid
    finally:
        conn.close()


def _required_for(reqs, emp):
    return sorted({q["course_id"] for q in reqs if (not q["job_id"] or q["job_id"] == emp.get("job_id"))
                   and (not q["dept_id"] or q["dept_id"] == emp.get("dept_id"))})


def _pair_status(conn, emp_id, cid, on):
    return _state_of(conn.execute("SELECT status, cert_expires_on FROM hrm_enrolments WHERE employee_id=? AND "
                                  "course_id=? AND status!='cancelled' ORDER BY id DESC", (emp_id, cid)).fetchall(), on)


def _state_of(rows, on):
    """compliant / expiring / expired / in_progress / missing from one pair's enrolments (newest first)."""
    soon = (on + timedelta(days=EXPIRY_LEAD)).isoformat()
    best = None
    for r in rows:
        if r["status"] == "completed":
            if not r["cert_expires_on"] or r["cert_expires_on"] >= soon:
                return "compliant"
            best = best or ("expiring" if r["cert_expires_on"] >= on.isoformat() else "expired")
        elif r["status"] in OPEN_ENR:
            best = best if best == "expiring" else "in_progress"
    return best or "missing"


def compliance(user, f, limit=400):
    """Employee x required course matrix in the viewer's scope, with the compliance % (compliant / required).
    The % and per-course figures cover everyone in scope; `limit` caps only the rows returned (None = all)."""
    on = today()
    conn = get_db()
    try:
        reqs = requirements(conn)
        sql, params = S.dept_scope_sql(user, "e")
        where, args = [sql, S.ACTIVE_SQL, "COALESCE(e.is_deleted,0)=0"], list(params)
        if _int(f.get("dept")):
            where.append("e.dept_id=?")
            args.append(_int(f["dept"]))
        emps = [dict(r) for r in conn.execute("SELECT e.id, e.employee_code, e.employee_name, e.dept_id, e.job_id FROM "
                                              "prob_employees e WHERE " + " AND ".join(where)
                                              + " ORDER BY e.employee_code", args)]
        course_ids = sorted({q["course_id"] for q in reqs})
        hist = {}
        if course_ids:
            for r in conn.execute("SELECT n.employee_id, n.course_id, n.status, n.cert_expires_on FROM hrm_enrolments n "
                                  f"JOIN prob_employees e ON e.id=n.employee_id WHERE {sql} AND n.status!='cancelled' "
                                  f"AND n.course_id IN ({','.join('?' * len(course_ids))}) ORDER BY n.id DESC",
                                  list(params) + course_ids):
                hist.setdefault((r["employee_id"], r["course_id"]), []).append(r)
        cmap = {c["id"]: c for c in (get_course(conn, i) for i in course_ids) if c}
        rows, total, ok = [], 0, 0
        per = {i: [0, 0] for i in course_ids}
        for e in emps:
            need = _required_for(reqs, e)
            if not need:
                continue
            cells = {cid: _state_of(hist.get((e["id"], cid), ()), on) for cid in need}
            n_ok = sum(1 for v in cells.values() if v in ("compliant", "expiring"))
            total, ok = total + len(need), ok + n_ok
            for cid, v in cells.items():
                per[cid][0] += 1
                per[cid][1] += 1 if v in ("compliant", "expiring") else 0
            if (f.get("gaps") and n_ok == len(need)) or (limit is not None and len(rows) >= limit):
                continue
            rows.append({**e, "cells": cells, "n_req": len(need), "n_ok": n_ok})
        pct = (Decimal(ok * 100) / Decimal(total)).quantize(Decimal("0.1")) if total else None
        return {"rows": rows, "courses": [cmap[i] for i in course_ids if i in cmap], "total": total, "ok": ok,
                "pct": pct, "per_course": {i: ((Decimal(v[1] * 100) / Decimal(v[0])).quantize(Decimal("0.1"))
                                               if v[0] else None) for i, v in per.items()}, "reqs": reqs}
    finally:
        conn.close()


def assign_missing(user, course_id=None):
    """Enrol every in-scope employee who misses (or let lapse) a required course."""
    if not can(user, LM):
        return False, "hrm.learn.err.forbidden"
    data = compliance(user, {}, limit=None)
    conn = get_db()
    try:
        n = 0
        for row in data["rows"]:
            for cid, st in row["cells"].items():
                if st in ("missing", "expired", "expiring") and (not course_id or cid == course_id):
                    c = get_course(conn, cid)
                    if c and c["active"] and _enrol(conn, c, row["id"], user["username"], "compliance"):
                        n += 1
        S.audit(conn, user, "hrm_learn_assign_missing", f"{n} enrolments")
        conn.commit()
        return True, n
    finally:
        conn.close()


def compliance_csv(user, f):
    data = compliance(user, f, limit=None)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["employee_code", "employee_name"] + [_cell(c["code"]) for c in data["courses"]]
               + ["required", "compliant"])
    for r in data["rows"]:
        w.writerow([_cell(r["employee_code"]), _cell(r["employee_name"])]
                   + [r["cells"].get(c["id"], "") for c in data["courses"]] + [r["n_req"], r["n_ok"]])
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_data_export", f"learning compliance csv: {len(data['rows'])} rows")
        conn.commit()
    finally:
        conn.close()
    return buf.getvalue()


def my_requirements(conn, emp_id):
    e = _emp(conn, emp_id)
    if not e:
        return []
    on = today()
    out = []
    for cid in _required_for(requirements(conn), e):
        c = get_course(conn, cid)
        if c:
            out.append({**c, "state": _pair_status(conn, emp_id, cid, on)})
    return out


# ---- certificates ---------------------------------------------------------------------
def certificates(user, f):
    days_ = _int(f.get("within"), 0, 3650)
    days_ = ADMIN_EXPIRY_DAYS if days_ is None else days_
    on = today()
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        where, args = [sql, "n.status='completed'", "n.cert_expires_on IS NOT NULL"], list(params)
        if f.get("show") != "all":
            where.append("n.cert_expires_on<=?")
            args.append((on + timedelta(days=days_)).isoformat())
        rows = [dict(r) for r in conn.execute(
            "SELECT n.*, e.employee_code, e.employee_name, c.code, c.title_en FROM hrm_enrolments n JOIN prob_employees e "
            "ON e.id=n.employee_id JOIN hrm_courses c ON c.id=n.course_id WHERE " + " AND ".join(where)
            + " ORDER BY n.cert_expires_on LIMIT 1000", args)]
        for r in rows:
            r["eff"] = effective_status(r, on)
        return rows
    finally:
        conn.close()


def cert_sweep():
    """Daily (platform scheduler): ring each employee once 30 days before a certificate lapses and once
    when it has lapsed, and the learning managers once a day with the count. Returns bells sent."""
    on = today()
    soon = (on + timedelta(days=EXPIRY_LEAD)).isoformat()
    sent = 0
    conn = get_db()
    try:
        rows = conn.execute("SELECT n.id, n.employee_id, n.cert_expires_on, c.code, c.title_en FROM hrm_enrolments n "
                            "JOIN hrm_courses c ON c.id=n.course_id WHERE n.status='completed' AND n.cert_expires_on "
                            "IS NOT NULL AND n.cert_expires_on<=? AND NOT EXISTS (SELECT 1 FROM hrm_enrolments x WHERE "
                            "x.employee_id=n.employee_id AND x.course_id=n.course_id AND x.id>n.id AND x.status!="
                            "'cancelled')", (soon,)).fetchall()
        for r in rows:
            lapsed = r["cert_expires_on"] < on.isoformat()
            before = conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"]
            _bell_emp(conn, r["employee_id"], "Certificate expired" if lapsed else "Certificate expiring",
                      f"{r['code']} · {r['title_en']} · {r['cert_expires_on']}", "/hr/me/learning",
                      f"hrm:learn:cert:{r['id']}:{'x' if lapsed else '30'}")
            sent += conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"] - before
        try:
            from app.hrm.learn import skills as SK
            sent += SK.cert_bells(conn, on, soon)
        except Exception:
            conn.rollback()
        if rows:
            _bell_perm(conn, LM, "Certificates expiring", f"{len(rows)} training certificates expire within "
                       f"{EXPIRY_LEAD} days or have expired", "/hr/learning/certificates",
                       f"hrm:learn:certsum:{on.isoformat()}")
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return sent


# ---- dashboard, self-service, cross-surface ------------------------------------------
def dashboard(user):
    on = today()
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        base = f"FROM hrm_enrolments n JOIN prob_employees e ON e.id=n.employee_id WHERE {sql} AND n.status!='cancelled'"
        by = {r["status"]: r["n"] for r in conn.execute(f"SELECT n.status, COUNT(*) AS n {base} GROUP BY n.status",
                                                         params)}
        total = sum(by.values())
        exp_soon = conn.execute(f"SELECT COUNT(*) AS n {base} AND n.status='completed' AND n.cert_expires_on BETWEEN ? "
                                "AND ?", params + [on.isoformat(), (on + timedelta(days=ADMIN_EXPIRY_DAYS)).isoformat()]
                                ).fetchone()["n"]
        expired = conn.execute(f"SELECT COUNT(*) AS n {base} AND n.status='completed' AND n.cert_expires_on<?",
                               params + [on.isoformat()]).fetchone()["n"]
        mand = conn.execute(f"SELECT COUNT(*) AS n {base} AND n.status IN ('assigned','in_progress') AND n.course_id IN "
                            "(SELECT id FROM hrm_courses WHERE mandatory=1)", params).fetchone()["n"]
        reqs = conn.execute("SELECT COUNT(*) AS n FROM hrm_training_requests q JOIN prob_employees e ON "
                            f"e.id=q.employee_id WHERE q.status='requested' AND {sql}", params).fetchone()["n"]
        needs = conn.execute("SELECT COUNT(*) AS n FROM hrm_training_needs q JOIN prob_employees e ON "
                             f"e.id=q.employee_id WHERE q.status='open' AND {sql}", params).fetchone()["n"]
        upcoming = sessions(conn, upcoming_only=True)[:8]
    finally:
        conn.close()
    comp = compliance(user, {}, limit=0)
    return {"by": by, "total": total, "done": by.get("completed", 0),
            "rate": (Decimal(by.get("completed", 0) * 100) / Decimal(total)).quantize(Decimal("0.1")) if total else None,
            "exp_soon": exp_soon, "expired": expired, "mandatory_open": mand, "requests": reqs, "needs": needs,
            "upcoming": upcoming, "compliance_pct": comp["pct"]}


def employee_learning(conn, emp_id, lang="en"):
    from app.hrm.learn import skills as SK
    enr = enrolments_of(conn, emp_id, lang)
    return {"enrolments": enr, "invites": invites_of(conn, emp_id), "requests": requests_of(conn, emp_id),
            "required": my_requirements(conn, emp_id),
            "certs": [e for e in enr if e["status"] == "completed" and e.get("cert_expires_on")],
            "needs": [dict(r) for r in conn.execute(
                "SELECT n.*, c.code, c.title_en FROM hrm_training_needs n LEFT JOIN hrm_courses c ON c.id=n.course_id "
                "WHERE n.employee_id=? ORDER BY n.id DESC", (emp_id,))],
            "passport": SK.passport(conn, emp_id, lang)}


def work_items(user):
    """/my-work rows (lane E learning). Never raises."""
    out = []
    conn = get_db()
    try:
        me = my_emp(conn, user)
        on = today()
        if me:
            for r in conn.execute("SELECT i.id, s.starts_at, c.code, c.title_en FROM hrm_course_invites i JOIN "
                                  "hrm_course_sessions s ON s.id=i.session_id JOIN hrm_courses c ON c.id=s.course_id "
                                  "WHERE i.employee_id=? AND i.status='invited' AND s.status='open'", (me,)):
                out.append({"kind": "invite", "title": f"{r['code']} · {r['title_en']}", "due_utc": r["starts_at"],
                            "url": "/hr/me/learning"})
            for r in conn.execute("SELECT n.id, n.due_date, c.code, c.title_en FROM hrm_enrolments n JOIN hrm_courses c "
                                  "ON c.id=n.course_id WHERE n.employee_id=? AND n.status IN ('assigned','in_progress') "
                                  "AND (c.mandatory=1 OR n.due_date IS NOT NULL) ORDER BY n.due_date IS NOT NULL, n.due_date, n.id LIMIT 5", (me,)):
                out.append({"kind": "course", "title": f"{r['code']} · {r['title_en']}", "due": r["due_date"],
                            "url": "/hr/me/learning"})
            for r in conn.execute("SELECT n.cert_expires_on, c.code FROM hrm_enrolments n JOIN hrm_courses c ON "
                                  "c.id=n.course_id WHERE n.employee_id=? AND n.status='completed' AND n.cert_expires_on "
                                  "BETWEEN ? AND ?", (me, on.isoformat(),
                                                      (on + timedelta(days=EXPIRY_LEAD)).isoformat())):
                out.append({"kind": "cert", "title": r["code"], "due": r["cert_expires_on"], "url": "/hr/me/learning"})
        if can(user, LM):
            for r in conn.execute("SELECT s.id, s.ref, c.code FROM hrm_course_sessions s JOIN hrm_courses c ON "
                                  "c.id=s.course_id WHERE s.status='open' AND s.starts_at<? LIMIT 5", (utcnow(),)):
                out.append({"kind": "register", "title": f"{r['ref']} · {r['code']}",
                            "url": f"/hr/learning/sessions/{r['id']}"})
            sql, params = S.dept_scope_sql(user, "e")
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_training_needs q JOIN prob_employees e ON "
                             f"e.id=q.employee_id WHERE q.status='open' AND {sql}", params).fetchone()["n"]
            if n:
                out.append({"kind": "needs", "title": str(n), "url": "/hr/learning/needs"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out


def search_entities(user, q):
    out = []
    q = (q or "").strip().lower()
    if not q:
        return out
    hr, me = can(user, LV), can(user, "hrm_self")
    if not (hr or me):
        return out
    conn = get_db()
    try:
        for r in conn.execute("SELECT id, code, title_en, title_ar, title_tr, active FROM hrm_courses ORDER BY code "
                              "LIMIT 500"):
            if (hr or r["active"]) and q in f"{r['code']} {r['title_en']} {r['title_ar'] or ''} {r['title_tr'] or ''}".lower():
                out.append({"type": "course", "name": f"{r['code']} · {r['title_en']}", "sub": "Training course",
                            "url": f"/hr/learning/courses/{r['id']}" if hr else f"/hr/me/training?course_id={r['id']}"})
        if hr:
            for r in conn.execute("SELECT id, code, name_en, name_ar FROM hrm_skills WHERE active=1 LIMIT 500"):
                if q in f"{r['code']} {r['name_en']} {r['name_ar'] or ''}".lower():
                    out.append({"type": "skill", "name": f"{r['code']} · {r['name_en']}", "sub": "Skill",
                                "url": f"/hr/skills?skill_id={r['id']}"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out[:20]
