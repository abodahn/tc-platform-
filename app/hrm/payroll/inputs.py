"""Payroll input batches (Test FR-006..008, PD §5 steps 3-5): staging, validation,
checksum + idempotency key, control totals, maker-checker.

A file is one row per employee: an `employee_code` column plus any of the
constants.INPUT_CODES columns (wide, as the source sheets are kept). Every cell
becomes one hrm_pay_inputs row. Only APPROVED batches feed a calculation.
"""
import csv
import hashlib
import io
import json
from decimal import Decimal

from app.db import utcnow
from app.hrm import contracts as k
from app.hrm.dbx import bulk_insert
from app.hrm.payroll_engine import importing
from app.tabular import TableError, check_unzipped

from . import bell
from .constants import INPUT_CODES, INPUT_SOURCES
from .ledgers import after_cutoff

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20000


def read_upload(filename, data, titles=None):
    """[{header: value}] from a .csv or .xlsx upload, or raises ValueError(code). titles = a list that receives the headers as the
    sheet has them: a row keeps only the last of two columns with one header."""
    if not data:
        raise ValueError("empty_file")
    if len(data) > MAX_BYTES:
        raise ValueError("file_too_big")
    name = (filename or "").lower()
    if name.endswith(".csv"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("bad_file")
        sheet = csv.DictReader(io.StringIO(text))
        rows, heads = [dict(r) for r in sheet], sheet.fieldnames or []
    elif name.endswith(".xlsx"):
        import openpyxl
        try:
            check_unzipped(data)
        except TableError:
            raise ValueError("file_too_big")
        try:                                        # read_only: the sheet itself is read in the loop, so a damaged one fails there
            ws = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False).worksheets[0]
            heads = [str(h).strip() if h is not None else "" for h in next(ws.iter_rows(values_only=True), ())]
            while heads and not heads[-1]:          # one stray format far to the right makes every row 16,000 cells wide
                heads.pop()
            rows = []
            for row in ws.iter_rows(min_row=2, max_col=len(heads) or 1, values_only=True):
                if all(c is None for c in row):
                    continue
                # a numeric cell arrives as float: str() keeps the value the sheet showed
                rows.append({h: (None if c is None else str(c)) for h, c in zip(heads, row)})
                if len(rows) > MAX_ROWS:
                    break
        except Exception:
            raise ValueError("bad_file")
        if not heads:
            raise ValueError("empty_file")
    else:
        raise ValueError("bad_type")
    if len(rows) > MAX_ROWS:
        raise ValueError("file_too_big")
    if titles is not None:
        titles += heads
    return rows


def template_csv():
    return "employee_code," + ",".join(INPUT_CODES) + "\r\n"


