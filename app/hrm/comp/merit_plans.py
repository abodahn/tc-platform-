"""Merit plans: upload HR's list, cost the raise, decide the exceptions, then hand the new basics to a merit cycle.

A plan is a planning record. It never writes a salary: `send` fills the open proposals of an hrm_comp_cycles
cycle, which keeps its own approval, signature and apply steps (services.py).

Who: comp view + "see payroll amounts", and no department limit on the account, because a plan holds the whole
company's pay. Changing one also needs hrm_comp_manage; nobody changes or sends their own line.
"""
import hashlib
import io
import json
import re
from datetime import date, timedelta
from decimal import Decimal

from app import tabular
from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm.dbx import bulk_insert
from app.hrm.perf import services as P

from . import merit as M
from . import services as C
from .common import Err, audit, can, iso_date, my_emp, run, scope_clause

MAX_ROWS, PAGE = 20000, 50
SHOW = ("exceptions", "special", "file", "unlinked", "no_joined", "no_weight", "no_rating", "unsigned", "rating_band", "no_insured", "groups")

# header in the file -> field. The export writes the same headers, so an exported plan can be edited and uploaded.
INPUTS = (("Code", "employee_code"), ("Name", "name"), ("Group", "group_no"), ("Department", "department"),
          ("Section", "section"), ("Designation", "designation"), ("Joining date", "joining_date"),
          ("Headcount", "headcount"), ("Weight", "weight"), ("Warnings", "warnings"), ("Absence", "absence"),
          ("Penalties", "penalties"), ("PA %", "pa_pct"), ("Rating", "rating"), ("Basic", "basic"),
          ("Has incentive", "has_incentive"), ("Has meal", "has_meal"), ("OT average", "ot_old"),
          ("Insured wage", "insured_old"), ("Tax", "tax_old"), ("Transport", "transport"), ("Rule", "rule"),
          ("Rule value", "rule_value"), ("Adjusted basic", "adjusted_basic"),
          ("Insured wage new (fixed)", "insured_fixed"), ("Tax new (fixed)", "tax_fixed"), ("Note", "note"))
# results: compared with the calculation when the uploaded file carries them
RESULTS = (("New basic", "new_basic"), ("Special incentive", "special"), ("Incentive new", "incentive"),
           ("Meal new", "meal"), ("OT new", "ot"), ("Insured wage new", "insured_new"), ("Insurance new", "si"),
           ("Tax new", "tax"), ("Cost before", "ctc_old"), ("Cost after", "ctc_new"))
WORKINGS = (("Raise %", "raise_pct"), ("Flat", "flat"), ("Loyalty", "loyalty"), ("Behaviour", "behaviour"),
            ("Seniority", "seniority"), ("Discipline", "discipline"))
HEADER = {f: h for h, f in INPUTS}
# a list without one of these would give everybody a wrong raise or cost without a word: a missing number counts as zero
NEEDED = ("joining_date", "weight", "warnings", "absence", "penalties", "rating", "has_incentive", "has_meal", "ot_old",
          "insured_old", "tax_old", "transport")
INTS = ("warnings", "absence", "penalties", "headcount", "rating", "has_incentive", "has_meal")
MONEY = ("basic", "ot_old", "insured_old", "tax_old", "transport", "adjusted_basic", "insured_fixed", "tax_fixed")
TEXT = ("employee_code", "name", "department", "section", "designation", "note")
LINE = ("plan_id", "row_no", "employee_id") + tuple(f for _h, f in INPUTS) + (
    "seniority", "discipline", "flat", "loyalty", "behaviour", "new_basic", "raise_pct", "special", "insured_new",
    "tax_new", "ctc_old", "ctc_new", "file_json", "unsigned_json")
CLOSE = Decimal("0.02")         # the file's own binary rounding


class FileErr(Err):
    """A refused file: `rows` tells the user where to look."""
    def __init__(self, code, rows=()):
        super().__init__(code)
        self.rows = list(rows)


def allowed(user, manage=False):
    return bool(C.show_amounts(user) and scope_clause(user)[0] == "1=1" and (not manage or can(user, "hrm_comp_manage")))


def can_export(user):
    return allowed(user) and can(user, "hrm_data_export")


def _guard(user):
    if not allowed(user, manage=True):
        raise Err("hrm.comp.err.forbidden")


# ---- reading a file ---------------------------------------------------------------------
def _norm(v):
    return " ".join(str(v or "").split()).lower()


