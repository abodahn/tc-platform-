"""Production-deploy guards for the HR module on an EXISTING database.

    python -m app.hrm.tests_preflight

Throw-away SQLite DB, synthetic data only. Covers: the People demo leave does not become real
ledger 'taken' days; a deleted fixed holiday stays deleted after a reboot; /people keeps its
legacy default until HR confirms a rule; nav_facts / pending_for are memoised per GET request.
"""
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []
ROOT = Path(__file__).resolve().parents[2]


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def main():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="hrpf_"), "t.db")
    config.Config.DATABASE_URL = ""
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    app = create_app()
    from app.db import get_db
    from app.hrm.time import schema as ts, ledger as lg
    from app.hrm import workflow as wf
    y = date.today().year

    with app.app_context():
        c = get_db()
        emp = c.execute("SELECT id FROM prob_employees ORDER BY id LIMIT 1").fetchone()["id"]

        # 1) migration: a seed (demo) approved leave is not carried into the ledger as 'taken'
        c.execute("DELETE FROM hrm_leave_ledger WHERE employee_id=?", (emp,))
        c.execute("DELETE FROM ppl_leave_balance WHERE employee_id=?", (emp,))
        c.execute("INSERT INTO ppl_leave_balance (employee_id, leave_type, year, entitled, taken, updated_at) "
                  "VALUES (?,?,?,?,?,?)", (emp, "annual", y, 21.0, 3.0, "x"))
        c.execute("INSERT INTO ppl_leave (employee_id, leave_type, from_date, to_date, days, reason, status, "
                  "balance_applied, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (emp, "annual", f"{y}-02-01", f"{y}-02-01", 1.0, "demo", "approved", 1, "seed", "x"))
        c.commit()
        ts.migrate_ppl_balances(c, "x")
        s = lg.year_summary(c, emp, "annual", y)
        check("migration keeps the entitlement", float(s["entitled"]) == 21.0, s)
        check("migration drops the demo seed's taken day (3 -> 2)", float(s["taken"]) == 2.0, s)

        # 2) a fixed holiday HR deleted does not come back on the next boot
        cal = c.execute("SELECT id FROM hrm_calendars WHERE code='DEFAULT'").fetchone()["id"]
        h = c.execute("SELECT id, holiday_date FROM hrm_holidays WHERE calendar_id=? AND holiday_date LIKE ? "
                      "ORDER BY id LIMIT 1", (cal, f"{y}-%")).fetchone()
        check("fixed holidays are seeded", h is not None)
        if h:
            c.execute("DELETE FROM hrm_holidays WHERE id=?", (h["id"],))
            c.commit()
            ts.create_and_seed(c)
            back = c.execute("SELECT 1 FROM hrm_holidays WHERE calendar_id=? AND holiday_date=?",
                             (cal, h["holiday_date"])).fetchone()
            check("a deleted fixed holiday stays deleted after a reboot", back is None)

        # 3) /people legacy default while no rule is confirmed; none once HR confirms one
        from app.people import services as ps
        other = c.execute("SELECT id FROM prob_employees WHERE id<>? ORDER BY id LIMIT 1", (emp,)).fetchone()["id"]
        c.execute("DELETE FROM hrm_leave_ledger WHERE employee_id=?", (other,))
        c.commit()
        b = ps._balance_row(c, other, "other", y + 3)
        check("/people keeps the legacy default (other = 3) before HR confirms rules", b["entitled"] == 3.0, b)
        b2 = ps._balance_row(c, other, "other", y + 3)
        check("the legacy default is posted once", b2["entitled"] == 3.0, b2)
        c.execute("INSERT INTO hrm_leave_rules (leave_type, days, effective_from, status, created_at) "
                  "VALUES ('sick','5','2026-01-01','confirmed','x')")
        c.commit()
        b3 = ps._balance_row(c, other, "sick", y + 3)
        check("no legacy default once HR confirmed a rule for the type", b3["entitled"] == 0.0, b3)
        c.close()

    # 4) per-request memo: GET only, and an unlinked user costs no query
    with app.test_request_context("/my-work", method="GET"):
        c = get_db()
        f = wf.nav_facts(c, {"id": 1})
        check("nav_facts: an unverified link is answered without a query",
              f == {"emp": None, "reports": False, "live_reports": False, "head": False}, f)
        a = wf.pending_for({"id": 1, "role": "admin"})
        a.append("mutated")
        b = wf.pending_for({"id": 1, "role": "admin"})
        check("pending_for memo returns a fresh list per caller", "mutated" not in b, b)
        c.close()
    with app.test_request_context("/x", method="POST"):
        check("no memo on a write request", wf._req_memo("_hrm_pending") is None)

    print(f"\n{'ALL OK' if not FAIL else str(len(FAIL)) + ' FAILED'}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
