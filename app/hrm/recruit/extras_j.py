"""HR lane J — recruitment & onboarding gap closure.

  * batch candidate import  : file -> hrm_cand_import_rows (staged, previewed) -> candidates
  * candidate files         : hrm_cand_docs gains a real file (type + size limited, auth-checked download)
  * self-referral           : /hr/me/referral — an employee refers someone (own referrals only)
  * offer letter            : Arabic PDF of an approved / sent / accepted offer (pay only with amounts access)
  * internal careers        : /hr/careers — open INTERNAL vacancies, an employee applies for themself
  * offer expiry            : scheduler pass, a sent / approved offer past valid_until -> 'expired'
  * onboarding survey       : fixed 1-5 questions per milestone + analytics (buckets under 3 hidden)
  * IT hand-off             : a soft link to IT — a task row shown on /my-work, never a network call

Every table has `id INTEGER PRIMARY KEY` (nothing for db._NO_ID_TABLES); additive columns only.
"""
import base64
import io
import json
import os
from decimal import ROUND_HALF_UP, Decimal

from app.db import get_db, utcnow
from app.hrm.recruit import common as c

SCHEMA_J = """
CREATE TABLE IF NOT EXISTS hrm_cand_imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT, rows_total INTEGER DEFAULT 0, status TEXT DEFAULT 'staged',   -- staged / applying / applied
    created INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0,
    created_by TEXT, created_at TEXT, applied_by TEXT, applied_at TEXT
);
CREATE TABLE IF NOT EXISTS hrm_cand_import_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id INTEGER NOT NULL, row_no INTEGER, data_json TEXT,
    status TEXT, error TEXT, candidate_id INTEGER                              -- ok / error / duplicate / imported
);
CREATE INDEX IF NOT EXISTS ix_hrm_cimp_rows ON hrm_cand_import_rows(import_id);
CREATE TABLE IF NOT EXISTS hrm_it_handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL, employee_id INTEGER NOT NULL, items TEXT NOT NULL, needed_by TEXT,
    status TEXT DEFAULT 'open',                                                -- open / done / cancelled
    note TEXT, created_by TEXT, created_at TEXT, done_by TEXT, done_at TEXT, done_note TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_ith_status ON hrm_it_handoffs(status);
"""
COLUMNS_J = (("hrm_cand_docs", "file_name", "TEXT"), ("hrm_cand_docs", "content_type", "TEXT"),
             ("hrm_cand_docs", "file_size", "INTEGER"), ("hrm_cand_docs", "content_b64", "TEXT"),
             ("hrm_onb_surveys", "milestone", "TEXT"), ("hrm_onb_surveys", "answers_json", "TEXT"))


def create(conn):
    """Called at the end of onboard.schema.create_and_seed (both lane D tables exist by then)."""
    from app.hrm.recruit.schema import add_columns
    conn.executescript(SCHEMA_J)
    conn.commit()
    add_columns(conn, COLUMNS_J)


# ============================================================ batch candidate import
IMPORT_FIELDS = ("full_name", "name_ar", "email", "mobile", "city", "nationality", "current_employer",
                 "current_title", "experience_years", "education", "source")
ALIASES = {"name": "full_name", "full name": "full_name", "candidate": "full_name", "arabic name": "name_ar",
           "name ar": "name_ar", "phone": "mobile", "mobile number": "mobile", "e-mail": "email",
           "employer": "current_employer", "title": "current_title", "job title": "current_title",
           "experience": "experience_years", "years": "experience_years",
           "الاسم": "full_name", "الاسم بالعربية": "name_ar", "الموبايل": "mobile", "الهاتف": "mobile",
           "البريد الإلكتروني": "email", "المدينة": "city", "الخبرة": "experience_years"}
IMPORT_MAX_ROWS, IMPORT_MAX_BYTES = 500, 2 * 1024 * 1024


def _col(h):
    h = " ".join(str(h or "").strip().lower().replace("_", " ").split())
    k = h.replace(" ", "_")
    return k if k in IMPORT_FIELDS else ALIASES.get(h)