def _date(v):
    s = str(v or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{5}(\.\d+)?", s):                       # an Excel day number
        return (date(1899, 12, 30) + timedelta(int(float(s)))).isoformat()
    return iso_date(s)


def _group(v):
    """A group number as it is matched and used in form field names: one line, no backslash."""
    return " ".join(str("" if v is None else v).split()).replace("\\", "")


def read_rules(rows):
    """The "Rules" sheet: a key per row, its values in the next cells. None when the sheet is empty. A row that is
    not understood, or that says a rule a second time, is refused: picking one would quietly change everybody's raise."""
    raw, seen = {"loyalty": {}, "behaviour": {}, "points": {}, "groups": {}}, set()
    for n, row in enumerate(rows, start=1):
        cells = [str(c if c is not None else "").strip() for c in row] + [""] * 8
        key = _norm(cells[0]).replace(" ", "_")
        table = key in ("loyalty", "behaviour", "points") and cells[1].isdecimal()
        what = key, int(cells[1]) if table else _group(cells[1]) if key == "group" else ""
        if any(cells) and (what in seen or key == "group" and cells[4] and cells[3].lower() != "pct"):
            raise FileErr("hrm.comp.mp.err.rules", [f"{n}: {cells[0]} {what[1]}".strip()])
        seen.add(what)
        if key in M.NUMBERS:
            raw[key] = cells[1]
        elif key == "rating_from":
            raw[key] = [c for c in cells[1:5] if c]
        elif table:
            raw[key][cells[1]] = cells[2:5 if key == "points" else 7]
        elif key == "group" and cells[1]:
            raw["groups"][_group(cells[1])] = {"name": cells[2], "rule": cells[3].lower(), "value": cells[4],
                                               "newcomer": cells[5]}
        elif key != "rule" and any(cells):
            raise FileErr("hrm.comp.mp.err.rules", [f"{n}: {cells[0]}"])
    return raw if any(raw.values()) else None


def rules_rows(rules):
    yield ["Rule", "Values"]
    for key in M.NUMBERS:
        yield [key, Decimal(rules[key])]
    yield ["rating_from"] + [Decimal(v) for v in rules["rating_from"]]
    for key in ("loyalty", "behaviour", "points"):
        for r in sorted(rules[key], key=int):
            yield [key, int(r)] + [Decimal(v) for v in rules[key][r]]
    for no, g in rules["groups"].items():
        yield ["group", no, g["name"], g["rule"], Decimal(g["value"]) if g["value"] else "", g["newcomer"]]


def _rule_error(rule, value, basic):
    """The field that is wrong in a decision on one person, or None: the same check for a file and for the page."""
    if rule and rule not in M.RULES:
        return "rule"
    if rule == "pct" and not M.is_pct(value):
        return "rule_value"
    if rule == "fixed" and (value is None or value < basic):        # a merit plan never lowers a basic
        return "rule_value"
    return "rule_value" if value is not None and rule not in ("pct", "fixed") else None


def _parse_row(cells, cols, groups):
    """One line dict from a row, or raises Err. Blank numbers stay blank: they are not zeros."""
    get = lambda f: cells[cols[f]] if f in cols and cols[f] < len(cells) else ""        # noqa: E731
    ln = {f: str(get(f) or "").strip()[:200] or None for f in TEXT}
    for f in MONEY + ("weight", "pa_pct", "rule_value") + INTS:
        s = str(get(f) if get(f) is not None else "").strip()
        if f.startswith("has_") and s.lower() in M.YES + M.NO:
            s = str(int(s.lower() in M.YES))
        d = M.num(s)
        if (s and d is None) or (d is not None and d < 0):
            raise Err(f)
        ln[f] = d
    for f in MONEY:
        ln[f] = None if ln[f] is None else str(k.money(ln[f]))
    for f in ("weight", "pa_pct", "rule_value"):
        ln[f] = None if ln[f] is None else str(ln[f])
    for f in INTS:
        if ln[f] is not None and (ln[f] > 100000 or ln[f] != int(ln[f])):
            raise Err(f)
        ln[f] = int(ln[f] or 0)
    ln["headcount"] = ln["headcount"] or 1
    ln["group_no"] = _group(get("group_no"))
    ln["rule"] = _norm(get("rule")) or None
    try:
        ln["joining_date"] = _date(get("joining_date"))
    except Err:
        raise Err("joining_date")
    if ln["basic"] is None:
        raise Err("basic")
    if ln["group_no"] not in groups:
        raise Err("group_no")
    if ln["rating"] > 5:
        raise Err("rating")
    if ln["pa_pct"] and Decimal(ln["pa_pct"]) > 2:                   # 85 for 85% (0.85)
        raise Err("pa_pct")
    wrong = _rule_error(ln["rule"], M.num(ln["rule_value"]), Decimal(ln["basic"]))
    if wrong:
        raise Err(wrong)
    if not ln["employee_code"] and ln["headcount"] == 1:
        raise Err("employee_code")
    return ln


def read_file(raw):
    """(rules or None, header map, [(row number, cells)] of the rows that hold something)."""
    try:
        sheets, _meta = tabular.read_sheets(raw)
    except tabular.TableError:
        raise FileErr("hrm.comp.mp.err.file")
    known = {_norm(h): f for h, f in INPUTS + tuple((h, "file:" + f) for h, f in RESULTS)}
    rules = people = None
    for name, rows in sheets:
        if _norm(name) == "rules" or any(r and _norm(r[0]).replace(" ", "_") == "flat_pct" for r in rows):    # "Rules 2027"
            if rules:
                raise FileErr("hrm.comp.mp.err.two", [name])
            rules = read_rules(rows)
            continue
        for n, row in enumerate(rows[:10]):
            cols = {}
            for j, c in enumerate(row):
                if _norm(c) in known:
                    cols.setdefault(known[_norm(c)], j)
            if {"employee_code", "group_no", "basic"} <= set(cols):
                if people or len(cols) < sum(_norm(c) in known for c in row):       # which one is right is HR's call
                    raise FileErr("hrm.comp.mp.err.two", [name])
                people = cols, [(i, r) for i, r in enumerate(rows[n + 1:], start=n + 2) if any(str(c or "").strip() for c in r)]
                break
    if people is None:
        raise FileErr("hrm.comp.mp.err.header")
    lost = [HEADER[f] for f in NEEDED if f not in people[0]]
    if lost:
        raise FileErr("hrm.comp.mp.err.columns", lost)
    if len(people[1]) > MAX_ROWS:
        raise FileErr("hrm.comp.mp.err.big")
    return (rules,) + people


def _file_decisions(ln, R, as_of):
    """A list made by hand holds results HR typed over the rules: keep each as a visible decision on the person
    instead of silently replacing it. (An exported plan has its decisions in the Rule columns.)"""
    said = json.loads(ln["file_json"])
    new, insured = M.num(said.get("new_basic")), M.num(said.get("insured_new"))
    basic, calc = Decimal(ln["basic"]), Decimal(ln["new_basic"])
    if new and new > 0 and not ln["rule"] and abs(new - calc) > CLOSE * ln["headcount"]:
        if new < basic:
            raise FileErr("hrm.comp.mp.err.rows", [f"{ln['row_no']}: New basic"])
        pct = k.money((new / basic - 1) * M.HUNDRED) if basic else 0
        neat = 0 < pct <= 100 and pct == int(pct) and abs(basic * (1 + pct / M.HUNDRED) - new) <= CLOSE
        ln["rule"], ln["rule_value"] = ("pct", str(int(pct))) if neat else ("fixed", str(k.money(new)))
    if insured and insured > 0 and ln["insured_fixed"] is None and abs(insured - Decimal(ln["insured_new"])) > CLOSE:
        ln["insured_fixed"] = str(k.money(insured))
    return M.calculate(ln, R, as_of)


def create_plan(user, form, upload):
    """-> (plan id, None, ()) or (None, error key, rows to look at)."""
    rows_err = []

    def go(conn):
        _guard(user)
        name = (form.get("name") or "").strip()[:120]
        if not name:
            raise Err("hrm.comp.err.name")
        as_of = iso_date(form.get("as_of"), required=True)
        raw = upload.read() if upload else b""
        rules, cols, body = read_file(raw)
        if rules is None:                                       # a list without rules uses the last plan's
            last = conn.execute("SELECT rules_json FROM hrm_merit_plans ORDER BY id DESC LIMIT 1").fetchone()
            if not last:
                raise Err("hrm.comp.mp.err.no_rules")
            rules = json.loads(last["rules_json"])
        try:
            rules = M.clean_rules(rules)
        except (M.RuleError, ValueError) as e:
            raise FileErr("hrm.comp.mp.err.rules", [str(e)])
        R, lines, bad, seen = M.prepare(rules, as_of), [], [], set()
        for n, cells in body:
            try:
                ln = _parse_row(cells, cols, rules["groups"])
                if ln["employee_code"] in seen:
                    raise Err("employee_code")
                if ln["employee_code"]:
                    seen.add(ln["employee_code"])
                for h, f in RESULTS if "rule" not in cols else ():      # what HR typed there is a decision: see _file_decisions
                    v = cells[cols["file:" + f]] if cols.get("file:" + f, len(cells)) < len(cells) else ""
                    if f in ("new_basic", "insured_new") and str(v or "").strip() and M.num(v) is None:
                        raise Err(h)
            except Err as e:
                bad.append(f"{n}: {HEADER.get(e.code, e.code)}")
                continue
            said = {f: str(cells[j]) for f, j in ((f, cols.get("file:" + f)) for _h, f in RESULTS)
                    if j is not None and j < len(cells) and M.num(cells[j]) is not None}
            lines.append(dict(ln, row_no=n, file_json=json.dumps(said), unsigned_json=None))
        if bad:
            raise FileErr("hrm.comp.mp.err.rows", bad)
        if not lines:
            raise FileErr("hrm.comp.mp.err.empty")
        for ln in lines:
            M.calculate(ln, R, as_of)
            if "rule" not in cols:
                _file_decisions(ln, R, as_of)
        now = utcnow()
        pid = conn.execute("INSERT INTO hrm_merit_plans (name, as_of, rules_json, source_file, created_by, created_at, "
                           "updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                           (name, as_of, json.dumps(rules), (getattr(upload, "filename", "") or "")[:120],
                            user["username"], now, user["username"], now)).lastrowid
        conn.execute("UPDATE hrm_merit_plans SET ref=? WHERE id=?", (f"MRT-{pid:05d}", pid))
        _store(conn, pid, lines, R)
        audit(conn, user, "hrm_merit_plan_create", f"MRT-{pid:05d}: {len(lines)} lines")
        return pid

    def wrapped(conn):
        try:
            return go(conn)
        except FileErr as e:
            rows_err.extend(e.rows)
            raise
    pid, err = run(wrapped)
    return pid, err, rows_err


