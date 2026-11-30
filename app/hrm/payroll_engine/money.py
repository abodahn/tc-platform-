"""Money & rounding primitives.

NON-NEGOTIABLE: all payroll arithmetic uses Decimal, never binary float.
Baseline rounding = ROUND_HALF_UP to 2 decimals (P-ROUND-COMP). Final net
rounding (P-ROUND-NET) stays configurable and is BLOCKED until OP-012.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

TWO = Decimal("0.01")


def D(value) -> Decimal:
    """Coerce anything to Decimal safely (via str to avoid float artefacts)."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def money(value, places: int = 2) -> Decimal:
    """Round to `places` decimals, half-up. Component-level baseline rounding.

    A prior quantize to `places+4` decimals absorbs Decimal long-division tails:
    a value that is mathematically x.525 but arrives as x.5249999995 (from e.g.
    basic / 240) then rounds UP like Excel/float instead of down. The pre-round
    is far below any real 2-decimal money value, so genuine amounts are untouched
    (no double-rounding)."""
    q = Decimal(1).scaleb(-places)          # 10**-places
    pre = Decimal(1).scaleb(-(places + 4))  # 6 decimals when places=2
    return D(value).quantize(pre, rounding=ROUND_HALF_UP).quantize(q, rounding=ROUND_HALF_UP)
