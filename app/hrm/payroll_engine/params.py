"""Effective-dated parameter registry with governance flags.

A BLOCKED parameter/rule may be *computed* (capability built and tested) but
must never drive a PRODUCTION amount until its open decision (OP-xxx) is signed
with an effective date and a retroactive Yes/No instruction.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass

from .money import D


@dataclass(frozen=True)
class Param:
    key: str
    value: object
    unit: str
    blocked_by: str | None  # e.g. "OP-001"; None = active
    note: str = ""

    @property
    def active(self) -> bool:
        return self.blocked_by is None


# Baseline parameter set (Manual v2.0). `blocked_by` mirrors OPEN_DECISIONS.md.
PARAMS: dict[str, Param] = {
    "P-DAYS-MONTH": Param("P-DAYS-MONTH", D(30), "days", None, "Daily rate / proration base"),
    "P-HOURS-DAY": Param("P-HOURS-DAY", D(7), "hours", None, "Hourly rate base"),
    "P-BREASTFEED-HOURS-DAY": Param("P-BREASTFEED-HOURS-DAY", D(7), "hours", None,
                                    "Breastfeeding hour is valued at the standard "
                                    "7-hour-day rate (basic/210) regardless of the "
                                    "method's own working-day divisor"),
    # Rate floor discovered in the Jan-2026 production file: every rate
    # (daily/hourly/minute) uses MAX(basic, 7000). NOT in the policy manual.
    # Baseline = 0 (policy manual v2.0 / golden tests TC-001..036 use plain basic).
    # The Jan-2026 production file uses 7000 — set it per effective date once
    # HR/Finance confirm the rule. It is a parameter, never hard-coded.
    "P-RATE-MIN-BASE": Param("P-RATE-MIN-BASE", D(0), "EGP", None,
                             "Minimum basic used for rate calc; Jan-2026 production = 7000"),
    # BR-046: no negative entitlement. Production floors net at 0 and carries
    # the shortfall (see Dues_from_Last_Month). 1 = floor at zero, 0 = allow
    # negative so guards.py raises it as a CRITICAL issue instead.
    "P-NET-FLOOR-ZERO": Param("P-NET-FLOOR-ZERO", D(0), "flag", None,
                              "Floor net pay at zero (Jan-2026 production = 1)"),
    # Statutory scope (tax + social insurance) is OUT of the policy manual v2.0,
    # so it is OFF by default and the golden baseline is unaffected. The
    # Jan-2026 production parameter set turns it ON.
    "P-STATUTORY-ENABLED": Param("P-STATUTORY-ENABLED", D(0), "flag", None,
                                 "Compute employee SI + income tax (Jan-2026 production = 1)"),
    "P-SI-RATE": Param("P-SI-RATE", D("0.11"), "ratio", None,
                       "Employee social-insurance rate x insurance salary"),
    "P-TAX-EXEMPT": Param("P-TAX-EXEMPT", D(20000), "EGP/yr", None,
                          "Annual personal income-tax exemption"),
    # Company-borne tax (الضريبة على حساب الشركة). OFF by default so no existing
    # month moves until it is switched on with an effective date.
    # When on: the tax base stops deducting social insurance, the tax is grossed up
    # into its own base, and the bracket-exclusion matrix applies — matching the
    # reference sheet. A بدل الضريبة earning equal to the INCREASE is paid at the
    # same time, so the employee's net is identical to what it was before.
    # Charge the income tax figure supplied per employee for the month instead of
    # deriving it. OFF by default. Only takes effect where a figure was actually
    # imported for that employee — anyone missing from the import keeps the
    # derived tax rather than silently dropping to zero.
    "P-TAX-FROM-REFERENCE": Param("P-TAX-FROM-REFERENCE", D(0), "flag", None,
                                  "Charge the imported reference income tax "
                                  "(بدلات أخرى absorbs the difference, net is unchanged)"),
    "P-TAX-COMPANY-BORNE": Param("P-TAX-COMPANY-BORNE", D(0), "flag", None,
                                 "Employer bears the income tax: gross-up the base, "
                                 "do not deduct SI from it, and pay بدل الضريبة so "
                                 "net pay does not move"),
    # Engine 240 statutory config (2026). Read ONLY when the Brain-240 gate
    # (P-STAT-240, present only in Engine 240's overlay) is on, so Engine 210 is
    # unaffected. Editable via the Configuration Center; confirm per effective year.
    "P-TAX-EXEMPT-DISABILITY": Param("P-TAX-EXEMPT-DISABILITY", D(30000), "EGP/yr", None,
                                     "Annual tax exemption for registered disability (Engine 240)"),
    "P-SI-FLOOR": Param("P-SI-FLOOR", D(2700), "EGP", None,
                        "Minimum insurable wage, 2026 (Engine 240)"),
    "P-SI-CEIL": Param("P-SI-CEIL", D(16700), "EGP", None,
                       "Maximum insurable wage, 2026 (Engine 240)"),
    "P-SI-EMPLOYER-RATE": Param("P-SI-EMPLOYER-RATE", D("0.1875"), "ratio", None,
                                "Employer social-insurance share, 2026 (Engine 240)"),
    # Master switch for بدلات أخرى (the 240-210 gap). 0 = off, so no existing month
    # changes until it is switched on with an effective date.
    "P-OTHER-ALLOW-ENABLED": Param("P-OTHER-ALLOW-ENABLED", D(0), "flag", None,
                                   "Pay بدلات أخرى = engine 240 net - engine 210 net"),
    # Fixed per-employee lines, configurable without a code change. Set either to 0
    # to switch it off: 0 allowance leaves only the deduction, 0 deduction only the
    # allowance. At equal values the pair is net-neutral and purely presentational.
    "P-TRANSPORT-ALLOWANCE": Param("P-TRANSPORT-ALLOWANCE", D(0), "EGP", None,
                                   "Transport allowance — benefit in kind, paid but "
                                   "NOT taxed (بدل انتقال، بدل عيني)"),
    "P-FIXED-DEDUCTION": Param("P-FIXED-DEDUCTION", D(0), "EGP", None,
                               "Fixed deduction taken from every employee (خصم ثابت)"),
    "P-MEAL-BASE": Param("P-MEAL-BASE", D("30.00"), "EGP", None, "Normal meal allowance"),
    "P-MEAL-EXTRA-HOURS": Param("P-MEAL-EXTRA-HOURS", D(4), "hours", None, "Qualified extra hrs for extra meal (BR-008)"),
    "P-OT-DAY": Param("P-OT-DAY", D("1.35"), "x", "OP-001", "Day OT multiplier — golden-confirmed, awaiting signature"),
    "P-OT-NIGHT": Param("P-OT-NIGHT", D("1.70"), "x", "OP-001", "Night OT multiplier — golden-confirmed, awaiting signature"),
    "P-OT-HOLIDAY": Param("P-OT-HOLIDAY", D("2.00"), "x", None, "Friday/official holiday multiplier"),
    "P-PROD-PCT": Param("P-PROD-PCT", D("0.15"), "ratio", None, "Production incentive base %"),
    "P-MIN-WAGE": Param("P-MIN-WAGE", D("5500"), "EGP", "OP-007", "Minimum-wage target"),
    "P-PENALTY-CAP": Param("P-PENALTY-CAP", D(5), "days", None, "Monthly executed penalty cap"),
    "P-SICK-FACTOR": Param("P-SICK-FACTOR", D("0.25"), "ratio", None, "Sick leave = 1/4 daily rate/day"),
    "P-BREASTFEED-FACTOR": Param("P-BREASTFEED-FACTOR", D("1.35"), "x", "OP-002", "Current interpretation; blocked"),
    "P-ROUND-COMP": Param("P-ROUND-COMP", D(2), "decimals", None, "Component rounding"),
    "P-ROUND-NET": Param("P-ROUND-NET", D(2), "decimals", "OP-012", "Final net rounding — blocked"),
    # Day window 07:00–17:00; outside = night.
    "P-DAY-START": Param("P-DAY-START", D(7 * 60), "min", None, "Day OT window start (07:00)"),
    "P-DAY-END": Param("P-DAY-END", D(17 * 60), "min", None, "Day OT window end (17:00)"),
}


# ---------------------------------------------------------------------------
# Context-scoped overlay (payroll "brain" profiles).
# A brain calculates under its own parameter values WITHOUT mutating the global
# PARAMS. The overlay lives in a ContextVar, so it is isolated per thread / per
# async task and per request -- concurrent runs of different brains never leak
# into one another. This REPLACES the old save/set_value/restore hack.
# ---------------------------------------------------------------------------
_OVERLAY: contextvars.ContextVar = contextvars.ContextVar("tc_param_overlay", default=None)


class ParameterConfigError(Exception):
    """A parameter/overlay value is not valid configuration (e.g. non-numeric)."""


def value(key: str):
    ov = _OVERLAY.get()
    if ov is not None and key in ov:
        return ov[key]
    return PARAMS[key].value


def active_overlay() -> dict | None:
    """The parameter overrides in effect for the current context (or None)."""
    return _OVERLAY.get()


def get(key: str, default=None):
    """value() that returns `default` instead of raising for an unknown key.
    Use for optional, brain-only variables (e.g. BASIC_SALARY_MINIMUM_240) that
    exist only while a brain overlay is active."""
    ov = _OVERLAY.get()
    if ov is not None and key in ov:
        return ov[key]
    p = PARAMS.get(key)
    return p.value if p is not None else default


@contextmanager
def overlay(mapping: dict | None, reset: bool = False):
    """Scope a set of parameter overrides to the current context.

    Used to calculate under a specific brain profile, e.g.
    ``with params.overlay(brain.overlay, reset=True): calculate(...)``. Values
    are coerced with D() to match the registry; a non-numeric value raises
    ParameterConfigError rather than an opaque decimal error. Keys not present in
    PARAMS are allowed (brain-only variables such as BASIC_SALARY_MINIMUM_240)
    and are readable via value() while scoped.

    reset=True  -> a FRESH, ISOLATED scope: it does NOT inherit any ambient
                   overlay, so a brain calculation nested inside another brain's
                   overlay still reads the base registry for keys it does not
                   itself override (never the outer brain's values). This is the
                   correct mode for a brain-scoped run — even an EMPTY overlay
                   (Engine 210) then masks any ambient overlay.
    reset=False -> merge over the current overlay (inner wins). Used to LAYER a
                   profile over the base, e.g. the legacy-method recompute.
    """
    prev = _OVERLAY.get()
    if not reset and not mapping:
        yield                       # nothing to layer, not isolating -> transparent
        return
    merged = {} if reset else dict(prev or {})
    for k, v in (mapping or {}).items():
        try:
            # a rule may be a table (tax brackets): kept as given; scalars become Decimal
            merged[k] = v if isinstance(v, (list, tuple)) else D(v)
        except (ArithmeticError, ValueError, TypeError):
            raise ParameterConfigError(
                f"parameter overlay value {k!r}={v!r} is not numeric") from None
    token = _OVERLAY.set(merged)
    try:
        yield
    finally:
        _OVERLAY.reset(token)


# ---------------------------------------------------------------------------
# Configuration with governance (FR-033 / DP-02)
# Parameters are DATA and may be changed by an authorised user, but:
#   * a BLOCKED parameter cannot be changed until its open decision is signed;
#   * every change is versioned with an effective date, actor and reason;
#   * changes never touch a locked run — a new run version must be calculated.
# ---------------------------------------------------------------------------
from dataclasses import replace  # noqa: E402

HISTORY: list[dict] = []


class ParameterBlocked(Exception):
    """Attempt to change a parameter whose open decision is not signed."""


def set_value(key: str, new_value, effective_from: str, actor: str,
              reason: str = "", decision_signed: bool = False):
    """Change a parameter value. Returns the new Param.

    `decision_signed` must be True to change a BLOCKED parameter — the caller
    proves the OP-xxx decision was recorded with an effective date.
    """
    if key not in PARAMS:
        raise KeyError(f"unknown parameter '{key}'")
    p = PARAMS[key]
    if p.blocked_by and not decision_signed:
        raise ParameterBlocked(
            f"{key} is blocked by {p.blocked_by}; sign the decision first")
    old = p.value
    PARAMS[key] = replace(p, value=D(new_value))
    HISTORY.append({"key": key, "old": str(old), "new": str(D(new_value)),
                    "effective_from": effective_from, "actor": actor,
                    "reason": reason, "blocked_by": p.blocked_by})
    return PARAMS[key]


def history(key: str | None = None) -> list[dict]:
    return [h for h in HISTORY if key is None or h["key"] == key]


def reset_to_baseline() -> None:
    """Test helper — restore the documented baseline values."""
    for k, v in _BASELINE.items():
        PARAMS[k] = replace(PARAMS[k], value=v)
    HISTORY.clear()


_BASELINE = {k: p.value for k, p in PARAMS.items()}
