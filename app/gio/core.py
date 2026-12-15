"""
Garments IO — the shared toolbox every lane uses. Keep it small and boring:
time, settings, lines, operators, the bulletin, the bell, and the lane registry.

Conventions (all lanes):
  * services return (ok, i18n_key_or_payload); routes flash the key, app.js translates;
  * timestamps stored UTC "YYYY-MM-DD HH:MM:SS"; the production day + hour slot are
    Cairo (the MES board's clock) — use now_utc() / work_date() / hour_slot();
  * the bell goes through bell(): deduped on ext_key, module "gio", optionally
    addressed to one user (target_user) so a line supervisor gets HIS line;
  * read other modules through their services; write to them only through their
    services (mes.save_hourly, people.add_piece_rate, shipping.add_carton ...).
"""
import importlib
import copy
import os
from datetime import datetime, timezone

from app.gio.constants import DEFAULTS, LANES, MAX_ID, MAX_QTY


# --------------------------------------------------------------------------- time
def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def local_now():
    from app.timefmt import now_local
    return now_local()


def work_date(dt=None):
    """The production day in factory time (ISO)."""
    return (dt or local_now()).date().isoformat()


def hour_slot(dt=None):
    """The MES board slot ("09:00-10:00") the local time falls in; None off-shift."""
    from app.mes.constants import HOUR_SLOTS
    dt = dt or local_now()
    h = dt.hour
    for s in HOUR_SLOTS:
        a, b = s.split("-")
        if int(a[:2]) <= h < int(b[:2]):
            return s
    return None


# ------------------------------------------------------------------- parsing guards
def as_int(v, lo=0, hi=MAX_QTY, default=None):
    try:
        if v is None or str(v).strip() == "":
            return default
        n = int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default
    if n < lo or n > hi:
        return default
    return n


def as_id(v):
    return as_int(v, 1, MAX_ID)


def as_float(v, lo=0.0, hi=1e9, default=None):
    try:
        if v is None or str(v).strip() == "":
            return default
        f = float(str(v).strip())
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")) or f < lo or f > hi:
        return default
    return f


def clean(v, n=200):
    return (str(v or "").strip())[:n]


# ------------------------------------------------------------------------ settings
def _memo(key, fn):
    """Per-request cache for read-only GET/HEAD pages (prod DB is ~150 ms a round trip and
    a page asks the same thing many times). Off outside a request and on writes (POST),
    so a scan / save never reads its own stale value. Callers get a copy."""
    try:
        from flask import g, has_request_context, request
        if not has_request_context() or request.method not in ("GET", "HEAD"):
            return fn()
        box = g.__dict__.setdefault("_gio_memo", {})
    except Exception:
        return fn()
    if key not in box:
        box[key] = fn()
    return copy.deepcopy(box[key])


def _settings_raw(conn):
    def load():
        try:
            return {r["skey"]: r["svalue"] for r in conn.execute("SELECT skey, svalue FROM gio_settings").fetchall()}
        except Exception:
            conn.rollback()
            return None
    return _memo("settings", load)


def setting(conn, key, default=None):
    if default is None:
        default = DEFAULTS.get(key)
    allv = _settings_raw(conn)
    if allv is None:
        return default
    raw = allv.get(key)
    if raw is None:
        return default
    if isinstance(default, bool):
        return str(raw).lower() in ("1", "true", "yes", "on")
    if isinstance(default, int) and not isinstance(default, bool):
        return as_int(raw, -10 ** 9, 10 ** 9, default)
    if isinstance(default, float):
        return as_float(raw, -1e12, 1e12, default)
    return raw


def set_setting(conn, key, value, user=None):
    try:
        from flask import g
        g.__dict__.pop("_gio_memo", None)
    except Exception:
        pass
    row = conn.execute("SELECT id FROM gio_settings WHERE skey=?", (key,)).fetchone()
    if row:
        conn.execute("UPDATE gio_settings SET svalue=?, updated_by=?, updated_at=? WHERE id=?",
                     (str(value), user, now_utc(), row["id"]))
    else:
        conn.execute("INSERT INTO gio_settings (skey, svalue, updated_by, updated_at) VALUES (?,?,?,?)",
                     (key, str(value), user, now_utc()))


