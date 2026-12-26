"""Post-calculation run guards (BR-046, BR-050, VR-025).

A period must not be locked while critical issues remain. These guards run
after calculation and produce blocking/warning issues for the exception queue.
"""
from __future__ import annotations

from dataclasses import dataclass

from .ledger import PayrollRun
from .money import D, money

CRITICAL = "Critical"
WARNING = "Warning"
INFO = "Info"


@dataclass
class Issue:
    severity: str
    code: str
    employee_id: str
    message: str
    detail: str = ""            # the figure or line it names, shown beside the translated text

    @property
    def blocking(self) -> bool:
        return self.severity == CRITICAL


def check_run(run: PayrollRun) -> list[Issue]:
    issues: list[Issue] = []
    eid = run.employee_id

    if not run.reconciles():
        issues.append(Issue(CRITICAL, "VR-025", eid,
                            "net does not reconcile to the component ledger"))
    if run.net < 0:
        issues.append(Issue(CRITICAL, "BR-046", eid,
                            f"negative net pay ({run.net})", str(run.net)))
    for c in run.components:
        if c.category == "EARNING" and c.amount < 0 and c.counts_to_net:
            issues.append(Issue(CRITICAL, "BR-046", eid,
                                f"negative earning on {c.code} ({c.amount})", f"{c.code} {c.amount}"))
        if c.status == "REVIEW":
            issues.append(Issue(CRITICAL, "VR-023", eid,
                                f"{c.code} held for review", c.code))
        if c.status == "PENDING":
            issues.append(Issue(WARNING, "BR-048", eid,
                                f"{c.code} pending source approval — not paid", c.code))
        if c.blocked_by:
            issues.append(Issue(INFO, c.blocked_by, eid,
                                f"{c.code} blocked by open decision {c.blocked_by}"))
    return issues


def check_all(runs: dict) -> list[Issue]:
    out: list[Issue] = []
    for run in runs.values():
        out.extend(check_run(run))
    return out


def can_lock(runs: dict) -> tuple[bool, list[Issue]]:
    """BR-050: never lock a period while critical issues are unresolved."""
    issues = check_all(runs)
    blocking = [i for i in issues if i.blocking]
    return (not blocking), blocking
