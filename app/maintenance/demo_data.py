# -*- coding: utf-8 -*-
"""Remove the demo records schema.seed() puts in an empty database (5 machines,
10 spares, 3 tickets, 2 PM plans) plus anything people later hung on them.

Only rows that match the seed exactly are touched (machine code + serial, spare
code + name + supplier, seeded ticket number + text). A demo item still tied to a
real record (a ticket that used real stock, a purchase request line) is HIDDEN
(is_active=0) instead of deleted, so no real history is lost. The audit log is
kept. A 'demo_removed' setting stops seed() from ever putting the demo back.

plan(conn) -> what would happen (the page shows it); remove(conn) -> does it.
"""

SEED_MACHINES = {("M-001", "SN-J9000-101"), ("M-002", "SN-B551-204"), ("M-003", "SN-E629-009"),
                 ("M-004", "SN-V8363-077"), ("M-005", "SN-T1512-330")}
SEED_SPARES = {("SP-001", "Needle DBx1 #11"), ("SP-002", "Rotary Hook (Juki DDL)"),
               ("SP-003", "Drive Belt M-type"), ("SP-004", "Bobbin Case"),
               ("SP-005", "Straight Knife Blade 8in"), ("SP-006", "Servo Motor Control Board"),
               ("SP-007", "Proximity Sensor PNP"), ("SP-008", "Pneumatic Cylinder 32mm"),
               ("SP-009", "Silicone Lubricant 1L"), ("SP-010", "Looper Set (Overlock)")}
SEED_SUPPLIER = "Textile Spares Co."
SEED_TICKETS = {"000001": "Straight knife blade is dull and tearing fabric; machine stopped.",
                "000002": "Skipped stitches and abnormal noise from hook area.",
                "000003": "Steam press heater not reaching temperature."}


def _ph(ids):
    return ",".join("?" * len(ids))


def _ids(conn, sql, params=()):
    return {r["id"] for r in conn.execute(sql, params).fetchall()}


def _has_table(conn, table):
    try:
        conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
        return True
    except Exception:
        conn.rollback()      # Postgres aborts the transaction on a failed query
        return False


def plan(conn):
    machines = {r["id"]: r["code"] for r in conn.execute(
        "SELECT id, code, serial FROM mnt_machines").fetchall() if (r["code"], r["serial"]) in SEED_MACHINES}
    spares = {r["id"]: r["code"] for r in conn.execute(
        "SELECT id, code, name, vendor FROM mnt_spare_parts").fetchall()
        if (r["code"], r["name"]) in SEED_SPARES and r["vendor"] == SEED_SUPPLIER}
    tickets = {}
    for r in conn.execute("SELECT id, ticket_no, description, machine_id FROM mnt_tickets").fetchall():
        seeded = SEED_TICKETS.get((r["ticket_no"] or "")[-6:]) == r["description"]
        if seeded or r["machine_id"] in machines:
            tickets[r["id"]] = r["ticket_no"]

    def real_stock(tid):     # did this ticket move stock of a spare that is not demo?
        rows = conn.execute("SELECT spare_id FROM mnt_stock_movements WHERE ticket_id=?", (tid,)).fetchall()
        rows += conn.execute("SELECT i.spare_id FROM mnt_request_items i JOIN mnt_requests q "
                             "ON q.id=i.request_id WHERE q.ticket_id=?", (tid,)).fetchall()
        return any(x["spare_id"] and x["spare_id"] not in spares for x in rows)

    keep_t = {t for t in tickets if real_stock(t)}
    del_t = set(tickets) - keep_t
    keep_m = set()
    for r in conn.execute("SELECT id, machine_id FROM mnt_tickets").fetchall():
        if r["machine_id"] in machines and r["id"] not in del_t:
            keep_m.add(r["machine_id"])          # a real or kept ticket still points at it
    for r in conn.execute("SELECT machine_id FROM mnt_eng_justifications").fetchall():
        if r["machine_id"] in machines:
            keep_m.add(r["machine_id"])          # engineering requests can lead to purchases
    keep_s = set()
    for r in conn.execute("SELECT spare_id, ticket_id FROM mnt_stock_movements WHERE ticket_id IS NOT NULL").fetchall():
        if r["spare_id"] in spares and r["ticket_id"] not in del_t:
            keep_s.add(r["spare_id"])            # used on a real ticket
    if _has_table(conn, "pr_items"):
        for r in conn.execute("SELECT spare_id FROM pr_items WHERE spare_id IS NOT NULL").fetchall():
            if r["spare_id"] in spares:
                keep_s.add(r["spare_id"])        # a purchase request line names it
    del_m, del_s = set(machines) - keep_m, set(spares) - keep_s
    plans = _ids(conn, f"SELECT id FROM mnt_pm_plans WHERE machine_id IN ({_ph(del_m)})", tuple(del_m)) if del_m else set()
    return {"machines": machines, "spares": spares, "tickets": tickets,
            "del_m": del_m, "keep_m": keep_m, "del_s": del_s, "keep_s": keep_s,
            "del_t": del_t, "keep_t": keep_t, "plans": plans}


