"""HR lane J — end-of-service extras on top of services.py (P2.5):

  * assets     item-by-item return list (HR personnel, or whoever holds the assets clearance step);
               the clr_assets sign-off is refused while an item is still pending
  * kt         knowledge-transfer checklist (the leaver's direct manager or HR); clr_production is
               refused while an item is pending
  * survey     the leaver fills their own exit survey once, from /hr/me/exit. Answers are confidential:
               per exit only for hrm_sensitive_view; in the insights only aggregated and only when
               at least MIN_GROUP surveys exist (no small cells that point at a person)
  * rehire     rehire / not eligible / blacklist flag (HR with hrm_exit_manage + hrm_sensitive_view)
  * experience certificate (letters.issue 'experience') once the exit is completed
  * team       the leaver's direct reports move to another manager before HR signs the clearance
  * lines      what Finance adds to the settlement by hand, on the settlement step only, and its answer to
               each payroll item no salary will take any more (pay_items.py)
  * payment    how the approved total was settled: paid, collected, waived or a legal claim
  * statement  the settlement as a PDF: HR and Payroll, and the leaver once it is approved
  * withdrawal the employee asks to take the resignation back; HR decides (services.cancel)
"""
import io
import json
from decimal import Decimal

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm import workflow as wf
from app.hrm.core import services as S
from app.security import user_has_permission

ASSET_STATUSES = ("pending", "returned", "lost", "waived")
KT_STATUSES = ("pending", "done", "not_needed")
REHIRE = ("eligible", "not_eligible", "blacklisted")
QUESTIONS = ("q_role", "q_manager", "q_pay", "q_growth", "q_conditions")   # 1..5
RECOMMEND = ("yes", "no", "unsure")
MIN_GROUP = 3
OPEN = ("in_progress", "approved")


def _exit(conn, xid):
    r = conn.execute("SELECT * FROM hrm_exits WHERE id=?", (xid,)).fetchone()
    return dict(r) if r else None


def _is_leaver(conn, user, x):
    return wf._employee_of_user(conn, user["id"]) == x["employee_id"]


def _is_manager(conn, user, x):
    me = wf._employee_of_user(conn, user["id"])
    return bool(me) and bool(conn.execute("SELECT 1 FROM prob_employees WHERE id=? AND manager_employee_id=?",
                                          (x["employee_id"], me)).fetchone())


def _has_step(user, x, step):
    return any(t["instance_id"] == x["wf_instance_id"] and t["step_key"] == step for t in wf.pending_for(user))


def _hr(user):
    return user_has_permission(user, "hrm_exit_manage")


def _in_scope(conn, user, x):
    """users.scope_department, as the exit page itself applies it."""
    sql, args = S.dept_scope_sql(user, "e")
    return bool(conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}",
                             [x["employee_id"]] + args).fetchone())


def _hr_here(conn, user, x):
    return _hr(user) and _in_scope(conn, user, x)


def can_assets(conn, user, x):
    return not _is_leaver(conn, user, x) and (_hr_here(conn, user, x) or _has_step(user, x, "clr_assets"))


def can_kt(conn, user, x):
    return not _is_leaver(conn, user, x) and (_hr_here(conn, user, x) or _is_manager(conn, user, x))


def lists(conn, xid):
    return {"assets": [dict(r) for r in conn.execute("SELECT * FROM hrm_exit_assets WHERE exit_id=? ORDER BY id", (xid,))],
            "kt": [dict(r) for r in conn.execute("SELECT * FROM hrm_exit_kt WHERE exit_id=? ORDER BY id", (xid,))]}


