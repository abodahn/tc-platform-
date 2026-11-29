"""T&C Payroll calculation kernel (deterministic, Decimal-only).

Blocked rules (OP-xxx) are computed in their configured mode for testing but
must not drive production amounts until signed. See docs/payroll/OPEN_DECISIONS.md.
"""
__version__ = "0.1.0"

# Ported into the platform (HR lane C, 2026-11-29) from the TC Payroll Test kernel
# (src/tc_payroll): calculation modules only. Nothing here reads a file, an env var or
# real data; parameter values come from hrm_pay_rules through params.overlay().
