"""
Two savers at the same moment, on two real connections.

The first saver is paused right after the read (or the refused write) a lost update
depends on, a second saver is started, and only then does the first one continue.
A correct lock makes the second wait; without it the second commits in the gap.

SQLite by default (throwaway file). PostgreSQL is where production runs and where the
reserve race is visible at all: set TC_TEST_PG_URL to a throwaway LOCAL database.

    python app/warehouse/tests_race.py
"""
import os
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit

TMP = Path(tempfile.mkdtemp(prefix="wh_race_"))
REPO = Path(__file__).resolve().parents[2]
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"

import config                                              # noqa: E402
PG = os.environ.get("TC_TEST_PG_URL", "").strip()
if PG and urlsplit(PG).hostname not in ("127.0.0.1", "localhost"):
    sys.exit("TC_TEST_PG_URL must be a local throwaway database")
config.Config.DB_PATH = TMP / "platform.db"
config.Config.DATABASE_URL = PG

from app import create_app                                 # noqa: E402

create_app()
from app.db import get_db, init_db                         # noqa: E402
if PG:
    init_db()                          # create_app() leaves this to the first request on PostgreSQL
from app.shipping import services as shp                   # noqa: E402
from app.warehouse import services as svc                  # noqa: E402

FAILS = []
U = {"username": "race"}
TAG = uuid.uuid4().hex[:8].upper()                          # the PG database is reused between runs


