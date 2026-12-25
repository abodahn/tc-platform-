"""Component ledger & calculation trace (DP-03: ledger over mutable totals).

IMPLEMENTATION RULE: never store only the final net. Store every earning /
deduction line + its trace so the net is a DERIVED, reconciled result.

Each Component carries: category, amount, the rule/parameter versions that
produced it, an inputs->intermediates->result trace, and governance flags
(blocked rules are recorded but excluded from the production net).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .money import D, money

# Component categories
EARNING = "EARNING"
DEDUCTION = "DEDUCTION"
ADJUSTMENT = "ADJUSTMENT"   # e.g. minimum-wage top-up (earning-like)
INFO = "INFO"               # shown but not summed (e.g. base monthly salary)


@dataclass
class Component:
    code: str
    label_ar: str
    label_en: str
    category: str
    amount: Decimal
    rule_id: str = ""
    rule_version: str = "v1"
    param_refs: tuple[str, ...] = ()
    trace: dict = field(default_factory=dict)
    status: str = "OK"                 # OK | PENDING | REVIEW
    blocked_by: str | None = None      # e.g. "OP-002" -> excluded from prod net

    @property
    def blocked(self) -> bool:
        return self.blocked_by is not None

    @property
    def counts_to_net(self) -> bool:
        return (not self.blocked) and self.status == "OK" and self.category != INFO


@dataclass
class PayrollRun:
    employee_id: str
    period: str
    run_version: int
    components: list[Component]
    ruleset_version: str
    paramset_version: str
    build_version: str
    fingerprint: str = ""

    # --- derived totals (never stored as source of truth) ---
    def _sum(self, category: str) -> Decimal:
        return money(sum((c.amount for c in self.components
                          if c.category == category and c.counts_to_net), D(0)))

    @property
    def total_earnings(self) -> Decimal:
        return money(self._sum(EARNING) + self._sum(ADJUSTMENT))

    @property
    def total_deductions(self) -> Decimal:
        return self._sum(DEDUCTION)

    @property
    def net(self) -> Decimal:
        """BR-046: no negative entitlement. When P-NET-FLOOR-ZERO is on, the net
        is floored at zero (production behaviour) — the shortfall must then be
        carried forward, not written off. When off, a negative net is returned
        so guards.py raises it as a CRITICAL issue."""
        from .params import value
        raw = self.total_earnings - self.total_deductions
        if value("P-NET-FLOOR-ZERO") and raw < 0:
            return money(0)
        return money(raw)

    @property
    def net_before_floor(self) -> Decimal:
        return money(self.total_earnings - self.total_deductions)

    @property
    def floored_shortfall(self) -> Decimal:
        """Amount not paid because the net was floored at zero (carry-forward)."""
        from .params import value
        raw = self.net_before_floor
        return money(-raw) if (raw < 0 and value("P-NET-FLOOR-ZERO")) else money(0)

    @property
    def blocked_components(self) -> list[Component]:
        return [c for c in self.components if c.blocked]

    @property
    def held_components(self) -> list[Component]:
        return [c for c in self.components if c.status in ("PENDING", "REVIEW")]

    def reconciles(self) -> bool:
        """The net must equal the signed sum of the ledger lines that count to
        net. Compared against `net_before_floor`, because the BR-046 zero-floor
        is a deliberate policy adjustment, not an arithmetic error — the
        difference is reported as `floored_shortfall`."""
        recomputed = money(
            sum((c.amount for c in self.components
                 if c.counts_to_net and c.category in (EARNING, ADJUSTMENT)), D(0))
            - sum((c.amount for c in self.components
                   if c.counts_to_net and c.category == DEDUCTION), D(0))
        )
        return recomputed == self.net_before_floor


# Deductions that may wait for another month when the pay does not cover them. Tax, insurance and the
# value of days not worked are not in this list.
POSTPONABLE = ("FIXED_DEDUCTION", "LOAN", "MEDICAL_EXAM", "PREMIUM_CARD")


def fit_to_pay(run: PayrollRun) -> list[dict]:
    """BR-046: net pay never goes below zero. The last postponable deductions are cut to what the pay
    covers; what is still missing (insurance or tax on a month without pay) becomes one visible,
    untaxed line the company advances. Returns what the employee still owes:
    [{code, label_ar, label_en, amount}] — a cut LOAN is not in it, its own ledger keeps the balance."""
    short, owed = -run.net_before_floor, []
    for c in reversed(run.components):
        if short <= 0:
            break
        if c.category != DEDUCTION or not c.counts_to_net or not (c.code in POSTPONABLE or c.code.startswith("ADJ_")):
            continue
        cut = min(c.amount, short)
        if cut <= 0:
            continue
        c.amount, short = c.amount - cut, short - cut
        c.trace = dict(c.trace, not_covered_by_pay=str(cut))
        if c.code == "LOAN":
            if "remaining_balance" in c.trace:
                c.trace["remaining_balance"] = str(D(c.trace["remaining_balance"]) + cut)
        else:
            owed.append({"code": "CARRIED", "label_ar": c.label_ar, "label_en": c.label_en, "amount": str(cut)})
    if short > 0:
        ar, en = "مبلغ لم يغطه أجر الشهر (يُرحّل)", "Not covered by this month's pay (carried)"
        run.components.append(Component("NET_SHORTFALL", ar, en, ADJUSTMENT, money(short), "BR-046",
                                        trace={"note": "deductions above the month's pay; owed by the employee"}))
        owed.append({"code": "OWED", "label_ar": ar, "label_en": en, "amount": str(money(short))})
    return owed
