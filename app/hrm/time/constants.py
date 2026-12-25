"""HR time & leave (lane B, plan P2 / deck P2.2) — pure data."""

EXC_KINDS = ("late", "early_leave", "absence", "missing_punch")
# open = waiting for the employee; requested = a request is with the manager;
# justified = approved (or covered by an approved permission); rejected = the manager refused;
# waived = T&A cleared it from the console. Only open / requested / rejected count at close.
EXC_STATUSES = ("open", "requested", "justified", "rejected", "waived")
EXC_COUNTED = ("open", "requested", "rejected")

REQ_KINDS = ("leave", "permission", "justification")
REQ_STATUSES = ("pending", "approved", "rejected", "cancelled")

OT_CATEGORIES = ("ordinary", "night", "rest_day", "public_holiday")
OT_STATUSES = ("pending", "approved", "rejected")

ROSTER_STATUSES = ("planned", "off", "holiday")
DEVICE_KINDS = ("zkteco", "file", "api")
PUNCH_SOURCES = ("device", "api", "import", "mock", "regularisation")

# Egyptian leave types the plan names (decision 6). Every one is seeded BLOCKED: the
# type, its day-count basis and its entitlement rules wait for HR to confirm them.
# (code, en, ar, tr, is_paid, balance_tracked, requires_document, count_basis, max_days_per_request)
LEAVE_TYPES = [
    ("annual", "Annual leave", "إجازة سنوية", "Yıllık izin", 1, 1, 0, "working", None),
    ("casual", "Casual leave", "إجازة عارضة", "Mazeret izni", 1, 1, 0, "working", None),
    ("sick", "Sick leave", "إجازة مرضية", "Hastalık izni", 1, 0, 1, "calendar", None),
    ("unpaid", "Unpaid leave", "إجازة بدون أجر", "Ücretsiz izin", 0, 0, 0, "calendar", None),
    # per event / once in service, granted on request with a document: never accrued as a balance
    ("maternity", "Maternity leave", "إجازة وضع", "Doğum izni", 1, 0, 1, "calendar", None),
    ("hajj", "Hajj leave", "إجازة حج", "Hac izni", 1, 0, 1, "calendar", None),
    # entered by HR from the medical note of a safety incident; who pays it and for how long waits for HR / Legal
    ("work_injury", "Work-injury leave", "إجازة إصابة عمل", "İş kazası izni", 1, 0, 1, "calendar", None),
    # the legacy /people type, kept so old ppl_leave rows still resolve
    ("other", "Other leave", "إجازة أخرى", "Diğer izin", 1, 1, 0, "calendar", None),
]

# PLACEHOLDER entitlement bands, seeded BLOCKED: never posted to a balance until an HR
# manager confirms them (leave-admin). (leave_type, min_service_months, max_service_months, days)
# OPEN DECISIONS for HR (shown on the rules tab, hrm.leave.adm.open_decisions): casual leave
# drawn from the annual balance or on top of it; the first-year rule (after 6 months); the
# age-50 band; pro-rating for a mid-year hire (today the full band is granted on 1 January or
# the hire date). Casual, maternity and Hajj have no seeded band on purpose.
LEAVE_RULES = [
    ("annual", 0, 120, "21"),
    ("annual", 120, None, "30"),
]

CLOSE_EXC_GRACE_DAYS = 2        # an exception younger than this blocks the month close
DAILY_BUILD_KEY = "hrm_time.daily_build_day"   # hrm_settings: the last Cairo day the daily build ran
DAILY_BUILD_DAYS = 7            # the daily build re-checks this many past days (late punches)
OT_AUTH = ("pre_approved", "after_the_fact")

# Fixed-date Egyptian public holidays, seeded BLOCKED (moving religious holidays are added
# by HR each year). A blocked holiday changes nothing until it is confirmed.
FIXED_HOLIDAYS = [
    ("01-07", "Coptic Christmas", "عيد الميلاد المجيد", "Kıpti Noeli"),
    ("01-25", "Revolution Day (25 January)", "عيد ثورة 25 يناير", "25 Ocak Devrim Günü"),
    ("04-25", "Sinai Liberation Day", "عيد تحرير سيناء", "Sina'nın Kurtuluşu"),
    ("05-01", "Labour Day", "عيد العمال", "İşçi Bayramı"),
    ("06-30", "30 June Revolution", "ثورة 30 يونيو", "30 Haziran Devrimi"),
    ("07-23", "Revolution Day (23 July)", "عيد ثورة 23 يوليو", "23 Temmuz Devrim Günü"),
    ("10-06", "Armed Forces Day", "عيد القوات المسلحة", "Silahlı Kuvvetler Günü"),
]

# hrm_settings keys (INSERT OR IGNORE: an edited value is never overwritten). Empty = UNSET:
# a statutory number nobody has stated. OT minutes are always counted per category;
# the rates are only shown, never used to price anything here (payroll owns money).
SETTINGS = {
    "time.ot_rate.ordinary": "",
    "time.ot_rate.night": "",
    "time.ot_rate.rest_day": "",
    "time.ot_rate.public_holiday": "",
    "time.ot_daily_cap_minutes": "",
    "time.ot_monthly_cap_minutes": "",
    "time.ot_min_minutes": "0",          # OT shorter than this is not counted
    "time.late_grace_minutes": "10",     # used when a shift has no grace of its own
    "time.leave_hr_days": "",            # decision 7: leave longer than this also goes to the HR manager
    "time.settings_status": "blocked",   # blocked until an HR manager confirms the values above
}
SETTING_KEYS = tuple(SETTINGS)

# ---- HR lane J: undertime exception + web punches (app/hrm/time/options.py, BLOCKED until confirmed) ----
EXC_KINDS = EXC_KINDS + ("undertime",)
PUNCH_SOURCES = PUNCH_SOURCES + ("web",)
# ---- end lane J ----
