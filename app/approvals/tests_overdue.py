# -*- coding: utf-8 -*-
"""Overdue report: who may open it, the item lines, money only with a money view.

    python -m app.approvals.tests_overdue
"""
import io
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


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc
        conn = get_db()
        ids = {}
        for u, role in (("ov_sa", "super_admin"), ("ov_buyer", "purchasing_manager"),
                        ("ov_alice", "normal_user")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?, 'x', ?, ?, 1, ?, 'en', '2026-01-01')",
                         (u, u.title(), role, u + "@example.test"))
            ids[u] = conn.execute("SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]
        conn.commit()
        conn.close()
        user = {"username": "ov_alice", "id": ids["ov_alice"], "role": "normal_user"}
        pid, no = svc.create_pr({"title": "OVD stuck", "department": "IT", "currency": "EGP"},
                                [{"item": "OVD-THREAD", "qty": 5, "unit_price": 98765,
                                  "description": "=40/2 cotton\x0b pasted"},
                                 {"item": "OVD-NEEDLE", "qty": 2, "unit_price": 10}],
                                user, submit=True, priced=True)
        conn = get_db()
        conn.execute("UPDATE pr_steps SET activated_at='2020-01-01 08:00:00' WHERE pr_id=? AND seq="
                     "(SELECT current_seq FROM pr_requests WHERE id=?)", (pid, pid))
        conn.commit()
        conn.close()
        from datetime import datetime, timedelta, timezone
        utc = lambda days: (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        nopo = {}
        for tag, status, days in (("old", "approved", 10), ("new", "approved", 0), ("po", "po_issued", 10)):
            q, qno = svc.create_pr({"title": "OVD nopo " + tag, "department": "IT", "currency": "EGP"},
                                   [{"item": "OVD-NOPO-" + tag.upper(), "qty": 1, "unit_price": 4321}],
                                   user, submit=True, priced=True)
            conn = get_db()
            conn.execute("UPDATE pr_requests SET status=?, current_seq=0, approved_at=? WHERE id=?",
                         (status, utc(days), q))
            conn.commit()
            conn.close()
            nopo[tag] = qno

        def client(who):
            from flask import g
            g.pop("user", None)   # the outer app context shares g across test requests
            cl = app.test_client()
            with cl.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
            return cl

        sa = client("ov_sa")
        r = sa.get("/procurement/analytics/overdue")
        html = r.get_data(as_text=True)
        ok("super admin opens the report", r.status_code == 200, r.status_code)
        ok("the stuck request is listed", no in html)
        ok("its item lines are shown", "OVD-THREAD" in html and "OVD-NEEDLE" in html)
        ok("money shown to a full money view", "98,765.00" in html)
        ok("approved 10 days ago without a PO is listed, with its line",
           nopo["old"] in html and "OVD-NOPO-OLD" in html)
        ok("approved today is not late yet; a PO-issued one is not listed",
           nopo["new"] not in html and nopo["po"] not in html)
        x = sa.get("/procurement/analytics/overdue.xlsx")
        ok("Excel downloads", x.status_code == 200, x.status_code)
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(x.data))
        ok("Excel has the six sheets", wb.sheetnames == ["Overdue approvals", "Approval items",
                                                         "Approved, no PO", "No-PO items",
                                                         "Late deliveries", "Delivery items"], wb.sheetnames)
        ok("Excel lists the no-PO request and its line",
           any(row[0] == nopo["old"] for row in wb["Approved, no PO"].iter_rows(values_only=True))
           and any(row[0] == nopo["old"] and row[4] == "OVD-NOPO-OLD"
                   for row in wb["No-PO items"].iter_rows(values_only=True)))
        items = [row for row in wb["Approval items"].iter_rows(values_only=True) if row[0] == no]
        ok("Excel lists every line", len(items) == 2, items)
        cell = [c for c in wb["Approval items"][2] if c.value and str(c.value).startswith("=40")]
        ok("typed '=' stays text, control chars stripped",
           cell and cell[0].data_type == "s" and "\x0b" not in cell[0].value, [(c.value, c.data_type) for c in cell])
        ok("department filter narrows", no not in sa.get(
            "/procurement/analytics/overdue?dept=Nowhere").get_data(as_text=True))
        c1 = client("ov_alice").get("/procurement/analytics/overdue").status_code
        ok("requester refused", c1 in (302, 403), c1)
        c2 = client("ov_buyer").get("/procurement/analytics/overdue.xlsx").status_code
        ok("signer without proc_admin refused", c2 in (302, 403), c2)
    print("\n%s  (%d/%d)" % ("ALL PASS" if all(PASS) else "FAILURES", sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
