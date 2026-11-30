"""HR lane I pages — business travel:
  /hr/travel                     my trips, my team's, and (travel HR) every trip in scope + passports expiring
  /hr/travel/new                 file a trip (an employee for themselves; travel HR for anyone)
  /hr/travel/<id>                trip: details, itinerary, workflow (manager -> HR -> booking), advance, expense link
  POST /hr/travel/<id>/legs      add an itinerary leg;  POST /hr/travel/<id>/legs/<leg>/delete
  POST /hr/travel/<id>/advance   ask for the trip's advance as a payroll advance
  POST /hr/travel/<id>/expense   link the expense claim (reference only)
  POST /hr/travel/<id>/cancel    withdraw (requester, in approval) / cancel a booking (travel HR)
  /hr/travel/profile             my traveller profile;  /hr/travel/profiles/<emp_id> (travel HR)
Workflow steps are acted on with lane A's POST /hr/act/<task_id> (next = this page).
"""
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.hrm.constants import HUB_PERMS
from app.hrm.core import services as S
from app.hrm.travel import services as T
from app.routes.hrm_core import lang, wf_panel
from app.security import user_has_permission

bp = Blueprint("hrm_trv", __name__, url_prefix="/hr")


def _done(err, ok="hrm.msg.saved"):
    flash(err or ok, "error" if err else "success")


def _expense_url(ref):
    """The expenses module's page, when one is installed (soft link: no import of its code)."""
    for rule in current_app.url_map.iter_rules():
        if rule.rule in ("/hr/expenses", "/hr/me/expenses") and "GET" in rule.methods:
            return rule.rule + (f"?q={ref}" if ref else "")
    return None


@bp.route("/travel")
@login_required
@permission_required(*HUB_PERMS)
def travel():
    user = current_user()
    f = {k: request.args.get(k, "") for k in ("status", "q")}
    return render_template("hrm/travel/list.html", rows=T.listing(user, f, lang(user)), f=f, statuses=T.STATUSES,
                           expiring=T.expiring(user), warn_days=T.warn_days(),
                           can_manage=user_has_permission(user, T.MANAGE), linked=bool(S.my_employee_id(user)),
                           active="hrm_trv")


@bp.route("/travel/new", methods=["GET", "POST"])
@login_required
@permission_required(*HUB_PERMS)
def travel_new():
    user = current_user()
    manage = user_has_permission(user, T.MANAGE)
    if not S.my_employee_id(user) and not manage:
        return render_template("hrm/core/not_linked.html", active="hrm_trv")
    if request.method == "POST":
        rid, err = T.create(user, request.form)
        if not err:
            flash("hrm.trv.msg.created", "success")
            return redirect(url_for("hrm_trv.travel_detail", rid=rid))
        flash(err, "error")
    choices = T.employee_choices(user, lang(user))
    return render_template("hrm/travel/new.html", form=request.form, choices=choices, trip_types=T.TRIP_TYPES,
                           transport=T.TRANSPORT, today=S.today().isoformat(), active="hrm_trv")


@bp.route("/travel/<int:rid>")
@login_required
@permission_required(*HUB_PERMS)
def travel_detail(rid):
    user = current_user()
    t = T.get(user, rid, lang(user))
    if not t:
        abort(404)
    panel = wf_panel(user, t["wf_instance_id"])
    # the booking task's reject closes the trip (not a 'send back'): it gets its own clearly labelled form
    unbookable = [x for x in (panel or {}).get("mine", ()) if x["step_key"] == "booking"]
    for x in unbookable:
        x["can_reject"] = False
    return render_template("hrm/travel/detail.html", t=t, panel=panel, unbookable=unbookable,
                           leg_kinds=T.LEG_KINDS, no_claim=T.NO_CLAIM,
                           expense_url=_expense_url(t["expense_ref"]) if t["expense_ref"] != T.NO_CLAIM else None,
                           can_manage=user_has_permission(user, T.MANAGE), active="hrm_trv")


@bp.route("/travel/<int:rid>/legs", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def leg_add(rid):
    _done(T.add_leg(current_user(), rid, request.form), "hrm.trv.msg.leg_added")
    return redirect(url_for("hrm_trv.travel_detail", rid=rid))


@bp.route("/travel/<int:rid>/legs/<int:leg_id>/delete", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def leg_delete(rid, leg_id):
    _done(T.delete_leg(current_user(), rid, leg_id), "hrm.trv.msg.leg_deleted")
    return redirect(url_for("hrm_trv.travel_detail", rid=rid))


@bp.route("/travel/<int:rid>/advance", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def advance(rid):
    _done(T.request_advance(current_user(), rid, S.to_int(request.form.get("installments")) or 1),
          "hrm.trv.msg.advance")
    return redirect(url_for("hrm_trv.travel_detail", rid=rid))


@bp.route("/travel/<int:rid>/expense", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def expense(rid):
    _done(T.set_expense_ref(current_user(), rid, request.form.get("expense_ref"), request.form.get("no_claim") == "1"))
    return redirect(url_for("hrm_trv.travel_detail", rid=rid))


@bp.route("/travel/<int:rid>/cancel", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def cancel(rid):
    _done(T.cancel(current_user(), rid, request.form.get("reason")), "hrm.trv.msg.cancelled")
    return redirect(url_for("hrm_trv.travel_detail", rid=rid))


def _profile_page(emp_id, back):
    user = current_user()
    p = T.profile(user, emp_id)
    if not p:
        abort(404)
    if request.method == "POST":
        err = T.save_profile(user, emp_id, request.form)
        _done(err)
        return redirect(back)
    if p["show_sensitive"] and not p["is_self"] and p["row"].get("passport_enc"):
        T.audit_reveal(user, emp_id)
    from app.db import get_db
    conn = get_db()
    try:
        emp = S.get_employee(conn, emp_id, lang(user))
    finally:
        conn.close()
    return render_template("hrm/travel/profile.html", p=p, emp=emp, seats=T.SEATS, meals=T.MEALS, action=back,
                           active="hrm_trv")


@bp.route("/travel/profile", methods=["GET", "POST"])
@login_required
@permission_required(*HUB_PERMS)
def my_profile():
    me = S.my_employee_id(current_user())
    if not me:
        return render_template("hrm/core/not_linked.html", active="hrm_trv")
    return _profile_page(me, url_for("hrm_trv.my_profile"))


@bp.route("/travel/profiles/<int:emp_id>", methods=["GET", "POST"])
@login_required
@permission_required(T.VIEW, T.MANAGE)
def profile(emp_id):
    return _profile_page(emp_id, url_for("hrm_trv.profile", emp_id=emp_id))
