"""
Garments IO / pack — finishing & shipping: size grid, carton plan, packing station,
auto packing list, send-to-shipping, ready-to-ship board, end-to-end trace.

Rules
  * services take the caller's conn and never commit, EXCEPT send_to_shipping(),
    which must commit before it calls the shipping / warehouse services (they open
    their own connections, and SQLite would deadlock on our open write);
  * writes return (ok, i18n_key[, payload]);
  * piece counting is one guarded UPDATE (qty_packed + 1 <= qty_planned), so two
    packers on one carton can never over-pack it;
  * a carton is never deleted: void (unpacked plans) or reopen (gio_manage).
"""
import io
import json
import re
import secrets
from datetime import date, datetime, timezone

from app.gio import core

MODES = ("solid", "assorted")
STATUSES = ("planned", "packing", "closed", "shipped", "void")
LIVE = ("planned", "packing", "closed", "shipped")          # everything but void
DONE = ("closed", "shipped")
MAX_LINES = 80              # sizes in one paste
MAX_CARTONS = 3000          # cartons in one plan
MAX_PPC = 1000              # pieces per carton
MAX_KG = 500.0
MAX_CM = 300.0
OPEN_HOURS = 4              # a carton open longer than this shows in /my-work + bell
SHIP_SOON_DAYS = 3
SHIPPED_STATUS = ("dispatched", "delivered")
LOCKED_SHIPMENT = ("dispatched", "delivered", "cancelled")
_LETTER = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "2XL", "3XL", "4XL", "5XL"]


# ------------------------------------------------------------------ helpers
def size_key(s):
    """Natural size order: numbers (28 < 30 < 32/34) first, then XS..5XL, then the rest."""
    t = str(s or "").strip().upper()
    m = re.match(r"^(\d+(?:\.\d+)?)", t)
    if m:
        return (0, float(m.group(1)), t)
    if t in _LETTER:
        return (1, _LETTER.index(t), t)
    return (2, 0, t)


def _k(v):
    """Match key for colour / size across modules (typed by different people)."""
    return " ".join(str(v or "").split()).upper()


def _order(conn, order_id):
    oid = core.as_id(order_id)
    if not oid:
        return None
    r = conn.execute("SELECT id, order_no, buyer, po_no, style_ref, style_name, qty, ship_date, status "
                     "FROM ord_orders WHERE id=?", (oid,)).fetchone()
    return dict(r) if r else None


def _barcode_part(order_no, order_id):
    s = re.sub(r"[^A-Z0-9-]+", "", str(order_no or "").upper()).strip("-")
    return s[:24] or "O%d" % order_id


def _hours_since(ts):
    try:
        t = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return 0.0
    return (datetime.now(timezone.utc) - t).total_seconds() / 3600.0


def _today():
    return date.fromisoformat(core.work_date())


def _days_to(ship_date):
    try:
        return (date.fromisoformat(str(ship_date)[:10]) - _today()).days
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------ size breakdown
def parse_grid(text):
    """Excel paste -> [(size, qty, sku)], [bad line numbers].
    One size per line: "size<TAB>qty[<TAB>SKU/EAN]" (comma / semicolon also work).
    A header line ("Size  Qty") is skipped; blank lines are ignored."""
    rows, bad, seen = [], [], set()
    for n, raw in enumerate(str(text or "").splitlines()[:MAX_LINES + 20], 1):
        line = raw.strip()
        if not line:
            continue
        # an Excel paste is tab-separated, and its numbers may carry a thousands comma
        # ("1,200"): only split on ; or , when there is no tab
        sep = r"\t" if "\t" in line else r";|,"
        parts = [p.strip() for p in re.split(sep, line)]
        if len(parts) == 1:
            parts = line.split()
        parts = [p for p in parts if p != ""]
        if len(parts) < 2:
            bad.append(n)
            continue
        size = core.clean(parts[0], 20)
        q = parts[1].replace(" ", "").replace(",", "") if sep == r"\t" else parts[1].replace(" ", "")
        # whole pieces only: "1.200" or "12.7" is refused, never truncated to 1 / 12
        qty = core.as_int(q, 0, core.MAX_QTY) if re.match(r"^\d+(\.0+)?$", q) else None
        if qty is None:
            if not rows and not bad and not re.search(r"\d", parts[1]):
                continue                               # a header row ("Size  Qty")
            bad.append(n)
            continue
        if _k(size) in seen:
            bad.append(n)
            continue
        seen.add(_k(size))
        rows.append((size, qty, core.clean(parts[2], 40) if len(parts) > 2 else ""))
    if len(rows) > MAX_LINES:
        bad.append(MAX_LINES + 1)
    return rows, bad


def _planned_by_size(conn, order_id, color):
    out = {}
    for r in conn.execute(
            "SELECT i.size, SUM(i.qty_planned) AS q FROM gio_pack_carton_items i "
            "JOIN gio_pack_cartons c ON c.id=i.carton_id "
            "WHERE c.order_id=? AND UPPER(c.color)=? AND c.status<>'void' GROUP BY i.size",
            (order_id, _k(color))).fetchall():
        out[_k(r["size"])] = int(r["q"] or 0)
    return out


def save_breakdown(conn, order_id, color, text, user):
    """Replace one colour's size grid with the pasted one. A size left out goes to 0;
    a size may not drop below what is already planned into cartons."""
    o = _order(conn, order_id)
    if not o:
        return False, "gio.pack.err.no_order"
    color = " ".join(core.clean(color, 40).split())
    if not color:
        return False, "gio.pack.err.color"
    rows, bad = parse_grid(text)
    if bad or not rows:
        return False, "gio.pack.err.grid"
    planned = _planned_by_size(conn, o["id"], color)
    new = {_k(s): q for s, q, _ in rows}
    for sk, q in planned.items():
        if new.get(sk, 0) < q:
            return False, "gio.pack.err.below_planned"
    uname = (user or {}).get("username")
    now = core.now_utc()
    existing = {_k(r["size"]): r for r in conn.execute(
        "SELECT id, size, color FROM gio_pack_breakdown WHERE order_id=? AND UPPER(color)=? ORDER BY id",
        (o["id"], _k(color))).fetchall()}
    if existing:                         # "indigo" re-pasted keeps the colour as first written ("Indigo")
        color = next(iter(existing.values()))["color"]
    for size, qty, sku in rows:
        r = existing.pop(_k(size), None)
        if r:
            conn.execute("UPDATE gio_pack_breakdown SET qty=?, sku=?, updated_by=?, updated_at=? WHERE id=?",
                         (qty, sku or None, uname, now, r["id"]))
        else:
            conn.execute("INSERT INTO gio_pack_breakdown (order_id, color, size, qty, sku, updated_by, updated_at) "
                         "VALUES (?,?,?,?,?,?,?)", (o["id"], color, size, qty, sku or None, uname, now))
    for r in existing.values():          # left out of the paste -> 0 (kept, never deleted)
        conn.execute("UPDATE gio_pack_breakdown SET qty=0, updated_by=?, updated_at=? WHERE id=?",
                     (uname, now, r["id"]))
    return True, "gio.pack.msg.grid_saved"


def grid_rows(conn, order_id, color=None):
    q = "SELECT color, size, qty, sku FROM gio_pack_breakdown WHERE order_id=?"
    args = [core.as_id(order_id) or 0]
    if color:
        q += " AND UPPER(color)=?"
        args.append(_k(color))
    rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    rows.sort(key=lambda r: (_k(r["color"]), size_key(r["size"])))
    return rows


def grid_text(conn, order_id, color):
    return "\n".join("%s\t%d%s" % (r["size"], r["qty"], ("\t" + r["sku"]) if r.get("sku") else "")
                     for r in grid_rows(conn, order_id, color) if r["qty"] > 0)


def colors(conn, order_id):
    seen, out = set(), []
    for r in grid_rows(conn, order_id):
        if r["qty"] > 0 and _k(r["color"]) not in seen:
            seen.add(_k(r["color"]))
            out.append(r["color"])
    return out