def _check_row(conn, d, seen):
    from app.hrm.recruit import services as rs
    if not d.get("full_name"):
        return "error", "name_required"
    if d.get("experience_years"):
        try:
            if c.k.days(d["experience_years"]) < 0:
                return "error", "bad_number"
        except Exception:
            return "error", "bad_number"
    em, mob = (d.get("email") or "").lower() or None, c.norm_mobile(d.get("mobile"))
    keys = {x for x in (em and "e:" + em, mob and "m:" + mob) if x}
    if keys & seen:
        return "duplicate", "dup_in_file"
    seen.update(keys)
    if rs.find_duplicates(conn, em, mob):
        return "duplicate", "possible_duplicate"
    return "ok", None


def stage_import(upload, user):
    """(ok, import_id | error). Nothing becomes a candidate here: every row is staged + checked."""
    if not c.can(user, c.RM):
        return False, "forbidden"
    if upload is None or not getattr(upload, "filename", ""):
        return False, "file_required"
    raw = upload.read(IMPORT_MAX_BYTES + 1)
    if len(raw) > IMPORT_MAX_BYTES:
        return False, "file_big"
    from app import tabular
    try:
        rows, _meta = tabular.read_grid(raw)
    except tabular.TableError:
        return False, "file_unreadable"
    rows = [r for r in rows if any(str(x or "").strip() for x in r)]
    if not rows:
        return False, "file_empty"
    cols = [_col(h) for h in rows[0]]
    if "full_name" not in cols:
        return False, "import_no_name"
    body = rows[1:]
    if len(body) > IMPORT_MAX_ROWS:
        return False, "import_too_many"
    conn = get_db()
    try:
        iid = conn.execute("INSERT INTO hrm_cand_imports (filename, rows_total, status, created_by, created_at) "
                           "VALUES (?,?,'staged',?,?)", (c.text(upload.filename, 200), len(body),
                                                         user.get("username"), utcnow())).lastrowid
        seen = set()
        for n, r in enumerate(body, start=2):
            d = {k: str(r[i]).strip()[:300] for i, k in enumerate(cols)
                 if k and i < len(r) and str(r[i] or "").strip()}
            st, err = _check_row(conn, d, seen)
            conn.execute("INSERT INTO hrm_cand_import_rows (import_id, row_no, data_json, status, error) "
                         "VALUES (?,?,?,?,?)", (iid, n, json.dumps(d, ensure_ascii=False), st, err))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    c.audit(user, "hrm_rec_import_stage", f"import {iid}: {len(body)} rows")
    return True, iid


def get_import(conn, iid):
    imp = conn.execute("SELECT * FROM hrm_cand_imports WHERE id=?", (iid,)).fetchone()
    if not imp:
        return None
    out = dict(imp)
    out["rows"] = []
    for r in conn.execute("SELECT * FROM hrm_cand_import_rows WHERE import_id=? ORDER BY row_no", (iid,)).fetchall():
        d = dict(r)
        d["data"] = json.loads(d["data_json"] or "{}")
        out["rows"].append(d)
    out["counts"] = {s: sum(1 for r in out["rows"] if r["status"] == s) for s in ("ok", "error", "duplicate", "imported")}
    return out


def recent_imports(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_cand_imports ORDER BY id DESC LIMIT 10")]


def apply_import(iid, user):
    """Create a candidate for every staged 'ok' row (each through create_candidate, so the
    duplicate rules run again on its own connection). Applied once."""
    from app.hrm.recruit import services as rs
    if not c.can(user, c.RM):
        return False, "forbidden"
    conn = get_db()
    try:
        if not conn.execute("UPDATE hrm_cand_imports SET status='applying' WHERE id=? AND status='staged'",
                            (iid,)).rowcount:
            conn.rollback()
            return False, "bad_state"
        rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_cand_import_rows WHERE import_id=? AND status='ok' "
                                              "ORDER BY row_no", (iid,)).fetchall()]
        conn.commit()
    finally:
        conn.close()
    done = []
    for r in rows:                 # create_candidate commits + audits on its own connection
        d = json.loads(r["data_json"] or "{}")
        d["source"] = c.text(d.get("source"), 40) or "import"
        ok, val, _ = rs.create_candidate(d, user)
        done.append((r["id"], ok, val))
    conn = get_db()
    try:
        for rid, ok, val in done:
            if ok:
                conn.execute("UPDATE hrm_cand_import_rows SET status='imported', candidate_id=? WHERE id=?", (val, rid))
            else:
                conn.execute("UPDATE hrm_cand_import_rows SET status=?, error=? WHERE id=?",
                             ("duplicate" if val in ("possible_duplicate", "duplicate_nid") else "error", val, rid))
        made = sum(1 for _, ok, _ in done if ok)
        total = conn.execute("SELECT rows_total FROM hrm_cand_imports WHERE id=?", (iid,)).fetchone()["rows_total"]
        conn.execute("UPDATE hrm_cand_imports SET status='applied', created=?, skipped=?, applied_by=?, applied_at=? "
                     "WHERE id=?", (made, int(total or 0) - made, user.get("username"), utcnow(), iid))
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_import_apply", f"import {iid}: {made} created")
    return True, iid