# --------------------------------------------------------------------------- lines
def lines(conn, active_only=True):
    """production_lines + their Garments IO setup, in display order."""
    out = _memo("lines", lambda: [dict(r) for r in conn.execute(
        "SELECT p.id, p.name, p.area, p.status, p.operators, p.target_output, "
        "m.factory, m.garment_type, m.capture_mode, m.supervisor_user, m.display_order, "
        "COALESCE(m.active,1) AS active "
        "FROM production_lines p LEFT JOIN gio_line_meta m ON m.line_id = p.id "
        "ORDER BY COALESCE(m.display_order,0), p.name").fetchall()])
    for r in out:
        r["garment_type"] = r.get("garment_type") or "jeans"
        r["capture_mode"] = r.get("capture_mode") or "manual"
    return [r for r in out if r["active"]] if active_only else out


def line(conn, line_id):
    lid = as_id(line_id)
    if not lid:
        return None
    for r in lines(conn, active_only=False):
        if r["id"] == lid:
            return r
    return None


def save_line_meta(conn, line_id, data, user):
    from app.gio.constants import CAPTURE_MODES, GARMENT_TYPES
    lid = as_id(line_id)
    if not lid or not conn.execute("SELECT 1 FROM production_lines WHERE id=?", (lid,)).fetchone():
        return False, "gio.err.no_line"
    gt = clean(data.get("garment_type"), 20) or "jeans"
    cm = clean(data.get("capture_mode"), 20) or "manual"
    if gt not in GARMENT_TYPES or cm not in CAPTURE_MODES:
        return False, "gio.err.bad_value"
    vals = (clean(data.get("factory"), 80) or None, gt, cm,
            clean(data.get("supervisor_user"), 80) or None,
            as_int(data.get("display_order"), 0, 9999, 0),
            1 if str(data.get("active") or "") in ("1", "on", "true") else 0, user, now_utc())
    if conn.execute("SELECT 1 FROM gio_line_meta WHERE line_id=?", (lid,)).fetchone():
        conn.execute("UPDATE gio_line_meta SET factory=?, garment_type=?, capture_mode=?, "
                     "supervisor_user=?, display_order=?, active=?, updated_by=?, updated_at=? "
                     "WHERE line_id=?", vals + (lid,))
    else:
        conn.execute("INSERT INTO gio_line_meta (factory, garment_type, capture_mode, supervisor_user, "
                     "display_order, active, updated_by, updated_at, line_id) VALUES (?,?,?,?,?,?,?,?,?)",
                     vals + (lid,))
    return True, "gio.msg.saved"


def user_lines(conn, username):
    """Lines this user supervises (gio_line_meta.supervisor_user)."""
    if not username:
        return []
    return [r for r in lines(conn) if (r.get("supervisor_user") or "").lower() == username.lower()]


# ----------------------------------------------------------------------- operators
def employee(conn, employee_id):
    eid = as_id(employee_id)
    if not eid:
        return None
    r = conn.execute("SELECT id, employee_code, employee_name, department, section "
                     "FROM prob_employees WHERE id=? AND COALESCE(is_deleted,0)=0", (eid,)).fetchone()
    return dict(r) if r else None


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def norm_code(code):
    """Scanned / typed code -> canonical form (mirrors GioScan.norm in gio-scan.js):
    Arabic-Indic digits to ASCII, no whitespace, upper case."""
    return "".join(clean(code, 120).translate(_AR_DIGITS).split()).upper()


