"""
Garments IO / capture — real-time production capture per bundle x operation x operator.

  operators  gio_operators (shared) over prob_employees: badge, home line, station
  bundles    cut lay (cut_lays.size_ratio x plies) -> mes_bundles rows + printable tickets
  scans      gio_scans (shared): badge + bundle -> operation -> qty -> good/rework/reject
  MES        scan lines post their hourly output through mes.save_hourly (never over a
             hand-typed hour: that is reported as a conflict instead)
  people     good scans -> ppl_piece_rate through people.add_piece_rate, once per scan
             (gio_capture_pr_links.scan_id UNIQUE), only after the undo window closed

Every write returns (ok, i18n_key | payload). Other modules are written ONLY through
their services; before calling one we commit, because those services open their own
connection (SQLite) or share and commit ours (PostgreSQL).
"""
import re
from datetime import date, datetime, time as dtime, timedelta, timezone

from app.gio import core
from app.gio.constants import MAX_QTY, SCAN_RESULTS

UNDO_MIN = 10          # an operator / supervisor may undo his own scan this long
IDLE_MIN = 30          # present operator without a scan this long = idle
STUCK_MIN = 60         # bundle without a scan this long = stuck
STUCK_DAYS = 3         # how far back a bundle counts as "on the line"
BUNDLE_SIZE = 20
MAX_BUNDLE_SIZE = 500
MAX_BUNDLES = 2000     # one lay never makes more tickets than this
MAX_BULK = 500
PR_MAX_MIN = 120       # one scan never claims more paid minutes than this (breaks, lunch)
SCAN_BY = "gio-scan"   # mes_hourly.created_by / people created_by for scan-made rows
EDITED = "edited in MES"  # gio_capture_sync.detail: a scan-made hour a person corrected by hand
GEN_BY = "gio-capture"  # mes_bundles.created_by for bundles generated from a lay
CLIENT_TS_BACK_H = 12  # an offline-queued scan keeps its own time if not older than this
PR_BACK_DAYS = 7       # the piece-rate feed looks back this far (index on work_date, not the whole ledger)

_FMT = "%Y-%m-%d %H:%M:%S"
_BADGE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_.\-]{1,39}$")


# --------------------------------------------------------------------------- time
def _utc_now():
    return datetime.now(timezone.utc)


def _ago(minutes):
    return (_utc_now() - timedelta(minutes=minutes)).strftime(_FMT)