def ck(cond, label, extra=""):
    print(("  ok   " if cond else "  FAIL ") + label + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(label)


def head(t):
    print(f"\n--- {t} ---")


def q(sql, *args):
    c = get_db()
    try:
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def ins(sql, *args):
    c = get_db()
    try:
        rid = c.execute(sql, args).lastrowid
        c.commit()
        return rid
    finally:
        c.close()


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        return self._rows


def race(module, marker, first, second):
    """Run first(); right after its statement containing `marker`, start second() on its
    own connection and give it a second to commit. Returns (first result, second result)."""
    real, me, box = module.get_db, threading.get_ident(), {}

    def rival():
        try:
            box["out"] = second()
        except Exception as e:                              # noqa: BLE001
            box["out"] = (False, repr(e))

    class Conn:
        def __init__(self, c):
            self._c = c

        def __getattr__(self, name):
            return getattr(self._c, name)

        def execute(self, sql, args=()):
            cur = self._c.execute(sql, args)
            if marker in sql and "t" not in box:
                if sql.startswith("SELECT"):                # finish the read first, as fetchone() would
                    cur = _Rows(cur.fetchall())
                box["t"] = threading.Thread(target=rival)
                box["t"].start()
                box["t"].join(1)
            return cur

    module.get_db = lambda: Conn(real()) if threading.get_ident() == me else real()
    try:
        out = first()
    finally:
        module.get_db = real
    assert "t" in box, "the paused statement never ran: %r" % marker
    box["t"].join(20)
    return out, box.get("out")


ORDER = ins("INSERT INTO ord_orders (order_no, style_ref, qty, status) VALUES (?,?,?,?)",
            "RACE-" + TAG, "RS", 1000, "confirmed")


def material(code, tracked=0):
    ok, msg = svc.create_material({"code": f"{code}-{TAG}", "name": f"{code} {TAG}", "uom": "pcs",
                                   "kind": "fabric" if tracked else "trim",
                                   "roll_tracked": tracked, "width_cm": 150}, U)
    assert ok, msg
    return q("SELECT id FROM wh_materials WHERE code=?", f"{code}-{TAG}")["id"]


print("database:", "PostgreSQL" if PG else "SQLite (set TC_TEST_PG_URL for the PostgreSQL run)")

# ------------------------------------------------------------------ WH-06
head("a refused reserve stays refused when a rival reserves in the same instant")
trim = material("RES")
assert svc.receive_qty(trim, 100, 1, U)[0]
a, b = race(svc, "UPDATE wh_materials SET reserved_qty=COALESCE(reserved_qty,0)+?",
            lambda: svc.reserve_for_order(ORDER, trim, 101, U)[:2],
            lambda: svc.reserve_for_order(ORDER, trim, 5, U)[:2])
ck(a == (False, "shortfall"), "101 of 100 is refused", str(a))
ck(b == (True, "reserved"), "the rival's 5 is reserved", str(b))
ck(q("SELECT reserved_qty AS n FROM wh_materials WHERE id=?", trim)["n"] == 5
   and q("SELECT COALESCE(SUM(qty),0) AS n FROM wh_allocations WHERE material_id=?", trim)["n"] == 5,
   "only the rival's 5 is committed to the order")

# ------------------------------------------------------------------ WH-07
def count_of(mid, roll_id=None):
    return lambda: svc.adjust_stock(mid, -5, "race", U, roll_id=roll_id)


def ledger(mid):
    h = q("SELECT stock_qty AS n FROM wh_materials WHERE id=?", mid)["n"]
    r = q("SELECT COALESCE(SUM(remaining_m),0) AS n FROM wh_rolls WHERE material_id=?", mid)["n"]
    m = q("SELECT COALESCE(SUM(qty),0) AS n FROM wh_movements WHERE material_id=?", mid)["n"]
    return h, r, m


for title, marker, same_roll in (
        ("two rolls of one fabric: the header keeps both movements",
         "SELECT stock_qty, reserved_qty FROM wh_materials", False),
        ("the same roll twice: the roll keeps both movements",
         "SELECT material_id,length_m,remaining_m", True)):
    head(title)
    fab = material("FAB%d" % same_roll, 1)
    ok, nos = svc.receive_rolls(fab, {"unit_cost": 1}, [{"length_m": 50}, {"length_m": 50}], U)
    assert ok, nos
    r1, r2 = (q("SELECT id FROM wh_rolls WHERE roll_no=?", n)["id"] for n in nos)
    a, b = race(svc, marker, count_of(None, r1), count_of(None, r1 if same_roll else r2))
    ck(a[0] and b[0], "both movements are accepted", f"{a} {b}")
    ck(ledger(fab) == (90, 90, 90), "header == rolls == ledger == 90", str(ledger(fab)))

head("a counted material twice: the header keeps both movements")
trim = material("CNT")
assert svc.receive_qty(trim, 100, 1, U)[0]
a, b = race(svc, "SELECT stock_qty, reserved_qty, roll_tracked FROM wh_materials",
            count_of(trim), count_of(trim))
ck(a[0] and b[0], "both movements are accepted", f"{a} {b}")
ck(ledger(trim) == (90, 0, 90), "header == ledger == 90", str(ledger(trim)))

# ------------------------------------------------------------------ WH-04
def fg(size):
    return q("SELECT packed_qty, shipped_qty FROM wh_fg WHERE order_id=? AND size=?", ORDER, size)


def fg_ships(size):
    return q("SELECT COUNT(*) AS n FROM wh_movements WHERE type='fg_ship' AND fg_id="
             "(SELECT id FROM wh_fg WHERE order_id=? AND size=?)", ORDER, size)["n"]


head("one shipment dispatched twice at once leaves finished goods once")
assert svc.fg_move(ORDER, "RS", "Blue", "M", 100, "pack", U)[0]
sid = shp.create_shipment({"order_id": ORDER, "destination": "Test port", "status": "packed"}, U)
assert shp.add_carton(sid, {"style": "RS", "colour": "Blue", "size": "M",
                            "qty_per_carton": 10, "cartons": 4}, U)[0]


def dispatch():
    return shp.update_shipment(sid, {"status": "dispatched"}, U)


a, b = race(shp, "SELECT status,incoterm,mode", dispatch, dispatch)
ck(a[0] and b[0], "both saves are accepted", f"{a} {b}")
ck(fg("M")["shipped_qty"] == 40 and fg_ships("M") == 1, "40 pieces left, in one movement",
   f"{fg('M')} x{fg_ships('M')}")

head("a cancel racing the dispatch leaves the departure on record, and FG once")
sid = shp.create_shipment({"order_id": ORDER, "destination": "Test port", "status": "packed"}, U)
assert shp.add_carton(sid, {"style": "RS", "colour": "Blue", "size": "M",
                            "qty_per_carton": 10, "cartons": 2}, U)[0]
a, b = race(shp, "SELECT status,incoterm,mode", dispatch,
            lambda: shp.update_shipment(sid, {"status": "cancelled"}, U))
s = q("SELECT status, dispatched_at FROM shp_shipments WHERE id=?", sid)
ck(a[0] and b[0] and s["status"] == "cancelled" and bool(s["dispatched_at"]),
   "dispatched first, then cancelled, stamp kept", f"{a} {b} {s}")
ck(fg("M")["shipped_qty"] == 60 and fg_ships("M") == 2, "its 20 pieces left once", str(fg("M")))

head("two ships of the last packed pieces: only one goes")
assert svc.fg_move(ORDER, "RS", "Blue", "L", 30, "pack", U)[0]
a, b = race(svc, "SELECT packed_qty, shipped_qty FROM wh_fg",
            lambda: svc.fg_move(ORDER, "RS", "Blue", "L", 30, "ship", U),
            lambda: svc.fg_move(ORDER, "RS", "Blue", "L", 30, "ship", U))
ck(sorted([a, b]) == [(False, "fg_would_go_negative"), (True, "ship")],
   "one ships, the other is refused", f"{a} {b}")
ck(fg("L")["shipped_qty"] == 30, "never more shipped than packed", str(fg("L")))

print()
if FAILS:
    print("FAILURES:")
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print("ALL GREEN")
