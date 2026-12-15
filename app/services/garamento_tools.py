# -*- coding: utf-8 -*-
"""
TC Platform — "Ask the system": Garamento's read-only data tools.

THE MODEL NEVER WRITES SQL. It may only pick one tool from CATALOGUE and fill
its arguments; validate() checks the name and every argument against the
whitelist (unknown tool, unknown argument, wrong type or out-of-range value ->
refused, nothing runs). A tool runs fixed, parameterised, read-only SQL — the
procurement ones through approvals.analytics, so a figure here is the figure
the analytics workspace shows — with the CURRENT user's scope:

  * procurement tools need proc_view. A user who does not see every request
    (services.sees_all_prs) is answered from their OWN requests only (the
    can_view_pr rule), and company-wide supplier performance is refused;
  * amounts only for a full-money viewer (services.money_view == "full");
    everyone else gets counts and amounts_hidden;
  * maintenance needs maint_view (never for procurement-only users),
    warehouse needs wh_view. No cost price ever leaves the warehouse tool;
  * production (the Garments IO floor: lines, bottlenecks, quality, machines
    down, operators, orders, downtime) needs gio_view; the data functions live in
    app.gio.assist.services and never return a price, a cost or a salary.

Tool results are DATA handed back to the model: they never pick a tool, an
argument or a permission. The period is resolved here, deterministically, from
the question text when it names one ("الربع اللي فات", "last quarter"); the
model's choice is only the fallback.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path

from app.security import user_has_permission

# --------------------------------------------------------------------------
# periods
# --------------------------------------------------------------------------
PERIODS = ("this_month", "last_month", "this_quarter", "last_quarter", "this_year",
           "last_year", "last_30_days", "last_90_days", "last_6_months", "last_12_months", "all_time")
DEFAULT_PERIOD = "last_12_months"

_AR_MARKS = re.compile("[ً-ْـ]")       # tashkeel + tatweel


def _norm(s):
    s = _AR_MARKS.sub("", (s or "").lower())
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ة", "ه"), ("ى", "ي")):
        s = s.replace(a, b)
    s = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    return re.sub(r"\s+", " ", s)


# A clitic glued to the article: "بالشهر" / "للربع" / "والسنه" -> "الشهر" / "الربع" / "السنه".
_AR_CLITIC = re.compile(r"(?<!\w)(?:[وف]?(?:بال|كال|لل)|[وف]ال)")


def _norm_q(s, turkish=False):
    """_norm for matching a question; `turkish` lower-cases I -> ı, İ -> i first."""
    if turkish:
        s = (s or "").replace("I", "ı").replace("İ", "i")
    return _AR_CLITIC.sub("ال", _norm(s))


# First match wins, so longer / more specific phrases sit above shorter ones.
_PHRASES = (
    ("last_90_days", ("last 90 days", "last 3 months", "past 3 months", "last three months",
                      "اخر 3 شهور", "اخر تلات شهور", "اخر ثلاث شهور", "اخر 90 يوم",
                      "son 3 ay", "son 90 gün")),
    ("last_6_months", ("last 6 months", "past 6 months", "last six months", "past six months",
                       "اخر 6 شهور", "اخر سته شهور", "اخر ست شهور", "اخر سته اشهر", "son 6 ay", "son altı ay")),
    ("last_12_months", ("last 12 months", "past 12 months", "past year", "اخر 12 شهر",
                        "اخر سنه", "son 12 ay", "son bir yıl")),
    ("last_30_days", ("last 30 days", "past 30 days", "اخر 30 يوم", "اخر شهر", "son 30 gün")),
    ("last_quarter", ("last quarter", "previous quarter", "past quarter", "الربع اللي فات",
                      "الربع الماضي", "الربع السابق", "الربع الفائت", "اخر ربع",
                      "geçen çeyrek", "önceki çeyrek", "son çeyrek")),
    ("this_quarter", ("this quarter", "current quarter", "الربع ده", "الربع دا", "الربع الحالي",
                      "هذا الربع", "bu çeyrek")),
    ("last_month", ("last month", "previous month", "الشهر اللي فات", "الشهر الماضي",
                    "الشهر السابق", "الشهر الفائت", "geçen ay", "önceki ay")),
    ("this_month", ("this month", "current month", "الشهر ده", "الشهر دا", "الشهر الحالي",
                    "هذا الشهر", "bu ay")),
    ("last_year", ("last year", "previous year", "السنه اللي فاتت", "السنه الماضيه",
                   "العام الماضي", "السنه السابقه", "العام اللي فات", "geçen yıl", "geçen sene")),
    ("this_year", ("this year", "year to date", "ytd", "السنه دي", "السنه الحاليه", "هذا العام",
                   "هذه السنه", "السنادي", "العام الحالي", "bu yıl", "bu sene")),
    ("all_time", ("all time", "ever", "من الاول", "من البدايه", "tüm zamanlar")),
)
_PERIOD_RX = tuple((key, re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(re.escape(_norm(p)) for p in ph)))
                   for key, ph in _PHRASES)


def parse_period(text):
    """The period a question names, or None (then the model's pick is used)."""
    forms = (_norm_q(text), _norm_q(text, turkish=True))
    for key, rx in _PERIOD_RX:
        if any(rx.search(t) for t in forms):
            return key
    return None


def factory_today():
    """The plant's date (Config.TC_TZ), not the UTC host's: around midnight on the
    1st, "this month" must already be the new month."""
    from app.routes.main import _today
    return _today()


def period_range(key, today=None):
    """(from, to) ISO dates, inclusive; ('', '') for all time."""
    t = today or factory_today()
    if key == "all_time":
        return "", ""
    q0 = date(t.year, 3 * ((t.month - 1) // 3) + 1, 1)
    if key == "this_month":
        lo, hi = date(t.year, t.month, 1), t
    elif key == "last_month":
        hi = date(t.year, t.month, 1) - timedelta(days=1)
        lo = date(hi.year, hi.month, 1)
    elif key == "this_quarter":
        lo, hi = q0, t
    elif key == "last_quarter":
        hi = q0 - timedelta(days=1)
        lo = date(hi.year, 3 * ((hi.month - 1) // 3) + 1, 1)
    elif key == "this_year":
        lo, hi = date(t.year, 1, 1), t
    elif key == "last_year":
        lo, hi = date(t.year - 1, 1, 1), date(t.year - 1, 12, 31)
    else:
        days = {"last_30_days": 30, "last_90_days": 90, "last_6_months": 182}.get(key, 365)
        lo, hi = t - timedelta(days=days - 1), t
    return lo.isoformat(), hi.isoformat()


# --------------------------------------------------------------------------
# per-user rate limit
# --------------------------------------------------------------------------
RATE_PER_HOUR = 30
_USES, _LOCK = {}, threading.Lock()


def rate_ok(username, now=None):
    """Take one of the user's hourly slots (check + reserve under one lock, so
    parallel requests cannot all slip past the cap). False = cap reached."""
    # shortcut: in-process counter; render.yaml runs ONE gunicorn worker. Move it
    # to a table if that ever becomes several workers or hosts.
    now = now or time.time()
    with _LOCK:
        hits = [t for t in _USES.get(username, []) if now - t < 3600]
        if len(hits) >= RATE_PER_HOUR:
            _USES[username] = hits
            return False
        _USES[username] = hits + [now]
        return True


# --------------------------------------------------------------------------
# texts: the en.json strings (the model reads English; the browser translates
# the same ask.* keys with window.tcT)
# --------------------------------------------------------------------------
_TXT = {}


def text(key, lang="en"):
    lang = lang if lang in ("en", "ar", "tr") else "en"
    if key.startswith("gio.assist."):        # the production tools' labels live with their lane
        from app.gio.assist.services import tr
        return tr(key, lang)
    if lang not in _TXT:
        try:
            p = Path(__file__).resolve().parents[1] / "static" / "i18n" / ("%s.json" % lang)
            _TXT[lang] = {k: v for k, v in json.loads(p.read_text(encoding="utf-8")).items()
                          if k.startswith(("ask.", "mx."))}
        except Exception:                                    # noqa: BLE001
            _TXT[lang] = {}
    return _TXT[lang].get(key) or (text(key) if lang != "en" else key)


def en(key):
    return text(key, "en")


def _val(key, code, lang):
    """A stored code as a reader sees it (ask.* key), else the code itself."""
    v = text(key, lang)
    return code if v == key else v


# --------------------------------------------------------------------------
# scope
# --------------------------------------------------------------------------
def _scope(user):
    from app.approvals import services as svc
    from app.proc_scope import is_procurement_only
    return {"proc": user_has_permission(user, "proc_view"),
            "maint": user_has_permission(user, "maint_view") and not is_procurement_only(user),
            "wh": user_has_permission(user, "wh_view"),
            "prod": user_has_permission(user, "gio_view"),
            "sees_all": svc.sees_all_prs(user),
            "money": svc.money_view(user) == "full"}


def available(user):
    """Does this user get any data tool at all?"""
    if not user:
        return False
    s = _scope(user)
    return s["proc"] or s["maint"] or s["wh"] or s["prod"]


# --------------------------------------------------------------------------
# filter values (category / department / supplier) — resolved here, never
# trusted as typed by the model
# --------------------------------------------------------------------------
_OPTS = {"at": 0.0, "v": None}
_OPTS_TTL = 600


def _options():
    from app.approvals import analytics as an
    if _OPTS["v"] is None or time.time() - _OPTS["at"] > _OPTS_TTL:
        _OPTS["v"], _OPTS["at"] = an.filter_options(), time.time()
    return _OPTS["v"]


def _resolve(kind, value, sees_all):
    """(stored value, None) or (None, refusal). Candidates are only named to a
    user who may see every request (a supplier list is not a requester's)."""
    opts = _options().get(kind) or []
    v = _norm(value)
    exact = [o for o in opts if _norm(o) == v]
    if exact:
        return exact[0], None
    # Only "what was typed starts a word of a stored value" ("chemical" -> "Chemicals"),
    # never a short stored value inside the typed word ("IT" inside "Quality").
    rx = re.compile(r"(?<!\w)" + re.escape(v)) if len(v) >= 3 else None
    near = [o for o in opts if rx and rx.search(_norm(o))]
    if len(near) == 1:
        return near[0], None
    if near and sees_all:
        return None, {"ambiguous": near[:10]}
    return None, {"not_found": value[:80],
                  "known": opts[:25] if (sees_all or kind != "vendor") else []}


# --------------------------------------------------------------------------
# the tools
# --------------------------------------------------------------------------
def _an_filters(ctx, **extra):
    from app.approvals import analytics as an
    f = {k: "" for k in an.FILTER_KEYS}
    f.update({"period": "custom" if ctx["from"] else "all", "from": ctx["from"], "to": ctx["to"]})
    f.update(extra)
    if not ctx["sees_all"]:
        f["owner"] = (ctx["user"].get("username"), ctx["user"].get("id"))
    return f


def _filters(a, ctx):
    out = {}
    for arg, kind in (("category", "cat"), ("department", "dept"), ("supplier", "vendor")):
        if a.get(arg):
            val, err = _resolve(kind, a[arg], ctx["sees_all"])
            if err:
                return None, dict(err, filter=arg)
            out[kind] = val
    return out, None


def _top(a, default=10):
    return int(a.get("top") or default)


def _url(endpoint, **kw):
    try:
        from flask import url_for
        return url_for(endpoint, **kw)
    except Exception:                                        # noqa: BLE001
        return ""


def _proc_links(ctx, f=None):
    if not ctx["sees_all"]:
        return [{"key": "ask.link.my_requests", "url": _url("approvals.listing", mine=1)}]
    from app.approvals import analytics as an
    args = an.filter_args(f) if f else {}
    return [{"key": "ask.link.analytics", "url": _url("approvals.analytics", **args)}]


def _by_value(rows, top, label_sort=False):
    if label_sort:                   # months: the LATEST `top`, oldest first
        return sorted(rows, key=lambda r: r[0])[-top:]
    rows = [r for r in rows if any(r[1:])]
    rows.sort(key=lambda r: -(r[1] or 0))
    return rows[:top]


def _months(raw, ctx):
    """Month rows with every month of the period present (0 when nothing)."""
    from app.approvals import analytics as an
    got = {d0: (v, n) for d0, _d1, v, n in raw}
    keys = an._periods("month", (ctx["from"], ctx["to"]), list(got)) or sorted(got)
    return [(k, None, (got.get(k) or (0, 0))[0], (got.get(k) or (0, 0))[1]) for k in keys]


def _others(rows, full, lang):
    """Append an 'Others' row when `top` cut rows off a measure that adds up, so the
    visible rows and the total agree."""
    rest = round(sum(r[1] or 0 for r in full) - sum(r[1] or 0 for r in rows), 2)
    if len(full) > len(rows) and rest:
        rows.append([text("ask.others", lang), rest] + [None] * (len(rows[0]) - 2 if rows else 0))
    return rows


def t_spend_by(a, ctx):
    from app.approvals import analytics as an
    group = a.get("group_by") or "category"
    flt, err = _filters(a, ctx)
    if err:
        return {"refused": err}
    money = ctx["money"]
    f = _an_filters(ctx, **flt)
    if not money:
        f["committed"] = True        # the same approved-or-later set the spend figure covers
    cfg = {"d1": group, "d2": "", "m": "spend" if money else "requests",
           "agg": "sum" if money else "count"}
    raw = an.query(cfg, f, today=ctx["today"])
    if group == "month":
        raw = _months(raw, ctx)
    full = [[an.label(group, d0, ctx["lang"]), v or 0, n] for d0, _d1, v, n in raw]
    rows = _by_value(list(full), _top(a, 13 if group == "month" else 10), label_sort=group == "month")
    # Money splits across groups and adds up. A request COUNT does not where one request
    # spans several groups (lines in two categories, orders with two suppliers).
    adds_up = money or group in ("department", "month")
    total = round(sum(r[1] for r in full), 2) if adds_up else None
    if adds_up and group != "month":
        rows = _others(rows, full, ctx["lang"])
    if money:
        cols = [("ask.col." + group, "text"), ("ask.col.spend_egp", "money"), ("ask.col.requests", "int")]
        how = "ask.how.spend"
    else:
        cols = [("ask.col." + group, "text"), ("ask.col.requests", "int")]
        rows = [[r[0], int(r[1] or 0)] for r in rows]
        how = "ask.how.spend_hidden"
    return {"cols": cols, "rows": rows, "total": total, "how": how,
            "filters": {k: v for k, v in flt.items()}, "links": _proc_links(ctx, f)}


def t_requests_count(a, ctx):
    from app.approvals import analytics as an
    group = a.get("group_by") or "department"
    flt, err = _filters(a, ctx)
    if err:
        return {"refused": err}
    if a.get("status"):
        flt["status"] = a["status"]
    f = _an_filters(ctx, **flt)
    f["exclude_draft"] = a.get("status") != "draft"
    d1 = "status" if group == "none" else group
    raw = an.query({"d1": d1, "d2": "", "m": "requests", "agg": "count"}, f, today=ctx["today"])
    if group == "month":
        raw = _months(raw, ctx)
    full = [[an.label(d1, d0, ctx["lang"]), int(v or 0)] for d0, _d1, v, _n in raw]
    total = sum(r[1] for r in full)
    if group == "none":              # one number: no 'Total' footer repeating it
        return {"cols": [("ask.col.group", "text"), ("ask.col.requests", "int")],
                "rows": [[text("ask.all", ctx["lang"]), total]], "total": None,
                "how": "ask.how.requests", "filters": flt, "links": _proc_links(ctx, f)}
    rows = _by_value(list(full), _top(a, 13 if group == "month" else 10), label_sort=group == "month")
    adds_up = group != "category"    # a request with lines in two categories counts in both
    if adds_up and group != "month":
        rows = _others(rows, full, ctx["lang"])
    return {"cols": [("ask.col." + d1, "text"), ("ask.col.requests", "int")],
            "rows": rows, "total": total if adds_up else None,
            "how": "ask.how.requests", "filters": flt, "links": _proc_links(ctx, f)}


def t_pending_by_stage(a, ctx):
    from app.approvals import aging, analytics as an
    from app.approvals import services as svc
    from app.db import get_db
    sql, args = aging._PENDING_SQL, []
    if not ctx["sees_all"]:
        sql += " AND (LOWER(COALESCE(p.requester, '')) = ? OR p.requester_user_id = ?)"
        args += [str(ctx["user"].get("username") or "").lower(), ctx["user"].get("id")]
    if a.get("department"):
        dept, err = _resolve("dept", a["department"], ctx["sees_all"])
        if err:
            return {"refused": dict(err, filter="department")}
        sql += " AND COALESCE(TRIM(p.department), '') = ?"
        args.append(dept)
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(sql, tuple(args)).fetchall()]
    finally:
        conn.close()
    by, every = {}, set()
    for r in rows:
        s = by.setdefault(r["stage"], {"ids": set(), "oldest": 0.0, "value": 0.0})
        if r["pr_id"] in s["ids"]:
            continue
        s["ids"].add(r["pr_id"])
        every.add(r["pr_id"])
        s["oldest"] = max(s["oldest"], aging._days(r.get("activated_at") or r.get("submitted_at")) or 0.0)
        if ctx["money"]:
            s["value"] += svc.egp_commitment(r)
    out = sorted(([an.stage_name(k, ctx["lang"]), len(v["ids"]), round(v["oldest"], 1), round(v["value"], 2)]
                  for k, v in by.items()), key=lambda r: -r[1])
    cols = [("ask.col.stage", "text"), ("ask.col.requests", "int"), ("ask.col.oldest_days", "num")]
    if ctx["money"]:
        cols.append(("ask.col.value_egp", "money"))
    else:
        out = [r[:3] for r in out]
    links = ([{"key": "ask.link.aging", "url": _url("proc_aging.index")}] if ctx["sees_all"]
             else _proc_links(ctx))
    return {"cols": cols, "rows": out, "total": len(every), "how": "ask.how.pending", "links": links}


def t_late_vendors(a, ctx):
    from app.approvals import analytics as an
    if not ctx["sees_all"]:
        return {"denied": "company_wide_procurement"}
    f = _an_filters(ctx)
    rows = an.supplier_performance(f, today=ctx["today"], top=500, money=False)
    late = [r for r in rows if r["overdue"] or (r["ontime"] is not None and r["ontime"] < 100)]
    late.sort(key=lambda r: (-r["overdue"], r["ontime"] if r["ontime"] is not None else 101))
    out = [[r["supplier"], r["overdue"], r["ontime"], r["ontime_n"], r["lead"], r["pos"]]
           for r in late[:_top(a)]]
    return {"cols": [("ask.col.supplier", "text"), ("ask.col.overdue_open", "int"),
                     ("ask.col.ontime_pct", "num"), ("ask.col.deliveries", "int"),
                     ("ask.col.lead_days", "num"), ("ask.col.pos", "int")],
            "rows": out, "matches": len(late), "how": "ask.how.late",
            "links": [{"key": "ask.link.vendors", "url": _url("approvals.vendors")}]}


def t_top_items(a, ctx):
    from app.approvals import analytics as an
    flt, err = _filters(a, ctx)
    if err:
        return {"refused": err}
    by = a.get("by") or "qty"
    hidden = by == "spend" and not ctx["money"]
    if hidden:
        by = "qty"
    f = _an_filters(ctx, **flt)
    raw = an.query({"d1": "item", "d2": "", "m": "spend" if by == "spend" else "qty", "agg": "sum"},
                   f, today=ctx["today"])
    rows = _by_value([[an.label("item", d0, ctx["lang"]), round(v or 0, 2), n] for d0, _d1, v, n in raw],
                     _top(a))
    col = ("ask.col.spend_egp", "money") if by == "spend" else ("ask.col.qty", "num")
    return {"cols": [("ask.col.item", "text"), col, ("ask.col.requests", "int")], "rows": rows,
            "how": "ask.how.items_spend" if by == "spend" else "ask.how.items_qty",
            "amounts_hidden": hidden, "filters": flt, "links": _proc_links(ctx, f)}


def t_avg_approval_time(a, ctx):
    from app.approvals import analytics as an
    group = a.get("group_by") or "none"
    flt, err = _filters({"department": a.get("department")}, ctx)
    if err:
        return {"refused": err}
    f = _an_filters(ctx, **flt)
    if group == "stage":
        rows = [[an.stage_name(r["stage"], ctx["lang"]), r["hours"], r["waiting"], r["rejected"]]
                for r in an.stage_times(f, today=ctx["today"]) if r["hours"] is not None or r["waiting"]]
        return {"cols": [("ask.col.stage", "text"), ("ask.col.avg_hours", "num"),
                         ("ask.col.waiting", "int"), ("ask.col.rejected", "int")],
                "rows": rows[:_top(a, 15)], "how": "ask.how.stage_time", "filters": flt,
                "links": _proc_links(ctx, f)}
    if group == "department":
        raw = an.query({"d1": "department", "d2": "", "m": "cycle", "agg": "avg"}, f, today=ctx["today"])
        rows = _by_value([[an.label("department", d0, ctx["lang"]), round(v, 1) if v is not None else None, n]
                          for d0, _d1, v, n in raw if v is not None], _top(a, 15))
    else:
        # n = the requests that HAVE a cycle time (the set averaged), as in the department mode
        raw = [(v, n) for _d0, _d1, v, n in an.query({"d1": "status", "d2": "", "m": "cycle", "agg": "avg"},
                                                      f, today=ctx["today"]) if v is not None and n]
        n = sum(x[1] for x in raw)
        rows = [[text("ask.all", ctx["lang"]), round(sum(v * c for v, c in raw) / n, 1), n]] if n else []
    return {"cols": [("ask.col." + ("department" if group == "department" else "group"), "text"),
                     ("ask.col.avg_days", "num"), ("ask.col.requests", "int")],
            "rows": rows, "how": "ask.how.cycle", "filters": flt, "links": _proc_links(ctx, f)}


_MNT_OPEN = "COALESCE(t.is_active, 1) = 1 AND COALESCE(t.status, '') NOT IN ('closed', 'cancelled', 'rejected')"
_MNT_GROUP = {"machine": "COALESCE(NULLIF(TRIM(t.machine_code), ''), '')",
              "priority": "COALESCE(t.priority, '')",
              "department": "COALESCE(TRIM(t.department), '')",
              "status": "COALESCE(t.status, '')"}


def t_maintenance_open(a, ctx):
    from app.db import get_db
    group = a.get("group_by") or "machine"
    col = _MNT_GROUP[group]                     # whitelisted key -> module-authored SQL
    sql = ("SELECT %s AS k, MAX(COALESCE(m.name, '')) AS nm, COUNT(*) AS n, "
           "SUM(CASE WHEN t.priority = 'critical' THEN 1 ELSE 0 END) AS crit, "
           "SUM(CASE WHEN COALESCE(t.production_stopped, 0) = 1 THEN 1 ELSE 0 END) AS stopped "
           "FROM mnt_tickets t LEFT JOIN mnt_machines m ON m.id = t.machine_id "
           "WHERE %s GROUP BY %s" % (col, _MNT_OPEN, col))
    conn = get_db()
    try:
        raw = [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()
    raw.sort(key=lambda r: (-(r["n"] or 0), -(r["crit"] or 0)))
    def lab(r):
        if group in ("priority", "status") and r["k"]:
            return _val("mx." + r["k"], r["k"], ctx["lang"])
        return (r["k"] + (" · " + r["nm"] if group == "machine" and r["nm"] else "")) or "—"
    rows = [[lab(r), int(r["n"] or 0), int(r["crit"] or 0), int(r["stopped"] or 0)] for r in raw]
    return {"cols": [("ask.col." + group, "text"), ("ask.col.open", "int"),
                     ("ask.col.critical", "int"), ("ask.col.stopped", "int")],
            "rows": rows[:_top(a)], "total": sum(r[1] for r in rows), "how": "ask.how.maint",
            "links": [{"key": "ask.link.tickets", "url": _url("maintenance.tickets")}]}


def t_warehouse_low_stock(a, ctx):
    from app.warehouse import services as wh
    mats = wh.list_materials(kind=a.get("kind") or None, low_only=True)
    mats.sort(key=lambda m: (m["available"] / m["reorder_level"]) if m.get("reorder_level") else 0)
    rows = [["%s · %s" % (m["code"], m.get("name") or ""),
             _val("ask.val." + (m.get("kind") or ""), m.get("kind") or "", ctx["lang"]), m["available"],
             m.get("reorder_level") or 0, m.get("uom") or ""] for m in mats[:_top(a)]]
    return {"cols": [("ask.col.material", "text"), ("ask.col.kind", "text"), ("ask.col.available", "num"),
                     ("ask.col.reorder", "num"), ("ask.col.uom", "text")],
            "rows": rows, "matches": len(mats), "how": "ask.how.stock",
            "links": [{"key": "ask.link.materials", "url": _url("warehouse.materials", low=1)}]}


def _prod(name):
    """A production tool: app.gio.assist.services.tool_<name>(args, ctx), imported
    on first use (the gio lane imports this module, not the other way round)."""
    def fn(a, ctx):
        from app.gio.assist import services as gs
        return getattr(gs, "tool_" + name)(a, ctx)
    fn.__name__ = "t_" + name
    return fn


# --------------------------------------------------------------------------
# the catalogue (the ONLY things the model can ask for)
# --------------------------------------------------------------------------
_PERIOD = ("enum", PERIODS)
_TOP = ("int", 1, 25)
CATALOGUE = {
    "spend_by": {
        "area": "proc", "period": True, "fn": t_spend_by,
        "desc": ("Procurement spend (committed purchase requests, EGP, VAT included) for a period, "
                 "grouped by category, department, supplier, item or month; optional filters."),
        "args": {"period": _PERIOD,
                 "group_by": ("enum", ("category", "department", "supplier", "item", "month")),
                 "category": ("str", 80), "department": ("str", 80), "supplier": ("str", 120),
                 "top": _TOP}},
    "requests_count": {
        "area": "proc", "period": True, "fn": t_requests_count,
        "desc": ("How many purchase requests were raised in a period (drafts excluded), grouped by "
                 "status, department, category, month or requester, or one total (none). Use for "
                 "'which department requests most'."),
        "args": {"period": _PERIOD,
                 "group_by": ("enum", ("none", "status", "department", "category", "month", "requester")),
                 "status": ("enum", ("draft", "pending", "approved", "rejected", "po_issued", "in_transit",
                                     "partially_received", "received", "closed", "cancelled")),
                 "category": ("str", 80), "department": ("str", 80), "top": _TOP}},
    "pending_by_stage": {
        "area": "proc", "period": False, "fn": t_pending_by_stage,
        "desc": ("Purchase requests waiting for approval RIGHT NOW, per approval stage (e.g. finance, "
                 "warehouse, purchasing, CFO), with the oldest wait in days. Use for 'how many "
                 "requests are waiting for finance'."),
        "args": {"department": ("str", 80)}},
    "late_vendors": {
        "area": "proc", "period": True, "fn": t_late_vendors,
        "desc": ("Suppliers that deliver late: open orders past the required date and on-time "
                 "delivery rate, worst first."),
        "args": {"period": _PERIOD, "top": _TOP}},
    "top_items": {
        "area": "proc", "period": True, "fn": t_top_items,
        "desc": "Most-bought items in a period by quantity (qty) or by spend.",
        "args": {"period": _PERIOD, "by": ("enum", ("qty", "spend")), "category": ("str", 80),
                 "department": ("str", 80), "top": _TOP}},
    "avg_approval_time": {
        "area": "proc", "period": True, "fn": t_avg_approval_time,
        "desc": ("Average approval time of purchase requests (submitted to approved, days) overall or "
                 "per department, or average hours per approval stage (bottlenecks)."),
        "args": {"period": _PERIOD, "group_by": ("enum", ("none", "department", "stage")),
                 "department": ("str", 80), "top": _TOP}},
    "maintenance_open": {
        "area": "maint", "period": False, "fn": t_maintenance_open,
        "desc": ("Open maintenance tickets now, grouped by machine, priority, department or status, "
                 "with critical and production-stopped counts."),
        "args": {"group_by": ("enum", tuple(_MNT_GROUP)), "top": _TOP}},
    "warehouse_low_stock": {
        "area": "wh", "period": False, "fn": t_warehouse_low_stock,
        "desc": "Warehouse materials at or below their reorder level now (fabric, trim, accessory).",
        "args": {"kind": ("enum", ("fabric", "trim", "accessory")), "top": _TOP}},
    "line_status": {
        "area": "prod", "period": False, "fn": _prod("line_status"),
        "desc": ("Sewing lines TODAY: output vs target (pieces), achievement %, efficiency %, rejects and "
                 "the running order, for one line (line: its number or name, e.g. '3') or every line. "
                 "Use for 'how is line 3 doing', 'how much did we produce today'."),
        "args": {"line": ("str", 40)}},
    "bottlenecks_now": {
        "area": "prod", "period": False, "fn": _prod("bottlenecks_now"),
        "desc": ("Where work piles up NOW: per line, the operation with the most pieces waiting in front of "
                 "it (live from today's scans), else the bulletin's slowest operation."),
        "args": {"top": _TOP}},
    "quality_today": {
        "area": "prod", "period": False, "fn": _prod("quality_today"),
        "desc": ("Quality TODAY: DHU, right-first-time %, top defects, and defects per line (worst first). "
                 "Use for 'which line has the most defects today'. Optional line."),
        "args": {"line": ("str", 40)}},
    "machines_down": {
        "area": "prod", "period": False, "fn": _prod("machines_down"),
        "desc": "Machines stopped or under maintenance right now, with their line, open ticket and minutes down.",
        "args": {"top": _TOP}},
    "operator_summary": {
        "area": "prod", "period": False, "fn": _prod("operator_summary"),
        "desc": ("One sewing operator TODAY by badge or employee code: good pieces, rework/rejects, earned "
                 "minutes, efficiency (today and last 30 days), quality and skills. Never pay."),
        "args": {"code": ("str", 40)}},
    "order_progress": {
        "area": "prod", "period": False, "fn": _prod("order_progress"),
        "desc": ("One order by its number (e.g. SO-1001) or PO: ordered, cut, sewn (good), packed and "
                 "shipped pieces, ship date and days left."),
        "args": {"order_no": ("str", 40)}},
    "downtime_reasons": {
        "area": "prod", "period": False, "fn": _prod("downtime_reasons"),
        "desc": "Production downtime minutes by reason over the last N days (default 7).",
        "args": {"days": ("int", 1, 90)}},
}


def validate(name, raw):
    """(clean args, None) or (None, reason). Strict: anything not in the
    catalogue's schema is refused, nothing is coerced into shape."""
    spec = CATALOGUE.get(name) if isinstance(name, str) else None
    if spec is None:
        return None, "unknown_tool"
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            return None, "bad_args"
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        return None, "bad_args"
    out = {}
    for k, v in raw.items():
        rule = spec["args"].get(k)
        if rule is None:
            return None, "unknown_arg"
        if v is None or v == "":
            continue
        if rule[0] == "enum":
            if not isinstance(v, str) or v not in rule[1]:
                return None, "bad_value"
        elif rule[0] == "str":
            if not isinstance(v, str) or len(v) > rule[1]:
                return None, "bad_value"
            v = v.strip()
        elif rule[0] == "int":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v) \
                    or not rule[1] <= v <= rule[2]:
                return None, "bad_value"
            v = int(v)
        out[k] = v
    return out, None


def _schema(rule):
    if rule[0] == "enum":
        return {"type": "string", "enum": list(rule[1])}
    if rule[0] == "int":
        return {"type": "integer", "minimum": rule[1], "maximum": rule[2]}
    return {"type": "string", "maxLength": rule[1]}


def specs(user):
    """OpenAI-style tool definitions for the areas this user may read."""
    s = _scope(user)
    # Only the item master's categories (admin-controlled: catalogue import / approved
    # item requests) are named here. Department / supplier text is typed on requests, so
    # it never enters the instructions; _resolve matches those server-side instead.
    hint = ""
    if s["proc"]:
        try:
            cats = [c[:40] for c in (_options().get("cat") or [])[:40]]
            hint = (" Category / department / supplier: pass the English name as stored. Known "
                    "categories (data): %s." % json.dumps(cats, ensure_ascii=False))
        except Exception:                                    # noqa: BLE001
            pass
    out = []
    for name, spec in CATALOGUE.items():
        if not s[spec["area"]]:
            continue
        desc = spec["desc"] + (hint if spec["area"] == "proc" and "category" in spec["args"] else "")
        out.append({"type": "function", "function": {
            "name": name, "description": desc[:1500],
            "parameters": {"type": "object", "additionalProperties": False,
                           "properties": {k: _schema(r) for k, r in spec["args"].items()}}}})
    return out


def chips(user):
    """Starter questions (ask.chip.* keys) this user can actually get answered."""
    s = _scope(user)
    out = []
    if s["proc"]:                    # at most 2 procurement chips, so maintenance / stock still show
        out += ((["ask.chip.spend"] if s["money"] else []) + (
            ["ask.chip.pending", "ask.chip.dept"] if s["sees_all"] else ["ask.chip.mine"]))[:2]
    if s["maint"]:
        out.append("ask.chip.maint")
    if s["wh"]:
        out.append("ask.chip.stock")
    if s["prod"]:
        out.append("gio.assist.chip.lines")
    return out[:4]


def scope_note(user):
    """One line for the system prompt: what this user's answers cover."""
    s = _scope(user)
    parts = []
    if s["proc"] and not s["sees_all"]:
        parts.append("procurement answers cover ONLY this user's own requests")
    if s["proc"] and not s["money"]:
        parts.append("money amounts are hidden for this user (counts only)")
    if not s["maint"]:
        parts.append("no maintenance data")
    if not s["wh"]:
        parts.append("no warehouse data")
    if not s["proc"]:
        parts.append("no procurement data")
    if s["prod"]:
        parts.append("production floor figures (line output and efficiency, bottlenecks, quality/DHU and "
                     "defects, machines down, operators, order progress, downtime) ARE platform data: answer "
                     "them with the production tools")
    return "; ".join(parts)


def run(name, raw_args, user, question="", lang="en", today=None):
    """Validate, scope and run one tool. Returns {"model": <JSON-able dict for
    the model>, "ui": <dict for the widget> or None, "ok": bool}."""
    args, err = validate(name, raw_args)
    if err:
        return {"ok": False, "ui": None, "model": {"error": err,
                "note": "That data request is not available. Tell the user which questions you can answer."}}
    spec = CATALOGUE[name]
    s = _scope(user)
    if not s[spec["area"]]:
        return {"ok": False, "ui": {"denied": True, "notes": ["ask.note.denied"]},
                "model": {"denied": "This user has no access to %s data." % spec["area"]}}
    period = None
    lo = hi = ""
    today = today or factory_today()
    if spec["period"]:
        period = parse_period(question) or args.get("period") or DEFAULT_PERIOD
        lo, hi = period_range(period, today)
    ctx = dict(s, user=user, lang=lang if lang in ("en", "ar", "tr") else "en",
               today=today, period=period, **{"from": lo, "to": hi})
    res = spec["fn"](args, ctx)
    if res.get("denied"):
        return {"ok": False, "ui": {"denied": True, "notes": ["ask.note.company_wide"]},
                "model": {"denied": "Supplier performance is company-wide procurement data; this "
                                    "user only sees their own requests."}}
    if res.get("refused"):
        return {"ok": False, "ui": None, "model": {"filter_problem": res["refused"]}}
    notes = []
    if spec["area"] == "proc" and not s["sees_all"]:
        notes.append("ask.note.own")
    hidden = spec["area"] == "proc" and not s["money"] and (
        name in ("spend_by", "pending_by_stage") or res.get("amounts_hidden"))
    if hidden:
        notes.append("ask.note.hidden")
    ui = {"tool": name, "cols": [c[0] for c in res["cols"]], "kinds": [c[1] for c in res["cols"]],
          "rows": res["rows"], "total": res.get("total"), "how": res["how"],
          "period": {"key": period, "from": lo, "to": hi} if period else None,
          "filters": res.get("filters") or {}, "notes": notes,
          "links": [x for x in res.get("links", []) if x.get("url")]}
    for k in ("say", "source", "asof"):          # production tools: sentence + where / when
        if res.get(k):
            ui[k] = res[k]
    model = {"tool": name, "args": args,
             "period": {"from": lo or "beginning", "to": hi or "today"} if period else "now",
             "scope": "own requests only" if "ask.note.own" in notes else "company-wide",
             "amounts": "HIDDEN for this user - give counts only and say amounts are hidden"
                        if hidden else "EGP",
             "columns": [en(c[0]) for c in res["cols"]], "rows": res["rows"],
             "total": res.get("total"), "matches": res.get("matches"), "filters": ui["filters"],
             "method": en(res["how"])}
    if res.get("source"):
        model.update({"source": en(res["source"]), "as_of": res.get("asof"),
                      "production_day": res.get("work_date"), "summary": res.get("summary"),
                      "days": res.get("period_days")})
    return {"ok": True, "ui": ui, "model": model}
