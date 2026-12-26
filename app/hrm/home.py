"""/hr home: the day told as a short story, the employee lifecycle ring, and the reader's own corner.

Everything here reads data the reader may already open elsewhere:
  * story facts are linked to the page that lists them and are only told when that link opens
    for the reader (the flow's list permissions); a department-scoped reader gets the facts inside
    the department, never the company-wide payroll / requisition figures;
  * the ring's counts are flowmap's per-case totals (unscoped readers only, like the process map);
  * bead initials (who is at a stage) are for hrm_admin_manage only, everyone else gets plain dots.
Queries: story() one round trip (+1 for an employee), beads() two (+ the inbox describe of one lead case
per stage), me() three at most.
"""
import json
import math
from collections import Counter
from datetime import timedelta

from markupsafe import Markup, escape

from app.db import get_db
from app.security import user_has_permission
from app.hrm import flowmap

# the seven lifecycle stages over the nine USoft processes, in the order a career runs
STAGES = (("attract", ("p1-1", "p1-2"), "target"), ("select", ("p1-3",), "users"), ("join", ("p1-4", "p2-1"), "rocket"),
          ("time", ("p2-2",), "clock"), ("pay", ("p2-3",), "wallet"), ("grow", ("p2-4",), "trend"),
          ("exit", ("p2-5",), "logout"))
ICON_OF = {c: icon for _, codes, icon in STAGES for c in codes}
NAMES = "hrm_admin_manage"
_PAY_BUCKET = {"draft": "draft", "in_approval": "signing", "approved": "approved", "locked": "approved",
               "disbursed": "paid", "paid": "paid"}


def cards(user):
    """[(i18n key, count, endpoint)] of the two short lists HR and payroll must not forget: what waits for a
    second person, and what still blocks the system."""
    from app.hrm.core import confirm, readiness
    out = [("hrm.home.card_confirm", confirm.waiting(user)["n"], "hrm_core.confirmations"),
           ("hrm.home.card_ready", readiness.open_count(user), "hrm_core.readiness")]
    return [c for c in out if c[1]]


def translator(lang):
    from app.hrm.analytics.services import _i18n
    d, en = _i18n(lang), _i18n("en")
    return lambda k: d.get(k) or en.get(k) or k


def plural(lang, n):
    """i18n plural suffix: Arabic counts one / two / 3-10 / 11+; English one / many; Turkish one form."""
    if n != int(n):
        return "many"
    n = int(n)
    if lang == "ar":
        return "one" if n == 1 else "two" if n == 2 else "few" if 3 <= n <= 10 else "many"
    return "one" if lang == "en" and n == 1 else "many"


def _num(n):
    return f"{int(n):,}" if n == int(n) else f"{n:,.1f}".rstrip("0").rstrip(".")


def today():
    from app.hrm.time.engine import today as t
    return t()


def _fact(T, lang, fact, n, url, phrase=None, d=""):
    """One clause of the story: the clause key with {x} = the linked figure and {d} = an optional detail."""
    text = phrase if phrase is not None else T(f"hrm.home.st.{fact}_n.{plural(lang, n)}").replace("{n}", _num(n))
    link = Markup('<a class="hl-n" href="%s" data-fact="%s" data-n="%s">%s</a>') % (url, fact, n, text)
    return {"fact": fact, "n": n, "tpl": T(f"hrm.home.st.{fact}"), "link": link, "d": d}


def _tell(T, facts):
    """Clauses two by two into sentences ("a, and b."): f["html"] of all facts, concatenated, is the paragraph."""
    for i, f in enumerate(facts):
        tpl = f.pop("tpl")
        if i % 2 == 0:
            tpl = tpl[:1].upper() + tpl[1:]          # a sentence starts here (a no-op in Arabic)
        html = escape(tpl).replace("{d}", escape(f.pop("d"))).replace("{x}", f.pop("link"))
        last = i % 2 == 1 or i == len(facts) - 1
        f["html"] = Markup(("" if i % 2 == 0 else escape(T("hrm.home.st.and"))) + html + (". " if last else ""))
    return facts


