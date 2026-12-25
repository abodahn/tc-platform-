"""USoft / Excel employee import: upload -> staged rows -> preview (the dry run) -> apply.

USoft stays the reference until payroll is live (owner decision 2026-11-29), so a
re-import overwrites the fields it carries. Idempotent: apply recomputes the diff
against the live master, so applying the same file twice changes nothing the second
time; a batch applies once. Salary columns (basic, insurance wage) are read only for
hrm_pay_amounts_view holders and go to hrm_salaries (Decimal, effective-dated); a batch
that carries salaries or payment accounts is applied by a second person (maker-checker): HR with
pay access, or whoever approves payroll. A column that is not read (unknown header, or the role may
not load it) is listed on the preview, never dropped silently.

Size: the live master is read once per request and compared in memory; rows are written in chunks,
each its own transaction, for at most APPLY_SECONDS per request. A bigger batch stays 'applying'
and the page carries on where it stopped (hrm_import_rows.done).

What an import never does: change an existing employee's employment status (exits run
through P2.5, activation through P2.1), touch the uploader's own record, reach an employee
outside the uploader's department scope, or reuse a national ID already on someone else.
Those rows are error rows, re-checked at apply.
"""
import hashlib
import json
import time
from datetime import timedelta
from decimal import Decimal

from app import tabular
from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm.dbx import bulk_insert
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
    "allowances": ("allowance", "monthly allowances", "البدلات", "بدلات", "ödenekler"),
    "bank_code": ("bank", "bank name", "البنك", "banka"),
    "bank_account": ("account", "account no", "account number", "iban", "رقم الحساب", "الحساب البنكي", "hesap no"),
    "contract_start": ("contract from", "contract start date", "بداية العقد", "sözleşme başlangıcı"),
    "contract_end": ("contract to", "contract end date", "نهاية العقد", "sözleşme bitişi"),
    "leave_balance": ("opening leave balance", "annual leave balance", "رصيد الإجازات", "رصيد الاجازات", "izin bakiyesi"),
    "insurance_no": ("insurance number", "social insurance no", "social insurance number", "الرقم التأميني",
                     "الرقم التاميني", "sgk no"),
    "fingerprint_id": ("fingerprint", "fingerprint no", "رقم البصمة", "كود البصمة", "parmak izi no"),
    "disabled": ("disability", "ذوي الإعاقة", "من ذوي الإعاقة", "engelli"),
    "disability_cert": ("disability certificate", "رقم شهادة الإعاقة", "engelli raporu no"),
    "disability_expiry": ("disability certificate expiry", "انتهاء شهادة الإعاقة", "engelli raporu bitişi"),
}
ORG_COLS = {"department": ("hrm_departments", "dept_id"), "section": ("hrm_sections", "section_id"),
            "job": ("hrm_jobs", "job_id"), "grade": ("hrm_grades", "grade_id"),
            "location": ("hrm_locations", "location_id"), "cost_center": ("hrm_cost_centers", "cost_center_id")}
PLAIN = ("employee_name", "name_ar", "phone", "usoft_ref", "fingerprint_id")
SALARY = ("basic", "insurance_wage", "allowances")
BANK = ("bank_code", "bank_account")
SENSITIVE = BANK + ("national_id", "disabled", "disability_cert", "disability_expiry")   # hrm_sensitive_view
DIRECT = PLAIN + ("hire_date", "birth_date", "gender", "contract_type", "disabled", "disability_cert", "disability_expiry")
MAX_ROWS = 20000
SECOND = "hrm_payroll_approve"      # with hrm_pay_amounts_view: may be the second person of a pay batch
CHUNK = 25                          # first chunk; grows while the database is quick, shrinks when it is slow
APPLY_SECONDS = 40                  # well under the 120 s request limit
OPENING = "opening"                 # ref of the one opening leave balance entry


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
        for c in ("hire_date", "birth_date", "contract_start", "contract_end", "disability_expiry"):
            if raw.get(c) not in (None, ""):
                d[c] = S.iso(raw[c])
    except S.Err:
        return None, "hrm.core.imp.err_date"
    if raw.get("gender") not in (None, ""):
        d["gender"] = _gender(raw["gender"])
    if raw.get("contract_type") in S.CONTRACT_TYPES:
        d["contract_type"] = raw["contract_type"]
    if d.get("contract_start") or d.get("contract_end"):
        d.setdefault("contract_type", "fixed_term" if d.get("contract_end") else "indefinite")
        try:
            S.check_contract(d["contract_type"], d.get("contract_start") or "9999", d.get("contract_end"))
        except S.Err as e:
            return None, e.code
    if raw.get("disabled") not in (None, ""):
        d["disabled"] = 1 if _h(raw["disabled"]) in ("1", "yes", "y", "true", "نعم", "evet") else 0
    for c in ("disability_cert", "insurance_no"):
        if raw.get(c) not in (None, ""):
            d[c] = str(raw[c]).strip()[:40]
    acct = pii.clean(raw.get("bank_account"))
    if acct:
        if not acct.isalnum():
            return None, "hrm.core.err.bank"
        d["bank_account"] = acct
        d["bank_code"] = str(raw.get("bank_code") or "").strip()[:20] or None
    if raw.get("leave_balance") not in (None, ""):
        v = S.dec(raw["leave_balance"])
        if v is None or not 0 <= v <= 366:
            return None, "hrm.core.imp.err_leave"
        d["leave_balance"] = str(k.days(v))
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