# ------------------------------------------------------- stage quantities
def _stage_rows(conn, order_id):
    """{(COLOR, SIZE): {cut, sewn, finished, planned, packed, shipped}} from the
    owning modules' tables (read-only)."""
    oid = order_id
    out = {}

    def add(color, size, key, qty):
        d = out.setdefault((_k(color), _k(size)), {})
        d[key] = d.get(key, 0) + int(qty or 0)

    try:
        for r in conn.execute("SELECT color, size, SUM(qty) AS q FROM mes_bundles WHERE order_id=? "
                              "AND COALESCE(status,'')<>'rejected' GROUP BY color, size", (oid,)).fetchall():
            add(r["color"], r["size"], "cut", r["q"])
    except Exception:
        conn.rollback()
    # sewn: good pieces scanned at each line's OUTPUT operation (core.output_seq, the
    # same op capture posts to MES); a colour/size with no such scans -> the MES
    # ledger (pieces that left sewing)
    scanned = set()
    try:
        ops = core.bulletin(conn, oid)
        if ops:
            seq_id = {o["seq"]: o["id"] for o in ops}
            out_op = {}
            for r in conn.execute(
                    "SELECT s.line_id, s.op_id, b.color, b.size, SUM(s.qty) AS q FROM gio_scans s "
                    "JOIN mes_bundles b ON b.id=s.bundle_id WHERE s.order_id=? AND s.voided=0 "
                    "AND COALESCE(s.result,'good')='good' GROUP BY s.line_id, s.op_id, b.color, b.size",
                    (oid,)).fetchall():
                lid = r["line_id"]
                if lid not in out_op:
                    out_op[lid] = seq_id.get(core.output_seq(conn, lid, ops))
                if r["op_id"] == out_op[lid]:
                    add(r["color"], r["size"], "sewn", r["q"])
                    scanned.add((_k(r["color"]), _k(r["size"])))
    except Exception:
        conn.rollback()
    try:
        for r in conn.execute(
                "SELECT b.color, b.size, SUM(m.qty) AS q FROM mes_bundle_moves m "
                "JOIN mes_bundles b ON b.id=m.bundle_id WHERE b.order_id=? AND m.from_section='sewing' "
                "AND COALESCE(b.status,'')<>'rejected' GROUP BY b.color, b.size", (oid,)).fetchall():
            if (_k(r["color"]), _k(r["size"])) not in scanned:
                add(r["color"], r["size"], "sewn", r["q"])
        for r in conn.execute(
                "SELECT b.color, b.size, SUM(m.qty) AS q FROM mes_bundle_moves m "
                "JOIN mes_bundles b ON b.id=m.bundle_id WHERE b.order_id=? AND COALESCE(b.status,'')<>'rejected' "
                "AND (m.to_section='packing' OR (m.to_section='dispatch' AND m.from_section<>'packing')) "
                "GROUP BY b.color, b.size", (oid,)).fetchall():
            add(r["color"], r["size"], "finished", r["q"])
    except Exception:
        conn.rollback()
    for r in conn.execute(
            "SELECT c.color, i.size, c.status, s.status AS sstatus, SUM(i.qty_planned) AS qp, "
            "SUM(i.qty_packed) AS qk FROM gio_pack_carton_items i JOIN gio_pack_cartons c ON c.id=i.carton_id "
            "LEFT JOIN shp_shipments s ON s.id=c.shipment_id WHERE c.order_id=? AND c.status<>'void' "
            "GROUP BY c.color, i.size, c.status, s.status", (oid,)).fetchall():
        add(r["color"], r["size"], "planned", r["qp"])
        add(r["color"], r["size"], "packed", r["qk"])
        if r["status"] in DONE and r["sstatus"] in SHIPPED_STATUS:
            add(r["color"], r["size"], "shipped", r["qk"])
    return out


STAGES = ("ordered", "cut", "sewn", "finished", "planned", "packed", "shipped")


def breakdown(conn, order_id):
    """The order's colour x size grid with every stage next to the ordered qty."""
    o = _order(conn, order_id)
    if not o:
        return None
    stages = _stage_rows(conn, o["id"])
    names = {}
    for r in grid_rows(conn, o["id"]):
        names[(_k(r["color"]), _k(r["size"]))] = (r["color"], r["size"])
        stages.setdefault((_k(r["color"]), _k(r["size"])), {})["ordered"] = r["qty"]
    groups = {}
    for (ck, sk), d in stages.items():
        c, s = names.get((ck, sk), (ck.title() if ck else "—", sk or "—"))
        g = groups.setdefault(ck, {"color": c, "rows": []})
        row = {"size": s}
        for st in STAGES:
            row[st] = d.get(st, 0)
        row["to_pack"] = max(0, row["ordered"] - row["packed"])
        if any(row[st] for st in STAGES):
            g["rows"].append(row)
    out = []
    for g in groups.values():
        if not g["rows"]:
            continue
        g["rows"].sort(key=lambda r: size_key(r["size"]))
        g["total"] = {st: sum(r[st] for r in g["rows"]) for st in STAGES + ("to_pack",)}
        out.append(g)
    out.sort(key=lambda g: _k(g["color"]))
    total = {st: sum(g["total"][st] for g in out) for st in STAGES + ("to_pack",)}
    ctn = conn.execute(
        "SELECT status, COUNT(*) AS n FROM gio_pack_cartons WHERE order_id=? GROUP BY status",
        (o["id"],)).fetchall()
    cartons = {r["status"]: r["n"] for r in ctn}
    return {"order": o, "groups": out, "total": total,
            "order_qty": int(o.get("qty") or 0),
            "cartons": cartons,
            "cartons_live": sum(v for k, v in cartons.items() if k != "void"),
            "cartons_done": sum(cartons.get(k, 0) for k in DONE)}


# -------------------------------------------------------------- carton plan
def parse_ratio(text):
    """'30:2, 32:4, 34:4' -> [("30", 2), ("32", 4), ("34", 4)] or None."""
    out, seen = [], set()
    for part in re.split(r"[,;\n]+", str(text or "")):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(.+?)\s*[:=x×*]\s*(\d+)$", part)
        if not m:
            return None
        size, n = core.clean(m.group(1), 20), core.as_int(m.group(2), 1, MAX_PPC)
        if not size or n is None or _k(size) in seen:
            return None
        seen.add(_k(size))
        out.append((size, n))
    if not out or sum(n for _, n in out) > MAX_PPC:
        return None
    return out


