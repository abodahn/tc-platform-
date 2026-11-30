"""HR lane J — time & leave options (/hr/time/options).

Company-policy and legal choices the attendance engine and the leave accrual can apply. Every
one ships empty / off, and the whole group is BLOCKED (time.opt_status) until an HR manager
(hrm_time_approve) confirms it; any edit puts it back to BLOCKED. Nothing here is a statutory
number we chose: the leave values are typed by HR from the law / HR policy.

  time.opt.early_ot                 'yes' = minutes clocked before the shift start count as OT
  time.opt.undertime_minutes        a day worked this many minutes (or more) short of the shift
                                    is an 'undertime' exception (when no late / early covers it)
  time.opt.ot_weekly_cap_minutes    weekly overtime ceiling (Saturday..Friday) shown with the others
  time.opt.web_punch                'yes' = a web punch button on /hr/me/attendance ...
  time.opt.web_punch_roles          ... for these roles only (comma list; empty = nobody)
  time.opt.web_punch_ips            ... optionally only from these IP prefixes (comma list)
  time.opt.leave_first_year_months  months of service before annual leave is granted (first year)
  time.opt.leave_first_year_days    annual days in the first service year once eligible (empty = band)
  time.opt.leave_age50_days         annual days from age 50 (the higher of this and the band)
  time.opt.leave_prorate            'yes' = a mid-year hire gets the year's days pro rata
  time.opt.casual_from_annual       'yes' = casual leave is taken from the annual balance
"""
from datetime import date
from decimal import Decimal

from app.db import utcnow
from app.hrm import contracts as k

OPTIONS = {
    "time.opt.early_ot": "",
    "time.opt.undertime_minutes": "",
    "time.opt.ot_weekly_cap_minutes": "",
    "time.opt.web_punch": "",
    "time.opt.web_punch_roles": "",
    "time.opt.web_punch_ips": "",
    "time.opt.leave_first_year_months": "",
    "time.opt.leave_first_year_days": "",
    "time.opt.leave_age50_days": "",
    "time.opt.leave_prorate": "",
    "time.opt.casual_from_annual": "",
    "time.opt_status": "blocked",
}
OPT_KEYS = tuple(k_ for k_ in OPTIONS if k_ != "time.opt_status")
YES_NO = ("time.opt.early_ot", "time.opt.web_punch", "time.opt.leave_prorate", "time.opt.casual_from_annual")
INTS = {"time.opt.undertime_minutes": (1, 600), "time.opt.ot_weekly_cap_minutes": (0, 10080),
        "time.opt.leave_first_year_months": (0, 24)}
DAYS = ("time.opt.leave_first_year_days", "time.opt.leave_age50_days")
TEXTS = ("time.opt.web_punch_roles", "time.opt.web_punch_ips")
WEB_PUNCH_GAP_SECONDS = 60


def load(conn):
    out = dict(OPTIONS)
    try:
        for r in conn.execute("SELECT key, value FROM hrm_settings WHERE key LIKE 'time.opt%'").fetchall():
            out[r["key"]] = r["value"] if r["value"] is not None else ""
    except Exception:
        conn.rollback()
    return out


def confirmed(opts):
    return opts.get("time.opt_status") == "confirmed"


def active(conn):
    """The options in force (empty dict while BLOCKED)."""
    o = load(conn)
    return o if confirmed(o) else {}


