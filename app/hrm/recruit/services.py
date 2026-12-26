"""
Recruitment (P1.1 requisition, P1.2 sourcing) — manpower plan, requisitions with
headcount control, vacancies + channels, agencies, referrals, candidates with
duplicate detection, talent pools, jobs / JD versions, competencies, question bank.
Ported from the HR package's recruit_requisitions / recruit_candidates / recruit_jobs
services; the approval chain itself is the engine (processes.p11_requisition).

Every function opens its own connection and returns (ok, value_or_error_code)
unless it only reads. Error codes are i18n keys under hrm.rec.err.*.
"""
import hashlib

from app.db import get_db, utcnow

from app.hrm.core import pii

from . import common as c

REQ_LIVE = ("submitted", "needs_justification", "in_approval", "approved", "open", "partially_filled")
RECRUITING = ("approved", "open", "partially_filled")
REQ_STATUSES = ("submitted", "needs_justification", "in_approval", "approved", "rejected", "open",
                "partially_filled", "filled", "on_hold", "cancelled", "closed")
VAC_STATUSES = ("open", "published", "on_hold", "closed", "cancelled")
VAC_LIVE = ("open", "published")
CHANNELS = ("internal", "careers_site", "linkedin", "agency", "referral", "walk_in")
EMPLOYMENT_TYPES = ("full_time", "part_time", "contract", "temporary", "seasonal", "intern")
PRIORITIES = ("low", "normal", "high", "urgent")
BUDGET = ("budgeted", "unbudgeted", "pending")
CAND_STATUSES = ("active", "archived", "blacklisted", "hired")
DOC_TYPES = ("cv", "certificate", "id", "other")
REFERRAL_STATUSES = ("submitted", "under_review", "hired", "not_hired")
PAYMENT_STATUSES = ("not_applicable", "pending", "approved", "paid")
COMP_CATEGORIES = ("technical", "functional", "behavioral", "leadership", "digital", "manufacturing",
                   "textile", "erp", "safety", "language")
JD_REQUIREMENTS = ("mandatory", "preferred", "optional")


def _ref(conn, table, prefix, row_id):
    ref = f"{prefix}-{row_id:05d}"
    conn.execute(f"UPDATE {table} SET ref=? WHERE id=?", (ref, row_id))
    return ref


def _event(conn, req_id, kind, detail, user):
    conn.execute("INSERT INTO hrm_req_events (requisition_id, kind, detail, actor, at) VALUES (?,?,?,?,?)",
                 (req_id, kind, c.text(detail, 1000), (user or {}).get("username") or "system", utcnow()))


# ============================================================================ MPP
def mpp_rows(conn, period=None):
    sql = ("SELECT m.*, d.name_en AS dept_name, j.name_en AS job_name FROM hrm_mpp m "
           "LEFT JOIN hrm_departments d ON d.id=m.dept_id LEFT JOIN hrm_jobs j ON j.id=m.job_id ")
    rows = [dict(r) for r in (conn.execute(sql + "WHERE m.period=? ORDER BY d.name_en, j.name_en", (period,))
                              if period else conn.execute(sql + "ORDER BY m.period DESC, d.name_en, j.name_en"))]
    for r in rows:
        r["used"] = _mpp_used(conn, r)
        r["remaining"] = max((r["planned_hc"] or 0) - r["used"], 0)
        dd = c.as_date(r["due_date"])
        r["due_soon"] = bool(dd and r["remaining"] > 0 and dd <= c.today() + c.timedelta(days=30))
    return rows


def _plan_year(req):
    """The plan year a requisition counts against: its target date's year, else the
    Cairo year it was raised in (created_at is UTC), else this Cairo year."""
    if req.get("target_date"):
        return str(req["target_date"])[:4]
    d = c.local_date(req.get("created_at"))
    return str((d or c.today()).year)


def _mpp_used(conn, m, exclude_req=None):
    """Seats of this plan line already asked for by a live (or filled) requisition, plus the seats
    really filled on a closed or cancelled one: closing the request never gives a hired seat back."""
    rows = conn.execute(
        "SELECT r.id, r.status, r.headcount, r.target_date, r.created_at, (SELECT SUM(v.filled) FROM hrm_vacancies v "
        "WHERE v.requisition_id=r.id) AS hired FROM hrm_requisitions r WHERE r.dept_id=? AND r.job_id=? "
        "AND r.status<>'rejected'", (m["dept_id"], m["job_id"])).fetchall()
    return sum(int((r["headcount"] if r["status"] in REQ_LIVE + ("on_hold", "filled") else r["hired"]) or 0) for r in rows
               if r["id"] != exclude_req and _plan_year(dict(r)) == str(m["period"]))


def mpp_save(form, user, row_id=None):
    period = (form.get("period") or "").strip()
    if not (len(period) == 4 and period.isdigit()):
        return False, "bad_period"
    hc = c.int_in(form.get("planned_hc"), 0, 100000)
    if hc is None:
        return False, "bad_headcount"
    dept, job = c.int_in(form.get("dept_id")), c.int_in(form.get("job_id"))
    if not dept or not job:
        return False, "dept_job_required"
    due = form.get("due_date") or None
    if due and not c.as_date(due):
        return False, "bad_date"
    conn = get_db()
    try:
        now = utcnow()
        dup = conn.execute("SELECT id FROM hrm_mpp WHERE period=? AND dept_id=? AND job_id=?",
                           (period, dept, job)).fetchone()
        if dup and dup["id"] != row_id:
            return False, "duplicate"
        vals = (period, dept, job, hc, due, 1 if form.get("budgeted") else 0, c.text(form.get("note")))
        if row_id:
            r = conn.execute("SELECT status FROM hrm_mpp WHERE id=?", (row_id,)).fetchone()
            if not r:
                return False, "not_found"
            # an edit sends an approved line back to draft: the plan HR signed is not silently changed
            conn.execute("UPDATE hrm_mpp SET period=?, dept_id=?, job_id=?, planned_hc=?, due_date=?, budgeted=?, "
                         "note=?, status='draft', approved_by=NULL, approved_at=NULL, updated_at=? WHERE id=?",
                         vals + (now, row_id))
        else:
            row_id = conn.execute("INSERT INTO hrm_mpp (period, dept_id, job_id, planned_hc, due_date, budgeted, note, "
                                  "status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,'draft',?,?,?)",
                                  vals + (user.get("username"), now, now)).lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        return False, "save_failed"
    finally:
        conn.close()
    c.audit(user, "hrm_rec_mpp_save", f"mpp {row_id} {period} hc={hc}")
    return True, row_id


def mpp_approve(row_id, user):
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_mpp WHERE id=?", (row_id,)).fetchone()
        if not r:
            return False, "not_found"
        if r["created_by"] == user.get("username"):
            return False, "self_approval"
        conn.execute("UPDATE hrm_mpp SET status='approved', approved_by=?, approved_at=?, updated_at=? WHERE id=?",
                     (user.get("username"), utcnow(), utcnow(), row_id))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_mpp_approve", f"mpp {row_id}")
    return True, row_id


def mpp_check(conn, req):
    """(match, mpp_id, note). Match (owner decision, plan section 7 #2) = an APPROVED
    plan line for the department + job + year still has the seats AND it is budgeted."""
    year = _plan_year(req)
    if not req.get("dept_id") or not req.get("job_id"):
        return False, None, "no_mpp"
    m = conn.execute("SELECT * FROM hrm_mpp WHERE period=? AND dept_id=? AND job_id=? AND status='approved'",
                     (year, req.get("dept_id"), req.get("job_id"))).fetchone()
    if not m:
        return False, None, "no_mpp"
    m = dict(m)
    left = (m["planned_hc"] or 0) - _mpp_used(conn, m, exclude_req=req.get("id"))
    if int(req.get("headcount") or 0) > left:
        return False, m["id"], "over_plan"
    if not m["budgeted"] or req.get("budget_status") != "budgeted":
        return False, m["id"], "unbudgeted"
    return True, m["id"], "match"


# ==================================================================== requisitions
def _req_sql():
    return ("SELECT r.*, d.name_en AS dept_name, j.name_en AS job_name, u.full_name AS requester_name, "
            "u.username AS requester_username FROM hrm_requisitions r "
            "LEFT JOIN hrm_departments d ON d.id=r.dept_id LEFT JOIN hrm_jobs j ON j.id=r.job_id "
            "LEFT JOIN users u ON u.id=r.requester_user_id ")


def can_raise(conn, user):
    return c.can(user, c.RM) or c.is_line_manager(conn, user)


