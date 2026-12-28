"""HR lane A — employee file (P2.1), self-service, directory, org chart, contracts.

prob_employees is the employee master (phase 0 added the HR columns). Who sees what:
  * 'hr'   — hrm_core_view (limited to users.scope_department when set)
  * 'team' — a direct manager (verified link, prob_employees.manager_employee_id)
  * 'self' — the employee's own record (verified link)
National ID / bank account are encrypted (pii.py) and masked unless hrm_sensitive_view;
salary amounts need hrm_pay_amounts_view. Writers refuse to edit their own file.
Every function that takes `conn` never commits; the route owns the transaction.
"""
import json
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm import services as p0
from app.hrm import workflow as wf
from app.hrm.schema import _norm
from app.security import user_has_permission, user_permissions

from . import pii

EDIT_PERMS = ("hrm_core_manage", "hrm_changes_manage")   # hrm_core_manage (HR admin / manager) + hrm_changes_manage (personnel)
GENDERS = ("m", "f")
MARITAL = ("single", "married", "divorced", "widowed")
CONTRACT_TYPES = ("fixed_term", "indefinite", "probationary")
TERMED = ("fixed_term", "probationary")
BANK_CHANNELS = ("bank", "nbe_card", "cash")
STAT_KINDS = ("si", "labour_office")
DOC_STATUSES = ("missing", "received", "verified", "waived")
EMP_STATUSES = ("draft", "active", "exited")
DOC_MAX_BYTES = 4 * 1024 * 1024
# stored type = what the bytes are, never what the browser says
DOC_MAGIC = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))
TEMP_CODE = "NEW-"      # recruitment opens a hire's file under this code until HR gives the real one
# current P2.1 step -> prob_employees.file_status
FILE_STATUS = {"open_file": "open", "master_data": "open", "docs_check": "open",
               "missing_docs": "pending_docs", "it_account": "pending_it",
               "pm_approval": "pending_approval", "social_insurance": "pending_registration"}
ORG_FK = ("dept_id", "section_id", "job_id", "grade_id", "cost_center_id", "location_id",
          "manager_employee_id")
ORG_TABLE = {"dept_id": "hrm_departments", "section_id": "hrm_sections", "job_id": "hrm_jobs",
             "grade_id": "hrm_grades", "cost_center_id": "hrm_cost_centers", "location_id": "hrm_locations"}


class Err(Exception):
    """A user-facing refusal; .code is an i18n key."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


# ---- small helpers ----------------------------------------------------------------
def today():
    from app.timefmt import now_local
    return now_local().date()


def iso(v, required=False):
    """'YYYY-MM-DD' from a form/cell value, or None. Accepts D/M/YYYY too."""
    s = str(v or "").strip()[:10]
    if not s:
        if required:
            raise Err("hrm.core.err.date")
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            from datetime import datetime
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    raise Err("hrm.core.err.date")


def dec(v):
    """Decimal from a typed / spreadsheet number ('1,250.50', '1.250,50', '5000 EGP'), or None."""
    s = "".join(ch for ch in k.western(v) if ch.isdigit() or ch in ".,-")
    if not s.strip("-.,"):
        return None
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = s.replace(",", "") if len(tail) == 3 else head.replace(",", "") + "." + tail
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def to_int(v):
    try:
        return int(v) if str(v).strip() not in ("", "None") else None
    except (TypeError, ValueError):
        return None


def setting(key, default=""):
    return wf._settings().get(key, default)


def audit(conn, user, action, detail):
    """Audit row inside the caller's transaction (db.log_audit commits: unsafe mid-transaction)."""
    conn.execute("INSERT INTO audit_logs (username, action, detail, ip, created_at) VALUES (?,?,?,?,?)",
                 ((user or {}).get("username") or "system", action, str(detail)[:2000], "", utcnow()))


def bell(conn, title, message, link, ext_key=None, target_user=None, severity="info"):
    """HR bell row (module hrm). With no target_user it reaches the hrm owners (bell_scope)."""
    if ext_key and conn.execute("SELECT id FROM notifications WHERE ext_key=?", (ext_key,)).fetchone():
        return False
    conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, "
                 "created_at) VALUES (?,?,?,?,?,?,?,?)",
                 (severity, "hrm", title, message, target_user, link, ext_key, utcnow()))
    return True


def bell_hr(conn, title, message, link, ext_key, severity="warning"):
    """The hrm owners (broadcast) and the Personnel users, who do the daily work but are not owners."""
    n = bell(conn, title, message, link, ext_key, severity=severity)
    for r in conn.execute("SELECT username FROM users WHERE is_active=1 AND role IN ('hr_personnel','hr_personnel_manager')"
                          ).fetchall():
        bell(conn, title, message, link, f"{ext_key}:{r['username']}", r["username"], severity)
    return n


def username_of_employee(conn, emp_id):
    uid = wf._user_of_employee(conn, emp_id)
    r = uid and conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
    return r["username"] if r else None


# ---- who may see whom ---------------------------------------------------------------
def my_employee_id(user, conn=None):
    if not user:
        return None
    own = conn is None
    conn = conn or get_db()
    try:
        return wf._employee_of_user(conn, user["id"])
    finally:
        if own:
            conn.close()


def can_edit(user):
    return user_has_permission(user, EDIT_PERMS)


def dept_scope_sql(user, alias="e"):
    """(sql, params): users.scope_department on prob_employees `alias` ('1=1' when unscoped)."""
    dept = (user.get("scope_department") or "").strip()
    if dept and "*" not in user_permissions(user):
        return (f"(LOWER(TRIM({alias}.department))=LOWER(?) OR {alias}.dept_id IN "
                "(SELECT id FROM hrm_departments WHERE LOWER(TRIM(name_en))=LOWER(?)))", [dept, dept])
    return "1=1", []


def scope_sql(user, alias="e", me=None):
    """(sql, params, level) limiting prob_employees rows to what `user` may list."""
    if user_has_permission(user, "hrm_core_view") or can_edit(user):
        return dept_scope_sql(user, alias) + ("hr",)
    if me:
        return f"{alias}.manager_employee_id=?", [me], "team"
    return "1=0", [], None


def access(user, emp, conn=None):
    """'hr' / 'team' / 'self' / None for one employee row (dict)."""
    if not emp or not user:
        return None
    own = conn is None
    conn = conn or get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        if me and me == emp["id"]:
            return "self"
        sql, params, level = scope_sql(user, "e", me)
        if level and conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}",
                                  [emp["id"]] + params).fetchone():
            return level
        return None
    finally:
        if own:
            conn.close()


def has_team(user):
    me = my_employee_id(user)
    if not me:
        return False
    conn = get_db()
    try:
        return bool(conn.execute("SELECT 1 FROM prob_employees WHERE manager_employee_id=? "
                                 "AND COALESCE(is_deleted,0)=0 LIMIT 1", (me,)).fetchone())
    finally:
        conn.close()


# ---- reading employees ------------------------------------------------------------
_EMP_SQL = """SELECT e.*,
  d.name_en AS d_en, d.name_ar AS d_ar, d.name_tr AS d_tr,
  s.name_en AS s_en, s.name_ar AS s_ar, s.name_tr AS s_tr,
  j.name_en AS j_en, j.name_ar AS j_ar, j.name_tr AS j_tr,
  g.name_en AS g_en, g.name_ar AS g_ar, g.name_tr AS g_tr,
  l.name_en AS l_en, l.name_ar AS l_ar, l.name_tr AS l_tr,
  cc.name_en AS cc_en, cc.name_ar AS cc_ar, cc.name_tr AS cc_tr,
  m.employee_code AS mgr_code, m.employee_name AS mgr_name,
  u.username AS linked_username, u.full_name AS linked_name, u.is_active AS linked_active
FROM prob_employees e
LEFT JOIN hrm_departments d ON d.id = e.dept_id
LEFT JOIN hrm_sections s ON s.id = e.section_id
LEFT JOIN hrm_jobs j ON j.id = e.job_id
LEFT JOIN hrm_grades g ON g.id = e.grade_id
LEFT JOIN hrm_locations l ON l.id = e.location_id
LEFT JOIN hrm_cost_centers cc ON cc.id = e.cost_center_id
LEFT JOIN prob_employees m ON m.id = e.manager_employee_id
LEFT JOIN users u ON u.id = e.user_id
"""
ACTIVE_SQL = "(e.employment_status='active' OR (e.employment_status IS NULL AND COALESCE(e.active,1)=1))"


def label(r, base, lang="en"):
    """Localised org name from the joined *_en/_ar/_tr columns (falls back to English)."""
    return r.get(f"{base}_{lang}") or r.get(f"{base}_en")


def status_of(e):
    return e.get("employment_status") or ("active" if e.get("active", 1) else "exited")


def decorate(r, lang="en"):
    r = dict(r)
    r["dept"] = label(r, "d", lang) or r.get("department")
    r["sect"] = label(r, "s", lang) or r.get("section")
    r["job"] = label(r, "j", lang) or r.get("designation")
    r["grade"] = label(r, "g", lang)
    r["loc"] = label(r, "l", lang)
    r["cc"] = label(r, "cc", lang)
    r["status"] = status_of(r)
    r["display_name"] = (r.get("name_ar") if lang == "ar" and r.get("name_ar") else r.get("employee_name"))
    return r


def get_employee(conn, emp_id, lang="en"):
    r = conn.execute(_EMP_SQL + "WHERE e.id=? AND COALESCE(e.is_deleted,0)=0", (emp_id,)).fetchone()
    return decorate(r, lang) if r else None


def list_employees(user, f, lang="en", limit=50):
    """(rows, total, level) for the /hr/employees list; f: dept, section, status, q, page."""
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        sql, params, level = scope_sql(user, "e", me)
        where, args = [sql, "COALESCE(e.is_deleted,0)=0"], list(params)
        if to_int(f.get("dept")):
            where.append("e.dept_id=?")
            args.append(to_int(f["dept"]))
        if to_int(f.get("section")):
            where.append("e.section_id=?")
            args.append(to_int(f["section"]))
        if to_int(f.get("mgr")):
            where.append("e.manager_employee_id=?")
            args.append(to_int(f["mgr"]))
        st = f.get("status")
        if st == "active":
            where.append(ACTIVE_SQL)
        elif st in ("draft", "exited"):
            where.append("e.employment_status=?")
            args.append(st)
        q = (f.get("q") or "").strip()
        if q:
            where.append("(LOWER(e.employee_code) LIKE LOWER(?) OR LOWER(e.employee_name) LIKE LOWER(?) "
                         "OR LOWER(COALESCE(e.name_ar,'')) LIKE LOWER(?))")
            args += [f"%{q}%"] * 3
        w = " AND ".join(where)
        total = conn.execute(f"SELECT COUNT(*) AS n FROM prob_employees e WHERE {w}", args).fetchone()["n"]
        page = max(to_int(f.get("page")) or 1, 1)
        rows = conn.execute(_EMP_SQL + f"WHERE {w} ORDER BY e.employee_code LIMIT {int(limit)} "
                            f"OFFSET {(page - 1) * int(limit)}", args).fetchall()
        return [decorate(r, lang) for r in rows], total, level
    finally:
        conn.close()


