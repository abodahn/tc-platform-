"""Statutory reporting — ETA (income tax) and NOSI (social insurance) returns
(master prompt section 30).

WHAT THIS MODULE IS: a set of pure *data* generators. Each turns a payroll RUN
(``dict[emp_code, PayrollRun]``) — or, for annual/certificate returns, a mapping
of ``period -> run`` — into a structured return: rows, reconciled totals, and
meta. It reads the SAME component ledger the register / payslip / GL read, so a
statutory return can never diverge from paid amounts.

WHAT THIS MODULE IS NOT: it deliberately builds NO file/Excel/XML writers. The
official ETA and NOSI templates (exact columns, ordering, Arabic field labels,
encoding) are government-mandated and NOT reproduced here — every report whose
on-paper layout is authority-defined carries ``needs_official_template=True`` in
the catalog and is flagged 'confirm official form spec'. Section 30 requires a
report-TEMPLATE engine (version, effective date, columns, authority reference);
``REPORT_CATALOG`` is that effective-dated catalog, and the writers bind to it.

Statutory figures are pulled straight from the ledger, never recomputed:
  * income tax  -> the ``INCOME_TAX`` component amount + its ``.trace``
  * employee SI -> the ``EMP_SI`` component amount + its ``.trace``
  * employer SI -> the ``EMPLOYER_SI`` component (category INFO — it is employer
                   cost, does NOT count to net, but IS a statutory return line)

Every ``totals`` value equals the sum of its rows (assert-able), because a
statutory remittance that does not foot to its own detail is not fileable.

Decimal only (money.D / money.money, ROUND_HALF_UP). NON-LEGAL ADVICE: the
brackets, rates and form contents encode configured T&C/authority parameters;
Finance-Legal must confirm the official ETA/NOSI form specification per effective
year before any of these returns is filed.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .ledger import DEDUCTION, PayrollRun
from .money import D, money

# Component codes this module reads out of the ledger (produced by calculator.py
# step 12). Centralised so a rename is a one-line change, never scattered.
CODE_INCOME_TAX = "INCOME_TAX"
CODE_TAX_YEAR = "TAX_YEAR"        # year-end settlement: DEDUCTION = more tax, EARNING = given back
CODE_EMPLOYEE_SI = "EMP_SI"
CODE_EMPLOYER_SI = "EMPLOYER_SI"

ETA = "ETA"      # Egyptian Tax Authority
NOSI = "NOSI"    # National Organization for Social Insurance


# ---------------------------------------------------------------------------
# Effective-dated report-template catalog (master prompt section 30).
# Report LAYOUTS are configuration, not code: version, effective date, authority,
# required columns and — critically — whether the on-paper form is a government
# template we must NOT invent. The generators below fill these specs with data;
# the (out-of-scope) file writers bind to them.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ReportSpec:
    code: str
    authority: str
    name_ar: str
    name_en: str
    effective_from: str            # ISO date the template version applies from
    effective_to: str | None       # None = open-ended
    version: str
    required_columns: tuple[str, ...]
    file_format: str               # target export format (writer out of scope)
    needs_official_template: bool  # True => 'confirm official form spec'
    legal_ref: str
    note: str = ""

    def effective_on(self, as_of: str) -> bool:
        if as_of < self.effective_from:
            return False
        return self.effective_to is None or as_of <= self.effective_to


# 2026 catalog. CONFIGURATION, not law — Finance-Legal must confirm each official
# ETA/NOSI template before filing. `needs_official_template=True` marks layouts
# that require the government's exact form spec (columns/order/labels/encoding).
REPORT_CATALOG: tuple[ReportSpec, ...] = (
    ReportSpec(
        code="ETA_WHT_MONTHLY", authority=ETA,
        name_ar="بيان حساب ضريبة كسب العمل الشهري",
        name_en="Monthly salary-tax withholding return",
        effective_from="2026-01-01", effective_to=None, version="v1",
        required_columns=("employee_id", "national_id", "monthly_taxable_earnings",
                          "annual_taxable_income", "annual_tax", "tax_withheld"),
        file_format="xlsx", needs_official_template=True,
        legal_ref="Income Tax Law 91/2005; ETA monthly employer withholding",
        note="confirm official form spec — ETA monthly withholding template."),
    ReportSpec(
        code="ETA_WHT_REMITTANCE", authority=ETA,
        name_ar="إجمالي توريد ضريبة كسب العمل",
        name_en="Employer salary-tax remittance summary",
        effective_from="2026-01-01", effective_to=None, version="v1",
        required_columns=("period", "employees_with_tax",
                          "total_taxable_earnings", "total_tax_withheld"),
        file_format="xlsx", needs_official_template=True,
        legal_ref="Income Tax Law 91/2005; periodic employer remittance",
        note="confirm official form spec — remittance voucher / due date per ETA."),
    ReportSpec(
        code="ETA_FORM4_ANNUAL", authority=ETA,
        name_ar="النموذج 4 - التسوية السنوية لضريبة كسب العمل",
        name_en="Form 4 — annual salary-tax reconciliation",
        effective_from="2026-01-01", effective_to=None, version="v1",
        required_columns=("employee_id", "national_id", "annual_taxable_earnings",
                          "annual_tax_withheld", "months_reported"),
        file_format="xlsx", needs_official_template=True,
        legal_ref="Income Tax Law 91/2005; annual reconciliation (Form 4)",
        note="confirm official form spec — ETA Form 4 layout is authority-defined."),
    ReportSpec(
        code="ETA_TAX_CERTIFICATE", authority=ETA,
        name_ar="شهادة ضريبية للموظف",
        name_en="Employee tax certificate",
        effective_from="2026-01-01", effective_to=None, version="v1",
        required_columns=("period", "taxable_earnings", "tax_withheld"),
        file_format="pdf", needs_official_template=True,
        legal_ref="Income Tax Law 91/2005; employee tax certificate",
        note="confirm official form spec — certificate wording/seal per ETA."),
    ReportSpec(
        code="NOSI_CONTRIB_SCHEDULE", authority=NOSI,
        name_ar="مفردات الأجور واشتراكات التأمينات الاجتماعية",
        name_en="Social-insurance contribution schedule",
        effective_from="2026-01-01", effective_to=None, version="v1",
        required_columns=("employee_id", "insurance_no", "insurable_wage",
                          "employee_share", "employer_share", "total_contribution"),
        file_format="xlsx", needs_official_template=True,
        legal_ref="Social Insurance & Pensions Law 148/2019",
        note="confirm official form spec — NOSI contribution schedule template."),
    ReportSpec(
        code="NOSI_EMPLOYER_CONTRIB", authority=NOSI,
        name_ar="بيان حصة صاحب العمل في التأمينات",
        name_en="Employer social-insurance contribution report",
        effective_from="2026-01-01", effective_to=None, version="v1",
        required_columns=("employee_id", "insurance_no", "insurable_wage",
                          "employer_share"),
        file_format="xlsx", needs_official_template=True,
        legal_ref="Social Insurance & Pensions Law 148/2019; employer share",
        note="confirm official form spec — employer-share reporting per NOSI."),
    ReportSpec(
        code="NOSI_MOVEMENTS", authority=NOSI,
        name_ar="استمارة إضافة/محو التأمينات (المنضمون والمنفصلون)",
        name_en="Social-insurance additions & removals (joiners/leavers)",
        effective_from="2026-01-01", effective_to=None, version="v1",
        required_columns=("employee_id", "insurance_no", "national_id",
                          "movement_type", "effective_date", "insurable_wage"),
        file_format="xlsx", needs_official_template=True,
        legal_ref="Social Insurance & Pensions Law 148/2019; Form 1 / Form 6",
        note="confirm official form spec — NOSI Form 1 (add) / Form 6 (remove)."),
)

SPEC_BY_CODE: dict[str, ReportSpec] = {s.code: s for s in REPORT_CATALOG}


def catalog_for(as_of: str, authority: str | None = None) -> list[ReportSpec]:
    """Report specs effective on `as_of` (ISO date), optionally by authority."""
    return [s for s in REPORT_CATALOG
            if s.effective_on(as_of)
            and (authority is None or s.authority == authority)]


# ---------------------------------------------------------------------------
# ledger accessors
# ---------------------------------------------------------------------------
def _component(run: PayrollRun, code: str):
    """First component with `code`, or None. EMPLOYER_SI is category INFO (does
    not count to net) but is still a valid statutory line, so we match on code
    regardless of counts_to_net."""
    for c in run.components:
        if c.code == code:
            return c
    return None


def _year_settlement(run: PayrollRun) -> Decimal:
    """The year-end settlement as tax withheld: positive when taken, negative when given back."""
    c = _component(run, CODE_TAX_YEAR)
    if c is None:
        return money(0)
    return money(c.amount if c.category == DEDUCTION else -c.amount)


def _trace_num(comp, key, default=0) -> Decimal:
    """A numeric value out of a component trace (stored as str), as Decimal."""
    if comp is None:
        return D(default)
    return D(comp.trace.get(key, default))


def _period_of(runs: dict[str, PayrollRun], period):
    if period is not None:
        return period
    for run in runs.values():
        return run.period
    return None


def _meta(runs: dict[str, PayrollRun], period, report: str, rows) -> dict:
    return {"period": _period_of(runs, period),
            "generated_for": len(rows),
            "employees_in_run": len(runs),
            "report": report}


# ---------------------------------------------------------------------------
# INCOME-TAX WITHHOLDING RETURN (ETA)
# ---------------------------------------------------------------------------
def income_tax_withholding_return(runs: dict[str, PayrollRun], period=None,
                                  employees: dict | None = None) -> dict:
    """Per-employee income-tax withholding for the period, pulled from the
    INCOME_TAX component and its trace (master prompt 30: 'monthly salary-tax
    calculation data'). Employees with no INCOME_TAX line (statutory off, or no
    insurance salary) produce no row.

    Row: taxable base (monthly + annualized), annual tax, and tax withheld this
    period. `totals.tax_withheld` == sum of the INCOME_TAX and year-settlement amounts.
    """
    emps = employees or {}
    rows = []
    for eid, run in runs.items():
        c = _component(run, CODE_INCOME_TAX)
        if c is None:
            continue
        e = emps.get(eid, {})
        rows.append({
            "employee_id": eid,
            "national_id": str(e.get("national_id") or ""),
            "monthly_taxable_earnings": _trace_num(c, "monthly_income_for_tax"),
            "annualized_income": _trace_num(c, "yearly_income"),
            "exemption": _trace_num(c, "exempted"),
            "annual_taxable_income": _trace_num(c, "taxable_income"),
            "annual_tax": _trace_num(c, "annual_tax"),
            "year_settlement": _year_settlement(run),
            "tax_withheld": money(c.amount + _year_settlement(run)),
        })
    totals = {
        "employees_with_tax": len(rows),
        "total_taxable_earnings": money(sum((r["monthly_taxable_earnings"] for r in rows), D(0))),
        "total_annual_tax": money(sum((r["annual_tax"] for r in rows), D(0))),
        "total_tax_withheld": money(sum((r["tax_withheld"] for r in rows), D(0))),
    }
    return {"rows": rows, "totals": totals,
            "meta": _meta(runs, period, "ETA_WHT_MONTHLY", rows)}


def income_tax_remittance_summary(runs: dict[str, PayrollRun], period=None) -> dict:
    """Periodic employer remittance the company owes ETA for the period: one
    aggregate line derived from the withholding detail. Empty run -> empty rows
    and zero totals. `totals` mirrors the single row exactly (foots to detail).
    """
    detail = income_tax_withholding_return(runs, period)
    t = detail["totals"]
    per = _period_of(runs, period)
    row = {
        "period": per,
        "employees_with_tax": t["employees_with_tax"],
        "total_taxable_earnings": t["total_taxable_earnings"],
        "total_tax_withheld": t["total_tax_withheld"],
    }
    rows = [row] if t["employees_with_tax"] else []
    totals = {
        "employees_with_tax": t["employees_with_tax"],
        "total_taxable_earnings": t["total_taxable_earnings"],
        "total_tax_withheld": t["total_tax_withheld"],
    }
    return {"rows": rows, "totals": totals,
            "meta": _meta(runs, period, "ETA_WHT_REMITTANCE", rows)}


# ---------------------------------------------------------------------------
# SOCIAL-INSURANCE CONTRIBUTION RETURN (NOSI)
# ---------------------------------------------------------------------------
def social_insurance_contribution_return(runs: dict[str, PayrollRun], period=None,
                                         employees: dict | None = None) -> dict:
    """Per-employee insurable wage, employee share (EMP_SI) and employer share
    (EMPLOYER_SI if present), with the combined contribution (master prompt 30:
    'social-insurance contribution schedule').

    Insurable wage is read from the EMP_SI trace (`insurable_base`, the wage
    AFTER the statutory floor/ceiling), falling back to `insurance_salary` when a
    trace is absent. Each total equals the sum of its rows (assert-able).
    """
    emps = employees or {}
    rows = []
    for eid, run in runs.items():
        emp_c = _component(run, CODE_EMPLOYEE_SI)
        er_c = _component(run, CODE_EMPLOYER_SI)
        if emp_c is None and er_c is None:
            continue
        e = emps.get(eid, {})
        insurable = _trace_num(emp_c, "insurable_base",
                               _trace_num(emp_c, "insurance_salary"))
        emp_share = money(emp_c.amount) if emp_c is not None else money(0)
        er_share = money(er_c.amount) if er_c is not None else money(0)
        rows.append({
            "employee_id": eid,
            "insurance_no": str(e.get("insurance_no") or ""),
            "national_id": str(e.get("national_id") or ""),
            "insurable_wage": money(insurable),
            "employee_share": emp_share,
            "employer_share": er_share,
            "total_contribution": money(emp_share + er_share),
        })
    totals = {
        "employees": len(rows),
        "total_insurable_wage": money(sum((r["insurable_wage"] for r in rows), D(0))),
        "total_employee_share": money(sum((r["employee_share"] for r in rows), D(0))),
        "total_employer_share": money(sum((r["employer_share"] for r in rows), D(0))),
        "total_contribution": money(sum((r["total_contribution"] for r in rows), D(0))),
    }
    return {"rows": rows, "totals": totals,
            "meta": _meta(runs, period, "NOSI_CONTRIB_SCHEDULE", rows)}


def employer_contribution_report(runs: dict[str, PayrollRun], period=None,
                                 employees: dict | None = None) -> dict:
    """Employer-share-only view (master prompt 30: 'employer contribution
    report'). Rows only for employees carrying an EMPLOYER_SI line."""
    emps = employees or {}
    rows = []
    for eid, run in runs.items():
        er_c = _component(run, CODE_EMPLOYER_SI)
        if er_c is None:
            continue
        emp_c = _component(run, CODE_EMPLOYEE_SI)
        e = emps.get(eid, {})
        insurable = _trace_num(emp_c, "insurable_base",
                               _trace_num(emp_c, "insurance_salary"))
        rows.append({
            "employee_id": eid,
            "insurance_no": str(e.get("insurance_no") or ""),
            "insurable_wage": money(insurable),
            "employer_share": money(er_c.amount),
        })
    totals = {
        "employees": len(rows),
        "total_insurable_wage": money(sum((r["insurable_wage"] for r in rows), D(0))),
        "total_employer_share": money(sum((r["employer_share"] for r in rows), D(0))),
    }
    return {"rows": rows, "totals": totals,
            "meta": _meta(runs, period, "NOSI_EMPLOYER_CONTRIB", rows)}


# ---------------------------------------------------------------------------
# NOSI ADDITIONS & REMOVALS — joiner / leaver notifications (master prompt 30)
# ---------------------------------------------------------------------------
def insurance_movements_return(runs: dict[str, PayrollRun], employees: dict,
                               period: str, employer_no: str = "") -> dict:
    """New-hire / leaver notifications for NOSI (additions & removals).

    A movement is emitted when an employee's `hire_date` or `termination_date`
    (ISO, from the HR master `employees`) falls inside the reporting `period`
    (matched on the leading ``YYYY-MM``). An ADDITION carries the hire date, a
    REMOVAL the termination date. Insurable wage is read from the run's EMP_SI
    trace when the employee is in the run. This drives NOSI Form 1 (add) / Form 6
    (remove) — 'confirm official form spec'.
    """
    def in_period(iso: str | None) -> bool:
        return bool(iso) and str(iso)[:7] == str(period)[:7]

    rows = []
    for eid, e in employees.items():
        run = runs.get(eid)
        emp_c = _component(run, CODE_EMPLOYEE_SI) if run is not None else None
        insurable = _trace_num(emp_c, "insurable_base",
                               _trace_num(emp_c, "insurance_salary"))
        base = {"employee_id": eid,
                "insurance_no": str(e.get("insurance_no") or ""),
                "national_id": str(e.get("national_id") or ""),
                "insurable_wage": money(insurable)}
        if in_period(e.get("hire_date")):
            rows.append({**base, "movement_type": "ADDITION",
                         "effective_date": str(e.get("hire_date"))})
        if in_period(e.get("termination_date")):
            rows.append({**base, "movement_type": "REMOVAL",
                         "effective_date": str(e.get("termination_date"))})
    additions = sum(1 for r in rows if r["movement_type"] == "ADDITION")
    removals = sum(1 for r in rows if r["movement_type"] == "REMOVAL")
    totals = {"movements": len(rows), "additions": additions, "removals": removals,
              "total_insurable_wage": money(sum((r["insurable_wage"] for r in rows), D(0)))}
    meta = _meta(runs, period, "NOSI_MOVEMENTS", rows)
    meta["employer_no"] = employer_no
    return {"rows": rows, "totals": totals, "meta": meta}


# ---------------------------------------------------------------------------
# ETA annual reconciliation (Form 4) + employee tax certificate
# These aggregate ACROSS the tax year, so they take a mapping period -> run.
# ---------------------------------------------------------------------------
def form4_annual_reconciliation(periods: dict[str, dict[str, PayrollRun]],
                                employees: dict | None = None) -> dict:
    """Annual salary-tax reconciliation per employee (Form 4): for every employee
    across all supplied `periods`, sum the taxable earnings and the tax withheld,
    and count the months reported. `totals.annual_tax_withheld` equals the sum of
    every INCOME_TAX and year-settlement amount across every period. Layout is
    authority-defined — 'confirm official form spec'.
    """
    emps = employees or {}
    agg: dict[str, dict] = {}
    for _per, runs in periods.items():
        for eid, run in runs.items():
            c = _component(run, CODE_INCOME_TAX)
            if c is None:
                continue
            a = agg.setdefault(eid, {"earn": D(0), "tax": D(0), "settled": D(0), "months": 0})
            a["earn"] += _trace_num(c, "monthly_income_for_tax")
            a["tax"] += money(c.amount) + _year_settlement(run)
            a["settled"] += _year_settlement(run)
            a["months"] += 1
    rows = []
    for eid in sorted(agg):
        a = agg[eid]
        e = emps.get(eid, {})
        rows.append({
            "employee_id": eid,
            "national_id": str(e.get("national_id") or ""),
            "annual_taxable_earnings": money(a["earn"]),
            "annual_tax_withheld": money(a["tax"]),
            "year_settlement": money(a["settled"]),
            "months_reported": a["months"],
        })
    totals = {
        "employees": len(rows),
        "annual_taxable_earnings": money(sum((r["annual_taxable_earnings"] for r in rows), D(0))),
        "annual_tax_withheld": money(sum((r["annual_tax_withheld"] for r in rows), D(0))),
    }
    per_keys = sorted(periods)
    meta = {"period": (per_keys[0] + ".." + per_keys[-1]) if per_keys else None,
            "generated_for": len(rows), "report": "ETA_FORM4_ANNUAL"}
    return {"rows": rows, "totals": totals, "meta": meta}


def employee_tax_certificate(periods: dict[str, dict[str, PayrollRun]],
                             employee_id: str, employee: dict | None = None) -> dict:
    """One employee's monthly taxable-earnings / tax-withheld lines across the
    year, for an ETA tax certificate. Rows are one per period the employee had an
    INCOME_TAX line; totals foot to the rows. 'confirm official form spec'."""
    e = employee or {}
    rows = []
    for per in sorted(periods):
        run = periods[per].get(employee_id)
        if run is None:
            continue
        c = _component(run, CODE_INCOME_TAX)
        if c is None:
            continue
        rows.append({
            "period": per,
            "taxable_earnings": _trace_num(c, "monthly_income_for_tax"),
            "year_settlement": _year_settlement(run),
            "tax_withheld": money(c.amount + _year_settlement(run)),
        })
    totals = {
        "months": len(rows),
        "taxable_earnings": money(sum((r["taxable_earnings"] for r in rows), D(0))),
        "tax_withheld": money(sum((r["tax_withheld"] for r in rows), D(0))),
    }
    meta = {"period": (rows[0]["period"] + ".." + rows[-1]["period"]) if rows else None,
            "generated_for": 1, "report": "ETA_TAX_CERTIFICATE",
            "employee_id": employee_id,
            "national_id": str(e.get("national_id") or "")}
    return {"rows": rows, "totals": totals, "meta": meta}


# ---------------------------------------------------------------------------
# dispatcher for the single-period, run-based returns
# ---------------------------------------------------------------------------
_SINGLE_PERIOD_GENERATORS = {
    "ETA_WHT_MONTHLY": income_tax_withholding_return,
    "ETA_WHT_REMITTANCE": income_tax_remittance_summary,
    "NOSI_CONTRIB_SCHEDULE": social_insurance_contribution_return,
    "NOSI_EMPLOYER_CONTRIB": employer_contribution_report,
}


def generate(report_code: str, runs: dict[str, PayrollRun], period=None,
             employees: dict | None = None) -> dict:
    """Run a single-period, run-based statutory return by its catalog code.
    Multi-period returns (Form 4, tax certificate, movements) have their own
    signatures and are called directly."""
    gen = _SINGLE_PERIOD_GENERATORS.get(report_code)
    if gen is None:
        raise KeyError(f"unknown or non-single-period report code '{report_code}'")
    if gen is income_tax_remittance_summary:
        return gen(runs, period)
    return gen(runs, period, employees)
