"""
HR lane H — communication & engagement pages under /hr.

Employees (any signed-in account; content is filtered to the snapshots that include them):
  /hr/news, /hr/news/<id>             news & announcements feed, read receipt, event RSVP
  /hr/policies, /hr/policies/<vid>    policies for me, read + acknowledge (bound to the version)
  /hr/surveys, /hr/surveys/<id>       my open surveys, answer once
  /hr/emergency                       active alerts + 'I am safe' / 'I need help'
  /hr/notifications                   my HR notifications (the platform bell, HR rows only)
  /hr/easy                            Easy Mode (big tiles) = /hr/me?easy=1
HR (hrm_engage_*):
  /hr/campaigns[/new|/<id>|/<id>/edit]            draft -> approval (p9_campaign) -> scheduled / published
  /hr/policies-admin[/new|/<id>|/versions/<vid>]  create policies, version them, approval (p9_policy), retire
  /hr/surveys-admin[/new|/<id>|/<id>/results]     builder, launch / close, results (privacy floor)
  /hr/emergency-admin[/<id>]                      send, roll-call tracking, remind, close
"""
import csv
import io

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, send_file, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db
from app.hrm import workflow as wf
from app.hrm.core import services as core
from app.hrm.engage import services as E
from app.hrm.engage import surveys as SV
from app.security import user_has_permission

bp = Blueprint("hrm_engage", __name__, url_prefix="/hr")
EV, EM, EA, ER = E.EV, E.EM, E.EA, E.ER
_WF_ERR = {"not_found": "hrm.msg.not_found", "closed": "hrm.msg.closed", "not_assignee": "hrm.msg.not_assignee",
           "self_approval": "hrm.msg.self_approval", "reject_not_allowed": "hrm.msg.reject_not_allowed",
           "reason_required": "hrm.msg.reason_required", "bad_decision": "hrm.msg.bad_decision"}

# /hr/me tiles (lane A renders the ones whose path exists; checked at request time)
core.ME_TILES = core.ME_TILES + (("/hr/news", "hrm.eng.tile.t_news", "report"),
                                 ("/hr/policies", "hrm.eng.tile.t_policies", "book"),
                                 ("/hr/surveys", "hrm.eng.tile.t_surveys", "chart"),
                                 ("/hr/emergency", "hrm.eng.tile.t_emergency", "alert"),
                                 ("/hr/notifications", "hrm.eng.tile.t_notifications", "bell"))


def _u():
    return current_user()


def _lg():
    return E.lang_of(_u())


def _done(res, ok_msg="hrm.eng.msg.saved"):
    ok, val = res
    flash(ok_msg if ok else val, "success" if ok else "error")
    return ok, val


def _mine(inst_id):
    """Open workflow tasks of this instance the current user may act on now."""
    if not inst_id:
        return []
    return [t for t in wf.pending_for(_u()) if t["instance_id"] == inst_id]


def _decide(inst_id, back):
    tid = request.form.get("task_id", type=int)
    if not tid or tid not in {t["id"] for t in _mine(inst_id)}:
        flash("hrm.msg.not_assignee", "error")
        return redirect(back)
    res = wf.act(tid, _u(), request.form.get("decision"), request.form.get("reason"))
    if res["ok"]:
        flash("hrm.msg.approved" if request.form.get("decision") == "approve" else "hrm.msg.rejected", "success")
    else:
        flash(_WF_ERR.get(res["error"], "hrm.msg.save_failed"), "error")
    return redirect(back)


def _csv(name, header, rows, action, detail):
    """Audited CSV export (hrm_data_export)."""
    user = _u()
    if not user_has_permission(user, "hrm_data_export"):
        abort(403)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(["'" + c if isinstance(c, str) and c[:1] in "=+-@" else c for c in r])   # no formula injection
    conn = get_db()
    try:
        core.audit(conn, user, action, detail)
        conn.commit()
    finally:
        conn.close()
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@bp.app_context_processor
def _eng_ctx():
    def eng_widget():
        from flask import g
        if "eng_widget" not in g:          # one computation per request (/hr/me includes it twice)
            u = _u()
            g.eng_widget = E.me_widget(u) if u else {}
        return g.eng_widget
    return {"eng_widget": eng_widget}


# ================================================================ employees
@bp.route("/easy")
@login_required
def easy():
    return redirect(url_for("hrm_core.me", easy="1"))


