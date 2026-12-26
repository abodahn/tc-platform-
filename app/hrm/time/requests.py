"""Employee requests (deck P2.2): leave, permission, justification of an attendance exception.

submit() validates, reserves leave days in the ledger and starts workflow p22_request, in one transaction
(direct manager; > time.leave_hr_days also the HR manager). The close hook (_on_close, run by
the engine inside the deciding transaction) applies the outcome:
  approved  -> leave mirrored into ppl_leave (approved), exception justified, punches added
               for a missing-punch fix, the day rebuilt;
  rejected / cancelled -> the reservation is released; the exception is open again
               (rejected) and the employee is told.
Who may see what: own requests (verified employee link), the direct manager's team, or
hrm_time_view (inside their department scope). Functions that take `conn` never commit.
"""
import base64
from datetime import date, timedelta
from decimal import Decimal

from app.db import get_db, log_audit, utcnow
from app.hrm import contracts as k, workflow as wf
from app.hrm.dbx import bulk_insert
from app.security import user_has_permission

from . import constants as C
from . import devices as DV
from . import engine as E
from . import ledger as L

PROCESS = "p22_request"
MAX_DAYS = 365          # a longer leave needs a leave type with its own limit (max_days_per_request)
DOC_MAX_BYTES = 4 * 1024 * 1024
DOC_MIME = {"application/pdf": b"%PDF-", "image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}


# ---- who is who ------------------------------------------------------------------------
def my_employee(user):
    """The HR-verified employee row of this user, or None."""
    if not user or not user.get("hrm_link_verified"):
        return None
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM prob_employees WHERE user_id=? AND COALESCE(is_deleted,0)=0 "
                         "ORDER BY id LIMIT 1", (user["id"],)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def team(conn, mgr_emp_id):
    return E.employees(conn, manager_emp=mgr_emp_id) if mgr_emp_id else []


def scope_ids(conn, user):
    """None when the user's HR access covers everyone, else the employee ids of their department."""
    from app.hrm.core.services import dept_scope_sql
    sql, args = dept_scope_sql(user)
    if sql == "1=1":
        return None
    return {r["id"] for r in conn.execute(f"SELECT e.id FROM prob_employees e WHERE {sql}", args).fetchall()}


def in_scope(conn, user, emp_id):
    ids = scope_ids(conn, user)
    return ids is None or emp_id in ids


def can_enter_for(conn, user, emp, me=None, accounts=None):
    """May `user` enter a request for this employee (a prob_employees row)? T&A for anyone in their
    scope; HR personnel (scope) and the direct manager (own team) for a worker who has no account of
    their own. The approvals stay the normal ones, and the workflow never lets whoever entered a
    request decide it. A page over a whole team passes `me` (the user's own employee row) and
    `accounts` (the ids of the active accounts), read once."""
    from app.hrm.core.services import can_edit
    if not emp or emp["user_id"] == user["id"]:
        return False
    if user_has_permission(user, "hrm_time_manage"):
        return in_scope(conn, user, emp["id"])
    if (emp["user_id"] in accounts if accounts is not None else
            conn.execute("SELECT id FROM users WHERE id=? AND is_active=1", (emp["user_id"] or 0,)).fetchone()):
        return False
    me = me or my_employee(user)
    return bool(me and emp["manager_employee_id"] == me["id"]) or (can_edit(user) and in_scope(conn, user, emp["id"]))


def can_see_employee(conn, user, emp_id):
    if user_has_permission(user, "hrm_time_view") and in_scope(conn, user, emp_id):
        return True
    me = my_employee(user)
    if not me:
        return False
    if me["id"] == emp_id:
        return True
    r = conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return bool(r and r["manager_employee_id"] == me["id"])


# ---- catalogue ---------------------------------------------------------------------------
def leave_types(conn, active=True):
    sql = "SELECT * FROM hrm_leave_types" + (" WHERE active=1" if active else "") + " ORDER BY id"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def catalogue(conn):
    """The self-service items of this module (the HR product's /catalogue, time & leave part)."""
    # a type HR has not confirmed cannot be requested (validate refuses it): it is not offered
    items = [{"kind": "leave", "leave_type": t["code"], "type": t} for t in leave_types(conn)
             if t["status"] == "confirmed"]
    items += [{"kind": "permission", "leave_type": None, "type": None},
              {"kind": "justification", "leave_type": None, "type": None}]
    return items


# ---- validation ----------------------------------------------------------------------------
def count_days(conn, lt, d_from, d_to, half=False):
    """Days a leave consumes: working days (weekend + confirmed holidays excluded) or calendar
    days, per the type's basis. A half day is 0.5 of a single day."""
    wk, hol = E.calendar(conn)
    if lt and lt.get("count_basis") == "working":
        n = E._working_days(d_from, d_to, wk, hol)
    else:
        n = (d_to - d_from).days + 1
    if half:
        return Decimal("0.5") if n >= 1 and d_from == d_to else Decimal("0")
    return Decimal(n)


def days_by_year(conn, lt, a, b, half=False):
    """{year: days}: a leave over 31 December draws on the balance of each year."""
    return {y: count_days(conn, lt, max(a, date(y, 1, 1)), min(b, date(y, 12, 31)), half)
            for y in range(a.year, b.year + 1)}


def _closed_between(conn, a, b):
    return bool(conn.execute("SELECT id FROM hrm_att_periods WHERE status='closed' AND period>=? AND period<=?",
                             (E.period_of(a), E.period_of(b))).fetchone())


def read_doc(upload):
    """((name, mime, bytes) | None, error code | None) of an optional uploaded document."""
    if upload is None or not getattr(upload, "filename", ""):
        return None, None
    raw = upload.read(DOC_MAX_BYTES + 1)
    if len(raw) > DOC_MAX_BYTES:
        return None, "doc_too_big"
    mime = next((m for m, sig in DOC_MIME.items() if raw.startswith(sig)), None)     # what it is, not what it says
    return ((upload.filename[:120], mime, raw), None) if mime else (None, "doc_type")


def _overlap(conn, emp, a, b, skip_id=None):
    q = conn.execute("SELECT id FROM hrm_time_requests WHERE employee_id=? AND kind='leave' "
                     "AND status IN ('pending','approved') AND from_date<=? AND to_date>=?"
                     + (" AND id<>?" if skip_id else ""),
                     (emp, b.isoformat(), a.isoformat()) + ((skip_id,) if skip_id else ())).fetchone()
    if q:
        return True
    return bool(conn.execute("SELECT id FROM ppl_leave WHERE employee_id=? AND status IN ('pending','approved') "
                             "AND from_date<=? AND to_date>=?", (emp, b.isoformat(), a.isoformat())).fetchone())


def _refs(conn, many):
    n = int(conn.execute("SELECT COUNT(*) AS c FROM hrm_time_requests").fetchone()["c"] or 0)
    return [f"TR-{E.today().year}-{n + 1 + i:05d}" for i in range(many)]


def _people_reason(ref, rid):
    """What /people/leave may show: the reason typed in HR is often medical and stays in HR."""
    return f"HR request {ref or rid}"


def validate(conn, emp, form, on_behalf=False, has_doc=False):
    """-> (clean dict, None) or (None, error code). error codes are hrm.leave.err.* keys."""
    kind = (form.get("kind") or "").strip()
    if kind not in C.REQ_KINDS:
        return None, "bad_kind"
    reason = (form.get("reason") or "").strip()[:1000]
    today = E.today()
    out = {"kind": kind, "reason": reason, "employee_id": emp["id"], "leave_type": None, "half_day": 0,
           "from_time": None, "to_time": None, "minutes": None, "exception_id": None, "days": None, "reserve": []}
    exc = None
    if form.get("exception_id"):
        try:
            exc = conn.execute("SELECT * FROM hrm_att_exceptions WHERE id=? AND employee_id=?",
                               (int(form.get("exception_id")), emp["id"])).fetchone()
        except (TypeError, ValueError):
            exc = None
        if not exc:
            return None, "exception_not_found"
        if exc["status"] not in ("open", "rejected"):
            return None, "exception_handled"
        out["exception_id"] = exc["id"]
    if kind == "justification":
        if not exc:
            return None, "exception_required"
        if not reason:
            return None, "reason_required"
        d = E.as_date(exc["work_date"])
        out["from_date"] = out["to_date"] = d
        if exc["kind"] == "missing_punch":
            for f in ("from_time", "to_time"):
                v = (form.get(f) or "").strip()
                if v:
                    try:
                        E.hhmm(v)
                    except (ValueError, TypeError):
                        return None, "bad_time"
                    out[f] = v[:5]
            if not (out["from_time"] or out["to_time"]):
                return None, "time_required"
    else:
        a, b = E.as_date(form.get("from_date")), E.as_date(form.get("to_date") or form.get("from_date"))
        if not a or not b:
            return None, "dates_required"
        if b < a:
            return None, "end_before_start"
        if (b - a).days + 1 > MAX_DAYS * 10:            # a typing mistake, whatever the type allows
            return None, "range_too_long"
        # a linked exception must be the one these dates cover (it is what the approval clears)
        if exc and kind == "leave" and not (a <= E.as_date(exc["work_date"]) <= b):
            return None, "exception_not_found"
        if exc and kind == "permission" and (E.as_date(exc["work_date"]) != a or exc["kind"] not in ("late", "early_leave")):
            return None, "exception_not_found"
        # the past is open only to cover an exception, or for HR recording on someone's behalf
        if a < today and not exc and not on_behalf:
            return None, "start_in_past"
        if not reason and (a < today or kind == "permission"):
            return None, "reason_required"
        out["from_date"], out["to_date"] = a, b
        if kind == "permission":
            if a != b:
                return None, "permission_one_day"
            try:
                sh = E.day_plan(conn, a, [emp])[emp["id"]][1]
                fa, fb = E.interval_on_shift(a, form.get("from_time"), form.get("to_time"), sh)
            except (ValueError, TypeError, AttributeError):
                return None, "bad_time"
            m = int((fb - fa).total_seconds() // 60)
            if m <= 0:
                return None, "bad_time"
            out["from_time"], out["to_time"], out["minutes"] = form.get("from_time")[:5], form.get("to_time")[:5], m
        else:
            lt = conn.execute("SELECT * FROM hrm_leave_types WHERE code=? AND active=1",
                              ((form.get("leave_type") or "").strip(),)).fetchone()
            if not lt:
                return None, "type_unknown"
            lt = dict(lt)
            if lt["status"] != "confirmed":         # its basis, cap and pay status wait for HR
                return None, "type_blocked"
            half = 1 if form.get("half_day") in ("1", "on", "true") else 0
            years = days_by_year(conn, lt, a, b, bool(half))
            n = sum(years.values())
            if n <= 0:
                return None, "no_working_days"
            if lt.get("max_days_per_request") not in (None, ""):
                if n > k.days(lt["max_days_per_request"]):
                    return None, "max_days"
            elif (b - a).days + 1 > MAX_DAYS:
                return None, "range_too_long"
            if lt["requires_document"] and not has_doc:
                return None, "doc_required"
            if _overlap(conn, emp["id"], a, b):
                return None, "overlap"
            if lt["balance_tracked"]:
                from app.hrm.time.options import casual_source        # lane J: casual drawn from annual
                src = casual_source(conn, lt["code"])
                for y, d in years.items():
                    left = L.year_balance(conn, emp["id"], src, y)
                    if src != lt["code"]:        # drawn from annual: the type's own yearly band stays its cap
                        left = min(left, L.year_balance(conn, emp["id"], lt["code"], y)
                                   - drawn_from(conn, emp["id"], lt["code"], src, y))
                    if d > left:
                        return None, "insufficient_balance" if y == a.year else "next_year_balance"
                out["reserve"] = [(src, d, max(a, date(y, 1, 1))) for y, d in years.items() if d]
            out.update(leave_type=lt["code"], half_day=half, days=n)
    if _closed_between(conn, out["from_date"], out["to_date"]):
        return None, "period_closed"
    return out, None


def drawn_from(conn, emp_id, leave_type, src, year):
    """lane J: days of `leave_type` requests held on the `src` balance this year (reversals net)."""
    ids = {str(r["id"]) for r in conn.execute("SELECT id FROM hrm_time_requests WHERE employee_id=? AND leave_type=?",
                                              (emp_id, leave_type)).fetchall()}
    if not ids:
        return Decimal("0")
    return -sum((Decimal(r["days"]) for r in conn.execute(
        "SELECT days, ref FROM hrm_leave_ledger WHERE employee_id=? AND leave_type=? AND year=? AND ref LIKE 'treq:%'",
        (emp_id, src, int(year))).fetchall() if r["ref"].split(":")[1] in ids), Decimal("0"))


# ---- submit / cancel -------------------------------------------------------------------------
def submit(user, emp, form, on_behalf=False, upload=None):
    """-> (request_id, None) or (None, error code). The request, its reservation, its document and its
    workflow are one transaction: a failure leaves nothing behind to block the next try."""
    doc, err = read_doc(upload)
    if err:
        return None, err
    conn = get_db()
    try:
        L.lock(conn, emp["id"])         # two requests at once must not both fit the same balance
        v, err = validate(conn, emp, form, on_behalf, bool(doc))
        if err:
            conn.rollback()
            return None, err
        now = utcnow()
        cur = conn.execute(
            "INSERT INTO hrm_time_requests (ref, employee_id, kind, leave_type, from_date, to_date, half_day, days, "
            "from_time, to_time, minutes, exception_id, reason, status, requested_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)",
            (_refs(conn, 1)[0], emp["id"], v["kind"], v["leave_type"], v["from_date"].isoformat(), v["to_date"].isoformat(),
             v["half_day"], str(v["days"]) if v["days"] is not None else None, v["from_time"], v["to_time"],
             v["minutes"], v["exception_id"], v["reason"] or None, user["id"], now, now))
        rid = cur.lastrowid
        for src, n, on in v["reserve"]:                       # one entry per leave year
            L.reserve(conn, emp["id"], src, n, on, f"treq:{rid}", user.get("username"))
        if doc:
            conn.execute("INSERT INTO hrm_time_request_docs (request_id, file_name, mime, content_b64, uploaded_by, "
                         "uploaded_at) VALUES (?,?,?,?,?,?)",
                         (rid, doc[0], doc[1], base64.b64encode(doc[2]).decode(), user.get("username"), now))
        if v["exception_id"]:
            conn.execute("UPDATE hrm_att_exceptions SET status='requested', request_id=?, updated_at=? WHERE id=?",
                         (rid, now, v["exception_id"]))
        ctx = {"employee_id": emp["id"], "kind": v["kind"], "days": str(v["days"] or ""),
               "leave_type": v["leave_type"], "request_id": rid}
        inst_id, ring = wf.start(PROCESS, "time_request", rid, user, ctx, conn=conn)
        conn.execute("UPDATE hrm_time_requests SET wf_instance_id=? WHERE id=?", (inst_id, rid))
        conn.commit()
    except Exception:
        conn.rollback()
        import logging
        logging.getLogger(__name__).exception("time request not saved")
        return None, "save_failed"
    finally:
        conn.close()
    ring()
    _audit(user, "hrm_time_request_submit", f"request {rid} {v['kind']} employee {emp['id']}"
           + (" entered on their behalf" if on_behalf else ""))
    return rid, None


def _undo_submit(rid, user):
    conn = get_db()
    try:
        _finish(conn, rid, "cancelled", user.get("username"))
        conn.commit()
    finally:
        conn.close()


def cancel(user, rid):
    """The requester withdraws a pending request (the engine closes it; the hook releases)."""
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_time_requests WHERE id=?", (rid,)).fetchone()
    finally:
        conn.close()
    if not r:
        return "not_found"
    if r["status"] != "pending":
        return "not_pending"
    if r["requested_by"] != user["id"]:
        return "not_requester"
    if not r["wf_instance_id"]:
        _undo_submit(rid, user)
        return None
    res = wf.cancel(r["wf_instance_id"], user, "withdrawn")
    if not res["ok"]:
        return res["error"]
    _audit(user, "hrm_time_request_cancel", f"request {rid}")
    return None


# ---- the close hook --------------------------------------------------------------------------
def _finish(conn, rid, status, actor):
    r = conn.execute("SELECT * FROM hrm_time_requests WHERE id=?", (rid,)).fetchone()
    if not r or r["status"] != "pending":
        return None
    r = dict(r)
    now = utcnow()
    conn.execute("UPDATE hrm_time_requests SET status=?, decided_at=?, updated_at=? WHERE id=?",
                 (status, now, now, rid))
    ref = f"treq:{rid}"
    if status == "approved":
        if r["kind"] == "leave":
            n = k.days(r["days"] or 0)
            cur = conn.execute(
                "INSERT INTO ppl_leave (employee_id, leave_type, from_date, to_date, days, reason, status, approver, "
                "decided_at, balance_applied, hrm_request_id, created_by, created_at) "
                "VALUES (?,?,?,?,?,?,'approved',?,?,0,?,?,?)",
                (r["employee_id"], r["leave_type"], r["from_date"], r["to_date"], float(n), _people_reason(r["ref"], rid), actor,
                 now, rid, actor, now))
            conn.execute("UPDATE hrm_time_requests SET ppl_leave_id=? WHERE id=?", (cur.lastrowid, rid))
        if r["kind"] == "justification" and (r["from_time"] or r["to_time"]):
            d = E.as_date(r["from_date"])
            emps = E.employees(conn, [r["employee_id"]], since=d)
            sh = E.day_plan(conn, d, emps)[r["employee_id"]][1] if emps else None
            for t in (r["from_time"], r["to_time"]):
                if t:               # a night shift's 06:00 check-out is the next calendar day
                    conn.execute("INSERT OR IGNORE INTO hrm_punches (device_id, device_user, employee_id, ts, source, ref, "
                                 "created_at) VALUES (NULL, ?, ?, ?, 'regularisation', ?, ?)",
                                 (f"reg:{rid}", r["employee_id"], E.local_to_utc(E.at_on_shift(d, t, sh)), ref, now))
        if r["exception_id"]:
            conn.execute("UPDATE hrm_att_exceptions SET status='justified', decided_by=?, updated_at=? WHERE id=?",
                         (actor, now, r["exception_id"]))
        # past days already built are rebuilt (leave / permission / fixed punches change them)
        E.build_range(conn, r["from_date"], r["to_date"], [r["employee_id"]], actor)
        _bell_employee(conn, r, "Your HR request was approved", now)
    else:
        L.release(conn, ref, actor)
        if r["exception_id"]:
            conn.execute("UPDATE hrm_att_exceptions SET status=?, updated_at=? WHERE id=?",
                         ("rejected" if status == "rejected" else "open", now, r["exception_id"]))
    return r


def _on_close(conn, inst, status, outcome):
    if inst["subject_type"] != "time_request":
        return
    actor = conn.execute("SELECT actor FROM hrm_wf_log WHERE instance_id=? ORDER BY id DESC LIMIT 1",
                         (inst["id"],)).fetchone()
    _finish(conn, inst["subject_id"], {"completed": "approved"}.get(status, status),
            actor["actor"] if actor else "system")


wf.ON_CLOSE[PROCESS] = _on_close


# ---- bells -----------------------------------------------------------------------------------
def _bell_employee(conn, r, title_key, now):
    u = conn.execute("SELECT u.username FROM prob_employees e JOIN users u ON u.id=e.user_id "
                     "WHERE e.id=? AND u.is_active=1", (r["employee_id"],)).fetchone()
    if u:
        bell(conn, u["username"], f"hrm:treq:{r['id']}:{title_key}", title_key,
             f"{r.get('ref') or ''} {r['kind']} {r['from_date']}", f"/hr/me/time-requests/{r['id']}")


def bell(conn, username, ext_key, title, message, link):
    """One addressed bell row (module hrm), deduplicated on ext_key."""
    if conn.execute("SELECT id FROM notifications WHERE ext_key=?", (ext_key,)).fetchone():
        return
    conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, created_at) "
                 "VALUES ('info','hrm',?,?,?,?,?,?)", (title, message, username, link, ext_key, utcnow()))


