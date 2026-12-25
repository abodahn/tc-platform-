"""
TC Platform — Maintenance & Spare Parts (CMMS) blueprint.

Thin controllers over app.maintenance.services. Every page requires auth and
the right maintenance permission; mutating actions enforce finer-grained perms.
"""
import csv
import io
import math
import re

from flask import (Blueprint, render_template, request, redirect, url_for,
                   abort, flash, Response, jsonify, send_file)

from config import Config
from app.db import get_db
from app.timefmt import local, now_local
from app.tabular import read_grid, TableError, ACCEPT, to_number
from app.auth import login_required, current_user, price_blind
from app.security import user_has_permission, system_scope
from app.services import file_view
from app.services.reports import _cell
from app.maintenance import services as svc
from app.maintenance import constants as C
from app.maintenance import ai as ai_engine
from app.maintenance import workflow as wf
from app.maintenance import eng_justification as ejr
from app.maintenance import queues as mq
from app.maintenance import parts_flow as pflow
from app.maintenance import people

bp = Blueprint("maintenance", __name__, url_prefix="/maintenance")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
from flask import flash as _flask_flash                          # noqa: E402
from app.maintenance.messages import (translate as _translate_msg,   # noqa: E402
                                      labels as _translate_labels,
                                      reason as _code_reason)


def _msg(text):
    """`text` in the reader's language. Use it on a TEMPLATE, then format:

        flash(_msg("Could not send this report (%s).") % err)

    Translating before formatting keeps the lookup an exact match on a fixed
    string, instead of a guess at which part of a finished sentence was fixed.
    """
    return _translate_msg(text, _lang())


def _why(code, fallback_template):
    """What a refusal CODE means, in the reader's language.

    Falls back to the template with the code in it when nobody has written a
    sentence for that code yet — an unexplained code on screen is bad, but a
    refusal that names nothing at all is worse, and a new code should be
    visible rather than quietly absorbed.
    """
    said = _code_reason(code, _lang())
    return said or (_msg(fallback_template) % code)


# Refusal codes the services return that have no i18n key app.js could resolve:
# shown as a sentence messages.py translates. "code:detail" fills the %s.
_REFUSALS = {
    "already_decided": "This approval was already decided (maybe a double tap). Nothing was changed.",
    "bad_decision": "Choose Approve, Return or Reject.",
    "bad_test_result": "Nothing was saved. Choose Pass or Fail.",
    "not_found": "This record no longer exists. Refresh the page.",
    "spare_not_found": "This spare part no longer exists.",
    "invalid_qty": "A quantity on this request is not valid.",
    "bad_ticket_id": "That ticket does not exist.",
    "error": "Something went wrong and nothing was saved. Please try again.",
    "bad_number": "Enter a valid number (0 or more).",
    "below_reserved": "Stock cannot go below the %s reserved for approved requests. "
                      "Issue or cancel those requests first.",
    # workflow.set_setting / reset_setting
    "not_a_number": "Enter a valid number.",
    "out_of_range": "That value is outside the allowed range. Nothing was changed.",
    "unknown_setting": "This setting does not exist. Refresh the page.",
}


def _refusal(code):
    """A service refusal code as something a reader understands; i18n keys pass through."""
    head, _, detail = str(code or "").partition(":")
    text = _REFUSALS.get(head)
    if not text:
        return code
    text = _msg(text)
    return text % detail if "%s" in text else text


def _labels(text):
    """The "still needed" field list in the reader's language.

    The service names the blank fields in English because they are its own
    column labels; this is where they become something a reader can act on.
    """
    return _translate_labels(text, _lang())


def flash(message, category="message"):
    """Flash in the reader's own language.

    Fifty of the fifty-one flash() calls here pass an m_* key that app.js
    resolves client-side; those have no entry in the table and pass through
    untouched. This catches the fifteen that were plain English because they
    carry a value a key cannot carry. See app/maintenance/messages.py.
    """
    return _flask_flash(_translate_msg(message, _lang()), category)


def _lang():
    try:
        return (current_user() or {}).get("lang_pref") or "en"
    except Exception:
        return "en"


def _u():
    return current_user()


def _require(perm):
    if not _can(perm):
        abort(403)


def _require_any(*perms):
    if not any(_can(perm) for perm in perms):
        abort(403)


def _can(perm):
    """Role permissions PLUS the extras granted on the user record.

    This used to read has_permission(role, perm), which ignores
    users.extra_perms. The sidebar and Procurement both honour extras, so
    granting somebody maint_admin as an extra permission put the menu item
    in front of them and a 403 behind it — the module looked broken to the
    one person an admin had deliberately given access to.
    """
    return user_has_permission(_u(), perm)


def _db():
    return get_db()


def _one(sql, args=()):
    conn = _db()
    try:
        row = conn.execute(sql, args).fetchone()
    finally:
        conn.close()
    return row


def _all(sql, args=()):
    conn = _db()
    try:
        rows = conn.execute(sql, args).fetchall()
    finally:
        conn.close()
    return rows


# Status -> badge class (reuses platform badge styles)
_BADGE = {
    "submitted": "b-open", "under_review": "b-in_progress", "assigned": "b-info",
    "diagnosis": "b-in_progress", "spare_required": "b-warning", "waiting_stock": "b-warning",
    "waiting_approval": "b-warning", "approved_issue": "b-info", "rejected": "b-critical",
    "parts_issued": "b-info", "repair": "b-in_progress", "testing": "b-info",
    "resolved": "b-live", "closed": "b-done", "cancelled": "b-unknown", "reopened": "b-warning",
    "draft": "b-unknown",
    # request / approval
    "in_stock": "b-live", "out_of_stock": "b-critical", "approved": "b-live",
    "issued": "b-info", "received": "b-done", "pending": "b-warning", "returned": "b-warning",
    # machine
    "running": "b-running", "stopped": "b-down", "under_maintenance": "b-maintenance",
    "waiting_spare": "b-warning", "under_testing": "b-info", "decommissioned": "b-unknown",
    # priority
    "critical": "b-critical", "high": "b-warning", "medium": "b-info", "low": "b-unknown",
    # pm
    "scheduled": "b-info", "due_soon": "b-warning", "overdue": "b-critical",
    "in_progress": "b-in_progress", "completed": "b-done", "missed": "b-critical",
}


from markupsafe import Markup, escape  # noqa: E402


def _humanize(value):
    return str(value).replace("_", " ").title()


@bp.app_template_filter("mtext")
def mtext(value):
    """Plain humanized text (used for <option> fallback text)."""
    if value is None:
        return "—"
    return _humanize(value)


@bp.app_template_filter("mhuman")
def mhuman(value):
    """Translatable enum label: a span the i18n engine localizes via mx.<value>.
    Unknown values fall back to humanized text in any language (see app.js)."""
    if value is None:
        return "—"
    v = escape(str(value))
    # the text escaped too: audit values carry names typed by people and sent by TC Terminal
    return Markup(f'<span data-i18n="mx.{v}">{escape(_humanize(value))}</span>')


@bp.app_template_filter("mbadge")
def mbadge(value):
    return _BADGE.get(value, "b-unknown")