def find_operator(conn, code):
    """Badge / card / employee code -> {employee_id, code, name, line_id, station}.
    Accepts the gio badge, the HR card number or the employee code (Arabic digits ok)."""
    c = norm_code(code)
    if not c:
        return None
    r = conn.execute(
        "SELECT o.employee_id, o.badge, o.line_id, o.station, e.employee_code, e.employee_name "
        "FROM gio_operators o JOIN prob_employees e ON e.id = o.employee_id "
        "WHERE o.active=1 AND (UPPER(o.badge)=? OR UPPER(e.employee_code)=?)", (c, c)).fetchone()
    if not r:
        try:
            r = conn.execute(
                "SELECT o.employee_id, o.badge, o.line_id, o.station, e.employee_code, e.employee_name "
                "FROM prob_employees e JOIN gio_operators o ON o.employee_id = e.id "
                "WHERE o.active=1 AND UPPER(COALESCE(e.card_no,''))=?", (c,)).fetchone()
        except Exception:
            conn.rollback()
            r = None
    if not r:
        return None
    return {"employee_id": r["employee_id"], "badge": r["badge"], "code": r["employee_code"],
            "name": r["employee_name"], "line_id": r["line_id"], "station": r["station"]}


def line_operators(conn, line_id):
    return [dict(r) for r in conn.execute(
        "SELECT o.employee_id, o.badge, o.station, e.employee_code, e.employee_name "
        "FROM gio_operators o JOIN prob_employees e ON e.id = o.employee_id "
        "WHERE o.active=1 AND o.line_id=? ORDER BY o.station, e.employee_name",
        (as_id(line_id) or 0,)).fetchall()]


def present_today(conn, employee_ids, wd=None):
    """Subset of employee_ids marked present/late in ppl_attendance for the day.
    No attendance row at all for the day -> everyone counts (attendance not kept)."""
    ids = [i for i in (employee_ids or []) if i]
    if not ids:
        return set()
    wd = wd or work_date()
    q = ",".join("?" * len(ids))
    try:
        rows = conn.execute(f"SELECT employee_id, status FROM ppl_attendance WHERE work_date=? "
                            f"AND employee_id IN ({q})", [wd] + ids).fetchall()
    except Exception:
        conn.rollback()
        return set(ids)
    if not rows:
        return set(ids)
    marked = {r["employee_id"]: r["status"] for r in rows}
    return {i for i in ids if marked.get(i, "present") in ("present", "late")}


def output_seq(conn, line_id, ops):
    """The line's output operation (the one whose good pieces are the line's output):
    gio_line_meta.output_op_seq when it is on the bulletin, else the last operation.
    Every lane must use this, never max(seq) on its own."""
    seqs = [o["seq"] for o in (ops or [])]
    if not seqs:
        return None
    try:
        r = conn.execute("SELECT output_op_seq FROM gio_line_meta WHERE line_id=?",
                         (as_id(line_id) or 0,)).fetchone()
        want = r["output_op_seq"] if r else None
    except Exception:
        conn.rollback()
        want = None
    return want if want in seqs else max(seqs)


def op_wip(conn, pairs, wd=None):
    """THE work-in-progress rule (balance live, floor, assistant all use it).
    pairs: iterable of (line_id, order_id). Returns {(line_id, order_id, op_id): (fwd, used)}
    where fwd = good pieces that left the op and used = good + reject consumed at the op,
    over the last wip_window_days local days (rework is the same piece, never counted).
    WIP in front of op N = max(fwd(N-1) - used(N), 0).
    shortcut: a fixed day window, so pieces missed by a scan age out instead of showing as
    WIP forever; a style running longer than the window under-counts old WIP -> raise the setting."""
    from datetime import date, timedelta
    from app.gio.constants import OUTPUT_RESULTS, PROCESSED_RESULTS
    pairs = {(as_id(l), as_id(o)) for l, o in (pairs or []) if as_id(l) and as_id(o)}
    if not pairs:
        return {}
    wd = wd or work_date()
    days = as_int(setting(conn, "wip_window_days", 7), lo=1, hi=366, default=7)
    since = (date.fromisoformat(str(wd)[:10]) - timedelta(days=days - 1)).isoformat()
    lids = sorted({p[0] for p in pairs})
    oids = sorted({p[1] for p in pairs})
    out_in = ",".join("'%s'" % x for x in OUTPUT_RESULTS)
    proc_in = ",".join("'%s'" % x for x in PROCESSED_RESULTS)
    res = {}
    try:
        for r in conn.execute(
                f"SELECT line_id, order_id, op_id, SUM(CASE WHEN result IN ({out_in}) THEN qty ELSE 0 END) AS fwd, "
                f"SUM(CASE WHEN result IN ({proc_in}) THEN qty ELSE 0 END) AS used FROM gio_scans "
                f"WHERE voided=0 AND work_date>=? AND work_date<=? "
                f"AND line_id IN ({','.join('?' * len(lids))}) AND order_id IN ({','.join('?' * len(oids))}) "
                "GROUP BY line_id, order_id, op_id", [since, wd] + lids + oids).fetchall():
            if (r["line_id"], r["order_id"]) in pairs:
                res[(r["line_id"], r["order_id"], r["op_id"])] = (int(r["fwd"] or 0), int(r["used"] or 0))
    except Exception:
        conn.rollback()
        return {}
    return res