def org_options(lang="en"):
    """Everything the filters and forms pick from (active org rows)."""
    org = p0.all_org()
    out = {}
    for kind, rows in org.items():
        out[kind] = [dict(r, label=r.get(f"name_{lang}") or r["name_en"]) for r in rows if r.get("active", 1)]
    conn = get_db()
    try:
        out["managers"] = [dict(r) for r in conn.execute(
            "SELECT e.id, e.employee_code, e.employee_name FROM prob_employees e "
            f"WHERE COALESCE(e.is_deleted,0)=0 AND {ACTIVE_SQL} ORDER BY e.employee_code LIMIT 20000")]
    finally:
        conn.close()
    return out


# ---- writing the master data -------------------------------------------------------
TEXT_FIELDS = ("employee_name", "name_ar", "nationality", "phone", "email", "address", "governorate",
               "emergency_contact", "pay_group", "card_no", "fingerprint_id", "usoft_ref")
DATE_FIELDS = ("birth_date", "hire_date")
ORG_LABEL = {"dept_id": "d_en", "section_id": "s_en", "job_id": "j_en", "grade_id": "g_en", "location_id": "l_en",
             "cost_center_id": "cc_en", "manager_employee_id": "mgr_code"}


def min_age(conn):
    """The one minimum hiring age (recruitment rules; confirmed there)."""
    from app.hrm.recruit import common as rc
    return rc.int_in(rc.setting(conn, "rec_min_age_years", "18"), 0, 99, 18)


def under_age(birth, on, limit):
    """True when someone born `birth` had not reached `limit` years on `on` (hire date, else today)."""
    from app.hrm.recruit.common import age_on
    a = age_on(birth, date.fromisoformat(on[:10]) if on else today())
    return a is not None and a < limit


def manager_loop(manager_of, emp_id, mgr_id):
    """True when making `mgr_id` the manager of `emp_id` closes a circle. manager_of(id) -> their manager."""
    seen = set()
    while mgr_id and mgr_id not in seen:
        if mgr_id == emp_id:
            return True
        seen.add(mgr_id)
        mgr_id = manager_of(mgr_id)
    return False


def _manager_of(conn):
    def go(i):
        r = conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (i,)).fetchone()
        return r["manager_employee_id"] if r else None
    return go


def _org_exists(conn, col, val):
    if val is None:
        return True
    if col == "manager_employee_id":
        return bool(conn.execute("SELECT 1 FROM prob_employees WHERE id=?", (val,)).fetchone())
    return bool(conn.execute(f"SELECT 1 FROM {ORG_TABLE[col]} WHERE id=?", (val,)).fetchone())


def _org_name(conn, col, val):
    if not val:
        return None
    r = conn.execute(f"SELECT name_en FROM {ORG_TABLE[col]} WHERE id=?", (val,)).fetchone()
    return r["name_en"] if r else None


def assignment_locked(emp):
    """An active (activated or legacy) file changes department / job / grade / manager only
    through a job change (P2.4); HR admin (hrm_core_manage) may still correct data."""
    return emp is not None and status_of(emp) != "draft"


def _clean_nid(conn, form, user, emp, vals):
    """The typed national ID, checked and written into `vals`; '' when none was typed or it is the stored one."""
    nid = pii.clean(form.get("national_id"))
    if not nid:
        return ""
    if not user_has_permission(user, "hrm_sensitive_view"):
        raise Err("hrm.core.err.sensitive")
    if not (nid.isdigit() and len(nid) == 14) and not (nid.isalnum() and 6 <= len(nid) <= 20 and not nid.isdigit()):
        raise Err("hrm.core.err.nid")
    h = pii.keyed_hash(nid)
    dup = conn.execute("SELECT employment_status, active FROM prob_employees WHERE national_id_hash=? AND id<>?",
                       (h, emp["id"] if emp else 0)).fetchone()
    if dup:                  # a former employee comes back on the same file (rehire), never on a second one
        raise Err("hrm.core.err.nid_former" if status_of(dict(dup)) == "exited" else "hrm.core.err.nid_duplicate")
    vals["national_id_enc"], vals["national_id_hash"] = pii.enc(nid), h
    return "" if emp and emp.get("national_id_hash") == h else nid


PROBATION_MONTHS = 3        # what an offer gives when nobody chose less (recruit/pipeline.py); also its most


def probation_end(start, months=PROBATION_MONTHS):
    from app.hrm.recruit.common import add_months
    return (add_months(date.fromisoformat(str(start)[:10]), months) - timedelta(days=1)).isoformat()


def _clean_probation(conn, form, emp, vals):
    """'Probation ends on' typed by HR. A file that is confirmed or has an open case keeps its dates here:
    the case itself extends or ends them."""
    if emp is None or "probation_end_date" not in form:
        return
    end = iso(form.get("probation_end_date"))
    if (end or "") == (emp.get("probation_end_date") or "")[:10]:
        return
    if emp.get("confirmed_on") or conn.execute("SELECT 1 FROM prob_cases WHERE employee_id=? AND COALESCE(is_deleted,0)=0 "
                                               "AND status NOT IN ('approved','rejected','closed','cancelled')", (emp["id"],)).fetchone():
        raise Err("hrm.core.err.probation_case")
    hire = vals.get("hire_date") or emp.get("hire_date") or emp.get("joining_date")
    if end and not (hire and hire[:10] <= end <= probation_end(hire)):
        raise Err("hrm.core.err.probation_range")
    vals["probation_start_date"], vals["probation_end_date"] = (hire[:10] if end else None), end


def move_start(conn, emp, vals):
    """The first day of a draft hire moved: the probation keeps its length from the new day (into `vals`), and
    the onboarding plan, its open tasks, the arrival list and the IT request move by the same days."""
    old, new = (emp.get("hire_date") or "")[:10], vals.get("hire_date")
    if status_of(emp) != "draft" or not old or not new or old == new:
        return
    days = timedelta(days=(date.fromisoformat(new) - date.fromisoformat(old)).days)

    def later(d):
        return (date.fromisoformat(d[:10]) + days).isoformat() if d else d
    was = (emp.get("probation_end_date") or "")[:10]
    if was and not emp.get("confirmed_on") and "probation_end_date" not in vals:
        start = (emp.get("probation_start_date") or old)[:10]
        full = next((m for m in (1, 2, 3) if probation_end(start, m) == was), None)     # whole months stay whole months
        vals["probation_start_date"], vals["probation_end_date"] = new, probation_end(new, full) if full else later(was)
    for p in conn.execute("SELECT id, start_date, day90_date FROM hrm_onb_plans WHERE employee_id=? AND status='active'",
                          (emp["id"],)).fetchall():
        day90 = vals.get("probation_end_date") if was and (p["day90_date"] or "")[:10] == was else None
        conn.execute("UPDATE hrm_onb_plans SET start_date=?, day90_date=?, updated_at=? WHERE id=?",
                     (later(p["start_date"]), day90 or later(p["day90_date"]), utcnow(), p["id"]))
        for t in conn.execute("SELECT id, due_date FROM hrm_onb_tasks WHERE plan_id=? AND status='open' AND due_date IS NOT NULL",
                              (p["id"],)).fetchall():
            conn.execute("UPDATE hrm_onb_tasks SET due_date=? WHERE id=?", (later(t["due_date"]), t["id"]))
    conn.execute("UPDATE hrm_onb_preboarding SET joining_date=?, updated_at=? WHERE employee_id=? AND joining_date=? AND "
                 "status<>'cancelled'", (new, utcnow(), emp["id"], old))
    conn.execute("UPDATE hrm_it_handoffs SET needed_by=? WHERE employee_id=? AND needed_by=? AND status='open'",
                 (new, emp["id"], old))


def clean_master(conn, form, user, emp=None):
    """Validated column -> value dict from a form. Raises Err."""
    vals = {}
    for c in TEXT_FIELDS:
        if c in form:
            vals[c] = (form.get(c) or "").strip()[:200] or None
    if "employee_name" in form and not vals.get("employee_name"):
        raise Err("hrm.core.err.name_required")
    for c in DATE_FIELDS:
        if c in form:
            vals[c] = iso(form.get(c))
    if vals.get("email") and ("@" not in vals["email"] or " " in vals["email"]):
        raise Err("hrm.core.err.email")
    if "gender" in form:
        vals["gender"] = form.get("gender") if form.get("gender") in GENDERS else None
    if "marital_status" in form:
        vals["marital_status"] = form.get("marital_status") if form.get("marital_status") in MARITAL else None
    if "contract_type" in form:
        vals["contract_type"] = form.get("contract_type") if form.get("contract_type") in CONTRACT_TYPES else None
    org_ok = emp is None or not assignment_locked(emp) or user_has_permission(user, "hrm_core_manage")
    for c in ORG_FK:
        if c in form and org_ok:
            v = to_int(form.get(c))
            if not _org_exists(conn, c, v):
                raise Err("hrm.core.err.org")
            vals[c] = v
    mgr = vals.get("manager_employee_id")
    if mgr and mgr != (emp or {}).get("manager_employee_id"):
        if emp and mgr == emp["id"]:
            raise Err("hrm.core.err.own_manager")
        if emp and manager_loop(_manager_of(conn), emp["id"], mgr):
            raise Err("hrm.core.err.manager_loop")
        m = conn.execute("SELECT employment_status, active FROM prob_employees WHERE id=?", (mgr,)).fetchone()
        if status_of(dict(m)) == "exited":
            raise Err("hrm.core.err.manager_exited")
    nid = _clean_nid(conn, form, user, emp, vals)
    birth = vals["birth_date"] if "birth_date" in vals else (emp or {}).get("birth_date")
    if nid or ("birth_date" in vals and (birth or None) != ((emp or {}).get("birth_date") or None)):
        said = pii.nid_birth(nid or pii.dec((emp or {}).get("national_id_enc")))     # what the ID itself says
        if nid and said == "":
            raise Err("hrm.core.err.nid_date")
        if said and birth and birth[:10] != said:
            raise Err("hrm.core.err.nid_birth")
        if said and not birth:
            vals["birth_date"] = birth = said
    if any(vals.get(c) and vals[c] != (emp or {}).get(c) for c in DATE_FIELDS):
        if under_age(birth, vals.get("hire_date") or (emp or {}).get("hire_date"), min_age(conn)):
            raise Err("hrm.core.err.under_age")
    if "has_disability" in form:             # the block is on the form only for sensitive-data holders
        if not user_has_permission(user, "hrm_sensitive_view"):
            raise Err("hrm.core.err.sensitive")
        vals["disabled"] = 1 if form.get("disabled") else 0
        vals["disability_cert"] = ((form.get("disability_cert") or "").strip()[:60] or None) if vals["disabled"] else None
        vals["disability_expiry"] = iso(form.get("disability_expiry")) if vals["disabled"] else None
    if vals.get("section_id") and vals.get("dept_id"):
        s = conn.execute("SELECT department_id FROM hrm_sections WHERE id=?", (vals["section_id"],)).fetchone()
        if s and s["department_id"] and s["department_id"] != vals["dept_id"]:
            raise Err("hrm.core.err.section_dept")
    # keep the text columns probation / people read in step with the ids
    if "dept_id" in vals:
        vals["department"] = _org_name(conn, "dept_id", vals["dept_id"])
    if "section_id" in vals:
        vals["section"] = _org_name(conn, "section_id", vals["section_id"])
    if "job_id" in vals:
        vals["designation"] = _org_name(conn, "job_id", vals["job_id"])
    if vals.get("hire_date"):
        vals["joining_date"] = vals["hire_date"]
    _clean_probation(conn, form, emp, vals)
    return vals


