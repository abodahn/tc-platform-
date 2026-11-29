"""USoft / Excel employee import: upload -> staged rows -> preview (the dry run) -> apply.

USoft stays the reference until payroll is live (owner decision 2026-11-29), so a
re-import overwrites the fields it carries. Idempotent: apply recomputes the diff
against the live master, so applying the same file twice changes nothing the second
time; a batch applies once. Salary columns (basic, insurance wage) are read only for
hrm_pay_amounts_view holders and go to hrm_salaries (Decimal, effective-dated); a batch
that carries salaries is applied by a second person (maker-checker).

What an import never does: change an existing employee's employment status (exits run
through P2.5, activation through P2.1), touch the uploader's own record, reach an employee
outside the uploader's department scope, or reuse a national ID already on someone else.
Those rows are error rows, re-checked at apply.
"""
import hashlib
import json

from app import tabular
from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm.schema import _norm
from app.security import user_has_permission

from . import pii
from . import services as S

# field -> header spellings (compared after _h(): casefold, spaces/underscores collapsed)
HEADERS = {
    "employee_code": ("code", "employee code", "emp code", "employee no", "employee number", "staff no",
                      "الكود", "كود الموظف", "رقم الموظف", "sicil no", "personel no"),
    "employee_name": ("name", "employee name", "full name", "الاسم", "اسم الموظف", "ad soyad"),
    "name_ar": ("name ar", "arabic name", "الاسم بالعربي", "الاسم العربي"),
    "department": ("department", "dept", "الإدارة", "الادارة", "departman"),
    "section": ("section", "القسم", "bölüm"),
    "job": ("job", "job title", "designation", "position", "الوظيفة", "المسمى الوظيفي", "görev"),
    "grade": ("grade", "الدرجة", "kademe"),
    "location": ("location", "site", "الموقع", "lokasyon"),
    "cost_center": ("cost center", "cost centre", "مركز التكلفة", "masraf merkezi"),
    "hire_date": ("hire date", "joining date", "date of joining", "تاريخ التعيين", "işe giriş"),
    "birth_date": ("birth date", "date of birth", "dob", "تاريخ الميلاد", "doğum tarihi"),
    "gender": ("gender", "sex", "النوع", "الجنس", "cinsiyet"),
    "national_id": ("national id", "nid", "الرقم القومي", "kimlik no"),
    "phone": ("phone", "mobile", "الموبايل", "التليفون", "الهاتف", "telefon"),
    "manager_code": ("manager code", "manager", "direct manager code", "كود المدير", "yönetici"),
    "status": ("status", "الحالة", "durum"),
    "contract_type": ("contract type", "نوع العقد"),
    "usoft_ref": ("usoft ref", "usoft id", "usoft"),
    # never 'brüt' (gross = basic + allowances): it is not the basic
    "basic": ("basic", "basic salary", "الأساسي", "الاساسي", "المرتب الأساسي", "temel maaş"),
    "insurance_wage": ("insurance wage", "الأجر التأميني", "الاجر التاميني", "sgk matrahı"),
}
ORG_COLS = {"department": ("hrm_departments", "dept_id"), "section": ("hrm_sections", "section_id"),
            "job": ("hrm_jobs", "job_id"), "grade": ("hrm_grades", "grade_id"),
            "location": ("hrm_locations", "location_id"), "cost_center": ("hrm_cost_centers", "cost_center_id")}
PLAIN = ("employee_name", "name_ar", "phone", "usoft_ref")
SALARY = ("basic", "insurance_wage")
MAX_ROWS = 20000


def _h(t):
    return " ".join(str(t or "").replace("_", " ").replace("-", " ").split()).casefold()


_ALIAS = {_h(a): f for f, al in HEADERS.items() for a in al + (f,)}


def map_header(rows):
    """(header_row_index, {col_index: field}) — the first row (of 10) naming the code column."""
    for i, row in enumerate(rows[:10]):
        cols = {j: _ALIAS[_h(c)] for j, c in enumerate(row) if _h(c) in _ALIAS}
        if "employee_code" in cols.values() and len(cols) >= 2:
            return i, cols
    return None, {}


def _gender(v):
    v = _h(v)
    return "m" if v in ("m", "male", "ذكر", "erkek") else "f" if v in ("f", "female", "أنثى", "انثى", "kadın") else None