# ---- storing + totals -------------------------------------------------------------------
def _ids(conn, left=True):
    """{code: employee id}; with left=False only of the people who still work here."""
    return {r["employee_code"]: r["id"] for r in conn.execute(
        "SELECT id, employee_code FROM prob_employees WHERE COALESCE(is_deleted,0)=0 AND employee_code IS NOT NULL" +
        ("" if left else " AND COALESCE(employment_status,'')<>'exited'")).fetchall()}


def _store(conn, pid, lines, R):
    """Replace every line of the plan (ids kept) and its totals: a few round trips, not one per person."""
    ids = _ids(conn, left=False)
    for ln in lines:
        ln["plan_id"], ln["employee_id"] = pid, ids.get(ln["employee_code"])
    cols = LINE + (("id",) if lines and lines[0].get("id") else ())
    conn.execute("DELETE FROM hrm_merit_lines WHERE plan_id=?", (pid,))
    bulk_insert(conn, "hrm_merit_lines", cols, [tuple(ln[c] for c in cols) for ln in lines])
    _totals(conn, pid, lines, R)


def _totals(conn, pid, lines, R):
    conn.execute("UPDATE hrm_merit_plans SET summary_json=? WHERE id=?", (json.dumps(summarize(lines, R)), pid))


def flags(ln, R):
    """What HR should look at on this line (the SHOW filters)."""
    out, rule = set(), M.rule_of(ln, R)[0]
    if ln["rule"] or ln["insured_fixed"] is not None:
        out.add("exceptions")
    if M.num(ln["special"]):
        out.add("special")
    if ln["headcount"] > 1:
        out.add("groups")
        return out
    if not ln["employee_id"]:
        out.add("unlinked")
    if rule == "matrix" and not "" < (ln["joining_date"] or "") <= R["as_of"]:
        out.add("no_joined")
    if rule == "matrix" and not ln["rating"]:
        out.add("no_rating")
    if rule == "matrix" and ln["rating"] and not M.num(ln["weight"]):
        out.add("no_weight")
    if not M.num(ln["insured_old"]):
        out.add("no_insured")
    if ln["unsigned_json"]:
        out.add("unsigned")
    pa = M.num(ln["pa_pct"])
    if pa and R["rating_from"] and _band_of(pa, R) != ln["rating"]:
        out.add("rating_band")
    return out


