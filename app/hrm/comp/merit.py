"""Merit plan rules (pure, no database): what one person's raise is and what it costs the company.

The method is the one HR runs in its yearly merit workbook; every figure of it (matrices, percentages, meal
rate...) comes from the uploaded "Rules" sheet and lives in the database. This file holds none of them.

  matrix  raise = flat % of basic (whole EGP)
                + department weight x loyalty[seniority][rating] (EGP)
                + behaviour[discipline][rating] % of basic (whole EGP)
  pct     raise = value % of basic          fixed  new basic = value          none  no raise
  discipline = rounded average of three scores (warnings, absence, penalties), each read from the points table

Pay is agreed net: the company carries both insurance shares and the income tax, so a month's cost is
basic + incentive + special incentive + meal + overtime + insurance (both shares) + tax on that net + transport.
"""
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.hrm import contracts as k
from app.hrm.payroll_engine.tax import grossed_up_breakdown

RULES = ("matrix", "pct", "fixed", "none")
COMPONENTS = ("basic", "special", "incentive", "meal", "ot", "si", "tax", "transport")
# key -> (lowest, highest) accepted
NUMBERS = {"flat_pct": (0, 100), "incentive_pct": (0, 100), "meal_days": (0, 31), "meal_old": (0, 10000),
           "meal_new": (0, 10000), "ot_growth_pct": (0, 100), "si_growth_pct": (0, 100), "si_growth_new_pct": (0, 100),
           "si_min": (0, 1000000), "si_max": (0, 1000000), "si_emp_pct": (0, 100), "si_comp_pct": (0, 100)}
HUNDRED, ZERO = Decimal(100), Decimal(0)
YES, NO = ("1", "1.0", "true", "yes", "on"), ("0", "0.0", "false", "no", "off")


class RuleError(Exception):
    """str(e) names the rule that is missing or out of range."""


def num(v):
    """Decimal, or None for blank / not a number / too large. A comma is only a thousands mark: "7,5" and "0,125"
    are refused, not read as 75 and 125."""
    s = k.western(v).strip()
    if "," in s and not re.fullmatch(r"[+-]?(?![0٠۰])\d{1,3}(,\d{3})+(\.\d*)?", s):
        return None
    try:
        d = Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None
    if not d.is_finite() or d.adjusted() > 9:           # 1E+999999 would keep int() busy for minutes
        return None
    return d if d.adjusted() > -15 else ZERO


def is_pct(d):
    """A percentage written as 5, not as 0.05 (how Excel stores 5%).
    shortcut: a cell showing 100% is stored as 1 and reads as 1%; check the cell format if a raise of 100% is ever real."""
    return d is not None and (d == 0 or 1 <= d <= 100)


def whole(d):
    """Excel's ROUND(x, 0): half away from zero."""
    return d.quantize(Decimal(1), rounding=ROUND_HALF_UP)


def _txt(d):
    return format(d.normalize(), "f") if d else "0"


