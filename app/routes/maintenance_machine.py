"""
The one machine screen (/maintenance/m/<code>) plus fault codes, insights and QR
labels, on the maintenance blueprint (imported once at the end of
app/routes/maintenance.py). The logic is app/maintenance/machine_screen.py; this
file checks permissions, checks that the ticket / request in a POST belongs to the
machine in the URL, and answers JSON (fetch) or flash + redirect (plain form).
"""
import csv
import io
import os
import re
from urllib.parse import urlparse
from functools import lru_cache

from flask import abort, jsonify, redirect, render_template, request, url_for, Response

from app.auth import login_required
from app.db import get_db
from app.maintenance import constants as C
from app.maintenance import machine_screen as ms
from app.maintenance import services as svc
from app.maintenance.services import _parse_dt
from app.services.reports import _cell
from app.timefmt import now_local
from app.routes.maintenance import bp, _can, _can_test, _is_fixer, _may_test, _lang, _u, _require, _require_any, flash

PARTS_WAIT = ("spare_required", "waiting_stock", "waiting_approval", "approved_issue", "parts_issued")
LABEL_CAP = 300
# Refusals that mean "the job moved on under you": 409, and the screen reloads.
STALE = ("wrong_status", "no_session", "not_issued", "must_be_resolved", "ticket_closed",
         "invalid_transition", "request_closed")
_CODE = re.compile(r"[a-z0-9_]{2,40}")
# The 8 easy-report tiles, keyed by fault-code prefix (sew_needle -> sew).
TILES = (("sew", "🪡"), ("mech", "⚙️"), ("elec", "⚡"), ("motor", "🌡️"), ("air", "💨"),
         ("cut", "✂️"), ("safety", "⚠️"), ("other", "❓"))
MACHINE_EMOJI = ((r"overlock|serger", "🧵"), (r"sew|stitch|lockstitch|needle", "🪡"), (r"cut", "✂️"),
                 (r"embroid", "🎀"), (r"press|iron|finish|steam", "👔"), (r"button|kansai|bartack", "🔘"))


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
@lru_cache(maxsize=8)
def _dict(lang, mtime):
    from app.approvals.guide import _dict as load
    return load(lang)


def _tr(lang=None):
    """Server-side label lookup so the page reads right before (and without) JS."""
    from app.approvals.guide import _I18N
    lang = lang or (_lang() if _lang() in ("en", "ar", "tr") else "en")

    def get(code):
        try:
            return _dict(code, (_I18N / f"{code}.json").stat().st_mtime)
        except Exception:
            return {}
    d, en = get(lang), get("en")
    return lambda k: d.get(k) or en.get(k) or k


def _json():
    return request.headers.get("X-Requested-With") == "fetch"


def _reply(key, ok, err="", status=None, **extra):
    """fetch -> JSON with a status a screen can act on; plain form -> flash + back."""
    if _json():
        body = dict(extra, ok=bool(ok), error=err or None)
        return jsonify(body), status or (200 if ok else 409 if (err or "").split(":")[0] in STALE else 400)
    if ok:
        flash("mf.done", "success")
    else:
        flash("mf.err_" + (err or "generic").split(":")[0], "error")
    return redirect(url_for("maintenance.machine_screen", key=key))


def _machine(key):
    conn = get_db()
    try:
        m = ms.get_machine(conn, key)
    finally:
        conn.close()
    if not m:
        abort(404)
    return m


def _ticket_on(m, ticket_id):
    """The ticket named in the form, only if it is THIS machine's."""
    tid = svc._as_ticket_id(ticket_id)
    conn = get_db()
    try:
        t = conn.execute("SELECT * FROM mnt_tickets WHERE id=? AND machine_id=? AND is_active=1",
                         (tid, m["id"])).fetchone() if tid is not None else None
    finally:
        conn.close()
    return t


def _secs(ts):
    from datetime import datetime, timezone
    d = _parse_dt(ts)
    if not d:
        return 0
    return max(0, int((datetime.now(timezone.utc).replace(tzinfo=None) - d).total_seconds()))