def _band_of(pa, R):
    """The rating 1-5 the plan's own bands give an appraisal % (0.85)."""
    return 1 + sum(k.money(pa * 100) >= x for x in R["rating_from"])


def _band(years):
    lo = min(years // 3 * 3, 15)
    return f"{lo}+" if lo == 15 else f"{lo}–{lo + 2}"


def _order(item):
    """"3–5" before "12–14": by the leading number, then by name."""
    return int((re.match(r"\d+", item[0]) or ["0"])[0]), item[0]


def summarize(lines, R):
    comp = {c: [Decimal(0)] * 3 + [0, 0] for c in M.COMPONENTS + ("total",)}      # before, after, file, compared, differ
    cuts = {"group": {}, "department": {}, "rating": {}, "service": {}}
    marks, people = {}, 0
    for ln in lines:
        c = M.costs(ln, R)
        c["total"] = (Decimal(ln["ctc_old"]), Decimal(ln["ctc_new"]))
        said = json.loads(ln["file_json"] or "{}")
        for x, (before, after) in c.items():
            t, f = comp[x], M.num(said.get({"basic": "new_basic", "total": "ctc_new"}.get(x, x)))
            t[0] += before
            t[1] += after
            if f is not None:
                t[2] += f
                t[3] += 1
                t[4] += abs(f - after) > Decimal("0.05")
        for f in flags(ln, R):
            marks[f] = marks.get(f, 0) + 1
        named = ln["headcount"] == 1
        heads = ln["headcount"] if Decimal(ln["basic"]) else 0      # a name without pay is counted in its group's total
        people += heads
        for cut, key in (("group", ln["group_no"]), ("department", ln["department"] or "—"),
                         ("rating", str(ln["rating"]) if named else None), ("service", _band(ln["seniority"]) if named else None)):
            if key is None:
                continue
            t = cuts[cut].setdefault(key, [0] + [Decimal(0)] * 4)
            t[0] += heads
            for i, v in enumerate((c["basic"][0], c["basic"][1], c["total"][0], c["total"][1])):
                t[i + 1] += v
    return {"people": people, "lines": len(lines), "marks": marks,
            "comp": {x: [str(v) if isinstance(v, Decimal) else v for v in t] for x, t in comp.items()},
            "cuts": {cut: {key: [t[0]] + [str(v) for v in t[1:]] for key, t in sorted(rows.items(), key=_order)}
                     for cut, rows in cuts.items()}}


# ---- plans --------------------------------------------------------------------------------
def _plan(conn, pid, lock=False):
    if lock:        # one writer at a time on a plan: the row lock (PostgreSQL) / write lock (SQLite) is taken here
        conn.execute("UPDATE hrm_merit_plans SET updated_at=updated_at WHERE id=?", (pid,))
    r = conn.execute("SELECT * FROM hrm_merit_plans WHERE id=?", (pid,)).fetchone()
    if not r:
        raise Err("hrm.comp.err.not_found")
    return _open(r)


def _not_paid(conn, p):
    """Once one of its raises is applied a plan is the record of what was paid; other rules are tried on a copy."""
    if p["cycle_id"] and conn.execute("SELECT id FROM hrm_comp_proposals WHERE status='applied' AND rationale LIKE ? LIMIT 1",
                                      (p["ref"] + ":%",)).fetchone():
        raise Err("hrm.comp.mp.err.paid")


HIDE = dict.fromkeys(("pa_pct", "rating", "loyalty", "behaviour"))


def _hide(p):
    """The rating table, and the two rule tables that turn an amount back into a rating."""
    p["summary"]["cuts"].pop("rating", None)
    p["rules"].update(loyalty={}, behaviour={})


def _sees_ratings(user, p):
    """Ratings HR typed or uploaded are part of the plan. Ratings taken from appraisals keep the appraisals' own rule.
    shortcut: the raise itself still hints at the rating; it is what these readers approve and pay."""
    return not p["rated"] or can(user, P.PV) or can(user, "hrm_comp_manage")


def _open(r):
    p = dict(r)
    p["rules"], p["summary"] = json.loads(p["rules_json"]), json.loads(p["summary_json"])
    p["sent"], p["rated"] = json.loads(p["sent_json"] or "null"), json.loads(p["rated_json"] or "null")
    return p


def _lines(conn, pid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_merit_lines WHERE plan_id=? ORDER BY row_no", (pid,)).fetchall()]


def stamp(values):
    """What a form was opened with: a save made from an older page is refused instead of undoing the newer one."""
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]


def line_stamp(ln):
    return stamp([ln[f] for f in ("rule", "rule_value", "adjusted_basic", "rating", "note")])


def plans(user):
    if not allowed(user):
        return []
    conn = get_db()
    try:
        return [_open(r) for r in conn.execute("SELECT * FROM hrm_merit_plans ORDER BY id DESC LIMIT 100").fetchall()]
    finally:
        conn.close()


def detail(user, pid, q="", group="", show="", page=1):
    if not allowed(user):
        return None
    conn = get_db()
    try:
        try:
            p = _plan(conn, pid)
        except Err:
            return None
        R, where, args = M.prepare(p["rules"], p["as_of"]), "plan_id=?", [pid]
        if q:
            where += " AND (employee_code=? OR LOWER(name) LIKE LOWER(?))"
            args += [q, f"%{q}%"]
        if group:
            where += " AND group_no=?"
            args.append(group)
        if show in SHOW:                                    # the flags are rules, not columns: filtered here
            rows = [r for r in _lines(conn, pid) if (_differs(r) if show == "file" else show in flags(r, R))
                    and (not q or r["employee_code"] == q or q.lower() in (r["name"] or "").lower())
                    and (not group or r["group_no"] == group)]
            n, rows = len(rows), rows[(page - 1) * PAGE:page * PAGE]
        else:
            n = conn.execute(f"SELECT COUNT(*) AS n FROM hrm_merit_lines WHERE {where}", args).fetchone()["n"]
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM hrm_merit_lines WHERE {where} ORDER BY row_no "
                                                  "LIMIT ? OFFSET ?", args + [PAGE, (page - 1) * PAGE]).fetchall()]
        for r in rows:
            r["applied"], r["applied_value"], r["own"] = M.rule_of(r, R)
            r["flags"] = flags(r, R)
            r["file"] = json.loads(r["file_json"] or "{}")
        p["lines"], p["stamp"] = rows, stamp(p["rules"])
        p["pg"] = {"p": page, "size": PAGE, "n": n, "pages": -(-n // PAGE), "name": "page"}
        p["cycles"] = [dict(r) for r in conn.execute("SELECT id, ref, name FROM hrm_comp_cycles WHERE status IN "
                                                     "('draft','open') ORDER BY id DESC").fetchall()]
        p["appraisals"] = _appraisal_cycles(conn) if can(user, P.PV) else []
        if not _sees_ratings(user, p):
            _hide(p)
        return p
    finally:
        conn.close()


def line(user, line_id):
    """One person's line with its workings, or None."""
    if not allowed(user):
        return None
    conn = get_db()
    try:
        r = conn.execute("SELECT * FROM hrm_merit_lines WHERE id=?", (line_id,)).fetchone()
        if not r:
            return None
        ln, p = dict(r), _plan(conn, r["plan_id"])
        R = M.prepare(p["rules"], p["as_of"])
        ln["applied"], ln["applied_value"], ln["own"] = M.rule_of(ln, R)
        ln.update(stamp=line_stamp(ln), flags=flags(ln, R), costs=M.costs(ln, R), file=json.loads(ln["file_json"] or "{}"), plan=p,
                  mine=_mine(conn, user, ln))
        if not _sees_ratings(user, p):
            ln.update(HIDE)
        return ln
    finally:
        conn.close()


def _mine(conn, user, ln):
    """The user's own line, also when their employee record was added after the upload (send() matches by code)."""
    me = my_emp(conn, user)
    return bool(me and conn.execute("SELECT id FROM prob_employees WHERE id=? AND (id=? OR employee_code=?)",
                                    (me, ln["employee_id"], ln["employee_code"])).fetchone())


def _differs(ln):
    f = M.num(json.loads(ln["file_json"] or "{}").get("ctc_new"))
    return f is not None and abs(f - Decimal(ln["ctc_new"])) > Decimal("0.05")


def _touch(conn, user, pid):
    conn.execute("UPDATE hrm_merit_plans SET updated_by=?, updated_at=? WHERE id=?", (user["username"], utcnow(), pid))


def rules_form(form, old):
    """The rules as typed on the page, unchecked, in the shape they are stored."""
    raw = {key: form.get(key) for key in M.NUMBERS}
    raw["rating_from"] = old["rating_from"]
    for key, tag in (("loyalty", "loy"), ("behaviour", "beh"), ("points", "pts")):
        raw[key] = {r: [form.get(f"{tag}_{r}_{i}") for i in range(len(v))] for r, v in old[key].items()}
    raw["groups"] = {no: {"name": g["name"], "rule": form.get(f"g_{no}_rule"), "value": form.get(f"g_{no}_value"),
                          "newcomer": form.get(f"g_{no}_new")} for no, g in old["groups"].items()}
    return raw


def rule_label(rules, key):
    """What the page calls the rule a RuleError names: an i18n key, or the group's own name."""
    head, _, no = key.partition(" ")
    return rules["groups"][no]["name"] if head == "group" else f"hrm.comp.mp.{'n' if head in M.NUMBERS else 't'}.{head}"


def save_rules(user, pid, form):
    """New rules -> the whole plan is calculated again; per-person decisions stay."""
    bad = []

    def go(conn):
        _guard(user)
        p = _plan(conn, pid, lock=True)
        _not_paid(conn, p)
        old = p["rules"]
        if form.get("seen") not in (None, stamp(old)):
            raise Err("hrm.comp.mp.err.changed")
        try:
            rules = M.clean_rules(rules_form(form, old))
        except M.RuleError as e:
            bad.append(str(e))
            raise Err("hrm.comp.mp.err.rules")
        R, lines = M.prepare(rules, p["as_of"]), _lines(conn, pid)
        for ln in lines:
            M.calculate(ln, R, p["as_of"])
        conn.execute("UPDATE hrm_merit_plans SET rules_json=? WHERE id=?", (json.dumps(rules), pid))
        _store(conn, pid, lines, R)
        _touch(conn, user, pid)
        diff = [key for key in rules if rules[key] != old[key]]
        audit(conn, user, "hrm_merit_rules", f"{p['ref']}: {', '.join(diff) or 'no change'}")
    _, err = run(go)
    return err, bad


def save_line(user, line_id, form):
    """HR's decision on one person. -> (plan id, error)."""
    def go(conn):
        _guard(user)
        r = conn.execute("SELECT plan_id FROM hrm_merit_lines WHERE id=?", (line_id,)).fetchone()
        if not r:
            raise Err("hrm.comp.err.not_found")
        p = _plan(conn, r["plan_id"], lock=True)
        _not_paid(conn, p)
        ln = dict(conn.execute("SELECT * FROM hrm_merit_lines WHERE id=?", (line_id,)).fetchone())
        if _mine(conn, user, ln):
            raise Err("hrm.comp.err.self_edit")
        if form.get("seen") not in (None, line_stamp(ln)):
            raise Err("hrm.comp.mp.err.changed")
        rule, note = form.get("rule") or None, (form.get("note") or "").strip()[:200] or None
        value, adjusted, rating = M.num(form.get("rule_value")), M.num(form.get("adjusted_basic")), M.num(form.get("rating"))
        wrong = _rule_error(rule, value if rule in ("pct", "fixed") else None, Decimal(ln["basic"]))
        if wrong:
            raise Err("hrm.comp.mp.err.rule" if wrong == "rule" else "hrm.comp.err.pct" if rule == "pct" else "hrm.comp.mp.err.below")
        if (form.get("adjusted_basic") or "").strip() and (adjusted is None or adjusted < 0):
            raise Err("hrm.comp.err.amount")
        if rating is None or rating not in range(6):
            raise Err("hrm.comp.mp.err.rating")
        if rule and not note:
            raise Err("hrm.comp.err.reason")
        was = {f: ln[f] for f in ("rule", "rule_value", "adjusted_basic", "rating")}
        if ln["unsigned_json"] and rating != ln["rating"]:  # HR's own rating now: the supervisor's % makes way for the one before it
            ln.update(pa_pct=json.loads(ln["unsigned_json"])["pa"], unsigned_json=None)
        ln.update(rule=rule, rule_value=str(value) if rule in ("pct", "fixed") else None, note=note, rating=int(rating),
                  adjusted_basic=str(k.money(adjusted)) if adjusted else None)
        R = M.prepare(p["rules"], p["as_of"])
        M.calculate(ln, R, p["as_of"])
        cols = [c for c in LINE if c not in ("plan_id", "row_no", "employee_id", "file_json")]
        conn.execute(f"UPDATE hrm_merit_lines SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
                     [ln[c] for c in cols] + [line_id])
        _totals(conn, p["id"], _lines(conn, p["id"]), R)
        _touch(conn, user, p["id"])
        changed = ", ".join(f"{f} {was[f]} -> {ln[f]}" for f in was if was[f] != ln[f]) or "note"
        audit(conn, user, "hrm_merit_line", f"{p['ref']} {ln['employee_code'] or ln['row_no']}: {changed}")
        return p["id"]
    return run(go)


def _appraisal_cycles(conn):
    """Launched appraisal cycles on the 1-5 scale the raise tables are written for."""
    rows = conn.execute("SELECT id, ref, name, scale_json FROM hrm_appr_cycles WHERE status IN ('open','closed') "
                        "ORDER BY id DESC LIMIT 50").fetchall()
    return [dict(r) for r in rows if P.scale_max(dict(r)) == 5]


# what take_ratings() did with each person, in the order the page lists it
RATED = ("final", "supervisor", "waiting", "none", "own")


def take_ratings(user, pid, form):
    """PA % and rating of everybody who has a result in an appraisal cycle; the others keep theirs. HR's signed rating
    is taken as it is. A score HR has not signed yet is taken only when asked for (form: unsigned), with the rating
    HR has set so far, else the one the plan's bands give it; the line is marked, and the next take from that cycle
    replaces it or puts back what was there before. Never for people who can open plans: they would read their own result before it is shared."""
    def go(conn):
        _guard(user)
        if not can(user, P.PV):
            raise Err("hrm.comp.err.forbidden")
        p = _plan(conn, pid, lock=True)
        _not_paid(conn, p)
        cy = next((c for c in _appraisal_cycles(conn) if str(c["id"]) == form.get("appraisal_id")), None)
        if not cy:
            raise Err("hrm.comp.mp.err.appraisal")
        got = {r["employee_id"]: r for r in conn.execute(
            "SELECT employee_id, status, score, final_rating FROM hrm_appr_reviews WHERE cycle_id=? AND score IS NOT NULL AND "
            "status IN ('manager_confirm','calibration','fm_approval','pending_signoff','shared','appealed','completed')", (cy["id"],)).fetchall()}
        R, lines, ids, me = M.prepare(p["rules"], p["as_of"]), _lines(conn, pid), _ids(conn), my_emp(conn, user)
        readers = {r["emp"] for r in conn.execute("SELECT u.*, e.id AS emp FROM prob_employees e JOIN users u ON u.id=e.user_id").fetchall()
                   if r["emp"] in got and allowed(dict(r))} if form.get("unsigned") else ()
        before = lambda ln: json.loads(ln["unsigned_json"] or "{}")
        n, changed = dict.fromkeys(RATED, 0), False
        for ln in lines:
            if ln["headcount"] > 1 or not Decimal(ln["basic"]):      # a group's total, or a name whose pay is in it
                continue
            emp = ids.get(ln["employee_code"])
            r = got.get(emp)
            signed = r and r["final_rating"] and r["status"] in ("shared", "appealed", "completed")
            why = ("own" if emp and emp == me else "none" if not r else "final" if signed else
                   "supervisor" if form.get("unsigned") and emp not in readers else "waiting")
            n[why] += 1
            if why in ("final", "supervisor"):
                pa = Decimal(r["score"]) / 5
                was = before(ln) or {"pa": ln["pa_pct"], "rating": ln["rating"]}
                ln.update(pa_pct=str(pa), unsigned_json=json.dumps(dict(was, cycle=cy["id"])) if why == "supervisor" else None,
                          rating=r["final_rating"] or (_band_of(pa, R) if R["rating_from"] else P.round_rating(r["score"])))
            elif before(ln).get("cycle") == cy["id"]:
                ln.update(pa_pct=before(ln)["pa"], rating=before(ln)["rating"], unsigned_json=None)
            else:
                continue
            changed = True
            M.calculate(ln, R, p["as_of"])
        if not changed:
            raise Err("hrm.comp.mp.err.none_rated")
        _store(conn, pid, lines, R)
        n.update(ref=cy["ref"], name=cy["name"], at=utcnow(), by=user["username"])
        conn.execute("UPDATE hrm_merit_plans SET rated_json=? WHERE id=?", (json.dumps(n), pid))
        _touch(conn, user, pid)
        audit(conn, user, "hrm_merit_ratings", f"{p['ref']} <- {cy['ref']}: {n['final']} signed, {n['supervisor']} not signed")
    return run(go)[1]


def copy_plan(user, pid):
    """A second version of the plan to try other rules on."""
    def go(conn):
        _guard(user)
        p, now = _plan(conn, pid, lock=True), utcnow()
        new = conn.execute("INSERT INTO hrm_merit_plans (name, as_of, rules_json, summary_json, source_file, rated_json, "
                           "created_by, created_at, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (p["name"], p["as_of"], p["rules_json"], p["summary_json"], p["source_file"], p["rated_json"],
                            p["created_by"], now, user["username"], now)).lastrowid     # created_by = who uploaded the list
        cols = ", ".join(LINE[1:])
        conn.execute(f"INSERT INTO hrm_merit_lines (plan_id, {cols}) SELECT ?, {cols} FROM hrm_merit_lines "
                     "WHERE plan_id=?", (new, pid))
        conn.execute("UPDATE hrm_merit_plans SET ref=? WHERE id=?", (f"MRT-{new:05d}", new))
        audit(conn, user, "hrm_merit_plan_copy", f"{p['ref']} -> MRT-{new:05d}")
        return new
    return run(go)


def delete_plan(user, pid):
    def go(conn):
        _guard(user)
        p = _plan(conn, pid, lock=True)
        if p["cycle_id"]:
            raise Err("hrm.comp.mp.err.sent")
        conn.execute("DELETE FROM hrm_merit_lines WHERE plan_id=?", (pid,))
        conn.execute("DELETE FROM hrm_merit_plans WHERE id=?", (pid,))
        audit(conn, user, "hrm_merit_plan_delete", f"{p['ref']} {p['name']}")
    return run(go)[1]


# what send() did with each person, in the order the page lists it
SENT = ("sent", "cleared", "same", "hold", "twice", "kept", "basic", "over", "own", "out", "absent", "other")


def send(user, pid, cycle_id):
    """Fill the cycle's open proposals with this plan's new basics. Left alone and counted: your own line and the
    line of whoever uploaded the list (nobody sets their own raise), a proposal decided or handed in by somebody, a
    basic that is not the salary on record, a raise postponed by a disciplinary decision, a raise this plan already put
    in another cycle, and people not in both. A raise an earlier send left there, which the plan no longer gives, is
    taken out: it would still be paid."""
    from app.hrm.er.services import raise_holds

    def go(conn):
        _guard(user)
        p = _plan(conn, pid, lock=True)
        c = C._guard_manage(conn, user, cycle_id, ("draft", "open"))
        now, mark = utcnow(), lambda ref, pct: f"{ref}: {pct}%"
        own = {r["id"] for r in conn.execute("SELECT e.id FROM prob_employees e JOIN users u ON u.id=e.user_id WHERE "
                                             "u.username IN (?,?)", (user["username"], p["created_by"])).fetchall()}
        ids, named = _ids(conn), [ln for ln in _lines(conn, pid) if ln["headcount"] == 1]
        lines = {ids[ln["employee_code"]]: ln for ln in named if ln["employee_code"] in ids}
        held = raise_holds(conn, set(lines), ("increment_postponed",))
        paid = C.basics_on(conn, c["effective_from"] or C.today())
        # paid from this plan, or still on its way from any plan; what an applied cycle left unpaid (a leaver) is neither
        twice = {r["employee_id"] for r in conn.execute(
            "SELECT o.employee_id FROM hrm_comp_proposals o JOIN hrm_comp_cycles y ON y.id=o.cycle_id WHERE o.cycle_id<>? AND "
            "COALESCE(o.proposed_pct,'') NOT IN ('','0','0.00') AND (o.status='applied' AND o.rationale LIKE ? OR "
            "o.status='open' AND y.status NOT IN ('applied','cancelled') AND o.rationale LIKE ?)", (cycle_id, p["ref"] + ":%", "MRT-%")).fetchall()}
        # held until the commit: a manager's save waits instead of slipping in between
        conn.execute("UPDATE hrm_comp_proposals SET updated_at=updated_at WHERE cycle_id=?", (cycle_id,))
        got, n, fill, clear = 0, dict.fromkeys(SENT, 0), [], []
        for r in conn.execute("SELECT * FROM hrm_comp_proposals WHERE cycle_id=?", (cycle_id,)).fetchall():
            ln, is_open = lines.get(r["employee_id"]), r["status"] == "open"
            by_plan = ((r["rationale"] or "").startswith("MRT-") and r["rationale"].endswith(mark("", r["proposed_pct"])) and
                       r["change_reason"] == "annual_review")
            if not ln:
                n["other"] += is_open and by_plan
                continue
            got += 1
            old, new, pct = Decimal(ln["basic"]), Decimal(ln["new_basic"]), Decimal(ln["raise_pct"])
            decided = r["submitted_at"] or not by_plan and (r["proposed_pct"] or r["rationale"] or r["updated_by"])
            why = ("out" if not is_open else "own" if r["employee_id"] in own else "kept" if decided else
                   "same" if new == old else
                   "hold" if held.get(r["employee_id"], "") >= (c["effective_from"] or C.today()) else
                   "twice" if r["employee_id"] in twice else
                   # the cycle's own copy, and the record: a cycle drawn before the last raise still shows the old basic
                   "basic" if not r["current_basic"] or Decimal(r["current_basic"]) != old or paid.get(r["employee_id"], {}).get("amount") != old else
                   "over" if not 0 < pct <= 100 else "sent")
            n[why] += 1
            row = str(pct), str(new), mark(p["ref"], pct)
            if why == "sent" and row != (r["proposed_pct"], r["proposed_basic"], r["rationale"]):
                fill.append((r["id"],) + row)
            # the same % already there for another reason stays, unless this person must not get it
            if by_plan and (why in ("hold", "twice", "basic") or why in ("own", "same", "over") and str(pct) != r["proposed_pct"]):
                clear.append(r["id"])
        for i in range(0, len(fill), 200):              # a few round trips, not one per person
            part = fill[i:i + 200]
            conn.execute("UPDATE hrm_comp_proposals SET proposed_pct=v.column2, proposed_basic=v.column3, change_reason='annual_review', "
                         "rationale=v.column4, updated_by=?, updated_at=? FROM (VALUES " + ",".join(["(?,?,?,?)"] * len(part)) +
                         ") AS v WHERE hrm_comp_proposals.id=v.column1", [user["username"], now] + [x for row in part for x in row])
        for i in range(0, len(clear), 900):
            part = clear[i:i + 900]
            conn.execute("UPDATE hrm_comp_proposals SET proposed_pct=NULL, proposed_basic=NULL, rationale=NULL, updated_by=NULL, "
                         f"updated_at=? WHERE id IN ({','.join('?' * len(part))})", [now] + part)
        n["cleared"] = len(clear)
        n["absent"] = len(named) - got
        if not n["sent"] and not n["cleared"]:
            raise Err("hrm.comp.mp.err.none_sent")
        C._sync_ctx(conn, c)
        n["ref"] = c["ref"]
        conn.execute("UPDATE hrm_merit_plans SET cycle_id=?, sent_json=?, sent_at=?, sent_by=? WHERE id=?",
                     (cycle_id, json.dumps(n), now, user["username"], pid))
        audit(conn, user, "hrm_merit_send", f"{p['ref']} -> {c['ref']}: {n['sent']} proposals, {n['cleared']} cleared")
        return n
    return run(go)


def export(user, pid):
    """(file name, xlsx bytes) or None. The same layout create_plan reads."""
    if not can_export(user):
        return None

    def go(conn):
        p = _plan(conn, pid, lock=True)
        audit(conn, user, "hrm_data_export", f"merit plan {p['ref']}")
        return p, _lines(conn, pid)
    got, err = run(go)
    if err:
        return None
    import openpyxl

    from app.services.reports import _cell
    p, lines = got
    R, wb = M.prepare(p["rules"], p["as_of"]), openpyxl.Workbook(write_only=True)
    if not _sees_ratings(user, p):
        lines = [dict(ln, **HIDE) for ln in lines]
        _hide(p)
    ws = wb.create_sheet("Employees")
    ws.append([h for h, _f in INPUTS + RESULTS + WORKINGS])
    for ln in lines:
        c = M.costs(ln, R)
        done = {f: c[f][1] for f in ("incentive", "meal", "ot", "si", "tax")}
        row = []
        for _h, f in INPUTS + RESULTS + WORKINGS:
            v = done.get(f, ln.get(f))
            row.append(_cell(v or "") if f in TEXT + ("group_no", "rule", "joining_date") else
                       "" if v is None else v if isinstance(v, (int, Decimal)) else Decimal(v))
        ws.append(row)
    ws = wb.create_sheet("Rules")
    for row in rules_rows(p["rules"]):
        ws.append([_cell(v) if isinstance(v, str) else v for v in row])
    ws = wb.create_sheet("Summary")
    ws.append([_cell(p["name"]), p["ref"], p["as_of"]])
    ws.append(["Monthly cost (EGP)", "Before", "After", "Change"])
    for x, t in p["summary"]["comp"].items():
        ws.append([x, Decimal(t[0]), Decimal(t[1]), Decimal(t[1]) - Decimal(t[0])])
    for cut, rows in p["summary"]["cuts"].items():
        ws.append([])
        ws.append([cut, "People", "Basic before", "Basic after", "Cost before", "Cost after"])
        for key, t in rows.items():
            ws.append([_cell(p["rules"]["groups"][key]["name"] if cut == "group" else key), t[0]] + [Decimal(v) for v in t[1:]])
    buf = io.BytesIO()
    wb.save(buf)
    return f"{p['ref']}.xlsx", buf.getvalue()