def bell_many(conn, rows):
    """bell() for many people at once. rows: [(username, ext_key, title, message, link)]."""
    keys, have, now = [r[1] for r in rows], set(), utcnow()
    for i in range(0, len(keys), 900):
        part = keys[i:i + 900]
        have |= {r["ext_key"] for r in conn.execute(
            f"SELECT ext_key FROM notifications WHERE ext_key IN ({','.join('?' * len(part))})", part).fetchall()}
    bulk_insert(conn, "notifications", ["severity", "module", "title", "message", "target_user", "link", "ext_key",
                                        "created_at"],
                [("info", "hrm", title, message, who, link, key, now) for who, key, title, message, link in rows
                 if key not in have])


def bell_new_exceptions(conn, new):
    """After a build: tell each linked employee about each new exception (once)."""
    if not new:
        return
    names = {r["id"]: r["username"] for r in conn.execute(
        "SELECT id, username FROM users WHERE is_active=1 AND hrm_link_verified=1").fetchall()}
    bell_many(conn, [(names[e["user_id"]], f"hrm:exc:{xid}", "New attendance exception to explain",
                      kind.replace("_", " "), "/hr/me/attendance") for e, kind, xid in new if e.get("user_id") in names])


def bell_role(conn, role, ext_key, title, message, link):
    for r in conn.execute("SELECT username FROM users WHERE is_active=1 AND role=?", (role,)).fetchall():
        bell(conn, r["username"], f"{ext_key}:{r['username']}", title, message, link)


