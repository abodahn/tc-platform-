# -*- coding: utf-8 -*-
"""
Monthly procurement report per department (owner request 2026-12-14).

For one Cairo month 'YYYY-MM': per department the monthly budget, what was
spent (committed — the budget_status() status set and _EGP_GROSS_SQL: VAT in,
FX to EGP, minus budget_released), what is reserved (priced,
still in the approval cycle), the requests raised / approved, budget exceptions
approved, requests deferred out of the month, the items bought (quantity, EGP
share, requests) and the items received (quantities only, from the GRNs dated
in the month). There is no stock figure: the store system is not online yet.

Besides one month the page takes ?month=YYYY (a whole year) and ?month=all (every
month with data): the same sections summed over the range, a month-by-month table
and chart, and no comparison with a previous period (2026-12-14). The email stays
one month.

The page opens on the running month, to date, and is computed on every request
(no cache): a request raised a minute ago is in it. stamp() is a keyed fingerprint
of the month the page polls, to offer a refresh when something moved.

Who sees what (scope()): warehouse roles (C.NO_PRICE_ROLES) every department,
quantities only; full money readers and management every department with
amounts; a department manager (proc_dept_managers, kept by proc_admin on the
page) his own departments with amounts; anyone else nothing. The page, the
Excel and the email all go through report(), so the money gate is in one place.

The email (setting budget_monthly_report = '1'): due from the 1st 08:00 Cairo
for the month that just closed, and still due later in the month if the server
slept; the INSERT of 'monthrep:YYYY-MM' into proc_job_runs is the once-only
claim (digest.maybe_send_weekly's pattern). One message per recipient, in his
language, with the Excel attached, plus one bell row.
"""
import hashlib
import hmac
import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from config import Config
from app.db import get_db
from app.accounts.emails import _shell, _i
from app.approvals import constants as C
from app.approvals import services as svc
from app.approvals.analytics import COMMITTED
from app.timefmt import local

log = logging.getLogger("tc.procurement.monthly_report")

TZ = ZoneInfo("Africa/Cairo")
SEND_HOUR = 8
SETTING = "budget_monthly_report"
_FMT = "%Y-%m-%d %H:%M:%S"
_MONTH = re.compile(r"^20\d{2}-(0[1-9]|1[0-2])$")          # year 0 would crash datetime()
_YEAR = re.compile(r"^20\d{2}$")
ALL = "all"                                                   # ?month=all: every month that has data
# Finance and management: every department with amounts (the board is not on it).
MGMT_ROLES = ("cfo", "financial_controller", "financial_director", "finance_manager", "ceo",
              "managing_director", "plant_director", "factory_manager", "supply_chain_director",
              "purchasing_manager")
_IN_COMMITTED = ",".join("'%s'" % s for s in COMMITTED)      # module constants, never user input
EMAIL_ITEMS = 10                                              # top items in the email
TOP_ITEMS = 15
TOP_SUPPLIERS = 12
REQ_CAP = 200                                                 # requests table rows before 'show all'
REQ_VISIBLE = 15                                              # rows the page shows before 'show more'
WAITING = ("pending", "budget_review")                       # still being decided
# the pipeline's bars after the ladder stages, in the order a request moves
PIPE_STATUSES = ("budget_review", "deferred", "approved", "po_issued", "in_transit",
                 "partially_received", "received", "closed", "rejected", "cancelled")

MONTHS = {
    "en": ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"),
    "ar": ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس",
           "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"),
    "tr": ("Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos",
           "Eylül", "Ekim", "Kasım", "Aralık"),
}

DDL = """
CREATE TABLE IF NOT EXISTS proc_dept_managers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    department TEXT NOT NULL,
    username TEXT NOT NULL,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_proc_dept_mgr_user ON proc_dept_managers(username);
"""

# Flashes of routes/approvals_monthly.py (English sentence -> ar / tr), merged into
# messages.MESSAGES by that module so flash() translates them like every other.
MESSAGES = {
    "Department manager added.": {"ar": "تمت إضافة مدير القسم.", "tr": "Departman yöneticisi eklendi."},
    "Department manager removed.": {"ar": "تم حذف مدير القسم.", "tr": "Departman yöneticisi kaldırıldı."},
    "Choose a department from the list and an active user.": {
        "ar": "اختار قسم من القائمة ومستخدم نشط.",
        "tr": "Listeden bir departman ve aktif bir kullanıcı seçin."},
    "That person is already listed for this department.": {
        "ar": "الشخص ده متسجل بالفعل للقسم ده.",
        "tr": "Bu kişi bu departman için zaten listede."},
    "The monthly report was sent to your email.": {
        "ar": "التقرير الشهري اتبعت على إيميلك.",
        "tr": "Aylık rapor e-postanıza gönderildi."},
    "The report could not be emailed. Check that your account has an email address and that email is set up.": {
        "ar": "ماقدرناش نبعت التقرير بالإيميل. اتأكد إن حسابك عليه إيميل وإن الإيميل متظبط.",
        "tr": "Rapor e-postayla gönderilemedi. Hesabınızda bir e-posta adresi olduğunu ve "
              "e-postanın kurulu olduğunu kontrol edin."},
}


def ensure_schema(conn):
    try:
        conn.executescript(DDL)
        conn.commit()
    except Exception:                                    # noqa: BLE001
        conn.rollback()


