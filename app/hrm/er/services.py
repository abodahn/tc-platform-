"""HR lane G — employee-relations cases with due process (ported from the HR package's
employee_relations service, rebuilt on the platform's workflow engine).

  case types   grievance / disciplinary / investigation / general (an appeal lives on its case)
  workflow     p8_er_case:   investigate (ER) -> decide (HR Manager); send back = more investigation
               p8_er_appeal: appeal_review (HR Manager or Factory Manager, never anyone who touched the case)
  due process  notified (allegation, response window, hearing) -> responded (statement / refused /
               no-show) -> hearing -> decision -> acknowledged. No decision against the worker before
               they were told and heard; the investigator is not the judge (written waiver, disclosed
               in the letter); the appeal is heard by someone uninvolved (no waiver).
  sanctions    the Egyptian labour-law ladder is a hrm_settings list, BLOCKED until Legal confirms;
               a deduction or suspension in days cannot be decided before that, and its days go to
               payroll's penalty ledger (maker-checker) only once the decision is final.
  afterwards   a final dismissal referral rings HR to open the exit; a held-back increment or bonus
               carries the decider's end date and warns whoever raises that person's pay.

Every service returns an error code (an i18n key 'hrm.er.err.*' or a short code) or None.
The worker sees their own case only, without internal notes, evidence or the recorders' names.
"""
import json
from datetime import date, datetime, timedelta

from app.db import get_db, utcnow
from app.hrm import files as F
from app.hrm import workflow as wf
from app.hrm.contracts import days as _days
from app.hrm.core import services as S
from app.hrm.payroll import bell as B
from app.security import user_has_permission

CASE_TYPES = ("grievance", "disciplinary", "investigation", "general")
SEVERITIES = ("low", "medium", "high", "critical")
STATUSES = ("open", "awaiting_response", "under_investigation", "pending_decision", "decided", "appealed",
            "closed")
STAGES = ("notified", "hearing_scheduled", "responded", "hearing", "acknowledged")
RESPONSE_KINDS = ("statement", "refused", "no_show")
ACK_KINDS = ("acknowledged", "refused_to_sign")
EVIDENCE_KINDS = ("document", "statement", "observation")
# every sanction a ladder may name; the ones that carry days become payroll penalty days
SANCTIONS = ("caution", "written_warning", "deduction", "increment_postponed", "bonus_withheld", "suspension",
             "dismissal_referral")
DAY_OUTCOMES = ("deduction", "suspension")
HOLD_OUTCOMES = ("increment_postponed", "bonus_withheld")     # these carry an end date
GRIEVANCE_OUTCOMES = ("grievance_upheld", "grievance_not_upheld", "resolved")
APPEAL_OUTCOMES = ("upheld", "partly_upheld", "dismissed")
VIEW = ("hrm_er_view", "hrm_er_manage", "hrm_er_approve")
P_CASE, P_APPEAL = "p8_er_case", "p8_er_appeal"


def today():
    return S.today()


def _now_local():
    from app.timefmt import now_local
    return now_local().replace(tzinfo=None)


def _setting(st, key, default=""):
    return (st.get(key) or default).strip()


def rules():
    """The ER settings, with the parsed numbers (None = not set)."""
    st = wf._settings()
    num = lambda k: int(_setting(st, k)) if _setting(st, k).isdigit() else None     # noqa: E731
    ladder = [c for c in _setting(st, "er.sanction_ladder").split(",") if c.strip() in SANCTIONS]
    return {"notice_days": num("er.notice_days"), "response_days": num("er.response_days"),
            "appeal_days": num("er.appeal_days"), "max_days": num("er.max_deduction_days"),
            "ladder": [c.strip() for c in ladder], "status": _setting(st, "er.rules_status", "blocked"),
            "effective_from": _setting(st, "er.rules_effective_from"),
            "confirmed_by": _setting(st, "er.rules_confirmed_by")}


def rules_in_force(r=None):
    r = r or rules()
    return r["status"] == "confirmed" and (not r["effective_from"] or r["effective_from"] <= today().isoformat())


def days_blocked(r=None):
    """No outcome in days before HR / Legal confirmed the rules and a limit on the days: the worker would
    be told a number that payroll can never take."""
    r = r or rules()
    return not (rules_in_force(r) and r["max_days"])


# ---- who may see what -----------------------------------------------------------------------
def _case(conn, cid):
    r = conn.execute("SELECT * FROM hrm_er_cases WHERE id=?", (cid,)).fetchone()
    return dict(r) if r else None


def _in_scope(conn, user, emp_id):
    sql, args = S.dept_scope_sql(user, "e")
    return bool(conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + args).fetchone())


def _claims(conn, uid):
    """Employee ids a user is (HR-verified link) or claims to be (self-typed users.employee_id, as
    workflow._blocked): a claim never grants access, but it always removes handler rights."""
    ids = {wf._employee_of_user(conn, uid)}
    ids |= {r["id"] for r in conn.execute("SELECT e.id FROM prob_employees e JOIN users u ON "
                                          "u.employee_id=e.employee_code WHERE u.id=?", (uid,))}
    return ids - {None}


def subject_sees(conn, case):
    """The worker sees a case about them only once they were notified (or it is their own complaint),
    so a quiet investigation does not tip its subject off."""
    return own_complaint(case) or due_process(conn, case)["notified"]


def _step_holder(conn, user, case, acting=None):
    """Whoever an open step of a highly confidential case was given to (e.g. the factory manager for a case about
    the only HR manager), or who decided it. An investigation only when it left its own desk: that desk alone
    does not open such a case. `acting` = the step being acted on right now (act() has already marked it done)."""
    if user["id"] in (case["decided_by"], case["appeal_decided_by"]):
        return True
    for t in _open_tasks(conn, case["wf_instance_id"]) + _open_tasks(conn, case["appeal_wf_instance_id"]) \
            + ([acting] if acting else []):
        inst = wf._load(conn, t["instance_id"])
        bar = wf._bar(conn, inst, t["kind"], t["step_key"], t["assignee_user_id"])
        if (t["kind"] == "decision" or "role:" + (t["assignee_role"] or "") != t["assignee_scope"]) \
                and user["id"] not in bar and wf._may_act(conn, dict(t, process_key=inst["process_key"]), user, bar)[0]:
            return True
    return False


def level(conn, user, case, acting=None):
    """'handler' (ER view, in scope, cleared for the confidentiality) / 'self' (the subject) / None."""
    if not case or not user:
        return None
    if S.my_employee_id(user, conn) == case["employee_id"]:
        return "self" if subject_sees(conn, case) else None     # nobody handles a case about themselves
    if case["employee_id"] in _claims(conn, user["id"]):
        return None
    if (user_has_permission(user, VIEW) and _in_scope(conn, user, case["employee_id"])
            and (case["confidentiality"] != "highly_confidential" or user_has_permission(user, "hrm_sensitive_view")
                 or _step_holder(conn, user, case, acting))):
        return "handler"
    return None


def can_manage(user):
    return user_has_permission(user, "hrm_er_manage")


def _audit(conn, user, action, case):
    S.audit(conn, user, action, case["ref"])          # the allegation / statement text is never audited


def _emp_user(conn, emp_id):
    return B.user_of_employee(conn, emp_id)


def _bell_employee(conn, case, key, title, msg):
    B.to_users(conn, [_emp_user(conn, case["employee_id"])], f"hrm:er:{case['id']}:{key}", title, msg,
               f"/hr/me/cases/{case['id']}")


def _subject_accounts(conn, emp_id):
    """Every account that is, or claims to be, this employee."""
    return {r["username"] for r in conn.execute(
        "SELECT u.username FROM users u JOIN prob_employees e ON u.id=e.user_id OR u.employee_id=e.employee_code "
        "WHERE e.id=?", (emp_id,)).fetchall()}


def _bell_handlers(conn, case, key, title, msg):
    owner = B.username_of(conn, case["owner_user_id"])
    users = [owner] if owner else B.holders(conn, "hrm_er_manage")
    if not own_complaint(case):               # an ER person is never tipped off about a case on themselves
        users = [u for u in users if u not in _subject_accounts(conn, case["employee_id"])]
    B.to_users(conn, users, f"hrm:er:{case['id']}:{key}", title, msg, f"/hr/er/cases/{case['id']}")


def _note(conn, case_id, user, body, visibility="internal", is_response=False):
    conn.execute("INSERT INTO hrm_er_notes (case_id, author_user_id, author_name, visibility, is_response, body, "
                 "created_at) VALUES (?,?,?,?,?,?,?)", (case_id, user["id"] if user else None,
                                                       (user or {}).get("username") or "system", visibility,
                                                       1 if is_response else 0, body, utcnow()))


