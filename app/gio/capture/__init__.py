"""
Garments IO / capture lane — bundle x operation x operator scanning.
Hub hooks: TILES, search(), my_work(), sweep(). Logic lives in services.py.
"""
from urllib.parse import quote

from app.gio import core

TILES = [
    {"lane": "capture", "key": "scan", "i18n": "gio.capture.tile.scan", "en": "Scan station",
     "desc_i18n": "gio.capture.tile.scan_d", "desc_en": "Badge, bundle, one tap: output is counted per operator.",
     "icon": "qr", "endpoint": "gio.capture_scan", "perm": "gio_entry", "group": "floor", "primary": True},
    {"lane": "capture", "key": "my_line", "i18n": "gio.capture.tile.my_line", "en": "My line",
     "desc_i18n": "gio.capture.tile.my_line_d", "desc_en": "This hour vs target, best operators, stuck bundles.",
     "icon": "target", "endpoint": "gio.capture_my_line", "perm": "gio_view", "group": "floor", "primary": False},
    {"lane": "capture", "key": "tickets", "i18n": "gio.capture.tile.tickets", "en": "Bundle tickets",
     "desc_i18n": "gio.capture.tile.tickets_d", "desc_en": "Turn a cut lay into bundles and print QR tickets.",
     "icon": "boxes", "endpoint": "gio.capture_tickets", "perm": "gio_entry", "group": "floor", "primary": False},
    {"lane": "capture", "key": "operators", "i18n": "gio.capture.tile.operators", "en": "Operators & badges",
     "desc_i18n": "gio.capture.tile.operators_d", "desc_en": "Who works on which line, and their scan badges.",
     "icon": "users", "endpoint": "gio.capture_operators", "perm": "gio_manage", "group": "setup", "primary": False},
]


def search(conn, q, user):
    from app.gio.capture import services as svc
    q = core.clean(q, 60)
    if len(q) < 2:
        return []
    like = "%" + core.norm_code(q) + "%"
    out = []
    for r in conn.execute("SELECT id, bundle_no, size, color, qty FROM mes_bundles WHERE UPPER(bundle_no) LIKE ? "
                          "ORDER BY id DESC LIMIT 6", (like,)).fetchall():
        out.append({"type": "Bundle", "name": r["bundle_no"],
                    "sub": " · ".join(str(x) for x in (r["size"], r["color"], r["qty"]) if x),
                    "url": "/gio/capture/bundle/%d" % r["id"]})
    for r in svc.list_operators(conn, q=q, limit=6):
        out.append({"type": "Operator", "name": r["employee_name"] or r["employee_code"],
                    "sub": " · ".join(str(x) for x in (r["badge"], r["employee_code"], r["line_name"]) if x),
                    "url": "/gio/capture/operators?q=%s" % quote(str(r["employee_code"]))})
    return out


def my_work(conn, user):
    from app.gio.capture import services as svc
    from app.security import user_has_permission
    out = []
    for ln in core.user_lines(conn, (user or {}).get("username")):
        stuck = svc.stuck_bundles(conn, ln["id"])
        if stuck:
            out.append({"title": "Bundles stuck over 60 min", "title_i18n": "gio.capture.mw.stuck",
                        "sub": ln["name"], "url": "/gio/capture/my-line?line=%d" % ln["id"],
                        "severity": "warning", "badge": len(stuck)})
        idle = [r for r in (svc.line_board(conn, ln["id"]) or {}).get("rows", []) if r["idle"]]
        if idle:
            out.append({"title": "Operators idle over 30 min", "title_i18n": "gio.capture.mw.idle",
                        "sub": ln["name"], "url": "/gio/capture/line/%d" % ln["id"],
                        "severity": "info", "badge": len(idle)})
    if user_has_permission(user, "gio_manage"):
        n = conn.execute("SELECT COUNT(*) AS c FROM gio_capture_pr_links WHERE status='reversal_needed'").fetchone()["c"]
        if n:
            out.append({"title": "Undone scans already in piece-rate", "title_i18n": "gio.capture.mw.reversal",
                        "sub": "", "url": "/gio/capture/operators#pr-flags", "severity": "warning", "badge": n})
        c = conn.execute("SELECT COUNT(*) AS c FROM gio_capture_sync WHERE work_date=? AND status='conflict'",
                         (core.work_date(),)).fetchone()["c"]
        if c:
            out.append({"title": "Typed hours block the scan count", "title_i18n": "gio.capture.mw.conflict",
                        "sub": "", "url": "/gio/capture/my-line", "severity": "info", "badge": c})
    return out


def sweep(conn):
    """Every 2 min from the hub: post scan lines to MES, bell stuck bundles (once a
    day per bundle), feed piece-rate for scans past the undo window."""
    from app.gio.capture import services as svc
    wd = core.work_date()
    for ln in core.lines(conn):
        if ln["capture_mode"] == "scan":
            try:
                svc.sync(conn, ln["id"], wd)
            except Exception:
                conn.rollback()
    names = {r["id"]: r["name"] for r in core.lines(conn, active_only=False)}
    for b in svc.stuck_bundles(conn):
        if not b["line_id"]:
            continue
        core.bell_line(conn, b["line_id"], "gio:capture:stuck:%s:%s" % (b["bundle_id"], wd), "warning",
                       "Bundle stuck: %s" % b["bundle_no"],
                       "No scan for %s min on %s. Next operation: %s." %
                       (b["minutes"], names.get(b["line_id"], "the line"), b["next_op"] or "-"),
                       "/gio/capture/bundle/%d" % b["bundle_id"])
    conn.commit()
    svc.feed_piece_rate(conn)
