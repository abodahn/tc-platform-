# -*- coding: utf-8 -*-
"""Owner, 2026-12-12: the warehouse sees no price — maintenance, /reports, shipping.

A storekeeper gets the pages and exports without any money figure; the super
admin still sees them.

    python -m app.tests_price_blind_mnt_shp
"""
import sys

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []

# Odd, unique figures so a hit can only be the seeded money.
AVG, MCOST, NDL, NDL_TOT, PRICE = "4321.57", "98765", "0.12345", "777.31", "3141.59"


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
        for u, role in (("pb_sk", "storekeeper"), ("pb_sa", "super_admin")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
                         (u, pw, u, role, u + "@example.test"))
        conn.execute("INSERT INTO mnt_spare_parts (code, name, category, uom, stock_qty, "
                     "reorder_level, min_level, avg_cost, is_active) "
                     "VALUES ('PB-SP1','PB part','needle_textile','pcs',5,10,1,?,1)", (float(AVG),))
        conn.execute("INSERT INTO mnt_machines (code, name, cost_to_date) VALUES ('PB-M1','PB m',?)",
                     (float(MCOST),))
        conn.execute("INSERT INTO mnt_needle_costs (model, machines_qty, needle_unit_price, "
                     "needles_per_machine, replacements_per_period, period_cost_total) "
                     "VALUES ('PB-NDL',3,?,2,4,?)", (float(NDL), float(NDL_TOT)))
        conn.execute("INSERT INTO shp_shipments (shipment_no, buyer, destination, status, "
                     "currency, unit_price) VALUES ('PB-SH1','PB buyer','PB port','planned','USD',?)",
                     (float(PRICE),))
        conn.commit()
        sid = conn.execute("SELECT id FROM mnt_spare_parts WHERE code='PB-SP1'").fetchone()["id"]
        mid = conn.execute("SELECT id FROM mnt_machines WHERE code='PB-M1'").fetchone()["id"]
        shid = conn.execute("SELECT id FROM shp_shipments WHERE shipment_no='PB-SH1'").fetchone()["id"]
        conn.execute("INSERT INTO shp_cartons (shipment_id, carton_no, style, colour, size, "
                     "qty_per_carton, cartons) VALUES (?,'1','PBSTY','blue','M',10,2)", (shid,))
        conn.commit()
        ids = {r["username"]: r["id"] for r in conn.execute(
            "SELECT id, username FROM users WHERE username LIKE 'pb_%'")}
        conn.close()

    def client(who):
        cl = app.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
        return cl

    sk, sa = client("pb_sk"), client("pb_sa")

    def body(cl, url):
        r = cl.get(url)
        return r.status_code, r.get_data(as_text=True)

    # (url, figure that must be hidden from the storekeeper, extra marker that must stay)
    pages = [
        ("/maintenance/spares", AVG, "PB-SP1"),
        ("/maintenance/spares/%d" % sid, AVG, "PB-SP1"),
        ("/maintenance/machines/%d" % mid, MCOST, "PB-M1"),
        ("/maintenance/needle-costs", NDL, "PB-NDL"),
        ("/maintenance/needle-costs", NDL_TOT, "PB-NDL"),
        ("/maintenance/reports/export/inventory.csv", AVG, "PB-SP1"),
        ("/reports/mnt_spares", AVG, "PB-SP1"),
        ("/reports/mnt_spares_low", AVG, "PB-SP1"),
        ("/reports/mnt_machines", MCOST, "PB-M1"),
        ("/shipping/shipments/%d" % shid, PRICE, "PB-SH1"),
        ("/shipping/shipments/%d/invoice" % shid, PRICE, "PBSTY"),
        ("/shipping/export/shipments.csv", PRICE, "PB-SH1"),
        ("/shipping/export/invoice-lines.csv", PRICE, "PBSTY"),
        ("/shipping/api/invoice-lines.json", "Amount", "PBSTY"),
    ]
    for url, fig, keep in pages:
        c1, b1 = body(sk, url)
        c2, b2 = body(sa, url)
        ok("storekeeper: %s has no %s but still lists %s" % (url, fig, keep),
           c1 == 200 and fig not in b1 and keep in b1, (c1, b1[:300]))
        ok("super admin: %s still shows %s" % (url, fig),
           c2 == 200 and fig in b2, (c2, b2[:300]))

    c, b = body(sk, "/maintenance/reports/export/inventory.csv")
    ok("storekeeper inventory CSV drops the avg_cost header", "avg_cost" not in b.splitlines()[0], b[:200])
    c, b = body(sk, "/shipping/export/invoice-lines.csv")
    ok("storekeeper invoice-lines CSV drops Unit Price and Amount",
       "Unit Price" not in b and "Amount" not in b and "Pieces" in b, b[:200])
    c, b = body(sa, "/reports/mnt_spares.csv")
    ok("super admin /reports export keeps Avg cost", c == 200 and "Avg cost" in b and AVG in b, (c, b[:200]))

    from app.services import reports as R
    cut = [k for k, _h in R.price_free(R.get("mnt_tickets"))["columns"]]
    ok("price_free drops the ticket Cost column and keeps the rest",
       "cost" not in cut and "ticket_no" in cut and "cost" in [k for k, _ in R.get("mnt_tickets")["columns"]], cut)

    from app.maintenance.machine_screen import can_see_cost
    ok("machine screen: a storekeeper with a money grant still cannot see cost",
       not can_see_cost({"role": "storekeeper", "extra_perms": "proc_purchasing"}))

    print("RESULT: %s (%d/%d)" % ("ALL GREEN" if all(PASS) else "FAILURES", sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