def plan_preview(conn, order_id, color, mode, ppc, ratio_text):
    """Compute (not save) the cartons for what is still unplanned of one colour.
    Returns {ok, error, cartons:[{contents:[(size,qty)], pcs}], full, partial, pcs, left:{size:qty}}."""
    o = _order(conn, order_id)
    if not o:
        return {"ok": False, "error": "gio.pack.err.no_order"}
    grid = [r for r in grid_rows(conn, o["id"], color) if r["qty"] > 0] if color else []
    if not grid:
        return {"ok": False, "error": "gio.pack.err.no_grid"}
    planned = _planned_by_size(conn, o["id"], color)
    remain = [(r["size"], max(0, r["qty"] - planned.get(_k(r["size"]), 0))) for r in grid]
    if mode not in MODES:
        return {"ok": False, "error": "gio.pack.err.mode"}
    cartons, left = [], {}
    if mode == "solid":
        if not ppc or ppc < 1 or ppc > MAX_PPC:
            return {"ok": False, "error": "gio.pack.err.ppc"}
        for size, r in remain:
            full, rest = divmod(r, ppc)
            cartons += [{"contents": [(size, ppc)], "pcs": ppc, "partial": False} for _ in range(full)]
            if rest:
                cartons.append({"contents": [(size, rest)], "pcs": rest, "partial": True})
    else:
        ratio = parse_ratio(ratio_text)
        if not ratio:
            return {"ok": False, "error": "gio.pack.err.ratio"}
        rem = {_k(s): q for s, q in remain}
        names = {_k(s): s for s, _ in remain}
        if any(_k(s) not in rem for s, _ in ratio):
            return {"ok": False, "error": "gio.pack.err.ratio_size"}
        sets = min(rem[_k(s)] // n for s, n in ratio)
        cap = sum(n for _, n in ratio)
        contents = [(names[_k(s)], n) for s, n in ratio]
        cartons += [{"contents": list(contents), "pcs": cap, "partial": False} for _ in range(sets)]
        for s, n in ratio:
            rem[_k(s)] -= sets * n
        # leftovers of the ratio sizes: filled into mixed partial cartons, size by size
        cur, cur_n = [], 0
        for s, _ in ratio:
            q = rem[_k(s)]
            while q > 0:
                take = min(q, cap - cur_n)
                cur.append((names[_k(s)], take))
                cur_n += take
                q -= take
                rem[_k(s)] = q
                if cur_n == cap:
                    cartons.append({"contents": cur, "pcs": cur_n, "partial": False})
                    cur, cur_n = [], 0
        if cur:
            cartons.append({"contents": cur, "pcs": cur_n, "partial": True})
        left = {names[k]: v for k, v in rem.items() if v > 0}
    if len(cartons) > MAX_CARTONS:
        return {"ok": False, "error": "gio.pack.err.too_many"}
    if not cartons:
        return {"ok": False, "error": "gio.pack.err.nothing_left"}
    ranges = []
    for i, c in enumerate(cartons, 1):
        sig = " ".join("%s:%d" % sq for sq in c["contents"])
        if ranges and ranges[-1]["sig"] == sig:
            ranges[-1]["last"] = i
        else:
            ranges.append({"first": i, "last": i, "sig": sig, "pcs": c["pcs"], "partial": c["partial"]})
    return {"ok": True, "error": None, "cartons": cartons, "ranges": ranges, "color": grid[0]["color"],
            "full": sum(1 for c in cartons if not c["partial"]),
            "partial": sum(1 for c in cartons if c["partial"]),
            "pcs": sum(c["pcs"] for c in cartons), "left": left,
            "remain": [(s, q) for s, q in remain]}


def create_plan(conn, order_id, color, mode, ppc, ratio_text, dims, user):
    """Create the planned cartons + their contents. Returns (ok, key, n_cartons)."""
    p = plan_preview(conn, order_id, color, mode, ppc, ratio_text)
    if not p["ok"]:
        return False, p["error"], 0
    o = _order(conn, order_id)
    dims = tuple(dims or (None, None, None))
    nxt = conn.execute("SELECT COALESCE(MAX(carton_no),0) AS n FROM gio_pack_cartons WHERE order_id=?",
                       (o["id"],)).fetchone()["n"] + 1
    part = _barcode_part(o["order_no"], o["id"])
    now, uname = core.now_utc(), (user or {}).get("username")
    for i, c in enumerate(p["cartons"]):
        no = nxt + i
        bc = "CTN-%s-%04d" % (part, no)
        if conn.execute("SELECT 1 FROM gio_pack_cartons WHERE barcode=?", (bc,)).fetchone():
            bc = "CTN-O%d-%04d" % (o["id"], no)      # two orders share a cleaned order no
        plan = {s: q for s, q in c["contents"]}
        cur = conn.execute(
            "INSERT INTO gio_pack_cartons (order_id, carton_no, barcode, color, pack_mode, plan_json, pcs_planned, "
            "status, length_cm, width_cm, height_cm, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (o["id"], no, bc, p["color"], mode, json.dumps(plan), c["pcs"], "planned",
             dims[0], dims[1], dims[2], uname, now))
        cid = cur.lastrowid
        for s, q in c["contents"]:
            conn.execute("INSERT INTO gio_pack_carton_items (carton_id, size, color, qty_planned, qty_packed) "
                         "VALUES (?,?,?,?,0)", (cid, s, p["color"], q))
    return True, "gio.pack.msg.planned", len(p["cartons"])


def void_planned(conn, order_id, color, user):
    """Void the cartons of a colour that are still planned with nothing packed
    (a wrong plan). Kept, flagged — the numbers are not reused."""
    o = _order(conn, order_id)
    if not o:
        return False, "gio.pack.err.no_order", 0
    q = ("SELECT c.id FROM gio_pack_cartons c WHERE c.order_id=? AND c.status='planned' "
         "AND NOT EXISTS (SELECT 1 FROM gio_pack_carton_items i WHERE i.carton_id=c.id AND i.qty_packed>0)")
    args = [o["id"]]
    if color:
        q += " AND UPPER(c.color)=?"
        args.append(_k(color))
    ids = [r["id"] for r in conn.execute(q, args).fetchall()]
    now, uname = core.now_utc(), (user or {}).get("username")
    for cid in ids:
        conn.execute("UPDATE gio_pack_cartons SET status='void', voided_by=?, voided_at=? WHERE id=? "
                     "AND status='planned'", (uname, now, cid))
    return (True, "gio.pack.msg.voided", len(ids)) if ids else (False, "gio.pack.err.nothing_to_void", 0)


# ------------------------------------------------------------------ cartons
def carton(conn, carton_id):
    cid = core.as_id(carton_id)
    if not cid:
        return None
    r = conn.execute("SELECT c.*, o.order_no, o.po_no, o.buyer, o.style_ref, o.style_name, o.ship_date "
                     "FROM gio_pack_cartons c LEFT JOIN ord_orders o ON o.id=c.order_id WHERE c.id=?",
                     (cid,)).fetchone()
    if not r:
        return None
    c = dict(r)
    items = [dict(i) for i in conn.execute(
        "SELECT id, size, color, qty_planned, qty_packed FROM gio_pack_carton_items WHERE carton_id=?",
        (cid,)).fetchall()]
    items.sort(key=lambda i: size_key(i["size"]))
    c["items"] = items
    c["pcs_packed"] = sum(i["qty_packed"] for i in items)
    c["pcs_planned"] = sum(i["qty_planned"] for i in items)
    c["complete"] = c["pcs_planned"] > 0 and c["pcs_packed"] >= c["pcs_planned"]
    # "n of N": numbers are never reused after a void, so N is the highest live number
    # (a count would print "15 / 10" once a plan was voided and redone)
    c["of"] = conn.execute("SELECT COALESCE(MAX(carton_no),0) AS n FROM gio_pack_cartons WHERE order_id=? "
                           "AND status<>'void'", (c["order_id"],)).fetchone()["n"]
    _shown_status(conn, [c])
    c["ratio"] = " ".join("%s:%d" % (i["size"], i["qty_planned"]) for i in items)
    return c


def carton_json(c):
    """What the station needs (no prices exist on a carton)."""
    if not c:
        return None
    return {"id": c["id"], "barcode": c["barcode"], "order_id": c["order_id"], "order_no": c.get("order_no"),
            "po_no": c.get("po_no"), "color": c.get("color"), "carton_no": c["carton_no"], "of": c["of"],
            "status": c["status"], "pcs_planned": c["pcs_planned"], "pcs_packed": c["pcs_packed"],
            "complete": c["complete"], "short_reason": c.get("short_reason"),
            "gross_kg": c.get("gross_kg"), "net_kg": c.get("net_kg"),
            "items": [{"size": i["size"], "planned": i["qty_planned"], "packed": i["qty_packed"]}
                      for i in c["items"]]}


def find_carton(conn, code):
    c = core.norm_code(code)
    if not c:
        return None
    r = conn.execute("SELECT id FROM gio_pack_cartons WHERE UPPER(barcode)=?", (c,)).fetchone()
    return carton(conn, r["id"]) if r else None


