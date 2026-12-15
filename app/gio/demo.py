"""
Garments IO — a small, clearly-marked demo floor so every screen shows something
on dev / beta / tests. Never on production (core.demo_allowed()). Runs only when
gio_operators is empty, and only touches orders that are themselves demo
(ord_orders.created_by='seed') — a real order never gets fake bulletin rows.
"""
from datetime import timedelta

from app.gio import core

_OPS = [  # a 5-pocket jean, simplified: (name, smv, skill_op, machine)
    ("Back pocket hem", 0.45, "Overlock", "SNLS"),
    ("Back pocket attach", 0.95, "Pocket setting", "SNLS"),
    ("Yoke attach", 0.70, "Overlock", "Chain stitch"),
    ("Back rise join", 0.60, "Side seam", "Feed-off-arm"),
    ("Front pocket attach", 1.10, "Pocket setting", "SNLS"),
    ("Fly + zip", 1.40, "Zipper attach", "SNLS"),
    ("Side seam", 0.85, "Side seam", "Overlock 5T"),
    ("Inseam", 0.90, "Side seam", "Feed-off-arm"),
    ("Waistband attach", 1.20, "Waistband", "Waistband m/c"),
    ("Belt loops", 0.75, "Bartack", "Bartack"),
    ("Hem", 0.55, "Hemming", "SNLS"),
    ("Buttonhole + button", 0.50, "Bartack", "Buttonhole"),
]


def seed(conn):
    if not core.demo_allowed():
        return
    if conn.execute("SELECT COUNT(*) AS c FROM gio_operators").fetchone()["c"]:
        return
    lines = conn.execute("SELECT id, name FROM production_lines ORDER BY id").fetchall()
    sew = [r for r in lines if "sew" in (r["name"] or "").lower()] or list(lines)
    sew = sew[:2]
    if not sew:
        return
    emps = conn.execute("SELECT id, employee_code FROM prob_employees WHERE COALESCE(is_deleted,0)=0 "
                        "AND COALESCE(active,1)=1 ORDER BY id LIMIT 24").fetchall()
    if not emps:
        return
    now = core.now_utc()
    for i, ln in enumerate(sew):
        if not conn.execute("SELECT 1 FROM gio_line_meta WHERE line_id=?", (ln["id"],)).fetchone():
            conn.execute("INSERT INTO gio_line_meta (line_id, factory, garment_type, capture_mode, "
                         "supervisor_user, display_order, active, updated_by, updated_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (ln["id"], "Factory 1", "jeans", "scan" if i == 0 else "manual",
                          None, i, 1, "seed", now))
    per_line = max(1, len(emps) // len(sew))
    for j, e in enumerate(emps):
        ln = sew[min(j // per_line, len(sew) - 1)]
        conn.execute("INSERT INTO gio_operators (employee_id, badge, line_id, station, active, "
                     "created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                     (e["id"], "OP-" + str(e["employee_code"]), ln["id"], "S%02d" % (j % per_line + 1),
                      1, "seed", now, now))
    # A demo jean order with a 12-op bulletin (only a seed order).
    o = conn.execute("SELECT id FROM ord_orders WHERE created_by='seed' ORDER BY id LIMIT 1").fetchone()
    if not o:
        return
    oid = o["id"]
    ops = conn.execute("SELECT id FROM pln_ops WHERE order_id=?", (oid,)).fetchall()
    if not ops:
        for k, (name, smv, skill, mc) in enumerate(_OPS, 1):
            conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, machine, skill_op, "
                         "created_at) VALUES (?,?,?,?,?,?,?,?)", (oid, k, name, smv, 1, mc, skill, now))
    ops = core.bulletin(conn, oid)
    # Today's scans on the scan line: bundles of 20 moving down the bulletin.
    line_id = sew[0]["id"]
    staff = [r["employee_id"] for r in conn.execute(
        "SELECT employee_id FROM gio_operators WHERE line_id=? ORDER BY station", (line_id,)).fetchall()]
    if not staff or not ops:
        return
    wd = core.work_date()
    base = core.local_now().replace(hour=8, minute=5, second=0, microsecond=0)
    if not conn.execute("SELECT 1 FROM mes_bundles WHERE created_by='gio-seed'").fetchone():
        for n in range(6):
            conn.execute("INSERT INTO mes_bundles (bundle_no, order_id, size, color, qty, origin_section, "
                         "section, status, created_by, created_at, updated_at, line_id) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         ("BDL-G%05d" % (n + 1), oid, ("30", "32", "34")[n % 3], "Indigo", 20,
                          "cutting", "sewing", "in_progress", "gio-seed", now, now, line_id))
            bid = conn.execute("SELECT id FROM mes_bundles WHERE bundle_no=?",
                               ("BDL-G%05d" % (n + 1),)).fetchone()["id"]
            conn.execute("INSERT INTO mes_bundle_moves (bundle_id, from_section, to_section, qty, operator, "
                         "moved_at) VALUES (?,?,?,?,?,?)", (bid, "cutting", "sewing", 20, "seed", now))
    bundles = conn.execute("SELECT id FROM mes_bundles WHERE created_by='gio-seed' ORDER BY id").fetchall()
    from datetime import timezone
    for bi, b in enumerate(bundles):
        for k, op in enumerate(ops):
            # later bundles have not reached the end of the line yet (WIP + bottleneck)
            if k > len(ops) - 1 - bi:
                break
            emp = staff[k % len(staff)]
            # op 6 (Fly + zip) is the slow one: its operator lags
            lag = 9 if op["name"].startswith("Fly") else 0
            t_local = base + timedelta(minutes=bi * 38 + k * 6 + lag * bi)
            if t_local > core.local_now():
                break
            t_utc = t_local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, bundle_id, op_id, "
                "employee_id, station, qty, result, source, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t_utc, wd, core.hour_slot(t_local), line_id, oid, b["id"], op["id"], emp,
                 "S%02d" % (k + 1), 20 if (bi + k) % 7 else 18, "good" if (bi + k) % 9 else "rework",
                 "camera", "seed"))
    for k, op in enumerate(ops):
        conn.execute("INSERT INTO gio_assignments (work_date, line_id, order_id, op_id, employee_id, "
                     "station, share_pct, source, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (wd, line_id, oid, op["id"], staff[k % len(staff)], "S%02d" % (k + 1),
                      100 if len(staff) >= len(ops) else 50, "manual", "seed", now))