def _day(T, d):
    """today / tomorrow / on <weekday> for a date in the coming week."""
    k = (d - today()).days
    if k <= 1:
        return T("hrm.home.day.today" if k <= 0 else "hrm.home.day.tomorrow")
    return T("hrm.home.day.on").replace("{d}", T(f"hrm.home.dow.{d.weekday()}"))


def _parts(T, info):
    """The inbox describe()'s parts as one phrase ("Leave Annual 8 days"), in the reader's language."""
    w = [x for x in (T(k) if k and T(k) != k else str(t or "") for k, t in (info or {}).get("parts") or ()) if x.strip()]
    # "Leave" + "Annual leave" -> "Annual leave": a word the next part already says is dropped
    return " ".join(x for i, x in enumerate(w) if not (i + 1 < len(w) and x.casefold() in w[i + 1].casefold())).strip()


def _date(v):
    from datetime import date
    try:
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def ago(T, lang, ts, now):
    """'2 days ago' for a stored UTC timestamp (the absolute time stays in a title)."""
    from datetime import datetime
    try:
        a, b = (datetime.fromisoformat(str(x)[:19].replace("T", " ")) for x in (ts, now))
    except (TypeError, ValueError):
        return ""
    h = int((b - a).total_seconds() // 3600)
    if h < 1:
        return T("hrm.home.ago.now")
    if h < 24:
        return T(f"hrm.home.ago.h.{plural(lang, h)}").replace("{n}", str(h))
    n = h // 24
    return T(f"hrm.home.ago.d.{plural(lang, n)}").replace("{n}", str(n))


def _month(T, period):
    """'2026-11' -> 'November 2026' in the reader's language."""
    try:
        y, m = str(period)[:7].split("-")
        return f"{T(f'cal.mon.{int(m)}')} {y}"
    except (ValueError, AttributeError):
        return str(period or "")


def _can(user, code):
    return user_has_permission(user, flowmap.BY_CODE[code]["list_perms"])


def story(user, lang, tasks, unscoped, me=None):
    """[{fact, n, html}] for the opening paragraph: only facts with data, only ones the reader may open."""
    from flask import url_for
    from app.hrm.core.services import dept_scope_sql
    T = translator(lang)
    out = []
    leave = sum(1 for t in tasks if t["process_key"] == "p22_request")
    if leave:
        out.append(_fact(T, lang, "leave", leave, url_for("hrm.approvals")))
    d0 = today()
    d0s, d6s = d0.isoformat(), (d0 + timedelta(days=6)).isoformat()
    onb, ex = _can(user, "p1-4"), _can(user, "p2-5")
    reqs, pay = unscoped and _can(user, "p1-1"), unscoped and _can(user, "p2-3")
    if onb or ex or reqs or pay:
        sc, sp = dept_scope_sql(user, "e")
        conn = get_db()
        try:
            onb_q = (" FROM hrm_onb_plans p JOIN prob_employees e ON e.id = p.employee_id WHERE p.status = 'active' AND %s AND " + sc)
            joins = onb_q % "p.start_date >= ? AND p.start_date <= ?"
            late90 = onb_q % "p.day90_date IS NOT NULL AND p.day90_date < ?"
            exits = (" FROM hrm_exits x JOIN prob_employees e ON e.id = x.employee_id "
                     "WHERE x.status IN ('in_progress', 'approved') AND x.lwd >= ? AND x.lwd <= ? AND " + sc)
            name = "CASE WHEN ? = 'ar' AND e.name_ar IS NOT NULL AND e.name_ar <> '' THEN e.name_ar ELSE e.employee_name END"
            r = conn.execute(
                f"SELECT (SELECT COUNT(*){joins}) AS joiners, (SELECT MIN(p.start_date){joins}) AS j_first, "
                f"(SELECT COUNT(*){onb_q % 'p.day90_date IS NOT NULL AND p.day90_date <= ?'}) AS day90, "
                f"(SELECT {name}{late90} ORDER BY p.day90_date, p.id LIMIT 1) AS d90_name, "
                f"(SELECT p.day90_date{late90} ORDER BY p.day90_date, p.id LIMIT 1) AS d90_date, "
                f"(SELECT COUNT(*){exits}) AS exits, (SELECT x.lwd{exits} ORDER BY x.lwd, x.id LIMIT 1) AS x_lwd, "
                f"(SELECT e.joining_date{exits} ORDER BY x.lwd, x.id LIMIT 1) AS x_join, "
                "(SELECT COUNT(*) FROM hrm_requisitions WHERE status IN ('approved', 'open', 'partially_filled')) AS reqs, "
                "(SELECT period FROM hrm_pay_runs WHERE status <> 'cancelled' ORDER BY period DESC, version DESC, id DESC "
                " LIMIT 1) AS pay_period, "
                "(SELECT status FROM hrm_pay_runs WHERE status <> 'cancelled' ORDER BY period DESC, version DESC, id DESC "
                " LIMIT 1) AS pay_status",
                (d0s, d6s, *sp, d0s, d6s, *sp, d6s, *sp, lang, d0s, *sp, d0s, *sp,
                 d0s, d6s, *sp, d0s, d6s, *sp, d0s, d6s, *sp)).fetchone()
        finally:
            conn.close()
        lists = {c: url_for(flowmap.BY_CODE[c]["list_ep"]) for c in ("p1-1", "p1-4", "p2-3", "p2-5")}
        if onb and r["joiners"]:
            first = _date(r["j_first"])
            out.append(_fact(T, lang, "joiners", int(r["joiners"]), lists["p1-4"],
                             d=T("hrm.home.st.joiners_d").replace("{w}", _day(T, first)) if first else ""))
        if pay and r["pay_status"] in _PAY_BUCKET:
            f = _fact(T, lang, "pay." + _PAY_BUCKET[r["pay_status"]], r["pay_status"], lists["p2-3"],
                      phrase=T("hrm.home.st.pay_n").replace("{m}", _month(T, r["pay_period"])))
            out.append(f)
        if onb and r["day90"]:
            d, late = "", _date(r["d90_date"])
            if late and (r["d90_name"] or "").strip():
                k = (d0 - late).days
                d = escape(T("hrm.home.st.day90_d")).replace(       # <bdi>: an Arabic name inside English text
                    "{name}", Markup("<bdi>%s</bdi>") % r["d90_name"].split()[0]).replace(
                    "{k}", escape(T(f"hrm.home.st.day90_k.{plural(lang, k)}").replace("{n}", str(k))))
            out.append(_fact(T, lang, "day90", int(r["day90"]), lists["p1-4"], d=d))
        if ex and r["exits"]:
            n, lwd, since = int(r["exits"]), _date(r["x_lwd"]), _date(r["x_join"])
            d = " " + (_day(T, lwd) if n == 1 and lwd else T("hrm.home.day.week"))
            yrs = (lwd - since).days // 365 if n == 1 and lwd and since else 0
            if yrs >= 1:
                d += T(f"hrm.home.st.exits_d.{plural(lang, yrs)}").replace("{n}", str(yrs))
            out.append(_fact(T, lang, "exits", n, lists["p2-5"], d=d))
        if reqs and r["reqs"]:
            out.append(_fact(T, lang, "reqs", int(r["reqs"]), lists["p1-1"]))
    if me:                                  # the reader's own corner, told the same way
        if me.get("leave") and me["leave"]["remaining"] > 0:
            out.append(_fact(T, lang, "my_leave", me["leave"]["remaining"], me["leave"]["url"]))
        if me.get("slip"):
            out.append(_fact(T, lang, "my_slip", me["slip"]["period"], me["slip"]["url"],
                             phrase=T("hrm.home.st.my_slip_n").replace("{m}", _month(T, me["slip"]["period"]))))
        if me.get("open"):
            out.append(_fact(T, lang, "my_reqs", me["open"], me["open_url"]))
    return _tell(T, out)


def greeting(user, lang):
    from app.timefmt import now_local
    T = translator(lang)
    h = now_local().hour
    part = "morning" if h < 12 else "afternoon" if h < 17 else "evening"
    first = ((user.get("full_name") or "").strip().split() or [user.get("username") or ""])[0]
    d = today()
    return {"greet": T(f"hrm.home.greet.{part}").replace("{name}", first), "greet_key": f"hrm.home.greet.{part}",
            "date": f"{T(f'cal.dow.{d.weekday()}')} {d.day} {T(f'cal.mon.{d.month}')}"}


# ---- the processes the ring does not draw ---------------------------------------------------------
# process key -> (its list page, who may open that page)
OTHER = {
    "trv_travel": ("hrm_trv.travel", ("hrm_travel_view", "hrm_travel_manage")),
    "p7a_appraisal": ("hrm_perf.appraisals", ("hrm_perf_view",)),
    "p7a_training": ("hrm_learn.requests_list", ("hrm_learn_view",)),
    "p23a_advance": ("hrm_pay.advances", ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")),
    "pf_comp_cycle": ("hrm_comp.cycles", ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve")),
    "pf_exp_claim": ("hrm_expenses.queue", ("hrm_exp_view", "hrm_exp_manage", "hrm_exp_approve")),
    "p8_er_case": ("hrm_er.cases", ("hrm_er_view", "hrm_er_manage", "hrm_er_approve")),
    "p8_er_appeal": ("hrm_er.cases", ("hrm_er_view", "hrm_er_manage", "hrm_er_approve")),
    "p9_campaign": ("hrm_engage.campaigns", ("hrm_engage_view",)),
    "p9_policy": ("hrm_engage.policies_admin", ("hrm_engage_view",)),
}


def other_keys(user):
    """The HR processes outside the nine mapped ones whose list this user may open."""
    return [k for k, (_, perms) in OTHER.items() if user_has_permission(user, perms)]


def other_open(user, n=None):
    """[(process key, open cases, list endpoint)] of other_keys(). `n` = flowmap.step_counts() that covers them.
    Counts are company-wide: call it for unscoped users only."""
    keys = other_keys(user)
    n = flowmap.step_counts(keys) if n is None else n
    return [(k, n[k, None][0], OTHER[k][0]) for k in keys if n.get((k, None))]


# ---- the ring -------------------------------------------------------------------------------------
R_OUT, R_IN, R_THREAD = 282, 194, 214


def _pt(r, deg):
    a = math.radians(deg)
    return round(300 + r * math.cos(a), 1), round(300 + r * math.sin(a), 1)


def _who_of(cell):
    if cell["kind"] == "group":
        seen, out = set(), []
        for m in cell["members"]:
            for w in m["who"]:
                if w["en"] not in seen:
                    seen.add(w["en"])
                    out.append(w)
        return out
    return cell.get("who") or []


def ring(user, lanes, tasks, counted, rtl, pick=None):
    """The seven stages with counts, who acts now and the arc geometry (counter-clockwise from the top
    when the page reads right to left, clockwise otherwise). -> (stages, selected index, thread)."""
    procs = {p["flow"]["code"]: p for ln in lanes for p in ln["procs"]}
    mine = Counter(t["process_key"] for t in tasks)
    s = -1 if rtl else 1
    seg, gap = 360 / len(STAGES), 1.2
    out = []
    for i, (key, codes, icon) in enumerate(STAGES):
        ps = [procs[c] for c in codes if c in procs]
        st = {"key": key, "i": i, "icon": icon, "procs": ps, "codes": codes,
              "mine": sum(mine[flowmap.BY_CODE[c]["keys"][0]] for c in codes),
              "open": None, "late": None, "who": [], "who_n": 0}
        if counted and ps:
            st["open"] = sum(p["totals"]["cases"] for p in ps)
            st["late"] = sum(p["totals"]["late"] for p in ps)
            best = None
            for p in ps:
                for c in p["cells"]:
                    if c["kind"] != "page" and c.get("cases") and not c.get("you") and (best is None or c["cases"] > best["cases"]):
                        best = c
            if best:
                st["who"], st["who_n"] = _who_of(best), best["cases"]
        a0, a1, am = -90 + s * (i * seg + gap / 2), -90 + s * ((i + 1) * seg - gap / 2), -90 + s * (i + .5) * seg
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = _pt(R_OUT, a0), _pt(R_OUT, a1), _pt(R_IN, a1), _pt(R_IN, a0)
        sw = 1 if s > 0 else 0
        st["d"] = f"M{x0} {y0} A{R_OUT} {R_OUT} 0 0 {sw} {x1} {y1} L{x2} {y2} A{R_IN} {R_IN} 0 0 {1 - sw} {x3} {y3}Z"
        st["label"], st["badge"], st["am"] = _pt(256, am), _pt(R_OUT + 10, am - s * seg * .3), am
        out.append(st)
    live = [st for st in out if st["procs"]]
    sel = next((st["i"] for st in live if st["key"] == pick), None)
    if sel is None and live:
        top = max(live, key=lambda st: (st["mine"], st["late"] or 0, -st["i"]))
        sel = top["i"]
    s0, s1 = _pt(R_THREAD, -90 + s * 2.5), _pt(R_THREAD, -90 - s * 4.5)
    thread = {"d": f"M{s0[0]} {s0[1]} A{R_THREAD} {R_THREAD} 0 1 {1 if s > 0 else 0} {s1[0]} {s1[1]}",
              "knot": _pt(R_THREAD, -90 + s * .5), "start": _pt(R_OUT + 20, -90)}
    return out, sel, thread


def beads(stages, names, rtl, user=None, lang="en", now=None, mine_ids=frozenset()):
    """Up to three people threaded on each counted arc: initials for hrm_admin_manage, plain dots otherwise.
    Two queries (oldest-due open tasks, then the names), only when names are allowed; the oldest-due case of
    each stage is then told in the ring's centre (lead())."""
    initials, leads = {}, {}
    if names:
        keys = [flowmap.BY_CODE[c]["keys"][0] for st in stages if st["open"] for c in st["codes"]]
        if keys:
            conn = get_db()
            try:
                rows = conn.execute(
                    "SELECT t.id, t.instance_id, t.step_key, t.due_at, i.process_key, i.subject_type, i.subject_id, "
                    "i.context_json FROM hrm_wf_tasks t "
                    "JOIN hrm_wf_instances i ON i.id = t.instance_id WHERE t.status = 'open' AND i.status = 'open' "
                    "AND i.process_key IN (%s) ORDER BY CASE WHEN t.due_at IS NULL THEN 1 ELSE 0 END, t.due_at, t.id "
                    "LIMIT 300" % ",".join("?" * len(keys)), tuple(keys)).fetchall()
                per = {}
                for r in rows:
                    leads.setdefault(r["process_key"], dict(r))
                    try:
                        ctx = json.loads(r["context_json"] or "{}")
                    except ValueError:
                        ctx = {}
                    emp = r["subject_id"] if r["subject_type"] == "employee" else ctx.get("employee_id")
                    if emp and emp not in per.setdefault(r["process_key"], []):
                        per[r["process_key"]].append(emp)
                ids = sorted({e for v in per.values() for e in v[:3] if isinstance(e, int)})
                nm = {}
                if ids:
                    nm = {r["id"]: (r["employee_name"] or "").strip() for r in conn.execute(
                        "SELECT id, employee_name FROM prob_employees WHERE id IN (%s)" % ",".join("?" * len(ids)),
                        tuple(ids)).fetchall()}
                for st in stages:
                    got = []
                    for c in st["codes"]:
                        for e in per.get(flowmap.BY_CODE[c]["keys"][0], ()):
                            if nm.get(e) and nm[e][0] not in got and len(got) < 3:
                                got.append(nm[e][0])
                    initials[st["key"]] = got
            finally:
                conn.close()
    if leads and user is not None:
        lead(stages, leads, user, lang, now, mine_ids)
    s = -1 if rtl else 1
    for st in stages:
        st["beads"] = []
        if not st["open"]:
            continue
        marks = initials.get(st["key"]) or [""] * min(3, st["open"])
        items = marks + (["+%d" % (st["open"] - len(marks))] if st["open"] > len(marks) else [])
        k = len(items)
        st["beads"] = [{"t": t, "more": t.startswith("+"), "xy": _pt(R_THREAD, st["am"] + s * (j - (k - 1) / 2) * 7.4)}
                       for j, t in enumerate(items)]
    return stages


def lead(stages, leads, user, lang, now, mine_ids):
    """st["lead"] = the stage's oldest-due open case as a sentence: who it is about, what it is, where it
    waits (your signature, or the step) and how late. The inbox's own describe() reads the what."""
    from app.hrm.core.inbox import describe
    T, en = translator(lang), flowmap._en()
    picks = {}
    for st in stages:
        rows = [leads[k] for k in (flowmap.BY_CODE[c]["keys"][0] for c in st["codes"]) if k in leads]
        if rows:
            picks[st["key"]] = min(rows, key=lambda r: (r["due_at"] is None, r["due_at"] or "", r["id"]))
    if not picks:
        return
    describe(user, list(picks.values()), lang)
    for st in stages:
        r = picks.get(st["key"])
        if not r:
            continue
        info = r.get("info") or {}
        what = _parts(T, info) or T("hrm.proc." + r["process_key"])
        if r["id"] in mine_ids:
            where = T("hrm.home.core.you")
        else:
            sk = flowmap.step_name_key(r["process_key"], r["step_key"], en)
            where = T("hrm.home.core.at").replace("{s}", T(sk) if sk else r["step_key"].replace("_", " "))
        late = ""
        if r["due_at"] and now and str(r["due_at"]) < str(now):
            k = max(1, (_date(now) - _date(r["due_at"])).days) if _date(now) and _date(r["due_at"]) else 1
            late = T(f"hrm.home.core.late.{plural(lang, k)}").replace("{n}", str(k))
        name = ((info.get("emp") or {}).get("name") or "").strip()
        st["lead"] = {"name": name, "init": name[:1], "text": f"{what}{T('hrm.home.core.sep')}{where}{late}."}


DESK_CODES = {"people": ("p2-1", "p2-4", "p2-5"), "time": ("p2-2",), "payroll": ("p2-3",),
              "hiring": ("p1-1", "p1-2", "p1-3", "p1-4")}


def desk_open(lanes):
    """{desk key: open cases} for the desks that run a process, from the same per-case totals as the ring."""
    tot = {p["flow"]["code"]: p["totals"] for ln in lanes for p in ln["procs"] if p["totals"]}
    return {k: sum(tot[c]["cases"] for c in codes if c in tot) for k, codes in DESK_CODES.items()
            if any(c in tot for c in codes)}


# ---- the reader's own corner ----------------------------------------------------------------------
def me(user):
    """Leave balance (annual, this year), last payslip and own open requests; None without a linked employee."""
    from flask import url_for, current_app
    from app.hrm import workflow as wf
    from app.hrm.time import requests as R, ledger as L
    if not user_has_permission(user, "hrm_self"):
        return None
    paths = {r.rule for r in current_app.url_map.iter_rules()}
    emp = R.my_employee(user)          # HR-verified link, the rule /hr/me/leave uses
    out = {"emp": emp, "leave": None, "slip": None, "open": 0, "since": None,
           "open_url": "/hr/me/requests" if "/hr/me/requests" in paths else url_for("hrm.approvals"),
           "can_request": bool(emp)}
    conn = get_db()
    try:
        if emp:
            y = today().year
            s = L.year_summary(conn, emp["id"], "annual", y)
            if s["entries"]:
                out["leave"] = {"remaining": float(s["remaining"]), "entitled": float(s["entitled"]),
                                "url": url_for("hrm_time.me_leave")}
            out["since"] = (emp.get("joining_date") or "")[:10] or None
        pe = wf._employee_of_user(conn, user["id"])          # the rule /hr/me/payslips uses
        if pe:
            r = conn.execute("SELECT period, issued_at, net FROM hrm_payslips WHERE employee_id = ? "
                             "ORDER BY period DESC, id DESC LIMIT 1", (pe,)).fetchone()
            if r:
                try:
                    net = f"{float(r['net']):,.2f}" if r["net"] not in (None, "") else None
                except (TypeError, ValueError):
                    net = None
                out["slip"] = {"period": r["period"], "issued_at": r["issued_at"], "net_fmt": net,
                               "url": url_for("hrm_pay.my_payslips")}
        out["open"] = int(conn.execute("SELECT COUNT(*) AS c FROM hrm_wf_instances WHERE requester_user_id = ? "
                                       "AND status = 'open'", (user["id"],)).fetchone()["c"] or 0)
    finally:
        conn.close()
    return out


def journey(me_row):
    """The employee's own path on the seven stages: done / here / ahead, from the joining date."""
    since = (me_row or {}).get("since")
    past90 = None
    if since:
        try:
            from datetime import date
            past90 = (today() - date.fromisoformat(since)).days > 90
        except ValueError:
            since = None
    out = []
    for i, (key, _, _) in enumerate(STAGES):
        if i < 2:
            state = "done" if since else ""
        elif i == 2:
            state = "done" if past90 else "here" if since else ""
        elif i in (3, 4):
            state = "here"
        else:
            state = ""
        out.append({"key": key, "state": state})
    return out


def my_requests(user, en, lang="en"):
    """The reader's own open requests (newest 5): what it is (the inbox's describe(): "Annual leave 3 days"),
    then "Now at <step> · waiting for <who>" per open task."""
    from app.hrm.core.inbox import describe
    from app.hrm.processes import PROCESSES
    from app.hrm.admin.services import who, record_url
    conn = get_db()
    try:
        mine = [dict(r) for r in conn.execute(
            "SELECT id, process_key, current_step, created_at, subject_type, subject_id, context_json "
            "FROM hrm_wf_instances WHERE requester_user_id = ? AND status = 'open' ORDER BY created_at DESC, id DESC LIMIT 5",
            (user["id"],)).fetchall()]
        open_steps = {}           # instance id -> its open step keys (two when a parallel group is open)
        if mine:
            for r in conn.execute("SELECT instance_id, step_key FROM hrm_wf_tasks WHERE status = 'open' AND instance_id IN "
                                  "(%s) ORDER BY id" % ",".join("?" * len(mine)), tuple(m["id"] for m in mine)).fetchall():
                if r["step_key"] not in open_steps.setdefault(r["instance_id"], []):
                    open_steps[r["instance_id"]].append(r["step_key"])
    finally:
        conn.close()
    from app.routes.hrm import _HRE_TITLES
    T = translator(lang)
    try:
        told = describe(user, [dict(m, instance_id=m["id"], step_key=m["current_step"]) for m in mine], lang)
    except Exception:           # a request that cannot be described keeps its process title
        told = [{} for _ in mine]
    for m, d in zip(mine, told):
        m["what"] = _parts(T, d.get("info"))
    for m in mine:
        pk = m["process_key"]
        m["title"] = PROCESSES.get(pk, {}).get("title", pk)
        m["title_key"] = next((k for k in ("hrm.proc." + pk, "hrm.wf.proc." + pk, _HRE_TITLES.get(pk)) if k and k in en), "")
        m["step_key"] = flowmap.current_step_key(pk, m["current_step"], en)
        defs = {s["key"]: s for s in PROCESSES.get(pk, {}).get("steps", ())}
        m["at"] = [{"key": flowmap.step_name_key(pk, sk, en), "en": sk.replace("_", " ").capitalize(),
                    "who": who(defs[sk]["assignee"]) if sk in defs else []} for sk in open_steps.get(m["id"], ())]
        m["url"] = record_url(m)[0]
    return mine
