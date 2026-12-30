"""Payroll bell rows (module 'hrm'): one per user and event, de-duplicated by ext_key.
Called inside the caller's transaction, never commits."""
from app.db import utcnow


def holders(conn, perm):
    """Active usernames whose effective permissions include `perm`."""
    from app.security import user_has_permission
    return [r["username"] for r in conn.execute(
        "SELECT username, role, extra_perms FROM users WHERE is_active=1").fetchall()
        if user_has_permission({"role": r["role"], "extra_perms": r["extra_perms"]}, perm)]


def to_users(conn, usernames, key, title, message, link):
    now = utcnow()
    for u in sorted(set(filter(None, usernames))):
        ext = f"{key}:{u}"
        if conn.execute("SELECT id FROM notifications WHERE ext_key=?", (ext,)).fetchone():
            continue
        conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, ext_key, "
                     "created_at) VALUES ('info','hrm',?,?,?,?,?,?)", (title, message, u, link, ext, now))


def to_perm(conn, perm, key, title, message, link, exclude=(), also=None):
    """Every holder of `perm` (and of `also`) except `exclude` (the maker never checks their own item)."""
    both = holders(conn, also) if also else None
    to_users(conn, [u for u in holders(conn, perm) if u not in exclude and (both is None or u in both)], key, title, message, link)


def user_of_employee(conn, emp_id):
    r = conn.execute("SELECT u.username FROM prob_employees p JOIN users u ON u.id=p.user_id "
                     "WHERE p.id=? AND u.is_active=1 AND u.hrm_link_verified=1", (emp_id,)).fetchone()
    return r["username"] if r else None


def username_of(conn, uid):
    r = conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone() if uid else None
    return r["username"] if r else None
