"""
HR lane A pages (employee file P2.1, self-service, directory, org, contracts, import):
  /hr/me                         self-service home (big tiles, Easy Mode)
  /hr/me/profile                 my HR record (+ POST correction request)
  /hr/me/requests                my HR requests (every process)
  /hr/me/letter.pdf              employment certificate (Arabic)
  /hr/me/salary-letter.pdf       salary certificate (basic shown only when HR policy allows)
  /hr/me/docs/<doc_id>           POST: the new hire uploads a missing paper (file pending documents)
  /hr/queue                      the HR work queue = /hr/approvals (one inbox for every HR step)
  /hr/team                       my direct reports (direct manager)
  /hr/directory  /hr/org         colleague directory + org chart (work data only)
  /hr/employees                  list (department / section / status / search), export, data quality
  /hr/employees/new              P2.1: open the file -> workflow
  /hr/employees/<id>             tabs: personal, assignments, contracts, documents, statutory,
                                 bank (masked), leave & attendance, account, history, and
                                 advances / cases / training (filled by the lanes that own them)
  /hr/employees/<id>/it          POST: IT (on its P2.1 step) records fingerprint / card IDs
  /hr/statutory/export.csv       SI / labour-office registrations hand-over file (NOSI), audited
  /hr/employees/links            HR links / unlinks user accounts (services.link_user)
  /hr/contracts                  contracts of record + expiry reminders
  /hr/import                     USoft / Excel import: stage -> preview (dry run) -> apply
  /hr/settings/lifecycle         P2.4 threshold, P2.5 notice rule (BLOCKED until confirmed), reminders
  POST /hr/act/<task_id>         act on a workflow task from a record page
"""
import csv
import io
import json

from flask import (Blueprint, Response, abort, current_app, flash, redirect, render_template, request, send_file,
                   url_for)

from app.auth import current_user, login_required, permission_required
from app.db import get_db, utcnow
from app.hrm import services as p0
from app.hrm import workflow as wf
from app.hrm.core import importer as imp
from app.hrm.core import services as S
from app.security import user_has_permission

bp = Blueprint("hrm_core", __name__, url_prefix="/hr")

TABS = ("personal", "assignments", "contracts", "documents", "statutory", "bank", "time", "account", "history",
        "advances", "cases", "training")
# tabs whose data other HR lanes own: shown with a link once their page exists (path prefix)
LINKED_TABS = {"advances": "/hr/advances", "cases": "/hr/cases", "training": "/hr/training"}
TEAM_TABS = ("personal", "assignments", "time")
_LINK_ERR = {"forbidden": "hrm.core.err.forbidden", "not_found": "hrm.core.err.not_found",
             "self_link": "hrm.core.err.self_link", "save_failed": "hrm.msg.save_failed"}
_WF_ERR = {"not_found": "hrm.msg.not_found", "closed": "hrm.msg.closed", "not_assignee": "hrm.msg.not_assignee",
           "self_approval": "hrm.msg.self_approval", "reject_not_allowed": "hrm.msg.reject_not_allowed",
           "reason_required": "hrm.msg.reason_required", "bad_decision": "hrm.msg.bad_decision"}


def lang(user):
    return (user or {}).get("lang_pref") or "en"


def _done(err, ok="hrm.msg.saved"):
    flash(err or ok, "error" if err else "success")


def wf_panel(user, inst_id):
    """Open tasks, history and the tasks this user may act on, for one instance."""
    if not inst_id:
        return None
    st = wf.state(inst_id)
    if not st:
        return None
    mine = [t for t in wf.pending_for(user) if t["instance_id"] == inst_id]
    steps = {s["key"]: s for s in json.loads(st.get("definition_json") or "{}").get("steps", ())}
    for t in mine:          # 'Send back' only where the step has somewhere to go back to
        t["can_reject"] = bool(steps.get(t["step_key"], {}).get("on_reject"))
    return {"state": st, "history": wf.history(inst_id), "mine": mine}


