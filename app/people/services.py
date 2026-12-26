"""
HR Core services — attendance, leave (single-writer balance ledger), skill
matrix, and the earned-minute piece-rate/incentive model.

The employee roster is READ from prob_employees and never written here.
Every money/quantity path states its invariant next to the formula.
"""
import math
from datetime import date, datetime, timedelta, timezone

from app.db import get_db
from app.timefmt import local
from .constants import (ATT_STATUS, WORKING_STATUSES, PRESENT_STATUSES,
                        OFF_FLOOR_STATUSES, STANDARD_DAY_HOURS, LEAVE_TYPES,
                        UNBALANCED_LEAVE_TYPES, MAX_LEAVE_DAYS,
                        CAPABLE_MIN_LEVEL, ROSTER_PAGE_LIMIT,
                        INCENTIVE_THRESHOLD_PCT, DEFAULT_RATE_PER_MINUTE,
                        MAX_EFFICIENCY_PCT, ABSENTEEISM_ALERT_PCT)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _d(s):
    """Parse YYYY-MM-DD (possibly with a time suffix) to date, or None."""
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def normalize_date(v=None):
    """Canonical ISO day for a page/query parameter — blank or garbage gives today.

    INVARIANT: the day a page RENDERS, the day it PRE-FILLS from and the day its
    form POSTS back must be the identical string. '2026-3-5' and '2026-03-05' are
    the same calendar day but only one of them matches a stored work_date, so a
    hand-edited ?d=2026-3-5 would render a blank day-entry page for a day that is
    already marked — and one click of Save then overwrites every absence with a
    blank 'present'. Every READ entry point parses the day through here; the write
    path (save_attendance_day) still refuses an unparseable day outright rather
    than defaulting it to today."""
    return str(_d(v) or date.today())


def _f(v, default=0.0):
    """Coerce a form value to float. Blank/None/garbage -> default, never a 500.
    INVARIANT: inf and nan never leave this function — '1e999' or 'inf' typed into
    a pieces/OT/efficiency box would otherwise be stored as an infinite quantity
    and poison every SUM built on it."""
    try:
        s = str(v).replace("\u066b", ".").replace("\u066c", "").strip()      # Arabic decimal / thousands marks
        if s in ("", "None"):
            return default
        f = float(s)
    except (TypeError, ValueError, OverflowError):
        return default
    return f if math.isfinite(f) else default


def _i(v, default=0):
    """Same contract as _f, as an int. int(float('inf')) raises OverflowError, so
    the non-finite screen above has to happen first or a form field turns into a 500."""
    f = _f(v, None)
    if f is None:
        return default
    try:
        return int(f)
    except (TypeError, ValueError, OverflowError):
        return default


def _pct(part, whole):
    """Percentage with the division-by-zero case pinned to 0 (no rows = no rate)."""
    return round(100.0 * part / whole, 1) if whole else 0.0


def _bell(conn, severity, title, message, link="/people"):
    conn.execute("INSERT INTO notifications (severity,module,title,message,link,created_at) "
                 "VALUES (?,?,?,?,?,?)", (severity, "people", title, message, link, _now()))


def _bell_once(conn, ext_key, severity, title, message, link="/people"):
    """Bell alert deduplicated on the shared notifications.ext_key — no extra
    'alerted' column needed for once-per-day alerts."""
    if conn.execute("SELECT id FROM notifications WHERE ext_key=?", (ext_key,)).fetchone():
        return False
    conn.execute("INSERT INTO notifications (severity,module,title,message,link,ext_key,created_at) "
                 "VALUES (?,?,?,?,?,?,?)", (severity, "people", title, message, link, ext_key, _now()))
    return True


# ==========================================================================
# Roster (READ-ONLY view of prob_employees — the platform employee master)
# ==========================================================================
_EMP_COLS = ("e.id, e.employee_code, e.employee_name, e.department, e.section, e.designation")


def _employee_ids(conn):
    """Every id on the employee master. A row that is not on the roster must never
    receive an attendance, skill or payroll record — it would be invisible in every
    listing (they all inner-join the roster) yet still counted by the alert sweep."""
    try:
        return {r["id"] for r in conn.execute("SELECT id FROM prob_employees").fetchall()}
    except Exception:
        return set()


def _employee_exists(conn, employee_id):
    try:
        return bool(conn.execute("SELECT id FROM prob_employees WHERE id=?",
                                 (employee_id,)).fetchone())
    except Exception:
        return False


def _employees(conn, department=None, limit=ROSTER_PAGE_LIMIT):
    sql = ("SELECT " + _EMP_COLS + " FROM prob_employees e "
           "WHERE e.is_deleted=0 AND e.active=1")
    args = []
    if department:
        sql += " AND e.department=?"; args.append(department)
    sql += " ORDER BY e.department, e.employee_code LIMIT ?"
    args.append(limit)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:
        return []      # probation module absent/unseeded — degrade to an empty roster


def employees(department=None, limit=ROSTER_PAGE_LIMIT):
    conn = get_db()
    try:
        return _employees(conn, department, limit)
    finally:
        conn.close()