@bp.route("/news")
@login_required
def news():
    return render_template("hrm/engage/news.html", rows=E.feed(_u(), _lg()), active="hrm_eng_news")


@bp.route("/news/<int:cid>")
@login_required
def news_item(cid):
    c = E.news_item(_u(), cid, _lg())
    if not c:
        abort(404)
    return render_template("hrm/engage/news_item.html", c=c, active="hrm_eng_news")


@bp.route("/news/<int:cid>/rsvp", methods=["POST"])
@login_required
def news_rsvp(cid):
    _done(E.rsvp(_u(), cid, request.form.get("rsvp")), "hrm.eng.msg.rsvp")
    return redirect(url_for("hrm_engage.news_item", cid=cid))


@bp.route("/news/<int:cid>/ack", methods=["POST"])
@login_required
def news_ack(cid):
    _done(E.campaign_ack(_u(), cid), "hrm.eng.msg.acked")
    return redirect(url_for("hrm_engage.news_item", cid=cid))


@bp.route("/recognition", methods=["GET", "POST"])
@login_required
def recognition():
    """Nominate a colleague (line managers for their team, HR anyone) + my nominations."""
    user = _u()
    opts = E.nomination_options(user, _lg()) if E.may_nominate(user) else []
    if request.method == "POST":
        if not opts:
            abort(403)
        ok, _ = _done(E.nominate(user, request.form), "hrm.eng.msg.nominated")
        if ok:
            return redirect(url_for("hrm_engage.recognition"))
    return render_template("hrm/engage/recognition.html", opts=opts, form=request.form,
                           mine=[n for n in E.list_nominations(user, None, _lg()) if n["nominated_by"] == user["id"]],
                           active="hrm_eng_recognition")


@bp.route("/recognition/<int:nid>/decline", methods=["POST"])
@login_required
@permission_required(EM)
def nomination_decline(nid):
    _done(E.nomination_decline(nid, request.form.get("reason"), _u()), "hrm.eng.msg.declined")
    return redirect(url_for("hrm_engage.campaigns") + "#nominations")


@bp.route("/policies")
@login_required
def policies():
    return render_template("hrm/engage/policies.html", p=E.my_policies(_u(), _lg()), active="hrm_eng_policies")


@bp.route("/policies/<int:vid>")
@login_required
def policy(vid):
    v = E.policy_for_employee(_u(), vid, _lg())
    if not v:
        abort(404)
    return render_template("hrm/engage/policy.html", v=v, active="hrm_eng_policies")


@bp.route("/policies/<int:vid>/ack", methods=["POST"])
@login_required
def policy_ack(vid):
    _done(E.acknowledge(_u(), vid, request.form.get("channel")), "hrm.eng.msg.acked")
    return redirect(url_for("hrm_engage.policy", vid=vid))


@bp.route("/policies/<int:vid>/file")
@login_required
def policy_file(vid):
    got = E.version_file(_u(), vid)
    if not got:
        abort(404)
    name, raw = got
    resp = send_file(io.BytesIO(raw), mimetype="application/pdf", as_attachment=False, download_name=name)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/surveys")
@login_required
def surveys():
    return render_template("hrm/engage/surveys.html", rows=SV.my_surveys(_u(), _lg()), active="hrm_eng_surveys")


@bp.route("/surveys/<int:sid>", methods=["GET", "POST"])
@login_required
def survey_take(sid):
    user = _u()
    if request.method == "POST":
        ok, _ = _done(SV.submit(user, sid, request.form), "hrm.eng.msg.answered")
        if ok:
            return redirect(url_for("hrm_engage.surveys"))
    s = SV.for_response(user, sid, _lg())
    if not s:
        abort(404)
    return render_template("hrm/engage/survey_take.html", s=s, form=request.form, active="hrm_eng_surveys")


@bp.route("/emergency")
@login_required
def emergency():
    return render_template("hrm/engage/emergency.html", rows=E.my_emergencies(_u()), active="hrm_eng_emergency")


@bp.route("/emergency/<int:eid>/respond", methods=["POST"])
@login_required
def emergency_respond(eid):
    st = request.form.get("status")
    _done(E.emergency_respond(_u(), eid, st, request.form.get("note")),
          "hrm.eng.msg.safe" if st == "safe" else "hrm.eng.msg.help_sent")
    return redirect(request.form.get("next") if request.form.get("next") in ("/hr/me", "/hr/") else
                    url_for("hrm_engage.emergency"))


