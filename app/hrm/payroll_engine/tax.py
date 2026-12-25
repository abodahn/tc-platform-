"""Egyptian income tax (statutory).

DERIVED FROM PRODUCTION EVIDENCE: reverse-engineered from the signed
Jan-2026 payroll file (Sal_Calc_Jan_26_New_V2, 7,056 employees) and verified
to the piastre against the Income_Taxes column.

Method observed in production (verified 7056/7056 employees):
    monthly_income_for_tax = total_allowances
                             - employee_social_insurance
                             - attendance deductions (absence, unpaid, sick,
                               lateness, non-working)
    yearly_income          = monthly_income_for_tax * 12
    taxable_income         = yearly_income - annual_exemption (20,000)
    annual_tax             = progressive brackets applied to taxable_income
    monthly_tax            = annual_tax / 12   (rounded to 2 dp)

Loans and Premium Card are deliberately NOT deducted from the taxable base —
they are payments out of net pay, not reductions of income.

NOTE: this encodes OBSERVED COMPANY PRACTICE, not legal advice. Finance/Legal
must confirm the brackets and exemption for each effective year.
"""
from __future__ import annotations

from decimal import Decimal

from .money import D, money

ANNUAL_EXEMPTION = D(20000)

# (upper_bound_of_band, rate). None = no upper bound.
BRACKETS = [
    (D(40000),   D("0.000")),
    (D(55000),   D("0.100")),
    (D(70000),   D("0.150")),
    (D(200000),  D("0.200")),
    (D(400000),  D("0.225")),
    (D(1200000), D("0.250")),
    (None,       D("0.275")),
]


def brackets():
    """The scale in force: the P-TAX-BRACKETS rule (hrm_pay_rules overlay, a list of
    [upper_or_None, rate]) when the run carries one, else the module default."""
    from .params import get
    b = get("P-TAX-BRACKETS", None)
    if not b:
        return BRACKETS
    return [(None if u in (None, "") else D(u), D(r)) for u, r in b]


def annual_tax(taxable_income) -> Decimal:
    """Progressive tax on an ANNUAL taxable income (after exemption)."""
    inc = D(taxable_income)
    if inc <= 0:
        return money(0)
    total = D(0)
    lower = D(0)
    for upper, rate in brackets():
        if upper is None:
            total += (inc - lower) * rate
            break
        band_top = min(inc, upper)
        if band_top > lower:
            total += (band_top - lower) * rate
        if inc <= upper:
            break
        lower = upper
    return money(total)


# ---------------------------------------------------------------------------
# Engine 240 — Egyptian high-income BRACKET-EXCLUSION matrix (master prompt 17.4).
# Data-driven, NOT scattered conditionals. Each tier is selected by the annual
# NET taxable income (after exemption); higher tiers progressively REMOVE the
# lower-rate bands, and the remaining bands then apply progressively from the
# first pound. For income <= 600,000 this is identical to the plain progressive
# scale above, so Engine 210 (which keeps `annual_tax`) is unaffected — only high
# earners differ, which is exactly what the two brains should surface.
#
# CONFIGURATION, not law: these are the 2026 values from the master prompt.
# Finance/Legal must confirm per effective year before Engine 240 production use.
# tier = (annual_net_taxable_upper_bound | None, [(band_upper | None, rate), ...])
TAX_MATRIX_2026 = [
    (D(600000),  [(D(40000), D("0.000")), (D(55000), D("0.100")),
                  (D(70000), D("0.150")), (D(200000), D("0.200")),
                  (D(400000), D("0.225")), (None, D("0.250"))]),
    (D(700000),  [(D(55000), D("0.100")), (D(70000), D("0.150")),
                  (D(200000), D("0.200")), (D(400000), D("0.225")),
                  (None, D("0.250"))]),
    (D(800000),  [(D(70000), D("0.150")), (D(200000), D("0.200")),
                  (D(400000), D("0.225")), (None, D("0.250"))]),
    (D(900000),  [(D(200000), D("0.200")), (D(400000), D("0.225")),
                  (None, D("0.250"))]),
    (D(1200000), [(D(400000), D("0.225")), (None, D("0.250"))]),
    (None,       [(D(1200000), D("0.250")), (None, D("0.275"))]),
]


def _select_tier(annual_taxable, matrix):
    """The band list for the tier the annual net taxable income falls in."""
    inc = D(annual_taxable)
    for upper, bands in matrix:
        if upper is None or inc <= upper:
            return bands
    return matrix[-1][1]


def annual_tax_matrix(taxable_income, matrix=None) -> Decimal:
    """Progressive tax on ANNUAL net taxable income using the bracket-exclusion
    matrix (master prompt 17.4). `matrix` defaults to the 2026 configuration."""
    inc = D(taxable_income)
    if inc <= 0:
        return money(0)
    bands = _select_tier(inc, matrix or TAX_MATRIX_2026)
    total = D(0)
    lower = D(0)
    for upper, rate in bands:
        if upper is None:
            total += (inc - lower) * D(rate)
            break
        band_top = min(inc, upper)
        if band_top > lower:
            total += (band_top - lower) * D(rate)
        if inc <= upper:
            break
        lower = upper
    return money(total)