def quality_by_day(conn, d1, d2):
    """THE day-quality rule (hub, leadership, plan trend): {day: (units, defective, defects)}.
    A day with a piece tally (gio_qc_pieces) uses it; a day without one uses that day's
    /quality lots. Never both (the tally is also rolled up into lots). 4 queries, any window."""
    lo, hi = str(d1)[:10], str(d2)[:10]
    tally, lots = {}, {}
    try:
        for r in conn.execute("SELECT work_date AS d, COUNT(*) AS u, "
                              "SUM(CASE WHEN result<>'pass' THEN 1 ELSE 0 END) AS bad FROM gio_qc_pieces "
                              "WHERE voided=0 AND work_date>=? AND work_date<=? GROUP BY work_date", (lo, hi)).fetchall():
            tally[str(r["d"])[:10]] = [float(r["u"] or 0), float(r["bad"] or 0), 0.0]
        for r in conn.execute("SELECT p.work_date AS d, COUNT(*) AS n FROM gio_qc_piece_defects f "
                              "JOIN gio_qc_pieces p ON p.id=f.piece_id WHERE p.voided=0 AND p.work_date>=? "
                              "AND p.work_date<=? GROUP BY p.work_date", (lo, hi)).fetchall():
            if str(r["d"])[:10] in tally:
                tally[str(r["d"])[:10]][2] = float(r["n"] or 0)
    except Exception:
        conn.rollback()
        tally = {}
    try:
        for r in conn.execute("SELECT inspection_date AS d, SUM(units_inspected) AS u, SUM(defective_units) AS bad "
                              "FROM qc_inspections WHERE inspection_date>=? AND inspection_date<=? "
                              "AND COALESCE(units_inspected,0)>0 GROUP BY inspection_date", (lo, hi)).fetchall():
            lots[str(r["d"])[:10]] = [float(r["u"] or 0), float(r["bad"] or 0), 0.0]
        for r in conn.execute("SELECT i.inspection_date AS d, SUM(f.qty) AS n FROM qc_defects f "
                              "JOIN qc_inspections i ON i.id=f.inspection_id WHERE i.inspection_date>=? "
                              "AND i.inspection_date<=? AND COALESCE(i.units_inspected,0)>0 "
                              "GROUP BY i.inspection_date", (lo, hi)).fetchall():
            if str(r["d"])[:10] in lots:
                lots[str(r["d"])[:10]][2] = float(r["n"] or 0)
    except Exception:
        conn.rollback()
        lots = {}
    out = {d: tuple(v) for d, v in lots.items() if v[0] > 0}
    out.update({d: tuple(v) for d, v in tally.items() if v[0] > 0})
    return out


def wip_before(ops, cum):
    """ops in seq order + op_wip result for one line/order -> {op_id: wip in front of it} (first op: None)."""
    out, prev = {}, None
    for o in ops:
        fwd, used = cum.get(o["id"], (0, 0))
        out[o["id"]] = max(prev - used, 0) if prev is not None else None
        prev = fwd
    return out


# ------------------------------------------------------------------ the bulletin
def bulletin(conn, order_id):
    """The order's operation bulletin (planning.pln_ops), in sequence."""
    oid = as_id(order_id)
    if not oid:
        return []
    return _memo(("bulletin", oid), lambda: [dict(r) for r in conn.execute(
        "SELECT id, order_id, seq, name, smv, operators, machine, skill_op FROM pln_ops "
        "WHERE order_id=? ORDER BY seq, id", (oid,)).fetchall()])