def _audit(user, action, detail):
    try:
        log_audit(user.get("username"), action, detail)
    except Exception:
        pass


# ---- reads -----------------------------------------------------------------------------------
_REQ_SQL = ("SELECT r.*, e.employee_code, e.employee_name, e.department, e.manager_employee_id "
            "FROM hrm_time_requests r JOIN prob_employees e ON e.id = r.employee_id ")


def list_requests(conn, emp_ids=None, status=None):
    sql, args = _REQ_SQL + "WHERE 1=1", []
    if emp_ids is not None:
        if not emp_ids:
            return []
        sql += " AND r.employee_id IN (%s)" % ",".join(map(str, map(int, emp_ids)))
    if status:
        sql += " AND r.status=?"
        args.append(status)
    return [dict(r) for r in conn.execute(sql + " ORDER BY r.id DESC", args).fetchall()]


def get_request(conn, rid):
    r = conn.execute(_REQ_SQL + "WHERE r.id=?", (rid,)).fetchone()
    return dict(r) if r else None


def open_task_for(user, wf_instance_id):
    """The open workflow task on this request that `user` may act on now (or None)."""
    if not wf_instance_id:
        return None
    return next((t for t in wf.pending_for(user) if t["instance_id"] == wf_instance_id), None)


def balances(conn, emp_id, year):
    out = []
    for t in leave_types(conn):
        if not t["balance_tracked"]:
            continue
        s = L.year_summary(conn, emp_id, t["code"], year)
        out.append({"type": t, **s})
    return out


