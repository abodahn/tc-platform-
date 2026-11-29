"""Disciplinary penalties & carry-forward (BR-036..042, VR-020..021).

Lateness > 15 min uses an occurrence table (days): 0.5, 1, 2, 3 ...
Absence penalty by occurrence: 1st warning (0), 2nd 0.25, 3rd 0.5, 4th+ 1 day.
Monthly executed cap = 5 days (P-PENALTY-CAP); overflow carries to next month
and must not be executed twice.

Note: OP-009 (absence deduction + penalty together?) and OP-010 (does the >15m
penalty REPLACE the minute deduction?) remain BLOCKED; golden baseline treats
OP-010 as replacement.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .money import D
from .params import value

LATENESS_TABLE = [D("0.5"), D("1"), D("2"), D("3")]  # per occurrence index
ABSENCE_TABLE = [D("0"), D("0.25"), D("0.5"), D("1")]  # 1st..4th; 4th+ = 1


def lateness_penalty_days(occurrence: int) -> Decimal:
    """Penalty in days for the Nth >15-min lateness occurrence (1-based)."""
    idx = max(1, int(occurrence)) - 1
    return LATENESS_TABLE[min(idx, len(LATENESS_TABLE) - 1)]


def absence_penalty_days(occurrence: int) -> Decimal:
    idx = max(1, int(occurrence)) - 1
    return ABSENCE_TABLE[min(idx, len(ABSENCE_TABLE) - 1)]


@dataclass
class PenaltyExecution:
    total_days: Decimal
    executed_days: Decimal
    carried_days: Decimal


def apply_monthly_cap(total_penalty_days) -> PenaltyExecution:
    """Execute up to the monthly cap; carry the remainder forward (once)."""
    total = D(total_penalty_days)
    cap = value("P-PENALTY-CAP")
    executed = min(total, cap)
    carried = max(D(0), total - cap)
    return PenaltyExecution(total, executed, carried)
