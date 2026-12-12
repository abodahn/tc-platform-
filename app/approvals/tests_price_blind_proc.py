# -*- coding: utf-8 -*-
"""Warehouse sees no price (owner, 2026-12-12) - procurement lane: the request
page, edit form, budgets, budget report, market research, the send-back notice
and the maintenance justification page show a storekeeper no money, while a
super admin still sees it.

    python -m app.approvals.tests_price_blind_proc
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


def run():
    app = _app()
    import config
    config.Config.OPENROUTER_API_KEY = ""   # never reach the real assistant from a test
    with app.app_context():
        from flask import g
        from werkzeug.security import generate_password_hash
        from app.db import get_db
        from app.approvals import services as svc
        conn = get_db()
        pw = generate_password_hash("pb-test-pass")
        for u, role in (("pb_store", "storekeeper"), ("pb_sa", "super_admin"),
                        ("pb_buyer", "purchasing_manager")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                         (u, pw, u, role, u + "@example.test"))
        conn.execute("INSERT INTO proc_budgets (department, period, amount, currency) "
                     "VALUES ('Maintenance', '2026', 7654321, 'EGP')")
        conn.commit()
        users = {r["username"]: dict(r) for r in conn.execute(
            "SELECT * FROM users WHERE username LIKE 'pb_%'").fetchall()}
        conn.close()

        def client(who):
            cl = app.test_client()
            with cl.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = users[who]["id"], 0, "tok"
            return cl

        store, sa = client("pb_store"), client("pb_sa")

        # A priced USD request raised by the storekeeper, above the business-case tier.
        pr_id, _no = svc.create_pr(
            {"title": "Price blind request", "department": "Maintenance", "currency": "USD"},
            [{"item": "Blind part", "qty": 3, "unit_price": 0}],
            users["pb_store"], submit=True, priced=False)
        conn = get_db()
        conn.execute("UPDATE pr_requests SET fx_rate=48.5 WHERE id=?", (pr_id,))
        conn.commit()
        conn.close()
        b = svc.get_pr(pr_id)
        priced, msg = svc.price_pr(pr_id, {b["items"][0]["id"]: 98765.43}, {"tax_rate": 0},
                                   users["pb_buyer"])
        ok("purchasing prices the request", priced, msg)

        def page(cl, url):
            g.pop("user", None)   # requests share this app context's g: drop the cached user
            r = cl.get(url)
            return r.status_code, r.get_data(as_text=True)

        st, body = page(store, "/procurement/pr/%d" % pr_id)
        st2, body2 = page(sa, "/procurement/pr/%d" % pr_id)
        ok("request page renders for both", st == 200 and st2 == 200, (st, st2))
        ok("storekeeper: no FX rate badge", "= 48.5 EGP" not in body)
        ok("super admin: FX rate badge", "= 48.5 EGP" in body2)
        ok("storekeeper: no business-case badge", "proc.bcase_req" not in body)
        ok("super admin: business-case badge", "proc.bcase_req" in body2)
        ok("storekeeper: no 'Pricing pending' on a priced request", "proc.pricing_pending" not in body)
        ok("storekeeper: no unit price", "98,765.43" not in body)
        ok("super admin: unit price", "98,765.43" in body2)

        conn = get_db()
        conn.execute("UPDATE pr_requests SET status='po_issued', advance_pct=37.5 WHERE id=?",
                     (pr_id,))
        conn.commit()
        conn.close()
        st, body = page(store, "/procurement/pr/%d" % pr_id)
        st2, body2 = page(sa, "/procurement/pr/%d" % pr_id)
        ok("storekeeper: no advance %", st == 200 and "37.5%" not in body, st)
        ok("super admin: advance %", st2 == 200 and "37.5%" in body2, st2)

        # The edit form's JS payload carries no price for the storekeeper requester.
        conn = get_db()
        conn.execute("UPDATE pr_requests SET status='rejected' WHERE id=?", (pr_id,))
        conn.commit()
        conn.close()
        st, body = page(store, "/procurement/pr/%d/edit" % pr_id)
        st2, body2 = page(sa, "/procurement/pr/%d/edit" % pr_id)
        ok("edit form renders for both", st == 200 and st2 == 200, (st, st2))
        ok("storekeeper edit: no unit price in EDIT_ITEMS", "98765.43" not in body)
        ok("super admin edit: unit price kept", "98765.43" in body2)

        # Budgets page and the proc_budgets report.
        st, body = page(store, "/procurement/budgets")
        st2, body2 = page(sa, "/procurement/budgets")
        ok("storekeeper: budget amount hidden", st == 200 and "7,654,321" not in body, st)
        ok("super admin: budget amount shown", st2 == 200 and "7,654,321" in body2, st2)
        st, body = page(store, "/reports/proc_budgets")
        st2, body2 = page(sa, "/reports/proc_budgets")
        ok("storekeeper: budget report refused", st in (302, 403) or "7654321" not in body, st)
        ok("super admin: budget report opens", st2 == 200 and ("7654321" in body2
                                                            or "7,654,321" in body2), st2)

        # Market research is Purchasing / price-search only.
        g.pop("user", None)
        r = store.post("/garamento/market-research", json={"item": "x"},
                       headers={"X-CSRF-Token": "tok"})
        ok("storekeeper: market research refused", r.status_code == 403, r.status_code)

        # Send-back notice: the totals go to money readers only.
        conn = get_db()
        pr = dict(conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone())
        svc._sb_tell_kept(conn, pr, {"from_stage": "purchasing"},
                          [{"approver_user": "pb_store"}, {"approver_user": "pb_sa"}], 100.0, 250.0)
        conn.commit()
        notes = {r["target_user"]: r["message"] for r in conn.execute(
            "SELECT target_user, message FROM notifications WHERE title LIKE 'Changed while sent back%'"
        ).fetchall()}
        conn.close()
        ok("storekeeper notice without totals", "pb_store" in notes and "total" not in notes["pb_store"],
           notes)
        ok("super admin notice with totals", "250.00" in notes.get("pb_sa", ""), notes)

        # Documents: the warehouse opens its own delivery-note photo, never a quotation.
        svc.add_attachment(pr_id, "GRN-T1 delivery note.jpg", "image/jpeg", "/9j/4AAQ", 6,
                           users["pb_store"])
        svc.add_attachment(pr_id, "quote.pdf", "application/pdf", "JVBERi0xLjQK", 9,
                           users["pb_buyer"])
        att = {a["filename"]: a["id"] for a in svc.get_pr(pr_id)["attachments"]}
        g.pop("user", None)
        r_dn = store.get("/procurement/attachment/%d" % att["GRN-T1 delivery note.jpg"])
        g.pop("user", None)
        r_q = store.get("/procurement/attachment/%d" % att["quote.pdf"])
        g.pop("user", None)
        r_sa = sa.get("/procurement/attachment/%d" % att["quote.pdf"])
        ok("storekeeper opens the delivery-note photo", r_dn.status_code == 200, r_dn.status_code)
        ok("storekeeper refused the quotation", r_q.status_code == 403, r_q.status_code)
        ok("super admin opens the quotation", r_sa.status_code == 200, r_sa.status_code)

        # Maintenance justification page: the PR total only for money readers.
        conn = get_db()
        from app.maintenance import eng_justification as ejr
        jid, _ = ejr.create(conn, {"description": "pb"}, users["pb_sa"])
        conn.execute("UPDATE pr_requests SET ejr_id=?, total=55555.5 WHERE id=?", (jid, pr_id))
        conn.commit()
        conn.close()
        st, body = page(store, "/maintenance/justifications/%d" % jid)
        st2, body2 = page(sa, "/maintenance/justifications/%d" % jid)
        ok("storekeeper: justification page without PR total",
           st in (302, 403) or (st == 200 and "55555.50" not in body), st)
        ok("super admin: justification page shows PR total", st2 == 200 and "55555.50" in body2, st2)

    good = all(PASS)
    print("\nRESULT: " + ("ALL GREEN" if good else "%d FAILED" % PASS.count(False)))
    return good


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
