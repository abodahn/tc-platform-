"""Outputs of a LOCKED run: bank Excel + cash sheet, GL journal, register,
statutory files, payslip PDF. Every function rebuilds the kernel's PayrollRun
objects from the stored lines under the run's own rule snapshot, so all outputs
reconcile to the same component ledger (and to the run's SHA-256).

Destinations: bank details belong to the employee file (lane A): hrm_bank_accounts
(channel bank / nbe_card / cash, account_enc Fernet ciphertext, valid_from / valid_to)
and prob_employees.national_id_enc, both decrypted through lane A's app.hrm.core.pii.
They are copied into the run when it is locked and every file reads that copy: a change of
account after the lock never moves a salary. An employee without a readable, valid
destination is HELD (never dropped); without any destination row, pay_group 'cash' goes to
the cash sheet. The disbursement pays everyone else and stamps paid_at; a held amount stays
open until it is released with the details recorded since (one paid_at per payment file).

Every text cell of an export goes through the house formula-injection guard.
"""
import csv
import io
import json
import re
from decimal import Decimal

from app.hrm.payroll_engine import eta_export, finance, gl_export, params, statutory_reports, tax
from app.hrm.payroll_engine.calculator import ATTENDANCE_CODES, NON_TAXABLE_EARNINGS
from app.hrm.payroll_engine.ledger import Component, PayrollRun
from app.services.reports import _cell

from . import rules as R

ZERO = Decimal("0")
LOCKED = ("locked", "disbursed", "paid")
_ACCT = re.compile(r"^[A-Z0-9 -]{6,40}$")
_NID = re.compile(r"^\d{14}$")
STATUTORY = ("ETA_WHT_MONTHLY", "ETA_WHT_REMITTANCE", "NOSI_CONTRIB_SCHEDULE", "NOSI_EMPLOYER_CONTRIB", "ETA_109")


class NotLocked(PermissionError):
    pass


def mask(v, keep=4):
    v = str(v or "")
    return ("•" * max(0, len(v) - keep) + v[-keep:]) if v else ""


def _require(run):
    if run["status"] not in LOCKED:
        raise NotLocked(run["status"])


def kernel_runs(conn, run, traces=True):
    """{employee_code: PayrollRun} rebuilt from hrm_pay_lines (traces=False: amounts only, much faster)."""
    out, codes = {}, {}
    for e in conn.execute("SELECT employee_id, employee_code, fingerprint FROM hrm_pay_run_emps WHERE run_id=?",
                          (run["id"],)).fetchall():
        codes[e["employee_id"]] = e["employee_code"]
        out[e["employee_code"]] = PayrollRun(e["employee_code"], run["period"], run["version"], [],
                                             "platform", "platform", "210", e["fingerprint"] or "")
    cols = ("employee_id, code, label_ar, label_en, category, amount, rule_id, param_refs, status, blocked_by"
            + (", trace_json" if traces else ""))
    for ln in conn.execute(f"SELECT {cols} FROM hrm_pay_lines WHERE run_id=? ORDER BY id", (run["id"],)).fetchall():
        out[codes[ln["employee_id"]]].components.append(Component(
            ln["code"], ln["label_ar"], ln["label_en"], ln["category"], Decimal(ln["amount"]), ln["rule_id"] or "",
            "v1", tuple(p for p in (ln["param_refs"] or "").split(",") if p),
            json.loads(ln["trace_json"] or "{}") if traces else {}, ln["status"] or "OK", ln["blocked_by"]))
    return out


def _overlay(run):
    return params.overlay(R.overlay_from_snapshot(json.loads(run["rules_json"] or "{}")), reset=True)


def _dec(v):
    """Lane A's PII decryption: plain text, or None when it cannot be read (no key / lane A
    not installed). Imported at call time, so this lane works before the merge."""
    if not v:
        return ""
    try:
        from app.hrm.core import pii
    except ImportError:
        return None
    return pii.dec(v)