def _status(v):
    """'active' / 'exited', or None for a word we do not know (an error row, never 'active')."""
    v = _h(v)
    if v in ("exited", "terminated", "resigned", "left", "inactive", "منتهي", "ترك", "مستقيل", "ayrıldı"):
        return "exited"
    if v in ("active", "working", "on duty", "نشط", "يعمل", "قائم", "على رأس العمل", "aktif", "çalışıyor"):
        return "active"
    return None


def parse_row(raw, with_salary):
    """Clean one mapped row -> (data, error_code)."""
    d = {}
    code = str(raw.get("employee_code") or "").strip()[:40]
    if not code:
        return None, "hrm.core.imp.err_code"
    d["employee_code"] = code
    for c in PLAIN:
        if raw.get(c) not in (None, ""):
            d[c] = str(raw[c]).strip()[:200]
    for c in ORG_COLS:
        if raw.get(c) not in (None, ""):
            d[c] = " ".join(str(raw[c]).split())[:120]
    try:
        for c in ("hire_date", "birth_date"):
            if raw.get(c) not in (None, ""):
                d[c] = S.iso(raw[c])
    except S.Err:
        return None, "hrm.core.imp.err_date"
    if raw.get("gender") not in (None, ""):
        d["gender"] = _gender(raw["gender"])
    if raw.get("contract_type") in S.CONTRACT_TYPES:
        d["contract_type"] = raw["contract_type"]
    nid = pii.clean(raw.get("national_id"))
    if nid:
        if not (nid.isdigit() and len(nid) == 14) and not (nid.isalnum() and 6 <= len(nid) <= 20 and not nid.isdigit()):
            return None, "hrm.core.imp.err_nid"
        d["national_id"] = nid
    if raw.get("manager_code") not in (None, ""):
        d["manager_code"] = str(raw["manager_code"]).strip()[:40]
    d["status"] = None
    if raw.get("status") not in (None, ""):
        d["status"] = _status(raw["status"])
        if d["status"] is None:
            return None, "hrm.core.imp.err_status"
    if with_salary:
        for c in SALARY:
            if raw.get(c) not in (None, ""):
                v = S.dec(raw[c])
                if v is None or v < 0:
                    return None, "hrm.core.imp.err_amount"
                d[c] = str(k.money(v))
    if not d.get("employee_name"):
        d.setdefault("employee_name", None)
    return d, None


def _org_lookup(conn, table, name, dept_id=None):
    """id of the org row named `name` (the backfill's matching key), or None."""
    key = _norm(name)
    src = ", source_key" if table in ("hrm_departments", "hrm_sections") else ""
    sql, args = f"SELECT id, name_en{src} FROM {table}", []
    if table == "hrm_sections":
        sql += " WHERE department_id IS NULL" if dept_id is None else " WHERE department_id=?"
        args = [] if dept_id is None else [dept_id]
    for r in conn.execute(sql + " ORDER BY id", args).fetchall():
        if key in (_norm(r["name_en"]), r["source_key"] if src else None):
            return r["id"]
    return None


def _org_id(conn, table, name, dept_id=None, create=True):
    rid = _org_lookup(conn, table, name, dept_id)
    if rid or not create:
        return rid
    now = utcnow()
    cols, vals = ["name_en", "active", "created_at", "updated_at"], [" ".join(name.split()), 1, now, now]
    if table in ("hrm_departments", "hrm_sections"):
        cols.append("source_key")
        vals.append(_norm(name))
    if table == "hrm_sections":
        cols.append("department_id")
        vals.append(dept_id)
    cur = conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
    return cur.lastrowid


