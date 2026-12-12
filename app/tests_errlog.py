# -*- coding: utf-8 -*-
"""A 500 shows a code; the code is kept and leads to the cause and the fix.

    python -m app.tests_errlog
"""
import sys

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def boom_a():
    raise ValueError("boom a")


def boom_sql():
    from app.db import get_db
    get_db().execute("SELECT no_such_col FROM users")


def boom_b():
    raise KeyError("boom b")


def run():
    app = _app()
    app.add_url_rule("/__boom_a", "boom_a", boom_a)
    app.add_url_rule("/__boom_b", "boom_b", boom_b)
    with app.app_context():
        from werkzeug.security import generate_password_hash
        from app.db import get_db
        from app.services import errlog
        conn = get_db()
        pw = generate_password_hash("err-test-pass")
        for u, role in (("err_sa", "super_admin"), ("err_admin", "admin")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                         (u, pw, u, role, u + "@example.test"))
        conn.commit()
        ids = {r["username"]: r["id"] for r in conn.execute(
            "SELECT id, username FROM users WHERE username LIKE 'err_%'")}
        conn.close()

        def client(who):
            cl = app.test_client()
            with cl.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
            return cl

        cl = client("err_admin")
        r1 = cl.get("/__boom_a")
        r2 = cl.get("/__boom_a")
        r3 = cl.get("/__boom_b")
        b1 = r1.get_data(as_text=True)
        code_a = errlog.code_of(_exc(boom_a))
        code_b = errlog.code_of(_exc(boom_b))
        ok("the 500 page shows the error code", r1.status_code == 500 and code_a in b1, b1[-600:])
        ok("same fault -> same code, other fault -> other code",
           code_a in r2.get_data(as_text=True) and code_b in r3.get_data(as_text=True)
           and code_a != code_b, (code_a, code_b))
        conn = get_db()
        rows = [dict(r) for r in conn.execute("SELECT * FROM app_errors ORDER BY id").fetchall()]
        conn.close()
        ok("each error is kept with user, page, where and traceback",
           len(rows) == 3 and rows[0]["username"] == "err_admin" and rows[0]["path"] == "/__boom_a"
           and "tests_errlog.py" in rows[0]["where_at"] and "boom a" in rows[0]["traceback"], rows[:1])

        w = errlog.where_of(_exc(boom_sql))
        ok("a SQL error points at the caller, not the db.py wrapper",
           "tests_errlog.py" in w and "boom_sql" in w, w)
        ok("an admin who is not the super admin cannot open the list",
           cl.get("/admin/errors").status_code in (403, 404) and cl.get("/admin/errors.xlsx").status_code in (403, 404),
           (cl.get("/admin/errors").status_code, cl.get("/admin/errors.xlsx").status_code))
        sa = client("err_sa")
        page = sa.get("/admin/errors").get_data(as_text=True)
        ok("the super admin sees both codes, a counted twice",
           code_a in page and code_b in page and "×2" in page)
        r = sa.post("/admin/errors/" + code_a, data={"_csrf": "tok", "status": "fixed",
                                                    "cause": "bad input", "fix": "validated"})
        ok("saving a fix", r.status_code == 302)
        s = {x["code"]: x for x in errlog.summary()}
        ok("...is stored against the code", s[code_a]["status"] == "fixed"
           and s[code_a]["fix"] == "validated" and s[code_b]["status"] == "open", s.get(code_a))
        ok("finding by code", code_b not in sa.get("/admin/errors?code=" + code_a.lower())
           .get_data(as_text=True).split('class="err-list')[1])
        x = sa.get("/admin/errors.xlsx")
        import io
        import openpyxl
        ws = openpyxl.load_workbook(io.BytesIO(x.data)).active
        vals = [[c.value for c in row] for row in ws.iter_rows()]
        ok("the problems sheet lists code, status, cause and fix",
           vals[0][:5] == ["Code", "Status", "What happened", "Cause", "How it is solved"]
           and any(v[0] == code_a and v[1] == "fixed" and v[4] == "validated" for v in vals), vals[:3])

    n = len(PASS)
    print("\nPASS %d   FAIL %d" % (sum(PASS), n - sum(PASS)))
    print("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES")
    return all(PASS)


def _exc(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
