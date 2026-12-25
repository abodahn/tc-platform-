"""HR lane G (phase 8): employee relations + labour relations.
  /hr/er/queue                    the ER desk (assigned to me, unassigned, answers overdue, hearings, appeals)
  /hr/er/cases                    cases (type / status / search / employee), /hr/er/cases/new
  /hr/er/cases/<id>               case file: due process, notes, evidence, decision, appeal, letter, payroll
  /hr/er/cases/<id>/letter.pdf    the decision notice (Arabic)
  /hr/er/settings                 notice / answer / appeal periods + sanction ladder (BLOCKED until Legal)
  /hr/cases                       -> /hr/er/cases (the employee file's 'Cases' tab links here)
  /hr/me/cases[/<id>]             my own cases: answer, appeal, acknowledge, letter; raise a grievance
  /hr/labour[/<id>]               unions / committees, agreements, consultations (create + edit)
"""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app.auth import current_user, login_required, permission_required
from app.db import get_db, utcnow
from app.hrm import workflow as wf
from app.hrm.er import labour as L
from app.hrm.er import services as E
from app.hrm.er.schema import DEFAULT_SETTINGS
from app.hrm.core import services as S
from app.routes.hrm_core import _WF_ERR, lang
from app.security import user_has_permission

bp = Blueprint("hrm_er", __name__, url_prefix="/hr")


def _done(err, ok="hrm.msg.saved"):
    flash(_WF_ERR.get(err, err) if err else ok, "error" if err else "success")


def _back(cid):
    return redirect(url_for("hrm_er.case", cid=cid))


# ---- HR side ------------------------------------------------------------------------------------
@bp.route("/er/queue")
@login_required
@permission_required(*E.VIEW)
def queue():
    user = current_user()
    from app.hrm.time.requests import absent_count
    return render_template("hrm/er/queue.html", q=E.queue(user, lang(user)), active="hrm_er_queue",
                           absent_n=absent_count(user) if E.can_manage(user) else 0)


@bp.route("/er/cases")
@login_required
@permission_required(*E.VIEW)
def cases():
    user = current_user()
    f = {k: request.args.get(k, "") for k in ("type", "status", "severity", "q", "employee_id", "owner", "open")}
    return render_template("hrm/er/cases.html", rows=E.listing(user, f, lang(user)), f=f, types=E.CASE_TYPES,
                           statuses=E.STATUSES, severities=E.SEVERITIES, can_new=E.can_manage(user),
                           active="hrm_er_cases")


@bp.route("/cases")
@login_required
def cases_alias():
    eid = request.args.get("employee_id", type=int)
    return redirect(url_for("hrm_er.cases", employee_id=eid) if eid else url_for("hrm_er.cases"))


@bp.route("/er/cases/new", methods=["GET", "POST"])
@login_required
@permission_required("hrm_er_manage")
def case_new():
    user = current_user()
    if request.method == "POST":
        cid, err = E.open_case(user, request.form)
        if not err:
            flash("hrm.er.msg.opened", "success")
            return _back(cid)
        flash(err, "error")
    me = S.my_employee_id(user)
    return render_template("hrm/er/case_new.html", form=request.form, types=E.CASE_TYPES, severities=E.SEVERITIES,
                           employees=[e for e in E.pick_employees(user, lang(user)) if e["id"] != me],
                           pre=request.args.get("employee_id", type=int),
                           can_sensitive=user_has_permission(user, "hrm_sensitive_view"), active="hrm_er_cases")


@bp.route("/er/cases/<int:cid>")
@login_required
def case(cid):
    user = current_user()
    d = E.detail(user, cid, lang(user))
    if not d:
        abort(404)
    if d["level"] == "self":
        return redirect(url_for("hrm_er.my_case", cid=cid))
    hist = []
    for inst in (d["c"]["wf_instance_id"], d["c"]["appeal_wf_instance_id"]):
        if inst:
            hist += wf.history(inst)
    return render_template("hrm/er/case.html", d=d, c=d["c"], history=hist, stages=E.STAGES,
                           responses=E.RESPONSE_KINDS, acks=E.ACK_KINDS, evidence_kinds=E.EVIDENCE_KINDS,
                           day_outcomes=E.DAY_OUTCOMES, can_settings=user_has_permission(user, "hrm_core_manage"), today=S.today().isoformat(), appeal_outcomes=E.APPEAL_OUTCOMES, active="hrm_er_cases")


