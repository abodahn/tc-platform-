"""HR lane J — organisation extras.

  * quick_names: inline edit of a row's code / Arabic / Turkish name (/hr/settings/org)
  * missing_names: departments / sections backfilled from text that still lack them (the hint)
  * positions: establishment control — budgeted headcount per department / section / job vs the
    active employees there and the requisitions already in flight; the gap is the vacancy that
    'Raise requisition' feeds into recruitment (/hr/recruit/requisitions/new, prefilled)
"""
from app.db import get_db, utcnow
from app.hrm.constants import ORG_KINDS

from . import services as S

TABLES = {"departments": "hrm_departments", "sections": "hrm_sections", "jobs": "hrm_jobs",
          "grades": "hrm_grades", "cost_centers": "hrm_cost_centers", "locations": "hrm_locations"}
# requisition states that still hold seats nobody has been hired into yet
REQ_IN_FLIGHT = ("submitted", "needs_justification", "in_approval", "approved", "open", "partially_filled")


def missing_names(kind):
    """Rows of `kind` with no Arabic name or no code (only departments / sections are backfilled)."""
    if kind not in ORG_KINDS:
        return []
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            f"SELECT id, name_en, name_ar, name_tr, code FROM {TABLES[kind]} WHERE active=1 AND "
            "(COALESCE(TRIM(name_ar),'')='' OR COALESCE(TRIM(code),'')='') ORDER BY name_en")]
    finally:
        conn.close()


def quick_names(kind, row_id, form, user):
    """Set code / name_ar / name_tr of one row; the English name and links are untouched. -> error | None"""
    if kind not in ORG_KINDS:
        return "hrm.msg.bad_kind"
    table = TABLES[kind]
    vals = {"code": (form.get("code") or "").strip()[:30] or None,
            "name_ar": (form.get("name_ar") or "").strip()[:120] or None,
            "name_tr": (form.get("name_tr") or "").strip()[:120] or None}
    conn = get_db()
    try:
        r = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
        if not r:
            return "hrm.msg.not_found"
        if vals["code"] and conn.execute(f"SELECT 1 FROM {table} WHERE LOWER(code)=LOWER(?) AND id<>?",
                                         (vals["code"], row_id)).fetchone():
            return "hrm.core.org.err_code_taken"
        conn.execute(f"UPDATE {table} SET code=?, name_ar=?, name_tr=?, updated_at=? WHERE id=?",
                     (vals["code"], vals["name_ar"], vals["name_tr"], utcnow(), row_id))
        S.audit(conn, user, "hrm_org_names", f"{kind} {row_id}: code={vals['code'] or '-'}")
        conn.commit()
        return None
    except Exception:
        conn.rollback()
        return "hrm.msg.save_failed"
    finally:
        conn.close()


# ---- positions / headcount ------------------------------------------------------------------
def _lbl(r, base, lang):
    return r.get(f"{base}_{lang}") or r.get(f"{base}_en")