def departments():
    conn = get_db()
    try:
        return [r["department"] for r in conn.execute(
            "SELECT DISTINCT department FROM prob_employees WHERE is_deleted=0 AND active=1 "
            "AND department IS NOT NULL AND department<>'' ORDER BY department").fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


# ==========================================================================
# Attendance
# ==========================================================================
def _hours(cin, cout):
    """Worked hours between two HH:MM stamps. An out time before the in time is a
    night shift that crossed midnight, so it wraps +24h. None if either is blank."""
    def mins(t):
        try:
            h, m = str(t).strip().split(":")[:2]
            h, m = int(h), int(m)
        except (ValueError, TypeError, AttributeError):
            return None
        # a clock stamp outside a real 24h day ("99:99") is garbage, not a shift
        return h * 60 + m if 0 <= h <= 23 and 0 <= m <= 59 else None
    a, b = mins(cin), mins(cout)
    if a is None or b is None:
        return None
    diff = b - a
    if diff < 0:
        diff += 24 * 60
    return round(diff / 60.0, 2)


def save_attendance_day(work_date, rows, user):
    """Bulk day entry. One row per employee for `work_date`, upserted on the
    (employee_id, work_date) unique index so re-posting the day corrects it
    instead of duplicating. Returns the number of rows written."""
    wd = _d(work_date)
    if not wd:
        return 0
    wd = str(wd)
    who = (user or {}).get("username")
    conn = get_db()
    try:
        try:                    # lane B: a closed attendance month is frozen (payroll has it)
            if conn.execute("SELECT id FROM hrm_att_periods WHERE period=? AND status='closed'",
                            (wd[:7],)).fetchone():
                return 0
        except Exception:
            conn.rollback()
        valid = _employee_ids(conn)
        n = 0
        for r in rows or []:
            emp = _i(r.get("employee_id"))
            if not emp or emp not in valid:
                continue           # forged / stale employee id — never write an orphan row
            st = (r.get("status") or "present").strip()
            if st not in ATT_STATUS:
                st = "present"
            cin = (r.get("check_in") or "").strip() or None
            cout = (r.get("check_out") or "").strip() or None
            if st in OFF_FLOOR_STATUSES:
                # absent / on leave / holiday / off = not on the floor. The day-entry
                # form keeps the previously saved clock pair in its inputs, so flipping
                # the status would otherwise re-post those times and pay 9 h + OT for a
                # day the operator never worked. Zero the whole shift, stamps included.
                cin = cout = None
                worked, ot = 0.0, 0.0
            else:
                worked = _hours(cin, cout)
                if worked is None:
                    # no clock pair — a day on the floor is the standard day, else 0
                    worked = STANDARD_DAY_HOURS if st in PRESENT_STATUSES else 0.0
                # Overtime is a paid quantity, so it is bounded at both ends: a
                # negative entry is a typo (never a credit) and a calendar day only
                # holds 24 hours, so worked + OT can never exceed it. Without the
                # upper bound "800" fat-fingered into one OT box lands whole in the
                # factory overtime KPI.
                ot = min(max(0.0, _f(r.get("ot_hours"))), max(0.0, 24.0 - worked))
            ex = conn.execute("SELECT id FROM ppl_attendance WHERE employee_id=? AND work_date=?",
                              (emp, wd)).fetchone()
            if ex:
                conn.execute(
                    "UPDATE ppl_attendance SET status=?, check_in=?, check_out=?, worked_hours=?, "
                    "ot_hours=?, updated_at=?, source='manual' WHERE id=?",   # lane B: the build keeps a manual day
                    (st, cin, cout, worked, ot, _now(), ex["id"]))
            else:
                conn.execute(
                    "INSERT INTO ppl_attendance (employee_id,work_date,status,check_in,check_out,"
                    "worked_hours,ot_hours,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (emp, wd, st, cin, cout, worked, ot, who, _now()))
            n += 1
        conn.commit()
    finally:
        conn.close()
    if n:
        absence_sweep(wd)
    return n


def list_attendance(work_date=None, employee_id=None, department=None, limit=300):
    conn = get_db()
    try:
        sql = ("SELECT a.*, e.employee_code, e.employee_name, e.department, e.section "
               "FROM ppl_attendance a JOIN prob_employees e ON e.id=a.employee_id WHERE 1=1")
        args = []
        if work_date:
            # same day, whatever the caller spelled it like (see normalize_date)
            sql += " AND a.work_date=?"; args.append(str(_d(work_date) or work_date)[:10])
        if employee_id:
            sql += " AND a.employee_id=?"; args.append(_i(employee_id))
        if department:
            sql += " AND e.department=?"; args.append(department)
        sql += " ORDER BY a.work_date DESC, e.employee_code LIMIT ?"
        args.append(limit)
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def attendance_for(work_date, employee_ids):
    """Existing rows for EXACTLY the employees the day-entry form is about to list,
    keyed by employee id.

    INVARIANT: the pre-fill must cover every line the form posts back. Deriving it
    from a separately ordered+limited listing (list_attendance) breaks the moment
    the roster outgrows either limit: a line that is listed but not pre-filled
    posts back as a blank 'present' and silently overwrites a marked absence."""
    ids = [i for i in (_i(x) for x in (employee_ids or [])) if i]
    if not ids:
        return {}
    wd = _d(work_date)
    if not wd:
        return {}          # an unparseable day pre-fills nothing and saves nothing
    wd = str(wd)
    conn = get_db()
    try:
        out = {}
        for i in range(0, len(ids), 400):      # stay well inside SQLite's bound-param cap
            chunk = ids[i:i + 400]
            marks = ",".join("?" for _ in chunk)
            sql = ("SELECT * FROM ppl_attendance WHERE work_date=? AND employee_id IN ("
                   + marks + ")")
            for r in conn.execute(sql, [wd] + chunk).fetchall():
                out[r["employee_id"]] = dict(r)
        return out
    except Exception:
        return {}
    finally:
        conn.close()


def attendance_stats(from_date, to_date, department=None):
    """Attendance % and absenteeism % over a date range.

        scheduled = rows with a WORKING status (holiday/off are not scheduled)
        attendance %  = (present + late) / scheduled x 100
        absenteeism % = absent / scheduled x 100
    Both are 0 when nothing is scheduled — never a ZeroDivisionError."""
    a, b = _d(from_date), _d(to_date)
    if not a or not b or b < a:
        return {"scheduled": 0, "present": 0, "absent": 0, "late": 0, "leave": 0,
                "ot_hours": 0.0, "attendance_pct": 0.0, "absenteeism_pct": 0.0, "by_dept": []}
    conn = get_db()
    try:
        sql = ("SELECT e.department AS dept, a.status AS st, COUNT(*) AS c, "
               "SUM(COALESCE(a.ot_hours,0)) AS ot FROM ppl_attendance a "
               "JOIN prob_employees e ON e.id=a.employee_id "
               "WHERE a.work_date>=? AND a.work_date<=?")
        args = [str(a), str(b)]
        if department:
            sql += " AND e.department=?"; args.append(department)
        sql += " GROUP BY e.department, a.status"
        try:
            rows = conn.execute(sql, args).fetchall()
        except Exception:
            rows = []
        tot = {"present": 0, "absent": 0, "late": 0, "leave": 0, "holiday": 0, "off": 0}
        ot_total = 0.0
        by = {}
        for r in rows:
            st = r["st"] or "present"
            c = int(r["c"] or 0)
            tot[st] = tot.get(st, 0) + c
            ot_total += float(r["ot"] or 0)
            d = by.setdefault(r["dept"] or "—", {"department": r["dept"] or "—", "scheduled": 0,
                                                 "present": 0, "absent": 0})
            if st in WORKING_STATUSES:
                d["scheduled"] += c
            if st in PRESENT_STATUSES:
                d["present"] += c
            if st == "absent":
                d["absent"] += c
        scheduled = sum(tot.get(s, 0) for s in WORKING_STATUSES)
        present = sum(tot.get(s, 0) for s in PRESENT_STATUSES)
        for d in by.values():
            d["attendance_pct"] = _pct(d["present"], d["scheduled"])
            d["absenteeism_pct"] = _pct(d["absent"], d["scheduled"])
        return {
            "scheduled": scheduled, "present": present, "absent": tot.get("absent", 0),
            "late": tot.get("late", 0), "leave": tot.get("leave", 0),
            "ot_hours": round(ot_total, 2),
            "attendance_pct": _pct(present, scheduled),
            "absenteeism_pct": _pct(tot.get("absent", 0), scheduled),
            "by_dept": sorted(by.values(), key=lambda x: x["department"]),
        }
    finally:
        conn.close()


def absence_sweep(work_date=None):
    """Raise one bell alert per day when that day's absenteeism exceeds the
    threshold. Deduplicated on notifications.ext_key. Never raises."""
    wd = str(_d(work_date) or date.today())
    try:
        conn = get_db()
    except Exception:
        return
    try:
        rows = conn.execute(
            "SELECT status AS st, COUNT(*) AS c FROM ppl_attendance WHERE work_date=? GROUP BY status",
            (wd,)).fetchall()
        counts = {r["st"]: int(r["c"] or 0) for r in rows}
        scheduled = sum(counts.get(s, 0) for s in WORKING_STATUSES)
        absent = counts.get("absent", 0)
        pct = _pct(absent, scheduled)
        if scheduled and pct > ABSENTEEISM_ALERT_PCT:
            _bell_once(conn, f"ppl_abs_{wd}", "warning", f"Absenteeism {pct}% on {wd}",
                       f"{absent} of {scheduled} scheduled staff absent on {wd} — above the "
                       f"{ABSENTEEISM_ALERT_PCT}% threshold. Line plans need rebalancing.",
                       "/people/attendance?d=" + wd)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()


# ==========================================================================
# Leave
# ==========================================================================
def leave_days(from_date, to_date):
    """Inclusive calendar days between two dates. 0 when unparseable or reversed."""
    a, b = _d(from_date), _d(to_date)
    if not a or not b or b < a:
        return 0.0
    return float((b - a).days + 1)


# --- lane B (HR time & leave): the balance lives in hrm_leave_ledger; ppl_leave_balance
# is the derived copy app.hrm.time.ledger rewrites after every entry.
def _balance_row(conn, employee_id, leave_type, year):
    """The derived (employee, type, year) row, from the ledger. Until HR confirms a leave rule for
    this type, a year with no entry gets the legacy /people default as a labelled accrual (what
    /people granted before the HR module); afterwards entitlement comes only from the accrual run."""
    from app.hrm.time import ledger as _lg
    from .constants import DEFAULT_ENTITLEMENT
    dflt = DEFAULT_ENTITLEMENT.get(leave_type, 0)
    if dflt > 0 and not _lg.year_summary(conn, employee_id, leave_type, int(year))["entries"] \
            and not conn.execute("SELECT 1 FROM hrm_leave_rules WHERE leave_type=? AND status='confirmed' "
                                 "LIMIT 1", (leave_type,)).fetchone():
        _lg.entry(conn, employee_id, leave_type, "accrual", str(dflt), f"{int(year)}-01-01",
                  f"legacy_default:{int(year)}", "people")
    _lg.sync_ppl(conn, employee_id, leave_type, int(year))
    return dict(conn.execute("SELECT * FROM ppl_leave_balance WHERE employee_id=? AND leave_type=? AND year=?",
                             (employee_id, leave_type, int(year))).fetchone())


def _apply_balance(conn, employee_id, leave_type, year, delta, leave_id=None, on=None):
    """The ONLY /people writer of the balance, as ledger entries. `delta` is signed:
    +days when an approval consumes entitlement, -days when an approved leave is
    reversed (a reversal adjust, once per leave: the balance_applied latch).
    INVARIANT: taken never goes below 0 (a double-restore cannot mint days)."""
    from app.hrm.time import ledger as _lg
    b = _balance_row(conn, employee_id, leave_type, year)
    day = str(on or f"{int(year)}-01-01")[:10]
    ref = f"ppl_leave:{leave_id}" if leave_id else f"ppl_adjust:{_now()}"
    if delta > 0:
        _lg.entry(conn, employee_id, leave_type, "taken", str(round(delta, 3)), day, ref, "people")
    elif delta < 0 and (b["taken"] or 0) > 0:
        back = min(-delta, float(b["taken"] or 0))
        _lg.entry(conn, employee_id, leave_type, "adjust", str(round(back, 3)), day, ref + _lg.REVERSE, "people")
    return round(float(_lg.year_summary(conn, employee_id, leave_type, int(year))["taken"]), 2)


def get_balance(employee_id, leave_type, year=None):
    conn = get_db()
    try:
        emp = _i(employee_id)
        if not _employee_exists(conn, emp):
            # never open an entitlement ledger for somebody who is not on the roster:
            # the row would be invisible in every listing (they all join the roster)
            # yet would report a full 21-day entitlement to whoever asked for it.
            return {"employee_id": emp, "leave_type": leave_type,
                    "year": year or date.today().year,
                    "entitled": 0.0, "taken": 0.0, "remaining": 0.0}
        b = _balance_row(conn, emp, leave_type, year or date.today().year)
        conn.commit()
        ent, tk = float(b["entitled"] or 0), float(b["taken"] or 0)
        return {"employee_id": b["employee_id"], "leave_type": b["leave_type"], "year": b["year"],
                "entitled": ent, "taken": tk, "remaining": round(ent - tk, 2)}
    finally:
        conn.close()


def list_balances(employee_id=None, year=None):
    conn = get_db()
    try:
        sql = ("SELECT b.*, e.employee_code, e.employee_name, e.department "
               "FROM ppl_leave_balance b JOIN prob_employees e ON e.id=b.employee_id WHERE b.year=?")
        args = [int(year or date.today().year)]
        if employee_id:
            sql += " AND b.employee_id=?"; args.append(_i(employee_id))
        sql += " ORDER BY e.employee_code, b.leave_type"
        out = []
        for r in conn.execute(sql, args).fetchall():
            d = dict(r)
            d["remaining"] = round(float(d["entitled"] or 0) - float(d["taken"] or 0), 2)
            out.append(d)
        return out
    except Exception:
        return []
    finally:
        conn.close()


def list_leave(status=None, employee_id=None, limit=200):
    conn = get_db()
    try:
        sql = ("SELECT l.*, e.employee_code, e.employee_name, e.department "
               "FROM ppl_leave l JOIN prob_employees e ON e.id=l.employee_id WHERE 1=1")
        args = []
        if status:
            sql += " AND l.status=?"; args.append(status)
        if employee_id:
            sql += " AND l.employee_id=?"; args.append(_i(employee_id))
        sql += (" ORDER BY CASE l.status WHEN 'pending' THEN 0 ELSE 1 END, "
                "l.from_date DESC, l.id DESC LIMIT ?")
        args.append(limit)
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def _days_by_year(fd, td):
    """[(year, first day in it, days)]: leave over New Year is charged to each year for its own days."""
    a, b = _d(fd), _d(td)
    return [(y, str(max(a, date(y, 1, 1))), leave_days(max(a, date(y, 1, 1)), min(b, date(y, 12, 31))))
            for y in range(a.year, b.year + 1)]


def _short(conn, emp, lt, fd, td):
    """True when some year's balance does not cover its own days."""
    for year, _on, days in _days_by_year(fd, td):
        b = _balance_row(conn, emp, lt, year)
        if days > round(float(b["entitled"] or 0) - float(b["taken"] or 0), 2):
            return True
    return False


def _lane_b_leave_guard(conn, emp, fd, td):
    """lane B: refuse days an HR time request already holds, and closed attendance months."""
    try:
        if conn.execute("SELECT id FROM hrm_time_requests WHERE employee_id=? AND kind='leave' "
                        "AND status IN ('pending','approved') AND from_date<=? AND to_date>=?",
                        (emp, str(td), str(fd))).fetchone():
            return "overlaps_existing"
        if conn.execute("SELECT id FROM hrm_att_periods WHERE status='closed' AND period>=? AND period<=?",
                        (str(fd)[:7], str(td)[:7])).fetchone():
            return "hrm.leave.err.period_closed"
    except Exception:
        conn.rollback()
    return None


def request_leave(data, user):
    """Raise a leave request. Returns (ok, leave_id | reason).
    RULE: days requested may not exceed the remaining balance for that type —
    unpaid leave is the only type with no entitlement and so is never checked."""
    emp = _i((data or {}).get("employee_id"))
    lt = ((data or {}).get("leave_type") or "annual").strip().lower()
    if lt not in LEAVE_TYPES:
        lt = "other"
    fd, td = _d((data or {}).get("from_date")), _d((data or {}).get("to_date"))
    days = leave_days(fd, td)
    if not emp:
        return False, "employee_required"
    if days <= 0:
        return False, "bad_dates"
    if days > MAX_LEAVE_DAYS:
        return False, "range_too_long"
    conn = get_db()
    try:
        if not _employee_exists(conn, emp):
            return False, "employee_not_found"
        # One employee cannot hold two LIVE requests over the same calendar days:
        # approving both would charge the balance twice for a single absence.
        if conn.execute("SELECT id FROM ppl_leave WHERE employee_id=? "
                        "AND status IN ('pending','approved') AND from_date<=? AND to_date>=?",
                        (emp, str(td), str(fd))).fetchone():
            return False, "overlaps_existing"
        why = _lane_b_leave_guard(conn, emp, fd, td)
        if why:
            return False, why
        if lt not in UNBALANCED_LEAVE_TYPES and _short(conn, emp, lt, fd, td):
            return False, "insufficient_balance"
        cur = conn.execute(
            "INSERT INTO ppl_leave (employee_id,leave_type,from_date,to_date,days,reason,status,"
            "balance_applied,created_by,created_at) VALUES (?,?,?,?,?,?,'pending',0,?,?)",
            (emp, lt, str(fd), str(td), days,
             data.get("reason"), (user or {}).get("username"), _now()))
        lid = cur.lastrowid
        e = conn.execute("SELECT employee_name FROM prob_employees WHERE id=?", (emp,)).fetchone()
        _bell(conn, "info", "Leave request pending approval",
              f"{(e['employee_name'] if e else 'Employee')} requested {days:g} day(s) {lt} leave "
              f"({fd} → {td}).", "/people/leave?status=pending")
        conn.commit()
        return True, lid
    finally:
        conn.close()


def decide_leave(leave_id, action, user):
    """approve / reject / cancel a leave request. Returns (ok, reason).

    IDEMPOTENCY: the balance is deducted exactly once, latched by
    ppl_leave.balance_applied. Approving an already-approved request is refused,
    and rejecting/cancelling an approved one restores the balance exactly once."""
    conn = get_db()
    try:
        # lock before reading: two presses must not both take the days
        conn.execute("UPDATE ppl_leave SET status=status WHERE id=?", (_i(leave_id),))
        lv = conn.execute("SELECT * FROM ppl_leave WHERE id=?", (_i(leave_id),)).fetchone()
        if not lv:
            return False, "not_found"
        lv = dict(lv)
        if lv.get("hrm_request_id"):        # lane B: decided by the direct manager in the HR workflow
            return False, "hrm.leave.msg.managed_in_hr"
        lt = lv["leave_type"] or "annual"
        who = (user or {}).get("username")
        from app.hrm.workflow import _subject_users
        # nobody decides their own leave; taking back a request still pending is not a decision
        if (user or {}).get("id") in _subject_users(conn, lv["employee_id"]) and \
                not (action == "cancel" and lv["status"] == "pending"):
            return False, "self_approval"
        why = _lane_b_leave_guard(conn, lv["employee_id"], lv["from_date"], lv["to_date"])
        if why == "hrm.leave.err.period_closed" or (why and action == "approve"):
            return False, why
        if action == "approve":
            if lv["status"] == "approved":
                return False, "already_approved"       # the classic double-deduct guard
            if lv["status"] in ("rejected", "cancelled"):
                return False, "already_decided"
            applied = 0 if lt in UNBALANCED_LEAVE_TYPES else 1
            # claim the request first: of two decisions at the same moment one finds nothing to update
            if not (conn.execute("UPDATE ppl_leave SET status='approved', approver=?, decided_at=?, balance_applied=? "
                                 "WHERE id=? AND status='pending'", (who, _now(), applied, lv["id"])).rowcount or 0):
                conn.rollback()
                return False, "already_decided"
            if applied:
                # re-check at decision time: other leave may have been approved since
                if _short(conn, lv["employee_id"], lt, lv["from_date"], lv["to_date"]):
                    conn.rollback()
                    return False, "insufficient_balance"
                for year, on, days in _days_by_year(lv["from_date"], lv["to_date"]):
                    _apply_balance(conn, lv["employee_id"], lt, year, days, lv["id"], on)
            conn.commit()
            return True, "approved"
        if action in ("reject", "cancel"):
            target = "rejected" if action == "reject" else "cancelled"
            if lv["status"] == target:
                return False, "already_decided"
            if not (conn.execute("UPDATE ppl_leave SET status=?, approver=?, decided_at=?, balance_applied=0 "
                                 "WHERE id=? AND status=?", (target, who, _now(), lv["id"], lv["status"])).rowcount or 0):
                conn.rollback()
                return False, "already_decided"
            if lv["balance_applied"]:           # give back what was charged, year by year, once
                charged = [(r["year"], r["entry_date"], abs(float(r["days"]))) for r in conn.execute(
                    "SELECT year, entry_date, days FROM hrm_leave_ledger WHERE ref=? AND entry_kind='taken'",
                    (f"ppl_leave:{lv['id']}",)).fetchall()] or _days_by_year(lv["from_date"], lv["to_date"])
                for year, on, days in charged:
                    _apply_balance(conn, lv["employee_id"], lt, year, -days, lv["id"], on)
            conn.commit()
            return True, target
        return False, "bad_action"
    finally:
        conn.close()


# ==========================================================================
# Skill matrix
# ==========================================================================
def set_skill(employee_id, operation, level, efficiency_pct, user):
    """Upsert one matrix cell. Level is clamped to 1..5 and efficiency to >= 0."""
    emp = _i(employee_id)
    op = (operation or "").strip()
    if not emp or not op:
        return False, "employee_and_operation_required"
    lvl = min(5, max(1, _i(level, 1)))
    eff = max(0.0, _f(efficiency_pct))
    conn = get_db()
    try:
        if not _employee_exists(conn, emp):
            return False, "employee_not_found"
        ex = conn.execute("SELECT id FROM ppl_skills WHERE employee_id=? AND operation=?",
                          (emp, op)).fetchone()
        if ex:
            conn.execute("UPDATE ppl_skills SET level=?, efficiency_pct=?, updated_by=?, updated_at=? "
                         "WHERE id=?", (lvl, eff, (user or {}).get("username"), _now(), ex["id"]))
        else:
            conn.execute("INSERT INTO ppl_skills (employee_id,operation,level,efficiency_pct,"
                         "updated_by,updated_at) VALUES (?,?,?,?,?,?)",
                         (emp, op, lvl, eff, (user or {}).get("username"), _now()))
        conn.commit()
        return True, "saved"
    finally:
        conn.close()


def best_operators(operation, min_level=CAPABLE_MIN_LEVEL, limit=10):
    """Ranked operators capable of `operation` — the input to skill-based line
    allocation (planning/MES call this). Ranked by measured efficiency then level,
    both descending. Level 1 is a trainee and is excluded by default."""
    op = (operation or "").strip()
    if not op:
        return []
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT s.employee_id, s.operation, s.level, s.efficiency_pct, "
            "e.employee_code, e.employee_name, e.department, e.section "
            "FROM ppl_skills s JOIN prob_employees e ON e.id=s.employee_id "
            "WHERE s.operation=? AND s.level>=? AND e.is_deleted=0 AND e.active=1 "
            "ORDER BY s.efficiency_pct DESC, s.level DESC, e.employee_code LIMIT ?",
            (op, _i(min_level, CAPABLE_MIN_LEVEL), limit)).fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def skill_matrix(department=None, limit=ROSTER_PAGE_LIMIT):
    """employee x operation grid + per-employee coverage (how many operations they
    can run and their average level) — the other half of line allocation.
    Same roster cap as every other page: a lower limit would silently hide rated
    operators from the allocation grid with nothing on screen to say so."""
    conn = get_db()
    try:
        emps = _employees(conn, department=department, limit=limit)
        if not emps:
            return {"operations": [], "rows": []}
        ids = [e["id"] for e in emps]
        skills = []
        try:
            for i in range(0, len(ids), 400):   # stay inside SQLite's bound-param cap
                chunk = ids[i:i + 400]
                marks = ",".join("?" for _ in chunk)
                skills += conn.execute(
                    "SELECT * FROM ppl_skills WHERE employee_id IN (" + marks + ")",
                    chunk).fetchall()
        except Exception:
            skills = []
        ops = sorted({s["operation"] for s in skills})
        by_emp = {}
        for s in skills:
            by_emp.setdefault(s["employee_id"], {})[s["operation"]] = {
                "level": s["level"], "eff": s["efficiency_pct"]}
        rows = []
        for e in emps:
            cells = by_emp.get(e["id"], {})
            lv = [c["level"] or 0 for c in cells.values()]
            e = dict(e)
            e["cells"] = cells
            e["ops_count"] = len(cells)
            e["avg_level"] = round(sum(lv) / len(lv), 1) if lv else 0.0
            rows.append(e)
        return {"operations": ops, "rows": rows}
    finally:
        conn.close()


# ==========================================================================
# Piece-rate / incentive  (earned-minute model)
# ==========================================================================
def compute_incentive(pieces, smv, minutes_worked,
                      rate_per_minute=None, threshold_pct=None):
    """The earned-minute incentive model — the fair garment standard.

        earned_minutes = pieces x SMV
        efficiency %   = earned_minutes / minutes_worked x 100
        threshold_min  = minutes_worked x threshold % / 100
        incentive      = max(0, earned_minutes - threshold_min) x rate_per_minute

    INVARIANTS:
      * incentive is NEVER negative — below the threshold an operator earns 0,
        there is no clawback;
      * with no minutes worked there is no shift to pay against, so every derived
        figure is 0 (this also removes the division by zero);
      * negative pieces/SMV/minutes are impossible physical quantities and are
        clamped to 0 so a typo can never create a payable.
    """
    p = max(0.0, _f(pieces))
    s = max(0.0, _f(smv))
    mw = max(0.0, _f(minutes_worked))
    # blank / None / non-numeric falls back to the scheme default; an explicit 0 rate
    # is a real choice (no incentive scheme on that line) and is honoured.
    rate = max(0.0, _f(rate_per_minute, DEFAULT_RATE_PER_MINUTE))
    thr = max(0.0, _f(threshold_pct, INCENTIVE_THRESHOLD_PCT))
    earned = round(p * s, 2)
    if mw <= 0:
        return {"earned_minutes": 0.0, "efficiency_pct": 0.0, "incentive": 0.0,
                "minutes_worked": 0.0, "rate_per_minute": rate, "threshold_pct": thr}
    eff = round(100.0 * earned / mw, 2)
    threshold_min = mw * thr / 100.0
    incentive = round(max(0.0, earned - threshold_min) * rate, 2)
    return {"earned_minutes": earned, "efficiency_pct": eff, "incentive": incentive,
            "minutes_worked": mw, "rate_per_minute": rate, "threshold_pct": thr}


def add_piece_rate(data, user):
    """Record one operator-day-operation output. Returns (ok, id | reason)."""
    emp = _i((data or {}).get("employee_id"))
    wd = _d((data or {}).get("work_date")) or date.today()
    smv = _f((data or {}).get("smv"))
    mw = _f((data or {}).get("minutes_worked"))
    if not emp:
        return False, "employee_required"
    if smv <= 0:
        return False, "bad_smv"
    if mw <= 0:
        return False, "bad_minutes"          # no shift = nothing to pay against
    c = compute_incentive(data.get("pieces"), smv, mw,
                          data.get("rate_per_minute"), data.get("threshold_pct"))
    # An implausible output is a typo, not a record-breaking shift, and this is the
    # trust boundary of a payroll figure — refuse it so the supervisor fixes the
    # number instead of a clamp quietly deciding what they meant.
    if c["efficiency_pct"] > MAX_EFFICIENCY_PCT:
        return False, "implausible_output"
    order_id = _i(data.get("order_id")) or None
    op = (data.get("operation") or "").strip() or None
    pieces = max(0.0, _f(data.get("pieces")))
    conn = get_db()
    try:
        if not _employee_exists(conn, emp):
            return False, "employee_not_found"     # never create a payable for a ghost
        # A re-submitted form (double click, browser retry, back-and-save) must not pay
        # the same shift twice. An IDENTICAL row — same operator, day, operation, order,
        # pieces AND minutes — is a duplicate post, never a second real shift; a second
        # entry with a different quantity or operation still records normally.
        if conn.execute(
                "SELECT id FROM ppl_piece_rate WHERE employee_id=? AND work_date=? "
                "AND COALESCE(operation,'')=? AND COALESCE(order_id,0)=? "
                "AND pieces=? AND minutes_worked=?",
                (emp, str(wd), op or "", order_id or 0, pieces, mw)).fetchone():
            return False, "duplicate_entry"
        # Provenance only. The SMV stays the SNAPSHOT that was typed, every figure
        # in `c` was already computed from it above, and nothing here can move a
        # payable — it just records whether that number came from the operation
        # bulletin or straight off a supervisor's head.
        from app.services.smv import smv_for, source_of
        src = source_of(smv, smv_for(conn, order_id=order_id, operation=op)["sources"])
        cur = conn.execute(
            "INSERT INTO ppl_piece_rate (employee_id,work_date,operation,order_id,pieces,smv,"
            "smv_source,minutes_worked,rate_per_minute,threshold_pct,earned_minutes,efficiency_pct,"
            "incentive,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (emp, str(wd), op, order_id, pieces, smv, src, mw,
             c["rate_per_minute"], c["threshold_pct"],
             c["earned_minutes"], c["efficiency_pct"], c["incentive"],
             (user or {}).get("username"), _now()))
        conn.commit()
        return True, cur.lastrowid
    finally:
        conn.close()


