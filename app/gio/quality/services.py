"""
Garments IO — Quality lane (QMS on the floor).

One piece at a time: an inspector taps Pass, or taps the spot on the garment and the
defect. Every piece lands in gio_qc_pieces (+ gio_qc_piece_defects) and is rolled up
into the quality module through its own services — one qc_inspections row per line /
day / hour / stage that this lane owns, counts re-set absolutely on every piece, each
defect added once (qc_defects.zone filled) — so /quality's reports stay whole.

Maths (same definitions as app.quality.services.metrics, which is reused):
    DHU = defects / pieces checked * 100        RFT = pieces with no defect / checked * 100
Operator quality score = 100 - 5 x weighted DHU (minor 1, major 2, critical 5), floor 0.
Rework minutes = per rework defect, the SMV of the operation that must redo it
(that op, else the order bulletin's mean op SMV).
"""
from datetime import date, datetime, timedelta, timezone

from app.gio import core

STAGES = ("inline", "endline")
RESULTS = ("pass", "defect", "reject")
CATEGORIES = ("stitching", "fabric", "measurement", "wash", "trim", "other")
SEVERITIES = ("minor", "major", "critical")
CAPA_STATUSES = ("open", "in_progress", "done", "verified")
CAPA_SOURCES = ("code", "line", "order", "other")
QC_STAGE = {"inline": "sewing_inline", "endline": "end_line"}
SEV_WEIGHT = {"minor": 1, "major": 2, "critical": 5}
MAX_DEFECTS_PER_PIECE = 10
MIN_PIECES_LINE_ALERT = 10       # a DHU over 3 pieces is noise, not a signal
MIN_PIECES_OPERATOR_ALERT = 20
MAX_RANGE_DAYS = 366
HOUR_LOT = 500                   # the hour's lot as /quality sees it (AQL 2.5 -> n 50, Ac 3)

# Garment -> view -> zones. The SVG partials (templates/gio/quality/_sil_*.html)
# draw exactly these ids; the self-test holds them in step.
ZONES = {
    "jeans": {"front": ["waistband", "belt_loops", "fly", "front_pocket_l", "front_pocket_r",
                        "front_panel_l", "front_panel_r", "side_seam_l", "side_seam_r",
                        "inseam_l", "inseam_r", "hem_l", "hem_r"],
              "back": ["waistband", "belt_loops", "yoke", "back_rise", "back_pocket_l", "back_pocket_r",
                       "back_panel_l", "back_panel_r", "side_seam_l", "side_seam_r",
                       "inseam_l", "inseam_r", "hem_l", "hem_r"]},
    "shirt": {"front": ["collar", "placket", "front_l", "front_r", "pocket", "sleeve_l", "sleeve_r",
                        "cuff_l", "cuff_r", "hem"],
              "back": ["collar", "yoke", "back", "sleeve_l", "sleeve_r", "cuff_l", "cuff_r", "hem"]},
    "jacket": {"front": ["collar", "placket", "front_l", "front_r", "chest_pocket_l", "chest_pocket_r",
                         "sleeve_l", "sleeve_r", "cuff_l", "cuff_r", "waistband"]},
    "tee": {"front": ["neckline", "shoulder_l", "shoulder_r", "sleeve_l", "sleeve_r", "front",
                      "side_seam_l", "side_seam_r", "hem"]},
}
ZONE_EN = {
    "waistband": "Waistband", "belt_loops": "Belt loops", "fly": "Fly / zip",
    "front_pocket_l": "Front pocket left", "front_pocket_r": "Front pocket right",
    "front_panel_l": "Front panel left", "front_panel_r": "Front panel right",
    "back_pocket_l": "Back pocket left", "back_pocket_r": "Back pocket right",
    "back_panel_l": "Back panel left", "back_panel_r": "Back panel right",
    "yoke": "Yoke", "back_rise": "Back rise", "side_seam_l": "Side seam left",
    "side_seam_r": "Side seam right", "inseam_l": "Inseam left", "inseam_r": "Inseam right",
    "hem_l": "Hem left", "hem_r": "Hem right", "collar": "Collar", "placket": "Placket",
    "front_l": "Front left", "front_r": "Front right", "pocket": "Pocket", "sleeve_l": "Sleeve left",
    "sleeve_r": "Sleeve right", "cuff_l": "Cuff left", "cuff_r": "Cuff right", "back": "Back",
    "hem": "Hem", "chest_pocket_l": "Chest pocket left", "chest_pocket_r": "Chest pocket right",
    "neckline": "Neckline", "shoulder_l": "Shoulder left", "shoulder_r": "Shoulder right",
    "front": "Front",
}
# shortcut: zone -> bulletin operation by keyword in the op name; upgrade to an explicit
# zone column on pln_ops when engineering maintains one.
ZONE_OPS = {
    "waistband": ("waistband", "waist"), "belt_loops": ("loop", "bartack"), "fly": ("fly", "zip"),
    "front_pocket": ("front pocket",), "back_pocket": ("back pocket",), "yoke": ("yoke",),
    "back_rise": ("rise", "seat"), "side_seam": ("side seam",), "inseam": ("inseam", "inside leg"),
    "hem": ("hem",), "collar": ("collar",), "placket": ("placket", "button"), "cuff": ("cuff",),
    "sleeve": ("sleeve",), "pocket": ("pocket",), "chest_pocket": ("pocket",),
    "neckline": ("neck", "rib"), "shoulder": ("shoulder",), "front_panel": ("front",),
    "back_panel": ("back",), "front": ("front",), "back": ("back",),
}


def garment_of(line_row):
    g = (line_row or {}).get("garment_type") or "jeans"
    return g if g in ZONES else "jeans"


def zones_for(garment):
    out = []
    for v in ZONES.get(garment, ZONES["jeans"]).values():
        out.extend(z for z in v if z not in out)
    return out


def _qcs():
    from app.quality import services as qcs
    return qcs


def _metrics(units, defective, defects):
    return _qcs().metrics(units, defective, defects)


def slot_now(dt=None):
    """MES hour slot, or the clock hour (overtime keeps its own slot)."""
    dt = dt or core.local_now()
    return core.hour_slot(dt) or "%02d:00-%02d:00" % (dt.hour, dt.hour + 1)


def _iso(v):
    try:
        return date.fromisoformat(str(v or "").strip()[:10]).isoformat()
    except ValueError:
        return None