# the destination row valid on a day, newest first (two parameters: that day, twice)
_VALID = ("COALESCE(b.valid_from,'')<=? AND (b.valid_to IS NULL OR b.valid_to='' OR b.valid_to>=?)")
_NEWEST = "ORDER BY COALESCE(b.valid_from,'') DESC, b.id DESC LIMIT 1"


def _today():
    from app.timefmt import now_local
    return now_local().date().isoformat()


def with_destination(conn):
    """The employees who have a destination on file today."""
    d = _today()
    return {r["employee_id"] for r in conn.execute(
        f"SELECT DISTINCT b.employee_id FROM hrm_bank_accounts b WHERE {_VALID}", (d, d)).fetchall()}


def freeze_destinations(conn, run_id, emp_ids=None):
    """Copy today's destination of the run's employees into the run ('' = none on file). Never an
    employee already paid; `emp_ids` limits it to the held ones being released."""
    d = _today()
    col = lambda c: (f"(SELECT b.{c} FROM hrm_bank_accounts b WHERE b.employee_id=hrm_pay_run_emps.employee_id "  # noqa: E731
                     f"AND {_VALID} {_NEWEST})")
    sql = (f"UPDATE hrm_pay_run_emps SET pay_channel=COALESCE({col('channel')}, (SELECT CASE WHEN "
           "LOWER(COALESCE(p.pay_group,''))='cash' THEN 'cash' ELSE '' END FROM prob_employees p "
           f"WHERE p.id=hrm_pay_run_emps.employee_id), ''), pay_bank_code={col('bank_code')}, "
           f"pay_account_enc={col('account_enc')}, pay_nid_enc=(SELECT p.national_id_enc FROM prob_employees p "
           "WHERE p.id=hrm_pay_run_emps.employee_id) WHERE run_id=? AND paid_at IS NULL")
    for ids in ([None] if emp_ids is None else [emp_ids[i:i + 500] for i in range(0, len(emp_ids), 500)]):
        conn.execute(sql + (f" AND employee_id IN ({','.join('?' * len(ids))})" if ids else ""),
                     [d] * 6 + [run_id] + list(ids or ()))


def _destination_info(channel, bank_code, account_enc):
    """The finance.payment_file keys of one destination — validated, never guessed."""
    if channel == "cash":
        return {"payment_method": "cash"}
    if channel in ("bank", "nbe_card"):
        acct = (_dec(account_enc) or "").strip().upper()
        out = {"payment_method": "card" if channel == "nbe_card" else "bank", "account_no": acct,
               "bank_code": str(bank_code or ""), "bank_name": ""}
        if channel == "nbe_card" or _ACCT.match(acct):   # an NBE salary card routes on the national ID
            return out
        return {"payment_blocked": True, "payment_block_reason": "bank account unreadable or invalid"}
    return {"payment_blocked": True, "payment_block_reason": "no bank account on file"}


