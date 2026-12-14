"""
Garments IO hub (/gio). ONE sidebar entry; everything else is a big tile on this
page, contributed by the lanes (app/gio/<lane>/views.py registers its routes on
this same blueprint and lists its tiles in app/gio/<lane>/__init__.py TILES).
"""
import importlib
import time

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.gio import core
from app.gio.constants import CAPTURE_MODES, DEFAULTS, GARMENT_TYPES, LANES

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
    return ref if ref.startswith(request.host_url) else default


# ------------------------------------------------------------------- summary
def _summary(conn):
    """Live strip for the hub: output vs target, efficiency, OEE, DHU/RFT, machines
    down, WIP. Each block reads the owning module and drops out on failure."""
    s = {"work_date": core.work_date()}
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
    except Exception:
        conn.rollback()
    return s


def _quality_today(conn, wd):
    """DHU / RFT for the production day, like the quality and floor boards: the piece
    tally (gio_qc_pieces); no tally today -> today's /quality lots. {} if nothing checked."""
    from app.quality.services import metrics
    r = conn.execute("SELECT COUNT(*) AS u, COALESCE(SUM(CASE WHEN result<>'pass' THEN 1 ELSE 0 END),0) AS bad "
                     "FROM gio_qc_pieces WHERE work_date=? AND voided=0", (wd,)).fetchone()
    u, bad = int(r["u"] or 0), int(r["bad"] or 0)
    if u:
        n = conn.execute("SELECT COUNT(*) AS n FROM gio_qc_piece_defects d JOIN gio_qc_pieces p ON p.id=d.piece_id "
                         "WHERE p.work_date=? AND p.voided=0", (wd,)).fetchone()["n"]
    else:
        r = conn.execute("SELECT COALESCE(SUM(units_inspected),0) AS u, COALESCE(SUM(defective_units),0) AS bad "
                         "FROM qc_inspections WHERE inspection_date=?", (wd,)).fetchone()
        u, bad = float(r["u"] or 0), float(r["bad"] or 0)
        n = conn.execute("SELECT COALESCE(SUM(d.qty),0) AS n FROM qc_defects d JOIN qc_inspections i "
                         "ON i.id=d.inspection_id WHERE i.inspection_date=? AND i.units_inspected>0",
                         (wd,)).fetchone()["n"]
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
    finally:
        conn.close()
    order = ["floor", "quality", "engineering", "packing", "management", "machines", "setup"]
    groups = [(g, groups[g]) for g in order if g in groups] + \
             [(g, v) for g, v in groups.items() if g not in order]
    return render_template("gio/home.html", active="gio", s=s, groups=groups,
                           alerts=_alerts(user), mine=mine)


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
            return redirect(url_for("gio.setup"))
        ls = core.lines(conn, active_only=False)
        settings = {k: core.setting(conn, k) for k in DEFAULTS}
    finally:
        conn.close()
    return render_template("gio/setup.html", active="gio", lines=ls, settings=settings,
                           garment_types=GARMENT_TYPES, capture_modes=CAPTURE_MODES)


# Lane routes register on this blueprint (import AFTER bp exists).
for _lane in LANES:
    try:
        importlib.import_module(f"app.gio.{_lane}.views")
    except ModuleNotFoundError as _e:
        if _e.name not in (f"app.gio.{_lane}", f"app.gio.{_lane}.views"):
            raise