def my_work_items(user):
    """/my-work: my open exceptions (verified employee only) + the T&A queue size."""
    out = {"excs": [], "queue_n": 0}
    me = my_employee(user)
    conn = get_db()
    try:
        if me:
            out["excs"] = [dict(r) for r in conn.execute(
                "SELECT id, kind, work_date FROM hrm_att_exceptions WHERE employee_id=? AND status IN ('open','rejected') "
                "AND work_date>=? ORDER BY work_date DESC LIMIT 8",
                (me["id"], (E.today() - timedelta(days=31)).isoformat())).fetchall()]
        if user_has_permission(user, "hrm_time_manage"):
            from app.hrm.core.services import dept_scope_sql
            since = (E.today() - timedelta(days=31)).isoformat()
            scope, args = dept_scope_sql(user)
            for sql, first in (("SELECT COUNT(*) AS c FROM hrm_att_exceptions x JOIN prob_employees e ON e.id=x.employee_id "
                                "WHERE x.status='open' AND x.work_date>=? AND ", [since]),
                               ("SELECT COUNT(*) AS c FROM hrm_overtime o JOIN prob_employees e ON e.id=o.employee_id "
                                "WHERE o.status='pending' AND ", [])):
                out["queue_n"] += int(conn.execute(sql + scope, first + args).fetchone()["c"] or 0)
    finally:
        conn.close()
    return out


