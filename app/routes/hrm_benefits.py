"""HR lane F — benefits pages.

  /hr/benefits-admin                    tabs: plans (catalogue + eligibility), enrolments, summary
  POST /hr/benefits-admin/plans[/<id>]  create / edit a plan
  POST /hr/benefits-admin/enrol         enrol an employee
  POST /hr/benefits-admin/enrol-many    enrol a department (or everybody); GET ?tab=enrolments&many=1 previews it
  /hr/benefits-admin/enrolments.csv     the filtered list for the insurer (hrm_data_export)
  /hr/benefits-admin/enrolments/<id>    one enrolment: confirm / waive / terminate, dependents
  /hr/me/benefits                       my enrolments + dependents, plans I may ask to join
"""
import csv
import io

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm.benefits import services as B
from app.hrm.comp.common import can, masker

bp = Blueprint("hrm_benefits", __name__, url_prefix="/hr")


LIST_MAX = 300


def _lang(user):
    return (user or {}).get("lang_pref") or "en"


def _done(err, ok="hrm.ben.msg.saved"):
    flash(err or ok, "error" if err else "success")


@bp.route("/benefits-admin")
@login_required
@permission_required(*B.VIEW)
def admin():
    user = current_user()
    tab = request.args.get("tab") if request.args.get("tab") in ("plans", "enrolments", "summary") else "plans"
    f = {k: request.args.get(k, "") for k in ("status", "plan_id", "q")}
    conn = get_db()
    try:
        plans = B.plans(conn)
        grades = [dict(r) for r in conn.execute("SELECT id, name_en, name_ar, name_tr FROM hrm_grades "
                                                "WHERE COALESCE(active,1)=1 ORDER BY COALESCE(level, -1), name_en").fetchall()]
        ctypes = [r["t"] for r in conn.execute(
            "SELECT DISTINCT LOWER(TRIM(COALESCE(contract_type, employment_type))) AS t FROM prob_employees "
            "WHERE COALESCE(contract_type, employment_type) IS NOT NULL ORDER BY 1").fetchall() if r["t"]]
    finally:
        conn.close()
    edit = next((p for p in plans if str(p["id"]) == request.args.get("edit")), None)
    manage = can(user, "hrm_ben_manage")
    many = err = None
    if tab == "enrolments" and manage and request.args.get("many"):
        many, err = B.enrol_many(user, request.args)
        if err:
            flash(err, "error")
    rows = B.enrolments(user, f, LIST_MAX + 1) if tab == "enrolments" else []
    return render_template(
        "hrm/benefits/admin.html", tab=tab, flt=f, plans=plans, edit=edit, grades=grades, ctypes=ctypes,
        rows=rows[:LIST_MAX], more=len(rows) > LIST_MAX, list_max=LIST_MAX, many=many, marg=request.args,
        depts=B.departments(user) if tab == "enrolments" and manage else [],
        can_export=can(user, "hrm_data_export"), summary=B.summary(user) if tab == "summary" else None,
        employees=B.employees_for_select(user) if tab == "enrolments" and manage else [],
        types=B.PLAN_TYPES, statuses=B.STATUSES, can_manage=manage, lang=_lang(user),
        money=masker(can(user, "hrm_pay_amounts_view")), show_amounts=can(user, "hrm_pay_amounts_view"),
        active="hrm_ben_admin")


@bp.route("/benefits-admin/plans", methods=["POST"])
@bp.route("/benefits-admin/plans/<int:plan_id>", methods=["POST"])
@login_required
@permission_required("hrm_ben_manage")
def plan_save(plan_id=None):
    pid, err = B.save_plan(current_user(), request.form, plan_id)
    _done(err)
    return redirect(url_for("hrm_benefits.admin", tab="plans", edit=plan_id) if err and plan_id
                    else url_for("hrm_benefits.admin", tab="plans"))


@bp.route("/benefits-admin/enrol", methods=["POST"])
@login_required
@permission_required("hrm_ben_manage")
def enrol():
    eid, err = B.enrol(current_user(), request.form)
    _done(err, "hrm.ben.msg.enrolled")
    return redirect(url_for("hrm_benefits.enrolment", eid=eid) if eid else url_for("hrm_benefits.admin", tab="enrolments"))


@bp.route("/benefits-admin/enrol-many", methods=["POST"])
@login_required
@permission_required("hrm_ben_manage")
def enrol_many():
    res, err = B.enrol_many(current_user(), request.form, apply=True)
    _done(err, "hrm.ben.msg.enrolled_many")
    return redirect(url_for("hrm_benefits.admin", tab="enrolments", plan_id=res["plan"]["id"] if res else None))


@bp.route("/benefits-admin/enrolments.csv")
@login_required
@permission_required("hrm_data_export")
def enrolments_csv():
    user = current_user()
    if not can(user, B.VIEW):
        abort(403)
    buf = io.StringIO()
    csv.writer(buf).writerows(B.export_rows(user, {k: request.args.get(k, "") for k in ("status", "plan_id", "q")}))
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=benefit_enrolments.csv",
                             "Cache-Control": "private, no-store"})


@bp.route("/benefits-admin/enrolments/<int:eid>")
@login_required
@permission_required(*B.VIEW)
def enrolment(eid):
    user = current_user()
    e = B.enrolment_detail(user, eid)
    if not e or e["level"] != "hr":
        abort(404)
    return render_template("hrm/benefits/enrolment.html", e=e, rels=B.RELATIONSHIPS, can_manage=can(user, "hrm_ben_manage"),
                           lang=_lang(user), money=masker(can(user, "hrm_pay_amounts_view")), active="hrm_ben_admin")


@bp.route("/benefits-admin/enrolments/<int:eid>/<any(confirm, waive, terminate):action>", methods=["POST"])
@login_required
@permission_required("hrm_ben_manage")
def enrolment_action(eid, action):
    _done(B.change_status(current_user(), eid, action, request.form)[1])
    return redirect(url_for("hrm_benefits.enrolment", eid=eid))


@bp.route("/benefits-admin/enrolments/<int:eid>/dependents", methods=["POST"])
@login_required
@permission_required("hrm_ben_manage")
def dependent_add(eid):
    _done(B.add_dependent(current_user(), eid, request.form)[1])
    return redirect(url_for("hrm_benefits.enrolment", eid=eid))


@bp.route("/benefits-admin/enrolments/<int:eid>/dependents/<int:dep_id>/remove", methods=["POST"])
@login_required
@permission_required("hrm_ben_manage")
def dependent_remove(eid, dep_id):
    _done(B.remove_dependent(current_user(), eid, dep_id)[1], "hrm.ben.msg.removed")
    return redirect(url_for("hrm_benefits.enrolment", eid=eid))


@bp.route("/me/benefits", methods=["GET", "POST"])
@login_required
@permission_required("hrm_self")
def me():
    user = current_user()
    if request.method == "POST":
        _done(B.request_enrolment(user, request.form.get("plan_id", type=int) or 0, request.form.get("note"))[1],
              "hrm.ben.msg.requested")
        return redirect(url_for("hrm_benefits.me"))
    linked, rows, offer = B.mine(user)
    if not linked:
        return render_template("hrm/core/not_linked.html", lang=_lang(user), active="hrm_me_benefits")
    return render_template("hrm/benefits/me.html", rows=rows, offer=offer, lang=_lang(user), money=masker(True),
                           active="hrm_me_benefits")
