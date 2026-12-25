"""HR lane I — standard HR reports, workforce analytics and the executive summary.

ONE set of report functions feeds /hr/reports (table + Excel), /hr/analytics (trends) and
/hr/exec (KPIs), so a number reads the same everywhere. Each report returns
  {"columns": [(key, i18n, English, kind)], "rows": [dict], "kpis": [(i18n, English, value, kind)],
   "chart": {"labels", "vals", "label"} | None, "note": (i18n, English) | None, "missing": bool}
kind: text / int / dec / pct / money / date. Money and rates are Decimal, never float.

Scope: the employees a user may report on are those in users.scope_department (as on the
employee files, app.hrm.core.services.dept_scope_sql), optionally narrowed by a department
filter. Payroll figures need hrm_pay_amounts_view as well. Employee-relations counts are
anonymous: no names; a count below hrm_settings an.min_cell is hidden, with complementary
suppression (suppress()) so a total shown beside it never gives it away by subtraction.

Modules built by other lanes (training, employee relations, safety) are read through
PROVIDERS[report_key](ctx) when their lane registers one; until then a best-effort reader
probes the planned table (plan 5.3) and the page says plainly when the module is not there.
"""
from datetime import date, timedelta
from functools import lru_cache
from decimal import Decimal

from app.db import get_db
from app.hrm import contracts as C
from app.hrm.core import services as S
from app.security import user_has_permission

VIEW = "hrm_analytics_view"
AMOUNTS = "hrm_pay_amounts_view"
D0 = Decimal("0")
PCT = Decimal("0.1")
PROVIDERS = {}           # report key -> fn(ctx) returning the report dict (owning lanes register)
FINAL_RUNS = ("approved", "locked", "disbursed", "paid")
OT_CODES = ("OVERTIME", "OT_DAY", "OT_NIGHT", "OT_REST")      # payroll_engine.calculator.OVERTIME_CODES


def today():
    return S.today()


@lru_cache(maxsize=4)
def _i18n(lang):
    from app.approvals.guide import _dict
    return _dict(lang if lang in ("en", "ar", "tr") else "en")


def tr(lang, key):
    """Server-side label (exports, chart axes): the language, then English, then the key."""
    return _i18n(lang).get(key) or _i18n("en").get(key) or key


def pct(n, d):
    n, d = Decimal(n or 0), Decimal(d or 0)
    return (n * 100 / d).quantize(PCT) if d else None


def money(v):
    return Decimal(str(v or "0")).quantize(Decimal("0.01"))


def suppress(counts, m):
    """Small-group rule with complementary suppression: a count under m is hidden (None), and while the
    hidden counts add up to less than m (so a published total would give them away by subtraction)
    the next-smallest shown count is hidden too. Zero is never hidden (it identifies nobody)."""
    out = [c if (c == 0 or c >= m) else None for c in counts]
    hidden = sum(c for c, o in zip(counts, out) if o is None)
    while 0 < hidden < m:
        rest = [(c, i) for i, (c, o) in enumerate(zip(counts, out)) if o is not None and c > 0]
        if not rest:
            break
        c, i = min(rest)
        out[i], hidden = None, hidden + c
    return out


def cday(v):
    """The Cairo calendar day of a stored value: a UTC timestamp is converted, a plain date stays as it is."""
    from app.timefmt import local
    return local(v, 10, clt=False) if v else ""


class _Tables:
    """`"t" in ctx.tables`: does the table exist (probed once, works on SQLite and PostgreSQL)."""

    def __init__(self, conn):
        self.conn, self.seen = conn, {}

    def __contains__(self, t):
        if t not in self.seen:
            from app.hrm.schema import _columns
            self.seen[t] = _columns(self.conn, t) is not None
        return self.seen[t]


def _cols(conn, table):
    from app.hrm.schema import _columns
    return _columns(conn, table) or set()


# ---- context -----------------------------------------------------------------------------------
class Ctx:
    """Everything a report needs: the open conn, who asks, the filters, the employees in scope."""

    def __init__(self, conn, user, f):
        self.conn, self.user = conn, user
        self.lang = (user or {}).get("lang_pref") or "en"
        t = today()
        self.d_to = _day(f.get("to")) or t
        self.d_from = _day(f.get("from")) or date(self.d_to.year, 1, 1)
        if self.d_from > self.d_to:
            self.d_from, self.d_to = self.d_to, self.d_from
        self.dept = S.to_int(f.get("dept"))
        self.amounts = user_has_permission(user, AMOUNTS)
        self.min_cell = S.to_int(S.setting("an.min_cell", "3")) or 3
        self.tables = _Tables(conn)
        sql, args = S.dept_scope_sql(user, "e")
        if self.dept:
            sql, args = sql + " AND e.dept_id=?", args + [self.dept]
        self.emps = [dict(r) for r in conn.execute(
            "SELECT e.id, e.employee_code, e.employee_name, e.name_ar, e.dept_id, e.job_id, e.department, e.gender, "
            "e.birth_date, e.hire_date, e.joining_date, e.exit_date, e.employment_status, e.active, e.disabled, "
            "e.manager_employee_id, d.name_en AS d_en, d.name_ar AS d_ar, d.name_tr AS d_tr "
            "FROM prob_employees e LEFT JOIN hrm_departments d ON d.id=e.dept_id "
            f"WHERE COALESCE(e.is_deleted,0)=0 AND {sql}", args).fetchall()]
        for e in self.emps:
            e["dept_label"] = S.label(e, "d", self.lang) or (e["department"] or "").strip() or "—"
            e["name"] = e["name_ar"] if self.lang == "ar" and e.get("name_ar") else e["employee_name"]
        self.by_id = {e["id"]: e for e in self.emps}

    @property
    def f_from(self):
        return self.d_from.isoformat()

    @property
    def f_to(self):
        return self.d_to.isoformat()

    def periods(self):
        return self.f_from[:7], self.f_to[:7]

    def dept_of(self, emp_id):
        e = self.by_id.get(emp_id)
        return e["dept_label"] if e else None

    def hide(self, n):
        """Anonymity: a count under the minimum group size is never shown."""
        return n if (n == 0 or n >= self.min_cell) else None