def order_cartons(conn, order_id, status=None):
    q = "SELECT * FROM gio_pack_cartons WHERE order_id=?"
    args = [core.as_id(order_id) or 0]
    if status:
        q += " AND status=?"
        args.append(status)
    rows = [dict(r) for r in conn.execute(q + " ORDER BY carton_no", args).fetchall()]
    if rows:
        ids = [r["id"] for r in rows]
        items = {}
        for i in conn.execute("SELECT carton_id, size, qty_planned, qty_packed FROM gio_pack_carton_items "
                              "WHERE carton_id IN (%s)" % ",".join("?" * len(ids)), ids).fetchall():
            items.setdefault(i["carton_id"], []).append(dict(i))
        for r in rows:
            its = sorted(items.get(r["id"], []), key=lambda i: size_key(i["size"]))
            r["items"] = its
            r["pcs_packed"] = sum(i["qty_packed"] for i in its)
            r["ratio"] = " ".join("%s:%d" % (i["size"], i["qty_planned"]) for i in its)
        _shown_status(conn, rows)
    return rows


def _shown_status(conn, cartons):
    """A closed carton whose shipment has left reads 'shipped' at once. Pages are GETs
    and never write; sweep() / send_to_shipping persist the status (sync_shipped)."""
    sids = sorted({c["shipment_id"] for c in cartons if c.get("status") == "closed" and c.get("shipment_id")})
    if not sids:
        return
    gone = {r["id"] for r in _q(conn, "SELECT id FROM shp_shipments WHERE id IN (%s) AND status IN ('dispatched',"
                                      "'delivered')" % ",".join("?" * len(sids)), sids)}
    for c in cartons:
        if c.get("status") == "closed" and c.get("shipment_id") in gone:
            c["status"] = "shipped"


def _resolve_size(conn, c, code):
    """A scanned piece code -> the carton item it belongs to, or an error key.
    Accepts the SKU/EAN from the size grid (same colour) or the size code itself."""
    k = core.norm_code(code)
    by_size = {_k(i["size"]).replace(" ", ""): i for i in c["items"]}
    sku = conn.execute("SELECT size FROM gio_pack_breakdown WHERE order_id=? AND UPPER(color)=? "
                       "AND UPPER(sku)=?", (c["order_id"], _k(c.get("color")), k)).fetchone()
    if sku:
        it = by_size.get(_k(sku["size"]).replace(" ", ""))
        return (it, None) if it else (None, "gio.pack.err.wrong_size")
    if k in by_size:
        return by_size[k], None
    # another size of this order (known size or another colour's SKU) -> wrong size, else unknown
    other = conn.execute("SELECT 1 FROM gio_pack_breakdown WHERE order_id=? AND (UPPER(sku)=? OR "
                         "UPPER(REPLACE(size,' ',''))=?)", (c["order_id"], k, k)).fetchone()
    return None, ("gio.pack.err.wrong_size" if other else "gio.pack.err.unknown_code")


def pack_piece(conn, carton_id, code=None, size=None, delta=1, client_uid=None, user=None):
    """+1 (or -1) one piece into a carton. Returns (ok, key, carton).
    Refuses: closed/void carton, wrong size, unknown code, over-pack, under zero.
    A repeated client_uid is answered with the current carton and changes nothing."""
    c = carton(conn, carton_id)
    if not c:
        return False, "gio.pack.err.no_carton", None
    uid = core.clean(client_uid, 64) or None
    if uid and conn.execute("SELECT 1 FROM gio_pack_events WHERE client_uid=?", (uid,)).fetchone():
        return True, "gio.pack.msg.dup", c
    if c["status"] not in ("planned", "packing"):
        return False, ("gio.pack.err.closed" if c["status"] in DONE else "gio.pack.err.void"), c
    if delta not in (1, -1):
        return False, "gio.err.bad_value", c
    if code:
        it, err = _resolve_size(conn, c, code)
        if err:
            return False, err, c
    else:
        it = next((i for i in c["items"] if _k(i["size"]) == _k(size)), None)
        if not it:
            return False, "gio.pack.err.wrong_size", c
    if delta == 1:
        cur = conn.execute("UPDATE gio_pack_carton_items SET qty_packed=qty_packed+1 "
                           "WHERE id=? AND qty_packed+1<=qty_planned", (it["id"],))
        if (cur.rowcount or 0) < 1:
            return False, "gio.pack.err.over", c
    else:
        cur = conn.execute("UPDATE gio_pack_carton_items SET qty_packed=qty_packed-1 "
                           "WHERE id=? AND qty_packed>0", (it["id"],))
        if (cur.rowcount or 0) < 1:
            return False, "gio.pack.err.under", c
    now = core.now_utc()
    try:
        conn.execute("INSERT INTO gio_pack_events (carton_id, item_id, size, delta, code, client_uid, "
                     "created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (c["id"], it["id"], it["size"], delta, core.clean(code, 60) or None, uid,
                      (user or {}).get("username"), now))
    except Exception:
        conn.rollback()                  # the same uid landed between our check and insert
        return True, "gio.pack.msg.dup", carton(conn, c["id"])
    if c["status"] == "planned":
        conn.execute("UPDATE gio_pack_cartons SET status='packing', opened_at=COALESCE(opened_at, ?) "
                     "WHERE id=? AND status='planned'", (now, c["id"]))
        c["status"] = "packing"
    # the guarded UPDATE succeeded, so the in-memory carton is right without a re-read
    it["qty_packed"] += delta
    c["pcs_packed"] += delta
    c["complete"] = c["pcs_packed"] >= c["pcs_planned"]
    return True, ("gio.pack.msg.packed" if delta == 1 else "gio.pack.msg.unpacked"), c


def close_carton(conn, carton_id, gross, net, reason, user):
    """Close a carton: complete, or short with a reason. Weights optional (gross >= net)."""
    c = carton(conn, carton_id)
    if not c:
        return False, "gio.pack.err.no_carton", None
    if c["status"] not in ("planned", "packing"):
        return False, "gio.pack.err.closed", c
    if c["pcs_packed"] <= 0:
        return False, "gio.pack.err.empty", c
    reason = core.clean(reason, 200)
    if not c["complete"] and not reason:
        return False, "gio.pack.err.short_reason", c
    if gross is not None and net is not None and gross < net:
        return False, "gio.pack.err.weight", c
    conn.execute("UPDATE gio_pack_cartons SET status='closed', gross_kg=COALESCE(?, gross_kg), "
                 "net_kg=COALESCE(?, net_kg), short_reason=?, closed_by=?, closed_at=? "
                 "WHERE id=? AND status IN ('planned','packing')",
                 (gross, net, None if c["complete"] else reason, (user or {}).get("username"),
                  core.now_utc(), c["id"]))
    return True, "gio.pack.msg.closed", carton(conn, c["id"])


def reopen_carton(conn, carton_id, user):
    """Back to packing (gio_manage). Not once it is on a shipment."""
    c = carton(conn, carton_id)
    if not c:
        return False, "gio.pack.err.no_carton"
    if c["status"] != "closed" or c.get("shipment_id"):
        return False, "gio.pack.err.cannot_reopen"
    conn.execute("UPDATE gio_pack_cartons SET status='packing', reopened_by=?, reopened_at=?, "
                 "closed_by=NULL, closed_at=NULL WHERE id=? AND status='closed' AND shipment_id IS NULL",
                 ((user or {}).get("username"), core.now_utc(), c["id"]))
    return True, "gio.pack.msg.reopened"


def open_cartons(conn, limit=30):
    rows = conn.execute(
        "SELECT c.id, c.barcode, c.carton_no, c.color, c.status, c.opened_at, c.created_at, c.pcs_planned, "
        "o.order_no, (SELECT COALESCE(SUM(qty_packed),0) FROM gio_pack_carton_items i WHERE i.carton_id=c.id) "
        "AS pcs_packed FROM gio_pack_cartons c LEFT JOIN ord_orders o ON o.id=c.order_id "
        "WHERE c.status='packing' ORDER BY c.opened_at LIMIT ?", (limit,)).fetchall()
    out = [dict(r) for r in rows]
    for r in out:
        r["hours"] = round(_hours_since(r["opened_at"] or r["created_at"]), 1)
    return out


