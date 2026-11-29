"""P2.4 job change: transfer / promotion / salary adjustment.

Raised by the direct manager (verified link) or HR personnel (hrm_changes_manage);
the workflow is p24_job_change (subject 'job_change', context employee_id, kind,
change_pct). Owner rule 2026-11-29: a transfer with no pay impact stops at the HR
Manager; a promotion / raise above hrm_settings.p24_fm_threshold_pct also needs the
Factory Manager (workflow.CONDITIONS['above_threshold']). On the last step the hook
writes hrm_assignments + hrm_salaries effective-dated and the 'changed' event; the
master fields move on the effective date (apply_due).
"""
import io
import json
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm import workflow as wf
from app.hrm.core import services as S
from app.security import user_has_permission

KINDS = ("transfer", "promotion", "salary")
DIMS = ("dept_id", "section_id", "job_id", "grade_id", "location_id", "cost_center_id", "manager_employee_id")
STATUSES = ("in_review", "rejected", "approved", "applied", "cancelled")
PCT_Q = Decimal("0.01")


def can_request(user, emp, conn):
    if not emp or S.status_of(emp) != "active":
        return False
    me = wf._employee_of_user(conn, user["id"])
    if me and me == emp["id"]:
        return False                       # nobody raises their own change
    if bool(me and emp.get("manager_employee_id") == me):
        return True
    return user_has_permission(user, "hrm_changes_manage") and S.access(user, emp, conn) == "hr"   # dept scope


def _visible_sql(user, conn):
    """(sql, params) on hrm_changes c JOIN prob_employees e."""
    if user_has_permission(user, ("hrm_changes_view", "hrm_changes_manage", "hrm_changes_approve")):
        return S.dept_scope_sql(user, "e")         # users.scope_department, as on employee files
    me = wf._employee_of_user(conn, user["id"])
    return "(c.requested_by_id=? OR e.manager_employee_id=?)", [user["id"], me or -1]


def _pct(old, new, exact=False):
    """Change in %. The FM route is decided on the exact ratio; 2 decimals are for display."""
    if old is None or old == 0 or new is None:
        return None
    r = (Decimal(new) - Decimal(old)) / Decimal(old) * 100
    return r if exact else r.quantize(PCT_Q, rounding=ROUND_HALF_UP)