class Live:
    """The live master as one import request sees it: everything a row is compared with, read once.
    Rows already taken from this file are added, so two rows can never claim the same ID or name."""

    def __init__(self, conn, user, salary_from):
        self.first_pay = False              # stage() of a pay batch: see row_error
        self.me = S.my_employee_id(user, conn)
        self.emps = {r["employee_code"]: dict(r) for r in conn.execute("SELECT * FROM prob_employees").fetchall()}
        by_id = {e["id"]: e for e in self.emps.values()}
        self.manager_of = lambda i: (by_id.get(i) or {}).get("manager_employee_id")
        # who may touch whom: HR by its scope; the second person of a pay batch by the department scope
        sql, args = S.scope_sql(user, "e")[:2] if S.can_edit(user) else S.dept_scope_sql(user, "e")
        self.scope = None if sql == "1=1" else {r["id"] for r in conn.execute(
            f"SELECT e.id FROM prob_employees e WHERE {sql}", args).fetchall()}
        self.nid = {e["national_id_hash"]: c for c, e in self.emps.items() if e.get("national_id_hash")}
        self.finger = {e["fingerprint_id"]: c for c, e in self.emps.items()
                       if e.get("fingerprint_id") and S.status_of(e) != "exited"}
        self.min_age = S.min_age(conn)
        self.org = {}
        for table, _ in ORG_COLS.values():
            keyed = table in ("hrm_departments", "hrm_sections")
            m = self.org[table] = {}
            for r in conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall():
                for name in (_norm(r["name_en"]), r["source_key"] if keyed else None):
                    if name:
                        m.setdefault((r["department_id"] if table == "hrm_sections" else None, name), r["id"])
        self.salary = {}
        for eid, rows in k.salary_rows(conn, salary_from, salary_from).items():
            self.salary[eid] = {r["component"]: k.money(r["amount"]) for r in rows}
        self.bank = {r["employee_id"]: r["account_enc"] for r in conn.execute(
            "SELECT employee_id, account_enc FROM hrm_bank_accounts WHERE valid_to IS NULL ORDER BY id").fetchall()}
        self.si = {r["employee_id"]: dict(r) for r in conn.execute(
            "SELECT id, employee_id, number FROM hrm_statutory_registrations WHERE kind='si' AND cancelled_on IS NULL").fetchall()}
        self.contract = {r["employee_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM hrm_contracts ORDER BY employee_id, seq, id").fetchall()}
        # the yearly accrual posts a whole entitlement: a balance loaded before it would be doubled, so an
        # opening balance is read only for people who already have this year's accrual, and once
        self.accrued = {r["employee_id"] for r in conn.execute(
            "SELECT DISTINCT employee_id FROM hrm_leave_ledger WHERE leave_type='annual' AND entry_kind='accrual' AND year=?",
            (int(salary_from[:4]),)).fetchall()}
        self.opened = {r["employee_id"] for r in conn.execute(
            "SELECT employee_id FROM hrm_leave_ledger WHERE leave_type='annual' AND ref=?", (OPENING,)).fetchall()}

    def org_id(self, table, name, dept_id=None):
        return self.org[table].get((dept_id if table == "hrm_sections" else None, _norm(name)))

    def org_make(self, conn, table, name, dept_id=None):
        rid = self.org_id(table, name, dept_id)
        if rid:
            return rid
        now = utcnow()
        cols, vals = ["name_en", "active", "created_at", "updated_at"], [" ".join(name.split()), 1, now, now]
        if table in ("hrm_departments", "hrm_sections"):
            cols.append("source_key")
            vals.append(_norm(name))
        if table == "hrm_sections":
            cols.append("department_id")
            vals.append(dept_id)
        rid = conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals).lastrowid
        self.org[table][(dept_id if table == "hrm_sections" else None, _norm(name))] = rid
        return rid


