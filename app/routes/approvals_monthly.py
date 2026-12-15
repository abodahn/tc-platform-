"""
TC Platform — monthly procurement report on the procurement blueprint (imported at
the end of app/routes/approvals.py): the page, its Excel, the department-manager
mapping (proc_admin) and the admin's "send me this report now". Logic and the
money gate live in app/approvals/monthly_report.py.
"""
import io

from flask import abort, jsonify, redirect, render_template, request, send_file, url_for

from app.auth import login_required, permission_required, user_can
from app.db import get_db
from app.approvals import monthly_report as MR
from app.approvals import services as svc
from app.approvals import xlsx as xlsxgen
from app.approvals.messages import MESSAGES
from app.routes.approvals import bp, _u, _ip, flash

MESSAGES.update(MR.MESSAGES)        # flash() translates these like every other procurement message


def _prime_titles(conn, user, rows):
    """One cache lookup for every request title the page shows through |ut, which
    otherwise does one query per title (200 round trips on PostgreSQL)."""
    from flask import g
    from app.ut import core as UT
    lang = (user or {}).get("lang_pref")
    titles = {r["title"] for r in rows if r["title"] and UT.needs(r["title"], lang)}
    if titles:
        got = UT.cached(conn, titles, lang)
        memo = g.setdefault("_ut_memo", {})
        for t in titles:
            memo[(lang, t)] = got.get(t)


@bp.route("/monthly-report")
@bp.route("/monthly-report.xlsx", endpoint="monthly_report_xlsx")
@login_required
@permission_required("proc_view")
def monthly_report():
    user = _u()
    month = MR.month_arg(request.args.get("month"))
    conn = get_db()
    try:
        v = MR.for_user(conn, user, month)      # computed on every request: new orders show at once
        if v is None:
            abort(403)
        if request.endpoint == "approvals.monthly_report_xlsx":
            return send_file(io.BytesIO(MR.xlsx(v)), mimetype=xlsxgen.MIME, as_attachment=True,
                             download_name=MR.filename(month))
        stamp = MR.stamp_for_user(conn, user, month)
        years = MR.years(conn)
        show_all = request.args.get("all") == "1"
        _prime_titles(conn, user, v["requests"] if show_all else v["requests"][:MR.REQ_CAP])
        admin = user_can("proc_admin")
        mgrs = MR.managers(conn) if admin else []
        email_on = MR.email_on(conn)
    finally:
        conn.close()
    lang = (user or {}).get("lang_pref") or "en"
    cur = MR.current()
    if v["kind"] == "month":                    # the arrows step a month, a year, or nothing for 'all'
        prev, nxt = MR.shift(month, -1), (MR.shift(month, 1) if month < cur else None)
    elif v["kind"] == "year":
        prev = str(int(month) - 1) if month > "2000" else None
        nxt = str(int(month) + 1) if month < cur[:4] else None
    else:
        prev = nxt = None
    from app.approvals.item_control import picker_users
    from app.approvals.guide import t
    from app.timefmt import now_local
    return render_template(
        "approvals/monthly_report.html", active="proc_monthly", v=v, page_title=t(lang, "mrep.title"),
        label=MR.label(month, lang), mlabel=lambda m: MR.label(m, lang),
        mlabels=[MR.label(m, lang) for m in v["trend"].get("months", ())], prev=prev, next=nxt, cur=cur,
        years=years, stamp=stamp, plabel=MR.pipe_label, updated=now_local().strftime("%H:%M") + " CLT",
        show_all=show_all, req_cap=MR.REQ_CAP, req_visible=MR.REQ_VISIBLE,
        admin=admin, managers=mgrs,
        departments=svc.list_departments() if admin else [],
        users=picker_users() if admin else [],
        email_on=email_on)


@bp.route("/monthly-report/stamp")
@login_required
@permission_required("proc_view")
def monthly_report_stamp():
    """{"stamp": "..."}: a keyed fingerprint of the period (month, year or all) in the reader's scope — the
    page polls it and offers a refresh when it changes. Never an amount."""
    month = MR.month_arg(request.args.get("month"))
    conn = get_db()
    try:
        s = MR.stamp_for_user(conn, _u(), month)
    finally:
        conn.close()
    if s is None:
        abort(403)
    resp = jsonify({"month": month, "stamp": s})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/monthly-report/managers", methods=["POST"])
@login_required
@permission_required("proc_admin")
def monthly_report_manager_add():
    ok, code = MR.add_manager(request.form.get("department"), request.form.get("username"), _u(), ip=_ip())
    if ok:
        flash("Department manager added.", "success")
    elif code == "duplicate":
        flash("That person is already listed for this department.", "warning")
    else:
        flash("Choose a department from the list and an active user.", "error")
    return redirect(url_for("approvals.monthly_report", month=request.form.get("month") or None) + "#managers")


@bp.route("/monthly-report/managers/<int:row_id>/delete", methods=["POST"])
@login_required
@permission_required("proc_admin")
def monthly_report_manager_remove(row_id):
    if MR.remove_manager(row_id, _u(), ip=_ip()):
        flash("Department manager removed.", "success")
    return redirect(url_for("approvals.monthly_report", month=request.form.get("month") or None) + "#managers")


@bp.route("/monthly-report/send-me", methods=["POST"])
@login_required
@permission_required("proc_admin")
def monthly_report_send_me():
    """Emails only the clicking admin, in his scope; no claim, no bell."""
    month = MR.month_arg(request.form.get("month"))
    if MR.is_range(month):                       # the email is one month's report
        month = MR.current()
    if MR.send_to_user(_u(), month):
        flash("The monthly report was sent to your email.", "success")
    else:
        flash("The report could not be emailed. Check that your account has an email address "
              "and that email is set up.", "error")
    return redirect(url_for("approvals.monthly_report", month=month))