def create(user, form):
    """Returns (change_id, None) or (None, error code)."""
    conn = get_db()
    try:
        emp = S.get_employee(conn, S.to_int(form.get("employee_id")) or 0)
        if not emp:
            return None, "hrm.core.err.not_found"
        if not can_request(user, emp, conn):
            return None, "hrm.chg.err.forbidden"
        kind = form.get("kind")
        if kind not in KINDS:
            return None, "hrm.chg.err.kind"
        try:
            eff = S.iso(form.get("effective_date"), required=True)
        except S.Err as e:
            return None, e.code
        if (emp.get("hire_date") or "") > eff:
            return None, "hrm.chg.err.before_hire"
        if conn.execute("SELECT 1 FROM hrm_changes WHERE employee_id=? AND status='in_review'", (emp["id"],)).fetchone():
            return None, "hrm.chg.err.open"
        to = {}
        for d in DIMS:
            v = S.to_int(form.get(d))
            if v is not None and v != emp.get(d):
                if not S._org_exists(conn, d, v) or (d == "manager_employee_id" and v == emp["id"]):
                    return None, "hrm.core.err.org"
                to[d] = v
        cur = k.salary_on(conn, emp["id"], eff).get("basic")
        old = cur["amount"] if cur else None
        new_basic, pct = S.dec(form.get("new_basic")), S.dec(form.get("pct"))
        if new_basic is not None and not user_has_permission(user, "hrm_pay_amounts_view"):
            return None, "hrm.chg.err.amount_perm"
        if new_basic is None and pct is not None:
            if old is None:
                return None, "hrm.chg.err.no_salary"
            new_basic = old * (1 + pct / 100)
        if new_basic is not None:
            new_basic = k.money(new_basic)
            if new_basic <= 0:
                return None, "hrm.chg.err.amount"
            if old is not None and new_basic == old:
                new_basic = None
        if new_basic is not None:
            if old is None:
                return None, "hrm.chg.err.no_salary"     # a raise must be measurable for the FM threshold
            to["salary"] = {"basic": str(new_basic)}
            exact = _pct(old, new_basic, exact=True)
            pct = _pct(old, new_basic)
        if kind == "salary" and "salary" not in to:
            return None, "hrm.chg.err.salary_required"
        if kind == "promotion" and not ({"job_id", "grade_id"} & set(to)):
            return None, "hrm.chg.err.promotion_required"
        if kind == "transfer" and not (set(DIMS) & set(to)):
            return None, "hrm.chg.err.transfer_required"
        frm = {d: emp.get(d) for d in DIMS}
        frm["salary"] = {"basic": str(old)} if old is not None else {}
        # no pay impact = 0% -> stops at the HR Manager (owner rule); a transfer without pay carries none
        pct_ctx = str(pct) if "salary" in to else (None if kind == "transfer" else "0.00")
        route_pct = str(exact) if "salary" in to else pct_ctx       # unrounded: 10.004% is above 10
        now = utcnow()
        cid = conn.execute(
            "INSERT INTO hrm_changes (employee_id, kind, effective_date, from_json, to_json, change_pct, amount_delta, "
            "reason, status, requested_by, requested_by_id, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?, 'in_review', ?,?,?,?)",
            (emp["id"], kind, eff, json.dumps(frm), json.dumps(to), pct_ctx,
             str(k.money(new_basic - old)) if new_basic is not None and old is not None else None,
             (form.get("reason") or "").strip()[:500] or None, user.get("username"), user["id"], now, now)).lastrowid
        S.audit(conn, user, "hrm_change_request", f"{emp['employee_code']}: {kind} from {eff}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    inst = wf.start("p24_job_change", "job_change", cid, user,
                    {"employee_id": emp["id"], "kind": kind, "change_pct": route_pct})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_changes SET wf_instance_id=? WHERE id=?", (inst["id"], cid))
        conn.commit()
    finally:
        conn.close()
    return cid, None


def _move_master(conn, emp_id, to):
    vals = {d: to[d] for d in DIMS if d in to}
    if not vals:
        return
    for d, col in (("dept_id", "department"), ("section_id", "section"), ("job_id", "designation")):
        if d in vals:
            vals[col] = S._org_name(conn, d, vals[d])
    conn.execute(f"UPDATE prob_employees SET {', '.join(c + '=?' for c in vals)}, updated_at=? WHERE id=?",
                 list(vals.values()) + [utcnow(), emp_id])


def apply_change(conn, ch, user):
    """Write the approved change: dated assignment + salary rows + event; master fields now
    when the effective date has come, else on that day (apply_due)."""
    to = json.loads(ch["to_json"] or "{}")
    emp = dict(conn.execute("SELECT * FROM prob_employees WHERE id=?", (ch["employee_id"],)).fetchone())
    if set(DIMS) & set(to):
        dims = {d: to.get(d, emp.get(d)) for d in DIMS}
        S.write_assignment(conn, emp["id"], dims, ch["effective_date"], ch["kind"], user, change_id=ch["id"])
    for comp, amt in (to.get("salary") or {}).items():
        k.set_salary(conn, emp["id"], comp, amt, ch["effective_date"], change_id=ch["id"], source="change",
                     by=(user or {}).get("username"))
    k.add_event(conn, emp["id"], "changed", ch["effective_date"], ref=f"change:{ch['id']}",
                by=(user or {}).get("username"))
    due = ch["effective_date"] <= S.today().isoformat()
    if due:
        _move_master(conn, emp["id"], to)
    conn.execute("UPDATE hrm_changes SET status=?, letter_no=?, applied_at=?, updated_at=? WHERE id=?",
                 ("applied" if due else "approved", f"JC-{ch['effective_date'][:4]}-{ch['id']:05d}",
                  utcnow() if due else None, utcnow(), ch["id"]))
    S.audit(conn, user, "hrm_change_applied", f"{emp['employee_code']}: {ch['kind']} #{ch['id']}")
    for un in {ch["requested_by"], S.username_of_employee(conn, emp["id"])} - {None}:
        S.bell(conn, "Job change approved", f"{emp['employee_code']} — {ch['kind']} from {ch['effective_date']}",
               f"/hr/changes/{ch['id']}", f"hrm:change:{ch['id']}:done:{un}", un)