def running_order(conn, line_id, wd=None):
    """The order a line is working today: last scan, else last MES hour, else the
    current planning allocation."""
    lid = as_id(line_id)
    wd = wd or work_date()
    try:
        from flask import has_request_context, request
        batch = has_request_context() and request.method in ("GET", "HEAD")
    except Exception:
        batch = False
    if batch:     # one page asks for every line: 3 queries for all of them, not 3 per line
        return _memo(("running_orders", wd), lambda: running_orders(conn, wd)).get(lid)
    for sql, args in (
        ("SELECT order_id FROM gio_scans WHERE line_id=? AND work_date=? AND order_id IS NOT NULL "
         "AND voided=0 ORDER BY id DESC LIMIT 1", (lid, wd)),
        ("SELECT order_id FROM mes_hourly WHERE line_id=? AND order_id IS NOT NULL "
         "ORDER BY work_date DESC, hour_slot DESC LIMIT 1", (lid,)),
        ("SELECT a.order_id FROM pln_allocations a JOIN pln_lines l ON l.id = a.pline_id "
         "WHERE l.line_id=? AND a.status <> 'cancelled' AND a.start_date <= ? "
         "ORDER BY a.start_date DESC LIMIT 1", (lid, wd)),
    ):
        try:
            r = conn.execute(sql, args).fetchone()
        except Exception:
            conn.rollback()
            continue
        if r and r["order_id"]:
            return r["order_id"]
    return None


def running_orders(conn, wd=None):
    """{line_id: order_id} for every line, same precedence as running_order (last scan
    today, else last MES hour, else the current planning allocation) in 3 queries."""
    wd = wd or work_date()
    out = {}
    for sql, args in (
        ("SELECT line_id, order_id FROM gio_scans WHERE id IN (SELECT MAX(id) FROM gio_scans "
         "WHERE work_date=? AND order_id IS NOT NULL AND voided=0 GROUP BY line_id)", (wd,)),
        ("SELECT line_id, order_id FROM (SELECT line_id, order_id, ROW_NUMBER() OVER "
         "(PARTITION BY line_id ORDER BY work_date DESC, hour_slot DESC) AS rn FROM mes_hourly "
         "WHERE order_id IS NOT NULL AND line_id IS NOT NULL) x WHERE rn = 1", ()),
        ("SELECT line_id, order_id FROM (SELECT l.line_id AS line_id, a.order_id AS order_id, "
         "ROW_NUMBER() OVER (PARTITION BY l.line_id ORDER BY a.start_date DESC) AS rn "
         "FROM pln_allocations a JOIN pln_lines l ON l.id = a.pline_id "
         "WHERE a.status <> 'cancelled' AND a.start_date <= ? AND l.line_id IS NOT NULL) x WHERE rn = 1", (wd,)),
    ):
        try:
            for r in conn.execute(sql, args).fetchall():
                if r["order_id"] and r["line_id"] not in out:
                    out[r["line_id"]] = r["order_id"]
        except Exception:
            conn.rollback()
    return out


def order_label(conn, order_id):
    r = conn.execute("SELECT order_no, buyer, style_ref, style_name FROM ord_orders WHERE id=?",
                     (as_id(order_id) or 0,)).fetchone()
    return dict(r) if r else None


# ---------------------------------------------------------------------------- bell
def bell(conn, ext_key, severity, title, message, link="/gio", target_user=None):
    """One bell row per ext_key, forever (dedupe a re-run sweep / refresh).
    title/message are i18n-friendly English; push follows automatically."""
    if ext_key and conn.execute("SELECT 1 FROM notifications WHERE ext_key=?", (ext_key,)).fetchone():
        return False
    try:
        conn.execute("INSERT INTO notifications (severity, module, title, message, link, ext_key, "
                     "created_at, target_user) VALUES (?,?,?,?,?,?,?,?)",
                     (severity, "gio", title, message, link, ext_key, now_utc(), target_user))
    except Exception:
        conn.rollback()
        conn.execute("INSERT INTO notifications (severity, module, title, message, link, ext_key, "
                     "created_at) VALUES (?,?,?,?,?,?,?)",
                     (severity, "gio", title, message, link, ext_key, now_utc()))
    return True