def write_assignment(conn, emp_id, dims, valid_from, reason, user, change_id=None):
    """A new hrm_assignments row from valid_from: the one in force ends the day before. A later row (a move
    approved earlier for a later day) stays; it takes over the fields this one changes, unless it set them itself."""
    vf = iso(valid_from) or today().isoformat()
    prev = (date.fromisoformat(vf) - timedelta(days=1)).isoformat()
    cols = ["dept_id", "section_id", "job_id", "grade_id", "cost_center_id", "location_id",
            "manager_employee_id"]
    rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_assignments WHERE employee_id=? AND (valid_to IS NULL OR "
                                          "valid_to>=?) ORDER BY valid_from, id", (emp_id, vf)).fetchall()]
    later = [r for r in rows if r["valid_from"] > vf]
    if later:
        ids = [r["change_id"] for r in later if r["change_id"]]
        own = {c["id"]: json.loads(c["to_json"] or "{}") for c in conn.execute(     # what each later change set itself
            f"SELECT id, to_json FROM hrm_changes WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()} if ids else {}
        now = next((r for r in reversed(rows) if r["valid_from"] <= vf), None) or dict(
            conn.execute("SELECT * FROM prob_employees WHERE id=?", (emp_id,)).fetchone())
        for c in cols:
            if dims.get(c) != now[c]:
                for r in later:
                    if r[c] != now[c] or c in own.get(r["change_id"], ()):
                        break
                    conn.execute(f"UPDATE hrm_assignments SET {c}=? WHERE id=?", (dims.get(c), r["id"]))
    for r in rows:
        if r["valid_from"] <= vf:                        # same-day rewrite: the old row ends that day
            conn.execute("UPDATE hrm_assignments SET valid_to=? WHERE id=?", (vf if r["valid_from"] == vf else prev, r["id"]))
    end = (date.fromisoformat(later[0]["valid_from"]) - timedelta(days=1)).isoformat() if later else None
    conn.execute(f"INSERT INTO hrm_assignments (employee_id, {', '.join(cols)}, valid_from, valid_to, reason, "
                 "change_id, created_by, created_at) VALUES (?" + ",?" * len(cols) + ",?,?,?,?,?,?)",
                 [emp_id] + [dims.get(c) for c in cols] + [vf, end, reason, change_id,
                                                          (user or {}).get("username"), utcnow()])


def _changes_text(conn, emp, vals):
    """'field: old -> new' for the audit trail; national ID and disability only as 'changed'."""
    out = []
    for c in sorted(vals):
        old, new = emp.get(c), vals[c]
        if c in ("department", "section", "designation", "joining_date", "national_id_enc") \
                or str(old or "") == str(new or ""):
            continue                     # text copies of an id already listed, or no change
        if c == "national_id_hash":
            out.append("national_id: changed" if old else "national_id: set")
        elif c.startswith("disab"):
            out.append(f"{c}: changed")
        elif c in ORG_LABEL:
            if c == "manager_employee_id":
                r = new and conn.execute("SELECT employee_code FROM prob_employees WHERE id=?", (new,)).fetchone()
                new = r["employee_code"] if r else None
            else:
                new = _org_name(conn, c, new)
            out.append(f"{c}: {emp.get(ORG_LABEL[c]) or '-'} -> {new or '-'}")
        else:
            out.append(f"{c}: {old or '-'} -> {new or '-'}")
    return "; ".join(out)


def save_master(emp_id, form, user):
    """Edit the master data of one file. Returns error code or None."""
    conn = get_db()
    try:
        emp = get_employee(conn, emp_id)
        if not emp:
            return "hrm.core.err.not_found"
        if not can_edit(user) or access(user, emp, conn) != "hr":
            return "hrm.core.err.forbidden"
        if my_employee_id(user, conn) == emp_id:
            return "hrm.core.err.self_edit"
        code = (form.get("employee_code") or "").strip()[:40]
        vals = clean_master(conn, form, user, emp)
        if code and code != emp["employee_code"]:
            if status_of(emp) != "draft":
                return "hrm.core.err.code_locked"
            if conn.execute("SELECT 1 FROM prob_employees WHERE employee_code=? AND id<>?", (code, emp_id)).fetchone():
                return "hrm.core.err.code_duplicate"
            vals["employee_code"] = code
        move_start(conn, emp, vals)
        diff = _changes_text(conn, emp, vals)
        if not diff:
            return None
        moved = {c: vals[c] for c in ORG_FK if c in vals and vals[c] != emp.get(c)}
        sets = ", ".join(f"{c}=?" for c in vals)
        conn.execute(f"UPDATE prob_employees SET {sets}, updated_at=? WHERE id=?",
                     list(vals.values()) + [utcnow(), emp_id])
        if moved and status_of(emp) != "draft":
            new = {c: (vals[c] if c in vals else emp.get(c)) for c in ORG_FK}
            write_assignment(conn, emp_id, new, today(), "correction", user)
        audit(conn, user, "hrm_employee_update", f"{emp['employee_code']}: {diff}")
        conn.commit()
        return None
    except Err as e:
        conn.rollback()
        return e.code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def open_file(form, user):
    """P2.1 step 'open file & assign code': a draft employee + its document checklist,
    then the workflow. Returns (employee_id, None) or (None, error)."""
    if not can_edit(user):
        return None, "hrm.core.err.forbidden"
    code = (form.get("employee_code") or "").strip()[:40]
    if not code:
        return None, "hrm.core.err.code_required"
    conn = get_db()
    try:
        if conn.execute("SELECT 1 FROM prob_employees WHERE employee_code=?", (code,)).fetchone():
            return None, "hrm.core.err.code_duplicate"
        vals = clean_master(conn, form, user)
        if not vals.get("employee_name"):
            return None, "hrm.core.err.name_required"
        vals.update({"employee_code": code, "employment_status": "draft", "file_status": "open",
                     "active": 0, "is_deleted": 0, "created_at": utcnow(), "updated_at": utcnow()})
        cur = conn.execute(f"INSERT INTO prob_employees ({', '.join(vals)}) VALUES "
                           f"({','.join('?' * len(vals))})", list(vals.values()))
        emp_id = cur.lastrowid or conn.execute("SELECT id FROM prob_employees WHERE employee_code=?",
                                               (code,)).fetchone()["id"]
        ensure_docs(conn, emp_id)
        audit(conn, user, "hrm_file_open", code)
        conn.commit()
    except Err as e:
        conn.rollback()
        return None, e.code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _start_file(emp_id, user, "file opened")
    return emp_id, None


def _start_file(emp_id, user, note):
    inst = wf.start("p21_employee_file", "employee", emp_id, user, {"employee_id": emp_id})
    for t in wf.pending_for(user):           # the opener just did 'open file': record it
        if t["instance_id"] == inst["id"] and t["step_key"] == "open_file":
            wf.act(t["id"], user, "approve", note)


def past_service(conn, emp_id):
    """[(hired, exited)] of the earlier employments of one person, from the lifecycle events."""
    out, start = [], None
    for ev in k.events(conn, employee_id=emp_id):
        if ev["kind"] == "hired":
            start = ev["effective_date"]
        elif ev["kind"] == "exited":
            out.append((start, ev["effective_date"]))
            start = None
    return out


def _live_twin(conn, emp):
    """The code of another file, not deleted and not exited, that holds the same national ID; else None."""
    if not emp.get("national_id_hash"):
        return None
    return next((r["employee_code"] for r in conn.execute(
        "SELECT employee_code, employment_status, active FROM prob_employees WHERE national_id_hash=? AND id<>? AND "
        "COALESCE(is_deleted,0)=0 ORDER BY id", (emp["national_id_hash"], emp["id"])).fetchall()
        if status_of(dict(r)) != "exited"), None)


def rehire(emp_id, form, user):
    """A former employee comes back on the same file: draft again with a new hire date, the P2.1
    workflow restarted. The earlier service stays in the events. Refused when the exit said no."""
    def go(conn):
        emp = _guard_hr_write(conn, user, emp_id)
        if status_of(emp) != "exited":
            raise Err("hrm.core.err.not_exited")
        from app.hrm.exit.extras import rehire_of_employee
        if (rehire_of_employee(conn, emp_id) or {}).get("rehire_status") in ("not_eligible", "blacklisted"):
            raise Err("hrm.core.err.no_rehire")
        other = _live_twin(conn, emp)
        if other:
            raise Err("hrm.core.err.nid_live|" + other)
        hire = iso(form.get("hire_date"), required=True)
        past = k.events(conn, employee_id=emp_id)
        gone = max([ev["effective_date"] for ev in past if ev["kind"] == "exited"] + [emp.get("exit_date") or ""])
        if gone and hire <= gone:
            raise Err("hrm.core.err.rehire_date")
        if under_age(emp.get("birth_date"), hire, min_age(conn)):
            raise Err("hrm.core.err.under_age")
        old = emp.get("hire_date") or emp.get("joining_date")
        by = user.get("username")
        if old and not any(ev["kind"] == "hired" for ev in past):       # a file older than this system
            k.add_event(conn, emp_id, "hired", old, ref="past service", by=by)
        if not any(ev["kind"] == "exited" for ev in past):
            k.add_event(conn, emp_id, "exited", gone or today(), ref="past service", by=by)
        if not (conn.execute("UPDATE prob_employees SET employment_status='draft', file_status='open', active=0, hire_date=?, "
                             "joining_date=?, exit_date=NULL, "
                             # the old probation of somebody never confirmed is not this one's; HR types the new dates
                             "probation_start_date=CASE WHEN confirmed_on IS NULL THEN NULL ELSE probation_start_date END, "
                             "probation_end_date=CASE WHEN confirmed_on IS NULL THEN NULL ELSE probation_end_date END, "
                             "updated_at=? WHERE id=? AND "
                             "COALESCE(employment_status,'exited')='exited'", (hire, hire, utcnow(), emp_id)).rowcount or 0):
            raise Err("hrm.core.err.not_exited")
        ensure_docs(conn, [emp_id])
        audit(conn, user, "hrm_file_rehire", f"{emp['employee_code']}: hired {old or '-'}, left {gone or '-'} -> hired {hire}")
    err = _run(go)
    if not err:
        _start_file(emp_id, user, "rehire")
    return err


def file_instance(conn, emp_id):
    r = conn.execute("SELECT id FROM hrm_wf_instances WHERE process_key='p21_employee_file' AND "
                     "subject_type='employee' AND subject_id=? ORDER BY id DESC LIMIT 1", (emp_id,)).fetchone()
    return r["id"] if r else None


# ---- P2.1 workflow hook --------------------------------------------------------------
def _p21_check(conn, emp, step, ctx=None):
    if step == "master_data":
        if not (emp["employee_name"] and emp["employee_code"] and emp.get("dept_id") and emp.get("hire_date")):
            return "hrm.core.err.master_incomplete"
        if emp["employee_code"].upper().startswith(TEMP_CODE):
            return "hrm.core.err.temp_code"
        said = pii.nid_birth(pii.dec(emp.get("national_id_enc")))
        if said == "":
            return "hrm.core.err.nid_date"
        if not emp.get("birth_date"):
            return "hrm.core.err.birth_required"
        if said and emp["birth_date"][:10] != said:
            return "hrm.core.err.nid_birth"
        other = _live_twin(conn, emp)
        if other:
            return "hrm.core.err.nid_live|" + other
        if under_age(emp.get("birth_date"), emp["hire_date"], min_age(conn)):
            return "hrm.core.err.under_age"
    elif step == "docs_check":
        if conn.execute("SELECT 1 FROM hrm_employee_docs WHERE employee_id=? AND required=1 AND "
                        "status NOT IN ('received','verified','waived')", (emp["id"],)).fetchone():
            return "hrm.core.err.docs_missing"
    elif step == "it_account":
        if not (emp.get("fingerprint_id") or emp.get("card_no")):
            return "hrm.core.err.fingerprint_required"
        if not (ctx or {}).get("no_account") and not wf._user_of_employee(conn, emp["id"]):
            return "hrm.core.err.account_required"      # or tick 'no system account' on the step
    elif step == "social_insurance":
        kinds = {r["kind"] for r in conn.execute(
            "SELECT kind FROM hrm_statutory_registrations WHERE employee_id=? AND cancelled_on IS NULL",
            (emp["id"],))}
        if set(STAT_KINDS) - kinds:
            return "hrm.core.err.statutory_required"
    return None


def activate(conn, emp, user):
    hire = emp.get("hire_date") or today().isoformat()
    start, end = emp.get("probation_start_date"), emp.get("probation_end_date")
    if not end and not emp.get("confirmed_on") and emp.get("contract_type") != "indefinite" and not past_service(conn, emp["id"]):
        start, end = hire, probation_end(hire)       # as an accepted offer does; without it no probation case ever opens
    conn.execute("UPDATE prob_employees SET employment_status='active', active=1, file_status='activated', "
                 "joining_date=COALESCE(joining_date, ?), probation_start_date=?, probation_end_date=?, updated_at=? WHERE id=?",
                 (hire, start, end, utcnow(), emp["id"]))
    if not conn.execute("SELECT 1 FROM hrm_assignments WHERE employee_id=? AND valid_to IS NULL", (emp["id"],)).fetchone():
        write_assignment(conn, emp["id"], emp, hire, "hire", user)
    k.add_event(conn, emp["id"], "hired", hire, ref="file", by=(user or {}).get("username"))
    k.add_event(conn, emp["id"], "activated", today(), ref="file", by=(user or {}).get("username"))
    audit(conn, user, "hrm_file_activated", emp["employee_code"] + (
        f": probation_end_date: - -> {end}" if end != emp.get("probation_end_date") else ""))
    from .confirm import agreed_salary, bell_money
    if agreed_salary(conn, dict(emp, employment_status="active")):
        bell_money(conn, "Agreed salary to confirm", f"{emp['employee_code']} — agreed salary waiting for payroll",
                   f"hrm:agreed:{emp['id']}:{hire}", exclude=(username_of_employee(conn, emp["id"]),))


def p21_hook(conn, inst, ctx, step, decision, user, data):
    if inst["subject_type"] != "employee":
        return None
    emp = get_employee(conn, inst["subject_id"])
    if not emp:
        return None
    if decision == "approve":
        # the last step looks at the master data once more: it could be edited after its own step
        for s in (step, "master_data") if inst["status"] == "completed" else (step,):
            err = _p21_check(conn, emp, s, ctx)
            if err:
                return err
    if inst["status"] == "completed":
        activate(conn, emp, user)
        req = conn.execute("SELECT username FROM users WHERE id=?", (inst["requester_user_id"],)).fetchone()
        if req:
            bell(conn, "Employee file activated", f"{emp['employee_code']} — file activated",
                 f"/hr/employees/{emp['id']}", f"hrm:file:{emp['id']}:activated:{req['username']}",
                 req["username"])
    else:
        conn.execute("UPDATE prob_employees SET file_status=?, updated_at=? WHERE id=?",
                     (FILE_STATUS.get(inst["current_step"], "open"), utcnow(), emp["id"]))
    return None


wf.HOOKS["p21_employee_file"] = p21_hook


# ---- documents ------------------------------------------------------------------------
def doc_types(conn, active_only=True):
    """HR's own document list (/hr/settings/documents): {code: row}."""
    return {r["code"]: dict(r) for r in conn.execute(
        "SELECT * FROM hrm_doc_types " + ("WHERE active=1 " if active_only else "") + "ORDER BY id")}


def ensure_docs(conn, emp_ids):
    """The document checklist of one or many files: HR's active types that are not on it yet."""
    from app.hrm.dbx import bulk_insert
    ids = [emp_ids] if isinstance(emp_ids, int) else list(emp_ids)
    have = set()
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        have |= {(r["employee_id"], r["doc_type"]) for r in conn.execute(
            f"SELECT employee_id, doc_type FROM hrm_employee_docs WHERE employee_id IN ({','.join('?' * len(part))})", part)}
    now, types = utcnow(), doc_types(conn).values()
    bulk_insert(conn, "hrm_employee_docs", ("employee_id", "doc_type", "required", "status", "created_at", "updated_at"),
                [(e, t["code"], t["required"], "missing", now, now) for e in ids for t in types if (e, t["code"]) not in have])


def docs(conn, emp_id, user=None, level=None, lang="en"):
    rows = [dict(r) for r in conn.execute(
        "SELECT id, employee_id, doc_type, required, status, note, file_name, content_type, file_size, expiry_date, "
        "updated_by, updated_at FROM hrm_employee_docs WHERE employee_id=? ORDER BY id", (emp_id,))]
    types = doc_types(conn, False)
    for d in rows:
        t = types.get(d["doc_type"]) or {}
        d["label"] = t.get(f"name_{lang}") or t.get("name_en") or d["doc_type"]
        d["can_download"] = bool(d["file_name"]) and can_download_doc(user, level, t.get("sensitive", 1))
    return rows


def read_doc(upload):
    """(name, mime, bytes) of an uploaded paper; Err for an empty, too big or wrong file."""
    raw = upload.read(DOC_MAX_BYTES + 1)
    if not raw:
        raise Err("hrm.core.err.file_empty")
    if len(raw) > DOC_MAX_BYTES:
        raise Err("hrm.core.err.file_big")
    mime = next((m for magic, m in DOC_MAGIC if raw.startswith(magic)), None)
    if not mime:
        raise Err("hrm.core.err.file_type")
    return upload.filename[:120], mime, raw


def add_doc(emp_id, code, user):
    """One more document line on one file (a type from HR's list)."""
    def go(conn):
        emp = _guard_hr_write(conn, user, emp_id)
        t = doc_types(conn).get(code)
        if not t:
            raise Err("hrm.core.err.not_found")
        if conn.execute("SELECT 1 FROM hrm_employee_docs WHERE employee_id=? AND doc_type=? AND status<>'verified'",
                        (emp_id, code)).fetchone():
            raise Err("hrm.core.err.doc_open")       # use the line that is there; a renewal gets its own line
        conn.execute("INSERT INTO hrm_employee_docs (employee_id, doc_type, required, status, created_at, updated_at) "
                     "VALUES (?,?,?,'missing',?,?)", (emp_id, code, t["required"], utcnow(), utcnow()))
        audit(conn, user, "hrm_doc_add", f"{emp['employee_code']}: {code}")
    return _run(go)


def can_download_doc(user, level, sensitive):
    if level == "self":
        return True
    return level == "hr" and (not sensitive or user_has_permission(user, "hrm_sensitive_view"))


def _guard_hr_write(conn, user, emp_id, sensitive=False):
    emp = get_employee(conn, emp_id)
    if not emp:
        raise Err("hrm.core.err.not_found")
    if not can_edit(user) or access(user, emp, conn) != "hr":
        raise Err("hrm.core.err.forbidden")
    if sensitive and not user_has_permission(user, "hrm_sensitive_view"):
        raise Err("hrm.core.err.sensitive")
    if my_employee_id(user, conn) == emp_id:
        raise Err("hrm.core.err.self_edit")
    return emp


def _run(fn):
    """Run fn(conn) in one transaction; Err -> its code, success -> None."""
    conn = get_db()
    try:
        fn(conn)
        conn.commit()
        return None
    except Err as e:
        conn.rollback()
        return e.code
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_doc(emp_id, doc_id, status, note, upload, user):
    def go(conn):
        emp = _guard_hr_write(conn, user, emp_id)
        d = conn.execute("SELECT * FROM hrm_employee_docs WHERE id=? AND employee_id=?", (doc_id, emp_id)).fetchone()
        if not d or status not in DOC_STATUSES:
            raise Err("hrm.core.err.not_found")
        if status == "waived" and not (note or "").strip():
            raise Err("hrm.core.err.waive_note")
        if status == "verified" and d["status"] not in ("received", "verified"):
            raise Err("hrm.core.err.verify_order")
        sets = {"status": status, "note": (note or "").strip()[:300] or d["note"],
                "updated_by": user.get("username"), "updated_at": utcnow()}
        if upload is not None and getattr(upload, "filename", ""):
            name, mime, raw = read_doc(upload)
            import base64
            sets.update(file_name=name, content_type=mime, file_size=len(raw),
                        content_b64=base64.b64encode(raw).decode())
            if status == "missing":
                sets["status"] = "received"
        conn.execute(f"UPDATE hrm_employee_docs SET {', '.join(k_ + '=?' for k_ in sets)} WHERE id=?",
                     list(sets.values()) + [doc_id])
        audit(conn, user, "hrm_doc_" + sets["status"],
              f"{emp['employee_code']}: {d['doc_type']} {d['status']} -> {sets['status']}")
    return _run(go)


def doc_file(user, emp_id, doc_id):
    """(name, mime, bytes) for an allowed viewer (HR, or the employee), else None. Audited."""
    import base64
    conn = get_db()
    try:
        emp = get_employee(conn, emp_id)
        lvl = access(user, emp, conn)
        if lvl not in ("hr", "self"):
            return None
        d = conn.execute("SELECT * FROM hrm_employee_docs WHERE id=? AND employee_id=? AND content_b64 IS NOT NULL",
                         (doc_id, emp_id)).fetchone()
        if not d or not can_download_doc(user, lvl, (doc_types(conn, False).get(d["doc_type"]) or {}).get("sensitive", 1)):
            return None
        audit(conn, user, "hrm_doc_download", f"{emp['employee_code']}: {d['doc_type']}")
        conn.commit()
        return d["file_name"], d["content_type"], base64.b64decode(d["content_b64"])
    finally:
        conn.close()


def self_doc_upload(user, doc_id, upload):
    """P2.1 'missing documents' step: the new hire uploads their own paper while the file is
    pending documents. Upload only (status -> received); verifying / waiving stays with HR."""
    def go(conn):
        me = my_employee_id(user, conn)
        emp = get_employee(conn, me or 0)
        if not emp or emp.get("file_status") != "pending_docs":
            raise Err("hrm.core.err.forbidden")
        d = conn.execute("SELECT * FROM hrm_employee_docs WHERE id=? AND employee_id=?", (doc_id, me)).fetchone()
        if not d or d["status"] not in ("missing", "received"):
            raise Err("hrm.core.err.not_found")
        if upload is None or not getattr(upload, "filename", ""):
            raise Err("hrm.core.err.file_required")
        name, mime, raw = read_doc(upload)
        import base64
        conn.execute("UPDATE hrm_employee_docs SET status='received', file_name=?, content_type=?, file_size=?, "
                     "content_b64=?, updated_by=?, updated_at=? WHERE id=?",
                     (name, mime, len(raw), base64.b64encode(raw).decode(), user.get("username"),
                      utcnow(), doc_id))
        audit(conn, user, "hrm_doc_self_upload", f"{emp['employee_code']}: {d['doc_type']}")
    return _run(go)


def it_task_for(user, emp_id):
    """The open P2.1 'IT account' task this user may act on for this employee, or None."""
    conn = get_db()
    try:
        inst = file_instance(conn, emp_id)
    finally:
        conn.close()
    return next((t for t in wf.pending_for(user) if t["instance_id"] == inst and t["step_key"] == "it_account"),
                None) if inst else None


def set_it_ids(emp_id, form, user):
    """IT (on its own 'IT account' step) or HR records the fingerprint / card IDs."""
    def go(conn):
        emp = get_employee(conn, emp_id)
        if not emp:
            raise Err("hrm.core.err.not_found")
        if not (it_task_for(user, emp_id) or (can_edit(user) and access(user, emp, conn) == "hr")):
            raise Err("hrm.core.err.forbidden")
        if my_employee_id(user, conn) == emp_id:
            raise Err("hrm.core.err.self_edit")
        vals = {c: (form.get(c) or "").strip()[:40] or None for c in ("fingerprint_id", "card_no")}
        for c, v in vals.items():
            if v and conn.execute(f"SELECT 1 FROM prob_employees WHERE {c}=? AND id<>? AND "
                                  "COALESCE(employment_status,'active')<>'exited'", (v, emp_id)).fetchone():
                raise Err("hrm.core.err.it_duplicate")
        conn.execute("UPDATE prob_employees SET fingerprint_id=?, card_no=?, updated_at=? WHERE id=?",
                     (vals["fingerprint_id"], vals["card_no"], utcnow(), emp_id))
        audit(conn, user, "hrm_it_ids", "%s: fingerprint=%s, card=%s" % (
            emp["employee_code"], "set" if vals["fingerprint_id"] else "-", "set" if vals["card_no"] else "-"))
    return _run(go)


def salary_letter_amount(conn, emp_id):
    """The gross a salary letter may state: HR policy allows amounts AND a locked payroll run has
    paid it. The basic is never printed: the letter says 'gross' (HRC-13)."""
    if setting("letter_salary_amounts", "") != "yes":
        return None
    from app.hrm.core import letters
    g = letters.latest_gross(conn, emp_id)
    return g[0] if g else None


def statutory_export_rows(user):
    """NOSI / labour-office hand-over file: registrations in this user's scope. National IDs
    in full only for hrm_sensitive_view. Audited; the route gates hrm_data_export."""
    from app.services.reports import _cell
    sql, params, level = scope_sql(user, "e")
    if level != "hr":
        return None
    show_s = user_has_permission(user, "hrm_sensitive_view")
    out = [["employee_code", "employee_name", "name_ar", "national_id", "kind", "number", "office",
            "registered_on", "cancelled_on"]]
    conn = get_db()
    try:
        rows = conn.execute("SELECT r.*, e.employee_code, e.employee_name, e.name_ar, e.national_id_enc "
                            "FROM hrm_statutory_registrations r JOIN prob_employees e ON e.id=r.employee_id "
                            f"WHERE {sql} ORDER BY e.employee_code, r.kind, r.id", params).fetchall()
        for r in rows:
            out.append([_cell(v) for v in (r["employee_code"], r["employee_name"], r["name_ar"] or "",
                                           pii.mask(pii.dec(r["national_id_enc"]), show_s) or "", r["kind"],
                                           r["number"] or "", r["office"] or "", r["registered_on"] or "",
                                           r["cancelled_on"] or "")])
        audit(conn, user, "hrm_data_export", f"statutory: {len(rows)} rows, sensitive={'yes' if show_s else 'no'}")
        conn.commit()
    finally:
        conn.close()
    return out


def lifecycle_sweep():
    """Effective-dated lane A work for the background pass (approvals/scheduler.py):
    approved job changes whose date has come, contract expiry + reminders."""
    from app.hrm.changes import services as CH
    conn = get_db()
    try:
        n = CH.apply_due(conn)
        expired, reminded = contract_sweep(conn)
        from .profile_ext import expiry_sweep          # lane J: document expiry bells
        docs = expiry_sweep(conn)
        conn.commit()
        return {"changes_applied": n, "contracts_expired": expired, "reminded": reminded, "docs_expiring": docs}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---- statutory registrations / bank -----------------------------------------------------
def add_statutory(emp_id, form, user):
    def go(conn):
        emp = _guard_hr_write(conn, user, emp_id)
        kind = form.get("kind")
        number = (form.get("number") or "").strip()[:40]
        if kind not in STAT_KINDS or not number:
            raise Err("hrm.core.err.statutory")
        if status_of(emp) == "draft" and emp.get("file_status") != "pending_registration":
            raise Err("hrm.core.err.statutory_before_pm")     # PPTX P2.1: Personnel Manager approves first
        if conn.execute("SELECT 1 FROM hrm_statutory_registrations WHERE employee_id=? AND kind=? "
                        "AND cancelled_on IS NULL", (emp_id, kind)).fetchone():
            raise Err("hrm.core.err.statutory_open")
        conn.execute("INSERT INTO hrm_statutory_registrations (employee_id, kind, number, office, registered_on, "
                     "note, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (emp_id, kind, number, (form.get("office") or "").strip()[:80] or None,
                      iso(form.get("registered_on")) or today().isoformat(),
                      (form.get("note") or "").strip()[:200] or None, user.get("username"), utcnow(), utcnow()))
        audit(conn, user, "hrm_statutory_add", f"{emp['employee_code']}: {kind}")
    return _run(go)


def cancel_statutory(conn, emp_id, on_date, user, reg_id=None):
    sql, args = "UPDATE hrm_statutory_registrations SET cancelled_on=?, updated_at=? WHERE employee_id=? " \
                "AND cancelled_on IS NULL", [iso(on_date) or today().isoformat(), utcnow(), emp_id]
    if reg_id:
        sql, args = sql + " AND id=?", args + [reg_id]
    return conn.execute(sql, args).rowcount or 0


def cancel_statutory_form(emp_id, reg_id, form, user):
    def go(conn):
        emp = _guard_hr_write(conn, user, emp_id)
        if not cancel_statutory(conn, emp_id, form.get("cancelled_on"), user, reg_id):
            raise Err("hrm.core.err.not_found")
        audit(conn, user, "hrm_statutory_cancel", f"{emp['employee_code']}: #{reg_id}")
    return _run(go)


def statutory(conn, emp_id):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_statutory_registrations WHERE employee_id=? "
                                          "ORDER BY cancelled_on IS NOT NULL, id DESC", (emp_id,))]