def apply_due(conn):
    """Approved changes whose effective date has arrived: move the master fields. Idempotent."""
    n = 0
    for ch in conn.execute("SELECT * FROM hrm_changes WHERE status='approved' AND effective_date<=? "
                           "ORDER BY effective_date, id", (S.today().isoformat(),)).fetchall():
        _move_master(conn, ch["employee_id"], json.loads(ch["to_json"] or "{}"))
        conn.execute("UPDATE hrm_changes SET status='applied', applied_at=?, updated_at=? WHERE id=?",
                     (utcnow(), utcnow(), ch["id"]))
        n += 1
    return n


def p24_hook(conn, inst, ctx, step, decision, user, data):
    if inst["subject_type"] != "job_change":
        return None
    ch = conn.execute("SELECT * FROM hrm_changes WHERE id=?", (inst["subject_id"],)).fetchone()
    if not ch:
        return None
    if wf._employee_of_user(conn, user["id"]) == ch["employee_id"]:
        return "hrm.chg.err.self"       # segregation of duties on task steps too (update record)
    if inst["status"] == "completed":
        apply_change(conn, dict(ch), user)
    elif inst["status"] == "rejected":
        conn.execute("UPDATE hrm_changes SET status='rejected', updated_at=? WHERE id=?", (utcnow(), ch["id"]))
    return None


wf.HOOKS["p24_job_change"] = p24_hook


def _names(conn, dims, lang):
    out = {}
    for d in DIMS:
        v = dims.get(d)
        if not v:
            out[d] = None
        elif d == "manager_employee_id":
            r = conn.execute("SELECT employee_code, employee_name FROM prob_employees WHERE id=?", (v,)).fetchone()
            out[d] = f"{r['employee_code']} — {r['employee_name']}" if r else str(v)
        else:
            r = conn.execute(f"SELECT name_en, name_ar, name_tr FROM {S.ORG_TABLE[d]} WHERE id=?", (v,)).fetchone()
            out[d] = (r[f"name_{lang}"] or r["name_en"]) if r else str(v)
    return out


def listing(user, f, lang="en"):
    conn = get_db()
    try:
        apply_due(conn)
        conn.commit()
        sql, args = _visible_sql(user, conn)
        where = [sql]
        if f.get("status") in STATUSES:
            where.append("c.status=?")
            args.append(f["status"])
        if f.get("kind") in KINDS:
            where.append("c.kind=?")
            args.append(f["kind"])
        q = (f.get("q") or "").strip()
        if q:
            where.append("(LOWER(e.employee_code) LIKE LOWER(?) OR LOWER(e.employee_name) LIKE LOWER(?))")
            args += [f"%{q}%"] * 2
        rows = conn.execute(
            "SELECT c.*, e.employee_code, e.employee_name, e.name_ar, "
            "(SELECT step_key FROM hrm_wf_tasks t WHERE t.instance_id=c.wf_instance_id AND t.status='open' "
            "ORDER BY t.id LIMIT 1) AS open_step "
            "FROM hrm_changes c JOIN prob_employees e ON e.id=c.employee_id WHERE " + " AND ".join(where)
            + " ORDER BY c.id DESC LIMIT 300", args).fetchall()
        return [dict(r, display_name=(r["name_ar"] if lang == "ar" and r["name_ar"] else r["employee_name"]))
                for r in rows]
    finally:
        conn.close()