def seed(conn, now):
    for key, val in OPTIONS.items():
        try:
            conn.execute("INSERT OR IGNORE INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                         (key, val, now, "system"))
            conn.commit()
        except Exception:
            conn.rollback()


def clean(form):
    """{key: value} for the keys present in the form, or raises ValueError(i18n key)."""
    out = {}
    for key in OPT_KEYS:
        if key not in form:
            continue
        v = (form.get(key) or "").strip()
        if key in YES_NO:
            v = "yes" if v == "yes" else ""
        elif key in INTS and v:
            lo, hi = INTS[key]
            if not v.isdigit() or not lo <= int(v) <= hi:
                raise ValueError("hrm.time.opt.err_number")
        elif key in DAYS and v:
            try:
                d = Decimal(v)
            except Exception:
                raise ValueError("hrm.time.opt.err_number")
            if d < 0 or d > 60:
                raise ValueError("hrm.time.opt.err_number")
            v = str(k.days(d))
        elif key in TEXTS:
            v = ",".join(x.strip() for x in v.split(",") if x.strip())[:300]
        out[key] = v
    return out


def save(conn, form, user):
    """Store the edited values and put the group back to BLOCKED. -> list of 'key=value'."""
    vals = clean(form)
    now, who = utcnow(), (user or {}).get("username")
    for key, v in vals.items():
        if conn.execute("UPDATE hrm_settings SET value=?, updated_at=?, updated_by=? WHERE key=?",
                        (v, now, who, key)).rowcount == 0:
            conn.execute("INSERT INTO hrm_settings (key, value, updated_at, updated_by) VALUES (?,?,?,?)",
                         (key, v, now, who))
    conn.execute("UPDATE hrm_settings SET value='blocked', updated_at=?, updated_by=? WHERE key='time.opt_status'",
                 (now, who))
    return [f"{k_}={v}" for k_, v in vals.items()]


def confirm(conn, user):
    conn.execute("UPDATE hrm_settings SET value='confirmed', updated_at=?, updated_by=? WHERE key='time.opt_status'",
                 (utcnow(), (user or {}).get("username")))


# ---- leave entitlement adjustments (pure) -----------------------------------------------------
def _months(a, b):
    if not a or b < a:
        return 0
    m = (b.year - a.year) * 12 + (b.month - a.month)
    return max(0, m - (1 if b.day < a.day else 0))


def _age(birth, on):
    if not birth:
        return None
    return on.year - birth.year - ((on.month, on.day) < (birth.month, birth.day))


def adjust_entitlement(days, opts, year, hire, birth=None, as_of=None):
    """The band's `days` after the confirmed options (pure). opts = active(conn)."""
    if days is None or not opts:
        return days
    year = int(year)
    as_of = as_of or date(year, 12, 31)
    first_year = bool(hire and hire.year == year)
    fym = opts.get("time.opt.leave_first_year_months") or ""
    if first_year and fym.isdigit():
        if _months(hire, min(as_of, date(year, 12, 31))) < int(fym):
            return k.days(0)
        if opts.get("time.opt.leave_first_year_days"):
            return k.days(opts["time.opt.leave_first_year_days"])
    a50 = opts.get("time.opt.leave_age50_days") or ""
    if a50 and birth:
        age = _age(birth, date(year, 12, 31))
        if age is not None and age >= 50:
            days = max(days, k.days(a50))
    if first_year and opts.get("time.opt.leave_prorate") == "yes":
        total = (date(year, 12, 31) - date(year, 1, 1)).days + 1
        left = (date(year, 12, 31) - hire).days + 1
        days = k.days(Decimal(days) * Decimal(left) / Decimal(total))
    return days


def casual_source(conn, leave_type):
    """The balance a request of `leave_type` draws on ('annual' for casual when confirmed)."""
    if leave_type == "casual" and active(conn).get("time.opt.casual_from_annual") == "yes":
        return "annual"
    return leave_type


# ---- web punch --------------------------------------------------------------------------------
def web_punch_allowed(conn, user, ip):
    o = active(conn)
    if o.get("time.opt.web_punch") != "yes":
        return False
    roles = {x.strip() for x in (o.get("time.opt.web_punch_roles") or "").split(",") if x.strip()}
    if (user or {}).get("role") not in roles:
        return False
    ips = [x.strip() for x in (o.get("time.opt.web_punch_ips") or "").split(",") if x.strip()]
    return not ips or any((ip or "").startswith(p) for p in ips)


def _selfcheck():
    o = {"time.opt.leave_first_year_months": "6", "time.opt_status": "confirmed"}
    assert adjust_entitlement(Decimal("21"), o, 2026, date(2026, 3, 1), as_of=date(2026, 5, 1)) == 0
    assert adjust_entitlement(Decimal("21"), o, 2026, date(2026, 3, 1), as_of=date(2026, 10, 1)) == Decimal("21")
    o = {"time.opt.leave_prorate": "yes"}
    assert adjust_entitlement(Decimal("21"), o, 2026, date(2026, 7, 2)) == k.days(Decimal(21) * 183 / 365)
    o = {"time.opt.leave_age50_days": "30"}
    assert adjust_entitlement(Decimal("21"), o, 2026, date(2000, 1, 1), birth=date(1976, 6, 1)) == Decimal("30")
    assert adjust_entitlement(Decimal("21"), {}, 2026, date(2026, 7, 2)) == Decimal("21")


_selfcheck()
