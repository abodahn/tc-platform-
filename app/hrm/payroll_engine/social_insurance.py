"""Employee social insurance (statutory).

DERIVED FROM PRODUCTION EVIDENCE: the Jan-2026 payroll file shows
    Emp_SI = 11.00% x insurance_salary
where insurance_salary is a per-employee master field (ITEM_VALUE2 in
Emp_Master_Data) — it is NOT the basic salary and must NOT be inferred from it.

Employer contribution is not part of net pay and is out of scope here.
Finance/Legal must confirm the rate and the insurable wage floor/ceiling per
effective year.
"""
from __future__ import annotations

from decimal import Decimal

from .money import D, money

EMPLOYEE_RATE = D("0.11")

# Engine 240 (master prompt): 2026 statutory insurable-wage band + shares. These
# are CONFIGURATION (defaults), never hard-coded law — Finance/Legal confirm per
# effective year. Engine 210 passes floor=ceil=None (no clamp) so its verified
# Jan-2026 behaviour is unchanged.
FLOOR_2026 = D(2700)
CEIL_2026 = D(16700)
EMPLOYER_RATE_2026 = D("0.1875")


def insurable_base(insurance_salary, floor=None, ceil=None) -> Decimal:
    """The insurable wage after applying the statutory floor/ceiling (if any).
    floor/ceil None means 'no clamp' (Engine 210)."""
    base = D(insurance_salary or 0)
    if base <= 0:
        return D(0)
    if floor is not None:
        base = max(base, D(floor))
    if ceil is not None:
        base = min(base, D(ceil))
    return base


def employee_si(insurance_salary, rate=None, floor=None, ceil=None) -> Decimal:
    """Employee social-insurance contribution = rate x insurable base.
    floor/ceil default None -> no clamp (Engine 210, verified Jan-2026)."""
    r = EMPLOYEE_RATE if rate is None else D(rate)
    base = insurable_base(insurance_salary, floor, ceil)
    if base <= 0:
        return money(0)
    return money(base * r)


def employer_si(insurance_salary, rate, floor=None, ceil=None) -> Decimal:
    """Employer social-insurance contribution (not part of net pay — feeds
    employer cost / GL). Engine 240 uses the 18.75% share on the clamped base."""
    base = insurable_base(insurance_salary, floor, ceil)
    if base <= 0:
        return money(0)
    return money(base * D(rate))


def si_breakdown(insurance_salary, rate=None, floor=None, ceil=None,
                 employer_rate=None) -> dict:
    r = EMPLOYEE_RATE if rate is None else D(rate)
    base = insurable_base(insurance_salary, floor, ceil)
    out = {"insurance_salary": money(insurance_salary or 0),
           "insurable_base": money(base), "rate": str(r),
           "employee_si": employee_si(insurance_salary, r, floor, ceil)}
    if employer_rate is not None:
        out["employer_rate"] = str(D(employer_rate))
        out["employer_si"] = employer_si(insurance_salary, employer_rate, floor, ceil)
    return out
