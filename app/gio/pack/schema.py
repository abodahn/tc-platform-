"""
Garments IO / pack — finishing & shipping tables. Additive only; demo rows only
off production and only while the lane's tables are empty.

  gio_pack_breakdown     ordered qty per order x colour x size (+ optional SKU/EAN);
                         ord_orders holds only a total qty, so the size grid lives here
  gio_pack_cartons       one row per PHYSICAL carton (barcode CTN-<order>-0001);
                         status planned -> packing -> closed -> shipped, or void
  gio_pack_carton_items  what goes in a carton, per size: planned vs packed
  gio_pack_events        append-only piece ledger (who packed what, when) — the
                         idempotency key (client_uid) of a scan lives here
"""
from app.gio import core

SCHEMA = """
CREATE TABLE IF NOT EXISTS gio_pack_breakdown (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    color TEXT NOT NULL,
    size TEXT NOT NULL,
    qty INTEGER NOT NULL DEFAULT 0,
    sku TEXT,                              -- SKU / EAN printed on the piece tag (optional)
    updated_by TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_pack_bd ON gio_pack_breakdown(order_id, color, size);

CREATE TABLE IF NOT EXISTS gio_pack_cartons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    carton_no INTEGER NOT NULL,            -- sequential per order, never reused
    barcode TEXT NOT NULL,
    color TEXT,
    pack_mode TEXT DEFAULT 'solid',        -- solid | assorted
    plan_json TEXT,                        -- {"size": qty, ...} as planned
    pcs_planned INTEGER DEFAULT 0,
    status TEXT DEFAULT 'planned',         -- planned | packing | closed | shipped | void
    gross_kg REAL, net_kg REAL,
    length_cm REAL, width_cm REAL, height_cm REAL,
    short_reason TEXT,                     -- closed with fewer pieces than planned: why
    shipment_id INTEGER,                   -- shp_shipments.id once sent to shipping
    push_token TEXT,                       -- claim while a send-to-shipping runs (no double push)
    fg_posted INTEGER DEFAULT 0,           -- finished goods 'pack' movement done
    fg_shipped INTEGER DEFAULT 0,          -- assorted carton shipped out of finished goods
    created_by TEXT, created_at TEXT,
    opened_at TEXT,
    closed_by TEXT, closed_at TEXT,
    reopened_by TEXT, reopened_at TEXT,
    voided_by TEXT, voided_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_pack_ctn_bc ON gio_pack_cartons(barcode);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_pack_ctn_no ON gio_pack_cartons(order_id, carton_no);
CREATE INDEX IF NOT EXISTS ix_gio_pack_ctn_status ON gio_pack_cartons(status);

CREATE TABLE IF NOT EXISTS gio_pack_carton_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    carton_id INTEGER NOT NULL,
    size TEXT NOT NULL,
    color TEXT,
    qty_planned INTEGER NOT NULL DEFAULT 0,
    qty_packed INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_pack_item ON gio_pack_carton_items(carton_id, size);

CREATE TABLE IF NOT EXISTS gio_pack_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    carton_id INTEGER NOT NULL,
    item_id INTEGER,
    size TEXT,
    delta INTEGER NOT NULL DEFAULT 1,      -- +1 packed, -1 taken out (before close)
    code TEXT,                             -- what was scanned (blank for a +1 tap)
    client_uid TEXT,
    created_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gio_pack_ev_uid ON gio_pack_events(client_uid);
CREATE INDEX IF NOT EXISTS ix_gio_pack_ev_ctn ON gio_pack_events(carton_id);
"""


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    for col in ("fg_shipped INTEGER DEFAULT 0",):      # added after the first build
        try:
            conn.execute("ALTER TABLE gio_pack_cartons ADD COLUMN " + col)
            conn.commit()
        except Exception:
            conn.rollback()
    if core.demo_allowed():
        try:
            _seed(conn)
            conn.commit()
        except Exception:
            conn.rollback()


def _seed(conn):
    """Two demo orders (only orders the orders module itself seeded): a size grid,
    a carton plan, some cartons packed and closed — so every pack screen shows data."""
    if conn.execute("SELECT COUNT(*) AS c FROM gio_pack_breakdown").fetchone()["c"]:
        return
    if conn.execute("SELECT COUNT(*) AS c FROM gio_pack_cartons").fetchone()["c"]:
        return
    from app.gio.pack import services as svc
    orders = conn.execute("SELECT id FROM ord_orders WHERE created_by='seed' ORDER BY id LIMIT 3").fetchall()
    if not orders:
        return
    user = {"username": "seed"}
    plans = [
        # (order index, colour, "size\tqty" grid, mode, pcs per carton, ratio, closed cartons)
        (0, "Indigo", "30\t300\n32\t400\n34\t300", "solid", 50, "", 5),
        (2, "Indigo", "30\t60\n32\t120\n34\t120\n36\t60", "assorted", 0, "30:2,32:4,34:4,36:2", 10),
    ]
    for idx, color, grid, mode, ppc, ratio, n_closed in plans:
        if idx >= len(orders):
            continue
        oid = orders[idx]["id"]
        ok, _ = svc.save_breakdown(conn, oid, color, grid, user)
        if not ok:
            continue
        if not svc.create_plan(conn, oid, color, mode, ppc, ratio, (58, 38, 30), user)[0]:
            continue
        cartons = conn.execute("SELECT id FROM gio_pack_cartons WHERE order_id=? ORDER BY carton_no",
                               (oid,)).fetchall()
        for k, c in enumerate(cartons[:n_closed + 1]):
            items = conn.execute("SELECT size, qty_planned FROM gio_pack_carton_items WHERE carton_id=?",
                                 (c["id"],)).fetchall()
            for it in items:
                want = it["qty_planned"] if k < n_closed else max(1, it["qty_planned"] // 2)
                for n in range(want):
                    svc.pack_piece(conn, c["id"], size=it["size"], delta=1,
                                   client_uid="seed-%d-%s-%d" % (c["id"], it["size"], n), user=user)
            if k < n_closed:
                svc.close_carton(conn, c["id"], 14.5, 13.2, "", user)