def _day(v):
    try:
        return date.fromisoformat(str(v or "").strip()[:10]) if v else None
    except ValueError:
        return None


def hire(e):
    return (e.get("hire_date") or e.get("joining_date") or "")[:10] or None


def active_on(e, d):
    """On the books on Cairo day d (ISO text): hired by then and not yet past the last working day."""
    st = e.get("employment_status")
    if st == "draft":
        return False
    h = hire(e)
    if h and h > d:
        return False
    x = (e.get("exit_date") or "")[:10]
    if x:
        return x >= d
    return st != "exited" and (st == "active" or e.get("active") in (None, 1))


def _exit_kinds(ctx):
    if "hrm_exits" not in ctx.tables:
        return {}
    return {r["employee_id"]: r["kind"] for r in ctx.conn.execute(
        "SELECT employee_id, kind FROM hrm_exits WHERE status<>'cancelled' ORDER BY id").fetchall()}


def _by_dept(items):
    out = {}
    for d in items:
        out[d] = out.get(d, 0) + 1
    return out


def _col(key, i18n, en, kind="text"):
    return (key, "hrm.an.c." + i18n, en, kind)


def _empty(columns, note=None, missing=False):
    return {"columns": columns, "rows": [], "kpis": [], "chart": None, "note": note, "missing": missing}


# ---- the standard reports ------------------------------------------------------------------------
def _disability_kpis(ctx, on, total):
    """The company count for the legal quota: only for sensitive-data holders, never per department (a small
    department would give the person away). The target shows once Legal's figure is in the settings."""
    if ctx.dept or not user_has_permission(ctx.user, "hrm_sensitive_view"):
        return []
    n = sum(1 for e in ctx.emps if e.get("disabled") and active_on(e, on))
    q = ctx.conn.execute("SELECT value FROM hrm_settings WHERE key='disability_quota_pct'").fetchone()
    out = [("hrm.an.k.disabled", "With a registered disability", n, "int")]
    if q and q["value"] and total:
        from decimal import Decimal, ROUND_CEILING
        need = (Decimal(q["value"]) * total / 100).to_integral_value(ROUND_CEILING)
        out.append(("hrm.an.k.disabled_need", "Needed for the legal quota", int(need), "int"))
    return out


def r_headcount(ctx):
    d = ctx.f_to
    rows = {}
    for e in ctx.emps:
        r = rows.setdefault(e["dept_label"], {"dept": e["dept_label"], "headcount": 0, "male": 0, "female": 0,
                                              "unknown": 0, "joined": 0, "left": 0})
        if active_on(e, d):
            r["headcount"] += 1
            r[{"m": "male", "f": "female"}.get(e.get("gender"), "unknown")] += 1
        if e.get("employment_status") != "draft" and hire(e) and ctx.f_from <= hire(e) <= d:
            r["joined"] += 1
        x = (e.get("exit_date") or "")[:10]
        if x and ctx.f_from <= x <= d:
            r["left"] += 1
    out = sorted(rows.values(), key=lambda r: (-r["headcount"], r["dept"]))
    tot = sum(r["headcount"] for r in out)
    return {"columns": [_col("dept", "dept", "Department"), _col("headcount", "headcount", "Headcount", "int"),
                        _col("male", "male", "Male", "int"), _col("female", "female", "Female", "int"),
                        _col("unknown", "unknown", "Not recorded", "int"), _col("joined", "joined", "Joined", "int"),
                        _col("left", "left", "Left", "int")],
            "rows": out,
            "kpis": [("hrm.an.k.headcount", "Headcount", tot, "int"),
                     ("hrm.an.k.joined", "Joined", sum(r["joined"] for r in out), "int"),
                     ("hrm.an.k.left", "Left", sum(r["left"] for r in out), "int")] + _disability_kpis(ctx, d, tot),
            "chart": {"labels": [r["dept"] for r in out[:30]], "vals": [r["headcount"] for r in out[:30]],
                      "label": ("hrm.an.c.headcount", "Headcount")}, "note": None, "missing": False}


def r_joiners_leavers(ctx):
    # the exit type is lane A's exit record: only for those who may open exit files
    kinds = _exit_kinds(ctx) if user_has_permission(ctx.user, "hrm_exit_view") else {}
    rows = []
    for e in ctx.emps:
        h, x = hire(e), (e.get("exit_date") or "")[:10]
        if h and e.get("employment_status") != "draft" and ctx.f_from <= h <= ctx.f_to:
            rows.append({"code": e["employee_code"], "name": e["name"], "dept": e["dept_label"], "movement": "joined",
                         "date": h, "exit_kind": ""})
        if x and ctx.f_from <= x <= ctx.f_to:
            rows.append({"code": e["employee_code"], "name": e["name"], "dept": e["dept_label"], "movement": "left",
                         "date": x, "exit_kind": kinds.get(e["id"], "")})
    rows.sort(key=lambda r: (r["date"], r["code"]))
    j = sum(r["movement"] == "joined" for r in rows)
    return {"columns": [_col("code", "code", "Code"), _col("name", "name", "Name"), _col("dept", "dept", "Department"),
                        _col("movement", "movement", "Movement", "movement"), _col("date", "date", "Date", "date"),
                        _col("exit_kind", "exit_kind", "Exit type", "exit_kind")],
            "rows": rows,
            "kpis": [("hrm.an.k.joined", "Joined", j, "int"), ("hrm.an.k.left", "Left", len(rows) - j, "int"),
                     ("hrm.an.k.net", "Net change", 2 * j - len(rows), "int")], "chart": None, "note": None,
            "missing": False}


