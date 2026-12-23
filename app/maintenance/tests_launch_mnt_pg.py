# -*- coding: utf-8 -*-
"""
Launch fixes, maintenance lane -- races between two real PostgreSQL connections.

Run:  TC_TEST_PG_URL=postgresql://... python -m app.maintenance.tests_launch_mnt_pg

Writes to that database, so give it a throwaway one. Skips when the variable is not set.
"""
import os
import sys
import threading
import time
from pathlib import Path

URL = (os.environ.get("TC_TEST_PG_URL") or "").strip()
if not URL:
    print("SKIP: TC_TEST_PG_URL is not set")
    sys.exit(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ["TC_ENV"] = "development"

import config                                                   # noqa: E402
config.Config.DATABASE_URL = URL      # python -m has already read the environment

from app import create_app                                      # noqa: E402
from app.db import get_db, init_db                              # noqa: E402
from app.maintenance import services as svc                     # noqa: E402

create_app()
init_db()
PASS, FAIL = [], []
RUN = str(time.time_ns())      # codes stay unique when the database is used again
U = {"id": None, "username": "race", "full_name": "Race", "role": "super_admin"}


def ck(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  ok   " if cond else "  FAIL ") + label + ((" -> " + str(extra)) if not cond and extra != "" else ""))


def one(sql, a=()):
    c = get_db()
    try:
        return c.execute(sql, a).fetchone()
    finally:
        c.close()


def x(sql, a=()):
    c = get_db()
    try:
        cur = c.execute(sql, a)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def machine(code):
    return x("INSERT INTO mnt_machines (code,name,status,is_active,created_at) VALUES (?,?,'running',1,'2026-01-01')",
             (code + RUN, code))


def spare(code, stock, cost=10):
    return x("INSERT INTO mnt_spare_parts (code,name,stock_qty,avg_cost,created_at) VALUES (?,?,?,?,'2026-01-01')",
             (code + RUN, code, stock, cost))


def ticket(status, mid=None):
    return x("INSERT INTO mnt_tickets (ticket_no,machine_id,description,status,production_stopped,cost,is_active,"
             "created_at) VALUES (?,?,'fault',?,1,50,1,'2026-01-01 08:00:00')",
             ("RACE-%d" % time.time_ns(), mid, status))


def status(tid):
    return one("SELECT status FROM mnt_tickets WHERE id=?", (tid,))["status"]


def race(first, second):
    """`first` stops just before it commits, `second` runs against it, then `first` goes on.
    -> (result of first, result of second). Each runs on its own connection."""
    out, at_commit, go = {}, threading.Event(), threading.Event()
    real = svc.get_db

    def held():
        conn = real()
        if threading.current_thread().name == "first" and not at_commit.is_set():
            commit = conn.commit

            def slow():
                conn.commit = commit
                at_commit.set()
                go.wait(20)
                commit()
            conn.commit = slow
        return conn

    def run(name, fn):
        try:
            out[name] = fn()
        except Exception as exc:                                 # noqa: BLE001
            out[name] = repr(exc)

    svc.get_db = held
    try:
        a = threading.Thread(target=run, args=("first", first), name="first")
        b = threading.Thread(target=run, args=("second", second), name="second")
        a.start()
        assert at_commit.wait(20), "first never reached its commit: %r" % out
        b.start()
        b.join(1.5)            # long enough to read stale data or to block on the row lock
        go.set()
        a.join(20)
        b.join(20)
    finally:
        svc.get_db = real
    return out.get("first"), out.get("second")


# ----------------------------------------------------------------------
print("\n(MNT-07) two closes at the same moment")
M7 = machine("R7")
T7 = ticket("resolved", M7)
got = race(lambda: svc.close_ticket(T7, U), lambda: svc.close_ticket(T7, U))
m = one("SELECT breakdowns b, cost_to_date c FROM mnt_machines WHERE id=?", (M7,))
ck("one closes, the other is refused, the machine is charged once",
   got == ((True, ""), (False, "must_be_resolved")) and (m["b"], m["c"]) == (1, 50), (got, dict(m)))

T7b = ticket("testing", machine("R7B"))
got = race(lambda: svc.record_test(T7b, {"test_result": "Fail", "reason": "noise"}, U),
           lambda: svc.record_test(T7b, {"test_result": "Pass"}, U))
ck("two tests at the same moment: the first one stands",
   got == ((True, ""), (False, "wrong_status")) and status(T7b) == "repair", (got, status(T7b)))

print("\n(MNT-08) a cancel and a parts receipt at the same moment")
T8 = ticket("parts_issued", machine("R8"))
R8 = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) VALUES (?,?,'issued','2026-01-01')",
       ("R8" + RUN, T8))
