"""
Garments IO hub (/gio). ONE sidebar entry; everything else is a big tile on this
page, contributed by the lanes (app/gio/<lane>/views.py registers its routes on
this same blueprint and lists its tiles in app/gio/<lane>/__init__.py TILES).
"""
import importlib
import os
import time
from urllib.parse import urlsplit

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db, log_audit
from app.gio import core
from app.security import user_has_permission
from app.gio.constants import CAPTURE_MODES, DEFAULTS, GARMENT_TYPES, GROUP_ORDER, LANES

bp = Blueprint("gio", __name__, url_prefix="/gio")

_SWEEP_AT = [0.0]
_SWEEP_EVERY = 120  # s


def sweep_throttled():
    now = time.time()
    if now - _SWEEP_AT[0] < _SWEEP_EVERY:
        return
    _SWEEP_AT[0] = now
    conn = get_db()
    try:
        core.sweep(conn)
    finally:
        conn.close()


def flash_res(res, ok_key="gio.msg.saved"):
    ok, msg = res
    flash(msg if isinstance(msg, str) else ok_key, "success" if ok else "error")
    return ok


def safe_back(default):
    ref = request.referrer or ""
    # host only: behind the TLS proxy host_url says http while the browser says https
    return ref if urlsplit(ref).netloc == request.host else default


# ------------------------------------------------------------------- summary
def _summary(conn):
    """Live strip for the hub: output vs target, efficiency, OEE, DHU/RFT, machines
    down, WIP. Each block reads the owning module and drops out on failure."""
    # every key the template reads exists (None = "—"): an empty factory (no MES, no checks
    # today) must render dashes, not crash on a missing key
    s = dict.fromkeys(("mes_date", "output", "target", "achievement", "efficiency", "oee", "rag", "wip",
                       "dhu", "rft", "down", "down_old"))
    s["work_date"] = core.work_date()
    try:
        from app.mes import services as mes
        d = mes.dashboard(None)
        s.update({"mes_date": d["work_date"], "output": d["t"]["actual"], "target": d["t"]["target"],
                  "achievement": d["t"]["achievement"], "efficiency": d["t"]["efficiency"],
                  "oee": d["t"]["oee"], "rag": d["t"]["rag"], "wip": d.get("wip_units")})
    except Exception:
        conn.rollback()
    s["dhu_limit"] = core.setting(conn, "dhu_line_alert")
    try:
        s.update(_quality_today(conn, s["work_date"]))
    except Exception:
        conn.rollback()
    try:
        from app.gio.floor.services import down_now
        s["down"] = len(down_now(conn)[0])      # same set as the floor TV / overview / my-work
        s["down_old"] = len(down_now(conn, old=True)[0])   # stop tickets left open > stale_down_days
    except Exception:
        conn.rollback()
    return s


def _quality_today(conn, wd):
    """DHU / RFT for the production day: the shared day rule (core.quality_by_day: piece
    tally, else today's /quality lots) = leadership. {} if nothing checked."""
    from app.gio import core
    from app.quality.services import metrics
    u, bad, n = core.quality_by_day(conn, wd, wd).get(str(wd)[:10], (0, 0, 0))
    if not u:
        return {}
    m = metrics(u, bad, n or 0)
    return {"dhu": m["dhu"], "rft": m["rft"]}


def _alerts(user):
    try:
        from app.routes.main import _unread_notifications
        notifs, _ = _unread_notifications(user)
        keep = ("gio", "mes", "quality", "maintenance", "planning", "people", "shipping", "cutroom")
        return [n for n in notifs if n["module"] in keep and not n["is_read"]][:8]
    except Exception:
        return []


@bp.route("/")
@login_required
@permission_required("gio_view")
def index():
    user = current_user()
    sweep_throttled()
    conn = get_db()
    try:
        s = _summary(conn)
        groups = {}
        for t in core.tiles(user):
            groups.setdefault(t.get("group") or "floor", []).append(t)
        mine = core.user_lines(conn, user.get("username"))
        ready = None
        if user_has_permission(user, "gio_manage"):
            ready = core.readiness(conn)
            if all(r["done"] for r in ready):
                ready = None
    finally:
        conn.close()
    groups = [(g, groups[g]) for g in GROUP_ORDER if g in groups] + \
             [(g, v) for g, v in groups.items() if g not in GROUP_ORDER]
    return render_template("gio/home.html", active="gio", s=s, groups=groups,
                           alerts=_alerts(user), mine=mine, ready=ready)