def positions(lang="en"):
    """Every active position with budget, actual, in flight and the open gap; plus the
    staffed department / job pairs that have no position at all (unbudgeted heads)."""
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT p.*, d.name_en AS d_en, d.name_ar AS d_ar, d.name_tr AS d_tr, "
            "s.name_en AS s_en, s.name_ar AS s_ar, s.name_tr AS s_tr, "
            "j.name_en AS j_en, j.name_ar AS j_ar, j.name_tr AS j_tr FROM hrm_positions p "
            "LEFT JOIN hrm_departments d ON d.id=p.dept_id LEFT JOIN hrm_sections s ON s.id=p.section_id "
            "LEFT JOIN hrm_jobs j ON j.id=p.job_id WHERE p.active=1 ORDER BY d.name_en, s.name_en IS NOT NULL, s.name_en, j.name_en")]
        staff = [dict(r) for r in conn.execute(
            f"SELECT e.dept_id, e.section_id, e.job_id, COUNT(*) AS n FROM prob_employees e WHERE {S.ACTIVE_SQL} "
            "AND COALESCE(e.is_deleted,0)=0 GROUP BY e.dept_id, e.section_id, e.job_id")]
        try:
            reqs = [dict(r) for r in conn.execute(
                "SELECT r.dept_id, r.section_id, r.job_id, r.headcount, r.status, r.id, "
                "(SELECT COALESCE(SUM(v.filled),0) FROM hrm_vacancies v WHERE v.requisition_id=r.id) AS filled "
                f"FROM hrm_requisitions r WHERE r.status IN ({','.join('?' * len(REQ_IN_FLIGHT))})", REQ_IN_FLIGHT)]
        except Exception:
            conn.rollback()
            reqs = []
        # the recruitment manpower plan is the budget a requisition is matched to (services.mpp_check):
        # each position shows its approved plan line for this year, so 'Raise requisition' is predictable
        try:
            plan = {(r["dept_id"], r["job_id"]): (r["planned_hc"], r["budgeted"]) for r in conn.execute(
                "SELECT dept_id, job_id, planned_hc, budgeted FROM hrm_mpp WHERE period=? AND status='approved'",
                (str(S.today().year),)).fetchall()}
        except Exception:
            conn.rollback()
            plan = {}
    finally:
        conn.close()
    # every head (and requisition) counts once: in its own section's position, else the department-wide one
    idx = {(p["dept_id"], p["job_id"], p["section_id"]): p for p in rows}

    def home(x):
        own = idx.get((x["dept_id"], x["job_id"], x["section_id"])) if x["section_id"] is not None else None
        return own or idx.get((x["dept_id"], x["job_id"], None))
    for p in rows:
        p["actual"] = p["in_flight"] = 0
    unbudgeted = 0
    for x in staff:
        p = home(x)
        if p is None:
            unbudgeted += x["n"]
        else:
            p["actual"] += x["n"]
    for x in reqs:
        p = home(x)
        if p is not None:
            p["in_flight"] += max(int(x["headcount"] or 0) - int(x["filled"] or 0), 0)
    for p in rows:
        p["gap"] = max(int(p["budgeted"] or 0) - p["actual"] - p["in_flight"], 0)
        p["over"] = max(p["actual"] - int(p["budgeted"] or 0), 0)
        p["dept"], p["sect"], p["job"] = _lbl(p, "d", lang), _lbl(p, "s", lang), _lbl(p, "j", lang)
        pl = plan.get((p["dept_id"], p["job_id"]))
        p["plan_hc"] = pl[0] if pl else None
        p["plan_ok"] = bool(pl and pl[1])
    tot = {k: sum(p[k] for p in rows) for k in ("actual", "in_flight", "gap", "over")}
    tot["budgeted"] = sum(int(p["budgeted"] or 0) for p in rows)
    return {"rows": rows, "totals": tot, "unbudgeted": unbudgeted}


def save_position(form, user, pid=None):
    """Create / update one position (hrm_core_manage). -> error | None"""
    dept, job, sect = S.to_int(form.get("dept_id")), S.to_int(form.get("job_id")), S.to_int(form.get("section_id"))
    n = S.to_int(form.get("budgeted"))
    if not dept or not job:
        return "hrm.core.pos.err_dept_job"
    if n is None or n < 0 or n > 100000:
        return "hrm.core.pos.err_budget"
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM hrm_departments WHERE id=?", (dept,)).fetchone() or \
                not conn.execute("SELECT 1 FROM hrm_jobs WHERE id=?", (job,)).fetchone() or \
                (sect and not conn.execute("SELECT 1 FROM hrm_sections WHERE id=? AND (department_id=? OR "
                                           "department_id IS NULL)", (sect, dept)).fetchone()):
            return "hrm.core.pos.err_dept_job"
        dup = conn.execute("SELECT id FROM hrm_positions WHERE active=1 AND dept_id=? AND job_id=? AND "
                           "COALESCE(section_id,0)=?", (dept, job, sect or 0)).fetchone()
        if dup and dup["id"] != pid:
            return "hrm.core.pos.err_duplicate"
        now = utcnow()
        note = (form.get("note") or "").strip()[:300] or None
        if pid:
            if not conn.execute("SELECT 1 FROM hrm_positions WHERE id=?", (pid,)).fetchone():
                return "hrm.msg.not_found"
            active = 0 if form.get("active") == "0" else 1
            conn.execute("UPDATE hrm_positions SET dept_id=?, section_id=?, job_id=?, budgeted=?, note=?, active=?, "
                         "updated_at=? WHERE id=?", (dept, sect, job, n, note, active, now, pid))
        else:
            conn.execute("INSERT INTO hrm_positions (dept_id, section_id, job_id, budgeted, note, active, created_by, "
                         "created_at, updated_at) VALUES (?,?,?,?,?,1,?,?,?)",
                         (dept, sect, job, n, note, user.get("username"), now, now))
        S.audit(conn, user, "hrm_position_save", f"dept {dept} job {job} section {sect or '-'}: budget {n}")
        conn.commit()
        return None
    except Exception:
        conn.rollback()
        return "hrm.msg.save_failed"
    finally:
        conn.close()


def get_position(pid):
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_positions WHERE id=?", (pid,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()