# ============================================================ candidate files
DOC_MAX = 5 * 1024 * 1024
DOC_TYPES_BY_EXT = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
DOC_MAGIC = {"application/pdf": b"%PDF-", "image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff",
             "application/vnd.openxmlformats-officedocument.wordprocessingml.document": b"PK\x03\x04"}


def upload_doc(cid, form, upload, user):
    """(ok, candidate_id | error). PDF / PNG / JPEG / DOCX up to 5 MB, checked by extension AND content."""
    from app.hrm.recruit import services as rs
    if not c.can(user, c.RM):
        return False, "forbidden"
    if upload is None or not getattr(upload, "filename", ""):
        return False, "file_required"
    name = os.path.basename(str(upload.filename).replace("\\", "/"))[:160]
    mime = DOC_TYPES_BY_EXT.get(os.path.splitext(name.lower())[1])
    raw = upload.read(DOC_MAX + 1)
    if len(raw) > DOC_MAX:
        return False, "file_big"
    if not mime or not raw.startswith(DOC_MAGIC[mime]):
        return False, "file_type"
    t = form.get("doc_type") if form.get("doc_type") in rs.DOC_TYPES else "cv"
    conn = get_db()
    try:
        if not rs.get_candidate(conn, cid):
            return False, "not_found"
        did = conn.execute(
            "INSERT INTO hrm_cand_docs (candidate_id, doc_type, title, received_on, note, by_user, created_at, "
            "file_name, content_type, file_size, content_b64) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (cid, t, c.text(form.get("title"), 160) or name, c.today().isoformat(), c.text(form.get("note")),
             user.get("username"), utcnow(), name, mime, len(raw), base64.b64encode(raw).decode())).lastrowid
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_rec_doc_upload", f"candidate {cid} doc {did} {t} {len(raw)}B")
    return True, cid


PROFILE_DOCS = ("cv", "certificate")
PROFILE_FIELDS = ("current_title", "current_employer", "experience_years", "education", "notice_days")


def can_read_profile(conn, user, cand_id):
    """The hiring manager and the interviewers read the professional side of a candidate they are deciding on."""
    from app.hrm.recruit import pipeline as pl
    return any(pl.can_see_app(conn, user, pl.get_application(conn, r["id"])) for r in conn.execute(
        "SELECT id FROM hrm_applications WHERE candidate_id=? AND status='active' ORDER BY id DESC LIMIT 20", (cand_id,)))


def profile(conn, cand_id, user):
    """What a decision needs: jobs, experience, education, CV and certificates. Never the contact data,
    the ID, the birth date or the expected salary. `files`: may `user` open the documents (the rule of doc_file)."""
    from app.hrm.recruit import services as rs
    k = rs.get_candidate(conn, cand_id) or {}
    return {"fields": [(f, k[f]) for f in PROFILE_FIELDS if k.get(f) not in (None, "")],
            "docs": [dict(r) for r in conn.execute(
                "SELECT id, doc_type, title, file_name FROM hrm_cand_docs WHERE candidate_id=? AND doc_type IN (?,?) AND "
                "content_b64 IS NOT NULL ORDER BY id", (cand_id, *PROFILE_DOCS))], "cand_id": cand_id,
            "files": c.can(user, c.RV) or can_read_profile(conn, user, cand_id)}