def list_piece_rate(from_date=None, to_date=None, employee_id=None, limit=200):
    conn = get_db()
    try:
        sql = ("SELECT p.*, e.employee_code, e.employee_name, e.department, o.order_no "
               "FROM ppl_piece_rate p JOIN prob_employees e ON e.id=p.employee_id "
               "LEFT JOIN ord_orders o ON o.id=p.order_id WHERE 1=1")
        args = []
        if from_date:
            sql += " AND p.work_date>=?"; args.append(str(_d(from_date) or from_date)[:10])
        if to_date:
            sql += " AND p.work_date<=?"; args.append(str(_d(to_date) or to_date)[:10])
        if employee_id:
            sql += " AND p.employee_id=?"; args.append(_i(employee_id))
        sql += " ORDER BY p.work_date DESC, p.id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def incentive_summary(from_date, to_date):
    """Period totals + the operator ranking.
    The headline efficiency is MINUTE-WEIGHTED (total earned / total worked), not
    a mean of daily percentages — averaging percentages over unequal shifts lies."""
    conn = get_db()
    try:
        try:
            rows = conn.execute(
                "SELECT p.employee_id, e.employee_code, e.employee_name, e.department, "
                "SUM(COALESCE(p.earned_minutes,0)) AS em, SUM(COALESCE(p.minutes_worked,0)) AS mw, "
                "SUM(COALESCE(p.pieces,0)) AS pcs, SUM(COALESCE(p.incentive,0)) AS inc, "
                # DAYS worked, not records: a second operation on the same shift is a
                # second row, and COUNT(*) would report a one-day operator as two days.
                "COUNT(DISTINCT p.work_date) AS days FROM ppl_piece_rate p "
                "JOIN prob_employees e ON e.id=p.employee_id "
                "WHERE p.work_date>=? AND p.work_date<=? "
                "GROUP BY p.employee_id, e.employee_code, e.employee_name, e.department",
                (str(_d(from_date) or from_date)[:10],
                 str(_d(to_date) or to_date)[:10])).fetchall()
        except Exception:
            rows = []
        out, t_em, t_mw, t_inc, t_pcs = [], 0.0, 0.0, 0.0, 0.0
        for r in rows:
            em, mw = float(r["em"] or 0), float(r["mw"] or 0)
            t_em += em; t_mw += mw
            t_inc += float(r["inc"] or 0); t_pcs += float(r["pcs"] or 0)
            out.append({"employee_id": r["employee_id"], "employee_code": r["employee_code"],
                        "employee_name": r["employee_name"], "department": r["department"],
                        "pieces": round(float(r["pcs"] or 0), 0), "earned_minutes": round(em, 1),
                        "minutes_worked": round(mw, 1), "days": int(r["days"] or 0),
                        "efficiency_pct": round(100.0 * em / mw, 1) if mw else 0.0,
                        "incentive": round(float(r["inc"] or 0), 2)})
        out.sort(key=lambda x: x["efficiency_pct"], reverse=True)
        return {"rows": out, "pieces": round(t_pcs, 0), "earned_minutes": round(t_em, 1),
                "minutes_worked": round(t_mw, 1), "incentive": round(t_inc, 2),
                "efficiency_pct": round(100.0 * t_em / t_mw, 1) if t_mw else 0.0}
    finally:
        conn.close()