@bp.route("/api/summary.json")
@login_required
@permission_required("gio_view")
def api_summary():
    conn = get_db()
    try:
        return jsonify(_summary(conn))
    finally:
        conn.close()


# --------------------------------------------------------------------- setup
@bp.route("/setup", methods=["GET", "POST"])
@login_required
@permission_required("gio_manage")
def setup():
    user = current_user()
    conn = get_db()
    try:
        if request.method == "POST":
            kind = request.form.get("kind")
            if kind == "line":
                res = core.save_line_meta(conn, request.form.get("line_id"), request.form, user["username"])
                if res[0]:
                    conn.commit()
                flash_res(res)
            elif kind == "thresholds":
                bad = False
                for k, dflt in DEFAULTS.items():
                    if k not in request.form:
                        if k == "tv_public":
                            core.set_setting(conn, k, 0, user["username"])
                        continue
                    raw = request.form.get(k)
                    if k == "tv_public":
                        core.set_setting(conn, k, 1 if raw in ("1", "on", "true") else 0, user["username"])
                        continue
                    v = core.as_float(raw, 0, 1e6)
                    if v is None:
                        bad = True
                        continue
                    core.set_setting(conn, k, int(v) if isinstance(dflt, int) else v, user["username"])
                conn.commit()
                flash("gio.err.bad_value" if bad else "gio.msg.saved", "error" if bad else "success")
            elif kind == "link_lines":
                f = request.form
                added, linked = core.link_lines(conn, f.getlist("add"),
                                                list(zip(f.getlist("code"), f.getlist("link_to"))), user["username"])
                conn.commit()
                if added or linked:
                    log_audit(user["username"], "gio_link_lines", "added %d, linked %d" % (added, linked),
                              request.remote_addr or "")
                    flash(_say("gio.setup.msg.linked", user, added=added, linked=linked), "success")
                else:
                    flash("gio.setup.msg.nothing", "error")
                return redirect(url_for("gio.setup") + "#link-lines")
            return redirect(url_for("gio.setup"))
        ls = core.lines(conn, active_only=False)
        settings = {k: core.setting(conn, k) for k in DEFAULTS}
        unlinked = core.unlinked_lines(conn)
    finally:
        conn.close()
    return render_template("gio/setup.html", active="gio", lines=ls, settings=settings,
                           garment_types=GARMENT_TYPES, capture_modes=CAPTURE_MODES, unlinked=unlinked)


def _say(key, user, **kw):
    """A flash with numbers in it: app.js only translates whole keys, so fill it here.
    shortcut: uses the saved language preference (English when unset)."""
    from app.gio.i18n_keys import I18N
    langs = ("en", "ar", "tr")
    lang = user.get("lang_pref") if user.get("lang_pref") in langs else "en"
    return I18N[key][langs.index(lang)].format(**kw)


@bp.route("/guide")
@login_required
@permission_required("gio_view")
def guide():
    return render_template("gio/guide.html", active="gio")


# per-line pages whose closest row a name match would get wrong
_NAV_NEAR = {"gio.balance_line": "gio_balance_yamazumi", "gio.balance_allocate": "gio_balance_allocate",
             "gio.capture_line": "gio_capture_my_line"}


@bp.app_template_global()
def gio_nav_key(endpoint, active=None):
    """Sidebar key for a /gio page: its own entry when it has one, else the hub."""
    if not (endpoint or "").startswith("gio."):
        return active
    from app.navigation import GIO_NAV_KEYS
    if endpoint in GIO_NAV_KEYS:
        return GIO_NAV_KEYS[endpoint]
    if endpoint in _NAV_NEAR:
        return _NAV_NEAR[endpoint]
    # a detail page (an order, a line) lights its own lane's closest row: gio.pack_order -> pack_orders
    lane = endpoint.split(".", 1)[1].split("_", 1)[0] + "_"
    best, key = 0, "gio"
    for ep, k in GIO_NAV_KEYS.items():
        if ep.startswith("gio." + lane):
            n = len(os.path.commonprefix([ep, endpoint]))
            if n > best:
                best, key = n, k
    return key


# Lane routes register on this blueprint (import AFTER bp exists).
for _lane in LANES:
    try:
        importlib.import_module(f"app.gio.{_lane}.views")
    except ModuleNotFoundError as _e:
        if _e.name not in (f"app.gio.{_lane}", f"app.gio.{_lane}.views"):
            raise
