"""Lane D helpers shared by recruit and onboard: dates, money, identity keys,
bell, audit, people lookups and the glue to the HR workflow engine.

Engine calls (wf.start / wf.act) open and commit their own connection, so a
caller always commits its own writes BEFORE calling them (SQLite would block on
its own uncommitted write; PostgreSQL shares the request connection and commits it).
"""
import hashlib
import hmac
import json
import os
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.db import get_db, log_audit, utcnow
from app.hrm import contracts as k
from app.hrm import workflow as wf

RV, RM, RA = "hrm_recruit_view", "hrm_recruit_manage", "hrm_recruit_approve"
OV, OM, OA = "hrm_onboard_view", "hrm_onboard_manage", "hrm_onboard_approve"
SENSITIVE, AMOUNTS, EXPORT = "hrm_sensitive_view", "hrm_pay_amounts_view", "hrm_data_export"


def can(user, perm):
    from app.security import user_has_permission
    return bool(user) and user_has_permission(user, perm)


# ---- dates ---------------------------------------------------------------------
def today():
    """Today as a Cairo calendar day (attendance / joining / day-90 are Cairo days)."""
    try:
        from app.timefmt import now_local
        return now_local().date()
    except Exception:
        return datetime.now(timezone.utc).date()


def as_date(v):
    """'YYYY-MM-DD' -> date, anything else -> None (never raises)."""
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v or "").strip()[:10])
    except ValueError:
        return None


def add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    last = (date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(d.day, last))


def local_to_utc(v):
    """A <input type=datetime-local> value (Cairo wall clock) -> naive UTC text, or None."""
    s = str(v or "").strip().replace("T", " ")
    try:
        dt = datetime.strptime(s[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    try:
        from app.timefmt import TZ
        dt = dt.replace(tzinfo=TZ)
    except Exception:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=2)))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ---- money / numbers -----------------------------------------------------------
def money_in(v):
    """Form text -> Decimal string (0.01, ROUND_HALF_UP) or None when blank.
    Raises ValueError on garbage or a negative amount."""
    s = str(v or "").strip().replace(",", "")
    if not s:
        return None
    try:
        m = k.money(s)
    except (InvalidOperation, ValueError):
        raise ValueError("bad_amount")
    if not m.is_finite() or m < 0:          # NaN / Infinity first: comparing NaN raises
        raise ValueError("bad_amount")
    return str(m)


def int_in(v, lo=None, hi=None, default=None):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return default
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        return default
    return n


def text(v, n=500):
    return (str(v or "").strip()[:n]) or None


# ---- identity keys (ported from the HR package's candidate normalisers) ---------
def _fold_digits(s):
    return "".join(str(unicodedata.decimal(ch, ch)) for ch in s)


def norm_nid(raw):
    """One shape for an ID / passport number, None when it carries no identity.
    Letters are kept (passports), separators dropped, ASCII upper-cased; a value
    with no digit, or one repeated character ('0', 'N/A'), is no identity."""
    if raw is None:
        return None
    folded = _fold_digits(unicodedata.normalize("NFKC", str(raw))).replace("ـ", "")
    v = "".join(ch.upper() if ch.isascii() else ch for ch in folded if ch.isalnum())
    if not any(ch.isascii() and ch.isdigit() for ch in v) or len(set(v)) <= 1:
        return None
    return v


def norm_mobile(raw):
    """+20... for an Egyptian mobile, else the digits as typed (still a lookup key)."""
    s = _fold_digits(str(raw or "")).strip()
    if not s:
        return None
    plus = s.startswith("+") or s.startswith("00")
    d = re.sub(r"\D", "", s)
    if s.startswith("00"):
        d = d[2:]
    if re.fullmatch(r"01\d{9}", d):
        return "+20" + d[1:]
    if re.fullmatch(r"201\d{9}", d):
        return "+" + d
    return ("+" + d) if plus and d else (d or None)


def _pepper():
    """The national-ID HMAC key: TC_HRM_ID_PEPPER only (never derived from SECRET_KEY, so a
    session-secret rotation cannot silently break duplicate detection). Production without
    it -> None: no ID hash is made and the candidate form refuses the ID (nid_key_missing)."""
    key = os.getenv("TC_HRM_ID_PEPPER")
    if key:
        return key.encode()
    if os.getenv("TC_ENV", "development").lower() == "production":
        import logging
        logging.getLogger("tc.hrm").error("TC_HRM_ID_PEPPER is not set: candidate national IDs are refused")
        return None
    return b"tc-hrm-dev-only"