def add_bank(emp_id, form, user):
    """A new or changed payment account: it waits for a second person (confirm.decide_bank)."""
    from .confirm import request_bank
    return _run(lambda conn: request_bank(conn, _guard_hr_write(conn, user, emp_id, sensitive=True), form, user))


def bank(conn, emp_id, show):
    out = []
    for r in conn.execute("SELECT * FROM hrm_bank_accounts WHERE employee_id=? ORDER BY COALESCE(valid_from,'') DESC, id DESC",
                          (emp_id,)):
        d = dict(r)
        plain = pii.dec(d.pop("account_enc")) if show else ("" if not d["account_last4"] else "x" * 8 + d["account_last4"])
        d["account"] = pii.mask(plain, show) if plain is not None else None
        out.append(d)
    return out


# ---- contracts (ported from the package's lifecycle service) -----------------------------
def check_contract(ctype, start, end):
    if ctype not in CONTRACT_TYPES:
        raise Err("hrm.core.err.contract_type")
    if ctype in TERMED and not end:
        raise Err("hrm.core.err.contract_end_required")
    if ctype == "indefinite" and end:
        raise Err("hrm.core.err.contract_no_end")
    if end and end <= start:
        raise Err("hrm.core.err.contract_dates")


def add_contract(emp_id, form, user):
    def go(conn):
        emp = _guard_hr_write(conn, user, emp_id)
        ctype = form.get("contract_type")
        start = iso(form.get("start_date"), required=True)
        end = iso(form.get("end_date"))
        check_contract(ctype, start, end)
        prev = conn.execute("SELECT * FROM hrm_contracts WHERE employee_id=? ORDER BY seq DESC, id DESC LIMIT 1",
                            (emp_id,)).fetchone()
        if prev and prev["status"] == "active" and form.get("renew") != "1":
            raise Err("hrm.core.err.contract_live")      # renew it, so the chain is kept
        if prev and start < prev["start_date"]:
            raise Err("hrm.core.err.contract_before_prev")
        seq = (prev["seq"] + 1) if prev else 1
        conn.execute("INSERT INTO hrm_contracts (employee_id, contract_no, contract_type, start_date, end_date, "
                     "status, seq, prev_id, signed_on, note, created_by, created_at, updated_at) "
                     "VALUES (?,?,?,?,?,'active',?,?,?,?,?,?,?)",
                     (emp_id, f"CT-{emp['employee_code']}-{seq}", ctype, start, end, seq,
                      prev["id"] if prev else None, iso(form.get("signed_on")),
                      (form.get("note") or "").strip()[:300] or None, user.get("username"), utcnow(), utcnow()))
        if prev and prev["status"] == "active":
            conn.execute("UPDATE hrm_contracts SET status='superseded', updated_at=? WHERE id=?",
                         (utcnow(), prev["id"]))
        conn.execute("UPDATE prob_employees SET contract_type=?, updated_at=? WHERE id=?", (ctype, utcnow(), emp_id))
        audit(conn, user, "hrm_contract_add", f"{emp['employee_code']}: {ctype} {start}..{end or ''}")
    return _run(go)