@bp.route("/notifications")
@login_required
def notifications():
    unread = request.args.get("unread") == "1"
    return render_template("hrm/engage/notifications.html", rows=E.my_notifications(_u(), unread), unread=unread,
                           active="hrm_me")


@bp.route("/notifications/read", methods=["POST"])
@login_required
def notifications_read():
    E.mark_notifications(_u(), request.form.get("id", type=int))
    return redirect(url_for("hrm_engage.notifications"))


# ================================================================ campaigns (HR)
@bp.route("/campaigns")
@login_required
@permission_required(EV)
def campaigns():
    st = request.args.get("status") if request.args.get("status") in (
        "draft", "pending_approval", "scheduled", "published", "cancelled") else None
    ct = request.args.get("type") if request.args.get("type") in E.CAMPAIGN_TYPES else None
    return render_template("hrm/engage/campaigns.html", rows=E.list_campaigns(st, ct, _lg()), status=st, ctype=ct,
                           types=E.CAMPAIGN_TYPES, noms=E.list_nominations(_u(), "pending", _lg()),
                           active="hrm_eng_campaigns")


def _campaign_form(c=None):
    return render_template("hrm/engage/campaign_form.html", c=c or {}, form=request.form, types=E.CAMPAIGN_TYPES,
                           opts=E.org_options(_lg()), emps=_emp_options(), local=E.utc_to_local_input,
                           aud=E.parse_audience((c or {}).get("audience_json")), active="hrm_eng_campaigns")


def _emp_options():
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT e.id, e.employee_code, e.employee_name FROM prob_employees e WHERE " + E._ACTIVE +
            " ORDER BY e.employee_name LIMIT 20000").fetchall()]
    finally:
        conn.close()


@bp.route("/campaigns/new", methods=["GET", "POST"])
@login_required
@permission_required(EM)
def campaign_new():
    if request.method == "POST":
        ok, val = _done(E.campaign_save(request.form, _u()))
        if ok:
            return redirect(url_for("hrm_engage.campaign", cid=val))
    n = E.nomination(request.args.get("nomination", type=int) or request.form.get("nomination_id", type=int) or 0)
    if n and n["status"] == "pending":       # prefill a recognition from a manager's nomination
        return _campaign_form({"campaign_type": "recognition", "nominee_employee_id": n["nominee_employee_id"],
                               "nomination_id": n["id"], "nomination_reason": n["reason"]})
    return _campaign_form()


@bp.route("/campaigns/<int:cid>")
@login_required
@permission_required(EV)
def campaign(cid):
    c = E.campaign_detail(cid, _lg())
    if not c:
        abort(404)
    prev = E.audience_preview(c["audience_json"]) if c["status"] in ("draft", "pending_approval", "scheduled") else None
    hist = wf.history(c["wf_instance_id"]) if c["wf_instance_id"] else []
    return render_template("hrm/engage/campaign.html", c=c, prev=prev, mine=_mine(c["wf_instance_id"]), hist=hist,
                           is_author=c["created_by"] == _u()["id"], active="hrm_eng_campaigns")


@bp.route("/campaigns/<int:cid>/edit", methods=["GET", "POST"])
@login_required
@permission_required(EM)
def campaign_edit(cid):
    if request.method == "POST":
        ok, _ = _done(E.campaign_save(request.form, _u(), cid))
        if ok:
            return redirect(url_for("hrm_engage.campaign", cid=cid))
    conn = get_db()
    try:
        c = E._campaign(conn, cid)
    finally:
        conn.close()
    if not c:
        abort(404)
    if c["status"] != "draft":
        flash("hrm.eng.err.not_draft", "error")
        return redirect(url_for("hrm_engage.campaign", cid=cid))
    return _campaign_form(c)


