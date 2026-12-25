"""Daily attendance build, exceptions, overtime and the monthly close (deck P2.2).

  build_day(conn, day)      punches + roster + calendar + approved leave -> ppl_attendance
                            (the day record), hrm_att_exceptions and computed hrm_overtime.
  month_totals(conn, p)     the figures payroll gets for 'YYYY-MM' (preview or close).
  close_period(conn, p, u)  freeze the month: rebuild every day, write hrm_att_month_totals,
                            mark hrm_att_periods closed (contracts.closed_totals reads them).

Shifts are Cairo wall-clock times; punches are stored as naive UTC and compared in Cairo
local time. Writes happen only when a value changed, so a re-build is mostly reads.
Every function takes an open conn and never commits.
"""
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.db import utcnow
from config import Config
from app.hrm import contracts as k
from app.timefmt import TZ, now_local

from . import constants as C

_FMT = "%Y-%m-%d %H:%M:%S"


# ---- small helpers -------------------------------------------------------------------------
def today():
    return now_local().date()


def as_date(v):
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def period_of(d):
    return str(d)[:7]


def period_range(p):
    y, m = int(p[:4]), int(p[5:7])
    first = date(y, m, 1)
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return first, last


def valid_period(p):
    try:
        period_range(str(p))
        return len(str(p)) == 7 and str(p)[4] == "-"
    except (ValueError, IndexError):
        return False


def local_to_utc(dt):
    """Naive Cairo wall-clock datetime -> naive UTC text."""
    return dt.replace(tzinfo=TZ).astimezone(timezone.utc).strftime(_FMT)


def utc_to_local(s):
    return datetime.strptime(str(s)[:19], _FMT).replace(tzinfo=timezone.utc).astimezone(TZ).replace(tzinfo=None)


def hhmm(t):
    h, m = str(t).strip().split(":")[:2]
    h, m = int(h), int(m)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(t)
    return h, m


def settings(conn):
    out = dict(C.SETTINGS)
    try:
        for r in conn.execute("SELECT key, value FROM hrm_settings WHERE key LIKE 'time.%'").fetchall():
            out[r["key"]] = r["value"] if r["value"] is not None else ""
    except Exception:
        conn.rollback()
    return out


def _int(v, default=0):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


def is_closed(conn, period):
    return bool(conn.execute("SELECT id FROM hrm_att_periods WHERE period=? AND status='closed'",
                             (period,)).fetchone())


def employees(conn, ids=None, manager_emp=None, since=None):
    """Active employees (not exited / draft / deleted). With `since` (a date) also the exited
    ones whose exit date is on or after it: the build and the month totals still owe them the
    days up to the exit (the roster and the UI lists leave `since` out)."""
    sql = ("SELECT id, employee_code, employee_name, department, dept_id, manager_employee_id, shift_id, "
           "hire_date, joining_date, user_id, employment_status FROM prob_employees WHERE COALESCE(is_deleted,0)=0 "
           + ("AND COALESCE(employment_status,'active')<>'draft' AND (COALESCE(active,1)=1 OR employment_status='exited')"
              if since else "AND COALESCE(active,1)=1 AND COALESCE(employment_status,'active') NOT IN ('exited','draft')"))
    args = []
    if manager_emp is not None:
        sql += " AND manager_employee_id=?"
        args.append(manager_emp)
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY employee_code", args).fetchall()]
    if ids is not None:
        ids = set(ids)
        rows = [r for r in rows if r["id"] in ids]
    if since:
        gone = exited_on(conn, {r["id"] for r in rows})
        rows = [r for r in rows if r["employment_status"] != "exited" or (gone.get(r["id"]) and gone[r["id"]] >= since)]
    return rows


def hired_on(e):
    return as_date(e.get("hire_date") or e.get("joining_date"))


def employed_on(e, d, gone):
    """False before the hire date and after the exit (lane A event)."""
    h = hired_on(e)
    return not ((h and d < h) or (gone.get(e["id"]) and d > gone[e["id"]]))


def exited_on(conn, ids):
    """{employee_id: last working date} from the shared lifecycle events (lane A writes them)."""
    out = {}
    for e in k.events(conn, kind="exited"):
        if e["employee_id"] in ids:
            out[e["employee_id"]] = as_date(e["effective_date"])
    return out


def calendar(conn):
    """(weekend weekday set, {date: name} of CONFIRMED holidays). A blocked calendar's weekend
    is still used (it is a company convention, shown as 'needs confirmation'); a blocked
    holiday changes nothing."""
    cal = conn.execute("SELECT * FROM hrm_calendars WHERE active=1 ORDER BY is_default DESC, id LIMIT 1").fetchone()
    if not cal:
        return set(), {}
    wk = {int(x) for x in (cal["weekend_days"] or "").split(",") if x.strip().isdigit()}
    hol = {r["holiday_date"]: r["name_en"] for r in conn.execute(
        "SELECT holiday_date, name_en FROM hrm_holidays WHERE calendar_id=? AND status='confirmed'",
        (cal["id"],)).fetchall()}
    return wk, hol