def next_planned(conn, limit=12):
    """The next planned carton of each order shipping soonest (a one-tap start)."""
    rows = conn.execute(
        "SELECT c.id, c.barcode, c.carton_no, c.color, c.pcs_planned, o.order_no, o.ship_date "
        "FROM gio_pack_cartons c LEFT JOIN ord_orders o ON o.id=c.order_id WHERE c.status='planned' "
        "AND c.carton_no=(SELECT MIN(x.carton_no) FROM gio_pack_cartons x WHERE x.order_id=c.order_id "
        "AND x.status='planned')").fetchall()
    out = [dict(r) for r in rows]
    out.sort(key=lambda x: (x.get("ship_date") or "9999", x.get("order_no") or ""))
    return out[:limit]


# ------------------------------------------------------------- packing list
def _cbm(c):
    l, w, h = (core.as_float(c.get(k), 0, MAX_CM, 0) or 0 for k in ("length_cm", "width_cm", "height_cm"))
    return l * w * h / 1000000.0


def packing_list(conn, order_id):
    """Closed / shipped cartons grouped into ranges of identical cartons (same colour,
    same contents, same size of box), in carton-number order."""
    o = _order(conn, order_id)
    if not o:
        return None
    cartons = [c for c in order_cartons(conn, o["id"]) if c["status"] in DONE]
    sizes = sorted({i["size"] for c in cartons for i in c["items"]}, key=size_key)
    groups = []
    for c in cartons:
        packed = {i["size"]: i["qty_packed"] for i in c["items"] if i["qty_packed"] > 0}
        sig = (_k(c["color"]), tuple(sorted(packed.items())),
               c.get("length_cm"), c.get("width_cm"), c.get("height_cm"))
        g = groups[-1] if groups else None
        if g and g["sig"] == sig and g["last"] == c["carton_no"] - 1 and \
                bool(g["shipment_id"]) == bool(c.get("shipment_id")):
            g["last"] = c["carton_no"]
            g["cartons"] += 1
            g["ids"].append(c["id"])
        else:
            g = {"sig": sig, "first": c["carton_no"], "last": c["carton_no"], "cartons": 1,
                 "color": c["color"], "per": packed, "pcs_per": sum(packed.values()), "ids": [c["id"]],
                 "net": 0.0, "gross": 0.0, "n_net": 0, "n_gross": 0, "cbm": 0.0,
                 "shipment_id": c.get("shipment_id"),
                 "dims": (c.get("length_cm"), c.get("width_cm"), c.get("height_cm")),
                 "mode": c.get("pack_mode"), "short": False}
            groups.append(g)
        for k, col in (("net", "net_kg"), ("gross", "gross_kg")):
            v = core.as_float(c.get(col), 0, MAX_KG)
            if v:
                g[k] += v
                g["n_" + k] += 1
        g["cbm"] += _cbm(c)
        g["short"] = g["short"] or bool(c.get("short_reason"))
    for g in groups:
        g["range"] = str(g["first"]) if g["first"] == g["last"] else "%d-%d" % (g["first"], g["last"])
        g["pcs"] = g["pcs_per"] * g["cartons"]
        g["by_size"] = {s: g["per"].get(s, 0) * g["cartons"] for s in sizes}
        # weights are per carton on a packing list: the mean of the WEIGHED cartons of the
        # range (an unweighed carton is not 0 kg), times the cartons for the range total
        for k in ("net", "gross"):
            g[k + "_per"] = round(g[k] / g["n_" + k], 3) if g["n_" + k] else 0.0
            g[k] = round(g[k + "_per"] * g["cartons"], 2)
        g["cbm"] = round(g["cbm"], 3)
        del g["sig"]
    tot = {"cartons": sum(g["cartons"] for g in groups), "pcs": sum(g["pcs"] for g in groups),
           "net": round(sum(g["net"] for g in groups), 2), "gross": round(sum(g["gross"] for g in groups), 2),
           "cbm": round(sum(g["cbm"] for g in groups), 3),
           "by_size": {s: sum(g["by_size"][s] for g in groups) for s in sizes}}
    live = conn.execute("SELECT COUNT(*) AS n FROM gio_pack_cartons WHERE order_id=? AND status<>'void'",
                        (o["id"],)).fetchone()["n"]
    unsent = sum(1 for c in cartons if not c.get("shipment_id"))
    return {"order": o, "sizes": sizes, "groups": groups, "total": tot, "cartons_live": live,
            "unsent": unsent, "open": live - len(cartons)}


def _xl(v):
    """Typed text (colour, size, order no) must never become a spreadsheet formula."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v


def packing_list_xlsx(pl):
    """openpyxl workbook bytes of a packing list."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Packing list"
    o = pl["order"]

    def row(vals):
        ws.append([_xl(v) for v in vals])
    row(["Packing list", o.get("order_no") or ""])
    row(["Buyer PO", o.get("po_no") or "", "Style", o.get("style_ref") or o.get("style_name") or ""])
    row(["Ship date", o.get("ship_date") or ""])
    ws.append([])
    head = ["Cartons", "Colour"] + list(pl["sizes"]) + ["Pcs / carton", "No. of cartons", "Total pcs",
                                                        "N.W. (kg)", "G.W. (kg)", "CBM"]
    row(head)
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for g in pl["groups"]:
        row([g["range"], g["color"]] + [g["per"].get(s, 0) for s in pl["sizes"]] +
            [g["pcs_per"], g["cartons"], g["pcs"], g["net"], g["gross"], g["cbm"]])
    t = pl["total"]
    row(["Total", ""] + [t["by_size"][s] for s in pl["sizes"]] +
        ["", t["cartons"], t["pcs"], t["net"], t["gross"], t["cbm"]])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def order_shipments(order_id):
    """Shipments of the order a carton can still be added to (not left / cancelled)."""
    try:
        from app.shipping import services as shp
        return [s for s in shp.list_shipments(order_id=core.as_id(order_id))
                if s.get("status") not in LOCKED_SHIPMENT]
    except Exception:
        return []


