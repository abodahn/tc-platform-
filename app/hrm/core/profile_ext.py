"""HR lane J — employee-file extras.

  photo        upload (HR editor, or the employee for their own), 1 MB, PNG / JPEG / WebP checked by
               magic bytes; served only through an auth-checked route (HR / team / self, and colleagues
               who can open the directory see active colleagues' photos — work data, like the card)
  dependents   family members (HR edits; HR and the employee see them)
  contacts     several emergency contacts (HR or the employee themself)
  qualifications  degrees / certificates / courses (HR edits) + the /people skills matrix rows
  doc expiry   an expiry date on any document line; the daily sweep rings HR once per document
  bulk         a few safe fields for many employees at once, through services.save_master
               (same validation, scope, assignment history and audit as one edit)
  vcard        a colleague's work card as a .vcf (gated by hrm_data_export, audited)
Every function that takes `conn` never commits.
"""
import base64
from datetime import timedelta

from app.db import get_db, utcnow
from app.security import user_has_permission

from . import services as S

PHOTO_MAX = 1024 * 1024
PHOTO_MIME = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff", "image/webp": b"RIFF"}
RELATIONS = ("spouse", "child", "parent", "sibling", "other")
QUAL_KINDS = ("degree", "diploma", "certificate", "course", "license")
MAX_CONTACTS = 5
BULK_FIELDS = ("location_id", "cost_center_id", "pay_group", "manager_employee_id")
DIR_PERMS = ("hrm_self", "hrm_core_view")


def _level(conn, user, emp_id):
    emp = S.get_employee(conn, emp_id)
    return emp, S.access(user, emp, conn)


def _hr_writer(conn, user, emp_id):
    """HR editor on someone else's file in scope (never their own)."""
    emp, lvl = _level(conn, user, emp_id)
    if not emp:
        raise S.Err("hrm.core.err.not_found")
    if lvl != "hr" or not S.can_edit(user):
        raise S.Err("hrm.core.err.forbidden")
    if S.my_employee_id(user, conn) == emp_id:
        raise S.Err("hrm.core.err.self_edit")
    return emp


def _hr_or_self(conn, user, emp_id):
    emp, lvl = _level(conn, user, emp_id)
    if not emp:
        raise S.Err("hrm.core.err.not_found")
    if lvl == "self" or (lvl == "hr" and S.can_edit(user)):
        return emp, lvl
    raise S.Err("hrm.core.err.forbidden")