def turnover_rows(ctx, d_from, d_to):
    kinds = _exit_kinds(ctx)
    rows = {}
    for e in ctx.emps:
        r = rows.setdefault(e["dept_label"], {"dept": e["dept_label"], "start": 0, "end": 0, "leavers": 0,
                                              "voluntary": 0})
        r["start"] += active_on(e, d_from)
        r["end"] += active_on(e, d_to)
        x = (e.get("exit_date") or "")[:10]
        if x and d_from <= x <= d_to:
            r["leavers"] += 1
            r["voluntary"] += kinds.get(e["id"]) == "resignation"
    for r in rows.values():
        r["average"] = (Decimal(r["start"] + r["end"]) / 2).quantize(PCT)
        r["rate"] = pct(r["leavers"], r["average"])
        r["vol_rate"] = pct(r["voluntary"], r["average"])
    return sorted(rows.values(), key=lambda r: r["dept"])


def r_turnover(ctx):
    rows = turnover_rows(ctx, ctx.f_from, ctx.f_to)
    avg = sum((r["average"] for r in rows), D0)
    lv = sum(r["leavers"] for r in rows)
    vol = sum(r["voluntary"] for r in rows)
    return {"columns": [_col("dept", "dept", "Department"), _col("start", "hc_start", "Headcount at start", "int"),
                        _col("end", "hc_end", "Headcount at end", "int"), _col("average", "hc_avg", "Average", "dec"),
                        _col("leavers", "leavers", "Leavers", "int"), _col("voluntary", "voluntary", "Resignations", "int"),
                        _col("rate", "turnover", "Turnover %", "pct"), _col("vol_rate", "vol_turnover", "Voluntary %", "pct")],
            "rows": rows,
            "kpis": [("hrm.an.k.turnover", "Turnover", pct(lv, avg), "pct"),
                     ("hrm.an.k.voluntary", "Voluntary turnover", pct(vol, avg), "pct"),
                     ("hrm.an.k.left", "Left", lv, "int")],
            "chart": {"labels": [r["dept"] for r in rows], "vals": [float(r["rate"] or 0) for r in rows],
                      "label": ("hrm.an.c.turnover", "Turnover %")},
            "note": ("hrm.an.note.turnover", "Turnover = leavers ÷ average of the headcount at the start and the end."),
            "missing": False}


def absence_by(ctx, key="dept"):
    """{dept or period: [worked, absent, unpaid]} from closed attendance months (lane B totals)."""
    if "hrm_att_month_totals" not in ctx.tables:
        return None
    p0, p1 = ctx.periods()
    out = {}
    for r in ctx.conn.execute("SELECT employee_id, period, worked_days, absent_days, unpaid_leave_days FROM "
                              "hrm_att_month_totals WHERE period>=? AND period<=?", (p0, p1)).fetchall():
        if r["employee_id"] not in ctx.by_id:
            continue
        k = ctx.dept_of(r["employee_id"]) if key == "dept" else r["period"]
        a = out.setdefault(k, [D0, D0, D0])
        for i, c in enumerate(("worked_days", "absent_days", "unpaid_leave_days")):
            a[i] += Decimal(r[c] or "0")
    return out


def r_absence(ctx):
    cols = [_col("dept", "dept", "Department"), _col("worked", "worked_days", "Days worked", "dec"),
            _col("absent", "absent_days", "Days absent", "dec"), _col("unpaid", "unpaid_days", "Unpaid leave days", "dec"),
            _col("rate", "absence_rate", "Absence %", "pct")]
    data = absence_by(ctx)
    if data is None:
        return _empty(cols, ("hrm.an.note.no_time", "Attendance totals are not available yet."), True)
    rows = [{"dept": k, "worked": v[0], "absent": v[1], "unpaid": v[2], "rate": pct(v[1], v[0] + v[1])}
            for k, v in sorted(data.items())]
    w = sum((r["worked"] for r in rows), D0)
    a = sum((r["absent"] for r in rows), D0)
    return {"columns": cols, "rows": rows,
            "kpis": [("hrm.an.k.absence", "Absence rate", pct(a, w + a), "pct"),
                     ("hrm.an.k.absent_days", "Days absent", a, "dec")],
            "chart": {"labels": [r["dept"] for r in rows], "vals": [float(r["rate"] or 0) for r in rows],
                      "label": ("hrm.an.c.absence_rate", "Absence %")},
            "note": ("hrm.an.note.absence", "From closed attendance months only: absence ÷ (worked + absent) days."),
            "missing": False}


def final_runs(ctx):
    """{period: run_id} — the latest approved-or-later payroll run per month in range."""
    if "hrm_pay_runs" not in ctx.tables:
        return {}
    p0, p1 = ctx.periods()
    out = {}
    for r in ctx.conn.execute("SELECT id, period, version FROM hrm_pay_runs WHERE period>=? AND period<=? AND status IN "
                              "(%s) ORDER BY period, version, id" % ",".join("?" * len(FINAL_RUNS)),
                              (p0, p1) + FINAL_RUNS).fetchall():
        out[r["period"]] = r["id"]
    return out


def ot_cost_by(ctx, key="dept"):
    runs = final_runs(ctx)
    out = {}
    if not runs:
        return out
    ph = ",".join("?" * len(runs))
    for r in ctx.conn.execute(f"SELECT l.employee_id, l.amount, r.period FROM hrm_pay_lines l JOIN hrm_pay_runs r "
                              f"ON r.id=l.run_id WHERE l.run_id IN ({ph}) AND l.code IN ({','.join('?' * len(OT_CODES))})",
                              tuple(runs.values()) + OT_CODES).fetchall():
        if r["employee_id"] in ctx.by_id:
            k = ctx.dept_of(r["employee_id"]) if key == "dept" else r["period"]
            out[k] = out.get(k, D0) + money(r["amount"])
    return out


def ot_hours_by(ctx, key="dept"):
    if "hrm_overtime" not in ctx.tables:
        return None
    out = {}
    for r in ctx.conn.execute("SELECT employee_id, work_date, minutes FROM hrm_overtime WHERE status='approved' "
                              "AND work_date>=? AND work_date<=?", (ctx.f_from, ctx.f_to)).fetchall():
        if r["employee_id"] in ctx.by_id:
            k = ctx.dept_of(r["employee_id"]) if key == "dept" else r["work_date"][:7]
            out[k] = out.get(k, 0) + int(r["minutes"] or 0)
    return {k: (Decimal(v) / 60).quantize(PCT) for k, v in out.items()}