def send_to_shipping(conn, order_id, shipment_id, user):
    """Push the order's closed, not-yet-sent cartons onto a shipment's packing list
    (shipping.add_carton, one line per range of identical cartons) and post the
    pieces into finished goods (warehouse.fg_move 'pack'). Never twice: cartons are
    claimed with a token first, and only cartons with no shipment are claimed.
    COMMITS (the shipping / warehouse services use their own connections).
    Returns (ok, key, {shipment_id, cartons, lines, fg_failed})."""
    o = _order(conn, order_id)
    if not o:
        return False, "gio.pack.err.no_order", {}
    try:
        from app.shipping import services as shp
    except Exception:
        return False, "gio.pack.err.no_shipping", {}
    sid = core.as_id(shipment_id) if shipment_id not in (None, "", "new") else None
    if sid:
        s = conn.execute("SELECT id, order_id, status FROM shp_shipments WHERE id=?", (sid,)).fetchone()
        if not s or s["order_id"] != o["id"]:
            return False, "gio.pack.err.shipment", {}
        if s["status"] in LOCKED_SHIPMENT:
            return False, "gio.pack.err.shipment_locked", {}
    token = secrets.token_hex(12)
    conn.execute("UPDATE gio_pack_cartons SET push_token=? WHERE order_id=? AND status='closed' "
                 "AND shipment_id IS NULL AND push_token IS NULL", (token, o["id"]))
    conn.commit()
    claimed = [c for c in order_cartons(conn, o["id"]) if c.get("push_token") == token]
    if not claimed:
        return False, "gio.pack.err.nothing_to_ship", {}
    try:
        if not sid:
            sid = shp.create_shipment({"order_id": o["id"], "status": "packed",
                                       "notes": "Garments IO packing list"}, user)
        style = _style(o)
        pl = packing_list(conn, o["id"])
        ids = {c["id"] for c in claimed}
        lines, sent, skipped = 0, [], 0
        for g in pl["groups"]:
            gids = [i for i in g["ids"] if i in ids]
            if not gids or len(gids) != len(g["ids"]):
                continue                       # a range never mixes sent and unsent cartons
            sizes = [s for s in pl["sizes"] if g["per"].get(s)]
            net, gross = g["net_per"], g["gross_per"]
            if net and gross and gross < net:  # weighed on different cartons: say nothing, not a lie
                net = gross = 0
            ok, why = shp.add_carton(sid, {
                "carton_no": g["range"], "style": style, "colour": g["color"] or "",
                "size": sizes[0] if len(sizes) == 1 else " ".join("%s:%d" % (s, g["per"][s]) for s in sizes),
                "qty_per_carton": g["pcs_per"], "cartons": g["cartons"],
                "net_weight": net or "", "gross_weight": gross or "",
                "length_cm": g["dims"][0] or "", "width_cm": g["dims"][1] or "",
                "height_cm": g["dims"][2] or ""}, user)
            if not ok:
                skipped += len(gids)
                continue
            lines += 1
            for cid in gids:
                conn.execute("UPDATE gio_pack_cartons SET shipment_id=?, push_token=NULL WHERE id=?", (sid, cid))
                sent.append(cid)
            conn.commit()
    finally:
        conn.execute("UPDATE gio_pack_cartons SET push_token=NULL WHERE push_token=? AND shipment_id IS NULL",
                     (token,))
        conn.commit()
    fg_failed = post_fg(conn, o, sent, user)
    if not sent:
        return False, "gio.pack.err.ship_refused", {"shipment_id": sid}
    return True, "gio.pack.msg.sent", {"shipment_id": sid, "cartons": len(sent), "lines": lines,
                                       "fg_failed": fg_failed, "skipped": skipped}


def _style(o):
    """The finished-goods style key; pack and ship movements must use the same one."""
    return o.get("style_ref") or o.get("style_name") or o.get("order_no") or "-"


def post_fg(conn, o, carton_ids, user):
    """Finished goods 'pack' movement per carton x size, once per carton (fg_posted)."""
    try:
        from app.warehouse import services as wh
    except Exception:
        return 0
    style = _style(o)
    failed = 0
    for cid in carton_ids:
        claim = conn.execute("UPDATE gio_pack_cartons SET fg_posted=2 WHERE id=? AND COALESCE(fg_posted,0)=0",
                             (cid,))
        conn.commit()
        if (claim.rowcount or 0) < 1:
            continue
        c = carton(conn, cid)
        good = True
        for it in c["items"]:
            if it["qty_packed"] <= 0:
                continue
            try:
                ok, _ = wh.fg_move(o["id"], style, c.get("color") or "", it["size"], it["qty_packed"], "pack",
                                   user, notes="Carton " + c["barcode"])
            except Exception:
                ok = False
            good = good and ok
        conn.execute("UPDATE gio_pack_cartons SET fg_posted=? WHERE id=?", (1 if good else 3, cid))
        conn.commit()
        failed += 0 if good else 1
    return failed


def post_fg_shipped(conn, limit=200):
    """Ship assorted cartons out of finished goods once their shipment has left.
    Shipping posts the 'ship' movement from its own packing-list line, but an assorted
    line's size reads "30:2 32:4", which matches no wh_fg row (we booked the pieces per
    real size), so shipping's own post is refused and on-hand would never go down.
    Solid cartons are left to shipping. Once per carton (fg_shipped); COMMITS."""
    try:
        from app.warehouse import services as wh
    except Exception:
        return 0
    rows = _q(conn, "SELECT c.id FROM gio_pack_cartons c WHERE c.status='shipped' AND c.fg_posted=1 "
                    "AND COALESCE(c.fg_shipped,0)=0 AND (SELECT COUNT(*) FROM gio_pack_carton_items i "
                    "WHERE i.carton_id=c.id AND i.qty_packed>0)>1 ORDER BY c.id LIMIT ?", (limit,))
    conn.commit()
    failed, orders = 0, {}
    for r in rows:
        claim = conn.execute("UPDATE gio_pack_cartons SET fg_shipped=2 WHERE id=? AND COALESCE(fg_shipped,0)=0",
                             (r["id"],))
        conn.commit()
        if (claim.rowcount or 0) < 1:
            continue
        c = carton(conn, r["id"])
        if c["order_id"] not in orders:
            orders[c["order_id"]] = _order(conn, c["order_id"]) or {}
        good = True
        for it in c["items"]:
            if it["qty_packed"] <= 0:
                continue
            try:
                ok, _ = wh.fg_move(c["order_id"], _style(orders[c["order_id"]]), c.get("color") or "", it["size"],
                                   it["qty_packed"], "ship", {"username": "gio-pack"},
                                   notes="Carton %s shipped (assorted)" % c["barcode"])
            except Exception:
                ok = False
            good = good and ok
        conn.execute("UPDATE gio_pack_cartons SET fg_shipped=? WHERE id=?", (1 if good else 3, r["id"]))
        conn.commit()
        failed += 0 if good else 1
    return failed


def sync_shipped(conn, order_id=None):
    """closed -> shipped once the shipment has left (read from shipping)."""
    q = ("UPDATE gio_pack_cartons SET status='shipped' WHERE status='closed' AND shipment_id IN "
         "(SELECT id FROM shp_shipments WHERE status IN ('dispatched','delivered'))")
    args = []
    if order_id:
        q += " AND order_id=?"
        args.append(core.as_id(order_id) or 0)
    try:
        conn.execute(q, args)
    except Exception:
        conn.rollback()


# ------------------------------------------------------- ready-to-ship board
def _final_status(conn, ids):
    """Latest final-audit verdict per order from quality (qc_inspections, stage 'final')."""
    if not ids:
        return {}
    out = {}
    try:
        rows = conn.execute("SELECT order_id, verdict, inspection_date, id FROM qc_inspections WHERE stage='final' "
                            "AND order_id IN (%s) ORDER BY inspection_date, id" % ",".join("?" * len(ids)),
                            list(ids)).fetchall()
        for r in rows:
            out[r["order_id"]] = r["verdict"]          # the last one wins
    except Exception:
        conn.rollback()
    return out