def detail(user, cid, lang="en", letter=False):
    """`letter`: the subject employee may fetch their own letter once the change is decided
    (never the record itself, its trail or the amounts)."""
    conn = get_db()
    try:
        apply_due(conn)
        conn.commit()
        sql, args = _visible_sql(user, conn)
        r = conn.execute("SELECT c.* FROM hrm_changes c JOIN prob_employees e ON e.id=c.employee_id "
                         f"WHERE c.id=? AND {sql}", [cid] + args).fetchone()
        subject = False
        if not r:
            # an assignee of one of its open steps may always open it; the employee, once decided
            r = conn.execute("SELECT * FROM hrm_changes WHERE id=?", (cid,)).fetchone()
            subject = bool(letter and r and r["status"] in ("approved", "applied")
                           and wf._employee_of_user(conn, user["id"]) == r["employee_id"])
            if not r or not (subject or any(t["instance_id"] == r["wf_instance_id"] for t in wf.pending_for(user))):
                return None
        ch = dict(r)
        ch["is_subject"] = subject
        ch["from"], ch["to"] = json.loads(ch["from_json"] or "{}"), json.loads(ch["to_json"] or "{}")
        ch["from_names"], ch["to_names"] = _names(conn, ch["from"], lang), _names(conn, ch["to"], lang)
        ch["emp"] = S.get_employee(conn, ch["employee_id"], lang)
        ch["show_amounts"] = user_has_permission(user, "hrm_pay_amounts_view") and not subject
        ch["threshold"] = S.setting("p24_fm_threshold_pct", "")
        return ch
    finally:
        conn.close()


# ---- the change letter (Arabic PDF) -------------------------------------------------------
AR_KIND = {"transfer": "نقل", "promotion": "ترقية", "salary": "تعديل راتب"}
AR_DIM = {"dept_id": "الإدارة", "section_id": "القسم", "job_id": "الوظيفة", "grade_id": "الدرجة",
          "location_id": "الموقع", "cost_center_id": "مركز التكلفة", "manager_employee_id": "المدير المباشر"}


def letter_pdf(ch, with_amounts):
    """Arabic change letter. Amounts only for hrm_pay_amounts_view holders."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf

    emp = ch["emp"]
    buf = io.BytesIO()
    c = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, y = w - 50, h - 70
    title = "السيد" if emp.get("gender") != "f" else "السيدة"
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(right, y, "إدارة الموارد البشرية — خطاب " + AR_KIND.get(ch["kind"], ch["kind"]))
    c.setFont("Helvetica", 11)
    y -= 30
    c.drawString(50, y, f"Ref: {ch.get('letter_no') or '-'}")
    c.drawRightString(right, y, "التاريخ: " + S.today().isoformat())
    y -= 36
    c.setFont("Helvetica", 13)
    c.drawRightString(right, y, f"{title}/ {emp.get('name_ar') or emp['employee_name']}  —  كود {emp['employee_code']}")
    y -= 28
    c.drawRightString(right, y, "تحية طيبة وبعد،")
    y -= 26
    c.drawRightString(right, y, "نحيطكم علماً بأنه تقرر " + AR_KIND.get(ch["kind"], "")
                      + " سيادتكم اعتباراً من " + ch["effective_date"] + " كما يلي:")
    y -= 30
    c.setFont("Helvetica", 12)
    for d in DIMS:
        if d in ch["to"]:
            c.drawRightString(right, y, f"{AR_DIM[d]}: {ch['from_names'].get(d) or '-'}  ←  {ch['to_names'].get(d) or '-'}")
            y -= 22
    if "salary" in ch["to"]:
        if with_amounts:
            c.drawRightString(right, y, "الأجر الأساسي الجديد: " + ch["to"]["salary"]["basic"] + " ج.م")
        else:
            c.drawRightString(right, y, "تعديل الأجر الأساسي: يُبلَّغ من إدارة الرواتب")
        y -= 22
    y -= 40
    c.setFont("Helvetica", 12)
    c.drawRightString(right, y, "مع خالص التحية،")
    y -= 50
    c.drawRightString(right, y, "مدير الموارد البشرية")
    c.drawString(50, y, "توقيع الموظف بالاستلام: ..................")
    c.showPage()
    c.save()
    return buf.getvalue()