def doc_file(cid, did, user):
    """(file_name, mime, bytes) or None. Recruitment; the hiring manager and the panel of one of the
    candidate's live applications get the CV and certificates only. An ID document needs
    hrm_sensitive_view. Every download is audited."""
    conn = get_db()
    try:
        full = c.can(user, c.RV)
        if not full and not can_read_profile(conn, user, cid):
            return None
        r = conn.execute("SELECT doc_type, file_name, content_type, content_b64 FROM hrm_cand_docs WHERE id=? AND "
                         "candidate_id=? AND content_b64 IS NOT NULL", (did, cid)).fetchone()
    finally:
        conn.close()
    if not r or (r["doc_type"] == "id" and not (full and c.can(user, c.SENSITIVE))) \
            or not full and r["doc_type"] not in PROFILE_DOCS:
        return None
    c.audit(user, "hrm_rec_doc_download", f"candidate {cid} doc {did}")
    return r["file_name"] or f"document-{did}", r["content_type"], base64.b64decode(r["content_b64"])


# ============================================================ self-referral
def my_referrals(conn, emp_id):
    return [dict(r) for r in conn.execute(
        "SELECT f.id, f.status, f.created_at, k.full_name, v.title_en, v.title_ar, v.title_tr FROM hrm_referrals f "
        "JOIN hrm_candidates k ON k.id=f.candidate_id LEFT JOIN hrm_vacancies v ON v.id=f.vacancy_id "
        "WHERE f.referrer_employee_id=? ORDER BY f.id DESC LIMIT 50", (emp_id,))]


def live_vacancies(conn, internal_only=False):
    from app.hrm.recruit import services as rs
    ph = ",".join("?" * len(rs.VAC_LIVE))
    sql = (f"SELECT v.*, d.name_en AS dept_en, d.name_ar AS dept_ar, d.name_tr AS dept_tr FROM hrm_vacancies v "
           f"LEFT JOIN hrm_departments d ON d.id=v.dept_id WHERE v.status IN ({ph}) ")
    if internal_only:
        sql += "AND COALESCE(v.is_internal,0)=1 "
    return [dict(r) for r in conn.execute(sql + "ORDER BY v.id DESC LIMIT 100", rs.VAC_LIVE)]


def self_referral(form, user):
    """(ok, referral_id | error). The referrer is always the signed-in user's own employee
    record; an existing file with the same mobile / email is never shown to them."""
    from app.hrm.recruit import services as rs
    if not c.text(form.get("full_name"), 160):
        return False, "name_required"
    if not (c.norm_mobile(form.get("mobile")) or c.text(form.get("email"))):
        return False, "contact_required"
    if not form.get("consent"):
        return False, "consent_required"
    conn = get_db()
    try:
        emp = c.employee_of(conn, user)
        if not emp:
            return False, "no_employee"
        vid = c.int_in(form.get("vacancy_id"))
        if vid and vid not in {v["id"] for v in live_vacancies(conn)}:
            return False, "vacancy_closed"
        dup = bool(rs.find_duplicates(conn, form.get("email"), form.get("mobile")))
    finally:
        conn.close()
    f = {k: form.get(k) for k in ("full_name", "mobile", "email", "city", "current_title")}
    f.update(source="referral", consent="1", confirm_new="1")
    ok, cid, _ = rs.create_candidate(f, user)
    if not ok:
        return False, cid
    note = c.text(form.get("note"), 900) or ""
    if dup:
        note = ("[possible duplicate of an existing candidate file] " + note).strip()
    ok, fid = rs.referral_save({"candidate_id": cid, "referrer_employee_id": emp, "vacancy_id": vid, "note": note},
                               user)
    if ok:
        conn = get_db()
        try:
            c.bell(conn, [u["username"] for u in c.users_with_role(conn, "hr_recruiter")], "New employee referral",
                   c.text(form.get("full_name"), 160), "/hr/recruit/referrals")
            conn.commit()
        finally:
            conn.close()
    return ok, fid