# --------------------------------------------------------------------------
# months (Cairo)
# --------------------------------------------------------------------------
def _local(now=None):
    now = now or datetime.now(timezone.utc)
    return (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(TZ)


def shift(month, n):
    """'YYYY-MM' moved by n months."""
    y, m = int(month[:4]), int(month[5:7])
    k = y * 12 + (m - 1) + n
    return "%04d-%02d" % (k // 12, k % 12 + 1)


def current(now=None):
    return _local(now).strftime("%Y-%m")


def last_closed(now=None):
    return shift(current(now), -1)


def month_arg(raw, now=None):
    """The period from the query string: a 'YYYY-MM' or a 'YYYY' that has started, or
    'all'; anything else the running Cairo month: the report is live, so it opens on today."""
    raw, cur = (raw or "").strip().lower(), current(now)
    if raw == ALL or (_YEAR.match(raw) and raw <= cur[:4]) or (_MONTH.match(raw) and raw <= cur):
        return raw
    return cur


def is_range(period):
    """True for a year or 'all' (many months), False for one month."""
    return not _MONTH.match(period or "")


def bounds(period):
    """(first month, last month, the month before for the comparison or None)."""
    if period == ALL:
        return "2000-01", "2099-12", None                    # every month month_arg accepts
    if _YEAR.match(period):
        return period + "-01", period + "-12", None
    return period, period, shift(period, -1)


_PERIOD_NAMES = {"all": {"en": "All months", "ar": "كل الشهور", "tr": "Tüm aylar"},
                 "year": {"en": "Year %s", "ar": "سنة %s", "tr": "%s yılı"}}


def label(month, lang="en"):
    if month == ALL:
        return _PERIOD_NAMES["all"].get(lang) or _PERIOD_NAMES["all"]["en"]
    if _YEAR.match(month):
        return (_PERIOD_NAMES["year"].get(lang) or _PERIOD_NAMES["year"]["en"]) % month
    names = MONTHS.get(lang) or MONTHS["en"]
    return "%s %s" % (names[int(month[5:7]) - 1], month[:4])


def _utc_bounds(month):
    """[start, end) of a Cairo month as stored UTC timestamp text."""
    def at(m):
        return datetime(int(m[:4]), int(m[5:7]), 1, tzinfo=TZ).astimezone(timezone.utc).strftime(_FMT)
    return at(month), at(shift(month, 1))


# --------------------------------------------------------------------------
# who sees what
# --------------------------------------------------------------------------
def managed(conn, username):
    return sorted({r["department"] for r in conn.execute(
        "SELECT department FROM proc_dept_managers WHERE username=?", (username or "",)).fetchall()})


def _is_mgmt(user):
    return user.get("role") in MGMT_ROLES or svc.user_has_permission(user, "proc_admin")


def scope(conn, user):
    """(departments, money): departments None = all. None = no access."""
    if not user:
        return None
    if user.get("role") in C.NO_PRICE_ROLES:            # beats everything, super admin included
        return None, False
    if svc.money_view(user) == "full" or _is_mgmt(user):
        return None, True
    mine = managed(conn, user.get("username"))
    return (mine, True) if mine else None


def nav_hidden(user):
    """The sidebar entry only for someone the page lets in."""
    if not user or not svc.user_has_permission(user, "proc_view"):
        return ()                                        # the entry's own permission hides it
    if (user.get("role") in C.NO_PRICE_ROLES or svc.money_view(user) == "full"
            or _is_mgmt(user)):                          # scope() without a query
        return ()
    conn = get_db()
    try:
        return () if managed(conn, user.get("username")) else ("proc_monthly",)
    except Exception:                                    # noqa: BLE001  the sidebar must not fail
        conn.rollback()                                  # PostgreSQL: keep the request's shared connection usable
        return ("proc_monthly",)
    finally:
        conn.close()


def managers(conn):
    """[{id, department, username, name}] for the admin's mapping table."""
    return [dict(r) for r in conn.execute(
        "SELECT m.id, m.department, m.username, COALESCE(u.full_name, m.username) AS name "
        "FROM proc_dept_managers m LEFT JOIN users u ON u.username = m.username "
        "ORDER BY m.department, m.username").fetchall()]


def add_manager(department, username, user, ip=None):
    """(ok, code): code in added | bad | duplicate."""
    department, username = (department or "").strip(), (username or "").strip()
    if department not in svc.list_departments() or not username:
        return False, "bad"
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM users WHERE username=? AND is_active=1 "
                            "AND COALESCE(account_status,'active')='active'", (username,)).fetchone():
            return False, "bad"
        if conn.execute("SELECT 1 FROM proc_dept_managers WHERE department=? AND username=?",
                        (department, username)).fetchone():
            return False, "duplicate"
        conn.execute("INSERT INTO proc_dept_managers (department, username, created_at) VALUES (?,?,?)",
                     (department, username, svc._now()))
        svc._wf_audit(conn, (user or {}).get("username"), "wf_dept_manager",
                      "Monthly report: %s added as manager of %s" % (username, department), ip)
        conn.commit()
        return True, "added"
    finally:
        conn.close()


def remove_manager(row_id, user, ip=None):
    conn = get_db()
    try:
        r = conn.execute("SELECT department, username FROM proc_dept_managers WHERE id=?",
                         (row_id,)).fetchone()
        if not r:
            return False
        conn.execute("DELETE FROM proc_dept_managers WHERE id=?", (row_id,))
        svc._wf_audit(conn, (user or {}).get("username"), "wf_dept_manager",
                      "Monthly report: %s removed as manager of %s" % (r["username"], r["department"]), ip)
        conn.commit()
        return True
    finally:
        conn.close()


# --------------------------------------------------------------------------
# the figures
# --------------------------------------------------------------------------
_COLS_SEEN = []


def _budget_cols(conn):
    """True once the monthly budget columns (budget_month, budget_exc, deferred_to) exist."""
    # shortcut: lets this lane run before the budget-engine lane's migration; drop after both ship
    if _COLS_SEEN:                                       # columns are never dropped: ask once per process
        return True
    try:
        conn.execute("SELECT budget_month, budget_exc, deferred_to FROM pr_requests WHERE 1=0").fetchall()
        _COLS_SEEN.append(True)
        return True
    except Exception:                                    # noqa: BLE001
        conn.rollback()                                  # PostgreSQL: clear the aborted statement
        return False


def charge_month_sql(has_cols=True):
    """The month a request is charged to — the same expression budget_status() uses."""
    base = "substr(COALESCE(request_date, created_at),1,7)"
    return "COALESCE(budget_month, %s)" % base if has_cols else base


def _key(s):
    return " ".join(str(s or "").lower().split())


def ndays(month):
    return (datetime(int(shift(month, 1)[:4]), int(shift(month, 1)[5:7]), 1)
            - datetime(int(month[:4]), int(month[5:7]), 1)).days


def _day(value, month):
    """Day of `month` (1..N, Cairo) a stored UTC timestamp or a date falls on; earlier
    clamps to 1, later to N, nothing to None."""
    s = local(value, 10, clt=False) if value else ""
    if len(s) < 10:
        return None
    if s[:7] == month:
        return int(s[8:10])
    return 1 if s[:7] < month else ndays(month)


def _blank_dept(d):
    return {"department": d, "budget": None, "spent": 0.0, "reserved": 0.0, "requests": 0,
            "approved": 0, "waiting": 0, "pos": 0, "exceptions": 0, "deferred": 0, "receipts": 0,
            "received_lines": 0, "items": {}, "received": {}, "suppliers": {},
            "prev": {"spent": 0.0, "requests": 0, "approved": 0, "pos": 0, "exceptions": 0,
                     "deferred": 0, "receipts": 0, "received_lines": 0}}


def collect(conn, period):
    """Language-free figures of `period` — one month (and its previous month, for the
    comparisons), a year or 'all' — for every department, money included; report()
    scopes and gates. About ten aggregate queries whatever the number of requests or
    months (each one a round trip on PostgreSQL), never one per request or per month:
    a range is read in one pass and grouped by month here."""
    cols = _budget_cols(conn)
    cm = charge_month_sql(cols)
    first, last, prev = bounds(period)
    lo_m = prev or first                               # the charge months read
    rng = prev is None
    gross = svc._EGP_GROSS_SQL
    depts = {}

    def d(name):
        name = (name or "").strip()
        return depts.setdefault(name, _blank_dept(name))

    # monthly rows only ('YYYY-MM'): a yearly 'YYYY' row is not part of any month
    for r in conn.execute("SELECT department, SUM(amount) a FROM proc_budgets WHERE period >= ? "
                          "AND period <= ? AND period LIKE '____-__' GROUP BY department",
                          (first, last)).fetchall():
        d(r["department"])["budget"] = float(r["a"] or 0)

    gate = cols and svc.monthly_control_on(conn)
    bcols = ", budget_month, budget_exc" if cols else ", NULL AS budget_month, NULL AS budget_exc"
    reqs, prev_reqs, prs = [], [], {}
    for r in conn.execute(
            "SELECT id, pr_no, title, department, status, requester, requester_name, request_date, "
            "created_at, approved_at, pricing_status, hold_reason, vendor, po_no, "
            + gross + " AS egp, " + cm + " AS cmon" + bcols + " FROM pr_requests "
            "WHERE status <> 'draft' AND " + cm + " >= ? AND " + cm + " <= ? ORDER BY id",
            (lo_m, last)).fetchall():
        x, egp, st = d(r["department"]), float(r["egp"] or 0), r["status"]
        rec = {"id": r["id"], "pr_no": r["pr_no"] or "", "title": r["title"] or "",
               "department": (r["department"] or "").strip(), "status": st,
               "requester": r["requester_name"] or r["requester"] or "",
               "date": r["request_date"] or r["created_at"] or "",
               "egp": egp, "priced": (r["pricing_status"] or "priced") == "priced",
               "committed": st in COMMITTED, "vendor": (r["vendor"] or "").strip(),
               "po_no": (r["po_no"] or "").strip(), "hold": bool(r["hold_reason"]),
               "stage": None, "lines": 0, "pos": set(), "last": r["cmon"] == prev,
               "cmon": r["cmon"], "exc": r["budget_exc"] == "approved" and r["budget_month"] == r["cmon"]}
        if rec["last"]:
            rec["day"] = _day(r["approved_at"] or r["request_date"] or r["created_at"], prev)
            rec["day_created"] = _day(r["request_date"] or r["created_at"], prev)
            prev_reqs.append(rec)
            p = x["prev"]
            p["requests"] += 1
            if rec["committed"]:
                p["approved"] += 1
                p["spent"] += egp
            if rec["exc"]:
                p["exceptions"] += 1
            continue
        if rng:                                        # a range is charted by month, not by day
            rec["day"] = rec["day_created"] = None
        else:
            rec["day"] = _day(r["approved_at"] or r["request_date"] or r["created_at"], first)
            rec["day_created"] = _day(r["request_date"] or r["created_at"], first)
        reqs.append(rec)
        x["requests"] += 1
        if rec["committed"]:
            x["approved"] += 1
            x["spent"] += egp
            prs[r["id"]] = (x, egp, rec)
        if st in WAITING:
            x["waiting"] += 1
        # priced, still being signed; once the monthly gate is on only what passed it (as budget_status counts it)
        if st == "pending" and rec["priced"] and (not gate or r["budget_month"] == r["cmon"]):
            x["reserved"] += egp
        if rec["exc"]:
            x["exceptions"] += 1
    deferred = []                                      # (department, month deferred in, count)
    if cols:
        # a request deferred during M is sent to M+1 (deferred_to keeps its last deferral)
        for r in conn.execute("SELECT department, deferred_to, COUNT(*) n FROM pr_requests "
                              "WHERE deferred_to >= ? AND deferred_to <= ? GROUP BY department, deferred_to",
                              (shift(lo_m, 1), shift(last, 1))).fetchall():
            x = d(r["department"])
            mon = shift(r["deferred_to"][:7], -1)
            if mon == prev:
                x["prev"]["deferred"] += r["n"]
            else:
                x["deferred"] += r["n"]
                deferred.append((x["department"], mon, r["n"]))

    sub = "SELECT id FROM pr_requests WHERE status <> 'draft' AND " + cm + " >= ? AND " + cm + " <= ?"
    by_id = {r["id"]: r for r in reqs + prev_reqs}
    # purchase orders: one row per PO (a request split over suppliers has several);
    # an order placed before that table existed only has pr_requests.po_no
    for r in conn.execute("SELECT pr_id, po_no, vendor FROM pr_purchase_orders WHERE pr_id IN ("
                          + sub + ")", (lo_m, last)).fetchall():
        rec = by_id.get(r["pr_id"])
        if rec is not None and (r["po_no"] or "").strip():
            rec["pos"].add(((r["po_no"] or "").strip(), (r["vendor"] or "").strip()))
    for rec in by_id.values():
        if not rec["pos"] and rec["po_no"]:
            rec["pos"].add((rec["po_no"], rec["vendor"]))
        x = d(rec["department"])
        (x["prev"] if rec["last"] else x)["pos"] += len(rec["pos"])

    # the stage each request of M is waiting on right now (pipeline + requests table)
    cur = {r["id"]: r for r in reqs}
    for r in conn.execute(
            "SELECT s.pr_id, s.stage FROM pr_steps s JOIN pr_requests r ON r.id = s.pr_id "
            "WHERE s.status = 'pending' AND s.seq = r.current_seq AND s.pr_id IN "
            "(SELECT id FROM pr_requests WHERE status = 'pending' AND " + cm + " >= ? AND " + cm + " <= ?) "
            "ORDER BY s.pr_id, s.seq, s.id", (first, last)).fetchall():
        rec = cur.get(r["pr_id"])
        if rec is not None and not rec["stage"]:
            rec["stage"] = r["stage"]

    # lines of M: the count per request, and for committed ones the items bought,
    # each request's committed EGP shared over its lines by line value
    lines = {}
    for r in conn.execute(
            "SELECT i.pr_id, i.item, i.description, i.unit, i.qty, i.unit_price, i.net_price, "
            "i.vendor, pi.name AS cat_name FROM pr_items i LEFT JOIN proc_items pi ON pi.id = i.item_id "
            "WHERE i.pr_id IN (SELECT id FROM pr_requests WHERE status <> 'draft' AND " + cm + " >= ? AND "
            + cm + " <= ?) ORDER BY i.pr_id, i.seq, i.id", (first, last)).fetchall():
        lines.setdefault(r["pr_id"], []).append(r)
        if r["pr_id"] in cur:
            cur[r["pr_id"]]["lines"] += 1
    for pid, ls in lines.items():
        if pid not in prs:
            continue
        x, egp, rec = prs[pid]
        w = [float(l["qty"] or 0) * float(l["net_price"] or l["unit_price"] or 0) for l in ls]
        tw = sum(w)
        for l, wi in zip(ls, w):
            name = (l["cat_name"] or l["item"] or l["description"] or "").strip() or "—"
            unit = (l["unit"] or "").strip()
            share = egp * wi / tw if tw > 0 else egp / len(ls)
            it = x["items"].setdefault((_key(name), _key(unit)),
                                       {"item": name, "unit": unit, "qty": 0.0, "egp": 0.0, "prs": set()})
            it["qty"] += float(l["qty"] or 0)
            it["egp"] += share
            it["prs"].add(pid)
            sup = (l["vendor"] or "").strip() or rec["vendor"]
            s = x["suppliers"].setdefault(_key(sup), {"name": sup, "egp": 0.0, "prs": set(), "pos": set()})
            s["egp"] += share
            s["prs"].add(pid)
            s["pos"].update(p for p, v in rec["pos"] if _key(v or rec["vendor"]) == _key(sup))

    # items received: the GRNs dated in the period (accepted quantities; no stock
    # figure), and for one month the previous month's count for the comparison
    lo, hi = _utc_bounds(first)[0], _utc_bounds(last)[1]
    plo = _utc_bounds(prev)[0] if prev else lo
    prev_grns = []                                     # (department, Cairo day, lines) of last month
    grn_rows = []                                      # (department, Cairo month, lines) of the period
    grns = conn.execute(
        "SELECT g.pr_id, g.lines_json, g.created_at, p.department FROM pr_grn g "
        "JOIN pr_requests p ON p.id = g.pr_id WHERE g.created_at >= ? AND g.created_at < ?",
        (plo, hi)).fetchall()
    if grns:
        meta = {r["id"]: r for r in conn.execute(
            "SELECT i.id, i.item, i.unit, pi.name AS cat_name FROM pr_items i "
            "LEFT JOIN proc_items pi ON pi.id = i.item_id WHERE i.pr_id IN "
            "(SELECT pr_id FROM pr_grn WHERE created_at >= ? AND created_at < ?)", (lo, hi)).fetchall()}
        for g in grns:
            x = d(g["department"])
            was_prev = g["created_at"] < lo
            try:
                gl = json.loads(g["lines_json"] or "[]")
            except (TypeError, ValueError):
                gl = []
            gl = [l for l in (gl if isinstance(gl, list) else [])
                  if isinstance(l, dict) and float(l.get("accepted") or 0) > 0]
            if was_prev:
                x["prev"]["receipts"] += 1
                x["prev"]["received_lines"] += len(gl)
                prev_grns.append((x["department"], _day(g["created_at"], prev), len(gl)))
                continue
            x["receipts"] += 1
            x["received_lines"] += len(gl)
            grn_rows.append((x["department"], local(g["created_at"], 10, clt=False)[:7] if rng else first, len(gl)))
            for l in gl:
                m = meta.get(l.get("item_id"))
                name = ((m and (m["cat_name"] or m["item"])) or l.get("item") or "").strip() or "—"
                unit = ((m and m["unit"]) or "").strip()
                it = x["received"].setdefault((_key(name), _key(unit)),
                                              {"item": name, "unit": unit, "qty": 0.0})
                it["qty"] += float(l.get("accepted") or 0)
    return {"depts": depts, "reqs": reqs, "prev_reqs": prev_reqs, "prev_grns": prev_grns,
            "grns": grn_rows, "deferred": deferred}


def _state(pct):
    if pct is None:
        return "none"
    return "crit" if pct >= 100 else ("warn" if pct >= 80 else "ok")


def delta(cur, prev, pct=False):
    """{'diff', 'pct', 'dir'} of this month against the previous one; pct None when
    the previous month had nothing to compare with."""
    cur, prev = cur or 0, prev or 0
    out = {"diff": round(cur - prev, 2), "pct": round(100.0 * (cur - prev) / prev) if prev else None,
           "dir": "up" if cur > prev else ("down" if cur < prev else "flat"), "prev": prev}
    if pct and out["pct"] is None and cur:
        out["dir"] = "new"
    return out


_SUMS = ("requests", "approved", "waiting", "pos", "exceptions", "deferred", "receipts", "received_lines")


def report(conn, month, departments=None, money=True, now=None):
    """The period (one month, a 'YYYY' year or 'all') as one reader may see it.
    departments None = all; money False drops every amount (keys set to None,
    money-only sections empty, no list ordered by a hidden value), so no template /
    sheet / email can show one. A range has no comparison with a previous period
    (every vs* is None) and is charted per month instead of per day."""
    raw = collect(conn, month)
    depts = raw["depts"]
    rng = is_range(month)
    today = current(now)
    # the month's clock: a running month is shown to date
    is_current = month == today
    if rng:
        n = upto = pn = None
    else:
        n = ndays(month)
        upto = _local(now).day if is_current else n
        pn = ndays(shift(month, -1))
    if is_current and upto < n:
        # compare like with like: day 1..today of last month, not all of it (on the
        # 3rd every figure would read as a fall); POs, exceptions and deferrals carry
        # no day to cut at, so they get no comparison while the month runs
        cut = min(upto, pn)
        for x in depts.values():
            x["prev"].update(spent=0.0, requests=0, approved=0, receipts=0, received_lines=0)
        for r in raw["prev_reqs"]:
            p = depts[r["department"]]["prev"]
            if (r["day_created"] or 0) <= cut:
                p["requests"] += 1
            if r["committed"] and (r["day"] or 0) <= cut:
                p["approved"] += 1
                p["spent"] += r["egp"]
        for dep, day, nl in raw["prev_grns"]:
            if (day or 0) <= cut:
                depts[dep]["prev"]["receipts"] += 1
                depts[dep]["prev"]["received_lines"] += nl
    if departments is not None:
        keep = set(departments)
        depts = {k: v for k, v in depts.items() if k in keep}
        for k in departments:                      # a manager sees his department even when quiet
            depts.setdefault(k, _blank_dept(k))
    seen = set(depts)
    reqs = [r for r in raw["reqs"] if r["department"] in seen]
    prev_reqs = [r for r in raw["prev_reqs"] if r["department"] in seen]
    rows = []
    for name in sorted(depts, key=lambda s: (not s, s.lower())):
        x = depts[name]
        items = sorted(({"item": i["item"], "unit": i["unit"], "qty": round(i["qty"], 3),
                         "egp": round(i["egp"], 2), "requests": len(i["prs"])}
                        for i in x["items"].values()),
                       key=lambda i: (-i["egp"], -i["qty"], i["item"].lower()))
        received = sorted(({"item": i["item"], "unit": i["unit"], "qty": round(i["qty"], 3)}
                           for i in x["received"].values()), key=lambda i: (-i["qty"], i["item"].lower()))
        b, used = x["budget"], x["spent"] + x["reserved"]
        pct = round(100 * used / b) if b else (None if b is None else (100 if used > 0 else 0))
        row = {"department": name, "items": items, "received": received, "has_budget": b is not None,
               "budget": b, "spent": round(x["spent"], 2), "reserved": round(x["reserved"], 2),
               "remaining": None if b is None else round(b - used, 2), "pct": pct, "state": _state(pct),
               "items_egp": round(sum(i["egp"] for i in items), 2),
               "vs_spent": None if rng else delta(x["spent"], x["prev"]["spent"], pct=True),
               "vs_requests": None if rng else delta(x["requests"], x["prev"]["requests"])}
        row.update({k: x[k] for k in _SUMS})
        if not money:
            for k in ("budget", "spent", "reserved", "remaining", "pct", "items_egp", "vs_spent"):
                row[k] = None
            row["state"] = None
            for i in items:
                i["egp"] = None
            items.sort(key=lambda i: (-i["qty"], i["item"].lower()))   # the EGP order would rank the spend
        rows.append(row)
    # biggest first: by spend for money readers, by requests for the warehouse
    rows.sort(key=(lambda r: (-r["spent"], -r["requests"], (r["department"] or "~").lower())) if money
              else (lambda r: (-r["requests"], (r["department"] or "~").lower())))

    tot = {k: sum(r[k] for r in rows) for k in _SUMS}
    ptot = {k: sum(depts[r["department"]]["prev"][k] for r in rows)
            for k in ("requests", "approved", "pos", "exceptions", "deferred", "receipts", "received_lines")}
    vs = {k: delta(tot[k], ptot[k]) for k in ptot}
    same_days = is_current and upto < n
    if same_days:
        vs.update(pos=None, exceptions=None, deferred=None)
    if money:
        budgeted = [r for r in rows if r["has_budget"]]
        tot.update(budget=sum(r["budget"] for r in budgeted) if budgeted else None,
                   spent=round(sum(r["spent"] for r in rows), 2),
                   reserved=round(sum(r["reserved"] for r in rows), 2))
        tot["remaining"] = (None if tot["budget"] is None else
                            round(tot["budget"] - sum(r["spent"] + r["reserved"] for r in budgeted), 2))
        used = sum(r["spent"] + r["reserved"] for r in budgeted)
        tot["pct"] = (round(100 * used / tot["budget"]) if tot["budget"]
                      else (None if tot["budget"] is None else (100 if used > 0 else 0)))   # as a row does
        tot["state"] = _state(tot["pct"])
        vs["spent"] = delta(tot["spent"], sum(depts[r["department"]]["prev"]["spent"] for r in rows), pct=True)
    if rng:
        vs = dict.fromkeys(vs)                       # no previous period to compare a range with

    def cumulative(rs, days, stop):
        per = [0.0] * (days + 1)
        for r in rs:
            if r["committed"] and r["day"]:
                per[r["day"]] += r["egp"]
        out, run = [], 0.0
        for i in range(1, days + 1):
            run += per[i]
            out.append(round(run, 2) if i <= stop else None)
        return out
    by_month = []
    if rng:
        trend, by_month = _months(month, reqs, raw, seen, money, today)
    else:
        per_day = [0] * n
        for r in reqs:
            if r["day_created"]:
                per_day[r["day_created"] - 1] += 1
        trend = {"days": n, "upto": upto, "requests": per_day[:upto] + [None] * (n - upto)}
        if money:
            prev_line = cumulative(prev_reqs, pn, pn)
            if pn > n:                                   # 31 Jan's spend still counts on 28 Feb
                prev_line = prev_line[:n - 1] + [prev_line[-1]]
            trend.update(spent=cumulative(reqs, n, upto), prev=prev_line, budget=tot["budget"])

    # top items across the departments in scope
    agg = {}
    for name, x in depts.items():
        for k, i in x["items"].items():
            a = agg.setdefault(k, {"item": i["item"], "unit": i["unit"], "qty": 0.0, "egp": 0.0,
                                   "prs": set(), "depts": set()})
            a["qty"] += i["qty"]
            a["egp"] += i["egp"]
            a["prs"] |= i["prs"]
            a["depts"].add(name)
    top = [{"item": a["item"], "unit": a["unit"], "qty": round(a["qty"], 3), "requests": len(a["prs"]),
            "departments": sorted(a["depts"], key=lambda s: s.lower()),
            "egp": round(a["egp"], 2) if money else None,
            "avg": round(a["egp"] / a["qty"], 2) if money and a["qty"] else None}
           for a in agg.values()]
    top.sort(key=(lambda i: (-i["egp"], i["item"].lower())) if money
             else (lambda i: (-i["qty"], i["item"].lower())))
    top = top[:TOP_ITEMS]

    suppliers = []
    if money:
        sagg = {}
        for x in depts.values():
            for k, s in x["suppliers"].items():
                a = sagg.setdefault(k, {"name": s["name"], "egp": 0.0, "prs": set(), "pos": set()})
                a["egp"] += s["egp"]
                a["prs"] |= s["prs"]
                a["pos"] |= s["pos"]
        whole = sum(a["egp"] for a in sagg.values()) or 0
        suppliers = sorted(({"name": a["name"], "egp": round(a["egp"], 2), "requests": len(a["prs"]),
                             "pos": len(a["pos"]),
                             "share": round(100 * a["egp"] / whole, 1) if whole else 0}
                            for a in sagg.values()), key=lambda s: (-s["egp"], s["name"].lower()))[:TOP_SUPPLIERS]

    at_stage, at_status = {}, {}
    for r in reqs:
        if r["status"] == "pending":
            k = "hold" if r["hold"] else (r["stage"] or "pending")
            at_stage[k] = at_stage.get(k, 0) + 1
        else:
            at_status[r["status"]] = at_status.get(r["status"], 0) + 1
    order = [k for k in PIPE_STATUSES if k in at_status] + sorted(k for k in at_status if k not in PIPE_STATUSES)
    pipeline = ([{"key": k, "n": at_stage[k], "group": "cycle", "stage": True}
                 for k in sorted((k for k in at_stage if k not in ("hold", "pending")), key=C.ladder_rank)]
                + [{"key": k, "n": at_stage[k], "group": "cycle", "stage": False}
                   for k in ("hold", "pending") if k in at_stage]
                + [{"key": k, "n": at_status[k], "group": "cycle" if k in WAITING + ("deferred",) else "done",
                    "stage": False} for k in order])

    requests = [{"id": r["id"], "pr_no": r["pr_no"], "title": r["title"], "department": r["department"],
                 "status": r["status"], "requester": r["requester"], "date": r["date"],
                 "stage": r["stage"] if r["status"] == "pending" and not r["hold"] else None,
                 "hold": r["hold"] and r["status"] == "pending", "lines": r["lines"],
                 "egp": (round(r["egp"], 2) if r["priced"] else None) if money else None,
                 "priced": r["priced"]}
                for r in sorted(reqs, key=lambda r: (r["date"], r["id"]), reverse=True)]

    return {"month": month, "money": money, "all": departments is None,
            "departments": departments, "rows": rows, "totals": tot, "vs": vs,
            "is_current": is_current, "same_days": same_days, "day": upto, "ndays": n, "trend": trend,
            "top_items": top, "suppliers": suppliers, "pipeline": pipeline, "requests": requests,
            "range": rng, "kind": "all" if month == ALL else ("year" if rng else "month"),
            "by_month": by_month, "span": (trend["months"][0], trend["months"][-1]) if rng else (month, month)}


def _months(period, reqs, raw, seen, money, today):
    """(trend, by_month) of a range from the rows already read: per charge month the
    requests, approved, spend, POs, exceptions, deferrals, and receipts by GRN month.
    A year runs January .. this month (or its last month with data); 'all' its first
    .. last month with data, this month included. by_month is newest first."""
    first, last, _p = bounds(period)
    mons = {}

    def mo(k):
        return mons.setdefault(k, {"month": k, "requests": 0, "approved": 0, "spent": 0.0, "pos": 0,
                                   "receipts": 0, "exceptions": 0, "deferred": 0})
    for r in reqs:
        x = mo(r["cmon"])
        x["requests"] += 1
        x["pos"] += len(r["pos"])
        x["exceptions"] += r["exc"]
        if r["committed"]:
            x["approved"] += 1
            x["spent"] += r["egp"]
    for dep, mon, _n in raw["grns"]:
        if dep in seen:
            mo(mon)["receipts"] += 1
    for dep, mon, k in raw["deferred"]:
        if dep in seen:
            mo(mon)["deferred"] += k
    have = sorted(k for k in mons if _MONTH.match(k or ""))
    if period == ALL:
        lo, hi = (have[0] if have else today), max([today] + have[-1:])
    else:
        lo, hi = first, max([min(last, today)] + have[-1:])
    seq, m = [], lo
    while m <= hi:
        seq.append(m)
        m = shift(m, 1)
    out, run, before = [], 0.0, None
    for k in seq:
        x = dict(mo(k), spent=round(mo(k)["spent"], 2))
        run += x["spent"]
        x["cum"] = round(run, 2)
        x["vs_spent"] = delta(x["spent"], before["spent"], pct=True) if before else None
        before = x
        out.append(x)
    trend = {"months": seq, "requests": [x["requests"] for x in out]}
    if money:
        trend.update(spent=[x["spent"] for x in out], cum=[x["cum"] for x in out])
    else:
        for x in out:
            x["spent"] = x["cum"] = x["vs_spent"] = None
    return trend, out[::-1]


def for_user(conn, user, month):
    sc = scope(conn, user)
    return None if sc is None else report(conn, month, *sc)


def stamp(conn, month, departments=None, money=True):
    """A cheap fingerprint of the month's requests and receipts as one reader sees
    them; the page polls it and offers a refresh when it moves. Keyed with the
    server secret, and with no sum at all for a quantities-only reader, so it
    cannot be worked back to an amount."""
    cm = charge_month_sql(_budget_cols(conn))
    first, last, _p = bounds(month)
    where, args = "status <> 'draft' AND " + cm + " >= ? AND " + cm + " <= ?", [first, last]
    if departments is not None:
        if not departments:
            return "0"
        where += " AND department IN (%s)" % ",".join("?" * len(departments))
        args += list(departments)
    rows = conn.execute(
        "SELECT status, COUNT(*) n, MAX(id) mx, SUM(current_seq) sq, MAX(approved_at) a, "
        "MAX(received_at) rc" + (", SUM(total) t, SUM(COALESCE(budget_released,0)) br" if money else "")
        + " FROM pr_requests WHERE " + where + " GROUP BY status ORDER BY status", tuple(args)).fetchall()
    lo, hi = _utc_bounds(first)[0], _utc_bounds(last)[1]
    g = conn.execute("SELECT COUNT(*) n, MAX(g.id) mx FROM pr_grn g JOIN pr_requests p ON p.id = g.pr_id "
                     "WHERE g.created_at >= ? AND g.created_at < ?"
                     + ("" if departments is None else
                        " AND p.department IN (%s)" % ",".join("?" * len(departments))),
                     (lo, hi) + tuple(departments or ())).fetchone()
    raw = json.dumps([[str(r[k]) for k in r.keys()] for r in list(rows) + [g]])
    key = str(getattr(Config, "SECRET_KEY", "") or "tc").encode()
    return hmac.new(key, raw.encode(), hashlib.sha256).hexdigest()[:20]


def stamp_for_user(conn, user, month):
    sc = scope(conn, user)
    return None if sc is None else stamp(conn, month, *sc)


def years(conn, now=None):
    """Years that have requests (newest first) for the period picker, the running
    year always in. Not scoped: a year number tells nothing about a department."""
    cur = current(now)[:4]
    cm = charge_month_sql(_budget_cols(conn))
    got = {str(r["y"]) for r in conn.execute(
        "SELECT DISTINCT substr(" + cm + ",1,4) AS y FROM pr_requests WHERE status <> 'draft'").fetchall()}
    return sorted({y for y in got if _YEAR.match(y) and y <= cur} | {cur}, reverse=True)


# --------------------------------------------------------------------------
# Excel
# --------------------------------------------------------------------------
def pipe_label(key):
    """English name of a pipeline bar (the page translates through i18n)."""
    if key in C.STAGE_LABELS:
        return C.STAGE_LABELS[key]
    return {"hold": "On hold", "pending": "Being signed", "budget_review": "Finance — budget exception",
            "deferred": "Deferred to next month"}.get(key) or C.status_label(key)


def xlsx(v):
    """Summary KPIs / By department / Daily trend / Top items / Suppliers / Pipeline /
    Requests / Items / Received. A quantities-only reader gets no money column and no
    Suppliers sheet (it is only money)."""
    import openpyxl
    from openpyxl.styles import Font
    from app.services.reports import _cell        # department / item / title text is typed by people
    money_fmt = "#,##0.00"
    m, t, vs = v["money"], v["totals"], v["vs"]
    wb = openpyxl.Workbook()
    money_cols = {}                                # sheet title -> column letters holding EGP

    def sheet(title, head, rows, egp=()):
        ws = wb.active if wb.active.title == "Sheet" else wb.create_sheet(title)
        ws.title = title
        ws.append(head)
        for r in rows:
            ws.append([_cell(c) for c in r])
        for c in ws[1]:
            c.font = Font(bold=True)
        ws.freeze_panes = "A2"
        for i in range(len(head)):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = 34 if i in (0, 1) else 16
        money_cols[title] = [openpyxl.utils.get_column_letter(head.index(h) + 1) for h in egp if h in head]
        return ws

    def d(key):
        x = vs.get(key)
        return None if not x else x["prev"]
    kp = []
    if m:
        kp += [("Spent (EGP)", t["spent"], d("spent")), ("Reserved (EGP)", t["reserved"], None),
               ("Budget (EGP)", t["budget"], None), ("Budget used %", t["pct"], None),
               ("Remaining (EGP)", t["remaining"], None)]
    kp += [("Requests", t["requests"], d("requests")), ("Approved", t["approved"], d("approved")),
           ("Waiting in the cycle", t["waiting"], None), ("Purchase orders", t["pos"], d("pos")),
           ("Receipts", t["receipts"], d("receipts")), ("Lines received", t["received_lines"], d("received_lines")),
           ("Exceptions approved", t["exceptions"], d("exceptions")),
           ("Deferred to next month", t["deferred"], d("deferred"))]
    rng = v.get("range")
    pm = "Previous month, same days" if v["same_days"] else "Previous month"
    if rng:                                        # a range is not compared with anything
        ws = sheet("Summary KPIs", ["Measure", label(v["month"])], [k[:2] for k in kp])
        ws.append([])
        ws.append(["Period", "%s to %s" % v["span"]])
    else:
        ws = sheet("Summary KPIs", ["Measure", label(v["month"]), pm], kp)
        ws.append([])
        ws.append(["Month", v["month"] + (" (to day %d of %d)" % (v["day"], v["ndays"]) if v["is_current"] else " (closed)")])
    if m:
        for row in ws.iter_rows(min_row=2, max_row=len(kp) + 1):
            if "EGP" in str(row[0].value):
                for c in row[1:]:
                    c.number_format = money_fmt

    mh = ["Budget (EGP)", "Spent (EGP)", "Reserved (EGP)", "Remaining (EGP)", "Used %"] if m else []
    if m and not rng:
        mh += [pm + " spent (EGP)", "Change vs " + pm.lower() + " %"]
    head = ["Department"] + mh + ["Requests", "Approved", "Waiting", "Purchase orders",
                                  "Exceptions approved", "Deferred to next month", "Receipts"]

    def vs_cols(x):
        return [] if rng or not m else [x["prev"], x["pct"]]
    rows = [[r["department"] or "-"]
            + ([r["budget"], r["spent"], r["reserved"], r["remaining"], r["pct"]] if m else [])
            + vs_cols(r["vs_spent"])
            + [r["requests"], r["approved"], r["waiting"], r["pos"], r["exceptions"], r["deferred"], r["receipts"]]
            for r in v["rows"]]
    rows.append(["Total"] + ([t["budget"], t["spent"], t["reserved"], t["remaining"], t["pct"]] if m else [])
                + vs_cols(vs.get("spent"))
                + [t["requests"], t["approved"], t["waiting"], t["pos"], t["exceptions"], t["deferred"],
                   t["receipts"]])
    ws = sheet("By department", head, rows, egp=("Budget (EGP)", "Spent (EGP)", "Reserved (EGP)",
                                                  "Remaining (EGP)", pm + " spent (EGP)"))
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)

    tr = v["trend"]
    if rng:
        sheet("By month", ["Month", "Requests", "Approved"]
              + (["Spent (EGP)", "Change vs the month before %"] if m else [])
              + ["Purchase orders", "Receipts", "Exceptions approved", "Deferred to next month"],
              [[label(x["month"]), x["requests"], x["approved"]]
               + ([x["spent"], x["vs_spent"]["pct"] if x["vs_spent"] else None] if m else [])
               + [x["pos"], x["receipts"], x["exceptions"], x["deferred"]] for x in v["by_month"]],
              egp=("Spent (EGP)",))
    else:
        head = ["Day", "Requests raised"] + (["Spent to date (EGP)", "Last month to date (EGP)", "Budget (EGP)"] if m else [])
        rows = []
        for i in range(tr["days"]):
            r = [i + 1, tr["requests"][i]]
            if m:
                r += [tr["spent"][i], tr["prev"][i] if i < len(tr["prev"]) else None, tr["budget"]]
            rows.append(r)
        sheet("Daily trend", head, rows, egp=("Spent to date (EGP)", "Last month to date (EGP)", "Budget (EGP)"))

    sheet("Top items", ["Item", "Departments", "Quantity", "Unit"] + (["Total (EGP)", "Average unit price (EGP)"] if m else [])
          + ["Requests"],
          [[i["item"], ", ".join(x or "-" for x in i["departments"]), i["qty"], i["unit"]]
           + ([i["egp"], i["avg"]] if m else []) + [i["requests"]] for i in v["top_items"]],
          egp=("Total (EGP)", "Average unit price (EGP)"))
    if m:
        sheet("Suppliers", ["Supplier", "Purchase orders", "Requests", "Total (EGP)", "Share %"],
              [[s["name"] or "(no supplier recorded)", s["pos"], s["requests"], s["egp"], s["share"]]
               for s in v["suppliers"]], egp=("Total (EGP)",))
    sheet("Pipeline", ["Where the month's requests are now", "Requests"],
          [[pipe_label(p["key"]), p["n"]] for p in v["pipeline"]])
    sheet("Requests", ["Request", "Date", "Department", "Requester", "Title", "Status", "Waiting for", "Lines"]
          + (["Value (EGP, VAT incl.)"] if m else []),
          [[r["pr_no"], r["date"][:10], r["department"] or "-", r["requester"], r["title"],
            C.status_label(r["status"]), "On hold" if r["hold"] else (pipe_label(r["stage"]) if r["stage"] else ""),
            r["lines"]] + ([r["egp"]] if m else []) for r in v["requests"]],
          egp=("Value (EGP, VAT incl.)",))
    sheet("Items", ["Department", "Item", "Unit", "Quantity"] + (["EGP"] if m else []) + ["Requests"],
          [[r["department"] or "-", i["item"], i["unit"], i["qty"]] + ([i["egp"]] if m else []) + [i["requests"]]
           for r in v["rows"] for i in r["items"]], egp=("EGP",))
    sheet("Received", ["Department", "Item", "Unit", "Quantity received"],
          [[r["department"] or "-", i["item"], i["unit"], i["qty"]] for r in v["rows"] for i in r["received"]])
    if m:
        for title, letters in money_cols.items():
            for col in letters:
                for c in wb[title][col][1:]:
                    c.number_format = money_fmt
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def filename(month):
    return "procurement_monthly_report_%s.xlsx" % month


