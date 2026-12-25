"""Finance outputs: payment file & GL summary (FR-028/029).

NON-NEGOTIABLE CONTROL: no payment file or GL output may be produced from an
unapproved or unlocked run. Both functions require a locked run state and
reconcile to the SAME component ledger as the register and payslips.

GL model (balanced by construction):
  EARNING/ADJUSTMENT : Debit  expense account      / Credit SALARIES_PAYABLE
  DEDUCTION          : Debit  SALARIES_PAYABLE     / Credit liability account
  => the residual credit on SALARIES_PAYABLE equals total net pay.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .ledger import EARNING, DEDUCTION, ADJUSTMENT, PayrollRun
from .money import D, money

LOCKED_STATES = ("Locked", "Released", "Closed")
SALARIES_PAYABLE = "2100"

# component_code -> account. Replace with the approved T&C chart of accounts.
DEFAULT_GL_MAP = {
    "BASIC": "5100", "OVERTIME": "5110", "MEAL": "5120",
    "PROD_INCENTIVE": "5130", "MIN_WAGE_ADJ": "5140", "BREASTFEED": "5150",
    "PRORATION": "5100", "ABSENCE": "5100", "SICK": "5100",
    "PERMISSION": "5100", "LATE_SIMPLE": "5100", "PENALTY": "5190",
    "LOAN": "2210", "PREMIUM_CARD": "2220",
}
DEFAULT_EXPENSE = "5100"
DEFAULT_LIABILITY = "2200"


class NotLockedError(PermissionError):
    """Raised when an output is requested from an unlocked/unapproved run."""


def _require_locked(state: str) -> None:
    if state not in LOCKED_STATES:
        raise NotLockedError(
            f"run state '{state}' is not locked; payment/GL output is forbidden "
            "from an unapproved or unlocked run")


@dataclass
class PaymentLine:
    employee_id: str
    name: str
    channel: str            # "account" | "card"
    account: str            # bank account number ("" for a salary card)
    national_id: str        # payee key for a salary card ("" for an account)
    bank_code: str
    bank_name: str
    amount: Decimal

    @property
    def payee_ref(self) -> str:
        """What the bank routes on: the account number, or the NATIONAL ID for
        an NBE salary card (which has no account number)."""
        return self.account if self.channel == "account" else self.national_id


def payment_file(runs: dict[str, PayrollRun], state: str, method: str = "BANK",
                 employees: dict | None = None) -> dict:
    """Bank/cash payment summary. Total MUST equal the locked net-pay total.

    Each line routes by ACCOUNT number, or — for an NBE salary card, which has no
    account number — by the employee's NATIONAL ID. An employee flagged
    `payment_blocked` (no valid destination) is EXCLUDED and reported separately;
    a salary card without a National ID is likewise held (it cannot be routed).
    """
    _require_locked(state)
    emps = employees or {}
    lines, blocked, cash = [], [], []
    for eid, run in runs.items():
        e = emps.get(eid, {})
        if run.net <= 0:
            continue                       # nothing to pay, nothing to hold
        if e.get("payment_blocked"):
            blocked.append({"employee_id": eid, "amount": str(run.net),
                            "reason": e.get("payment_block_reason") or "payment blocked"})
            continue
        if e.get("payment_method") == "cash":          # platform port: the cash sheet (P2.3 step 5)
            cash.append({"employee_id": eid, "name": e.get("name_ar") or e.get("name_en") or eid,
                         "amount": str(run.net)})
            continue
        is_card = e.get("payment_method") == "card"
        nid = str(e.get("national_id") or "")
        if is_card and not nid:            # a card MUST carry a National ID to route
            blocked.append({"employee_id": eid, "amount": str(run.net),
                            "reason": "salary card without a National ID"})
            continue
        lines.append(PaymentLine(
            employee_id=eid,
            name=e.get("name_ar") or e.get("name_en") or eid,
            channel="card" if is_card else "account",
            account="" if is_card else str(e.get("account_no") or e.get("bank_account") or ""),
            national_id=nid if is_card else "",
            bank_code=str(e.get("bank_code") or ""),
            bank_name=str(e.get("bank_name") or ""),
            amount=run.net))
    total = money(sum((l.amount for l in lines), D(0)))
    withheld = money(sum((D(b["amount"]) for b in blocked), D(0)))
    card_count = sum(1 for l in lines if l.channel == "card")
    cash_total = money(sum((D(c["amount"]) for c in cash), D(0)))
    return {"method": method, "count": len(lines), "total": total,
            "cash": cash, "cash_count": len(cash), "cash_total": cash_total,
            "account_count": len(lines) - card_count, "card_count": card_count,
            "blocked_count": len(blocked), "blocked_total": withheld,
            "blocked": blocked,
            "lines": [{"employee_id": l.employee_id, "name": l.name,
                       "channel": l.channel, "account": l.account,
                       "national_id": l.national_id, "payee_ref": l.payee_ref,
                       "bank_code": l.bank_code, "bank_name": l.bank_name,
                       "amount": str(l.amount)} for l in lines]}


def gl_summary(runs: dict[str, PayrollRun], state: str, mapping: dict | None = None,
               cost_centers: dict | None = None) -> dict:
    """Balanced debit/credit summary by component and cost center."""
    _require_locked(state)
    gl_map = {**DEFAULT_GL_MAP, **(mapping or {})}
    cc = cost_centers or {}
    entries: list[dict] = []

    for eid, run in runs.items():
        center = cc.get(eid, "")
        for c in run.components:
            if not c.counts_to_net or c.amount == 0:
                continue
            if c.category in (EARNING, ADJUSTMENT):
                acct = gl_map.get(c.code, DEFAULT_EXPENSE)
                entries.append({"account": acct, "cost_center": center,
                                "component": c.code, "debit": c.amount, "credit": D(0)})
                entries.append({"account": SALARIES_PAYABLE, "cost_center": center,
                                "component": c.code, "debit": D(0), "credit": c.amount})
            elif c.category == DEDUCTION:
                acct = gl_map.get(c.code, DEFAULT_LIABILITY)
                entries.append({"account": SALARIES_PAYABLE, "cost_center": center,
                                "component": c.code, "debit": c.amount, "credit": D(0)})
                entries.append({"account": acct, "cost_center": center,
                                "component": c.code, "debit": D(0), "credit": c.amount})

    total_debit = money(sum((e["debit"] for e in entries), D(0)))
    total_credit = money(sum((e["credit"] for e in entries), D(0)))
    payable_net = money(
        sum((e["credit"] for e in entries if e["account"] == SALARIES_PAYABLE), D(0))
        - sum((e["debit"] for e in entries if e["account"] == SALARIES_PAYABLE), D(0)))
    return {"entries": entries, "total_debit": total_debit, "total_credit": total_credit,
            "balanced": total_debit == total_credit, "payable_net": payable_net}