def contracts_of(conn, emp_id):
    t = today()
    out = []
    for r in conn.execute("SELECT * FROM hrm_contracts WHERE employee_id=? ORDER BY seq DESC", (emp_id,)):
        d = dict(r)
        d["days_left"] = (date.fromisoformat(d["end_date"]) - t).days if d["end_date"] else None
        out.append(d)
    return out


def reminder_days():
    try:
        return max(1, min(int(setting("contract_reminder_days", "60") or 60), 365))
    except ValueError:
        return 60


# a fixed term that ran out while the person still works and nothing newer was signed
_LAPSED = ("(c.status='expired' AND " + ACTIVE_SQL + " AND COALESCE(e.is_deleted,0)=0 AND NOT EXISTS (SELECT 1 FROM "
           "hrm_contracts n WHERE n.employee_id=c.employee_id AND n.seq>c.seq))")


def contract_sweep(conn):
    """Expire lapsed contracts; ring HR (hrm owners + Personnel) once per contract expiring within the
    reminder window, and once more when it ran out with the employee still working on no newer one.
    Idempotent (ext_key). Returns (expired, reminded)."""
    t = today()
    lapsed = conn.execute("SELECT c.id, c.end_date, e.employee_code, e.id AS emp_id FROM hrm_contracts c JOIN prob_employees e "
                          f"ON e.id=c.employee_id WHERE c.status='active' AND c.end_date IS NOT NULL AND c.end_date<? AND "
                          f"{ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0", (t.isoformat(),)).fetchall()
    for r in lapsed:
        bell_hr(conn, "Working without a contract", f"{r['employee_code']} — contract ended {r['end_date']} and was not renewed",
                f"/hr/employees/{r['emp_id']}?tab=contracts", f"hrm:contract_lapsed:{r['id']}", severity="critical")
    expired = conn.execute("UPDATE hrm_contracts SET status='expired', updated_at=? WHERE status='active' "
                           "AND end_date IS NOT NULL AND end_date<?", (utcnow(), t.isoformat())).rowcount or 0
    soon = (t + timedelta(days=reminder_days())).isoformat()
    reminded = 0
    for r in conn.execute("SELECT c.id, c.end_date, e.employee_code, e.employee_name, e.id AS emp_id "
                          "FROM hrm_contracts c JOIN prob_employees e ON e.id=c.employee_id "
                          "WHERE c.status='active' AND c.end_date IS NOT NULL AND c.end_date>=? AND c.end_date<=?",
                          (t.isoformat(), soon)).fetchall():
        reminded += bell_hr(conn, "Contract expiring", f"{r['employee_code']} — contract ends {r['end_date']}",
                            f"/hr/employees/{r['emp_id']}?tab=contracts", f"hrm:contract:{r['id']}:{r['end_date']}")
    return expired, reminded