# --------------------------------------------------------------------------
# the email
# --------------------------------------------------------------------------
_TD = 'style="padding:6px 8px;border-bottom:1px solid #e6e8ec"'
_TDN = 'style="padding:6px 8px;border-bottom:1px solid #e6e8ec;white-space:nowrap"'
_TH = 'style="padding:6px 8px;border-bottom:1px solid #e6e8ec;font-size:12.5px;color:#6b7280;text-align:%s"'


def _table(head, rows, lang):
    th = _TH % ("right" if lang == "ar" else "left")
    h = "".join(f"<th {th}>{escape(x)}</th>" for x in head)
    b = "".join("<tr>" + "".join(f"<td {_TDN if i else _TD}>{c}</td>" for i, c in enumerate(r)) + "</tr>"
                for r in rows)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;font-size:13.5px;margin:0 0 16px">'
            f'<tr>{h}</tr>{b}</table>')


def _n(x, dec=0):
    return "—" if x is None else ("{:,.%df}" % dec).format(x)


def _q(x):
    return "{:,.3f}".format(x).rstrip("0").rstrip(".")


def build(lang, v, url=None):
    """(subject, html, text) of one reader's report."""
    L = lambda en, ar, tr: _i(lang, en, ar, tr)    # noqa: E731
    mon = label(v["month"], lang)
    m, t = v["money"], v["totals"]
    heading = L("Monthly procurement report", "تقرير المشتريات الشهري", "Aylık satın alma raporu") + " — " + mon
    lines = []
    if m:
        lines.append(L("Spent", "المصروف", "Harcanan") + ": " + _n(t["spent"]) + " EGP"
                     + ("" if t["budget"] is None else
                        " / " + L("budget", "الميزانية", "bütçe") + " " + _n(t["budget"]) + " EGP"))
    lines.append(L(f"Requests: {t['requests']} · approved: {t['approved']} · waiting: {t['waiting']} · "
                   f"purchase orders: {t['pos']} · receipts: {t['receipts']}",
                   f"الطلبات: {t['requests']} · المعتمد: {t['approved']} · مستني: {t['waiting']} · "
                   f"أوامر الشراء: {t['pos']} · الاستلامات: {t['receipts']}",
                   f"Talepler: {t['requests']} · onaylanan: {t['approved']} · bekleyen: {t['waiting']} · "
                   f"satın alma siparişleri: {t['pos']} · teslim alımlar: {t['receipts']}"))
    if t["exceptions"] or t["deferred"]:
        lines.append(L(f"Budget exceptions approved: {t['exceptions']} · deferred to next month: {t['deferred']}",
                       f"استثناءات ميزانية اتوافق عليها: {t['exceptions']} · اتأجل للشهر الجاي: {t['deferred']}",
                       f"Onaylanan bütçe istisnaları: {t['exceptions']} · sonraki aya ertelenen: {t['deferred']}"))
    if v["is_current"]:
        lines.append(L(f"This month so far — day {v['day']} of {v['ndays']}",
                       f"الشهر لحد دلوقتي — يوم {v['day']} من {v['ndays']}",
                       f"Bu ay şu ana kadar — {v['ndays']} günün {v['day']}. günü"))
    if not m:
        lines.append(L("Quantities only — prices are not shown to warehouse roles.",
                       "كميات بس — الأسعار مش بتظهر لأدوار المخزن.",
                       "Yalnızca miktarlar — fiyatlar depo rollerine gösterilmez."))
    body = "".join(f'<p style="font-size:15px;margin:0 0 6px"><b><bdi>{escape(x)}</bdi></b></p>' for x in lines)
    dept = L("Department", "القسم", "Departman")
    if m:
        head = [dept, L("Budget", "الميزانية", "Bütçe"), L("Spent", "المصروف", "Harcanan"),
                L("Used", "المستخدم", "Kullanılan"), L("Remaining", "المتبقي", "Kalan"),
                L("Requests", "الطلبات", "Talepler")]
        rows = [(escape(r["department"] or "—"), _n(r["budget"]), _n(r["spent"]),
                 "—" if r["pct"] is None else "%d%%" % r["pct"], _n(r["remaining"]), r["requests"])
                for r in v["rows"]]
    else:
        head = [dept, L("Requests", "الطلبات", "Talepler"), L("Approved", "المعتمد", "Onaylanan"),
                L("Waiting", "مستني", "Bekleyen"), L("Receipts", "الاستلامات", "Teslim alımlar")]
        rows = [(escape(r["department"] or "—"), r["requests"], r["approved"], r["waiting"], r["receipts"])
                for r in v["rows"]]
    body += f'<h2 style="font-size:15px;margin:18px 0 8px">{escape(L("By department", "حسب القسم", "Departmana göre"))}</h2>'
    body += _table(head, rows, lang)
    if v["top_items"]:
        body += '<h2 style="font-size:15px;margin:18px 0 8px">' + escape(
            L("Top items by value", "أعلى الأصناف قيمة", "Değere göre en büyük kalemler") if m else
            L("Top items by quantity", "أعلى الأصناف كمية", "Miktara göre en büyük kalemler")) + "</h2>"
        ih = [L("Item", "الصنف", "Kalem"), L("Qty", "الكمية", "Miktar")] + \
            ([L("EGP", "جنيه", "EGP")] if m else []) + [L("Requests", "الطلبات", "Talepler")]
        body += _table(ih, [(escape(i["item"]), escape(_q(i["qty"]) + (" " + i["unit"] if i["unit"] else "")))
                            + ((_n(i["egp"]),) if m else ()) + (i["requests"],)
                            for i in v["top_items"][:EMAIL_ITEMS]], lang)
    if not v["rows"]:
        body += "<p>" + escape(L("Nothing was requested in this month.", "مفيش طلبات في الشهر ده.",
                                 "Bu ay hiçbir şey talep edilmedi.")) + "</p>"
    foot = escape(L("The attached Excel has every section: departments, daily trend, items, suppliers, "
                    "pipeline, requests and receipts. Stock levels are not in this "
                    "report yet: the store system is not online.",
                    "ملف الإكسيل المرفق فيه كل الأجزاء: الأقسام والحركة اليومية والأصناف والموردين "
                    "ومراحل الطلبات والطلبات والاستلامات. أرصدة المخزن مش في التقرير لسه: "
                    "نظام المخزن لسه مش أونلاين.",
                    "Ekteki Excel'de tüm bölümler var: departmanlar, günlük gidişat, kalemler, tedarikçiler, "
                    "süreç, talepler ve teslim alımlar. Stok seviyeleri henüz bu "
                    "raporda yok: depo sistemi çevrimiçi değil."))
    cta = L("Open the monthly report", "افتح التقرير الشهري", "Aylık raporu aç")
    html = _shell(lang, heading, body, cta if url else None, url, foot)
    text = heading + "\n\n" + "\n".join(lines) + "\n\n" + "\n".join(
        " · ".join(str(c) for c in (r["department"] or "-",) + tuple(
            [_n(r["spent"]) + " EGP"] if m else [r["requests"], r["approved"]])) for r in v["rows"]) \
        + ((f"\n\n{cta}: {url}") if url else "") + "\n\n— TC Platform"
    return heading, html, text