def absent_in_row(conn, user, least=2):
    """[{employee, first_day, last_day, n}]: who has not come to work since their last worked day, `least` working
    days or more, open months included. Rest days, holidays, approved leave and an absence HR
    accepted (justified / waived) neither count nor break the row. Longest first."""
    from app.hrm.core.services import dept_scope_sql
    scope, args = dept_scope_sql(user)
    # shortcut: only people whose last absence is in the past 31 days (the page says so); widen it
    # if somebody who vanished longer ago and never left the books must stay on the list
    since = (E.today() - timedelta(days=31)).isoformat()
    return [dict(r) for r in conn.execute(
        "SELECT e.id, e.employee_code, e.employee_name, e.department, MIN(a.work_date) AS first_day, "
        "MAX(a.work_date) AS last_day, "
        "COUNT(*) AS n FROM ppl_attendance a JOIN prob_employees e ON e.id=a.employee_id "
        "LEFT JOIN hrm_att_exceptions x ON x.employee_id=a.employee_id AND x.work_date=a.work_date AND x.kind='absence' "
        "LEFT JOIN (SELECT employee_id, MAX(work_date) AS d FROM ppl_attendance WHERE status IN ('present','late','mission') "
        "GROUP BY employee_id) w ON w.employee_id=a.employee_id "
        "WHERE a.status='absent' AND COALESCE(x.status,'open') NOT IN ('justified','waived') AND a.work_date>COALESCE(w.d,'') "
        "AND COALESCE(e.is_deleted,0)=0 AND COALESCE(e.active,1)=1 "
        f"AND COALESCE(e.employment_status,'active') NOT IN ('exited','draft') AND {scope} "
        "GROUP BY e.id, e.employee_code, e.employee_name, e.department HAVING COUNT(*)>=? AND MAX(a.work_date)>=? "
        "ORDER BY COUNT(*) DESC, e.employee_code", args + [least, since]).fetchall()]


def absent_count(user):
    """For the desks: how many are on that list, from the first warning day once Legal has confirmed one."""
    from app.hrm.time.options import active
    conn = get_db()
    try:
        return len(absent_in_row(conn, user, E._int(active(conn).get("time.opt.absent_warn_days"), 0) or 2))
    finally:
        conn.close()


def _rights(conn, user, r):
    """(manage, own) on a request: T&A corrects other people's leave, never their own. A leave the
    company booked for everybody (approved without a workflow) is not the employee's to take back."""
    e = conn.execute("SELECT user_id FROM prob_employees WHERE id=?", (r["employee_id"],)).fetchone()
    own = bool(e and e["user_id"] == user["id"])
    return (user_has_permission(user, "hrm_time_manage") and not own and in_scope(conn, user, r["employee_id"]),
            own and bool(user.get("hrm_link_verified")) and bool(r["wf_instance_id"]))


