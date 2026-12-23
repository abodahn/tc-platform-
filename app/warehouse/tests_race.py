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

APP = create_app()
from app.db import get_db, init_db                         # noqa: E402
if PG:
    init_db()                          # create_app() leaves this to the first request on PostgreSQL
from app.approvals import services as psvc                 # noqa: E402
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

# ------------------------------------------------------------------ WH-RECV-RACE
# Through the real /warehouse/receive route: outside an app context every request has
# its own connection, as two users' requests do.
def person(role, lang="en"):
    name = "race_%s_%s_%s" % (role, lang, TAG)
    uid = ins("INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
              "lang_pref, created_at) VALUES (?,'x',?,?,1,?,?,'2026-01-01')",
              name, name, role, name + "@example.test", lang)

    def post(mid, ref, **form):
        cl = APP.test_client()
        with cl.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = uid, 0, "tok"
        r = cl.post("/warehouse/receive", data=dict(form, material_id=mid, grn_ref=ref, _csrf="tok"))
        with cl.session_transaction() as s:
            return r.status_code, [m for _, m in s.pop("_flashes", [])]
    return post


def order(mid, qty, price=3):
    """An issued purchase order with one line for this material."""
    n = q("SELECT COUNT(*) AS n FROM pr_requests")["n"]
    ref = "PO-RACE-%s-%d" % (TAG, n)
    pid = ins("INSERT INTO pr_requests (pr_no, po_no, title, status, currency, vendor, created_at) VALUES "
              "(?,?,'race','po_issued','EGP','Race Supplier','2026-12-01 08:00:00')", "PR" + ref[2:], ref)
    ins("INSERT INTO pr_items (pr_id, item, qty, unit_price) VALUES (?,?,?,?)", pid,
        q("SELECT code FROM wh_materials WHERE id=?", mid)["code"], qty, price)
    return pid, ref


def booked(pid, mid):
    """(stock, received on the order, in quarantine, receipts)"""
    return (ledger(mid)[0], q("SELECT received_qty AS n FROM pr_items WHERE pr_id=?", pid)["n"] or 0,
            q("SELECT COALESCE(SUM(qty),0) AS n FROM pr_grn_quarantine WHERE pr_id=?", pid)["n"],
            q("SELECT COUNT(*) AS n FROM pr_grn WHERE pr_id=?", pid)["n"])


keeper, keeper_ar = person("storekeeper"), person("storekeeper", "ar")
READ = "SELECT id, item, qty, received_qty, vendor FROM pr_items"        # the route's own look at the order
INSIDE = "SELECT * FROM pr_items WHERE pr_id=?"                          # receive_items, holding the request

for title, module, marker in (("both had read the order", svc, READ),
                              ("one is already booking", psvc, INSIDE)):
    head("one PO line received by two people at once - " + title)
    trim = material("PO%d" % len(marker))
    pid, ref = order(trim, 10)
    a, b = race(module, marker, lambda: keeper(trim, ref, qty="10"), lambda: keeper(trim, ref, qty="7"))
    ck(booked(pid, trim) == (10, 10, 7, 2), "stock 10, received 10, quarantine 7, two receipts",
       f"{booked(pid, trim)} {a} {b}")
    ck(ledger(trim)[2] == 10, "the stock ledger agrees", str(ledger(trim)))
    ck(q("SELECT avg_cost AS n FROM wh_materials WHERE id=?", trim)["n"] == 3,
       "booked at the order's price though the storekeeper typed none")

head("rolls: the second delivery is cut to what the first one left")
fab = material("POFAB", 1)
pid, ref = order(fab, 100)
lots = lambda n: {"length_m": ["40", "20"], "shade_lot": ["L%d" % n, "M%d" % n],            # noqa: E731
                  "supplier_lot": ["S", "S"], "bin": ["B1", "B2"], "roll_no": ["", ""], "width_cm": ["", ""]}
a, b = race(svc, READ, lambda: keeper(fab, ref, **lots(1)), lambda: keeper(fab, ref, **lots(2)))
ck(ledger(fab) == (100, 100, 100) and booked(pid, fab) == (100, 100, 20, 2),
   "100 in stock on rolls, 20 in quarantine", f"{ledger(fab)} {booked(pid, fab)} {a} {b}")
ck(q("SELECT COUNT(*) AS n FROM wh_rolls WHERE material_id=? AND bin='B1' AND shade_lot LIKE 'L%' "
     "AND length_m=40 AND grn_ref=?", fab, ref)["n"] == 2
   and q("SELECT COUNT(*) AS n FROM wh_rolls WHERE material_id=?", fab)["n"] == 3,
   "shade lot, bin and reference are kept, and no empty roll is made")

head("two orders for one material at once: both are booked")
trim = material("POTWO")
(p1, r1), (p2, r2) = order(trim, 10), order(trim, 5)
a, b = race(psvc, "UPDATE wh_materials SET code=code", lambda: keeper(trim, r1, qty="10"),
            lambda: keeper(trim, r2, qty="5"))