def _touch(conn, cid, **cols):
    cols["updated_at"] = utcnow()
    conn.execute("UPDATE hrm_er_cases SET " + ", ".join(f"{k}=?" for k in cols) + " WHERE id=?",
                 tuple(cols.values()) + (cid,))


# ---- the due-process facts (the decision gate reads these) -------------------------------------
def _steps(conn, cid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_er_due_process WHERE case_id=? ORDER BY id", (cid,))]


def own_complaint(case):
    """A grievance the worker raised themselves is not a determination against them."""
    return case["case_type"] == "grievance" and case["raised_by_employee_id"] == case["employee_id"]


def needs_due_process(case):
    return not own_complaint(case)


def investigators(conn, case):
    """Who built the file: evidence rows, internal notes that are not the worker's own words, whoever
    signed off the investigate step, and whoever served the notice or ran the hearing."""
    ids = {r["u"] for r in conn.execute("SELECT added_by_user_id AS u FROM hrm_er_evidence WHERE case_id=?",
                                        (case["id"],))}
    ids |= {r["u"] for r in conn.execute("SELECT author_user_id AS u FROM hrm_er_notes WHERE case_id=? AND "
                                         "visibility='internal' AND is_response=0", (case["id"],))}
    ids |= {r["u"] for r in conn.execute("SELECT acted_by AS u FROM hrm_wf_tasks WHERE instance_id=? AND "
                                         "step_key='investigate' AND status IN ('done','rejected')",
                                         (case["wf_instance_id"] or 0,))}
    ids |= {r["u"] for r in conn.execute("SELECT recorded_by_user_id AS u FROM hrm_er_due_process WHERE case_id=? "
                                         "AND stage IN ('notified','hearing_scheduled','hearing')", (case["id"],))}
    return ids - {None}


def impartiality_bar(conn, case):
    """Nobody who decided, owned, investigated or ran a due-process step hears the appeal."""
    bar = {case["decided_by"], case["owner_user_id"]} | investigators(conn, case)
    bar |= {r["u"] for r in conn.execute("SELECT recorded_by_user_id AS u FROM hrm_er_due_process WHERE case_id=?",
                                         (case["id"],))}
    me = wf._user_of_employee(conn, case["employee_id"])     # the worker's own answers are not a 'touch'
    return bar - {None, me}


def due_process(conn, case, steps=None):
    """The gate: no decision before the latest notice was answered (or a refusal / no-show recorded
    after it), every scheduled hearing was held (or missed), and the answer window passed unless
    the worker already gave a statement."""
    from app.timefmt import local
    steps = _steps(conn, case["id"]) if steps is None else steps
    has = {s["stage"] for s in steps}
    notified = [s for s in steps if s["stage"] == "notified"]
    last = notified[-1]["id"] if notified else None
    answers = [s for s in steps if s["stage"] == "responded" and last and s["id"] > last]
    sched = [s for s in steps if s["stage"] in ("notified", "hearing_scheduled") and s["hearing_on"]]
    now = _now_local().strftime("%Y-%m-%d %H:%M")
    held = lambda h: any(s["id"] > h["id"] and (s["stage"] == "hearing" or (     # noqa: E731
        s["stage"] == "responded" and s["outcome"] == "no_show" and h["hearing_on"] <= now)) for s in steps)
    pending_hearing = any(not held(h) for h in sched)
    due = max((s["response_due"] for s in notified if s["response_due"]), default=None)
    window_over = any(s["outcome"] == "statement" for s in answers) or bool(due and due < today().isoformat())
    req = needs_due_process(case)
    return {"required": req, "notified": bool(notified), "responded": bool(answers), "hearing_held": "hearing" in has,
            "acknowledged": "acknowledged" in has, "hearing_pending": pending_hearing,
            "can_decide": (not req) or (bool(notified) and bool(answers) and not pending_hearing and window_over),
            "response_due": due, "hearing_on": sched[-1]["hearing_on"] if sched else None,
            # the Cairo day of the first notice (created_at is UTC)
            "notified_on": local(notified[0]["created_at"], 10, clt=False) if notified else None}


def outcomes_for(case, r=None):
    r = r or rules()
    out = list(GRIEVANCE_OUTCOMES) if case["case_type"] == "grievance" else []
    if needs_due_process(case):
        out += ["no_action", "caution"] + [c for c in r["ladder"] if c != "caution"]
    return out


def effective_days(case):
    """Sanction days in force after any appeal (Decimal or None)."""
    if case["outcome_code"] not in DAY_OUTCOMES or case["appeal_outcome"] == "upheld":
        return None
    v = case["appeal_days"] if case["appeal_outcome"] == "partly_upheld" else case["sanction_days"]
    return _days(v) if v else None


def raise_holds(conn, emp_ids, outcomes=HOLD_OUTCOMES):
    """{employee_id: last day} of the final decisions that hold back an increment or a bonus today. Only the
    date leaves this module: whoever raises the pay learns nothing else about the case."""
    out = {}
    for r in conn.execute("SELECT employee_id, hold_until FROM hrm_er_cases WHERE status='closed' AND hold_until>=? "
                          f"AND outcome_code IN ({','.join('?' * len(outcomes))}) AND COALESCE(appeal_outcome,'')<>'upheld'",
                          (today().isoformat(),) + tuple(outcomes)).fetchall():
        if r["employee_id"] in emp_ids:
            out[r["employee_id"]] = max(out.get(r["employee_id"], ""), r["hold_until"])
    return out


def sanction_counts(conn, emp, since, to):
    """(written warnings, other sanctions, sent to payroll or not) decided in the months since..to ('YYYY-MM') and final.
    For the yearly appraisal form: only the two numbers leave this module."""
    rows = conn.execute("SELECT outcome_code FROM hrm_er_cases WHERE employee_id=? AND status='closed' AND "
                        "COALESCE(appeal_outcome,'')<>'upheld' AND SUBSTR(decided_at,1,7) BETWEEN ? AND ?", (emp, since, to)).fetchall()
    return (sum(r["outcome_code"] == "written_warning" for r in rows),
            sum(r["outcome_code"] in SANCTIONS and r["outcome_code"] not in ("caution", "written_warning") for r in rows))


def _dismissal_final(case):
    return case["status"] == "closed" and case["outcome_code"] == "dismissal_referral" and case["appeal_outcome"] != "upheld"


def _final(conn, cid):
    """The case just became final: a dismissal referral rings the people who open exits."""
    c = _case(conn, cid)
    if not _dismissal_final(c):
        return
    subject = _subject_accounts(conn, c["employee_id"])
    who = set(B.holders(conn, "hrm_exit_manage")) & set(B.holders(conn, "hrm_core_view"))      # HR, not Finance
    B.to_users(conn, who - subject, f"hrm:er:{cid}:dismissal", "Dismissal referral: open the exit",
               f"{c['ref']}: the decision is final", f"/hr/exits/new?employee_id={c['employee_id']}")


# ---- reading --------------------------------------------------------------------------------------
_LIST = ("SELECT c.*, e.employee_code, e.employee_name, e.name_ar, u.username AS owner_name FROM hrm_er_cases c "
         "JOIN prob_employees e ON e.id=c.employee_id LEFT JOIN users u ON u.id=c.owner_user_id ")


def _deco(r, lang):
    r = dict(r)
    r["display_name"] = r.get("name_ar") if lang == "ar" and r.get("name_ar") else r.get("employee_name")
    return r


def listing(user, f, lang="en", limit=300):
    if not user_has_permission(user, VIEW):
        return []
    sql, args = S.dept_scope_sql(user, "e")
    where = [sql]
    conn = get_db()
    mine = sorted(_claims(conn, user["id"]))
    if mine:                                  # nobody lists, queues or searches a case about themselves
        where.append(f"c.employee_id NOT IN ({','.join('?' * len(mine))})")
        args += mine
    if not user_has_permission(user, "hrm_sensitive_view"):
        where.append("c.confidentiality!='highly_confidential'")
    for k, col in (("type", "c.case_type"), ("status", "c.status"), ("severity", "c.severity")):
        if f.get(k):
            where.append(f"{col}=?")
            args.append(f[k])
    if S.to_int(f.get("employee_id")):
        where.append("c.employee_id=?")
        args.append(S.to_int(f["employee_id"]))
    if f.get("owner") == "me":
        where.append("c.owner_user_id=?")
        args.append(user["id"])
    if f.get("open"):
        where.append("c.status!='closed'")
    q = (f.get("q") or "").strip()
    if q:
        where.append("(LOWER(c.ref) LIKE LOWER(?) OR LOWER(COALESCE(c.title,'')) LIKE LOWER(?) OR "
                     "LOWER(e.employee_code) LIKE LOWER(?) OR LOWER(e.employee_name) LIKE LOWER(?))")
        args += [f"%{q}%"] * 4
    try:
        return [_deco(r, lang) for r in conn.execute(_LIST + "WHERE " + " AND ".join(where) +
                                                      f" ORDER BY c.id DESC LIMIT {int(limit)}", args)]
    finally:
        conn.close()


def queue(user, lang="en"):
    """The ER desk: my cases, unassigned ones, answers overdue, hearings this week, appeals."""
    rows = listing(user, {"open": "1"}, lang, limit=1000)
    if not rows:
        return {"mine": [], "unassigned": [], "overdue": [], "hearings": [], "appeals": [], "decide": [], "total": 0}
    conn = get_db()
    try:
        t, soon = today().isoformat(), (today() + timedelta(days=7)).isoformat()
        for r in rows:
            r["dp"] = due_process(conn, r)
        tasks = [x for x in wf.pending_for(user) if x["process_key"] in (P_CASE, P_APPEAL)]
    finally:
        conn.close()
    by_id = {r["id"]: r for r in rows}
    return {"mine": [r for r in rows if r["owner_user_id"] == user["id"]],
            "unassigned": [r for r in rows if not r["owner_user_id"]],
            "overdue": [r for r in rows if r["status"] == "awaiting_response" and r["dp"]["response_due"]
                        and r["dp"]["response_due"] < t and not r["dp"]["responded"]],
            "hearings": [r for r in rows if r["dp"]["hearing_on"] and t <= r["dp"]["hearing_on"][:10] <= soon
                         and not r["dp"]["hearing_held"]],
            "appeals": [r for r in rows if r["status"] == "appealed"],
            "decide": [dict(by_id[x["subject_id"]], task=x) for x in tasks if x["subject_id"] in by_id],
            "total": len(rows)}


def my_cases(user, lang="en"):
    me = S.my_employee_id(user)
    if not me:
        return None
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_er_cases WHERE employee_id=? ORDER BY id DESC",
                                              (me,))]
        out = []
        for r in rows:
            r["dp"] = due_process(conn, r)
            if own_complaint(r) or r["dp"]["notified"]:
                out.append(_for_subject(r))
        return out
    finally:
        conn.close()