def _emoji(mtype):
    ty = (mtype or "").lower()
    for rx, e in MACHINE_EMOJI:
        if re.search(rx, ty):
            return e
    return "🏭"


def _tiles(groups):
    """Symptom codes -> the 8 easy-report tiles (by code prefix); an admin code with
    an unknown prefix lands on the tile of its category, else 'other'."""
    by_grp = {"mechanical": "mech", "electrical": "elec", "motor": "motor", "pneumatic": "air",
              "safety": "safety"}
    tiles = {k: {"key": k, "emoji": e, "codes": []} for k, e in TILES}
    for g in groups:
        for c in g["codes"]:
            pre = c["code"].split("_", 1)[0]
            tiles[pre if pre in tiles else by_grp.get(c["grp"], "other")]["codes"].append(c)
    return [t for t in tiles.values() if t["codes"]]


def _filters():
    a = request.args
    return {k: (a.get(k) or "").strip()[:80] for k in
            ("date_from", "date_to", "type", "brand_model", "area", "line_no", "machine_id")}


# --------------------------------------------------------------------------
# the screen
# --------------------------------------------------------------------------
@bp.route("/m/<path:key>")
@login_required
def machine_screen(key):
    _require("maint_view")
    u = _u()
    conn = get_db()
    try:
        m = ms.get_machine(conn, key)
        if not m:
            flash("m_machine_not_found", "error")
            return redirect(url_for("maintenance.scan"))
        snap = ms.snapshot(conn, m, u)
        lang = _lang() if _lang() in ("en", "ar", "tr") else "en"
        t = snap["ticket"]
        # who may try the machine: one rule with the ticket page (routes.maintenance._may_test)
        perms = {
            "report": _can("maint_ticket_create"), "tech": _can("maint_technician"),
            "close": _can("maint_manage"),
            "time": _can("maint_manage"),     # a supervisor types a technician's time (no phone)
            "move": _can("maint_ticket_create") or _can("maint_technician") or _can("maint_manage"),
            "test": _may_test(t),
        }
        st = t["status"] if t else None
        mine = snap["my_session"] if snap["my_session"] and t and snap["my_session"]["ticket_id"] == t["id"] else None
        if not t:
            mode = "report" if perms["report"] else "idle"
        elif st == "resolved" and perms["report"] and not perms["close"]:
            mode = "report"   # repaired, only waiting for closure: a NEW fault can be reported
        elif st in PARTS_WAIT and not (st == "spare_required" and perms["tech"]):
            mode = "parts"
        elif st in ms.STARTABLE and perms["tech"]:
            mode = "running" if mine else "start"
        elif st == "testing" and perms["test"]:
            mode = "test"
        elif st == "resolved" and perms["close"]:
            mode = "close"
        else:
            mode = "status"
        tiles = _tiles(ms.fault_codes(conn, "symptom", lang)) if mode == "report" else []
        causes = [c for g in ms.fault_codes(conn, "cause", lang) for c in g["codes"]] \
            if mode in ("start", "running") else []
        compat = [dict(r) for r in conn.execute(
            "SELECT sp.id, sp.code, sp.name, sp.uom FROM mnt_spare_parts sp "
            "JOIN mnt_spare_compat sc ON sc.spare_id=sp.id WHERE sc.machine_id=? AND sp.is_active=1 "
            "ORDER BY sp.code LIMIT 30", (m["id"],)).fetchall()] if perms["tech"] and t else []
        places = {}
        if perms["move"]:
            for col in ("line_no", "area", "department", "location"):
                places[col] = [r["v"] for r in conn.execute(
                    f"SELECT DISTINCT {col} v FROM mnt_machines WHERE {col} IS NOT NULL AND {col}<>'' "
                    f"ORDER BY {col} LIMIT 300").fetchall()]
            for r in conn.execute("SELECT line_no, department, label_en, label_tr, code FROM mnt_locations "
                                  "ORDER BY code LIMIT 500").fetchall():
                for col, v in (("line_no", r["line_no"]), ("department", r["department"]),
                               ("location", r["label_en"] or r["label_tr"] or r["code"])):
                    if v and v not in places[col]:
                        places[col].append(v)
        names = {r["username"]: (r["full_name"] or r["username"]) for r in conn.execute(
            "SELECT username, full_name FROM users WHERE username IN (%s)" % ",".join(
                "?" * max(1, len(snap["sessions"]))),
            tuple(s["username"] for s in snap["sessions"]) or ("",)).fetchall()}
        techs = ms.technicians(conn) if perms["time"] and t else []
        manual = ms.manual_entries(conn, t["id"]) if perms["time"] and t else []
    finally:
        conn.close()
    workers = [dict(s, name=names.get(s["username"]) or s["username"], secs=_secs(s["started_at"]))
               for s in snap["sessions"]]
    return render_template(
        "maintenance/machine_screen.html", s=snap, m=snap["machine"], t=t, mode=mode, perms=perms,
        mine=dict(mine, secs=_secs(mine["started_at"])) if mine else None, workers=workers,
        elapsed_secs=_secs(t["created_at"]) if t else 0, tiles=tiles, causes=causes, compat=compat,
        places=places, emoji=_emoji(snap["machine"]["type"]), stages=ms.STAGES, tx=_tr(),
        techs=techs, manual=manual, me=u.get("id"), today=now_local().strftime("%Y-%m-%d"), max_min=ms.MANUAL_MAX_MIN,
        back_parent=url_for("maintenance.machine_profile", mid=snap["machine"]["id"]),
        active="maint_floor")


