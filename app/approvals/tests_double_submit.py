"""Two presses at the same moment: one purchase order, one receipt into stock (PROC-03).

A real race needs PostgreSQL and two connections; SQLite's file lock hides it.
Needs a THROWAWAY database, and skips when none is given:

    TC_TEST_PG_URL=postgresql://... python -m app.approvals.tests_double_submit
"""
import os
import sys
import threading
from pathlib import Path


def run():
    url = os.environ.get("TC_TEST_PG_URL", "").strip()
    if not url:
        print("SKIP: set TC_TEST_PG_URL to a throwaway PostgreSQL database")
        return True
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DATABASE_URL = url
    from app import create_app
    app = create_app()
    # No app context below: each thread gets its own connection, as two requests do.
    from app.db import get_db, init_db
    from app.approvals import services as svc, delivery, porev
    init_db()                     # on PostgreSQL create_app leaves this to the first request

    buyer = {"username": "buyer", "role": "purchasing_manager", "id": 1}
    store = {"username": "store", "role": "warehouse_manager", "id": 2}
    real_get_db, real_dead = svc.get_db, delivery.cancelled_item_ids

    def q(sql, *args):
        conn = get_db()
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def make(status, lines=1):
        pr_id, _ = svc.create_pr(
            {"title": "Race", "department": "Maintenance"},
            [{"item": "Race part %d" % n, "qty": 10, "unit_price": 0} for n in range(lines)],
            {"username": "tech", "id": 9}, priced=False)
        ids = [r["id"] for r in q("SELECT id FROM pr_items WHERE pr_id=? ORDER BY seq", pr_id)]
        ok, msg = svc.price_pr(pr_id, {i: 5 for i in ids},
                               {"tax_rate": 0, "vendor": "Delta Industrial Supplies"}, buyer)
        assert ok, msg
        conn = get_db()
        conn.execute("UPDATE pr_requests SET status=? WHERE id=?", (status, pr_id))
        conn.commit(); conn.close()
        return pr_id, ids

    def together(*calls):
        """Run the calls in parallel threads; an exception is that call's result."""
        out = [None] * len(calls)

        def go(n, fn):
            try:
                out[n] = fn()
            except Exception as exc:                      # noqa: BLE001
                out[n] = exc
        ts = [threading.Thread(target=go, args=(n, fn)) for n, fn in enumerate(calls)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        return out

    def meet(barrier):
        try:
            barrier.wait(1)       # broken = the other thread is held by the lock, which is the fix
        except threading.BrokenBarrierError:
            pass

    # ---- two presses of Issue PO, both past the status check --------------
    pr_id, _ = make("approved")
    barrier, seen = threading.Barrier(2), threading.local()

    def get_db_after_check():
        seen.n = getattr(seen, "n", 0) + 1
        if seen.n == 2:           # issue_po's own check used the first connection
            meet(barrier)
        return real_get_db()
    svc.get_db = get_db_after_check
    try:
        res = together(*[lambda: svc.issue_po(pr_id, buyer)] * 2)
    finally:
        svc.get_db = real_get_db
    assert sorted(res, key=str)[0] == (False, "not_approved") and sum(
        r[0] is True for r in res) == 1, res
    assert len(q("SELECT id FROM pr_purchase_orders WHERE pr_id=?", pr_id)) == 1
    assert len(q("SELECT id FROM pr_events WHERE pr_id=? AND action='po_issued'", pr_id)) == 1

    # ---- two receipts, both holding the same line figures -----------------
    def receive_both(pr_id, a, b):
        barrier = threading.Barrier(2)

        def dead(conn, pid):      # called between receive_items' reads and its writes
            meet(barrier)
            return real_dead(conn, pid)
        delivery.cancelled_item_ids = dead
        try:
            return together(lambda: svc.receive_items(pr_id, a, store),
                            lambda: svc.receive_items(pr_id, b, store))
        finally:
            delivery.cancelled_item_ids = real_dead

    pr_id, (line,) = make("po_issued")
    res = receive_both(pr_id, {line: 10}, {line: 10})
    assert res == [(True, "received")] * 2, res
    got = q("SELECT received_qty FROM pr_items WHERE id=?", line)[0]["received_qty"]
    posted = q("SELECT COALESCE(SUM(qty),0) AS n FROM pr_stock_postings WHERE pr_id=?", pr_id)[0]["n"]
    over = q("SELECT COALESCE(SUM(qty),0) AS n FROM pr_grn_quarantine WHERE pr_id=?", pr_id)[0]["n"]
    assert (got, posted, over) == (10, 10, 10), "received/stock/quarantine: %r" % ((got, posted, over),)

    # different lines at once: the order ends fully received, not stuck on partial
    pr_id, (l1, l2) = make("po_issued", lines=2)
    res = receive_both(pr_id, {l1: 10}, {l2: 10})
    assert all(r[0] is True for r in res), res
    assert q("SELECT status FROM pr_requests WHERE id=?", pr_id)[0]["status"] == "received"

    # ---- a PO revision and a receipt at once: both finish, no deadlock -----
    pr_id, (line,) = make("approved")
    assert svc.issue_po(pr_id, buyer)[0]
    barrier, real_reprice = threading.Barrier(2), svc._reprice

    def dead(conn, pid):          # the receipt holds the request, not yet its lines
        meet(barrier)
        return real_dead(conn, pid)

    def reprice(conn, pid):       # the revision holds the lines
        meet(barrier)
        return real_reprice(conn, pid)
    delivery.cancelled_item_ids, svc._reprice = dead, reprice
    try:
        res = together(lambda: svc.receive_items(pr_id, {line: 10}, store),
                       lambda: porev.propose_revision(
                           pr_id, None, {line: {"unit_price": "4"}}, None, "cheaper", buyer))
    finally:
        delivery.cancelled_item_ids, svc._reprice = real_dead, real_reprice
    assert res == [(True, "received"), (True, "applied")], res

    # ---- the store issues off the shelf, then puts it back: two presses each -----
    conn = get_db()
    for code in ("RACE-A", "RACE-B"):
        conn.execute("INSERT INTO mnt_spare_parts (code, name, uom, stock_qty, reserved_qty, is_active) "
                     "VALUES (?,?,'Pcs',100,0,1) ON CONFLICT DO NOTHING", (code, code))
    conn.execute("UPDATE mnt_spare_parts SET stock_qty=100, reserved_qty=0 WHERE code IN ('RACE-A','RACE-B')")
    conn.commit(); conn.close()
    shelf = lambda code: q("SELECT stock_qty FROM mnt_spare_parts WHERE code=?", code)[0]["stock_qty"]
    boss = {"username": "boss", "role": "super_admin", "id": 3}

    def on_shelf_rung(lines=1):
        pid, _ = svc.create_pr({"title": "Shelf race", "department": "Maintenance"},
                               [{"item": "Shelf part %d" % n, "qty": 10} for n in range(lines)],
                               {"username": "tech", "id": 9}, priced=False)
        seq = q("SELECT seq FROM pr_steps WHERE pr_id=? AND stage='warehouse'", pid)[0]["seq"]
        c = get_db()
        c.execute("UPDATE pr_requests SET current_seq=? WHERE id=?", (seq, pid))
        c.commit(); c.close()
        return pid, [r["id"] for r in q("SELECT id FROM pr_items WHERE pr_id=? ORDER BY id", pid)]

    def both_past_the_check(fn):
        """Two presses, held together after each has read the request."""
        gate, real = threading.Barrier(2), svc._sb_scope_db

        def scope(conn, pr):
            meet(gate)
            return real(conn, pr)
        svc._sb_scope_db = scope
        try:
            return together(fn, fn)
        finally:
            svc._sb_scope_db = real

    pr_id, (line,) = on_shelf_rung()
    res = both_past_the_check(
        lambda: svc.issue_from_stock(pr_id, {line: {"code": "RACE-A", "qty": 10}}, boss))
    assert sorted(res, key=str) == [(False, "not_pending"), (True, "met_from_stock")], res
    assert shelf("RACE-A") == 90, shelf("RACE-A")
    res = both_past_the_check(lambda: svc.reverse_stock_issue(pr_id, line, boss))
    assert sorted(res, key=str) == [(False, "nothing_issued"), (True, "reopened")], res
    assert shelf("RACE-A") == 100, shelf("RACE-A")

    # one request issues A then B while another puts B and A back: both finish
    pr_id, (l1, l2) = on_shelf_rung(2)
    pr2, (m1,) = on_shelf_rung()
    for code in ("RACE-B", "RACE-A"):
        assert svc.issue_from_stock(pr2, {m1: {"code": code, "qty": 2}}, boss) == (True, "partly_issued")
    from app.maintenance import services as msvc
    gate, real_move, mine = threading.Barrier(2), msvc._move_stock, threading.local()

    def move(*a, **k):            # each holds its first item before asking for the second
        res = real_move(*a, **k)
        if not getattr(mine, "met", False):
            mine.met = True
            meet(gate)
        return res
    msvc._move_stock = move
    try:
        res = together(lambda: svc.issue_from_stock(pr_id, {l1: {"code": "RACE-A", "qty": 1},
                                                            l2: {"code": "RACE-B", "qty": 1}}, boss),
                       lambda: svc.reverse_stock_issue(pr2, m1, boss))
    finally:
        msvc._move_stock = real_move
    assert res == [(True, "partly_issued"), (True, "reversed")], res
    assert (shelf("RACE-A"), shelf("RACE-B")) == (99, 99), (shelf("RACE-A"), shelf("RACE-B"))
    assert svc.reverse_stock_issue(pr_id, l1, boss)[0]

    # a refusal on the second line leaves the first one's stock where it was, even when
    # the rest of the same web request commits on the shared connection
    pr_id, (l1, l2) = on_shelf_rung(2)
    with app.app_context():
        assert svc.issue_from_stock(pr_id, {l1: {"code": "RACE-A", "qty": 5},
                                            l2: {"code": "NO-SUCH", "qty": 5}}, boss) == (False, "not_a_spare")
        get_db().commit()
    assert shelf("RACE-A") == 100, shelf("RACE-A")

    # ---- two presses of Approve on one leave: the days are taken once ------
    from datetime import date
    from app.people import services as psvc
    from app.hrm.time import ledger
    emp, day = psvc.employees()[0]["id"], "%d-06-01" % (date.today().year + 3)
    conn = get_db()
    ledger.entry(conn, emp, "annual", "accrual", "21", day[:4] + "-01-01", "race:accrual", "test")
    leave = conn.execute("INSERT INTO ppl_leave (employee_id, leave_type, from_date, to_date, days, status, "
                         "created_at) VALUES (?,'annual',?,?,2,'pending','2026-01-01')", (emp, day, day)).lastrowid
    conn.commit(); conn.close()
    gate, real_guard = threading.Barrier(2), psvc._lane_b_leave_guard

    def guard(*a):
        meet(gate)
        return real_guard(*a)
    psvc._lane_b_leave_guard = guard
    try:
        res = together(*[lambda: psvc.decide_leave(leave, "approve", boss)] * 2)
    finally:
        psvc._lane_b_leave_guard = real_guard
    assert sorted(res, key=str) == [(False, "already_approved"), (True, "approved")], res
    assert len(q("SELECT id FROM hrm_leave_ledger WHERE ref=?", "ppl_leave:%d" % leave)) == 1

    print("PASS: a double press issues one PO, books one receipt and moves the shelf once")
    return True


if __name__ == "__main__":
    run()