def summary(p):
    """Plain lists for the page."""
    name = lambda d, ids: sorted(d[i] for i in ids)
    return {"del_machines": name(p["machines"], p["del_m"]), "hide_machines": name(p["machines"], p["keep_m"]),
            "del_spares": name(p["spares"], p["del_s"]), "hide_spares": name(p["spares"], p["keep_s"]),
            "del_tickets": name(p["tickets"], p["del_t"]), "kept_tickets": name(p["tickets"], p["keep_t"]),
            "plans": len(p["plans"])}


def remove(conn):
    """Delete / hide as plan() says, in one transaction. Returns summary()."""
    p = plan(conn)
    t, m, s, pl = tuple(p["del_t"]), tuple(p["del_m"]), tuple(p["del_s"]), tuple(p["plans"])

    def run(sql, ids):
        if ids:
            conn.execute(sql.replace("{}", _ph(ids)), ids)

    if t:
        reqs = tuple(_ids(conn, f"SELECT id FROM mnt_requests WHERE ticket_id IN ({_ph(t)})", t))
        run("DELETE FROM mnt_approvals WHERE request_id IN ({})", reqs)
        run("DELETE FROM mnt_request_items WHERE request_id IN ({})", reqs)
        run("DELETE FROM mnt_vouchers WHERE request_id IN ({})", reqs)
        run("DELETE FROM mnt_notifications WHERE entity_type='request' AND entity_id IN ({})", reqs)
        run("DELETE FROM mnt_requests WHERE id IN ({})", reqs)
        for tbl in ("mnt_vouchers", "mnt_stock_movements", "mnt_comments", "mnt_diagnosis",
                    "mnt_labour", "mnt_machine_events"):
            run(f"DELETE FROM {tbl} WHERE ticket_id IN ({{}})", t)
        for tbl in ("mnt_attachments", "mnt_notifications"):
            run(f"DELETE FROM {tbl} WHERE entity_type='ticket' AND entity_id IN ({{}})", t)
        run("DELETE FROM mnt_tickets WHERE id IN ({})", t)
    if pl:
        wos = tuple(_ids(conn, f"SELECT id FROM mnt_pm_work_orders WHERE plan_id IN ({_ph(pl)})", pl))
        run("DELETE FROM mnt_pm_results WHERE pm_wo_id IN ({})", wos)
        run("DELETE FROM mnt_pm_work_orders WHERE id IN ({})", wos)
        run("DELETE FROM mnt_pm_checklist WHERE plan_id IN ({})", pl)
        run("DELETE FROM mnt_pm_plans WHERE id IN ({})", pl)
    if m:
        wos = tuple(_ids(conn, f"SELECT id FROM mnt_pm_work_orders WHERE machine_id IN ({_ph(m)})", m))
        run("DELETE FROM mnt_pm_results WHERE pm_wo_id IN ({})", wos)
        run("DELETE FROM mnt_pm_work_orders WHERE id IN ({})", wos)
        for tbl in ("mnt_spare_compat", "mnt_machine_moves", "mnt_preorder_dismissals"):
            run(f"DELETE FROM {tbl} WHERE machine_id IN ({{}})", m)
        for tbl in ("mnt_attachments", "mnt_notifications"):
            run(f"DELETE FROM {tbl} WHERE entity_type='machine' AND entity_id IN ({{}})", m)
        run("DELETE FROM mnt_machines WHERE id IN ({})", m)
    if s:
        run("DELETE FROM mnt_spare_compat WHERE spare_id IN ({})", s)
        run("DELETE FROM mnt_preorder_dismissals WHERE spare_id IN ({})", s)
        run("DELETE FROM mnt_stock_movements WHERE spare_id IN ({})", s)
        for tbl in ("mnt_attachments", "mnt_notifications"):
            run(f"DELETE FROM {tbl} WHERE entity_type='spare' AND entity_id IN ({{}})", s)
        run("DELETE FROM mnt_spare_parts WHERE id IN ({})", s)
    run("UPDATE mnt_machines SET is_active=0 WHERE id IN ({})", tuple(p["keep_m"]))
    run("UPDATE mnt_pm_plans SET active=0 WHERE machine_id IN ({})", tuple(p["keep_m"]))
    run("UPDATE mnt_spare_parts SET is_active=0 WHERE id IN ({})", tuple(p["keep_s"]))
    if not conn.execute("UPDATE mnt_settings SET value='1' WHERE key='demo_removed'").rowcount:
        conn.execute("INSERT INTO mnt_settings (key,value) VALUES ('demo_removed','1')")
    conn.commit()
    return summary(p)