def ready_board(conn):
    """Open orders that have a size grid or cartons, by ship date. Bulk reads only
    (a handful of queries whatever the number of orders)."""
    ids = [r["order_id"] for r in conn.execute(
        "SELECT order_id FROM gio_pack_breakdown WHERE qty>0 GROUP BY order_id "
        "UNION SELECT order_id FROM gio_pack_cartons WHERE status<>'void' GROUP BY order_id").fetchall()]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    orders = [dict(r) for r in conn.execute(
        "SELECT id, order_no, buyer, po_no, style_ref, style_name, qty, ship_date, status FROM ord_orders "
        "WHERE id IN (%s) AND COALESCE(status,'') NOT IN ('closed','cancelled','shipped')" % marks,
        ids).fetchall()]
    ordered, packed, ctn = {}, {}, {}
    for r in conn.execute("SELECT order_id, color, size, qty FROM gio_pack_breakdown WHERE order_id IN (%s)"
                          % marks, ids).fetchall():
        ordered.setdefault(r["order_id"], {})[(_k(r["color"]), _k(r["size"]))] = (r["size"], int(r["qty"] or 0))
    for r in conn.execute("SELECT c.order_id, c.color, i.size, SUM(i.qty_packed) AS q FROM gio_pack_carton_items i "
                          "JOIN gio_pack_cartons c ON c.id=i.carton_id WHERE c.status<>'void' AND c.order_id IN (%s) "
                          "GROUP BY c.order_id, c.color, i.size" % marks, ids).fetchall():
        d = packed.setdefault(r["order_id"], {})
        key = (_k(r["color"]), _k(r["size"]))
        d[key] = d.get(key, 0) + int(r["q"] or 0)
    for r in conn.execute("SELECT order_id, status, COUNT(*) AS n FROM gio_pack_cartons WHERE order_id IN (%s) "
                          "GROUP BY order_id, status" % marks, ids).fetchall():
        ctn.setdefault(r["order_id"], {})[r["status"]] = r["n"]
    finals = _final_status(conn, [o["id"] for o in orders])
    out = []
    for o in orders:
        od, pk, cs = ordered.get(o["id"], {}), packed.get(o["id"], {}), ctn.get(o["id"], {})
        cartons = {"live": sum(v for k, v in cs.items() if k != "void"), "done": sum(cs.get(k, 0) for k in DONE)}
        total = sum(q for _, q in od.values()) or int(o.get("qty") or 0)
        done = sum(min(pk.get(k, 0), q) for k, (_, q) in od.items()) if od else sum(pk.values())
        missing = {}
        for k, (s, q) in od.items():
            m = q - pk.get(k, 0)
            if m > 0:
                missing[s] = missing.get(s, 0) + m
        pct = min(100.0, round(100.0 * done / total, 1)) if total else 0.0
        d = _days_to(o.get("ship_date"))
        final = finals.get(o["id"])
        can = cartons["live"] > 0 and cartons["done"] == cartons["live"] and final == "pass" and pct >= 100
        if d is not None and d <= SHIP_SOON_DAYS and pct < 100:
            risk = "crit"
        elif can:
            risk = "ok"
        elif d is not None and d <= 7:
            risk = "warn"
        else:
            risk = ""
        out.append({**o, "ordered": total, "packed": done, "pct": pct, "days": d,
                    "cartons": cartons, "final": final, "can_ship": can, "risk": risk,
                    "missing": sorted(missing.items(), key=lambda x: size_key(x[0]))})
    out.sort(key=lambda r: (r.get("ship_date") or "9999-12-31", r.get("order_no") or ""))
    return out


# ------------------------------------------------------------------- trace
def resolve(conn, code):
    """carton barcode / bundle no / order no -> {"kind", "order_id", "carton", "bundle"}."""
    k = core.norm_code(code)
    if not k:
        return None
    c = find_carton(conn, k)
    if c:
        return {"kind": "carton", "order_id": c["order_id"], "carton": c, "bundle": None}
    try:
        b = conn.execute("SELECT * FROM mes_bundles WHERE UPPER(bundle_no)=?", (k,)).fetchone()
    except Exception:
        conn.rollback()
        b = None
    if b:
        return {"kind": "bundle", "order_id": b["order_id"], "carton": None, "bundle": dict(b)}
    o = conn.execute("SELECT id FROM ord_orders WHERE UPPER(REPLACE(order_no,' ',''))=?", (k,)).fetchone()
    if o:
        return {"kind": "order", "order_id": o["id"], "carton": None, "bundle": None}
    return None


def _q(conn, sql, args):
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:
        conn.rollback()
        return []


def trace(conn, code):
    """The garment's story, fabric to shipment, for a carton / bundle / order.
    Returns {"hit", "order", "steps": [{key, rows, ...}]} or None."""
    hit = resolve(conn, code)
    if not hit:
        return None
    oid = hit["order_id"]
    o = _order(conn, oid) or {"id": oid}
    # which bundles: the scanned one; for a carton, the order's bundles of its colour + sizes
    if hit["bundle"]:
        bundles = [hit["bundle"]]
    else:
        bundles = _q(conn, "SELECT * FROM mes_bundles WHERE order_id=? ORDER BY id", (oid,))
        if hit["carton"]:
            sizes = {_k(i["size"]) for i in hit["carton"]["items"]}
            col = _k(hit["carton"].get("color"))
            bundles = [b for b in bundles if _k(b.get("size")) in sizes and (not col or _k(b.get("color")) == col)]
    bundles = bundles[:200]
    bids = [b["id"] for b in bundles]
    lay_ids = sorted({b.get("lay_id") for b in bundles if b.get("lay_id")}) if hit["kind"] != "order" else []
    if lay_ids:
        lays = _q(conn, "SELECT * FROM cut_lays WHERE id IN (%s) ORDER BY id" % ",".join("?" * len(lay_ids)), lay_ids)
    else:
        lays = _q(conn, "SELECT * FROM cut_lays WHERE order_id=? ORDER BY id", (oid,))
    lids = [x["id"] for x in lays]
    rolls = []
    if lids:
        marks = ",".join("?" * len(lids))
        # the warehouse roll behind each lay roll (supplier lot, grade); never its cost
        rolls = _q(conn, "SELECT r.*, l.lay_no, w.supplier_lot, w.grade FROM cut_lay_rolls r "
                         "LEFT JOIN cut_lays l ON l.id=r.lay_id LEFT JOIN wh_rolls w ON w.id=r.roll_id "
                         "WHERE r.lay_id IN (%s) ORDER BY r.id" % marks, lids) or \
            _q(conn, "SELECT r.*, l.lay_no FROM cut_lay_rolls r LEFT JOIN cut_lays l ON l.id=r.lay_id "
                     "WHERE r.lay_id IN (%s) ORDER BY r.id" % marks, lids)
    # scans: the whole order for an order trace, else the traced bundles
    if hit["kind"] == "order":
        scan_where, scan_args = "s.order_id=?", [oid]
    elif bids:
        scan_where, scan_args = "s.bundle_id IN (%s)" % ",".join("?" * len(bids)), list(bids)
    else:
        scan_where, scan_args = None, []
    ops, op_summary = [], []
    if scan_where:
        ops = _q(conn, "SELECT s.ts, s.qty, s.result, s.station, s.bundle_id, p.seq, p.name AS op_name, "
                       "e.employee_code, e.employee_name, b.bundle_no FROM gio_scans s "
                       "LEFT JOIN pln_ops p ON p.id=s.op_id LEFT JOIN prob_employees e ON e.id=s.employee_id "
                       "LEFT JOIN mes_bundles b ON b.id=s.bundle_id WHERE s.voided=0 AND " + scan_where +
                       " ORDER BY s.ts, s.id LIMIT 400", scan_args)
        # per operation totals are summed in SQL: the 400 detail rows above are a window, not the total.
        # rework is the same piece sent back and scanned again -> never counted as extra pieces
        op_summary = _q(conn, "SELECT s.op_id, p.seq, p.name AS op_name, "
                              "SUM(CASE WHEN s.result='rework' THEN 0 ELSE s.qty END) AS qty, MIN(s.ts) AS first_ts, "
                              "MAX(s.ts) AS last_ts FROM gio_scans s LEFT JOIN pln_ops p ON p.id=s.op_id "
                              "WHERE s.voided=0 AND " + scan_where + " GROUP BY s.op_id, p.seq, p.name", scan_args)
        who = {}
        for r in _q(conn, "SELECT DISTINCT s.op_id, e.employee_code, e.employee_name FROM gio_scans s "
                          "LEFT JOIN prob_employees e ON e.id=s.employee_id WHERE s.voided=0 AND " + scan_where +
                          " LIMIT 3000", scan_args):
            who.setdefault(r["op_id"], set()).add(r["employee_name"] or r["employee_code"] or "—")
        op_summary = sorted(({"seq": r["seq"], "name": r["op_name"] or "—", "qty": int(r["qty"] or 0),
                              "operators": sorted(who.get(r["op_id"], ())), "first": r["first_ts"],
                              "last": r["last_ts"]} for r in op_summary),
                            key=lambda g: (g["seq"] or 0, g["name"]))
    moves = _q(conn, "SELECT m.*, b.bundle_no FROM mes_bundle_moves m JOIN mes_bundles b ON b.id=m.bundle_id "
                     "WHERE m.bundle_id IN (%s) ORDER BY m.moved_at, m.id LIMIT 300"
               % ",".join("?" * len(bids)), bids) if bids else []
    qc = _q(conn, "SELECT id, ref, stage, verdict, units_inspected, defective_units, inspection_date, inspector "
                  "FROM qc_inspections WHERE order_id=? ORDER BY inspection_date, id", (oid,))
    qc_pieces = _gio_quality(conn, oid, bids if hit["kind"] != "order" else None)
    wash = _q(conn, "SELECT batch_no, machine, started_at, ended_at, shade, status, deviation FROM wsh_batches "
                    "WHERE order_id=? ORDER BY started_at, id", (oid,))
    if hit["carton"]:
        cartons = [hit["carton"]]
    else:
        cartons = [c for c in order_cartons(conn, oid) if c["status"] != "void"]
        if hit["bundle"]:
            b = hit["bundle"]
            cartons = [c for c in cartons if _k(c.get("color")) == _k(b.get("color")) and
                       any(_k(i["size"]) == _k(b.get("size")) and i["qty_packed"] > 0 for i in c["items"])]
    cartons = cartons[:300]
    events = []
    if hit["carton"]:
        events = _q(conn, "SELECT size, delta, code, created_by, created_at FROM gio_pack_events "
                          "WHERE carton_id=? ORDER BY id DESC LIMIT 200", (hit["carton"]["id"],))
    sids = sorted({c.get("shipment_id") for c in cartons if c.get("shipment_id")})
    ship_sql = "SELECT id, shipment_no, status, etd, eta, mode, destination, container_no FROM shp_shipments WHERE "
    if hit["carton"]:      # a carton is on one shipment (or none yet), not on every shipment of its order
        ships = _q(conn, ship_sql + "id=?", sids) if sids else []
    else:
        ships = _q(conn, ship_sql + "id IN (%s) OR order_id=? ORDER BY id" % (",".join("?" * len(sids)) or "NULL"),
                   sids + [oid])
    passport = None
    p = _q(conn, "SELECT id FROM trc_passports WHERE order_id=?", (oid,))
    lots = _q(conn, "SELECT l.lot_ref, l.material, l.country_of_origin FROM trc_order_lots x "
                    "JOIN trc_lots l ON l.id=x.lot_id WHERE x.order_id=? ORDER BY l.id", (oid,))
    if p or lots:
        passport = {"order_id": oid, "lots": lots}
    return {"hit": hit, "order": o, "lots": lots, "rolls": rolls, "lays": lays, "bundles": bundles,
            "ops": ops, "op_summary": op_summary, "moves": moves, "qc": qc, "qc_pieces": qc_pieces,
            "wash": wash, "cartons": cartons, "events": events, "shipments": ships, "passport": passport}