def _ago_utc(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------- defect codes
def codes(conn, active_only=True):
    q = "SELECT * FROM gio_defect_codes"
    if active_only:
        q += " WHERE active=1"
    return [dict(r) for r in conn.execute(q + " ORDER BY sort, code").fetchall()]


def code_map(conn):
    return {r["code"]: r for r in codes(conn, active_only=False)}


def canonical_codes(conn):
    """quality DEFECT_TYPES value -> the first active code that maps to it."""
    out = {}
    for r in codes(conn, active_only=False):
        out.setdefault(r["qc_type"], r["code"])
    return out


def save_code(conn, data, user, code_id=None):
    from app.quality.constants import DEFECT_SECTIONS, DEFECT_TYPES
    code = core.norm_code(data.get("code"))[:12]
    vals = {"name_en": core.clean(data.get("name_en"), 120), "name_ar": core.clean(data.get("name_ar"), 120),
            "name_tr": core.clean(data.get("name_tr"), 120), "category": core.clean(data.get("category"), 20),
            "severity": core.clean(data.get("severity"), 10),
            "default_zone": core.clean(data.get("default_zone"), 30) or None,
            "qc_type": core.clean(data.get("qc_type"), 60), "qc_section": core.clean(data.get("qc_section"), 20) or None,
            "sort": core.as_int(data.get("sort"), 0, 99999, 0),
            "active": 1 if str(data.get("active") or "") in ("1", "on", "true") else 0}
    if not vals["name_en"] or not vals["name_ar"] or not vals["name_tr"]:
        return False, "gio.quality.err.names"
    if (vals["category"] not in CATEGORIES or vals["severity"] not in SEVERITIES
            or vals["qc_type"] not in DEFECT_TYPES
            or (vals["qc_section"] and vals["qc_section"] not in DEFECT_SECTIONS)
            or (vals["default_zone"] and vals["default_zone"] not in ZONE_EN)):
        return False, "gio.err.bad_value"
    now = core.now_utc()
    cols = list(vals)
    if code_id:
        cid = core.as_id(code_id)
        if not cid or not conn.execute("SELECT 1 FROM gio_defect_codes WHERE id=?", (cid,)).fetchone():
            return False, "gio.quality.err.no_code"
        conn.execute("UPDATE gio_defect_codes SET " + ", ".join(c + "=?" for c in cols) +
                     ", updated_by=?, updated_at=? WHERE id=?",
                     [vals[c] for c in cols] + [user, now, cid])
        return True, "gio.msg.saved"
    if not code or not code.replace("-", "").isalnum():
        return False, "gio.quality.err.code"
    if conn.execute("SELECT 1 FROM gio_defect_codes WHERE code=?", (code,)).fetchone():
        return False, "gio.quality.err.code_taken"
    vals["active"] = 1
    conn.execute("INSERT INTO gio_defect_codes (code, " + ", ".join(cols) + ", updated_by, updated_at) "
                 "VALUES (" + ",".join("?" * (len(cols) + 3)) + ")",
                 [code] + [vals[c] for c in cols] + [user, now])
    return True, "gio.msg.saved"


def zone_freq(conn, line_id=None, days=30):
    """{zone: {code: n}} over the last `days` — orders the picker, most frequent first."""
    since = (core.local_now().date() - timedelta(days=days)).isoformat()
    q = ("SELECT d.zone, d.code, COUNT(*) AS n FROM gio_qc_piece_defects d "
         "JOIN gio_qc_pieces p ON p.id=d.piece_id WHERE p.voided=0 AND p.work_date>=?")
    args = [since]
    if line_id:
        q += " AND p.line_id=?"
        args.append(line_id)
    out = {}
    for r in conn.execute(q + " GROUP BY d.zone, d.code", args).fetchall():
        out.setdefault(r["zone"] or "", {})[r["code"]] = r["n"]
    return out


# ------------------------------------------------------------------- attribution
def attribute(conn, line_id, order_id, wd, zone):
    """End-line defect -> (op_id, employee_id): the bulletin op the zone belongs to
    (heaviest SMV among the keyword matches) and who sits on it today."""
    if not zone or not order_id:
        return None, None
    base = zone[:-2] if zone.endswith(("_l", "_r")) else zone
    keys = ZONE_OPS.get(base) or ZONE_OPS.get(zone) or ()
    ops = core.bulletin(conn, order_id)
    hit = None
    for k in keys:
        m = [o for o in ops if k in (o["name"] or "").lower()]
        if m:
            hit = max(m, key=lambda o: float(o["smv"] or 0))
            break
    if not hit:
        return None, None
    r = conn.execute("SELECT employee_id FROM gio_assignments WHERE work_date=? AND line_id=? AND op_id=? "
                     "ORDER BY share_pct DESC, id LIMIT 1", (wd, line_id, hit["id"])).fetchone()
    return hit["id"], (r["employee_id"] if r else None)


def operator_op_today(conn, employee_id, line_id, wd=None):
    r = conn.execute("SELECT op_id FROM gio_assignments WHERE work_date=? AND employee_id=? AND line_id=? "
                     "ORDER BY share_pct DESC, id LIMIT 1",
                     (wd or core.work_date(), employee_id, line_id)).fetchone()
    return r["op_id"] if r else None


def lookup(conn, code, line_id=None):
    """A scanned code -> a bundle (sets order) or an operator (sets op for inline)."""
    c = core.norm_code(code)
    if not c:
        return None
    b = conn.execute("SELECT id, bundle_no, order_id, size, color, qty FROM mes_bundles WHERE UPPER(bundle_no)=?",
                     (c,)).fetchone()
    if b:
        lab = core.order_label(conn, b["order_id"]) if b["order_id"] else None
        return {"kind": "bundle", "bundle_id": b["id"], "bundle_no": b["bundle_no"], "order_id": b["order_id"],
                "order_no": (lab or {}).get("order_no"), "size": b["size"], "color": b["color"]}
    op = core.find_operator(conn, c)
    if op:
        return {"kind": "operator", "employee_id": op["employee_id"], "code": op["code"], "name": op["name"],
                "op_id": operator_op_today(conn, op["employee_id"], line_id) if line_id else None}
    return None


# ------------------------------------------------------------------- the tally
def hour_counters(conn, line_id, stage, wd=None, slot=None):
    wd, slot = wd or core.work_date(), slot or slot_now()
    r = conn.execute(
        "SELECT COUNT(*) AS checked, "
        "COALESCE(SUM(CASE WHEN result<>'pass' THEN 1 ELSE 0 END),0) AS defective, "
        "COALESCE(SUM(CASE WHEN result='reject' THEN 1 ELSE 0 END),0) AS rejects "
        "FROM gio_qc_pieces WHERE line_id=? AND stage=? AND work_date=? AND hour_slot=? AND voided=0",
        (line_id, stage, wd, slot)).fetchone()
    d = conn.execute(
        "SELECT COUNT(*) AS n FROM gio_qc_piece_defects d JOIN gio_qc_pieces p ON p.id=d.piece_id "
        "WHERE p.line_id=? AND p.stage=? AND p.work_date=? AND p.hour_slot=? AND p.voided=0",
        (line_id, stage, wd, slot)).fetchone()["n"]
    m = _metrics(r["checked"], r["defective"], d)
    return {"slot": slot, "checked": int(r["checked"] or 0), "defective": int(r["defective"] or 0),
            "rejects": int(r["rejects"] or 0), "defects": int(d or 0), "dhu": m["dhu"], "rft": m["rft"]}


def record_piece(conn, data, user):
    """One inspected piece (or more defects on the last one). -> (ok, payload | i18n key)."""
    uname = (user or {}).get("username")
    ln = core.line(conn, data.get("line_id"))
    if not ln:
        return False, "gio.err.no_line"
    stage = core.clean(data.get("stage"), 10)
    result = core.clean(data.get("result"), 10) or "pass"
    if stage not in STAGES or result not in RESULTS:
        return False, "gio.err.bad_value"
    raw = data.get("defects") or []
    if not isinstance(raw, list) or len(raw) > MAX_DEFECTS_PER_PIECE:
        return False, "gio.err.bad_value"
    cmap = code_map(conn)
    allowed = set(zones_for(garment_of(ln)))
    defects = []
    for d in raw:
        if not isinstance(d, dict):
            return False, "gio.err.bad_value"
        code = core.norm_code(d.get("code"))
        zone = core.clean(d.get("zone"), 30) or None
        if code not in cmap or not cmap[code]["active"]:
            return False, "gio.quality.err.no_code"
        if zone and zone not in allowed:
            return False, "gio.quality.err.zone"
        defects.append((code, zone, cmap[code]["severity"]))
    if (result == "pass") != (not defects):
        return False, "gio.quality.err.result"
    uid = core.clean(data.get("client_uid"), 64) or None
    if uid:
        dup = _dup(conn, uid)
        if dup:   # a double tap / retry — already applied
            return True, dup
    wd, slot, now = core.work_date(), slot_now(), core.now_utc()

    append_to = core.as_id(data.get("piece_id"))
    if append_to:
        p = conn.execute("SELECT * FROM gio_qc_pieces WHERE id=? AND voided=0", (append_to,)).fetchone()
        if (not p or p["inspector"] != uname or p["work_date"] != wd or p["line_id"] != ln["id"]
                or not defects):
            return False, "gio.quality.err.piece"
        n = conn.execute("SELECT COUNT(*) AS c FROM gio_qc_piece_defects WHERE piece_id=?",
                         (p["id"],)).fetchone()["c"]
        if n + len(defects) > MAX_DEFECTS_PER_PIECE:
            return False, "gio.err.bad_value"
        new_res = "reject" if "reject" in (p["result"], result) else "defect"
        conn.execute("UPDATE gio_qc_pieces SET result=? WHERE id=?", (new_res, p["id"]))
        piece = dict(p)
    else:
        order_id = core.as_id(data.get("order_id"))
        if order_id and not conn.execute("SELECT 1 FROM ord_orders WHERE id=?", (order_id,)).fetchone():
            order_id = None
        bundle_id = core.as_id(data.get("bundle_id"))
        if bundle_id:
            b = conn.execute("SELECT id, order_id FROM mes_bundles WHERE id=?", (bundle_id,)).fetchone()
            if not b:
                return False, "gio.quality.err.bundle"
            order_id = b["order_id"] or order_id
        order_id = order_id or core.running_order(conn, ln["id"])
        op_id = emp_id = None
        if stage == "inline":
            op_id = core.as_id(data.get("op_id"))
            if op_id:
                o = conn.execute("SELECT order_id FROM pln_ops WHERE id=?", (op_id,)).fetchone()
                if not o:
                    return False, "gio.quality.err.op"
                if order_id and o["order_id"] != order_id:   # an op from another order's bulletin
                    return False, "gio.quality.err.op_order"
                order_id = o["order_id"]
            emp_id = core.as_id(data.get("employee_id"))
            if emp_id and not core.employee(conn, emp_id):
                return False, "gio.quality.err.operator"
            if emp_id and not op_id:
                op_id = operator_op_today(conn, emp_id, ln["id"], wd)
        try:
            cur = conn.execute(
                "INSERT INTO gio_qc_pieces (ts, work_date, hour_slot, line_id, order_id, bundle_id, stage, op_id, "
                "employee_id, inspector, result, client_uid) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, wd, slot, ln["id"], order_id, bundle_id, stage, op_id, emp_id, uname, result, uid))
        except Exception:   # the same uid landed a moment ago (unique index): answer as a retry
            conn.rollback()
            dup = _dup(conn, uid) if uid else None
            return (True, dup) if dup else (False, "gio.err.bad_value")
        piece = {"id": cur.lastrowid, "line_id": ln["id"], "order_id": order_id, "stage": stage,
                 "op_id": op_id, "employee_id": emp_id, "work_date": wd, "hour_slot": slot}
    for i, (code, zone, sev) in enumerate(defects):
        if piece["stage"] == "inline" and (piece["op_id"] or piece["employee_id"]):
            aop, aemp = piece["op_id"], piece["employee_id"]
        else:
            aop, aemp = attribute(conn, piece["line_id"], piece["order_id"], piece["work_date"], zone)
        # the request's uid rides on its first defect, so a retried "add another defect" applies once
        conn.execute("INSERT INTO gio_qc_piece_defects (piece_id, code, zone, severity, op_id, employee_id, "
                     "client_uid, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (piece["id"], code, zone, sev, aop, aemp, uid if i == 0 else None, now))
    conn.commit()
    sync_rollup(conn, piece["line_id"], piece["work_date"], piece["hour_slot"], piece["stage"], user)
    return True, {"piece_id": piece["id"],
                  "counters": hour_counters(conn, piece["line_id"], piece["stage"],
                                            piece["work_date"], piece["hour_slot"])}


def _dup(conn, uid):
    """A request already applied (double tap / retry) -> its answer, else None."""
    r = conn.execute("SELECT id FROM gio_qc_pieces WHERE client_uid=?", (uid,)).fetchone() or \
        conn.execute("SELECT piece_id AS id FROM gio_qc_piece_defects WHERE client_uid=?", (uid,)).fetchone()
    if not r:
        return None
    p = conn.execute("SELECT * FROM gio_qc_pieces WHERE id=?", (r["id"],)).fetchone()
    return {"piece_id": p["id"], "dup": True,
            "counters": hour_counters(conn, p["line_id"], p["stage"], p["work_date"], p["hour_slot"])}


def void_piece(conn, piece_id, user, manager=False):
    """Undo a mis-tap: the piece is kept, flagged; /quality counts follow."""
    p = conn.execute("SELECT * FROM gio_qc_pieces WHERE id=?", (core.as_id(piece_id) or 0,)).fetchone()
    if not p or p["voided"]:
        return False, "gio.quality.err.piece"
    if not manager and (p["inspector"] != user.get("username") or p["work_date"] != core.work_date()):
        return False, "gio.err.forbidden"
    conn.execute("UPDATE gio_qc_pieces SET voided=1, voided_by=?, voided_at=? WHERE id=?",
                 (user.get("username"), core.now_utc(), p["id"]))
    # The rolled-up qc_defects rows stay (never deleted); qty 0 takes them out of every sum.
    for r in conn.execute("SELECT qc_defect_id FROM gio_qc_piece_defects WHERE piece_id=? "
                          "AND qc_defect_id IS NOT NULL AND qc_defect_id<>0", (p["id"],)).fetchall():
        conn.execute("UPDATE qc_defects SET qty=0, notes=? WHERE id=?",
                     ("Garments IO: voided by %s" % user.get("username"), r["qc_defect_id"]))
    conn.commit()
    sync_rollup(conn, p["line_id"], p["work_date"], p["hour_slot"], p["stage"], user)
    return True, {"piece_id": p["id"],
                  "counters": hour_counters(conn, p["line_id"], p["stage"], p["work_date"], p["hour_slot"])}


def sync_rollup(conn, line_id, wd, slot, stage, user):
    """Make /quality agree with the tally for one line/day/hour/stage. Idempotent and
    self-healing: counts are set absolutely, each defect is pushed once (qc_defect_id).
    The quality services open their own connection, so ours is committed first."""
    try:
        _sync(conn, line_id, wd, slot, stage, user)
        return True
    except Exception:
        conn.rollback()
        return False


def _sync(conn, line_id, wd, slot, stage, user):
    qcs = _qcs()
    row = conn.execute("SELECT * FROM gio_qc_rollup WHERE line_id=? AND work_date=? AND hour_slot=? AND stage=?",
                       (line_id, wd, slot, stage)).fetchone()
    mine = False
    if not row:
        try:   # claim the hour first, so two inspectors never create two inspections
            conn.execute("INSERT INTO gio_qc_rollup (line_id, work_date, hour_slot, stage, created_at) "
                         "VALUES (?,?,?,?,?)", (line_id, wd, slot, stage, core.now_utc()))
            conn.commit()
            mine = True
        except Exception:
            conn.rollback()
        row = conn.execute("SELECT * FROM gio_qc_rollup WHERE line_id=? AND work_date=? AND hour_slot=? "
                           "AND stage=?", (line_id, wd, slot, stage)).fetchone()
    iid = row["inspection_id"]
    if not iid:
        if not mine and row["created_at"] and row["created_at"] > _ago_utc(2):
            return   # another request is creating it right now; the next piece syncs
        ln = core.line(conn, line_id) or {}
        oid = conn.execute("SELECT order_id FROM gio_qc_pieces WHERE line_id=? AND work_date=? AND hour_slot=? "
                           "AND stage=? AND order_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                           (line_id, wd, slot, stage)).fetchone()
        iid = qcs.create_inspection({
            "order_id": oid["order_id"] if oid else None, "stage": QC_STAGE[stage], "lot_size": HOUR_LOT,
            "aql": 2.5, "units_inspected": 0, "defective_units": 0, "inspection_date": wd,
            "inspector": (user or {}).get("username"),
            "notes": "Garments IO tally · %s · %s · %s" % (ln.get("name") or line_id, slot, stage)}, user)
        conn.execute("UPDATE gio_qc_rollup SET inspection_id=? WHERE id=?", (iid, row["id"]))
        conn.commit()
    c = conn.execute("SELECT COUNT(*) AS u, COALESCE(SUM(CASE WHEN result<>'pass' THEN 1 ELSE 0 END),0) AS d "
                     "FROM gio_qc_pieces WHERE line_id=? AND work_date=? AND hour_slot=? AND stage=? AND voided=0",
                     (line_id, wd, slot, stage)).fetchone()
    # The hour is a 100% tally; its line alerts go to the supervisor from sweep(), so the
    # AQL lot bell is pre-acknowledged instead of ringing for every hour.
    conn.execute("UPDATE qc_inspections SET fail_alerted=1 WHERE id=?", (iid,))
    conn.commit()
    qcs.record_result(iid, c["u"] or 0, c["d"] or 0, user)
    cmap = code_map(conn)
    pend = conn.execute(
        "SELECT d.id, d.code, d.zone, d.severity, d.qc_defect_id FROM gio_qc_piece_defects d "
        "JOIN gio_qc_pieces p ON p.id=d.piece_id "
        "WHERE p.line_id=? AND p.work_date=? AND p.hour_slot=? AND p.stage=? AND p.voided=0 "
        "AND (d.qc_defect_id IS NULL OR d.qc_defect_id=0) ORDER BY d.id", (line_id, wd, slot, stage)).fetchall()
    for d in pend:
        cd = cmap.get(d["code"]) or {}
        note = "Garments IO #%d %s" % (d["id"], d["code"])
        q = conn.execute("SELECT id FROM qc_defects WHERE inspection_id=? AND notes=? ORDER BY id LIMIT 1",
                         (iid, note)).fetchone()
        if not q:
            if d["qc_defect_id"] == 0:
                continue   # claimed by a request pushing it right now; linked on a later sync
            # Claim before pushing: two inspectors on one line/hour would otherwise both push it.
            if conn.execute("UPDATE gio_qc_piece_defects SET qc_defect_id=0 WHERE id=? AND qc_defect_id IS NULL",
                            (d["id"],)).rowcount != 1:
                conn.rollback()
                continue
            conn.commit()
            try:
                ok, _ = qcs.add_defect(iid, {"defect_type": cd.get("qc_type") or "Other",
                                             "section": cd.get("qc_section"),
                                             "severity": d["severity"] or cd.get("severity") or "minor", "qty": 1,
                                             "notes": note}, user)
            except Exception:
                ok = False   # e.g. no DB connection: release the claim so the next sync pushes it
            if not ok:
                conn.execute("UPDATE gio_qc_piece_defects SET qc_defect_id=NULL WHERE id=?", (d["id"],))
                conn.commit()
                continue
            q = conn.execute("SELECT id FROM qc_defects WHERE inspection_id=? AND notes=? ORDER BY id LIMIT 1",
                             (iid, note)).fetchone()
        if q:
            conn.execute("UPDATE qc_defects SET zone=? WHERE id=?", (d["zone"], q["id"]))
            conn.execute("UPDATE gio_qc_piece_defects SET qc_defect_id=? WHERE id=?", (q["id"], d["id"]))
            conn.commit()


# ------------------------------------------------------------------- analytics
def parse_filters(args, default_days=7):
    today = core.local_now().date()
    d2 = _iso(args.get("d2")) or today.isoformat()
    d1 = _iso(args.get("d1")) or (date.fromisoformat(d2) - timedelta(days=default_days - 1)).isoformat()
    if d1 > d2:
        d1, d2 = d2, d1
    if (date.fromisoformat(d2) - date.fromisoformat(d1)).days > MAX_RANGE_DAYS:
        d1 = (date.fromisoformat(d2) - timedelta(days=MAX_RANGE_DAYS)).isoformat()
    stage = core.clean(args.get("stage"), 10)
    garment = core.clean(args.get("garment"), 10)
    return {"d1": d1, "d2": d2, "line_id": core.as_id(args.get("line")), "order_id": core.as_id(args.get("order")),
            "code": core.norm_code(args.get("code"))[:12] or None, "stage": stage if stage in STAGES else None,
            "garment": garment if garment in ZONES else None}


_GROUP_COLS = {"code": "d.code", "zone": "d.zone", "op_id": "d.op_id", "employee_id": "d.employee_id",
               "line_id": "p.line_id"}


def _gio_defects(conn, f, by=("code",)):
    """Tally defects counted in SQL, grouped by `by` -> [{<by cols>, qty}]. A year's range
    is up to a few hundred thousand rows, so they are never pulled into Python one by one."""
    cols = [_GROUP_COLS[k] for k in by]
    q = ("SELECT " + ", ".join("%s AS %s" % (c, k) for c, k in zip(cols, by)) + ", COUNT(*) AS qty "
         "FROM gio_qc_piece_defects d JOIN gio_qc_pieces p ON p.id=d.piece_id "
         "WHERE p.voided=0 AND p.work_date>=? AND p.work_date<=?")
    args = [f["d1"], f["d2"]]
    for col, k in (("p.line_id", "line_id"), ("p.order_id", "order_id"), ("d.code", "code"), ("p.stage", "stage")):
        if f.get(k):
            q += " AND %s=?" % col
            args.append(f[k])
    return [dict(r) for r in conn.execute(q + " GROUP BY " + ", ".join(cols), args).fetchall()]


def _qc_fallback(conn, f, line_ids=None):
    """qc_defects from inspections this lane does not own (lines not on the tally,
    AQL audits). They carry no line, so a line filter excludes them. line_ids (a
    garment's lines) keeps only inspections of orders that ran on those lines (MES)."""
    if f.get("line_id") or (line_ids is not None and not line_ids):
        return []
    q = ("SELECT d.defect_type, d.zone, d.severity, d.qty, i.stage FROM qc_defects d "
         "JOIN qc_inspections i ON i.id=d.inspection_id WHERE i.inspection_date>=? AND i.inspection_date<=? "
         "AND d.qty>0 AND i.id NOT IN (SELECT inspection_id FROM gio_qc_rollup WHERE inspection_id IS NOT NULL)")
    args = [f["d1"], f["d2"]]
    if f.get("order_id"):
        q += " AND i.order_id=?"
        args.append(f["order_id"])
    if f.get("stage"):
        q += " AND i.stage=?"
        args.append(QC_STAGE[f["stage"]])
    if line_ids is not None:
        ids = sorted(line_ids)
        q += " AND i.order_id IN (SELECT order_id FROM mes_hourly WHERE line_id IN (%s))" % ",".join("?" * len(ids))
        args.extend(ids)
    try:
        rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    except Exception:
        conn.rollback()
        return []
    canon = canonical_codes(conn)
    out = []
    for r in rows:
        code = canon.get(r["defect_type"]) or canon.get("Other")
        if f.get("code") and code != f["code"]:
            continue
        out.append({"code": code, "zone": r["zone"], "severity": r["severity"], "qty": float(r["qty"] or 0)})
    return out


def code_label(cmap, code, lang="en"):
    c = cmap.get(code) or {}
    return c.get("name_" + lang) or c.get("name_en") or code or "—"


def heatmap(conn, f, garment=None):
    """Zone counts for the garment drawn. With no line filter only the lines making that
    garment count, so a tee's 'hem' never paints the jeans."""
    counts = {}
    total = unzoned = 0.0
    rows = _gio_defects(conn, f, ("zone", "line_id"))
    ids = None
    if garment and not f.get("line_id"):
        ids = {ln["id"] for ln in core.lines(conn, active_only=False) if garment_of(ln) == garment}
        rows = [r for r in rows if r["line_id"] in ids]
    for r in rows + _qc_fallback(conn, f, ids):   # AQL defects of other garments stay out too
        q = float(r["qty"] or 0)
        total += q
        if r["zone"]:
            counts[r["zone"]] = counts.get(r["zone"], 0) + q
        else:
            unzoned += q
    mx = max(counts.values()) if counts else 0
    rows = sorted(({"zone": z, "n": n, "pct": round(n / total * 100, 1) if total else 0}
                   for z, n in counts.items()), key=lambda x: -x["n"])
    return {"zones": counts, "max": mx, "total": total, "unzoned": unzoned, "rows": rows}


def heat_level(n, mx):
    """Count -> 0..5 step of the single-hue scale (0 = none)."""
    if not n or not mx:
        return 0
    return max(1, min(5, int(round(n / mx * 5))))


def pareto(conn, f, by="code", lang="en"):
    """by code | op | operator -> app.quality.services.pareto rows + label/key."""
    cmap = code_map(conn)
    if by == "code":
        rows = _gio_defects(conn, f, ("code",)) + _qc_fallback(conn, f)
        keyed = [{"defect_type": r["code"] or "?", "qty": r["qty"]} for r in rows]
    else:
        col = "op_id" if by == "op" else "employee_id"
        keyed = [{"defect_type": str(r[col]), "qty": r["qty"]} for r in _gio_defects(conn, f, (col,)) if r[col]]
    out = _qcs().pareto(keyed)
    names = {}
    if by == "op" and out:
        ids = [int(p["defect_type"]) for p in out]
        names = {str(r["id"]): r["name"] for r in conn.execute(
            "SELECT id, name FROM pln_ops WHERE id IN (%s)" % ",".join("?" * len(ids)), ids).fetchall()}
    elif by == "operator" and out:
        ids = [int(p["defect_type"]) for p in out]
        names = {str(r["id"]): "%s %s" % (r["employee_code"] or "", r["employee_name"] or "") for r in conn.execute(
            "SELECT id, employee_code, employee_name FROM prob_employees WHERE id IN (%s)" % ",".join("?" * len(ids)),
            ids).fetchall()}
    for p in out:
        k = p["defect_type"]
        p["key"] = k
        p["label"] = code_label(cmap, k, lang) if by == "code" else (names.get(k) or "#" + k)
        p["qty"] = round(p["qty"], 2)
    return out


def _spark(points, w=120, h=28):
    """[(slot, dhu)] -> SVG polyline points string (server-side sparkline)."""
    if not points:
        return ""
    vals = [v for _, v in points]
    hi = max(vals) or 1
    step = w / max(1, len(vals) - 1)
    return " ".join("%.1f,%.1f" % (i * step if len(vals) > 1 else w / 2, h - 2 - (v / hi) * (h - 4))
                    for i, v in enumerate(vals))


def _order_unit_cost(oid, cache):
    if oid in cache:
        return cache[oid]
    val = None
    try:
        from app.costing import services as cst
        s = cst.cost_sheet(oid)
        if s:
            pu = (s.get("estimate") or {}).get("per_unit")
            val = (float(pu), (s.get("order") or {}).get("currency") or "") if pu else None
    except Exception:
        val = None
    cache[oid] = val
    return val


def _op_smv(conn, op_id, order_id, cache):
    k = (op_id, order_id)
    if k in cache:
        return cache[k]
    smv = 0.0
    if op_id:
        r = conn.execute("SELECT smv FROM pln_ops WHERE id=?", (op_id,)).fetchone()
        smv = float(r["smv"] or 0) if r else 0.0
    if not smv and order_id:
        ops = [float(o["smv"] or 0) for o in core.bulletin(conn, order_id) if o["smv"]]
        smv = sum(ops) / len(ops) if ops else 0.0
    cache[k] = round(smv, 3)
    return cache[k]


def board(conn, wd=None, show_cost=False, lang="en"):
    """Per line: checked, DHU, RFT, top defect, hourly DHU trend, rework minutes, scrap;
    per operator: checked at their op, defects caused, DHU, quality score. Worst first."""
    wd = wd or core.work_date()
    cmap = code_map(conn)
    pieces = [dict(r) for r in conn.execute(
        "SELECT id, line_id, order_id, stage, op_id, employee_id, result, hour_slot FROM gio_qc_pieces "
        "WHERE work_date=? AND voided=0", (wd,)).fetchall()]
    dfx = [dict(r) for r in conn.execute(
        "SELECT d.piece_id, d.code, d.severity, d.op_id, d.employee_id, p.line_id, p.order_id, p.result, "
        "p.hour_slot FROM gio_qc_piece_defects d JOIN gio_qc_pieces p ON p.id=d.piece_id "
        "WHERE p.work_date=? AND p.voided=0", (wd,)).fetchall()]
    lab_cost = core.setting(conn, "labour_cost_per_min") + core.setting(conn, "overhead_cost_per_min")
    smv_cache, cost_cache = {}, {}
    lines_out = []
    for ln in core.lines(conn):
        lp = [p for p in pieces if p["line_id"] == ln["id"]]
        ld = [d for d in dfx if d["line_id"] == ln["id"]]
        defective = sum(1 for p in lp if p["result"] != "pass")
        m = _metrics(len(lp), defective, len(ld))
        top = {}
        for d in ld:
            top[d["code"]] = top.get(d["code"], 0) + 1
        top_code = max(top, key=lambda k: (top[k], k)) if top else None
        hours = {}
        for p in lp:
            hours.setdefault(p["hour_slot"], [0, 0])[0] += 1
        for d in ld:
            hours.setdefault(d["hour_slot"], [0, 0])[1] += 1
        trend = [(s, round(v[1] / v[0] * 100, 1) if v[0] else 0.0) for s, v in sorted(hours.items())]
        rework_min = sum(_op_smv(conn, d["op_id"], d["order_id"], smv_cache) for d in ld if d["result"] == "defect")
        scrap = [p for p in lp if p["result"] == "reject"]
        row = {"line_id": ln["id"], "name": ln["name"], "checked": len(lp), "defective": defective,
               "defects": len(ld), "dhu": m["dhu"], "rft": m["rft"], "top_code": top_code,
               "top_label": code_label(cmap, top_code, lang) if top_code else None,
               "top_n": top.get(top_code, 0), "trend": trend, "spark": _spark(trend),
               "rework_min": round(rework_min, 1), "scrap": len(scrap),
               "rejects": len(scrap)}
        if show_cost:
            row["rework_cost"] = round(rework_min * lab_cost, 2) if lab_cost > 0 else None
            sc, cur, known = 0.0, "", True
            for p in scrap:
                c = _order_unit_cost(p["order_id"], cost_cache) if p["order_id"] else None
                if c:
                    sc += c[0]
                    cur = c[1]
                else:
                    known = False
            row["scrap_cost"] = round(sc, 2) if scrap and (known or sc) else (0.0 if not scrap else None)
            row["scrap_cur"] = cur
            row["scrap_partial"] = bool(scrap) and not known and sc > 0
        lines_out.append(row)
    lines_out.sort(key=lambda r: (r["checked"] == 0, -r["dhu"], r["name"] or ""))

    # operators: inline checks at their op + end-line checks of the line they sit on today
    assigned = {r["employee_id"]: r["line_id"] for r in conn.execute(
        "SELECT employee_id, line_id FROM gio_assignments WHERE work_date=?", (wd,)).fetchall()}
    endline_by_line = {}
    for p in pieces:
        if p["stage"] == "endline":
            endline_by_line[p["line_id"]] = endline_by_line.get(p["line_id"], 0) + 1
    ops = {}

    def slot(eid):
        return ops.setdefault(eid, {"employee_id": eid, "checked": 0, "defects": 0, "weighted": 0,
                                    "codes": {}, "op_id": None, "line_id": assigned.get(eid)})
    for p in pieces:
        if p["stage"] == "inline" and p["employee_id"]:
            s = slot(p["employee_id"])
            s["checked"] += 1
            s["op_id"] = s["op_id"] or p["op_id"]
            s["line_id"] = s["line_id"] or p["line_id"]
    for d in dfx:
        if d["employee_id"]:
            s = slot(d["employee_id"])
            s["defects"] += 1
            s["weighted"] += SEV_WEIGHT.get(d["severity"], 1)
            s["codes"][d["code"]] = s["codes"].get(d["code"], 0) + 1
            s["op_id"] = s["op_id"] or d["op_id"]
            s["line_id"] = s["line_id"] or d["line_id"]
    for eid, s in ops.items():
        if s["line_id"] in endline_by_line and assigned.get(eid) == s["line_id"]:
            s["checked"] += endline_by_line[s["line_id"]]
    emp, opn = {}, {}
    if ops:
        ids = list(ops)
        emp = {r["id"]: dict(r) for r in conn.execute(
            "SELECT id, employee_code, employee_name FROM prob_employees WHERE id IN (%s)" % ",".join("?" * len(ids)),
            ids).fetchall()}
        op_ids = sorted({s["op_id"] for s in ops.values() if s["op_id"]})
        if op_ids:
            opn = {r["id"]: r["name"] for r in conn.execute(
                "SELECT id, name FROM pln_ops WHERE id IN (%s)" % ",".join("?" * len(op_ids)), op_ids).fetchall()}
    lnames = {r["id"]: r["name"] for r in core.lines(conn, active_only=False)}
    out_ops = []
    for eid, s in ops.items():
        e = emp.get(eid) or {}
        dhu = round(s["defects"] / s["checked"] * 100, 2) if s["checked"] else None
        wdhu = s["weighted"] / s["checked"] * 100 if s["checked"] else None
        top = max(s["codes"], key=lambda k: (s["codes"][k], k)) if s["codes"] else None
        out_ops.append({"employee_id": eid, "code": e.get("employee_code"), "name": e.get("employee_name"),
                        "op": opn.get(s["op_id"]), "line": lnames.get(s["line_id"]), "checked": s["checked"],
                        "defects": s["defects"], "dhu": dhu,
                        "score": max(0, round(100 - 5 * wdhu)) if wdhu is not None else None,
                        "top_label": code_label(cmap, top, lang) if top else None})
    out_ops.sort(key=lambda r: (r["score"] if r["score"] is not None else 101, -r["defects"]))
    return {"work_date": wd, "lines": lines_out, "operators": out_ops, "cost_rate": lab_cost}


def operator_quality(conn, d1, d2, line_id=None):
    """board()'s operator rows summed over [d1, d2] in 3 queries (no per-day board() loop):
    {employee_id: {checked, defects, dhu, score}}. Same attribution per day as board(): inline
    pieces at the operator + defects by d.employee_id + the end-line pieces of the line the
    operator is assigned to that day. line_id keeps only the operator-days on that line."""
    s1, s2 = str(d1)[:10], str(d2)[:10]
    pieces = conn.execute(
        "SELECT work_date, line_id, stage, employee_id, COUNT(*) AS c, MIN(id) AS mid FROM gio_qc_pieces "
        "WHERE work_date>=? AND work_date<=? AND voided=0 GROUP BY work_date, line_id, stage, employee_id "
        "ORDER BY mid", (s1, s2)).fetchall()
    dfx = conn.execute(
        "SELECT p.work_date, d.employee_id, p.line_id, d.severity, COUNT(*) AS c, MIN(d.id) AS mid "
        "FROM gio_qc_piece_defects d JOIN gio_qc_pieces p ON p.id=d.piece_id "
        "WHERE p.work_date>=? AND p.work_date<=? AND p.voided=0 AND d.employee_id IS NOT NULL "
        "GROUP BY p.work_date, d.employee_id, p.line_id, d.severity ORDER BY mid", (s1, s2)).fetchall()
    assigned = {(str(r["work_date"])[:10], r["employee_id"]): r["line_id"] for r in conn.execute(
        "SELECT work_date, employee_id, line_id FROM gio_assignments WHERE work_date>=? AND work_date<=?",
        (s1, s2)).fetchall()}
    endline, days = {}, {}          # (day, line) -> end-line pieces ; (day, emp) -> board() slot

    def slot(dd, eid):
        return days.setdefault((dd, eid), {"checked": 0, "defects": 0, "weighted": 0,
                                           "line_id": assigned.get((dd, eid))})
    for p in pieces:
        dd = str(p["work_date"])[:10]
        if p["stage"] == "endline":
            endline[(dd, p["line_id"])] = endline.get((dd, p["line_id"]), 0) + int(p["c"])
        if p["stage"] == "inline" and p["employee_id"]:
            s = slot(dd, p["employee_id"])
            s["checked"] += int(p["c"])
            s["line_id"] = s["line_id"] or p["line_id"]
    for d in dfx:
        s = slot(str(d["work_date"])[:10], d["employee_id"])
        s["defects"] += int(d["c"])
        s["weighted"] += SEV_WEIGHT.get(d["severity"], 1) * int(d["c"])
        s["line_id"] = s["line_id"] or d["line_id"]
    out = {}
    for (dd, eid), s in days.items():
        if (dd, s["line_id"]) in endline and assigned.get((dd, eid)) == s["line_id"]:
            s["checked"] += endline[(dd, s["line_id"])]
        if line_id and s["line_id"] != line_id:
            continue
        a = out.setdefault(eid, {"checked": 0, "defects": 0, "weighted": 0})
        for k in a:
            a[k] += s[k]
    for a in out.values():
        c = a["checked"]
        a["dhu"] = round(a["defects"] / c * 100, 2) if c else None
        a["score"] = max(0, round(100 - 5 * (a.pop("weighted") / c * 100))) if c else None
        a.pop("weighted", None)
    return out


def can_see_cost(user):
    from app.auth import price_blind
    from app.security import user_has_permission
    return bool(user) and user_has_permission(user, ("gio_plan", "gio_manage", "cost_view")) \
        and not price_blind(user)


# ------------------------------------------------------------------- CAPA
_CAPA_TEXT = {"problem": 1000, "why1": 300, "why2": 300, "why3": 300, "why4": 300, "why5": 300,
              "root_cause": 1000, "action": 1000, "preventive": 1000}


def _user_exists(conn, username):
    return bool(username) and conn.execute("SELECT 1 FROM users WHERE username=? AND COALESCE(is_active,1)=1",
                                           (username,)).fetchone() is not None


def _capa_fields(conn, data, user):
    v = {k: core.clean(data.get(k), n) or None for k, n in _CAPA_TEXT.items()}
    owner = core.clean(data.get("owner_user"), 80) or (user or {}).get("username")
    if not _user_exists(conn, owner):
        return None, "gio.quality.err.owner"
    due = _iso(data.get("due_date"))
    today = core.local_now().date()
    if not due or not (today - timedelta(days=MAX_RANGE_DAYS) <= date.fromisoformat(due)
                       <= today + timedelta(days=MAX_RANGE_DAYS)):
        return None, "gio.quality.err.due"
    v.update({"owner_user": owner, "due_date": due})
    return v, None


def capa_create(conn, data, user):
    v, err = _capa_fields(conn, data, user)
    if err:
        return False, err
    if not v["problem"]:
        return False, "gio.quality.err.problem"
    src = core.clean(data.get("source_type"), 10) or "code"
    if src not in CAPA_SOURCES:
        return False, "gio.err.bad_value"
    code = core.norm_code(data.get("code"))[:12] or None
    if code and not conn.execute("SELECT 1 FROM gio_defect_codes WHERE code=?", (code,)).fetchone():
        return False, "gio.quality.err.no_code"
    lid = core.as_id(data.get("line_id"))
    if lid and not core.line(conn, lid):
        return False, "gio.err.no_line"
    oid = core.as_id(data.get("order_id"))
    if oid and not conn.execute("SELECT 1 FROM ord_orders WHERE id=?", (oid,)).fetchone():
        oid = None
    now = core.now_utc()
    cols = list(v)
    cur = conn.execute("INSERT INTO gio_qc_capa (source_type, code, line_id, order_id, status, created_by, "
                       "created_at, updated_at, " + ", ".join(cols) + ") VALUES (" +
                       ",".join("?" * (8 + len(cols))) + ")",
                       [src, code, lid, oid, "open", user.get("username"), now, now] + [v[c] for c in cols])
    cid = cur.lastrowid
    conn.execute("UPDATE gio_qc_capa SET ref=? WHERE id=?", ("CAPA-%05d" % cid, cid))
    return True, cid


def capa_get(conn, capa_id):
    r = conn.execute("SELECT * FROM gio_qc_capa WHERE id=?", (core.as_id(capa_id) or 0,)).fetchone()
    return dict(r) if r else None


def capa_update(conn, capa_id, op, data, user):
    c = capa_get(conn, capa_id)
    if not c:
        return False, "gio.quality.err.no_capa"
    if c["voided"] or c["status"] == "verified":
        return False, "gio.quality.err.capa_closed"
    me, now = user.get("username"), core.now_utc()
    if op == "save":
        v, err = _capa_fields(conn, data, user)
        if err:
            return False, err
        if not v["problem"]:
            return False, "gio.quality.err.problem"
        cols = list(v)
        rearm = 0 if (v["owner_user"] != c["owner_user"] or v["due_date"] != c["due_date"]) else c["overdue_alerted"]
        conn.execute("UPDATE gio_qc_capa SET " + ", ".join(k + "=?" for k in cols) +
                     ", overdue_alerted=?, updated_at=? WHERE id=?", [v[k] for k in cols] + [rearm, now, c["id"]])
        return True, "gio.msg.saved"
    if op == "start" and c["status"] == "open":
        conn.execute("UPDATE gio_qc_capa SET status='in_progress', updated_at=? WHERE id=?", (now, c["id"]))
        return True, "gio.quality.msg.started"
    if op == "done" and c["status"] in ("open", "in_progress"):
        if not (c["action"] or "").strip():
            return False, "gio.quality.err.action"
        conn.execute("UPDATE gio_qc_capa SET status='done', done_at=?, updated_at=? WHERE id=?", (now, now, c["id"]))
        return True, "gio.quality.msg.done"
    if op == "reopen" and c["status"] == "done":
        conn.execute("UPDATE gio_qc_capa SET status='in_progress', done_at=NULL, updated_at=? WHERE id=?",
                     (now, c["id"]))
        return True, "gio.quality.msg.reopened"
    if op == "verify" and c["status"] == "done":
        e = effectiveness(conn, c)
        conn.execute("UPDATE gio_qc_capa SET status='verified', verified_by=?, verified_at=?, eff_before_dhu=?, "
                     "eff_after_dhu=?, eff_checked_at=?, updated_at=? WHERE id=?",
                     (me, now, e["before"]["dhu"], e["after"]["dhu"], now, now, c["id"]))
        return True, "gio.quality.msg.verified"
    if op == "void":
        reason = core.clean(data.get("void_reason"), 300)
        if not reason:
            return False, "gio.quality.err.reason"
        conn.execute("UPDATE gio_qc_capa SET voided=1, voided_by=?, voided_at=?, void_reason=?, updated_at=? "
                     "WHERE id=?", (me, now, reason, now, c["id"]))
        return True, "gio.quality.msg.voided"
    return False, "gio.quality.err.transition"


def _window_dhu(conn, line_id, code, d1, d2):
    q = "SELECT COUNT(*) AS n FROM gio_qc_pieces WHERE voided=0 AND work_date>=? AND work_date<=?"
    args = [d1, d2]
    if line_id:
        q += " AND line_id=?"
        args.append(line_id)
    checked = conn.execute(q, args).fetchone()["n"] or 0
    q = ("SELECT COUNT(*) AS n FROM gio_qc_piece_defects d JOIN gio_qc_pieces p ON p.id=d.piece_id "
         "WHERE p.voided=0 AND p.work_date>=? AND p.work_date<=?")
    args = [d1, d2]
    if line_id:
        q += " AND p.line_id=?"
        args.append(line_id)
    if code:
        q += " AND d.code=?"
        args.append(code)
    defects = conn.execute(q, args).fetchone()["n"] or 0
    return {"checked": checked, "defects": defects,
            "dhu": round(defects / checked * 100, 2) if checked else None, "d1": d1, "d2": d2}


def effectiveness(conn, c):
    """DHU of the CAPA's line + code, 7 days before the action vs 7 days after it."""
    from app.timefmt import local
    # done_at is UTC; the windows are production days (Cairo), like work_date
    anchor = date.fromisoformat(local(c.get("done_at") or c.get("created_at") or core.now_utc(), 10, clt=False))
    today = core.local_now().date()
    before = _window_dhu(conn, c.get("line_id"), c.get("code"),
                         (anchor - timedelta(days=7)).isoformat(), (anchor - timedelta(days=1)).isoformat())
    a2 = min(anchor + timedelta(days=7), today)
    after = _window_dhu(conn, c.get("line_id"), c.get("code"),
                        (anchor + timedelta(days=1)).isoformat(), a2.isoformat()) \
        if a2 > anchor else {"checked": 0, "defects": 0, "dhu": None, "d1": None, "d2": None}
    after["days"] = max(0, (a2 - anchor).days)
    b, a = before["dhu"], after["dhu"]
    if b is None or a is None or not c.get("done_at"):
        verdict, change = "waiting", None
    else:
        change = round((a - b) / b * 100, 1) if b else (0.0 if not a else None)
        verdict = "better" if a < b * 0.9 else ("worse" if a > b * 1.1 else "same")
    return {"anchor": anchor.isoformat(), "before": before, "after": after, "change_pct": change, "verdict": verdict}


def capa_list(conn, status=None, owner=None, include_void=False, limit=300):
    q = "SELECT * FROM gio_qc_capa WHERE 1=1"
    args = []
    if not include_void:
        q += " AND voided=0"
    if status == "overdue":
        q += " AND status IN ('open','in_progress') AND due_date<?"
        args.append(core.work_date())
    elif status in CAPA_STATUSES:
        q += " AND status=?"
        args.append(status)
    elif status == "active":
        q += " AND status IN ('open','in_progress','done')"
    if owner:
        q += " AND owner_user=?"
        args.append(owner)
    q += " ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 WHEN 'done' THEN 2 ELSE 3 END, " \
         "due_date, id DESC LIMIT ?"
    args.append(limit)
    today = core.work_date()
    out = []
    for r in conn.execute(q, args).fetchall():
        d = dict(r)
        d["overdue"] = d["status"] in ("open", "in_progress") and (d["due_date"] or "9999") < today
        out.append(d)
    return out


def capa_prefill(conn, code=None, line_id=None, order_id=None, lang="en"):
    """Problem text for a CAPA opened from an alert / Pareto bar (one tap)."""
    code = core.norm_code(code)[:12] or None
    lid = core.as_id(line_id)
    ln = core.line(conn, lid) if lid else None
    today = core.local_now().date()
    f = {"d1": (today - timedelta(days=6)).isoformat(), "d2": today.isoformat(), "line_id": ln["id"] if ln else None,
         "order_id": core.as_id(order_id), "code": code, "stage": None}
    w = _window_dhu(conn, f["line_id"], code, f["d1"], f["d2"])
    cmap = code_map(conn)
    parts = []
    if ln:
        parts.append(ln["name"])
    if code:
        parts.append("'%s'" % code_label(cmap, code, "en"))
    txt = "%s — %d defects in the last 7 days" % (": ".join(parts) or "Quality", w["defects"])
    if w["dhu"] is not None:
        txt += " (DHU %.2f over %d pieces)" % (w["dhu"], w["checked"])
    return {"source_type": "code" if code else ("line" if ln else ("order" if f["order_id"] else "other")),
            "code": code, "line_id": f["line_id"], "order_id": f["order_id"], "problem": txt,
            "owner_user": (ln or {}).get("supervisor_user"),
            "due_date": (today + timedelta(days=7)).isoformat()}


# ------------------------------------------------------------------- sweep / alerts
def _emp_label(conn, eid):
    e = core.employee(conn, eid) if eid else None
    return ("operator %s" % (e["employee_code"] or eid)) if e else None


def line_alerts(conn):
    """Live conditions per line over the last 60 minutes: [{kind, line_id, ...}]."""
    since = _ago_utc(60)
    out = []
    dhu_lim = core.setting(conn, "dhu_line_alert")
    rep_lim = core.setting(conn, "defect_repeat_alert")
    tally = {x["line_id"]: x for x in conn.execute(
        "SELECT line_id, COUNT(*) AS n, COALESCE(SUM(CASE WHEN result<>'pass' THEN 1 ELSE 0 END),0) AS d "
        "FROM gio_qc_pieces WHERE ts>=? AND voided=0 GROUP BY line_id", (since,)).fetchall()}
    defects = {}
    for x in conn.execute(
            "SELECT p.line_id, d.code, d.zone, d.employee_id FROM gio_qc_piece_defects d "
            "JOIN gio_qc_pieces p ON p.id=d.piece_id WHERE p.ts>=? AND p.voided=0", (since,)).fetchall():
        defects.setdefault(x["line_id"], []).append(dict(x))
    for ln in core.lines(conn):
        r = tally.get(ln["id"]) or {"n": 0, "d": 0}
        rows = defects.get(ln["id"], [])
        n = r["n"] or 0
        if n >= MIN_PIECES_LINE_ALERT:
            m = _metrics(n, r["d"], len(rows))
            if m["dhu"] > dhu_lim:
                out.append({"kind": "dhu", "line_id": ln["id"], "line": ln["name"], "dhu": m["dhu"], "checked": n,
                            "limit": dhu_lim})
        by = {}
        for x in rows:
            by.setdefault(x["code"], []).append(x)
        for code, xs in by.items():
            if len(xs) >= rep_lim:
                zones, emps = {}, {}
                for x in xs:
                    if x["zone"]:
                        zones[x["zone"]] = zones.get(x["zone"], 0) + 1
                    if x["employee_id"]:
                        emps[x["employee_id"]] = emps.get(x["employee_id"], 0) + 1
                out.append({"kind": "repeat", "line_id": ln["id"], "line": ln["name"], "code": code, "n": len(xs),
                            "zone": max(zones, key=zones.get) if zones else None,
                            "employee_id": max(emps, key=emps.get) if emps else None})
    return out


def operator_alerts(conn, wd=None):
    wd = wd or core.work_date()
    lim = core.setting(conn, "operator_dhu_alert")
    b = board(conn, wd)
    return [o for o in b["operators"] if o["checked"] >= MIN_PIECES_OPERATOR_ALERT and (o["dhu"] or 0) > lim]


def sweep(conn):
    cmap = code_map(conn)
    wd, slot = core.work_date(), slot_now()
    for a in line_alerts(conn):
        link = "/gio/quality/board"
        if a["kind"] == "dhu":
            core.bell_line(conn, a["line_id"], "gio:quality:dhu:%s:%s:%s" % (a["line_id"], wd, slot), "warning",
                           "%s: DHU %.1f in the last hour" % (a["line"], a["dhu"]),
                           "%s: %.1f defects per 100 pieces over %d checked (limit %.1f). Open the line board."
                           % (a["line"], a["dhu"], a["checked"], a["limit"]), link)
        else:
            name = code_label(cmap, a["code"])
            msg = "%s: '%s' %d times this hour" % (a["line"], name, a["n"])
            if a["zone"]:
                msg += " at %s" % ZONE_EN.get(a["zone"], a["zone"])
            who = _emp_label(conn, a["employee_id"])
            if who:
                msg += " — check %s" % who
            core.bell_line(conn, a["line_id"], "gio:quality:repeat:%s:%s:%s:%s" % (a["line_id"], a["code"], wd, slot),
                           "warning", "%s: repeated defect '%s'" % (a["line"], name), msg,
                           "/gio/quality/capa/new?code=%s&line=%s" % (a["code"], a["line_id"]))
    for o in operator_alerts(conn, wd):
        ln = conn.execute("SELECT line_id FROM gio_assignments WHERE work_date=? AND employee_id=? LIMIT 1",
                          (wd, o["employee_id"])).fetchone() or \
            conn.execute("SELECT line_id FROM gio_qc_pieces WHERE work_date=? AND employee_id=? LIMIT 1",
                         (wd, o["employee_id"])).fetchone()
        title = "Operator %s: DHU %.1f today" % (o["code"] or o["employee_id"], o["dhu"])
        msg = "%s defects in %d pieces checked%s. Retrain or check the machine." % (
            o["defects"], o["checked"], (" — mostly '%s'" % o["top_label"]) if o["top_label"] else "")
        key = "gio:quality:opdhu:%s:%s" % (o["employee_id"], wd)
        if ln:
            core.bell_line(conn, ln["line_id"], key, "warning", title, msg, "/gio/quality/board")
        else:
            core.bell(conn, key, "warning", title, msg, "/gio/quality/board")
    for c in capa_list(conn, status="overdue"):
        if c["overdue_alerted"]:
            continue
        core.bell(conn, "gio:quality:capa_overdue:%s:%s" % (c["id"], c["due_date"]), "warning",
                  "%s is overdue" % c["ref"], "%s — due %s." % ((c["problem"] or "")[:120], c["due_date"]),
                  "/gio/quality/capa/%s" % c["id"], c["owner_user"])
        conn.execute("UPDATE gio_qc_capa SET overdue_alerted=1 WHERE id=?", (c["id"],))
    conn.commit()


# ------------------------------------------------------------------- hub hooks
def _gio_user(user):
    from app.security import user_has_permission
    return bool(user) and user_has_permission(user, "gio_view")


def my_work(conn, user):
    if not _gio_user(user):   # the hub asks every lane for every user; these links need gio_view
        return []
    me = (user or {}).get("username")
    out = []
    for c in capa_list(conn, status="active", owner=me, limit=20):
        if c["status"] == "done":
            continue
        soon = (c["due_date"] or "9999") <= (core.local_now().date() + timedelta(days=2)).isoformat()
        out.append({"title": c["ref"], "title_i18n": None,
                    "sub": (c["problem"] or "")[:90], "url": "/gio/quality/capa/%s" % c["id"],
                    "severity": "critical" if c["overdue"] else ("warning" if soon else "info"),
                    "badge": c["due_date"]})
    mine = {r["id"] for r in core.user_lines(conn, me)}
    if mine:
        seen = set()
        for a in line_alerts(conn):
            if a["line_id"] in mine and a["line_id"] not in seen:
                seen.add(a["line_id"])
                out.append({"title": "%s: quality alert" % a["line"], "title_i18n": None,
                            "sub": ("DHU %.1f" % a["dhu"]) if a["kind"] == "dhu" else
                            "'%s' x%d" % (a["code"], a["n"]),
                            "url": "/gio/quality/board", "severity": "warning", "badge": "QC"})
    return out


def search(conn, q, user):
    q = core.clean(q, 80)
    if len(q) < 2 or not _gio_user(user):
        return []
    like = "%" + q.lower() + "%"
    out = []
    num = core.as_id("".join(ch for ch in q if ch.isdigit())) if any(ch.isdigit() for ch in q) else None
    rows = conn.execute(
        "SELECT id, ref, problem, status FROM gio_qc_capa WHERE voided=0 AND (LOWER(COALESCE(ref,'')) LIKE ? "
        "OR LOWER(problem) LIKE ? OR LOWER(COALESCE(root_cause,'')) LIKE ? OR LOWER(COALESCE(action,'')) LIKE ? "
        "OR id=?) ORDER BY id DESC LIMIT 8", (like, like, like, like, num or 0)).fetchall()
    for r in rows:
        out.append({"type": "CAPA", "name": "%s · %s" % (r["ref"], (r["problem"] or "")[:60]),
                    "sub": r["status"], "url": "/gio/quality/capa/%s" % r["id"]})
    for r in conn.execute(
            "SELECT code, name_en, name_ar, name_tr, category FROM gio_defect_codes WHERE LOWER(code) LIKE ? "
            "OR LOWER(name_en) LIKE ? OR name_ar LIKE ? OR LOWER(COALESCE(name_tr,'')) LIKE ? ORDER BY sort LIMIT 6",
            (like, like, "%" + q + "%", like)).fetchall():
        out.append({"type": "Defect code", "name": "%s · %s" % (r["code"], r["name_en"]),
                    "sub": r["category"], "url": "/gio/quality/pareto?code=%s" % r["code"]})
    return out