def _safe_next(v, fallback):
    v = v or ""
    return v if v.startswith("/hr/") and "//" not in v and "\\" not in v else fallback


@bp.route("/act/<int:task_id>", methods=["POST"])
@login_required
def act(task_id):
    user = current_user()
    data = {k: k in request.form for k in request.form.getlist("sets")}
    res = wf.act(task_id, user, request.form.get("decision"), request.form.get("reason"), data)
    if res["ok"]:
        flash("hrm.msg.approved" if request.form.get("decision") == "approve" else "hrm.msg.rejected", "success")
    else:
        e = res["error"]
        flash(_WF_ERR.get(e, e if e.startswith("hrm.") else "hrm.msg.save_failed"), "error")
    return redirect(_safe_next(request.form.get("next"), url_for("hrm.approvals")))


# ---- self-service ----------------------------------------------------------------------
def _my_emp_or_none(user):
    me = S.my_employee_id(user)
    if not me:
        return None
    conn = get_db()
    try:
        return S.get_employee(conn, me, lang(user))
    finally:
        conn.close()


@bp.route("/queue")
@login_required
def queue():
    """The HR product's work queue: every open HR step lives in the one inbox."""
    return redirect(url_for("hrm.approvals"))


@bp.route("/me")
@login_required
def me():
    user = current_user()
    easy = request.args.get("easy")
    if easy in ("0", "1"):          # Easy Mode: a per-browser display preference
        resp = redirect(url_for("hrm_core.me"))
        resp.set_cookie("hr_easy", easy, max_age=365 * 86400, samesite="Lax", httponly=True)
        return resp
    easy = request.cookies.get("hr_easy") == "1"
    emp = _my_emp_or_none(user)
    paths = {r.rule for r in current_app.url_map.iter_rules()}
    tiles = [(p, key, icon) for p, key, icon in S.ME_TILES if p in paths]
    if not S.has_team(user):
        tiles = [t for t in tiles if t[0] != "/hr/team"]
    if not emp:
        tiles = [t for t in tiles if t[0] in ("/hr/approvals", "/hr/directory", "/hr/org")]
    summary = None
    if emp:
        conn = get_db()
        try:
            summary = {"leave": S.leave_summary(conn, emp["id"]),
                       "attendance": S.attendance_summary(conn, emp["id"], 1)}
        finally:
            conn.close()
    # colleagues' birthdays only for linked staff / HR, never for an unlinked account
    bdays = S.birthdays(n_days=7, lang=lang(user)) if user_has_permission(user, _DIR_PERMS) and not easy else []
    return render_template("hrm/core/me.html", emp=emp, tiles=tiles[:6] if easy else tiles, summary=summary,
                           pending=len(wf.pending_for(user)), birthdays=bdays, easy=easy,
                           requests=S.my_requests(user)[:5], active="hrm_me")


@bp.route("/me/profile")
@login_required
def me_profile():
    user = current_user()
    me_id = S.my_employee_id(user)
    if not me_id:
        return render_template("hrm/core/not_linked.html", active="hrm_me")
    f = S.employee_file(user, me_id, lang(user))
    return render_template("hrm/core/me_profile.html", f=f, emp=f["emp"], active="hrm_me")


@bp.route("/me/profile/correction", methods=["POST"])
@login_required
def me_correction():
    _done(S.correction_request(current_user(), request.form.get("text")), "hrm.core.msg.correction_sent")
    return redirect(url_for("hrm_core.me_profile"))


@bp.route("/me/requests")
@login_required
def me_requests():
    user = current_user()
    return render_template("hrm/core/me_requests.html", rows=S.my_requests(user), active="hrm_me")