def _gio_quality(conn, order_id, bundle_ids):
    """Piece-level QC from the Garments IO quality lane (gio_qc_pieces + its defect
    lines) -> [{when, result, stage, defect, bundle_no}]. The lane is built in parallel:
    no table yet -> [] (the read is guarded and rolled back)."""
    if bundle_ids is not None and not bundle_ids:
        return []
    q = ("SELECT p.ts, p.result, p.stage, b.bundle_no, d.code AS defect FROM gio_qc_pieces p "
         "LEFT JOIN mes_bundles b ON b.id=p.bundle_id LEFT JOIN gio_qc_piece_defects d ON d.piece_id=p.id "
         "WHERE COALESCE(p.voided,0)=0 AND p.order_id=?")
    args = [order_id]
    if bundle_ids:
        q += " AND p.bundle_id IN (%s)" % ",".join("?" * len(bundle_ids))
        args += list(bundle_ids)
    return [dict(r, when=r["ts"]) for r in _q(conn, q + " ORDER BY p.ts DESC, p.id DESC LIMIT 300", args)]


# --------------------------------------------------- hub: search / work / bell
def search(conn, q, user):
    from app.security import user_has_permission
    k = core.norm_code(q)
    if len(k) < 3:
        return []
    out = []
    like = "%" + k + "%"
    for r in conn.execute("SELECT c.id, c.barcode, c.order_id, c.status, c.color, o.order_no FROM gio_pack_cartons c "
                          "LEFT JOIN ord_orders o ON o.id=c.order_id WHERE UPPER(c.barcode) LIKE ? "
                          "ORDER BY c.id LIMIT 6", (like,)).fetchall():
        url = "/gio/pack/trace?code=" + r["barcode"]
        if user_has_permission(user, "gio_pack") and r["status"] in ("planned", "packing"):
            url = "/gio/pack/station?carton=%d" % r["id"]
        out.append({"type": "Carton", "name": r["barcode"],
                    "sub": "%s · %s · %s" % (r["order_no"] or "", r["color"] or "", r["status"]), "url": url})
    for r in conn.execute("SELECT o.id, o.order_no, o.buyer, o.style_ref FROM ord_orders o WHERE "
                          "UPPER(REPLACE(o.order_no,' ','')) LIKE ? AND (EXISTS (SELECT 1 FROM gio_pack_breakdown b "
                          "WHERE b.order_id=o.id) OR EXISTS (SELECT 1 FROM gio_pack_cartons c WHERE c.order_id=o.id)) "
                          "ORDER BY o.id DESC LIMIT 4", (like,)).fetchall():
        out.append({"type": "Packing", "name": r["order_no"], "sub": r["style_ref"] or "",
                    "url": "/gio/pack/order/%d" % r["id"]})
    return out


def my_work(conn, user):
    from app.security import user_has_permission
    if not user_has_permission(user, "gio_pack"):
        return []
    out = []
    for c in open_cartons(conn, 60):
        if c["hours"] >= OPEN_HOURS:
            out.append({"title": "Carton open too long", "title_i18n": "gio.pack.work.open",
                        "sub": "%s · %s" % (c["barcode"], c["order_no"] or ""),
                        "url": "/gio/pack/station?carton=%d" % c["id"],
                        "severity": "warning", "badge": "%dh" % int(c["hours"])})
    for r in ready_board(conn):
        if r["risk"] == "crit":
            late = (r.get("days") or 0) < 0
            out.append({"title": "Ship date passed, not fully packed" if late else "Ships soon, not fully packed",
                        "title_i18n": "gio.pack.work.ship_late" if late else "gio.pack.work.ship_soon",
                        "sub": "%s · %s%%" % (r["order_no"], r["pct"]), "url": "/gio/pack/ready",
                        "severity": "critical", "badge": "%dd" % r["days"]})
    return out


def sweep(conn):
    sync_shipped(conn)
    conn.commit()
    post_fg_shipped(conn)
    wd = core.work_date()
    for c in open_cartons(conn, 200):
        if c["hours"] >= OPEN_HOURS:
            core.bell(conn, "gio:pack:open:%d:%s" % (c["id"], wd), "warning", "Carton open too long",
                      "%s (%s) has been open %.0f h — close it or finish packing." %
                      (c["barcode"], c["order_no"] or "", c["hours"]),
                      "/gio/pack/station?carton=%d" % c["id"])
    for r in ready_board(conn):
        if r["risk"] == "crit":
            if (r.get("days") or 0) < 0:
                core.bell(conn, "gio:pack:ship_risk:%d:%s" % (r["id"], wd), "critical",
                          "Ship date passed, not fully packed",
                          "%s was due %s (%d day(s) ago) and is %.0f%% packed." % (
                              r["order_no"], r.get("ship_date") or "", -r["days"], r["pct"]),
                          "/gio/pack/ready")
            else:
                core.bell(conn, "gio:pack:ship_risk:%d:%s" % (r["id"], wd), "critical",
                          "Ships soon, not fully packed",
                          "%s ships %s (%d day(s)) and is %.0f%% packed." % (
                              r["order_no"], r.get("ship_date") or "", r["days"], r["pct"]),
                          "/gio/pack/ready")
