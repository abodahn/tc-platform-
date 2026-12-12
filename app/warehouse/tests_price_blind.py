# -*- coding: utf-8 -*-
"""Owner, 2026-12-12: the warehouse (storekeeper / warehouse_manager) sees no price.

    python -m app.warehouse.tests_price_blind
"""
import sys

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []
COST = "4321.25"                       # unit cost: never on a warehouse screen
MARKS = ("4321.25", "4,321.25", "4,321.250", "30248.75", "30,248.75", "30,249")   # cost, 7 x cost


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def blind(text):
    return not any(m in text for m in MARKS)


def run():
    app = _app()
    from app.db import get_db
    from app.warehouse import services as svc
    with app.app_context():
        from werkzeug.security import generate_password_hash
        conn = get_db()
        pw = generate_password_hash("pb-test-pass")
        for u, role in (("pb_sa", "super_admin"), ("pb_sk", "storekeeper"), ("pb_wm", "warehouse_manager")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                         (u, pw, u, role, u + "@example.test"))
        conn.commit()
        ids = {r["username"]: r["id"] for r in conn.execute(
            "SELECT id, username FROM users WHERE username LIKE 'pb_%'")}
        conn.close()
        okm, _ = svc.create_material({"code": "PB-TRIM", "name": "Price blind trim", "kind": "trim",
                                      "uom": "pcs"}, {"username": "pb_sa"})
        mid = next(m["id"] for m in svc.list_materials() if m["code"] == "PB-TRIM")
        okr, _ = svc.receive_qty(mid, 7, COST, {"username": "pb_sa"})
        ok("seeded a costed material", okm and okr)
    # requests run OUTSIDE the app context: inside one, flask.g (and its cached user)
    # would be shared by every request of every client
    def client(who):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
        return cl

    sa, sk, wm = client("pb_sa"), client("pb_sk"), client("pb_wm")

    def page(cl, url):
        r = cl.get(url)
        return r.status_code, r.get_data(as_text=True)

    pages = [("/warehouse/", 'data-i18n="wh.kpi.value"'),
             ("/warehouse/materials", 'data-i18n="wh.field.avgcost"'),
             ("/warehouse/receive", 'name="unit_cost"'),
             ("/warehouse/export/materials.csv", "Avg Cost"),
             ("/warehouse/export/movements.csv", "Unit Cost"),
             ("/warehouse/api/materials.json", "Stock Value"),
             ("/warehouse/api/rolls.json", "Remaining Value"),
             ("/warehouse/export/issues-by-order.csv", "Value Issued"),
             ("/reporting/warehouse_stock", "Avg cost"),
             ("/reporting/warehouse_stock.csv", "Stock value"),
             ("/reporting/warehouse_slow", "Issued value"),
             ("/reporting/warehouse_slow.csv", "Issued value")]
    for url, money in pages:
        s1, full = page(sa, url)
        s2, bl = page(sk, url)
        ok(f"super admin sees the money on {url}", s1 == 200 and money in full, (s1, full[:200]))
        ok(f"storekeeper sees no money on {url}", s2 == 200 and money not in bl and blind(bl),
           (s2, [m for m in MARKS if m in bl], bl[:300]))
    ok("the storekeeper still gets quantities and names",
       "PB-TRIM" in page(sk, "/warehouse/export/materials.csv")[1]
       and "On hand" in page(sk, "/reporting/warehouse_stock.csv")[1])
    ok("the super admin still sees the cost figure", COST in page(sa, "/warehouse/export/materials.csv")[1])

    s1, full = page(sa, "/warehouse/counts")
    s2, bl = page(wm, "/warehouse/counts")
    ok("warehouse manager: no Value (EGP) column, no issue-limit figure",
       s2 == 200 and 'wh.issues.value' not in bl and 'wh.issues.limit' not in bl
       and 'wh.counts.threshold' in bl, s2)
    ok("super admin keeps both", 'wh.issues.value' in full and 'wh.issues.limit' in full)

    with app.app_context():
        ok("PO line cost: unknown line -> 0, never raises", svc.po_line_unit_cost(999999, 999999) == 0.0)
        conn = get_db()
        conn.execute("INSERT INTO pr_requests (pr_no, title, status, currency, fx_rate, created_at) "
                     "VALUES ('PB-1','t','po_issued','USD',50,'2026-12-01 08:00:00')")
        pr = conn.execute("SELECT id FROM pr_requests WHERE pr_no='PB-1'").fetchone()["id"]
        conn.execute("INSERT INTO pr_items (pr_id, item, qty, unit_price, net_price) "
                     "VALUES (?, 'PB-TRIM', 5, 3, 2)", (pr,))
        item = conn.execute("SELECT id FROM pr_items WHERE pr_id=?", (pr,)).fetchone()["id"]
        conn.commit()
        conn.close()
        ok("PO line cost = net price x FX (what the procurement posting books)",
           svc.po_line_unit_cost(pr, item) == 100.0, svc.po_line_unit_cost(pr, item))

    n = len(PASS)
    print("\nPASS %d   FAIL %d" % (sum(PASS), n - sum(PASS)))
    print("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES")
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
