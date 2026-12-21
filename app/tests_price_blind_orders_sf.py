# -*- coding: utf-8 -*-
"""Owner, 2026-12-12: the warehouse sees no price — /factory money pages and the
order page.

Storekeeper and warehouse manager get 403 on /factory costing, intelligence,
approvals and the costing export, and an order page without the unit price,
margin or issued value. The super admin still sees all of it.

    python -m app.tests_price_blind_orders_sf
"""
import sys

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []

# Odd, unique figures so a hit can only be the seeded money.
PRICE, ISSUED = "3141.59", "8,155"          # issued = 3 x 2718.28, shown as {:,.0f}


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    app = _app()
    with app.app_context():
        from werkzeug.security import generate_password_hash
        from app.db import get_db
        conn = get_db()
        pw = generate_password_hash("pb-test-pass")
        for u, role in (("pbo_sk", "storekeeper"), ("pbo_wm", "warehouse_manager"),
                        ("pbo_sa", "super_admin")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                         (u, pw, u, role, u + "@example.test"))
        conn.execute("INSERT INTO ord_orders (order_no, buyer, style_name, qty, unit_price, currency, "
                     "status) VALUES ('PBO-1','PBO buyer','PBO style',100,?,'USD','confirmed')",
                     (float(PRICE),))
        conn.execute("INSERT INTO wh_materials (code, name, uom) VALUES ('PBO-MAT','PBO fabric','m')")
        conn.commit()
        oid = conn.execute("SELECT id FROM ord_orders WHERE order_no='PBO-1'").fetchone()["id"]
        mat = conn.execute("SELECT id FROM wh_materials WHERE code='PBO-MAT'").fetchone()["id"]
        conn.execute("INSERT INTO wh_movements (movement_no, type, material_id, order_id, qty, "
                     "unit_cost) VALUES ('PBO-MV1','issue',?,?,-3,2718.28)", (mat, oid))
        conn.commit()
        ids = {r["username"]: r["id"] for r in conn.execute(
            "SELECT id, username FROM users WHERE username LIKE 'pbo_%'")}
        conn.close()

    def client(who):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
        return cl

    money_urls = ["/factory/costing", "/factory/intelligence", "/factory/approvals",
                  "/factory/reports/costing.csv", "/factory/reports/costing.xlsx",
                  "/factory/reports/costing.excel"]
    order_url = "/orders/%d" % oid

    for who in ("pbo_sk", "pbo_wm"):
        cl = client(who)
        for url in money_urls:
            c = cl.get(url).status_code
            ok("%s: %s is 403" % (who, url), c == 403, c)
        c = cl.get("/factory/reports/production.csv").status_code
        ok("%s: production export still 200" % who, c == 200, c)
        r = cl.get("/factory/reports")
        b = r.get_data(as_text=True)
        ok("%s: reports page has no costing card but keeps production" % who,
           r.status_code == 200 and "kind=costing" not in b and "costing.xlsx" not in b
           and "production.xlsx" in b, (r.status_code, b[:300]))
        r = cl.get(order_url)
        b = r.get_data(as_text=True)
        ok("%s: order page 200 without price, margin or issued value" % who,
           r.status_code == 200 and PRICE not in b and "ord.x.margin" not in b
           and ISSUED not in b and "PBO buyer" in b, (r.status_code, b[:300]))

    sa = client("pbo_sa")
    for url in money_urls:
        c = sa.get(url).status_code
        ok("super admin: %s is 200" % url, c == 200, c)
    b = sa.get("/factory/reports").get_data(as_text=True)
    ok("super admin: reports page keeps the costing card", "costing.xlsx" in b, b[:300])
    r = sa.get(order_url)
    b = r.get_data(as_text=True)
    ok("super admin: order page shows price, margin and issued value",
       r.status_code == 200 and PRICE in b and "ord.x.margin" in b and ISSUED in b,
       (r.status_code, b[:300]))

    print("RESULT: %s (%d/%d)" % ("ALL GREEN" if all(PASS) else "FAILURES", sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
