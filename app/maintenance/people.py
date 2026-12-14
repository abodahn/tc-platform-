"""Who is who in maintenance, by PERMISSION (role perms + users.extra_perms), never by role name.

Shared by assignment pickers, notifications and lists. A super admin ('*') is not
counted as a technician/manager here: otherwise every pick-list and every bell would
include the IT admins. `fallback_admins=True` returns them only when nobody else holds
the permission, so a notice is never lost.
"""
from app import security


def _rows(conn):
    return conn.execute(
        "SELECT username, full_name, role, extra_perms FROM users WHERE is_active=1 "
        "ORDER BY COALESCE(NULLIF(full_name,''), username)").fetchall()


def label(u):
    """The text stored in mnt_tickets.technician etc. (services._usernames_for resolves
    it back to a username by username or by a unique full name)."""
    return (u["full_name"] or "").strip() or u["username"]


def holders(conn, perm, fallback_admins=False):
    """Active users holding `perm` explicitly -> [{'username','name','role'}]."""
    out, admins = [], []
    for r in _rows(conn):
        u = dict(r)
        perms = security.user_permissions(u)
        item = {"username": u["username"], "name": label(u), "role": u.get("role") or ""}
        if perm in perms:
            out.append(item)
        elif "*" in perms:
            admins.append(item)
    return out or (admins if fallback_admins else [])


def technicians(conn):
    return holders(conn, "maint_technician")


def managers(conn, fallback_admins=True):
    return holders(conn, "maint_manage", fallback_admins=fallback_admins)


def is_technician_name(conn, name):
    name = (name or "").strip()
    return bool(name) and any(name in (t["name"], t["username"]) for t in technicians(conn))


def usernames(people):
    return [p["username"] for p in people]


if __name__ == "__main__":   # self-check: python -m app.maintenance.people
    class _C:
        def __init__(self, rows): self.rows = rows
        def execute(self, *a): return self
        def fetchall(self): return self.rows
    orig = security.user_permissions
    table = {"tech": {"maint_technician"}, "boss": {"maint_manage"}, "it": {"*"}, "op": {"maint_view"}}
    security.user_permissions = lambda u: table[u["role"]]
    rows = [{"username": n, "full_name": f, "role": n, "extra_perms": None}
            for n, f in (("tech", "Ali Tech"), ("boss", ""), ("it", "IT"), ("op", "Op"))]
    c = _C(rows)
    assert [t["name"] for t in technicians(c)] == ["Ali Tech"]
    assert [m["name"] for m in managers(c)] == ["boss"]
    assert is_technician_name(c, "Ali Tech") and is_technician_name(c, "tech") and not is_technician_name(c, "Op")
    c2 = _C([r for r in rows if r["role"] in ("it", "op")])
    assert [m["username"] for m in managers(c2)] == ["it"] and managers(c2, fallback_admins=False) == []
    security.user_permissions = orig
    print("PASS people")