def diff(live, d):
    """(action, changes {col: (old, new)}, employee row or None). Org names that do not exist yet
    show as new names (created at apply)."""
    emp = live.emps.get(d["employee_code"])
    eid = (emp or {}).get("id")
    ch = {}

    def cmp(col, new):
        old = (emp or {}).get(col)
        if new is not None and str(new) != str(old if old is not None else ""):
            ch[col] = (old, new)

    nid_new = d.get("national_id") and pii.keyed_hash(d["national_id"]) != (emp or {}).get("national_id_hash")
    if nid_new and not d.get("birth_date") and not (emp or {}).get("birth_date"):
        d["birth_date"] = pii.nid_birth(d["national_id"]) or None        # the ID says it; shown on the preview
    for c in DIRECT:
        if c == "disabled" and not d.get(c) and not (emp or {}).get(c):
            continue
        cmp(c, d.get(c))
    if any(c.startswith("disab") for c in ch):        # health data: the preview says only that it changes
        ch = {c: v for c, v in ch.items() if not c.startswith("disab")}
        ch["disability"] = (None, "•••")
    dept_id = None
    for c, (table, col) in ORG_COLS.items():
        if not d.get(c):
            continue
        parent = dept_id if c == "section" else None
        if c == "section" and dept_id is None and emp:
            parent = emp.get("dept_id")
        rid = live.org_id(table, d[c], parent)
        if c == "department":
            dept_id = rid
        if rid is None:
            ch[col] = ((emp or {}).get(col), "new:" + d[c])
        else:
            cmp(col, rid)
    if nid_new:
        ch["national_id"] = ("•" if (emp or {}).get("national_id_hash") else None, "•" * 10 + d["national_id"][-4:])
    if d.get("manager_code"):
        mid = (live.emps.get(d["manager_code"]) or {}).get("id") or "code:" + d["manager_code"]
        if not emp or str(emp.get("manager_employee_id")) != str(mid):
            ch["manager_employee_id"] = ((emp or {}).get("manager_employee_id"), mid)
    if d.get("status"):
        cur_st = S.status_of(emp) if emp else None
        if cur_st != d["status"]:
            ch["employment_status"] = (cur_st, d["status"])
    have = live.salary.get(eid, {})
    for c in SALARY:
        if d.get(c) and have.get(c) != k.money(d[c]):
            ch["salary:" + c] = ("***" if c in have else None, "***")
    if d.get("bank_account"):
        old = pii.dec(live.bank.get(eid)) or ""
        if old != d["bank_account"]:
            ch["bank_account"] = ("••" + old[-4:] if old else None, "••" + d["bank_account"][-4:])
    if d.get("insurance_no") and (live.si.get(eid) or {}).get("number") != d["insurance_no"]:
        ch["insurance_no"] = ((live.si.get(eid) or {}).get("number"), d["insurance_no"])
    if d.get("contract_start"):
        p = live.contract.get(eid)
        old = (p["start_date"], p["end_date"] or None, p["contract_type"]) if p else None
        new = (d["contract_start"], d.get("contract_end"), d["contract_type"])
        if old != new:
            ch["contract"] = (" ".join(x or "∞" for x in old) if old else None, " ".join(x or "∞" for x in new))
    if d.get("leave_balance") and eid in live.accrued and eid not in live.opened:
        ch["leave_balance"] = (None, d["leave_balance"])
    return ("create" if not emp else "update" if ch else "unchanged"), ch, emp


