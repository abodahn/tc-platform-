"""
Garments IO — line engineering lane: bulletins, Yamazumi, AI operator allocation,
machines, realistic targets, live bottlenecks and SMV deviations.
Hub hooks: TILES, search(), my_work(), sweep().
"""

TILES = [
    {"lane": "balance", "key": "yamazumi", "i18n": "gio.balance.tile.yamazumi", "en": "Line balancing & Yamazumi",
     "desc_i18n": "gio.balance.tile.yamazumi_d", "desc_en": "Work per station vs pitch and takt, planned or measured.",
     "icon": "chart", "endpoint": "gio.balance_index", "perm": "gio_view", "group": "engineering", "primary": True},
    {"lane": "balance", "key": "allocate", "i18n": "gio.balance.tile.allocate", "en": "AI operator allocation",
     "desc_i18n": "gio.balance.tile.allocate_d", "desc_en": "Who sits where today for the most output, by skill.",
     "icon": "sparkles", "endpoint": "gio.balance_allocate_home", "perm": "gio_plan", "group": "engineering",
     "primary": False},
    {"lane": "balance", "key": "live", "i18n": "gio.balance.tile.live", "en": "Live bottlenecks",
     "desc_i18n": "gio.balance.tile.live_d", "desc_en": "Pieces piling up between operations, every line.",
     "icon": "pulse", "endpoint": "gio.balance_live", "perm": "gio_view", "group": "floor", "primary": False},
    {"lane": "balance", "key": "deviations", "i18n": "gio.balance.tile.deviations", "en": "SMV deviations",
     "desc_i18n": "gio.balance.tile.deviations_d", "desc_en": "Operators slower than standard today, with the trend.",
     "icon": "trend", "endpoint": "gio.balance_deviations", "perm": "gio_view", "group": "engineering",
     "primary": False},
    {"lane": "balance", "key": "bulletins", "i18n": "gio.balance.tile.bulletins", "en": "Operation bulletins",
     "desc_i18n": "gio.balance.tile.bulletins_d", "desc_en": "Operations, SMV, machines and skills per order.",
     "icon": "report", "endpoint": "gio.balance_bulletins", "perm": "gio_view", "group": "engineering",
     "primary": False},
]


def _can(user, perm):
    from app.security import user_has_permission
    return bool(user) and user_has_permission(user, perm)


def search(conn, q, user):
    """Orders / styles that have a bulletin -> the bulletin page."""
    if not _can(user, "gio_view") or len((q or "").strip()) < 2:
        return []
    from app.gio.balance import services as svc
    return [{"type": "Operation bulletin", "name": "%s · %s" % (r["order_no"], r["style_ref"] or ""),
             "sub": "%d ops · SMV %.2f" % (r["n_ops"], float(r["smv"] or 0)),
             "url": "/gio/balance/order/%d/bulletin" % r["id"]}
            for r in svc.bulletin_orders(conn, q, limit=20) if r["n_ops"]][:8]


def my_work(conn, user):
    """Planners: every line. Supervisors: their own lines."""
    if not _can(user, "gio_view"):
        return []
    from app.gio import core
    from app.gio.balance import services as svc
    if _can(user, "gio_plan"):
        ids = None
    else:
        ids = {l["id"] for l in core.user_lines(conn, (user or {}).get("username"))}
        if not ids:
            return []
    out = []
    wd = core.work_date()
    planner = _can(user, "gio_plan")
    placed = {r["line_id"] for r in conn.execute("SELECT DISTINCT line_id FROM gio_assignments WHERE work_date=? "
                                                 "AND COALESCE(share_pct,100) > 0", (wd,)).fetchall()}
    for l in svc.live(conn, ids)["lines"]:
        if l["alert"] and l["scans"]:   # same gate as the bell: carried WIP matters once the line works today
            b = l["bottleneck"]
            out.append({"title": "Bottleneck on %s" % l["name"], "title_i18n": "gio.balance.mw.bottleneck",
                        "sub": "%s pcs waiting before %s" % (b["wip"], b["name"]),
                        "url": "/gio/balance/line/%d" % l["line_id"], "severity": "critical", "badge": b["wip"]})
        if l["scans"] and l["line_id"] not in placed:
            # a supervisor without gio_plan would get a 403 on the allocation page
            out.append({"title": "No operator allocation today: %s" % l["name"],
                        "title_i18n": "gio.balance.mw.no_alloc",
                        "sub": "%d scans today, nobody planned" % l["scans"],
                        "url": "/gio/balance/line/%d%s" % (l["line_id"], "/allocate" if planner else ""),
                        "severity": "warning",
                        "badge": None})
    return out


def sweep(conn):
    """Bell: a bottleneck over the WIP limit (once per line per hour) and an operator
    over SMV by more than the deviation limit (once per operator x operation x day)."""
    from app.gio import core
    from app.gio.balance import services as svc
    wd = core.work_date()
    hh = core.local_now().hour
    for l in svc.live(conn)["lines"]:
        if l["alert"] and l["scans"]:   # WIP carried from yesterday rings once the line works today, not overnight
            b = l["bottleneck"]
            core.bell_line(conn, l["line_id"], "gio:balance:bneck:%d:%s:%02d" % (l["line_id"], wd, hh), "warning",
                           "Bottleneck on %s" % l["name"],
                           "%s pcs waiting before %s (limit %s)" % (b["wip"], b["name"], l["threshold"]),
                           "/gio/balance/live")
    sup = {l["id"]: l.get("supervisor_user") for l in core.lines(conn, active_only=False)}
    for i in svc.deviations(conn, wd, trend=False)["items"]:
        if not i["line_id"]:
            continue
        # the line's supervisor only (a broadcast copy per slow operator flooded every manager's
        # bell); a line with no supervisor goes to the gio owners instead
        s = sup.get(i["line_id"])
        core.bell(conn, "gio:balance:smv:%d:%d:%s" % (i["employee_id"], i["op_id"], wd) + (":" + s if s else ""),
                  "warning", "Slower than SMV: %s" % i["name"],
                  "%s: %.2f min/pc vs SMV %.2f (+%s%%) on %d pcs" % (i["op_name"], i["actual"], i["smv"],
                                                                      i["dev_pct"], i["pcs"]),
                  "/gio/balance/deviations?line=%d" % i["line_id"], s)