def contracts_list(user, f, lang="en"):
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        sql, params, level = scope_sql(user, "e", me)
        if level != "hr":
            return [], 0
        where, args = [sql], list(params)
        t = today()
        view = f.get("view") or "expiring"
        if view == "none":               # active employees with no live contract at all
            rows = conn.execute(
                "SELECT e.id AS employee_id, e.employee_code, e.employee_name, e.name_ar, e.contract_type, e.department, "
                "e.hire_date AS start_date, d.name_en AS d_en, d.name_ar AS d_ar, d.name_tr AS d_tr FROM prob_employees e "
                f"LEFT JOIN hrm_departments d ON d.id=e.dept_id WHERE {sql} AND {ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 "
                "AND NOT EXISTS (SELECT 1 FROM hrm_contracts c WHERE c.employee_id=e.id AND c.status='active') "
                "ORDER BY e.hire_date IS NULL, e.hire_date, e.employee_code", params).fetchall()
            out = [dict(r, status="none", dept=label(dict(r), "d", lang) or r["department"]) for r in rows[:500]]
            return out, len(rows)
        if view == "expiring":
            where.append(f"((c.status='active' AND c.end_date IS NOT NULL AND c.end_date<=?) OR {_LAPSED})")
            args.append((t + timedelta(days=to_int(f.get("days")) or reminder_days())).isoformat())
        elif view in ("active", "expired", "superseded", "ended"):
            where.append("c.status=?")
            args.append(view)
        if f.get("type") in CONTRACT_TYPES:
            where.append("c.contract_type=?")
            args.append(f["type"])
        total = conn.execute("SELECT COUNT(*) AS n FROM hrm_contracts c JOIN prob_employees e ON e.id=c.employee_id WHERE "
                             + " AND ".join(where), args).fetchone()["n"]
        rows = conn.execute(
            "SELECT c.*, e.employee_code, e.employee_name, e.name_ar, d.name_en AS d_en, d.name_ar AS d_ar, "
            "d.name_tr AS d_tr, e.department FROM hrm_contracts c JOIN prob_employees e ON e.id=c.employee_id "
            "LEFT JOIN hrm_departments d ON d.id=e.dept_id WHERE " + " AND ".join(where)
            + " ORDER BY CASE WHEN c.status='expired' THEN 0 ELSE 1 END, c.end_date IS NULL, c.end_date, c.id LIMIT 500", args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["dept"] = label(d, "d", lang) or d.get("department")
            d["days_left"] = (date.fromisoformat(d["end_date"]) - t).days if d["end_date"] else None
            out.append(d)
        return out, total
    finally:
        conn.close()


# ---- shared-table summaries (leave ledger, closed attendance months, salary) ----------------
def leave_summary(conn, emp_id):
    types = [r["leave_type"] for r in conn.execute(
        "SELECT DISTINCT leave_type FROM hrm_leave_ledger WHERE employee_id=? ORDER BY leave_type", (emp_id,))]
    return [{"leave_type": t_, "balance": k.leave_balance(conn, emp_id, t_, today())} for t_ in types]


def attendance_summary(conn, emp_id, n=6):
    out = []
    for r in conn.execute("SELECT * FROM hrm_att_month_totals WHERE employee_id=? ORDER BY period DESC LIMIT ?",
                          (emp_id, n)):
        d = dict(r)
        for c in ("worked_days", "absent_days", "unpaid_leave_days", "penalties_days"):
            d[c] = k.days(d[c])
        d["ot_total"] = sum(int(v) for v in json.loads(d.get("ot_minutes_json") or "{}").values())
        out.append(d)
    return out


def attendance_days(conn, emp_id, n=62):
    return [dict(r) for r in conn.execute(
        "SELECT work_date, status, check_in, check_out, late_minutes FROM ppl_attendance WHERE employee_id=? AND work_date<=? "
        "ORDER BY work_date DESC LIMIT ?", (emp_id, today().isoformat(), n))]


def salary_rows(conn, emp_id):
    return [dict(r, amount=k.money(r["amount"])) for r in conn.execute(
        "SELECT * FROM hrm_salaries WHERE employee_id=? ORDER BY COALESCE(valid_from,'') DESC, id DESC LIMIT 60", (emp_id,))]


def assignments(conn, emp_id):
    return [dict(r) for r in conn.execute(
        "SELECT a.*, d.name_en AS d_en, s.name_en AS s_en, j.name_en AS j_en, g.name_en AS g_en, "
        "m.employee_code AS mgr_code FROM hrm_assignments a "
        "LEFT JOIN hrm_departments d ON d.id=a.dept_id LEFT JOIN hrm_sections s ON s.id=a.section_id "
        "LEFT JOIN hrm_jobs j ON j.id=a.job_id LEFT JOIN hrm_grades g ON g.id=a.grade_id "
        "LEFT JOIN prob_employees m ON m.id=a.manager_employee_id "
        "WHERE a.employee_id=? ORDER BY a.valid_from DESC, a.id DESC", (emp_id,))]


def employee_file(user, emp_id, lang="en", tab=None):
    """What the /hr/employees/<id> tabs show, already masked for this viewer. With `tab` only that
    tab's data is read (the others are empty)."""
    conn = get_db()
    try:
        emp = get_employee(conn, emp_id, lang)
        lvl = access(user, emp, conn)
        if not lvl:
            return None
        show_s = lvl == "hr" and user_has_permission(user, "hrm_sensitive_view")
        nid = pii.dec(emp.get("national_id_enc"))
        emp["national_id"] = pii.mask(nid, show_s) if lvl in ("hr", "self") else ""
        emp["nid_unreadable"] = nid is None

        def read(name, fn):
            return fn() if tab in (None, name) else []
        out = {"emp": emp, "level": lvl, "show_sensitive": show_s,
               "show_amounts": lvl == "hr" and user_has_permission(user, "hrm_pay_amounts_view"),
               "assignments": read("assignments", lambda: assignments(conn, emp_id)),
               "contracts": read("contracts", lambda: contracts_of(conn, emp_id)),
               "leave": read("time", lambda: leave_summary(conn, emp_id)),
               "attendance": read("time", lambda: attendance_summary(conn, emp_id)),
               # None: the reader has no right to single days (the closed months stay)
               "days": read("time", lambda: attendance_days(conn, emp_id))
               if lvl == "hr" and user_has_permission(user, "hrm_time_view") else None,
               "events": read("history", lambda: k.events(conn, employee_id=emp_id))}
        if lvl in ("hr", "self"):
            from .confirm import bank_waiting
            from .profile_ext import custody
            out["docs"] = read("documents", lambda: docs(conn, emp_id, user, lvl, lang))
            out["bank"] = read("bank", lambda: bank(conn, emp_id, show_s))
            out["bank_waiting"] = read("bank", lambda: bank_waiting(conn, emp_id)) or None
            out["statutory"] = read("statutory", lambda: statutory(conn, emp_id))
            out["custody"] = read("custody", lambda: custody(conn, emp_id))
            out["past"] = read("personal", lambda: past_service(conn, emp_id))
        if lvl == "hr":
            from .confirm import agreed_salary
            a = agreed_salary(conn, emp)
            # whoever may not see amounts learns only that payroll has something to confirm
            out["agreed"] = a if a is None or out["show_amounts"] else {"ref": a["ref"], "from": a["from"]}
        if out["show_amounts"]:
            out["salaries"] = read("assignments", lambda: salary_rows(conn, emp_id))
        out["file_instance"] = file_instance(conn, emp_id)
        return out
    finally:
        conn.close()


# ---- directory / org chart / birthdays / data quality ---------------------------------------
def directory(q="", dept=None, page=1, lang="en", size=40):
    conn = get_db()
    try:
        where, args = [ACTIVE_SQL, "COALESCE(e.is_deleted,0)=0"], []
        if q:
            where.append("(LOWER(e.employee_code) LIKE LOWER(?) OR LOWER(e.employee_name) LIKE LOWER(?) OR "
                         "LOWER(COALESCE(e.name_ar,'')) LIKE LOWER(?) OR LOWER(COALESCE(d.name_en,e.department,'')) "
                         "LIKE LOWER(?))")
            args += [f"%{q}%"] * 4
        if to_int(dept):
            where.append("e.dept_id=?")
            args.append(to_int(dept))
        w = " AND ".join(where)
        total = conn.execute("SELECT COUNT(*) AS n FROM prob_employees e LEFT JOIN hrm_departments d ON "
                             f"d.id=e.dept_id WHERE {w}", args).fetchone()["n"]
        rows = conn.execute(_EMP_SQL + f"WHERE {w} ORDER BY e.employee_name LIMIT {int(size)} "
                            f"OFFSET {(max(page, 1) - 1) * int(size)}", args).fetchall()
        # colleagues see work data only: no birth date, ID, phone, bank or pay
        keep = ("id", "employee_code", "display_name", "dept", "sect", "job", "loc", "status")
        return [{c: decorate(r, lang)[c] for c in keep} for r in rows], total
    finally:
        conn.close()


def org_tree(lang="en"):
    conn = get_db()
    try:
        heads = {r["dept_id"]: r["n"] for r in conn.execute(
            f"SELECT e.dept_id, COUNT(*) AS n FROM prob_employees e WHERE {ACTIVE_SQL} AND "
            "COALESCE(e.is_deleted,0)=0 GROUP BY e.dept_id")}
        sect_n = {r["section_id"]: r["n"] for r in conn.execute(
            f"SELECT e.section_id, COUNT(*) AS n FROM prob_employees e WHERE {ACTIVE_SQL} AND "
            "COALESCE(e.is_deleted,0)=0 GROUP BY e.section_id")}
        depts = [dict(r) for r in conn.execute(
            "SELECT d.*, h.employee_code AS head_code, h.employee_name AS head_name FROM hrm_departments d "
            "LEFT JOIN prob_employees h ON h.id=d.head_employee_id WHERE d.active=1 ORDER BY d.name_en")]
        sects = [dict(r) for r in conn.execute("SELECT * FROM hrm_sections WHERE active=1 ORDER BY name_en")]
        by_parent = {}
        for d in depts:
            d["label"] = d.get(f"name_{lang}") or d["name_en"]
            d["count"] = heads.get(d["id"], 0)
            d["sections"] = [dict(s, label=s.get(f"name_{lang}") or s["name_en"], count=sect_n.get(s["id"], 0))
                             for s in sects if s["department_id"] == d["id"]]
            by_parent.setdefault(d["parent_id"], []).append(d)
        ids = {d["id"] for d in depts}
        for d in depts:
            d["children"] = by_parent.get(d["id"], [])
        roots = [d for d in depts if not d["parent_id"] or d["parent_id"] not in ids]
        return {"roots": roots, "total": sum(heads.values()), "unassigned": heads.get(None, 0)}
    finally:
        conn.close()


def birthdays(start=None, n_days=7, lang="en"):
    """Day and month only — never the year (the year is the age)."""
    import calendar
    start = start or today()
    window = [start + timedelta(days=i) for i in range(max(1, min(n_days, 31)))]
    keys = [d.strftime("%m-%d") for d in window]
    if any(d.month == 2 and d.day == 28 and not calendar.isleap(d.year) for d in window):
        keys.append("02-29")
    conn = get_db()
    try:
        rows = conn.execute(_EMP_SQL + f"WHERE {ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 AND e.birth_date IS NOT NULL "
                            f"AND substr(e.birth_date, 6, 5) IN ({','.join('?' * len(keys))})", keys).fetchall()
    finally:
        conn.close()
    real = {d.strftime("%m-%d"): i for i, d in enumerate(window)}
    out = []
    for r in rows:
        d = decorate(r, lang)
        md = r["birth_date"][5:10]
        idx = real.get(md, real.get("02-28", 99))      # 29 Feb is kept on 28 Feb in a common year
        out.append({"id": d["id"], "name": d["display_name"], "dept": d["dept"], "md": md,
                    "today": idx == 0, "order": idx})
    return sorted(out, key=lambda x: (x["order"], x["name"] or ""))


DQ_ISSUES = ("under_age", "no_birth_date", "no_contract", "no_salary", "no_bank", "no_hire_date", "no_department",
             "no_manager", "manager_exited", "no_national_id", "duplicate_national_id", "nid_birth", "no_probation", "no_shift")


def data_quality(user, lang="en"):
    """Computed exceptions on the master (never stored). National ID values are never shown.
    no_probation: hired in the last year, not confirmed, no probation date (older staff are long past it)."""
    conn = get_db()
    try:
        sql, params, level = scope_sql(user, "e", None)
        if level != "hr":
            return []
        t = today().isoformat()

        def has(table, cond, args=()):          # employee ids that have such a row: one query per check
            return {r["employee_id"] for r in conn.execute(f"SELECT DISTINCT employee_id FROM {table} WHERE {cond}", args)}
        contract = has("hrm_contracts", "status='active'")
        salary = has("hrm_salaries", "component='basic' AND valid_from<=? AND (valid_to IS NULL OR valid_to>=?)", (t, t))
        paid_to = has("hrm_bank_accounts", "valid_to IS NULL OR valid_to>=?", (t,))
        limit, recent = min_age(conn), (today() - timedelta(days=365)).isoformat()
        rows = conn.execute(
            "SELECT e.id, e.employee_code, e.employee_name, e.name_ar, e.department, e.dept_id, e.manager_employee_id, "
            "e.hire_date, e.joining_date, e.birth_date, e.national_id_enc, e.national_id_hash, e.shift_id, e.pay_group, "
            "e.probation_end_date, e.confirmed_on, e.contract_type, "
            "d.name_en AS d_en, d.name_ar AS d_ar, d.name_tr AS d_tr, m.employment_status AS m_status, m.active AS m_active "
            "FROM prob_employees e LEFT JOIN hrm_departments d ON d.id=e.dept_id LEFT JOIN prob_employees m ON "
            f"m.id=e.manager_employee_id WHERE {sql} AND {ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 "
            "ORDER BY e.employee_code", params).fetchall()
        heads = {r["head_employee_id"] for r in conn.execute("SELECT head_employee_id FROM hrm_departments")}
        dups = {r["national_id_hash"] for r in conn.execute(
            "SELECT national_id_hash FROM prob_employees WHERE national_id_hash IS NOT NULL "
            "GROUP BY national_id_hash HAVING COUNT(*)>1")}
        out = []
        for r in rows:
            e = dict(r)
            mgr = e["manager_employee_id"]
            said = pii.nid_birth(pii.dec(e["national_id_enc"]))
            bad = {"under_age": under_age(e["birth_date"], None, limit), "no_birth_date": not e["birth_date"],
                   "no_contract": e["id"] not in contract, "no_salary": e["id"] not in salary,
                   "no_bank": e["id"] not in paid_to and (e["pay_group"] or "").lower() != "cash",
                   "no_hire_date": not e["hire_date"] and not e["joining_date"], "no_department": not e["dept_id"],
                   "no_manager": not mgr and e["id"] not in heads,
                   "manager_exited": mgr and status_of({"employment_status": e["m_status"], "active": e["m_active"]}) == "exited",
                   "no_national_id": not e["national_id_enc"], "duplicate_national_id": e["national_id_hash"] in dups,
                   "nid_birth": said == "" or bool(said and e["birth_date"] and e["birth_date"][:10] != said),
                   "no_probation": not e["probation_end_date"] and not e["confirmed_on"] and e["contract_type"] != "indefinite"
                   and (e["hire_date"] or e["joining_date"] or "") >= recent,
                   "no_shift": not e["shift_id"]}
            for issue in DQ_ISSUES:
                if bad[issue]:
                    out.append({"id": e["id"], "code": e["employee_code"], "issue": issue, "mgr": mgr,
                                "name": e["name_ar"] if lang == "ar" and e["name_ar"] else e["employee_name"],
                                "dept": label(e, "d", lang) or e["department"]})
        return out
    finally:
        conn.close()


# ---- self-service ------------------------------------------------------------------------
# Tiles other lanes' pages get when they exist (path -> i18n key, icon). Checked at render.
ME_TILES = (("/hr/me/profile", "hrm.core.me.t_profile", "user"),
            ("/hr/me/leave", "hrm.core.me.t_leave", "clock"),
            ("/hr/me/attendance", "hrm.core.me.t_attendance", "check"),
            ("/hr/me/payslips", "hrm.core.me.t_payslips", "wallet"),
            ("/hr/me/requests", "hrm.core.me.t_requests", "report"),
            ("/hr/approvals", "hrm.core.me.t_approvals", "check"),
            ("/hr/team", "hrm.core.me.t_team", "users"),
            ("/hr/me/onboarding", "hrm.core.me.t_onboarding", "rocket"),
            ("/hr/me/exit", "hrm.core.me.t_exit", "logout"),
            ("/hr/directory", "hrm.core.me.t_directory", "search"),
            ("/hr/org", "hrm.core.me.t_org", "map"),
            ("/hr/me/letter.pdf", "hrm.core.me.t_letter", "book"),
            ("/hr/me/salary-letter.pdf", "hrm.core.me.t_salary_letter", "wallet"))


def my_requests(user):
    """HR workflow instances I raised or that are about me (verified link)."""
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        rows = conn.execute(
            "SELECT i.*, (SELECT step_key FROM hrm_wf_tasks t WHERE t.instance_id=i.id AND t.status='open' "
            "ORDER BY t.id LIMIT 1) AS open_step FROM hrm_wf_instances i WHERE i.requester_user_id=? "
            "OR (i.subject_type='employee' AND i.subject_id=?) "
            "OR (i.subject_type IN ('job_change','exit') AND i.context_json LIKE ?) "
            "ORDER BY i.id DESC LIMIT 50",
            (user["id"], me or -1, f'%"employee_id": {me or -1}%' if me else "%-impossible-%")).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            ctx = json.loads(d.get("context_json") or "{}")
            if d["subject_type"] in ("job_change", "exit") and d["requester_user_id"] != user["id"] \
                    and ctx.get("employee_id") != me:
                continue        # the LIKE was only a pre-filter
            if d["subject_type"] == "er_case" and ctx.get("employee_id") != me:
                continue        # an ER case about somebody else: a manager who reported it does not follow it
            if d["process_key"] == "p24_job_change" and d["requester_user_id"] != user["id"] and d["status"] == "open":
                continue        # an employee hears of a job change once it is decided, not while it is debated
            out.append(d)
        return out
    finally:
        conn.close()


def correction_request(user, text):
    """An employee asks HR to correct their data: one bell row to the HR owners."""
    text = (text or "").strip()[:500]
    if not text:
        return "hrm.core.err.text_required"
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        if not me:
            return "hrm.core.err.no_link"
        emp = get_employee(conn, me)
        bell(conn, "Data correction request", f"{emp['employee_code']}: {text}", f"/hr/employees/{me}")
        audit(conn, user, "hrm_correction_request", emp["employee_code"])
        conn.commit()
        return None
    finally:
        conn.close()


def team(user, lang="en"):
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        if not me:
            return []
        return [decorate(r, lang) for r in conn.execute(
            _EMP_SQL + "WHERE e.manager_employee_id=? AND COALESCE(e.is_deleted,0)=0 ORDER BY e.employee_code",
            (me,)).fetchall()]
    finally:
        conn.close()


# ---- account links (calls phase 0's verified link) ------------------------------------------
def link_candidates(q=""):
    conn = get_db()
    try:
        like = f"%{q}%"
        return [dict(r) for r in conn.execute(
            "SELECT u.id, u.username, u.full_name, u.employee_id AS typed_code, u.hrm_link_verified, "
            "e.id AS emp_id, e.employee_code FROM users u LEFT JOIN prob_employees e ON e.user_id=u.id "
            "WHERE u.is_active=1 AND (? = '' OR LOWER(u.username) LIKE LOWER(?) OR LOWER(COALESCE(u.full_name,'')) "
            "LIKE LOWER(?) OR LOWER(COALESCE(u.employee_id,'')) LIKE LOWER(?)) ORDER BY u.username LIMIT 200",
            (q, like, like, like))]
    finally:
        conn.close()


def unlinked_suggestions(lang="en", user=None):
    """Accounts whose self-typed employee code matches an employee not yet linked (HR confirms); with `user`
    only the employees of their department limit."""
    scope, args = dept_scope_sql(user, "e") if user else ("1=1", [])
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT u.id AS user_id, u.username, u.full_name, e.id AS emp_id, e.employee_code, e.employee_name, e.name_ar "
            "FROM users u JOIN prob_employees e ON e.employee_code=u.employee_id "
            "WHERE u.is_active=1 AND COALESCE(u.hrm_link_verified,0)=0 AND e.user_id IS NULL "
            f"AND COALESCE(e.is_deleted,0)=0 AND {scope} ORDER BY e.employee_code LIMIT 200", args)]
    finally:
        conn.close()
    codes = [r["emp_id"] for r in rows]
    for r in rows:
        # the user typed the code, so it proves nothing: 'sure' also needs two names in common and no rival
        typed = set(_norm(r["full_name"] or "").split())
        names = [set(_norm(n or "").split()) for n in (r["employee_name"], r["name_ar"])]
        r["sure"] = codes.count(r["emp_id"]) == 1 and any(len(typed & n) >= 2 for n in names)
    return rows