def _for_subject(c):
    """The worker reads the notice, not HR's internal case title."""
    if not own_complaint(c):
        c["title"] = None
    return c


def visible_tasks(user, tasks):
    """/hr/approvals: an ER step is listed to its handlers only, and opens on the case page."""
    conn = get_db()
    try:
        out = []
        for t in tasks:
            if t.get("subject_type") == "er_case":
                if level(conn, user, _case(conn, t["subject_id"])) != "handler":
                    continue
                t["open_url"] = f"/hr/er/cases/{t['subject_id']}"
            out.append(t)
        return out
    finally:
        conn.close()


def _open_tasks(conn, inst_id):
    if not inst_id:
        return []
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_wf_tasks WHERE instance_id=? AND status='open'",
                                          (inst_id,))]


def detail(user, cid, lang="en"):
    conn = get_db()
    try:
        c = _case(conn, cid)
        lv = level(conn, user, c)
        if not lv:
            return None
        emp = S.get_employee(conn, c["employee_id"], lang)
        steps = _steps(conn, cid)
        dp = due_process(conn, c, steps)
        handler = lv == "handler"
        if not handler:
            c = _for_subject(c)
        notes = [dict(n) for n in conn.execute(
            "SELECT * FROM hrm_er_notes WHERE case_id=? " + ("" if handler else "AND visibility='employee' ")
            + "ORDER BY id", (cid,))]
        if not handler:                       # the worker sees what was said, not who in HR typed it
            for n in notes:
                n["author_name"] = None
            for s in steps:
                s.update(body=None if s["stage"] not in ("responded",) or s["recorded_by_user_id"] != user["id"]
                         else s["body"], recorded_by_name=None, accompanied_by=None)
        mine = {t["id"] for t in wf.pending_for(user)}
        tasks = [dict(t, mine=t["id"] in mine) for t in _open_tasks(conn, c["wf_instance_id"])
                 + _open_tasks(conn, c["appeal_wf_instance_id"])]
        r = rules()
        t = today().isoformat()
        final = c["status"] == "closed"
        out = {"c": c, "emp": emp, "level": lv, "dp": dp, "notes": notes, "steps": steps, "rules": r,
               "tasks": tasks, "my_tasks": [x for x in tasks if x["mine"]],
               "evidence": [dict(e) for e in conn.execute(
                   "SELECT id, kind, description, body, doc_ref, added_by_name, created_at, file_name "
                   "FROM hrm_er_evidence WHERE case_id=? ORDER BY id", (cid,))] if handler else [],
               "days_blocked": days_blocked(r),
               "can_exit": handler and _dismissal_final(c) and user_has_permission(user, "hrm_exit_manage")
               and bool(emp) and emp["status"] != "exited",
               "outcomes": outcomes_for(c, r), "eff_days": effective_days(c),
               "appeal_open": bool(c["decided_at"] and c["appeal_deadline"] and c["status"] == "decided"
                                   and t <= c["appeal_deadline"]),
               "can_respond": lv == "self" and dp["notified"] and c["status"] in ("awaiting_response",
                                                                                 "under_investigation"),
               "can_ack": bool(c["decided_at"]) and not dp["acknowledged"],
               "can_letter": bool(c["decided_at"]),
               "can_manage": handler and can_manage(user) and c["status"] != "closed",
               "can_close": handler and can_manage(user) and c["status"] == "decided"
               and (not c["appeal_deadline"] or t > c["appeal_deadline"]),
               "can_penalty": handler and can_manage(user) and final and effective_days(c) and not c["penalty_id"],
               "owners": [], "conflicted": user["id"] in investigators(conn, c),
               "barred": user["id"] in impartiality_bar(conn, c)}
        own = conn.execute("SELECT username, full_name FROM users WHERE id=?", (c["owner_user_id"],)).fetchone()             if c["owner_user_id"] else None
        out["owner_name"] = (own["full_name"] or own["username"]) if own and handler else None
        if out["can_manage"]:
            out["owners"] = [{"id": r_["id"], "username": r_["username"], "full_name": r_["full_name"]}
                             for r_ in conn.execute("SELECT id, username, full_name, role, extra_perms FROM users "
                                                    "WHERE is_active=1 ORDER BY username").fetchall()
                             if user_has_permission({"role": r_["role"], "extra_perms": r_["extra_perms"]},
                                                    "hrm_er_manage")
                             and c["employee_id"] not in _claims(conn, r_["id"])]
        return out
    finally:
        conn.close()


def pick_employees(user, lang="en"):
    """Active employees in the user's department scope, for a picker."""
    sql, args = S.dept_scope_sql(user, "e")
    conn = get_db()
    try:
        return [_deco(r, lang) for r in conn.execute(
            f"SELECT e.id, e.employee_code, e.employee_name, e.name_ar FROM prob_employees e WHERE {sql} "
            f"AND COALESCE(e.is_deleted,0)=0 AND {S.ACTIVE_SQL} ORDER BY e.employee_code LIMIT 20000", args)]
    finally:
        conn.close()


# ---- opening -----------------------------------------------------------------------------------
def _create(conn, user, emp_id, case_type, title, severity, conf, raised_by_emp=None, raised_by_name=None):
    now = utcnow()
    cid = conn.execute(
        "INSERT INTO hrm_er_cases (case_type, employee_id, title, severity, confidentiality, status, owner_user_id, "
        "raised_by_employee_id, raised_by_name, subject_date, opened_by, created_at, updated_at) "
        "VALUES (?,?,?,?,?,'open',?,?,?,?,?,?,?)",
        (case_type, emp_id, title, severity, conf, None if raised_by_emp else user["id"], raised_by_emp,
         raised_by_name, today().isoformat(), user["username"], now, now)).lastrowid
    conn.execute("UPDATE hrm_er_cases SET ref=? WHERE id=?", (f"ER-{today().year}-{cid:04d}", cid))
    return cid


