"""Payroll (lane C) — pure data: rule seed, input codes, statuses.

Rule values are the TC Payroll Test kernel's baseline (Payroll Policy Manual v2.0 and
the company practice it recorded). Anything the documents leave to an open decision
(OP-002..012), every statutory figure Finance must confirm for the year (plan 7.10), and
every figure nobody has given yet is seeded BLOCKED: a run may calculate with it, but
cannot be locked while a line it produced depends on it (rules.blocked_used).
"""

# (rule_key, value or None, unit, status, decision_ref, note)
_FIN = "Finance/Legal to confirm for the year (plan 7.10)"
RULE_SEED = [
    ("P-DAYS-MONTH", "30", "days", "active", "Manual v2.0 PF-001", "Daily rate = basic / 30"),
    ("P-HOURS-DAY", "7", "hours", "active", "Manual v2.0 PF-002 (engine 210)", "Hourly rate = basic / 210"),
    ("P-RATE-MIN-BASE", "0", "EGP", "active", "Manual v2.0", "Floor on the basic used for rates (0 = none)"),
    ("P-NET-FLOOR-ZERO", "0", "flag", "active", "BR-046", "0 = a negative net is a critical issue"),
    ("P-STATUTORY-ENABLED", "1", "flag", "active", "plan 7.10", "Employee SI + income tax are calculated"),
    ("P-SI-RATE", "0.11", "ratio", "blocked", _FIN, "Employee social insurance x insurance wage"),
    ("P-SI-FLOOR", None, "EGP", "blocked", _FIN, "Lowest insurable wage: no value yet, so nothing is raised to it"),
    ("P-SI-CEIL", None, "EGP", "blocked", _FIN, "Highest insurable wage: no value yet, so nothing is cut to it"),
    ("P-TAX-EXEMPT", "20000", "EGP/yr", "blocked", _FIN, "Annual personal exemption"),
    ("P-TAX-BRACKETS", [["40000", "0"], ["55000", "0.10"], ["70000", "0.15"], ["200000", "0.20"],
                        ["400000", "0.225"], ["1200000", "0.25"], [None, "0.275"]],
     "scale", "blocked", _FIN, "Progressive annual scale [upper, rate]"),
    ("P-MEAL-BASE", "30", "EGP", "active", "BR-006", "Meal allowance per eligible day"),
    ("P-MEAL-EXTRA-HOURS", "4", "hours", "active", "BR-008", "Extra hours for a second meal (value: OP-005)"),
    ("P-OT-DAY", "1.35", "x", "active", "OP-001 (golden-confirmed, plan 7.8)", "Day overtime 07:00-17:00"),
    ("P-OT-NIGHT", "1.70", "x", "active", "OP-001 (golden-confirmed, plan 7.8)", "Night overtime 17:00-07:00"),
    ("P-OT-HOLIDAY", "2.00", "x", "active", "BR-014", "Friday / official holiday overtime"),
    ("P-PROD-PCT", "0.15", "ratio", "active", "BR-017", "Production incentive base % (matrix)"),
    ("P-SICK-FACTOR", "0.25", "ratio", "active", "BR-033", "Sick day deduction = 1/4 daily rate"),
    ("P-PENALTY-CAP", "5", "days", "active", "BR-040", "Executed penalty days a month; the rest carries"),
    ("P-DAY-START", "420", "min", "active", "BR-010", "Day window start (07:00)"),
    ("P-DAY-END", "1020", "min", "active", "BR-010", "Day window end (17:00)"),
    ("P-BREASTFEED-HOURS-DAY", "7", "hours", "active", "PF-004", "Breastfeeding hour priced on basic / 210"),
    ("P-BREASTFEED-FACTOR", "1.35", "x", "blocked", "OP-002", "Breastfeeding hour as an earning"),
    ("P-MIN-WAGE", "5500", "EGP", "blocked", "OP-007 / OP-008", "Minimum-wage target and its base"),
    ("P-ROUND-NET", "2", "decimals", "blocked", "OP-012", "Final net rounding"),
    ("P-TRANSPORT-ALLOWANCE", "0", "EGP", "active", "BR-TRANSPORT", "Fixed transport allowance (0 = off)"),
    ("P-FIXED-DEDUCTION", "0", "EGP", "active", "BR-FIXED-DED", "Fixed deduction (0 = off)"),
    # Salary-of-record allowances follow the basic's entitled days (join/leave, absence,
    # unpaid) unless HR decides they are fixed (0). Policy not given yet: blocked.
    ("P-ALW-PRORATE", "1", "flag", "blocked", "HR to confirm allowance proration",
     "1 = allowances x (30 - non-entitled days) / 30; 0 = fixed full-month allowances"),
    ("P-RETRO-TAX", None, "flag", "blocked", _FIN,
     "1 = a deduction that takes back pay of an earlier month lowers this month's taxable pay; 0 = it does not"),
    ("P-TAX-YEAR-SETTLE", None, "flag", "blocked", _FIN,
     "Income tax settled for the year in December and in a leaver's last month: 1 = exemption and bands for the "
     "months worked; 2 = the full-year exemption and bands; 0 = no settlement"),
    ("P-LOAN-CAP", "0.10", "ratio", "blocked", "OP-011 - Legal to confirm (labour law loan ceiling)",
     "Most a month may deduct for loans, as a share of basic; the rest moves to the next month"),
    # Never given a value: placeholders so the page says what is missing.
    ("P-MARTYRS-FUND", None, "ratio", "blocked", "open — no rate given",
     "Martyrs' fund deduction/contribution: not calculated"),
    ("P-UHI-RATE", None, "ratio", "blocked", "open — no rate given",
     "Universal health insurance shares: not calculated"),
    ("P-SI-EMPLOYER-RATE", "0.1875", "ratio", "blocked", _FIN, "Employer SI share (engine 240 / GL only)"),
    # Salary advances & loans (HR package IN-17): no ceiling is invented.
    ("ADV-MAX-PRINCIPAL", None, "EGP", "blocked", "IN-17 — HR/Finance to set", "Largest advance / loan"),
    ("ADV-MAX-INSTALLMENTS", None, "count", "blocked", "IN-17 — HR/Finance to set", "Most installments"),
    ("ADV-MAX-OPEN", None, "count", "blocked", "IN-17 — HR/Finance to set", "Open advances per employee"),
]