def confirm_links(pairs, user):
    """HR ticked several suggestions: each goes through link_user, and only while it is still a
    suggestion. Returns (linked, refused)."""
    open_ = {(r["user_id"], r["emp_id"]) for r in unlinked_suggestions(user=user)}
    ok = bad = 0
    for p in list(dict.fromkeys(pairs))[:200]:
        uid, _, eid = str(p).partition(":")
        pair = (to_int(uid), to_int(eid))
        done = pair in open_ and p0.link_user(pair[1], pair[0], user)[0]
        ok, bad = ok + bool(done), bad + (not done)
    return ok, bad


# ---- export (gated by hrm_data_export, audited) ------------------------------------------------
def export_rows(user, f, lang="en"):
    from app.services.reports import _cell        # spreadsheet formula-injection guard
    rows, _, level = list_employees(user, f, lang, limit=100000)
    show_s = user_has_permission(user, "hrm_sensitive_view")
    head = ["code", "name", "name_ar", "department", "section", "job", "grade", "location", "status",
            "file_status", "hire_date", "gender", "national_id", "birth_date", "address", "phone", "insurance_no",
            "contract_type", "contract_start", "contract_end", "exit_date"]
    out = [head]
    conn = get_db()
    try:                    # one query each, never one per person; the newest row wins
        deal = {r["employee_id"]: r for r in conn.execute(
            "SELECT employee_id, contract_type, start_date, end_date FROM hrm_contracts WHERE status IN ('active','expired') "
            "ORDER BY employee_id, seq, id").fetchall()}
        si = {r["employee_id"]: r["number"] for r in conn.execute(
            "SELECT employee_id, number FROM hrm_statutory_registrations WHERE kind='si' AND cancelled_on IS NULL "
            "ORDER BY id").fetchall()}
    finally:
        conn.close()
    for e in rows:
        ct = deal.get(e["id"])
        nid = pii.dec(e.get("national_id_enc"))
        out.append([e["employee_code"], e["employee_name"], e.get("name_ar") or "", e["dept"] or "",
                    e["sect"] or "", e["job"] or "", e["grade"] or "", e["loc"] or "", e["status"],
                    e.get("file_status") or "", e.get("hire_date") or e.get("joining_date") or "",
                    e.get("gender") or "", pii.mask(nid, show_s) or "",
                    *((e.get("birth_date") or "", e.get("address") or "", e.get("phone") or "", si.get(e["id"]) or "")
                      if show_s else ("",) * 4),
                    *((ct["contract_type"], ct["start_date"], ct["end_date"] or "") if ct
                      else (e.get("contract_type") or "", "", "")), e.get("exit_date") or ""])
        out[-1] = [_cell(v) for v in out[-1]]
    conn = get_db()
    try:
        audit(conn, user, "hrm_data_export", f"employees: {len(rows)} rows, sensitive={'yes' if show_s else 'no'}")
        conn.commit()
    finally:
        conn.close()
    return out