def r_overtime(ctx):
    cols = [_col("dept", "dept", "Department"), _col("hours", "ot_hours", "Approved overtime hours", "dec")]
    hours = ot_hours_by(ctx)
    if hours is None:
        return _empty(cols, ("hrm.an.note.no_time", "Attendance totals are not available yet."), True)
    cost = ot_cost_by(ctx) if ctx.amounts else {}
    if ctx.amounts:
        cols.append(_col("cost", "ot_cost", "Overtime cost (payroll)", "money"))
    keys = sorted(set(hours) | set(cost))
    rows = [dict({"dept": k, "hours": hours.get(k, D0)}, **({"cost": cost.get(k, money(0))} if ctx.amounts else {}))
            for k in keys]
    kp = [("hrm.an.k.ot_hours", "Overtime hours", sum((r["hours"] for r in rows), D0), "dec")]
    if ctx.amounts:
        kp.append(("hrm.an.k.ot_cost", "Overtime cost", sum((r["cost"] for r in rows), money(0)), "money"))
    return {"columns": cols, "rows": rows, "kpis": kp,
            "chart": {"labels": keys, "vals": [float(r["hours"]) for r in rows], "label": ("hrm.an.c.ot_hours", "Hours")},
            "note": ("hrm.an.note.ot", "Hours are approved overtime; cost comes from approved payroll runs.")
            if ctx.amounts else ("hrm.an.note.ot_hidden", "Overtime cost needs permission to see payroll amounts."),
            "missing": False}


def _leave_day_rates(ctx):
    """{employee_id: one leave day in money on the 'to' date} by the exit settlement's rule (salary / divisor), one
    query for everybody; None while Finance and Legal have not confirmed that rule."""
    from app.hrm.payroll_engine.settlement import rules
    r = rules(ctx.f_to)
    if not r["in_force"] or r["divisor"] is None or r["rate_base"] is None:
        return None
    pay = {}
    for x in ctx.conn.execute("SELECT employee_id, component, amount FROM hrm_salaries WHERE valid_from<=? AND "
                              "(valid_to IS NULL OR valid_to>=?) ORDER BY valid_from, id", (ctx.f_to, ctx.f_to)).fetchall():
        if (x["component"] == "basic") if r["rate_base"] == "basic" else (x["component"] != "insurance_wage"):
            pay.setdefault(x["employee_id"], {})[x["component"]] = Decimal(x["amount"])
    return {e: sum(c.values(), D0) / r["divisor"] for e, c in pay.items()}


def r_leave_balances(ctx):
    cols = [_col("code", "code", "Code"), _col("name", "name", "Name"), _col("dept", "dept", "Department"),
            _col("type", "leave_type", "Leave type"), _col("accrued", "accrued", "Accrued", "dec"),
            _col("taken", "taken", "Taken", "dec"), _col("balance", "balance", "Balance", "dec")]
    rates = _leave_day_rates(ctx) if ctx.amounts else None
    if rates is not None:
        cols.append(_col("value", "leave_value", "Annual leave value", "money"))
    if "hrm_leave_ledger" not in ctx.tables:
        return _empty(cols, ("hrm.an.note.no_time", "Attendance totals are not available yet."), True)
    names = {}
    if "hrm_leave_types" in ctx.tables:
        for r in ctx.conn.execute("SELECT code, name_en, name_ar, name_tr FROM hrm_leave_types").fetchall():
            names[r["code"]] = r[f"name_{ctx.lang}"] or r["name_en"]
    from app.hrm.time.ledger import REVERSE
    acc = {}
    for r in ctx.conn.execute("SELECT employee_id, leave_type, entry_kind, days, ref FROM hrm_leave_ledger "
                              "WHERE entry_date<=?", (ctx.f_to,)).fetchall():
        if r["employee_id"] not in ctx.by_id:
            continue
        a = acc.setdefault((r["employee_id"], r["leave_type"]), [D0, D0])     # taken, balance
        v = Decimal(r["days"] or "0")
        a[1] += v
        # lane B's rule (time.ledger.year_summary): a reversal gives taken days back, it is not an accrual
        if r["entry_kind"] in ("taken", "payout") or (r["entry_kind"] == "adjust"
                                                       and (r["ref"] or "").endswith(REVERSE)):
            a[0] -= v
    rows = []
    for (eid, lt), a in sorted(acc.items(), key=lambda kv: (ctx.by_id[kv[0][0]]["employee_code"], kv[0][1])):
        e = ctx.by_id[eid]
        rows.append({"code": e["employee_code"], "name": e["name"], "dept": e["dept_label"], "type": names.get(lt, lt),
                     "accrued": a[1] + a[0], "taken": a[0], "balance": a[1]})
        if rates is not None and lt.lower() == "annual" and a[1] > 0:      # only annual leave is paid out
            rows[-1]["value"] = C.money(a[1] * rates[eid]) if eid in rates else None
        elif rates is not None:
            rows[-1]["value"] = None
    kpis = [("hrm.an.k.employees", "Employees", len({r["code"] for r in rows}), "int"),
            ("hrm.an.k.balance", "Days outstanding", sum((r["balance"] for r in rows), D0), "dec")]
    note = ("hrm.an.note.leave", "Balances as at the 'to' date, from the leave ledger.")
    if rates is not None:
        kpis.append(("hrm.an.k.leave_value", "Annual leave value", sum((r["value"] for r in rows if r["value"]), money(0)),
                     "money"))
        no_pay = sum(1 for (eid, lt), a in acc.items() if lt.lower() == "annual" and a[1] > 0 and eid not in rates)
        if no_pay:
            kpis.append(("hrm.an.k.no_salary", "No salary on record, not valued", no_pay, "int"))
        note = ("hrm.an.note.leave_value", "Balances as at the 'to' date, from the leave ledger. The value is the whole "
                "annual balance at the exit settlement's daily rate; days of this year not yet earned are included.")
    elif ctx.amounts:
        note = ("hrm.an.note.leave_unvalued", "Balances as at the 'to' date, from the leave ledger. The value in money "
                "appears once the daily rate rule for exits is confirmed.")
    return {"columns": cols, "rows": rows, "kpis": kpis, "chart": None, "note": note, "missing": False}


