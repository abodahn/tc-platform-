"""Minimum-wage adjustment (PF-010..011, BR-044, VR-022).

BLOCKED until OP-007/OP-008 are signed (target value and the exact eligible
base component list). The golden baseline (TC-030) fixes the mechanics:

  base (OT EXCLUDED) -> adjustment = max(0, target - base) -> then excluded
  earnings (e.g. OT) are added ON TOP. It is NOT a simple "after all
  deductions" comparison.
"""
from __future__ import annotations

from decimal import Decimal

from .money import D, money
from .params import value


def minimum_wage_adjustment(eligible_base, target=None) -> Decimal:
    """PF-010: max(0, target - eligible_base). Never negative (VR-022)."""
    tgt = value("P-MIN-WAGE") if target is None else D(target)
    return money(max(D(0), tgt - D(eligible_base)), 2)


def net_with_minimum(eligible_base, excluded_earnings=0, deductions=0, target=None) -> Decimal:
    """PF-011: eligible base + adjustment + excluded earnings - deductions."""
    adj = minimum_wage_adjustment(eligible_base, target)
    return money(D(eligible_base) + adj + D(excluded_earnings) - D(deductions), 2)