@bp.route("/campaigns/<int:cid>/<action>", methods=["POST"])
@login_required
def campaign_action(cid, action):
    user = _u()
    back = url_for("hrm_engage.campaign", cid=cid)
    if action == "decide":
        conn = get_db()
        try:
            c = E._campaign(conn, cid)
        finally:
            conn.close()
        if not c:
            abort(404)
        return _decide(c["wf_instance_id"], back)
    fn = {"submit": (E.campaign_submit, "hrm.eng.msg.submitted"), "withdraw": (E.campaign_withdraw, "hrm.eng.msg.withdrawn"),
          "cancel": (E.campaign_cancel, "hrm.eng.msg.cancelled"),
          "publish": (E.campaign_publish_now, "hrm.eng.msg.published")}.get(action)
    if not fn:
        abort(404)
    if not user_has_permission(user, EM):
        abort(403)
    _done(fn[0](cid, user), fn[1])
    return redirect(back)


# ================================================================ policies (HR)
@bp.route("/policies-admin")
@login_required
@permission_required(EV)
def policies_admin():
    st = request.args.get("status") if request.args.get("status") in ("active", "retired") else None
    return render_template("hrm/engage/policies_admin.html", rows=E.list_policies(_lg(), st), status=st,
                           active="hrm_eng_policies_admin")


@bp.route("/policies-admin/new", methods=["GET", "POST"])
@login_required
@permission_required(EM)
def policy_new():
    if request.method == "POST":
        ok, val = _done(E.policy_save(request.form, _u()), "hrm.eng.msg.policy_created")
        if ok:
            conn = get_db()
            try:
                vid = conn.execute("SELECT id FROM hrm_policy_versions WHERE policy_id=? ORDER BY version DESC",
                                   (val,)).fetchone()["id"]
            finally:
                conn.close()
            return redirect(url_for("hrm_engage.version_admin", vid=vid))
    return render_template("hrm/engage/policy_form.html", p={}, form=request.form, active="hrm_eng_policies_admin")


@bp.route("/policies-admin/<int:pid>", methods=["GET", "POST"])
@login_required
@permission_required(EV)
def policy_admin(pid):
    if request.method == "POST":
        if not user_has_permission(_u(), EM):
            abort(403)
        _done(E.policy_save(request.form, _u(), pid))
        return redirect(url_for("hrm_engage.policy_admin", pid=pid))
    p = E.policy_detail(pid, _lg())
    if not p:
        abort(404)
    return render_template("hrm/engage/policy_admin.html", p=p, active="hrm_eng_policies_admin")


@bp.route("/policies-admin/<int:pid>/<action>", methods=["POST"])
@login_required
@permission_required(EM)
def policy_action(pid, action):
    if action == "retire":
        _done(E.policy_retire(pid, _u()), "hrm.eng.msg.retired")
    elif action == "new-version":
        ok, val = _done(E.version_new(pid, _u()), "hrm.eng.msg.version_created")
        if ok:
            return redirect(url_for("hrm_engage.version_admin", vid=val))
    else:
        abort(404)
    return redirect(url_for("hrm_engage.policy_admin", pid=pid))


@bp.route("/policies-admin/versions/<int:vid>", methods=["GET", "POST"])
@login_required
@permission_required(EV)
def version_admin(vid):
    if request.method == "POST":
        if not user_has_permission(_u(), EM):
            abort(403)
        _done(E.version_save(vid, request.form, request.files.get("file"), _u()))
        return redirect(url_for("hrm_engage.version_admin", vid=vid))
    v = E.version_detail(vid, _lg())
    if not v:
        abort(404)
    which = request.args.get("acks") if request.args.get("acks") in ("pending", "overdue", "done") else "all"
    acks = E.ack_rows(vid, _lg(), which) if v.get("compliance") else []
    hist = wf.history(v["wf_instance_id"]) if v["wf_instance_id"] else []
    prev = E.audience_preview(v["audience_json"]) if v["status"] in ("draft", "pending_approval") else None
    paper = bool(acks) and v["status"] == "published" and user_has_permission(_u(), EM)
    return render_template("hrm/engage/version_admin.html", v=v, acks=acks, which=which, hist=hist, prev=prev, paper=paper,
                           mine=_mine(v["wf_instance_id"]), opts=E.org_options(_lg()),
                           is_author=v["created_by"] == _u()["id"], active="hrm_eng_policies_admin")


