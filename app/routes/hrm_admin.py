"""HR lane I pages — HR administration:
  /hr/admin/approval-matrix          every HR process as generated from processes.py + its routing
                                     thresholds, editable with an effective date (hrm_admin_manage)
  /hr/admin/config                   every hrm_settings value, BLOCKED flags, dated edits, change log
  POST /hr/admin/settings            propose one setting change (both pages post here)
  POST /hr/admin/changes/<id>/cancel cancel a change that has not taken effect yet
  /hr/admin/users-roles              HR roles at a glance -> the platform roles page (no duplicate editor)
  /hr/tasks                          my HR workflow tasks across every process + delegations
  POST /hr/tasks/delegations         delegate my HR approvals for a date range (admins: anyone's)
  POST /hr/tasks/delegations/<id>/end
  POST /hr/tasks/<id>/move           HR admin hands an open step to somebody else
  POST /hr/tasks/<id>/ask-link       IT names the new employee's account; HR confirms the link
  POST /hr/admin/role-map            super admin: which existing roles stand for an HR role
  POST /hr/admin/role-request        HR asks IT for an HR role
Calendars and public holidays live on lane B's /hr/time/leave-admin (linked from the config page).
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm import constants as HC
from app.hrm.admin import services as AD
from app.hrm.constants import HUB_PERMS
from app.security import user_has_permission

bp = Blueprint("hrm_adm", __name__, url_prefix="/hr")


def _done(err, ok="hrm.msg.saved"):
    flash(err or ok, "error" if err else "success")


def _back(fallback):
    nxt = request.form.get("next") or ""
    return nxt if nxt in ("/hr/admin/approval-matrix", "/hr/admin/config", "/hr/tasks") else fallback


@bp.route("/admin/approval-matrix")
@login_required
@permission_required(AD.MANAGE, "hrm_core_manage")
def matrix():
    AD.apply_due()
    user = current_user()
    from app.hrm.analytics.services import _i18n
    en = _i18n("en")
    rows = {r["key"]: r for _, grp in AD.config_rows(user) for r in grp}
    procs = AD.mark_empty(AD.annotate(AD.matrix(), en))
    return render_template("hrm/admin/matrix.html", procs=procs, knobs={k: rows.get(k) for k in AD.ROUTING},
                           meta=AD.META, labels=AD.LABELS, today_iso=AD.today().isoformat(), history=[c for c in AD.changes(limit=200) if c["key"] in AD.ROUTING][:30],
                           can_manage=user_has_permission(user, AD.MANAGE), active="hrm_adm_matrix")


@bp.route("/admin/config")
@login_required
@permission_required(AD.MANAGE)
def config():
    AD.apply_due()
    user = current_user()
    return render_template("hrm/admin/config.html", groups=AD.config_rows(user), history=AD.changes(limit=100),
                           labels=AD.LABELS, status_pages=AD.STATUS_PAGES, can_manage=True,
                           today=AD.today().isoformat(), active="hrm_adm_config")


@bp.route("/admin/settings", methods=["POST"])
@login_required
@permission_required(AD.MANAGE)
def setting_save():
    key = request.form.get("key") or ""
    if key not in AD.META:
        abort(404)
    _, err = AD.propose(current_user(), key, request.form.get("value"), request.form.get("effective_from"),
                        request.form.get("reason"))
    _done(err, "hrm.adm.msg.change_saved")
    return redirect(_back(url_for("hrm_adm.config")))


@bp.route("/admin/changes/<int:cid>/cancel", methods=["POST"])
@login_required
@permission_required(AD.MANAGE)
def change_cancel(cid):
    _done(AD.cancel(current_user(), cid), "hrm.adm.msg.change_cancelled")
    return redirect(_back(url_for("hrm_adm.config")))


@bp.route("/admin/users-roles")
@login_required
@permission_required(AD.MANAGE)
def users_roles():
    conn = get_db()
    try:
        counts = {r["role"]: r["n"] for r in conn.execute(
            "SELECT role, COUNT(*) AS n FROM users WHERE is_active=1 GROUP BY role").fetchall()}
        rmap = AD.wf.role_map(conn)
    finally:
        conn.close()
    from app.approvals.i18n_text import ROLE_LABEL
    roles = [{"key": k, "label": HC.HRM_ROLE_LABELS.get(k, k.replace("_", " ").title()), "users": counts.get(k, 0),
              "ar": ROLE_LABEL["ar"].get(k), "tr": ROLE_LABEL["tr"].get(k),
              "perms": [(p, HC.HRM_PERMISSION_LABELS.get(p, p)) for p in v]} for k, v in HC.HRM_ROLE_PERMS.items()]
    is_super = current_user().get("role") == "super_admin"
    return render_template("hrm/admin/users_roles.html", roles=roles, is_super=is_super,
                           mapped=[(AD.role_name(r), [AD.role_name(x) for x in v]) for r, v in sorted(rmap.items())],
                           step_roles=[(r, AD.role_name(r)) for r in AD.step_roles()] if is_super else [],
                           stand_ins=[(r, AD.role_name(r)) for r in AD.stand_in_roles()] if is_super else [],
                           can_admin=user_has_permission(current_user(), "access_admin"), active="hrm_adm_roles")


@bp.route("/admin/role-map", methods=["POST"])
@login_required
@permission_required(AD.MANAGE)
def role_map_save():
    _done(AD.set_role_map(current_user(), request.form.get("hr_role") or "", request.form.getlist("roles")))
    return redirect(url_for("hrm_adm.users_roles"))


@bp.route("/admin/role-request", methods=["POST"])
@login_required
@permission_required(AD.MANAGE)
def role_request():
    _done(AD.request_role(current_user(), request.form), "hrm.adm.msg.role_requested")
    return redirect(url_for("hrm_adm.users_roles"))


@bp.route("/tasks")
@login_required
@permission_required(*HUB_PERMS)
def tasks():
    user = current_user()
    mine, done = AD.my_tasks(user)
    given, received, every = AD.delegations(user)
    can_manage = user_has_permission(user, (AD.MANAGE, AD.MOVE))
    users = []
    if can_manage or mine:     # a pick list only for people with approvals to hand over, and only HR users in it
        from app.hrm.payroll.bell import holders
        conn = get_db()
        try:
            users = sorted(u for u in holders(conn, HUB_PERMS) if u != user["username"])[:2000]
        finally:
            conn.close()
    return render_template("hrm/admin/tasks.html", steps=AD.open_steps(user), tasks=mine, done=done, given=given, received=received,
                           every=every, users=users, today=AD.today().isoformat(), max_days=AD.DELEGATION_MAX_DAYS,
                           can_manage=user_has_permission(user, AD.MANAGE), active="hrm_adm_tasks")


@bp.route("/tasks/<int:tid>/move", methods=["POST"])
@login_required
@permission_required(AD.MOVE)
def task_move(tid):
    _done(AD.move_task(current_user(), tid, request.form.get("to_user"), request.form.get("reason")),
          "hrm.adm.msg.moved")
    return redirect(url_for("hrm_adm.tasks") + "#open")


@bp.route("/tasks/<int:tid>/ask-link", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def task_ask_link(tid):
    _done(AD.ask_link(current_user(), tid, request.form.get("username")), "hrm.adm.msg.link_asked")
    return redirect(url_for("hrm_adm.tasks"))


@bp.route("/tasks/delegations", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def delegation_add():
    did, err = AD.add_delegation(current_user(), request.form)
    part = did and any(d["id"] == did and d.get("left") for rows in AD.delegations(current_user()) for d in rows)
    _done(err, "hrm.adm.msg.delegated_part" if part else "hrm.adm.msg.delegated")
    return redirect(url_for("hrm_adm.tasks"))


@bp.route("/tasks/delegations/<int:did>/end", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def delegation_end(did):
    _done(AD.end_delegation(current_user(), did), "hrm.adm.msg.delegation_ended")
    return redirect(url_for("hrm_adm.tasks"))
