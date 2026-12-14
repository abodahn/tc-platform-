"""
Garments IO / floor lane routes (all under /gio/floor/..., endpoints floor_*).

TV links (/gio/floor/tv/<token>) are the only routes without @login_required: they
answer without a login ONLY when the owner switched tv_public on (default off);
otherwise a signed-in gio_view user can open them and everyone else gets a polite
page. TV payloads carry no costs and no people beyond counts.
"""
from flask import jsonify, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.floor import services as svc
from app.routes.gio import bp, flash_res, safe_back, sweep_throttled
from app.security import user_has_permission

_KEYS = {}


def _keys():
    if not _KEYS:
        from app.gio.i18n_keys import all_keys
        _KEYS.update(all_keys())
    return _KEYS


def _tx(lang):
    i = svc.LANGS.index(lang) if lang in svc.LANGS else 0
    keys = _keys()

    def tx(k):
        v = keys.get(k)
        return (v[i] or v[0]) if v else k
    return tx


def _lang(default=None):
    lg = core.clean(request.args.get("lang"), 4)
    if lg in svc.LANGS:
        return lg
    u = current_user()
    for v in (default, (u or {}).get("lang_pref")):
        if v in svc.LANGS:
            return v
    return "en"


def _bad(key="gio.err.bad_value", code=400):
    return jsonify({"ok": False, "error_key": key}), code


# ------------------------------------------------------------------ overview
@bp.route("/floor/overview")
@login_required
@permission_required("gio_view")
def floor_overview():
    sweep_throttled()   # a stop must not wait for someone to open the hub
    user = current_user()
    conn = get_db()
    try:
        factory = core.clean(request.args.get("factory"), 80) or None
        d = svc.overview(conn, factory, user.get("username"))
        if factory and factory not in d["factories"]:   # unknown factory: show all (rare second pass)
            d = svc.overview(conn, None, user.get("username"))
    finally:
        conn.close()
    return render_template("gio/floor/overview.html", active="gio", d=d)


# ------------------------------------------------------------ machines (MMS)
@bp.route("/floor/machines")
@login_required
@permission_required("gio_view")
def floor_machines():
    sweep_throttled()   # a stop must not wait for someone to open the hub
    days = core.as_int(request.args.get("days"), 1, 366, 30)
    group = core.clean(request.args.get("group"), 20) or "line"
    conn = get_db()
    try:
        k = svc.machine_kpis(conn, days if days in svc.WINDOWS else 30, group if group in svc.GROUPS else "line")
        down, _ = svc.down_now(conn)
        old, _ = svc.down_now(conn, old=True)
        ls = core.lines(conn)
    finally:
        conn.close()
    return render_template("gio/floor/machines.html", active="gio", k=k, down=down, old=old, lines=ls,
                           windows=svc.WINDOWS, groups=svc.GROUPS)


@bp.route("/floor/machines/alias", methods=["POST"])
@login_required
@permission_required("gio_manage")
def floor_alias():
    conn = get_db()
    try:
        res = svc.save_alias(conn, request.form.get("alias"), request.form.get("line_id"),
                             current_user()["username"])
        if res[0]:
            conn.commit()
        flash_res(res)
    finally:
        conn.close()
    return redirect(safe_back(url_for("gio.floor_machines")) + "#unmapped")


@bp.route("/floor/downtime")
@login_required
@permission_required("gio_view")
def floor_downtime():
    sweep_throttled()   # a stop must not wait for someone to open the hub
    user = current_user()
    lid = core.as_id(request.args.get("line"))
    conn = get_db()
    try:
        d = svc.line_downtime(conn)
        mine = {r["id"] for r in core.user_lines(conn, user.get("username"))}
    finally:
        conn.close()
    if lid:
        d["lines"] = [x for x in d["lines"] if x["line_id"] == lid]
    else:   # my lines first
        d["lines"].sort(key=lambda x: x["line_id"] not in mine)
    return render_template("gio/floor/downtime.html", active="gio", d=d, mine=mine, line_id=lid)


# ---------------------------------------------------------- TV: launcher + displays
@bp.route("/floor/tv")
@login_required
@permission_required("gio_view")
def floor_tv():
    user = current_user()
    manage = user_has_permission(user, "gio_manage")
    conn = get_db()
    try:
        ls = core.lines(conn)
        ds = svc.displays(conn) if manage else []
        public = core.setting(conn, "tv_public")
        rotate = core.setting(conn, "tv_rotate_sec")
    finally:
        conn.close()
    mine = [r["id"] for r in ls if (r.get("supervisor_user") or "").lower() == (user.get("username") or "").lower()]
    return render_template("gio/floor/tv.html", active="gio", lines=ls, displays=ds, manage=manage,
                           public=public, rotate=rotate, screens=svc.SCREENS, langs=svc.LANGS,
                           my_line=mine[0] if mine else None)


