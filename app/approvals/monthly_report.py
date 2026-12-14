# -*- coding: utf-8 -*-
"""
Monthly procurement report per department (owner request 2026-12-14).

For one Cairo month 'YYYY-MM': per department the monthly budget, what was
spent (committed — the budget_status() status set and _EGP_GROSS_SQL: VAT in,
FX to EGP, minus budget_released), what is reserved (passed the budget gate,
still in the approval cycle), the requests raised / approved, budget exceptions
approved, requests deferred out of the month, the items bought (quantity, EGP
share, requests) and the items received (quantities only, from the GRNs dated
in the month). There is no stock figure: the store system is not online yet.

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
import io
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

log = logging.getLogger("tc.procurement.monthly_report")

TZ = ZoneInfo("Africa/Cairo")
SEND_HOUR = 8
SETTING = "budget_monthly_report"
_FMT = "%Y-%m-%d %H:%M:%S"
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
# Finance and management: every department with amounts (the board is not on it).
MGMT_ROLES = ("cfo", "financial_controller", "financial_director", "finance_manager", "ceo",
              "managing_director", "plant_director", "factory_manager", "supply_chain_director",
              "purchasing_manager")
_IN_COMMITTED = ",".join("'%s'" % s for s in COMMITTED)      # module constants, never user input
EMAIL_ITEMS = 10                                              # top lines per department in the email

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
    """A valid 'YYYY-MM' from the query string, else the last closed month."""
    raw = (raw or "").strip()
    return raw if _MONTH.match(raw) else last_closed(now)


def label(month, lang="en"):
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
def _budget_cols(conn):
    """True once the monthly budget columns (budget_month, budget_exc, deferred_to) exist."""
    # shortcut: lets this lane run before the budget-engine lane's migration; drop after both ship
    try:
        conn.execute("SELECT budget_month, budget_exc, deferred_to FROM pr_requests WHERE 1=0").fetchall()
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


def _blank_dept(d):
    return {"department": d, "budget": None, "spent": 0.0, "reserved": 0.0, "requests": 0,
            "approved": 0, "exceptions": 0, "deferred": 0, "receipts": 0, "items": {}, "received": {}}


def collect(conn, month):
    """Language-free figures for every department, money included (report() gates)."""
    cols = _budget_cols(conn)
    cm = charge_month_sql(cols)
    gross = svc._EGP_GROSS_SQL
    depts = {}

    def d(name):
        name = (name or "").strip()
        return depts.setdefault(name, _blank_dept(name))

    for r in conn.execute("SELECT department, SUM(amount) a FROM proc_budgets WHERE period=? "
                          "GROUP BY department", (month,)).fetchall():
        d(r["department"])["budget"] = float(r["a"] or 0)

    prs = {}
    for r in conn.execute(
            "SELECT id, department, status, " + gross + " AS egp FROM pr_requests "
            "WHERE status <> 'draft' AND " + cm + " = ?", (month,)).fetchall():
        x = d(r["department"])
        x["requests"] += 1
        if r["status"] in COMMITTED:
            x["approved"] += 1
            x["spent"] += float(r["egp"] or 0)
            prs[r["id"]] = (x, float(r["egp"] or 0))
    if cols:
        for r in conn.execute(
                "SELECT department, SUM(" + gross + ") s FROM pr_requests WHERE status='pending' "
                "AND pricing_status='priced' AND budget_month=? GROUP BY department", (month,)).fetchall():
            d(r["department"])["reserved"] += float(r["s"] or 0)
        for r in conn.execute("SELECT department, COUNT(*) n FROM pr_requests WHERE budget_exc='approved' "
                              "AND budget_month=? GROUP BY department", (month,)).fetchall():
            d(r["department"])["exceptions"] += r["n"]
        # a request deferred during M is sent to M+1 (deferred_to keeps its last deferral)
        for r in conn.execute("SELECT department, COUNT(*) n FROM pr_requests WHERE deferred_to=? "
                              "GROUP BY department", (shift(month, 1),)).fetchall():
            d(r["department"])["deferred"] += r["n"]

    # items bought: each request's committed EGP shared over its lines by line value
    lines = {}
    for r in conn.execute(
            "SELECT i.pr_id, i.item, i.description, i.unit, i.qty, i.unit_price, i.net_price, "
            "pi.name AS cat_name FROM pr_items i LEFT JOIN proc_items pi ON pi.id = i.item_id "
            "WHERE i.pr_id IN (SELECT id FROM pr_requests WHERE status IN (" + _IN_COMMITTED + ") "
            "AND " + cm + " = ?) ORDER BY i.pr_id, i.seq, i.id", (month,)).fetchall():
        lines.setdefault(r["pr_id"], []).append(r)
    for pid, ls in lines.items():
        if pid not in prs:
            continue
        x, egp = prs[pid]
        w = [float(l["qty"] or 0) * float(l["net_price"] or l["unit_price"] or 0) for l in ls]
        tw = sum(w)
        for l, wi in zip(ls, w):
            name = (l["cat_name"] or l["item"] or l["description"] or "").strip() or "—"
            unit = (l["unit"] or "").strip()
            it = x["items"].setdefault((_key(name), _key(unit)),
                                       {"item": name, "unit": unit, "qty": 0.0, "egp": 0.0, "prs": set()})
            it["qty"] += float(l["qty"] or 0)
            it["egp"] += egp * wi / tw if tw > 0 else egp / len(ls)
            it["prs"].add(pid)

    # items received: the GRNs dated in M (accepted quantities; no stock figure)
    lo, hi = _utc_bounds(month)
    grns = conn.execute(
        "SELECT g.pr_id, g.lines_json, p.department FROM pr_grn g JOIN pr_requests p ON p.id = g.pr_id "
        "WHERE g.created_at >= ? AND g.created_at < ?", (lo, hi)).fetchall()
    if grns:
        meta = {r["id"]: r for r in conn.execute(
            "SELECT i.id, i.item, i.unit, pi.name AS cat_name FROM pr_items i "
            "LEFT JOIN proc_items pi ON pi.id = i.item_id WHERE i.pr_id IN "
            "(SELECT pr_id FROM pr_grn WHERE created_at >= ? AND created_at < ?)", (lo, hi)).fetchall()}
        import json
        for g in grns:
            x = d(g["department"])
            x["receipts"] += 1
            try:
                gl = json.loads(g["lines_json"] or "[]")
            except (TypeError, ValueError):
                gl = []
            for l in gl if isinstance(gl, list) else []:
                qty = float((l or {}).get("accepted") or 0)
                if qty <= 0:
                    continue
                m = meta.get(l.get("item_id"))
                name = ((m and (m["cat_name"] or m["item"])) or l.get("item") or "").strip() or "—"
                unit = ((m and m["unit"]) or "").strip()
                it = x["received"].setdefault((_key(name), _key(unit)),
                                              {"item": name, "unit": unit, "qty": 0.0})
                it["qty"] += qty
    return depts


def _state(pct):
    if pct is None:
        return "none"
    return "crit" if pct >= 100 else ("warn" if pct >= 80 else "ok")


def report(conn, month, departments=None, money=True):
    """The month as one reader may see it. departments None = all; money False drops
    every amount (keys set to None), so no template / sheet / email can show one."""
    raw = collect(conn, month)
    if departments is not None:
        raw = {k: v for k, v in raw.items() if k in departments}
        for k in departments:                      # a manager sees his department even when quiet
            raw.setdefault(k, _blank_dept(k))
    rows = []
    for name in sorted(raw, key=lambda s: (not s, s.lower())):
        x = raw[name]
        items = sorted(({"item": i["item"], "unit": i["unit"], "qty": round(i["qty"], 3),
                         "egp": round(i["egp"], 2), "requests": len(i["prs"])}
                        for i in x["items"].values()),
                       key=lambda i: (-i["egp"], -i["qty"], i["item"].lower()))
        received = sorted(({"item": i["item"], "unit": i["unit"], "qty": round(i["qty"], 3)}
                           for i in x["received"].values()), key=lambda i: (-i["qty"], i["item"].lower()))
        b, used = x["budget"], x["spent"] + x["reserved"]
        pct = round(100 * used / b) if b else (None if b is None else (100 if used > 0 else 0))
        row = {"department": name, "requests": x["requests"], "approved": x["approved"],
               "exceptions": x["exceptions"], "deferred": x["deferred"], "receipts": x["receipts"],
               "items": items, "received": received, "has_budget": b is not None,
               "budget": b, "spent": round(x["spent"], 2), "reserved": round(x["reserved"], 2),
               "remaining": None if b is None else round(b - used, 2), "pct": pct, "state": _state(pct),
               "items_egp": round(sum(i["egp"] for i in items), 2)}
        if not money:
            for k in ("budget", "spent", "reserved", "remaining", "pct", "items_egp"):
                row[k] = None
            row["state"] = None
            for i in items:
                i["egp"] = None
            items.sort(key=lambda i: (-i["qty"], i["item"].lower()))   # the EGP order would rank the spend
        rows.append(row)
    tot = {k: sum(r[k] for r in rows) for k in ("requests", "approved", "exceptions", "deferred", "receipts")}
    if money:
        budgeted = [r for r in rows if r["has_budget"]]
        tot.update(budget=sum(r["budget"] for r in budgeted) if budgeted else None,
                   spent=round(sum(r["spent"] for r in rows), 2),
                   reserved=round(sum(r["reserved"] for r in rows), 2))
        tot["remaining"] = (None if tot["budget"] is None else
                            round(tot["budget"] - sum(r["spent"] + r["reserved"] for r in budgeted), 2))
    return {"month": month, "money": money, "all": departments is None,
            "departments": departments, "rows": rows, "totals": tot}


def for_user(conn, user, month):
    sc = scope(conn, user)
    return None if sc is None else report(conn, month, *sc)


# --------------------------------------------------------------------------
# Excel
# --------------------------------------------------------------------------
def xlsx(v):
    """Sheets By department / Items / Received; money columns only when v['money']."""
    import openpyxl
    from openpyxl.styles import Font
    from app.services.reports import _cell        # department / item text is typed by people
    money_fmt = "#,##0.00"
    m = v["money"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "By department"
    head = ["Department"] + (["Budget (EGP)", "Spent (EGP)", "Reserved (EGP)", "Remaining (EGP)", "Used %"]
                             if m else []) + ["Requests", "Approved", "Exceptions approved",
                                              "Deferred to next month", "Receipts"]
    ws.append(head)
    for r in v["rows"]:
        ws.append([_cell(r["department"] or "-")]
                  + ([r["budget"], r["spent"], r["reserved"], r["remaining"], r["pct"]] if m else [])
                  + [r["requests"], r["approved"], r["exceptions"], r["deferred"], r["receipts"]])
    t = v["totals"]
    ws.append(["Total"] + ([t["budget"], t["spent"], t["reserved"], t["remaining"], None] if m else [])
              + [t["requests"], t["approved"], t["exceptions"], t["deferred"], t["receipts"]])
    ws2 = wb.create_sheet("Items")
    ws2.append(["Department", "Item", "Unit", "Quantity"] + (["EGP"] if m else []) + ["Requests"])
    for r in v["rows"]:
        for i in r["items"]:
            ws2.append([_cell(r["department"] or "-"), _cell(i["item"]), _cell(i["unit"]), i["qty"]]
                       + ([i["egp"]] if m else []) + [i["requests"]])
    ws3 = wb.create_sheet("Received")
    ws3.append(["Department", "Item", "Unit", "Quantity received"])
    for r in v["rows"]:
        for i in r["received"]:
            ws3.append([_cell(r["department"] or "-"), _cell(i["item"]), _cell(i["unit"]), i["qty"]])
    for sh in (ws, ws2, ws3):
        for c in sh[1]:
            c.font = Font(bold=True)
        sh.freeze_panes = "A2"
        for i, c in enumerate(sh[1]):
            sh.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = 34 if i in (0, 1) else 16
    if m:
        for col in "BCDE":
            for c in ws[col][1:]:
                c.number_format = money_fmt
        for c in ws2["E"][1:]:
            c.number_format = money_fmt
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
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
    lines.append(L(f"Requests: {t['requests']} · approved: {t['approved']} · receipts: {t['receipts']}",
                   f"الطلبات: {t['requests']} · المعتمد: {t['approved']} · الاستلامات: {t['receipts']}",
                   f"Talepler: {t['requests']} · onaylanan: {t['approved']} · teslim alımlar: {t['receipts']}"))
    if not m:
        lines.append(L("Quantities only — prices are not shown to warehouse roles.",
                       "كميات بس — الأسعار مش بتظهر لأدوار المخزن.",
                       "Yalnızca miktarlar — fiyatlar depo rollerine gösterilmez."))
    body = "".join(f'<p style="font-size:15px;margin:0 0 6px"><b><bdi>{escape(x)}</bdi></b></p>' for x in lines)
    dept = L("Department", "القسم", "Departman")
    if m:
        head = [dept, L("Budget", "الميزانية", "Bütçe"), L("Spent", "المصروف", "Harcanan"),
                L("Used", "المستخدم", "Kullanılan"), L("Remaining", "المتبقي", "Kalan")]
        rows = [(escape(r["department"] or "—"), _n(r["budget"]), _n(r["spent"]),
                 "—" if r["pct"] is None else "%d%%" % r["pct"], _n(r["remaining"])) for r in v["rows"]]
    else:
        head = [dept, L("Requests", "الطلبات", "Talepler"), L("Approved", "المعتمد", "Onaylanan"),
                L("Receipts", "الاستلامات", "Teslim alımlar")]
        rows = [(escape(r["department"] or "—"), r["requests"], r["approved"], r["receipts"]) for r in v["rows"]]
    body += f'<h2 style="font-size:15px;margin:18px 0 8px">{escape(L("By department", "حسب القسم", "Departmana göre"))}</h2>'
    body += _table(head, rows, lang)
    for r in v["rows"]:
        if not r["items"]:
            continue
        body += f'<h2 style="font-size:14px;margin:16px 0 6px">{escape(r["department"] or "—")} · ' \
                f'{escape(L("items bought", "الأصناف المشتراة", "satın alınan kalemler"))}</h2>'
        ih = [L("Item", "الصنف", "Kalem"), L("Qty", "الكمية", "Miktar")] + \
            ([L("EGP", "جنيه", "EGP")] if m else []) + [L("Requests", "الطلبات", "Talepler")]
        body += _table(ih, [(escape(i["item"]), escape(_q(i["qty"]) + (" " + i["unit"] if i["unit"] else "")))
                            + ((_n(i["egp"]),) if m else ()) + (i["requests"],)
                            for i in r["items"][:EMAIL_ITEMS]], lang)
    if not v["rows"]:
        body += "<p>" + escape(L("Nothing was requested in this month.", "مفيش طلبات في الشهر ده.",
                                 "Bu ay hiçbir şey talep edilmedi.")) + "</p>"
    foot = escape(L("The attached Excel has every item and every receipt. Stock levels are not in this "
                    "report yet: the store system is not online.",
                    "ملف الإكسيل المرفق فيه كل الأصناف وكل الاستلامات. أرصدة المخزن مش في التقرير لسه: "
                    "نظام المخزن لسه مش أونلاين.",
                    "Ekteki Excel'de tüm kalemler ve tüm teslim alımlar var. Stok seviyeleri henüz bu "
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