@bp.route("/m/<path:key>/report", methods=["POST"])
@login_required
def machine_report(key):
    _require("maint_ticket_create")
    m = _machine(key)
    f = request.form
    files = [x for x in request.files.getlist("photos") if x and x.filename]
    tid, err = ms.report_fault(m["id"], f.get("fault_code_id"), f.get("stopped") == "1",
                               f.get("note"), files, _u(), request.remote_addr)
    if err.startswith("duplicate_open:"):
        no = err.split(":", 1)[1]
        conn = get_db()
        try:
            row = conn.execute("SELECT id FROM mnt_tickets WHERE ticket_no=?", (no,)).fetchone()
        finally:
            conn.close()
        return _reply(m["code"], False, "duplicate_open", 409, ticket_no=no,
                      ticket_id=row["id"] if row else None)
    if err:
        return _reply(m["code"], False, err)
    conn = get_db()
    try:
        no = conn.execute("SELECT ticket_no FROM mnt_tickets WHERE id=?", (tid,)).fetchone()["ticket_no"]
    finally:
        conn.close()
    return _reply(m["code"], True, status=201, ticket_no=no, ticket_id=tid)


@bp.route("/m/<path:key>/work", methods=["POST"])
@login_required
def machine_work(key):
    _require("maint_technician")
    m = _machine(key)
    f, u, ip = request.form, _u(), request.remote_addr
    action = f.get("action") or ""
    if action == "received":
        conn = get_db()
        try:
            rq = conn.execute("SELECT r.id FROM mnt_requests r JOIN mnt_tickets t ON t.id=r.ticket_id "
                              "WHERE r.id=? AND t.machine_id=?",
                              (svc._as_ticket_id(f.get("request_id")), m["id"])).fetchone()
        finally:
            conn.close()
        if not rq:
            return _reply(m["code"], False, "wrong_machine", 404)
        ok, err = ms.parts_received(rq["id"], u, ip)
        return _reply(m["code"], ok, err)
    t = _ticket_on(m, f.get("ticket_id"))
    if not t:
        return _reply(m["code"], False, "wrong_machine", 404)
    if action == "start":
        ok, err = ms.start_work(t["id"], u, ip)
    elif action == "pause":
        ok, err = ms.pause_work(t["id"], u, ip)
    elif action == "parts":
        # one qty_<spare id> per ticked part, so an unticked row's qty can never shift onto another
        items = [{"spare_id": s, "qty": f.get(f"qty_{s}") or 1} for s in dict.fromkeys(f.getlist("spare_id"))]
        rid, err = ms.need_parts(t["id"], items, u, ip)
        ok = bool(rid) and not err
    elif action == "finish":
        ok, err = ms.finish_work(t["id"], f.get("cause_code_id"), f.get("running") != "0",
                                 f.get("note"), u, ip)
        if ok:      # optional repair photo: proof for whoever tests / closes it
            svc.save_attachments([x for x in request.files.getlist("photos") if x and x.filename],
                                 "ticket", t["id"], "repair", u)
    else:
        return _reply(m["code"], False, "bad_action")
    return _reply(m["code"], ok, err)