@bp.route("/floor/displays", methods=["POST"])
@login_required
@permission_required("gio_manage")
def floor_display_create():
    conn = get_db()
    try:
        ok, res = svc.create_display(conn, request.form, current_user()["username"])
        if ok:
            conn.commit()
            flash_res((True, "gio.floor.msg.display_created"))
            return redirect(url_for("gio.floor_tv") + "#d%s" % res)
        flash_res((False, res))
    finally:
        conn.close()
    return redirect(url_for("gio.floor_tv"))


@bp.route("/floor/displays/<int:did>/revoke", methods=["POST"])
@login_required
@permission_required("gio_manage")
def floor_display_revoke(did):
    conn = get_db()
    try:
        res = svc.revoke_display(conn, did, current_user()["username"])
        if res[0]:
            conn.commit()
        flash_res(res)
    finally:
        conn.close()
    return redirect(url_for("gio.floor_tv"))


# ------------------------------------------------------------- TV: the screens
def _render_tv(screens, line_id, lang, data_url, title, rotate):
    tx = _tx(lang)
    keys = {k: tx(k) for k in _keys() if k.startswith("gio.floor.tv.")}
    return render_template("gio/floor/tv_play.html", tx=tx, T=keys, lang=lang, screens=screens,
                           line_id=line_id, data_url=data_url, title=title, rotate=rotate,
                           stale_sec=svc.STALE_SEC)


def _tv_message(lang, key, code):
    tx = _tx(lang)
    return render_template("gio/floor/tv_message.html", tx=tx, lang=lang, key=key,
                           login=url_for("auth.login", next=request.path)), code


def _tv_allowed(conn):
    if core.setting(conn, "tv_public"):
        return True, None
    u = current_user()
    if not u:
        return False, "gio.floor.tv.private"
    if not user_has_permission(u, "gio_view"):
        return False, "gio.floor.tv.forbidden"
    return True, None


def _parse_screens(raw):
    picked = [s for s in core.clean(raw, 120).split(",") if s]
    return [s for s in svc.SCREENS if s in picked]


@bp.route("/floor/tv/live")
@login_required
@permission_required("gio_view")
def floor_tv_live():
    screens = _parse_screens(request.args.get("screens")) or list(svc.SCREENS)
    lid = core.as_id(request.args.get("line"))
    conn = get_db()
    try:
        ln = core.line(conn, lid) if lid else None
        rotate = core.setting(conn, "tv_rotate_sec")
    finally:
        conn.close()
    lang = _lang()
    data_url = url_for("gio.floor_tv_live_data", line=ln["id"] if ln else None)
    return _render_tv(screens, ln["id"] if ln else None, lang, data_url,
                      ln["name"] if ln else _tx(lang)("gio.floor.tv.all_lines"), rotate)


@bp.route("/floor/tv/live/data.json")
@login_required
@permission_required("gio_view")
def floor_tv_live_data():
    sweep_throttled()   # a running TV keeps machine-stop alerts flowing
    screen = core.clean(request.args.get("screen"), 20)
    if screen not in svc.SCREENS:
        return _bad()
    raw_line = core.clean(request.args.get("line"), 12)
    lid = core.as_id(raw_line) if raw_line else None
    if raw_line and not lid:
        return _bad()
    conn = get_db()
    try:
        return jsonify({"ok": True, "data": svc.cached_screen(conn, screen, lid)})
    finally:
        conn.close()


@bp.route("/floor/tv/<token>")
def floor_tv_display(token):
    conn = get_db()
    try:
        ok, why = _tv_allowed(conn)
        if not ok:
            return _tv_message(_lang(), why, 403)
        d = svc.display_by_token(conn, token)
        if not d:
            return _tv_message(_lang(), "gio.floor.tv.unknown", 404)
        rotate = core.setting(conn, "tv_rotate_sec")
        ln = core.line(conn, d["playlist"]["line_id"]) if d["playlist"]["line_id"] else None
    finally:
        conn.close()
    lang = _lang(d.get("lang"))
    return _render_tv(d["playlist"]["screens"], ln["id"] if ln else None, lang,
                      url_for("gio.floor_tv_display_data", token=token),
                      ln["name"] if ln else d["name"], rotate)


@bp.route("/floor/tv/<token>/data.json")
def floor_tv_display_data(token):
    conn = get_db()
    try:
        ok, why = _tv_allowed(conn)
        if not ok:
            return _bad(why, 403)
        d = svc.display_by_token(conn, token)
        if not d:
            return _bad("gio.floor.tv.unknown", 404)
        # only a real, allowed TV drives the sweep (throttled globally to 2 min); a
        # stranger guessing tokens must not make the server run every lane's alert checks
        sweep_throttled()
        screen = core.clean(request.args.get("screen"), 20)
        if screen not in d["playlist"]["screens"]:
            return _bad()
        svc.touch_display(conn, d["id"])
        return jsonify({"ok": True, "data": svc.cached_screen(conn, screen, d["playlist"]["line_id"])})
    finally:
        conn.close()