@bp.route("/policies-admin/versions/<int:vid>/acks.csv")
@login_required
@permission_required(EV)
def version_acks_csv(vid):
    v = E.version_detail(vid, "en")
    if not v:
        abort(404)
    rows = [(a["employee_code"], a["employee_name"], a["dept"] or "", a["due_date"] or "",
             a["acknowledged_at"] or "", "yes" if a["overdue"] else "", "" if a["user_id"] else "no account")
            for a in E.ack_rows(vid, "en")]
    return _csv(f"policy-{v['code']}-v{v['version']}-acks.csv",
                ["code", "name", "department", "due", "acknowledged_at_utc", "overdue", "note"], rows,
                "hrm_eng_export_policy_acks", f"{v['code']} v{v['version']}: {len(rows)} rows")


@bp.route("/policies-admin/versions/<int:vid>/<action>", methods=["POST"])
@login_required
def version_action(vid, action):
    user = _u()
    back = url_for("hrm_engage.version_admin", vid=vid)
    if action == "decide":
        conn = get_db()
        try:
            v = E._version(conn, vid)
        finally:
            conn.close()
        if not v:
            abort(404)
        return _decide(v["wf_instance_id"], back)
    if not user_has_permission(user, EM):
        abort(403)
    if action == "remind":
        n = E.policy_remind(vid, user)
        flash("hrm.eng.msg.reminded" if n else "hrm.eng.msg.nobody_to_remind", "success")
        return redirect(back)
    if action == "paper":
        _done(E.acknowledge_paper(vid, request.form.getlist("ack_id", type=int), user), "hrm.eng.msg.acked")
        return redirect(url_for("hrm_engage.version_admin", vid=vid, acks=request.form.get("acks") or None))
    fn = {"submit": (E.version_submit, "hrm.eng.msg.submitted"), "withdraw": (E.version_withdraw, "hrm.eng.msg.withdrawn"),
          "retire": (E.version_retire, "hrm.eng.msg.retired")}.get(action)
    if not fn:
        abort(404)
    _done(fn[0](vid, user), fn[1])
    return redirect(back)


# ================================================================ surveys (HR)
@bp.route("/surveys-admin")
@login_required
@permission_required(EV)
def surveys_admin():
    return render_template("hrm/engage/surveys_admin.html", rows=SV.list_surveys(_lg()), floor=SV.floor(),
                           active="hrm_eng_surveys_admin")


@bp.route("/surveys-admin/floor", methods=["POST"])
@login_required
@permission_required(SV.FLOOR_PERM)
def survey_floor():
    _done(SV.set_floor(request.form.get("value"), _u()))
    return redirect(url_for("hrm_engage.surveys_admin"))


@bp.route("/surveys-admin/new", methods=["GET", "POST"])
@login_required
@permission_required(EM)
def survey_new():
    if request.method == "POST":
        ok, val = _done(SV.survey_save(request.form, _u()))
        if ok:
            return redirect(url_for("hrm_engage.survey_admin", sid=val))
    return render_template("hrm/engage/survey_form.html", s={"anonymity_mode": "anonymous", "min_group_size": SV.floor()},
                           form=request.form, opts=E.org_options(_lg()), aud=E.parse_audience(None), floor=SV.floor(),
                           modes=SV.MODES, active="hrm_eng_surveys_admin")


@bp.route("/surveys-admin/<int:sid>", methods=["GET", "POST"])
@login_required
@permission_required(EV)
def survey_admin(sid):
    if request.method == "POST":
        if not user_has_permission(_u(), EM):
            abort(403)
        _done(SV.survey_save(request.form, _u(), sid))
        return redirect(url_for("hrm_engage.survey_admin", sid=sid))
    s = SV.survey_detail(sid, _lg())
    if not s:
        abort(404)
    edit_q = request.args.get("q", type=int)
    return render_template("hrm/engage/survey_admin.html", s=s, opts=E.org_options(_lg()), floor=SV.floor(),
                           modes=SV.MODES, q_types=SV.Q_TYPES, edit_q=edit_q, active="hrm_eng_surveys_admin")


@bp.route("/surveys-admin/<int:sid>/questions", methods=["POST"])
@bp.route("/surveys-admin/<int:sid>/questions/<int:qid>", methods=["POST"])
@login_required
@permission_required(EM)
def survey_question(sid, qid=None):
    op = request.form.get("op") or "save"
    user = _u()
    if op == "delete" and qid:
        _done(SV.q_delete(sid, qid, user), "hrm.eng.msg.deleted")
    elif op in ("up", "down") and qid:
        _done(SV.q_move(sid, qid, -1 if op == "up" else 1, user))
    else:
        _done(SV.q_save(sid, request.form, user, qid))
    return redirect(url_for("hrm_engage.survey_admin", sid=sid) + "#questions")