def stage(conn, period, source, filename, raw_rows, declared_total, user):
    """Validate and store a batch. Returns (batch_id, None) or (None, error).
    The batch is 'failed' when any row is rejected or the declared control total
    does not equal the sum of the amount columns."""
    if source not in INPUT_SOURCES:
        return None, "bad_source"
    p = conn.execute("SELECT status FROM hrm_pay_periods WHERE period=?", (period,)).fetchone()
    if not p:
        return None, "no_period"
    if p["status"] != "open":
        return None, "period_locked"
    if after_cutoff(conn, period):
        return None, "after_cutoff"
    if not raw_rows:
        return None, "empty_file"
    known = {importing._key(h) for h in raw_rows[0]}
    codes = [c for c in INPUT_CODES if importing._key(c) in known]
    if importing._key("employee_code") not in known or not codes:
        return None, "bad_columns"
    profile = importing.MappingProfile(source, {"employee_code": "employee_code", **{c: c for c in codes}},
                                       required=("employee_code",), numeric=tuple(codes))
    res = importing.process_batch(raw_rows, profile)
    idem = hashlib.sha256(f"{period}|{source}|{res.checksum}".encode()).hexdigest()
    old = conn.execute("SELECT id, status FROM hrm_pay_batches WHERE idempotency_key=?", (idem,)).fetchone()
    if old and old["status"] not in ("failed", "rejected", "void"):
        return None, "duplicate_batch"
    if old:       # it never paid anything: the corrected month may take the same file again
        conn.execute("UPDATE hrm_pay_batches SET idempotency_key=? WHERE id=?", (f"{idem}:{old['id']}", old["id"]))
    emp = {r["employee_code"]: r["id"] for r in conn.execute(
        "SELECT id, employee_code FROM prob_employees WHERE COALESCE(is_deleted,0)=0").fetchall()}
    rows, rejected, computed = [], len(res.rejected), Decimal("0")
    bad_rows = {i for i, _n, _e in res.rejected}
    for rno, norm, errs in res.rejected:
        msg = "; ".join(f"{e.code}: {e.message}" for e in errs)
        rows.append((rno, str(norm.get("employee_code") or ""), None, None, None, "error", msg[:300]))
    good_rows = [i for i in range(1, res.total_rows + 1) if i not in bad_rows]   # accepted keeps file order
    for rno, norm in zip(good_rows, res.accepted):
        code = str(norm["employee_code"]).strip()
        eid = emp.get(code)
        if not eid:
            rejected += 1
            rows.append((rno, code, None, None, None, "error", "VR-EMP: unknown employee code"))
            continue
        for c in codes:
            v = norm.get(c)
            if v is None:
                continue
            kind = INPUT_CODES[c][1]
            val = k.money(v) if kind == "amount" else k.days(v)
            if kind == "amount":
                computed += val
            rows.append((rno, code, eid, c, str(val), "ok", None))
    declared = None
    if str(declared_total or "").strip():
        try:
            declared = k.money(str(declared_total).strip())
        except Exception:
            return None, "bad_total"
    computed = k.money(computed)
    status = "failed" if rejected or (declared is not None and declared != computed) else "staged"
    ctl = dict(res.control_totals, rejected=rejected, accepted=res.total_rows - rejected,
               amount_total=str(computed))
    bid = conn.execute(
        "INSERT INTO hrm_pay_batches (period, source, filename, checksum, idempotency_key, row_count, accepted, "
        "rejected, control_totals_json, declared_total, computed_total, status, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (period, source, (filename or "")[:120], res.checksum, idem, res.total_rows, res.total_rows - rejected,
         rejected, json.dumps(ctl, default=str), None if declared is None else str(declared), str(computed),
         status, user["username"], utcnow())).lastrowid
    bulk_insert(conn, "hrm_pay_inputs", ("batch_id", "period", "row_no", "employee_code", "employee_id", "code",
                                         "value", "status", "error"), [(bid, period) + r for r in rows])
    if status == "staged":
        bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:batch:{bid}", "Payroll input batch to check",
                     f"{source} batch for {period} waiting for a checker", f"/hr/payroll/inputs/{bid}",
                     exclude=(user["username"],), also="hrm_pay_amounts_view")
    return bid, None


def decide(conn, batch_id, decision, reason, user):
    """Checker approves / rejects a staged batch; a maker never checks their own.
    'void' takes an approved batch out again while the period is still open."""
    b = conn.execute("SELECT * FROM hrm_pay_batches WHERE id=?", (batch_id,)).fetchone()
    if not b:
        return "not_found"
    p = conn.execute("SELECT status FROM hrm_pay_periods WHERE period=?", (b["period"],)).fetchone()
    if not p or p["status"] != "open":
        return "period_locked"
    if b["created_by"] == user["username"]:
        return "self_approval"
    reason = (reason or "").strip()
    if decision == "approve":
        if b["status"] != "staged":
            return "not_staged"
        money = [c for c, (_, kind) in INPUT_CODES.items() if kind == "amount"]
        mine = {bell.user_of_employee(conn, r["employee_id"]) for r in conn.execute(
            "SELECT DISTINCT i.employee_id FROM hrm_pay_inputs i JOIN prob_employees p ON p.id=i.employee_id "
            f"WHERE i.batch_id=? AND i.status='ok' AND p.user_id=? AND i.code IN ({','.join('?' * len(money))})",
            (batch_id, user["id"], *money)).fetchall()}
        if user["username"] in mine:
            return "self_approval"                 # the sheet pays the checker: a colleague checks it
        new = "approved"
    elif decision == "reject":
        if b["status"] not in ("staged", "failed"):
            return "not_staged"
        if not reason:
            return "reason_required"
        new = "rejected"
    elif decision == "void":
        if b["status"] != "approved":
            return "not_staged"
        if not reason:
            return "reason_required"
        new = "void"
    else:
        return "bad_decision"
    conn.execute("UPDATE hrm_pay_batches SET status=?, checked_by=?, checked_at=?, reason=? WHERE id=?",
                 (new, user["username"], utcnow(), reason[:300] or None, batch_id))
    return None


def approved_inputs(conn, period):
    """{employee_id: {code: Decimal}} summed over the period's approved batches."""
    out = {}
    for r in conn.execute("SELECT i.employee_id, i.code, i.value FROM hrm_pay_inputs i "
                          "JOIN hrm_pay_batches b ON b.id = i.batch_id "
                          "WHERE b.period=? AND b.status='approved' AND i.status='ok'", (period,)).fetchall():
        d = out.setdefault(r["employee_id"], {})
        d[r["code"]] = d.get(r["code"], Decimal("0")) + Decimal(r["value"])
    return out