@bp.route("/er/cases/<int:cid>/assign", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def case_assign(cid):
    _done(E.assign(current_user(), cid, request.form.get("owner_user_id", type=int)))
    return _back(cid)


@bp.route("/er/cases/<int:cid>/note", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def case_note(cid):
    _done(E.add_note(current_user(), cid, request.form))
    return _back(cid)


@bp.route("/er/cases/<int:cid>/evidence", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def case_evidence(cid):
    _done(E.add_evidence(current_user(), cid, request.form, request.files.get("file")))
    return _back(cid)


@bp.route("/er/cases/<int:cid>/evidence/<int:eid>/file")
@login_required
@permission_required(*E.VIEW)
def case_evidence_file(cid, eid):
    got = E.evidence_file(current_user(), cid, eid)
    if not got:
        abort(404)
    from app.services.file_view import file_response
    name, mime, raw = got
    return file_response(raw, mime, name)


@bp.route("/er/cases/<int:cid>/step", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def case_step(cid):
    _done(E.record_step(current_user(), cid, request.form))
    return _back(cid)


@bp.route("/er/cases/<int:cid>/decide", methods=["POST"])
@login_required
@permission_required("hrm_er_approve")
def case_decide(cid):
    _done(E.decide(current_user(), cid, request.form), "hrm.er.msg.decided")
    return _back(cid)


@bp.route("/er/cases/<int:cid>/appeal", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def case_appeal(cid):
    _done(E.file_appeal(current_user(), cid, request.form.get("grounds")), "hrm.er.msg.appealed")
    return _back(cid)


@bp.route("/er/cases/<int:cid>/appeal-decide", methods=["POST"])
@login_required
@permission_required("hrm_er_approve")
def case_appeal_decide(cid):
    _done(E.decide_appeal(current_user(), cid, request.form), "hrm.er.msg.appeal_decided")
    return _back(cid)


@bp.route("/er/cases/<int:cid>/close", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def case_close(cid):
    _done(E.close(current_user(), cid, request.form.get("reason")), "hrm.er.msg.closed")
    return _back(cid)


@bp.route("/er/cases/<int:cid>/penalty", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def case_penalty(cid):
    _done(E.send_penalty(current_user(), cid), "hrm.er.msg.penalty")
    return _back(cid)


def _letter(cid, need):
    user = current_user()
    conn = get_db()
    try:
        c = E._case(conn, cid)
        lv = E.level(conn, user, c)
        if lv != need or not c["decided_at"]:
            abort(404)
        emp = S.get_employee(conn, c["employee_id"], "ar")
        S.audit(conn, user, "hrm_er_letter", c["ref"])
        conn.commit()
    finally:
        conn.close()
    return Response(E.letter_pdf(c, emp), mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{c["ref"]}.pdf"'})


@bp.route("/er/cases/<int:cid>/letter.pdf")
@login_required
@permission_required(*E.VIEW)
def case_letter(cid):
    return _letter(cid, "handler")


RULE_KEYS = ("er.notice_days", "er.response_days", "er.appeal_days", "er.max_deduction_days", "er.rules_effective_from")


@bp.route("/er/settings", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def settings():
    user = current_user()
    if request.method == "POST":
        vals = {k: (request.form.get(k) or "").strip()[:20] for k in RULE_KEYS}
        bad = [k for k in RULE_KEYS[:4] if vals[k] and not vals[k].isdigit()]
        try:
            vals["er.rules_effective_from"] = S.iso(vals["er.rules_effective_from"]) or ""
        except S.Err:
            bad.append("date")
        ladder = [c for c in request.form.getlist("ladder") if c in E.SANCTIONS]
        vals["er.sanction_ladder"] = ",".join(dict.fromkeys(ladder))
        if bad:
            flash("hrm.er.err.rules", "error")
            return redirect(url_for("hrm_er.settings"))
        st = wf._settings()
        changed = any(vals[k] != (st.get(k) or "") for k in vals)
        confirm = request.form.get("confirm") == "1"
        # confirming is a named, dated act; any edit puts the rules back to BLOCKED
        vals["er.rules_status"] = "confirmed" if confirm else ("blocked" if changed else st.get("er.rules_status", "blocked"))
        vals["er.rules_confirmed_by"] = f"{user['username']} {S.today().isoformat()}" if confirm else \
            ("" if changed else st.get("er.rules_confirmed_by", ""))
        conn = get_db()
        try:
            for k, v in vals.items():
                if conn.execute("SELECT 1 FROM hrm_settings WHERE key=?", (k,)).fetchone():
                    conn.execute("UPDATE hrm_settings SET value=?, updated_at=?, updated_by=? WHERE key=?",
                                 (v, utcnow(), user["username"], k))
                else:
                    conn.execute("INSERT INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                                 (k, v, utcnow(), user["username"]))
            S.audit(conn, user, "hrm_er_rules", ", ".join(f"{k}={v}" for k, v in vals.items()))
            conn.commit()
        finally:
            conn.close()
        flash("hrm.msg.saved", "success")
        return redirect(url_for("hrm_er.settings"))
    return render_template("hrm/er/settings.html", r=E.rules(), sanctions=E.SANCTIONS,
                           defaults=DEFAULT_SETTINGS, active="hrm_er_settings")


# ---- self-service ------------------------------------------------------------------------------
@bp.route("/me/cases", methods=["GET", "POST"])
@login_required
def my_cases():
    user = current_user()
    rows = E.my_cases(user, lang(user))
    if rows is None:
        return render_template("hrm/core/not_linked.html", active="hrm_me")
    if request.method == "POST":
        cid, err = E.raise_grievance(user, request.form)
        if not err:
            flash("hrm.er.msg.grievance", "success")
            return redirect(url_for("hrm_er.my_case", cid=cid))
        flash(err, "error")
    return render_template("hrm/er/my_cases.html", rows=rows, form=request.form, active="hrm_me_cases")


@bp.route("/team/<int:emp_id>/violation", methods=["GET", "POST"])     # from /hr/team; the case itself stays with ER
@login_required
@permission_required("hrm_self")
def report_violation(emp_id):
    user = current_user()
    conn = get_db()
    try:
        emp = E.direct_report(conn, user, emp_id)
    finally:
        conn.close()
    if not emp:
        abort(404)
    if request.method == "POST":
        err = E.report_violation(user, emp_id, request.form)
        _done(err, "hrm.er.msg.violation")
        if not err:
            return redirect(url_for("hrm_core.team"))
    return render_template("hrm/er/violation.html", emp=emp, form=request.form, active="hrm_me")


def _mine(cid):
    user = current_user()
    d = E.detail(user, cid, lang(user))
    if not d or d["level"] != "self":
        abort(404)
    return user, d


@bp.route("/me/cases/<int:cid>")
@login_required
def my_case(cid):
    _, d = _mine(cid)
    return render_template("hrm/er/my_case.html", d=d, c=d["c"], active="hrm_me_cases")


@bp.route("/me/cases/<int:cid>/respond", methods=["POST"])
@login_required
def my_case_respond(cid):
    user, _ = _mine(cid)
    _done(E.respond(user, cid, request.form.get("text")), "hrm.er.msg.answered")
    return redirect(url_for("hrm_er.my_case", cid=cid))


@bp.route("/me/cases/<int:cid>/appeal", methods=["POST"])
@login_required
def my_case_appeal(cid):
    user, _ = _mine(cid)
    _done(E.file_appeal(user, cid, request.form.get("grounds")), "hrm.er.msg.appealed")
    return redirect(url_for("hrm_er.my_case", cid=cid))


@bp.route("/me/cases/<int:cid>/ack", methods=["POST"])
@login_required
def my_case_ack(cid):
    user, _ = _mine(cid)
    _done(E.acknowledge(user, cid), "hrm.er.msg.acknowledged")
    return redirect(url_for("hrm_er.my_case", cid=cid))


@bp.route("/me/cases/<int:cid>/letter.pdf")
@login_required
def my_case_letter(cid):
    return _letter(cid, "self")


# ---- labour relations ----------------------------------------------------------------------------
@bp.route("/labour", methods=["GET", "POST"])
@login_required
def labour():
    user = current_user()
    if not L.can_see(user):
        abort(403)
    if request.method == "POST":
        bid, err = L.save_body(user, request.form)
        if not err:
            flash("hrm.msg.saved", "success")
            return redirect(url_for("hrm_er.labour_body", bid=bid))
        flash(err, "error")
    return render_template("hrm/er/labour.html", rows=L.bodies(user), kinds=L.KINDS, is_hr=L.is_hr(user),
                           can_manage=user_has_permission(user, "hrm_er_manage"), active="hrm_labour")


@bp.route("/labour/<int:bid>", methods=["GET", "POST"])
@login_required
def labour_body(bid):
    user = current_user()
    if not L.can_see(user):
        abort(403)
    if request.method == "POST":
        _done(L.save_body(user, request.form, bid)[1])
        return redirect(url_for("hrm_er.labour_body", bid=bid))
    d = L.body(user, bid)
    if not d:
        abort(404)
    return render_template("hrm/er/labour_body.html", d=d, b=d["b"], kinds=L.KINDS, is_hr=L.is_hr(user),
                           can_manage=user_has_permission(user, "hrm_er_manage"),
                           edit_a=request.args.get("edit_a", type=int), edit_c=request.args.get("edit_c", type=int),
                           active="hrm_labour")


@bp.route("/labour/<int:bid>/agreements", methods=["POST"])
@bp.route("/labour/<int:bid>/agreements/<int:aid>", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def labour_agreement(bid, aid=None):
    _done(L.save_agreement(current_user(), bid, request.form, aid))
    return redirect(url_for("hrm_er.labour_body", bid=bid))


@bp.route("/labour/<int:bid>/consultations", methods=["POST"])
@bp.route("/labour/<int:bid>/consultations/<int:con_id>", methods=["POST"])
@login_required
@permission_required("hrm_er_manage")
def labour_consult(bid, con_id=None):
    _done(L.save_consult(current_user(), bid, request.form, con_id))
    return redirect(url_for("hrm_er.labour_body", bid=bid))