def r_payroll(ctx):
    cols = [_col("period", "period", "Month"), _col("employees", "employees", "Employees", "int"),
            _col("gross", "gross", "Gross", "money"), _col("deductions", "deductions", "Deductions", "money"),
            _col("net", "net", "Net", "money")]
    if not ctx.amounts:
        return _empty(cols, ("hrm.an.note.amounts", "Payroll figures need permission to see payroll amounts."), True)
    runs = final_runs(ctx)
    rows = []
    for period, rid in sorted(runs.items()):
        r = {"period": period, "employees": 0, "gross": money(0), "deductions": money(0), "net": money(0)}
        for e in ctx.conn.execute("SELECT employee_id, gross, deductions, net FROM hrm_pay_run_emps WHERE run_id=?",
                                  (rid,)).fetchall():
            if e["employee_id"] in ctx.by_id:
                r["employees"] += 1
                for c in ("gross", "deductions", "net"):
                    r[c] += money(e[c])
        rows.append(r)
    return {"columns": cols, "rows": rows,
            "kpis": [("hrm.an.k.net_paid", "Net paid", sum((r["net"] for r in rows), money(0)), "money"),
                     ("hrm.an.k.gross", "Gross", sum((r["gross"] for r in rows), money(0)), "money")],
            "chart": {"labels": [r["period"] for r in rows], "vals": [float(r["net"]) for r in rows],
                      "label": ("hrm.an.c.net", "Net")},
            "note": ("hrm.an.note.payroll", "Latest approved payroll run of each month."), "missing": False}


def r_recruitment(ctx):
    from app.hrm.recruit.pipeline import STAGES
    cols = [_col("stage", "stage", "Stage", "stage"), _col("reached", "reached", "Reached", "int"),
            _col("now", "at_stage", "There now", "int"), _col("conv", "conversion", "% of applications", "pct")]
    if "hrm_applications" not in ctx.tables:
        return _empty(cols, ("hrm.an.note.no_module", "This module is not installed yet."), True)
    allowed = _dept_ids(ctx)
    apps = [dict(r) for r in ctx.conn.execute(
        "SELECT a.id, a.stage, a.status, v.dept_id, COALESCE(a.applied_at, a.created_at) AS at FROM hrm_applications a "
        "LEFT JOIN hrm_vacancies v ON v.id=a.vacancy_id WHERE substr(COALESCE(a.applied_at, a.created_at),1,10)>=? "
        "AND substr(COALESCE(a.applied_at, a.created_at),1,10)<=?", _wide(ctx)).fetchall()]
    apps = [a for a in apps if (allowed is None or a["dept_id"] in allowed) and ctx.f_from <= cday(a["at"]) <= ctx.f_to]
    ids = {a["id"] for a in apps}
    reached = {}
    if ids:
        for r in ctx.conn.execute("SELECT DISTINCT application_id, to_stage FROM hrm_app_stages").fetchall():
            if r["application_id"] in ids and r["to_stage"]:
                reached.setdefault(r["to_stage"], set()).add(r["application_id"])
    for a in apps:
        reached.setdefault(a["stage"], set()).add(a["id"])
    rows = [{"stage": s, "reached": len(reached.get(s, ())), "now": sum(a["stage"] == s and a["status"] == "active"
                                                                         for a in apps),
             "conv": pct(len(reached.get(s, ())), len(apps))} for s in STAGES + ("hired", "not_selected", "withdrawn")]
    hired = len(reached.get("hired", ()))
    funnel = list(STAGES[:-1]) + ["hired"]
    open_req = ctx.conn.execute("SELECT COUNT(*) AS n FROM hrm_requisitions WHERE status NOT IN "
                                "('draft','rejected','closed','cancelled','filled')").fetchone()["n"] \
        if "hrm_requisitions" in ctx.tables else 0
    return {"columns": cols, "rows": rows,
            "kpis": [("hrm.an.k.applications", "Applications", len(apps), "int"), ("hrm.an.k.hired", "Hired", hired, "int"),
                     ("hrm.an.k.hire_rate", "Hire rate", pct(hired, len(apps)), "pct"),
                     ("hrm.an.k.open_req", "Open requisitions", open_req, "int")],
            "chart": {"labels": [tr(ctx.lang, "hrm.an.stage." + s) for s in funnel],
                      "vals": [len(reached.get(s, ())) for s in funnel], "label": ("hrm.an.c.reached", "Reached")},
            "note": None, "missing": False}


def _dept_ids(ctx):
    return dept_ids(ctx.conn, ctx.user, ctx.dept)


def dept_ids(conn, user, dept=None):
    """Department ids this user may report on (None = every department)."""
    from app.security import user_permissions
    scope = (user.get("scope_department") or "").strip()
    allowed = None
    if scope and "*" not in user_permissions(user):
        allowed = {r["id"] for r in conn.execute("SELECT id FROM hrm_departments WHERE LOWER(TRIM(name_en))=LOWER(?)",
                                                 (scope,)).fetchall()}
    if dept:
        return {dept} & allowed if allowed is not None else {dept}
    return allowed