def _start_wf(cid, user, emp_id):
    inst = wf.start(P_CASE, "er_case", cid, user, {"employee_id": emp_id})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_er_cases SET wf_instance_id=? WHERE id=?", (inst["id"], cid))
        conn.commit()
    finally:
        conn.close()


def open_case(user, form):
    """HR opens a case by hand. Returns (case_id, error)."""
    if not can_manage(user):
        return None, "hrm.er.err.forbidden"
    ctype, sev = form.get("case_type"), form.get("severity") or "medium"
    conf = form.get("confidentiality") or "confidential"
    title = (form.get("title") or "").strip()[:200]
    emp_id = S.to_int(form.get("employee_id"))
    if ctype not in CASE_TYPES or sev not in SEVERITIES or conf not in ("confidential", "highly_confidential"):
        return None, "hrm.er.err.bad_input"
    if not title or not emp_id:
        return None, "hrm.er.err.required"
    if conf == "highly_confidential" and not user_has_permission(user, "hrm_sensitive_view"):
        return None, "hrm.er.err.forbidden"
    conn = get_db()
    try:
        if not _in_scope(conn, user, emp_id):
            return None, "hrm.er.err.not_found"
        if emp_id in _claims(conn, user["id"]):
            return None, "hrm.er.err.self_case"          # nobody handles a case about themselves
        cid = _create(conn, user, emp_id, ctype, title, sev, conf,
                      raised_by_name=(form.get("raised_by_name") or "").strip()[:120] or None)
        desc = (form.get("description") or "").strip()[:4000]
        if desc:
            _note(conn, cid, user, desc)
        _audit(conn, user, "hrm_er_open", _case(conn, cid))
        conn.commit()
    finally:
        conn.close()
    _start_wf(cid, user, emp_id)
    return cid, None


def raise_grievance(user, form):
    """The worker raises a grievance from self-service: their own complaint, no due process."""
    title = (form.get("title") or "").strip()[:200]
    text = (form.get("description") or "").strip()[:4000]
    if not title or not text:
        return None, "hrm.er.err.required"
    conn = get_db()
    try:
        me = S.my_employee_id(user, conn)
        if not me:
            return None, "hrm.er.err.not_linked"
        cid = _create(conn, user, me, "grievance", title, "medium", "confidential", raised_by_emp=me)
        _note(conn, cid, user, text, "employee", is_response=True)
        c = _case(conn, cid)
        _audit(conn, user, "hrm_er_grievance", c)
        _bell_handlers(conn, c, "new", "New grievance", f"{c['ref']} was raised from self-service")
        conn.commit()
    finally:
        conn.close()
    _start_wf(cid, user, me)
    return cid, None


def direct_report(conn, user, emp_id):
    """The employee row when this person is a current direct report of the user, else None."""
    me = S.my_employee_id(user, conn)
    r = me and emp_id and emp_id != me and conn.execute(
        "SELECT e.id, e.employee_code, e.employee_name, e.name_ar FROM prob_employees e WHERE e.id=? AND "
        f"e.manager_employee_id=? AND COALESCE(e.is_deleted,0)=0 AND {S.ACTIVE_SQL}", (emp_id, me)).fetchone()
    return dict(r) if r else None


def report_violation(user, emp_id, form):
    """A line manager reports misconduct of a direct report: a disciplinary case the ER desk takes over.
    The manager is its reporter (and so never decides it) and gets no access to the file."""
    title = (form.get("title") or "").strip()[:200]
    text = (form.get("description") or "").strip()[:4000]
    conn = get_db()
    try:
        if not direct_report(conn, user, emp_id):
            return "hrm.er.err.not_found"
        if not title or not text:
            return "hrm.er.err.required"
        cid = _create(conn, user, emp_id, "disciplinary", title, "medium", "confidential",
                      raised_by_emp=S.my_employee_id(user, conn),
                      raised_by_name=(user.get("full_name") or user["username"])[:120])
        _note(conn, cid, user, text)
        c = _case(conn, cid)
        _audit(conn, user, "hrm_er_violation", c)
        _bell_handlers(conn, c, "new", "Violation reported", f"{c['ref']} was reported by a line manager")
        conn.commit()
    finally:
        conn.close()
    _start_wf(cid, user, emp_id)
    return None


# ---- working the case ---------------------------------------------------------------------------
def _manageable(conn, user, cid):
    c = _case(conn, cid)
    if not c or level(conn, user, c) != "handler":
        return None, "hrm.er.err.not_found"
    if not can_manage(user):
        return None, "hrm.er.err.forbidden"
    if c["status"] == "closed":
        return None, "hrm.er.err.closed"
    return c, None


def _refuse(conn, user, c, why):
    """A conflict refusal leaves its own audit row (the auditor's first question)."""
    S.audit(conn, user, "hrm_er_conflict_refused", f"{c['ref']}: {why}")
    conn.commit()


def _signer_growing(conn, user, c):
    if needs_due_process(c) and c["decided_by"] and c["decided_by"] == user["id"]:
        _refuse(conn, user, c, "the signer added to the file after deciding")
        return "hrm.er.err.signer_file"
    return None


def assign(user, cid, owner_id):
    conn = get_db()
    try:
        c, err = _manageable(conn, user, cid)
        if err:
            return err
        u = conn.execute("SELECT id, role, extra_perms FROM users WHERE id=? AND is_active=1", (owner_id,)).fetchone() \
            if owner_id else None
        if not u or not user_has_permission({"role": u["role"], "extra_perms": u["extra_perms"]}, "hrm_er_manage") \
                or c["employee_id"] in _claims(conn, owner_id):
            return "hrm.er.err.bad_owner"
        _touch(conn, cid, owner_user_id=owner_id)
        S.audit(conn, user, "hrm_er_assign", f"{c['ref']} -> user {owner_id}")
        B.to_users(conn, [B.username_of(conn, owner_id)], f"hrm:er:{cid}:assigned:{owner_id}", "ER case assigned",
                   f"{c['ref']} is now yours", f"/hr/er/cases/{cid}")
        conn.commit()
        return None
    finally:
        conn.close()


def add_note(user, cid, form):
    body = (form.get("body") or "").strip()[:4000]
    vis = form.get("visibility") or "internal"
    if not body or vis not in ("internal", "employee"):
        return "hrm.er.err.required"
    conn = get_db()
    try:
        c, err = _manageable(conn, user, cid)
        if err:
            return err
        if vis == "internal":
            err = _signer_growing(conn, user, c)
            if err:
                return err
        elif not subject_sees(conn, c):        # a message to the worker would reveal the case before notice
            return "hrm.er.err.not_notified"
        _note(conn, cid, user, body, vis, is_response=form.get("is_response") == "1")
        if vis == "employee":
            _bell_employee(conn, c, f"note:{utcnow()}", "HR case update", f"{c['ref']}: a new message from HR")
        _audit(conn, user, "hrm_er_note_" + vis, c)
        conn.commit()
        return None
    finally:
        conn.close()


def add_evidence(user, cid, form, upload=None):
    kind = form.get("kind")
    desc = (form.get("description") or "").strip()[:300]
    body = (form.get("body") or "").strip()[:4000]
    if kind not in EVIDENCE_KINDS or not (desc or body):
        return "hrm.er.err.required"
    doc, err = F.read(upload) if F.picked(upload) else ((None,) * 4, None)
    if err:
        return err
    conn = get_db()
    try:
        c, err = _manageable(conn, user, cid)
        if err:
            return err
        err = _signer_growing(conn, user, c)
        if err:
            return err
        if doc[0] and conn.execute("SELECT COUNT(*) AS n FROM hrm_er_evidence WHERE case_id=? AND file_name IS NOT NULL",
                                   (cid,)).fetchone()["n"] >= F.MAX_FILES:
            return "hrm.file.err.too_many"
        conn.execute("INSERT INTO hrm_er_evidence (case_id, kind, description, body, doc_ref, added_by_user_id, "
                     "added_by_name, created_at, file_name, content_type, file_size, content_b64) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (cid, kind, desc or None, body or None, (form.get("doc_ref") or "").strip()[:200] or None,
                      user["id"], user["username"], utcnow(), *doc))
        _audit(conn, user, "hrm_er_evidence", c)
        conn.commit()
        return None
    finally:
        conn.close()


def evidence_file(user, cid, eid):
    """(name, mime, raw) for the case's handlers only, else None. Every opening is audited."""
    conn = get_db()
    try:
        c = _case(conn, cid)
        if level(conn, user, c) != "handler":
            return None
        r = conn.execute("SELECT * FROM hrm_er_evidence WHERE id=? AND case_id=? AND file_name IS NOT NULL",
                         (eid, cid)).fetchone()
        if not r:
            return None
        S.audit(conn, user, "hrm_er_evidence_open", f"{c['ref']} evidence {eid}")
        conn.commit()
        return F.raw_of(r)
    finally:
        conn.close()