# ============================================================ former employees (exit rehire flag)
def former_employee_by_nid(conn, raw_nid):
    """The exited employee file with this national ID (keyed hash, never the value), or None."""
    try:
        from app.hrm.core import pii
        h = pii.keyed_hash(raw_nid) if raw_nid else None
    except Exception:
        return None
    if not h:
        return None
    r = conn.execute("SELECT id FROM prob_employees WHERE national_id_hash=? AND employment_status='exited' "
                     "ORDER BY id DESC LIMIT 1", (h,)).fetchone()
    return r["id"] if r else None


def rehire_flag(conn, k):
    """The latest exit rehire flag of the employee this candidate was (former_employee_id or the
    internal link), as {rehire_status, rehire_note, reference}, or None."""
    emp = (k or {}).get("former_employee_id") or (k or {}).get("internal_employee_id")
    if not emp:
        return None
    from app.hrm.exit.extras import rehire_of_employee
    try:
        return rehire_of_employee(conn, emp)
    except Exception:
        conn.rollback()
        return None


def is_own_file(conn, user, k):
    """True when the candidate file is the signed-in user's own (internal) application."""
    me = c.employee_of(conn, user)
    return bool(me) and (k or {}).get("internal_employee_id") == me


def _p13_self_guard(conn, inst, task, decision, user):
    """PRE_HOOK: nobody acts on any step of the selection that names them (an internal applicant)."""
    import json as _json
    from app.hrm import workflow as wf
    emp = (_json.loads(inst["context_json"] or "{}") or {}).get("employee_id")
    if emp and wf._employee_of_user(conn, user["id"]) == emp:
        return "self_approval"
    return None


def _register_p13_guard():
    from app.hrm import workflow as wf
    prev = wf.PRE_HOOKS.get("p13_selection")
    if prev is None:
        wf.PRE_HOOKS["p13_selection"] = _p13_self_guard
    elif getattr(prev, "_lane_j", None) is None:          # chain an existing hook, never replace it
        def chained(conn, inst, task, decision, user):
            return _p13_self_guard(conn, inst, task, decision, user) or prev(conn, inst, task, decision, user)
        chained._lane_j = True
        wf.PRE_HOOKS["p13_selection"] = chained


_register_p13_guard()


# ============================================================ internal careers
def my_internal_candidate(conn, emp_id):
    r = conn.execute("SELECT * FROM hrm_candidates WHERE internal_employee_id=? ORDER BY id LIMIT 1", (emp_id,)).fetchone()
    return dict(r) if r else None


def careers(conn, user):
    """Open internal vacancies + my own application on each (never anyone else's)."""
    emp = c.employee_of(conn, user)
    vacs = live_vacancies(conn, internal_only=True)
    mine = {}
    k = my_internal_candidate(conn, emp) if emp else None
    if k:
        for a in conn.execute("SELECT vacancy_id, status, applied_at FROM hrm_applications WHERE candidate_id=?",
                              (k["id"],)).fetchall():
            mine[a["vacancy_id"]] = dict(a)
    for v in vacs:
        v["mine"] = mine.get(v["id"])
    return emp, vacs


def careers_apply(vid, user):
    """(ok, application_id | error). Only an internal, open vacancy; only for oneself; the
    applicant's own manager-requisition is refused (they would interview themself)."""
    from app.hrm.recruit import pipeline as pl, services as rs
    conn = get_db()
    try:
        emp_id = c.employee_of(conn, user)
        if not emp_id:
            return False, "no_employee"
        v = rs.get_vacancy(conn, vid)
        if not v or not v.get("is_internal") or v["status"] not in rs.VAC_LIVE:
            return False, "vacancy_closed"
        if not v.get("requester_user_id") or v["requester_user_id"] == user["id"]:
            return False, "internal_own_requisition"
        k = my_internal_candidate(conn, emp_id)
        e = dict(conn.execute("SELECT employee_name, name_ar FROM prob_employees WHERE id=?", (emp_id,)).fetchone())
    finally:
        conn.close()
    if not k:
        ok, cid, _ = rs.create_candidate({"full_name": e["employee_name"], "name_ar": e.get("name_ar"),
                                          "email": user.get("email"), "source": "internal", "consent": "1",
                                          "confirm_new": "1"}, user)
        if not ok:
            return False, cid
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_candidates SET is_internal=1, internal_employee_id=? WHERE id=?", (emp_id, cid))
            conn.commit()
        finally:
            conn.close()
    else:
        cid = k["id"]
    ok, aid = pl.create_application(cid, vid, user, source="internal", internal=True)
    if ok:
        conn = get_db()
        try:
            c.bell(conn, [u["username"] for u in c.users_with_role(conn, "hr_recruiter")], "Internal application",
                   f"{e['employee_name']} · {v['title_en']}", f"/hr/recruit/applications/{aid}")
            conn.commit()
        finally:
            conn.close()
        c.audit(user, "hrm_rec_internal_apply", f"vacancy {vid} application {aid}")
    return ok, aid