def employees_info(conn, run):
    """{employee_code: finance/statutory dict}. The destination is the copy made at lock; a run locked
    before that copy existed, and an amount still held after the disbursement, read today's details."""
    out, d, live = {}, _today(), {}
    done = run["status"] in ("disbursed", "paid")
    rows = [dict(r) for r in conn.execute(
        "SELECT p.*, x.inputs_json AS run_inputs, x.pay_channel, x.pay_bank_code, x.pay_account_enc, x.pay_nid_enc, "
        "x.paid_at FROM prob_employees p JOIN hrm_pay_run_emps x ON x.employee_id=p.id WHERE x.run_id=?",
        (run["id"],)).fetchall()]
    legacy_paid = done and all(e["pay_channel"] is None for e in rows)      # paid before paid_at existed
    if any(e["pay_channel"] is None or (done and not e["paid_at"]) for e in rows):
        for b in conn.execute("SELECT b.* FROM hrm_bank_accounts b JOIN hrm_pay_run_emps x ON x.employee_id=b.employee_id "
                              f"WHERE x.run_id=? AND {_VALID} ORDER BY COALESCE(b.valid_from,''), b.id",
                              (run["id"], d, d)).fetchall():
            live[b["employee_id"]] = b                    # the newest one is read last
    for e in rows:
        held = done and not e["paid_at"] and not legacy_paid
        frozen = e["pay_channel"] is not None and not held
        nid = (_dec((e.get("pay_nid_enc") if frozen else None) or e.get("national_id_enc")) or "").strip()
        info = {"name_ar": e.get("employee_name") or "", "name_en": e.get("employee_name") or "",
                "national_id": nid if _NID.match(nid) else "", "emp_id": e["id"], "paid_at": e["paid_at"],
                # what the run insured, not what the file says today
                "insurance_salary": (json.loads(e.get("run_inputs") or "{}").get("insurance_wage")
                                     or e.get("insurance_wage") or 0),
                "hiring_date": e.get("hire_date"), "insurance_no": ""}
        if frozen:
            info.update(_destination_info(e["pay_channel"], e["pay_bank_code"], e["pay_account_enc"]))
        else:
            b = live.get(e["id"])
            info.update(_destination_info(b["channel"], b["bank_code"], b["account_enc"]) if b else
                        _destination_info("cash" if (e.get("pay_group") or "").lower() == "cash" else "", None, None))
        if held:
            if not info.get("payment_blocked") and not (info["payment_method"] == "card" and not info["national_id"]):
                info["ready"] = True
                info["payment_block_reason"] = "payment details recorded since: release the payment"
            info["payment_blocked"] = True
        out[e["employee_code"]] = info
    return out


def payment(conn, run, batch=None):
    """finance.payment_file on the locked run + the reconciliation proof. `batch` = one paid_at stamp:
    only what that payment covered (the first one also lists what is still held)."""
    _require(run)
    info = employees_info(conn, run)
    with _overlay(run):
        runs = kernel_runs(conn, run, traces=False)
        if batch:
            runs = {c: r for c, r in runs.items() if info[c]["paid_at"] == batch
                    or (batch == run.get("disbursed_at") and not info[c]["paid_at"])}
        pf = finance.payment_file(runs, "Locked", employees=info)
        net = sum((r.net for r in runs.values() if r.net > 0), ZERO)
    for b in pf["blocked"]:
        b["name"], b["ready"] = info[b["employee_id"]]["name_ar"], bool(info[b["employee_id"]].get("ready"))
    pf["ready"] = sum(1 for b in pf["blocked"] if b["ready"])
    pf["batches"] = sorted({i["paid_at"] for i in info.values() if i["paid_at"]})
    pf["net_total"] = net
    pf["reconciled"] = pf["total"] + pf["cash_total"] + pf["blocked_total"] == net
    pf["held_ids"] = [info[b["employee_id"]]["emp_id"] for b in pf["blocked"]]
    return pf


def stamp_paid(conn, run_id, now, held_ids):
    """Everyone not yet paid gets this payment's stamp, except the ones held."""
    conn.execute("UPDATE hrm_pay_run_emps SET paid_at=? WHERE run_id=? AND paid_at IS NULL", (now, run_id))
    for i in range(0, len(held_ids), 500):
        ids = held_ids[i:i + 500]
        conn.execute(f"UPDATE hrm_pay_run_emps SET paid_at=NULL WHERE run_id=? AND paid_at=? AND employee_id IN "
                     f"({','.join('?' * len(ids))})", [run_id, now] + ids)