def _parse_local(v):
    """'YYYY-MM-DDTHH:MM' (datetime-local) or 'YYYY-MM-DD HH:MM' -> 'YYYY-MM-DD HH:MM', or None."""
    s = str(v or "").strip().replace("T", " ")[:16]
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M").strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return None


def record_step(user, cid, form):
    """HR records one due-process step. Append-only."""
    stage, outcome = form.get("stage"), form.get("outcome") or None
    body = (form.get("body") or "").strip()[:4000] or None
    if stage not in STAGES:
        return "hrm.er.err.bad_input"
    conn = get_db()
    try:
        c, err = _manageable(conn, user, cid)
        if err:
            return err
        dp = due_process(conn, c)
        r = rules()
        hearing, due = None, None
        status = None
        if stage in ("notified", "hearing_scheduled"):
            if stage == "notified" and not body:
                return "hrm.er.err.allegation"
            if c["decided_at"]:
                return "hrm.er.err.decided"
            if stage == "hearing_scheduled" and not dp["notified"]:
                return "hrm.er.err.not_notified"
            if form.get("hearing_on") or stage == "hearing_scheduled":
                hearing = _parse_local(form.get("hearing_on"))
                if not hearing:
                    return "hrm.er.err.hearing_date"
                first = date.fromisoformat(dp["notified_on"]) if dp["notified_on"] else today()
                if date.fromisoformat(hearing[:10]) < first + timedelta(days=r["notice_days"] or 0):
                    return "hrm.er.err.hearing_notice"
            if stage == "notified":
                due = (today() + timedelta(days=r["response_days"] or 0)).isoformat()
                # a new / amended notice reopens the answer window, even with the decision pending
                if c["status"] in ("open", "under_investigation", "pending_decision"):
                    status = "awaiting_response"
        elif stage == "responded":
            if not dp["notified"]:
                return "hrm.er.err.not_notified"
            if outcome not in RESPONSE_KINDS:
                return "hrm.er.err.bad_input"
            if outcome == "statement" and not body:
                return "hrm.er.err.required"
            if outcome == "no_show":           # only once the worker's chance has actually passed
                past_hearing = dp["hearing_on"] and dp["hearing_on"] <= _now_local().strftime("%Y-%m-%d %H:%M")
                past_due = dp["response_due"] and dp["response_due"] < today().isoformat()
                if not (past_hearing or past_due):
                    return "hrm.er.err.too_early"
            status = "under_investigation"
        elif stage == "hearing":
            if not dp["notified"]:
                return "hrm.er.err.not_notified"
            if not body:
                return "hrm.er.err.hearing_record"
            status = "under_investigation"
        elif stage == "acknowledged":
            if not c["decided_at"]:
                return "hrm.er.err.no_decision"
            if outcome not in ACK_KINDS:
                return "hrm.er.err.bad_input"
        conn.execute("INSERT INTO hrm_er_due_process (case_id, stage, outcome, body, hearing_on, response_due, "
                     "accompanied_by, recorded_by_user_id, recorded_by_name, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (cid, stage, outcome, body, hearing, due, (form.get("accompanied_by") or "").strip()[:200] or None,
                      user["id"], user["username"], utcnow()))
        if stage in ("notified", "hearing_scheduled"):
            # what the worker must be able to read back: the allegation, the window and the hearing
            text = "\n".join(x for x in (body, due and f"آخر موعد للرد: {due}", hearing and f"موعد جلسة التحقيق: {hearing}") if x)
            _note(conn, cid, user, text, "employee")
            _bell_employee(conn, c, f"{stage}:{utcnow()}", "HR case: action needed",
                           f"{c['ref']}: please read the notice and give your answer")
        elif stage == "responded" and outcome == "statement":
            _note(conn, cid, user, body, "employee", is_response=True)
        if status and status != c["status"]:
            _touch(conn, cid, status=status)
        _audit(conn, user, f"hrm_er_dp_{stage}", c)
        conn.commit()
        return None
    finally:
        conn.close()


def respond(user, cid, text):
    """The worker answers the allegation from self-service."""
    text = (text or "").strip()[:4000]
    if not text:
        return "hrm.er.err.required"
    conn = get_db()
    try:
        c = _case(conn, cid)
        if not c or S.my_employee_id(user, conn) != c["employee_id"]:
            return "hrm.er.err.not_found"
        if not due_process(conn, c)["notified"] or c["status"] not in ("awaiting_response", "under_investigation"):
            return "hrm.er.err.not_open"
        _note(conn, cid, user, text, "employee", is_response=True)
        conn.execute("INSERT INTO hrm_er_due_process (case_id, stage, outcome, body, recorded_by_user_id, "
                     "recorded_by_name, created_at) VALUES (?,?,?,?,?,?,?)",
                     (cid, "responded", "statement", text, user["id"], user["username"], utcnow()))
        if c["status"] == "awaiting_response":
            _touch(conn, cid, status="under_investigation")
        _audit(conn, user, "hrm_er_respond", c)
        _bell_handlers(conn, c, f"resp:{utcnow()}", "ER case: the employee answered", f"{c['ref']} has an answer")
        conn.commit()
        return None
    finally:
        conn.close()


def acknowledge(user, cid):
    conn = get_db()
    try:
        c = _case(conn, cid)
        if not c or S.my_employee_id(user, conn) != c["employee_id"]:
            return "hrm.er.err.not_found"
        if not c["decided_at"]:
            return "hrm.er.err.no_decision"
        if due_process(conn, c)["acknowledged"]:
            return None
        conn.execute("INSERT INTO hrm_er_due_process (case_id, stage, outcome, recorded_by_user_id, recorded_by_name, "
                     "created_at) VALUES (?,?,?,?,?,?)",
                     (cid, "acknowledged", "acknowledged", user["id"], user["username"], utcnow()))
        _audit(conn, user, "hrm_er_ack", c)
        conn.commit()
        return None
    finally:
        conn.close()


# ---- decision & appeal: the form stores a draft, the workflow step makes it final ----------------
def _task_for(conn, user, inst_id, step):
    mine = {t["id"] for t in wf.pending_for(user)}
    return next((t for t in _open_tasks(conn, inst_id) if t["step_key"] == step and t["id"] in mine), None)


def _clean_days(v, r):
    try:
        d = _days(str(v or "").strip())
        if not d.is_finite() or d <= 0 or (r["max_days"] and d > r["max_days"]):
            return None, "hrm.er.err.days"
    except Exception:
        return None, "hrm.er.err.days"
    return d, None


def decide(user, cid, form):
    """The HR Manager on the 'decide' step: outcome + reasons (+ days), then the step is approved."""
    outcome = form.get("outcome")
    text = (form.get("rationale") or "").strip()[:4000]
    conflict = (form.get("conflict_note") or "").strip()[:1000]
    conn = get_db()
    try:
        c = _case(conn, cid)
        if not c or level(conn, user, c) != "handler":
            return "hrm.er.err.not_found"
        t = _task_for(conn, user, c["wf_instance_id"], "decide")
        if not t:
            return "hrm.er.err.not_your_step"
        r = rules()
        if outcome not in outcomes_for(c, r) or not text:
            return "hrm.er.err.decision_required"
        d = hold = dates = None
        if outcome in DAY_OUTCOMES:
            if days_blocked(r):
                return "hrm.er.err.days_blocked"
            d, err = _clean_days(form.get("days"), r)
            if err:
                return err
        if outcome == "suspension":
            dates, err = _suspension_days(conn, c["employee_id"], form.get("suspend_from"), d)
            if err:
                return err
        if outcome in HOLD_OUTCOMES:
            try:
                hold = S.iso(form.get("hold_until"))
            except S.Err:
                hold = None
            if not hold or hold <= today().isoformat():
                return "hrm.er.err.hold_until"
        if needs_due_process(c) and user["id"] in investigators(conn, c) and not conflict:
            _refuse(conn, user, c, "the investigator tried to decide without a written waiver")
            return "hrm.er.err.conflict"
        draft = {"kind": "decision", "by": user["id"], "outcome": outcome, "text": text,
                 "days": str(d) if d is not None else None, "hold_until": hold, "suspend_dates": dates,
                 "conflict_note": conflict or None}
        _touch(conn, cid, draft_json=json.dumps(draft))
        conn.commit()
    finally:
        conn.close()
    res = wf.act(t["id"], user, "approve", None)
    return None if res["ok"] else res["error"]