def r_probation(ctx):
    cols = [_col("dept", "dept", "Department"), _col("closed", "closed", "Decided", "int"),
            _col("confirm", "confirmed", "Confirmed", "int"), _col("extend", "extended", "Extended", "int"),
            _col("not_confirm", "not_confirmed", "Not confirmed", "int"), _col("open", "open_cases", "Still open", "int")]
    if "prob_cases" not in ctx.tables:
        return _empty(cols, ("hrm.an.note.no_module", "This module is not installed yet."), True)
    rows = {}
    for r in ctx.conn.execute("SELECT employee_id, department, status, final_outcome, closed_at FROM prob_cases "
                              "WHERE COALESCE(is_deleted,0)=0").fetchall():
        if r["employee_id"] not in ctx.by_id:
            continue
        a = rows.setdefault(ctx.dept_of(r["employee_id"]), {"closed": 0, "confirm": 0, "extend": 0, "not_confirm": 0,
                                                             "open": 0})
        if r["status"] in ("approved", "rejected", "closed") and ctx.f_from <= cday(r["closed_at"]) <= ctx.f_to:
            a["closed"] += 1
            if r["final_outcome"] in ("confirm", "extend", "not_confirm"):
                a[r["final_outcome"]] += 1
        elif r["status"] not in ("approved", "rejected", "closed", "cancelled"):
            a["open"] += 1
    out = [dict(v, dept=k) for k, v in sorted(rows.items())]
    tc = sum(r["closed"] for r in out)
    return {"columns": cols, "rows": out,
            "kpis": [("hrm.an.k.decided", "Decided", tc, "int"),
                     ("hrm.an.k.confirm_rate", "Confirmation rate", pct(sum(r["confirm"] for r in out), tc), "pct"),
                     ("hrm.an.k.open_cases", "Still open", sum(r["open"] for r in out), "int")],
            "chart": None, "note": None, "missing": False}


def _probe(ctx, tables, emp_cols, date_cols, group_cols):
    """(table, emp_col, date_col, group_col) for the first planned table that exists, else None."""
    for t in tables:
        if t in ctx.tables:
            cols = _cols(ctx.conn, t)
            pick = lambda opts: next((c for c in opts if c in cols), None)    # noqa: E731
            return t, pick(emp_cols), pick(date_cols), pick(group_cols), cols
    return None


def _wide(ctx):
    """UTC text bounds one day wider than the Cairo range: rows are then kept by their Cairo day (cday)."""
    return ((ctx.d_from - timedelta(days=1)).isoformat(), (ctx.d_to + timedelta(days=1)).isoformat())


def _rows_in_scope(ctx, t, ec, dc):
    sql = f"SELECT * FROM {t}"
    args = []
    if dc:
        sql += f" WHERE substr({dc},1,10)>=? AND substr({dc},1,10)<=?"
        args = list(_wide(ctx))
    rows = [dict(r) for r in ctx.conn.execute(sql, args).fetchall()]
    if dc:
        rows = [r for r in rows if ctx.f_from <= cday(r.get(dc)) <= ctx.f_to]
    if ec:
        rows = [r for r in rows if r.get(ec) in ctx.by_id]
    elif ctx.dept or _dept_ids(ctx) is not None:
        rows = [r for r in rows if r.get("department_id") in (_dept_ids(ctx) or set())]
    return rows


def r_training(ctx):
    """Lane E's compliance rule (app.hrm.learn.services): every required course (by job / department /
    everyone) of each employee on the books on the 'to' day, met when completed with a certificate not
    yet lapsed (an expiring one still counts, as on /hr/learning/compliance)."""
    cols = [_col("dept", "dept", "Department"), _col("assigned", "assigned", "Assigned", "int"),
            _col("completed", "completed", "Completed", "int"), _col("rate", "compliance", "Compliance %", "pct")]
    if "hrm_course_requirements" not in ctx.tables or "hrm_enrolments" not in ctx.tables:
        return _empty(cols, ("hrm.an.note.no_module", "This module is not installed yet."), True)
    from app.hrm.learn import services as LS
    reqs = LS.requirements(ctx.conn)
    hist = {}
    if reqs and ctx.emps:
        for r in ctx.conn.execute("SELECT employee_id, course_id, status, cert_expires_on FROM hrm_enrolments "
                                  "WHERE status!='cancelled' ORDER BY id DESC").fetchall():
            if r["employee_id"] in ctx.by_id:
                hist.setdefault((r["employee_id"], r["course_id"]), []).append(r)
    rows = {}
    for e in ctx.emps:
        if not active_on(e, ctx.f_to):
            continue
        for cid in LS._required_for(reqs, e):
            a = rows.setdefault(e["dept_label"], [0, 0])
            a[0] += 1
            a[1] += LS._state_of(hist.get((e["id"], cid), ()), ctx.d_to) in ("compliant", "expiring")
    out = [{"dept": k, "assigned": v[0], "completed": v[1], "rate": pct(v[1], v[0])} for k, v in sorted(rows.items())]
    tot = sum(r["assigned"] for r in out)
    return {"columns": cols, "rows": out,
            "kpis": [("hrm.an.k.compliance", "Training compliance", pct(sum(r["completed"] for r in out), tot), "pct"),
                     ("hrm.an.k.assigned", "Assigned", tot, "int")],
            "chart": {"labels": [r["dept"] for r in out], "vals": [float(r["rate"] or 0) for r in out],
                      "label": ("hrm.an.c.compliance", "Compliance %")},
            "note": ("hrm.an.note.training", "Mandatory training completed ÷ assigned."), "missing": False}


def r_er_cases(ctx):
    cols = [_col("category", "category", "Category", "code"), _col("status", "status", "Status", "code"),
            _col("cases", "cases", "Cases", "int")]
    p = _probe(ctx, ("hrm_cases", "hrm_er_cases"), ("employee_id", "subject_employee_id"),
               ("opened_at", "created_at", "reported_at"), ("category", "case_type", "kind", "type"))
    if not p:
        return _empty(cols, ("hrm.an.note.no_module", "This module is not installed yet."), True)
    t, ec, dc, gc, have = p
    agg = {}
    for r in _rows_in_scope(ctx, t, ec, dc):
        key = (str(r.get(gc) or "other") if gc else "all", str(r.get("status") or "open"))
        agg[key] = agg.get(key, 0) + 1
    cells = sorted(agg.items())
    rows, folded = [], 0
    # a small cell is not listed at all (a 'hidden' row would still say such a case exists): it is
    # folded into one 'small groups' row, and complementary suppression keeps that sum ambiguous
    for ((c, s), n), v in zip(cells, suppress([n for _, n in cells], ctx.min_cell)):
        if v is None:
            folded += n
        else:
            rows.append({"category": c, "status": s, "cases": v})
    if folded:
        rows.append({"category": "small_groups", "status": "—", "cases": ctx.hide(folded)})
    tot = sum(agg.values())
    still_open = sum(n for (c, s), n in agg.items() if s not in ("closed", "resolved"))
    return {"columns": cols, "rows": rows,
            "kpis": [("hrm.an.k.cases", "Cases", ctx.hide(tot), "int"),
                     # with cells folded, the open total would give a folded open count away by subtraction
                     ("hrm.an.k.open_cases", "Still open", None if folded else ctx.hide(still_open), "int")],
            "chart": None, "note": ("hrm.an.note.anon", "Counts only, never names; a group smaller than the minimum is hidden."),
            "missing": False}