def bell_line(conn, line_id, ext_key, severity, title, message, link="/gio"):
    """Address the line's supervisor if it has one, else broadcast to gio owners."""
    ln = line(conn, line_id)
    sup = (ln or {}).get("supervisor_user")
    bell(conn, ext_key + (":" + sup if sup else ""), severity, title, message, link, sup)
    if sup:   # the managers still see it once
        bell(conn, ext_key, severity, title, message, link, None)


# -------------------------------------------------------------------------- demo
def demo_allowed():
    """Demo seed only off production (dev, beta, tests). Never on the live DB."""
    env = (os.getenv("TC_ENV") or "development").lower()
    return env != "production" or (os.getenv("TC_BETA") or "").lower() in ("1", "true", "yes")


# ---------------------------------------------------------------------- registry
_LANES_CACHE = {}


def lane_modules():
    """Imported lane packages (app.gio.<lane>) that exist in this build."""
    if _LANES_CACHE:
        return list(_LANES_CACHE.values())
    for name in LANES:
        try:
            _LANES_CACHE[name] = importlib.import_module(f"app.gio.{name}")
        except ModuleNotFoundError as e:
            if e.name not in (f"app.gio.{name}",):
                raise
    return list(_LANES_CACHE.values())


def _collect(attr, *args):
    out = []
    for m in lane_modules():
        fn = getattr(m, attr, None)
        if not fn:
            continue
        try:
            res = fn(*args) if callable(fn) else fn
        except Exception:
            try:
                args[0].rollback()
            except Exception:
                pass
            continue
        if res:
            out.extend(res)
    return out


def tiles(user):
    """Hub tiles the user may open: [{lane, key, i18n, en, icon, endpoint, perm, desc_i18n, desc_en, group}]."""
    from app.security import user_has_permission
    return [t for t in _collect("TILES") if user_has_permission(user, t.get("perm") or "gio_view")]


def search(conn, q, user):
    return _collect("search", conn, q, user)


def my_work(conn, user):
    """[{title, sub, url, severity}] — things waiting on this user across the lanes."""
    return _collect("my_work", conn, user)


def sweep_all():
    """Scheduler entry: run every lane's sweep on its own connection."""
    from app.db import get_db
    conn = get_db()
    try:
        sweep(conn)
    finally:
        conn.close()


def sweep(conn):
    """Run every lane's alert sweep (throttled by the caller)."""
    for m in lane_modules():
        fn = getattr(m, "sweep", None)
        if fn:
            try:
                fn(conn)
                conn.commit()
            except Exception:
                conn.rollback()


# ------------------------------------------------------------------ setup / onboarding
def unlinked_lines(conn):
    """Maintenance line codes (mnt_machines.line_no) that reach no production line:
    [{code (most common spelling), machines, department (the most common one)}]."""
    from collections import Counter
    from app.gio.floor.services import _norm, line_map
    lmap = line_map(conn)
    try:
        rows = conn.execute("SELECT line_no, department FROM mnt_machines WHERE is_active=1 AND line_no IS NOT NULL "
                            "AND COALESCE(status,'') <> 'decommissioned'").fetchall()
    except Exception:
        conn.rollback()
        return []
    agg = {}
    for r in rows:
        k = _norm(r["line_no"])
        if not k or k in lmap:
            continue
        a = agg.setdefault(k, [0, Counter(), Counter()])
        a[0] += 1
        a[1][" ".join(str(r["line_no"]).split())] += 1
        if (r["department"] or "").strip():
            a[2][r["department"].strip()] += 1
    return [{"code": a[1].most_common(1)[0][0], "machines": a[0],
             "department": a[2].most_common(1)[0][0] if a[2] else ""} for _, a in sorted(agg.items())]