@bp.route("/surveys-admin/<int:sid>/<action>", methods=["POST"])
@login_required
@permission_required(EM)
def survey_action(sid, action):
    user = _u()
    if action == "launch":
        _done(SV.launch(sid, user), "hrm.eng.msg.launched")
    elif action == "close":
        _done(SV.close(sid, user), "hrm.eng.msg.closed")
    elif action == "schedule":
        _done(SV.schedule(sid, user), "hrm.eng.msg.scheduled")
    elif action == "unschedule":
        _done(SV.unschedule(sid, user))
    elif action == "remind":
        ok, n = SV.remind(sid, user)
        flash(("hrm.eng.msg.reminded" if n else "hrm.eng.msg.nobody_to_remind") if ok else n, "success" if ok else "error")
    else:
        abort(404)
    return redirect(url_for("hrm_engage.survey_admin", sid=sid))


@bp.route("/surveys-admin/<int:sid>/results")
@login_required
@permission_required(ER)
def survey_results(sid):
    r = SV.results(_u(), sid, _lg())
    if not r:
        abort(404)
    yes_no = [E.tx("hrm.eng.sv.yes", _lg()), E.tx("hrm.eng.sv.no", _lg())]     # chart axis labels (drawn before i18n.js)
    return render_template("hrm/engage/survey_results.html", r=r, s=r["survey"], yes_no=yes_no,
                           active="hrm_eng_surveys_admin")


# ================================================================ emergency (HR)
@bp.route("/emergency-admin", methods=["GET", "POST"])
@login_required
@permission_required(EV)
def emergency_admin():
    if request.method == "POST":
        if not user_has_permission(_u(), EA):
            abort(403)
        ok, val = _done(E.emergency_send(request.form, _u()), "hrm.eng.msg.sent")
        if ok:
            return redirect(url_for("hrm_engage.emergency_detail", eid=val))
    return render_template("hrm/engage/emergency_admin.html", rows=E.list_emergencies(_lg()), form=request.form,
                           opts=E.org_options(_lg()), aud=E.parse_audience(None), severities=E.SEVERITIES,
                           active="hrm_eng_emergency_admin")


@bp.route("/emergency-admin/<int:eid>")
@login_required
@permission_required(EV)
def emergency_detail(eid):
    which = request.args.get("show") if request.args.get("show") in ("pending", "safe", "help") else "all"
    e = E.emergency_detail(eid, _lg(), which)
    if not e:
        abort(404)
    return render_template("hrm/engage/emergency_detail.html", e=e, which=which, active="hrm_eng_emergency_admin")


@bp.route("/emergency-admin/<int:eid>/rollcall.csv")
@login_required
@permission_required(EV)
def emergency_csv(eid):
    e = E.emergency_detail(eid, "en", limit=None)           # every person, not the page's first 3000
    if not e:
        abort(404)
    rows = [(r["employee_code"] or "", r["name"] or "", r["dept"] or "", r["status"], r["responded_at"] or "",
             "yes" if r["marked_by"] else "", "yes" if r.get("link_unverified") else "", r["note"] or "")
            for r in e["rows"]]
    return _csv(f"{e['ref']}-rollcall.csv", ["code", "name", "department", "status", "responded_at_utc",
                                             "checked_in_by_supervisor", "unverified_account_link", "note"], rows,
                "hrm_eng_export_rollcall", f"{e['ref']}: {len(rows)} rows")


@bp.route("/emergency-admin/<int:eid>/<action>", methods=["POST"])
@login_required
@permission_required(EV)
def emergency_action(eid, action):
    user = _u()
    if action == "close":
        _done(E.emergency_close(eid, user), "hrm.eng.msg.closed")
    elif action == "remind":
        _done(E.emergency_remind(eid, user), "hrm.eng.msg.reminded")
    elif action == "mark":
        _done(E.emergency_mark(eid, request.form.get("ack_id", type=int), request.form.get("status"), user))
    else:
        abort(404)
    return redirect(url_for("hrm_engage.emergency_detail", eid=eid, show=request.form.get("show") or None))