def _withdraw(conn, rows, who):
    """Take back these approved leaves: status, the days each still holds, the ppl_leave copy, then the days
    already past are judged by their punches again. The caller checks rights and closed months.
    -> {request id: days given back}, only those that were still approved."""
    now, ids, got = utcnow(), [r["id"] for r in rows], set()
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        # first the status, then the days: a second click finds nothing approved to give back
        got |= {r["id"] for r in conn.execute(
            "UPDATE hrm_time_requests SET status='cancelled', updated_at=? WHERE status='approved' AND id IN "
            f"({','.join('?' * len(part))}) RETURNING id", [now] + part).fetchall()}
    rows = [r for r in rows if r["id"] in got]
    if not rows:
        return {}
    held = L.held_many(conn, {r["id"]: r["employee_id"] for r in rows})
    back = [(r, lt, y, n) for r in rows for (lt, y), n in held[r["id"]].items() if n > 0]
    bulk_insert(conn, "hrm_leave_ledger", ["employee_id", "leave_type", "year", "entry_kind", "days", "entry_date", "ref",
                                           "created_by", "created_at"],
                [(r["employee_id"], lt, y, "adjust", str(k.days(n)),
                  max(E.as_date(r["from_date"]), date(y, 1, 1)).isoformat(), f"treq:{r['id']}:revoke{L.REVERSE}", who, now)
                 for r, lt, y, n in back])
    for lt, y in {(lt, y) for _, lt, y, _ in back}:
        L.sync_many(conn, lt, y, {r["employee_id"] for r, t, yy, _ in back if (t, yy) == (lt, y)})
    E._by_ids(conn, f"UPDATE ppl_leave SET status='cancelled', decided_at='{now}' WHERE id IN ({{ids}})",
              [r["ppl_leave_id"] for r in rows if r["ppl_leave_id"]])
    out = E.build_range(conn, min(r["from_date"] for r in rows), max(r["to_date"] for r in rows),
                        {r["employee_id"] for r in rows}, who)
    bell_new_exceptions(conn, out["new_exceptions"])
    return {r["id"]: sum(held[r["id"]].values(), Decimal("0")) for r in rows}


def revoke(user, rid, reason):
    """Withdraw an APPROVED leave that is no longer needed: every day still held comes back
    (net of any shorten), the ppl_leave mirror is cancelled and past days are rebuilt.
    The employee / requester may do it before the first day; T&A (hrm_time_manage) at any
    time while every month it touches is open — never for their own leave. -> error code or None."""
    reason = (reason or "").strip()[:500]
    if not reason:
        return "reason_required"
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_time_requests WHERE id=?", (rid,)).fetchone()
        if not r:
            return "not_found"
        r = dict(r)
        manage, own = _rights(conn, user, r)
        if not (manage or own or r["requested_by"] == user["id"]):
            return "not_requester"
        if r["kind"] != "leave" or r["status"] != "approved":
            return "not_approved"
        a, b = E.as_date(r["from_date"]), E.as_date(r["to_date"])
        if a <= E.today() and not manage:
            return "revoke_started"
        if _closed_between(conn, a, b):
            return "period_closed"
        done = _withdraw(conn, [r], user.get("username"))
        if rid not in done:
            conn.rollback()
            return "not_approved"
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_time_request_revoke", f"request {rid}: {done[rid]} day(s) back: {reason}")
    return None


# ---- collective leave (a shutdown charged to everybody's balance) ---------------------------------
def collective_types(conn):
    """The types a shutdown can be charged to: confirmed, with a balance of their own."""
    from app.hrm.time.options import casual_source
    return [t for t in leave_types(conn) if t["status"] == "confirmed" and t["balance_tracked"]
            and not t["requires_document"] and casual_source(conn, t["code"]) == t["code"]]


def collective_plan(conn, user, form):
    """Who a leave for a whole department (or everybody in the user's scope) can be booked for, and who
    is left out and why. Reads only, one query per table. -> (plan, None) or (None, error code)."""
    lt = next((t for t in collective_types(conn) if t["code"] == form.get("leave_type")), None)
    a, b = E.as_date(form.get("from_date")), E.as_date(form.get("to_date"))
    if not lt:
        return None, "type_unknown"
    if not a or not b:
        return None, "dates_required"
    if b < a:
        return None, "end_before_start"
    if (b - a).days + 1 > MAX_DAYS:
        return None, "range_too_long"
    years = {y: d for y, d in days_by_year(conn, lt, a, b).items() if d}
    n = sum(years.values(), Decimal("0"))
    if n <= 0:
        return None, "no_working_days"
    if lt["max_days_per_request"] not in (None, "") and n > k.days(lt["max_days_per_request"]):
        return None, "max_days"
    if _closed_between(conn, a, b):
        return None, "period_closed"
    dept = form.get("dept") or ""
    emps = [e for e in E.employees(conn, scope_ids(conn, user)) if not dept or (e["department"] or "") == dept]
    gone = E.exited_on(conn, {e["id"] for e in emps})
    span = (b.isoformat(), a.isoformat())
    busy = {r["employee_id"] for sql in (
        "SELECT employee_id FROM hrm_time_requests WHERE kind='leave' AND status IN ('pending','approved') "
        "AND from_date<=? AND to_date>=?",
        "SELECT employee_id FROM ppl_leave WHERE status IN ('pending','approved') AND from_date<=? AND to_date>=?")
        for r in conn.execute(sql, span).fetchall()}
    away = {r["employee_id"] for r in conn.execute(          # at work elsewhere: the days are mission days
        "SELECT employee_id FROM hrm_trv_requests WHERE status='booked' AND depart_date<=? AND return_date>=?", span).fetchall()}
    left = {}
    for r in conn.execute("SELECT employee_id, year, days FROM hrm_leave_ledger WHERE leave_type=? AND year>=? AND year<=?",
                          (lt["code"], a.year, b.year)).fetchall():
        key = (r["employee_id"], int(r["year"]))
        left[key] = left.get(key, Decimal("0")) + Decimal(r["days"])
    get, skip = [], []
    for e in emps:
        short = next((left.get((e["id"], y), Decimal("0")) for y, d in years.items()
                      if d > left.get((e["id"], y), Decimal("0"))), None)
        why = ("own" if e["user_id"] == user["id"] else
               "not_employed" if not (E.employed_on(e, a, gone) and E.employed_on(e, b, gone)) else
               "overlap" if e["id"] in busy else "trip" if e["id"] in away else "balance" if short is not None else None)
        if why:
            skip.append({"e": e, "why": why, "left": short if why == "balance" else None})
        else:
            get.append(e)
    return {"lt": lt, "from": a, "to": b, "dept": dept, "days": n, "years": years, "people": get, "skip": skip}, None