@bp.app_context_processor
def _inject():
    return {"mbadge": lambda v: _BADGE.get(v, "b-unknown"), "C": C, "mcan": _can,
            # kanban board: may a card in status X be dropped on THIS COLUMN?
            # Not "on the column's first status" — mmove_ok(status, col[0]) was
            # what this used, and it disagreed with the move endpoint, which asks
            # whether ANY status in the column is reachable. Measured on a real
            # board: a submitted ticket advertised column 1 only, while the
            # endpoint accepted 0, 1 and 4 — so two legal columns rendered inert
            # and the card could not be dragged to them. Both now call the same
            # _board_target, so the board and the endpoint cannot drift again.
            "mmove_ok": svc.can_transition,
            "mboard_ok": lambda status, statuses: bool(_board_target(status, statuses))}


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------
@bp.route("/")
@login_required
def dashboard():
    _require("maint_view")
    conn = _db()
    try:
        svc.sync_stock_alerts(conn)  # refresh low/out-of-stock alerts on the bell
        svc.sync_sla_breaches(conn)  # flag tickets past their resolution SLA

        def c(sql, a=()):
            return conn.execute(sql, a).fetchone()["c"]
        from datetime import timezone
        # the 1st at 00:00 company time, as the UTC instant the rows are stored in
        month_start = (now_local().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                       .astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        kpis = {
            # every work tile counts exactly what its link lists (is_active + queues.ticket_where)
            "open_tickets": c("SELECT COUNT(*) c FROM mnt_tickets WHERE is_active=1 AND status NOT IN ('closed','cancelled','rejected')"),
            "critical": c("SELECT COUNT(*) c FROM mnt_tickets WHERE is_active=1 AND priority='critical' "
                          "AND status NOT IN ('closed','cancelled','rejected')"),
            "unassigned": c("SELECT COUNT(*) c FROM mnt_tickets WHERE is_active=1 AND COALESCE(assigned_to,'')='' "
                            "AND status NOT IN ('closed','cancelled','rejected')"),
            "to_close": c("SELECT COUNT(*) c FROM mnt_tickets WHERE is_active=1 AND status='resolved'"),
            "overdue": c("SELECT COUNT(*) c FROM mnt_tickets WHERE " + mq.ticket_where({"f": "overdue"}, _u())[0],
                         mq.ticket_where({"f": "overdue"}, _u())[1]),
            "machines_stopped": c("SELECT COUNT(*) c FROM mnt_machines WHERE status='stopped'"),
            "under_maint": c("SELECT COUNT(*) c FROM mnt_machines WHERE status='under_maintenance'"),
            "waiting_spare": c("SELECT COUNT(*) c FROM mnt_tickets WHERE is_active=1 AND status IN (%s)"
                               % ",".join("?" * len(mq.PARTS)), mq.PARTS),
            "pending_appr": c("SELECT COUNT(*) c FROM mnt_approvals WHERE status='pending'"),
            "low_stock": c("SELECT COUNT(*) c FROM mnt_spare_parts WHERE stock_qty <= reorder_level AND stock_qty > 0"),
            "out_stock": c("SELECT COUNT(*) c FROM mnt_spare_parts WHERE stock_qty <= 0"),
            "pm_overdue": c("SELECT COUNT(*) c FROM mnt_pm_plans WHERE active=1 AND next_due < ?",
                            (now_local().date().isoformat(),)),
            # "this month" = since the 1st (company time); these used to sum ALL time under a monthly label.
            # Only tickets that stopped production: the machine meter counts the same (close_ticket).
            "downtime_month": c("SELECT COALESCE(SUM(total_downtime_min),0) c FROM mnt_tickets "
                                "WHERE status='closed' AND production_stopped=1 AND closed_at >= ?", (month_start,)),
            "cost_month": c("SELECT COALESCE(SUM(cost),0) c FROM mnt_tickets "
                            "WHERE COALESCE(closed_at, created_at) >= ?", (month_start,)),
        }
        repair_times = [svc.repair_minutes(row) for row in conn.execute(
            "SELECT repair_started_at,repair_done_at,total_downtime_min "
            "FROM mnt_tickets WHERE status='closed'").fetchall()]
        repair_times = [minutes for minutes in repair_times if minutes and minutes > 0]
        kpis["mttr"] = round(sum(repair_times) / len(repair_times)) if repair_times else 0
        sla = conn.execute(
            "SELECT COUNT(*) total, SUM(CASE WHEN COALESCE(testing_done_at,closed_at) "
            "<= resolution_due THEN 1 ELSE 0 END) met FROM mnt_tickets "
            "WHERE status='closed' AND closed_at >= ? AND resolution_due IS NOT NULL",
            (month_start,)).fetchone()
        kpis["sla"] = round(100 * sla["met"] / sla["total"]) if sla["total"] else None

        by_status = conn.execute("SELECT status, COUNT(*) c FROM mnt_tickets GROUP BY status ORDER BY c DESC").fetchall()
        by_priority = conn.execute("SELECT priority, COUNT(*) c FROM mnt_tickets GROUP BY priority").fetchall()
        downtime_machine = conn.execute(
            "SELECT machine_code, SUM(total_downtime_min) d FROM mnt_tickets WHERE total_downtime_min>0 "
            "AND production_stopped=1 "
            "GROUP BY machine_code ORDER BY d DESC LIMIT 6").fetchall()
        machines_raw = conn.execute("SELECT * FROM mnt_machines ORDER BY status, code").fetchall()
        health = svc.machine_health_bulk(conn, machines_raw)   # TWO queries, not 2N
        machines = []
        for mm in machines_raw:
            sc_, band = health.get(mm["id"], (100, "good"))
            d = dict(mm); d["health"] = sc_; d["health_band"] = band
            machines.append(d)
        machines.sort(key=lambda x: x["health"])  # worst first
        # The page shows the worst offenders; sending 5,000 rows to a browser is
        # its own kind of unusable.
        machines = machines[:120]
        recent = conn.execute(
            "SELECT * FROM mnt_tickets WHERE is_active=1 ORDER BY id DESC LIMIT 8").fetchall()
        low = conn.execute("SELECT * FROM mnt_spare_parts WHERE stock_qty <= reorder_level ORDER BY stock_qty LIMIT 6").fetchall()
        # COUNT only — so score just the machines that could possibly be high
        # risk. Ranking all 5,108 here cost 10,216 queries for one KPI tile,
        # which on external PostgreSQL is what 502'd every authenticated page.
        kpis["ai_at_risk"] = sum(1 for r in ai_engine.risk_ranking(conn, candidates_only=True)
                                 if r["band"] == "high")
        workload = mq.workload(conn)
        from app.maintenance import preorders as _po
        _po.weekly_bell(conn)   # one bell per week at most; throttled, never raises
    finally:
        conn.close()
    return render_template("maintenance/dashboard.html", kpis=kpis, by_status=by_status,
                           by_priority=by_priority, downtime_machine=downtime_machine,
                           machines=machines, recent=recent, low=low, workload=workload,
                           active="maint_dashboard")


# --------------------------------------------------------------------------
# Tickets
# --------------------------------------------------------------------------
@bp.route("/ai/triage")
@login_required
def ai_triage():
    """Offline AI triage: suggest priority/severity/tags from the description.
    GET (read-only, no state change) so it needs no CSRF token."""
    _require("maint_ticket_create")
    desc = request.args.get("desc", "")
    crit = "medium"
    mid = request.args.get("machine_id")
    if mid:
        m = _one("SELECT criticality FROM mnt_machines WHERE id=?", (mid,))
        if m:
            crit = m["criticality"]
    result = ai_engine.triage(desc, crit, request.args.get("stopped") == "1",
                              request.args.get("safety") == "1")
    return jsonify(result)


@bp.route("/ai")
@login_required
def ai_insights():
    """Offline AI / predictive maintenance — runs fully on-premise."""
    _require("maint_view")
    conn = _db()
    try:
        risks = ai_engine.risk_ranking(conn)
        reorder = ai_engine.reorder_recommendations(conn)
        repeated = ai_engine.repeated_failures(conn)
        anomalies = ai_engine.downtime_anomalies(conn)
        pm_opt = ai_engine.pm_optimizer(conn)
        sla = [t for t in ai_engine.open_tickets_sla(conn) if t["risk"] >= 50]
    finally:
        conn.close()
    high = [r for r in risks if r["band"] == "high"]
    # Render the ranked TOP of the list, not all of it. risk_ranking scores the
    # whole fleet (5,108 machines), and putting every row in the table produced a
    # 3.8 MB HTML page — the queries were fixed but the page was still enormous,
    # which is what made moving between screens feel slow. The KPI keeps counting
    # the full fleet from `analyzed`, so no number on the page changes; only the
    # tail of a table nobody scrolls to is left out, and the page says so.
    AI_TABLE_CAP = 150
    return render_template("maintenance/ai.html", risks=risks[:AI_TABLE_CAP],
                           analyzed=len(risks), shown=min(len(risks), AI_TABLE_CAP),
                           reorder=reorder, repeated=repeated, anomalies=anomalies,
                           pm_opt=pm_opt, sla=sla, high=high, active="maint_ai")


@bp.route("/floor")
@login_required
def floor():
    """Phone-first 'My Work' screen for technicians/operators on the factory floor."""
    _require("maint_view")
    u = _u()
    me = mq.me(u)
    now = mq.now_utc()
    conn = _db()
    try:
        mine = mq.decorate(conn.execute(
            "SELECT * FROM mnt_tickets WHERE is_active=1 AND assigned_to IN (?,?) "
            "AND status NOT IN ('closed','cancelled','rejected') ORDER BY "
            "CASE priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, id DESC",
            me).fetchall(), now)
        # line leaders: what I reported and where it stands
        reported = mq.decorate(conn.execute(
            "SELECT * FROM mnt_tickets WHERE is_active=1 AND (requester_user_id=? OR requester IN (?,?)) "
            "AND status NOT IN ('closed','cancelled','rejected') ORDER BY id DESC LIMIT 12",
            (u.get("id") or -1, *me)).fetchall(), now)
        open_tickets = mq.decorate(conn.execute(
            "SELECT * FROM mnt_tickets WHERE is_active=1 AND status NOT IN ('closed','cancelled','rejected') "
            "ORDER BY id DESC LIMIT 12").fetchall(), now)
    finally:
        conn.close()
    # testing / resolved: the technician's part is done, the next step is someone else's
    return render_template("maintenance/floor.html",
                           mine=[t for t in mine if t["status"] not in mq.WAITING_OTHERS],
                           mine_waiting=[t for t in mine if t["status"] in mq.WAITING_OTHERS],
                           reported=reported, open_tickets=open_tickets, active="maint_floor")


@bp.route("/easy")
@login_required
def easy_report():
    """Picture-only 'Easy Report' for low-literacy floor workers (no reading/typing).
    Posts to the normal ticket_new endpoint, so it creates a standard ticket."""
    _require("maint_ticket_create")
    # The fleet is thousands of machines: never all of them as cards. ?q= searches code /
    # name / line / area; with no search the worker's own recently reported machines come
    # first (latest report first), then the rest by code, EASY_CAP cards in all. ?machine=<id> (or code) skips step 1.
    cols = "SELECT id,code,name,type,area,line_no FROM mnt_machines WHERE is_active=1"
    q = (request.args.get("q") or "").strip()[:60]
    pre_key = (request.args.get("machine") or "").strip()[:60]
    pre = _one(cols + " AND (CAST(id AS TEXT)=? OR UPPER(code)=UPPER(?))", (pre_key, pre_key)) if pre_key else None
    if q:
        like = "%" + q.lower() + "%"
        machines = _all(cols + " AND (LOWER(code) LIKE ? OR LOWER(name) LIKE ? OR LOWER(COALESCE(line_no,'')) "
                        "LIKE ? OR LOWER(COALESCE(area,'')) LIKE ?) ORDER BY code LIMIT ?",
                        (like, like, like, like, EASY_CAP))
    else:
        uid = (_u() or {}).get("id") or 0
        mine = _all("SELECT m.id,m.code,m.name,m.type,m.area,m.line_no FROM mnt_machines m JOIN "
                    "(SELECT machine_id, MAX(id) mx FROM mnt_tickets WHERE requester_user_id=? "
                    "AND machine_id IS NOT NULL GROUP BY machine_id) r ON r.machine_id=m.id "
                    "WHERE m.is_active=1 ORDER BY r.mx DESC LIMIT 12", (uid,))
        seen = {m["id"] for m in mine}
        machines = list(mine) + [m for m in _all(cols + " ORDER BY code LIMIT ?", (EASY_CAP,))
                                 if m["id"] not in seen][:EASY_CAP - len(mine)]
    if pre and all(m["id"] != pre["id"] for m in machines):
        machines = [pre] + list(machines)
    return render_template("maintenance/easy_report.html", machines=machines, q=q,
                           pre=pre["id"] if pre else None, active="maint_floor")


EASY_CAP = 48


def _shift_now():
    """The shift letter on the clock now (settings: shift_starts)."""
    from app.maintenance import machine_screen as ms
    conn = _db()
    try:
        return ms.current_shift(conn)
    finally:
        conn.close()


@bp.route("/scan")
@login_required
def scan():
    """QR scan -> the machine screen (/maintenance/m/<code>) of the scanned machine.
    ?code=<machine code or qr token> resolves via manual entry / fallback."""
    _require("maint_view")
    code = (request.args.get("code") or "").strip()
    if code:
        # typed by hand on a phone: the case is whatever the keyboard gave
        m = _one("SELECT code FROM mnt_machines WHERE (UPPER(code)=UPPER(?) OR qr_token=?) AND is_active=1",
                 (code, code))
        if m:
            return redirect(url_for("maintenance.machine_screen", key=m["code"]))
        flash("m_machine_not_found", "error")
    return render_template("maintenance/scan.html", active="maint_floor")


@bp.route("/tickets")
@login_required
def tickets():
    _require("maint_view")
    a = request.args
    pg = a.get("page") or ""
    page = max(1, int(pg)) if pg.isdecimal() and len(pg) < 7 else 1
    now = mq.now_utc()
    where, args = mq.ticket_where(a, _u(), now)
    conn = _db()
    try:
        total = conn.execute("SELECT COUNT(*) c FROM mnt_tickets WHERE " + where, args).fetchone()["c"]
        rows = conn.execute("SELECT * FROM mnt_tickets WHERE " + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                            (*args, mq.PAGE, (page - 1) * mq.PAGE)).fetchall()
        techs = mq.people.technicians(conn)
        lines = [r["line_no"] for r in conn.execute(
            "SELECT DISTINCT line_no FROM mnt_tickets WHERE is_active=1 AND COALESCE(line_no,'')<>'' "
            "ORDER BY line_no").fetchall()]
    finally:
        conn.close()
    pages = max(1, -(-total // mq.PAGE))
    # only our own filter names go back into url_for (never _external/_scheme/_anchor)
    keep = {k: a[k] for k in ("q", "status", "priority", "f", "tech", "line", "closed", "view") if a.get(k)}
    return render_template("maintenance/tickets.html", tickets=mq.decorate(rows, now), total=total,
                           page=page, pages=pages, keep=keep, techs=techs, lines=lines,
                           status=a.get("status", ""), priority=a.get("priority", ""),
                           f=a.get("f", ""), view=a.get("view", ""), active="maint_tickets")


@bp.route("/tickets/new", methods=["GET", "POST"])
@login_required
def ticket_new():
    _require("maint_ticket_create")
    # Set when the duplicate guard refuses, so the form can come back with
    # what was typed, name the ticket that is already open, and offer the
    # override. Before this the refusal pointed at a checkbox that existed
    # in the service and on no screen, and threw the typing away as well.
    dup = None
    if request.method == "POST":
        f = request.form
        if not (f.get("description") or "").strip():
            flash("m_desc_required", "error")
        else:
            machine = None
            if f.get("machine_id"):
                machine = _one("SELECT code,department,area,line_no FROM mnt_machines WHERE id=?", (f.get("machine_id"),))
            data = {
                "requester": f.get("requester"), "department": f.get("department") or (machine["department"] if machine else None),
                "area": f.get("area") or (machine["area"] if machine else None),
                "line_no": f.get("line_no") or (machine["line_no"] if machine else None),
                "machine_id": f.get("machine_id") or None,
                "machine_code": (machine["code"] if machine else f.get("machine_code")),
                "issue_category": f.get("issue_category"), "description": f.get("description"),
                "priority": f.get("priority", "medium"), "severity": f.get("severity", "moderate"),
                "safety_impact": f.get("safety_impact") == "on",
                "production_stopped": f.get("production_stopped") == "on",
                "est_downtime_min": f.get("est_downtime_min"), "shift": f.get("shift"),
                "remarks": f.get("remarks"),
            }
            data["allow_duplicate"] = f.get("allow_duplicate") == "on"
            tid, err = svc.create_ticket(data, _u(), request.remote_addr)
            if err and err.startswith("duplicate_open:"):
                dup_no = err.split(":", 1)[1]
                open_t = _one("SELECT id FROM mnt_tickets WHERE ticket_no=?", (dup_no,))
                dup = {"no": dup_no, "id": open_t["id"] if open_t else None}
                # The Easy Report posts by fetch() and reads any 200 as "sent".
                # Re-rendering the form would show a floor worker who cannot
                # read the flash a green tick for a ticket that was never
                # created, so that path gets a status code it can act on.
                if (f.get("source") or "") == "easy":
                    # a second worker on a machine already reported: the note and the
                    # photo / voice go on the open ticket (and ring the technician)
                    added = False
                    if dup["id"]:
                        from app.maintenance import machine_screen as ms
                        files = [x for x in request.files.getlist("photos") if x and x.filename]
                        ms.tell_again_signed(dup["id"], _u(), f.get("description"), files)
                        added = True
                    return jsonify({"error": "duplicate_open",
                                    "ticket_no": dup_no,
                                    "ticket_id": dup["id"], "added": added}), 409
                flash(_msg("This machine already has an open ticket (%s). Tick "
                           "'create anyway' if this is a separate fault.")
                      % dup_no, "error")
            elif err == "machine_decommissioned":
                if (f.get("source") or "") == "easy":   # fetch() caller: a status, not a page
                    return jsonify({"error": err}), 422   # 409 means "duplicate" there
                flash("mf.err_machine_decommissioned", "error")
            elif err:
                flash("m_desc_required", "error")
            else:
                svc.save_attachments(request.files.getlist("photos"), "ticket", tid, "issue", _u())
                flash("m_ticket_created", "success")
                if (f.get("source") or "") == "easy":
                    # the tile the worker tapped is a seeded fault code (sew_needle...): keep it,
                    # so Easy Report faults count in the fault insights like the QR ones
                    code = (f.get("fault_code") or "").strip()[:40]
                    if code:
                        conn = _db()
                        try:
                            conn.execute("UPDATE mnt_tickets SET fault_code_id=(SELECT id FROM mnt_fault_codes "
                                         "WHERE code=? AND kind='symptom' AND is_active=1) WHERE id=?",
                                         (code, tid))
                            conn.commit()
                        finally:
                            conn.close()
                    # Same reason as the 409: this caller reads a status, not
                    # a page. A redirect answers 200 whether it lands on the
                    # ticket or on /login after a session expiry, and only one
                    # of those created anything. 201 with the number is a fact
                    # the screen can check before it shows a green tick.
                    row = _one("SELECT ticket_no FROM mnt_tickets WHERE id=?", (tid,))
                    return jsonify({"ticket_no": row["ticket_no"] if row else None,
                                    "ticket_id": tid}), 201
                return redirect(url_for("maintenance.ticket_detail", tid=tid))
    # The fleet is thousands of machines. The picker searches server-side
    # (/api/lookup/machines); only a first page goes into the HTML — as the
    # offline fallback, plus whatever ?machine= asked for so it shows selected.
    prefill = request.args.get("machine", "")
    if request.method == "POST":
        # come back on the machine that was chosen, not the one in the URL
        prefill = request.form.get("machine_id") or prefill
    live = "is_active=1" + svc.NOT_DECOM   # an archived / decommissioned machine takes no new ticket
    machines = list(_all("SELECT id,code,name,department,area,line_no FROM mnt_machines "
                         "WHERE " + live + " ORDER BY code LIMIT 25"))
    if prefill.isdigit() and not any(str(m["id"]) == prefill for m in machines):
        machines = list(_all("SELECT id,code,name,department,area,line_no FROM mnt_machines "
                             "WHERE id=? AND " + live, (int(prefill),))) + machines
    return render_template("maintenance/ticket_new.html", machines=machines, prefill=prefill,
                           form=(request.form if request.method == "POST" else {}),
                           dup=dup, shift_now=_shift_now(), active="maint_new")


@bp.route("/tickets/<int:tid>")
@login_required
def ticket_detail(tid):
    _require("maint_view")
    t = _one("SELECT * FROM mnt_tickets WHERE id=?", (tid,))
    if not t:
        abort(404)
    conn = _db()
    try:
        diag = conn.execute("SELECT * FROM mnt_diagnosis WHERE ticket_id=? ORDER BY id DESC", (tid,)).fetchall()
        comments = conn.execute("SELECT * FROM mnt_comments WHERE ticket_id=? ORDER BY id", (tid,)).fetchall()
        # the timeline is audit trail: the super admin's alone (owner, 2026-11-29)
        audit = conn.execute("SELECT * FROM mnt_audit WHERE entity_type='ticket' AND entity_id=? ORDER BY id",
                             (tid,)).fetchall() if (_u() or {}).get("role") == "super_admin" else []
        # ...but why the last test failed stays on the ticket for everyone: it is
        # written nowhere else. The newest test verdict decides whether it still applies.
        last_test = conn.execute(
            "SELECT action, comment, username, created_at FROM mnt_audit WHERE entity_type='ticket' "
            "AND entity_id=? AND action IN ('test_failed','test_record') ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        test_failed = (last_test if last_test and last_test["action"] == "test_failed"
                       and t["status"] in ("repair", "testing") else None)
        reqs = conn.execute("SELECT * FROM mnt_requests WHERE ticket_id=? ORDER BY id DESC", (tid,)).fetchall()
        issued_parts = conn.execute(
            "SELECT s.id spare_id,s.code,s.name,-SUM(m.qty) qty FROM mnt_stock_movements m "
            "JOIN mnt_spare_parts s ON s.id=m.spare_id WHERE m.ticket_id=? AND m.type IN ('issue','return') "
            "GROUP BY s.id,s.code,s.name HAVING -SUM(m.qty)>0 ORDER BY s.code", (tid,)).fetchall()
        req_items, approvals = {}, {}
        for r in reqs:
            req_items[r["id"]] = conn.execute("SELECT * FROM mnt_request_items WHERE request_id=?", (r["id"],)).fetchall()
            approvals[r["id"]] = conn.execute("SELECT * FROM mnt_approvals WHERE request_id=? ORDER BY level", (r["id"],)).fetchall()
        machine = conn.execute("SELECT * FROM mnt_machines WHERE id=?", (t["machine_id"],)).fetchone() if t["machine_id"] else None
        # the first few parts only; the rest come from /api/lookup/spares as the user types
        # (rendering the whole catalogue 4x made this page ~700 KB on a phone)
        keep = sorted({it["spare_id"] for items in req_items.values() for it in items if it["spare_id"]})
        avail = "COALESCE(stock_qty,0)-COALESCE(reserved_qty,0) AS avail"   # what can still be promised
        spares = conn.execute("SELECT id,code,name,uom," + avail + " FROM mnt_spare_parts WHERE is_active=1 "
                              "ORDER BY code LIMIT 25").fetchall()
        keep = [k for k in keep if k not in {s_["id"] for s_ in spares}]
        if keep:   # parts already on a returned request stay selectable for the resubmit
            spares += conn.execute("SELECT id,code,name,uom," + avail + " FROM mnt_spare_parts WHERE id IN (%s)"
                                   % ",".join("?" * len(keep)), tuple(keep)).fetchall()
        attachments = conn.execute(
            "SELECT * FROM mnt_attachments WHERE entity_type='ticket' AND entity_id=? ORDER BY id", (tid,)).fetchall()
        rc_suggest = ai_engine.suggest_root_cause(conn, t["machine_id"], t["issue_category"]) if t["machine_id"] else None
        techs = _tech_options(conn)
        tech_names = {o["value"] for o in techs}
        # the AI ranking is only a hint, and only for people who really are technicians
        tech_rec = [r for r in ai_engine.recommend_technician(conn, t["issue_category"]) if r["name"] in tech_names]
        life = _lifecycle(conn, t)
        mttr = ai_engine.estimate_repair_time(conn, t["machine_id"], t["issue_category"])
        sla_risk = ai_engine.ticket_sla_risk(conn, t)
        # cross-module mesh: purchase requests raised from THIS ticket
        try:
            proc_prs = conn.execute(
                "SELECT id, pr_no, status, total, currency, po_no FROM pr_requests "
                "WHERE source_module='maintenance' AND source_ref=? AND is_active=1 "
                "ORDER BY id DESC", (f"ticket:{tid}",)).fetchall()
        except Exception:
            proc_prs = []
    finally:
        conn.close()
    return render_template("maintenance/ticket_detail.html", t=t, diag=diag, comments=comments,
                           audit=audit, reqs=reqs, req_items=req_items, approvals=approvals,
                           machine=machine, spares=spares, attachments=attachments,
                           rc_suggest=rc_suggest, tech_rec=tech_rec, mttr=mttr, sla_risk=sla_risk,
                           proc_prs=proc_prs, issued_parts=issued_parts, can_test=_may_test(t),
                           test_failed=test_failed, techs=techs, life=life, active="maint_tickets",
                           **life["ctx"])


# ---- ticket lifecycle: who may act, and from which status --------------------
# Each classic action names the statuses it may start from. A stale phone tab, the
# Back button or a double tap posts an old form; refusing it here keeps a closed
# ticket closed (the services stay permissive: the machine screen and TC Terminal
# call them from other states).
DIAG_FROM = ("assigned", "diagnosis", "reopened")
REJECT_FROM = ("submitted", "under_review", "reopened")
PARTS_FROM = ("spare_required", "repair")


def _ticket_or_404(tid):
    t = _one("SELECT * FROM mnt_tickets WHERE id=?", (tid,))
    if not t:
        abort(404)
    return t


def _back(tid):
    return redirect(url_for("maintenance.ticket_detail", tid=tid))


def _stale(t, statuses):
    """None when the ticket is still in one of `statuses`; else a 'the job moved on' redirect."""
    if t["status"] in statuses:
        return None
    flash("mt2a.wrong_status", "error")
    return _back(t["id"])


def _me_names():
    u = _u() or {}
    return {n for n in ((u.get("full_name") or "").strip(), u.get("username")) if n}


def _is_requester(t):
    u = _u() or {}
    return bool(t["requester_user_id"]) and t["requester_user_id"] == u.get("id")


def _tech_options(conn):
    """Assign select: real technicians only (by permission). The stored value is the full
    name, or the username when two technicians share a full name (else nobody is notified)."""
    from app.maintenance import people
    techs = people.technicians(conn)
    counts = {}
    for p in techs:
        counts[p["name"]] = counts.get(p["name"], 0) + 1
    load = {r["a"]: r["n"] for r in conn.execute(
        "SELECT assigned_to a, COUNT(*) n FROM mnt_tickets WHERE is_active=1 AND status IN (%s) "
        "GROUP BY assigned_to" % ",".join("?" * len(svc.OPEN_TICKET_STATUSES)),
        svc.OPEN_TICKET_STATUSES).fetchall()}
    out = []
    for p in techs:
        value = p["name"] if counts[p["name"]] == 1 else p["username"]
        out.append({"value": value, "label": p["name"] if value == p["name"] else
                    "%s (%s)" % (p["name"], p["username"]),
                    "load": load.get(value, 0), "username": p["username"]})
    return out


def _is_fixer(t, u):
    """Did this user do (or own) the repair? The person who fixed it does not test it."""
    if (t["assigned_to"] or "").strip() in _me_names():
        return True
    conn = _db()
    try:
        return bool(conn.execute("SELECT 1 FROM mnt_labour WHERE ticket_id=? AND user_id=? LIMIT 1",
                                 (t["id"], u.get("id"))).fetchone()
                    or conn.execute("SELECT 1 FROM mnt_audit WHERE entity_type='ticket' AND entity_id=? "
                                    "AND action='repair_complete' AND username=? LIMIT 1",
                                    (t["id"], u.get("username"))).fetchone())
    finally:
        conn.close()


def _may_test(t):
    """Who may try the machine after a repair -- ONE rule for the ticket page, the machine
    screen and its hand-back: the requester; or a tester (technician / manager / production
    supervisor) who is not the one who fixed it. Managers and supervisors always may."""
    u = _u() or {}
    if not t:
        return False
    if _can("maint_manage") or u.get("role") == "production_supervisor":
        return True
    if _can_test() and _is_fixer(t, u):   # a technician who reported AND fixed it still may not
        return False
    return _is_requester(t) or _can_test()


def _reopen_window_ok(conn, t):
    """The requester may say 'it broke again' within reopen_window_days of the repair."""
    try:
        days = float(svc._setting(conn, "reopen_window_days", "7"))
    except (TypeError, ValueError):
        days = 7.0
    since = svc._parse_dt(t["closed_at"] or t["testing_done_at"] or t["repair_done_at"])
    if not since:
        return False
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None) - since <= timedelta(days=days)


def _lifecycle(conn, t):
    """What the ticket page needs to say what happens next, who must act, and the step history."""
    from app.maintenance import people
    from app.maintenance import machine_screen as ms
    u = _u() or {}
    st = t["status"]
    tech = (t["assigned_to"] or "").strip()

    def names(rows):
        return [{"name": r["name"], "username": r["username"]} for r in rows]

    def person(name):
        if not name:
            return []
        un = svc._usernames_for(conn, [name])
        return [{"name": name, "username": un[0] if un else ""}]

    managers = names(people.managers(conn))
    if st in ("draft", "submitted", "under_review", "reopened") or (st == "assigned" and not tech):
        key, en, who = "mt2a.next_assign", "A maintenance manager must give this job to a technician.", managers
    elif st in ("assigned", "diagnosis"):
        key, en, who = "mt2a.next_start", "The technician must go to the machine, start the work and find the fault.", person(tech)
    elif st == "spare_required":
        key, en, who = "mt2a.next_parts", "The technician must ask for the spare part, or start the repair without it.", person(tech)
    elif st == "waiting_approval":
        rung = conn.execute(
            "SELECT a.approver_role FROM mnt_approvals a JOIN mnt_requests r ON r.id=a.request_id "
            "WHERE r.ticket_id=? AND a.status='pending' ORDER BY a.level LIMIT 1", (t["id"],)).fetchone()
        who = [{"name": (r["full_name"] or r["username"]), "username": r["username"]} for r in conn.execute(
            "SELECT username, full_name FROM users WHERE is_active=1 AND role=? ORDER BY username",
            (rung["approver_role"],)).fetchall()] if rung else managers
        key, en = "mt2a.next_approval", "The spare part request is waiting for approval."
    elif st == "waiting_stock":
        key, en, who = "mt2a.next_stock", "The part is not in the store; it is being bought. Waiting for it to arrive.", \
            names(people.holders(conn, "maint_store", fallback_admins=True))
    elif st == "approved_issue":
        key, en, who = "mt2a.next_issue", "The store must hand the parts to the technician.", \
            names(people.holders(conn, "maint_store", fallback_admins=True))
    elif st == "parts_issued":
        key, en, who = "mt2a.next_receive", "The technician must confirm he received the parts (button on the parts request on this page).", person(tech)
    elif st == "repair":
        key, en, who = "mt2a.next_repair", "The technician is repairing. When finished he presses Complete repair.", person(tech)
    elif st == "testing":
        key, en = "mt2a.next_test", "Try the machine: the person who reported it, a supervisor or a manager says if it works."
        who = [{"name": t["requester"] or "", "username": ""}] if t["requester"] else []
        if t["requester_user_id"]:
            r = conn.execute("SELECT username FROM users WHERE id=?", (t["requester_user_id"],)).fetchone()
            if r and who:
                who[0]["username"] = r["username"]
    elif st == "resolved":
        key, en, who = "mt2a.next_close", "Repaired and tested. A maintenance manager must close the ticket.", managers
    elif st == "closed":
        key, en, who = "mt2a.next_closed", "Done. The ticket is closed.", []
    elif st == "cancelled":
        key, en, who = "mt2a.next_cancelled", "This report was cancelled.", []
    elif st == "rejected":
        key, en, who = "mt2a.next_rejected", "This report was refused.", []
    else:
        key, en, who = "m.view_only", "", []
    mine = bool(u.get("username")) and any(w["username"] == u.get("username") for w in who)
    if st == "testing" and _may_test(t):
        mine = True
    more = max(0, len(who) - 3)

    last = {r["action"]: r for r in conn.execute(
        "SELECT action, comment, old_value, new_value, username, created_at FROM mnt_audit "
        "WHERE entity_type='ticket' AND entity_id=? AND action IN "
        "('ticket_cancel','ticket_reopen','ticket_assign','ticket_reassign') ORDER BY id", (t["id"],)).fetchall()}
    steps = [(k, t[c]) for k, c in (
        ("mt2a.st_reported", "created_at"), ("mt2a.st_assigned", "assigned_at"),
        ("mt2a.st_diagnosis", "diag_done_at"), ("mt2a.st_approval", "approval_started_at"),
        ("mt2a.st_approved", "approval_done_at"), ("mt2a.st_issued", "issued_at"),
        ("mt2a.st_repair", "repair_started_at"), ("mt2a.st_repaired", "repair_done_at"),
        ("mt2a.st_tested", "testing_done_at"), ("mt2a.st_closed", "closed_at"),
        ("mt2a.st_reopened", "reopened_at")) if t[c]]
    if "ticket_cancel" in last:
        steps.append(("mt2a.st_cancelled", last["ticket_cancel"]["created_at"]))
    steps.sort(key=lambda x: x[1] or "")
    now = svc._now()
    end = t["closed_at"] if st == "closed" else (
        last["ticket_cancel"]["created_at"] if st == "cancelled" and "ticket_cancel" in last else None)
    open_ = st in svc.OPEN_TICKET_STATUSES
    times = {
        "response": svc._minutes_between(t["created_at"], t["assigned_at"]) if t["assigned_at"] else None,
        "repair": svc.repair_minutes(t) if t["repair_done_at"] else None,
        "elapsed": svc._minutes_between(t["created_at"], end or now),
        "downtime": t["total_downtime_min"] if st == "closed" else None,
        "due": t["resolution_due"],
        "overdue": bool(open_ and t["resolution_due"] and t["resolution_due"] < now),
    }
    sess = ms._open_sessions(conn, ticket_id=t["id"])
    my_session = any(x["user_id"] == u.get("id") for x in sess)
    ctx = {
        "tech_mine": tech in _me_names(),
        "is_requester": _is_requester(t),
        "can_take": _can("maint_technician") and not tech and st in svc.ASSIGNABLE,
        "can_reassign": _can("maint_manage") and st in svc.ASSIGNABLE,
        "can_cancel": st in svc.CANCELLABLE and (_can("maint_manage") or (_is_requester(t) and st == "submitted")),
        "can_reopen": st in ("resolved", "closed") and (
            _can("maint_manage") or (_is_requester(t) and _reopen_window_ok(conn, t))),
        "can_start": _can("maint_technician") and st in ms.STARTABLE and not my_session,
        "can_pause": _can("maint_technician") and my_session,
        "working": len(sess),
        "see_cost": ms.can_see_cost(u),
        "cancel_info": last.get("ticket_cancel"),
        "reopen_info": last.get("ticket_reopen") if st not in ("resolved", "closed") else None,
    }
    return {"key": key, "en": en, "who": who[:3], "more": more, "mine": mine,
            "steps": steps, "times": times, "ctx": ctx}


@bp.route("/tickets/<int:tid>/assign", methods=["POST"])
@login_required
def ticket_assign(tid):
    """Assign, or hand over (reassign) in any open status. Real technicians only."""
    _require("maint_manage")
    t = _ticket_or_404(tid)
    if (stale := _stale(t, svc.ASSIGNABLE)):
        return stale
    f = request.form
    who = (f.get("technician") or "").strip()
    conn = _db()
    try:
        valid = {o["value"] for o in _tech_options(conn)}
    finally:
        conn.close()
    if who not in valid:
        flash("mt2a.pick_technician", "error")
        return _back(tid)
    ok, msg = svc.review_assign(tid, who, f.get("priority"),
                                f.get("response_due"), f.get("resolution_due"), _u(), request.remote_addr)
    flash("m_assigned" if ok else "mt2a." + msg, "success" if ok else "error")
    return _back(tid)


@bp.route("/tickets/<int:tid>/take", methods=["POST"])
@login_required
def ticket_take(tid):
    """'Take it': a technician assigns an unassigned ticket to himself."""
    _require("maint_technician")
    t = _ticket_or_404(tid)
    if (stale := _stale(t, svc.ASSIGNABLE)):
        return stale
    from app.maintenance import people
    me = people.label(_u())
    conn = _db()
    try:
        # atomic claim: of two technicians tapping together only one gets it
        won = conn.execute("UPDATE mnt_tickets SET assigned_to=? WHERE id=? AND "
                           "(assigned_to IS NULL OR assigned_to='')", (me, tid)).rowcount == 1
        conn.commit()
    finally:
        conn.close()
    if not won:
        flash("mt2a.already_taken", "error")
        return _back(tid)
    ok, msg = svc.review_assign(tid, me, None, None, None, _u(), request.remote_addr)
    flash("mt2a.taken" if ok else "mt2a." + msg, "success" if ok else "error")
    return _back(tid)


@bp.route("/tickets/<int:tid>/work", methods=["POST"])
@login_required
def ticket_work(tid):
    """Start / Pause from the ticket page: the machine screen's own service (labour timer)."""
    _require("maint_technician")
    _ticket_or_404(tid)
    from app.maintenance import machine_screen as ms
    if request.form.get("action") == "pause":
        ok, msg = ms.pause_work(tid, _u(), request.remote_addr)
    else:
        ok, msg = ms.start_work(tid, _u(), request.remote_addr)
    flash(("mt2a.started" if request.form.get("action") != "pause" else "mt2a.paused") if ok
          else "mt2a." + msg, "success" if ok else "error")
    return _back(tid)


@bp.route("/tickets/<int:tid>/reject", methods=["POST"])
@login_required
def ticket_reject(tid):
    _require("maint_manage")
    if (stale := _stale(_ticket_or_404(tid), REJECT_FROM)):
        return stale
    ok, msg = svc.reject_ticket(tid, request.form.get("reason"), _u(), request.remote_addr)
    flash("m_rejected" if ok else _refusal(msg), "success" if ok else "error")
    return _back(tid)


@bp.route("/tickets/<int:tid>/cancel", methods=["POST"])
@login_required
def ticket_cancel(tid):
    """Withdraw a wrong or duplicate report: a manager in any open status, the requester
    while nobody has picked it up yet (submitted)."""
    _require("maint_view")
    t = _ticket_or_404(tid)
    if _can("maint_manage"):
        allowed = svc.CANCELLABLE
    elif _is_requester(t):
        allowed = ("submitted",)
    else:
        abort(403)
    if (stale := _stale(t, allowed)):
        return stale
    ok, msg = svc.cancel_ticket(tid, request.form.get("reason"), request.form.get("duplicate_of"),
                                _u(), request.remote_addr, allowed=allowed)
    if ok:
        from app.maintenance import machine_screen as ms
        ms.pause_work(tid, _u(), request.remote_addr, reason="cancel", everyone=True)
    flash("mt2a.cancelled" if ok else "mt2a." + msg,
          "success" if ok else "error")
    return _back(tid)


@bp.route("/tickets/<int:tid>/diagnosis", methods=["POST"])
@login_required
def ticket_diagnosis(tid):
    _require("maint_technician")
    if (stale := _stale(_ticket_or_404(tid), DIAG_FROM)):
        return stale
    f = request.form
    svc.add_diagnosis(tid, {
        "fault_found": f.get("fault_found"), "root_cause": f.get("root_cause"),
        "diagnosis": f.get("diagnosis"), "required_action": f.get("required_action"),
        "spare_needed": f.get("spare_needed") == "on", "temp_fix": f.get("temp_fix") == "on",
        "can_run_partial": f.get("can_run_partial") == "on", "safety_risk": f.get("safety_risk") == "on",
        "est_repair_min": f.get("est_repair_min"), "notes": f.get("notes"),
    }, _u(), request.remote_addr)
    flash("m_saved", "success")
    return _back(tid)


def _can_test():
    return _can("maint_technician") or _can("maint_manage") or _u().get("role") == "production_supervisor"


def _parse_part_lines(form):
    merged = {}
    spares, quantities = form.getlist("spare_id"), form.getlist("qty")
    for index, sid in enumerate(spares):
        if not sid:
            continue
        try:
            sid = int(sid)
            qty = float(quantities[index])
            if qty <= 0 or not math.isfinite(qty):
                raise ValueError
        except (ValueError, TypeError, IndexError):
            return [], "m_invalid_qty"
        merged[sid] = merged.get(sid, 0) + qty
        if not math.isfinite(merged[sid]):
            return [], "m_invalid_qty"
    return [{"spare_id": sid, "qty": qty} for sid, qty in merged.items()], "" if merged else "no_items"


@bp.route("/requests/<int:rid>/resubmit", methods=["POST"])
@login_required
def request_resubmit(rid):
    _require("maint_technician")
    req = _one("SELECT ticket_id FROM mnt_requests WHERE id=?", (rid,))
    if not req:
        abort(404)
    items, err = _parse_part_lines(request.form)
    ok, msg = (False, err) if err else svc.resubmit_request(
        rid, items, request.form.get("reason"), _u(), request.remote_addr)
    flash("m_request_resubmitted" if ok else _refusal(msg), "success" if ok else "error")
    return redirect(url_for("maintenance.ticket_detail", tid=req["ticket_id"]))


@bp.route("/tickets/<int:tid>/return-parts", methods=["POST"])
@login_required
def ticket_return_parts(tid):
    # the technician holding the leftover brings it back too (the store gets a bell to check),
    # but only a technician of THIS ticket: any other one could raise stock with nothing on the shelf
    _require_any("maint_store", "maint_technician")
    if not _can("maint_store"):
        conn = _db()
        try:
            mine = _ticket_tech(conn, tid)
        finally:
            conn.close()
        if not mine:
            abort(403)
    ok, msg = svc.return_parts(tid, request.form.get("spare_id"), request.form.get("qty"),
                               request.form.get("reason"), _u(), request.remote_addr)
    flash("m_parts_returned" if ok else _refusal(msg), "success" if ok else "error")
    return redirect(url_for("maintenance.ticket_detail", tid=tid))


@bp.route("/tickets/<int:tid>/request-parts", methods=["POST"])
@login_required
def ticket_request_parts(tid):
    _require("maint_technician")
    if (stale := _stale(_ticket_or_404(tid), PARTS_FROM)):
        return stale
    f = request.form
    items, err = _parse_part_lines(f)
    # only active spares, as the machine screen: an unknown id must not add a diagnosis or an empty request
    items = [it for it in items if _one("SELECT 1 FROM mnt_spare_parts WHERE id=? AND is_active=1",
                                        (it["spare_id"],))]
    if err or not items:
        flash(err or "no_items", "error")
    else:
        # 'Start work' skips the diagnosis step: add the minimal one, as the machine screen does
        from app.maintenance import machine_screen as ms
        ms.ensure_diagnosis(tid, _u(), request.remote_addr)
        rid, err = svc.create_request(tid, items, f.get("reason"), f.get("urgency"), _u(), request.remote_addr)
        if not err:   # the ticket now waits for approval / stock: nobody's clock keeps running
            ms.pause_work(tid, _u(), request.remote_addr, reason="parts", everyone=True)
        flash(_refusal(err) or "m_request_created", "error" if err else "success")
    return redirect(url_for("maintenance.ticket_detail", tid=tid))


@bp.route("/tickets/<int:tid>/repair", methods=["POST"])
@login_required
def ticket_repair(tid):
    _require("maint_technician")
    if (stale := _stale(_ticket_or_404(tid), ("repair",))):
        return stale
    f = request.form
    from app.maintenance import machine_screen as ms
    fresh = ms.stop_for_finish(tid)   # the timer stops here too, as on the machine screen
    svc.repair_proof(tid, {
        "action_performed": f.get("action_performed"),
        "old_part_returned": f.get("old_part_returned") == "on",
        "machine_running": f.get("machine_running"), "final_notes": f.get("final_notes"),
        "labour_hours": (f.get("labour_hours") or "").strip() or (fresh / 60.0 if fresh else None),
    }, _u(), request.remote_addr)
    svc.save_attachments(request.files.getlist("photos"), "ticket", tid, "repair", _u())
    flash("m_saved", "success")
    return _back(tid)


@bp.route("/tickets/<int:tid>/test", methods=["POST"])
@login_required
def ticket_test(tid):
    """Record the test. close=1 ('Works - pass and close', managers only) closes right after a pass."""
    t = _ticket_or_404(tid)
    if not _may_test(t):
        abort(403)
    if (stale := _stale(t, ("testing",))):
        return stale
    f = request.form
    ok, msg = svc.record_test(tid, {"test_result": f.get("test_result"), "safety_check": f.get("safety_check"),
                          "machine_running": f.get("machine_running"), "reason": f.get("test_reason")}, _u(), request.remote_addr)
    if msg == "wrong_status":   # tested by someone else since the check above
        msg = "mt2a.wrong_status"
    if ok and f.get("close") == "1" and _can("maint_manage") and \
            _one("SELECT status FROM mnt_tickets WHERE id=?", (tid,))["status"] == "resolved":
        from app.maintenance import machine_screen as ms
        ok, msg = ms.close(tid, _u(), request.remote_addr)
        flash("m_closed" if ok else _refusal(msg), "success" if ok else "error")
        return _back(tid)
    flash("m_saved" if ok else _refusal(msg), "success" if ok else "error")
    return _back(tid)


@bp.route("/tickets/<int:tid>/close", methods=["POST"])
@login_required
def ticket_close(tid):
    _require("maint_manage")
    _ticket_or_404(tid)
    from app.maintenance import machine_screen as ms
    ok, msg = ms.close(tid, _u(), request.remote_addr)   # close_ticket + ends running timers
    flash("m_closed" if ok else _refusal(msg), "success" if ok else "error")
    return _back(tid)


@bp.route("/tickets/<int:tid>/reopen", methods=["POST"])
@login_required
def ticket_reopen(tid):
    """'It broke again': a manager, or the requester within reopen_window_days. Reason required."""
    _require("maint_view")
    t = _ticket_or_404(tid)
    if not _can("maint_manage"):
        conn = _db()
        try:
            ok_window = _is_requester(t) and _reopen_window_ok(conn, t)
        finally:
            conn.close()
        if not ok_window:
            abort(403)
    if (stale := _stale(t, ("resolved", "closed"))):
        return stale
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("mt2a.reason_required", "error")
        return _back(tid)
    ok, msg = svc.reopen_ticket(tid, _u(), request.remote_addr, reason=reason)
    flash("mt2a.reopened" if ok else "mt2a." + msg, "success" if ok else "error")
    return _back(tid)


# A drag may only make moves that need no data. Everything else (reject, cancel,
# a parts request, a test) stays on the ticket page, where its form asks for the
# reason / technician / result and runs its side effects.
_BOARD_SAFE = {("assigned", "diagnosis"), ("diagnosis", "repair")}
# Dropping here is accepted but opens the ticket page: assign needs a technician,
# resolved needs a test result, closed needs close_ticket's accounting.
_BOARD_FORM = {"assigned", "resolved", "closed"}


def _board_target(current, statuses):
    """First status in a kanban column the board may move `current` to.

    Legal in the transition table AND either a data-free move or one that the
    board hands to the ticket page's form. None greys the column out.
    """
    for st in statuses:
        if (st != current and svc.can_transition(current, st)
                and ((current, st) in _BOARD_SAFE or st in _BOARD_FORM)):
            return st
    return None


@bp.route("/tickets/<int:tid>/move", methods=["POST"])
@login_required
def ticket_move(tid):
    """Kanban drag-and-drop: move a ticket to a board column's primary status.

    Same permission as the other status-changing ticket actions (assign / reject
    / close / reopen). NEVER forces: an illegal move is refused with its reason
    so the board can roll the card back and say why.
    """
    _require("maint_manage")
    body = request.get_json(silent=True) or {}
    conn = _db()
    try:
        cur = conn.execute("SELECT status FROM mnt_tickets WHERE id=?", (tid,)).fetchone()
        cur = cur["status"] if cur else None
        # A column holds SEVERAL statuses and its first one is not always the
        # legal move: from 'assigned' the only step forward is 'diagnosis',
        # which sits second in its own column. Targeting the column's first
        # status blindly made every drop illegal and froze the board after one
        # move. Resolve the column to the first status in it that the transition
        # table actually allows, and keep that table server-side only.
        col = body.get("col")
        if col is not None and str(col).strip().lstrip("-").isdigit()                 and 0 <= int(col) < len(C.TICKET_BOARD):
            target = _board_target(cur, C.TICKET_BOARD[int(col)][2]) or ""
        else:
            target = str(body.get("target") or "").strip()
            target = target if _board_target(cur, [target]) else ""
        goto = None
        if target in _BOARD_FORM:
            # the card goes back; the user finishes the move on the ticket page's form
            ok, msg = False, "mt2b.kb_use_form"
            goto = url_for("maintenance.ticket_detail", tid=tid)
        elif target not in C.TICKET_STATUSES:
            ok, msg = False, "invalid_transition"
        else:
            ok, msg = svc.set_ticket_status(conn, tid, target, _u(), request.remote_addr)
            if ok:
                conn.commit()
                svc._flush_notes(conn)
        row = conn.execute("SELECT status FROM mnt_tickets WHERE id=?", (tid,)).fetchone()
    finally:
        conn.close()
    status = row["status"] if row else None
    return jsonify({
        "ok": ok, "error": msg, "status": status, "goto": goto,
        "status_label": mtext(status) if status else "",
        "badge": _BADGE.get(status, "b-unknown"),
        # columns this ticket may now be dropped on, by board index
        "allow": [i for i, (_k, _t, sts) in enumerate(C.TICKET_BOARD)
                  if _board_target(status, sts)],
    })


@bp.route("/tickets/<int:tid>/attach", methods=["POST"])
@login_required
def ticket_attach(tid):
    _require("maint_view")
    kind = request.form.get("kind", "photo")
    n = svc.save_attachments(request.files.getlist("photos"), "ticket", tid, kind, _u())
    flash("m_photo_added" if n else "m_no_photo", "success" if n else "error")
    return redirect(url_for("maintenance.ticket_detail", tid=tid))


# Rendered in the browser only if the stored type is one of these. Deliberately
# raster-only: image/svg+xml is a script container, not a picture.
INLINE_ATTACHMENT_TYPES = frozenset(
    ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "image/bmp"))


@bp.route("/attachment/<int:aid>")
@login_required
def attachment(aid):
    _require("maint_view")
    a = _one("SELECT * FROM mnt_attachments WHERE id=?", (aid,))
    if not a:
        abort(404)
    path = Config.UPLOAD_DIR / "maintenance" / a["filename"]
    if not path.exists():
        abort(404)
    # The stored content_type is whatever the UPLOADER's browser claimed. Echoing it
    # back let an .html or .svg attachment run script on this origin, carrying the
    # viewer's session — stored XSS behind nothing but maint_view. Raster images keep
    # rendering inline (the ticket photos are <img> tags); everything else, SVG and
    # PDF included, is downloaded rather than rendered.
    ct = (a["content_type"] or "").split(";")[0].strip().lower()
    if file_view.wanted():   # in-app viewer / sniffed inline / download (same gate as above)
        return file_view.file_response(path.read_bytes(), ct, a["original_name"] or a["filename"])
    inline = ct in INLINE_ATTACHMENT_TYPES
    return send_file(str(path),
                     mimetype=ct if inline else "application/octet-stream",
                     as_attachment=not inline,
                     download_name=a["original_name"] or a["filename"])


@bp.route("/tickets/<int:tid>/comment", methods=["POST"])
@login_required
def ticket_comment(tid):
    _require("maint_view")
    body = (request.form.get("body") or "").strip()
    if body:
        svc.add_comment(tid, _u(), body, notify=True)
    return redirect(url_for("maintenance.ticket_detail", tid=tid))


# --------------------------------------------------------------------------
# Machines
# --------------------------------------------------------------------------
MACHINE_LIST_CAP = 500


@bp.route("/machines", methods=["GET", "POST"])
@login_required
def machines():
    _require("maint_view")
    if request.method == "POST":
        _require_any("maint_manage", "maint_admin")
        f = request.form
        code = (f.get("code") or "").strip()
        if not code:
            flash("m_code_required", "error")
        elif _one("SELECT id FROM mnt_machines WHERE code=?", (code,)):
            flash("m_code_exists", "error")
        else:
            conn = _db()
            try:
                conn.execute(
                    """INSERT INTO mnt_machines (code,name,type,brand,model,serial,department,
                       area,line_no,location,criticality,status,qr_token,created_at,asset_tag)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (code, f.get("name"), f.get("type"), f.get("brand"), f.get("model"),
                     f.get("serial"), f.get("department"), f.get("area"), f.get("line_no"),
                     f.get("location"), f.get("criticality", "medium"), f.get("status", "running"),
                     "MQR" + code.replace("-", ""), svc._now(),
                     (f.get("asset_tag") or "").strip()[:60] or None))
                conn.commit()
                flash("m_saved", "success")
            finally:
                conn.close()
        return redirect(url_for("maintenance.machines"))
    # The register import loads ~5,100 machines. Rendering all of them was a 2.3 MB
    # page on every visit, and the two provenance columns it added (legacy_card_no,
    # in_register_2023) were unreachable — this is where they earn their keep:
    # `q` searches the card number as well as the serial, `fleet=current` is the
    # "show me only the current fleet" filter the owner's decision depends on.
    q = (request.args.get("q") or "").strip()
    fleet = request.args.get("fleet") or ""
    # The dashboard counts "7 machines stopped" and a supervisor needs to know
    # WHICH seven. Validated against the known statuses rather than dropped into
    # the query, so a hand-typed ?status= cannot reach the SQL.
    status = (request.args.get("status") or "").strip().lower()
    if status not in {s for s in getattr(C, "MACHINE_STATUSES", ())}:
        status = ""
    where, args = ["is_active=1"], []
    if fleet == "current":
        where.append("in_register_2023=1")
    if status:
        where.append("status=?")
        args.append(status)
    if q:
        where.append("(LOWER(code) LIKE ? OR LOWER(name) LIKE ? OR LOWER(serial) LIKE ? "
                     "OR LOWER(legacy_card_no) LIKE ? OR LOWER(brand) LIKE ? "
                     "OR LOWER(model) LIKE ? OR LOWER(asset_tag) LIKE ?)")
        args += ["%" + q.lower() + "%"] * 7
    w = " AND ".join(where)
    total = _one("SELECT COUNT(*) n FROM mnt_machines WHERE " + w, tuple(args))["n"]
    # ponytail: hard cap, no paging. Narrow with the search box; add pages the day
    # someone actually wants to walk 5,000 machines a screen at a time.
    rows = _all("SELECT * FROM mnt_machines WHERE " + w + " ORDER BY code LIMIT %d"
                % MACHINE_LIST_CAP, tuple(args))
    return render_template("maintenance/machines.html", machines=rows, total=total,
                           q=q, fleet=fleet, status=status, statuses=C.MACHINE_STATUSES,
                           cap=MACHINE_LIST_CAP, active="maint_machines")


@bp.route("/machines/<int:mid>")
@login_required
def machine_profile(mid):
    _require("maint_view")
    m = _one("SELECT * FROM mnt_machines WHERE id=?", (mid,))
    if not m:
        abort(404)
    conn = _db()
    try:
        tickets_ = conn.execute("SELECT * FROM mnt_tickets WHERE machine_id=? ORDER BY id DESC", (mid,)).fetchall()
        pm = conn.execute("SELECT * FROM mnt_pm_plans WHERE machine_id=?", (mid,)).fetchall()
        spares = conn.execute(
            "SELECT sp.* FROM mnt_spare_parts sp JOIN mnt_spare_compat sc ON sc.spare_id=sp.id "
            "WHERE sc.machine_id=?", (mid,)).fetchall()
        moves = conn.execute("SELECT * FROM mnt_stock_movements WHERE machine_id=? ORDER BY id DESC LIMIT 20", (mid,)).fetchall()
        health, health_band = svc.machine_health(conn, m)
        attachments = conn.execute(
            "SELECT * FROM mnt_attachments WHERE entity_type='machine' AND entity_id=? ORDER BY id", (mid,)).fetchall()
    finally:
        conn.close()
    reg_asset = None
    if m["asset_tag"] and system_scope(current_user()) is None:
        try:
            from app.services.registry import find_asset
            reg_asset = find_asset(_all("SELECT * FROM systems WHERE enabled = 1 ORDER BY sort_order"),
                                   m["asset_tag"])
        except Exception:
            pass
    return render_template("maintenance/machine_profile.html", m=m, tickets=tickets_, pm=pm,
                           spares=spares, moves=moves, health=health, health_band=health_band,
                           attachments=attachments, reg_asset=reg_asset, active="maint_machines")


@bp.route("/machines/<int:mid>/asset-tag", methods=["POST"])
@login_required
def machine_asset_tag(mid):
    _require_any("maint_manage", "maint_admin")
    if not _one("SELECT id FROM mnt_machines WHERE id=?", (mid,)):
        abort(404)
    conn = _db()
    try:
        conn.execute("UPDATE mnt_machines SET asset_tag=? WHERE id=?",
                     ((request.form.get("asset_tag") or "").strip()[:60] or None, mid))
        conn.commit()
    finally:
        conn.close()
    flash("m_saved", "success")
    return redirect(url_for("maintenance.machine_profile", mid=mid))


@bp.route("/machines/<int:mid>/attach", methods=["POST"])
@login_required
def machine_attach(mid):
    _require("maint_view")
    n = svc.save_attachments(request.files.getlist("photos"), "machine", mid, "doc", _u())
    flash("m_photo_added" if n else "m_no_photo", "success" if n else "error")
    return redirect(url_for("maintenance.machine_profile", mid=mid))


# --------------------------------------------------------------------------
# Locations & needle economics — the two reference registers behind the machines
# --------------------------------------------------------------------------
LOC_LEVELS = ("site", "building", "floor", "department", "line")
LOC_FIELDS = ("level", "department", "line_no", "label_en", "label_tr", "parent_code", "notes")


@bp.route("/locations", methods=["GET", "POST"])
@login_required
def locations():
    """The place tree, with the machines standing in each place.

    Machines carry `area` and `line_no` as free text, so the count is a MATCH,
    not a foreign key — and it is labelled that way on the page rather than
    presented as an exact figure it is not.

    POST (maint_admin): add one place, or edit / hide one (?edit=<id> fills the form),
    so a new line does not need an Excel import.
    """
    _require("maint_view")
    if request.method == "POST":
        _require("maint_admin")
        f = request.form
        vals = {k: " ".join((f.get(k) or "").split())[:120] or None for k in LOC_FIELDS}
        if vals["level"] not in LOC_LEVELS:
            vals["level"] = None
        lid = svc._as_ticket_id(f.get("id"))
        code = " ".join((f.get("code") or "").split()).upper()[:40]
        conn = _db()
        try:
            if lid is not None:
                old = conn.execute("SELECT * FROM mnt_locations WHERE id=?", (lid,)).fetchone()
                if not old:
                    abort(404)
                if not vals["label_en"]:
                    flash("A place needs a code and a name.", "error")
                    return redirect(url_for("maintenance.locations", edit=lid))
                active = 0 if f.get("hide") == "1" else 1
                conn.execute("UPDATE mnt_locations SET " + ", ".join(k + "=?" for k in LOC_FIELDS) +
                             ", is_active=? WHERE id=?", (*[vals[k] for k in LOC_FIELDS], active, lid))
                svc.audit(conn, _u(), "location_edit" if active else "location_hide", "location", lid,
                          old["label_en"], vals["label_en"], ip=request.remote_addr)
            else:
                if not code or not vals["label_en"]:
                    flash("A place needs a code and a name.", "error")
                    return redirect(url_for("maintenance.locations"))
                clash = conn.execute("SELECT id,is_active FROM mnt_locations WHERE UPPER(code)=?",
                                     (code,)).fetchone()
                if clash and not clash["is_active"]:
                    # removed earlier: open it in the edit form; saving it brings it back
                    flash("This place was removed from the list. Press Save to bring it back.", "info")
                    return redirect(url_for("maintenance.locations", edit=clash["id"]))
                if clash:
                    flash("A place with this code already exists.", "error")
                    return redirect(url_for("maintenance.locations", q=code))
                cur = conn.execute("INSERT INTO mnt_locations (code," + ",".join(LOC_FIELDS) +
                                   ",is_active,created_at) VALUES (?" + ",?" * len(LOC_FIELDS) + ",1,?)",
                                   (code, *[vals[k] for k in LOC_FIELDS], svc._now()))
                svc.audit(conn, _u(), "location_add", "location", cur.lastrowid, None, code,
                          ip=request.remote_addr)
            conn.commit()
        finally:
            conn.close()
        flash("m_saved", "success")
        return redirect(url_for("maintenance.locations"))
    q = (request.args.get("q") or "").strip()
    edit = None
    if request.args.get("edit") and _can("maint_admin"):
        edit = _one("SELECT * FROM mnt_locations WHERE id=?", (svc._as_ticket_id(request.args.get("edit")),))
    conn = _db()
    try:
        sql = "SELECT * FROM mnt_locations WHERE is_active=1"
        args = []
        if q:
            like = f"%{q.lower()}%"
            sql += (" AND (lower(code) LIKE ? OR lower(label_en) LIKE ? OR "
                    "lower(label_tr) LIKE ? OR lower(department) LIKE ?)")
            args = [like, like, like, like]
        rows = [dict(r) for r in conn.execute(sql + " ORDER BY level, code", args)]
        groups = conn.execute(
            "SELECT COALESCE(area,'') a, COALESCE(line_no,'') l, COUNT(*) c "
            "FROM mnt_machines WHERE is_active=1 GROUP BY COALESCE(area,''), COALESCE(line_no,'')"
        ).fetchall()
        # Match each location against the machine groups loaded in one query.
        for r in rows:
            needle = (r.get("line_no") or r.get("department") or r.get("building") or "").strip()
            r["live_machines"] = sum(g["c"] for g in groups
                                     if g["a"].lower() == needle.lower()
                                     or g["l"].lower() == needle.lower()) if needle else 0
        levels = conn.execute(
            "SELECT level, COUNT(*) c FROM mnt_locations WHERE is_active=1 "
            "GROUP BY level ORDER BY c DESC").fetchall()
    finally:
        conn.close()
    return render_template("maintenance/locations.html", rows=rows, q=q, edit=edit, loc_levels=LOC_LEVELS,
                           can_admin=_can("maint_admin"), levels=levels, active="maint_locations")


# --------------------------------------------------------------------------
# Engineering Justification Report — DOAM §6, form T&C-PUF-09
#
# The gate that consumes these lives in app/maintenance/eng_justification.py and
# fires at the Purchasing stage. These screens exist so there is somewhere to
# raise and sign a report BEFORE that gate is switched on — turning the gate on
# without them would block maintenance purchasing with no way to unblock it.
# --------------------------------------------------------------------------
@bp.route("/justifications")
@login_required
def justifications():
    """The register of Engineering Justification Reports."""
    _require("maint_view")
    status = (request.args.get("status") or "").strip() or None
    conn = _db()
    try:
        rows = [dict(r) for r in ejr.listing(conn, status=status)]
        counts = {r["status"]: r["c"] for r in conn.execute(
            "SELECT status, COUNT(*) c FROM mnt_eng_justifications "
            "WHERE is_active=1 GROUP BY status").fetchall()}
        gate_on = ejr.gate_enabled(conn)
    finally:
        conn.close()
    return render_template("maintenance/justifications.html", rows=rows, status=status,
                           counts=counts, gate_on=gate_on, active="maint_ejr")


@bp.route("/justifications/new", methods=["GET", "POST"])
@login_required
def justification_new():
    """Raise a report. DOAM Table 14's eight fields are all on this one form
    because the report is only useful complete — submitting is what enforces it."""
    _require("maint_ticket_create")
    conn = _db()
    try:
        # Fallback page only — the picker searches /api/lookup/machines.
        machines = conn.execute(
            "SELECT id, code, name, area, line_no, criticality FROM mnt_machines "
            "WHERE is_active=1 ORDER BY code LIMIT 25").fetchall()
        if request.method == "POST":
            form = {k: (request.form.get(k) or "").strip() for k in (
                "machine_id", "location", "request_type", "description", "root_cause",
                "criticality", "downtime_risk", "stock_on_hand", "stock_checked_with",
                "alternatives", "emergency_due_at")}
            form["is_emergency"] = bool(request.form.get("is_emergency"))
            ejr_id, ejr_no = ejr.create(conn, form, _u())
            # "Save and send for signature" in one action when asked for, so the
            # common path is not two clicks; the incomplete-field refusal still
            # applies and comes back as a flash rather than a silent draft.
            if request.form.get("submit_now"):
                good, msg = ejr.submit(conn, ejr_id)
                if not good and msg.startswith("incomplete"):
                    flash(_msg("Saved as a draft. Still needed: %s")
                          % _labels(msg.split(":", 1)[1]), "warning")
                elif good:
                    flash(_msg("Sent to Engineering for signature. %s") % ejr_no, "success")
            else:
                flash(_msg("Saved as a draft. Not sent yet. %s") % ejr_no, "success")
            conn.commit()
            return redirect(url_for("maintenance.justification", jid=ejr_id))
        machines = [dict(m) for m in machines]
    finally:
        conn.close()
    return render_template("maintenance/justification_form.html", machines=machines,
                           request_types=ejr.REQUEST_TYPES, criticalities=ejr.CRITICALITIES,
                           active="maint_ejr")


@bp.route("/justifications/<int:jid>")
@login_required
def justification(jid):
    """One report, its missing fields if any, and the Engineering Head's sign-off."""
    _require("maint_view")
    conn = _db()
    try:
        row = ejr.get(conn, jid)
        if not row:
            abort(404)
        row = dict(row)
        missing = ejr.missing_labels(conn, jid)
        missing_text = _labels(missing)
        prs = conn.execute(
            "SELECT id, pr_no, title, status, total, currency, requester, current_seq "
            "FROM pr_requests WHERE ejr_id=? AND is_active=1 ORDER BY id DESC", (jid,)).fetchall()
    finally:
        conn.close()
    from app.approvals.services import money_views
    mv = money_views(_u(), prs)   # the total only for readers with a money view (no warehouse)
    return render_template("maintenance/justification.html", r=row, missing=missing,
                           missing_text=missing_text,
                           prs=[dict(p, total=(p["total"] or 0) if mv.get(p["id"]) else None) for p in prs],
                           can_decide=_can("maint_approve"), active="maint_ejr")


@bp.route("/justifications/<int:jid>/submit", methods=["POST"])
@login_required
def justification_submit(jid):
    _require("maint_ticket_create")
    conn = _db()
    try:
        good, msg = ejr.submit(conn, jid)
        conn.commit()
    finally:
        conn.close()
    if good:
        flash("Sent to Engineering for signature.", "success")
    elif msg.startswith("incomplete"):
        flash(_msg("Cannot send yet. Still needed: %s")
              % _labels(msg.split(":", 1)[1]), "error")
    else:
        flash(_why(msg, "Could not send this report (%s)."), "error")
    return redirect(url_for("maintenance.justification", jid=jid))


@bp.route("/justifications/<int:jid>/decide", methods=["POST"])
@login_required
def justification_decide(jid):
    """The Engineering Head's technical approval (DOAM Table 13 step 3, an L3
    authority). Signed with the approver's stored digital signature, so the
    printed report carries the same signature as a procurement document."""
    _require("maint_approve")
    if request.form.get("decision") not in ("approve", "reject"):
        flash("sf.choose_decision", "error")
        return redirect(url_for("maintenance.justification", jid=jid))
    approve = request.form["decision"] == "approve"
    note = (request.form.get("note") or "").strip() or None
    u = _u()
    sig_png, _sig_name = _ejr_signature((u or {}).get("username"))
    conn = _db()
    try:
        good, msg = ejr.decide(conn, jid, approve, u, note=note, signature=sig_png)
        conn.commit()
    finally:
        conn.close()
    if good:
        flash("Report approved." if approve else "Report rejected.", "success")
    else:
        # Every refusal code resolves through one table now. These two used to
        # have their own branch AND an entry in CODE_REASONS, and the two Arabic
        # versions of the segregation-of-duties refusal had already drifted apart
        # — one carried the DOAM §3.4 clause, one did not.
        flash(_why(msg, "Could not record that decision (%s)."), "error")
    return redirect(url_for("maintenance.justification", jid=jid))


def _ejr_signature(username):
    """The approver's stored signature image, or (None, None)."""
    if not username:
        return None, None
    try:
        from app.approvals.services import _user_sig
        return _user_sig(username)
    except Exception:  # noqa: BLE001
        return None, None


@bp.route("/needle-costs")
@login_required
def needle_costs():
    """What needles cost, per machine model. The archive states no currency for
    any row, so totals are shown as a bare number with that said out loud —
    stamping EGP or USD on it would be a fabricated figure on a cost report."""
    _require("maint_view")
    conn = _db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM mnt_needle_costs ORDER BY COALESCE(period_cost_total,0) DESC")]
        total = sum((r.get("period_cost_total") or 0) for r in rows)
        machines = sum((r.get("machines_qty") or 0) for r in rows)
        # The source wrote "XXX" for a price nobody recorded on 21 models. They
        # are on file with their model, supplier and machine count — but they are
        # NOT in the total, and the page has to say so, or the total reads as
        # complete when it covers only part of the fleet.
        unpriced = [r for r in rows if r.get("needle_unit_price") is None]
        unpriced_machines = sum((r.get("machines_qty") or 0) for r in unpriced)
        currencies = sorted({(r.get("currency") or "").strip() for r in rows if r.get("currency")})
    finally:
        conn.close()
    return render_template("maintenance/needle_costs.html", rows=rows, total=total,
                           machines=machines, currencies=currencies,
                           unpriced=len(unpriced), unpriced_machines=unpriced_machines,
                           active="maint_needle")


# --------------------------------------------------------------------------
# Spare parts
# --------------------------------------------------------------------------
@bp.route("/spares", methods=["GET", "POST"])
@login_required
def spares():
    _require("maint_view")
    if request.method == "POST":
        _require_any("maint_store", "maint_manage")
        f = request.form
        code = (f.get("code") or "").strip()
        nums = {k: svc._number(f.get(k) or 0) for k in
                ("stock_qty", "min_level", "reorder_level", "max_level", "avg_cost")}
        if not code:
            flash("m_code_required", "error")
        elif None in nums.values():
            flash(_refusal("bad_number"), "error")
        elif _one("SELECT id FROM mnt_spare_parts WHERE code=?", (code,)):
            flash("m_code_exists", "error")
        else:
            conn = _db()
            try:
                cur = conn.execute(
                    """INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,min_level,
                       reorder_level,max_level,avg_cost,criticality,warehouse,bin,qr_token,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
                    (code, f.get("name"), f.get("category", "other"), f.get("uom", "pcs"),
                     0, nums["min_level"], nums["reorder_level"], nums["max_level"],
                     nums["avg_cost"], f.get("criticality", "medium"),
                     f.get("warehouse"), f.get("bin"), "PQR" + code.replace("-", "")))
                qty = nums["stock_qty"]
                if qty > 0:
                    ok, msg = svc._move_stock(conn, cur.lastrowid, 'opening', qty, _u(), notes='Opening balance')
                    if not ok:
                        conn.rollback()
                        flash(_refusal(msg), "error")
                        return redirect(url_for("maintenance.spares"))
                svc.audit(conn, _u(), 'spare_create', 'spare', cur.lastrowid, None, code)
                conn.commit()
                flash("m_saved", "success")
            finally:
                conn.close()
        return redirect(url_for("maintenance.spares"))
    # Same reason as the machine status filter: the dashboard counts parts that
    # are out or below reorder, and the storekeeper needs the list, not the
    # number. Comparing to reorder_level (not min_level) matches the auto-reorder
    # bridge, so the two never disagree about what "low" means.
    stock = (request.args.get("stock") or "").strip().lower()
    where = ["is_active=1"]
    if stock == "out":
        where.append("COALESCE(stock_qty,0) <= 0")
    elif stock == "low":
        where.append("COALESCE(stock_qty,0) > 0 AND "
                     "COALESCE(stock_qty,0) <= COALESCE(reorder_level,0)")
    else:
        stock = ""
    q = (request.args.get("q") or "").strip()
    args = []
    if q:
        where.append("(LOWER(code) LIKE ? OR LOWER(name) LIKE ? OR LOWER(category) LIKE ?)")
        args += ["%" + q.lower() + "%"] * 3
    rows = _all("SELECT * FROM mnt_spare_parts WHERE " + " AND ".join(where)
                + " ORDER BY code", tuple(args))
    return render_template("maintenance/spares.html", spares=rows, stock=stock, q=q,
                           active="maint_spares")


@bp.route("/spares/<int:sid>")
@login_required
def spare_profile(sid):
    _require("maint_view")
    sp = _one("SELECT * FROM mnt_spare_parts WHERE id=?", (sid,))
    if not sp:
        abort(404)
    conn = _db()
    try:
        moves = conn.execute("SELECT * FROM mnt_stock_movements WHERE spare_id=? ORDER BY id DESC LIMIT 50", (sid,)).fetchall()
        machines_ = conn.execute(
            "SELECT m.* FROM mnt_machines m JOIN mnt_spare_compat sc ON sc.machine_id=m.id "
            "WHERE sc.spare_id=?", (sid,)).fetchall()
        alternatives = ai_engine.alternative_parts(conn, sid)
        # cross-module mesh: open replenishment PRs for this spare (auto-reorder
        # header link OR any PR line referencing it), still in flight.
        try:
            open_prs = conn.execute(
                "SELECT DISTINCT p.id, p.pr_no, p.status, p.po_no FROM pr_requests p "
                "LEFT JOIN pr_items i ON i.pr_id = p.id "
                "WHERE p.is_active=1 AND p.status NOT IN "
                "('rejected','cancelled','closed','received') "
                "AND (p.source_ref=? OR i.spare_id=?) ORDER BY p.id DESC LIMIT 5",
                (f"spare:{sid}", sid)).fetchall()
        except Exception:
            open_prs = []
    finally:
        conn.close()
    return render_template("maintenance/spare_profile.html", sp=sp, moves=moves,
                           machines=machines_, alternatives=alternatives,
                           open_prs=open_prs, active="maint_spares")


@bp.route("/spares/<int:sid>/adjust", methods=["POST"])
@login_required
def spare_adjust(sid):
    _require("maint_store")
    ok, msg = svc.adjust_stock(sid, request.form.get("new_qty"),   # blank is refused, not 0
                               request.form.get("reason"), _u(), request.remote_addr)
    flash("m_saved" if ok else _refusal(msg), "success" if ok else "error")
    return redirect(url_for("maintenance.spare_profile", sid=sid))


@bp.route("/spares/<int:sid>/receive", methods=["POST"])
@login_required
def spare_receive(sid):
    _require("maint_store")
    ok, msg = svc.receive_stock(sid, request.form.get("qty") or 0,
                                request.form.get("price"), _u(), request.remote_addr)
    flash("m_saved" if ok else _refusal(msg), "success" if ok else "error")
    return redirect(url_for("maintenance.spare_profile", sid=sid))


# --------------------------------------------------------------------------
# Requests center + approvals
# --------------------------------------------------------------------------
@bp.route("/requests")
@login_required
def requests():
    _require("maint_view")
    tab = request.args.get("s") or "open"
    if tab not in pflow.REQUEST_TABS:
        tab = "open"
    conn = _db()
    try:
        # the store's queue first (approved / issued / short), not every request ever
        rows, counts = pflow.requests_page(conn, tab)
        items, alts = pflow.request_lines(conn, [r["id"] for r in rows]), {}
        short = [it["spare_id"] for r in rows if r["status"] == "out_of_stock" for it in items[r["id"]]]
        prs = pflow.linked_prs(conn, short)
        req_prs = {r["id"]: pflow.prs_for(prs, {it["spare_id"] for it in items[r["id"]]})
                   for r in rows if r["status"] == "out_of_stock"}
        techs = people.technicians(conn)
        tids = sorted({r["ticket_id"] for r in rows if r["ticket_id"]})
        assigned = {t["id"]: t["assigned_to"] for t in conn.execute(
            "SELECT id, assigned_to FROM mnt_tickets WHERE id IN (%s)" % ",".join("?" * len(tids)),
            tuple(tids)).fetchall()} if tids else {}
        # who may cancel, worked out in Python: one identity lookup, not 1-5 queries per row
        mgr = _req_manager()
        mine = pflow.viewer_names(conn, _u()) if not mgr and _can("maint_technician") else set()
        cancel_ok = {r["id"]: r["status"] in svc.OPEN_REQUEST_STATUSES and (
            mgr or bool({(r["technician"] or "").strip(), (assigned.get(r["ticket_id"]) or "").strip()} & mine))
            for r in rows}
        for r in rows:
            its = items[r["id"]]
            if r["status"] == "out_of_stock":
                # suggest in-stock substitutes for each unavailable line
                sug = []
                for it in its:
                    if it["spare_id"]:
                        sug += ai_engine.alternative_parts(conn, it["spare_id"], r["machine_id"], limit=3)
                # de-dupe by id
                seen, uniq = set(), []
                for a in sug:
                    if a["id"] not in seen:
                        seen.add(a["id"]); uniq.append(a)
                alts[r["id"]] = uniq
    finally:
        conn.close()
    return render_template("maintenance/requests.html", reqs=rows, items=items, alts=alts,
                           tab=tab, counts=counts, req_prs=req_prs, techs=techs, assigned=assigned,
                           cancel_ok=cancel_ok, limit=pflow.REQUEST_LIMIT, active="maint_requests")


def _req_manager():
    return _can("maint_manage") or _can("maint_admin")


def _can_cancel(conn, req):
    """Manager, or the technician who raised the request / works its ticket."""
    return _req_manager() or (_can("maint_technician") and pflow.may_cancel(conn, req, _u(), False))


def _ticket_tech(conn, tid):
    """The viewer is the ticket's assigned technician or raised one of its spare requests."""
    t = conn.execute("SELECT assigned_to FROM mnt_tickets WHERE id=?", (tid,)).fetchone()
    names = [t["assigned_to"] if t else None] + [r["technician"] for r in conn.execute(
        "SELECT DISTINCT technician FROM mnt_requests WHERE ticket_id=?", (tid,)).fetchall()]
    return _u().get("username") in svc._usernames_for(conn, names)


def _back_to_requests():
    nxt = request.form.get("next") or ""
    # only our own pages: never an open redirect
    if nxt.startswith("/maintenance/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(url_for("maintenance.requests", s=request.form.get("s") or None))


@bp.route("/requests/<int:rid>/issue", methods=["POST"])
@login_required
def request_issue(rid):
    _require("maint_store")
    received_by = (request.form.get("received_by") or "").strip()
    if not received_by:   # who physically took the part must be on the voucher
        flash("mt2d.err_received_by", "error")
        return _back_to_requests()
    ok, msg = svc.issue_parts(rid, received_by, _u(), request.remote_addr)
    flash("m_issued" if ok else _refusal(msg), "success" if ok else "error")
    return _back_to_requests()


@bp.route("/requests/<int:rid>/receive", methods=["POST"])
@login_required
def request_receive(rid):
    _require("maint_technician")
    ok, msg = svc.confirm_receiving(rid, _u(), request.remote_addr)
    flash("m_received" if ok else _refusal(msg), "success" if ok else "error")
    return _back_to_requests()


@bp.route("/requests/<int:rid>/cancel", methods=["POST"])
@login_required
def request_cancel(rid):
    _require_any("maint_technician", "maint_manage", "maint_admin")
    ok, msg = pflow.cancel_request(rid, _u(), request.remote_addr, manager=_req_manager())
    if msg == "not_found":
        abort(404)
    flash("mt2d.req_cancelled" if ok else _refusal(msg), "success" if ok else "error")
    return _back_to_requests()


@bp.app_template_global("mnt_ticket_parts")
def mnt_ticket_parts(ticket_id):
    """Part status of one ticket for maintenance/_ticket_parts_status.html (the ticket page
    includes it, so that page's route needs no change). None when the ticket is gone."""
    conn = _db()
    try:
        data = pflow.ticket_parts(conn, ticket_id)
        if not data:
            return None
        admin = _can("maint_admin")
        for r in data["reqs"]:
            r["can_cancel"] = r["status"] in svc.OPEN_REQUEST_STATUSES and _can_cancel(conn, r)
            r["can_sign"] = bool(r["rung"]) and _can("maint_approve") and (
                admin or svc._rung_signer_ok(conn, _u(), r["rung"]["approver_role"]))
        data["can_return"] = data["returnable"] and (
            _can("maint_store") or (_can("maint_technician") and _ticket_tech(conn, ticket_id)))
    finally:
        conn.close()
    return data


@bp.route("/approvals")
@login_required
def approvals():
    _require("maint_approve")
    conn = _db()
    try:
        # only the rung next in line that THIS user may sign; the rest only produced errors
        rows = pflow.approval_queue(conn, _u(), is_admin=_can("maint_admin"))
        items = pflow.request_lines(conn, sorted({a["request_id"] for a in rows}))
        values = {rid: sum((it["avg_cost"] or 0) * (it["qty_requested"] or 0) for it in its)
                  for rid, its in items.items()}
        history = conn.execute(
            "SELECT a.*, r.request_no, r.ticket_id FROM mnt_approvals a JOIN mnt_requests r ON r.id=a.request_id "
            "WHERE a.status!='pending' ORDER BY a.id DESC LIMIT 30").fetchall()
    finally:
        conn.close()
    return render_template("maintenance/approvals.html", approvals=rows, items=items, values=values,
                           history=history, active="maint_approvals")


@bp.route("/approvals/<int:aid>/decide", methods=["POST"])
@login_required
def approval_decide(aid):
    _require("maint_approve")
    decision = request.form.get("decision")
    # admins may sign any level; everyone else only the level matching their role
    ok, msg = svc.decide_approval(aid, decision, request.form.get("comment"), _u(),
                                  request.remote_addr, is_admin=_can("maint_admin"))
    flash("m_saved" if ok else _refusal(msg), "success" if ok else "error")
    return redirect(url_for("maintenance.approvals"))


# --------------------------------------------------------------------------
# Preventive maintenance + calendar
# --------------------------------------------------------------------------
@bp.route("/pm")
@login_required
def pm():
    _require("maint_view")
    from datetime import datetime, timedelta
    today = now_local().date()
    soon = today + timedelta(days=7)

    def _pm_status(next_due):
        iso = svc.iso_day(next_due)
        if not iso:
            return "scheduled"
        d = datetime.strptime(iso, "%Y-%m-%d").date()
        if d < today:
            return "overdue"
        if d <= soon:
            return "due_soon"
        return "scheduled"

    conn = _db()
    try:
        raw = conn.execute(
            "SELECT p.*, m.code mcode, m.name mname FROM mnt_pm_plans p "
            "JOIN mnt_machines m ON m.id=p.machine_id ORDER BY p.next_due").fetchall()
        plans = []
        for p in raw:
            d = dict(p); d["pm_status"] = _pm_status(p["next_due"]); plans.append(d)
        # One query for every plan's checklist, not one query PER plan: with 450
        # plans that loop was 450 network round trips for a single page.
        checklists = {p["id"]: [] for p in plans}
        for row in conn.execute(
                "SELECT * FROM mnt_pm_checklist ORDER BY plan_id, sort").fetchall():
            if row["plan_id"] in checklists:
                checklists[row["plan_id"]].append(row)
        wos = conn.execute(
            "SELECT w.*, m.code mcode FROM mnt_pm_work_orders w JOIN mnt_machines m ON m.id=w.machine_id "
            # open orders first so an old overdue one linked from /my-work is still listed
            "ORDER BY CASE WHEN w.status='completed' THEN 1 ELSE 0 END, w.id DESC LIMIT 30").fetchall()
        total_wos = conn.execute(
            "SELECT COUNT(*) c FROM mnt_pm_work_orders w "
            "JOIN mnt_machines m ON m.id=w.machine_id").fetchone()["c"]
        # the completion sheet lists each open order's checklist (pass / fail / n.a.)
        wo_plans = sorted({w["plan_id"] for w in wos if w["status"] != "completed" and w["plan_id"]})
        wo_checks = {pid: [] for pid in wo_plans}
        if wo_plans:
            for row in conn.execute(
                    "SELECT * FROM mnt_pm_checklist WHERE plan_id IN (%s) ORDER BY plan_id, sort"
                    % ",".join("?" * len(wo_plans)), tuple(wo_plans)).fetchall():
                wo_checks[row["plan_id"]].append(row)
    finally:
        conn.close()
    # Overdue and due-soon first, then the rest — and cap what is rendered. All
    # 452 plans with their checklists inline made a 489 KB page, and the plans a
    # supervisor needs are the ones that are late, not the ones due in November.
    _ORDER = {"overdue": 0, "due_soon": 1, "scheduled": 2}
    plans.sort(key=lambda p: (_ORDER.get(p["pm_status"], 3), p["next_due"] or ""))
    total_plans = len(plans)
    plans = plans[:150]
    keep = {p["id"] for p in plans}
    checklists = {k: v for k, v in checklists.items() if k in keep}
    return render_template("maintenance/pm.html", plans=plans, checklists=checklists,
                           total_plans=total_plans, shown_plans=len(plans),
                           wos=wos, total_wos=total_wos, wo_checks=wo_checks, active="maint_pm")


@bp.route("/pm/new", methods=["POST"])
@login_required
def pm_plan_new():
    _require_any("maint_manage", "maint_admin")
    from datetime import datetime, timedelta
    f = request.form
    conn = _db()
    try:
        machine = conn.execute("SELECT id FROM mnt_machines WHERE code=?",
                               ((f.get("machine_code") or "").strip(),)).fetchone()
        title = (f.get("title") or "").strip()
        frequency = f.get("frequency")
        if frequency not in C.PM_FREQUENCIES:
            frequency = "monthly"
        if not machine:
            flash("m_pm_machine_unknown", "error")
        elif not title:
            flash("m_pm_title_required", "error")
        elif conn.execute("SELECT id FROM mnt_pm_plans WHERE machine_id=? AND title=?",
                          (machine["id"], title)).fetchone():
            flash("m_pm_plan_exists", "error")
        else:
            try:
                raw_interval = (f.get("interval_days") or "").strip()
                interval = int(raw_interval) if raw_interval else C.PM_FREQUENCY_DAYS[frequency]
                if interval <= 0:
                    raise ValueError
                raw_due = (f.get("next_due") or "").strip()
                if raw_due:
                    iso = svc.iso_day(raw_due)       # stored ISO whatever was typed
                    if not iso:
                        raise ValueError
                    due = datetime.strptime(iso, "%Y-%m-%d").date()
                else:
                    due = now_local().date() + timedelta(days=interval)
            except (ValueError, OverflowError):
                flash("m_pm_schedule_invalid", "error")
            else:
                cur = conn.execute(
                    "INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,"
                    "assigned_to,next_due,active,created_at) VALUES (?,?,?,?,?,?,1,datetime('now'))",
                    (machine["id"], title, frequency, interval,
                     (f.get("assigned_to") or "").strip() or None, due.isoformat()))
                svc.audit(conn, _u(), "pm_plan_add", "pm_plan", cur.lastrowid,
                          None, title, ip=request.remote_addr)
                conn.commit()
                flash("m_saved", "success")
    finally:
        conn.close()
    return redirect(url_for("maintenance.pm"))


@bp.route("/pm/<int:pid>/checklist", methods=["POST"])
@login_required
def pm_checklist_add(pid):
    _require_any("maint_manage", "maint_admin")
    conn = _db()
    try:
        if not conn.execute("SELECT id FROM mnt_pm_plans WHERE id=?", (pid,)).fetchone():
            abort(404)
        item = (request.form.get("item") or "").strip()
        if not item:
            flash("m_pm_item_required", "error")
        else:
            sort = conn.execute(
                "SELECT COALESCE(MAX(sort),-1)+1 n FROM mnt_pm_checklist WHERE plan_id=?",
                (pid,)).fetchone()["n"]
            conn.execute(
                "INSERT INTO mnt_pm_checklist (plan_id,item,required,photo_required,sort) "
                "VALUES (?,?,1,?,?)",
                (pid, item, 1 if request.form.get("photo_required") == "on" else 0, sort))
            conn.commit()
            flash("m_saved", "success")
    finally:
        conn.close()
    return redirect(url_for("maintenance.pm"))


@bp.route("/pm/<int:pid>/generate", methods=["POST"])
@login_required
def pm_generate(pid):
    _require("maint_manage")
    conn = _db()
    try:
        wid, err = pflow.pm_generate(conn, pid, _u(), request.remote_addr)
        conn.commit()
        svc._flush_notes(conn)
    except Exception:
        svc._PENDING_NOTES.pop(conn, None)
        conn.rollback()
        raise
    finally:
        conn.close()
    if err == "not_found":
        abort(404)
    # a double tap lands on the order the first tap made
    flash("mt2d.pm_open_exists" if err else "m_saved", "error" if err else "success")
    return redirect(url_for("maintenance.pm"))


@bp.route("/pm/wo/<int:wid>/complete", methods=["POST"])
@login_required
def pm_complete(wid):
    _require("maint_technician")
    wo = _one("SELECT plan_id FROM mnt_pm_work_orders WHERE id=?", (wid,))
    if not wo:
        abort(404)
    results = []
    for ci in _all("SELECT id, item FROM mnt_pm_checklist WHERE plan_id=? ORDER BY sort", (wo["plan_id"],)):
        val = request.form.get("res_%d" % ci["id"])
        if val in ("pass", "fail", "na"):
            results.append((ci["item"], val))
    ok, msg = svc.complete_pm_wo(wid, request.form.get("notes"), _u(), request.remote_addr, results=results)
    if ok:
        svc.save_attachments(request.files.getlist("photos"), "pm_wo", wid, "pm_proof", _u())
    flash("m_saved" if ok else {"notes_required": "mt2d.err_pm_notes"}.get(msg, "m_pm_already_completed"),
          "success" if ok else "error")
    return redirect(url_for("maintenance.pm"))


_CAL_STATES = ("overdue", "due_soon", "scheduled", "completed")


@bp.route("/calendar")
@login_required
def calendar():
    """Month grid of preventive maintenance, scoped to the dates on screen.

    The old view asked for every active plan with no bound and printed one flat
    list; a fleet with a few hundred machines shipped its whole backlog to the
    browser. This one asks the DB only for the 4-6 weeks the grid can show, so
    the page costs a month of work instead of the entire fleet.
    """
    _require("maint_view")
    # Local imports: this view is itself named `calendar`, so a module-level
    # `import calendar` would be shadowed by the def.
    import calendar as _cal
    from datetime import datetime, timedelta

    today = now_local().date()
    try:
        anchor = datetime.strptime((request.args.get("month") or "")[:7], "%Y-%m").date()
        if not 1970 <= anchor.year <= 2999:      # keep prev/next arithmetic in range
            raise ValueError
    except (ValueError, TypeError):
        anchor = today.replace(day=1)

    # ponytail: week starts Monday (stdlib default). Add a per-user first-weekday
    # setting when a floor actually asks for a Saturday-start calendar.
    weeks = _cal.Calendar(0).monthdatescalendar(anchor.year, anchor.month)
    lo = weeks[0][0].isoformat()
    hi = (weeks[-1][-1] + timedelta(days=1)).isoformat()   # exclusive; also covers
    #                                     rows that stored a time after the date

    # ---- filters (sanitised here so nav links can only carry known values) ----
    raw_machine = (request.args.get("machine") or "").strip()
    f_machine = int(raw_machine) if raw_machine.isdigit() else None
    f_freq = (request.args.get("freq") or "").strip()
    f_freq = f_freq if f_freq in C.PM_FREQUENCIES else ""
    f_status = (request.args.get("status") or "").strip()
    f_status = f_status if f_status in _CAL_STATES else ""

    def _scope(prefix, date_col):
        w, a = ["{}.{}>=?".format(prefix, date_col), "{}.{}<?".format(prefix, date_col)], [lo, hi]
        if f_machine:
            w.append("{}.machine_id=?".format(prefix))
            a.append(f_machine)
        if f_freq:
            w.append("p.frequency=?")
            a.append(f_freq)
        return " AND ".join(w), a

    plan_where, plan_args = _scope("p", "next_due")
    wo_where, wo_args = _scope("w", "scheduled_date")

    conn = _db()
    try:
        # Plans whose next due date lands in view. A plan that already generated
        # its work order for that date is skipped so the day shows one entry.
        plan_rows = conn.execute(
            "SELECT p.id, p.title, p.frequency, p.next_due d, p.assigned_to, p.machine_id, "
            "m.code mcode, m.name mname FROM mnt_pm_plans p "
            "JOIN mnt_machines m ON m.id=p.machine_id "
            "WHERE p.active=1 AND " + plan_where + " AND NOT EXISTS ("
            "SELECT 1 FROM mnt_pm_work_orders w WHERE w.plan_id=p.id "
            "AND w.scheduled_date=p.next_due) ORDER BY p.next_due, m.code", plan_args).fetchall()
        wo_rows = conn.execute(
            "SELECT w.id, w.pm_no, w.scheduled_date d, w.status, w.assigned_to, w.machine_id, "
            "p.title, p.frequency, m.code mcode, m.name mname FROM mnt_pm_work_orders w "
            "LEFT JOIN mnt_pm_plans p ON p.id=w.plan_id "
            "LEFT JOIN mnt_machines m ON m.id=w.machine_id "
            "WHERE " + wo_where + " ORDER BY w.scheduled_date, m.code", wo_args).fetchall()
        machines = conn.execute(
            "SELECT id, code, name FROM mnt_machines WHERE is_active=1 ORDER BY code").fetchall()
        # Imported plans often arrive with no next_due at all (450 of 452 in the
        # current fleet). They cannot sit on a date, so count them rather than
        # let the calendar imply the backlog is empty.
        undated = conn.execute(
            "SELECT COUNT(*) c FROM mnt_pm_plans WHERE active=1 "
            "AND (next_due IS NULL OR next_due='')").fetchone()["c"]
    finally:
        conn.close()

    soon = today + timedelta(days=7)

    def _state(iso, wo_status):
        if wo_status in ("completed", "closed"):
            return "completed"
        try:
            d = datetime.strptime(iso, "%Y-%m-%d").date()
        except ValueError:
            return "scheduled"
        return "overdue" if d < today else ("due_soon" if d <= soon else "scheduled")

    by_day, month_items = {}, []
    mkey = anchor.strftime("%Y-%m")
    for r in list(plan_rows) + list(wo_rows):
        row = dict(r)
        iso = (row.get("d") or "")[:10]
        item = {
            "kind": "wo" if "pm_no" in row else "plan",
            "ref": row.get("pm_no") or "",
            "title": row.get("title") or row.get("pm_no") or "PM",
            "mcode": row.get("mcode") or "—", "mname": row.get("mname") or "",
            "machine_id": row.get("machine_id"), "freq": row.get("frequency") or "",
            "who": row.get("assigned_to") or "", "date": iso,
            "state": _state(iso, row.get("status")),
        }
        if f_status and item["state"] != f_status:
            continue
        by_day.setdefault(iso, []).append(item)
        if iso.startswith(mkey):
            month_items.append(item)
    for lst in by_day.values():
        lst.sort(key=lambda i: (i["mcode"], i["title"]))

    grid = [[{"iso": d.isoformat(), "day": d.day, "dow": d.weekday(),
              "out": d.month != anchor.month, "is_today": d == today,
              "items": by_day.get(d.isoformat(), [])} for d in wk] for wk in weeks]

    keep = {}
    if f_machine:
        keep["machine"] = f_machine
    if f_freq:
        keep["freq"] = f_freq
    if f_status:
        keep["status"] = f_status
    prev_m = (anchor - timedelta(days=1)).replace(day=1)
    next_m = (anchor.replace(day=28) + timedelta(days=7)).replace(day=1)

    return render_template(
        "maintenance/calendar.html", active="maint_calendar",
        grid=grid, weeks_dow=[d.weekday() for d in weeks[0]],
        month_num=anchor.month, month_label=_cal.month_name[anchor.month], year=anchor.year,
        summary={"due": sum(1 for i in month_items if i["state"] != "completed"),
                 "overdue": sum(1 for i in month_items if i["state"] == "overdue"),
                 "completed": sum(1 for i in month_items if i["state"] == "completed")},
        total=sum(len(v) for v in by_day.values()), undated=undated,
        machines=machines, states=_CAL_STATES,
        f_machine=f_machine, f_freq=f_freq, f_status=f_status,
        url_prev=url_for("maintenance.calendar", month=prev_m.strftime("%Y-%m"), **keep),
        url_next=url_for("maintenance.calendar", month=next_m.strftime("%Y-%m"), **keep),
        url_today=url_for("maintenance.calendar", month=today.strftime("%Y-%m"), **keep),
        month_key=mkey)


# --------------------------------------------------------------------------
# Stock movements
# --------------------------------------------------------------------------
@bp.route("/stock")
@login_required
def stock():
    _require("maint_view")
    rows = _all(
        "SELECT mv.*, sp.code part_code, sp.name part_name FROM mnt_stock_movements mv "
        "LEFT JOIN mnt_spare_parts sp ON sp.id=mv.spare_id ORDER BY mv.id DESC LIMIT 200")
    return render_template("maintenance/stock.html", moves=rows, active="maint_stock")


# --------------------------------------------------------------------------
# Reports + CSV export
# --------------------------------------------------------------------------
M_REPORTS = {
    "tickets": ("Maintenance tickets", ["ticket_no", "machine_code", "priority", "status",
                "assigned_to", "department", "total_downtime_min", "created_at"],
                "SELECT ticket_no,machine_code,priority,status,assigned_to,department,"
                "total_downtime_min,created_at FROM mnt_tickets WHERE COALESCE(is_active,1)=1 ORDER BY id DESC"),
    "downtime": ("Machine downtime", ["machine_code", "tickets", "downtime_min"],
                 "SELECT machine_code, COUNT(*) tickets, SUM(total_downtime_min) downtime_min "
                 "FROM mnt_tickets WHERE production_stopped=1 AND COALESCE(is_active,1)=1 "
                 "AND status NOT IN ('cancelled','rejected') GROUP BY machine_code ORDER BY downtime_min DESC"),
    "consumption": ("Spare parts consumption", ["part_code", "part_name", "qty_issued"],
                    "SELECT part_code, part_name, SUM(qty_issued) qty_issued FROM mnt_vouchers "
                    "GROUP BY part_code, part_name ORDER BY qty_issued DESC"),
    "inventory": ("Inventory balance", ["code", "name", "category", "stock_qty", "min_level",
                  "reorder_level", "avg_cost"],
                  "SELECT code,name,category,stock_qty,min_level,reorder_level,avg_cost "
                  "FROM mnt_spare_parts ORDER BY code"),
    "lowstock": ("Low stock", ["code", "name", "stock_qty", "reorder_level"],
                 "SELECT code,name,stock_qty,reorder_level FROM mnt_spare_parts "
                 "WHERE stock_qty <= reorder_level ORDER BY stock_qty"),
    "approvals": ("Approval history", ["request_id", "level", "approver_role", "approver_user",
                  "status", "comment", "decided_at"],
                  "SELECT request_id,level,approver_role,approver_user,status,comment,decided_at "
                  "FROM mnt_approvals ORDER BY id DESC"),
    "stock": ("Stock movements", ["movement_no", "type", "spare_id", "qty", "before_qty",
              "after_qty", "performed_by", "created_at"],
              "SELECT movement_no,type,spare_id,qty,before_qty,after_qty,performed_by,created_at "
              "FROM mnt_stock_movements ORDER BY id DESC"),
}


@bp.route("/reports")
@login_required
def reports():
    _require("maint_view")
    return render_template("maintenance/reports.html", reports=M_REPORTS, active="maint_reports")


@bp.route("/reports/export/<key>.csv")
@login_required
def report_export(key):
    _require("maint_view")
    spec = M_REPORTS.get(key)
    if not spec:
        abort(404)
    label, headers, sql = spec
    if price_blind():
        headers = [h for h in headers if h != "avg_cost"]
    rows = _all(sql)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:   # _cell: codes / names / comments are typed by people -> no formula injection
        w.writerow([_cell(local(r[h]) if h.endswith("_at") else r[h]) for h in headers])
    # utf-8-sig: without the BOM Excel reads the file as the local codepage and garbles Arabic
    return Response(buf.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=mnt_{key}.csv"})


@bp.route("/reports/pdf/<key>.pdf")
@login_required
def report_pdf(key):
    _require("maint_view")
    spec = M_REPORTS.get(key)
    if not spec:
        abort(404)
    label, headers, sql = spec
    if price_blind():
        headers = [h for h in headers if h != "avg_cost"]
    rows = _all(sql)
    try:
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
    except ImportError:
        abort(503)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), title=f"TC Platform - {label}")
    styles = getSampleStyleSheet()
    elems = [Paragraph(f"TC Platform &mdash; {label}", styles["Title"]), Spacer(1, 8)]
    data = [headers] + [[local(r[h]) if h.endswith("_at") else ("" if r[h] is None else str(r[h]))
                         for h in headers] for r in rows[:500]]
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#07080b")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cccccc")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f6fa")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    elems.append(table)
    doc.build(elems)
    buf.seek(0)
    return Response(buf.read(), mimetype="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename=mnt_{key}.pdf"})


# --------------------------------------------------------------------------
# Settings / master data
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Excel import (machines / spare parts) with template + validation
# --------------------------------------------------------------------------
IMPORT_SPECS = {
    "machines": {
        "headers": ["code", "name", "type", "brand", "department", "area", "line_no",
                    "criticality", "status", "asset_tag"],
        "example": ["M-100", "Sample Sewing Machine", "Sewing", "Juki", "Production",
                    "Hall A", "L9", "high", "running", "AST-0100"],
    },
    "spares": {
        "headers": ["code", "name", "category", "uom", "stock_qty", "min_level",
                    "reorder_level", "max_level", "avg_cost", "criticality"],
        "example": ["SP-100", "Sample Needle", "needle_textile", "pcs", 100, 40, 60, 300, 0.5, "high"],
    },
    # Preventive maintenance. Unlike the two above it has no `code` of its own —
    # a plan belongs to a MACHINE, so the key is machine_code and a plan whose
    # machine is not on file is rejected with that reason rather than orphaned.
    # Two reference tables that arrive as flat files and need no cross-table
    # resolution: a code is the key, a duplicate is skipped, numbers go through
    # to_number. They share one generic handler rather than a branch each.
    "locations": {
        "required": ("code", "label_en"),
        "table": "mnt_locations", "key": "code",
        "nums": ("machines_observed", "mentions"),
        "headers": ["code", "level", "site", "building", "building_en", "floor",
                    "department", "line_no", "position_code", "label_tr",
                    "label_en", "parent_code", "machines_observed", "mentions",
                    "confidence", "notes"],
        "example": ["LINE-A-01", "line", "T&C Garments - Obour plant", "ESKİ BİNA",
                    "Old building", "1", "Sewing", "A01", "P-01", "A HATTI",
                    "Line A01", "BLD-ESKI", 24, 103, "high", ""],
    },
    "needle_costs": {
        "required": ("model",),
        "table": "mnt_needle_costs", "key": "model", "nums_optional": True,
        "nums": ("machines_qty", "needle_unit_price", "needles_per_machine",
                 "replacements_per_period", "period_cost_total"),
        "headers": ["model", "model_tokens", "machine_type_tr", "machine_type_ar",
                    "brand", "supplier", "machines_qty", "needle_unit_price",
                    "needles_per_machine", "replacements_per_period",
                    "period_cost_total", "currency", "confidence"],
        "example": ["MOL - 254 LK-1960", "LK1960|MOL254", "KÖPRÜ TAKMA OTOMATI",
                    "تركيب لوكسات", "JUKI", "ASTAS MOUSA", 72, 0.147, 2, 2,
                    42.336, "UNKNOWN - not stated in the source", "high"],
    },
    "pm_checklist": {
        "required": ("machine_code", "plan_title", "item"),
        "headers": ["machine_code", "plan_title", "item", "required",
                    "photo_required", "sort"],
        "example": ["SN-4D0EH13700", "Electronic & motor service - DUZ MAKINA",
                    "Electronic & motor service", 1, 0, 1],
    },
    # TC Terminal links (app/maintenance/machine_events.py): Egemen's numbers to
    # the platform's. A row the link created with an empty local_value is filled
    # by importing the same key (fill_blank); a value already set is never changed.
    "ext_map": {
        "required": ("ext_key",),
        "table": "mnt_ext_map", "key": "ext_key", "fill_blank": "local_value",
        "headers": ["ext_key", "ext_name", "local_value", "notes"],
        "example": ["machine:001", "Line 3 / Machine 001", "SN-4D0EH13700", ""],
    },
    "pm_plans": {
        "required": ("machine_code", "title"),
        "headers": ["machine_code", "title", "frequency", "interval_days",
                    "assigned_to", "last_done", "next_due", "active"],
        "example": ["SN-4D0EH13700", "Electronic & motor service", "quarterly",
                    84, "", "", "", 1],
    },
}

# The spare-parts columns that must be numbers.
_SPARE_NUMS = ("stock_qty", "min_level", "reorder_level", "max_level", "avg_cost")

# Header spellings that mean "this is the 5,227-machine REGISTER export, not the
# add-machines template". The register is keyed on a serial / card number and
# carries no `code` column; the template starts with one. Both tabs read CSV now,
# so the file is routed by what is IN it — an extension check would send a
# legitimate template CSV to the upsert.
#
# These are RAW spellings, matched after machine_import._norm_header has had them,
# so its alias map (FIRMA NO / asset code / card number -> card_no) stays the one
# source of truth and this list cannot drift from it. The Turkish ones are not
# decoration: 'SERİ NO' is the spelling the real register ships, and it normalises
# to `seri_no`, which no alias knows. Both casings of "seri numarası" are listed
# because dotted/dotless I make them normalise differently.
_REGISTER_HEADERS = ("serial", "serial no", "serial number", "card no",
                     "SERİ NO", "SERI NO", "SERİ NUMARASI", "Seri Numarası",
                     "KART NO", "FIRMA NO", "asset code")


def _register_keys(headers):
    """Header cells -> the keys machine_import would read them as.

    Plus the `_original` twin: the consolidated export ships every field twice as
    `x_standardized` / `x_original` and _norm_header strips only the first, so a
    file carrying the raw columns alone would look like neither a register nor a
    template and land in the template upsert.
    """
    from app.maintenance.machine_import import _norm_header
    keys = set()
    for h in headers:
        k = _norm_header(h)
        if k.endswith("_original"):
            k = _norm_header(k[:-len("_original")])
        keys.add(k)
    return keys


@bp.route("/import", methods=["GET", "POST"])
@login_required
def import_page():
    """GET: the import screen. POST: the machine-register CSV upsert (front door A;
    scripts/import_machines.py is front door B — both call the SAME
    app.maintenance.machine_import.parse_machines + upsert_machines, so they
    cannot drift). The machines / spares template tabs POST to import_run below,
    which reads the same formats through the same app.tabular.read_grid."""
    _require("maint_admin")
    from app.maintenance.machine_import import (parse_machines, upsert_machines,
                                                machine_stats)
    kind = request.args.get("kind", "machines")
    reg_result = reg_parsed = None
    if request.method == "POST":
        kind = "register"
        file = request.files.get("file")
        if not file or not file.filename:
            flash("Choose a file to import.", "error")
        else:
            try:
                rows, reg_parsed = parse_machines(io.BytesIO(file.read()))
            except Exception as exc:
                rows, reg_parsed = [], {"error": f"{type(exc).__name__}: {exc}",
                                        "rejects": [], "flagged": []}
            if reg_parsed.get("error"):
                flash(reg_parsed["error"], "error")
            else:
                conn = _db()
                try:
                    reg_result = upsert_machines(conn, rows, _u(),
                                                 source=file.filename[:120])
                    svc.audit(conn, _u(), "import", "machines", 0, None,
                              f"+{reg_result['added']}",
                              comment=f"updated {reg_result['updated']}, "
                                      f"unchanged {reg_result['unchanged']}",
                              ip=request.remote_addr)
                    conn.commit()
                except Exception as exc:
                    # upsert_machines already rolled back — the whole file is one
                    # transaction, so nothing landed half-way. Say so instead of
                    # returning a 500: re-running the import is safe.
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    flash(_msg("Import failed (%s). Nothing was written "
                               "— fix the file and run it again.")
                          % type(exc).__name__, "error")
                finally:
                    conn.close()
                if reg_result is not None:
                    flash(_msg("%s added, %s updated, %s unchanged, %s rejected.")
                          % (reg_result["added"], reg_result["updated"],
                             reg_result["unchanged"],
                             len(reg_parsed.get("rejects") or [])), "success")
    reg_stats = None
    if kind == "register":
        conn = _db()
        try:
            reg_stats = machine_stats(conn)
        finally:
            conn.close()
    return render_template("maintenance/import.html", kind=kind, result=None,
                           reg_result=reg_result, reg_parsed=reg_parsed,
                           reg_stats=reg_stats, accept=ACCEPT, active="maint_import",
                           cols=(IMPORT_SPECS.get(kind) or {}).get("headers"))


@bp.route("/import/template/<kind>.xlsx")
@login_required
def import_template(kind):
    _require("maint_admin")
    spec = IMPORT_SPECS.get(kind)
    if not spec:
        abort(404)
    if (request.args.get("fmt") or "").lower() == "csv":
        # Anyone who works in CSV needs the template in CSV — same headers, same
        # example row. utf-8-sig because Excel opens a plain utf-8 CSV as the
        # local codepage and mangles it; read_grid strips the BOM on the way back.
        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        w.writerow(spec["headers"])
        w.writerow(spec["example"])
        return Response(buf.getvalue().encode("utf-8-sig"),
                        mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=tc_{kind}_template.csv"})
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = kind
    ws.append(spec["headers"])
    ws.append(spec["example"])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(buf.read(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=tc_{kind}_template.xlsx"})


@bp.route("/import/<kind>", methods=["POST"])
@login_required
def import_run(kind):
    _require("maint_admin")
    spec = IMPORT_SPECS.get(kind)
    if not spec:
        abort(404)
    f = request.files.get("file")
    if not f or not f.filename:
        flash("m_import_choose_file", "error")
        return redirect(url_for("maintenance.import_page", kind=kind))
    try:
        # CSV (comma / semicolon / tab, utf-8 or a Turkish/Arabic codepage), .xls
        # and .xlsx all land here as strings. Format comes from the bytes, never
        # the extension — people rename files and mail systems mangle them.
        rows, meta = read_grid(f)
    except TableError as exc:
        flash(str(exc), "error")     # written to be shown to a user
        return redirect(url_for("maintenance.import_page", kind=kind))
    headers = spec["headers"]

    # The header is the first row that has ANYTHING in it, not row 0. read_grid
    # hands the sheet back verbatim, and one blank leading row (someone inserted
    # a row, an export left a gap) shifted the whole file by one: the real header
    # was read as data and the register check below saw an empty row. Measured:
    # a register with a blank first row imported a machine called "FIRMA NO" and
    # every serial after it as a plain code, which is the exact damage the
    # redirect exists to prevent.
    hdr_i = next((i for i, r in enumerate(rows) if any((c or "").strip() for c in r)),
                 len(rows))
    hdr_row = rows[hdr_i] if hdr_i < len(rows) else []

    # A machine REGISTER landed on a template tab. Don't just refuse — that is what
    # happened the first time anyone used this page. Send them to the tab that does
    # the serial-keyed upsert, and say why. Decided on the HEADER ROW: the register
    # export keys on serial / card no and has no `code` column, while the template
    # starts with one. (This used to test the extension, which now steals the CSV
    # template the user was told to fill in.)
    if kind == "machines" and hdr_row:
        hdr = _register_keys(hdr_row)
        if "code" not in hdr and (hdr & _register_keys(_REGISTER_HEADERS)):
            flash("m_import_register_tab", "error")
            return redirect(url_for("maintenance.import_page", kind="register"))

    # `;` is Excel's list separator exactly where `,` is the decimal point, so the
    # delimiter read_grid MEASURED is the evidence that `1.500` in this file means
    # one thousand five hundred, not one and a half. Without the hint a Turkish
    # stock level of 1.500 pcs imported as 1.5.
    # ponytail: the delimiter is the only signal used. A hand-built semicolon file
    # that writes dot decimals to exactly three places would read 1000x high —
    # sniff the column's own values the day one turns up.
    dec = "," if meta.get("delimiter") == ";" else None

    # Bind columns by the file's OWN header names, not by position.
    #
    # Positional binding is what made the prepared spare-parts export import
    # nothing: it carries 25 columns in its own order, so `category` landed in
    # `uom`, `spec` landed in `reorder_level`, and all 19 rows failed with
    # "reorder_level is not a number: DPX17 120 NM". Any file that is not the
    # downloaded template byte-for-byte hit this — which is every real export.
    #
    # A file whose header names none of the spec columns is treated as
    # headerless and falls back to position, so the old template still loads.
    def _norm(s):
        return re.sub(r"[^a-z0-9]+", "_", (s or "").strip().lower()).strip("_")

    file_cols = {}
    for idx, name in enumerate(hdr_row):
        key = _norm(name)
        if key and key not in file_cols:
            file_cols[key] = idx
    col_of = {h: file_cols[_norm(h)] for h in headers if _norm(h) in file_cols}
    by_name = len(col_of) >= 2          # two matches is not a coincidence
    if by_name:
        # Which columns are mandatory depends on the kind: machines and spares key
        # on `code`, a PM plan belongs to a machine and keys on `machine_code`.
        required = spec.get("required", ("code", "name"))
        missing = [h for h in required if h not in col_of]
        if missing:
            flash("m_import_missing_cols", "error")
            flash(", ".join(missing) + " — " + ", ".join(
                str(h) for h in hdr_row[:12] if str(h).strip()), "error")
            return redirect(url_for("maintenance.import_page", kind=kind))

    added, skipped, errors = 0, 0, []

    # Generic reference-table import: a flat file, a unique key, numbers via
    # to_number. Adding another such table is an IMPORT_SPECS entry, not code.
    if spec.get("table"):
        table, keycol = spec["table"], spec["key"]
        numcols = spec.get("nums", ())
        conn = _db()
        try:
            for i, row in enumerate(rows[hdr_i + 1:], start=hdr_i + 2):
                if not any((c or "").strip() for c in row):
                    continue
                d = {h: ((row[col_of[h]] if h in col_of and col_of[h] < len(row) else "")
                         or "") for h in headers} if by_name else \
                    {h: (v or "") for h, v in zip(headers, row)}
                key = str(d.get(keycol) or "").strip()
                if not key:
                    errors.append(f"Row {i}: {keycol} is required")
                    continue
                found = conn.execute(f"SELECT * FROM {table} WHERE {keycol}=?",
                                     (key,)).fetchone()
                if found:
                    fill = spec.get("fill_blank")
                    if fill and not str(found[fill] or "").strip() and str(d.get(fill) or "").strip():
                        conn.execute(f"UPDATE {table} SET {fill}=? WHERE {keycol}=?",
                                     (str(d[fill]).strip(), key))
                        added += 1
                    else:
                        skipped += 1
                    continue
                vals, bad = {}, None
                for c in numcols:
                    raw = d.get(c)
                    n = to_number(raw, decimal=dec)
                    if n is None and raw is not None and str(raw).strip():
                        # A reference table records what the source knew. The needle
                        # file writes "XXX" for a price nobody ever recorded and
                        # "#VALUE!" where Excel gave up — 21 real machine models.
                        # Refusing those rows loses the model, the supplier and the
                        # machine count to save a price that was never there;
                        # importing 0.00 would be worse still, because a zero on a
                        # cost report reads as free. NULL says "not on file".
                        if not spec.get("nums_optional"):
                            bad = f"Row {i}: {c} is not a number: {str(raw).strip()}"
                            break
                        n = None
                    vals[c] = n
                if bad:
                    errors.append(bad)
                    continue
                cols = [h for h in headers]
                conn.execute(
                    f"INSERT INTO {table} ({','.join(cols)},created_at) VALUES "
                    f"({','.join('?' for _ in cols)},datetime('now'))",
                    tuple(vals[h] if h in numcols else (d.get(h) or None) for h in cols))
                added += 1
            svc.audit(conn, _u(), "import", kind, 0, None, f"+{added}",
                      comment=f"skipped {skipped}", ip=request.remote_addr)
            conn.commit()
        finally:
            conn.close()
        if not added and not skipped and not errors:
            flash("m_import_nothing", "error")
        return render_template("maintenance/import.html", kind=kind,
                               result={"added": added, "skipped": skipped, "errors": errors},
                               accept=ACCEPT, active="maint_import",
                               cols=spec.get("headers"))

    if kind == "pm_checklist":
        conn = _db()
        try:
            plans = {(r["code"], r["title"]): r["pid"] for r in conn.execute(
                "SELECT m.code code, p.title title, p.id pid FROM mnt_pm_plans p "
                "JOIN mnt_machines m ON m.id = p.machine_id")}
            for i, row in enumerate(rows[hdr_i + 1:], start=hdr_i + 2):
                if not any((c or "").strip() for c in row):
                    continue
                d = {h: ((row[col_of[h]] if h in col_of and col_of[h] < len(row) else "")
                         or "") for h in headers} if by_name else                     {h: (v or "") for h, v in zip(headers, row)}
                mcode = str(d.get("machine_code") or "").strip()
                title = str(d.get("plan_title") or "").strip()
                item = str(d.get("item") or "").strip()
                if not (mcode and title and item):
                    errors.append(f"Row {i}: machine_code, plan_title and item are required")
                    continue
                pid = plans.get((mcode, title))
                if pid is None:
                    # A checklist item with no plan is a check nobody will ever be
                    # asked to perform. Refuse it and say which plan is missing.
                    errors.append(f"Row {i}: no plan '{title}' on machine {mcode} — "
                                  "import the maintenance plans first")
                    continue
                if conn.execute("SELECT 1 FROM mnt_pm_checklist WHERE plan_id=? AND item=?",
                                (pid, item)).fetchone():
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO mnt_pm_checklist (plan_id,item,required,photo_required,sort) "
                    "VALUES (?,?,?,?,?)",
                    (pid, item,
                     0 if str(d.get("required") or "1").strip() in ("0", "no", "false") else 1,
                     1 if str(d.get("photo_required") or "0").strip() in ("1", "yes", "true") else 0,
                     int(to_number(d.get("sort"), default=1) or 1)))
                added += 1
            svc.audit(conn, _u(), "import", "pm_checklist", 0, None, f"+{added}",
                      comment=f"skipped {skipped}", ip=request.remote_addr)
            conn.commit()
        finally:
            conn.close()
        if not added and not skipped and not errors:
            flash("m_import_nothing", "error")
        return render_template("maintenance/import.html", kind=kind,
                               result={"added": added, "skipped": skipped, "errors": errors},
                               accept=ACCEPT, active="maint_import",
                               cols=spec.get("headers"))

    if kind == "pm_plans":
        conn = _db()
        try:
            ids = {r["code"]: r["id"] for r in
                   conn.execute("SELECT id, code FROM mnt_machines")}
            for i, row in enumerate(rows[hdr_i + 1:], start=hdr_i + 2):
                if not any((c or "").strip() for c in row):
                    continue
                d = {h: ((row[col_of[h]] if h in col_of and col_of[h] < len(row) else "")
                         or "") for h in headers} if by_name else \
                    {h: (v or "") for h, v in zip(headers, row)}
                mcode = str(d.get("machine_code") or "").strip()
                title = str(d.get("title") or "").strip()
                if not mcode or not title:
                    errors.append(f"Row {i}: machine_code and title are both required")
                    continue
                mid = ids.get(mcode)
                if mid is None:
                    # Never orphan a plan. A PM plan pointing at a machine that is
                    # not on file is preventive maintenance that silently covers
                    # nothing, which is worse than a refused row.
                    errors.append(f"Row {i}: no machine with code {mcode} — "
                                  "import the machine register first")
                    continue
                if conn.execute("SELECT 1 FROM mnt_pm_plans WHERE machine_id=? AND title=?",
                                (mid, title)).fetchone():
                    skipped += 1          # re-importing must not duplicate plans
                    continue
                days = to_number(d.get("interval_days"), decimal=dec)
                if days is None or days <= 0:
                    errors.append(f"Row {i}: interval_days is not a positive number: "
                                  f"{str(d.get('interval_days') or '').strip() or '(blank)'}")
                    continue
                dates, bad = {}, False
                for col in ("last_done", "next_due"):    # stored ISO, or the heat map 500s
                    raw = str(d.get(col) or "").strip()
                    dates[col] = svc.iso_day(raw) if raw else None
                    if raw and not dates[col]:
                        errors.append(f"Row {i}: {col} is not a date (use YYYY-MM-DD or DD/MM/YYYY): {raw}")
                        bad = True
                if bad:
                    continue
                active = str(d.get("active") or "1").strip().lower()
                conn.execute(
                    "INSERT INTO mnt_pm_plans (machine_id,title,frequency,interval_days,"
                    "assigned_to,last_done,next_due,active,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,datetime('now'))",
                    (mid, title, (d.get("frequency") or "monthly"), int(days),
                     (d.get("assigned_to") or None), dates["last_done"], dates["next_due"],
                     0 if active in ("0", "no", "false", "hayır", "لا") else 1))
                added += 1
            svc.audit(conn, _u(), "import", "pm_plans", 0, None, f"+{added}",
                      comment=f"skipped {skipped}", ip=request.remote_addr)
            conn.commit()
        finally:
            conn.close()
        if not added and not skipped and not errors:
            flash("m_import_nothing", "error")
        return render_template("maintenance/import.html", kind=kind,
                               result={"added": added, "skipped": skipped, "errors": errors},
                               accept=ACCEPT, active="maint_import",
                               cols=spec.get("headers"))

    conn = _db()
    try:
        table = "mnt_machines" if kind == "machines" else "mnt_spare_parts"
        for i, row in enumerate(rows[hdr_i + 1:], start=hdr_i + 2):  # after the header
            if not any((c or "").strip() for c in row):
                continue          # CSV keeps trailing blank lines; xlsx never had them
            # "" -> None so a blank cell still writes NULL, exactly as the
            # openpyxl path did.
            if by_name:
                d = {h: ((row[col_of[h]] or None) if h in col_of
                         and col_of[h] < len(row) else None) for h in headers}
            else:
                d = {h: (v or None) for h, v in zip(headers, row)}
            code = str(d.get("code") or "").strip()
            if not code:
                errors.append(f"Row {i}: missing code")
                continue
            if conn.execute(f"SELECT 1 FROM {table} WHERE code=?", (code,)).fetchone():
                skipped += 1
                continue
            # Numbers via to_number, because the same Turkish Excel that writes a
            # semicolon CSV writes `12,50` for twelve and a half — float() rejected
            # the whole row for it. Contract unchanged otherwise: a BLANK cell is
            # still 0, and a cell that is genuinely not a number is still REJECTED
            # with its row, never silently zeroed — that would be a stock level.
            nums, bad = {}, None
            for key in _SPARE_NUMS if kind == "spares" else ():
                raw = d.get(key)
                n = to_number(raw, decimal=dec)
                if n is None:
                    if raw is None or not str(raw).strip():
                        n = 0.0
                    else:
                        bad = f"Row {i}: {key} is not a number: {str(raw).strip()}"
                        break
                nums[key] = n
            if bad:
                errors.append(bad)
                continue
            try:
                if kind == "machines":
                    conn.execute(
                        "INSERT INTO mnt_machines (code,name,type,brand,department,area,line_no,"
                        "criticality,status,qr_token,created_at,asset_tag) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (code, d.get("name"), d.get("type"), d.get("brand"), d.get("department"),
                         d.get("area"), str(d.get("line_no") or ""),
                         (d.get("criticality") or "medium"), (d.get("status") or "running"),
                         "MQR" + code.replace("-", ""), svc._now(),
                         str(d.get("asset_tag") or "").strip() or None))
                else:
                    qty = nums["stock_qty"]
                    cur = conn.execute(
                        "INSERT INTO mnt_spare_parts (code,name,category,uom,stock_qty,min_level,"
                        "reorder_level,max_level,avg_cost,criticality,qr_token,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                        (code, d.get("name"), (d.get("category") or "other"), (d.get("uom") or "pcs"),
                         qty, nums["min_level"], nums["reorder_level"],
                         nums["max_level"], nums["avg_cost"],
                         (d.get("criticality") or "medium"), "PQR" + code.replace("-", "")))
                    if qty:
                        # Number the movement from its OWN row id (collision-free), like
                        # _move_stock. The old COUNT(*)+1 scheme repeats a number after any
                        # id gap (a rolled-back insert advances the sequence on Postgres) and
                        # violates the UNIQUE(movement_no) constraint -> failed import.
                        mv = conn.execute(
                            "INSERT INTO mnt_stock_movements (type,spare_id,qty,before_qty,"
                            "after_qty,performed_by,notes,created_at) VALUES (?,?,?,?,?,?,?,datetime('now'))",
                            ("opening", cur.lastrowid, qty, 0, qty,
                             _u()["username"], "Imported opening balance"))
                        conn.execute("UPDATE mnt_stock_movements SET movement_no=? WHERE id=?",
                                     (svc.doc_no("STK", mv.lastrowid), mv.lastrowid))
                added += 1
            except (ValueError, TypeError) as exc:
                errors.append(f"Row {i}: {type(exc).__name__}")
        conn.commit()
        svc.audit(conn, _u(), "import", kind, 0, None, f"+{added}", comment=f"skipped {skipped}",
                  ip=request.remote_addr)
        conn.commit()
    finally:
        conn.close()
    # Nothing added, nothing skipped, nothing wrong: the file parsed but held no
    # rows we could use — a headerless export whose only line was eaten as the
    # header, or a sheet of notes. Rendering the ordinary result panel says
    # "0 added, 0 errors" in green, which reads as success and is how a failed
    # load goes unnoticed. Say it out loud instead.
    if not added and not skipped and not errors:
        flash("m_import_nothing", "error")
    return render_template("maintenance/import.html", kind=kind,
                           result={"added": added, "skipped": skipped, "errors": errors},
                           accept=ACCEPT, active="maint_settings",
                           cols=spec.get("headers"))


# --------------------------------------------------------------------------
# Workflow & Governance — the documented, admin-configurable workflow
# --------------------------------------------------------------------------
@bp.route("/workflow")
@login_required
def workflow():
    _require("maint_view")
    conn = _db()
    try:
        # The stored prose is picked SERVER-SIDE for this reader's language; static
        # labels stay data-i18n and are swapped client-side from the same lang_pref.
        d = wf.page_data(conn, lang=(_u().get("lang_pref") or "en"))
        # who changed a rule, and when. Written since the page was built,
        # readable by nothing until now.
        # ...and only the super admin reads it (owner, 2026-11-29: audit trail)
        changes = wf.change_log(conn) if (_u() or {}).get("role") == "super_admin" else []
    finally:
        conn.close()
    return render_template("maintenance/workflow.html", d=d, wf=wf, changes=changes,
                           active="maint_workflow")


@bp.route("/workflow/setting", methods=["POST"])
@login_required
def workflow_setting():
    _require("maint_admin")
    key = request.form.get("key") or ""
    conn = _db()
    try:
        if request.form.get("reset"):
            ok, msg = wf.reset_setting(conn, key, _u())
        else:
            ok, msg = wf.set_setting(conn, key, request.form.get("value"), _u())
    finally:
        conn.close()
    flash("m_saved" if ok else _refusal(msg), "success" if ok else "error")
    # the same knobs are editable from Settings: go back where the admin was
    return redirect(url_for("maintenance.settings" if request.form.get("back") == "settings"
                            else "maintenance.workflow"))


@bp.route("/workflow/text", methods=["POST"])
@login_required
def workflow_text():
    """One editor for every explanation block (and a stage's signing role)."""
    _require("maint_admin")
    kind, key = request.form.get("kind") or "", request.form.get("key") or ""
    conn = _db()
    try:
        if request.form.get("reset"):
            ok, msg = wf.reset_text(conn, kind, key, _u())
        else:
            # A language absent from the form stays untouched (set_text skips None),
            # so saving one language never blanks the other two.
            ok, msg = wf.set_text(conn, kind, key, request.form.get("explanation"), _u(),
                                  role=request.form.get("role"),
                                  ar=request.form.get("explanation_ar"),
                                  tr=request.form.get("explanation_tr"))
    finally:
        conn.close()
    flash("m_saved" if ok else _refusal(msg), "success" if ok else "error")
    return redirect(url_for("maintenance.workflow"))


@bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    """Only the settings the code really reads, each translated and explained: the
    workflow knobs (saved through /workflow/setting), the shift start times (here),
    the sticker switch (on Labels). Keys nothing reads are not shown."""
    _require("maint_admin")
    from app.maintenance import machine_screen as ms
    if request.method == "POST":
        val = " ".join((request.form.get("shift_starts") or "").split())[:40]
        starts = ms.parse_shift_starts(val)
        if not starts:
            flash("Write 1 to 3 shift start times, like 07:00,15:00,23:00.", "error")
        else:
            val = ",".join("%02d:%02d" % divmod(x, 60) for x in starts)
            conn = _db()
            try:
                old = svc._setting(conn, "shift_starts")
                if not conn.execute("UPDATE mnt_settings SET value=? WHERE key='shift_starts'", (val,)).rowcount:
                    conn.execute("INSERT INTO mnt_settings (key,value) VALUES ('shift_starts',?)", (val,))
                svc.audit(conn, _u(), "setting_change", "setting", None, old, "shift_starts=" + val,
                          ip=request.remote_addr)
                conn.commit()
            finally:
                conn.close()
            flash("m_saved", "success")
        return redirect(url_for("maintenance.settings"))
    lang = _lang() if _lang() in ("en", "ar", "tr") else "en"
    conn = _db()
    try:
        matrix = conn.execute("SELECT * FROM mnt_approval_matrix ORDER BY id").fetchall()
        knobs = wf.page_data(conn, lang=lang)["settings"]
        shift = {"value": svc._setting(conn, "shift_starts", ms.SHIFT_DEFAULT), "now": ms.current_shift(conn)}
        public_on = svc._setting(conn, "public_qr_report", "1") == "1"
        counts = {
            "machines": conn.execute("SELECT COUNT(*) c FROM mnt_machines").fetchone()["c"],
            "spares": conn.execute("SELECT COUNT(*) c FROM mnt_spare_parts").fetchone()["c"],
            "tickets": conn.execute("SELECT COUNT(*) c FROM mnt_tickets").fetchone()["c"],
        }
        demo = None
        if _u().get("role") == "super_admin":
            from app.maintenance import demo_data
            demo = demo_data.summary(demo_data.plan(conn))
    finally:
        conn.close()
    return render_template("maintenance/settings.html", matrix=matrix, knobs=knobs, wf=wf, lang=lang,
                           shift=shift, public_on=public_on, counts=counts, demo=demo,
                           active="maint_settings")


@bp.route("/settings/remove-demo", methods=["POST"])
@login_required
def remove_demo():
    """Super admin only: delete the seeded demo machines/spares/tickets (see demo_data)."""
    if _u().get("role") != "super_admin":
        abort(403)
    if request.form.get("confirm") != "DELETE":
        flash("Type DELETE to confirm.", "error")
        return redirect(url_for("maintenance.settings"))
    from app.maintenance import demo_data
    conn = _db()
    try:
        done = demo_data.remove(conn)
        svc.audit(conn, _u(), "demo_removed", "setting", None, None,
                  "machines=%s spares=%s tickets=%s hidden=%s" % (
                      ",".join(done["del_machines"]), ",".join(done["del_spares"]),
                      ",".join(done["del_tickets"]), ",".join(done["hide_machines"] + done["hide_spares"])),
                  ip=request.remote_addr)
        conn.commit()
    finally:
        conn.close()
    flash("m_saved", "success")
    return redirect(url_for("maintenance.settings"))


# --------------------------------------------------------------------------
# QR code generation
# --------------------------------------------------------------------------
@bp.route("/qr/<kind>/<int:eid>.png")
@login_required
def qr(kind, eid):
    _require("maint_view")
    try:
        import qrcode
    except ImportError:
        abort(503)
    if kind == "machine":
        # the secret sticker token on the public host: anyone can report a fault without
        # signing in (/q/<token>); old stickers with /m/<code> keep working (login).
        # The token lives in THIS database, so printed from another copy (LAN vs cloud)
        # the sticker points back at this copy; labels.html tells them where to print.
        from app.maintenance.machine_screen import ensure_qr_token
        from app.routes.maintenance_machine import sticker_here
        conn = _db()
        try:
            tok = ensure_qr_token(conn, eid)
        finally:
            conn.close()
        if not tok:
            abort(404)
        base = ((getattr(Config, "PUBLIC_URL", "") or "").strip() if sticker_here() else "") or request.url_root
        base = base.rstrip("/")
        target = base + url_for("maintenance.public_report", token=tok)
    elif kind == "spare":
        target = url_for("maintenance.spare_profile", sid=eid, _external=True)
    elif kind == "ticket":
        target = url_for("maintenance.ticket_detail", tid=eid, _external=True)
    else:
        abort(404)
    img = qrcode.make(target)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    # a label sheet asks for up to 300 of these; the image only changes if the code does
    return Response(buf.getvalue(), mimetype="image/png", headers={"Cache-Control": "private, max-age=3600"})


from app.routes import maintenance_preorders  # noqa: E402,F401  suggested pre-orders (routes on bp)
from app.routes import maintenance_machine  # noqa: E402,F401  the one machine screen (routes on bp)
from app.routes import maintenance_heatmap  # noqa: E402,F401  the machine heat map (routes on bp)
