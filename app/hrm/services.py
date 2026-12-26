"""HR module — org-structure CRUD helpers + the verified user<->employee link (phase 0)."""
from app.db import get_db, log_audit, utcnow

from .constants import ORG_KINDS

# kind -> (table, extra integer columns the form may set)
ORG_TABLES = {
    "departments": ("hrm_departments", ("parent_id",)),
    "sections": ("hrm_sections", ("department_id",)),
    "jobs": ("hrm_jobs", ("department_id", "grade_id")),
    "grades": ("hrm_grades", ("level",)),
    "cost_centers": ("hrm_cost_centers", ()),
    "locations": ("hrm_locations", ()),
}
assert set(ORG_TABLES) == set(ORG_KINDS)


def list_org(kind):
    table, _ = ORG_TABLES[kind]
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM {table} ORDER BY active DESC, name_en").fetchall()]
    finally:
        conn.close()


def all_org():
    return {k: list_org(k) for k in ORG_KINDS}


def _int(v):
    try:
        return int(v) if str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def save_org(kind, form, user, row_id=None):
    """Insert (row_id None) or update one org row. Returns (ok, error_code)."""
    if kind not in ORG_TABLES:
        return False, "bad_kind"
    table, extras = ORG_TABLES[kind]
    name = (form.get("name_en") or "").strip()[:120]
    if not name:
        return False, "name_required"
    vals = {"code": (form.get("code") or "").strip()[:30] or None, "name_en": name,
            "name_ar": (form.get("name_ar") or "").strip()[:120] or None,
            "name_tr": (form.get("name_tr") or "").strip()[:120] or None,
            "active": 0 if form.get("active") in ("0", "off") else 1}
    for c in extras:
        vals[c] = _int(form.get(c))
    conn = get_db()
    try:
        sql, params = f"SELECT id FROM {table} WHERE LOWER(TRIM(name_en))=LOWER(?)", (name,)
        if kind == "sections":         # a section name is unique within its department
            if vals["department_id"] is None:
                sql += " AND department_id IS NULL"
            else:
                sql, params = sql + " AND department_id=?", params + (vals["department_id"],)
        dup = conn.execute(sql, params).fetchone()
        if dup and dup["id"] != row_id:
            return False, "duplicate"
        now = utcnow()
        if row_id:
            if not conn.execute(f"SELECT id FROM {table} WHERE id=?", (row_id,)).fetchone():
                return False, "not_found"
            sets = ", ".join(f"{c}=?" for c in vals)
            conn.execute(f"UPDATE {table} SET {sets}, updated_at=? WHERE id=?",
                         tuple(vals.values()) + (now, row_id))
        else:
            cols = ", ".join(vals)
            conn.execute(f"INSERT INTO {table} ({cols}, created_at, updated_at) VALUES "
                         f"({','.join('?' * len(vals))},?,?)", tuple(vals.values()) + (now, now))
        conn.commit()
    except Exception:
        conn.rollback()
        return False, "save_failed"
    finally:
        conn.close()
    try:
        log_audit(user.get("username"), "hrm_org_" + ("update" if row_id else "create"),
                  f"{kind}: {name}")
    except Exception:
        pass
    return True, None


# Who may confirm that an account belongs to an employee: the link opens that person's pay, papers
# and approvals, so it is the HR manager / HR admin, never the personnel clerk (HRC-03).
LINK_PERMS = ("hrm_core_manage",)


def link_user(emp_id, user_id, actor):
    """Set (user_id) or clear (None) the one employee link the workflow engine and
    hrm_self trust. users.employee_id stays what the user typed; it is never used."""
    from app.security import user_has_permission
    if not user_has_permission(actor, LINK_PERMS):
        return False, "forbidden"
    conn = get_db()
    try:
        e = conn.execute("SELECT id, user_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
        if not e:
            return False, "not_found"
        if actor.get("id") in (user_id, e["user_id"]):
            return False, "self_link"      # nobody confirms or removes their own identity link
        from app.hrm.core.services import access
        if access(actor, dict(e), conn) != "hr":
            return False, "forbidden"      # the link opens this file and payslip: only for files the actor may open
        if user_id and not conn.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone():
            return False, "not_found"
        if user_id and e["user_id"] and e["user_id"] != user_id:
            return False, "already_linked"           # unlink first: a link is never replaced silently
        if user_id and conn.execute("SELECT id FROM prob_employees WHERE user_id=? AND id<>?", (user_id, emp_id)).fetchone():
            return False, "already_linked"
        for old in {e["user_id"], user_id} - {None}:      # one employee per account, one account per employee
            conn.execute("UPDATE prob_employees SET user_id=NULL WHERE user_id=?", (old,))
            conn.execute("UPDATE users SET hrm_link_verified=0 WHERE id=?", (old,))
        from app.hrm import workflow as wf
        if e["user_id"] and not user_id:         # a wrong link: that account keeps none of the steps it brought
            wf.reassign_tasks(conn, e["user_id"], wf.UNLINKED, actor, by_link=True)
        if user_id:
            conn.execute("UPDATE prob_employees SET user_id=? WHERE id=?", (user_id, emp_id))
            conn.execute("UPDATE users SET hrm_link_verified=1 WHERE id=?", (user_id,))
            wf.return_tasks(conn, user_id, actor)
        who = conn.execute("SELECT username FROM users WHERE id=?", (user_id or e["user_id"],)).fetchone()
        if who:                                      # the account owner always knows
            now = utcnow()
            conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, "
                         "created_at) VALUES ('info','hrm',?,?,?,'/hr/me',?,?)",
                         ("HR file linked to your account" if user_id else "HR file unlinked from your account",
                          f"By {actor.get('username')}. Tell HR if this is not your file.", who["username"],
                          f"hrm:link:{emp_id}:{user_id or 0}:{now}", now))
        conn.commit()
    except Exception:
        conn.rollback()
        return False, "save_failed"
    finally:
        conn.close()
    try:
        log_audit(actor.get("username"), "hrm_user_link", f"employee {emp_id} -> user {user_id}")
    except Exception:
        pass
    return True, None