def file_appeal(user, cid, grounds):
    grounds = (grounds or "").strip()[:4000]
    if not grounds:
        return "hrm.er.err.required"
    conn = get_db()
    try:
        c = _case(conn, cid)
        lv = level(conn, user, c)
        is_self = c and S.my_employee_id(user, conn) == c["employee_id"]
        if not c or not (is_self or (lv == "handler" and can_manage(user))):
            return "hrm.er.err.not_found"
        if c["status"] != "decided" or not c["appeal_deadline"] or today().isoformat() > c["appeal_deadline"]:
            return "hrm.er.err.appeal_closed"
        _note(conn, cid, user, grounds, "employee", is_response=True)    # the worker's own grounds
        _touch(conn, cid, status="appealed", appeal_grounds=grounds, appealed_at=utcnow())
        _audit(conn, user, "hrm_er_appeal", c)
        conn.commit()
        emp = c["employee_id"]
    finally:
        conn.close()
    inst = wf.start(P_APPEAL, "er_case", cid, user, {"employee_id": emp})
    conn = get_db()
    try:
        _touch(conn, cid, appeal_wf_instance_id=inst["id"])
        conn.commit()
    finally:
        conn.close()
    return None


def decide_appeal(user, cid, form):
    outcome = form.get("appeal_outcome")
    text = (form.get("appeal_text") or "").strip()[:4000]
    conn = get_db()
    try:
        c = _case(conn, cid)
        if not c or level(conn, user, c) != "handler":
            return "hrm.er.err.not_found"
        t = _task_for(conn, user, c["appeal_wf_instance_id"], "appeal_review")
        if not t:
            return "hrm.er.err.not_your_step"
        if outcome not in APPEAL_OUTCOMES or not text:
            return "hrm.er.err.decision_required"
        if user["id"] in impartiality_bar(conn, c):
            _refuse(conn, user, c, "a person who decided or investigated the case tried to hear its appeal")
            return "hrm.er.err.impartial"
        d = None
        if outcome == "partly_upheld" and c["outcome_code"] in DAY_OUTCOMES:
            d, err = _clean_days(form.get("appeal_days"), rules())
            if err or d >= _days(c["sanction_days"]):
                return "hrm.er.err.appeal_days"
        _touch(conn, cid, draft_json=json.dumps({"kind": "appeal", "by": user["id"], "outcome": outcome,
                                                  "text": text, "days": str(d) if d is not None else None}))
        conn.commit()
    finally:
        conn.close()
    res = wf.act(t["id"], user, "approve", None)
    return None if res["ok"] else res["error"]


def close(user, cid, reason):
    conn = get_db()
    try:
        c, err = _manageable(conn, user, cid)
        if err:
            return err
        if c["status"] != "decided" or (c["appeal_deadline"] and today().isoformat() <= c["appeal_deadline"]):
            return "hrm.er.err.appeal_window"
        _touch(conn, cid, status="closed", closed_at=utcnow(), closure_reason=(reason or "").strip()[:300] or None)
        _audit(conn, user, "hrm_er_close", c)
        _final(conn, cid)
        conn.commit()
        return None
    finally:
        conn.close()


def _suspension_days(conn, emp_id, start, n):
    """The `n` working days of a suspension from `start` ('YYYY-MM-DD,...'): the days the roster has the
    person at work. -> (text, None) or (None, error key)."""
    from app.hrm.time import engine as T
    start = T.as_date(start)
    if not start or start < today():
        return None, "hrm.er.err.suspend_from"
    if n != int(n):
        return None, "hrm.er.err.suspend_whole"
    emps, end = T.employees(conn, [emp_id]), start + timedelta(days=int(n) * 3 + 60)
    leave = T.approved_leave(conn, start, end, {emp_id})
    days = [d.isoformat() for d, p in T.plan_range(conn, start, end, emps).items()
            if emps and p[emp_id][0] == "planned" and (emp_id, d.isoformat()) not in leave][:int(n)]
    return (",".join(days), None) if len(days) == int(n) else (None, "hrm.er.err.suspend_from")


def _serve_suspension(conn, c, who):
    """The days that stand become days off, so the penalty is the only deduction. -> how many of them a closed
    month already took from the pay as absence."""
    return len(_days_off(conn, c, (c["suspend_dates"] or "").split(",")[:int(effective_days(c))]
                         if c["suspend_dates"] else [], who))


def _days_off(conn, c, days, who):
    """These days of a suspension become days off on the roster: no deduction, and nobody is asked to explain
    them. A day the person worked anyway stays a worked day; a closed month is never touched.
    -> the days a closed month already took from the pay as absence."""
    from app.hrm.time import constants as TC, engine as T
    if not days:
        return []
    emp, ph, now = c["employee_id"], ",".join("?" * len(days)), utcnow()
    worked = {r["work_date"] for r in conn.execute(
        f"SELECT work_date FROM ppl_attendance WHERE employee_id=? AND status IN ('present','late','mission') "
        f"AND work_date IN ({ph})", [emp] + days).fetchall()}
    closed = [d for d in days if T.is_closed(conn, d[:7])]
    for d in days:
        if d not in worked and d not in closed:
            conn.execute("INSERT INTO hrm_roster (employee_id, work_date, status, source, created_by, created_at, updated_at) "
                         "VALUES (?,?,'off','suspension',?,?,?) ON CONFLICT (employee_id, work_date) DO UPDATE SET "
                         "shift_id=NULL, status='off', source='suspension', holiday_work=0, rest_work=0, "
                         "updated_at=excluded.updated_at", (emp, d, who, now, now))
    T.build_range(conn, days[0], days[-1], [emp], who)
    S.audit(conn, {"username": who}, "hrm_er_suspension_roster",
            f"{c['ref']}: {', '.join(d for d in days if d not in worked and d not in closed) or 'no day'} -> off")
    if not closed:
        return []
    return [r["work_date"] for r in conn.execute(
        "SELECT work_date FROM hrm_att_exceptions WHERE employee_id=? AND kind='absence' "
        f"AND status IN ({','.join('?' * len(TC.EXC_COUNTED))}) AND work_date IN ({','.join('?' * len(closed))}) ORDER BY work_date",
        [emp] + list(TC.EXC_COUNTED) + closed).fetchall()]


def _absence_pay(conn, emp_id, period, n):
    """What payroll takes for `n` days of absence in that month (basic at the daily rate, allowances if they
    follow the days), from the salary and the rules in force there. None without a salary on file."""
    from decimal import Decimal
    from app.hrm import contracts as k
    from app.hrm.payroll import rules as PR, runs
    from app.hrm.payroll_engine import params, rates
    first, last = runs.bounds(period)
    sal, _ = k.salary_over(k.salary_rows(conn, first, last).get(emp_id) or [], first, last)
    if not sal.get("basic"):
        return None
    sal.pop("insurance_wage", None)                          # a base for social insurance, never paid
    ov = PR.overlay(PR.in_force(conn, last))
    with params.overlay(ov, reset=True):
        day = rates.daily_rate(sal.pop("basic")["amount"])
        if str(ov.get("P-ALW-PRORATE") or "0") not in ("0", "0.0"):
            day += sum((v["amount"] for v in sal.values()), Decimal("0")) / Decimal(str(params.value("P-DAYS-MONTH")))
    return k.money(day * n)


