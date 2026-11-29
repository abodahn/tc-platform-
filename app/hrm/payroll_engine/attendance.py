"""Attendance-linked deductions (BR-031..036, PF-012).

Absence / unpaid leave  -> 1 daily rate per day.
Sick leave              -> 1/4 daily rate per day (P-SICK-FACTOR).
Permission              -> actual minutes x minute rate.
Simple lateness (1-15m) -> minutes x minute rate. >15m escalates to the
                           penalty table (see penalties.py).
"""
from __future__ import annotations

from decimal import Decimal

from .money import D, money
from .params import value
from .rates import daily_rate, minute_rate


def absence_deduction(basic_salary, days) -> Decimal:
    return money(daily_rate(basic_salary) * D(days), 2)


def unpaid_leave_deduction(basic_salary, days) -> Decimal:
    return money(daily_rate(basic_salary) * D(days), 2)


def sick_leave_deduction(basic_salary, days) -> Decimal:
    return money(daily_rate(basic_salary) * value("P-SICK-FACTOR") * D(days), 2)


def permission_deduction(basic_salary, minutes) -> Decimal:
    return money(minute_rate(basic_salary) * D(minutes), 2)


def simple_lateness_deduction(basic_salary, minutes) -> Decimal:
    """Only valid for 1..15 minutes (VR-018); caller routes >15 to penalties."""
    if not (1 <= int(minutes) <= 15):
        raise ValueError("simple lateness only applies to 1..15 minutes")
    return money(minute_rate(basic_salary) * D(minutes), 2)