def r_safety(ctx):
    cols = [_col("severity", "severity", "Severity", "code"), _col("incidents", "incidents", "Incidents", "int"),
            _col("lost_time", "lost_time", "Lost-time incidents", "int"), _col("lost_days", "lost_days", "Days lost", "dec"),
            _col("open", "open_cases", "Still open", "int")]
    p = _probe(ctx, ("hrm_safety_incidents",), ("injured_employee_id", "employee_id"),
               ("occurred_on", "occurred_at", "reported_at", "created_at"), ("severity", "type"))
    if not p:
        return _empty(cols, ("hrm.an.note.no_module", "This module is not installed yet."), True)
    t, ec, dc, gc, have = p
    agg = {}
    for r in _rows_in_scope(ctx, t, ec, dc):
        a = agg.setdefault(str(r.get(gc) or "other") if gc else "all", [0, 0, D0, 0])
        a[0] += 1
        if r.get("is_lost_time"):
            a[1] += 1
            try:
                v = Decimal(str(r.get("lost_days") or "0"))
            except ArithmeticError:     # a hand-edited value; the close form validates it
                v = D0
            a[2] += v if v.is_finite() else D0
        a[3] += str(r.get("status") or "") not in ("closed",)
    rows = [{"severity": k, "incidents": v[0], "lost_time": v[1], "lost_days": v[2], "open": v[3]}
            for k, v in sorted(agg.items())]
    return {"columns": cols, "rows": rows,
            "kpis": [("hrm.an.k.incidents", "Incidents", sum(r["incidents"] for r in rows), "int"),
                     ("hrm.an.k.lost_time", "Lost-time incidents", sum(r["lost_time"] for r in rows), "int"),
                     ("hrm.an.k.lost_days", "Days lost", sum((r["lost_days"] for r in rows), D0), "dec")],
            "chart": None, "note": None, "missing": False}


# key -> (function, English title, extra permission)
REPORTS = {
    "headcount": (r_headcount, "Headcount", None),
    "joiners_leavers": (r_joiners_leavers, "Joiners and leavers", None),
    "turnover": (r_turnover, "Turnover", None),
    "absence": (r_absence, "Absence", None),
    "overtime": (r_overtime, "Overtime hours and cost", None),
    "leave_balances": (r_leave_balances, "Leave balances", None),
    "payroll": (r_payroll, "Payroll summary", AMOUNTS),
    "training": (r_training, "Training compliance", None),
    "recruitment": (r_recruitment, "Recruitment funnel", None),
    "probation": (r_probation, "Probation outcomes", None),
    "er_cases": (r_er_cases, "Employee relations cases", None),
    "safety": (r_safety, "Safety statistics", None),
}


def can_see(user, key):
    spec = REPORTS.get(key)
    return bool(spec) and user_has_permission(user, VIEW) and (not spec[2] or user_has_permission(user, spec[2]))


def run(user, key, f):
    """The report dict, or None when the key is unknown / not allowed."""
    if not can_see(user, key):
        return None
    conn = get_db()
    try:
        ctx = Ctx(conn, user, f)
        out = (PROVIDERS.get(key) or REPORTS[key][0])(ctx)
        out.update(key=key, title=REPORTS[key][1], f_from=ctx.f_from, f_to=ctx.f_to, dept=ctx.dept)
        return out
    finally:
        conn.close()


def catalog(user):
    return [(k, v[1]) for k, v in REPORTS.items() if can_see(user, k)]


def departments(user):
    conn = get_db()
    try:
        allowed = dept_ids(conn, user)
        rows = [dict(r) for r in conn.execute("SELECT id, name_en, name_ar, name_tr FROM hrm_departments WHERE active=1 "
                                              "ORDER BY name_en").fetchall()]
        lang = user.get("lang_pref") or "en"
        return [(r["id"], r.get(f"name_{lang}") or r["name_en"]) for r in rows if allowed is None or r["id"] in allowed]
    finally:
        conn.close()


# ---- workforce analytics -----------------------------------------------------------------------------
def _month_ends(n, end):
    out, y, m = [], end.year, end.month
    for _ in range(n):
        first = date(y, m, 1)
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        out.append((first.isoformat()[:7], first, min(nxt - timedelta(days=1), end)))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out[::-1]


def _bands(values, edges, labels, ctx):
    counts = [0] * len(labels)
    for v in values:
        i = next((n for n, e in enumerate(edges) if v < e), len(edges))
        counts[i] += 1
    return {"labels": labels, "vals": suppress(counts, ctx.min_cell)}     # the headcount is shown beside them


def analytics(user, f):
    """Trend series (by month) + distributions for /hr/analytics."""
    return _analytics(user, f) if user_has_permission(user, VIEW) else None