def nid_hash(n):
    key = _pepper() if n else None
    return hmac.new(key, n.encode("utf-8"), hashlib.sha256).hexdigest() if key else None


def pct(num, den):
    """Whole percent, Decimal ROUND_HALF_UP (the house rule; Python round() is half-even)."""
    return int((Decimal(num) * 100 / Decimal(den)).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if den else None


def half_up(v):
    return int(Decimal(v).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def local_date(ts):
    """Naive-UTC timestamp text -> its Cairo calendar date (None when blank / bad)."""
    if not ts:
        return None
    try:
        from app.timefmt import local
        return as_date(local(ts, clt=False))
    except Exception:
        return as_date(ts)


def mask_tail(last4):
    return ("•••• " + last4) if last4 else "—"


def age_on(birth, on):
    b = as_date(birth)
    if not b:
        return None
    return on.year - b.year - ((on.month, on.day) < (b.month, b.day))


# ---- settings / audit / bell ---------------------------------------------------
def setting(conn, key, default=None):
    try:
        r = conn.execute("SELECT value FROM hrm_settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r and r["value"] not in (None, "") else default
    except Exception:
        conn.rollback()
        return default


def set_setting(conn, key, value, user):
    now = utcnow()
    if conn.execute("SELECT key FROM hrm_settings WHERE key=?", (key,)).fetchone():
        conn.execute("UPDATE hrm_settings SET value=?, updated_at=?, updated_by=? WHERE key=?",
                     (value, now, user.get("username"), key))
    else:
        conn.execute("INSERT INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                     (key, value, now, user.get("username")))


def audit(user, action, detail=""):
    try:
        log_audit((user or {}).get("username"), action, str(detail)[:500])
    except Exception:
        pass


def bell(conn, usernames, title, message, link, ext_key=None):
    """Addressed bell rows, module 'hrm'; ext_key makes a reminder ring once per person."""
    now = utcnow()
    for u in sorted({u for u in usernames if u}):
        key = f"{ext_key}:{u}" if ext_key else None
        if key and conn.execute("SELECT id FROM notifications WHERE ext_key=?", (key,)).fetchone():
            continue
        conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, "
                     "created_at) VALUES ('info','hrm',?,?,?,?,?,?)", (title, message, u, link, key, now))


# ---- people --------------------------------------------------------------------
def user_row(conn, uid):
    if not uid:
        return None
    r = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return dict(r) if r else None


def users_with_perm(conn, perm):
    from app.security import user_has_permission
    return [dict(r) for r in conn.execute("SELECT * FROM users WHERE is_active=1").fetchall()
            if user_has_permission(dict(r), perm)]


def users_with_role(conn, *roles):
    ph = ",".join("?" * len(roles))
    return [dict(r) for r in conn.execute(f"SELECT * FROM users WHERE is_active=1 AND role IN ({ph})",
                                          roles).fetchall()]


def active_users(conn):
    return [dict(r) for r in conn.execute(
        "SELECT id, username, full_name, role, email FROM users WHERE is_active=1 ORDER BY full_name, username")]


def employee_of(conn, user):
    return wf._employee_of_user(conn, (user or {}).get("id"))


def user_of_employee(conn, emp_id):
    return wf._user_of_employee(conn, emp_id)


def is_line_manager(conn, user):
    """A direct manager is known from the reporting line, never from a role."""
    if not (user or {}).get("id"):
        return False
    try:      # one round trip: it also runs for the sidebar on every page
        return bool(conn.execute(
            "SELECT 1 " + wf._LINK + "AND u.id=? AND (EXISTS (SELECT 1 FROM prob_employees x WHERE "
            "x.manager_employee_id=e.id) OR EXISTS (SELECT 1 FROM hrm_departments d WHERE d.head_employee_id=e.id) "
            "OR EXISTS (SELECT 1 FROM hrm_sections s WHERE s.head_employee_id=e.id)) LIMIT 1",
            (user["id"],)).fetchone())
    except Exception:
        conn.rollback()
        return False


def org_names(conn, table):
    try:
        return {r["id"]: dict(r) for r in conn.execute(f"SELECT id, name_en, name_ar, name_tr FROM {table}")}
    except Exception:
        conn.rollback()
        return {}


# ---- workflow glue ---------------------------------------------------------------
def wf_open_tasks(inst_id):
    st = wf.state(inst_id) if inst_id else None
    tasks = (st or {}).get("open_tasks", [])
    if tasks:
        steps = {s["key"]: s for s in json.loads(st.get("definition_json") or "{}").get("steps", [])}
        for t in tasks:     # what the step's form may offer: a reject button, its yes/no flags
            s = steps.get(t["step_key"], {})
            t["can_reject"], t["sets"] = bool(s.get("on_reject")), list(s.get("sets") or [])
    return tasks, st


def wf_act(inst_id, task_id, user, decision, reason=None, data=None):
    """wf.act, but only on a task of THIS instance (no acting on someone else's
    case by posting another task id)."""
    if not inst_id:
        return {"ok": False, "error": "not_found"}
    conn = get_db()
    try:
        t = conn.execute("SELECT instance_id FROM hrm_wf_tasks WHERE id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    if not t or t["instance_id"] != inst_id:
        return {"ok": False, "error": "not_found"}
    return wf.act(task_id, user, decision, reason, data)


def wf_task_for(inst_id, step_key):
    tasks, _ = wf_open_tasks(inst_id)
    return next((t for t in tasks if t["step_key"] == step_key), None)


def wf_cancel(conn, inst_id, actor, reason):
    """Withdrawal / cancellation: the engine has no cancel verb, so close the
    instance and its open tasks the same way it closes one (logged)."""
    if not inst_id:
        return
    now = utcnow()
    n = conn.execute("UPDATE hrm_wf_instances SET status='cancelled', outcome='cancelled', current_step='end', "
                     "closed_at=?, updated_at=? WHERE id=? AND status='open'", (now, now, inst_id)).rowcount
    if n:
        conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'", (inst_id,))
        conn.execute("INSERT INTO hrm_wf_log (instance_id, from_step, to_step, action, actor, reason, at) "
                     "VALUES (?,?,?,?,?,?,?)", (inst_id, None, "end", "end:cancelled", actor, reason, now))


def wf_history(inst_id):
    return wf.history(inst_id) if inst_id else []


def jdump(v):
    return json.dumps(v, ensure_ascii=False)


# ---- the /hr/approvals inbox never acts on lane-D steps --------------------------
LANE_D_PROCESSES = ("p11_requisition", "p12_sourcing", "p13_selection", "p14_onboarding")


def record_url(task):
    """The page that owns this engine task, for the lane-D processes (their evidence
    gates live there: MPP match, shortlist, interviews, offer, checklist...); else None."""
    pk = (task or {}).get("process_key")
    if pk not in LANE_D_PROCESSES:
        return None
    sid = task.get("subject_id")
    if pk == "p14_onboarding":
        pid = json.loads(task.get("context_json") or "{}").get("plan_id")
        return f"/hr/onboarding/plans/{int(pid)}" if pid else "/hr/onboarding/plans"
    return {"p11_requisition": "/hr/recruit/requisitions/%d", "p12_sourcing": "/hr/recruit/vacancies/%d",
            "p13_selection": "/hr/recruit/applications/%d"}[pk] % int(sid)


def task_record_url(task_id):
    conn = get_db()
    try:
        r = conn.execute("SELECT i.process_key, i.subject_id, i.context_json FROM hrm_wf_tasks t JOIN "
                         "hrm_wf_instances i ON i.id=t.instance_id WHERE t.id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    return record_url(dict(r)) if r else None


def nav_hidden(user):
    """Sidebar keys to hide: 'My requisitions' / 'My hires' are for a reporting-line
    manager who has no HR recruitment / onboarding view (that view has its own entries)."""
    out = []
    if not can(user, "hrm_self"):
        return ()
    rv, ov = can(user, RV), can(user, OV)
    mgr = False
    if not (rv and ov):          # both keys are hidden anyway when the user has both views
        conn = get_db()
        try:
            f = wf.nav_facts(conn, user)
            mgr = f["reports"] or f["head"]
        except Exception:
            conn.rollback()
        finally:
            conn.close()
    if rv or not mgr:
        out.append("hrm_rec_mine")
    if ov or not mgr:
        out.append("hrm_onb_hires")
    if not mgr:                      # the team pages are a reporting-line manager's, whatever the role
        out += ["hrm_team_iv", "hrm_team_req"]
    return tuple(out)