def row_error(live, d, ch, emp):
    """The lifecycle / scope rules an import row must not break (see the module doc)."""
    if emp and live.me and emp["id"] == live.me and not (
            # the uploader's own FIRST salary may be proposed: somebody else applies a pay batch, and with one
            # HR manager nobody else could load it. Anything else about oneself stays refused.
            live.first_pay and ch and all(c.startswith("salary:") for c in ch) and not live.salary.get(emp["id"])):
        return "hrm.core.imp.err_self"
    if emp and live.scope is not None and emp["id"] not in live.scope:
        return "hrm.core.imp.err_scope"
    if emp and S.status_of(emp) == "exited" and ch:
        return "hrm.core.imp.err_exited"          # a former employee comes back through Rehire on the file
    if emp and "employment_status" in ch:
        return "hrm.core.imp.err_use_exit" if d["status"] == "exited" else "hrm.core.imp.err_status_change"
    if not emp and d.get("status") == "exited":
        return "hrm.core.imp.err_use_exit"
    if d.get("national_id"):
        other = live.nid.get(pii.keyed_hash(d["national_id"]))
        if other and other != d["employee_code"]:
            return "hrm.core.err.nid_former" if S.status_of(live.emps.get(other) or {}) == "exited" else "hrm.core.err.nid_duplicate"
    if d.get("fingerprint_id") and live.finger.get(d["fingerprint_id"], d["employee_code"]) != d["employee_code"]:
        return "hrm.core.err.it_duplicate"
    if "national_id" in ch or "birth_date" in ch:       # an old mismatch that this row does not touch stays editable
        said = pii.nid_birth(d.get("national_id") or pii.dec((emp or {}).get("national_id_enc")))
        birth = d.get("birth_date") or (emp or {}).get("birth_date")
        if said == "" and "national_id" in ch:
            return "hrm.core.err.nid_date"
        if said and birth and birth[:10] != said:
            return "hrm.core.err.nid_birth"
    if "birth_date" in ch or "hire_date" in ch:
        if S.under_age(d.get("birth_date") or (emp or {}).get("birth_date"), d.get("hire_date") or (emp or {}).get("hire_date"),
                       live.min_age):
            return "hrm.core.err.under_age"
    if d.get("manager_code") == d["employee_code"]:
        return "hrm.core.err.own_manager"
    mid = ch.get("manager_employee_id", (None, None))[1]
    if emp and isinstance(mid, int) and S.manager_loop(live.manager_of, emp["id"], mid):
        return "hrm.core.err.manager_loop"
    prev = "contract" in ch and live.contract.get((emp or {}).get("id"))
    if prev and d["contract_start"] < prev["start_date"]:
        return "hrm.core.err.contract_before_prev"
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
    try:
        salary_from = S.iso(salary_from) or S.today().isoformat()
    except S.Err:
        return None, "hrm.core.err.date"
    conn = get_db()
    try:
        # what the file carries and this import does not read: shown on the preview, with the reason
        ignored = [[str(c)[:60], "unknown"] for j, c in enumerate(rows[hi]) if str(c or "").strip() and j not in cols]
        for j, f in list(cols.items()):
            why = ("no_pay" if f in SALARY and not user_has_permission(user, "hrm_pay_amounts_view") else
                   "no_sensitive" if f in SENSITIVE and not user_has_permission(user, "hrm_sensitive_view") else None)
            if why:
                ignored.append([str(rows[hi][j])[:60], why])
                del cols[j]
        fields = set(cols.values())
        with_salary, with_bank = bool(set(SALARY) & fields), "bank_account" in fields
        live = Live(conn, user, salary_from)
        live.first_pay = with_salary
        bid = conn.execute("INSERT INTO hrm_import_batches (file_name, checksum, status, salary_from, with_salary, with_bank, "
                           "ignored_json, created_by, created_at) VALUES (?,?, 'staged', ?,?,?,?,?,?)",
                           ((getattr(upload, "filename", "") or "import")[:120], hashlib.sha256(raw).hexdigest(), salary_from,
                            int(with_salary), int(with_bank), json.dumps(ignored), user.get("username"), utcnow())).lastrowid
        counts = {"create": 0, "update": 0, "unchanged": 0, "error": 0}
        seen, seen_nid, out, early = set(), set(), [], False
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
                act, ch, emp = diff(live, d)
                early = early or bool(d.get("leave_balance") and (emp or {}).get("id") not in live.accrued)
                err = row_error(live, d, ch, emp)
                if not err and act == "create" and not d.get("employee_name"):
                    err = "hrm.core.imp.err_name"
                if err:
                    act, ch = "error", {}
                elif d.get("fingerprint_id"):
                    live.finger[d["fingerprint_id"]] = d["employee_code"]
            counts[act] += 1
            stored = dict(d or {})
            for c in ("national_id", "bank_account"):
                if stored.get(c):
                    stored[c + "_enc"] = pii.enc(stored[c])             # never kept in clear
                stored.pop(c, None)
            if act == "error":
                stored = {}
            out.append((bid, n, (d or {}).get("employee_code") or str(mapped.get("employee_code") or "")[:40], act,
                        json.dumps(stored), json.dumps({c: [str(x) if x is not None else None, str(y)]
                                                        for c, (x, y) in ch.items()}), err))
        bulk_insert(conn, "hrm_import_rows", ("batch_id", "row_no", "employee_code", "action", "data_json", "diff_json", "error"), out)
        if early:
            ignored.append(["leave_balance", "accrual_first"])
        conn.execute("UPDATE hrm_import_batches SET total=?, creates=?, updates=?, unchanged=?, errors=?, ignored_json=? WHERE id=?",
                     (sum(counts.values()), counts["create"], counts["update"], counts["unchanged"],
                      counts["error"], json.dumps(ignored), bid))
        S.audit(conn, user, "hrm_import_stage", f"batch {bid}: {counts}")
        if with_salary or with_bank:
            from .confirm import bell_money
            bell_money(conn, "Pay import to confirm", f"Import {bid} carries pay data and waits for a second person",
                       f"hrm:import:{bid}", exclude=(user.get("username"),))
        conn.commit()
        return bid, None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _money(b):
    return bool(b["with_salary"] or b["with_bank"])


