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
from app.hrm.constants import HUB_PERMS
from app.hrm.core import confirm as CF
from app.hrm.core import importer as imp
from app.hrm.core import services as S
from app.security import user_has_permission

bp = Blueprint("hrm_core", __name__, url_prefix="/hr")

TABS = ("personal", "assignments", "contracts", "documents", "statutory", "bank", "custody", "time", "account", "history",
        "advances", "cases", "training",
        "family", "qualifications")      # lane J
# tabs whose data other HR lanes own: (path prefix, the permissions its page asks for)
LINKED_TABS = {"advances": ("/hr/payroll/advances", ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")),
               "cases": ("/hr/cases", ("hrm_er_view", "hrm_er_manage", "hrm_er_approve")),
               "training": ("/hr/training", ("hrm_learn_view", "hrm_learn_manage", "hrm_learn_approve"))}
TEAM_TABS = ("personal", "assignments", "time", "qualifications")    # lane J: + qualifications
_LINK_ERR = {"forbidden": "hrm.core.err.forbidden", "already_linked": "hrm.core.err.already_linked",
             "not_found": "hrm.core.err.not_found",
             "self_link": "hrm.core.err.self_link", "save_failed": "hrm.msg.save_failed"}
_WF_ERR = {"not_found": "hrm.msg.not_found", "closed": "hrm.msg.closed", "not_assignee": "hrm.msg.not_assignee",
           "self_approval": "hrm.msg.self_approval", "reject_not_allowed": "hrm.msg.reject_not_allowed",
           "reason_required": "hrm.msg.reason_required", "bad_decision": "hrm.msg.bad_decision"}


def lang(user):
    return (user or {}).get("lang_pref") or "en"


def say(err):
    """'key|CODE' (a refusal that names another file) in the reader's words; a plain key is put into words by the page."""
    key, _, who = (err or "").partition("|")
    if not who:
        return err
    from app.hrm.engage.services import tx
    return f"{tx(key, lang(current_user()))} ({who})"


def _done(err, ok="hrm.msg.saved"):
    flash(say(err) or ok, "error" if err else "success")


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
    from app.hrm.admin.services import record_guard
    url = record_guard(task_id)         # the same guard as the inbox: this door must not skip a page's gates
    if url:
        flash("hrm.rec.wf.use_record", "error")
        return redirect(url)
    data = {k: k in request.form for k in request.form.getlist("sets")}
    res = wf.act(task_id, user, request.form.get("decision"), request.form.get("reason"), data)
    if res["ok"]:
        flash("hrm.msg.approved" if request.form.get("decision") == "approve" else "hrm.msg.rejected", "success")
    else:
        e = res["error"]
        flash(_WF_ERR.get(e, say(e) if e.startswith("hrm.") else "hrm.msg.save_failed"), "error")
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
    if not user_has_permission(user, HUB_PERMS):
        tiles = [t for t in tiles if t[0] != "/hr/approvals"]
    if not user_has_permission(user, _DIR_PERMS):
        tiles = [t for t in tiles if t[0] not in ("/hr/directory", "/hr/org")]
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
    return render_template("hrm/core/me_profile.html", f=f, emp=f["emp"], active="hrm_me",
                           jx=j_extras(user, me_id, "self"))     # lane J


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
        pdf = letters.issue(conn, "employment", emp, user)     # lane J: HR's template + the numbered log
        conn.commit()
    finally:
        conn.close()
    return Response(pdf or letters.employment_certificate(emp), mimetype="application/pdf",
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
        gross = S.salary_letter_amount(conn, emp["id"])
        S.audit(conn, user, "hrm_letter_salary", f"{emp['employee_code']}: amount={'yes' if gross is not None else 'no'}")
        pdf = letters.issue(conn, "salary", emp, user, gross)   # lane J: template + log
        conn.commit()
    finally:
        conn.close()
    if not pdf:
        pdf = letters.salary_certificate(emp, gross, gross=True)
    return Response(pdf, mimetype="application/pdf",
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
                           photos=_dir_photos(rows), can_vcard=user_has_permission(user, "hrm_data_export"),  # lane J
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
    rows = S.data_quality(user, lang(user))
    counts = {i: sum(1 for r in rows if r["issue"] == i) for i in S.DQ_ISSUES}
    issue = request.args.get("issue") if counts.get(request.args.get("issue")) else ""
    shown = [r for r in rows if not issue or r["issue"] == issue]
    return render_template("hrm/core/quality.html", rows=shown[:500], total=len(shown), counts=counts, issue=issue,
                           can_bulk=user_has_permission(user, "hrm_core_manage"), active="hrm_employees")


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
    tab = request.args.get("tab") if request.args.get("tab") in TABS else "personal"
    f = S.employee_file(user, emp_id, lang(user), tab)
    if not f:
        abort(404)
    if f["level"] != "hr" and tab not in TEAM_TABS:
        tab = "personal"                 # the team level reads that tab's fields from the row itself
    tabs = TABS if f["level"] == "hr" else TEAM_TABS
    paths = {r.rule for r in current_app.url_map.iter_rules()}
    linked = {t: (p if any(r.startswith(p) for r in paths) else None) for t, (p, _) in LINKED_TABS.items()}
    tabs = tuple(t for t in tabs if t not in LINKED_TABS or user_has_permission(user, LINKED_TABS[t][1]))
    if tab not in tabs:
        tab = "personal"
    exits, changes = [], []
    conn = get_db()
    try:
        if tab == "history":
            exits = [dict(r) for r in conn.execute("SELECT id, reference, kind, status, lwd FROM hrm_exits WHERE "
                                                   "employee_id=? ORDER BY id DESC", (emp_id,))]
        if tab == "assignments":
            changes = [dict(r) for r in conn.execute("SELECT id, kind, status, effective_date FROM hrm_changes WHERE "
                                                     "employee_id=? ORDER BY id DESC", (emp_id,))]
        can_change = CH.can_request(user, f["emp"], conn)
        doc_types = list(S.doc_types(conn).values()) if tab == "documents" else []
    finally:
        conn.close()
    return render_template("hrm/core/employee.html", f=f, emp=f["emp"], tab=tab, tabs=tabs,
                           panel=wf_panel(user, f["file_instance"]), can_edit=S.can_edit(user) and f["level"] == "hr",
                           exits=exits, changes=changes, can_change=can_change, linked=linked,
                           it_task=S.it_task_for(user, emp_id) if f["emp"]["status"] == "draft" else None,
                           can_link=user_has_permission(user, p0.LINK_PERMS),
                           users=S.link_candidates(request.args.get("uq", "")) if tab == "account" else [],
                           doc_types=doc_types, may_pay=user_has_permission(user, CF.PAY),
                           jx=j_extras(user, emp_id, f["level"], tab),     # lane J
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
    _done(S.add_bank(emp_id, request.form, current_user()), "hrm.core.bank.sent")
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="bank"))


@bp.route("/confirmations")
@login_required
@permission_required(CF.PAY, "hrm_changes_approve")        # the raise limit is confirmed by people who see no pay
def confirmations():
    """Everything that waits for a second person: payment accounts, agreed salaries, pay imports, the raise limit."""
    user = current_user()
    return render_template("hrm/core/confirmations.html", w=CF.waiting(user, lang(user)), me=user.get("username"),
                           can_threshold=CF.may_decide_threshold(user), active="hrm_confirm")


def _confirm_back():
    return redirect(_safe_next(request.form.get("next"), url_for("hrm_core.confirmations")))


@bp.route("/confirmations/bank/<int:rid>", methods=["POST"])
@login_required
@permission_required(CF.PAY, "hrm_sensitive_view")       # the second person, or the one who typed it withdrawing it
def confirm_bank(rid):
    ok = request.form.get("decision") == "confirm"
    _done(CF.decide_bank(rid, ok, current_user()), "hrm.core.cf.done" if ok else "hrm.core.cf.rejected")
    return _confirm_back()


@bp.route("/confirmations/salary/<int:emp_id>", methods=["POST"])
@login_required
@permission_required(CF.PAY)
def confirm_salary(emp_id):
    _done(CF.confirm_salary(emp_id, current_user()), "hrm.core.cf.done")
    return _confirm_back()


@bp.route("/confirmations/threshold/<int:cid>", methods=["POST"])
@login_required
@permission_required(CF.PAY, "hrm_changes_approve")
def confirm_threshold(cid):
    ok = request.form.get("decision") == "confirm"
    _done(CF.decide_threshold(cid, ok, current_user()), "hrm.core.cf.done" if ok else "hrm.core.cf.rejected")
    return _confirm_back()


@bp.route("/readiness")
@login_required
@permission_required("hrm_core_manage", "hrm_admin_manage")
def readiness():
    from app.hrm.core.readiness import items
    user = current_user()
    rows = items(user, lang=lang(user))
    return render_template("hrm/core/readiness.html", rows=rows, active="hrm_readiness")


@bp.route("/employees/<int:emp_id>/rehire", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_rehire(emp_id):
    _done(S.rehire(emp_id, request.form, current_user()), "hrm.core.reh.done")
    return redirect(url_for("hrm_core.employee", emp_id=emp_id))


@bp.route("/employees/<int:emp_id>/docs", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_doc_add(emp_id):
    _done(S.add_doc(emp_id, request.form.get("doc_type"), current_user()))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="documents"))


@bp.route("/employees/<int:emp_id>/custody", methods=["POST"])
@bp.route("/employees/<int:emp_id>/custody/<int:cid>/return", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_custody(emp_id, cid=None):
    u = current_user()
    _done(_px.return_custody(emp_id, cid, request.form, u) if cid else _px.give_custody(emp_id, request.form, u))
    return redirect(url_for("hrm_core.employee", emp_id=emp_id, tab="custody"))


@bp.route("/me/custody/<int:cid>/sign", methods=["POST"])
@login_required
def me_custody_sign(cid):
    _done(_px.sign_custody(cid, current_user()))
    return redirect(url_for("hrm_core.me_profile"))


@bp.route("/settings/documents", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def doc_types():
    if request.method == "POST":
        _done(_px.save_doc_type(request.form, current_user()))
        return redirect(url_for("hrm_core.doc_types"))
    conn = get_db()
    try:
        rows = list(S.doc_types(conn, False).values())
    finally:
        conn.close()
    return render_template("hrm/core/doc_types.html", rows=rows, active="hrm_doc_types")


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
    return render_template("hrm/core/links.html", suggestions=S.unlinked_suggestions(user=user),
                           users=S.link_candidates(request.args.get("q", "").strip()), q=request.args.get("q", ""),
                           active="hrm_links")


@bp.route("/employees/links/confirm", methods=["POST"])
@login_required
@permission_required(*p0.LINK_PERMS)
def links_confirm():
    """The ticked suggestions at once."""
    ok, bad = S.confirm_links(request.form.getlist("pair"), current_user())
    flash("hrm.core.links.done_some" if ok and bad else "hrm.core.links.done" if ok else "hrm.core.links.done_none",
          "success" if ok and not bad else "error")
    return redirect(url_for("hrm_core.links"))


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
    lead = S.reminder_days()
    upto = (S.today() + S.timedelta(days=S.to_int(f["days"]) or lead)).isoformat() if (f["view"] or "expiring") == "expiring" else None
    return render_template("hrm/core/contracts.html", rows=rows, total=total, f=f, lead=lead, upto=upto,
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
_IMPORT_PERMS = S.EDIT_PERMS + (imp.SECOND,)         # payroll opens and applies the batches HR staged


@bp.route("/import", methods=["GET", "POST"])
@login_required
@permission_required(*_IMPORT_PERMS)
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
    return render_template("hrm/core/import.html", batches=imp.batches(user), accept=tabular.ACCEPT,
                           head=imp.TEMPLATE_HEAD, can_upload=S.can_edit(user), amounts=user_has_permission(user, "hrm_pay_amounts_view"),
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
@permission_required(*_IMPORT_PERMS)
def import_batch(bid):
    user = current_user()
    b, rows = imp.batch(bid, user)
    if not b:
        abort(404)
    money = b["with_salary"] or b["with_bank"]
    return render_template("hrm/core/import_batch.html", b=b, rows=rows, money=money, why=imp.may_apply(user, b),
                           others=imp.second_people(b) if money and b["status"] in ("staged", "applying") else [],
                           can_discard=S.can_edit(user), go=request.args.get("go") == "1", active="hrm_import")


@bp.route("/import/<int:bid>/apply", methods=["POST"])
@login_required
@permission_required(*_IMPORT_PERMS)
def import_apply(bid):
    done, err = imp.apply(bid, current_user())
    if err:
        flash(err, "error")
    elif done["left"]:
        return redirect(url_for("hrm_core.import_batch", bid=bid, go=1))      # the page carries on by itself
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
             "letter_salary_amounts",
             # lane J: settlement formula values (BLOCKED with the notice rule) + document-expiry reminders
             "p25_daily_divisor", "p25_rate_base", "doc_expiry_reminder_days", "disability_quota_pct")
_EOS_BANDS = tuple(f"p25_eos_bands_{k_}" for k_ in ("resignation", "termination", "end_of_contract", "retirement", "death"))
RULE_KEYS += _EOS_BANDS + ("p25_employer_notice_days",)      # lane J: one end-of-service scale per exit kind
_P25_FORMULA = ("p25_employer_notice_days", "p25_notice_days", "p25_notice_effective_from", "p25_daily_divisor", "p25_rate_base") + _EOS_BANDS


@bp.route("/settings/lifecycle", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def rules():
    user = current_user()
    if request.method == "POST":
        vals = {k: (request.form.get(k) or "").strip()[:20] for k in RULE_KEYS}
        for k_ in _EOS_BANDS:
            vals[k_] = (request.form.get(k_) or "").strip()[:200]
        bad = [k for k in ("p24_fm_threshold_pct", "p25_notice_days", "contract_reminder_days", "p25_daily_divisor",
                           "doc_expiry_reminder_days", "disability_quota_pct")
               if vals[k] and S.dec(vals[k]) is None]
        # ---- lane J: formula values ----
        from app.hrm.payroll_engine.settlement import parse_bands
        if vals["p25_rate_base"] not in ("", "basic", "gross"):
            bad.append("p25_rate_base")
        bad += [k_ for k_ in _EOS_BANDS if vals[k_] and parse_bands(vals[k_]) is None]
        if vals["p25_daily_divisor"] and (S.dec(vals["p25_daily_divisor"]) or 0) <= 0:
            bad.append("p25_daily_divisor")
        # ---- end lane J ----
        try:
            vals["p25_notice_effective_from"] = S.iso(vals["p25_notice_effective_from"]) or ""
        except S.Err:
            bad.append("p25_notice_effective_from")
        bad += [k_ for k_ in ("p25_notice_days", "p25_employer_notice_days") if vals[k_] and not vals[k_].isdigit()]
        vals["letter_salary_amounts"] = "yes" if vals["letter_salary_amounts"] == "yes" else ""
        if bad:
            flash("hrm.core.err.rules", "error")
            return redirect(url_for("hrm_core.rules"))
        # HR's own limit on what it may approve alone: a change waits for the factory manager or the CEO
        limit = vals.pop("p24_fm_threshold_pct")
        if (S.dec(limit) if limit else None) != (S.dec(wf._settings().get("p24_fm_threshold_pct") or "")):
            from app.hrm.admin import services as AD
            _, err = AD.propose(user, "p24_fm_threshold_pct", limit, None, "changed on the lifecycle rules page")
            flash(err or "hrm.core.rules.threshold_wait", "error" if err else "success")
        # confirming is a named, dated act; any edit of the notice rule / formula puts it back to blocked.
        # lane J: two people — a save that changes them is never a confirmation, and the confirmer
        # (hrm_exit_approve) must not be the person who last edited them.
        st = wf._settings()
        changed = any(vals[k_] != (st.get(k_) or "") for k_ in _P25_FORMULA)
        confirm = request.form.get("confirm") == "1" and vals["p25_notice_days"]
        if confirm and (changed or not user_has_permission(user, "hrm_exit_approve")
                        or (st.get("p25_rules_edited_by") or "") == user.get("username")):
            flash("hrm.core.rules.err_two_person", "error")      # the edit is still saved, BLOCKED
            confirm = False
        vals["p25_rules_edited_by"] = user.get("username") if changed else (st.get("p25_rules_edited_by") or "")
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
            S.audit(conn, user, "hrm_rules_update", "; ".join(f"{k_}: {st.get(k_) or '-'} -> {v or '-'}" for k_, v in vals.items()
                                                              if (st.get(k_) or "") != v) or "no change")
            conn.commit()
        finally:
            conn.close()
        flash("hrm.msg.saved", "success")
        return redirect(url_for("hrm_core.rules"))
    conn = get_db()
    try:
        waiting = CF.threshold_waiting(conn)
    finally:
        conn.close()
    return render_template("hrm/core/rules.html", st=wf._settings(), waiting=waiting, active="hrm_rules")


# HR reports for the shared hub (/reports): declarations only, no DB work at import.
from app.hrm.core import reports as _reports    # noqa: E402,F401


# =============================================================================================
# HR lane J — employee-file extras: photo, family, contacts, qualifications, document expiry,
# HR letters, bulk edit, vCard, positions / headcount. Every POST carries the CSRF token.
# =============================================================================================
from app.hrm.core import letters as _letters          # noqa: E402
from app.hrm.core import org_ext as _org              # noqa: E402
from app.hrm.core import profile_ext as _px           # noqa: E402


def j_extras(user, emp_id, level, tab=None):
    conn = get_db()
    try:
        x = _px.extras(conn, emp_id, level) if tab in (None, "personal", "family", "qualifications") else \
            {"has_photo": bool(_px.photo_ids(conn, [emp_id]))}
        if level == "hr" and tab in (None, "documents"):
            x["doc_expiry"] = {r["id"]: r["expiry_date"] for r in conn.execute(
                "SELECT id, expiry_date FROM hrm_employee_docs WHERE employee_id=?", (emp_id,))}
    finally:
        conn.close()
    x.update(relations=_px.RELATIONS, qual_kinds=_px.QUAL_KINDS, max_contacts=_px.MAX_CONTACTS)
    return x


def _dir_photos(rows):
    conn = get_db()
    try:
        return _px.photo_ids(conn, [r["id"] for r in rows])
    finally:
        conn.close()


def _back_to_file(emp_id, tab):
    nxt = _safe_next(request.form.get("next"), "")
    return redirect(nxt or url_for("hrm_core.employee", emp_id=emp_id, tab=tab))


@bp.route("/employees/<int:emp_id>/photo")
@login_required
def employee_photo(emp_id):
    got = _px.photo(current_user(), emp_id)
    if not got:
        abort(404)
    mime, raw = got
    resp = send_file(io.BytesIO(raw), mimetype=mime, download_name=f"photo-{emp_id}")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp


@bp.route("/employees/<int:emp_id>/photo", methods=["POST"])
@login_required
def employee_photo_save(emp_id):
    u = current_user()
    _done(_px.remove_photo(emp_id, u) if request.form.get("remove") else
          _px.set_photo(emp_id, request.files.get("photo"), u))
    return _back_to_file(emp_id, "personal")


@bp.route("/employees/<int:emp_id>/dependents", methods=["POST"])
@bp.route("/employees/<int:emp_id>/dependents/<int:dep_id>/delete", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_dependent(emp_id, dep_id=None):
    u = current_user()
    _done(_px.delete_dependent(emp_id, dep_id, u) if dep_id else _px.add_dependent(emp_id, request.form, u))
    return _back_to_file(emp_id, "family")


@bp.route("/employees/<int:emp_id>/contacts", methods=["POST"])
@bp.route("/employees/<int:emp_id>/contacts/<int:cid>/delete", methods=["POST"])
@login_required
def employee_contact(emp_id, cid=None):
    u = current_user()
    _done(_px.delete_contact(emp_id, cid, u) if cid else _px.add_contact(emp_id, request.form, u))
    return _back_to_file(emp_id, "family")


@bp.route("/employees/<int:emp_id>/qualifications", methods=["POST"])
@bp.route("/employees/<int:emp_id>/qualifications/<int:qid>/delete", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_qualification(emp_id, qid=None):
    u = current_user()
    _done(_px.delete_qualification(emp_id, qid, u) if qid else _px.add_qualification(emp_id, request.form, u))
    return _back_to_file(emp_id, "qualifications")


@bp.route("/employees/<int:emp_id>/docs/<int:doc_id>/expiry", methods=["POST"])
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_doc_expiry(emp_id, doc_id):
    _done(_px.set_doc_expiry(emp_id, doc_id, request.form.get("expiry_date"), current_user()))
    return _back_to_file(emp_id, "documents")


@bp.route("/documents/expiring")
@login_required
@permission_required("hrm_core_view")
def documents_expiring():
    user = current_user()
    days = max(1, min(request.args.get("days", _px.reminder_days(), type=int) or 30, 365))
    return render_template("hrm/core/expiring.html", rows=_px.expiring(user, days, lang(user)), days=days,
                           active="hrm_doc_expiry")


@bp.route("/employees/<int:emp_id>/letters/<code>.pdf")
@login_required
@permission_required(*S.EDIT_PERMS)
def employee_letter(emp_id, code):
    """HR issues a numbered letter. The salary line shows the gross of the latest locked payroll
    run (else the basic on file) only for HR with hrm_pay_amounts_view."""
    user = current_user()
    if code not in ("employment", "salary"):
        abort(404)
    from app.hrm import contracts as k
    conn = get_db()
    try:
        emp = S.get_employee(conn, emp_id, lang(user))
        if not emp or S.access(user, emp, conn) != "hr" or S.my_employee_id(user, conn) == emp_id \
                or S.status_of(emp) != "active":
            abort(404)
        amount = None
        # the same HR policy (letter_salary_amounts) as the self-service letter, plus amounts access
        if code == "salary" and user_has_permission(user, "hrm_pay_amounts_view"):
            amount = S.salary_letter_amount(conn, emp_id)
        pdf = _letters.issue(conn, code, emp, user, amount)
        if not pdf:
            abort(404)
        conn.commit()
    finally:
        conn.close()
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{code}-{emp["employee_code"]}.pdf"',
        "Cache-Control": "private, no-store"})


@bp.route("/settings/letters", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def letter_templates():
    user = current_user()
    conn = get_db()
    try:
        if request.method == "POST":
            code = request.form.get("code")
            title = (request.form.get("title_ar") or "").strip()[:160]
            body = (request.form.get("body_ar") or "").strip()[:4000]
            if code not in _letters.CODES or not title or not body:
                flash("hrm.core.let.err", "error")
            elif _letters.check_body(body):                       # lane J: only the listed {fields}
                flash(_letters.check_body(body), "error")
            else:
                conn.execute("UPDATE hrm_letter_templates SET title_ar=?, body_ar=?, active=?, updated_by=?, updated_at=? "
                             "WHERE code=?", (title, body, 0 if request.form.get("active") == "0" else 1,
                                              user.get("username"), utcnow(), code))
                S.audit(conn, user, "hrm_letter_template", code)
                conn.commit()
                flash("hrm.msg.saved", "success")
            return redirect(url_for("hrm_core.letter_templates", code=code if code in _letters.CODES else None))
        rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_letter_templates ORDER BY id")]
        log = [dict(r) for r in conn.execute(
            "SELECT l.ref, l.template_code, l.issued_by, l.issued_at, l.with_amount, e.employee_code "
            "FROM hrm_letter_log l JOIN prob_employees e ON e.id=l.employee_id ORDER BY l.id DESC LIMIT 30")]
    finally:
        conn.close()
    want = request.args.get("code")
    sel = next((r for r in rows if r["code"] == want), rows[0] if rows else None)
    return render_template("hrm/core/letters.html", rows=rows, sel=sel, fields=_letters.FIELDS, log=log,
                           active="hrm_letters")


@bp.route("/employees/bulk", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def employees_bulk():
    user = current_user()
    f = dict(_filters(), mgr=request.args.get("mgr", ""))
    results = None
    if request.method == "POST":
        field = request.form.get("field")
        results = _px.bulk_update(request.form.getlist("ids"), field, request.form.get("value_" + str(field), ""), user)
        ok = sum(1 for i, e in results if i and not e)
        flash("hrm.core.bulk.done" if ok else (results[0][1] or "hrm.msg.save_failed"), "success" if ok else "error")
    rows, total, level = S.list_employees(user, dict(f, status=f.get("status") or "active"), lang(user))
    if level != "hr":
        abort(403)
    return render_template("hrm/core/bulk.html", rows=rows, total=total, f=f, opts=S.org_options(lang(user)),
                           fields=_px.BULK_FIELDS, results={i: e for i, e in (results or []) if i},
                           active="hrm_bulk")


@bp.route("/directory/<int:emp_id>.vcf")
@login_required
@permission_required("hrm_data_export")
def directory_vcard(emp_id):
    user = current_user()
    if not user_has_permission(user, _DIR_PERMS):
        abort(403)
    got = _px.vcard(user, emp_id, lang(user))
    if not got:
        abort(404)
    text, code = got
    return Response(text, mimetype="text/vcard",
                    headers={"Content-Disposition": f'attachment; filename="{code}.vcf"', "Cache-Control": "no-store"})


@bp.route("/positions", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_view", "hrm_core_manage")
def positions():
    user = current_user()
    can_manage = user_has_permission(user, "hrm_core_manage")
    if request.method == "POST":
        if not can_manage:
            abort(403)
        _done(_org.save_position(request.form, user, request.form.get("id", type=int)))
        return redirect(url_for("hrm_core.positions"))
    edit = _org.get_position(request.args.get("edit", type=int)) if can_manage and request.args.get("edit") else None
    return render_template("hrm/core/positions.html", d=_org.positions(lang(user)), opts=S.org_options(lang(user)),
                           edit=edit, can_manage=can_manage,
                           can_raise=user_has_permission(user, "hrm_recruit_manage"), active="hrm_positions")
# ---- end lane J ----