def clean_rules(raw):
    """Validated rules, numbers as text (the form stored in rules_json). Raises RuleError."""
    def one(key, v, lo, hi):
        d = num(v)
        if d is None or not lo <= d <= hi:
            raise RuleError(key)
        return _txt(d)

    def pct(key, v):
        if not is_pct(num(v)):
            raise RuleError(key)
        return _txt(num(v))

    out = {key: pct(key, raw.get(key)) if key.endswith("_pct") else one(key, raw.get(key), lo, hi)
           for key, (lo, hi) in NUMBERS.items()}
    if num(out["si_min"]) > num(out["si_max"]):
        raise RuleError("si_max")
    # a raise table: row number -> one value per rating 1..5
    for key in ("loyalty", "behaviour"):
        out[key] = {str(int(r)): [pct(f"{key} {r}", v) if key == "behaviour" else one(f"{key} {r}", v, 0, 1000000)
                                  for v in vals] for r, vals in (raw.get(key) or {}).items()}
        rows = sorted(map(int, out[key]))
        # a row missing in the middle would quietly give its people nothing
        if not rows or rows != list(range(rows[0], rows[-1] + 1)) or any(len(v) != 5 for v in out[key].values()):
            raise RuleError(key)
    # incidents in the year -> points for [absence, penalties, warnings]; more than the last row = no points
    out["points"] = {str(int(r)): [one(f"points {r}", v, 0, 5) for v in vals] for r, vals in (raw.get("points") or {}).items()}
    if sorted(map(int, out["points"])) != list(range(len(out["points"]))) or any(len(v) != 3 for v in out["points"].values()):
        raise RuleError("points")
    if not out["points"]:
        raise RuleError("points")
    if max(map(int, out["behaviour"])) < whole(sum(map(num, out["points"]["0"])) / 3):     # a clean record's own row
        raise RuleError("behaviour")
    # appraisal % where ratings 2..5 start: only used to point out ratings that disagree with their %
    out["rating_from"] = [pct("rating_from", v) for v in raw.get("rating_from") or ()]
    if len(out["rating_from"]) not in (0, 4):
        raise RuleError("rating_from")
    out["groups"] = {}
    for no, g in (raw.get("groups") or {}).items():
        rule, newcomer = str(g.get("rule") or "").strip(), str(g.get("newcomer") or "0").strip().lower()
        if rule not in RULES or newcomer not in NO + YES:
            raise RuleError(f"group {no}")
        out["groups"][str(no)] = {
            "name": " ".join(str(g.get("name") or no).split()).replace("\\", "")[:60], "rule": rule,
            "value": pct(f"group {no}", g.get("value")) if rule == "pct" else None,
            "newcomer": int(newcomer in YES)}
    if not out["groups"]:
        raise RuleError("groups")
    return out


def prepare(rules, as_of):
    """The stored rules with every number as Decimal (once per calculation, not once per person)."""
    R = {key: Decimal(rules[key]) for key in NUMBERS}
    R["as_of"] = as_of
    for key in ("loyalty", "behaviour", "points"):
        R[key] = {int(r): [Decimal(v) for v in vals] for r, vals in rules[key].items()}
    R["rating_from"] = [Decimal(v) for v in rules["rating_from"]]
    R["groups"] = {no: dict(g, value=num(g["value"])) for no, g in rules["groups"].items()}
    R["tax"] = {}               # net -> tax: thousands of people share a few hundred nets
    return R


def _month_end(d):
    return (d + timedelta(days=1)).month != d.month


def seniority(joined, as_of):
    """Whole years of service, half a year rounds up: ROUND(DAYS360(joined, as_of) / 360, 0)."""
    if not joined:
        return 0
    a, b = date.fromisoformat(joined), date.fromisoformat(as_of)
    if a > b:
        return 0
    da, db = a.day, b.day
    if a.month == 2 and _month_end(a):
        da, db = 30, 30 if b.month == 2 and _month_end(b) else db
    if db == 31 and da >= 30:
        db = 30
    n = (b.year - a.year) * 360 + (b.month - a.month) * 30 + db - min(da, 30)
    return int(whole(Decimal(n) / 360))


def discipline(ln, R):
    pts, last = R["points"], max(R["points"])
    got = [pts[n][i] if (n := int(ln[f] or 0)) <= last else ZERO
           for i, f in enumerate(("absence", "penalties", "warnings"))]
    return int(whole(sum(got) / 3))


def tax_on(net, R):
    if net not in R["tax"]:
        R["tax"][net] = grossed_up_breakdown(net)["monthly_tax"]
    return R["tax"][net]


def rule_of(ln, R):
    """(rule, value, whether it is this person's own exception)."""
    if ln["rule"]:
        return ln["rule"], num(ln["rule_value"]), True
    g = R["groups"][ln["group_no"]]
    return g["rule"], g["value"], False