# ---- photo ------------------------------------------------------------------------------------
def set_photo(emp_id, upload, user):
    def go(conn):
        emp, _ = _hr_or_self(conn, user, emp_id)
        if upload is None or not getattr(upload, "filename", ""):
            raise S.Err("hrm.core.err.file_required")
        raw = upload.read(PHOTO_MAX + 1)
        if len(raw) > PHOTO_MAX:
            raise S.Err("hrm.core.ph.err_big")
        mime = (upload.mimetype or "").lower()
        magic = PHOTO_MIME.get(mime)
        if not magic or not raw.startswith(magic) or (mime == "image/webp" and raw[8:12] != b"WEBP"):
            raise S.Err("hrm.core.ph.err_type")
        b64 = base64.b64encode(raw).decode()
        if conn.execute("SELECT 1 FROM hrm_employee_photos WHERE employee_id=?", (emp_id,)).fetchone():
            conn.execute("UPDATE hrm_employee_photos SET content_type=?, content_b64=?, file_size=?, updated_by=?, "
                         "updated_at=? WHERE employee_id=?", (mime, b64, len(raw), user.get("username"), utcnow(), emp_id))
        else:
            conn.execute("INSERT INTO hrm_employee_photos (employee_id, content_type, content_b64, file_size, updated_by, "
                         "updated_at) VALUES (?,?,?,?,?,?)", (emp_id, mime, b64, len(raw), user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_photo_upload", emp["employee_code"])
    return S._run(go)


def remove_photo(emp_id, user):
    def go(conn):
        emp, _ = _hr_or_self(conn, user, emp_id)
        conn.execute("DELETE FROM hrm_employee_photos WHERE employee_id=?", (emp_id,))
        S.audit(conn, user, "hrm_photo_remove", emp["employee_code"])
    return S._run(go)


def photo(user, emp_id):
    """(mime, bytes) when this viewer may see the photo, else None."""
    conn = get_db()
    try:
        emp, lvl = _level(conn, user, emp_id)
        if not emp:
            return None
        if not lvl and not (user_has_permission(user, DIR_PERMS) and S.status_of(emp) == "active"):
            return None
        r = conn.execute("SELECT content_type, content_b64 FROM hrm_employee_photos WHERE employee_id=?",
                         (emp_id,)).fetchone()
        return (r["content_type"], base64.b64decode(r["content_b64"])) if r else None
    finally:
        conn.close()


def photo_ids(conn, ids):
    ids = [i for i in ids if i]
    if not ids:
        return set()
    return {r["employee_id"] for r in conn.execute(
        f"SELECT employee_id FROM hrm_employee_photos WHERE employee_id IN ({','.join('?' * len(ids))})", ids)}


# ---- dependents / emergency contacts / qualifications ------------------------------------------
def extras(conn, emp_id, level):
    """What the file tabs show. Dependents and contacts: HR and self only."""
    out = {"has_photo": bool(photo_ids(conn, [emp_id])), "skills": [], "qualifications": []}
    if level in ("hr", "self"):
        out["dependents"] = [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_dependents WHERE employee_id=? ORDER BY id", (emp_id,))]
        out["contacts"] = [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_emergency_contacts WHERE employee_id=? ORDER BY is_primary DESC, id", (emp_id,))]
        out["letters"] = [dict(r) for r in conn.execute(
            "SELECT ref, template_code, issued_by, issued_at FROM hrm_letter_log WHERE employee_id=? "
            "ORDER BY id DESC LIMIT 20", (emp_id,))]
    out["qualifications"] = [dict(r) for r in conn.execute(
        "SELECT * FROM hrm_qualifications WHERE employee_id=? ORDER BY year IS NULL, year DESC, id DESC", (emp_id,))]
    try:
        out["skills"] = [dict(r) for r in conn.execute(
            "SELECT operation, level, efficiency_pct FROM ppl_skills WHERE employee_id=? ORDER BY level DESC, operation",
            (emp_id,))]
    except Exception:
        conn.rollback()
    return out


def add_dependent(emp_id, form, user):
    def go(conn):
        emp = _hr_writer(conn, user, emp_id)
        name, rel = (form.get("name") or "").strip()[:120], form.get("relation")
        if not name or rel not in RELATIONS:
            raise S.Err("hrm.core.dep.err")
        conn.execute("INSERT INTO hrm_dependents (employee_id, name, relation, birth_date, gender, insured, note, "
                     "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (emp_id, name, rel, S.iso(form.get("birth_date")),
                      form.get("gender") if form.get("gender") in S.GENDERS else None,
                      1 if form.get("insured") else 0, (form.get("note") or "").strip()[:200] or None,
                      user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_dependent_add", f"{emp['employee_code']}: {rel}")
    return S._run(go)


def delete_dependent(emp_id, dep_id, user):
    def go(conn):
        emp = _hr_writer(conn, user, emp_id)
        if not (conn.execute("DELETE FROM hrm_dependents WHERE id=? AND employee_id=?", (dep_id, emp_id)).rowcount or 0):
            raise S.Err("hrm.core.err.not_found")
        S.audit(conn, user, "hrm_dependent_delete", emp["employee_code"])
    return S._run(go)


def add_contact(emp_id, form, user):
    def go(conn):
        emp, _ = _hr_or_self(conn, user, emp_id)
        name, phone = (form.get("name") or "").strip()[:120], (form.get("phone") or "").strip()[:30]
        if not name or sum(ch.isdigit() for ch in phone) < 7:
            raise S.Err("hrm.core.emc.err")
        n = conn.execute("SELECT COUNT(*) AS n FROM hrm_emergency_contacts WHERE employee_id=?", (emp_id,)).fetchone()["n"]
        if n >= MAX_CONTACTS:
            raise S.Err("hrm.core.emc.err_max")
        primary = 1 if (form.get("is_primary") or n == 0) else 0
        if primary:
            conn.execute("UPDATE hrm_emergency_contacts SET is_primary=0 WHERE employee_id=?", (emp_id,))
        conn.execute("INSERT INTO hrm_emergency_contacts (employee_id, name, relation, phone, is_primary, created_by, "
                     "created_at) VALUES (?,?,?,?,?,?,?)",
                     (emp_id, name, form.get("relation") if form.get("relation") in RELATIONS else "other", phone,
                      primary, user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_contact_add", emp["employee_code"])
    return S._run(go)


def delete_contact(emp_id, cid, user):
    def go(conn):
        emp, _ = _hr_or_self(conn, user, emp_id)
        if not (conn.execute("DELETE FROM hrm_emergency_contacts WHERE id=? AND employee_id=?", (cid, emp_id)).rowcount or 0):
            raise S.Err("hrm.core.err.not_found")
        S.audit(conn, user, "hrm_contact_delete", emp["employee_code"])
    return S._run(go)


def add_qualification(emp_id, form, user):
    def go(conn):
        emp = _hr_writer(conn, user, emp_id)
        kind, title = form.get("kind"), (form.get("title") or "").strip()[:160]
        year = S.to_int(form.get("year"))
        if kind not in QUAL_KINDS or not title or (year is not None and not 1950 <= year <= S.today().year + 1):
            raise S.Err("hrm.core.qual.err")
        conn.execute("INSERT INTO hrm_qualifications (employee_id, kind, title, institution, year, note, created_by, "
                     "created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (emp_id, kind, title, (form.get("institution") or "").strip()[:160] or None, year,
                      (form.get("note") or "").strip()[:200] or None, user.get("username"), utcnow()))
        S.audit(conn, user, "hrm_qualification_add", f"{emp['employee_code']}: {kind}")
    return S._run(go)


def delete_qualification(emp_id, qid, user):
    def go(conn):
        emp = _hr_writer(conn, user, emp_id)
        if not (conn.execute("DELETE FROM hrm_qualifications WHERE id=? AND employee_id=?", (qid, emp_id)).rowcount or 0):
            raise S.Err("hrm.core.err.not_found")
        S.audit(conn, user, "hrm_qualification_delete", emp["employee_code"])
    return S._run(go)


# ---- document expiry ----------------------------------------------------------------------------
def reminder_days():
    try:
        return max(1, min(int(S.setting("doc_expiry_reminder_days", "30") or 30), 365))
    except ValueError:
        return 30


def set_doc_expiry(emp_id, doc_id, value, user):
    def go(conn):
        emp = _hr_writer(conn, user, emp_id)
        d = S.iso(value)
        if not (conn.execute("UPDATE hrm_employee_docs SET expiry_date=?, expiry_reminded=NULL, updated_by=?, updated_at=? "
                             "WHERE id=? AND employee_id=?", (d, user.get("username"), utcnow(), doc_id, emp_id)).rowcount or 0):
            raise S.Err("hrm.core.err.not_found")
        S.audit(conn, user, "hrm_doc_expiry", f"{emp['employee_code']}: doc {doc_id} -> {d or '-'}")
    return S._run(go)


def expiring(user, days=None, lang="en"):
    """Documents of active employees in this user's scope that expire within `days` (or already did)."""
    sql, params, level = S.scope_sql(user, "e", None)
    if level != "hr":
        return []
    until = (S.today() + timedelta(days=days or reminder_days())).isoformat()
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT d.id, d.doc_type, d.expiry_date, d.status, e.id AS emp_id, e.employee_code, e.employee_name, e.name_ar "
            f"FROM hrm_employee_docs d JOIN prob_employees e ON e.id=d.employee_id WHERE {sql} AND {S.ACTIVE_SQL} "
            "AND COALESCE(e.is_deleted,0)=0 AND d.expiry_date IS NOT NULL AND d.expiry_date<=? ORDER BY d.expiry_date",
            params + [until]).fetchall()
        today, types = S.today().isoformat(), S.doc_types(conn, False)
        return [dict(r, label=(types.get(r["doc_type"]) or {}).get(f"name_{lang}") or
                     (types.get(r["doc_type"]) or {}).get("name_en") or r["doc_type"], name=(r["name_ar"] if lang == "ar" and r["name_ar"] else r["employee_name"]),
                     expired=r["expiry_date"] < today) for r in rows]
    finally:
        conn.close()


def expiry_sweep(conn):
    """Bell to the HR owners once per document (ext_key) when it enters the reminder window. -> count"""
    until = (S.today() + timedelta(days=reminder_days())).isoformat()
    n = 0
    for r in conn.execute(
            "SELECT d.id, d.doc_type, d.expiry_date, e.id AS emp_id, e.employee_code FROM hrm_employee_docs d "
            "JOIN prob_employees e ON e.id=d.employee_id WHERE d.expiry_date IS NOT NULL AND d.expiry_date<=? "
            f"AND (d.expiry_reminded IS NULL OR d.expiry_reminded<>d.expiry_date) AND {S.ACTIVE_SQL} "
            "AND COALESCE(e.is_deleted,0)=0", (until,)).fetchall():
        S.bell(conn, "Document expiring", f"{r['employee_code']}: {r['doc_type']} expires {r['expiry_date']}",
               f"/hr/employees/{r['emp_id']}?tab=documents", f"hrm:docexp:{r['id']}:{r['expiry_date']}", severity="warning")
        conn.execute("UPDATE hrm_employee_docs SET expiry_reminded=? WHERE id=?", (r["expiry_date"], r["id"]))
        n += 1
    return n


# ---- custody: what the employee holds -------------------------------------------------------------
def custody(conn, emp_id):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_custody WHERE employee_id=? ORDER BY returned_on IS NOT NULL, "
                                          "given_on DESC, id DESC", (emp_id,))]


def give_custody(emp_id, form, user):
    def go(conn):
        emp = _hr_writer(conn, user, emp_id)
        item, qty = (form.get("item") or "").strip()[:120], S.to_int(form.get("qty") or 1)
        if not item or not qty or not 0 < qty <= 10000:
            raise S.Err("hrm.core.cus.err")
        if S.status_of(emp) == "exited":
            raise S.Err("hrm.core.cus.err_exited")
        on = S.iso(form.get("given_on")) or S.today().isoformat()
        paper = bool(form.get("signed_paper"))
        conn.execute("INSERT INTO hrm_custody (employee_id, item, tag, qty, given_on, given_by, signed_how, signed_at, note, "
                     "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (emp_id, item, (form.get("tag") or "").strip()[:60] or None, qty, on, user.get("username"),
                      "paper" if paper else None, utcnow() if paper else None,
                      (form.get("note") or "").strip()[:200] or None, utcnow()))
        S.audit(conn, user, "hrm_custody_give", f"{emp['employee_code']}: {qty} x {item} on {on}")
        who = not paper and S.username_of_employee(conn, emp_id)
        if who:
            S.bell(conn, "Item in your custody", f"{qty} x {item}: confirm that you received it", "/hr/me/profile",
                   target_user=who)
    return S._run(go)


def return_custody(emp_id, cid, form, user):
    def go(conn):
        emp = _hr_writer(conn, user, emp_id)
        r = conn.execute("SELECT * FROM hrm_custody WHERE id=? AND employee_id=?", (cid, emp_id)).fetchone()
        if not r:
            raise S.Err("hrm.core.err.not_found")
        on = S.iso(form.get("returned_on")) or S.today().isoformat()
        if on < (r["given_on"] or ""):
            raise S.Err("hrm.core.cus.err_date")
        if not (conn.execute("UPDATE hrm_custody SET returned_on=?, returned_by=? WHERE id=? AND returned_on IS NULL",
                             (on, user.get("username"), cid)).rowcount or 0):
            raise S.Err("hrm.core.err.decided")
        S.audit(conn, user, "hrm_custody_return", f"{emp['employee_code']}: {r['qty']} x {r['item']} on {on}")
    return S._run(go)


def sign_custody(cid, user):
    """The employee confirms on their own page that they received the item: their signature."""
    def go(conn):
        me = S.my_employee_id(user, conn)
        if not me or not (conn.execute("UPDATE hrm_custody SET signed_how='self', signed_at=? WHERE id=? AND employee_id=? AND "
                                       "signed_at IS NULL", (utcnow(), cid, me)).rowcount or 0):
            raise S.Err("hrm.core.err.not_found")
        S.audit(conn, user, "hrm_custody_sign", f"#{cid}")
    return S._run(go)


# ---- HR's document list ----------------------------------------------------------------------------
def save_doc_type(form, user):
    """Add a type or change one (its code never changes: files already use it)."""
    def go(conn):
        import re
        if not user_has_permission(user, "hrm_core_manage"):
            raise S.Err("hrm.core.err.forbidden")
        code = re.sub(r"[^a-z0-9]+", "_", (form.get("code") or form.get("name_en") or "").strip().lower()).strip("_")[:40]
        names = [(form.get(f"name_{x}") or "").strip()[:80] for x in ("en", "ar", "tr")]
        if not code or not names[0]:
            raise S.Err("hrm.core.dt.err")
        flags = [1 if form.get(x) else 0 for x in ("required", "sensitive", "active")]
        old = conn.execute("SELECT * FROM hrm_doc_types WHERE code=?", (code,)).fetchone()
        if old and form.get("new"):
            raise S.Err("hrm.core.dt.err_dup")
        if old:
            conn.execute("UPDATE hrm_doc_types SET name_en=?, name_ar=?, name_tr=?, required=?, sensitive=?, active=?, "
                         "updated_by=?, updated_at=? WHERE code=?", names + flags + [user.get("username"), utcnow(), code])
        else:
            conn.execute("INSERT INTO hrm_doc_types (name_en, name_ar, name_tr, required, sensitive, active, updated_by, "
                         "updated_at, code) VALUES (?,?,?,?,?,?,?,?,?)", names + flags + [user.get("username"), utcnow(), code])
        was = f"required={old['required']} sensitive={old['sensitive']} active={old['active']} -> " if old else "new: "
        S.audit(conn, user, "hrm_doc_type", f"{code}: {was}required={flags[0]} sensitive={flags[1]} active={flags[2]}")
    return S._run(go)


# ---- bulk edit --------------------------------------------------------------------------------
def bulk_update(ids, field, value, user):
    """[(employee id, error | None)] — each row through save_master (scope, validation, history)."""
    if field not in BULK_FIELDS:
        return [(None, "hrm.core.bulk.err_field")]
    ids = [i for i in dict.fromkeys(S.to_int(x) for x in ids) if i][:500]
    if not ids:
        return [(None, "hrm.core.bulk.err_none")]
    if field == "manager_employee_id" and not S.to_int(value):
        return [(None, "hrm.core.bulk.err_manager")]          # an empty choice must not wipe 500 reporting lines
    return [(i, S.save_master(i, {field: value}, user)) for i in ids]


# ---- vCard ------------------------------------------------------------------------------------
def _vesc(v):
    return str(v or "").replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\r", " ").replace("\n", " ")


def vcard(user, emp_id, lang="en"):
    """Work card of an active colleague (name, job, department, work email). Audited by the route."""
    conn = get_db()
    try:
        emp = S.get_employee(conn, emp_id, lang)
        if not emp or S.status_of(emp) != "active":
            return None
        sql, args = S.dept_scope_sql(user, "e")          # an export follows the user's department scope
        if not conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + args).fetchone():
            return None
        # the WORK email is the linked platform account's; prob_employees.email is personal contact data
        u = conn.execute("SELECT email FROM users WHERE id=?", (emp["user_id"],)).fetchone() if emp.get("user_id") else None
        work_email = (u["email"] if u else "") or ""
        lines = ["BEGIN:VCARD", "VERSION:3.0", f"FN:{_vesc(emp['display_name'])}", f"N:{_vesc(emp['employee_name'])};;;;",
                 "ORG:" + _vesc(emp.get("dept")), f"TITLE:{_vesc(emp.get('job'))}",
                 f"NOTE:{_vesc(emp['employee_code'])}"]
        if work_email:
            lines.append(f"EMAIL;TYPE=WORK:{_vesc(work_email)}")
        lines.append("END:VCARD")
        S.audit(conn, user, "hrm_data_export", f"vcard: {emp['employee_code']}")
        conn.commit()
        return "\r\n".join(lines) + "\r\n", emp["employee_code"]
    finally:
        conn.close()
