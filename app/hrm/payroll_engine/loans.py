"""Loan installment & balance (FR-021, VR-016).

The deduction never exceeds the remaining balance. An optional affordability
cap (a % of basic) can be applied — the exact BASIS is BLOCKED until OP-011
(25% of basic vs gross vs a fixed installment), so the cap is off by default.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .money import D, money


@dataclass
class LoanDeduction:
    amount: Decimal
    remaining_balance: Decimal
    capped_by: str | None = None      # 'BALANCE' | 'AFFORDABILITY' | None


def installment_for(balance, installment, basic_salary=None, cap_pct=None) -> LoanDeduction:
    """Compute this period's loan deduction.

    balance      remaining loan balance
    installment  approved installment amount
    cap_pct      optional affordability cap as a ratio of basic (OP-011: blocked
                 by default; pass e.g. Decimal('0.25') only once signed)
    """
    bal, inst = D(balance), D(installment)
    if bal <= 0 or inst <= 0:
        return LoanDeduction(money(0), money(max(bal, D(0))), None)

    amount, capped = inst, None

    if cap_pct is not None and basic_salary is not None:
        cap = D(basic_salary) * D(cap_pct)
        if amount > cap:
            amount, capped = cap, "AFFORDABILITY"

    if amount > bal:                       # VR-016: never exceed remaining balance
        amount, capped = bal, "BALANCE"

    amount = money(amount)
    return LoanDeduction(amount, money(bal - amount), capped)