def can_see_req(user, r):
    return bool(r) and (c.can(user, c.RV) or r["requester_user_id"] == user.get("id"))


def replaceable(conn, user, emp_id):
    """The employee a requisition may name as the person replaced: recruitment may name anyone, a line
    manager only a direct report (no IDOR through replaced_employee_id). Returns the row or None."""
    if not emp_id:
        return None
    r = conn.execute("SELECT id, employee_code, employee_name, manager_employee_id FROM prob_employees "
                     "WHERE id=? AND COALESCE(is_deleted,0)=0", (emp_id,)).fetchone()
    if not r:
        return None
    if c.can(user, c.RM) or (r["manager_employee_id"] and r["manager_employee_id"] == c.employee_of(conn, user)):
        return dict(r)
    return None


def hiring_managers(conn):
    """Who a recruiter may raise a request for: active accounts with a verified employee link."""
    return [dict(r) for r in conn.execute("SELECT u.id, u.full_name, u.username, e.department " + c.wf._LINK
                                          + "ORDER BY u.full_name, u.username LIMIT 1000")]


def create_requisition(form, user):
    """P1.1 step 1: the hiring manager sends the requisition; it goes straight to the
    recruiter's MPP check (engine step 'check'). Recruitment may enter it for a manager: that
    manager is then the requester of every later step, never the recruiter."""
    conn = get_db()
    try:
        if not can_raise(conn, user):
            return False, "forbidden"
        hm, hm_id = user, c.int_in(form.get("hiring_manager_user_id")) if c.can(user, c.RM) else None
        if hm_id and hm_id != user["id"]:
            hm = c.user_row(conn, hm_id)
            if not hm or not hm.get("is_active") or not c.employee_of(conn, hm):
                return False, "hiring_manager_invalid"
        elif not c.is_line_manager(conn, user):
            return False, "hiring_manager_required"
        dept, job = c.int_in(form.get("dept_id")), c.int_in(form.get("job_id"))
        title = c.text(form.get("title"), 160)
        if not dept or not (job or title):
            return False, "dept_job_required"
        hc = c.int_in(form.get("headcount"), 1, 500)
        if hc is None:
            return False, "bad_headcount"
        target = form.get("target_date") or None
        if target and not c.as_date(target):
            return False, "bad_date"
        try:
            smin, smax = c.money_in(form.get("salary_min")), c.money_in(form.get("salary_max"))
        except ValueError:
            return False, "bad_amount"
        if not c.can(user, c.AMOUNTS):
            smin = smax = None      # amounts are entered by those allowed to see them
        if smin and smax and c.k.money(smin) > c.k.money(smax):
            return False, "salary_range"
        budget = form.get("budget_status") if form.get("budget_status") in BUDGET else "pending"
        live = conn.execute("SELECT job_id, title FROM hrm_requisitions WHERE dept_id=? AND status IN (%s)"
                            % ",".join("?" * len(REQ_LIVE)), (dept, *REQ_LIVE)).fetchall()
        same = " ".join((title or "").split()).casefold()
        if any(r["job_id"] == job if job else not r["job_id"] and " ".join((r["title"] or "").split()).casefold() == same
               for r in live):
            return False, "duplicate_live"
        if not title and job:
            j = conn.execute("SELECT name_en FROM hrm_jobs WHERE id=?", (job,)).fetchone()
            title = j["name_en"] if j else None
        now = utcnow()
        rid = conn.execute(
            "INSERT INTO hrm_requisitions (status, dept_id, section_id, job_id, title, headcount, employment_type, "
            "contract_type, shift, is_replacement, replaced_employee_id, reason, justification, budget_status, "
            "target_date, salary_min, salary_max, priority, requester_user_id, created_at, updated_at) "
            "VALUES ('submitted',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (dept, c.int_in(form.get("section_id")), job, title, hc,
             form.get("employment_type") if form.get("employment_type") in EMPLOYMENT_TYPES else "full_time",
             c.text(form.get("contract_type"), 60), c.text(form.get("shift"), 60),
             1 if form.get("is_replacement") else 0,
             (replaceable(conn, user, c.int_in(form.get("replaced_employee_id"))) or {}).get("id"),
             c.text(form.get("reason"), 2000), c.text(form.get("justification"), 2000), budget, target, smin, smax,
             form.get("priority") if form.get("priority") in PRIORITIES else "normal", hm["id"], now, now)).lastrowid
        ref = _ref(conn, "hrm_requisitions", "REQ", rid)
        r = dict(conn.execute("SELECT * FROM hrm_requisitions WHERE id=?", (rid,)).fetchone())
        match, mpp_id, note = mpp_check(conn, r)
        conn.execute("UPDATE hrm_requisitions SET mpp_id=?, mpp_match=?, mpp_note=? WHERE id=?",
                     (mpp_id, 1 if match else 0, note, rid))
        _event(conn, rid, "submitted", f"MPP check: {note}", user)
        if hm["id"] != user["id"]:
            _event(conn, rid, "hiring_manager", hm.get("full_name") or hm["username"], user)
            c.bell(conn, [hm["username"]], "Recruitment opened a request for you", f"{ref} · {title}",
                   f"/hr/recruit/requisitions/{rid}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    inst = c.wf.start("p11_requisition", "requisition", rid, hm, {"mpp_suggestion": note})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_requisitions SET wf_instance_id=? WHERE id=?", (inst["id"], rid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_requisition_create", f"requisition {rid} hc={hc} hiring_manager={hm['username']}")
    return True, rid


def sync_requisition(conn, r):
    """The requisition's status follows its engine instance, wherever the step was
    acted on (this page or the /hr/approvals inbox)."""
    if not r or not r.get("wf_instance_id"):
        return r
    i = conn.execute("SELECT status, current_step FROM hrm_wf_instances WHERE id=?", (r["wf_instance_id"],)).fetchone()
    if not i:
        return r
    cur = r["status"]
    if i["status"] == "open":
        new = {"check": "submitted", "justify": "needs_justification"}.get(i["current_step"], "in_approval")
    elif i["status"] == "completed":
        new = cur if cur in ("approved", "open", "partially_filled", "filled", "on_hold", "cancelled", "closed") \
            else "approved"
    elif i["status"] == "rejected":
        new = "rejected"
    else:
        new = "cancelled"
    if new != cur:
        conn.execute("UPDATE hrm_requisitions SET status=?, updated_at=? WHERE id=?", (new, utcnow(), r["id"]))
        if new in ("approved", "rejected"):
            _event(conn, r["id"], new, None, None)
        conn.commit()
        r["status"] = new
    return r


def get_requisition(conn, rid):
    r = conn.execute(_req_sql() + "WHERE r.id=?", (rid,)).fetchone()
    return sync_requisition(conn, dict(r)) if r else None


def list_requisitions(conn, user, status=None, mine=False):
    sql, params = _req_sql() + "WHERE 1=1 ", []
    if mine or not c.can(user, c.RV):
        sql, params = sql + "AND r.requester_user_id=? ", [user["id"]]
    if status:
        sql, params = sql + "AND r.status=? ", params + [status]
    rows = [sync_requisition(conn, dict(r)) for r in conn.execute(sql + "ORDER BY r.id DESC LIMIT 500", params)]
    vacs = {}
    for v in conn.execute("SELECT * FROM hrm_vacancies WHERE requisition_id IS NOT NULL").fetchall():
        vacs.setdefault(v["requisition_id"], []).append(dict(v))
    for r in rows:
        r.update(headcount_ledger(r, vacs.get(r["id"], [])))
    return rows


def headcount_ledger(r, vacs):
    """Approved establishment vs what was spent (HR package position control):
    hired = seats filled; reserved = seats still being recruited on a live vacancy."""
    hired = sum(v["filled"] or 0 for v in vacs)
    reserved = sum(max((v["openings"] or 0) - (v["filled"] or 0), 0) for v in vacs
                   if v["status"] not in ("closed", "cancelled"))
    approved = r["headcount"] or 0
    return {"hc_hired": hired, "hc_reserved": reserved, "hc_remaining": max(approved - hired - reserved, 0)}


def req_events(conn, rid):
    return [dict(e) for e in conn.execute("SELECT * FROM hrm_req_events WHERE requisition_id=? ORDER BY id", (rid,))]


def req_save_justification(rid, user, text):
    conn = get_db()
    try:
        r = conn.execute("SELECT requester_user_id FROM hrm_requisitions WHERE id=?", (rid,)).fetchone()
        if not r or r["requester_user_id"] != user["id"]:
            return False, "forbidden"
        conn.execute("UPDATE hrm_requisitions SET justification=?, updated_at=? WHERE id=?", (text, utcnow(), rid))
        _event(conn, rid, "justification", text, user)
        conn.commit()
    finally:
        conn.close()
    return True, rid


def req_act(rid, task_id, user, decision, reason, form):
    """One engine step of this requisition, with the deck's data rules:
    'justify' needs the hiring manager's written justification."""
    conn = get_db()
    try:
        r = get_requisition(conn, rid)
    finally:
        conn.close()
    if not r:
        return False, "not_found"
    t = next((t for t in c.wf_open_tasks(r["wf_instance_id"])[0] if t["id"] == task_id), None)
    if not t:
        return False, "not_found"
    if t["step_key"] == "justify" and decision == "approve":
        just = c.text(form.get("justification"), 2000)
        if not just:
            return False, "justification_required"
        ok, err = req_save_justification(rid, user, just)
        if not ok:
            return ok, err
    data, extra = None, None
    if t["step_key"] == "check":
        # the match is the server's MPP check, never the tick alone: a tick on a non-match is refused
        conn = get_db()
        try:
            match, mpp_id, note = mpp_check(conn, r)
            conn.execute("UPDATE hrm_requisitions SET mpp_id=?, mpp_match=?, mpp_note=? WHERE id=?",
                         (mpp_id, 1 if match else 0, note, rid))
            conn.commit()
        finally:
            conn.close()
        want = c.wf._flag(form.get("match") or "")
        if want and not match and decision == "approve":
            return False, "not_match"
        data = {"match": want and match}
    if t["step_key"] == "budget" and decision == "approve":
        extra = c.text(form.get("budget_note"), 1000)
        if not extra:
            return False, "budget_note_required"
    if t.get("requires_signature") and decision == "approve":
        conn = get_db()
        try:
            sig = (c.user_row(conn, user["id"]) or {}).get("sig_png")
        finally:
            conn.close()
        if not sig:
            return False, "signature_required"      # the saved users.sig_* signature (/profile)
        extra = "signed sha256:" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
    res = c.wf_act(r["wf_instance_id"], task_id, user, decision, reason, data)
    if not res["ok"]:
        return False, res["error"]
    conn = get_db()
    try:
        _event(conn, rid, f"{t['step_key']}:{decision}", " · ".join(x for x in (reason, extra) if x) or None, user)
        if t["step_key"] == "budget" and decision == "approve":
            conn.execute("UPDATE hrm_requisitions SET budget_status='budgeted', updated_at=? WHERE id=?",
                         (utcnow(), rid))
        conn.commit()
        sync_requisition(conn, r)
    finally:
        conn.close()
    c.audit(user, "hrm_rec_requisition_act", f"requisition {rid} {t['step_key']} {decision}")
    return True, rid


# what the request's own exit does to its vacancies
_VAC_FOLLOWS = {"hold": (("open", "published"), "on_hold"), "resume": (("on_hold",), None),
                "cancel": (("open", "published", "on_hold"), "cancelled"), "close": (("open", "published", "on_hold"), "closed")}


def req_set_state(rid, user, action, note=None):
    """hold / resume / cancel / close — the requisition's own exits (HR package). Its vacancies follow;
    refused while a candidate still holds an offer on it (withdraw the offer first). A cancelled
    request also ends its open applications."""
    conn = get_db()
    try:
        r = get_requisition(conn, rid)
        if not r:
            return False, "not_found"
        st = r["status"]
        if action == "hold":
            if not c.can(user, c.RM) or st not in RECRUITING:
                return False, "bad_state"
            new = "on_hold"
        elif action == "resume":
            if not c.can(user, c.RM) or st != "on_hold":
                return False, "bad_state"
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_vacancies WHERE requisition_id=?", (rid,)).fetchone()["n"]
            new = "open" if n else "approved"
        elif action == "cancel":
            mine = r["requester_user_id"] == user["id"]
            if not (c.can(user, c.RM) or mine) or st in ("cancelled", "closed", "filled", "rejected"):
                return False, "bad_state"
            if not c.text(note):
                return False, "reason_required"
            new = "cancelled"
            c.wf_cancel(conn, r["wf_instance_id"], user.get("username"), note)
        elif action == "close":
            if not c.can(user, c.RM) or st not in ("open", "partially_filled", "filled", "on_hold"):
                return False, "bad_state"
            new = "closed"
        else:
            return False, "bad_state"
        from app.hrm.recruit import pipeline as pl
        if action != "resume" and conn.execute(
                "SELECT 1 FROM hrm_offers o JOIN hrm_vacancies v ON v.id=o.vacancy_id WHERE v.requisition_id=? AND "
                "o.status IN (%s)" % ",".join("?" * len(pl.OFFER_LIVE)), (rid, *pl.OFFER_LIVE)).fetchone():
            conn.rollback()
            return False, "offers_live"
        frm, to = _VAC_FOLLOWS[action]
        for v in conn.execute("SELECT id, status, published_at, wf_instance_id FROM hrm_vacancies WHERE requisition_id=?",
                              (rid,)).fetchall():
            if v["status"] not in frm:
                continue
            conn.execute("UPDATE hrm_vacancies SET status=?, updated_at=? WHERE id=?",
                         (to or ("published" if v["published_at"] else "open"), utcnow(), v["id"]))
            if action == "cancel":
                c.wf_cancel(conn, v["wf_instance_id"], user.get("username"), note)
                for a in conn.execute("SELECT * FROM hrm_applications WHERE vacancy_id=? AND status='active'",
                                      (v["id"],)).fetchall():
                    pl.end_application(conn, dict(a), user, f"request cancelled: {note}")
        conn.execute("UPDATE hrm_requisitions SET status=?, updated_at=? WHERE id=?", (new, utcnow(), rid))
        _event(conn, rid, action, note, user)
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_requisition_" + action, f"requisition {rid}: {st} -> {new}")
    return True, rid


def amend_headcount(rid, user, n, reason):
    if not c.can(user, c.RA):
        return False, "forbidden"
    if not c.text(reason):
        return False, "reason_required"
    conn = get_db()
    try:
        r = get_requisition(conn, rid)
        if not r:
            return False, "not_found"
        if r["status"] not in RECRUITING + ("on_hold", "filled"):
            return False, "bad_state"
        if r["requester_user_id"] == user["id"]:
            return False, "self_approval"
        n = c.int_in(n, 1, 500)
        led = headcount_ledger(r, [dict(v) for v in conn.execute(
            "SELECT * FROM hrm_vacancies WHERE requisition_id=?", (rid,))])
        if n is None or n < led["hc_hired"] + led["hc_reserved"]:
            return False, "headcount_below_used"
        # a decrease is direct; an increase only inside an approved, budgeted plan line (else a new requisition)
        if n > (r["headcount"] or 0) and not mpp_check(conn, {**r, "headcount": n})[0]:
            return False, "increase_outside_plan"
        conn.execute("UPDATE hrm_requisitions SET headcount=?, updated_at=? WHERE id=?", (n, utcnow(), rid))
        if r["status"] == "filled" and n > led["hc_hired"]:
            conn.execute("UPDATE hrm_requisitions SET status='partially_filled' WHERE id=?", (rid,))
        _event(conn, rid, "headcount", f"{r['headcount']} -> {n}: {reason}", user)
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_headcount_amend", f"requisition {rid} -> {n}")
    return True, rid


# ======================================================================= vacancies
def _vac_sql():
    return ("SELECT v.*, r.ref AS req_ref, r.requester_user_id, d.name_en AS dept_name FROM hrm_vacancies v "
            "LEFT JOIN hrm_requisitions r ON r.id=v.requisition_id LEFT JOIN hrm_departments d ON d.id=v.dept_id ")


def get_vacancy(conn, vid):
    r = conn.execute(_vac_sql() + "WHERE v.id=?", (vid,)).fetchone()
    return dict(r) if r else None


def list_vacancies(conn, status=None, requisition_id=None):
    sql, p = _vac_sql() + "WHERE 1=1 ", []
    if status:
        sql, p = sql + "AND v.status=? ", p + [status]
    if requisition_id:
        sql, p = sql + "AND v.requisition_id=? ", p + [requisition_id]
    rows = [dict(r) for r in conn.execute(sql + "ORDER BY v.id DESC LIMIT 500", p)]
    counts = {r["vacancy_id"]: r["n"] for r in conn.execute(
        "SELECT vacancy_id, COUNT(*) AS n FROM hrm_applications WHERE status='active' GROUP BY vacancy_id")}
    for r in rows:
        r["active_apps"] = counts.get(r["id"], 0)
    return rows


def open_vacancy(rid, form, user):
    """Open a vacancy from an approved requisition (never more seats than are left),
    and start P1.2 sourcing for it (requester = the hiring manager)."""
    if not c.can(user, c.RM):
        return False, "forbidden"
    conn = get_db()
    try:
        r = get_requisition(conn, rid)
        if not r:
            return False, "not_found"
        if r["status"] not in RECRUITING:
            return False, "req_not_approved"
        title = c.text(form.get("title_en"), 160) or r["title"]
        if not title:
            return False, "title_required"
        led = headcount_ledger(r, [dict(v) for v in conn.execute(
            "SELECT * FROM hrm_vacancies WHERE requisition_id=?", (rid,))])
        openings = c.int_in(form.get("openings") or led["hc_remaining"], 1, 500)
        if openings is None:
            return False, "bad_headcount"
        if openings > led["hc_remaining"]:
            return False, "over_headcount"
        now = utcnow()
        vid = conn.execute(
            "INSERT INTO hrm_vacancies (requisition_id, job_id, title_en, title_ar, title_tr, dept_id, location_id, "
            "employment_type, openings, filled, status, is_internal, created_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,0,'open',?,?,?,?)",
            (rid, r["job_id"], title, c.text(form.get("title_ar"), 160), c.text(form.get("title_tr"), 160),
             r["dept_id"], c.int_in(form.get("location_id")), r["employment_type"], openings,
             1 if form.get("is_internal") else 0, user.get("username"), now, now)).lastrowid
        ref = _ref(conn, "hrm_vacancies", "VAC", vid)
        if r["status"] == "approved":
            conn.execute("UPDATE hrm_requisitions SET status='open', updated_at=? WHERE id=?", (now, rid))
        _event(conn, rid, "vacancy", f"{ref} ({openings})", user)
        conn.commit()
        hm = c.user_row(conn, r["requester_user_id"]) or user
    finally:
        conn.close()
    inst = c.wf.start("p12_sourcing", "vacancy", vid, hm, {"requisition_id": rid})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_vacancies SET wf_instance_id=? WHERE id=?", (inst["id"], vid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_vacancy_open", f"vacancy {vid} req {rid} openings={openings}")
    return True, vid


def vacancy_publish(vid, user, channel):
    if not c.can(user, c.RM):
        return False, "forbidden"
    if channel not in CHANNELS:
        return False, "bad_channel"
    conn = get_db()
    try:
        v = get_vacancy(conn, vid)
        if not v:
            return False, "not_found"
        if v["status"] not in VAC_LIVE:
            return False, "bad_state"
        now = utcnow()
        conn.execute("INSERT INTO hrm_vacancy_pubs (vacancy_id, channel, status, published_at, by_user) "
                     "VALUES (?,?,'live',?,?)", (vid, channel, now, user.get("username")))
        conn.execute("UPDATE hrm_vacancies SET status='published', published_at=COALESCE(published_at, ?), "
                     "updated_at=? WHERE id=?", (now, now, vid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_vacancy_publish", f"vacancy {vid} {channel}")
    return True, vid


def vacancy_set_state(vid, user, action):
    if not c.can(user, c.RM):
        return False, "forbidden"
    conn = get_db()
    try:
        v = get_vacancy(conn, vid)
        if not v:
            return False, "not_found"
        if action == "hold" and v["status"] in VAC_LIVE:
            new = "on_hold"
        elif action == "resume" and v["status"] == "on_hold":
            new = "published" if v["published_at"] else "open"
        elif action == "close" and v["status"] not in ("closed", "cancelled"):
            new = "closed"
        else:
            return False, "bad_state"
        conn.execute("UPDATE hrm_vacancies SET status=?, updated_at=? WHERE id=?", (new, utcnow(), vid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_vacancy_" + action, f"vacancy {vid}")
    return True, vid


def vacancy_pubs(conn, vid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_vacancy_pubs WHERE vacancy_id=? ORDER BY id", (vid,))]


def vacancy_act(vid, task_id, user, decision, reason, form):
    """One P1.2 step: 'plan' records local vs agency hiring; the hiring manager's
    'shortlist_review' needs at least one shortlisted application to approve."""
    conn = get_db()
    try:
        v = get_vacancy(conn, vid)
        if not v:
            return False, "not_found"
        t = next((t for t in c.wf_open_tasks(v["wf_instance_id"])[0] if t["id"] == task_id), None)
        if not t:
            return False, "not_found"
        if t["step_key"] == "shortlist_review" and decision == "approve" and not conn.execute(
                "SELECT 1 FROM hrm_applications WHERE vacancy_id=? AND shortlisted=1 AND status='active'",
                (vid,)).fetchone():
            return False, "no_shortlist"
    finally:
        conn.close()
    data = {"local_hiring": form.get("local_hiring")} if t["step_key"] == "plan" else None
    res = c.wf_act(v["wf_instance_id"], task_id, user, decision, reason, data)
    if not res["ok"]:
        return False, res["error"]
    c.audit(user, "hrm_rec_sourcing_act", f"vacancy {vid} {t['step_key']} {decision}")
    return True, vid


def consume_headcount(conn, vac_id, user, over_reason=None, dry_run=False, approver=None):
    """Spend ONE approved seat for an accepted offer (HR package consume_headcount):
    fills the vacancy (closes it when full) and rolls the requisition to
    partially_filled / filled. Past the approved establishment it is refused unless
    a holder of hrm_recruit_approve gives a written reason. Does not commit."""
    v = get_vacancy(conn, vac_id)
    if not v:
        return False, "not_found"
    r = conn.execute("SELECT * FROM hrm_requisitions WHERE id=?", (v["requisition_id"],)).fetchone() \
        if v["requisition_id"] else None
    vacs = [dict(x) for x in conn.execute("SELECT * FROM hrm_vacancies WHERE requisition_id=?",
                                          (r["id"],))] if r else [v]
    breaches = []
    if v["status"] == "cancelled":
        breaches.append("vacancy_cancelled")
    if (v["filled"] or 0) >= (v["openings"] or 0):
        breaches.append("vacancy_full")
    if r is not None and r["status"] not in RECRUITING:
        breaches.append("requisition_" + r["status"])
    hired = sum(x["filled"] or 0 for x in vacs)
    if r is not None and hired >= (r["headcount"] or 0):
        breaches.append("headcount_used")
    reason = c.text(over_reason, 500)
    if breaches:
        if not reason:
            return False, "over_establishment"
        if not c.can(approver or user, c.RA):      # approver: the RA holder whose written override this is
            c.audit(user, "hrm_rec_over_establishment_refused", f"vacancy {vac_id}: {','.join(breaches)}")
            return False, "over_establishment_forbidden"
    if dry_run:
        return True, breaches
    filled = (v["filled"] or 0) + 1
    st = "closed" if filled >= (v["openings"] or 0) and v["status"] not in ("closed", "cancelled") else v["status"]
    conn.execute("UPDATE hrm_vacancies SET filled=?, status=?, updated_at=? WHERE id=?", (filled, st, utcnow(), vac_id))
    if r is not None:
        if r["status"] in RECRUITING:
            conn.execute("UPDATE hrm_requisitions SET status=?, updated_at=? WHERE id=?",
                         ("filled" if hired + 1 >= (r["headcount"] or 0) else "partially_filled", utcnow(), r["id"]))
        if breaches:
            _event(conn, r["id"], "over_establishment", f"{','.join(breaches)} — {reason}", user)
        _event(conn, r["id"], "hired", f"{v['ref']} {filled}/{v['openings']}", user)
    if breaches:
        c.audit(user, "hrm_rec_over_establishment", f"vacancy {vac_id}: {','.join(breaches)} — {reason}")
    return True, breaches


def release_headcount(conn, vac_id, user, detail):
    """Give back the seat consume_headcount spent (the hire never joined): the vacancy it had closed
    receives again and the request goes back to recruiting. Does not commit."""
    v = get_vacancy(conn, vac_id)
    if not v or not v["filled"]:
        return
    r = conn.execute("SELECT * FROM hrm_requisitions WHERE id=?", (v["requisition_id"],)).fetchone() \
        if v["requisition_id"] else None
    back = v["status"] == "closed" and v["filled"] >= (v["openings"] or 0) and (
        r is None or r["status"] in RECRUITING + ("filled",))
    conn.execute("UPDATE hrm_vacancies SET filled=filled-1, status=?, updated_at=? WHERE id=?",
                 (("published" if v["published_at"] else "open") if back else v["status"], utcnow(), vac_id))
    if r is not None:
        if r["status"] in ("filled", "partially_filled"):
            left = conn.execute("SELECT SUM(filled) AS n FROM hrm_vacancies WHERE requisition_id=?", (r["id"],)).fetchone()["n"]
            conn.execute("UPDATE hrm_requisitions SET status=?, updated_at=? WHERE id=?",
                         ("partially_filled" if left else "open", utcnow(), r["id"]))
        _event(conn, r["id"], "seat_released", f"{v['ref']} · {detail}", user)


# ====================================================================== candidates
def left_company(conn, cand_id):
    """The employee file this hired candidate had, once that person has left (or never joined); else None."""
    r = conn.execute("SELECT e.id, e.employment_status, e.is_deleted FROM hrm_offers o JOIN prob_employees e "
                     "ON e.id=o.employee_id WHERE o.candidate_id=? ORDER BY o.id DESC LIMIT 1", (cand_id,)).fetchone()
    return r["id"] if r and (r["is_deleted"] or r["employment_status"] == "exited") else None


def find_duplicates(conn, email=None, mobile=None, nid=None, exclude_id=None):
    """Existing candidates sharing the email, mobile or national ID (a warning for
    email / mobile; the same ID is the same person and is refused)."""
    conds, p = [], []
    email = (email or "").strip().lower() or None
    mobile, nid = c.norm_mobile(mobile), c.norm_nid(nid)
    if email:
        conds.append("LOWER(email)=?")
        p.append(email)
    if mobile:
        conds.append("mobile=?")
        p.append(mobile)
    if nid and c.nid_hash(nid):
        conds.append("nid_hash=?")
        p.append(c.nid_hash(nid))
    if not conds:
        return []
    sql = "SELECT id, ref, full_name, status, email, mobile, nid_hash FROM hrm_candidates WHERE (" + " OR ".join(conds) + ")"
    if exclude_id:
        sql, p = sql + " AND id<>?", p + [exclude_id]
    out = []
    for r in conn.execute(sql, p).fetchall():
        d = dict(r)
        d["on_nid"] = bool(nid and d["nid_hash"] == c.nid_hash(nid))
        d["on_email"] = bool(email and (d["email"] or "").lower() == email)
        d["on_mobile"] = bool(mobile and d["mobile"] == mobile)
        d.pop("nid_hash")
        out.append(d)
    return out


def _cand_vals(form, user):
    try:
        exp = str(c.k.days(form.get("experience_years") or 0)) if form.get("experience_years") else None
    except (ArithmeticError, ValueError):      # decimal.InvalidOperation is an ArithmeticError: "3 years" was a 500
        raise ValueError("bad_number")
    sal = c.money_in(form.get("salary_expectation")) if c.can(user, c.AMOUNTS) else None
    birth = form.get("birth_date") or None
    if birth and not c.as_date(birth):
        raise ValueError("bad_date")
    return {
        "full_name": c.text(form.get("full_name"), 160), "name_ar": c.text(form.get("name_ar"), 160),
        "email": (c.text(form.get("email"), 160) or "").lower() or None, "mobile": c.norm_mobile(form.get("mobile")),
        "lang": form.get("lang") if form.get("lang") in ("ar", "en") else "ar",
        "nationality": c.text(form.get("nationality"), 60), "city": c.text(form.get("city"), 80),
        "birth_date": birth, "current_employer": c.text(form.get("current_employer"), 160),
        "current_title": c.text(form.get("current_title"), 160), "experience_years": exp,
        "education": c.text(form.get("education"), 300), "notice_days": c.int_in(form.get("notice_days"), 0, 365),
        "salary_expectation": sal, "source": c.text(form.get("source"), 40) or "direct",
    }


def _match_birth(vals, nid, typed, birth_was=None):
    """The birth date inside an Egyptian national ID: filled in when nobody gave one, refused when they
    disagree. Error code or None; the ID is never in a message."""
    said, birth = pii.nid_birth(nid), str(c.as_date(vals.get("birth_date") or birth_was) or "")
    if typed and said == "":
        return "nid_date"
    if said and birth and birth != said:
        return "nid_birth"
    if said and not birth:
        vals["birth_date"] = said
    return None


def create_candidate(form, user, conn=None):
    """(ok, id | error, duplicates). A shared email / mobile only warns: the form is
    shown again with the matches until 'create anyway' is ticked. The same national
    ID is never a second file."""
    own = conn is None
    conn = conn or get_db()
    try:
        try:
            vals = _cand_vals(form, user)
        except ValueError as e:
            return False, str(e), []
        if not vals["full_name"]:
            return False, "name_required", []
        nid = c.norm_nid(form.get("national_id"))
        if form.get("national_id") and not nid:
            return False, "bad_nid", []
        if nid and not c.nid_hash(nid):
            return False, "nid_key_missing", []
        err = _match_birth(vals, nid, True)
        if err:
            return False, err, []
        dups = find_duplicates(conn, vals["email"], vals["mobile"], nid)
        if any(d["on_nid"] for d in dups):
            return False, "duplicate_nid", dups
        if dups and not form.get("confirm_new"):
            return False, "possible_duplicate", dups
        now = utcnow()
        vals.update({"nid_hash": c.nid_hash(nid), "nid_last4": nid[-4:] if nid else None, "national_id_enc": pii.enc(nid),
                     "consent_at": now if form.get("consent") else None, "status": "active",
                     "created_by": user.get("username"), "created_at": now, "updated_at": now})
        # lane J: a former employee keeps the exit's rehire flag; 'blacklisted' blocks the file at once
        from app.hrm.recruit.extras_j import former_employee_by_nid, rehire_flag
        fe = former_employee_by_nid(conn, form.get("national_id")) if nid else None
        if fe:
            vals["former_employee_id"] = fe
            rh = rehire_flag(conn, vals) or {}
            if rh.get("rehire_status") == "blacklisted":
                vals.update(status="blacklisted", blacklist_reason=f"former employee, exit {rh.get('reference')}")
        cols = ",".join(vals)
        cid = conn.execute(f"INSERT INTO hrm_candidates ({cols}) VALUES ({','.join('?' * len(vals))})",
                           tuple(vals.values())).lastrowid
        _ref(conn, "hrm_candidates", "CAN", cid)
        if own:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if own:
            conn.close()
    c.audit(user, "hrm_rec_candidate_create", f"candidate {cid}")       # never the ID or birth date
    return True, cid, dups


def update_candidate(cid, form, user):
    conn = get_db()
    try:
        was = conn.execute("SELECT id, birth_date, national_id_enc FROM hrm_candidates WHERE id=?", (cid,)).fetchone()
        if not was:
            return False, "not_found"
        try:
            vals = _cand_vals(form, user)
        except ValueError as e:
            return False, str(e)
        if not vals["full_name"]:
            return False, "name_required"
        if not c.can(user, c.AMOUNTS):
            vals.pop("salary_expectation")
        if not c.can(user, c.SENSITIVE):
            vals.pop("birth_date")
        nid = c.norm_nid(form.get("national_id")) if form.get("national_id") else None
        if form.get("national_id") and not nid:
            return False, "bad_nid"
        if nid and not c.nid_hash(nid):
            return False, "nid_key_missing"
        if nid:
            if any(d["on_nid"] for d in find_duplicates(conn, nid=nid, exclude_id=cid)):
                return False, "duplicate_nid"
            vals.update({"nid_hash": c.nid_hash(nid), "nid_last4": nid[-4:], "national_id_enc": pii.enc(nid)})
        if nid or ("birth_date" in vals and (vals["birth_date"] or None) != (was["birth_date"] or None)):
            err = _match_birth(vals, nid or pii.dec(was["national_id_enc"]), bool(nid),
                               None if "birth_date" in vals else was["birth_date"])
            if err:
                return False, err
        sets = ", ".join(f"{k}=?" for k in vals)
        conn.execute(f"UPDATE hrm_candidates SET {sets}, updated_at=? WHERE id=?", tuple(vals.values()) + (utcnow(), cid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_candidate_update", f"candidate {cid}")
    return True, cid


def candidate_set_status(cid, user, status, reason=None):
    if status not in ("active", "archived", "blacklisted"):
        return False, "bad_state"
    if status == "blacklisted" and not c.text(reason):
        return False, "reason_required"
    conn = get_db()
    try:
        k = get_candidate(conn, cid)
        former = left_company(conn, cid) if k and k["status"] == "hired" else None
        if not k or k["status"] == "hired" and not former:
            return False, "bad_state"                  # still employed here
        n = conn.execute("UPDATE hrm_candidates SET status=?, blacklist_reason=?, former_employee_id=COALESCE(?, "
                         "former_employee_id), updated_at=? WHERE id=? AND status=?",
                         (status, c.text(reason) if status == "blacklisted" else None, former, utcnow(), cid,
                          k["status"])).rowcount
        conn.commit()
    finally:
        conn.close()
    if not n:
        return False, "bad_state"
    c.audit(user, "hrm_rec_candidate_status", f"candidate {cid}: {k['status']} -> {status}")
    return True, cid


def get_candidate(conn, cid):
    r = conn.execute("SELECT * FROM hrm_candidates WHERE id=?", (cid,)).fetchone()
    return dict(r) if r else None


def list_candidates(conn, q=None, status=None, source=None):
    sql, p = "SELECT * FROM hrm_candidates WHERE 1=1 ", []
    if status:
        sql, p = sql + "AND status=? ", p + [status]
    if source:
        sql, p = sql + "AND source=? ", p + [source]
    if q:
        like = f"%{q.strip().lower()}%"
        sql += "AND (LOWER(full_name) LIKE ? OR LOWER(COALESCE(name_ar,'')) LIKE ? OR LOWER(COALESCE(email,'')) LIKE ? " \
               "OR COALESCE(mobile,'') LIKE ? OR LOWER(COALESCE(ref,'')) LIKE ?) "
        p += [like, like, like, like, like]
    return [dict(r) for r in conn.execute(sql + "ORDER BY id DESC LIMIT 500", p)]


def eligibility(conn, cand, on=None):
    """Derived verdict only (the birth date never leaves the candidate file):
    age on the date, the minimum-age rule and whether HR confirmed it."""
    on = on or c.today()
    min_age = c.int_in(c.setting(conn, "rec_min_age_years", "18"), 0, 99, 18)
    age = c.age_on(cand.get("birth_date"), on)
    return {"age": age, "min_age": min_age, "min_age_confirmed": c.setting(conn, "rec_min_age_confirmed") == "1",
            "meets_min_age": None if age is None else age >= min_age,
            "blacklisted": cand.get("status") == "blacklisted"}


def add_doc(cid, form, user):
    t = form.get("doc_type") if form.get("doc_type") in DOC_TYPES else "other"
    title = c.text(form.get("title"), 160)
    if not title:
        return False, "title_required"
    conn = get_db()
    try:
        conn.execute("INSERT INTO hrm_cand_docs (candidate_id, doc_type, title, received_on, note, by_user, created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (cid, t, title, c.today().isoformat(), c.text(form.get("note")),
                                                user.get("username"), utcnow()))
        conn.commit()
    finally:
        conn.close()
    return True, cid


def add_skill(cid, form, user):
    comp, lvl = c.int_in(form.get("competency_id")), c.int_in(form.get("level"), 1, 5)
    if not comp or not lvl:
        return False, "bad_skill"
    conn = get_db()
    try:
        conn.execute("DELETE FROM hrm_cand_skills WHERE candidate_id=? AND competency_id=?", (cid, comp))
        conn.execute("INSERT INTO hrm_cand_skills (candidate_id, competency_id, level, created_at) VALUES (?,?,?,?)",
                     (cid, comp, lvl, utcnow()))
        conn.commit()
    finally:
        conn.close()
    return True, cid


def candidate_extras(conn, cid):
    return {
        "docs": [dict(r) for r in conn.execute("SELECT * FROM hrm_cand_docs WHERE candidate_id=? ORDER BY id", (cid,))],
        "skills": [dict(r) for r in conn.execute(
            "SELECT s.*, k.name_en, k.name_ar, k.name_tr FROM hrm_cand_skills s JOIN hrm_competencies k "
            "ON k.id=s.competency_id WHERE s.candidate_id=? ORDER BY k.name_en", (cid,))],
        "pools": [dict(r) for r in conn.execute(
            "SELECT p.* FROM hrm_pool_members m JOIN hrm_pools p ON p.id=m.pool_id WHERE m.candidate_id=?", (cid,))],
        "referrals": [dict(r) for r in conn.execute(
            "SELECT f.*, e.employee_name FROM hrm_referrals f LEFT JOIN prob_employees e ON e.id=f.referrer_employee_id "
            "WHERE f.candidate_id=?", (cid,))],
        "applications": [dict(r) for r in conn.execute(
            "SELECT a.*, v.title_en, v.ref AS vac_ref FROM hrm_applications a JOIN hrm_vacancies v ON v.id=a.vacancy_id "
            "WHERE a.candidate_id=? ORDER BY a.id DESC", (cid,))],
    }


# ===================================================================== talent pools
def pools(conn):
    return [dict(r) for r in conn.execute(
        "SELECT p.*, (SELECT COUNT(*) FROM hrm_pool_members m WHERE m.pool_id=p.id) AS members "
        "FROM hrm_pools p ORDER BY p.active DESC, p.name")]


def tags_in(raw):
    """',a,b,' from free text (comma / Arabic comma separated): lower case, at most 10 tags of 30 chars."""
    out = []
    for t in str(raw or "").replace("،", ",").split(","):
        t = " ".join(t.split()).lower()[:30]
        if t and t not in out:
            out.append(t)
    return ("," + ",".join(out[:10]) + ",") if out else None


def tag_list(v):
    return [t for t in (v or "").split(",") if t]


def pool_members(conn, pid=None, q=None, tag=None):
    """Members of one pool, or (pid None) a search across every pool: name / Arabic name / ref / email /
    mobile / tag contains q; `tag` is an exact tag."""
    sql, p = ("SELECT m.*, k.full_name, k.name_ar, k.ref, k.status, p.name AS pool_name FROM hrm_pool_members m "
              "JOIN hrm_candidates k ON k.id=m.candidate_id JOIN hrm_pools p ON p.id=m.pool_id WHERE 1=1 "), []
    if pid:
        sql, p = sql + "AND m.pool_id=? ", [pid]
    if q:
        like = f"%{q.strip().lower()[:80]}%"
        sql += ("AND (LOWER(k.full_name) LIKE ? OR LOWER(COALESCE(k.name_ar,'')) LIKE ? OR LOWER(COALESCE(k.ref,'')) "
                "LIKE ? OR LOWER(COALESCE(k.email,'')) LIKE ? OR COALESCE(k.mobile,'') LIKE ? OR COALESCE(m.tags,'') LIKE ?) ")
        p += [like] * 6
    if tag:
        sql, p = sql + "AND m.tags LIKE ? ", p + [f"%,{tag.strip().lower()[:30]},%"]
    rows = [dict(r) for r in conn.execute(sql + "ORDER BY k.full_name LIMIT 500", p)]
    for r in rows:
        r["tag_list"] = tag_list(r.get("tags"))
    return rows


def pool_tags(conn):
    """Every tag in use, most used first (the filter chips)."""
    n = {}
    for r in conn.execute("SELECT tags FROM hrm_pool_members WHERE tags IS NOT NULL"):
        for t in tag_list(r["tags"]):
            n[t] = n.get(t, 0) + 1
    return sorted(n, key=lambda t: (-n[t], t))[:40]


def pool_set_tags(pid, mid, raw, user):
    conn = get_db()
    try:
        n = conn.execute("UPDATE hrm_pool_members SET tags=? WHERE id=? AND pool_id=?", (tags_in(raw), mid, pid)).rowcount
        conn.commit()
    finally:
        conn.close()
    return (True, pid) if n else (False, "not_found")


def pool_reengage(pid, mid, vac_id, user):
    """Call a pool member back for an open vacancy: a new application on the normal pipeline entry guard
    (create_application: vacancy live, not blacklisted / under age / already in it). The hiring manager
    is told. Returns (ok, application id | error)."""
    conn = get_db()
    try:
        m = conn.execute("SELECT candidate_id FROM hrm_pool_members WHERE id=? AND pool_id=?", (mid, pid)).fetchone()
    finally:
        conn.close()
    if not m:
        return False, "not_found"
    from . import pipeline as pl
    ok, aid = pl.create_application(m["candidate_id"], vac_id, user, source="talent_pool")
    if not ok:
        return ok, aid
    conn = get_db()
    try:
        a = pl.get_application(conn, aid)
        hm = c.user_row(conn, a.get("requester_user_id"))
        if hm and hm["id"] != user["id"]:
            c.bell(conn, [hm["username"]], "Candidate called back from a talent pool",
                   f"{a['full_name']} · {a['title_en']}", f"/hr/recruit/applications/{aid}", ext_key=f"hrm:rec:reeng:{aid}")
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_pool_reengage", f"pool {pid} member {mid} -> application {aid}")
    return True, aid


def pool_save(form, user):
    name = c.text(form.get("name"), 120)
    if not name:
        return False, "name_required"
    conn = get_db()
    try:
        if conn.execute("SELECT id FROM hrm_pools WHERE LOWER(name)=LOWER(?)", (name,)).fetchone():
            return False, "duplicate"
        pid = conn.execute("INSERT INTO hrm_pools (code, name, category, active, created_at) VALUES (?,?,?,1,?)",
                           (c.text(form.get("code"), 30), name, c.text(form.get("category"), 60), utcnow())).lastrowid
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_pool_create", name)
    return True, pid


def pool_add(pid, cid, user, consent_expiry=None, tags=None):
    if consent_expiry and not c.as_date(consent_expiry):
        return False, "bad_date"
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM hrm_pools WHERE id=?", (pid,)).fetchone() or not get_candidate(conn, cid):
            return False, "not_found"
        if conn.execute("SELECT id FROM hrm_pool_members WHERE pool_id=? AND candidate_id=?", (pid, cid)).fetchone():
            return False, "duplicate"
        conn.execute("INSERT INTO hrm_pool_members (pool_id, candidate_id, consent_expiry, added_by, created_at, tags) "
                     "VALUES (?,?,?,?,?,?)", (pid, cid, consent_expiry or None, user.get("username"), utcnow(),
                                              tags_in(tags)))
        conn.commit()
    finally:
        conn.close()
    return True, pid


def pool_remove(pid, mid, user):
    conn = get_db()
    try:
        conn.execute("DELETE FROM hrm_pool_members WHERE id=? AND pool_id=?", (mid, pid))
        conn.commit()
    finally:
        conn.close()
    return True, pid


# ===================================================================== agencies
def agencies(conn):
    return [dict(r) for r in conn.execute(
        "SELECT a.*, (SELECT COUNT(*) FROM hrm_agency_subs s WHERE s.agency_id=a.id) AS subs "
        "FROM hrm_agencies a ORDER BY a.active DESC, a.name")]


def agency_save(form, user):
    name = c.text(form.get("name"), 160)
    if not name:
        return False, "name_required"
    try:
        fee = str(c.k.money(form.get("fee_pct"))) if form.get("fee_pct") else None
    except Exception:
        return False, "bad_amount"
    if fee and not (0 <= c.k.money(fee) <= 100):
        return False, "bad_amount"
    conn = get_db()
    try:
        aid = conn.execute("INSERT INTO hrm_agencies (name, contact, email, fee_pct, guarantee_days, active, created_at) "
                           "VALUES (?,?,?,?,?,1,?)", (name, c.text(form.get("contact"), 160),
                                                      c.text(form.get("email"), 160), fee,
                                                      c.int_in(form.get("guarantee_days"), 0, 3650), utcnow())).lastrowid
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_agency_create", name)
    return True, aid


def agency_subs(conn):
    return [dict(r) for r in conn.execute(
        "SELECT s.*, a.name AS agency, k.full_name, k.ref AS cand_ref, v.ref AS vac_ref, v.title_en "
        "FROM hrm_agency_subs s JOIN hrm_agencies a ON a.id=s.agency_id JOIN hrm_candidates k ON k.id=s.candidate_id "
        "LEFT JOIN hrm_vacancies v ON v.id=s.vacancy_id ORDER BY s.id DESC LIMIT 300")]


def agency_submit(aid, form, user):
    """The agency's shortlist (P1.2 non-local path): candidate (duplicate-checked)
    + an application on the vacancy, tagged with the agency."""
    from . import pipeline
    vid = c.int_in(form.get("vacancy_id"))
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM hrm_agencies WHERE id=? AND active=1", (aid,)).fetchone():
            return False, "not_found", []
        cid = c.int_in(form.get("candidate_id"))
        dups = []
        if not cid:
            f = dict(form)
            f["source"] = "agency"
            ok, cid, dups = create_candidate(f, user, conn)
            if not ok:
                conn.rollback()
                return False, cid, dups
        sub_id = conn.execute("INSERT INTO hrm_agency_subs (agency_id, candidate_id, vacancy_id, created_at) "
                              "VALUES (?,?,?,?)", (aid, cid, vid, utcnow())).lastrowid
        conn.commit()
    finally:
        conn.close()
    if vid:
        ok, app_id = pipeline.create_application(cid, vid, user, source="agency")
        if ok:
            conn = get_db()
            try:
                conn.execute("UPDATE hrm_agency_subs SET application_id=? WHERE id=?", (app_id, sub_id))
                conn.commit()
            finally:
                conn.close()
        else:
            return False, app_id, []
    return True, cid, dups


# ===================================================================== referrals
def referrals(conn):
    return [dict(r) for r in conn.execute(
        "SELECT f.*, e.employee_name AS referrer, e.employee_code, k.full_name, k.ref AS cand_ref, v.ref AS vac_ref "
        "FROM hrm_referrals f LEFT JOIN prob_employees e ON e.id=f.referrer_employee_id "
        "JOIN hrm_candidates k ON k.id=f.candidate_id LEFT JOIN hrm_vacancies v ON v.id=f.vacancy_id "
        "ORDER BY f.id DESC LIMIT 300")]


def referral_save(form, user):
    cid, emp = c.int_in(form.get("candidate_id")), c.int_in(form.get("referrer_employee_id"))
    if not cid or not emp:
        return False, "referral_fields"
    try:
        bonus = c.money_in(form.get("bonus")) if c.can(user, c.AMOUNTS) else None
    except ValueError:
        return False, "bad_amount"
    conn = get_db()
    try:
        if not get_candidate(conn, cid) or not conn.execute("SELECT id FROM prob_employees WHERE id=?", (emp,)).fetchone():
            return False, "not_found"
        now = utcnow()
        fid = conn.execute("INSERT INTO hrm_referrals (referrer_employee_id, candidate_id, vacancy_id, status, bonus, "
                           "payment_status, note, created_by, created_at, updated_at) VALUES (?,?,?,'submitted',?,?,?,?,?,?)",
                           (emp, cid, c.int_in(form.get("vacancy_id")), bonus,
                            "pending" if bonus else "not_applicable", c.text(form.get("note")),
                            user.get("username"), now, now)).lastrowid
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_referral_create", f"referral {fid}")
    return True, fid


def referral_status(fid, user, status, payment=None):
    if status not in REFERRAL_STATUSES or (payment and payment not in PAYMENT_STATUSES):
        return False, "bad_state"
    if payment and not c.can(user, c.AMOUNTS):
        payment = None
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_referrals SET status=?, payment_status=COALESCE(?, payment_status), updated_at=? "
                     "WHERE id=?", (status, payment, utcnow(), fid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_referral_status", f"referral {fid} -> {status}")
    return True, fid


# ============================================================ competencies / jobs / JD
def competencies(conn, active_only=False):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_competencies " + ("WHERE active=1 " if active_only else "")
                                          + "ORDER BY category, name_en")]


def competency_save(form, user, row_id=None):
    name = c.text(form.get("name_en"), 120)
    if not name:
        return False, "name_required"
    cat = form.get("category") if form.get("category") in COMP_CATEGORIES else "technical"
    conn = get_db()
    try:
        dup = conn.execute("SELECT id FROM hrm_competencies WHERE LOWER(name_en)=LOWER(?)", (name,)).fetchone()
        if dup and dup["id"] != row_id:
            return False, "duplicate"
        vals = (c.text(form.get("code"), 30), name, c.text(form.get("name_ar"), 120), c.text(form.get("name_tr"), 120),
                cat, 0 if form.get("active") == "0" else 1)
        if row_id:
            conn.execute("UPDATE hrm_competencies SET code=?, name_en=?, name_ar=?, name_tr=?, category=?, active=? "
                         "WHERE id=?", vals + (row_id,))
        else:
            row_id = conn.execute("INSERT INTO hrm_competencies (code, name_en, name_ar, name_tr, category, active, "
                                  "created_at) VALUES (?,?,?,?,?,?,?)", vals + (utcnow(),)).lastrowid
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_competency_save", name)
    return True, row_id


def jobs(conn):
    rows = [dict(r) for r in conn.execute(
        "SELECT j.*, d.name_en AS dept_name FROM hrm_jobs j LEFT JOIN hrm_departments d ON d.id=j.department_id "
        "ORDER BY j.active DESC, j.name_en")]
    jd = {}
    for r in conn.execute("SELECT job_id, status, version FROM hrm_jobs_jd ORDER BY version"):
        jd.setdefault(r["job_id"], []).append(dict(r))
    for r in rows:
        vs = jd.get(r["id"], [])
        act = next((v for v in vs if v["status"] == "active"), None)
        r["jd_active"] = act["version"] if act else None
        r["jd_versions"] = len(vs)
    return rows


def job_create(form, user):
    """A job for the catalogue (hrm_jobs is the one job list the org settings share),
    with its first JD version in draft."""
    name = c.text(form.get("name_en"), 120)
    if not name:
        return False, "name_required"
    conn = get_db()
    try:
        if conn.execute("SELECT id FROM hrm_jobs WHERE LOWER(TRIM(name_en))=LOWER(?)", (name,)).fetchone():
            return False, "duplicate"
        now = utcnow()
        jid = conn.execute("INSERT INTO hrm_jobs (code, name_en, name_ar, name_tr, department_id, active, created_at, "
                           "updated_at) VALUES (?,?,?,?,?,1,?,?)",
                           (c.text(form.get("code"), 30), name, c.text(form.get("name_ar"), 120),
                            c.text(form.get("name_tr"), 120), c.int_in(form.get("department_id")), now, now)).lastrowid
        conn.execute("INSERT INTO hrm_jobs_jd (job_id, version, status, created_by, created_at, updated_at) "
                     "VALUES (?,1,'draft',?,?,?)", (jid, user.get("username"), now, now))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_job_create", name)
    return True, jid


def job_detail(conn, jid):
    j = conn.execute("SELECT j.*, d.name_en AS dept_name FROM hrm_jobs j LEFT JOIN hrm_departments d "
                     "ON d.id=j.department_id WHERE j.id=?", (jid,)).fetchone()
    if not j:
        return None
    j = dict(j)
    j["versions"] = [dict(r) for r in conn.execute("SELECT * FROM hrm_jobs_jd WHERE job_id=? ORDER BY version DESC",
                                                   (jid,))]
    for v in j["versions"]:
        v["skills"] = [dict(r) for r in conn.execute(
            "SELECT s.*, k.name_en, k.name_ar, k.name_tr FROM hrm_jd_skills s JOIN hrm_competencies k "
            "ON k.id=s.competency_id WHERE s.jd_id=? ORDER BY k.name_en", (v["id"],))]
    return j


JD_FIELDS = ("purpose", "responsibilities", "education", "experience_years", "kpis", "working_conditions",
             "effective_from", "change_summary")


def jd_save(jd_id, form, user):
    conn = get_db()
    try:
        v = conn.execute("SELECT * FROM hrm_jobs_jd WHERE id=?", (jd_id,)).fetchone()
        if not v:
            return False, "not_found", None
        if v["status"] != "draft":
            return False, "jd_locked", v["job_id"]      # an active / retired version is never edited
        if form.get("effective_from") and not c.as_date(form.get("effective_from")):
            return False, "bad_date", v["job_id"]
        vals = [c.text(form.get(f), 4000) for f in JD_FIELDS]
        conn.execute("UPDATE hrm_jobs_jd SET " + ", ".join(f"{f}=?" for f in JD_FIELDS) + ", updated_at=? WHERE id=?",
                     vals + [utcnow(), jd_id])
        conn.commit()
        return True, jd_id, v["job_id"]
    finally:
        conn.close()


def jd_activate(jd_id, user):
    conn = get_db()
    try:
        v = conn.execute("SELECT * FROM hrm_jobs_jd WHERE id=?", (jd_id,)).fetchone()
        if not v or v["status"] != "draft":
            return False, "bad_state", v["job_id"] if v else None
        conn.execute("UPDATE hrm_jobs_jd SET status='retired', updated_at=? WHERE job_id=? AND status='active'",
                     (utcnow(), v["job_id"]))
        conn.execute("UPDATE hrm_jobs_jd SET status='active', effective_from=COALESCE(effective_from, ?), updated_at=? "
                     "WHERE id=?", (c.today().isoformat(), utcnow(), jd_id))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_jd_activate", f"jd {jd_id}")
    return True, jd_id, v["job_id"]


def jd_new_version(job_id, user):
    """A new draft cloned from the newest version (and its required skills)."""
    conn = get_db()
    try:
        cur = conn.execute("SELECT * FROM hrm_jobs_jd WHERE job_id=? ORDER BY version DESC LIMIT 1", (job_id,)).fetchone()
        if not cur:
            return False, "not_found"
        if cur["status"] == "draft":
            return False, "draft_exists"
        now = utcnow()
        nid = conn.execute("INSERT INTO hrm_jobs_jd (job_id, version, status, " + ", ".join(JD_FIELDS[:-2]) +
                           ", created_by, created_at, updated_at) VALUES (?,?,'draft'," + "?," * 6 + "?,?,?)",
                           (job_id, cur["version"] + 1, *[cur[f] for f in JD_FIELDS[:-2]],
                            user.get("username"), now, now)).lastrowid
        for s in conn.execute("SELECT * FROM hrm_jd_skills WHERE jd_id=?", (cur["id"],)).fetchall():
            conn.execute("INSERT INTO hrm_jd_skills (jd_id, competency_id, requirement, min_level, weight) "
                         "VALUES (?,?,?,?,?)", (nid, s["competency_id"], s["requirement"], s["min_level"], s["weight"]))
        conn.commit()
    finally:
        conn.close()
    return True, nid


def jd_add_skill(jd_id, form, user):
    comp = c.int_in(form.get("competency_id"))
    req = form.get("requirement") if form.get("requirement") in JD_REQUIREMENTS else "mandatory"
    lvl, w = c.int_in(form.get("min_level"), 1, 5, 1), c.int_in(form.get("weight"), 1, 10, 1)
    conn = get_db()
    try:
        v = conn.execute("SELECT * FROM hrm_jobs_jd WHERE id=?", (jd_id,)).fetchone()
        if not v or not comp:
            return False, "not_found", None
        if v["status"] != "draft":
            return False, "jd_locked", v["job_id"]
        conn.execute("DELETE FROM hrm_jd_skills WHERE jd_id=? AND competency_id=?", (jd_id, comp))
        conn.execute("INSERT INTO hrm_jd_skills (jd_id, competency_id, requirement, min_level, weight) VALUES (?,?,?,?,?)",
                     (jd_id, comp, req, lvl, w))
        conn.commit()
        return True, jd_id, v["job_id"]
    finally:
        conn.close()


def jd_remove_skill(skill_id, user):
    conn = get_db()
    try:
        s = conn.execute("SELECT s.id, v.status, v.job_id FROM hrm_jd_skills s JOIN hrm_jobs_jd v ON v.id=s.jd_id "
                         "WHERE s.id=?", (skill_id,)).fetchone()
        if not s:
            return False, "not_found", None
        if s["status"] != "draft":
            return False, "jd_locked", s["job_id"]
        conn.execute("DELETE FROM hrm_jd_skills WHERE id=?", (skill_id,))
        conn.commit()
        return True, skill_id, s["job_id"]
    finally:
        conn.close()


# ===================================================================== question bank
def questions(conn, competency_id=None, category=None):
    sql, p = ("SELECT q.*, k.name_en AS comp_name FROM hrm_questions q LEFT JOIN hrm_competencies k "
              "ON k.id=q.competency_id WHERE 1=1 "), []
    if competency_id:
        sql, p = sql + "AND q.competency_id=? ", p + [competency_id]
    if category:
        sql, p = sql + "AND q.category=? ", p + [category]
    return [dict(r) for r in conn.execute(sql + "ORDER BY q.active DESC, q.category, q.id DESC", p)]


def question_save(form, user):
    q = c.text(form.get("question"), 1000)
    if not q:
        return False, "question_required"
    conn = get_db()
    try:
        qid = conn.execute("INSERT INTO hrm_questions (competency_id, category, question, language, positive, warning, "
                           "version, approved_by, active, created_by, created_at) VALUES (?,?,?,?,?,?,1,?,1,?,?)",
                           (c.int_in(form.get("competency_id")), c.text(form.get("category"), 60), q,
                            form.get("language") if form.get("language") in ("en", "ar", "tr") else "en",
                            c.text(form.get("positive"), 1000), c.text(form.get("warning"), 1000),
                            user.get("username") if c.can(user, c.RA) else None, user.get("username"),
                            utcnow())).lastrowid
        conn.commit()
    finally:
        conn.close()
    return True, qid


def question_toggle(qid, user):
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_questions SET active=1-COALESCE(active,1) WHERE id=?", (qid,))
        conn.commit()
    finally:
        conn.close()
    return True, qid
