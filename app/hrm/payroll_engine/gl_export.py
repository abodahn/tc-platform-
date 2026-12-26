"""Accounting / GL integration — double-entry payroll journal (master prompt §29).

This is the DEEP posting module for §29 "Accounting Integration". It is distinct
from `finance.gl_summary`, which produces a lightweight balanced debit/credit
SUMMARY off the SALARIES_PAYABLE residual. This module instead emits an explicit,
per-employee, per-cost-center double-entry JOURNAL against a real chart of
accounts, with a trial balance that proves total debits == total credits.

Posting model (§29 "Generate balanced payroll journal entries"):

    EARNING / ADJUSTMENT   -> DEBIT  the mapped expense account
    DEDUCTION              -> CREDIT the mapped account
        income tax         ->   income-tax payable      (liability)
        employee SI        ->   SI payable (employee)   (liability)
        loan installment   ->   loan receivable         (asset, credit reduces it)
        premium card/other ->   other deductions payable(liability)
        attendance items   ->   salary/wages expense    (contra — reduces the cost)
    NET (earnings-deductions) -> CREDIT net-salary payable / bank clearing
    EMPLOYER SI (INFO)     -> DEBIT employer-SI expense + CREDIT SI payable (employer)

Why this always balances, per employee:
    sum(earning debits) == sum(deduction credits) + net           [net := E - D]
    employer SI is a self-balancing DR expense / CR payable pair
=> the whole run balances, and any cost-center partition of it balances too.

Everything is Decimal (money.D / money.money, ROUND_HALF_UP). The chart of
accounts and every component->account mapping is effective-dated CONFIG
(never scattered literals). Account codes below are a working default and are
flagged 'confirm/Finance-Legal sign-off' — the approved T&C chart of accounts
must replace them before production.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .ledger import EARNING, DEDUCTION, ADJUSTMENT, INFO, PayrollRun
from .money import D, money

# The employer social-insurance share rides on the run as an INFO component
# (calculator.py step 12): it is an employer COST, never part of net pay, so it
# is excluded from `counts_to_net` but MUST still be posted to the GL (§29).
EMPLOYER_SI_CODE = "EMPLOYER_SI"

COST_CENTER_UNASSIGNED = ""


# --------------------------------------------------------------------------- #
# Chart of accounts (effective-dated CONFIG — confirm/Finance-Legal sign-off)  #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Account:
    code: str
    name_ar: str
    name_en: str
    type: str          # ASSET | LIABILITY | EXPENSE | EQUITY


# code -> Account. A working default chart; the approved T&C COA replaces it.
ACCOUNTS: dict[str, Account] = {
    "5100": Account("5100", "مصروف الأجور والمرتبات", "Salary & wages expense", "EXPENSE"),
    "5110": Account("5110", "مصروف العمل الإضافي", "Overtime expense", "EXPENSE"),
    "5120": Account("5120", "مصروف بدل الوجبة", "Meal allowance expense", "EXPENSE"),
    "5130": Account("5130", "مصروف حافز الإنتاج", "Production incentive expense", "EXPENSE"),
    "5140": Account("5140", "مصروف فرق الحد الأدنى للأجر", "Minimum-wage adjustment expense", "EXPENSE"),
    "5150": Account("5150", "مصروف الرضاعة/الاحتياجات الخاصة", "Breastfeeding / special-needs expense", "EXPENSE"),
    "5160": Account("5160", "مصروف بدلات أخرى", "Other allowances expense", "EXPENSE"),
    "5180": Account("5180", "مصروف حصة صاحب العمل بالتأمينات", "Employer social-insurance expense", "EXPENSE"),
    "1300": Account("1300", "سلف العاملين (مدين)", "Employee loan receivable", "ASSET"),
    "2100": Account("2100", "صافي الأجور المستحقة/تسوية البنك", "Net salary payable / bank clearing", "LIABILITY"),
    "2110": Account("2110", "ضريبة كسب العمل المستحقة", "Income-tax payable", "LIABILITY"),
    "2120": Account("2120", "التأمينات المستحقة - حصة العامل", "Social-insurance payable (employee)", "LIABILITY"),
    "2125": Account("2125", "التأمينات المستحقة - حصة صاحب العمل", "Social-insurance payable (employer)", "LIABILITY"),
    "2130": Account("2130", "استقطاعات أخرى مستحقة", "Other deductions payable", "LIABILITY"),
}


@dataclass(frozen=True)
class ChartOfAccounts:
    """An effective-dated component->account mapping (master prompt §2/§29)."""
    version: str
    effective_from: date
    effective_to: date | None
    component_accounts: dict          # component code -> GL account code
    category_default: dict            # EARNING/ADJUSTMENT/DEDUCTION -> account
    net_payable: str
    employer_si_expense: str
    employer_si_payable: str
    legal_ref: str = "Master prompt §29 — Accounting Integration"
    note: str = "Default account codes — confirm/Finance-Legal sign-off"

    def covers(self, d: date) -> bool:
        return self.effective_from <= d and (self.effective_to is None or d <= self.effective_to)


# 2026 default chart-of-accounts mapping. Effective-dated CONFIG, not scattered
# literals; account codes pending Finance-Legal sign-off.
COA_VERSIONS: list[ChartOfAccounts] = [
    ChartOfAccounts(
        version="v1",
        effective_from=date(2026, 1, 1),
        effective_to=None,
        component_accounts={
            # ---- earnings -> expense debits ----
            "BASIC": "5100", "BASIC_MIN_ADJ": "5100",
            "OVERTIME": "5110", "OT_DAY": "5110", "OT_NIGHT": "5110", "OT_REST": "5110",
            "MEAL": "5120",
            "PROD_INCENTIVE": "5130", "PIECE_INCENTIVE": "5130", "ADD_INCENTIVE": "5130",
            "MIN_WAGE_ADJ": "5140",
            "BREASTFEED": "5150",
            "NET_SHORTFALL": "1300",     # advanced for the employee: a receivable, not an expense
            # ---- deductions -> credits ----
            "INCOME_TAX": "2110",
            "TAX_YEAR": "2110",          # year-end settlement: both ways on the tax payable
            "EMP_SI": "2120",
            "LOAN": "1300",              # loan receivable (asset) — credit reduces it
            "PREMIUM_CARD": "2130",
            "PENALTY": "2130",
            # attendance reductions -> contra to salary/wages expense (credit 5100)
            "PRORATION": "5100", "ABSENCE": "5100", "SICK": "5100",
            "PERMISSION": "5100", "LATE_SIMPLE": "5100", "UNPAID": "5100",
            "NON_WORKING": "5100", "DUES_LAST_MONTH": "5160",
        },
        # fallbacks when a code is not explicitly mapped
        category_default={EARNING: "5160", ADJUSTMENT: "5160", DEDUCTION: "2130"},
        net_payable="2100",
        employer_si_expense="5180",
        employer_si_payable="2125",
    ),
]


def _effective_coa(period: str | None) -> ChartOfAccounts:
    """Resolve the chart of accounts effective for a 'YYYY-MM' period.
    Falls back to the latest version when the period is missing/unparseable."""
    if period:
        try:
            y, m = period.split("-")[:2]
            d = date(int(y), int(m), 1)
            for coa in COA_VERSIONS:
                if coa.covers(d):
                    return coa
        except (ValueError, IndexError):
            pass
    return COA_VERSIONS[-1]


# --------------------------------------------------------------------------- #
# Journal lines                                                                #
# --------------------------------------------------------------------------- #
@dataclass
class JournalLine:
    account: str
    account_name_en: str
    debit: Decimal
    credit: Decimal
    cost_center: str
    employee_id: str
    component: str
    memo: str = ""

    def as_dict(self) -> dict:
        return {"account": self.account, "account_name": self.account_name_en,
                "debit": str(self.debit), "credit": str(self.credit),
                "cost_center": self.cost_center, "employee_id": self.employee_id,
                "component": self.component, "memo": self.memo}


def account_for(comp_map: dict, coa: ChartOfAccounts, code: str, category: str) -> str:
    """The account of one component; ADJ_OWED<id> gives back what NET_SHORTFALL advanced."""
    if code.startswith("ADJ_OWED"):
        code = "NET_SHORTFALL"
    return comp_map.get(code, coa.category_default.get(category, coa.category_default[DEDUCTION]))


def _acct_name(code: str) -> str:
    a = ACCOUNTS.get(code)
    return a.name_en if a else code


# --------------------------------------------------------------------------- #
# Configuration accessors (for the Configuration screen)                      #
# --------------------------------------------------------------------------- #
def chart_of_accounts() -> list[Account]:
    """The chart of accounts, sorted by code — for display and for the account
    picker in the GL configuration screen."""
    return [ACCOUNTS[c] for c in sorted(ACCOUNTS)]


def default_mapping(period: str | None = None) -> dict:
    """A copy of the effective component->account mapping for a period."""
    return dict(_effective_coa(period).component_accounts)


def coa_info(period: str | None = None) -> dict:
    """Effective chart-of-accounts metadata (version, dates, special accounts,
    legal reference, sign-off note) for the configuration header."""
    coa = _effective_coa(period)
    return {"version": coa.version, "effective_from": str(coa.effective_from),
            "effective_to": str(coa.effective_to) if coa.effective_to else "",
            "net_payable": coa.net_payable,
            "employer_si_expense": coa.employer_si_expense,
            "employer_si_payable": coa.employer_si_payable,
            "category_default": {k: v for k, v in coa.category_default.items()},
            "legal_ref": coa.legal_ref, "note": coa.note}


def journal_entries(run: dict[str, PayrollRun], mapping: dict | None = None,
                    cost_center_of=None) -> list[JournalLine]:
    """Balanced double-entry payroll journal for a whole run (§29).

    Args:
        run: the payroll run — a dict emp_code -> PayrollRun.
        mapping: optional overrides merged onto the effective component->account
            map (e.g. {"MEAL": "5121"}). CONFIG in, not scattered literals.
        cost_center_of: optional callable emp_code -> cost center, so the journal
            can be grouped per cost center / department / factory (§29).

    Returns a flat list of JournalLine such that, for the whole run and for every
    cost-center partition, total debits == total credits (see `trial_balance`).
    """
    # Resolve the effective chart of accounts from the run's period.
    period = next((r.period for r in run.values()), None)
    coa = _effective_coa(period)
    comp_map = {**coa.component_accounts, **(mapping or {})}
    cc_of = cost_center_of or (lambda _eid: COST_CENTER_UNASSIGNED)

    lines: list[JournalLine] = []
    for eid, r in run.items():
        center = cc_of(eid) or COST_CENTER_UNASSIGNED

        for c in r.components:
            # Employer SI: INFO (not counts_to_net) but a real employer cost that
            # must post BOTH an expense debit and a payable credit (§29).
            if c.code == EMPLOYER_SI_CODE and c.category == INFO:
                amt = money(c.amount)
                if amt == 0:
                    continue
                lines.append(JournalLine(coa.employer_si_expense,
                                         _acct_name(coa.employer_si_expense),
                                         amt, D(0), center, eid, c.code,
                                         "employer social-insurance expense"))
                lines.append(JournalLine(coa.employer_si_payable,
                                         _acct_name(coa.employer_si_payable),
                                         D(0), amt, center, eid, c.code,
                                         "employer social-insurance payable"))
                continue

            if not c.counts_to_net or c.amount == 0:
                continue

            amt = money(c.amount)
            if c.category in (EARNING, ADJUSTMENT):
                acct = account_for(comp_map, coa, c.code, EARNING)
                lines.append(JournalLine(acct, _acct_name(acct), amt, D(0),
                                         center, eid, c.code, c.label_en))
            elif c.category == DEDUCTION:
                acct = account_for(comp_map, coa, c.code, DEDUCTION)
                lines.append(JournalLine(acct, _acct_name(acct), D(0), amt,
                                         center, eid, c.code, c.label_en))

        # Net salary payable — the residual owed to the employee.
        net = money(r.net_before_floor)
        if net != 0:
            lines.append(JournalLine(coa.net_payable, _acct_name(coa.net_payable),
                                     D(0), net, center, eid, "NET_PAYABLE",
                                     "net salary payable"))
    return lines


# --------------------------------------------------------------------------- #
# Trial balance & grouping                                                     #
# --------------------------------------------------------------------------- #
def trial_balance(entries: list[JournalLine]) -> dict:
    """Prove the journal balances (§29 'Total debit = total credit').

    Returns total debit/credit, the balanced flag, and a per-account breakdown."""
    total_debit = money(sum((e.debit for e in entries), D(0)))
    total_credit = money(sum((e.credit for e in entries), D(0)))
    by_account: dict[str, dict] = {}
    for e in entries:
        row = by_account.setdefault(
            e.account, {"account": e.account, "account_name": _acct_name(e.account),
                        "debit": D(0), "credit": D(0)})
        row["debit"] += e.debit
        row["credit"] += e.credit
    accounts = []
    for code in sorted(by_account):
        row = by_account[code]
        accounts.append({"account": row["account"], "account_name": row["account_name"],
                         "debit": money(row["debit"]), "credit": money(row["credit"]),
                         "balance": money(row["debit"] - row["credit"])})
    return {"total_debit": total_debit, "total_credit": total_credit,
            "balanced": total_debit == total_credit,
            "difference": money(total_debit - total_credit), "accounts": accounts}


def group_by_cost_center(entries: list[JournalLine]) -> dict[str, dict]:
    """Partition the journal by cost center and return a trial balance for each
    (§29 'Cost-center journal / Department journal'). Every partition balances."""
    buckets: dict[str, list[JournalLine]] = {}
    for e in entries:
        buckets.setdefault(e.cost_center, []).append(e)
    return {center: trial_balance(bucket) for center, bucket in buckets.items()}


def net_payable_total(entries: list[JournalLine], mapping: dict | None = None,
                      period: str | None = None) -> Decimal:
    """The total credited to net-salary payable across the journal — must equal
    the run's total net pay (§29)."""
    coa = _effective_coa(period)
    net_acct = coa.net_payable
    return money(sum((e.credit for e in entries if e.account == net_acct
                      and e.component == "NET_PAYABLE"), D(0)))