@bp.route("/m/<path:key>/handback", methods=["POST"])
@login_required
def machine_handback(key):
    m = _machine(key)
    t = _ticket_on(m, request.form.get("ticket_id"))
    u = _u()
    if not (_may_test(t) if t else _can_test()):   # the fixer may not pass his own repair here either
        abort(403)
    if not t:
        return _reply(m["code"], False, "wrong_machine", 404)
    ok, err = ms.hand_back(t["id"], request.form.get("ok") == "1", request.form.get("reason"), u,
                           request.remote_addr)
    return _reply(m["code"], ok, err)


@bp.route("/m/<path:key>/close", methods=["POST"])
@login_required
def machine_close(key):
    _require("maint_manage")
    m = _machine(key)
    t = _ticket_on(m, request.form.get("ticket_id"))
    if not t:
        return _reply(m["code"], False, "wrong_machine", 404)
    ok, err = ms.close(t["id"], _u(), request.remote_addr)
    return _reply(m["code"], ok, err)


@bp.route("/m/<path:key>/time", methods=["POST"])
@login_required
def machine_time(key):
    """Manual technician time: action=add (technician, minutes, day, note) | delete (labour_id)."""
    _require("maint_manage")
    m = _machine(key)
    f = request.form
    t = _ticket_on(m, f.get("ticket_id"))
    if not t:
        return _reply(m["code"], False, "wrong_machine", 404)
    if f.get("action") == "delete":
        ok, err = ms.delete_manual_time(f.get("labour_id"), t["id"], _u(), request.remote_addr)
        return _reply(m["code"], ok, err, None if ok else (403 if err == "not_yours" else 404))
    lid, err = ms.add_manual_time(t["id"], f.get("tech_id"), f.get("minutes"), f.get("day"), f.get("note"),
                                  _u(), request.remote_addr)
    return _reply(m["code"], bool(lid), err)


@bp.route("/m/<path:key>/move", methods=["POST"])
@login_required
def machine_move(key):
    _require_any("maint_ticket_create", "maint_technician", "maint_manage")
    m = _machine(key)
    f = request.form
    mid, err = ms.move_machine(m["id"], {k: f.get(k) for k in ("department", "area", "line_no", "location")},
                               f.get("note"), _u(), request.remote_addr)
    return _reply(m["code"], bool(mid), err)