ck(booked(p1, trim) == (15, 10, 0, 1) and booked(p2, trim) == (15, 5, 0, 1), "10 + 5 in stock", f"{a} {b}")

head("the order is cancelled while the goods are being received: nothing is booked")
for code, who, words in (("POCAN", keeper, "Nothing was booked"), ("POCANAR", keeper_ar, "\u0644\u0645 \u064a\u062a\u0645")):
    trim = material(code)
    pid, ref = order(trim, 10)
    a, _ = race(svc, READ, lambda: who(trim, ref, qty="10"),
                lambda: ins("UPDATE pr_requests SET status='cancelled' WHERE id=?", pid))
    ck(booked(pid, trim) == (0, 0, 0, 0), "no stock, no receipt", f"{booked(pid, trim)}")
    ck(len(a[1]) == 1 and a[1][0].startswith(words), "and the person is told so, in their language",
       ascii(a[1]))

head("the order stays locked by somebody else: the person is told, nothing is booked")
trim = material("POLOCK")
pid, ref = order(trim, 10)
holder = get_db()
holder.execute("UPDATE pr_requests SET paid_amount=paid_amount WHERE id=?", (pid,))
try:
    a = keeper(trim, ref, qty="10")
finally:
    holder.rollback()
    holder.close()
ck(a[0] == 302 and len(a[1]) == 1 and "somebody else is updating" in a[1][0]
   and booked(pid, trim) == (0, 0, 0, 0), "refused with the reason", f"{a} {booked(pid, trim)}")
a = keeper(trim, ref, qty="10")
ck(booked(pid, trim) == (10, 10, 0, 1), "and it goes through a moment later", f"{a} {booked(pid, trim)}")

head("a delivery after an over-delivery bought within tolerance")
trim = material("POTOL")
pid, ref = order(trim, 100)
keeper(trim, ref, qty="105")
psvc.resolve_quarantine(q("SELECT id FROM pr_grn_quarantine WHERE pr_id=?", pid)["id"], "accept_tolerance", U)
a = keeper(trim, ref, qty="2")
ck(booked(pid, trim) == (105, 105, 7, 2), "105 stay received, only the 2 new ones go to quarantine",
   f"{a} {booked(pid, trim)}")

head("the receipt fails half-way: no stock without a receipt, no receipt without stock")
trim = material("POERR")
pid, ref = order(trim, 10)
real = psvc._record_grn


def broken(*args, **kw):
    raise RuntimeError("receipt failed")


psvc._record_grn = broken
try:
    a = keeper(trim, ref, qty="10")
finally:
    psvc._record_grn = real
ck(a[0] == 500 and booked(pid, trim) == (0, 0, 0, 0), "a crash in the receipt books nothing",
   f"{a} {booked(pid, trim)}")

if PG:       # only there does one swallowed error undo the statements before it
    from app import security
    trim = material("POROLE")
    pid, ref = order(trim, 10)

    def stale(*args, **kw):            # the role cache expires after the receipt is written ...
        out = real(*args, **kw)
        security._ROLES_AT = 0
        return out

    holder = get_db()                  # ... and its refresh fails: a deploy is altering the table
    holder.execute("LOCK TABLE custom_roles IN ACCESS EXCLUSIVE MODE")
    security._ROLES_TTL = 3600         # until then the cached roles serve
    psvc._record_grn = stale
    try:
        a = keeper(trim, ref, qty="10")
    finally:
        psvc._record_grn, security._ROLES_TTL = real, 20.0
        holder.rollback()
        holder.close()
        security.refresh_db_roles()
    ck(booked(pid, trim) == (0, 0, 0, 0) and a[1][0].startswith("Nothing was booked"),
       "a receipt the database already undid books no stock", f"{a} {booked(pid, trim)}")

fab = material("PODUP", 1)
pid, ref = order(fab, 100)
assert svc.receive_rolls(fab, {}, [{"length_m": 1, "roll_no": "DUP" + TAG}], U)[0]
mails, real = [], psvc._email_targets
psvc._email_targets = lambda conn, targets, title, *rest, **kw: mails.append(title)
try:
    a = keeper(fab, ref, length_m=["50", "50"], roll_no=["", "DUP" + TAG])
    ck(booked(pid, fab) == (1, 0, 0, 0) and "duplicate_roll_no (row 2)" in a[1][0],
       "a duplicate roll number books neither roll nor receipt", f"{a} {booked(pid, fab)}")
    ck(mails == [], "and nobody is emailed that the goods arrived", str(mails))
    keeper(fab, ref, length_m=["50", "60"], roll_no=["", ""])
    ck(booked(pid, fab) == (101, 100, 10, 1) and len(mails) >= 1,
       "the corrected form books both sides and the emails go", f"{booked(pid, fab)} {mails}")
finally:
    psvc._email_targets = real

print()
if FAILS:
    print("FAILURES:")
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print("ALL GREEN")