def _guarded(xid, user, gate, fn):
    conn = get_db()
    try:
        x = _exit(conn, xid)
        if not x:
            return "hrm.exit.err.not_found"
        if x["status"] not in OPEN:
            return "hrm.exit.err.closed"
        if not gate(conn, user, x):
            return "hrm.exit.err.forbidden"
        err = fn(conn, x)
        if err:
            conn.rollback()
            return err
        conn.commit()
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def asset_add(xid, user, form):
    item = (form.get("item") or "").strip()[:120]
    qty = S.to_int(form.get("qty")) or 1

    def go(conn, x):
        if not item or qty < 1 or qty > 999:
            return "hrm.exit.err.item"
        conn.execute("INSERT INTO hrm_exit_assets (exit_id, item, tag, qty, status, note, created_by, created_at) "
                     "VALUES (?,?,?,?, 'pending', ?,?,?)", (x["id"], item, (form.get("tag") or "").strip()[:60] or None,
                                                           qty, (form.get("note") or "").strip()[:300] or None,
                                                           user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_exit_asset_add", f"{x['reference']}: {item}")
    return _guarded(xid, user, can_assets, go)


def asset_set(xid, aid, user, status, note=None):
    def go(conn, x):
        if status not in ASSET_STATUSES[1:]:
            return "hrm.exit.err.item"
        if status in ("lost", "waived") and not (note or "").strip():
            return "hrm.exit.err.note_required"
        a = conn.execute("SELECT status, custody_id FROM hrm_exit_assets WHERE id=? AND exit_id=?", (aid, x["id"])).fetchone()
        if not a:
            return "hrm.exit.err.not_found"
        text = (note or "").strip()[:300] or None
        conn.execute("UPDATE hrm_exit_assets SET status=?, note=COALESCE(?, note), done_by=?, done_at=? WHERE id=?",
                     (status, text, user.get("username"), utcnow(), aid))
        if a["custody_id"] and status == "returned":           # one truth: the employee file gets it back too
            conn.execute("UPDATE hrm_custody SET returned_on=?, returned_by=? WHERE id=? AND returned_on IS NULL",
                         (S.today().isoformat(), user.get("username"), a["custody_id"]))
        elif a["custody_id"]:                                  # never came back: it stays open on the file, with why
            conn.execute("UPDATE hrm_custody SET returned_on=NULL, returned_by=NULL, note=? WHERE id=?",
                         (f"{x['reference']}: {status} - {text}"[:300], a["custody_id"]))
        S.audit(conn, user, "hrm_exit_asset_" + status, f"{x['reference']}: item {aid}: {a['status']} -> {status}")
    return _guarded(xid, user, can_assets, go)


def kt_add(xid, user, form):
    item = (form.get("item") or "").strip()[:200]

    def go(conn, x):
        if not item:
            return "hrm.exit.err.item"
        try:
            due = S.iso(form.get("due_date"))
        except S.Err as e:
            return e.code
        conn.execute("INSERT INTO hrm_exit_kt (exit_id, item, receiver, due_date, status, created_by, created_at) "
                     "VALUES (?,?,?,?, 'pending', ?,?)", (x["id"], item, (form.get("receiver") or "").strip()[:120] or None,
                                                          due, user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_exit_kt_add", f"{x['reference']}")
    return _guarded(xid, user, can_kt, go)


def kt_set(xid, kid, user, status):
    def go(conn, x):
        if status not in KT_STATUSES[1:]:
            return "hrm.exit.err.item"
        if not (conn.execute("UPDATE hrm_exit_kt SET status=?, done_by=?, done_at=? WHERE id=? AND exit_id=?",
                             (status, user.get("username"), utcnow(), kid, x["id"])).rowcount or 0):
            return "hrm.exit.err.not_found"
        S.audit(conn, user, "hrm_exit_kt_" + status, f"{x['reference']}: item {kid}")
    return _guarded(xid, user, can_kt, go)


# ---- the leaver's own survey ------------------------------------------------------------------
def my_open_exit(user):
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        r = me and conn.execute("SELECT * FROM hrm_exits WHERE employee_id=? AND status IN ('in_progress','approved') "
                                "ORDER BY id DESC LIMIT 1", (me,)).fetchone()
        if not r:
            return None
        x = dict(r)
        x["survey_done"] = bool(conn.execute("SELECT 1 FROM hrm_exit_surveys WHERE exit_id=?", (x["id"],)).fetchone())
        x["kt"] = lists(conn, x["id"])["kt"]
        return x
    finally:
        conn.close()


def submit_survey(user, form):
    from app.hrm.exit.services import REASONS
    answers = {}
    for q in QUESTIONS:
        v = S.to_int(form.get(q))
        if v is None or not 1 <= v <= 5:
            return "hrm.exit.err.survey_incomplete"
        answers[q] = v
    reason = form.get("reason_code") if form.get("reason_code") in REASONS else None
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        x = me and conn.execute("SELECT * FROM hrm_exits WHERE employee_id=? AND status IN ('in_progress','approved') "
                                "ORDER BY id DESC LIMIT 1", (me,)).fetchone()
        if not x:
            return "hrm.exit.err.forbidden"
        if conn.execute("SELECT 1 FROM hrm_exit_surveys WHERE exit_id=?", (x["id"],)).fetchone():
            return "hrm.exit.err.survey_done"
        # no user / employee column: the row is tied to the exit only, never to who typed it
        conn.execute("INSERT INTO hrm_exit_surveys (exit_id, answers_json, reason_code, recommend, comment, submitted_at) "
                     "VALUES (?,?,?,?,?,?)", (x["id"], json.dumps(answers), reason,
                                              form.get("recommend") if form.get("recommend") in RECOMMEND else None,
                                              (form.get("comment") or "").strip()[:1500] or None, utcnow()))
        S.audit(conn, user, "hrm_exit_survey", x["reference"])         # that it was filled, not what it says
        conn.commit()
        return None
    finally:
        conn.close()


def survey_for(conn, user, x):
    """One exit's survey — confidential (services.can_interview), never the leaver themself."""
    from app.hrm.exit.services import can_interview
    if not can_interview(user) or _is_leaver(conn, user, x) or not _in_scope(conn, user, x) or x["kind"] == "death":
        return None
    r = conn.execute("SELECT * FROM hrm_exit_surveys WHERE exit_id=?", (x["id"],)).fetchone()
    if not r:
        return {"done": False}
    return dict(r, done=True, answers=json.loads(r["answers_json"] or "{}"))


def survey_insights(user):
    """Averages per question and recommend counts inside the reader's department scope; suppressed
    below MIN_GROUP responses."""
    conn = get_db()
    try:
        sql, args = S.dept_scope_sql(user, "e")
        rows = [dict(r) for r in conn.execute(
            "SELECT v.answers_json, v.recommend FROM hrm_exit_surveys v JOIN hrm_exits x ON x.id=v.exit_id "
            f"JOIN prob_employees e ON e.id=x.employee_id WHERE {sql}", args)]
    finally:
        conn.close()
    n = len(rows)
    if n < MIN_GROUP:
        return {"n": n, "suppressed": True, "min": MIN_GROUP}
    avg = {}
    for q in QUESTIONS:
        vals = [json.loads(r["answers_json"] or "{}").get(q) for r in rows]
        vals = [v for v in vals if isinstance(v, int)]
        avg[q] = round(sum(vals) / len(vals), 1) if vals else None
    rec = {k_: sum(1 for r in rows if r["recommend"] == k_) for k_ in RECOMMEND}
    return {"n": n, "suppressed": False, "min": MIN_GROUP, "avg": avg, "recommend": rec}


# ---- rehire flag ------------------------------------------------------------------------------
def can_rehire_flag(user):
    return _hr(user) and user_has_permission(user, "hrm_sensitive_view")


def set_rehire(xid, user, status, note):
    if not can_rehire_flag(user):
        return "hrm.exit.err.forbidden"
    if status not in REHIRE:
        return "hrm.exit.err.item"
    note = (note or "").strip()[:300]
    if status != "eligible" and not note:
        return "hrm.exit.err.note_required"
    conn = get_db()
    try:
        x = _exit(conn, xid)
        if not x or x["status"] == "cancelled":
            return "hrm.exit.err.not_found"
        if _is_leaver(conn, user, x) or not _in_scope(conn, user, x):
            return "hrm.exit.err.forbidden"
        conn.execute("UPDATE hrm_exits SET rehire_status=?, rehire_note=?, rehire_by=?, rehire_at=? WHERE id=?",
                     (status, note or None, user.get("username"), utcnow(), xid))
        S.audit(conn, user, "hrm_exit_rehire", f"{x['reference']}: {status}")
        conn.commit()
        return None
    finally:
        conn.close()


def rehire_of_employee(conn, emp_id):
    r = conn.execute("SELECT rehire_status, rehire_note, reference FROM hrm_exits WHERE employee_id=? AND "
                     "rehire_status IS NOT NULL ORDER BY id DESC LIMIT 1", (emp_id,)).fetchone()
    return dict(r) if r else None


# ---- experience certificate --------------------------------------------------------------------
def experience_pdf(xid, user, lang="en"):
    """HR (exit view / manage) prints the experience certificate of a completed exit. Audited + numbered."""
    from app.hrm.core import letters
    if not user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage")):
        return None
    conn = get_db()
    try:
        x = _exit(conn, xid)
        if not x or x["status"] != "completed" or _is_leaver(conn, user, x):
            return None
        sql, args = S.dept_scope_sql(user, "e")
        if not conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [x["employee_id"]] + args).fetchone():
            return None
        emp = S.get_employee(conn, x["employee_id"], lang)
        emp["exit_date"] = emp.get("exit_date") or x["lwd"]
        pdf = letters.issue(conn, "experience", emp, user)
        conn.commit()
        return pdf, emp["employee_code"]
    finally:
        conn.close()


# ---- the leaver's team ------------------------------------------------------------------------
def can_team(conn, user, x):
    from app.hrm.exit.services import can_cancel
    return can_cancel(user) and _in_scope(conn, user, x) and not _is_leaver(conn, user, x)


def move_team(xid, user, manager_id):
    """Every active direct report of the leaver moves to one new manager. When the new manager is one
    of them, he reports to the leaver's own manager from now on."""
    from app.hrm.exit.services import open_reports
    new = S.to_int(manager_id)

    def go(conn, x):
        team = open_reports(conn, x["employee_id"])
        if not team:
            return "hrm.exit.err.no_team"
        m = new and conn.execute(f"SELECT e.id, e.employee_code FROM prob_employees e WHERE e.id=? AND "
                                 f"COALESCE(e.is_deleted,0)=0 AND {S.ACTIVE_SQL}", (new,)).fetchone()
        if not m or new == x["employee_id"]:
            return "hrm.exit.err.new_manager"
        leaver = conn.execute("SELECT employee_code, manager_employee_id, user_id FROM prob_employees WHERE id=?",
                              (x["employee_id"],)).fetchone()
        ids = {t["id"] for t in team}
        up, seen = new, set()               # a manager from deeper in this team would report to himself
        while new not in ids and up and up not in seen:
            if up == x["employee_id"]:
                return "hrm.exit.err.manager_loop"
            seen.add(up)
            r = conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (up,)).fetchone()
            up = r and r["manager_employee_id"]
        why, by = f"manager left ({x['reference']})", user.get("username")
        was = leaver["user_id"]                         # the account itself: it may be closed already
        for t in team:
            to = leaver["manager_employee_id"] if t["id"] == new else new
            conn.execute("UPDATE prob_employees SET manager_employee_id=?, updated_at=? WHERE id=?", (to, utcnow(), t["id"]))
            e = conn.execute("SELECT * FROM prob_employees WHERE id=?", (t["id"],)).fetchone()
            S.write_assignment(conn, t["id"], dict(e), S.today().isoformat(), why, user)
            now_mgr = wf._manager_of(conn, t["id"])
            if was:                                     # what waits for the leaver about this person follows them
                wf.reassign_tasks(conn, was, why, by, to_user_id=now_mgr, employee_id=t["id"])
            if was and x["access_closed_at"]:           # ... also what the closed account already handed to its own manager
                _follow_team(conn, was, t["id"], now_mgr, why, by)
        S.audit(conn, user, "hrm_exit_team_moved", f"{x['reference']}: {len(team)} reports, manager "
                f"{leaver['employee_code']} -> {m['employee_code']}")
    return _guarded(xid, user, can_team, go)


def _follow_team(conn, leaver_uid, emp_id, new_uid, why, by):
    name = conn.execute("SELECT username FROM users WHERE id=?", (leaver_uid,)).fetchone()["username"]
    for t in conn.execute("SELECT t.* FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id WHERE t.status='open' "
                          "AND t.named_by IS NULL AND i.status='open' AND (i.subject_type<>'employee' OR i.subject_id=?) AND EXISTS (SELECT 1 "
                          "FROM hrm_wf_log l WHERE l.task_id=t.id AND l.action='reassign' AND l.reason LIKE ?)", (emp_id, f"{name} -> %")).fetchall():
        inst = wf._load(conn, t["instance_id"])
        if t["assignee_user_id"] != new_uid and \
                wf._subject_employee(inst, json.loads(inst["context_json"] or "{}")) == emp_id:
            wf._move(conn, inst, t, why, by, new_uid, "hr_manager", skip={leaver_uid})


# ---- settlement lines typed by Finance ----------------------------------------------------------
def can_lines(conn, user, x):
    return not _is_leaver(conn, user, x) and (_has_step(user, x, "settlement") or _has_step(user, x, "notice_deduction"))


def line_add(xid, user, form):
    label, reason = (form.get("label") or "").strip()[:80], (form.get("reason") or "").strip()[:300]

    def go(conn, x):
        try:
            amt = k.money(k.western((form.get("amount") or "").strip()))
            ok = 0 < amt < 100000000
        except Exception:
            ok = False
        if not ok or not label or not reason or form.get("side") not in ("add", "deduct"):
            return "hrm.exit.err.line"
        lid = conn.execute("INSERT INTO hrm_exit_lines (exit_id, label, amount, reason, created_by, created_at) "
                           "VALUES (?,?,?,?,?,?)", (x["id"], label, str(amt if form["side"] == "add" else -amt), reason,
                                                    user.get("username"), utcnow())).lastrowid
        S.audit(conn, user, "hrm_exit_line_add", f"{x['reference']}: line {lid} {form['side']} {label}: {reason[:200]}")
    return _guarded(xid, user, can_lines, go)


def item_answer(xid, user, form):
    from app.hrm.exit import pay_items
    return _guarded(xid, user, can_lines, lambda conn, x: pay_items.answer(conn, x, user, form))


def line_del(xid, lid, user):
    def go(conn, x):
        r = conn.execute("SELECT label FROM hrm_exit_lines WHERE id=? AND exit_id=?", (lid, x["id"])).fetchone()
        if not r:
            return "hrm.exit.err.not_found"
        conn.execute("DELETE FROM hrm_exit_lines WHERE id=?", (lid,))
        S.audit(conn, user, "hrm_exit_line_del", f"{x['reference']}: line {lid} {r['label']}")
    return _guarded(xid, user, can_lines, go)


# ---- how the approved total was settled -----------------------------------------------------------
METHODS = ("bank", "cash", "cheque")


def _total(x):
    ws = json.loads(x["settlement_json"]) if x.get("settlement_json") else {}
    return ws.get("total") if ws.get("complete") else None


def pay_choices(conn, user, x):
    """The outcomes this user may record on an approved exit. Money moved is Payroll's to record;
    money the company gives up or claims in court is the HR Manager's decision."""
    t = _total(x)
    if x["status"] != "approved" or t is None or Decimal(t) == 0 or _is_leaver(conn, user, x):
        return ()
    out = (("paid",) if Decimal(t) > 0 else ("collected",)) if _has_step(user, x, "final_payment") else ()
    if Decimal(t) < 0 and user_has_permission(user, "hrm_exit_approve") and _in_scope(conn, user, x):
        out += ("waived", "legal_claim")
    return out


def record_payment(xid, user, form):
    """-> error key | None. Payroll's record also completes its final-payment step."""
    outcome = form.get("outcome")

    def go(conn, x):
        if outcome not in pay_choices(conn, user, x):
            return "hrm.exit.err.forbidden"
        from app.hrm.exit.services import approval_error
        err = approval_error(conn, x, paying=True)      # before the money is put on record, not after
        if err:
            return err
        note = (form.get("note") or "").strip()[:300] or None
        payee = (form.get("payee") or "").strip()[:120] or None
        method = ref = day = None
        if outcome in ("paid", "collected"):
            try:
                day = S.iso(form.get("date"), required=True)
            except S.Err as e:
                return e.code
            method, ref = form.get("method"), (form.get("reference") or "").strip()[:80]
            if method not in METHODS or not ref or not x["lwd"] <= day <= S.today().isoformat():
                return "hrm.exit.err.pay_fields"
            if x["kind"] == "death" and not payee:
                return "hrm.exit.err.payee"
        elif not note:
            return "hrm.exit.err.reason"
        conn.execute("UPDATE hrm_exits SET pay_outcome=?, pay_amount=?, pay_method=?, pay_date=?, pay_ref=?, pay_note=?, "
                     "payee=?, paid_by=?, paid_at=?, updated_at=? WHERE id=?",
                     (outcome, _total(x), method, day, ref, note, payee, user.get("username"), utcnow(), utcnow(), x["id"]))
        S.audit(conn, user, "hrm_exit_payment", f"{x['reference']}: {x.get('pay_outcome') or '-'} -> {outcome}"
                + (f", {method} {day}" if method else f": {note[:200]}"))
    err = _guarded(xid, user, lambda *_a: True, go)
    if err or outcome not in ("paid", "collected"):
        return err
    t = next((t for t in wf.pending_for(user) if t["step_key"] == "final_payment" and t["subject_type"] == "exit"
              and t["subject_id"] == xid), None)
    res = wf.act(t["id"], user, "approve") if t else {"ok": False, "error": "not_assignee"}
    if res["ok"]:
        return None
    return res["error"] if res["error"].startswith("hrm.") else "hrm.msg." + res["error"]


def statement_pdf(xid, user):
    """(pdf, reference) of an approved settlement, or None. The leaver's own copy, or HR / Payroll
    staff who may see pay amounts. Every copy is audited."""
    from app.hrm.exit.services import _in_dept_scope
    conn = get_db()
    try:
        x = _exit(conn, xid)
        t = x and _total(x)
        if t is None or x["status"] not in ("approved", "completed"):
            return None
        if not _is_leaver(conn, user, x) and not (
                user_has_permission(user, "hrm_pay_amounts_view") and _in_dept_scope(conn, user, x["employee_id"])
                and user_has_permission(user, ("hrm_exit_view", "hrm_exit_manage", "hrm_payroll_manage"))):
            return None
        emp = S.get_employee(conn, x["employee_id"], "ar")
        pdf = _statement(x, json.loads(x["settlement_json"]), emp)
        S.audit(conn, user, "hrm_exit_statement", f"{x['reference']}")
        conn.commit()
        return pdf, x["reference"]
    finally:
        conn.close()


def _statement(x, ws, emp):
    """Arabic, like the other HR letters."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf
    from app.hrm.engage.services import tx

    def ar(key):
        return tx(key, "ar")
    buf = io.BytesIO()
    c = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, left, y = w - 50, 50, h - 70

    def row(a, b="", bold=False, gap=22):
        nonlocal y
        if y < 90:
            c.showPage()
            y = h - 70
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 12)
        c.drawRightString(right, y, a)
        if b:
            c.drawString(left, y, b)
        y -= gap
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(right, y, ar("hrm.exit.doc.title"))
    y -= 34
    for label, v in ((ar("hrm.core.c.name"), f"{emp.get('name_ar') or emp['employee_name']} ({emp['employee_code']})"),
                     (ar("hrm.exit.doc.ref"), x["reference"]), (ar("hrm.exit.kind"), ar("hrm.exit.k." + x["kind"])),
                     (ar("hrm.exit.lwd"), x["lwd"])):
        row(f"{label}: {v}")
    y -= 10
    row(ar("hrm.exit.line"), ar("hrm.core.sal.amount"), bold=True)
    for ln in ws["lines"]:
        name = ln.get("label") or ar("hrm.exit.sl." + ln["code"])
        if ln.get("days") not in (None, "", "0"):
            name += f" ({ln['days']} {ar('hrm.exit.doc.day')})"
        row(name, ln["amount"] if ln["amount"] is not None else ar(ln.get("note") or "hrm.exit.not_calc"))
    row(ar("hrm.exit.set.total"), f"{ws['total']} EGP", bold=True, gap=34)
    if x.get("pay_outcome"):
        row(f"{ar('hrm.exit.pay.title')}: {ar('hrm.exit.pay.o.' + x['pay_outcome'])}")
        if x.get("pay_method"):
            row(f"{ar('hrm.exit.pay.m.' + x['pay_method'])} - {x['pay_date']} - {x['pay_ref']}")
        if x.get("payee"):
            row(f"{ar('hrm.exit.pay.payee')}: {x['payee']}")
    y -= 30
    row(ar("hrm.exit.doc.sign"), ar("hrm.exit.doc.sign_hr"))
    c.showPage()
    c.save()
    return buf.getvalue()


# ---- the employee takes the resignation back ------------------------------------------------------
def request_withdrawal(user, reason):
    """The leaver's own resignation, once, before access is revoked. HR answers it: withdraws the exit,
    or carries on with it."""
    from app.hrm.exit.services import can_cancel
    reason = (reason or "").strip()[:500]
    if not reason:
        return "hrm.exit.err.reason"
    x = my_open_exit(user)
    if not x or x["kind"] != "resignation" or x["revoked_json"] or x["withdraw_at"]:
        return "hrm.exit.err.withdraw"
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_exits SET withdraw_reason=?, withdraw_at=?, updated_at=? WHERE id=? AND withdraw_at IS NULL",
                     (reason, utcnow(), utcnow(), x["id"]))
        for u in conn.execute("SELECT * FROM users WHERE is_active=1").fetchall():
            u = dict(u)
            if u["id"] != user["id"] and u["role"] != "super_admin" and can_cancel(u) and _in_scope(conn, u, x):
                S.bell(conn, "Resignation withdrawal requested", f"{x['reference']}: the employee asks to stay",
                       f"/hr/exits/{x['id']}", f"hrm:exit:{x['id']}:withdraw:{u['username']}", u["username"])
        S.audit(conn, user, "hrm_exit_withdraw_ask", f"{x['reference']}: {reason[:200]}")
        conn.commit()
        return None
    finally:
        conn.close()


# ---- what HR should know before closing --------------------------------------------------------------
def open_matters(conn, user, x):
    """Shown on the exit page while it is open: warnings, never a block."""
    from app.hrm.exit.services import can_interview, open_reports
    e = (x["employee_id"],)

    def n(sql):
        return conn.execute(sql, e).fetchone()["n"]
    out = {"team": open_reports(conn, x["employee_id"]),
           "claims": n("SELECT COUNT(*) AS n FROM hrm_exp_claims WHERE employee_id=? AND status IN ('submitted','approved','to_payroll')"),
           "advances": n("SELECT COUNT(*) AS n FROM hrm_advances WHERE employee_id=? AND status IN ('in_approval','approved')"),
           "leave": n("SELECT COUNT(*) AS n FROM hrm_time_requests WHERE employee_id=? AND status='pending'"),
           "benefits": n("SELECT COUNT(*) AS n FROM hrm_ben_enrolments WHERE employee_id=? AND status IN ('pending','enrolled')"),
           "cases": n("SELECT COUNT(*) AS n FROM hrm_er_cases WHERE employee_id=? AND status NOT IN ('closed','decided')")
           if can_interview(user) else 0}
    out["any"] = any(out[c] for c in ("claims", "advances", "leave", "benefits", "cases"))
    return out
