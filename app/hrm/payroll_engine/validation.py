"""Validation & control outcomes used by the intake/exception layer.

Each returns a structured outcome instead of silently guessing.

Implemented here: VR-001, VR-005, VR-015, VR-023, VR-024, BR-045, BR-048.
They back the control/negative golden cases TC-031..036.

Other validation rules live where they are enforced, not here:
  VR-002 basic > 0            -> guards.py / employee save / data profiler
  VR-012, VR-013              -> incentive.py (the matrices themselves)
  VR-016 loan <= balance      -> loans.py
  VR-018, VR-019              -> attendance.py / penalties.py
  VR-020, VR-021 penalty cap  -> penalties.py
  VR-022 min-wage >= 0        -> minimum_wage.py
  VR-025 register = financials-> reports.py / finance.py

NOT YET IMPLEMENTED (all optional in the FRS; enforce before go-live if the
business wants them):
  VR-003 hire date vs birth date   VR-004 shift from an approved list
  VR-006 daily hours cap           VR-007 holiday OT not also day/night
  VR-008 meal not more than double VR-009 breastfeeding max 1 hr/day
  VR-010 breastfeeding end date    VR-011 incentive % not above 15
  VR-014 absence+leave <= period   VR-017 permission within shift hours
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .money import D


@dataclass
class Outcome:
    ok: bool
    code: str          # ACCEPT | REJECT | PENDING | REVIEW | RETRO
    reason: str = ""


def validate_employee_id(employee_id) -> Outcome:
    """VR-001: employee number mandatory & unique (uniqueness checked upstream)."""
    if employee_id is None or str(employee_id).strip() == "":
        return Outcome(False, "REJECT", "VR-001 employee id missing")
    return Outcome(True, "ACCEPT")


def validate_overtime_hours(hours) -> Outcome:
    """VR-005: overtime hours cannot be negative."""
    if D(hours) < 0:
        return Outcome(False, "REJECT", "VR-005 negative overtime hours")
    return Outcome(True, "ACCEPT")


def validate_premium_batch(invoice_no, seen_invoices) -> Outcome:
    """VR-015 / BR-045: reject a duplicate invoice/period."""
    if invoice_no in seen_invoices:
        return Outcome(False, "REJECT", f"duplicate Premium invoice {invoice_no}")
    return Outcome(True, "ACCEPT")


def incentive_approval_gate(approved: bool) -> Outcome:
    """BR-048: unapproved incentive is held (PENDING), never paid."""
    if not approved:
        return Outcome(False, "PENDING", "BR-048 production approval = false")
    return Outcome(True, "ACCEPT")


def piece_incentive_guard(value) -> Outcome:
    """VR-023: a negative piece-incentive result is held for review."""
    if D(value) < 0:
        return Outcome(False, "REVIEW", "VR-023 negative piece incentive")
    return Outcome(True, "ACCEPT")


def post_lock_edit(is_locked: bool) -> Outcome:
    """VR-024: a locked period is edited only via a retroactive adjustment."""
    if is_locked:
        return Outcome(False, "RETRO", "VR-024 locked run -> retroactive adjustment")
    return Outcome(True, "ACCEPT")