def _second(user):
    return user_has_permission(user, "hrm_pay_amounts_view") and (S.can_edit(user) or user_has_permission(user, SECOND))


def may_apply(user, b):
    """None when `user` may apply this batch, else why not."""
    if not _money(b):
        return None if S.can_edit(user) else "hrm.core.err.forbidden"
    if not _second(user):
        return "hrm.core.err.forbidden"
    return "hrm.core.imp.err_four_eyes" if b["created_by"] == user.get("username") else None


def second_people(b):
    """Names of the people who can apply a pay batch: anyone allowed but its uploader."""
    conn = get_db()
    try:
        return [r["full_name"] or r["username"] for r in conn.execute(
            "SELECT * FROM users WHERE is_active=1 ORDER BY full_name, username").fetchall()
            if r["username"] != b["created_by"] and _second(dict(r))]
    finally:
        conn.close()


def batch(bid, user=None):
    """(batch, rows) of the preview. The amounts themselves only for a pay-amounts holder."""
    conn = get_db()
    try:
        b = conn.execute("SELECT * FROM hrm_import_batches WHERE id=?", (bid,)).fetchone()
        if not b or (user and not S.can_edit(user) and not (_money(b) and _second(user))):
            return None, []            # payroll sees the pay batches only
        rows = []
        for r in conn.execute(
                "SELECT id, row_no, employee_code, action, diff_json, data_json, error, done FROM hrm_import_rows WHERE batch_id=? "
                "ORDER BY CASE action WHEN 'error' THEN 0 WHEN 'create' THEN 1 WHEN 'update' THEN 2 ELSE 3 END, row_no "
                "LIMIT 2000", (bid,)).fetchall():
            r = dict(r, diff=json.loads(r["diff_json"] or "{}"))
            d = json.loads(r.pop("data_json") or "{}")
            if user and user_has_permission(user, "hrm_pay_amounts_view"):
                for c in SALARY:
                    if "salary:" + c in r["diff"] and d.get(c):
                        r["diff"]["salary:" + c][1] = d[c]
            rows.append(r)
        done = conn.execute("SELECT COUNT(*) AS n FROM hrm_import_rows WHERE batch_id=? AND done=1", (bid,)).fetchone()["n"]
        return dict(b, ignored=json.loads(b["ignored_json"] or "[]"), done_rows=done), rows
    finally:
        conn.close()


def batches(user):
    conn = get_db()
    try:
        only = "" if S.can_edit(user) else "WHERE with_salary=1 OR with_bank=1 "
        return [dict(r) for r in conn.execute(f"SELECT * FROM hrm_import_batches {only}ORDER BY id DESC LIMIT 20")]
    finally:
        conn.close()