@bp.route("/me/letter.pdf")
@login_required
def me_letter():
    user = current_user()
    emp = _my_emp_or_none(user)
    if not emp or emp["status"] != "active":
        abort(404)
    from app.hrm.core import letters
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_letter_employment", emp["employee_code"])
        conn.commit()
    finally:
        conn.close()
    return Response(letters.employment_certificate(emp), mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="certificate-{emp["employee_code"]}.pdf"'})


@bp.route("/me/salary-letter.pdf")
@login_required
def me_salary_letter():
    user = current_user()
    emp = _my_emp_or_none(user)
    if not emp or emp["status"] != "active":
        abort(404)
    from app.hrm.core import letters
    conn = get_db()
    try:
        basic = S.salary_letter_basic(conn, emp["id"])
        S.audit(conn, user, "hrm_letter_salary", f"{emp['employee_code']}: amount={'yes' if basic is not None else 'no'}")
        conn.commit()
    finally:
        conn.close()
    return Response(letters.salary_certificate(emp, basic), mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="salary-{emp["employee_code"]}.pdf"',
                             "Cache-Control": "private, no-store"})


@bp.route("/me/docs/<int:doc_id>", methods=["POST"])
@login_required
def me_doc_upload(doc_id):
    _done(S.self_doc_upload(current_user(), doc_id, request.files.get("file")), "hrm.core.msg.doc_uploaded")
    return redirect(url_for("hrm_core.me_profile"))


@bp.route("/team")
@login_required
def team():
    user = current_user()
    rows = S.team(user, lang(user))
    return render_template("hrm/core/team.html", rows=rows, active="hrm_me")


# ---- directory / org ----------------------------------------------------------------------
_DIR_PERMS = ("hrm_self", "hrm_core_view")


@bp.route("/directory")
@login_required
@permission_required(*_DIR_PERMS)
def directory():
    user = current_user()
    page = max(request.args.get("page", 1, type=int), 1)
    rows, total = S.directory(request.args.get("q", "").strip(), request.args.get("dept"), page, lang(user))
    return render_template("hrm/core/directory.html", rows=rows, total=total, page=page, size=40,
                           depts=S.org_options(lang(user))["departments"], q=request.args.get("q", ""),
                           f_dept=request.args.get("dept", ""), can_open=user_has_permission(user, "hrm_core_view"),
                           active="hrm_directory")


@bp.route("/org")
@login_required
@permission_required(*_DIR_PERMS)
def org():
    user = current_user()
    return render_template("hrm/core/org.html", tree=S.org_tree(lang(user)), active="hrm_org")


# ---- employees --------------------------------------------------------------------------
def _filters():
    return {k: request.args.get(k, "") for k in ("dept", "section", "status", "q", "page")}


@bp.route("/employees")
@login_required
def employees():
    user = current_user()
    f = _filters()
    rows, total, level = S.list_employees(user, f, lang(user))
    if level is None:
        abort(403)
    page = max(S.to_int(f["page"]) or 1, 1)
    return render_template("hrm/core/employees.html", rows=rows, total=total, f=f, page=page, size=50,
                           level=level, opts=S.org_options(lang(user)), can_edit=S.can_edit(user),
                           can_export=user_has_permission(user, "hrm_data_export"), active="hrm_employees")


@bp.route("/employees/export.csv")
@login_required
@permission_required("hrm_data_export")
def employees_export():
    user = current_user()
    if not user_has_permission(user, "hrm_core_view"):
        abort(403)
    out = io.StringIO()
    csv.writer(out).writerows(S.export_rows(user, _filters(), lang(user)))
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="hr-employees.csv"'})


@bp.route("/employees/quality")
@login_required
@permission_required("hrm_core_view")
def quality():
    user = current_user()
    return render_template("hrm/core/quality.html", rows=S.data_quality(user, lang(user)), active="hrm_employees")