# ==========================================================================
# Dashboard
# ==========================================================================
def dashboard():
    today = str(date.today())
    stats = attendance_stats(str(date.today() - timedelta(days=29)), today)
    inc = incentive_summary(str(date.today() - timedelta(days=29)), today)
    conn = get_db()
    try:
        def one(sql, a=()):
            try:
                return conn.execute(sql, a).fetchone()["c"] or 0
            except Exception:
                return 0
        d = {
            "headcount": one("SELECT COUNT(*) c FROM prob_employees WHERE is_deleted=0 AND active=1"),
            "present_today": one("SELECT COUNT(*) c FROM ppl_attendance WHERE work_date=? "
                                 "AND status IN ('present','late')", (today,)),
            "absent_today": one("SELECT COUNT(*) c FROM ppl_attendance WHERE work_date=? "
                                "AND status='absent'", (today,)),
            "leave_today": one("SELECT COUNT(*) c FROM ppl_attendance WHERE work_date=? "
                               "AND status='leave'", (today,)),
            "pending_leave": one("SELECT COUNT(*) c FROM ppl_leave WHERE status='pending'"),
            "rated_ops": one("SELECT COUNT(*) c FROM ppl_skills"),
            "attendance_pct": stats["attendance_pct"],
            "absenteeism_pct": stats["absenteeism_pct"],
            "ot_hours": stats["ot_hours"],
            "avg_efficiency": inc["efficiency_pct"],
            "incentive_total": inc["incentive"],
            "by_dept": stats["by_dept"],
            "top_operators": inc["rows"][:8],
        }
        d["pending"] = list_leave(status="pending", limit=8)
        return d
    finally:
        conn.close()


