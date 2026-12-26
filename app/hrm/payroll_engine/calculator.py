"""Payroll calculation orchestrator: EmployeeRunInput -> PayrollRun.

Executes component calculators in precedence order, writes a Component + trace
for each, derives the net from the ledger (never the reverse), and stamps a
deterministic run fingerprint. Blocked/held components are recorded but excluded
from the production net.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from decimal import Decimal

from . import __version__
from .money import D, money
from .params import PARAMS, value, get as param_get
from .ledger import Component, PayrollRun, EARNING, DEDUCTION, ADJUSTMENT, INFO
from .fingerprint import run_fingerprint
from . import rates, overtime, meal, attendance, penalties, incentive
from . import minimum_wage, breastfeeding, loans, tax, social_insurance

# Deductions that reduce TAXABLE income. Loans and Premium Card do NOT — they
# are paid out of net, not reductions of income. A prior-period clawback
# (DUES_LAST_MONTH negative) DOES reduce income: production nets it inside
# Total_Allowance, so the taxable base must fall by the same amount.
class _LowersTax(frozenset):
    """Deduction codes that lower taxable income. The recovery of an earlier month's overpayment does
    too once Finance activates P-RETRO-TAX: payroll then codes it ADJ_RETROTAX<id>."""
    def __contains__(self, code):
        return super().__contains__(code) or str(code).startswith("ADJ_RETROTAX")


ATTENDANCE_CODES = _LowersTax({"PRORATION", "ABSENCE", "SICK", "PERMISSION",
                               "LATE_SIMPLE", "PENALTY", "UNPAID", "NON_WORKING",
                               "DUES_LAST_MONTH"})

# Earnings that are paid but are NOT taxable income — a benefit in kind (بدل عيني)
# rather than wage. They are added to net and left out of the tax base, so the
# employee is not taxed on a reimbursement. Keep this list explicit: an allowance
# is taxable unless someone has decided it is not.
# OTHER_ALLOW is the gap between two NET figures — engine 240's net minus engine
# 210's net — and the 210 net was already struck after income tax. Taxing the gap
# again taxes the same money twice, and mathematically the two engines could then
# never meet: paying a gap of X while withholding X*rate always lands short. It is
# a net-to-net equaliser, so it is excluded from the base like a benefit in kind.
# TAX_ALLOWANCE is excluded for a different reason than the two above: it is not a
# benefit in kind, it IS taxable income. But the gross-up has already placed the
# whole tax inside its own base, so adding the allowance to `allowances` as well
# would count the same money twice and the fixed point would never be the one the
# reference sheet lands on.
class _NonTaxable(frozenset):
    """Earning codes outside the income-tax base. Money an employee spent for the company and gets
    back (ADJ_EXP_REIMB<id>, one code per claim) is not income."""
    def __contains__(self, code):
        return super().__contains__(code) or str(code).startswith("ADJ_EXP_REIMB")


# TAX_YEAR is income tax given back by the year-end settlement: not income.
NON_TAXABLE_EARNINGS = _NonTaxable({"TRANSPORT_ALLOW", "OTHER_ALLOW", "TAX_ALLOWANCE", "NET_SHORTFALL", "TAX_YEAR"})
# الإضافي يُسجَّل بشكلين: "OVERTIME" حين تُورَّد الفترات، وثلاثة أكواد مفصَّلة
# حين تُورَّد الساعات مصنَّفةً — وهو شكل الإنتاج. من استثنى الأول وحده لم يستثنِ
# شيئاً في الواقع.
OVERTIME_CODES = {"OVERTIME", "OT_DAY", "OT_NIGHT", "OT_REST"}
from .overtime import OTSegment, hm


@dataclass
class EmployeeRunInput:
    employee_id: str
    period: str
    basic_salary: Decimal
    join_day: int | None = None
    termination_day: int | None = None
    overtime_segments: list[tuple[str, str, bool]] = field(default_factory=list)
    meal_days: list = field(default_factory=list)          # total hours per eligible day
    prod_leave_days: int = 0
    prod_absence_days: int = 0
    prod_approved: bool = True
    absence_days: int = 0
    sick_days: int = 0
    permission_minutes: int = 0
    simple_late_minutes: int = 0
    lateness_pen_occurrences: int = 0
    absence_pen_occurrences: int = 0
    # platform port: penalty DAYS already decided upstream (attendance close + carry-in)
    penalty_days: Decimal = D(0)
    loan_installment: Decimal = D(0)
    loan_balance: Decimal = D(0)          # when set, deduction is capped at balance
    premium_card: Decimal = D(0)
    medical_exam: Decimal = D(0)          # كشف طبي — per-employee, per-month fee
    breastfeeding_eligible: bool = False
    breastfeeding_hours: Decimal = D(0)   # actual hours (production supplies these)
    # Jan-2026 imported min-wage top-up ("Difernt Minimum Wage" from the Minimum
    # sheet) — a per-employee allowance applied only under a no-floor (Old) method.
    minwage_topup: Decimal = D(0)
    # share of the month the minimum wage is owed for (1 = full month). None = the minimum-wage
    # rule is not signed yet: the line is shown but not paid (OP-007).
    min_wage_share: Decimal | None = None
    # بدلات أخرى: the per-employee (engine 240 net - engine 210 net) gap, computed by
    # the service and fed in. Floored at zero there, so it never reduces pay.
    other_allowance: Decimal = D(0)
    # Income tax taken from an external authority for this month instead of being
    # derived. None = derive it normally; a value = charge exactly that. Read only
    # when P-TAX-FROM-REFERENCE is on, so it can be carried on the record without
    # affecting any run until the parameter is switched on for a period.
    reference_tax: Decimal | None = None
    # Statutory: the insurance salary is a MASTER field, never derived from basic.
    insurance_salary: Decimal = D(0)
    # insurable-wage band (P-SI-FLOOR / P-SI-CEIL): None = Finance has not given the figure, no clamp
    si_floor: Decimal | None = None
    si_ceil: Decimal | None = None
    # Engine 240: a registered disability raises the annual tax exemption
    # (P-TAX-EXEMPT-DISABILITY). Default False -> ordinary exemption, no change.
    disabled: bool = False

    # ---- production-shaped inputs -------------------------------------------
    # The attendance system already classifies overtime, so it supplies HOURS
    # per category rather than raw punch times. Use these when the source has
    # no timestamps; `overtime_segments` still works when it does.
    ot_day_hours: Decimal = D(0)
    ot_night_hours: Decimal = D(0)
    ot_rest_hours: Decimal = D(0)
    meal_count: int = 0                   # meals earned; priced at P-MEAL-BASE
    unpaid_days: Decimal = D(0)
    non_working_days: Decimal = D(0)
    late_hours: Decimal = D(0)            # production reports lateness in hours
    prod_incentive_amount: Decimal = D(0)  # approved value from Production
    piece_incentive_amount: Decimal = D(0)  # approved value from IE
    additional_incentive: Decimal = D(0)  # vendor 'Additional Incentive' sheet (Sep-2026+), taxable
    dues_last_month: Decimal = D(0)       # carry-forward earning
    # True when Production/IE supplied the incentive values for this period.
    # The policy matrix must then NOT fire — a zero value means "no incentive
    # earned", not "fall back and compute 15% of basic".
    incentives_from_source: bool = False
    # APPROVED manual/retro adjustments only (FR-012). Each:
    # {code, label_ar, category: EARNING|DEDUCTION, amount, reason, id, retro}
    manual_adjustments: list = field(default_factory=list)


def calculate(inp: EmployeeRunInput, run_version: int = 1) -> PayrollRun:
    comps: list[Component] = []
    rule_versions: dict[str, str] = {}
    basic = D(inp.basic_salary)
    daily = rates.daily_rate(basic)

    def add(code, ar, en, cat, amount, rule_id, params=(), trace=None,
            status="OK", blocked_by=None):
        rule_versions[code] = f"{rule_id}:v1"
        comps.append(Component(code, ar, en, cat, money(amount), rule_id, "v1",
                               tuple(params), trace or {}, status, blocked_by))

    # 1. Basic entitlement
    add("BASIC", "الأجر الأساسي", "Basic entitlement", EARNING, basic, "BR-002",
        trace={"basic_salary": str(basic), "daily_rate": str(daily),
               "hourly_rate": str(rates.hourly_rate(basic))})

    # 1b. Engine 240 minimum-basic-salary floor (configurable; NO-OP under 210).
    #     The floor is read ONLY from the active brain overlay via params.get,
    #     which returns None when the key is absent — i.e. under Engine 210, or
    #     any run not configured with it. None => the whole block is skipped, no
    #     component is emitted, and Engine 210 output is byte-identical (all
    #     existing golden/reconcile tests unaffected).
    #
    #     When present and basic < floor, the paid basic is lifted to the floor
    #     with a TRANSPARENT, auditable EARNING top-up (floor - basic). The BASIC
    #     component is never mutated — the adjustment is an explicit ledger line
    #     with its own rule_id and param_refs, so the payslip and audit show
    #     exactly why the basic was raised.
    #
    #     Placed immediately after BASIC because: (a) it is conceptually part of
    #     the basic entitlement and reads next to it on the payslip; (b) it flows
    #     into the statutory taxable base computed in step 12 (the top-up IS
    #     taxable income); and (c) overtime (step 3) prices off the rate base, not
    #     the top-up, so OT is unchanged wherever the top-up sits.
    #
    #     PRORATION COHERENCE (finding #6): the top-up is NOT a flat full-month
    #     amount — it is PRORATED by the same worked-day proportion that reduces
    #     the basic. Proration/absence/unpaid/non-working all price off the REAL
    #     (un-floored) daily rate, so a flat full-month top-up on a partial base
    #     would overpay a partial-month joiner/leaver (full floor top-up + only a
    #     partial base). Instead the whole monthly floor entitlement (basic +
    #     top-up == floor) is reduced by the same worked-day proportion: a
    #     half-month below-floor joiner gets ~half the top-up, and
    #     BASIC + top-up - (those day deductions) == floor x worked_fraction.
    days_month = D(value("P-DAYS-MONTH"))
    # Compute join/leave proration days ONCE — reused by the floor top-up here
    # and by the PRORATION line (step 2) so both price off the same days.
    proration_nonworking = rates.nonworking_days(inp.join_day, inp.termination_day)
    floor_240 = param_get("BASIC_SALARY_MINIMUM_240", None)
    # Finding #8: guard on basic > 0. A zero/blank/negative basic is a DATA ERROR
    # (surfaced by validation/guards), never a floor candidate — without this
    # guard a 0 basic manufactures a full 7,000 salary from nothing (BASIC=0,
    # top-up=7,000, NET=7,000) and passes the lock gate. Keep the
    # `floor_240 is None` short-circuit so Engine 210 (key absent) is a strict
    # NO-OP and byte-identical.
    if floor_240 is not None and basic > 0 and D(floor_240) > basic:
        # Full-daily-rate non-entitlement days: exactly the days that price off
        # the real daily rate elsewhere (join/leave proration, absence, unpaid,
        # non-working). Sick days are 1/4-rate (partial entitlement) and are
        # deliberately NOT counted here.
        nonentitled = (D(proration_nonworking) + D(inp.absence_days)
                       + D(inp.unpaid_days) + D(inp.non_working_days))
        worked_fraction = (days_month - nonentitled) / days_month
        if worked_fraction < 0:
            worked_fraction = D(0)      # fully non-entitled -> no floor top-up
        topup = money((D(floor_240) - basic) * worked_fraction)
        add("BASIC_MIN_ADJ", "فرق الحد الأدنى للأساسي",
            "Minimum basic-salary top-up", EARNING,
            topup, "BR-240-MIN", ("BASIC_SALARY_MINIMUM_240",),
            {"basic_salary": str(basic), "minimum_basic": str(D(floor_240)),
             "full_topup": str(money(D(floor_240) - basic)),
             "nonentitled_days": str(nonentitled),
             "worked_fraction": str(worked_fraction),
             "topup": str(topup),
             "note": "Engine 240 statutory minimum applied to the BASIC salary; "
                     "the basic is effectively raised to the floor via a "
                     "transparent top-up (BASIC is never mutated), PRORATED by "
                     "the same worked-day proportion as the basic."})
        # POLICY-PENDING (documented only; behaviour deliberately NOT changed):
        #   * finding #7 — whether this floor ALSO lifts overtime/derived rates
        #     (P-RATE-MIN-BASE) is a separate policy call; Engine 240 keeps
        #     P-RATE-MIN-BASE = 0, so OT/lateness still price off the real basic.
        #   * finding #9 — the interaction between this BASIC_MIN_ADJ (floor on
        #     the basic) and MIN_WAGE_ADJ (floor on net earnings, blocked by
        #     OP-007) must be signed before Engine 240 goes to production.

    # 2. Proration (joiner and/or leaver)
    if proration_nonworking:
        add("PRORATION", "خصم أيام عدم الاستحقاق", "Proration (join/leave)", DEDUCTION,
            rates.proration_deduction(basic, proration_nonworking), "PF-013..014",
            ("P-DAYS-MONTH",),
            {"join_day": inp.join_day, "termination_day": inp.termination_day,
             "nonworking_days": proration_nonworking, "daily_rate": str(daily)})

    # 3. Overtime (OP-001 golden-confirmed; signature pending)
    if inp.overtime_segments:
        segs = [OTSegment(hm(s), hm(e), hol) for (s, e, hol) in inp.overtime_segments]
        add("OVERTIME", "الأجر الإضافي", "Overtime", EARNING,
            overtime.overtime_amount(basic, segs), "PF-005..007",
            ("P-OT-DAY", "P-OT-NIGHT", "P-OT-HOLIDAY"),
            {"segments": inp.overtime_segments, "note": "OP-001 golden-confirmed, signature pending"})

    # 3b. Overtime supplied as pre-classified HOURS (production shape)
    if D(inp.ot_day_hours) or D(inp.ot_night_hours) or D(inp.ot_rest_hours):
        hourly = rates.hourly_rate(basic)
        for code, ar, en, hrs, factor, pkey in (
            ("OT_DAY", "الإضافي النهاري", "Overtime day", inp.ot_day_hours,
             value("P-OT-DAY"), "P-OT-DAY"),
            ("OT_NIGHT", "الإضافي الليلي", "Overtime night", inp.ot_night_hours,
             value("P-OT-NIGHT"), "P-OT-NIGHT"),
            ("OT_REST", "إضافي الراحة/العطلات", "Overtime rest/holiday",
             inp.ot_rest_hours, value("P-OT-HOLIDAY"), "P-OT-HOLIDAY"),
        ):
            if D(hrs) > 0:
                add(code, ar, en, EARNING, D(hrs) * hourly * factor,
                    "PF-005..007", (pkey,),
                    {"hours": str(D(hrs)), "hourly_rate": str(money(hourly)),
                     "factor": str(factor),
                     "rate_base": str(money(rates.rate_base(basic)))})

    # 3c. Approved incentive values imported from Production / IE
    if D(inp.prod_incentive_amount) > 0:
        add("PROD_INCENTIVE", "حافز الإنتاج", "Production incentive", EARNING,
            inp.prod_incentive_amount, "BR-017/018", (),
            {"note": "approved value imported from Production"})
    if D(inp.piece_incentive_amount) > 0:
        add("PIECE_INCENTIVE", "حافز القطعة", "Piece incentive", EARNING,
            inp.piece_incentive_amount, "PF-009", (),
            {"note": "approved value imported from IE; OP-006 offset undefined"})
    if D(inp.additional_incentive) > 0:
        add("ADD_INCENTIVE", "حافز إضافي", "Additional incentive", EARNING,
            inp.additional_incentive, "PF-009", (),
            {"note": "vendor 'Additional Incentive' sheet; taxable"})
    # Carry-forward from the prior period. PRODUCTION EVIDENCE: this value can
    # be NEGATIVE (a clawback), so it is signed — a negative carry-forward is
    # recorded as a DEDUCTION, never as a negative earning (BR-046).
    if D(inp.dues_last_month) > 0:
        add("DUES_LAST_MONTH", "فروق شهر سابق (مستحق)", "Dues from last month",
            EARNING, inp.dues_last_month, "BR-047", (),
            {"note": "carry-forward due TO the employee from the prior period"})
    elif D(inp.dues_last_month) < 0:
        add("DUES_LAST_MONTH", "فروق شهر سابق (مسترد)", "Dues from last month (clawback)",
            DEDUCTION, -D(inp.dues_last_month), "BR-047", (),
            {"note": "carry-forward recovered FROM the employee (prior-period overpayment)"})

    # 4. Meal — either per-day hours, or a count supplied by attendance
    if D(inp.meal_count) > 0:
        add("MEAL", "بدل الوجبة", "Meal allowance", EARNING,
            D(inp.meal_count) * value("P-MEAL-BASE"), "BR-006..008",
            ("P-MEAL-BASE",),
            {"meals": str(inp.meal_count), "rate": str(value("P-MEAL-BASE"))})
    elif inp.meal_days:
        total = sum((meal.meal_allowance(h) for h in inp.meal_days), D(0))
        add("MEAL", "بدل الوجبة", "Meal allowance", EARNING, total, "BR-006..008",
            ("P-MEAL-BASE",), {"days": inp.meal_days})

    # 5. Production incentive via the leave/absence/mixed matrices (policy shape).
    #    Skipped when an approved value was imported above.
    inc = incentive.production_incentive(basic, inp.prod_leave_days, inp.prod_absence_days,
                                         inp.prod_approved)
    if inp.incentives_from_source:
        pass          # Production/IE are authoritative; zero means zero earned
    elif inc.status == "OK":
        add("PROD_INCENTIVE", "حافز الإنتاج", "Production incentive", EARNING,
            inc.amount, "BR-017..030", ("P-PROD-PCT",),
            {"base": str(inc.base), "rule": inc.rule,
             "leave_days": inp.prod_leave_days, "absence_days": inp.prod_absence_days})
    else:  # PENDING (approval missing) or REVIEW (uncovered combo) -> held
        add("PROD_INCENTIVE", "حافز الإنتاج", "Production incentive", EARNING, D(0),
            "BR-048", ("P-PROD-PCT",),
            {"base": str(inc.base), "rule": inc.rule, "held": True},
            status=inc.status)

    # 6. Attendance deductions
    if inp.absence_days:
        add("ABSENCE", "خصم الغياب", "Absence deduction", DEDUCTION,
            attendance.absence_deduction(basic, inp.absence_days), "BR-031",
            ("P-DAYS-MONTH",), {"days": inp.absence_days, "daily_rate": str(daily)})
    if D(inp.unpaid_days) > 0:
        add("UNPAID", "خصم الإجازة بدون مرتب", "Unpaid leave", DEDUCTION,
            attendance.unpaid_leave_deduction(basic, inp.unpaid_days), "BR-032",
            ("P-DAYS-MONTH",), {"days": str(D(inp.unpaid_days)),
                                "daily_rate": str(money(daily))})
    if D(inp.non_working_days) > 0:
        add("NON_WORKING", "خصم أيام عدم العمل", "Non-working days", DEDUCTION,
            money(daily * D(inp.non_working_days)), "BR-043",
            # the rate belongs in the trace exactly as ABSENCE/UNPAID carry it —
            # without it the payslip shows a total with no way to check the arithmetic,
            # and this rate is floored at P-RATE-MIN-BASE so it can exceed basic/30
            ("P-DAYS-MONTH",), {"days": str(D(inp.non_working_days)),
                                "daily_rate": str(money(daily))})
    if inp.sick_days:
        # RAW sick days in; the engine applies the 25% factor (BR-033)
        add("SICK", "خصم الإجازة المرضية", "Sick leave deduction", DEDUCTION,
            attendance.sick_leave_deduction(basic, inp.sick_days), "BR-033",
            ("P-SICK-FACTOR",), {"raw_days": str(D(inp.sick_days)),
                                 "factor": str(value("P-SICK-FACTOR")),
                                 "note": "25% of a day per raw sick day"})
    if inp.permission_minutes:
        add("PERMISSION", "خصم الأذونات", "Permission deduction", DEDUCTION,
            attendance.permission_deduction(basic, inp.permission_minutes), "BR-034",
            trace={"minutes": inp.permission_minutes})
    if D(inp.late_hours) > 0:
        # production reports lateness in HOURS, charged at the hourly rate
        add("LATE_SIMPLE", "خصم التأخير", "Lateness", DEDUCTION,
            D(inp.late_hours) * rates.hourly_rate(basic), "PF-012", (),
            {"hours": str(D(inp.late_hours)),
             "hourly_rate": str(money(rates.hourly_rate(basic)))})
    elif inp.simple_late_minutes:
        add("LATE_SIMPLE", "خصم التأخير", "Simple lateness", DEDUCTION,
            attendance.simple_lateness_deduction(basic, inp.simple_late_minutes), "PF-012",
            trace={"minutes": inp.simple_late_minutes})

    # 7. Penalties (executed days x daily rate; OP-009/010 interaction pending)
    total_pen = D(inp.penalty_days or 0)
    for i in range(1, inp.lateness_pen_occurrences + 1):
        total_pen += penalties.lateness_penalty_days(i)
    for i in range(1, inp.absence_pen_occurrences + 1):
        total_pen += penalties.absence_penalty_days(i)
    if total_pen > 0:
        ex = penalties.apply_monthly_cap(total_pen)
        add("PENALTY", "جزاءات", "Disciplinary penalty", DEDUCTION,
            daily * ex.executed_days, "BR-036..042", ("P-PENALTY-CAP",),
            {"total_days": str(ex.total_days), "executed_days": str(ex.executed_days),
             "carried_days": str(ex.carried_days),
             "note": "OP-009/010 interaction pending"})

    # 8. Loans (installment; OP-011 basis pending) & Premium Card
    if D(inp.loan_installment) > 0:
        if D(inp.loan_balance) > 0:
            cap = param_get("P-LOAN-CAP", None)          # share of basic; what is over it waits for next month
            ld = loans.installment_for(inp.loan_balance, inp.loan_installment, basic, cap)
            add("LOAN", "خصم السلفة", "Loan installment", DEDUCTION, ld.amount, "VR-016",
                ("P-LOAN-CAP",) if cap is not None else (), trace={"installment": str(D(inp.loan_installment)),
                       "opening_balance": str(D(inp.loan_balance)),
                       "remaining_balance": str(ld.remaining_balance),
                       "capped_by": ld.capped_by,
                       "note": "no loan ceiling set" if cap is None else f"ceiling {D(cap)} x basic"})
        else:
            add("LOAN", "خصم السلفة", "Loan installment", DEDUCTION, inp.loan_installment,
                "VR-016", trace={"note": "no opening balance supplied; OP-011 basis pending"})
    if D(inp.premium_card) > 0:
        add("PREMIUM_CARD", "خصم Premium Card", "Premium Card", DEDUCTION,
            inp.premium_card, "BR-045", trace={})
    # Medical examination fee. Appears only for an employee who has an amount for
    # the month — a zero produces no line at all rather than a 0.00 row, which is
    # how every other optional deduction on the slip behaves.
    if D(inp.medical_exam) > 0:
        add("MEDICAL_EXAM", "كشف طبي", "Medical examination", DEDUCTION,
            inp.medical_exam, "BR-047", trace={})

    # 9. Breastfeeding — OP-002 ANSWERED by the Jan-2026 production file:
    #    it IS an additional earning = hours x hourly x 1.35 (exact on 7,056).
    #    The production column also carries the Special_Needs_5% entitlement.
    if D(inp.breastfeeding_hours) > 0:
        add("BREASTFEED", "ساعة الرضاعة / احتياجات خاصة",
            "Breastfeeding / special needs", EARNING,
            D(inp.breastfeeding_hours) * rates.breastfeeding_hourly_rate(basic) * D(value("P-BREASTFEED-FACTOR")),
            "PF-004", ("P-BREASTFEED-FACTOR", "P-BREASTFEED-HOURS-DAY"),
            {"hours": str(D(inp.breastfeeding_hours)), "factor": str(D(value("P-BREASTFEED-FACTOR"))),
             "note": "hours x hourly x P-BREASTFEED-FACTOR (1.35 confirmed on Jan-2026 production)"})
    elif inp.breastfeeding_eligible:
        add("BREASTFEED", "ساعة الرضاعة", "Breastfeeding hour", EARNING,
            breastfeeding.breastfeeding_earning(basic, breastfeeding.EARNING),
            "PF-004", ("P-BREASTFEED-FACTOR",),
            {"mode": "EARNING", "note": "BLOCKED until OP-002"}, blocked_by="OP-002")

    # 9b. بدلات أخرى — the per-employee gap between the two engines, supplied by the
    #     caller (the service runs the other brain first; the calculator never runs
    #     itself recursively). It is an ALLOWANCE, so it lands in earnings ahead of
    #     the statutory steps and therefore inside the income-tax base, exactly like
    #     every other allowance. A negative gap is not paid as a negative allowance —
    #     the service floors it — so this only ever adds.
    if D(inp.other_allowance) > 0:
        add("OTHER_ALLOW", "بدلات أخرى", "Other allowances", EARNING,
            D(inp.other_allowance), "BR-OTHER-ALLOW", trace={
                "note": "الفرق بين المحرك 240 والمحرك 210 / gap between engine 240 and 210"})
    elif D(inp.other_allowance) < 0:
        # الفجوة سالبة: المحرك 210 يدفع أكثر من 240 وحده. قرار العميل أن الصافيين
        # متساويان، فالفارق يُسحب. يظهر خصماً مستقلاً لا بدلاً بالسالب: سطر
        # «بدلات أخرى -236.42» على قسيمة يقرؤها عامل بلاغٌ مضلِّل، والخصم المسمّى
        # بصراحة يمكن سؤاله عنه. ليس من ATTENDANCE_CODES فلا يمسّ وعاء الضريبة —
        # وهو ما يبقي الضريبة المُقَرّة من المصلحة كما هي.
        add("NET_CAP_ADJ", "تسوية إلى صافي المحرك 240", "Net cap adjustment",
            DEDUCTION, -D(inp.other_allowance), "BR-OTHER-ALLOW", trace={
                "note": "صافي 210 تجاوز صافي 240 فسُحب الفارق / "
                        "210 net exceeded the 240 net; the surplus is withdrawn"})

    # 9c. Fixed configurable lines. Both default to 0 so no month changes until the
    #     value is set with an effective date; equal values are net-neutral.
    transport = D(value("P-TRANSPORT-ALLOWANCE"))
    if transport > 0:
        add("TRANSPORT_ALLOW", "بدل انتقال", "Transport allowance", EARNING,
            transport, "BR-TRANSPORT", ("P-TRANSPORT-ALLOWANCE",),
            {"note": "بدل عيني — يُصرف ولا يدخل وعاء الضريبة / "
                     "benefit in kind: paid, excluded from the tax base"})
    fixed_ded = D(value("P-FIXED-DEDUCTION"))
    if fixed_ded > 0:
        # Shown as بدل انتقال on BOTH sides: the employee is credited the
        # allowance and it is recovered because transport is provided in kind, so
        # the pair nets to zero on the slip while remaining visible.
        add("FIXED_DEDUCTION", "بدل انتقال", "Transport allowance (in kind)", DEDUCTION,
            fixed_ded, "BR-FIXED-DED", ("P-FIXED-DEDUCTION",),
            {"note": "مبلغ ثابت قابل للضبط / configurable fixed amount"})

    # 10. Minimum wage — "Difernt Minimum Wage" / فرق الحد الأدنى.
    #   (a) Jan-2026 IMPORTED per-employee top-up (from the Minimum sheet): a KNOWN
    #       allowance the retired (no-floor) method applied to lift a below-minimum
    #       basic. Applied ONLY when there is no rate floor (P-RATE-MIN-BASE == 0):
    #       the New method's 7,000 floor already provides the minimum, so applying
    #       it there would double-count. This counts to net (ADJUSTMENT, unblocked).
    #   (b) otherwise the formula-based net-floor adjustment — still BLOCKED (OP-007).
    mw_topup = D(inp.minwage_topup)
    if mw_topup > 0 and D(value("P-RATE-MIN-BASE")) == 0:
        add("MIN_WAGE_ADJ", "فرق الحد الأدنى", "Minimum-wage top-up", ADJUSTMENT,
            mw_topup, "BR-MINWAGE-2026", ("P-RATE-MIN-BASE",),
            {"source": "Jan-2026 Minimum sheet (imported per-employee value)",
             "note": "applied only when there is no rate floor (retired method)"})
    else:
        # الأساس المؤهَّل = الاستحقاقات المحتسبة ناقصَ الإضافي، ولا تُطرح منه
        # الخصومات. عيبان كانا هنا:
        #   (١) الاستثناء على "OVERTIME" وحده، والإنتاج يسجّل الإضافي بأكواد
        #       OT_DAY/OT_NIGHT/OT_REST — فلم يُستثنَ إضافيُّ 3,234 موظفاً.
        #   (٢) طرحُ الخصومات، وهو ما تنفيه قاعدة الوحدة صراحةً: الحد الأدنى
        #       يُقاس على الأجر لا على ما يبقى بعد الضريبة والتأمين والسلفة —
        #       وإلا حُسب من عليه سلفةٌ تحت الحد وهو فوقه أجراً.
        active_earn = money(sum((c.amount for c in comps
                                 if c.category == EARNING and c.counts_to_net
                                 and c.code not in OVERTIME_CODES), D(0)))
        ot_amount = money(sum((c.amount for c in comps
                               if c.code in OVERTIME_CODES), D(0)))
        active_ded = money(sum((c.amount for c in comps
                                if c.category == DEDUCTION and c.counts_to_net), D(0)))
        eligible_base = active_earn
        signed = inp.min_wage_share is not None
        # the base is the full-month basic (absence and proration are separate deductions), so the
        # gap is found on the full month and paid for the share of it that was owed
        adj = minimum_wage.minimum_wage_adjustment(eligible_base) * (D(inp.min_wage_share) if signed else 1)
        add("MIN_WAGE_ADJ", "فرق الحد الأدنى", "Minimum-wage adjustment", ADJUSTMENT,
            adj, "PF-010", ("P-MIN-WAGE",),
            {"eligible_base": str(eligible_base), "overtime_excluded": str(ot_amount),
             "deductions_not_subtracted": str(active_ded),
             "note": "" if signed else "BLOCKED until OP-007/008"}, blocked_by=None if signed else "OP-007")

    # 11. Approved manual / retroactive adjustments (FRS sequence step 11 —
    #     after minimum wage). Only APPROVED items are ever passed in here.
    for a in inp.manual_adjustments:
        code = str(a.get("code") or "ADJ").upper()
        cat = a.get("category", EARNING)
        add(f"ADJ_{code}", a.get("label_ar") or "تعديل يدوي",
            a.get("label_en") or "Manual adjustment",
            DEDUCTION if cat == DEDUCTION else EARNING,
            D(a.get("amount", 0)), "BR-047",
            trace={"reason": a.get("reason", ""), "adjustment_id": a.get("id", ""),
                   "retro": bool(a.get("retro")),
                   "original_period": a.get("original_period") or "",
                   "maker": a.get("maker_id", ""), "checker": a.get("checker_id", "")})

    # 12. Statutory: employee social insurance, then income tax.
    #     Order matters — tax is computed on (allowances - SI - attendance
    #     deductions); loans/Premium are NOT deducted from taxable income.
    #     Verified 7056/7056 against the Jan-2026 production file.
    #
    #     التأمين والضريبة حارسان منفصلان عمداً. كانا شرطاً واحداً، فكان من أجره
    #     التأميني صفر يفلت من **الاثنين** معاً — ولا سند لذلك: انعدام الأجر
    #     التأميني يمنع الاشتراك التأميني، ولا يعفي أحداً من ضريبة كسب العمل.
    #     ظهر الأثر في يوليو 2026: ستة موظفين لهم ضريبة في إقرار مصلحة الضرائب
    #     والنظام يحسبها صفراً — 29,088.97 جنيهاً غير محصَّلة في شهر واحد.
    #     بلا أجر تأميني تكون حصة العامل صفراً، فيصير وعاء الضريبة
    #     (الاستحقاقات − صفر − خصومات الحضور) — وهو الصحيح لا استثناء.
    if value("P-STATUTORY-ENABLED"):
        # Engine 240 gate: present only in Engine 240's overlay. When on, apply the
        # 2026 statutory band to SI (floor/ceiling + employer share) and the
        # high-income bracket-exclusion matrix + disability exemption to tax.
        # When off (Engine 210), the verified Jan-2026 behaviour is byte-identical.
        labor240 = bool(param_get("P-STAT-240", 0))
        si_floor = param_get("P-SI-FLOOR", None) if labor240 else inp.si_floor
        si_ceil = param_get("P-SI-CEIL", None) if labor240 else inp.si_ceil
        band = (("P-SI-FLOOR",) if inp.si_floor is not None else ()) + (("P-SI-CEIL",) if inp.si_ceil is not None else ())
        emp_si = D(0)
        if D(inp.insurance_salary) > 0:
            emp_si = social_insurance.employee_si(inp.insurance_salary,
                                                  value("P-SI-RATE"),
                                                  si_floor, si_ceil)
            si_note = ("11% x insurance salary within the 2026 band"
                       if labor240 else
                       "11% x insurance salary (master field, not basic)")
            add("EMP_SI", "التأمينات الاجتماعية", "Social insurance", DEDUCTION,
                emp_si, "STAT-SI", ("P-SI-RATE",) + band,
                {"insurance_salary": str(D(inp.insurance_salary)),
                 "insurable_base": str(social_insurance.insurable_base(
                     inp.insurance_salary, si_floor, si_ceil)),
                 "rate": str(value("P-SI-RATE")), "note": si_note})

            # Employer SI share: employer cost, NOT part of net pay. Emitted whenever the
            # rate has a value (platform port: engine 210 runs in production, and the GL
            # / NOSI files / employer cost need the share; its rule status governs it).
            er_rate = param_get("P-SI-EMPLOYER-RATE", None)
            if er_rate is not None:
                add("EMPLOYER_SI", "حصة صاحب العمل بالتأمينات",
                    "Employer social insurance",
                    INFO, social_insurance.employer_si(inp.insurance_salary, er_rate,
                                                       si_floor, si_ceil),
                    "STAT-SI-ER", ("P-SI-EMPLOYER-RATE",) + band,
                    {"rate": str(D(er_rate)),
                     "note": "employer cost, not deducted from net"})

        # Benefits in kind are paid but not taxed, so they are excluded from the
        # base here rather than netted off elsewhere — the employee still receives
        # them in full, they simply do not raise taxable income.
        allowances = money(sum((c.amount for c in comps
                                if c.category in (EARNING, ADJUSTMENT) and c.counts_to_net
                                and c.code not in NON_TAXABLE_EARNINGS), D(0)))
        attendance_ded = money(sum((c.amount for c in comps
                                    if c.category == DEDUCTION and c.counts_to_net
                                    and c.code in ATTENDANCE_CODES), D(0)))
        # 0 = off, 1 = visible بدل الضريبة, 2 = employer cost hidden off the slip
        borne_mode = int(D(param_get("P-TAX-COMPANY-BORNE", 0)))
        company_borne = borne_mode > 0
        # An imported figure wins over both. بدلات أخرى is defined as
        # (engine-240 net - engine-210 net) and engine 240 charges no tax, so
        # raising the tax here lowers the 210 net by exactly that much and the
        # allowance grows by the same amount on the next refresh — net pay is
        # unchanged without anything here having to arrange it.
        use_reference = (D(param_get("P-TAX-FROM-REFERENCE", 0)) > 0
                         and inp.reference_tax is not None)
        if use_reference:
            company_borne = False
        if use_reference:
            derived = tax.tax_breakdown(allowances, emp_si, value("P-TAX-EXEMPT"),
                                        attendance_ded)
            ref = money(inp.reference_tax)
            tb = dict(derived, monthly_tax=ref, annual_tax=ref * 12)
            tax_note = ("reference tax for the month; derived would have been "
                        + str(derived["monthly_tax"])
                        + " — بدلات أخرى absorbs the difference so net is unchanged")
            tax_refs = ("P-TAX-FROM-REFERENCE",)
        elif labor240:
            exemption = (param_get("P-TAX-EXEMPT-DISABILITY", value("P-TAX-EXEMPT"))
                         if inp.disabled else value("P-TAX-EXEMPT"))
            tb = tax.tax_breakdown_matrix(allowances, emp_si, exemption, attendance_ded)
            tax_note = ("Engine 240: bracket-exclusion matrix (tier "
                        + str(tb.get("tax_matrix_tier", "")) + "); base = allowances - SI - attendance")
            tax_refs = ("P-TAX-EXEMPT", "P-TAX-EXEMPT-DISABILITY")
        elif company_borne:
            # The employer pays the tax. Two things change together and must not be
            # split: the base stops netting off social insurance, and the tax is
            # grossed up into that base. Then بدل الضريبة is paid equal to the
            # INCREASE over what the employee used to bear, so net pay is untouched.
            exemption = (param_get("P-TAX-EXEMPT-DISABILITY", value("P-TAX-EXEMPT"))
                         if inp.disabled else value("P-TAX-EXEMPT"))
            withheld = tax.tax_breakdown(allowances, emp_si, exemption, attendance_ded)
            tb = tax.grossed_up_breakdown(allowances, exemption, attendance_ded)
            # Floored at zero: where the grossed-up tax comes out BELOW what the
            # employee used to bear, a negative "allowance" would cut their pay.
            # An allowance never reduces pay, so they simply keep the lower tax.
            allowance = money(max(D(0), tb["monthly_tax"] - withheld["monthly_tax"]))
            if borne_mode >= 2:
                # Mode 2: the payslip is left exactly as it is today — the employee
                # still sees only the tax they always bore — and the increase is
                # carried as an employer cost that never reaches net.
                #
                # The cost of this mode is a real one: 12 payslips will then sum to
                # LESS tax than the annual tax certificate reports for the same
                # person, because the slip shows the withheld figure while the
                # employer remits the grossed-up one. Nothing on the slip is wrong
                # on its own; the slip and the certificate simply stop agreeing.
                add("TAX_EMPLOYER", "ضريبة يتحملها صاحب العمل",
                    "Income tax borne by the employer", INFO, allowance,
                    "STAT-TAX-GROSSUP", ("P-TAX-COMPANY-BORNE",),
                    {"tax_on_payslip": str(withheld["monthly_tax"]),
                     "tax_actually_remitted": str(tb["monthly_tax"]),
                     "note": "employer cost, not deducted from net, not shown as pay"})
                tb = withheld          # the slip keeps the withheld figure
                tax_note = ("employee bears the withheld amount; the employer bears "
                            "the grossed-up increase (see TAX_EMPLOYER)")
            else:
                add("TAX_ALLOWANCE", "بدل الضريبة", "Tax allowance (employer-borne)",
                    EARNING, allowance, "STAT-TAX-GROSSUP",
                    ("P-TAX-COMPANY-BORNE", "P-TAX-EXEMPT"),
                    {"tax_if_withheld": str(withheld["monthly_tax"]),
                     "tax_company_borne": str(tb["monthly_tax"]),
                     "note": "paid so net pay is identical to the withheld method"})
                tax_note = ("employer-borne: base = allowances - attendance (SI NOT "
                            "deducted), tax grossed up into its own base over "
                            + str(tb["passes"]) + " passes, bracket-exclusion matrix")
            tax_refs = ("P-TAX-COMPANY-BORNE", "P-TAX-EXEMPT")
        else:
            tb = tax.tax_breakdown(allowances, emp_si, value("P-TAX-EXEMPT"), attendance_ded)
            tax_note = "base = allowances - SI - attendance deductions"
            tax_refs = ("P-TAX-EXEMPT", "P-TAX-BRACKETS")
        add("INCOME_TAX", "ضريبة الدخل", "Income tax", DEDUCTION,
            tb["monthly_tax"], "STAT-TAX", tax_refs,
            {"monthly_income_for_tax": str(tb["monthly_income_for_tax"]),
             "yearly_income": str(tb["yearly_income"]),
             "exempted": str(tb["exempted"]),
             "taxable_income": str(tb["taxable_income"]),
             "annual_tax": str(tb["annual_tax"]),
             "note": tax_note})

    # Fingerprint over normalized inputs + params + rule versions + build
    normalized = asdict(inp)
    normalized["basic_salary"] = str(basic)
    normalized["loan_installment"] = str(D(inp.loan_installment))
    normalized["premium_card"] = str(D(inp.premium_card))
    normalized["medical_exam"] = str(D(inp.medical_exam))
    fp = run_fingerprint(normalized, rule_versions, __version__)

    return PayrollRun(inp.employee_id, inp.period, run_version, comps,
                      ruleset_version="manual-v2.0", paramset_version="baseline-v1",
                      build_version=__version__, fingerprint=fp)