# ---- cross-surface: platform search + /my-work (lane A) -----------------------------------------
def search_entities(user, q, lang="en"):
    """Employees (in this user's scope), job changes and exits the user may open, for /search."""
    out = []
    rows, _, level = list_employees(user, {"q": q}, lang, limit=8)
    if level:
        for e in rows:
            out.append({"type": "employee", "name": f"{e['employee_code']} · {e['display_name']}",
                        "sub": e.get("dept") or "Employee", "url": f"/hr/employees/{e['id']}"})
    from app.hrm.changes import services as CH
    from app.hrm.exit import services as X
    if user_has_permission(user, ("hrm_changes_view", "hrm_changes_manage", "hrm_changes_approve")):
        for c in CH.listing(user, {"q": q}, lang)[:5]:
            out.append({"type": "job_change", "name": f"{c['employee_code']} · {c['kind']}",
                        "sub": "Job change", "url": f"/hr/changes/{c['id']}"})
    if user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage")):
        for x in X.listing(user, {"q": q}, lang)[:5]:
            out.append({"type": "exit", "name": f"{x['reference']} · {x['employee_code']}",
                        "sub": "End of service", "url": f"/hr/exits/{x['id']}"})
    return out


def my_work_items(user):
    """(i18n key, count, url) rows for /my-work: what HR lane A wants this user to look at."""
    out = []
    conn = get_db()
    try:
        if user_has_permission(user, "hrm_core_view"):
            soon = (today() + timedelta(days=reminder_days())).isoformat()
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_contracts c JOIN prob_employees e ON e.id=c.employee_id WHERE "
                             f"(c.status='active' AND c.end_date IS NOT NULL AND c.end_date<=?) OR {_LAPSED}",
                             (soon,)).fetchone()["n"]
            if n:
                out.append(("hrm.core.mw.contracts", n, "/hr/contracts"))
            n = conn.execute("SELECT COUNT(*) AS n FROM prob_employees WHERE employment_status='draft' "
                             "AND COALESCE(is_deleted,0)=0").fetchone()["n"]
            if n:
                out.append(("hrm.core.mw.drafts", n, "/hr/employees?status=draft"))
            # ---- lane J: documents expiring inside the reminder window ----
            from .profile_ext import reminder_days as _doc_days
            dsql, dargs = dept_scope_sql(user, "e")          # the same department scope as the page
            n = conn.execute(f"SELECT COUNT(*) AS n FROM hrm_employee_docs d JOIN prob_employees e ON e.id=d.employee_id "
                             f"WHERE d.expiry_date IS NOT NULL AND d.expiry_date<=? AND {ACTIVE_SQL} "
                             f"AND COALESCE(e.is_deleted,0)=0 AND {dsql}",
                             [(today() + timedelta(days=_doc_days())).isoformat()] + dargs).fetchone()["n"]
            if n:
                out.append(("hrm.core.mw.docs_expiring", n, "/hr/documents/expiring"))
            # ---- end lane J ----
        if user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage")):
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_exits WHERE status IN ('in_progress','approved')").fetchone()["n"]
            if n:
                out.append(("hrm.core.mw.exits", n, "/hr/exits?status=in_progress"))
        me = wf._employee_of_user(conn, user["id"])
        if me and conn.execute("SELECT 1 FROM hrm_exits WHERE employee_id=? AND status IN ('in_progress','approved')",
                               (me,)).fetchone():
            out.append(("hrm.core.mw.my_exit", 1, "/hr/me/exit"))
        return out
    except Exception:
        conn.rollback()
        return []
    finally:
        conn.close()