@bp.route("/employees/new", methods=["GET", "POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_new():
    user = current_user()
    if request.method == "POST":
        emp_id, err = S.open_file(request.form, user)
        if err:
            flash(err, "error")
        else:
            flash("hrm.core.msg.file_opened", "success")
            return redirect(url_for("hrm_core.employee", emp_id=emp_id))
    return render_template("hrm/core/employee_form.html", emp=None, form=request.form, opts=S.org_options(lang(user)),
                           locked=False, sensitive=user_has_permission(user, "hrm_sensitive_view"),
                           active="hrm_employees")


@bp.route("/employees/<int:emp_id>")
@login_required
def employee(emp_id):
    user = current_user()
    if S.my_employee_id(user) == emp_id:
        return redirect(url_for("hrm_core.me_profile"))
    from app.hrm.changes import services as CH
    conn = get_db()
    try:
        CH.apply_due(conn)
        conn.commit()
    finally:
        conn.close()
    f = S.employee_file(user, emp_id, lang(user))
    if not f:
        abort(404)
    tabs = TABS if f["level"] == "hr" else TEAM_TABS
    paths = {r.rule for r in current_app.url_map.iter_rules()}
    linked = {t: (p if any(r.startswith(p) for r in paths) else None) for t, p in LINKED_TABS.items()}
    tab = request.args.get("tab") if request.args.get("tab") in tabs else "personal"
    conn = get_db()
    try:
        exits = [dict(r) for r in conn.execute("SELECT id, reference, kind, status, lwd FROM hrm_exits WHERE "
                                               "employee_id=? ORDER BY id DESC", (emp_id,))]
        changes = [dict(r) for r in conn.execute("SELECT id, kind, status, effective_date FROM hrm_changes WHERE "
                                                 "employee_id=? ORDER BY id DESC", (emp_id,))]
        can_change = CH.can_request(user, f["emp"], conn)
    finally:
        conn.close()
    return render_template("hrm/core/employee.html", f=f, emp=f["emp"], tab=tab, tabs=tabs,
                           panel=wf_panel(user, f["file_instance"]), can_edit=S.can_edit(user) and f["level"] == "hr",
                           exits=exits, changes=changes, can_change=can_change, linked=linked,
                           it_task=S.it_task_for(user, emp_id) if f["emp"]["status"] == "draft" else None,
                           can_link=user_has_permission(user, p0.LINK_PERMS),
                           users=S.link_candidates(request.args.get("uq", "")) if tab == "account" else [],
                           opts=S.org_options(lang(user)) if tab == "personal" else None,
                           active="hrm_employees")


@bp.route("/employees/<int:emp_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_edit(emp_id):
    user = current_user()
    conn = get_db()
    try:
        emp = S.get_employee(conn, emp_id, lang(user))
        lvl = S.access(user, emp, conn)
    finally:
        conn.close()
    if lvl != "hr":
        abort(404)
    if request.method == "POST":
        err = S.save_master(emp_id, request.form, user)
        _done(err)
        if not err:
            return redirect(url_for("hrm_core.employee", emp_id=emp_id))
    locked = S.assignment_locked(emp) and not user_has_permission(user, "hrm_core_manage")
    return render_template("hrm/core/employee_form.html", emp=emp, form=request.form, opts=S.org_options(lang(user)),
                           locked=locked, sensitive=user_has_permission(user, "hrm_sensitive_view"),
                           active="hrm_employees")


@bp.route("/employees/<int:emp_id>/docs/<int:doc_id>", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_doc(emp_id, doc_id):
    _done(S.set_doc(emp_id, doc_id, request.form.get("status"), request.form.get("note"),
                    request.files.get("file"), current_user()))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="documents"))


@bp.route("/employees/<int:emp_id>/docs/<int:doc_id>/file")
@login_required
def employee_doc_file(emp_id, doc_id):
    got = S.doc_file(current_user(), emp_id, doc_id)
    if not got:
        abort(404)
    name, mime, raw = got
    # send_file encodes a non-latin (Arabic) name per RFC 5987; type was checked at upload (pdf/png/jpg)
    resp = send_file(io.BytesIO(raw), mimetype=mime, as_attachment=False, download_name=name or "document")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/employees/<int:emp_id>/it", methods=["POST"])
@login_required
def employee_it(emp_id):
    _done(S.set_it_ids(emp_id, request.form, current_user()))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id))