def _undo_suspension(conn, c, user):
    """The appeal cancelled the suspension, or part of it: the worker was sent home for nothing on the days
    that no longer stand. Days already past become days off; what a closed month took for them comes back
    as one adjustment per month in the next open one, for payroll's checker.
    shortcut: runs at the decision only; appeals decided before this existed are put right by hand."""
    from app.hrm.payroll import ledgers
    if c["outcome_code"] != "suspension" or not c["suspend_dates"]:
        return
    days = [d for d in c["suspend_dates"].split(",")[int(effective_days(c) or 0):] if d <= today().isoformat()]
    lost, emp = {}, c["employee_id"]
    for d in _days_off(conn, c, days, user["username"]):
        lost.setdefault(d[:7], []).append(d)
    left = conn.execute("SELECT employment_status FROM prob_employees WHERE id=?", (emp,)).fetchone()["employment_status"] == "exited"
    for month, ds in sorted(lost.items()):
        ref, target = f"ER case {c['ref']}", ledgers.next_open_month(conn, month)
        amount = None if left else _absence_pay(conn, emp, month, len(ds))
        if amount:
            conn.execute("INSERT INTO hrm_pay_adjustments (employee_id, target_period, origin_period, code, label, category, "
                         "amount, reason, evidence, status, maker, created_at) VALUES (?,?,?,'RETRO',?,'EARNING',?,?,?,"
                         "'pending','system',?)", (emp, target, month, f"رد أيام إيقاف ملغاة {month}", str(amount),
                                                   f"{ref}: suspension cancelled on appeal, absent {', '.join(ds)}"[:300], ref, utcnow()))
        # no salary on file, or the salary has stopped: payroll settles the days by hand
        B.to_perm(conn, "hrm_payroll_approve", f"hrm:er:{c['id']}:suspend_back:{month}",
                  "Payroll adjustment to check" if amount else "Suspension days to pay back",
                  f"Adjustment for {target} waiting for a checker" if amount else f"{c['ref']}: {len(ds)} day(s) of {month}",
                  "/hr/payroll/adjustments", exclude=_subject_accounts(conn, emp), also="hrm_pay_amounts_view")
        S.audit(conn, user, "hrm_er_suspension_back", f"{c['ref']}: {', '.join(ds)} taken as absence in {month} -> "
                + (f"adjustment for {target}, waiting for payroll" if amount else "payroll told, no amount"))


def send_penalty(user, cid):
    """A final deduction / suspension -> payroll's penalty ledger (pending its checker)."""
    from app.hrm.payroll import ledgers
    conn = get_db()
    try:
        c = _case(conn, cid)
        if not c or level(conn, user, c) != "handler" or not can_manage(user):
            return "hrm.er.err.not_found"
        if c["status"] != "closed" or c["penalty_id"] or not effective_days(c):
            return "hrm.er.err.not_final"
        r = rules()
        if not rules_in_force(r):
            return "hrm.er.err.rules_blocked"
        if r["max_days"] and effective_days(c) > r["max_days"]:     # the cap confirmed since the decision
            return "hrm.er.err.days"
        n = effective_days(c)
        if c["outcome_code"] == "suspension":
            n -= _serve_suspension(conn, c, user["username"])
            if n <= 0:
                conn.rollback()
                return "hrm.er.err.suspend_paid"
        # the current month, or the next one once this one is past its cut-off / closed
        t = today()
        errs = []
        for period in (t.strftime("%Y-%m"), (t.replace(day=1) + timedelta(days=32)).strftime("%Y-%m")):
            pid, err = ledgers.add_penalty(conn, c["employee_id"], period, str(n),
                                           f"ER case {c['ref']}: {c['outcome_code']}", user)
            if not err or err not in ("period_locked", "after_cutoff", "no_period"):
                break
            errs.append(err)
        if err:
            conn.rollback()
            # a month nobody opened yet is the one payroll can do something about
            return "hrm.er.err.pay_" + ("no_period" if "no_period" in errs else err if err == "after_exit" else (errs or [err])[0])
        _touch(conn, cid, penalty_id=pid, penalty_period=period)
        _audit(conn, user, "hrm_er_penalty", c)
        conn.commit()
        return None
    finally:
        conn.close()


# ---- workflow hooks (inside act()'s transaction) ---------------------------------------------------
_NOTICE = ("القرار: {outcome}.\nالأسباب: {reasons}\n{days}"
           "يحق لك التظلم من هذا القرار حتى {deadline}، وينظر في التظلم شخص لم يشارك في اتخاذ هذا القرار.")
_CONFLICT = ("وقّع هذا القرار مسؤول شارك في جمع أدلة هذه القضية لعدم توفر شخص مستقل، "
             "ويمكنك إثارة ذلك في تظلمك.")
OUTCOME_AR = {"no_action": "لا إجراء", "caution": "لفت نظر", "written_warning": "إنذار كتابي",
              "deduction": "خصم من الأجر", "increment_postponed": "تأجيل موعد استحقاق العلاوة",
              "bonus_withheld": "الحرمان من جزء من المكافأة / الحافز", "suspension": "الإيقاف عن العمل مع الحرمان من الأجر",
              "dismissal_referral": "الإحالة للفصل وفق القانون", "grievance_upheld": "قبول الشكوى",
              "grievance_not_upheld": "رفض الشكوى", "resolved": "تمت التسوية",
              "upheld": "قبول التظلم وإلغاء الجزاء", "partly_upheld": "قبول التظلم جزئيًا وتخفيف الجزاء",
              "dismissed": "رفض التظلم وتأييد القرار"}


def _draft(c, kind, user):
    d = json.loads(c["draft_json"] or "{}")
    return d if d.get("kind") == kind and d.get("by") == user["id"] else None


def _pre_case(conn, inst, task, decision, user):
    c = _case(conn, inst["subject_id"])
    # every step, either way (also from /hr/approvals): only an in-scope, cleared handler who is
    # not the subject (verified or claimed) moves the case
    if not c or level(conn, user, c, task) != "handler":
        return "hrm.er.err.not_found"
    if task["step_key"] == "investigate" and decision == "approve":
        if not due_process(conn, c)["can_decide"]:
            return "hrm.er.err.due_process"
    if task["step_key"] != "decide" or decision != "approve":
        return None
    d = _draft(c, "decision", user)
    if not d:
        return "hrm.er.err.no_decision"
    if c["decided_at"]:
        return "hrm.er.err.decided"
    if d["outcome"] not in outcomes_for(c) or not d["text"]:
        return "hrm.er.err.decision_required"
    if d["outcome"] in DAY_OUTCOMES and days_blocked():
        return "hrm.er.err.days_blocked"
    if not due_process(conn, c)["can_decide"]:
        return "hrm.er.err.due_process"
    if needs_due_process(c) and user["id"] in investigators(conn, c) and not d.get("conflict_note"):
        return "hrm.er.err.conflict"
    now, r = utcnow(), rules()
    adverse = needs_due_process(c)
    deadline = (today() + timedelta(days=r["appeal_days"] or 0)).isoformat() if adverse else None
    _touch(conn, c["id"], outcome_code=d["outcome"], outcome_text=d["text"], sanction_days=d["days"],
           hold_until=d.get("hold_until"), suspend_dates=d.get("suspend_dates"),
           decided_by=user["id"], decided_by_name=user.get("full_name") or user["username"], decided_at=now,
           conflict_note=d.get("conflict_note"), appeal_deadline=deadline, draft_json=None,
           status="decided" if adverse else "closed", closed_at=None if adverse else now)
    if adverse:
        days = f"عدد الأيام: {d['days']}\n" if d["days"] else ""
        if d.get("suspend_dates"):
            days += f"أيام الإيقاف: {d['suspend_dates'].replace(',', '، ')}\n"
        if d.get("hold_until"):
            days = f"يسري حتى: {d['hold_until']}\n"
        text = _NOTICE.format(outcome=OUTCOME_AR.get(d["outcome"], d["outcome"]), reasons=d["text"], days=days,
                              deadline=deadline)
        if d.get("conflict_note"):
            text += "\n\n" + _CONFLICT
            S.audit(conn, user, "hrm_er_decide_conflicted", f"{c['ref']}: separation of duties waived")
    else:
        text = f"القرار: {OUTCOME_AR.get(d['outcome'], d['outcome'])}.\n{d['text']}"
    _note(conn, c["id"], user, text, "employee")
    _bell_employee(conn, c, "decided", "HR case decided", f"{c['ref']}: the decision is ready")
    S.audit(conn, user, "hrm_er_decide", f"{c['ref']}: {d['outcome']}")
    return None


def _post_case(conn, inst, ctx, step, decision, user, data):
    c = _case(conn, inst["subject_id"])
    if not c:
        return None
    if step == "investigate" and decision == "approve":
        _touch(conn, c["id"], status="pending_decision")
    elif step == "investigate":            # 'no case to answer': closed with no action, reason from the task
        t = conn.execute("SELECT reason FROM hrm_wf_tasks WHERE instance_id=? AND step_key='investigate' "
                         "AND status='rejected' ORDER BY id DESC LIMIT 1", (inst["id"],)).fetchone()
        why = t["reason"] if t else None
        own = own_complaint(c)
        _touch(conn, c["id"], status="closed", outcome_code="grievance_not_upheld" if own else "no_action",
               closed_at=utcnow(), closure_reason=why)
        if subject_sees(conn, c):          # the worker is told why (never about a case they were not told of)
            _note(conn, c["id"], user, ("أُغلقت الشكوى دون إجراء." if own else "أُغلقت القضية دون إجراء ضدك.")
                  + (f"\nالسبب: {why}" if why else ""), "employee")
            _bell_employee(conn, c, "closed", "HR case closed", f"{c['ref']}: closed, see the reason")
    elif step == "decide" and decision == "reject":
        _touch(conn, c["id"], status="under_investigation")
    return None