# ============================================================ offer letter (Arabic PDF)
LETTER_STATES = ("approved", "sent", "accepted")


def offer_letter(oid, user):
    """(pdf bytes, None) or (None, error). Pay lines only with hrm_pay_amounts_view."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf
    from app.hrm.recruit import pipeline as pl
    if not c.can(user, c.RV):
        return None, "forbidden"
    conn = get_db()
    try:
        o = pl.get_offer(conn, oid)
        if not o:
            return None, "not_found"
        if o["status"] not in LETTER_STATES:
            return None, "bad_state"
        k = conn.execute("SELECT name_ar FROM hrm_candidates WHERE id=?", (o["candidate_id"],)).fetchone()
        d = conn.execute("SELECT name_en, name_ar FROM hrm_departments WHERE id=?", (o["dept_id"],)).fetchone() \
            if o.get("dept_id") else None
    finally:
        conn.close()
    rows = [("الوظيفة", o.get("position") or o.get("title_en")),
            ("الإدارة", (d["name_ar"] or d["name_en"]) if d else None),
            ("نوع التعاقد", o.get("employment_type")),
            ("تاريخ الالتحاق المتوقع", o.get("joining_date")),
            ("فترة الاختبار (أشهر)", o.get("probation_months")),
            ("العرض ساري حتى", o.get("valid_until"))]
    if c.can(user, c.AMOUNTS):
        cur = "ج.م" if (o.get("currency") or "EGP") == "EGP" else o.get("currency")
        rows += [("الأجر الأساسي الشهري", f"{o['basic_salary']} {cur}" if o.get("basic_salary") else None),
                 ("البدلات الشهرية", f"{o['allowances']} {cur}" if o.get("allowances") else None)]
    else:
        rows.append(("الأجر", "تُبلَّغ التفاصيل المالية من إدارة الموارد البشرية"))
    buf = io.BytesIO()
    cv = arabic_pdf.wrap(canvas.Canvas(buf, pagesize=A4))
    w, h = A4
    right, y = w - 50, h - 80
    cv.setFont("Helvetica-Bold", 16)
    cv.drawRightString(right, y, "خطاب عرض عمل")
    y -= 26
    cv.setFont("Helvetica", 11)
    cv.drawRightString(right, y, f"رقم العرض: {o.get('ref') or oid}    التاريخ: {c.today().isoformat()}")
    y -= 36
    cv.setFont("Helvetica", 13)
    cv.drawRightString(right, y, "السيد/ة " + ((k["name_ar"] if k else None) or o.get("full_name") or "-"))
    y -= 28
    cv.drawRightString(right, y, "يسعدنا أن نعرض عليكم الالتحاق بالعمل لدينا وفق ما يلي:")
    y -= 30
    for label, v in rows:
        cv.drawRightString(right, y, f"{label}: {v if v not in (None, '') else '-'}")
        y -= 24
    if o.get("conditions"):
        y -= 6
        cv.drawRightString(right, y, "شروط العرض: " + str(o["conditions"])[:120])
        y -= 24
    y -= 14
    cv.drawRightString(right, y, "يخضع هذا العرض لاستيفاء المستندات والفحوصات المطلوبة، ولا يُعد عقد عمل.")
    y -= 50
    cv.drawRightString(right, y, "إدارة الموارد البشرية")
    cv.showPage()
    cv.save()
    c.audit(user, "hrm_rec_offer_letter", f"offer {oid}")
    return buf.getvalue(), None


# ============================================================ offer expiry (scheduler pass)
def expire_offers_sweep():
    """Approved / sent offers whose valid_until (Cairo day) has passed become 'expired' through
    pipeline.withdraw_offer (a sent one closes its offer_answer step as a 'no'). The actor is the
    recruiter who sent / made it, else any active recruiter; if nobody can, recruiters get a bell."""
    from app.hrm.recruit import pipeline as pl
    today = c.today().isoformat()
    conn = get_db()
    try:
        due = [dict(r) for r in conn.execute(
            "SELECT id, ref, sent_by_user_id, created_by_user_id FROM hrm_offers WHERE status IN ('approved','sent') "
            "AND valid_until IS NOT NULL AND valid_until<>'' AND valid_until<? ORDER BY id LIMIT 200", (today,))]
        recruiters = c.users_with_role(conn, "hr_recruiter")
    finally:
        conn.close()
    n = 0
    for o in due:
        conn = get_db()
        try:
            actors = [c.user_row(conn, o["sent_by_user_id"]), c.user_row(conn, o["created_by_user_id"])] + recruiters
        finally:
            conn.close()
        ok = False
        for u in [a for a in actors if a and a.get("is_active", 1)]:
            ok, _ = pl.withdraw_offer(o["id"], {"reason": f"validity ended (valid until passed, {today})"}, u, "expired")
            if ok:
                n += 1
                break
        if not ok:
            conn = get_db()
            try:
                c.bell(conn, [u["username"] for u in recruiters], "Offer validity ended", o["ref"] or str(o["id"]),
                       f"/hr/recruit/offers/{o['id']}", ext_key=f"hrm_offer_expiry:{o['id']}")
                conn.commit()
            finally:
                conn.close()
    return {"offers_expired": n, "offers_due": len(due)}


# ============================================================ onboarding survey
SURVEY_QUESTIONS = ("welcome", "role_clarity", "equipment", "training", "buddy")
SURVEY_MILESTONES = ("day1", "day30", "day90")
SURVEY_MIN_N = 3          # a bucket with fewer answers is hidden (a single answer is a person)


def survey_parts(form, score):
    """(score, milestone, answers_json) for onboard.services.add_survey: the score is the
    rounded mean of the 1-5 answers when no overall score is given."""
    answers = {q: c.int_in(form.get("q_" + q), 1, 5) for q in SURVEY_QUESTIONS}
    answers = {q: v for q, v in answers.items() if v is not None}
    if score is None and answers:
        score = int((Decimal(sum(answers.values())) / Decimal(len(answers))).quantize(Decimal("1"), ROUND_HALF_UP))
    ms = form.get("milestone") if form.get("milestone") in SURVEY_MILESTONES else None
    return score, ms, (json.dumps(answers) if answers else None)


def _avg(vals):
    if len(vals) < SURVEY_MIN_N:
        return None
    return (Decimal(sum(vals)) / Decimal(len(vals))).quantize(Decimal("0.1"), ROUND_HALF_UP)


def survey_analytics(conn):
    """Per milestone x question averages from the structured answers, plus the overall score per
    respondent type. No names, no comments, no plan ids; buckets under SURVEY_MIN_N are None."""
    by = {m: {q: [] for q in SURVEY_QUESTIONS} for m in SURVEY_MILESTONES}
    overall = {}
    for r in conn.execute("SELECT respondent, score, milestone, answers_json FROM hrm_onb_surveys").fetchall():
        if r["score"] is not None:
            overall.setdefault(r["respondent"] or "other", []).append(int(r["score"]))
        if r["milestone"] in by and r["answers_json"]:
            for q, v in json.loads(r["answers_json"]).items():
                if q in by[r["milestone"]]:
                    by[r["milestone"]][q].append(int(v))
    grid = {m: {q: {"n": len(v), "avg": _avg(v)} for q, v in qs.items()} for m, qs in by.items()}
    resp = {k: {"n": len(v), "avg": _avg(v)} for k, v in sorted(overall.items())}
    return {"grid": grid, "respondents": resp, "min_n": SURVEY_MIN_N}


# ============================================================ IT hand-off (soft link)
def it_handoff_create(pid, form, user):
    """(ok, id | error). Records what IT must prepare for the joiner; IT sees it on /my-work and
    gets a bell. Nothing is sent to the ITSM system: IT opens its own ticket if it wants one."""
    from app.hrm.onboard import services as ob
    if not c.can(user, c.OM):
        return False, "forbidden"
    items = c.text(form.get("items"), 1000)
    if not items:
        return False, "items_required"
    needed = form.get("needed_by") or None
    if needed and not c.as_date(needed):
        return False, "bad_date"
    conn = get_db()
    try:
        p = ob.get_plan(conn, pid)
        if not p or p["status"] != "active" or not ob._in_dept(user, p["employee_id"]):
            return False, "not_found"
        hid = conn.execute("INSERT INTO hrm_it_handoffs (plan_id, employee_id, items, needed_by, status, note, "
                           "created_by, created_at) VALUES (?,?,?,?,'open',?,?,?)",
                           (pid, p["employee_id"], items, needed or p.get("start_date"), c.text(form.get("note")),
                            user.get("username"), utcnow())).lastrowid
        far = c.wf.outside_dept(conn, [p["employee_id"]])[p["employee_id"]]
        c.bell(conn, [u["username"] for u in c.users_with_role(conn, "it_onboarding") if u["id"] not in far],
               "IT equipment for a new joiner",
               f"{p['employee_name']} · {needed or p.get('start_date') or ''}", "/hr/onboarding/it-handoffs")
        conn.commit()
    finally:
        conn.close()
    c.audit(user, "hrm_onb_it_handoff", f"plan {pid} handoff {hid}")
    return True, hid


def it_handoff_done(hid, form, user):
    if not c.can(user, c.OM):
        return False, "forbidden"
    from app.hrm.core.services import dept_scope_sql
    scope, args = dept_scope_sql(user, "e")
    conn = get_db()
    try:
        n = conn.execute("UPDATE hrm_it_handoffs SET status='done', done_by=?, done_at=?, done_note=? WHERE id=? "
                         f"AND status='open' AND employee_id IN (SELECT e.id FROM prob_employees e WHERE {scope})",
                         [user.get("username"), utcnow(), c.text(form.get("note")), hid] + args).rowcount
        conn.commit()
    finally:
        conn.close()
    if not n:
        return False, "bad_state"
    c.audit(user, "hrm_onb_it_handoff_done", f"handoff {hid}")
    return True, hid


def it_handoffs(conn, status=None, plan_id=None, user=None):
    """`user`: the account reading a list, for its department limit (a plan page has checked its own)."""
    from app.hrm.core.services import dept_scope_sql
    scope, p = dept_scope_sql(user, "e") if user else ("1=1", [])
    sql = ("SELECT h.*, e.employee_code, e.employee_name FROM hrm_it_handoffs h JOIN prob_employees e "
           f"ON e.id=h.employee_id WHERE {scope} ")
    if status:
        sql, p = sql + "AND h.status=? ", p + [status]
    if plan_id:
        sql, p = sql + "AND h.plan_id=? ", p + [plan_id]
    return [dict(r) for r in conn.execute(sql + "ORDER BY h.status='open' DESC, h.needed_by, h.id DESC LIMIT 200", p)]


def it_work_items(conn, user):
    """/my-work rows for IT (role it_onboarding): the open hand-offs."""
    if (user or {}).get("role") != "it_onboarding":
        return []
    return [{"kind": "it_handoff", "title": f"{r['employee_code']} · {r['employee_name']}", "due": r["needed_by"],
             "url": "/hr/onboarding/it-handoffs"} for r in it_handoffs(conn, "open", user=user)[:8]]


def _selfcheck():
    assert _col(" Full Name ") == "full_name" and _col("phone") == "mobile" and _col("الاسم") == "full_name"
    assert _col("salary") is None
    assert survey_parts({"q_welcome": "5", "q_training": "4"}, None)[0] == 5      # 4.5 rounds half up
    assert survey_parts({"q_welcome": "9"}, None)[0] is None
    assert _avg([5, 4]) is None and _avg([5, 4, 4]) == Decimal("4.3")


_selfcheck()