# --------------------------------------------------------------------------
# fault codes (managers / admins)
# --------------------------------------------------------------------------
@bp.route("/fault-codes", methods=["GET", "POST"])
@login_required
def fault_codes():
    _require_any("maint_manage", "maint_admin")
    if request.method == "POST":
        f, u = request.form, _u()
        action = f.get("action")
        kind = f.get("kind") if f.get("kind") in ("symptom", "cause") else "symptom"
        grp = f.get("grp") or ""
        if grp not in (C.ISSUE_CATEGORIES if kind == "symptom" else C.ROOT_CAUSES):
            grp = "other" if kind == "symptom" else "unknown"
        fields = {"grp": grp, "icon": (f.get("icon") or "").strip()[:8],
                  "name_en": (f.get("name_en") or "").strip()[:80],
                  "name_ar": (f.get("name_ar") or "").strip()[:80],
                  "name_tr": (f.get("name_tr") or "").strip()[:80]}
        try:
            fields["sort"] = max(0, min(9999, int(f.get("sort") or 100)))
        except ValueError:
            fields["sort"] = 100
        conn = get_db()
        try:
            if action == "add":
                code = (f.get("code") or "").strip().lower()
                if not _CODE.fullmatch(code) or not fields["name_en"]:
                    flash("mf.err_bad_code", "error")
                elif conn.execute("SELECT 1 FROM mnt_fault_codes WHERE code=?", (code,)).fetchone():
                    flash("mf.err_code_exists", "error")
                else:
                    cur = conn.execute(
                        "INSERT INTO mnt_fault_codes (code,kind,grp,icon,name_en,name_ar,name_tr,sort,"
                        "is_active,created_at) VALUES (?,?,?,?,?,?,?,?,1,?)",
                        (code, kind, fields["grp"], fields["icon"], fields["name_en"],
                         fields["name_ar"] or None, fields["name_tr"] or None, fields["sort"], svc._now()))
                    svc.audit(conn, u, "fault_code_add", "fault_code", cur.lastrowid, None, code,
                              ip=request.remote_addr)
                    conn.commit()
                    flash("m_saved", "success")
            elif action in ("edit", "toggle"):
                row = conn.execute("SELECT * FROM mnt_fault_codes WHERE id=?",
                                   (svc._as_ticket_id(f.get("id")),)).fetchone()
                if not row:
                    abort(404)
                if action == "toggle":
                    conn.execute("UPDATE mnt_fault_codes SET is_active=? WHERE id=?",
                                 (0 if row["is_active"] else 1, row["id"]))
                elif not fields["name_en"]:
                    flash("mf.err_bad_code", "error")
                    return redirect(url_for("maintenance.fault_codes"))
                else:
                    fields["grp"] = fields["grp"] if fields["grp"] in (
                        C.ISSUE_CATEGORIES if row["kind"] == "symptom" else C.ROOT_CAUSES) else row["grp"]
                    ext = (f.get("ext_key") or "").strip() if row["kind"] == "symptom" else ""
                    ext = str(int(ext)) if re.fullmatch(r"\d{1,9}", ext) else ("" if not ext else None)
                    if ext is None or (ext and conn.execute(
                            "SELECT 1 FROM mnt_fault_codes WHERE ext_key=? AND id<>?", (ext, row["id"])).fetchone()):
                        flash("mf.err_terminal_taken", "error")
                        return redirect(url_for("maintenance.fault_codes"))
                    conn.execute("UPDATE mnt_fault_codes SET grp=?, icon=?, name_en=?, name_ar=?, name_tr=?, "
                                 "sort=?, ext_key=? WHERE id=?",
                                 (fields["grp"], fields["icon"], fields["name_en"], fields["name_ar"] or None,
                                  fields["name_tr"] or None, fields["sort"], ext or None, row["id"]))
                svc.audit(conn, u, "fault_code_" + action, "fault_code", row["id"], row["name_en"],
                          fields["name_en"] if action == "edit" else str(1 - (row["is_active"] or 0)),
                          ip=request.remote_addr)
                conn.commit()
                flash("m_saved", "success")
        finally:
            conn.close()
        return redirect(url_for("maintenance.fault_codes"))
    return _fc_page()


def _fc_page(result=None, errors=None):
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM mnt_fault_codes ORDER BY kind DESC, sort, id").fetchall()
        used = {r["fault_code_id"]: r["n"] for r in conn.execute(
            "SELECT fault_code_id, COUNT(*) n FROM mnt_tickets WHERE fault_code_id IS NOT NULL "
            "GROUP BY fault_code_id").fetchall()}
        history = ms.history_titles(conn)
        # TC Terminal fault types seen so far (machine_events leaves a 'fault:<id>' row for each)
        terms = [(r["ext_key"][6:], r["ext_name"] or "") for r in conn.execute(
            "SELECT ext_key, ext_name FROM mnt_ext_map WHERE ext_key LIKE 'fault:%' ORDER BY id").fetchall()]
    finally:
        conn.close()
    a = request.args
    pre = {k: (a.get(k) or "").strip()[:80] for k in ("code", "grp", "name_en", "name_ar")}
    return render_template("maintenance/fault_codes.html", rows=rows, used=used, history=history,
                           terms=terms, pre=pre, result=result, errors=errors or [],
                           cats=C.ISSUE_CATEGORIES, causes=C.ROOT_CAUSES, active="maint_settings")