def _master_values(conn, live, d, emp):
    vals = {c: d[c] for c in DIRECT if d.get(c) is not None}
    dept_id = emp.get("dept_id") if emp else None
    for c, (table, col) in ORG_COLS.items():
        if d.get(c):
            vals[col] = live.org_make(conn, table, d[c], dept_id if c == "section" else None)
            if c == "department":
                dept_id = vals[col]
                vals["department"] = d[c]
            elif c == "section":
                vals["section"] = d[c]
            elif c == "job":
                vals["designation"] = d[c]
    if d.get("national_id"):
        vals["national_id_enc"], vals["national_id_hash"] = pii.enc(d["national_id"]), pii.keyed_hash(d["national_id"])
    if d.get("hire_date"):
        vals["joining_date"] = d["hire_date"]
    m = live.emps.get(d.get("manager_code"))
    if m and (not emp or m["id"] != emp["id"]):
        vals["manager_employee_id"] = m["id"]
    return vals


_NEW = DIRECT + ("employee_code", "department", "section", "designation", "joining_date", "national_id_enc", "national_id_hash",
                 "employment_status", "active", "file_status", "is_deleted", "created_at", "updated_at", "source_file") + S.ORG_FK


def _write_chunk(conn, live, todo, b, user):
    """Write one chunk of (d, emp, changes): the new employees in bulk, the existing ones row by row."""
    now, today, by, src = utcnow(), S.today().isoformat(), user.get("username"), f"import:{b['id']}"
    new, touched = [], []
    for d, emp, ch in todo:
        vals = _master_values(conn, live, d, emp)
        if emp is None:
            vals.update(employee_code=d["employee_code"], employment_status="active", active=1, file_status="activated",
                        is_deleted=0, created_at=now, updated_at=now, source_file=f"hrm_import:{b['id']}")
            vals["disabled"] = vals.get("disabled") or 0
            new.append((d, vals, ch))
            continue
        moved = any(vals.get(c) is not None and vals.get(c) != emp.get(c) for c in S.ORG_FK)
        S.move_start(conn, emp, vals)
        change = S._changes_text(conn, dict(emp), {c: v for c, v in vals.items() if c not in S.ORG_FK})
        if vals:
            conn.execute(f"UPDATE prob_employees SET {', '.join(c + '=?' for c in vals)}, updated_at=? WHERE id=?",
                         list(vals.values()) + [now, emp["id"]])
        emp.update(vals)
        if moved:
            S.write_assignment(conn, emp["id"], emp, S.today(), "usoft_import", user)
        S.audit(conn, user, "hrm_import_update", f"{emp['employee_code']} (batch {b['id']}): {change or ', '.join(ch)}")
        touched.append((d, emp, ch))
    if new:
        ids = {r["employee_code"]: r["id"] for r in bulk_insert(
            conn, "prob_employees", _NEW, [[v.get(c) for c in _NEW] for _, v, _ in new], "RETURNING id, employee_code")}
        asg = S.ORG_FK
        events, places = [], []
        for d, v, ch in new:
            v["id"] = ids[d["employee_code"]]
            live.emps[d["employee_code"]] = v
            hired = d.get("hire_date") or today
            events.append((v["id"], "hired", hired, src, by, now))
            places.append([v["id"]] + [v.get(c) for c in asg] + [hired, "import", by, now])
            touched.append((d, v, ch))
        bulk_insert(conn, "hrm_employee_events", ("employee_id", "kind", "effective_date", "ref", "created_by", "created_at"), events)
        bulk_insert(conn, "hrm_assignments", ("employee_id",) + asg + ("valid_from", "reason", "created_by", "created_at"), places)
        S.ensure_docs(conn, list(ids.values()))
    made = {v["id"] for _, v, _ in new}
    pay, banks, regs, deals = [], [], [], []
    for d, emp, ch in touched:
        eid = emp["id"]
        for c in SALARY:
            if "salary:" + c in ch:
                if eid in made:
                    pay.append((eid, c, str(k.money(d[c])), "EGP", b["salary_from"], src, by, now))
                else:
                    k.set_salary(conn, eid, c, d[c], b["salary_from"], source=src, by=by)
        if "bank_account" in ch:
            row = {"channel": "bank", "bank_code": d.get("bank_code"), "account_enc": pii.enc(d["bank_account"]),
                   "account_last4": d["bank_account"][-4:], "created_by": b["created_by"]}
            if eid in made:
                banks.append((eid, "bank", row["bank_code"], row["account_enc"], row["account_last4"], d.get("hire_date") or today,
                              row["created_by"], now))
            else:
                from . import confirm
                confirm.write_bank(conn, eid, row, today, user)
                S.audit(conn, user, "hrm_bank_confirm", f"{emp['employee_code']}: {ch['bank_account'][0] or '-'} -> "
                                                        f"{ch['bank_account'][1]}, {src} by {b['created_by']}")
                confirm._tell(conn, eid, "Your payment account was changed", f"Your pay goes to bank {ch['bank_account'][1]} from "
                              f"{today}. Tell HR if you did not ask for this.", f"hrm:bankimp:{b['id']}:{eid}")
        if "insurance_no" in ch:
            if eid in live.si:
                conn.execute("UPDATE hrm_statutory_registrations SET number=?, updated_at=? WHERE id=?",
                             (d["insurance_no"], now, live.si[eid]["id"]))
            else:
                regs.append((eid, "si", d["insurance_no"], src, by, now, now))
        if "contract" in ch:
            p, end = live.contract.get(eid), d.get("contract_end")
            st = "expired" if end and end < today else "active"
            if p and p["start_date"] == d["contract_start"]:
                conn.execute("UPDATE hrm_contracts SET contract_type=?, end_date=?, status=?, updated_at=? WHERE id=?",
                             (d["contract_type"], end, st, now, p["id"]))
            else:
                if p and p["status"] == "active":
                    conn.execute("UPDATE hrm_contracts SET status='superseded', updated_at=? WHERE id=?", (now, p["id"]))
                seq = (p["seq"] + 1) if p else 1
                deals.append((eid, f"CT-{emp['employee_code']}-{seq}", d["contract_type"], d["contract_start"], end, st, seq,
                              p["id"] if p else None, src, by, now, now))
        if "leave_balance" in ch:
            from app.hrm.time import ledger
            delta = Decimal(d["leave_balance"]) - k.leave_balance(conn, eid, "annual", b["salary_from"])
            ledger.entry(conn, eid, "annual", "adjust", delta, b["salary_from"], OPENING, by)
            live.opened.add(eid)
    bulk_insert(conn, "hrm_salaries", ("employee_id", "component", "amount", "currency", "valid_from", "source", "created_by",
                                       "created_at"), pay)
    bulk_insert(conn, "hrm_bank_accounts", ("employee_id", "channel", "bank_code", "account_enc", "account_last4", "valid_from",
                                            "created_by", "created_at"), banks)
    bulk_insert(conn, "hrm_statutory_registrations", ("employee_id", "kind", "number", "note", "created_by", "created_at",
                                                      "updated_at"), regs)
    bulk_insert(conn, "hrm_contracts", ("employee_id", "contract_no", "contract_type", "start_date", "end_date", "status", "seq",
                                        "prev_id", "note", "created_by", "created_at", "updated_at"), deals)