def collective_commit(user, form):
    """Book it: for everyone on the plan the same rows as an approved request (request, ledger entry,
    ppl_leave), so shorten / revoke work on each of them. All or nothing. -> (plan, error code)."""
    reason = (form.get("reason") or "").strip()[:1000]
    if not reason:
        return None, "reason_required"
    conn = get_db()
    try:
        # hold the balances first: the same button pressed twice then finds the leave already booked
        E._by_ids(conn, "UPDATE prob_employees SET id=id WHERE id IN ({ids})",
                  sorted(e["id"] for e in E.employees(conn, scope_ids(conn, user))))
        plan, err = collective_plan(conn, user, form)
        if err:
            conn.rollback()
            return None, err
        now, who, code = utcnow(), user.get("username"), plan["lt"]["code"]
        a, b, ids = plan["from"], plan["to"], [e["id"] for e in plan["people"]]
        new = [dict(r) for r in bulk_insert(conn, "hrm_time_requests", [
            "ref", "employee_id", "kind", "leave_type", "from_date", "to_date", "half_day", "days", "reason", "status",
            "requested_by", "decided_at", "created_at", "updated_at"],
            [(ref, i, "leave", code, a.isoformat(), b.isoformat(), 0, str(plan["days"]), reason, "approved", user["id"],
              now, now, now) for ref, i in zip(_refs(conn, len(ids)), ids)], "RETURNING id, ref, employee_id")]
        bulk_insert(conn, "hrm_leave_ledger", ["employee_id", "leave_type", "year", "entry_kind", "days", "entry_date",
                                               "ref", "created_by", "created_at"],
                    [(r["employee_id"], code, y, "taken", str(-k.days(d)), max(a, date(y, 1, 1)).isoformat(),
                      f"treq:{r['id']}", who, now) for r in new for y, d in plan["years"].items()])
        bulk_insert(conn, "ppl_leave", ["employee_id", "leave_type", "from_date", "to_date", "days", "reason", "status",
                                        "approver", "decided_at", "balance_applied", "hrm_request_id", "created_by",
                                        "created_at"],
                    [(r["employee_id"], code, a.isoformat(), b.isoformat(), float(plan["days"]),
                      _people_reason(r["ref"], r["id"]), "approved", who, now, 0, r["id"], who, now) for r in new])
        E._by_ids(conn, "UPDATE hrm_time_requests SET ppl_leave_id=(SELECT MIN(p.id) FROM ppl_leave p WHERE "
                        "p.hrm_request_id=hrm_time_requests.id) WHERE id IN ({ids})", [r["id"] for r in new])
        for y in plan["years"]:
            L.sync_many(conn, code, y, ids)
        if ids:                 # the days already past are rebuilt, as for one request
            E.build_range(conn, a, b, ids, who)
        names = {r["id"]: r["username"] for r in conn.execute(
            "SELECT e.id, u.username FROM prob_employees e JOIN users u ON u.id=e.user_id WHERE u.is_active=1").fetchall()}
        bell_many(conn, [(names[r["employee_id"]], f"hrm:treq:{r['id']}:collective", "Collective leave booked for you",
                          f"{a} - {b}", f"/hr/me/time-requests/{r['id']}") for r in new if r["employee_id"] in names])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_leave_collective", f"{code} {a}..{b} ({plan['days']} days each), department {plan['dept'] or 'all'}: "
                                         f"booked for {len(ids)}, left out {len(plan['skip'])}: {reason}")
    return plan, None


_BOOKED = "r.kind='leave' AND r.wf_instance_id IS NULL AND r.status='approved'"    # no workflow = booked by the company


def collective_bookings(conn, user, limit=20):
    """The collective leaves people of the user's scope still hold, newest first. One booking = the rows
    written at the same moment by the same person for the same type and first day; `id` names it."""
    from app.hrm.core.services import dept_scope_sql
    scope, args = dept_scope_sql(user)
    return [dict(r) for r in conn.execute(
        "SELECT MIN(r.id) AS id, r.leave_type, r.from_date, MAX(r.to_date) AS to_date, MAX(r.reason) AS reason, COUNT(*) AS n "
        f"FROM hrm_time_requests r JOIN prob_employees e ON e.id=r.employee_id WHERE {_BOOKED} AND {scope} "
        "GROUP BY r.created_at, r.requested_by, r.leave_type, r.from_date ORDER BY MIN(r.id) DESC LIMIT ?",
        args + [limit]).fetchall()]


