"""
TC Platform — monthly department budgets on the procurement blueprint (owner
2026-12-14): the budget entry grid + Excel template / upload, the two feature
switches, the department budget strip API for the request form, and the CFO
stage's budget-exception decision on a request.

Registered on approvals.bp (imported at the end of app/routes/approvals.py), so
every URL lives under /procurement and every message leaves through the same
translating flash(). The rules live in app/approvals/services.py.
"""
import io
import re

from flask import abort, jsonify, redirect, render_template, request, send_file, url_for

from app.auth import current_user, login_required, permission_required, price_blind, user_can
from app.approvals import services as svc
from app.approvals import xlsx as xlsxgen
from app.routes.approvals import bp, flash, _u, _ip


def _lang():
    return (current_user() or {}).get("lang_pref") or "en"


@bp.app_template_global()
def mb_month(ym, year=True):
    """'2027-01' -> 'January 2027' (year=False: 'January') in the reader's language."""
    return svc.month_label(ym, _lang(), year)


def _mb_view(pr, money, user):
    """The request page's monthly budget data: the strip (amounts for a reader
    who may see this request's money, else the % bar only, nothing for the
    warehouse roles) and, while the request waits for the CFO stage, the
    figures and whether this reader may decide. Never costs the page."""
    try:
        if not user or price_blind(user):
            return None
        st = pr.get("status")
        # Department totals are cross-request money: privileged readers only
        # (money_view without a request), not every signer of this one.
        money = svc.money_view(user)
        month = (pr.get("deferred_to") if st == "deferred" else None) \
            or pr.get("budget_month") or svc._month()
        out = {"status": st, "month": month,
               "strip": svc.budget_strip(pr.get("department"), month,
                                         "full" if money == "full" else "pct")}
        if st == "budget_review":
            now = svc._month()
            can = (svc.can_act(user, "cfo")
                   and pr.get("requester") != user.get("username"))
            out.update(can_decide=can, now=now, next=svc._next_month(now))
            if money == "full" or can:
                conn = svc.get_db()
                try:
                    _v, s, over_by = svc._monthly_verdict(conn, pr, now)
                finally:
                    conn.close()
                if s and s.get("amount") is not None:
                    out["fig"] = {"amount": s["amount"], "spent": s["spent"],
                                  "reserved": s["reserved"],
                                  "value": svc.egp_commitment(pr), "over_by": over_by}
        return out
    except Exception:                                            # noqa: BLE001
        return None


@bp.route("/pr/<int:pr_id>/budget-exception", methods=["POST"])
@login_required
@permission_required("proc_view")
def budget_exception(pr_id):
    """The CFO stage approves going over the monthly budget, or defers the
    request to next month. Authority is checked in the service (can_act 'cfo')."""
    decision = request.form.get("decision", "")
    ok, msg = svc.budget_exception(pr_id, decision, request.form.get("note"), _u(), ip=_ip())
    if ok:
        flash("Exception approved — the approvals continue." if msg == "approved"
              else "Deferred to next month. It comes back by itself on the 1st.", "success")
    else:
        flash({"forbidden": "Only Finance (the CFO stage) can decide a budget exception.",
               "self_approval": "You raised this request, so you cannot decide its budget "
                                "exception.",
               "not_in_review": "This request is not waiting for a budget decision any more.",
               "not_found": "Not found or no longer available.",
               }.get(msg, "That could not be done. Reload the page and try again."), "error")
    return redirect(url_for("approvals.detail", pr_id=pr_id))


@bp.route("/api/dept-budget")
@login_required
@permission_required("proc_create")
def api_dept_budget():
    """The month's budget strip for the request form's department. Amounts for a
    full-money reader, the % bar only for everyone else, {} for the warehouse
    roles and when nothing is to be shown. Never errors."""
    u = _u()
    if price_blind(u):
        return jsonify({})
    try:
        s = svc.budget_strip(request.args.get("department", "").strip()[:120], None,
                             "full" if svc.money_view(u) == "full" else "pct")
    except Exception:                                            # noqa: BLE001
        s = None
    if not s:
        return jsonify({})
    s["label"] = svc.month_label(s["month"], _lang())
    return jsonify(s)


# --------------------------------------------------------------------------
# The budgets page: the monthly grid (+ the old yearly rows, read only)
# --------------------------------------------------------------------------
def _can_edit():
    return not price_blind() and (user_can("proc_admin") or user_can("proc_pay"))


def _year(raw):
    this = int(svc._month()[:4])
    try:
        y = int(str(raw or "").strip())
    except ValueError:
        return this
    return y if this - 5 <= y <= this + 1 else this