def tax_breakdown_matrix(total_allowances, employee_si, exemption=None,
                         attendance_deductions=0, matrix=None) -> dict:
    """Brain-240 trace using the bracket-exclusion matrix. Mirrors
    tax_breakdown but selects the tier and records it (master prompt 17.5)."""
    ex = ANNUAL_EXEMPTION if exemption is None else D(exemption)
    monthly_base = taxable_base(total_allowances, employee_si, attendance_deductions)
    yearly = monthly_base * D(12)
    taxable = yearly - ex
    a_tax = annual_tax_matrix(taxable, matrix)
    # which tier was applied (for the payslip/audit trace)
    m = matrix or TAX_MATRIX_2026
    tier = next((str(u) if u is not None else "1200000+"
                 for u, _ in m if u is None or D(max(taxable, D(0))) <= u), "top")
    return {
        "monthly_income_for_tax": money(monthly_base),
        "yearly_income": money(yearly),
        "exempted": money(ex),
        "taxable_income": money(taxable),
        "tax_matrix_tier": tier,
        "annual_tax": a_tax,
        "monthly_tax": money(a_tax / D(12)),
    }


def monthly_tax(monthly_income_for_tax, exemption=None) -> Decimal:
    """Monthly income tax from the monthly taxable income base."""
    ex = ANNUAL_EXEMPTION if exemption is None else D(exemption)
    yearly = D(monthly_income_for_tax) * D(12)
    taxable = yearly - ex
    return money(annual_tax(taxable) / D(12))


def year_tax(year_base, months, full_year=False, exemption=None) -> Decimal:
    """The tax due on a year's taxable base (the sum of the monthly bases). `full_year`: the whole
    annual exemption and bands; otherwise the share of them for the months worked, as the
    authority's cumulative view does."""
    ex = ANNUAL_EXEMPTION if exemption is None else D(exemption)
    share = D(1) if full_year else D(months) / D(12)
    return money(annual_tax(D(year_base) / share - ex) * share)


def taxable_base(total_allowances, employee_si, attendance_deductions=0) -> Decimal:
    """monthly taxable income = allowances - SI - attendance deductions."""
    return (D(total_allowances) - D(employee_si) - D(attendance_deductions))


def tax_breakdown(total_allowances, employee_si, exemption=None,
                  attendance_deductions=0) -> dict:
    """Full trace, mirroring the production sheet's columns."""
    ex = ANNUAL_EXEMPTION if exemption is None else D(exemption)
    monthly_base = taxable_base(total_allowances, employee_si, attendance_deductions)
    yearly = monthly_base * D(12)
    taxable = yearly - ex
    a_tax = annual_tax(taxable)
    return {
        "monthly_income_for_tax": money(monthly_base),
        "yearly_income": money(yearly),
        "exempted": money(ex),
        "taxable_income": money(taxable),
        "annual_tax": a_tax,
        "monthly_tax": money(a_tax / D(12)),
    }


# --------------------------------------------------------------------------- #
# Company-borne tax (الضريبة على حساب الشركة)
# --------------------------------------------------------------------------- #
# When the employer pays the tax instead of withholding it, the tax it pays is
# itself taxable income to the employee. That makes the base depend on the tax and
# the tax depend on the base, so it is solved as a fixed point rather than in one
# pass. This is why the reference sheet's base reads as (gross + tax): the
# circularity is the model, not an error in the sheet.
#
# Insurance is NOT removed from the base here — the reference method does not
# deduct it. That is a deliberate difference from tax_breakdown() and the single
# biggest driver of the gap between the two methods; it is a policy question, so
# it is expressed as its own function rather than hidden behind a flag inside the
# normal one.
GROSSUP_MAX_PASSES = 100
GROSSUP_TOLERANCE = D("0.000001")


def grossed_up_breakdown(total_allowances, exemption=None,
                         attendance_deductions=0, matrix=None) -> dict:
    """Solve t = tax((base + t) * 12 - exemption) / 12 to convergence.

    base = allowances - attendance deductions   (insurance deliberately NOT removed)

    Converges because each pass is a contraction: the marginal rate is at most
    27.5%, so the residual shrinks by roughly 1 - rate every pass. The loop is
    still bounded — a non-converging input returns the last iterate rather than
    spinning, and `passes` is reported so a caller can tell.
    """
    ex = ANNUAL_EXEMPTION if exemption is None else D(exemption)
    base = D(total_allowances) - D(attendance_deductions)
    fn = annual_tax_matrix if matrix is not False else annual_tax
    t = D(0)
    passes = 0
    for passes in range(1, GROSSUP_MAX_PASSES + 1):
        yearly = (base + t) * D(12)
        nxt = fn(max(D(0), yearly - ex)) / D(12)
        if abs(nxt - t) < GROSSUP_TOLERANCE:
            t = nxt
            break
        t = nxt
    monthly_base = base + t
    yearly = monthly_base * D(12)
    taxable = max(D(0), yearly - ex)
    return {
        "monthly_income_for_tax": money(monthly_base),
        "base_before_tax": money(base),
        "yearly_income": money(yearly),
        "exempted": money(ex),
        "taxable_income": money(taxable),
        "annual_tax": fn(taxable),
        "monthly_tax": money(t),
        "passes": passes,
    }