# --------------------------------------------------------------------------
# recipients + sending
# --------------------------------------------------------------------------
def recipients(conn):
    """[(user dict, departments or None, money)] for the automatic report."""
    mgr = {}
    for r in conn.execute("SELECT department, username FROM proc_dept_managers").fetchall():
        mgr.setdefault(r["username"], set()).add(r["department"])
    out = []
    for r in conn.execute(
            "SELECT id, username, full_name, role, extra_perms, email, notif_prefs, lang_pref, account_status "
            "FROM users WHERE is_active=1 AND COALESCE(account_status,'active')='active'").fetchall():
        u = dict(r)
        if u["role"] in C.NO_PRICE_ROLES:
            out.append((u, None, False))
        elif _is_mgmt(u):
            out.append((u, None, True))
        elif u["username"] in mgr:
            out.append((u, sorted(mgr[u["username"]]), True))
    return out


def _url(month):
    base = (getattr(Config, "PUBLIC_URL", "") or "").rstrip("/")
    return (base + "/procurement/monthly-report?month=" + month) if base else None


def send(targets, month):
    """Email `targets` [(user, departments, money)] the report for `month`, one message
    each (addressed to him: sent even when his prefs say only_mine). Returns the count sent."""
    from app.services.alerts import send_html_to
    conn = get_db()
    try:
        views = {}
        for _u, deps, money in targets:
            k = (tuple(deps) if deps is not None else None, money)
            if k not in views:
                views[k] = report(conn, month, deps, money)
    finally:
        conn.close()
    files = {}
    n = 0
    for u, deps, money in targets:
        if not (u.get("email") and svc._email_enabled(u.get("notif_prefs"), personal=True)):
            continue
        k = (tuple(deps) if deps is not None else None, money)
        if k not in files:
            files[k] = xlsx(views[k])
        lang = u.get("lang_pref") if u.get("lang_pref") in MONTHS else "en"
        subject, html, text = build(lang, views[k], _url(month))
        if send_html_to([u["email"]], subject, html, text,
                        attachments=[(filename(month), files[k],
                                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")]):
            n += 1
    return n


def send_to_user(user, month):
    """The admin's 'send me this report now': his own scope, no claim, no bell."""
    conn = get_db()
    try:
        sc = scope(conn, user)
    finally:
        conn.close()
    if sc is None:
        return 0
    return send([(dict(user), sc[0], sc[1])], month)


def month_key(now=None):
    """'monthrep:YYYY-MM' (the month that closed) from the 1st 08:00 Cairo on, else None."""
    local = _local(now)
    if local.day == 1 and local.hour < SEND_HOUR:
        return None
    return "monthrep:" + last_closed(now)


def email_on(conn):
    """The automatic email switch (the Budgets page sets it; missing = off)."""
    return (svc._raw_setting(conn, SETTING) or "").strip() == "1"


def maybe_send_monthly(now=None):
    """Send last month's report if it is due, switched on and not claimed yet.
    Returns the number of emails sent, or None when not due / off / already sent."""
    key = month_key(now)
    if not key:
        return None
    month = key.split(":", 1)[1]
    conn = get_db()
    try:
        if not email_on(conn):
            return None
        cur = conn.execute("INSERT OR IGNORE INTO proc_job_runs (job, ran_at) VALUES (?,?)",
                           (key, svc._now()))
        conn.commit()
        if (cur.rowcount or 0) != 1:
            return None
        targets = recipients(conn)
        svc.notify_users(conn, [u["username"] for u, _d, _m in targets], "info",
                         "Monthly report ready: %s" % month,
                         "The procurement report for %s is ready." % month,
                         link="/procurement/monthly-report?month=" + month, email=False)
        conn.commit()
    finally:
        conn.close()
    # shortcut: claimed before sending, so an SMTP outage skips that month's email (never doubles it)
    return send(targets, month)