def _budgets_page(year=None, changes=None):
    u = _u()
    money_full = svc.money_view(u) == "full"
    can_edit = _can_edit()
    now = svc._month()
    this = int(now[:4])
    year = year or _year(request.args.get("year"))
    years = [this - 1, this] + ([this + 1] if now[5:7] == "12" or year == this + 1 else [])
    grid = svc.month_grid(year, with_spent=money_full) if (money_full or can_edit) else None
    # The old yearly rows ('YYYY'), read only, exactly as the page used to show them.
    rows = [b for b in svc.list_budgets() if len(str(b.get("period") or "")) != 7]
    if money_full:
        for b in rows:
            st = svc.budget_status(b["department"], b["period"])
            b["spent"] = st["spent"] if st else 0
            b["remaining"] = st["remaining"] if st else None
            b["pct"] = st["pct"] if st else 0
    conn = svc.get_db()
    try:
        toggles = {"control": svc.bool_setting(conn, svc.MB_CONTROL),
                   "report": svc.bool_setting(conn, svc.MB_REPORT)}
    finally:
        conn.close()
    return render_template("approvals/budgets.html", active="proc_budgets",
                           budgets=rows, money_full=money_full,
                           can_manage=user_can("proc_admin"), can_edit=can_edit,
                           grid=grid, year=year, years=years, month_now=now,
                           toggles=toggles, changes=changes)


@bp.route("/budgets", methods=["GET"])
@login_required
@permission_required("proc_view")
def budgets():
    return _budgets_page()


def _grid_refusal(code, detail):
    if code == "unknown_dept":
        flash("Nothing was saved. This department is not in the department list: " + str(detail), "error")
    elif code == "bad_amount":
        flash("Nothing was saved. Enter each budget as a number of 0 or more (no commas). Check: "
              + str(detail), "error")
    elif code == "other_year":
        flash("Nothing was saved. This file is for another year: " + str(detail), "error")
    elif code == "no_header":
        flash("Nothing was saved. The file needs a header row that starts with "
              "Department, then the 12 months. Download the template and fill it in.", "error")
    else:
        flash("Nothing was saved. The file could not be read: " + str(detail), "error")


def _saved(year, changes):
    flash("Budgets saved. Changes: %d" % len(changes) if changes
          else "No changes — the budgets are as they were.", "success")
    return _budgets_page(year=year, changes=changes)


@bp.route("/budgets/grid", methods=["POST"])
@login_required
@permission_required("proc_admin", "proc_pay")
def budgets_grid_save():
    if price_blind():
        abort(403)
    f = request.form
    year = _year(f.get("year"))
    cells = {}
    for k, v in f.items():
        m = re.match(r"^c_(\d+)_(\d{1,2})$", k)
        if m and 1 <= int(m.group(2)) <= 12:
            cells[(f.get("d_" + m.group(1), ""), int(m.group(2)))] = v
    if not cells:
        flash("Nothing to save.", "error")
        return redirect(url_for("approvals.budgets", year=year))
    ok, code, detail = svc.save_month_budgets(year, cells, _u(), ip=_ip())
    if not ok:
        _grid_refusal(code, detail)
        return redirect(url_for("approvals.budgets", year=year))
    return _saved(year, detail)


@bp.route("/budgets/template.xlsx")
@login_required
@permission_required("proc_admin", "proc_pay")
def budgets_template():
    if price_blind():
        abort(403)
    year = _year(request.args.get("year"))
    return send_file(io.BytesIO(svc.month_template_xlsx(year)), mimetype=xlsxgen.MIME,
                     as_attachment=True, download_name="budgets-%d.xlsx" % year)


@bp.route("/budgets/upload", methods=["POST"])
@login_required
@permission_required("proc_admin", "proc_pay")
def budgets_upload():
    if price_blind():
        abort(403)
    year = _year(request.form.get("year"))
    file = request.files.get("file")
    if not file or not file.filename:
        flash("Choose a file to import.", "error")
        return redirect(url_for("approvals.budgets", year=year))
    raw = file.read(3 * 1024 * 1024 + 1)
    if len(raw) > 3 * 1024 * 1024:
        flash("Nothing was saved. The file is larger than 3 MB.", "error")
        return redirect(url_for("approvals.budgets", year=year))
    cells, err = svc.parse_month_upload(raw, year)
    if err:
        _grid_refusal(*err)
        return redirect(url_for("approvals.budgets", year=year))
    if not cells:
        flash("Nothing to save.", "error")
        return redirect(url_for("approvals.budgets", year=year))
    ok, code, detail = svc.save_month_budgets(year, cells, _u(), ip=_ip())
    if not ok:
        _grid_refusal(code, detail)
        return redirect(url_for("approvals.budgets", year=year))
    return _saved(year, detail)


@bp.route("/budgets/settings", methods=["POST"])
@login_required
@permission_required("proc_admin")
def budgets_settings():
    key = request.form.get("key", "")
    if key not in (svc.MB_CONTROL, svc.MB_REPORT):
        abort(400)
    ok, _msg = svc.set_setting(key, "1" if request.form.get("value") == "1" else "0",
                               _u(), ip=_ip())
    flash("Setting saved." if ok else "That could not be done. Reload the page and try again.",
          "success" if ok else "error")
    return redirect(url_for("approvals.budgets", year=request.form.get("year") or None))