# ==========================================================================
# Exports (shared contract — see app/services/export.py)
# ==========================================================================
# Generous caps, not the on-screen ones: an export is what somebody takes to
# payroll or an auditor, so a silently short file is worse than a slow one.
# 20k attendance rows ~ 500 operators x 40 days, which covers a payroll month.
_EXPORT_LIMIT = 20000


def _n(v, dp=2):
    """Numeric cell: never None, never inf/nan — both formats must stay clean."""
    return round(_f(v), dp)


def _t(v):
    """Text cell: never None (CSV would print 'None', JSON would emit null)."""
    return "" if v is None else v


def export_dataset(key):
    """key -> (headers, rows), or (None, None) for an unknown key.

    Keys: attendance | leave-requests | leave-balances | skill-matrix |
          incentive | incentive-summary.
    The two roll-ups cover the last 30 days — the same window the dashboard and
    the incentive page default to, so the CSV agrees with what was on screen.
    """
    if key == "attendance":
        return (["Date", "Code", "Employee", "Department", "Section", "Status",
                 "Check In", "Check Out", "Worked Hours", "OT Hours"],
                [[_t(r["work_date"]), _t(r["employee_code"]), _t(r["employee_name"]),
                  _t(r["department"]), _t(r["section"]), _t(r["status"]),
                  _t(r["check_in"]), _t(r["check_out"]),
                  _n(r["worked_hours"]), _n(r["ot_hours"])]
                 for r in list_attendance(limit=_EXPORT_LIMIT)])

    if key == "leave-requests":
        return (["Code", "Employee", "Department", "Type", "From", "To", "Days",
                 "Reason", "Status", "Approver", "Decided At", "Requested By",
                 "Requested At"],
                [[_t(r["employee_code"]), _t(r["employee_name"]), _t(r["department"]),
                  _t(r["leave_type"]), _t(r["from_date"]), _t(r["to_date"]),
                  _n(r["days"], 3), _t(r["reason"]), _t(r["status"]), _t(r["approver"]),
                  local(r["decided_at"]), _t(r["created_by"]), local(r["created_at"])]
                 for r in list_leave(limit=_EXPORT_LIMIT)])

    if key == "leave-balances":
        # bounded by roster x leave types — no limit needed
        return (["Year", "Code", "Employee", "Department", "Type", "Entitled",
                 "Taken", "Remaining"],
                [[_i(b["year"]), _t(b["employee_code"]), _t(b["employee_name"]),
                  _t(b["department"]), _t(b["leave_type"]), _n(b["entitled"], 3),
                  _n(b["taken"], 3), _n(b["remaining"], 3)]
                 for b in list_balances()])

    if key == "skill-matrix":
        # long form (one row per rating) — pivots in Excel, and unlike the on-screen
        # grid it does not grow a column per operation.
        m = skill_matrix()
        rows = []
        for e in m["rows"]:
            for op, c in sorted(e["cells"].items()):
                rows.append([_t(e["employee_code"]), _t(e["employee_name"]),
                             _t(e["department"]), _t(e["section"]), _t(op),
                             _i(c["level"]), _n(c["eff"], 1),
                             _i(e["ops_count"]), _n(e["avg_level"], 1)])
        return (["Code", "Employee", "Department", "Section", "Operation", "Level",
                 "Efficiency %", "Operations Rated", "Avg Level"], rows)

    if key == "incentive":
        return (["Date", "Code", "Employee", "Department", "Operation", "Order",
                 "Pieces", "SMV", "Minutes Worked", "Earned Minutes", "Efficiency %",
                 "Threshold %", "Rate Per Minute", "Incentive"],
                [[_t(r["work_date"]), _t(r["employee_code"]), _t(r["employee_name"]),
                  _t(r["department"]), _t(r["operation"]), _t(r["order_no"]),
                  _n(r["pieces"], 3), _n(r["smv"], 3), _n(r["minutes_worked"], 3),
                  _n(r["earned_minutes"], 3), _n(r["efficiency_pct"], 1),
                  _n(r["threshold_pct"], 1), _n(r["rate_per_minute"], 2),
                  _n(r["incentive"], 2)]
                 for r in list_piece_rate(limit=_EXPORT_LIMIT)])

    if key == "incentive-summary":
        to_d = date.today()
        from_d = to_d - timedelta(days=29)
        s = incentive_summary(str(from_d), str(to_d))
        period = f"{from_d}..{to_d}"
        return (["Period", "Code", "Employee", "Department", "Days", "Pieces",
                 "Earned Minutes", "Minutes Worked", "Efficiency %", "Incentive"],
                [[period, _t(r["employee_code"]), _t(r["employee_name"]),
                  _t(r["department"]), _i(r["days"]), _n(r["pieces"], 3),
                  _n(r["earned_minutes"], 3), _n(r["minutes_worked"], 3),
                  _n(r["efficiency_pct"], 1), _n(r["incentive"], 2)]
                 for r in s["rows"]])

    return (None, None)
