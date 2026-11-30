"""HR lane I pages — reports, workforce analytics, executive summary:
  /hr/reports                 catalogue of the standard HR reports this user may run
  /hr/reports/<key>           one report: filters (from, to, department), KPIs, chart, table
  /hr/reports/<key>.xlsx      the same rows as Excel — hrm_data_export only, audited
  /hr/analytics               workforce trends (Chart.js) + distributions, small groups hidden
  /hr/exec                    read-only KPI summary for the CEO / factory manager
The numbers all come from app.hrm.analytics.services (one set of report functions).
"""
import io

from flask import Blueprint, abort, render_template, request, send_file

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm.analytics import services as A
from app.hrm.core import services as S
from app.security import user_has_permission

bp = Blueprint("hrm_an", __name__, url_prefix="/hr")


def _T(user):
    lang = user.get("lang_pref") or "en"
    return lambda k: A.tr(lang, k)      # chart labels live inside <canvas>, data-i18n cannot reach them


def _f():
    return {k: (request.args.get(k) or "").strip()[:10] for k in ("from", "to", "dept", "months")}


@bp.route("/reports")
@login_required
@permission_required(A.VIEW)
def reports():
    user = current_user()
    return render_template("hrm/analytics/reports.html", items=A.catalog(user), active="hrm_an_reports")


@bp.route("/reports/<key>")
@login_required
@permission_required(A.VIEW)
def report(key):
    user = current_user()
    r = A.run(user, key, _f())
    if r is None:
        abort(404)
    return render_template("hrm/analytics/report.html", r=r, depts=A.departments(user),
                           can_export=user_has_permission(user, "hrm_data_export"), T=_T(user),
                           active="hrm_an_reports")


@bp.route("/reports/<key>.xlsx")
@login_required
@permission_required("hrm_data_export")
def report_xlsx(key):
    from app.services.reports import export
    user = current_user()
    r = A.run(user, key, _f())
    if r is None:
        abort(404)
    lang = user.get("lang_pref") or "en"
    code_kinds = {"movement": "hrm.an.mv.", "exit_kind": "hrm.exit.k.", "stage": "hrm.an.stage."}

    def cell(v, kind):
        if v is None:
            return A.tr(lang, "hrm.an.hidden") if kind == "int" else ""
        if kind in code_kinds and v:
            return A.tr(lang, code_kinds[kind] + str(v))
        return v
    rows = [{c[0]: cell(row.get(c[0]), c[3]) for c in r["columns"]} for row in r["rows"]]
    title = A.tr(lang, f"hrm.an.r.{key}")
    payload, mime, ext = export({"label": title, "columns": [(c[0], A.tr(lang, c[1])) for c in r["columns"]]}, rows, "xlsx")
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_an_export", f"{key}.xlsx {r['f_from']}..{r['f_to']} dept={r['dept'] or '*'} "
                                             f"rows={len(rows)}")
        conn.commit()
    finally:
        conn.close()
    return send_file(io.BytesIO(payload), mimetype=mime, as_attachment=True,
                     download_name=f"hr_{key}_{r['f_from']}_{r['f_to']}.{ext}")


@bp.route("/analytics")
@login_required
@permission_required(A.VIEW)
def analytics():
    user = current_user()
    return render_template("hrm/analytics/analytics.html", a=A.analytics(user, _f()), depts=A.departments(user),
                           T=_T(user), active="hrm_an_analytics")


@bp.route("/exec")
@login_required
@permission_required("hrm_exec_view")
def executive():
    user = current_user()
    return render_template("hrm/analytics/exec.html", x=A.executive(user), T=_T(user), active="hrm_an_exec")