def link_lines(conn, add_codes, links, user):
    """Setup bulk action. links: [(code, line_id)] -> an alias (floor save_alias);
    add_codes -> one production_lines row each, named as written. Only codes that are
    still unlinked count (the boundary check); a row linked AND ticked is linked only.
    Returns (added, linked); the caller commits."""
    from app.gio.floor.services import _norm, save_alias
    open_ = {_norm(u["code"]): u for u in unlinked_lines(conn)}
    names = {_norm(r["name"]) for r in conn.execute("SELECT name FROM production_lines").fetchall()}
    added = linked = 0
    for code, lid in links:
        k = _norm(clean(code, 80))
        if k in open_ and as_id(lid) and save_alias(conn, open_[k]["code"], lid, user)[0]:
            open_.pop(k)
            linked += 1
    for code in add_codes:
        k = _norm(clean(code, 80))
        if k not in open_ or k in names:
            continue
        u = open_.pop(k)
        # same columns as app/routes/production.py add_line
        conn.execute("INSERT INTO production_lines (name, area, status, shift, target_output, actual_output, "
                     "operators, notes, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (u["code"], u["department"], "running", "A", 0, 0, 0, "", now_utc()))
        names.add(k)
        added += 1
    return added, linked


READY_STEPS = ("lines_linked", "supervisors", "operators", "bulletin", "roles", "defect_codes")


def readiness(conn):
    """Get-started checklist for the hub: [{key, done, n (still to do, or None), link, i18n, en}].
    The four yes/no probes share one round trip (the DB is far from the web box online);
    a failing query shows its steps as not done, never a 500."""
    from app.gio.constants import GIO_ROLE_PERMS
    from app.gio.i18n_keys import I18N
    act = lines(conn)
    ids = [r["id"] for r in act] or [0]  # 0 matches no line: keeps IN () valid
    rs = sorted(set(GIO_ROLE_PERMS) | {"production_manager"})
    try:
        p = conn.execute(
            "SELECT CASE WHEN EXISTS (SELECT 1 FROM gio_operators WHERE active=1 AND line_id IN (%s)) "
            "THEN 1 ELSE 0 END AS ops, "
            "CASE WHEN EXISTS (SELECT 1 FROM ord_orders o WHERE COALESCE(o.status,'') NOT IN "
            "('closed','cancelled','shipped') AND EXISTS (SELECT 1 FROM pln_ops p WHERE p.order_id=o.id)) "
            "THEN 1 ELSE 0 END AS bul, "
            "CASE WHEN EXISTS (SELECT 1 FROM users WHERE COALESCE(is_active,1)=1 AND role IN (%s)) "
            "THEN 1 ELSE 0 END AS rol, "
            "CASE WHEN EXISTS (SELECT 1 FROM gio_defect_codes WHERE COALESCE(active,1)=1) "
            "THEN 1 ELSE 0 END AS cod" % (",".join("?" * len(ids)), ",".join("?" * len(rs))),
            ids + rs).fetchone()
        probe = {k: bool(p[k]) for k in ("ops", "bul", "rol", "cod")}
    except Exception:
        conn.rollback()
        probe = {}

    def unlinked():
        n = len(unlinked_lines(conn))
        return n == 0, n

    def supervisors():
        n = sum(1 for r in act if not (r.get("supervisor_user") or "").strip())
        return bool(act) and n == 0, n

    def flag(k):
        return lambda: (probe.get(k, False), None)

    links = {"lines_linked": "/gio/setup#link-lines", "supervisors": "/gio/setup#lines",
             "operators": "/gio/capture/operators", "bulletin": "/gio/balance/bulletins",
             "roles": "/admin/", "defect_codes": "/gio/quality/codes"}
    out = []
    for key, fn in zip(READY_STEPS, (unlinked, supervisors, flag("ops"), flag("bul"), flag("rol"), flag("cod"))):
        try:
            done, n = fn()
        except Exception:
            conn.rollback()
            done, n = False, None
        out.append({"key": key, "done": bool(done), "n": n, "link": links[key], "i18n": "gio.ready." + key,
                    "en": I18N["gio.ready." + key][0]})
    return out
