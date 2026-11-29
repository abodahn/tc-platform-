"""Meal allowance (BR-006..008).

Base 30 EGP for an eligible attendance day. Completing >= 4 qualified extra
hours (beyond the 7h standard day) earns a double allowance (60). Fewer than 4
qualified extra hours does NOT create an extra meal.

OP-005 (value of the extra meal) currently defaults to the base value; keep
configurable.
"""
from __future__ import annotations

from decimal import Decimal

from .money import D, money
from .params import value


def meal_allowance(total_hours, eligible_day: bool = True) -> Decimal:
    if not eligible_day:
        return money(0)
    base = value("P-MEAL-BASE")
    standard = value("P-HOURS-DAY")            # 7
    threshold = value("P-MEAL-EXTRA-HOURS")    # 4
    extra_hours = D(total_hours) - standard
    if extra_hours >= threshold:
        return money(base * D(2))
    return money(base)