@bp.route("/fault-codes/export")
@login_required
def fault_codes_export():
    """?fmt=xlsx|csv; ?template=1 -> the headers only."""
    _require_any("maint_manage", "maint_admin")
    from app.services.reports import export
    fmt = "csv" if request.args.get("fmt") == "csv" else "xlsx"
    tpl = request.args.get("template") == "1"
    if tpl:
        rows = []
    else:
        conn = get_db()
        try:
            rows = ms.export_fault_codes(conn)
        finally:
            conn.close()
    data, mime, ext = export({"label": "fault_codes", "columns": [(c, c) for c in ms.FC_COLS]}, rows, fmt)
    name = "fault_codes_template" if tpl else "fault_codes"
    return Response(data, mimetype=mime, headers={"Content-Disposition": f"attachment; filename={name}.{ext}"})


@bp.route("/fault-codes/import", methods=["POST"])
@login_required
def fault_codes_import():
    _require_any("maint_manage", "maint_admin")
    from app.tabular import read_grid, TableError
    f = request.files.get("file")
    if not f or not f.filename:
        flash("m_import_choose_file", "error")
        return redirect(url_for("maintenance.fault_codes"))
    try:
        grid, _meta = read_grid(f)
    except TableError as exc:
        flash(str(exc), "error")     # written to be shown to a user
        return redirect(url_for("maintenance.fault_codes"))
    conn = get_db()
    try:
        summary, errors = ms.import_fault_codes(conn, grid, _u(), request.remote_addr)
    finally:
        conn.close()
    return _fc_page(result=summary, errors=errors)


# --------------------------------------------------------------------------
# insights: most replaced parts, most frequent faults, technician time
# --------------------------------------------------------------------------
@bp.route("/insights")
@login_required
def insights():
    _require("maint_view")
    tab = request.args.get("tab") if request.args.get("tab") in ("parts", "faults", "tech") else "parts"
    f = _filters()
    money = ms.can_see_cost(_u())
    lang = _lang() if _lang() in ("en", "ar", "tr") else "en"
    conn = get_db()
    try:
        if tab == "parts":
            rows = ms.top_parts(conn, f, limit=200, money=money)
        elif tab == "faults":
            rows = ms.top_faults(conn, f, limit=200, lang=lang)
        else:
            rows = ms.tech_time(conn, f)
        if request.args.get("export") == "csv":
            cols = {"parts": ["code", "name", "uom", "qty", "tickets", "machines"] + (["value"] if money else []),
                    "faults": ["code", "label", "category", "old", "n", "machines", "stopped", "labour_min"],
                    "tech": ["name", "username", "tickets", "minutes", "est_min", "est_tickets", "avg_min"]}[tab]
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(cols)
            for r in rows:   # _cell: names / codes are typed by people -> no formula injection
                w.writerow([_cell(r.get(c)) if r.get(c) is not None else "" for c in cols])
            return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                            headers={"Content-Disposition": f"attachment; filename=maintenance_{tab}.csv"})
        opts = {col: [r["v"] for r in conn.execute(
            f"SELECT DISTINCT {src} v FROM {tbl} WHERE {src} IS NOT NULL AND {src}<>'' ORDER BY {src} LIMIT 400"
        ).fetchall()] for col, src, tbl in (("type", "type", "mnt_machines"), ("area", "area", "mnt_tickets"),
                                             ("line_no", "line_no", "mnt_tickets"))}
        since = ms.history_since(conn)
    finally:
        conn.close()
    return render_template("maintenance/insights.html", tab=tab, rows=rows, f=f, money=money, opts=opts,
                           since=since,
                           kept={k: v for k, v in f.items() if v},
                           can_codes=_can("maint_manage") or _can("maint_admin"), active="maint_insights")


