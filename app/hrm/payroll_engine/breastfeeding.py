"""Breastfeeding hour (PF-004, BR-009) — BLOCKED until OP-002.

Two configurable modes:
  PAID_TIME   -> protected one hour/day, no extra earning, no deduction (0.00)
  EARNING     -> additional earning = hourly rate x 1.35 (current interpretation)

The system supports both; production treatment stays disabled until HR + Legal
sign OP-002. The golden baseline (TC-005) uses EARNING mode = 40.50.
"""
from __future__ import annotations

from decimal import Decimal

from .money import money
from .params import value
from .rates import hourly_rate

PAID_TIME = "PAID_TIME"
EARNING = "EARNING"


def breastfeeding_earning(basic_salary, mode: str = EARNING) -> Decimal:
    if mode == PAID_TIME:
        return money(0)
    return money(hourly_rate(basic_salary) * value("P-BREASTFEED-FACTOR"), 2)