def _pre_appeal(conn, inst, task, decision, user):
    c = _case(conn, inst["subject_id"])
    if not c or level(conn, user, c, task) != "handler":
        return "hrm.er.err.not_found"
    if decision != "approve":
        return None
    d = _draft(c, "appeal", user)
    if not d:
        return "hrm.er.err.no_decision"
    if user["id"] in impartiality_bar(conn, c):
        return "hrm.er.err.impartial"
    now = utcnow()
    _touch(conn, c["id"], appeal_outcome=d["outcome"], appeal_text=d["text"], appeal_days=d["days"],
           appeal_decided_by=user["id"], appeal_decided_at=now, draft_json=None, status="closed", closed_at=now)
    _note(conn, c["id"], user, f"قرار التظلم: {OUTCOME_AR.get(d['outcome'], d['outcome'])}.\n{d['text']}"
          + (f"\nعدد الأيام بعد التخفيف: {d['days']}" if d["days"] else ""), "employee")
    _bell_employee(conn, c, "appeal_decided", "HR appeal decided", f"{c['ref']}: the appeal was decided")
    S.audit(conn, user, "hrm_er_appeal_decide", f"{c['ref']}: {d['outcome']}")
    _undo_suspension(conn, _case(conn, c["id"]), user)
    _final(conn, c["id"])
    return None


# self-service tiles on /hr/me (lane A renders those whose route exists); added here so lane A's file stays untouched
S.ME_TILES = S.ME_TILES + tuple(t for t in (("/hr/me/cases", "hrm.er.nav.my_cases", "book"),
                                            ("/hr/me/safety-report", "hrm.safe.nav.report", "shield"),
                                            ("/hr/me/safety", "hrm.safe.nav.mine", "shield"),
                                            ("/hr/ethics", "hrm.cmpl.nav.ethics", "bell")) if t not in S.ME_TILES)
wf.PRE_HOOKS[P_CASE] = _pre_case
wf.HOOKS[P_CASE] = _post_case
wf.PRE_HOOKS[P_APPEAL] = _pre_appeal


# ---- outcome letter (Arabic PDF) ---------------------------------------------------------------------
def letter_pdf(c, emp):
    import io
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf

    buf = io.BytesIO()
    cv = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, y = w - 50, [h - 70]

    def line(txt, size=12, bold=False, gap=20):
        cv.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        for part in _wrap(txt, 80):
            if y[0] < 70:
                cv.showPage()
                y[0] = h - 70
                cv.setFont("Helvetica-Bold" if bold else "Helvetica", size)
            cv.drawRightString(right, y[0], part)
            y[0] -= gap

    female = emp.get("gender") == "f"
    line("إخطار بقرار في قضية علاقات عمل", 16, True, 30)
    line(f"رقم القضية: {c['ref']}    التاريخ: {today().isoformat()}")
    line(("السيدة/ " if female else "السيد/ ") + (emp.get("name_ar") or emp.get("employee_name") or "-")
         + f"    الكود: {emp.get('employee_code') or '-'}")
    line(f"الإدارة: {emp.get('dept') or '-'}    الوظيفة: {emp.get('job') or '-'}", gap=30)
    line("القرار: " + OUTCOME_AR.get(c["outcome_code"], c["outcome_code"] or "-"), 13, True)
    if c["sanction_days"]:
        line(f"عدد الأيام: {c['sanction_days']}")
    line("الأسباب:", 12, True)
    for para in (c["outcome_text"] or "-").splitlines():
        line(para)
    if c["appeal_outcome"]:
        y[0] -= 10
        line("قرار التظلم: " + OUTCOME_AR.get(c["appeal_outcome"], c["appeal_outcome"]), 13, True)
        if c["appeal_days"]:
            line(f"عدد الأيام بعد التخفيف: {c['appeal_days']}")
        for para in (c["appeal_text"] or "").splitlines():
            line(para)
    elif c["appeal_deadline"]:
        y[0] -= 10
        line(f"يحق {'لكِ' if female else 'لك'} التظلم من هذا القرار حتى {c['appeal_deadline']}، "
             "وينظر في التظلم شخص لم يشارك في اتخاذ القرار.")
    if c["conflict_note"]:
        line(_CONFLICT)
    if not rules_in_force():
        y[0] -= 10
        line("ملاحظة: سلّم الجزاءات ومدده غير معتمد بعد من الإدارة القانونية.", 10)
    y[0] -= 30
    line("مدير الموارد البشرية: " + (c["decided_by_name"] or "-"))
    line("توقيع العامل بالاستلام: ....................")
    cv.showPage()
    cv.save()
    return buf.getvalue()


def _wrap(txt, n):
    words, out, cur = str(txt or "").split(), [], ""
    for wd in words:
        if len(cur) + len(wd) + 1 > n and cur:
            out.append(cur)
            cur = wd
        else:
            cur = (cur + " " + wd).strip()
    return out + [cur] if cur else out or [""]


# ---- background sweep (approvals/scheduler.py) -----------------------------------------------------
def sweep():
    """Close decided cases whose appeal window passed; remind handlers of overdue answers and of
    hearings tomorrow. Also runs the safety and ethics sweeps of this lane."""
    n = 0
    conn = get_db()
    try:
        t = today().isoformat()
        tomorrow = (today() + timedelta(days=1)).isoformat()
        for c in [dict(r) for r in conn.execute("SELECT * FROM hrm_er_cases WHERE status='decided' AND "
                                                "appeal_deadline IS NOT NULL AND appeal_deadline<?", (t,))]:
            _touch(conn, c["id"], status="closed", closed_at=utcnow(), closure_reason="appeal window passed")
            _final(conn, c["id"])
            n += 1
        for c in [dict(r) for r in conn.execute("SELECT * FROM hrm_er_cases WHERE status IN "
                                                "('awaiting_response','under_investigation')")]:
            dp = due_process(conn, c)
            if c["status"] == "awaiting_response" and dp["response_due"] and dp["response_due"] < t \
                    and not dp["responded"]:
                _bell_handlers(conn, c, f"overdue:{dp['response_due']}", "ER case: no answer yet",
                               f"{c['ref']}: the answer window has passed")
            if dp["hearing_on"] and dp["hearing_on"][:10] == tomorrow and not dp["hearing_held"]:
                _bell_handlers(conn, c, f"hearing:{dp['hearing_on']}", "Hearing tomorrow", f"{c['ref']}: {dp['hearing_on']}")
                _bell_employee(conn, c, f"hearing:{dp['hearing_on']}", "Hearing tomorrow", f"{c['ref']}: {dp['hearing_on']}")
        conn.commit()
    finally:
        conn.close()
    from app.hrm.safety import services as safety
    from app.hrm.compliance import services as cmpl
    return n + (safety.sweep() or 0) + (cmpl.sweep() or 0)


# ---- cross-surface ----------------------------------------------------------------------------------
def search(user, q, lang="en"):
    if not user_has_permission(user, VIEW) or len((q or "").strip()) < 2:
        return []
    return [{"type": "ER case", "name": f"{r['ref']} · {r['display_name']}", "sub": r["title"] or r["case_type"],
             "url": f"/hr/er/cases/{r['id']}"} for r in listing(user, {"q": q}, lang, limit=10)]


def work_items(user):
    """[(i18n key, English, count, url)] for /my-work."""
    out = []
    if user_has_permission(user, VIEW):
        qd = queue(user)
        for key, en, n, url in (("hrm.er.mw.mine", "My open ER cases", len(qd["mine"]), "/hr/er/cases?owner=me&open=1"),
                                ("hrm.er.mw.overdue", "ER answers overdue", len(qd["overdue"]), "/hr/er/queue"),
                                ("hrm.er.mw.hearings", "Hearings this week", len(qd["hearings"]), "/hr/er/queue")):
            if n:
                out.append((key, en, n, url))
    rows = my_cases(user) or []
    n = len([r for r in rows if r["status"] == "awaiting_response" and not r["dp"]["responded"]])
    if n:
        out.append(("hrm.er.mw.answer", "HR cases waiting for my answer", n, "/hr/me/cases"))
    n = len([r for r in rows if r["decided_at"] and not r["dp"]["acknowledged"]])
    if n:
        out.append(("hrm.er.mw.ack", "HR decisions to acknowledge", n, "/hr/me/cases"))
    return out
