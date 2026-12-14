"""
The machine heat map (/maintenance/heatmap) on the maintenance blueprint (imported once at
the end of app/routes/maintenance.py). The rules live in app/maintenance/heatmap.py; this
file checks maint_view and answers the page, the fleet JSON and one machine's drill-down.
"""
import gzip

from flask import abort, jsonify, render_template, request

from app.auth import login_required
from app.db import get_db
from app.maintenance import heatmap as hm
from app.maintenance import machine_screen as ms
from app.routes.maintenance import bp, _can, _lang, _require, _u


@bp.route("/heatmap")
@login_required
def heatmap():
    _require("maint_view")
    return render_template("maintenance/heatmap.html", states=hm.STATES, risk_at=hm.RISK_AT,
                           pm_soon_days=hm.PM_SOON_DAYS, can_report=_can("maint_ticket_create"),
                           active="maint_heatmap")


@bp.route("/heatmap.json")
@login_required
def heatmap_json():
    _require("maint_view")
    conn = get_db()
    try:
        data = hm.fleet(conn, lang=_lang())
    finally:
        conn.close()
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store"
    # the whole fleet is ~0.5 MB of JSON and compresses ~10x; the app has no gzip middleware
    if "gzip" in (request.headers.get("Accept-Encoding") or "").lower():
        resp.set_data(gzip.compress(resp.get_data(), 5))
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    return resp


@bp.route("/heatmap/m/<int:mid>.json")
@login_required
def heatmap_machine(mid):
    _require("maint_view")
    conn = get_db()
    try:
        data = hm.detail(conn, mid, lang=_lang(), money=ms.can_see_cost(_u()))
    finally:
        conn.close()
    if not data:
        abort(404)
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store"
    return resp