def raise_of(ln, R, sen, dis):
    """(flat, loyalty, behaviour, new basic)."""
    basic, (rule, value, _own) = Decimal(ln["basic"]), rule_of(ln, R)
    flat = loyalty = behaviour = ZERO
    if rule == "matrix":
        flat = whole(basic * R["flat_pct"] / HUNDRED)
        r = int(ln["rating"] or 0)
        if r:
            row = R["loyalty"].get(min(sen, max(R["loyalty"])))          # longer service keeps the last row
            loyalty = k.money((num(ln["weight"]) or ZERO) * row[r - 1]) if row else ZERO
            row = R["behaviour"].get(dis)
            behaviour = whole(basic * row[r - 1] / HUNDRED) if row else ZERO
        return flat, loyalty, behaviour, k.money(basic + flat + loyalty + behaviour)
    if rule == "pct":
        return flat, loyalty, behaviour, k.money(basic * (1 + value / HUNDRED))
    if rule == "fixed" and value is not None:
        return flat, loyalty, behaviour, k.money(value)
    return flat, loyalty, behaviour, k.money(basic)


def insured_of(ln, R):
    """The insured wage after the yearly update, inside the legal floor and ceiling per head."""
    old, heads = num(ln["insured_old"]) or ZERO, int(ln["headcount"] or 1)
    if old <= 0:
        return ZERO
    g = R["si_growth_new_pct" if R["groups"][ln["group_no"]]["newcomer"] else "si_growth_pct"]
    return k.money(min(R["si_max"], max(R["si_min"], old / heads * (1 + g / HUNDRED))) * heads)


def costs(ln, R):
    """{component: (before, after)} per month, from a calculated line."""
    d = lambda f: num(ln[f]) or ZERO                                    # noqa: E731
    heads, inc = int(ln["headcount"] or 1), R["incentive_pct"] / HUNDRED if ln["has_incentive"] else ZERO
    meals = R["meal_days"] * heads if ln["has_meal"] else ZERO
    si = (R["si_emp_pct"] + R["si_comp_pct"]) / HUNDRED
    grow = ZERO if R["groups"][ln["group_no"]]["newcomer"] else R["ot_growth_pct"]
    return {"basic": (d("basic"), d("new_basic")), "special": (ZERO, d("special")),
            "incentive": (k.money(d("basic") * inc), k.money(d("new_basic") * inc)),
            "meal": (k.money(meals * R["meal_old"]), k.money(meals * R["meal_new"])),
            "ot": (k.money(d("ot_old")), k.money(d("ot_old") * (1 + grow / HUNDRED))),
            "si": (k.money(d("insured_old") * si), k.money(d("insured_new") * si)),
            "tax": (k.money(d("tax_old")), d("tax_new")), "transport": (d("transport"), d("transport"))}


def calculate(ln, R, as_of):
    """Fill the result fields of one line (a dict holding its inputs and decisions)."""
    basic = Decimal(ln["basic"])
    ln["seniority"], ln["discipline"] = sen, dis = seniority(ln["joining_date"], as_of), discipline(ln, R)
    flat, loyalty, behaviour, new = raise_of(ln, R, sen, dis)
    adjusted = num(ln["adjusted_basic"])
    special = max(ZERO, k.money(adjusted) - new) if adjusted else ZERO     # paid beside the basic, never lowers it
    fixed = num(ln["insured_fixed"])
    ln.update(flat=str(flat), loyalty=str(loyalty), behaviour=str(behaviour), new_basic=str(new), special=str(special),
              raise_pct=str(k.money((new / basic - 1) * HUNDRED)) if basic else "0",
              insured_new=str(k.money(fixed) if fixed is not None else insured_of(ln, R)), tax_new="0")
    c = costs(ln, R)
    tax = num(ln["tax_fixed"])
    if tax is None:
        heads = int(ln["headcount"] or 1)
        tax = tax_on(sum(c[x][1] for x in ("basic", "special", "incentive", "meal", "ot")) / heads, R) * heads
    ln["tax_new"] = str(k.money(tax))
    ln["ctc_old"] = str(sum(b for b, _ in c.values()))
    ln["ctc_new"] = str(sum(a for _, a in c.values()) + k.money(tax))
    return ln