# Always in play for any calculated employee (rates, net floor, statutory switch).
BASE_RULES = ("P-DAYS-MONTH", "P-HOURS-DAY", "P-RATE-MIN-BASE", "P-NET-FLOOR-ZERO", "P-STATUTORY-ENABLED")

# Input batch codes -> EmployeeRunInput field. qty = count/hours/days, amount = money.
INPUT_CODES = {
    "prod_incentive": ("prod_incentive_amount", "amount"),
    "piece_incentive": ("piece_incentive_amount", "amount"),
    "additional_incentive": ("additional_incentive", "amount"),
    "premium_card": ("premium_card", "amount"),
    "medical_exam": ("medical_exam", "amount"),
    "meal_count": ("meal_count", "qty"),
    "ot_day_hours": ("ot_day_hours", "qty"),
    "ot_night_hours": ("ot_night_hours", "qty"),
    "ot_rest_hours": ("ot_rest_hours", "qty"),
    "permission_minutes": ("permission_minutes", "qty"),
    "sick_days": ("sick_days", "qty"),
    "breastfeeding_hours": ("breastfeeding_hours", "qty"),
}
INPUT_SOURCES = ("attendance", "production", "ie", "premium", "medical", "other")

# Lane B's OT categories (hrm_att_month_totals.ot_minutes_json) -> kernel field.
OT_CATEGORIES = {"day": "ot_day_hours", "night": "ot_night_hours", "rest": "ot_rest_hours",
                 "holiday": "ot_rest_hours", "friday": "ot_rest_hours",
                 # lane J: the names the attendance engine really writes (app/hrm/time/constants.OT_CATEGORIES)
                 "ordinary": "ot_day_hours", "rest_day": "ot_rest_hours", "public_holiday": "ot_rest_hours"}

RUN_STATUSES = ("draft", "in_approval", "approved", "locked", "disbursed", "paid", "cancelled")
APPROVAL_STEPS = ("payroll_manager", "hr_manager", "finance_budget", "fm_ceo")

ADV_KINDS = ("advance", "loan")
ADJ_CATEGORIES = ("EARNING", "DEDUCTION")

# Variance vs the previous paid month is highlighted above this % (a display hint only).
VARIANCE_FLAG_PCT = 20