def bank_xlsx(pf, sensitive):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Payments"
    ws.append(["Emp_ID", "Name", "Channel", "Bank_Code", "Bank_Name", "Account_No", "National_ID",
               "Payee_Reference", "Amount"])
    m = (lambda v: v) if sensitive else mask
    for l in pf["lines"]:
        ws.append([_cell(l["employee_id"]), _cell(l["name"]), l["channel"], _cell(l["bank_code"]),
                   _cell(l["bank_name"]), m(l["account"]), m(l["national_id"]), m(l["payee_ref"]),
                   Decimal(l["amount"])])
    ws.append(["TOTAL", "", "", "", "", "", "", "", pf["total"]])
    ws2 = wb.create_sheet("Cash")
    ws2.append(["Emp_ID", "Name", "Amount", "Signature"])
    for c in pf["cash"]:
        ws2.append([_cell(c["employee_id"]), _cell(c["name"]), Decimal(c["amount"]), ""])
    ws2.append(["TOTAL", "", pf["cash_total"], ""])
    ws3 = wb.create_sheet("Held")
    ws3.append(["Emp_ID", "Amount", "Reason"])
    for b in pf["blocked"]:
        ws3.append([_cell(b["employee_id"]), Decimal(b["amount"]), b["reason"]])
    ws3.append(["TOTAL", pf["blocked_total"], ""])
    ws4 = wb.create_sheet("Control")
    for row in (("Bank total", pf["total"]), ("Cash total", pf["cash_total"]), ("Held total", pf["blocked_total"]),
                ("Net pay total", pf["net_total"]), ("Reconciled", "YES" if pf["reconciled"] else "NO")):
        ws4.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _cost_centers(conn, run):
    out = {}
    for r in conn.execute("SELECT p.employee_code, c.code FROM prob_employees p "
                          "JOIN hrm_pay_run_emps x ON x.employee_id=p.id "
                          "LEFT JOIN hrm_cost_centers c ON c.id = p.cost_center_id WHERE x.run_id=?",
                          (run["id"],)).fetchall():
        out[r["employee_code"]] = r["code"] or ""
    return out


def gl(conn, run):
    """(journal lines, trial balance, net payable, net total)."""
    _require(run)
    cc = _cost_centers(conn, run)
    with _overlay(run):
        runs = kernel_runs(conn, run)
        entries = gl_export.journal_entries(runs, cost_center_of=lambda code: cc.get(code, ""))
        tb = gl_export.trial_balance(entries)
        payable = gl_export.net_payable_total(entries, period=run["period"])
        net = sum((r.net for r in runs.values()), ZERO)
    return entries, tb, payable, net


def gl_csv(entries):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["account", "account_name", "debit", "credit", "cost_center", "employee_id", "component", "memo"])
    for e in entries:
        d = e.as_dict()
        w.writerow([_cell(d[c]) for c in ("account", "account_name", "debit", "credit", "cost_center",
                                          "employee_id", "component", "memo")])
    return out.getvalue()


def register_csv(conn, run):
    _require(run)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["employee_code", "employee_name", "code", "label_en", "category", "amount", "counts_to_net",
                "rule_id", "blocked_by"])
    for r in conn.execute("SELECT x.employee_code, p.employee_name, l.* FROM hrm_pay_lines l "
                          "JOIN hrm_pay_run_emps x ON x.run_id=l.run_id AND x.employee_id=l.employee_id "
                          "JOIN prob_employees p ON p.id=l.employee_id WHERE l.run_id=? "
                          "ORDER BY x.employee_code, l.id", (run["id"],)).fetchall():
        w.writerow([_cell(r["employee_code"]), _cell(r["employee_name"]), _cell(r["code"]), _cell(r["label_en"]),
                    r["category"], Decimal(r["amount"]), r["counts_to_net"], _cell(r["rule_id"]),
                    _cell(r["blocked_by"] or "")])
    return out.getvalue()


