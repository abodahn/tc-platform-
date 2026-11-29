"""Base rates & proration (PF-001..003, PF-013..014, BR-002..005, BR-043)."""
from __future__ import annotations

from decimal import Decimal

from .money import D, money
from .params import value


def rate_base(basic_salary) -> Decimal:
    """The basic used for rate calculation.

    PRODUCTION EVIDENCE (Jan-2026 file): every rate uses MAX(basic, 7000).
    An employee whose basic is below the floor still earns overtime, lateness
    and absence at the floor rate. Set P-RATE-MIN-BASE to 0 to disable.
    """
    return max(D(basic_salary), D(value("P-RATE-MIN-BASE")))


# Rates are INTERMEDIATE values and are deliberately NOT pre-rounded: the
# policy rounds COMPONENTS to 2 dp (BR-049), not the rate. Pre-rounding the
# rate then multiplying by hours introduces piastre drift — confirmed against
# the Jan-2026 production file. Use money() on the final component instead.
def daily_rate(basic_salary) -> Decimal:
    """PF-001: rate base / 30 (exact)."""
    return rate_base(basic_salary) / value("P-DAYS-MONTH")


def hourly_rate(basic_salary) -> Decimal:
    """PF-002: rate base / (days-per-month * hours-per-day). A SINGLE division so
    the rate keeps full precision — dividing by 30 then by 7/8 double-rounds and
    shifted overtime by a piastre (e.g. 9961.8749.. vs Excel's 9961.8750..)."""
    return rate_base(basic_salary) / (value("P-DAYS-MONTH") * value("P-HOURS-DAY"))


def minute_rate(basic_salary) -> Decimal:
    """PF-003: Hourly / 60 (exact)."""
    return hourly_rate(basic_salary) / D(60)


def breastfeeding_hourly_rate(basic_salary) -> Decimal:
    """PF-004 rate base: the breastfeeding hour is valued at the STANDARD-day
    hourly rate (P-BREASTFEED-HOURS-DAY, default 7 -> basic/210), NOT the method's
    own divisor. The vendor prices the breastfeeding hour on the 210 basis in BOTH
    the New and Old sheets, so a ÷240 method must still use ÷210 for this component.
    The rate floor (P-RATE-MIN-BASE) still applies via rate_base."""
    return rate_base(basic_salary) / (value("P-DAYS-MONTH")
                                      * value("P-BREASTFEED-HOURS-DAY"))


def display_rates(basic_salary) -> dict:
    """Rounded rates for payslip/trace display only."""
    return {"daily": money(daily_rate(basic_salary)),
            "hourly": money(hourly_rate(basic_salary)),
            "minute": money(minute_rate(basic_salary))}


def pre_hire_nonworking_days(join_day: int) -> int:
    """PF-013: days before the join date in the month = join_day - 1."""
    return max(0, int(join_day) - 1)


def post_termination_nonworking_days(termination_day: int, days_in_month=None) -> int:
    """Days after the last working day in the month = days_in_month - term_day.
    Uses the 30-day policy basis by default (P-DAYS-MONTH)."""
    dim = int(value("P-DAYS-MONTH")) if days_in_month is None else int(days_in_month)
    return max(0, dim - int(termination_day))


def nonworking_days(join_day=None, termination_day=None, days_in_month=None) -> int:
    """Total non-entitled days for a joiner and/or leaver in the same period."""
    total = 0
    if join_day:
        total += pre_hire_nonworking_days(join_day)
    if termination_day:
        total += post_termination_nonworking_days(termination_day, days_in_month)
    return total


def proration_deduction(basic_salary, nonworking_days: int) -> Decimal:
    """PF-014: non-working days x daily rate."""
    return money(daily_rate(basic_salary) * D(nonworking_days), 2)
