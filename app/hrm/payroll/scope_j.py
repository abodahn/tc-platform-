"""HR lane J — pay-group scoping for payroll staff.

A user with rows in hrm_pay_group_scopes sees only employees whose prob_employees.pay_group is
one of those groups (case-insensitive) on the payroll pages; whole-run outputs (bank, GL,
register, statutory) cover every group, so a scoped user cannot open them. A user with no rows is
not scoped (the behaviour before this existed). Employee self-service (/hr/me/...) never is.
An account limited to a department (users.scope_department) is scoped the same way, by that department.
When the scope cannot be read, the user sees nobody (an empty set), never everybody.
"""
from app.db import utcnow


def groups(conn, user):
    """set of lower-case pay groups, or None when the user is not scoped."""
    if not (user or {}).get("id"):
        return None
    try:
        rows = conn.execute("SELECT pay_group FROM hrm_pay_group_scopes WHERE user_id=?", (user["id"],)).fetchall()
    except Exception:
        conn.rollback()
        return set()
    return {(r["pay_group"] or "").strip().lower() for r in rows} - {""} if rows else None


def dept_limit(user):
    """The department this account is limited to, or None (a super admin never is)."""
    from app.hrm.core.services import dept_scope_sql
    args = dept_scope_sql(user or {}, "p")[1]
    return args[0] if args else None


def sql(conn, user):
    """(' AND ...', args) to append to a query that joins prob_employees as `p`; ('', []) = not scoped."""
    from app.hrm.core.services import dept_scope_sql
    out, args = "", []
    if dept_limit(user):
        s, args = dept_scope_sql(user, "p")
        out, args = f" AND {s}", list(args)
    g = groups(conn, user)
    if g is None:
        return out, args
    if not g:
        return " AND 1=0", []
    return out + f" AND LOWER(TRIM(COALESCE(p.pay_group,''))) IN ({','.join('?' * len(g))})", args + sorted(g)


def limited(conn, user):
    """True when the user sees only part of the company on the payroll pages."""
    return bool(sql(conn, user)[0])


def allowed(conn, user, emp_id):
    s, args = sql(conn, user)
    return not s or bool(conn.execute(f"SELECT 1 FROM prob_employees p WHERE p.id=?{s}", [emp_id] + args).fetchone())


def allowed_all(conn, user, ids_sql, ids_args):
    """True when every employee `ids_sql` selects (one column, employee_id) is inside the user's limits."""
    s, args = sql(conn, user)
    return not s or not conn.execute(
        f"SELECT 1 FROM prob_employees x WHERE x.id IN ({ids_sql}) AND x.id NOT IN "
        f"(SELECT p.id FROM prob_employees p WHERE 1=1{s}) LIMIT 1", list(ids_args) + args).fetchone()


def filter_rows(conn, user, rows, key="employee_id"):
    s, args = sql(conn, user)
    if not s:
        return rows
    ok = {r["id"] for r in conn.execute(f"SELECT p.id FROM prob_employees p WHERE 1=1{s}", args).fetchall()}
    return [r for r in rows if r[key] in ok]


def all_groups(conn):
    return [r["g"] for r in conn.execute(
        "SELECT DISTINCT TRIM(pay_group) AS g FROM prob_employees WHERE COALESCE(TRIM(pay_group),'')<>'' "
        "AND COALESCE(is_deleted,0)=0 ORDER BY 1").fetchall()]


def listing(conn):
    return [dict(r) for r in conn.execute(
        "SELECT s.*, u.username, u.full_name, u.role FROM hrm_pay_group_scopes s JOIN users u ON u.id=s.user_id "
        "ORDER BY u.username, s.pay_group").fetchall()]


def add(conn, admin, user_id, pay_group):
    """-> error code or None. Nobody edits their own scope."""
    g = (pay_group or "").strip()[:60]
    if not user_id or not g:
        return "scope_fields"
    if user_id == admin["id"]:
        return "scope_self"
    if not conn.execute("SELECT 1 FROM users WHERE id=? AND is_active=1", (user_id,)).fetchone():
        return "not_found"
    if conn.execute("SELECT 1 FROM hrm_pay_group_scopes WHERE user_id=? AND LOWER(pay_group)=?",
                    (user_id, g.lower())).fetchone():
        return None
    conn.execute("INSERT INTO hrm_pay_group_scopes (user_id, pay_group, created_by, created_at) VALUES (?,?,?,?)",
                 (user_id, g, admin.get("username"), utcnow()))
    return None


def remove(conn, admin, scope_id):
    r = conn.execute("SELECT user_id FROM hrm_pay_group_scopes WHERE id=?", (scope_id,)).fetchone()
    if not r:
        return "not_found"
    if r["user_id"] == admin["id"]:
        return "scope_self"
    conn.execute("DELETE FROM hrm_pay_group_scopes WHERE id=?", (scope_id,))
    return None