@bp.route("/statutory/export.csv")
@login_required
@permission_required("hrm_data_export")
def statutory_export():
    rows = S.statutory_export_rows(current_user())
    if rows is None:
        abort(403)
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="hr-statutory-registrations.csv"',
                             "Cache-Control": "private, no-store"})


@bp.route("/employees/<int:emp_id>/statutory", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_statutory(emp_id):
    _done(S.add_statutory(emp_id, request.form, current_user()))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="statutory"))


@bp.route("/employees/<int:emp_id>/statutory/<int:reg_id>/cancel", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_statutory_cancel(emp_id, reg_id):
    _done(S.cancel_statutory_form(emp_id, reg_id, request.form, current_user()))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="statutory"))


@bp.route("/employees/<int:emp_id>/bank", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_bank(emp_id):
    _done(S.add_bank(emp_id, request.form, current_user()))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="bank"))


@bp.route("/employees/<int:emp_id>/contracts", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_contract(emp_id):
    _done(S.add_contract(emp_id, request.form, current_user()))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="contracts"))


@bp.route("/employees/<int:emp_id>/link", methods=["POST"])
@login_required
@permission_required(*p0.LINK_PERMS)
def employee_link(emp_id):
    uid = request.form.get("user_id", type=int) if request.form.get("action") != "unlink" else None
    ok, err = p0.link_user(emp_id, uid, current_user())
    _done(None if ok else _LINK_ERR.get(err, "hrm.msg.save_failed"))
    return redirect(_safe_next(request.form.get("next"), url_for("hrm_core.employee", emp_id=emp_id, tab="account")))


@bp.route("/employees/links")
@login_required
@permission_required(*p0.LINK_PERMS)
def links():
    user = current_user()
    return render_template("hrm/core/links.html", suggestions=S.unlinked_suggestions(),
                           users=S.link_candidates(request.args.get("q", "").strip()), q=request.args.get("q", ""),
                           active="hrm_links")


# ---- contracts --------------------------------------------------------------------------
@bp.route("/contracts")
@login_required
@permission_required("hrm_core_view")
def contracts():
    user = current_user()
    conn = get_db()
    try:
        S.contract_sweep(conn)
        conn.commit()
    finally:
        conn.close()
    f = {k: request.args.get(k, "") for k in ("view", "type", "days")}
    rows, total = S.contracts_list(user, f, lang(user))
    return render_template("hrm/core/contracts.html", rows=rows, total=total, f=f, lead=S.reminder_days(),
                           active="hrm_contracts")


