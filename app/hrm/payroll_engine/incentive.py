"""Production incentive with leave/absence/mixed matrices (PF-008, BR-017..030).

Base = 15% of basic salary, payable only after supervisor approval (BR-018).
The MIXED matrix (both absence and leave present) overrides the separate
tables (BR-026). One matrix is applied once.

Outcome status:
  OK      -> amount resolved
  PENDING -> source approval missing (BR-048); amount held, not paid
  REVIEW  -> combination not covered by policy; route to exception (VR-013)
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .money import D, money
from .params import value

# Percentage outcomes; fixed EGP outcomes given as ("FIXED", amount).
LEAVE_ONLY = {0: D("1.00"), 1: D("1.00"), 2: D("0.80"), 3: D("0.50")}  # >=4 -> 0
ABSENCE_ONLY = {1: D("0.80"), 2: ("FIXED", D("300")), }                # >=3 -> 0
MIXED = {
    (1, 1): D("0.70"),
    (1, 2): D("0.50"),
    (2, 1): ("FIXED", D("200")),
    (2, 2): D("0.00"),
}


@dataclass
class IncentiveResult:
    status: str            # OK | PENDING | REVIEW
    amount: Decimal | None
    base: Decimal
    rule: str


def production_incentive(basic_salary, leave_days: int, absence_days: int,
                         approved: bool = True) -> IncentiveResult:
    base = money(D(basic_salary) * value("P-PROD-PCT"), 2)
    if not approved:
        return IncentiveResult("PENDING", None, base, "BR-048 approval missing")

    a, l = int(absence_days), int(leave_days)

    def resolve(outcome, rule) -> IncentiveResult:
        if isinstance(outcome, tuple):  # ("FIXED", amount)
            return IncentiveResult("OK", money(outcome[1], 2), base, rule)
        return IncentiveResult("OK", money(base * outcome, 2), base, rule)

    if a >= 1 and l >= 1:  # mixed matrix (BR-026 precedence)
        if a >= 3 or l >= 4 or (a >= 2 and l >= 2):
            return resolve(D("0.00"), "mixed:zero-boundary")
        if (a, l) in MIXED:
            return resolve(MIXED[(a, l)], f"mixed:{a}abs+{l}leave")
        return IncentiveResult("REVIEW", None, base, f"mixed uncovered:{a}abs+{l}leave")

    if a >= 1:  # absence only
        if a >= 3:
            return resolve(D("0.00"), "absence>=3")
        return resolve(ABSENCE_ONLY[a], f"absence:{a}")

    # leave only (or none)
    if l >= 4:
        return resolve(D("0.00"), "leave>=4")
    return resolve(LEAVE_ONLY[l], f"leave:{l}")