def diff(conn, d, salary_from, create_org=False):
    """(action, changes {col: (old, new)}, employee row or None). Org names that do not exist yet
    show as new names (created at apply)."""
    emp = conn.execute("SELECT * FROM prob_employees WHERE employee_code=?", (d["employee_code"],)).fetchone()
    emp = dict(emp) if emp else None
    ch = {}

    def cmp(col, new, old_val=None):
        old = (emp or {}).get(col) if old_val is None else old_val
        if new is not None and str(new) != str(old if old is not None else ""):
            ch[col] = (old, new)

    for c in PLAIN + ("hire_date", "birth_date", "gender", "contract_type"):
        if d.get(c) is not None:
            cmp(c, d[c])
    dept_id = None
    for c, (table, col) in ORG_COLS.items():
        if not d.get(c):
            continue
        parent = dept_id if c == "section" else None
        if c == "section" and dept_id is None and emp:
            parent = emp.get("dept_id")
        rid = _org_id(conn, table, d[c], parent, create=create_org) if create_org else _org_lookup(conn, table, d[c], parent)
        if c == "department":
            dept_id = rid
        if rid is None:
            ch[col] = ((emp or {}).get(col), "new:" + d[c])
        else:
            cmp(col, rid)
    if d.get("national_id"):
        h = pii.keyed_hash(d["national_id"])
        if h != (emp or {}).get("national_id_hash"):
            ch["national_id"] = ("•" if (emp or {}).get("national_id_hash") else None, "•" * 10 + d["national_id"][-4:])
    if d.get("manager_code"):
        m = conn.execute("SELECT id FROM prob_employees WHERE employee_code=?", (d["manager_code"],)).fetchone()
        mid = m["id"] if m else "code:" + d["manager_code"]
        if not emp or str(emp.get("manager_employee_id")) != str(mid):
            ch["manager_employee_id"] = ((emp or {}).get("manager_employee_id"), mid)
    if d.get("status"):
        cur_st = S.status_of(emp) if emp else None
        if cur_st != d["status"]:
            ch["employment_status"] = (cur_st, d["status"])
    for c in SALARY:
        if d.get(c):
            cur = k.salary_on(conn, emp["id"], salary_from).get(c) if emp else None
            if not cur or cur["amount"] != k.money(d[c]):
                ch["salary:" + c] = ("***" if cur else None, "***")
    return ("create" if not emp else "update" if ch else "unchanged"), ch, emp


def row_error(conn, user, d, ch, emp, me=None, scope=None):
    """The lifecycle / scope rules an import row must not break (see the module doc)."""
    if emp and me and emp["id"] == me:
        return "hrm.core.imp.err_self"
    if emp and scope and not conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {scope[0]}",
                                          [emp["id"]] + list(scope[1])).fetchone():
        return "hrm.core.imp.err_scope"
    if emp and "employment_status" in ch:
        old, new = ch["employment_status"]
        if old == "exited":
            return "hrm.core.imp.err_exited"          # exit completed in the portal: never reactivated
        return "hrm.core.imp.err_use_exit" if new == "exited" else "hrm.core.imp.err_status_change"
    if not emp and d.get("status") == "exited":
        return "hrm.core.imp.err_use_exit"
    if d.get("national_id") and conn.execute(
            "SELECT 1 FROM prob_employees WHERE national_id_hash=? AND employee_code<>?",
            (pii.keyed_hash(d["national_id"]), d["employee_code"])).fetchone():
        return "hrm.core.err.nid_duplicate"
    return None