# --------------------------------------------------------------------------
# QR sticker sheet
# --------------------------------------------------------------------------
@bp.route("/labels")
@login_required
def labels():
    _require("maint_view")
    a = request.args
    f = {k: (a.get(k) or "").strip()[:80] for k in ("area", "line_no", "type", "q")}
    sql, args = "SELECT id, code, name, type, area, line_no, report_token FROM mnt_machines WHERE is_active=1", []
    for col in ("area", "line_no", "type"):
        if f[col]:
            sql += f" AND {col}=?"
            args.append(f[col])
    if f["q"]:
        sql += " AND (LOWER(code) LIKE ? OR LOWER(name) LIKE ?)"
        args += ["%" + f["q"].lower() + "%"] * 2
    conn = get_db()
    try:
        rows = conn.execute(sql + " ORDER BY code LIMIT ?", (*args, LABEL_CAP + 1)).fetchall()
        public_on = _public_on(conn)
        opts = {col: [r["v"] for r in conn.execute(
            f"SELECT DISTINCT {col} v FROM mnt_machines WHERE is_active=1 AND {col} IS NOT NULL AND {col}<>'' "
            f"ORDER BY {col} LIMIT 400").fetchall()] for col in ("area", "line_no", "type")}
    finally:
        conn.close()
    return render_template("maintenance/labels.html", rows=rows[:LABEL_CAP], more=len(rows) > LABEL_CAP,
                           cap=LABEL_CAP, f=f, opts=opts, filtered=any(f.values()), public_on=public_on, tx=_tr(),
                           public_url="" if sticker_here() else _public_url(),
                           # no PUBLIC_URL: the stickers point at whatever address this page was opened on
                           no_public=request.url_root.rstrip("/") if not _public_url() else "",
                           can_admin=_can("maint_admin"), can_rotate=_can("maint_manage") or _can("maint_admin"),
                           active="maint_labels")


@bp.route("/labels/public-qr", methods=["POST"])
@login_required
def labels_public_qr():
    """Switch the no-sign-in sticker report on / off (maintenance settings permission)."""
    _require("maint_admin")
    on = "1" if request.form.get("on") == "1" else "0"
    conn = get_db()
    try:
        if not conn.execute("UPDATE mnt_settings SET value=? WHERE key='public_qr_report'", (on,)).rowcount:
            conn.execute("INSERT INTO mnt_settings (key,value) VALUES ('public_qr_report',?)", (on,))
        svc.audit(conn, _u(), "setting_change", "setting", None, None, "public_qr_report=" + on,
                  ip=request.remote_addr)
        conn.commit()
    finally:
        conn.close()
    flash("m_saved", "success")
    return redirect(url_for("maintenance.labels"))


@bp.route("/labels/<int:mid>/new-code", methods=["POST"])
@login_required
def labels_new_code(mid):
    """New sticker code for one machine (its sticker URL was abused): the old one stops at once."""
    _require_any("maint_manage", "maint_admin")
    conn = get_db()
    try:
        m = conn.execute("SELECT code FROM mnt_machines WHERE id=?", (mid,)).fetchone()
        if not m or not ms.rotate_qr_token(conn, mid, _u(), request.remote_addr):
            abort(404)
    finally:
        conn.close()
    flash("mf.pub_rotated", "success")
    return redirect(url_for("maintenance.labels", q=m["code"]))


# --------------------------------------------------------------------------
# public fault report from the sticker: NO login on purpose (most floor workers have no
# account). The token is secret (secrets.token_urlsafe), the page shows the machine and
# its open ticket's stage only, CSRF still applies, ms.public_report throttles.
# --------------------------------------------------------------------------
_PUB_DONE = ("new", "again", "wait", "busy", "off", "err", "tested", "back", "reason", "who", "fixer")


def _public_url():
    from config import Config
    return (getattr(Config, "PUBLIC_URL", "") or "").strip().rstrip("/")


def sticker_here():
    """True when this copy IS the PUBLIC_URL host (or none is set). The sticker token lives in
    this database only, so the LAN copy and the cloud copy each mint their own: a sticker
    printed on a copy that is not PUBLIC_URL must point back at that copy."""
    pub = _public_url()
    return not pub or urlparse(pub).netloc.lower() == request.host.lower()


def _pub_lang(v):
    return v if v in ("en", "ar", "tr") else "ar"


def _public_on(conn):
    return svc._setting(conn, "public_qr_report", "1") == "1"