def _late_managers(conn, bid, user):
    """Managers who stood further down the file than their people: one UPDATE per manager."""
    emps = {r["employee_code"]: dict(r) for r in conn.execute(
        "SELECT id, employee_code, manager_employee_id FROM prob_employees").fetchall()}
    boss = {e["id"]: e["manager_employee_id"] for e in emps.values()}
    team = {}
    for r in conn.execute("SELECT data_json FROM hrm_import_rows WHERE batch_id=? AND done=1 AND action IN ('create','update')",
                          (bid,)).fetchall():
        d = json.loads(r["data_json"])
        e, m = emps.get(d.get("employee_code")), emps.get(d.get("manager_code"))
        if e and m and boss[e["id"]] != m["id"] and not S.manager_loop(boss.get, e["id"], m["id"]):
            boss[e["id"]] = m["id"]
            team.setdefault(m["id"], []).append(e["id"])
    for mid, ids in team.items():
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            ph = ",".join("?" * len(part))
            conn.execute(f"UPDATE prob_employees SET manager_employee_id=? WHERE id IN ({ph})", [mid] + part)
            conn.execute(f"UPDATE hrm_assignments SET manager_employee_id=? WHERE valid_to IS NULL AND employee_id IN ({ph})",
                         [mid] + part)


def apply(bid, user, seconds=APPLY_SECONDS):
    """Apply a staged batch, or carry on with one that ran out of time. Returns (summary dict, error);
    summary['left'] = rows still to do (call again)."""
    t0 = time.monotonic()
    conn = get_db()
    held = False
    try:
        b = conn.execute("SELECT * FROM hrm_import_batches WHERE id=?", (bid,)).fetchone()
        if not b:
            return None, "hrm.core.err.forbidden" if not S.can_edit(user) else "hrm.core.err.not_found"
        b = dict(b)
        why = may_apply(user, b)
        if why:
            return None, why
        if b["status"] not in ("staged", "applying"):
            return None, "hrm.core.imp.err_done"
        from datetime import datetime
        now = datetime.fromisoformat(utcnow())
        # one request at a time works on a batch; a request that died frees it after three minutes
        held = bool(conn.execute(
            "UPDATE hrm_import_batches SET status='applying', applied_by=?, lease_until=? WHERE id=? AND status IN ('staged','applying') "
            "AND (lease_until IS NULL OR lease_until<?)",
            (user.get("username"), (now + timedelta(minutes=3)).isoformat(), bid, now.isoformat())).rowcount)
        conn.commit()
        if not held:
            return None, "hrm.core.imp.err_busy"
        done = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0, "left": 0}
        live, size = Live(conn, user, b["salary_from"]), CHUNK
        while True:
            t1 = time.monotonic()
            rows = conn.execute("SELECT id, data_json FROM hrm_import_rows WHERE batch_id=? AND action<>'error' AND "
                                f"COALESCE(done,0)=0 ORDER BY row_no LIMIT {size}", (bid,)).fetchall()
            if not rows:
                break
            if time.monotonic() - t0 > seconds:
                done["left"] = conn.execute("SELECT COUNT(*) AS n FROM hrm_import_rows WHERE batch_id=? AND action<>'error' AND "
                                            "COALESCE(done,0)=0", (bid,)).fetchone()["n"]
                break
            todo = []
            for r in rows:
                d = json.loads(r["data_json"])
                for c in ("national_id", "bank_account"):
                    if d.get(c + "_enc"):
                        d[c] = pii.dec(d.pop(c + "_enc"))
                act, ch, emp = diff(live, d)               # recomputed: idempotent
                if row_error(live, d, ch, emp):            # the live master changed since staging
                    done["skipped"] += 1
                elif act == "unchanged":
                    done["unchanged"] += 1
                else:
                    todo.append((d, emp, ch))
                    done["created" if emp is None else "updated"] += 1
            _write_chunk(conn, live, todo, b, user)
            conn.execute(f"UPDATE hrm_import_rows SET done=1 WHERE id IN ({','.join('?' * len(rows))})", [r["id"] for r in rows])
            conn.commit()
            size = min(size * 2, 400) if time.monotonic() - t1 < 4 else max(size // 2, 10)
        if not done["left"] and time.monotonic() - t0 > seconds:
            done["left"] = 1             # only the closing step is left: it gets its own request
        if not done["left"]:
            _late_managers(conn, bid, user)
            conn.execute("UPDATE hrm_import_batches SET status='applied', applied_at=? WHERE id=?", (utcnow(), bid))
            conn.execute("UPDATE hrm_import_rows SET data_json='{}' WHERE batch_id=?", (bid,))  # no staged PII kept
        S.audit(conn, user, "hrm_import_apply", f"batch {bid}: {done}")
        conn.commit()
        return done, None
    except Exception:
        conn.rollback()
        raise
    finally:
        if held:
            conn.execute("UPDATE hrm_import_batches SET lease_until=NULL WHERE id=?", (bid,))
            conn.commit()
        conn.close()


def discard(bid, user):
    if not S.can_edit(user):
        return "hrm.core.err.forbidden"
    conn = get_db()
    try:
        n = conn.execute("UPDATE hrm_import_batches SET status='discarded' WHERE id=? AND status='staged'",
                         (bid,)).rowcount
        if n:
            conn.execute("UPDATE hrm_import_rows SET data_json='{}' WHERE batch_id=?", (bid,))
        conn.commit()
        return None if n else "hrm.core.imp.err_done"
    finally:
        conn.close()


TEMPLATE_HEAD = ["employee_code", "employee_name", "name_ar", "department", "section", "job", "grade",
                 "location", "hire_date", "birth_date", "gender", "national_id", "phone", "manager_code",
                 "status", "contract_type", "contract_start", "contract_end", "insurance_no", "fingerprint_id",
                 "bank_code", "bank_account", "leave_balance", "disabled", "disability_cert", "disability_expiry",
                 "usoft_ref", "basic", "allowances", "insurance_wage"]
