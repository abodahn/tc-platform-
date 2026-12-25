"""HR lane J — pay-group scoping for payroll staff.

A user with rows in hrm_pay_group_scopes sees only employees whose prob_employees.pay_group is
one of those groups (case-insensitive) on the payroll pages; whole-run outputs (bank, GL,
register, statutory) cover every group, so a scoped user cannot open them. A user with no rows is
not scoped (the behaviour before this existed). Employee self-service (/hr/me/...) never is.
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


def sql(conn, user, col="p.pay_group"):
    """(' AND ...', args) to append to a query that joins prob_employees as `p`."""
    g = groups(conn, user)
    if g is None:
        return "", []
    if not g:
        return " AND 1=0", []
    return f" AND LOWER(COALESCE({col},'')) IN ({','.join('?' * len(g))})", sorted(g)


def allowed(conn, user, emp_id):
    g = groups(conn, user)
    if g is None:
        return True
    r = conn.execute("SELECT pay_group FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return bool(r) and (r["pay_group"] or "").strip().lower() in g


def allowed_all(conn, user, ids_sql, args):
    """True when every employee `ids_sql` selects (one column, employee_id) is inside the user's groups."""
    g = groups(conn, user)
    if g is None:
        return True
    return all((r["pay_group"] or "").strip().lower() in g for r in conn.execute(
        f"SELECT DISTINCT pay_group FROM prob_employees WHERE id IN ({ids_sql})", args).fetchall())


def filter_rows(conn, user, rows, key="employee_id"):
    g = groups(conn, user)
    if g is None:
        return rows
    ids = {r[key] for r in rows} - {None}
    ok = {r["id"] for r in conn.execute(
        f"SELECT id, pay_group FROM prob_employees WHERE id IN ({','.join('?' * len(ids))})", sorted(ids)).fetchall()
          if (r["pay_group"] or "").strip().lower() in g} if ids else set()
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