def _client_ip():
    # TC_PROXY_HOPS = proxies in front that append to X-Forwarded-For (cloud: 1, the default;
    # on-prem with no proxy: 0, else a client could forge the header). Same rule as ProxyFix.
    try:
        hops = max(0, int(os.environ.get("TC_PROXY_HOPS", "1")))
    except ValueError:
        hops = 1
    xff = [h.strip() for h in request.headers.get("X-Forwarded-For", "").split(",") if h.strip()]
    return ((xff[-hops] if 0 < hops <= len(xff) else request.remote_addr) or "")[:64]


def _signed_name(typed):
    """The name typed on the sticker form, else the signed-in account's name (staff with no
    maintenance role use the sticker too), else '' (anonymous)."""
    typed, u = " ".join(str(typed or "").split()), _u()
    return typed or (u and (u.get("full_name") or u.get("username"))) or ""


def _fixer_here(conn, m):
    """Signed in as the technician who repaired this machine's ticket now in testing."""
    t = ms.open_ticket(conn, m["id"]) if _u() else None
    return bool(t and t["status"] == "testing" and not _may_test(t) and _is_fixer(t, _u()))


@bp.route("/q/<token>")
def public_report(token):
    conn = get_db()
    try:
        m = ms.machine_by_token(conn, token)
        if not m:
            abort(404)
        if _u() and _can("maint_view"):
            return redirect(url_for("maintenance.machine_screen", key=m["code"]))
        on = _public_on(conn)
        lang = _pub_lang(request.args.get("lang"))
        stage, fixed_at = ms.public_stage(conn, m["id"]) if on else (None, None)
        # tried OK: say so, and still let a NEW fault be reported
        tiles = _tiles(ms.fault_codes(conn, "symptom", lang)) if on and stage in (None, "tested") else []
        # the signed-in fixer sees the refusal up front, not the hand-back buttons
        fixer = on and stage == "done" and _fixer_here(conn, m)
    finally:
        conn.close()
    done = "fixer" if fixer else request.args.get("done")
    return render_template(
        "maintenance/public_report.html", m=m, token=token, on=on, stage=stage, fixed_at=fixed_at,
        decom=svc.machine_out_of_service(m),
        tiles=tiles, lang=lang,
        tx=_tr(lang), stages=ms.STAGES[:4], done=done if done in _PUB_DONE else None,
        emoji=_emoji(m["type"]),
        # signed in already (no maintenance role, else redirected above): the staff link leads nowhere
        login=None if _u() else url_for("auth.login", next=url_for("maintenance.machine_screen", key=m["code"])))


@bp.route("/q/<token>/report", methods=["POST"])
def public_report_post(token):
    f = request.form
    lang = _pub_lang(f.get("lang"))
    conn = get_db()
    try:
        m = ms.machine_by_token(conn, token)
        if not m:
            abort(404)
        on = _public_on(conn)
    finally:
        conn.close()
    res = "off"
    if on:
        _tid, res = ms.public_report(m["id"], f.get("fault_code_id"), f.get("stopped") == "1",
                                     _signed_name(f.get("reporter")), f.get("note"), _client_ip(), lang)
    return redirect(url_for("maintenance.public_report", token=token, lang=lang,
                            done=res if res in _PUB_DONE else "err"))


@bp.route("/q/<token>/handback", methods=["POST"])
def public_handback(token):
    """The worker who reported it tries the machine: works -> resolved, still bad -> repair."""
    f = request.form
    lang = _pub_lang(f.get("lang"))
    conn = get_db()
    try:
        m = ms.machine_by_token(conn, token)
        if not m:
            abort(404)
        on = _public_on(conn)
        fixer = on and _fixer_here(conn, m)
    finally:
        conn.close()
    if fixer:
        res = "fixer"   # signed in as the one who repaired it: the ticket page's one-test rule
    else:
        res = ms.public_handback(m["id"], f.get("ok") == "1", f.get("reason"), _client_ip(), lang,
                                 tester=_signed_name(f.get("tester"))) if on else "off"
    return redirect(url_for("maintenance.public_report", token=token, lang=lang,
                            done=res if res in _PUB_DONE else "err"))