def _eta_rows(conn, run, emps, runs):
    """ETA 109-column rows; the year-to-date history comes from this year's earlier
    locked runs on the platform (a first platform month has no history)."""
    year = run["period"][:4]
    prior_runs = [dict(r) for r in conn.execute(
        "SELECT * FROM hrm_pay_runs WHERE status IN ('locked','disbursed','paid') AND period LIKE ? "
        "AND period < ? ORDER BY period", (year + "-%", run["period"])).fetchall()]
    hist = {}
    for pr in prior_runs:
        for r in conn.execute("SELECT x.employee_code, l.code, l.amount, l.taxable FROM hrm_pay_lines l "
                              "JOIN hrm_pay_run_emps x ON x.run_id=l.run_id AND x.employee_id=l.employee_id "
                              "WHERE l.run_id=? AND l.counts_to_net=1", (pr["id"],)).fetchall():
            h = hist.setdefault(r["employee_code"], {"taxable": ZERO, "si": ZERO, "prior": ZERO, "months": set()})
            h["months"].add(pr["period"])
            if r["taxable"]:
                h["taxable"] += Decimal(r["amount"])
            if r["code"] in ATTENDANCE_CODES:         # the kernel's withholding base nets these off
                h["taxable"] -= Decimal(r["amount"])
            if r["code"] == "EMP_SI":
                h["si"] += Decimal(r["amount"])
            if r["code"] == "INCOME_TAX":
                h["prior"] += Decimal(r["amount"])
    rows = []
    for seq, (code, kr) in enumerate(sorted(runs.items()), 1):
        comps = {c.code: c.amount for c in kr.components if c.counts_to_net}
        taxable = sum((c.amount for c in kr.components if c.counts_to_net and c.category in ("EARNING", "ADJUSTMENT")
                       and c.code not in NON_TAXABLE_EARNINGS), ZERO)
        taxable -= sum((c.amount for c in kr.components if c.counts_to_net and c.category == "DEDUCTION"
                        and c.code in ATTENDANCE_CODES), ZERO)    # as calculator step 12
        comps["__taxable__"] = taxable
        h = hist.get(code, {"taxable": ZERO, "si": ZERO, "prior": ZERO, "months": set()})
        months = len(h["months"]) + 1
        exempt_m = eta_export.exempt_monthly()
        cum = (h["taxable"] + taxable) - (h["si"] + comps.get("EMP_SI", ZERO)) - exempt_m * months
        rows.append(eta_export.row_for(seq, code, emps.get(code, {}), comps, kr.net,
                                       {"cum_base": max(cum, ZERO), "months": months, "prior": h["prior"]},
                                       tax.annual_tax))
    return rows


def statutory(conn, run, code, sensitive):
    """(csv text, meta) for one statutory report; every one is needs_official_template."""
    _require(run)
    emps = employees_info(conn, run)
    if not sensitive:
        for e in emps.values():
            e["national_id"] = mask(e.get("national_id"))
    with _overlay(run):
        runs = kernel_runs(conn, run)
        if code == "ETA_109":
            rows = [{h: _cell(v) for h, v in r.items()} for r in _eta_rows(conn, run, emps, runs)]
            return eta_export.to_csv(rows), {"rows": len(runs), "needs_official_template": True}
        rep = statutory_reports.generate(code, runs, run["period"], emps)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["# needs_official_template: layout to be replaced by the authority's official template"])
    if rep["rows"]:
        heads = list(rep["rows"][0].keys())
        w.writerow(heads)
        for r in rep["rows"]:
            w.writerow([_cell(r[h]) for h in heads])
    w.writerow([])
    for key, v in rep["totals"].items():
        w.writerow(["TOTAL " + key, v])
    meta = dict(rep["meta"], needs_official_template=True, totals={k2: str(v) for k2, v in rep["totals"].items()})
    return out.getvalue(), meta


def catalog(period):
    """The kernel's report catalogue for the period (all flagged needs_official_template)."""
    try:
        specs = statutory_reports.catalog_for(period + "-01")
    except Exception:
        specs = []
    return [{"code": s.code, "authority": s.authority, "name_en": s.name_en, "name_ar": s.name_ar,
             "legal_ref": s.legal_ref, "needs_official_template": s.needs_official_template,
             "exportable": s.code in STATUTORY} for s in specs]