def shifts(conn):
    return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM hrm_shifts").fetchall()}


def shift_window(sh, d):
    """(start, end) local naive datetimes of the shift worked on day d (end may be d+1)."""
    sh_h, sh_m = hhmm(sh["start_time"])
    en_h, en_m = hhmm(sh["end_time"])
    start = datetime(d.year, d.month, d.day, sh_h, sh_m)
    end = datetime(d.year, d.month, d.day, en_h, en_m)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def shift_minutes(sh):
    s, e = shift_window(sh, date(2026, 1, 1))
    return max(0, int((e - s).total_seconds() // 60) - _int(sh.get("break_minutes")))


def day_plan(conn, d, emps, wk=None, hol=None, shs=None):
    """{emp_id: (status, shift|None)} for day d. Roster wins; otherwise the employee's default
    shift on a working day, 'off' on the weekend and 'holiday' on a confirmed holiday."""
    if wk is None:
        wk, hol = calendar(conn)
    shs = shs if shs is not None else shifts(conn)
    ros = {r["employee_id"]: r for r in conn.execute(
        "SELECT employee_id, shift_id, status FROM hrm_roster WHERE work_date=?", (d.isoformat(),)).fetchall()}
    out = {}
    for e in emps:
        r = ros.get(e["id"])
        h = hired_on(e)
        if h and d < h:                     # nobody owes work before joining
            out[e["id"]] = ("off", None)
        elif r is not None:
            st = r["status"] or "planned"
            out[e["id"]] = (st, shs.get(r["shift_id"]) if st == "planned" else None)
        elif d.isoformat() in hol:
            out[e["id"]] = ("holiday", None)
        elif d.weekday() in wk:
            out[e["id"]] = ("off", None)
        else:
            out[e["id"]] = ("planned", shs.get(e.get("shift_id")))
    return out


def approved_leave(conn, d_from, d_to, ids=None):
    """{(emp_id, 'YYYY-MM-DD'): leave_type} for approved ppl_leave (both /people and HR requests)."""
    out = {}
    for r in conn.execute("SELECT employee_id, leave_type, from_date, to_date FROM ppl_leave "
                          "WHERE status='approved' AND from_date<=? AND to_date>=?",
                          (d_to.isoformat(), d_from.isoformat())).fetchall():
        if ids is not None and r["employee_id"] not in ids:
            continue
        a, b = max(as_date(r["from_date"]), d_from), min(as_date(r["to_date"]), d_to)
        while a <= b:
            out[(r["employee_id"], a.isoformat())] = r["leave_type"] or "annual"
            a += timedelta(days=1)
    return out


def on_mission(conn, d, plan):
    """{emp_id} of those planned to work on day d who were on a booked trip, or attended a class at
    least as long as their shift. A shorter class changes nothing: they owe the rest of the day."""
    day = d.isoformat()
    planned = {i for i, (status, _) in plan.items() if status == "planned"}
    out = {r["employee_id"] for r in conn.execute(
        "SELECT employee_id FROM hrm_trv_requests WHERE status='booked' AND depart_date<=? AND return_date>=?",
        (day, day)).fetchall()}
    lo = datetime(d.year, d.month, d.day)
    for r in conn.execute(
            "SELECT i.employee_id, s.starts_at, s.ends_at, c.duration_hours FROM hrm_course_invites i "
            "JOIN hrm_course_sessions s ON s.id=i.session_id JOIN hrm_courses c ON c.id=s.course_id "
            "WHERE i.status='attended' AND s.status<>'cancelled' AND s.starts_at<? AND COALESCE(s.ends_at, s.starts_at)>=?",
            (local_to_utc(lo + timedelta(days=1)), local_to_utc(lo))).fetchall():
        if r["employee_id"] not in planned:
            continue
        a = utc_to_local(r["starts_at"])
        if r["ends_at"]:              # a class over several days runs the same hours every day
            b = utc_to_local(r["ends_at"])
            mins = (b.hour * 60 + b.minute) - (a.hour * 60 + a.minute)
        else:
            try:
                mins = int(Decimal(str(r["duration_hours"] or 0)) * 60)
            except ArithmeticError:
                mins = 0
        sh = plan[r["employee_id"]][1]
        if mins > 0 and mins >= (shift_minutes(sh) if sh else 0):
            out.add(r["employee_id"])
    return out & planned


def at_on_shift(d, t, sh):
    """Local datetime of wall-clock 'HH:MM' t on the shift worked on day d. On a shift over
    midnight the time goes on d or d+1, whichever is nearer the shift (06:00 out = d+1)."""
    h, m = hhmm(t)
    dt = datetime(d.year, d.month, d.day, h, m)
    if not sh:
        return dt
    start, end = shift_window(sh, d)
    if end.date() == d:
        return dt
    return min((dt, dt + timedelta(days=1)), key=lambda x: max(start - x, x - end, timedelta(0)))


def interval_on_shift(d, t_from, t_to, sh):
    """(from, to) of a permission on day d; on a shift over midnight 23:00-01:00 is 2 hours."""
    a, b = at_on_shift(d, t_from, sh), at_on_shift(d, t_to, sh)
    if b <= a and sh and shift_window(sh, d)[1].date() > d:
        b += timedelta(days=1)
    return a, b


def permissions_on(conn, d):
    """{emp_id: [(from, to) local datetimes]} of approved permission requests on day d."""
    out = {}
    rows = conn.execute("SELECT employee_id, from_time, to_time FROM hrm_time_requests WHERE kind='permission' "
                        "AND status='approved' AND from_date=?", (d.isoformat(),)).fetchall()
    if not rows:
        return out
    plan = day_plan(conn, d, employees(conn, {r["employee_id"] for r in rows}, since=d))
    for r in rows:
        try:
            a, b = interval_on_shift(d, r["from_time"], r["to_time"], plan.get(r["employee_id"], (None, None))[1])
        except (ValueError, TypeError):
            continue
        out.setdefault(r["employee_id"], []).append((a, b))
    return out


def punches_between(conn, lo, hi, ids=None):
    """{emp_id: [local datetimes]} for local [lo, hi). Synthetic (mock) punches never count in production."""
    out = {}
    mock = "" if not Config.IS_PRODUCTION else " AND COALESCE(source,'')<>'mock'"
    for r in conn.execute("SELECT employee_id, ts FROM hrm_punches WHERE employee_id IS NOT NULL AND ts>=? AND ts<?"
                          + mock + " ORDER BY ts", (local_to_utc(lo), local_to_utc(hi))).fetchall():
        if ids is None or r["employee_id"] in ids:
            out.setdefault(r["employee_id"], []).append(utc_to_local(r["ts"]))
    return out


OT_DAY_WINDOW = (420, 1020)       # 07:00-17:00 (BR-010); payroll's P-DAY-START / P-DAY-END win when set


def ot_window(conn):
    """(start, end) minutes of the day-rate window from the payroll rules in force."""
    try:
        from app.hrm.payroll import rules as R
        r = R.in_force(conn, today())
        return tuple(int(Decimal(str(r[key]["value"]))) for key in ("P-DAY-START", "P-DAY-END"))
    except Exception:
        return OT_DAY_WINDOW


def split_ot(a, b, window=OT_DAY_WINDOW):
    """{'ordinary': minutes inside the day window, 'night': the rest} of the interval a..b."""
    total = int((b - a).total_seconds() // 60)
    day, d = 0, a.date()
    while datetime(d.year, d.month, d.day) < b:
        base = datetime(d.year, d.month, d.day)
        lo, hi = max(a, base + timedelta(minutes=window[0])), min(b, base + timedelta(minutes=window[1]))
        day += max(int((hi - lo).total_seconds() // 60), 0)
        d += timedelta(days=1)
    return {c: m for c, m in (("ordinary", day), ("night", total - day)) if m > 0}


# ---- the evaluation of one employee-day (pure) -------------------------------------------
def evaluate(d, status, sh, punches, st, on_leave=None, perms=(), now=None):
    """-> dict(status, check_in, check_out, worked, late, early, exceptions {kind: minutes},
    ot {category: minutes}). Pure: every input is passed in, so the rules are testable alone."""
    now = now or datetime.now(TZ).replace(tzinfo=None)
    res = {"status": None, "check_in": None, "check_out": None, "worked": 0, "late": 0, "early": 0,
           "exceptions": {}, "ot": {}, "shift_id": sh["id"] if sh else None}
    if on_leave:
        res["status"] = "leave"
        return res
    if sh:
        start, end = shift_window(sh, d)
        lo, hi = start - timedelta(hours=4), end + timedelta(hours=8)
    else:
        start = end = None
        lo, hi = datetime(d.year, d.month, d.day, 4, 0), datetime(d.year, d.month, d.day, 4, 0) + timedelta(days=1)
    # shortcut: one window per day (shift -4h .. +8h); a night shift followed by a day shift the
    # next morning can share punches. Upgrade to nearest-shift assignment if rosters do that.
    ps = sorted(p for p in punches if lo <= p < hi)
    if ps:
        res["check_in"] = ps[0].strftime("%H:%M")
        if len(ps) > 1:
            res["check_out"] = ps[-1].strftime("%H:%M")
    brk = _int(sh.get("break_minutes")) if sh else 0
    worked = 0
    if len(ps) > 1:
        span = int((ps[-1] - ps[0]).total_seconds() // 60)
        worked = max(0, span - (brk if span > brk else 0))
    res["worked"] = worked
    ot_min = _int(st.get("time.ot_min_minutes"))

    def ot(cat, m):
        if m > 0 and m >= ot_min:
            res["ot"][cat] = res["ot"].get(cat, 0) + m

    def ot_between(a, b):           # the minimum applies to the whole stretch, then the clock splits it
        m = int((b - a).total_seconds() // 60)
        if m > 0 and m >= ot_min:
            for cat, mins in split_ot(a, b, st.get("_ot_window") or OT_DAY_WINDOW).items():
                res["ot"][cat] = res["ot"].get(cat, 0) + mins

    if status == "mission":       # on a booked trip or a full-day class: a worked day, nothing to explain
        res["status"] = status
        return res
    if status in ("off", "holiday"):
        res["status"] = status
        if worked:
            ot("public_holiday" if status == "holiday" else "rest_day", worked)
        return res
    if not sh:                    # a working day with no shift known: presence only, no rules to apply
        res["status"] = "present" if ps else None
        return res
    if not ps:
        if end <= now:            # a shift still running is not an absence yet
            res["status"] = "absent"
            res["exceptions"]["absence"] = shift_minutes(sh)
        return res
    if len(ps) == 1:
        if end <= now:
            res["exceptions"]["missing_punch"] = 0
        res["status"] = "present"
    g_late = sh["grace_late"] if sh.get("grace_late") is not None else _int(st.get("time.late_grace_minutes"), 0)
    g_early = sh["grace_early"] if sh.get("grace_early") is not None else _int(st.get("time.late_grace_minutes"), 0)

    def covered(a, b):
        return any(pa <= a and b <= pb for pa, pb in perms)

    late = int((ps[0] - start).total_seconds() // 60)
    if late > int(g_late or 0) and not covered(start, ps[0]):
        res["late"] = late
        res["exceptions"]["late"] = late
    if len(ps) > 1:
        early = int((end - ps[-1]).total_seconds() // 60)
        if early > int(g_early or 0) and not covered(ps[-1], end):
            res["early"] = early
            res["exceptions"]["early_leave"] = early
        after = int((ps[-1] - end).total_seconds() // 60)
        if after > int(g_early or 0):        # badging out a few minutes late is not overtime
            ot_between(end, ps[-1])
    # ---- HR lane J: early-arrival OT and undertime (time.opt.*, applied only once confirmed) ----
    if st.get("time.opt_status") == "confirmed":
        before = int((start - ps[0]).total_seconds() // 60)
        if st.get("time.opt.early_ot") == "yes" and before > int(g_late or 0):
            ot_between(ps[0], start)
        ut = _int(st.get("time.opt.undertime_minutes"), 0)
        # minutes an approved permission excuses inside the shift are not undertime
        excused = sum(max(int((min(pb, end) - max(pa, start)).total_seconds() // 60), 0) for pa, pb in perms)
        short = shift_minutes(sh) - worked - excused
        if ut > 0 and len(ps) > 1 and short >= ut and not res["late"] and not res["early"]:
            res["exceptions"]["undertime"] = short
    # ---- end lane J ----
    res["status"] = "late" if res["late"] else "present"
    return res


# ---- the daily build ------------------------------------------------------------------------
def build_day(conn, d, employee_ids=None, by="system"):
    """Build one Cairo day. Returns counts, or {'error': 'closed'} for a frozen month."""
    d = as_date(d)
    if d is None:
        return {"error": "bad_date"}
    if is_closed(conn, period_of(d)):
        return {"error": "closed"}
    st = dict(settings(conn), _ot_window=ot_window(conn))
    emps = employees(conn, employee_ids, since=d - timedelta(days=62))
    ids = {e["id"] for e in emps}
    gone = exited_on(conn, ids)
    out_of = {e["id"] for e in emps if not employed_on(e, d, gone)}
    emps = [e for e in emps if e["id"] not in out_of]
    wk, hol = calendar(conn)
    shs = shifts(conn)
    plan = day_plan(conn, d, emps, wk, hol, shs)
    leave = approved_leave(conn, d, d, ids)
    away = on_mission(conn, d, plan)
    perms = permissions_on(conn, d)
    lo = datetime(d.year, d.month, d.day) - timedelta(hours=12)
    pun = punches_between(conn, lo, lo + timedelta(hours=60), ids)
    day = d.isoformat()
    att = {r["employee_id"]: dict(r) for r in conn.execute(
        "SELECT * FROM ppl_attendance WHERE work_date=?", (day,)).fetchall()}
    excs = {}
    for r in conn.execute("SELECT * FROM hrm_att_exceptions WHERE work_date=?", (day,)).fetchall():
        excs.setdefault(r["employee_id"], {})[r["kind"]] = dict(r)
    ots = {}
    for r in conn.execute("SELECT * FROM hrm_overtime WHERE work_date=?", (day,)).fetchall():
        ots.setdefault(r["employee_id"], {})[r["category"]] = dict(r)
    now = utcnow()
    n = {"employees": len(emps), "written": 0, "exceptions": 0, "ot": 0, "kept_manual": 0, "new_exceptions": []}
    for i in out_of:          # outside employment: the open computed traces of that day go
        conn.execute("DELETE FROM hrm_att_exceptions WHERE employee_id=? AND work_date=? AND status='open'", (i, day))
        conn.execute("DELETE FROM hrm_overtime WHERE employee_id=? AND work_date=? AND status='pending' "
                     "AND source='computed'", (i, day))
        cur = att.get(i)
        if cur and cur.get("source") == "punch" and cur.get("built_at") and (cur.get("updated_at") or "") <= cur["built_at"]:
            conn.execute("DELETE FROM ppl_attendance WHERE id=?", (cur["id"],))
    for e in emps:
        status, sh = plan[e["id"]]
        status = "mission" if e["id"] in away else status
        r = evaluate(d, status, sh, pun.get(e["id"], []), st, leave.get((e["id"], day)), perms.get(e["id"], ()))
        cur = att.get(e["id"])
        manual = cur is not None and (cur.get("source") == "manual" or not cur.get("built_at")
                                      or (cur.get("updated_at") or "") > cur["built_at"])
        if manual:
            n["kept_manual"] += 1
            # the hand-edited day is the record and payroll reads the exceptions: derive them from it
            r["exceptions"] = {"absence": shift_minutes(sh) if sh else 0} if cur.get("status") == "absent" else {}
            r["ot"] = {}
        elif r["status"]:
            hours = round(r["worked"] / 60.0, 2)
            oth = round(sum(r["ot"].values()) / 60.0, 2)
            vals = (r["status"], r["check_in"], r["check_out"], hours, oth, r["late"], r["early"], r["worked"],
                    r["shift_id"])
            if cur is None:
                conn.execute("INSERT INTO ppl_attendance (employee_id, work_date, status, check_in, check_out, "
                             "worked_hours, ot_hours, late_minutes, early_minutes, worked_minutes, shift_id, source, "
                             "built_at, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,'punch',?,?,?,?)",
                             (e["id"], day) + vals + (now, by, now, now))
                n["written"] += 1
            elif not _same_day_row(cur, vals):
                conn.execute("UPDATE ppl_attendance SET status=?, check_in=?, check_out=?, worked_hours=?, ot_hours=?, "
                             "late_minutes=?, early_minutes=?, worked_minutes=?, shift_id=?, source='punch', "
                             "built_at=?, updated_at=? WHERE id=?", vals + (now, now, cur["id"]))
                n["written"] += 1
        # exceptions: a decided one is kept; an open one follows the punches
        have = excs.get(e["id"], {})
        for kind, mins in r["exceptions"].items():
            x = have.get(kind)
            if x is None:
                cur2 = conn.execute("INSERT INTO hrm_att_exceptions (employee_id, work_date, kind, minutes, status, "
                                    "created_at, updated_at) VALUES (?,?,?,?,'open',?,?)",
                                    (e["id"], day, kind, mins, now, now))
                n["new_exceptions"].append((e, kind, cur2.lastrowid))
                n["exceptions"] += 1
            elif x["status"] == "open" and x["minutes"] != mins:
                conn.execute("UPDATE hrm_att_exceptions SET minutes=?, updated_at=? WHERE id=?", (mins, now, x["id"]))
        for kind, x in have.items():
            if kind not in r["exceptions"] and x["status"] == "open":
                conn.execute("DELETE FROM hrm_att_exceptions WHERE id=?", (x["id"],))
        # overtime: only a pending computed row follows the punches; a decision stands
        hot = ots.get(e["id"], {})
        # a day whose computed overtime was already decided is not opened again under another category
        settled = any(o["source"] == "computed" and o["status"] != "pending" for o in hot.values())
        for cat, mins in r["ot"].items():
            o = hot.get(cat)
            if o is None and settled:
                continue
            if o is None:
                conn.execute("INSERT INTO hrm_overtime (employee_id, work_date, category, minutes, status, source, "
                             "created_at, updated_at) VALUES (?,?,?,?,'pending','computed',?,?)",
                             (e["id"], day, cat, mins, now, now))
                n["ot"] += 1
            elif o["status"] == "pending" and o["source"] == "computed" and o["minutes"] != mins:
                conn.execute("UPDATE hrm_overtime SET minutes=?, updated_at=? WHERE id=?", (mins, now, o["id"]))
        for cat, o in hot.items():
            if cat not in r["ot"] and o["status"] == "pending" and o["source"] == "computed":
                conn.execute("DELETE FROM hrm_overtime WHERE id=?", (o["id"],))
    return n


def _same_day_row(cur, vals):
    """REAL hours come back as float4 on PostgreSQL (7.83 -> 7.8299999): compare with a tolerance."""
    have = (cur["status"], cur["check_in"], cur["check_out"], cur.get("late_minutes"), cur.get("early_minutes"),
            cur.get("worked_minutes"), cur.get("shift_id"))
    return have == vals[:3] + vals[5:] and all(abs(float(cur[c] or 0) - v) < 0.005
                                              for c, v in (("worked_hours", vals[3]), ("ot_hours", vals[4])))


def build_range(conn, d_from, d_to, employee_ids=None, by="system"):
    d, out = as_date(d_from), {"days": 0, "written": 0, "exceptions": 0, "ot": 0, "closed_days": 0,
                               "new_exceptions": []}
    end = min(as_date(d_to), today())
    while d <= end:
        r = build_day(conn, d, employee_ids, by)
        if r.get("error") == "closed":
            out["closed_days"] += 1
        elif not r.get("error"):
            out["days"] += 1
            for key in ("written", "exceptions", "ot"):
                out[key] += r[key]
            out["new_exceptions"] += r["new_exceptions"]
        d += timedelta(days=1)
    return out


# ---- month totals (the payroll hand-off) ---------------------------------------------------
def _working_days(d_from, d_to, wk, hol):
    d, n = d_from, 0
    while d <= d_to:
        if d.weekday() not in wk and d.isoformat() not in hol:
            n += 1
        d += timedelta(days=1)
    return n


def month_totals(conn, period):
    """{emp_id: {worked_days, absent_days, unpaid_leave_days, penalties_days (Decimal),
    late_minutes, early_minutes (int), ot_minutes {cat: int}}} computed from the built days, for
    everyone employed on at least one day of the month (an exit mid-month included).
    penalties_days is 0 here: the payroll core turns late / early minutes into penalties."""
    first, last = period_range(period)
    a, b = first.isoformat(), last.isoformat()
    emps = [e for e in employees(conn, since=first) if not (hired_on(e) and hired_on(e) > last)]
    wk, hol = calendar(conn)
    zero = Decimal("0")
    out = {e["id"]: {"worked_days": zero, "absent_days": zero, "unpaid_leave_days": zero,
                     "penalties_days": zero, "sick_days": zero, "late_minutes": 0, "early_minutes": 0,
                     "ot_minutes": {}} for e in emps}
    for r in conn.execute("SELECT employee_id, COUNT(*) AS c FROM ppl_attendance WHERE work_date>=? AND work_date<=? "
                          "AND status IN ('present','late','mission') GROUP BY employee_id", (a, b)).fetchall():
        if r["employee_id"] in out:
            out[r["employee_id"]]["worked_days"] = k.days(r["c"])
    counted = "','".join(C.EXC_COUNTED)
    for r in conn.execute(f"SELECT employee_id, kind, COUNT(*) AS c, SUM(minutes) AS m FROM hrm_att_exceptions "
                          f"WHERE work_date>=? AND work_date<=? AND status IN ('{counted}') "
                          "GROUP BY employee_id, kind", (a, b)).fetchall():
        t = out.get(r["employee_id"])
        if t is None:
            continue
        if r["kind"] == "absence":
            t["absent_days"] = k.days(r["c"])
        elif r["kind"] == "late":
            t["late_minutes"] = int(r["m"] or 0)
        elif r["kind"] == "early_leave":
            t["early_minutes"] = int(r["m"] or 0)
    types = {r["code"]: dict(r) for r in conn.execute("SELECT code, is_paid, count_basis FROM hrm_leave_types").fetchall()}
    for r in conn.execute("SELECT employee_id, leave_type, from_date, to_date, days FROM ppl_leave WHERE status='approved' "
                          "AND from_date<=? AND to_date>=?", (b, a)).fetchall():
        t = out.get(r["employee_id"])
        lt = types.get(r["leave_type"] or "")
        sick = (r["leave_type"] or "") == "sick"        # paid at a reduced rate: payroll applies P-SICK-FACTOR
        if t is None or not lt or (lt["is_paid"] and not sick):
            continue
        s, e = max(as_date(r["from_date"]), first), min(as_date(r["to_date"]), last)
        n = _working_days(s, e, wk, hol) if lt["count_basis"] == "working" else (e - s).days + 1
        if r["days"] is not None and float(r["days"]) < 1:          # a half day stays a half day
            n = min(n, 1) * Decimal("0.5")
        t["sick_days" if sick and lt["is_paid"] else "unpaid_leave_days"] += k.days(n)
    for r in conn.execute("SELECT employee_id, category, SUM(minutes) AS m FROM hrm_overtime WHERE work_date>=? "
                          "AND work_date<=? AND status='approved' GROUP BY employee_id, category", (a, b)).fetchall():
        if r["employee_id"] in out:
            out[r["employee_id"]]["ot_minutes"][r["category"]] = int(r["m"] or 0)
    return out


def no_shift_count(conn, period):
    """Employees with working days in the month but no shift to judge them by (no default shift
    and no shifted roster day, or a planned roster day with no shift): their absences, late
    arrivals and missing punches are never flagged.
    shortcut: per employee, not per day; upgrade to a day_plan walk if partial gaps matter."""
    first, last = period_range(period)
    shs = shifts(conn)
    ros = {}
    for r in conn.execute("SELECT employee_id, shift_id FROM hrm_roster WHERE work_date>=? AND work_date<=? "
                          "AND status='planned'", (first.isoformat(), last.isoformat())).fetchall():
        ros.setdefault(r["employee_id"], set()).add(r["shift_id"])
    emps = [e for e in employees(conn, since=first) if not (hired_on(e) and hired_on(e) > last)]
    return sum(1 for e in emps if any(x not in shs for x in ros.get(e["id"], ()))
               or (e.get("shift_id") not in shs and not ros.get(e["id"])))


def close_blockers(conn, period):
    first, last = period_range(period)
    a, b = first.isoformat(), last.isoformat()
    pend = conn.execute("SELECT COUNT(*) AS c FROM hrm_time_requests WHERE status='pending' AND from_date<=? "
                        "AND COALESCE(to_date, from_date)>=?", (b, a)).fetchone()["c"]
    ot = conn.execute("SELECT COUNT(*) AS c FROM hrm_overtime WHERE status='pending' AND work_date>=? "
                      "AND work_date<=?", (a, b)).fetchone()["c"]
    # the employee must have had the chance to explain (deck P2.2 step 2) before the month freezes
    cut = (datetime.now(timezone.utc) - timedelta(days=C.CLOSE_EXC_GRACE_DAYS)).strftime(_FMT)
    young = conn.execute("SELECT COUNT(*) AS c FROM hrm_att_exceptions WHERE status='open' AND work_date>=? "
                         "AND work_date<=? AND created_at>?", (a, b, cut)).fetchone()["c"]
    return {"not_ended": last >= today(), "pending_requests": int(pend or 0), "pending_ot": int(ot or 0),
            "young_exceptions": int(young or 0), "no_shift": no_shift_count(conn, period),
            "settings_blocked": settings(conn).get("time.settings_status") != "confirmed"}


def close_period(conn, period, user):
    """Freeze the month. Refused while the month is running, a request is waiting for its
    manager, overtime is undecided, an exception is too new to have been explained, someone
    has no shift, or the time rules are not confirmed. A rebuild that surfaces new exceptions
    is refused too: {'error': 'new_exceptions', 'new': [...]} — the caller keeps the rebuild
    (commits it, rings the employees) so they can explain before the next attempt.
    Returns {'ok': True, 'employees': n} or {'error': code}."""
    if not valid_period(period):
        return {"error": "bad_period"}
    if is_closed(conn, period):
        return {"error": "already_closed"}
    bl = close_blockers(conn, period)
    if bl["not_ended"]:
        return {"error": "not_ended"}
    if bl["pending_requests"]:
        return {"error": "pending_requests"}
    for key in ("pending_ot", "young_exceptions", "no_shift", "settings_blocked"):
        if bl[key]:
            return {"error": key}
    first, last = period_range(period)
    built = build_range(conn, first, last, by=user.get("username"))
    if built["new_exceptions"]:
        return {"error": "new_exceptions", "new": built["new_exceptions"]}
    bl = close_blockers(conn, period)            # the rebuild can surface new overtime
    if bl["pending_ot"]:
        return {"error": "pending_ot"}
    totals = month_totals(conn, period)
    now = utcnow()
    conn.execute("DELETE FROM hrm_att_month_totals WHERE period=?", (period,))
    for emp, t in totals.items():
        conn.execute("INSERT INTO hrm_att_month_totals (employee_id, period, worked_days, absent_days, "
                     "unpaid_leave_days, penalties_days, sick_days, late_minutes, early_minutes, ot_minutes_json, created_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (emp, period, str(t["worked_days"]), str(t["absent_days"]), str(t["unpaid_leave_days"]),
                      str(t["penalties_days"]), str(t["sick_days"]), int(t["late_minutes"]), int(t["early_minutes"]),
                      json.dumps(t["ot_minutes"], sort_keys=True), now))
    if conn.execute("SELECT id FROM hrm_att_periods WHERE period=?", (period,)).fetchone():
        conn.execute("UPDATE hrm_att_periods SET status='closed', closed_by=?, closed_at=? WHERE period=?",
                     (user.get("username"), now, period))
    else:
        conn.execute("INSERT INTO hrm_att_periods (period, status, closed_by, closed_at) VALUES (?,'closed',?,?)",
                     (period, user.get("username"), now))
    return {"ok": True, "employees": len(totals)}


# ---- overtime headroom (asked BEFORE the hours are worked) ---------------------------------
def ot_headroom(conn, emp_id, d, adding=0):
    """Minutes used / cap / left for the day and the month, plus the day's scheduled shift and
    OT category. A cap that is not set is reported as unset, never as 'within limits'."""
    d = as_date(d)
    st = settings(conn)
    first, last = period_range(period_of(d))

    def used(a, b):
        r = conn.execute("SELECT COALESCE(SUM(minutes),0) AS m FROM hrm_overtime WHERE employee_id=? AND "
                         "work_date>=? AND work_date<=? AND status<>'rejected'", (emp_id, a.isoformat(), b.isoformat())).fetchone()
        return int(r["m"] or 0)
    out = {"windows": {}, "adding": max(0, int(adding or 0))}
    wins = [("daily", d, d, "time.ot_daily_cap_minutes"), ("monthly", first, last, "time.ot_monthly_cap_minutes")]
    # lane J: a weekly ceiling (Saturday..Friday), only once the time options are confirmed and it is set
    if st.get("time.opt_status") == "confirmed" and (st.get("time.opt.ot_weekly_cap_minutes") or "").strip():
        ws = d - timedelta(days=(d.weekday() - 5) % 7)
        wins.insert(1, ("weekly", ws, ws + timedelta(days=6), "time.opt.ot_weekly_cap_minutes"))
    for name, a, b, key in wins:
        u = used(a, b)
        cap = _int(st.get(key), None) if (st.get(key) or "").strip() else None
        left = None if cap is None else cap - u
        out["windows"][name] = {"used": u, "cap": cap, "left": left,
                                "status": "unset" if cap is None else ("over" if u + out["adding"] > cap else "ok")}
    e = employees(conn, [emp_id])
    status, sh = day_plan(conn, d, e)[emp_id] if e else ("planned", None)
    out["status"], out["shift"] = status, sh
    out["category"] = ("public_holiday" if status == "holiday" else "rest_day" if status == "off"
                       else _likely_ot(conn, sh, d, out["adding"]) if sh else "ordinary")
    out["scheduled"] = shift_minutes(sh) if sh and status == "planned" else 0
    out["rate"] = st.get(f"time.ot_rate.{out['category']}") or None
    return out


def _likely_ot(conn, sh, d, minutes):
    """The rate most of the planned minutes fall in when they follow the shift."""
    end = shift_window(sh, d)[1]
    m = split_ot(end, end + timedelta(minutes=minutes or 60), ot_window(conn))
    return max(m, key=m.get)


def purge_roster_outside_employment(conn, d_from, d_to, dry_run=True):
    """Roster rows for days nobody owed work: before the hire date or after the exit (lane A
    events). Open months only. -> number of rows (deleted unless dry_run)."""
    rows = conn.execute("SELECT r.id, r.employee_id, r.work_date, e.hire_date, e.joining_date FROM hrm_roster r "
                        "JOIN prob_employees e ON e.id=r.employee_id WHERE r.work_date>=? AND r.work_date<=?",
                        (as_date(d_from).isoformat(), as_date(d_to).isoformat())).fetchall()
    gone = exited_on(conn, {r["employee_id"] for r in rows})
    ids = []
    for r in rows:
        wd = as_date(r["work_date"])
        hire = as_date((r["hire_date"] or r["joining_date"] or "")[:10])
        if ((hire and wd < hire) or (gone.get(r["employee_id"]) and wd > gone[r["employee_id"]])) \
                and not is_closed(conn, period_of(wd)):
            ids.append(r["id"])
    if not dry_run:
        for i in ids:
            conn.execute("DELETE FROM hrm_roster WHERE id=?", (i,))
    return len(ids)