got = race(lambda: svc.cancel_ticket(T8, "wrong report", None, U, allowed=("parts_issued",)),
           lambda: svc.confirm_receiving(R8, U))
ck("the ticket stays cancelled", got == ((True, ""), (True, "")) and status(T8) == "cancelled", (got, status(T8)))
T8b = ticket("parts_issued", machine("R8B"))
R8b = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) VALUES (?,?,'issued','2026-01-01')",
        ("R8b" + RUN, T8b))
got = race(lambda: svc.confirm_receiving(R8b, U), lambda: svc.confirm_receiving(R8b, U))
ck("two receipts: one counts", got == ((True, ""), (False, "not_issued")) and status(T8b) == "repair",
   (got, status(T8b)))

print("\n(MNT-06) two stock moves on one part at the same moment")


def part(sid):
    return tuple(one("SELECT stock_qty, avg_cost FROM mnt_spare_parts WHERE id=?", (sid,)).values())


def moves(sid):
    c = get_db()
    try:
        return [(r["before_qty"], r["after_qty"]) for r in c.execute(
            "SELECT before_qty, after_qty FROM mnt_stock_movements WHERE spare_id=? ORDER BY id", (sid,)).fetchall()]
    finally:
        c.close()


def move(sid, qty):
    c = svc.get_db()
    try:
        res = svc._move_stock(c, sid, "adjustment", qty, U)
        c.commit()
        return res
    finally:
        c.close()


def approved(tid, *lines):
    rid = x("INSERT INTO mnt_requests (request_no,ticket_id,status,created_at) VALUES (?,?,'approved','2026-01-01')",
            ("R6-%d" % time.time_ns(), tid))
    for sid, qty in lines:
        x("INSERT INTO mnt_request_items (request_id,spare_id,part_code,part_name,qty_requested,qty_approved) "
          "VALUES (?,?,'p','p',?,?)", (rid, sid, qty, qty))
    return rid


S6 = spare("S6", 10)
got = race(lambda: move(S6, 5), lambda: move(S6, 3))
ck("+5 and +3 both count and the movements chain", got == ((True, ""), (True, "")) and part(S6)[0] == 18
   and moves(S6) == [(10, 15), (15, 18)], (got, part(S6), moves(S6)))

S6b = spare("S6B", 10, cost=10)
got = race(lambda: svc.receive_stock(S6b, 10, 20, U), lambda: svc.receive_stock(S6b, 20, 40, U))
ck("two receipts: quantity and average cost are both right", got == ((True, ""), (True, "")) and part(S6b) == (40, 27.5),
   (got, part(S6b)))

S6c = spare("S6C", 10, cost=10)
T6 = ticket("parts_issued", machine("R6"))
svc.issue_parts(approved(T6, (S6c, 4)), "x", U)
got = race(lambda: svc.receive_stock(S6c, 6, 20, U), lambda: svc.return_parts(T6, S6c, 4, "unused", U))
ck("a receipt and a return: quantity and average cost are both right",
   got == ((True, ""), (True, "")) and part(S6c) == (16, 13.75), (got, part(S6c)))

S6d = spare("S6D", 5)
ra, rb = approved(T6, (S6d, 4)), approved(ticket("approved_issue"), (S6d, 4))
got = race(lambda: svc.issue_parts(ra, "x", U), lambda: svc.issue_parts(rb, "x", U))
ck("5 on the shelf, two issues of 4: the second is refused", got == ((True, ""), (False, "insufficient_stock"))
   and part(S6d)[0] == 1, (got, part(S6d)))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", *FAIL, sep="\n  ")
sys.exit(1 if FAIL else 0)