def _analytics(user, f):
    months = max(3, min(S.to_int(f.get("months")) or 12, 36))
    conn = get_db()
    try:
        ctx = Ctx(conn, user, {"to": f.get("to"), "dept": f.get("dept")})
        ends = _month_ends(months, ctx.d_to)
        ctx.d_from = ends[0][1]
        series = {"labels": [p for p, _, _ in ends], "headcount": [], "joiners": [], "leavers": [], "turnover": []}
        for p, first, last in ends:
            a, b = first.isoformat(), last.isoformat()
            hc_s = sum(active_on(e, a) for e in ctx.emps)
            hc_e = sum(active_on(e, b) for e in ctx.emps)
            lv = sum(1 for e in ctx.emps if a <= (e.get("exit_date") or "")[:10] <= b)
            series["headcount"].append(hc_e)
            series["joiners"].append(sum(1 for e in ctx.emps if e.get("employment_status") != "draft"
                                         and hire(e) and a <= hire(e) <= b))
            series["leavers"].append(lv)
            series["turnover"].append(float(pct(lv, Decimal(hc_s + hc_e) / 2) or 0))
        absn = absence_by(ctx, "period") or {}
        series["absence"] = [float(pct(absn[p][1], absn[p][0] + absn[p][1]) or 0) if p in absn else None
                             for p in series["labels"]]
        oth = ot_hours_by(ctx, "period") or {}
        series["ot_hours"] = [float(oth.get(p, 0)) for p in series["labels"]]
        series["ot_cost"] = ([float(ot_cost_by(ctx, "period").get(p, 0)) for p in series["labels"]]
                             if ctx.amounts else None)
        t = ctx.f_to
        live = [e for e in ctx.emps if active_on(e, t)]
        g = {"m": 0, "f": 0, "": 0}
        for e in live:
            g[e.get("gender") if e.get("gender") in ("m", "f") else ""] += 1
        ages, years = [], []
        for e in live:
            b = _day(e.get("birth_date"))
            if b:
                ages.append((ctx.d_to - b).days / 365.25)
            h = _day(hire(e))
            if h:
                years.append((ctx.d_to - h).days / 365.25)
        reports = {}
        for e in live:
            if e.get("manager_employee_id"):
                reports[e["manager_employee_id"]] = reports.get(e["manager_employee_id"], 0) + 1
        spans = sorted(reports.values())
        span = {"managers": len(spans), "avg": (Decimal(sum(spans)) / len(spans)).quantize(PCT) if spans else None,
                "median": spans[len(spans) // 2] if spans else None, "max": max(spans) if spans else None,
                "dist": _bands(spans, (4, 8, 16), ["1–3", "4–7", "8–15", "16+"], ctx)}
        turn = turnover_rows(ctx, ctx.f_from, t)
        trn = r_training(ctx)      # lane E's compliance rule, by department, on the 'to' day
        return {"training": {"labels": [r["dept"] for r in trn["rows"]], "vals": [float(r["rate"] or 0) for r in trn["rows"]],
                             "pct": (trn["kpis"][0][2] if trn["kpis"] else None), "missing": trn["missing"]},
                "series": series, "months": months, "headcount": len(live), "amounts": ctx.amounts,
                "gender": {"labels": ["m", "f", "unknown"], "vals": suppress([g["m"], g["f"], g[""]], ctx.min_cell)},
                "age": _bands(ages, (20, 30, 40, 50), ["<20", "20–29", "30–39", "40–49", "50+"], ctx),
                "seniority": _bands(years, (1, 3, 5, 10), ["<1", "1–3", "3–5", "5–10", "10+"], ctx),
                "span": span, "turnover_dept": {"labels": [r["dept"] for r in turn],
                                                "vals": [float(r["rate"] or 0) for r in turn]},
                "min_cell": ctx.min_cell, "f_to": t, "f_from": ctx.f_from, "dept": ctx.dept}
    finally:
        conn.close()


# ---- executive summary: the same report functions, read-only ------------------------------------------
def last_three_months(t):
    """(first day, last day) of the three full calendar months before t's month (the 'last three months')."""
    first = t.replace(day=1)
    return date(first.year - (first.month <= 3), (first.month - 4) % 12 + 1, 1), first - timedelta(days=1)

def executive(user):
    if not user_has_permission(user, "hrm_exec_view"):
        return None
    t = today()
    ytd = {"from": date(t.year, 1, 1).isoformat(), "to": t.isoformat()}
    q0, q1 = last_three_months(t)
    q3 = {"from": q0.isoformat(), "to": q1.isoformat()}
    conn = get_db()
    try:
        out = {"kpis": [], "t": t.isoformat()}

        def add(fn, f, *pick):
            ctx = Ctx(conn, user, f)
            r = fn(ctx)
            for i18n, en, v, kind in r["kpis"]:
                if i18n in pick:
                    out["kpis"].append((i18n, en, v, kind, r.get("missing")))
            return r
        add(r_headcount, ytd, "hrm.an.k.headcount", "hrm.an.k.joined", "hrm.an.k.left")
        add(r_turnover, ytd, "hrm.an.k.turnover", "hrm.an.k.voluntary")
        add(r_absence, q3, "hrm.an.k.absence")
        add(r_overtime, q3, "hrm.an.k.ot_hours", "hrm.an.k.ot_cost")
        if user_has_permission(user, AMOUNTS):
            add(r_payroll, ytd, "hrm.an.k.net_paid")
        add(r_recruitment, ytd, "hrm.an.k.hired", "hrm.an.k.open_req")
        add(r_probation, ytd, "hrm.an.k.confirm_rate")
        add(r_safety, ytd, "hrm.an.k.lost_time")
        add(r_er_cases, ytd, "hrm.an.k.open_cases")
        n = conn.execute("SELECT COUNT(*) AS n FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id "
                         "WHERE t.status='open' AND i.status='open'").fetchone()["n"]
        from app.db import utcnow
        od = conn.execute("SELECT COUNT(*) AS n FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id "
                          "WHERE t.status='open' AND i.status='open' AND t.due_at<?", (utcnow(),)).fetchone()["n"]
        out["kpis"] += [("hrm.an.k.open_tasks", "HR approvals open", n, "int", False),
                        ("hrm.an.k.overdue_tasks", "Overdue", od, "int", False)]
    finally:
        conn.close()
    out["trend"] = _analytics(user, {"months": 12})["series"]
    return out


# ---- cross-surface ---------------------------------------------------------------------------------------
def search_entities(user, q):
    lang = user.get("lang_pref") or "en"
    ql = (q or "").strip().lower()
    out = []
    for k, en in catalog(user):
        name = tr(lang, f"hrm.an.r.{k}")
        if ql and (ql in name.lower() or ql in en.lower()):
            out.append({"type": "report", "name": name, "sub": "HR report", "url": f"/hr/reports/{k}"})
    return out[:5]
