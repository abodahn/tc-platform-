"""
HR module (hrm) — phase 0 pages under /hr:
  GET  /hr/                     hub: every HR area, live ones linked, the rest 'coming in phase N'
  GET  /hr/approvals            unified HR approvals inbox (workflow.pending_for)
  POST /hr/approvals/<task_id>  approve / reject one task
  GET  /hr/settings/org         org structure lists + add / edit (hrm_core_manage)
  POST /hr/settings/org
/hr/probation keeps its own blueprint; /people is untouched.
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort

from app.auth import login_required, permission_required, current_user
from app.hrm import services as svc, workflow as wf
from app.hrm.constants import HUB_PERMS, ORG_KINDS
from app.security import user_has_permission

bp = Blueprint("hrm", __name__, url_prefix="/hr")

# (key, icon, phase it fully arrives in (0 = now), [(label i18n key, endpoint, perm)])
HUB_SECTIONS = [
    ("approvals", "check", 0, [("hrm.hub.open_inbox", "hrm.approvals", HUB_PERMS)]),
    ("self", "user", 1, []),
    ("team", "users", 1, []),
    ("people", "users", 1, [("nav.people", "people.index", "ppl_view")]),
    # lane B: time & leave
    ("time", "clock", 0, [("hrm.time.nav.my_attendance", "hrm_time.me_attendance", "hrm_self"),
                          ("hrm.time.nav.my_leave", "hrm_time.me_leave", "hrm_self"),
                          ("hrm.time.nav.catalogue", "hrm_time.catalogue", "hrm_self"),
                          ("hrm.time.nav.team", "hrm_time.team", "hrm_self"),
                          ("hrm.time.nav.console", "hrm_time.console", "hrm_time_view"),
                          ("hrm.time.nav.roster", "hrm_time.roster", "hrm_time_view"),
                          ("hrm.time.nav.overtime", "hrm_time.overtime", "hrm_time_view"),
                          ("hrm.time.nav.periods", "hrm_time.periods", "hrm_time_view"),
                          ("hrm.time.nav.devices", "hrm_time.devices", "hrm_time_view"),
                          ("hrm.time.nav.leave_admin", "hrm_time.leave_admin", "hrm_time_view"),
                          ("nav.ppl_attendance", "people.attendance", "ppl_view"),
                          ("nav.ppl_leave", "people.leave", "ppl_view")]),
    ("payroll", "wallet", 3, []),
    ("recruit", "target", 5, []),
    ("onboard", "rocket", 6, [("nav.prob_dashboard", "probation.dashboard", "prob_view")]),
    ("perf", "trend", 7, [("nav.ppl_skills", "people.skills", "ppl_view")]),
    ("relations", "shield", 8, []),
    ("engage", "bell", 9, []),
    ("settings", "settings", 0, [("hrm.hub.org", "hrm.settings_org", "hrm_core_manage")]),
    ("reports", "report", 10, []),
]

_ERR = {"not_found": "hrm.msg.not_found", "closed": "hrm.msg.closed",
        "not_assignee": "hrm.msg.not_assignee", "self_approval": "hrm.msg.self_approval",
        "reject_not_allowed": "hrm.msg.reject_not_allowed", "reason_required": "hrm.msg.reason_required",
        "bad_decision": "hrm.msg.bad_decision", "name_required": "hrm.msg.name_required",
        "duplicate": "hrm.msg.duplicate", "bad_kind": "hrm.msg.bad_kind",
        "save_failed": "hrm.msg.save_failed"}


@bp.route("/")
@login_required
@permission_required(*HUB_PERMS)
def hub():
    user = current_user()
    cards = []
    for key, icon, phase, links in HUB_SECTIONS:
        ok = [(lbl, url_for(ep)) for lbl, ep, perm in links if user_has_permission(user, perm)]
        if ok or phase:
            cards.append({"key": key, "icon": icon, "phase": phase, "links": ok})
    return render_template("hrm/hub.html", cards=cards, pending=len(wf.pending_for(user)),
                           active="hrm_hub")


@bp.route("/approvals")
@login_required
@permission_required(*HUB_PERMS)
def approvals():
    from app.db import utcnow
    return render_template("hrm/approvals.html", tasks=wf.pending_for(current_user()),
                           now=utcnow(), active="hrm_hub")


@bp.route("/approvals/<int:task_id>", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def approvals_act(task_id):
    # the step's own yes/no flags (an unticked box posts nothing = no); act() takes only the step's `sets`
    data = {k: k in request.form for k in request.form.getlist("sets")}
    res = wf.act(task_id, current_user(), request.form.get("decision"), request.form.get("reason"), data)
    if res["ok"]:
        flash("hrm.msg.approved" if request.form.get("decision") == "approve" else "hrm.msg.rejected",
              "success")
    else:
        flash(_ERR.get(res["error"], "hrm.msg.save_failed"), "error")
    return redirect(url_for("hrm.approvals"))


@bp.route("/settings/org", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def settings_org():
    kind = request.values.get("kind") or "departments"
    if kind not in ORG_KINDS:
        abort(404)
    if request.method == "POST":
        row_id = request.form.get("id", type=int)
        ok, err = svc.save_org(kind, request.form, current_user(), row_id)
        flash("hrm.msg.saved" if ok else _ERR.get(err, "hrm.msg.save_failed"), "success" if ok else "error")
        return redirect(url_for("hrm.settings_org", kind=kind))
    org = svc.all_org()
    edit_id = request.args.get("edit", type=int)
    edit = next((r for r in org[kind] if r["id"] == edit_id), None)
    return render_template("hrm/settings_org.html", kind=kind, kinds=ORG_KINDS, org=org,
                           rows=org[kind], edit=edit, active="hrm_hub")