@bp.route("/contracts/remind", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def contracts_remind():
    conn = get_db()
    try:
        expired, reminded = S.contract_sweep(conn)
        conn.commit()
    finally:
        conn.close()
    flash("hrm.core.msg.reminders_sent", "success")
    return redirect(url_for("hrm_core.contracts"))


# ---- import -----------------------------------------------------------------------------
@bp.route("/import", methods=["GET", "POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def import_page():
    user = current_user()
    if request.method == "POST":
        up = request.files.get("file")
        if not up or not up.filename:
            flash("hrm.core.imp.err_file", "error")
        else:
            bid, err = imp.stage(up, user, request.form.get("salary_from"))
            if err:
                flash(err, "error")
            else:
                return redirect(url_for("hrm_core.import_batch", bid=bid))
    from app import tabular
    return render_template("hrm/core/import.html", batches=imp.batches(), accept=tabular.ACCEPT,
                           head=imp.TEMPLATE_HEAD, amounts=user_has_permission(user, "hrm_pay_amounts_view"),
                           active="hrm_import")


@bp.route("/import/template.csv")
@login_required
@permission_required(*S.EDIT_PERMS)
def import_template():
    out = io.StringIO()
    csv.writer(out).writerow(imp.TEMPLATE_HEAD)
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="hr-employees-template.csv"'})


@bp.route("/import/<int:bid>")
@login_required
@permission_required(*S.EDIT_PERMS)
def import_batch(bid):
    b, rows = imp.batch(bid)
    if not b:
        abort(404)
    return render_template("hrm/core/import_batch.html", b=b, rows=rows, active="hrm_import")


@bp.route("/import/<int:bid>/apply", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def import_apply(bid):
    done, err = imp.apply(bid, current_user())
    if err:
        flash(err, "error")
    else:
        flash("hrm.core.imp.applied", "success")
    return redirect(url_for("hrm_core.import_batch", bid=bid))


@bp.route("/import/<int:bid>/discard", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def import_discard(bid):
    _done(imp.discard(bid, current_user()), "hrm.core.imp.discarded")
    return redirect(url_for("hrm_core.import_page"))


# ---- lane A rules (BLOCKED until confirmed) ---------------------------------------------
RULE_KEYS = ("p24_fm_threshold_pct", "p25_notice_days", "p25_notice_effective_from", "contract_reminder_days",
             "letter_salary_amounts")


@bp.route("/settings/lifecycle", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def rules():
    user = current_user()
    if request.method == "POST":
        vals = {k: (request.form.get(k) or "").strip()[:20] for k in RULE_KEYS}
        bad = [k for k in ("p24_fm_threshold_pct", "p25_notice_days", "contract_reminder_days")
               if vals[k] and S.dec(vals[k]) is None]
        try:
            vals["p25_notice_effective_from"] = S.iso(vals["p25_notice_effective_from"]) or ""
        except S.Err:
            bad.append("p25_notice_effective_from")
        if vals["p25_notice_days"] and not vals["p25_notice_days"].isdigit():
            bad.append("p25_notice_days")
        vals["letter_salary_amounts"] = "yes" if vals["letter_salary_amounts"] == "yes" else ""
        if bad:
            flash("hrm.core.err.rules", "error")
            return redirect(url_for("hrm_core.rules"))
        # confirming is a named, dated act; any edit of the notice rule puts it back to blocked
        st = wf._settings()
        confirm = request.form.get("confirm") == "1" and vals["p25_notice_days"]
        changed = any(vals[k_] != (st.get(k_) or "") for k_ in ("p25_notice_days", "p25_notice_effective_from"))
        vals["p25_rules_status"] = "confirmed" if confirm else ("blocked" if changed else st.get("p25_rules_status", "blocked"))
        vals["p25_rules_confirmed_by"] = f"{user.get('username')} {S.today().isoformat()}" if confirm else \
            ("" if changed else st.get("p25_rules_confirmed_by", ""))
        conn = get_db()
        try:
            for k_, v in vals.items():
                if conn.execute("SELECT 1 FROM hrm_settings WHERE key=?", (k_,)).fetchone():
                    conn.execute("UPDATE hrm_settings SET value=?, updated_at=?, updated_by=? WHERE key=?",
                                 (v, utcnow(), user.get("username"), k_))
                else:
                    conn.execute("INSERT INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                                 (k_, v, utcnow(), user.get("username")))
            S.audit(conn, user, "hrm_rules_update", ", ".join(f"{k_}={v}" for k_, v in vals.items()))
            conn.commit()
        finally:
            conn.close()
        flash("hrm.msg.saved", "success")
        return redirect(url_for("hrm_core.rules"))
    return render_template("hrm/core/rules.html", st=wf._settings(), active="hrm_rules")


# HR reports for the shared hub (/reports): declarations only, no DB work at import.
from app.hrm.core import reports as _reports    # noqa: E402,F401