def _parse(ts):
    try:
        return datetime.strptime(str(ts)[:19], _FMT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _minutes_since(ts):
    t = _parse(ts)
    return int((_utc_now() - t).total_seconds() // 60) if t else None


def _shift_start_utc(work_date):
    from app.mes.constants import HOUR_SLOTS
    from app.timefmt import TZ
    h, m = (int(x) for x in HOUR_SLOTS[0].split("-")[0].split(":"))
    d = date.fromisoformat(work_date)
    return datetime.combine(d, dtime(h, m), tzinfo=TZ).astimezone(timezone.utc)


def _slots():
    from app.mes.constants import HOUR_SLOTS
    return HOUR_SLOTS


def _book_slot(local_dt):
    """The MES hour a scan is booked to: its own slot, an early start -> the first slot,
    overtime -> the last slot (else off-shift output never reached MES).
    shortcut: MES has no overtime slot, so the last hour's efficiency reads high on an
    overtime day; upgrade when mes HOUR_SLOTS gets an overtime slot."""
    s = _slots()
    return core.hour_slot(local_dt) or (s[0] if local_dt.hour < int(s[0][:2]) else s[-1])


def _prev_slot(slot):
    s = _slots()
    return s[s.index(slot) - 1] if slot in s and s.index(slot) > 0 else None


# ---------------------------------------------------------------------- operators
def list_operators(conn, line_id=None, q=None, include_inactive=False, limit=500):
    sql = ("SELECT o.id, o.employee_id, o.badge, o.line_id, o.station, o.active, e.employee_code, "
           "e.employee_name, e.department, e.section, p.name AS line_name "
           "FROM gio_operators o JOIN prob_employees e ON e.id = o.employee_id "
           "LEFT JOIN production_lines p ON p.id = o.line_id WHERE 1=1")
    args = []
    if not include_inactive:
        sql += " AND o.active=1"
    lid = core.as_id(line_id)
    if lid:
        sql += " AND o.line_id=?"
        args.append(lid)
    q = core.clean(q, 60).upper()
    if q:
        like = "%" + q + "%"
        sql += " AND (UPPER(o.badge) LIKE ? OR UPPER(e.employee_code) LIKE ? OR UPPER(e.employee_name) LIKE ?)"
        args += [like, like, like]
    sql += " ORDER BY o.active DESC, p.name, o.station, e.employee_name LIMIT ?"
    args.append(limit)
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def search_employees(conn, q, limit=20):
    q = core.clean(q, 60).upper()
    if len(q) < 2:
        return []
    like = "%" + q + "%"
    return [dict(r) for r in conn.execute(
        "SELECT e.id, e.employee_code, e.employee_name, e.department, e.section, "
        "o.badge, o.active AS op_active, p.name AS line_name "
        "FROM prob_employees e LEFT JOIN gio_operators o ON o.employee_id = e.id "
        "LEFT JOIN production_lines p ON p.id = o.line_id "
        "WHERE COALESCE(e.is_deleted,0)=0 AND COALESCE(e.active,1)=1 "
        "AND (UPPER(e.employee_code) LIKE ? OR UPPER(e.employee_name) LIKE ?) "
        "ORDER BY e.employee_code LIMIT ?", (like, like, limit)).fetchall()]


def departments(conn):
    """[{department, section, n}] of active employees — the bulk-add picker."""
    return [dict(r) for r in conn.execute(
        "SELECT department, section, COUNT(*) AS n FROM prob_employees "
        "WHERE COALESCE(is_deleted,0)=0 AND COALESCE(active,1)=1 AND department IS NOT NULL "
        "GROUP BY department, section ORDER BY department, section LIMIT 400").fetchall()]


def _badge_clash(conn, badge, employee_id):
    """A badge must point at ONE person: not another operator's badge, not another
    employee's code (find_operator accepts both)."""
    r = conn.execute("SELECT 1 FROM gio_operators WHERE active=1 AND UPPER(badge)=? AND employee_id<>?",
                     (badge, employee_id)).fetchone()
    if r:
        return True
    return bool(conn.execute("SELECT 1 FROM prob_employees WHERE UPPER(employee_code)=? AND id<>? "
                             "AND COALESCE(is_deleted,0)=0", (badge, employee_id)).fetchone())


def _line_ok(conn, line_id):
    return bool(line_id and conn.execute("SELECT 1 FROM production_lines WHERE id=?", (line_id,)).fetchone())


def save_operator(conn, data, user):
    """Add an employee to the floor, or edit his badge / line / station (re-activates)."""
    emp = core.employee(conn, data.get("employee_id"))
    if not emp:
        return False, "gio.capture.err.no_employee"
    badge = core.norm_code(data.get("badge")) or core.norm_code("OP-" + str(emp["employee_code"]))
    if not _BADGE_RE.match(badge):
        return False, "gio.capture.err.bad_badge"
    if _badge_clash(conn, badge, emp["id"]):
        return False, "gio.capture.err.badge_taken"
    raw_line = data.get("line_id")
    lid = core.as_id(raw_line)
    if raw_line not in (None, "") and not _line_ok(conn, lid):
        return False, "gio.err.no_line"
    station = core.clean(data.get("station"), 20) or None
    now = core.now_utc()
    ex = conn.execute("SELECT id FROM gio_operators WHERE employee_id=?", (emp["id"],)).fetchone()
    if ex:
        conn.execute("UPDATE gio_operators SET badge=?, line_id=?, station=?, active=1, updated_at=? WHERE id=?",
                     (badge, lid, station, now, ex["id"]))
    else:
        conn.execute("INSERT INTO gio_operators (employee_id, badge, line_id, station, active, created_by, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                     (emp["id"], badge, lid, station, 1, user, now, now))
    conn.commit()
    return True, "gio.capture.msg.operator_saved"


def set_operator_active(conn, employee_id, active, user):
    eid = core.as_id(employee_id)
    r = conn.execute("SELECT id, badge FROM gio_operators WHERE employee_id=?", (eid or 0,)).fetchone()
    if not r:
        return False, "gio.capture.err.no_operator"
    if active and _badge_clash(conn, core.norm_code(r["badge"]), eid):
        return False, "gio.capture.err.badge_taken"
    conn.execute("UPDATE gio_operators SET active=?, updated_at=? WHERE id=?",
                 (1 if active else 0, core.now_utc(), r["id"]))
    conn.commit()
    return True, "gio.capture.msg.operator_on" if active else "gio.capture.msg.operator_off"


def bulk_add(conn, department, section, line_id, user):
    """Every active employee of a department (optionally one section) onto line X.
    Existing operators are moved to X; a badge that would clash is skipped."""
    dept, sec = core.clean(department, 120), core.clean(section, 120)
    if not dept:
        return False, "gio.capture.err.pick_department"
    lid = core.as_id(line_id)
    if not _line_ok(conn, lid):
        return False, "gio.err.no_line"
    sql = ("SELECT id, employee_code FROM prob_employees WHERE COALESCE(is_deleted,0)=0 "
           "AND COALESCE(active,1)=1 AND department=?")
    args = [dept]
    if sec:
        sql += " AND section=?"
        args.append(sec)
    rows = conn.execute(sql + " ORDER BY employee_code LIMIT ?", args + [MAX_BULK + 1]).fetchall()
    if not rows:
        return False, "gio.capture.err.no_employees"
    if len(rows) > MAX_BULK:
        return False, "gio.capture.err.too_many"
    now, n = core.now_utc(), 0
    for e in rows:
        ex = conn.execute("SELECT id FROM gio_operators WHERE employee_id=?", (e["id"],)).fetchone()
        if ex:
            conn.execute("UPDATE gio_operators SET line_id=?, active=1, updated_at=? WHERE id=?",
                         (lid, now, ex["id"]))
            n += 1
            continue
        badge = core.norm_code("OP-" + str(e["employee_code"]))
        if not _BADGE_RE.match(badge) or _badge_clash(conn, badge, e["id"]):
            continue
        conn.execute("INSERT INTO gio_operators (employee_id, badge, line_id, station, active, created_by, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                     (e["id"], badge, lid, None, 1, user, now, now))
        n += 1
    conn.commit()
    return True, n


def qr_svg(code):
    """Inline SVG QR of a code (badge / bundle no) — printed sheets need no image
    requests and print offline. '' when the qrcode package is missing."""
    try:
        import qrcode
        import qrcode.image.svg as qsvg
    except ImportError:
        return ""
    qr = qrcode.QRCode(border=2, box_size=10, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(core.norm_code(code))
    qr.make(fit=True)
    svg = qr.make_image(image_factory=qsvg.SvgPathImage).to_string(encoding="unicode")
    svg = re.sub(r"^<\?xml[^>]*\?>\s*", "", svg)
    return re.sub(r'\s(width|height)="[^"]*"', "", svg, count=2).replace(
        "<svg ", '<svg class="gc-qr" role="img" aria-label="QR" ', 1)


# ---------------------------------------------------------------- size ratio parser
_PAIR = re.compile(r"^(.+?)(?::|=|\*|×|x|-)(\d{1,4})$")
_LETTER_COUNT = re.compile(r"^([A-Za-z]+)(\d{1,4})$")


def parse_ratio(text):
    """Marker size ratio (free text) -> [(size, count)] in marker order.

    Accepts the shapes the cut room writes: "S:2,M:4,L:2", "S2:M3:L2:XL1", "30x2 32x4",
    "30/32*2; 32/32*3", "S 2, M 4", "28:2:30:4", "S,M,L" (one each). Sizes keep their
    text ("30/32", "3XL"); counts 1..99. [] when nothing sensible can be read.
    shortcut: "32x34" reads as size 32 x 34 plies-ratio; the preview shows it before
    any bundle is made, so the cutter catches it there."""
    s = str(text or "").strip()[:400]
    if not s:
        return []
    s = re.sub(r"\s*([:=*×x\-])\s*(?=\d)", r"\1", s)
    toks = [t for t in re.split(r"[,;|\s]+", s) if t]
    expanded = []
    for t in toks:
        parts = t.split(":")
        if len(parts) >= 2 and all(_LETTER_COUNT.match(p) for p in parts):
            expanded.extend(parts)
        elif len(parts) >= 4 and len(parts) % 2 == 0 and all(p.isdigit() for p in parts):
            expanded.extend(parts[i] + ":" + parts[i + 1] for i in range(0, len(parts), 2))
        else:
            expanded.append(t)
    out, pending = [], None
    for t in expanded:
        if t.isdigit() and pending is not None:
            out.append((pending, int(t)))
            pending = None
            continue
        if pending is not None:
            out.append((pending, 1))
            pending = None
        m = _PAIR.match(t)
        if m and m.group(1).strip(":=*×x-"):
            out.append((m.group(1).strip(), int(m.group(2))))
            continue
        m = _LETTER_COUNT.match(t)
        if m:
            out.append((m.group(1), int(m.group(2))))
        elif t.isdigit():
            out.append((t, 1))
        else:
            pending = t
    if pending is not None:
        out.append((pending, 1))
    merged = {}
    for size, n in out:
        size = size.upper()[:20]
        if not size or n < 1 or n > 99:
            return []
        merged[size] = merged.get(size, 0) + n
    return list(merged.items()) if 0 < len(merged) <= 40 else []


# --------------------------------------------------------------------- bundles
def lays(conn, limit=60):
    return [dict(r) for r in conn.execute(
        "SELECT l.id, l.lay_no, l.order_id, l.plies, l.size_ratio, l.colour, l.shade_lot, l.status, "
        "l.cut_date, o.order_no, o.style_ref, "
        "(SELECT COUNT(*) FROM mes_bundles b WHERE b.lay_id = l.id) AS bundles "
        "FROM cut_lays l LEFT JOIN ord_orders o ON o.id = l.order_id "
        "WHERE COALESCE(l.status,'') <> 'cancelled' ORDER BY l.id DESC LIMIT ?", (limit,)).fetchall()]


def lay_preview(conn, lay_id, bundle_size=None):
    """What generating would create — shown before anything is written."""
    lid = core.as_id(lay_id)
    lay = conn.execute("SELECT * FROM cut_lays WHERE id=?", (lid or 0,)).fetchone()
    if not lay:
        return None
    lay = dict(lay)
    size = core.as_int(bundle_size, 1, MAX_BUNDLE_SIZE) or BUNDLE_SIZE
    ratio = parse_ratio(lay.get("size_ratio"))
    plies = core.as_int(lay.get("plies"), 0, MAX_QTY, 0)
    plan = []
    for sz, r in ratio:
        pieces = r * plies
        full, rem = divmod(pieces, size)
        plan.append({"size": sz, "ratio": r, "pieces": pieces, "bundles": [size] * full + ([rem] if rem else [])})
    count = sum(len(p["bundles"]) for p in plan)
    existing = conn.execute("SELECT COUNT(*) AS c FROM mes_bundles WHERE lay_id=?", (lay["id"],)).fetchone()["c"]
    problems, warnings = [], []
    if (lay.get("status") or "") == "cancelled":
        problems.append("gio.capture.err.lay_cancelled")
    if existing:
        problems.append("gio.capture.err.lay_done")
    if not lay.get("order_id"):
        problems.append("gio.capture.err.lay_no_order")
    if plies <= 0:
        problems.append("gio.capture.err.lay_no_plies")
    if not ratio:
        problems.append("gio.capture.err.bad_ratio")
    if count > MAX_BUNDLES:
        problems.append("gio.capture.err.too_many_bundles")
    ppp = core.as_int(lay.get("pieces_per_ply"), 0, MAX_QTY, 0)
    if ratio and ppp and sum(r for _, r in ratio) != ppp:
        warnings.append("gio.capture.warn.ratio_vs_ppp")
    if lay.get("order_id") and not core.bulletin(conn, lay["order_id"]):
        warnings.append("gio.capture.warn.no_bulletin")
    return {"lay": lay, "order": core.order_label(conn, lay.get("order_id")), "bundle_size": size,
            "plan": plan, "pieces": sum(p["pieces"] for p in plan), "count": count,
            "existing": existing, "problems": problems, "warnings": warnings}


def generate_bundles(conn, lay_id, bundle_size, line_id, user):
    """Cut lay -> mes_bundles (one per ticket). Never twice for the same lay."""
    pv = lay_preview(conn, lay_id, bundle_size)
    if not pv:
        return False, "gio.capture.err.no_lay"
    if pv["problems"]:
        return False, pv["problems"][0]
    lid = None
    if line_id not in (None, ""):
        lid = core.as_id(line_id)
        if not _line_ok(conn, lid):
            return False, "gio.err.no_line"
    lay, now = pv["lay"], core.now_utc()
    n = 0
    try:
        for p in pv["plan"]:
            for q in p["bundles"]:
                cur = conn.execute(
                    "INSERT INTO mes_bundles (order_id, size, color, qty, origin_section, section, status, "
                    "created_by, created_at, updated_at, lay_id, shade_lot, line_id) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (lay["order_id"], p["size"], lay.get("colour"), q, "cutting", "sewing", "created",
                     GEN_BY, now, now, lay["id"], lay.get("shade_lot"), lid))
                bid = cur.lastrowid
                # numbered from the row id, exactly like mes.create_bundle (never collides)
                conn.execute("UPDATE mes_bundles SET bundle_no=? WHERE id=?", ("BDL-%06d" % bid, bid))
                n += 1
        # a double-clicked Create: the other request's bundles are already there -> undo ours
        if conn.execute("SELECT COUNT(*) AS c FROM mes_bundles WHERE lay_id=?", (lay["id"],)).fetchone()["c"] != n:
            conn.rollback()
            return False, "gio.capture.err.lay_done"
        conn.commit()
    except Exception:
        conn.rollback()
        return False, "gio.capture.err.server"
    return True, n


def tickets(conn, lay_id=None, bundle_id=None):
    """[{b, ops}] for the printable ticket sheet (one coupon per bulletin op)."""
    sql = ("SELECT b.*, o.order_no, o.style_ref, o.style_name, l.lay_no FROM mes_bundles b "
           "LEFT JOIN ord_orders o ON o.id = b.order_id LEFT JOIN cut_lays l ON l.id = b.lay_id ")
    if core.as_id(lay_id):
        rows = conn.execute(sql + "WHERE b.lay_id=? ORDER BY b.id LIMIT ?", (core.as_id(lay_id), MAX_BUNDLES)).fetchall()
    elif core.as_id(bundle_id):
        rows = conn.execute(sql + "WHERE b.id=?", (core.as_id(bundle_id),)).fetchall()
    else:
        return []
    cache = {}
    out = []
    for r in rows:
        oid = r["order_id"]
        if oid not in cache:
            cache[oid] = core.bulletin(conn, oid)
        out.append({"b": dict(r), "ops": cache[oid]})
    return out


# ------------------------------------------------------------------------ scans
def bundle_by_code(conn, code):
    c = core.norm_code(code)
    if not c:
        return None
    # exact first: it uses the UNIQUE index (UPPER() alone reads the whole table per scan)
    r = conn.execute("SELECT * FROM mes_bundles WHERE bundle_no=?", (c,)).fetchone() or \
        conn.execute("SELECT * FROM mes_bundles WHERE UPPER(bundle_no)=?", (c,)).fetchone()
    return dict(r) if r else None


def _bundle(conn, bundle_id):
    r = conn.execute("SELECT * FROM mes_bundles WHERE id=?", (core.as_id(bundle_id) or 0,)).fetchone()
    return dict(r) if r else None


def bundle_ops(conn, bundle):
    """The order's bulletin with what this bundle still needs per operation.
    remaining = bundle qty - good - reject (rework comes back and is scanned again)."""
    ops = core.bulletin(conn, bundle.get("order_id"))
    done = {}
    for r in conn.execute("SELECT op_id, result, COALESCE(SUM(qty),0) AS q FROM gio_scans "
                          "WHERE bundle_id=? AND voided=0 GROUP BY op_id, result", (bundle["id"],)).fetchall():
        done.setdefault(r["op_id"], {})[r["result"]] = int(r["q"] or 0)
    return _progress(ops, done, bundle.get("qty"))


def _progress(ops, done, qty):
    """ops + good/rework/reject/cap/remaining from done = {op_id: {result: qty}}.
    A piece rejected at an operation leaves the bundle: every later operation (higher
    seq) can only get cap = qty - the rejects before it."""
    qty = core.as_int(qty, 0, MAX_QTY, 0)
    for op in ops:
        d = done.get(op["id"], {})
        op["good"], op["rework"], op["reject"] = d.get("good", 0), d.get("rework", 0), d.get("reject", 0)
    for op in ops:
        op["cap"] = max(0, qty - sum(o["reject"] for o in ops if o["seq"] < op["seq"]))
        op["remaining"] = max(0, op["cap"] - op["good"] - op["reject"])
    return ops


def suggest_op(conn, ops, employee_id, wd=None):
    """The operator's assigned op today when the bundle still needs it, else the
    first op (by sequence) nobody has finished on this bundle."""
    open_ops = [o for o in ops if o["remaining"] > 0]
    if not open_ops:
        return None
    if employee_id:
        mine = {r["op_id"] for r in conn.execute(
            "SELECT op_id FROM gio_assignments WHERE work_date=? AND employee_id=? "
            "AND COALESCE(share_pct,100) > 0", (wd or core.work_date(), employee_id)).fetchall()}
        for o in open_ops:
            if o["id"] in mine:
                return o
    return open_ops[0]


def bundle_context(conn, b, employee_id=None):
    ops = bundle_ops(conn, b)
    sug = suggest_op(conn, ops, employee_id)
    ol = core.order_label(conn, b.get("order_id")) or {}
    return {"bundle": {"id": b["id"], "bundle_no": b["bundle_no"], "size": b.get("size"), "color": b.get("color"),
                       "qty": b.get("qty"), "status": b.get("status"), "order_no": ol.get("order_no")},
            "ops": [{"id": o["id"], "seq": o["seq"], "name": o["name"], "remaining": o["remaining"]} for o in ops],
            "suggested_op_id": sug["id"] if sug else None, "qty": sug["remaining"] if sug else 0,
            "done": bool(ops) and sug is None, "no_bulletin": not ops}


def lookup(conn, code, employee_id=None):
    """One box for everything: a badge -> the operator, a bundle -> what to do with it."""
    c = core.norm_code(code)
    if not c:
        return False, "gio.capture.err.empty_code"
    op = core.find_operator(conn, c)
    if op:
        return True, {"kind": "operator", "operator": op}
    b = bundle_by_code(conn, c)
    if b:
        ctx = bundle_context(conn, b, core.as_id(employee_id))
        ctx["kind"] = "bundle"
        return True, ctx
    return False, "gio.capture.err.unknown_code"


def _operator_by_id(conn, employee_id):
    r = conn.execute("SELECT o.employee_id, o.badge, o.line_id, o.station, e.employee_code, e.employee_name "
                     "FROM gio_operators o JOIN prob_employees e ON e.id = o.employee_id "
                     "WHERE o.active=1 AND o.employee_id=?", (core.as_id(employee_id) or 0,)).fetchone()
    if not r:
        return None
    return {"employee_id": r["employee_id"], "badge": r["badge"], "code": r["employee_code"],
            "name": r["employee_name"], "line_id": r["line_id"], "station": r["station"]}


def _scan_time(data, trust_client=False):
    """(utc text, local dt) — a queued offline scan (or a buffering reader) keeps its
    own clock when sane; a live tap always gets the server clock, so a phone with a
    wrong clock cannot book scans into another hour or slip past the undo window."""
    from app.timefmt import TZ
    now = _utc_now()
    at = core.as_float((data or {}).get("at"), 0, 1e14) if trust_client else None
    if at:
        t = datetime.fromtimestamp(at / 1000.0, timezone.utc)
        if now - timedelta(hours=CLIENT_TS_BACK_H) <= t <= now + timedelta(minutes=2):
            now = min(t, now)
    return now.strftime(_FMT), now.astimezone(TZ)


def record_scan(conn, data, by, source="manual", device=None):
    """One scan. data: line_id?, employee_id | badge, bundle_id | bundle, op_id | op_seq?,
    qty?, result?, uid?, at? (epoch ms of an offline-queued scan).
    Missing op -> suggested; missing qty -> what the bundle still needs at that op."""
    data = data if isinstance(data, dict) else {}
    uid = core.clean(data.get("uid") or data.get("client_uid"), 64) or None
    if uid:
        ex = conn.execute("SELECT id FROM gio_scans WHERE client_uid=?", (uid,)).fetchone()
        if ex:
            return True, {"scan_id": ex["id"], "duplicate": True}
    result = core.clean(data.get("result"), 10).lower() or "good"
    if result not in SCAN_RESULTS:
        return False, "gio.capture.err.bad_result"
    if source not in ("camera", "manual", "device", "supervisor"):
        source = "manual"
    emp = _operator_by_id(conn, data.get("employee_id")) if data.get("employee_id") not in (None, "") \
        else core.find_operator(conn, data.get("badge"))
    if not emp:
        return False, "gio.capture.err.no_operator"
    b = _bundle(conn, data.get("bundle_id")) if data.get("bundle_id") not in (None, "") \
        else bundle_by_code(conn, data.get("bundle"))
    if not b:
        return False, "gio.capture.err.no_bundle"
    if b.get("status") == "rejected":
        return False, "gio.capture.err.bundle_rejected"
    ops = bundle_ops(conn, b)
    if not ops:
        return False, "gio.capture.err.no_bulletin"
    if data.get("op_id") not in (None, ""):
        oid = core.as_id(data.get("op_id"))
        op = next((o for o in ops if o["id"] == oid), None)
        if not op:
            return False, "gio.capture.err.op_not_in_bulletin"
    elif data.get("op_seq") not in (None, ""):
        seq = core.as_int(data.get("op_seq"), 0, 100000)
        op = next((o for o in ops if o["seq"] == seq), None)
        if not op:
            return False, "gio.capture.err.op_not_in_bulletin"
    else:
        op = suggest_op(conn, ops, emp["employee_id"])
        if not op:
            return False, "gio.capture.err.bundle_done"
    if op["remaining"] <= 0:
        return False, "gio.capture.err.op_done"
    if data.get("qty") in (None, ""):
        qty = op["remaining"]
    else:
        qty = core.as_int(data.get("qty"), 1, MAX_QTY)
        if qty is None:
            return False, "gio.capture.err.bad_qty"
        if qty > op["remaining"]:
            return False, "gio.capture.err.qty_over"
    lid = core.as_id(data.get("line_id")) or emp.get("line_id") or b.get("line_id")
    if not _line_ok(conn, lid):
        return False, "gio.err.no_line"
    ts, local_dt = _scan_time(data, source == "device" or str(data.get("queued") or "") in ("1", "true", "True"))
    wd, slot = core.work_date(local_dt), _book_slot(local_dt)
    try:
        cur = conn.execute(
            "INSERT INTO gio_scans (ts, work_date, hour_slot, line_id, order_id, bundle_id, op_id, employee_id, "
            "station, qty, result, source, device, client_uid, created_by, voided) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (ts, wd, slot, lid, b.get("order_id"), b["id"], op["id"], emp["employee_id"], emp.get("station"),
             qty, result, source, core.clean(device, 60) or None, uid, core.clean(by, 80)))
        sid = cur.lastrowid
        if result != "rework":   # two phones on one bundle at once: the later one must not overshoot
            used = conn.execute("SELECT COALESCE(SUM(qty),0) AS q FROM gio_scans WHERE bundle_id=? AND op_id=? "
                                "AND voided=0 AND result<>'rework'", (b["id"], op["id"])).fetchone()["q"]
            if int(used or 0) > op["cap"]:
                conn.rollback()
                return False, "gio.capture.err.qty_over"
        if not b.get("line_id"):
            conn.execute("UPDATE mes_bundles SET line_id=? WHERE id=? AND line_id IS NULL", (lid, b["id"]))
        conn.commit()
    except Exception:
        conn.rollback()
        ex = uid and conn.execute("SELECT id FROM gio_scans WHERE client_uid=?", (uid,)).fetchone()
        if ex:   # the same tap arrived twice at once: the unique uid kept one
            return True, {"scan_id": ex["id"], "duplicate": True}
        raise
    _after_scan(conn, b, lid, wd, slot, emp["employee_id"])
    return True, {"scan_id": sid, "qty": qty, "result": result, "op_id": op["id"], "op_name": op["name"],
                  "bundle_no": b["bundle_no"], "operator": emp["name"],
                  "remaining": op["remaining"] - (0 if result == "rework" else qty)}


def _after_scan(conn, b, line_id, wd, slot, employee_id):
    """Side effects that must never cost the floor its scan: each is isolated."""
    for fn in (lambda: _issue_to_sewing(conn, b),
               lambda: slot and sync(conn, line_id, wd, [slot, _prev_slot(slot)]),
               lambda: feed_piece_rate(conn, employee_id=employee_id)):
        try:
            fn()
        except Exception:
            conn.rollback()


def _issue_to_sewing(conn, b):
    """The first sewing scan proves the bundle left the cut room: book the move in
    the MES bundle ledger so WIP-by-section stays honest."""
    if (b.get("origin_section") or "cutting") != "cutting":
        return
    from app.mes import services as mes
    standing = mes._section_qty(conn, b, "cutting")
    if standing > 0:
        conn.commit()
        mes.move_bundle(b["id"], {"from_section": "cutting", "to_section": "sewing", "qty": standing,
                                  "operator": SCAN_BY}, {"username": SCAN_BY})


def recent_scans(conn, line_id=None, limit=10, by=None, manager=False):
    sql = ("SELECT s.id, s.ts, s.qty, s.result, s.created_by, s.voided, s.source, b.bundle_no, "
           "p.name AS op_name, p.seq, e.employee_name, e.employee_code FROM gio_scans s "
           "LEFT JOIN mes_bundles b ON b.id = s.bundle_id LEFT JOIN pln_ops p ON p.id = s.op_id "
           "LEFT JOIN prob_employees e ON e.id = s.employee_id WHERE s.work_date=?")
    args = [core.work_date()]
    if core.as_id(line_id):
        sql += " AND s.line_id=?"
        args.append(core.as_id(line_id))
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY s.id DESC LIMIT ?", args + [limit]).fetchall()]
    cut = _ago(UNDO_MIN)
    for r in rows:
        r["can_undo"] = not r["voided"] and (manager or (r["created_by"] == by and r["ts"] >= cut))
    return rows


def recent_json(rows):
    from app.timefmt import local
    return [{"id": r["id"], "at": local(r["ts"], 16, clt=False)[11:16], "qty": r["qty"], "result": r["result"],
             "bundle_no": r["bundle_no"], "op": "%s %s" % (r["seq"] or "", r["op_name"] or ""),
             "operator": r["employee_name"] or r["employee_code"], "voided": bool(r["voided"]),
             "can_undo": r["can_undo"]} for r in rows]


def void_scan(conn, scan_id, by, manager=False):
    """Undo = VOID (kept, flagged). Own scans within UNDO_MIN; gio_manage any scan."""
    s = conn.execute("SELECT * FROM gio_scans WHERE id=?", (core.as_id(scan_id) or 0,)).fetchone()
    if not s:
        return False, "gio.capture.err.no_scan"
    if s["voided"]:
        return False, "gio.capture.err.already_voided"
    if not manager:
        if (s["created_by"] or "") != by:
            return False, "gio.capture.err.not_yours"
        if s["ts"] < _ago(UNDO_MIN):
            return False, "gio.capture.err.too_late"
    now = core.now_utc()
    conn.execute("UPDATE gio_scans SET voided=1, voided_by=?, voided_at=? WHERE id=? AND voided=0",
                 (by, now, s["id"]))
    link = conn.execute("SELECT id, status FROM gio_capture_pr_links WHERE scan_id=?", (s["id"],)).fetchone()
    flagged = False
    if link and link["status"] in ("posted", "pending"):
        # people has no void path for ppl_piece_rate: flag it for HR instead of a silent payable
        conn.execute("UPDATE gio_capture_pr_links SET status='reversal_needed', reason=?, updated_at=? WHERE id=?",
                     (core.clean("voided by %s" % by, 120), now, link["id"]))
        flagged = True
    conn.commit()
    if s["hour_slot"]:
        try:
            sync(conn, s["line_id"], s["work_date"], [s["hour_slot"]])
        except Exception:
            conn.rollback()
    return True, "gio.capture.msg.voided_flag" if flagged else "gio.capture.msg.voided"


# ---------------------------------------------------------------- MES hourly sync
def output_seq(conn, line_id, ops):
    return core.output_seq(conn, line_id, ops)


def set_output_op(conn, line_id, seq, user):
    lid = core.as_id(line_id)
    if not _line_ok(conn, lid):
        return False, "gio.err.no_line"
    sq = core.as_int(seq, 0, 100000) if seq not in (None, "") else None
    if seq not in (None, "") and sq is None:
        return False, "gio.err.bad_value"
    now = core.now_utc()
    if conn.execute("SELECT 1 FROM gio_line_meta WHERE line_id=?", (lid,)).fetchone():
        conn.execute("UPDATE gio_line_meta SET output_op_seq=?, updated_by=?, updated_at=? WHERE line_id=?",
                     (sq, user, now, lid))
    else:
        conn.execute("INSERT INTO gio_line_meta (line_id, output_op_seq, updated_by, updated_at) VALUES (?,?,?,?)",
                     (lid, sq, user, now))
    conn.commit()
    return True, "gio.msg.saved"


def _sync_mark(conn, line_id, wd, slot, order_id, qty, status, detail=None):
    now = core.now_utc()
    if conn.execute("SELECT 1 FROM gio_capture_sync WHERE line_id=? AND work_date=? AND hour_slot=?",
                    (line_id, wd, slot)).fetchone():
        conn.execute("UPDATE gio_capture_sync SET order_id=?, qty=?, status=?, detail=?, updated_at=? "
                     "WHERE line_id=? AND work_date=? AND hour_slot=?",
                     (order_id, qty, status, detail, now, line_id, wd, slot))
    else:
        conn.execute("INSERT INTO gio_capture_sync (line_id, work_date, hour_slot, order_id, qty, status, detail, "
                     "updated_at) VALUES (?,?,?,?,?,?,?,?)", (line_id, wd, slot, order_id, qty, status, detail, now))


def _hour_target(ln, hours):
    """The line's per-hour target: the largest target already on an MES hour today,
    else the line's daily target spread over the slots."""
    typed = [int(r["target_qty"] or 0) for r in hours if int(r["target_qty"] or 0) > 0]
    return max(typed) if typed else int(round((core.as_int(ln.get("target_output"), 0, MAX_QTY, 0) or 0)
                                              / len(_slots())))


def sync(conn, line_id, work_date, slots=None):
    """Scan line -> mes_hourly: good pieces at the output operation per hour slot, via
    mes.save_hourly. A hand-typed hour (created_by is not gio-scan and it has an actual)
    is never overwritten: it is recorded as a conflict. A target-only hour is filled. Commits."""
    from app.mes import services as mes
    ln = core.line(conn, line_id)
    if not ln or ln["capture_mode"] != "scan":
        return {"synced": 0, "conflicts": []}
    lid, wd = ln["id"], str(work_date)[:10]
    want = {s for s in (slots or []) if s} or None
    per, outs, smvs = {}, {}, {}
    sql, args = ("SELECT id, hour_slot, order_id, op_id, employee_id, qty, result FROM gio_scans "
                 "WHERE line_id=? AND work_date=? AND voided=0 AND hour_slot IS NOT NULL"), [lid, wd]
    if want:   # after a scan only its hour(s) are re-counted, not the whole day
        sql += " AND hour_slot IN (%s)" % ",".join("?" * len(want))
        args += sorted(want)
    for r in conn.execute(sql, args).fetchall():
        oid = r["order_id"]
        if oid not in outs:
            ops = core.bulletin(conn, oid)
            seq = output_seq(conn, lid, ops)
            outs[oid] = {o["id"] for o in ops if o["seq"] == seq}
            smvs[oid] = round(sum(float(o["smv"] or 0) for o in ops), 3)
        p = per.setdefault(r["hour_slot"], {"good": 0, "emps": set(), "last": 0, "order": None})
        p["emps"].add(r["employee_id"])
        if r["op_id"] in outs[oid] and r["result"] == "good":
            p["good"] += int(r["qty"] or 0)
        if r["id"] > p["last"]:
            p["last"], p["order"] = r["id"], oid
    prev = {r["hour_slot"]: dict(r) for r in conn.execute(
        "SELECT hour_slot, qty, status, detail FROM gio_capture_sync WHERE line_id=? AND work_date=?", (lid, wd)).fetchall()}
    # an hour the scans wrote before whose scans were all voided goes back to 0
    for slot, pv in prev.items():
        if pv["status"] == "synced":
            per.setdefault(slot, {"good": 0, "emps": set(), "last": 0, "order": None})
    existing = {r["hour_slot"]: dict(r) for r in conn.execute(
        "SELECT * FROM mes_hourly WHERE line_id=? AND work_date=?", (lid, wd)).fetchall()}
    hr_target = _hour_target(ln, existing.values())
    # No target for the running hour, nor for one not started yet (an early-start scan
    # books into the first slot at 07:45): it would be bell-red forever (alert_sweep dedupes).
    now = core.local_now()
    nowk = now.strftime("%Y-%m-%d %H:%M")
    no_target = {s for s in _slots() if "%s %s" % (wd, s[:5]) > nowk}
    if wd == core.work_date(now):
        no_target.add(core.hour_slot(now))
    # MES operators = the line's present roster (+ anyone else who scanned that hour): on
    # long-cycle ops many operators have no scan inside a given clock hour.
    roster = core.present_today(conn, [r["employee_id"] for r in core.line_operators(conn, lid)], wd)
    synced, conflicts = 0, []
    for slot, p in sorted(per.items()):
        if slot not in _slots() or (want and slot not in want):
            continue
        ex = existing.get(slot)
        pv = prev.get(slot)
        # Not created by the scans: a hand-typed hour stays the supervisor's. A row that only
        # carries a target (actual 0, e.g. pushed targets) is ours to fill, and so is one we
        # filled before (a later hand edit of it is caught just below).
        if ex and (ex.get("created_by") or "") != SCAN_BY and int(ex.get("actual_qty") or 0) \
                and not (pv and (pv["status"] == "synced" or pv["detail"] == EDITED)):
            conflicts.append(slot)
            _sync_mark(conn, lid, wd, slot, p["order"], p["good"], "conflict", core.clean(ex.get("created_by"), 80))
            continue
        # A scan-made hour corrected later in the MES form keeps created_by gio-scan, but its
        # actual no longer equals what the sync wrote last: it is the supervisor's hour now.
        if ex and pv and (pv["detail"] == EDITED or (pv["status"] == "synced"
                                                     and int(pv["qty"] or 0) != int(ex.get("actual_qty") or 0))):
            conflicts.append(slot)
            _sync_mark(conn, lid, wd, slot, p["order"], p["good"], "conflict", EDITED)
            continue
        good = p["good"]
        order_id = p["order"] or (ex or {}).get("order_id")
        if ex and int(ex.get("actual_qty") or 0) == good and (ex.get("order_id") == order_id) \
                and not (slot not in no_target and int(ex.get("target_qty") or 0) == 0 and hr_target):
            _sync_mark(conn, lid, wd, slot, order_id, good, "synced")
            continue
        # The running hour carries no target until it is over: mes.alert_sweep bells a
        # red hour once (deduped forever), and a half-done hour is always red.
        if ex and int(ex.get("target_qty") or 0) > 0:
            target = int(ex["target_qty"])
        else:
            target = 0 if slot in no_target else hr_target
        data = {"line_id": lid, "work_date": wd, "hour_slot": slot, "order_id": order_id or "",
                "target_qty": target, "actual_qty": good,
                "reject_qty": min(int((ex or {}).get("reject_qty") or 0), good),
                "operators": len(roster | p["emps"]) or int((ex or {}).get("operators") or 0),
                "smv": smvs.get(order_id) or float((ex or {}).get("smv") or 0),
                "notes": (ex or {}).get("notes") or "Garments IO scans"}
        conn.commit()
        ok, msg = mes.save_hourly(data, {"username": SCAN_BY})
        if ok:
            synced += 1
        else:
            conflicts.append(slot)
        _sync_mark(conn, lid, wd, slot, order_id, good, "synced" if ok else "conflict", None if ok else msg)
    conn.commit()
    return {"synced": synced, "conflicts": conflicts}


# ------------------------------------------------------------------ piece rate
def _pr_minutes(conn, s, smv):
    """Paid minutes behind one scan: time since the operator's previous scan that
    day (or shift start), floored so the people plausibility cap (400 %) never
    refuses a real batch of scans, capped at PR_MAX_MIN.
    shortcut: elapsed-between-scans approximates minutes on the job; upgrade to
    punch-in/out windows (hrm_punches) once the floor clocks in per line."""
    from app.people.constants import MAX_EFFICIENCY_PCT
    prev = conn.execute("SELECT ts FROM gio_scans WHERE employee_id=? AND work_date=? AND voided=0 "
                        "AND (ts < ? OR (ts = ? AND id < ?)) ORDER BY ts DESC, id DESC LIMIT 1",
                        (s["employee_id"], s["work_date"], s["ts"], s["ts"], s["id"])).fetchone()
    start = _parse(prev["ts"]) if prev else _shift_start_utc(s["work_date"])
    end = _parse(s["ts"])
    elapsed = (end - start).total_seconds() / 60.0 if (start and end) else 0.0
    floor = float(s["qty"] or 0) * smv * 100.0 / MAX_EFFICIENCY_PCT * 1.01
    return round(max(1.0, floor, min(elapsed, PR_MAX_MIN)), 2)


def feed_piece_rate(conn, employee_id=None, older_than_min=UNDO_MIN, limit=300):
    """Good scans whose undo window has closed -> people.add_piece_rate, once each.
    Returns the number posted. Skips (with the people reason) what people refuses."""
    from app.people import services as people
    since = (date.fromisoformat(core.work_date()) - timedelta(days=PR_BACK_DAYS)).isoformat()
    sql = ("SELECT s.* FROM gio_scans s LEFT JOIN gio_capture_pr_links k ON k.scan_id = s.id "
           "WHERE k.id IS NULL AND s.voided=0 AND s.result='good' AND s.ts <= ? AND s.work_date >= ? "
           "AND s.employee_id IS NOT NULL AND s.op_id IS NOT NULL")
    args = [_ago(older_than_min), since]
    if core.as_id(employee_id):
        sql += " AND s.employee_id=?"
        args.append(core.as_id(employee_id))
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY s.ts, s.id LIMIT ?", args + [limit]).fetchall()]
    posted = 0
    for s in rows:
        now = core.now_utc()
        try:   # claim first: the UNIQUE scan_id is the never-twice guarantee
            conn.execute("INSERT INTO gio_capture_pr_links (scan_id, status, created_at, updated_at) "
                         "VALUES (?,?,?,?)", (s["id"], "pending", now, now))
            conn.commit()
        except Exception:
            conn.rollback()
            continue
        op = conn.execute("SELECT name, smv FROM pln_ops WHERE id=?", (s["op_id"],)).fetchone()
        smv = float((op["smv"] if op else 0) or 0)
        data = {"employee_id": s["employee_id"], "work_date": s["work_date"],
                "operation": op["name"] if op else None, "order_id": s["order_id"], "pieces": s["qty"],
                "smv": smv, "minutes_worked": _pr_minutes(conn, s, smv)}
        try:
            ok, res = people.add_piece_rate(data, {"username": SCAN_BY})
            if not ok and res == "duplicate_entry":   # same pieces + same minutes is a real second bundle here
                data["minutes_worked"] = round(data["minutes_worked"] + 0.01, 2)
                ok, res = people.add_piece_rate(data, {"username": SCAN_BY})
        except Exception:
            conn.rollback()
            ok, res = False, "error"
        if ok:
            # a scan voided while it was being posted stays 'reversal_needed' (HR must see it)
            conn.execute("UPDATE gio_capture_pr_links SET pr_id=?, updated_at=?, "
                         "status=CASE WHEN status='pending' THEN 'posted' ELSE status END WHERE scan_id=?",
                         (res, core.now_utc(), s["id"]))
            posted += 1
        else:
            conn.execute("UPDATE gio_capture_pr_links SET status='skipped', reason=?, updated_at=? WHERE scan_id=?",
                         (core.clean(res, 120), core.now_utc(), s["id"]))
        conn.commit()
    return posted


# ------------------------------------------------------------- line board / my line
def line_board(conn, line_id, wd=None):
    ln = core.line(conn, line_id)
    if not ln:
        return None
    today = core.work_date()
    wd = wd or today
    slot = core.hour_slot() if wd == today else None
    people = {r["employee_id"]: dict(r) for r in core.line_operators(conn, ln["id"])}
    stats = {}
    smv_cache = {}
    for r in conn.execute("SELECT employee_id, op_id, qty, result, ts, hour_slot FROM gio_scans "
                          "WHERE line_id=? AND work_date=? AND voided=0 ORDER BY ts, id", (ln["id"], wd)).fetchall():
        st = stats.setdefault(r["employee_id"], {"today": 0, "hour": 0, "earned": 0.0, "last_ts": None, "last_op": None})
        if r["result"] == "good":
            q = int(r["qty"] or 0)
            st["today"] += q
            if slot and r["hour_slot"] == slot:
                st["hour"] += q
            if r["op_id"] not in smv_cache:
                o = conn.execute("SELECT smv FROM pln_ops WHERE id=?", (r["op_id"] or 0,)).fetchone()
                smv_cache[r["op_id"]] = float((o["smv"] if o else 0) or 0)
            st["earned"] += q * smv_cache[r["op_id"]]
        st["last_ts"], st["last_op"] = r["ts"], r["op_id"]
    for eid in [e for e in stats if e and e not in people]:   # borrowed from another line today
        o = _operator_by_id(conn, eid)
        if o:
            people[eid] = {"employee_id": eid, "badge": o["badge"], "station": o["station"],
                           "employee_code": o["code"], "employee_name": o["name"], "borrowed": True}
    current = {}
    for r in conn.execute("SELECT employee_id, op_id, share_pct FROM gio_assignments WHERE work_date=? "
                          "AND line_id=? ORDER BY id", (wd, ln["id"])).fetchall():
        if float(r["share_pct"] if r["share_pct"] is not None else 100) > 0:
            current[r["employee_id"]] = r["op_id"]
    present = core.present_today(conn, list(people), wd)
    order_id = core.running_order(conn, ln["id"], wd)
    ops = core.bulletin(conn, order_id)
    names = {o["id"]: "%s %s" % (o["seq"], o["name"]) for o in ops}
    want = {v for v in list(current.values()) + [s["last_op"] for s in stats.values()] if v and v not in names}
    if want:
        q = ",".join("?" * len(want))
        for o in conn.execute(f"SELECT id, seq, name FROM pln_ops WHERE id IN ({q})", list(want)).fetchall():
            names[o["id"]] = "%s %s" % (o["seq"], o["name"])
    idle_cut = _ago(IDLE_MIN)
    # the first IDLE_MIN minutes of the shift nobody is idle yet (no scan yet is not idleness)
    warm = slot and _shift_start_utc(wd).strftime(_FMT) > idle_cut
    rows = []
    for eid, p in people.items():
        st = stats.get(eid, {})
        op_id = current.get(eid) or st.get("last_op")
        here = eid in present
        idle = bool(here and slot and not warm and (not st.get("last_ts") or st["last_ts"] < idle_cut))
        rows.append({"employee_id": eid, "name": p.get("employee_name"), "code": p.get("employee_code"),
                     "badge": p.get("badge"), "station": p.get("station"), "present": here, "idle": idle,
                     "borrowed": bool(p.get("borrowed")),
                     "hour": st.get("hour", 0), "today": st.get("today", 0), "earned": round(st.get("earned", 0.0), 1),
                     "op_id": op_id, "op_name": names.get(op_id), "last_ts": st.get("last_ts"),
                     "idle_min": _minutes_since(st["last_ts"]) if st.get("last_ts") else None})
    rows.sort(key=lambda r: (not r["idle"], not r["present"], r["station"] or "~", r["name"] or ""))
    return {"line": ln, "work_date": wd, "slot": slot, "rows": rows, "ops": ops, "order_id": order_id,
            "order": core.order_label(conn, order_id), "output_seq": output_seq(conn, ln["id"], ops),
            # present/absent = the line's own roster (as balance and floor count it); operators
            # borrowed from another line today are a separate "helping" count
            "kpi": {"present": sum(1 for r in rows if r["present"] and not r["borrowed"]),
                    "absent": sum(1 for r in rows if not r["present"] and not r["borrowed"]),
                    "helping": sum(1 for r in rows if r["borrowed"]),
                    "idle": sum(1 for r in rows if r["idle"]), "hour": sum(r["hour"] for r in rows),
                    "today": sum(r["today"] for r in rows)}}


def move_operator(conn, line_id, employee_id, op_id, user):
    """One tap: this operator now works operation X today (gio_assignments, manual).
    His other assignments for the day drop to share 0 — kept, not deleted."""
    ln = core.line(conn, line_id)
    if not ln:
        return False, "gio.err.no_line"
    emp = _operator_by_id(conn, employee_id)
    if not emp:
        return False, "gio.capture.err.no_operator"
    op = conn.execute("SELECT id, order_id FROM pln_ops WHERE id=?", (core.as_id(op_id) or 0,)).fetchone()
    if not op:
        return False, "gio.capture.err.op_not_in_bulletin"
    running = core.running_order(conn, ln["id"])
    if running and op["order_id"] != running:
        return False, "gio.capture.err.op_not_in_bulletin"
    wd, now = core.work_date(), core.now_utc()
    conn.execute("UPDATE gio_assignments SET share_pct=0 WHERE work_date=? AND employee_id=? AND op_id<>?",
                 (wd, emp["employee_id"], op["id"]))
    ex = conn.execute("SELECT id FROM gio_assignments WHERE work_date=? AND op_id=? AND employee_id=?",
                      (wd, op["id"], emp["employee_id"])).fetchone()
    if ex:
        conn.execute("UPDATE gio_assignments SET line_id=?, order_id=?, share_pct=100, source='manual', "
                     "created_by=?, created_at=? WHERE id=?", (ln["id"], op["order_id"], user, now, ex["id"]))
    else:
        conn.execute("INSERT INTO gio_assignments (work_date, line_id, order_id, op_id, employee_id, station, "
                     "share_pct, source, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (wd, ln["id"], op["order_id"], op["id"], emp["employee_id"], emp.get("station"), 100,
                      "manual", user, now))
    conn.commit()
    return True, "gio.capture.msg.moved"


def _in(conn, sql, ids):
    """Run sql with one IN (?,...) list of ids (<= a few hundred)."""
    ids = list(ids)
    if not ids:
        return []
    return conn.execute(sql.replace("(?)", "(" + ",".join("?" * len(ids)) + ")"), ids).fetchall()


def stuck_bundles(conn, line_id=None, minutes=STUCK_MIN, limit=200):
    """Bundles with no scan for `minutes` of SHIFT time that have not finished the line's
    output operation (and are not rejected/completed). Time off shift does not count:
    WIP that waited overnight is not stuck, and nothing is stuck while the floor is shut
    (else every WIP bundle would bell each evening and each morning).
    Batched: a handful of queries whatever the number of bundles (the sweep runs every 2 min)."""
    from app.timefmt import TZ
    now = _utc_now()
    local = now.astimezone(TZ)
    if core.hour_slot(local) is None:
        return []
    wd = core.work_date(local)
    floor = _shift_start_utc(wd)
    cut = now - timedelta(minutes=minutes)
    if floor > cut:
        return []
    since = (date.fromisoformat(wd) - timedelta(days=STUCK_DAYS)).isoformat()
    lid = core.as_id(line_id)
    sql = ("SELECT bundle_id, MAX(id) AS last_id, MAX(ts) AS last_ts FROM gio_scans "
           "WHERE voided=0 AND work_date>=? AND bundle_id IS NOT NULL")
    args = [since]
    if lid:   # filter in SQL: a Python filter after LIMIT lost this line's bundles behind other lines'
        sql += " AND bundle_id IN (SELECT bundle_id FROM gio_scans WHERE line_id=? AND work_date>=? AND voided=0)"
        args += [lid, since]
    rows = conn.execute(sql + " GROUP BY bundle_id HAVING MAX(ts) < ? ORDER BY MAX(ts) LIMIT ?",
                        args + [cut.strftime(_FMT), limit]).fetchall()
    if not rows:
        return []
    last_line = {r["id"]: r["line_id"] for r in _in(conn, "SELECT id, line_id FROM gio_scans WHERE id IN (?)",
                                                     [r["last_id"] for r in rows])}
    bids = [r["bundle_id"] for r in rows]
    bundles = {r["id"]: dict(r) for r in _in(conn, "SELECT * FROM mes_bundles WHERE id IN (?)", bids)}
    done = {}
    for r in _in(conn, "SELECT bundle_id, op_id, result, COALESCE(SUM(qty),0) AS q FROM gio_scans "
                       "WHERE voided=0 AND bundle_id IN (?) GROUP BY bundle_id, op_id, result", bids):
        done.setdefault(r["bundle_id"], {}).setdefault(r["op_id"], {})[r["result"]] = int(r["q"] or 0)
    bulletins, seqs, out = {}, {}, []
    for r in rows:
        ln = last_line.get(r["last_id"])
        if lid and ln != lid:
            continue
        b = bundles.get(r["bundle_id"])
        if not b or b.get("status") in ("completed", "rejected"):
            continue
        oid = b.get("order_id")
        if oid not in bulletins:
            bulletins[oid] = core.bulletin(conn, oid)
        ops = _progress([dict(o) for o in bulletins[oid]], done.get(b["id"], {}), b.get("qty"))
        if (ln, oid) not in seqs:
            seqs[(ln, oid)] = output_seq(conn, ln, ops)
        out_op = next((o for o in ops if o["seq"] == seqs[(ln, oid)]), None)
        if not out_op or out_op["remaining"] <= 0:
            continue
        nxt = next((o for o in ops if o["remaining"] > 0), None)
        waited_from = max(_parse(r["last_ts"]) or floor, floor)
        out.append({"bundle_id": b["id"], "bundle_no": b["bundle_no"], "line_id": ln, "last_ts": r["last_ts"],
                    "minutes": int((now - waited_from).total_seconds() // 60), "qty": b.get("qty"),
                    "next_op": "%s %s" % (nxt["seq"], nxt["name"]) if nxt else None})
    return out


def my_line(conn, line_id):
    from app.mes import services as mes
    board = line_board(conn, line_id)
    if not board:
        return None
    lid, wd, slot = board["line"]["id"], board["work_date"], board["slot"]
    hours = [dict(r) for r in conn.execute(
        "SELECT hour_slot, target_qty, actual_qty, reject_qty, created_by FROM mes_hourly "
        "WHERE line_id=? AND work_date=? ORDER BY hour_slot", (lid, wd)).fetchall()]
    hr = next((h for h in hours if h["hour_slot"] == slot), None) or {}
    # the running hour has no MES target yet (sync writes 0 until it is over): use the line's
    # hourly target, and count only the part of it that has elapsed in the day's target
    h_target = int(hr.get("target_qty") or 0) or (_hour_target(board["line"], hours) if slot else 0)
    h_actual = int(hr.get("actual_qty") or 0)
    now = core.local_now()
    # "target so far": hours not started yet (an early-start scan's first slot) count nothing
    nowk = now.strftime("%Y-%m-%d %H:%M")
    t_target = sum(int(h["target_qty"] or 0) for h in hours
                   if h["hour_slot"] != slot and "%s %s" % (wd, h["hour_slot"][:5]) <= nowk) \
        + (int(round(h_target * (now.minute * 60 + now.second) / 3600.0)) if slot else 0)
    t_actual = sum(int(h["actual_qty"] or 0) for h in hours)
    ranked = sorted([r for r in board["rows"] if r["today"] > 0], key=lambda r: -r["earned"])
    conflicts = [dict(r) for r in conn.execute(
        "SELECT hour_slot, detail FROM gio_capture_sync WHERE line_id=? AND work_date=? AND status='conflict' "
        "ORDER BY hour_slot", (lid, wd)).fetchall()]
    return {"board": board, "hour": {"target": h_target, "actual": h_actual, "rag": mes.rag_for(h_actual, h_target),
                                     "pct": mes.achievement(h_actual, h_target) if h_target else None},
            "day": {"target": t_target, "actual": t_actual, "rag": mes.rag_for(t_actual, t_target),
                    "pct": mes.achievement(t_actual, t_target) if t_target else None},
            "top": ranked[:3], "bottom": ranked[-3:][::-1] if len(ranked) > 3 else [],
            "stuck": stuck_bundles(conn, lid), "conflicts": conflicts}


def default_line(conn, username, want=None):
    """?line= when valid, else the user's own line, else the first scan line, else any."""
    ls = core.lines(conn)
    ids = {r["id"] for r in ls}
    w = core.as_id(want)
    if w and w in ids:
        return w
    mine = core.user_lines(conn, username)
    if mine:
        return mine[0]["id"]
    scan = [r for r in ls if r["capture_mode"] == "scan"]
    return (scan or ls or [{"id": None}])[0]["id"]


def bundle_detail(conn, bundle_id):
    b = _bundle(conn, bundle_id)
    if not b:
        return None
    scans = [dict(r) for r in conn.execute(
        "SELECT s.id, s.ts, s.qty, s.result, s.voided, s.source, p.seq, p.name AS op_name, e.employee_name, "
        "e.employee_code, l.name AS line_name FROM gio_scans s LEFT JOIN pln_ops p ON p.id = s.op_id "
        "LEFT JOIN prob_employees e ON e.id = s.employee_id LEFT JOIN production_lines l ON l.id = s.line_id "
        "WHERE s.bundle_id=? ORDER BY s.id DESC LIMIT 60", (b["id"],)).fetchall()]
    lay = conn.execute("SELECT lay_no FROM cut_lays WHERE id=?", (b.get("lay_id") or 0,)).fetchone()
    return {"b": b, "ops": bundle_ops(conn, b), "scans": scans, "order": core.order_label(conn, b.get("order_id")),
            "lay_no": lay["lay_no"] if lay else None}


def pr_flags(conn):
    return [dict(r) for r in conn.execute(
        "SELECT k.scan_id, k.pr_id, k.reason, k.updated_at, s.qty, s.work_date, e.employee_code, e.employee_name "
        "FROM gio_capture_pr_links k JOIN gio_scans s ON s.id = k.scan_id "
        "LEFT JOIN prob_employees e ON e.id = s.employee_id WHERE k.status='reversal_needed' "
        "ORDER BY k.id DESC LIMIT 100").fetchall()]