def collective_withdraw(user, rid, reason):
    """Withdraw a collective leave for everybody of the user's scope who still holds it; rid is any request of
    it. A closed month and the user's own leave stay. All or nothing. -> ({"back": n, "kept": n}, error code)."""
    reason = (reason or "").strip()[:500]
    if not reason:
        return None, "reason_required"
    conn = get_db()
    try:
        g = conn.execute("SELECT * FROM hrm_time_requests WHERE id=? AND kind='leave' AND wf_instance_id IS NULL",
                         (rid,)).fetchone()
        ids = scope_ids(conn, user)
        if not g or (ids is not None and g["employee_id"] not in ids):
            return None, "not_found"
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM hrm_time_requests r WHERE {_BOOKED} AND created_at=? AND requested_by=? AND leave_type=? AND "
            "from_date=? ORDER BY id", (g["created_at"], g["requested_by"], g["leave_type"], g["from_date"])).fetchall()
            if ids is None or r["employee_id"] in ids]
        people = {r["id"]: r for r in conn.execute(
            "SELECT e.id, e.user_id, u.username FROM prob_employees e JOIN users u ON u.id=e.user_id "
            "WHERE u.is_active=1").fetchall()}
        shut = {t: _closed_between(conn, E.as_date(g["from_date"]), E.as_date(t)) for t in {r["to_date"] for r in rows}}
        take = [r for r in rows if not shut[r["to_date"]]
                and (people.get(r["employee_id"]) or {"user_id": None})["user_id"] != user["id"]]
        done = _withdraw(conn, take, user.get("username"))
        if not done:
            conn.rollback()
            return None, "period_closed" if rows and all(shut.values()) else "not_approved"
        bell_many(conn, [(people[r["employee_id"]]["username"], f"hrm:treq:{r['id']}:collective_off",
                          "Collective leave withdrawn", f"{r['from_date']} - {r['to_date']}", f"/hr/me/time-requests/{r['id']}")
                         for r in take if r["id"] in done and r["employee_id"] in people])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    n = {"back": len(done), "kept": len(rows) - len(done)}
    _audit(user, "hrm_leave_collective_withdraw", f"{g['leave_type']} from {g['from_date']}: approved -> cancelled for "
                                                  f"{n['back']}, {n['kept']} kept: {reason}")
    return n, None


def link_waiting_punches(conn, by):
    """Every device: the stored punches whose clock number now belongs to somebody are linked and
    their days rebuilt. -> number of punches."""
    linked = set()
    for d in conn.execute("SELECT id FROM hrm_devices").fetchall():
        linked |= DV.link_waiting(conn, d["id"])
    if linked:
        days = sorted(E.utc_to_local(ts).date() for _, ts in linked)
        out = E.build_range(conn, days[0] - timedelta(days=1), days[-1], {e for e, _ in linked}, by)
        bell_new_exceptions(conn, out["new_exceptions"])
    return len(linked)


def run_daily_build(day=None):
    """Once per Cairo day (the background pass / cron tick, any worker): rebuild the last
    DAILY_BUILD_DAYS days for everyone, so a no-show becomes an exception the employee can
    explain the next morning instead of surfacing at the month close. -> days built (0 = done)."""
    t = day or E.today()
    conn = get_db()
    try:
        conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?, '', ?, 'system')",
                     (C.DAILY_BUILD_KEY, utcnow()))
        got = conn.execute("UPDATE hrm_settings SET value=?, updated_at=? WHERE key=? AND COALESCE(value,'')<>?",
                           (t.isoformat(), utcnow(), C.DAILY_BUILD_KEY, t.isoformat())).rowcount
        if not got:              # already ran today (or another worker holds it)
            conn.commit()
            return 0
        link_waiting_punches(conn, "daily")          # numbers HR typed or imported since yesterday
        out = E.build_range(conn, t - timedelta(days=C.DAILY_BUILD_DAYS), t - timedelta(days=1), by="daily")
        bell_new_exceptions(conn, out["new_exceptions"])
        conn.commit()            # the claim and the build land together, or neither
        return out["days"]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def shorten(user, rid, new_end, reason):
    """Bring an approved leave's end forward (came back early) and credit back the untaken days
    as one ledger entry. Self-service cannot reach back past today; T&A (hrm_time_manage) can.
    -> error code or None."""
    reason = (reason or "").strip()[:500]
    if not reason:
        return "reason_required"
    new_end = E.as_date(new_end)
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_time_requests WHERE id=?", (rid,)).fetchone()
        if not r:
            return "not_found"
        r = dict(r)
        manage, own = _rights(conn, user, r)
        if not (manage or own or r["requested_by"] == user["id"]):
            return "not_requester"
        if r["kind"] != "leave" or r["status"] != "approved":
            return "not_approved"
        a, b = E.as_date(r["from_date"]), E.as_date(r["to_date"])
        if not new_end or new_end < a:
            return "end_before_start"
        if new_end >= b:
            return "shorten_only"
        if new_end < E.today() and not manage:
            return "shorten_past"
        if _closed_between(conn, new_end + timedelta(days=1), b):
            return "period_closed"
        lt = dict(conn.execute("SELECT * FROM hrm_leave_types WHERE code=?", (r["leave_type"],)).fetchone())
        old_n = k.days(r["days"] or 0)
        new_n = count_days(conn, lt, a, new_end, bool(r["half_day"]))
        if new_n <= 0:
            return "no_working_days"
        back = old_n - new_n
        if back <= 0:
            return "no_change"
        now = utcnow()
        if not conn.execute("UPDATE hrm_time_requests SET to_date=?, days=?, updated_at=? WHERE id=? AND "
                            "status='approved' AND to_date=?",
                            (new_end.isoformat(), str(new_n), now, rid, r["to_date"])).rowcount:
            conn.rollback()
            return "not_approved"
        keep = days_by_year(conn, lt, a, new_end, bool(r["half_day"]))
        for (src, y), n in L.held(conn, rid).items():       # nothing held = the type keeps no balance
            if n > keep.get(y, 0):
                L.entry(conn, r["employee_id"], src, "adjust", n - keep.get(y, 0), max(a, date(y, 1, 1)),
                        f"treq:{rid}:shorten:{new_end.isoformat()}{L.REVERSE}", user.get("username"))
        if r["ppl_leave_id"]:
            conn.execute("UPDATE ppl_leave SET to_date=?, days=? WHERE id=?", (new_end.isoformat(), float(new_n),
                                                                               r["ppl_leave_id"]))
        E.build_range(conn, new_end + timedelta(days=1), b, [r["employee_id"]], user.get("username"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(user, "hrm_time_request_shorten", f"request {rid} to {new_end} (+{back} day(s) back){': ' + reason}"
           + (" — back-dated by T&A" if new_end < E.today() else ""))
    return None