# ---- payslip -------------------------------------------------------------------------
def payslip_pdf(conn, slip, show_amounts=True):
    from reportlab.lib.pagesizes import A5
    from reportlab.pdfgen import canvas
    from app.approvals import arabic_pdf as ar
    snap = json.loads(slip.get("snapshot_json") or "null")
    if snap:      # archived at issue: what was printed then is what is printed now
        run = {"id": snap["run_id"], "version": snap["run_version"], "sha256": snap["sha256"]}
        emp = {"employee_code": snap["employee_code"], "employee_name": snap["employee_name"]}
        lines = [dict(zip(("code", "label_ar", "label_en", "category", "amount"), ln)) for ln in snap["lines"]]
        x = {"gross": snap["gross"], "deductions": snap["deductions"], "net": snap["net"]}
    else:         # slips issued before the archive column existed
        run = dict(conn.execute("SELECT * FROM hrm_pay_runs WHERE id=?", (slip["run_id"],)).fetchone())
        emp = conn.execute("SELECT employee_code, employee_name FROM prob_employees WHERE id=?",
                           (slip["employee_id"],)).fetchone()
        lines = conn.execute("SELECT * FROM hrm_pay_lines WHERE run_id=? AND employee_id=? AND counts_to_net=1 "
                             "ORDER BY id", (slip["run_id"], slip["employee_id"])).fetchall()
        x = conn.execute("SELECT gross, deductions, net FROM hrm_pay_run_emps WHERE run_id=? AND employee_id=?",
                         (slip["run_id"], slip["employee_id"])).fetchone()
    buf = io.BytesIO()
    w, h = A5
    c = ar.wrap(canvas.Canvas(buf, pagesize=A5))
    c.setTitle(f"Payslip {slip['period']}")
    y = h - 40
    c.setFont("Helvetica-Bold", 13)
    c.drawRightString(w - 30, y, "قسيمة الراتب")
    c.drawString(30, y, f"Payslip {slip['period']}")
    y -= 22
    c.setFont("Helvetica", 9)
    c.drawRightString(w - 30, y, f"{emp['employee_name']}")
    c.drawString(30, y, f"Employee {emp['employee_code']}")
    y -= 14
    c.drawString(30, y, f"Ref {slip['verify_ref']}  |  run #{run['id']} v{run['version']}")
    y -= 20

    def amt(v):
        return f"{Decimal(v):,.2f}" if show_amounts else "•••"

    for title_ar, title_en, cats in (("الاستحقاقات", "Earnings", ("EARNING", "ADJUSTMENT")),
                                     ("الاستقطاعات", "Deductions", ("DEDUCTION",))):
        c.setFont("Helvetica-Bold", 10)
        c.drawRightString(w - 30, y, title_ar)
        c.drawString(30, y, title_en)
        y -= 14
        c.setFont("Helvetica", 9)
        for ln in (l for l in lines if l["category"] in cats):
            c.drawRightString(w - 30, y, ln["label_ar"] or ln["code"])
            c.drawString(30, y, amt(ln["amount"]))
            y -= 12
            if y < 80:
                c.showPage()
                y = h - 40
                c.setFont("Helvetica", 9)
        y -= 8
    c.line(30, y, w - 30, y)
    y -= 16
    c.setFont("Helvetica-Bold", 10)
    for lab_ar, lab_en, v in (("إجمالي الاستحقاقات", "Gross", x["gross"]),
                              ("إجمالي الاستقطاعات", "Deductions", x["deductions"]),
                              ("صافي الراتب", "Net pay", x["net"])):
        c.drawRightString(w - 30, y, lab_ar)
        c.drawString(30, y, f"{lab_en}: {amt(v)} EGP")
        y -= 14
    c.setFont("Helvetica", 7)
    c.drawString(30, 30, f"Run SHA-256 {(run['sha256'] or '')[:32]}")
    c.showPage()
    c.save()
    return buf.getvalue()