def stage(upload, user, salary_from=None):
    if not S.can_edit(user):
        return None, "hrm.core.err.forbidden"
    raw = upload.read() if hasattr(upload, "read") else upload
    try:
        rows, _meta = tabular.read_grid(raw)
    except tabular.TableError:
        return None, "hrm.core.imp.err_file"
    hi, cols = map_header(rows)
    if hi is None:
        return None, "hrm.core.imp.err_header"
    body = rows[hi + 1:]
    if len(body) > MAX_ROWS:
        return None, "hrm.core.imp.err_big"
    with_salary = user_has_permission(user, "hrm_pay_amounts_view") and bool({"basic", "insurance_wage"} & set(cols.values()))
    try:
        salary_from = S.iso(salary_from) or S.today().isoformat()
    except S.Err:
        return None, "hrm.core.err.date"
    conn = get_db()
    try:
        me = S.my_employee_id(user, conn)
        scope = S.scope_sql(user, "e")[:2]
        now = utcnow()
        cur = conn.execute("INSERT INTO hrm_import_batches (file_name, checksum, status, salary_from, with_salary, "
                           "created_by, created_at) VALUES (?,?, 'staged', ?,?,?,?)",
                           ((getattr(upload, "filename", "") or "import")[:120], hashlib.sha256(raw).hexdigest(),
                            salary_from, 1 if with_salary else 0, user.get("username"), now))
        bid = cur.lastrowid
        counts = {"create": 0, "update": 0, "unchanged": 0, "error": 0}
        seen, seen_nid = set(), set()
        for n, row in enumerate(body, start=hi + 2):
            if not any(str(c or "").strip() for c in row):
                continue
            mapped = {f: (row[j] if j < len(row) else "") for j, f in cols.items()}
            d, err = parse_row(mapped, with_salary)
            if not err and d["employee_code"] in seen:
                err = "hrm.core.imp.err_dup_row"
            if not err and d.get("national_id") and d["national_id"] in seen_nid:
                err = "hrm.core.err.nid_duplicate"         # two rows of one file share an ID
            if err:
                act, ch = "error", {}
            else:
                seen.add(d["employee_code"])
                if d.get("national_id"):
                    seen_nid.add(d["national_id"])
                act, ch, emp = diff(conn, d, salary_from)
                err = row_error(conn, user, d, ch, emp, me, scope)
                if not err and act == "create" and not d.get("employee_name"):
                    err = "hrm.core.imp.err_name"
                if err:
                    act, ch = "error", {}
            counts[act] += 1
            stored = dict(d or {}, national_id=None) if d else {}
            if d and d.get("national_id"):
                stored["national_id_enc"] = pii.enc(d["national_id"])   # never kept in clear
            conn.execute("INSERT INTO hrm_import_rows (batch_id, row_no, employee_code, action, data_json, diff_json, "
                         "error) VALUES (?,?,?,?,?,?,?)",
                         (bid, n, (d or {}).get("employee_code") or str(mapped.get("employee_code") or "")[:40],
                          act, json.dumps(stored), json.dumps({c: [str(a) if a is not None else None, str(b)]
                                                               for c, (a, b) in ch.items()}), err))
        conn.execute("UPDATE hrm_import_batches SET total=?, creates=?, updates=?, unchanged=?, errors=? WHERE id=?",
                     (sum(counts.values()), counts["create"], counts["update"], counts["unchanged"],
                      counts["error"], bid))
        S.audit(conn, user, "hrm_import_stage", f"batch {bid}: {counts}")
        conn.commit()
        return bid, None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def batch(bid):
    conn = get_db()
    try:
        b = conn.execute("SELECT * FROM hrm_import_batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return None, []
        rows = [dict(r, diff=json.loads(r["diff_json"] or "{}")) for r in conn.execute(
            "SELECT id, row_no, employee_code, action, diff_json, error FROM hrm_import_rows WHERE batch_id=? "
            "ORDER BY CASE action WHEN 'error' THEN 0 WHEN 'create' THEN 1 WHEN 'update' THEN 2 ELSE 3 END, row_no "
            "LIMIT 2000", (bid,))]
        return dict(b), rows
    finally:
        conn.close()


def batches():
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM hrm_import_batches ORDER BY id DESC LIMIT 20")]
    finally:
        conn.close()


def _write(conn, d, emp, batch_id, salary_from, user):
    vals = {c: d[c] for c in PLAIN + ("hire_date", "birth_date", "gender", "contract_type") if d.get(c) is not None}
    dept_id = emp.get("dept_id") if emp else None
    for c, (table, col) in ORG_COLS.items():
        if d.get(c):
            parent = dept_id if c == "section" else None
            vals[col] = _org_id(conn, table, d[c], parent)
            if c == "department":
                dept_id = vals[col]
                vals["department"] = d[c]
            elif c == "section":
                vals["section"] = d[c]
            elif c == "job":
                vals["designation"] = d[c]
    if d.get("national_id_enc"):
        nid = pii.dec(d["national_id_enc"])
        if nid:
            vals["national_id_enc"], vals["national_id_hash"] = pii.enc(nid), pii.keyed_hash(nid)
    if d.get("hire_date"):
        vals["joining_date"] = d["hire_date"]
    now = utcnow()           # employment_status: only a new employee is created 'active' (row_error)
    if emp is None:
        vals.update({"employee_code": d["employee_code"], "file_status": "activated", "is_deleted": 0,
                     "created_at": now, "updated_at": now, "source_file": f"hrm_import:{batch_id}"})
        vals.setdefault("employment_status", "active")
        vals.setdefault("active", 1)
        conn.execute(f"INSERT INTO prob_employees ({', '.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                     list(vals.values()))
        emp = dict(conn.execute("SELECT * FROM prob_employees WHERE employee_code=?", (d["employee_code"],)).fetchone())
        k.add_event(conn, emp["id"], "hired", d.get("hire_date") or S.today(), ref=f"import:{batch_id}",
                    by=user.get("username"))
        S.write_assignment(conn, emp["id"], emp, d.get("hire_date") or S.today(), "import", user)
    else:
        moved = any(vals.get(c) is not None and vals.get(c) != emp.get(c) for c in S.ORG_FK)
        if vals:
            conn.execute(f"UPDATE prob_employees SET {', '.join(c + '=?' for c in vals)}, updated_at=? WHERE id=?",
                         list(vals.values()) + [now, emp["id"]])
        if moved:
            new = dict(conn.execute("SELECT * FROM prob_employees WHERE id=?", (emp["id"],)).fetchone())
            S.write_assignment(conn, emp["id"], new, S.today(), "usoft_import", user)
    for c in SALARY:
        if d.get(c):
            cur = k.salary_on(conn, emp["id"], salary_from).get(c)
            if not cur or cur["amount"] != k.money(d[c]):
                k.set_salary(conn, emp["id"], c, d[c], salary_from, source=f"import:{batch_id}",
                             by=user.get("username"))
    return emp["id"]


def apply(bid, user):
    """Apply a staged batch once. Returns (summary dict, error)."""
    if not S.can_edit(user):
        return None, "hrm.core.err.forbidden"
    conn = get_db()
    try:
        b = conn.execute("SELECT * FROM hrm_import_batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return None, "hrm.core.err.not_found"
        if b["status"] != "staged":
            return None, "hrm.core.imp.err_done"
        if b["with_salary"] and not user_has_permission(user, "hrm_pay_amounts_view"):
            return None, "hrm.core.err.forbidden"
        if b["with_salary"] and b["created_by"] == user.get("username"):
            return None, "hrm.core.imp.err_four_eyes"   # salaries: a second person applies the batch
        me = S.my_employee_id(user, conn)
        scope = S.scope_sql(user, "e")[:2]
        done = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
        managers = []
        for r in conn.execute("SELECT * FROM hrm_import_rows WHERE batch_id=? AND action<>'error' ORDER BY row_no",
                              (bid,)).fetchall():
            d = json.loads(r["data_json"])
            if d.get("national_id_enc"):
                d["national_id"] = pii.dec(d["national_id_enc"])
            act, ch, emp = diff(conn, d, b["salary_from"])       # recomputed: idempotent
            if row_error(conn, user, d, ch, emp, me, scope):    # the live master changed since staging
                done["skipped"] += 1
                continue
            if act == "unchanged":
                done["unchanged"] += 1
                continue
            eid = _write(conn, d, emp, bid, b["salary_from"], user)
            done["created" if emp is None else "updated"] += 1
            if d.get("manager_code"):
                managers.append((eid, d["manager_code"]))
        for eid, code in managers:          # second pass: a manager may be further down the file
            m = conn.execute("SELECT id FROM prob_employees WHERE employee_code=?", (code,)).fetchone()
            if m and m["id"] != eid:
                conn.execute("UPDATE prob_employees SET manager_employee_id=? WHERE id=?", (m["id"], eid))
        conn.execute("UPDATE hrm_import_batches SET status='applied', applied_by=?, applied_at=? WHERE id=?",
                     (user.get("username"), utcnow(), bid))
        conn.execute("UPDATE hrm_import_rows SET data_json='{}' WHERE batch_id=?", (bid,))  # no staged PII kept
        S.audit(conn, user, "hrm_import_apply", f"batch {bid}: {done}")
        conn.commit()
        return done, None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def discard(bid, user):
    if not S.can_edit(user):
        return "hrm.core.err.forbidden"
    conn = get_db()
    try:
        n = conn.execute("UPDATE hrm_import_batches SET status='discarded' WHERE id=? AND status='staged'",
                         (bid,)).rowcount
        conn.execute("UPDATE hrm_import_rows SET data_json='{}' WHERE batch_id=?", (bid,))
        conn.commit()
        return None if n else "hrm.core.imp.err_done"
    finally:
        conn.close()


TEMPLATE_HEAD = ["employee_code", "employee_name", "name_ar", "department", "section", "job", "grade",
                 "location", "hire_date", "birth_date", "gender", "national_id", "phone", "manager_code",
                 "status", "contract_type", "usoft_ref", "basic", "insurance_wage"]
